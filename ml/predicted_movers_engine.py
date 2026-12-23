from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from accounts.accounts_engine import current_price_map
from constants import PREDICTED_MOVERS_MIN_PRICE, PREDICTION_HORIZON_DAYS
from db.database import get_connection
from db.helpers import (
    batch_update_predicted_movers_actuals,
    get_company_names,
    get_first_close_on_or_after,
    get_latest_quantile_bands,
    get_portfolio_tickers,
    get_predicted_movers_accuracy,
    get_split_suspect_tickers,
    get_unresolved_predicted_movers,
    get_universe_tickers,
    get_watchlist_only_tickers,
)
from utils import (
    ignored_tickers_set,
    is_excluded_from_yahoo_fetch,
    price_in_major_unit,
    trading_days_forward,
)

logger = logging.getLogger(__name__)

# GUI name: "Predicted Movers". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

SORT_GAINERS = "gainers"
SORT_LOSERS = "losers"
SORT_MOVERS = "movers"

SCOPE_PORTFOLIO = "portfolio"
SCOPE_WATCHLIST = "watchlist"
SCOPE_UNIVERSE = "universe"


def _get_scope_tickers(scope: str) -> list[str]:
    if scope == SCOPE_PORTFOLIO:
        return get_portfolio_tickers()
    if scope == SCOPE_WATCHLIST:
        return get_watchlist_only_tickers()
    if scope == SCOPE_UNIVERSE:
        tickers = set(get_universe_tickers())
        ignored = ignored_tickers_set()
        return sorted(
            t.upper() for t in tickers
            if t and not is_excluded_from_yahoo_fetch(t, ignored)
        )
    return []


def get_leaderboard(
    scope: str = SCOPE_PORTFOLIO,
    sort_mode: str = SORT_MOVERS,
    limit: Optional[int] = 200,
) -> list[dict]:
    """Live ranking by the ML-predicted 10-trading-day % move from the band's own close; the live price would count the move since that close as predicted upside. Closes below PREDICTED_MOVERS_MIN_PRICE (major unit) are left out: sub-penny bands swamp the ranking. So are tickers whose history looks like an unadjusted reverse split."""
    tickers = _get_scope_tickers(scope)
    if not tickers:
        return []

    quantile_rows = get_latest_quantile_bands(tickers)
    if not quantile_rows:
        return []

    priced = current_price_map([r["ticker"] for r in quantile_rows])
    company_names = get_company_names([r["ticker"] for r in quantile_rows])

    split_suspects = get_split_suspect_tickers(r["ticker"] for r in quantile_rows)
    results = []
    for row in quantile_rows:
        ticker = row["ticker"]
        if ticker in split_suspects:
            continue
        price_info = priced.get(ticker)
        if not price_info or not price_info[0]:
            continue
        close_price = row["close_price"]
        if not close_price or close_price <= 0:
            continue
        current_price, currency = price_info
        if price_in_major_unit(close_price, currency) < PREDICTED_MOVERS_MIN_PRICE:
            continue
        predicted_mid = (row["price_q10"] + row["price_q90"]) / 2.0
        predicted_move_pct = (predicted_mid - close_price) / close_price * 100.0
        results.append({
            "ticker": ticker,
            "company_name": company_names.get(ticker),
            "current_price": current_price,
            "currency": currency,
            "quant_signals_date": row["date"],
            "close_price": row["close_price"],
            "price_q10": row["price_q10"],
            "price_q90": row["price_q90"],
            "predicted_mid": predicted_mid,
            "predicted_move_pct": predicted_move_pct,
        })

    if sort_mode == SORT_GAINERS:
        results.sort(key=lambda r: r["predicted_move_pct"], reverse=True)
    elif sort_mode == SORT_LOSERS:
        results.sort(key=lambda r: r["predicted_move_pct"])
    else:
        results.sort(key=lambda r: abs(r["predicted_move_pct"]), reverse=True)

    return results[:limit]


def log_predictions(tickers: Optional[list[str]] = None) -> int:
    """Logs today's quantile prediction for each Portfolio and Watchlist ticker into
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
                   (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q90, target_date, scope)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["ticker"], row["date"], now_ts, row["close_price"],
                 row["price_q10"], row["price_q90"], target_date, scope_by_ticker.get(row["ticker"])),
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


def backfill_actual_outcomes() -> int:
    """Resolves every predicted_movers_history row whose target_date has passed, using the
    first quant_signals close on/after target_date (mirrors bubble_radar_engine's resolution
    idiom) — scans the whole unresolved set each run, not just the newest (mirrors
    bull_bear_trap_engine's catch-up discipline)."""
    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pending = get_unresolved_predicted_movers(cutoff)
    if not pending:
        return 0

    conn = None
    payloads: list[tuple[int, float, str, int, int]] = []
    try:
        conn = get_connection()
        for row in pending:
            future = get_first_close_on_or_after(conn, row["ticker"], row["target_date"])
            if not future or future["close_price"] is None:
                continue
            actual_price = future["close_price"]
            actual_date = future["date"]
            close_price = row["close_price"]
            predicted_mid = (row["price_q10"] + row["price_q90"]) / 2.0
            direction_correct = 1 if np.sign(predicted_mid - close_price) == np.sign(actual_price - close_price) and actual_price != close_price else 0
            within_band_correct = 1 if row["price_q10"] <= actual_price <= row["price_q90"] else 0
            payloads.append((row["id"], actual_price, actual_date, direction_correct, within_band_correct))
    except Exception as e:
        logger.error("backfill_actual_outcomes failed while resolving actuals: %s", e)
    finally:
        if conn:
            conn.close()

    batch_update_predicted_movers_actuals(payloads)
    return len(payloads)


def get_accuracy_summary(scope: str = SCOPE_PORTFOLIO) -> dict:
    data = get_predicted_movers_accuracy(scope)
    tickers = [r["ticker"] for r in data.get("by_ticker", [])]
    names = get_company_names(tickers) if tickers else {}
    for row in data.get("by_ticker", []):
        row["company_name"] = names.get(row["ticker"])
    return data
