"""Central time utility. USER_TIMEZONE + HOME_EXCHANGE in config.json drive all tz-aware behaviour."""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional

import exchange_calendars as xcals
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_EXCHANGE_HOURS_PATH = os.path.join(os.path.dirname(__file__), "data", "exchange_hours.json")

# Hardcoded fallback used when the JSON file is absent or malformed
_BUILTIN_EXCHANGE_HOURS: dict[str, dict] = {
    "NYSE": {
        "open":           "09:30",
        "close":          "16:00",
        "tz":             "America/New_York",
        "currency":       "USD",
        "suffixes":       [],
        "premarket_open": "04:00",
    },
    "LSE": {
        "open":     "08:00",
        "close":    "16:30",
        "tz":       "Europe/London",
        "currency": "GBP",
        "suffixes": [".L"],
        "quote_delay_minutes": 15,
    },
    "XETRA": {
        "open":     "09:00",
        "close":    "17:30",
        "tz":       "Europe/Berlin",
        "currency": "EUR",
        "suffixes": [".DE", ".F"],
    },
    "TSE": {
        "open":     "09:00",
        "close":    "15:30",
        "tz":       "Asia/Tokyo",
        "currency": "JPY",
        "suffixes": [".T"],
    },
}

_FALLBACK_EXCHANGE = "NYSE"

# App exchange id -> exchange_calendars code. NSE/SZSE/Euronext deliberately share a sibling
# exchange's calendar (no distinct upstream calendar exists) since each genuinely follows the
# same trading-holiday calendar as its sibling (India NSE/BSE; PRC SSE/SZSE; harmonised
# Euronext venues since 2002).
_EXCHANGE_CALENDAR_CODES: dict[str, str] = {
    "NYSE": "XNYS", "LSE": "XLON", "XETRA": "XETR", "TSE": "XTKS", "ASX": "XASX",
    "KRX": "XKRX", "HKEX": "XHKG", "SGX": "XSES", "NSE": "XBOM", "BSE": "XBOM",
    "SSE": "XSHG", "SZSE": "XSHG", "TWSE": "XTAI", "TSX": "XTSE", "BOVESPA": "BVMF",
    "BMV": "XMEX", "Euronext": "XPAR", "SIX": "XSWX", "MIL": "XMIL", "BME": "XMAD",
    "OMXS": "XSTO", "OMXH": "XHEL", "OMXC": "XCSE", "OSE": "XOSL", "WBAG": "XWBO",
    "WSE": "XWAR", "JSE": "XJSE", "TASE": "XTAE", "Tadawul": "XSAU",
}

_registry_cache: dict | None = None
_suffix_cache: dict[str, str] | None = None


