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
                action_context: str, dataset: Optional[str], lib_logged_errors: int, rows: int = 0, problem: Optional[str] = None, format_changed: bool = False) -> Tuple[int, int]:
    """Counts the call in the per-day stats, the call log and the source's failure streak in one transaction; `status` is ok, empty (counted in `calls` alone), rate_limited or failed. A call adds to the streak only with a `problem` that is not a changed format (that has its own warning), and only an ok call ends it. Returns the streak before and after the call."""
    date_str = call_time[:10]
    ok, limited, failed = (int(status == "ok"), int(status == "rate_limited"), int(status == "failed"))
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, lib_logged_errors, rows) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(date, source, interface) DO UPDATE SET calls = calls + 1, ok = ok + excluded.ok, "
            "rate_limited = rate_limited + excluded.rate_limited, failed = failed + excluded.failed, "
            "lib_logged_errors = lib_logged_errors + excluded.lib_logged_errors, rows = rows + excluded.rows",
            (date_str, source, interface, ok, limited, failed, lib_logged_errors, rows),
        )
        conn.execute(
            "INSERT INTO data_source_call_log (call_time, date, source, interface, status, job_id, action_context, dataset, lib_logged_errors, rows) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (call_time, date_str, source, interface, status, job_id, action_context, dataset, lib_logged_errors, rows),
        )
        row = conn.execute("SELECT consecutive_failures FROM data_source_state WHERE source = ?", (source,)).fetchone()
        before = after = row["consecutive_failures"] if row else 0
        if problem:
            added = int(not format_changed)
            after = before + added
            conn.execute(
                "INSERT INTO data_source_state (source, consecutive_failures, last_failure_at, last_failure) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(source) DO UPDATE SET consecutive_failures = consecutive_failures + excluded.consecutive_failures, "
                "last_failure_at = excluded.last_failure_at, last_failure = excluded.last_failure",
                (source, added, call_time, problem),
            )
        elif ok and before:
            after = 0
            conn.execute("UPDATE data_source_state SET consecutive_failures = 0 WHERE source = ?", (source,))
        conn.commit()
        return before, after
    finally:
        if conn:
            conn.close()


def rows_used(source: str, date_str: str) -> int:
    """Vendor-charged rows recorded for the source on one UTC date, every interface together."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT COALESCE(SUM(rows), 0) AS used FROM data_source_call_stats WHERE source = ? AND date = ?", (source, date_str)).fetchone()
        return int(row["used"])
    finally:
        if conn:
            conn.close()


def set_auth_failed(source: str, at: Optional[str]) -> None:
    """Stamps (or clears, with None) the time the source last refused the stored key."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_state (source, auth_failed_at) VALUES (?, ?) "
            "ON CONFLICT(source) DO UPDATE SET auth_failed_at = excluded.auth_failed_at",
            (source, at),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def get_symbol(ticker: str, source: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT * FROM data_source_symbols WHERE ticker = ? AND source = ?", (ticker, source)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def redirected_symbols(source: str, tickers: Iterable[str]) -> Dict[str, str]:
    """The given tickers whose page on this source redirected, each with its `redirected_at` stamp."""
    wanted = set(tickers)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker, redirected_at FROM data_source_symbols WHERE source = ? AND redirected_at IS NOT NULL", (source,)).fetchall()
        return {row["ticker"]: row["redirected_at"] for row in rows if row["ticker"] in wanted}
    finally:
        if conn:
            conn.close()


def mark_symbol_redirected(ticker: str, source: str, stamp: str) -> None:
    """Stamps the ticker's page on this source as redirected (an `unchecked` row when none exists); status and symbol stay as they are."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_symbols (ticker, source, status, checked_at, redirected_at) VALUES (?, ?, 'unchecked', ?, ?) "
            "ON CONFLICT(ticker, source) DO UPDATE SET redirected_at = excluded.redirected_at",
            (ticker, source, stamp, stamp),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def verified_symbols(source: str, tickers: Iterable[str]) -> set:
    wanted = set(tickers)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker FROM data_source_symbols WHERE source = ? AND status = 'verified'", (source,)).fetchall()
        return {row["ticker"] for row in rows} & wanted
    finally:
        if conn:
            conn.close()


def save_symbol(ticker: str, source: str, source_symbol: Optional[str], currency: Optional[str], status: str, checked_at: str) -> None:
    """A `verified` row stamps verified_at; any other status keeps the symbol for diagnosis and is never used to fetch."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO data_source_symbols (ticker, source, source_symbol, currency, status, checked_at, verified_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(ticker, source) DO UPDATE SET source_symbol = excluded.source_symbol, currency = excluded.currency, "
            "status = excluded.status, checked_at = excluded.checked_at, verified_at = excluded.verified_at",
            (ticker, source, source_symbol, currency, status, checked_at, checked_at if status == "verified" else None),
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


def call_stats(source: str, days: int = 8) -> list:
    """Per-date call totals for one source, newest first; an empty list when the read fails, since status polls (Home Assistant `yahoo_ok`) read it."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT date,
                   SUM(calls) AS total_calls,
                   SUM(CASE WHEN interface = 'ipv4' THEN calls ELSE 0 END) AS ipv4_calls,
                   SUM(CASE WHEN interface = 'ipv6' THEN calls ELSE 0 END) AS ipv6_calls,
                   SUM(ok) AS ok,
                   SUM(rate_limited) AS rate_limited,
                   SUM(failed) AS failed,
                   SUM(lib_logged_errors) AS lib_logged_errors,
                   SUM(rows) AS rows
            FROM data_source_call_stats
            WHERE source = ?
            GROUP BY date
            ORDER BY date DESC
            LIMIT ?
        """, (source, days)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("Failed to read the %s call stats: %s", source, e)
        return []
    finally:
        if conn:
            conn.close()


def call_log(source: str, date_str: str) -> list:
    """One UTC date's call log for one source, counted per minute, job and outcome (ok, empty, rate_limited, failed)."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT substr(call_time, 1, 16) AS minute_ts, job_id, status,
                   COUNT(*) AS call_count,
                   SUM(lib_logged_errors) AS lib_logged_errors
            FROM data_source_call_log
            WHERE source = ? AND date = ?
            GROUP BY minute_ts, job_id, status
            ORDER BY minute_ts ASC
        """, (source, date_str)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def all_states() -> Dict[str, dict]:
    conn = None
    try:
        conn = get_connection()
        return {row["source"]: dict(row) for row in conn.execute("SELECT * FROM data_source_state").fetchall()}
    finally:
        if conn:
            conn.close()


def totals_since(since: datetime) -> Dict[str, dict]:
    """Every source's call totals from `since` on, read from the call log; a UTC day count would show 0 most of the day for a source whose jobs end before midnight UTC."""
    stamp = utc_stamp(since)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT source, COUNT(*) AS calls, SUM(status = 'ok') AS ok, SUM(status = 'rate_limited') AS rate_limited, "
            "SUM(status = 'failed') AS failed, SUM(rows) AS rows "
            "FROM data_source_call_log WHERE date >= ? AND call_time >= ? GROUP BY source", (stamp[:10], stamp)
        ).fetchall()
        return {row["source"]: {k: row[k] for k in ("calls", "ok", "rate_limited", "failed", "rows")} for row in rows}
    finally:
        if conn:
            conn.close()


