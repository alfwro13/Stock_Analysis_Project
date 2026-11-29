from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Tuple

from db.database import get_connection

_STORED_FORMAT = "%Y-%m-%d %H:%M:%S"


def record(credential_kind: str, credential_id: int, tool: str, kind: str, text: str, now: datetime, merge_window_seconds: int) -> None:
    """Counts the problem into the newest identical row seen inside the merge window, else inserts a new row."""
    stamp = now.strftime(_STORED_FORMAT)
    since = (now - timedelta(seconds=merge_window_seconds)).strftime(_STORED_FORMAT)
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT id FROM mcp_problem_log WHERE credential_kind = ? AND credential_id = ? AND tool = ? AND kind = ? AND text = ? "
            "AND last_seen >= ? ORDER BY last_seen DESC, id DESC LIMIT 1",
            (credential_kind, credential_id, tool, kind, text, since),
        ).fetchone()
        if row:
            conn.execute("UPDATE mcp_problem_log SET count = count + 1, last_seen = ? WHERE id = ?", (stamp, row[0]))
        else:
            conn.execute(
                "INSERT INTO mcp_problem_log (first_seen, last_seen, count, credential_kind, credential_id, tool, kind, text) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
                (stamp, stamp, credential_kind, credential_id, tool, kind, text),
            )
        conn.commit()
    finally:
        if conn:
            conn.close()


def recent(limit: int, kinds: Sequence[str] = (), tool: Optional[str] = None, credential: Optional[Tuple[str, int]] = None) -> List[dict]:
    where, params = [], {"limit": limit}
    if kinds:
        where.append(f"kind IN ({', '.join(f':k{i}' for i in range(len(kinds)))})")
        params.update({f"k{i}": k for i, k in enumerate(kinds)})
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
            "SELECT id, first_seen, last_seen, count, credential_kind, credential_id, tool, kind, text FROM mcp_problem_log"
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
        conn.commit()
        return deleted
    finally:
        if conn:
            conn.close()
