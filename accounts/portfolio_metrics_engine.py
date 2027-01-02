import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from accounts.accounts_engine import (
    _EPS, _fx, _gross_base, AccountInputs, account_summary, derive_account_holdings,
    holdings_with_market_value, read_account_inputs, refresh_performance_cache, scraped_price_performance,
    total_value,
)
from helpers.read_failure_helpers import note_read_failure, track_read_failures
from helpers.cache_refresh_helpers import request_cache_refresh
from config import BASE_CURRENCY
from constants import PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS, PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS
from db.database import get_connection
from db.account_store import (
    get_account, get_accounts, get_all_holding_price_limits, get_holding_price_limits_for_ticker,
    get_performance_cache, get_price_history, get_value_history, get_value_history_currency,
    get_watchlist_items, ledger_revision, snapshot_revision, upsert_holding_price_limit,
)
from helpers.portfolio_service import get_rate_to_base, persisted_fx_reads
from markets.market_pulse import QuoteSessionJudge
from accounts.treasury_bill_engine import daily_accretion_change, get_treasury_bill_by_ticker, parse_tbill_buy_txn_id
from utils import normalize_ticker, upcoming_iso_date

logger = logging.getLogger(__name__)


def _stock_signals_map(tickers: list) -> dict:
    """Batched stock_signals lookup keyed by ticker, for the technicals holdings_with_metrics_all_accounts() needs."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(tickers))
        cursor.execute(
            f"""SELECT ticker, quote_type, rsi_14, trend_50d, trend_200d, next_earnings_date
                FROM stock_signals WHERE ticker IN ({placeholders})""",
            tickers
        )
        return {r["ticker"]: dict(r) for r in cursor.fetchall()}
    except Exception as e:
        logger.error("Failed to load stock_signals map: %s", e)
        note_read_failure("stock_signals technicals")
        return {}
    finally:
        if conn:
            conn.close()


def _market_pulse_change_map(tickers: list) -> dict:
    """Batched market_pulse_cache change_pts/change_pct/extended_* lookup, mirroring
    current_price_map()'s own market_pulse_cache query style. extended_change_pct/extended_session
    are kept separate from change_pts/change_pct rather than merged, per the "never mix session
    data" rule — change_pts/change_pct are always the settled regular-session delta, and None when they
    were fetched before the ticker's last completed session (an earlier day's move)."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(tickers))
        judge = QuoteSessionJudge(tickers)
        cursor.execute(
            f"""SELECT p.ticker, p.change_pts, p.change_pct, p.last_updated, p.extended_change_pct, p.extended_session, p.extended_quote_time, s.currency
                FROM market_pulse_cache p LEFT JOIN stock_signals s ON s.ticker = p.ticker WHERE p.ticker IN ({placeholders})""",
            tickers
        )
        rows = cursor.fetchall()
        old = {r["ticker"] for r in rows if judge.change_is_old(r["ticker"], r["currency"], r["last_updated"])}
        return {
            r["ticker"]: {
                "change_pts": None if r["ticker"] in old else r["change_pts"],
                "change_pct": None if r["ticker"] in old else r["change_pct"],
                "extended_change_pct": r["extended_change_pct"],
                "extended_session": r["extended_session"],
                "extended_quote_time": r["extended_quote_time"],
            }
            for r in rows
        }
    except Exception as e:
        logger.error("Failed to load market_pulse_cache change map: %s", e)
        note_read_failure("market_pulse_cache changes")
        return {}
    finally:
        if conn:
            conn.close()


def _dividends_by_ticker(transactions: list) -> dict:
    """Sum of _gross_base() over Dividend transactions, grouped by ticker."""
    totals: dict = {}
    for txn in transactions:
        if txn["txn_type"] == "Dividend" and txn["ticker"]:
            totals[txn["ticker"]] = totals.get(txn["ticker"], 0.0) + _gross_base(txn)
    return {t: round(v, 2) for t, v in totals.items()}


