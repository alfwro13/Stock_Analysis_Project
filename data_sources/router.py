from typing import Optional

from data_sources import registry
from data_sources.types import Dataset, Fetched, Market
from utils import is_excluded_from_yahoo_fetch, ignored_tickers_set

PURPOSES = frozenset({"store", "display", "check"})


def _check_purpose(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ValueError(f"purpose must be one of {sorted(PURPOSES)}, got {purpose!r}")


def _usable_sources(dataset: Dataset, market: Market, only: Optional[str] = None) -> list:
    sources = []
    for name in ((only,) if only else registry.chain(dataset, market)):
        adapter = registry.ADAPTERS[name]
        if market in adapter.capabilities.get(dataset, ()) and not adapter.unavailable():
            sources.append(adapter)
    return sources


def _walk(sources: list, dataset: Dataset, ticker: str, params: dict) -> Optional[Fetched]:
    for adapter in sources:
        fetched = adapter.fetch(dataset, ticker, **params)
        if fetched is not None:
            return fetched
    return None


def get(dataset: Dataset, ticker: str, *, purpose: str, only: Optional[str] = None, **params) -> Optional[Fetched]:
    """First source in the chain that answers (an empty value is an answer, None means failed); `only` asks one source outside the routes, so a Data Source Check can compare a source no feature reads yet (its capabilities still apply)."""
    _check_purpose(purpose)
    if only is not None and purpose != "check":
        raise ValueError("only= is for purpose='check'; stored and displayed values follow the routes")
    if is_excluded_from_yahoo_fetch(ticker):
        return None
    market = registry.market_of(ticker)
    return _walk(_usable_sources(dataset, market, only), dataset, ticker, params)


def get_many(dataset: Dataset, tickers: list[str], *, purpose: str, **params) -> dict[str, Fetched]:
    """Bulk datasets: each chain's first usable source gets its tickers in one fetch_many call, then misses go one by one down the rest of the chain."""
    _check_purpose(purpose)
    ignored = ignored_tickers_set()
    by_market: dict[Market, list[str]] = {}
    for ticker in dict.fromkeys(tickers):
        if not is_excluded_from_yahoo_fetch(ticker, ignored):
            by_market.setdefault(registry.market_of(ticker), []).append(ticker)
    found: dict[str, Fetched] = {}
    for market, group in by_market.items():
        sources = _usable_sources(dataset, market)
        if not sources:
            continue
        rest = sources
        if hasattr(sources[0], "fetch_many"):
            found.update(sources[0].fetch_many(dataset, group, **params))
            group = [t for t in group if t not in found]
            rest = sources[1:]
        for ticker in group:
            fetched = _walk(rest, dataset, ticker, params)
            if fetched is not None:
                found[ticker] = fetched
    return found
