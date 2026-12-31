import time
import logging
from typing import List, Dict, Any, Optional

from config import load_config
from constants import GILT_EXCHANGE, GILT_TICKER, QUOTE_CLOSE_GRACE_SECONDS
from data_sources.types import Dataset
from db.database import get_connection, get_ticker_registry
from db.helpers import get_latest_sentiment_scores, get_mutual_fund_tickers, parse_utc_epoch, resolve_live_price
from markets import price_age
from markets.market_session_helpers import (
    MARKET_STATUS_PROXY,
    build_registry_exchange_map,
    build_registry_future_tickers,
    cached_registry_exchange_map,
    is_ticker_quote_settled,
    quote_session_floor,
    reported_session,
    reset_registry_exchange_cache,
    resolve_ticker_exchange,
)
from utils import normalize_ticker, ignored_tickers_set
from time_engine import is_trading_session, last_session_open_utc

logger = logging.getLogger(__name__)


# Sourced from market_ticker_registry (single source of truth — see AGENTS.md central-engine
# rule) rather than a hardcoded dict, so the Markets page/Settings UI can add tickers with no
# code change. Two accessors because the two historical uses of the old INDEX_TICKERS dict have
# diverged in meaning now that the registry covers more than just Market Pulse's fixed tiles:
#   - get_index_tickers(): every enabled registry ticker (name lookups, "is this one of our own
#     tracked macro instruments" classification — e.g. the stale-alert exemption, the
#     /stock/{ticker} -> /index/{ticker} redirect).
#   - get_pulse_index_tickers(): only the is_pulse_tile=1 subset, ordered by pulse_sort_order —
#     this is what actually renders as a static Market Pulse tile, preserving today's exact
#     10-ticker set until markets_engine.select_pulse_tickers() adds dynamic-mode selection.
_index_tickers_cache: Optional[Dict[str, str]] = None
_pulse_index_tickers_cache: Optional[Dict[str, str]] = None


def get_index_tickers() -> Dict[str, str]:
    global _index_tickers_cache
    if _index_tickers_cache is None:
        try:
            rows = get_ticker_registry(enabled_only=True)
            _index_tickers_cache = {row["ticker"]: row["display_name"] for row in rows}
        except Exception as e:
            logger.error("[MARKET PULSE] Failed to load ticker registry: %s", e)
            _index_tickers_cache = {}
    return _index_tickers_cache


def get_pulse_index_tickers() -> Dict[str, str]:
    global _pulse_index_tickers_cache
    if _pulse_index_tickers_cache is None:
        try:
            rows = get_ticker_registry(enabled_only=True)
            pulse_rows = sorted((r for r in rows if r["is_pulse_tile"]), key=lambda r: r["pulse_sort_order"])
            _pulse_index_tickers_cache = {row["ticker"]: row["display_name"] for row in pulse_rows}
        except Exception as e:
            logger.error("[MARKET PULSE] Failed to load pulse ticker registry: %s", e)
            _pulse_index_tickers_cache = {}
    return _pulse_index_tickers_cache


def reload_ticker_registry() -> None:
    """Cache-bust after any market_ticker_registry write (registry CRUD, Settings save)."""
    global _index_tickers_cache, _pulse_index_tickers_cache
    _index_tickers_cache = None
    _pulse_index_tickers_cache = None
    reset_registry_exchange_cache()


SPARKLINE_MAX_POINTS = 60


_DISPLAY_STALE_FLOOR_SECONDS = 300


def is_price_fresh(last_updated: float, price: float, refresh_rate: int, market_open: Optional[bool] = None, session_floor: Optional[float] = None,
                   open_floor_seconds: int = _DISPLAY_STALE_FLOOR_SECONDS, now: Optional[float] = None) -> bool:
    """Display-only staleness (not data selection): an open market needs a quote within max(2x refresh_rate, open_floor_seconds), a floor wider than scan-to-scan gaps; a closed one needs a quote taken no more than QUOTE_CLOSE_GRACE_SECONDS before `session_floor` (quote_session_floor()'s last close) when given, else any populated row. A loop passes market_open from one judgement per exchange. `now` judges the age as of an earlier moment."""
    has_data = last_updated > 0 and price != 0.0
    if not has_data:
        return False
    if market_open is None:
        market_open = is_trading_session()
    if not market_open:
        return session_floor is None or last_updated >= session_floor - QUOTE_CLOSE_GRACE_SECONDS
    return ((time.time() if now is None else now) - last_updated) <= max(refresh_rate * 2, open_floor_seconds)


