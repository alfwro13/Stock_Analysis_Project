"""The alert_referee_retired migration drops the Referee tables, columns and model files, keeps history rows, and runs once."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("data_migrations", "trap_phase_history", "pattern_detection_history")

_NAME = "alert_referee_retired"
_COLUMNS = (
    ("pillar_technical", "TEXT"), ("pillar_statistical", "TEXT"), ("pillar_ml", "TEXT"),
    ("regime_weighted_score", "REAL"), ("confluence_features_ts", "TEXT"),
)


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def _legacy_schema(conn):
    for table in ("trap_phase_history", "pattern_detection_history"):
        for column, kind in _COLUMNS:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    conn.execute("CREATE TABLE alert_referee_models (id INTEGER PRIMARY KEY, engine TEXT)")
    conn.execute("CREATE TABLE alert_referee_log (id INTEGER PRIMARY KEY, engine TEXT, ticker TEXT)")
    conn.execute("CREATE INDEX idx_alert_referee_log_engine_ticker ON alert_referee_log(engine, ticker)")
    conn.execute(
        "INSERT INTO trap_phase_history (ticker, phase, scan_date, scan_ts, rsi, pillar_ml, regime_weighted_score) "
        "VALUES ('RETA', 'BULL_TRAP_RISK', '2031-01-02', '2031-01-02 00:00:00', 41.5, 'up', 55.0)"
    )
    conn.execute(
        "INSERT INTO pattern_detection_history (ticker, pattern_family, pattern_type, phase, scan_date, scan_ts, pattern_r2, confluence_features_ts) "
        "VALUES ('RETB', 'flag', 'bull_flag', 'CONFIRMED', '2031-01-02', '2031-01-02 00:00:00', 0.9, '2031-01-02 00:00:00')"
    )
    conn.execute("DELETE FROM data_migrations WHERE name = ?", (_NAME,))
    conn.commit()


def test_drops_the_referee_tables_columns_and_model_files_once(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_schema, "MODELS_DIR", tmp_path)
    kept = tmp_path / "ml_ensemble.joblib"
    kept.write_bytes(b"x")
    for name in ("alert_referee_trapmonitor.joblib", "alert_referee_confluence.joblib"):
        (tmp_path / name).write_bytes(b"x")
    conn = _db_module.get_connection()
    try:
        _legacy_schema(conn)
        _db_schema.migrate_db(conn, conn.cursor())

        assert not {"alert_referee_models", "alert_referee_log"} & _tables(conn)
        removed = {column for column, _ in _COLUMNS}
        assert not removed & _columns(conn, "trap_phase_history")
        assert not removed & _columns(conn, "pattern_detection_history")
        trap = conn.execute("SELECT phase, rsi FROM trap_phase_history WHERE ticker = 'RETA'").fetchone()
        assert (trap["phase"], trap["rsi"]) == ("BULL_TRAP_RISK", 41.5)
        pattern = conn.execute("SELECT phase, pattern_r2 FROM pattern_detection_history WHERE ticker = 'RETB'").fetchone()
        assert (pattern["phase"], pattern["pattern_r2"]) == ("CONFIRMED", 0.9)
        assert sorted(path.name for path in tmp_path.iterdir()) == ["ml_ensemble.joblib"]
        assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (_NAME,)).fetchone()[0] == 1

        _db_schema.migrate_db(conn, conn.cursor())
        assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (_NAME,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM trap_phase_history WHERE ticker = 'RETA'").fetchone()[0] == 1
    finally:
        conn.close()


def test_a_fresh_schema_has_no_referee_objects():
    conn = _db_module.get_connection()
    try:
        assert not {"alert_referee_models", "alert_referee_log"} & _tables(conn)
        assert not {column for column, _ in _COLUMNS} & _columns(conn, "trap_phase_history")
        assert not {column for column, _ in _COLUMNS} & _columns(conn, "pattern_detection_history")
    finally:
        conn.close()
