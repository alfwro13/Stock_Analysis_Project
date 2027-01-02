# GUI name: "Accounts". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

import time_engine
from markets import market_session_helpers
from config import BASE_CURRENCY, HISTORICAL_DIR, PORTFOLIO_PATH, load_config
from db.helpers import get_mutual_fund_tickers, get_profile_names, parse_utc_epoch, resolve_live_price
from db.account_store import (
    add_price_history, add_transaction, add_watchlist_item, delete_stale_holding_price_limits, delete_transaction, get_account, get_accounts,
    get_pending_topup, get_price_as_of, get_price_history, get_transaction, get_transactions, get_transactions_by_account,
    get_value_history, get_value_history_currency, get_watchlist_account, get_watchlist_items, register_ledger_listener, resolve_pending_topup, update_account,
    update_transaction, upsert_performance_cache, upsert_value_snapshot,
    clear_history_rebuild,
    get_history_state,
    mark_history_rebuild_due,
    replace_value_snapshot_currencies,
    save_history_failed_nights,
    save_history_state,
    write_value_snapshots,
)
from db.database import get_connection
from backtesting.fx_conversion_helpers import cached_fx_close, fx_level_on
from helpers.portfolio_service import get_rate_to_base
from helpers.read_failure_helpers import note_read_failure, track_read_failures
from utils import contained_ticker_path, csv_safe_cell, has_cached_fundamentals, is_excluded_from_yahoo_fetch, is_synthetic_ticker, listing_name, normalize_ticker, ignored_tickers_set, safe_ticker_filename
from data_sources.yahoo_engine import yahoo_engine
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)

_EPS = 1e-9

HISTORY_REBUILD_ALERT_NIGHTS = 2

_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)

# See current_price_map()'s docstring — must comfortably exceed the ~1-2h gap between Crash &
# Moonshot's daily END_TIME cutoff and the nightly Quantamental Analysis Engine's stock_signals write.
_STOCK_SIGNALS_OVERRIDE_MIN_GAP_SECONDS = 6 * 3600


def is_unresolved_ticker(ticker: Optional[str]) -> bool:
    """Ghostfolio reports a raw asset UUID as `symbol` for custom/manual assets with no real market ticker."""
    return bool(ticker) and bool(_UUID_RE.match(ticker))


def resolve_watchlist_metadata(ticker: str) -> dict:
    """Authoritative per-ticker metadata for a watchlist insert; exchange always comes from time_engine, never Yahoo's free-text exchDisp."""
    info = yahoo_engine.get_ticker_info(ticker) or {}
    currency = info.get("currency")
    return {
        "company_name": listing_name(info, ticker),
        "currency": currency,
        "quote_type": info.get("quoteType"),
        "exchange": time_engine.ticker_exchange(ticker, currency) if currency else None,
    }


def add_watchlist_ticker(account_id: int, ticker: str, *, source: str = "dashboard", meta: Optional[dict] = None,
                         limits: Optional[dict] = None) -> Optional[int]:
    """The one insert of a validated ticker into the Watchlist account: metadata lookup (skipped when meta is given, so a caller can make the Yahoo call outside its lock), then the row and any Position Target limits in one commit; the item id, or None when the insert failed."""
    meta = resolve_watchlist_metadata(ticker) if meta is None else meta
    if limits:
        limits = {**limits, "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
    return add_watchlist_item(
        account_id, ticker, meta["company_name"], meta["currency"], meta["quote_type"], meta["exchange"], source=source, limits=limits,
    )


def queue_ticker_data(ticker: str, enqueue: Callable[..., None]) -> None:
    """Queues the missing profile, fundamentals+price, stock_signals row and forensic scores; the four gates are independent because a universe-scraped ticker has a profile but no fundamentals dump, and analysing it without one writes USD/EQUITY/Unknown defaults over the profile's real values."""
    if is_excluded_from_yahoo_fetch(ticker):
        return
    from data_engine import fetch_and_save_single_ticker, score_forensics_in_background
    from universe.profile_engine import update_single_profile
    from quant.quant_signals import QuantEngine

    if not _ticker_known(ticker):
        enqueue(update_single_profile, ticker)
    if not has_cached_fundamentals(ticker):
        enqueue(fetch_and_save_single_ticker, ticker)
    if not _has_stock_signals_row(ticker):
        enqueue(QuantEngine().analyze_ticker, ticker)
    if not _has_forensic_scores(ticker):
        enqueue(score_forensics_in_background, ticker)


def _ticker_known(ticker: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT 1 FROM asset_profiles WHERE ticker = ?", (ticker,)).fetchone()
        return row is not None
    except Exception as e:
        logger.error("_ticker_known check failed for %s: %s", ticker, e)
        return True
    finally:
        if conn:
            conn.close()


def _has_stock_signals_row(ticker: str) -> bool:
    """Distinct from _ticker_known() (asset_profiles) — a ticker can have a profile/parquet
    but still be missing from stock_signals if analyze_ticker() was never triggered for it,
    which silently hides it from the Portfolio/Watchlist pages (both filter FROM stock_signals)."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT 1 FROM stock_signals WHERE ticker = ?", (ticker,)).fetchone()
        return row is not None
    except Exception as e:
        logger.error("_has_stock_signals_row check failed for %s: %s", ticker, e)
        return True
    finally:
        if conn:
            conn.close()


def _has_forensic_scores(ticker: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT forensic_last_updated FROM stock_signals WHERE ticker = ?", (ticker,)).fetchone()
        return row is not None and row[0] is not None
    except Exception as e:
        logger.error("_has_forensic_scores check failed for %s: %s", ticker, e)
        return True
    finally:
        if conn:
            conn.close()


def _fx(txn) -> float:
    rate = txn["exchange_rate"]
    return rate if rate is not None else 1.0


def _fee_fx(txn) -> float:
    """The fee's own exchange rate, independent of the trade leg's `_fx()` — a fee can be billed in
    a different currency than the trade itself (e.g. an FX spread fee already quoted in GBP on a
    USD trade). Falls back to the trade's own rate when no fee-specific rate was resolved, which
    also keeps pre-migration rows (where `fee_exchange_rate` is NULL) behaving exactly as before."""
    rate = txn["fee_exchange_rate"]
    return rate if rate is not None else _fx(txn)


def _gross_base(txn) -> float:
    """Monetary value of a transaction in base currency (qty defaults to 1 for cash-type rows)."""
    qty = txn["quantity"] if txn["quantity"] is not None else 1.0
    price = txn["unit_price"] or 0.0
    return qty * price * _fx(txn)


def _cash_delta(txn) -> float:
    gross = _gross_base(txn)
    fee_base = (txn["fee"] or 0.0) * _fee_fx(txn)
    ttype = txn["txn_type"]
    if ttype in ("Buy", "Fee"):
        return -(gross + fee_base)
    if ttype in ("Sell", "Dividend", "Interest", "Cash", "Transfer"):
        return gross - fee_base
    return 0.0


def _ledger_for_account(account_id: int, as_of_date: Optional[str] = None, transactions: Optional[list] = None, with_names: bool = True):
    """Average-cost pass per ticker → (open_holdings, closed_positions, realized_total_base,
    realized_by_txn_id). `as_of_date` restricts the pass to transactions on/before that date (used
    by the historical backfill); `transactions` lets a caller reuse an already-fetched list across
    many dates. `realized_by_txn_id` keys each individual Sell row's own realized P&L by `id`, for
    callers (e.g. the CSV export) that want per-transaction rather than per-ticker figures. `with_names=False` skips the
    asset_profiles name lookup for valuation-only callers (the per-date backfill loops)."""
    by_ticker: dict[str, list] = {}
    for txn in (transactions if transactions is not None else get_transactions(account_id)):
        if as_of_date and txn["txn_date"] > as_of_date:
            continue
        if txn["txn_type"] not in ("Buy", "Sell") or not txn["ticker"]:
            continue
        by_ticker.setdefault(txn["ticker"], []).append(txn)

    open_holdings: dict[str, dict] = {}
    closed: list[dict] = []
    realized_total = 0.0
    realized_by_txn_id: dict[int, float] = {}
    names: dict[str, Optional[str]] = {}

    for ticker, rows in by_ticker.items():
        shares = 0.0
        cost_base = 0.0
        realized = 0.0
        bought = 0.0
        sold = 0.0
        currency = None
        company = None
        pence = False
        for txn in rows:
            qty = txn["quantity"] or 0.0
            unit = txn["unit_price"] or 0.0
            fx = _fx(txn)
            currency = txn["currency"] or currency
            company = txn["company_name"] or company
            pence = bool(txn["price_in_pence"]) or pence
            if txn["txn_type"] == "Buy":
                cost_base += qty * unit * fx
                shares += qty
                bought += qty
            else:
                sell_realized = 0.0
                if shares > _EPS:
                    avg = cost_base / shares
                    sell_qty = min(qty, shares)
                    sell_realized = sell_qty * (unit * fx - avg)
                    realized += sell_realized
                    cost_base -= sell_qty * avg
                    shares -= sell_qty
                sold += qty
                realized_by_txn_id[txn["id"]] = round(sell_realized, 2)

        names[ticker] = company
        realized_total += realized
        if shares > 1e-6:
            open_holdings[ticker] = {
                "ticker": ticker,
                "company_name": company or ticker,
                "currency": currency,
                "price_in_pence": pence,
                "shares": round(shares, 6),
                "buy_price": round(cost_base / shares, 4),
                "total_investment": round(cost_base, 2),
            }
        if sold > _EPS:
            closed.append({
                "ticker": ticker,
                "company_name": company or ticker,
                "currency": currency,
                "bought_qty": round(bought, 6),
                "sold_qty": round(sold, 6),
                "remaining_qty": round(shares, 6),
                "realized_pnl": round(realized, 2),
                "first_date": rows[0]["txn_date"],
                "last_date": rows[-1]["txn_date"],
            })

    unnamed = [t for t, name in names.items() if not name or name.strip().casefold() == t.strip().casefold()]
    if unnamed and with_names:
        profile_names = get_profile_names(unnamed)
        for entry in (*open_holdings.values(), *closed):
            if entry["ticker"] in profile_names:
                entry["company_name"] = profile_names[entry["ticker"]]

    return open_holdings, closed, round(realized_total, 2), realized_by_txn_id


def clear_targets_of_closed_positions(account_id: int, record_changes: bool = True) -> None:
    """Position Targets exist only for what the account holds: a Trading account's targets for tickers its ledger no longer holds, and every target of a deleted account, are removed."""
    account = get_account(account_id)
    if account is None:
        delete_stale_holding_price_limits(account_id, (), "the account was deleted", record_changes=record_changes)
    elif account["account_type"] == "Trading":
        delete_stale_holding_price_limits(account_id, _ledger_for_account(account_id)[0], "the position is closed", record_changes=record_changes)


def clear_orphaned_position_targets() -> None:
    """One pass of the targets-follow-the-position rule over every account, for rows written before a ledger or Watchlist write could clear them."""
    for account in get_accounts(include_deleted=True):
        if account["deleted_at"] or account["account_type"] == "Trading":
            clear_targets_of_closed_positions(account["id"], record_changes=False)
        elif account["account_type"] == "Watchlist":
            watched = [item["ticker"] for item in get_watchlist_items(account["id"])]
            delete_stale_holding_price_limits(account["id"], watched, "the ticker left the Watchlist", record_changes=False)


register_ledger_listener(clear_targets_of_closed_positions)


class AccountInputs:
    """One account's row, transactions, ledger and prices, each read once; pass it as `inputs` when a computation needs several figures for the same account (LR-10: portfolio-totals read each of them four times)."""

    def __init__(self, account_id: int, account: Optional[dict] = None, transactions: Optional[list] = None):
        self.account_id = account_id
        self.account = get_account(account_id) if account is None else account
        self.transactions = transactions if transactions is not None else get_transactions(account_id) if self.account else []
        self._ledger = None
        self._prices = None
        self._read_together = None

    @property
    def ledger(self):
        if self._ledger is None:
            self._ledger = _ledger_for_account(self.account_id, transactions=self.transactions)
        return self._ledger

    @property
    def prices(self) -> dict:
        if self._prices is None:
            group = self._read_together or [self]
            priced = current_price_map(sorted({ticker for inputs in group for ticker in inputs.ledger[0]}))
            for inputs in group:
                inputs._prices = {ticker: priced[ticker] for ticker in inputs.ledger[0] if ticker in priced}
                inputs._read_together = None
        return self._prices


def read_account_inputs(accounts: list) -> dict:
    """account id -> AccountInputs of these get_accounts() rows, with one query for all transactions and one price read for all holdings."""
    transactions = get_transactions_by_account(acc["id"] for acc in accounts)
    inputs = {acc["id"]: AccountInputs(acc["id"], acc, transactions[acc["id"]]) for acc in accounts}
    for entry in inputs.values():
        entry._read_together = list(inputs.values())
    return inputs


def derive_account_holdings(account_id: Optional[int] = None, inputs: Optional[AccountInputs] = None) -> dict:
    """Current open holdings across one account (or all when account_id is None), keyed by ticker,
    in the portfolio.json shape (cost basis in BASE currency). `inputs` only applies to a single account."""
    if account_id is not None:
        sources = {account_id: inputs if inputs is not None else AccountInputs(account_id)}
    else:
        sources = read_account_inputs([acc for acc in get_accounts() if acc["account_type"] == "Trading"])

    result: dict[str, dict] = {}
    for aid, source in sources.items():
        acc = source.account
        if not acc:
            continue
        open_holdings = source.ledger[0]
        for ticker, holding in open_holdings.items():
            acc_entry = {
                "id": f"acct:{aid}",
                "name": acc["name"],
                "shares": holding["shares"],
                "buy_price": holding["buy_price"],
                "total_investment": holding["total_investment"],
            }
            entry = result.get(ticker)
            if entry is None:
                result[ticker] = {
                    "ticker": ticker,
                    "company_name": holding["company_name"],
                    "currency": holding["currency"],
                    "price_in_pence": holding["price_in_pence"],
                    "global_shares": holding["shares"],
                    "global_buy_price": holding["buy_price"],
                    "accounts": [acc_entry],
                }
            else:
                entry["accounts"].append(acc_entry)
                _recompute_globals(entry)
    return result


def closed_positions(account_id: int) -> list:
    _open, closed, _realized, _realized_by_txn = _ledger_for_account(account_id)
    return closed


def transaction_total_base(txn) -> float:
    """Total transaction value in BASE_CURRENCY (quantity * unit_price * exchange_rate). Surfaces
    the same conversion `_cash_delta` already does internally, so a ledger mixing GBp/USD/GBP rows
    can be read in one consistent currency on the Activities table and CSV export."""
    return round(_gross_base(txn), 2)


_CSV_EXPORT_TYPE_MAP = {"Buy": "ORDER", "Sell": "ORDER", "Cash": "TOP_UP", "Interest": "INTEREST_FROM_CASH", "Dividend": "DIVIDEND"}
_CSV_EXPORT_SHARE_TYPES = ("Buy", "Sell", "Dividend")


def export_transactions_csv(account_id: int) -> str:
    """Full transaction ledger as a CSV whose columns deliberately mirror the GIA-style file the
    Import from CSV control accepts (see assets/csv_import_format.md), so an export doubles as a
    practical backup/restore file rather than just a verification aid. `Stamp Duty` and `Dividend
    Withheld Tax Amount` aren't tracked as separate ledger fields, so both collapse into the single
    `Fee` column here — restoring via Import from CSV needs that header split back out by hand.
    `Fee`/`Transfer` rows have no GIA `Type` equivalent and are written as `FEE`/`TRANSFER`, which
    the importer skips on re-import exactly as it already skips `INTERNAL_TRANSFER`. `Position` is
    `closed` only once a ticker has been fully exited (no shares left) — blank otherwise, including
    while still partially held."""
    acc = get_account(account_id)
    if not acc:
        return ""
    transactions = get_transactions(account_id)
    _open_holdings, closed, _realized, realized_by_txn = _ledger_for_account(account_id)
    fully_exited = {c["ticker"] for c in closed if abs(c["remaining_qty"]) < 1e-6}

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Title", "Type", "Timestamp", "Account Currency", "Total Amount in Account Currency",
        "Buy / Sell", "Ticker", "ISIN", "Price per Share in Account Currency", "Fee", "Quantity",
        "Instrument Currency", "Price per Share", "Dividend Net Amount", "FX Rate", "Position",
        "Total Amount in Instrument Currency", "Realized P&L (Account Currency)", "Notes",
        "Account Name", "Transaction ID",
    ])
    for t in transactions:
        ttype = t["txn_type"]
        qty = t["quantity"]
        price = t["unit_price"]
        fee = t["fee"] or 0.0
        fx = _fx(t)
        is_share_row = ttype in _CSV_EXPORT_SHARE_TYPES
        qty_for_total = qty if qty is not None else 1.0

        writer.writerow([
            csv_safe_cell(t["company_name"] or t["notes"] or ""),
            _CSV_EXPORT_TYPE_MAP.get(ttype, ttype.upper()),
            datetime.strptime(t["txn_date"], "%Y-%m-%d").strftime("%d/%m/%Y"),
            csv_safe_cell(acc["currency"]),
            round(_gross_base(t), 4),
            "BUY" if ttype == "Buy" else ("SELL" if ttype == "Sell" else ""),
            csv_safe_cell(t["ticker"] or ""),
            csv_safe_cell(t["isin"] or ""),
            round(price * fx, 4) if is_share_row and price is not None else "",
            round(fee, 6),
            qty if qty is not None else "",
            csv_safe_cell(t["currency"] or ""),
            price if is_share_row and price is not None else "",
            round((qty or 0.0) * (price or 0.0) - fee, 4) if ttype == "Dividend" else "",
            fx,
            "closed" if t["ticker"] and t["ticker"] in fully_exited else "",
            round(qty_for_total * (price or 0.0), 4),
            realized_by_txn.get(t["id"], "") if ttype == "Sell" else "",
            csv_safe_cell(t["notes"] or ""),
            csv_safe_cell(acc["name"]),
            t["id"],
        ])
    return buf.getvalue()


