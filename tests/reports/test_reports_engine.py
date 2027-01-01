"""
Focus on Python-side logic that the SQL cannot enforce:
  - get_dividend_harvest_setups: rows whose ex-div date is not a real YYYY-MM-DD, or is already
    in the past (UTC), are dropped and the rest sort ascending by date.
  - get_mean_reversion_setups: min_sma_distance in-Python filter.
  - Empty-DB guard paths for all public functions.
  - A database error propagates (it is never reported as an empty screen) and the connection is closed.
"""
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from unittest.mock import patch, MagicMock

from constants import FUNDAMENTALS_MAX_AGE_DAYS, REPORT_QUANT_MAX_AGE_TRADING_DAYS
from db import database
from db.helpers import trading_day_cutoff_date
from mcp_server.discovery import market_cap_reader, policy_floors
from reports.reports_engine import (
    fundamentals_coverage_sentence,
    get_dividend_harvest_setups,
    get_mean_reversion_setups,
    get_sector_trends,
    get_leaders_laggards,
    get_quality_compounders,
    get_quality_on_sale,
    get_garp_tenbaggers,
    get_listing_labels,
    get_screener_rows,
)

pytestmark = [pytest.mark.reports, pytest.mark.restore_tables("market_universe", "quant_signals", "stock_signals", "reverse_dcf", "asset_profiles")]


def _day(offset):
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


def _seed_universe(conn, ticker, company="Test Co", sector="Technology"):
    conn.execute(
        "INSERT OR REPLACE INTO market_universe (ticker, company_name, sector, is_index) VALUES (?,?,?,1)",
        (ticker, company, sector),
    )


FIXED_TODAY = date(2026, 12, 7)
FRESH_DATE = "2026-12-04"
STALE_DATE = "2026-11-27"


@pytest.fixture(autouse=True)
def _pin_report_today():
    with patch("reports.reports_engine.report_quant_fresh_since", lambda: trading_day_cutoff_date(FIXED_TODAY, REPORT_QUANT_MAX_AGE_TRADING_DAYS).isoformat()):
        yield


def _seed_quant_signal(conn, ticker, rsi=50.0, close=100.0, sma_50=90.0, sma_200=80.0, day=FRESH_DATE):
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, rsi_14, close_price, sma_50, sma_200) "
        "VALUES (?,?,?,?,?,?)",
        (ticker, day, rsi, close, sma_50, sma_200),
    )


def _seed_history(conn, ticker, close=100.0, volume=10_000, rows=20, wiggle=True, currency=None, newest=FRESH_DATE, rsi=25.0):
    """`rows` consecutive daily quant_signals rows ending `newest`; closes step by 0.01 (distinct) unless wiggle is False."""
    end = date.fromisoformat(newest)
    for i in range(rows):
        c = close + (0.01 * (i % 15) if wiggle else 0.0) if i else close
        conn.execute(
            "INSERT OR REPLACE INTO quant_signals (ticker, date, rsi_14, close_price, sma_50, sma_200, volume) VALUES (?,?,?,?,?,?,?)",
            (ticker, (end - timedelta(days=i)).isoformat(), rsi, c, close * 0.9, close * 0.8, volume),
        )
    if currency:
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, ?)", (ticker, currency))


def _seed_stock_signal(conn, ticker, div_yield=0.04, ex_date=None,
                       score=65, quote_type="EQUITY"):
    ex_date = _day(30) if ex_date is None else ex_date
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals "
        "(ticker, dividend_yield, ex_dividend_date, composite_score, quote_type, "
        " roe, profit_margin, debt_to_equity, revenue_growth, current_ratio, "
        " trailing_pe, forward_pe, fifty_two_week_low, peter_lynch_peg, last_updated) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ticker, div_yield, ex_date, score, quote_type,
         0.20, 0.15, 50.0, 0.20, 2.0, 18.0, 20.0, 85.0, 0.5, FRESH_DATE),
    )


