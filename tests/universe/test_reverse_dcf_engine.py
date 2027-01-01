"""Reverse DCF engine: per-ticker evaluation, the batch writer and the readers."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from helpers import fundamentals_helpers as fh
from constants import FUNDAMENTALS_MAX_AGE_DAYS
from data_sources.types import Fetched
from db.database import get_connection
from helpers.portfolio_service import currency_factor
from universe import reverse_dcf_engine as eng

pytestmark = [pytest.mark.restore_tables("reverse_dcf"), pytest.mark.usefixtures("offline_yahoo")]

RATE = 0.04
BETA = 1.0
DISCOUNT = fh.reverse_dcf_discount_rate(RATE, BETA)
TERMINAL = fh.REVERSE_DCF_TERMINAL_GROWTH


def _rate(_currency):
    return RATE, "config"


def _same_fx(_quote, _financial):
    return 1.0


def _statement(fcf):
    return {"fetched_at": "2026-06-30 00:00:00", "quarter": None, "as_of": "2026-06-30",
            "free_cash_flow": fcf, "operating_cash_flow": 150.0, "capital_expenditure": -50.0, "stock_compensation": None}


def _info(fcf=100.0, **overrides):
    info = {
        "quoteType": "EQUITY", "sector": "Technology", "industry": "Software", "currency": "USD",
        "financialCurrency": "USD", "beta": BETA, fh.TRAILING_CASH_FLOW_KEY: _statement(fcf), "totalRevenue": 1000.0,
        "totalDebt": 300.0, "totalCash": 100.0,
        "marketCap": fh.reverse_dcf_value(100.0, 0.07, DISCOUNT, TERMINAL),
    }
    info.update(overrides)
    return info


def _history(fcf=(), revenue=(), margins=()):
    return {"fcf": list(fcf), "revenue": list(revenue), "margins": list(margins)}


def _evaluate(info, history=None, fx=_same_fx, sector_margin=None):
    return eng.evaluate(info, history or _history(), _rate, fx, sector_margin)


class TestEvaluateOk:
    def test_implied_growth_recovered_and_row_filled(self):
        row = _evaluate(_info())
        assert row["status"] == eng.STATUS_OK
        assert row["implied_fcf_cagr"] == pytest.approx(0.07, abs=1e-4)
        assert row["fcf_base"] == 100.0 and row["fcf_base_type"] == "ttm"
        assert row["discount_rate"] == pytest.approx(DISCOUNT)
        assert row["terminal_growth"] == TERMINAL
        assert row["current_margin"] == pytest.approx(0.1)
        assert row["enterprise_value"] == pytest.approx(row["market_cap"] + 200.0)
        assert row["currency"] == "USD" and row["beta"] == BETA
        assert row["revenue_status"] == eng.STATUS_NOT_NEEDED
        assert row["verdict"] == fh.expectation_verdict(row["implied_fcf_cagr"], None)

    def test_enterprise_value_none_without_debt_or_cash(self):
        assert _evaluate(_info(totalDebt=None))["enterprise_value"] is None

    def test_out_of_range(self):
        row = _evaluate(_info(marketCap=1e15))
        assert row["status"] == eng.STATUS_OUT_OF_RANGE
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_OUT_OF_RANGE]


class TestAnchor:
    def test_fcf_cagr_preferred(self):
        row = _evaluate(_info(), _history(fcf=[80, 90, 100], revenue=[800, 1000, 1200]))
        assert row["anchor_type"] == eng.ANCHOR_FCF
        assert row["historical_cagr"] == pytest.approx(fh.statement_cagr([80, 90, 100]))
        assert row["expectation_gap"] == pytest.approx(row["implied_fcf_cagr"] - row["historical_cagr"])

    def test_revenue_cagr_when_fcf_history_unusable(self):
        row = _evaluate(_info(), _history(fcf=[-5, 90, 100], revenue=[800, 1000, 1200]))
        assert row["anchor_type"] == eng.ANCHOR_REVENUE
        assert row["historical_cagr"] == pytest.approx(fh.statement_cagr([800, 1000, 1200]))

    def test_no_anchor_means_no_gap(self):
        row = _evaluate(_info(), _history(fcf=[100, 110], revenue=[1000]))
        assert row["anchor_type"] is None and row["historical_cagr"] is None
        assert row["expectation_gap"] is None
        assert row["status"] == eng.STATUS_OK and row["verdict"] is not None


class TestNotApplicable:
    @pytest.mark.parametrize("override", [
        {"quoteType": "ETF"},
        {"quoteType": None},
        {"sector": "Financial Services"},
        {"sector": " real estate "},
        {"industry": "REIT - Industrial"},
    ])
    def test_excluded(self, override):
        row = _evaluate(_info(**override))
        assert row["status"] == eng.STATUS_NOT_APPLICABLE
        assert row["revenue_status"] == eng.STATUS_NOT_APPLICABLE
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_NOT_APPLICABLE]
        assert row["currency"] == "USD"


class TestInsufficientData:
    @pytest.mark.parametrize("override", [{"beta": None}, {"marketCap": None}, {"marketCap": 0}])
    def test_missing_input(self, override):
        row = _evaluate(_info(**override))
        assert row["status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None

    def test_missing_fcf_without_statements(self):
        row = _evaluate(_info(fcf=None))
        assert row["status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_fcf_cagr"] is None


class TestNoTrailingFigure:
    HISTORY = _history(fcf=[60, 70, 80], revenue=[1000, 1000, 1000], margins=[0.06, 0.07, 0.08])

    @pytest.mark.parametrize("info", [
        _info(fcf=None),
        _info(fcf=None, freeCashflow=100.0),
        {k: v for k, v in _info(freeCashflow=100.0).items() if k != fh.TRAILING_CASH_FLOW_KEY},
    ], ids=["statement without a figure", "estimate ignored", "no statement"])
    def test_the_three_year_base_replaces_it(self, info):
        row = _evaluate(info, self.HISTORY)
        assert row["status"] == eng.STATUS_OK
        assert (row["fcf_base"], row["fcf_base_type"]) == (pytest.approx(70.0), "normalised_3y")
        assert row["current_margin"] == pytest.approx(0.08)

    def test_a_statement_figure_is_kept_as_the_base(self):
        row = _evaluate(_info(), self.HISTORY)
        assert (row["fcf_base"], row["fcf_base_type"]) == (100.0, "ttm")

    @pytest.mark.parametrize("history", [_history(), _history(margins=[0.05, 0.06]), _history(margins=[-0.2, -0.1, 0.05])])
    def test_without_a_three_year_base_there_is_no_verdict(self, history):
        row = _evaluate(_info(fcf=None), history, sector_margin=0.1)
        assert row["status"] == eng.STATUS_INSUFFICIENT
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_INSUFFICIENT]
        assert row["verdict"] is None and row["fcf_base"] is None

    def test_negative_annual_margins_make_it_a_negative_cash_flow_company(self):
        row = _evaluate(_info(fcf=None), _history(margins=[-0.3, -0.2, -0.1]), sector_margin=0.1)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_NEGATIVE_FCF]
        assert row["current_margin"] == pytest.approx(-0.1)

    def test_a_negative_trailing_figure_is_kept(self):
        row = _evaluate(_info(fcf=-30.0), sector_margin=0.1)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF and row["current_margin"] == pytest.approx(-0.03)

    def test_it_is_left_out_of_the_sector_median(self):
        infos = {f"ZZM{i}": _info() for i in range(5)}
        infos["ZZMNONE"] = _info(fcf=None, freeCashflow=900.0)
        assert eng.sector_target_margins(infos) == {"Technology": pytest.approx(0.1)}
        del infos["ZZM0"]
        assert eng.sector_target_margins(infos) == {}


class TestStatementsRefresh:
    BAD = {"fcf": None}

    def _run(self, infos, stored=(), fresh=(), nightly=(), fetch=None, trips=None, blacklist=(), mismatched=(), scored=None):
        from universe import forensic_engine
        calls = []

        def _fetch(ticker, _now):
            calls.append(ticker)
            return fetch(ticker) if fetch else True

        with patch("data_engine.DataEngine") as engine, \
             patch.object(forensic_engine, "has_yahoo_statements", side_effect=lambda t: t in stored), \
             patch.object(forensic_engine, "statements_are_fresh", side_effect=lambda t, _n: t in fresh), \
             patch.object(forensic_engine, "fetch_statements", side_effect=_fetch), \
             patch.object(forensic_engine, "statements_mismatched", side_effect=lambda t: t in mismatched), \
             patch.object(forensic_engine, "score_ticker", side_effect=lambda t, _ts: scored.append(t) if scored is not None else None), \
             patch("universe.profile_engine.load_blacklist", return_value=set(blacklist)), \
             patch.object(eng, "yahoo_rate_limit_trips", side_effect=trips or (lambda: 0)), \
             patch.object(eng.time, "sleep"):
            engine.return_value.get_all_tickers.return_value = list(nightly)
            eng._refresh_statements(infos)
        return calls

    def test_a_nightly_ticker_with_mismatched_statements_is_fetched_and_scored_again(self):
        scored = []
        infos = {"ZZHELD": _info(), "ZZHELDOK": _info(), "ZZOLD": _info()}
        calls = self._run(infos, stored=tuple(infos), nightly=("ZZHELD", "ZZHELDOK"), mismatched=("ZZHELD",), scored=scored)
        assert calls == ["ZZHELD", "ZZOLD"] and scored == ["ZZHELD"]

    def test_only_due_tickers_are_fetched(self):
        bad = _info(**self.BAD)
        infos = {
            "ZZNEW": bad, "ZZFRESH": bad, "ZZOLD": _info(), "ZZFINE": _info(), "ZZHELD": bad, "ZZHELDNEW": bad,
            "ZZBANK": _info(sector="Financial Services", **self.BAD), "ZZBLACK": bad,
        }
        calls = self._run(infos, stored=("ZZFRESH", "ZZOLD", "ZZHELD"), fresh=("ZZFRESH",),
                          nightly=("ZZHELD", "ZZHELDNEW"), blacklist=("ZZBLACK",))
        assert calls == ["ZZHELDNEW", "ZZNEW", "ZZOLD"]

    def test_only_a_statement_without_a_figure_asks_for_the_annual_ones(self):
        no_statement = {k: v for k, v in _info().items() if k != fh.TRAILING_CASH_FLOW_KEY}
        assert self._run({"ZZNOBLOCK": no_statement, "ZZNOFIGURE": _info(fcf=None)}) == ["ZZNOFIGURE"]

    def test_the_nightly_set_is_fetched_first(self):
        bad = _info(**self.BAD)
        assert self._run({"ZZA": bad, "ZZB": bad}, nightly=("ZZB",)) == ["ZZB", "ZZA"]

    def test_a_failing_ticker_does_not_stop_the_rest(self):
        def fetch(ticker):
            if ticker == "ZZA":
                raise OSError("disk")
            return True
        bad = _info(**self.BAD)
        assert self._run({"ZZA": bad, "ZZB": bad}, fetch=fetch) == ["ZZA", "ZZB"]

    def test_it_stops_at_a_rate_limit(self):
        bad = _info(**self.BAD)
        assert self._run({"ZZA": bad, "ZZB": bad}, trips=iter([0, 1]).__next__) == ["ZZA"]


class TestCurrency:
    def test_gbp_pence_quote_with_gbp_financials_keeps_market_cap(self):
        calls = []

        def fx(quote, financial):
            calls.append((quote, financial))
            return currency_factor(quote, financial)

        info = _info(currency="GBp", financialCurrency="GBP")
        row = _evaluate(info, fx=fx)
        assert calls == [("GBP", "GBP")]
        assert row["market_cap"] == info["marketCap"]
        assert row["currency"] == "GBP" and row["status"] == eng.STATUS_OK

    def test_gbp_quote_with_usd_financials_is_converted(self):
        rates = {"GBP": 1.0, "USD": 0.8}
        info = _info(currency="GBp", financialCurrency="USD", marketCap=1000.0)
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect=rates.get):
            row = _evaluate(info, fx=currency_factor)
        assert row["market_cap"] == pytest.approx(1250.0)
        assert row["currency"] == "USD"

    def test_currency_factor_none_when_a_rate_is_missing(self):
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect={"GBP": 1.0}.get):
            assert currency_factor("GBP", "USD") is None
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect={"GBP": 1.0, "USD": 0}.get):
            assert currency_factor("GBP", "USD") is None

    def test_currency_factor_same_bucket_needs_no_rate(self):
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect=AssertionError):
            assert currency_factor("USD", "USD") == 1.0

    def test_fx_unavailable(self):
        row = _evaluate(_info(currency="GBp", financialCurrency="USD"), fx=lambda q, f: None)
        assert row["status"] == eng.STATUS_FX_UNAVAILABLE
        assert row["revenue_status"] == eng.STATUS_FX_UNAVAILABLE
        assert row["market_cap"] is None
        assert row["implied_fcf_cagr"] is None and row["implied_revenue_cagr"] is None
        assert row["verdict"] is None


class TestNegativeFcf:
    def test_normalised_base_from_statements(self):
        history = _history(margins=[0.05, 0.08, 0.10])
        row = _evaluate(_info(fcf=-30.0, marketCap=fh.reverse_dcf_value(80.0, 0.05, DISCOUNT, TERMINAL)), history)
        assert row["status"] == eng.STATUS_OK
        assert row["fcf_base_type"] == "normalised_3y"
        assert row["fcf_base"] == pytest.approx(80.0)
        assert row["implied_fcf_cagr"] == pytest.approx(0.05, abs=1e-4)

    def test_normalised_base_uses_statement_revenue_not_inflated_info_revenue(self):
        history = _history(
            fcf=[6.42, 7.34, 3.85], revenue=[78.6, 82.7, 85.5], margins=[6.42 / 78.6, 7.34 / 82.7, 3.85 / 85.5]
        )
        info = _info(fcf=-1.0, totalRevenue=124.5, marketCap=1000.0)
        row = _evaluate(info, history)
        assert row["fcf_base_type"] == "normalised_3y"
        assert row["fcf_base"] == pytest.approx(6.42 / 78.6 * 85.5)

    def test_normalised_base_falls_back_to_info_revenue_without_statement_revenue(self):
        history = _history(margins=[0.05, 0.08, 0.10])
        row = _evaluate(_info(fcf=-30.0, totalRevenue=500.0), history)
        assert row["fcf_base"] == pytest.approx(40.0)

    def test_non_positive_statement_revenue_falls_back_to_info_revenue(self):
        history = _history(revenue=[100.0, 90.0, 0.0], margins=[0.05, 0.08, 0.10])
        row = _evaluate(_info(fcf=-30.0, totalRevenue=500.0), history)
        assert row["fcf_base"] == pytest.approx(40.0)

    def test_negative_fcf_falls_back_to_revenue_with_own_best_margin(self):
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.02, 0.10, DISCOUNT, TERMINAL)
        history = _history(margins=[-0.10, -0.05, 0.02])
        row = _evaluate(_info(fcf=-30.0, marketCap=market_cap), history, sector_margin=0.09)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_NEGATIVE_FCF]
        assert row["target_margin"] == 0.02 and row["target_margin_source"] == eng.TARGET_OWN
        assert row["revenue_status"] == eng.STATUS_OK
        assert row["implied_revenue_cagr"] == pytest.approx(0.10, abs=1e-4)
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None and row["fcf_base"] is None

    def test_negative_fcf_without_statements_uses_sector_median(self):
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.06, 0.12, DISCOUNT, TERMINAL)
        row = _evaluate(_info(fcf=-30.0, marketCap=market_cap), sector_margin=0.06)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["target_margin"] == 0.06 and row["target_margin_source"] == eng.TARGET_SECTOR
        assert row["implied_revenue_cagr"] == pytest.approx(0.12, abs=1e-4)

    def test_negative_fcf_without_any_target_margin(self):
        row = _evaluate(_info(fcf=-30.0))
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["target_margin"] is None and row["target_margin_source"] is None
        assert row["revenue_status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_revenue_cagr"] is None

    def test_revenue_out_of_range(self):
        row = _evaluate(_info(fcf=-30.0, marketCap=1e15), sector_margin=0.06)
        assert row["revenue_status"] == eng.STATUS_OUT_OF_RANGE
        assert row["implied_revenue_cagr"] is None


class TestSectorTargetMargins:
    def _peers(self, n, sector="Technology", margin=0.1):
        return {f"ZZP{i}": _info(sector=sector, fcf=margin * 1000 * (1 + i / 100), totalRevenue=1000.0) for i in range(n)}

    def test_median_with_enough_peers(self):
        margins = eng.sector_target_margins(self._peers(5))
        assert margins["Technology"] == pytest.approx(0.102)

    def test_too_few_peers_omitted(self):
        assert eng.sector_target_margins(self._peers(4)) == {}

    def test_excluded_and_non_positive_ignored(self):
        infos = self._peers(4)
        infos["ETF"] = _info(quoteType="ETF")
        infos["NEG"] = _info(fcf=-1.0)
        infos["REIT"] = _info(industry="REIT - Retail")
        assert eng.sector_target_margins(infos) == {}


class TestLoadStatementHistory:
    def test_reads_sorted_series_and_margins(self, tmp_path):
        data = {
            "cashflow": {
                "2023-12-31 00:00:00": {"Free Cash Flow": 30.0},
                "2021-12-31 00:00:00": {"Free Cash Flow": 10.0},
                "2022-12-31 00:00:00": {"Free Cash Flow": None},
            },
            "financials": {
                "2021-12-31 00:00:00": {"Total Revenue": 100.0},
                "2022-12-31 00:00:00": {"Total Revenue": 150.0},
                "2023-12-31 00:00:00": {"Total Revenue": 200.0},
            },
            "balance_sheet": {},
        }
        (tmp_path / "ZZHIST.json").write_text(json.dumps(data))
        with patch("universe.forensic_engine.FORENSIC_DIR", tmp_path):
            history = eng._history(*eng._yahoo_series("ZZHIST", "Technology"))
        assert history["fcf"] == [10.0, 30.0]
        assert history["revenue"] == [100.0, 150.0, 200.0]
        assert history["margins"] == pytest.approx([0.1, 0.15])

    def test_revenue_comes_from_a_file_without_total_revenue(self, tmp_path):
        data = {
            "cashflow": {"2022-12-31": {"Free Cash Flow": 10.0}, "2023-12-31": {"Free Cash Flow": 30.0}},
            "financials": {
                "2022-12-31": {"Gross Profit": 40.0, "Cost Of Revenue": 60.0},
                "2023-12-31": {"Operating Revenue": 200.0},
            },
            "balance_sheet": {},
        }
        (tmp_path / "ZZHISTREV.json").write_text(json.dumps(data))
        with patch("universe.forensic_engine.FORENSIC_DIR", tmp_path):
            history = eng._history(*eng._yahoo_series("ZZHISTREV", "Technology"))
        assert history["revenue"] == [100.0, 200.0]
        assert history["margins"] == pytest.approx([0.1, 0.15])

    def test_missing_file_gives_empty_lists(self, tmp_path):
        with patch("universe.forensic_engine.FORENSIC_DIR", tmp_path):
            assert eng._history(*eng._yahoo_series("ZZNONE", "Technology")) == _history()


class TestRiskFreeRate:
    def _close(self, value, days_old):
        index = pd.DatetimeIndex([datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_old)])
        return pd.Series([value], index=index)

    @pytest.mark.parametrize("currency,series", [("GBP", "UK_GILT_BASELINE"), ("GBp", "UK_GILT_BASELINE"), ("USD", "TNX_BASELINE")])
    def test_recent_series_percent_to_fraction(self, currency, series):
        with patch("helpers.price_history_helpers.load_daily_close", return_value=self._close(4.25, 2)) as loader:
            assert eng.risk_free_rate(currency) == (pytest.approx(0.0425), series)
        assert loader.call_args.args[0] == series

    def test_stale_series_falls_back_to_config(self):
        with patch("helpers.price_history_helpers.load_daily_close", return_value=self._close(4.25, 11)), \
             patch.object(eng, "load_config", return_value={"RISK_FREE_RATE": 0.031}):
            assert eng.risk_free_rate("USD") == (0.031, "config")

    def test_missing_series_falls_back_to_config(self):
        with patch("helpers.price_history_helpers.load_daily_close", return_value=None), \
             patch.object(eng, "load_config", return_value={"RISK_FREE_RATE": 0.031}):
            assert eng.risk_free_rate("GBP") == (0.031, "config")

    @pytest.mark.parametrize("currency,series", [("GBP", "UK10Y"), ("USD", "US10Y")])
    @pytest.mark.parametrize("stored", [None, 11])
    def test_a_stale_or_missing_series_takes_the_lsedata_close(self, currency, series, stored):
        found = Fetched(value=4.1, source="lsedata", fetched_at=1.0)
        with patch("helpers.price_history_helpers.load_daily_close", return_value=None if stored is None else self._close(4.25, stored)), \
             patch.object(eng.yields, "latest", return_value=found) as latest:
            assert eng.risk_free_rate(currency) == (pytest.approx(0.041), f"lsedata_{series}")
        assert latest.call_args.args[0] == series

    def test_a_fresh_series_never_asks_lsedata(self):
        with patch("helpers.price_history_helpers.load_daily_close", return_value=self._close(4.25, 2)), \
             patch.object(eng.yields, "latest", side_effect=AssertionError):
            assert eng.risk_free_rate("GBP") == (pytest.approx(0.0425), "UK_GILT_BASELINE")

    def test_without_an_lsedata_close_the_config_rate_is_used(self):
        with patch("helpers.price_history_helpers.load_daily_close", return_value=None), \
             patch.object(eng.yields, "latest", return_value=None), \
             patch.object(eng, "load_config", return_value={"RISK_FREE_RATE": 0.031}):
            assert eng.risk_free_rate("USD") == (0.031, "config")

    @pytest.mark.parametrize("currency", ["EUR", None])
    def test_other_currencies_use_config_without_loading(self, currency):
        with patch("helpers.price_history_helpers.load_daily_close", side_effect=AssertionError), \
             patch.object(eng, "load_config", return_value={"RISK_FREE_RATE": 0.031}):
            assert eng.risk_free_rate(currency) == (0.031, "config")


def _write_dump(directory, ticker, info, age_days=0):
    path = directory / f"{ticker}.json"
    path.write_text(json.dumps(info))
    if age_days:
        old = time.time() - age_days * 86400
        os.utime(path, (old, old))
    return path


def _stored(ticker):
    return eng.get_reverse_dcf_values([ticker]).get(ticker)


def _seed_row(ticker, status="ok", computed_at="2020-01-01 00:00:00"):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status) VALUES (?, ?, ?)", (ticker, computed_at, status))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    fundamentals, forensic = tmp_path / "fundamentals", tmp_path / "forensic"
    fundamentals.mkdir()
    forensic.mkdir()
    monkeypatch.setattr(eng, "FUNDAMENTALS_DIR", fundamentals)
    monkeypatch.setattr("universe.forensic_engine.FORENSIC_DIR", forensic)
    monkeypatch.setattr("config.FUNDAMENTALS_DIR", fundamentals)
    monkeypatch.setattr(eng, "risk_free_rate", _rate)
    return fundamentals, forensic


class TestRunReverseDcf:
    def test_writes_ok_and_not_applicable_rows(self, dirs):
        fundamentals, forensic = dirs
        _write_dump(fundamentals, "ZZDCFA", _info())
        _write_dump(fundamentals, "ZZDCFB", _info(quoteType="ETF"))
        forensic_data = {
            "cashflow": {f"{y}-12-31 00:00:00": {"Free Cash Flow": v} for y, v in ((2021, 80.0), (2022, 90.0), (2023, 100.0))},
            "financials": {f"{y}-12-31 00:00:00": {"Total Revenue": v} for y, v in ((2021, 800.0), (2022, 900.0), (2023, 1000.0))},
        }
        (forensic / "ZZDCFA.json").write_text(json.dumps(forensic_data))
        summary = eng.run_reverse_dcf(["ZZDCFA", "ZZDCFB", "ZZDCFMISSING"])
        assert summary == {"written": 2, "stale": 0, "ok": 1}
        a, b = _stored("ZZDCFA"), _stored("ZZDCFB")
        assert a["status"] == "ok" and a["anchor_type"] == eng.ANCHOR_FCF
        assert a["implied_fcf_cagr"] == pytest.approx(0.07, abs=1e-4)
        assert b["status"] == "not_applicable" and b["implied_fcf_cagr"] is None
        assert _stored("ZZDCFMISSING") is None

    def test_a_dump_whose_statement_was_never_fetched_leaves_its_stored_row_untouched(self, dirs):
        fundamentals, _ = dirs
        info = _info()
        del info[fh.TRAILING_CASH_FLOW_KEY]
        _write_dump(fundamentals, "ZZDCFNOSTMT", info)
        _seed_row("ZZDCFNOSTMT", status="sentinel")
        with patch.object(eng, "_scope", return_value=["ZZDCFNOSTMT"]):
            summary = eng.run_reverse_dcf()
        assert (summary["stale"], summary["written"], _stored("ZZDCFNOSTMT")["status"]) == (1, 0, "sentinel")

    def test_stale_dump_leaves_stored_row_untouched_and_is_not_pruned(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFSTALE", _info(), age_days=FUNDAMENTALS_MAX_AGE_DAYS + 5)
        _seed_row("ZZDCFSTALE", status="sentinel")
        with patch.object(eng, "_scope", return_value=["ZZDCFSTALE"]):
            summary = eng.run_reverse_dcf()
        assert summary["stale"] == 1 and summary["written"] == 0
        row = _stored("ZZDCFSTALE")
        assert row["status"] == "sentinel" and row["computed_at"] == "2020-01-01 00:00:00"

    def test_the_full_run_uses_statements_it_has_just_fetched(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFBADFCF", _info(fcf=None))
        fetched = []
        series = ({"2023-12-31": 60.0, "2024-12-31": 70.0, "2025-12-31": 80.0}, {f"{y}-12-31": 1000.0 for y in (2023, 2024, 2025)})
        with patch.object(eng, "_scope", return_value=["ZZDCFBADFCF"]), \
             patch.object(eng, "_refresh_statements", side_effect=lambda infos: fetched.extend(infos)), \
             patch.object(eng, "_yahoo_series", side_effect=lambda t, sector: series if fetched else ({}, {})):
            eng.run_reverse_dcf()
        assert fetched == ["ZZDCFBADFCF"]
        assert _stored("ZZDCFBADFCF")["fcf_base_type"] == "normalised_3y"

    def test_a_single_ticker_run_fetches_nothing(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFONE", _info(fcf=None))
        with patch.object(eng, "_refresh_statements") as refresh, patch.object(eng, "_scope", return_value=["ZZDCFONE"]):
            eng.run_reverse_dcf(["ZZDCFONE"])
        refresh.assert_not_called()

    def test_explicit_tickers_do_not_prune(self, dirs):
        _seed_row("ZZDCFOUT")
        eng.run_reverse_dcf(["ZZDCFNODUMP"])
        assert _stored("ZZDCFOUT") is not None

    def test_out_of_scope_row_is_pruned_when_tickers_is_none(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFIN", _info())
        _seed_row("ZZDCFOUT")
        with patch.object(eng, "_scope", return_value=["ZZDCFIN"]):
            eng.run_reverse_dcf()
        assert _stored("ZZDCFOUT") is None
        assert _stored("ZZDCFIN")["status"] == "ok"

    def test_one_failing_ticker_does_not_stop_the_rest(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFBAD", _info())
        _write_dump(fundamentals, "ZZDCFGOOD", _info())
        real = eng.evaluate

        def flaky(info, *args, **kwargs):
            if flaky.calls == 0:
                flaky.calls += 1
                raise ValueError("boom")
            return real(info, *args, **kwargs)

        flaky.calls = 0
        with patch.object(eng, "evaluate", side_effect=flaky):
            summary = eng.run_reverse_dcf(["ZZDCFBAD", "ZZDCFGOOD"])
        assert summary["written"] == 1

    def test_sector_median_reaches_a_negative_fcf_ticker(self, dirs):
        fundamentals, _ = dirs
        for i in range(5):
            _write_dump(fundamentals, f"ZZDCFP{i}", _info(fcf=100.0 + i, marketCap=5000.0))
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.102, 0.10, DISCOUNT, TERMINAL)
        _write_dump(fundamentals, "ZZDCFNEG", _info(fcf=-30.0, marketCap=market_cap))
        eng.run_reverse_dcf([f"ZZDCFP{i}" for i in range(5)] + ["ZZDCFNEG"])
        row = _stored("ZZDCFNEG")
        assert row["status"] == "negative_fcf"
        assert row["target_margin_source"] == eng.TARGET_SECTOR
        assert row["target_margin"] == pytest.approx(0.102)
        assert row["revenue_status"] == "ok"


class TestReaders:
    def _store_ok(self, dirs, ticker="ZZDCFR"):
        fundamentals, _ = dirs
        _write_dump(fundamentals, ticker, _info())
        eng.run_reverse_dcf([ticker])

    def test_get_column_values_keys(self, dirs):
        self._store_ok(dirs)
        values = eng.get_column_values(["ZZDCFR", "ZZDCFUNKNOWN"])
        assert set(values) == {"ZZDCFR"}
        assert set(values["ZZDCFR"]) == {"implied_fcf_cagr", "expectation_gap", "dcf_verdict", "dcf_reading", "implied_revenue_cagr", "dcf_na_reason", "dcf_fallback_reason", "reporting_currency"}
        assert values["ZZDCFR"]["reporting_currency"] == _stored("ZZDCFR")["currency"]
        assert values["ZZDCFR"]["implied_fcf_cagr"] == pytest.approx(0.07, abs=1e-4)
        assert values["ZZDCFR"]["dcf_verdict"] in fh.REVERSE_DCF_VERDICTS

    def test_empty_ticker_list(self):
        assert eng.get_reverse_dcf_values([]) == {}
        assert eng.get_column_values([]) == {}

    def test_sensitivity_only_for_ok_rows(self, dirs):
        fundamentals, _ = dirs
        self._store_ok(dirs)
        _write_dump(fundamentals, "ZZDCFETF", _info(quoteType="ETF"))
        eng.run_reverse_dcf(["ZZDCFETF"])
        ok = eng.get_reverse_dcf("ZZDCFR")
        assert len(ok["sensitivity"]) == 3
        assert ok["sensitivity"][1]["cells"][1]["growth"] == pytest.approx(ok["implied_fcf_cagr"], abs=1e-6)
        assert eng.get_reverse_dcf("ZZDCFETF")["sensitivity"] is None
        assert eng.get_reverse_dcf("ZZDCFNEVER") is None


class TestSingleTickerSectorMedians:
    def test_given_ticker_is_scored_against_sector_peers_in_scope_but_only_it_is_written(self, dirs):
        fundamentals, _ = dirs
        for i in range(5):
            _write_dump(fundamentals, f"ZZDCFQ{i}", _info(fcf=100.0 + i, marketCap=5000.0))
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.102, 0.10, DISCOUNT, TERMINAL)
        _write_dump(fundamentals, "ZZDCFSOLO", _info(fcf=-30.0, marketCap=market_cap))
        scope = [f"ZZDCFQ{i}" for i in range(5)] + ["ZZDCFSOLO"]
        with patch.object(eng, "_scope", return_value=scope):
            summary = eng.run_reverse_dcf(["ZZDCFSOLO"])
        assert summary["written"] == 1
        row = _stored("ZZDCFSOLO")
        assert row["target_margin_source"] == eng.TARGET_SECTOR
        assert row["target_margin"] == pytest.approx(0.102)
        assert all(_stored(f"ZZDCFQ{i}") is None for i in range(5))

    def test_without_peers_in_scope_the_ticker_gets_no_sector_margin(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFALONE", _info(fcf=-30.0, marketCap=1e9))
        with patch.object(eng, "_scope", return_value=["ZZDCFALONE"]):
            eng.run_reverse_dcf(["ZZDCFALONE"])
        assert _stored("ZZDCFALONE")["target_margin_source"] != eng.TARGET_SECTOR


def _statements(fcf, revenue, currency="USD"):
    return {
        "currency": currency, "balance_sheet": {"x": {}},
        "cashflow": {f"{y}-12-31": {"Free Cash Flow": v} for y, v in fcf.items()},
        "financials": {f"{y}-12-31": {"Total Revenue": v} for y, v in revenue.items()},
    }


_LT_COLUMNS = ("long_term_cagr", "long_term_anchor_type", "long_term_gap", "long_term_verdict", "long_term_years",
               "long_term_first_period", "long_term_last_period")

YAHOO_FCF = {2022: 70.0, 2023: 80.0, 2024: 90.0, 2025: 100.0}
LSE_FCF = {2016: 30.0, 2017: 30.0, 2018: 30.0, 2019: 40.0, 2020: 50.0, 2021: 60.0, **YAHOO_FCF}


def _times_ten(series):
    return {y: v * 10 for y, v in series.items()}


class TestLongTerm:
    """The long-term yardstick sits beside the recent one and never changes it."""

    @pytest.fixture
    def lse(self, dirs, monkeypatch):
        self.stored, self.dirs = {}, dirs
        monkeypatch.setattr(eng.statements, "in_use", lambda: True)
        monkeypatch.setattr(eng.statements, "load", lambda ticker: self.stored.get(ticker))
        monkeypatch.setattr(eng, "get_portfolio_watchlist_tickers", lambda: ["ZZLT"])

    def _run(self, fcf=LSE_FCF, revenue=None, currency="USD", info=None, ticker="ZZLT", statements=True, month_day="12-31"):
        fundamentals, forensic = self.dirs
        _write_dump(fundamentals, ticker, info or _info())
        (forensic / f"{ticker}.json").write_text(json.dumps(_statements(YAHOO_FCF, _times_ten(YAHOO_FCF))))
        if statements:
            data = _statements(fcf, _times_ten(fcf) if revenue is None else revenue, currency)
            for name in ("cashflow", "financials"):
                data[name] = {f"{period[:4]}-{month_day}": items for period, items in data[name].items()}
            self.stored[ticker] = data
        eng.run_reverse_dcf([ticker])
        return _stored(ticker)

    def _assert_reason(self, row, reason):
        assert row["long_term_na_reason"] == reason
        assert all(row[c] is None for c in _LT_COLUMNS)
        assert row["status"] == "ok" and row["verdict"] is not None

    def test_long_term_columns_are_filled_beside_the_recent_ones(self, lse):
        row = self._run()
        cagr = 3 ** (1 / 7) - 1
        assert row["long_term_cagr"] == pytest.approx(cagr)
        assert row["long_term_gap"] == pytest.approx(row["implied_fcf_cagr"] - cagr)
        assert row["long_term_verdict"] == fh.expectation_verdict(row["implied_fcf_cagr"], row["long_term_gap"])
        assert (row["long_term_anchor_type"], row["long_term_years"], row["long_term_na_reason"]) == (eng.ANCHOR_FCF, 10, None)
        assert (row["long_term_first_period"], row["long_term_last_period"]) == ("2016-12-31", "2025-12-31")
        assert row["historical_cagr"] == pytest.approx((100 / 70) ** (1 / 3) - 1)
        assert (row["recent_first_period"], row["recent_last_period"]) == ("2022-12-31", "2025-12-31")

    def test_implied_growth_gap_and_verdict_are_the_same_with_lse_data_off(self, lse, monkeypatch):
        on = self._run()
        monkeypatch.setattr(eng.statements, "in_use", lambda: False)
        off = self._run()
        for key in ("implied_fcf_cagr", "expectation_gap", "verdict", "historical_cagr", "recent_first_period", "recent_last_period"):
            assert off[key] == on[key] and on[key] is not None
        self._assert_reason(off, eng.LONG_TERM_OFF)

    def test_a_ticker_outside_portfolio_and_watchlist_is_not_covered(self, lse):
        self._assert_reason(self._run(ticker="ZZLTUNIVERSE"), eng.LONG_TERM_NOT_COVERED)

    def test_old_long_term_values_are_cleared_when_coverage_ends(self, lse, monkeypatch):
        assert self._run()["long_term_verdict"] is not None
        monkeypatch.setattr(eng, "get_portfolio_watchlist_tickers", lambda: [])
        self._assert_reason(self._run(), eng.LONG_TERM_NOT_COVERED)

    @pytest.mark.parametrize("kwargs, reason", [
        ({"statements": False}, eng.LONG_TERM_NO_STATEMENTS),
        ({"currency": "EUR"}, eng.LONG_TERM_OTHER_CURRENCY),
        ({"fcf": {y: LSE_FCF[y] for y in range(2020, 2026)}}, "LSE Data has 6 unbroken years, 7 needed"),
        ({"fcf": {2025: 100.0}}, "LSE Data has 1 unbroken year, 7 needed"),
        ({"fcf": {y: v for y, v in LSE_FCF.items() if y != 2020}}, "LSE Data has 5 unbroken years, 7 needed"),
        ({"fcf": {**LSE_FCF, 2025: 130.0}, "revenue": _times_ten(LSE_FCF)}, eng.LONG_TERM_SOURCES_DIFFER),
        ({"fcf": {**LSE_FCF, 2025: 111.0}, "revenue": {}}, eng.LONG_TERM_SOURCES_DIFFER),
        ({"fcf": {**LSE_FCF, 2016: -100.0}, "revenue": {y: 0.0 if y < 2019 else v * 10 for y, v in LSE_FCF.items()}}, eng.LONG_TERM_NO_GROWTH),
        ({"fcf": {**LSE_FCF, 2024: 120.0}, "month_day": "12-25"}, eng.LONG_TERM_SOURCES_DIFFER),
    ], ids=["no-statements", "currency", "six-years", "one-year", "missing-year", "fcf-differs", "over-10pct", "no-growth", "close-year-ends"])
    def test_why_there_is_no_long_term_view(self, lse, kwargs, reason):
        self._assert_reason(self._run(**kwargs), reason)

    @pytest.mark.parametrize("kwargs", [
        {"fcf": {**LSE_FCF, 2025: 110.0}},
        {"fcf": {**LSE_FCF, 2024: 120.0}, "month_day": "06-30"},
    ], ids=["exactly-10pct", "different-year-ends"])
    def test_accepted_differences(self, lse, kwargs):
        row = self._run(**kwargs)
        assert row["long_term_na_reason"] is None and row["long_term_years"] == 10

    def test_non_positive_fcf_falls_back_to_revenue(self, lse):
        fcf = {**LSE_FCF, 2016: -30.0, 2017: -30.0, 2018: -30.0}
        row = self._run(fcf=fcf, revenue=_times_ten(LSE_FCF))
        assert row["long_term_anchor_type"] == eng.ANCHOR_REVENUE
        assert row["long_term_cagr"] == pytest.approx(3 ** (1 / 7) - 1)

    def test_a_failure_still_writes_the_row_with_the_recent_verdict(self, lse, monkeypatch):
        monkeypatch.setattr(eng.statements, "load", lambda ticker: 1 / 0)
        self._assert_reason(self._run(), eng.LONG_TERM_FAILED)

    @pytest.mark.parametrize("info", [{"quoteType": "ETF"}, {"beta": None}], ids=["not-applicable", "insufficient"])
    def test_a_row_that_is_not_ok_has_neither_values_nor_a_reason(self, lse, info):
        row = self._run(info=_info(**info))
        assert row["status"] != "ok"
        assert all(row[c] is None for c in (*_LT_COLUMNS, "long_term_na_reason"))


def _row(**overrides):
    return {
        "status": "ok", "implied_fcf_cagr": 0.07, "expectation_gap": 0.08, "verdict": "Stretched",
        "long_term_gap": -0.05, "long_term_verdict": "Low Hurdle", "long_term_na_reason": None,
        "implied_revenue_cagr": None, "na_reason": None, "currency": "USD", **overrides,
    }


_NO_LONG_TERM = {"long_term_gap": None, "long_term_verdict": None}


@pytest.mark.parametrize("row, expected", [
    (_row(), (-0.05, "Low Hurdle", None)),
    (_row(**_NO_LONG_TERM, long_term_na_reason=eng.LONG_TERM_OFF), (0.08, "Stretched", eng.LONG_TERM_OFF)),
    (_row(**_NO_LONG_TERM), (0.08, "Stretched", eng.LONG_TERM_PENDING)),
    (_row(**_NO_LONG_TERM, status="negative_fcf", expectation_gap=None, verdict=None), (None, None, None)),
], ids=["long-term", "with-reason", "pending", "not-ok"])
def test_main_view(row, expected):
    view = eng.main_view(row)
    assert (view["gap"], view["verdict"], view["fallback_reason"]) == expected


def test_column_values_are_the_main_view_with_the_reading(monkeypatch):
    monkeypatch.setattr(eng, "get_reverse_dcf_values", lambda tickers: {
        "ZZLONG": _row(), "ZZRECENT": _row(**_NO_LONG_TERM, long_term_na_reason=eng.LONG_TERM_OFF),
    })
    values = eng.get_column_values(["ZZLONG", "ZZRECENT"])
    long, recent = values["ZZLONG"], values["ZZRECENT"]
    assert (long["expectation_gap"], long["dcf_verdict"], long["dcf_reading"], long["dcf_fallback_reason"]) == (-0.05, "Low Hurdle", fh.READING_RECOVERY, None)
    assert (recent["expectation_gap"], recent["dcf_verdict"], recent["dcf_reading"], recent["dcf_fallback_reason"]) == (0.08, "Stretched", None, eng.LONG_TERM_OFF)


def test_a_disputed_cash_flow_without_a_growth_rate_still_blocks_revenue():
    years = range(2016, 2026)
    fcf = {y: -30.0 if y < 2019 else 130.0 for y in years}
    data = _statements(fcf, {y: 1000.0 + 50.0 * (y - 2016) for y in years}, "USD")
    revenue = {"2025-12-31": 1450.0}
    assert eng.long_term_view(0.05, "USD", data, ({"2025-12-31": 130.0}, revenue), None)["long_term_anchor_type"] == eng.ANCHOR_REVENUE
    assert eng.long_term_view(0.05, "USD", data, ({"2025-12-31": 100.0}, revenue), None) == {"long_term_na_reason": eng.LONG_TERM_SOURCES_DIFFER}


@pytest.mark.parametrize("sector, kept", [("Technology", True), ("Utilities", False), ("Real Estate", False), (None, False)])
def test_years_without_their_capital_spending_are_left_out_where_it_is_large(sector, kept):
    data = {"cashflow": {
        "2024-12-31": {"Free Cash Flow": 50.0, "Operating Cash Flow": 50.0},
        "2025-12-31": {"Free Cash Flow": 30.0, "Operating Cash Flow": 50.0, "Capital Expenditure": -20.0},
    }}
    assert eng._annual_series(data, sector)[0] == {"2025-12-31": 30.0} | ({"2024-12-31": 50.0} if kept else {})
