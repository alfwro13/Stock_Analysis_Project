import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from constants import EXTENDED_CHANGE_MAX_BASE_GAP_PCT, INTRADAY_VOLUME_CURVES, INTRADAY_VOLUME_MIN_SHARE, QUOTE_CHANGE_TOLERANCE_PCT
from db.database import get_connection, get_instrument_sessions, get_ticker_registry
from time_engine import (
    CURRENCY_EXCHANGE,
    EXCHANGE_HOURS, is_exchange_holiday, is_trading_session, last_reported_session_end_utc,
    last_session_open_utc, last_settled_session_close_utc, market_window_utc, reported_window_open,
    session_close_utc, session_neighbours, ticker_exchange, ticker_exchange_from_suffix, ticker_exchange_or_none,
)

logger = logging.getLogger(__name__)

# Live Yahoo marketState on these tracked index tickers stands in for exchange-holiday-aware
# open/closed status, since time_engine's weekday+hours heuristic has no holiday calendar.
MARKET_STATUS_PROXY: Dict[str, str] = {
    "NYSE": "^GSPC", "LSE": "^FTSE",
    "XETRA": "^GDAXI", "TSE": "^N225", "HKEX": "^HSI",
    "SSE": "000001.SS", "ASX": "^AXJO", "Euronext": "^FCHI",
}
OPEN_MARKET_STATES = {"REGULAR"}
PRE_MARKET_STATES = {"PRE"}
POST_MARKET_STATES = {"POST", "POSTPOST"}


def _extended_change(price: float, regular_price: Optional[float], yahoo_change: Optional[float], yahoo_change_pct: Optional[float]) -> tuple:
    """Yahoo's own change is kept only without a usable regular price, or when its base is more than EXTENDED_CHANGE_MAX_BASE_GAP_PCT from that price."""
    yahoo = (None if yahoo_change is None else float(yahoo_change), None if yahoo_change_pct is None else float(yahoo_change_pct))
    if regular_price is None or not math.isfinite(float(regular_price)) or float(regular_price) <= 0:
        return yahoo
    base = float(regular_price)
    yahoo_base = price - yahoo[0] if yahoo[0] is not None else price / (1 + yahoo[1] / 100.0) if yahoo[1] is not None and yahoo[1] > -100 else base
    if abs(yahoo_base / base - 1) * 100 > EXTENDED_CHANGE_MAX_BASE_GAP_PCT:
        return yahoo
    return price - base, (price - base) / base * 100.0


def extended_quote_from_snapshot(snapshot: dict) -> Optional[dict]:
    """The pre- or post-market tick of a yahoo_engine.get_quote_snapshot() dict, chosen by Yahoo's own marketState and never the clock; None outside extended hours. The change is measured from the snapshot's regular price so that it matches the two prices shown; _extended_change holds the exceptions. time is the epoch of the tick itself, None when Yahoo sent none."""
    state = snapshot.get("market_state")
    if state in PRE_MARKET_STATES:
        session, prefix = "pre", "pre_market"
    elif state in POST_MARKET_STATES:
        session, prefix = "post", "post_market"
    else:
        return None
    price = snapshot.get(f"{prefix}_price")
    if price is None:
        return None
    change, change_pct = _extended_change(
        float(price), snapshot.get("regular_price"), snapshot.get(f"{prefix}_change"), snapshot.get(f"{prefix}_change_pct"),
    )
    return {
        "session": session, "price": float(price), "change": change, "change_pct": change_pct,
        "time": snapshot.get(f"{prefix}_time"),
    }