def _load_exchange_registry() -> dict[str, dict]:
    global _registry_cache
    if _registry_cache is not None:
        return _registry_cache
    try:
        with open(_EXCHANGE_HOURS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data:
            _registry_cache = data
            return _registry_cache
    except Exception as exc:
        logger.warning("exchange_hours.json load failed (%s); using built-in defaults", exc)
    _registry_cache = _BUILTIN_EXCHANGE_HOURS
    return _registry_cache


def _build_suffix_lookup() -> dict[str, str]:
    global _suffix_cache
    if _suffix_cache is not None:
        return _suffix_cache
    registry = _load_exchange_registry()
    mapping: dict[str, str] = {}
    for exchange, info in registry.items():
        for suffix in info.get("suffixes", []):
            if suffix:
                mapping[suffix.upper()] = exchange
    _suffix_cache = mapping
    return _suffix_cache


# Public: populated at module import time; re-read after reload_exchange_registry()
EXCHANGE_HOURS: dict[str, dict] = {}


def _refresh_globals() -> None:
    global EXCHANGE_HOURS, _registry_cache, _suffix_cache
    _registry_cache = None
    _suffix_cache = None
    EXCHANGE_HOURS.clear()
    EXCHANGE_HOURS.update(_load_exchange_registry())


_refresh_globals()

# Module-level suffix → exchange map (public for ml.etf_predictor_engine)
_SUFFIX_TO_EXCHANGE: dict[str, str] = _build_suffix_lookup()


def reload_exchange_registry() -> None:
    """Force a re-read of exchange_hours.json. Call after editing the file at runtime."""
    global _SUFFIX_TO_EXCHANGE
    _refresh_globals()
    _SUFFIX_TO_EXCHANGE = _build_suffix_lookup()


def _load_config() -> dict:
    from config import load_config as _lc   # lazy import avoids circular-import issues
    return _lc()


def _parse_hm(hm: str) -> dtime:
    h, m = map(int, hm.split(":"))
    return dtime(h, m)


def get_user_tz() -> ZoneInfo:
    tz_name = _load_config().get("USER_TIMEZONE", "Europe/London")
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Europe/London")


def now_local() -> datetime:
    return datetime.now(get_user_tz())


def to_local(dt: datetime) -> datetime:
    """Convert *dt* to the user's display timezone. Naive datetimes are assumed UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_user_tz())


def fmt_time(dt: datetime) -> str:
    """Format as '16:05 GMT' or '16:05 BST'."""
    return to_local(dt).strftime("%H:%M %Z")


def fmt_datetime(dt: datetime) -> str:
    """Format as '2026-06-05 16:05 GMT'."""
    return to_local(dt).strftime("%Y-%m-%d %H:%M %Z")


_STORED_UTC_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S")


def parse_stored_utc(stamp: Optional[str]) -> Optional[datetime]:
    """A stored UTC timestamp string as an aware UTC datetime; None when empty or unparseable."""
    if not stamp:
        return None
    for fmt in _STORED_UTC_FORMATS:
        try:
            return datetime.strptime(stamp, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def fmt_stored_utc(stamp: Optional[str], fallback: Optional[str] = None) -> Optional[str]:
    """Display a stored UTC timestamp string; empty gives *fallback*, an unparseable value comes back unchanged."""
    if not stamp:
        return fallback
    parsed = parse_stored_utc(stamp)
    return stamp if parsed is None else fmt_datetime(parsed)


def _match_suffix(ticker: str) -> Optional[str]:
    """Longest-matching registered ticker suffix's exchange (data/exchange_hours.json), or None."""
    suffix_map = _build_suffix_lookup()
    # Check longest matching suffix first to handle multi-part suffixes like .TWO
    for length in (4, 3, 2, 1):
        dot_pos = -(length + 1)
        if len(ticker) > length and ticker[dot_pos] == ".":
            candidate = ticker[dot_pos:].upper()
            if candidate in suffix_map:
                return suffix_map[candidate]
    return None


# Plain tickers (no recognised suffix) by trading currency
CURRENCY_EXCHANGE = {"GBp": "LSE", "GBP": "LSE", "EUR": "XETRA", "JPY": "TSE", "USD": "NYSE"}


def ticker_exchange(ticker: str, currency: str = "") -> str:
    """Infer exchange from ticker suffix (JSON registry) or currency fallback."""
    matched = _match_suffix(ticker)
    if matched:
        return matched
    if currency in CURRENCY_EXCHANGE:
        return CURRENCY_EXCHANGE[currency]
    return _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)


def ticker_exchange_from_suffix(ticker: str) -> str:
    """Exchange from ticker suffix only — never falls back to HOME_EXCHANGE; plain tickers default to NYSE."""
    return _match_suffix(ticker) or "NYSE"


def ticker_exchange_or_none(ticker: str) -> Optional[str]:
    """Exchange from a recognised ticker suffix only, incl. data/exchange_hours.json's full
    registry (KRX, SGX, TSX, etc.); None (not a guess) for an unrecognised or absent suffix — the
    caller must decide what "no match" means (skip, or treat a bare ticker as NYSE) rather than
    this function silently defaulting one way for every caller (see markets/markets_engine.py)."""
    return _match_suffix(ticker)


def exchange_tz(exchange: str) -> str:
    """Return the IANA timezone string for *exchange*, falling back to the default exchange."""
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    return info["tz"]


