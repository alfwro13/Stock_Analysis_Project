import logging
import threading
import traceback
from contextlib import contextmanager
from typing import Optional
from urllib.parse import urlsplit
from curl_cffi import requests as cffi_requests
from yfinance.exceptions import YFDataException, YFTickerMissingError

from config import load_config
from data_sources.gate import ProviderGate
from tools.network_engine import (
    TRANSIENT_MAX_RETRIES, _IPV6_BIND_ERROR_TERMS, _TransientHTTPError, _TransientNetworkError, _is_transient_error, _maybe_restore_latch,
    _select_interface, _trigger_fallback_alert, _update_ipv6_status, network_routing,
)

logger = logging.getLogger(__name__)

GATE = ProviderGate("yahoo", cooldown_seconds=60.0, persist_cooldown=True)
_GATE_STATUS = {"success": "ok", "empty": "empty", "429": "rate_limited", "error": "failed"}
# Yahoo answers these about the one symbol or date range asked for; every other 4xx is a refusal of the app.
ABOUT_THE_REQUEST = (400, 404, 422)


# Reused across calls instead of building a fresh curl_cffi Session (TLS/Chrome-impersonation
# handshake) every single time — cuts per-call overhead so yahoo_engine._yf_singleton_lock (which
# wraps the whole session-negotiate-plus-fetch call, required by yfinance's YfData being a
# process-wide singleton, see data_sources/yahoo_engine.py's module docstring on _RateLimitAwareLock) is held
# for less time per call. Keyed by interface identity; never evicted — a stale/broken session
# self-corrects via yfinance's own crumb-reset-on-401 handling using the same session object.
# Deliberately NOT applied to the IPv6-only failover path (create_failover_session): that path's
# fallback_triggered/rebuild logic assumes a fresh session per call, and is only reachable with a
# niche config combination (YAHOO_USE_IPV4=False), so caching it isn't worth the added complexity.
_session_cache: dict[str, cffi_requests.Session] = {}
_session_cache_lock = threading.Lock()


# yfinance often logs an ERROR (e.g. "possibly delisted", a 404 on an unsupported quoteSummary
# module) and just returns an empty result instead of raising — invisible to the except-block-based
# stat_status above. This filter counts those separately so the Yahoo API Usage panel can surface
# them without conflating them with actual request failures (429s/exceptions).
_yf_logged_error_local = threading.local()
_yf_noise_suppress_local = threading.local()
_yf_error_filter_installed = False
_yf_error_filter_lock = threading.Lock()


class _YfErrorNoiseFilter(logging.Filter):
    """Always counts ERROR-level yfinance log records (for the API Usage tracker), then — only
    while suppress_yf_delisted_noise(True) is active on the calling thread — demotes yfinance's
    "possibly delisted" line to DEBUG. That message is yfinance's generic wording for "empty
    result", which is a known false alarm for a thinly-traded ticker's intraday fetch (see
    yahoo_engine.get_intraday's gap-tracking). suppress_yf_no_fundamentals_noise() does the same for
    its "No fundamentals data found" line. Counting must happen before demotion so the stat still
    reflects the real event even though it is not written to the log file."""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            count = getattr(_yf_logged_error_local, "count", None)
            if count is not None:
                _yf_logged_error_local.count = count + 1
            message = record.getMessage()
            if ((getattr(_yf_noise_suppress_local, "active", False) and "possibly delisted" in message)
                    or (getattr(_yf_noise_suppress_local, "no_fundamentals", False) and "No fundamentals data found" in message)):
                record.levelno = logging.DEBUG
                record.levelname = "DEBUG"
        return True


def _ensure_yf_error_filter() -> None:
    global _yf_error_filter_installed
    if _yf_error_filter_installed:
        return
    with _yf_error_filter_lock:
        if _yf_error_filter_installed:
            return
        logging.getLogger("yfinance").addFilter(_YfErrorNoiseFilter())
        _yf_error_filter_installed = True


def suppress_yf_delisted_noise(active: bool) -> None:
    """Demotes yfinance's "possibly delisted" ERROR line to DEBUG for the current thread while
    active=True. Scope this narrowly around a call site where an empty result is an expected,
    already-handled condition (e.g. yahoo_engine.get_intraday's per-ticker gap tracking) — it
    must not be left active around a call where "possibly delisted" could mean a real delisting
    worth seeing in the log (e.g. the nightly historical/fundamentals fetch)."""
    _yf_noise_suppress_local.active = active


