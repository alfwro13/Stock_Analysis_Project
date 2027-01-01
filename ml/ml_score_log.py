import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from config import HISTORICAL_DIR
from constants import (
    ML_FEATURES, ML_LABEL, ML_SCORE_LOG_LONG_WINDOW, ML_SCORE_LOG_LOOKBACK_DAYS, ML_SCORE_LOG_MIN_SHARES,
    ML_SCORE_LOG_MOVE_WINDOW, ML_SCORE_TEST_DATES, RANGE_LOG_LIQUIDITY_SESSIONS, RANGE_LOG_MIN_MEDIAN_VALUE_TRADED,
)
from data_sources.outage import too_few_prices
from db.database import get_connection
from ml.ml_features import MODEL_PATH
from notifications.notification_engine import notify
from time_engine import exchange_sessions, parse_stored_utc, session_close_utc, session_open_utc, ticker_exchange_from_suffix
from utils import contained_ticker_path, price_in_major_unit, running_commit

logger = logging.getLogger(__name__)

# GUI name: "Daily ML Inference". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

MARKETS = {"NYSE": "instr(ticker, '.') = 0", "LSE": "ticker LIKE '%.L'"}
_LONG_MIN_RETURNS = 90
_LIQUIDITY_MIN_SESSIONS = 15
_HISTORY_DAYS = 200
_GAP_SOURCE = "ml_score_log_gap"
_COPIED = ["currency", "close_price", "raw_score", "ml_confidence_score", "split_suspect", "mom_12m_skip1m", "mom_1m", "hist_vol_20", "atr_pct"]
_MEASURED = ["max_move_370", "volatility_120", "beta_120", "median_value_traded"]


def long_volatility_and_beta(closes: pd.DataFrame) -> pd.DataFrame:
    """Daily volatility and beta per ticker over the last ML_SCORE_LOG_LONG_WINDOW returns of `closes` (sessions x tickers). Beta is measured against the average of the market's tickers in `closes`. Each day's returns are clipped at their 1st and 99th percentile, so one bad price does not set either value."""
    returns = closes.pct_change(fill_method=None).tail(ML_SCORE_LOG_LONG_WINDOW)
    returns = returns.clip(returns.quantile(0.01, axis=1), returns.quantile(0.99, axis=1), axis=0)
    market = returns.mean(axis=1)
    paired = returns.notna().astype(float).where(returns.notna()).mul(market, axis=0)
    covariance = returns.mul(market, axis=0).mean() - returns.mean() * paired.mean()
    variance = (paired ** 2).mean() - paired.mean() ** 2
    enough = returns.count() >= _LONG_MIN_RETURNS
    return pd.DataFrame({
        "volatility_120": returns.std().where(enough),
        "beta_120": (covariance / variance.where(variance > 0)).where(enough),
    })


def _largest_move(ticker: str, day: str) -> Optional[float]:
    """Largest one-day price ratio (up or down, 1 = no move) over the last ML_SCORE_LOG_MOVE_WINDOW returns to `day` in the stored daily history the score's inputs came from; None without a readable history."""
    path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
    if path is None:
        return None
    try:
        closes = pd.read_parquet(path, columns=["Close"])["Close"]
        closes = closes[closes.index < pd.Timestamp(day) + pd.Timedelta(days=1)]
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.info("No daily history for the largest move of %s: %s", ticker, e)
        return None
    ratios = (closes.dropna().pct_change().tail(ML_SCORE_LOG_MOVE_WINDOW) + 1).dropna()
    ratios = ratios[ratios > 0]
    return None if ratios.empty else float(max(ratios.max(), 1 / ratios.min()))


def _scored_before_next_open(exchange: str, day: date, scored_at: str) -> bool:
    following = exchange_sessions(exchange, day + timedelta(days=1), day + timedelta(days=14))
    return bool(following) and parse_stored_utc(scored_at) < session_open_utc(exchange, following[0])


