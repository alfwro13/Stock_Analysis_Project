"""Tests for universe_fundamentals_engine pure functions."""
import time
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pandas as pd
import pytest

from constants import (
    FUNDAMENTALS_DEGRADED_MIN_DUMPS, FUNDAMENTALS_FRESHNESS_LIST_MAX, FUNDAMENTALS_MAX_AGE_DAYS, FUNDAMENTALS_OVERDUE_DAYS, FUNDAMENTALS_REFRESH_DAYS, FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS,
    FUNDAMENTALS_REFRESH_SETTLE_SECONDS,
)
from data_sources import provenance
from data_sources.types import Dataset, Fetched
from db import database as _db
from reports.reports_engine import report_data_stamp
from universe import universe_fundamentals_engine as ufe
from universe.universe_fundamentals_engine import (
    _compute_fundamental_score, _clean, _needs_holdings_refresh, sync_etf_holdings_cache,
    _upsert_fundamentals,
)

pytestmark = pytest.mark.restore_tables("alert_state", "data_provenance", "fundamentals_refresh_runs", "market_universe", "stock_signals")


# ---------------------------------------------------------------------------
# _clean
# ---------------------------------------------------------------------------

class TestClean:
    def test_none_returns_none(self):
        assert _clean(None) is None

    def test_integer_passthrough(self):
        assert _clean(42) == 42

    def test_normal_float_passthrough(self):
        assert _clean(3.14) == pytest.approx(3.14)

    def test_nan_float_returns_none(self):
        assert _clean(float('nan')) is None

    def test_inf_float_returns_none(self):
        assert _clean(float('inf')) is None

    def test_neg_inf_float_returns_none(self):
        assert _clean(float('-inf')) is None

    def test_nan_string_returns_none(self):
        assert _clean('nan') is None

    def test_inf_string_returns_none(self):
        assert _clean('inf') is None

    def test_neg_inf_string_returns_none(self):
        assert _clean('-inf') is None

    def test_numeric_string_returns_float(self):
        assert _clean('1.5') == pytest.approx(1.5)

    def test_non_numeric_string_returned_as_is(self):
        assert _clean('hello') == 'hello'

    def test_zero_passthrough(self):
        assert _clean(0) == 0

    def test_negative_number_passthrough(self):
        assert _clean(-5.5) == pytest.approx(-5.5)


# ---------------------------------------------------------------------------
# _compute_fundamental_score — scoring tiers
# ---------------------------------------------------------------------------

class TestComputeFundamentalScoreBasic:
    def test_empty_info_returns_zero_score(self):
        score, signal, _ = _compute_fundamental_score({})
        assert score == 0
        assert signal == "INSUFFICIENT DATA"

    def test_score_clamped_to_100(self):
        """All metrics at exceptional tier should not exceed 100."""
        info = {
            "returnOnEquity": 0.35,       # +20
            "profitMargins": 0.30,         # +20
            "debtToEquity": 10,            # +20
            "revenueGrowth": 0.25,         # +15
            "currentRatio": 2.5,           # +15
            "trailingPE": 18,              # +10
        }
        score, _, _ = _compute_fundamental_score(info)
        assert score == 100

    def test_score_clamped_to_zero(self):
        """All metrics at worst tier should not go below 0."""
        info = {
            "returnOnEquity": -0.10,
            "profitMargins": -0.05,
            "debtToEquity": 300,
            "revenueGrowth": -0.15,
            "currentRatio": 0.5,
            "trailingPE": 55,
        }
        score, _, _ = _compute_fundamental_score(info)
        assert score == 0


class TestRoeScoring:
    def test_roe_above_30_adds_20(self):
        score, _, _ = _compute_fundamental_score({"returnOnEquity": 0.35})
        assert score == 20

    def test_roe_above_20_adds_15(self):
        score, _, _ = _compute_fundamental_score({"returnOnEquity": 0.25})
        assert score == 15

    def test_roe_above_15_adds_10(self):
        score, _, _ = _compute_fundamental_score({"returnOnEquity": 0.17})
        assert score == 10

    def test_roe_above_5_adds_5(self):
        score, _, _ = _compute_fundamental_score({"returnOnEquity": 0.08})
        assert score == 5

    def test_roe_negative_subtracts_10(self):
        score, _, _ = _compute_fundamental_score({"returnOnEquity": -0.05})
        assert score == 0  # clamped from -10


class TestSignalBuckets:
    @pytest.mark.parametrize("roe, margin, debt, growth, ratio, pe, score, band", [
        (0.35, 0.30, 10, 0.25, None, None, 75, "STRONG FUNDAMENTALS"),
        (0.25, 0.20, 10, None, None, 40, 50, "GOOD FUNDAMENTALS"),
        (0.08, 0.12, 80, 0.07, None, None, 30, "MIXED FUNDAMENTALS"),
        (0.17, 0.07, 300, None, None, 40, 10, "WEAK FUNDAMENTALS"),
        (0.08, 0.02, 300, None, None, 40, 0, "POOR FUNDAMENTALS"),
        (0.35, 0.30, 10, None, None, None, 60, "INSUFFICIENT DATA"),
    ])
    def test_band_by_score_and_number_of_inputs(self, roe, margin, debt, growth, ratio, pe, score, band):
        info = {"returnOnEquity": roe, "profitMargins": margin, "debtToEquity": debt, "revenueGrowth": growth, "currentRatio": ratio, "trailingPE": pe}
        assert _compute_fundamental_score(info)[:2] == (score, band)


class TestBreakdownHtml:
    def test_notes_html_contains_breakdown(self):
        _, _, notes_html = _compute_fundamental_score({"returnOnEquity": 0.35})
        assert "ROE" in notes_html
        assert "<li>" in notes_html

    def test_notes_html_contains_universe_note(self):
        _, _, notes_html = _compute_fundamental_score({})
        assert "Technical signals unavailable" in notes_html


# ---------------------------------------------------------------------------
# _needs_holdings_refresh
# ---------------------------------------------------------------------------

class TestNeedsHoldingsRefresh:
    def test_missing_holdings_needs_refresh(self):
        assert _needs_holdings_refresh(None, None) is True

    def test_missing_timestamp_needs_refresh(self):
        assert _needs_holdings_refresh("[]", None) is True

    def test_unparseable_timestamp_needs_refresh(self):
        assert _needs_holdings_refresh("[]", "not-a-date") is True

    def test_recent_timestamp_does_not_need_refresh(self):
        recent = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        assert _needs_holdings_refresh("[]", recent) is False

    def test_stale_timestamp_needs_refresh(self):
        stale = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
        assert _needs_holdings_refresh("[]", stale) is True


# ---------------------------------------------------------------------------
# sync_etf_holdings_cache
# ---------------------------------------------------------------------------

def _upsert_stock_signal(ticker, quote_type, top_holdings=None, holdings_updated_at=None):
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, quote_type, top_holdings, holdings_updated_at) "
            "VALUES (?, ?, ?, ?)",
            (ticker, quote_type, top_holdings, holdings_updated_at),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
