import json
import logging
import math
import re
from datetime import date as _Date, datetime, timedelta, timezone
from functools import lru_cache
from statistics import median
from typing import Dict, Iterable, List, Optional

from config import load_config
from constants import LOGGED_OUTCOME_MAX_WAIT_DAYS, LOGGED_PRICE_CLOSE_MAX_AGE_DAYS, PRICE_STEP_RATIO, NEXT_SESSION_QUOTE_GAP_SECONDS, MACRO_RELEASE_HISTORY_YEARS, MACRO_RELEASE_MIN_MOVES, MACRO_RELEASE_MIN_RESULTS, ML_FEATURE_MAX_AGE_TRADING_DAYS, REPORT_LIQUIDITY_WINDOW_ROWS, REPORT_MIN_AVG_VALUE_TRADED, REPORT_MIN_DISTINCT_CLOSES, REPORT_MIN_PRICE, REPORT_QUANT_MAX_AGE_TRADING_DAYS, VAR_MAX_AGE_DAYS, NEWS_REPEATED_SUMMARY_MIN_HEADLINES, NLP_NEWS_MAX_AGE_DAYS, SCHEDULER_RUN_HISTORY_LIMIT
from db.database import get_connection, replaying_deferred_write, write_or_defer
from helpers.fundamentals_helpers import INDUSTRY_UNKNOWN
from time_engine import now_local, parse_stored_utc, ticker_exchange_or_none, trading_days_since
from utils import ignored_tickers_set, is_valid_ticker, price_in_major_unit

logger = logging.getLogger(__name__)

LIVE_PRICE_OVERRIDE_MAX_GAP_SECONDS = 6 * 3600


def sentiment_max_age_days() -> int:
    """Age limit, in days, for a headline to count towards a sentiment score and for a stored score to be shown."""
    cfg = load_config().get("SCHEDULING", {}).get("SENTIMENT_ENGINE", {})
    return max(1, int(cfg.get("MAX_NEWS_AGE_DAYS", NLP_NEWS_MAX_AGE_DAYS)))


def sentiment_fresh_since() -> str:
    """UTC `"%Y-%m-%d %H:%M:%S"` cutoff: a `quant_signals.sentiment_scored_at` before it is too old to display."""
    return (datetime.now(timezone.utc) - timedelta(days=sentiment_max_age_days())).strftime("%Y-%m-%d %H:%M:%S")


def get_sentiment_checked_at(ticker: str) -> Optional[str]:
    """UTC stamp of the ticker's latest completed sentiment check (scored, or no fresh headline in either feed); a failed fetch never sets it. None when never checked."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT MAX(sentiment_checked_at) FROM quant_signals WHERE ticker = ?", (ticker,)).fetchone()
        return row[0] if row else None
    finally:
        if conn:
            conn.close()


_LIQUIDITY_CHUNK = 900


def get_latest_sentiment_scores(tickers: list) -> dict:
    """{ticker: newest `quant_signals.sentiment_score` inside the sentiment_fresh_since() window}, from whichever row holds it: a newer row without a score must not hide it."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"""SELECT ticker, sentiment_score FROM quant_signals
                WHERE ticker IN ({placeholders}) AND sentiment_score IS NOT NULL AND sentiment_scored_at >= ?
                ORDER BY date""",
            [*tickers, sentiment_fresh_since()],
        ).fetchall()
        return {row["ticker"]: row["sentiment_score"] for row in rows}
    finally:
        if conn:
            conn.close()


@lru_cache(maxsize=8)
def trading_day_cutoff_date(today: _Date, max_age_trading_days: int) -> _Date:
    """Oldest date still within *max_age_trading_days* trading days of *today*."""
    day = today
    while trading_days_since(day - timedelta(days=1), today) <= max_age_trading_days:
        day -= timedelta(days=1)
    return day


def ml_fresh_cutoff_date(today: _Date) -> _Date:
    """Oldest date still within ML_FEATURE_MAX_AGE_TRADING_DAYS trading days of *today*; a feature row dated before it is too old to score."""
    return trading_day_cutoff_date(today, ML_FEATURE_MAX_AGE_TRADING_DAYS)


def report_quant_fresh_since() -> str:
    """ISO date: a ticker whose newest quant_signals row is older is left out of the screener and reports (Quant Scan stopped scoring it, e.g. under QUANT_SCAN_MIN_BARS bars)."""
    return trading_day_cutoff_date(datetime.now(timezone.utc).date(), REPORT_QUANT_MAX_AGE_TRADING_DAYS).isoformat()


def var_fresh_since() -> str:
    """ISO date: a VaR from an older quant_signals row is not shown beside the newest row."""
    return (datetime.now(timezone.utc).date() - timedelta(days=VAR_MAX_AGE_DAYS)).isoformat()


def get_latest_var(tickers: list) -> dict:
    """{ticker: {var_95, cvar_95, date}} from each ticker's newest `quant_signals` row with a VaR since var_fresh_since(): universe-only tickers get one weekly, so the newest row often has none."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"""SELECT ticker, var_95, cvar_95, date FROM quant_signals
                WHERE ticker IN ({placeholders}) AND var_95 IS NOT NULL AND date >= ?
                ORDER BY date""",
            [*tickers, var_fresh_since()],
        ).fetchall()
        return {row["ticker"]: {"var_95": row["var_95"], "cvar_95": row["cvar_95"], "date": row["date"]} for row in rows}
    finally:
        if conn:
            conn.close()


def average_value_traded(tickers: List[str]) -> Dict[str, float]:
    """Mean close x volume of each ticker's quant_signals rows of the last 60 days, in its own currency; a ticker without such rows is left out."""
    values: Dict[str, float] = {}
    conn = None
    try:
        conn = get_connection()
        for i in range(0, len(tickers), _LIQUIDITY_CHUNK):
            chunk = tickers[i:i + _LIQUIDITY_CHUNK]
            values.update(conn.execute(
                "SELECT ticker, AVG(close_price * volume) AS value FROM quant_signals "
                f"WHERE date >= date('now', '-60 days') AND ticker IN ({','.join('?' * len(chunk))}) "
                "GROUP BY ticker HAVING value IS NOT NULL", chunk,
            ).fetchall())
    finally:
        if conn:
            conn.close()
    return values


def report_liquid_tickers(rows: List[dict], since: str) -> set:
    """Tickers among `rows` (ticker, close_price, currency) of a tradable stock: not a fund, no unadjusted split (the newest scanned row's split_suspect), newest close at least REPORT_MIN_PRICE, and over the ticker's newest REPORT_LIQUIDITY_WINDOW_ROWS quant_signals rows (read from 60 days before `since`) enough distinct closes and average value traded; a ticker with fewer rows, no volume or no close is out. Reads only the given tickers' rows, in chunks under SQLite's variable limit."""
    if not rows:
        return set()
    tickers = sorted({r["ticker"] for r in rows})
    stats = {}
    funds = set()
    conn = None
    try:
        conn = get_connection()
        for i in range(0, len(tickers), _LIQUIDITY_CHUNK):
            chunk = tickers[i:i + _LIQUIDITY_CHUNK]
            for r in conn.execute(
                "SELECT ticker, COUNT(*) AS n, AVG(close_price * volume) AS avg_value, COUNT(DISTINCT close_price) AS distinct_closes, "
                "MAX(CASE WHEN split_suspect IS NOT NULL THEN date || ':' || split_suspect END) AS newest_flag "
                "FROM (SELECT ticker, date, close_price, volume, split_suspect, ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC) AS rn "
                f"FROM quant_signals WHERE date >= date(?, '-60 days') AND ticker IN ({','.join('?' * len(chunk))})) WHERE rn <= ? GROUP BY ticker",
                (since, *chunk, REPORT_LIQUIDITY_WINDOW_ROWS),
            ):
                stats[r["ticker"]] = (r["n"], r["avg_value"], r["distinct_closes"], (r["newest_flag"] or "").endswith(":1"))
    finally:
        if conn:
            conn.close()
    for i in range(0, len(tickers), _LIQUIDITY_CHUNK):
        funds |= get_mutual_fund_tickers(tickers[i:i + _LIQUIDITY_CHUNK])
    liquid = set()
    for row in rows:
        n, avg_value, distinct, split_suspect = stats.get(row["ticker"], (0, None, 0, False))
        if row["ticker"] in funds or split_suspect or n < REPORT_LIQUIDITY_WINDOW_ROWS or avg_value is None or distinct < REPORT_MIN_DISTINCT_CLOSES:
            continue
        if row["close_price"] is None or price_in_major_unit(row["close_price"], row["currency"]) < REPORT_MIN_PRICE:
            continue
        if price_in_major_unit(avg_value, row["currency"]) < REPORT_MIN_AVG_VALUE_TRADED:
            continue
        liquid.add(row["ticker"])
    return liquid


def apply_report_liquidity_floor(rows: List[dict], since: str) -> List[dict]:
    """The `rows` whose ticker passes report_liquid_tickers()."""
    liquid = report_liquid_tickers(rows, since)
    return [row for row in rows if row["ticker"] in liquid]


def ml_fresh_since() -> str:
    """UTC `"%Y-%m-%d %H:%M:%S"` cutoff: a `quant_signals.ml_scored_at` or `quantile_scored_at` before it is too old to display."""
    return ml_fresh_cutoff_date(datetime.now(timezone.utc).date()).strftime("%Y-%m-%d 00:00:00")


def _alert_types(exclude: Iterable[str], include: Optional[Iterable[str]] = None) -> tuple:
    from notifications.notification_engine import ALERT_MESSAGE_TYPES  # deferred: notification_engine imports database, which imports this module

    excluded = set(exclude)
    included = None if include is None else set(include)
    return tuple(t for t in ALERT_MESSAGE_TYPES if t not in excluded and (included is None or t in included))


def get_recent_alert_notifications(since: str, limit: int, text_contains: Optional[str] = None, exclude_types: Iterable[str] = (), include_types: Optional[Iterable[str]] = None) -> list:
    """Newest-first `system_notifications` rows at or after `since` (UTC `"%Y-%m-%d %H:%M:%S"`) whose type is in `notifications.notification_engine.ALERT_MESSAGE_TYPES` less `exclude_types` (and, when `include_types` is given, only those), so job-status rows (raw exception text) never match; `text_contains` is a coarse literal substring pre-filter (SQLite LIKE, ASCII case-insensitive); a read failure raises."""
    types = _alert_types(exclude_types, include_types)
    clause, params = "", []
    if text_contains:
        escaped = text_contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clause, params = " AND message_text LIKE ? ESCAPE '\\'", [f"%{escaped}%"]
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT id, timestamp, message_type, message_text, status FROM system_notifications
               WHERE timestamp >= ? AND message_type IN ({','.join('?' * len(types))}){clause}
               ORDER BY timestamp DESC, id DESC LIMIT ?""",
            (since, *types, *params, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def count_alert_notifications_by_type(since: str, exclude_types: Iterable[str] = ()) -> dict:
    """{message_type: count} of `system_notifications` rows at or after `since` (UTC `"%Y-%m-%d %H:%M:%S"`) whose type is in `notifications.notification_engine.ALERT_MESSAGE_TYPES` less `exclude_types`; a read failure raises."""
    types = _alert_types(exclude_types)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT message_type, COUNT(*) AS n FROM system_notifications
               WHERE timestamp >= ? AND message_type IN ({','.join('?' * len(types))})
               GROUP BY message_type ORDER BY n DESC, message_type""",
            (since, *types),
        ).fetchall()
        return {r["message_type"]: r["n"] for r in rows}
    finally:
        if conn:
            conn.close()


