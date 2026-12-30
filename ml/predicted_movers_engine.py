from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from statistics import fmean
from typing import Optional

import pandas as pd

from accounts.accounts_engine import current_price_map
from constants import PREDICTION_HORIZON_DAYS, RANGE_LOG_LIQUIDITY_SESSIONS, RANGE_LOG_MIN_MEDIAN_VALUE_TRADED
from db.database import get_connection
from db.helpers import (
    batch_update_predicted_movers_actuals,
    data_migration_applied_at,
    get_company_names,
    get_first_close_on_or_after,
    get_latest_quantile_bands,
    get_portfolio_tickers,
    get_predicted_movers_history,
    get_split_suspect_tickers,
    get_unresolved_predicted_movers,
    get_watchlist_only_tickers,
)
from helpers.price_history_helpers import load_daily_close, outcome_on_logged_scale
from ml.band_accuracy import Q_HIGH, Q_LOW, latest_band_accuracy
from time_engine import fmt_stored_utc, ticker_exchange_from_suffix
from utils import price_in_major_unit, trading_days_forward

logger = logging.getLogger(__name__)

# GUI name: "10-Day Price Range". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

SCOPE_PORTFOLIO = "portfolio"
SCOPE_WATCHLIST = "watchlist"

_BAND_TARGET_CHANGE = "momentum_12_1_and_band_horizon"


def _get_scope_tickers(scope: str) -> list[str]:
    return get_portfolio_tickers() if scope == SCOPE_PORTFOLIO else get_watchlist_only_tickers()


def get_price_ranges(scope: str = SCOPE_PORTFOLIO) -> list[dict]:
    """The latest 10-Day Price Range of every ticker in `scope`, in alphabetical order and never ranked: neither the middle nor the width of the range has shown any use as a forecast. A ticker whose history looks like an unadjusted reverse split is left out."""
    bands = get_latest_quantile_bands(_get_scope_tickers(scope))
    if not bands:
        return []
    split_suspects = get_split_suspect_tickers(row["ticker"] for row in bands)
    bands = sorted((row for row in bands if row["ticker"] not in split_suspects), key=lambda row: row["ticker"])
    tickers = [row["ticker"] for row in bands]
    prices, names = current_price_map(tickers), get_company_names(tickers)
    results = []
    for row in bands:
        current_price, currency = prices.get(row["ticker"]) or (None, None)
        results.append({
            "ticker": row["ticker"], "company_name": names.get(row["ticker"]),
            "current_price": current_price, "currency": currency,
            "quant_signals_date": row["date"], "close_price": row["close_price"],
            "price_q10": row["price_q10"], "price_q90": row["price_q90"], "hist_vol_20": row["hist_vol_20"],
        })
    return results


