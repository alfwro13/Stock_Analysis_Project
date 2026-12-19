"""Ledger of the daily bars in data/historical that a fallback source filled (daily_bar_fills): open until Yahoo has the bar, then kept with Yahoo's close as a measure of the source's accuracy."""
from datetime import datetime, timezone
from typing import Iterable, Optional

from data_sources import provenance
from data_sources.splice import FilledBar
from data_sources.types import Dataset, Fetched
from db.data_sources import utc_stamp
from db.database import get_connection

# The benchmark of every ticker's relative strength: one filled SPY bar would keep every ticker out of ML training.
NEVER_FILLED = frozenset({"SPY"})


def _now() -> str:
    return utc_stamp(datetime.now(timezone.utc))


def _rows(sql: str, params: tuple = ()) -> list:
    conn = None
    try:
        conn = get_connection()
        return conn.execute(sql, params).fetchall()
    finally:
        if conn:
            conn.close()


def open_fills(ticker: str) -> dict[str, Optional[float]]:
    """{bar_date: dividend factor the fill applied to the earlier bars} of the fills Yahoo has not replaced."""
    return {row["bar_date"]: row["dividend_factor"] for row in _rows(
        "SELECT bar_date, dividend_factor FROM daily_bar_fills WHERE ticker = ? AND replaced_at IS NULL", (ticker,))}


def first_open_days() -> dict[str, str]:
    return {row["ticker"]: row["first_day"] for row in _rows(
        "SELECT ticker, MIN(bar_date) AS first_day FROM daily_bar_fills WHERE replaced_at IS NULL GROUP BY ticker")}


def record(ticker: str, source: str, bars: Iterable[FilledBar], fetched_at: float) -> None:
    """Committed before the parquet is written: a row without a bar only keeps training off it, an unmarked fill could reach training."""
    conn = None
    try:
        conn = get_connection()
        stamp = _now()
        for bar in bars:
            conn.execute(
                "INSERT INTO daily_bar_fills (ticker, bar_date, source, close, close_ratio, volume_ratio, dividend_factor, filled_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, bar_date) DO UPDATE SET source = excluded.source, close = excluded.close, "
                "close_ratio = excluded.close_ratio, volume_ratio = excluded.volume_ratio, dividend_factor = excluded.dividend_factor, "
                "filled_at = CASE WHEN replaced_at IS NULL THEN filled_at ELSE excluded.filled_at END, replaced_at = NULL, yahoo_close = NULL, rebuilt_at = NULL",
                (ticker, bar.bar_date, source, bar.close, bar.close_ratio, bar.volume_ratio, bar.dividend_factor, stamp),
            )
            provenance.record(conn, Dataset.DAILY_BARS, f"{ticker}:{bar.bar_date}", {"bar": Fetched(value=None, source=source, fetched_at=fetched_at)})
        conn.commit()
    finally:
        if conn:
            conn.close()


def mark_replaced(ticker: str, yahoo_closes: dict[str, float]) -> None:
    """Never deferred: a late write could close a fill made meanwhile. A row that stays open is closed by Yahoo's next answer."""
    conn = None
    try:
        conn = get_connection()
        stamp = _now()
        for day, close in yahoo_closes.items():
            conn.execute(
                "UPDATE daily_bar_fills SET replaced_at = ?, yahoo_close = ? WHERE ticker = ? AND bar_date = ? AND replaced_at IS NULL",
                (stamp, close, ticker, day),
            )
            provenance.forget(conn, Dataset.DAILY_BARS, f"{ticker}:{day}")
        conn.commit()
    finally:
        if conn:
            conn.close()


def forget(conn, ticker: str, day: str) -> None:
    """For a filled bar the operator removed (Repair Data): Yahoo's bar for that day is dropped too, so nothing would ever close the row."""
    conn.execute("DELETE FROM daily_bar_fills WHERE ticker = ? AND bar_date = ?", (ticker, day))
    provenance.forget(conn, Dataset.DAILY_BARS, f"{ticker}:{day}")


def awaiting_rebuild() -> dict[str, list[str]]:
    """{ticker: replaced days} whose quant_signals rows still rest on the fill."""
    found: dict[str, list[str]] = {}
    for row in _rows("SELECT ticker, bar_date FROM daily_bar_fills WHERE replaced_at IS NOT NULL AND rebuilt_at IS NULL ORDER BY ticker, bar_date"):
        found.setdefault(row["ticker"], []).append(row["bar_date"])
    return found


def mark_rebuilt(ticker: str, days: list[str]) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            "UPDATE daily_bar_fills SET rebuilt_at = ? WHERE ticker = ? AND bar_date = ? AND replaced_at IS NOT NULL",
            [(_now(), ticker, day) for day in days],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def history_cut(ticker: str) -> Optional[str]:
    """First kept bar date (YYYY-MM-DD) of the listing break or dead quote that cut the ticker's history, or None."""
    rows = _rows("SELECT cut_before FROM daily_history_cuts WHERE ticker = ?", (ticker,))
    return rows[0]["cut_before"] if rows else None


def record_history_cut(ticker: str, cut_before: str, reason: str) -> None:
    """A cut only moves later: bars older than an earlier cut are dropped anyway, so a re-found older break must not reopen them."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO daily_history_cuts (ticker, cut_before, reason, recorded_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET cut_before = excluded.cut_before, reason = excluded.reason, recorded_at = excluded.recorded_at "
            "WHERE excluded.cut_before > daily_history_cuts.cut_before",
            (ticker, cut_before, reason, _now()),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()
