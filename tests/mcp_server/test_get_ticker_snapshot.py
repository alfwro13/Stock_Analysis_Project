"""get_ticker_snapshot tool: held vs watchlist-only vs universe-only vs unknown tickers, cache-first price with a Yahoo fallback, extended hours kept apart, documented units, stale and missing parts, no write to the database."""
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from data_sources.types import Fetched
from db import mcp_write_log as log
from db import data_source_stores as stores
from constants import IMPLIED_MOVE_REASONS, MCP_NEXT_EARNINGS_GRACE_DAYS, MCP_SNAPSHOT_DETAIL_ROWS
from db.helpers import sentiment_max_age_days
from mcp_server import caller, research
from mcp_server.envelope import iso_utc
from mcp_server.freshness import pending as real_pending
from mcp_server.tools import get_ticker_snapshot
from pages import page_data_stock
from scheduling.scheduler_manifest import job_label
from db.database import add_transaction, create_account, get_connection
from db.account_store import add_watchlist_item, get_watchlist_account, upsert_holding_price_limit

from .helpers import ACCOUNT_TABLES, EXPECTED_TOOLS, call, error_text, table_counts, tool_data

pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "market_pulse_cache", "mcp_write_log", "data_provenance", "scheduler_run_history", "news_articles", "asset_profiles", "trap_monitor_results", "insider_transactions", "analyst_actions", "analyst_ratings", "eps_quarters", "earnings_volatility")

HELD, WATCHED, UNIVERSE, EMPTY_HELD, THIN = "ZZSNAPH", "ZZSNAPW", "ZZSNAPQ", "ZZSNAPN", "ZZSNAPT"
_TICKERS = (HELD, WATCHED, UNIVERSE, EMPTY_HELD, THIN)
_SNAPSHOT = {
    "market_state": "REGULAR", "regular_price": 101.5, "regular_change": 1.5, "regular_change_pct": 1.5, "regular_previous_close": 100.0,
    "pre_market_price": 103.0, "pre_market_change": 3.0, "pre_market_change_pct": 3.0,
    "post_market_price": 99.0, "post_market_change": -1.0, "post_market_change_pct": -1.0,
}


def _delete_cached_price(ticker):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


def _utc(days_ago=0, seconds_ago=0):
    return datetime.now(timezone.utc) - timedelta(days=days_ago, seconds=seconds_ago)


def _stamp(moment):
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _day(days_ago=0):
    return _utc(days_ago).strftime("%Y-%m-%d")


@pytest.fixture(autouse=True)
def _features_live(monkeypatch):
    monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)


@pytest.fixture(autouse=True)
def yahoo():
    with patch("data_sources.yahoo.yahoo_engine") as engine:
        engine.get_quote_snapshot.side_effect = AssertionError("a test that expects a Yahoo call must set a return value")
        yield engine


@pytest.fixture
def fundamentals_dir(tmp_path):
    with patch("config.FUNDAMENTALS_DIR", tmp_path):
        yield tmp_path


@pytest.fixture
def book(fundamentals_dir):
    live_epoch = time.time() - 60
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, sector, currency, country, quote_type, current_price, "
            "trend_50d, trend_200d, rsi_14, atr_stop_loss, fifty_two_week_low, fifty_two_week_high, trailing_pe, forward_pe, "
            "peter_lynch_peg, price_to_book, price_to_sales, free_cash_flow, profit_margin, roe, revenue_growth, debt_to_equity, current_ratio, "
            "operating_cash_flow, dividend_yield, ex_dividend_date, target_price, analyst_rating, next_earnings_date, short_interest, "
            "institutional_ownership, beta, overall_signal, composite_score, piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, forensic_flags) "
            "VALUES (?, ?, 'Held Corp', 'Technology', 'GBp', 'United Kingdom', 'EQUITY', 120.0, 'UP', 'UP', 55.0, 95.0, 80.0, 140.0, 18.0, 15.0, "
            "1.1, 3.0, 2.5, 5e8, 0.21, 0.15, 0.08, 30.0, 1.8, 7e8, 0.03, '2026-09-01', 150.0, 'buy', ?, 0.02, 0.6, 1.1, 'BUY', 70, "
            "8, 3.4, -2.5, ?, '')",
            (HELD, _stamp(_utc(seconds_ago=3600)), _day(-20), _stamp(_utc(days_ago=10))),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, current_price, overall_signal) "
            "VALUES (?, ?, 'Watched Inc', 'USD', 'EQUITY', 40.0, 'HOLD')",
            (WATCHED, _stamp(_utc(seconds_ago=3600))),
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, current_price, overall_signal) "
            "VALUES (?, ?, 'Thin Corp', 'USD', 'EQUITY', 0.0, 'HOLD')",
            (THIN, _stamp(_utc(seconds_ago=3600))),
        )
        for ticker, close in ((HELD, 119.0), (UNIVERSE, 12.0)):
            conn.execute(
                "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, volume, rsi_14, macd, macd_signal, macd_hist, sma_50, sma_200, "
                "volume_surge, bullish_cross, ml_confidence_score, ml_scored_at, mom_1m, mom_3m, mom_6m, mom_12m_skip1m, atr_pct, hist_vol_20, "
                "rel_strength_5d, rel_strength_20d, price_q10, price_q50, price_q90, quantile_scored_at, var_95, cvar_95, sentiment_score, sentiment_scored_at) "
                "VALUES (?, ?, ?, 1000, 55.0, 1.2, 1.0, 0.2, 110.0, 100.0, 1, 0, 72.5, datetime('now'), 0.04, 0.08, 0.12, 0.2, 0.02, 0.25, 0.01, 0.03, 100.0, 123.4567, 140.0, datetime('now'), 0.031, 0.045, 0.35, datetime('now'))",
                (ticker, _day(1), close),
            )
        conn.execute(
            "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, historical_cagr, anchor_type, expectation_gap, "
            "verdict, discount_rate, terminal_growth, risk_free, risk_free_source, beta, fcf_base, fcf_base_type, market_cap, enterprise_value, "
            "currency, implied_revenue_cagr, revenue_status) "
            "VALUES (?, ?, 'ok', 0.12, 0.08, 'fcf_cagr', 0.04, 'Reasonable', 0.09, 0.025, 0.04, 'fred', 1.1, 5e8, 'ttm', 8e9, 8.5e9, 'GBP', 0.07, 'ok')",
            # Stamped now: once another test registers quant_analysis_job, staleness is judged against its 18:00 run, which an older stamp can predate.
            (HELD, _stamp(_utc())),
        )
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, "
            "extended_price, extended_change_pts, extended_change_pct, extended_session, extended_quote_time) VALUES (?, 'Held Corp', 121.0, 1.5, 1.25, 1, ?, 125.0, 4.0, 3.3, 'pre', ?)",
            (HELD, live_epoch, live_epoch - 300),
        )
        conn.commit()
    finally:
        conn.close()
    held_account = create_account("SnapAccA", "GBP", initial_cash=0.0)
    other_account = create_account("SnapAccB", "GBP", initial_cash=0.0)
    add_transaction(held_account, "Buy", "2026-01-05", ticker=HELD, currency="GBP", quantity=10, unit_price=100, exchange_rate=1.0)
    add_transaction(other_account, "Buy", "2026-01-06", ticker=HELD, currency="GBP", quantity=2, unit_price=110, exchange_rate=1.0)
    add_transaction(other_account, "Buy", "2026-01-06", ticker=EMPTY_HELD, currency="GBP", quantity=3, unit_price=5, exchange_rate=1.0)
    watchlist = get_watchlist_account()
    add_watchlist_item(watchlist["id"], WATCHED, currency="USD", quote_type="EQUITY")
    add_watchlist_item(watchlist["id"], HELD, currency="GBp", quote_type="EQUITY")
    upsert_holding_price_limit(held_account, HELD, low_limit=100.0, high_limit=150.0)
    upsert_holding_price_limit(watchlist["id"], HELD, low_limit=90.0)
    ids = {"held": held_account, "other": other_account, "watchlist": watchlist["id"], "live_epoch": live_epoch}
    try:
        yield ids
    finally:
        conn = get_connection()
        try:
            for account_id in (held_account, other_account):
                for table in ACCOUNT_TABLES:
                    conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
                conn.execute("DELETE FROM holding_price_limits WHERE account_id = ?", (account_id,))
                conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ?", (watchlist["id"],))
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ?", (watchlist["id"],))
            for table in ("stock_signals", "quant_signals", "market_pulse_cache", "reverse_dcf"):
                conn.executemany(f"DELETE FROM {table} WHERE ticker = ?", [(t,) for t in _TICKERS])
            conn.commit()
        finally:
            conn.close()


def _job_succeeded(job_id, finished_at):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, 'scheduled', 'success')",
            (job_id, finished_at, finished_at),
        )
        conn.commit()
    finally:
        conn.close()


