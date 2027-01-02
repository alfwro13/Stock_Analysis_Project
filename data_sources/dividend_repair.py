"""Keeps Yahoo's own dividend amounts where yfinance's price repair breaks their unit, and the ledger of those cases (dividend_corrections) from which the indicator rows that rested on them are recomputed once."""
import logging
import threading
from datetime import datetime, timezone
from typing import NamedTuple, Optional

import pandas as pd

from constants import PLAUSIBLE_DIVIDEND_SHARE
from db.data_sources import utc_stamp
from db.database import get_connection
from time_engine import parse_stored_utc

logger = logging.getLogger(__name__)

_REFERENCE_BARS = 10
# A close further than this from its neighbours' median is a stray in another unit, not a reference for the dividend.
_STRAY_RATIO = 1.5
# The repair's other changes stay: only an amount or an adjustment off by far more than any price move is a unit error.
_UNIT_ERROR_RATIO = 10.0

# The repair runs inside yf.download, under the Yahoo lock: cases wait here so that a busy database cannot hold up every Yahoo call.
_noted: dict[tuple[str, str], "Correction"] = {}
_noted_lock = threading.Lock()


class Correction(NamedTuple):
    ex_date: str
    amount: float
    repaired_amount: float
    repaired_share: Optional[float]


def _reference_close(close: pd.Series, position: int) -> Optional[float]:
    """The close before the ex-date, or the median of the closes around it when that close is a stray or missing."""
    earlier = close.iloc[:position].dropna().tail(_REFERENCE_BARS)
    around = pd.concat([earlier, close.iloc[position:].dropna().head(_REFERENCE_BARS)])
    if around.empty:
        return None
    median = float(around.median())
    if earlier.empty:
        return median
    last = float(earlier.iloc[-1])
    return last if 1 / _STRAY_RATIO <= last / median <= _STRAY_RATIO else median


def _off_by_unit(value: float, wanted: float) -> bool:
    return not wanted / _UNIT_ERROR_RATIO < value < wanted * _UNIT_ERROR_RATIO


def keep_plausible_dividends(yahoo: pd.DataFrame, repaired: pd.DataFrame, unit: float) -> tuple[pd.DataFrame, list[Correction]]:
    """`repaired` with Yahoo's own amount (times `unit`, the conversion yfinance applied to the prices) on every ex-date where the repair changed its unit although it is a plausible share of the price, and with earlier Adj Close values that carry it in full.

    An amount that is not plausible keeps the repair's result, and so does an ex-date whose dividend the repair removed or moved. `yahoo` holds Close and Dividends before any conversion."""
    # yfinance leaves a history with capital gains alone, and its adjustment holds them too.
    if "Capital Gains" in repaired.columns and (repaired["Capital Gains"] > 0).any():
        return repaired, []
    close = yahoo["Close"].where(yahoo["Close"] > 0)
    fixed, corrections = repaired, []
    low, high = PLAUSIBLE_DIVIDEND_SHARE
    for day in yahoo.index[yahoo["Dividends"] > 0]:
        if day not in repaired.index or not repaired.at[day, "Dividends"] > 0:
            continue
        reference = _reference_close(close, yahoo.index.get_loc(day))
        if reference is None or not low <= (share := yahoo.at[day, "Dividends"] / reference) <= high:
            continue
        amount, held_amount = float(yahoo.at[day, "Dividends"]) * unit, float(repaired.at[day, "Dividends"])
        factor = (fixed["Adj Close"] / fixed["Close"]).where(fixed["Close"] > 0)
        factor = factor.where((factor > 0) & (factor < float("inf")))
        before, after = factor[factor.index < day].dropna(), factor[factor.index >= day].dropna()
        held_share = None if before.empty or after.empty else 1.0 - float(before.iloc[-1] / after.iloc[0])
        wrong_step = held_share is not None and _off_by_unit(held_share, share)
        if not _off_by_unit(held_amount, amount) and not wrong_step:
            continue
        if fixed is repaired:
            fixed = repaired.copy()
        fixed.loc[day, "Dividends"] = amount
        if wrong_step:
            fixed.loc[fixed.index < day, "Adj Close"] *= (1.0 - share) / (1.0 - held_share)
        corrections.append(Correction(day.date().isoformat(), amount / unit, held_amount / unit, held_share))
    return fixed, corrections


