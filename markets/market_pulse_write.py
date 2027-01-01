# GUI name: "Market Pulse"; its scheduled job is "Extended-Hours Quote Refresh". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import math
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional

import pandas as pd

from notifications import notification_engine
from config import HISTORICAL_DIR, load_config
from daily_history_writer import drop_closed_day_bars
from constants import (
    GILT_ARCHIVE_SOURCE, GILT_EXCHANGE, GILT_TICKER,
    DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS,
    DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS,
    LIVE_STREAM_AUCTION_SECONDS,
    LIVE_STREAM_DEFAULT_QUOTE_DELAY_MINUTES,
    LIVE_STREAM_PRICE_TOLERANCE,
    MARKET_PULSE_FETCH_LIMIT_SECONDS,
    PRICE_ALERT_BACKUP_MAX_AGE_SECONDS,
)
from db.database import get_connection, get_mutual_fund_tickers, replaying_deferred_write, write_or_defer
from db.helpers import upsert_fx_quote
from helpers.cache_refresh_helpers import await_cache_refresh, request_cache_refresh
from markets.gilt_engine import GiltDataService
from markets.market_pulse import SPARKLINE_MAX_POINTS, get_index_tickers
from markets.market_session_helpers import (
    MARKET_STATUS_PROXY,
    build_registry_exchange_map,
    cached_registry_exchange_map,
    extended_quote_from_snapshot,
    has_reported_session,
    is_exchange_open,
    quote_session_floor,
    regular_change_from_snapshot,
    reported_session,
    resolve_ticker_exchange,
)
from time_engine import (
    EXCHANGE_HOURS,
    is_trading_session,
    last_session_open_utc,
    last_settled_session_close_utc,
    reported_bar_still_forming,
    reported_window_open,
    session_close_utc,
    session_window_utc,
    ticker_exchange_from_suffix,
    utc_to_exchange_local,
)
from utils import is_daily_bar_still_forming
from data_sources import futures, lsedata, lsedata_stream, provenance, router, yields
from data_sources.types import Dataset, Fetched
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

_STALE_ALERT_THRESHOLD_SECONDS = 1800
_STALE_ALERT_MAX_TICKERS = 10
_STALE_PRICE_ENGINE = "stale_price"
_FALLBACK_EXCHANGE = "NYSE"  # every listing a background source quotes is a US one; futures and currencies are judged on their own session

# Non-blocking lock prevents duplicate concurrent fetches without a check-then-set race.
_FETCH_LOCK = threading.Lock()
_PENDING_LOCK = threading.Lock()
_shutting_down = threading.Event()
# Monotonic time at which the running fetch stops asking Yahoo for more; set only by the holder of _FETCH_LOCK.
_fetch_ends_at = math.inf
_pending_tickers: set = set()
# Monotonic time of each ticker's last fetch that brought no bars at all: its row stays stale, so every poll would ask Yahoo again during an outage.
_failed_at: dict = {}

_FALLBACK_LOCK = threading.Lock()
_fallback_waiting: set = set()
_fallback_round_at: Optional[float] = None


class _Quote(NamedTuple):
    price: float
    change_pts: float
    change_pct: float
    market_state: Optional[str] = None
    extended_price: Optional[float] = None
    extended_change_pts: Optional[float] = None
    extended_change_pct: Optional[float] = None
    extended_session: Optional[str] = None
    extended_quote_time: Optional[float] = None
    regular_previous_close: Optional[float] = None
    source: str = provenance.YAHOO
    quote_time: Optional[float] = None


def _record_quote_source(conn: Any, ticker: str, source: str, price: float, columns: tuple, now: float) -> None:
    fetched = Fetched(value=price, source=source, fetched_at=now)
    provenance.record(conn, Dataset.QUOTE_SNAPSHOT, ticker, dict.fromkeys(columns, fetched))


def _quote_delay_seconds(exchange: str) -> int:
    default = 0 if exchange == "NYSE" else LIVE_STREAM_DEFAULT_QUOTE_DELAY_MINUTES
    return 60 * EXCHANGE_HOURS.get(exchange, {}).get("quote_delay_minutes", default)


