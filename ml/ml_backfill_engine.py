import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

import pandas as pd

from constants import (
    DATA_SOURCE_BAR_SETTLE_MINUTES, OUTAGE_CATCH_UP_MAX_BEHIND_SHARE, PRICE_BEHIND_GRACE_HOURS, RELATIVE_STRENGTH_REFILL_DAYS,
    YAHOO_OUTAGE_REPAIR_WAIT_DAYS,
)
from data_sources import bar_fills, dividend_repair, outage
from db import data_sources as store
from data_engine import DataEngine, daily_history_written_at, load_or_fetch_daily_history
from quant.indicators import NEWEST_BAR_COLUMNS, QUANT_HISTORY_COLUMNS, compute_newest_bar_levels, compute_quant_indicator_frame, dead_quote_start
from db.database import get_connection, log_notification, stamp_scores_from_history
from db.helpers import get_stock_signal_tickers, get_universe_tickers
from ml.anomaly_engine import forget_newest_days
from notifications.notification_engine import notify
from scheduling.scheduler_manifest import job_label
from time_engine import first_missing_session, parse_stored_utc, ticker_exchange_from_suffix

logger = logging.getLogger(__name__)

_SPY_MISSING_ENGINE = "YahooOutageSpyMissing"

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


_PROGRESS_EVERY = 250
BACKFILL_SCAN_TYPE = 'ml_backfill'
UNIVERSE_BACKFILL_SCAN_TYPE = 'ml_backfill_universe'
ROUTINE_BACKFILL_SCAN_TYPE = 'ml_backfill_routine'

# A row whose close changes keeps its other stored prices at the same distance from it: nothing recomputes them for an old day.
_CLOSE_FACTOR = "(CASE WHEN quant_signals.close_price > 0 THEN excluded.close_price / quant_signals.close_price ELSE 1.0 END)"
_LEVELS_FOLLOWING_CLOSE = ",\n".join(
    [f"        {column} = {column} * {_CLOSE_FACTOR}" for column in ("price_q10", "price_q50", "price_q90")]
    # Only the newest bar carries these; an older row keeps the level the Quant Scan wrote on its own date.
    + [f"        {column} = COALESCE(excluded.{column}, quant_signals.{column} * {_CLOSE_FACTOR})"
       for column in ("vp_poc", "vp_val", "vp_vah", "vp_entry_zone", "vp_exit_zone")])
QUANT_HISTORY_UPSERT = f"""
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
        kc_z_score       = COALESCE(excluded.kc_z_score, kc_z_score),
        kc_entry_signal  = COALESCE(excluded.kc_entry_signal, kc_entry_signal),
        kc_exit_signal   = COALESCE(excluded.kc_exit_signal, kc_exit_signal),
{_LEVELS_FOLLOWING_CLOSE}
"""


QUANT_FLAG_COLUMNS = frozenset({'volume_surge', 'bullish_cross'})


def usable_bars(df: pd.DataFrame) -> pd.DataFrame:
    """Complete bars up to the start of a dead quote: the ones quant_history_records() computes on."""
    df = df.dropna(subset=['Close', 'Volume', 'High', 'Low'])
    dead_from = dead_quote_start(df)
    return df if dead_from is None else df.iloc[:dead_from + 1]


def quant_history_records(ticker: str, df: pd.DataFrame, spy_df: Optional[pd.DataFrame]) -> List[Tuple]:
    df = usable_bars(df)
    if len(df) < 252:
        logger.debug("Skipping %s: insufficient data (%d rows < 252).", ticker, len(df))
        return []

    frame = compute_quant_indicator_frame(df, spy_df)
    indicators = frame[list(QUANT_HISTORY_COLUMNS)].dropna()
    newest = df.index[-1]
    records = []
    for index, row in indicators.iterrows():
        close = float(df.at[index, 'Close'])
        week52_pct = frame.at[index, 'week52_pct']
        levels = (compute_newest_bar_levels(df, close, float(row['sma_200']), float(row['rsi_14']))
                  if index == newest else dict.fromkeys(NEWEST_BAR_COLUMNS))
        records.append((
            ticker, index.strftime('%Y-%m-%d'), close, int(df.at[index, 'Volume']),
            *(int(row[column]) if column in QUANT_FLAG_COLUMNS else float(row[column]) for column in QUANT_HISTORY_COLUMNS),
            None if pd.isna(week52_pct) else float(week52_pct),
            *(levels[column] for column in NEWEST_BAR_COLUMNS),
        ))
    return records


