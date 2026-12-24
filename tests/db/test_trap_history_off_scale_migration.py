"""The trap_history_off_scale_bar_removed migration deletes only the two phases scored on an off-scale bar, once."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("data_migrations", "trap_phase_history")

_NAME = "trap_history_off_scale_bar_removed"
_ROWS = (
    ("LCJP.L", "2026-12-22", -6.34), ("LCJP.L", "2026-12-23", -5.79), ("LCJP.L", "2026-12-21", -5.5),
    ("LCJP.L", "2026-12-24", -5.5), ("TRPA", "2026-12-22", -6.34),
)


def _stored(conn):
    return {tuple(r) for r in conn.execute("SELECT ticker, scan_date FROM trap_phase_history WHERE ticker IN ('LCJP.L', 'TRPA')").fetchall()}


def _insert(conn, ticker, day, ema_distance):
    conn.execute(
        "INSERT OR REPLACE INTO trap_phase_history (ticker, phase, scan_date, scan_ts, ema_distance) VALUES (?, 'ACTIVE_SELLOFF', ?, ?, ?)",
        (ticker, day, f"{day} 08:00:00", ema_distance),
    )


def test_removes_only_the_two_bad_rows_once():
    conn = _db_module.get_connection()
    try:
        for row in _ROWS:
            _insert(conn, *row)
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (_NAME,))
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        kept = {("LCJP.L", "2026-12-21"), ("LCJP.L", "2026-12-24"), ("TRPA", "2026-12-22")}
        assert _stored(conn) == kept

        _insert(conn, "LCJP.L", "2026-12-22", -6.0)
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        assert _stored(conn) == kept | {("LCJP.L", "2026-12-22")}
    finally:
        conn.close()
