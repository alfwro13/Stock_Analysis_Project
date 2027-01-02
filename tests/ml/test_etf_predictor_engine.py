"""Tests for ETF predictor engine pure functions."""
import pytest
import pandas as pd
import numpy as np
from datetime import date, datetime, timezone
from unittest.mock import patch

from db import database as _db
from ml.etf_predictor_engine import (
    detect_etf_info,
    detect_fx_pair,
    fetch_shared_prediction_data,
    fill_actuals_for_config,
    find_tickers_without_data,
    find_unknown_exchange_tickers,
    get_etf_correlation_data,
    get_etf_intraday_overlay_data,
    get_etf_recent_closes,
    get_next_open_date,
    run_prediction,
    _compute_bias_corrected_prediction,
    _compute_blended_prediction,
    _compute_holdings_prediction,
    _compute_intraday_returns,
    _filter_pre_constituent_open,
    _infer_constituent_exchanges,
    _session_relationship,
    _ticker_exchange_explicit,
    _MIN_HISTORY_FOR_CALIBRATION,
)

pytestmark = [pytest.mark.restore_tables("data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]


@pytest.fixture(autouse=True)
def _all_constituents_trade(monkeypatch):
    """The price frames here carry fixed past dates, which would read as shares that stopped trading."""
    monkeypatch.setattr("ml.etf_predictor_engine.last_bar_without_new_price", lambda *_: None)


def _fake_datetime(fixed_utc: datetime):
    """Return a datetime subclass whose .now() always returns fixed_utc — mirrors test_time_engine.py."""
    class _Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc
        @classmethod
        def combine(cls, *a, **kw):
            return datetime.combine(*a, **kw)
    return _Fake


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_daily_df(tickers_closes: dict, days: int = 5) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=days, freq="D")
    data = {}
    for t, values in tickers_closes.items():
        if isinstance(values, (int, float)):
            data[t] = [values] * days
        else:
            data[t] = list(values) + [values[-1]] * max(0, days - len(values))
    return pd.DataFrame(data, index=idx)


def _equal_weight_holdings(tickers):
    n = len(tickers)
    return [{"ticker": t, "weight": 1.0 / n} for t in tickers]


# ── detect_etf_info ───────────────────────────────────────────────────────────

class TestDetectEtfExchange:
    @pytest.mark.parametrize("ticker, exchange, currency", [("ZZETF", "NYSE", "USD"), ("ZZETF.L", "LSE", "GBP")])
    def test_exchange_comes_from_the_suffix_not_the_home_exchange(self, ticker, exchange, currency):
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}), \
             patch("ml.etf_predictor_engine.yahoo_engine.get_ticker_info", return_value=None):
            info = detect_etf_info(ticker)
        assert (info["exchange"], info["currency"]) == (exchange, currency)


# ── detect_fx_pair ────────────────────────────────────────────────────────────

class TestDetectFxPair:
    def test_same_currency_returns_none(self):
        assert detect_fx_pair("USD", ["USD", "USD", "USD"]) is None

    def test_gbp_usd_returns_gbpusd(self):
        pair = detect_fx_pair("GBP", ["USD", "USD", "USD"])
        assert pair == "GBPUSD=X"

    def test_eur_usd_returns_eurusd(self):
        pair = detect_fx_pair("EUR", ["USD", "USD"])
        assert pair == "EURUSD=X"

    def test_gbp_pence_normalised(self):
        # GBp (pence) should be normalised to GBP
        pair = detect_fx_pair("GBp", ["USD", "USD"])
        assert pair == "GBPUSD=X"

    def test_gbx_normalised(self):
        pair = detect_fx_pair("GBX", ["USD", "USD"])
        assert pair == "GBPUSD=X"

    def test_most_common_constituent_currency_used(self):
        # 2 USD, 1 EUR → most common is USD
        pair = detect_fx_pair("GBP", ["USD", "USD", "EUR"])
        assert pair == "GBPUSD=X"

    def test_empty_constituents_returns_none(self):
        assert detect_fx_pair("GBP", []) is None

    def test_usd_etf_eur_constituents(self):
        pair = detect_fx_pair("USD", ["EUR", "EUR"])
        assert pair == "USDEUR=X"


# ── get_next_open_date ────────────────────────────────────────────────────────

