import contextlib
import time
import html
import logging
import re
import threading
import warnings
import math
import xml.etree.ElementTree as ET
from collections import namedtuple
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import quote

import yfinance as yf
from yfinance import cache as yf_cache
from yfinance.data import YfData
from yfinance.scrapers.history import PriceHistory
from curl_cffi import requests as cffi_requests
import numpy as np
import pandas as pd

from data_sources import dividend_repair, yahoo_account
from data_sources.types import Dataset
from data_sources.yahoo_transport import (
    _RateLimitedError, last_call_failed, last_call_interrupted, note_answer, suppress_yf_delisted_noise, suppress_yf_no_fundamentals_noise, wait_for_yahoo_rate_limit_reset, yahoo_connection_boundary,
    yahoo_rate_limit_trips, yahoo_rate_limit_trips_since_ok, yahoo_rate_limited, yfinance_state,
)
from tools.network_engine import TRANSIENT_MAX_RETRIES, _TransientHTTPError, _TransientNetworkError, transient_backoff_seconds
from notifications.notification_engine import notify
from utils import measure_request_stage, publisher_from_url, repair_feed_summary

logger = logging.getLogger(__name__)

# yfinance's unit-switch repair emits this on every repaired download; the result is correct until Python 3.16. Set after the import above: yfinance puts its own "default" DeprecationWarning filter in front when it is imported.
warnings.filterwarnings("ignore", message=r"Bitwise inversion '~' on bool is deprecated", category=DeprecationWarning, module=r"yfinance\.")


class _InMemoryTzCache:
    """Replaces yfinance's peewee tz cache, which keeps 2 fds per thread that ever touched it and exhausts the process fd limit."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def lookup(self, tkr):
        return self._data.get(tkr)

    def store(self, tkr, tz):
        if tz is None:
            self._data.pop(tkr, None)
        else:
            self._data[tkr] = tz

    @property
    def tz_db(self):
        return None


yf_cache._TzCacheManager._tz_cache = _InMemoryTzCache()

_yf_fix_zeroes = PriceHistory._fix_zeroes


def _fix_zeroes_marking_new_closes(self, df, interval, tz_exchange, prepost):
    """yfinance marks a daily bar repaired even when it only widens High or Low to a Close outside them, frequent on LSE lines; a bar that keeps Yahoo's Close keeps the mark it came with."""
    close = df["Close"].copy()
    marked = df["Repaired?"].copy() if "Repaired?" in df.columns else pd.Series(False, index=df.index)
    result = _yf_fix_zeroes(self, df, interval, tz_exchange, prepost)
    if interval == "1d" and "Repaired?" in result.columns:
        own = np.isclose(result["Close"], close.reindex(result.index), rtol=1e-6, atol=0)
        result["Repaired?"] = np.where(own, marked.reindex(result.index, fill_value=False), result["Repaired?"]).astype(bool)
    return result


PriceHistory._fix_zeroes = _fix_zeroes_marking_new_closes

_yf_standardise_currency = PriceHistory._standardise_currency
_yf_fix_unit_switch = PriceHistory._fix_unit_switch


def _standardise_currency_noting_the_conversion(self, df, currency):
    self._yahoo_dividends = df["Dividends"].copy() if "Dividends" in df.columns else None
    close = df["Close"].copy()
    df, currency, self._prices_converted = _yf_standardise_currency(self, df, currency)
    converted = (df["Close"] / close).dropna()
    self._price_unit = float(converted.iloc[0]) if self._prices_converted and not converted.empty else 1.0
    return df, currency, self._prices_converted


PriceHistory._standardise_currency = _standardise_currency_noting_the_conversion


# The two sides of a corrected switch must meet this closely; a stray day in another currency leaves a step of 1.5 to 2.
_UNIT_SEAM_MAX_RATIO = 1.25


def _level_moves(close: pd.Series) -> float:
    """Sum of the log moves between days; the 3-day median hides a stray day between good ones, so only a level that lasts counts."""
    return float(np.abs(np.diff(np.log(close.rolling(3, center=True, min_periods=1).median().to_numpy(float)))).sum())


def _unit_switch_is_plausible(before: pd.DataFrame, after: pd.DataFrame, market: Optional[float]) -> bool:
    """Whether yfinance's rescaling joined two units: prices meet at every edge of the rescaled days, a lasting jump is gone, and the newest traded price is untouched or has moved to the scale of the market price."""
    frame = pd.DataFrame({"old": before["Close"], "new": after["Close"].reindex(before.index), "volume": before["Volume"]})
    frame = frame[(frame["old"] > 0) & (frame["new"] > 0)]
    rescaled = ~np.isclose(frame["new"], frame["old"], rtol=1e-6, atol=0)
    if not rescaled.any():
        return True
    steps = np.abs(np.diff(np.log(frame["new"].to_numpy(float))))
    if (steps[rescaled[1:] != rescaled[:-1]] > math.log(_UNIT_SEAM_MAX_RATIO)).any():
        return False
    if _level_moves(frame["new"]) >= _level_moves(frame["old"]) - math.log(10):
        return False
    traded = np.flatnonzero(frame["volume"].to_numpy(float) > 0)
    newest = traded[-1] if len(traded) else len(frame) - 1
    if not rescaled[newest]:
        return True
    return bool(market) and market > 0 and abs(math.log(frame["new"].iloc[newest] / market)) < math.log(10)


def _fix_unit_switch_removing_a_jump(self, df, interval, tz_exchange):
    """yfinance rescales every price by 100 on one side of a stray day it takes for a switch between pence and pounds, which moves a good history to another scale. Its result counts only when it is a plausible switch; otherwise Yahoo's own prices stay, and the history writer cleans them."""
    before = df.copy()
    currency = self._history_metadata["currency"]
    result = _yf_fix_unit_switch(self, df, interval, tz_exchange)
    market = self._history_metadata.get("regularMarketPrice")
    if market and getattr(self, "_prices_converted", False):
        market *= 0.01  # yfinance converted the prices from pence, cents or agorot, but not the market price
    if _unit_switch_is_plausible(before, result, market):
        return result
    logger.info("Kept Yahoo's own prices of %s: the unit repair of its daily bars did not join two price units.", self.ticker)
    self._history_metadata["currency"] = currency
    if "Repaired?" not in before.columns:
        before["Repaired?"] = False
    return before


PriceHistory._fix_unit_switch = _fix_unit_switch_removing_a_jump

_yf_fix_unexplained_level_shifts = PriceHistory._fix_unexplained_level_shifts


def _fix_unexplained_level_shifts_keeping_the_notes(self, df, interval, tz_exchange):
    """yfinance loads hourly bars through this same object here, and their conversion would replace what was noted about the daily ones."""
    noted = getattr(self, "_yahoo_dividends", None), getattr(self, "_price_unit", 1.0), getattr(self, "_prices_converted", False)
    result = _yf_fix_unexplained_level_shifts(self, df, interval, tz_exchange)
    self._yahoo_dividends, self._price_unit, self._prices_converted = noted
    return result


PriceHistory._fix_unexplained_level_shifts = _fix_unexplained_level_shifts_keeping_the_notes

_yf_fix_bad_div_adjust = PriceHistory._fix_bad_div_adjust


def _fix_bad_div_adjust_keeping_yahoos_amounts(self, df, interval, prepost, currency):
    """yfinance judges a dividend's unit by the price move of its ex-date, so an ordinary move makes it divide or multiply a right amount by 100, and the unit conversion before it leaves low-yield amounts in pence."""
    dividends, unit = getattr(self, "_yahoo_dividends", None), getattr(self, "_price_unit", 1.0)
    checked = interval == "1d" and dividends is not None and df is not None and "Close" in df.columns
    # The closes as they reach the repair, so a level shift yfinance removed before it does not skew the share.
    closes = df["Close"].copy() if checked else None
    result = _yf_fix_bad_div_adjust(self, df, interval, prepost, currency)
    if not checked or result is None or "Dividends" not in result.columns:
        return result
    try:
        yahoo = pd.DataFrame({"Close": closes / unit, "Dividends": dividends.reindex(closes.index)})
        fixed, corrections = dividend_repair.keep_plausible_dividends(yahoo, result, unit)
    except Exception:
        logger.exception("The dividends of %s could not be checked; yfinance's repair is kept.", self.ticker)
        return result
    dividend_repair.note(self.ticker, corrections)
    return fixed