def _market_rows(conn, exchange: str, scored: pd.DataFrame) -> List[pd.DataFrame]:
    """`scored` rows of liquid shares per session date, with the values measured on the closes stored tonight."""
    first = date.fromisoformat(scored["date"].min()) - timedelta(days=_HISTORY_DAYS)
    history = pd.read_sql_query(
        f"SELECT ticker, date, close_price, volume FROM quant_signals WHERE date >= ? AND date <= ? AND {MARKETS[exchange]}",
        conn, params=(first.isoformat(), scored["date"].max()))
    sessions = [d.isoformat() for d in exchange_sessions(exchange, first, date.fromisoformat(scored["date"].max()))]
    closes = history.pivot(index="date", columns="ticker", values="close_price").reindex(sessions).astype(float)
    traded = closes * history.pivot(index="date", columns="ticker", values="volume").reindex(sessions).astype(float)
    del history
    parts = []
    for day, rows in scored.groupby("date"):
        if day not in closes.index:
            continue
        # A score made during the session rests on an unfinished bar, and once stored it would block the final one.
        closed_at = session_close_utc(exchange, date.fromisoformat(day))
        rows = rows[[parse_stored_utc(scored_at) >= closed_at for scored_at in rows["ml_scored_at"]]]
        if rows.empty:
            continue
        recent = traded.loc[:day].tail(RANGE_LOG_LIQUIDITY_SESSIONS)
        median = recent.median().where(recent.count() >= _LIQUIDITY_MIN_SESSIONS)
        rows = rows.assign(median_value_traded=[
            price_in_major_unit(median.get(ticker, np.nan), currency) for ticker, currency in zip(rows["ticker"], rows["currency"])
        ])
        rows = rows[rows["median_value_traded"] >= RANGE_LOG_MIN_MEDIAN_VALUE_TRADED]
        if not rows.empty:
            rows = rows.join(long_volatility_and_beta(closes.loc[:day]), on="ticker")
            rows = rows.assign(max_move_370=[_largest_move(ticker, day) for ticker in rows["ticker"]])
            parts.extend(part for _, part in rows.groupby("ml_scored_at"))
    return parts