def regular_change_from_snapshot(snapshot: dict, ticker: str = "") -> Optional[tuple]:
    """(change, change_pct) of a yahoo_engine.get_quote_snapshot() dict versus the regular previous close; Yahoo's own two fields, derived from price and previous close only when they are missing or Yahoo sent the negative of the previous close as the change, None when neither is available. A previous close that merely disagrees with Yahoo's change is not a signal: it is often the stale one."""
    price, prev = snapshot.get("regular_price"), snapshot.get("regular_previous_close")
    change, change_pct = snapshot.get("regular_change"), snapshot.get("regular_change_pct")
    have_fields = change is not None and change_pct is not None
    can_derive = price is not None and prev is not None and math.isfinite(float(prev)) and float(prev) != 0
    if have_fields and not (can_derive and abs(float(change) + float(prev)) <= abs(float(prev)) * QUOTE_CHANGE_TOLERANCE_PCT / 100.0):
        return float(change), float(change_pct)
    if not can_derive:
        return None
    price, prev = float(price), float(prev)
    derived = price - prev
    derived_pct = derived / prev * 100.0
    if have_fields:
        logger.warning(
            "Yahoo's change for %s is the negative of its previous close: change=%s change_pct=%s, "
            "but price=%s regular_previous_close=%s gives change=%.4f change_pct=%.2f; using the derived values.",
            ticker or "a quote", change, change_pct, price, prev, derived, derived_pct,
        )
    return derived, derived_pct


def _fresh_market_state(exchange: str, proxy: str) -> Optional[str]:
    """The proxy ticker's cached Yahoo marketState, or None when none is cached or it was stored before the exchange's latest open or close (a Yahoo outage across a boundary would otherwise keep reporting the old session); callers then use the exchange calendar."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT market_state, market_state_updated_at FROM market_pulse_cache WHERE ticker = ?", (proxy,))
        row = cursor.fetchone()
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read market_state for %s: %s", proxy, e)
        return None
    finally:
        if conn:
            conn.close()

    if row is None or row["market_state"] is None or row["market_state_updated_at"] is None:
        return None
    boundary = last_session_open_utc(exchange)
    last_session = session_neighbours(exchange)["last_session"]
    if last_session is not None:
        boundary = max(boundary, session_close_utc(exchange, last_session))
    if row["market_state_updated_at"] < boundary.timestamp():
        return None
    return row["market_state"]


def is_exchange_open(exchange: str, include_premarket: bool = False) -> bool:
    """Market-open check, holiday-vetoed first via time_engine.is_exchange_holiday()
    (exchange_calendars — the one canonical holiday source, checked even for the 8 exchanges
    below with a live proxy). Beyond that veto, NYSE/LSE/XETRA/TSE/HKEX/SSE/ASX/Euronext are
    backed by the live Yahoo marketState cached from that exchange's proxy index ticker (see
    MARKET_STATUS_PROXY) — falls back to time_engine's weekday+hours heuristic for any other
    exchange, or if no market_state has been cached yet (e.g. right after a fresh install).
    With include_premarket=True, Yahoo's 'PRE' state also counts as open ('PREPRE' is the overnight
    gap before pre-market and stays closed) — but only for exchanges that have a genuine
    extended-hours session modeled (i.e. a "premarket_open" entry in exchange_hours.json,
    currently NYSE only). Yahoo returns "PRE" for the entire gap since
    the previous close on exchanges with no real extended-hours session of their own (most
    non-US markets), so trusting it there misclassifies a market that has simply closed as
    "about to open" — this is what made the Markets page show Asia as "Pre-Market" long after
    HKEX/SSE/TSE had already finished their session for the day (found 2026-07-09)."""
    if is_exchange_holiday(exchange):
        return False

    proxy = MARKET_STATUS_PROXY.get(exchange)
    if proxy is None:
        return is_trading_session(exchange, include_premarket=include_premarket)

    honor_premarket = include_premarket and "premarket_open" in EXCHANGE_HOURS.get(exchange, {})

    state = _fresh_market_state(exchange, proxy)
    if state is None:
        return is_trading_session(exchange, include_premarket=honor_premarket)
    allowed_states = OPEN_MARKET_STATES | PRE_MARKET_STATES if honor_premarket else OPEN_MARKET_STATES
    return state in allowed_states


def is_extended_session(exchange: str) -> bool:
    """True while an exchange that models extended hours (NYSE) is in Yahoo's PRE or POST state; an exchange with no extended session of its own never is."""
    return "premarket_open" in EXCHANGE_HOURS.get(exchange, {}) and get_exchange_session_state(exchange) in ("pre", "post")


