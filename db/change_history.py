from datetime import datetime, timezone
from typing import Iterable, Optional

from constants import HEAT_INDEX_METHOD_VERSION
from db.database import get_connection

_STORED_FORMAT = "%Y-%m-%d %H:%M:%S"
CHANGE_SOURCES = ("dashboard", "mcp", "automatic", "maintenance")
CHANGE_KINDS = ("watchlist_add", "watchlist_remove", "target_set", "target_clear")


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_STORED_FORMAT)


def validate_source(source: str) -> str:
    if source not in CHANGE_SOURCES:
        raise ValueError(f"unknown change source {source!r}")
    return source


def record_change(
    cursor, kind: str, ticker: str, source: str, account_id: Optional[int] = None,
    old: tuple = (None, None), new: tuple = (None, None), reason: Optional[str] = None,
) -> None:
    """Appends one watchlist_target_changes row on the caller's cursor, so it commits or rolls back with the change itself."""
    cursor.execute(
        """INSERT INTO watchlist_target_changes
               (changed_at, kind, account_id, ticker, old_low, old_high, new_low, new_high, source, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (_now(), kind, account_id, ticker, old[0], old[1], new[0], new[1], validate_source(source), reason),
    )


def upsert_heat_index_history(conn, result: dict, snapshot_date: str) -> None:
    """Last Heat Index run of the trading day wins; written on the caller's connection next to the latest-value upsert."""
    conn.execute(
        """
        INSERT INTO portfolio_heat_index_history
            (scope, snapshot_date, phi_score, tier, var_pct_of_equity, var_tier,
             max_correlation, correlation_tier, drawdown_pct, drawdown_tier, weighted_correlation, raw_tier, method_version, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope, snapshot_date) DO UPDATE SET
            phi_score=excluded.phi_score, tier=excluded.tier,
            var_pct_of_equity=excluded.var_pct_of_equity, var_tier=excluded.var_tier,
            max_correlation=excluded.max_correlation, correlation_tier=excluded.correlation_tier,
            drawdown_pct=excluded.drawdown_pct, drawdown_tier=excluded.drawdown_tier,
            weighted_correlation=excluded.weighted_correlation, raw_tier=excluded.raw_tier, method_version=excluded.method_version,
            recorded_at=excluded.recorded_at
        """,
        (
            result["scope"], snapshot_date, result["phi_score"], result["tier"],
            result["var_pct_of_equity"], result["var_tier"], result["max_correlation"],
            result["correlation_tier"], result["drawdown_pct"], result["drawdown_tier"], result["weighted_correlation"], result["raw_tier"], HEAT_INDEX_METHOD_VERSION, _now(),
        ),
    )


def upsert_buy_recommendation_history(rows: Iterable[dict], snapshot_date: str) -> int:
    """rows: ticker, recommended (bool), confluence_direction, rr_ratio, regime_weighted_score; the day's last snapshot wins."""
    stamp = _now()
    params = [
        (r["ticker"], snapshot_date, 1 if r["recommended"] else 0, r["confluence_direction"],
         r["rr_ratio"], r["regime_weighted_score"], stamp)
        for r in rows
    ]
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            """
            INSERT INTO buy_recommendation_history
                (ticker, snapshot_date, recommended, confluence_direction, rr_ratio, regime_weighted_score, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, snapshot_date) DO UPDATE SET
                recommended=excluded.recommended, confluence_direction=excluded.confluence_direction,
                rr_ratio=excluded.rr_ratio, regime_weighted_score=excluded.regime_weighted_score,
                recorded_at=excluded.recorded_at
            """,
            params,
        )
        conn.commit()
        return len(params)
    finally:
        if conn:
            conn.close()


def prune_older_than(cutoff: str) -> dict:
    """Deletes rows of the three history tables stamped before `cutoff` (stored UTC text); returns the count per table."""
    conn = None
    try:
        conn = get_connection()
        deleted = {
            table: conn.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)).rowcount
            for table, column in (
                ("portfolio_heat_index_history", "recorded_at"),
                ("buy_recommendation_history", "recorded_at"),
                ("watchlist_target_changes", "changed_at"),
            )
        }
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()


