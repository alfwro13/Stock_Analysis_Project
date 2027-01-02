import logging
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from typing import Optional

from accounts.accounts_engine import current_prices_with_epochs, quote_epochs, tickers_needing_refresh
from helpers.cache_refresh_helpers import submit_cache_refresh
from config import load_config
from constants import MCP_HELD_QUOTE_FLOOR_SECONDS, MCP_QUOTE_REFRESH_WAIT_SECONDS
from db.helpers import get_mutual_fund_tickers
from markets.live_price_stream import STREAM
from markets.market_pulse import QuoteSessionJudge, get_all_cached_pulse, is_price_fresh
from markets.market_pulse_write import fetch_and_save_pulse
from helpers.price_history_helpers import last_session_change
from utils import is_excluded_from_yahoo_fetch, is_synthetic_ticker

from .envelope import PERCENT_PLACES, PRICE_PLACES, iso_utc, rounded

logger = logging.getLogger(__name__)


def extended_part(session: str, price: float, change: Optional[float], change_pct: Optional[float], epoch: Optional[float]) -> dict:
    return {
        "session": session, "price": rounded(price, PRICE_PLACES), "change": rounded(change, PRICE_PLACES),
        "change_pct": rounded(change_pct, PERCENT_PLACES),
        "as_of": None if epoch is None else iso_utc(epoch),
    }


def _pulse_extended(row: dict) -> Optional[dict]:
    if row["extended_price"] is None:
        return None
    return extended_part(
        row["extended_session"], row["extended_price"], row["extended_change_pts"], row["extended_change_pct"],
        row["extended_quote_time"],
    )