def holdings_with_metrics_all_accounts() -> dict:
    """One row per (account_id, ticker) across every non-deleted Trading account — the Home
    Assistant integration's Phase 3 per-holding sensor data source. Reuses
    holdings_with_market_value() per account rather than rewriting the ledger math, then enriches
    each row with native price, stock_signals technicals, 24h change, dividends, and stored price
    limits. Holdings are deliberately NOT merged across accounts — the same ticker held in two
    accounts produces two separate rows, matching how the Home Assistant integration surfaces
    each account as its own device."""
    accounts = _trading_accounts()
    account_inputs = read_account_inputs(accounts)
    account_holdings: dict = {}
    all_tickers: set = set()
    price_map: dict = {}
    for acc in accounts:
        inputs = account_inputs[acc["id"]]
        holdings = holdings_with_market_value(acc["id"], inputs)
        account_holdings[acc["id"]] = holdings
        all_tickers.update(h["ticker"] for h in holdings)
        price_map.update(inputs.prices)

    signals_map = _stock_signals_map(list(all_tickers))
    pulse_map = _market_pulse_change_map(list(all_tickers))
    limits_map = get_all_holding_price_limits()

    rows = []
    for acc in accounts:
        account_id = acc["id"]
        dividends_by_ticker = _dividends_by_ticker(account_inputs[account_id].transactions)
        for h in account_holdings[account_id]:
            ticker = h["ticker"]
            priced = price_map.get(ticker)
            has_price = bool(priced and priced[0])
            native_price, native_currency = priced if has_price else (None, h["currency"])
            market_price_in_base = None
            if native_price is not None:
                price_rate = get_rate_to_base(native_currency)
                if price_rate is not None:
                    market_price_in_base = round(native_price * price_rate, 4)
            signals = signals_map.get(ticker, {})
            pulse = pulse_map.get(ticker, {})
            limits = limits_map.get((account_id, ticker), {})
            low_limit = limits.get("low_limit")
            high_limit = limits.get("high_limit")
            gain_value = round(h["market_value"] - h["total_investment"], 2)
            tbill_txn_id = parse_tbill_buy_txn_id(ticker)
            asset_class = signals.get("quote_type")
            market_change_24h = pulse.get("change_pts")
            market_change_pct_24h = pulse.get("change_pct")
            extended_session = pulse.get("extended_session")
            pre_market_change_pct = pulse.get("extended_change_pct") if extended_session == "pre" else None
            post_market_change_pct = pulse.get("extended_change_pct") if extended_session == "post" else None
            extended_quote_time = pulse.get("extended_quote_time") if extended_session in ("pre", "post") else None
            if tbill_txn_id is not None:
                asset_class = "Fixed Income"
                bill = get_treasury_bill_by_ticker(ticker)
                if bill:
                    today = datetime.now(timezone.utc).date().isoformat()
                    market_change_24h, market_change_pct_24h = daily_accretion_change(bill, today)
            rows.append({
                "account_id": account_id,
                "account_name": acc["name"],
                "ticker": ticker,
                "company_name": h["company_name"],
                "shares": h["shares"],
                "currency_asset": h["currency"],
                "currency_base": BASE_CURRENCY,
                "market_price": native_price,
                "market_price_currency": native_currency,
                "market_price_in_base_currency": market_price_in_base,
                "average_buy_price": h["buy_price"],
                "average_buy_price_currency": BASE_CURRENCY,
                "market_value": h["market_value"],
                "total_investment": h["total_investment"],
                "gain_value": gain_value,
                "gain_value_currency": BASE_CURRENCY,
                "gain_pct": h["performance_pct"],
                "profit_and_loss": gain_value,
                "accumulated_dividends": dividends_by_ticker.get(ticker, 0.0),
                "accumulated_dividends_currency": BASE_CURRENCY,
                "trend_vs_buy": "up" if (market_price_in_base is not None and h["buy_price"] and market_price_in_base >= h["buy_price"]) else "down",
                "asset_class": asset_class,
                "data_source": "TBILL" if tbill_txn_id is not None else "YAHOO",
                "market_change_24h": market_change_24h,
                "market_change_pct_24h": market_change_pct_24h,
                "pre_market_change_pct": pre_market_change_pct,
                "post_market_change_pct": post_market_change_pct,
                "extended_quote_time": extended_quote_time,
                "rsi": signals.get("rsi_14"),
                "trend_50d": signals.get("trend_50d"),
                "trend_200d": signals.get("trend_200d"),
                "next_earnings_date": upcoming_iso_date(signals.get("next_earnings_date")),
                "priced_at_cost": h["priced_at_cost"],
                "allocation_pct": h["allocation_pct"],
                "low_limit": low_limit,
                "low_limit_set": low_limit is not None,
                "low_limit_reached": bool(low_limit is not None and native_price is not None and native_price <= low_limit),
                "high_limit": high_limit,
                "high_limit_set": high_limit is not None,
                "high_limit_reached": bool(high_limit is not None and native_price is not None and native_price >= high_limit),
            })
    return {"base_currency": BASE_CURRENCY, "holdings": rows}