class TestSyncEtfHoldingsCache:
    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute(
                "DELETE FROM stock_signals WHERE ticker IN ('TST_ETF', 'TST_EQUITY', 'TST_MUTUALFUND')"
            )
            conn.commit()
        finally:
            conn.close()

    def test_fetches_and_caches_holdings_for_etf(self):
        _upsert_stock_signal("TST_ETF", "ETF")
        df = pd.DataFrame(
            {"Name": ["Toyota"], "Holding Percent": [0.12]},
            index=pd.Index(["7203.T"], name="Symbol"),
        )
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings", return_value=df), \
             patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_sector_weightings", return_value=None):
            sync_etf_holdings_cache(["TST_ETF"])

        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT top_holdings, holdings_updated_at FROM stock_signals WHERE ticker='TST_ETF'"
            ).fetchone()
        finally:
            conn.close()
        assert row["holdings_updated_at"] is not None
        holdings = json.loads(row["top_holdings"])
        assert holdings == [{"symbol": "7203.T", "name": "Toyota", "weight": 0.12}]

    def test_fetches_and_caches_sector_weightings_for_etf(self):
        _upsert_stock_signal("TST_ETF", "ETF")
        raw_weights = {"technology": 0.386, "financial_services": 0.115, "energy": 0.0}
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings", return_value=None), \
             patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_sector_weightings", return_value=raw_weights):
            sync_etf_holdings_cache(["TST_ETF"])

        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT sector_weightings FROM stock_signals WHERE ticker='TST_ETF'"
            ).fetchone()
        finally:
            conn.close()
        weights = json.loads(row["sector_weightings"])
        # zero-weight sectors (energy) are dropped; snake_case keys map to Title Case names
        assert weights == [
            {"name": "Technology", "weight": 0.386},
            {"name": "Financial Services", "weight": 0.115},
        ]

    def test_fetches_holdings_for_mutualfund_ticker(self):
        _upsert_stock_signal("TST_MUTUALFUND", "MUTUALFUND")
        df = pd.DataFrame(
            {"Name": ["NVIDIA"], "Holding Percent": [0.04]},
            index=pd.Index(["NVDA"], name="Symbol"),
        )
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings", return_value=df), \
             patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_sector_weightings", return_value=None):
            sync_etf_holdings_cache(["TST_MUTUALFUND"])

        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT top_holdings FROM stock_signals WHERE ticker='TST_MUTUALFUND'"
            ).fetchone()
        finally:
            conn.close()
        assert json.loads(row["top_holdings"]) == [{"symbol": "NVDA", "name": "NVIDIA", "weight": 0.04}]

    def test_skips_non_etf_ticker(self):
        _upsert_stock_signal("TST_EQUITY", "EQUITY")
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings") as mock_fetch:
            sync_etf_holdings_cache(["TST_EQUITY"])
        mock_fetch.assert_not_called()

    def test_skips_etf_with_fresh_cached_holdings(self):
        recent = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        _upsert_stock_signal("TST_ETF", "ETF", top_holdings="[]", holdings_updated_at=recent)
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings") as mock_fetch:
            sync_etf_holdings_cache(["TST_ETF"])
        mock_fetch.assert_not_called()

    def test_empty_ticker_list_is_noop(self):
        with patch("universe.universe_fundamentals_engine.yahoo_engine.get_fund_holdings") as mock_fetch:
            sync_etf_holdings_cache([])
        mock_fetch.assert_not_called()


