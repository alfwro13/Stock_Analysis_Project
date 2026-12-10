"""SQL accessors for the Data Sources point-in-time stores: fundamentals_snapshots, analyst_actions, insider_transactions, earnings_events."""
import hashlib
import json
from typing import Iterable

from db.database import get_connection


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _save_snapshot(conn, ticker: str, source: str, as_of_date: str, payload: dict, seen_at: str) -> bool:
    """True when a new point-in-time row was written; an unchanged payload only moves the newest row's last_seen_at."""
    digest = payload_hash(payload)
    newest = conn.execute(
        "SELECT as_of_date, payload_hash FROM fundamentals_snapshots WHERE ticker = ? AND source = ? ORDER BY as_of_date DESC LIMIT 1",
        (ticker, source),
    ).fetchone()
    if newest is not None and newest["payload_hash"] == digest:
        conn.execute(
            "UPDATE fundamentals_snapshots SET last_seen_at = ? WHERE ticker = ? AND source = ? AND as_of_date = ?",
            (seen_at, ticker, source, newest["as_of_date"]),
        )
        return False
    conn.execute(
        "INSERT INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(ticker, source, as_of_date) DO UPDATE SET payload_json = excluded.payload_json, payload_hash = excluded.payload_hash, "
        "fetched_at = excluded.fetched_at, last_seen_at = excluded.last_seen_at",
        (ticker, source, as_of_date, json.dumps(payload, sort_keys=True, separators=(",", ":")), digest, seen_at, seen_at),
    )
    return True


def _count(conn, table: str, ticker: str, source: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE ticker = ? AND source = ?", (ticker, source)).fetchone()[0]


def _upsert_rows(conn, table: str, ticker: str, source: str, sql: str, rows: Iterable[tuple]) -> int:
    """Upserts event rows (a corrected row replaces the stored one) and returns how many keys are new."""
    before = _count(conn, table, ticker, source)
    conn.executemany(sql, list(rows))
    return _count(conn, table, ticker, source) - before


_ANALYST_SQL = (
    "INSERT INTO analyst_actions (ticker, source, action_date, firm, action, rating_from, rating_to, pt_from, pt_to, first_seen_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, action_date, firm, action, source) DO UPDATE SET "
    "rating_from = excluded.rating_from, rating_to = excluded.rating_to, pt_from = excluded.pt_from, pt_to = excluded.pt_to"
)
_INSIDER_SQL = (
    "INSERT INTO insider_transactions (ticker, source, trade_date, insider, txn_type, shares, relationship, price, value, shares_after, filed_at, filing_url, first_seen_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, trade_date, insider, txn_type, shares, source) DO UPDATE SET "
    "relationship = excluded.relationship, price = excluded.price, value = excluded.value, shares_after = excluded.shares_after, "
    "filed_at = excluded.filed_at, filing_url = excluded.filing_url"
)
_EARNINGS_SQL = (
    "INSERT INTO earnings_events (ticker, source, report_date, timing, fiscal_period, fiscal_end_date, eps_est, eps_act, eps_surprise, rev_est, rev_act, currency, fetched_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, report_date, source) DO UPDATE SET "
    "timing = COALESCE(excluded.timing, earnings_events.timing), fiscal_period = excluded.fiscal_period, fiscal_end_date = excluded.fiscal_end_date, "
    "eps_est = excluded.eps_est, eps_act = excluded.eps_act, eps_surprise = excluded.eps_surprise, rev_est = excluded.rev_est, "
    "rev_act = excluded.rev_act, currency = excluded.currency, fetched_at = excluded.fetched_at"
)


def save_page(ticker: str, source: str, as_of_date: str, seen_at: str, snapshot: dict,
              analyst_rows: list[tuple], insider_rows: list[tuple], earnings_rows: list[tuple]) -> dict:
    """Writes one source page's datasets in one transaction (rows in the column order of the INSERTs above, without ticker and source); returns what was new."""
    conn = None
    try:
        conn = get_connection()
        result = {
            "snapshot": _save_snapshot(conn, ticker, source, as_of_date, snapshot, seen_at),
            "analyst_actions": _upsert_rows(conn, "analyst_actions", ticker, source, _ANALYST_SQL,
                                            ((ticker, source, *row, seen_at) for row in analyst_rows)),
            "insider_transactions": _upsert_rows(conn, "insider_transactions", ticker, source, _INSIDER_SQL,
                                                 ((ticker, source, *row, seen_at) for row in insider_rows)),
            "earnings_events": _upsert_rows(conn, "earnings_events", ticker, source, _EARNINGS_SQL,
                                            ((ticker, source, *row, seen_at) for row in earnings_rows)),
        }
        conn.commit()
        return result
    finally:
        if conn:
            conn.close()
