# GUI name: "Market Pulse"; its scheduled job is "Extended-Hours Quote Refresh". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any, List, NamedTuple, Optional

import pandas as pd

from notifications import notification_engine
from config import HISTORICAL_DIR
from db.database import get_connection, get_mutual_fund_tickers
from db.helpers import upsert_fx_quote
from markets.gilt_engine import GiltDataService
from markets.market_pulse import SPARKLINE_MAX_POINTS, get_index_tickers
from markets.market_session_helpers import (
    MARKET_STATUS_PROXY,
    build_registry_exchange_map,
    cached_registry_exchange_map,
    extended_quote_from_snapshot,
    is_exchange_open,
    regular_change_from_snapshot,
    reported_session,
    resolve_ticker_exchange,
)
from time_engine import is_trading_session, last_session_open_utc, reported_bar_still_forming, reported_window_open, ticker_exchange
from utils import is_daily_bar_still_forming
from data_sources import provenance, router
from data_sources.types import Dataset, Fetched
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

_STALE_ALERT_THRESHOLD_SECONDS = 1800

# Non-blocking lock prevents duplicate concurrent fetches without a check-then-set race.
_FETCH_LOCK = threading.Lock()
_PENDING_LOCK = threading.Lock()
_pending_tickers: set = set()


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


def upsert_live_price(ticker: str, name: str, price: Any, prev_close: Any, conn: Any = None, source: str = provenance.YAHOO,
                      quote_time: Optional[float] = None) -> None:
    """Shares a price another engine already fetched for its own use instead of it being discarded; keeps an existing name if one is already on record. quote_time is the price's own time when the caller has it, else the row's quote time is cleared rather than left beside a newer price. A write made while the ticker's regular session is open ends any pre/post tick still on the row. It clears market_state (except on an exchange's session proxy, which only fetch_and_save_pulse sets): the caller has no Yahoo session state, and the label of an earlier fetch would contradict the new price."""
    if price is None or not prev_close:
        return
    if ticker.endswith("=X") and (not math.isfinite(float(price)) or price <= 0):
        return
    regular_session = is_exchange_open(resolve_ticker_exchange(ticker, registry_exchange_map=cached_registry_exchange_map(), suffix_only=True))
    change_pts = price - prev_close
    change_pct = (change_pts / prev_close) * 100.0
    owns_conn = conn is None
    try:
        if owns_conn:
            conn = get_connection()
        cursor = conn.cursor()
        cursor.execute('''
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
        ''', (ticker, name, price, change_pts, change_pct, int(change_pts >= 0), time.time(), quote_time,
              int(ticker in MARKET_STATUS_PROXY.values())))
        if regular_session:
            cursor.execute(
                "UPDATE market_pulse_cache SET extended_price = NULL, extended_change_pts = NULL, extended_change_pct = NULL, "
                "extended_session = NULL, extended_quote_time = NULL WHERE ticker = ?", (ticker,))
        _record_quote_source(conn, ticker, source, price, ("price", "extended_price") if regular_session else ("price",), time.time())
        if ticker.endswith("=X"):
            upsert_fx_quote(ticker, float(price), time.time(), conn=conn)
        conn.commit()
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to upsert live price for %s: %s", ticker, e)
    finally:
        if owns_conn and conn:
            conn.close()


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


def _maybe_alert_stale_ticker(ticker: str, prior_last_updated: float, now: float, conn: Any) -> None:
    """Fires a once-per-day notification when a held ticker's fetch has been failing for a
    while during its own market hours — otherwise a persistently-failing ticker (e.g. a genuine
    Yahoo Finance data gap) just sits silently stale forever with only a log line no one sees.
    Checked against the cache row's age *before* this call's own fetch attempt, so a ticker that
    has simply never been fetched yet (age 0) doesn't false-positive on its very first try."""
    if ticker in get_index_tickers():
        return
    if prior_last_updated <= 0 or (now - prior_last_updated) <= _STALE_ALERT_THRESHOLD_SECONDS:
        return
    exchange = ticker_exchange(ticker)
    if not is_trading_session(exchange):
        return

    today = datetime.now(timezone.utc).date().isoformat()
    cursor = conn.cursor()
    cursor.execute("SELECT state_date FROM alert_state WHERE engine = 'stale_price' AND ticker = ?", (ticker,))
    row = cursor.fetchone()
    if row and row["state_date"] == today:
        return

    cursor.execute(
        """INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date)
           VALUES ('stale_price', ?, ?, ?)
           ON CONFLICT(engine, ticker) DO UPDATE SET last_fired_utc = excluded.last_fired_utc, state_date = excluded.state_date""",
        (ticker, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), today),
    )
    age_minutes = round((now - prior_last_updated) / 60)
    notification_engine.notify(
        "stale_price_alert", "Warning",
        f"{ticker}'s live price hasn't updated in {age_minutes} minutes despite {exchange} being open — the data fetch may be failing for this ticker.",
        level="warning", conn=conn,
    )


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
        judged_by = resolve_ticker_exchange(ticker, registry_exchange_map=registry_exchange_map)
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


