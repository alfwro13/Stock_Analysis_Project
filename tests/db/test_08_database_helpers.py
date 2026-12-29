"""
tests/db/test_08_database_helpers.py  ── DATABASE HELPER FUNCTION TESTS

Exercises the business logic in the db/helpers.py functions and the lock-retry connection in db/connection.py:
  - log_score_event: upsert with COALESCE on close_price
  - upsert_quant_signal: insert + conflict update semantics
  - get_universe_tickers: FREETRADE_ONLY_MODE filtering
  - batch_update_trap_phase_actuals: single-transaction multi-row update
  - get_connection: retries past a transient write lock
"""

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest


from db import database as _db
from db import connection as _connection_layer
from db import helpers as db_helpers


# ── helpers ───────────────────────────────────────────────────────────────────

def _conn():
    return _db.get_connection()


# ── log_score_event ───────────────────────────────────────────────────────────

@pytest.mark.db
def test_log_score_event_inserts_row():
    """log_score_event must insert a new row into score_history."""
    conn = _conn()
    try:
        _db.log_score_event("TST_DB", "2099-01-01", 75, "BUY", 150.0)
        row = conn.execute(
            "SELECT score, signal, close_price FROM score_history "
            "WHERE ticker='TST_DB' AND date='2099-01-01'"
        ).fetchone()
        assert row is not None
        assert row["score"] == 75
        assert row["signal"] == "BUY"
        assert abs(row["close_price"] - 150.0) < 0.001
    finally:
        conn.execute("DELETE FROM score_history WHERE ticker='TST_DB'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_log_score_event_upserts_existing_row():
    """log_score_event must update score/signal on conflict."""
    conn = _conn()
    try:
        _db.log_score_event("TST_DB", "2099-01-02", 60, "HOLD", 100.0)
        _db.log_score_event("TST_DB", "2099-01-02", 80, "BUY", 110.0)
        row = conn.execute(
            "SELECT score, signal, close_price FROM score_history "
            "WHERE ticker='TST_DB' AND date='2099-01-02'"
        ).fetchone()
        assert row["score"] == 80
        assert row["signal"] == "BUY"
        assert abs(row["close_price"] - 110.0) < 0.001
    finally:
        conn.execute("DELETE FROM score_history WHERE ticker='TST_DB'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_log_score_event_coalesce_preserves_existing_close_price():
    """When close_price is None on the second write, the existing value must be kept."""
    conn = _conn()
    try:
        _db.log_score_event("TST_DB", "2099-01-03", 55, "HOLD", 200.0)
        _db.log_score_event("TST_DB", "2099-01-03", 65, "BUY", None)
        row = conn.execute(
            "SELECT close_price FROM score_history "
            "WHERE ticker='TST_DB' AND date='2099-01-03'"
        ).fetchone()
        # COALESCE(excluded.close_price, score_history.close_price) — None must not overwrite
        assert row["close_price"] is not None
        assert abs(row["close_price"] - 200.0) < 0.001
    finally:
        conn.execute("DELETE FROM score_history WHERE ticker='TST_DB'")
        conn.commit()
        conn.close()


# ── log_pretrade_check ──────────────────────────────────────────────────────

@pytest.mark.db
def test_log_pretrade_check_inserts_row():
    conn = _conn()
    try:
        db_helpers.log_pretrade_check(
            ticker="TST_PT", scope="all", proposed_value=1000.0, verdict="reject",
            breached_constraint="VaR", phi_score=80.0, var_pct_of_equity=5.0,
            weighted_correlation=0.6, suggested_reduced_value=300.0,
        )
        row = conn.execute(
            "SELECT * FROM pretrade_check_log WHERE ticker='TST_PT'"
        ).fetchone()
        assert row is not None
        assert row["scope"] == "all"
        assert row["verdict"] == "reject"
        assert row["breached_constraint"] == "VaR"
        assert (row["weighted_correlation"], row["max_correlation"]) == (0.6, None)
        assert abs(row["proposed_value"] - 1000.0) < 0.001
        assert abs(row["suggested_reduced_value"] - 300.0) < 0.001
    finally:
        conn.execute("DELETE FROM pretrade_check_log WHERE ticker='TST_PT'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_log_pretrade_check_appends_rather_than_upserts():
    """Unlike log_score_event, every call must insert a new row — a verdict can legitimately
    fire many times a day for the same ticker as the user adjusts size on the panel."""
    conn = _conn()
    try:
        db_helpers.log_pretrade_check(
            ticker="TST_PT2", scope="all", proposed_value=500.0, verdict="approve",
            breached_constraint=None, phi_score=10.0, var_pct_of_equity=0.5,
            weighted_correlation=0.1, suggested_reduced_value=None,
        )
        db_helpers.log_pretrade_check(
            ticker="TST_PT2", scope="all", proposed_value=2000.0, verdict="warn",
            breached_constraint="Correlation", phi_score=55.0, var_pct_of_equity=2.5,
            weighted_correlation=0.6, suggested_reduced_value=1200.0,
        )
        rows = conn.execute(
            "SELECT * FROM pretrade_check_log WHERE ticker='TST_PT2' ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["verdict"] == "approve"
        assert rows[1]["verdict"] == "warn"
    finally:
        conn.execute("DELETE FROM pretrade_check_log WHERE ticker='TST_PT2'")
        conn.commit()
        conn.close()


# ── upsert_quant_signal ───────────────────────────────────────────────────────

@pytest.mark.db
def test_upsert_quant_signal_inserts_row():
    conn = _conn()
    try:
        ok = _db.upsert_quant_signal("UQ_TEST", "2099-02-01", 123.0, 50000, rsi_14=55.0)
        assert ok is True
        row = conn.execute(
            "SELECT close_price, volume, rsi_14 FROM quant_signals "
            "WHERE ticker='UQ_TEST' AND date='2099-02-01'"
        ).fetchone()
        assert row is not None
        assert abs(row["close_price"] - 123.0) < 0.001
        assert row["volume"] == 50000
        assert abs(row["rsi_14"] - 55.0) < 0.001
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker='UQ_TEST'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_upsert_quant_signal_updates_on_conflict():
    conn = _conn()
    try:
        _db.upsert_quant_signal("UQ_TEST", "2099-02-02", 100.0, 1000)
        _db.upsert_quant_signal("UQ_TEST", "2099-02-02", 110.0, 2000, rsi_14=70.0)
        row = conn.execute(
            "SELECT close_price, volume, rsi_14 FROM quant_signals "
            "WHERE ticker='UQ_TEST' AND date='2099-02-02'"
        ).fetchone()
        assert abs(row["close_price"] - 110.0) < 0.001
        assert row["volume"] == 2000
        assert abs(row["rsi_14"] - 70.0) < 0.001
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker='UQ_TEST'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_upsert_quant_signal_coalesce_preserves_ml_score():
    """ml_confidence_score uses COALESCE — a None update must not overwrite an existing value."""
    conn = _conn()
    try:
        _db.upsert_quant_signal("UQ_TEST", "2099-02-03", 100.0, 1000, ml_confidence_score=0.88)
        _db.upsert_quant_signal("UQ_TEST", "2099-02-03", 101.0, 1100, ml_confidence_score=None)
        row = conn.execute(
            "SELECT ml_confidence_score FROM quant_signals "
            "WHERE ticker='UQ_TEST' AND date='2099-02-03'"
        ).fetchone()
        assert row["ml_confidence_score"] is not None
        assert abs(row["ml_confidence_score"] - 0.88) < 0.001
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker='UQ_TEST'")
        conn.commit()
        conn.close()


# ── get_universe_tickers ──────────────────────────────────────────────────────

@pytest.mark.db
def test_get_universe_tickers_returns_all_by_default():
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('GU_ALL', 0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('GU_FT', 1)"
        )
        conn.commit()
        with patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": False}}):
            tickers = _db.get_universe_tickers()
        assert "GU_ALL" in tickers
        assert "GU_FT" in tickers
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker IN ('GU_ALL', 'GU_FT')")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_universe_tickers_freetrade_only_mode_filters():
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('GU_NON', 0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('GU_FT2', 1)"
        )
        conn.commit()
        with patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": True}}):
            tickers = _db.get_universe_tickers()
        assert "GU_NON" not in tickers
        assert "GU_FT2" in tickers
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker IN ('GU_NON', 'GU_FT2')")
        conn.commit()
        conn.close()


@pytest.mark.db
@pytest.mark.restore_tables("market_universe")
@pytest.mark.parametrize("freetrade_only, include_non_freetrade", [(False, False), (True, False), (True, True)],
                         ids=["mode off", "mode on", "mode on including non-Freetrade"])
def test_get_universe_tickers_leaves_out_conventional_gilts(freetrade_only, include_non_freetrade):
    subtitles = {
        "GU_GILT": "Conventional gilt", "GU_GILT_CASE": "CONVENTIONAL Gilt",
        "GU_GILT_ETF": "UK govt debt ETF", "GU_GILT_FUND": "Conventional gilts", "GU_NOSUB": None,
    }
    conn = _conn()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO market_universe (ticker, is_freetrade, freetrade_subtitle) VALUES (?, 1, ?)",
            list(subtitles.items()),
        )
        conn.commit()
    finally:
        conn.close()
    with patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": freetrade_only}}):
        tickers = _db.get_universe_tickers(include_non_freetrade=include_non_freetrade)
    assert set(tickers) & set(subtitles) == {"GU_GILT_ETF", "GU_GILT_FUND", "GU_NOSUB"}


# ── get_latest_quant_date ─────────────────────────────────────────────────────

def _latest_quant_date(newest_by_ticker, home="LSE"):
    conn = _conn()
    try:
        conn.execute("DELETE FROM stock_signals")
        conn.execute("DELETE FROM quant_signals")
        conn.executemany("INSERT INTO stock_signals (ticker) VALUES (?)", [(t,) for t in newest_by_ticker])
        conn.executemany("INSERT INTO quant_signals (ticker, date, close_price) VALUES (?, ?, 10.0)", [(t, d) for t, d in newest_by_ticker.items() if d])
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('LQD_UNSCORED', '2099-01-09', 10.0)")
        for ticker in newest_by_ticker:
            conn.execute("INSERT INTO quant_signals (ticker, date, sentiment_score) VALUES (?, '2099-01-08', 0.4)", (ticker,))
        conn.commit()
    finally:
        conn.close()
    with patch("db.helpers.load_config", return_value={"HOME_EXCHANGE": home}):
        return db_helpers.get_latest_quant_date()


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "stock_signals")
@pytest.mark.parametrize("newest_by_ticker, expected", [
    pytest.param({"AAA": "2099-01-02", "BBB": "2099-01-02", "000001.SS": "2099-01-05", "DX-Y.NYB": "2099-01-04", "^N225": "2099-01-05",
                  "GBPUSD=X": "2099-01-05", "CL=F": "2099-01-04"}, "2099-01-02", id="other markets, indexes, currencies and futures do not count"),
    pytest.param({"AAA": "2099-01-05", "BBB": "2099-01-02", "CCC": "2099-01-02"}, "2099-01-02", id="one refreshed ticker does not count"),
    pytest.param({"AAA": "2099-01-05", "BBB": "2099-01-02"}, "2099-01-05", id="half is enough"),
    pytest.param({"AAA": "2099-01-02", "BBB": "2099-01-02", "A.L": "2099-01-05", "B.L": "2099-01-05"}, "2099-01-05", id="London open, New York shut"),
    pytest.param({"AAA": "2099-01-05", "A.L": "2099-01-02", "B.L": "2099-01-02"}, "2099-01-05", id="New York open, London shut"),
    pytest.param({"AAA": "2099-01-02", "BBB": None}, "2099-01-02", id="a ticker without a price does not count"),
    pytest.param({"AAA": None}, None, id="nothing priced"),
])
def test_get_latest_quant_date_is_the_day_half_of_a_main_market_has_reached(newest_by_ticker, expected):
    assert _latest_quant_date(newest_by_ticker) == expected


@pytest.mark.db
@pytest.mark.restore_tables("quant_signals", "stock_signals")
def test_get_latest_quant_date_counts_the_configured_home_exchange():
    newest_by_ticker = {"AAA": "2099-01-02", "SAP.DE": "2099-01-05"}
    assert _latest_quant_date(newest_by_ticker, home="XETRA") == "2099-01-05"
    assert _latest_quant_date(newest_by_ticker, home="LSE") == "2099-01-02"


# ── get_ml_inference_tickers ──────────────────────────────────────────────────

@pytest.mark.db
def test_get_ml_inference_tickers_adds_held_and_watched_outside_the_universe():
    conn = _conn()
    try:
        conn.execute("INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('MLI_UNIV', 0)")
        conn.commit()
        with patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": False}}), \
             patch("db.helpers.get_portfolio_watchlist_tickers", return_value=["MLI_HELD", "MLI_UNIV"]):
            tickers = _db.get_ml_inference_tickers()
        assert "MLI_UNIV" in tickers
        assert "MLI_HELD" in tickers
        assert tickers.count("MLI_UNIV") == 1
        assert tickers == sorted(tickers)
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker = 'MLI_UNIV'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_ml_inference_tickers_keeps_held_when_freetrade_only_mode_filters_the_universe():
    conn = _conn()
    try:
        conn.execute("INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('MLI_NON', 0)")
        conn.execute("INSERT OR IGNORE INTO market_universe (ticker, is_freetrade) VALUES ('MLI_FT', 1)")
        conn.commit()
        with patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": True}}), \
             patch("db.helpers.get_portfolio_watchlist_tickers", return_value=["MLI_NON"]):
            tickers = _db.get_ml_inference_tickers()
        assert "MLI_FT" in tickers
        assert "MLI_NON" in tickers
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker IN ('MLI_NON', 'MLI_FT')")
        conn.commit()
        conn.close()


def test_get_ml_inference_tickers_is_empty_when_the_universe_is_empty():
    with patch("db.helpers.get_universe_tickers", return_value=[]), \
         patch("db.helpers.get_portfolio_watchlist_tickers", return_value=["MLI_HELD"]):
        assert _db.get_ml_inference_tickers() == []


# ── get_mutual_fund_tickers ───────────────────────────────────────────────────

@pytest.mark.db
def test_get_mutual_fund_tickers_returns_only_mutualfund_quote_type():
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, quote_type) VALUES ('GU_FUND', 'MUTUALFUND')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO market_universe (ticker, quote_type) VALUES ('GU_STOCK', 'EQUITY')"
        )
        conn.commit()
        result = _db.get_mutual_fund_tickers(["GU_FUND", "GU_STOCK"])
        assert result == {"GU_FUND"}
    finally:
        conn.execute("DELETE FROM market_universe WHERE ticker IN ('GU_FUND', 'GU_STOCK')")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_mutual_fund_tickers_empty_input_returns_empty_set():
    assert _db.get_mutual_fund_tickers([]) == set()