def holdings_with_market_value(account_id: int, inputs: Optional[AccountInputs] = None, cached_rates: bool = False) -> list:
    """Open holdings for one account enriched with current price, market value, allocation %,
    and unrealized performance — shape required by the account detail page's Holdings table.
    `cached_rates` never fetches an exchange rate, for callers that render a page."""
    if inputs is None:
        inputs = AccountInputs(account_id)
    holdings = derive_account_holdings(account_id, inputs)
    if not holdings:
        return []
    prices = inputs.prices
    first_dates: dict[str, str] = {}
    for txn in inputs.transactions:
        if txn["txn_type"] == "Buy" and txn["ticker"]:
            first_dates.setdefault(txn["ticker"], txn["txn_date"])

    rows = []
    for ticker, h in holdings.items():
        total_investment = h["accounts"][0]["total_investment"]
        priced = prices.get(ticker)
        rate = get_rate_to_base(priced[1], cache_only=cached_rates) if priced and priced[0] else None
        has_price = rate is not None
        if has_price:
            price, currency = priced
            market_value = h["global_shares"] * price * rate
        else:
            market_value = total_investment
        rows.append({
            "ticker": ticker,
            "company_name": h["company_name"],
            "currency": h["currency"],
            "first_activity": first_dates.get(ticker),
            "shares": h["global_shares"],
            "buy_price": h["global_buy_price"],
            "market_value": round(market_value, 2),
            "total_investment": total_investment,
            "performance_pct": round((market_value / total_investment - 1) * 100, 2) if total_investment else 0.0,
            "priced_at_cost": not has_price,
        })

    total_value = sum(r["market_value"] for r in rows) or 1.0
    for r in rows:
        r["allocation_pct"] = round(r["market_value"] / total_value * 100, 2)
    return rows


def market_values_for_xray(account_id: Optional[int] = None) -> list:
    """Holdings for one Trading account, or all merged when account_id is None — feeds xray_engine."""
    holdings = derive_account_holdings(account_id)
    if not holdings:
        return []
    prices = current_price_map(list(holdings.keys()))
    rows = []
    for ticker, h in holdings.items():
        total_investment = sum(a["total_investment"] for a in h["accounts"])
        priced = prices.get(ticker)
        rate = get_rate_to_base(priced[1]) if priced and priced[0] else None
        has_price = rate is not None
        if has_price:
            price, currency = priced
            market_value = h["global_shares"] * price * rate
        else:
            price = None
            market_value = total_investment
        rows.append({
            "ticker": ticker,
            "company_name": h["company_name"],
            "currency": h["currency"],
            "shares": h["global_shares"],
            "market_price": price,
            "market_value": round(market_value, 2),
            "total_investment": round(total_investment, 2),
            "priced_at_cost": not has_price,
        })
    return rows


def stale_pricing_warning(holdings: list) -> Optional[str]:
    """Mirrors xray_engine's data_warnings pattern — surfaces holdings priced at cost basis
    instead of market value because no price data exists yet, so this is never silent."""
    unpriced = [h["ticker"] for h in holdings if h.get("priced_at_cost")]
    if not unpriced:
        return None
    from scheduling.scheduler_engine import next_run_text

    next_run = next_run_text("quant_analysis_job")
    return (
        f"{len(unpriced)} holding(s) priced at cost basis, not market value — price data missing for: "
        + ", ".join(unpriced[:5])
        + (f" and {len(unpriced) - 5} more" if len(unpriced) > 5 else "")
        + ". This resolves automatically after the next Quantamental Analysis Engine run"
        + (f" ({next_run})." if next_run else ".")
    )


def _recompute_globals(entry: dict) -> None:
    total_shares = sum(a.get("shares", 0.0) for a in entry["accounts"])
    total_inv = sum(a.get("total_investment", 0.0) for a in entry["accounts"])
    entry["global_shares"] = round(total_shares, 6)
    entry["global_buy_price"] = round(total_inv / total_shares, 4) if total_shares else 0.0


