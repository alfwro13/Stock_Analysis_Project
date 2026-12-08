import csv
import hashlib
import io
import logging
import math
import re
from datetime import datetime
from typing import Callable, Optional

import pandas as pd

from accounts import accounts_engine
from accounts.accounts_engine import fx_rate_on_date
from accounts.treasury_bill_engine import buy_treasury_bill
from config import BASE_CURRENCY
from constants import CSV_IMPORT_MAX_ROWS, CSV_IMPORT_MAX_TICKERS
from db.database import get_connection
from db.account_store import (
    add_import_link, add_transaction, get_import_links, get_isin_tickers, get_transactions, update_transaction,
)
from time_engine import to_local
from utils import is_currency_code, is_synthetic_ticker, is_valid_ticker, normalize_ticker
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)


def _cached_ticker_currency(ticker: str) -> Optional[str]:
    """asset_profiles is the app's own authoritative source for a ticker's trading currency (the
    GBp/GBX pence convention is built around this field everywhere else) — trusted over a broker
    export's self-reported currency, which has been observed to report GBP for LSE pence stocks."""
    if not ticker:
        return None
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT currency FROM asset_profiles WHERE ticker = ?", (ticker,))
        row = cursor.fetchone()
        return row["currency"] if row and row["currency"] else None
    except Exception as e:
        logger.error("Failed to look up cached currency for %s: %s", ticker, e)
        return None
    finally:
        if conn:
            conn.close()


_CSV_CASH_TYPE_MAP = {"TOP_UP": "Cash", "DIRECT_DEBIT_ALLOCATED": "Cash", "INTEREST_FROM_CASH": "Interest"}
_CSV_IGNORED_TYPES = ("INTERNAL_TRANSFER", "MONTHLY_STATEMENT", "TAX_CERTIFICATE")
_TBILL_TITLE_RE = re.compile(r"^UK T-Bill (\d{2}/\d{2}/\d{2})$")
_LSE_VENUES = ("London Stock Exchange", "AQST")
_CSV_REQUIRED_COLUMNS = (
    "Title", "Type", "Timestamp", "Account Currency", "Total Amount in Account Currency",
    "Buy / Sell", "Ticker", "Price per Share in Account Currency", "Stamp Duty", "Quantity",
    "Instrument Currency", "Price per Share", "FX Fee Amount", "Dividend Eligible Quantity",
    "Dividend Amount Per Share", "Dividend Withheld Tax Amount", "Dividend Net Distribution Amount",
)


class _NonFiniteNumber(ValueError):
    pass


CSV_QUANTITY_DUST = 1e-6
# Wide enough for an intraday fill against the day's close, far narrower than the 1.5x of the smallest split.
_SPLIT_PRICE_TOLERANCE = math.log(1.3)
_SPLIT_CLOSE_MAX_GAP_DAYS = 7


def _split_ratio_text(factor: float) -> str:
    return f"{factor:g}:1" if factor >= 1 else f"1:{1 / factor:g}"