class TestGetNextOpenDate:
    def test_returns_a_date(self):
        result = get_next_open_date("NYSE")
        assert isinstance(result, date)

    def test_returns_a_date_for_lse(self):
        result = get_next_open_date("LSE")
        assert isinstance(result, date)

    def test_next_open_is_not_in_the_far_past(self):
        from datetime import datetime, timezone
        result = get_next_open_date("NYSE")
        today = datetime.now(timezone.utc).date()
        assert result >= today


# ── _compute_holdings_prediction ─────────────────────────────────────────────

class TestComputeHoldingsPrediction:
    def test_basic_no_fx(self):
        """All holdings up 10%, no FX → predicted change ~10%."""
        tickers = ["A", "B", "C"]
        df = _make_daily_df({t: [100.0, 110.0] for t in tickers}, days=2)
        result = _compute_holdings_prediction(
            df, _equal_weight_holdings(tickers),
            fx_rate=1.0, last_etf_close=100.0,
            intraday_returns=None, fx_pair=None,
        )
        assert result is not None
        assert abs(result["predicted_change_pct"] - 10.0) < 0.01

    def test_missing_fx_rate_skips_the_fx_adjustment(self):
        tickers = ["A", "B", "C"]
        df = _make_daily_df({t: [100.0, 110.0] for t in tickers}, days=2)
        df["EURUSD=X"] = [0.5, 0.5]
        result = _compute_holdings_prediction(
            df, _equal_weight_holdings(tickers),
            fx_rate=None, last_etf_close=100.0,
            intraday_returns=None, fx_pair="EURUSD=X",
        )
        assert result["fx_adjustment_pct"] == 0.0
        assert abs(result["predicted_change_pct"] - 10.0) < 0.01

    def test_uses_intraday_returns_when_provided(self):
        tickers = ["A", "B", "C"]
        df = _make_daily_df({t: [100.0, 100.0] for t in tickers}, days=2)
        intraday = {t: 0.05 for t in tickers}
        result = _compute_holdings_prediction(
            df, _equal_weight_holdings(tickers),
            fx_rate=1.0, last_etf_close=100.0,
            intraday_returns=intraday, fx_pair=None,
        )
        assert result is not None
        assert abs(result["predicted_change_pct"] - 5.0) < 0.01

    def test_returns_none_when_fewer_than_3_holdings(self):
        holdings = [{"ticker": t, "weight": 0.5} for t in ["A", "B"]]
        df = _make_daily_df({"A": [100.0, 105.0], "B": [100.0, 105.0]}, days=2)
        result = _compute_holdings_prediction(
            df, holdings, fx_rate=1.0, last_etf_close=100.0,
            intraday_returns=None, fx_pair=None,
        )
        assert result is None

    def test_fx_weakening_etf_currency_raises_price(self):
        """ETF currency weakens vs constituent currency → constituent assets worth more → price rises."""
        tickers = ["A", "B", "C"]
        fx_pair = "GBPUSD=X"
        # 0% equity change, GBP weakened 5% (pair falls from 1.25 to 1.1875)
        df = _make_daily_df({
            fx_pair: [1.25, 1.1875],
            **{t: [100.0, 100.0] for t in tickers}
        }, days=2)
        result = _compute_holdings_prediction(
            df, _equal_weight_holdings(tickers),
            fx_rate=1.1875, last_etf_close=100.0,
            intraday_returns=None, fx_pair=fx_pair,
        )
        assert result is not None
        assert result["fx_adjustment_pct"] > 0

    def test_no_fx_pair_in_df_gives_zero_adjustment(self):
        tickers = ["A", "B", "C"]
        df = _make_daily_df({t: [100.0, 100.0] for t in tickers}, days=2)
        result = _compute_holdings_prediction(
            df, _equal_weight_holdings(tickers),
            fx_rate=1.26, last_etf_close=100.0,
            intraday_returns=None, fx_pair="GBPUSD=X",
        )
        # fx_pair not in df → fx_prev is None → fx_adjustment = 0
        assert result is not None
        assert abs(result["fx_adjustment_pct"]) < 0.001

    def test_n_holdings_used_counts_available_tickers(self):
        tickers = ["A", "B", "C", "D"]
        df = _make_daily_df({"A": [100.0, 105.0], "B": [100.0, 105.0], "C": [100.0, 105.0]}, days=2)
        # D has no data in df
        holdings = [{"ticker": t, "weight": 0.25} for t in tickers]
        result = _compute_holdings_prediction(
            df, holdings, fx_rate=1.0, last_etf_close=100.0,
            intraday_returns=None, fx_pair=None,
        )
        assert result is not None
        assert result["n_holdings_used"] == 3

    def test_contributions_sorted_by_absolute_contribution(self):
        holdings = [
            {"ticker": "A", "weight": 0.8},
            {"ticker": "B", "weight": 0.1},
            {"ticker": "C", "weight": 0.1},
        ]
        df = _make_daily_df({"A": [100.0, 110.0], "B": [100.0, 105.0], "C": [100.0, 101.0]}, days=2)
        result = _compute_holdings_prediction(
            df, holdings, fx_rate=1.0, last_etf_close=100.0,
            intraday_returns=None, fx_pair=None,
        )
        assert result is not None
        contribs = result["contributions"]
        abs_contribs = [abs(c["contribution_pct"]) for c in contribs]
        assert abs_contribs == sorted(abs_contribs, reverse=True)


