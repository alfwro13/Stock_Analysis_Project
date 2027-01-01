"""migrate_db creates the Data Sources tables on a database that predates them, and leaves existing rows alone."""
from db import database as _db_module, schema as _db_schema

_TABLES = ("data_source_state", "data_source_call_stats", "data_source_call_log", "data_provenance", "data_source_symbols",
           "fundamentals_snapshots", "analyst_actions", "insider_transactions", "earnings_events", "data_source_check_runs", "data_source_checks", "daily_bar_fills", "data_source_outages",
           "fundamentals_sweep", "figure_gaps")
_COLUMNS = {
    "data_source_state": {"source", "cooldown_until", "reason", "consecutive_refusals", "auth_failed_at", "last_success_at",
                          "consecutive_failures", "last_failure_at", "last_failure"},
    "data_source_call_stats": {"date", "source", "interface", "calls", "ok", "rate_limited", "failed", "lib_logged_errors", "rows"},
    "data_source_call_log": {"id", "call_time", "date", "source", "interface", "status", "job_id", "action_context", "dataset", "lib_logged_errors", "rows"},
    "data_provenance": {"dataset", "key", "field", "source", "fetched_at", "as_of"},
    "data_source_symbols": {"ticker", "source", "source_symbol", "currency", "status", "checked_at", "verified_at", "redirected_at"},
    "fundamentals_snapshots": {"ticker", "source", "as_of_date", "payload_json", "payload_hash", "fetched_at", "last_seen_at", "events_seen_at"},
    "fundamentals_sweep": {"ticker", "swept_on", "fetched_at", "payload_json", "yahoo_json", "yahoo_at", "statement_json"},
    "figure_gaps": {"measured_on", "figure", "source", "version", "companies", "n", "typical", "p90", "over"},
    "data_source_outages": {"source", "started_at", "declared_at", "good_checks", "ended_at", "repaired_at", "signals_rebuilt_at"},
    "analyst_actions": {"ticker", "source", "action_date", "firm", "action", "rating_from", "rating_to", "pt_from", "pt_to", "first_seen_at"},
    "insider_transactions": {"ticker", "source", "trade_date", "insider", "txn_type", "shares", "relationship", "price", "value", "shares_after", "filed_at", "filing_url", "first_seen_at"},
    "data_source_check_runs": {"run_id", "started_at", "checked_on", "finished_at", "tickers", "compared", "agreed", "disagreed", "not_compared", "opened", "stopped"},
    "data_source_checks": {"run_id", "checked_on", "ticker", "source", "field", "as_of", "value", "yahoo_value", "diff", "tolerance", "verdict", "notifies"},
    "daily_bar_fills": {"ticker", "bar_date", "source", "close", "close_ratio", "volume_ratio", "dividend_factor", "filled_at", "replaced_at", "yahoo_close", "rebuilt_at"},
    "earnings_events": {"ticker", "source", "report_date", "timing", "fiscal_period", "fiscal_end_date", "eps_est", "eps_act", "eps_surprise", "rev_est", "rev_act", "currency", "fetched_at"},
}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def test_migrate_db_creates_the_tables_and_is_idempotent():
    conn = _db_module.get_connection()
    try:
        for table, columns in _COLUMNS.items():
            assert _columns(conn, table) == columns
        for table in _TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
        assert not set(_TABLES) & _tables(conn)

        _db_schema.migrate_db(conn, conn.cursor())
        assert set(_TABLES) <= _tables(conn)
        for table, columns in _COLUMNS.items():
            assert _columns(conn, table) == columns

        conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('info', 'ZZMIG', 'pe', 'finviz', '2031-01-02 00:00:00')")
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        assert conn.execute("SELECT COUNT(*) FROM data_provenance WHERE key = 'ZZMIG'").fetchone()[0] == 1
        conn.execute("DELETE FROM data_provenance WHERE key = 'ZZMIG'")
        conn.commit()
    finally:
        _db_schema.migrate_db(conn, conn.cursor())
        conn.commit()
        conn.close()


def test_call_log_has_a_date_index():
    conn = _db_module.get_connection()
    try:
        names = {row[1] for row in conn.execute("PRAGMA index_list(data_source_call_log)").fetchall()}
        assert "idx_data_source_call_log_date" in names
    finally:
        conn.close()


