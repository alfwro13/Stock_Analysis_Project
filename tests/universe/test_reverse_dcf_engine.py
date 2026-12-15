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
from universe import reverse_dcf_engine as eng

pytestmark = [pytest.mark.restore_tables("reverse_dcf", "reverse_dcf_shadow"), pytest.mark.usefixtures("offline_yahoo")]

RATE = 0.04
BETA = 1.0
DISCOUNT = fh.reverse_dcf_discount_rate(RATE, BETA)
TERMINAL = fh.REVERSE_DCF_TERMINAL_GROWTH


def _rate(_currency):
    return RATE, "config"


def _same_fx(_quote, _financial):
    return 1.0


def _info(**overrides):
    info = {
        "quoteType": "EQUITY", "sector": "Technology", "industry": "Software", "currency": "USD",
        "financialCurrency": "USD", "beta": BETA, "freeCashflow": 100.0, "totalRevenue": 1000.0,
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


class TestInsufficientData:
    @pytest.mark.parametrize("override", [{"beta": None}, {"marketCap": None}, {"marketCap": 0}])
    def test_missing_input(self, override):
        row = _evaluate(_info(**override))
        assert row["status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None

    def test_missing_fcf_without_statements(self):
        row = _evaluate(_info(freeCashflow=None))
        assert row["status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_fcf_cagr"] is None


class TestCurrency:
    def test_gbp_pence_quote_with_gbp_financials_keeps_market_cap(self):
        calls = []

        def fx(quote, financial):
            calls.append((quote, financial))
            return eng._currency_factor(quote, financial)

        info = _info(currency="GBp", financialCurrency="GBP")
        row = _evaluate(info, fx=fx)
        assert calls == [("GBP", "GBP")]
        assert row["market_cap"] == info["marketCap"]
        assert row["currency"] == "GBP" and row["status"] == eng.STATUS_OK

    def test_gbp_quote_with_usd_financials_is_converted(self):
        rates = {"GBP": 1.0, "USD": 0.8}
        info = _info(currency="GBp", financialCurrency="USD", marketCap=1000.0)
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect=rates.get):
            row = _evaluate(info, fx=eng._currency_factor)
        assert row["market_cap"] == pytest.approx(1250.0)
        assert row["currency"] == "USD"

    def test_currency_factor_none_when_a_rate_is_missing(self):
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect={"GBP": 1.0}.get):
            assert eng._currency_factor("GBP", "USD") is None
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect={"GBP": 1.0, "USD": 0}.get):
            assert eng._currency_factor("GBP", "USD") is None

    def test_currency_factor_same_bucket_needs_no_rate(self):
        with patch("helpers.portfolio_service.get_rate_to_base", side_effect=AssertionError):
            assert eng._currency_factor("USD", "USD") == 1.0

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
        row = _evaluate(_info(freeCashflow=-30.0, marketCap=fh.reverse_dcf_value(80.0, 0.05, DISCOUNT, TERMINAL)), history)
        assert row["status"] == eng.STATUS_OK
        assert row["fcf_base_type"] == "normalised_3y"
        assert row["fcf_base"] == pytest.approx(80.0)
        assert row["implied_fcf_cagr"] == pytest.approx(0.05, abs=1e-4)

    def test_normalised_base_uses_statement_revenue_not_inflated_info_revenue(self):
        history = _history(
            fcf=[6.42, 7.34, 3.85], revenue=[78.6, 82.7, 85.5], margins=[6.42 / 78.6, 7.34 / 82.7, 3.85 / 85.5]
        )
        info = _info(freeCashflow=-1.0, totalRevenue=124.5, marketCap=1000.0)
        row = _evaluate(info, history)
        assert row["fcf_base_type"] == "normalised_3y"
        assert row["fcf_base"] == pytest.approx(6.42 / 78.6 * 85.5)

    def test_normalised_base_falls_back_to_info_revenue_without_statement_revenue(self):
        history = _history(margins=[0.05, 0.08, 0.10])
        row = _evaluate(_info(freeCashflow=-30.0, totalRevenue=500.0), history)
        assert row["fcf_base"] == pytest.approx(40.0)

    def test_non_positive_statement_revenue_falls_back_to_info_revenue(self):
        history = _history(revenue=[100.0, 90.0, 0.0], margins=[0.05, 0.08, 0.10])
        row = _evaluate(_info(freeCashflow=-30.0, totalRevenue=500.0), history)
        assert row["fcf_base"] == pytest.approx(40.0)

    def test_negative_fcf_falls_back_to_revenue_with_own_best_margin(self):
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.02, 0.10, DISCOUNT, TERMINAL)
        history = _history(margins=[-0.10, -0.05, 0.02])
        row = _evaluate(_info(freeCashflow=-30.0, marketCap=market_cap), history, sector_margin=0.09)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["na_reason"] == eng.STATUS_REASONS[eng.STATUS_NEGATIVE_FCF]
        assert row["target_margin"] == 0.02 and row["target_margin_source"] == eng.TARGET_OWN
        assert row["revenue_status"] == eng.STATUS_OK
        assert row["implied_revenue_cagr"] == pytest.approx(0.10, abs=1e-4)
        assert row["implied_fcf_cagr"] is None and row["verdict"] is None and row["fcf_base"] is None

    def test_negative_fcf_without_statements_uses_sector_median(self):
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.06, 0.12, DISCOUNT, TERMINAL)
        row = _evaluate(_info(freeCashflow=-30.0, marketCap=market_cap), sector_margin=0.06)
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["target_margin"] == 0.06 and row["target_margin_source"] == eng.TARGET_SECTOR
        assert row["implied_revenue_cagr"] == pytest.approx(0.12, abs=1e-4)

    def test_negative_fcf_without_any_target_margin(self):
        row = _evaluate(_info(freeCashflow=-30.0))
        assert row["status"] == eng.STATUS_NEGATIVE_FCF
        assert row["target_margin"] is None and row["target_margin_source"] is None
        assert row["revenue_status"] == eng.STATUS_INSUFFICIENT
        assert row["implied_revenue_cagr"] is None

    def test_revenue_out_of_range(self):
        row = _evaluate(_info(freeCashflow=-30.0, marketCap=1e15), sector_margin=0.06)
        assert row["revenue_status"] == eng.STATUS_OUT_OF_RANGE
        assert row["implied_revenue_cagr"] is None