class SplitRestater:
    """Puts Buy/Sell rows a broker exported in units from before a later split into today's units, fetching each ticker's Yahoo splits and closes at most once per import."""

    def __init__(self):
        self._splits: dict[str, Optional[list]] = {}
        self._closes: dict[str, Optional[pd.Series]] = {}
        self._unchecked: set[str] = set()
        self.factors: dict[str, float] = {}
        self.adjusted_rows: list[dict] = []
        self.warnings: list[dict] = []

    def _ticker_splits(self, ticker: str) -> Optional[list]:
        if ticker not in self._splits:
            actions = yahoo_engine.get_ticker_actions(ticker)
            if actions is None:
                self._splits[ticker] = None
            elif "Stock Splits" not in actions:
                self._splits[ticker] = []
            else:
                splits = actions["Stock Splits"]
                # Yahoo dates a split by its ex-date in the exchange's own zone; Timestamp.date() keeps that local date.
                self._splits[ticker] = [(d.date().isoformat(), float(v)) for d, v in splits[splits > 0].items()]
        return self._splits[ticker]

    def _close_on(self, ticker: str, txn_date: str) -> Optional[float]:
        if ticker not in self._closes:
            history = yahoo_engine.get_unadjusted_history(ticker)
            self._closes[ticker] = None if history is None or "Close" not in history else history["Close"].dropna()
        closes = self._closes[ticker]
        if closes is None:
            return None
        day = pd.Timestamp(txn_date)
        upto = closes[closes.index <= day]
        if upto.empty or (day - upto.index[-1]).days > _SPLIT_CLOSE_MAX_GAP_DAYS:
            return None
        return float(upto.iloc[-1])

    def _warn(self, txn_date: str, ticker: str, reason: str) -> None:
        self.warnings.append({"date": txn_date, "ticker": ticker, "reason": reason})

    def restate(self, mapped: dict) -> None:
        """A trade dated before a split is restated (quantity x factor, price / factor, cost kept, CSV values in `notes`) only when the file price sits on the pre-split scale, since some brokers already export older trades in post-split units."""
        if mapped.get("txn_type") not in ("Buy", "Sell") or "tbill_maturity_date" in mapped:
            return
        ticker, txn_date = mapped["ticker"], mapped["txn_date"]
        splits = self._ticker_splits(ticker)
        if splits is None:
            if ticker not in self._unchecked:
                self._unchecked.add(ticker)
                self._warn(txn_date, ticker, "split history unavailable from Yahoo; units not checked for splits")
            return
        later = [(d, v) for d, v in splits if d > txn_date]
        if not later:
            return
        price = mapped["unit_price"]
        close = self._close_on(ticker, txn_date)
        if not close or close <= 0 or price <= 0:
            self._warn(txn_date, ticker, "split after this trade; no Yahoo close for the trade date to check its units")
            return
        candidates = [(1.0, [])] + [(math.prod(v for _, v in later[i:]), later[i:]) for i in range(len(later))]
        factor, run = min(candidates, key=lambda c: abs(math.log(price / close / c[0])))
        if abs(math.log(price / close / factor)) > _SPLIT_PRICE_TOLERANCE:
            self._warn(txn_date, ticker, "split after this trade; the file price matches neither the pre- nor the post-split price, units left as in the file")
            return
        if not run:
            return
        quantity = mapped["quantity"]
        splits_text = "; ".join(f"{ticker} {_split_ratio_text(v)} split, {d}" for d, v in run)
        mapped["quantity"] = quantity * factor
        mapped["unit_price"] = price / factor
        mapped["notes"] = f"Restated in post-split units ({splits_text}): CSV had {quantity:.10g} @ {price:.10g}"
        self.factors[ticker] = max(self.factors.get(ticker, 1.0), factor)
        self.adjusted_rows.append({"date": txn_date, "ticker": ticker, "reason": f"restated in post-split units ({splits_text})"})