@contextmanager
def suppress_yf_no_fundamentals_noise():
    """Demotes yfinance's 404 "No fundamentals data found" ERROR line on the current thread; only for a call where it is Yahoo's normal answer for a valid ticker (one no analyst covers)."""
    _yf_noise_suppress_local.no_fundamentals = True
    try:
        yield
    finally:
        _yf_noise_suppress_local.no_fundamentals = False


class _RateLimitedError(Exception):
    """Raised on HTTP 429; bypasses IPv6-fault handling and transient-retry logic."""


YF_STATE = ("_session", "_crumb", "_cookie", "_cookie_strategy", "_logged_in")


def yfinance_state():
    """yfinance's process-wide object, which holds the session, cookie and crumb of every Yahoo call."""
    from yfinance.data import YfData
    return YfData()


@contextmanager
def yfinance_switched_to(session: cffi_requests.Session, crumb_state: dict):
    """Lets yfinance use a signed-in session and puts the signed-out state back whatever happens; `crumb_state` keeps the sign-in's own crumb between calls. The caller holds the Yahoo lock."""
    data = yfinance_state()
    before = {name: getattr(data, name) for name in YF_STATE}
    data.cache_get.cache_clear()
    for name, value in {"_session": session, "_crumb": None, "_cookie": True, "_cookie_strategy": "basic", "_logged_in": True, **crumb_state}.items():
        setattr(data, name, value)
    # yfinance keeps one cookie on disk for every session: the account's must neither be written there nor replaced by it.
    data._save_cookie_curlCffi = data._load_cookie_curlCffi = lambda: False
    try:
        yield
    finally:
        del data._save_cookie_curlCffi, data._load_cookie_curlCffi
        crumb_state.update({name: getattr(data, name) for name in ("_crumb", "_cookie_strategy")})
        for name, value in before.items():
            setattr(data, name, value)
        data.cache_get.cache_clear()


def _clear_yfinance_crumb() -> None:
    # YfData singleton binds crumb to old session cookies; clear it so the next fetch re-authenticates.
    # A 429 on the crumb request itself lands here on the thread that already holds _cookie_lock, a
    # non-reentrant Lock, so waiting for it would deadlock that thread and every Yahoo caller behind it.
    try:
        from yfinance.data import YfData
        for inst in YfData._instances.values():
            if not inst._cookie_lock.acquire(blocking=False):
                logger.debug("yfinance crumb cache left as is: its lock is held (a crumb fetch is in progress).")
                continue
            try:
                inst._crumb = None
                inst._cookie = None
            finally:
                inst._cookie_lock.release()
        logger.debug("Cleared yfinance crumb cache after session change.")
    except Exception as e:
        logger.debug("Could not clear yfinance crumb cache: %s", e)


def wait_for_yahoo_rate_limit_reset(timeout: float = 65.0) -> None:
    """Block until the global Yahoo 429 cooldown has passed. Returns immediately when not rate-limited."""
    GATE.wait_ready(timeout=timeout)


def yahoo_rate_limited() -> bool:
    return GATE.cooling


def yahoo_rate_limit_trips() -> int:
    """How often the 429 breaker has tripped in this process; two readings tell a caller whether the work between them was rate-limited."""
    return GATE.trips


def yahoo_rate_limit_trips_since_ok() -> int:
    return GATE.trips_since_ok


def _raise_if_rate_limited(url: str) -> None:
    """A request already running when the breaker trips (yfinance's download workers keep sending) stops here: each further request into a limited IP only extends the block."""
    if GATE.cooling:
        raise _RateLimitedError("Yahoo rate-limit cooldown open; request not sent. URL: %s" % url)


def _enter_yahoo_rate_limit(action_context: str) -> None:
    """Trip the global 429 circuit breaker. Only the first concurrent caller does work; others return immediately."""
    if GATE.trip("HTTP 429 during '%s'" % action_context):
        _clear_yfinance_crumb()
        logger.warning(
            "Yahoo Finance HTTP 429 during '%s' — pausing all Yahoo requests for %.0fs and resetting session.",
            action_context, GATE.cooldown_seconds,
        )