def localize_naive_to_utc(dt_naive: datetime, exchange: str) -> datetime:
    """Attach the exchange local timezone to a naive datetime and convert to UTC."""
    tz = ZoneInfo(exchange_tz(exchange))
    return dt_naive.replace(tzinfo=tz).astimezone(timezone.utc)


def utc_to_exchange_local(dt_utc: datetime, exchange: str) -> datetime:
    """Aware UTC datetime as the exchange's local wall-clock time (the inverse of `localize_naive_to_utc`)."""
    return dt_utc.astimezone(ZoneInfo(exchange_tz(exchange)))


def _local_today(tz: ZoneInfo):
    return datetime.now(timezone.utc).astimezone(tz).date()


def exchange_local_date(exchange: str):
    """Today's calendar date in *exchange*'s own timezone."""
    return _local_today(ZoneInfo(exchange_tz(exchange)))


def home_exchange_local_date():
    """Today's calendar date on HOME_EXCHANGE, the trading date daily history snapshots are keyed by."""
    return exchange_local_date(_load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE))


def home_exchange_day_start_utc(day) -> datetime:
    """Tz-aware UTC instant at which the calendar date *day* began on HOME_EXCHANGE, so a window of local dates can bound stored UTC timestamps."""
    return localize_naive_to_utc(datetime.combine(day, dtime.min), _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE))


def market_window_utc(
    exchange: Optional[str] = None,
    include_premarket: bool = False,
) -> tuple[dtime, dtime]:
    """Return (open_utc, close_utc) as naive UTC times for today, honouring DST and any
    early-close/half-day the exchange_calendars-backed override reports (e.g. NYSE's
    post-Thanksgiving 13:00 ET close) — falls back to the static exchange_hours.json hours when
    no calendar mapping exists for *exchange*, or today isn't a valid trading session for it."""
    if exchange is None:
        exchange = _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)

    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    tz = ZoneInfo(info["tz"])
    today = _local_today(tz)
    override = _session_window_override(exchange, today)

    if include_premarket and "premarket_open" in info:
        # exchange_calendars models no extended/premarket session, so this stays static.
        open_local = datetime.combine(today, _parse_hm(info["premarket_open"]), tzinfo=tz)
    elif override is not None:
        open_local = override[0]
    else:
        open_local = datetime.combine(today, _parse_hm(info["open"]), tzinfo=tz)

    close_local = override[1] if override is not None else datetime.combine(today, _parse_hm(info["close"]), tzinfo=tz)

    open_utc  = open_local.astimezone(timezone.utc).time().replace(tzinfo=None)
    close_utc = close_local.astimezone(timezone.utc).time().replace(tzinfo=None)
    return open_utc, close_utc


_calendar_cache: dict[str, object] = {}
_calendar_built_year: dict[str, int] = {}
_CALENDAR_YEARS_AHEAD = 2  # whole years after the current one; exchange_calendars' own default ends one year from today
_uncovered_calendar_warned: set[str] = set()
_calendar_build_lock = threading.Lock()


def _calendar_is_current(exchange: str) -> bool:
    year = datetime.now(timezone.utc).year
    return exchange in _calendar_cache and _calendar_built_year.get(exchange, year) >= year


def _build_calendar(code: str, year: int):
    try:
        return xcals.get_calendar(code, end=pd.Timestamp(year + _CALENDAR_YEARS_AHEAD + 1, 1, 31))
    except ValueError:
        return xcals.get_calendar(code)  # the library knows some exchanges' holidays only up to a set year and refuses a later end