def settle_booked_sells(account_id: int, booked_ids: set, factors: dict) -> tuple:
    """Walks the account's Buy/Sell rows in ledger order: a Sell booked by this import that misses the held quantity by rounding dust is set to it (proceeds kept, CSV values in `notes`); a larger excess is reported, since the ledger silently counts only the held quantity. Returns (adjusted_rows, warnings)."""
    held: dict[str, float] = {}
    adjusted, warnings = [], []
    for txn in get_transactions(account_id):
        ticker = txn["ticker"]
        if txn["txn_type"] not in ("Buy", "Sell") or not ticker or is_synthetic_ticker(ticker):
            continue
        shares = held.get(ticker, 0.0)
        qty = txn["quantity"] or 0.0
        if txn["txn_type"] == "Buy":
            held[ticker] = shares + qty
            continue
        if txn["id"] in booked_ids:
            # A split restatement multiplies the file's quantity rounding by its factor.
            dust = round(CSV_QUANTITY_DUST * max(1.0, factors.get(ticker, 1.0)), 9)
            gap = qty - shares
            if shares > 0 and gap != 0 and round(abs(gap), 9) <= dust:
                unit_price = txn["unit_price"] or 0.0
                note = f"Quantity set to the held quantity to clear rounding dust (was {qty:.10g} @ {unit_price:.10g})"
                notes = f"{txn['notes']}; {note}" if txn["notes"] else note
                if update_transaction(txn["id"], quantity=shares, unit_price=unit_price * qty / shares, notes=notes):
                    adjusted.append({"date": txn["txn_date"], "ticker": ticker, "reason": "Sell quantity set to the held quantity (rounding dust)"})
                    qty = shares
            elif round(gap, 9) > dust:
                warnings.append({
                    "date": txn["txn_date"], "ticker": ticker,
                    "reason": f"Sell of {qty:.10g} exceeds the {shares:.10g} held; the ledger counts only the held quantity",
                })
        held[ticker] = max(shares - qty, 0.0)
    return adjusted, warnings


def _csv_float(value: Optional[str]) -> float:
    try:
        number = float(value) if value not in (None, "") else 0.0
    except ValueError:
        return 0.0
    if not math.isfinite(number):
        raise _NonFiniteNumber(value)
    return number


def _csv_date(value: str) -> str:
    """Freetrade's activity export stamps rows in UTC (a 23:59:59Z Direct Debit belongs to the next UK day), the older GIA export as a bare DD/MM/YYYY."""
    value = value.strip()
    if "T" in value:
        return to_local(datetime.fromisoformat(value.replace("Z", "+00:00"))).date().isoformat()
    return datetime.strptime(value, "%d/%m/%Y").date().isoformat()


class TickerResolver:
    """Freetrade exports bare symbols (LLOY, not LLOY.L): the ledger's own ISIN pairs win (they also follow a renamed listing such as PHNX -> SDLF), then the order's venue, then a known `.L` listing for a non-US ISIN."""

    def __init__(self, rows: list):
        self._by_isin = get_isin_tickers()
        self._venue_by_isin = {
            (r.get("ISIN") or "").strip().upper(): (r.get("Venue") or "").strip()
            for r in rows if (r.get("Type") or "").strip() == "ORDER" and r.get("ISIN") and r.get("Venue")
        }

    def resolve(self, raw_ticker: str, isin: Optional[str], venue: Optional[str]) -> str:
        ticker = normalize_ticker(raw_ticker)
        isin = (isin or "").strip().upper()
        if isin and isin in self._by_isin:
            return self._by_isin[isin]
        if "." in ticker:
            return ticker
        venue = (venue or "").strip() or self._venue_by_isin.get(isin, "")
        if venue in _LSE_VENUES:
            return f"{ticker}.L"
        if not venue and isin and not isin.startswith("US") and accounts_engine._ticker_known(f"{ticker}.L"):
            return f"{ticker}.L"
        return ticker


def _map_tbill_order(row: dict, title_match: re.Match, txn_date: str, account_currency: str) -> tuple:
    if (row.get("Buy / Sell") or "").strip().upper() != "BUY":
        return None, "tbill_sell", None
    try:
        maturity_date = datetime.strptime(title_match.group(1), "%d/%m/%y").date().isoformat()
    except ValueError:
        return None, "bad_date", None
    return {
        "txn_type": "Buy",
        "txn_date": txn_date,
        "currency": account_currency,
        "quantity": 1.0,
        "unit_price": _csv_float(row.get("Total Amount in Account Currency")),
        "tbill_face_value": _csv_float(row.get("Quantity")),
        "tbill_maturity_date": maturity_date,
        "notes": row.get("Title") or None,
    }, None, None