# ── _ticker_exchange_explicit ─────────────────────────────────────────────────

class TestTickerExchangeExplicit:
    def test_plain_ticker_defaults_to_nyse(self):
        assert _ticker_exchange_explicit("AAPL") == "NYSE"

    def test_dot_l_suffix_maps_to_lse(self):
        assert _ticker_exchange_explicit("VWRL.L") == "LSE"

    def test_dot_de_suffix_maps_to_xetra(self):
        assert _ticker_exchange_explicit("BMW.DE") == "XETRA"

    def test_dot_t_suffix_maps_to_tse(self):
        assert _ticker_exchange_explicit("7203.T") == "TSE"

    def test_unknown_suffix_defaults_to_nyse(self):
        assert _ticker_exchange_explicit("XYZ.UNKNOWN") == "NYSE"

    def test_three_letter_suffix_two(self):
        assert _ticker_exchange_explicit("2330.TWO") == "TWSE"


# ── _infer_constituent_exchanges ──────────────────────────────────────────────

class TestInferConstituentExchanges:
    def test_empty_list_returns_nyse(self):
        assert _infer_constituent_exchanges([]) == ["NYSE"]

    def test_all_plain_tickers_returns_nyse(self):
        result = _infer_constituent_exchanges(["AAPL", "MSFT", "NVDA"])
        assert result == ["NYSE"]

    def test_majority_exchange_is_first(self):
        result = _infer_constituent_exchanges(["VWRL.L", "SMGB.L", "AAPL"])
        assert result[0] == "LSE"
        assert "NYSE" in result

    def test_single_ticker(self):
        result = _infer_constituent_exchanges(["AAPL"])
        assert result == ["NYSE"]


# ── _session_relationship ─────────────────────────────────────────────────────

class TestSessionRelationship:
    def test_nyse_constituents_behind_lse_etf(self):
        # NYSE closes ~21:00 UTC, LSE closes ~16:30 UTC → constituents extend past ETF close
        assert _session_relationship("LSE", "NYSE") == "behind"

    def test_tse_constituents_ahead_of_nyse_etf(self):
        # TSE closes ~06:00 UTC, NYSE opens ~14:30 UTC → constituents finish before ETF opens
        assert _session_relationship("NYSE", "TSE") == "ahead"

    def test_same_exchange_is_same(self):
        assert _session_relationship("NYSE", "NYSE") == "same"

    def test_lse_constituents_behind_lse_etf_is_same(self):
        assert _session_relationship("LSE", "LSE") == "same"


# ── find_unknown_exchange_tickers ─────────────────────────────────────────────

class TestFindUnknownExchangeTickers:
    def test_plain_ticker_never_flagged(self):
        assert find_unknown_exchange_tickers(["AAPL", "MSFT"]) == []

    def test_known_suffix_not_flagged(self):
        assert find_unknown_exchange_tickers(["VWRL.L", "BMW.DE"]) == []

    def test_unknown_suffix_flagged(self):
        result = find_unknown_exchange_tickers(["VWRL.UNKNOWN"])
        assert result == ["VWRL.UNKNOWN"]

    def test_mixed_known_unknown(self):
        result = find_unknown_exchange_tickers(["AAPL", "VWRL.L", "XYZ.ZZZ"])
        assert result == ["XYZ.ZZZ"]

    def test_empty_list(self):
        assert find_unknown_exchange_tickers([]) == []


