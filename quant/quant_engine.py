import time
import random
import logging
from datetime import datetime, timezone
from typing import List

import pandas as pd
from constants import QUANT_SCAN_MIN_BARS
from data_engine import load_or_fetch_daily_history
from quant.indicators import NEWEST_BAR_COLUMNS, compute_newest_bar_levels, compute_quant_indicator_frame, dead_quote_start, looks_like_unadjusted_split
from ml.ml_backfill_engine import download_spy_benchmark

from db.database import get_connection, log_notification, stamp_scores_from_history
from db.helpers import report_quant_fresh_since
from scheduling.scheduler_manifest import job_label

logger = logging.getLogger(__name__)


def _latest(row, column):
    return None if pd.isna(row[column]) else float(row[column])


def scan_ticker(cursor, ticker: str, spy_df, read_only: bool = False) -> str:
    """Upserts one ticker's quant_signals row for its newest bar; the caller commits. Returns written, no_history, short_history or dead_quote."""
    df = load_or_fetch_daily_history(ticker, read_only=read_only)
    if df is None or df.empty:
        logger.log(logging.DEBUG if read_only else logging.WARNING, "No OHLCV data returned for %s. Skipping.", ticker)
        return "no_history"

    df = df.dropna(subset=['Close', 'Volume'])

    if len(df) < QUANT_SCAN_MIN_BARS:
        return "short_history"

    if dead_quote_start(df) is not None:
        return "dead_quote"

    latest = compute_quant_indicator_frame(df, spy_df).iloc[-1]

    last_date = df.index[-1].strftime('%Y-%m-%d')
    c_price = float(df['Close'].iloc[-1])
    c_vol = int(df['Volume'].iloc[-1])

    c_rsi            = _latest(latest, 'rsi_14')
    c_macd           = _latest(latest, 'macd')
    c_signal         = _latest(latest, 'macd_signal')
    c_hist           = _latest(latest, 'macd_hist')
    c_sma50          = _latest(latest, 'sma_50')
    c_sma200         = _latest(latest, 'sma_200')
    c_atr_pct        = _latest(latest, 'atr_pct')
    c_week52_pct     = _latest(latest, 'week52_pct')
    c_mom_1m         = _latest(latest, 'mom_1m')
    c_mom_3m         = _latest(latest, 'mom_3m')
    c_mom_6m         = _latest(latest, 'mom_6m')
    c_mom_12m_skip1m = _latest(latest, 'mom_12m_skip1m')
    c_hist_vol_20    = _latest(latest, 'hist_vol_20')
    c_rel_strength_5d  = _latest(latest, 'rel_strength_5d')
    c_rel_strength_20d = _latest(latest, 'rel_strength_20d')
    vol_surge     = bool(latest['volume_surge'])
    bullish_cross = bool(latest['bullish_cross'])

    split_suspect = int(looks_like_unadjusted_split(df))
    levels = compute_newest_bar_levels(df, c_price, c_sma200, c_rsi)

    cursor.execute('''
        INSERT INTO quant_signals
        (ticker, date, close_price, volume, rsi_14, macd, macd_signal, macd_hist,
         sma_50, sma_200, volume_surge, bullish_cross, atr_pct, week52_pct,
         vp_poc, vp_val, vp_vah, vp_entry_zone, vp_exit_zone,
         kc_z_score, kc_entry_signal, kc_exit_signal,
         mom_1m, mom_3m, mom_6m, mom_12m_skip1m,
         hist_vol_20, rel_strength_5d, rel_strength_20d, split_suspect)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ticker, date) DO UPDATE SET
            close_price=excluded.close_price,
            volume=excluded.volume,
            rsi_14=excluded.rsi_14,
            macd=excluded.macd,
            macd_signal=excluded.macd_signal,
            macd_hist=excluded.macd_hist,
            sma_50=excluded.sma_50,
            sma_200=excluded.sma_200,
            volume_surge=excluded.volume_surge,
            bullish_cross=excluded.bullish_cross,
            atr_pct=excluded.atr_pct,
            week52_pct=excluded.week52_pct,
            vp_poc=excluded.vp_poc,
            vp_val=excluded.vp_val,
            vp_vah=excluded.vp_vah,
            vp_entry_zone=excluded.vp_entry_zone,
            vp_exit_zone=excluded.vp_exit_zone,
            kc_z_score=excluded.kc_z_score,
            kc_entry_signal=excluded.kc_entry_signal,
            kc_exit_signal=excluded.kc_exit_signal,
            mom_1m=excluded.mom_1m,
            mom_3m=excluded.mom_3m,
            mom_6m=excluded.mom_6m,
            mom_12m_skip1m=excluded.mom_12m_skip1m,
            hist_vol_20=excluded.hist_vol_20,
            rel_strength_5d=excluded.rel_strength_5d,
            rel_strength_20d=excluded.rel_strength_20d,
            split_suspect=excluded.split_suspect
    ''', (
        ticker, last_date, c_price, c_vol, c_rsi, c_macd, c_signal, c_hist,
        c_sma50, c_sma200, vol_surge, bullish_cross, c_atr_pct, c_week52_pct,
        *(levels[column] for column in NEWEST_BAR_COLUMNS),
        c_mom_1m, c_mom_3m, c_mom_6m, c_mom_12m_skip1m,
        c_hist_vol_20, c_rel_strength_5d, c_rel_strength_20d, split_suspect,
    ))
    stamp_scores_from_history(cursor, ticker, last_date)
    return "written"