def _quote_is_plausible(ticker: str, quote: _Quote, t_daily: pd.DataFrame) -> bool:
    if ticker.endswith("=X") and (not math.isfinite(quote.price) or quote.price <= 0):
        return False
    if abs(quote.change_pct) > 50.0 and not ticker.startswith("^"):
        daily_closes = [(d.date().isoformat(), round(float(c), 4)) for d, c in t_daily['Close'].tail(2).items()]
        logger.warning(
            "Skipping %s: implausible daily change %.1f%% (possible split mismatch); price=%s change=%s "
            "regular_previous_close=%s market_state=%s daily_closes=%s",
            ticker, quote.change_pct, quote.price, quote.change_pts,
            quote.regular_previous_close, quote.market_state, daily_closes,
        )
        return False
    return True


def _download_frames(tickers: List[str]) -> tuple[dict, dict, set]:
    if not tickers:
        return {}, {}, set()
    daily_dfs = yahoo_engine.get_price_history(tickers, period="5d", interval="1d")
    mutual_funds = get_mutual_fund_tickers(tickers)
    intraday_targets = [t for t in tickers if t not in mutual_funds]
    live_dfs = yahoo_engine.get_intraday(intraday_targets, period="2d", interval="2m", prepost=True) if intraday_targets else {}
    return daily_dfs, live_dfs, set(mutual_funds)


def _load_existing_cache(cursor: Any, tickers: List[str]) -> tuple[dict, dict]:
    """One query for every ticker's cached price and age, avoiding N+1 lookups."""
    prices: dict = {}
    last_updated: dict = {}
    if tickers:
        placeholders = ','.join('?' for _ in tickers)
        cursor.execute(
            f"SELECT ticker, price, last_updated FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            tickers,
        )
        for row in cursor.fetchall():
            prices[row['ticker']] = row['price']
            last_updated[row['ticker']] = row['last_updated']
    return prices, last_updated