def _quote_sources() -> Dict[str, tuple]:
    """{ticker: (source id, badge text or None)} of cached prices that do not come from Yahoo."""
    from data_sources import lsedata, lsedata_stream, provenance, providers, registry  # registry imports daily_history_writer, which imports the market session helpers

    try:
        recorded = provenance.lookup_all(Dataset.QUOTE_SNAPSHOT, "price")
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read quote sources: %s", e)
        return {}

    def label(ticker: str, source: str) -> Optional[str]:
        # The label marks a stand-in for a quote Yahoo did not give; a streamed price is the newest there is.
        if source == lsedata.SOURCE and lsedata_stream.route_for(ticker) is not None:
            return None
        if source in registry.ADAPTERS:
            return registry.ADAPTERS[source].label
        return providers.PROVIDERS[source].label if source in providers.PROVIDERS else source

    return {t: (source, label(t, source)) for t, source in recorded.items()}


class QuoteSessionJudge:
    """Judges cached quotes on each ticker's own session for one batch of tickers: (session open now, last close) from quote_session_floor(), memoised per exchange. The floor is None for registry tiles, which are refreshed only while their exchange is open or in an extended session, and for mutual funds, which have one NAV a day refreshed on demand: for both the last cached quote is the best available, so a closed market never greys it."""

    def __init__(self, tickers: List[str], registry_exchange_map: Optional[Dict[str, str]] = None):
        self._exchange_map = cached_registry_exchange_map() if registry_exchange_map is None else registry_exchange_map
        self._unjudged = set(get_index_tickers()) | get_mutual_fund_tickers(list(tickers))
        self._memo: Dict[Any, tuple] = {}
        self._opened: Dict[str, float] = {}

    def session(self, ticker: str, currency: Optional[str]) -> tuple:
        market_open, floor = quote_session_floor(ticker, currency or '', self._exchange_map, self._memo)
        if ticker == GILT_TICKER:
            # No feed keeps it current: a reading from before the last session is old, whether the market is open or not
            return market_open, last_session_open_utc(GILT_EXCHANGE).timestamp()
        return market_open, None if ticker in self._unjudged else floor

    def shut_since(self, ticker: str, currency: Optional[str]) -> Optional[float]:
        """resolve_live_price()'s shut_since_epoch: the last close, registry tiles and funds included, or None during a session."""
        market_open, close = quote_session_floor(ticker, currency or '', self._exchange_map, self._memo)
        return None if market_open else close

    def change_is_old(self, ticker: str, currency: Optional[str], fetched: Optional[float]) -> bool:
        """price_age.change_is_old() on the ticker's own exchange; False for registry tiles, funds and Yahoo-reported sessions (FX, futures, rates)."""
        if ticker in self._unjudged or reported_session(ticker) is not None:
            return False
        _, close = quote_session_floor(ticker, currency or '', self._exchange_map, self._memo)
        return price_age.change_is_old(fetched, resolve_ticker_exchange(ticker, currency or '', self._exchange_map), close, self._opened)