# ── _filter_pre_constituent_open ──────────────────────────────────────────────

class TestFilterPreConstituentOpen:
    def _make_intraday(self, timestamps):
        idx = pd.to_datetime(timestamps)
        return pd.DataFrame({"Close": [100.0] * len(idx)}, index=idx)

    def test_empty_df_returns_empty(self):
        df = pd.DataFrame()
        result = _filter_pre_constituent_open(df, "NYSE")
        assert result.empty

    def test_lse_has_no_premarket_returns_empty(self):
        df = self._make_intraday(["2026-01-06 07:00:00", "2026-01-06 07:30:00"])
        result = _filter_pre_constituent_open(df, "LSE", ref_date=date(2026, 1, 6))
        assert result.empty

    def test_nyse_premarket_bar_included(self):
        # NYSE opens 14:30 UTC, premarket starts 04:00 UTC on 2026-01-06
        df = self._make_intraday([
            "2026-01-06 04:30:00",
            "2026-01-06 14:45:00",
        ])
        result = _filter_pre_constituent_open(df, "NYSE", ref_date=date(2026, 1, 6))
        assert len(result) == 1
        assert result.index[0] == pd.Timestamp("2026-01-06 04:30:00")

    def test_nyse_regular_session_bar_excluded(self):
        df = self._make_intraday(["2026-01-06 15:00:00"])
        result = _filter_pre_constituent_open(df, "NYSE", ref_date=date(2026, 1, 6))
        assert result.empty


# ── _compute_intraday_returns ─────────────────────────────────────────────────

class TestComputeIntradayReturns:
    """Regression coverage for the premarket-after-a-holiday-gap bug (2026-07-06)."""

    def test_finds_premarket_bar_after_holiday_gap_in_daily_closes(self):
        # Monday 2026-01-05, 12:00 UTC: NYSE hasn't opened yet (opens 14:30 UTC in winter),
        # but a premarket bar for today already exists. The daily close history has a gap
        # (last close is several days back, simulating a holiday the prior session) —
        # this must not stop today's premarket bar from being picked up.
        fixed_now = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
        intraday = {
            "AAPL": pd.DataFrame(
                {"Close": [105.0]},
                index=pd.to_datetime(["2026-01-05 10:00:00"]),
            )
        }
        daily_df = pd.DataFrame(
            {"AAPL": [100.0, 100.0]},
            index=pd.to_datetime(["2025-12-30", "2025-12-31"]),
        )
        with patch("ml.etf_predictor_engine.datetime", _fake_datetime(fixed_now)):
            returns, signal_source = _compute_intraday_returns(
                intraday, ["AAPL"], "LSE", ["NYSE"],
                ref_date=date(2026, 1, 5), daily_df=daily_df,
            )
        assert "AAPL" in returns
        assert abs(returns["AAPL"] - 0.05) < 0.001
        assert signal_source == "intraday_premarket"

    def test_labels_intraday_live_once_constituent_exchange_is_open(self):
        fixed_now = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)  # after NYSE's 14:30 UTC open
        intraday = {
            "AAPL": pd.DataFrame(
                {"Close": [103.0]},
                index=pd.to_datetime(["2026-01-05 14:45:00"]),
            )
        }
        daily_df = pd.DataFrame(
            {"AAPL": [100.0, 100.0]},
            index=pd.to_datetime(["2025-12-30", "2025-12-31"]),
        )
        with patch("ml.etf_predictor_engine.datetime", _fake_datetime(fixed_now)):
            returns, signal_source = _compute_intraday_returns(
                intraday, ["AAPL"], "LSE", ["NYSE"],
                ref_date=date(2026, 1, 5), daily_df=daily_df,
            )
        assert "AAPL" in returns
        assert signal_source == "intraday_live"

    def test_no_bars_for_today_falls_back_to_daily_close(self):
        fixed_now = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
        intraday = {
            "AAPL": pd.DataFrame(
                {"Close": [100.0]},
                index=pd.to_datetime(["2025-12-31 20:00:00"]),
            )
        }
        daily_df = pd.DataFrame(
            {"AAPL": [100.0, 100.0]},
            index=pd.to_datetime(["2025-12-30", "2025-12-31"]),
        )
        with patch("ml.etf_predictor_engine.datetime", _fake_datetime(fixed_now)):
            returns, signal_source = _compute_intraday_returns(
                intraday, ["AAPL"], "LSE", ["NYSE"],
                ref_date=date(2026, 1, 5), daily_df=daily_df,
            )
        assert returns == {}
        assert signal_source == "daily_close"