def _read_portfolio_json() -> dict:
    if not load_config().get("GHOSTFOLIO_ENABLED", False):
        return {}
    try:
        with open(PORTFOLIO_PATH, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def get_combined_holdings() -> dict:
    """Merge Ghostfolio holdings (portfolio.json) + built-in account holdings, keyed by ticker.
    Same ticker from both sources is summed and both account entries are listed (coexistence)."""
    combined: dict[str, dict] = {}

    for value in _read_portfolio_json().values():
        ticker = value.get("ticker")
        if not ticker:
            continue
        entry = {
            "ticker": ticker,
            "company_name": value.get("company_name", ticker),
            "currency": value.get("currency"),
            "price_in_pence": value.get("price_in_pence", False),
            "global_shares": value.get("global_shares", 0.0),
            "global_buy_price": value.get("global_buy_price", 0.0),
            "accounts": [dict(a) for a in value.get("accounts", [])],
        }
        if ticker in combined:
            _merge_into(combined[ticker], entry)
        else:
            combined[ticker] = entry

    for ticker, entry in derive_account_holdings(None).items():
        if ticker in combined:
            _merge_into(combined[ticker], entry)
        else:
            combined[ticker] = entry

    return combined


def position_target_accounts(user_asset: Optional[dict], on_watchlist: bool) -> list:
    """Ghostfolio-only holdings have no acct: id, so they get no row."""
    rows = []
    for account in (user_asset or {}).get("accounts", []):
        scope_id = account.get("id")
        if isinstance(scope_id, str) and scope_id.startswith("acct:"):
            rows.append({
                "account_id": int(scope_id[len("acct:"):]), "account_type": "Trading", "scope_id": scope_id,
                "name": account.get("name", "Unknown Account"), "shares": account.get("shares"),
            })
    watchlist = get_watchlist_account() if on_watchlist else None
    if watchlist:
        rows.append({
            "account_id": watchlist["id"], "account_type": "Watchlist", "scope_id": None,
            "name": watchlist["name"], "shares": None,
        })
    return rows


def _merge_into(base: dict, extra: dict) -> None:
    base["accounts"].extend(extra.get("accounts", []))
    _recompute_globals(base)
    if extra.get("price_in_pence"):
        base["price_in_pence"] = True


def cash_balance(account_id: int, inputs: Optional[AccountInputs] = None) -> float:
    if inputs is None:
        inputs = AccountInputs(account_id)
    acc = inputs.account
    if not acc:
        return 0.0
    balance = acc["initial_cash"] or 0.0
    for txn in inputs.transactions:
        if txn["update_cash"]:
            balance += _cash_delta(txn)
    return round(balance, 2)


def reconcile_cash(account_id: int, actual_balance: float) -> dict:
    """Books a 'Cash' adjustment transaction (tagged `is_adjustment`) for the difference between
    the ledger's computed cash_balance() and the real-world actual_balance the user reports —
    both already in BASE_CURRENCY, so no FX lookup is needed for the adjustment itself."""
    computed = cash_balance(account_id)
    delta = round(actual_balance - computed, 2)
    if abs(delta) < 0.005:
        return {"txn_id": None, "delta": 0.0, "computed_balance": computed}
    today = datetime.now(timezone.utc).date().isoformat()
    txn_id = add_transaction(
        account_id, "Cash", today, currency=BASE_CURRENCY, quantity=1, unit_price=delta,
        fee=0.0, exchange_rate=1.0, update_cash=True, notes="Reconciliation adjustment",
        is_adjustment=True,
    )
    return {"txn_id": txn_id, "delta": delta, "computed_balance": computed}


def _cash_balance_as_of(acc: dict, transactions: list, as_of_date: str) -> float:
    balance = acc["initial_cash"] or 0.0
    for txn in transactions:
        if txn["txn_date"] > as_of_date:
            continue
        if txn["update_cash"]:
            balance += _cash_delta(txn)
    return balance


_CONTRIBUTION_TYPES = ("Cash", "Transfer")


def net_contributions(account_id: int, inputs: Optional[AccountInputs] = None) -> float:
    """Cumulative money put into (or taken out of) the account — `initial_cash` plus every
    Cash/Transfer movement — deliberately excluding Buy/Sell/Dividend/Interest/Fee, which are
    investment activity rather than money moved in or out. Comparing this against equity+cash
    (`total_value`) shows at a glance whether the account is up or down versus what was put in."""
    if inputs is None:
        inputs = AccountInputs(account_id)
    acc = inputs.account
    if not acc:
        return 0.0
    total = acc["initial_cash"] or 0.0
    for txn in inputs.transactions:
        if txn["update_cash"] and txn["txn_type"] in _CONTRIBUTION_TYPES:
            total += _cash_delta(txn)
    return round(total, 2)


def _net_contributions_as_of(acc: dict, transactions: list, as_of_date: str) -> float:
    total = acc["initial_cash"] or 0.0
    for txn in transactions:
        if txn["txn_date"] > as_of_date:
            continue
        if txn["update_cash"] and txn["txn_type"] in _CONTRIBUTION_TYPES:
            total += _cash_delta(txn)
    return total


def cash_history(account_id: int) -> list:
    """Running cash balance after each cash-affecting transaction. The opening row (`txn_id=None`)
    is the account's `initial_cash` baseline, not a transaction — it has nothing to edit/delete."""
    acc = get_account(account_id)
    if not acc:
        return []
    balance = acc["initial_cash"] or 0.0
    opening_date = acc["opened_date"] or (acc["created_at"][:10] if acc["created_at"] else None)
    history = [{"date": opening_date, "balance": round(balance, 2), "txn_id": None, "txn_type": None}]
    for txn in get_transactions(account_id):
        if txn["update_cash"]:
            balance += _cash_delta(txn)
            history.append({
                "date": txn["txn_date"],
                "balance": round(balance, 2),
                "txn_id": txn["id"],
                "txn_type": txn["txn_type"],
            })
    return history


def create_transfer(
    from_account_id: int,
    to_account_id: int,
    amount: float,
    txn_date: str,
    fee: float = 0.0,
    notes: Optional[str] = None,
) -> dict:
    """Records a cash transfer as two linked `Transfer` rows — a negative leg on the source account
    and a positive leg on the destination — so each side's cash_balance() reflects it correctly with
    no special-cased sign logic (same convention as the `Cash` type: amount sign is the direction).
    The two rows reference each other via `linked_txn_id` so delete_transaction_with_pair() can keep
    them in sync; the pair is otherwise treated as immutable (edit by delete + recreate)."""
    from_acc = get_account(from_account_id)
    to_acc = get_account(to_account_id)
    if not from_acc or not to_acc:
        return {"error": "Account not found."}
    if from_account_id == to_account_id:
        return {"error": "Cannot transfer to the same account."}
    amount = abs(amount)

    out_id = add_transaction(
        from_account_id, "Transfer", txn_date, currency=from_acc["currency"],
        quantity=1, unit_price=-amount, fee=fee, exchange_rate=1.0,
        notes=notes or f"Transfer to {to_acc['name']}",
    )
    if out_id is None:
        return {"error": "Failed to record the outgoing transfer leg."}

    in_id = add_transaction(
        to_account_id, "Transfer", txn_date, currency=to_acc["currency"],
        quantity=1, unit_price=amount, fee=0.0, exchange_rate=1.0,
        notes=notes or f"Transfer from {from_acc['name']}", linked_txn_id=out_id,
    )
    if in_id is None:
        delete_transaction(out_id)
        return {"error": "Failed to record the incoming transfer leg."}

    update_transaction(out_id, linked_txn_id=in_id)
    return {"out_txn_id": out_id, "in_txn_id": in_id}


def delete_transaction_with_pair(txn_id: int) -> bool:
    """Deletes a transaction; if it is one leg of a Transfer, also deletes the linked sibling leg so
    a transfer is never left half-deleted (which would silently unbalance both accounts' cash)."""
    txn = get_transaction(txn_id)
    if txn is None:
        return False
    ok = delete_transaction(txn_id)
    if ok and txn["txn_type"] == "Transfer" and txn["linked_txn_id"]:
        delete_transaction(txn["linked_txn_id"])
    return ok


def current_price_map(tickers: list) -> dict:
    """Live-aware: prefers `market_pulse_cache`'s price over `stock_signals.current_price`
    unless the cache row is missing, or has fallen more than
    _STOCK_SIGNALS_OVERRIDE_MIN_GAP_SECONDS behind stock_signals' own last update — not gated by
    an absolute-age cutoff on market_pulse_cache itself, since the background jobs that keep it
    warm (the intraday scan, on-demand refresh triggers) run far coarser than the UI's own
    REFRESH_RATE, and a price a few minutes old is still far better than the once-nightly
    stock_signals snapshot it would otherwise fall back to. The minimum-gap requirement (rather
    than a bare "whichever timestamp is newer" comparison) exists because Crash & Moonshot
    (the only job that keeps market_pulse_cache warm for held tickers, not just Dip Radar's
    armed watch-list) stops for the day at its own configured END_TIME while
    stock_signals gets a fresh write ~1-2h later from the nightly Quantamental Analysis Engine — a bare
    "newer wins" comparison would flip to the nightly price for that gap every single night even
    though market_pulse_cache is still correctly holding the day's real close, not stale.
    Found 2026-07-13: this let a corrupted stock_signals.current_price (see
    utils.is_daily_bar_still_forming's exchange-open fix) silently overwrite a correct, frozen
    market_pulse_cache price every night purely by winning a timestamp race."""
    return {t: (price, currency) for t, (price, currency, *_) in _price_map_with_quote_epochs(tickers).items()}


def current_prices_with_epochs(tickers: list) -> dict:
    """current_price_map() and quote_epochs() in one read: ticker -> (price, currency, unix time it was fetched or None)."""
    return {ticker: priced[:3] for ticker, priced in _price_map_with_quote_epochs(tickers).items()}


def oldest_quote_epoch(tickers: list, skip_daily_priced: bool = False) -> Optional[float]:
    """Unix time of the longest-ago fetch of a price behind current_price_map() for these tickers; analytic prices (Treasury Bills, Pension) carry no quote time and are skipped. skip_daily_priced also skips mutual funds: their one NAV a day is never refreshed intraday, so their fetch time says nothing about how old the other prices are."""
    return min(_without_funds(quote_epochs(tickers), skip_daily_priced), default=None)


def newest_quote_time(tickers: list) -> Optional[float]:
    """The newest quote_times() of these tickers, mutual funds aside (their one NAV a day has only a fetch time)."""
    return max(_without_funds(quote_times(tickers), True), default=None)


def _without_funds(times: dict, skip: bool) -> list:
    funds = get_mutual_fund_tickers(list(times)) if skip else set()
    return [epoch for ticker, epoch in times.items() if ticker not in funds]


def quote_epochs(tickers: list) -> dict:
    """ticker -> unix time the price behind current_price_map() was fetched, for freshness checks; analytic prices (Treasury Bills, Pension) and unpriced tickers are absent."""
    return {ticker: epoch for ticker, (_, _, epoch, _) in _price_map_with_quote_epochs(tickers).items() if epoch}


def quote_times(tickers: list) -> dict:
    """ticker -> unix time the exchange made the price behind current_price_map(), for display; the fetch time when the source sent none. Same tickers as quote_epochs(), which freshness checks must use: a close fetched this morning is fresh although it was made last night."""
    return {ticker: made or epoch for ticker, (_, _, epoch, made) in _price_map_with_quote_epochs(tickers).items() if epoch}


def exchange_quote_times(tickers: list) -> dict:
    """ticker -> unix time the exchange made the price behind current_price_map(), to tell the session a price is from; a price whose source sent no time is absent."""
    return {ticker: made for ticker, (_, _, _, made) in _price_map_with_quote_epochs(tickers).items() if made}


def _price_map_with_quote_epochs(tickers: list) -> dict:
    """current_price_map()'s implementation: ticker -> (price, currency, epoch the price was fetched or None, epoch the exchange made it or None when unknown). A stock_signals price counts as fetched when it was made (price_time): the scan that wrote it may have had only an old bar."""
    if not tickers:
        return {}
    from accounts.account_scraper_engine import latest_price, parse_pension_account_id
    from accounts.treasury_bill_engine import current_price_for_ticker, parse_tbill_buy_txn_id

    result: dict[str, tuple] = {}
    market_tickers = []
    for ticker in tickers:
        pension_id = parse_pension_account_id(ticker)
        if pension_id is not None:
            priced = latest_price(pension_id)
            if priced:
                result[ticker] = (priced[0], priced[1], None, None)
        elif parse_tbill_buy_txn_id(ticker) is not None:
            priced = current_price_for_ticker(ticker)
            if priced:
                result[ticker] = (priced[0], priced[1], None, None)
        else:
            market_tickers.append(ticker)
    if not market_tickers:
        return result

    live_prices: dict[str, tuple] = {}
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(market_tickers))
        cursor.execute(
            f"SELECT ticker, price, last_updated, regular_quote_time FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            market_tickers
        )
        for r in cursor.fetchall():
            if r["last_updated"] and r["price"]:
                live_prices[r["ticker"]] = (r["price"], r["last_updated"], r["regular_quote_time"])
    except Exception as e:
        logger.error("Failed to load live prices from market_pulse_cache: %s", e)
        note_read_failure("market_pulse_cache prices")

    try:
        conn = conn or get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(market_tickers))
        cursor.execute(
            f"SELECT ticker, current_price, currency, last_updated, price_time FROM stock_signals WHERE ticker IN ({placeholders})",
            market_tickers
        )
        rows = cursor.fetchall()
        # The same fallback as the value backfill, so a pence quote is not valued in the currency the trade was entered in.
        quoted_in = native_currencies([r["ticker"] for r in rows if not r["currency"]])
        exchange_map, session_memo = market_session_helpers.cached_registry_exchange_map(), {}
        for r in rows:
            live = live_prices.get(r["ticker"])
            market_open, last_close = market_session_helpers.quote_session_floor(r["ticker"], r["currency"] or "", exchange_map, session_memo)
            price, used_fallback = resolve_live_price(
                live[0] if live else None,
                live[1] if live else None,
                r["current_price"],
                r["last_updated"],
                _STOCK_SIGNALS_OVERRIDE_MIN_GAP_SECONDS,
                shut_since_epoch=None if market_open else last_close,
                live_quote_epoch=live[2] if live else None,
                fallback_price_time_utc=r["price_time"],
            )
            stored_at = parse_utc_epoch(r["price_time"]) or None
            if used_fallback:
                quote_epoch = stored_at or parse_utc_epoch(r["last_updated"]) or None
            else:
                quote_epoch = live[1] if live else None
            result[r["ticker"]] = (price, r["currency"] or quoted_in.get(r["ticker"]), quote_epoch, stored_at if used_fallback else live[2] if live else None)
    except Exception as e:
        logger.error("Failed to load current prices: %s", e)
        note_read_failure("stock_signals prices")
    finally:
        if conn:
            conn.close()
    return result


def native_currencies(tickers: list) -> dict:
    """A ticker's actual Yahoo-quoted currency (`stock_signals.currency`), keyed by ticker — e.g.
    'GBp' for a pence-quoted LSE instrument even if the user entered its Buy transaction priced in
    GBP. A parquet Close series is always in the ticker's native quote currency regardless of what
    currency the transaction was entered in (the currency dropdown on the Buy form is purely a
    data-entry convenience, resolved to a base-currency amount via `exchange_rate` at entry time —
    it says nothing about which currency Yahoo's own price series uses), so any caller converting a
    parquet/live price into BASE_CURRENCY must resolve FX from this, never from the ledger's
    `holding["currency"]`. Found 2026-07-17: `backfill_value_history`/`_value_as_of_date` used
    `holding["currency"]` for exactly this, so a Buy entered in GBP for a ticker Yahoo actually
    quotes in GBp valued the position 100x too high the moment the backfill replayed it — a newly
    bought LSE ETF's ticker-lookup currency autofill had itself briefly returned 'GBP' from Yahoo
    (a known metadata quirk for freshly-queried instruments) before self-correcting days later.
    A ticker without a stock_signals currency gets its asset_profiles one; a ticker with neither is left out."""
    try:
        return _read_native_currencies(tickers)
    except Exception as e:
        logger.error("Failed to load native currencies: %s", e)
        return {}