def latch_health_alert(engine: str, source: str, kind: str, fired_at: str) -> bool:
    """Presence row in alert_state for one problem episode; True only for the caller that created it, so a second process never alerts twice."""
    conn = None
    try:
        conn = get_connection()
        created = conn.execute(
            "INSERT OR IGNORE INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?)",
            (engine, f"{source}:{kind}", fired_at, fired_at[:10]),
        ).rowcount
        conn.commit()
        return created == 1
    finally:
        if conn:
            conn.close()


def health_alerts(engine: str) -> list:
    """(source, kind) of every open problem episode."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker FROM alert_state WHERE engine = ?", (engine,)).fetchall()
        return [tuple(row["ticker"].split(":", 1)) for row in rows if ":" in row["ticker"]]
    finally:
        if conn:
            conn.close()


def clear_health_alerts(engine: str, source: str, kinds: Iterable[str]) -> int:
    """Number of episodes this call closed; 0 when another process closed them first."""
    conn = None
    try:
        conn = get_connection()
        closed = conn.executemany("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", [(engine, f"{source}:{kind}") for kind in kinds]).rowcount
        conn.commit()
        return closed
    finally:
        if conn:
            conn.close()


def open_outage(source: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT * FROM data_source_outages WHERE source = ? AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1", (source,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def declare_outage(source: str, started_at: str, declared_at: str) -> bool:
    """True only for the call that opened it. `started_at` is the source's last success; an outage that ended without one opens again."""
    conn = None
    try:
        conn = get_connection()
        opened = conn.execute(
            "INSERT INTO data_source_outages (source, started_at, declared_at) VALUES (?, ?, ?) "
            "ON CONFLICT(source, started_at) DO UPDATE SET ended_at = NULL, repaired_at = NULL, signals_rebuilt_at = NULL, good_checks = 0 WHERE ended_at IS NOT NULL",
            (source, started_at, declared_at)).rowcount
        conn.commit()
        return opened == 1
    finally:
        if conn:
            conn.close()


def update_outage(outage: dict, **fields) -> None:
    """Sets good_checks, ended_at, repaired_at or signals_rebuilt_at of one outage row, unless it ended or opened again since `outage` was read: a long repair must not mark a reopened outage as done."""
    columns = [c for c in ("good_checks", "ended_at", "repaired_at", "signals_rebuilt_at") if c in fields]
    conn = None
    try:
        conn = get_connection()
        conn.execute(f"UPDATE data_source_outages SET {', '.join(f'{c} = ?' for c in columns)} WHERE source = ? AND started_at = ? AND ended_at IS ?",
                     (*(fields[c] for c in columns), outage["source"], outage["started_at"], outage["ended_at"]))
        conn.commit()
    finally:
        if conn:
            conn.close()


def unrepaired_outages(source: str) -> list:
    """Ended outages whose stored account values still wait for their repair, oldest first."""
    return _ended_outages(source, "repaired_at")


def outages_missing_signals(source: str) -> list:
    """Ended outages whose days still lack quant_signals rows, oldest first."""
    return _ended_outages(source, "signals_rebuilt_at")


def _ended_outages(source: str, pending: str) -> list:
    conn = None
    try:
        conn = get_connection()
        return [dict(row) for row in conn.execute(f"SELECT * FROM data_source_outages WHERE source = ? AND ended_at IS NOT NULL AND {pending} IS NULL ORDER BY started_at", (source,)).fetchall()]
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


def provenance_sources_by_key(dataset: str, field: str) -> Dict[str, str]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT key, source FROM data_provenance WHERE dataset = ? AND field = ?", (dataset, field)).fetchall()
        return {row["key"]: row["source"] for row in rows}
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
