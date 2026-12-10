"""migrate_db moves the retired Yahoo call tables into the Data Sources tables and the Yahoo readers return the same rows."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log")

_OLD_STATS_DDL = """CREATE TABLE yahoo_api_stats (
    date TEXT PRIMARY KEY, total_calls INTEGER NOT NULL DEFAULT 0, ipv4_calls INTEGER NOT NULL DEFAULT 0,
    ipv6_calls INTEGER NOT NULL DEFAULT 0, rate_limit_429 INTEGER NOT NULL DEFAULT 0,
    other_errors INTEGER NOT NULL DEFAULT 0, yfinance_logged_errors INTEGER NOT NULL DEFAULT 0)"""
_OLD_LOG_DDL = """CREATE TABLE yahoo_api_call_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, call_time TEXT NOT NULL, date TEXT NOT NULL, interface TEXT NOT NULL,
    status TEXT NOT NULL, job_id TEXT, action_context TEXT, yf_logged_errors INTEGER NOT NULL DEFAULT 0)"""

_OLD_STATS = [
    ("2099-03-01", 10, 6, 4, 2, 1, 3),
    ("2099-03-02", 5, 0, 5, 0, 2, 0),
    ("2099-03-03", 6, 3, 3, 1, 0, 0),
    ("2099-03-04", 9, 2, 7, 3, 0, 1),
    ("2099-03-05", 4, 4, 0, 0, 0, 0),
]
_OLD_LOG = [
    ("2099-03-01 09:05:10", "2099-03-01", "ipv4", "success", "quant_analysis_job", "Ticker Info: AAPL", 0),
    ("2099-03-01 09:05:40", "2099-03-01", "ipv4", "success", "quant_analysis_job", "Ticker Info: MSFT", 1),
    ("2099-03-01 09:05:50", "2099-03-01", "ipv6", "429", "quant_analysis_job", "Ticker Info: NVDA", 2),
    ("2099-03-01 09:06:00", "2099-03-01", "ipv6", "error", None, "Manual", 0),
    ("2099-03-01 09:06:30", "2099-03-01", "ipv4", "success", None, "Manual", 0),
    ("2099-03-02 10:00:00", "2099-03-02", "ipv6", "success", "update_job", "History: SPY", 0),
]
_STATS_SQL = """SELECT date, total_calls, ipv4_calls, ipv6_calls, rate_limit_429, other_errors, yfinance_logged_errors
    FROM yahoo_api_stats WHERE date LIKE '2099-%' ORDER BY date DESC"""
_LOG_SQL = """SELECT substr(call_time, 1, 16) AS minute_ts, job_id, status, COUNT(*) AS call_count,
    SUM(yf_logged_errors) AS yf_logged_errors FROM yahoo_api_call_log WHERE date = ?
    GROUP BY minute_ts, job_id, status ORDER BY minute_ts ASC"""


def _log_key(row):
    return (row["minute_ts"], row["job_id"] or "", row["status"])


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def test_migration_moves_rows_drops_old_tables_and_readers_match():
    conn = _db_module.get_connection()
    try:
        conn.execute(_OLD_STATS_DDL)
        conn.execute(_OLD_LOG_DDL)
        conn.execute("CREATE INDEX idx_yahoo_api_call_log_date ON yahoo_api_call_log(date)")
        conn.executemany("INSERT INTO yahoo_api_stats VALUES (?, ?, ?, ?, ?, ?, ?)", _OLD_STATS)
        conn.executemany(
            "INSERT INTO yahoo_api_call_log (call_time, date, interface, status, job_id, action_context, yf_logged_errors) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", _OLD_LOG)
        conn.execute(
            "INSERT INTO data_source_call_stats (date, source, interface, calls, ok, rate_limited, failed, lib_logged_errors) "
            "VALUES ('2099-03-02', 'yahoo', 'ipv6', 1, 1, 0, 0, 0)")
        conn.commit()

        expected_stats = [dict(r) for r in conn.execute(_STATS_SQL).fetchall()]
        by_date = {r["date"]: r for r in expected_stats}
        by_date["2099-03-02"]["total_calls"] += 1
        by_date["2099-03-02"]["ipv6_calls"] += 1
        expected_logs = {d: sorted((dict(r) for r in conn.execute(_LOG_SQL, (d,)).fetchall()), key=_log_key)
                         for d in ("2099-03-01", "2099-03-02", "2099-03-09")}

        _db_schema.migrate_db(conn, conn.cursor())
        assert not {"yahoo_api_stats", "yahoo_api_call_log"} & _tables(conn)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'idx_yahoo_api_call_log_date'").fetchone() is None

        stats = [r for r in _db_module.get_yahoo_api_stats(days=100) if r["date"].startswith("2099-")]
        assert stats == expected_stats
        assert all(set(r) == {"date", "total_calls", "ipv4_calls", "ipv6_calls", "rate_limit_429", "other_errors",
                              "yfinance_logged_errors"} for r in stats)
        for date, expected in expected_logs.items():
            assert sorted(_db_module.get_yahoo_api_call_log(date), key=_log_key) == expected
        assert expected_logs["2099-03-09"] == []

        rows = {(r["date"], r["interface"]): tuple(r)[3:] for r in conn.execute(
            "SELECT * FROM data_source_call_stats WHERE source = 'yahoo' AND date LIKE '2099-%'").fetchall()}
        assert rows[("2099-03-01", "ipv4")] == (6, 3, 2, 1, 3, 0)
        assert rows[("2099-03-01", "ipv6")] == (4, 4, 0, 0, 0, 0)
        assert rows[("2099-03-02", "ipv6")] == (6, 4, 0, 2, 0, 0)
        assert rows[("2099-03-03", "ipv4")] == (3, 2, 1, 0, 0, 0)
        assert rows[("2099-03-04", "ipv6")] == (7, 4, 3, 0, 1, 0)
        assert ("2099-03-02", "ipv4") not in rows

        before = (_snapshot(conn), len(_db_module.get_yahoo_api_stats(days=100)))
        _db_schema.migrate_db(conn, conn.cursor())
        assert (_snapshot(conn), len(_db_module.get_yahoo_api_stats(days=100))) == before
    finally:
        for ddl in (_OLD_STATS_DDL, _OLD_LOG_DDL):
            name = ddl.split()[2]
            conn.execute(f"DROP TABLE IF EXISTS {name}")
        conn.execute("DELETE FROM data_source_call_stats WHERE date LIKE '2099-%'")
        conn.execute("DELETE FROM data_source_call_log WHERE date LIKE '2099-%'")
        conn.commit()
        conn.close()


def _snapshot(conn):
    return (
        [tuple(r) for r in conn.execute("SELECT * FROM data_source_call_stats ORDER BY date, source, interface").fetchall()],
        [tuple(r) for r in conn.execute("SELECT * FROM data_source_call_log ORDER BY id").fetchall()],
    )


def test_migration_with_a_day_missing_its_interface_split_puts_the_remainder_on_ipv4():
    conn = _db_module.get_connection()
    try:
        conn.execute(_OLD_STATS_DDL)
        conn.execute("INSERT INTO yahoo_api_stats VALUES ('2099-04-01', 5, 0, 0, 1, 0, 0)")
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        row = [r for r in _db_module.get_yahoo_api_stats(days=100) if r["date"] == "2099-04-01"]
        assert row == [{"date": "2099-04-01", "total_calls": 5, "ipv4_calls": 5, "ipv6_calls": 0,
                        "rate_limit_429": 1, "other_errors": 0, "yfinance_logged_errors": 0}]
    finally:
        conn.execute("DROP TABLE IF EXISTS yahoo_api_stats")
        conn.execute("DELETE FROM data_source_call_stats WHERE date LIKE '2099-%'")
        conn.commit()
        conn.close()