BEFORE_TRACKED = "2025-12-01 00:00:00"
AFTER_TRACKED = "2099-01-01 00:00:00"
DUE_BEFORE_TRACKED = datetime(2025, 11, 30, tzinfo=timezone.utc).timestamp()
DUE_AFTER_TRACKED = datetime(2025, 12, 15, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def due_run(monkeypatch):
    """Sets the epoch of every job's last due run and records which jobs were asked about."""
    asked = []

    def set_due(epoch):
        def last_due(job_id, now=None, lookback_days=8):
            asked.append(job_id)
            return epoch
        monkeypatch.setattr("scheduling.scheduler_engine.last_due_run_epoch", last_due)
        return asked
    return set_due


def _snapshot(client, ticker=HELD):
    return tool_data(call(client, "get_ticker_snapshot", {"ticker": ticker}))


class TestHeldTicker:
    def test_envelope_and_coverage(self, mcp_client, book):
        data = _snapshot(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "units", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        body = data["data"]
        assert (body["ticker"], body["name"], body["coverage"]) == (HELD, "Held Corp", "full")
        assert (body["sector"], body["country"], body["quote_type"]) == ("Technology", "United Kingdom", "EQUITY")
        assert data["missing"] == []

    def test_envelope_as_of_is_the_newest_data_and_an_old_signals_row_still_makes_it_behind(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (_stamp(_utc(days_ago=10)), HELD))
            conn.commit()
        finally:
            conn.close()
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            data = _snapshot(mcp_client)
        parts = [v["as_of"] for v in data["data"].values() if isinstance(v, dict) and isinstance(v.get("as_of"), str) and len(v["as_of"]) == 20]
        assert data["as_of"] == max(parts) and data["age_seconds"] < 600
        assert data["data"]["technicals"]["as_of"] < data["as_of"]
        assert data["stale"] is True and data["freshness"]["status"] == "behind"

    def test_price_comes_from_the_shared_cache_and_never_calls_yahoo(self, mcp_client, book, yahoo):
        price = _snapshot(mcp_client)["data"]["price"]
        assert (price["value"], price["currency"], price["source"]) == (121.0, "GBp", "shared_cache")
        assert (price["day_change"], price["day_change_pct"]) == (1.5, 1.25)
        assert price["stale"] is False
        assert price["as_of"] == datetime.fromtimestamp(book["live_epoch"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        yahoo.get_quote_snapshot.assert_not_called()

    def test_a_cached_price_from_another_source_names_it(self, mcp_client, book, yahoo):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('quote_snapshot', ?, 'price', 'finviz', '2026-12-01 00:00:00')", (HELD,))
            conn.commit()
        finally:
            conn.close()
        assert _snapshot(mcp_client)["data"]["price"]["source"] == "finviz"
        yahoo.get_quote_snapshot.assert_not_called()

    def test_units_state_the_per_exchange_staleness_rule_with_its_grace_minutes(self, mcp_client, book):
        units = _snapshot(mcp_client)["units"]["price.stale"]
        assert "own exchange session" in units and "15 minutes" in units and "{" not in units

    def test_extended_hours_is_a_separate_object_never_merged_into_the_price(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        assert body["price"]["value"] == 121.0 and body["price"]["day_change_pct"] == 1.25
        assert body["extended_hours"] == {"session": "pre", "price": 125.0, "change": 4.0, "change_pct": 3.3, "as_of": body["extended_hours"]["as_of"]}

    def test_extended_hours_carries_the_time_of_the_tick_not_of_the_price_row(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        moment = lambda text: datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
        assert (moment(body["price"]["as_of"]) - moment(body["extended_hours"]["as_of"])).total_seconds() == pytest.approx(300, abs=1)

    def test_extended_hours_without_a_tick_time_is_null_and_named_in_missing(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET extended_quote_time = NULL WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["extended_hours"]["as_of"] is None and data["data"]["extended_hours"]["price"] == 125.0
        assert any("extended_hours.as_of is null" in item for item in data["missing"]) and data["incomplete"] is True

    def test_units_explain_that_extended_hours_as_of_is_the_tick_time(self, mcp_client, book):
        units = _snapshot(mcp_client)["units"]["extended_hours"]
        assert "preMarketTime" in units and "no stale flag" in units

    def test_trend_unit_defines_the_label_as_the_sma_direction_not_price_against_the_sma(self, mcp_client, book):
        unit = _snapshot(mcp_client)["units"]["trend"]
        assert "21 trading days earlier" in unit and "compare price with sma_50/sma_200" in unit and "price is above the SMA" not in unit

    def test_trend_and_technicals_use_the_documented_units(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        assert body["trend"]["trend_50d"] == "UP" and body["trend"]["sma_50"] == 110.0 and body["trend"]["sma_200"] == 100.0
        assert (body["trend"]["fifty_two_week_low"], body["trend"]["fifty_two_week_high"], body["trend"]["atr_stop_loss"]) == (80.0, 140.0, 95.0)
        technicals = body["technicals"]
        assert (technicals["rsi_14"], technicals["atr_pct"], technicals["mom_1m"], technicals["hist_vol_20"]) == (55.0, 0.02, 0.04, 0.25)
        assert (technicals["volume_surge"], technicals["bullish_cross"], technicals["close_price"]) == (True, False, 119.0)

    def test_signals_hold_the_verdict_score_and_trap_phase(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET overall_signal = 'SELL', composite_score = -41.26 WHERE ticker = ?", (HELD,))
            conn.commit()
            signals = _snapshot(mcp_client)["data"]["signals"]
            assert (signals["overall_signal"], signals["composite_score"]) == ("SELL", -41.3) and "trap_phase" not in signals
            conn.execute("INSERT INTO trap_monitor_results (ticker, phase, scan_ts) VALUES (?, 'NEUTRAL', datetime('now'))", (HELD,))
            conn.commit()
            assert "trap_phase" not in _snapshot(mcp_client)["data"]["signals"]
            conn.execute("UPDATE trap_monitor_results SET phase = 'BULL_TRAP_RISK', scan_ts = '2026-03-02 21:40:00' WHERE ticker = ?", (HELD,))
            conn.commit()
            signals = _snapshot(mcp_client)["data"]["signals"]
            assert (signals["trap_phase"], signals["trap_phase_as_of"]) == ("BULL_TRAP_RISK", "2026-03-02T21:40:00Z")
        finally:
            conn.close()

    @pytest.mark.parametrize("band, explained", [("INSUFFICIENT DATA", True), (None, False)])
    def test_a_missing_quant_score_is_explained_only_for_insufficient_data(self, mcp_client, book, band, explained):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET overall_signal = ?, composite_score = NULL WHERE ticker = ?", (band, HELD))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["signals"]["composite_score"] is None
        assert any("No Quant Score" in line for line in data["expected"]) is explained

    def test_fundamentals_keep_roe_as_a_fraction_and_debt_to_equity_on_yahoos_scale(self, mcp_client, book):
        data = _snapshot(mcp_client)
        fundamentals = data["data"]["fundamentals"]
        assert (fundamentals["roe"], fundamentals["debt_to_equity"], fundamentals["profit_margin"]) == (0.15, 30.0, 0.21)
        assert data["units"]["fundamentals"].count("are fractions (0.15 = 15%)") and data["units"]["fundamentals"].count("30 means 30% (not 0.30)")
        assert data["units"]["price.value"].count("GBp = pence")

    def test_valuation_forensic_ml_and_earnings(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        valuation = body["valuation"]
        assert (valuation["trailing_pe"], valuation["dividend_yield"], valuation["target_price"], valuation["ex_dividend_date"]) == (18.0, 0.03, 150.0, "2026-09-01")
        forensic = body["forensic_scores"]
        assert (forensic["piotroski_f_score"], forensic["altman_z_score"], forensic["beneish_m_score"]) == (8, 3.4, -2.5)
        assert forensic["as_of"] is not None and forensic["flags"] == []
        assert body["ml"]["confidence"] == 72.5 and (body["ml"]["price_q10"], body["ml"]["price_q90"]) == (100.0, 140.0)
        assert body["next_earnings"]["date"] == _day(-20)

    def test_the_recorded_median_of_the_range_is_never_answered(self, mcp_client, book):
        conn = get_connection()
        try:
            assert conn.execute("SELECT price_q50 FROM quant_signals WHERE ticker = ?", (HELD,)).fetchone()[0] == 123.4567
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert (data["data"]["ml"]["price_q10"], data["data"]["ml"]["price_q90"]) == (100.0, 140.0)
        answer = json.dumps(data)
        assert "q50" not in answer and "123.4" not in answer

    def test_ml_carries_the_time_it_was_scored_and_says_what_the_value_means(self, mcp_client, book):
        data = _snapshot(mcp_client)
        ml = data["data"]["ml"]
        scored = datetime.strptime(ml["confidence_as_of"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        assert abs((datetime.now(timezone.utc) - scored).total_seconds()) < 300 and "stale" not in ml and "freshness" not in ml
        assert "beats the median of the tickers on the same exchange" in data["units"]["ml"]
        assert "base rate is 50" in data["units"]["ml"]
        assert "Not proven" in data["units"]["ml"] and "never a reason to buy, sell, rank or filter" in data["units"]["ml"]
        assert "Null when scored over" in data["units"]["ml"] and "step function" not in data["units"]["ml"]

    def test_ml_scored_long_ago_is_null_with_no_time(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE quant_signals SET ml_scored_at = datetime('now', '-60 days') WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        ml = _snapshot(mcp_client)["data"]["ml"]
        assert (ml["confidence"], ml["confidence_as_of"], "stale" in ml) == (None, None, False)
        assert ml["price_band_as_of"] is not None and ml["as_of"] == ml["price_band_as_of"]

    def test_cached_company_dump_adds_raw_numbers_without_the_website_or_full_name(self, mcp_client, book, fundamentals_dir):
        (fundamentals_dir / f"{HELD}.json").write_text(json.dumps({
            "marketCap": 12865473536, "totalCash": 855, "totalDebt": 300, "financialCurrency": "USD", "trailingEps": 0.14,
            "exDividendDate": 1781740800, "dividendYield": 2.1, "fullTimeEmployees": 1200, "website": "https://example.com", "longName": "Example Corp Ltd", "averageVolume": 6772679,
            "trailingCashFlowStatement": {"as_of": "2026-06-30", "free_cash_flow": 80, "operating_cash_flow": 100, "capital_expenditure": -20, "stock_compensation": 7},
        }))
        extra = _snapshot(mcp_client)["data"]["fundamentals"]["extra"]
        assert (extra["free_cash_flow"], extra["stock_compensation"]) == (80, 7) and "cash_flow_as_of" not in extra
        assert (extra["market_cap"], extra["net_cash"], extra["financial_currency"], extra["trailing_eps"]) == (12865473536, 555, "USD", 0.14)
        assert (extra["ex_dividend_date"], extra["full_time_employees"], extra["average_volume"]) == ("2026-06-18", 1200, 6772679)
        assert "website" not in extra
        assert "long_name" not in extra

    def test_missing_company_dump_is_null(self, mcp_client, book):
        assert _snapshot(mcp_client)["data"]["fundamentals"]["extra"] is None

    def test_position_and_targets_cover_each_holding_account_and_the_watchlist(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        assert body["position"] == {"held": True, "in_watchlist": True, "total_shares": 12}
        rows = {r["account_name"]: r for r in body["position_targets"]}
        assert rows["SnapAccA"] == {
            "account_type": "Trading", "scope_id": f"acct:{book['held']}", "account_name": "SnapAccA", "shares": 10,
            "low_limit": 100.0, "high_limit": 150.0,
        }
        assert "low_limit" not in rows["SnapAccB"] and "high_limit" not in rows["SnapAccB"]
        watchlist = next(r for r in body["position_targets"] if r["account_type"] == "Watchlist")
        assert (watchlist["scope_id"], watchlist["shares"], watchlist["low_limit"], "high_limit" in watchlist) == (None, None, 90.0, False)

    def test_lowercase_input_is_matched_and_surrounding_space_trimmed(self, mcp_client, book):
        assert _snapshot(mcp_client, f"  {HELD.lower()} ")["data"]["ticker"] == HELD


class TestWatchlistOnlyTicker:
    def test_is_served_with_a_watchlist_target_row_and_no_position(self, mcp_client, book):
        data = _snapshot(mcp_client, WATCHED)
        body = data["data"]
        assert body["position"] == {"held": False, "in_watchlist": True, "total_shares": None}
        assert [r["account_type"] for r in body["position_targets"]] == ["Watchlist"]
        assert body["price"]["value"] == 40.0 and body["price"]["currency"] == "USD" and body["price"]["source"] == "nightly_price"
        assert body["price"]["day_change_pct"] is None and "extended_hours" not in body
        assert body["technicals"]["rsi_14"] is None
        assert any("No Quant Scan row" in item for item in data["missing"])


class TestUniverseOnlyTicker:
    def test_serves_technicals_only_and_calls_yahoo_for_the_missing_price(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        data = _snapshot(mcp_client, UNIVERSE)
        body = data["data"]
        assert body["coverage"] == "universe_scan_only"
        assert body["technicals"]["rsi_14"] == 55.0 and body["technicals"]["close_price"] == 12.0
        assert body["ml"]["confidence"] == 72.5 and body["ml"]["confidence_as_of"] is not None and body["ml"]["price_band_as_of"] is not None
        assert body["trend"]["trend_50d"] is None and body["trend"]["sma_50"] == 110.0
        assert body["valuation"] is None and body["fundamentals"] is None and body["forensic_scores"] is None and body["next_earnings"] is None
        assert body["position"]["held"] is False and body["position_targets"] == []
        assert body["quote_type"] is None and body["country"] is None
        assert body["price"]["source"] == "yahoo_live" and body["price"]["currency"] is None
        assert any("Universe scan only" in item for item in data["missing"]) and data["incomplete"] is True
        yahoo.get_quote_snapshot.assert_called_once_with(UNIVERSE)

    def test_the_quote_currency_comes_from_the_asset_profile_when_no_signal_holds_one(self, mcp_client, book, yahoo):
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, 'EUR')", (UNIVERSE,))
            conn.commit()
        finally:
            conn.close()
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        data = _snapshot(mcp_client, UNIVERSE)
        assert data["data"]["price"]["currency"] == "EUR"
        assert not any("quote currency is not known" in item for item in data["missing"])

    def test_yahoo_price_keeps_regular_and_extended_values_apart_by_yahoos_own_market_state(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        for state, expected in (
            ("REGULAR", None),
            ("PRE", {"session": "pre", "price": 103.0, "change": 1.5, "change_pct": 1.48, "as_of": "2026-11-20T11:30:00Z"}),
            ("POST", {"session": "post", "price": 99.0, "change": -2.5, "change_pct": -2.46, "as_of": None}),
        ):
            yahoo.get_quote_snapshot.return_value = {**_SNAPSHOT, "market_state": state, "pre_market_time": 1795174200.0}
            _delete_cached_price(UNIVERSE)
            body = _snapshot(mcp_client, UNIVERSE)["data"]
            assert body["price"]["value"] == 101.5 and body["price"]["day_change_pct"] == 1.5
            assert (body["price"]["previous_close"], body["price"]["market_state"]) == (100.0, state)
            assert body.get("extended_hours") == expected

    def test_a_yahoo_change_that_is_the_negative_of_the_previous_close_is_derived(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = {
            **_SNAPSHOT, "regular_price": 19.46, "regular_previous_close": 19.92,
            "regular_change": -19.92, "regular_change_pct": -50.6,
        }
        price = _snapshot(mcp_client, UNIVERSE)["data"]["price"]
        assert price["day_change"] == pytest.approx(-0.46) and price["day_change_pct"] == pytest.approx(-2.309, abs=1e-3)

    def test_a_failed_yahoo_quote_gives_a_null_price_and_a_marker(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = None
        data = _snapshot(mcp_client, UNIVERSE)
        assert data["data"]["price"] is None and "extended_hours" not in data["data"]
        assert any("price is null" in item for item in data["missing"]) and data["incomplete"] is True

    def test_a_placeholder_cache_row_does_not_count_as_a_cached_price(self, mcp_client, book, yahoo):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
                "VALUES (?, 'x', 0.0, 0.0, 0.0, 1, 0)", (UNIVERSE,),
            )
            conn.commit()
        finally:
            conn.close()
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        assert _snapshot(mcp_client, UNIVERSE)["data"]["price"]["source"] == "yahoo_live"


class TestHeldTickerWithoutData:
    def test_returns_an_explicit_empty_snapshot_and_never_asks_yahoo_for_a_synthetic_ticker(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        data = _snapshot(mcp_client, EMPTY_HELD)
        body = data["data"]
        assert body["coverage"] == "none" and body["name"] is None
        assert all(body[part] is None for part in ("trend", "technicals", "valuation", "fundamentals", "forensic_scores", "ml", "next_earnings"))
        assert body["position"]["held"] is True and body["position"]["total_shares"] == 3
        assert any("No stock_signals or quant_signals data yet" in item for item in data["missing"])
        assert data["incomplete"] is True

    def test_synthetic_treasury_bill_ticker_is_excluded_from_yahoo(self, mcp_client, book, yahoo):
        with patch("mcp_server.tools.get_ticker_snapshot.get_combined_holdings", return_value={"TBILL-77": {"global_shares": 1, "accounts": []}}):
            data = _snapshot(mcp_client, "TBILL-77")
        assert data["data"]["price"] is None
        yahoo.get_quote_snapshot.assert_not_called()


class TestReverseDcf:
    def test_block_carries_the_stored_row_with_assumptions(self, mcp_client, book):
        data = _snapshot(mcp_client)
        block = data["data"]["reverse_dcf"]
        assert (block["implied_fcf_cagr"], block["historical_cagr"], block["anchor_type"], block["expectation_gap"]) == (0.12, 0.08, "fcf_cagr", 0.04)
        assert (block["verdict"], block["implied_revenue_cagr"], block["revenue_status"], block["status"], block["na_reason"]) == ("Reasonable", 0.07, "ok", "ok", None)
        assert block["assumptions"] == {
            "discount_rate": 0.09, "terminal_growth": 0.025, "risk_free": 0.04, "risk_free_source": "fred", "beta": 1.1, "fcf_base": 5e8,
            "fcf_base_type": "ttm", "market_cap": 8e9, "enterprise_value": 8.5e9, "currency": "GBP",
        }
        assert "stale" not in block and block["as_of"] is not None
        assert data["missing"] == []

    def test_long_term_keys_and_reading_are_left_out_when_not_stored(self, mcp_client, book):
        block = _snapshot(mcp_client)["data"]["reverse_dcf"]
        assert not [key for key in block if key.startswith("long_term_") or key == "reading"]

    def test_long_term_values_and_the_reading_of_both_horizons(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE reverse_dcf SET long_term_cagr = 0.150049, long_term_anchor_type = 'revenue_cagr', long_term_gap = -0.030049, "
                "long_term_verdict = 'Low Hurdle', long_term_years = 10 WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        block = data["data"]["reverse_dcf"]
        assert (block["long_term_cagr"], block["long_term_anchor_type"], block["long_term_gap"], block["long_term_verdict"], block["long_term_years"]) == (
            0.15, "revenue_cagr", -0.03, "Low Hurdle", 10)
        assert block["reading"] == "Achievable on both" and "long_term_na_reason" not in block
        assert (block["verdict"], block["expectation_gap"]) == ("Reasonable", 0.04)
        assert "long_term_*" in data["units"]["reverse_dcf"]

    def test_only_the_reason_when_there_is_no_long_term_view(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE reverse_dcf SET long_term_na_reason = 'LSE Data is off' WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        block = _snapshot(mcp_client)["data"]["reverse_dcf"]
        assert [key for key in block if key.startswith("long_term_") or key == "reading"] == ["long_term_na_reason"]
        assert block["long_term_na_reason"] == "LSE Data is off"

    def test_units_state_fractions_gap_currency_vocabulary_and_equity_basis(self, mcp_client, book):
        units = _snapshot(mcp_client)["units"]["reverse_dcf"]
        for text in ("fractions (0.07 = 7%)", "fraction points", "assumptions.currency", "Priced for Perfection", "equity-based"):
            assert text in units

    def test_an_old_run_is_stale(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE reverse_dcf SET computed_at = ? WHERE ticker = ?", (_stamp(_utc(days_ago=9)), HELD))
            conn.commit()
        finally:
            conn.close()
        assert _snapshot(mcp_client)["data"]["reverse_dcf"]["stale"] is True

    def test_a_ticker_without_a_row_gets_null_and_a_missing_line(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["reverse_dcf"] is None
        assert any("Reverse DCF" in item for item in data["missing"]) and data["incomplete"] is True
        assert not any("Reverse DCF" in item for item in data["expected"])

    def test_a_missing_row_for_a_ticker_added_after_the_last_run_is_expected(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        _job_succeeded("quant_analysis_job", BEFORE_TRACKED)
        data = _snapshot(mcp_client)
        assert data["data"]["reverse_dcf"] is None
        assert any("No Reverse DCF has been computed" in item and "it was added after the last" in item for item in data["expected"])
        assert not any("Reverse DCF" in item for item in data["missing"]) and data["incomplete"] is False

    def test_a_missing_row_when_the_job_is_behind_its_schedule_stays_missing(self, mcp_client, book, due_run):
        due_run(DUE_AFTER_TRACKED)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        _job_succeeded("quant_analysis_job", BEFORE_TRACKED)
        data = _snapshot(mcp_client)
        assert any("Reverse DCF" in item for item in data["missing"]) and not any("Reverse DCF" in item for item in data["expected"])
        assert data["incomplete"] is True

    def test_a_missing_row_for_a_ticker_older_than_the_last_run_stays_missing(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        _job_succeeded("quant_analysis_job", AFTER_TRACKED)
        data = _snapshot(mcp_client)
        assert any("Reverse DCF" in item for item in data["missing"]) and not any("Reverse DCF" in item for item in data["expected"])

    def test_a_missing_row_for_a_ticker_outside_the_scan_scope_is_expected(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("quant.quant_signals.QuantEngine._scan_scope", lambda: {UNIVERSE})
        conn = get_connection()
        try:
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert get_ticker_snapshot._REVERSE_DCF_OUT_OF_SCOPE in data["expected"]
        assert not any("Reverse DCF" in item for item in data["missing"])

    def test_a_universe_only_ticker_has_no_block(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        assert _snapshot(mcp_client, UNIVERSE)["data"]["reverse_dcf"] is None


class TestStaleAndMissingData:
    def test_old_nightly_data_marks_each_part_stale(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (_stamp(_utc(days_ago=9)), HELD))
            conn.execute("UPDATE quant_signals SET date = ? WHERE ticker = ?", (_day(9), HELD))
            conn.commit()
        finally:
            conn.close()
        body = _snapshot(mcp_client)["data"]
        assert body["trend"]["stale"] is True and body["technicals"]["stale"] is True
        assert body["valuation"]["stale"] is True and body["fundamentals"]["stale"] is True
        assert body["price"]["stale"] is False

    def test_fresh_nightly_data_is_not_stale(self, mcp_client, book):
        body = _snapshot(mcp_client)["data"]
        assert all("stale" not in body[part] and "freshness" not in body[part] for part in ("trend", "technicals", "valuation", "fundamentals"))

    def test_trend_is_null_not_down_when_the_moving_average_is_missing(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE quant_signals SET sma_50 = NULL, sma_200 = NULL WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        trend = _snapshot(mcp_client)["data"]["trend"]
        assert (trend["trend_50d"], trend["trend_200d"], trend["sma_50"]) == (None, None, None)

    @pytest.mark.parametrize("days, listed", [(1, "expected"), (MCP_NEXT_EARNINGS_GRACE_DAYS, "expected"), (MCP_NEXT_EARNINGS_GRACE_DAYS + 1, "missing")])
    def test_a_just_passed_earnings_date_is_expected_and_an_old_one_missing(self, mcp_client, book, days, listed):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_date = ? WHERE ticker = ?", (_day(days), HELD))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        found = [name for name in ("missing", "expected") for line in data[name] if line.startswith("No source has a current earnings date")]
        assert found == [listed]

    def test_scores_not_judged_for_flags_are_not_passed_off_as_clean(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET forensic_flags = NULL WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert "flags" not in data["data"]["forensic_scores"]
        assert any("not a clean result" in line for line in data["expected"])

    def test_a_company_of_unknown_industry_is_named_as_such_instead_of_unsuited(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET forensic_flags = '', forensic_unsuited = 'piotroski,altman,beneish,industry_unknown' WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        forensic = _snapshot(mcp_client)["data"]["forensic_scores"]
        assert forensic["industry_unknown"] is True and "not_suited" not in forensic

    def test_missing_forensic_scores_and_a_past_earnings_date_are_reported(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE stock_signals SET forensic_last_updated = NULL, piotroski_f_score = NULL, altman_z_score = NULL, beneish_m_score = NULL, "
                "next_earnings_date = ? WHERE ticker = ?", (_day(30), HELD),
            )
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["forensic_scores"]["piotroski_f_score"] is None and data["data"]["forensic_scores"]["as_of"] is None
        assert any("Forensic scores have not been computed for this ticker" in item for item in data["missing"])
        assert not any("by design" in item for item in data["missing"])
        assert f"No source has a current earnings date for this ticker: the last one stored ({_day(30)}) is in the past" in data["missing"]
        assert data["data"]["next_earnings"]["date"] is None
        assert data["incomplete"] is True

    @pytest.mark.parametrize("implied, reason", [(7.16, None), (None, "no_extra_move")])
    def test_the_stored_earnings_moves_come_with_the_next_report(self, mcp_client, book, implied, reason):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO earnings_volatility (ticker, next_earnings_date, implied_move_pct, implied_move_reason, past_move_min_pct, past_move_max_pct, "
                "past_move_count, move_sessions, last_updated) VALUES (?, ?, ?, ?, 2.5, 9.0, 4, 1, '2026-01-02 06:00:00')",
                (HELD, _day(-20), implied, reason),
            )
            conn.commit()
        finally:
            conn.close()
        moves = _snapshot(mcp_client)["data"]["next_earnings"]["moves"]
        only = {"implied_pct": implied} if implied is not None else {"implied_reason": IMPLIED_MOVE_REASONS[reason]}
        assert moves == {"as_of": "2026-01-02T06:00:00Z", "past_min_pct": 2.5, "past_max_pct": 9.0, "past_reports": 4, "sessions": 1, **only}

    def test_no_scan_of_this_report_gives_no_moves(self, mcp_client, book):
        assert "moves" not in _snapshot(mcp_client)["data"]["next_earnings"]

    @pytest.mark.parametrize("offset, flag, marked", [(-20, 1, True), (-20, 0, False), (-20, None, False), (30, 1, False)])
    def test_an_upcoming_date_yahoo_estimates_is_marked(self, mcp_client, book, offset, flag, marked):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_date = ?, next_earnings_is_estimate = ? WHERE ticker = ?", (_day(offset), flag, HELD))
            conn.commit()
        finally:
            conn.close()
        assert _snapshot(mcp_client)["data"]["next_earnings"].get("estimated") == (True if marked else None)

    def test_an_unparseable_earnings_date_is_null_not_a_placeholder(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_date = 'not-a-date' WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        assert _snapshot(mcp_client)["data"]["next_earnings"]["date"] is None

    def test_a_zero_price_row_yields_a_null_trend_not_a_down_trend(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = None
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, sma_50, sma_200) VALUES (?, ?, 1.0, 5.0, 6.0)", (THIN, _day(1)))
            conn.commit()
        finally:
            conn.close()
        trend = _snapshot(mcp_client, THIN)["data"]["trend"]
        assert (trend["trend_50d"], trend["trend_200d"], trend["sma_50"]) == (None, None, 5.0)


def _clear_forensic(ticker):
    conn = get_connection()
    try:
        conn.execute("UPDATE stock_signals SET forensic_last_updated = NULL WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


class TestForensicMissingWording:
    def _line(self, mcp_client, next_run):
        _clear_forensic(HELD)
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine, \
             patch("mcp_server.tools.get_ticker_snapshot.next_run_epoch", return_value=next_run):
            engine.return_value.get_all_tickers.return_value = [HELD]
            data = _snapshot(mcp_client)
        assert get_ticker_snapshot._FORENSIC_OUT_OF_SCOPE not in data["missing"] + data["expected"]
        return next(item for item in data["missing"] if "Forensic" in item)

    def test_an_in_scope_ticker_is_told_the_monthly_run_and_its_date(self, mcp_client, book):
        line = self._line(mcp_client, 1_800_000_000.0)
        assert "the monthly Forensic Accounting Scores run (next 2027-01-15) scores tickers whose quarterly statements Yahoo supplies" in line
        assert "scored when it is added to the Watchlist or first traded" in line and "never gets them" in line

    def test_an_unscheduled_run_names_no_date(self, mcp_client, book):
        line = self._line(mcp_client, None)
        assert "the monthly Forensic Accounting Scores run scores tickers" in line and "(next" not in line

    def test_an_out_of_scope_ticker_is_told_it_is_null_by_design(self, mcp_client, book):
        _clear_forensic(HELD)
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine:
            engine.return_value.get_all_tickers.return_value = []
            data = _snapshot(mcp_client)
        assert get_ticker_snapshot._FORENSIC_OUT_OF_SCOPE in data["expected"]
        assert get_ticker_snapshot._FORENSIC_OUT_OF_SCOPE not in data["missing"]
        assert not any("monthly Forensic" in item for item in data["missing"] + data["expected"])
        assert "not a fault" in get_ticker_snapshot._FORENSIC_OUT_OF_SCOPE

    def test_an_in_scope_ticker_added_after_the_last_run_is_expected(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        _job_succeeded("forensic_scores_job", BEFORE_TRACKED)
        _clear_forensic(HELD)
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine:
            engine.return_value.get_all_tickers.return_value = [HELD]
            data = _snapshot(mcp_client)
        assert any("Forensic scores have not been computed" in item for item in data["expected"])
        assert not any("Forensic" in item for item in data["missing"]) and data["incomplete"] is False

    def test_an_in_scope_ticker_added_after_the_last_run_of_a_job_behind_its_schedule_stays_missing(self, mcp_client, book, due_run):
        due_run(DUE_AFTER_TRACKED)
        _job_succeeded("forensic_scores_job", BEFORE_TRACKED)
        _clear_forensic(HELD)
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine:
            engine.return_value.get_all_tickers.return_value = [HELD]
            data = _snapshot(mcp_client)
        assert any("Forensic scores have not been computed" in item for item in data["missing"])
        assert not any("Forensic" in item for item in data["expected"])

    def test_an_in_scope_ticker_older_than_the_last_run_stays_missing(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        _job_succeeded("forensic_scores_job", AFTER_TRACKED)
        _clear_forensic(HELD)
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine:
            engine.return_value.get_all_tickers.return_value = [HELD]
            data = _snapshot(mcp_client)
        assert any("Forensic scores have not been computed" in item for item in data["missing"])
        assert not any("Forensic" in item for item in data["expected"])


def _ml_missing(data):
    return [line for line in data["missing"] if "ML Confidence" in line or "10-Day Price Range" in line]


def _update_quant(ticker, assignments):
    conn = get_connection()
    try:
        conn.execute(f"UPDATE quant_signals SET {assignments} WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


class TestMissingMl:
    def test_a_fresh_score_and_band_add_no_ml_line(self, mcp_client, book):
        data = _snapshot(mcp_client)
        assert _ml_missing(data) == []
        assert data["missing"] == [] and data["incomplete"] is False

    def test_a_null_score_is_named_and_makes_the_snapshot_incomplete(self, mcp_client, book):
        _update_quant(HELD, "ml_confidence_score = NULL")
        data = _snapshot(mcp_client)
        assert data["missing"] == [get_ticker_snapshot._MISSING_ML_CONFIDENCE]
        assert "only once it has 253 daily bars" in data["missing"][0]
        assert data["incomplete"] is True
        assert data["data"]["ml"]["confidence"] is None

    @pytest.mark.parametrize("column", ["price_q10", "price_q90"])
    def test_a_null_band_edge_with_a_score_names_only_the_band(self, mcp_client, book, column):
        _update_quant(HELD, f"{column} = NULL")
        data = _snapshot(mcp_client)
        assert data["missing"] == [get_ticker_snapshot._MISSING_ML_BAND]
        assert "Daily ML Inference has not written a range" in data["missing"][0]
        assert "200 daily bars" not in data["missing"][0]
        assert data["incomplete"] is True
        assert data["data"]["ml"]["confidence"] == 72.5

    @pytest.mark.parametrize("scope, by_design", [(["ZZOTHER"], True), (["ZZOTHER", HELD], False), ([], False)], ids=["outside", "inside", "no universe"])
    def test_ml_gaps_are_expected_only_for_a_ticker_daily_ml_inference_does_not_score(self, mcp_client, book, monkeypatch, scope, by_design):
        monkeypatch.setattr(get_ticker_snapshot, "get_ml_inference_tickers", lambda: scope)
        _update_quant(HELD, "ml_confidence_score = NULL, price_q10 = NULL, price_q90 = NULL")
        data = _snapshot(mcp_client)
        lines = data["expected"] if by_design else data["missing"]
        assert [line.startswith(text) for line, text in zip(lines, (get_ticker_snapshot._MISSING_ML_CONFIDENCE, get_ticker_snapshot._MISSING_ML_BAND), strict=True)] == [True, True]
        assert all(line.endswith("this ticker is in none of them") for line in lines) is by_design
        assert data["incomplete"] is not by_design

    def test_in_a_yahoo_outage_the_gap_is_expected_and_names_it(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr(get_ticker_snapshot, "too_few_prices", lambda: "Yahoo Finance has not answered since 1 Jan")
        _update_quant(HELD, "ml_confidence_score = NULL")
        data = _snapshot(mcp_client)
        assert [line.endswith("; Yahoo Finance has not answered since 1 Jan") for line in data["expected"]] == [True] and data["incomplete"] is False

    def test_a_score_older_than_the_freshness_window_counts_as_null(self, mcp_client, book):
        _update_quant(HELD, "ml_scored_at = datetime('now', '-60 days')")
        data = _snapshot(mcp_client)
        assert get_ticker_snapshot._MISSING_ML_CONFIDENCE in data["missing"]
        assert data["incomplete"] is True

    def test_a_band_scored_alone_is_dated_by_its_own_time_while_the_score_is_null(self, mcp_client, book):
        _update_quant(HELD, "ml_confidence_score = NULL, ml_scored_at = NULL, quantile_scored_at = datetime('now', '-1 days')")
        data = _snapshot(mcp_client)
        ml = data["data"]["ml"]
        assert (ml["price_q10"], ml["price_q90"]) == (100.0, 140.0)
        assert ml["confidence"] is None and ml["confidence_as_of"] is None
        assert ml["price_band_as_of"] is not None and ml["as_of"] == ml["price_band_as_of"]
        assert not any("10-Day Price Range" in line for line in data["missing"])
        assert get_ticker_snapshot._MISSING_ML_CONFIDENCE in data["missing"]

    def test_as_of_is_the_older_of_the_two_times(self, mcp_client, book):
        _update_quant(HELD, "quantile_scored_at = datetime('now', '-2 days')")
        ml = _snapshot(mcp_client)["data"]["ml"]
        assert ml["as_of"] == ml["price_band_as_of"] and ml["price_band_as_of"] < ml["confidence_as_of"]

    def test_a_pending_confidence_does_not_hide_a_missing_band(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: {"feature": "ML Confidence"} if key == "ml_confidence" else None)
        _update_quant(HELD, "ml_confidence_score = NULL, price_q10 = NULL, price_q90 = NULL")
        data = _snapshot(mcp_client)
        assert get_ticker_snapshot._MISSING_ML_BAND in data["missing"]
        assert get_ticker_snapshot._MISSING_ML_CONFIDENCE not in data["missing"]

    def test_a_pending_band_is_not_named_missing(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: {"feature": "10-Day Price Range"} if key == "ml_price_band" else None)
        _update_quant(HELD, "price_q10 = NULL, price_q90 = NULL")
        data = _snapshot(mcp_client)
        assert get_ticker_snapshot._MISSING_ML_BAND not in data["missing"]

    def test_a_band_older_than_the_window_is_null_with_no_time_and_named_missing(self, mcp_client, book):
        _update_quant(HELD, "quantile_scored_at = datetime('now', '-60 days')")
        data = _snapshot(mcp_client)
        assert data["data"]["ml"]["price_q10"] is None and data["data"]["ml"]["price_band_as_of"] is None
        assert get_ticker_snapshot._MISSING_ML_BAND in data["missing"]

    def test_no_quant_row_gives_only_the_quant_line_with_the_bars_reason(self, mcp_client, book):
        data = _snapshot(mcp_client, WATCHED)
        assert _ml_missing(data) == []
        assert any("No Quant Scan row" in line and "100 daily bars" in line for line in data["missing"])
        assert not any("No Quant Scan row" in line for line in data["expected"])

    def test_no_quant_row_on_a_short_history_ticker_is_expected(self, mcp_client, book):
        with patch("mcp_server.tools.get_ticker_snapshot.short_history_tickers", return_value={WATCHED}) as short:
            data = _snapshot(mcp_client, WATCHED)
        short.assert_called_once_with([WATCHED])
        assert any("No Quant Scan row" in line and line.endswith("; this ticker has fewer stored bars") for line in data["expected"])
        assert not any("No Quant Scan row" in line for line in data["missing"])

    def test_a_null_score_on_a_ticker_short_of_the_ml_bars_is_expected(self, mcp_client, book):
        _update_quant(HELD, "ml_confidence_score = NULL")
        with patch("mcp_server.tools.get_ticker_snapshot.short_history_tickers", return_value={HELD}) as short:
            data = _snapshot(mcp_client)
        short.assert_called_with([HELD], 253)
        assert data["missing"] == []
        assert any(line.startswith(get_ticker_snapshot._MISSING_ML_CONFIDENCE) and line.endswith("; this ticker has fewer stored bars") for line in data["expected"])

    @pytest.mark.restore_tables("quant_signals")
    def test_a_row_without_a_close_from_another_job_is_not_a_quant_scan_row(self, mcp_client, book):
        """SKHY shape: a sentiment/VaR row dated months back is the newest quant_signals row of a recent listing."""
        conn = get_connection()
        try:
            conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (HELD,))
            conn.execute("INSERT INTO quant_signals (ticker, date, sentiment_score) VALUES (?, '2026-07-24', 0.1)", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert any("No Quant Scan row" in line for line in data["missing"] + data["expected"])
        assert not data["data"]["technicals"]["as_of"].startswith("2026-07-24")

    def test_a_newer_unbanded_row_does_not_hide_a_banded_older_row(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES (?, ?, 120.0)", (HELD, _day(0)))
            conn.execute("UPDATE quant_signals SET quantile_scored_at = datetime('now', '-1 days') WHERE ticker = ? AND date = ?", (HELD, _day(1)))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        ml = data["data"]["ml"]
        assert (ml["price_q10"], ml["price_q90"]) == (100.0, 140.0)
        assert ml["price_band_as_of"] is not None
        assert not any("10-Day Price Range" in line for line in data["missing"])

    def test_a_newer_unbanded_row_beside_a_band_past_the_window_names_the_inference_gap(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES (?, ?, 120.0)", (HELD, _day(0)))
            conn.execute("UPDATE quant_signals SET quantile_scored_at = datetime('now', '-60 days') WHERE ticker = ? AND date = ?", (HELD, _day(1)))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["ml"]["price_q10"] is None and data["data"]["ml"]["price_band_as_of"] is None
        assert get_ticker_snapshot._MISSING_ML_BAND in data["missing"]
        assert "Daily ML Inference has not written a range" in get_ticker_snapshot._MISSING_ML_BAND

    def test_a_ticker_outside_the_universe_gets_no_ml_line(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        data = _snapshot(mcp_client, EMPTY_HELD)
        assert _ml_missing(data) == []
        assert any("No stock_signals or quant_signals data yet" in line for line in data["missing"])


class TestArguments:
    def test_unknown_ticker_is_a_clear_not_found_that_does_not_echo_the_input(self, mcp_client, book, yahoo):
        message = error_text(call(mcp_client, "get_ticker_snapshot", {"ticker": "ZZNOSUCH"}))
        assert message.startswith("Unknown ticker.") and "ZZNOSUCH" not in message
        yahoo.get_quote_snapshot.assert_not_called()

    def test_unknown_ticker_text_points_to_find_ticker_and_research_tickers(self, mcp_client, book, yahoo):
        message = error_text(call(mcp_client, "get_ticker_snapshot", {"ticker": "ZZNOSUCH"}))
        assert "find_ticker" in message and "research_tickers" in message

    @pytest.mark.parametrize("bad", ["", "   ", "../etc/passwd", "AAA BBB", "A;B", "AAPL\nX", "ü"])
    def test_malformed_ticker_is_refused_before_any_lookup(self, mcp_client, bad, yahoo):
        message = error_text(call(mcp_client, "get_ticker_snapshot", {"ticker": bad}))
        assert message.startswith("Invalid ticker:")
        assert bad.strip() == "" or bad.strip() not in message
        yahoo.get_quote_snapshot.assert_not_called()

    def test_over_long_ticker_is_refused(self, mcp_client):
        response = call(mcp_client, "get_ticker_snapshot", {"ticker": "A" * 65})
        assert response.json()["result"]["isError"] is True

    def test_ticker_is_required(self, mcp_client):
        assert call(mcp_client, "get_ticker_snapshot", {}).json()["result"]["isError"] is True

    def test_tool_is_listed_with_a_ticker_parameter_capped_at_64(self, mcp_client):
        from .helpers import rpc
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        assert "get_ticker_snapshot" in EXPECTED_TOOLS
        schema = tools["get_ticker_snapshot"]["inputSchema"]
        assert schema["required"] == ["ticker"] and schema["properties"]["ticker"]["maxLength"] == 64


def get_pulse_rows(ticker):
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM market_pulse_cache WHERE ticker = ?", (ticker,)).fetchone()[0]
    finally:
        conn.close()


class TestSafety:
    def test_failure_returns_fixed_text_not_the_exception(self, mcp_client, book):
        with patch("mcp_server.prices.get_all_cached_pulse", side_effect=RuntimeError("secret-path /etc/shadow")):
            response = call(mcp_client, "get_ticker_snapshot", {"ticker": HELD})
        assert response.json()["result"]["isError"] is True
        assert "secret-path" not in response.text and "/etc/shadow" not in response.text

    def test_leaves_the_database_unchanged_for_every_kind_of_ticker(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        before = table_counts()
        for ticker in (HELD, WATCHED, UNIVERSE, EMPTY_HELD):
            _snapshot(mcp_client, ticker)
        after = table_counts()
        assert {t: n - before[t] for t, n in after.items() if n != before[t]} == {"market_pulse_cache": after["market_pulse_cache"] - before["market_pulse_cache"]}
        assert get_pulse_rows(UNIVERSE) == 1

    def test_a_quote_from_another_source_is_labelled_and_saved_with_that_source(self, mcp_client, book):
        _delete_cached_price(UNIVERSE)
        fetched = Fetched(value=_SNAPSHOT, source="testsrc", fetched_at=time.time())
        with patch("mcp_server.tools.get_ticker_snapshot.router.get", return_value=fetched), \
                patch("mcp_server.tools.get_ticker_snapshot.upsert_live_price") as upsert:
            data = _snapshot(mcp_client, UNIVERSE)
        assert data["data"]["price"]["source"] == "testsrc_live"
        assert upsert.call_args.kwargs["source"] == "testsrc"

    def test_the_snapshot_regular_market_time_is_saved_as_the_quote_time(self, mcp_client, book):
        _delete_cached_price(UNIVERSE)
        fetched = Fetched(value={**_SNAPSHOT, "regular_market_time": 1795174200.0}, source="yahoo", fetched_at=time.time())
        with patch("mcp_server.tools.get_ticker_snapshot.router.get", return_value=fetched), \
                patch("mcp_server.tools.get_ticker_snapshot.upsert_live_price") as upsert:
            price = _snapshot(mcp_client, UNIVERSE)["data"]["price"]
        assert upsert.call_args.kwargs["quote_time"] == 1795174200.0
        assert price["as_of"] == iso_utc(1795174200.0)

    def test_a_cached_price_shows_when_it_was_made_and_is_judged_by_its_fetch(self, mcp_client, book):
        # Fetched after every other seeded stamp, so the answer's as_of would show the fetch if it still counted it.
        fetched = time.time() + 60
        made = fetched - 13 * 3600
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET regular_quote_time = ?, last_updated = ? WHERE ticker = ?", (made, fetched, HELD))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        price = data["data"]["price"]
        assert price["as_of"] == iso_utc(made) and price["stale"] is False
        assert data["as_of"] < iso_utc(fetched)

    def test_a_live_yahoo_quote_is_saved_to_the_market_pulse_cache_and_nothing_else(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        _delete_cached_price(UNIVERSE)
        before = table_counts()
        assert _snapshot(mcp_client, UNIVERSE)["data"]["price"]["source"] == "yahoo_live"
        after = table_counts()
        assert {t: n - before[t] for t, n in after.items() if n != before[t]} == {"market_pulse_cache": 1}
        conn = get_connection()
        try:
            row = conn.execute("SELECT price, change_pts FROM market_pulse_cache WHERE ticker = ?", (UNIVERSE,)).fetchone()
        finally:
            conn.close()
        assert (row["price"], row["change_pts"]) == (101.5, 1.5)
        assert _snapshot(mcp_client, UNIVERSE)["data"]["price"]["source"] == "shared_cache"

    def test_load_stock_row_still_marks_its_placeholder_rows_with_the_sentinels_the_tool_reads(self):
        row, _ = page_data_stock.load_stock_row("ZZSNAPNOSUCHROW")
        assert row["overall_signal"] == page_data_stock.UNKNOWN_SIGNAL
        assert page_data_stock._quant_only_stock("X", {"date": "2026-01-01"})["overall_signal"] == page_data_stock.QUANT_ONLY_SIGNAL
        assert page_data_stock._quant_only_stock("X", {"date": "2026-01-01"})["quant_date"] == "2026-01-01"
        assert row["quantile_scored_at"] is None


@pytest.mark.restore_tables("data_migrations", "scheduler_run_history", "watchlist_target_changes")
class TestNewFeaturePending:
    """A feature that went live and whose job has not yet run is listed as pending, not as a gap in missing; once the job has succeeded an empty value is a real gap again."""

    @pytest.fixture(autouse=True)
    def _real_pending(self, monkeypatch, book):
        monkeypatch.setattr("mcp_server.freshness.pending", real_pending)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = 'quant_analysis_job'")
            conn.execute("DELETE FROM reverse_dcf WHERE ticker = ?", (HELD,))
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES ('feature_live:reverse_dcf', ?)", (_stamp(_utc(seconds_ago=90)),))
            conn.commit()
        finally:
            conn.close()

    def _dcf_missing(self, data):
        return [m for m in data["missing"] if "Reverse DCF" in m]

    def test_before_the_job_has_succeeded_the_feature_is_pending_and_not_missing(self, mcp_client, book):
        data = _snapshot(mcp_client)
        assert data["data"]["reverse_dcf"] is None
        assert self._dcf_missing(data) == []
        assert "Reverse DCF" in [entry["feature"] for entry in data["pending_features"]]
        entry = next(e for e in data["pending_features"] if e["feature"] == "Reverse DCF")
        assert "Not a fault" in entry["reason"]

    def test_after_a_success_the_missing_line_returns_and_nothing_is_pending(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES ('quant_analysis_job', ?, ?, 1.0, 'scheduled', 'success')",
                (_stamp(_utc(seconds_ago=60)), _stamp(_utc())),
            )
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert len(self._dcf_missing(data)) == 1 and data["incomplete"] is True
        assert "Reverse DCF" not in [entry["feature"] for entry in data["pending_features"]]

    def test_a_ticker_with_a_stored_run_still_reports_the_part(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO reverse_dcf (ticker, computed_at, status) VALUES (?, ?, 'ok')", (HELD, _stamp(_utc(seconds_ago=60))))
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)
        assert data["data"]["reverse_dcf"] is not None
        assert "freshness" not in data["data"]["reverse_dcf"] and "as_of" in data["data"]["reverse_dcf"]


class TestTailRiskAndSentiment:
    def test_both_parts_carry_their_values_and_dates(self, mcp_client, book):
        data = _snapshot(mcp_client)
        body = data["data"]
        assert (body["tail_risk"]["var_95"], body["tail_risk"]["cvar_95"], body["tail_risk"]["as_of"]) == (0.031, 0.045, _day(1) + "T00:00:00Z")
        assert body["sentiment"]["score"] == 0.35 and body["sentiment"]["as_of"] is not None
        assert "stale" not in body["tail_risk"] and "stale" not in body["sentiment"]
        assert data["missing"] == []
        assert "var_95" in data["units"]["tail_risk"] and "score" in data["units"]["sentiment"]

    def test_a_universe_only_ticker_gets_both_parts(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        body = _snapshot(mcp_client, UNIVERSE)["data"]
        assert body["tail_risk"]["var_95"] == 0.031 and body["sentiment"]["score"] == 0.35

    def test_a_held_ticker_scanned_a_week_ago_is_stale_but_a_universe_ticker_is_not(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        for ticker in (HELD, UNIVERSE):
            _update_quant(ticker, f"date = '{_day(7)}'")
        assert _snapshot(mcp_client, HELD)["data"]["tail_risk"]["stale"] is True
        answer = _snapshot(mcp_client, UNIVERSE)
        assert answer["data"]["tail_risk"].get("stale", answer["stale"]) is False

    @staticmethod
    def _expire_score(checked_at=None):
        stale = _stamp(_utc(days_ago=sentiment_max_age_days() + 5))
        checked = f"'{checked_at}'" if checked_at else "NULL"
        _update_quant(HELD, f"sentiment_scored_at = '{stale}', sentiment_checked_at = {checked}")

    @staticmethod
    def _snapshot_for(mcp_client, followed):
        with patch("mcp_server.tools.get_ticker_snapshot.DataEngine") as engine:
            engine.return_value.get_all_tickers.return_value = [HELD] if followed else []
            return _snapshot(mcp_client)

    def test_a_score_older_than_the_sentiment_window_is_null_with_a_missing_line(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        self._expire_score()
        data = self._snapshot_for(mcp_client, True)
        assert data["data"]["sentiment"] is None and data["data"]["tail_risk"] is not None
        assert len(data["missing"]) == 1 and data["missing"][0].startswith(f"No news sentiment scored in the last {sentiment_max_age_days()} days, and no sentiment check")
        assert "a failed headline fetch or a missed run" in data["missing"][0]
        assert data["incomplete"] is True and data["expected"] == []

    def test_a_check_stamped_after_the_last_due_run_makes_the_null_sentiment_expected(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        self._expire_score(_stamp(_utc(days_ago=1)))
        data = self._snapshot_for(mcp_client, True)
        assert data["data"]["sentiment"] is None
        assert data["missing"] == [] and data["incomplete"] is False
        assert data["expected"] == [
            f"No news sentiment in the last {sentiment_max_age_days()} days because the latest sentiment check found no headline about this ticker in either news feed, "
            f"and no {job_label('sentiment_scan_job')} run has been missed since: sentiment is null"
        ]

    def test_a_check_stamped_before_the_last_due_run_is_missing(self, mcp_client, book, due_run):
        due_run(DUE_AFTER_TRACKED)
        self._expire_score(BEFORE_TRACKED)
        data = self._snapshot_for(mcp_client, True)
        assert len(data["missing"]) == 1 and data["expected"] == []

    def test_a_ticker_never_checked_is_missing(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        self._expire_score()
        data = self._snapshot_for(mcp_client, True)
        assert len(data["missing"]) == 1 and data["expected"] == []

    def test_an_unscheduled_job_is_missing(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.last_due_run_epoch", lambda job_id, now=None, lookback_days=8: None)
        self._expire_score(_stamp(_utc(days_ago=1)))
        data = self._snapshot_for(mcp_client, True)
        assert len(data["missing"]) == 1 and data["expected"] == []

    @pytest.mark.parametrize("followed, job_id", [(True, "sentiment_scan_job"), (False, "universe_routine_job")])
    def test_the_job_judged_is_the_daily_scan_for_followed_tickers_and_the_weekly_one_for_the_rest(self, mcp_client, book, due_run, followed, job_id):
        asked = due_run(DUE_BEFORE_TRACKED)
        self._expire_score(_stamp(_utc(days_ago=1)))
        data = self._snapshot_for(mcp_client, followed)
        other = "universe_routine_job" if followed else "sentiment_scan_job"
        assert job_id in asked and other not in asked
        assert job_label(job_id) in data["expected"][0]

    @pytest.mark.restore_tables("watchlist_target_changes", "market_pulse_cache", "mcp_write_log", "data_provenance", "scheduler_run_history", "news_articles", "asset_profiles", "trap_monitor_results", "insider_transactions", "analyst_actions", "analyst_ratings", "eps_quarters", "market_ticker_registry")
    @pytest.mark.parametrize("asset_type", ["Rate", "Index"])
    def test_only_a_yield_index_without_a_score_is_expected_rather_than_missing(self, mcp_client, book, due_run, monkeypatch, asset_type):
        from db import database as _db
        for cache in ("_registry_exchange_cache", "_registry_session_cache"):
            monkeypatch.setattr(f"markets.market_session_helpers.{cache}", None)
        conn = _db.get_connection()
        conn.execute("INSERT INTO market_ticker_registry (ticker, display_name, region, asset_type) VALUES (?, 'ZZ', 'US', ?)", (HELD, asset_type))
        conn.commit()
        conn.close()
        due_run(DUE_BEFORE_TRACKED)
        self._expire_score()
        data = self._snapshot_for(mcp_client, True)
        assert data["data"]["sentiment"] is None
        if asset_type == "Rate":
            assert data["expected"] == ["News sentiment is not scored for a yield index: sentiment is null by design, not a fault"]
            assert data["missing"] == [] and data["incomplete"] is False
        else:
            assert len(data["missing"]) == 1 and data["missing"][0].startswith("No news sentiment scored in the last")
            assert data["expected"] == [] and data["incomplete"] is True

    def test_a_score_without_a_scoring_time_is_null_not_shown(self, mcp_client, book, due_run):
        due_run(DUE_BEFORE_TRACKED)
        _update_quant(HELD, "sentiment_scored_at = NULL")
        data = self._snapshot_for(mcp_client, True)
        assert data["data"]["sentiment"] is None and len(data["missing"]) == 1

    def test_no_var_gives_a_null_part_and_names_it(self, mcp_client, book):
        _update_quant(HELD, "var_95 = NULL, cvar_95 = NULL")
        data = _snapshot(mcp_client)
        assert data["data"]["tail_risk"] is None
        assert data["missing"] == ["No recent tail risk (VaR) is stored for this ticker: tail_risk is null"]

    def test_a_ticker_outside_the_universe_has_neither_part_and_no_line(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = _SNAPSHOT
        data = _snapshot(mcp_client, EMPTY_HELD)
        assert data["data"]["tail_risk"] is None and data["data"]["sentiment"] is None
        assert not any("tail risk" in line or "sentiment" in line for line in data["missing"])


class TestResearchPart:
    def test_a_ticker_never_researched_has_a_null_research_part(self, mcp_client, book):
        assert _snapshot(mcp_client)["data"]["research"] is None

    def test_a_logged_run_shows_its_status_time_and_step_counts(self, mcp_client, book):
        stamp = _stamp(_utc())
        log.insert({
            "id": "RSNAPDONE1", "kind": "research_ticker", "credential_kind": "key", "credential_id": 1, "ticker": HELD, "expected": "{}", "proposed": "{}",
            "summary": "Research", "status": "executed", "created_at": stamp, "expires_at": stamp, "executed_at": stamp,
            "new_state": json.dumps({"steps": [{"result": "done"}, {"result": "done"}, {"result": "skipped"}, {"result": "failed"}]}),
        })
        part = _snapshot(mcp_client)["data"]["research"]
        assert part["status"] == "done" and part["researched_at"] and part["steps"] == {"done": 2, "skipped": 1, "failed": 1}

    def test_a_run_in_flight_makes_an_unknown_ticker_servable(self, mcp_client, book, yahoo, monkeypatch):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = None
        item = research.Item("ZZSNAPR", "running")
        monkeypatch.setattr(research, "_runs", {"r": research.Run("r", caller.Caller("key", 1, "x"), [item], 0.0, 0.0)})
        data = _snapshot(mcp_client, "ZZSNAPR")
        body = data["data"]
        assert body["coverage"] == "none" and body["ticker"] == "ZZSNAPR"
        assert body["research"] == {"status": "running", "researched_at": None, "steps": None}
        assert body["tail_risk"] is None and body["sentiment"] is None

    def test_a_queued_ticker_reports_queued(self, mcp_client, book, yahoo, monkeypatch):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = None
        item = research.Item("ZZSNAPR", "queued")
        monkeypatch.setattr(research, "_runs", {"r": research.Run("r", caller.Caller("key", 1, "x"), [item], 0.0, 0.0)})
        assert _snapshot(mcp_client, "ZZSNAPR")["data"]["research"]["status"] == "queued"

    def test_a_finished_run_without_data_is_still_served_not_unknown(self, mcp_client, book, yahoo):
        yahoo.get_quote_snapshot.side_effect = None
        yahoo.get_quote_snapshot.return_value = None
        stamp = _stamp(_utc())
        log.insert({
            "id": "RSNAPFAIL1", "kind": "research_ticker", "credential_kind": "key", "credential_id": 1, "ticker": "ZZSNAPR", "expected": "{}", "proposed": "{}",
            "summary": "Research", "status": "failed", "created_at": stamp, "expires_at": stamp, "failure_reason": "nothing_refreshed",
            "new_state": json.dumps({"steps": [{"result": "failed"}]}),
        })
        body = _snapshot(mcp_client, "ZZSNAPR")["data"]
        assert body["coverage"] == "none" and body["research"]["status"] == "failed" and body["research"]["reason"] == "nothing_refreshed"


def _insider(ticker, insider_name, txn="Buy", shares=100.0, value=1000.0, days_ago=5, source="yahoo"):
    stores.save_insider_trades(ticker, source, _stamp(_utc()), [(_day(days_ago), insider_name, txn, shares, "Director", 10.0, value, None, None, None)])


class TestEvents:
    @pytest.fixture(autouse=True)
    def _yahoo_sources(self, monkeypatch):
        monkeypatch.setattr("data_sources.finviz.stored_page_current", lambda ticker: False)

    def test_the_parts_are_left_out_and_not_missing_when_nothing_is_stored(self, mcp_client, book):
        answer = _snapshot(mcp_client)
        assert not {"insider_90d", "analyst_90d", "eps", "filled_from"} & set(answer["data"])
        assert "expense_ratio" not in answer["data"]["valuation"]
        assert not any("insider" in line.lower() for line in answer["missing"])

    def test_summary_of_all_three(self, mcp_client, book):
        _insider(HELD, "A", days_ago=5)
        _insider(HELD, "B", days_ago=5)
        _insider(HELD, "C", "Sale", value=70.4, days_ago=9)
        _insider(HELD, "D", "Option Exercise", days_ago=20)
        _insider(HELD, "Old", days_ago=120)
        stores.save_analyst_actions(HELD, "yahoo", _stamp(_utc()), [(_day(3), "Big Bank", "Downgrade", "Buy", "Hold", None, None), (_day(200), "Old", "Upgrade", None, "Buy", None, None)])
        stores.save_analyst_estimates(HELD, _stamp(_utc()), (1, 2, 3, 0, 0), [("2026-06-30", "Q2 26", 1.0, 0.9, "GBP", None, None), ("2026-09-30", "Q3 26", 1.0, 1.05, "GBP", None, None), ("2026-12-31", "Q4 26", 1.2, None, "GBP", None, None)])
        data = _snapshot(mcp_client)["data"]
        assert data["insider_90d"] == {
            "buys": {"trades": 2, "insiders": 2, "value": 1000}, "sales": {"trades": 1, "insiders": 1, "value": 70}, "other": 1, "newest": _day(5), "source": "yahoo"}
        assert data["analyst_90d"] == {"downgrade": 1, "newest": _day(3), "source": "yahoo", "ratings": {"strong_buy": 1, "buy": 2, "hold": 3, "sell": 0, "strong_sell": 0}}
        assert data["eps"] == {"surprises": [0.05, -0.1], "newest": "2026-09-30", "source": "yahoo"}

    def test_old_events_do_not_make_the_answer_behind(self, mcp_client, book):
        before = _snapshot(mcp_client)
        _insider(HELD, "A", days_ago=80)
        after = _snapshot(mcp_client)
        assert (after["stale"], after["freshness"]["status"]) == (before["stale"], before["freshness"]["status"])

    def test_detail_returns_only_the_asked_rows_and_their_units(self, mcp_client, book, yahoo):
        for index in range(MCP_SNAPSHOT_DETAIL_ROWS + 1):
            _insider(HELD, f"Person\n{index:02d}", shares=float(index + 1))
        counts = table_counts()
        answer = tool_data(call(mcp_client, "get_ticker_snapshot", {"ticker": HELD, "detail": ["insider"]}))
        assert set(answer["data"]) == {"ticker", "insider"} and set(answer["units"]) == {"insider"}
        part = answer["data"]["insider"]
        assert (part["total"], part["truncated"], len(part["rows"])) == (MCP_SNAPSHOT_DETAIL_ROWS + 1, True, MCP_SNAPSHOT_DETAIL_ROWS)
        assert "\n" not in part["rows"][0]["insider"] and part["rows"][0]["type"] == "Buy"
        assert table_counts() == counts
        yahoo.assert_not_called()
        assert answer["as_of"].startswith(_day(5)) and answer["stale"] is False

    def test_analyst_detail_cleans_the_action_and_rounds_targets(self, mcp_client, book):
        stores.save_analyst_actions(HELD, "yahoo", _stamp(_utc()), [(_day(3), "Big Bank", "Up\ngrade", None, "Buy", 10.123456, None)])
        assert _snapshot(mcp_client)["data"]["analyst_90d"]["up grade"] == 1
        row = tool_data(call(mcp_client, "get_ticker_snapshot", {"ticker": HELD, "detail": ["analyst"]}))["data"]["analyst"]["rows"][0]
        assert (row["action"], row["pt_from"]) == ("Up grade", 10.1235) and "pt_to" not in row

    def test_eps_detail_falls_back_to_another_sources_reports(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("db.data_source_stores.earnings_history", lambda ticker, limit, source=None: [{"report_date": "2026-10-20", "eps_est": 2.0, "eps_act": 2.2, "currency": "USD"}] if source == "lsedata" else [])
        part = tool_data(call(mcp_client, "get_ticker_snapshot", {"ticker": HELD, "detail": ["eps"]}))["data"]["eps"]
        assert part["source"] == "lsedata" and part["rows"] == [{"report_date": "2026-10-20", "eps_est": 2.0, "eps_act": 2.2, "surprise": 0.1, "currency": "USD"}]

    def test_an_unknown_detail_is_refused(self, mcp_client, book):
        assert call(mcp_client, "get_ticker_snapshot", {"ticker": HELD, "detail": ["options"]}).json()["result"]["isError"] is True

    def test_filled_fields_name_their_source_and_a_fund_its_fee(self, mcp_client, book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET expense_ratio = 0.00065, sector = 'Energy' WHERE ticker = ?", (HELD,))
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('profile', ?, 'sector', 'lsedata', '2026-12-01 00:00:00')", (HELD,))
            conn.executemany("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('info', ?, ?, 'finviz', '2026-12-01 00:00:00')", [(HELD, "beta"), (HELD, "unserved_field")])
            conn.commit()
        finally:
            conn.close()
        data = _snapshot(mcp_client)["data"]
        assert data["filled_from"] == {"lsedata": ["sector"], "finviz": ["beta"]}
        assert data["valuation"]["expense_ratio"] == 0.00065
