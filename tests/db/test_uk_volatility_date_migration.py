"""The one-time migration that clears UK Market Volatility values stored under days on which London was shut."""
import pytest

import db.database as _db_module
import db.schema as _db_schema

pytestmark = pytest.mark.restore_tables("market_regimes", "data_migrations")

_BOXING_DAY_OBSERVED = "2026-12-28"
_LONDON_OPEN = "2026-12-24"


def _run(conn):
    _db_schema.migrate_db(conn, conn.cursor())
    return {row["date"]: tuple(row)[1:] for row in conn.execute(
        "SELECT date, us_regime_label, spy_volatility, uk_regime_label, uk_turbulence, ftse_volatility FROM market_regimes").fetchall()}


def test_clears_only_the_uk_values_of_days_without_a_london_session_and_runs_once():
    conn = _db_module.get_connection()
    try:
        conn.execute("DELETE FROM market_regimes")
        conn.execute("DELETE FROM data_migrations WHERE name = 'uk_volatility_own_session_date'")
        insert = "INSERT INTO market_regimes (date, us_regime_label, spy_volatility, uk_regime_label, uk_turbulence, ftse_volatility) VALUES (?, 'Normal', 9.5, 'Raised', 21.0, 21.0)"
        conn.executemany(insert, [(_LONDON_OPEN,), (_BOXING_DAY_OBSERVED,)])
        conn.commit()
        full = ("Normal", 9.5, "Raised", 21.0, 21.0)
        assert _run(conn) == {_LONDON_OPEN: full, _BOXING_DAY_OBSERVED: ("Normal", 9.5, None, None, None)}

        conn.execute("DELETE FROM market_regimes WHERE date = ?", (_BOXING_DAY_OBSERVED,))
        conn.execute(insert, (_BOXING_DAY_OBSERVED,))
        conn.commit()
        assert _run(conn)[_BOXING_DAY_OBSERVED] == full
    finally:
        conn.close()
