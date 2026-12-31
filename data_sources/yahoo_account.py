"""The user's own Yahoo sign-in: Yahoo gives some data only to a signed-in visitor (futures charts), and may move more behind it. Every kind of data (dataset and class of ticker) is asked for signed out first; when that answer is missing or incomplete it is asked for again with the T and Y cookies, and a kind that only the sign-in answers goes straight there, with a signed-out try every RECHECK_SECONDS. What neither gives is left to the other sources (data_sources/registry.py)."""
import logging
import os
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from curl_cffi import requests as cffi_requests

from config import load_config
from constants import YAHOO_COOKIE_ENV
from data_sources import health
from data_sources.gate import ProviderGate
from data_sources.types import Dataset
from db import data_sources as store
from tools.network_engine import single_route
from utils import utc_today_iso

logger = logging.getLogger(__name__)

SOURCE = "yahooaccount"
LABEL = "Yahoo Finance (signed in)"
FUTURES = "futures"
RECHECK_SECONDS = 6 * 3600
# After the sign-in did not have it either, a kind is left alone this long.
NO_BETTER_SECONDS = 3600
# So many different tickers of a kind must come back incomplete in a row before the sign-in is asked: one is a delisting or a thin share.
SUSPECT_TICKERS = 3
CHECK_SECONDS = 1800
CHECKS_TO_LAPSE = 2
# Tickers that are no future, holding or Watchlist entry stop here, so a universe download cannot use up the day.
OTHERS_SHARE = 0.5
_CHART_URL = "https://query2.finance.yahoo.com/v8/finance/chart/ES=F"

GATE = ProviderGate(SOURCE, cooldown_seconds=900.0, persist_cooldown=True)

_lock = threading.Lock()
_needs_sign_in: dict[tuple, float] = {}  # kind -> monotonic time of the next signed-out try
_no_better_until: dict[tuple, float] = {}
_missed: dict[tuple, set] = defaultdict(set)
_requests: dict[str, int] = {}
_session: Optional[cffi_requests.Session] = None
_session_key: Optional[tuple] = None
_crumb_state: dict = {}
_lapsed: Optional[bool] = None  # None: not read from the store yet
_failed_checks = 0
_checked_at: Optional[float] = None
_failures = 0  # network errors and refusals of signed-in requests, also those yfinance swallows

FAILED = object()  # ask()'s answer when the request itself failed, which says nothing about what Yahoo has


class SignInUnavailable(Exception):
    """The request was not sent: no usable sign-in, its pause is open or its daily limit is reached."""


def _settings() -> dict:
    return load_config()["DATA_SOURCES"][SOURCE]


def _cookies() -> tuple[str, str]:
    """Read at call time, so cookies saved in Settings apply without a restart."""
    return tuple(os.environ.get(YAHOO_COOKIE_ENV[name], "").strip() for name in ("T", "Y"))


def requests_today() -> int:
    """Requests sent today (UTC). The stored total trails this process by the writer's queue and holds the other processes' requests."""
    today = utc_today_iso()
    return max(store.rows_used(SOURCE, today), _requests.get(today, 0))


def _has_lapsed() -> bool:
    """Kept in the store, so a restart or another process does not ask with cookies known to be dead."""
    global _lapsed
    if _lapsed is None:
        _lapsed = bool((store.get_state(SOURCE) or {}).get("auth_failed_at"))
    return _lapsed


def _limit_reached() -> bool:
    limit = _settings()["requests_per_day"]
    return bool(limit) and requests_today() >= limit


def unavailable(*, even_when_off: bool = False) -> Optional[str]:
    """Why the sign-in cannot be used; `even_when_off` leaves out its on/off setting, for a test before it is switched on."""
    if not even_when_off and not _settings()["enabled"]:
        return "disabled"
    if not all(_cookies()):
        return "no cookies"
    if _has_lapsed():
        return "sign-in expired"
    if GATE.cooling:
        return "cooling down"
    return "daily limit reached" if _limit_reached() else None


class _AnsweredAsSignedOut(Exception):
    """Yahoo took the request but not the cookies."""


class YahooAccountAdapter:
    """Shown with the other sources; it has no capabilities of its own because yahoo_engine asks it, not the router."""

    name = SOURCE
    label = LABEL
    capabilities: dict = {}

    @staticmethod
    def unavailable() -> Optional[str]:
        return unavailable()


def ticker_class(ticker: str) -> str:
    """Yahoo's licence rules follow the exchange: futures, currencies, indices, funds, and shares by their suffix."""
    if ticker.endswith("=F"):
        return FUTURES
    if ticker.endswith("=X"):
        return "currencies"
    if ticker.startswith("^"):
        return "indices"
    if ticker.startswith("0P"):
        return "funds"
    return "shares " + ticker.rsplit(".", 1)[1].upper() if "." in ticker else "US shares"


def _kind(dataset: str, ticker: str) -> tuple:
    return dataset, ticker_class(ticker)


def never_signed_out(ticker: str) -> bool:
    """Yahoo gives a signed-out visitor no intraday bars of a future, which is no fault to warn about."""
    return ticker_class(ticker) == FUTURES and unavailable() is not None


