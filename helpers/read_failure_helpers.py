from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

_read_failures: ContextVar[Optional[list]] = ContextVar("read_failures", default=None)


@contextmanager
def track_read_failures():
    """Collects the names of the swallowed database reads inside the block, so a cache can refuse to store an answer built from a failed read."""
    failures: list = []
    token = _read_failures.set(failures)
    try:
        yield failures
    finally:
        _read_failures.reset(token)


def note_read_failure(source: str) -> None:
    failures = _read_failures.get()
    if failures is not None:
        failures.append(source)