def get_latest_hist_vol(tickers: list) -> dict:
    """{ticker: (hist_vol_20, date)}: the newest `quant_signals` row per ticker with a non-null 20-day annualised log-return volatility (a fraction, 0.25 = 25%); tickers without one are absent; a read failure raises."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT qs.ticker, qs.date, qs.hist_vol_20 FROM quant_signals qs
                WHERE qs.ticker IN ({','.join('?' * len(tickers))}) AND qs.hist_vol_20 IS NOT NULL
                  AND qs.date = (SELECT MAX(q2.date) FROM quant_signals q2 WHERE q2.ticker = qs.ticker AND q2.hist_vol_20 IS NOT NULL)""",
            list(tickers),
        ).fetchall()
        return {r["ticker"]: (r["hist_vol_20"], r["date"]) for r in rows}
    finally:
        if conn:
            conn.close()


def get_news_counts_since(tickers: list, since_epoch: float) -> tuple:
    """([{ticker, articles, newest_at}] busiest first, oldest published_at epoch of any stored article or None): stored articles of all feeds published at or after `since_epoch` for `tickers`; a read failure raises."""
    conn = None
    try:
        conn = get_connection()
        oldest = conn.execute("SELECT MIN(published_at) FROM news_articles").fetchone()[0]
        rows = conn.execute(
            f"""SELECT ticker, COUNT(*) AS articles, MAX(published_at) AS newest_at FROM news_articles
               WHERE published_at >= ? AND ticker IN ({','.join('?' * len(tickers))})
               GROUP BY ticker ORDER BY articles DESC, ticker""",
            (since_epoch, *tickers),
        ).fetchall() if tickers else []
        return [dict(r) for r in rows], oldest
    finally:
        if conn:
            conn.close()


def get_tracked_since(tickers: list) -> dict:
    """{ticker: UTC stamp or date}: the earliest Watchlist add or account transaction per ticker, the time it entered the held-and-watched jobs' scope."""
    if not tickers:
        return {}
    by_upper = {t.upper(): t for t in tickers}
    upper = list(by_upper)
    conn = None
    try:
        conn = get_connection()
        marks = ",".join("?" * len(upper))
        rows = conn.execute(
            f"""SELECT ticker, MIN(since) FROM (
                   SELECT UPPER(ticker) AS ticker, added_at AS since FROM watchlist_items WHERE UPPER(ticker) IN ({marks})
                   UNION ALL
                   SELECT UPPER(ticker), txn_date FROM account_transactions WHERE UPPER(ticker) IN ({marks})
               ) WHERE since IS NOT NULL GROUP BY ticker""",
            (*upper, *upper),
        ).fetchall()
        return {by_upper[r[0]]: r[1] for r in rows}
    finally:
        if conn:
            conn.close()


def get_alert_notification(notification_id: int) -> Optional[dict]:
    """The `system_notifications` row with this id when its type is in `notifications.notification_engine.ALERT_MESSAGE_TYPES`, else None; a read failure raises."""
    from notifications.notification_engine import ALERT_MESSAGE_TYPES  # deferred: notification_engine imports database, which imports this module

    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            f"""SELECT id, timestamp, message_type, message_text, status FROM system_notifications
               WHERE id = ? AND message_type IN ({','.join('?' * len(ALERT_MESSAGE_TYPES))})""",
            (notification_id, *ALERT_MESSAGE_TYPES),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def parse_utc_epoch(stored_utc: Optional[str]) -> float:
    """A stored UTC timestamp (SQLite storage format) as a Unix epoch; 0.0 when empty or unparseable."""
    parsed = parse_stored_utc(stored_utc)
    return parsed.timestamp() if parsed else 0.0


def resolve_live_price(
    live_price: Optional[float],
    live_last_updated_epoch: Optional[float],
    fallback_price: Optional[float],
    fallback_last_updated_utc: Optional[str],
    max_gap_seconds: int = LIVE_PRICE_OVERRIDE_MAX_GAP_SECONDS,
    live_floor_epoch: Optional[float] = None,
    shut_since_epoch: Optional[float] = None,
    live_quote_epoch: Optional[float] = None,
    fallback_price_time_utc: Optional[str] = None,
) -> "tuple[Optional[float], bool]":
    """Picks between a live-cache price (e.g. `market_pulse_cache`) and a slower-cadence fallback
    (e.g. `stock_signals.current_price`), trusting the live price only while it isn't stuck more
    than `max_gap_seconds` behind the fallback's own last write. A live price that predates the
    fallback by more than the gap means the live source has stopped updating for this ticker
    while the fallback kept moving — trusting it then risks showing a long-stale, possibly wildly
    wrong number instead of falling back to the slower-but-current source. See
    accounts_engine.current_price_map()'s original docstring for the full reasoning (a bare
    "whichever timestamp is newer" comparison flips sources every night purely by winning a
    timestamp race, even when the live cache is still correctly holding the day's real close).
    A missing fallback (no row for this ticker in the fallback source) always keeps the live
    price — there's nothing to compare against, so the gap-check can't apply.

    Returns `(price, used_fallback)` rather than a bare price — callers that also display a
    change_pts/change_pct computed relative to the live price need to know when the price they're
    showing came from the fallback instead, so they can drop those now-inconsistent figures rather
    than inferring the switch by comparing the returned value back against the live price (which
    would silently miss the case where both sources happen to agree on the exact same number).
    `live_floor_epoch` (a display caller's per-ticker quote_session_floor() close) also drops a live price taken
    before it once the fallback was written after it: a quote from before its session's close, with a
    post-close price available, is not the session's final price, however small the gap between the two.
    The floor carries no close grace, so even the intraday scan's last pre-close quote yields to the nightly close.
    `shut_since_epoch` (the ticker's last close, given only while its market is shut) keeps a live price taken since that
    close whatever the gap, when both prices agree: a scan on a holiday stamps the same close again, which has no day change.
    `live_quote_epoch` (when the exchange made the live quote) and `fallback_price_time_utc` (stock_signals.price_time) keep a live
    quote of a later session than the stored price itself, whatever the write times say: a scan writes the newest bar it has, however old.
    Without both the write times decide alone."""
    if fallback_price is None:
        return live_price, False
    if live_price is None or not live_last_updated_epoch:
        return fallback_price, True
    price_epoch = parse_utc_epoch(fallback_price_time_utc)
    if live_quote_epoch and price_epoch and live_quote_epoch > price_epoch + NEXT_SESSION_QUOTE_GAP_SECONDS:
        return live_price, False
    fallback_epoch = parse_utc_epoch(fallback_last_updated_utc)
    if live_floor_epoch is not None and live_last_updated_epoch < live_floor_epoch < fallback_epoch:
        return fallback_price, True
    if fallback_epoch - live_last_updated_epoch <= max_gap_seconds:
        return live_price, False
    if shut_since_epoch is not None and live_last_updated_epoch >= shut_since_epoch and math.isclose(live_price, fallback_price, rel_tol=1e-4):
        return live_price, False
    return fallback_price, True


def log_score_event(ticker: str, date: str, score: int, signal: str, close_price: Optional[float]) -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO score_history (ticker, date, score, signal, close_price)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(ticker, date) DO UPDATE SET
                   score = excluded.score,
                   signal = excluded.signal,
                   close_price = COALESCE(excluded.close_price, score_history.close_price)""",
            (ticker, date, score, signal, close_price)
        )
        conn.commit()
    except Exception as e:
        logger.error("Failed to log score event for %s on %s: %s", ticker, date, e)
    finally:
        if conn:
            conn.close()


def stamp_scores_from_history(cursor, ticker: str, from_date: str) -> None:
    """Fills NULL composite_score/overall_signal on the ticker's quant_signals rows dated from_date on with the same-date score_history row; never overwrites a score. The caller commits."""
    cursor.execute(
        """UPDATE quant_signals
           SET composite_score = (SELECT sh.score FROM score_history sh
                                  WHERE sh.ticker = quant_signals.ticker AND sh.date = quant_signals.date),
               overall_signal = (SELECT sh.signal FROM score_history sh
                                 WHERE sh.ticker = quant_signals.ticker AND sh.date = quant_signals.date)
           WHERE ticker = ? AND date >= ? AND composite_score IS NULL
             AND EXISTS (SELECT 1 FROM score_history sh
                         WHERE sh.ticker = quant_signals.ticker AND sh.date = quant_signals.date)""",
        (ticker, from_date)
    )


