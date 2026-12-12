from typing import Optional

from data_sources import registry
from data_sources.types import Dataset, Fetched, Market
from utils import is_excluded_from_yahoo_fetch, ignored_tickers_set

PURPOSES = frozenset({"store", "display", "check"})


def _check_purpose(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ValueError(f"purpose must be one of {sorted(PURPOSES)}, got {purpose!r}")


def _usable(names: tuple, dataset: Dataset, market: Market) -> list:
    sources = []
    for name in names:
        adapter = registry.ADAPTERS[name]
        if market in adapter.capabilities.get(dataset, ()) and not adapter.unavailable():
            sources.append(adapter)
    return sources


def _usable_sources(dataset: Dataset, market: Market, only: Optional[str] = None) -> list:
    return _usable((only,) if only else registry.chain(dataset, market), dataset, market)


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


def _serves(adapter, ticker: str) -> bool:
    """An adapter that covers only part of a market (finviz: a few futures and currency pairs of OTHER) says so in `serves`."""
    serves = getattr(adapter, "serves", None)
    return serves is None or serves(ticker)


def background_tickers(dataset: Dataset, tickers: list[str]) -> list[str]:
    """The tickers a background fallback source could answer now (switched on and not cooling down)."""
    ignored = ignored_tickers_set()
    usable: dict[Market, list] = {}
    found = []
    for ticker in dict.fromkeys(tickers):
        if is_excluded_from_yahoo_fetch(ticker, ignored):
            continue
        market = registry.market_of(ticker)
        if market not in usable:
            usable[market] = _usable(registry.BACKGROUND_FALLBACKS.get((dataset, market), ()), dataset, market)
        if any(_serves(adapter, ticker) for adapter in usable[market]):
            found.append(ticker)
    return found


def get_background(dataset: Dataset, tickers: list[str]) -> dict[str, Fetched]:
    """Bulk answers from the background fallback sources. Background workers only: their pacing does not fit a web request."""
    by_market: dict[Market, list[str]] = {}
    for ticker in background_tickers(dataset, tickers):
        by_market.setdefault(registry.market_of(ticker), []).append(ticker)
    found: dict[str, Fetched] = {}
    for market, group in by_market.items():
        for source in _usable(registry.BACKGROUND_FALLBACKS[(dataset, market)], dataset, market):
            missing = [t for t in group if t not in found]
            if missing:
                found.update(source.fetch_many(dataset, missing))
    return found
