"""Per-ticker calendar-period price returns (5D/1M/6M/YTD/1Y), trailing N-session window returns and the canonical daily-close loader, derived from the parquet history every ticker already has cached; no DB, no Yahoo Finance calls of its own."""
import calendar
import logging
import math
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Dict, Optional, Tuple

import pandas as pd

from constants import DAILY_DIVIDEND_COLUMN, DIVIDEND_ADJUST_MAX_FRACTION, DIVIDEND_BOOKED_WINDOW_DAYS, MCP_WEEK_CHANGE_SESSIONS, QUANT_SCAN_MIN_BARS
from daily_history_writer import history_exchange
from data_engine import daily_history_cache_revision, load_or_fetch_daily_history
from markets.market_session_helpers import reported_session
from time_engine import exchange_had_session, exchange_local_date, is_trading_session, session_close_utc, trading_days_since
from utils import count_request_event, epoch_to_iso_date, is_synthetic_ticker, load_fundamentals_dump

logger = logging.getLogger(__name__)

PERIOD_KEYS = ("5d", "1m", "6m", "ytd", "1y")
CHANGE_PERIODS = ("1d",) + PERIOD_KEYS

_ANCHOR_CACHE_LIMIT = 512
_anchor_cache = OrderedDict()
_anchor_cache_lock = Lock()
LAGGING_PRICE_MAX_BARS = 3


def _calendar_offset(d: date, months_back: int) -> date:
    """today minus N calendar months, clamping the day to the target month's length (e.g. Mar 31 - 1mo -> Feb 28/29)."""
    total_months = d.month - 1 - months_back
    year = d.year + total_months // 12
    month = total_months % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _anchor_cutoffs(today: date) -> Dict[str, date]:
    return {
        "1m": _calendar_offset(today, 1),
        "6m": _calendar_offset(today, 6),
        "ytd": date(today.year - 1, 12, 31),
        "1y": _calendar_offset(today, 12),
    }


def _today_session_priced(exchange: str, today: date) -> bool:
    """True while today's regular session is open and after it closes, until the next local day; the price is then today's, whether or not its bar is stored yet."""
    if is_trading_session(exchange):
        return True
    return exchange_had_session(exchange, today) and datetime.now(timezone.utc) >= session_close_utc(exchange, today)


class _BatchCalendar:
    """Exchange-calendar answers shared by the tickers of one batch: they are the same for every ticker of an exchange and cost far more than the lookup they serve. Never kept beyond the batch, since they change with the clock."""

    def __init__(self):
        self.settled_closes: dict = {}
        self._answers: dict = {}

    def _answer(self, key, read):
        if key not in self._answers:
            self._answers[key] = read()
        return self._answers[key]

    def today(self, exchange: str) -> date:
        return self._answer(("today", exchange), lambda: exchange_local_date(exchange))

    def today_priced(self, exchange: str) -> bool:
        return self._answer(("priced", exchange), lambda: _today_session_priced(exchange, self.today(exchange)))

    def sessions_since(self, day: date, exchange: str) -> int:
        return self._answer(("since", exchange, day), lambda: trading_days_since(day, self.today(exchange), (exchange,)))


def _live_session_anchor(ticker: str, tail: Optional[pd.Series], sessions: int, batch: Optional[_BatchCalendar] = None) -> Optional[float]:
    """Close `sessions` sessions before today's session, for a price from today's session (open, or closed but not yet stored) when the stored bars (`tail`, ending before today's date) cover every session since that close; None otherwise, so a stale or gappy history never yields a move over another window."""
    if tail is None or len(tail) < sessions or is_synthetic_ticker(ticker) or reported_session(ticker) is not None:
        return None
    batch = batch or _BatchCalendar()
    exchange = history_exchange(ticker)
    if tail.index[-1].date() >= batch.today(exchange) or not batch.today_priced(exchange):
        return None
    if batch.sessions_since(tail.index[-sessions].date(), exchange) != sessions:
        return None
    return float(tail.iloc[-sessions])