def rebuild_quant_history(ticker: str, df: pd.DataFrame, from_date: str, spy_df: Optional[pd.DataFrame] = None) -> int:
    forget_newest_days(ticker)
    records = [r for r in quant_history_records(ticker, df, download_spy_benchmark() if spy_df is None else spy_df) if r[1] >= from_date]
    if not records:
        return 0
    conn = None
    try:
        conn = get_connection()
        conn.executemany(QUANT_HISTORY_UPSERT, records)
        # The nightly anomaly run fills only empty scores, so clearing them makes it rank the corrected bars again.
        conn.execute("UPDATE quant_signals SET anomaly_score = NULL WHERE ticker = ? AND date >= ?", (ticker, records[0][1]))
        stamp_scores_from_history(conn, ticker, records[0][1])
        conn.commit()
    finally:
        if conn:
            conn.close()
    return len(records)


def _log_progress(step: str, position: int, total: int) -> None:
    """A child process without a log line for CHILD_JOB_SILENCE_KILL_SECONDS is killed."""
    if position % _PROGRESS_EVERY == 0:
        logger.info("%s: %d of %d ticker(s) done.", step, position, total)


def rebuild_replaced_fills() -> int:
    """Recomputes the quant_signals rows that rested on filled daily bars Yahoo has since replaced, which lets ML training read them again; returns the number of tickers done. A ticker waits while SPY's history ends before its replaced bars."""
    waiting = bar_fills.awaiting_rebuild()
    waiting.pop(bar_fills.BENCHMARK, None)  # every ticker's rows rest on it: add_missed_days()
    if not waiting:
        return 0
    spy = download_spy_benchmark()
    if spy is None:
        return 0
    spy_end = spy.index[-1].strftime("%Y-%m-%d")
    first_spy_fill = min(bar_fills.open_fills(bar_fills.BENCHMARK), default=None)
    done = 0
    for position, (ticker, days) in enumerate(waiting.items(), start=1):
        _log_progress("Replaced daily bars", position, len(waiting))
        history = load_or_fetch_daily_history(ticker, read_only=True)
        if history is None or history.empty or spy_end < days[-1] or (first_spy_fill is not None and days[-1] >= first_spy_fill):
            continue
        try:
            rebuild_quant_history(ticker, history, days[0], spy_df=spy)
            bar_fills.mark_rebuilt(ticker, days)
            done += 1
        except Exception:
            logger.exception("Indicator rows of %s on replaced daily bars could not be recomputed", ticker)
    logger.info("Recomputed the indicator rows of %s ticker(s) whose filled daily bars Yahoo replaced.", done)
    return done


def rebuild_corrected_dividends() -> int:
    """Recomputes the quant_signals rows from the first ex-date on which a dividend was corrected (data_sources/dividend_repair.py), once the history file holds the right adjustment; returns the number of tickers done. A ticker waits while SPY's history ends before its own."""
    waiting = dividend_repair.awaiting_rebuild()
    spy = download_spy_benchmark() if waiting else None
    if spy is None:
        return 0
    done = 0
    for position, (ticker, since) in enumerate(waiting.items(), start=1):
        _log_progress("Corrected dividends", position, len(waiting))
        try:
            history = load_or_fetch_daily_history(ticker, read_only=True)
            if history is None or history.empty or spy.index[-1].date() < history.index[-1].date() or not dividend_repair.reached_history(ticker, history, daily_history_written_at(ticker)):
                continue
            rebuild_quant_history(ticker, history, since, spy_df=spy)
            dividend_repair.mark_rebuilt(ticker)
            done += 1
        except Exception:
            logger.exception("Indicator rows of %s on a corrected dividend could not be recomputed", ticker)
    logger.info("Recomputed the indicator rows of %s of %s ticker(s) with a corrected dividend.", done, len(waiting))
    return done


