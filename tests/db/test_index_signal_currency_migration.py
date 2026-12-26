"""The one-time migration that takes an index row's currency from its asset profile."""
import pytest

import db.database as _db_module
import db.schema as _db_schema

pytestmark = pytest.mark.restore_tables("stock_signals", "asset_profiles", "data_migrations")

_NAME = "index_signal_currency_from_profile"

# ticker: (stored currency, profile currency or None, has a profile row, expected currency)
_ROWS = {
    "^ZZDIFF": ("USD", "KRW", True, "KRW"),
    "^ZZEMPTY": (None, "JPY", True, "JPY"),
    "^ZZSAME": ("HKD", "HKD", True, "HKD"),
    "^ZZNULLPROF": ("USD", None, True, "USD"),
    "^ZZBLANKPROF": ("USD", "", True, "USD"),
    "^ZZNOPROF": ("USD", None, False, "USD"),
    "ZZSHARE.L": ("USD", "GBp", True, "USD"),
}


def _currencies(conn):
    marks = ",".join("?" * len(_ROWS))
    rows = conn.execute(f"SELECT ticker, currency FROM stock_signals WHERE ticker IN ({marks})", list(_ROWS)).fetchall()
    return {row["ticker"]: row["currency"] for row in rows}


def test_corrects_only_differing_index_rows_and_runs_once():
    conn = _db_module.get_connection()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (_NAME,))
        for ticker, (stored, profile, has_profile, _) in _ROWS.items():
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, currency) VALUES (?, ?)", (ticker, stored))
            if has_profile:
                conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, ?)", (ticker, profile))
        conn.commit()

        _db_schema.migrate_db(conn, conn.cursor())

        assert _currencies(conn) == {ticker: row[3] for ticker, row in _ROWS.items()}
        assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (_NAME,)).fetchone()[0] == 1

        conn.execute("UPDATE stock_signals SET currency = 'USD' WHERE ticker = '^ZZDIFF'")
        conn.commit()
        _db_schema.migrate_db(conn, conn.cursor())

        assert _currencies(conn)["^ZZDIFF"] == "USD"
    finally:
        conn.close()