def _anchor_closes_for_ticker(ticker: str, today: date, *, cache_only: bool = False, batch: Optional[_BatchCalendar] = None) -> Dict[str, Optional[float]]:
    batch = batch or _BatchCalendar()
    anchors: Dict[str, Optional[float]] = {key: None for key in PERIOD_KEYS}
    if is_synthetic_ticker(ticker):
        return anchors
    revision = daily_history_cache_revision(ticker, refresh_stale=cache_only, settled_closes=batch.settled_closes)
    with _anchor_cache_lock:
        for key in list(_anchor_cache):
            if _anchor_cache[key][0] != today:
                del _anchor_cache[key]
        cached = _anchor_cache.pop(ticker, None)
        if revision is not None and cached is not None and cached[:2] == (today, revision):
            _anchor_cache[ticker] = cached
            count_request_event("anchor_hit")
            return _with_live_week_anchor(ticker, dict(cached[2]), cached[3], batch)
    count_request_event("anchor_miss")
    # cache_only: the revision call above already queued the refresh for a missing or stale file.
    df = load_or_fetch_daily_history(ticker, read_only=True, columns=["Close"]) if cache_only else load_or_fetch_daily_history(ticker, columns=["Close"])
    if df is None or df.empty:
        return anchors

    close = df["Close"]
    tail = normalized_close(close, MCP_WEEK_CHANGE_SESSIONS)
    if len(close) >= 6:
        anchors["5d"] = float(close.iloc[-6])

    dates = close.index.date
    for key, cutoff in _anchor_cutoffs(today).items():
        matching = close[dates <= cutoff]
        if not matching.empty:
            anchors[key] = float(matching.iloc[-1])

    if revision is not None and daily_history_cache_revision(ticker) == revision:
        with _anchor_cache_lock:
            _anchor_cache[ticker] = (today, revision, dict(anchors), tail)
            _anchor_cache.move_to_end(ticker)
            while len(_anchor_cache) > _ANCHOR_CACHE_LIMIT:
                _anchor_cache.popitem(last=False)
    return _with_live_week_anchor(ticker, anchors, tail, batch)


def _with_live_week_anchor(ticker: str, anchors: Dict[str, Optional[float]], tail: Optional[pd.Series], batch: _BatchCalendar) -> Dict[str, Optional[float]]:
    """From today's open until its bar is stored, the 5-session anchor is the close 5 bars back (the 6th bar back would make the live price a 6-session move); applied after the cache so an open or close never needs a cache refill."""
    live = _live_session_anchor(ticker, tail, MCP_WEEK_CHANGE_SESSIONS, batch)
    if live is not None:
        anchors["5d"] = live
    return anchors


def get_period_anchor_closes(tickers: list, *, cache_only: bool = False) -> Dict[str, Dict[str, Optional[float]]]:
    """Batch-once-then-enrich (mirrors accounts_engine.current_price_map); returns each period's reference CLOSE (not a %) so callers can combine it with the live price at render/recompute time."""
    today = datetime.now(timezone.utc).date()
    batch = _BatchCalendar()
    result: Dict[str, Dict[str, Optional[float]]] = {}
    for ticker in tickers:
        try:
            result[ticker] = _anchor_closes_for_ticker(ticker, today, cache_only=cache_only, batch=batch)
        except Exception as e:
            logger.error("Failed to compute period anchor closes for %s: %s", ticker, e)
            result[ticker] = {key: None for key in PERIOD_KEYS}
    return result


def pct_from_anchor(current_price: Optional[float], anchor_close: Optional[float]) -> Optional[float]:
    if current_price is None or anchor_close is None or anchor_close == 0:
        return None
    return (current_price - anchor_close) / anchor_close * 100


def session_window_returns(
    closes: pd.DataFrame, sessions: int, *, calendar_quorum: float = 0.5, min_coverage: float = 0.9,
) -> Optional[Tuple[pd.Timestamp, pd.Timestamp, pd.Series]]:
    """Cumulative return of each column over the last `sessions` sessions of the group's own calendar, where a calendar date is one on which at least `calendar_quorum` of the columns have a close (so a date only a few members traded never becomes the as-of date). A column is dropped unless it has both window endpoints and at least `min_coverage` of the window's closes. Returns (start, as_of, returns) or None when the calendar is too short."""
    positive = closes.where(closes > 0)
    calendar = positive.index[positive.notna().mean(axis=1) >= calendar_quorum]
    if len(calendar) < sessions + 1:
        return None
    window = positive.reindex(calendar[-(sessions + 1):])
    keep = window.notna().mean() >= min_coverage
    keep &= window.iloc[0].notna() & window.iloc[-1].notna()
    kept = window.loc[:, keep]
    returns = kept.iloc[-1] / kept.iloc[0] - 1
    return window.index[0], window.index[-1], returns