def get_exchange_session_state(exchange: str) -> str:
    """4-state 'open'/'pre'/'post'/'closed' session status for one exchange. Holiday-vetoed
    first via time_engine.is_exchange_holiday() — same canonical check is_exchange_open() uses —
    so this sibling function can't disagree with it on a holiday. Beyond that veto, built on the
    same cached Yahoo marketState as is_exchange_open() (see MARKET_STATUS_PROXY) rather than a
    second lookup — Yahoo reports 'POST'/'POSTPOST' after the close on these 8 proxy-mapped
    exchanges, which is_exchange_open() collapses to closed for its boolean callers; on an
    exchange that models extended hours (NYSE) 'POSTPOST' is the overnight gap and reads closed.
    Exchanges with no proxy ticker (most non-US/UK/EU/Asia-majors) have no post-market concept in
    exchange_hours.json either, so they fall back to the existing open/closed-only time_engine
    heuristic — same limitation is_exchange_open() already has for those exchanges."""
    if is_exchange_holiday(exchange):
        return "closed"

    proxy = MARKET_STATUS_PROXY.get(exchange)
    if proxy is None:
        if is_trading_session(exchange):
            return "open"
        return "pre" if is_trading_session(exchange, include_premarket=True) else "closed"

    state = _fresh_market_state(exchange, proxy)
    if state is None:
        if is_trading_session(exchange):
            return "open"
        return "pre" if is_trading_session(exchange, include_premarket=True) else "closed"

    if state in OPEN_MARKET_STATES:
        return "open"
    models_extended_hours = "premarket_open" in EXCHANGE_HOURS.get(exchange, {})
    if state in PRE_MARKET_STATES:
        return "pre" if models_extended_hours else "closed"
    if state in POST_MARKET_STATES:
        # POSTPOST is NYSE's overnight gap after after-hours ends; LSE keeps 'post' so UK10YG
        # refreshes through its evening (gilts trade OTC).
        return "closed" if state == "POSTPOST" and models_extended_hours else "post"
    return "closed"


def is_quote_settled(exchange: str, include_premarket: bool = False) -> bool:
    """True once `exchange` is open (is_exchange_open()) AND enough time has passed since its
    session open for Yahoo's free quote feed to be trustworthy — 0 minutes for most exchanges,
    but LSE's feed runs ~15-20 minutes behind in practice (see 'quote_delay_minutes' in
    exchange_hours.json). Any engine that reacts to a live quote the instant a market opens
    (not just on a slower fixed-interval scan well after open) must gate on this, not just
    is_exchange_open() — see accounts_engine.tickers_needing_refresh() and
    intraday_bottom_engine.run_scan(). `include_premarket` is forwarded to is_exchange_open()
    so a premarket-armed NYSE check isn't wrongly blocked by this gate (NYSE's own delay is 0
    anyway, but the open-time math below still needs a consistent 'is this session live' input)."""
    if not is_exchange_open(exchange, include_premarket=include_premarket):
        return False
    delay_minutes = EXCHANGE_HOURS.get(exchange, {}).get("quote_delay_minutes", 0)
    if delay_minutes <= 0:
        return True
    open_time, _close_time = market_window_utc(exchange, include_premarket=include_premarket)
    now = datetime.now(timezone.utc).time()
    open_minutes = open_time.hour * 60 + open_time.minute
    now_minutes = now.hour * 60 + now.minute
    return (now_minutes - open_minutes) >= delay_minutes