def log_pretrade_check(
    ticker: str, scope: str, proposed_value: float, verdict: str,
    breached_constraint: Optional[str], phi_score: Optional[float],
    var_pct_of_equity: Optional[float], weighted_correlation: Optional[float],
    suggested_reduced_value: Optional[float],
) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT INTO pretrade_check_log
               (ticker, scope, proposed_value, verdict, breached_constraint, phi_score,
                var_pct_of_equity, weighted_correlation, suggested_reduced_value, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ticker, scope, proposed_value, verdict, breached_constraint, phi_score,
                var_pct_of_equity, weighted_correlation, suggested_reduced_value,
                datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()
    except Exception as e:
        logger.error("Failed to log pre-trade check for %s: %s", ticker, e)
    finally:
        if conn:
            conn.close()


# Freetrade's own label for a single gilt; gilt funds and ETFs carry other subtitles and do have prices.
_NOT_A_GILT_SQL = "LOWER(COALESCE(freetrade_subtitle, '')) != 'conventional gilt'"


def get_universe_tickers(include_non_freetrade: bool = False) -> List[str]:
    """Respects FREETRADE_ONLY_MODE (only is_freetrade=1 tickers when enabled) unless include_non_freetrade asks for every listing; conventional gilts are left out, since Yahoo has no prices for them."""
    conn = None
    try:
        config_data = load_config()
        freetrade_only = config_data.get("UI_PREFERENCES", {}).get("FREETRADE_ONLY_MODE", False) and not include_non_freetrade
        conn = get_connection()
        cursor = conn.cursor()
        if freetrade_only:
            cursor.execute(f"SELECT ticker FROM market_universe WHERE is_freetrade = 1 AND {_NOT_A_GILT_SQL}")
        else:
            cursor.execute(f"SELECT ticker FROM market_universe WHERE {_NOT_A_GILT_SQL}")
        return [row['ticker'] for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to fetch universe tickers: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def newest_quant_dates_by_exchange() -> Dict[str, List[str]]:
    """{exchange: newest priced quant_signals date of each of its scored tickers}; indexes, currencies and futures left out."""
    conn = None
    try:
        conn = get_connection()
        # One seek per ticker: quant_signals has no date index, so grouping by date reads every row.
        rows = conn.execute(
            "SELECT s.ticker, (SELECT q.date FROM quant_signals q WHERE q.ticker = s.ticker AND q.close_price IS NOT NULL "
            "ORDER BY q.date DESC LIMIT 1) AS newest FROM stock_signals s "
            "WHERE s.ticker NOT LIKE '^%' AND s.ticker NOT LIKE '%=%'"
        ).fetchall()
    finally:
        if conn:
            conn.close()

    by_exchange: Dict[str, List[str]] = {}
    for row in rows:
        exchange = ticker_exchange_or_none(row["ticker"]) if "." in row["ticker"] else "NYSE"
        if row["newest"] and exchange:
            by_exchange.setdefault(exchange, []).append(row["newest"])
    return by_exchange


def get_latest_quant_date() -> Optional[str]:
    """Date (YYYY-MM-DD) of the price-and-technicals screens: the newest day that at least half of the scored New York shares, or half of those of HOME_EXCHANGE, have reached, counting only shares with a priced quant_signals row. Other markets, indexes, currencies and futures never count, so a failed nightly scan shows."""
    by_exchange = newest_quant_dates_by_exchange()
    reached = []
    for exchange in {"NYSE", load_config().get("HOME_EXCHANGE", "NYSE")}:
        dates = sorted(by_exchange.get(exchange, []), reverse=True)
        if dates:
            reached.append(dates[(len(dates) - 1) // 2])
    return max(reached, default=None)


def get_stock_signal_tickers() -> List[str]:
    """Every ticker with a stock_signals row, i.e. the scored universe."""
    conn = None
    try:
        conn = get_connection()
        return [row['ticker'] for row in conn.execute("SELECT ticker FROM stock_signals").fetchall()]
    finally:
        if conn:
            conn.close()


def _held_and_watched_tickers() -> tuple[set, set]:
    """(held, watched) uppercased and ignored-ticker-filtered. Local imports avoid a circular
    import: db/database.py imports this module at module level, and accounts/accounts_engine.py imports
    db/database.py at module level."""
    from accounts.accounts_engine import get_combined_holdings
    from db.database import get_watchlist_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    ignored = ignored_tickers_set(load_config())

    def clean(raw) -> set:
        return {t.upper() for t in raw if t and not is_excluded_from_yahoo_fetch(t, ignored)}

    return clean(get_combined_holdings().keys()), clean(get_watchlist_tickers())


def get_portfolio_tickers() -> List[str]:
    """Held tickers, uppercased/sorted, ignored-ticker-filtered."""
    return sorted(_held_and_watched_tickers()[0])


def get_watchlist_only_tickers() -> List[str]:
    """Watchlist tickers that are not held — a ticker in both lists belongs to the portfolio list."""
    held, watched = _held_and_watched_tickers()
    return sorted(watched - held)


def get_portfolio_watchlist_tickers() -> List[str]:
    """Union of Portfolio + Watchlist tickers, uppercased/sorted, ignored-ticker-filtered."""
    held, watched = _held_and_watched_tickers()
    return sorted(held | watched)


def equity_alert_tickers(enable_portfolio: bool, enable_watchlist: bool) -> list:
    """Portfolio and/or Watchlist equities an alert job may ask Yahoo about: no funds, futures, FX, indices or ignored tickers."""
    held, watched = _held_and_watched_tickers()
    tickers = (held if enable_portfolio else set()) | (watched if enable_watchlist else set())
    return filter_equity_tickers(sorted(t for t in tickers if not t.startswith(("0P", "^")) and not t.endswith(("=F", "=X"))))


def get_alert_signal_rows(tickers: list) -> dict:
    """stock_signals name, currency, Quant Score Band, score, ATR stop and price per ticker."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" for _ in tickers)
        rows = conn.execute(
            f"SELECT ticker, company_name, currency, overall_signal, composite_score, atr_stop_loss, current_price FROM stock_signals WHERE ticker IN ({placeholders})",
            list(tickers),
        ).fetchall()
        return {row["ticker"]: dict(row) for row in rows}
    finally:
        if conn:
            conn.close()


def _ticker_scope(ticker: str, held: set, watched: set) -> str:
    if ticker in held:
        return "Portfolio"
    return "Watchlist" if ticker in watched else "Universe"


_SEARCH_SCOPE_ORDER = {"Portfolio": 0, "Watchlist": 1, "Universe": 2}


def search_local_tickers(query: str, limit: int) -> List[dict]:
    """Navbar Search matches from Portfolio, Watchlist and the universe (no Yahoo call): exact ticker, then ticker/name prefix hits, then other hits (inside a ticker, or at a word start in the name), each tier Portfolio, Watchlist, Universe."""
    return search_local_tickers_all(query)[:limit]


def search_local_tickers_all(query: str) -> List[dict]:
    """Every match of `search_local_tickers`, in its order."""
    needle = query.strip().upper()
    if not needle:
        return []
    held, watched = _held_and_watched_tickers()
    ignored = ignored_tickers_set(load_config())
    like = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """
            WITH known(ticker) AS (
                SELECT ticker FROM market_universe
                UNION SELECT ticker FROM stock_signals
                UNION SELECT value FROM json_each(?)
            ),
            named AS (
                SELECT k.ticker,
                       COALESCE(cno.display_name, NULLIF(p.company_name, k.ticker),
                                NULLIF(mu.company_name, k.ticker), NULLIF(s.company_name, k.ticker)) AS company_name,
                       p.quote_type
                FROM known k
                LEFT JOIN company_name_overrides cno ON cno.ticker = k.ticker
                LEFT JOIN asset_profiles p ON p.ticker = k.ticker
                LEFT JOIN market_universe mu ON mu.ticker = k.ticker
                LEFT JOIN stock_signals s ON s.ticker = k.ticker
            )
            SELECT ticker, company_name, quote_type FROM named
            WHERE ticker LIKE ? ESCAPE '\\' OR company_name LIKE ? ESCAPE '\\'
            """,
            (json.dumps(sorted(held | watched)), like, like),
        ).fetchall()
    finally:
        if conn:
            conn.close()

    def rank(match: dict) -> tuple:
        ticker = match["ticker"].upper()
        name = (match["company_name"] or "").upper()
        if ticker == needle or ticker.split(".")[0] == needle:
            kind = 0
        elif ticker.startswith(needle):
            kind = 1
        elif name.startswith(needle):
            kind = 2
        else:
            kind = 3
        tier = 0 if kind == 0 else 1 if kind < 3 else 2
        return (tier, _SEARCH_SCOPE_ORDER[match["scope"]], kind, ticker)

    word_start = re.compile(r"(?<![A-Z0-9])" + re.escape(needle))
    matches = [
        {
            "ticker": r["ticker"],
            "company_name": r["company_name"],
            "quote_type": r["quote_type"],
            "scope": _ticker_scope(r["ticker"].upper(), held, watched),
        }
        for r in rows
        if r["ticker"].upper() not in ignored
        and (needle in r["ticker"].upper() or word_start.search((r["company_name"] or "").upper()))
    ]
    return sorted(matches, key=rank)


def local_ticker_scopes(tickers: List[str]) -> dict:
    """{ticker: "Portfolio" | "Watchlist" | "Universe"} for the tickers the dashboard tracks; untracked tickers are absent."""
    wanted = sorted({t.upper() for t in tickers if t})
    if not wanted:
        return {}
    held, watched = _held_and_watched_tickers()
    placeholders = ",".join("?" * len(wanted))
    conn = None
    try:
        conn = get_connection()
        known = {
            row["ticker"]
            for row in conn.execute(
                f"SELECT ticker FROM market_universe WHERE ticker IN ({placeholders}) "
                f"UNION SELECT ticker FROM stock_signals WHERE ticker IN ({placeholders})",
                wanted + wanted,
            ).fetchall()
        }
    finally:
        if conn:
            conn.close()
    return {t: _ticker_scope(t, held, watched) for t in wanted if t in known or t in held or t in watched}


def get_ml_inference_tickers() -> List[str]:
    """Universe plus held/watched tickers (a Built-in Account holding has no market_universe row); [] when the universe is empty so callers fall back."""
    universe = get_universe_tickers()
    if not universe:
        return []
    return sorted(set(universe) | set(get_portfolio_watchlist_tickers()))


def get_mutual_fund_tickers(tickers: List[str]) -> set:
    """Subset of `tickers` classified MUTUALFUND — these have no intraday trading (one NAV
    print per day), so Yahoo Finance always returns empty for 5m bars. Checks asset_profiles
    and stock_signals as well as market_universe: a portfolio-only ticker bought via a
    Built-in Account (rather than imported from a Freetrade CSV export) never gets a
    market_universe row, and only picks up its quote_type via the nightly quant scan
    (stock_signals) and fundamentals profiler (asset_profiles) — which may not have run yet
    for a ticker at all (e.g. a just-closed position). Yahoo's own OEIC/mutual-fund symbol
    scheme always starts with "0P" (e.g. "0P0001RI3X.L"), so that prefix is matched directly
    without a DB round trip, guaranteeing correct classification even before any table has a row."""
    if not tickers:
        return set()
    prefix_matches = {t for t in tickers if t.startswith('0P')}
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(tickers))
        cursor.execute(
            f"SELECT ticker FROM market_universe WHERE quote_type = 'MUTUALFUND' AND ticker IN ({placeholders}) "
            f"UNION SELECT ticker FROM asset_profiles WHERE quote_type = 'MUTUALFUND' AND ticker IN ({placeholders}) "
            f"UNION SELECT ticker FROM stock_signals WHERE quote_type = 'MUTUALFUND' AND ticker IN ({placeholders})",
            tickers * 3,
        )
        return prefix_matches | {row["ticker"] for row in cursor.fetchall()}
    except Exception as e:
        logger.error("Failed to fetch mutual fund tickers: %s", e)
        return prefix_matches
    finally:
        if conn:
            conn.close()


def filter_equity_tickers(tickers: List[str]) -> List[str]:
    """Subset of `tickers` NOT classified as a non-equity quote_type (ETF, MUTUALFUND, etc.) in
    stock_signals or asset_profiles. A ticker with no quote_type recorded anywhere is treated as
    equity (kept) — callers that need certainty should already have a profiled quote_type before
    reaching here. Used to keep equity-only scans (earnings dates, insider Form 4 filings) from
    hammering Yahoo for instrument types that structurally never have that data."""
    if not tickers:
        return tickers
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker FROM stock_signals WHERE ticker IN ({placeholders}) AND quote_type IS NOT NULL AND quote_type != 'EQUITY' "
            f"UNION SELECT ticker FROM asset_profiles WHERE ticker IN ({placeholders}) AND quote_type IS NOT NULL AND quote_type != 'EQUITY'",
            tickers * 2,
        ).fetchall()
        non_equity = {row["ticker"] for row in rows}
        if non_equity:
            logger.info("Excluded %d non-equity tickers: %s", len(non_equity), sorted(non_equity))
        return [t for t in tickers if t not in non_equity]
    except Exception as e:
        logger.debug("Could not filter non-equity tickers: %s", e)
        return tickers
    finally:
        if conn:
            conn.close()


REPEATED_NEWS_SUMMARY_SQL = (
    "SELECT lower(COALESCE(publisher, '')), summary FROM news_articles WHERE summary IS NOT NULL AND summary != '' "
    "GROUP BY lower(COALESCE(publisher, '')), summary HAVING COUNT(DISTINCT headline) >= ?"
)


def get_repeated_news_summaries(conn=None) -> frozenset:
    """(lower-case publisher, summary) pairs that one publisher attached to several different headlines in `news_articles`; the one definition behind sentiment scoring and `mentions_ticker`."""
    own = conn is None
    try:
        conn = get_connection() if own else conn
        return frozenset((row[0], row[1]) for row in conn.execute(REPEATED_NEWS_SUMMARY_SQL, (NEWS_REPEATED_SUMMARY_MIN_HEADLINES,)).fetchall())
    finally:
        if own and conn:
            conn.close()


def article_summary(publisher: Optional[str], summary: Optional[str], repeated: frozenset) -> Optional[str]:
    """The summary, or None when it is one the publisher repeats across headlines (it says nothing about this article)."""
    return None if (str(publisher or "").lower(), summary) in repeated else summary


def get_next_earnings_dates(tickers: List[str]) -> dict:
    """{ticker: {"company_name", "next_earnings_date", "next_earnings_is_estimate"}} from stock_signals for `tickers` — the
    single shared read of the value written nightly by the Quant Scan (quant/quant_signals.py) and
    weekly by the Universe Fundamentals sync, both through data_sources.earnings.next_earnings()
    (Yahoo's earningsTimestamp fields and the finviz / LSE Data dates the Data Source Collector stores). Callers
    checking "does this ticker have earnings soon" must use this instead of re-deriving the date
    via a live yahoo_engine.get_ticker_info()/get_earnings_dates() call."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, company_name, next_earnings_date, next_earnings_is_estimate FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {
            row["ticker"]: {
                "company_name": row["company_name"], "next_earnings_date": row["next_earnings_date"],
                "next_earnings_is_estimate": row["next_earnings_is_estimate"],
            }
            for row in rows
        }
    except Exception as e:
        logger.error("Failed to fetch next earnings dates: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


# The scan never revisits a row, so its figures belong to no upcoming report once the date passes or stock_signals moves it.
CURRENT_EARNINGS_VOL_SQL = "ev.next_earnings_date = s.next_earnings_date AND ev.next_earnings_date >= ?"


def earnings_vol_cutoff() -> str:
    """Local date (YYYY-MM-DD) that CURRENT_EARNINGS_VOL_SQL binds as its parameter."""
    return now_local().strftime('%Y-%m-%d')


def get_earnings_moves(ticker: str) -> Optional[dict]:
    """The stored Earnings Volatility row of the ticker's upcoming report: implied move, its reason when NULL, and the range of past moves; None when the last scan holds none for that report."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            f"""SELECT ev.implied_move_pct, ev.implied_move_reason, ev.past_move_min_pct, ev.past_move_max_pct, ev.past_move_count, ev.move_sessions, ev.last_updated
                FROM earnings_volatility ev JOIN stock_signals s ON s.ticker = ev.ticker
                WHERE ev.ticker = ? AND {CURRENT_EARNINGS_VOL_SQL}""",
            (ticker, earnings_vol_cutoff()),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def get_ex_dividend_dates(tickers: List[str]) -> dict:
    """{ticker: {"company_name", "ex_dividend_date", "last_updated"}} from stock_signals for `tickers`; the date is the latest or next ex-dividend date as YYYY-MM-DD, so it can be in the past."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, company_name, ex_dividend_date, last_updated FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {
            row["ticker"]: {"company_name": row["company_name"], "ex_dividend_date": row["ex_dividend_date"], "last_updated": row["last_updated"]}
            for row in rows
        }
    except Exception as e:
        logger.error("Failed to fetch ex-dividend dates: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def _macro_release_history(conn, before: str) -> dict:
    """{(currency, event_name): results against forecast and SPY moves of the releases before `before`, so that a listed event never counts itself}, each half only with enough events; the impact rating is ignored because the feed changes it for the same release."""
    results: dict = {}
    moves: dict = {}
    for row in conn.execute(
        "SELECT currency, event_name, forecast_val, actual_val, post_event_spy_gap FROM macro_calendar "
        "WHERE is_event_passed = 1 AND date(event_date) >= date('now', ?) AND event_date < ?",
        (f"-{MACRO_RELEASE_HISTORY_YEARS} years", before),
    ):
        key = (row["currency"], row["event_name"])
        if row["forecast_val"] is not None and row["actual_val"] is not None:
            results.setdefault(key, []).append(round(row["actual_val"] - row["forecast_val"], 6))
        if row["post_event_spy_gap"] is not None:
            moves.setdefault(key, []).append(row["post_event_spy_gap"])

    history: dict = {}
    for key, differences in results.items():
        if len(differences) >= MACRO_RELEASE_MIN_RESULTS:
            above, below = sum(d > 0 for d in differences), sum(d < 0 for d in differences)
            history[key] = {"results": len(differences), "above": above, "in_line": len(differences) - above - below, "below": below}
    for key, sizes in moves.items():
        if len(sizes) >= MACRO_RELEASE_MIN_MOVES:
            history.setdefault(key, {}).update(
                {"moves": len(sizes), "move_median_pct": median(sizes), "move_min_pct": min(sizes), "move_max_pct": max(sizes)}
            )
    return history


def macro_release_history_text(history: dict) -> str:
    """One sentence per half of an event's `history`, '' when it has none."""
    parts = []
    if "results" in history:
        parts.append(f"Last {MACRO_RELEASE_HISTORY_YEARS} years: above forecast {history['above']} of {history['results']} times, in line {history['in_line']}, below {history['below']}.")
    if "moves" in history:
        parts.append(
            f"Largest S&P 500 (SPY) move in either direction in the 30 minutes after: median {history['move_median_pct']:.2f}%, "
            f"range {history['move_min_pct']:.2f}% to {history['move_max_pct']:.2f}%, {history['moves']} releases."
        )
    return " ".join(parts)


def get_upcoming_macro_events(start: str, end: str) -> dict:
    """{"events": macro_calendar rows with event_date in [start, end] (UTC "%Y-%m-%d %H:%M:%S"), oldest first, "latest_event_date": newest event_date stored or None}, each event with its `history` (_macro_release_history, {} when too few); the feed behind the table only lists the current week."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT event_date, currency, impact, event_name, forecast_val, previous_val, actual_val, "
            "forecast_text, previous_text, actual_text FROM macro_calendar WHERE event_date BETWEEN ? AND ? ORDER BY event_date ASC",
            (start, end),
        ).fetchall()
        latest = conn.execute("SELECT MAX(event_date) FROM macro_calendar").fetchone()[0]
        history = _macro_release_history(conn, start)
        events = [{**dict(row), "history": history.get((row["currency"], row["event_name"]), {})} for row in rows]
        return {"events": events, "latest_event_date": latest}
    finally:
        if conn:
            conn.close()


def macro_event_value(event: dict, field: str):
    """A `get_upcoming_macro_events` row's forecast/previous/actual as the number, else the vote split text ('7-0-2'), else None."""
    number = event.get(f"{field}_val")
    return number if number is not None else event.get(f"{field}_text")


def get_ticker_currency_map(tickers: List[str], conn) -> dict:
    """{ticker: currency} from stock_signals for `tickers`, using a caller-supplied connection
    (e.g. a job's already-open conn). Raw currency as stored (GBp/GBP not normalized) — callers
    needing pence/pounds collapsed into one bucket must do that themselves."""
    if not tickers:
        return {}
    placeholders = ",".join("?" * len(tickers))
    rows = conn.execute(
        f"SELECT ticker, currency FROM stock_signals WHERE ticker IN ({placeholders})",
        tickers,
    ).fetchall()
    return {r["ticker"]: r["currency"] for r in rows}


def get_company_names(tickers: List[str]) -> dict:
    """{ticker: company_name} from stock_signals for `tickers`. Opens its own connection —
    for batch-enriching a result set at the API/page layer, not inside an already-open job txn."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, company_name FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {r["ticker"]: r["company_name"] for r in rows if r["company_name"]}
    except Exception as e:
        logger.error("Failed to fetch company names: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def get_profile_names(tickers: List[str]) -> dict:
    """{ticker: company_name} from asset_profiles for `tickers`; the profile keeps the real name of a mutual fund whose Yahoo listing name is its ticker."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, company_name FROM asset_profiles WHERE ticker IN ({placeholders})",
            list(tickers),
        ).fetchall()
        return {r["ticker"]: r["company_name"] for r in rows if r["company_name"] and r["company_name"].strip().casefold() != r["ticker"].strip().casefold()}
    except Exception as e:
        logger.error("Failed to fetch profile names: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def get_sectors(tickers: List[str]) -> dict:
    """{ticker: sector} from stock_signals for `tickers`; tickers without a sector are absent."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, sector FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {r["ticker"]: r["sector"] for r in rows if r["sector"]}
    except Exception as e:
        logger.error("Failed to fetch sectors: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def get_forensic_flags() -> Optional[dict]:
    """{ticker: [model, ...]} of every ticker with a forensic flag (helpers.fundamentals_helpers.forensic_flags); None while no scoring run has judged any ticker."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker, forensic_flags FROM stock_signals WHERE forensic_flags IS NOT NULL ORDER BY ticker").fetchall()
        return {r["ticker"]: r["forensic_flags"].split(",") for r in rows if r["forensic_flags"]} if rows else None
    finally:
        if conn:
            conn.close()


def get_unjudged_forensic_tickers() -> List[str]:
    """Tickers with stored forensic scores that no scoring run has judged for flags: their forensic_flags is NULL, not clean."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker FROM stock_signals WHERE forensic_flags IS NULL AND forensic_last_updated IS NOT NULL").fetchall()
        return [r["ticker"] for r in rows]
    finally:
        if conn:
            conn.close()


def get_industry_unknown_tickers() -> List[str]:
    """Tickers the forensic models are not applied to because a missing industry leaves open whether the company is a lender; their empty forensic_flags is not clean."""
    conn = None
    try:
        conn = get_connection()
        return [r["ticker"] for r in conn.execute("SELECT ticker FROM stock_signals WHERE forensic_unsuited LIKE ?", (f"%{INDUSTRY_UNKNOWN}%",))]
    finally:
        if conn:
            conn.close()


def get_dividend_yields(tickers: List[str]) -> dict:
    """{ticker: dividend yield as a fraction (0.0233 = 2.33%)} from stock_signals for `tickers`; a stored 0 (non-payer) is kept, tickers with no stored yield are absent; a read failure raises."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, dividend_yield FROM stock_signals "
            f"WHERE ticker IN ({placeholders}) AND dividend_yield IS NOT NULL",
            list(tickers),
        ).fetchall()
        return {r["ticker"]: float(r["dividend_yield"]) for r in rows}
    finally:
        if conn:
            conn.close()


def upsert_quant_signal(
    ticker: str,
    date: str,
    close_price: float,
    volume: int,
    rsi_14: Optional[float] = None,
    macd: Optional[float] = None,
    macd_signal: Optional[float] = None,
    macd_hist: Optional[float] = None,
    sma_50: Optional[float] = None,
    sma_200: Optional[float] = None,
    volume_surge: Optional[bool] = None,
    bullish_cross: Optional[bool] = None,
    ml_confidence_score: Optional[float] = None,
    sentiment_score: Optional[float] = None,
    var_95: Optional[float] = None,
    cvar_95: Optional[float] = None
) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = '''
            INSERT INTO quant_signals (
                ticker, date, close_price, volume, rsi_14, macd, macd_signal, macd_hist,
                sma_50, sma_200, volume_surge, bullish_cross,
                ml_confidence_score, sentiment_score, var_95, cvar_95
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, date) DO UPDATE SET
                close_price       = excluded.close_price,
                volume            = excluded.volume,
                rsi_14            = excluded.rsi_14,
                macd              = excluded.macd,
                macd_signal       = excluded.macd_signal,
                macd_hist         = excluded.macd_hist,
                sma_50            = excluded.sma_50,
                sma_200           = excluded.sma_200,
                volume_surge      = excluded.volume_surge,
                bullish_cross     = excluded.bullish_cross,
                ml_confidence_score = COALESCE(excluded.ml_confidence_score, quant_signals.ml_confidence_score),
                sentiment_score   = COALESCE(excluded.sentiment_score, quant_signals.sentiment_score),
                var_95            = COALESCE(excluded.var_95, quant_signals.var_95),
                cvar_95           = COALESCE(excluded.cvar_95, quant_signals.cvar_95)
        '''

        cursor.execute(query, (
            ticker, date, close_price, volume, rsi_14, macd, macd_signal, macd_hist,
            sma_50, sma_200, volume_surge, bullish_cross,
            ml_confidence_score, sentiment_score, var_95, cvar_95
        ))

        conn.commit()
        return True
    except Exception as e:
        logger.error("Database insertion failed for quant_signal (%s on %s): %s", ticker, date, e)
        return False
    finally:
        if conn:
            conn.close()


def log_trap_phase(
    ticker: str,
    phase: str,
    scan_date: str,
    close_price: Optional[float],
    scan_ts: str,
    rsi: Optional[float] = None,
    ema_distance: Optional[float] = None,
    bull_trap_vol_ratio: Optional[float] = None,
    cap_vol_zscore: Optional[float] = None,
    wyckoff_bb_width: Optional[float] = None,
) -> bool:
    """Returns True if a new row was inserted, False if one already existed for this (ticker, scan_date) or on failure."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.execute(
            """INSERT OR IGNORE INTO trap_phase_history
               (ticker, phase, scan_date, scan_ts, close_price,
                rsi, ema_distance, bull_trap_vol_ratio, cap_vol_zscore, wyckoff_bb_width)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticker, phase, scan_date, scan_ts, close_price,
             rsi, ema_distance, bull_trap_vol_ratio, cap_vol_zscore, wyckoff_bb_width),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("log_trap_phase failed for %s on %s: %s", ticker, scan_date, e)
        return False
    finally:
        if conn:
            conn.close()


def get_trap_monitor_results() -> list:
    """Every `trap_monitor_results` row (one per ticker), newest scan first; a read failure raises, so it never passes for 'no phases'."""
    conn = None
    try:
        conn = get_connection()
        return [dict(r) for r in conn.execute("SELECT * FROM trap_monitor_results ORDER BY scan_ts DESC").fetchall()]
    finally:
        if conn:
            conn.close()


def get_unresolved_trap_phases(cutoff_14d: str, cutoff_30d: str) -> list:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT id, ticker, phase, scan_date, close_price,
                      direction_correct_14d, direction_correct_30d
               FROM trap_phase_history
               WHERE phase != 'NEUTRAL'
                 AND (
                   (direction_correct_14d IS NULL AND scan_date <= ?)
                   OR (direction_correct_30d IS NULL AND scan_date <= ?)
                 )
               ORDER BY scan_date""",
            (cutoff_14d, cutoff_30d),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_unresolved_trap_phases failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def update_trap_phase_actual(
    row_id: int,
    horizon: int,
    actual_price: float,
    actual_date: str,
    direction_correct: Optional[int],
) -> None:
    price_col   = f"actual_price_{horizon}d"
    date_col    = f"actual_date_{horizon}d"
    correct_col = f"direction_correct_{horizon}d"
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            f"UPDATE trap_phase_history SET {price_col}=?, {date_col}=?, {correct_col}=? WHERE id=?",
            (actual_price, actual_date, direction_correct, row_id),
        )
        conn.commit()
    except Exception as e:
        logger.error("update_trap_phase_actual failed for id %s horizon %sd: %s", row_id, horizon, e)
    finally:
        if conn:
            conn.close()


def batch_update_trap_phase_actuals(
    payloads: list[tuple[int, int, float, str, int]],
) -> None:
    """Single-transaction update; each payload is (row_id, horizon, actual_price, actual_date, direction_correct)."""
    if not payloads:
        return
    conn = None
    try:
        conn = get_connection()
        for row_id, horizon, actual_price, actual_date, direction_correct in payloads:
            price_col   = f"actual_price_{horizon}d"
            date_col    = f"actual_date_{horizon}d"
            correct_col = f"direction_correct_{horizon}d"
            conn.execute(
                f"UPDATE trap_phase_history SET {price_col}=?, {date_col}=?, {correct_col}=? WHERE id=?",
                (actual_price, actual_date, direction_correct, row_id),
            )
        conn.commit()
    except Exception as e:
        logger.error("batch_update_trap_phase_actuals failed (%d rows): %s", len(payloads), e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


def get_trap_phase_accuracy() -> dict:
    conn = None
    try:
        conn = get_connection()
        phases = [
            dict(r) for r in conn.execute(
                """SELECT
                    phase,
                    COUNT(*) AS total,
                    SUM(CASE WHEN direction_correct_14d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_14d,
                    ROUND(AVG(CASE WHEN direction_correct_14d IS NOT NULL
                              THEN direction_correct_14d END) * 100, 1) AS accuracy_14d,
                    SUM(CASE WHEN direction_correct_30d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_30d,
                    ROUND(AVG(CASE WHEN direction_correct_30d IS NOT NULL
                              THEN direction_correct_30d END) * 100, 1) AS accuracy_30d
                   FROM trap_phase_history
                   WHERE phase != 'NEUTRAL'
                   GROUP BY phase
                   ORDER BY phase"""
            ).fetchall()
        ]
        overall = dict(conn.execute(
            """SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN direction_correct_14d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_14d,
                ROUND(AVG(CASE WHEN direction_correct_14d IS NOT NULL
                          THEN direction_correct_14d END) * 100, 1) AS accuracy_14d,
                SUM(CASE WHEN direction_correct_30d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_30d,
                ROUND(AVG(CASE WHEN direction_correct_30d IS NOT NULL
                          THEN direction_correct_30d END) * 100, 1) AS accuracy_30d
               FROM trap_phase_history
               WHERE phase != 'NEUTRAL'"""
        ).fetchone())
        return {"phases": phases, "overall": overall}
    except Exception as e:
        logger.error("get_trap_phase_accuracy failed: %s", e)
        return {"phases": [], "overall": {}}
    finally:
        if conn:
            conn.close()


def log_pattern_detection(
    ticker: str,
    pattern_family: str,
    pattern_type: str,
    phase: str,
    scan_date: str,
    close_price: Optional[float],
    scan_ts: str,
    measured_target: Optional[float] = None,
    volume_confirms: Optional[bool] = None,
    rsi_divergence: Optional[bool] = None,
    pattern_r2: Optional[float] = None,
    prior_trend_pct: Optional[float] = None,
) -> bool:
    """Returns True if a new row was inserted, False if one already existed for this
    (ticker, scan_date, pattern_family, pattern_type) or on failure — lets callers (the
    historical backfill) count genuinely new rows logged."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.execute(
            """INSERT OR IGNORE INTO pattern_detection_history
               (ticker, pattern_family, pattern_type, phase, scan_date, scan_ts, close_price,
                measured_target, volume_confirms, rsi_divergence, pattern_r2, prior_trend_pct)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticker, pattern_family, pattern_type, phase, scan_date, scan_ts, close_price,
             measured_target,
             None if volume_confirms is None else int(volume_confirms),
             None if rsi_divergence is None else int(rsi_divergence),
             pattern_r2, prior_trend_pct),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("log_pattern_detection failed for %s on %s: %s", ticker, scan_date, e)
        return False
    finally:
        if conn:
            conn.close()


def get_unresolved_pattern_detections(cutoff_14d: str, cutoff_30d: str) -> list:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT id, ticker, pattern_family, pattern_type, phase, scan_date, close_price,
                      direction_correct_14d, direction_correct_30d
               FROM pattern_detection_history
               WHERE phase = 'CONFIRMED'
                 AND (
                   (direction_correct_14d IS NULL AND scan_date <= ?)
                   OR (direction_correct_30d IS NULL AND scan_date <= ?)
                 )
               ORDER BY scan_date""",
            (cutoff_14d, cutoff_30d),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_unresolved_pattern_detections failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def batch_update_pattern_detection_actuals(
    payloads: list[tuple[int, int, float, str, int]],
) -> None:
    """Single-transaction update; each payload is (row_id, horizon, actual_price, actual_date, direction_correct)."""
    if not payloads:
        return
    conn = None
    try:
        conn = get_connection()
        for row_id, horizon, actual_price, actual_date, direction_correct in payloads:
            price_col   = f"actual_price_{horizon}d"
            date_col    = f"actual_date_{horizon}d"
            correct_col = f"direction_correct_{horizon}d"
            conn.execute(
                f"UPDATE pattern_detection_history SET {price_col}=?, {date_col}=?, {correct_col}=? WHERE id=?",
                (actual_price, actual_date, direction_correct, row_id),
            )
        conn.commit()
    except Exception as e:
        logger.error("batch_update_pattern_detection_actuals failed (%d rows): %s", len(payloads), e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


def get_pattern_detection_accuracy(pattern_family: Optional[str] = None) -> dict:
    conn = None
    try:
        conn = get_connection()
        family_filter = "AND pattern_family = ?" if pattern_family else ""
        params = (pattern_family,) if pattern_family else ()
        patterns = [
            dict(r) for r in conn.execute(
                f"""SELECT
                    pattern_family,
                    pattern_type,
                    COUNT(*) AS total,
                    SUM(CASE WHEN direction_correct_14d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_14d,
                    ROUND(AVG(CASE WHEN direction_correct_14d IS NOT NULL
                              THEN direction_correct_14d END) * 100, 1) AS accuracy_14d,
                    SUM(CASE WHEN direction_correct_30d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_30d,
                    ROUND(AVG(CASE WHEN direction_correct_30d IS NOT NULL
                              THEN direction_correct_30d END) * 100, 1) AS accuracy_30d
                   FROM pattern_detection_history
                   WHERE phase = 'CONFIRMED' {family_filter}
                   GROUP BY pattern_family, pattern_type
                   ORDER BY pattern_family, pattern_type""",
                params,
            ).fetchall()
        ]
        overall = dict(conn.execute(
            f"""SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN direction_correct_14d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_14d,
                ROUND(AVG(CASE WHEN direction_correct_14d IS NOT NULL
                          THEN direction_correct_14d END) * 100, 1) AS accuracy_14d,
                SUM(CASE WHEN direction_correct_30d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_30d,
                ROUND(AVG(CASE WHEN direction_correct_30d IS NOT NULL
                          THEN direction_correct_30d END) * 100, 1) AS accuracy_30d
               FROM pattern_detection_history
               WHERE phase = 'CONFIRMED' {family_filter}""",
            params,
        ).fetchone())
        return {"patterns": patterns, "overall": overall}
    except Exception as e:
        logger.error("get_pattern_detection_accuracy failed: %s", e)
        return {"patterns": [], "overall": {}}
    finally:
        if conn:
            conn.close()


def get_unresolved_predicted_movers(cutoff: str) -> list:
    """Every predicted_movers_history row whose ~10-trading-day target has passed but hasn't
    been resolved yet — scanned in full each run (catch-up discipline), not just the newest."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT id, ticker, predicted_date, close_price, price_q10, price_q90, target_date
               FROM predicted_movers_history
               WHERE actual_price IS NULL AND target_date <= ?
               ORDER BY target_date""",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_unresolved_predicted_movers failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def batch_update_predicted_movers_actuals(
    payloads: list[tuple[int, float, str, int]],
) -> None:
    """Single-transaction update; each payload is
    (row_id, actual_price, actual_date, within_band_correct)."""
    if not payloads:
        return
    conn = None
    try:
        conn = get_connection()
        for row_id, actual_price, actual_date, within_band_correct in payloads:
            conn.execute(
                """UPDATE predicted_movers_history
                   SET actual_price=?, actual_date=?, within_band_correct=?
                   WHERE id=?""",
                (actual_price, actual_date, within_band_correct, row_id),
            )
        conn.commit()
    except Exception as e:
        logger.error("batch_update_predicted_movers_actuals failed (%d rows): %s", len(payloads), e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


def get_predicted_movers_history(scope: str) -> list:
    """Every logged 10-Day Price Range of `scope`, resolved or not (actual_price is None until its target date has passed)."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT ticker, predicted_date, predicted_ts, price_q10, price_q90, actual_price
               FROM predicted_movers_history WHERE scope = ? ORDER BY predicted_date, ticker""",
            (scope,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def get_first_close_on_or_after(conn, ticker: str, date: str) -> Optional[dict]:
    """First quant_signals (date, close_price) on/after `date` — the shared 'resolve the actual outcome' lookup."""
    row = conn.execute(
        """SELECT date, close_price FROM quant_signals
           WHERE ticker=? AND date>=? ORDER BY date ASC LIMIT 1""",
        (ticker, date),
    ).fetchone()
    return dict(row) if row else None


def outcome_close_on_logged_scale(conn, ticker: str, logged_price: float, logged_date: str, target_date: str) -> Optional[dict]:
    """First quant_signals (date, close_price) on/after target_date, with close_price on the scale of a price logged earlier: a split moves every stored close, but not that price. Without a stored close of the logged days to compare it with, the close is returned as stored. None while there is no such close, or while a price jump between the days cannot be told from a split; close_price None once that lasted LOGGED_OUTCOME_MAX_WAIT_DAYS."""
    outcome = conn.execute("SELECT date, close_price FROM quant_signals WHERE ticker=? AND date>=? AND close_price > 0 ORDER BY date ASC LIMIT 1", (ticker, target_date)).fetchone()
    if outcome is None:
        return None
    oldest = (datetime.strptime(logged_date, "%Y-%m-%d") - timedelta(days=LOGGED_PRICE_CLOSE_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    logged = conn.execute(
        "SELECT date, close_price FROM quant_signals WHERE ticker=? AND date BETWEEN ? AND ? AND close_price > 0 ORDER BY date DESC", (ticker, oldest, logged_date)).fetchall()
    if not logged:
        return dict(outcome)
    # One close near the logged price is enough: a large move on the logged day leaves the day before it near.
    near = next((row for row in logged if _same_price_scale(row["close_price"], logged_price)), None)
    if near is None:
        return {"date": outcome["date"], "close_price": logged_price * outcome["close_price"] / logged[0]["close_price"]}
    if _same_price_scale(outcome["close_price"], near["close_price"]):
        return dict(outcome)
    file_move = _settled_file_move(ticker, near["date"], outcome["date"])
    if file_move is None:
        waited = datetime.now(timezone.utc).date() - _Date.fromisoformat(outcome["date"])
        return {"date": outcome["date"], "close_price": None} if waited.days > LOGGED_OUTCOME_MAX_WAIT_DAYS else None
    if _same_price_scale(outcome["close_price"] / near["close_price"], file_move):
        return dict(outcome)
    return {"date": outcome["date"], "close_price": logged_price * file_move}


def _same_price_scale(a: float, b: float) -> bool:
    return 1 / PRICE_STEP_RATIO < a / b < PRICE_STEP_RATIO


def _settled_file_move(ticker: str, first_day: str, last_day: str) -> Optional[float]:
    """last close / first close in the history file, or None when it lacks one of them, or still ends on a day that jumped: Yahoo may not have adjusted the older closes for a split of that day yet."""
    from helpers.price_history_helpers import load_daily_close
    closes = load_daily_close(ticker, read_only=True)
    if closes is None:
        return None
    by_day = dict(zip(closes.index.strftime("%Y-%m-%d"), closes.tolist()))
    first, last = by_day.get(first_day), by_day.get(last_day)
    if not first or not last:
        return None
    days = list(by_day)
    if days[-1] == last_day and len(days) > 1 and not _same_price_scale(last, by_day[days[-2]]):
        return None
    return last / first


def get_split_suspect_tickers(tickers: Iterable[str]) -> set:
    """Those of `tickers` whose newest scanned quant_signals row (a later ML backfill row has no split_suspect) says the daily history looks like an unadjusted reverse split (quant.indicators.looks_like_unadjusted_split); rankings and forecasts leave them out. A read failure raises."""
    wanted = sorted(set(tickers))
    since = report_quant_fresh_since()
    suspects = set()
    conn = None
    try:
        conn = get_connection()
        for i in range(0, len(wanted), _LIQUIDITY_CHUNK):
            chunk = wanted[i:i + _LIQUIDITY_CHUNK]
            suspects.update(r["ticker"] for r in conn.execute(
                "SELECT qs.ticker FROM quant_signals qs WHERE qs.split_suspect = 1 AND qs.date >= ? "
                f"AND qs.ticker IN ({','.join('?' * len(chunk))}) "
                "AND NOT EXISTS (SELECT 1 FROM quant_signals newer WHERE newer.ticker = qs.ticker AND newer.date > qs.date AND newer.split_suspect IS NOT NULL)",
                (since, *chunk),
            ))
        return suspects
    finally:
        if conn:
            conn.close()


_NO_NEWER_CLOSE_SQL = """AND NOT EXISTS (
                      SELECT 1 FROM quant_signals qs3
                      WHERE qs3.ticker = qs.ticker AND qs3.date > qs.date
                        AND qs3.close_price IS NOT NULL
                  )"""


def get_latest_quantile_bands(tickers: list, newest_close_only: bool = True) -> list:
    """Latest quant_signals row per ticker with a price_q10/price_q90 scored inside the ml_fresh_since() window; the one reader of the 10-Day Price Range. price_q50 is recorded for a later test and must not be shown or sent anywhere. By default a ticker with a newer close is skipped (10-Day Price Range, /earnings-volatility); newest_close_only=False keeps it for display with its own quantile_scored_at (Stock Detail, MCP snapshot)."""
    if not tickers:
        return []
    fresh_since = ml_fresh_since()
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        newer_close_clause = _NO_NEWER_CLOSE_SQL if newest_close_only else ""
        rows = conn.execute(
            f"""SELECT qs.ticker, qs.date, qs.close_price, qs.price_q10, qs.price_q50, qs.price_q90, qs.hist_vol_20, qs.quantile_scored_at
                FROM quant_signals qs
                WHERE qs.ticker IN ({placeholders})
                  AND qs.price_q10 IS NOT NULL AND qs.price_q90 IS NOT NULL
                  AND qs.quantile_scored_at >= ?
                  AND qs.date = (
                      SELECT MAX(qs2.date) FROM quant_signals qs2
                      WHERE qs2.ticker = qs.ticker
                        AND qs2.price_q10 IS NOT NULL AND qs2.price_q90 IS NOT NULL
                        AND qs2.quantile_scored_at >= ?
                  )
                  {newer_close_clause}""",
            [*tickers, fresh_since, fresh_since],
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_latest_quantile_bands failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_latest_composite_scores(tickers: list) -> list:
    """Latest quant_signals row per ticker with a non-null composite_score (ticker, date, close_price, composite_score)."""
    if not tickers:
        return []
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"""SELECT qs.ticker, qs.date, qs.close_price, qs.composite_score
                FROM quant_signals qs
                WHERE qs.ticker IN ({placeholders})
                  AND qs.composite_score IS NOT NULL
                  AND qs.date = (
                      SELECT MAX(qs2.date) FROM quant_signals qs2
                      WHERE qs2.ticker = qs.ticker AND qs2.composite_score IS NOT NULL
                  )""",
            tickers,
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_latest_composite_scores failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def log_earnings_drift_prediction(
    ticker: str, earnings_date: str, predicted_ts: str, pre_earnings_close: float,
    sample_size: Optional[int],
    predicted_pct_1d: Optional[float], target_date_1d: str,
    predicted_pct_5d: Optional[float], target_date_5d: str,
    predicted_pct_20d: Optional[float], target_date_20d: str,
) -> None:
    """Logs (or, while unresolved, refreshes) a post-earnings drift prediction. Uses ON CONFLICT
    DO UPDATE rather than INSERT OR REPLACE (mirrors quant/quant_signals.py's own reasoning for the
    same choice) so a daily re-run in the days before earnings can re-anchor pre_earnings_close
    to a fresher close without a bare REPLACE resetting id/actual_* columns — and the WHERE guard
    ensures a row that has already started resolving is never clobbered by a stale re-run."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT INTO earnings_drift_predictions
               (ticker, earnings_date, predicted_ts, pre_earnings_close, sample_size,
                predicted_pct_1d, target_date_1d,
                predicted_pct_5d, target_date_5d,
                predicted_pct_20d, target_date_20d)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(ticker, earnings_date) DO UPDATE SET
                   predicted_ts = excluded.predicted_ts,
                   pre_earnings_close = excluded.pre_earnings_close,
                   sample_size = excluded.sample_size,
                   predicted_pct_1d = excluded.predicted_pct_1d,
                   target_date_1d = excluded.target_date_1d,
                   predicted_pct_5d = excluded.predicted_pct_5d,
                   target_date_5d = excluded.target_date_5d,
                   predicted_pct_20d = excluded.predicted_pct_20d,
                   target_date_20d = excluded.target_date_20d
               WHERE earnings_drift_predictions.direction_correct_1d IS NULL""",
            (ticker, earnings_date, predicted_ts, pre_earnings_close, sample_size,
             predicted_pct_1d, target_date_1d,
             predicted_pct_5d, target_date_5d,
             predicted_pct_20d, target_date_20d),
        )
        conn.commit()
    except Exception as e:
        logger.error("log_earnings_drift_prediction failed for %s on %s: %s", ticker, earnings_date, e)
    finally:
        if conn:
            conn.close()


def get_unresolved_earnings_drift(cutoff: str) -> list:
    """Every earnings_drift_predictions row with at least one horizon whose target_date has
    passed but hasn't been resolved yet — 3-horizon generalization of
    get_unresolved_trap_phases's 2-cutoff pattern. Scanned in full each run (catch-up
    discipline), not just the newest."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT id, ticker, pre_earnings_close, predicted_ts,
                      predicted_pct_1d, target_date_1d, actual_date_1d, direction_correct_1d,
                      predicted_pct_5d, target_date_5d, actual_date_5d, direction_correct_5d,
                      predicted_pct_20d, target_date_20d, actual_date_20d, direction_correct_20d
               FROM earnings_drift_predictions
               WHERE (direction_correct_1d IS NULL AND actual_date_1d IS NULL AND target_date_1d <= ?)
                  OR (direction_correct_5d IS NULL AND actual_date_5d IS NULL AND target_date_5d <= ?)
                  OR (direction_correct_20d IS NULL AND actual_date_20d IS NULL AND target_date_20d <= ?)
               ORDER BY earnings_date""",
            (cutoff, cutoff, cutoff),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_unresolved_earnings_drift failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def batch_update_earnings_drift_actuals(
    payloads: list,
) -> None:
    """Single-transaction update; each payload is (row_id, horizon, actual_price, actual_date,
    direction_correct), with price and direction None for an outcome closed without a result. horizon in {1, 5, 20} selects the
    actual_price_{h}d/actual_date_{h}d/direction_correct_{h}d column triple — byte-for-byte the
    pattern in batch_update_trap_phase_actuals."""
    if not payloads:
        return
    conn = None
    try:
        conn = get_connection()
        for row_id, horizon, actual_price, actual_date, direction_correct in payloads:
            price_col = f"actual_price_{horizon}d"
            date_col = f"actual_date_{horizon}d"
            correct_col = f"direction_correct_{horizon}d"
            conn.execute(
                f"UPDATE earnings_drift_predictions SET {price_col}=?, {date_col}=?, {correct_col}=? WHERE id=?",
                (actual_price, actual_date, direction_correct, row_id),
            )
        conn.commit()
    except Exception as e:
        logger.error("batch_update_earnings_drift_actuals failed (%d rows): %s", len(payloads), e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


def get_latest_resolved_earnings_drift(ticker: str) -> dict:
    """Most recent resolved earnings_drift_predictions row per horizon for one ticker. Each
    horizon resolves independently (1d well before 20d), so the row satisfying "latest resolved"
    can differ by horizon once a ticker's most recent earnings event has only partially resolved."""
    conn = None
    result = {1: None, 5: None, 20: None}
    try:
        conn = get_connection()
        for horizon in (1, 5, 20):
            row = conn.execute(
                f"""SELECT earnings_date, direction_correct_{horizon}d AS direction_correct
                    FROM earnings_drift_predictions
                    WHERE ticker = ? AND direction_correct_{horizon}d IS NOT NULL
                    ORDER BY earnings_date DESC LIMIT 1""",
                (ticker,),
            ).fetchone()
            if row:
                result[horizon] = dict(row)
        return result
    except Exception as e:
        logger.error("get_latest_resolved_earnings_drift failed for %s: %s", ticker, e)
        return result
    finally:
        if conn:
            conn.close()


def get_earnings_drift_accuracy() -> dict:
    """Per-ticker + overall direction-match hit rates at 1/5/20 trading days — exact SQL shape
    of get_trap_phase_accuracy(), grouped by ticker instead of phase."""
    conn = None
    try:
        conn = get_connection()
        by_ticker = [
            dict(r) for r in conn.execute(
                """SELECT
                    ticker,
                    COUNT(*) AS total,
                    SUM(CASE WHEN direction_correct_1d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_1d,
                    ROUND(AVG(CASE WHEN direction_correct_1d IS NOT NULL
                              THEN direction_correct_1d END) * 100, 1) AS accuracy_1d,
                    SUM(CASE WHEN direction_correct_5d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_5d,
                    ROUND(AVG(CASE WHEN direction_correct_5d IS NOT NULL
                              THEN direction_correct_5d END) * 100, 1) AS accuracy_5d,
                    SUM(CASE WHEN direction_correct_20d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_20d,
                    ROUND(AVG(CASE WHEN direction_correct_20d IS NOT NULL
                              THEN direction_correct_20d END) * 100, 1) AS accuracy_20d
                   FROM earnings_drift_predictions
                   GROUP BY ticker
                   ORDER BY ticker"""
            ).fetchall()
        ]
        overall = dict(conn.execute(
            """SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN direction_correct_1d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_1d,
                ROUND(AVG(CASE WHEN direction_correct_1d IS NOT NULL
                          THEN direction_correct_1d END) * 100, 1) AS accuracy_1d,
                SUM(CASE WHEN direction_correct_5d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_5d,
                ROUND(AVG(CASE WHEN direction_correct_5d IS NOT NULL
                          THEN direction_correct_5d END) * 100, 1) AS accuracy_5d,
                SUM(CASE WHEN direction_correct_20d IS NOT NULL THEN 1 ELSE 0 END) AS resolved_20d,
                ROUND(AVG(CASE WHEN direction_correct_20d IS NOT NULL
                          THEN direction_correct_20d END) * 100, 1) AS accuracy_20d
               FROM earnings_drift_predictions"""
        ).fetchone())
        return {"by_ticker": by_ticker, "overall": overall}
    except Exception as e:
        logger.error("get_earnings_drift_accuracy failed: %s", e)
        return {"by_ticker": [], "overall": {}}
    finally:
        if conn:
            conn.close()


def get_earnings_drift_events() -> list:
    """Per-event rows (one per ticker+earnings_date) with actual_pct_Nd derived from actual_price_Nd/pre_earnings_close, for get_earnings_drift_accuracy_summary()'s drill-down."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT
                ticker, earnings_date, pre_earnings_close,
                predicted_pct_1d, target_date_1d, actual_date_1d, direction_correct_1d,
                CASE WHEN actual_price_1d IS NOT NULL THEN
                    ROUND((actual_price_1d - pre_earnings_close) / pre_earnings_close * 100, 2)
                END AS actual_pct_1d,
                predicted_pct_5d, target_date_5d, actual_date_5d, direction_correct_5d,
                CASE WHEN actual_price_5d IS NOT NULL THEN
                    ROUND((actual_price_5d - pre_earnings_close) / pre_earnings_close * 100, 2)
                END AS actual_pct_5d,
                predicted_pct_20d, target_date_20d, actual_date_20d, direction_correct_20d,
                CASE WHEN actual_price_20d IS NOT NULL THEN
                    ROUND((actual_price_20d - pre_earnings_close) / pre_earnings_close * 100, 2)
                END AS actual_pct_20d
               FROM earnings_drift_predictions
               ORDER BY ticker, earnings_date DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_earnings_drift_events failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


_REGISTRY_COLUMNS = (
    "ticker", "display_name", "region", "asset_type", "exchange", "currency",
    "future_ticker", "future_display_name", "invert_color", "is_pulse_tile",
    "pulse_sort_order", "is_pulse_mobile", "sort_order", "enabled",
    "context_blurb", "baseline_parquet",
)


def get_ticker_registry(enabled_only: bool = True) -> List[dict]:
    """Single source of truth for every index/commodity/FX ticker used by the Markets page and
    Market Pulse — see AGENTS.md central-engine rule on market_ticker_registry."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        query = "SELECT * FROM market_ticker_registry"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY region, sort_order"
        cursor.execute(query)
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to fetch ticker registry: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_rate_tickers() -> set:
    """Registry tickers whose value is a yield, not a price (^TNX, ^TYX, UK10YG)."""
    return {row["ticker"] for row in get_ticker_registry(enabled_only=False) if row["asset_type"] == "Rate"}


def get_registry_spot_future_tickers(enabled_only: bool = True) -> List[str]:
    """Pure registry ticker/future_ticker list (no live market-state read), shared by data_engine and markets_engine so neither depends on the other."""
    tickers: List[str] = []
    for row in get_ticker_registry(enabled_only=enabled_only):
        for ticker in (row.get("ticker"), row.get("future_ticker")):
            if ticker:
                tickers.append(ticker)
    return tickers


def get_ticker_registry_row(ticker: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM market_ticker_registry WHERE ticker = ?", (ticker,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to fetch ticker registry row for %s: %s", ticker, e)
        return None
    finally:
        if conn:
            conn.close()


def get_ticker_registry_row_by_future(future_ticker: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM market_ticker_registry WHERE future_ticker = ?", (future_ticker,))
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to fetch ticker registry row for future %s: %s", future_ticker, e)
        return None
    finally:
        if conn:
            conn.close()


def get_ticker_registry_row_by_exchange(exchange: str, asset_type: str = "Index") -> Optional[dict]:
    """Canonical index for an exchange, e.g. LSE -> FTSE 100 not FTSE 250, via sort_order."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM market_ticker_registry WHERE exchange = ? AND asset_type = ? "
            "AND enabled = 1 ORDER BY sort_order LIMIT 1",
            (exchange, asset_type),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to fetch ticker registry row for exchange %s: %s", exchange, e)
        return None
    finally:
        if conn:
            conn.close()


def upsert_ticker_registry_row(**fields) -> bool:
    """Insert or fully update one market_ticker_registry row. `ticker` is required; any other
    _REGISTRY_COLUMNS field omitted falls back to its table default on insert, or is left
    untouched on update (omitted from the ON CONFLICT SET clause entirely)."""
    ticker = fields.get("ticker")
    if not ticker:
        logger.error("upsert_ticker_registry_row requires a ticker")
        return False
    future_ticker = fields.get("future_ticker")
    if not is_valid_ticker(ticker) or (future_ticker and not is_valid_ticker(future_ticker)):
        logger.error("Refused registry row %r: invalid ticker or future_ticker %r", ticker, future_ticker)
        return False
    cols = [c for c in _REGISTRY_COLUMNS if c in fields]
    if "ticker" not in cols:
        cols.insert(0, "ticker")
    placeholders = ", ".join("?" for _ in cols)
    update_clause = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "ticker")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            f"""INSERT INTO market_ticker_registry ({", ".join(cols)}, updated_at)
                VALUES ({placeholders}, datetime('now'))
                ON CONFLICT(ticker) DO UPDATE SET {update_clause}, updated_at = datetime('now')""",
            [fields.get(c) for c in cols],
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error("Failed to upsert ticker registry row for %s: %s", ticker, e)
        return False
    finally:
        if conn:
            conn.close()


def soft_delete_ticker_registry_row(ticker: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE market_ticker_registry SET enabled = 0, updated_at = datetime('now') WHERE ticker = ?",
            (ticker,),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to soft-delete ticker registry row for %s: %s", ticker, e)
        return False
    finally:
        if conn:
            conn.close()


def add_ticker_note(ticker: str, note_text: str) -> Optional[int]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT INTO ticker_notes (ticker, note_text, created_at) VALUES (?, ?, ?)",
            (ticker, note_text, now),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception as e:
        logger.error("add_ticker_note failed for %s: %s", ticker, e)
        return None
    finally:
        if conn:
            conn.close()


def get_ticker_notes(ticker: str) -> List[dict]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT id, ticker, note_text, created_at, updated_at FROM ticker_notes "
            "WHERE ticker = ? ORDER BY created_at DESC, id DESC",
            (ticker,),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_ticker_notes failed for %s: %s", ticker, e)
        return []
    finally:
        if conn:
            conn.close()


def update_ticker_note(note_id: int, ticker: str, note_text: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "UPDATE ticker_notes SET note_text = ?, updated_at = ? WHERE id = ? AND ticker = ?",
            (note_text, now, note_id, ticker),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("update_ticker_note failed for id %s: %s", note_id, e)
        return False
    finally:
        if conn:
            conn.close()


def delete_ticker_note(note_id: int, ticker: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ticker_notes WHERE id = ? AND ticker = ?", (note_id, ticker))
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("delete_ticker_note failed for id %s: %s", note_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_all_ticker_notes_grouped() -> List[dict]:
    """One entry per ticker with its full note history nested, ordered by each ticker's most
    recent note — powers the Ticker Notes report (single query, no per-ticker N+1 fetch)."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT id, ticker, note_text, created_at, updated_at FROM ticker_notes ORDER BY ticker, created_at DESC, id DESC"
        ).fetchall()
        grouped: dict = {}
        order: List[str] = []
        for r in rows:
            ticker = r["ticker"]
            if ticker not in grouped:
                grouped[ticker] = []
                order.append(ticker)
            grouped[ticker].append(dict(r))
        result = [{"ticker": t, "notes": grouped[t]} for t in order]
        result.sort(key=lambda e: e["notes"][0]["created_at"], reverse=True)
        return result
    except Exception as e:
        logger.error("get_all_ticker_notes_grouped failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_auction_summary() -> List[dict]:
    """Last 6 Treasury auctions (any maturity) within the last 30 days — the "any weak?" window
    the Treasury Auction Demand banner/sensor is derived from."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT maturity_label, auction_date, bid_to_cover, tail_bp, alert_fired
               FROM treasury_auction_results
               WHERE auction_date >= date('now', '-30 days')
               ORDER BY auction_date DESC, maturity_label ASC
               LIMIT 6"""
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("get_auction_summary failed: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_cached_fx_quote(pair: str):
    inverse = pair[3:6] + pair[:3] + "=X"
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT ticker, fx_rate, fx_updated_at FROM market_pulse_cache WHERE ticker IN (?, ?)",
            (pair, inverse),
        ).fetchall()
        quotes = []
        for row in rows:
            rate, updated = row["fx_rate"], row["fx_updated_at"]
            if rate is not None and updated is not None:
                quotes.append({"rate": rate if row["ticker"] == pair else 1 / rate, "updated_at": updated, "stored_pair": row["ticker"]})
        return max(quotes, key=lambda quote: quote["updated_at"]) if quotes else None
    finally:
        if conn:
            conn.close()


_FX_QUOTE_UPSERT = """INSERT INTO market_pulse_cache (ticker, price, last_updated, fx_rate, fx_updated_at)
    VALUES (?, ?, ?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET
    fx_rate = excluded.fx_rate, fx_updated_at = excluded.fx_updated_at"""
_FX_QUOTE_NEWER_ONLY = " WHERE market_pulse_cache.fx_updated_at IS NULL OR excluded.fx_updated_at >= market_pulse_cache.fx_updated_at"


def _write_fx_quote(conn, sql: str, pair: str, rate: float, updated_at: float, fetched) -> None:
    from data_sources import provenance
    from data_sources.types import Dataset, Fetched

    if conn.execute(sql, (pair, rate, updated_at, rate, updated_at)).rowcount:
        provenance.record(conn, Dataset.FX_RATE, pair, {"fx_rate": fetched or Fetched(value=rate, source=provenance.YAHOO, fetched_at=updated_at)})


def upsert_fx_quote(pair: str, rate: float, updated_at: float, conn=None, fetched=None):
    """With no `conn` the write commits itself and, if the database stays locked, is retried later; a retried quote never replaces a newer one, so `fx_rate` and `fx_updated_at` stay paired. `fetched` names the source of a rate that is not Yahoo's; every write records or clears it."""
    if conn is not None:
        _write_fx_quote(conn, _FX_QUOTE_UPSERT + (_FX_QUOTE_NEWER_ONLY if replaying_deferred_write() else ""), pair, rate, updated_at, fetched)
        return

    def write():
        own_conn = None
        try:
            own_conn = get_connection()
            _write_fx_quote(own_conn, _FX_QUOTE_UPSERT + (_FX_QUOTE_NEWER_ONLY if replaying_deferred_write() else ""), pair, rate, updated_at, fetched)
            own_conn.commit()
        finally:
            if own_conn:
                own_conn.close()

    write_or_defer(f"FX quote {pair}", write)


def get_instrument_sessions() -> dict:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT ticker, exchange_tz, regular_end, updated_at FROM instrument_sessions").fetchall()
        return {
            row["ticker"]: {"tz": row["exchange_tz"], "regular_end": row["regular_end"], "updated_at": parse_utc_epoch(row["updated_at"])}
            for row in rows
        }
    except Exception as e:
        logger.error("Failed to read instrument sessions: %s", e)
        return {}
    finally:
        if conn:
            conn.close()


def upsert_instrument_session(ticker: str, exchange_tz: str, regular_end: str) -> bool:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """INSERT INTO instrument_sessions (ticker, exchange_tz, regular_end, updated_at)
            VALUES (?, ?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET
            exchange_tz = excluded.exchange_tz, regular_end = excluded.regular_end, updated_at = excluded.updated_at""",
            (ticker, exchange_tz, regular_end, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error("Failed to save instrument session for %s: %s", ticker, e)
        return False
    finally:
        if conn:
            conn.close()


def refresh_job_average_duration(cursor, job_id: Optional[str] = None) -> None:
    """Sets scheduler_run_log.avg_duration_sec to the mean of each job's last successful runs; a job with no successful run keeps its value."""
    cursor.execute(
        "UPDATE scheduler_run_log SET avg_duration_sec = ("
        "SELECT AVG(duration_sec) FROM ("
        "SELECT duration_sec FROM scheduler_run_history "
        "WHERE job_id = scheduler_run_log.job_id AND status = 'success' "
        "ORDER BY started_at DESC, id DESC LIMIT ?)) "
        "WHERE (? IS NULL OR job_id = ?) AND EXISTS ("
        "SELECT 1 FROM scheduler_run_history "
        "WHERE job_id = scheduler_run_log.job_id AND status = 'success')",
        (SCHEDULER_RUN_HISTORY_LIMIT, job_id, job_id),
    )


def record_nextcloud_talk_attempt(ok: bool, error: Optional[str] = None) -> None:
    """Counts one real Talk send in today's (UTC) row; a missing configuration is never an attempt."""
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    if ok:
        sql = ("INSERT INTO nextcloud_talk_stats (stat_date, sent, last_success_utc) VALUES (?, 1, ?) "
               "ON CONFLICT(stat_date) DO UPDATE SET sent = sent + 1, last_success_utc = excluded.last_success_utc")
        params = (now.strftime("%Y-%m-%d"), stamp)
    else:
        sql = ("INSERT INTO nextcloud_talk_stats (stat_date, failed, last_failure_utc, last_error) VALUES (?, 1, ?, ?) "
               "ON CONFLICT(stat_date) DO UPDATE SET failed = failed + 1, "
               "last_failure_utc = excluded.last_failure_utc, last_error = excluded.last_error")
        params = (now.strftime("%Y-%m-%d"), stamp, error)
    conn = None
    try:
        conn = get_connection()
        conn.execute(sql, params)
        conn.commit()
    finally:
        if conn:
            conn.close()


def get_nextcloud_talk_today() -> dict:
    """Today's (UTC) Talk counters plus state: 'failing' when the last attempt failed, 'ok' when it succeeded, 'idle' with no attempt today."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT sent, failed, last_success_utc, last_failure_utc, last_error FROM nextcloud_talk_stats WHERE stat_date = ?",
            (today,),
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if row is None:
        return {"sent": 0, "failed": 0, "state": "idle", "last_error": None}
    last_ok, last_fail = row["last_success_utc"], row["last_failure_utc"]
    failing = last_fail is not None and (last_ok is None or last_fail >= last_ok)
    return {"sent": row["sent"], "failed": row["failed"], "state": "failing" if failing else "ok", "last_error": row["last_error"] if failing else None}


def prune_nextcloud_talk_stats(cutoff_date: str) -> int:
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute("DELETE FROM nextcloud_talk_stats WHERE stat_date < ?", (cutoff_date,)).rowcount
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()


def record_fundamentals_refresh_run(started_at: str, due: Optional[int], refreshed: Optional[int], stopped_early: bool, rate_limits: Optional[int]) -> None:
    """`due`/`refreshed`/`rate_limits` are NULL for a run that could not list the due dumps."""
    finished_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def write():
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "INSERT INTO fundamentals_refresh_runs (started_at, finished_at, due, refreshed, stopped_early, rate_limits) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (started_at, finished_at, due, refreshed, int(stopped_early), rate_limits),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer("Fundamentals refresh run record", write)


def get_index_member_tickers() -> set:
    conn = None
    try:
        conn = get_connection()
        return {row["ticker"] for row in conn.execute("SELECT ticker FROM market_universe WHERE is_index = 1").fetchall()}
    finally:
        if conn:
            conn.close()


def get_index_tickers_added_after_refresh(max_days: int) -> set:
    """Index tickers that joined within `max_days` and after the last fundamentals refresh that could list its due dumps started, so no run has tried to fetch them yet."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT ticker FROM market_universe WHERE is_index = 1 AND index_added_at >= datetime('now', ?) "
            "AND index_added_at > COALESCE((SELECT MAX(started_at) FROM fundamentals_refresh_runs WHERE due IS NOT NULL), '')",
            (f"-{max_days} days",),
        ).fetchall()
        return {row["ticker"] for row in rows}
    finally:
        if conn:
            conn.close()


def get_latest_fundamentals_refresh_run() -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT started_at, finished_at, due, refreshed, stopped_early, rate_limits "
            "FROM fundamentals_refresh_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if row is None:
        return None
    keys = ("started_at", "finished_at", "due", "refreshed", "stopped_early", "rate_limits")
    run = dict(zip(keys, tuple(row)))
    run["stopped_early"] = bool(run["stopped_early"])
    return run


def prune_fundamentals_refresh_runs(cutoff: str) -> int:
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute("DELETE FROM fundamentals_refresh_runs WHERE finished_at < ?", (cutoff,)).rowcount
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()


def get_intraday_volume_coverage(tickers: List[str]) -> dict:
    """{ticker: (coverage or None, computed_at as aware UTC datetime)} for the tickers that have a row."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, coverage, computed_at FROM intraday_volume_coverage WHERE ticker IN ({placeholders})",
            list(tickers),
        ).fetchall()
        return {r["ticker"]: (r["coverage"], parse_stored_utc(r["computed_at"])) for r in rows}
    finally:
        if conn:
            conn.close()


def save_intraday_volume_coverage(rows: List[tuple], keep_tickers: set) -> None:
    """Upsert (ticker, coverage, sessions, dispersion) rows and drop rows for tickers no longer scanned."""
    computed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def write() -> None:
        conn = None
        try:
            conn = get_connection()
            conn.executemany(
                "INSERT INTO intraday_volume_coverage (ticker, coverage, sessions, dispersion, computed_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET coverage = excluded.coverage, sessions = excluded.sessions, "
                "dispersion = excluded.dispersion, computed_at = excluded.computed_at",
                [(t, c, n, d, computed_at) for t, c, n, d in rows],
            )
            if keep_tickers:
                placeholders = ",".join("?" * len(keep_tickers))
                conn.execute(f"DELETE FROM intraday_volume_coverage WHERE ticker NOT IN ({placeholders})", sorted(keep_tickers))
            conn.commit()
        finally:
            if conn:
                conn.close()

    write_or_defer(f"intraday volume coverage ({len(rows)} tickers)", write)


def record_data_migration(name: str) -> None:
    """Stores name in data_migrations once; its applied_at is the first time this runs."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("INSERT OR IGNORE INTO data_migrations (name) VALUES (?)", (name,))
        conn.commit()
    finally:
        if conn:
            conn.close()


def data_migration_applied_at(name: str) -> Optional[str]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT applied_at FROM data_migrations WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None
    finally:
        if conn:
            conn.close()