# ── _compute_bias_corrected_prediction ────────────────────────────────────────

def _history_row(predicted_change_pct, actual_change_pct, holdings_price=None, regression_price=None, actual_open=100.0):
    return {
        "predicted_change_pct": predicted_change_pct,
        "actual_change_pct": actual_change_pct,
        "holdings_predicted_price": holdings_price,
        "regression_predicted_price": regression_price,
        "last_etf_close": 100.0,
        "actual_open": actual_open,
    }


class TestComputeBiasCorrectedPrediction:
    def test_returns_none_below_history_threshold(self):
        with patch("ml.etf_predictor_engine.get_recent_prediction_errors", return_value=[_history_row(1.0, 2.0)]):
            result = _compute_bias_corrected_prediction(1, "next_open", 1.0, 100.0)
        assert result is None

    def test_shifts_prediction_by_mean_signed_error(self):
        # predicted always 1% low vs actual → mean signed error = +1.0 → correction adds 1%
        history = [_history_row(1.0, 2.0) for _ in range(_MIN_HISTORY_FOR_CALIBRATION)]
        with patch("ml.etf_predictor_engine.get_recent_prediction_errors", return_value=history):
            result = _compute_bias_corrected_prediction(1, "next_open", 1.0, 100.0)
        assert result is not None
        assert abs(result["change_pct"] - 2.0) < 0.01
        assert abs(result["price"] - 102.0) < 0.01


# ── _compute_blended_prediction ───────────────────────────────────────────────

class TestComputeBlendedPrediction:
    def test_returns_none_when_no_engines_available(self):
        result = _compute_blended_prediction(1, "next_open", None, None, 100.0)
        assert result is None

    def test_falls_back_to_single_engine_when_only_one_available(self):
        holdings = {"predicted_price": 101.0, "predicted_change_pct": 1.0}
        result = _compute_blended_prediction(1, "next_open", holdings, None, 100.0)
        assert result == {"price": 101.0, "change_pct": 1.0}

    def test_even_split_without_enough_history(self):
        holdings = {"predicted_price": 102.0, "predicted_change_pct": 2.0}
        regression = {"predicted_price": 100.0, "predicted_change_pct": 0.0}
        with patch("ml.etf_predictor_engine.get_recent_prediction_errors", return_value=[]):
            result = _compute_blended_prediction(1, "next_open", holdings, regression, 100.0)
        assert abs(result["change_pct"] - 1.0) < 0.01  # (2.0 + 0.0) / 2

    def test_weights_toward_more_accurate_engine_once_history_exists(self):
        holdings = {"predicted_price": 102.0, "predicted_change_pct": 2.0}
        regression = {"predicted_price": 100.0, "predicted_change_pct": 0.0}
        # Holdings engine has been consistently near-perfect; regression has been way off.
        history = [
            _history_row(2.0, 2.0, holdings_price=102.0, regression_price=90.0, actual_open=102.0)
            for _ in range(_MIN_HISTORY_FOR_CALIBRATION)
        ]
        with patch("ml.etf_predictor_engine.get_recent_prediction_errors", return_value=history):
            result = _compute_blended_prediction(1, "next_open", holdings, regression, 100.0)
        # Holdings (near-zero MAE) should dominate the blend, pulling the result close to 2.0%
        assert result["change_pct"] > 1.5


# ── fill_actuals_for_config ────────────────────────────────────────────────────

def _make_config(etf_ticker="FBAK.L"):
    cid = _db.create_etf_predictor_config(
        name="Backfill Test", etf_ticker=etf_ticker,
        constituents=[{"ticker": "A", "weight": 1.0}],
    )
    return cid


