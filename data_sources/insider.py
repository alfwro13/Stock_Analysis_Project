"""Insider trades for the Insider Trading Alerts: a US ticker's stored finviz trades while its quote page is current, otherwise Yahoo's, which are stored in insider_transactions beside them."""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from constants import DATA_SOURCE_INSIDER_MAX_AGE_DAYS
from data_sources import finviz, router
from data_sources.registry import INSIDER_ORDER, market_of
from data_sources.types import Dataset
from db import data_source_stores as stores
from db import data_sources as store

YAHOO = "yahoo"
BUY = "Buy"
_YAHOO_BUY = re.compile(r"Buy|Purchase|Acquisition|P -|P-", re.IGNORECASE)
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
    if text.lower().startswith("sale"):
        return "Sale"
    if "exercise" in text.lower():
        return "Option Exercise"
    return _YAHOO_PRICE_TAIL.sub("", text) or text


def yahoo_rows(frame: Optional[pd.DataFrame]) -> list[tuple]:
    """Yahoo's insider_transactions frame as insider_transactions rows (trade_date, insider, txn_type, shares, relationship, price, value, shares_after, filed_at, filing_url); a row without a date, name, action or share count is skipped."""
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


def recent_trades(ticker: str, since_date: str) -> Optional[tuple[str, list[dict]]]:
    """(source, its trades on or after since_date) from the first source in INSIDER_ORDER with current data; None when Yahoo answered nothing (failed or no trades)."""
    now = datetime.now(timezone.utc)
    for source in INSIDER_ORDER[market_of(ticker)]:
        if source == finviz.SOURCE:
            seen_since = store.utc_stamp(now - timedelta(days=DATA_SOURCE_INSIDER_MAX_AGE_DAYS))
            if finviz.limits()["enabled"] and stores.page_seen_since(ticker, source, seen_since):
                return source, stores.insider_trades(ticker, source, since_date)
        elif source == YAHOO:
            fetched = router.get(Dataset.INSIDER_TX, ticker, purpose="store")
            if fetched is None:
                return None
            stores.save_insider_trades(ticker, YAHOO, store.utc_stamp(now), yahoo_rows(fetched.value))
            return YAHOO, stores.insider_trades(ticker, YAHOO, since_date)
    return None