class TestGarpMarketCapFloor:
    """The GARP screen reads stock_signals.market_cap; a row with no market cap never passes the floor."""

    def _seed(self, conn, ticker, market_cap):
        _seed_universe(conn, ticker)
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, quote_type, peter_lynch_peg, revenue_growth, roe, forward_pe, market_cap, last_updated) "
            "VALUES (?, 'EQUITY', 0.5, 0.3, 0.3, 20.0, ?, ?)",
            (ticker, market_cap, FRESH_DATE),
        )

    def test_null_market_cap_is_excluded_and_a_cap_above_the_floor_is_included(self):
        conn = database.get_connection()
        try:
            self._seed(conn, "TSTGARP_BIG", 5e9)
            self._seed(conn, "TSTGARP_NULL", None)
            self._seed(conn, "TSTGARP_SMALL", 1e8)
            conn.commit()
        finally:
            conn.close()

        tickers = {r["ticker"]: r["market_cap"] for r in get_garp_tenbaggers() if r["ticker"].startswith("TSTGARP_")}

        assert tickers == {"TSTGARP_BIG": 5e9}

    def test_equal_peg_values_are_ordered_by_ticker_and_never_by_ml_confidence(self):
        conn = database.get_connection()
        try:
            for ticker, confidence in (("TSTGARP_B", 50.0), ("TSTGARP_C", 90.0), ("TSTGARP_A", 10.0)):
                self._seed(conn, ticker, 5e9)
                _seed_quant_signal(conn, ticker)
                conn.execute("UPDATE quant_signals SET ml_confidence_score = ?, ml_scored_at = datetime('now') WHERE ticker = ?", (confidence, ticker))
            conn.commit()
        finally:
            conn.close()

        rows = [(r["ticker"], r["ml_confidence_score"]) for r in get_garp_tenbaggers() if r["ticker"].startswith("TSTGARP_")]

        assert rows == [("TSTGARP_A", 10.0), ("TSTGARP_B", 50.0), ("TSTGARP_C", 90.0)]


class TestDividendHarvestDateParsing:
    """Unit tests for the ex-dividend date filter."""

    def _fake_row(self, ex_date_raw, div_yield=0.05, score=65):
        return {
            "ticker": "TST", "company_name": "Test", "country": "US",
            "sector": "Tech", "exchange": "NYSE", "currency": "USD",
            "close_price": 100.0, "dividend_yield": div_yield,
            "ex_dividend_date": ex_date_raw, "composite_score": score,
            "ml_confidence_score": 70.0,
        }

    def _run_with_rows(self, rows):
        """Patch the DB query to return the supplied rows and collect the result."""
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.fetchall.return_value = [
            {k: v for k, v in r.items()} for r in rows
        ]
        # Make dict(row) work on plain dicts
        mock_conn.cursor.return_value.fetchall.return_value = rows
        with patch("reports.reports_engine.get_connection", return_value=mock_conn):
            return get_dividend_harvest_setups(min_yield=0.0, min_score=0)

    def test_iso_string_passthrough(self):
        d = _day(15)
        result = self._run_with_rows([self._fake_row(d)])
        assert len(result) == 1
        assert result[0]["ex_dividend_date"] == d

    @pytest.mark.parametrize("bad", ["bad-date", "1788220800", "946684799", "2026-13-45", "2026-9-1", 1788220800])
    def test_value_that_is_not_an_iso_date_drops_row(self, bad):
        assert self._run_with_rows([self._fake_row(bad)]) == []

    def test_only_the_non_iso_rows_are_dropped(self):
        rows = [self._fake_row(_day(30)), self._fake_row("1788220800"), self._fake_row(_day(5))]
        result = self._run_with_rows(rows)
        assert [r["ex_dividend_date"] for r in result] == [_day(5), _day(30)]

    def test_results_sorted_ascending_by_ex_date(self):
        rows = [self._fake_row(_day(60)), self._fake_row(_day(3)), self._fake_row(_day(20))]
        result = self._run_with_rows(rows)
        dates = [r["ex_dividend_date"] for r in result]
        assert dates == sorted(dates)

    def test_past_ex_date_is_dropped_and_today_is_kept(self):
        rows = [self._fake_row(_day(-1)), self._fake_row(_day(7)), self._fake_row(_day(0))]
        result = self._run_with_rows(rows)
        assert [r["ex_dividend_date"] for r in result] == [_day(0), _day(7)]

    def test_real_db_query_keeps_only_today_and_future_soonest_first(self):
        conn = database.get_connection()
        try:
            for t, off in (("TSTDH_PAST", -1), ("TSTDH_FUT", 10), ("TSTDH_TODAY", 0)):
                _seed_universe(conn, t)
                _seed_quant_signal(conn, t)
                _seed_stock_signal(conn, t, ex_date=_day(off))
            _seed_universe(conn, "TSTDH_UNK")
            _seed_quant_signal(conn, "TSTDH_UNK")
            _seed_stock_signal(conn, "TSTDH_UNK", ex_date="Unknown")
            conn.commit()
        finally:
            conn.close()

        result = [r for r in get_dividend_harvest_setups(min_yield=0.0, min_score=0) if r["ticker"].startswith("TSTDH_")]

        assert [(r["ticker"], r["ex_dividend_date"]) for r in result] == [("TSTDH_TODAY", _day(0)), ("TSTDH_FUT", _day(10))]

    def test_empty_query_result_returns_empty_list(self):
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.fetchall.return_value = []
        with patch("reports.reports_engine.get_connection", return_value=mock_conn):
            assert get_dividend_harvest_setups() == []


