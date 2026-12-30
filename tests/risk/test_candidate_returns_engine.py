"""Candidate Returns: the nightly file (currency conversion, closed days, what is left out), its reuse in memory, and figures equal to the exact ones of candidate_correlations()."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from risk import candidate_returns_engine as engine
from risk import xray_engine

DAYS = pd.bdate_range("2024-01-01", periods=700)
HOLDINGS = [{"symbol": "ZZHELD", "weight": 0.6}, {"symbol": "ZZHELDUS", "weight": 0.4}]


def _walk(seed, scale=0.01, days=DAYS):
    return pd.Series(100 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0, scale, len(days)))), index=days)


@pytest.fixture
def market(tmp_path, monkeypatch):
    held, held_us = _walk(1), _walk(2)
    closes = {
        "ZZHELD": held, "ZZHELDUS": held_us,
        "ZZGB": _walk(3), "ZZUS": 0.5 * held_us + 0.5 * _walk(4), "ZZSHORT": _walk(5).tail(100), "ZZNOFX": _walk(6),
        "ZZGAPS": _walk(7).drop(DAYS[[600, 640]]), "GBPUSD=X": _walk(8, 0.004) / 80,
    }
    currencies = {t: "GBp" for t in closes} | {"ZZHELDUS": "USD", "ZZUS": "USD", "ZZNOFX": "XXX"}
    monkeypatch.setattr(engine, "CANDIDATE_RETURNS_PATH", tmp_path / "candidate_returns.parquet")
    monkeypatch.setattr(engine, "_loaded", None)
    monkeypatch.setattr(xray_engine, "load_daily_close", lambda t, tail=None, **kwargs: closes[t].tail(tail or len(DAYS)) if t in closes else None)
    monkeypatch.setattr(xray_engine, "native_currencies", lambda tickers: {t: currencies[t] for t in tickers if t in currencies})
    monkeypatch.setattr(xray_engine, "resolve_scope_holdings", lambda scope: (HOLDINGS, 1000.0))
    monkeypatch.setattr(xray_engine, "_cached_returns", lambda tickers: {t: closes[t].pct_change().dropna() for t in tickers})
    monkeypatch.setattr("backtesting.fx_conversion_helpers.portfolio_service.fx_pair", lambda bucket, **kwargs: "GBPUSD=X" if bucket == "USD" else f"{bucket}=X")
    listed = ["ZZGB", "ZZUS", "ZZSHORT", "ZZNOFX", "ZZGAPS", "ZZNOFILE"]
    with patch("reports.reports_engine.get_screener_rows", return_value=[]), patch("db.helpers.report_liquid_tickers", return_value=set(listed)):
        yield closes


def test_the_file_holds_every_convertible_ticker_and_counts_the_rest(market):
    assert engine.build_candidate_returns() == {"tickers": 4, "not_converted": 1, "through": DAYS[-1].strftime("%Y-%m-%d")}
    stored = engine.load_candidate_returns()
    assert set(stored.stats.index) == {"ZZGB", "ZZUS", "ZZSHORT", "ZZGAPS"} and stored.through == DAYS[-1]
    assert len(stored.multi_day) == engine.MULTI_DAY_LOOKBACK


def test_the_figures_equal_the_exact_ones(market):
    engine.build_candidate_returns()
    measured = engine.measure_candidates("all", engine.load_candidate_returns())
    exact = xray_engine.candidate_correlations("all", ["ZZGB", "ZZUS", "ZZSHORT", "ZZGAPS"])
    for ticker in ("ZZGB", "ZZUS", "ZZGAPS"):
        assert measured.loc[ticker, "corr_to_portfolio"] == pytest.approx(exact[ticker]["corr_to_portfolio"], abs=0.002)
        assert measured.loc[ticker, "risk_vs_portfolio"] == pytest.approx(exact[ticker]["risk_vs_portfolio"], abs=0.01)
    assert exact["ZZSHORT"]["corr_to_portfolio"] is None
    assert measured.loc["ZZSHORT", ["corr_to_portfolio", "risk_vs_portfolio", "vol_2y"]].isna().all()


def test_ranking_and_exact_figures_leave_out_the_same_recent_listing(market, monkeypatch):
    market["ZZHELDUS"] = market["ZZHELDUS"].iloc[-120:]
    engine.build_candidate_returns()
    measured = engine.measure_candidates("all", engine.load_candidate_returns())
    exact = xray_engine.candidate_correlations("all", ["ZZGB", "ZZUS"])
    assert set(xray_engine.holdings_outside_portfolio_returns("all")) == {"ZZHELDUS"}
    for ticker in ("ZZGB", "ZZUS"):
        assert measured.loc[ticker, "corr_to_portfolio"] == pytest.approx(exact[ticker]["corr_to_portfolio"], abs=0.002)


def test_volatilities_are_yearly_and_a_stopped_price_shows_only_in_the_recent_one(market):
    stopped = market["ZZGB"].copy()
    stopped.iloc[-25:] = stopped.iloc[-26]
    market["ZZGB"] = stopped
    engine.build_candidate_returns()
    stats = engine.load_candidate_returns().stats
    assert stats.loc["ZZGAPS", "vol_2y"] == pytest.approx(0.16, abs=0.05) and stats.loc["ZZGAPS", "vol_1y"] == pytest.approx(0.16, abs=0.03)
    assert stats.loc["ZZGB", "vol_20d"] == 0 and stats.loc["ZZGB", "vol_1y"] > 0.1


def test_a_faulty_price_far_back_raises_the_two_year_volatility(market):
    engine.build_candidate_returns()
    before = engine.load_candidate_returns().stats.loc["ZZGB", "vol_2y"]
    market["ZZGB"].iloc[-400] *= 10
    engine.build_candidate_returns()
    assert engine.load_candidate_returns().stats.loc["ZZGB", "vol_2y"] > 0.6 > before


def test_the_file_is_read_once_until_it_is_written_again(market):
    engine.build_candidate_returns()
    first = engine.load_candidate_returns()
    assert engine.load_candidate_returns() is first
    engine.build_candidate_returns()
    assert engine.load_candidate_returns() is not first


def test_no_file_or_another_base_currency_gives_none(market, monkeypatch):
    assert engine.load_candidate_returns() is None
    engine.build_candidate_returns()
    monkeypatch.setattr(engine, "risk_currency", lambda: "EUR")
    assert engine.load_candidate_returns() is None


def test_a_run_without_any_price_history_fails_and_keeps_the_stored_file(market):
    engine.build_candidate_returns()
    before = engine.CANDIDATE_RETURNS_PATH.read_bytes()
    with patch("db.helpers.report_liquid_tickers", return_value={"ZZNOFILE"}), pytest.raises(RuntimeError, match="stored file is kept"):
        engine.build_candidate_returns()
    assert engine.CANDIDATE_RETURNS_PATH.read_bytes() == before


def test_a_scope_with_no_priced_holding_measures_nothing(market, monkeypatch):
    engine.build_candidate_returns()
    monkeypatch.setattr(xray_engine, "_cached_returns", lambda tickers: {})
    assert engine.measure_candidates("all", engine.load_candidate_returns())["corr_to_portfolio"].isna().all()
