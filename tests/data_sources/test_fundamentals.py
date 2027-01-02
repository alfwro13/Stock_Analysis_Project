"""The stock_signals fundamentals resolver: what a stored finviz page may fill and when, stored units, both writers' rows and their provenance."""
import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from constants import DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS, FUNDAMENTALS_MAX_AGE_DAYS, FUNDAMENTALS_SWEEP_MAX_AGE_DAYS
from data_sources import finviz, provenance
from data_sources import fundamentals as resolver
from data_sources.fundamentals import GAP_FIELDS, WHOLE_DUMP_FIELDS, resolve_fundamentals
from data_sources.types import Dataset
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from helpers.fundamentals_helpers import analyst_rating_from_mean
from quant.quant_signals import QuantEngine
from universe.universe_fundamentals_engine import _upsert_fundamentals

pytestmark = pytest.mark.restore_tables("stock_signals", "fundamentals_snapshots", "fundamentals_sweep", "data_provenance", "quant_signals", "atr_stop_history", "score_history")

US, UK, OTHER = "ZZFILL", "ZZFILL.L", "ZZFILL.DE"
NOW = None


def day(offset):
    return (NOW + timedelta(days=offset)).strftime("%Y-%m-%d")


IDENTITY = {"shortName": "Fill Co", "quoteType": "EQUITY", "currency": "USD", "financialCurrency": "USD", "sector": "Technology", "country": "United States"}
CURRENT = {**IDENTITY, "fiftyTwoWeekHigh": 200.0, "fiftyTwoWeekLow": 100.0, "marketCap": 5e9, "forwardPE": 20.0, "earningsGrowth": 0.2}
PAGE = {
    "P/E": 25.0, "Forward P/E": 21.0, "P/B": 5.0, "P/S": 4.0, "Market Cap": 6e9, "Profit Margin": 0.2, "ROE": 0.3, "Sales Q/Q": 0.1, "Current Ratio": 1.5,
    "Debt/Eq": 0.843, "Target Price": 180.0, "Dividend Est. Yield": 0.012, "Short Float": 0.04, "Inst Own": 0.7,
    "Beta": 1.4, "Recom": 1.9, "52W High": 210.0, "52W Low": 90.0,
    "ROA": 0.9, "Insider Own": 0.9, "PEG": 0.9, "P/FCF": 9.0, "AUM": 9e9, "Expense": 0.0009,
}


@pytest.fixture(autouse=True)
def _now(monkeypatch):
    monkeypatch.setitem(globals(), "NOW", datetime.now(timezone.utc))
    monkeypatch.setitem(PAGE, "Dividend Ex-Date", day(-30))


@pytest.fixture(autouse=True)
def finviz_on(monkeypatch):
    switch = {"enabled": True}
    monkeypatch.setattr(finviz, "limits", lambda: switch)
    monkeypatch.setattr(finviz, "quote_page", lambda *a, **k: pytest.fail("the writers must never fetch a finviz page"))
    return switch


@pytest.fixture(autouse=True)
def dumps(monkeypatch, tmp_path):
    """Yahoo was asked for both: an over-age dump file each."""
    monkeypatch.setattr(resolver, "FUNDAMENTALS_DIR", tmp_path)
    old = (NOW - timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS + 1)).timestamp()
    for ticker in (US, UK, OTHER):
        path = tmp_path / f"{ticker}.json"
        path.write_text(json.dumps({**CURRENT, "returnOnEquity": 0.9}))
        os.utime(path, (old, old))
    return tmp_path


def seed(ticker=US, days_ago=0, **changes):
    seen = store.utc_stamp(NOW - timedelta(days=days_ago))
    stores.save_page(ticker, finviz.SOURCE, day(-days_ago), seen, {**PAGE, **changes}, [], [], [])


def resolve(info, ticker=US):
    return resolve_fundamentals(ticker, info, info.get("quoteType"), info.get("currency"))


def filled(resolved):
    return {field: f.value for field, f in resolved.items() if f.source != "yahoo"}