def _read_native_currencies(tickers: list) -> dict:
    """native_currencies() for a caller that must tell a failed read, which raises, from a currency that is not stored."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(tickers))
        currencies = {}
        for table in ("asset_profiles", "stock_signals"):
            cursor.execute(f"SELECT ticker, currency FROM {table} WHERE ticker IN ({placeholders})", tickers)
            currencies.update({r["ticker"]: r["currency"] for r in cursor.fetchall() if r["currency"]})
        return currencies
    finally:
        if conn:
            conn.close()


def in_scope_currencies(tickers: list) -> set:
    return set(load_config()["ACCOUNT_CURRENCIES"]) | set(native_currencies(list(tickers)).values())


def held_tickers_lightweight() -> list:
    """Tickers of open positions, for callers that only decide which quotes to keep warm: get_combined_holdings()'s ledger pass without names or merged account entries. A fully sold ticker leaves at once. Treasury Bills and ignored tickers have no quote to fetch."""
    tickers = {value["ticker"] for value in _read_portfolio_json().values() if value.get("ticker")}
    try:
        for account in get_accounts():
            if account["account_type"] == "Trading":
                tickers.update(_ledger_for_account(account["id"], with_names=False)[0])
    except Exception as e:
        logger.error("Failed to load lightweight held-ticker list: %s", e)

    ignored = ignored_tickers_set(load_config())
    return [t for t in tickers if not is_synthetic_ticker(t) and normalize_ticker(t) not in ignored]


def _funds_with_newer_history(tickers: list, quoted_at: dict) -> list:
    """Mutual funds whose stored daily history was written after their cached quote: a NAV published after the close reaches the history first, and no session of the fund's exchange brings the quote up to it."""
    newer = []
    for ticker in sorted(get_mutual_fund_tickers([t for t in tickers if t in quoted_at])):
        path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
        if path and os.path.exists(path) and os.path.getmtime(path) > quoted_at[ticker]:
            newer.append(ticker)
    return newer


def tickers_needing_refresh(tickers: list, refresh_rate: int, extended_hours_only: bool = False) -> list:
    """Held tickers whose market_pulse_cache row is older than refresh_rate seconds, while
    either of the two markets this app tracks (`GET /api/system/market-status`'s own scope —
    UK/US) is open, in pre-market, or in after-hours (market_session_helpers.get_exchange_session_state() !=
    "closed") — plus any ticker with NO cached row at all, regardless of market hours. The
    fully-closed gate exists to avoid needlessly re-fetching a ticker whose price can't have moved
    since the market shut, but that reasoning doesn't apply to a genuinely missing row (a restart
    or maintenance-prune gap, or a newly-bought ticker) — without this bootstrap exception a ticker
    with no row stays permanently unrecoverable for the rest of a closure, since normal polling
    would never trigger a fetch to create the first row. A mutual fund whose stored history is
    newer than its quote is due at any hour too (_funds_with_newer_history()).

    An already-cached (non-missing) ticker is additionally gated on
    market_session_helpers.is_ticker_quote_settled() — the shared per-ticker exchange resolution +
    is_quote_settled() check, also used by market_pulse.get_cached_pulse_from_db() and
    registry_tickers_needing_refresh() — not just is_exchange_open(). Yahoo's free LSE feed runs
    ~15-20 minutes behind, so the instant LSE opens this would otherwise trigger a live fetch of a
    not-yet-representative delayed quote, which then gets re-fetched (and changes) on every
    subsequent poll until Yahoo's feed catches up, producing a visibly wrong, self-correcting blip
    in every account gain figure derived from it right at market open. A ticker excluded purely by
    this gate is left on its last cached price and logged at debug level rather than acted on —
    see AGENTS.md's central-engine rule for is_quote_settled(). Used by the HA-polled accounts
    endpoints to trigger a real fetch when due, mirroring the same needs_refresh pattern
    GET /api/market-pulse already uses. extended_hours_only (the Extended-Hours Quote Refresh job) keeps only tickers in their own exchange's modelled PRE/POST session and drops the missing-row bootstrap."""
    if not tickers:
        return []
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(tickers))
        cursor.execute(
            f"SELECT ticker, last_updated FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            tickers
        )
        cache_map = {r["ticker"]: r["last_updated"] for r in cursor.fetchall()}
        cursor.execute(
            f"SELECT ticker, currency FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers
        )
        currency_map = {r["ticker"]: r["currency"] for r in cursor.fetchall()}
    except Exception as e:
        logger.error("Failed to check tickers needing refresh: %s", e)
        return []
    finally:
        if conn:
            conn.close()

    missing = [t for t in tickers if t not in cache_map]
    newer_nav = [] if extended_hours_only else _funds_with_newer_history(tickers, cache_map)
    lse_state = market_session_helpers.get_exchange_session_state("LSE")
    nyse_state = market_session_helpers.get_exchange_session_state("NYSE")
    if lse_state == "closed" and nyse_state == "closed":
        return [] if extended_hours_only else missing + newer_nav

    now = time.time()
    registry_exchange_map = market_session_helpers.build_registry_exchange_map()
    registry_future_tickers = market_session_helpers.build_registry_future_tickers()
    exchange_state_memo: dict = {}
    session_memo: dict = {}
    extended_memo: dict = {}
    stale = []
    for t in tickers:
        if t in newer_nav:
            stale.append(t)
            continue
        if t in cache_map and now - cache_map[t] <= refresh_rate:
            continue
        if extended_hours_only:
            exchange = market_session_helpers.resolve_ticker_exchange(t, currency_map.get(t, ""), registry_exchange_map)
            if exchange not in extended_memo:
                extended_memo[exchange] = market_session_helpers.is_extended_session(exchange)
            if not extended_memo[exchange]:
                continue
        if t in cache_map and not market_session_helpers.is_ticker_quote_settled(t, currency_map.get(t, ""), registry_exchange_map, registry_future_tickers, exchange_state_memo, cache_map[t], session_memo):
            logger.debug("Refresh skipped for %s — quote not yet settled since open.", t)
            continue
        stale.append(t)
    return stale


def _bucket_equity_by_currency(open_holdings: dict, price_lookup, at_cost: Optional[set] = None) -> tuple:
    """Shared by the live (_equity_value) and historical (backfill_value_history) equity paths.
    `price_lookup(ticker, holding) -> Optional[(price, currency, fx_rate)]`, or None if unpriced.
    Returns (total_base, {currency: {"native": float, "base": float, "fx_rate": float}}). An
    unpriced holding falls back to cost basis for the total (matching the pre-existing behaviour
    of both callers), contributes nothing to the per-currency breakdown and is added to `at_cost`."""
    total = 0.0
    breakdown: dict[str, dict] = {}
    for ticker, holding in open_holdings.items():
        priced = price_lookup(ticker, holding)
        if not priced or not priced[0]:
            total += holding["total_investment"]
            if at_cost is not None:
                at_cost.add(ticker)
            continue
        price, currency, fx_rate = priced
        native = holding["shares"] * price
        base = native * fx_rate
        total += base
        bucket = breakdown.setdefault(currency, {"native": 0.0, "base": 0.0, "fx_rate": fx_rate})
        bucket["native"] += native
        bucket["base"] += base
        bucket["fx_rate"] = fx_rate
    return total, breakdown


def _equity_value(open_holdings: dict, prices: Optional[dict] = None) -> float:
    total, _breakdown = _equity_value_with_breakdown(open_holdings, prices)
    return total


def _equity_value_with_breakdown(open_holdings: dict, prices: Optional[dict] = None, at_cost: Optional[set] = None) -> tuple:
    if not open_holdings:
        return 0.0, {}
    if prices is None:
        prices = current_price_map(list(open_holdings.keys()))

    def _lookup(ticker, holding):
        priced = prices.get(ticker)
        if not priced or not priced[0]:
            return None
        price, currency = priced
        rate = get_rate_to_base(currency)
        return None if rate is None else (price, currency, rate)

    return _bucket_equity_by_currency(open_holdings, _lookup, at_cost)


def _equity_value_for_account(acc: dict, open_holdings: dict, prices: Optional[dict] = None) -> float:
    """House has no Buy/Sell ledger at all (per design — it's a single scraped valuation, not a
    holding), so `_equity_value` would always see an empty `open_holdings` and return 0."""
    if acc["account_type"] != "House":
        return _equity_value(open_holdings, prices)
    from accounts.account_scraper_engine import latest_price
    priced = latest_price(acc["id"])
    if not priced or not priced[0]:
        return 0.0
    price, currency = priced
    rate = get_rate_to_base(currency or acc["currency"])
    return 0.0 if rate is None else price * rate


def _equity_value_for_account_with_breakdown(acc: dict, open_holdings: dict, at_cost: Optional[set] = None) -> tuple:
    """Currency-breakdown-aware counterpart of `_equity_value_for_account`, for callers
    (snapshot_all_accounts/resnapshot_account) that need both the total and the per-currency
    split from a single pass. House is always single-currency = acc['currency']."""
    if acc["account_type"] != "House":
        return _equity_value_with_breakdown(open_holdings, at_cost=at_cost)
    from accounts.account_scraper_engine import latest_price
    priced = latest_price(acc["id"])
    if not priced or not priced[0]:
        return 0.0, {}
    price, currency = priced
    currency = currency or acc["currency"]
    fx_rate = get_rate_to_base(currency)
    if fx_rate is None:
        return 0.0, {}
    native = price
    base = native * fx_rate
    return base, {currency: {"native": native, "base": base, "fx_rate": fx_rate}}


def account_summary(account_id: int, inputs: Optional[AccountInputs] = None) -> dict:
    if inputs is None:
        inputs = AccountInputs(account_id)
    acc = inputs.account
    if not acc:
        return {}
    transactions = inputs.transactions
    interest = sum(_gross_base(t) for t in transactions if t["txn_type"] == "Interest")
    dividend = sum(_gross_base(t) for t in transactions if t["txn_type"] == "Dividend")
    open_holdings, _closed, realized, _realized_by_txn = inputs.ledger
    return {
        "account_id": account_id,
        "name": acc["name"],
        "currency": acc["currency"],
        "note": acc["note"],
        "cash_balance": cash_balance(account_id, inputs),
        "interest": round(interest, 2),
        "dividend": round(dividend, 2),
        "activity_count": len(transactions),
        "holdings_count": len(open_holdings),
        "equity_value": round(_equity_value_for_account(acc, open_holdings, inputs.prices), 2),
        "realized_pnl": realized,
    }


def total_value(account_id: int, inputs: Optional[AccountInputs] = None) -> Optional[float]:
    """Live cash + live equity, right now — the current total value used by the return tiles."""
    if inputs is None:
        inputs = AccountInputs(account_id)
    acc = inputs.account
    if not acc:
        return None
    equity = _equity_value_for_account(acc, inputs.ledger[0], inputs.prices)
    cash = 0.0 if acc["account_type"] in ("Pension", "House") else cash_balance(account_id, inputs)
    return round(cash + equity, 2)


def unrealized_pnl(account_id: int, rows: Optional[list] = None) -> float:
    """Live equity value minus cost basis of currently-open holdings."""
    if rows is None:
        rows = holdings_with_market_value(account_id)
    return round(sum(r["market_value"] - r["total_investment"] for r in rows), 2)


_RETURN_WINDOWS = {"1d": 1, "1w": 7, "1m": 30, "3m": 91, "6m": 182, "1y": 365}

# Nightly snapshot writes one row per day, so the closest on-or-before-target row should
# never be more than a day or two stale. A wider gap means a night's snapshot run failed
# (e.g. snapshot_all_accounts() errored on an earlier account) rather than the account
# genuinely predating the window — that case is None, not a misleadingly stale number.
_MAX_BASELINE_GAP_DAYS = 2