def _seed_prediction(cid, target_date, prediction_type):
    _db.log_etf_prediction(cid, {
        "predicted_price": 100.0,
        "predicted_change_pct": 1.0,
        "last_etf_close": 99.0,
        "signal_source": "daily_close",
        "data_source": "holdings",
        "fx_rate": 1.0,
        "holdings_engine": {"predicted_price": 100.0},
        "regression_engine": None,
        "constituent_snapshot": "[]",
        "as_of_utc": f"{target_date} 10:00 UTC",
        "next_open_date": target_date,
        "prediction_type": prediction_type,
    })


def _actual_open(cid, target_date, prediction_type):
    conn = _db.get_connection()
    try:
        row = conn.execute(
            "SELECT actual_open FROM etf_predictor_predictions "
            "WHERE config_id=? AND target_date=? AND prediction_type=?",
            (cid, target_date, prediction_type)
        ).fetchone()
        return row["actual_open"] if row else None
    finally:
        conn.close()


@pytest.mark.db
class TestFillActualsForConfig:
    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM etf_predictor_predictions WHERE config_id IN "
                         "(SELECT id FROM etf_predictor_configs WHERE name='Backfill Test')")
            conn.execute("DELETE FROM etf_predictor_configs WHERE name='Backfill Test'")
            conn.commit()
        finally:
            conn.close()

    def test_backfills_every_day_not_just_the_latest(self):
        cid = _make_config()
        _seed_prediction(cid, "2020-01-03", "us_open_impact")
        _seed_prediction(cid, "2020-01-04", "us_open_impact")

        idx = pd.to_datetime(["2020-01-03", "2020-01-04"])
        df = pd.DataFrame({"Open": [100.0, 101.0], "Close": [100.5, 101.5]}, index=idx)

        with patch("ml.etf_predictor_engine.detect_etf_info", return_value={"exchange": "LSE", "currency": "GBP", "name": "FBAK.L"}), \
             patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value={"FBAK.L": df}), \
             patch("ml.etf_predictor_engine.time_engine.is_market_open", return_value=False):
            fill_actuals_for_config(cid)

        # A single missed post-job on 01-03 must not strand it once a later run catches up.
        assert _actual_open(cid, "2020-01-03", "us_open_impact") == pytest.approx(100.5)
        assert _actual_open(cid, "2020-01-04", "us_open_impact") == pytest.approx(101.5)

    def test_skips_still_forming_close_while_exchange_open(self):
        cid = _make_config()
        today_str = datetime.now(timezone.utc).date().isoformat()
        _seed_prediction(cid, today_str, "us_open_impact")

        idx = pd.to_datetime([today_str])
        df = pd.DataFrame({"Open": [100.0], "Close": [102.0]}, index=idx)

        with patch("ml.etf_predictor_engine.detect_etf_info", return_value={"exchange": "LSE", "currency": "GBP", "name": "FBAK.L"}), \
             patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value={"FBAK.L": df}), \
             patch("ml.etf_predictor_engine.time_engine.is_market_open", return_value=True):
            fill_actuals_for_config(cid)

        # Exchange still open → today's Close is a partial/in-progress bar, must stay unfilled.
        assert _actual_open(cid, today_str, "us_open_impact") is None

    def test_fills_todays_close_once_exchange_has_closed(self):
        cid = _make_config()
        today_str = datetime.now(timezone.utc).date().isoformat()
        _seed_prediction(cid, today_str, "us_open_impact")

        idx = pd.to_datetime([today_str])
        df = pd.DataFrame({"Open": [100.0], "Close": [102.0]}, index=idx)

        with patch("ml.etf_predictor_engine.detect_etf_info", return_value={"exchange": "LSE", "currency": "GBP", "name": "FBAK.L"}), \
             patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value={"FBAK.L": df}), \
             patch("ml.etf_predictor_engine.time_engine.is_market_open", return_value=False):
            fill_actuals_for_config(cid)

        assert _actual_open(cid, today_str, "us_open_impact") == pytest.approx(102.0)