def tickers_needing_refresh(tickers: List[str], max_age_seconds: int = 300) -> List[str]:
    """Which of the given tickers have a missing or stale market_pulse_cache row. Shared by
    proxy_tickers_needing_refresh() (the 8 exchange-state proxies) and any other caller that
    wants to self-trigger a background refresh for a fixed ticker list — the needs_refresh
    pattern GET /api/market-pulse and the accounts endpoints already use, generalized to an
    arbitrary ticker list so it isn't reimplemented per caller (see AGENTS.md rule 16).
    A proxy ticker is dated by market_state_updated_at (NULL = stale), not last_updated: the live-price
    write advances last_updated without refreshing the state."""
    if not tickers:
        return []
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ','.join('?' for _ in tickers)
        cursor.execute(
            f"SELECT ticker, last_updated, market_state_updated_at FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            tickers,
        )
        rows = {row['ticker']: row for row in cursor.fetchall()}
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to check ticker staleness: %s", e)
        return list(tickers)
    finally:
        if conn:
            conn.close()

    proxies = set(MARKET_STATUS_PROXY.values())
    now = time.time()
    stale = []
    for t in tickers:
        row = rows.get(t)
        stamp = None if row is None else (row['market_state_updated_at'] if t in proxies else row['last_updated'])
        if stamp is None or now - stamp > max_age_seconds:
            stale.append(t)
    return stale


def proxy_tickers_needing_refresh(max_age_seconds: int = 300) -> List[str]:
    """Which of the NYSE/LSE proxy tickers (see MARKET_STATUS_PROXY) have a missing row or a
    market_state older than max_age_seconds — lets GET /api/system/market-status self-trigger a background refresh.
    Without this, is_exchange_open() would only ever see fresh data when something else (the
    market-sentiment page's JS polling) happens to be fetching these tickers too — a caller that
    only ever polls market-status (e.g. Home Assistant) would keep falling back to the naive
    weekday/hours heuristic forever."""
    return tickers_needing_refresh(list(MARKET_STATUS_PROXY.values()), max_age_seconds)


def registry_tickers_needing_refresh(tickers: List[str], max_age_seconds: int = 300) -> List[str]:
    """Same staleness-by-age check as tickers_needing_refresh(), but additionally gates an
    already-cached ticker on is_ticker_quote_settled() for its own registry exchange. Deliberately
    a separate function rather than a branch inside tickers_needing_refresh(): that function is
    also used by proxy_tickers_needing_refresh() for the exchange-state proxy tickers themselves,
    which must stay ungated on settlement — they're what is_quote_settled() depends on to know an
    exchange is open at all, so gating them on it would be circular. A ticker missing a cached row
    entirely is refreshed unconditionally, same bootstrap exception as tickers_needing_refresh()."""
    if not tickers:
        return []
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ','.join('?' for _ in tickers)
        cursor.execute(
            f"SELECT ticker, last_updated FROM market_pulse_cache WHERE ticker IN ({placeholders})",
            tickers,
        )
        last_updated_map = {row['ticker']: row['last_updated'] for row in cursor.fetchall()}
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to check registry ticker staleness: %s", e)
        return list(tickers)
    finally:
        if conn:
            conn.close()

    registry_exchange_map = build_registry_exchange_map()
    registry_future_tickers = build_registry_future_tickers()
    exchange_state_memo: Dict[Any, bool] = {}
    session_memo: Dict[Any, tuple] = {}
    now = time.time()
    stale = []
    for t in tickers:
        if t not in last_updated_map:
            stale.append(t)
            continue
        if now - last_updated_map[t] <= max_age_seconds:
            continue
        if is_ticker_quote_settled(t, registry_exchange_map=registry_exchange_map, registry_future_tickers=registry_future_tickers, exchange_state_memo=exchange_state_memo, cached_epoch=last_updated_map[t], session_memo=session_memo):
            stale.append(t)
    return stale


