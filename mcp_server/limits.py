import asyncio
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Dict, Hashable, Optional, Tuple

from constants import (
    MCP_AUTH_FAILURE_WINDOW_SECONDS, MCP_AUTH_FAILURES_MAX, MCP_AUTH_LOCKOUT_SECONDS, MCP_RATE_CALLS_PER_MINUTE,
    MCP_RATE_CONCURRENT_CALLS, MCP_RATE_WAIT_POLL_SECONDS, MCP_RATE_WAITING_CALLS, MCP_REFUSAL_LOG_SECONDS, MCP_THROTTLE_MAX_ENTRIES,
)

_MINUTE = 60
_SWEEP_SECONDS = 30
_lock = threading.Lock()
_calls: Dict[Optional[Hashable], deque] = {}
_active: Dict[Optional[Hashable], int] = {}
_admitted: Dict[Optional[Hashable], int] = {}
_queues: Dict[Optional[Hashable], deque] = {}
_failures: Dict[str, deque] = {}
_locked_until: Dict[str, float] = {}
_refusal_logged: Dict[tuple, float] = {}
_notified_until: Dict[tuple, float] = {}
_public_peer: Optional[Tuple[str, datetime]] = None
_last_sweep = 0.0


def _now() -> float:
    return time.monotonic()


def _put(mapping: dict, key, value) -> None:
    if key not in mapping and len(mapping) >= MCP_THROTTLE_MAX_ENTRIES:
        del mapping[next(iter(mapping))]
    mapping[key] = value


def _sweep_locked(now: float) -> None:
    global _last_sweep
    if now - _last_sweep < _SWEEP_SECONDS:
        return
    _last_sweep = now
    for address in [a for a, until in _locked_until.items() if until <= now]:
        del _locked_until[address]
    for address in [a for a, times in _failures.items() if not times or now - times[-1] > MCP_AUTH_FAILURE_WINDOW_SECONDS]:
        del _failures[address]
    for key in [k for k, times in _calls.items() if not _admitted.get(k) and (not times or now - times[-1] >= _MINUTE)]:
        del _calls[key]
    for scope in [s for s, logged in _refusal_logged.items() if now - logged >= MCP_REFUSAL_LOG_SECONDS]:
        del _refusal_logged[scope]
    for scope in [s for s, until in _notified_until.items() if until <= now]:
        del _notified_until[scope]


def lockout_remaining(address: str) -> int:
    with _lock:
        now = _now()
        until = _locked_until.get(address)
        if until is None:
            return 0
        if until <= now:
            del _locked_until[address]
            return 0
        return math.ceil(until - now)


def record_failure(address: str) -> bool:
    """True when this failure is the one that locks the address out."""
    with _lock:
        now = _now()
        _sweep_locked(now)
        times = _failures.get(address)
        if times is None:
            times = deque()
            _put(_failures, address, times)
        times.append(now)
        while now - times[0] > MCP_AUTH_FAILURE_WINDOW_SECONDS:
            times.popleft()
        if len(times) < MCP_AUTH_FAILURES_MAX:
            return False
        del _failures[address]
        _put(_locked_until, address, now + MCP_AUTH_LOCKOUT_SECONDS)
        return True


def _lower(counts: Dict[Optional[Hashable], int], key_id: Optional[Hashable]) -> None:
    if counts.get(key_id, 0) > 1:
        counts[key_id] -= 1
    else:
        counts.pop(key_id, None)


def admit(key_id: Optional[Hashable]) -> int:
    """0 when the call may come in, to run or to wait for its turn (counted until leave()), else the seconds to wait before trying again."""
    with _lock:
        now = _now()
        _sweep_locked(now)
        times = _calls.get(key_id)
        if times is None:
            times = deque()
            _put(_calls, key_id, times)
        while times and now - times[0] >= _MINUTE:
            times.popleft()
        if len(times) >= MCP_RATE_CALLS_PER_MINUTE:
            return max(1, math.ceil(_MINUTE - (now - times[0])))
        if _admitted.get(key_id, 0) >= MCP_RATE_CONCURRENT_CALLS + MCP_RATE_WAITING_CALLS:
            return 1
        times.append(now)
        _admitted[key_id] = _admitted.get(key_id, 0) + 1
        return 0


def leave(key_id: Optional[Hashable], *, ran: bool) -> None:
    """Ends an admitted call; one that never ran does not count toward the calls a minute."""
    with _lock:
        _lower(_admitted, key_id)
        if not ran and _calls.get(key_id):
            _calls[key_id].pop()


def take_turn(key_id: Optional[Hashable], ticket: Optional[object] = None) -> bool:
    """True when the call may run now (its slot is taken until release()); a call never passes one that waits already."""
    with _lock:
        queue = _queues.get(key_id)
        if _active.get(key_id, 0) >= MCP_RATE_CONCURRENT_CALLS or (queue and queue[0] is not ticket):
            return False
        _active[key_id] = _active.get(key_id, 0) + 1
        return True


async def wait_turn(key_id: Optional[Hashable], deadline: float, abandoned: Callable[[], bool]) -> bool:
    """Waits in arrival order for a slot until `deadline` (time.monotonic()) or until abandoned() is true. Nothing is awaited after the slot is taken, so a cancelled wait never holds one."""
    ticket = object()
    with _lock:
        _queues.setdefault(key_id, deque()).append(ticket)
    try:
        while not abandoned():
            if take_turn(key_id, ticket):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(MCP_RATE_WAIT_POLL_SECONDS)
        return False
    finally:
        with _lock:
            queue = _queues.get(key_id)
            if queue and ticket in queue:
                queue.remove(ticket)
            if not queue:
                _queues.pop(key_id, None)


def release(key_id: Optional[Hashable]) -> None:
    with _lock:
        _lower(_active, key_id)


def first_refusal(scope: tuple) -> bool:
    """True when a refusal (429, or the 403 of an address outside the allowed range) for this scope has not been audit-logged within MCP_REFUSAL_LOG_SECONDS."""
    with _lock:
        now = _now()
        logged = _refusal_logged.get(scope)
        if logged is not None and now - logged < MCP_REFUSAL_LOG_SECONDS:
            return False
        _put(_refusal_logged, scope, now)
        return True


def notify_due(scope: tuple, cooldown_seconds: int) -> bool:
    """True when no notification for this scope was sent within cooldown_seconds; counts from the send, so a new calendar day alone never re-arms it."""
    with _lock:
        now = _now()
        _sweep_locked(now)
        until = _notified_until.get(scope)
        if until is not None and until > now:
            return False
        _put(_notified_until, scope, now + cooldown_seconds)
        return True


def note_public_peer(address: str) -> None:
    global _public_peer
    with _lock:
        _public_peer = (address, datetime.now(timezone.utc))


def last_public_peer() -> Optional[Tuple[str, datetime]]:
    with _lock:
        return _public_peer


def reset() -> None:
    global _last_sweep, _public_peer
    with _lock:
        _public_peer = None
        for state in (_calls, _active, _admitted, _queues, _failures, _locked_until, _refusal_logged, _notified_until):
            state.clear()
        _last_sweep = 0.0
