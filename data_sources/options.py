"""Options chains, Yahoo first, then finviz for US listings (registry.OPTIONS_ORDER); finviz is also the only source of Greeks."""
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import pandas as pd

from constants import DATA_SOURCE_OPTIONS_TTL_SECONDS
from data_sources import finviz, provenance, registry
from data_sources.yahoo_engine import yahoo_engine
from db.data_sources import get_symbol
from helpers.cache_refresh_helpers import request_cache_refresh
from utils import is_excluded_from_yahoo_fetch

READY, LOADING, UNAVAILABLE = "ready", "loading", "unavailable"

_lock = threading.Lock()
_pages: dict[tuple[str, Optional[str]], finviz.OptionsPage] = {}


@dataclass(frozen=True)
class OptionsChain:
    expiry: str
    calls: pd.DataFrame
    puts: pd.DataFrame
    source: str


def _cached_page(ticker: str, expiry: Optional[str]) -> Optional[finviz.OptionsPage]:
    oldest = time.time() - DATA_SOURCE_OPTIONS_TTL_SECONDS
    with _lock:
        for key in [k for k, page in _pages.items() if page.fetched_at < oldest]:
            del _pages[key]
        return _pages.get((ticker, expiry))


def _fetch_page(ticker: str, expiry: Optional[str]) -> Optional[finviz.OptionsPage]:
    cached = _cached_page(ticker, expiry)
    if cached is not None:
        return cached
    page = finviz.options_page(ticker, expiry)
    if page is not None:
        with _lock:
            _pages[(ticker, expiry)] = page
            if page.expiry:
                _pages[(ticker, page.expiry)] = page
    return page


def _symbol_status(ticker: str) -> Optional[str]:
    row = get_symbol(ticker, finviz.SOURCE)
    return row["status"] if row else None


def _finviz_serves(ticker: str) -> bool:
    return (not is_excluded_from_yahoo_fetch(ticker) and finviz.SOURCE in registry.OPTIONS_ORDER[registry.market_of(ticker)]
            and finviz.ADAPTER.serves(ticker) and finviz.ADAPTER.unavailable() is None)


def _yahoo_chain(ticker: str, expiry: str) -> Optional[OptionsChain]:
    chain = yahoo_engine.get_options_chain(ticker, expiry)
    if chain is None or chain[0].empty or chain[1].empty:
        return None
    return OptionsChain(expiry, chain[0], chain[1], provenance.YAHOO)


def _first_expiry(expirations: list, on_or_after: Optional[str]) -> Optional[str]:
    return next((e for e in expirations if on_or_after is None or e >= on_or_after), None)


def _finviz_chain(ticker: str, expiry: Optional[str], on_or_after: Optional[str]) -> Optional[OptionsChain]:
    """A stored result needs a symbol the Data Source Collector verified: an unchecked one could be another company's."""
    if not _finviz_serves(ticker) or _symbol_status(ticker) != "verified":
        return None
    page = _fetch_page(ticker, expiry)
    if page is not None and expiry is None:
        expiry = _first_expiry(page.expirations, on_or_after)
        if expiry is not None and expiry != page.expiry:
            page = _fetch_page(ticker, expiry)
    if page is None or expiry is None or page.expiry != expiry or page.calls.empty or page.puts.empty:
        return None
    return OptionsChain(expiry, page.calls, page.puts, finviz.SOURCE)


def job_chain(ticker: str, on_or_after: Optional[str] = None, complete: Optional[Callable] = None) -> Optional[OptionsChain]:
    """The nearest expiry (on or after an ISO date) for a stored figure. finviz is asked when Yahoo has no chain, or one that `complete(calls, puts)` rejects; Yahoo's incomplete chain is returned when finviz has nothing better. Job threads only: a finviz request waits for its 4 s slot."""
    expirations = yahoo_engine.get_options_expirations(ticker)
    expiry = _first_expiry(expirations, on_or_after) if expirations else None
    if expirations and expiry is None:
        return None
    yahoo = _yahoo_chain(ticker, expiry) if expiry else None
    if yahoo is not None and (complete is None or complete(yahoo.calls, yahoo.puts)):
        return yahoo
    fallback = _finviz_chain(ticker, expiry, on_or_after)
    if fallback is not None and (yahoo is None or complete(fallback.calls, fallback.puts)):
        return fallback
    return yahoo


def display_page(ticker: str, expiry: Optional[str] = None) -> tuple[str, Optional[finviz.OptionsPage]]:
    """(READY, page), or LOADING while a background worker fetches it, or UNAVAILABLE. Never waits for finviz, so a page polls it. A ticker whose finviz symbol failed verification is refused; one never checked is shown, as nothing stores it."""
    if not _finviz_serves(ticker):
        return UNAVAILABLE, None
    page = _cached_page(ticker, expiry)
    if page is not None:
        return (READY, page) if expiry in (None, page.expiry) else (UNAVAILABLE, None)
    if _symbol_status(ticker) not in (None, "verified", "unchecked"):
        return UNAVAILABLE, None
    queued = request_cache_refresh(f"options:{ticker}:{expiry or 'nearest'}", lambda: _fetch_page(ticker, expiry))
    return (LOADING if queued is not None else UNAVAILABLE), None
