import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import pandas as pd

from data_sources import bar_fills
from data_engine import DataEngine, load_or_fetch_daily_history
from quant.indicators import (MOMENTUM_LOOKBACK_BARS, NEWEST_BAR_COLUMNS, QUANT_HISTORY_COLUMNS, compute_newest_bar_levels,
                              compute_quant_indicator_frame, dead_quote_start, unadjusted_split_positions)
from db.database import get_connection, log_notification, stamp_scores_from_history
from db.helpers import get_universe_tickers
from ml.anomaly_engine import forget_newest_days
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)

# GUI name: "Historical Data Backfill & Sync". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.


def spy_benchmark_frame(spy: pd.DataFrame) -> pd.DataFrame:
    spy = spy[['Close']].copy()
    spy['spy_ret_5d']  = spy['Close'].pct_change(5)
    spy['spy_ret_20d'] = spy['Close'].pct_change(20)
    return spy


def download_spy_benchmark() -> Optional[pd.DataFrame]:
    """
    Loads SPY OHLCV data for relative strength calculations.
    Called once before the main ticker loop. Returns None on failure.
    Shared with quant/quant_engine.py's daily scan — the canonical source for rel_strength_5d/20d.
    """
    try:
        spy = load_or_fetch_daily_history("SPY")
        if spy is None:
            spy = pd.DataFrame()
        if spy.empty:
            logger.warning("SPY download returned empty. Relative strength will be skipped.")
            return None
        spy = spy_benchmark_frame(spy)
        logger.info(
            'SPY benchmark downloaded: %s rows (%s to %s)', len(spy), spy.index[0].date(), spy.index[-1].date()
        )
        return spy
    except Exception as e:
        logger.warning('SPY download failed: %s. Relative strength will be skipped.', e)
        return None


UNIVERSE_SAMPLE_SIZE = 500


def get_target_tickers() -> List[str]:
    """
    Combines user portfolio/watchlist tickers with a randomly sampled
    cross-section of the market universe to prevent Mega-Cap bias.
    """
    logger.info("Extracting user portfolio and watchlist tickers...")
    try:
        engine       = DataEngine()
        user_tickers = engine.get_all_tickers()
    except Exception as e:
        logger.error('Failed to fetch user tickers from DataEngine: %s', e)
        user_tickers = []

    logger.info("Dynamically sampling market universe to ensure balanced training distribution...")
    universe = get_universe_tickers(include_non_freetrade=True)
    universe_sample = random.sample(universe, min(UNIVERSE_SAMPLE_SIZE, len(universe)))

    combined_set  = set(user_tickers).union(set(universe_sample))
    cleaned_list  = [t for t in combined_set if t and not t.startswith("0P")]
    final_tickers = sorted(cleaned_list)[:600]

    logger.info('Targeting %s unique tickers for historical backfill.', len(final_tickers))
    return final_tickers


BACKFILL_SCAN_TYPE = 'ml_backfill'
UNIVERSE_BACKFILL_SCAN_TYPE = 'ml_backfill_universe'
ROUTINE_BACKFILL_SCAN_TYPE = 'ml_backfill_routine'

RESCALED_CLOSE_RATIO = 70.0
# A row rewritten on another price scale loses its other stored prices: nothing recomputes them for an old day.
_RESCALED = f"(quant_signals.close_price > excluded.close_price * {RESCALED_CLOSE_RATIO} OR quant_signals.close_price < excluded.close_price / {RESCALED_CLOSE_RATIO})"
_CLEARED_WHEN_RESCALED = ",\n".join(
    f"        {column} = CASE WHEN {_RESCALED} THEN NULL ELSE {column} END" for column in ("price_q10", "price_q50", "price_q90", "quantile_scored_at"))
