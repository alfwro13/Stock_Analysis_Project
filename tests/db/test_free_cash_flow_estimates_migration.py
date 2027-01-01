"""The stock_signals_free_cash_flow_estimates_cleared migration empties every stored free cash flow, once."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("data_migrations", "stock_signals")

_NAME = "stock_signals_free_cash_flow_estimates_cleared"


def _stored(conn):
    rows = conn.execute("SELECT ticker, free_cash_flow, operating_cash_flow FROM stock_signals WHERE ticker LIKE 'ZZFCE%'").fetchall()
    return {r[0]: tuple(r)[1:] for r in rows}


def test_clears_the_stored_estimates_once():
    conn = _db_module.get_connection()
    try:
        conn.executemany("INSERT INTO stock_signals (ticker, free_cash_flow, operating_cash_flow) VALUES (?, ?, ?)",
                         [("ZZFCEPOS", 20.0, 30.0), ("ZZFCENEG", -5.0, -2.0), ("ZZFCENONE", None, 10.0)])
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (_NAME,))
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        assert _stored(conn) == {"ZZFCEPOS": (None, 30.0), "ZZFCENEG": (None, -2.0), "ZZFCENONE": (None, 10.0)}

        conn.execute("UPDATE stock_signals SET free_cash_flow = 7 WHERE ticker = 'ZZFCEPOS'")
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        assert _stored(conn)["ZZFCEPOS"] == (7.0, 30.0)
    finally:
        conn.close()