class TestUpsertFundamentalsDoesNotWipeOtherEnginesColumns:
    """INSERT OR REPLACE used to reset every column not in this statement to its schema default,
    silently wiping top_holdings/sector_weightings/holdings_updated_at (this module's own other
    writer, sync_etf_holdings_cache) and piotroski_f_score/altman_z_score/beneish_m_score/
    forensic_last_updated (scheduling/scheduler_jobs.py's monthly Forensic job) on every weekly sync run.
    Fixed via ON CONFLICT DO UPDATE with an explicit column list (found/fixed 2026-07-13)."""

    TICKER = "TST_UPSERT_WIPE"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def test_second_write_preserves_other_engines_columns(self):
        conn = _db.get_connection()
        conn.execute(
            "INSERT INTO stock_signals (ticker, top_holdings, sector_weightings, holdings_updated_at, "
            "piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, setup_tags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.TICKER, '[{"symbol": "NVDA", "weight": 0.1}]', '[{"name": "Technology", "weight": 1.0}]',
             "2026-07-01 00:00:00", 7.0, 3.2, -2.1, "2026-07-01 00:00:00", '["Quality Compounder"]'),
        )
        conn.execute(
            "UPDATE stock_signals SET piotroski_checks = 8, forensic_flags = 'altman', forensic_unsuited = 'beneish', forensic_period_end = '2025-12-31' WHERE ticker = ?",
            (self.TICKER,),
        )
        conn.commit()
        conn.close()

        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "sector": "Technology", "country": "United States"})

        conn = _db.get_connection()
        row = conn.execute(
            "SELECT company_name, top_holdings, sector_weightings, holdings_updated_at, piotroski_f_score, "
            "altman_z_score, beneish_m_score, forensic_last_updated, setup_tags, piotroski_checks, forensic_flags, forensic_unsuited, forensic_period_end FROM stock_signals WHERE ticker=?",
            (self.TICKER,),
        ).fetchone()
        conn.close()

        assert row["company_name"] == "Test Co"  # confirms the upsert actually ran, not a no-op
        assert row["top_holdings"] == '[{"symbol": "NVDA", "weight": 0.1}]'
        assert row["sector_weightings"] == '[{"name": "Technology", "weight": 1.0}]'
        assert row["holdings_updated_at"] == "2026-07-01 00:00:00"
        assert row["piotroski_f_score"] == 7.0
        assert row["altman_z_score"] == 3.2
        assert row["beneish_m_score"] == -2.1
        assert row["forensic_last_updated"] == "2026-07-01 00:00:00"
        assert (row["piotroski_checks"], row["forensic_flags"], row["forensic_unsuited"], row["forensic_period_end"]) == (8, "altman", "beneish", "2025-12-31")
        assert row["setup_tags"] == '["Quality Compounder"]'

    def test_first_insert_still_creates_a_row(self):
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "sector": "Technology", "country": "United States"})
        conn = _db.get_connection()
        row = conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()
        conn.close()
        assert row["company_name"] == "Test Co"

    @pytest.mark.parametrize("days_ahead", [None, 20])
    def test_stores_the_earnings_date_yahoo_gives_or_null(self, days_ahead):
        report = None if days_ahead is None else datetime.now(timezone.utc) + timedelta(days=days_ahead)
        info = {"shortName": "Test Co", "sector": "Technology", "country": "United States"}
        if report:
            info.update(earningsTimestamp=int(report.timestamp()), isEarningsDateEstimate=True)
        conn = _db.get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, next_earnings_date, next_earnings_is_estimate) VALUES (?, 'stale', 0)", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

        _upsert_fundamentals(self.TICKER, info)

        conn = _db.get_connection()
        try:
            row = conn.execute("SELECT next_earnings_date, next_earnings_is_estimate FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()
        finally:
            conn.close()
        assert row["next_earnings_date"] == (report.strftime("%Y-%m-%d") if report else None)
        assert row["next_earnings_is_estimate"] == (1 if report else None)


class TestUpsertFundamentalsStoresYahooUnits:
    """Yahoo sends dividendYield as a percent and, for a listing whose financialCurrency differs from its
    quote currency, a priceToBook / priceToSalesTrailing12Months that mixes the two currencies."""

    TICKERS = ("TST_UNITS_ADR", "TST_UNITS_LSE")

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker IN (?, ?)", self.TICKERS)
            conn.commit()
        finally:
            conn.close()

    def _row(self, ticker):
        conn = _db.get_connection()
        try:
            return conn.execute(
                "SELECT dividend_yield, price_to_book, price_to_sales FROM stock_signals WHERE ticker=?", (ticker,)
            ).fetchone()
        finally:
            conn.close()

    def test_adr_with_foreign_financials_is_rebuilt_and_its_yield_is_a_fraction(self):
        _upsert_fundamentals("TST_UNITS_ADR", {
            "shortName": "ADR Co", "currency": "USD", "financialCurrency": "TWD", "dividendYield": 1.04,
            "priceToBook": 67.07491, "priceToSalesTrailing12Months": 0.36626557,
            "trailingPE": 22.631239, "returnOnEquity": 0.4186, "profitMargins": 0.51116,
        })
        row = self._row("TST_UNITS_ADR")
        assert row["dividend_yield"] == pytest.approx(0.0104)
        assert row["price_to_book"] == pytest.approx(9.47, abs=0.01)
        assert row["price_to_sales"] == pytest.approx(11.57, abs=0.01)

    def test_pence_listing_under_one_percent_is_divided_like_every_other(self):
        _upsert_fundamentals("TST_UNITS_LSE", {
            "shortName": "LSE Co", "currency": "GBp", "financialCurrency": "GBP", "dividendYield": 0.8,
            "priceToBook": 1.4, "priceToSalesTrailing12Months": 0.7,
        })
        row = self._row("TST_UNITS_LSE")
        assert row["dividend_yield"] == pytest.approx(0.008)
        assert (row["price_to_book"], row["price_to_sales"]) == (pytest.approx(1.4), pytest.approx(0.7))


class TestUpsertFundamentalsStoresMarketCap:
    TICKER = "TST_UNITS_MCAP"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def _stored(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT market_cap FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()["market_cap"]
        finally:
            conn.close()

    def test_stores_market_cap_from_the_dump_and_null_when_the_dump_lacks_it(self):
        _upsert_fundamentals(self.TICKER, {"shortName": "Cap Co", "currency": "USD", "marketCap": 3.2e9})
        assert self._stored() == 3.2e9

        _upsert_fundamentals(self.TICKER, {"shortName": "Cap Co", "currency": "USD"})
        assert self._stored() is None


class TestUpsertFundamentalsRecordsEarningsProvenance:
    TICKER = "TST_UF_EPROV"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def _stored(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT next_earnings_date FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()[0]
        finally:
            conn.close()

    def _source(self):
        return provenance.lookup(Dataset.EARNINGS_DATES, self.TICKER, ["next_earnings_date"])["next_earnings_date"]

    def test_a_stored_source_date_is_recorded_and_a_later_yahoo_date_removes_the_record(self):
        fetched = Fetched(value="2031-02-03", source="finviz", fetched_at=1.0)
        with patch("data_sources.earnings.next_earnings", return_value=fetched):
            _upsert_fundamentals(self.TICKER, {"shortName": "Prov Co", "currency": "USD"})
        assert self._stored() == "2031-02-03" and self._source() == "finviz"

        yahoo = Fetched(value="2031-05-06", source="yahoo", fetched_at=2.0)
        with patch("data_sources.earnings.next_earnings", return_value=yahoo):
            _upsert_fundamentals(self.TICKER, {"shortName": "Prov Co", "currency": "USD"})
        assert self._stored() == "2031-05-06" and self._source() == "yahoo"


def _write_aged_dump(directory, ticker, payload, days_old):
    path = directory / f"{ticker}.json"
    path.write_text(json.dumps(payload))
    written = (datetime.now(timezone.utc) - timedelta(days=days_old)).timestamp()
    os.utime(path, (written, written))
    return path


_STATEMENT = {"fetched_at": "2026-06-30 00:00:00", "quarter": None, "as_of": "2026-06-30",
              "free_cash_flow": 80.0, "operating_cash_flow": 100.0, "capital_expenditure": -20.0, "stock_compensation": None}


class TestFetchInfoRefreshesAnAgedDump:
    """The Universe Deep Sync read data/fundamentals/{ticker}.json whatever its age, so universe-only
    tickers carried a six-month-old `.info` quote (CCEP.L at 6925 GBp against an 8875 close) and
    fundamentals into stock_signals every week."""

    TICKER = "ZZINFOAGE.L"

    def _write_dump(self, directory, payload, days_old):
        return _write_aged_dump(directory, self.TICKER, payload, days_old)

    def test_a_young_dump_is_used_without_a_lookup(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        self._write_dump(tmp_path, {"quoteType": "EQUITY", "regularMarketPrice": 8890.0, "trailingCashFlowStatement": _STATEMENT}, days_old=1)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info") as lookup:
            assert engine._fetch_info(self.TICKER)["regularMarketPrice"] == 8890.0
        lookup.assert_not_called()

    def test_an_aged_dump_is_fetched_again_and_replaced(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        path = self._write_dump(tmp_path, {"quoteType": "EQUITY", "regularMarketPrice": 6925.0}, days_old=FUNDAMENTALS_REFRESH_DAYS + 1)
        fresh = {"quoteType": "EQUITY", "regularMarketPrice": 8890.0}
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value=fresh), \
             patch.object(engine.yahoo_engine, "get_trailing_cash_flow", return_value=None):
            assert engine._fetch_info(self.TICKER) == fresh
        assert json.loads(path.read_text()) == fresh

    def test_a_young_dump_without_the_cash_flow_statement_is_fetched_again(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        info = {"quoteType": "EQUITY", "regularMarketPrice": 8890.0}
        path = self._write_dump(tmp_path, info, days_old=1)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value=info) as lookup, \
             patch.object(engine.yahoo_engine, "get_trailing_cash_flow", return_value={"Free Cash Flow": 5.0}):
            assert engine._fetch_info(self.TICKER)["trailingCashFlowStatement"]["free_cash_flow"] == 5.0
        lookup.assert_called_once()
        assert json.loads(path.read_text())["trailingCashFlowStatement"]["free_cash_flow"] == 5.0

    @pytest.mark.parametrize("days_old", [FUNDAMENTALS_REFRESH_DAYS + 1, FUNDAMENTALS_MAX_AGE_DAYS - 1])
    def test_a_failed_fetch_keeps_the_aged_dump(self, tmp_path, days_old):
        import universe.universe_fundamentals_engine as engine

        old = {"quoteType": "EQUITY", "regularMarketPrice": 6925.0}
        path = self._write_dump(tmp_path, old, days_old=days_old)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value=None) as lookup:
            assert engine._fetch_info(self.TICKER) == old
        lookup.assert_called_once()
        assert json.loads(path.read_text()) == old

    @pytest.mark.parametrize("failure", [{"return_value": None}, {"side_effect": RuntimeError("boom")}])
    def test_a_failed_fetch_does_not_serve_an_over_age_dump_but_keeps_the_file(self, tmp_path, failure):
        import universe.universe_fundamentals_engine as engine

        old = {"quoteType": "EQUITY", "regularMarketPrice": 6925.0}
        path = self._write_dump(tmp_path, old, days_old=FUNDAMENTALS_MAX_AGE_DAYS + 1)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", **failure):
            assert engine._fetch_info(self.TICKER) == {}
        assert json.loads(path.read_text()) == old


class TestAnOverAgeDumpWithAReplacement:
    TICKER = "ZZREPL"

    def _sync(self, tmp_path, ready):
        import universe.universe_fundamentals_engine as engine

        old = {"quoteType": "EQUITY", "currency": "USD", "shortName": "Repl Co", "returnOnEquity": 0.9}
        _write_aged_dump(tmp_path, self.TICKER, old, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value=None), patch("data_sources.fundamentals.replacement_ready", return_value=ready), \
             patch.object(engine, "_get_pending_tickers", return_value=[self.TICKER]), patch.object(engine.time, "sleep"), \
             patch.object(engine, "_upsert_fundamentals") as write:
            engine.run_universe_fundamentals_sync()
        return write

    def test_the_row_is_written_from_the_identity_keys(self, tmp_path):
        self._sync(tmp_path, True).assert_called_once_with(self.TICKER, {"quoteType": "EQUITY", "currency": "USD", "shortName": "Repl Co"})

    def test_without_one_the_stored_row_is_left_alone(self, tmp_path):
        self._sync(tmp_path, False).assert_not_called()

    @pytest.mark.restore_tables("stock_signals", "data_provenance")
    def test_the_score_rests_on_the_figures_that_are_stored(self):
        from data_sources.fundamentals import resolve_fundamentals
        import universe.universe_fundamentals_engine as engine
        from data_sources.types import Fetched

        def resolved(ticker, info, quote_type, currency):
            return {**resolve_fundamentals(ticker, info, quote_type, currency), "roe": Fetched(value=0.35, source="finviz", fetched_at=0.0)}

        with patch("data_sources.fundamentals.resolve_fundamentals", resolved), patch.object(engine, "_compute_fundamental_score", wraps=_compute_fundamental_score) as score:
            engine._upsert_fundamentals(self.TICKER, {"quoteType": "EQUITY", "currency": "USD"})
        assert score.call_args.args[0]["returnOnEquity"] == 0.35

    @pytest.mark.restore_tables("stock_signals", "data_provenance")
    @pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
    def test_a_current_dump_scores_as_yahoos_own_figures_do(self, quote_type):
        import universe.universe_fundamentals_engine as engine

        info = {"quoteType": quote_type, "currency": "USD", "trailingPE": 18.0, "returnOnEquity": 0.2, "debtToEquity": 30.0}
        with patch.object(engine, "_compute_fundamental_score", wraps=_compute_fundamental_score) as score:
            engine._upsert_fundamentals(self.TICKER, info)
        assert _compute_fundamental_score(score.call_args.args[0])[:2] == _compute_fundamental_score(info)[:2]


class TestDueFundamentalsTickers:
    def test_a_fresh_equity_dump_that_never_had_its_statement_asked_for_is_due(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        dumps = {
            "ZZNOBLOCK": {"quoteType": "EQUITY"},
            "ZZBLOCK": {"quoteType": "EQUITY", "trailingCashFlowStatement": _STATEMENT},
            "ZZFUND": {"quoteType": "ETF"},
            "ZZLENDER": {"quoteType": "EQUITY", "sector": "Financial Services"},
        }
        for ticker, info in dumps.items():
            _write_aged_dump(tmp_path, ticker, info, 1)
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine, "_get_universe_target_tickers", return_value=[]), \
             patch.object(engine, "get_portfolio_watchlist_tickers", return_value=[]), \
             patch.object(engine, "load_blacklist", return_value=set()), \
             patch.object(engine, "ignored_tickers_set", return_value=set()):
            assert engine._due_fundamentals_tickers(set(dumps)) == ["ZZNOBLOCK"]

    def test_missing_index_dumps_come_first_then_the_oldest_in_scope_dumps(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        aged, old = FUNDAMENTALS_REFRESH_DAYS + 1, FUNDAMENTALS_MAX_AGE_DAYS + 30
        for ticker, days_old in (
            ("AGED", aged), ("OLDEST", old), ("YOUNG", FUNDAMENTALS_REFRESH_DAYS - 1),
            ("OUTSIDE", old), ("BLACKAGED", old), ("IGNAGED", old),
        ):
            _write_aged_dump(tmp_path, ticker, {"quoteType": "EQUITY", "trailingCashFlowStatement": _STATEMENT}, days_old)
        scope = {"AGED", "OLDEST", "YOUNG", "BLACKAGED", "IGNAGED", "NODUMP", "BLACKNEW", "IGNNEW", "SCOPEDNODUMP"}
        index = ["AGED", "BLACKNEW", "IGNNEW", "NODUMP", "YOUNG"]

        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine, "_get_universe_target_tickers", return_value=index) as targets, \
             patch.object(engine, "load_blacklist", return_value={"BLACKAGED", "BLACKNEW"}), \
             patch.object(engine, "ignored_tickers_set", return_value={"IGNAGED", "IGNNEW"}):
            due = engine._due_fundamentals_tickers(scope)

        assert due == ["NODUMP", "OLDEST", "AGED"]
        targets.assert_called_once_with(freetrade_firewall=False)

    def test_portfolio_and_watchlist_tickers_without_a_dump_are_due_but_other_tickers_are_not(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine, "_get_universe_target_tickers", return_value=["INDEXED"]), \
             patch.object(engine, "get_portfolio_watchlist_tickers", return_value=["HELD"]), \
             patch.object(engine, "load_blacklist", return_value=set()), \
             patch.object(engine, "ignored_tickers_set", return_value=set()):
            due = engine._due_fundamentals_tickers({"INDEXED", "HELD", "OTHER"})
            without_index = engine._due_fundamentals_tickers({"HELD", "OTHER"})

        assert sorted(due) == ["HELD", "INDEXED"]
        assert without_index == ["HELD"]


class TestFreshnessBucket:
    @pytest.mark.parametrize("days, bucket", [
        (0, "current"),
        (FUNDAMENTALS_REFRESH_DAYS - 0.01, "current"),
        (FUNDAMENTALS_REFRESH_DAYS, "current"),
        (FUNDAMENTALS_REFRESH_DAYS + 0.01, "due"),
        (FUNDAMENTALS_OVERDUE_DAYS, "due"),
        (FUNDAMENTALS_OVERDUE_DAYS + 0.01, "overdue"),
        (FUNDAMENTALS_MAX_AGE_DAYS, "overdue"),
        (FUNDAMENTALS_MAX_AGE_DAYS + 0.01, "expired"),
        (None, "no_dump"),
    ])
    def test_boundaries(self, days, bucket):
        from universe.universe_fundamentals_engine import _freshness_bucket

        assert _freshness_bucket(None if days is None else timedelta(days=days)) == bucket


class TestFundamentalsFreshness:
    @pytest.fixture
    def freshness(self, tmp_path):
        """fundamentals_freshness with its group sources patched; the dumps live in tmp_path."""
        import universe.universe_fundamentals_engine as engine

        sources = SimpleNamespace(
            pw=[], index=[], scope={"X"}, blacklist=set(), ignored=set(), engine=engine, dir=tmp_path,
        )

        def call():
            with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), \
                 patch.object(engine, "get_portfolio_watchlist_tickers", side_effect=lambda: sources.pw), \
                 patch.object(engine, "_get_universe_target_tickers", side_effect=lambda **_: sources.index), \
                 patch("quant.quant_signals.QuantEngine._scan_scope", side_effect=lambda: sources.scope), \
                 patch.object(engine, "load_blacklist", side_effect=lambda: sources.blacklist), \
                 patch.object(engine, "ignored_tickers_set", side_effect=lambda: sources.ignored):
                return engine.fundamentals_freshness()

        sources.call = call
        return sources

    @staticmethod
    def _row(result, key):
        return next(r for r in result["rows"] if r["key"] == key)

    def test_an_index_ticker_outside_the_scan_scope_is_not_counted(self, freshness):
        freshness.index = ["IDX", "NOTLISTED"]
        freshness.scope = {"IDX"}
        _write_aged_dump(freshness.dir, "IDX", {}, 1)

        result = freshness.call()

        assert self._row(result, "index")["tickers"] == 1
        assert self._row(result, "index")["status"] == "green"

    def test_groups_count_each_ticker_once_and_drop_blacklisted_and_ignored(self, freshness):
        freshness.pw = ["HELD", "BOTH", "BLACK"]
        freshness.index = ["BOTH", "IDX", "IGN"]
        freshness.scope = {"HELD", "BOTH", "IDX", "OTHER", "OTHER2", "BLACK", "IGN"}
        freshness.blacklist = {"BLACK"}
        freshness.ignored = {"IGN"}
        for ticker in ("HELD", "BOTH", "IDX", "OTHER", "OTHER2"):
            _write_aged_dump(freshness.dir, ticker, {}, 1)

        result = freshness.call()

        assert [(r["key"], r["tickers"], r["current"]) for r in result["rows"]] == [
            ("portfolio_watchlist", 2, 2), ("index", 1, 1), ("other", 2, 2), ("total", 5, 5),
        ]
        assert result["scope_available"] is True
        assert result["attention"] == []
        assert result["thresholds"] == {
            "refresh_days": FUNDAMENTALS_REFRESH_DAYS,
            "overdue_days": FUNDAMENTALS_OVERDUE_DAYS,
            "max_age_days": FUNDAMENTALS_MAX_AGE_DAYS,
        }

    def test_status_per_row_and_the_total_takes_the_worst(self, freshness):
        freshness.pw = ["PWOK"]
        freshness.index = ["IDXOVER"]
        freshness.scope = {"PWOK", "IDXOVER", "OTHERNONE"}
        _write_aged_dump(freshness.dir, "PWOK", {}, 1)
        _write_aged_dump(freshness.dir, "IDXOVER", {}, FUNDAMENTALS_OVERDUE_DAYS + 1)

        result = freshness.call()

        assert self._row(result, "portfolio_watchlist")["status"] == "green"
        assert self._row(result, "index")["status"] == "amber"
        other = self._row(result, "other")
        assert (other["no_dump"], other["status"]) == (1, "green")
        assert self._row(result, "total")["status"] == "amber"
        assert self._row(result, "total")["no_dump"] == 0
        assert self._row(result, "total")["tickers"] == 3

    @staticmethod
    def _add_index_member(ticker, days_ago):
        conn = _db.get_connection()
        try:
            conn.execute(
                "INSERT INTO market_universe (ticker, is_index, index_added_at) VALUES (?, 1, datetime('now', ?))",
                (ticker, f"-{days_ago} days"),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _record_run(days_ago, due=0):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM fundamentals_refresh_runs")
            conn.execute(
                "INSERT INTO fundamentals_refresh_runs (started_at, finished_at, due, refreshed, stopped_early, rate_limits) "
                "VALUES (datetime('now', ?), datetime('now', ?), ?, ?, 0, 0)",
                (f"-{days_ago} days", f"-{days_ago} days", due, due),
            )
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("added_days_ago, run_days_ago, run_due, bucket", [
        pytest.param(1, 2, 0, "due", id="joined-after-the-last-run"),
        pytest.param(2, 1, 0, "no_dump", id="a-run-has-had-its-chance"),
        pytest.param(2, 1, None, "due", id="that-run-could-not-list-its-dumps"),
        pytest.param(FUNDAMENTALS_OVERDUE_DAYS + 1, FUNDAMENTALS_OVERDUE_DAYS + 5, 0, "no_dump", id="no-run-for-too-long"),
    ])
    def test_a_new_index_member_is_due_until_a_refresh_has_run(self, freshness, added_days_ago, run_days_ago, run_due, bucket):
        self._add_index_member("ZZNEWIDX", added_days_ago)
        self._record_run(run_days_ago, run_due)
        freshness.index = ["ZZNEWIDX"]
        freshness.scope = {"ZZNEWIDX"}

        result = freshness.call()

        index = self._row(result, "index")
        assert index[bucket] == 1
        assert index["status"] == self._row(result, "total")["status"] == ("green" if bucket == "due" else "red")
        assert [a["ticker"] for a in result["attention"]] == ([] if bucket == "due" else ["ZZNEWIDX"])

    def test_an_established_index_member_without_a_dump_is_not_excused_by_a_new_one(self, freshness):
        self._add_index_member("ZZNEWIDX", 1)
        self._record_run(2)
        freshness.index = ["ZZNEWIDX", "ZZWIPED"]
        freshness.scope = set(freshness.index)

        result = freshness.call()

        index = self._row(result, "index")
        assert (index["due"], index["no_dump"], index["status"]) == (1, 1, "red")

    def test_a_portfolio_ticker_without_a_dump_is_red_and_so_is_the_total(self, freshness):
        freshness.pw = ["HELD"]
        freshness.scope = {"HELD"}

        result = freshness.call()

        assert self._row(result, "portfolio_watchlist")["status"] == "red"
        assert self._row(result, "total")["status"] == "red"

    def test_an_expired_dump_in_the_other_row_is_red(self, freshness):
        freshness.scope = {"OLD"}
        _write_aged_dump(freshness.dir, "OLD", {}, FUNDAMENTALS_MAX_AGE_DAYS + 1)

        result = freshness.call()

        assert self._row(result, "other")["expired"] == 1
        assert self._row(result, "other")["status"] == "red"

    def test_attention_lists_missing_first_then_oldest_and_leaves_out_other_missing(self, freshness):
        freshness.pw = ["PWMISSING", "PWOVER"]
        freshness.index = ["IDXMISSING", "IDXEXPIRED"]
        freshness.scope = {"PWMISSING", "PWOVER", "IDXMISSING", "IDXEXPIRED", "OTHERMISSING", "OTHEROVER", "FINE"}
        _write_aged_dump(freshness.dir, "PWOVER", {}, FUNDAMENTALS_OVERDUE_DAYS + 2)
        _write_aged_dump(freshness.dir, "IDXEXPIRED", {}, FUNDAMENTALS_MAX_AGE_DAYS + 5)
        _write_aged_dump(freshness.dir, "OTHEROVER", {}, FUNDAMENTALS_OVERDUE_DAYS + 4)
        _write_aged_dump(freshness.dir, "FINE", {}, 1)

        result = freshness.call()

        listed = [(a["ticker"], a["state"]) for a in result["attention"]]
        assert sorted(listed[:2]) == [("IDXMISSING", "no_dump"), ("PWMISSING", "no_dump")]
        assert listed[2:] == [("IDXEXPIRED", "expired"), ("OTHEROVER", "overdue"), ("PWOVER", "overdue")]
        assert all(a["age_days"] is None for a in result["attention"][:2])
        assert result["attention"][2]["age_days"] == pytest.approx(FUNDAMENTALS_MAX_AGE_DAYS + 5, abs=0.1)
        assert result["attention_total"] == 5

    def test_attention_is_capped_but_its_total_is_not(self, freshness):
        freshness.pw = [f"T{i}" for i in range(FUNDAMENTALS_FRESHNESS_LIST_MAX + 3)]
        freshness.scope = set(freshness.pw)

        result = freshness.call()

        assert len(result["attention"]) == FUNDAMENTALS_FRESHNESS_LIST_MAX
        assert result["attention_total"] == FUNDAMENTALS_FRESHNESS_LIST_MAX + 3

    def test_without_a_scan_scope_the_other_row_is_empty(self, freshness):
        freshness.pw = ["HELD"]
        freshness.scope = None
        _write_aged_dump(freshness.dir, "HELD", {}, 1)

        result = freshness.call()

        assert result["scope_available"] is False
        assert self._row(result, "other")["tickers"] == 0
        assert self._row(result, "portfolio_watchlist")["tickers"] == 1

    def test_last_run_is_the_latest_recorded_run_with_a_display_time(self, freshness):
        from db.helpers import get_latest_fundamentals_refresh_run, record_fundamentals_refresh_run

        record_fundamentals_refresh_run("2026-01-01 00:00:00", 4, 3, True, 2)
        result = freshness.call()

        assert result["last_run"]["due"] == 4
        assert result["last_run"]["stopped_early"] is True
        assert result["last_run"]["finished_display"]
        assert result["last_run"]["finished_at"] == get_latest_fundamentals_refresh_run()["finished_at"]


class TestFetchInfoKeepsTheDumpOnAnIncompleteAnswer:
    def test_an_answer_without_quote_type_leaves_the_young_enough_aged_dump_and_its_age(self, tmp_path):
        import universe.universe_fundamentals_engine as engine

        old = {"quoteType": "EQUITY", "regularMarketPrice": 6925.0}
        path = _write_aged_dump(tmp_path, "ZZKEEP", old, FUNDAMENTALS_REFRESH_DAYS + 1)
        mtime = path.stat().st_mtime
        with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value={"regularMarketPrice": 1}):
            assert engine._fetch_info("ZZKEEP") == old
        assert json.loads(path.read_text()) == old
        assert path.stat().st_mtime == mtime


class TestCheckFundamentalsRefreshDegraded:
    @pytest.fixture
    def check(self, tmp_path):
        """check_fundamentals_refresh_degraded with its group sources patched; the dumps live in tmp_path and notify is captured."""
        import universe.universe_fundamentals_engine as engine

        sources = SimpleNamespace(pw=[], index=[], scope=set(), dir=tmp_path, engine=engine)

        def read_state():
            conn = _db.get_connection()
            try:
                return conn.execute("SELECT last_fired_utc, state_date FROM alert_state WHERE engine = 'fundamentals_refresh' AND ticker = 'ALL'").fetchone()
            finally:
                conn.close()

        def run():
            with patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), \
                 patch.object(engine, "get_portfolio_watchlist_tickers", side_effect=lambda: sources.pw), \
                 patch.object(engine, "_get_universe_target_tickers", side_effect=lambda **_: sources.index), \
                 patch("quant.quant_signals.QuantEngine._scan_scope", side_effect=lambda: sources.scope), \
                 patch.object(engine, "load_blacklist", return_value=set()), \
                 patch.object(engine, "ignored_tickers_set", return_value=set()), \
                 patch.object(engine, "notify") as notify:
                engine.check_fundamentals_refresh_degraded()
            return notify

        def stale(pw_count, index_count):
            """Overdue, Expired and No dump tickers spread over both counted groups, oldest dumps first by name."""
            kinds = [FUNDAMENTALS_OVERDUE_DAYS + 1, FUNDAMENTALS_MAX_AGE_DAYS + 1, None]
            sources.pw = [f"PW{i}" for i in range(pw_count)]
            sources.index = [f"IDX{i}" for i in range(index_count)]
            for i, ticker in enumerate(sources.pw + sources.index):
                age = kinds[i % 3]
                if age is not None:
                    _write_aged_dump(tmp_path, ticker, {"quoteType": "EQUITY"}, age)
            sources.scope = set(sources.pw + sources.index)

        sources.read_state = read_state
        sources.run = run
        sources.stale = stale
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'fundamentals_refresh'")
            conn.commit()
        finally:
            conn.close()
        return sources

    def test_fires_once_at_the_threshold_mixing_buckets_and_groups(self, check):
        check.stale(6, FUNDAMENTALS_DEGRADED_MIN_DUMPS - 6)

        notify = check.run()

        notify.assert_called_once()
        args, kwargs = notify.call_args
        assert args[:2] == ("fundamentals_refresh_degraded", "Warning")
        assert kwargs == {"level": "warning"}
        assert f"{FUNDAMENTALS_DEGRADED_MIN_DUMPS} Portfolio, Watchlist or index" in args[2]
        assert "(4 Overdue, 3 Expired, 3 No dump)" in args[2]
        assert check.read_state() is not None

    def test_names_at_most_ten_tickers(self, check):
        check.stale(7, 8)

        notify = check.run()

        message = notify.call_args.args[2]
        assert "(+5 more)" in message
        assert message.count("PW") + message.count("IDX") == 10

    def test_a_second_run_does_not_notify_again_and_refreshes_state_date(self, check):
        check.stale(5, 5)
        check.run()
        conn = _db.get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2000-01-01' WHERE engine = 'fundamentals_refresh'")
            conn.commit()
        finally:
            conn.close()

        notify = check.run()

        notify.assert_not_called()
        assert check.read_state()["state_date"] == datetime.now(timezone.utc).date().isoformat()

    def test_one_below_the_threshold_does_not_fire(self, check):
        check.stale(5, FUNDAMENTALS_DEGRADED_MIN_DUMPS - 6)

        notify = check.run()

        notify.assert_not_called()
        assert check.read_state() is None

    def test_stale_dumps_of_the_other_group_are_not_counted(self, check):
        check.stale(3, 3)
        others = [f"OTH{i}" for i in range(FUNDAMENTALS_DEGRADED_MIN_DUMPS)]
        for ticker in others:
            _write_aged_dump(check.dir, ticker, {"quoteType": "EQUITY"}, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        check.scope |= set(others)

        notify = check.run()

        notify.assert_not_called()
        assert check.read_state() is None

    def test_recovery_deletes_the_row_so_a_later_degradation_fires_again(self, check):
        check.stale(5, 5)
        check.run()
        for ticker in check.pw + check.index:
            _write_aged_dump(check.dir, ticker, {"quoteType": "EQUITY"}, 1)

        assert check.run().call_count == 0
        assert check.read_state() is None

        check.stale(5, 5)
        for ticker in check.pw + check.index:
            _write_aged_dump(check.dir, ticker, {"quoteType": "EQUITY"}, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        assert check.run().call_count == 1

    def test_never_raises_when_the_snapshot_fails(self, check):
        with patch.object(check.engine, "_freshness_snapshot", side_effect=RuntimeError("boom")):
            check.engine.check_fundamentals_refresh_degraded()


class TestRefreshDueFundamentals:
    @pytest.fixture
    def run(self):
        """The refresh with its scope, due list, fetch, rate-limit breaker and clock patched; `parent` records their call order."""
        import universe.universe_fundamentals_engine as engine

        parent = MagicMock()
        state = {"trips": 7}
        with patch("quant.quant_signals.QuantEngine._scan_scope", return_value={"AAA"}) as scope, \
             patch.object(engine, "_due_fundamentals_tickers", return_value=["AAA", "BBB", "CCC", "DDD"]) as due, \
             patch.object(engine, "_fetch_info") as fetch, \
             patch.object(engine, "yahoo_rate_limit_trips", side_effect=lambda: state["trips"]), \
             patch.object(engine, "wait_for_yahoo_rate_limit_reset") as wait, \
             patch.object(engine, "time") as clock:
            parent.attach_mock(fetch, "fetch")
            parent.attach_mock(wait, "wait")
            parent.attach_mock(clock.sleep, "sleep")
            yield SimpleNamespace(engine=engine, scope=scope, due=due, fetch=fetch, wait=wait, sleep=clock.sleep, calls=parent, state=state)

    def test_refetches_the_aged_and_missing_dumps_only(self, tmp_path, caplog):
        import universe.universe_fundamentals_engine as engine

        _write_aged_dump(tmp_path, "AGED", {"quoteType": "EQUITY", "beta": 1.0}, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        young = _write_aged_dump(tmp_path, "YOUNG", {"quoteType": "EQUITY", "beta": 1.0, "trailingCashFlowStatement": _STATEMENT}, 1)
        fresh = {"quoteType": "EQUITY", "beta": 2.0}
        with patch("quant.quant_signals.QuantEngine._scan_scope", return_value={"AGED", "YOUNG", "NODUMP"}), \
             patch.object(engine, "FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path), \
             patch.object(engine, "_get_universe_target_tickers", return_value=["NODUMP"]), \
             patch.object(engine, "load_blacklist", return_value=set()), \
             patch.object(engine, "ignored_tickers_set", return_value=set()), \
             patch.object(engine.yahoo_engine, "get_ticker_info", return_value=fresh) as lookup, \
             patch.object(engine.yahoo_engine, "get_trailing_cash_flow", side_effect=[None, {"Free Cash Flow": 5.0}]), \
             patch.object(engine, "time"), \
             caplog.at_level("INFO", logger="universe.universe_fundamentals_engine"):
            engine.refresh_due_fundamentals()

        assert lookup.call_args_list == [call("NODUMP", retry_rate_limit=False), call("AGED", retry_rate_limit=False)]
        assert json.loads((tmp_path / "AGED.json").read_text())["trailingCashFlowStatement"]["free_cash_flow"] == 5.0
        assert json.loads((tmp_path / "NODUMP.json").read_text()) == fresh
        assert json.loads(young.read_text())["beta"] == 1.0
        assert "1 of 2 due dump(s) refreshed" in caplog.text, "a dump stored without its cash flow statement stays due"

    def test_the_degraded_check_runs_after_the_loop_and_when_nothing_is_due(self, run):
        with patch.object(run.engine, "check_fundamentals_refresh_degraded") as degraded:
            run.engine.refresh_due_fundamentals()
            degraded.assert_called_once_with()
            degraded.reset_mock()
            run.due.return_value = []
            run.engine.refresh_due_fundamentals()
            degraded.assert_called_once_with()

    def test_one_rate_limit_waits_for_the_reset_settles_and_continues(self, run):
        def fetch(ticker):
            if ticker == "BBB":
                run.state["trips"] += 1

        run.fetch.side_effect = fetch
        run.engine.refresh_due_fundamentals()

        assert run.calls.mock_calls == [
            call.fetch("AAA"), call.sleep(0.4),
            call.fetch("BBB"), call.wait(), call.sleep(FUNDAMENTALS_REFRESH_SETTLE_SECONDS),
            call.fetch("CCC"), call.sleep(0.4),
            call.fetch("DDD"), call.sleep(0.4),
        ]

    def test_stops_for_the_night_at_the_rate_limit_ceiling(self, run, caplog):
        def fetch(ticker):
            run.state["trips"] += 1

        run.fetch.side_effect = fetch
        with caplog.at_level("WARNING", logger="universe.universe_fundamentals_engine"):
            run.engine.refresh_due_fundamentals()

        assert run.fetch.call_count == FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS
        assert run.wait.call_count == FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS - 1
        assert "Fundamentals refresh stopped" in caplog.text

    def test_a_ticker_that_raises_does_not_stop_the_loop(self, run):
        def fetch(ticker):
            if ticker == "AAA":
                raise OSError("disk full")

        run.fetch.side_effect = fetch
        run.engine.refresh_due_fundamentals()

        assert run.fetch.call_args_list == [call("AAA"), call("BBB"), call("CCC"), call("DDD")]

    @pytest.mark.parametrize("failing", ["scope", "due"])
    def test_a_failed_listing_is_logged_and_never_raises(self, run, caplog, failing):
        getattr(run, failing).side_effect = OSError("unreadable")
        with caplog.at_level("ERROR", logger="universe.universe_fundamentals_engine"):
            run.engine.refresh_due_fundamentals()

        run.fetch.assert_not_called()
        assert "could not list the due dumps" in caplog.text

    @pytest.mark.parametrize("scope", [None, set()])
    def test_without_a_scan_scope_nothing_is_done(self, run, scope):
        run.scope.return_value = scope
        run.engine.refresh_due_fundamentals()

        run.due.assert_not_called()
        run.fetch.assert_not_called()
        run.sleep.assert_not_called()


    def test_a_run_with_nothing_due_is_recorded_as_empty(self, run):
        from db.helpers import get_latest_fundamentals_refresh_run

        run.due.return_value = []
        run.engine.refresh_due_fundamentals()

        row = get_latest_fundamentals_refresh_run()
        assert (row["due"], row["refreshed"], row["rate_limits"], row["stopped_early"]) == (0, 0, 0, False)
        assert row["started_at"] <= row["finished_at"]

    def test_a_failed_listing_is_recorded_with_null_counts(self, run):
        from db.helpers import get_latest_fundamentals_refresh_run

        run.due.side_effect = OSError("unreadable")
        run.engine.refresh_due_fundamentals()

        row = get_latest_fundamentals_refresh_run()
        assert (row["due"], row["refreshed"], row["rate_limits"], row["stopped_early"]) == (None, None, None, False)

    def test_a_complete_run_is_recorded_with_its_counts(self, run, tmp_path):
        from db.helpers import get_latest_fundamentals_refresh_run

        def fetch(ticker):
            if ticker == "CCC":
                raise OSError("disk full")
            _write_aged_dump(tmp_path, ticker, {}, 0)
            return {}

        run.fetch.side_effect = fetch
        with patch.object(run.engine, "FUNDAMENTALS_DIR", tmp_path):
            run.engine.refresh_due_fundamentals()

        row = get_latest_fundamentals_refresh_run()
        assert (row["due"], row["refreshed"], row["rate_limits"], row["stopped_early"]) == (4, 3, 0, False)

    def test_a_run_that_stops_at_the_rate_limit_ceiling_is_recorded_as_stopped_early(self, run, tmp_path):
        from db.helpers import get_latest_fundamentals_refresh_run

        def fetch(ticker):
            run.state["trips"] += 1
            _write_aged_dump(tmp_path, ticker, {}, 0)
            return {}

        run.fetch.side_effect = fetch
        with patch.object(run.engine, "FUNDAMENTALS_DIR", tmp_path):
            run.engine.refresh_due_fundamentals()

        row = get_latest_fundamentals_refresh_run()
        assert row["due"] == 4
        assert row["stopped_early"] is True
        assert row["rate_limits"] == FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS
        assert row["refreshed"] == FUNDAMENTALS_REFRESH_MAX_RATE_LIMITS

    def test_a_failure_to_record_the_run_never_raises(self, run, caplog):
        with patch.object(run.engine, "record_fundamentals_refresh_run", side_effect=OSError("locked")), \
             caplog.at_level("ERROR", logger="universe.universe_fundamentals_engine"):
            run.engine.refresh_due_fundamentals()

        assert "could not record the run" in caplog.text


class TestUpsertFundamentalsLeavesTheBarPrice:
    """stock_signals.current_price is the Quant Scan's last daily close; the weekly `.info` quote only fills a row that has none."""

    TICKER = "ZZUPSERTPRICE.L"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def _price(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT current_price, company_name FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()
        finally:
            conn.close()

    def test_an_existing_price_is_kept(self):
        conn = _db.get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, current_price) VALUES (?, ?)", (self.TICKER, 8890.0))
            conn.commit()
        finally:
            conn.close()

        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 6925.0})

        row = self._price()
        assert row["company_name"] == "Test Co"
        assert row["current_price"] == 8890.0

    def test_a_missing_price_is_filled(self):
        conn = _db.get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, piotroski_f_score) VALUES (?, ?)", (self.TICKER, 6.0))
            conn.commit()
        finally:
            conn.close()

        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 6925.0})

        assert self._price()["current_price"] == 6925.0

    def test_a_new_row_takes_the_quote(self):
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 6925.0})

        assert self._price()["current_price"] == 6925.0