def _get_exchange_calendar(exchange: str):
    if _calendar_is_current(exchange):
        return _calendar_cache[exchange]
    with _calendar_build_lock:
        # The XKRX build mutates a class-level Series, so concurrent builds corrupt it ("Length of values ... does not match length of index").
        if _calendar_is_current(exchange):
            return _calendar_cache[exchange]
        year = datetime.now(timezone.utc).year
        code = _EXCHANGE_CALENDAR_CODES.get(exchange)
        if code is None:
            if exchange not in _uncovered_calendar_warned:
                logger.warning(
                    "No exchange_calendars mapping for %s; holiday check disabled for it", exchange
                )
                _uncovered_calendar_warned.add(exchange)
            cal = None
        else:
            try:
                cal = _build_calendar(code, year)
            except Exception as exc:
                logger.error("Failed to build exchange_calendars calendar %s for %s: %s", code, exchange, exc)
                cal = _calendar_cache.get(exchange)  # a failed new-year rebuild keeps the calendar already in use
        _calendar_cache[exchange] = cal
        _calendar_built_year[exchange] = year
        return cal


def _calendar_covering(exchange: str, day):
    """The exchange's calendar, or None (Mon-Fri and static hours apply) when there is none or it ends before *day*: the library knows some exchanges' holidays only up to a set year."""
    calendar = _get_exchange_calendar(exchange)
    if calendar is None or pd.Timestamp(day) <= calendar.last_session:
        return calendar
    if exchange not in _uncovered_calendar_warned:
        logger.warning("The exchange_calendars calendar of %s ends on %s; its holidays are not known after that", exchange, calendar.last_session.date())
        _uncovered_calendar_warned.add(exchange)
    return None


def _session_window_override(exchange: str, local_date):
    """Today's (open, close) as tz-aware UTC Timestamps from exchange_calendars — None if no
    calendar mapping exists for *exchange*, or *local_date* isn't a valid trading session for it
    (holiday/weekend), so the caller falls back to the static exchange_hours.json hours."""
    calendar = _calendar_covering(exchange, local_date)
    if calendar is None:
        return None
    try:
        session = pd.Timestamp(local_date)
        if not calendar.is_session(session):
            return None
        return calendar.session_open(session), calendar.session_close(session)
    except Exception as exc:
        logger.error("Failed to resolve session window for %s on %s: %s", exchange, local_date, exc)
        return None


def session_window_utc(exchange: str, moment: datetime) -> Optional[tuple[datetime, datetime]]:
    """Tz-aware UTC (open, close) of the session *exchange* holds on *moment*'s local date, early closes included; None when it holds none that day."""
    day = utc_to_exchange_local(moment, exchange).date()
    if not exchange_had_session(exchange, day):
        return None
    override = _session_window_override(exchange, day)
    if override is not None:
        return override[0].to_pydatetime(), override[1].to_pydatetime()
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    return tuple(localize_naive_to_utc(datetime.combine(day, _parse_hm(info[key])), exchange) for key in ("open", "close"))


def premarket_open_utc(exchange: str, moment: datetime) -> Optional[datetime]:
    """Tz-aware UTC start of pre-market trading on *moment*'s local date; None for an exchange without extended hours."""
    start = EXCHANGE_HOURS.get(exchange, {}).get("premarket_open")
    if start is None:
        return None
    return localize_naive_to_utc(datetime.combine(utc_to_exchange_local(moment, exchange).date(), _parse_hm(start)), exchange)


def is_exchange_holiday(exchange: Optional[str] = None) -> bool:
    """True if *exchange* is closed today for a scheduled holiday, per exchange_calendars.
    Unmapped exchanges fail open (return False) rather than blocking the caller."""
    if exchange is None:
        exchange = _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)
    local_date = _local_today(ZoneInfo(exchange_tz(exchange)))
    calendar = _calendar_covering(exchange, local_date)
    if calendar is None:
        return False
    return not calendar.is_session(pd.Timestamp(local_date))


def exchange_had_session(exchange: str, session_date) -> bool:
    """True if *exchange* held a trading session on the local date *session_date*; unmapped exchanges, and dates past the end of the exchange's calendar, fall back to Mon–Fri."""
    calendar = _calendar_covering(exchange, session_date)
    if calendar is None:
        return session_date.weekday() < 5
    return bool(calendar.is_session(pd.Timestamp(session_date)))