def period_returns(account_id: int, inputs: Optional[AccountInputs] = None) -> dict:
    """1D/1W/1M/3M/6M/1Y gain/loss in BASE_CURRENCY, excluding the effect of deposits/withdrawals
    during the period. Deliberately currency, not %: dividing by the period's starting value blows
    up into a meaningless number whenever that baseline is small (e.g. a lookback window older than
    the account itself falls back to the earliest snapshot, which can be near-zero right after
    opening) — the currency amount stays sane and bounded regardless. Each value is a float, or
    None when there's no snapshot history at all yet, or when the nearest available snapshot for
    that window is stale by more than _MAX_BASELINE_GAP_DAYS (a missed nightly snapshot), or when the
    window starts before the first snapshot of an account whose earliest days are missing."""
    history = get_value_history(account_id)
    if not history:
        return {key: None for key in _RETURN_WINDOWS}

    if inputs is None:
        inputs = AccountInputs(account_id)
    end_value = total_value(account_id, inputs)
    if end_value is None:
        return {key: None for key in _RETURN_WINDOWS}

    net_contributions_now = net_contributions(account_id, inputs)
    today = datetime.now(timezone.utc).date()

    first_day = inputs.transactions[0]["txn_date"] if inputs.transactions else None
    returns: dict = {}
    for key, days in _RETURN_WINDOWS.items():
        target_date = today - timedelta(days=days)
        target_date_str = target_date.isoformat()
        candidates = [row for row in history if row["snapshot_date"] <= target_date_str]
        if candidates:
            baseline = candidates[-1]
            gap_days = (target_date - datetime.strptime(baseline["snapshot_date"], "%Y-%m-%d").date()).days
            if gap_days > 0 and target_date_str > history[-1]["snapshot_date"]:
                # target_date is more recent than any snapshot we have -- the nightly job hasn't
                # written it yet (the gap between local midnight and ACCOUNT_VALUE_SNAPSHOT.TIME).
                # Compute it live rather than silently using an extra day of staleness.
                live_baseline = _value_as_of_date(account_id, target_date_str)
                if live_baseline is not None:
                    baseline = live_baseline
                    gap_days = 0
            if gap_days > _MAX_BASELINE_GAP_DAYS:
                returns[key] = None
                continue
        elif first_day and history[0]["snapshot_date"] > first_day:
            returns[key] = None
            continue
        else:
            baseline = history[0]
        start_value = baseline["total_value"] or 0.0
        contributions_delta = net_contributions_now - baseline["net_contributions"]
        returns[key] = round(end_value - start_value - contributions_delta, 2)
    return returns


def money_weighted_return(account_id: int, inputs: Optional[AccountInputs] = None) -> Optional[float]:
    """Since-inception Modified Dietz return, % — a closed-form approximation of true
    money-weighted (IRR-style) return that avoids iterative solving."""
    if inputs is None:
        inputs = AccountInputs(account_id)
    acc = inputs.account
    if not acc:
        return None

    opened_date_str = acc["opened_date"] or (acc["created_at"][:10] if acc["created_at"] else None)
    if not opened_date_str:
        return None
    opened_date = datetime.strptime(opened_date_str, "%Y-%m-%d").date()
    today = datetime.now(timezone.utc).date()
    cd = max((today - opened_date).days, 0)

    flows: list[tuple[float, int]] = []
    initial_cash = acc["initial_cash"] or 0.0
    if abs(initial_cash) > _EPS:
        flows.append((initial_cash, 0))
    for txn in inputs.transactions:
        if txn["update_cash"] and txn["txn_type"] in _CONTRIBUTION_TYPES:
            txn_date = datetime.strptime(txn["txn_date"], "%Y-%m-%d").date()
            d_i = min(max((txn_date - opened_date).days, 0), cd) if cd else 0
            flows.append((_cash_delta(txn), d_i))

    if not flows:
        return None

    emv = total_value(account_id, inputs)
    if emv is None:
        return None

    total_cf = sum(amount for amount, _ in flows)
    if cd == 0:
        denominator = total_cf
    else:
        denominator = sum(amount * (cd - d_i) / cd for amount, d_i in flows)
    if abs(denominator) < _EPS:
        return None

    numerator = emv - total_cf
    return round(numerator / denominator * 100, 2)


def refresh_performance_cache(account_id: int) -> None:
    """Computes the live-performance figures once and persists them to `account_performance_cache`
    so every browser/tab that later polls the account detail page reads a cheap cached row instead
    of re-deriving MWRR/period-returns from the full transaction history on every request. Called
    by both the Crash/Moonshot scan and the dedicated per-minute Account Performance Refresh job
    (see `refresh_all_trading_performance_caches`) for every Trading account. Also stores
    realized_pnl/dividend_income/interest_income from the same account_summary() call so every
    field in the cache row is refreshed together — a consumer reading only this cache never mixes
    a stale cached figure with a live one."""
    inputs = AccountInputs(account_id)
    summary = account_summary(account_id, inputs)
    returns = period_returns(account_id, inputs)
    holdings = holdings_with_market_value(account_id, inputs)
    upsert_performance_cache(
        account_id,
        total_value=total_value(account_id, inputs),
        equity_value=summary["equity_value"],
        cash_balance=cash_balance(account_id, inputs),
        unrealized_pnl=unrealized_pnl(account_id, holdings),
        priced_at_cost_count=sum(1 for h in holdings if h["priced_at_cost"]),
        return_1d=returns["1d"], return_1w=returns["1w"], return_1m=returns["1m"],
        return_3m=returns["3m"], return_6m=returns["6m"], return_1y=returns["1y"],
        mwrr=money_weighted_return(account_id, inputs),
        realized_pnl=summary["realized_pnl"],
        dividend_income=summary["dividend"],
        interest_income=summary["interest"],
        last_updated=time.time(),
    )


def refresh_all_trading_performance_caches() -> None:
    """Refreshes `account_performance_cache` for every Trading account — the one canonical loop,
    shared by the Crash/Moonshot scan and the faster dedicated per-minute refresh job, so the two
    callers can't drift into separate account-filtering logic."""
    for acc in get_accounts():
        if acc["account_type"] != "Trading":
            continue
        try:
            refresh_performance_cache(acc["id"])
        except Exception:
            logger.error("Failed to refresh performance cache for account %s", acc["id"], exc_info=True)


_WATCHLIST_TYPE_BUCKETS = {"EQUITY": "equity", "ETF": "etf", "MUTUALFUND": "fund"}


def watchlist_summary(account_id: int) -> dict:
    """Ticker count + breakdown by equity/etf/fund/other for the Watchlist tile — bucketed from
    each item's `quote_type` (the raw value Yahoo's quoteType field reports, e.g. "EQUITY")."""
    items = get_watchlist_items(account_id)
    by_type = {"equity": 0, "etf": 0, "fund": 0, "other": 0}
    for item in items:
        bucket = _WATCHLIST_TYPE_BUCKETS.get((item["quote_type"] or "").upper(), "other")
        by_type[bucket] += 1
    return {"count": len(items), "by_type": by_type}


def _deep_fx_close(pair: str) -> Optional[pd.Series]:
    df = yahoo_engine.get_price_history([pair], period="5y", interval="1d").get(pair)
    return df["Close"] if df is not None and not df.empty and "Close" in df else None


def fx_rate_on_date(currency: str, date_str: Optional[str], *, deep: bool = True) -> Optional[float]:
    """`deep` False leaves out the download of the longer history, for a caller that has seen it fail. Historical FX rate to BASE_CURRENCY for backfilling a transaction's missing exchange rate; None when unavailable — never a live-rate or 1.0 stand-in for a missing past date."""
    if not currency or currency == BASE_CURRENCY:
        return 1.0
    if currency == "GBp":
        if BASE_CURRENCY == "GBP":
            return 0.01
        gbp_rate = fx_rate_on_date("GBP", date_str, deep=deep)
        return None if gbp_rate is None else 0.01 * gbp_rate
    if date_str and date_str < datetime.now(timezone.utc).date().isoformat():
        pair = f"{currency}{BASE_CURRENCY}=X"
        close = None
        for load in (cached_fx_close, _deep_fx_close) if deep else (cached_fx_close,):
            try:
                close = load(pair)
            except Exception as e:
                close = None
                logger.warning("Historical FX lookup failed for %s on %s: %s", pair, date_str, e)
                continue
            rate = None if close is None else fx_level_on(date_str, close)
            if rate is not None:
                return rate
        if close is None:
            # The cached history can be shorter than the account: without the deep one a missing day is not known to have no rate
            note_read_failure(f"{currency} exchange rate history")
        return None
    return get_rate_to_base(currency)


VALUE_CHART_PERIODS = ("1m", "ytd", "1y", "max")


def filter_value_history_by_period(history: list, period: str) -> list:
    """Slices a snapshot_date-ordered value_history list to the chart's selected range."""
    if period == "max" or not history:
        return history
    today = datetime.now(timezone.utc).date()
    cutoff = today.replace(month=1, day=1) if period == "ytd" else today - timedelta(days=30 if period == "1m" else 365)
    cutoff_str = cutoff.isoformat()
    return [row for row in history if row["snapshot_date"] >= cutoff_str]


def _currency_rows(breakdown: dict) -> dict:
    return {currency: (round(bucket["native"], 2), round(bucket["base"], 2), bucket["fx_rate"]) for currency, bucket in breakdown.items()}


def _write_currency_breakdown(account_id: int, snapshot_date: str, breakdown: dict) -> None:
    replace_value_snapshot_currencies(account_id, snapshot_date, _currency_rows(breakdown))


def _part_at_cost(row: dict, currency_rows: list) -> bool:
    """A holding valued at cost is in a snapshot's equity but in none of its currency rows."""
    priced = sum(c["equity_value_base"] for c in currency_rows if c["snapshot_date"] == row["snapshot_date"])
    return abs(row["equity_value"] - priced) > 0.05


def _rebuild_history_when_due(account_id: int, snapshot_date: str, open_holdings: dict, at_cost: set) -> None:
    """Rebuilds past values when an earlier rebuild was stopped, or when a holding that the last snapshot counted at cost has a price again; left alone, the step from cost to price would read as one day's gain. The debt is stored before the rebuild starts, so an interrupted one is done again."""
    state = get_history_state(account_id)
    if state["tickers_at_cost"] is None:
        rows = [row for row in get_value_history(account_id) if row["snapshot_date"] <= snapshot_date][-2:]
        currency_rows = get_value_history_currency(account_id)
        priced_again = (len(rows) == 2 and rows[1]["snapshot_date"] == snapshot_date
                        and _part_at_cost(rows[0], currency_rows) and not _part_at_cost(rows[1], currency_rows))
    else:
        priced_again = bool((state["tickers_at_cost"] - at_cost) & set(open_holdings))
    due = state["rebuild_due"] or priced_again
    save_history_state(account_id, at_cost, due)
    if due:
        logger.info("Account %s: rebuilding its value history (%s).", account_id, "a holding has a price again" if priced_again else "a rebuild is waiting")
        backfill_value_history(account_id, before=snapshot_date)


def rebuild_histories_since(day: str) -> int:
    """Marks every account with a value stored on or after `day` for the rebuild of its past values by the next nightly snapshot; returns how many. A House account has no daily prices to rebuild from."""
    marked = 0
    for acc in get_accounts():
        if acc["account_type"] != "House" and any(row["snapshot_date"] >= day for row in get_value_history(acc["id"])):
            mark_history_rebuild_due(acc["id"], None)
            marked += 1
    return marked


def _report_history_rebuild(acc: dict) -> None:
    """One message when an account's past values stay incomplete for HISTORY_REBUILD_ALERT_NIGHTS nights in a row, and one when they are complete again; a single failed night is repaired by the next one."""
    state = get_history_state(acc["id"])
    if state["rebuild_due"]:
        nights = state["failed_nights"] + 1
        save_history_failed_nights(acc["id"], nights)
        if nights == HISTORY_REBUILD_ALERT_NIGHTS:
            notify("account_value_snapshot_status", "Error",
                   f"Past values of account {acc['name']} are incomplete: {state['problem'] or 'a rebuild'} failed {nights} nights in a row. "
                   "Days that need it keep their earlier value, or none. It is tried again every night; if it is a ticker's price history, check that the ticker of its transactions is right.", level="error")
    elif state["failed_nights"]:
        save_history_failed_nights(acc["id"], 0)
        if state["failed_nights"] >= HISTORY_REBUILD_ALERT_NIGHTS:
            notify("account_value_snapshot_status", "Success", f"Past values of account {acc['name']} are complete again.", level="info")