def _own_tickers() -> set:
    from db.helpers import get_portfolio_watchlist_tickers
    return set(get_portfolio_watchlist_tickers())


def _within_budget(tickers: list) -> list:
    """Futures, holdings and the Watchlist first, then as many others as OTHERS_SHARE of the day still allows (a ticker costs about one request)."""
    limit = _settings()["requests_per_day"]
    room = int(limit * OTHERS_SHARE) - requests_today() if limit else len(tickers)
    if len(tickers) <= room:
        return tickers
    own = _own_tickers()
    preferred = [t for t in tickers if t in own or ticker_class(t) == FUTURES]
    return preferred + [t for t in tickers if t not in preferred][:max(0, room - len(preferred))]


def goes_first(dataset: str, tickers: Iterable[str]) -> list:
    """The tickers whose kind only the sign-in answers; empty while it cannot be used or a signed-out try is due."""
    if not _needs_sign_in or unavailable() is not None:
        return []
    now = time.monotonic()
    return _within_budget([t for t in tickers if _needs_sign_in.get(_kind(dataset, t), 0.0) > now])


def worth_asking(dataset: str, answers: dict) -> list:
    """From {ticker: whether the signed-out answer was complete}: the tickers to ask for again with the sign-in."""
    now = time.monotonic()
    asked: list = []
    # Where one ticker of a kind was answered, the others' gaps are their own.
    open_kinds = {_kind(dataset, ticker) for ticker, complete in answers.items() if complete}
    with _lock:
        for kind in open_kinds:
            _missed.pop(kind, None)
            if _needs_sign_in.pop(kind, None) is not None:
                logger.info("Yahoo gives %s of %s without a sign-in again.", *kind)
        for ticker, complete in answers.items():
            kind = _kind(dataset, ticker)
            if complete or (kind in open_kinds and kind[1] != FUTURES):
                continue
            _missed[kind].add(ticker)
            known = kind in _needs_sign_in or kind[1] == FUTURES
            if (known or len(_missed[kind]) >= SUSPECT_TICKERS) and _no_better_until.get(kind, 0.0) <= now:
                asked.append(ticker)
    health.recovered(SOURCE, tuple(_moved(kind) for kind in open_kinds), notice=False)
    return _within_budget(asked) if asked and unavailable() is None else []


def _moved(kind: tuple) -> str:
    return f"moved:{kind[0]}:{kind[1]}"


def learn(dataset: str, answers: dict) -> None:
    """From {ticker: whether the signed-in answer was complete}: remembers which kinds need the sign-in. A kind it did not complete either rests; when that is every future asked, the sign-in itself is checked."""
    by_kind: dict[tuple, dict] = defaultdict(dict)
    for ticker, complete in answers.items():
        by_kind[_kind(dataset, ticker)][ticker] = complete
    now = time.monotonic()
    moved, doubtful = [], False
    with _lock:
        for kind, results in by_kind.items():
            if any(results.values()):
                if kind not in _needs_sign_in:
                    moved.append(kind)
                if _needs_sign_in.get(kind, 0.0) <= now:  # a later answer must not put the signed-out try off
                    _needs_sign_in[kind] = now + RECHECK_SECONDS
                _missed.pop(kind, None)
            else:
                doubtful = doubtful or kind[1] == FUTURES
                _missed[kind].update(results)
                if kind in _needs_sign_in and len(_missed[kind]) < SUSPECT_TICKERS:
                    continue  # one ticker's own gap does not end what the kind needs
                _needs_sign_in.pop(kind, None)
                _missed.pop(kind, None)
                _no_better_until[kind] = now + (300 if kind[1] == FUTURES else NO_BETTER_SECONDS)
    for kind in moved:
        logger.info("Yahoo gives %s of %s only with a sign-in; the sign-in is used for them.", *kind)
        if kind[1] != FUTURES:
            health.report(SOURCE, _moved(kind), f"Yahoo Finance now gives {kind[0].replace('_', ' ')} of {kind[1]} only to a signed-in visitor. Your Yahoo sign-in is used for them.")
    if doubtful:
        _check_when_due()


def _check_when_due() -> None:
    global _failed_checks, _checked_at
    now = time.monotonic()
    with _lock:
        if _checked_at is not None and now - _checked_at < CHECK_SECONDS:
            return
        _checked_at = now
    if unavailable() is not None or not _futures_open():
        return
    try:
        works = signed_in_chart_has_bars()
    except Exception as e:
        logger.info("The Yahoo sign-in could not be checked: %s", type(e).__name__)
        return
    with _lock:
        _failed_checks = 0 if works else _failed_checks + 1
        lapsed = _failed_checks >= CHECKS_TO_LAPSE
    if lapsed:
        _mark_lapsed()


def _futures_open() -> bool:
    from markets.market_session_helpers import quote_session_floor
    return quote_session_floor("ES=F")[0]