class TestMeanReversionSmaFilter:
    """The min_sma_distance filter is applied in Python, not SQL."""

    def _seed(self):
        conn = database.get_connection()
        try:
            _seed_universe(conn, "AAPL")
            _seed_universe(conn, "MSFT")
            # AAPL: close=110, sma_200=100 → distance = 10%
            _seed_history(conn, "AAPL", close=110.0, rsi=25.0)
            conn.execute("UPDATE quant_signals SET sma_200 = 100.0 WHERE ticker = 'AAPL'")
            # MSFT: close=102, sma_200=100 → distance = 2%
            _seed_history(conn, "MSFT", close=102.0, rsi=28.0)
            conn.execute("UPDATE quant_signals SET sma_200 = 100.0 WHERE ticker = 'MSFT'")
            conn.commit()
        finally:
            conn.close()

    def test_zero_min_distance_returns_both(self):
        self._seed()
        result = get_mean_reversion_setups(max_rsi=30.0, min_sma_distance=0.0)
        tickers = {r["ticker"] for r in result}
        assert "AAPL" in tickers
        assert "MSFT" in tickers

    def test_high_min_distance_filters_close_stock(self):
        self._seed()
        # Only AAPL (10%) should pass when min_sma_distance=5.0
        result = get_mean_reversion_setups(max_rsi=30.0, min_sma_distance=5.0)
        tickers = {r["ticker"] for r in result}
        assert "AAPL" in tickers
        assert "MSFT" not in tickers


class TestEmptyDbGuards:
    """All public functions must return [] when the query returns no rows."""

    def _empty_conn(self):
        m = MagicMock()
        m.cursor.return_value.fetchall.return_value = []
        return m

    def test_get_sector_trends_empty(self):
        with patch("reports.reports_engine.get_connection", return_value=self._empty_conn()):
            assert get_sector_trends() == []

    def test_get_leaders_laggards_empty(self):
        with patch("reports.reports_engine.get_connection", return_value=self._empty_conn()):
            assert get_leaders_laggards() == []

    def test_get_quality_compounders_empty(self):
        with patch("reports.reports_engine.get_connection", return_value=self._empty_conn()):
            assert get_quality_compounders() == []

    def test_get_quality_on_sale_empty(self):
        with patch("reports.reports_engine.get_connection", return_value=self._empty_conn()):
            assert get_quality_on_sale() == []

    def test_get_garp_tenbaggers_empty(self):
        with patch("reports.reports_engine.get_connection", return_value=self._empty_conn()):
            assert get_garp_tenbaggers() == []


class TestReportsLeaveOutUnadjustedSplits:
    def test_a_flagged_ticker_is_not_ranked(self):
        tickers = ("ZZLEADOK", "ZZLEADSPLIT")
        conn = database.get_connection()
        try:
            for ticker in tickers:
                _seed_history(conn, ticker, rsi=65.0)
                conn.execute("INSERT OR REPLACE INTO market_universe (ticker) VALUES (?)", (ticker,))
            conn.execute("UPDATE quant_signals SET split_suspect = 1 WHERE ticker = 'ZZLEADSPLIT'")
            conn.commit()
            assert {r["ticker"] for r in get_leaders_laggards()} & set(tickers) == {"ZZLEADOK"}
            conn.execute("UPDATE quant_signals SET rsi_14 = 20.0 WHERE ticker LIKE 'ZZLEAD%'")
            conn.commit()
            assert {r["ticker"] for r in get_mean_reversion_setups()} & set(tickers) == {"ZZLEADOK"}
            newest = "date = (SELECT MAX(date) FROM quant_signals WHERE ticker = 'ZZLEADSPLIT')"
            conn.execute(f"UPDATE quant_signals SET split_suspect = 0 WHERE ticker = 'ZZLEADSPLIT' AND {newest}")
            conn.commit()
            assert {r["ticker"] for r in get_mean_reversion_setups()} & set(tickers) == set(tickers)
        finally:
            for table in ("quant_signals", "market_universe"):
                conn.execute(f"DELETE FROM {table} WHERE ticker LIKE 'ZZLEAD%'")
            conn.commit()
            conn.close()