def _history_with_cost_marks(account_id: int) -> list:
    """The value history, each row with part_at_cost: a holding had no price that day and counts at what was paid."""
    account = get_account(account_id)
    if account is None or account["account_type"] == "House":
        return [{**row, "part_at_cost": False} for row in get_value_history(account_id)]
    currency_rows: dict[str, list] = {}
    for row in get_value_history_currency(account_id):
        currency_rows.setdefault(row["snapshot_date"], []).append(row)
    return [{**row, "part_at_cost": _part_at_cost(row, currency_rows.get(row["snapshot_date"], []))} for row in get_value_history(account_id)]


def last_day_at_cost(account_id: int, since: str) -> Optional[str]:
    """The newest past day from `since` on that counts a holding at cost, or None."""
    return max((row["snapshot_date"] for row in _history_with_cost_marks(account_id) if row["part_at_cost"] and row["snapshot_date"] >= since), default=None)


def value_history_for_chart(account_id: int, period: str) -> tuple[list, Optional[str]]:
    """(_history_with_cost_marks() of the period, a sentence about past values that wait for a rebuild or None)."""
    history = filter_value_history_by_period(_history_with_cost_marks(account_id), period)
    state = get_history_state(account_id)
    if not state["rebuild_due"]:
        return history, None
    if state["problem"]:
        return history, f"Some past values are missing or out of date: {state['problem']} could not be read. The next nightly snapshot tries again."
    return history, "Past values are calculated again by the next nightly snapshot."


def snapshot_all_accounts(scheduled: bool = True) -> int:
    """Nightly job body: writes the value snapshot for every account for the trading day that just
    closed. Runs shortly after midnight (see `ACCOUNT_VALUE_SNAPSHOT.TIME`, scheduled after
    overnight_quant_scan_job so it reads the verified close) — the calendar date at that moment is
    already tomorrow relative to the day being captured, so a *scheduled* run is dated `today - 1`,
    not the run date itself, or every period_returns() baseline anchors one calendar day later than
    it should. `scheduled=False` (the Settings "Run Now" trigger, `api/routes_accounts.py`) instead
    labels the row with today's actual date — it's producing a live intraday snapshot for today, not
    reconstructing last night's close, so shifting it back a day would relabel a still-forming
    mid-day price as an official prior close. Each account is isolated so one account's pricing
    failure (e.g. a delisted ticker) can't silently skip the snapshot for every account after it that
    night — a prior all-or-nothing loop left later accounts with a stale baseline until a manual
    re-run."""
    if scheduled:
        today = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    else:
        today = datetime.now(timezone.utc).date().isoformat()
    written = 0
    failed = []
    for acc in get_accounts():
        aid = acc["id"]
        try:
            open_holdings, _closed, _realized, _realized_by_txn = _ledger_for_account(aid, with_names=False)
            at_cost: set = set()
            equity, breakdown = _equity_value_for_account_with_breakdown(acc, open_holdings, at_cost)
            # Pension/House have no real cash sub-ledger — cash_balance() would just return initial_cash
            # as a phantom baseline, double-counting money already represented in equity_value.
            cash = 0.0 if acc["account_type"] in ("Pension", "House") else cash_balance(aid)
            contributions = net_contributions(aid)
            upsert_value_snapshot(aid, today, round(cash + equity, 2), round(cash, 2), round(equity, 2), contributions)
            _write_currency_breakdown(aid, today, breakdown)
            if acc["account_type"] != "House":
                _rebuild_history_when_due(aid, today, open_holdings, at_cost)
                if scheduled:
                    _report_history_rebuild(acc)
            written += 1
        except Exception as e:
            logger.warning("Account Value Snapshot failed for account %s (%s): %s", acc["name"], aid, e)
            failed.append(acc["name"])
    if failed:
        raise RuntimeError(f"Snapshot failed for account(s): {', '.join(failed)} ({written} succeeded)")
    return written


def _value_as_of_date(account_id: int, date_str: str) -> Optional[dict]:
    """Live, on-demand equivalent of a single backfill_value_history() day — used by
    period_returns() when the nightly snapshot for `date_str` hasn't been written yet (the window
    between local midnight and ACCOUNT_VALUE_SNAPSHOT.TIME each night), so a period tile shows a
    genuine live-computed value instead of silently falling back to an extra day of staleness.
    Deliberately a separate, simpler implementation from backfill_value_history()'s inner loop
    rather than a shared call: that loop pre-loads each ticker's whole parquet Close series once
    and slices it per day across a potentially year-long range, which would be wasteful work to
    repeat here for what's normally exactly one date. House has no ledger to replay (see
    backfill_value_history) so it isn't supported here — callers just get None and fall through."""
    with track_read_failures() as failures:
        value = _value_as_of_date_from_reads(account_id, date_str)
    for source in failures:
        note_read_failure(source)
    if failures:
        logger.error("No value of account %s for %s: %s could not be read.", account_id, date_str, ", ".join(sorted(set(failures))))
        return None
    return value


def _value_as_of_date_from_reads(account_id: int, date_str: str) -> Optional[dict]:
    acc = get_account(account_id)
    if not acc or acc["account_type"] == "House":
        return None
    transactions = get_transactions(account_id)

    from accounts.account_scraper_engine import parse_pension_account_id
    from accounts.account_scraper_engine import price_series as scraped_price_series
    from db.account_store import get_treasury_bill_by_ticker
    from accounts.treasury_bill_engine import accreted_price, parse_tbill_buy_txn_id

    open_holdings, _closed, _realized, _realized_by_txn = _ledger_for_account(
        account_id, as_of_date=date_str, transactions=transactions, with_names=False
    )
    cash = 0.0 if acc["account_type"] == "Pension" else _cash_balance_as_of(acc, transactions, date_str)
    try:
        ticker_currency = _read_native_currencies(list(open_holdings.keys()))
    except Exception as e:
        logger.error("No value of account %s for %s: quote currencies could not be read: %s", account_id, date_str, e)
        note_read_failure("quote currencies")
        return None

    def _lookup(ticker, holding):
        pension_id = parse_pension_account_id(ticker)
        if pension_id is not None:
            series = scraped_price_series(pension_id)
            window = series.loc[:date_str] if not series.empty else series
            rate = None if window.empty else fx_rate_on_date(holding["currency"], date_str)
            return None if rate is None else (float(window.iloc[-1]), holding["currency"], rate)
        if parse_tbill_buy_txn_id(ticker) is not None:
            bill = get_treasury_bill_by_ticker(ticker)
            if not bill:
                return None
            rate = fx_rate_on_date(holding["currency"], date_str)
            return None if rate is None else (accreted_price(bill, date_str), holding["currency"], rate)
        safe_ticker = safe_ticker_filename(ticker)
        if not safe_ticker:
            return None
        parquet_path = HISTORICAL_DIR / f"{safe_ticker}.parquet"
        if not parquet_path.exists():
            return None
        try:
            series = pd.read_parquet(parquet_path)["Close"].dropna().sort_index()
        except Exception as e:
            logger.error("Price history of %s could not be read: %s", ticker, e)
            note_read_failure(f"price history of {ticker}")
            return None
        window = series.loc[:date_str]
        if window.empty:
            return None
        currency = ticker_currency.get(ticker)
        rate = fx_rate_on_date(currency, date_str) if currency else None
        return None if rate is None else (float(window.iloc[-1]), currency, rate)

    equity, _breakdown = _bucket_equity_by_currency(open_holdings, _lookup)
    contributions = _net_contributions_as_of(acc, transactions, date_str)
    return {
        "total_value": round(cash + equity, 2),
        "cash_value": round(cash, 2),
        "equity_value": round(equity, 2),
        "net_contributions": round(contributions, 2),
    }


def resnapshot_account(account_id: int) -> None:
    """Recomputes an account's entire value history (including today), so the chart and Net
    Contributions line reflect a transaction change immediately rather than waiting for the
    nightly snapshot job. Called as a background task after every transaction/transfer/import."""
    backfill_value_history(account_id)
    acc = get_account(account_id)
    if not acc:
        return
    today = datetime.now(timezone.utc).date().isoformat()
    open_holdings, _closed, _realized, _realized_by_txn = _ledger_for_account(account_id, with_names=False)
    equity, breakdown = _equity_value_for_account_with_breakdown(acc, open_holdings)
    cash = 0.0 if acc["account_type"] in ("Pension", "House") else cash_balance(account_id)
    contributions = net_contributions(account_id)
    upsert_value_snapshot(account_id, today, round(cash + equity, 2), round(cash, 2), round(equity, 2), contributions)
    _write_currency_breakdown(account_id, today, breakdown)


def backfill_value_history(account_id: int, before: Optional[str] = None) -> int:
    """Past values from the earliest transaction up to yesterday (today is left to the nightly snapshot
    job), or up to the day before `before`, which keeps that day's live-priced snapshot. Returns rows
    written; 0 if there are no transactions yet. A day that needs a price or rate whose read failed stays
    as it is, since that holding's past would turn into its cost, and the next nightly snapshot tries
    again; a failed read of the ledger itself stops the rebuild before the first write."""
    with track_read_failures() as failures:
        acc = get_account(account_id)
        if acc and acc["account_type"] == "House":
            return _backfill_house_value_history(account_id, acc)
        snapshots, unread = _past_snapshots(account_id, acc, before, failures) if acc else ([], set())
        stored = _priced_days(account_id) if snapshots and not failures else {}
        ledger_days = _ledger_digests(get_transactions(account_id))
        rebuilt_from = get_history_state(account_id)["ledger_days"]
    written = 0
    if not failures:
        kept = [row for row in snapshots if not (_same_ledger(ledger_days, rebuilt_from, row[0]) and _would_lose_prices(row, stored.get(row[0])))]
        try:
            write_value_snapshots(account_id, kept)
            written = len(kept)
            if not unread:
                clear_history_rebuild(account_id, ledger_days)
                return written
        except Exception as e:
            logger.error("Past values of account %s could not be stored: %s", account_id, e)
            failures.append("the value history table")
    problem = ", ".join(sorted({*failures, *unread}))
    logger.error("Value history of account %s is incomplete and is rebuilt after the next nightly snapshot: %s failed.", account_id, problem)
    mark_history_rebuild_due(account_id, problem)
    return written


def _priced_days(account_id: int) -> dict:
    """{date: stored row} of the past days whose holdings all had a price."""
    return {row["snapshot_date"]: row for row in _history_with_cost_marks(account_id) if row["equity_value"] and not row["part_at_cost"]}


def _ledger_digests(transactions: list) -> dict:
    """{transaction date: digest of every transaction up to it}, which tells from which day on a ledger changed."""
    digest, days = "", {}
    for txn in transactions:
        fields = [txn[k] for k in ("txn_type", "ticker", "quantity", "unit_price", "currency", "exchange_rate", "price_in_pence")]
        digest = days[txn["txn_date"]] = hashlib.sha256(f"{digest}{fields}".encode()).hexdigest()[:12]
    return days


def _same_ledger(days: dict, before: Optional[dict], day: str) -> bool:
    """Whether the transactions up to `day` are those of the last complete rebuild; an account without a recorded one counts as unchanged."""
    if before is None:
        return True
    upto, upto_before = (max((d for d in digests if d <= day), default=None) for digests in (days, before))
    return upto == upto_before and days.get(upto) == before.get(upto_before)


def _would_lose_prices(snapshot: tuple, stored: Optional[dict]) -> bool:
    """A price can disappear from its source; a day of an unchanged ledger (same cash and contributions) that was valued at prices is not replaced by one at cost."""
    _day, _total, cash, equity, contributions, currencies = snapshot
    return (stored is not None and abs(equity - sum(values[1] for values in currencies.values())) > 0.05
            and abs(cash - (stored["cash_value"] or 0.0)) < 0.01 and abs(contributions - (stored["net_contributions"] or 0.0)) < 0.01)


