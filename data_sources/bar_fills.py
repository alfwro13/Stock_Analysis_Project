"""Ledger of the daily bars in data/historical that a fallback source filled (daily_bar_fills): open until Yahoo has the bar, then kept with Yahoo's close as a measure of the source's accuracy."""
from datetime import datetime, timezone
from typing import Iterable, Optional

import pandas as pd

from data_sources import provenance
from data_sources.splice import FilledBar, iso_days
from data_sources.types import Dataset, Fetched
from db.data_sources import utc_stamp
from db.database import get_connection

# The base of every ticker's relative strength and of the US regimes: filled only by outage_fill.fill_benchmark(), after a second source agrees, and an open fill keeps every ticker's rows from that day on out of ML training.
BENCHMARK = "SPY"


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


def benchmark_source(day: str) -> Optional[str]:
    """The fallback source of the SPY close that the US regimes of `day` rest on, or None for Yahoo's."""
    rows = _rows("SELECT source FROM daily_bar_fills WHERE ticker = ? AND bar_date = ? AND rebuilt_at IS NULL", (BENCHMARK, day))
    return rows[0]["source"] if rows else None


def benchmark_note(day: Optional[str]) -> str:
    """Text to put behind the date of a US regime reading: names the source of a filled SPY close, else empty."""
    return " (SPY price filled from Finviz during a Yahoo outage)" if day and benchmark_source(day) else ""


def with_filled_benchmark(closes: pd.Series) -> pd.Series:
    """Yahoo's SPY closes continued with the stored filled ones, on the basis of `closes`; unchanged while no fill is open."""
    from data_engine import load_or_fetch_daily_history
    from data_sources import outage

    fills = open_fills(BENCHMARK)
    stored = load_or_fetch_daily_history(BENCHMARK, read_only=True) if fills else None
    if stored is None or stored.empty:
        return closes
    if closes.empty:
        return stored["Close"].dropna()
    own = stored["Close"].dropna()
    last, newest = closes.index[-1].strftime("%Y-%m-%d"), own.index[-1].strftime("%Y-%m-%d")
    # While Yahoo is silent, its close of a filled day can only be a running price kept from before the outage.
    if newest < last or (newest == last and outage.current() is None):
        return closes
    common = closes.index.intersection(own.index[[day not in fills for day in iso_days(own.to_frame())]])
    if common.empty:
        return closes
    basis = common[-1]
    return pd.concat([closes.loc[:basis], own[own.index > basis] * (float(closes.loc[basis]) / float(own.loc[basis]))])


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


def accept_benchmark_fills() -> list[str]:
    """Closes the open SPY fills without Yahoo's close, keeping their bars, and returns their days; like replaced ones they wait for the recompute. Their provenance stays: the bar is still the fallback source's."""
    conn = None
    try:
        conn = get_connection()
        days = [row["bar_date"] for row in conn.execute("SELECT bar_date FROM daily_bar_fills WHERE ticker = ? AND replaced_at IS NULL ORDER BY bar_date", (BENCHMARK,))]
        conn.executemany("UPDATE daily_bar_fills SET replaced_at = ? WHERE ticker = ? AND bar_date = ? AND replaced_at IS NULL", [(_now(), BENCHMARK, day) for day in days])
        conn.commit()
        return days
    finally:
        if conn:
            conn.close()


def forget(conn, ticker: str, day: str) -> None:
    """For a filled bar the operator removed (Repair Data): Yahoo's bar for that day is dropped too, so nothing would ever close the row. An SPY row closes without Yahoo's close and waits for the recompute, since every ticker's rows still rest on the fill."""
    if ticker == BENCHMARK:
        conn.execute("UPDATE daily_bar_fills SET replaced_at = ? WHERE ticker = ? AND bar_date = ? AND replaced_at IS NULL", (_now(), ticker, day))
        conn.execute("DELETE FROM daily_bar_fills WHERE ticker = ? AND bar_date = ? AND rebuilt_at IS NOT NULL", (ticker, day))
    else:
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