def get_intraday_points(ticker: str, max_points: int = SPARKLINE_MAX_POINTS) -> List[List[float]]:
    """Today's-session sparkline points for the Markets page, written by fetch_and_save_pulse.
    Returns [[ts, price], ...] ordered oldest-first; empty when the ticker has never been fetched."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ts, price FROM market_pulse_sparkline WHERE ticker = ? ORDER BY ts DESC LIMIT ?",
            (ticker, max_points),
        )
        rows = cursor.fetchall()
        return [[row["ts"], row["price"]] for row in reversed(rows)]
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read sparkline for %s: %s", ticker, e)
        return []
    finally:
        if conn:
            conn.close()


def get_all_cached_pulse(now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """Returns all pulse data from DB for Jinja template pre-rendering. A ticker's
    market_pulse_cache row can go stuck (no background job keeps it warm outside market hours,
    or a ticker is newly held before its first live fetch), so its price is only trusted while
    it isn't stuck more than resolve_live_price()'s gap behind stock_signals' own last update —
    same protection accounts_engine.current_price_map() already applies to the P&L math, applied
    here to what's actually displayed. A ticker falling back loses its change_pct/change_pts too,
    since those are computed relative to the same stuck snapshot and would misleadingly imply a
    day-over-day move for the fallback price that never happened. A row not refreshed since before
    its own exchange's last close (a Watchlist-only ticker nothing keeps warm) also yields to the newer
    nightly price, and is_stale judges the price returned, on the ticker's own session (never the
    operator's home exchange). `now` judges is_stale as of an earlier moment, for a caller that re-reads after a wait."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT c.ticker, c.name, c.price, c.change_pts, c.change_pct, c.is_positive, c.last_updated, "
            "c.extended_price, c.extended_change_pts, c.extended_change_pct, c.extended_session, c.extended_quote_time, "
            "c.regular_quote_time, c.market_state, "
            "s.current_price AS fallback_price, s.last_updated AS fallback_last_updated, s.price_time AS fallback_price_time, s.currency AS currency "
            "FROM market_pulse_cache c LEFT JOIN stock_signals s ON s.ticker = c.ticker"
        )
        rows = cursor.fetchall()
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read pulse cache: %s", e)
        return {}
    finally:
        if conn:
            conn.close()

    config_data = load_config()
    refresh_rate: int = int(config_data.get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))

    judge = QuoteSessionJudge([row['ticker'] for row in rows])
    sources = _quote_sources()
    cache: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        market_open, floor = judge.session(row['ticker'], row['currency'])
        price, used_fallback = resolve_live_price(
            row['price'], row['last_updated'], row['fallback_price'], row['fallback_last_updated'], live_floor_epoch=floor,
            shut_since_epoch=judge.shut_since(row['ticker'], row['currency']),
            live_quote_epoch=row['regular_quote_time'], fallback_price_time_utc=row['fallback_price_time'],
        )
        stored_at = parse_utc_epoch(row['fallback_price_time']) or None
        price_as_of = (stored_at or parse_utc_epoch(row['fallback_last_updated']) or None) if used_fallback else row['last_updated']
        no_change = used_fallback or judge.change_is_old(row['ticker'], row['currency'], row['last_updated'])
        source, source_label = (None, None) if used_fallback else sources.get(row['ticker'], (None, None))
        cache[row['ticker']] = {
            "ticker": row['ticker'],
            "name": row['name'],
            "price": price,
            "change_pts": None if no_change else row['change_pts'],
            "change_pct": None if no_change else row['change_pct'],
            "is_positive": None if row['is_positive'] is None else bool(row['is_positive']),
            "is_stale": not is_price_fresh(price_as_of or 0, price, refresh_rate, market_open, floor, now=now),
            "price_as_of": price_as_of,
            "quote_time": stored_at if used_fallback else row['regular_quote_time'],
            "market_state": row['market_state'],
            "used_fallback": used_fallback,
            "quote_source": source,
            "quote_source_label": source_label,
            "extended_price": row['extended_price'],
            "extended_change_pts": row['extended_change_pts'],
            "extended_change_pct": row['extended_change_pct'],
            "extended_session": row['extended_session'],
            "extended_quote_time": row['extended_quote_time'],
        }
    return cache