_WINDOW_TABLES = {
    "score_history": ("ticker", "date", ("score", "signal"), None),
    "buy_recommendation_history": ("ticker", "snapshot_date", ("recommended", "confluence_direction", "rr_ratio"), None),
    "portfolio_heat_index_history": (
        "scope", "snapshot_date", ("phi_score", "tier", "var_tier", "correlation_tier", "drawdown_tier"), f"method_version = {HEAT_INDEX_METHOD_VERSION}",
    ),
    "account_value_history": ("account_id", "snapshot_date", ("total_value",), "total_value IS NOT NULL"),
    "market_regimes": (None, "date", ("us_regime_label", "uk_regime_label"), "(us_regime_label IS NOT NULL OR uk_regime_label IS NOT NULL)"),
    "price_hmm_states": (None, "date", ("label",), None),
    "market_stress_states": (None, "date", ("score",), None),
    "fear_greed_history": (None, "date", ("value",), None),
}


def history_window(table: str, since: str, keys: Optional[Iterable] = None) -> dict:
    """Per key (None-keyed tables use ''): {first, last, anchored} where `first` is the newest row dated at or before `since` (anchored) or, when the history starts later, its earliest row after it; `last` is the newest row. A key with one row has first == last. `keys` limits the keyed tables; a read failure raises."""
    key_column, date_column, columns, where = _WINDOW_TABLES[table]
    extra = f" AND {where}" if where else ""
    key_select = f"{key_column} AS k, " if key_column else "'' AS k, "
    same_key = f"t2.{key_column} = t.{key_column} AND " if key_column else ""
    params: list = [since, since]
    key_filter = ""
    if key_column and keys is not None:
        keys = list(keys)
        if not keys:
            return {}
        key_filter = f" AND t.{key_column} IN ({','.join('?' * len(keys))})"
        params += keys
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT {key_select}{date_column} AS d, {', '.join(columns)} FROM {table} t
                WHERE {date_column} >= COALESCE(
                    (SELECT MAX(t2.{date_column}) FROM {table} t2 WHERE {same_key}t2.{date_column} <= ?{extra}), ?){extra}{key_filter}
                ORDER BY k, d""",
            params,
        ).fetchall()
    finally:
        if conn:
            conn.close()
    grouped: dict = {}
    for row in rows:
        series = grouped.setdefault(row["k"], [])
        series.append({**{c: row[c] for c in columns}, "date": row["d"]})
    return {key: {"first": series[0], "last": series[-1], "anchored": series[0]["date"] <= since} for key, series in grouped.items()}


def get_changes_since(since: str, limit: int) -> list:
    """Newest-first watchlist_target_changes rows stamped at or after `since` (stored UTC text); a read failure raises."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT id, changed_at, kind, account_id, ticker, old_low, old_high, new_low, new_high, source, reason
               FROM watchlist_target_changes WHERE changed_at >= ? ORDER BY changed_at DESC, id DESC LIMIT ?""",
            (since, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def first_change_at() -> Optional[str]:
    """Stored UTC text of the oldest watchlist_target_changes row, None when the log is empty; a read failure raises."""
    conn = None
    try:
        conn = get_connection()
        return conn.execute("SELECT MIN(changed_at) FROM watchlist_target_changes").fetchone()[0]
    finally:
        if conn:
            conn.close()


def heat_index_scopes() -> list:
    """(scope, scope_label) of every latest-value Heat Index row, 'all' first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute("SELECT scope, scope_label FROM portfolio_heat_index WHERE method_version = ? ORDER BY scope = 'all' DESC, scope", (HEAT_INDEX_METHOD_VERSION,)).fetchall()
        return [(r["scope"], r["scope_label"]) for r in rows]
    finally:
        if conn:
            conn.close()