def exchange_sessions(exchange: str, start, end) -> list:
    """Local session dates of *exchange* in [start, end], clipped to the calendar's range (about 20 years back to the end of the second year ahead); unmapped exchanges fall back to Mon–Fri."""
    calendar = _get_exchange_calendar(exchange)
    if calendar is None:
        return [d.date() for d in pd.bdate_range(start, end)]
    first = max(pd.Timestamp(start), calendar.first_session)
    last = min(pd.Timestamp(end), calendar.last_session)
    if first > last:
        return []
    return [d.date() for d in calendar.sessions_in_range(first, last)]


def closed_days(exchange: str, days: pd.DatetimeIndex) -> np.ndarray:
    """True for each of *days* on which *exchange* held no session; a day outside the calendar's range, or of an exchange without one, is not known to be closed and stays False."""
    calendar = _get_exchange_calendar(exchange)
    if calendar is None:
        return np.zeros(len(days), dtype=bool)
    known = (days >= calendar.first_session) & (days <= calendar.last_session)
    return np.asarray(known & ~days.isin(calendar.sessions))


def exchange_closures(exchange: str, start, end) -> Optional[list[tuple]]:
    """Weekdays in [start, end] on which *exchange* holds no session, as (day, None), or closes early, as (day, tz-aware UTC close); None when its holidays are not known for the whole range."""
    calendar = _calendar_covering(exchange, end)
    if calendar is None:
        return None
    sessions = set(calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end)))
    early = set(calendar.early_closes)
    return [
        (day.date(), calendar.session_close(day).to_pydatetime() if day in sessions else None)
        for day in pd.bdate_range(start, end) if day not in sessions or day in early
    ]


def session_neighbours(exchange: str) -> dict:
    """Today's local date on *exchange*, whether it holds a session today, the latest closed session (today once its close has passed) and the next session after today (None when none lies within 14 days)."""
    today = exchange_local_date(exchange)
    trading_day = exchange_had_session(exchange, today)
    if trading_day and datetime.now(timezone.utc) >= session_close_utc(exchange, today):
        previous = today
    else:
        previous = next((d for d in (today - timedelta(days=n) for n in range(1, 15)) if exchange_had_session(exchange, d)), None)
    following = next((d for d in (today + timedelta(days=n) for n in range(1, 15)) if exchange_had_session(exchange, d)), None)
    return {"today": today, "trading_day": trading_day, "last_session": previous, "next_session": following}


def trading_days_since(after_date, through_date, exchanges: Optional[tuple[str, ...]] = None) -> int:
    """Dates in (after_date, through_date] on which any of *exchanges* (default NYSE and HOME_EXCHANGE) held a session."""
    if exchanges is None:
        exchanges = ("NYSE", _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE))
    count = 0
    day = after_date + timedelta(days=1)
    while day <= through_date:
        if any(exchange_had_session(exchange, day) for exchange in exchanges):
            count += 1
        day += timedelta(days=1)
    return count


def session_before(exchange: str, day, sessions: int):
    """The date *sessions* sessions of *exchange* before *day*, which need not be a session itself; Mon–Fri past the end of the exchange's calendar, as exchange_had_session()."""
    while sessions:
        day -= timedelta(days=1)
        sessions -= exchange_had_session(exchange, day)
    return day


def session_open_utc(exchange: str, session_date) -> datetime:
    """Tz-aware UTC open of *exchange*'s session on *session_date*; static hours when the calendar has no such session."""
    override = _session_window_override(exchange, session_date)
    if override is not None:
        return override[0].to_pydatetime()
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    return localize_naive_to_utc(datetime.combine(session_date, _parse_hm(info["open"])), exchange)


def first_missing_session(exchange: str, last_day, through, grace: timedelta):
    """Date of the first session of *exchange* after *last_day* and up to *through* that closed more than *grace* ago, else None: the first day a series ending on *last_day* should have by now."""
    settled_by = datetime.now(timezone.utc) - grace
    for day in exchange_sessions(exchange, last_day + timedelta(days=1), through):
        return day if session_close_utc(exchange, day) <= settled_by else None
    return None