def test_an_old_call_stats_table_without_rows_gains_the_column():
    conn = _db_module.get_connection()
    try:
        conn.execute("ALTER TABLE data_source_call_stats RENAME TO data_source_call_stats_keep")
        conn.execute(
            "CREATE TABLE data_source_call_stats (date TEXT NOT NULL, source TEXT NOT NULL, interface TEXT NOT NULL, "
            "calls INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 0, rate_limited INTEGER NOT NULL DEFAULT 0, "
            "failed INTEGER NOT NULL DEFAULT 0, lib_logged_errors INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (date, source, interface))")
        conn.execute("INSERT INTO data_source_call_stats (date, source, interface, calls, ok) VALUES ('2099-05-01', 'zzold', 'ipv4', 3, 3)")
        conn.commit()
        assert "rows" not in _columns(conn, "data_source_call_stats")

        _db_schema.migrate_db(conn, conn.cursor())
        assert "rows" in _columns(conn, "data_source_call_stats")
        row = conn.execute("SELECT calls, rows FROM data_source_call_stats WHERE source = 'zzold'").fetchone()
        assert (row[0], row[1]) == (3, 0)
    finally:
        conn.execute("DROP TABLE IF EXISTS data_source_call_stats")
        conn.execute("ALTER TABLE data_source_call_stats_keep RENAME TO data_source_call_stats")
        conn.commit()
        conn.close()


def test_old_snapshot_and_outage_tables_gain_their_columns():
    conn = _db_module.get_connection()
    try:
        conn.execute("DELETE FROM fundamentals_snapshots WHERE ticker = 'ZZOLD'")
        conn.execute("INSERT INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at) "
                     "VALUES ('ZZOLD', 'finviz', '2031-01-02', '{}', 'h', '2031-01-02 10:00:00', '2031-01-03 10:00:00')")
        conn.execute("ALTER TABLE fundamentals_snapshots DROP COLUMN events_seen_at")
        conn.execute("ALTER TABLE data_source_outages DROP COLUMN signals_rebuilt_at")
        conn.commit()

        _db_schema.migrate_db(conn, conn.cursor())
        assert "signals_rebuilt_at" in _columns(conn, "data_source_outages")
        assert conn.execute("SELECT events_seen_at FROM fundamentals_snapshots WHERE ticker = 'ZZOLD'").fetchone()[0] == "2031-01-03 10:00:00"
    finally:
        conn.execute("DELETE FROM fundamentals_snapshots WHERE ticker = 'ZZOLD'")
        conn.commit()
        conn.close()


def test_an_old_call_log_table_without_rows_gains_the_column():
    conn = _db_module.get_connection()
    try:
        conn.execute("ALTER TABLE data_source_call_log RENAME TO data_source_call_log_keep")
        conn.execute(
            "CREATE TABLE data_source_call_log (id INTEGER PRIMARY KEY AUTOINCREMENT, call_time TEXT NOT NULL, date TEXT NOT NULL, "
            "source TEXT NOT NULL, interface TEXT NOT NULL, status TEXT NOT NULL, job_id TEXT, action_context TEXT, dataset TEXT, "
            "lib_logged_errors INTEGER NOT NULL DEFAULT 0)")
        conn.execute("INSERT INTO data_source_call_log (call_time, date, source, interface, status) "
                     "VALUES ('2099-05-01 10:00:00', '2099-05-01', 'zzold', 'ipv4', 'ok')")
        conn.commit()
        assert "rows" not in _columns(conn, "data_source_call_log")

        _db_schema.migrate_db(conn, conn.cursor())
        assert "rows" in _columns(conn, "data_source_call_log")
        row = conn.execute("SELECT status, rows FROM data_source_call_log WHERE source = 'zzold'").fetchone()
        assert (row[0], row[1]) == ("ok", 0)
    finally:
        conn.execute("DROP TABLE IF EXISTS data_source_call_log")
        conn.execute("ALTER TABLE data_source_call_log_keep RENAME TO data_source_call_log")
        conn.commit()
        conn.close()


def test_an_old_state_table_without_the_failure_columns_gains_them():
    conn = _db_module.get_connection()
    try:
        conn.execute("ALTER TABLE data_source_state RENAME TO data_source_state_keep")
        conn.execute(
            "CREATE TABLE data_source_state (source TEXT PRIMARY KEY, cooldown_until TEXT, reason TEXT, "
            "consecutive_refusals INTEGER NOT NULL DEFAULT 0, auth_failed_at TEXT, last_success_at TEXT)")
        conn.execute("INSERT INTO data_source_state (source, last_success_at) VALUES ('zzold', '2026-01-02 03:04:05')")
        conn.commit()
        assert "last_failure" not in _columns(conn, "data_source_state")

        _db_schema.migrate_db(conn, conn.cursor())
        _db_schema.migrate_db(conn, conn.cursor())
        assert {"consecutive_failures", "last_failure_at", "last_failure"} <= _columns(conn, "data_source_state")
        row = conn.execute("SELECT * FROM data_source_state WHERE source = 'zzold'").fetchone()
        assert (row["last_success_at"], row["consecutive_failures"], row["last_failure_at"], row["last_failure"]) == (
            "2026-01-02 03:04:05", 0, None, None)
    finally:
        conn.execute("DROP TABLE IF EXISTS data_source_state")
        conn.execute("ALTER TABLE data_source_state_keep RENAME TO data_source_state")
        conn.commit()
        conn.close()