def _mark_lapsed() -> None:
    global _lapsed
    _lapsed = True
    store.set_auth_failed(SOURCE, store.utc_stamp(datetime.now(timezone.utc)))
    health.report(SOURCE, health.KEY_REFUSED, "Your Yahoo sign-in no longer works: Yahoo answers as if signed out. Sign in to Yahoo in a browser and save the new T and Y cookies in Settings → Data Sources. "
                                              "Until then the Markets page's futures come from Finviz, or from Yahoo's hourly price.")


def cookies_changed() -> None:
    global _lapsed, _failed_checks, _checked_at
    with _lock:
        _lapsed, _failed_checks, _checked_at = False, 0, None
        _needs_sign_in.clear()
        _no_better_until.clear()
        _missed.clear()
    store.set_auth_failed(SOURCE, None)
    health.recovered(SOURCE, (health.KEY_REFUSED,), stored=True, notice=False)


def _signed_session() -> tuple[cffi_requests.Session, str]:
    """One session on one fixed address, since an account seen from two addresses at once looks stolen. Called under the Yahoo lock."""
    global _session, _session_key
    interface, _family, address = single_route()
    key = (*_cookies(), interface, address)
    if _session is None or _session_key != key:
        session = cffi_requests.Session(impersonate="chrome", interface=address) if address else cffi_requests.Session(impersonate="chrome")
        for name, value in zip(("T", "Y"), key):
            session.cookies.set(name, value, domain=".yahoo.com")
        _count_and_guard(session)
        if _session is not None:
            _session.close()
        _session, _session_key = session, key
        _crumb_state.clear()
    return _session, interface


def _count_and_guard(session: cffi_requests.Session) -> None:
    send = session.request

    def request(method, url, **kwargs):
        global _failures
        if GATE.cooling or _limit_reached():
            _failures += 1
            raise SignInUnavailable("pause or daily limit")
        kwargs.setdefault("timeout", 30)
        today = utc_today_iso()
        with _lock:
            used = _requests.get(today, 0)
            _requests.clear()
            _requests[today] = used + 1
        try:
            response = send(method, url, **kwargs)
        except Exception:
            _failures += 1
            raise
        if response.status_code == 429 or response.status_code >= 500:
            _failures += 1
        if response.status_code == 429:
            GATE.trip("HTTP 429")
        return response

    session.request = request


_YF_STATE = ("_session", "_crumb", "_cookie", "_cookie_strategy", "_logged_in")


@contextmanager
def signed_in(action_context: str, dataset: Optional[str]):
    """Yields the signed-in session with yfinance's process-wide state switched to it, and puts the signed-out state back whatever happens. The caller holds the Yahoo lock. The call's request count is stored as its rows."""
    from yfinance.data import YfData

    session, interface = _signed_session()
    data = YfData()
    before = {name: getattr(data, name) for name in _YF_STATE}
    trips, sent = GATE.trips, sum(_requests.values())
    status = "ok"
    YfData.cache_get.cache_clear()
    for name, value in {"_session": session, "_crumb": None, "_cookie": True, "_cookie_strategy": "basic", "_logged_in": True, **_crumb_state}.items():
        setattr(data, name, value)
    # yfinance keeps one cookie on disk for every session: these must neither be written there nor replaced by it.
    data._save_cookie_curlCffi = data._load_cookie_curlCffi = lambda: False
    try:
        yield session
    except Exception:
        status = "failed"
        raise
    finally:
        del data._save_cookie_curlCffi, data._load_cookie_curlCffi
        _crumb_state.update({name: getattr(data, name) for name in ("_crumb", "_cookie_strategy")})
        for name, value in before.items():
            setattr(data, name, value)
        YfData.cache_get.cache_clear()
        if GATE.trips != trips:
            status = "rate_limited"
            _crumb_state.clear()
        GATE.record_call(interface, status, dataset=dataset, action_context=action_context, rows=max(0, sum(_requests.values()) - sent))


def signed_in_chart_has_bars() -> bool:
    """Asks for a future's one-day chart, which Yahoo leaves empty for a signed-out visitor: judged by its content, because Yahoo refuses nothing. Raises when the request itself failed."""
    from data_sources.yahoo_engine import _yf_singleton_lock

    try:
        with _yf_singleton_lock, signed_in("Sign-in check", Dataset.INTRADAY_BARS.value) as session:
            response = session.get(_CHART_URL, params={"range": "1d", "interval": "5m"})
            response.raise_for_status()
            result = (response.json().get("chart") or {}).get("result") or [{}]
            if not result[0].get("timestamp"):
                raise _AnsweredAsSignedOut  # recorded as a failed call, since a successful one ends the warning about the expired sign-in
    except _AnsweredAsSignedOut:
        return False
    return True


def ask(action_context: str, fetch: Callable, dataset: Optional[str]):
    """fetch(session) with the sign-in; FAILED when a request of it failed, which leaves the signed-out answer in place."""
    from data_sources.yahoo_engine import _yf_singleton_lock

    before = _failures
    try:
        with _yf_singleton_lock, signed_in(action_context, dataset) as session:
            answer = fetch(session)
            return answer if _failures == before else FAILED
    except SignInUnavailable:
        return FAILED
    except Exception as e:
        logger.warning("Yahoo signed in: '%s' failed (%s)", action_context, type(e).__name__)
        return None if _failures == before else FAILED