_SCAN_NAMES = {
    'daily': f"{job_label('overnight_quant_scan_job')} (Quant Scan step)",
    'universe': f"{job_label('universe_routine_job')} (Quant Scan step)",
    'universe_deep_sync': f"{job_label('universe_deep_sync_job')} (Quant Scan step)",
    'universe_refresh': f"{job_label('ml_inference_job')} (Quant Scan step)",
    'sideload': f"{job_label('universe_csv_import_source')} (Quant Scan step)",
}


def _tickers_without_signals(cursor, ticker_list: List[str]) -> List[str]:
    """The tickers with no recent priced quant_signals row, in list order."""
    since = report_quant_fresh_since()
    # One primary-key seek per ticker: a single date filter over all tickers scans the whole table.
    query = "SELECT 1 FROM quant_signals WHERE ticker = ? AND date >= ? AND close_price IS NOT NULL LIMIT 1"
    return [t for t in ticker_list if cursor.execute(query, (t, since)).fetchone() is None]


def _fill_anomaly_scores(tickers: List[str]) -> None:
    """The nightly anomaly training runs before the scan creates the day's rows, so their score is stored here."""
    from ml.anomaly_engine import AnomalyEngine

    try:
        AnomalyEngine().fill_newest_days(tickers)
    except Exception as e:
        logger.error("Anomaly scores of the newest days could not be filled: %s", e)


# GUI name: "Daily Quant Screener (Portfolio & Watchlist)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