def _map_csv_row(row: dict, resolve_ticker: Optional[Callable] = None) -> tuple:
    """One GIA-style CSV row -> add_transaction() kwargs, or (None, reason, ticker) to skip.
    A UK Treasury Bill order carries `tbill_face_value`/`tbill_maturity_date` and is booked through buy_treasury_bill().
    See assets/csv_import_format.md for the column spec and the exchange-rate derivation."""
    row_type = (row.get("Type") or "").strip()
    if not row_type:
        return None, "blank_row", None
    if row_type in _CSV_IGNORED_TYPES:
        return None, "ignored", None

    try:
        txn_date = _csv_date(row.get("Timestamp") or "")
    except ValueError:
        return None, "bad_date", None
    account_currency = (row.get("Account Currency") or BASE_CURRENCY).strip()

    if row_type in _CSV_CASH_TYPE_MAP:
        if not is_currency_code(account_currency):
            return None, "bad_currency", None
        exchange_rate = 1.0 if account_currency == BASE_CURRENCY else fx_rate_on_date(account_currency, txn_date)
        if exchange_rate is None:
            return None, "no_fx_rate", None
        return {
            "txn_type": _CSV_CASH_TYPE_MAP[row_type],
            "txn_date": txn_date,
            "currency": account_currency,
            "unit_price": _csv_float(row.get("Total Amount in Account Currency")),
            "exchange_rate": exchange_rate,
            "notes": row.get("Title") or None,
        }, None, None

    if row_type not in ("ORDER", "DIVIDEND"):
        return None, "unknown_type", None

    title_match = _TBILL_TITLE_RE.match((row.get("Title") or "").strip())
    if row_type == "ORDER" and title_match:
        return _map_tbill_order(row, title_match, txn_date, account_currency)

    if not row.get("Ticker"):
        ticker = None
    elif resolve_ticker:
        ticker = resolve_ticker(row["Ticker"], row.get("ISIN"), row.get("Venue"))
    else:
        ticker = normalize_ticker(row["Ticker"])
    if not ticker:
        return None, "no_ticker", "(no ticker)"
    if not is_valid_ticker(ticker):
        return None, "bad_ticker", ticker

    currency = (row.get("Instrument Currency") or account_currency).strip()
    if not is_currency_code(currency) or not is_currency_code(account_currency):
        return None, "bad_currency", ticker
    company_name = row.get("Title") or None
    isin = row.get("ISIN") or None

    # Brokers commonly report LSE trade prices already converted to GBP, but this app's own
    # market-data feed (Yahoo via asset_profiles/stock_signals/Parquet) always quotes these same
    # tickers in GBp pence — the only thing that matters for `price_in_pence` is which convention
    # the *market-data lookup* uses, not what currency the broker chose to display. Trust the app's
    # own cache over the file when it disagrees, same fix already applied to Ghostfolio import for
    # the identical mismatch (see `_cached_ticker_currency`'s docstring).
    pence_override = currency != "GBp" and _cached_ticker_currency(ticker) == "GBp"
    if pence_override:
        currency = "GBp"

    if row_type == "ORDER":
        buy_sell = (row.get("Buy / Sell") or "").strip().upper()
        txn_type = "Buy" if buy_sell == "BUY" else "Sell"
        price_native = _csv_float(row.get("Price per Share"))
        price_account = _csv_float(row.get("Price per Share in Account Currency"))
        exchange_rate = price_account / price_native if price_native else 1.0
        fee_account = _csv_float(row.get("Stamp Duty")) + _csv_float(row.get("FX Fee Amount"))
        fee_native = fee_account / exchange_rate if exchange_rate else fee_account
        mapped = {
            "txn_type": txn_type,
            "txn_date": txn_date,
            "ticker": ticker,
            "isin": isin,
            "company_name": company_name,
            "currency": currency,
            "quantity": _csv_float(row.get("Quantity")),
            "unit_price": price_native,
            "fee": round(fee_native, 6),
            "exchange_rate": exchange_rate,
            "price_in_pence": currency == "GBp",
        }
    else:
        net_distribution = _csv_float(row.get("Dividend Net Distribution Amount"))
        total_account = _csv_float(row.get("Total Amount in Account Currency"))
        exchange_rate = total_account / net_distribution if net_distribution and currency != account_currency else 1.0
        mapped = {
            "txn_type": "Dividend",
            "txn_date": txn_date,
            "ticker": ticker,
            "isin": isin,
            "company_name": company_name,
            "currency": currency,
            "quantity": _csv_float(row.get("Dividend Eligible Quantity")),
            "unit_price": _csv_float(row.get("Dividend Amount Per Share")),
            "fee": _csv_float(row.get("Dividend Withheld Tax Amount")),
            "exchange_rate": exchange_rate,
            "price_in_pence": currency == "GBp",
        }

    if pence_override:
        mapped["unit_price"] *= 100
        mapped["fee"] *= 100
        mapped["exchange_rate"] *= 0.01

    if not all(math.isfinite(v) for v in mapped.values() if isinstance(v, float)):
        return None, "bad_number", ticker
    return mapped, None, None


