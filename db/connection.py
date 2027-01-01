import contextlib
import gc
import logging
import os
import random
import sqlite3
import sys
import threading
import time
import weakref
from typing import Callable, Optional

from constants import (
    DB_DEFERRED_WRITE_QUEUE_MAX, DB_DEFERRED_WRITE_RETRY_SECONDS, DB_SWAP_DRAIN_TIMEOUT_SECONDS,
    DB_SWAP_GATE_WAIT_SECONDS, DB_WAL_SIZE_LIMIT_BYTES, DB_WRITE_HOLD_WARN_SECONDS,
)
from db import io_diagnostics

logger = logging.getLogger(__name__)

_LOCK_RETRY_ATTEMPTS = 3
_LOCK_RETRY_BASE_DELAY = 0.5
_OPEN_RETRY_DELAYS = (0.5, 1.0, 2.0)

_open_writes: dict = {}
_open_writes_lock = threading.Lock()

_swap_gate = threading.Condition()
_swap_gate_closed = False
_live_connections = 0

_wal_holder: Optional[sqlite3.Connection] = None
_wal_holder_files: Optional[tuple] = None
_wal_holder_lock = threading.Lock()


class DatabaseSwapInProgress(sqlite3.OperationalError):
    pass


class DatabaseInUse(Exception):
    pass


def _claim_connection_slot() -> None:
    global _live_connections
    deadline = time.monotonic() + DB_SWAP_GATE_WAIT_SECONDS
    with _swap_gate:
        while _swap_gate_closed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DatabaseSwapInProgress("The database is being replaced by a backup restore. Try again in a moment.")
            _swap_gate.wait(remaining)
        _live_connections += 1


def _release_connection_slot() -> None:
    global _live_connections
    with _swap_gate:
        _live_connections -= 1
        _swap_gate.notify_all()


@contextlib.contextmanager
def database_swap_gate(drain_timeout: float = DB_SWAP_DRAIN_TIMEOUT_SECONDS):
    """Holds new get_connection() calls and waits for the open ones to close, so the database file can be replaced with no connection spanning the swap; raises DatabaseInUse (nothing held) when connections stay open."""
    global _swap_gate_closed
    with _swap_gate:
        _swap_gate_closed = True
    try:
        gc.collect()
        deadline = time.monotonic() + drain_timeout
        with _swap_gate:
            while _live_connections > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DatabaseInUse(f"{_live_connections} database connection(s) are still open.")
                _swap_gate.wait(remaining)
        release_wal_holder()
        yield
    finally:
        with _swap_gate:
            _swap_gate_closed = False
            _swap_gate.notify_all()


