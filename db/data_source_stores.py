"""SQL accessors for the Data Sources point-in-time stores: fundamentals_snapshots, analyst_actions, analyst_ratings, eps_quarters, insider_transactions, earnings_events, dividend_events, source_profiles, bond_yields, fundamentals_sweep."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from db.database import get_connection


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _save_snapshot(conn, ticker: str, source: str, as_of_date: str, payload: dict, seen_at: str, events_stored: bool) -> bool:
    """True when a new point-in-time row was written; an unchanged payload only moves the newest row's last_seen_at. events_seen_at moves only with a page whose analyst and insider tables were stored too; the first such page also sets fetched_at, from which late_insider_trades() tells the first answer's rows."""
    events_seen_at = seen_at if events_stored else None
    digest = payload_hash(payload)
    newest = conn.execute(
        "SELECT as_of_date, payload_hash FROM fundamentals_snapshots WHERE ticker = ? AND source = ? ORDER BY as_of_date DESC LIMIT 1",
        (ticker, source),
    ).fetchone()
    if newest is not None and newest["payload_hash"] == digest:
        conn.execute(
            "UPDATE fundamentals_snapshots SET last_seen_at = ?, fetched_at = CASE WHEN events_seen_at IS NULL THEN COALESCE(?, fetched_at) ELSE fetched_at END, "
            "events_seen_at = COALESCE(?, events_seen_at) WHERE ticker = ? AND source = ? AND as_of_date = ?",
            (seen_at, events_seen_at, events_seen_at, ticker, source, newest["as_of_date"]),
        )
        return False
    conn.execute(
        "INSERT INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at, events_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(ticker, source, as_of_date) DO UPDATE SET payload_json = excluded.payload_json, payload_hash = excluded.payload_hash, "
        "fetched_at = excluded.fetched_at, last_seen_at = excluded.last_seen_at, events_seen_at = COALESCE(excluded.events_seen_at, fundamentals_snapshots.events_seen_at)",
        (ticker, source, as_of_date, json.dumps(payload, sort_keys=True, separators=(",", ":")), digest, seen_at, seen_at, events_seen_at),
    )
    return True


def _count(conn, table: str, ticker: str, source: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE ticker = ? AND source = ?", (ticker, source)).fetchone()[0]


def _upsert_rows(conn, table: str, ticker: str, source: str, sql: str, rows: Iterable[tuple]) -> int:
    """Upserts event rows (a corrected row replaces the stored one) and returns how many keys are new."""
    before = _count(conn, table, ticker, source)
    conn.executemany(sql, list(rows))
    return _count(conn, table, ticker, source) - before


_ANALYST_SQL = (
    "INSERT INTO analyst_actions (ticker, source, action_date, firm, action, rating_from, rating_to, pt_from, pt_to, first_seen_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, action_date, firm, action, source) DO UPDATE SET "
    "rating_from = excluded.rating_from, rating_to = excluded.rating_to, pt_from = excluded.pt_from, pt_to = excluded.pt_to"
)
_INSIDER_SQL = (
    "INSERT INTO insider_transactions (ticker, source, trade_date, insider, txn_type, shares, relationship, price, value, shares_after, filed_at, filing_url, first_seen_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, trade_date, insider, txn_type, shares, source) DO UPDATE SET "
    "relationship = excluded.relationship, price = excluded.price, value = excluded.value, shares_after = excluded.shares_after, "
    "filed_at = excluded.filed_at, filing_url = excluded.filing_url"
)
_EARNINGS_SQL = (
    "INSERT INTO earnings_events (ticker, source, report_date, timing, fiscal_period, fiscal_end_date, eps_est, eps_act, eps_surprise, rev_est, rev_act, currency, fetched_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ticker, report_date, source) DO UPDATE SET "
    "timing = COALESCE(excluded.timing, earnings_events.timing), fiscal_period = excluded.fiscal_period, fiscal_end_date = excluded.fiscal_end_date, "
    "eps_est = excluded.eps_est, eps_act = excluded.eps_act, eps_surprise = excluded.eps_surprise, rev_est = excluded.rev_est, "
    "rev_act = excluded.rev_act, currency = excluded.currency, fetched_at = excluded.fetched_at"
)

# A calendar row carries only a date and timing: it never clears the estimates and actuals a quote page or export stored for the same report.
_CALENDAR_SQL = (
    "INSERT INTO earnings_events (ticker, source, report_date, timing, fetched_at) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(ticker, report_date, source) DO UPDATE SET timing = COALESCE(excluded.timing, earnings_events.timing), fetched_at = excluded.fetched_at"
)


def save_page(ticker: str, source: str, as_of_date: str, seen_at: str, snapshot: dict,
              analyst_rows: list[tuple], insider_rows: list[tuple], earnings_rows: list[tuple], events_stored: bool = True) -> dict:
    """Writes one source page's datasets in one transaction (rows in the column order of the INSERTs above, without ticker and source); returns what was new. events_stored=False marks a page stored without its analyst and insider rows, so their readers keep their preferred source."""
    conn = None
    try:
        conn = get_connection()
        result = {
            "snapshot": _save_snapshot(conn, ticker, source, as_of_date, snapshot, seen_at, events_stored),
            "analyst_actions": _upsert_rows(conn, "analyst_actions", ticker, source, _ANALYST_SQL,
                                            ((ticker, source, *row, seen_at) for row in analyst_rows)),
            "insider_transactions": _upsert_rows(conn, "insider_transactions", ticker, source, _INSIDER_SQL,
                                                 ((ticker, source, *row, seen_at) for row in insider_rows)),
            "earnings_events": _upsert_rows(conn, "earnings_events", ticker, source, _EARNINGS_SQL,
                                            ((ticker, source, *row, seen_at) for row in earnings_rows)),
        }
        conn.commit()
        return result
    finally:
        if conn:
            conn.close()