def log_predictions(tickers: Optional[list[str]] = None) -> int:
    """Logs today's 10-Day Price Range for each Portfolio and Watchlist ticker into
    predicted_movers_history, tagged with the list it belonged to at logging time — must run the
    same day score_quantile_predictions() runs, since quant_signals.price_q10/price_q90 are
    overwritten in place with no history kept. A ticker whose history looks like an unadjusted
    reverse split is not logged: its band is an artefact. Safe to re-run same-day (INSERT OR
    IGNORE on UNIQUE(ticker, predicted_date))."""
    scope_by_ticker = {t: SCOPE_WATCHLIST for t in get_watchlist_only_tickers()}
    scope_by_ticker.update({t: SCOPE_PORTFOLIO for t in get_portfolio_tickers()})
    if tickers is None:
        tickers = list(scope_by_ticker)
    if not tickers:
        return 0

    rows = get_latest_quantile_bands(tickers)
    try:
        split_suspects = get_split_suspect_tickers(r["ticker"] for r in rows)
    except Exception as e:
        logger.error("log_predictions could not read the split marks: %s", e)
        return 0
    rows = [r for r in rows if r["ticker"] not in split_suspects]
    if not rows:
        return 0

    now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    conn = None
    try:
        conn = get_connection()
        for row in rows:
            target_date = trading_days_forward(row["date"], PREDICTION_HORIZON_DAYS)
            cursor = conn.execute(
                """INSERT OR IGNORE INTO predicted_movers_history
                   (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q50, price_q90, hist_vol_20, target_date, scope)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["ticker"], row["date"], now_ts, row["close_price"], row["price_q10"], row["price_q50"],
                 row["price_q90"], row["hist_vol_20"], target_date, scope_by_ticker.get(row["ticker"])),
            )
            if cursor.rowcount:
                inserted += 1
        conn.commit()
    except Exception as e:
        logger.error("log_predictions failed: %s", e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()
    return inserted


def log_liquid_ranges(scored_since: str) -> int:
    """Copies the ranges scored since `scored_since` (UTC) of every liquid ticker into price_range_log. The copy is never changed: later backfills rewrite close_price and hist_vol_20 in quant_signals, and the plain volatility range can only be tested on the values known on the night. Only that test may read the table. Split suspects are kept, because the test judges them itself. Returns the number of new rows."""
    conn = None
    try:
        conn = get_connection()
        scored = pd.read_sql_query(
            """SELECT q.date, q.ticker, q.quantile_scored_at AS scored_at, s.currency, q.close_price, q.price_q10, q.price_q50, q.price_q90, q.hist_vol_20
               FROM quant_signals q JOIN stock_signals s ON s.ticker = q.ticker
               WHERE q.quantile_scored_at >= ? AND s.currency IS NOT NULL AND s.currency != ''
                 AND q.close_price IS NOT NULL AND q.price_q10 IS NOT NULL AND q.price_q90 IS NOT NULL""",
            conn, params=(scored_since,))
        if scored.empty:
            return 0
        traded = pd.read_sql_query(
            "SELECT ticker, date, close_price * volume AS value FROM quant_signals WHERE date >= date(?, '-60 days')",
            conn, params=(scored["date"].min(),))
        traded = traded.merge(scored[["ticker", "date"]], on="ticker", suffixes=("", "_scored"))
        traded = traded[traded["date"] <= traded["date_scored"]].sort_values("date").groupby("ticker").tail(RANGE_LOG_LIQUIDITY_SESSIONS)
        by_ticker = traded.groupby("ticker")["value"]
        median = by_ticker.median()[by_ticker.count() == RANGE_LOG_LIQUIDITY_SESSIONS]
        rows = []
        for row in scored.itertuples(index=False):
            value = price_in_major_unit(float(median.get(row.ticker, 0.0)), row.currency)
            if value >= RANGE_LOG_MIN_MEDIAN_VALUE_TRADED:
                rows.append(tuple(None if pd.isna(v) else v for v in row) + (value,))
        before = conn.total_changes
        conn.executemany(
            """INSERT OR IGNORE INTO price_range_log
               (date, ticker, scored_at, currency, close_price, price_q10, price_q50, price_q90, hist_vol_20, median_value_traded)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows)
        conn.commit()
        return conn.total_changes - before
    except Exception as e:
        logger.error("log_liquid_ranges failed: %s", e)
        if conn:
            conn.rollback()
        return 0
    finally:
        if conn:
            conn.close()