def _stream_price_that_stands(conn: Any, ticker: str, quote_time: Optional[float], now: float) -> Optional[tuple]:
    """(price, its time) of a stored Live Price Stream price that is newer than another source's quote, or None when that quote is the one to store. A quote without its own time is taken to be as old as the exchange's feed delay. Once the close has had time to come through that feed the other source always wins: its close is the official one, the stream's last tick is a bid."""
    if lsedata_stream.route_for(ticker) is None:
        return None
    row = conn.execute("SELECT price, regular_quote_time FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
    if row is None or not row["price"] or row["regular_quote_time"] is None:
        return None
    exchange = ticker_exchange_from_suffix(ticker)
    delay = _quote_delay_seconds(exchange)
    if row["regular_quote_time"] <= (now - delay if quote_time is None else quote_time):
        return None
    window = session_window_utc(exchange, datetime.fromtimestamp(row["regular_quote_time"], timezone.utc))
    if window is None or now >= window[1].timestamp() + delay:
        return None
    if provenance.lookup(Dataset.QUOTE_SNAPSHOT, ticker, ("price",))["price"] != lsedata.SOURCE:
        return None
    return row["price"], row["regular_quote_time"]


def _previous_close(ticker: str, row: Any, opened: float) -> Optional[float]:
    """The close a tick of the session that opened at `opened` is compared with: taken back out of a row priced in that session, else the row's price when it was fetched after the last close had settled, else None (the row may hold a mid-session price of an earlier day)."""
    if (row["regular_quote_time"] or row["last_updated"]) >= opened:
        return None if row["change_pts"] is None else row["price"] - row["change_pts"]
    exchange = ticker_exchange_from_suffix(ticker)
    configured_delay = 60 * EXCHANGE_HOURS.get(exchange, {}).get("quote_delay_minutes", 0)
    settled = last_settled_session_close_utc(exchange).timestamp() - configured_delay + _quote_delay_seconds(exchange)
    return row["price"] if row["last_updated"] >= settled else _daily_close_before(ticker, exchange, opened)


_closes_before: Dict[tuple, float] = {}


def _daily_close_before(ticker: str, exchange: str, opened: float) -> Optional[float]:
    """The stored daily close of the session before the one that opened at `opened`; None when that bar is missing."""
    if (ticker, opened) in _closes_before:
        return _closes_before[ticker, opened]
    before = utc_to_exchange_local(last_session_open_utc(exchange, datetime.fromtimestamp(opened, timezone.utc) - timedelta(minutes=1)), exchange).date()
    # today's bar can already be stored beside it
    close = next((close for day, close in _daily_closes(ticker, 3) if day == before), None)
    # A missing bar is looked for again: it can still arrive during the session.
    if close is not None:
        for old in [key for key in _closes_before if key[0] == ticker]:
            del _closes_before[old]
        _closes_before[ticker, opened] = close
    return close


def _storable_tick(ticker: str, price: float, ts: float, row: Any, now: float, confirmed: bool = False) -> Optional[tuple]:
    """(previous close or None when no stored value is known to be one, fetch time to store) for a tick that may become the ticker's regular price, else None: only ticks of the session running now, plus the closing auction outside the US, and only while no quote fetched after the close is stored."""
    if row is None or not row["price"] or (not confirmed and abs(price / row["price"] - 1.0) > LIVE_STREAM_PRICE_TOLERANCE):
        return None
    exchange = ticker_exchange_from_suffix(ticker)
    window = session_window_utc(exchange, datetime.fromtimestamp(now, timezone.utc))
    if window is None:
        return None
    opened, closed = window[0].timestamp(), window[1].timestamp()
    auction = 0 if exchange == "NYSE" else LIVE_STREAM_AUCTION_SECONDS
    if not opened <= ts <= now + 60 or now >= closed + auction or row["last_updated"] >= closed:
        return None
    if ts <= (row["regular_quote_time"] or row["last_updated"] - _quote_delay_seconds(exchange)):
        return None
    previous_close = _previous_close(ticker, row, opened)
    # Dated before the close, so the row still counts as due for the official close.
    if not previous_close:
        # Without a known close the tick waits for Yahoo's quote, except while Yahoo does not answer for the ticker: then it is stored without a day change.
        carried_on = row["change_pts"] is None and (row["regular_quote_time"] or 0) >= opened
        if not carried_on and ticker not in _failed_at:
            return None
    return previous_close or None, min(now, closed - 1)


def store_stream_prices(ticks: dict, confirmed: bool = False) -> int:
    """Stores the newest Live Price Stream tick of each ticker ({ticker: (price, epoch)}) in one transaction; returns how many were stored. `confirmed` skips the size limits, for a large move several ticks agree on once a share split is ruled out."""
    accepted = []
    conn = None
    try:
        conn = get_connection()
        # Judged before the first write: a missing close is read from its parquet file, which must not hold the write lock.
        for ticker, (price, ts) in ticks.items():
            row = conn.execute("SELECT price, change_pts, last_updated, regular_quote_time FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
            now = time.time()
            storable = _storable_tick(ticker, price, ts, row, now, confirmed)
            if storable is None:
                continue
            previous_close, fetched_at = storable
            change_pct = 0.0 if previous_close is None else (price / previous_close - 1.0) * 100.0
            # A tick within the tolerance of a row priced against the same close carries on from it, also after a confirmed large move.
            goes_on = row["change_pts"] is not None and previous_close is not None and math.isclose(previous_close, row["price"] - row["change_pts"])
            if not confirmed and not goes_on and previous_close is not None and not _quote_is_plausible(ticker, _Quote(price, price - previous_close, change_pct, regular_previous_close=previous_close)):
                continue
            accepted.append((ticker, price, previous_close, ts, fetched_at))
        for ticker, price, previous_close, ts, fetched_at in accepted:
            _upsert_price(conn, ticker, ticker, price, previous_close, lsedata.SOURCE, ts, fetched_at)
        conn.commit()
    finally:
        if conn:
            conn.close()
    return len(accepted)


def upsert_live_price(ticker: str, name: str, price: Any, prev_close: Any, conn: Any = None, source: str = provenance.YAHOO,
                      quote_time: Optional[float] = None) -> None:
    """Shares a price another engine already fetched for its own use instead of it being discarded; keeps an existing name if one is already on record. quote_time is the price's own time when the caller has it, else the row's quote time is cleared rather than left beside a newer price. A write made while the ticker's regular session is open ends any pre/post tick still on the row. It clears market_state (except on an exchange's session proxy, which only fetch_and_save_pulse sets): the caller has no Yahoo session state, and the label of an earlier fetch would contradict the new price. With no conn, a write that hits a lock or disk I/O error is retried later and never replaces a newer row."""
    if price is None or not prev_close:
        return
    if ticker.endswith("=X") and (not math.isfinite(float(price)) or price <= 0):
        return
    fetched_at = time.time()

    def store(target: Any) -> None:
        if _stream_price_that_stands(target, ticker, quote_time, fetched_at) is None:
            _upsert_price(target, ticker, name, price, prev_close, source, quote_time, fetched_at, regular_session)
            target.commit()

    def write() -> None:
        own = None
        try:
            own = get_connection()
            if replaying_deferred_write():
                own.execute("BEGIN IMMEDIATE")
                if _row_is_newer(own, ticker, fetched_at, quote_time):
                    return
            store(own)
        except sqlite3.OperationalError as e:
            # A failed commit may have stored the row; the newer-wins guard makes a second run harmless.
            e.commit_outcome_unknown = False
            raise
        finally:
            if own:
                own.close()

    try:
        # Read once: a retry may run after the session has closed.
        regular_session = _in_regular_session(ticker)
        if conn is not None:
            store(conn)
            return
        write_or_defer(f"live price {ticker}", write, latest_key=f"live price {ticker}", value_time=quote_time)
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to upsert live price for %s: %s", ticker, e)


def _row_is_newer(conn: Any, ticker: str, fetched_at: float, quote_time: Optional[float]) -> bool:
    row = conn.execute("SELECT last_updated, regular_quote_time FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
    if row is None:
        return False
    if (row["last_updated"] or 0) > fetched_at:
        return True
    return quote_time is not None and (row["regular_quote_time"] or 0) > quote_time


def _in_regular_session(ticker: str) -> bool:
    return is_exchange_open(resolve_ticker_exchange(ticker, registry_exchange_map=cached_registry_exchange_map(), suffix_only=True))


def _upsert_price(conn: Any, ticker: str, name: str, price: Any, prev_close: Any, source: str, quote_time: Optional[float], fetched_at: float,
                  regular_session: Optional[bool] = None) -> None:
    if regular_session is None:
        regular_session = _in_regular_session(ticker)
    change_pts = None if prev_close is None else price - prev_close
    change_pct = None if prev_close is None else (change_pts / prev_close) * 100.0
    conn.execute('''
        INSERT INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, regular_quote_time)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ticker) DO UPDATE SET
            name = COALESCE(market_pulse_cache.name, excluded.name),
            price = excluded.price,
            change_pts = excluded.change_pts,
            change_pct = excluded.change_pct,
            is_positive = excluded.is_positive,
            last_updated = excluded.last_updated,
            regular_quote_time = excluded.regular_quote_time,
            market_state = CASE WHEN ? THEN market_pulse_cache.market_state ELSE NULL END
    ''', (ticker, name, price, change_pts, change_pct, None if change_pts is None else int(change_pts >= 0), fetched_at, quote_time,
          int(ticker in MARKET_STATUS_PROXY.values())))
    if regular_session:
        conn.execute(
            "UPDATE market_pulse_cache SET extended_price = NULL, extended_change_pts = NULL, extended_change_pct = NULL, "
            "extended_session = NULL, extended_quote_time = NULL WHERE ticker = ?", (ticker,))
    _record_quote_source(conn, ticker, source, price, ("price", "extended_price") if regular_session else ("price",), fetched_at)
    _rearm_stale_alert(conn, ticker)
    # The rate that values holdings has its own sources (YahooEngine.get_fx_rate()); a stand-in tile price never feeds it.
    if ticker.endswith("=X") and source == provenance.YAHOO:
        upsert_fx_quote(ticker, float(price), fetched_at, conn=conn)


def clear_stale_extended_quotes() -> int:
    """Rows that are not refreshed after a new regular session opens would otherwise serve the previous session's pre/post quote beside today's regular quote; a tick without its own time is judged by the row's last_updated."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ticker, COALESCE(extended_quote_time, last_updated) AS quote_time FROM market_pulse_cache "
            "WHERE extended_quote_time IS NOT NULL OR extended_session IS NOT NULL OR extended_price IS NOT NULL")
        rows = cursor.fetchall()
        registry = cached_registry_exchange_map()
        opens: dict = {}
        stale = []
        for row in rows:
            exchange = resolve_ticker_exchange(row["ticker"], registry_exchange_map=registry, suffix_only=True)
            if exchange not in opens:
                opens[exchange] = last_session_open_utc(exchange).timestamp()
            if row["quote_time"] < opens[exchange]:
                stale.append((row["ticker"], row["quote_time"]))
        if not stale:
            return 0
        cursor.executemany(
            "UPDATE market_pulse_cache SET extended_price = NULL, extended_change_pts = NULL, extended_change_pct = NULL, "
            "extended_session = NULL, extended_quote_time = NULL WHERE ticker = ? AND COALESCE(extended_quote_time, last_updated) = ?", stale)
        conn.commit()
        logger.info("[MARKET PULSE] Cleared the previous session's extended quote on %d row(s)", len(stale))
        return len(stale)
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to clear stale extended quotes: %s", e)
        return 0
    finally:
        if conn:
            conn.close()


def _alert_stale_tickers(prior_last_updated: dict, conn: Any) -> None:
    """One warning per batch naming the tickers whose price has had no update for over _STALE_ALERT_THRESHOLD_SECONDS of their own exchange's open session ({ticker: age epoch before this fetch}). Presence ledger: a ticker is named once, its alert_state row is kept alive while it keeps failing and deleted by its next price write, never re-armed by the calendar day."""
    now = datetime.now(timezone.utc)
    overdue: dict = {}
    for ticker, last_updated in prior_last_updated.items():
        if last_updated <= 0 or ticker in get_index_tickers():
            continue
        exchange = ticker_exchange_from_suffix(ticker)
        if not is_trading_session(exchange):
            continue
        age = now.timestamp() - max(last_updated, last_session_open_utc(exchange).timestamp())
        if age > _STALE_ALERT_THRESHOLD_SECONDS:
            overdue[ticker] = round(age / 60)
    if not overdue:
        return
    today = now.date().isoformat()
    warned = {row["ticker"] for row in conn.execute("SELECT ticker FROM alert_state WHERE engine = ?", (_STALE_PRICE_ENGINE,))}
    new = sorted(set(overdue) - warned)
    conn.executemany(
        "INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(engine, ticker) DO UPDATE SET state_date = excluded.state_date",
        [(_STALE_PRICE_ENGINE, ticker, now.strftime("%Y-%m-%d %H:%M:%S"), today) for ticker in overdue],
    )
    if new:
        shown = ", ".join(f"{t} ({overdue[t]} min)" for t in new[:_STALE_ALERT_MAX_TICKERS])
        extra = f" and {len(new) - _STALE_ALERT_MAX_TICKERS} more" if len(new) > _STALE_ALERT_MAX_TICKERS else ""
        notification_engine.notify(
            "stale_price_alert", "Warning",
            f"No live price update for {len(new)} ticker(s) while their exchange is open: {shown}{extra}. The price fetch is failing; the last known price stays on show, marked stale.",
            level="warning", conn=conn,
        )


def _rearm_stale_alert(conn: Any, ticker: str) -> None:
    conn.execute("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", (_STALE_PRICE_ENGINE, ticker))


def _quote_from_snapshot(ticker: str, snapshot: dict, t_daily: pd.DataFrame, source: str) -> _Quote:
    current_price = float(snapshot['regular_price'])
    market_state = snapshot.get('market_state')

    regular_change = regular_change_from_snapshot(snapshot, ticker)
    if regular_change is not None:
        change_pts, change_pct = regular_change
    else:
        prev_close = float(t_daily['Close'].iloc[-1])
        change_pts = current_price - prev_close
        change_pct = (change_pts / prev_close) * 100.0 if prev_close else 0.0

    extended = extended_quote_from_snapshot(snapshot)
    extended_session = extended["session"] if extended else None
    extended_fields = (extended["price"], extended["change"], extended["change_pct"]) if extended else (None, None, None)
    extended_time = extended["time"] if extended else None

    raw_prev_close = snapshot.get('regular_previous_close')
    return _Quote(current_price, change_pts, change_pct, market_state, *extended_fields, extended_session, extended_time,
                  float(raw_prev_close) if raw_prev_close is not None else None, source, snapshot.get('regular_market_time'))


def _quote_from_daily_close(t_daily: pd.DataFrame) -> _Quote:
    """Daily-priced instrument (e.g. mutual fund): no live intraday feed exists, so there's no prepost tick to leak."""
    current_price = float(t_daily['Close'].iloc[-1])
    prev_close = float(t_daily['Close'].iloc[-2]) if len(t_daily) >= 2 else current_price
    change_pts = current_price - prev_close
    change_pct = (change_pts / prev_close) * 100.0 if not pd.isna(prev_close) and prev_close != 0 else 0.0
    return _Quote(current_price, change_pts, change_pct)


def _quote_from_live_feed(ticker: str, t_daily: pd.DataFrame, t_live: pd.DataFrame,
                          registry_exchange_map: dict) -> Optional[_Quote]:
    # Quote snapshot failed but a live intraday feed exists — its last bar was fetched
    # with prepost=True, so it's only safe to treat as "the price" while the exchange
    # is confirmed in regular session right now. Outside regular hours that same feed
    # can only be a pre/post-market tick, which must never land in the settled
    # price/change_pts/change_pct columns (see AGENTS.md "never mix session data").
    session = reported_session(ticker)
    if session is not None:
        judged_by = f"Yahoo's reported window ending {session[1]} {session[0]}"
        in_regular_session = reported_window_open(*session)
    else:
        judged_by = resolve_ticker_exchange(ticker, registry_exchange_map=registry_exchange_map, suffix_only=True)
        in_regular_session = is_exchange_open(judged_by)
    if not in_regular_session:
        logger.warning(
            "Skipping price/change update for %s: quote snapshot unavailable and %s "
            "isn't in regular session — the only available tick could be pre/post-market.",
            ticker, judged_by,
        )
        return None

    current_price = float(t_live['Close'].iloc[-1])
    daily_date = t_daily.index[-1].date()
    if session is not None:
        bar_forming = reported_bar_still_forming(daily_date, *session)
    else:
        bar_forming = is_daily_bar_still_forming(daily_date, t_live.index[-1].date(), True)
    if bar_forming and len(t_daily) >= 2:
        prev_close = float(t_daily['Close'].iloc[-2])
        prev_close_date = t_daily.index[-2].date()
    else:
        prev_close = float(t_daily['Close'].iloc[-1])
        prev_close_date = t_daily.index[-1].date()

    # Yahoo's daily chart-history endpoint can silently drop rows out of the
    # middle of the requested window for some symbols (seen on ^KS200: period="5d"
    # returned only 2 rows with a 6-day gap between them, even once the endpoint
    # "caught up" and its last row again matched today) — checking only the
    # feed's last date isn't enough once it re-includes today, since the row
    # actually used as prev_close can still be several sessions further back.
    # When that row is implausibly old next to the live feed, prefer the
    # quoteSummary endpoint's own previousClose (a separate Yahoo endpoint, not
    # similarly affected) instead.
    if (t_live.index[-1].date() - prev_close_date).days > 3:
        info = yahoo_engine.get_ticker_info(ticker)
        info_prev_close = info.get("regularMarketPreviousClose") if info else None
        if info_prev_close:
            prev_close = float(info_prev_close)

    change_pts = current_price - prev_close
    change_pct = (change_pts / prev_close) * 100.0 if not pd.isna(prev_close) and prev_close != 0 else 0.0
    return _Quote(current_price, change_pts, change_pct, quote_time=t_live.index[-1].timestamp())


def _derive_quote(ticker: str, t_daily: pd.DataFrame, t_live: pd.DataFrame,
                  registry_exchange_map: dict, mutual_fund: bool = False) -> Optional[_Quote]:
    # Yahoo's quote snapshot of a fund carries the NAV before the newest one in its daily history, so a fund is priced from that history
    if mutual_fund:
        return _quote_from_daily_close(t_daily)
    # Session (regular/pre/post) always comes from Yahoo's own marketState, never guessed from the clock.
    fetched = router.get(Dataset.QUOTE_SNAPSHOT, ticker, purpose="store")
    if fetched and fetched.value.get('regular_price') is not None:
        return _quote_from_snapshot(ticker, fetched.value, t_daily, fetched.source)
    if t_live.empty:
        return _quote_from_daily_close(t_daily)
    return _quote_from_live_feed(ticker, t_daily, t_live, registry_exchange_map)


def _quote_is_plausible(ticker: str, quote: _Quote, t_daily: Optional[pd.DataFrame] = None) -> bool:
    if ticker.endswith("=X") and (not math.isfinite(quote.price) or quote.price <= 0):
        return False
    if abs(quote.change_pct) > 50.0 and not ticker.startswith("^"):
        daily_closes = [(d.date().isoformat(), round(float(c), 4)) for d, c in t_daily['Close'].tail(2).items()] if t_daily is not None else []
        logger.warning(
            "Skipping %s: implausible daily change %.1f%% (possible split mismatch); price=%s change=%s "
            "regular_previous_close=%s market_state=%s daily_closes=%s",
            ticker, quote.change_pct, quote.price, quote.change_pts,
            quote.regular_previous_close, quote.market_state, daily_closes,
        )
        return False
    return True


def _with_stored_nav(ticker: str, answer: pd.DataFrame) -> pd.DataFrame:
    """The fund's stored history when it ends on a later day than Yahoo's answer, which can be hours old (get_price_history() caches it) and miss a NAV the nightly download has stored."""
    from helpers.price_history_helpers import load_daily_close  # imports data_engine, which imports the market modules

    stored = load_daily_close(ticker, read_only=True, tail=5)
    if stored is None or stored.empty or stored.index[-1].date() <= answer.index[-1].date():
        return answer
    return stored.to_frame("Close")


def _download_frames(tickers: List[str]) -> tuple[dict, dict, set]:
    if not tickers:
        return {}, {}, set()
    daily_dfs = yahoo_engine.get_price_history(tickers, period="5d", interval="1d")
    mutual_funds = get_mutual_fund_tickers(tickers)
    for fund in mutual_funds:
        answer = daily_dfs.get(fund)
        if answer is not None and not answer.dropna(subset=["Close"]).empty:
            daily_dfs[fund] = _with_stored_nav(fund, answer.dropna(subset=["Close"]))
    if _shutting_down.is_set():
        return {}, {}, set()
    intraday_targets = [t for t in tickers if t not in mutual_funds]
    live_dfs = yahoo_engine.get_intraday(intraday_targets, period="2d", interval="2m", prepost=True) if intraday_targets else {}
    return daily_dfs, live_dfs, set(mutual_funds)


def _load_cache_ages(cursor: Any, tickers: List[str]) -> dict:
    """One query for every ticker's cached age, avoiding N+1 lookups."""
    last_updated: dict = {}
    if tickers:
        placeholders = ','.join('?' for _ in tickers)
        cursor.execute(
            f"SELECT ticker, last_updated FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            tickers,
        )
        for row in cursor.fetchall():
            last_updated[row['ticker']] = row['last_updated']
    return last_updated


def _frames_for_ticker(ticker: str, daily_dfs: dict, live_dfs: dict, index_tickers: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    t_daily: pd.DataFrame = daily_dfs.get(ticker, pd.DataFrame())
    t_live: pd.DataFrame = live_dfs.get(ticker, pd.DataFrame())

    if not t_daily.empty:
        t_daily = t_daily.dropna(subset=['Close'])
    if not t_live.empty:
        t_live = t_live.dropna(subset=['Close'])

    if t_daily.empty and ticker not in index_tickers and not _fetch_time_is_up():
        fb = yahoo_engine.get_single_ticker_history(ticker, period="5d")
        if fb is not None and not fb.empty:
            fb = fb.dropna(subset=['Close'])
            if not fb.empty:
                t_daily = fb

    # The bar of a public holiday would become the previous close of the next session's quote.
    return drop_closed_day_bars(ticker, t_daily), t_live


def _seed_unfetched_ticker(cursor: Any, ticker: str, index_tickers: dict) -> None:
    """A failed fetch leaves a stored price and its age untouched; only a ticker with no row yet gets an empty one."""
    cursor.execute(
        "INSERT INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) VALUES (?, ?, 0.0, 0.0, 0.0, 1, 0) "
        "ON CONFLICT(ticker) DO NOTHING",
        (ticker, index_tickers.get(ticker, ticker)),
    )


def _write_pulse_row(cursor: Any, conn: Any, ticker: str, name: str, quote: _Quote, current_time: float) -> None:
    source = quote.source
    newer = _stream_price_that_stands(conn, ticker, quote.quote_time, time.time())
    if newer is not None:
        previous_close = quote.price - quote.change_pts
        quote = quote._replace(price=newer[0], change_pts=newer[0] - previous_close, change_pct=(newer[0] / previous_close - 1.0) * 100.0 if previous_close else 0.0,
                               source=lsedata.SOURCE, quote_time=newer[1])
        # Not yet the official close: the row stays due for it.
        current_time = min(current_time, session_window_utc(ticker_exchange_from_suffix(ticker), datetime.fromtimestamp(newer[1], timezone.utc))[1].timestamp() - 1)
    cursor.execute('''
        INSERT INTO market_pulse_cache
        (ticker, name, price, change_pts, change_pct, is_positive, last_updated,
         market_state, extended_price, extended_change_pts, extended_change_pct, extended_session, extended_quote_time,
         regular_quote_time, market_state_updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ticker) DO UPDATE SET
            name = excluded.name,
            price = excluded.price,
            change_pts = excluded.change_pts,
            change_pct = excluded.change_pct,
            is_positive = excluded.is_positive,
            last_updated = excluded.last_updated,
            market_state = COALESCE(excluded.market_state, market_pulse_cache.market_state),
            extended_price = excluded.extended_price,
            extended_change_pts = excluded.extended_change_pts,
            extended_change_pct = excluded.extended_change_pct,
            extended_session = excluded.extended_session,
            extended_quote_time = excluded.extended_quote_time,
            regular_quote_time = excluded.regular_quote_time,
            market_state_updated_at = COALESCE(excluded.market_state_updated_at, market_pulse_cache.market_state_updated_at)
    ''', (ticker, name, quote.price, quote.change_pts, quote.change_pct, int(quote.change_pts >= 0), current_time,
          quote.market_state, quote.extended_price, quote.extended_change_pts, quote.extended_change_pct,
          quote.extended_session, quote.extended_quote_time, quote.quote_time,
          current_time if quote.market_state is not None else None))
    _record_quote_source(conn, ticker, quote.source, quote.price, ("price",), current_time)
    _record_quote_source(conn, ticker, source, quote.price, ("extended_price",), current_time)
    _rearm_stale_alert(conn, ticker)
    if ticker.endswith("=X"):
        upsert_fx_quote(ticker, quote.price, time.time(), conn=conn)


def _thin_points(points: list) -> list:
    """Evenly spaced subset of at most SPARKLINE_MAX_POINTS that always keeps the first and the newest point."""
    if len(points) <= SPARKLINE_MAX_POINTS:
        return points
    last = len(points) - 1
    return [points[round(i * last / (SPARKLINE_MAX_POINTS - 1))] for i in range(SPARKLINE_MAX_POINTS)]


def _write_sparkline(cursor: Any, ticker: str, t_live: pd.DataFrame) -> None:
    # Full replace, not append — the mini sparkline is inherently "today's session".
    try:
        cursor.execute("DELETE FROM market_pulse_sparkline WHERE ticker = ?", (ticker,))
        points = _thin_points([(idx.timestamp(), float(val)) for idx, val in t_live['Close'].dropna().items()])
        cursor.executemany(
            "INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES (?, ?, ?)",
            [(ticker, ts, price) for ts, price in points],
        )
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to write sparkline for %s: %s", ticker, e)


def _gilt_fallback(parquet_path: Any) -> Optional[Fetched]:
    """The newest stored close of a finished session, as_of its London close: LSE Data's before the Bank of England's, whose series is on another basis (3-10 bp below the FT's). A row of a session still running would date the tile in the future and stop the FT from being asked again."""
    closes, source = yields.recent_closes(yields.UK10Y), yields.SOURCE
    if closes.empty:
        if not parquet_path.exists():
            return None
        try:
            closes, source = pd.read_parquet(parquet_path)["Close"].dropna(), GILT_ARCHIVE_SOURCE
        except Exception as ex:
            logger.error("Failed to read Parquet fallback for market pulse: %s", ex)
            return None
    now = time.time()
    while not closes.empty:
        as_of = session_close_utc(GILT_EXCHANGE, closes.index[-1].date()).timestamp()
        if as_of <= now:
            return Fetched(value=float(closes.iloc[-1]), source=source, fetched_at=now, as_of=as_of)
        closes = closes.iloc[:-1]
    return None


def _append_gilt_sparkline(cursor: Any, price: float, now: float) -> None:
    # FT offers one snapshot per fetch and no intraday series, so today's line is built from our own readings.
    ticker = GILT_TICKER
    day_start = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    cursor.execute(
        "SELECT ts, price FROM market_pulse_sparkline WHERE ticker = ? AND ts >= ? ORDER BY ts",
        (ticker, day_start),
    )
    points = _thin_points([(row['ts'], row['price']) for row in cursor.fetchall()] + [(now, price)])
    cursor.execute("DELETE FROM market_pulse_sparkline WHERE ticker = ?", (ticker,))
    cursor.executemany(
        "INSERT INTO market_pulse_sparkline (ticker, ts, price) VALUES (?, ?, ?)",
        [(ticker, ts, value) for ts, value in points],
    )


def _gilt_day(epoch: float) -> date:
    return utc_to_exchange_local(datetime.fromtimestamp(epoch, timezone.utc), GILT_EXCHANGE).date()


def _gilt_session_of_reading(epoch: float) -> date:
    """The last session opened when the reading was taken: one from before the open belongs to the day before."""
    return _gilt_day(last_session_open_utc(GILT_EXCHANGE, datetime.fromtimestamp(epoch, timezone.utc)).timestamp())


def _store_gilt(cursor: Any, name: str, reading: Fetched, change_pts: Optional[float]) -> None:
    previous = None if change_pts is None else reading.value - change_pts
    cursor.execute('''
        INSERT OR REPLACE INTO market_pulse_cache
        (ticker, name, price, change_pts, change_pct, is_positive, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (GILT_TICKER, name, reading.value, change_pts, change_pts / previous * 100.0 if previous else None,
          None if change_pts is None else int(change_pts >= 0), reading.as_of))
    provenance.record(cursor.connection, Dataset.QUOTE_SNAPSHOT, GILT_TICKER, {"price": reading})


def _save_gilt_pulse(cursor: Any, index_tickers: dict, current_time: float) -> None:
    """Without an FT reading the stored one stays with its own time; a stored daily close replaces it only once that close is from a later session, and has no change or direction."""
    try:
        name = index_tickers.get(GILT_TICKER, "UK 10Y Gilt")
        quote = GiltDataService().fetch_live_ft_quote()
        if quote is not None:
            _store_gilt(cursor, name, Fetched(value=quote[0], source=provenance.YAHOO, fetched_at=current_time, as_of=current_time), quote[1])
            _append_gilt_sparkline(cursor, quote[0], current_time)
            return
        # An honest old time makes every page poll ask again
        hold_back([GILT_TICKER])
        row = cursor.execute("SELECT price, last_updated FROM market_pulse_cache WHERE ticker = ?", (GILT_TICKER,)).fetchone()
        priced = row is not None and bool(row["price"])
        fallback = _gilt_fallback(HISTORICAL_DIR / "UK_GILT_BASELINE.parquet")
        if fallback is not None and (not priced or _gilt_session_of_reading(row["last_updated"]) < _gilt_day(fallback.as_of)):
            logger.info("No FT gilt yield; showing the %s close of %s.", fallback.source, _gilt_day(fallback.as_of))
            _store_gilt(cursor, name, fallback, None)
        elif not priced:
            cursor.execute("UPDATE market_pulse_cache SET last_updated = 0 WHERE ticker = ?", (GILT_TICKER,))
    except Exception as ex:
        logger.error("[MARKET PULSE BACKGROUND] FT Gilt pipeline execution failed: %s", ex)


def _skip_recent_failures(tickers: List[str]) -> List[str]:
    retry_seconds = load_config()["PERFORMANCE"]["CACHE_REFRESH_RETRY_SECONDS"]
    now = time.monotonic()
    with _PENDING_LOCK:
        for ticker in [t for t, failed in _failed_at.items() if now - failed >= retry_seconds]:
            del _failed_at[ticker]
        return [t for t in tickers if t not in _failed_at]


def _request_fallback_quotes(tickers: List[str]) -> None:
    """Hands tickers Yahoo did not answer to the background worker that asks the next source, at most one round per DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS; tickers missed between two rounds wait for the next one. No caller waits for the answer."""
    wanted = router.background_tickers(Dataset.QUOTE_SNAPSHOT, tickers)
    if not wanted:
        return
    with _FALLBACK_LOCK:
        _fallback_waiting.update(wanted)
        if _fallback_round_at is not None and time.monotonic() - _fallback_round_at < DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS:
            return
    request_cache_refresh("quote_fallback", _run_fallback_round)


class BackupPrice(NamedTuple):
    price: float
    previous_close: Optional[float]
    source: str
    confirmed_at: Optional[float] = None    # time of the newest tick of a large move that is not stored yet (LivePriceStream.confirmed_moves())


def backup_prices(tickers: List[str]) -> Dict[str, BackupPrice]:
    """For an alert scan without Yahoo prices: asks the background source now (at most one round per DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS), then gives the stored prices of any source but Yahoo that are at most PRICE_ALERT_BACKUP_MAX_AGE_SECONDS old. Job threads only: the round can take a minute."""
    wanted = router.background_tickers(Dataset.QUOTE_SNAPSHOT, tickers)
    if wanted:
        with _FALLBACK_LOCK:
            due = _fallback_round_at is None or time.monotonic() - _fallback_round_at >= DATA_SOURCE_QUOTE_FALLBACK_INTERVAL_SECONDS
            _fallback_waiting.update(wanted)
        if due:
            await_cache_refresh("quote_fallback", _run_fallback_round)
    oldest = time.time() - PRICE_ALERT_BACKUP_MAX_AGE_SECONDS
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"SELECT ticker, price, change_pts FROM market_pulse_cache WHERE price > 0 AND COALESCE(regular_quote_time, last_updated) >= ? AND ticker IN ({','.join('?' * len(tickers))})",
            (oldest, *tickers)).fetchall()
    finally:
        if conn:
            conn.close()
    found = {}
    for row in rows:
        source = provenance.lookup(Dataset.QUOTE_SNAPSHOT, row["ticker"], ("price",))["price"]
        if source != provenance.YAHOO:
            found[row["ticker"]] = BackupPrice(row["price"], None if row["change_pts"] is None else row["price"] - row["change_pts"], source)
    return found


def _needed_since(ticker: str, outage_start: float) -> Optional[float]:
    """The epoch a price must be newer than; None when no fallback is due whatever its age."""
    if has_reported_session(ticker):
        session_open, last_close = quote_session_floor(ticker)
        return outage_start if session_open else last_close
    if not is_trading_session(_FALLBACK_EXCHANGE):
        return None
    opened = last_session_open_utc(_FALLBACK_EXCHANGE).timestamp()
    return outage_start if time.time() - opened >= DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS else None


def _fallback_due(tickers: List[str]) -> List[str]:
    """Tickers whose cached price still needs a fallback: over two refresh intervals old while their session is open (one failed Yahoo call is not an outage). Judged on the calendar, since the cached Yahoo session state is as old as the outage. Outside the regular session, and for DATA_SOURCE_QUOTE_OPEN_GRACE_SECONDS after its open, no US listing is due, because the source's price is then, or can still be, an extended-hours trade; a future or currency pair, which has no extended session, is due when its price predates its last close."""
    outage_start = time.time() - 2 * int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    needed_since = {ticker: _needed_since(ticker, outage_start) for ticker in tickers}
    conn = None
    try:
        conn = get_connection()
        ages = _load_cache_ages(conn.cursor(), tickers)
    finally:
        if conn:
            conn.close()
    return [t for t in tickers if needed_since[t] is not None and ages.get(t, 0) < needed_since[t]]


def _stored_quote(ticker: str) -> Optional[futures.StoredQuote]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT price, change_pts, last_updated FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()
    finally:
        if conn:
            conn.close()
    if row is None or not row["price"] or row["change_pts"] is None:
        return None
    source = provenance.lookup(Dataset.QUOTE_SNAPSHOT, ticker, ("price",))["price"]
    return futures.StoredQuote(row["price"], row["price"] - row["change_pts"], row["last_updated"], source)


def _daily_closes(ticker: str, count: int) -> List[tuple]:
    """The newest `count` stored daily closes as (date, close), oldest first."""
    from helpers.price_history_helpers import load_daily_close  # imports data_engine, which imports the market modules

    closes = load_daily_close(ticker, read_only=True, tail=count)
    return [] if closes is None else [(at.date(), float(close)) for at, close in closes.items()]


def _last_daily_close(ticker: str) -> Optional[tuple]:
    return next(iter(_daily_closes(ticker, 1)), None)


def _store_hourly_future(ticker: str) -> bool:
    """The last stand-in for a future: the one price Yahoo gives a signed-out visitor about every hour, stored with its own time, so its age shows and a better source is still asked. Yahoo's change beside it belongs to another moment, so there is none."""
    snapshot = yahoo_engine.get_quote_snapshot(ticker)
    price, traded_at = (snapshot or {}).get("regular_price"), (snapshot or {}).get("regular_market_time")
    if not price or traded_at is None:
        return False
    conn = None
    try:
        conn = get_connection()
        stored = conn.execute(
            "UPDATE market_pulse_cache SET price = ?, change_pts = NULL, change_pct = NULL, is_positive = NULL, last_updated = ?, regular_quote_time = ?, market_state = NULL "
            "WHERE ticker = ? AND COALESCE(regular_quote_time, last_updated) < ?", (float(price), traded_at, traded_at, ticker, traded_at)).rowcount > 0
        if stored:
            _record_quote_source(conn, ticker, provenance.YAHOO, float(price), ("price",), time.time())
        conn.commit()
        return stored
    finally:
        if conn:
            conn.close()


def _run_fallback_round() -> bool:
    global _fallback_round_at
    with _FALLBACK_LOCK:
        waiting = sorted(_fallback_waiting)
        _fallback_waiting.clear()
    due = _fallback_due(waiting)
    if not due:
        return True
    with _FALLBACK_LOCK:
        _fallback_round_at = time.monotonic()
    found = router.get_background(Dataset.QUOTE_SNAPSHOT, due)
    written = 0
    for ticker, fetched in found.items():
        snapshot = fetched.value
        price, previous_close = snapshot["regular_price"], snapshot["regular_previous_close"]
        if ticker.endswith("=F"):
            converted = futures.on_yahoo_contract(ticker, price, previous_close, _stored_quote(ticker), _last_daily_close(ticker))
            if converted is None:
                continue
            price, previous_close = converted
        quote = _Quote(price, price - previous_close, snapshot["regular_change_pct"], regular_previous_close=previous_close, source=fetched.source)
        # A Yahoo quote written while the round ran is newer than the one this round asked for.
        if not _fallback_due([ticker]) or not _quote_is_plausible(ticker, quote):
            continue
        upsert_live_price(ticker, ticker, quote.price, quote.regular_previous_close, source=fetched.source, quote_time=snapshot["regular_market_time"])
        written += 1
    for ticker in due:
        if ticker.endswith("=F") and _fallback_due([ticker]):
            _store_hourly_future(ticker)
    logger.info("[MARKET PULSE] Background source quotes: %d of %d ticker(s) Yahoo did not answer were priced", written, len(due))
    return True


def end_fetches() -> None:
    """Lets the running fetch end after its current Yahoo call and starts no other; the web server waits for it on shutdown."""
    _shutting_down.set()


def _fetch_time_is_up() -> bool:
    return _shutting_down.is_set() or time.monotonic() >= _fetch_ends_at


def fetch_and_save_pulse(tickers_to_fetch: List[str], wait_seconds: Optional[float] = None) -> bool:
    """Fetches live ticks from Yahoo Finance and saves to DB; UK10YG is sourced exclusively from FT.com. While another fetch runs, the tickers are queued for that fetch to take after its own batch instead of being dropped (one poll fires a held and a Markets refresh at once). With wait_seconds a caller that needs the quotes waits up to that long for the running fetch, which has taken its tickers by the time it lets go; True when the tickers were fetched, False when they were only queued. A ticker asked for again after the running fetch already took it counts as fetched (its quote is seconds old) and is not fetched twice. A caller that waits also asks Yahoo again for a ticker held back after a failed fetch. After MARKET_PULSE_FETCH_LIMIT_SECONDS the fetch starts no further batch and the tickers queued meanwhile wait for the next call; the caller's own tickers are in the first batch, so it gets True. On shutdown the fetch asks for no further ticker and returns False."""
    global _fetch_ends_at
    with _PENDING_LOCK:
        if wait_seconds is not None:
            for ticker in tickers_to_fetch:
                _failed_at.pop(ticker, None)
        _pending_tickers.update(tickers_to_fetch)
    ends_at = None
    while True:
        acquired = _FETCH_LOCK.acquire(blocking=False) or (wait_seconds is not None and _FETCH_LOCK.acquire(timeout=wait_seconds))
        if not acquired:
            # A second pass for late arrivals: this call's own tickers are already fetched.
            if ends_at is not None:
                return True
            logger.info("[MARKET PULSE] A fetch is running; %d ticker(s) queued for it", len(tickers_to_fetch))
            return False
        try:
            fetched: set = set()
            ends_at = ends_at or time.monotonic() + MARKET_PULSE_FETCH_LIMIT_SECONDS
            _fetch_ends_at = ends_at
            while not _fetch_time_is_up():
                with _PENDING_LOCK:
                    batch = sorted(_pending_tickers - fetched)
                    _pending_tickers.clear()
                if not batch:
                    break
                _fetch_batch(batch)
                fetched.update(batch)
        finally:
            _fetch_ends_at = math.inf
            _FETCH_LOCK.release()
        if _shutting_down.is_set():
            return False
        with _PENDING_LOCK:
            if not _pending_tickers:
                return True
            if time.monotonic() >= ends_at:
                logger.info("[MARKET PULSE] Fetch hit its time limit; %d ticker(s) wait for the next one", len(_pending_tickers))
                return True


def hold_back(tickers: List[str]) -> None:
    """Yahoo gave nothing for these tickers: no poll asks for them again before CACHE_REFRESH_RETRY_SECONDS, and a streamed price needs no Yahoo close beside it."""
    now = time.monotonic()
    with _PENDING_LOCK:
        _failed_at.update(dict.fromkeys(tickers, now))


def _fetch_batch(tickers_to_fetch: List[str]) -> None:
    conn = None
    handle_gilt = bool(_skip_recent_failures([t for t in tickers_to_fetch if t == GILT_TICKER]))
    tickers_to_fetch = _skip_recent_failures([t for t in tickers_to_fetch if t != GILT_TICKER])
    with_bars: set = set()
    answered: set = set()
    try:
        index_tickers = get_index_tickers()

        registry_exchange_map = build_registry_exchange_map()
        daily_dfs, live_dfs, mutual_funds = _download_frames(tickers_to_fetch)

        if _shutting_down.is_set():
            return
        conn = get_connection()
        cursor = conn.cursor()
        current_time: float = time.time()
        existing_last_updated = _load_cache_ages(cursor, tickers_to_fetch)

        for ticker in tickers_to_fetch:
            if _shutting_down.is_set():
                return
            try:
                t_daily, t_live = _frames_for_ticker(ticker, daily_dfs, live_dfs, index_tickers)
                if _shutting_down.is_set():
                    return

                if t_daily.empty:
                    # No daily data at all — transient outage or genuinely invalid ticker.
                    _seed_unfetched_ticker(cursor, ticker, index_tickers)
                    if ticker.endswith("=F") and not router.background_tickers(Dataset.QUOTE_SNAPSHOT, [ticker]):
                        conn.commit()
                        _store_hourly_future(ticker)
                    continue
                with_bars.add(ticker)

                quote = _derive_quote(ticker, t_daily, t_live, registry_exchange_map, ticker in mutual_funds)
                if quote is not None:
                    answered.add(ticker)
                    if not _quote_is_plausible(ticker, quote, t_daily):
                        continue
                    _write_pulse_row(cursor, conn, ticker, index_tickers.get(ticker, ticker), quote, current_time)

                # Skipped when t_live is empty (market closed) so the last session's line persists
                # instead of being wiped, per the Markets page's "flat/last-known when closed" spec.
                if not t_live.empty:
                    _write_sparkline(cursor, ticker, t_live)

            except Exception as e:
                logger.error("[MARKET PULSE BACKGROUND] Error processing %s: %s", ticker, e)
            finally:
                conn.commit()

        if _shutting_down.is_set():
            return
        if handle_gilt:
            _save_gilt_pulse(cursor, index_tickers, current_time)

        conn.commit()
        _alert_stale_tickers({t: existing_last_updated.get(t, 0) for t in tickers_to_fetch if t not in answered}, conn)
        conn.commit()
    except Exception as e:
        logger.error("[MARKET PULSE BACKGROUND] Batch download failed: %s", e)
    finally:
        if conn:
            conn.close()
        # On shutdown not every ticker was asked, and a fallback round would run on a thread the exit waits for.
        if not _shutting_down.is_set():
            hold_back([t for t in tickers_to_fetch if t not in with_bars])
            try:
                _request_fallback_quotes([t for t in tickers_to_fetch if t not in answered])
            except Exception as e:
                logger.error("[MARKET PULSE] Background source quotes could not be queued: %s", e)