def save_earnings_events(ticker: str, source: str, seen_at: str, rows: list[tuple]) -> int:
    """One source's earnings events for one ticker (rows in _EARNINGS_SQL's column order without ticker, source and fetched_at); returns how many reports are new."""
    conn = None
    try:
        conn = get_connection()
        new = _upsert_rows(conn, "earnings_events", ticker, source, _EARNINGS_SQL, ((ticker, source, *row, seen_at) for row in rows))
        conn.commit()
        return new
    finally:
        if conn:
            conn.close()


def save_earnings_calendar(source: str, seen_at: str, rows: list[tuple]) -> int:
    """A market-wide calendar answer as (ticker, report_date, timing) rows, all stamped with the one fetch time; returns how many rows are new."""
    conn = None
    try:
        conn = get_connection()
        count = "SELECT COUNT(*) FROM earnings_events WHERE source = ?"
        before = conn.execute(count, (source,)).fetchone()[0]
        conn.executemany(_CALENDAR_SQL, [(ticker, source, report_date, timing, seen_at) for ticker, report_date, timing in rows])
        new = conn.execute(count, (source,)).fetchone()[0] - before
        conn.commit()
        return new
    finally:
        if conn:
            conn.close()


def upcoming_earnings(ticker: str, today: str, seen_since: str) -> dict:
    """{source: (report_date, fetched_at)}: the earliest date from today on in each source's newest fetch for the ticker, when that fetch is not older than `seen_since`; a date the source moved stays in an older fetch and is ignored."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT e.source, MIN(e.report_date) AS report_date, e.fetched_at FROM earnings_events e "
            "WHERE e.ticker = ? AND e.report_date >= ? AND e.fetched_at >= ? AND e.fetched_at = ("
            "SELECT MAX(n.fetched_at) FROM earnings_events n WHERE n.ticker = e.ticker AND n.source = e.source AND n.report_date >= ?) "
            "GROUP BY e.source",
            (ticker, today, seen_since, today),
        ).fetchall()
        return {row["source"]: (row["report_date"], row["fetched_at"]) for row in rows}
    finally:
        if conn:
            conn.close()


def earnings_history(ticker: str, limit: int, source: Optional[str] = None) -> list[dict]:
    """The newest reported quarters with an EPS actual, one row per report date (finviz first, its adjusted EPS; or only `source`'s), newest first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT report_date, source, timing, fiscal_period, eps_est, eps_act, eps_surprise, rev_est, rev_act, currency "
            "FROM earnings_events WHERE ticker = ? AND eps_act IS NOT NULL AND source = COALESCE(?, source) "
            "ORDER BY report_date DESC, CASE source WHEN 'finviz' THEN 0 ELSE 1 END",
            (ticker, source),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    seen, out = set(), []
    for row in rows:
        if row["report_date"] in seen:
            continue
        seen.add(row["report_date"])
        out.append(dict(row))
        if len(out) == limit:
            break
    return out


def earnings_event(ticker: str, report_date: str, source: Optional[str] = None) -> dict:
    """What the stores hold for one report date across sources (finviz first; or only `source`): timing, EPS estimate and revenue estimate; {} when nothing is stored."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT timing, eps_est, rev_est, currency FROM earnings_events WHERE ticker = ? AND report_date = ? AND source = COALESCE(?, source) "
            "ORDER BY CASE source WHEN 'finviz' THEN 0 ELSE 1 END",
            (ticker, report_date, source),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    merged: dict = {}
    for row in rows:
        for key in ("timing", "eps_est", "rev_est", "currency"):
            if merged.get(key) is None and row[key] is not None:
                merged[key] = row[key]
    return merged


def save_insider_trades(ticker: str, source: str, seen_at: str, rows: list[tuple]) -> int:
    """One source's insider trades for one ticker fetched outside a quote page (rows in _INSIDER_SQL's column order without ticker, source and first_seen_at); returns how many are new."""
    conn = None
    try:
        conn = get_connection()
        new = _upsert_rows(conn, "insider_transactions", ticker, source, _INSIDER_SQL, ((ticker, source, *row, seen_at) for row in rows))
        conn.commit()
        return new
    finally:
        if conn:
            conn.close()


def save_insider_feed(source: str, seen_at: str, rows: list[tuple]) -> int:
    """A market-wide insider list as (ticker, then _INSIDER_SQL's columns without ticker, source and first_seen_at) rows, upserted onto the same keys as a quote page's trades; returns how many are new."""
    conn = None
    try:
        conn = get_connection()
        count = "SELECT COUNT(*) FROM insider_transactions WHERE source = ?"
        before = conn.execute(count, (source,)).fetchone()[0]
        conn.executemany(_INSIDER_SQL, [(ticker, source, *row, seen_at) for ticker, *row in rows])
        new = conn.execute(count, (source,)).fetchone()[0] - before
        conn.commit()
        return new
    finally:
        if conn:
            conn.close()


def page_seen_since(ticker: str, source: str, seen_since: str, events: bool = True) -> bool:
    """Whether the source's quote page for the ticker was stored at or after seen_since (UTC stamp), with its analyst and insider tables (even empty ones) unless events is False."""
    column = "events_seen_at" if events else "last_seen_at"
    conn = None
    try:
        conn = get_connection()
        return conn.execute(
            f"SELECT 1 FROM fundamentals_snapshots WHERE ticker = ? AND source = ? AND {column} >= ? LIMIT 1", (ticker, source, seen_since),
        ).fetchone() is not None
    finally:
        if conn:
            conn.close()


def insider_trades(ticker: str, source: str, since_date: str) -> list[dict]:
    """One source's stored insider trades for the ticker traded on or after since_date (ISO), oldest first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT trade_date, insider, txn_type, shares, relationship, price, value, filing_url FROM insider_transactions "
            "WHERE ticker = ? AND source = ? AND trade_date >= ? ORDER BY trade_date, insider",
            (ticker, source, since_date),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def late_insider_trades(ticker: str, source: str, since_date: str, oldest_date: str, first_page_only: bool) -> list[dict]:
    """Trades dated from oldest_date to before since_date that the source first listed on or after since_date, oldest first. Left out: the source's first answer for the ticker (its whole history is new then; with first_page_only the first quote page, since market-wide lists may have stored rows before it), and a trade of the same date, type and share count stored earlier from another source or under another spelling of the name."""
    baseline = (
        "SELECT MIN(fetched_at) FROM fundamentals_snapshots WHERE ticker = t.ticker AND source = t.source AND events_seen_at IS NOT NULL" if first_page_only
        else "SELECT MIN(first_seen_at) FROM insider_transactions WHERE ticker = t.ticker AND source = t.source"
    )
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT trade_date, insider, txn_type, shares, relationship, price, value, filing_url FROM insider_transactions t "
            f"WHERE ticker = ? AND source = ? AND trade_date >= ? AND trade_date < ? AND first_seen_at >= ? AND first_seen_at > ({baseline}) "
            "AND NOT EXISTS (SELECT 1 FROM insider_transactions e WHERE e.ticker = t.ticker AND e.trade_date = t.trade_date "
            "AND e.txn_type = t.txn_type AND e.shares = t.shares AND e.first_seen_at < t.first_seen_at) "
            "ORDER BY trade_date, insider",
            (ticker, source, oldest_date, since_date, since_date),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def save_analyst_actions(ticker: str, source: str, seen_at: str, rows: list[tuple]) -> int:
    """One source's analyst actions for one ticker fetched outside a quote page (rows in _ANALYST_SQL's column order without ticker, source and first_seen_at); returns how many are new."""
    conn = None
    try:
        conn = get_connection()
        new = _upsert_rows(conn, "analyst_actions", ticker, source, _ANALYST_SQL, ((ticker, source, *row, seen_at) for row in rows))
        conn.commit()
        return new
    finally:
        if conn:
            conn.close()


def save_analyst_estimates(ticker: str, seen_at: str, ratings: Optional[tuple], quarters: list[tuple]) -> None:
    """Replaces the ticker's rating counts and quarters with one Yahoo answer (Yahoo restates past EPS after a split, so older rows never stay beside newer ones); ratings None stores a row without counts, which records that Yahoo lists none."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("INSERT OR REPLACE INTO analyst_ratings (ticker, strong_buy, buy, hold, sell, strong_sell, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (ticker, *(ratings or (None,) * 5), seen_at))
        conn.execute("DELETE FROM eps_quarters WHERE ticker = ?", (ticker,))
        conn.executemany(
            "INSERT INTO eps_quarters (ticker, period_end, fiscal_period, eps_est, eps_act, currency, rev_est, rev_currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(ticker, *row) for row in quarters],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def analyst_estimates(ticker: str) -> Optional[dict]:
    """{fetched_at, ratings (None when Yahoo lists none), quarters oldest first} of the ticker's last stored answer, or None when it was never fetched."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT strong_buy, buy, hold, sell, strong_sell, fetched_at FROM analyst_ratings WHERE ticker = ?", (ticker,)).fetchone()
        if row is None:
            return None
        quarters = conn.execute("SELECT period_end, fiscal_period, eps_est, eps_act, currency, rev_est, rev_currency FROM eps_quarters WHERE ticker = ? ORDER BY period_end", (ticker,)).fetchall()
    finally:
        if conn:
            conn.close()
    counts = dict(row)
    fetched_at = counts.pop("fetched_at")
    return {"fetched_at": fetched_at, "ratings": counts if counts["buy"] is not None else None, "quarters": [dict(q) for q in quarters]}


def insider_trades_since(source: str, since_date: str) -> list[dict]:
    """Every ticker's stored insider trades of one source dated on or after since_date (ISO), newest first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT ticker, trade_date, insider, txn_type, shares, relationship, price, value, filing_url FROM insider_transactions "
            "WHERE source = ? AND trade_date >= ? ORDER BY trade_date DESC, value DESC",
            (source, since_date),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def analyst_actions(ticker: str, source: str, since_date: Optional[str] = None) -> list[dict]:
    """One source's stored analyst actions for the ticker, newest first; since_date (ISO) keeps actions dated on or after it."""
    conn = None
    try:
        conn = get_connection()
        sql = ("SELECT action_date, firm, action, rating_from, rating_to, pt_from, pt_to FROM analyst_actions "
               "WHERE ticker = ? AND source = ? AND action_date >= ? ORDER BY action_date DESC, firm")
        return [dict(row) for row in conn.execute(sql, (ticker, source, since_date or "")).fetchall()]
    finally:
        if conn:
            conn.close()


def save_dividends(ticker: str, source: str, seen_at: str, today: str, rows: list[tuple]) -> int:
    """(ex_date, amount, currency, frequency, record_date, pay_date) rows; an announced dividend missing from the newest answer was moved or cancelled, so upcoming rows are replaced."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM dividend_events WHERE ticker = ? AND source = ? AND ex_date >= ?", (ticker, source, today))
        conn.executemany(
            "INSERT OR REPLACE INTO dividend_events (ticker, source, ex_date, amount, currency, frequency, record_date, pay_date, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(ticker, source, *row, seen_at) for row in rows],
        )
        conn.commit()
        return len(rows)
    finally:
        if conn:
            conn.close()


def next_or_last_dividend(ticker: str, source: str, today: str, seen_since: str) -> Optional[dict]:
    """{ex_date, fetched_at} of the earliest dividend from today on, else the latest past one, among rows fetched since `seen_since`."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT ex_date, fetched_at FROM dividend_events WHERE ticker = ? AND source = ? AND fetched_at >= ? "
            "ORDER BY ex_date < ?, CASE WHEN ex_date >= ? THEN ex_date END, ex_date DESC LIMIT 1",
            (ticker, source, seen_since, today, today),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def save_profile(ticker: str, source: Optional[str], seen_at: str, fields: dict) -> None:
    """source None records that no source knows the ticker."""
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO source_profiles (ticker, source, sector, industry, country, business_summary, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticker, source, fields.get("sector"), fields.get("industry"), fields.get("country"), fields.get("business_summary"), seen_at),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def profile(ticker: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT * FROM source_profiles WHERE ticker = ?", (ticker,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def blank_profiles() -> list[dict]:
    """asset_profiles rows of shares Yahoo gave no sector, industry, country or summary for, each with the source_profiles answer it already has (`asked_at` NULL when never asked) and the time finviz's quote page for the share last redirected (`redirected_at`, NULL when it never did)."""
    conn = None
    try:
        conn = get_connection()
        return [dict(row) for row in conn.execute(
            "SELECT p.ticker, p.company_name, p.quote_type, p.sector, p.industry, p.country, p.business_summary, s.source, s.fetched_at AS asked_at, d.redirected_at "
            "FROM asset_profiles p LEFT JOIN source_profiles s ON s.ticker = p.ticker "
            "LEFT JOIN data_source_symbols d ON d.ticker = p.ticker AND d.source = 'finviz' "
            "WHERE COALESCE(p.quote_type, 'EQUITY') = 'EQUITY' "
            "AND (p.sector IS NULL OR p.industry IS NULL OR p.country IS NULL OR p.business_summary IS NULL) ORDER BY p.ticker"
        ).fetchall()]
    finally:
        if conn:
            conn.close()


def save_bond_yields(series: str, source: str, seen_at: str, rows: list[tuple]) -> int:
    """(date, close) rows; a re-read day takes the newest figure."""
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            "INSERT OR REPLACE INTO bond_yields (series, source, date, close, fetched_at) VALUES (?, ?, ?, ?, ?)",
            [(series, source, day, close, seen_at) for day, close in rows],
        )
        conn.commit()
        return len(rows)
    finally:
        if conn:
            conn.close()


def bond_yield_closes(series: str, source: str, since: str) -> list[dict]:
    """{date, close} from `since` on, oldest first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT date, close FROM bond_yields WHERE series = ? AND source = ? AND date >= ? ORDER BY date", (series, source, since)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def save_sweep_rows(rows: list[tuple]) -> None:
    """One page of the fundamentals sweep, (ticker, swept_on, fetched_at, payload, yahoo figures or None, yahoo_at), in one transaction; a ticker's row of the same day is replaced, its statement kept."""
    if not rows:
        return
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            "INSERT INTO fundamentals_sweep (ticker, swept_on, fetched_at, payload_json, yahoo_json, yahoo_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (ticker, swept_on) DO UPDATE SET fetched_at = excluded.fetched_at, payload_json = excluded.payload_json, "
            "yahoo_json = excluded.yahoo_json, yahoo_at = excluded.yahoo_at",
            [(ticker, swept_on, fetched_at, json.dumps(payload, sort_keys=True, allow_nan=False),
              None if yahoo is None else json.dumps(yahoo, sort_keys=True, allow_nan=False), yahoo_at)
             for ticker, swept_on, fetched_at, payload, yahoo, yahoo_at in rows],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _sweep_rows(where: str, params: tuple, limit: int) -> list[dict]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"SELECT ticker, swept_on, fetched_at, payload_json, yahoo_json, yahoo_at, statement_json FROM fundamentals_sweep WHERE {where} ORDER BY swept_on DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    return [{"ticker": row["ticker"], "swept_on": row["swept_on"], "fetched_at": row["fetched_at"], "payload": json.loads(row["payload_json"]),
             "yahoo": None if row["yahoo_json"] is None else json.loads(row["yahoo_json"]), "yahoo_at": row["yahoo_at"],
             "statement": None if row["statement_json"] is None else json.loads(row["statement_json"])} for row in rows]