@pytest.mark.db
def test_get_mutual_fund_tickers_unknown_ticker_excluded():
    """A ticker not yet in market_universe (e.g. brand-new, unclassified) is not a fund match."""
    assert _db.get_mutual_fund_tickers(["GU_UNKNOWN_TICKER"]) == set()


@pytest.mark.db
def test_get_mutual_fund_tickers_matches_0P_prefix_with_no_db_row():
    """Yahoo's OEIC/mutual-fund symbol scheme always starts with '0P' — a ticker not yet
    classified anywhere in the DB (e.g. a just-closed position never scanned) must still be
    caught, since waiting on the nightly quant scan/profiler is what caused the original bug."""
    assert _db.get_mutual_fund_tickers(["0P0001RI3X.L"]) == {"0P0001RI3X.L"}


@pytest.mark.db
def test_get_mutual_fund_tickers_finds_asset_profiles_classification():
    """A portfolio-only ticker bought via a Built-in Account has no market_universe row —
    only asset_profiles (fundamentals profiler) or stock_signals (quant scan) ever get it."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, quote_type) VALUES ('GU_AP_FUND', 'MUTUALFUND')"
        )
        conn.commit()
        assert _db.get_mutual_fund_tickers(["GU_AP_FUND"]) == {"GU_AP_FUND"}
    finally:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'GU_AP_FUND'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_mutual_fund_tickers_finds_stock_signals_classification():
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO stock_signals (ticker, quote_type) VALUES ('GU_SS_FUND', 'MUTUALFUND')"
        )
        conn.commit()
        assert _db.get_mutual_fund_tickers(["GU_SS_FUND"]) == {"GU_SS_FUND"}
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'GU_SS_FUND'")
        conn.commit()
        conn.close()


# ── get_next_earnings_dates ───────────────────────────────────────────────────

@pytest.mark.db
def test_get_next_earnings_dates_returns_company_name_and_date():
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO stock_signals (ticker, company_name, next_earnings_date, next_earnings_is_estimate) "
            "VALUES ('GU_ERN_1', 'Example Corp', '2026-08-01', 1)"
        )
        conn.commit()
        result = db_helpers.get_next_earnings_dates(["GU_ERN_1"])
        assert result == {"GU_ERN_1": {"company_name": "Example Corp", "next_earnings_date": "2026-08-01", "next_earnings_is_estimate": 1}}
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'GU_ERN_1'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_next_earnings_dates_empty_input_returns_empty_dict():
    assert db_helpers.get_next_earnings_dates([]) == {}


@pytest.mark.db
def test_get_next_earnings_dates_ticker_with_no_row_omitted():
    """A ticker never scanned yet is simply absent from the result — not a placeholder entry."""
    result = db_helpers.get_next_earnings_dates(["GU_ERN_UNKNOWN_TICKER"])
    assert "GU_ERN_UNKNOWN_TICKER" not in result


# ── batch_update_trap_phase_actuals ───────────────────────────────────────────

@pytest.mark.db
def test_batch_update_trap_phase_actuals_updates_all_rows():
    conn = _conn()
    try:
        _db.log_trap_phase("BTPA_1", "BULL_TRAP_RISK", "2019-05-01", 100.0, "2019-05-01 10:00:00")
        _db.log_trap_phase("BTPA_2", "CAPITULATION_FORMING", "2019-05-02", 80.0, "2019-05-02 10:00:00")
        rows = conn.execute(
            "SELECT id FROM trap_phase_history WHERE ticker IN ('BTPA_1','BTPA_2') ORDER BY ticker"
        ).fetchall()
        ids = [r["id"] for r in rows]
        assert len(ids) == 2
        payloads = [(ids[0], 14, 105.0, "2019-05-15", 1), (ids[1], 14, 75.0, "2019-05-16", 0)]
        _db.batch_update_trap_phase_actuals(payloads)
        updated = conn.execute(
            "SELECT ticker, actual_price_14d, direction_correct_14d "
            "FROM trap_phase_history WHERE ticker IN ('BTPA_1','BTPA_2') ORDER BY ticker"
        ).fetchall()
        assert len(updated) == 2
        assert abs(updated[0]["actual_price_14d"] - 105.0) < 0.001
        assert updated[0]["direction_correct_14d"] == 1
        assert abs(updated[1]["actual_price_14d"] - 75.0) < 0.001
        assert updated[1]["direction_correct_14d"] == 0
    finally:
        conn.execute("DELETE FROM trap_phase_history WHERE ticker IN ('BTPA_1','BTPA_2')")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_batch_update_trap_phase_actuals_empty_payload_is_noop():
    _db.batch_update_trap_phase_actuals([])


# ── get_auction_summary ───────────────────────────────────────────────────────

@pytest.mark.db
def test_get_auction_summary_empty_table_returns_empty_list():
    conn = _conn()
    try:
        conn.execute("DELETE FROM treasury_auction_results")
        conn.commit()
        assert _db.get_auction_summary() == []
    finally:
        conn.close()


@pytest.mark.db
def test_get_auction_summary_returns_recent_rows_within_30_days():
    conn = _conn()
    try:
        conn.execute("DELETE FROM treasury_auction_results")
        conn.execute(
            """INSERT INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired)
               VALUES ('GAS1', '10Y', date('now'), 4.3, 2.5, 1.0, 18.0, 65.0, 17.0, 39000, 0)"""
        )
        conn.execute(
            """INSERT INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired)
               VALUES ('GAS2', '30Y', date('now', '-60 days'), 4.6, 2.2, 3.0, 15.0, 60.0, 25.0, 20000, 1)"""
        )
        conn.commit()
        rows = _db.get_auction_summary()
        assert len(rows) == 1
        assert rows[0]["maturity_label"] == "10Y"
        assert rows[0]["alert_fired"] == 0
    finally:
        conn.execute("DELETE FROM treasury_auction_results WHERE cusip IN ('GAS1', 'GAS2')")
        conn.commit()
        conn.close()


# ── ticker registry CRUD ────────────────────────────────────────────────────────

@pytest.mark.db
def test_upsert_ticker_registry_row_inserts_new_row():
    conn = _conn()
    try:
        ok = _db.upsert_ticker_registry_row(
            ticker="TST_REG", display_name="Test Registry Row", region="Europe",
            asset_type="Index", exchange="LSE", currency="GBP",
        )
        assert ok is True
        row = _db.get_ticker_registry_row("TST_REG")
        assert row is not None
        assert row["display_name"] == "Test Registry Row"
        assert row["region"] == "Europe"
        assert row["enabled"] == 1
    finally:
        conn.execute("DELETE FROM market_ticker_registry WHERE ticker='TST_REG'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_upsert_ticker_registry_row_updates_on_conflict():
    conn = _conn()
    try:
        _db.upsert_ticker_registry_row(
            ticker="TST_REG", display_name="Original", region="Europe",
            asset_type="Index", exchange="LSE", currency="GBP",
        )
        _db.upsert_ticker_registry_row(
            ticker="TST_REG", display_name="Updated", region="Europe",
            asset_type="Index", exchange="LSE", currency="GBP", sort_order=5,
        )
        row = _db.get_ticker_registry_row("TST_REG")
        assert row["display_name"] == "Updated"
        assert row["sort_order"] == 5
    finally:
        conn.execute("DELETE FROM market_ticker_registry WHERE ticker='TST_REG'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_ticker_registry_row_by_future_resolves_spot_row():
    conn = _conn()
    try:
        row = _db.get_ticker_registry_row_by_future("ES=F")
        assert row is not None
        assert row["ticker"] == "^GSPC"
    finally:
        conn.close()


@pytest.mark.db
def test_get_ticker_registry_row_by_future_unknown_returns_none():
    assert _db.get_ticker_registry_row_by_future("NOPE=F") is None


@pytest.mark.db
def test_get_ticker_registry_row_by_exchange_returns_lowest_sort_order_index():
    # LSE has both FTSE 100 (^FTSE) and FTSE 250 (^FTMC) — the headline index (lowest
    # sort_order) must win, matching the Markets page's own display convention.
    row = _db.get_ticker_registry_row_by_exchange("LSE")
    assert row is not None
    assert row["ticker"] == "^FTSE"


@pytest.mark.db
def test_get_ticker_registry_row_by_exchange_unknown_returns_none():
    assert _db.get_ticker_registry_row_by_exchange("NOPE_EXCHANGE") is None


@pytest.mark.db
def test_soft_delete_ticker_registry_row_disables_without_deleting():
    conn = _conn()
    try:
        _db.upsert_ticker_registry_row(
            ticker="TST_REG", display_name="Original", region="Europe",
            asset_type="Index", exchange="LSE", currency="GBP",
        )
        ok = _db.soft_delete_ticker_registry_row("TST_REG")
        assert ok is True
        row = _db.get_ticker_registry_row("TST_REG")
        assert row is not None
        assert row["enabled"] == 0
        enabled_only = _db.get_ticker_registry(enabled_only=True)
        assert "TST_REG" not in {r["ticker"] for r in enabled_only}
        all_rows = _db.get_ticker_registry(enabled_only=False)
        assert "TST_REG" in {r["ticker"] for r in all_rows}
    finally:
        conn.execute("DELETE FROM market_ticker_registry WHERE ticker='TST_REG'")
        conn.commit()
        conn.close()


@pytest.mark.db
def test_get_ticker_registry_enabled_only_excludes_disabled_rows():
    rows = _db.get_ticker_registry(enabled_only=True)
    assert all(r.get("enabled", 1) != 0 for r in rows)
    tickers = {r["ticker"] for r in rows}
    assert "^GSPC" in tickers


@pytest.mark.db
def test_get_registry_spot_future_tickers_includes_dual_instrument_pair():
    tickers = _db.get_registry_spot_future_tickers()
    assert "^GSPC" in tickers
    assert "ES=F" in tickers


@pytest.mark.db
def test_get_registry_spot_future_tickers_skips_missing_future_ticker():
    with patch.object(db_helpers, "get_ticker_registry", return_value=[
        {"ticker": "^FTSE", "future_ticker": None},
    ]):
        tickers = db_helpers.get_registry_spot_future_tickers()
    assert tickers == ["^FTSE"]


# ── resolve_live_price ──────────────────────────────────────────────────────

def test_resolve_live_price_prefers_live_when_within_gap():
    price, used_fallback = db_helpers.resolve_live_price(297.11, 1000.0, 219.05, "1970-01-01 00:16:40")  # +1000s
    assert price == 297.11
    assert used_fallback is False


def test_resolve_live_price_falls_back_when_live_stuck_beyond_gap():
    # fallback ~7 days ahead of the live cache row — mirrors the IBM prod incident
    # (market_pulse_cache stuck on a week-old price after stock_signals refreshed).
    live_epoch = 1000.0
    fallback_epoch_str = "1970-01-08 00:16:40"  # +7 days
    price, used_fallback = db_helpers.resolve_live_price(297.11, live_epoch, 219.05, fallback_epoch_str)
    assert price == 219.05
    assert used_fallback is True


def test_resolve_live_price_missing_live_returns_fallback():
    assert db_helpers.resolve_live_price(None, None, 219.05, "1970-01-01 00:16:40") == (219.05, True)
    assert db_helpers.resolve_live_price(297.11, 0, 219.05, "1970-01-01 00:16:40") == (219.05, True)


def test_resolve_live_price_quote_just_before_the_close_yields_to_the_later_nightly_price():
    """A live quote taken 14 minutes before the close, with the nightly price written after the close,
    is not the session's final price: the floor is the bare close, with no grace subtracted."""
    close = 1_800_000_000.0
    fallback_epoch_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(close + 25 * 3600))
    result = db_helpers.resolve_live_price(
        297.54, close - 14 * 60, 300.86, fallback_epoch_str, live_floor_epoch=close
    )
    assert result == (300.86, True)


