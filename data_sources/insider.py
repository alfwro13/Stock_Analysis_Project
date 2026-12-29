"""Insider trades for the Insider Trading Alerts: a US ticker's stored finviz trades while its quote page is current, otherwise Yahoo's, which are stored in insider_transactions beside them."""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from constants import INSIDER_LATE_TRADE_MAX_DAYS
from data_sources import finviz, router
from data_sources.registry import INSIDER_ORDER, market_of
from data_sources.types import Dataset
from db import data_source_stores as stores
from db import data_sources as store
from db.helpers import get_company_names

YAHOO = "yahoo"
BUY = "Buy"
_LEGAL_FORMS = frozenset({"plc", "inc", "corp", "corporation", "co", "company", "ltd", "limited", "llc", "lp", "sa", "nv", "ag", "se", "spa", "asa", "ab"})
SALE = "Sale"
_YAHOO_BUY = re.compile(r"Buy|Bought|Purchase|Acquisition|P -|P-", re.IGNORECASE)
_YAHOO_PRICE = re.compile(r"at price ([\d,]+(?:\.\d+)?) per share", re.IGNORECASE)
_YAHOO_PRICE_TAIL = re.compile(r"\s+at price\b.*$", re.IGNORECASE)


def _column(frame: pd.DataFrame, names: tuple, fragments: tuple) -> Optional[str]:
    """yfinance has renamed these columns between versions: the known names first, then any column containing a fragment."""
    found = next((name for name in names if name in frame.columns), None)
    return found or next((c for c in frame.columns if any(f in str(c).lower() for f in fragments)), None)


def _number(value) -> Optional[float]:
    number = pd.to_numeric(re.sub(r"[$,]", "", str(value)), errors="coerce")
    return None if pd.isna(number) else float(number)


def _text(value) -> Optional[str]:
    return None if value is None or pd.isna(value) or not str(value).strip() else " ".join(str(value).split())


def yahoo_type(text: str) -> str:
    """Yahoo's free-text action in finviz's words: Buy, Sale, Option Exercise, or the text without its price."""
    if _YAHOO_BUY.search(text):
        return BUY
    if text.lower().startswith(("sale", "sold")):
        return SALE
    if "exercise" in text.lower():
        return "Option Exercise"
    return _YAHOO_PRICE_TAIL.sub("", text) or text


def yahoo_rows(frame: Optional[pd.DataFrame]) -> list[tuple]:
    """Yahoo's insider_transactions frame as insider_transactions rows (trade_date, insider, txn_type, shares, relationship, price, value, shares_after, filed_at, filing_url); a row without a date, name, action or share count is skipped. Yahoo gives London prices and values in US dollars too; about 1% of its London rows are in pounds, with nothing that marks them."""
    if frame is None or frame.empty:
        return []
    frame = frame.reset_index()
    date_col = _column(frame, ("Start Date", "Date", "Transaction Date"), ("date",))
    action_col = _column(frame, ("Text", "Transaction", "Action"), ("text", "trans", "action"))
    if date_col is None or action_col is None:
        return []
    shares_col = _column(frame, ("Shares",), ("share",))
    value_col = _column(frame, ("Value",), ("value",))
    rows = []
    for record in frame.to_dict("records"):
        stamp = pd.to_datetime(record.get(date_col), utc=True, errors="coerce")
        action = _text(record.get(action_col))
        insider = _text(record.get("Insider"))
        shares = _number(record.get(shares_col)) if shares_col else None
        if pd.isna(stamp) or action is None or insider is None or shares is None:
            continue
        price = _YAHOO_PRICE.search(action)
        rows.append((stamp.date().isoformat(), insider, yahoo_type(action), shares, _text(record.get("Position")),
                     _number(price.group(1)) if price else None, _number(record.get(value_col)) if value_col else None,
                     None, None, _text(record.get("URL"))))
    return rows


def _words(name: str) -> str:
    return " ".join(re.findall(r"\w+", name.casefold().replace(".", "")))


def _is_company(insider: str, company: str) -> bool:
    """A founder can carry the company's name ("Ralph Lauren" at "Ralph Lauren Corp"), so a name that only starts the company's needs a legal form of its own."""
    return bool(company) and (insider == company or (company.startswith(insider + " ") and not _LEGAL_FORMS.isdisjoint(insider.split())))


def _without_buybacks(ticker: str, trades: list[dict]) -> list[dict]:
    """Yahoo lists a company's purchases of its own shares among its insiders' trades, with the company as the insider. The stored company name may go on with the share class ("SSE PLC ORD 50P")."""
    company = _words(get_company_names([ticker]).get(ticker, "")) if trades else ""
    return [t for t in trades if not _is_company(_words(t["insider"]), company)]


def _alertable(ticker: str, source: str, since_date: str) -> list[dict]:
    oldest = (datetime.now(timezone.utc) - timedelta(days=INSIDER_LATE_TRADE_MAX_DAYS)).date().isoformat()
    late = stores.late_insider_trades(ticker, source, since_date, oldest, first_page_only=source == finviz.SOURCE)
    return _without_buybacks(ticker, late + stores.insider_trades(ticker, source, since_date))


def recent_trades(ticker: str, since_date: str) -> Optional[tuple[str, list[dict]]]:
    """(source, its trades on or after since_date, plus those up to INSIDER_LATE_TRADE_MAX_DAYS old that it first listed since then) from the first source in INSIDER_ORDER with current data; None when Yahoo answered nothing (failed or no trades)."""
    now = datetime.now(timezone.utc)
    for source in INSIDER_ORDER[market_of(ticker)]:
        if source == finviz.SOURCE:
            if finviz.stored_page_current(ticker):
                return source, _alertable(ticker, source, since_date)
        elif source == YAHOO:
            fetched = router.get(Dataset.INSIDER_TX, ticker, purpose="store")
            if fetched is None:
                return None
            stores.save_insider_trades(ticker, YAHOO, store.utc_stamp(now), yahoo_rows(fetched.value))
            return YAHOO, _alertable(ticker, YAHOO, since_date)
    return None


def stored_trades(ticker: str, since_date: str) -> tuple[Optional[str], list[dict]]:
    """(source, its stored trades on or after since_date, newest first) without ever fetching: the source recent_trades() would read, else the trades finviz's market-wide lists stored; (None, []) when nothing is stored."""
    current = [s for s in INSIDER_ORDER[market_of(ticker)] if s != finviz.SOURCE or finviz.stored_page_current(ticker)]
    for source in dict.fromkeys((*current, finviz.SOURCE)):
        trades = _without_buybacks(ticker, stores.insider_trades(ticker, source, since_date))
        if trades or (source == finviz.SOURCE and source in current):
            return (source if trades else None), trades[::-1]
    return None, []


def trade_totals(trades: list[dict], txn_type: str) -> Optional[dict]:
    """{trades, insiders, value} of one type, None without any; joint filers report the same trade once each, so equal date, price and share count add their value once."""
    chosen = [t for t in trades if t["txn_type"] == txn_type]
    if not chosen:
        return None
    values = {(t["trade_date"], t["price"], t["shares"]): t["value"] for t in chosen if t["value"] is not None}
    return {"trades": len(chosen), "insiders": len({t["insider"] for t in chosen}), "value": sum(values.values()) if values else None}