def get_cached_change_pct(ticker: str) -> Optional[float]:
    """Last-known change_pct for one ticker — persists past market close, so a benchmark whose
    exchange is currently shut still has a meaningful figure instead of nothing at all."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT change_pct FROM market_pulse_cache WHERE ticker = ?", (ticker,))
        row = cursor.fetchone()
        return row['change_pct'] if row and row['change_pct'] is not None else None
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read cached change_pct for %s: %s", ticker, e)
        return None
    finally:
        if conn:
            conn.close()


def _select_active_pulse_tickers(config_data: dict) -> Dict[str, str]:
    """Static mode: today's is_pulse_tile picked list. Dynamic mode: markets_engine's own
    region-ordering logic, so Market Pulse can mirror what the Markets page currently shows.
    Both modes are capped by MARKET_PULSE_DESKTOP_COUNT (parameterizing the historically
    hardcoded 10-tile default). Deferred import of markets_engine avoids a circular import —
    markets_engine imports market_pulse for get_cached_pulse_from_db/get_intraday_points."""
    ui_prefs = config_data.get("UI_PREFERENCES", {})
    desktop_count = int(ui_prefs.get("MARKET_PULSE_DESKTOP_COUNT", 10))
    if not ui_prefs.get("MARKET_PULSE_DYNAMIC", False):
        return dict(list(get_pulse_index_tickers().items())[:desktop_count])

    try:
        from markets import markets_engine
        mobile_count = int(ui_prefs.get("MARKET_PULSE_MOBILE_COUNT", 8))
        selection = markets_engine.select_pulse_tickers(dynamic=True, desktop_count=desktop_count, mobile_count=mobile_count)
        index_tickers = get_index_tickers()
        return {t: index_tickers.get(t, t) for t in selection["desktop"]}
    except Exception as e:
        logger.error("[MARKET PULSE] Dynamic ticker selection failed, falling back to static: %s", e)
        return dict(list(get_pulse_index_tickers().items())[:desktop_count])


def get_cached_pulse_from_db(asset_tickers: List[str], refresh_rate: int) -> Dict[str, List[Dict[str, Any]]]:
    """Returns cached pulse prices (with staleness flag + latest FinBERT sentiment) split into indexes vs. assets."""
    if asset_tickers is None:
        asset_tickers = []

    asset_tickers = [normalize_ticker(t) for t in asset_tickers]

    config_data = load_config()
    ignored_tickers = ignored_tickers_set(config_data)

    pulse_index_tickers = _select_active_pulse_tickers(config_data)
    registry_rows = get_ticker_registry(enabled_only=True)
    registry_by_ticker = {r["ticker"]: r for r in registry_rows}
    seen: set = set(pulse_index_tickers.keys())
    requested_assets: List[str] = []
    for t in asset_tickers:
        if t not in seen and t not in ignored_tickers:
            seen.add(t)
            requested_assets.append(t)
    all_tickers: List[str] = list(pulse_index_tickers.keys()) + requested_assets
    
    conn = None
    rows: List[Any] = []
    sentiment_scores: Dict[str, float] = {}
    equity_currency_map: Dict[str, str] = {}
    fallback_price_map: Dict[str, Any] = {}
    try:
        conn = get_connection()
        cursor = conn.cursor()

        if all_tickers:
            placeholders = ','.join('?' for _ in all_tickers)

            cursor.execute(
                f"SELECT ticker, name, price, change_pts, change_pct, is_positive, last_updated, "
                f"extended_price, extended_change_pts, extended_change_pct, extended_session, regular_quote_time "
                f"FROM market_pulse_cache WHERE ticker IN ({placeholders})", all_tickers
            )
            rows = cursor.fetchall()

            sentiment_scores = get_latest_sentiment_scores(all_tickers)

        if requested_assets:
            placeholders = ','.join('?' for _ in requested_assets)
            cursor.execute(
                f"SELECT ticker, currency, current_price, last_updated, price_time FROM stock_signals WHERE ticker IN ({placeholders})",
                requested_assets
            )
            signals_rows = cursor.fetchall()
            equity_currency_map = {r['ticker']: r['currency'] for r in signals_rows}
            fallback_price_map = {r['ticker']: (r['current_price'], r['last_updated'], r['price_time']) for r in signals_rows}
    except Exception as e:
        logger.error("[MARKET PULSE] Failed to read pulse from DB: %s", e)
        return {"indexes": [], "assets": []}
    finally:
        if conn:
            conn.close()

    results: Dict[str, List[Dict[str, Any]]] = {"indexes": [], "assets": []}
    current_time: float = time.time()
    registry_exchange_map = build_registry_exchange_map(registry_rows)
    registry_future_tickers = build_registry_future_tickers(registry_rows)

    db_map: Dict[str, Any] = {row['ticker']: row for row in rows}
    judge = QuoteSessionJudge(requested_assets, registry_exchange_map)
    sources = _quote_sources()
    exchange_state_memo: Dict[Any, bool] = {}
    session_memo: Dict[Any, tuple] = {}

    for t in all_tickers:
        registry_row = registry_by_ticker.get(t)
        invert_color = bool(registry_row["invert_color"]) if registry_row else False
        asset_type = registry_row["asset_type"] if registry_row else None
        is_pulse_mobile = bool(registry_row["is_pulse_mobile"]) if registry_row else True
        currency = registry_row["currency"] if registry_row else None

        if t in db_map:
            row = db_map[t]
            age = current_time - row['last_updated']
            has_data = row['last_updated'] > 0 and row['price'] != 0.0
            market_open, floor = judge.session(t, equity_currency_map.get(t))
            settled = is_ticker_quote_settled(t, equity_currency_map.get(t, ''), registry_exchange_map, registry_future_tickers, exchange_state_memo, row['last_updated'], session_memo)
            needs_refresh: bool = False if not settled else (not has_data or age > int(refresh_rate))
            fallback = fallback_price_map.get(t)
            price, used_fallback = resolve_live_price(
                row['price'], row['last_updated'], fallback[0] if fallback else None, fallback[1] if fallback else None, live_floor_epoch=floor,
                shut_since_epoch=judge.shut_since(t, equity_currency_map.get(t)),
                live_quote_epoch=row['regular_quote_time'], fallback_price_time_utc=fallback[2] if fallback else None,
            )
            stored_at = (parse_utc_epoch(fallback[2]) or None) if fallback else None
            price_epoch = (stored_at or parse_utc_epoch(fallback[1]) or 0) if used_fallback else row['last_updated']
            no_change = used_fallback or judge.change_is_old(t, equity_currency_map.get(t), row['last_updated'])
            is_stale: bool = not is_price_fresh(price_epoch, price, refresh_rate, market_open, floor)
            data_obj: Dict[str, Any] = {
                "ticker": t,
                "name": row['name'],
                "price": price,
                "change_pts": None if no_change else row['change_pts'],
                "change_pct": None if no_change else row['change_pct'],
                "is_positive": None if row['is_positive'] is None else bool(row['is_positive']),
                "quote_time": stored_at if used_fallback else row['regular_quote_time'],
                "is_stale": is_stale,
                "needs_refresh": needs_refresh,
                "sentiment_score": sentiment_scores.get(t, None),
                "invert_color": invert_color,
                "asset_type": asset_type,
                "is_pulse_mobile": is_pulse_mobile,
                "currency": currency,
                "extended_price": row['extended_price'],
                "extended_change_pts": row['extended_change_pts'],
                "extended_change_pct": row['extended_change_pct'],
                "extended_session": row['extended_session'],
                "quote_source_label": None if used_fallback else sources.get(t, (None, None))[1],
            }
        else:
            data_obj = {
                "ticker": t,
                "name": pulse_index_tickers.get(t, t),
                "price": 0.0,
                "change_pts": 0.0,
                "change_pct": 0.0,
                "is_positive": True,
                "quote_time": None,
                "is_stale": True,
                "needs_refresh": True,
                "sentiment_score": sentiment_scores.get(t, None),
                "invert_color": invert_color,
                "asset_type": asset_type,
                "is_pulse_mobile": is_pulse_mobile,
                "currency": currency,
                "extended_price": None,
                "extended_change_pts": None,
                "extended_change_pct": None,
                "extended_session": None,
                "quote_source_label": None,
            }

        if t in pulse_index_tickers:
            results["indexes"].append(data_obj)
        else:
            results["assets"].append(data_obj)

    return results