def refill_relative_strength() -> int:
    """Fills the relative strength of quant_signals rows stored while SPY's history was behind, once SPY has their session; returns the number of rows."""
    since = (datetime.now(timezone.utc).date() - timedelta(days=RELATIVE_STRENGTH_REFILL_DAYS)).isoformat()
    conn = None
    try:
        conn = get_connection()
        blank: dict[str, list[str]] = {}
        # One primary-key seek per ticker: the table has no date index.
        for row in conn.execute(
                "SELECT q.ticker, q.date FROM (SELECT DISTINCT ticker FROM quant_signals) t CROSS JOIN quant_signals q ON q.ticker = t.ticker AND q.date >= ? "
                "WHERE q.rel_strength_20d IS NULL AND q.mom_1m IS NOT NULL", (since,)):
            blank.setdefault(row["ticker"], []).append(row["date"])
    finally:
        if conn:
            conn.close()
    spy = download_spy_benchmark() if blank else None
    if spy is None:
        return 0
    # Later days would get SPY's last return as a stand-in, and a filled row is never looked at again.
    spy_end = spy.index[-1].strftime("%Y-%m-%d")
    waiting = {ticker: covered for ticker, days in blank.items() if (covered := [day for day in days if day <= spy_end])}
    filled = 0
    for position, (ticker, days) in enumerate(waiting.items(), start=1):
        _log_progress("Blank relative strength", position, len(waiting))
        try:
            filled += _refill_ticker(ticker, days, spy)
        except Exception:
            logger.exception("Blank relative strength of %s could not be filled", ticker)
    if filled:
        logger.info("Filled the relative strength of %s row(s) stored while SPY's history was behind.", filled)
    return filled


def _refill_ticker(ticker: str, days: List[str], spy: pd.DataFrame) -> int:
    history = load_or_fetch_daily_history(ticker, read_only=True)
    bars = usable_bars(history) if history is not None and not history.empty else None
    if bars is None or bars.empty:
        return 0
    frame = compute_quant_indicator_frame(bars, spy)[["rel_strength_5d", "rel_strength_20d"]].dropna()
    frame.index = frame.index.strftime("%Y-%m-%d")
    rows = [(float(frame.at[day, "rel_strength_5d"]), float(frame.at[day, "rel_strength_20d"]), ticker, day) for day in days if day in frame.index]
    if not rows:
        return 0
    conn = None
    try:
        conn = get_connection()
        conn.executemany("UPDATE quant_signals SET rel_strength_5d = ?, rel_strength_20d = ? WHERE ticker = ? AND date = ?", rows)
        conn.commit()
    finally:
        if conn:
            conn.close()
    return len(rows)