_ROW_KEY_COLUMNS = ("Type", "Timestamp", "Ticker", "ISIN", "Total Amount in Account Currency", "Quantity")


def csv_row_key(row: dict) -> str:
    """Identifying cells of one export row; identical rows in one file (three same-day £500 Top ups) are told apart by their occurrence count."""
    return "|".join(row.get(k, "") or "" for k in _ROW_KEY_COLUMNS)


def csv_source_ref(row: dict, occurrence: int) -> str:
    """Stable identity of one export row for account_import_links: Freetrade's own Order ID when present, else a hash of the row's identifying cells."""
    order_id = (row.get("Order ID") or "").strip()
    if order_id:
        return f"ft:order:{order_id}"
    return "ft:" + hashlib.sha1(f"{csv_row_key(row)}|{occurrence}".encode("utf-8")).hexdigest()


def _ticker_resolvable(ticker: str) -> bool:
    """A live Yahoo miss is retried once. `get_ticker_info` swallows every exception (including the
    HTTP 429 circuit breaker), so a single transient rate-limit hit on an otherwise-valid ticker
    looks identical to a genuinely delisted one — without a retry it gets permanently skipped from
    the import. The retry's own `get_ticker_info` call waits out any in-progress 429 cooldown via
    yahoo_engine's existing rate-limit lock before trying again, so no extra backoff is needed here."""
    if accounts_engine._ticker_known(ticker):
        return True
    return bool(yahoo_engine.get_ticker_info(ticker)) or bool(yahoo_engine.get_ticker_info(ticker))


_CSV_SKIP_REASON_LABELS = {
    "no_ticker": "no ticker in file",
    "bad_ticker": "ticker is not a valid ticker symbol",
    "unknown_type": "unrecognized row type",
    "bad_date": "unparseable date",
    "bad_currency": "currency is not a 3-letter code",
    "bad_number": "a number in the row is not finite",
    "no_fx_rate": "no exchange rate available for that date",
    "unresolved_ticker": "ticker not found (possibly delisted or mistyped)",
    "tbill_sell": "Treasury Bill sale (the maturity payout is posted automatically)",
    "duplicate": "already imported",
    "db_error": "database error",
}


def read_csv_rows(csv_text: str) -> tuple:
    """(rows, None) or (None, error message) after the header and size checks shared by both import paths."""
    reader = csv.DictReader(io.StringIO(csv_text))
    header = set(reader.fieldnames or [])
    missing = [c for c in _CSV_REQUIRED_COLUMNS if c not in header]
    if missing:
        return None, f"CSV is missing required column(s): {', '.join(missing)}"
    rows = list(reader)
    if len(rows) > CSV_IMPORT_MAX_ROWS:
        return None, f"CSV has more than {CSV_IMPORT_MAX_ROWS} rows."
    if len({(r.get("Ticker") or "").strip() for r in rows} - {""}) > CSV_IMPORT_MAX_TICKERS:
        return None, f"CSV has more than {CSV_IMPORT_MAX_TICKERS} different tickers."
    return rows, None


