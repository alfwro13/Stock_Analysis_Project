import atexit
import logging
import math
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from data_sources import health
from db import data_sources as store
from db.connection import can_replay_write, is_io_error
from time_engine import parse_stored_utc

logger = logging.getLogger(__name__)

STATUSES = ("ok", "empty", "rate_limited", "failed")
QUEUE_MAX = 10000
CALL_LOG_RETENTION_DAYS = 8
PRUNE_INTERVAL_SECS = 3600.0
SUCCESS_PERSIST_INTERVAL_SECS = 300.0
STORED_COOLDOWN_REREAD_SECS = 30.0
STORE_RETRY_SECS = 1.0

_queue: "queue.Queue" = queue.Queue(maxsize=QUEUE_MAX)
_writer_started = False
_writer_init_lock = threading.Lock()
_last_prune = 0.0
_dropped = 0


class BreakerOpenError(Exception):
    """Raised instead of sending a request while the source's cooldown is open."""

    def __init__(self, source: str):
        super().__init__("%s cooldown open; request not sent" % source)
        self.source = source


class GateBusyError(Exception):
    """Raised when no concurrency slot frees up within the caller's timeout."""

    def __init__(self, source: str):
        super().__init__("%s concurrency limit reached; request not sent" % source)
        self.source = source


def _enqueue(item: tuple) -> None:
    global _dropped
    _ensure_writer()
    try:
        _queue.put_nowait(item)
    except queue.Full:
        _dropped += 1
        if _dropped % 1000 == 1:
            logger.warning("Data source stats queue is full; %d records dropped so far", _dropped)


def dropped_records() -> int:
    return _dropped


def flush(timeout: float = 10.0) -> bool:
    """Waits until the writer has stored every queued record; False when it did not finish in time."""
    deadline = time.monotonic() + timeout
    while _queue.unfinished_tasks:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _ensure_writer() -> None:
    global _writer_started
    if _writer_started:
        return
    with _writer_init_lock:
        if _writer_started:
            return
        _writer_started = True
    threading.Thread(target=_writer, name="data-source-writer", daemon=True).start()
    # A notice still being sent at exit records its call after a child job's own flush; this runs after that thread is joined.
    atexit.register(flush)


def _store(write, *args):
    """One more try, with a new connection, after a disk I/O error in a statement. An opening or a lock has had its retries in get_connection(), and repeating those would outlast flush()."""
    try:
        return write(*args)
    except sqlite3.OperationalError as e:
        if not (is_io_error(e) and can_replay_write(e)) or getattr(e, "opening_was_retried", False):
            raise
    time.sleep(STORE_RETRY_SECS)
    return write(*args)


def _writer() -> None:
    while True:
        try:
            item = _queue.get(timeout=60)
        except queue.Empty:
            continue
        try:
            kind, args = item[0], item[1:]
            if kind == "call":
                before, after = _store(store.record_call, *args)
                _, source, _, status, _, _, dataset, _, _, problem, format_changed = args
                health.call_stored(source, status, dataset, before, after, problem, format_changed)
                _maybe_prune_call_log()
            elif kind == "refusal":
                _store(store.record_refusal, *args)
            elif kind == "success":
                _store(store.record_success, *args)
        except Exception as e:
            logger.warning("Data source writer error: %s", e)
        finally:
            _queue.task_done()


def _maybe_prune_call_log() -> None:
    global _last_prune
    now = time.time()
    if now - _last_prune < PRUNE_INTERVAL_SECS:
        return
    _last_prune = now
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CALL_LOG_RETENTION_DAYS)).strftime("%Y-%m-%d")
    try:
        store.prune_call_log(cutoff)
    except Exception as e:
        logger.warning("Could not prune data source call log: %s", e)