def _frames_for_ticker(ticker: str, daily_dfs: dict, live_dfs: dict, index_tickers: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    t_daily: pd.DataFrame = daily_dfs.get(ticker, pd.DataFrame())
    t_live: pd.DataFrame = live_dfs.get(ticker, pd.DataFrame())

    if not t_daily.empty:
        t_daily = t_daily.dropna(subset=['Close'])
    if not t_live.empty:
        t_live = t_live.dropna(subset=['Close'])

    if t_daily.empty and ticker not in index_tickers:
        fb = yahoo_engine.get_single_ticker_history(ticker, period="5d")
        if fb is not None and not fb.empty:
            fb = fb.dropna(subset=['Close'])
            if not fb.empty:
                t_daily = fb

    return t_daily, t_live


def _touch_unfetched_ticker(cursor: Any, ticker: str, index_tickers: dict, existing_cache: dict, current_time: float) -> None:
    if ticker in existing_cache and existing_cache[ticker]:
        cursor.execute("UPDATE market_pulse_cache SET last_updated = ? WHERE ticker = ?", (current_time, ticker))
    elif ticker in existing_cache:
        cursor.execute("UPDATE market_pulse_cache SET last_updated = 0 WHERE ticker = ?", (ticker,))
    else:
        cursor.execute(
            "INSERT INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticker, index_tickers.get(ticker, ticker), 0.0, 0.0, 0.0, 1, 0)
        )


def _write_pulse_row(cursor: Any, conn: Any, ticker: str, name: str, quote: _Quote, current_time: float) -> None:
    cursor.execute('''
        INSERT INTO market_pulse_cache
        (ticker, name, price, change_pts, change_pct, is_positive, last_updated,
         market_state, extended_price, extended_change_pts, extended_change_pct, extended_session, extended_quote_time,
         regular_quote_time)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            regular_quote_time = excluded.regular_quote_time
    ''', (ticker, name, quote.price, quote.change_pts, quote.change_pct, int(quote.change_pts >= 0), current_time,
          quote.market_state, quote.extended_price, quote.extended_change_pts, quote.extended_change_pct,
          quote.extended_session, quote.extended_quote_time, quote.quote_time))
    _record_quote_source(conn, ticker, quote.source, quote.price, ("price", "extended_price"), current_time)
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


def _live_gilt_quote(parquet_path: Any) -> tuple[Optional[float], Optional[float], bool]:
    """(yield, change in points or None, from_feed); from_feed is True only for a fresh FT reading, never the Parquet fallback, which has no change."""
    quote = GiltDataService().fetch_live_ft_quote()
    if quote is not None:
        return quote[0], quote[1], True
    if parquet_path.exists():
        try:
            df_gilt_hist = pd.read_parquet(parquet_path)
            if not df_gilt_hist.empty:
                fallback_yield = float(df_gilt_hist['Close'].iloc[-1])
                logger.info("Live FT scrape returned None. Falling back to Parquet value: %s", fallback_yield)
                return fallback_yield, None, False
        except Exception as ex:
            logger.error("Failed to read Parquet fallback for market pulse: %s", ex)
    return None, None, False


def _append_gilt_sparkline(cursor: Any, price: float, now: float) -> None:
    # FT offers one snapshot per fetch and no intraday series, so today's line is built from our own readings.
    ticker = "UK10YG"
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


def _save_gilt_pulse(cursor: Any, index_tickers: dict, current_time: float) -> None:
    try:
        parquet_path = HISTORICAL_DIR / "UK_GILT_BASELINE.parquet"
        live_gilt_yield, gilt_change_pts, from_feed = _live_gilt_quote(parquet_path)

        if live_gilt_yield is not None:
            gilt_prev_close = None if gilt_change_pts is None else live_gilt_yield - gilt_change_pts
            gilt_change_pct = gilt_change_pts / gilt_prev_close * 100.0 if gilt_prev_close else None

            cursor.execute('''
                INSERT OR REPLACE INTO market_pulse_cache
                (ticker, name, price, change_pts, change_pct, is_positive, last_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', ("UK10YG", index_tickers.get("UK10YG", "UK 10Y Gilt"), live_gilt_yield, gilt_change_pts,
                  gilt_change_pct, int(gilt_change_pts is None or gilt_change_pts >= 0), current_time))
            if from_feed:
                _append_gilt_sparkline(cursor, live_gilt_yield, current_time)
        else:
            cursor.execute("SELECT price FROM market_pulse_cache WHERE ticker = 'UK10YG'")
            existing_gilt = cursor.fetchone()
            if existing_gilt is not None and existing_gilt['price']:
                cursor.execute("UPDATE market_pulse_cache SET last_updated = ? WHERE ticker = 'UK10YG'", (current_time,))
            else:
                cursor.execute("UPDATE market_pulse_cache SET last_updated = 0 WHERE ticker = 'UK10YG'")
    except Exception as ex:
        logger.error("[MARKET PULSE BACKGROUND] FT Gilt pipeline execution failed: %s", ex)


def fetch_and_save_pulse(tickers_to_fetch: List[str], wait_seconds: Optional[float] = None) -> bool:
    """Fetches live ticks from Yahoo Finance and saves to DB; UK10YG is sourced exclusively from FT.com. While another fetch runs, the tickers are queued for that fetch to take after its own batch instead of being dropped (one poll fires a held and a Markets refresh at once). With wait_seconds a caller that needs the quotes waits up to that long for the running fetch, which has taken its tickers by the time it lets go; True when the tickers were fetched, False when they were only queued. A ticker asked for again after the running fetch already took it counts as fetched (its quote is seconds old) and is not fetched twice."""
    with _PENDING_LOCK:
        _pending_tickers.update(tickers_to_fetch)
    while True:
        acquired = _FETCH_LOCK.acquire(blocking=False) or (wait_seconds is not None and _FETCH_LOCK.acquire(timeout=wait_seconds))
        if not acquired:
            logger.info("[MARKET PULSE] A fetch is running; %d ticker(s) queued for it", len(tickers_to_fetch))
            return False
        try:
            fetched: set = set()
            while True:
                with _PENDING_LOCK:
                    batch = sorted(_pending_tickers - fetched)
                    _pending_tickers.clear()
                if not batch:
                    break
                _fetch_batch(batch)
                fetched.update(batch)
        finally:
            _FETCH_LOCK.release()
        with _PENDING_LOCK:
            if not _pending_tickers:
                return True


def _fetch_batch(tickers_to_fetch: List[str]) -> None:
    conn = None
    try:
        index_tickers = get_index_tickers()
        handle_gilt = "UK10YG" in tickers_to_fetch
        tickers_to_fetch = [t for t in tickers_to_fetch if t != "UK10YG"]

        registry_exchange_map = build_registry_exchange_map()
        daily_dfs, live_dfs, mutual_funds = _download_frames(tickers_to_fetch)

        conn = get_connection()
        cursor = conn.cursor()
        current_time: float = time.time()
        existing_cache, existing_last_updated = _load_existing_cache(cursor, tickers_to_fetch)

        for ticker in tickers_to_fetch:
            try:
                t_daily, t_live = _frames_for_ticker(ticker, daily_dfs, live_dfs, index_tickers)

                if t_daily.empty:
                    # No daily data at all — transient outage or genuinely invalid ticker.
                    _maybe_alert_stale_ticker(ticker, existing_last_updated.get(ticker, 0), current_time, conn)
                    _touch_unfetched_ticker(cursor, ticker, index_tickers, existing_cache, current_time)
                    continue

                quote = _derive_quote(ticker, t_daily, t_live, registry_exchange_map, ticker in mutual_funds)
                if quote is not None:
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

        if handle_gilt:
            _save_gilt_pulse(cursor, index_tickers, current_time)

        conn.commit()
    except Exception as e:
        logger.error("[MARKET PULSE BACKGROUND] Batch download failed: %s", e)
    finally:
        if conn:
            conn.close()