def normalized_close(close: pd.Series, tail: Optional[int] = None) -> Optional[pd.Series]:
    """Daily closes with NaNs dropped, a tz-naive midnight index, last-wins de-duplication and ascending order, then trimmed to the last `tail` rows; None when nothing remains."""
    close = close.dropna()
    if close.empty:
        return None
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()
    close = close[~close.index.duplicated(keep="last")].sort_index()
    return close.tail(tail) if tail else close


def load_daily_close(ticker: str, *, cache_only: bool = False, read_only: bool = False, tail: Optional[int] = None) -> Optional[pd.Series]:
    """The one daily-close loader over data/historical (a missing parquet is fetched unless cache_only; read_only never fetches or queues a refresh)."""
    df = load_or_fetch_daily_history(ticker, cache_only=cache_only, read_only=read_only)
    if df is None or "Close" not in df.columns:
        return None
    return normalized_close(df["Close"], tail)


def short_history_tickers(tickers: list, min_bars: int = QUANT_SCAN_MIN_BARS) -> set:
    """Tickers whose stored daily history has fewer than `min_bars` bars (a recent listing; the Quant Scan's minimum by default); a ticker with no stored history is not one."""
    short = set()
    for ticker in tickers:
        df = load_or_fetch_daily_history(ticker, cache_only=True, read_only=True, columns=["Close"])
        if df is not None and len(df) < min_bars:
            short.add(ticker)
    return short


def previous_settled_close(ticker: str, live_date: date) -> Optional[float]:
    """Last stored daily close dated before `live_date`, so the live session's own still-forming bar is never the reference; None when no such bar exists."""
    close = load_daily_close(ticker, read_only=True, tail=3)
    if close is None:
        return None
    earlier = close[close.index.date < live_date]
    if earlier.empty:
        return None
    return float(earlier.iloc[-1])


def _settled_change(close: Optional[pd.Series], price: float, sessions: int) -> Optional[Tuple[float, float]]:
    if close is None or len(close) < sessions + 1 or not math.isclose(float(close.iloc[-1]), price, rel_tol=1e-4):
        return None
    previous = float(close.iloc[-sessions - 1])
    if previous <= 0:
        return None
    change = float(close.iloc[-1]) - previous
    return round(change, 6), round(change / previous * 100, 6)


def last_session_change(ticker: str, price: float, sessions: int = 1) -> Optional[Tuple[float, float]]:
    """(change per share, change %) between the last stored daily close and the one `sessions` bars earlier, only when the last stored close is `price`; None otherwise, so a price from another source never gets a change measured against a different bar."""
    return _settled_change(load_daily_close(ticker, read_only=True, tail=sessions + 1), price, sessions)