class TestSentimentOnlyRows:
    """A sentiment scan of a never-scanned ticker stores a row with no close price; the price reports leave it out."""

    PRICED, UNPRICED, NOT_FT = "TSTSENT_PRICED", "TSTSENT_ONLY", "TSTSENT_NOTFT"
    SECTOR = "TSTSENT Sector"

    def _seed(self):
        conn = database.get_connection()
        try:
            for t, is_freetrade in ((self.PRICED, 1), (self.UNPRICED, 1), (self.NOT_FT, 0)):
                _seed_universe(conn, t, sector=self.SECTOR)
                conn.execute("UPDATE market_universe SET is_freetrade = ? WHERE ticker = ?", (is_freetrade, t))
                _seed_stock_signal(conn, t)
            _seed_quant_signal(conn, self.PRICED)
            _seed_quant_signal(conn, self.NOT_FT)
            conn.execute(
                "INSERT OR REPLACE INTO quant_signals (ticker, date, sentiment_score, sentiment_scored_at) VALUES (?, ?, 0.4, ?)",
                (self.UNPRICED, FRESH_DATE, f"{FRESH_DATE} 12:00:00"),
            )
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("freetrade_only, expected", [(False, {PRICED, NOT_FT}), (True, {PRICED})])
    def test_screener_leaves_out_the_row_with_no_price(self, freetrade_only, expected):
        self._seed()
        assert {r["ticker"] for r in get_screener_rows(freetrade_only) if r["ticker"].startswith("TSTSENT_")} == expected

    def test_sector_trends_do_not_count_it(self):
        self._seed()
        assert [r["total_stocks"] for r in get_sector_trends() if r["sector"] == self.SECTOR] == [2]

    def test_dividend_harvest_leaves_it_out(self):
        self._seed()
        tickers = {r["ticker"] for r in get_dividend_harvest_setups(min_yield=0.0, min_score=0) if r["ticker"].startswith("TSTSENT_")}
        assert tickers == {self.PRICED, self.NOT_FT}


class TestDatabaseErrorsPropagate:
    """A failed query raises so a caller can tell it from a screen with no matches."""

    ENGINES = [
        get_sector_trends, get_mean_reversion_setups, get_leaders_laggards, get_dividend_harvest_setups,
        get_quality_compounders, get_quality_on_sale, get_garp_tenbaggers,
    ]

    @pytest.mark.parametrize("engine", ENGINES, ids=lambda f: f.__name__)
    def test_query_error_raises_and_closes_the_connection(self, engine):
        conn = MagicMock()
        conn.cursor.return_value.execute.side_effect = sqlite3.OperationalError("no such table: quant_signals")
        with patch("reports.reports_engine.get_connection", return_value=conn):
            with pytest.raises(sqlite3.OperationalError):
                engine()
        conn.close.assert_called_once()

    @pytest.mark.parametrize("engine", ENGINES, ids=lambda f: f.__name__)
    def test_connection_error_raises(self, engine):
        with patch("reports.reports_engine.get_connection", side_effect=sqlite3.OperationalError("unable to open database file")):
            with pytest.raises(sqlite3.OperationalError):
                engine()


class TestScreenerReverseDcf:
    """The screener LEFT JOINs reverse_dcf: stored values pass through, tickers without a row get None."""

    def test_rows_carry_the_reverse_dcf_fields_or_none(self):
        conn = database.get_connection()
        try:
            for t in ("TSTDCF_A", "TSTDCF_B"):
                _seed_universe(conn, t)
                _seed_quant_signal(conn, t)
            conn.execute(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, expectation_gap, verdict, implied_revenue_cagr) "
                "VALUES ('TSTDCF_A', '2026-11-01T00:00:00+00:00', 'ok', 0.07, 0.03, 'Stretched', 0.05)"
            )
            conn.commit()
        finally:
            conn.close()
        rows = {r["ticker"]: r for r in get_screener_rows(False)}
        a, b = rows["TSTDCF_A"], rows["TSTDCF_B"]
        assert (a["implied_fcf_cagr"], a["expectation_gap"], a["dcf_verdict"], a["implied_revenue_cagr"]) == (0.07, 0.03, "Stretched", 0.05)
        assert all(b[k] is None for k in ("implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr", "dcf_na_reason"))