def set_holding_price_limit(account_id: int, ticker: str, *, source: str = "dashboard", **fields) -> None:
    """Thin wrapper so api/routes_accounts.py never calls account_store directly, matching the
    existing convention (list-with-metrics/portfolio-totals routes always call the engine layer).
    Only forwards the kwarg(s) the caller actually passed, so setting one limit never clears the
    other — see account_store.upsert_holding_price_limit()'s partial-update semantics."""
    fields["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    upsert_holding_price_limit(account_id, ticker, source=source, **fields)


class PositionTargetError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def position_target_ticker(account_id: int, raw_ticker: str) -> str:
    """Normalised ticker when the account may carry a Position Target for it; PositionTargetError (HTTP status, fixed text) otherwise."""
    acc = get_account(account_id)
    if acc is None:
        raise PositionTargetError(404, "Account not found.")
    if acc["account_type"] not in ("Trading", "Watchlist"):
        raise PositionTargetError(400, "Position Targets are only available on Trading and Watchlist accounts.")
    ticker = normalize_ticker(raw_ticker)
    if acc["account_type"] == "Watchlist":
        known = any(item["ticker"] == ticker for item in get_watchlist_items(acc["id"]))
    else:
        known = ticker in derive_account_holdings(acc["id"])
    if not known:
        raise PositionTargetError(404, "Ticker is not held in or watched by this account.")
    return ticker


def set_position_target(account_id: int, raw_ticker: str, *, source: str = "dashboard", **fields) -> str:
    """The one Position Target write path (POST /api/accounts/holding-price-limit and the MCP Server); fields holds only the limits and Reset when reached flags to change, None clears a limit."""
    ticker = position_target_ticker(account_id, raw_ticker)
    if any(fields.get(c) is not None and fields[c] <= 0 for c in ("low_limit", "high_limit")):
        raise PositionTargetError(400, "A price limit must be greater than zero; send null to clear it.")
    merged = {**get_holding_price_limits_for_ticker(ticker).get(account_id, {}), **fields}
    low, high = merged.get("low_limit"), merged.get("high_limit")
    if low is not None and high is not None and low >= high:
        raise PositionTargetError(400, "The low limit must be below the high limit.")
    set_holding_price_limit(account_id, ticker, source=source, **fields)
    return ticker


def _trading_accounts() -> list:
    return [a for a in get_accounts() if a["account_type"] == "Trading"]


def portfolio_totals() -> dict:
    """Aggregates live figures across every non-deleted Trading account — the Home Assistant
    portfolio-summary sensor's data source. Zero Trading accounts (fresh install) returns an
    all-zero/None shape rather than raising or dividing by zero."""
    accounts = _trading_accounts()
    result = {
        "account_count": len(accounts),
        "base_currency": BASE_CURRENCY,
        "as_of": time.time(),
        "current_value": 0.0,
        "total_investment": 0.0,
        "portfolio_gain": 0.0,
        "portfolio_gain_pct": None,
        "portfolio_gain_fx": 0.0,
        "portfolio_gain_fx_pct": None,
        "unrealized_pnl": 0.0,
        "unrealized_pnl_pct": None,
        "twr_pct": None,
        "twr_fx_pct": None,
        "portfolio_dividends": 0.0,
    }
    if not accounts:
        return result

    account_ids = [a["id"] for a in accounts]
    account_inputs = read_account_inputs(accounts)
    current_value = sum(total_value(aid, account_inputs[aid]) or 0.0 for aid in account_ids)
    total_investment = 0.0
    unrealized = 0.0
    dividends = 0.0
    for aid in account_ids:
        for row in holdings_with_market_value(aid, account_inputs[aid]):
            total_investment += row["total_investment"]
            unrealized += row["market_value"] - row["total_investment"]
        dividends += account_summary(aid, account_inputs[aid]).get("dividend", 0.0)

    gain_ex_fx, gain_actual = portfolio_gain_fx_decomposition(account_ids, account_inputs)

    result["current_value"] = round(current_value, 2)
    result["total_investment"] = round(total_investment, 2)
    result["portfolio_gain"] = round(gain_ex_fx, 2)
    result["portfolio_gain_fx"] = round(gain_actual, 2)
    result["unrealized_pnl"] = round(unrealized, 2)
    result["portfolio_dividends"] = round(dividends, 2)
    if total_investment:
        result["portfolio_gain_pct"] = round(gain_ex_fx / total_investment * 100, 2)
        result["portfolio_gain_fx_pct"] = round(gain_actual / total_investment * 100, 2)
        result["unrealized_pnl_pct"] = round(unrealized / total_investment * 100, 2)
    histories = {aid: get_value_history(aid) for aid in account_ids}
    result["twr_pct"] = portfolio_twr_ex_fx(account_ids, histories)
    result["twr_fx_pct"] = portfolio_twr_fx(account_ids, histories)
    return result


_HELD_TRADING_TICKERS_SQL = (
    "SELECT DISTINCT t.ticker FROM account_transactions t JOIN accounts a ON a.id = t.account_id "
    "WHERE a.account_type = 'Trading' AND a.deleted_at IS NULL AND t.ticker IS NOT NULL"
)

_totals_cache_lock = threading.Lock()
_totals_cache: Optional[tuple] = None
_TOTALS_REFRESH_KEY = "portfolio_totals"


def _totals_price_fingerprint() -> Optional[tuple]:
    """Newest write time of every price and FX quote portfolio_totals() can read; None when it cannot be read."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*), MAX(last_updated) FROM market_pulse_cache WHERE ticker IN ({_HELD_TRADING_TICKERS_SQL})")
        pulse = tuple(cursor.fetchone())
        cursor.execute(f"SELECT COUNT(*), MAX(last_updated) FROM stock_signals WHERE ticker IN ({_HELD_TRADING_TICKERS_SQL})")
        signals = tuple(cursor.fetchone())
        cursor.execute("SELECT MAX(fx_updated_at) FROM market_pulse_cache")
        fx = cursor.fetchone()[0]
        return pulse, signals, fx
    except Exception as e:
        logger.error("Failed to read the portfolio totals cache fingerprint: %s", e)
        return None
    finally:
        if conn:
            conn.close()


def _totals_key() -> Optional[tuple]:
    revision = ledger_revision()
    snapshots = snapshot_revision()
    fingerprint = _totals_price_fingerprint()
    if fingerprint is None:
        return None
    return (revision, datetime.now(timezone.utc).date().isoformat(), (snapshots, fingerprint))


def _compute_and_store_totals(key: tuple) -> dict:
    global _totals_cache
    started = time.monotonic()
    with track_read_failures() as failures:
        result = portfolio_totals()
    if failures:
        logger.warning("Portfolio totals not cached: degraded read of %s", ", ".join(sorted(set(failures))))
        return result
    if result["account_count"]:
        with _totals_cache_lock:
            _totals_cache = (key, started, result)
    return result


def refresh_portfolio_totals() -> bool:
    """Recomputes and stores the answer unless it is already current; for work off the request path, reading the persisted FX quote as the endpoint does."""
    key = _totals_key()
    if key is None:
        return False
    with _totals_cache_lock:
        cached = _totals_cache
    if cached and cached[0] == key and time.monotonic() - cached[1] < PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS:
        return True
    with persisted_fx_reads():
        _compute_and_store_totals(key)
    # A degraded or empty answer is not stored: report failure so the refresh coordinator backs off before retrying.
    with _totals_cache_lock:
        return _totals_cache is not cached


def queue_portfolio_totals_refresh() -> None:
    request_cache_refresh(_TOTALS_REFRESH_KEY, refresh_portfolio_totals)


def cached_portfolio_totals() -> dict:
    """Reuses portfolio_totals() until a ledger write or a new UTC day; a price, FX or nightly-snapshot change, or an expired answer, is served (up to the stale limit) while a background recompute runs (LR-10)."""
    key = _totals_key()
    if key is None:
        return portfolio_totals()
    with _totals_cache_lock:
        cached = _totals_cache
    if cached:
        cached_key, computed_at, result = cached
        age = time.monotonic() - computed_at
        if cached_key == key and age < PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS:
            return result
        if cached_key[:2] == key[:2] and age < PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS:
            queue_portfolio_totals_refresh()
            return result
    return _compute_and_store_totals(key)


def invalidate_portfolio_totals_cache() -> None:
    global _totals_cache
    with _totals_cache_lock:
        _totals_cache = None
    invalidate_holdings_list_cache()


_holdings_cache_lock = threading.Lock()
_holdings_cache: Optional[tuple] = None
_HOLDINGS_REFRESH_KEY = "holdings_list"


def _holdings_fingerprint() -> Optional[tuple]:
    """Everything holdings_with_metrics_all_accounts() reads besides the ledger, in a few aggregate queries: the held tickers' price, change and extended-session columns, their stock_signals write times, the newest FX quote and the Position Target limits; None when it cannot be read."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*), MAX(last_updated), TOTAL(price), TOTAL(change_pts), TOTAL(change_pct), COUNT(extended_session), "
            "TOTAL(extended_session = 'pre'), TOTAL(extended_change_pct), TOTAL(extended_quote_time) "
            f"FROM market_pulse_cache WHERE ticker IN ({_HELD_TRADING_TICKERS_SQL})")
        pulse = tuple(cursor.fetchone())
        cursor.execute(f"SELECT COUNT(*), MAX(last_updated) FROM stock_signals WHERE ticker IN ({_HELD_TRADING_TICKERS_SQL})")
        signals = tuple(cursor.fetchone())
        cursor.execute("SELECT MAX(fx_updated_at) FROM market_pulse_cache")
        fx = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*), MAX(updated_at), TOTAL(low_limit), TOTAL(high_limit) FROM holding_price_limits")
        limits = tuple(cursor.fetchone())
        return limits, (pulse, signals, fx)
    except Exception as e:
        logger.error("Failed to read the holdings list cache fingerprint: %s", e)
        return None
    finally:
        if conn:
            conn.close()