class TestWhatIsFilled:
    def test_current_yahoo_figures_leave_only_the_gap_fields_to_finviz(self):
        seed()
        resolved = resolve(CURRENT)
        assert filled(resolved) == {"beta": 1.4, "ex_dividend_date": day(-30), "analyst_rating": "BUY", "short_interest": 0.04, "expense_ratio": 0.0009}
        assert resolved["roe"].value is None and resolved["trailing_pe"].value is None and resolved["debt_to_equity"].value is None

    def test_a_yahoo_value_is_never_replaced(self):
        seed()
        info = {**CURRENT, "beta": 0.9, "shortPercentOfFloat": 0.01, "recommendationKey": "hold", "exDividendDate": day(-60), "dividendYield": 1.0,
                "netExpenseRatio": 0.5}
        assert filled(resolve(info)) == {}

    @pytest.mark.parametrize("info", [IDENTITY, {}])
    def test_without_any_yahoo_figure_every_routed_field_is_filled_in_stored_units(self, info):
        seed()
        values = {field: f.value for field, f in resolve_fundamentals(US, info, "EQUITY", "USD").items() if f.source == finviz.SOURCE}
        assert values.pop("debt_to_equity") == pytest.approx(84.3)
        assert values == {
            "trailing_pe": 25.0, "forward_pe": 21.0, "price_to_book": 5.0, "price_to_sales": 4.0, "market_cap": 6e9, "profit_margin": 0.2, "roe": 0.3,
            "revenue_growth": 0.1, "current_ratio": 1.5, "target_price": 180.0, "dividend_yield": 0.012, "institutional_ownership": 0.7,
            "fifty_two_week_high": 210.0, "fifty_two_week_low": 90.0, "beta": 1.4, "ex_dividend_date": day(-30), "analyst_rating": "BUY",
            "short_interest": 0.04, "expense_ratio": 0.0009,
        }

    def test_fields_finviz_defines_differently_stay_blank(self):
        seed()
        resolved = resolve(IDENTITY)
        assert all(resolved[field].value is None and resolved[field].source == "yahoo" for field in ("peter_lynch_peg", "free_cash_flow", "operating_cash_flow"))
        assert not {"roa", "insider_ownership", "total_assets", "ytd_return"} & set(resolved)

    @pytest.mark.parametrize("statement, expected", [
        ({"free_cash_flow": 80.0, "operating_cash_flow": 100.0, "capital_expenditure": -20.0}, 80.0),
        (None, None),
    ], ids=["statement", "estimate only"])
    def test_free_cash_flow_comes_from_the_cash_flow_statement(self, statement, expected):
        info = {**CURRENT, "freeCashflow": 150.0, "operatingCashflow": 100.0}
        if statement:
            info["trailingCashFlowStatement"] = statement
        resolved = resolve(info)
        assert resolved["free_cash_flow"].value == expected
        assert resolved["operating_cash_flow"].value == 100.0

    def test_a_fund_gets_no_trailing_pe(self):
        seed()
        resolved = resolve({**IDENTITY, "quoteType": "ETF"})
        assert resolved["trailing_pe"].value is None and resolved["forward_pe"].value == 21.0

    def test_price_ratios_of_a_mixed_currency_listing_are_rebuilt_from_currency_free_ratios(self):
        seed()
        resolved = resolve({**IDENTITY, "financialCurrency": "TWD"})
        assert resolved["price_to_book"].value == pytest.approx(25.0 * 0.3)
        assert resolved["price_to_sales"].value == pytest.approx(25.0 * 0.2)

    @pytest.mark.parametrize("offset, taken", [(-365, True), (-366, False), (20, True)])
    def test_an_ex_dividend_date_over_a_year_old_is_not_taken(self, offset, taken):
        seed(**{"Dividend Ex-Date": day(offset)})
        assert resolve(CURRENT)["ex_dividend_date"].value == (day(offset) if taken else None)

    def test_a_field_the_page_lacks_stays_yahoo_blank(self):
        seed(Beta=None, Recom=None)
        resolved = resolve(CURRENT)
        assert (resolved["beta"].value, resolved["beta"].source) == (None, "yahoo")
        assert (resolved["analyst_rating"].value, resolved["analyst_rating"].source) == ("NONE", "yahoo")

    def test_a_yahoo_zero_profit_margin_is_replaced_by_the_current_finviz_page(self):
        seed()
        resolved = resolve({**CURRENT, "profitMargins": 0})
        assert resolved["profit_margin"].value == 0.2 and resolved["profit_margin"].source == finviz.SOURCE

    def test_a_non_zero_yahoo_profit_margin_is_left_alone(self):
        seed()
        resolved = resolve({**CURRENT, "profitMargins": 0.1})
        assert resolved["profit_margin"].value == 0.1 and resolved["profit_margin"].source == "yahoo"

    def test_a_yahoo_zero_profit_margin_stays_without_a_stored_page(self):
        resolved = resolve({**CURRENT, "profitMargins": 0})
        assert resolved["profit_margin"].value == 0 and resolved["profit_margin"].source == "yahoo"

    def test_a_yahoo_zero_profit_margin_stays_when_finviz_is_off_or_the_page_stale(self, finviz_on):
        seed(days_ago=DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS + 5)
        assert resolve({**CURRENT, "profitMargins": 0})["profit_margin"].value == 0
        seed()
        finviz_on["enabled"] = False
        assert resolve({**CURRENT, "profitMargins": 0})["profit_margin"].value == 0

    def test_a_uk_yahoo_zero_profit_margin_stays(self):
        seed(UK)
        resolved = resolve({**CURRENT, "profitMargins": 0}, UK)
        assert resolved["profit_margin"].value == 0 and resolved["profit_margin"].source == "yahoo"