class TestScreenerMarketCap:
    """The nightly market_universe cap comes before stock_signals', each with its own currency, until it is too old."""

    @pytest.mark.parametrize("cap,cap_currency,age_days,signal_cap,expected", [
        (62e9, "USD", 0, 46e9, (62e9, "USD")),
        (62e9, "USD", FUNDAMENTALS_MAX_AGE_DAYS - 1, None, (62e9, "USD")),
        (62e9, "USD", FUNDAMENTALS_MAX_AGE_DAYS + 1, 46e9, (46e9, "GBP")),
        (62e9, "USD", FUNDAMENTALS_MAX_AGE_DAYS + 1, None, (None, None)),
        (None, None, None, 46e9, (46e9, "GBP")),
    ])
    def test_source_and_currency(self, cap, cap_currency, age_days, signal_cap, expected):
        stamp = None if age_days is None else (datetime.now(timezone.utc) - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S")
        conn = database.get_connection()
        try:
            _seed_universe(conn, "TSTCAP.L")
            _seed_quant_signal(conn, "TSTCAP.L")
            conn.execute("UPDATE market_universe SET market_cap = ?, market_cap_currency = ?, market_cap_at = ? WHERE ticker = 'TSTCAP.L'", (cap, cap_currency, stamp))
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, quote_type, currency, market_cap) VALUES ('TSTCAP.L', 'EQUITY', 'GBp', ?)", (signal_cap,))
            conn.commit()
        finally:
            conn.close()
        row = next(r for r in get_screener_rows(False) if r["ticker"] == "TSTCAP.L")
        assert (row["market_cap"], row["market_cap_currency"]) == expected


class TestQuoteCurrency:
    """A stored currency is served as it is; an unknown one is USD only for a ticker without a dot."""

    CASES = {"TSTCUR.L": (None, None), "TSTCUR": (None, "USD"), "TSTCURGB.L": ("GBp", "GBp")}

    def _seed(self):
        conn = database.get_connection()
        try:
            for ticker, (stored, _) in self.CASES.items():
                _seed_universe(conn, ticker)
                _seed_history(conn, ticker, volume=10_000_000)
                _seed_stock_signal(conn, ticker)
                conn.execute(
                    "UPDATE stock_signals SET currency = ?, market_cap = 5e9, fifty_two_week_low = 99.0, last_updated = ? WHERE ticker = ?",
                    (stored, FRESH_DATE, ticker),
                )
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("report", [
        lambda: get_screener_rows(False), get_mean_reversion_setups, get_leaders_laggards,
        lambda: get_dividend_harvest_setups(min_yield=0.0, min_score=0), get_quality_compounders, get_quality_on_sale, get_garp_tenbaggers,
    ], ids=["screener", "mean_reversion", "leaders", "dividend_harvest", "compounders", "on_sale", "garp"])
    def test_every_report(self, report):
        self._seed()
        served = {r["ticker"]: r["currency"] for r in report() if r["ticker"] in self.CASES}
        assert served == {ticker: expected for ticker, (_, expected) in self.CASES.items()}

    def test_the_screeners_market_cap_currency_follows_the_same_rule(self):
        self._seed()
        served = {r["ticker"]: r["market_cap_currency"] for r in get_screener_rows(False) if r["ticker"] in self.CASES}
        assert served == {"TSTCUR.L": None, "TSTCUR": "USD", "TSTCURGB.L": "GBP"}

    def test_the_liquidity_floor_takes_a_row_without_a_currency(self):
        from db.helpers import report_liquid_tickers, report_quant_fresh_since
        self._seed()
        rows = [{"ticker": "TSTCUR.L", "close_price": 100.0, "currency": None}]
        assert report_liquid_tickers(rows, report_quant_fresh_since()) == {"TSTCUR.L"}

    def test_a_cap_in_an_unknown_currency_is_not_checked(self):
        with patch("mcp_server.discovery.get_rate_to_base") as rate:
            reader = market_cap_reader()
            row = {"quote_type": "EQUITY", "currency": None, "close_price": 1.0, "market_cap": 5e9, "market_cap_currency": None}
            assert reader(row) is None
            kept, counts = policy_floors([row], reader, {"USD": 5.0}, 1000.0)
        rate.assert_not_called()
        assert kept == [row]
        assert counts == {"excluded_by_min_price_usd": 0, "excluded_by_min_market_cap_m": 0, "market_cap_not_checked": 1}