def configure_live_connection(conn: sqlite3.Connection) -> None:
    """For every connection to the live database, before its first statement: closing the last one leaves -wal and -shm in place (Python 3.12+), so they are never recreated under another process, and a grown -wal is cut back to the size limit."""
    if hasattr(conn, "setconfig"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.execute(f"PRAGMA journal_size_limit={DB_WAL_SIZE_LIMIT_BYTES}").close()


def _database_files(path) -> tuple:
    """Path and identity of the database, -wal and -shm files; it never opens them, because closing a descriptor would drop this process's SQLite locks."""
    files = [str(path)]
    for suffix in ("", "-wal", "-shm"):
        try:
            stat = os.stat(files[0] + suffix)
            files.append((stat.st_dev, stat.st_ino))
        except FileNotFoundError:
            files.append(None)
    return tuple(files)


def release_stale_wal_holder(path) -> None:
    """A held connection whose files were deleted or replaced shares its old -shm with every new connection of this process, which then fails until the holder is closed."""
    if _wal_holder is not None and _wal_holder_files != _database_files(path):
        release_wal_holder()


def hold_wal_open(path) -> None:
    """Keeps one idle connection to the live database for the life of the process: with none open, the next connection replays the whole -wal file, which stays on disk, before its first read. The caller holds a connection slot, so the swap gate cannot be past its drain. A failure is logged only, since the caller's own connection works."""
    global _wal_holder, _wal_holder_files
    with _wal_holder_lock:
        if _wal_holder is not None:
            return
        holder = None
        try:
            holder = sqlite3.connect(path, timeout=20.0, check_same_thread=False)
            configure_live_connection(holder)
            # The read opens the -wal; the cursor is closed at once, so the idle connection keeps no snapshot that would block a checkpoint.
            holder.execute("SELECT 1 FROM sqlite_master LIMIT 1").close()
            files = _database_files(path)
        except (sqlite3.Error, OSError) as e:
            logger.warning("Could not keep a connection to the database open: %s", e)
            _dump_if_short_read(e, "hold_wal_open")
            if holder is not None:
                holder.close()
            return
        # Files first: release_stale_wal_holder() reads both without the lock.
        _wal_holder_files, _wal_holder = files, holder


def release_wal_holder() -> bool:
    """True when a held connection was closed."""
    global _wal_holder, _wal_holder_files
    with _wal_holder_lock:
        holder, _wal_holder, _wal_holder_files = _wal_holder, None, None
    if holder is None:
        return False
    holder.close()
    return True


def _dump_if_short_read(error: BaseException, statement: str) -> None:
    if getattr(error, "sqlite_errorname", None) == "SQLITE_IOERR_SHORT_READ":
        io_diagnostics.dump_short_read(statement, _describe_open_writes, _live_connections, _wal_holder is not None)


def is_lock_error(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and "database is locked" in str(error)


def is_io_error(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and "disk I/O error" in str(error)


def can_replay_write(error: BaseException) -> bool:
    """True when a failed self-contained write certainly stored nothing, so running it again cannot store it twice. A disk I/O error from the commit itself leaves that unknown."""
    return is_lock_error(error) or (is_io_error(error) and not getattr(error, "commit_outcome_unknown", False))


_CONNECTION_MODULES = ("db.connection", "db.database")


def _caller() -> str:
    frame = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") in _CONNECTION_MODULES:
        frame = frame.f_back
    if frame is None:
        return "unknown"
    return f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_code.co_name}:{frame.f_lineno}"


def _describe_open_writes() -> str:
    now = time.monotonic()
    holders = []
    with _open_writes_lock:
        for key, entry in list(_open_writes.items()):
            if entry["conn"]() is None:
                del _open_writes[key]
            else:
                holders.append((now - entry["started"], entry))
    if not holders:
        return "none tracked (held by another process or by a connection not opened through get_connection)"
    holders.sort(key=lambda holder: -holder[0])
    return "; ".join(
        f"held {age:.1f}s by {entry['caller']} [{entry['thread']}], first statement: {entry['statement']}"
        for age, entry in holders
    )


def _report_io_error(error: BaseException, action: str, statement: str) -> None:
    if is_io_error(error):
        logger.warning("SQLite disk I/O error (%s) in %s for %s", getattr(error, "sqlite_errorname", "no extended code"), action, _caller())
        _dump_if_short_read(error, statement)


def _retry_on_locked(call, *args, **kwargs):
    # A busy_timeout expiry means the write lock was contended for the full 20s already —
    # a handful of short, jittered retries recovers from bursty multi-job pileups (several
    # scheduled jobs writing at once) without the caller having to know retry ever happened.
    for attempt in range(_LOCK_RETRY_ATTEMPTS + 1):
        try:
            return call(*args, **kwargs)
        except sqlite3.OperationalError as e:
            _report_io_error(e, call.__name__, args[0] if args else call.__name__)
            if not is_lock_error(e):
                raise
            final = attempt == _LOCK_RETRY_ATTEMPTS
            if attempt == 0 or final:
                logger.warning(
                    "SQLite write lock not obtained (wait %d of %d) for %s; open write transactions: %s",
                    attempt + 1, _LOCK_RETRY_ATTEMPTS + 1, _caller(), _describe_open_writes(),
                )
            if final:
                raise
            time.sleep(_LOCK_RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, 0.2))


def open_with_retry(open_connection: Callable[[], sqlite3.Connection]) -> sqlite3.Connection:
    """Opens a connection, trying again with a new one after a disk I/O error, or after "file is not a database" while a connection was held, which can be short-lived states of the shared WAL files. The held connection is closed first, because it can keep that state alive. Only the opening is repeated, because nothing has been read or written by then."""
    for delay in _OPEN_RETRY_DELAYS:
        held = _wal_holder is not None
        try:
            conn = open_connection()
            break
        except sqlite3.DatabaseError as e:
            # Another thread that failed on the same held connection may have closed it first.
            held = release_wal_holder() or held
            if not is_io_error(e) and not (held and getattr(e, "sqlite_errorname", None) == "SQLITE_NOTADB"):
                raise
        time.sleep(delay)
    else:
        try:
            conn = open_connection()
        except sqlite3.OperationalError as e:
            e.opening_was_retried = True
            raise
    io_diagnostics.after_successful_open()
    return conn


class _RetryingCursor(sqlite3.Cursor):
    """A read is reported and never retried: a second try could skip or repeat rows. Each way to fetch is overridden, because the built-in ones do not call each other."""
    _sql = ""

    def execute(self, sql, parameters=()):
        self._sql = sql
        result = _retry_on_locked(super().execute, sql, parameters)
        self.connection._track_write(sql)
        return result

    def executemany(self, sql, seq_of_parameters):
        self._sql = sql
        result = _retry_on_locked(super().executemany, sql, seq_of_parameters)
        self.connection._track_write(sql)
        return result

    def fetchone(self):
        try:
            return super().fetchone()
        except sqlite3.OperationalError as e:
            _report_io_error(e, "fetchone", self._sql)
            raise

    def fetchmany(self, *args, **kwargs):
        try:
            return super().fetchmany(*args, **kwargs)
        except sqlite3.OperationalError as e:
            _report_io_error(e, "fetchmany", self._sql)
            raise

    def fetchall(self):
        try:
            return super().fetchall()
        except sqlite3.OperationalError as e:
            _report_io_error(e, "fetchall", self._sql)
            raise

    def __next__(self):
        try:
            return super().__next__()
        except sqlite3.OperationalError as e:
            _report_io_error(e, "row iteration", self._sql)
            raise


class _RetryingConnection(sqlite3.Connection):
    _write_entry = None
    _slot = None

    def cursor(self, factory=_RetryingCursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self.cursor().executemany(sql, seq_of_parameters)

    def commit(self):
        try:
            result = _retry_on_locked(super().commit)
        except sqlite3.OperationalError as e:
            e.commit_outcome_unknown = is_io_error(e)
            raise
        self._release_write()
        return result

    def rollback(self):
        try:
            return super().rollback()
        except sqlite3.OperationalError as e:
            _report_io_error(e, "rollback", "rollback")
            raise
        finally:
            self._release_write()

    def close(self):
        # An unfinished statement keeps a closed connection and its open transaction alive, so close() alone can leave the write lock held until a restart.
        try:
            if self.in_transaction:
                super().rollback()
            self._release_write()
        except sqlite3.ProgrammingError:
            pass
        except sqlite3.Error as e:
            _report_io_error(e, "rollback on close", "rollback on close")
            logger.error(
                "SQLite rollback on close failed, the write lock may stay held: %s; open write transactions: %s",
                e, _describe_open_writes(),
            )
        super().close()
        if self._slot is not None:
            self._slot()

    def _track_write(self, sql):
        if self._write_entry is None and self.in_transaction:
            self._write_entry = {
                "conn": weakref.ref(self),
                "started": time.monotonic(),
                "caller": _caller(),
                "thread": threading.current_thread().name,
                "statement": " ".join(sql.split())[:80],
            }
            with _open_writes_lock:
                _open_writes[id(self)] = self._write_entry

    def _release_write(self):
        entry, self._write_entry = self._write_entry, None
        if entry is None:
            return
        with _open_writes_lock:
            _open_writes.pop(id(self), None)
        held = time.monotonic() - entry["started"]
        if held >= DB_WRITE_HOLD_WARN_SECONDS:
            logger.warning(
                "SQLite write transaction held %.1fs by %s [%s], first statement: %s",
                held, entry["caller"], entry["thread"], entry["statement"],
            )


_deferred: list = []
_deferred_lock = threading.Lock()
_replay = threading.local()
_deferred_wake = threading.Event()
_deferred_worker: Optional[threading.Thread] = None


def replaying_deferred_write() -> bool:
    """True while a queued write is being retried; a writer of a value that a newer write may have replaced since consults it to apply its newer-wins guard."""
    return getattr(_replay, "active", False)


def write_or_defer(description: str, write: Callable[[], None], latest_key: Optional[str] = None, value_time: Optional[float] = None) -> bool:
    """Runs a self-contained write (it opens and closes its own connection); a lock or disk I/O error that survives get_connection()'s retries queues the write for a later retry instead of losing it. Other errors propagate, and so does a disk I/O error from the commit, after which the write may be stored. latest_key and value_time: see defer_write(). Returns True when written now."""
    try:
        write()
        return True
    except sqlite3.OperationalError as e:
        if not can_replay_write(e):
            raise
        defer_write(description, write, str(e), latest_key, value_time)
        return False


def _queued_latest(key: Optional[str]) -> Optional[dict]:
    return None if key is None else next((item for item in _deferred if item["latest_key"] == key), None)


def _is_older(item: dict, other: dict) -> bool:
    return item["value_time"] is not None and other["value_time"] is not None and item["value_time"] < other["value_time"]


def defer_write(description: str, write: Callable[[], None], reason: str, latest_key: Optional[str] = None, value_time: Optional[float] = None) -> None:
    """latest_key marks a write of a value that is soon measured again, of which only the newest matters: one per key waits, the later one unless its value_time is older, and a full queue gives up the longest-waiting one to take a write without a key."""
    now = time.monotonic()
    entry = {
        "description": description, "write": write, "retries": 0, "queued": now, "due": now + DB_DEFERRED_WRITE_RETRY_SECONDS[0],
        "latest_key": latest_key, "value_time": value_time,
    }
    evicted = None
    with _deferred_lock:
        waiting = _queued_latest(latest_key)
        if waiting is not None:
            if not _is_older(entry, waiting):
                # A new due time would let frequent failures postpone the retry for ever.
                waiting.update(entry, due=waiting["due"])
            return
        full = len(_deferred) >= DB_DEFERRED_WRITE_QUEUE_MAX
        if full and latest_key is None:
            evicted = min((item for item in _deferred if item["latest_key"] is not None), key=lambda item: item["queued"], default=None)
            if evicted is not None:
                _deferred.remove(evicted)
                full = False
        if not full:
            _deferred.append(entry)
    if evicted is not None:
        logger.warning("Deferred-write queue is full; gave up %s for: %s", evicted["description"], description)
    if full:
        logger.error("Deferred-write queue is full; dropped: %s", description)
        return
    logger.warning("Write deferred after '%s': %s (retry in %ds)", reason, description, DB_DEFERRED_WRITE_RETRY_SECONDS[0])
    _start_deferred_worker()


def _run_due_deferred(now: Optional[float] = None) -> Optional[float]:
    """Runs every deferred write that is due; returns the seconds until the next one is due, or None when the queue is empty."""
    now = time.monotonic() if now is None else now
    with _deferred_lock:
        due = [item for item in _deferred if item["due"] <= now]
        for item in due:
            _deferred.remove(item)
    for item in due:
        _replay.active = True
        try:
            item["write"]()
        except Exception as e:
            item["retries"] += 1
            if can_replay_write(e) and item["retries"] < len(DB_DEFERRED_WRITE_RETRY_SECONDS):
                delay = DB_DEFERRED_WRITE_RETRY_SECONDS[item["retries"]]
                item["due"] = time.monotonic() + delay
                with _deferred_lock:
                    newer = _queued_latest(item["latest_key"])
                    if newer is not None and not _is_older(newer, item):
                        continue
                    if newer is not None:
                        _deferred.remove(newer)
                    _deferred.append(item)
                logger.warning("Deferred write still blocked: %s (retry %d, next in %ds)", item["description"], item["retries"], delay)
            else:
                outcome = " (its commit failed, so it may be stored)" if getattr(e, "commit_outcome_unknown", False) else ""
                logger.error("Deferred write abandoned after %d failed retries: %s: %s%s", item["retries"], item["description"], e, outcome)
        else:
            logger.warning(
                "Deferred write completed on retry %d, %.0fs after it was queued: %s",
                item["retries"] + 1, time.monotonic() - item["queued"], item["description"],
            )
        finally:
            _replay.active = False
    with _deferred_lock:
        if not _deferred:
            return None
        return max(0.0, min(item["due"] for item in _deferred) - time.monotonic())


def _deferred_worker_loop() -> None:
    while True:
        wait = _run_due_deferred()
        _deferred_wake.wait(wait)
        _deferred_wake.clear()


def _start_deferred_worker() -> None:
    global _deferred_worker
    with _deferred_lock:
        if _deferred_worker is None or not _deferred_worker.is_alive():
            _deferred_worker = threading.Thread(target=_deferred_worker_loop, name="deferred-db-writes", daemon=True)
            _deferred_worker.start()
    _deferred_wake.set()