def _past_snapshots(account_id: int, acc: dict, before: Optional[str], failures: list) -> tuple[list, set]:
    """([(date, total, cash, equity, net contributions, {currency: (native, base, rate)})], names of the reads that failed) for backfill_value_history(). A day that needs a failed price or rate is left out; no day at all after a failed read of the ledger, which the caller finds in `failures` (its track_read_failures() list)."""
    transactions = get_transactions(account_id)
    if not transactions:
        return [], set()

    start_date = transactions[0]["txn_date"]
    end_day = date.fromisoformat(before) if before else datetime.now(timezone.utc).date()
    end_date = (end_day - timedelta(days=1)).isoformat()
    if start_date > end_date:
        return [], set()

    from accounts.account_scraper_engine import parse_pension_account_id
    from accounts.account_scraper_engine import price_series as scraped_price_series
    from accounts.ledger_price_history import closes_for_ledger
    from db.account_store import get_treasury_bill_by_ticker
    from accounts.treasury_bill_engine import accreted_price, parse_tbill_buy_txn_id

    unread: set[str] = set()
    rates: dict[tuple, Optional[float]] = {}
    seen_rate: set[str] = set()
    failed_currencies: set[str] = set()

    def _rate(currency, date_str):
        key = (currency, date_str)
        if key not in rates:
            # A currency whose history cannot be read holds back only the days that need it.
            with track_read_failures() as rate_failures:
                rates[key] = fx_rate_on_date(currency, date_str, deep=currency not in failed_currencies)
            if rate_failures:
                unread.update(rate_failures)
                failed_currencies.add(currency)
            if rates[key] is not None:
                seen_rate.add(currency)
        return rates[key]

    trades: dict[str, list] = {}
    for txn in transactions:
        if txn["txn_type"] in ("Buy", "Sell") and txn["ticker"]:
            trades.setdefault(txn["ticker"], []).append(txn)
    try:
        ticker_currency = _read_native_currencies(sorted(trades))
    except Exception as e:
        logger.error("Quote currencies of account %s could not be read: %s", account_id, e)
        note_read_failure("quote currencies")
        return [], set()
    still_held = set(_ledger_for_account(account_id, as_of_date=end_date, transactions=transactions, with_names=False)[0])

    price_series: dict[str, pd.Series] = {}
    scraped_tickers: set[str] = set()
    tbill_rows: dict[str, dict] = {}
    unanswered: set[str] = set()
    for ticker, rows in sorted(trades.items()):
        pension_id = parse_pension_account_id(ticker)
        if pension_id is not None:
            series = scraped_price_series(pension_id)
            if not series.empty:
                price_series[ticker] = series
                scraped_tickers.add(ticker)
            continue
        if parse_tbill_buy_txn_id(ticker) is not None:
            bill = get_treasury_bill_by_ticker(ticker)
            if bill:
                tbill_rows[ticker] = bill
            continue
        safe_ticker = safe_ticker_filename(ticker)
        currency = ticker_currency.get(ticker)
        if not safe_ticker or not currency or rows[0]["txn_date"] > end_date:
            continue
        series, answered = closes_for_ledger(
            ticker, rows, end_date if ticker in still_held else min(rows[-1]["txn_date"], end_date),
            HISTORICAL_DIR / f"{safe_ticker}.parquet", lambda day, currency=currency: _rate(currency, day))
        if series is not None:
            price_series[ticker] = series
        if not answered:
            unanswered.add(ticker)
            unread.add(f"price history of {ticker}")

    if failures:
        return [], set()
    snapshots = []
    without_rate: dict[str, set] = {}
    for date_str in pd.date_range(start_date, end_date, freq="D").strftime("%Y-%m-%d"):
        if failures:
            return [], set()
        open_holdings, _closed, _realized, _realized_by_txn = _ledger_for_account(
            account_id, as_of_date=date_str, transactions=transactions, with_names=False
        )
        cash = 0.0 if acc["account_type"] == "Pension" else _cash_balance_as_of(acc, transactions, date_str)
        no_price: set[str] = set()

        def _lookup(ticker, holding, date_str=date_str, no_price=no_price):
            bill = tbill_rows.get(ticker)
            # Currency is the ticker's own native quote currency (stock_signals), not the ledger's
            # holding["currency"] — see native_currencies() docstring for why the two can disagree. A
            # ticker without one is valued at cost, as today's value is; a scraped price has only the ledger's.
            currency = holding["currency"] if bill is not None or ticker in scraped_tickers else ticker_currency.get(ticker)
            if bill is not None:
                price = accreted_price(bill, date_str)
            else:
                window = price_series[ticker].loc[:date_str] if ticker in price_series else ()
                if ticker in unanswered and (not len(window) or window.index[-1] == price_series[ticker].index[-1] < pd.Timestamp(date_str)):
                    no_price.add(ticker)
                    return None
                if not len(window):
                    return None
                price = float(window.iloc[-1])
            if not currency:
                return None
            # fx_rate_on_date already halves GBp->GBP by 0.01 — applying price_in_pence here too
            # would divide by 100 twice (the bug behind a 100x equity undervaluation on backfilled rows).
            rate = _rate(currency, date_str)
            if rate is None:
                without_rate.setdefault(currency, set()).add(date_str)
                return None
            return price, currency, rate

        equity, breakdown = _bucket_equity_by_currency(open_holdings, _lookup)
        if no_price:
            continue
        contributions = _net_contributions_as_of(acc, transactions, date_str)
        snapshots.append((date_str, round(cash + equity, 2), round(cash, 2), round(equity, 2), round(contributions, 2), _currency_rows(breakdown)))
    # Days before a rate history starts have no rate by design; no rate at all means the history did not load
    without_any = {c for c in without_rate if c not in seen_rate | failed_currencies and _rate(c, end_date) is None}
    unread.update(f"{c} exchange rate history" for c in without_any)
    failed_days = {day for c in without_rate.keys() & (failed_currencies | without_any) for day in without_rate[c]}
    return [row for row in snapshots if row[0] not in failed_days], unread


def _backfill_house_value_history(account_id: int, acc: dict) -> int:
    """House has no transactions at all, so the date range comes from the scraped price history
    itself rather than from the earliest transaction (as the generic path above does)."""
    from accounts.account_scraper_engine import price_series as scraped_price_series
    series = scraped_price_series(account_id)
    if series.empty:
        return 0

    transactions = get_transactions(account_id)
    start_date = series.index[0].date().isoformat()
    end_date = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    if start_date > end_date:
        return 0

    days = pd.date_range(start_date, end_date, freq="D")
    snapshots, unpriced = [], []
    for date_str, native in zip(days.strftime("%Y-%m-%d"), series.asof(days)):
        with track_read_failures() as failures:
            fx_rate = fx_rate_on_date(acc["currency"], date_str)
        if failures:
            logger.error("Past values of house account %s stay as they are: %s failed.", account_id, ", ".join(sorted(set(failures))))
            return 0
        if fx_rate is None:
            unpriced.append(date_str)
            continue
        # House has no real cash sub-ledger — its value is the scraped equity price alone.
        equity = float(native) * fx_rate
        contributions = _net_contributions_as_of(acc, transactions, date_str)
        currencies = _currency_rows({acc["currency"]: {"native": float(native), "base": equity, "fx_rate": fx_rate}})
        snapshots.append((date_str, round(equity, 2), 0.0, round(equity, 2), round(contributions, 2), currencies))
    try:
        write_value_snapshots(account_id, snapshots, unpriced_days=unpriced)
    except Exception as e:
        # Caught here so that resnapshot_account() still writes today's value.
        logger.error("Past values of house account %s could not be stored: %s", account_id, e)
        return 0
    return len(snapshots)


def sync_pension_opening_balance(account_id: int) -> None:
    """Materialises 'Opening Balance' + 'Opening Balance Units' as a real Buy transaction against
    the synthetic ticker, so a pre-existing pension balance shows real units/holdings from day one
    instead of starting at zero until the first Pay In. `opening_balance_txn_id` tracks which
    transaction (if any) represents this, so a later edit updates it in place rather than
    duplicating it, and clearing either field removes it. Call after every create/update of a
    Pension account — a no-op for any other account type or when either field is blank/zero."""
    acc = get_account(account_id)
    if not acc or acc["account_type"] != "Pension":
        return
    units = acc["opening_balance_units"]
    amount = acc["initial_cash"]
    existing_txn_id = acc["opening_balance_txn_id"]

    if not units or not amount:
        if existing_txn_id:
            delete_transaction(existing_txn_id)
            update_account(account_id, opening_balance_txn_id=None)
        return

    from accounts.account_scraper_engine import pension_ticker
    txn_date = acc["opened_date"] or acc["created_at"][:10]
    price = amount / units
    if existing_txn_id and get_transaction(existing_txn_id):
        update_transaction(
            existing_txn_id, txn_date=txn_date, quantity=units, unit_price=price,
            company_name=acc["name"], currency=acc["currency"],
        )
    else:
        txn_id = add_transaction(
            account_id, "Buy", txn_date, ticker=pension_ticker(account_id),
            company_name=acc["name"], currency=acc["currency"], quantity=units, unit_price=price,
            update_cash=False, price_in_pence=False, notes="Opening balance",
        )
        if txn_id is not None:
            update_account(account_id, opening_balance_txn_id=txn_id)


def sync_house_purchase_price(account_id: int) -> None:
    """Seeds the purchase price as the earliest row in `account_price_history`, so the House value
    chart's first data point is the real purchase value/date rather than whenever the scraper first
    ran. Keyed on `opened_date` (falling back to `created_at`), so re-saving the account with the
    same date just upserts this row in place via `add_price_history`'s own ON CONFLICT handling —
    never duplicates it. Call after every create/update of a House account — a no-op for any other
    account type or when `initial_cash` is unset."""
    acc = get_account(account_id)
    if not acc or acc["account_type"] != "House" or not acc["initial_cash"]:
        return
    purchase_date = acc["opened_date"] or acc["created_at"][:10]
    add_price_history(account_id, purchase_date, acc["initial_cash"], source="purchase")


def record_pension_contribution(account_id: int, txn_date: str, amount: float, unit_price: Optional[float] = None) -> dict:
    """'Pay In': resolves that date's unit price (overridable) and buys units = amount / price.
    `update_cash=False` — the money never sits in this account as cash, it's invested same-day, so
    there is no cash sub-ledger for a Pension account to keep consistent (see `cash_balance`)."""
    acc = get_account(account_id)
    if not acc:
        return {"error": "Account not found."}
    if acc["account_type"] != "Pension":
        return {"error": "Only Pension accounts support contributions."}
    from accounts.account_scraper_engine import pension_ticker
    from accounts.account_scraper_engine import price_as_of as scraped_price_as_of

    price = unit_price if unit_price is not None else scraped_price_as_of(account_id, txn_date)
    if not price:
        return {"error": "No unit price available for that date — import or scrape price history first, or supply unit_price."}
    units = amount / price
    txn_id = add_transaction(
        account_id, "Buy", txn_date, ticker=pension_ticker(account_id),
        company_name=acc["name"], currency=acc["currency"], quantity=units, unit_price=price,
        update_cash=False, price_in_pence=False, notes="Pension contribution",
    )
    if txn_id is None:
        return {"error": "Failed to record the contribution."}
    return {"txn_id": txn_id, "units": round(units, 6), "unit_price": price}


# Providers quote units to 4 decimals, while one 0.0001 step in the unit price moves a typical Pay In by several hundredths of a unit.
_PENSION_UNITS_MATCH_TOLERANCE = 0.01
_PENSION_NEAREST_CANDIDATES = 3


def _next_expected_date(iso_dates: list) -> Optional[Tuple[date, int]]:
    """The next date a recurring pension event is due, and the usual spread in days around it, from the gaps between its recorded dates."""
    recent = sorted({date.fromisoformat(d[:10]) for d in iso_dates})[-_PENSION_FEE_RATE_SAMPLE:]
    if len(recent) < 2:
        return None
    gaps = [(b - a).days for a, b in zip(recent, recent[1:])]
    usual_gap = median(gaps)
    spread = median(abs(g - usual_gap) for g in gaps)
    return recent[-1] + timedelta(days=round(usual_gap)), math.ceil(spread)


def find_pension_contribution_date(account_id: int, amount: float, total_units: float) -> dict:
    """Dates whose unit price turns `amount` into the provider's total; that total is current, so the base is today's units."""
    from accounts.account_scraper_engine import pension_ticker

    today = datetime.now(timezone.utc).date()
    units_before = pension_units_as_of(account_id, today.isoformat())
    units_bought = total_units - units_before
    if units_bought <= _EPS:
        return {"error": f"The provider's total must be more than the {units_before:.4f} units already recorded here. Is this Pay In already recorded?"}

    acc = get_account(account_id)
    ticker = pension_ticker(account_id)
    txns = [t for t in get_transactions(account_id) if t["ticker"] == ticker and t["txn_date"] <= today.isoformat()]
    buys = [t for t in txns if t["txn_type"] == "Buy"]
    pay_in = _next_expected_date([t["txn_date"] for t in buys if t["id"] != acc["opening_balance_txn_id"]])
    fee = _next_expected_date([t["txn_date"] for t in txns if t["txn_type"] == "Sell"])
    after = max((t["txn_date"] for t in buys), default="")

    runs = []
    for row in get_price_history(account_id):
        if not after < row["price_date"] <= today.isoformat() or not row["price"]:
            continue
        if runs and runs[-1]["unit_price"] == row["price"]:
            runs[-1]["last_date"] = row["price_date"]
        else:
            runs.append({"date": row["price_date"], "last_date": row["price_date"], "unit_price": row["price"]})
    if not runs:
        return {"error": "No unit prices are stored since the last Pay In, so there is no date to match."}

    for run in runs:
        units = amount / run["unit_price"]
        run["units"] = round(units, 6)
        run["total_units"] = round(units_before + units, 6)
        run["difference"] = round(units_before + units - total_units, 6)
    matches = [r for r in runs if abs(r["difference"]) <= _PENSION_UNITS_MATCH_TOLERANCE]
    if matches:
        candidates = sorted(matches, key=lambda r: abs((date.fromisoformat(r["date"]) - pay_in[0]).days)) if pay_in else matches
    else:
        candidates = sorted(runs, key=lambda r: abs(r["difference"]))[:_PENSION_NEAREST_CANDIDATES]
    return {
        "matched": bool(matches),
        "candidates": candidates,
        "implied_price": round(amount / units_bought, 6),
        "expected_date": pay_in[0].isoformat() if pay_in else None,
        "fee_due_date": fee[0].isoformat() if fee and today >= fee[0] - timedelta(days=fee[1]) else None,
    }


