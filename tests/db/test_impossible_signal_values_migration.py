"""The stock_signals_impossible_values_cleared migration clears only values no source can mean, once."""
import pytest

from db import database as _db_module, schema as _db_schema

pytestmark = pytest.mark.restore_tables("data_migrations", "stock_signals")

_NAME = "stock_signals_impossible_values_cleared"
_ROWS = {
    "ZZLOW0": (0.0, 5.0, 10.0),
    "ZZLOWNEG": (-1.0, 5.0, 10.0),
    "ZZFCFHIGH": (3.0, 20.0, 10.0),
    "ZZFCFNEGOCF": (3.0, 20.0, -10.0),
    "ZZBURN": (3.0, -5.0, -22.0),
    "ZZNOOCF": (3.0, 20.0, None),
    "ZZEQUAL": (3.0, 10.0, 10.0),
}


def _stored(conn):
    rows = conn.execute("SELECT ticker, fifty_two_week_low, free_cash_flow, operating_cash_flow FROM stock_signals WHERE ticker LIKE 'ZZ%'").fetchall()
    return {r[0]: tuple(r)[1:] for r in rows if r[0] in _ROWS}


def test_clears_only_impossible_values_once():
    conn = _db_module.get_connection()
    try:
        conn.executemany(
            "INSERT INTO stock_signals (ticker, fifty_two_week_low, free_cash_flow, operating_cash_flow) VALUES (?, ?, ?, ?)",
            [(ticker, *values) for ticker, values in _ROWS.items()],
        )
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (_NAME,))
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        expected = {**_ROWS, "ZZLOW0": (None, 5.0, 10.0), "ZZLOWNEG": (None, 5.0, 10.0), "ZZFCFHIGH": (3.0, None, 10.0), "ZZFCFNEGOCF": (3.0, None, -10.0)}
        assert _stored(conn) == expected

        conn.execute("UPDATE stock_signals SET fifty_two_week_low = 0 WHERE ticker = 'ZZEQUAL'")
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())
        assert _stored(conn)["ZZEQUAL"][0] == 0
    finally:
        conn.close()