def backfill_actual_outcomes() -> int:
    """Resolves every predicted_movers_history row whose target_date has passed, using the
    first quant_signals close on/after target_date (mirrors bubble_radar_engine's resolution
    idiom) — scans the whole unresolved set each run, not just the newest (mirrors
    bull_bear_trap_engine's catch-up discipline). A row stays pending while its ticker looks like an unadjusted
    reverse split, or when a price scale change since it was logged cannot be measured."""
    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pending = get_unresolved_predicted_movers(cutoff)
    if not pending:
        return 0

    conn = None
    payloads: list[tuple[int, float, str, int]] = []
    closes: dict = {}
    unclear = 0
    try:
        split_suspects = get_split_suspect_tickers(row["ticker"] for row in pending)
        conn = get_connection()
        for row in pending:
            future = get_first_close_on_or_after(conn, row["ticker"], row["target_date"])
            if not future or future["close_price"] is None:
                continue
            ticker, actual_date = row["ticker"], future["date"]
            if ticker not in closes:
                closes[ticker] = load_daily_close(ticker, read_only=True)
            actual_price = None if ticker in split_suspects else outcome_on_logged_scale(
                closes[ticker], row["close_price"], row["predicted_date"], actual_date, future["close_price"])
            if actual_price is None:
                unclear += 1
                continue
            within_band_correct = 1 if row["price_q10"] <= actual_price <= row["price_q90"] else 0
            payloads.append((row["id"], actual_price, actual_date, within_band_correct))
    except Exception as e:
        logger.error("backfill_actual_outcomes failed while resolving actuals: %s", e)
    finally:
        if conn:
            conn.close()

    if unclear:
        logger.info("%d due price range(s) stay pending: the ticker's stored closes cannot show whether its price scale changed.", unclear)
    batch_update_predicted_movers_actuals(payloads)
    return len(payloads)


def _live_market_row(models: str, market: str, rows: list[dict]) -> dict:
    """Shares inside, below and above the range, each date counting once, as in the training test."""
    by_date = defaultdict(list)
    for row in rows:
        if row["actual_price"] is not None:
            by_date[row["predicted_date"]].append(row)
    days = [
        (fmean(r["actual_price"] < r["price_q10"] for r in day), fmean(r["actual_price"] > r["price_q90"] for r in day))
        for day in by_date.values()
    ]
    below = fmean(d[0] for d in days) if days else None
    above = fmean(d[1] for d in days) if days else None
    resolved = sum(len(day) for day in by_date.values())
    return {
        "models": models, "exchange": market, "resolved": resolved, "pending": len(rows) - resolved,
        "dates": len(days), "independent_periods": len(days) // PREDICTION_HORIZON_DAYS,
        "first_date": min(by_date, default=None), "last_date": max(by_date, default=None),
        "inside": 1.0 - below - above if days else None, "below_q10": below, "above_q90": above,
    }


def get_accuracy_summary(scope: str = SCOPE_PORTFOLIO) -> dict:
    """How often prices finished inside, below and above the 10-Day Price Range: `live` per market for the ranges logged for `scope`, `training` per market from the newest training run's test period, `by_ticker` as counts, because one ticker has too few independent outcomes for a percentage."""
    history = get_predicted_movers_history(scope)
    # Ranges from before the forecast target changed came from other models, so they are counted apart.
    changed_at = data_migration_applied_at(_BAND_TARGET_CHANGE) or ""
    markets, tickers = defaultdict(list), defaultdict(list)
    for row in history:
        models = "current" if row["predicted_ts"] >= changed_at else "earlier"
        markets[models, ticker_exchange_from_suffix(row["ticker"])].append(row)
        tickers[row["ticker"]].append(row)
    names = get_company_names(list(tickers))
    by_ticker = []
    for ticker, rows in sorted(tickers.items()):
        resolved = [r for r in rows if r["actual_price"] is not None]
        below = sum(r["actual_price"] < r["price_q10"] for r in resolved)
        above = sum(r["actual_price"] > r["price_q90"] for r in resolved)
        by_ticker.append({
            "ticker": ticker, "company_name": names.get(ticker), "resolved": len(resolved), "pending": len(rows) - len(resolved),
            "inside": len(resolved) - below - above, "below": below, "above": above,
        })
    return {
        "goals": {"inside": round(Q_HIGH - Q_LOW, 2), "below_q10": Q_LOW, "above_q90": round(1.0 - Q_HIGH, 2)},
        "live": [_live_market_row(models, market, rows) for (models, market), rows in sorted(markets.items())],
        "training": [{**row, "trained_local": fmt_stored_utc(row["trained_at"]), "independent_periods": row["dates"] // PREDICTION_HORIZON_DAYS} for row in latest_band_accuracy()],
        "by_ticker": by_ticker,
    }