def _record_transient_failure(session: cffi_requests.Session, detail: str) -> None:
    session._last_transient_error = detail
    session._transient_failures += 1


class _Faults:
    """The requests of one session that Yahoo refused or never answered: yfinance swallows both and returns an empty result, which would pass for an answer. A later answer to the same address clears its fault, because yfinance asks again with a new crumb after a refusal. Used from yfinance's worker threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._open: dict = {}
        self.count = 0

    def add(self, url: str, problem: str, network: bool = False) -> None:
        """`problem` is an HTTP status or an exception class, never exception text."""
        with self._lock:
            self.count += 1
            self._open[urlsplit(url).path] = (self.count, problem, network)

    def answered(self, url: str, status_code: int) -> None:
        if status_code >= 400 and status_code not in ABOUT_THE_REQUEST:
            self.add(url, "HTTP %d" % status_code)
        else:
            with self._lock:
                self._open.pop(urlsplit(url).path, None)

    def since(self, count: int) -> list:
        """(problem, network) of the faults after `count` that no later answer cleared, oldest first."""
        with self._lock:
            return [(problem, network) for at, problem, network in sorted(self._open.values()) if at > count]


def _patch_session_with_retries(session: cffi_requests.Session, action_context: str, timeout: int = 30) -> None:
    # Retries are not done here: this wrapper runs on yfinance's own worker threads, which cannot
    # release the lock their caller holds (AGENTS.md rule 10). It only records a retryable failure on
    # the session; yahoo_connection_boundary(raise_on_transient=True) turns that into
    # _TransientNetworkError and the caller backs off outside the lock.
    session._retry_action_context = action_context
    if "_retry_patched" in session.__dict__:
        return

    original_request = session.request
    session._transient_failures = 0
    session._faults = _Faults()

    def wrapped_request(method, url, **kwargs):
        action_context = session._retry_action_context
        kwargs.setdefault("timeout", timeout)
        _raise_if_rate_limited(url)
        try:
            response = original_request(method, url, **kwargs)
        except Exception as e:
            if isinstance(e, _RateLimitedError):
                raise
            session._faults.add(url, type(e).__name__, network=True)
            if _is_transient_error(e):
                _record_transient_failure(session, str(e))
            raise
        if response.status_code == 429:
            _enter_yahoo_rate_limit(action_context)
            raise _RateLimitedError("HTTP 429. URL: %s" % url)
        session._faults.answered(url, response.status_code)
        if response.status_code >= 500:
            _record_transient_failure(session, "HTTP %d from Yahoo Finance" % response.status_code)
            raise _TransientHTTPError(
                "HTTP %d from Yahoo Finance during '%s'. URL: %s" % (response.status_code, action_context, url)
            )
        return response

    session.request = wrapped_request
    session._retry_patched = True


def create_failover_session(ipv6_address: str, action_context: str, config: dict, defer_retry: bool = False) -> cffi_requests.Session:
    # Impersonates Chrome to bypass Yahoo TLS fingerprinting; monkey-patches request to catch IPv6 bind faults and HTTP 429s.
    # Retries are not done here (AGENTS.md rule 10): with defer_retry a retryable failure is only recorded on the
    # session and re-raised, so yahoo_connection_boundary(raise_on_transient=True) hands it to _yahoo_call, which
    # backs off outside the lock. Without it (the last attempt) a retryable IPv6 error trips the fault latch.
    session = cffi_requests.Session(impersonate="chrome", interface=ipv6_address)
    session.fallback_triggered = False
    session._transient_failures = 0
    session._faults = _Faults()
    owner = session
    original_request = session.request

    def failover_request(method, url, **kwargs):
        # nonlocal required: without it Python treats `session`/`original_request` as locals (UnboundLocalError at first read). Has bitten us twice.
        nonlocal session, original_request
        kwargs.setdefault("timeout", 30)
        max_retries = TRANSIENT_MAX_RETRIES

        for attempt in range(max_retries + 1):
            _raise_if_rate_limited(url)
            try:
                response = original_request(method, url, **kwargs)

                if response.status_code == 429:
                    _enter_yahoo_rate_limit(action_context)
                    raise _RateLimitedError("HTTP 429 on IPv6 interface. URL: %s" % url)
                owner._faults.answered(url, response.status_code)

                if response.status_code >= 500:
                    _record_transient_failure(owner, "HTTP %d from Yahoo Finance" % response.status_code)
                    raise _TransientHTTPError(
                        "HTTP %d from Yahoo Finance during '%s' on IPv6 interface. URL: %s"
                        % (response.status_code, action_context, url)
                    )

                if not getattr(session, 'fallback_triggered', False):
                    _update_ipv6_status(failing=False)

                return response

            except Exception as e:
                if isinstance(e, (_RateLimitedError, _TransientHTTPError)):
                    raise

                error_str = str(e)

                if "Session is closed" in error_str:
                    logger.warning("Closed session detected. Rebuilding IPv6 session for '%s' (%s)...", action_context, ipv6_address)
                    session = cffi_requests.Session(impersonate="chrome", interface=ipv6_address)
                    original_request = session.request
                    continue

                owner._faults.add(url, type(e).__name__, network=True)
                # If we already fell back to standard routing and it STILL failed, we are completely offline or hard-banned.
                if getattr(session, 'fallback_triggered', False):
                    raise e

                # bind errors (errno 99) are a startup race — IPv6 interface may still be in DAD; retry before hard-faulting.
                if defer_retry and _is_transient_error(e, _IPV6_BIND_ERROR_TERMS):
                    _record_transient_failure(owner, error_str)
                    raise

                error_summary = "%s: %s" % (type(e).__name__, error_str)
                detailed_trace = (
                    "Target URL: %s %s\nAttempt: %d of %d\nStack Trace:\n%s"
                    % (method, url, attempt + 1, max_retries + 1, traceback.format_exc())
                )

                logger.error("Critical IPv6 Fault during '%s': %s\n%s", action_context, error_summary, detailed_trace)
                # duplicate concurrent callers are no-ops: latch check-and-set is atomic.
                _trigger_fallback_alert(ipv6_address, action_context, error_summary, detailed_trace, config)

                # Build fresh unbound session — mutating session.interface on a live curl_cffi is undocumented and may be silently ignored by libcurl.
                logger.warning("Exhausted IPv6 recovery options. Dropping custom interface %s and reverting to OS default routing (IPv4)...", ipv6_address)
                session.fallback_triggered = True
                _clear_yfinance_crumb()
                fallback_session = cffi_requests.Session(impersonate="chrome")
                try:
                    response = fallback_session.request(method, url, **kwargs)
                    owner._faults.answered(url, response.status_code)
                    return response
                except Exception as fallback_exc:
                    owner._faults.add(url, type(fallback_exc).__name__, network=True)
                    logger.error("[TOTAL FAILURE] IPv4 fallback also failed for '%s': %s", action_context, fallback_exc)
                    raise fallback_exc
                finally:
                    fallback_session.close()

    session.request = failover_request
    return session


def _cached_plain_session(cache_key: str, factory) -> cffi_requests.Session:
    """Reuse one curl_cffi Session per interface (see _session_cache) instead of building a fresh
    one — and paying its TLS/Chrome-impersonation handshake cost — on every single call."""
    with _session_cache_lock:
        session = _session_cache.get(cache_key)
        if session is None:
            session = factory()
            _session_cache[cache_key] = session
        return session


_NO_DATA_FOR_SYMBOL = ("No Fund data found", "No upgrade/downgrade history")


def _is_symbol_fault(error: Exception) -> bool:
    """A 400, 404 or 422 and yfinance's "no data" answers are about the one symbol asked for, not about Yahoo."""
    if isinstance(error, YFTickerMissingError) or getattr(getattr(error, "response", None), "status_code", None) in ABOUT_THE_REQUEST:
        return True
    return isinstance(error, YFDataException) and any(text in str(error) for text in _NO_DATA_FOR_SYMBOL)