def note(ticker: str, corrections: list[Correction]) -> None:
    with _noted_lock:
        for case in corrections:
            _noted[ticker, case.ex_date] = case


def record_noted() -> None:
    """Writes the noted cases; called once the download has released the Yahoo lock."""
    with _noted_lock:
        cases = list(_noted.items())
        _noted.clear()
    for ticker in dict.fromkeys(ticker for (ticker, _), _ in cases):
        record(ticker, [case for (name, _), case in cases if name == ticker])


def record(ticker: str, corrections: list[Correction]) -> None:
    """One row per ticker and ex-date, kept from the first download that showed it; a failed write only delays the recompute, because the next download shows the case again."""
    conn = None
    try:
        conn = get_connection()
        stamp = utc_stamp(datetime.now(timezone.utc))
        for case in corrections:
            added = conn.execute(
                "INSERT OR IGNORE INTO dividend_corrections (ticker, ex_date, amount, repaired_amount, repaired_share, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ticker, *case, stamp),
            ).rowcount
            if added:
                logger.info("Kept Yahoo's own dividend of %s on %s: %.6g, where the price repair had %.6g.", ticker, case.ex_date, case.amount, case.repaired_amount)
        conn.commit()
    except Exception as e:
        logger.error("The dividend corrections of %s could not be recorded: %s", ticker, e)
    finally:
        if conn:
            conn.close()


def awaiting_rebuild() -> dict[str, str]:
    """{ticker: earliest corrected ex-date, not before its first indicator row} whose stored indicator rows from that day on were computed with the wrong adjustment."""
    conn = None
    try:
        conn = get_connection()
        return {row["ticker"]: row["first_day"] for row in conn.execute(
            "SELECT ticker, MAX(MIN(ex_date), (SELECT MIN(date) FROM quant_signals q WHERE q.ticker = c.ticker)) AS first_day "
            "FROM dividend_corrections c WHERE rebuilt_at IS NULL GROUP BY ticker ORDER BY ticker") if row["first_day"]}
    finally:
        if conn:
            conn.close()


def reached_history(ticker: str, history: pd.DataFrame, written_at: Optional[float]) -> bool:
    """Whether the stored file was written after the correction and holds the corrected amounts; a later unit repair can have rescaled one together with its price."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ex_date, amount, recorded_at FROM dividend_corrections WHERE ticker = ? AND rebuilt_at IS NULL", (ticker,)).fetchall()
    finally:
        if conn:
            conn.close()
    if written_at is None or "Dividends" not in history.columns:
        return False
    if any(written_at < parse_stored_utc(row["recorded_at"]).timestamp() for row in rows):
        return False
    low, high = PLAUSIBLE_DIVIDEND_SHARE
    stored = {day.strftime("%Y-%m-%d"): (paid, paid / before if before > 0 else None)
              for day, paid, before in zip(history.index, history["Dividends"], history["Close"].shift(1))}
    for row in rows:
        paid, share = stored.get(row["ex_date"], (0, None))
        if not paid > 0 or not _off_by_unit(paid, row["amount"]):
            continue
        rescaled = not _off_by_unit(paid, row["amount"] * 100) or not _off_by_unit(paid, row["amount"] / 100)
        if not (rescaled and share is not None and low <= share <= high):
            return False
    return True


def mark_rebuilt(ticker: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute("UPDATE dividend_corrections SET rebuilt_at = ? WHERE ticker = ? AND rebuilt_at IS NULL", (utc_stamp(datetime.now(timezone.utc)), ticker))
        conn.commit()
    finally:
        if conn:
            conn.close()