def run_daily_quant_scan(ticker_list: List[str], scan_type: str = 'daily', read_only: bool = False) -> bool:
    """Vectorised TA scan: downloads 2y OHLCV, computes indicators, upserts quant_signals; resumable via quant_scan_states. Once the day's scan is complete, a repeated 'daily' scan covers only the tickers without a recent signal row (such as those added since), any other type does nothing. read_only uses the Parquet on disk only and skips the Yahoo throttle. False when the scan failed part-way; it has then sent its own error."""
    total_tickers = len(ticker_list)
    if not ticker_list:
        logger.warning("Ticker list is empty for scan type '%s'. Aborting scan.", scan_type)
        return True

    scan_name = _SCAN_NAMES.get(scan_type, f"Quant Scan ({scan_type})")
    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        log_notification("Info", f"{scan_name} initiated for {total_tickers} tickers.")

        cursor.execute(
            "SELECT last_processed_ticker, status FROM quant_scan_states WHERE scan_date = ? AND scan_type = ?",
            (today_str, scan_type)
        )
        state = cursor.fetchone()

        start_idx = 0
        if state:
            status = state['status']
            last_ticker = state['last_processed_ticker']
            
            if status == 'COMPLETED':
                added = _tickers_without_signals(cursor, ticker_list) if scan_type == 'daily' else []
                if not added:
                    logger.info("Scan '%s' for %s already completed. Skipping execution.", scan_type, today_str)
                    log_notification("Info", f"{scan_name} for {today_str} bypassed (Already Completed).")
                    return True
                logger.info("Scan '%s' for %s already completed. Scanning %d ticker(s) without a recent signal row: %s", scan_type, today_str, len(added), ", ".join(added))
                log_notification("Info", f"{scan_name} for {today_str} is already complete. Scanning only the {len(added)} ticker(s) without a recent signal row.")
                ticker_list, total_tickers = added, len(added)

            elif status == 'IN_PROGRESS' and last_ticker in ticker_list:
                start_idx = ticker_list.index(last_ticker) + 1
                resume_ticker = ticker_list[start_idx] if start_idx < len(ticker_list) else 'END'
                logger.info("Resuming incomplete '%s' scan for %s. Starting from %s.", scan_type, today_str, resume_ticker)
                log_notification("Info", f"Resuming incomplete {scan_name} from {resume_ticker}.")
        else:
            cursor.execute(
                "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, ?, ?)",
                (today_str, scan_type, "", "IN_PROGRESS")
            )
            conn.commit()

        # Fetched once per scan (not per ticker) — shared source for rel_strength_5d/20d below.
        spy_df = download_spy_benchmark()
        short_history = []
        dead_quotes = []
        no_history = 0

        for i in range(start_idx, total_tickers):
            ticker = ticker_list[i]
            logger.log(logging.DEBUG if read_only else logging.INFO, "Processing %s (%d/%d) [%s]...", ticker, i + 1, total_tickers, scan_type)
            
            try:
                outcome = scan_ticker(cursor, ticker, spy_df, read_only)
                if outcome == "no_history":
                    no_history += 1
                    continue
                if outcome == "short_history":
                    short_history.append(ticker)
                    continue
                if outcome == "dead_quote":
                    dead_quotes.append(ticker)
                    continue
                cursor.execute("UPDATE quant_scan_states SET last_processed_ticker = ? WHERE scan_date = ? AND scan_type = ?", (ticker, today_str, scan_type))
                conn.commit()

            except Exception as e:
                logger.error("Error analyzing %s: %s", ticker, str(e))
                conn.rollback()
            finally:
                if not read_only:
                    time.sleep(random.uniform(0.5, 1.5))


            processed = i + 1
            if total_tickers >= 4 and processed % max(1, total_tickers // 4) == 0 and processed < total_tickers:
                pct = int((processed / total_tickers) * 100)
                log_notification("Info", f"{scan_name} Progress: {pct}% ({processed}/{total_tickers} tickers processed).")

        if read_only and no_history:
            logger.info("Quant scan '%s' skipped %d ticker(s) with no Parquet history on disk.", scan_type, no_history)
        if short_history:
            logger.info("Quant scan '%s' skipped %d ticker(s) with fewer than %d daily bars (SMA-200 needs them): %s",
                        scan_type, len(short_history), QUANT_SCAN_MIN_BARS, ", ".join(short_history))
        if dead_quotes:
            logger.info("Quant scan '%s' skipped %d ticker(s) whose recent history is a dead quote (one repeated close without a trade): %s",
                        scan_type, len(dead_quotes), ", ".join(dead_quotes))

        cursor.execute("UPDATE quant_scan_states SET status = 'COMPLETED' WHERE scan_date = ? AND scan_type = ?", (today_str, scan_type))
        conn.commit()
        _fill_anomaly_scores(ticker_list)

        logger.info("Quant scan '%s' for %s successfully finished executing.", scan_type, today_str)
        log_notification("Success", f"{scan_name} completed successfully. All {total_tickers} tracked assets processed.")
        return True

    except Exception as e:
        logger.error("Fatal error during Quant Scan '%s': %s", scan_type, str(e))
        log_notification("Error", f"{scan_name} failed with a fatal error: {str(e)}")
        from scheduling.scheduler_engine import record_run_error
        record_run_error(f"{scan_name} failed: {e}")
        return False
    finally:
        if conn:
            conn.close()

if __name__ == "__main__":
    run_daily_quant_scan(["AAPL", "MSFT", "NVDA"], scan_type='test')