def test_resolve_live_price_quote_just_before_the_close_is_kept_without_a_nightly_price():
    close = 1_800_000_000.0
    result = db_helpers.resolve_live_price(
        297.54, close - 14 * 60, None, None, live_floor_epoch=close
    )
    assert result == (297.54, False)


def test_resolve_live_price_missing_fallback_timestamp_keeps_live():
    assert db_helpers.resolve_live_price(297.11, 1000.0, None, None) == (297.11, False)


def test_resolve_live_price_identical_values_still_flags_fallback_used():
    """Regression guard: the fallback flag must come from the function's own decision, not be
    inferred by comparing the returned price back against the live price — a coincidental exact
    match between the two sources must not be misread as "the live price was kept"."""
    price, used_fallback = db_helpers.resolve_live_price(219.05, 1000.0, 219.05, "1970-01-08 00:16:40")
    assert price == 219.05
    assert used_fallback is True


def test_parse_utc_epoch_roundtrip():
    assert db_helpers.parse_utc_epoch("1970-01-01 00:16:40") == 1000.0
    assert db_helpers.parse_utc_epoch(None) == 0.0
    assert db_helpers.parse_utc_epoch("not-a-date") == 0.0


# ── get_connection() lock retry ─────────────────────────────────────────────

@pytest.mark.db
def test_get_connection_retries_past_transient_lock():
    """A writer that holds the lock past get_connection()'s own busy_timeout must still let a
    second connection's write succeed once the first releases, instead of raising immediately."""
    import sqlite3
    import threading
    import time

    blocker = sqlite3.connect(str(_db.DB_PATH), timeout=0.1, check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("INSERT INTO score_history (ticker, date, score, signal) VALUES ('TST_LOCK', '2099-01-02', 1, 'BUY')")

    def _release():
        time.sleep(0.5)
        blocker.commit()
        blocker.close()

    th = threading.Thread(target=_release)
    th.start()
    try:
        conn = sqlite3.connect(str(_db.DB_PATH), timeout=0.1, factory=_connection_layer._RetryingConnection)
        conn.execute("INSERT INTO score_history (ticker, date, score, signal) VALUES ('TST_LOCK2', '2099-01-02', 2, 'BUY')")
        conn.commit()
        row = conn.execute("SELECT score FROM score_history WHERE ticker='TST_LOCK2'").fetchone()
        assert row[0] == 2
        conn.execute("DELETE FROM score_history WHERE ticker IN ('TST_LOCK', 'TST_LOCK2')")
        conn.commit()
        conn.close()
    finally:
        th.join()


def _utc_stamp(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_resolve_live_price_floor_drops_a_live_price_from_before_it_once_a_later_fallback_exists():
    live_epoch, floor, fallback_epoch = 1_000_000.0, 1_010_000.0, 1_020_000.0
    stamp = _utc_stamp(fallback_epoch)
    assert db_helpers.resolve_live_price(186.99, live_epoch, 193.94, stamp, live_floor_epoch=floor) == (193.94, True)
    assert db_helpers.resolve_live_price(186.99, floor + 1, 193.94, stamp, live_floor_epoch=floor) == (186.99, False)
    assert db_helpers.resolve_live_price(186.99, live_epoch, 193.94, stamp) == (186.99, False)


def test_resolve_live_price_floor_keeps_the_live_price_when_the_fallback_is_not_after_the_floor():
    live_epoch, floor = 1_000_000.0, 1_010_000.0
    stamp = _utc_stamp(live_epoch + 60)
    assert db_helpers.resolve_live_price(186.99, live_epoch, 193.94, stamp, live_floor_epoch=floor) == (186.99, False)


@pytest.mark.parametrize("live, scanned, taken_after_close, shut, kept", [
    (100.0, 100.004, 60, True, True), (100.0, 100.5, 60, True, False), (100.0, 100.0, -60, True, False), (100.0, 100.0, 60, False, False),
], ids=["same close", "other price", "taken before the close", "session open"])
def test_resolve_live_price_after_a_holiday_scan_keeps_the_live_row_of_the_same_close(live, scanned, taken_after_close, shut, kept):
    close = 1_800_000_000.0
    result = db_helpers.resolve_live_price(
        live, close + taken_after_close, scanned, _utc_stamp(close + 24 * 3600), shut_since_epoch=close if shut else None)
    assert result == ((live, False) if kept else (scanned, True))


# ── intraday_volume_coverage ──────────────────────────────────────────────────

@pytest.mark.db
@pytest.mark.restore_tables("intraday_volume_coverage")
def test_save_intraday_volume_coverage_upserts_and_drops_unscanned_tickers():
    db_helpers.save_intraday_volume_coverage([("IVC_A", 0.8, 20, 0.1), ("IVC_B", None, 4, None), ("IVC_GONE", 0.5, 20, 0.2)], {"IVC_A", "IVC_B", "IVC_GONE"})
    db_helpers.save_intraday_volume_coverage([("IVC_A", 0.9, 18, 0.15)], {"IVC_A", "IVC_B"})
    got = db_helpers.get_intraday_volume_coverage(["IVC_A", "IVC_B", "IVC_GONE", "IVC_NONE"])
    assert got["IVC_A"][0] == 0.9
    assert got["IVC_B"][0] is None
    assert "IVC_GONE" not in got and "IVC_NONE" not in got
    assert got["IVC_A"][1].tzinfo is not None
    conn = db_helpers.get_connection()
    try:
        stored = conn.execute("SELECT ticker, dispersion FROM intraday_volume_coverage WHERE ticker IN ('IVC_A', 'IVC_B')").fetchall()
    finally:
        conn.close()
    assert {r["ticker"]: r["dispersion"] for r in stored} == {"IVC_A": 0.15, "IVC_B": None}


def test_get_intraday_volume_coverage_empty_list_returns_empty_dict():
    assert db_helpers.get_intraday_volume_coverage([]) == {}


@pytest.mark.restore_tables("data_migrations")
def test_record_data_migration_stores_once_and_keeps_the_first_applied_at():
    name = "feature_live:db_helper_test"
    assert db_helpers.data_migration_applied_at(name) is None
    db_helpers.record_data_migration(name)
    first = db_helpers.data_migration_applied_at(name)
    assert first is not None
    conn = _db.get_connection()
    conn.execute("UPDATE data_migrations SET applied_at = '2020-01-01 00:00:00' WHERE name = ?", (name,))
    conn.commit()
    conn.close()
    db_helpers.record_data_migration(name)
    assert db_helpers.data_migration_applied_at(name) == "2020-01-01 00:00:00"


def _release(conn, event_id, days_ago, name="ZZ CPI y/y", currency="USD", impact="High", forecast=None, actual=None, move=None, passed=1):
    conn.execute(
        "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, forecast_val, actual_val, post_event_spy_gap, is_event_passed) "
        "VALUES (?, datetime('now', ?), ?, ?, ?, ?, ?, ?, ?)",
        (event_id, f"{-days_ago} days", currency, impact, name, forecast, actual, move, passed),
    )


def _history(seed):
    """The `history` of an upcoming "ZZ CPI y/y" USD event after `seed(conn)` stored the past releases."""
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM macro_calendar")
        seed(conn)
        _release(conn, "rh-next", -2, passed=0)
        conn.commit()
    finally:
        conn.close()
    start = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
    window = db_helpers.get_upcoming_macro_events(start, "2999-01-01 00:00:00")
    return window["events"][-1]["history"]


@pytest.mark.restore_tables("macro_calendar")
class TestMacroReleaseHistory:
    @pytest.mark.parametrize("count, expected", [(11, {}), (12, {"results": 12, "above": 12, "in_line": 0, "below": 0})])
    def test_results_are_shown_from_twelve(self, count, expected):
        def seed(conn):
            for n in range(count):
                _release(conn, f"rh{n}", 10 + n, forecast=1.0, actual=2.0)
        assert _history(seed) == expected

    @pytest.mark.parametrize("count, shown", [(4, False), (5, True)])
    def test_moves_are_shown_from_five(self, count, shown):
        def seed(conn):
            for n, move in enumerate([0.1, 0.9, 0.3, 0.5, 0.2][:count]):
                _release(conn, f"rh{n}", 10 + n, move=move)
        expected = {"moves": 5, "move_median_pct": 0.3, "move_min_pct": 0.1, "move_max_pct": 0.9} if shown else {}
        assert _history(seed) == expected

    def test_above_in_line_and_below_ignore_float_noise_and_unmatched_values(self):
        def seed(conn):
            for n in range(5):
                _release(conn, f"a{n}", 10 + n, forecast=1.0, actual=1.1)
            for n in range(3):
                _release(conn, f"b{n}", 30 + n, forecast=1.0, actual=0.9)
            for n in range(4):
                _release(conn, f"c{n}", 50 + n, forecast=0.1 + 0.2, actual=0.3)
            _release(conn, "no-forecast", 70, actual=1.0)
            _release(conn, "no-actual", 71, forecast=1.0)
        assert _history(seed) == {"results": 12, "above": 5, "in_line": 4, "below": 3}

    def test_a_release_inside_the_listed_window_does_not_count_itself(self):
        def seed(conn):
            for n in range(12):
                _release(conn, f"rh{n}", 10 + n, forecast=1.0, actual=2.0)
            _release(conn, "just-released", 1, forecast=1.0, actual=0.5)
        assert _history(seed) == {"results": 12, "above": 12, "in_line": 0, "below": 0}

    def test_only_passed_releases_of_the_last_three_years_of_this_name_and_currency_count_at_any_impact(self):
        def seed(conn):
            for n in range(10):
                _release(conn, f"rh{n}", 10 + n, forecast=1.0, actual=2.0, impact=("High", "Medium", "Low", None)[n % 4])
            _release(conn, "inside", 3 * 365 - 10, forecast=1.0, actual=0.5)
            _release(conn, "outside", 3 * 365 + 10, forecast=1.0, actual=0.5)
            _release(conn, "other-currency", 40, currency="GBP", forecast=1.0, actual=0.5)
            _release(conn, "other-name", 41, name="ZZ PPI m/m", forecast=1.0, actual=0.5)
            _release(conn, "unpassed", 42, forecast=1.0, actual=0.5, passed=0)
            _release(conn, "twelfth", 43, forecast=1.0, actual=1.0)
        assert _history(seed) == {"results": 12, "above": 10, "in_line": 1, "below": 1}


def test_release_history_text_has_one_sentence_per_half():
    results = {"results": 12, "above": 7, "in_line": 2, "below": 3}
    moves = {"moves": 6, "move_median_pct": 0.4, "move_min_pct": 0.1, "move_max_pct": 1.25}
    results_text = "Last 3 years: above forecast 7 of 12 times, in line 2, below 3."
    moves_text = "Largest S&P 500 (SPY) move in either direction in the 30 minutes after: median 0.40%, range 0.10% to 1.25%, 6 releases."
    assert db_helpers.macro_release_history_text({}) == ""
    assert db_helpers.macro_release_history_text(results) == results_text
    assert db_helpers.macro_release_history_text(moves) == moves_text
    assert db_helpers.macro_release_history_text({**results, **moves}) == f"{results_text} {moves_text}"


# ── get_tracked_since ─────────────────────────────────────────────────────────

class TestGetTrackedSince:
    TICKERS = ("ZZTRKW", "ZZTRKT", "ZZTRKB", "ZZTRKN")

    @pytest.fixture
    def accounts(self):
        from db.account_store import get_watchlist_account
        account = _db.create_account("TrackedSinceAcc", "GBP", initial_cash=0.0)
        book = get_watchlist_account()
        try:
            yield account, book["id"]
        finally:
            conn = _conn()
            try:
                conn.execute("DELETE FROM account_transactions WHERE account_id = ?", (account,))
                conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
                conn.executemany("DELETE FROM watchlist_items WHERE ticker = ?", [(t,) for t in self.TICKERS])
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _watch(book_id, ticker, added_at):
        conn = _conn()
        try:
            conn.execute("INSERT INTO watchlist_items (account_id, ticker, added_at) VALUES (?, ?, ?)", (book_id, ticker, added_at))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _buy(account, ticker, day):
        _db.add_transaction(account, "Buy", day, ticker=ticker, currency="GBP", quantity=1, unit_price=10, exchange_rate=1.0)

    def test_no_tickers_is_empty(self):
        assert db_helpers.get_tracked_since([]) == {}

    def test_a_watchlist_add_gives_its_added_at(self, accounts):
        self._watch(accounts[1], "ZZTRKW", "2026-03-04 10:00:00")
        assert db_helpers.get_tracked_since(["ZZTRKW"]) == {"ZZTRKW": "2026-03-04 10:00:00"}

    def test_a_transaction_gives_its_date(self, accounts):
        self._buy(accounts[0], "ZZTRKT", "2026-02-01")
        assert db_helpers.get_tracked_since(["ZZTRKT"]) == {"ZZTRKT": "2026-02-01"}

    def test_the_earliest_of_both_sources_wins_in_either_order(self, accounts):
        self._watch(accounts[1], "ZZTRKB", "2026-03-04 10:00:00")
        self._buy(accounts[0], "ZZTRKB", "2026-05-01")
        assert db_helpers.get_tracked_since(["ZZTRKB"]) == {"ZZTRKB": "2026-03-04 10:00:00"}
        self._buy(accounts[0], "ZZTRKB", "2026-01-15")
        assert db_helpers.get_tracked_since(["ZZTRKB"]) == {"ZZTRKB": "2026-01-15"}

    def test_a_lowercase_request_matches_and_keeps_the_given_spelling(self, accounts):
        self._buy(accounts[0], "ZZTRKC", "2026-02-01")
        assert db_helpers.get_tracked_since(["zztrkc"]) == {"zztrkc": "2026-02-01"}

    def test_a_ticker_never_watched_or_traded_is_absent(self, accounts):
        self._buy(accounts[0], "ZZTRKT", "2026-02-01")
        assert db_helpers.get_tracked_since(["ZZTRKT", "ZZTRKN"]) == {"ZZTRKT": "2026-02-01"}


@pytest.mark.restore_tables("stock_signals")
class TestGetAlertSignalRows:

    def test_empty_list_returns_empty_dict(self):
        assert db_helpers.get_alert_signal_rows([]) == {}

    def test_row_is_read_back_keyed_by_ticker(self):
        conn = _conn()
        try:
            conn.execute(
                "INSERT INTO stock_signals (ticker, company_name, currency, overall_signal, composite_score, atr_stop_loss, current_price) "
                "VALUES ('ZZALRT', 'Alert Co', 'USD', 'BUY', 71.5, 9.5, 10.0)"
            )
            conn.commit()
        finally:
            conn.close()
        rows = db_helpers.get_alert_signal_rows(["ZZALRT", "ZZALRTNONE"])
        assert rows == {"ZZALRT": {
            "ticker": "ZZALRT", "company_name": "Alert Co", "currency": "USD", "overall_signal": "BUY",
            "composite_score": 71.5, "atr_stop_loss": 9.5, "current_price": 10.0,
        }}


class TestEquityAlertTickers:

    def _tickers(self, portfolio, watchlist, held=("AAPL", "0P0000ABC", "GBP=X"), watched=("MSFT", "AAPL", "^GSPC", "CL=F", "SKIPME")):
        with patch("accounts.accounts_engine.get_combined_holdings", return_value={t: {} for t in held}), \
             patch("db.database.get_watchlist_tickers", return_value=list(watched)), \
             patch("utils.ignored_tickers_set", return_value={"SKIPME"}), \
             patch.object(db_helpers, "filter_equity_tickers", side_effect=lambda t: t):
            return sorted(db_helpers.equity_alert_tickers(portfolio, watchlist))

    def test_flag_combinations(self):
        assert self._tickers(False, False) == []
        assert self._tickers(True, False) == ["AAPL"]
        assert self._tickers(False, True) == ["AAPL", "MSFT"]
        assert self._tickers(True, True) == ["AAPL", "MSFT"]

    def test_funds_futures_fx_indices_and_ignored_are_dropped(self):
        assert self._tickers(True, True) == ["AAPL", "MSFT"]


# ── get_split_suspect_tickers ─────────────────────────────────────────────────

@pytest.mark.restore_tables("quant_signals")
def test_split_mark_comes_from_the_newest_scanned_row():
    from datetime import date, datetime, timedelta, timezone

    since = date.fromisoformat(db_helpers.report_quant_fresh_since())
    today = datetime.now(timezone.utc).date().isoformat()
    earlier = since.isoformat()
    too_old = (since - timedelta(days=1)).isoformat()
    rows = [
        ("ZZSPL_MARK", today, 1),
        ("ZZSPL_BACKFILL", earlier, 1), ("ZZSPL_BACKFILL", today, None),
        ("ZZSPL_CLEARED", earlier, 1), ("ZZSPL_CLEARED", today, 0),
        ("ZZSPL_OLD", too_old, 1),
        ("ZZSPL_OTHER", today, 1),
    ]
    conn = None
    try:
        conn = _db.get_connection()
        conn.executemany("INSERT INTO quant_signals (ticker, date, split_suspect) VALUES (?, ?, ?)", rows)
        conn.commit()
    finally:
        if conn:
            conn.close()

    asked = ["ZZSPL_MARK", "ZZSPL_BACKFILL", "ZZSPL_CLEARED", "ZZSPL_OLD", "ZZSPL_NONE"]
    assert db_helpers.get_split_suspect_tickers(t for t in asked) == {"ZZSPL_MARK", "ZZSPL_BACKFILL"}
    assert db_helpers.get_split_suspect_tickers([]) == set()


@pytest.mark.restore_tables("quant_signals")
def test_average_value_traded_reads_the_recent_rows_and_leaves_out_tickers_without_a_value():
    conn = None
    try:
        conn = _db.get_connection()
        conn.executemany(
            "INSERT INTO quant_signals (ticker, date, close_price, volume) VALUES (?, date('now', ?), ?, ?)",
            [("ZZAVT_A", "-1 days", 10.0, 100), ("ZZAVT_A", "-2 days", 10.0, 300), ("ZZAVT_A", "-90 days", 10.0, 9000),
             ("ZZAVT_OLD", "-90 days", 10.0, 100), ("ZZAVT_NULL", "-1 days", 10.0, None)])
        conn.commit()
    finally:
        if conn:
            conn.close()

    assert db_helpers.average_value_traded(["ZZAVT_A", "ZZAVT_OLD", "ZZAVT_NULL"]) == {"ZZAVT_A": 2000.0}
    assert db_helpers.average_value_traded([]) == {}
