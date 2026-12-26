# GUI name: "VIX Percentile". Runs inside the Quantamental Analysis Engine; canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
from bisect import bisect_left
from typing import Any, Dict, Optional

import pandas as pd

from constants import VIX_ALERT_PERCENTILE, VIX_ALERT_SESSIONS, VIX_YEAR_SESSIONS
from data_sources.yahoo_engine import yahoo_engine
from db.database import get_connection
from helpers.percentile_helpers import expanding_percentiles, whole_percent

logger = logging.getLogger(__name__)

_FIRST_FULL_YEAR_END = "1990-12-31"
_LONGEST_MARKET_CLOSURE_DAYS = 10


def _recent_closes(ticker: str) -> Optional[pd.Series]:
    from daily_history_writer import fetch_daily_history
    from data_engine import daily_history_is_stale, load_or_fetch_daily_history

    if daily_history_is_stale(ticker):
        try:
            fetch_daily_history(ticker, force_refresh=True)
        except Exception as e:
            logger.warning("VIX Percentile: %s daily history refresh failed, using the stored bars: %s", ticker, e)
    history = load_or_fetch_daily_history(ticker, read_only=True)
    if history is None or "Close" not in history.columns:
        return None
    return _dated(history["Close"])


def _dated(close: pd.Series) -> pd.Series:
    close = close.dropna()
    close.index = [day.strftime("%Y-%m-%d") for day in close.index]
    return close


def _closes_since_1990() -> Optional[pd.Series]:
    """VIX closes on S&P 500 sessions since 1990, or None when Yahoo does not answer with the whole history."""
    frames = yahoo_engine.get_price_history(["^VIX", "^GSPC"], period="max", interval="1d", force_refresh=True)
    if "^VIX" not in frames or "^GSPC" not in frames:
        return None
    vix, sp500 = _dated(frames["^VIX"]["Close"]), _dated(frames["^GSPC"]["Close"])
    vix = vix[vix.index.isin(sp500.index)]
    return vix if len(vix) and vix.index[0] <= _FIRST_FULL_YEAR_END else None


def _has_hole(closes: pd.Series) -> bool:
    return pd.to_datetime(closes.index).to_series().diff().max() > pd.Timedelta(days=_LONGEST_MARKET_CLOSURE_DAYS)


def _year_percentile(closes: list, position: int) -> Optional[float]:
    if position < VIX_YEAR_SESSIONS:
        return None
    return bisect_left(sorted(closes[position - VIX_YEAR_SESSIONS:position]), closes[position]) / VIX_YEAR_SESSIONS


def _sp500_fell(spy: pd.Series, days: list) -> bool:
    """Whether the S&P 500 closed lower after `days` than before them; False when they are not its consecutive sessions."""
    closes = spy[:days[-1]]
    return len(closes) > VIX_ALERT_SESSIONS and list(closes.index[-VIX_ALERT_SESSIONS:]) == days and bool(closes.iloc[-1] < closes.iloc[-1 - VIX_ALERT_SESSIONS])


def update_vix_percentile() -> Dict[str, Any]:
    """Stores the VIX close of every new S&P 500 session with its percentile against all earlier days since 1990 and against the past year; returns the newest row and whether it is an alert, or {} when it cannot be worked out."""
    vix, spy = _recent_closes("^VIX"), _recent_closes("SPY")
    if vix is None or spy is None:
        logger.error("VIX Percentile: no daily history for ^VIX or SPY.")
        return {}
    # Yahoo sends ^VIX bars on days the US stock market is closed.
    vix = vix[vix.index.isin(spy.index)]
    if vix.empty:
        logger.error("VIX Percentile: ^VIX and SPY share no day.")
        return {}

    conn = None
    try:
        conn = get_connection()
        stored = {row["date"]: row["close"] for row in conn.execute("SELECT date, close FROM vix_percentiles ORDER BY date")}
    finally:
        if conn:
            conn.close()

    if not stored or next(iter(stored)) > _FIRST_FULL_YEAR_END or max(stored) < vix.index[0]:
        longest = _closes_since_1990()
        if longest is None:
            logger.error("VIX Percentile: the daily history since 1990 could not be fetched; the next run tries again.")
            return {}
        vix = pd.concat([longest[longest.index < vix.index[0]], vix])
        if _has_hole(vix):
            logger.error("VIX Percentile: the daily history since 1990 came back with a hole in it; the next run tries again.")
            return {}
        stored = {}

    newest = max(stored, default="")
    # The VIX is calculated until 16:15 New York time, after the stock market's close, so the newest stored close may not be its final one and is taken again. Older stored days never change; one that an earlier run missed is added.
    taken = {day: float(close) for day, close in vix.items() if day not in stored or day == newest}
    closes = dict(sorted((stored | taken).items()))
    days, values = list(closes), list(closes.values())
    percentiles = expanding_percentiles(values, VIX_YEAR_SESSIONS)
    rows = [(day, values[i], percentiles[i], _year_percentile(values, i)) for i, day in enumerate(days) if day in taken]

    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            "INSERT OR REPLACE INTO vix_percentiles (date, close, percentile, percentile_1y) VALUES (?, ?, ?, ?)", rows
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    last_percentiles = percentiles[-VIX_ALERT_SESSIONS:]
    alert = all(p is not None and p >= VIX_ALERT_PERCENTILE for p in last_percentiles) and _sp500_fell(spy, days[-VIX_ALERT_SESSIONS:])
    logger.info("VIX Percentile: %s days written | %s close %.2f | alert=%s", len(rows), days[-1], values[-1], alert)
    return {"date": days[-1], "close": values[-1], "percentile": percentiles[-1], "alert": alert}


def vix_snapshot() -> Optional[Dict[str, Any]]:
    """Newest stored VIX close with both percentiles (0-1) and the first day of the history they rest on; None before the first run."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT date, close, percentile, percentile_1y, (SELECT MIN(date) FROM vix_percentiles) AS history_from "
            "FROM vix_percentiles WHERE percentile IS NOT NULL ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def vix_alert_text(vix: Dict[str, Any]) -> str:
    return (
        f"VIX PERCENTILE: the VIX closed at {vix['close']:.1f} on {vix['date']}, higher than on "
        f"{whole_percent(vix['percentile'])}% of days since 1990. The last two sessions were both at {whole_percent(VIX_ALERT_PERCENTILE)}% or above, "
        f"and the S&P 500 fell over them. "
        f"The market expects unusually large swings. This is not a sell signal: it does not say which way prices go next."
    )