_QUANT_HISTORY_UPSERT = f"""
    INSERT INTO quant_signals
    (ticker, date, close_price, volume, rsi_14, macd, macd_signal,
     macd_hist, sma_50, sma_200, volume_surge, bullish_cross,
     mom_1m, mom_3m, mom_6m, mom_12m_skip1m,
     atr_pct, hist_vol_20, rel_strength_5d, rel_strength_20d, week52_pct,
     vp_poc, vp_val, vp_vah, vp_entry_zone, vp_exit_zone,
     kc_z_score, kc_entry_signal, kc_exit_signal)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(ticker, date) DO UPDATE SET
        close_price      = excluded.close_price,
        volume           = excluded.volume,
        rsi_14           = excluded.rsi_14,
        macd             = excluded.macd,
        macd_signal      = excluded.macd_signal,
        macd_hist        = excluded.macd_hist,
        sma_50           = excluded.sma_50,
        sma_200          = excluded.sma_200,
        volume_surge     = excluded.volume_surge,
        bullish_cross    = excluded.bullish_cross,
        mom_1m           = excluded.mom_1m,
        mom_3m           = excluded.mom_3m,
        mom_6m           = excluded.mom_6m,
        mom_12m_skip1m   = excluded.mom_12m_skip1m,
        atr_pct          = excluded.atr_pct,
        hist_vol_20      = excluded.hist_vol_20,
        rel_strength_5d  = excluded.rel_strength_5d,
        rel_strength_20d = excluded.rel_strength_20d,
        week52_pct       = excluded.week52_pct,
        -- Only the newest bar carries these; an older row keeps the value the Quant Scan wrote on its own date.
        vp_poc           = CASE WHEN {_RESCALED} THEN excluded.vp_poc ELSE COALESCE(excluded.vp_poc, vp_poc) END,
        vp_val           = CASE WHEN {_RESCALED} THEN excluded.vp_val ELSE COALESCE(excluded.vp_val, vp_val) END,
        vp_vah           = CASE WHEN {_RESCALED} THEN excluded.vp_vah ELSE COALESCE(excluded.vp_vah, vp_vah) END,
        vp_entry_zone    = CASE WHEN {_RESCALED} THEN excluded.vp_entry_zone ELSE COALESCE(excluded.vp_entry_zone, vp_entry_zone) END,
        vp_exit_zone     = CASE WHEN {_RESCALED} THEN excluded.vp_exit_zone ELSE COALESCE(excluded.vp_exit_zone, vp_exit_zone) END,
        kc_z_score       = COALESCE(excluded.kc_z_score, kc_z_score),
        kc_entry_signal  = COALESCE(excluded.kc_entry_signal, kc_entry_signal),
        kc_exit_signal   = COALESCE(excluded.kc_exit_signal, kc_exit_signal),
{_CLEARED_WHEN_RESCALED}
"""


_QUANT_FLAG_COLUMNS = frozenset({'volume_surge', 'bullish_cross'})


def _usable_bars(df: pd.DataFrame) -> pd.DataFrame:
    df = df.dropna(subset=['Close', 'Volume', 'High', 'Low'])
    dead_from = dead_quote_start(df)
    return df if dead_from is None else df.iloc[:dead_from + 1]


def _split_spans(df: pd.DataFrame) -> List[Tuple[int, int]]:
    """First and last position of the bars whose momentum lookback crosses an unadjusted reverse split, anywhere in the history."""
    return [(i, min(i + MOMENTUM_LOOKBACK_BARS, len(df)) - 1) for i in unadjusted_split_positions(df, window=None)]


def _delete_split_rows(cursor, ticker: str, df: pd.DataFrame) -> None:
    """Removes rows stored before the split was recognised. A flagged scan row carries the ranking exclusion, and a row without a close holds only sentiment: both stay."""
    bars = _usable_bars(df)
    deleted = 0
    for first, last in _split_spans(bars):
        cursor.execute(
            "DELETE FROM quant_signals WHERE ticker = ? AND date BETWEEN ? AND ? AND split_suspect IS NOT 1 AND close_price IS NOT NULL",
            (ticker, bars.index[first].strftime('%Y-%m-%d'), bars.index[last].strftime('%Y-%m-%d')),
        )
        deleted += cursor.rowcount
    if deleted:
        logger.info("Deleted %d indicator row(s) of %s that span an unadjusted reverse split.", deleted, ticker)


def quant_history_records(ticker: str, df: pd.DataFrame, spy_df: Optional[pd.DataFrame]) -> List[Tuple]:
    df = _usable_bars(df)

    if len(df) < 252:
        logger.debug("Skipping %s: insufficient data (%d rows < 252).", ticker, len(df))
        return []

    frame = compute_quant_indicator_frame(df, spy_df)
    indicators = frame[list(QUANT_HISTORY_COLUMNS)].dropna()
    for first, last in _split_spans(df):
        indicators = indicators[(indicators.index < df.index[first]) | (indicators.index > df.index[last])]
    newest = df.index[-1]
    records = []
    for index, row in indicators.iterrows():
        close = float(df.at[index, 'Close'])
        week52_pct = frame.at[index, 'week52_pct']
        levels = (compute_newest_bar_levels(df, close, float(row['sma_200']), float(row['rsi_14']))
                  if index == newest else dict.fromkeys(NEWEST_BAR_COLUMNS))
        records.append((
            ticker, index.strftime('%Y-%m-%d'), close, int(df.at[index, 'Volume']),
            *(int(row[column]) if column in _QUANT_FLAG_COLUMNS else float(row[column]) for column in QUANT_HISTORY_COLUMNS),
            None if pd.isna(week52_pct) else float(week52_pct),
            *(levels[column] for column in NEWEST_BAR_COLUMNS),
        ))
    return records