def add_missed_days() -> int:
    """After a Yahoo outage: the quant_signals rows of its days for every scored ticker, since the nightly scan writes the newest day only; returns the number of tickers. Waits while SPY's history ends before the outage did, and runs again the next night, for at most YAHOO_OUTAGE_REPAIR_WAIT_DAYS, while too many tickers failed or their history still stops inside it. After those days a filled SPY bar Yahoo never replaced is accepted: an open one keeps every ticker's newer rows out of ML training."""
    waiting = store.outages_missing_signals(outage.SOURCE)
    if not waiting or outage.current() is not None:
        return 0
    spy = download_spy_benchmark()
    newest_end = parse_stored_utc(waiting[-1]["ended_at"])
    overdue = datetime.now(timezone.utc) - newest_end >= timedelta(days=YAHOO_OUTAGE_REPAIR_WAIT_DAYS)
    if spy is None or first_missing_session("NYSE", spy.index[-1].date(), newest_end.date(), timedelta(minutes=DATA_SOURCE_BAR_SETTLE_MINUTES)) is not None:
        logger.warning("The days of the Yahoo outage wait: SPY's price history ends before the outage did.")
        if overdue:
            _warn_spy_missing(waiting[-1]["ended_at"])
        return 0
    if overdue and bar_fills.open_fills(bar_fills.BENCHMARK):
        accepted = bar_fills.accept_benchmark_fills()
        notify("yahoo_outage", "Info", f"Yahoo has not supplied SPY's price of {', '.join(accepted)} within {YAHOO_OUTAGE_REPAIR_WAIT_DAYS} days of the outage. "
               "The Finviz price, which LSE Data confirmed within 1%, now counts as final, and ML training uses the days since then again.")
    if bar_fills.open_fills(bar_fills.BENCHMARK):
        logger.warning("The days of the Yahoo outage wait: Yahoo has not replaced every filled SPY bar yet, and ML training leaves out every ticker's rows from the first one on.")
        return 0
    spy_days = bar_fills.awaiting_rebuild().get(bar_fills.BENCHMARK, [])
    since = min([waiting[0]["started_at"][:10], *spy_days])
    if spy_days:
        _blank_relative_strength(spy_days[0])
    done = seen = incomplete = 0
    tickers = sorted({*get_stock_signal_tickers(), bar_fills.BENCHMARK})
    for position, ticker in enumerate(tickers, start=1):
        _log_progress("Days of the Yahoo outage", position, len(tickers))
        history = load_or_fetch_daily_history(ticker, read_only=True)
        if history is None or history.empty:
            continue
        seen += 1
        try:
            done += bool(rebuild_quant_history(ticker, history, since, spy_df=spy))
            incomplete += first_missing_session(
                ticker_exchange_from_suffix(ticker), history.index[-1].date(), newest_end.date(), timedelta(hours=PRICE_BEHIND_GRACE_HOURS)) is not None
        except Exception:
            incomplete += 1
            logger.exception("Indicator rows of %s for the days of the Yahoo outage could not be added", ticker)
    now = datetime.now(timezone.utc)
    # An unreadable history file counts as absent, so a night that added nothing is never taken as done either.
    if (not done or incomplete > seen * OUTAGE_CATCH_UP_MAX_BEHIND_SHARE) and now - newest_end < timedelta(days=YAHOO_OUTAGE_REPAIR_WAIT_DAYS):
        logger.warning("Days since the Yahoo outage of %s added for %s ticker(s), but %s of %s still lack some; the next nightly run tries again.", since, done, incomplete, seen)
        return done
    from macro.regime_engine import recompute_us_regimes

    recompute_us_regimes(since, max([since, *spy_days]))
    if spy_days:
        bar_fills.mark_rebuilt(bar_fills.BENCHMARK, spy_days)
    for ended in waiting:
        store.update_outage(ended, signals_rebuilt_at=store.utc_stamp(now))
    logger.info("Added the indicator rows of the days since the Yahoo outage of %s for %s ticker(s); %s still lack some.", since, done, incomplete)
    return done


def _warn_spy_missing(ended_at: str) -> None:
    """Once per outage; the row's date is renewed each night, because alert_state rows are pruned after 7 days."""
    conn = None
    try:
        conn = get_connection()
        now = datetime.now(timezone.utc)
        warned = conn.execute("SELECT 1 FROM alert_state WHERE engine = ? AND ticker = ?", (_SPY_MISSING_ENGINE, ended_at)).fetchone()
        conn.execute("INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(engine, ticker) DO UPDATE SET state_date = excluded.state_date",
                     (_SPY_MISSING_ENGINE, ended_at, now.strftime("%Y-%m-%d %H:%M:%S"), now.date().isoformat()))
        conn.commit()
    finally:
        if conn:
            conn.close()
    if not warned:
        notify("yahoo_outage", "Warning", f"SPY still has no price for the last days of the Yahoo outage, {YAHOO_OUTAGE_REPAIR_WAIT_DAYS} days after it ended. "
               "Relative strength and ML training lack those days until Yahoo supplies them.", level="warning")


def _blank_relative_strength(since: str) -> None:
    """Every row measured against a filled SPY close, before the recompute: a row it does not reach stays blank, so out of ML training, and refill_relative_strength() takes it up."""
    conn = None
    try:
        conn = get_connection()
        tickers = [row["ticker"] for row in conn.execute("SELECT DISTINCT ticker FROM quant_signals")]
        conn.executemany("UPDATE quant_signals SET rel_strength_5d = NULL, rel_strength_20d = NULL WHERE ticker = ? AND date >= ?", [(ticker, since) for ticker in tickers])
        conn.commit()
    finally:
        if conn:
            conn.close()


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
                if not records:
                    short_history.append(ticker)
                    continue

                cursor.executemany(QUANT_HISTORY_UPSERT, records)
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
            logger.info("ML Backfill wrote no rows for %d ticker(s) (fewer than 252 usable daily bars, or no complete indicator row): %s",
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