PriceHistory._fix_bad_div_adjust = _fix_bad_div_adjust_keeping_yahoos_amounts


class _RateLimitAwareLock:
    # Waits on the global 429 circuit-breaker event *before* acquiring the real lock.
    # Without this, a thread sleeping inside the lock on 429 backoff starves all other
    # Yahoo callers (background jobs and web-request threads alike) until the sleep ends.
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self):
        with measure_request_stage("yahoo_lock_wait"):
            wait_for_yahoo_rate_limit_reset()
            return self._lock.__enter__()

    def __exit__(self, *args):
        return self._lock.__exit__(*args)


# Prevents concurrent writes to the yfinance process-global YfData singleton; without this,
# parallel callers corrupt the session/crumb and trigger an infinite 401 re-fetch loop. Held for
# the full session-negotiate-plus-fetch call (data_sources.yahoo_transport.yahoo_connection_boundary
# reuses one curl_cffi Session per interface rather than building a fresh one per call, to keep
# this held for less time on average). A retryable network error never sleeps under it: _yahoo_call
# releases it, backs off and reruns the call.
_yf_singleton_lock = _RateLimitAwareLock()

# The limit usually outlasts one cooldown and has passed after the second.
RATE_LIMIT_RETRIES = 2


def _has_content(answer) -> bool:
    if answer is None:
        return False
    if isinstance(answer, tuple):
        return any(_has_content(part) for part in answer)
    if isinstance(answer, (pd.DataFrame, pd.Series)):
        return not answer.empty
    return bool(answer) if isinstance(answer, (dict, list, set)) else True


def _brought_data(answer) -> bool:
    """_has_content() for the call accounting: yfinance answers an unknown or refused symbol with a dict of None values, and asks another Yahoo address for the one trailingPegRatio."""
    if isinstance(answer, dict):
        return any(value is not None for name, value in answer.items() if name != "trailingPegRatio")
    return _has_content(answer)


def _noting(fetch, brought_data=_brought_data):
    """fetch() that also tells the running call whether data came, which only the caller of yfinance can judge."""
    def fetch_and_note(session):
        answer = fetch(session)
        note_answer(brought_data(answer))
        return answer
    return fetch_and_note


def _chart_metadata(ticker: str):
    """fetch() for the chart metadata as a plain dict of what Yahoo sent: yfinance's own lazy mapping holds a repair flag also after a refused request, and reading its tradingPeriods asks Yahoo again."""
    def fetch(session):
        meta = yf.Ticker(ticker, session=session).get_history_metadata() or {}
        return {name: meta[name] for name in meta if name not in ("tradingPeriods", "YF repair?")}
    return fetch


def _bars_are_full(ticker: str, df: Optional[pd.DataFrame]) -> bool:
    """False for no bars, and for a future whose newest bar has a close alone (0 for the rest, or the close after yfinance's repair), which is what Yahoo gives a signed-out visitor."""
    if df is None or df.empty or "Close" not in df.columns:
        return False
    bars = df.dropna(subset=["Close"])
    if bars.empty or yahoo_account.ticker_class(ticker) != yahoo_account.FUTURES or "High" not in bars.columns:
        return not bars.empty
    return bool(bars["High"].iloc[-1] > bars["Low"].iloc[-1])


def _quote_is_current(ticker: str, info: Optional[dict]) -> bool:
    """Yahoo gives a signed-out visitor one price of a future about every hour."""
    if not info or info.get("regularMarketPrice") is None:
        return False
    traded_at = _epoch_or_none(info.get("regularMarketTime"))
    if traded_at is None or yahoo_account.ticker_class(ticker) != yahoo_account.FUTURES:
        return True
    from markets.market_session_helpers import quote_session_floor
    session_open, last_close = quote_session_floor(ticker)
    return time.time() - traded_at <= _FUTURE_QUOTE_MAX_AGE_SECONDS if session_open else traded_at >= last_close - _FUTURE_QUOTE_MAX_AGE_SECONDS


def _yahoo_call(action_context: str, fetch, *, locked: bool = True, dataset: Optional[str] = None, retry_rate_limit: bool = False,
                ticker: Optional[str] = None, complete=_has_content):
    """Runs _yahoo_call_signed_out(). With `ticker` an answer that is not `complete` is asked for again with the user's Yahoo sign-in, and a kind of data only the sign-in answers is asked there first (data_sources/yahoo_account.py)."""
    fetch = _noting(fetch)
    signed_out = lambda: _yahoo_call_signed_out(action_context, fetch, locked=locked, dataset=dataset, retry_rate_limit=retry_rate_limit)
    if ticker is None or dataset is None:
        return signed_out()
    if yahoo_account.goes_first(dataset, [ticker]):
        answer = yahoo_account.ask(action_context, fetch, dataset)
        if answer is yahoo_account.FAILED:
            return signed_out()
        done = complete(answer)
        yahoo_account.learn(dataset, {ticker: done})
        return answer if done else signed_out()
    failure = None
    try:
        answer = signed_out()
    except _RateLimitedError:
        raise
    except Exception as e:
        answer, failure = None, e
    if not last_call_interrupted() and yahoo_account.worth_asking(dataset, {ticker: complete(answer)}):
        better = yahoo_account.ask(action_context, fetch, dataset)
        if better is not yahoo_account.FAILED:
            done = complete(better)
            yahoo_account.learn(dataset, {ticker: done})
            if done:
                return better
    if failure is not None:
        raise failure
    return answer


def _yahoo_bulk_call(action_context: str, fetch, tickers: list[str], complete, *, dataset: str) -> None:
    """The bulk form of _yahoo_call(): fetch(session, tickers) keeps its answers itself, never replacing one with nothing, and complete(ticker) judges what it kept."""
    def fetch_only(asked: list[str]):
        return _noting(lambda session: fetch(session, asked), lambda _: any(complete(t) for t in asked))

    first = yahoo_account.goes_first(dataset, tickers)
    signed_out = [t for t in tickers if t not in first]
    wanted = list(first)
    if signed_out:
        _yahoo_call_signed_out(action_context, fetch_only(signed_out), dataset=dataset)
        if not last_call_interrupted():
            wanted += yahoo_account.worth_asking(dataset, {t: complete(t) for t in signed_out})
    if not wanted:
        return
    if yahoo_account.ask(action_context, fetch_only(wanted), dataset) is not yahoo_account.FAILED:
        yahoo_account.learn(dataset, {t: complete(t) for t in wanted})
    left = [t for t in first if not complete(t)]
    if left:
        _yahoo_call_signed_out(action_context, fetch_only(left), dataset=dataset)


def _yahoo_call_signed_out(action_context: str, fetch, *, locked: bool = True, dataset: Optional[str] = None, retry_rate_limit: bool = False):
    """Runs _yahoo_attempts(). With retry_rate_limit a call that raises _RateLimitedError waits out the cooldown and runs again, up to RATE_LIMIT_RETRIES times and only until that many cooldowns in a row have brought no successful call: for slow background loops only, never a web request, an alert scan or a job that counts trips itself."""
    for _ in range(RATE_LIMIT_RETRIES if retry_rate_limit else 0):
        try:
            return _yahoo_attempts(action_context, fetch, locked=locked, dataset=dataset)
        except _RateLimitedError:
            if yahoo_rate_limit_trips_since_ok() > RATE_LIMIT_RETRIES:
                raise
            logger.info("'%s' was rate-limited; trying again after the cooldown.", action_context)
            wait_for_yahoo_rate_limit_reset()
    return _yahoo_attempts(action_context, fetch, locked=locked, dataset=dataset)


def _yahoo_attempts(action_context: str, fetch, *, locked: bool, dataset: Optional[str]):
    """Runs fetch(session) under the singleton lock; a retryable network error backs off with the lock released and reruns the whole call, and the last attempt returns whatever yfinance produced."""
    for attempt in range(TRANSIENT_MAX_RETRIES + 1):
        last = attempt == TRANSIENT_MAX_RETRIES
        try:
            with _yf_singleton_lock if locked else contextlib.nullcontext():
                with yahoo_connection_boundary(action_context, raise_on_transient=not last, dataset=dataset) as session:
                    return fetch(session)
        except _TransientNetworkError as e:
            sleep_time = transient_backoff_seconds(attempt)
            logger.warning(
                "Transient network error during '%s': %s. Retrying in %.2fs (Attempt %d/%d).",
                action_context, e, sleep_time, attempt + 1, TRANSIENT_MAX_RETRIES,
            )
            time.sleep(sleep_time)