def build_registry_exchange_map(registry_rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
    """ticker/future_ticker -> exchange for every enabled registry row, sharing the exchange
    between a dual-instrument row's spot and future ticker exactly as markets_engine.resolve_tile()
    already does for the spot/future swap itself — a future contract's settlement gate should
    track the same underlying exchange, not a separate (and unmodeled) futures-exchange concept.
    A caller that already fetched get_ticker_registry() for its own use (e.g.
    get_cached_pulse_from_db()'s registry_by_ticker) should pass registry_rows to avoid a repeat
    query."""
    if registry_rows is None:
        registry_rows = get_ticker_registry(enabled_only=True)
    exchange_map: Dict[str, str] = {}
    for row in registry_rows:
        exchange = row.get("exchange")
        if not exchange:
            continue
        exchange_map[row["ticker"]] = exchange
        if row.get("future_ticker"):
            exchange_map[row["future_ticker"]] = exchange
    return exchange_map


def build_registry_future_tickers(registry_rows: Optional[List[Dict[str, Any]]] = None) -> set:
    """Every enabled registry row's future_ticker. Tracked separately from
    build_registry_exchange_map()'s ticker->exchange map because a future contract's settlement
    gate must honor pre-market (it trades near-continuously and exists specifically to represent
    pre-market price movement) while its underlying spot instrument's gate must not — see
    is_ticker_quote_settled(). A caller that already fetched get_ticker_registry() for its own use
    should pass registry_rows to avoid a repeat query."""
    if registry_rows is None:
        registry_rows = get_ticker_registry(enabled_only=True)
    return {row["future_ticker"] for row in registry_rows if row.get("future_ticker")}


_registry_exchange_cache: Optional[Dict[str, str]] = None


def cached_registry_exchange_map() -> Dict[str, str]:
    """Process-wide registry exchange map for per-ticker loops over thousands of tickers; an empty map (failed registry read) is never cached, and market_pulse.reload_ticker_registry() resets it after a registry write."""
    global _registry_exchange_cache
    if _registry_exchange_cache is None:
        exchange_map = build_registry_exchange_map()
        if not exchange_map:
            return exchange_map
        _registry_exchange_cache = exchange_map
    return _registry_exchange_cache


_registry_session_cache: Optional[set] = None


def cached_registry_reported_session_tickers() -> set:
    """Enabled registry spot rows with no exchange (FX, rates, commodities) plus every future_ticker: instruments no exchange_calendars calendar models, so their daily bars are judged against the window Yahoo reports. Cached like the exchange map; an empty result (failed registry read) is never cached."""
    global _registry_session_cache
    if _registry_session_cache is None:
        rows = get_ticker_registry(enabled_only=True)
        tickers = {row["ticker"] for row in rows if not row.get("exchange")} | build_registry_future_tickers(rows)
        if not tickers:
            return tickers
        _registry_session_cache = tickers
    return _registry_session_cache


def reset_registry_exchange_cache() -> None:
    global _registry_exchange_cache, _registry_session_cache
    _registry_exchange_cache = None
    _registry_session_cache = None


_instrument_sessions: Dict[str, dict] = {}


def has_reported_session(ticker: str) -> bool:
    """FX, futures, rates and caret indexes have no exchange_calendars calendar and Yahoo buckets their daily bars on its own reported window; a registry index with an exchange or a suffixed listing keeps its exchange session."""
    if ticker in cached_registry_reported_session_tickers():
        return True
    if ticker_exchange_or_none(ticker) or ticker in cached_registry_exchange_map():
        return False
    return ticker.endswith(("=X", "=F")) or ticker.startswith("^")


def stored_sessions() -> Dict[str, dict]:
    """Process-wide copy of instrument_sessions, loaded on first use; data_engine writes a newly learned session into it."""
    if not _instrument_sessions:
        _instrument_sessions.update(get_instrument_sessions())
    return _instrument_sessions


def reported_session(ticker: str) -> Optional[tuple]:
    """(tz, local window end) Yahoo reported for `ticker`, or None while unknown, which callers judge by the exchange session as before."""
    if not has_reported_session(ticker):
        return None
    stored = stored_sessions().get(ticker)
    return (stored["tz"], stored["regular_end"]) if stored else None


def resolve_ticker_exchange(
    ticker: str,
    currency: str = "",
    registry_exchange_map: Optional[Dict[str, str]] = None,
    *,
    suffix_only: bool = False,
) -> str:
    """The exchange to gate `ticker`'s quote freshness on. Prefers market_ticker_registry's own
    `exchange` column (indexes/commodities/FX tracked by the Markets page/Market Pulse — the
    authoritative source per AGENTS.md's central-engine rule), falling back to
    time_engine.ticker_exchange(ticker, currency) for ordinary equities that have no registry
    row. A plain ticker without a known currency is a US listing (NYSE), never the operator's
    HOME_EXCHANGE. suffix_only=True ignores the currency as well, for callers that key a
    ticker's own price history to its exchange. Callers refreshing many tickers at once should
    build registry_exchange_map() themselves and pass it in to avoid a repeat query per ticker."""
    if registry_exchange_map is None:
        registry_exchange_map = build_registry_exchange_map()
    exchange = registry_exchange_map.get(ticker)
    if exchange:
        return exchange
    if suffix_only or currency not in CURRENCY_EXCHANGE:
        return ticker_exchange_from_suffix(ticker)
    return ticker_exchange(ticker, currency)


def quote_session_floor(
    ticker: str,
    currency: str = "",
    registry_exchange_map: Optional[Dict[str, str]] = None,
    session_memo: Optional[Dict[Any, tuple]] = None,
) -> tuple:
    """(session open now, epoch of the last session's close) judged on `ticker`'s own session: the window Yahoo reports for FX/futures/rates, else its exchange's calendar, never the operator's HOME_EXCHANGE. The close is the last real close with the quote-feed delay taken back off. A caller looping over many tickers passes one `session_memo` so each exchange is judged once."""
    session = reported_session(ticker)
    if session is not None:
        key: Any = session
    else:
        key = resolve_ticker_exchange(ticker, currency, registry_exchange_map)
    if session_memo is not None and key in session_memo:
        return session_memo[key]
    if session is not None:
        open_now = reported_window_open(*session)
        last_close = last_reported_session_end_utc(*session)
    else:
        open_now = is_trading_session(key)
        delay = timedelta(minutes=EXCHANGE_HOURS.get(key, {}).get("quote_delay_minutes", 0))
        last_close = last_settled_session_close_utc(key) - delay
    result = (open_now, last_close.timestamp())
    if session_memo is not None:
        session_memo[key] = result
    return result


def is_ticker_quote_settled(
    ticker: str,
    currency: str = "",
    registry_exchange_map: Optional[Dict[str, str]] = None,
    registry_future_tickers: Optional[set] = None,
    exchange_state_memo: Optional[Dict[Any, bool]] = None,
    cached_epoch: Optional[float] = None,
    session_memo: Optional[Dict[Any, tuple]] = None,
) -> bool:
    """is_quote_settled() resolved against `ticker`'s own exchange rather than a caller-supplied
    one — the single canonical per-ticker settlement check, shared by every needs_refresh path
    (accounts_engine.tickers_needing_refresh(), get_cached_pulse_from_db(),
    registry_tickers_needing_refresh()) instead of each reimplementing its own exchange
    resolution. See AGENTS.md rule 16/17. A registry row's future_ticker honors pre-market (see
    build_registry_future_tickers()) so a futures tile isn't stuck requiring its underlying spot
    exchange's regular session — the exact session during which resolve_tile() shows the spot
    ticker instead, which left futures tickers refreshing only once a session, then frozen for the
    rest of the day including the pre-market window they're meant to represent (found 2026-07-13).
    A genuinely active pre/post-market session (Yahoo's own marketState, via
    get_exchange_session_state()) also counts as settled for an ordinary ticker even when it isn't
    a registry future — this is what keeps the Pre-Market/After Hours display (see
    yahoo_engine.get_quote_snapshot()) actually live rather than frozen on last session's cache row
    until the next regular open (found 2026-07-17). This is deliberately narrower than changing
    is_quote_settled() itself, which alert-firing engines (Crash & Moonshot, AI Contagion) also
    call and must keep its existing regular/premarket-only semantics for. A caller looping over
    many tickers passes one `exchange_state_memo` dict for the whole loop: the answer depends only
    on (exchange, honor_premarket), so each distinct pair reads market_state once instead of
    opening two SQLite connections per ticker. A caller passing the cached row's `cached_epoch` also
    gets True once when that row predates the ticker's last close (quote_session_floor()), so a
    quote last fetched mid-session is refreshed to the close on exchanges Yahoo reports no POST
    state for; `session_memo` is forwarded to quote_session_floor() for a loop."""
    if _settled_now(ticker, currency, registry_exchange_map, registry_future_tickers, exchange_state_memo):
        return True
    if cached_epoch is None:
        return False
    return cached_epoch < quote_session_floor(ticker, currency, registry_exchange_map, session_memo)[1]


def _settled_now(
    ticker: str,
    currency: str,
    registry_exchange_map: Optional[Dict[str, str]],
    registry_future_tickers: Optional[set],
    exchange_state_memo: Optional[Dict[Any, bool]],
) -> bool:
    # FX, futures and rates trade outside any exchange's hours; the window Yahoo reports is the one daily history already uses.
    session = reported_session(ticker)
    if session is not None:
        return reported_window_open(*session)
    if registry_future_tickers is None:
        registry_future_tickers = build_registry_future_tickers()
    honor_premarket = ticker in registry_future_tickers
    exchange = resolve_ticker_exchange(ticker, currency, registry_exchange_map)
    memo_key = (exchange, honor_premarket)
    if exchange_state_memo is not None and memo_key in exchange_state_memo:
        return exchange_state_memo[memo_key]
    # UK10YG (registry exchange LSE) also refreshes in LSE POST/POSTPOST hours; accepted, gilts trade OTC after the close.
    settled = is_quote_settled(exchange, include_premarket=honor_premarket) or get_exchange_session_state(exchange) in ("pre", "post")
    if exchange_state_memo is not None:
        exchange_state_memo[memo_key] = settled
    return settled


def volume_curve_key(exchange: str, quote_type: Optional[str]) -> Optional[str]:
    """Key into constants.INTRADAY_VOLUME_CURVES, or None for an exchange with no measured curve."""
    key = "LSE_ETF" if exchange == "LSE" and quote_type == "ETF" else exchange
    return key if key in INTRADAY_VOLUME_CURVES else None


def session_volume_share(curve_key: str, elapsed_fraction: float) -> float:
    """Typical share of a session's 5m-bar volume traded by *elapsed_fraction* of it; an early close compresses the curve."""
    curve = INTRADAY_VOLUME_CURVES[curve_key]
    minutes = min(max(elapsed_fraction, 0.0), 1.0) * curve[-1][0]
    prev_minute, prev_share = 0, 0.0
    for minute, share in curve:
        if minutes <= minute:
            return prev_share + (share - prev_share) * (minutes - prev_minute) / (minute - prev_minute)
        prev_minute, prev_share = minute, share
    return 1.0


def projected_session_volume(
    session_volume: Optional[float],
    curve_key: Optional[str],
    session_open_utc: datetime,
    session_close_utc: datetime,
    data_through_utc: datetime,
    coverage: Optional[float],
) -> Optional[float]:
    """Full-day volume in daily-bar units from the 5m volume so far; *coverage* is the ticker's 5m-bar total over its
    daily-bar Volume (Yahoo's LSE 5m bars omit the closing auction, its US ones the extended-hours trades).
    None while the session is too young for a verdict or no curve or coverage exists."""
    if session_volume is None or curve_key is None or not coverage or coverage <= 0:
        return None
    session_seconds = (session_close_utc - session_open_utc).total_seconds()
    if session_seconds <= 0:
        return None
    share = session_volume_share(curve_key, (data_through_utc - session_open_utc).total_seconds() / session_seconds)
    if share < INTRADAY_VOLUME_MIN_SHARE:
        return None
    return session_volume / share / coverage