def _holdings_key() -> Optional[tuple]:
    """(ledger revision, UTC day, limits) must match to serve a cached answer without a recompute; the price, change, signals and FX part may differ while a refresh runs."""
    fingerprint = _holdings_fingerprint()
    if fingerprint is None:
        return None
    limits, prices = fingerprint
    return (ledger_revision(), datetime.now(timezone.utc).date().isoformat(), limits, prices)


def _compute_and_store_holdings(key: tuple) -> dict:
    global _holdings_cache
    started = time.monotonic()
    with track_read_failures() as failures:
        result = holdings_with_metrics_all_accounts()
    if failures:
        logger.warning("Holdings list not cached: degraded read of %s", ", ".join(sorted(set(failures))))
        return result
    if result["holdings"]:
        with _holdings_cache_lock:
            _holdings_cache = (key, started, result)
    return result


def refresh_holdings_list() -> bool:
    """Recomputes and stores the answer unless it is already current; for work off the request path, reading the persisted FX quote as the endpoint does."""
    key = _holdings_key()
    if key is None:
        return False
    with _holdings_cache_lock:
        cached = _holdings_cache
    if cached and cached[0] == key and time.monotonic() - cached[1] < PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS:
        return True
    with persisted_fx_reads():
        _compute_and_store_holdings(key)
    # A degraded or empty answer is not stored: report failure so the refresh coordinator backs off before retrying.
    with _holdings_cache_lock:
        return _holdings_cache is not cached