def _newest_sweep(where: str, params: tuple) -> Optional[dict]:
    return next(iter(_sweep_rows(where, params, 1)), None)


def paired_sweep_rows(ticker: str, limit: int) -> list[dict]:
    """The newest rows that hold Yahoo's figures too, newest first, whatever their age."""
    return _sweep_rows("ticker = ? AND yahoo_json IS NOT NULL", (ticker,), limit)


def newest_sweep_row(ticker: str, max_age_days: int) -> Optional[dict]:
    since = (datetime.now(timezone.utc).date() - timedelta(days=max_age_days)).isoformat()
    return _newest_sweep("ticker = ? AND swept_on >= ?", (ticker, since))


def newest_paired_sweep_row(ticker: str) -> Optional[dict]:
    """The newest row that holds Yahoo's figures too, whatever its age."""
    return _newest_sweep("ticker = ? AND yahoo_json IS NOT NULL", (ticker,))


def paired_sweep_tickers(max_age_days: int) -> list[str]:
    """Tickers with a row of the last max_age_days that holds Yahoo's figures too."""
    since = (datetime.now(timezone.utc).date() - timedelta(days=max_age_days)).isoformat()
    conn = None
    try:
        conn = get_connection()
        return [row["ticker"] for row in conn.execute(
            "SELECT DISTINCT ticker FROM fundamentals_sweep WHERE swept_on >= ? AND yahoo_json IS NOT NULL ORDER BY ticker", (since,))]
    finally:
        if conn:
            conn.close()