def rebuild_quant_history(ticker: str, df: pd.DataFrame, from_date: str, spy_df: Optional[pd.DataFrame] = None) -> int:
    forget_newest_days(ticker)
    records = [r for r in quant_history_records(ticker, df, download_spy_benchmark() if spy_df is None else spy_df) if r[1] >= from_date]
    conn = None
    try:
        conn = get_connection()
        _delete_split_rows(conn.cursor(), ticker, df)
        if not records:
            conn.commit()
            return 0
        conn.executemany(_QUANT_HISTORY_UPSERT, records)
        # The nightly anomaly run fills only empty scores, so clearing them makes it rank the corrected bars again.
        conn.execute("UPDATE quant_signals SET anomaly_score = NULL WHERE ticker = ? AND date >= ?", (ticker, records[0][1]))
        stamp_scores_from_history(conn, ticker, records[0][1])
        conn.commit()
    finally:
        if conn:
            conn.close()
    return len(records)


def rebuild_replaced_fills() -> int:
    """Recomputes the quant_signals rows that rested on filled daily bars Yahoo has since replaced, which lets ML training read them again; returns the number of tickers done. A ticker waits while SPY's history ends before its replaced bars."""
    waiting = bar_fills.awaiting_rebuild()
    if not waiting:
        return 0
    spy = download_spy_benchmark()
    if spy is None:
        return 0
    spy_end = spy.index[-1].strftime("%Y-%m-%d")
    done = 0
    for ticker, days in waiting.items():
        history = load_or_fetch_daily_history(ticker, read_only=True)
        if history is None or history.empty or spy_end < days[-1]:
            continue
        try:
            rebuild_quant_history(ticker, history, days[0], spy_df=spy)
            bar_fills.mark_rebuilt(ticker, days)
            done += 1
        except Exception:
            logger.exception("Indicator rows of %s on replaced daily bars could not be recomputed", ticker)
    logger.info("Recomputed the indicator rows of %s ticker(s) whose filled daily bars Yahoo replaced.", done)
    return done


def rebuild_rescaled_rows() -> int:
    """Recomputes the quant_signals rows whose stored close is on another scale than the history file: Yahoo can change a ticker's quote unit, or merge its shares 70:1 or more, after the rows were stored. A ticker waits while SPY's history ends before its own. Rows older than the history file can compute stay as they are. Returns the number of tickers done."""
    conn = None
    try:
        conn = get_connection()
        jumping = [row["ticker"] for row in conn.execute(
            """SELECT DISTINCT ticker FROM (
                   SELECT ticker, close_price AS close, LAG(close_price) OVER (PARTITION BY ticker ORDER BY date) AS previous FROM quant_signals WHERE close_price > 0
               ) WHERE close > previous * :jump OR close < previous / :jump""", {"jump": RESCALED_CLOSE_RATIO}).fetchall()]
    finally:
        if conn:
            conn.close()
    if not jumping:
        return 0
    spy = download_spy_benchmark()
    if spy is None:
        return 0
    spy_end = spy.index[-1].strftime("%Y-%m-%d")
    done = 0
    for ticker in jumping:
        try:
            history = load_or_fetch_daily_history(ticker, read_only=True)
            if history is None or history.empty or spy_end < history.index[-1].strftime("%Y-%m-%d"):
                continue
            computed = {record[1]: record[2] for record in quant_history_records(ticker, history, spy)}
            off_scale = _days_off_scale(ticker, computed)
            if off_scale:
                rebuild_quant_history(ticker, history, off_scale[0], spy_df=spy)
                done += 1
        except Exception:
            logger.exception("Indicator rows of %s on another price scale could not be recomputed", ticker)
    if done:
        logger.info("Recomputed the indicator rows of %s ticker(s) stored on another price scale.", done)
    return done


def _days_off_scale(ticker: str, computed: Dict[str, float]) -> List[str]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT date, close_price FROM quant_signals WHERE ticker = ? AND close_price > 0 ORDER BY date", (ticker,)).fetchall()
    finally:
        if conn:
            conn.close()
    return [row["date"] for row in rows if row["date"] in computed
            and not 1 / RESCALED_CLOSE_RATIO < row["close_price"] / computed[row["date"]] < RESCALED_CLOSE_RATIO]


