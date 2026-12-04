from typing import List, Optional, Sequence, Tuple

from db.database import get_connection

_COLUMNS = (
    "id", "kind", "credential_kind", "credential_id", "ticker", "account_id", "expected", "proposed", "summary", "status",
    "created_at", "expires_at", "executed_at", "undone_at", "previous_state", "new_state", "undo_of", "failure_reason",
)


def insert(row: dict) -> None:
    conn = None
    try:
        conn = get_connection()
        columns = [c for c in _COLUMNS if c in row]
        conn.execute(
            f"INSERT INTO mcp_write_log ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", [row[c] for c in columns]
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def get(row_id: str, credential_kind: str, credential_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM mcp_write_log WHERE id = ? AND credential_kind = ? AND credential_id = ?",
            (row_id, credential_kind, credential_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def get_any(row_id: str) -> Optional[dict]:
    """One row whatever credential made it: the dashboard undo and the executor's own undo_of lookup."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT * FROM mcp_write_log WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def recent(interrupted_before: str, limit: int, statuses: Sequence[str] = (), kinds: Sequence[str] = (), credential: Optional[Tuple[str, int]] = None) -> List[dict]:
    """Newest rows first, with shown_status: an executing row older than interrupted_before reads failed."""
    shown = (
        "CASE WHEN status = 'executing' AND created_at <= :interrupted THEN 'failed' ELSE status END"
    )
    params = {"interrupted": interrupted_before, "limit": limit}
    where = []
    if statuses:
        where.append(f"shown_status IN ({', '.join(f':s{i}' for i in range(len(statuses)))})")
        params.update({f"s{i}": s for i, s in enumerate(statuses)})
    if kinds:
        where.append(f"kind IN ({', '.join(f':k{i}' for i in range(len(kinds)))})")
        params.update({f"k{i}": k for i, k in enumerate(kinds)})
    if credential:
        where.append("credential_kind = :ckind AND credential_id = :cid")
        params.update({"ckind": credential[0], "cid": credential[1]})
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"SELECT * FROM (SELECT *, rowid AS seq, {shown} AS shown_status FROM mcp_write_log) "
            f"{'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY created_at DESC, seq DESC LIMIT :limit",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def credentials() -> List[Tuple[str, int]]:
    conn = None
    try:
        conn = get_connection()
        return [(r[0], r[1]) for r in conn.execute("SELECT DISTINCT credential_kind, credential_id FROM mcp_write_log ORDER BY 1, 2").fetchall()]
    finally:
        if conn:
            conn.close()


def finish(row_id: str, status: str, **fields) -> None:
    allowed = [c for c in ("executed_at", "previous_state", "new_state", "failure_reason") if c in fields]
    conn = None
    try:
        conn = get_connection()
        assignments = ", ".join(["status = ?"] + [f"{c} = ?" for c in allowed])
        conn.execute(f"UPDATE mcp_write_log SET {assignments} WHERE id = ?", [status] + [fields[c] for c in allowed] + [row_id])
        conn.commit()
    finally:
        if conn:
            conn.close()


def mark_undone(change_id: str, now: str) -> bool:
    """executed -> undone, once."""
    conn = None
    try:
        conn = get_connection()
        changed = conn.execute(
            "UPDATE mcp_write_log SET status = 'undone', undone_at = ? WHERE id = ? AND status = 'executed' AND undone_at IS NULL",
            (now, change_id),
        ).rowcount
        conn.commit()
        return changed > 0
    finally:
        if conn:
            conn.close()


def counts(credential_kind: str, credential_id: int, day_start: str) -> Tuple[int, int]:
    """Changes executed since the UTC day start, and the Watchlist adds among them."""
    conn = None
    try:
        conn = get_connection()
        executed = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(kind IN ('watchlist_add', 'undo_watchlist_remove')), 0) FROM mcp_write_log "
            "WHERE credential_kind = ? AND credential_id = ? AND executed_at >= ? AND kind NOT IN ('talk_message', 'research_ticker')",
            (credential_kind, credential_id, day_start),
        ).fetchone()
        return executed[0], executed[1]
    finally:
        if conn:
            conn.close()


def count_since(credential_kind: str, credential_id: int, kind: str, since: str) -> int:
    """Rows of one kind made by a credential since the stamp, whose message was sent or is being sent."""
    conn = None
    try:
        conn = get_connection()
        return conn.execute(
            "SELECT COUNT(*) FROM mcp_write_log WHERE credential_kind = ? AND credential_id = ? AND kind = ? "
            "AND status IN ('executing', 'executed') AND created_at >= ?",
            (credential_kind, credential_id, kind, since),
        ).fetchone()[0]
    finally:
        if conn:
            conn.close()


def research_count(since: str, credential: Optional[Tuple[str, int]] = None) -> int:
    """Researched tickers since the stamp, one connection (kind, id) or all; refused rows do not count."""
    conn = None
    try:
        conn = get_connection()
        sql = "SELECT COUNT(*) FROM mcp_write_log WHERE kind = 'research_ticker' AND status != 'refused' AND created_at >= ?"
        params: list = [since]
        if credential is not None:
            sql += " AND credential_kind = ? AND credential_id = ?"
            params += [credential[0], credential[1]]
        return conn.execute(sql, params).fetchone()[0]
    finally:
        if conn:
            conn.close()


def prune_older_than(cutoff: str) -> int:
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute("DELETE FROM mcp_write_log WHERE created_at < ?", (cutoff,)).rowcount
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()


def dip_radar_start(ticker: str, before_utc: str) -> Optional[dict]:
    """{id, credential_kind, credential_id} of the newest fresh Dip Radar start of ticker (not an extension of a running monitor) made at or before before_utc."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT id, credential_kind, credential_id FROM mcp_write_log WHERE kind = 'dip_radar_start' AND ticker = ? "
            "AND status IN ('executed', 'undone') AND json_extract(previous_state, '$.active') = 0 AND created_at <= ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (ticker, before_utc),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()


def latest_research(ticker: str) -> Optional[dict]:
    """The newest research_tickers row of a ticker (any connection, any status but refused)."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM mcp_write_log WHERE kind = 'research_ticker' AND ticker = ? AND status != 'refused' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (ticker,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        if conn:
            conn.close()