class TestScreenerVar:
    """VaR is the latest non-null one up to VAR_MAX_AGE_DAYS old, not only the newest row's."""

    def _rows(self, var_by_day_age):
        today = datetime.now(timezone.utc).date()
        conn = database.get_connection()
        try:
            _seed_universe(conn, "TSTVAR")
            for age, var in var_by_day_age.items():
                day = (today - timedelta(days=age)).isoformat()
                _seed_quant_signal(conn, "TSTVAR", close=100.0 + age, day=day)
                conn.execute("UPDATE quant_signals SET var_95 = ?, cvar_95 = ? WHERE ticker = 'TSTVAR' AND date = ?", (var, var and var * 2, day))
            conn.commit()
        finally:
            conn.close()
        return [r for r in get_screener_rows(False) if r["ticker"] == "TSTVAR"]

    @pytest.mark.parametrize("stored,expected", [
        ({0: None, 6: 0.03, 10: 0.05}, 0.03),
        ({0: 0.02, 6: 0.03}, 0.02),
        ({0: None, 14: 0.03}, 0.03),
        ({0: None, 15: 0.03}, None),
        ({0: None}, None),
    ])
    def test_the_latest_var_in_the_window_is_shown_beside_the_newest_price(self, stored, expected):
        (row,) = self._rows(stored)
        assert row["close_price"] == 100.0
        assert (row["var_95"], row["cvar_95"]) == (expected, expected and expected * 2)


class TestStaleQuantRowsLeaveReports:
    """A ticker whose newest quant_signals row is older than REPORT_QUANT_MAX_AGE_TRADING_DAYS trading days drops out."""

    def test_the_cutoff_is_five_trading_days_before_today(self):
        assert trading_day_cutoff_date(FIXED_TODAY, REPORT_QUANT_MAX_AGE_TRADING_DAYS).isoformat() == "2026-11-30"

    def test_screener_and_leaders_keep_the_fresh_ticker_and_drop_the_stale_one(self):
        conn = database.get_connection()
        try:
            for t, day in (("TSTSTALE_FRESH", FRESH_DATE), ("TSTSTALE_OLD", STALE_DATE)):
                _seed_universe(conn, t)
                _seed_history(conn, t, newest=day)
            conn.commit()
        finally:
            conn.close()
        screener = {r["ticker"] for r in get_screener_rows(False) if r["ticker"].startswith("TSTSTALE_")}
        leaders = {r["ticker"] for r in get_leaders_laggards() if r["ticker"].startswith("TSTSTALE_")}
        assert screener == leaders == {"TSTSTALE_FRESH"}

    def test_a_ticker_is_judged_by_its_newest_row_not_an_older_one(self):
        conn = database.get_connection()
        try:
            _seed_universe(conn, "TSTSTALE_MIX")
            _seed_history(conn, "TSTSTALE_MIX", newest=FRESH_DATE)
            conn.commit()
        finally:
            conn.close()
        assert "TSTSTALE_MIX" in {r["ticker"] for r in get_leaders_laggards()}

    def test_garp_binds_the_cutoff_after_the_ml_cutoff(self):
        conn = database.get_connection()
        try:
            for t, day in (("TSTSTALE_GFRESH", FRESH_DATE), ("TSTSTALE_GOLD", STALE_DATE)):
                _seed_universe(conn, t)
                _seed_quant_signal(conn, t, close=77.0, day=day)
                conn.execute(
                    "INSERT OR REPLACE INTO stock_signals (ticker, quote_type, peter_lynch_peg, revenue_growth, roe, forward_pe, market_cap, last_updated) "
                    "VALUES (?, 'EQUITY', 0.5, 0.3, 0.3, 20.0, 5e9, ?)",
                    (t, FRESH_DATE),
                )
            conn.commit()
        finally:
            conn.close()
        rows = {r["ticker"]: r for r in get_garp_tenbaggers() if r["ticker"].startswith("TSTSTALE_")}
        assert rows["TSTSTALE_GFRESH"]["close_price"] == 77.0
        assert rows["TSTSTALE_GOLD"]["close_price"] is None

    def test_quality_compounders_show_no_price_for_a_stale_row(self):
        conn = database.get_connection()
        try:
            for t, day in (("TSTSTALE_QFRESH", FRESH_DATE), ("TSTSTALE_QOLD", STALE_DATE)):
                _seed_universe(conn, t)
                _seed_quant_signal(conn, t, close=55.0, day=day)
                _seed_stock_signal(conn, t)
            conn.commit()
        finally:
            conn.close()
        rows = {r["ticker"]: r for r in get_quality_compounders() if r["ticker"].startswith("TSTSTALE_")}
        assert rows["TSTSTALE_QFRESH"]["close_price"] == 55.0
        assert rows["TSTSTALE_QOLD"]["close_price"] is None

    @pytest.mark.parametrize("report", [get_quality_compounders, get_garp_tenbaggers], ids=lambda f: f.__name__)
    def test_a_ticker_the_nightly_run_stopped_covering_is_left_out(self, report):
        conn = database.get_connection()
        try:
            for t, day in (("TSTSTALE_SFRESH", FRESH_DATE), ("TSTSTALE_SOLD", STALE_DATE)):
                _seed_universe(conn, t)
                _seed_stock_signal(conn, t)
                conn.execute("UPDATE market_universe SET is_index = 1 WHERE ticker = ?", (t,))
                conn.execute("UPDATE stock_signals SET market_cap = 5e9, last_updated = ? WHERE ticker = ?", (f"{day} 23:00:00", t))
            conn.commit()
        finally:
            conn.close()
        found = {r["ticker"] for r in report()}
        assert "TSTSTALE_SFRESH" in found and "TSTSTALE_SOLD" not in found