class TestSectorTargetMargins:
    def _peers(self, n, sector="Technology", margin=0.1):
        return {f"ZZP{i}": _info(sector=sector, freeCashflow=margin * 1000 * (1 + i / 100), totalRevenue=1000.0) for i in range(n)}

    def test_median_with_enough_peers(self):
        margins = eng.sector_target_margins(self._peers(5))
        assert margins["Technology"] == pytest.approx(0.102)

    def test_too_few_peers_omitted(self):
        assert eng.sector_target_margins(self._peers(4)) == {}

    def test_excluded_and_non_positive_ignored(self):
        infos = self._peers(4)
        infos["ETF"] = _info(quoteType="ETF")
        infos["NEG"] = _info(freeCashflow=-1.0)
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
            history = eng.load_statement_history("ZZHIST")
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
            history = eng.load_statement_history("ZZHISTREV")
        assert history["revenue"] == [100.0, 200.0]
        assert history["margins"] == pytest.approx([0.1, 0.15])

    def test_missing_file_gives_empty_lists(self, tmp_path):
        with patch("universe.forensic_engine.FORENSIC_DIR", tmp_path):
            assert eng.load_statement_history("ZZNONE") == _history()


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

    def test_stale_dump_leaves_stored_row_untouched_and_is_not_pruned(self, dirs):
        fundamentals, _ = dirs
        _write_dump(fundamentals, "ZZDCFSTALE", _info(), age_days=FUNDAMENTALS_MAX_AGE_DAYS + 5)
        _seed_row("ZZDCFSTALE", status="sentinel")
        with patch.object(eng, "_scope", return_value=["ZZDCFSTALE"]):
            summary = eng.run_reverse_dcf()
        assert summary["stale"] == 1 and summary["written"] == 0
        row = _stored("ZZDCFSTALE")
        assert row["status"] == "sentinel" and row["computed_at"] == "2020-01-01 00:00:00"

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
            _write_dump(fundamentals, f"ZZDCFP{i}", _info(freeCashflow=100.0 + i, marketCap=5000.0))
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.102, 0.10, DISCOUNT, TERMINAL)
        _write_dump(fundamentals, "ZZDCFNEG", _info(freeCashflow=-30.0, marketCap=market_cap))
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
        assert set(values["ZZDCFR"]) == {"implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr", "dcf_na_reason"}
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
            _write_dump(fundamentals, f"ZZDCFQ{i}", _info(freeCashflow=100.0 + i, marketCap=5000.0))
        market_cap = fh.revenue_dcf_value(1000.0, -0.03, 0.102, 0.10, DISCOUNT, TERMINAL)
        _write_dump(fundamentals, "ZZDCFSOLO", _info(freeCashflow=-30.0, marketCap=market_cap))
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
        _write_dump(fundamentals, "ZZDCFALONE", _info(freeCashflow=-30.0, marketCap=1e9))
        with patch.object(eng, "_scope", return_value=["ZZDCFALONE"]):
            eng.run_reverse_dcf(["ZZDCFALONE"])
        assert _stored("ZZDCFALONE")["target_margin_source"] != eng.TARGET_SECTOR


def _statements(fcf, revenue, currency="USD"):
    return {
        "currency": currency, "balance_sheet": {"x": {}},
        "cashflow": {f"{y}-12-31": {"Free Cash Flow": v} for y, v in fcf.items()},
        "financials": {f"{y}-12-31": {"Total Revenue": v} for y, v in revenue.items()},
    }