_last_call = threading.local()


def last_call_interrupted() -> bool:
    """Whether this thread's last Yahoo call met a network error or a rate limit, also one yfinance swallowed: its empty answer says nothing about what Yahoo has."""
    return getattr(_last_call, "interrupted", False)


def last_call_failed() -> bool:
    """last_call_interrupted(), or a request that Yahoo refused and yfinance swallowed: an empty answer is not Yahoo saying that it has nothing."""
    return last_call_interrupted() or getattr(_last_call, "refused", False)


def start_call() -> None:
    _last_call.brought_data = None


def note_answer(brought_data: bool) -> None:
    """Tells the running call whether its answer holds data; without it a call is judged by its faults alone."""
    _last_call.brought_data = brought_data


def call_brought_data() -> Optional[bool]:
    return _last_call.brought_data


@contextmanager
def yahoo_connection_boundary(action_context: str, raise_on_transient: bool = False, dataset: Optional[str] = None):
    _maybe_restore_latch()
    _ensure_yf_error_filter()
    config = load_config()
    routing = network_routing(config)
    ipv6_addr, use_ipv4, use_ipv6 = routing.ipv6_address, routing.use_ipv4, routing.use_ipv6

    interface = _select_interface(use_ipv4, use_ipv6)

    is_cached_session = False
    if interface == "ipv6" and not use_ipv4:
        # IPv6-only: use existing failover session (retains hard-fail latch + emergency IPv4 fallback)
        session = create_failover_session(ipv6_addr, action_context, config, defer_retry=raise_on_transient)
    elif interface == "ipv6":
        # Dual mode: plain IPv6 session — round-robin handles failures naturally, no failover needed
        session = _cached_plain_session(
            f"ipv6:{ipv6_addr}", lambda: cffi_requests.Session(impersonate="chrome", interface=ipv6_addr)
        )
        _patch_session_with_retries(session, action_context)
        is_cached_session = True
    else:
        session = _cached_plain_session("ipv4", lambda: cffi_requests.Session(impersonate="chrome"))
        _patch_session_with_retries(session, action_context)
        is_cached_session = True

    _last_call.interrupted = True  # until the call has ended
    start_call()
    stat_status = "success"
    uncounted = False
    trips_before = yahoo_rate_limit_trips()
    _yf_logged_error_local.count = 0
    failures_before = getattr(session, "_transient_failures", 0)
    faults = session.__dict__.get("_faults") or _Faults()
    faults_before = faults.count

    def transient_failure():
        if raise_on_transient and getattr(session, "_transient_failures", 0) > failures_before:
            return _TransientNetworkError(getattr(session, "_last_transient_error", "transient network error"))
        return None

    try:
        yield session
        if (failure := transient_failure()) is not None:
            raise failure
    except _RateLimitedError:
        stat_status = "429"
        raise
    except Exception as e:
        stat_status = "error"
        failure = None if isinstance(e, _TransientNetworkError) else transient_failure()
        # An attempt that will be rerun leaves the failure streak to the last one, so one call adds to it once.
        uncounted = isinstance(e, _TransientNetworkError) or failure is not None or _is_symbol_fault(e)
        if failure is not None:
            raise failure from e
        raise
    finally:
        if not is_cached_session:
            session.close()
        # yfinance swallows the rate-limit error of a bulk download or a history request, so a limited or refused call can leave the block without raising; an "ok" would reset GATE.trips_since_ok.
        if stat_status == "success" and (yahoo_rate_limit_trips() != trips_before or GATE.cooling):
            stat_status = "429"
        # yfinance also swallows a refused or failed request, so a call without data is a failure when one was seen, and says nothing about Yahoo when none was (a thin ticker is rightly empty). Data that did arrive counts whatever failed beside it.
        unanswered = faults.since(faults_before)
        network_failed = getattr(session, "_transient_failures", 0) != failures_before or any(network for _, network in unanswered)
        if stat_status == "success" and not call_brought_data():
            if unanswered:
                stat_status = "error"
            elif call_brought_data() is False:
                stat_status = "empty"
        _last_call.interrupted = stat_status == "429" or network_failed
        _last_call.refused = stat_status == "error"
        problem = unanswered[-1][0] if stat_status == "error" and unanswered else None
        yf_errors = _yf_logged_error_local.count
        _yf_logged_error_local.count = None
        GATE.record_call(interface, _GATE_STATUS[stat_status], dataset=dataset, action_context=action_context, lib_logged_errors=yf_errors, problem=problem, counts=not uncounted)