class TestListingLabels:
    def test_maps_exchange_code_currency_and_falls_back_to_lse(self):
        conn = database.get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO market_universe (ticker, company_name, exchange) VALUES ('LBL_US', 'Label Us', 'NMS')")
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name, sector, currency) VALUES ('LBL_US', 'Label Us', 'Technology', 'USD')")
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name, currency) VALUES ('LBL_UK.L', '', 'GBp')")
            conn.commit()
        finally:
            conn.close()
        labels = get_listing_labels(["LBL_US", "LBL_UK.L", "LBL_NONE"])
        assert labels["LBL_US"] == {"company_name": "Label Us", "sector": "Technology", "currency": "USD", "exchange": "NASDAQ"}
        assert labels["LBL_UK.L"] == {"company_name": None, "sector": None, "currency": "GBp", "exchange": "LSE"}
        assert "LBL_NONE" not in labels

    def test_empty_list_returns_empty_dict(self):
        assert get_listing_labels([]) == {}


class TestFundNameReachesTheUniverseName:
    """Yahoo echoes the ticker as a fund's shortName; no writer keeps it, so the screener shows market_universe's name."""

    FUND = "0PZZFUND.L"

    def test_screener_row_shows_the_market_universe_name(self):
        from universe.profile_engine import update_single_profile
        from universe.universe_fundamentals_engine import _upsert_fundamentals
        info = {"shortName": self.FUND, "longName": self.FUND.lower(), "quoteType": "MUTUALFUND", "currency": "GBP", "exchange": "LSE"}
        conn = database.get_connection()
        try:
            _seed_universe(conn, self.FUND, company="Vanguard FTSE Global All Cap Fund Acc")
            _seed_quant_signal(conn, self.FUND)
            conn.commit()
        finally:
            conn.close()
        with patch("universe.profile_engine.yahoo_engine") as mock_ye, patch("universe.profile_engine.load_blacklist", return_value=set()):
            mock_ye.get_ticker_info.return_value = info
            assert update_single_profile(self.FUND) is True
        _upsert_fundamentals(self.FUND, info)
        row = next(r for r in get_screener_rows(False) if r["ticker"] == self.FUND)
        assert row["company_name"] == "Vanguard FTSE Global All Cap Fund Acc"
        assert row["quality_grade"] is None