class TestTenYearShadow:
    """The shadow repeats the live calculation on LSE Data's longer history and never touches the live row."""

    LIVE = {2023: 80.0, 2024: 90.0, 2025: 100.0}
    LONG = {y: 20.0 * 1.2 ** (y - 2016) for y in range(2016, 2026)}

    @pytest.fixture
    def shadow_on(self, dirs, monkeypatch):
        self.stored = {}
        monkeypatch.setattr(eng.statements, "in_use", lambda: True)
        monkeypatch.setattr(eng.statements, "load", lambda ticker: self.stored.get(ticker))
        monkeypatch.setattr(eng, "get_portfolio_watchlist_tickers", lambda: ["ZZSHA", "ZZSHB"])
        return dirs

    def _run(self, dirs, ticker="ZZSHA", long=None, tickers=True, info=None, currency="USD"):
        fundamentals, forensic = dirs
        _write_dump(fundamentals, ticker, info or _info())
        (forensic / f"{ticker}.json").write_text(json.dumps(_statements(self.LIVE, {y: v * 10 for y, v in self.LIVE.items()})))
        long = self.LONG if long is None else long
        self.stored[ticker] = _statements(long, {y: v * 10 for y, v in long.items()}, currency)
        eng.run_reverse_dcf([ticker] if tickers else None)

    def test_the_shadow_uses_the_long_history_and_the_live_row_is_unchanged(self, shadow_on, monkeypatch):
        self._run(shadow_on)
        shadowed = _stored("ZZSHA")
        monkeypatch.setattr(eng.statements, "in_use", lambda: False)
        eng.run_reverse_dcf(["ZZSHA"])
        live = _stored("ZZSHA")
        assert {k: v for k, v in shadowed.items() if k != "computed_at"} == {k: v for k, v in live.items() if k != "computed_at"}
        row = eng.get_shadow("ZZSHA")
        assert row["historical_cagr"] == pytest.approx(0.2) and row["live_historical_cagr"] == pytest.approx((100 / 80) ** 0.5 - 1)
        assert (row["anchor_years"], row["anchor_first_period"], row["anchor_last_period"], row["live_anchor_years"]) == (10, "2016-12-31", "2025-12-31", 3)
        assert row["verdict_changed"] == (row["verdict"] != live["verdict"]) and row["source"] == "lsedata"

    def test_a_missing_year_ends_the_history(self, shadow_on):
        self._run(shadow_on, long={y: v for y, v in self.LONG.items() if y != 2020})
        row = eng.get_shadow("ZZSHA")
        assert row["anchor_years"] == 5 and row["historical_cagr"] == pytest.approx(0.2)

    def test_statements_in_another_currency_give_no_shadow(self, shadow_on):
        self._run(shadow_on, currency="EUR")
        assert eng.get_shadow("ZZSHA") is None and _stored("ZZSHA")["status"] == "ok"

    def test_not_applicable_and_unlisted_tickers_give_no_shadow(self, shadow_on):
        self._run(shadow_on, info=_info(sector="Financial Services"))
        self._run(shadow_on, ticker="ZZSHUNIVERSE")
        assert eng.get_comparison() == [] and _stored("ZZSHUNIVERSE")["status"] == "ok"

    def test_a_shadow_failure_leaves_the_live_row(self, shadow_on, monkeypatch):
        monkeypatch.setattr(eng, "_shadow_row", lambda *a: 1 / 0)
        self._run(shadow_on)
        assert _stored("ZZSHA")["status"] == "ok" and eng.get_shadow("ZZSHA") is None

    def test_the_full_run_drops_tickers_that_left_the_portfolio_and_watchlist(self, shadow_on, monkeypatch):
        self._run(shadow_on, ticker="ZZSHB")
        monkeypatch.setattr(eng, "get_portfolio_watchlist_tickers", lambda: ["ZZSHA"])
        with patch.object(eng, "_scope", return_value=["ZZSHA", "ZZSHB"]):
            self._run(shadow_on, tickers=False)
        assert [r["ticker"] for r in eng.get_comparison()] == ["ZZSHA"]

    def test_the_full_run_drops_a_comparison_that_stopped_applying(self, shadow_on):
        self._run(shadow_on)
        self.stored.clear()
        with patch.object(eng, "_scope", return_value=["ZZSHA"]):
            eng.run_reverse_dcf()
        assert eng.get_shadow("ZZSHA") is None and _stored("ZZSHA")["status"] == "ok"

    def test_the_full_run_keeps_the_comparison_of_a_ticker_that_failed(self, shadow_on, monkeypatch):
        self._run(shadow_on)
        monkeypatch.setattr(eng, "_shadow_row", lambda *a: 1 / 0)
        with patch.object(eng, "_scope", return_value=["ZZSHA"]):
            eng.run_reverse_dcf()
        assert eng.get_shadow("ZZSHA") is not None