class TestWhenFinvizIsUsed:
    def test_switched_off_fills_nothing(self, finviz_on):
        seed()
        finviz_on["enabled"] = False
        assert filled(resolve(IDENTITY)) == {}

    def test_a_stale_page_fills_nothing(self):
        seed(days_ago=DATA_SOURCE_FINVIZ_PAGE_MAX_AGE_DAYS + 1)
        assert filled(resolve(IDENTITY)) == {}

    def test_no_page_fills_nothing(self):
        assert filled(resolve(IDENTITY)) == {}

    @pytest.mark.parametrize("ticker", [UK, OTHER])
    def test_only_us_tickers_are_filled(self, ticker):
        seed(ticker)
        assert filled(resolve(IDENTITY, ticker)) == {}

    def test_the_fetch_time_is_the_page_time(self):
        seed(days_ago=2)
        assert resolve(CURRENT)["beta"].fetched_at == pytest.approx((NOW - timedelta(days=2)).timestamp(), abs=1)


def sweep(ticker=US, days_ago=0, yahoo=None, statement=None, **changes):
    swept_on, stamp = (NOW - timedelta(days=days_ago)).date().isoformat(), store.utc_stamp(NOW - timedelta(days=days_ago))
    stores.save_sweep_rows([(ticker, swept_on, stamp, {**PAGE, "Price": 150.0, "Sector": "Technology", **changes}, yahoo, stamp if yahoo else None)])
    if statement:
        stores.save_sweep_statement(ticker, swept_on, statement)


class TestTheWeeklyRow:
    def test_it_stands_in_for_an_over_age_dump(self):
        sweep(days_ago=3)
        resolved = resolve(IDENTITY)
        assert (resolved["roe"].value, resolved["roe"].source) == (0.3, finviz.SOURCE)
        assert resolved["roe"].fetched_at == pytest.approx((NOW - timedelta(days=3)).timestamp(), abs=1)

    def test_a_current_yahoo_dump_takes_nothing_from_it(self):
        sweep()
        assert filled(resolve({**CURRENT, "profitMargins": 0})) == {}

    def test_a_stock_yahoo_was_never_asked_for_stays_blank(self, dumps):
        (dumps / f"{US}.json").unlink()
        sweep()
        assert filled(resolve(IDENTITY)) == {}
        seed()
        assert not set(filled(resolve(IDENTITY))) & set(WHOLE_DUMP_FIELDS)
        assert not resolver.replacement_ready(US)

    def test_a_new_watchlist_stock_without_a_dump_is_filled_from_its_page(self, dumps, monkeypatch):
        (dumps / f"{US}.json").unlink()
        monkeypatch.setattr(resolver, "get_portfolio_watchlist_tickers", lambda: [US])
        seed()
        assert resolve(IDENTITY)["roe"].value == 0.3

    @pytest.mark.parametrize("age, used", [(FUNDAMENTALS_SWEEP_MAX_AGE_DAYS, True), (FUNDAMENTALS_SWEEP_MAX_AGE_DAYS + 1, False)])
    def test_an_old_row_is_not_used(self, age, used):
        sweep(days_ago=age)
        assert resolver.replacement_ready(US) is used
        assert (resolve(IDENTITY)["roe"].value is not None) is used

    def test_switched_off_it_is_not_used(self, finviz_on):
        sweep()
        finviz_on["enabled"] = False
        assert filled(resolve(IDENTITY)) == {}

    def test_the_newer_quote_page_is_preferred_and_recalculated_too(self):
        ends = [day(-60), day(-150), day(-240), day(-335), day(-425)]
        sweep(ROE=0.5, statement={
            "income": [{"period_end": e, "bank_revenue": None, "total_revenue": None, "net_income": None, "consolidated_net_income": 1e9, "eps_diluted": None} for e in ends],
            "balance": [{"period_end": e, "short_term_debt": 1e9, "long_term_debt": 4e9, "total_equity": 1e10, "minority_interest": 0.0} for e in ends]})
        seed()
        resolved = resolve(IDENTITY)
        assert resolved["roe"].value == pytest.approx(0.4) and resolved["debt_to_equity"].value == pytest.approx(50.0)
        assert resolved["trailing_pe"].value == 25.0


class TestUnits:
    def test_yahoo_net_expense_ratio_is_stored_as_a_fraction(self):
        assert resolve({**CURRENT, "quoteType": "ETF", "netExpenseRatio": 0.08})["expense_ratio"].value == pytest.approx(0.0008)

    @pytest.mark.parametrize("mean, rating", [(1.0, "STRONG_BUY"), (1.5, "STRONG_BUY"), (1.51, "BUY"), (2.5, "BUY"), (3.5, "HOLD"), (4.5, "UNDERPERFORM"),
                                              (4.51, "SELL"), (None, None), (0.0, None), (6.0, None)])
    def test_the_rating_follows_yahoos_bands(self, mean, rating):
        assert analyst_rating_from_mean(mean) == rating