class TestLiquidityFloor:
    """Mean Reversion and Momentum Leaders drop funds, penny, thin and near-constant-price tickers."""

    def _names(self, report):
        return {r["ticker"] for r in report() if r["ticker"].startswith("TSTLIQ")}

    def _seed(self):
        conn = database.get_connection()
        try:
            for t in ("TSTLIQ_OK", "TSTLIQ_FLAT", "TSTLIQ_PENNY", "TSTLIQ_PENCE", "TSTLIQ_THIN", "TSTLIQ_SHORT", "TSTLIQ_NOVOL", "TSTLIQ_PENCE_THIN", "0PTSTLIQ.L"):
                _seed_universe(conn, t)
            _seed_history(conn, "TSTLIQ_OK")
            _seed_history(conn, "TSTLIQ_FLAT", wiggle=False)
            _seed_history(conn, "TSTLIQ_PENNY", close=0.05, volume=100_000_000)
            _seed_history(conn, "TSTLIQ_PENCE", close=50.0, volume=10_000, currency="GBp")
            _seed_history(conn, "TSTLIQ_PENCE_THIN", close=50.0, volume=100, currency="GBp")
            _seed_history(conn, "TSTLIQ_THIN", volume=100)
            _seed_history(conn, "TSTLIQ_SHORT", rows=19)
            _seed_history(conn, "TSTLIQ_NOVOL", volume=None)
            _seed_history(conn, "0PTSTLIQ.L")
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("report", [get_mean_reversion_setups, get_leaders_laggards], ids=lambda f: f.__name__)
    def test_only_the_liquid_stocks_stay(self, report):
        self._seed()
        assert self._names(report) == {"TSTLIQ_OK"}

    @pytest.mark.parametrize("report", [get_mean_reversion_setups, get_leaders_laggards], ids=lambda f: f.__name__)
    def test_pence_are_converted_before_the_value_floor(self, report):
        self._seed()
        conn = database.get_connection()
        try:
            conn.execute("UPDATE quant_signals SET volume = 1000000 WHERE ticker = 'TSTLIQ_PENCE'")
            conn.execute("UPDATE quant_signals SET volume = 150000 WHERE ticker = 'TSTLIQ_PENCE_THIN'")
            conn.commit()
        finally:
            conn.close()
        # 50p * 1,000,000 = 500,000 GBP passes; 50p * 150,000 = 75,000 GBP fails (unconverted it would read 7.5M and pass)
        assert self._names(report) == {"TSTLIQ_OK", "TSTLIQ_PENCE"}

    def test_report_liquid_tickers_returns_the_passing_set_for_only_the_given_rows(self):
        from db.helpers import report_liquid_tickers, report_quant_fresh_since
        self._seed()
        rows = [{"ticker": t, "close_price": 100.0, "currency": "USD"} for t in ("TSTLIQ_OK", "TSTLIQ_FLAT", "TSTLIQ_THIN", "TSTLIQ_SHORT", "0PTSTLIQ.L", "TSTLIQ_UNSEEN")]
        assert report_liquid_tickers(rows, report_quant_fresh_since()) == {"TSTLIQ_OK"}
        assert report_liquid_tickers([rows[0]], report_quant_fresh_since()) == {"TSTLIQ_OK"}
        assert report_liquid_tickers([rows[1]], report_quant_fresh_since()) == set()
        assert report_liquid_tickers([], report_quant_fresh_since()) == set()

    def test_report_liquid_tickers_applies_the_price_floor_and_tolerates_a_missing_close(self):
        from db.helpers import report_liquid_tickers, report_quant_fresh_since
        self._seed()
        since = report_quant_fresh_since()
        assert report_liquid_tickers([{"ticker": "TSTLIQ_OK", "close_price": 0.05, "currency": "USD"}], since) == set()
        assert report_liquid_tickers([{"ticker": "TSTLIQ_OK", "close_price": None, "currency": "USD"}], since) == set()

    def test_report_liquid_tickers_chunks_a_long_ticker_list(self):
        from db.helpers import report_liquid_tickers, report_quant_fresh_since
        self._seed()
        rows = [{"ticker": f"TSTLIQ_NONE{i}", "close_price": 100.0, "currency": "USD"} for i in range(2000)]
        rows.append({"ticker": "TSTLIQ_OK", "close_price": 100.0, "currency": "USD"})
        assert report_liquid_tickers(rows, report_quant_fresh_since()) == {"TSTLIQ_OK"}


def test_fundamentals_coverage_counts_current_equities_with_a_core_ratio():
    """A stock Yahoo was never asked for has a row with a beta or a market cap and no core ratio: counted in the total, not as covered."""
    def counts():
        sentence = fundamentals_coverage_sentence()
        return tuple(int(part.replace(",", "")) for part in re.findall(r"\d[\d,]*", sentence))

    covered, total = counts()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = database.get_connection()
    try:
        conn.executemany(
            "INSERT INTO stock_signals (ticker, quote_type, last_updated, roe, beta, market_cap) VALUES (?, ?, ?, ?, ?, ?)",
            [("TSTCOV_HAS", "EQUITY", now, 0.2, None, None), ("TSTCOV_NONE", "EQUITY", now, None, 1.1, 5e9),
             ("TSTCOV_FUND", "ETF", now, 0.2, None, None), ("TSTCOV_OLD", "EQUITY", "2000-01-01 00:00:00", 0.2, None, None)],
        )
        conn.commit()
    finally:
        conn.close()
    assert counts() == (covered + 1, total + 2)
