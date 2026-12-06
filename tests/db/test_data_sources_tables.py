"""migrate_db creates the Data Sources tables on a database that predates them, and leaves existing rows alone."""
from db import database as _db_module, schema as _db_schema

_TABLES = ("data_source_state", "data_source_call_stats", "data_source_call_log", "data_provenance")
_COLUMNS = {
    "data_source_state": {"source", "cooldown_until", "reason", "consecutive_refusals", "auth_failed_at", "last_success_at"},
    "data_source_call_stats": {"date", "source", "interface", "calls", "ok", "rate_limited", "failed", "lib_logged_errors"},
    "data_source_call_log": {"id", "call_time", "date", "source", "interface", "status", "job_id", "action_context", "dataset", "lib_logged_errors"},
    "data_provenance": {"dataset", "key", "field", "source", "fetched_at", "as_of"},
}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def test_migrate_db_creates_the_tables_and_is_idempotent():
    conn = _db_module.get_connection()
    try:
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
