"""
compute_true_range / compute_bollinger_bands /
compute_keltner_channel_series (quant/indicators.py), added for the Volatility Squeeze and NR4/NR7
Narrow Range Pattern Detection families.
"""


import numpy as np
import pandas as pd
import pytest

from constants import DEAD_QUOTE_LOOKBACK_BARS, DEAD_QUOTE_MIN_BARS
from quant.indicators import compute_true_range, compute_bollinger_bands, compute_keltner_channel_series, compute_quant_indicator_frame, dead_quote_start, lasting_price_jumps, looks_like_unadjusted_split


def _make_ohlcv(n: int = 100, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    high = close + rng.uniform(0.1, 2.0, n)
    low = close - rng.uniform(0.1, 2.0, n)
    idx = pd.date_range("2022-01-01", periods=n, freq="B")
    return pd.DataFrame({"Close": close, "High": high, "Low": low}, index=idx)


class TestUnadjustedSplit:
    @staticmethod
    def _jump(ratio, volume_after, bars=60, at=30):
        close = [10.0] * at + [10.0 * ratio] * (bars - at)
        return pd.DataFrame({"Close": close, "Volume": [100_000.0] * at + [volume_after] * (bars - at)},
                            index=pd.date_range("2026-06-01", periods=bars, freq="B"))

    @pytest.mark.parametrize("ratio, volume_after, expected", [
        (10.0, 10_000.0, True),     # the share count fell with the price rise
        (10.0, 900_000.0, False),   # a real move draws volume
        (57.0, 900_000.0, True),    # no real one-day move is this large
        (2.9, 10_000.0, False),
        (0.1, 10_000.0, False),     # downward: not a reverse split
    ])
    def test_verdict(self, ratio, volume_after, expected):
        assert looks_like_unadjusted_split(self._jump(ratio, volume_after)) is expected

    def test_a_one_day_spike_is_not_a_lasting_jump(self):
        df = self._jump(1.0, 100_000.0)
        df.iloc[40, 0] = 80.0
        assert lasting_price_jumps(df["Close"]) == []

    def test_a_jump_on_the_newest_bar_counts_and_one_before_the_window_does_not(self):
        assert lasting_price_jumps(self._jump(10.0, 1.0, bars=31)["Close"]) == [(30, 10.0)]
        assert lasting_price_jumps(self._jump(10.0, 1.0, bars=400)["Close"]) == []

    @pytest.mark.parametrize("after, flagged", [(31, True), (251, True), (252, True), (253, False)])
    def test_flag_stays_on_while_the_momentum_base_lies_before_the_jump(self, after, flagged):
        df = self._jump(10.0, 10_000.0, bars=300 + after, at=300).assign(High=lambda d: d["Close"], Low=lambda d: d["Close"])
        momentum = compute_quant_indicator_frame(df)["mom_12m_skip1m"].iloc[-1]
        assert looks_like_unadjusted_split(df) is flagged
        assert bool(momentum > 1.0) is (flagged and after > 21)

    def test_the_whole_series_is_read_without_a_window(self):
        close = self._jump(10.0, 1.0, bars=400)["Close"]
        assert lasting_price_jumps(close, window=None) == [(30, 10.0)]

    def test_empty_and_zero_closes(self):
        assert lasting_price_jumps(pd.Series(dtype=float)) == []
        assert lasting_price_jumps(pd.Series([0.0] * 10 + [5.0] * 10)) == []


class TestComputeTrueRange:
    def test_matches_wilders_definition_bar_by_bar(self):
        df = _make_ohlcv()
        tr = compute_true_range(df["High"], df["Low"], df["Close"])
        prev_close = df["Close"].shift(1)
        expected = pd.concat([
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ], axis=1).max(axis=1)
        pd.testing.assert_series_equal(tr, expected, check_names=False)

    def test_first_bar_falls_back_to_high_minus_low(self):
        """No prior close on the first bar -> both gap terms are NaN, so max(skipna=True)
        falls back to the plain high-low range for that one bar."""
        df = _make_ohlcv()
        tr = compute_true_range(df["High"], df["Low"], df["Close"])
        assert tr.iloc[0] == pytest.approx(float(df["High"].iloc[0] - df["Low"].iloc[0]))

    def test_gap_up_inflates_range_beyond_high_minus_low(self):
        high = pd.Series([10.0, 10.5])
        low = pd.Series([9.0, 10.0])
        close = pd.Series([9.5, 10.2])
        tr = compute_true_range(high, low, close)
        # Bar 1: H-L=0.5, but gapped up from prior close 9.5 -> |10.5-9.5|=1.0 dominates.
        assert tr.iloc[1] == pytest.approx(1.0)


class TestComputeBollingerBands:
    def test_upper_above_mid_above_lower(self):
        df = _make_ohlcv()
        bb = compute_bollinger_bands(df["Close"], window=20, num_std=2.0)
        valid = bb["mid"].notna()
        assert (bb["upper"][valid] >= bb["mid"][valid]).all()
        assert (bb["mid"][valid] >= bb["lower"][valid]).all()

    def test_wider_std_widens_bands(self):
        df = _make_ohlcv()
        narrow = compute_bollinger_bands(df["Close"], window=20, num_std=1.0)
        wide = compute_bollinger_bands(df["Close"], window=20, num_std=3.0)
        valid = narrow["upper"].notna()
        assert (wide["upper"][valid] >= narrow["upper"][valid]).all()
        assert (wide["lower"][valid] <= narrow["lower"][valid]).all()

    def test_flat_price_collapses_bands_to_mid(self):
        flat = pd.Series([100.0] * 30)
        bb = compute_bollinger_bands(flat, window=20, num_std=2.0)
        valid = bb["mid"].notna()
        assert (bb["upper"][valid] == bb["mid"][valid]).all()
        assert (bb["lower"][valid] == bb["mid"][valid]).all()


class TestComputeKeltnerChannelSeries:
    def test_upper_above_mid_above_lower(self):
        df = _make_ohlcv()
        kc = compute_keltner_channel_series(df["High"], df["Low"], df["Close"], ema_period=20, atr_window=20, multiplier=1.5)
        valid = kc["mid"].notna() & kc["upper"].notna()
        assert (kc["upper"][valid] >= kc["mid"][valid]).all()
        assert (kc["mid"][valid] >= kc["lower"][valid]).all()

    def test_higher_multiplier_widens_bands(self):
        df = _make_ohlcv()
        narrow = compute_keltner_channel_series(df["High"], df["Low"], df["Close"], multiplier=1.0)
        wide = compute_keltner_channel_series(df["High"], df["Low"], df["Close"], multiplier=3.0)
        valid = narrow["upper"].notna()
        assert (wide["upper"][valid] >= narrow["upper"][valid]).all()
        assert (wide["lower"][valid] <= narrow["lower"][valid]).all()

    def test_mid_is_ema_of_close(self):
        df = _make_ohlcv()
        kc = compute_keltner_channel_series(df["High"], df["Low"], df["Close"], ema_period=20)
        # The ta library requires a full window of history before emitting a value
        # (min_periods=window), unlike a bare .ewm() call which starts from bar 0.
        expected_ema = df["Close"].ewm(span=20, min_periods=20, adjust=False).mean()
        pd.testing.assert_series_equal(kc["mid"], expected_ema, check_names=False)


class TestDeadQuoteStart:
    @staticmethod
    def _frame(closes, volumes):
        index = pd.bdate_range("2026-01-05", periods=len(closes))
        return pd.DataFrame({"Close": closes, "Volume": volumes}, index=index, dtype=float)

    def test_a_dead_quote_that_ends_the_history_or_ended_recently_is_found(self):
        dead = [264.98] * DEAD_QUOTE_MIN_BARS
        closes, volumes = [250.0 + i for i in range(10)] + dead, [100.0] * 10 + [0.0] * len(dead)
        assert dead_quote_start(self._frame(closes, volumes)) == 10
        assert dead_quote_start(self._frame(closes + [451.86, 451.64, 635.75], volumes + [0.0, 111.0, 51.0])) == 10

    def test_it_lifts_once_enough_bars_follow(self):
        def after(bars):
            return self._frame([264.98] * 30 + [600.0 + i for i in range(bars)], [0.0] * 30 + [50.0] * bars)
        assert dead_quote_start(after(DEAD_QUOTE_LOOKBACK_BARS)) == 0
        assert dead_quote_start(after(DEAD_QUOTE_LOOKBACK_BARS + 1)) is None

    def test_a_short_run_moving_quotes_and_traded_flat_closes_are_not_dead(self):
        n = DEAD_QUOTE_MIN_BARS
        assert dead_quote_start(self._frame([10.0 + i for i in range(20)] + [5.0] * (n - 1), [9.0] * 20 + [0.0] * (n - 1))) is None
        assert dead_quote_start(self._frame([1.2 + i / 1000 for i in range(60)], [0.0] * 60)) is None
        assert dead_quote_start(self._frame([10.0] * 60, [7.0] * 60)) is None