def queue_holdings_list_refresh() -> None:
    request_cache_refresh(_HOLDINGS_REFRESH_KEY, refresh_holdings_list)


def cached_holdings_list() -> dict:
    """Reuses holdings_with_metrics_all_accounts() until a ledger write, a new UTC day or a Position Target change; a price, change, signals or FX change, or an answer older than the fresh limit, is served (up to the stale limit) while a background recompute runs. Both limits are the portfolio totals cache's."""
    key = _holdings_key()
    if key is None:
        return holdings_with_metrics_all_accounts()
    with _holdings_cache_lock:
        cached = _holdings_cache
    if cached:
        cached_key, computed_at, result = cached
        age = time.monotonic() - computed_at
        if cached_key == key and age < PORTFOLIO_TOTALS_CACHE_MAX_AGE_SECONDS:
            return result
        if cached_key[:3] == key[:3] and age < PORTFOLIO_TOTALS_STALE_MAX_AGE_SECONDS:
            queue_holdings_list_refresh()
            return result
    return _compute_and_store_holdings(key)


def invalidate_holdings_list_cache() -> None:
    global _holdings_cache
    with _holdings_cache_lock:
        _holdings_cache = None


def account_metrics_list(refresh_missing: bool = True) -> dict:
    """Per-Trading-account metrics for the Home Assistant per-account sensor set — reads every
    field from the single `account_performance_cache` snapshot (lazily refreshed like the
    live-performance endpoint) so the whole response is consistent as of one point in time.
    `refresh_missing=False` is for read-only callers (the MCP Server): an account with no
    snapshot row yet returns null metrics instead of writing the row."""
    accounts = []
    for acc in _trading_accounts():
        account_id = acc["id"]
        cached = get_performance_cache(account_id)
        if cached is None and refresh_missing:
            refresh_performance_cache(account_id)
            cached = get_performance_cache(account_id)
        cached = cached or {}
        accounts.append({
            "account_id": account_id,
            "name": acc["name"],
            "cash_balance": cached.get("cash_balance"),
            "equity_value": cached.get("equity_value"),
            "unrealized_pnl": cached.get("unrealized_pnl"),
            "realized_pnl": cached.get("realized_pnl"),
            "dividend_income": cached.get("dividend_income"),
            "interest_income": cached.get("interest_income"),
            "gain_1d": cached.get("return_1d"),
            "gain_1w": cached.get("return_1w"),
            "gain_1m": cached.get("return_1m"),
            "gain_3m": cached.get("return_3m"),
            "gain_1y": cached.get("return_1y"),
            "mwrr_pct": cached.get("mwrr"),
            "priced_at_cost_count": cached.get("priced_at_cost_count"),
        })
    return {"base_currency": BASE_CURRENCY, "accounts": accounts}