def shown_times(*parts: Optional[dict]) -> list:
    """Epochs of the as_of shown by these price parts, for an answer's own as_of; its freshness is judged on the fetch time instead."""
    return [datetime.strptime(part["as_of"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() for part in parts if part and part["as_of"]]


def cached_price(ticker: str, currency: Optional[str], now: Optional[float] = None) -> Optional[tuple]:
    """cached_prices() of one ticker."""
    return cached_prices([ticker], {ticker: currency}, get_all_cached_pulse(now), now)[ticker]


def cached_prices(tickers: list, currencies: dict, pulse: dict, now: Optional[float] = None) -> dict:
    """ticker -> (price part, extended-hours part, epoch the quote was fetched) from the shared caches, or None when neither holds a price. pulse is a get_all_cached_pulse() result; now is the moment staleness is judged at."""
    nightly = [ticker for ticker in tickers if not pulse.get(ticker, {}).get("price")]
    prices, judge = (current_prices_with_epochs(nightly), QuoteSessionJudge(nightly)) if nightly else ({}, None)
    return {
        ticker: _nightly_part(ticker, currencies[ticker], prices.get(ticker), judge, now) if ticker in nightly else _pulse_part(ticker, currencies[ticker], pulse[ticker])
        for ticker in tickers
    }


def _pulse_part(ticker: str, currency: Optional[str], cached: dict) -> tuple:
    epoch = cached["price_as_of"]
    made = cached["quote_time"] or epoch
    day_change, day_change_pct = cached["change_pts"], cached["change_pct"]
    if cached["used_fallback"]:
        day_change, day_change_pct = last_session_change(ticker, cached["price"]) or (None, None)
    return {
        "value": rounded(cached["price"], PRICE_PLACES), "currency": currency, "source": "nightly_price" if cached["used_fallback"] else cached["quote_source"] or "shared_cache",
        "as_of": None if made is None else iso_utc(made), "stale": cached["is_stale"],
        "day_change": rounded(day_change, PRICE_PLACES), "day_change_pct": rounded(day_change_pct, PERCENT_PLACES),
    }, _pulse_extended(cached), epoch


def _nightly_part(ticker: str, currency: Optional[str], priced: Optional[tuple], judge: QuoteSessionJudge, now: Optional[float]) -> Optional[tuple]:
    if not priced or not priced[0]:
        return None
    price, price_currency, epoch = priced[0], priced[1] or currency, priced[2]
    refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    market_open, floor = judge.session(ticker, price_currency)
    day_change, day_change_pct = last_session_change(ticker, price) or (None, None)
    return {
        "value": rounded(price, PRICE_PLACES), "currency": price_currency, "source": "nightly_price",
        "as_of": None if epoch is None else iso_utc(epoch),
        "stale": epoch is not None and not is_price_fresh(epoch, price, refresh_rate, market_open, floor, now=now),
        "day_change": rounded(day_change, PRICE_PLACES), "day_change_pct": rounded(day_change_pct, PERCENT_PLACES),
    }, None, epoch


def stale_holding_tickers(rows: list, now: Optional[float] = None) -> list:
    """Sorted tickers of priced held rows whose quote is stale on the ticker's own exchange session (same judge as cached_price); mutual funds (one NAV a day) and synthetic Treasury Bill / Pension tickers are never judged. now is the moment the age is judged at."""
    market = sorted({r["ticker"] for r in rows if r["market_price"] and not r["priced_at_cost"] and not is_synthetic_ticker(r["ticker"])})
    funds = get_mutual_fund_tickers(market)
    market = [t for t in market if t not in funds]
    if not market:
        return []
    currencies = {r["ticker"]: r["market_price_currency"] for r in rows}
    prices = {r["ticker"]: r["market_price"] for r in rows if r["market_price"]}
    epochs = quote_epochs(market)
    refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    judge = QuoteSessionJudge(market)
    stale = []
    for ticker in market:
        market_open, floor = judge.session(ticker, currencies[ticker])
        if ticker in epochs and not is_price_fresh(epochs[ticker], prices[ticker], refresh_rate, market_open, floor, MCP_HELD_QUOTE_FLOOR_SECONDS, now=now):
            stale.append(ticker)
    return stale


def _fetch_quotes(tickers: list, wait_seconds: int) -> bool:
    return fetch_and_save_pulse(tickers, wait_seconds=wait_seconds)


def use_live_prices() -> None:
    """Called before a tool reads prices: on demand, it opens the Live Price Stream and waits a few seconds for its first prices."""
    STREAM.await_first_prices()


def refresh_behind_quotes(stale: list, purpose: str, wait_seconds: int) -> bool:
    """Fetches the given behind quotes through the refresh coordinator (saved to the shared cache, rule 15) and waits at most wait_seconds; True when the fetch finished, so the caller rebuilds its rows. A ticker inside the open-market settle window is left to the next call."""
    if not stale:
        return False
    refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    due = [t for t in tickers_needing_refresh(stale, refresh_rate) if not is_excluded_from_yahoo_fetch(t)]
    if not due:
        return False
    # Keyed per ticker set: a shared key hands a concurrent call the in-flight fetch of someone else's tickers.
    future = submit_cache_refresh(f"mcp_{purpose}_quotes:" + ",".join(sorted(due)), lambda: _fetch_quotes(due, wait_seconds))
    if future is None:
        return False
    try:
        return bool(future.result(timeout=wait_seconds))
    except FutureTimeoutError:
        logger.info("MCP %s quote refresh for %d ticker(s) still running after %ds; answering with the cached quotes", purpose, len(due), wait_seconds)
        return False


def refresh_behind_held_quotes(rows: list, now: Optional[float] = None) -> bool:
    return refresh_behind_quotes(stale_holding_tickers(rows, now), "held", MCP_QUOTE_REFRESH_WAIT_SECONDS)


def judging_time() -> float:
    """Taken once before a tool first reads the quotes and passed to each staleness check of the call: a quote just inside the limit then is not refetched, and must not turn stale while the call waits for other tickers."""
    return time.time()


def stale_quotes_reason(stale: list, cap: int = 5) -> Optional[str]:
    if not stale:
        return None
    named = ", ".join(stale[:cap]) + (f" and {len(stale) - cap} more" if len(stale) > cap else "")
    return f"{len(stale)} held ticker(s) have a quote older than {MCP_HELD_QUOTE_FLOOR_SECONDS // 60} minutes while their exchange is open, or from before its last close: {named}"