class ProviderGate:
    """Pacing, a timed circuit breaker and call accounting for one data source; callers never sleep under a lock the web threads need."""

    def __init__(self, source: str, *, cooldown_seconds: float, min_interval_seconds: float = 0.0, persist_cooldown: bool = False):
        self.source = source
        self.cooldown_seconds = cooldown_seconds
        self.min_interval_seconds = min_interval_seconds
        self.persist_cooldown = persist_cooldown
        self._ready = threading.Event()
        self._ready.set()
        self._trip_lock = threading.Lock()
        self._trips = 0
        self._trips_since_ok = 0
        self._pace_lock = threading.Lock()
        self._next_slot = 0.0
        self._has_refusals = False
        self._last_success_persist: Optional[float] = None
        self._loaded = not persist_cooldown
        self._last_reread = 0.0
        self._load_lock = threading.Lock()
        self._slots = threading.Condition()
        self._in_flight = 0

    def _ensure_loaded(self) -> None:
        """Reads the stored cooldown on first use, not at construction: module-level gates are built at import, before init_db() has run. While the breaker is closed it reads again every STORED_COOLDOWN_REREAD_SECS, so a cooldown another process (the Data Source Collector child) started is honoured here too."""
        if not self._loaded:
            with self._load_lock:
                if not self._loaded:
                    self._loaded = True
                    self._last_reread = time.monotonic()
                    self._load_state()
                    return
        if self.persist_cooldown and self._ready.is_set() and time.monotonic() - self._last_reread >= STORED_COOLDOWN_REREAD_SECS:
            with self._load_lock:
                if time.monotonic() - self._last_reread >= STORED_COOLDOWN_REREAD_SECS:
                    self._last_reread = time.monotonic()
                    self._load_state()

    def _load_state(self) -> None:
        try:
            state = store.get_state(self.source)
        except Exception as e:
            logger.warning("Could not read the stored %s cooldown: %s", self.source, e)
            return
        if not state:
            return
        self._has_refusals = bool(state["consecutive_refusals"])
        until = parse_stored_utc(state["cooldown_until"])
        if until and until > datetime.now(timezone.utc) and self._ready.is_set():
            self._ready.clear()
            self._start_reset(until.timestamp())

    def _start_reset(self, until: float) -> None:
        ready = self._ready

        def _reset() -> None:
            while (remaining := until - time.time()) > 0:
                time.sleep(remaining)
            ready.set()
            logger.info("%s cooldown complete; resuming requests.", self.source)

        threading.Thread(target=_reset, name="gate-reset-%s" % self.source, daemon=True).start()

    @property
    def cooling(self) -> bool:
        self._ensure_loaded()
        return not self._ready.is_set()

    @property
    def trips(self) -> int:
        """How often the breaker tripped in this process; two readings tell a caller whether the work between them was limited."""
        return self._trips

    @property
    def trips_since_ok(self) -> int:
        """Trips in this process since the last successful call: a caller that retries stops when the block outlasts a few cooldowns."""
        return self._trips_since_ok

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """Blocks until the cooldown has passed; True when requests may be sent."""
        self._ensure_loaded()
        return self._ready.wait(timeout=timeout)

    def raise_if_cooling(self) -> None:
        self._ensure_loaded()
        if not self._ready.is_set():
            raise BreakerOpenError(self.source)

    def trip(self, reason: str, *, cooldown_seconds: Optional[float] = None) -> bool:
        """Opens the breaker; True only for the caller that tripped it, which alone does any follow-up work."""
        seconds = self.cooldown_seconds if cooldown_seconds is None else cooldown_seconds
        self._ensure_loaded()
        with self._trip_lock:
            if not self._ready.is_set():
                return False
            self._ready.clear()
            self._trips += 1
            self._trips_since_ok += 1
        self._has_refusals = True
        until = time.time() + seconds
        if self.persist_cooldown:
            # The store keeps whole seconds. Waiters are released at that same stored time, or the first call after the pause would re-read it as still open and be refused.
            until = math.ceil(until)
            _enqueue(("refusal", self.source, store.utc_stamp(datetime.fromtimestamp(until, timezone.utc)), reason))
        self._start_reset(until)
        return True

    def pace(self, interval: Optional[float] = None) -> None:
        """Takes the next request slot under the lock and sleeps for it with the lock released; `interval` overrides min_interval_seconds for sources whose limit is a setting."""
        spacing = self.min_interval_seconds if interval is None else interval
        if spacing <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + spacing
        if slot > now:
            time.sleep(slot - now)

    @contextmanager
    def concurrency(self, limit: int, timeout: float):
        """Holds one of `limit` in-flight slots (0 = no limit) for the request; Condition.wait releases the lock while it waits."""
        if limit <= 0:
            yield
            return
        deadline = time.monotonic() + timeout
        with self._slots:
            while self._in_flight >= limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GateBusyError(self.source)
                self._slots.wait(remaining)
            self._in_flight += 1
        try:
            yield
        finally:
            with self._slots:
                self._in_flight -= 1
                self._slots.notify()

    def record_call(self, interface: str, status: str, *, dataset: Optional[str] = None, job_id: Optional[str] = None,
                    action_context: str = "", lib_logged_errors: int = 0, rows: int = 0,
                    problem: Optional[str] = None, format_changed: bool = False, counts: bool = True) -> None:
        """A failed call adds to the source's failure streak unless `counts` is False (a fault of one symbol, or one health.py already warns about as a layout change); a rate-limited one only when a `problem` is given, since a source with a cooldown reports its refusals itself. An empty one (answered without data) is neither a success nor a failure: it leaves the streak, the last success and open warnings alone."""
        if status not in STATUSES:
            raise ValueError("status must be one of %s" % (STATUSES,))
        if job_id is None:
            from notifications.notification_engine import current_job_source
            job_id = current_job_source()
        now = datetime.now(timezone.utc)
        problem = (problem or ("request failed" if status == "failed" else None)) if counts else None
        _enqueue(("call", store.utc_stamp(now), self.source, interface, status, job_id, action_context, dataset, lib_logged_errors, rows, problem, format_changed))
        if status == "ok":
            self._trips_since_ok = 0
            health.recovered(self.source)
            if self.persist_cooldown:
                self._persist_success(now)

    def _persist_success(self, now: datetime) -> None:
        mono = time.monotonic()
        if not self._has_refusals and self._last_success_persist is not None and mono - self._last_success_persist < SUCCESS_PERSIST_INTERVAL_SECS:
            return
        self._last_success_persist = mono
        self._has_refusals = False
        _enqueue(("success", self.source, store.utc_stamp(now)))
