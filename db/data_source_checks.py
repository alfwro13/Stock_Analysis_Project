"""SQL accessors for the Data Source Check: data_source_check_runs, data_source_checks and its alert_state presence ledger."""
import json
from typing import Iterable, Optional

from db.database import get_connection

CHECK_COLUMNS = ("run_id", "checked_on", "ticker", "source", "field", "as_of", "value", "yahoo_value", "diff", "tolerance", "verdict", "notifies")


def newest_snapshot(ticker: str, source: str) -> Optional[dict]:
    """The newest point-in-time snapshot (its as_of_date stays while the page is unchanged; last_seen_at moves) with its payload decoded."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT as_of_date, payload_json, last_seen_at FROM fundamentals_snapshots WHERE ticker = ? AND source = ? ORDER BY as_of_date DESC LIMIT 1",
            (ticker, source),
        ).fetchone()
        if row is None:
            return None
        return {"as_of_date": row["as_of_date"], "last_seen_at": row["last_seen_at"], "payload": json.loads(row["payload_json"])}
    finally:
        if conn:
            conn.close()


def signal_rows(tickers: list[str]) -> dict:
    """{ticker: stock_signals row} for the columns the check compares."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            "SELECT ticker, trailing_pe, forward_pe, price_to_book, price_to_sales, market_cap, profit_margin, roe, revenue_growth, "
            "debt_to_equity, current_ratio, dividend_yield, ex_dividend_date, target_price, short_interest, institutional_ownership, "
            f"beta, fifty_two_week_high, fifty_two_week_low, sector FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        return {row["ticker"]: dict(row) for row in rows}
    finally:
        if conn:
            conn.close()


def start_run(started_at: str, checked_on: str) -> int:
    conn = None
    try:
        conn = get_connection()
        run_id = conn.execute("INSERT INTO data_source_check_runs (started_at, checked_on) VALUES (?, ?)", (started_at, checked_on)).lastrowid
        conn.commit()
        return run_id
    finally:
        if conn:
            conn.close()


def save_rows(rows: Iterable[tuple]) -> None:
    """Rows in CHECK_COLUMNS order."""
    conn = None
    try:
        conn = get_connection()
        conn.executemany(
            f"INSERT OR REPLACE INTO data_source_checks ({', '.join(CHECK_COLUMNS)}) VALUES ({', '.join('?' * len(CHECK_COLUMNS))})",
            list(rows),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def finish_run(run_id: int, finished_at: str, counts: dict) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "UPDATE data_source_check_runs SET finished_at = ?, tickers = ?, compared = ?, agreed = ?, disagreed = ?, not_compared = ?, "
            "opened = ?, stopped = ? WHERE run_id = ?",
            (finished_at, counts["tickers"], counts["agree"] + counts["disagree"], counts["agree"], counts["disagree"],
             counts["not_compared"], counts["opened"], counts["stopped"], run_id),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def previous_verdicts(run_id: int) -> dict:
    """{(source, ticker, field): verdict} of the newest finished run before run_id; a key with several dates disagrees if any date does."""
    conn = None
    try:
        conn = get_connection()
        previous = conn.execute(
            "SELECT MAX(run_id) AS run_id FROM data_source_check_runs WHERE run_id < ? AND finished_at IS NOT NULL", (run_id,)
        ).fetchone()["run_id"]
        if previous is None:
            return {}
        rows = conn.execute(
            "SELECT source, ticker, field, MAX(verdict = 'disagree') AS disagreed, MAX(verdict = 'agree') AS agreed "
            "FROM data_source_checks WHERE run_id = ? GROUP BY source, ticker, field",
            (previous,),
        ).fetchall()
        return {(r["source"], r["ticker"], r["field"]): "disagree" if r["disagreed"] else ("agree" if r["agreed"] else "not_compared") for r in rows}
    finally:
        if conn:
            conn.close()


def open_keys(engine: str) -> set:
    conn = None
    try:
        conn = get_connection()
        return {row["ticker"] for row in conn.execute("SELECT ticker FROM alert_state WHERE engine = ?", (engine,)).fetchall()}
    finally:
        if conn:
            conn.close()


def update_ledger(engine: str, opened: Iterable[str], kept: Iterable[str], closed: Iterable[str], fired_at: str, state_date: str) -> list:
    """One commit: latch newly opened keys (returns those this caller created), refresh state_date on kept ones so the 7-day alert_state prune leaves them, delete closed ones to re-arm."""
    conn = None
    try:
        conn = get_connection()
        created = []
        for key in opened:
            if conn.execute(
                "INSERT OR IGNORE INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?)",
                (engine, key, fired_at, state_date),
            ).rowcount == 1:
                created.append(key)
        conn.executemany("UPDATE alert_state SET state_date = ? WHERE engine = ? AND ticker = ?", [(state_date, engine, key) for key in kept])
        conn.executemany("DELETE FROM alert_state WHERE engine = ? AND ticker = ?", [(engine, key) for key in closed])
        conn.commit()
        return created
    finally:
        if conn:
            conn.close()


def open_disagreements(engine: str) -> list:
    """Each open disagreement (alert_state key source:ticker:field) with its newest disagreeing row, newest first."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT a.ticker AS ledger_key, a.last_fired_utc AS opened_at, c.* FROM alert_state a "
            "JOIN data_source_checks c ON c.source || ':' || c.ticker || ':' || c.field = a.ticker AND c.verdict = 'disagree' "
            "WHERE a.engine = ? AND c.run_id = (SELECT MAX(run_id) FROM data_source_checks d WHERE d.source = c.source AND d.ticker = c.ticker "
            "AND d.field = c.field AND d.verdict = 'disagree') ORDER BY a.last_fired_utc DESC, c.ticker, c.field, c.as_of DESC",
            (engine,),
        ).fetchall()
        seen, out = set(), []
        for row in rows:
            if row["ledger_key"] not in seen:
                seen.add(row["ledger_key"])
                out.append(dict(row))
        return out
    finally:
        if conn:
            conn.close()


def check_log(run_id: Optional[int] = None, ticker: Optional[str] = None, field: Optional[str] = None,
              source: Optional[str] = None, verdict: Optional[str] = None, limit: int = 5000) -> list:
    """Check rows for the Data Source Check Log page, newest run first; filters are exact matches."""
    clauses, params = [], []
    for column, value in (("run_id", run_id), ("ticker", ticker), ("field", field), ("source", source), ("verdict", verdict)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"SELECT {', '.join(CHECK_COLUMNS)} FROM data_source_checks {where} ORDER BY run_id DESC, ticker, field, as_of DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def recent_runs(limit: int = 30) -> list:
    conn = None
    try:
        conn = get_connection()
        return [dict(row) for row in conn.execute("SELECT * FROM data_source_check_runs ORDER BY run_id DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        if conn:
            conn.close()


def prune(cutoff_date: str) -> int:
    """Deletes check rows and runs checked before cutoff_date (YYYY-MM-DD); returns the check rows removed."""
    conn = None
    try:
        conn = get_connection()
        removed = conn.execute("DELETE FROM data_source_checks WHERE checked_on < ?", (cutoff_date,)).rowcount
        conn.execute("DELETE FROM data_source_check_runs WHERE checked_on < ?", (cutoff_date,))
        conn.commit()
        return removed
    finally:
        if conn:
            conn.close()