def session_close_utc(exchange: str, session_date) -> datetime:
    """Tz-aware UTC close of *exchange*'s session on *session_date*, honouring early closes; static hours when the calendar has no such session."""
    override = _session_window_override(exchange, session_date)
    if override is not None:
        return override[1].to_pydatetime()
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    return localize_naive_to_utc(datetime.combine(session_date, _parse_hm(info["close"])), exchange)


def is_market_open(
    exchange: Optional[str] = None,
    include_premarket: bool = False,
) -> bool:
    """True if current UTC time falls within *exchange*'s trading hours and it isn't a holiday."""
    if is_exchange_holiday(exchange):
        return False
    open_utc, close_utc = market_window_utc(exchange, include_premarket=include_premarket)
    now = datetime.now(timezone.utc).time().replace(tzinfo=None)
    return open_utc <= now <= close_utc


def is_trading_session(exchange: Optional[str] = None, include_premarket: bool = False) -> bool:
    """True only if today is Mon–Fri AND current UTC time falls within exchange trading hours."""
    if datetime.now(timezone.utc).weekday() >= 5:
        return False
    return is_market_open(exchange, include_premarket=include_premarket)


def last_settled_session_close_utc(exchange: Optional[str] = None) -> datetime:
    """When the latest completed session's final close became available from the exchange's delayed quote feed."""
    if exchange is None:
        exchange = _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    delay = timedelta(minutes=info.get("quote_delay_minutes", 0))
    settled_by = datetime.now(timezone.utc) - delay
    calendar = _calendar_covering(exchange, settled_by.date() + timedelta(days=1))  # previous_close refuses a moment after the calendar's last close
    if calendar is not None:
        try:
            return calendar.previous_close(pd.Timestamp(settled_by).floor("min")).to_pydatetime() + delay
        except Exception as exc:
            logger.error("Failed to resolve previous session close for %s: %s", exchange, exc)
    tz = ZoneInfo(info["tz"])
    day = settled_by.astimezone(tz).date()
    while True:
        close = datetime.combine(day, _parse_hm(info["close"]), tzinfo=tz).astimezone(timezone.utc)
        if day.weekday() < 5 and close <= settled_by:
            return close + delay
        day -= timedelta(days=1)


def last_session_open_utc(exchange: Optional[str] = None, now: Optional[datetime] = None) -> datetime:
    """Tz-aware UTC open of the latest regular session of *exchange* that has already opened at *now* (default the current time; previous_open is exclusive, so one minute is added to count the open minute itself)."""
    if exchange is None:
        exchange = _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    now = now or datetime.now(timezone.utc)
    calendar = _calendar_covering(exchange, now.date() + timedelta(days=1))  # previous_open refuses a moment after the calendar's last close
    if calendar is not None:
        try:
            return calendar.previous_open(pd.Timestamp(now).floor("min") + pd.Timedelta(minutes=1)).to_pydatetime()
        except Exception as exc:
            logger.error("Failed to resolve previous session open for %s: %s", exchange, exc)
    tz = ZoneInfo(info["tz"])
    day = now.astimezone(tz).date()
    while True:
        open_utc = datetime.combine(day, _parse_hm(info["open"]), tzinfo=tz).astimezone(timezone.utc)
        if day.weekday() < 5 and open_utc <= now:
            return open_utc
        day -= timedelta(days=1)


def local_hm_from_epoch(epoch: float, tz_name: str) -> str:
    return datetime.fromtimestamp(epoch, tz=ZoneInfo(tz_name)).strftime("%H:%M")


def last_fx_trading_instant(now: Optional[datetime] = None) -> datetime:
    """The latest instant the currency market traded: now, or Friday 17:00 New York during the weekend closure that ends Sunday 17:00 (holidays are not modelled)."""
    now = now or datetime.now(timezone.utc)
    local = utc_to_exchange_local(now, "NYSE")
    days_since_friday = (local.weekday() - 4) % 7
    friday_close = datetime.combine(local.date() - timedelta(days=days_since_friday), dtime(17, 0))
    closed_since = localize_naive_to_utc(friday_close, "NYSE")
    reopens = localize_naive_to_utc(friday_close + timedelta(days=2), "NYSE")
    return closed_since if closed_since <= now < reopens else now


