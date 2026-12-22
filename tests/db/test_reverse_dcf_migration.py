"""The reverse_dcf migration adds the long-term columns, keeps the stored rows and drops reverse_dcf_shadow."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("reverse_dcf", "data_migrations")

_COLUMNS = (
    "recent_first_period", "recent_last_period", "long_term_cagr", "long_term_anchor_type", "long_term_gap",
    "long_term_verdict", "long_term_years", "long_term_first_period", "long_term_last_period", "long_term_na_reason",
)


def _schema(conn, table):
    return [(row["name"], row["type"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def test_adds_the_columns_keeps_the_row_and_drops_the_shadow_table():
    conn = _db_module.get_connection()
    try:
        before = _schema(conn, "reverse_dcf")
        try:
            for column in _COLUMNS:
                conn.execute(f"ALTER TABLE reverse_dcf DROP COLUMN {column}")
            conn.execute("CREATE TABLE reverse_dcf_shadow (ticker TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO reverse_dcf (ticker, computed_at, status, verdict) VALUES ('ZZDCFMIG', '2031-01-02', 'ok', 'Stretched')")
            conn.commit()
            for _ in range(2):
                _db_schema.migrate_db(conn, conn.cursor())

            assert _schema(conn, "reverse_dcf") == before
            row = conn.execute("SELECT * FROM reverse_dcf WHERE ticker = 'ZZDCFMIG'").fetchone()
            assert (row["status"], row["verdict"]) == ("ok", "Stretched")
            assert all(row[column] is None for column in _COLUMNS)
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'reverse_dcf_shadow'").fetchone() is None
        finally:
            _db_schema.migrate_db(conn, conn.cursor())
    finally:
        conn.close()
