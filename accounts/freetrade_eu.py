import logging
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from db.database import get_connection

from constants import FREETRADE_PAGE_MISSING_RETRY_DAYS
from utils import is_currency_code, is_valid_ticker, normalize_ticker
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

Venue = namedtuple("Venue", ["letter", "suffix", "yahoo_exchange", "label"])

# Freetrade venue MIC -> the sitemap's venue letter, the Yahoo suffix and exchange code, and the market_universe label.
EU_VENUES: Dict[str, Venue] = {
    "XPAR": Venue("p", ".PA", "PAR", "Euronext Paris"),
    "XAMS": Venue("a", ".AS", "AMS", "Euronext Amsterdam"),
    "XBRU": Venue("b", ".BR", "BRU", "Euronext Brussels"),
    "XLIS": Venue("u", ".LS", "LIS", "Euronext Lisbon"),
    "XETR": Venue("d", ".DE", "GER", "Xetra"),
    "MTAA": Venue("m", ".MI", "MIL", "Borsa Italiana"),
    "XHEL": Venue("h", ".HE", "HEL", "Nasdaq Helsinki"),
    "XSTO": Venue(None, ".ST", "STO", "Nasdaq Stockholm"),
    "XWBO": Venue("v", ".VI", "VIE", "Wiener Börse"),
}
EU_COUNTRIES = frozenset({"AT", "BE", "DE", "FI", "FR", "IT", "NL", "PT", "SE"})
_LETTER_MICS = {v.letter: mic for mic, v in EU_VENUES.items() if v.letter}

STATUS_PENDING, STATUS_RESOLVED, STATUS_UNRESOLVED, STATUS_MANUAL = "pending", "resolved", "unresolved", "manual"
FLAGGED_STATUSES = (STATUS_RESOLVED, STATUS_MANUAL)

FLAG_SQL = """
    INSERT INTO market_universe (ticker, is_freetrade, exchange, quote_type)
    VALUES (?, 1, ?, ?)
    ON CONFLICT(ticker) DO UPDATE SET
        is_freetrade = 1,
        exchange = excluded.exchange,
        quote_type = COALESCE(market_universe.quote_type, excluded.quote_type)
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def page_missing_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=FREETRADE_PAGE_MISSING_RETRY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def sitemap_venue(symbol: str) -> Optional[str]:
    """The venue MIC from the trailing lowercase letter Freetrade appends to an EU sitemap symbol; None without one."""
    return _LETTER_MICS.get(symbol[-1]) if symbol and symbol[-1].islower() else None


def venue_for_ticker(ticker: str) -> Optional[Venue]:
    upper = ticker.upper()
    return next((v for v in EU_VENUES.values() if upper.endswith(v.suffix)), None)


def resolve_listing(symbol: str, details: Dict) -> Tuple[str, Optional[str], Optional[str]]:
    """(status, ticker, reason) for an EU instrument page: resolved only on exactly one Yahoo listing of the page's ISIN
    on the Freetrade venue, whose Yahoo exchange and currency match; anything less is unresolved and nothing is guessed.
    A failed Yahoo call raises, so the entry stays pending."""
    mic = details.get("venue_mic") or sitemap_venue(symbol)
    if not mic:
        return STATUS_UNRESOLVED, None, "The Freetrade page names no trading venue."
    venue = EU_VENUES.get(mic)
    if venue is None:
        return STATUS_UNRESOLVED, None, f"Freetrade trades it on {mic}, a venue the app does not cover."
    isin, currency = details.get("isin"), details.get("currency")
    if not isin:
        return STATUS_UNRESOLVED, None, "The Freetrade page has no ISIN."
    if not is_currency_code(currency):
        return STATUS_UNRESOLVED, None, "The Freetrade page has no trading currency."

    on_venue = [
        l["symbol"] for l in yahoo_engine.isin_listings(isin)
        if l.get("exchange") == venue.yahoo_exchange and l["symbol"].upper().endswith(venue.suffix)
    ]
    if not on_venue:
        return STATUS_UNRESOLVED, None, f"Yahoo lists ISIN {isin} on no {venue.label} symbol."
    if len(on_venue) > 1:
        return STATUS_UNRESOLVED, None, f"Yahoo lists ISIN {isin} on {len(on_venue)} {venue.label} symbols ({', '.join(on_venue)})."
    ticker = on_venue[0]

    info = yahoo_engine.get_ticker_info(ticker, raise_errors=True)
    if not info or info.get("regularMarketPrice") is None:
        return STATUS_UNRESOLVED, None, f"Yahoo has no quote for {ticker}."
    if info.get("exchange") != venue.yahoo_exchange:
        return STATUS_UNRESOLVED, None, f"Yahoo places {ticker} on {info.get('exchange')}, not {venue.label}."
    if str(info.get("currency") or "").upper() != currency.upper():
        return STATUS_UNRESOLVED, None, f"Yahoo quotes {ticker} in {info.get('currency')}, Freetrade in {currency}."
    return STATUS_RESOLVED, ticker, None


def register_listings(cursor, entries: Iterable[Tuple[str, str]], prune: bool) -> None:
    """Adds new EU sitemap entries as pending; a full sitemap read also drops entries Freetrade no longer lists."""
    entries = list(entries)
    cursor.executemany("INSERT OR IGNORE INTO freetrade_eu_listings (country, symbol) VALUES (?, ?)", entries)
    if prune:
        listed = set(entries)
        gone = [k for k in cursor.execute("SELECT country, symbol FROM freetrade_eu_listings") if tuple(k) not in listed]
        cursor.executemany("DELETE FROM freetrade_eu_listings WHERE country = ? AND symbol = ?", [tuple(k) for k in gone])


def flagged_listings(cursor) -> List[Tuple[str, str, str]]:
    """(country, symbol, ticker) of every resolved or manually mapped EU entry."""
    return [tuple(r) for r in cursor.execute(
        "SELECT country, symbol, ticker FROM freetrade_eu_listings WHERE status IN (?, ?) AND ticker IS NOT NULL",
        FLAGGED_STATUSES,
    )]


def due_listings(cursor) -> List[Tuple[str, str]]:
    """Pending EU entries whose page is due: never-missing first, then those whose missing-page back-off has run out."""
    rows = cursor.execute(
        """
        SELECT country, symbol FROM freetrade_eu_listings
        WHERE status = ? AND (page_missing_at IS NULL OR page_missing_at < ?)
        ORDER BY page_missing_at IS NOT NULL, page_missing_at, country, symbol
        """,
        (STATUS_PENDING, page_missing_cutoff()),
    )
    return [tuple(r) for r in rows]


def listing_counts(cursor) -> Dict[str, int]:
    counts = {s: 0 for s in (STATUS_PENDING, STATUS_RESOLVED, STATUS_UNRESOLVED, STATUS_MANUAL)}
    for status, n in cursor.execute("SELECT status, COUNT(*) FROM freetrade_eu_listings GROUP BY status"):
        counts[status] = n
    counts["page_missing"] = cursor.execute(
        "SELECT COUNT(*) FROM freetrade_eu_listings WHERE status = ? AND page_missing_at >= ?",
        (STATUS_PENDING, page_missing_cutoff()),
    ).fetchone()[0]
    return counts


MAPPING_MESSAGES = {
    "bad_ticker": "Enter a Yahoo ticker on a covered EU venue (" + ", ".join(v.suffix for v in EU_VENUES.values()) + ").",
    "no_quote": "Yahoo has no quote for this ticker.",
    "currency_mismatch": "Yahoo quotes this ticker in another currency than the one Freetrade trades the instrument in.",
}


class MappingError(ValueError):
    """A manual Freetrade mapping the operator must correct; key is a MAPPING_MESSAGES entry."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


