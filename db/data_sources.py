import logging
import sqlite3
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Tuple

from db.database import get_connection

logger = logging.getLogger(__name__)


def utc_stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_state(source: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT * FROM data_source_state WHERE source = ?", (source,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def record_refusal(source: str, cooldown_until: str, reason: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_state (source, cooldown_until, reason, consecutive_refusals) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(source) DO UPDATE SET cooldown_until = excluded.cooldown_until, reason = excluded.reason, "
            "consecutive_refusals = consecutive_refusals + 1",
            (source, cooldown_until, reason),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def record_success(source: str, at: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_state (source, consecutive_refusals, last_success_at) VALUES (?, 0, ?) "
            "ON CONFLICT(source) DO UPDATE SET consecutive_refusals = 0, last_success_at = excluded.last_success_at",
            (source, at),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def record_call(call_time: str, source: str, interface: str, status: str, job_id: Optional[str],
                action_context: str, dataset: Optional[str], lib_logged_errors: int) -> None:
    """Counts the call in the per-day stats and appends it to the call log in one transaction; `status` is ok, rate_limited or failed."""
    date_str = call_time[:10]
    ok, limited, failed = (int(status == "ok"), int(status == "rate_limited"), int(status == "failed"))
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, lib_logged_errors) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?) "
            "ON CONFLICT(date, source, interface) DO UPDATE SET calls = calls + 1, ok = ok + excluded.ok, "
            "rate_limited = rate_limited + excluded.rate_limited, failed = failed + excluded.failed, "
            "lib_logged_errors = lib_logged_errors + excluded.lib_logged_errors",
            (date_str, source, interface, ok, limited, failed, lib_logged_errors),
        )
        conn.execute(
            "INSERT INTO data_source_call_log (call_time, date, source, interface, status, job_id, action_context, dataset, lib_logged_errors) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (call_time, date_str, source, interface, status, job_id, action_context, dataset, lib_logged_errors),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def prune_call_log(cutoff_date: str) -> int:
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute("DELETE FROM data_source_call_log WHERE date < ?", (cutoff_date,)).rowcount
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()


def provenance_sources(dataset: str, key: str) -> Dict[str, str]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT field, source FROM data_provenance WHERE dataset = ? AND key = ?", (dataset, key)).fetchall()
        return {row["field"]: row["source"] for row in rows}
    finally:
        if conn:
            conn.close()


def upsert_provenance(conn: sqlite3.Connection, dataset: str, key: str, rows: Iterable[Tuple[str, str, str, Optional[str]]]) -> None:
    """`rows` are (field, source, fetched_at, as_of); runs in the caller's transaction."""
    conn.executemany(
        "INSERT INTO data_provenance (dataset, key, field, source, fetched_at, as_of) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(dataset, key, field) DO UPDATE SET source = excluded.source, fetched_at = excluded.fetched_at, as_of = excluded.as_of",
        [(dataset, key, field, source, fetched_at, as_of) for field, source, fetched_at, as_of in rows],
    )


def delete_provenance_fields(conn: sqlite3.Connection, dataset: str, key: str, fields: Iterable[str]) -> None:
    conn.executemany("DELETE FROM data_provenance WHERE dataset = ? AND key = ? AND field = ?", [(dataset, key, f) for f in fields])


def delete_provenance_key(conn: sqlite3.Connection, dataset: str, key: str) -> None:
    conn.execute("DELETE FROM data_provenance WHERE dataset = ? AND key = ?", (dataset, key))