class TestUpsertFundamentalsName:
    TICKER = "0PZZUPS.L"

    def _name(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()["company_name"]
        finally:
            conn.close()

    def test_ticker_name_is_stored_as_null_and_never_overwrites_a_stored_name(self):
        _upsert_fundamentals(self.TICKER, {"shortName": self.TICKER, "quoteType": "MUTUALFUND"})
        assert self._name() is None
        _upsert_fundamentals(self.TICKER, {"shortName": "Good Fund"})
        assert self._name() == "Good Fund"
        _upsert_fundamentals(self.TICKER, {"shortName": self.TICKER})
        assert self._name() == "Good Fund"


class TestUpsertFundamentalsMissingProfileFieldsAreNull:
    TICKER = "ZZUPSNULL"

    def _row(self, info):
        _upsert_fundamentals(self.TICKER, info)
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT sector, country, trailing_pe, currency, quote_type FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()
        finally:
            conn.close()

    def test_missing_sector_and_country_are_null(self):
        row = self._row({"shortName": "Test Co", "quoteType": "EQUITY", "trailingPE": 12.0})
        assert row["sector"] is None and row["country"] is None
        assert row["trailing_pe"] == 12.0

    def test_empty_country_is_null_and_category_still_fills_sector(self):
        row = self._row({"shortName": "Test Fund", "quoteType": "MUTUALFUND", "category": "Global Equity", "country": ""})
        assert row["sector"] == "Global Equity" and row["country"] is None

    def test_united_kingdom_is_abbreviated(self):
        row = self._row({"shortName": "Test Co", "quoteType": "EQUITY", "sector": "Energy", "country": "United Kingdom"})
        assert (row["sector"], row["country"]) == ("Energy", "UK")

    def test_non_us_listing_without_currency_or_quote_type_stores_null(self):
        _db_ticker = self.TICKER
        self.TICKER = "ZZUPSNULL.L"
        try:
            row = self._row({"shortName": "Test Plc"})
            assert (row["currency"], row["quote_type"]) == (None, None)
        finally:
            self._cleanup(self.TICKER)
            self.TICKER = _db_ticker

    def test_stored_currency_and_quote_type_survive_a_dump_missing_them(self):
        self.TICKER = "ZZUPSNULL.L"
        try:
            self._row({"shortName": "Test Fund", "quoteType": "ETF", "currency": "GBp"})
            row = self._row({"shortName": "Test Fund"})
            assert (row["currency"], row["quote_type"]) == ("GBp", "ETF")
            row = self._row({"shortName": "Test Fund", "quoteType": "EQUITY", "currency": "GBP"})
            assert (row["currency"], row["quote_type"]) == ("GBP", "EQUITY")
        finally:
            self._cleanup(self.TICKER)
            self.TICKER = "ZZUPSNULL"

    def test_plain_ticker_without_currency_or_quote_type_defaults_to_us_equity(self):
        row = self._row({"shortName": "Test Co"})
        assert (row["currency"], row["quote_type"]) == ("USD", "EQUITY")

    @staticmethod
    def _cleanup(ticker):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("quote_type", ["ETF", "MUTUALFUND"])
    def test_fund_trailing_pe_is_null(self, quote_type):
        assert self._row({"shortName": "Test Fund", "quoteType": quote_type, "trailingPE": 25.0})["trailing_pe"] is None

    @pytest.mark.parametrize("quote_type", ["ETF", "MUTUALFUND"])
    def test_fund_without_category_or_sector_gets_the_fund_sector(self, quote_type):
        assert self._row({"shortName": "Test Fund", "quoteType": quote_type})["sector"] == "Fund"


class TestRefreshUniverseMarketCaps:
    @pytest.fixture(autouse=True)
    def _universe(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM market_universe")
            conn.executemany(
                "INSERT INTO market_universe (ticker, quote_type, market_cap, market_cap_currency, market_cap_at) VALUES (?, ?, ?, ?, ?)",
                [("ZZCAP1", None, None, None, None), ("ZZCAP2.L", "EQUITY", 5e8, "GBP", "2026-01-01 00:00:00"),
                 ("ZZCAP3", "EQUITY", None, None, None), ("ZZCAPF", "ETF", None, None, None), ("TBILL-1", "EQUITY", None, None, None)],
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _stored():
        conn = _db.get_connection()
        try:
            return {r["ticker"]: (r["market_cap"], r["market_cap_currency"], r["market_cap_at"]) for r in conn.execute("SELECT * FROM market_universe")}
        finally:
            conn.close()

    @staticmethod
    def _run(fetch, batch=2):
        with patch.object(ufe, "MARKET_CAP_BATCH_SIZE", batch), patch.object(ufe.yahoo_engine, "fetch_market_caps", side_effect=fetch) as mock:
            ufe.refresh_universe_market_caps()
        return [c.args[0] for c in mock.call_args_list]

    def test_stocks_are_asked_in_batches_and_the_answered_currency_is_stored_in_its_major_unit(self):
        answers = {"ZZCAP1": (1e9, "USD"), "ZZCAP2.L": (7e8, "GBp"), "ZZCAP3": (2e9, "EUR")}
        stamp = report_data_stamp()
        asked = self._run(lambda batch: {t: answers[t] for t in batch})
        assert report_data_stamp() != stamp  # the discovery cache reloads on a new cap
        assert asked == [["ZZCAP1", "ZZCAP2.L"], ["ZZCAP3"]]
        stored = self._stored()
        assert {t: v[:2] for t, v in stored.items()} == {
            "ZZCAP1": (1e9, "USD"), "ZZCAP2.L": (7e8, "GBP"), "ZZCAP3": (2e9, "EUR"), "ZZCAPF": (None, None), "TBILL-1": (None, None),
        }
        assert stored["ZZCAP2.L"][2] > "2026-01-01 00:00:00"

    def test_a_stock_without_an_answer_and_a_failed_batch_keep_the_stored_value(self):
        def fetch(batch):
            if "ZZCAP3" in batch:
                raise RuntimeError("HTTP 500")
            return {"ZZCAP1": (1e9, "USD")}
        self._run(fetch)
        stored = self._stored()
        assert stored["ZZCAP1"][:2] == (1e9, "USD")
        assert stored["ZZCAP2.L"] == (5e8, "GBP", "2026-01-01 00:00:00")
        assert stored["ZZCAP3"] == (None, None, None)

    def test_answers_without_any_cap_are_logged_as_a_warning(self, caplog):
        self._run(lambda batch: {})
        assert [r.levelname for r in caplog.records if "stored for 0 of 3" in r.message] == ["WARNING"]
        assert self._stored()["ZZCAP2.L"] == (5e8, "GBP", "2026-01-01 00:00:00")

    def test_it_stops_after_the_failure_limit(self):
        with patch.object(ufe, "MARKET_CAP_MAX_FAILED_BATCHES", 2):
            assert len(self._run(MagicMock(side_effect=RuntimeError("HTTP 429")), batch=1)) == 2


class TestPriceTime:
    TICKER = "TST_UF_PRICE_TIME"

    def teardown_method(self):
        self._run("DELETE FROM stock_signals WHERE ticker=?", self.TICKER)

    def _run(self, sql, *args):
        conn = _db.get_connection()
        try:
            row = conn.execute(sql, args).fetchone()
            conn.commit()
            return row
        finally:
            conn.close()

    def _stored(self):
        return tuple(self._run("SELECT current_price, price_time FROM stock_signals WHERE ticker=?", self.TICKER))

    def test_a_kept_price_keeps_its_own_time(self):
        self._run("INSERT INTO stock_signals (ticker, current_price, price_time) VALUES (?, 10, '2026-12-01 21:00:00')", self.TICKER)
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 12.0, "regularMarketTime": 1796677200})
        assert self._stored() == (10, "2026-12-01 21:00:00")

    def test_a_kept_price_of_unknown_time_stays_unknown(self):
        self._run("INSERT INTO stock_signals (ticker, current_price) VALUES (?, 10)", self.TICKER)
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 12.0, "regularMarketTime": 1796677200})
        assert self._stored() == (10, None)

    def test_a_first_price_brings_its_time_and_a_previous_close_none(self):
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "regularMarketPrice": 12.0, "regularMarketTime": 1796677200})
        assert self._stored() == (12.0, time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(1796677200)))
        self.teardown_method()
        _upsert_fundamentals(self.TICKER, {"shortName": "Test Co", "previousClose": 11.0, "regularMarketTime": 1796677200})
        assert self._stored() == (11.0, None)