_CacheEntry = namedtuple("_CacheEntry", ["data", "expires_at"])

_TTLS: dict[str, int] = {
    "history":               14400,  # 4 h — daily bars, any period
    "intraday_1m":              60,
    "intraday_2m":             120,
    "intraday_5m":             300,
    "intraday_15m":            300,
    "intraday_30m":            600,
    "intraday":                300,  # fallback for unlisted intervals
    "info":                  21600,  # 6 h
    "options_chain":           900,  # 15 min
    "options_expirations":     900,
    "news":                  14400,  # 4 h
    "insider_transactions":  43200,  # 12 h — a 24 h entry would still answer the next day's alert job with the day before's trades
    "upgrades_downgrades":   43200,  # 12 h — same, for the analyst alert job
    "analyst_estimates":       600,  # 10 min — analyst_ratings and eps_quarters are the lasting cache
    "earnings_dates":        86400,
    "fund_holdings":         86400,
    "ticker_actions":        86400,
    "unadjusted_history":    86400,
    "annual_financials":     86400,  # 24 h — annual statements change quarterly
    "isin_search":           86400,  # 24 h — ISIN→ticker mapping is stable
    "ticker_search":          3600,  # 1 h — company-name/ticker autocomplete
    "quote_snapshot":          300,  # 5 min — needs to reflect the live open/closed transition
    "session_shape":         86400,  # 24 h — an instrument's timezone and regular window rarely change
}


REPAIRED_DAYS_ATTR = "repaired_days"  # frame.attrs key: the YYYY-MM-DD days yfinance's repair marked (see _fix_zeroes_marking_new_closes()), only on repair=True frames
_INTRADAY_GAP_ALERT_MINUTES = 30  # how long a ticker must be empty before it's "persistent", not a blip
_FUTURE_QUOTE_MAX_AGE_SECONDS = 1800  # a signed-in future quote is 10 minutes old, a signed-out one up to about an hour
_HISTORY_GAP_ALERT_MINUTES = 1800  # 30h — daily bars only refresh ~once/night, so this is "missed a nightly run", not a blip


_NEWS_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
_NEWS_SEARCH_COUNT = 10
_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
_ESTIMATE_MODULES = ["recommendationTrend", "earningsTrend", "earningsHistory"]
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def unusable_price_rows(ticker: str, df: pd.DataFrame) -> np.ndarray:
    """True for each bar with a Close of 0 or less, or an Open, High or Low below 0 (0 there means "no trade", which prepare_daily_history() fills). Futures, ^ indices and the *_BASELINE files are never judged: oil and yields can be negative."""
    if ticker.startswith("^") or ticker.endswith(("=F", "_BASELINE")):
        return np.zeros(len(df), dtype=bool)
    bad = (df["Close"] <= 0).to_numpy(dtype=bool, na_value=False)
    for column in ("Open", "High", "Low"):
        if column in df.columns:
            bad = bad | (df[column] < 0).to_numpy(dtype=bool, na_value=False)
    return bad


def _epoch_or_none(value) -> Optional[float]:
    """A tick time as epoch seconds; yfinance turns some payload shapes into a formatted string, which is no usable time."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _news_item(uid: str, title: str, summary: str, published: datetime, publisher: str, url: str) -> dict:
    """Headline in the nested `content` shape every news consumer reads."""
    return {
        "id": uid,
        "content": {
            "title": title,
            "summary": summary,
            "pubDate": published.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "provider": {"displayName": publisher},
            "canonicalUrl": {"url": url},
        },
    }


def news_item_text(item: dict) -> tuple[str, str, str]:
    """(title, summary, publisher) of a news item in either Yahoo shape; empty strings when absent."""
    content = item.get("content") or item
    provider = content.get("provider")
    publisher = content.get("publisher") or (provider.get("displayName") if isinstance(provider, dict) else "")
    return content.get("title") or "", content.get("summary") or "", publisher or ""


def news_item_published_at(item: dict) -> float:
    """Unix seconds of a news item's publish time from either Yahoo shape; 0.0 when absent or unparseable."""
    ts = item.get("providerPublishTime") or 0
    if ts > 1_000_000_000_000:
        return ts / 1000
    if ts > 1_000_000_000:
        return float(ts)

    pub_str = (item.get("content") or {}).get("pubDate") or item.get("pubDate") or ""
    try:
        dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def _clean_feed_text(text: Optional[str]) -> str:
    return " ".join(_HTML_TAG_RE.sub(" ", html.unescape(text or "")).split())


def _parse_rss_news(xml_text: str) -> list[dict]:
    items = []
    for node in ET.fromstring(xml_text).iter("item"):
        title = _clean_feed_text(node.findtext("title"))
        link = node.findtext("link") or ""
        try:
            published = parsedate_to_datetime(node.findtext("pubDate") or "").astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if not title:
            continue
        items.append(_news_item(
            node.findtext("guid") or link or title, title,
            repair_feed_summary(_clean_feed_text(node.findtext("description"))), published, publisher_from_url(link), link,
        ))
    return items


def _search_news_items(ticker: str, raw_items: list[dict]) -> list[dict]:
    # Search is a free-text match, so only items that list the ticker as related are about it.
    items = []
    for raw in raw_items:
        title = _clean_feed_text(raw.get("title"))
        ts = raw.get("providerPublishTime")
        if not title or not ts or ticker not in (raw.get("relatedTickers") or []):
            continue
        link = raw.get("link") or ""
        items.append(_news_item(
            raw.get("uuid") or link or title, title, "",
            datetime.fromtimestamp(ts, tz=timezone.utc), raw.get("publisher") or "", link,
        ))
    return items


