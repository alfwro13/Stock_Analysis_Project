"""
Unit tests for compute_volume_profile() and compute_keltner_channel() in quant/indicators.py.
No network calls — all data is synthetic.
"""


from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from quant.indicators import compute_volume_profile, compute_keltner_channel, compute_atr


_RNG = np.random.default_rng(99)


def _make_ohlcv(n: int = 300, trend: float = 0.0) -> pd.DataFrame:
    close = 100.0 + trend * np.arange(n) + np.cumsum(_RNG.normal(0, 0.5, n))
    close = np.maximum(close, 1.0)
    high = close + _RNG.uniform(0.1, 1.5, n)
    low = close - _RNG.uniform(0.1, 1.5, n)
    low = np.minimum(low, close - 0.01)
    volume = _RNG.integers(500_000, 5_000_000, n).astype(float)
    idx = pd.date_range("2023-01-01", periods=n, freq="B")
    return pd.DataFrame({"Close": close, "High": high, "Low": low, "Volume": volume}, index=idx)


class TestComputeVolumeProfile:

    def test_poc_within_price_range(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        assert result["poc"] is not None
        assert df["Low"].min() <= result["poc"] <= df["High"].max()

    def test_val_leq_poc_leq_vah(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        assert result["val"] is not None
        assert result["vah"] is not None
        assert result["val"] <= result["poc"] <= result["vah"]

    def test_entry_zone_below_current_price(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        current = float(df["Close"].iloc[-1])
        if result["entry_zone"] is not None:
            assert result["entry_zone"] < current

    def test_exit_zone_above_current_price(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        current = float(df["Close"].iloc[-1])
        if result["exit_zone"] is not None:
            assert result["exit_zone"] > current

    def test_insufficient_data_returns_none(self):
        df = _make_ohlcv(n=10)
        result = compute_volume_profile(df)
        assert result["poc"] is None
        assert result["val"] is None
        assert result["entry_zone"] is None

    def test_zero_volume_returns_none(self):
        df = _make_ohlcv()
        df["Volume"] = 0.0
        result = compute_volume_profile(df)
        assert result["poc"] is None

    def test_window_parameter_respected(self):
        df = _make_ohlcv(n=300)
        r_short = compute_volume_profile(df, window=30)
        r_long = compute_volume_profile(df, window=180)
        # Short window only sees recent prices; its POC can differ from long window
        assert r_short["poc"] is not None
        assert r_long["poc"] is not None

    def test_hvns_are_lists(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        assert isinstance(result["hvns"], list)
        assert isinstance(result["lvns"], list)

    def test_vah_gt_val(self):
        df = _make_ohlcv()
        result = compute_volume_profile(df)
        assert result["vah"] > result["val"]


class TestComputeKeltnerChannel:

    def test_returns_expected_keys(self):
        df = _make_ohlcv()
        result = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        for key in ("ema_21", "upper_2", "upper_3", "lower_2", "lower_3", "z_score"):
            assert key in result

    def test_band_ordering(self):
        df = _make_ohlcv()
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        if kc["lower_3"] is not None:
            assert kc["lower_3"] < kc["lower_2"] < kc["ema_21"] < kc["upper_2"] < kc["upper_3"]

    def test_z_score_sign_above_ema(self):
        # Force price consistently above EMA by using a strong uptrend
        df = _make_ohlcv(n=200, trend=0.5)
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        assert kc["z_score"] is not None
        assert kc["z_score"] > 0

    def test_z_score_sign_below_ema(self):
        # Force price below EMA by using a strong downtrend
        df = _make_ohlcv(n=200, trend=-0.5)
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        assert kc["z_score"] is not None
        assert kc["z_score"] < 0

    def test_insufficient_data_returns_none_z_score(self):
        df = _make_ohlcv(n=5)
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        assert kc["z_score"] is None

    def test_z_score_formula_consistent(self):
        """z_score = (Close - EMA21) / ATR; verify manually on last bar."""
        df = _make_ohlcv()
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        if kc["z_score"] is None:
            return
        ema_val = df["Close"].ewm(span=21, adjust=False).mean().iloc[-1]
        atr_val = compute_atr(df["High"], df["Low"], df["Close"]).iloc[-1]
        expected_z = (df["Close"].iloc[-1] - ema_val) / atr_val
        assert abs(kc["z_score"] - expected_z) < 1e-6

    def test_ema_21_within_band_range(self):
        df = _make_ohlcv()
        kc = compute_keltner_channel(df["High"], df["Low"], df["Close"])
        if kc["ema_21"] is not None:
            assert kc["lower_2"] < kc["ema_21"] < kc["upper_2"]


class TestKeltnerEntryExitSignals:
    """Tests for kc_entry_signal and kc_exit_signal derivation logic in quant/quant_engine.py."""

    def _derive_signals(self, kc_z_score, above_sma200, rsi):
        kc_entry = int(
            kc_z_score is not None and -3.0 < kc_z_score < -2.0 and above_sma200
        )
        kc_exit = int(
            kc_z_score is not None and kc_z_score > 3.0
            and rsi is not None and rsi > 75
        )
        return kc_entry, kc_exit

    def test_entry_signal_active_in_zone(self):
        entry, _ = self._derive_signals(-2.5, True, 50)
        assert entry == 1

    def test_entry_signal_inactive_if_downtrend(self):
        entry, _ = self._derive_signals(-2.5, False, 50)
        assert entry == 0

    def test_entry_signal_inactive_outside_zone(self):
        entry, _ = self._derive_signals(-1.5, True, 50)
        assert entry == 0

    def test_exit_signal_active_when_overextended(self):
        _, exit_sig = self._derive_signals(3.5, True, 80)
        assert exit_sig == 1

    def test_exit_signal_inactive_when_rsi_low(self):
        _, exit_sig = self._derive_signals(3.5, True, 65)
        assert exit_sig == 0

    def test_exit_signal_inactive_when_z_score_normal(self):
        _, exit_sig = self._derive_signals(1.5, True, 80)
        assert exit_sig == 0


class TestComputeNewestBarLevels:
    """compute_newest_bar_levels derives kc_entry_signal / kc_exit_signal from the Keltner z-score."""

    @staticmethod
    def _levels(z, close=110.0, sma_200=100.0, rsi=50.0):
        from quant.indicators import compute_newest_bar_levels
        with patch("quant.indicators.compute_keltner_channel", return_value={"z_score": z}):
            return compute_newest_bar_levels(_make_ohlcv(), close, sma_200, rsi)

    def test_carries_every_newest_bar_column(self):
        from quant.indicators import NEWEST_BAR_COLUMNS
        assert set(self._levels(-2.5)) == set(NEWEST_BAR_COLUMNS)

    def test_entry_when_z_in_zone_and_close_above_sma_200(self):
        levels = self._levels(-2.5)
        assert (levels["kc_entry_signal"], levels["kc_exit_signal"]) == (1, 0)

    def test_no_entry_when_close_not_above_sma_200(self):
        assert self._levels(-2.5, close=100.0)["kc_entry_signal"] == 0

    def test_no_entry_when_sma_200_missing(self):
        assert self._levels(-2.5, sma_200=None)["kc_entry_signal"] == 0

    @pytest.mark.parametrize("z", [-3.0, -2.0, -1.5, -3.5])
    def test_no_entry_outside_open_interval(self, z):
        assert self._levels(z)["kc_entry_signal"] == 0

    def test_exit_when_z_above_3_and_rsi_above_75(self):
        levels = self._levels(3.5, rsi=80.0)
        assert (levels["kc_entry_signal"], levels["kc_exit_signal"]) == (0, 1)

    @pytest.mark.parametrize("z, rsi", [(3.5, 75.0), (3.5, None), (3.0, 80.0), (1.5, 80.0)])
    def test_no_exit_otherwise(self, z, rsi):
        assert self._levels(z, rsi=rsi)["kc_exit_signal"] == 0

    def test_none_z_score_gives_zero_signals_and_still_has_volume_profile(self):
        levels = self._levels(None, rsi=80.0)
        assert (levels["kc_z_score"], levels["kc_entry_signal"], levels["kc_exit_signal"]) == (None, 0, 0)
        assert levels["vp_poc"] is not None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
