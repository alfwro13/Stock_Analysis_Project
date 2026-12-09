from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Tuple

from db.database import get_connection

_STORED_FORMAT = "%Y-%m-%d %H:%M:%S"


def record(credential_kind: str, credential_id: int, tool: str, kind: str, text: str, now: datetime, merge_window_seconds: int,
           ticker: Optional[str] = None, field: Optional[str] = None, merge_on_text: bool = True, report_event: bool = False) -> int:
    """Counts the problem into the newest matching open row seen inside the merge window (taking the newest text), else inserts a new row; a triaged row is never reopened. Returns the row's count. `report_event` adds one mcp_report_log row in the same commit, so the report cap counts every report, merged or not."""
    stamp = now.strftime(_STORED_FORMAT)
    since = (now - timedelta(seconds=merge_window_seconds)).strftime(_STORED_FORMAT)
    match = "credential_kind = ? AND credential_id = ? AND tool = ? AND kind = ? AND ticker IS ? AND field IS ? AND status = 'open' AND last_seen >= ?"
    params = [credential_kind, credential_id, tool, kind, ticker, field, since]
    if merge_on_text:
        match += " AND text = ?"
        params.append(text)
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(f"SELECT id FROM mcp_problem_log WHERE {match} ORDER BY last_seen DESC, id DESC LIMIT 1", params).fetchone()
        count = 1
        if row:
            count = conn.execute(
                "UPDATE mcp_problem_log SET count = count + 1, last_seen = ?, text = ? WHERE id = ? RETURNING count", (stamp, text, row[0]),
            ).fetchone()[0]
        else:
            conn.execute(
                "INSERT INTO mcp_problem_log (first_seen, last_seen, count, credential_kind, credential_id, tool, kind, text, ticker, field) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (stamp, stamp, credential_kind, credential_id, tool, kind, text, ticker, field),
            )
        if report_event:
            conn.execute("INSERT INTO mcp_report_log (credential_kind, credential_id, reported_at) VALUES (?, ?, ?)", (credential_kind, credential_id, stamp))
        conn.commit()
        return count
    finally:
        if conn:
            conn.close()


def count_since(credential_kind: str, credential_id: int, since: datetime) -> int:
    """Reports a connection sent since `since`, one per report whether or not it merged into an existing problem row."""
    conn = None
    try:
        conn = get_connection()
        return conn.execute(
            "SELECT COUNT(*) FROM mcp_report_log WHERE credential_kind = ? AND credential_id = ? AND reported_at >= ?",
            (credential_kind, credential_id, since.strftime(_STORED_FORMAT)),
        ).fetchone()[0]
    finally:
        if conn:
            conn.close()


def set_status(problem_id: int, status: str, resolution: Optional[str], now: datetime) -> bool:
    conn = None
    try:
        conn = get_connection()
        updated = conn.execute(
            "UPDATE mcp_problem_log SET status = ?, resolution = ?, resolved_at = ? WHERE id = ?",
            (status, resolution, None if status == "open" else now.strftime(_STORED_FORMAT), problem_id),
        ).rowcount
        conn.commit()
        return updated == 1
    finally:
        if conn:
            conn.close()


def dismiss_open(problem_ids: Sequence[int], resolution: Optional[str], now: datetime) -> int:
    """Dismisses the listed rows that are still open; a row already triaged keeps its status and note."""
    if not problem_ids:
        return 0
    conn = None
    try:
        conn = get_connection()
        updated = conn.execute(
            f"UPDATE mcp_problem_log SET status = 'dismissed', resolution = ?, resolved_at = ? WHERE status = 'open' AND id IN ({', '.join('?' * len(problem_ids))})",
            (resolution, now.strftime(_STORED_FORMAT), *problem_ids),
        ).rowcount
        conn.commit()
        return updated
    finally:
        if conn:
            conn.close()


def recent(limit: int, kinds: Sequence[str] = (), tool: Optional[str] = None, credential: Optional[Tuple[str, int]] = None,
           statuses: Sequence[str] = ()) -> List[dict]:
    where, params = [], {"limit": limit}
    if kinds:
        where.append(f"kind IN ({', '.join(f':k{i}' for i in range(len(kinds)))})")
        params.update({f"k{i}": k for i, k in enumerate(kinds)})
    if statuses:
        where.append(f"status IN ({', '.join(f':s{i}' for i in range(len(statuses)))})")
        params.update({f"s{i}": v for i, v in enumerate(statuses)})
    if tool:
        where.append("tool = :tool")
        params["tool"] = tool
    if credential:
        where.append("credential_kind = :ckind AND credential_id = :cid")
        params.update({"ckind": credential[0], "cid": credential[1]})
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT id, first_seen, last_seen, count, credential_kind, credential_id, tool, kind, text, ticker, field, status, resolution, resolved_at FROM mcp_problem_log"
            + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY last_seen DESC, id DESC LIMIT :limit",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn:
            conn.close()


def tools() -> List[str]:
    conn = None
    try:
        conn = get_connection()
        return [r[0] for r in conn.execute("SELECT DISTINCT tool FROM mcp_problem_log ORDER BY tool").fetchall()]
    finally:
        if conn:
            conn.close()


def credentials() -> List[Tuple[str, int]]:
    conn = None
    try:
        conn = get_connection()
        return [(r[0], r[1]) for r in conn.execute("SELECT DISTINCT credential_kind, credential_id FROM mcp_problem_log ORDER BY 1, 2").fetchall()]
    finally:
        if conn:
            conn.close()


def prune_older_than(cutoff: str) -> int:
    conn = None
    try:
        conn = get_connection()
        deleted = conn.execute("DELETE FROM mcp_problem_log WHERE last_seen < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM mcp_report_log WHERE reported_at < ?", (cutoff,))
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()