class YahooCheckFailed(RuntimeError):
    """Yahoo could not be asked about a manually entered ticker."""


def eu_listings_for_review() -> Dict:
    """EU entries that are unresolved or mapped by hand, for the Settings table."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        rows = cursor.execute(
            """
            SELECT country, symbol, status, ticker, isin, venue_mic, currency, company_name, reason, checked_at
            FROM freetrade_eu_listings WHERE status IN (?, ?)
            ORDER BY status DESC, country, symbol
            """,
            (STATUS_UNRESOLVED, STATUS_MANUAL),
        ).fetchall()
        counts = listing_counts(cursor)
    finally:
        if conn:
            conn.close()
    listings = []
    for r in rows:
        venue = EU_VENUES.get(r["venue_mic"]) if r["venue_mic"] else None
        listings.append({
            "country": r["country"], "symbol": r["symbol"], "status": r["status"], "ticker": r["ticker"],
            "isin": r["isin"], "venue": venue.label if venue else r["venue_mic"], "currency": r["currency"],
            "company_name": r["company_name"], "reason": r["reason"], "checked_at": r["checked_at"],
        })
    return {"listings": listings, "counts": counts}


def set_manual_mapping(country: str, symbol: str, ticker: Optional[str]) -> Dict:
    """Maps an EU entry to the operator's Yahoo ticker (checked against Yahoo), or with no ticker clears the mapping so the
    entry is resolved again from its page; raises LookupError for an unknown entry and MappingError for a ticker to correct."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT status, ticker, currency FROM freetrade_eu_listings WHERE country = ? AND symbol = ?", (country, symbol)
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if row is None:
        raise LookupError(f"Freetrade lists no EU instrument {country}/{symbol}.")

    venue = None
    ticker = (ticker or "").strip() or None
    if ticker:
        ticker = normalize_ticker(ticker)
        venue = venue_for_ticker(ticker)
        if not is_valid_ticker(ticker) or venue is None:
            raise MappingError("bad_ticker")
        try:
            info = yahoo_engine.get_ticker_info(ticker, raise_errors=True)
        except Exception as e:
            raise YahooCheckFailed(ticker) from e
        if not info or info.get("regularMarketPrice") is None:
            raise MappingError("no_quote")
        yahoo_currency = str(info.get("currency") or "").upper()
        if row["currency"] and yahoo_currency != row["currency"].upper():
            raise MappingError("currency_mismatch")

    previous = row["ticker"] if row["status"] in FLAGGED_STATUSES else None
    conn = None
    try:
        conn = get_connection()
        if ticker:
            conn.execute(
                "UPDATE freetrade_eu_listings SET status = ?, ticker = ?, reason = NULL, checked_at = ? WHERE country = ? AND symbol = ?",
                (STATUS_MANUAL, ticker, utc_now(), country, symbol),
            )
            conn.execute(FLAG_SQL, (ticker, venue.label, "EQUITY"))
        else:
            conn.execute(
                "UPDATE freetrade_eu_listings SET status = ?, ticker = NULL, reason = NULL, checked_at = NULL, page_missing_at = NULL "
                "WHERE country = ? AND symbol = ?",
                (STATUS_PENDING, country, symbol),
            )
        if previous and previous != ticker:
            still_listed = conn.execute(
                "SELECT 1 FROM freetrade_eu_listings WHERE ticker = ? AND status IN (?, ?)", (previous, *FLAGGED_STATUSES)
            ).fetchone()
            if not still_listed:
                conn.execute("UPDATE market_universe SET is_freetrade = 0 WHERE ticker = ?", (previous,))
        conn.commit()
    finally:
        if conn:
            conn.close()
    return {"country": country, "symbol": symbol, "mapping_status": STATUS_MANUAL if ticker else STATUS_PENDING, "ticker": ticker}