def add_mapped_transaction(account_id: int, mapped: dict) -> Optional[int]:
    """Books one mapped row; a Treasury Bill goes through buy_treasury_bill() so it gets its own TBILL- ticker and maturity record. Returns the (Buy) transaction id."""
    if "tbill_maturity_date" in mapped:
        result = buy_treasury_bill(
            account_id, mapped["txn_date"], mapped["tbill_face_value"], mapped["unit_price"],
            mapped["tbill_maturity_date"], notes=mapped.get("notes"),
        )
        if result.get("error"):
            logger.warning("CSV import: Treasury Bill dated %s not booked: %s", mapped["txn_date"], result["error"])
            return None
        return result["txn_id"]
    return add_transaction(account_id=account_id, **mapped)


def import_csv_activities(account_id: int, csv_text: str) -> dict:
    """Imports a GIA/broker-export CSV (see assets/csv_import_format.md) into one built-in account.
    Rows whose ticker can't be resolved are skipped outright (not imported with a "Needs Review"
    flag) — there is no real market data to attach them to. Every skipped row (other than
    `INTERNAL_TRANSFER`/blank rows, which are expected noise) is reported back with its date and
    ticker so the operator can find the exact row in their file."""
    rows, error = read_csv_rows(csv_text)
    if error:
        return {"error": error}
    resolver = TickerResolver(rows)
    restater = SplitRestater()

    linked_refs = set(get_import_links(account_id))
    ticker_ok: dict[str, bool] = {}
    occurrence_counts: dict[str, int] = {}
    skipped_rows: list[dict] = []

    imported = 0
    ignored = 0
    booked_ids: set[int] = set()

    def _skip(reason: str, date: Optional[str], ticker: Optional[str]) -> None:
        skipped_rows.append({"date": date, "ticker": ticker or None, "reason": _CSV_SKIP_REASON_LABELS[reason]})

    for row in rows:
        try:
            mapped, reason, unresolved_key = _map_csv_row(row, resolver.resolve)
        except _NonFiniteNumber:
            mapped, reason, unresolved_key = None, "bad_number", None
        if mapped is None:
            if reason == "ignored":
                ignored += 1
            elif reason != "blank_row":
                _skip(reason, row.get("Timestamp"), unresolved_key or row.get("Ticker"))
            continue

        ticker = mapped.get("ticker")
        if ticker:
            if ticker not in ticker_ok:
                ticker_ok[ticker] = _ticker_resolvable(ticker)
            if not ticker_ok[ticker]:
                _skip("unresolved_ticker", mapped["txn_date"], ticker)
                continue

        row_key = csv_row_key(row)
        occurrence_counts[row_key] = occurrence_counts.get(row_key, 0) + 1
        source_ref = csv_source_ref(row, occurrence_counts[row_key])
        if source_ref in linked_refs:
            _skip("duplicate", mapped["txn_date"], ticker)
            continue

        restater.restate(mapped)
        txn_id = add_mapped_transaction(account_id, mapped)
        if txn_id is None:
            _skip("db_error", mapped["txn_date"], ticker)
            continue
        add_import_link(account_id, source_ref, txn_id, "imported")
        booked_ids.add(txn_id)
        imported += 1

    settled, oversold = settle_booked_sells(account_id, booked_ids, restater.factors)
    return {
        "imported": imported,
        "skipped": len(skipped_rows),
        "ignored": ignored,
        "skipped_rows": skipped_rows,
        "adjusted_rows": restater.adjusted_rows + settled,
        "warnings": restater.warnings + oversold,
    }
