"""Evidence logged on SQLITE_IOERR_SHORT_READ. It never opens the database, -wal or -shm files: closing any descriptor of such a file drops this process's POSIX locks on it."""
import glob
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from constants import DB_IO_DIAGNOSTIC_INTERVAL_SECONDS

logger = logging.getLogger(__name__)

_PREFIX = "SQLite short read:"
_lock = threading.Lock()
_last_dump = None
_report_next_open = False


def dump_short_read(statement: str, describe_open_writes: Callable[[], str], live_connections: int, wal_held: bool = False) -> None:
    """Logs the state of the WAL files and of the processes holding them, at most once per interval; never raises."""
    global _last_dump, _report_next_open
    try:
        with _lock:
            now = time.monotonic()
            if _last_dump is not None and now - _last_dump < DB_IO_DIAGNOSTIC_INTERVAL_SECONDS:
                return
            _last_dump = now
        _log("pid=%d thread=%s live_connections=%d wal_held=%s statement: %s", os.getpid(), threading.current_thread().name,
             live_connections, wal_held, " ".join(statement.split())[:200])
        _section(lambda: _log("open write transactions: %s", describe_open_writes()))
        paths = _database_paths()
        inodes = _log_files(paths)
        pids = [os.getpid()]
        _section(lambda: pids.extend(_child_pids()))
        _log("child processes: %s", ", ".join(str(pid) for pid in pids[1:]) or "none found")
        for pid in pids:
            _section(lambda: inodes.update(_log_descriptors(pid, paths)))
            _section(lambda: _log_maps(pid, paths))
        _section(lambda: _log_locks(inodes))
        with _lock:
            _report_next_open = True
    except Exception as e:
        logger.warning("%s diagnostics failed: %s", _PREFIX, type(e).__name__)


def after_successful_open() -> None:
    """Logs the files and descriptors once more on the first successful open after a dump; never raises."""
    global _report_next_open
    if not _report_next_open:
        return
    try:
        with _lock:
            if not _report_next_open:
                return
            _report_next_open = False
        _log("first successful open after the dump, pid=%d", os.getpid())
        paths = _database_paths()
        _log_files(paths)
        pids = [os.getpid()]
        _section(lambda: pids.extend(_child_pids()))
        for pid in pids:
            _section(lambda: _log_descriptors(pid, paths))
    except Exception as e:
        logger.warning("%s diagnostics failed: %s", _PREFIX, type(e).__name__)


def _log(message: str, *args) -> None:
    logger.warning(_PREFIX + " " + message, *args)


def _section(run: Callable[[], None]) -> None:
    try:
        run()
    except Exception as e:
        _log("section unavailable: %s", type(e).__name__)


def _database_paths() -> tuple:
    from db import database

    path = os.path.realpath(database.DB_PATH)
    return path, path + "-wal", path + "-shm"


def _describe_stat(stat: os.stat_result) -> str:
    modified = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="milliseconds")
    return f"inode={stat.st_ino} size={stat.st_size} mtime={modified}"


def _log_files(paths: tuple) -> set:
    inodes = set()
    for path in paths:
        try:
            stat = os.stat(path)
        except OSError as e:
            _log("file %s: %s", os.path.basename(path), type(e).__name__)
            continue
        inodes.add(stat.st_ino)
        _log("file %s: %s", os.path.basename(path), _describe_stat(stat))
    return inodes


def _child_pids() -> list:
    children = []
    for stat_path in glob.glob("/proc/[0-9]*/stat"):
        try:
            with open(stat_path, encoding="utf-8", errors="replace") as handle:
                # The command name in parentheses may itself hold spaces and parentheses.
                parent = int(handle.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if parent == os.getpid():
            children.append(int(stat_path.split("/")[2]))
    return children


def _log_descriptors(pid: int, paths: tuple) -> set:
    inodes = set()
    for name in os.listdir(f"/proc/{pid}/fd"):
        descriptor = f"/proc/{pid}/fd/{name}"
        try:
            target = os.readlink(descriptor)
            if target.removesuffix(" (deleted)") not in paths:
                continue
            stat = os.stat(descriptor)
        except OSError:
            continue
        inodes.add(stat.st_ino)
        _log("pid %d fd %s -> %s: %s", pid, name, target, _describe_stat(stat))
    return inodes


def _log_maps(pid: int, paths: tuple) -> None:
    with open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            fields = line.rstrip("\n").split(None, 5)
            if len(fields) == 6 and fields[5].removesuffix(" (deleted)") in paths:
                _log("pid %d map %s", pid, " ".join(fields))


def _log_locks(inodes: set) -> None:
    wanted = {str(inode) for inode in inodes}
    with open("/proc/locks", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if any(field.count(":") == 2 and field.rpartition(":")[2] in wanted for field in line.split()):
                _log("lock %s", " ".join(line.split()))