def account_day_pnl() -> dict:
    """Last regular session's move per Trading account; None (tickers in `unavailable`) when any position lacks a day change or FX rate, never a partial sum."""
    holdings = holdings_with_metrics_all_accounts()["holdings"]
    result = {acc["id"]: {"day_pnl": 0.0, "unavailable": []} for acc in _trading_accounts()}
    for h in holdings:
        entry = result.setdefault(h["account_id"], {"day_pnl": 0.0, "unavailable": []})
        change = h["market_change_24h"]
        rate = None if change is None or h["priced_at_cost"] else get_rate_to_base(h["market_price_currency"])
        if rate is None:
            entry["unavailable"].append(h["ticker"])
        else:
            entry["day_pnl"] += change * h["shares"] * rate
    return {
        account_id: {"day_pnl": None if entry["unavailable"] else round(entry["day_pnl"], 2), "unavailable": entry["unavailable"]}
        for account_id, entry in result.items()
    }


def _other_accounts() -> list:
    return [a for a in get_accounts() if a["account_type"] in ("Pension", "House")]


def other_accounts_list() -> dict:
    """Per-Pension/House-account current value for the Home Assistant Phase 4 sensor set.
    `current_value` deliberately uses `account_summary()`'s `equity_value` rather than
    `total_value()` — for House, `total_value()` adds `cash_balance()`, which starts from
    `initial_cash` (the purchase price memo, not real cash), double-counting it against the
    scraped valuation. `GET /accounts` already sources its own House/Pension tile figure the
    same way (`account_summary(id).get("equity_value")`), so this stays consistent with it."""
    accounts = []
    others = _other_accounts()
    account_inputs = read_account_inputs(others)
    for acc in others:
        account_id = acc["id"]
        summary = account_summary(account_id, account_inputs[account_id])
        history = get_price_history(account_id)
        accounts.append({
            "account_id": account_id,
            "name": acc["name"],
            "account_type": acc["account_type"],
            "currency": acc["currency"],
            "current_value": summary.get("equity_value", 0.0),
            "performance": scraped_price_performance(account_id),
            "last_updated": history[-1]["price_date"] if history else None,
        })
    return {"base_currency": BASE_CURRENCY, "accounts": accounts}