@pytest.mark.db
class TestSharedPrefetchAvoidsDuplicateFetch:
    """The /etf-predictor/{id} page used to trigger 3 separate daily fetches and 2 separate
    intraday fetches per load; fetch_shared_prediction_data() plus optional daily_df/
    intraday_data params on the three consumers collapse that to one fetch each."""

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM etf_predictor_predictions WHERE config_id IN "
                         "(SELECT id FROM etf_predictor_configs WHERE name='Backfill Test')")
            conn.execute("DELETE FROM etf_predictor_configs WHERE name='Backfill Test'")
            conn.commit()
        finally:
            conn.close()

    def _daily_df(self):
        idx = pd.date_range("2026-01-01", periods=10)
        return pd.DataFrame({"FBAK.L": [100.0 + i for i in range(10)], "A": [50.0 + i for i in range(10)]}, index=idx)

    def test_fetch_shared_prediction_data_fetches_each_source_once(self):
        cid = _make_config()
        config = _db.get_etf_predictor_config(cid)
        daily = self._daily_df()

        with patch("ml.etf_predictor_engine.detect_fx_pair", return_value=None), \
             patch("ml.etf_predictor_engine._fetch_constituent_closes", return_value=daily) as mock_daily, \
             patch("ml.etf_predictor_engine._fetch_intraday_data", return_value={}) as mock_intraday:
            df, intraday = fetch_shared_prediction_data(config)

        mock_daily.assert_called_once()
        mock_intraday.assert_called_once()
        assert df.equals(daily)
        assert intraday == {}

    def test_run_prediction_skips_refetch_when_data_prefetched(self):
        cid = _make_config()
        daily = self._daily_df()

        with patch("ml.etf_predictor_engine.detect_fx_pair", return_value=None), \
             patch("ml.etf_predictor_engine._fetch_constituent_closes") as mock_daily, \
             patch("ml.etf_predictor_engine._fetch_intraday_data") as mock_intraday:
            run_prediction(cid, daily_df=daily, intraday_data={})

        mock_daily.assert_not_called()
        mock_intraday.assert_not_called()

    def test_get_etf_correlation_data_skips_refetch_when_daily_df_prefetched(self):
        cid = _make_config()
        config = _db.get_etf_predictor_config(cid)
        daily = self._daily_df()

        with patch("ml.etf_predictor_engine.yahoo_engine.get_price_history") as mock_fetch:
            result = get_etf_correlation_data(config, days=5, daily_df=daily)

        mock_fetch.assert_not_called()
        assert not result["normalized_df"].empty

    def test_get_etf_intraday_overlay_data_skips_refetch_when_prefetched(self):
        cid = _make_config()
        config = _db.get_etf_predictor_config(cid)
        daily = self._daily_df()

        with patch("ml.etf_predictor_engine.yahoo_engine.get_intraday") as mock_intraday, \
             patch("ml.etf_predictor_engine.yahoo_engine.get_price_history") as mock_daily:
            result = get_etf_intraday_overlay_data(config, intraday_data={}, daily_df=daily)

        mock_intraday.assert_not_called()
        mock_daily.assert_not_called()
        assert result["etf_last_close"] == pytest.approx(daily["FBAK.L"].iloc[-1])


class TestGetEtfRecentCloses:
    def _daily(self):
        idx = pd.date_range("2026-01-01", periods=30)
        return pd.DataFrame({"FBAK.L": [100.0 + i for i in range(30)], "A": [50.0] * 30}, index=idx)

    def test_uses_daily_df_without_touching_parquet(self):
        with patch("ml.etf_predictor_engine.load_daily_close") as mock_load:
            closes = get_etf_recent_closes("FBAK.L", self._daily(), n=25)

        mock_load.assert_not_called()
        assert len(closes) == 25
        assert closes.iloc[-1] == 129.0

    def test_falls_back_to_cached_parquet_when_daily_df_missing(self):
        fallback = pd.Series([1.0, 2.0])
        with patch("ml.etf_predictor_engine.load_daily_close", return_value=fallback) as mock_load:
            closes = get_etf_recent_closes("FBAK.L", None, n=25)

        mock_load.assert_called_once_with("FBAK.L", cache_only=True, tail=25)
        assert closes is fallback

    def test_falls_back_when_etf_column_absent_or_empty(self):
        daily = self._daily().drop(columns="FBAK.L")
        with patch("ml.etf_predictor_engine.load_daily_close", return_value=None) as mock_load:
            assert get_etf_recent_closes("FBAK.L", daily) is None
        mock_load.assert_called_once()


