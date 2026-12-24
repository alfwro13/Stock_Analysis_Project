"""Server-Sent Events of a Stock Detail live view: today's 5-minute bars first, then the Live Price Stream's ticks as they come."""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import AsyncIterator

import pandas as pd

from constants import LIVE_STREAM_PAGE_SECONDS
from data_engine import load_or_fetch_intraday_history
from markets.live_price_stream import STREAM
from time_engine import now_local, premarket_open_utc, session_window_utc, ticker_exchange_from_suffix

logger = logging.getLogger(__name__)

_CONNECT_SECONDS = 25
_KEEP_ALIVE_SECONDS = 15
BAR_SECONDS = 300
REASONS = {
    "off": "Live prices need LSE Data switched on in Settings → Data Sources.",
    "unlisted": "LSE Data does not stream this ticker.",
    "closed": "The market is closed.",
    "refused": "LSE Data is not accepting the live connection at the moment.",
    "busy": "Every live slot is in use by other open pages.",
    "views": "Too many live views are open.",
}
_DEFAULT_REASON = "The live connection could not be opened."


def event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, allow_nan=False)}\n\n"


def unavailable(reason: str) -> str:
    return event("unavailable", {"reason": REASONS.get(reason, _DEFAULT_REASON)})


def todays_bars(ticker: str) -> list:
    """[[epoch, open, high, low, close], ...] of today's session from the 5-minute chart's own store."""
    now = datetime.now(timezone.utc)
    exchange = ticker_exchange_from_suffix(ticker)
    window = session_window_utc(exchange, now)
    history = load_or_fetch_intraday_history(ticker) if window else None
    if history is None or history.empty:
        return []
    starts = premarket_open_utc(exchange, now) or window[0]
    bars = history[["Open", "High", "Low", "Close"]].dropna()
    index = pd.DatetimeIndex(bars.index)
    index = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    return [[int(stamp.timestamp()), *(float(v) for v in row)] for stamp, row in zip(index, bars.to_numpy()) if stamp >= starts]


def _bars_or_none(ticker: str) -> list:
    try:
        return todays_bars(ticker)
    except Exception as e:
        logger.warning("No 5-minute bars for the live view of %s: %s", ticker, type(e).__name__)
        return []


async def live_events(ticker: str) -> AsyncIterator[str]:
    """Lasts LIVE_STREAM_PAGE_SECONDS; the browser then reconnects and gets fresh bars."""
    company = await asyncio.to_thread(STREAM.company_of, ticker)
    if not STREAM.open_view(ticker, company):
        yield unavailable("views")
        return
    try:
        bars = await asyncio.to_thread(_bars_or_none, ticker)
        offset = now_local().utcoffset().total_seconds()
        ticks, sequence = STREAM.ticks_after(ticker, 0)
        yield event("start", {"bars": bars, "ticks": ticks, "utc_offset": offset, "bar_seconds": BAR_SECONDS})
        started = quiet_since = connecting_since = time.monotonic()
        while not STREAM.stopping and time.monotonic() - started < LIVE_STREAM_PAGE_SECONDS:
            state = STREAM.view_state(ticker)
            if state == "live":
                connecting_since = None
            elif state != "connecting":
                yield unavailable(state)
                return
            else:
                connecting_since = connecting_since or time.monotonic()
                if time.monotonic() - connecting_since > _CONNECT_SECONDS:
                    yield unavailable("timeout")
                    return
            ticks, sequence = STREAM.ticks_after(ticker, sequence)
            if ticks:
                yield event("ticks", {"ticks": ticks})
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since > _KEEP_ALIVE_SECONDS:
                yield ": keep-alive\n\n"
                quiet_since = time.monotonic()
            await asyncio.sleep(1)
    finally:
        STREAM.close_view(ticker)