def _avg_purchase_fx_rate(transactions: list, tickers: set) -> dict:
    """Purchase-quantity-weighted-average `exchange_rate` across still-open Buy legs, per ticker —
    isolates the FX rate actually paid at purchase, as opposed to today's live rate."""
    weighted: dict[str, float] = {}
    qty_total: dict[str, float] = {}
    for txn in transactions:
        ticker = txn["ticker"]
        if txn["txn_type"] != "Buy" or ticker not in tickers:
            continue
        qty = txn["quantity"] or 0.0
        weighted[ticker] = weighted.get(ticker, 0.0) + qty * _fx(txn)
        qty_total[ticker] = qty_total.get(ticker, 0.0) + qty
    return {t: (weighted[t] / qty_total[t]) for t in tickers if qty_total.get(t)}


def portfolio_gain_fx_decomposition(account_ids: list, account_inputs: Optional[dict] = None) -> tuple:
    """Decomposes OPEN-holdings unrealized gain, summed in BASE_CURRENCY across account_ids, into
    (gain_ex_fx, gain_actual). gain_actual re-derives unrealized_pnl()'s math (today's live FX
    rate); gain_ex_fx re-expresses today's market value using each holding's own purchase-
    quantity-weighted-average exchange rate instead, isolating the equity-only return. Unpriced
    holdings are excluded from both legs, matching holdings_with_market_value()'s own behaviour."""
    gain_ex_fx = 0.0
    gain_actual = 0.0
    for aid in account_ids:
        inputs = account_inputs[aid] if account_inputs else AccountInputs(aid)
        holdings = derive_account_holdings(aid, inputs)
        if not holdings:
            continue
        prices = inputs.prices
        avg_fx = _avg_purchase_fx_rate(inputs.transactions, set(holdings.keys()))
        for ticker, h in holdings.items():
            total_investment = h["accounts"][0]["total_investment"]
            priced = prices.get(ticker)
            if not priced or not priced[0]:
                continue
            price, currency = priced
            shares = h["global_shares"]
            rate = get_rate_to_base(currency)
            if rate is None:
                continue
            market_value = shares * price * rate
            gain_actual += market_value - total_investment
            purchase_fx = avg_fx.get(ticker, rate)
            market_value_ex_fx = shares * price * purchase_fx
            gain_ex_fx += market_value_ex_fx - total_investment
    return gain_ex_fx, gain_actual


def _chain_link_twr(series: list) -> Optional[float]:
    """Shared chain-linking core for portfolio_twr_fx()/portfolio_twr_ex_fx(). `series` is a list of
    (date, total_value, net_contributions) tuples, sorted by date. Sub-periods whose starting value
    is ~0 are skipped rather than included as 0% or blown up by near-zero division. Fewer than 2
    points → None (not 0%)."""
    if len(series) < 2:
        return None
    growth = 1.0
    counted = 0
    for (_prev_date, v_start, nc_start), (_date, v_end, nc_end) in zip(series, series[1:]):
        if abs(v_start) < _EPS:
            continue
        flow = nc_end - nc_start
        sub_return = (v_end - v_start - flow) / v_start
        growth *= (1.0 + sub_return)
        counted += 1
    if not counted:
        return None
    return round((growth - 1.0) * 100, 2)