def reported_window_open(tz_name: str, regular_end: str) -> bool:
    """True while the local time of day in *tz_name* has not passed *regular_end*; the start, weekends and holidays are not modelled, so these tickers count as open all weekend (accepted 2026-10-16: an extra refresh of an unchanged price, never a wrong one)."""
    return datetime.now(timezone.utc).astimezone(ZoneInfo(tz_name)).time() <= _parse_hm(regular_end)


def reported_bar_still_forming(bar_date, tz_name: str, regular_end: str) -> bool:
    """True when a daily bar dated *bar_date* is today's in the instrument's own timezone and the regular window Yahoo reports for it (ending at local *regular_end*) is still open."""
    today = datetime.now(timezone.utc).astimezone(ZoneInfo(tz_name)).date()
    return bar_date >= today and reported_window_open(tz_name, regular_end)


def last_reported_session_end_utc(tz_name: str, regular_end: str) -> datetime:
    """Latest instant a regular window ending at local *regular_end* in *tz_name* has closed; a file written before it predates that window's final bar."""
    tz = ZoneInfo(tz_name)
    now_local = datetime.now(timezone.utc).astimezone(tz)
    end_time = _parse_hm(regular_end)
    end = datetime.combine(now_local.date(), end_time, tzinfo=tz)
    if end > now_local:
        end = datetime.combine(now_local.date() - timedelta(days=1), end_time, tzinfo=tz)
    return end.astimezone(timezone.utc)


def reported_session_end_utc(tz_name: str, regular_end: str, session_date) -> datetime:
    """UTC end of the regular window of *session_date* that ends at local *regular_end* in *tz_name*."""
    return datetime.combine(session_date, _parse_hm(regular_end), tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)


def reset_cron_trigger_params(exchange: Optional[str] = None) -> dict:
    """Return APScheduler CronTrigger kwargs for 5 min after exchange close; uses exchange tz so DST is automatic."""
    if exchange is None:
        exchange = _load_config().get("HOME_EXCHANGE", _FALLBACK_EXCHANGE)
    info = EXCHANGE_HOURS.get(exchange, EXCHANGE_HOURS[_FALLBACK_EXCHANGE])
    close = _parse_hm(info["close"])
    total_min = close.hour * 60 + close.minute + 5
    return {
        "day_of_week": "mon-fri",
        "hour": total_min // 60,
        "minute": total_min % 60,
        "timezone": info["tz"],
    }


def fmt_reset_time(exchange: Optional[str] = None) -> str:
    """Return the formatted (user-tz) time at which the daily reset fires for *exchange*."""
    params = reset_cron_trigger_params(exchange)
    reset_dt = datetime.combine(
        now_local().date(),
        dtime(params["hour"], params["minute"]),
        tzinfo=ZoneInfo(params["timezone"]),
    )
    return fmt_time(reset_dt)


def fmt_et_time_local(time_str: str) -> str:
    """Convert a 'HH:MM' Eastern Time string to the user's configured local timezone.

    Returns e.g. '18:15 BST' when USER_TIMEZONE is Europe/London during summer.
    Used to display ET-anchored auction check times in the user's local timezone.
    """
    h, m = map(int, time_str.split(":"))
    et_dt = datetime.combine(
        now_local().date(),
        dtime(h, m),
        tzinfo=ZoneInfo(exchange_tz("NYSE")),
    )
    return fmt_time(et_dt)


def fmt_et_time_value(time_str: str) -> str:
    """Convert a 'HH:MM' Eastern Time string to 'HH:MM' in the user's local timezone.

    Returns only the time digits (no tz suffix), suitable for <input type="time"> values.
    """
    h, m = map(int, time_str.split(":"))
    et_dt = datetime.combine(
        now_local().date(),
        dtime(h, m),
        tzinfo=ZoneInfo(exchange_tz("NYSE")),
    )
    return et_dt.astimezone(get_user_tz()).strftime("%H:%M")