def log_liquid_scores() -> int:
    """Copies the ML Confidence Scores of the last ML_SCORE_LOG_LOOKBACK_DAYS days that are not copied yet, of every liquid New York and London share, into ml_score_log with the inputs a later test needs. raw_score is the model's own score: the calibration behind the shown score can give every share the same value. A stored row is never changed: later backfills rewrite these inputs in quant_signals, and a later night can score the same row again. Only that test may read the values. Returns the number of new rows."""
    since = (datetime.now(timezone.utc) - timedelta(days=ML_SCORE_LOG_LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    conn = None
    try:
        conn = get_connection()
        scored = pd.read_sql_query(
            """SELECT q.date, q.ticker, q.ml_scored_at, s.currency, q.close_price, q.ml_raw_score AS raw_score,
                      q.ml_confidence_score, q.split_suspect, q.mom_12m_skip1m, q.mom_1m, q.hist_vol_20, q.atr_pct
               FROM quant_signals q JOIN stock_signals s ON s.ticker = q.ticker
               WHERE q.ml_scored_at >= ? AND q.ml_raw_score IS NOT NULL AND q.ml_confidence_score IS NOT NULL AND q.close_price IS NOT NULL
                 AND s.quote_type = 'EQUITY' AND s.currency IS NOT NULL AND s.currency != ''
                 AND NOT EXISTS (SELECT 1 FROM ml_score_log l WHERE l.date = q.date AND l.ticker = q.ticker)""",
            conn, params=(since,))
        if scored.empty:
            return 0
        exchange_of = scored["ticker"].map(ticker_exchange_from_suffix)
        trained_at = datetime.fromtimestamp(MODEL_PATH.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        columns = ["date", "ticker", *_COPIED, *_MEASURED]
        # Every read comes before the first write, which locks the database for other writers.
        copies = {}
        for exchange in MARKETS:
            market = scored[exchange_of == exchange]
            copies[exchange] = [] if market.empty else _market_rows(conn, exchange, market)
        inserted = 0
        for exchange, parts in copies.items():
            for rows in parts:
                day, scored_at = rows["date"].iloc[0], rows["ml_scored_at"].iloc[0]
                run_id = conn.execute(
                    """INSERT INTO ml_score_log_runs (date, exchange, scored_at, on_time, model_trained_at, code_version, label, features, rows)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                    (day, exchange, scored_at, int(_scored_before_next_open(exchange, date.fromisoformat(day), scored_at)),
                     trained_at if scored_at >= trained_at else None, running_commit(), ML_LABEL, ML_FEATURES),
                ).lastrowid
                before = conn.total_changes
                conn.executemany(
                    f"INSERT OR IGNORE INTO ml_score_log ({', '.join(columns)}, run_id) VALUES ({', '.join('?' for _ in columns)}, ?)",
                    [(*(None if pd.isna(v) else v for v in row), run_id) for row in rows[columns].itertuples(index=False)])
                new = conn.total_changes - before
                if new:
                    conn.execute("UPDATE ml_score_log_runs SET rows = ? WHERE id = ?", (new, run_id))
                else:
                    conn.execute("DELETE FROM ml_score_log_runs WHERE id = ?", (run_id,))
                inserted += new
        conn.commit()
        return inserted
    except Exception as e:
        logger.error("log_liquid_scores failed: %s", e)
        if conn:
            conn.rollback()
        return 0
    finally:
        if conn:
            conn.close()


def _dates_with_enough_shares(conn, exchange: str) -> List[str]:
    return [row[0] for row in conn.execute(
        """SELECT date FROM ml_score_log_runs WHERE exchange = ? AND on_time = 1 AND label = ? AND features = ?
           GROUP BY date HAVING SUM(rows) >= ?""", (exchange, ML_LABEL, ML_FEATURES, ML_SCORE_LOG_MIN_SHARES[exchange]))]


def _markets_missing_scores() -> List[Tuple[str, date]]:
    """(market, newest closed session) of every market that has counted dates but too few copied scores on that session."""
    now = datetime.now(timezone.utc)
    conn = None
    try:
        conn = get_connection()
        missing = []
        for exchange in MARKETS:
            collected = _dates_with_enough_shares(conn, exchange)
            closed = [d for d in exchange_sessions(exchange, now.date() - timedelta(days=14), now.date()) if session_close_utc(exchange, d) < now]
            if collected and closed and closed[-1].isoformat() not in collected:
                missing.append((exchange, closed[-1]))
        return missing
    finally:
        if conn:
            conn.close()


def warn_about_missing_scores() -> None:
    """Warns when the newest closed session of a market has fewer copied scores than the test needs: a night not copied within ML_SCORE_LOG_LOOKBACK_DAYS is lost for good. A market that never had enough (a small installation) gets no warning."""
    try:
        # The connection is closed before notify(), which can wait on Nextcloud Talk.
        reason = too_few_prices()
        for exchange, day in _markets_missing_scores():
            notify(_GAP_SOURCE, "Warning",
                   f"ML Confidence Score Test: too few {exchange} scores were copied for {day.isoformat()}{f' ({reason})' if reason else ''}. "
                   f"Scores that were made but not copied are copied by the next Daily ML Inference within {ML_SCORE_LOG_LOOKBACK_DAYS} days; if none were made, the day is lost for the test.", level="warning")
    except Exception as e:
        logger.error("warn_about_missing_scores failed: %s", e)


def score_test_progress() -> Dict[str, Any]:
    """Dates collected per market for the test of the ML Confidence Score, for the current label and features. Counts only: results stay closed until the test, because an early look makes a lucky result more likely."""
    conn = None
    try:
        conn = get_connection()
        return {"needed": ML_SCORE_TEST_DATES, "dates": {exchange: len(_dates_with_enough_shares(conn, exchange)) for exchange in MARKETS}}
    finally:
        if conn:
            conn.close()