def run_historical_backfill(tickers: Optional[List[str]] = None, list_scan_type: str = UNIVERSE_BACKFILL_SCAN_TYPE) -> None:
    """Fundamental features are NOT stored in quant_signals — joined from stock_signals at training/inference time."""
    # The default list is a fresh random sample on every run, so a saved position in an earlier one says nothing about it.
    resumable = tickers is not None
    # Callers with different lists need their own position, or one would skip tickers only the other processed.
    scan_type = list_scan_type if resumable else BACKFILL_SCAN_TYPE
    if tickers is None:
        tickers = get_target_tickers()
    if not tickers:
        logger.warning("No tickers found to backfill. Aborting.")
        return

    now = datetime.now(timezone.utc)
    today_str = now.strftime('%Y-%m-%d')
    # A position left by last week's run would skip tickers that have a week of new bars.
    oldest_resumable = (now - timedelta(days=1)).strftime('%Y-%m-%d')
    start_idx = 0

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT last_processed_ticker FROM quant_scan_states "
            "WHERE scan_type = ? AND status = 'IN_PROGRESS' AND scan_date >= ? "
            "ORDER BY scan_date DESC LIMIT 1",
            (scan_type, oldest_resumable)
        )
        state = cursor.fetchone()

        if state:
            last_ticker = state['last_processed_ticker']
            if resumable and last_ticker and last_ticker in tickers:
                start_idx = tickers.index(last_ticker) + 1
                resume_ticker = tickers[start_idx] if start_idx < len(tickers) else 'END'
                logger.info("Resuming ML Backfill from %s (skipping %d already-processed tickers).", resume_ticker, start_idx)
                log_notification("Info", f"Resuming {job_label('ml_backfill_job')} from {resume_ticker}.")
        else:
            cursor.execute(
                "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) "
                "VALUES (?, ?, '', 'IN_PROGRESS') "
                "ON CONFLICT(scan_date, scan_type) DO UPDATE SET last_processed_ticker = '', status = 'IN_PROGRESS'",
                (today_str, scan_type)
            )
            conn.commit()

        spy_df = download_spy_benchmark()

        log_notification("Info", f"{job_label('ml_backfill_job')} initiated for {len(tickers)} assets.")

        total_inserted = 0
        total_tickers  = len(tickers)
        short_history = []

        for i in range(start_idx, total_tickers):
            ticker = tickers[i]
            logger.info("[%d/%d] Processing 2y historical data for %s...", i + 1, total_tickers, ticker)

            try:
                df = load_or_fetch_daily_history(ticker)
                if df is None:
                    df = pd.DataFrame()

                if df.empty:
                    continue

                records = quant_history_records(ticker, df, spy_df)
                _delete_split_rows(cursor, ticker, df)
                conn.commit()
                if not records:
                    short_history.append(ticker)
                    continue

                cursor.executemany(_QUANT_HISTORY_UPSERT, records)
                upserted = cursor.rowcount
                stamp_scores_from_history(cursor, ticker, records[0][1])
                conn.commit()
                total_inserted += upserted

                cursor.execute(
                    "UPDATE quant_scan_states SET last_processed_ticker = ? WHERE scan_type = ? AND status = 'IN_PROGRESS'",
                    (ticker, scan_type)
                )
                conn.commit()

            except Exception as e:
                logger.error("Error processing ticker %s: %s", ticker, e)
                conn.rollback()
            finally:
                time.sleep(0.5)

            processed = i + 1
            if total_tickers >= 4 and processed % max(1, total_tickers // 4) == 0 and processed < total_tickers:
                pct = int((processed / total_tickers) * 100)
                log_notification("Info", f"{job_label('ml_backfill_job')} Progress: {pct}% ({processed}/{total_tickers} tickers processed).")

        if short_history:
            logger.info("ML Backfill wrote no rows for %d ticker(s) (fewer than 252 usable daily bars, or no complete indicator row clear of a reverse split): %s",
                        len(short_history), ", ".join(short_history))

        cursor.execute(
            "UPDATE quant_scan_states SET status = 'COMPLETED' WHERE scan_type = ? AND status = 'IN_PROGRESS'",
            (scan_type,)
        )
        conn.commit()

        logger.info("ML Backfill complete. Injected/updated %d historical rows.", total_inserted)
        log_notification("Success", f"{job_label('ml_backfill_job')} completed. Injected/Updated {total_inserted:,} data points.")

    except Exception as e:
        logger.error("Fatal error during historical backfill: %s", e)
        # The notification is written on another connection, which an open transaction here would block.
        if conn:
            conn.rollback()
        log_notification("Error", f"{job_label('ml_backfill_job')} failed: {str(e)}")
        raise
    finally:
        if conn:
            conn.close()