class YahooEngine:
    def __init__(self) -> None:
        self._cache: dict[str, _CacheEntry] = {}
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._next_cache_prune = 0.0
        # Central intraday-data-gap tracker (see _track_intraday_gap_misses/_hits): in-memory,
        # not DB-backed — resets on restart, which is fine since a persisting gap re-detects and
        # re-times itself within _INTRADAY_GAP_ALERT_MINUTES regardless.
        self._intraday_gap_since: dict[str, float] = {}
        self._intraday_gap_alerted: set[str] = set()
        self._intraday_gap_lock = threading.Lock()
        # Mirrors the intraday gap tracker above, for the daily-history endpoint — closes the gap that let
        # MSFT/META silently fall out of the nightly bulk download for weeks with no notification at all
        # (found 2026-07-16: is_daily_bar_still_forming and current_price_map guard against a still-forming
        # bar, but nothing previously detected a ticker simply missing from the bulk yf.download result).
        self._history_gap_since: dict[str, float] = {}
        self._history_gap_alerted: set[str] = set()
        self._history_gap_lock = threading.Lock()

    def _ttl(self, data_type: str, interval: str = "") -> int:
        if data_type == "intraday":
            return _TTLS.get(f"intraday_{interval}", _TTLS["intraday"])
        return _TTLS.get(data_type, 300)

    def _prune_expired_locked(self, now: float) -> None:
        expired = [key for key, entry in self._cache.items() if entry.expires_at <= now]
        for key in expired:
            del self._cache[key]
        self._next_cache_prune = now + 60

    def prune_expired(self) -> None:
        with self._lock:
            self._prune_expired_locked(time.time())

    def _get(self, key: str):
        with self._lock:
            now = time.time()
            if now >= self._next_cache_prune:
                self._prune_expired_locked(now)
            entry = self._cache.get(key)
            if entry is not None and now < entry.expires_at:
                self._hits += 1
                return entry.data
            self._cache.pop(key, None)
            self._misses += 1
            return None

    def _set(self, key: str, data, ttl: int) -> None:
        with self._lock:
            now = time.time()
            if now >= self._next_cache_prune:
                self._prune_expired_locked(now)
            self._cache[key] = _CacheEntry(data=data, expires_at=now + ttl)

    @staticmethod
    def _slice_bulk(
        df_bulk: pd.DataFrame, ticker: str, is_single: bool
    ) -> Optional[pd.DataFrame]:
        """Extract and strip-tz one ticker's slice from a yf.download bulk frame."""
        if df_bulk.empty:
            return None
        if isinstance(df_bulk.columns, pd.MultiIndex):
            if ticker not in df_bulk.columns.get_level_values(0):
                return None
            df = df_bulk[ticker].copy()
        elif is_single:
            df = df_bulk.copy()
        else:
            return None
        if df.empty:
            return None
        if df.index.tz is not None:
            df.index = df.index.tz_convert(None)
        if "Repaired?" in df.columns:
            repaired = df["Repaired?"].fillna(False).astype(bool)
            df = df.drop(columns=["Repaired?"])
            df.attrs[REPAIRED_DAYS_ATTR] = tuple(df.index[repaired].strftime("%Y-%m-%d"))
        return df

    @classmethod
    def _frames_by_ticker(cls, df_bulk: pd.DataFrame, tickers: list[str]) -> dict[str, Optional[pd.DataFrame]]:
        frames = {t: cls._slice_bulk(df_bulk, t, len(tickers) == 1) for t in tickers}
        return {t: None if df is None or "Close" not in df.columns or df["Close"].isna().all() else df for t, df in frames.items()}

    def _replace_broken_repairs(self, frames: dict[str, Optional[pd.DataFrame]], period: str, interval: str) -> list[str]:
        """yfinance's repair can turn good closes into negative ones; such a ticker takes Yahoo's unrepaired answer (the writers fix unit flips themselves), or none when that download fails. Returns the tickers left with none."""
        broken = [t for t, df in frames.items() if df is not None and unusable_price_rows(t, df).any()]
        if not broken:
            return []
        logger.warning("Repaired prices of 0 or less for %s; downloading again without repair.", ", ".join(broken))
        plain: dict[str, Optional[pd.DataFrame]] = {}
        try:
            plain = self._frames_by_ticker(_yahoo_call(
                f"Price History {period}/{interval} (no repair)",
                lambda session: yf.download(
                    broken, period=period, interval=interval,
                    group_by="ticker", auto_adjust=True, actions=True, progress=False,
                    session=session, repair=False,
                ),
                dataset=Dataset.DAILY_BARS.value,
            ), broken)
        except Exception:
            logger.error("The download without repair failed for %s", broken, exc_info=True)
        for t in broken:
            frames[t] = plain.get(t)
        return [t for t in broken if frames[t] is None]

    def get_price_history(
        self,
        tickers: list[str],
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
        repair: bool = False,
        dividends: bool = False,
        rejected: Optional[set[str]] = None,
    ) -> dict[str, pd.DataFrame]:
        # rejected collects the omitted tickers Yahoo did answer, with prices that repair had made impossible.
        # Returns {ticker: DataFrame}; missing/failed tickers omitted (a slice whose Close is all NaN is how a multi-ticker
        # download reports a rate-limited or delisted ticker, so it is omitted too) — callers fall back to local Parquet.
        tickers = list(dict.fromkeys(tickers))
        ttl = self._ttl("history")
        key_fn = lambda t: f"history:{t}:{period}:{interval}" + (":repaired" if repair else ":dividends" if dividends else "")

        # repair=True is for the daily-history writers only: yfinance then fixes Yahoo's x100 or /100 unit mixups (and dividend
        # adjustments) with extra requests per repaired ticker, so a repaired frame is cached apart from the plain one.
        # Yahoo's dividend events (actions) are part of every chart answer, so dividends=True costs no request; every download written to
        # a ticker's file in data/historical keeps them (repair=True always does): a stored ex-date dividend is how readers know Yahoo has adjusted the closes before it.
        # force_refresh=True for the authoritative nightly writers (data_engine.bulk_download_historical,
        # fetch_market_baseline) -- the 4h TTL exists to spare Yahoo from redundant same-session requests,
        # but it can span across market close: an earlier same-day call (a manual single-ticker refresh, a
        # stock-detail-page view) caches a pre-close bar, and the nightly job then silently writes that
        # stale bar into stock_signals with a fresh last_updated timestamp -- current_price_map() then
        # trusts it as the verified close purely because the timestamp looks new. Found 2026-07-08.
        # A forced fetch also evicts the ticker's entry and never stores: every force_refresh caller
        # persists the frame itself, and the nightly universe step would otherwise hold ~4,300 frames
        # (~100 MB) for the 4 h TTL with no reader (the parquet is read first everywhere else).
        if force_refresh:
            with self._lock:
                for t in tickers:
                    self._cache.pop(key_fn(t), None)
        result: dict[str, Optional[pd.DataFrame]] = (
            {t: None for t in tickers} if force_refresh else {t: self._get(key_fn(t)) for t in tickers}
        )
        missing = [t for t, v in result.items() if v is None]

        if missing:
            try:
                frames: dict[str, Optional[pd.DataFrame]] = {}

                def download(session, wanted: list[str]) -> None:
                    df_bulk = yf.download(
                        wanted, period=period, interval=interval,
                        group_by="ticker", auto_adjust=True, actions=repair or dividends, progress=False,
                        session=session, repair=repair,
                    )
                    if not df_bulk.empty:
                        frames.update({t: df for t, df in self._frames_by_ticker(df_bulk, wanted).items() if df is not None or t not in frames})

                try:
                    _yahoo_bulk_call(f"Price History {period}/{interval}", download, missing, lambda t: _bars_are_full(t, frames.get(t)), dataset=Dataset.DAILY_BARS.value)
                finally:
                    # What came in before a failure is kept.
                    if repair:
                        dividend_repair.record_noted()
                        without_answer = self._replace_broken_repairs(frames, period, interval)
                        if rejected is not None:
                            rejected.update(without_answer)
                    for t, df in frames.items():
                        if not force_refresh:
                            self._set(key_fn(t), df, ttl)
                        result[t] = df
            except Exception:
                logger.error("get_price_history failed for %s", missing, exc_info=True)

            gap_tickers = [t for t in missing if result.get(t) is None]
            hit_tickers = [t for t in missing if result.get(t) is not None]
            if gap_tickers:
                self._track_history_gap_misses(gap_tickers)
            if hit_tickers:
                self._track_history_gap_hits(hit_tickers)

        return {t: df for t, df in result.items() if df is not None}

    @staticmethod
    def _in_declared_outage(lock, alerted: set, newly_persistent: list[tuple[str, float]]) -> bool:
        """During a declared Yahoo outage no ticker is told on its own; one still without data after it is told then."""
        from data_sources import outage
        if outage.current() is None:
            return False
        with lock:
            alerted.difference_update(t for t, _ in newly_persistent)
        return True

    def _track_history_gap_misses(self, tickers: list[str]) -> None:
        """Records the first time each ticker's daily-history fetch came back empty; once a ticker
        has been empty continuously for _HISTORY_GAP_ALERT_MINUTES, fires one aggregated notification
        covering every ticker that just crossed that threshold — mirrors _track_intraday_gap_misses."""
        now = time.time()
        newly_persistent: list[tuple[str, float]] = []
        with self._history_gap_lock:
            for t in tickers:
                since = self._history_gap_since.setdefault(t, now)
                age_min = (now - since) / 60
                if age_min >= _HISTORY_GAP_ALERT_MINUTES and t not in self._history_gap_alerted:
                    self._history_gap_alerted.add(t)
                    newly_persistent.append((t, age_min))
        if newly_persistent and self._in_declared_outage(self._history_gap_lock, self._history_gap_alerted, newly_persistent):
            return
        if newly_persistent:
            self._notify_history_gap(newly_persistent)

    def _track_history_gap_hits(self, tickers: list[str]) -> None:
        """Clears gap tracking for tickers whose fetch just succeeded; fires one aggregated
        recovery notification for any that had previously crossed the alert threshold."""
        recovered = []
        with self._history_gap_lock:
            for t in tickers:
                self._history_gap_since.pop(t, None)
                if t in self._history_gap_alerted:
                    self._history_gap_alerted.discard(t)
                    recovered.append(t)
        if recovered:
            self._notify_history_gap_recovered(recovered)

    @staticmethod
    def _notify_history_gap(newly_persistent: list[tuple[str, float]]) -> None:
        lines = ", ".join(f"{t} ({int(age / 60)}h)" for t, age in sorted(newly_persistent))
        plural = "s" if len(newly_persistent) > 1 else ""
        notify(
            "yahoo_history_gap_alert", "Warning",
            f"Yahoo Finance has returned no daily historical data for {len(newly_persistent)} ticker{plural} "
            f"for at least {_HISTORY_GAP_ALERT_MINUTES // 60} hours: {lines}. Their daily parquet, quant "
            f"score, and any alerts derived from them are frozen at their last successful fetch until this recovers.",
            level="warning",
        )

    @staticmethod
    def _notify_history_gap_recovered(recovered: list[str]) -> None:
        plural = "s" if len(recovered) > 1 else ""
        notify(
            "yahoo_history_gap_alert", "Info",
            f"Yahoo Finance daily historical data has resumed for {len(recovered)} ticker{plural}: "
            f"{', '.join(sorted(recovered))}.",
            level="info",
        )

    def get_intraday(
        self,
        tickers: list[str],
        period: str = "1d",
        interval: str = "5m",
        prepost: bool = False,
    ) -> dict[str, pd.DataFrame]:
        # Cache key includes the prepost flag to keep extended-hours data separate.
        tickers = list(dict.fromkeys(tickers))
        ttl = self._ttl("intraday", interval)
        pp = "pp" if prepost else ""
        key_fn = lambda t: f"intraday:{t}:{period}:{interval}:{pp}"

        result: dict[str, Optional[pd.DataFrame]] = {t: self._get(key_fn(t)) for t in tickers}
        missing = [t for t, v in result.items() if v is None]

        if missing:
            try:
                # A thinly-traded ticker can have zero prints yet today, so Yahoo's period=1d
                # intraday endpoint legitimately returns nothing for it — not a fetch bug, and
                # not something a wider period should paper over with stale multi-day-old data
                # mislabeled as current (confirmed 2026-07-10: LCJP.L/SMGB.L had full daily-bar
                # coverage and a live quote, only the tight 1d intraday window was empty). yfinance
                # logs this as "possibly delisted", which is misleading for this case, so it's
                # demoted to DEBUG here; _track_intraday_gap_misses/_hits below is the actual
                # tracking + escalation mechanism (see class docstring-level comment there).
                suppress_yf_delisted_noise(True)
                asked: set[str] = set()

                def fetch_missing(session, wanted: list[str]) -> None:
                    # The cache write stays under the lock so a waiting caller's re-check sees it.
                    for t in wanted:
                        cached = self._get(key_fn(t))
                        if cached is not None:
                            result[t] = cached
                    still_missing = [t for t in wanted if result[t] is None or (t in asked and result[t].empty)]
                    if not still_missing:
                        return
                    asked.update(still_missing)
                    df_bulk = yf.download(
                        still_missing, period=period, interval=interval, prepost=prepost,
                        group_by="ticker", auto_adjust=True, progress=False,
                        session=session,
                    )
                    if not df_bulk.empty:
                        is_single = len(still_missing) == 1
                        for t in still_missing:
                            df = self._slice_bulk(df_bulk, t, is_single)
                            if df is not None:
                                # A multi-ticker download sits on the union of every ticker's bar times, so a
                                # ticker that did not trade in a slot gets an all-NaN row; persisted, those rows
                                # stretch an index chart's time axis across ~22 h. An all-NaN result is still a
                                # successful answer (the market was closed), not a gap, so it is kept as empty.
                                df = df.dropna(subset=["Close"])
                            if df is not None and not df.empty:
                                df.attrs["yahoo_fetched_at"] = time.time()
                            if df is None and result[t] is not None:
                                continue
                            self._set(key_fn(t), df, ttl)
                            result[t] = df

                _yahoo_bulk_call(f"Intraday {period}/{interval}", fetch_missing, missing, lambda t: result[t] is not None and not result[t].empty, dataset=Dataset.INTRADAY_BARS.value)
                missing = [t for t in missing if t in asked]
                if not missing:
                    return {t: df for t, df in result.items() if df is not None}
            except Exception:
                logger.error("get_intraday failed for %s", missing, exc_info=True)
            finally:
                suppress_yf_delisted_noise(False)

            gap_tickers = [t for t in missing if result.get(t) is None and not yahoo_account.never_signed_out(t)]
            hit_tickers = [t for t in missing if result.get(t) is not None]
            if gap_tickers:
                self._track_intraday_gap_misses(gap_tickers)
            if hit_tickers:
                self._track_intraday_gap_hits(hit_tickers)

        return {t: df for t, df in result.items() if df is not None}

    def _track_intraday_gap_misses(self, tickers: list[str]) -> None:
        """Records the first time each ticker's intraday fetch came back empty; once a ticker has
        been empty continuously for _INTRADAY_GAP_ALERT_MINUTES, fires one aggregated notification
        covering every ticker that just crossed that threshold (not one notification per ticker —
        the whole point of tracking this centrally in the engine, rather than per-caller, is to
        catch e.g. the crash/moonshot scan, dip radar, and ETF predictor all hitting the same
        Yahoo-side gap and only alert once)."""
        now = time.time()
        newly_persistent: list[tuple[str, float]] = []
        with self._intraday_gap_lock:
            for t in tickers:
                since = self._intraday_gap_since.setdefault(t, now)
                age_min = (now - since) / 60
                if age_min >= _INTRADAY_GAP_ALERT_MINUTES and t not in self._intraday_gap_alerted:
                    self._intraday_gap_alerted.add(t)
                    newly_persistent.append((t, age_min))
        if newly_persistent and self._in_declared_outage(self._intraday_gap_lock, self._intraday_gap_alerted, newly_persistent):
            return
        if newly_persistent:
            self._notify_intraday_gap(newly_persistent)

    def _track_intraday_gap_hits(self, tickers: list[str]) -> None:
        """Clears gap tracking for tickers whose fetch just succeeded; fires one aggregated
        recovery notification for any that had previously crossed the alert threshold."""
        recovered = []
        with self._intraday_gap_lock:
            for t in tickers:
                self._intraday_gap_since.pop(t, None)
                if t in self._intraday_gap_alerted:
                    self._intraday_gap_alerted.discard(t)
                    recovered.append(t)
        if recovered:
            self._notify_intraday_gap_recovered(recovered)

    @staticmethod
    def _notify_intraday_gap(newly_persistent: list[tuple[str, float]]) -> None:
        lines = ", ".join(f"{t} ({int(age)}m)" for t, age in sorted(newly_persistent))
        plural = "s" if len(newly_persistent) > 1 else ""
        notify(
            "yahoo_intraday_gap_alert", "Warning",
            f"Yahoo Finance has returned no intraday data for {len(newly_persistent)} ticker{plural} "
            f"for at least {_INTRADAY_GAP_ALERT_MINUTES} minutes: {lines}. Daily data and quotes may "
            f"still be fine — this only affects intraday charts and intraday-based alerts for these tickers.",
            level="warning",
        )

    @staticmethod
    def _notify_intraday_gap_recovered(recovered: list[str]) -> None:
        plural = "s" if len(recovered) > 1 else ""
        notify(
            "yahoo_intraday_gap_alert", "Info",
            f"Yahoo Finance intraday data has resumed for {len(recovered)} ticker{plural}: {', '.join(sorted(recovered))}.",
            level="info",
        )

    def is_intraday_gap_alerted(self, ticker: str) -> bool:
        """True once a ticker's intraday gap has crossed _INTRADAY_GAP_ALERT_MINUTES and hasn't
        recovered yet — used by the Stock Detail page to show a "data currently unavailable" note
        instead of silently rendering a possibly stale cached chart."""
        with self._intraday_gap_lock:
            return ticker in self._intraday_gap_alerted

    def get_ticker_info(self, ticker: str, *, raise_errors: bool = False, retry_rate_limit: bool = False) -> Optional[dict]:
        """Raw yfinance .info dict for one ticker, cached 6 h; raise_errors lets a caller tell a failed fetch from Yahoo's empty answer; retry_rate_limit as in _yahoo_call()."""
        key = f"info:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            info = _yahoo_call(f"Ticker Info: {ticker}", lambda session: yf.Ticker(ticker, session=session).info, dataset=Dataset.INFO.value, retry_rate_limit=retry_rate_limit, ticker=ticker)
            if info:
                self._set(key, info, _TTLS["info"])
                return info
        except Exception:
            if raise_errors:
                raise
            logger.error("get_ticker_info failed for %s", ticker, exc_info=True)
        return None

    def get_quote_snapshot(self, ticker: str) -> Optional[dict]:
        """Yahoo's own marketState/regularMarketPrice/preMarketPrice/postMarketPrice fields in one call, cached 5 min — never guess session from wall-clock time."""
        key = f"quote_snapshot:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            info = _yahoo_call(f"Quote Snapshot: {ticker}", lambda session: yf.Ticker(ticker, session=session).info, dataset=Dataset.QUOTE_SNAPSHOT.value,
                               ticker=ticker, complete=lambda answer: _quote_is_current(ticker, answer))
            if not info or info.get("regularMarketPrice") is None:
                return None
            snapshot = {
                "market_state": info.get("marketState"),
                "regular_price": info.get("regularMarketPrice"),
                "regular_change": info.get("regularMarketChange"),
                "regular_change_pct": info.get("regularMarketChangePercent"),
                "regular_previous_close": info.get("regularMarketPreviousClose"),
                "regular_market_time": _epoch_or_none(info.get("regularMarketTime")),
                "pre_market_price": info.get("preMarketPrice"),
                "pre_market_change": info.get("preMarketChange"),
                "pre_market_change_pct": info.get("preMarketChangePercent"),
                "pre_market_time": _epoch_or_none(info.get("preMarketTime")),
                "post_market_price": info.get("postMarketPrice"),
                "post_market_change": info.get("postMarketChange"),
                "post_market_change_pct": info.get("postMarketChangePercent"),
                "post_market_time": _epoch_or_none(info.get("postMarketTime")),
            }
            self._set(key, snapshot, _TTLS["quote_snapshot"])
            return snapshot
        except _RateLimitedError:
            logger.error("get_quote_snapshot failed for %s", ticker, exc_info=True)
        except Exception as e:
            return self._quote_snapshot_from_chart_meta(ticker, key, type(e).__name__)
        return None

    def fetch_market_caps(self, tickers: list[str]) -> dict[str, tuple[float, str]]:
        """{ticker: (market cap, currency)} for one batch of stocks, both as Yahoo's quote answer gives them (the cap in the major unit even for a pence quote); a stock without a cap is absent. Raises on a failed call, never cached."""
        def fetch(session):
            params = {"symbols": ",".join(tickers), "formatted": "false", "fields": "marketCap,currency,quoteType"}
            return YfData(session=session).get_raw_json(_QUOTE_URL, params=params)["quoteResponse"]["result"]

        quotes = _yahoo_call(f"Market Caps: {len(tickers)} tickers", fetch, dataset=Dataset.QUOTE_SNAPSHOT.value)
        return {q["symbol"]: (q["marketCap"], q["currency"]) for q in quotes if q.get("quoteType") == "EQUITY" and q.get("marketCap") and q.get("currency")}

    def _quote_snapshot_from_chart_meta(self, ticker: str, key: str, info_error: str) -> Optional[dict]:
        """Price-only snapshot from chart metadata for symbols whose .info fails (yfinance's own trailing-PEG request 404s on indices); the session state and pre/post ticks are unknown, so they stay None."""
        try:
            meta = _yahoo_call(f"Quote Snapshot (chart): {ticker}", _chart_metadata(ticker), dataset=Dataset.QUOTE_SNAPSHOT.value)
            price = meta.get("regularMarketPrice")
            # chartPreviousClose is the close before the chart range, not yesterday's, so only previousClose is used. Without it
            # the caller would measure the change against a daily bar that may be today's, so no snapshot is better.
            prev = meta.get("previousClose")
            if price is None or not prev:
                logger.warning("Quote snapshot for %s unavailable: .info raised %s and chart metadata has no price or previous close", ticker, info_error)
                return None
            change = price - prev
            change_pct = change / prev * 100.0
            tick = meta.get("regularMarketTime")
            snapshot = {
                "market_state": None,
                "regular_price": price,
                "regular_change": change,
                "regular_change_pct": change_pct,
                "regular_previous_close": prev,
                "regular_market_time": _epoch_or_none(tick.timestamp() if hasattr(tick, "timestamp") else tick),
                "pre_market_price": None, "pre_market_change": None, "pre_market_change_pct": None, "pre_market_time": None,
                "post_market_price": None, "post_market_change": None, "post_market_change_pct": None, "post_market_time": None,
            }
            logger.warning("Quote snapshot for %s built from chart metadata: .info raised %s", ticker, info_error)
            self._set(key, snapshot, _TTLS["quote_snapshot"])
            return snapshot
        except Exception as e:
            logger.warning("Quote snapshot for %s unavailable: .info raised %s and the chart fallback raised %s", ticker, info_error, type(e).__name__)
        return None

    def get_session_shape(self, ticker: str) -> Optional[dict]:
        """Yahoo's exchange timezone and regular-window end (epoch) from chart metadata, cached 24 h — the window its daily bars are bucketed on, which no exchange calendar models for FX, futures and rates."""
        key = f"session_shape:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            meta = _yahoo_call(f"Session Shape: {ticker}", _chart_metadata(ticker))
            tz = meta.get("exchangeTimezoneName")
            end = (meta.get("currentTradingPeriod") or {}).get("regular", {}).get("end")
            if not tz or not end:
                return None
            shape = {"tz": tz, "regular_end": int(end.timestamp())}
            self._set(key, shape, _TTLS["session_shape"])
            return shape
        except Exception:
            logger.error("get_session_shape failed for %s", ticker, exc_info=True)
        return None

    def get_options_expirations(self, ticker: str) -> Optional[list]:
        """Available options expiration dates for a ticker, cached 15 min."""
        key = f"options_expirations:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            expirations = _yahoo_call(f"Options Expirations: {ticker}", lambda session: yf.Ticker(ticker, session=session).options)
            if expirations:
                result = list(expirations)
                self._set(key, result, _TTLS["options_expirations"])
                return result
        except Exception:
            logger.error("get_options_expirations failed for %s", ticker, exc_info=True)
        return None

    def get_options_chain(
        self, ticker: str, expiry: str
    ) -> Optional[tuple[pd.DataFrame, pd.DataFrame]]:
        """(calls_df, puts_df) for a specific expiry, cached 15 min."""
        key = f"options_chain:{ticker}:{expiry}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            chain = _yahoo_call(f"Options Chain: {ticker} {expiry}", lambda session: yf.Ticker(ticker, session=session).option_chain(expiry), dataset=Dataset.OPTIONS_CHAIN.value, ticker=ticker)
            result = (chain.calls, chain.puts)
            self._set(key, result, _TTLS["options_chain"])
            return result
        except Exception:
            logger.error("get_options_chain failed for %s %s", ticker, expiry, exc_info=True)
        return None

    def get_news(self, ticker: str, force_refresh: bool = False) -> Optional[list]:
        """Latest headlines, cached 4 h (force_refresh skips the cached copy). None means the fetch failed; [] is Yahoo's answer that there are none."""
        key = f"news:{ticker}"
        cached = None if force_refresh else self._get(key)
        if cached is not None:
            return cached
        try:
            def fetch_news(session):
                news = self._fetch_rss_news(session, ticker)
                if news is None:
                    news = self._fetch_search_news(session, ticker)
                return news

            news = _yahoo_call(f"News: {ticker}", fetch_news, dataset=Dataset.NEWS.value, ticker=ticker)
        except (_TransientHTTPError, _RateLimitedError, cffi_requests.RequestsError) as e:
            logger.warning("get_news failed for %s: %s", ticker, e)
            return None
        except Exception:
            logger.error("get_news failed for %s", ticker, exc_info=True)
            return None
        if news is not None:
            self._set(key, news, _TTLS["news"])
        return news

    @staticmethod
    def _fetch_rss_news(session, ticker: str) -> Optional[list[dict]]:
        # yfinance's Ticker.news POSTs to /xhr/ncp, which Yahoo retired (HTTP 404) on 2026-10-02 and
        # which yfinance reports as an empty list; the per-ticker RSS feed is its replacement.
        response = session.get(_NEWS_RSS_URL.format(ticker=quote(ticker, safe="")), timeout=30)
        if response.status_code != 200:
            logger.warning("get_news RSS feed answered HTTP %s for %s", response.status_code, ticker)
            return None
        try:
            return _parse_rss_news(response.text)
        except ET.ParseError as e:
            logger.warning("get_news RSS feed for %s was not valid XML: %s", ticker, e)
            return None

    @staticmethod
    def _fetch_search_news(session, ticker: str) -> Optional[list[dict]]:
        raw_items = yf.Search(ticker, news_count=_NEWS_SEARCH_COUNT, max_results=1, session=session).news
        # After an RSS failure an empty search answer is unknown, not "no headlines".
        return _search_news_items(ticker, raw_items) or None

    def get_insider_transactions(self, ticker: str) -> Optional[pd.DataFrame]:
        """SEC Form 4 insider transactions, cached 12 h."""
        key = f"insider_transactions:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            def fetch_insider(session):
                tk = yf.Ticker(ticker, session=session)
                try:
                    return tk.insider_transactions
                except Exception:
                    return tk.get_insider_transactions()

            df = _yahoo_call(f"Insider Transactions: {ticker}", fetch_insider, dataset=Dataset.INSIDER_TX.value, ticker=ticker)
            if df is not None and not df.empty:
                self._set(key, df, _TTLS["insider_transactions"])
                return df
        except Exception:
            logger.debug("get_insider_transactions failed for %s", ticker, exc_info=True)
        return None

    def get_upgrades_downgrades(self, ticker: str) -> Optional[pd.DataFrame]:
        """Analyst rating actions, cached 12 h; an empty frame is Yahoo's answer for a ticker no analyst covers, None a failed call."""
        key = f"upgrades_downgrades:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            with suppress_yf_no_fundamentals_noise():
                df = _yahoo_call(f"Upgrades Downgrades: {ticker}", lambda session: yf.Ticker(ticker, session=session).upgrades_downgrades,
                                 dataset=Dataset.ANALYST_ACTIONS.value, ticker=ticker)
        except Exception:
            logger.debug("get_upgrades_downgrades failed for %s", ticker, exc_info=True)
            return None
        if df is None:
            df = pd.DataFrame()
        self._set(key, df, _TTLS["upgrades_downgrades"])
        return df

    def get_analyst_estimates(self, ticker: str, *, retry_rate_limit: bool = False) -> Optional[dict]:
        """Rating counts, EPS and revenue estimates and reported EPS as Yahoo's raw quoteSummary modules, cached 10 min; None is a failed call or a ticker Yahoo has no fundamentals for."""
        key = f"analyst_estimates:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            # yfinance's public frames leave out the date each estimate's quarter ends on and need a request per module.
            answer = _yahoo_call(f"Analyst Estimates: {ticker}", lambda session: yf.Ticker(ticker, session=session)._analysis._fetch(_ESTIMATE_MODULES),
                                 dataset=Dataset.ANALYST_ESTIMATES.value, retry_rate_limit=retry_rate_limit, ticker=ticker)
            modules = answer["quoteSummary"]["result"][0] if answer else None
        except Exception:
            logger.warning("get_analyst_estimates failed for %s", ticker, exc_info=True)
            return None
        if modules is not None:
            self._set(key, modules, _TTLS["analyst_estimates"])
        return modules

    def get_earnings_dates(self, ticker: str, limit: int = 10) -> Optional[pd.DataFrame]:
        """Historical earnings dates, cached 24 h. limit controls how many rows yfinance returns."""
        key = f"earnings_dates:{ticker}:{limit}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            df = _yahoo_call(f"Earnings Dates: {ticker}", lambda session: yf.Ticker(ticker, session=session).get_earnings_dates(limit=limit), dataset=Dataset.EARNINGS_DATES.value, ticker=ticker)
            if df is not None and not df.empty:
                self._set(key, df, _TTLS["earnings_dates"])
                return df
        except Exception:
            logger.error("get_earnings_dates failed for %s", ticker, exc_info=True)
        return None

    def get_fund_holdings(self, ticker: str) -> Optional[pd.DataFrame]:
        """Top fund holdings DataFrame, cached 24 h."""
        key = f"fund_holdings:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            def fetch_holdings(session):
                funds_data = yf.Ticker(ticker, session=session).get_funds_data()
                # top_holdings is a lazy property that triggers its own network fetch —
                # must be read before the session context closes it.
                return funds_data.top_holdings if funds_data is not None else None

            df = _yahoo_call(f"Fund Holdings: {ticker}", fetch_holdings)
            if df is not None and not df.empty:
                self._set(key, df, _TTLS["fund_holdings"])
                return df
        except Exception:
            logger.error("get_fund_holdings failed for %s", ticker, exc_info=True)
        return None

    def get_fund_sector_weightings(self, ticker: str) -> Optional[dict]:
        """Fund sector weightings dict (snake_case GICS-style keys, sums to ~1.0), cached 24 h."""
        key = f"fund_sector_weightings:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            def fetch_weights(session):
                funds_data = yf.Ticker(ticker, session=session).get_funds_data()
                return funds_data.sector_weightings if funds_data is not None else None

            weights = _yahoo_call(f"Fund Sector Weightings: {ticker}", fetch_weights)
            if weights:
                self._set(key, weights, _TTLS["fund_holdings"])
                return weights
        except Exception:
            logger.error("get_fund_sector_weightings failed for %s", ticker, exc_info=True)
        return None

    def get_ticker_actions(self, ticker: str) -> Optional[pd.DataFrame]:
        """Dividends/splits actions DataFrame, cached 24 h."""
        key = f"ticker_actions:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            actions = _yahoo_call(f"Ticker Actions: {ticker}", lambda session: yf.Ticker(ticker, session=session).actions)
            if actions is not None:
                self._set(key, actions, _TTLS["ticker_actions"])
                return actions
        except Exception:
            logger.error("get_ticker_actions failed for %s", ticker, exc_info=True)
        return None

    def get_unadjusted_history(self, ticker: str, *, raise_errors: bool = False) -> Optional[pd.DataFrame]:
        """Full daily history with split-adjusted but not dividend-adjusted closes, indexed by exchange-local date; cached 24 h. None when Yahoo has none or, without raise_errors, the request failed. attrs["fetched_on"] is the UTC date of the request: a bar of that day may still be forming."""
        key = f"unadjusted_history:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached

        def fetch(session):
            failures, trips = getattr(session, "_transient_failures", 0), yahoo_rate_limit_trips()
            bars = yf.Ticker(ticker, session=session).history(period="max", auto_adjust=False)
            if raise_errors and (bars is None or bars.empty) and (getattr(session, "_transient_failures", 0) != failures or yahoo_rate_limit_trips() != trips):
                # yfinance swallows the error and answers as if the ticker had no history.
                raise ConnectionError(f"no answer for {ticker}")
            return bars

        try:
            df = _yahoo_call(f"Unadjusted History: {ticker}", fetch, dataset=Dataset.DAILY_BARS.value, ticker=ticker)
            if df is not None and not df.empty:
                if df.index.tz is not None:
                    df.index = df.index.tz_localize(None)
                df.attrs["fetched_on"] = datetime.now(timezone.utc).date().isoformat()
                self._set(key, df, _TTLS["unadjusted_history"])
                return df
        except Exception:
            if raise_errors:
                raise
            logger.error("get_unadjusted_history failed for %s", ticker, exc_info=True)
        return None

    def get_annual_financials(
        self, ticker: str
    ) -> tuple[Optional[pd.DataFrame], Optional[pd.DataFrame], Optional[pd.DataFrame]]:
        """Annual balance sheet, income statement, and cash flow DataFrames. Cached 24 h, except an answer with a statement missing while Yahoo rate limited.
        Returns (balance_sheet, income_stmt, cash_flow); any element may be None on failure."""
        key = f"annual_financials:{ticker}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            def fetch_financials(session):
                tk = yf.Ticker(ticker, session=session)
                return tk.balance_sheet, tk.income_stmt, tk.cash_flow

            trips = yahoo_rate_limit_trips()
            bs, fin, cf = _yahoo_call(f"Annual Financials: {ticker}", fetch_financials, dataset=Dataset.STATEMENTS.value, ticker=ticker)
            result = (
                bs  if bs  is not None and not bs.empty  else None,
                fin if fin is not None and not fin.empty else None,
                cf  if cf  is not None and not cf.empty  else None,
            )
            limited = yahoo_rate_limit_trips() != trips or yahoo_rate_limited()
            if not (limited and any(part is None for part in result)):
                self._set(key, result, _TTLS["annual_financials"])
            return result
        except Exception:
            logger.error("get_annual_financials failed for %s", ticker, exc_info=True)
        return (None, None, None)

    def get_trailing_cash_flow(self, ticker: str, *, retry_rate_limit: bool = False) -> Optional[dict]:
        """{line label: value} of the last 12 months' cash flow statement with its end date under "as_of"; {} when Yahoo has none, None on a failed call. Not cached: data_sources.trailing_cash_flow keeps it."""
        def fetch(session):
            # yfinance also caches a refused answer: asking again would send nothing, and the empty result would pass for "Yahoo has none".
            yfinance_state().cache_get.cache_clear()
            return yf.Ticker(ticker, session=session).ttm_cash_flow

        try:
            frame = _yahoo_call(f"Trailing Cash Flow: {ticker}", fetch,
                                dataset=Dataset.STATEMENTS.value, retry_rate_limit=retry_rate_limit, ticker=ticker)
        except Exception:
            logger.error("get_trailing_cash_flow failed for %s", ticker, exc_info=True)
            return None
        if frame is None or frame.empty:
            return None if last_call_failed() else {}
        newest = frame.iloc[:, 0].dropna()
        return {"as_of": frame.columns[0].date().isoformat(), **{str(line): float(value) for line, value in newest.items()}}

    def get_cached_fx_rate(self, pair: str, *, refresh=True, max_age=None) -> dict:
        from config import load_config
        from db.helpers import get_cached_fx_quote
        from helpers.cache_refresh_helpers import request_cache_refresh

        policy = load_config()["PERFORMANCE"]
        quote = get_cached_fx_quote(pair)
        age = max(0, time.time() - quote["updated_at"]) if quote else None
        stale = age is None or age > policy["FX_FRESH_SECONDS"]
        limit = policy["FX_MAX_USABLE_SECONDS"] if max_age is None else min(max_age, policy["FX_MAX_USABLE_SECONDS"])
        usable = age is not None and age <= limit
        if stale and refresh:
            request_cache_refresh("fx:" + pair, lambda: self._refresh_fx_rate(pair))
        return {
            "pair": pair,
            "rate": quote["rate"] if usable else None,
            "updated_at": quote["updated_at"] if quote else None,
            "stale": stale,
            "available": usable,
            "stored_pair": quote["stored_pair"] if quote else None,
        }

    @staticmethod
    def fx_source_label(stored_pair: Optional[str]) -> Optional[str]:
        """Display name of the source of a stored rate, None when it is Yahoo's."""
        from data_sources import provenance, registry

        source = provenance.non_yahoo(Dataset.FX_RATE, stored_pair).get("fx_rate") if stored_pair else None
        return registry.ADAPTERS[source].label if source in registry.ADAPTERS else source

    def get_fx_rate(self, pair: str, *, force=False) -> Optional[float]:
        from helpers.cache_refresh_helpers import await_cache_refresh

        key = f"fx_rate:{pair}"
        if not force:
            cached = self._get(key)
            if cached is not None:
                return cached
        return await_cache_refresh("fx:" + pair, lambda: self._refresh_fx_rate(pair), force=force)

    def _refresh_fx_rate(self, pair: str) -> Optional[float]:
        """Yahoo, then the pair's other sources (registry.ROUTES). A stand-in rate is cached like Yahoo's own, or every page view of an outage would ask again."""
        from config import load_config
        from data_sources import router
        from db.helpers import upsert_fx_quote

        fetched = router.get(Dataset.FX_RATE, pair, purpose="store")
        if fetched is None:
            return None
        if fetched.source != "yahoo":
            logger.info("FX rate for %s comes from %s: Yahoo gave none", pair, fetched.source)
        upsert_fx_quote(pair, fetched.value, fetched.fetched_at, fetched=fetched)
        self._set(f"fx_rate:{pair}", fetched.value, load_config()["PERFORMANCE"]["FX_FRESH_SECONDS"])
        return fetched.value

    def fetch_fx_rate(self, pair: str) -> Optional[float]:
        """Yahoo's own answer, neither stored nor cached; callers use get_fx_rate()."""
        try:
            df = _yahoo_call(f"FX Rate: {pair}", lambda session: yf.Ticker(pair, session=session).history(period="1d"), dataset=Dataset.FX_RATE.value, ticker=pair)
            if not df.empty:
                rate = float(df["Close"].iloc[-1])
                if math.isfinite(rate) and rate > 0:
                    return rate
                logger.warning("Invalid FX rate received for %s", pair)
        except Exception:
            logger.error("fetch_fx_rate failed for %s", pair, exc_info=True)
        return None

    def get_single_ticker_history(self, ticker: str, period: str = "5d") -> Optional[pd.DataFrame]:
        """Single-ticker daily history via yf.Ticker.history(); fallback for tickers yf.download() does not support."""
        key = f"single_history:{ticker}:{period}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            df = _yahoo_call(f"Single History: {ticker}", lambda session: yf.Ticker(ticker, session=session).history(period=period), dataset=Dataset.DAILY_BARS.value, ticker=ticker, complete=lambda answer: _bars_are_full(ticker, answer))
            if df is not None and not df.empty:
                if df.index.tz is not None:
                    df.index = df.index.tz_convert(None)
                self._set(key, df, _TTLS["history"])
                return df
        except Exception:
            logger.error("get_single_ticker_history failed for %s", ticker, exc_info=True)
        return None

    def isin_listings(self, isin: str) -> list[dict]:
        """Every listing Yahoo's search returns for an ISIN (symbol, exchange code, quote type); raises on a failed call so an empty list always means Yahoo knows no listing."""
        key = f"isin_listings:{isin}"
        cached = self._get(key)
        if cached is not None:
            return cached
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={isin}&quotesCount=20&newsCount=0"

        def fetch(session):
            resp = session.get(url, timeout=10)
            resp.raise_for_status()
            return resp.json().get("quotes", [])

        quotes = _yahoo_call(f"ISIN listings: {isin}", fetch, locked=False)
        listings = [
            {"symbol": q["symbol"], "exchange": q.get("exchange"), "quote_type": q.get("quoteType")}
            for q in quotes if q.get("symbol")
        ]
        self._set(key, listings, _TTLS["isin_search"])
        return listings

    def search_ticker(self, query: str, max_results: int = 8) -> Optional[list[dict]]:
        """Company-name or ticker search (Watchlist add, navbar Search, MCP find_ticker), cached 1 h; None on failure (never cached)."""
        key = f"ticker_search:{query.lower()}:{max_results}"
        cached = self._get(key)
        if cached is not None:
            return cached
        try:
            quotes = _yahoo_call(f"Ticker Search: {query}", lambda session: yf.Search(query, max_results=max_results, session=session).quotes)
            result = [
                {
                    "ticker": q.get("symbol"),
                    "company_name": q.get("longname") or q.get("shortname"),
                    "quote_type": q.get("quoteType"),
                    "exchange": q.get("exchDisp") or q.get("exchange"),
                }
                for q in quotes if q.get("symbol")
            ]
            self._set(key, result, _TTLS["ticker_search"])
        except Exception:
            logger.error("search_ticker failed for %s", query, exc_info=True)
            return None
        return result

    def get_stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate_pct": round(100 * self._hits / total, 1) if total else 0.0,
                "cached_keys": len(self._cache),
            }

    def invalidate(self, ticker: Optional[str] = None) -> None:
        """Flush one ticker's cache entries, or the entire cache when ticker is None."""
        with self._lock:
            if ticker is None:
                self._cache.clear()
                logger.info("Yahoo engine cache cleared (all entries).")
            else:
                keys = [
                    k for k in self._cache
                    if f":{ticker}:" in k or k.endswith(f":{ticker}")
                ]
                for k in keys:
                    del self._cache[k]
                logger.info("Yahoo engine cache cleared for %s (%d keys).", ticker, len(keys))


yahoo_engine = YahooEngine()


def fetch_diagnostic_history(session) -> "pd.DataFrame":
    """Fetch 1-day SPY history using a caller-supplied session (e.g. curl_cffi for IPv6 tests).
    Kept here so yfinance stays confined to data_sources/yahoo_engine.py."""
    return yf.Ticker("SPY", session=session).history(period="1d")