def sweep_history(ticker: str) -> list[dict]:
    """Every kept row that holds Yahoo's figures too, newest first."""
    return _sweep_rows("ticker = ? AND yahoo_json IS NOT NULL", (ticker,), -1)


def save_sweep_statement(ticker: str, swept_on: str, statement: dict) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute("UPDATE fundamentals_sweep SET statement_json = ? WHERE ticker = ? AND swept_on = ?",
                     (json.dumps(statement, sort_keys=True, allow_nan=False), ticker, swept_on))
        conn.commit()
    finally:
        if conn:
            conn.close()


def newest_statement_row(ticker: str, max_age_days: int) -> Optional[dict]:
    since = (datetime.now(timezone.utc).date() - timedelta(days=max_age_days)).isoformat()
    return _newest_sweep("ticker = ? AND swept_on >= ? AND statement_json IS NOT NULL", (ticker, since))


def prune_sweep_rows(cutoff: str) -> int:
    """Deletes rows swept before cutoff, keeping each ticker's newest row that holds Yahoo's figures."""
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute(
            "DELETE FROM fundamentals_sweep WHERE swept_on < ? AND NOT (yahoo_json IS NOT NULL AND swept_on = "
            "(SELECT MAX(p.swept_on) FROM fundamentals_sweep p WHERE p.ticker = fundamentals_sweep.ticker AND p.yahoo_json IS NOT NULL))",
            (cutoff,),
        ).rowcount
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()