def _closes(values):
    return pd.DataFrame({"Close": values}, index=pd.date_range("2026-01-01", periods=len(values)))


class TestFindTickersWithoutData:
    def test_returns_tickers_yahoo_gave_no_closes_for(self):
        frames = {"A": _closes([1.0, 2.0]), "B": _closes([float("nan"), float("nan")])}
        with patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value=frames) as mock_fetch:
            assert find_tickers_without_data(["A", "B", "SES.PA", "A"]) == ["B", "SES.PA"]

        mock_fetch.assert_called_once_with(["A", "B", "SES.PA"], period="65d", interval="1d")

    def test_all_present_returns_empty_list(self):
        with patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value={"A": _closes([1.0])}):
            assert find_tickers_without_data(["A"]) == []

    def test_no_answer_at_all_is_inconclusive_not_every_ticker_missing(self):
        with patch("ml.etf_predictor_engine.yahoo_engine.get_price_history", return_value={}):
            assert find_tickers_without_data(["A", "B"]) is None

    def test_empty_input_makes_no_yahoo_call(self):
        with patch("ml.etf_predictor_engine.yahoo_engine.get_price_history") as mock_fetch:
            assert find_tickers_without_data([]) == []

        mock_fetch.assert_not_called()


@pytest.mark.db
class TestConstituentWithoutDataWarning:
    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM etf_predictor_predictions WHERE config_id IN "
                         "(SELECT id FROM etf_predictor_configs WHERE name='No Data Warning Test')")
            conn.execute("DELETE FROM etf_predictor_configs WHERE name='No Data Warning Test'")
            conn.commit()
        finally:
            conn.close()

    def _config(self):
        return _db.create_etf_predictor_config(
            name="No Data Warning Test", etf_ticker="FBAK.L",
            constituents=[
                {"ticker": "A", "weight": 0.3}, {"ticker": "B", "weight": 0.3},
                {"ticker": "C", "weight": 0.3}, {"ticker": "SES.PA", "weight": 0.1},
            ],
        )

    def _daily(self, with_missing_column=True):
        idx = pd.date_range(end=datetime.now(timezone.utc).date(), periods=10)
        data = {t: [50.0 + i for i in range(10)] for t in ("FBAK.L", "A", "B", "C")}
        if not with_missing_column:
            data["SES.PA"] = [float("nan")] * 10
        return pd.DataFrame(data, index=idx)

    @pytest.mark.parametrize("with_missing_column", [True, False])
    def test_run_logs_one_warning_naming_the_ticker_and_its_weight(self, caplog, with_missing_column):
        cid = self._config()
        with patch("ml.etf_predictor_engine.detect_fx_pair", return_value=None), \
             caplog.at_level("WARNING", logger="ml.etf_predictor_engine"):
            result = run_prediction(cid, daily_df=self._daily(with_missing_column), intraday_data={})

        warnings = [r.getMessage() for r in caplog.records if "no price data for constituent" in r.getMessage()]
        assert len(warnings) == 1
        assert "SES.PA" in warnings[0] and "10.0% of weight" in warnings[0]
        assert result["status"] == "success"
        assert result["n_holdings_used"] == 3

    def test_no_warning_when_every_constituent_has_data(self, caplog):
        cid = self._config()
        daily = self._daily()
        daily["SES.PA"] = 40.0
        with patch("ml.etf_predictor_engine.detect_fx_pair", return_value=None), \
             caplog.at_level("WARNING", logger="ml.etf_predictor_engine"):
            run_prediction(cid, daily_df=daily, intraday_data={})

        assert not [r for r in caplog.records if "no price data for constituent" in r.getMessage()]

    def test_no_warning_when_the_whole_daily_fetch_came_back_empty(self, caplog):
        cid = self._config()
        with patch("ml.etf_predictor_engine.detect_fx_pair", return_value=None), \
             caplog.at_level("WARNING", logger="ml.etf_predictor_engine"):
            run_prediction(cid, daily_df=pd.DataFrame(), intraday_data={})

        assert not [r for r in caplog.records if "no price data for constituent" in r.getMessage()]
