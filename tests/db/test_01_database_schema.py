"""
tests/db/test_01_database_schema.py  ── DATABASE SCHEMA & INTEGRITY

Verifies that:
  • Every expected table was created by init_db()
  • Each critical table has the columns the rest of the code depends on
  • Basic read/write round-trips work (INSERT → SELECT)
  • The database is accessible and not corrupted

These tests run against the session-level temp DB created in conftest.py.
No network access required.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest


# conftest.py redirects database.DB_PATH to the temp test file before this runs.
# We use database.get_connection() so tests share the same redirected path.
from db import database as _db
from db import schema as db_schema
import time_engine


# ── helpers ───────────────────────────────────────────────────────────────────

def _conn():
    """Return a connection to the test DB (path is set by conftest.py)."""
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _tables() -> set:
    conn = _conn()
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r["name"] for r in rows}
    finally:
        conn.close()


def _columns(table: str) -> set:
    conn = _conn()
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}
    finally:
        conn.close()


# ── Table existence ───────────────────────────────────────────────────────────

EXPECTED_TABLES = [
    "stock_signals",
    "system_notifications",
    "alert_state",
    "market_pulse_cache",
    "quant_signals",
    "quant_scan_states",
    "earnings_volatility",
    "earnings_volatility_history",
    "market_universe",
    "asset_profiles",
    "profile_empty_strikes",
    "company_name_overrides",
    "market_regimes",
    "intraday_monitors",
    "intraday_monitor_results",
    "macro_regimes",
    "macro_publication_dates",
    "scheduler_run_log",
    "scheduler_run_history",
    "news_articles",
    "gfetcher_request_log",
    "gfetcher_state",
    "gfetcher_symbol_map",
    "gfetcher_publishers",
    "gfetcher_ticker_state",
    "gfetcher_leads",
    "gfetcher_crashes",
    "model_training_log",
    "trap_monitor_results",
    "price_hmm_states",
    "market_stress_states",
    "vix_percentiles",
    "etf_predictor_configs",
    "etf_predictor_predictions",
    "watchlist_items",
    "backup_history",
    "mcp_api_keys",
    "mcp_audit_log",
    "mcp_oauth_client",
    "mcp_oauth_requests",
    "mcp_oauth_grants",
    "mcp_oauth_tokens",
    "market_ticker_registry",
    "market_pulse_sparkline",
    "instrument_sessions",
    "daily_history_cuts",
    "dividend_corrections",
    "learn_cards",
    "learn_term_state",
    "ticker_notes",
    "pattern_detection_results",
    "pattern_detection_history",
    "data_source_state",
    "data_source_call_stats",
    "data_source_call_log",
    "data_provenance",
    "sector_performance",
]


@pytest.mark.db
@pytest.mark.parametrize("table", EXPECTED_TABLES)
def test_table_exists(table):
    """Every table created by init_db() must exist in the database."""
    assert table in _tables(), f"Table '{table}' is missing from the database"


# ── Column presence on critical tables ───────────────────────────────────────

@pytest.mark.db
def test_stock_signals_has_required_columns():
    """stock_signals must have ticker, composite_score, overall_signal, ml_confidence."""
    cols = _columns("stock_signals")
    required = {"ticker", "composite_score", "overall_signal", "ml_confidence", "rsi_14", "current_price"}
    missing = required - cols
    assert not missing, f"stock_signals missing columns: {missing}"


@pytest.mark.db
def test_quant_signals_has_required_columns():
    """quant_signals must have the full technical + ML + risk column set."""
    cols = _columns("quant_signals")
    required = {
        "ticker", "date", "rsi_14", "macd", "sma_50", "sma_200",
        "ml_confidence_score", "ml_scored_at", "ml_raw_score", "price_q10", "price_q50", "price_q90", "quantile_scored_at",
        "var_95", "cvar_95", "composite_score",
    }
    missing = required - cols
    assert not missing, f"quant_signals missing columns: {missing}"


@pytest.mark.db
def test_system_notifications_has_required_columns():
    """Notification table must have id, message_type, message_text, is_read, status."""
    cols = _columns("system_notifications")
    required = {"id", "message_type", "message_text", "is_read", "status", "timestamp"}
    missing = required - cols
    assert not missing, f"system_notifications missing columns: {missing}"


@pytest.mark.db
def test_ticker_notes_has_required_columns():
    """ticker_notes must have id, ticker, note_text, created_at, updated_at."""
    cols = _columns("ticker_notes")
    required = {"id", "ticker", "note_text", "created_at", "updated_at"}
    missing = required - cols
    assert not missing, f"ticker_notes missing columns: {missing}"


@pytest.mark.db
def test_scheduler_run_log_has_duration_columns():
    """scheduler_run_log must carry the Workflow Monitor duration/status columns."""
    cols = _columns("scheduler_run_log")
    required = {"job_id", "last_run", "last_started", "last_duration_sec", "avg_duration_sec", "last_status"}
    missing = required - cols
    assert not missing, f"scheduler_run_log missing columns: {missing}"


@pytest.mark.db
def test_scheduler_run_history_has_required_columns():
    cols = _columns("scheduler_run_history")
    required = {
        "id", "job_id", "started_at", "finished_at", "duration_sec",
        "trigger_source", "status", "error_detail",
    }
    assert not required - cols


@pytest.mark.db
def test_alert_state_has_required_columns():
    """alert_state dedup ledger must have all columns the gate logic reads/writes."""
    cols = _columns("alert_state")
    required = {"engine", "ticker", "fingerprint", "last_price", "last_fired_utc",
                "armed", "fire_count", "state_date"}
    missing = required - cols
    assert not missing, f"alert_state missing columns: {missing}"


@pytest.mark.db
def test_alert_state_primary_key_is_engine_ticker():
    """INSERT OR REPLACE on (engine, ticker) must behave as an upsert, not a duplicate."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO alert_state "
            "(engine, ticker, fingerprint, last_price, last_fired_utc, armed, fire_count, state_date) "
            "VALUES ('Crash', 'PK_TEST', 'abc', 100.0, '2024-01-01 10:00:00', 0, 1, '2024-01-01')"
        )
        conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO alert_state "
            "(engine, ticker, fingerprint, last_price, last_fired_utc, armed, fire_count, state_date) "
            "VALUES ('Crash', 'PK_TEST', 'abc', 95.0, '2024-01-01 12:00:00', 0, 2, '2024-01-01')"
        )
        conn.commit()
        rows = conn.execute(
            "SELECT COUNT(*) AS cnt FROM alert_state WHERE engine='Crash' AND ticker='PK_TEST'"
        ).fetchone()
        assert rows["cnt"] == 1, "Upsert created a duplicate row instead of replacing"
        row = conn.execute(
            "SELECT last_price, fire_count FROM alert_state WHERE engine='Crash' AND ticker='PK_TEST'"
        ).fetchone()
        assert row["last_price"] == 95.0
        assert row["fire_count"] == 2
    finally:
        conn.execute("DELETE FROM alert_state WHERE ticker='PK_TEST'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_market_universe_has_required_columns():
    """market_universe must have ticker, sector, exchange, is_freetrade, is_index."""
    cols = _columns("market_universe")
    required = {"ticker", "company_name", "sector", "exchange", "is_freetrade", "is_index"}
    missing = required - cols
    assert not missing, f"market_universe missing columns: {missing}"


@pytest.mark.db
def test_asset_profiles_has_required_columns():
    """asset_profiles must have ticker, sector, currency, quote_type."""
    cols = _columns("asset_profiles")
    required = {"ticker", "sector", "currency", "quote_type", "country", "exchange"}
    missing = required - cols
    assert not missing, f"asset_profiles missing columns: {missing}"


@pytest.mark.db
def test_market_regimes_has_required_columns():
    """market_regimes must record VIX, volatility and regime label for US and UK."""
    cols = _columns("market_regimes")
    required = {"date", "vix_close", "spy_volatility", "us_regime_label", "uk_regime_label"}
    missing = required - cols
    assert not missing, f"market_regimes missing columns: {missing}"


@pytest.mark.db
def test_macro_regimes_has_required_columns():
    """macro_regimes must record yield curve, DXY, threat levels, and regime classifier outputs."""
    cols = _columns("macro_regimes")
    required = {
        "date", "tyx_close", "tnx_close", "dxy_close",
        "us_threat_level", "uk_threat_level",
        "yield_curve_inverted", "days_inverted", "regime_label",
    }
    missing = required - cols
    assert not missing, f"macro_regimes missing columns: {missing}"


@pytest.mark.db
def test_macro_calendar_has_vote_split_text_columns():
    """Central-bank vote splits ('7-0-2') are not numbers, so they live in text columns beside the REAL ones."""
    cols = _columns("macro_calendar")
    assert {"forecast_val", "previous_val", "actual_val", "forecast_text", "previous_text", "actual_text"} <= cols


@pytest.mark.db
def test_macro_indicators_has_new_rate_columns():
    """macro_indicators must include Fed funds rate, TIPS real yield, and UK base rate."""
    cols = _columns("macro_indicators")
    required = {"us_fed_funds_rate", "us_real_yield_10y", "uk_base_rate"}
    missing = required - cols
    assert not missing, f"macro_indicators missing columns: {missing}"


@pytest.mark.db
def test_macro_indicators_has_nominal_gdp_yoy_columns():
    """macro_indicators must hold US and UK nominal GDP YoY% for the Yield vs Nominal GDP comparison."""
    cols = _columns("macro_indicators")
    required = {"us_nominal_gdp_yoy", "uk_nominal_gdp_yoy"}
    missing = required - cols
    assert not missing, f"macro_indicators missing columns: {missing}"


@pytest.mark.db
def test_scheduler_run_log_has_required_columns():
    """scheduler_run_log must have job_id (PK) and last_run columns."""
    cols = _columns("scheduler_run_log")
    required = {"job_id", "last_run"}
    missing = required - cols
    assert not missing, f"scheduler_run_log missing columns: {missing}"


@pytest.mark.db
def test_news_articles_has_required_columns():
    """news_articles must have all core columns including sentiment fields."""
    cols = _columns("news_articles")
    required = {
        "id", "article_id", "ticker", "company_name", "source_list",
        "headline", "summary", "full_text", "body_fetched",
        "url", "publisher", "published_at", "is_premium", "fetched_at",
        "sentiment_score", "sentiment_label",
    }
    missing = required - cols
    assert not missing, f"news_articles missing columns: {missing}"


@pytest.mark.db
def test_market_ticker_registry_has_required_columns():
    """market_ticker_registry must carry region/asset_type/exchange/future-pairing/pulse-membership fields."""
    cols = _columns("market_ticker_registry")
    required = {
        "ticker", "display_name", "region", "asset_type", "exchange", "currency",
        "future_ticker", "future_display_name", "invert_color",
        "is_pulse_tile", "pulse_sort_order", "is_pulse_mobile", "sort_order", "enabled",
    }
    missing = required - cols
    assert not missing, f"market_ticker_registry missing columns: {missing}"


@pytest.mark.db
def test_market_pulse_sparkline_has_required_columns():
    """market_pulse_sparkline must have a composite (ticker, ts) PK plus price."""
    cols = _columns("market_pulse_sparkline")
    required = {"ticker", "ts", "price"}
    missing = required - cols
    assert not missing, f"market_pulse_sparkline missing columns: {missing}"


@pytest.mark.db
def test_dividend_corrections_has_required_columns():
    """dividend_corrections must carry both amounts and the time the indicator rows were recomputed per ex-date."""
    assert {"ticker", "ex_date", "amount", "repaired_amount", "repaired_share", "recorded_at", "rebuilt_at"} <= _columns("dividend_corrections")


@pytest.mark.db

def test_daily_history_cuts_has_required_columns():
    """daily_history_cuts must carry the first kept bar date, its reason and the record time per ticker."""
    assert {"ticker", "cut_before", "reason", "recorded_at"} <= _columns("daily_history_cuts")


def test_instrument_sessions_has_required_columns():
    """instrument_sessions must carry the Yahoo-reported timezone and window end per ticker."""
    cols = _columns("instrument_sessions")
    required = {"ticker", "exchange_tz", "regular_end", "updated_at"}
    missing = required - cols
    assert not missing, f"instrument_sessions missing columns: {missing}"


@pytest.mark.db
def test_market_ticker_registry_seed_data_present():
    """A fresh init_db() must seed the full ticker registry, preserving today's 10 Market Pulse tickers."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT ticker, region, is_pulse_tile FROM market_ticker_registry").fetchall()
        tickers = {r["ticker"] for r in rows}
        # Today's existing INDEX_TICKERS must all be present and still flagged as pulse tiles,
        # so a fresh install reproduces current Market Pulse behavior with no regression.
        legacy_tickers = {"^FTSE", "^FTMC", "GBPUSD=X", "BZ=F", "UK10YG", "^GSPC", "^NDX", "^TYX", "^TNX", "DX-Y.NYB"}
        missing_legacy = legacy_tickers - tickers
        assert not missing_legacy, f"Seed is missing legacy Market Pulse tickers: {missing_legacy}"
        pulse_tickers = {r["ticker"] for r in rows if r["is_pulse_tile"]}
        assert legacy_tickers == pulse_tickers, (
            f"is_pulse_tile membership drifted from legacy set: {pulse_tickers ^ legacy_tickers}"
        )
        # New Markets-page tickers from the user's seed spec must also be present.
        new_tickers = {"GC=F", "SI=F", "HG=F", "CL=F", "^N225", "^HSI", "000001.SS", "^AXJO",
                        "^STOXX50E", "^GDAXI", "^FCHI", "^KS200", "^IBEX", "EURUSD=X", "^DJI", "^RUT", "^VIX"}
        missing_new = new_tickers - tickers
        assert not missing_new, f"Seed is missing new Markets-page tickers: {missing_new}"
    finally:
        conn.close()


@pytest.mark.db
def test_market_ticker_registry_dual_ticker_rows_have_future_pairing():
    """S&P 500, Nasdaq 100, Dow, Russell 2000, and Nikkei 225 must carry a paired future ticker."""
    conn = _conn()
    try:
        expected_pairs = {
            "^GSPC": "ES=F", "^NDX": "NQ=F", "^DJI": "YM=F", "^RUT": "RTY=F", "^N225": "NIY=F",
        }
        for spot, future in expected_pairs.items():
            row = conn.execute(
                "SELECT future_ticker FROM market_ticker_registry WHERE ticker = ?", (spot,)
            ).fetchone()
            assert row is not None, f"{spot} missing from market_ticker_registry"
            assert row["future_ticker"] == future, f"{spot} expected future {future}, got {row['future_ticker']}"
    finally:
        conn.close()


# ── Read / Write round-trips ──────────────────────────────────────────────────

@pytest.mark.db
def test_can_insert_and_read_notification():
    """Basic INSERT + SELECT on system_notifications must round-trip correctly."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO system_notifications (message_type, message_text) VALUES (?, ?)",
            ("test", "regression-test notification"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT message_text FROM system_notifications WHERE message_type = 'test' LIMIT 1"
        ).fetchone()
        assert row is not None, "Inserted notification not found"
        assert row["message_text"] == "regression-test notification"
    finally:
        conn.execute("DELETE FROM system_notifications WHERE message_type = 'test'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_can_insert_and_read_market_universe():
    """Basic INSERT + SELECT on market_universe must round-trip correctly."""
    conn = _conn()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO market_universe
               (ticker, company_name, sector, exchange, last_updated)
               VALUES (?, ?, ?, ?, ?)""",
            ("TEST.L", "Test Corp", "Technology", "LSE", "2024-01-01"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT company_name FROM market_universe WHERE ticker = 'TEST.L'"
        ).fetchone()
        assert row is not None, "Inserted universe row not found"
        assert row["company_name"] == "Test Corp"
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker = 'TEST.L'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_quant_scan_states_composite_pk():
    """quant_scan_states uses a composite primary key (scan_date, scan_type)."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO quant_scan_states (scan_date, scan_type, status) VALUES (?, ?, ?)",
            ("2024-01-01", "daily", "complete"),
        )
        conn.commit()
        # Duplicate insert must REPLACE, not error
        conn.execute(
            "INSERT OR REPLACE INTO quant_scan_states (scan_date, scan_type, status) VALUES (?, ?, ?)",
            ("2024-01-01", "daily", "updated"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT status FROM quant_scan_states WHERE scan_date='2024-01-01' AND scan_type='daily'"
        ).fetchone()
        assert row["status"] == "updated", "Composite PK upsert did not update the existing row"
    finally:
        conn.execute("DELETE FROM quant_scan_states WHERE scan_date='2024-01-01'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_scheduler_run_log_upsert():
    """INSERT … ON CONFLICT(job_id) must upsert, not duplicate."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO scheduler_run_log (job_id, last_run) VALUES (?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET last_run = excluded.last_run",
            ("test_job", "2024-01-01 01:00"),
        )
        conn.commit()
        conn.execute(
            "INSERT INTO scheduler_run_log (job_id, last_run) VALUES (?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET last_run = excluded.last_run",
            ("test_job", "2024-01-02 02:00"),
        )
        conn.commit()
        rows = conn.execute(
            "SELECT COUNT(*) AS cnt FROM scheduler_run_log WHERE job_id = 'test_job'"
        ).fetchone()
        assert rows["cnt"] == 1, "Upsert created a duplicate row"
        row = conn.execute(
            "SELECT last_run FROM scheduler_run_log WHERE job_id = 'test_job'"
        ).fetchone()
        assert row["last_run"] == "2024-01-02 02:00", "last_run was not updated by upsert"
    finally:
        conn.execute("DELETE FROM scheduler_run_log WHERE job_id = 'test_job'")
        conn.commit()
        conn.close()


# ── Watchlist migration (db_schema._import_legacy_watchlist_json) ────────────

@pytest.mark.db
def test_import_legacy_watchlist_json_enriches_from_stock_signals(tmp_path):
    """A ticker already cached in stock_signals gets its metadata carried into watchlist_items."""
    import json
    from db import database as db_module
    from db import schema as db_schema

    temp_db_path = tmp_path / "migration_test.db"
    watchlist_path = tmp_path / "watchlist.json"
    watchlist_path.write_text(json.dumps({"watchlist": ["AAPL", "MSFT"]}))

    original_db_path = db_module.DB_PATH
    db_module.DB_PATH = temp_db_path
    try:
        conn = db_module.get_connection()
        conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, account_type TEXT, deleted_at TEXT)")
        conn.execute("INSERT INTO accounts (id, account_type, deleted_at) VALUES (1, 'Watchlist', NULL)")
        conn.execute(
            "CREATE TABLE watchlist_items (id INTEGER PRIMARY KEY, account_id INTEGER, ticker TEXT, "
            "company_name TEXT, currency TEXT, quote_type TEXT, exchange TEXT, UNIQUE(account_id, ticker))"
        )
        conn.execute("CREATE TABLE stock_signals (ticker TEXT PRIMARY KEY, company_name TEXT, currency TEXT, quote_type TEXT)")
        conn.execute(
            "INSERT INTO stock_signals (ticker, company_name, currency, quote_type) VALUES (?, ?, ?, ?)",
            ("AAPL", "Apple Inc.", "USD", "EQUITY")
        )
        conn.commit()
        conn.close()

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(db_schema, "WATCHLIST_PATH", watchlist_path)
            db_schema._import_legacy_watchlist_json()

        conn = db_module.get_connection()
        rows = {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM watchlist_items").fetchall()}
        conn.close()
    finally:
        db_module.DB_PATH = original_db_path

    assert set(rows) == {"AAPL", "MSFT"}
    assert rows["AAPL"]["company_name"] == "Apple Inc."
    assert rows["AAPL"]["exchange"] == "NYSE"
    assert rows["MSFT"]["company_name"] is None


@pytest.mark.db
def test_import_legacy_watchlist_json_is_idempotent(tmp_path):
    """Running the import twice must not duplicate rows or error on a non-empty table."""
    import json
    from db import database as db_module
    from db import schema as db_schema

    temp_db_path = tmp_path / "migration_test_2.db"
    watchlist_path = tmp_path / "watchlist.json"
    watchlist_path.write_text(json.dumps({"watchlist": ["TSLA"]}))

    original_db_path = db_module.DB_PATH
    db_module.DB_PATH = temp_db_path
    try:
        conn = db_module.get_connection()
        conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, account_type TEXT, deleted_at TEXT)")
        conn.execute("INSERT INTO accounts (id, account_type, deleted_at) VALUES (1, 'Watchlist', NULL)")
        conn.execute(
            "CREATE TABLE watchlist_items (id INTEGER PRIMARY KEY, account_id INTEGER, ticker TEXT, "
            "company_name TEXT, currency TEXT, quote_type TEXT, exchange TEXT, UNIQUE(account_id, ticker))"
        )
        conn.execute("CREATE TABLE stock_signals (ticker TEXT PRIMARY KEY, company_name TEXT, currency TEXT, quote_type TEXT)")
        conn.commit()
        conn.close()

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(db_schema, "WATCHLIST_PATH", watchlist_path)
            db_schema._import_legacy_watchlist_json()
            db_schema._import_legacy_watchlist_json()

        conn = db_module.get_connection()
        count = conn.execute("SELECT COUNT(*) AS cnt FROM watchlist_items").fetchone()["cnt"]
        conn.close()
    finally:
        db_module.DB_PATH = original_db_path

    assert count == 1


@pytest.mark.db
def test_database_file_is_accessible():
    """The database file must be readable and have a positive size."""
    db_path = _db.DB_PATH
    assert db_path.exists(), f"Database file does not exist at {db_path}"
    assert db_path.stat().st_size > 0, "Database file is empty"


# ── Intraday Dip Radar tables ─────────────────────────────────────────────────

@pytest.mark.db
def test_intraday_monitors_has_required_columns():
    """intraday_monitors must have ticker (PK), date_added, is_active, activated_by."""
    cols = _columns("intraday_monitors")
    required = {"ticker", "date_added", "is_active", "activated_by"}
    missing = required - cols
    assert not missing, f"intraday_monitors missing columns: {missing}"


@pytest.mark.db
def test_intraday_monitor_results_has_required_columns():
    """intraday_monitor_results must store the full scoring payload."""
    cols = _columns("intraday_monitor_results")
    required = {"ticker", "scan_ts", "current_price", "reversal_score",
                "is_bottoming", "reasons_json", "rsi", "vwap", "vwap_deviation"}
    missing = required - cols
    assert not missing, f"intraday_monitor_results missing columns: {missing}"


@pytest.mark.db
def test_intraday_monitors_upsert_on_ticker_pk():
    """INSERT OR REPLACE on intraday_monitors must update the existing row, not duplicate it."""
    conn = _conn()
    today = "2025-01-15"
    try:
        conn.execute(
            "INSERT OR REPLACE INTO intraday_monitors (ticker, date_added, is_active, activated_by)"
            " VALUES ('TEST_RADAR', ?, 1, 'user')", (today,)
        )
        conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO intraday_monitors (ticker, date_added, is_active, activated_by)"
            " VALUES ('TEST_RADAR', ?, 0, 'user')", (today,)
        )
        conn.commit()
        rows = conn.execute(
            "SELECT COUNT(*) AS cnt FROM intraday_monitors WHERE ticker = 'TEST_RADAR'"
        ).fetchone()
        assert rows["cnt"] == 1, "Upsert created a duplicate row"
        row = conn.execute(
            "SELECT is_active FROM intraday_monitors WHERE ticker = 'TEST_RADAR'"
        ).fetchone()
        assert row["is_active"] == 0, "is_active was not updated by upsert"
    finally:
        conn.execute("DELETE FROM intraday_monitors WHERE ticker = 'TEST_RADAR'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_intraday_monitor_results_roundtrip():
    """INSERT + SELECT on intraday_monitor_results must preserve all scoring fields."""
    import json
    conn = _conn()
    reasons = ["Extreme Oversold (RSI: 22.1)", "Volume Capitulation detected"]
    try:
        conn.execute(
            """INSERT OR REPLACE INTO intraday_monitor_results
               (ticker, scan_ts, current_price, reversal_score, is_bottoming,
                reasons_json, rsi, vwap, vwap_deviation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("TEST_RADAR", "2025-01-15 10:32", 185.42, 80, 1,
             json.dumps(reasons), 22.1, 188.75, -3.33),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM intraday_monitor_results WHERE ticker = 'TEST_RADAR'"
        ).fetchone()
        assert row is not None, "Inserted result row not found"
        assert row["reversal_score"] == 80
        assert row["is_bottoming"] == 1
        assert json.loads(row["reasons_json"]) == reasons
    finally:
        conn.execute("DELETE FROM intraday_monitor_results WHERE ticker = 'TEST_RADAR'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_news_articles_roundtrip():
    """INSERT a news article with sentiment, SELECT it back, verify all fields."""
    conn = _db.get_connection()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO news_articles
               (article_id, ticker, company_name, source_list, headline, summary,
                body_fetched, url, publisher, published_at, fetched_at,
                sentiment_score, sentiment_label)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("test-uuid-sentiment", "TSLA", "Tesla Inc.", "portfolio",
             "Test headline for sentiment", "Short summary text.",
             0, "https://example.com/article", "Test Publisher",
             1700000000, 1700001000, 0.82, "positive"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM news_articles WHERE article_id = 'test-uuid-sentiment'"
        ).fetchone()
        assert row is not None, "Inserted news article not found"
        assert row["ticker"] == "TSLA"
        assert row["source_list"] == "portfolio"
        assert row["sentiment_label"] == "positive"
        assert abs(row["sentiment_score"] - 0.82) < 0.001
    finally:
        conn.execute("DELETE FROM news_articles WHERE article_id = 'test-uuid-sentiment'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_news_articles_deduplication_via_unique_constraint():
    """INSERT OR IGNORE on duplicate article_id must not raise and must not duplicate."""
    conn = _db.get_connection()
    try:
        for _ in range(3):
            conn.execute(
                """INSERT OR IGNORE INTO news_articles
                   (article_id, ticker, source_list, headline, published_at, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                ("test-dedup-id", "AAPL", "watchlist", "Dedup headline", 1700000000, 1700001000),
            )
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) FROM news_articles WHERE article_id = 'test-dedup-id'"
        ).fetchone()[0]
        assert count == 1, f"Expected 1 row after 3 identical inserts, got {count}"
    finally:
        conn.execute("DELETE FROM news_articles WHERE article_id = 'test-dedup-id'")
        conn.commit()
        conn.close()




@pytest.mark.db
def test_trap_monitor_results_has_required_columns():
    """trap_monitor_results must expose all columns the API and engine read."""
    cols = _columns("trap_monitor_results")
    required = {
        "ticker", "phase",
        "bull_trap_level", "bull_trap_vol_ratio", "bull_trap_notes",
        "bear_trap_level", "bear_trap_notes",
        "cap_level", "cap_vol_zscore", "cap_notes",
        "wyckoff_level", "wyckoff_bb_width", "wyckoff_notes",
        "ema_distance", "rsi", "scan_ts",
    }
    missing = required - cols
    assert not missing, f"trap_monitor_results missing columns: {missing}"


@pytest.mark.db
def test_trap_monitor_results_primary_key_is_ticker():
    """ON CONFLICT(ticker) upsert must replace, not duplicate."""
    conn = _db.get_connection()
    try:
        for phase in ("NEUTRAL", "BULL_TRAP_RISK"):
            conn.execute(
                "INSERT INTO trap_monitor_results (ticker, phase, bull_trap_level, bear_trap_level, "
                "cap_level, wyckoff_level, scan_ts) VALUES (?, ?, 'SAFE', 'SAFE', 'NONE', 'NONE', '2026-01-01 00:00:00') "
                "ON CONFLICT(ticker) DO UPDATE SET phase=excluded.phase",
                ("PK_TEST_TRAP", phase),
            )
            conn.commit()
        rows = conn.execute(
            "SELECT COUNT(*) AS cnt, phase FROM trap_monitor_results WHERE ticker = 'PK_TEST_TRAP'"
        ).fetchone()
        assert rows["cnt"] == 1, "Upsert created a duplicate row"
        assert rows["phase"] == "BULL_TRAP_RISK", "Phase was not updated by upsert"
    finally:
        conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'PK_TEST_TRAP'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_seeded_exchange_hours_file_is_the_one_time_engine_reads():
    """The seeder and time_engine must point at the same data/exchange_hours.json."""
    assert Path(db_schema._EXCHANGE_HOURS_PATH).resolve() == Path(time_engine._EXCHANGE_HOURS_PATH).resolve()


@pytest.mark.db
def test_seed_exchange_hours_json_backfills_new_fields_without_overwriting_existing(tmp_path):
    """A pre-existing exchange_hours.json (seeded before quote_delay_minutes was added to
    _DEFAULT_EXCHANGE_HOURS) must gain the new field on the next init_db() run, without
    touching any field/exchange the operator already had on disk."""
    path = tmp_path / "exchange_hours.json"
    stale = {
        "NYSE": {"open": "09:30", "close": "16:00", "tz": "America/New_York", "currency": "USD", "suffixes": []},
        "LSE": {"open": "07:45", "close": "16:30", "tz": "Europe/London", "currency": "GBP", "suffixes": [".L"]},
    }
    path.write_text(json.dumps(stale))

    with patch("db.schema._EXCHANGE_HOURS_PATH", str(path)):
        db_schema._seed_exchange_hours_json()

    result = json.loads(path.read_text())
    assert result["LSE"]["quote_delay_minutes"] == 15
    assert result["LSE"]["open"] == "07:45", "operator-edited field must survive the backfill"
    assert "XETRA" in result, "an exchange added to defaults after the file was first seeded must be backfilled"


@pytest.mark.db
def test_seed_exchange_hours_json_refreshes_time_engine_cache_on_fresh_install(tmp_path):
    """time_engine caches its exchange registry at import time; on a fresh install (no
    exchange_hours.json yet) that import can happen before init_db() ever runs, pinning
    time_engine to its incomplete built-in fallback (NYSE/LSE/XETRA/TSE only) for the rest of
    the process unless _seed_exchange_hours_json() explicitly tells it to reload."""
    path = tmp_path / "exchange_hours.json"
    assert not path.exists()

    with patch("time_engine._EXCHANGE_HOURS_PATH", str(path)):
        time_engine.reload_exchange_registry()
        assert "KRX" not in time_engine.EXCHANGE_HOURS, "precondition: simulating the pre-seed fallback state"

        with patch("db.schema._EXCHANGE_HOURS_PATH", str(path)):
            db_schema._seed_exchange_hours_json()

        assert "KRX" in time_engine.EXCHANGE_HOURS
        assert time_engine.ticker_exchange_from_suffix("005930.KS") == "KRX"

    time_engine.reload_exchange_registry()


@pytest.mark.db
def test_learn_cards_has_required_columns():
    cols = _columns("learn_cards")
    required = {"term_key", "section_id", "level_order", "term_title", "question", "answer", "distractors"}
    assert not (required - cols), f"learn_cards missing columns: {required - cols}"


@pytest.mark.db
def test_learn_term_state_has_required_columns():
    cols = _columns("learn_term_state")
    required = {"term_key", "box", "due_at", "correct_streak", "lapses", "total_reviews", "last_result"}
    assert not (required - cols), f"learn_term_state missing columns: {required - cols}"


@pytest.mark.db
def test_seed_learn_cards_is_populated_and_idempotent():
    from learn import learn_cards_seed
    conn = _conn()
    try:
        count = conn.execute("SELECT COUNT(*) AS n FROM learn_cards").fetchone()["n"]
        assert count == len(learn_cards_seed.CARDS)

        conn.execute(
            "INSERT INTO learn_term_state (term_key, box, total_reviews) VALUES (?, ?, ?)",
            (learn_cards_seed.CARDS[0]["term_key"], 3, 5)
        )
        conn.commit()

        cursor = conn.cursor()
        db_schema._seed_learn_cards(cursor)
        conn.commit()

        count_after = conn.execute("SELECT COUNT(*) AS n FROM learn_cards").fetchone()["n"]
        assert count_after == len(learn_cards_seed.CARDS), "re-seeding must not duplicate rows"

        state = conn.execute(
            "SELECT box FROM learn_term_state WHERE term_key = ?",
            (learn_cards_seed.CARDS[0]["term_key"],)
        ).fetchone()
        assert state["box"] == 3, "re-seeding cards must not wipe existing progress state"
    finally:
        conn.execute("DELETE FROM learn_term_state WHERE term_key = ?", (learn_cards_seed.CARDS[0]["term_key"],))
        conn.commit()


@pytest.mark.db
@pytest.mark.restore_tables("intraday_volume_coverage")
def test_migrate_db_adds_coverage_dispersion_column_and_clears_pooled_ratio_rows():
    conn = _conn()
    try:
        conn.execute("DROP TABLE intraday_volume_coverage")
        conn.execute("CREATE TABLE intraday_volume_coverage (ticker TEXT PRIMARY KEY, coverage REAL, sessions INTEGER NOT NULL, computed_at TEXT NOT NULL)")
        conn.execute("INSERT INTO intraday_volume_coverage VALUES ('MIGCOV', 0.8, 20, '2026-01-01 00:00:00')")
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(intraday_volume_coverage)").fetchall()}
        assert "dispersion" in columns
        assert conn.execute("SELECT COUNT(*) AS n FROM intraday_volume_coverage").fetchone()["n"] == 0
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("mcp_audit_log")
def test_migrate_db_adds_the_mcp_audit_log_client_columns_and_keeps_rows():
    conn = _conn()
    try:
        conn.execute("DROP TABLE mcp_audit_log")
        conn.execute(
            "CREATE TABLE mcp_audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, logged_at TEXT NOT NULL, credential_kind TEXT, key_id INTEGER, "
            "client_address TEXT, mcp_method TEXT, mcp_name TEXT, status INTEGER NOT NULL, duration_ms INTEGER, response_bytes INTEGER)"
        )
        conn.execute("INSERT INTO mcp_audit_log (logged_at, status) VALUES ('2026-01-01 00:00:00', 200)")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        columns = {r["name"]: r["type"] for r in conn.execute("PRAGMA table_info(mcp_audit_log)").fetchall()}
        assert columns["protocol_version"] == "TEXT" and columns["form_elicitation"] == "INTEGER"
        row = conn.execute("SELECT protocol_version, form_elicitation FROM mcp_audit_log").fetchone()
        assert (row["protocol_version"], row["form_elicitation"]) == (None, None)
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("news_articles")
def test_migrate_db_adds_the_news_articles_on_finviz_flag_off_for_old_rows():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE news_articles DROP COLUMN on_finviz")
        conn.execute("INSERT INTO news_articles (article_id, ticker, source_list, headline, published_at, fetched_at) VALUES ('zzmig-1', 'ZZMIG', 'portfolio', 'H', 1, 1)")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(news_articles)").fetchall()}
        assert columns["on_finviz"]["type"] == "INTEGER" and columns["on_finviz"]["notnull"] == 1 and columns["on_finviz"]["dflt_value"] == "0"
        assert conn.execute("SELECT on_finviz FROM news_articles WHERE article_id = 'zzmig-1'").fetchone()["on_finviz"] == 0
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("gfetcher_publishers")
def test_migrate_db_adds_an_empty_recent_window_to_old_publisher_rows():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE gfetcher_publishers DROP COLUMN recent")
        conn.execute("INSERT INTO gfetcher_publishers (domain, policy, source, updated_at) VALUES ('zzmig.example', 'allow', 'auto', 'x')")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        assert conn.execute("SELECT recent FROM gfetcher_publishers WHERE domain = 'zzmig.example'").fetchone()["recent"] == ""
    finally:
        conn.close()


@pytest.mark.db
def test_a_fresh_news_articles_table_has_the_on_finviz_flag_off_by_default():
    conn = _conn()
    try:
        columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(news_articles)").fetchall()}
        assert columns["on_finviz"]["notnull"] == 1 and columns["on_finviz"]["dflt_value"] == "0"
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("freetrade_listings")
def test_migrate_db_renames_the_old_freetrade_listings_table_and_keeps_rows():
    conn = _conn()
    try:
        conn.execute("DROP TABLE freetrade_listings")
        conn.execute(
            "CREATE TABLE freetrade_eu_listings (country TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', ticker TEXT, isin TEXT, "
            "venue_mic TEXT, currency TEXT, company_name TEXT, reason TEXT, checked_at TEXT, page_missing_at TEXT, PRIMARY KEY (country, symbol))"
        )
        conn.execute("INSERT INTO freetrade_eu_listings (country, symbol, status, ticker) VALUES ('FI', 'ZZMIGh', 'manual', 'ZZMIG.HE')")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert "freetrade_listings" in tables and "freetrade_eu_listings" not in tables
        row = conn.execute("SELECT status, ticker FROM freetrade_listings WHERE symbol = 'ZZMIGh'").fetchone()
        assert (row["status"], row["ticker"]) == ("manual", "ZZMIG.HE")
    finally:
        conn.close()


def test_migrate_db_copies_head_shoulders_results_into_pattern_detection_results():
    conn = _conn()
    try:
        conn.execute("DELETE FROM head_shoulders_results WHERE ticker = 'MIGTST1'")
        conn.execute("DELETE FROM pattern_detection_results WHERE ticker = 'MIGTST1'")
        conn.execute(
            """INSERT INTO head_shoulders_results
               (ticker, pattern_type, phase, l_shoulder_date, l_shoulder_price, l_armpit_date, l_armpit_price,
                head_date, head_price, r_armpit_date, r_armpit_price, r_shoulder_date, r_shoulder_price,
                neck_slope, breakout_date, breakout_price, measured_target, volume_confirms, rsi_divergence,
                pattern_r2, prior_trend_pct, scan_ts)
               VALUES ('MIGTST1', 'regular', 'CONFIRMED', '2026-01-01', 110.0, '2026-01-10', 95.0,
                       '2026-01-20', 120.0, '2026-01-30', 96.0, '2026-02-05', 108.0,
                       0.04, '2026-02-10', 90.0, 74.0, 1, 1, 0.85, 12.0, '2026-02-10 22:20:00')""",
        )
        conn.commit()

        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        conn.commit()

        row = conn.execute(
            "SELECT * FROM pattern_detection_results WHERE ticker = 'MIGTST1' AND pattern_family = 'head_shoulders'"
        ).fetchone()
        assert row is not None
        assert row["phase"] == "CONFIRMED"
        points = json.loads(row["points_json"])
        assert len(points) == 5
        assert points[2]["label"] == "Head"
        assert points[2]["price"] == 120.0

        # Re-running migrate_db must not duplicate the row.
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM pattern_detection_results WHERE ticker = 'MIGTST1' AND pattern_family = 'head_shoulders'"
        ).fetchone()["n"]
        assert count == 1
    finally:
        conn.execute("DELETE FROM head_shoulders_results WHERE ticker = 'MIGTST1'")
        conn.execute("DELETE FROM pattern_detection_results WHERE ticker = 'MIGTST1'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_clears_unknown_earnings_dates_and_keeps_real_ones():
    today = datetime.now(timezone.utc).date()
    past, upcoming = (today - timedelta(days=90)).isoformat(), (today + timedelta(days=20)).isoformat()
    conn = _conn()
    try:
        for ticker, value in (("ZZERNM1", "Unknown"), ("ZZERNM2", past), ("ZZERNM3", upcoming), ("ZZERNM4", None)):
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, next_earnings_date) VALUES (?, ?)", (ticker, value))
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
        stored = {r["ticker"]: r["next_earnings_date"] for r in conn.execute("SELECT ticker, next_earnings_date FROM stock_signals WHERE ticker LIKE 'ZZERNM%'")}
        assert stored == {"ZZERNM1": None, "ZZERNM2": past, "ZZERNM3": upcoming, "ZZERNM4": None}
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker LIKE 'ZZERNM%'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_converts_epoch_ex_dividend_dates_to_iso_and_leaves_the_rest():
    conn = _conn()
    tickers = ("ZZEXD1", "ZZEXD2", "ZZEXD3", "ZZEXD4", "ZZEXD5")
    try:
        for ticker, value in zip(tickers, ("1788220800", "1788220800.0", "2026-09-01", "Unknown", None)):
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, ex_dividend_date) VALUES (?, ?)", (ticker, value))
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, ex_dividend_date) VALUES ('ZZEXD6', 1788220800)")
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
        stored = {r["ticker"]: r["ex_dividend_date"] for r in conn.execute("SELECT ticker, ex_dividend_date FROM stock_signals WHERE ticker LIKE 'ZZEXD%'")}
        assert stored == {
            "ZZEXD1": "2026-09-01", "ZZEXD2": "2026-09-01", "ZZEXD3": "2026-09-01",
            "ZZEXD4": "Unknown", "ZZEXD5": None, "ZZEXD6": "2026-09-01",
        }
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker LIKE 'ZZEXD%'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_clears_stale_ex_dividend_dates_only_for_tickers_without_a_dividend_yield():
    from datetime import date, timedelta
    today = date.today()
    old, recent, future = ((today + timedelta(days=d)).isoformat() for d in (-2000, -30, 30))
    rows = {
        "ZZSXD1": (old, 0), "ZZSXD2": (old, None), "ZZSXD3": (old, 2.1),
        "ZZSXD4": (recent, 0), "ZZSXD5": (future, 0), "ZZSXD6": ("Unknown", 0),
    }
    conn = _conn()
    try:
        for ticker, (value, dividend_yield) in rows.items():
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, ex_dividend_date, dividend_yield) VALUES (?, ?, ?)", (ticker, value, dividend_yield))
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
        stored = {r["ticker"]: r["ex_dividend_date"] for r in conn.execute("SELECT ticker, ex_dividend_date FROM stock_signals WHERE ticker LIKE 'ZZSXD%'")}
        assert stored == {
            "ZZSXD1": None, "ZZSXD2": None, "ZZSXD3": old,
            "ZZSXD4": recent, "ZZSXD5": future, "ZZSXD6": "Unknown",
        }
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker LIKE 'ZZSXD%'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_sets_the_gilt_registry_exchange_to_lse_only_when_null():
    conn = _conn()
    try:
        assert conn.execute("SELECT exchange FROM market_ticker_registry WHERE ticker = 'UK10YG'").fetchone()["exchange"] == "LSE"
        cursor = conn.cursor()
        conn.execute("UPDATE market_ticker_registry SET exchange = NULL WHERE ticker = 'UK10YG'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT exchange FROM market_ticker_registry WHERE ticker = 'UK10YG'").fetchone()["exchange"] == "LSE"

        conn.execute("UPDATE market_ticker_registry SET exchange = 'XETRA' WHERE ticker = 'UK10YG'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT exchange FROM market_ticker_registry WHERE ticker = 'UK10YG'").fetchone()["exchange"] == "XETRA"
    finally:
        conn.execute("UPDATE market_ticker_registry SET exchange = 'LSE' WHERE ticker = 'UK10YG'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_strategy_backtest_runs_table_exists_with_expected_columns():
    conn = _conn()
    try:
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(strategy_backtest_runs)").fetchall()}
        assert {"id", "state", "created_at", "finished_at", "config_json", "basket_json", "inputs_json",
                "summary_json", "decisions_json", "error"} <= set(cols)
        assert cols["id"]["pk"] == 1
        assert cols["config_json"]["notnull"] == 1 and cols["basket_json"]["notnull"] == 1
    finally:
        conn.close()


@pytest.mark.db
def test_stamp_duty_answers_hold_one_row_per_ticker():
    conn = _conn()
    try:
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(stamp_duty_answers)").fetchall()}
        assert set(cols) == {"ticker", "charged", "answered_at"}
        assert cols["ticker"]["pk"] == 1 and cols["charged"]["notnull"] == 1
    finally:
        conn.close()


@pytest.mark.db
def test_stable_shortlist_tables_exist_with_unique_snapshot_identity():
    conn = _conn()
    try:
        snapshot_cols = {r["name"] for r in conn.execute("PRAGMA table_info(stable_shortlist_snapshots)").fetchall()}
        assert {"signal_type", "scope", "cycle_key", "decision_ts", "config_json", "signal_version",
                "signal_as_of", "candidate_count", "member_count"} <= snapshot_cols
        member_cols = {r["name"] for r in conn.execute("PRAGMA table_info(stable_shortlist_members)").fetchall()}
        assert {"snapshot_id", "ticker", "sector", "signal_date", "signal_value", "reference_close", "price_q10",
                "price_q90", "rank", "prev_rank", "eligible", "ineligible_reason", "selected", "reason",
                "cycles_held", "target_date", "actual_price", "actual_date", "forward_return_pct",
                "direction_correct", "within_band_correct"} <= member_cols
        conn.execute("DELETE FROM stable_shortlist_snapshots WHERE cycle_key = 'TEST-W01'")
        insert = """INSERT INTO stable_shortlist_snapshots
                    (signal_type, scope, cycle_key, decision_ts, config_json, candidate_count, member_count)
                    VALUES ('ml_upside', 'portfolio', 'TEST-W01', '2026-01-01 00:00:00', '{}', 0, 0)"""
        conn.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert)
    finally:
        conn.rollback()
        conn.execute("DELETE FROM stable_shortlist_snapshots WHERE cycle_key = 'TEST-W01'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_adds_scope_column_to_predicted_movers_history():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE predicted_movers_history DROP COLUMN scope")
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(predicted_movers_history)").fetchall()}
        assert "scope" in cols
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "predicted_movers_history", "price_band_accuracy")
def test_migrate_db_adds_the_median_and_plain_range_columns_without_losing_rows():
    added = {
        "quant_signals": ["price_q50"],
        "predicted_movers_history": ["price_q50", "hist_vol_20"],
        "price_band_accuracy": ["plain_inside", "plain_below", "plain_above", "plain_pinball_loss", "q50_error",
                                "no_change_error", "usual_return_error", "q50_vs_no_change_se", "q50_vs_usual_return_se"],
    }
    conn = _conn()
    try:
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price, price_q10) VALUES ('ZZMIGQ', '2099-01-01', 10.0, 9.0)")
        conn.execute("INSERT INTO predicted_movers_history (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q90, "
                     "target_date) VALUES ('ZZMIGQ', '2099-01-01', '2099-01-01 00:00:00', 10.0, 9.0, 11.0, '2099-01-15')")
        conn.execute("INSERT INTO price_band_accuracy (trained_at, exchange, market_days, first_date, last_date, dates, rows, inside, "
                     "below_q10, above_q90, pinball_loss) VALUES ('2099-01-01', 'ZZMIG', 'all', 'a', 'b', 1, 2, 0.8, 0.1, 0.1, 0.02)")
        for table, columns in added.items():
            for column in columns:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.commit()

        def state():
            return {table: ([r["name"] for r in conn.execute(f"PRAGMA table_info({table})")],
                            [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]) for table in added}

        old = state()
        db_schema.migrate_db(conn, conn.cursor())
        conn.commit()
        migrated = state()
        for table, columns in added.items():
            assert set(columns) <= set(migrated[table][0]), table
            assert len(migrated[table][1]) == len(old[table][1]), table
        row = conn.execute("SELECT close_price, price_q10, price_q50 FROM quant_signals WHERE ticker = 'ZZMIGQ'").fetchone()
        assert tuple(row) == (10.0, 9.0, None)
        row = conn.execute("SELECT price_q90, price_q50, hist_vol_20 FROM predicted_movers_history WHERE ticker = 'ZZMIGQ'").fetchone()
        assert tuple(row) == (11.0, None, None)
        row = conn.execute("SELECT inside, plain_inside FROM price_band_accuracy WHERE exchange = 'ZZMIG'").fetchone()
        assert tuple(row) == (0.8, None)

        db_schema.migrate_db(conn, conn.cursor())
        conn.commit()
        assert state() == migrated
    finally:
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_drops_ticker_metadata_table_and_adds_stock_signals_market_cap():
    conn = _conn()
    try:
        conn.execute("CREATE TABLE ticker_metadata (ticker TEXT PRIMARY KEY, sector TEXT, beta REAL)")
        conn.execute("INSERT INTO ticker_metadata VALUES ('MIGMCAP', 'Tech', 1.1)")
        conn.execute("ALTER TABLE stock_signals DROP COLUMN market_cap")
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'ticker_metadata'").fetchone() is None
        assert "market_cap" in {r["name"] for r in conn.execute("PRAGMA table_info(stock_signals)").fetchall()}
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("macro_calendar")
def test_migrate_db_drops_the_removed_model_columns_and_keeps_the_events():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE macro_calendar ADD COLUMN ai_volatility_warning REAL DEFAULT 0.0")
        conn.execute("ALTER TABLE macro_calendar ADD COLUMN ai_consensus_miss_prob REAL")
        conn.execute("INSERT INTO macro_calendar (event_id, event_date, event_name, actual_val) VALUES ('ZZMIGCOL', '2099-01-01 12:00:00', 'ZZ', 2.5)")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        assert not {"ai_volatility_warning", "ai_consensus_miss_prob"} & _columns("macro_calendar")
        assert tuple(conn.execute("SELECT event_name, actual_val FROM macro_calendar WHERE event_id = 'ZZMIGCOL'").fetchone()) == ("ZZ", 2.5)
    finally:
        conn.close()


@pytest.mark.db
def test_migrate_db_clears_usd_first_print_actuals_once_and_leaves_other_rows():
    rows = [
        ("ZZMIGACT1", "USD", "CPI m/m", 0.3), ("ZZMIGACT2", "USD", "Core CPI y/y", 3.1),
        ("ZZMIGACT3", "USD", "Non-Farm Employment Change", 65000.0), ("ZZMIGACT4", "USD", "Average Hourly Earnings m/m", 0.4),
        ("ZZMIGACT5", "USD", "Unemployment Rate", 4.2), ("ZZMIGACT6", "USD", "Federal Funds Rate", 4.0),
        ("ZZMIGACT7", "GBP", "CPI y/y", 3.6), ("ZZMIGACT8", "USD", "PPI m/m", 0.2),
    ]
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'macro_calendar_usd_actuals_first_print'")
        conn.executemany(
            "INSERT OR REPLACE INTO macro_calendar (event_id, event_date, currency, event_name, actual_val) VALUES (?, '2099-01-01 12:00:00', ?, ?, ?)",
            rows,
        )
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        stored = {r["event_id"]: r["actual_val"] for r in conn.execute("SELECT event_id, actual_val FROM macro_calendar WHERE event_id LIKE 'ZZMIGACT%'")}
        assert stored == {"ZZMIGACT1": None, "ZZMIGACT2": None, "ZZMIGACT3": None, "ZZMIGACT4": None, "ZZMIGACT5": None,
                          "ZZMIGACT6": 4.0, "ZZMIGACT7": 3.6, "ZZMIGACT8": 0.2}
        conn.execute("UPDATE macro_calendar SET actual_val = 0.9 WHERE event_id = 'ZZMIGACT1'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT actual_val FROM macro_calendar WHERE event_id = 'ZZMIGACT1'").fetchone()[0] == 0.9
    finally:
        conn.execute("DELETE FROM macro_calendar WHERE event_id LIKE 'ZZMIGACT%'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_clears_revised_uk_and_us_gdp_and_claimant_actuals_once_and_leaves_other_rows():
    rows = [
        ("ZZMIGREV1", "GBP", "GDP m/m", 0.2), ("ZZMIGREV2", "GBP", "Claimant Count Change", 12000.0),
        ("ZZMIGREV3", "USD", "Advance GDP q/q", 2.1), ("ZZMIGREV4", "USD", "Prelim GDP q/q", 2.2), ("ZZMIGREV5", "USD", "Final GDP q/q", 2.3),
        ("ZZMIGREV6", "GBP", "CPI y/y", 3.6), ("ZZMIGREV7", "USD", "CPI y/y", 3.1),
    ]
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'macro_calendar_revised_actuals_cleared'")
        conn.executemany(
            "INSERT OR REPLACE INTO macro_calendar (event_id, event_date, currency, event_name, actual_val) VALUES (?, '2099-01-01 12:00:00', ?, ?, ?)",
            rows,
        )
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        stored = {r["event_id"]: r["actual_val"] for r in conn.execute("SELECT event_id, actual_val FROM macro_calendar WHERE event_id LIKE 'ZZMIGREV%'")}
        assert stored == {"ZZMIGREV1": None, "ZZMIGREV2": None, "ZZMIGREV3": None, "ZZMIGREV4": None, "ZZMIGREV5": None, "ZZMIGREV6": 3.6, "ZZMIGREV7": 3.1}
        conn.execute("UPDATE macro_calendar SET actual_val = 0.4 WHERE event_id = 'ZZMIGREV1'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT actual_val FROM macro_calendar WHERE event_id = 'ZZMIGREV1'").fetchone()[0] == 0.4
    finally:
        conn.execute("DELETE FROM macro_calendar WHERE event_id LIKE 'ZZMIGREV%'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_removes_future_macro_indicator_rows_and_keeps_today():
    today = time_engine.now_local().date()
    dates = {"past": today - timedelta(days=3), "today": today, "future": today + timedelta(days=4)}
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'macro_indicators_future_rows_removed'")
        conn.executemany("INSERT OR REPLACE INTO macro_indicators (date, us_m2) VALUES (?, 1.0)", [(d.isoformat(),) for d in dates.values()])
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        kept = {r["date"] for r in conn.execute("SELECT date FROM macro_indicators WHERE date IN (?, ?, ?)", tuple(d.isoformat() for d in dates.values()))}
        assert kept == {dates["past"].isoformat(), dates["today"].isoformat()}
    finally:
        conn.execute("DELETE FROM macro_indicators WHERE date IN (?, ?, ?)", tuple(d.isoformat() for d in dates.values()))
        conn.commit()
        conn.close()


@pytest.mark.db
def test_profile_empty_strikes_has_history_strike_columns():
    assert {"strikes", "last_empty_at", "history_strikes", "last_history_empty_at"} <= _columns("profile_empty_strikes")


@pytest.mark.db
def test_migrate_db_adds_history_strike_columns_and_keeps_existing_rows():
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO profile_empty_strikes (ticker, strikes, last_empty_at) VALUES ('MIGSTRIKE', 2, '2026-01-01 00:00:00')")
        conn.execute("ALTER TABLE profile_empty_strikes DROP COLUMN history_strikes")
        conn.execute("ALTER TABLE profile_empty_strikes DROP COLUMN last_history_empty_at")
        conn.commit()
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        assert {"history_strikes", "last_history_empty_at"} <= {r["name"] for r in conn.execute("PRAGMA table_info(profile_empty_strikes)").fetchall()}
        row = conn.execute("SELECT strikes, history_strikes, last_history_empty_at FROM profile_empty_strikes WHERE ticker = 'MIGSTRIKE'").fetchone()
        assert (row["strikes"], row["history_strikes"], row["last_history_empty_at"]) == (2, 0, None)
    finally:
        conn.execute("DELETE FROM profile_empty_strikes WHERE ticker = 'MIGSTRIKE'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_account_transactions_has_account_date_index():
    """get_transactions() filters on account_id and orders by txn_date — must be indexed, not a table scan."""
    conn = _conn()
    try:
        rows = conn.execute("PRAGMA index_list(account_transactions)").fetchall()
        index_names = {r["name"] for r in rows}
        assert "idx_account_transactions_account_date" in index_names

        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        conn.commit()
        rows = conn.execute("PRAGMA index_list(account_transactions)").fetchall()
        assert sum(1 for r in rows if r["name"] == "idx_account_transactions_account_date") == 1
    finally:
        conn.close()


@pytest.mark.db
def test_migrate_db_deletes_exchange_test_symbol_history_and_fundamentals_files_and_keeps_real_ones(tmp_path, monkeypatch):
    """The quant scan re-seeds stock_signals from any stored history file, so the rows alone do not stay removed."""
    history, fundamentals = tmp_path / "historical", tmp_path / "fundamentals"
    history.mkdir()
    fundamentals.mkdir()
    for path in (history / "ATEST.parquet", history / "CTEST-E.parquet", history / "ZZLR13KEEP.parquet",
                 fundamentals / "MTEST.json", fundamentals / "ZZLR13KEEP.json"):
        path.write_bytes(b"x")
    monkeypatch.setattr(db_schema, "HISTORICAL_DIR", history)
    monkeypatch.setattr(db_schema, "FUNDAMENTALS_DIR", fundamentals)

    conn = _conn()
    try:
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)
    finally:
        conn.close()

    assert sorted(p.name for p in history.iterdir()) == ["ZZLR13KEEP.parquet"]
    assert sorted(p.name for p in fundamentals.iterdir()) == ["ZZLR13KEEP.json"]


@pytest.mark.db
def test_migrate_db_removes_exchange_test_symbols_from_the_universe_tables_and_keeps_real_tickers():
    tables = ("market_universe", "stock_signals", "asset_profiles")
    conn = _conn()
    try:
        cursor = conn.cursor()
        for table in tables:
            for ticker in ("ATEST", "CTEST-E", "ZZLR13KEEP"):
                conn.execute(f"INSERT OR REPLACE INTO {table} (ticker) VALUES (?)", (ticker,))
        conn.commit()

        db_schema.migrate_db(conn, cursor)
        db_schema.migrate_db(conn, cursor)

        for table in tables:
            left = {r["ticker"] for r in conn.execute(f"SELECT ticker FROM {table} WHERE ticker IN ('ATEST', 'CTEST-E', 'ZZLR13KEEP')")}
            assert left == {"ZZLR13KEEP"}, table
    finally:
        for table in tables:
            conn.execute(f"DELETE FROM {table} WHERE ticker IN ('ATEST', 'CTEST-E', 'ZZLR13KEEP')")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_migrate_db_drops_the_retired_yahoo_peg_column_and_keeps_the_other_data():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE stock_signals ADD COLUMN peg_ratio REAL")
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, peg_ratio, peter_lynch_peg) VALUES ('ZZPEGDROP', 62.54, 0.9)")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        columns = [r[1] for r in conn.execute("PRAGMA table_info(stock_signals)")]
        assert "peg_ratio" not in columns
        assert conn.execute("SELECT peter_lynch_peg FROM stock_signals WHERE ticker = 'ZZPEGDROP'").fetchone()[0] == 0.9
        db_schema.migrate_db(conn, conn.cursor())
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZPEGDROP'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_holding_price_limits_reset_columns_exist_and_default_to_one():
    conn = _conn()
    try:
        db_schema.migrate_db(conn, conn.cursor())
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(holding_price_limits)")}
        for column in ("low_reset_on_reach", "high_reset_on_reach"):
            assert info[column][2] == "INTEGER" and info[column][3] == 1 and info[column][4] == "1"
    finally:
        conn.close()


@pytest.mark.db
def test_migrate_db_replaces_the_bubble_radar_yahoo_peg_with_an_empty_peter_lynch_peg():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE bubble_radar_metrics DROP COLUMN peter_lynch_peg")
        conn.execute("ALTER TABLE bubble_radar_metrics ADD COLUMN peg_ratio REAL")
        conn.execute("INSERT OR REPLACE INTO bubble_radar_metrics (ticker, scan_date, bubble_score, peg_ratio) VALUES ('ZZPEGBUB', '2026-01-01', 40.0, 3.1)")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        columns = [r[1] for r in conn.execute("PRAGMA table_info(bubble_radar_metrics)")]
        assert "peg_ratio" not in columns and "peter_lynch_peg" in columns
        row = conn.execute("SELECT bubble_score, peter_lynch_peg FROM bubble_radar_metrics WHERE ticker = 'ZZPEGBUB'").fetchone()
        assert (row[0], row[1]) == (40.0, None)
    finally:
        conn.execute("DELETE FROM bubble_radar_metrics WHERE ticker = 'ZZPEGBUB'")
        conn.commit()
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("asset_profiles", "stock_signals")
def test_migrate_db_nulls_profile_placeholders_and_ticker_names_idempotently():
    conn = _conn()
    try:
        cursor = conn.cursor()
        conn.execute(
            "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, sector, industry, country, exchange, quote_type) "
            "VALUES ('ZZPH1.L', 'zzph1.l', 'Unclassified', 'Unclassified', 'Unknown', 'Unknown', 'MUTUALFUND')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, sector, country) VALUES ('ZZPH2', 'Real Co', 'Energy', 'UK')"
        )
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name) VALUES ('ZZPH1.L', 'ZZPH1.L')")
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name) VALUES ('ZZPH2', 'Real Co')")
        conn.commit()
        for _ in range(2):
            db_schema.migrate_db(conn, cursor)
            fund = conn.execute("SELECT * FROM asset_profiles WHERE ticker = 'ZZPH1.L'").fetchone()
            assert fund["company_name"] is None and fund["sector"] is None and fund["industry"] is None
            assert fund["country"] is None and fund["exchange"] is None and fund["quote_type"] == "MUTUALFUND"
            kept = conn.execute("SELECT company_name, sector, country FROM asset_profiles WHERE ticker = 'ZZPH2'").fetchone()
            assert (kept["company_name"], kept["sector"], kept["country"]) == ("Real Co", "Energy", "UK")
            names = {r["ticker"]: r["company_name"] for r in conn.execute("SELECT ticker, company_name FROM stock_signals WHERE ticker LIKE 'ZZPH%'")}
            assert names == {"ZZPH1.L": None, "ZZPH2": "Real Co"}
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("asset_profiles", "data_migrations")
def test_migrate_db_requeues_nameless_profiles_once_and_nulls_empty_sectors():
    conn = _conn()
    try:
        cursor = conn.cursor()
        conn.execute("DELETE FROM data_migrations WHERE name = 'asset_profiles_nameless_requeued'")
        conn.execute(
            "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, sector, industry, last_verified_date) "
            "VALUES ('ZZRQ1.L', NULL, NULL, NULL, '2026-09-27 04:00:03')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, sector, industry, last_verified_date) "
            "VALUES ('ZZRQ2', 'Real Co', '', ' ', '2026-10-03 04:00:00')"
        )
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        fund = conn.execute("SELECT last_verified_date FROM asset_profiles WHERE ticker = 'ZZRQ1.L'").fetchone()
        assert fund["last_verified_date"] is None
        named = conn.execute("SELECT sector, industry, last_verified_date FROM asset_profiles WHERE ticker = 'ZZRQ2'").fetchone()
        assert (named["sector"], named["industry"], named["last_verified_date"]) == (None, None, "2026-10-03 04:00:00")

        conn.execute("UPDATE asset_profiles SET last_verified_date = '2026-12-10 05:00:00' WHERE ticker = 'ZZRQ1.L'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        fund = conn.execute("SELECT last_verified_date FROM asset_profiles WHERE ticker = 'ZZRQ1.L'").fetchone()
        assert fund["last_verified_date"] == "2026-12-10 05:00:00"
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("gfetcher_ticker_state", "data_migrations")
def test_migrate_db_resets_gfetcher_empty_streaks_once():
    conn = _conn()
    try:
        cursor = conn.cursor()
        conn.execute("DELETE FROM data_migrations WHERE name = 'gfetcher_empty_streak_reset'")
        conn.execute("INSERT OR REPLACE INTO gfetcher_ticker_state (ticker, scope, last_fetched_at, last_article_count, empty_streak) "
                     "VALUES ('ZZGF1', 'portfolio', '2026-12-10 05:00:00', 0, 2)")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT empty_streak FROM gfetcher_ticker_state WHERE ticker = 'ZZGF1'").fetchone()[0] == 0
        conn.execute("UPDATE gfetcher_ticker_state SET empty_streak = 2 WHERE ticker = 'ZZGF1'")
        conn.commit()
        db_schema.migrate_db(conn, cursor)
        assert conn.execute("SELECT empty_streak FROM gfetcher_ticker_state WHERE ticker = 'ZZGF1'").fetchone()[0] == 2
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("asset_profiles", "stock_signals")
def test_migrate_db_nulls_sector_country_fund_pe_and_summary_placeholders_idempotently():
    conn = _conn()
    try:
        cursor = conn.cursor()
        rows = (
            ("ZZSPH1", "Unclassified", "Unknown", "EQUITY", 15.0),
            ("ZZSPH2", "Unknown", "Unclassified", "EQUITY", 15.0),
            ("ZZSPH3", "Fund", "UK", "ETF", 20.0),
            ("ZZSPH4", "Fund", "UK", "MUTUALFUND", 21.0),
            ("ZZSPH5", "Technology", "US", "EQUITY", 18.0),
        )
        for ticker, sector, country, quote_type, pe in rows:
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, sector, country, quote_type, trailing_pe) VALUES (?, ?, ?, ?, ?)",
                (ticker, sector, country, quote_type, pe),
            )
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, business_summary) VALUES ('ZZSPH1', 'No business summary available.')")
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, business_summary) VALUES ('ZZSPH5', 'Makes software.')")
        conn.commit()
        for _ in range(2):
            db_schema.migrate_db(conn, cursor)
            got = {r["ticker"]: (r["sector"], r["country"], r["trailing_pe"]) for r in conn.execute(
                "SELECT ticker, sector, country, trailing_pe FROM stock_signals WHERE ticker LIKE 'ZZSPH%'")}
            assert got == {
                "ZZSPH1": (None, None, 15.0),
                "ZZSPH2": (None, None, 15.0),
                "ZZSPH3": ("Fund", "UK", None),
                "ZZSPH4": ("Fund", "UK", None),
                "ZZSPH5": ("Technology", "US", 18.0),
            }
            summaries = {r["ticker"]: r["business_summary"] for r in conn.execute(
                "SELECT ticker, business_summary FROM asset_profiles WHERE ticker IN ('ZZSPH1', 'ZZSPH5')")}
            assert summaries == {"ZZSPH1": None, "ZZSPH5": "Makes software."}
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "score_history", "data_migrations")
def test_migrate_db_rebuilds_quant_signal_scores_from_score_history_once():
    ticker = "ZZQSMIG"
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'quant_signals_scores_from_score_history'")
        conn.executemany(
            "INSERT INTO quant_signals (ticker, date, composite_score, overall_signal) VALUES (?, ?, ?, ?)",
            [(ticker, "2031-05-01", 10, "NEUTRAL"),
             (ticker, "2031-05-02", 20, "BULLISH / HOLD"),
             (ticker, "2031-05-03", None, None),
             (ticker, "2031-05-04", 55, "STRONG BUY"),
             (ticker, "2031-05-05", 30, "NEUTRAL")],
        )
        conn.executemany(
            "INSERT INTO score_history (ticker, date, score, signal) VALUES (?, ?, ?, ?)",
            [(ticker, "2031-05-02", 11, "NEUTRAL"), (ticker, "2031-05-03", 20, "BULLISH / HOLD"), (ticker, "2031-05-05", 30, "NEUTRAL")],
        )
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())

        def scores():
            return {r["date"]: (r["composite_score"], r["overall_signal"]) for r in conn.execute(
                "SELECT date, composite_score, overall_signal FROM quant_signals WHERE ticker = ?", (ticker,))}

        assert scores() == {
            "2031-05-01": (None, None),
            "2031-05-02": (11, "NEUTRAL"),
            "2031-05-03": (20, "BULLISH / HOLD"),
            "2031-05-04": (None, None),
            "2031-05-05": (30, "NEUTRAL"),
        }
        assert conn.execute("SELECT 1 FROM data_migrations WHERE name = 'quant_signals_scores_from_score_history'").fetchone()

        conn.execute("UPDATE quant_signals SET composite_score = 99 WHERE ticker = ? AND date = '2031-05-01'", (ticker,))
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        assert scores()["2031-05-01"] == (99, None)
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (ticker,))
        conn.execute("DELETE FROM score_history WHERE ticker = ?", (ticker,))
        conn.commit()
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("market_pulse_cache", "data_migrations")
def test_migrate_db_clears_unstamped_pulse_market_state_once():
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'market_pulse_unstamped_market_state_cleared'")
        conn.executemany(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, market_state, market_state_updated_at) VALUES (?, ?, ?)",
            [("ZZPULSE1", "REGULAR", None), ("ZZPULSE2", "REGULAR", 1_700_000_000.0), ("ZZPULSE3", None, None)],
        )
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())

        def states():
            return {r["ticker"]: (r["market_state"], r["market_state_updated_at"]) for r in conn.execute(
                "SELECT ticker, market_state, market_state_updated_at FROM market_pulse_cache WHERE ticker LIKE 'ZZPULSE%'")}

        assert states() == {"ZZPULSE1": (None, None), "ZZPULSE2": ("REGULAR", 1_700_000_000.0), "ZZPULSE3": (None, None)}
        assert conn.execute("SELECT 1 FROM data_migrations WHERE name = 'market_pulse_unstamped_market_state_cleared'").fetchone()

        conn.execute("UPDATE market_pulse_cache SET market_state = 'PRE' WHERE ticker = 'ZZPULSE1'")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        assert states()["ZZPULSE1"] == ("PRE", None)
    finally:
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker LIKE 'ZZPULSE%'")
        conn.commit()
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("insider_transactions", "data_migrations")
def test_migrate_db_renames_yahoo_bought_and_sold_and_merges_a_trade_already_stored_as_buy():
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'insider_yahoo_bought_sold_types'")
        conn.execute("DELETE FROM insider_transactions")
        conn.executemany(
            "INSERT INTO insider_transactions (ticker, source, trade_date, insider, txn_type, shares, first_seen_at) VALUES ('ZZ.L', ?, '2026-12-01', ?, ?, 10, '2026-12-02 00:00:00')",
            [("yahoo", "A", "Bought"), ("yahoo", "A", "Buy"), ("yahoo", "B", "Sold"), ("yahoo", "C", "Increase"), ("finviz", "D", "Bought")],
        )
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        rows = [tuple(r) for r in conn.execute("SELECT insider, txn_type FROM insider_transactions ORDER BY insider")]
        assert rows == [("A", "Buy"), ("B", "Sale"), ("C", "Increase"), ("D", "Bought")]
    finally:
        conn.close()


_MOMENTUM_MIGRATION = "momentum_12_1_and_band_horizon"


def _seed_old_momentum(conn):
    conn.execute("DELETE FROM data_migrations WHERE name = ?", (_MOMENTUM_MIGRATION,))
    # Closes 100, 200, 100 at T-252, T-21 and T: the old formula stored 0.0 - (-0.5) = 0.5, 12-1 momentum is +100%.
    conn.executemany(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, mom_1m, mom_12m_skip1m, price_q10, price_q90, quantile_scored_at) "
        "VALUES (?, '2026-01-05', 100.0, ?, ?, 90.0, 110.0, '2026-01-06 01:40:00')",
        [("ZZMOM1", -0.5, 0.5), ("ZZMOM2", -1.2, 0.3), ("ZZMOM3", 0.01, -20.0), ("ZZMOM4", 0.1, None)],
    )
    conn.commit()


def _momentum(conn):
    return {r["ticker"]: r["mom_12m_skip1m"] for r in conn.execute("SELECT ticker, mom_12m_skip1m FROM quant_signals WHERE ticker LIKE 'ZZMOM%'")}


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "data_migrations")
def test_momentum_history_is_corrected_once_and_impossible_values_are_cleared():
    conn = _conn()
    try:
        _seed_old_momentum(conn)
        cursor = conn.cursor()
        db_schema.migrate_db(conn, cursor)
        corrected = _momentum(conn)
        assert corrected == {"ZZMOM1": pytest.approx(1.0), "ZZMOM2": None, "ZZMOM3": None, "ZZMOM4": None}
        assert conn.execute(
            "SELECT COUNT(*) FROM quant_signals WHERE ticker LIKE 'ZZMOM%' AND (price_q10 IS NOT NULL OR price_q90 IS NOT NULL OR quantile_scored_at IS NOT NULL)"
        ).fetchone()[0] == 0
        db_schema.migrate_db(conn, cursor)
        assert _momentum(conn) == corrected
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "data_migrations")
def test_failed_momentum_correction_changes_nothing_and_stops_the_start(monkeypatch):
    class FailingCursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def execute(self, sql, *args):
            if _MOMENTUM_MIGRATION in sql and sql.startswith("INSERT"):
                raise sqlite3.OperationalError("disk I/O error")
            return self._cursor.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    conn = _conn()
    try:
        _seed_old_momentum(conn)
        before = _momentum(conn)
        with pytest.raises(db_schema.StartupMigrationError):
            db_schema._correct_momentum_history(conn, FailingCursor(conn.cursor()))
        assert _momentum(conn) == before
        assert conn.execute("SELECT 1 FROM data_migrations WHERE name = ?", (_MOMENTUM_MIGRATION,)).fetchone() is None
    finally:
        conn.close()

    def failing(*_args):
        raise db_schema.StartupMigrationError("failed")

    monkeypatch.setattr(db_schema, "_correct_momentum_history", failing)
    with pytest.raises(db_schema.StartupMigrationError):
        db_schema.init_db()


@pytest.mark.db
@pytest.mark.restore_tables("data_migrations")
@pytest.mark.parametrize("corrected", [True, False])
def test_an_earlier_schema_failure_stops_the_start_only_while_the_momentum_history_is_uncorrected(monkeypatch, corrected):
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (_MOMENTUM_MIGRATION,))
        if corrected:
            conn.execute("INSERT INTO data_migrations (name) VALUES (?)", (_MOMENTUM_MIGRATION,))
        conn.commit()
    finally:
        conn.close()

    def failing(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db_schema, "migrate_db", failing)
    if corrected:
        db_schema.init_db()
    else:
        with pytest.raises(db_schema.StartupMigrationError):
            db_schema.init_db()


@pytest.mark.parametrize("has_history", [True, False])
def test_the_momentum_correction_is_skipped_only_when_there_is_no_history_table(has_history):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        if has_history:
            conn.execute("CREATE TABLE quant_signals (ticker TEXT)")
            with pytest.raises(db_schema.StartupMigrationError):
                db_schema._correct_momentum_history(conn, conn.cursor())
        else:
            db_schema._correct_momentum_history(conn, conn.cursor())
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("data_migrations", "market_regimes", "macro_regimes", "macro_indicators")
def test_migrate_db_removes_the_macro_model_outputs_and_relabels_once(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    retired = [f"macro_{kind}.joblib" for kind in ("hmm", "rf", "xgb")]
    for name in [*retired, "macro_xgb.joblib.xgboost-version", "macro_rf.joblib.sklearn-version", "kept.joblib"]:
        (models / name).write_text("x")
    monkeypatch.setattr(db_schema, "MODELS_DIR", models)
    conn = _conn()
    try:
        conn.execute("DELETE FROM data_migrations WHERE name = 'macro_models_removed'")
        conn.execute("DELETE FROM macro_regimes")
        conn.execute("DELETE FROM macro_indicators")
        conn.execute("INSERT OR REPLACE INTO market_regimes (date, ai_hmm_state) VALUES ('2099-01-02', 2)")
        conn.execute(
            "INSERT INTO macro_indicators (date, us_yield_curve, us_cpi_inflation, us_high_yield_spread, us_real_yield_10y) "
            "VALUES ('2099-01-01', -0.4, 3.5, 3.0, 1.0)"
        )
        conn.executemany("INSERT INTO macro_regimes (date, regime_label) VALUES (?, ?)", [("2099-01-02", "Contraction"), ("2099-01-03", None)])
        conn.commit()

        db_schema.migrate_db(conn, conn.cursor())

        assert conn.execute("SELECT ai_hmm_state FROM market_regimes WHERE date = '2099-01-02'").fetchone()[0] is None
        labels = dict(conn.execute("SELECT date, regime_label FROM macro_regimes").fetchall())
        assert labels == {"2099-01-02": "Late Cycle", "2099-01-03": None}
        assert [p.name for p in models.iterdir()] == ["kept.joblib"]
        assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'macro_models_removed'").fetchone()[0] == 1

        conn.execute("UPDATE macro_regimes SET regime_label = 'Untouched' WHERE date = '2099-01-02'")
        conn.execute("UPDATE market_regimes SET ai_hmm_state = 1 WHERE date = '2099-01-02'")
        (models / "macro_rf.joblib").write_text("x")
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())

        assert conn.execute("SELECT regime_label FROM macro_regimes WHERE date = '2099-01-02'").fetchone()[0] == "Untouched"
        assert conn.execute("SELECT ai_hmm_state FROM market_regimes WHERE date = '2099-01-02'").fetchone()[0] == 1
        assert (models / "macro_rf.joblib").exists()
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("treasury_bills")
def test_migrate_db_adds_an_empty_rollover_link_to_stored_treasury_bills():
    conn = _conn()
    try:
        conn.execute("ALTER TABLE treasury_bills DROP COLUMN rolled_into_bill_id")
        conn.execute(
            "INSERT INTO treasury_bills (account_id, buy_txn_id, ticker, face_value, purchase_price, purchase_date, maturity_date) "
            "VALUES (1, 1, 'TBILL-MIGRATE', 1000.0, 996.0, '2026-01-02', '2026-02-02')"
        )
        conn.commit()
        db_schema.migrate_db(conn, conn.cursor())
        db_schema.migrate_db(conn, conn.cursor())
        row = conn.execute(
            "SELECT face_value, status, maturity_txn_id, rolled_into_bill_id FROM treasury_bills WHERE ticker = 'TBILL-MIGRATE'"
        ).fetchone()
        assert tuple(row) == (1000.0, "Open", None, None)
    finally:
        conn.close()
