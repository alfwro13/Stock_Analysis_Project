from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from . import store
from .client import GoogleClient
from .parse import parse_quote_page

SUFFIX_TO_EXCHANGE = {
    "L": "LON", "DE": "ETR", "PA": "EPA", "AS": "AMS", "MI": "BIT", "MC": "BME", "SW": "SWX",
    "ST": "STO", "TO": "TSE", "AX": "ASX", "HK": "HKG", "T": "TYO",
}
US_EXCHANGES = ("NASDAQ", "NYSE", "NYSEARCA", "NYSEAMERICAN", "BATS")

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
NOT_FOUND_RETRY = timedelta(days=7)
REDIRECT_RETRY = timedelta(days=7)


@dataclass
class Resolved:
    symbol: str
    exchange: str


def candidates(ticker: str) -> list[tuple[str, str]]:
    if ticker in INDEX_SYMBOLS:
        return [INDEX_SYMBOLS[ticker]]
    if ticker.startswith("^") or "=" in ticker:
        return []
    base, dot, suffix = ticker.rpartition(".")
    if dot:
        exchange = SUFFIX_TO_EXCHANGE.get(suffix.upper())
        return [(base.upper(), exchange)] if exchange and base else []
    return [(ticker.upper(), exchange) for exchange in US_EXCHANGES]


def kind_of(ticker: str) -> str:
    return "index" if ticker in INDEX_SYMBOLS else "listing"


def resolve(ticker: str, client: GoogleClient, now: datetime, force: bool = False, skipped: Optional[list] = None) -> Optional[Resolved]:
    """The Google listing for `ticker`: a found mapping as stored, else the first candidate whose quote page exists; None when Google has no page for it; `force` (the Settings probe) checks the page even for a found mapping and skips the week a not-found or redirected ticker is otherwise left alone, a ticker left alone for a redirect is appended to `skipped`; a redirected quote page never replaces a found mapping."""
    stored = store.get_symbol(ticker)
    if not force and stored and stored.last_probe_status == "found" and stored.google_symbol and stored.google_exchange:
        return Resolved(stored.google_symbol, stored.google_exchange)
    if not force and stored and stored.last_probe_status == "not_found" and stored.verified_at and now - stored.verified_at < NOT_FOUND_RETRY:
        return None
    if not force and stored and stored.last_probe_status == "redirected" and stored.verified_at and now - stored.verified_at < REDIRECT_RETRY:
        if skipped is not None:
            skipped.append(ticker)
        return None
    tried = []
    if stored and stored.google_symbol and stored.google_exchange:
        tried.append((stored.google_symbol, stored.google_exchange))
    tried += [c for c in candidates(ticker) if c not in tried]
    if not tried:
        return None
    for symbol, exchange in tried:
        html = client.get_quote_page(ticker, symbol, exchange)
        if html is None:
            if client.redirected and not (stored and stored.last_probe_status == "found"):
                store.save_symbol(ticker, None, None, kind_of(ticker), now, None, "redirected")
            return None
        page = parse_quote_page(html)
        if page.found:
            store.save_symbol(ticker, symbol, exchange, kind_of(ticker), now, page.title, "found")
            return Resolved(symbol, exchange)
    store.save_symbol(ticker, None, None, kind_of(ticker), now, None, "not_found")
    return None