class TestWriters:
    COLUMNS = GAP_FIELDS + WHOLE_DUMP_FIELDS + ("free_cash_flow", "operating_cash_flow", "peter_lynch_peg", "currency", "quote_type", "company_name", "sector", "country")

    def _quant(self, info):
        close = pd.Series(range(260), index=pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=260)) * 0.1 + 100.0
        frame = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1_000_000.0})
        engine = QuantEngine()
        try:
            with patch.object(engine, "load_parquet", return_value=frame), patch.object(engine, "load_fundamentals", return_value=info):
                engine.analyze_ticker(US)
        finally:
            engine.close()

    def _stored(self):
        conn = get_connection()
        try:
            row = conn.execute(f"SELECT {', '.join(self.COLUMNS)} FROM stock_signals WHERE ticker = ?", (US,)).fetchone()
        finally:
            conn.close()
        return dict(row), store.provenance_sources(Dataset.INFO.value, US)

    @pytest.mark.parametrize("info", [CURRENT, IDENTITY, {**CURRENT, "quoteType": "ETF", "netExpenseRatio": 0.08, "trailingPE": 22.0}])
    def test_both_writers_store_the_same_row_and_sources_in_any_order(self, info):
        seed()
        self._quant(info)
        first = self._stored()
        assert first[1]["beta"] == "finviz" and first[0]["beta"] == 1.4
        _upsert_fundamentals(US, info)
        assert self._stored() == first
        self._quant(info)
        assert self._stored() == first

    def test_no_provenance_rows_when_every_value_is_yahoos(self):
        _upsert_fundamentals(US, CURRENT)
        self._quant(CURRENT)
        assert self._stored()[1] == {}

    def test_a_returning_yahoo_value_removes_the_source_record(self):
        seed()
        _upsert_fundamentals(US, CURRENT)
        assert provenance.lookup(Dataset.INFO, US, ["beta"]) == {"beta": "finviz"}
        _upsert_fundamentals(US, {**CURRENT, "beta": 0.9})
        row, sources = self._stored()
        assert row["beta"] == 0.9 and "beta" not in sources and sources["short_interest"] == "finviz"

    def test_switching_finviz_off_clears_filled_values_and_sources(self, finviz_on):
        seed()
        _upsert_fundamentals(US, CURRENT)
        finviz_on["enabled"] = False
        _upsert_fundamentals(US, CURRENT)
        row, sources = self._stored()
        assert row["beta"] is None and row["analyst_rating"] == "NONE" and sources == {}


class TestFiftyTwoWeekRange:
    def _resolve(self, tmp_path, low, high, days=400, age=0):
        index = pd.bdate_range(end=datetime.now(timezone.utc).date() - timedelta(days=age), periods=days)
        pd.DataFrame({"Low": 16.4, "High": 21.0}, index=index).to_parquet(tmp_path / "LCJP.L.parquet")
        with patch("data_sources.fundamentals.HISTORICAL_DIR", tmp_path):
            found = resolve_fundamentals("LCJP.L", {**CURRENT, "fiftyTwoWeekLow": low, "fiftyTwoWeekHigh": high}, "ETF", "GBP")
        return found["fifty_two_week_low"].value, found["fifty_two_week_high"].value

    def test_a_figure_far_outside_the_cleaned_bars_is_replaced(self, tmp_path):
        assert self._resolve(tmp_path, 0.16, 3962.37) == (16.4, 21.0)

    def test_yahoos_own_figures_are_kept_when_they_are_close(self, tmp_path):
        assert self._resolve(tmp_path, 16.5, 21.6) == (16.5, 21.6)

    def test_a_range_narrower_than_the_bars_is_yahoos(self, tmp_path):
        assert self._resolve(tmp_path, 19.0, 20.0) == (19.0, 20.0)

    @pytest.mark.parametrize("low, high", [(100.0, 200.0), (1.0, 2.0), (19.0, 10.0)])
    def test_a_low_above_the_high_is_never_stored(self, tmp_path, low, high):
        assert self._resolve(tmp_path, low, high) == (16.4, 21.0)

    @pytest.mark.parametrize("bars", [{"days": 60}, {"age": 30}])
    def test_a_short_or_old_history_cannot_overrule_yahoo(self, tmp_path, bars):
        assert self._resolve(tmp_path, 16.5, 3962.37, **bars) == (16.5, 3962.37)

    def test_a_zero_is_a_missing_figure(self, tmp_path):
        assert self._resolve(tmp_path, 0.0, 21.0) == (None, 21.0)