def _merge_value_history(account_ids: list, histories: Optional[dict] = None) -> list:
    """Sums `total_value`/`net_contributions` across accounts per date — a date missing from one
    account's history simply contributes 0 for it (not an inner join), so an account opened later
    still contributes from its own start date without distorting earlier dates. `histories` maps
    account id to its already-read value history."""
    by_date: dict[str, dict] = {}
    for aid in account_ids:
        for row in (histories[aid] if histories is not None else get_value_history(aid)):
            d = row["snapshot_date"]
            entry = by_date.setdefault(d, {"total_value": 0.0, "net_contributions": 0.0})
            entry["total_value"] += row["total_value"] or 0.0
            entry["net_contributions"] += row["net_contributions"] or 0.0
    return [(d, by_date[d]["total_value"], by_date[d]["net_contributions"]) for d in sorted(by_date)]


def portfolio_twr_fx(account_ids: list, histories: Optional[dict] = None) -> Optional[float]:
    """True chain-linked Time-Weighted Return (%), 'actual/with-FX' variant, from the existing
    account_value_history table merged across account_ids."""
    series = _merge_value_history(account_ids, histories)
    return _chain_link_twr(series)


def portfolio_twr_ex_fx(account_ids: list, histories: Optional[dict] = None) -> Optional[float]:
    """FX-neutral TWR variant (%): synthesizes a total_value series where each currency's equity
    contribution is revalued at its own earliest-observed ('baseline') fx_rate instead of the
    fx_rate actually in effect on each date, isolating the equity-only return from FX movement.
    A date/holding with no currency-breakdown row (e.g. a ticker whose price history doesn't reach
    that far back) falls back to its actual (FX-inclusive) equity contribution for that slice rather
    than silently dropping to 0 — collapsing to 0 would fabricate a near-total-loss sub-period the
    first time coverage is incomplete, which previously drove the whole chain-linked result to -100%."""
    by_date_currency: dict[str, dict] = {}
    baseline_fx: dict[str, float] = {}
    baseline_date: dict[str, str] = {}
    covered_base_by_date: dict[str, float] = {}
    for aid in account_ids:
        for row in get_value_history_currency(aid):
            d, currency = row["snapshot_date"], row["currency"]
            entry = by_date_currency.setdefault(d, {})
            entry[currency] = entry.get(currency, 0.0) + (row["equity_value_native"] or 0.0)
            covered_base_by_date[d] = covered_base_by_date.get(d, 0.0) + (row["equity_value_base"] or 0.0)
            if currency not in baseline_date or d < baseline_date[currency]:
                baseline_date[currency] = d
                baseline_fx[currency] = row["fx_rate"]

    cash_and_contrib_by_date: dict[str, dict] = {}
    for aid in account_ids:
        for row in (histories[aid] if histories is not None else get_value_history(aid)):
            d = row["snapshot_date"]
            entry = cash_and_contrib_by_date.setdefault(
                d, {"cash_value": 0.0, "net_contributions": 0.0, "equity_value": 0.0}
            )
            entry["cash_value"] += row["cash_value"] or 0.0
            entry["net_contributions"] += row["net_contributions"] or 0.0
            entry["equity_value"] += row["equity_value"] or 0.0

    series = []
    for d in sorted(cash_and_contrib_by_date):
        cash = cash_and_contrib_by_date[d]["cash_value"]
        nc = cash_and_contrib_by_date[d]["net_contributions"]
        equity_actual = cash_and_contrib_by_date[d]["equity_value"]
        covered_ex_fx = sum(
            native * baseline_fx[currency]
            for currency, native in by_date_currency.get(d, {}).items()
        )
        uncovered_actual = equity_actual - covered_base_by_date.get(d, 0.0)
        equity_ex_fx = covered_ex_fx + uncovered_actual
        series.append((d, cash + equity_ex_fx, nc))
    return _chain_link_twr(series)