def session_window_change_pct(ticker: str, price: float, sessions: int = MCP_WEEK_CHANGE_SESSIONS, previous_close: Optional[float] = None) -> Optional[Tuple[float, bool]]:
    """(change %, is_live) over `sessions` sessions: the settled move when stored history ends at `price` (is_live False), else the move from the close `sessions` sessions before today's session while today's session is open or closed but not yet stored (is_live True: the price is not a stored close), else the settled move ending at the stored bar `price` equals among the newest LAGGING_PRICE_MAX_BARS bars before the last (is_live False: a fund NAV reaches the stored history at the nightly write before the Market Pulse catches up), else the live move when today's stored bar is not at `price` (is_live True: the first nightly write after the close can store a close the Market Pulse has not reached), else the move from the close `sessions` sessions before the quote's session when `previous_close` (the quote's own previous close) is the last stored close (is_live True: a fund NAV reaches the Market Pulse one session before its bar is stored), else the move from the close `sessions` sessions before the last stored bar when `previous_close` is the close before it (is_live True: a nightly write can store a provisional bar for the quote's own session that differs from its official close); None otherwise."""
    close = load_daily_close(ticker, read_only=True, tail=sessions + 1 + LAGGING_PRICE_MAX_BARS)
    settled = _settled_change(None if close is None else close.tail(sessions + 1), price, sessions)
    if settled is not None:
        return settled[1], False
    anchor = _live_session_anchor(ticker, None if close is None else close.tail(sessions), sessions)
    if anchor is not None and anchor > 0:
        return round(pct_from_anchor(price, anchor), 6), True
    for lag in range(1, LAGGING_PRICE_MAX_BARS + 1):
        if close is None or len(close) <= lag:
            break
        lagged = _settled_change(close.iloc[:-lag], price, sessions)
        if lagged is not None:
            return lagged[1], False
    if close is not None and len(close) > sessions and close.index[-1].date() == exchange_local_date(history_exchange(ticker)):
        anchor = _live_session_anchor(ticker, close.iloc[:-1].tail(sessions), sessions)
        if anchor is not None and anchor > 0:
            return round(pct_from_anchor(price, anchor), 6), True
    if previous_close is not None and close is not None and len(close) >= sessions and math.isclose(float(close.iloc[-1]), previous_close, rel_tol=1e-4):
        anchor = float(close.iloc[-sessions])
        if anchor > 0:
            return round(pct_from_anchor(price, anchor), 6), True
    if previous_close is not None and close is not None and len(close) > sessions and math.isclose(float(close.iloc[-2]), previous_close, rel_tol=1e-4):
        anchor = float(close.iloc[-sessions - 1])
        if anchor > 0:
            return round(pct_from_anchor(price, anchor), 6), True
    return None


def pending_dividend_adjustment(ticker: str, history: pd.DataFrame, through: date) -> Optional[Tuple[pd.Timestamp, float]]:
    """(ex-date, factor) for the latest dividend that went ex on or before `through` but that Yahoo has not yet folded into `history`'s earlier closes, so a reader can apply the same factor Yahoo applies later; None when nothing is pending or it cannot be told."""
    try:
        info = load_fundamentals_dump(ticker)
    except (OSError, ValueError):
        logger.warning("Unreadable fundamentals dump for %s; no dividend correction applied.", ticker)
        return None
    if not info or history.empty:
        return None
    ex_iso = epoch_to_iso_date(info.get("exDividendDate")) or epoch_to_iso_date(info.get("lastDividendDate"))
    amount = info.get("lastDividendValue")
    if ex_iso is None or not isinstance(amount, (int, float)) or not amount > 0:
        return None
    ex_date = date.fromisoformat(ex_iso)
    if ex_date > through:
        return None
    index = pd.DatetimeIndex(history.index).tz_localize(None).normalize()
    ex_ts = pd.Timestamp(ex_date)
    before = history["Close"][index < ex_ts].dropna()
    if before.empty:
        return None
    if (index >= ex_ts).any():
        if DAILY_DIVIDEND_COLUMN not in history.columns:
            return None
        window = (index >= ex_ts - timedelta(days=DIVIDEND_BOOKED_WINDOW_DAYS)) & (index <= ex_ts + timedelta(days=DIVIDEND_BOOKED_WINDOW_DAYS))
        stored = history[DAILY_DIVIDEND_COLUMN][window & (index >= ex_ts)]
        if stored.isna().any() or (history[DAILY_DIVIDEND_COLUMN][window] > 0).any():
            return None
    if info.get("currency") in ("GBp", "GBX"):
        amount *= 100.0
    fraction = amount / float(before.iloc[-1])
    if fraction >= DIVIDEND_ADJUST_MAX_FRACTION:
        logger.debug("Dividend of %s for %s is %.1f%% of its previous close; not applied.", amount, ticker, fraction * 100)
        return None
    return ex_ts, 1.0 - fraction


def dividend_adjusted(frame: pd.DataFrame, adjustment: Optional[Tuple[pd.Timestamp, float]]) -> pd.DataFrame:
    """`frame` with the Open/High/Low/Close of bars before the ex-date scaled by the factor from pending_dividend_adjustment(); unchanged when there is none."""
    if adjustment is None:
        return frame
    ex_ts, factor = adjustment
    frame = frame.copy()
    rows = pd.DatetimeIndex(frame.index).tz_localize(None).normalize() < ex_ts
    columns = [c for c in ("Open", "High", "Low", "Close") if c in frame.columns]
    frame.loc[rows, columns] = frame.loc[rows, columns] * factor
    return frame