def pension_units_as_of(account_id: int, date_str: str) -> float:
    from accounts.account_scraper_engine import pension_ticker
    ticker = pension_ticker(account_id)
    open_holdings, _closed, _realized, _realized_by_txn = _ledger_for_account(account_id, as_of_date=date_str, with_names=False)
    return open_holdings.get(ticker, {}).get("shares", 0.0)


def pension_display_label(acc: dict) -> str:
    from accounts.account_scraper_engine import pension_ticker
    return acc.get("pension_ticker_label") or pension_ticker(acc["id"])


_PENSION_PERFORMANCE_WINDOWS = (("1m", 30), ("ytd", None), ("1y", 365))


def scraped_price_performance(account_id: int) -> dict:
    """Performance % over 1 month / YTD / 1 year, derived from the scraped/imported price
    history (`account_price_history`) rather than the value snapshot history — gives a
    meaningful number from day one since the price itself is a like-for-like return series,
    unaffected by contribution timing. Works for any account type backed by that table
    (Pension, House)."""
    history = get_price_history(account_id)
    if not history:
        return {"1m": None, "ytd": None, "1y": None}
    latest_price = history[-1]["price"]
    first_date = history[0]["price_date"]
    today = datetime.now(timezone.utc).date()

    result = {}
    for key, days_back in _PENSION_PERFORMANCE_WINDOWS:
        as_of_date = (today.replace(month=1, day=1) if key == "ytd" else today - timedelta(days=days_back)).isoformat()
        
        if as_of_date < first_date:
            result[key] = None
            continue
            
        as_of_row = get_price_as_of(account_id, as_of_date)
        if not as_of_row or not as_of_row["price"]:
            result[key] = None
            continue
        result[key] = round((latest_price - as_of_row["price"]) / as_of_row["price"] * 100, 2)
    return result


_PENSION_FEE_RATE_SAMPLE = 12


def pension_annual_fee(account_id: int, current_value_base: Optional[float]) -> dict:
    """1y Fee: admin fees recorded over the trailing 365 days plus an estimate for the fee periods
    the ledger lacks. Providers charge a fixed % of units held per period, so missing periods are
    priced at the median recent per-fee unit fraction on today's value, at the recorded cadence."""
    from accounts.account_scraper_engine import pension_ticker

    empty = {"amount": None, "estimated": None, "annual_rate_pct": None}
    ticker = pension_ticker(account_id)
    units = 0.0
    fees = []
    for txn in get_transactions(account_id):
        if txn["ticker"] != ticker:
            continue
        qty = txn["quantity"] or 0.0
        if txn["txn_type"] == "Buy":
            units += qty
        elif txn["txn_type"] == "Sell":
            if units > _EPS:
                fees.append((txn["txn_date"], qty / units, transaction_total_base(txn)))
            units -= qty
    if len(fees) < 2:
        return empty

    recent = fees[-_PENSION_FEE_RATE_SAMPLE:]
    fee_dates = [datetime.strptime(d[:10], "%Y-%m-%d").date() for d, _f, _t in recent]
    gap_days = median((b - a).days for a, b in zip(fee_dates, fee_dates[1:]))
    if gap_days <= 0:
        return empty
    fraction = median(f for _d, f, _t in recent)
    fees_per_year = 365 / gap_days

    window_start = (datetime.now(timezone.utc).date() - timedelta(days=365)).isoformat()
    in_window = [t for d, _f, t in fees if d > window_start]
    missing_fees = max(0, round(fees_per_year) - len(in_window))
    estimated = missing_fees * fraction * current_value_base if current_value_base else 0.0
    return {
        "amount": round(sum(in_window) + estimated, 2),
        "estimated": round(estimated, 2),
        "annual_rate_pct": round(fraction * fees_per_year * 100, 3),
    }


def pension_benchmark_overlay(account_id: int, value_df: pd.DataFrame) -> Dict[str, pd.Series]:
    """Rebases each configured benchmark to the pension's own starting value so all lines are
    directly comparable on the same value chart, rather than plotted as a separate % return axis."""
    from db.account_store import get_benchmark_tickers
    from data_engine import load_or_fetch_daily_history
    from macro.macro_data_engine import get_uk_cpi_yoy_series

    if value_df.empty or "total_value" not in value_df.columns:
        return {}
    start_value = float(value_df["total_value"].iloc[0])
    if not start_value:
        return {}

    result: Dict[str, pd.Series] = {}

    acc = get_account(account_id)
    target_pct = float(acc.get("benchmark_cpi_target_pct") or 4.0) if acc else 4.0
    cpi_series = get_uk_cpi_yoy_series()
    if not cpi_series.empty:
        combined_idx = cpi_series.index.union(value_df.index)
        cpi_on_value_dates = cpi_series.reindex(combined_idx).sort_index().ffill().reindex(value_df.index)
        annual_rate = cpi_on_value_dates / 100.0 + target_pct / 100.0
        daily_rate = (1 + annual_rate) ** (1 / 365) - 1
        daily_rate = daily_rate.fillna(0.0)
        daily_rate.iloc[0] = 0.0  # anchor the line to start_value exactly on the pension's own start date
        cumulative = (1 + daily_rate).cumprod()
        result[f"UK CPI + {target_pct:g}% Target"] = start_value * cumulative

    for row in get_benchmark_tickers(account_id):
        ticker, display_name = row["ticker"], row["display_name"]
        hist = load_or_fetch_daily_history(ticker)
        if hist is None or hist.empty or "Close" not in hist.columns:
            continue
        close = hist["Close"]
        combined_idx = close.index.union(value_df.index)
        close_on_value_dates = close.reindex(combined_idx).sort_index().ffill().reindex(value_df.index)
        if not close_on_value_dates.notna().any():
            continue
        start_price = close_on_value_dates.dropna().iloc[0]
        if not start_price:
            continue
        result[display_name] = start_value * (close_on_value_dates / start_price)

    return result


def pension_activities(account_id: int) -> list:
    """Activities enriched with a running total-units balance, walked chronologically (oldest
    first, matching get_transactions' own order) before the page reverses it for newest-first
    display — a Pension ledger has no cash balance to sanity-check against, so this running total
    is the equivalent cross-check."""
    running_units = 0.0
    rows = []
    for txn in get_transactions(account_id):
        qty = txn["quantity"] or 0.0
        if txn["txn_type"] == "Buy":
            running_units += qty
        elif txn["txn_type"] == "Sell":
            running_units -= qty
        rows.append({
            **txn,
            "total_base": transaction_total_base(txn),
            "running_units": round(running_units, 6),
        })
    return rows


def record_pension_fee(
    account_id: int, txn_date: str, units_after: Optional[float] = None,
    units_removed: Optional[float] = None, unit_price: Optional[float] = None,
) -> dict:
    """'Admin Fee': the provider's portal sometimes shows the units remaining after the fee, and
    sometimes states the units deducted directly — accepts either. When given `units_after`, units
    held *before* the fee already come from the existing ledger, so the delta is the fee size."""
    acc = get_account(account_id)
    if not acc:
        return {"error": "Account not found."}
    if acc["account_type"] != "Pension":
        return {"error": "Only Pension accounts support admin fees."}
    if (units_after is None) == (units_removed is None):
        return {"error": "Provide exactly one of units_after or units_removed."}
    from accounts.account_scraper_engine import pension_ticker
    from accounts.account_scraper_engine import price_as_of as scraped_price_as_of

    ticker = pension_ticker(account_id)
    units_before = pension_units_as_of(account_id, txn_date)
    if units_removed is None:
        units_removed = units_before - units_after
    if units_removed <= _EPS:
        return {"error": f"units_after ({units_after}) must be less than the units currently held ({units_before})."}
    if units_removed > units_before + _EPS:
        return {"error": f"units_removed ({units_removed}) cannot exceed the units currently held ({units_before})."}
    price = unit_price if unit_price is not None else scraped_price_as_of(account_id, txn_date)
    if not price:
        return {"error": "No unit price available for that date — import or scrape price history first, or supply unit_price."}
    txn_id = add_transaction(
        account_id, "Sell", txn_date, ticker=ticker,
        company_name=acc["name"], currency=acc["currency"], quantity=units_removed, unit_price=price,
        update_cash=False, price_in_pence=False, notes="Pension admin fee",
    )
    if txn_id is None:
        return {"error": "Failed to record the admin fee."}
    return {"txn_id": txn_id, "units_removed": round(units_removed, 6), "unit_price": price, "fee_cost": round(units_removed * price, 2)}


def confirm_autotopup(account_id: int, pending_id: int, amount: float, txn_date: str) -> dict:
    """Posts the deferred Auto Top-up as a real 'Cash' deposit only once the user confirms the
    amount/date that actually landed — the scheduled date alone never touches the cash balance."""
    pending = get_pending_topup(pending_id)
    if not pending or pending["account_id"] != account_id:
        return {"error": "Pending top-up not found."}
    if pending["status"] != "pending":
        return {"error": f"This top-up has already been {pending['status']}."}
    acc = get_account(account_id)
    if not acc:
        return {"error": "Account not found."}
    exchange_rate = fx_rate_on_date(acc["currency"], txn_date)
    if exchange_rate is None:
        return {"error": f"No {acc['currency']} exchange rate is available for {txn_date} yet — try again shortly."}
    txn_id = add_transaction(
        acc["id"], "Cash", txn_date, currency=acc["currency"], quantity=1, unit_price=amount,
        exchange_rate=exchange_rate, update_cash=True, notes=acc.get("autotopup_notes") or "Auto Top-up",
    )
    if txn_id is None:
        return {"error": "Failed to record the top-up transaction."}
    resolve_pending_topup(pending_id, "confirmed", confirmed_amount=amount, confirmed_date=txn_date, txn_id=txn_id)
    return {"txn_id": txn_id}


def dismiss_autotopup(account_id: int, pending_id: int) -> dict:
    pending = get_pending_topup(pending_id)
    if not pending or pending["account_id"] != account_id:
        return {"error": "Pending top-up not found."}
    if pending["status"] != "pending":
        return {"error": f"This top-up has already been {pending['status']}."}
    resolve_pending_topup(pending_id, "dismissed")
    return {"status": "success"}


def list_scope_accounts_with_values() -> Tuple[List[Dict], float]:
    """Every account with holdings (Ghostfolio active accounts + built-in Trading accounts),
    each with its current value — shared by the Monte Carlo and Portfolio Tearsheet account
    pickers. Local xray_engine import avoids a circular import (xray_engine imports from
    this module)."""
    from risk.xray_engine import GhostfolioXRayClient, resolve_scope_holdings

    config = load_config()
    gf_accounts = config.get("GHOSTFOLIO_ACCOUNTS", {})
    discovered = {a["id"]: a["name"] for a in gf_accounts.get("discovered", [])}
    active_ids = gf_accounts.get("active", [])

    accounts: List[Dict] = []
    if active_ids:
        client = GhostfolioXRayClient()
        if client.is_configured and client.authenticate():
            for acc_id in active_ids:
                _, value = client.get_holdings([acc_id])
                accounts.append({"id": acc_id, "name": discovered.get(acc_id, acc_id), "value": round(value, 2)})

    for acc in get_accounts():
        if acc["account_type"] != "Trading":
            continue
        scope_id = f"acct:{acc['id']}"
        try:
            _, value = resolve_scope_holdings(scope_id)
        except RuntimeError:
            continue
        accounts.append({"id": scope_id, "name": acc["name"], "value": round(value, 2)})

    total = round(sum(a["value"] for a in accounts), 2)
    return accounts, total
