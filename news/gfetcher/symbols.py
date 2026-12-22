from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from . import store
from .client import GoogleClient
from .parse import parse_quote_page

# Yahoo exchange code -> Google exchange. Google confirmed every listing on these codes under this exchange and our own symbol.
YAHOO_TO_GOOGLE_EXCHANGE = {"NYQ": "NYSE", "NMS": "NASDAQ", "NCM": "NASDAQ", "NGM": "NASDAQ", "LSE": "LON"}

# Registry ticker -> Google index code. Each was checked against the live page. Google has no KOSPI 200 page, so ^KS200
# reads the KOSPI composite, whose news is the same Korean-market news.
INDEX_SYMBOLS = {
    "^FTSE": ("UKX", "INDEXFTSE"),
    "^FTMC": ("MCX", "INDEXFTSE"),
    "^GSPC": (".INX", "INDEXSP"),
    "^NDX": ("NDX", "INDEXNASDAQ"),
    "^DJI": (".DJI", "INDEXDJX"),
    "^RUT": ("RUT", "INDEXRUSSELL"),
    "^VIX": ("VIX", "INDEXCBOE"),
    "^N225": ("NI225", "INDEXNIKKEI"),
    "^HSI": ("HSI", "INDEXHANGSENG"),
    "000001.SS": ("000001", "SHA"),
    "^AXJO": ("XJO", "INDEXASX"),
    "^STOXX50E": ("SX5E", "INDEXSTOXX"),
    "^GDAXI": ("DAX", "INDEXDB"),
    "^FCHI": ("PX1", "INDEXEURO"),
    "^IBEX": ("I", "INDEXBME"),
    "^KS200": ("KOSPI", "KRX"),
}
MAPPED = ("found", "derived")
NOT_FOUND_RETRY = timedelta(days=7)
REDIRECT_RETRY = timedelta(days=7)


@dataclass
class Resolved:
    symbol: str
    exchange: str


def derived_listing(ticker: str, yahoo_exchange: str) -> Optional[Resolved]:
    """The Google listing implied by Yahoo's exchange code; None for another exchange or a symbol with a dot or dash, which Google may spell differently."""
    exchange = YAHOO_TO_GOOGLE_EXCHANGE.get(yahoo_exchange)
    symbol = ticker.upper().removesuffix(".L") if exchange == "LON" else ticker.upper()
    if exchange is None or "." in symbol or "-" in symbol:
        return None
    return Resolved(symbol, exchange)


def kind_of(ticker: str) -> str:
    return "index" if ticker in INDEX_SYMBOLS else "listing"


def _resolve_listing(ticker: str, stored: Optional[store.SymbolRow], now: datetime) -> Optional[Resolved]:
    """Derived afresh each run without asking Google, so a listing that changes exchange follows; a ticker with no known exchange yet keeps what is stored."""
    if ticker.startswith("^") or "=" in ticker:
        return None
    before = Resolved(stored.google_symbol, stored.google_exchange) if stored and stored.last_probe_status in MAPPED else None
    yahoo_exchange = store.yahoo_exchange(ticker)
    if yahoo_exchange is None:
        return before
    listing = derived_listing(ticker, yahoo_exchange)
    status = "derived" if listing else "skipped"
    if stored is None or stored.last_probe_status != status or before != listing:
        store.save_symbol(ticker, listing and listing.symbol, listing and listing.exchange, kind_of(ticker), now, None, status)
    return listing


def resolve(ticker: str, client: GoogleClient, now: datetime, force: bool = False, skipped: Optional[list] = None) -> Optional[Resolved]:
    """The Google listing for `ticker`: a found mapping as stored, a listing derived from its Yahoo exchange, or an index code once its quote page exists. `force` (the Settings probe) checks an index page even for a found mapping and skips the week a not-found or redirected index is otherwise left alone; an index left alone for a redirect is appended to `skipped`; a redirected quote page never replaces a found mapping."""
    stored = store.get_symbol(ticker)
    found = stored is not None and stored.last_probe_status == "found"
    if found and not (force and ticker in INDEX_SYMBOLS):
        return Resolved(stored.google_symbol, stored.google_exchange)
    if ticker not in INDEX_SYMBOLS:
        return _resolve_listing(ticker, stored, now)
    if not force and stored and stored.last_probe_status == "not_found" and stored.verified_at and now - stored.verified_at < NOT_FOUND_RETRY:
        return None
    if not force and stored and stored.last_probe_status == "redirected" and stored.verified_at and now - stored.verified_at < REDIRECT_RETRY:
        if skipped is not None:
            skipped.append(ticker)
        return None
    symbol, exchange = INDEX_SYMBOLS[ticker]
    html = client.get_quote_page(ticker, symbol, exchange)
    if html is None:
        if client.redirected and not found:
            store.save_symbol(ticker, None, None, kind_of(ticker), now, None, "redirected")
        return None
    page = parse_quote_page(html)
    if page.found:
        store.save_symbol(ticker, symbol, exchange, kind_of(ticker), now, page.title, "found")
        return Resolved(symbol, exchange)
    store.save_symbol(ticker, None, None, kind_of(ticker), now, None, "not_found")
    return None
