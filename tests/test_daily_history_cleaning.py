"""Unit-flip rescale and listing-break trim of the daily-history writer, and the one-time cleanup of stored bars.

Series shapes follow bars seen on prod: Yahoo quoting a pence ETF's flat zero-volume bars in pounds (UIGB.L, JRDZ.L, GGOV.L),
and a reissued symbol (BCE.L) whose earlier company's bars precede a 1,000x jump.
"""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import daily_history_writer as writer
import sqlite3
from data_sources import bar_fills, recent_bars
from db import schema as db_schema
from db.database import get_connection
from ops import price_repair_engine
from ops.price_repair_engine import PriceRepairError, clean_stored_bar_artifacts, delete_misdated_quant_rows

pytestmark = pytest.mark.restore_tables("quant_signals", "data_migrations", "daily_history_cuts")


def _bars(closes, volume=0.0, start="2026-01-05"):
    closes = np.asarray(closes, float)
    index = pd.bdate_range(start, periods=len(closes))
    volumes = np.broadcast_to(np.asarray(volume, float), closes.shape)
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": volumes}, index=index,
    )


def _pence(n, base=2300.0):
    return [base + i for i in range(n)]


class TestFixUnitFlips:
    @pytest.mark.parametrize("paid, kept", [(3486.3, 34.863), (34.863, 34.863)], ids=["in the bar's unit", "already in pence"])
    def test_a_dividend_follows_its_rescaled_bar(self, paid, kept):
        df = pd.DataFrame({"Close": [184000.0] * 30 + [1840.0] * 30, "Dividends": 0.0}, index=pd.bdate_range("2026-01-01", periods=60))
        df.iloc[10, 1] = paid
        out = writer.fix_unit_flips("ZZWOOD.L", df)
        assert out["Close"].tolist() == [1840.0] * 60 and out["Dividends"].iloc[10] == pytest.approx(kept)

    def test_rescales_a_flipped_run_between_two_correct_runs(self):
        df = _bars(_pence(30) + [23.3, 23.4, 23.5] + _pence(30, 2330.0))
        fixed = writer.fix_unit_flips("UIGB.L", df)
        assert fixed["Close"].between(2300, 2400).all()
        assert fixed["Close"].iloc[30:33].tolist() == pytest.approx([2330.0, 2340.0, 2350.0])
        assert df["Close"].iloc[30] == pytest.approx(23.3)

    def test_scales_open_high_low_with_close_and_leaves_volume(self):
        df = _bars(_pence(30) + [23.3] + _pence(30, 2330.0), volume=7.0)
        df.loc[df.index[30], ["Open", "High", "Low"]] = [23.2, 23.5, 23.1]
        fixed = writer.fix_unit_flips("UIGB.L", df)
        assert fixed.iloc[30][["Open", "High", "Low", "Close"]].tolist() == pytest.approx([2320.0, 2350.0, 2310.0, 2330.0])
        assert (fixed["Volume"] == 7.0).all()

    def test_pound_runs_are_scaled_up_when_pence_is_the_unit_of_the_latest_run(self):
        df = _bars([23.0 + i / 10 for i in range(30)] + _pence(5) + [23.3] * 3 + _pence(25))
        fixed = writer.fix_unit_flips("LIVE.L", df)
        assert fixed["Close"].between(2200, 2600).all()
        assert fixed["Close"].iloc[0] == pytest.approx(2300.0)

    def test_trailing_short_run_of_a_series_that_flipped_both_ways_follows_the_majority(self):
        df = _bars(_pence(20) + [23.0] * 3 + _pence(20, 2320.0) + [23.5, 23.6])
        fixed = writer.fix_unit_flips("JRDZ.L", df)
        assert fixed["Close"].iloc[-2:].tolist() == pytest.approx([2350.0, 2360.0])
        assert fixed["Close"].between(2200, 2400).all()

    def test_history_follows_the_unit_of_a_long_latest_run(self):
        df = _bars([11.0 + i / 100 for i in range(100)] + _pence(100, 1100.0))
        fixed = writer.fix_unit_flips("ICLA.L", df)
        assert fixed["Close"].iloc[0] == pytest.approx(1100.0)
        assert fixed["Close"].iloc[-1] == pytest.approx(1199.0)

    def test_a_short_final_run_after_a_one_way_step_is_left_alone(self):
        df = _bars(_pence(60) + [23.3] * 3)
        assert writer.fix_unit_flips("NEW.L", df) is df

    def test_only_lse_tickers_are_touched(self):
        df = _bars(_pence(30) + [23.3] + _pence(30, 2330.0))
        assert writer.fix_unit_flips("AAPL", df) is df
        assert writer.fix_unit_flips("^FTSE", df) is df

    def test_steps_outside_the_flip_range_are_left_alone(self):
        for ratio in (50.0, 562.0, 1 / 562.0):
            df = _bars(_pence(30, 20.0) + [49.0 * ratio] * 30)
            assert writer.fix_unit_flips("3BSR.L", df) is df

    def test_short_and_degenerate_frames_pass_through(self):
        two_bars = _bars([2300.0, 23.0])
        assert writer.fix_unit_flips("UIGB.L", two_bars) is two_bars
        df = _bars([2300.0, 0.0, 2310.0, 2320.0])
        assert writer.fix_unit_flips("UIGB.L", df) is df


class TestTrimListingBreak:
    def _listing(self, zero_bars=10):
        old_company = _bars([0.004] * 30, volume=1_000_000.0)
        stale = _bars([0.004] * zero_bars, volume=0.0, start="2026-02-16")
        listed = _bars([4.15 + i / 100 for i in range(20)], volume=1_300_000.0, start="2026-03-02")
        return pd.concat([old_company, stale, listed]), len(old_company) + zero_bars

    def test_drops_bars_before_a_jump_that_follows_stale_zero_volume_prints(self):
        df, first = self._listing()
        trimmed = writer.trim_listing_break("TEST", df)
        assert len(trimmed) == len(df) - first
        assert trimmed["Close"].iloc[0] == pytest.approx(4.15)

    def test_a_jump_after_only_a_few_zero_volume_bars_is_kept(self):
        df, _ = self._listing(zero_bars=writer.LISTING_BREAK_MIN_ZERO_VOLUME_BARS - 1)
        assert writer.trim_listing_break("TEST", df) is df

    def test_a_jump_inside_the_unit_flip_range_is_not_a_listing_break(self):
        df = pd.concat([_bars([40.0] * 10, volume=0.0), _bars([4000.0] * 10, volume=500.0, start="2026-02-02")])
        assert writer.trim_listing_break("TEST", df) is df

    def test_stale_prints_without_a_jump_are_kept(self):
        df = _bars([0.0024] * 40, volume=0.0)
        assert writer.trim_listing_break("TEST", df) is df

    def test_the_last_break_wins(self):
        first, _ = self._listing()
        second = _bars([900.0 + i for i in range(10)], volume=0.0, start="2026-04-06")
        third = _bars([0.9 + i / 100 for i in range(10)], volume=800.0, start="2026-04-20")
        trimmed = writer.trim_listing_break("TEST", pd.concat([first, second, third]))
        assert trimmed["Close"].iloc[0] == pytest.approx(0.9)

    def test_fx_frames_with_no_volume_are_never_trimmed(self):
        df = _bars(list(np.linspace(1.2, 1.3, 40)), volume=0.0)
        assert writer.trim_listing_break("TEST", df) is df


class TestDropOffScaleBars:
    """Shapes seen on prod: a London day without a trade sent as one flat zero-volume bar in another currency's scale (IQEX.L, TRSG.L, ESJS.L)."""

    def _with_spike(self, after, spike=603.22, spike_volume=0.0):
        volumes = [100.0] * 5 + [spike_volume] + [100.0] * len(after)
        return _bars([512.0, 508.0, 509.0, 504.0, 506.0, spike, *after], volume=volumes)

    def test_a_spike_the_next_bar_reverts_is_dropped(self):
        df = self._with_spike([517.0, 515.0])
        assert writer.drop_off_scale_bars("IQEX.L", df)["Close"].tolist() == [512.0, 508.0, 509.0, 504.0, 506.0, 517.0, 515.0]

    def test_the_newest_bar_is_held_back_until_the_next_one_confirms_it(self):
        assert writer.drop_off_scale_bars("ESJS.L", self._with_spike([]))["Close"].iloc[-1] == 506.0
        confirmed = self._with_spike([605.0])
        assert writer.drop_off_scale_bars("ESJS.L", confirmed) is confirmed

    def test_an_untraded_bar_after_a_dropped_spike_is_judged_against_the_last_good_close(self):
        df = _bars([500.0, 502.0, 670.0, 503.0, 504.0], volume=[10.0, 10.0, 0.0, 0.0, 10.0])
        assert writer.drop_off_scale_bars("XWMS.L", df)["Close"].tolist() == [500.0, 502.0, 503.0, 504.0]

    @pytest.mark.parametrize("ticker", ["^VIX", "SPIKE", "SAP.DE"])
    def test_only_london_tickers_are_cleaned(self, ticker):
        df = self._with_spike([517.0])
        assert writer.drop_off_scale_bars(ticker, df) is df

    def test_a_traded_spike_is_dropped_once_the_next_traded_bar_is_back(self):
        """LCJP.L, 18 Dec 2026: 39.62 between 19.17 and 19.47, with ordinary volume."""
        df = _bars([19.4, 19.17, 39.62, 19.47], volume=[60_000.0, 53_000.0, 99_205.0, 80_000.0])
        assert writer.drop_off_scale_bars("LCJP.L", df)["Close"].tolist() == [19.4, 19.17, 19.47]

    def test_a_traded_move_below_its_own_limit_is_kept(self):
        """SSLN.L: silver really fell and rose by this much, in flat traded bars."""
        df = self._with_spike([517.0], spike=506.0 * 1.24, spike_volume=5.0)
        assert writer.drop_off_scale_bars("SSLN.L", df) is df

    def test_a_trade_between_stale_untraded_quotes_is_kept(self):
        """ROSE.L: 607 is the dead quote and 282 the real price, which the next trade confirms."""
        df = _bars([607.0, 607.0, 282.0, 607.0, 348.0], volume=[1_000.0, 1_100.0, 792_383.0, 0.0, 5_000.0])
        assert 282.0 in writer.drop_off_scale_bars("ROSE.L", df)["Close"].tolist()

    def test_a_traded_level_that_lasts_is_kept(self):
        df = self._with_spike([660.0, 655.0], spike=660.0, spike_volume=5.0)
        assert writer.drop_off_scale_bars("PRM.L", df) is df

    def test_a_newest_traded_spike_is_held_back(self):
        df = self._with_spike([], spike=660.0, spike_volume=5.0)
        assert writer.drop_off_scale_bars("LCJP.L", df)["Close"].iloc[-1] == 506.0

    def test_a_traded_spike_with_only_untraded_quotes_after_it_waits_for_a_trade(self):
        volumes = [1_000.0, 1_100.0, 792_383.0, 0.0, 5_000.0]
        confirmed = _bars([607.0, 607.0, 282.0, 607.0, 348.0], volume=volumes)
        assert 282.0 not in writer.drop_off_scale_bars("ROSE.L", confirmed.iloc[:4])["Close"].tolist()
        assert 282.0 in writer.drop_off_scale_bars("ROSE.L", confirmed)["Close"].tolist()

    def test_a_trade_between_untraded_quotes_is_kept_before_the_next_trade(self):
        df = _bars([607.0, 607.0, 282.0, 607.0], volume=[1_000.0, 0.0, 5_000.0, 0.0])
        assert 282.0 in writer.drop_off_scale_bars("ROSE.L", df)["Close"].tolist()

    def test_a_bar_of_unknown_volume_is_kept(self):
        df = self._with_spike([517.0], spike_volume=np.nan)
        assert writer.drop_off_scale_bars("IQEX.L", df) is df

    def test_a_newest_trade_after_an_untraded_bar_still_ends_a_dead_quote(self):
        df = pd.concat([_bars([264.98] * 30, volume=0.0), _bars([636.25], volume=202.0, start="2026-03-02")])
        assert writer.clean_bars("HLTW.L", df)["Close"].tolist() == [636.25]

    def test_a_bar_with_a_range_is_kept(self):
        ranged = self._with_spike([517.0])
        ranged.loc[ranged.index[5], "High"] = 610.0
        assert writer.drop_off_scale_bars("IQEX.L", ranged) is ranged

    def test_a_small_move_without_a_trade_is_kept(self):
        df = self._with_spike([517.0], spike=506.0 * 1.14)
        assert writer.drop_off_scale_bars("IQEX.L", df) is df

    def test_prepare_daily_history_applies_it(self):
        with patch("daily_history_writer.time_engine.is_market_open", return_value=False):
            assert 603.22 not in writer.prepare_daily_history("IQEX.L", self._with_spike([517.0]), None)["Close"].tolist()


def _dated(ticker_closes, **columns):
    index = pd.DatetimeIndex(list(ticker_closes))
    df = _bars(list(ticker_closes.values()), volume=100.0)
    df.index = index
    for name, values in columns.items():
        df[name] = values
    return df


class TestDropClosedDayBars:
    """Yahoo sent thin prints with volume as London bars of 28 December 2026, when the exchange was shut."""

    CHRISTMAS = {"2026-12-23": 100.0, "2026-12-24": 101.0, "2026-12-28": 90.0, "2026-12-29": 102.0}

    def test_a_bar_of_a_london_holiday_goes_and_new_yorks_same_day_stays(self):
        df = _dated(self.CHRISTMAS)
        assert [str(d.date()) for d in writer.drop_closed_day_bars("SWDA.L", df).index] == ["2026-12-23", "2026-12-24", "2026-12-29"]
        assert writer.drop_closed_day_bars("AAPL", df) is df

    def test_a_three_letter_ticker_is_a_new_york_listing(self):
        df = _dated({"2026-07-02": 10.0, "2026-07-03": 11.0, "2026-07-06": 12.0})
        assert len(writer.drop_closed_day_bars("IVA", df)) == 2

    @pytest.mark.parametrize("ticker", ["GBPUSD=X", "CL=F", "^UNLISTED", "BTC-USD", "ABC.ZZ"])
    def test_a_ticker_without_a_known_exchange_calendar_is_left_alone(self, ticker):
        df = _dated({**self.CHRISTMAS, "2027-01-02": 103.0})
        assert writer.drop_closed_day_bars(ticker, df) is df

    def test_a_market_baseline_file_is_not_read_as_a_new_york_listing(self):
        df = _dated({"2026-07-02": 10.0, "2026-07-03": 11.0, "2026-07-06": 12.0})
        assert writer.drop_closed_day_bars("FTSE_BASELINE", df) is df

    def test_bars_outside_the_calendars_range_are_kept(self):
        df = _dated({"1987-10-19": 100.0, "1987-10-20": 90.0, "2026-12-28": 91.0, "2099-01-05": 92.0})
        assert [d.year for d in writer.drop_closed_day_bars("SWDA.L", df).index] == [1987, 1987, 2099]

    def test_a_dividend_moves_past_every_dropped_day_without_adding_a_row(self):
        df = _dated({"2026-12-24": 101.0, "2026-12-25": 90.0, "2026-12-28": 90.0, "2026-12-29": 102.0}, Dividends=[0.0, 1.5, 0.0, 0.0])
        kept = writer.drop_closed_day_bars("SWDA.L", df)
        assert kept["Dividends"].tolist() == [0.0, 1.5]

    def test_a_dividend_on_a_closed_newest_day_adds_no_row(self):
        df = _dated({"2026-12-24": 101.0, "2026-12-28": 90.0}, Dividends=[0.0, 1.5])
        assert len(writer.drop_closed_day_bars("SWDA.L", df)) == 1

    def test_the_writer_path_drops_it(self):
        with patch("daily_history_writer._learn_reported_session"), patch("daily_history_writer.time_engine.is_market_open", return_value=False):
            prepared = writer.prepare_daily_history("SWDA.L", _dated(self.CHRISTMAS), None)
        assert pd.Timestamp("2026-12-28") not in prepared.index and len(prepared) == 3

    def test_a_stored_bar_is_not_merged_back_by_a_one_bar_answer(self, tmp_path):
        path = tmp_path / "SWDA.L.parquet"
        _dated({k: v for k, v in self.CHRISTMAS.items() if k != "2026-12-29"}).to_parquet(path)
        written = writer.write_daily_history(_dated({"2026-12-29": 102.0}), path)
        assert [str(d.date()) for d in written.index] == ["2026-12-23", "2026-12-24", "2026-12-29"]


def test_a_dividend_booked_on_a_dropped_day_moves_to_the_next_bar():
    df = _bars([500.0, 502.0, 670.0, 503.0], volume=[10.0, 10.0, 0.0, 10.0])
    df["Dividends"] = [0.0, 0.0, 4.5, 0.0]

    cleaned = writer.drop_off_scale_bars("IQEX.L", df)

    assert cleaned["Close"].tolist() == [500.0, 502.0, 503.0]
    assert cleaned["Dividends"].tolist() == [0.0, 0.0, 4.5]
    assert df["Dividends"].tolist() == [0.0, 0.0, 4.5, 0.0]


def test_a_spike_stored_from_a_one_bar_answer_goes_when_the_next_bar_reverts_it(tmp_path):
    history = _bars([500.0, 502.0, 504.0, 506.0, 508.0])
    path = tmp_path / "IQEX.L.parquet"
    history.to_parquet(path)
    spike = _bars([670.0], volume=0.0, start=str((history.index[-1] + pd.offsets.BDay()).date()))
    assert writer.write_daily_history(spike, path)["Close"].iloc[-1] == 670.0
    reverted = _bars([509.0], start=str((spike.index[-1] + pd.offsets.BDay()).date()))
    assert writer.write_daily_history(reverted, path)["Close"].tolist() == [500.0, 502.0, 504.0, 506.0, 508.0, 509.0]


class TestTrimDeadQuote:
    def _dead(self, dead_closes, traded_closes, before=15):
        history = _bars([250.0 + i for i in range(before)], volume=50_000.0)
        dead = _bars(dead_closes, volume=0.0, start="2026-02-02")
        traded = _bars(traded_closes, volume=202.0, start="2026-04-13")
        return pd.concat([history, dead, traded]), before + len(dead_closes)

    def test_drops_everything_before_a_newest_traded_bar_that_follows_a_long_dead_run(self):
        df, first = self._dead([264.98] * 30, [636.25])
        trimmed = writer.trim_listing_break("TEST", df)
        assert len(trimmed) == len(df) - first == 1
        assert trimmed["Close"].tolist() == pytest.approx([636.25])

    def test_a_resumed_suspension_keeps_its_history(self):
        df, _ = self._dead([264.98] * 25, [529.96] + [530.0 + i for i in range(10)])
        assert writer.trim_listing_break("TEST", df) is df

    def test_a_downward_jump_is_trimmed_too(self):
        df, first = self._dead([264.98] * 30, [100.0])
        trimmed = writer.trim_listing_break("TEST", df)
        assert len(trimmed) == len(df) - first
        assert trimmed["Close"].iloc[0] == pytest.approx(100.0)

    def test_a_dead_run_just_at_the_minimum_length_is_trimmed(self):
        df, first = self._dead([264.98] * writer.DEAD_QUOTE_MIN_BARS, [636.25])
        assert len(writer.trim_listing_break("TEST", df)) == len(df) - first

    def test_a_dead_run_shorter_than_the_minimum_is_kept(self):
        df, _ = self._dead([264.98] * (writer.DEAD_QUOTE_MIN_BARS - 1), [636.25])
        assert writer.trim_listing_break("TEST", df) is df

    def test_zero_volume_bars_with_varying_closes_are_kept(self):
        df, _ = self._dead([264.98 + i / 100 for i in range(25)], [636.25])
        assert writer.trim_listing_break("TEST", df) is df

    def test_a_traded_bar_within_the_jump_ratio_is_kept(self):
        df, _ = self._dead([264.98] * 25, [264.98 * 1.10])
        assert writer.trim_listing_break("TEST", df) is df

    def test_a_dead_run_that_ends_in_a_zero_volume_bar_is_kept(self):
        df, _ = self._dead([264.98] * 25, [])
        df = pd.concat([df, _bars([636.25], volume=0.0, start="2026-04-13")])
        assert writer.trim_listing_break("TEST", df) is df


class TestWriterPaths:
    def test_prepare_daily_history_runs_both_cleaning_steps(self):
        df, _ = TestTrimListingBreak()._listing()
        flipped = _bars(_pence(30) + [23.3, 23.4] + _pence(30, 2330.0), start="2026-05-04")
        assert writer.prepare_daily_history("UIGB.L", flipped, None)["Close"].between(2300, 2400).all()
        prepared = writer.prepare_daily_history("BCE.L", df, None)
        assert prepared["Close"].iloc[0] == pytest.approx(4.15)

    def test_a_stored_history_merged_with_a_short_answer_does_not_bring_the_old_company_back(self, tmp_path):
        df, first = TestTrimListingBreak()._listing()
        path = tmp_path / "BCE.L.parquet"
        df.to_parquet(path)
        answer = df.iloc[-5:]
        written = writer.write_daily_history(answer, path)
        assert len(written) == len(df) - first
        assert len(pd.read_parquet(path)) == len(df) - first


def _halved(df):
    halved = df.copy()
    halved[list(writer._PRICE_COLUMNS)] = df[list(writer._PRICE_COLUMNS)] / 2
    return halved


class TestStoredPrefix:
    """TTFW.L shape: a new listing's full answer later starts five sessions after its stored first bar."""

    def _stored(self, tmp_path):
        path = tmp_path / "TTFW.L.parquet"
        _bars(_pence(12, 60.0), volume=5000.0, start="2026-11-20").to_parquet(path)
        return path

    def test_stored_bars_before_the_answer_are_kept_and_rescaled(self, tmp_path, caplog):
        path = self._stored(tmp_path)
        stored = pd.read_parquet(path)
        answer = stored.iloc[5:].copy()
        answer[list(writer._PRICE_COLUMNS)] *= 0.98
        with caplog.at_level("WARNING", logger=writer.logger.name):
            written = writer.write_daily_history(answer, path)
        assert len(written) == 12
        assert written.index[0] == stored.index[0]
        assert written["Close"].iloc[:5].tolist() == pytest.approx((stored["Close"].iloc[:5] * 0.98).tolist())
        assert "shrank" not in caplog.text

    def test_a_split_sized_overlap_mismatch_keeps_the_answer_alone(self, tmp_path):
        path = self._stored(tmp_path)
        answer = _halved(pd.read_parquet(path).iloc[5:])
        assert len(writer.write_daily_history(answer, path)) == 7

    def test_an_answer_with_no_overlap_keeps_the_answer_alone(self, tmp_path):
        path = self._stored(tmp_path)
        answer = _bars(_pence(15, 60.0), volume=5000.0, start="2026-12-08")
        assert len(writer.write_daily_history(answer, path)) == 15


class TestPersistedCut:
    def _dead(self):
        return TestTrimDeadQuote()._dead([264.98] * 30, [636.25])

    def _cut(self, ticker):
        conn = get_connection()
        try:
            row = conn.execute("SELECT cut_before, reason, recorded_at FROM daily_history_cuts WHERE ticker = ?", (ticker,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def test_a_dead_quote_trim_records_the_first_kept_bar(self):
        df, first = self._dead()
        writer.trim_listing_break("DEADQ.L", df)
        row = self._cut("DEADQ.L")
        assert row["cut_before"] == df.index[first].date().isoformat()
        assert row["reason"] == "dead_quote" and row["recorded_at"]

    def test_a_listing_break_records_its_reason(self):
        df, first = TestTrimListingBreak()._listing()
        writer.trim_listing_break("BRK.L", df)
        assert self._cut("BRK.L") == {"cut_before": df.index[first].date().isoformat(), "reason": "listing_break", "recorded_at": self._cut("BRK.L")["recorded_at"]}

    def test_an_untrimmed_frame_records_nothing(self):
        writer.trim_listing_break("NOCUT.L", _bars([10.0 + i for i in range(30)], volume=100.0))
        assert self._cut("NOCUT.L") is None

    def test_a_later_full_answer_with_the_jump_no_longer_newest_keeps_only_bars_from_the_cut(self):
        df, first = self._dead()
        writer.prepare_daily_history("NIGHT.L", df, None)
        later = pd.concat([df, _bars([640.0, 641.0], volume=300.0, start="2026-04-14")])
        prepared = writer.prepare_daily_history("NIGHT.L", later, None)
        assert prepared.index[0] == df.index[first]
        assert len(prepared) == len(later) - first

    def test_the_keep_stored_bars_merge_respects_the_cut(self, tmp_path, caplog):
        df, first = self._dead()
        path = tmp_path / "MERGE.L.parquet"
        df.to_parquet(path)
        bar_fills.record_history_cut("MERGE.L", df.index[first].date().isoformat(), "dead_quote")
        newest = _bars([650.0], volume=100.0, start="2026-04-14")
        with caplog.at_level("INFO", logger=writer.logger.name):
            written = writer.write_daily_history(newest, path)
        assert written.index[0] == df.index[first]
        assert len(written) == 2
        assert "Kept 1 stored" in caplog.text and "shrank" not in caplog.text
        assert len(pd.read_parquet(path)) == 2

    def test_a_full_answer_written_without_prepare_is_cut_too(self, tmp_path):
        df, first = self._dead()
        path = tmp_path / "FULL.L.parquet"
        bar_fills.record_history_cut("FULL.L", df.index[first].date().isoformat(), "dead_quote")
        assert len(writer.write_daily_history(df, path)) == len(df) - first

    def test_an_answer_wholly_before_the_cut_prepares_to_an_empty_frame(self):
        older = _bars([10.0 + i for i in range(30)], volume=100.0)
        bar_fills.record_history_cut("OLD.L", "2026-12-01", "dead_quote")
        assert writer.prepare_daily_history("OLD.L", older, _bars([20.0], volume=100.0, start="2026-02-20")).empty

    def test_a_later_cut_replaces_an_earlier_one_but_never_moves_it_back(self):
        bar_fills.record_history_cut("MOVE.L", "2026-03-02", "dead_quote")
        bar_fills.record_history_cut("MOVE.L", "2026-02-02", "listing_break")
        assert bar_fills.history_cut("MOVE.L") == "2026-03-02"
        bar_fills.record_history_cut("MOVE.L", "2026-04-13", "listing_break")
        assert self._cut("MOVE.L")["cut_before"] == "2026-04-13" and self._cut("MOVE.L")["reason"] == "listing_break"

    def test_an_unreadable_cut_lets_the_write_proceed_untrimmed_by_it(self, tmp_path, caplog):
        df, first = self._dead()
        path = tmp_path / "FAIL.L.parquet"
        bar_fills.record_history_cut("FAIL.L", df.index[first].date().isoformat(), "dead_quote")
        with patch.object(bar_fills, "history_cut", side_effect=sqlite3.OperationalError("locked")):
            written = writer.write_daily_history(df, path)
        assert len(written) == len(df)
        assert "could not be read" in caplog.text

    def test_a_cut_that_cannot_be_recorded_does_not_stop_the_trim(self, caplog):
        df, first = self._dead()
        with patch.object(bar_fills, "record_history_cut", side_effect=sqlite3.OperationalError("locked")):
            assert len(writer.trim_listing_break("NOREC.L", df)) == len(df) - first
        assert "could not be recorded" in caplog.text

    def test_the_shrink_warning_does_not_fire_for_a_cut_ticker(self, tmp_path, caplog):
        df, first = self._dead()
        path = tmp_path / "QUIET.L.parquet"
        df.to_parquet(path)
        bar_fills.record_history_cut("QUIET.L", df.index[first].date().isoformat(), "dead_quote")
        answer = pd.concat([df.iloc[first:], _bars([650.0], volume=100.0, start="2026-04-14")])
        with caplog.at_level("WARNING", logger=writer.logger.name):
            writer.write_daily_history(answer, path)
        assert "shrank" not in caplog.text


@pytest.mark.usefixtures("every_day_is_a_session")
class TestShrinkWarning:
    def _stored(self, tmp_path, n=40):
        path = tmp_path / "SHRK.parquet"
        _bars(_pence(n, 100.0), start="2026-05-04").to_parquet(path)
        return path

    def test_a_shorter_frame_than_the_stored_window_logs_a_warning(self, tmp_path, caplog):
        path = self._stored(tmp_path)
        stored = pd.read_parquet(path)
        with caplog.at_level("WARNING", logger=writer.logger.name):
            writer.write_daily_history(_halved(stored.iloc[10:]), path)
        assert "Daily history for SHRK shrank from 40 to 30 bars" in caplog.text

    @pytest.mark.parametrize("keep", [slice(None), slice(0, 40)])
    def test_an_equal_frame_logs_no_warning(self, tmp_path, caplog, keep):
        path = self._stored(tmp_path)
        with caplog.at_level("WARNING", logger=writer.logger.name):
            writer.write_daily_history(pd.read_parquet(path).iloc[keep], path)
        assert "shrank" not in caplog.text

    def test_a_longer_frame_logs_no_warning(self, tmp_path, caplog):
        path = self._stored(tmp_path, 30)
        longer = _bars(_pence(40, 100.0), start="2026-05-04")
        with caplog.at_level("WARNING", logger=writer.logger.name):
            writer.write_daily_history(longer, path)
        assert "shrank" not in caplog.text

    def test_bars_older_than_the_two_year_window_do_not_count(self, tmp_path, caplog):
        path = tmp_path / "SHRK.parquet"
        _bars(_pence(40, 100.0), start="2020-01-06").to_parquet(path)
        newer = _bars(_pence(30, 100.0), start="2026-05-04")
        with caplog.at_level("WARNING", logger=writer.logger.name):
            writer.write_daily_history(newer, path)
        assert "shrank" not in caplog.text


REBUILT_DATE = str(pd.bdate_range("2026-01-05", periods=320)[300].date())


def _seed_quant_row(ticker, date=REBUILT_DATE):
    conn = None
    try:
        conn = get_connection()
        conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date, close_price) VALUES (?, ?, ?)", (ticker, date, 1.0))
        conn.commit()
    finally:
        if conn:
            conn.close()


def _quant_rows(ticker):
    conn = None
    try:
        conn = get_connection()
        return [tuple(r) for r in conn.execute("SELECT date, close_price FROM quant_signals WHERE ticker = ? ORDER BY date", (ticker,))]
    finally:
        if conn:
            conn.close()


def _long_series(n=320, base=2300.0):
    rng = np.random.default_rng(7)
    return list(base * np.exp(np.cumsum(rng.normal(0, 0.004, n))))


@pytest.mark.usefixtures("every_day_is_a_session")
class TestStoredBarCleanup:
    def _folder(self, tmp_path):
        spy = _bars([500.0 + i / 4 for i in range(320)], volume=1_000_000.0)
        spy.to_parquet(tmp_path / "SPY.parquet")
        closes = _long_series()
        flipped = list(closes)
        for i in range(100, 104):
            flipped[i] = closes[i] / 100
        _bars(flipped, volume=0.0).to_parquet(tmp_path / "UIGB.L.parquet")
        listing, _ = TestTrimListingBreak()._listing()
        listing.to_parquet(tmp_path / "BCE.L.parquet")
        _bars(flipped, volume=0.0).to_parquet(tmp_path / "SP500_BASELINE.parquet")
        pd.DataFrame({"Close": [1.0, 2.0, 3.0]}).to_parquet(tmp_path / "SPY_hmm.parquet")
        _bars(flipped, volume=10.0).to_parquet(tmp_path / "AAPL.parquet")
        return closes

    def test_rewrites_flipped_and_listing_files_and_leaves_the_rest(self, tmp_path):
        closes = self._folder(tmp_path)
        before_baseline = pd.read_parquet(tmp_path / "SP500_BASELINE.parquet")
        before_us = pd.read_parquet(tmp_path / "AAPL.parquet")
        for ticker in ("UIGB.L", "BCE.L"):
            _seed_quant_row(ticker)

        assert clean_stored_bar_artifacts(tmp_path) == 2

        fixed = pd.read_parquet(tmp_path / "UIGB.L.parquet")
        assert fixed["Close"].tolist() == pytest.approx(closes)
        assert len(pd.read_parquet(tmp_path / "BCE.L.parquet")) == 20
        pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "SP500_BASELINE.parquet"), before_baseline)
        pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "AAPL.parquet"), before_us)

    def test_rebuilds_quant_rows_of_a_changed_ticker_and_clears_a_trimmed_one(self, tmp_path):
        closes = self._folder(tmp_path)
        for ticker in ("UIGB.L", "BCE.L"):
            _seed_quant_row(ticker)

        clean_stored_bar_artifacts(tmp_path)

        by_date = {str(d.date()): c for d, c in zip(pd.bdate_range("2026-01-05", periods=len(closes)), closes)}
        rebuilt = _quant_rows("UIGB.L")
        assert len(rebuilt) > 50
        assert all(close == pytest.approx(by_date[date]) for date, close in rebuilt)
        assert _quant_rows("BCE.L") == []

    def test_a_changed_ticker_without_quant_rows_gets_none(self, tmp_path):
        self._folder(tmp_path)
        clean_stored_bar_artifacts(tmp_path)
        assert _quant_rows("UIGB.L") == []

    def test_without_a_spy_file_the_bars_are_still_fixed_and_nothing_is_fetched(self, tmp_path):
        self._folder(tmp_path)
        (tmp_path / "SPY.parquet").unlink()
        _seed_quant_row("UIGB.L")
        with patch("ml.ml_backfill_engine.download_spy_benchmark") as download:
            assert clean_stored_bar_artifacts(tmp_path) == 2
        download.assert_not_called()
        assert _quant_rows("UIGB.L") == [(REBUILT_DATE, 1.0)]

    def test_a_second_pass_changes_nothing(self, tmp_path):
        self._folder(tmp_path)
        clean_stored_bar_artifacts(tmp_path)
        assert clean_stored_bar_artifacts(tmp_path) == 0

    def test_a_dead_quote_file_is_rewritten_and_its_quant_rows_are_cleared(self, tmp_path):
        history = _bars(_long_series(40, 250.0), volume=50_000.0)
        dead = _bars([264.98] * 30, volume=0.0, start="2026-03-02")
        traded = _bars([636.25], volume=202.0, start="2026-04-13")
        pd.concat([history, dead, traded]).to_parquet(tmp_path / "HLTW.L.parquet")
        _seed_quant_row("HLTW.L")

        assert clean_stored_bar_artifacts(tmp_path) == 1

        assert pd.read_parquet(tmp_path / "HLTW.L.parquet")["Close"].tolist() == pytest.approx([636.25])
        assert _quant_rows("HLTW.L") == []
        assert clean_stored_bar_artifacts(tmp_path) == 0

    def test_an_off_scale_bar_goes_with_its_quant_row_and_the_other_rows_stay(self, tmp_path):
        closes = _long_series()
        closes[50] *= 1.3
        frame = _bars(closes, volume=[0.0 if i == 50 else 100.0 for i in range(len(closes))])
        frame.to_parquet(tmp_path / "IQEX.L.parquet")
        bad_day, good_day = (frame.index[i].strftime("%Y-%m-%d") for i in (50, 49))
        for day in (bad_day, good_day):
            _seed_quant_row("IQEX.L", day)

        assert clean_stored_bar_artifacts(tmp_path) == 1

        assert frame.index[50] not in pd.read_parquet(tmp_path / "IQEX.L.parquet").index
        assert [date for date, _ in _quant_rows("IQEX.L")] == [good_day]

    def test_a_dead_quote_history_keeps_its_file_and_loses_the_rows_scored_on_it(self, tmp_path):
        history = _bars(_long_series(40, 250.0), volume=50_000.0)
        dead = _bars([264.98] * 30, volume=0.0, start="2026-03-02")
        rebuilt = _bars([451.86, 451.64, 540.0], volume=[0.0, 111.0, 51.0], start="2026-04-13")
        pd.concat([history, dead, rebuilt]).to_parquet(tmp_path / "HLTW.L.parquet")
        for day in ("2026-02-02", "2026-03-20", "2026-04-15"):
            _seed_quant_row("HLTW.L", day)

        assert clean_stored_bar_artifacts(tmp_path) == 0

        assert len(pd.read_parquet(tmp_path / "HLTW.L.parquet")) == 73
        assert [date for date, _ in _quant_rows("HLTW.L")] == ["2026-02-02"]

    def test_one_failing_ticker_leaves_its_file_for_the_next_run_and_the_others_are_cleaned(self, tmp_path):
        closes = _long_series()
        closes[50] *= 1.3
        frame = _bars(closes, volume=[0.0 if i == 50 else 100.0 for i in range(len(closes))])
        for ticker in ("AAAA.L", "BBBB.L"):
            frame.to_parquet(tmp_path / f"{ticker}.parquet")
            for i in (49, 50):
                _seed_quant_row(ticker, frame.index[i].strftime("%Y-%m-%d"))
        frame.to_parquet(tmp_path / "SPY.parquet")

        def rebuild(ticker, *args, **kwargs):
            if ticker == "AAAA.L":
                raise RuntimeError("database is locked")

        with patch("ml.ml_backfill_engine.rebuild_quant_history", side_effect=rebuild), pytest.raises(PriceRepairError):
            clean_stored_bar_artifacts(tmp_path)
        assert [len(pd.read_parquet(tmp_path / f"{t}.parquet")) - len(frame) for t in ("AAAA.L", "BBBB.L")] == [0, -1]

        with patch("ml.ml_backfill_engine.rebuild_quant_history") as retried:
            assert clean_stored_bar_artifacts(tmp_path) == 1
        assert [c.args[0] for c in retried.call_args_list] == ["AAAA.L"]
        assert len(pd.read_parquet(tmp_path / "AAAA.L.parquet")) == len(frame) - 1

    def test_a_missing_folder_is_a_no_op(self, tmp_path):
        assert clean_stored_bar_artifacts(tmp_path / "absent") == 0


class TestMigrationRunsOnce:
    @pytest.mark.usefixtures("every_day_is_a_session")
    def test_migrate_db_cleans_stored_bars_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_artifacts'")
            conn.commit()
            flipped = _long_series()
            flipped[50] = flipped[50] / 100
            _bars(flipped).to_parquet(tmp_path / "UIGB.L.parquet")
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                db_schema.migrate_db(conn, conn.cursor())
                assert pd.read_parquet(tmp_path / "UIGB.L.parquet")["Close"].tolist() == pytest.approx(_long_series())
                assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'stored_bar_artifacts'").fetchone()[0] == 1

                _bars(flipped).to_parquet(tmp_path / "UIGB.L.parquet")
                db_schema.migrate_db(conn, conn.cursor())
                assert pd.read_parquet(tmp_path / "UIGB.L.parquet")["Close"].iloc[50] == pytest.approx(flipped[50])
        finally:
            conn.close()

    def test_migrate_db_drops_dead_quote_runs_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_dead_quotes'")
            conn.commit()
            frame = pd.concat([_bars([250.0] * 5, volume=1.0), _bars([264.98] * 25, volume=0.0, start="2026-01-12"), _bars([636.25], volume=202.0, start="2026-02-16")])
            frame.to_parquet(tmp_path / "HLTW.L.parquet")
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                db_schema.migrate_db(conn, conn.cursor())
            assert len(pd.read_parquet(tmp_path / "HLTW.L.parquet")) == 1
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'stored_bar_dead_quotes'").fetchone()[0] == 1
        finally:
            conn.close()

    def test_migrate_db_drops_off_scale_bars_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_off_scale'")
            conn.commit()
            frame = _bars([500.0, 502.0, 670.0, 503.0], volume=[10.0, 10.0, 0.0, 10.0])
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                for expected in (3, 4):
                    frame.to_parquet(tmp_path / "IQEX.L.parquet")
                    db_schema.migrate_db(conn, conn.cursor())
                    assert len(pd.read_parquet(tmp_path / "IQEX.L.parquet")) == expected
        finally:
            conn.close()

    def test_migrate_db_drops_off_scale_traded_bars_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_off_scale_traded'")
            conn.commit()
            frame = _bars([19.4, 19.17, 39.62, 19.47], volume=50_000.0)
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                for expected in (3, 4):
                    frame.to_parquet(tmp_path / "LCJP.L.parquet")
                    db_schema.migrate_db(conn, conn.cursor())
                    assert len(pd.read_parquet(tmp_path / "LCJP.L.parquet")) == expected
        finally:
            conn.close()

    def test_migrate_db_drops_closed_day_bars_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_closed_days'")
            conn.commit()
            _seed_quant_row("SWDA.L", "2026-12-28")
            _seed_quant_row("SWDA.L", "2026-12-24")
            frame = _dated(TestDropClosedDayBars.CHRISTMAS)
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                for expected in (3, 4):
                    frame.to_parquet(tmp_path / "SWDA.L.parquet")
                    db_schema.migrate_db(conn, conn.cursor())
                    assert len(pd.read_parquet(tmp_path / "SWDA.L.parquet")) == expected
            days = {row[0] for row in conn.execute("SELECT date FROM quant_signals WHERE ticker = 'SWDA.L'")}
            assert days == {"2026-12-24"}
        finally:
            conn.close()

    def test_a_closed_first_bar_keeps_the_rows_older_than_the_file_and_a_closed_only_file_stays(self, tmp_path):
        _seed_quant_row("SWDA.L", "2024-01-02")
        _seed_quant_row("SWDA.L", "2026-12-28")
        _seed_quant_row("ABF.L", "2026-12-28")
        _dated({"2026-12-28": 90.0, "2026-12-29": 102.0}).to_parquet(tmp_path / "SWDA.L.parquet")
        _dated({"2026-12-28": 90.0}).to_parquet(tmp_path / "ABF.L.parquet")

        assert clean_stored_bar_artifacts(tmp_path) == 1

        assert len(pd.read_parquet(tmp_path / "ABF.L.parquet")) == 1
        conn = get_connection()
        try:
            days = {row[0] for row in conn.execute("SELECT date FROM quant_signals WHERE ticker = 'SWDA.L'")}
        finally:
            conn.close()
        assert days == {"2024-01-02"}

    def test_a_failing_cleanup_leaves_no_marker_so_the_next_start_retries(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'stored_bar_artifacts'")
            conn.commit()
            with patch("db.schema.HISTORICAL_DIR", tmp_path), patch("ops.price_repair_engine.clean_stored_bar_artifacts", side_effect=RuntimeError("boom")):
                db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'stored_bar_artifacts'").fetchone()[0] == 0
        finally:
            conn.close()


def test_prepare_daily_history_keeps_dividends_and_drops_other_action_columns():
    df = _bars([100.0] * 5, volume=1_000.0)
    df["Dividends"] = 0.0
    df["Stock Splits"] = 0.0
    out = writer.prepare_daily_history("KO", df, None)
    assert "Dividends" in out.columns
    assert "Stock Splits" not in out.columns


class TestSettledBarsYahooLeavesOut:
    """Yahoo can omit a finished session for every US ticker; repair=True answers then carry a bar rebuilt from hourly bars."""

    @staticmethod
    def _write(tmp_path, ticker, stored, answer, repaired_days=()):
        path = tmp_path / f"{ticker}.parquet"
        stored.to_parquet(path)
        written = writer.write_daily_history(answer, path, repaired_days)
        pd.testing.assert_frame_equal(pd.read_parquet(path), written, check_freq=False)
        return written

    def test_a_missing_session_keeps_its_stored_bar(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        written = self._write(tmp_path, "KO", week.iloc[:4], week.drop(week.index[3]))
        assert written["Close"].tolist() == [10.0, 11.0, 12.0, 13.0, 14.0]

    def test_a_missing_newest_session_keeps_its_stored_bar(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        assert self._write(tmp_path, "KO", week, week.iloc[:4])["Close"].tolist() == week["Close"].tolist()

    def test_the_kept_bar_takes_the_dividend_adjustment_of_the_answer(self, tmp_path):
        week = _bars([100.0, 100.0, 100.0, 100.0, 98.0], 1000)
        answer = week * [0.98, 0.98, 0.98, 0.98, 1]
        answer.loc[week.index[4], ["Open", "High", "Low", "Close"]] = 98.0
        answer["Dividends"] = [0.0, 0.0, 0.0, 0.0, 2.0]
        written = self._write(tmp_path, "KO", week.iloc[:4], answer.drop(week.index[3]))
        assert written["Close"].tolist() == pytest.approx([98.0] * 5)
        # The stored file never recorded dividends, so the kept bar's is unknown, not zero.
        np.testing.assert_array_equal(written["Dividends"], [0.0, 0.0, 0.0, np.nan, 2.0])

    def test_a_split_between_the_downloads_leaves_the_bar_out(self, tmp_path):
        week = _bars([100.0, 100.0, 100.0, 100.0, 10.0], 1000)
        written = self._write(tmp_path, "KO", week.iloc[:4], _bars([10.0] * 5, 1000).drop(week.index[3]))
        assert written["Close"].tolist() == [10.0] * 4

    def test_a_stored_bar_on_a_holiday_goes_when_yahoo_withdraws_it(self, tmp_path):
        days = _bars([10.0, 11.0, 12.0, 13.0], 1000, start="2026-11-24")
        assert str(days.index[2].date()) == "2026-11-26"
        written = self._write(tmp_path, "KO", days, days.drop(days.index[2]))
        assert written["Close"].tolist() == [10.0, 11.0, 13.0]

    @pytest.mark.parametrize("rebuilt, repaired, expected", [(13.1, True, 13.0), (13.1, False, 13.1), (16.0, True, 13.0)])
    def test_the_stored_bar_replaces_only_a_repaired_one(self, tmp_path, rebuilt, repaired, expected):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        answer = _bars([10.0, 11.0, 12.0, rebuilt, 14.0], 1000)
        day = str(week.index[3].date())
        written = self._write(tmp_path, "KO", week.iloc[:4], answer, (day,) if repaired else ())
        assert written["Close"].iloc[3] == expected and len(written) == 5

    def test_a_stored_bar_far_from_the_repaired_one_and_from_the_days_around_it_goes(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        stored = _bars([10.0, 11.0, 12.0, 20.0], 1000)
        written = self._write(tmp_path, "KO", stored, week, (str(week.index[3].date()),))
        assert written["Close"].tolist() == [10.0, 11.0, 12.0, 13.0, 14.0]

    def test_a_far_repaired_newest_bar_is_stored_because_no_later_day_can_judge_it(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0], 1000)
        written = self._write(tmp_path, "KO", week, _bars([10.0, 11.0, 12.0, 16.0], 1000), (str(week.index[3].date()),))
        assert written["Close"].iloc[-1] == 16.0

    def test_a_correction_that_marks_every_bar_before_a_date_is_stored(self, tmp_path):
        week = _bars([100.0, 100.0, 100.0, 100.0, 100.0], 1000)
        answer = _bars([100.0, 103.0, 103.0, 103.0, 100.0], 1000)
        written = self._write(tmp_path, "KO", week, answer, tuple(str(d.date()) for d in week.index[:4]))
        assert written["Close"].tolist() == [100.0, 103.0, 103.0, 103.0, 100.0]

    @pytest.mark.parametrize("copy_holds_it", [False, True])
    def test_a_unit_correction_of_the_whole_answer_does_not_lose_a_missing_session(self, tmp_path, copy_holds_it):
        """Yahoo sends the whole history in pounds and one day off scale: the repair marks every other day, and the cleaning drops that day."""
        good = _bars([171000.0, 169500.0, 171100.0, 171875.0, 171725.0, 171950.0], 1000)
        answer = good.copy()
        answer.iloc[3] = [355854.0, 355854.0, 355854.0, 355854.0, 0]
        answer = writer.prepare_daily_history("VOD.L", answer, None)
        assert len(answer) == 5
        stored = good.iloc[:5]
        if copy_holds_it:
            recent_bars.save("VOD.L", stored)
            stored = stored.drop(good.index[3])
        written = self._write(tmp_path, "VOD.L", stored, answer, tuple(str(d.date()) for d in answer.index))
        assert written["Close"].tolist() == good["Close"].tolist()

    def test_a_kept_ex_dividend_bar_keeps_its_price_and_books_its_dividend_once(self, tmp_path):
        """Stored before Yahoo adjusted the earlier closes; yfinance then books the omitted day's dividend on the bar before it."""
        stored = _bars([100.0, 100.0, 100.0, 98.0], 1000)
        stored["Dividends"] = [0.0, 0.0, 0.0, 2.0]
        answer = _bars([98.0, 98.0, 98.0, 98.0, 99.0], 1000).drop(stored.index[3])
        answer["Dividends"] = [0.0, 0.0, 2.0, 0.0]
        written = self._write(tmp_path, "KO", stored, answer)
        assert written["Close"].tolist() == [98.0, 98.0, 98.0, 98.0, 99.0]
        assert written["Dividends"].tolist() == [0.0, 0.0, 0.0, 2.0, 0.0]

    def test_an_off_scale_london_bar_is_not_brought_back(self, tmp_path):
        good = _bars([100.0, 101.0, 102.0, 103.0, 104.0], 1000)
        stored = good.iloc[:4].copy()
        stored.iloc[3] = [150.0, 150.0, 150.0, 150.0, 1000]
        written = self._write(tmp_path, "VOD.L", stored, good.drop(good.index[3]))
        assert written["Close"].tolist() == [100.0, 101.0, 102.0, 104.0]

    def test_a_collapsed_answer_keeps_its_newest_level_when_a_stored_off_scale_bar_is_dropped(self, tmp_path):
        stored = _bars([100.0] * 5 + [150.0] + [100.0] * 3 + [130.0])
        written = self._write(tmp_path, "VOD.L", stored, stored.iloc[-1:].copy())
        assert written["Close"].tolist() == [100.0] * 8 + [130.0]

    def test_nothing_is_kept_when_the_fill_ledger_cannot_be_read(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        with patch.object(bar_fills, "open_fills", side_effect=sqlite3.OperationalError("locked")):
            written = self._write(tmp_path, "KO", week.iloc[:4], week.drop(week.index[3]))
        assert written["Close"].tolist() == [10.0, 11.0, 12.0, 14.0]

    def test_the_repaired_days_reach_the_writer_through_the_download_frame(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000)
        week.iloc[:4].to_parquet(tmp_path / "KO.parquet")
        answer = _bars([10.0, 11.0, 12.0, 13.1, 14.0], 1000)
        answer.attrs[writer.REPAIRED_DAYS_ATTR] = (str(week.index[3].date()),)
        with patch.object(writer, "HISTORICAL_DIR", tmp_path):
            assert writer.persist_daily_history("KO", answer.dropna(subset=["Close"]), None)
        saved = pd.read_parquet(tmp_path / "KO.parquet")
        assert saved["Close"].iloc[3] == 13.0
        assert writer.REPAIRED_DAYS_ATTR not in saved.attrs


def _with_negative(closes, *positions):
    df = _bars(closes, volume=1_000.0)
    df.loc[df.index[list(positions)], list(writer._PRICE_COLUMNS)] = -5.0
    return df


@pytest.mark.usefixtures("every_day_is_a_session")
class TestUnusableBars:
    CLOSES = [100.0 + i for i in range(12)]

    @pytest.mark.parametrize("positions", [(2,), (2, 6), (2, 5, 8)])
    def test_a_few_single_bad_bars_are_dropped_and_a_dividend_moves_on(self, positions):
        df = _with_negative(self.CLOSES, *positions)
        df["Dividends"] = 0.0
        df.loc[df.index[2], "Dividends"] = 1.5

        out = writer.prepare_daily_history("KO", df, None)

        assert out.index.tolist() == df.index.delete(list(positions)).tolist()
        assert out["Dividends"].at[df.index[3]] == 1.5
        assert out["Dividends"].sum() == 1.5

    @pytest.mark.parametrize("column", ["Open", "High", "Low"])
    def test_a_negative_open_high_or_low_makes_the_bar_unusable(self, column):
        df = _bars(self.CLOSES, volume=1_000.0)
        df.loc[df.index[4], column] = -1.0
        assert df.index[4] not in writer.prepare_daily_history("KO", df, None).index

    def test_a_zero_close_is_unusable(self):
        df = _bars(self.CLOSES, volume=1_000.0)
        df.loc[df.index[4], "Close"] = 0.0
        assert df.index[4] not in writer.prepare_daily_history("KO", df, None).index

    @pytest.mark.parametrize("positions", [(4, 5), (1, 4, 7, 10)])
    def test_too_many_bad_bars_leave_the_stored_file_alone(self, tmp_path, caplog, positions):
        path = tmp_path / "KO.parquet"
        _bars(self.CLOSES[:8], volume=1_000.0).to_parquet(path)
        before = path.read_bytes()
        with patch.object(writer, "HISTORICAL_DIR", tmp_path), caplog.at_level("ERROR", logger=writer.logger.name):
            assert writer.persist_daily_history("KO", _with_negative(self.CLOSES, *positions), None) is False
        assert path.read_bytes() == before
        assert "the answer is not stored" in caplog.text
        assert bar_fills.history_cut("KO") is None

    def test_a_stored_negative_bar_of_a_day_the_answer_lacks_is_not_kept(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000.0)
        stored = week.copy()
        stored.loc[stored.index[3], list(writer._PRICE_COLUMNS)] = -5.0
        path = tmp_path / "KO.parquet"
        stored.to_parquet(path)

        written = writer.write_daily_history(week.drop(week.index[3]), path)

        assert written["Close"].tolist() == [10.0, 11.0, 12.0, 14.0]
        pd.testing.assert_frame_equal(pd.read_parquet(path), written, check_freq=False)
        assert (recent_bars.load("KO")[list(writer._PRICE_COLUMNS)] > 0).all().all()

    def test_a_restored_ex_dividend_bar_leaves_the_dividend_on_it_alone(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000.0)
        week["Dividends"] = 0.0
        week.loc[week.index[3], "Dividends"] = 0.5
        week.to_parquet(tmp_path / "KO.parquet")
        answer = week.copy()
        answer.loc[answer.index[3], list(writer._PRICE_COLUMNS)] = -5.0

        with patch.object(writer, "HISTORICAL_DIR", tmp_path):
            assert writer.persist_daily_history("KO", answer, None) is True

        assert pd.read_parquet(tmp_path / "KO.parquet")["Dividends"].tolist() == [0.0, 0.0, 0.0, 0.5, 0.0]

    def test_a_baseline_file_keeps_a_stored_negative_yield(self, tmp_path):
        stored = _bars([0.5, -0.25, 0.4, 0.45, 0.5], 1000.0)
        path = tmp_path / "TNX_BASELINE.parquet"
        stored.to_parquet(path)

        written = writer.write_daily_history(_bars([0.6], 1000.0, start="2026-01-12"), path)

        assert written["Close"].tolist() == [0.5, -0.25, 0.4, 0.45, 0.5, 0.6]

    def test_a_file_with_only_bad_bars_takes_the_answer(self, tmp_path):
        week = _bars([10.0, 11.0, 12.0], 1000.0)
        path = tmp_path / "KO.parquet"
        _with_negative([10.0, 11.0, 12.0], 0, 1, 2).to_parquet(path)

        written = writer.write_daily_history(week, path)

        assert written["Close"].tolist() == [10.0, 11.0, 12.0]

    @pytest.mark.parametrize("bad", [(3,), (0, 1, 2, 3, 4)])
    def test_a_negative_recent_bar_is_not_brought_back(self, tmp_path, caplog, bad):
        week = _bars([10.0, 11.0, 12.0, 13.0, 14.0], 1000.0)
        held = week.copy()
        held.loc[held.index[list(bad)], list(writer._PRICE_COLUMNS)] = -5.0
        recent_bars.save("KO", held)
        path = tmp_path / "KO.parquet"
        answer = week.drop(week.index[3])
        answer.to_parquet(path)

        with caplog.at_level("ERROR", logger=writer.logger.name):
            written = writer.write_daily_history(answer, path)

        assert written["Close"].tolist() == [10.0, 11.0, 12.0, 14.0]
        assert recent_bars.load("KO")["Close"].tolist() == [10.0, 11.0, 12.0, 14.0]
        assert not caplog.records

    @pytest.mark.parametrize("ticker", ["VOD.L", "KO"])
    @pytest.mark.parametrize("live", [None, "frame"])
    def test_a_rejected_answer_prepares_to_an_empty_frame(self, ticker, live):
        df = _with_negative(self.CLOSES, 4, 5)
        df["Dividends"] = 0.0
        saved = {ticker: {"2026-01-07": {field: 1.0 for field in price_repair_engine.BAR_FIELDS}}}
        with patch.object(price_repair_engine, "_saved_repairs", return_value=saved):
            out = writer.prepare_daily_history(ticker, df, None if live is None else df.iloc[-1:], drop_missing_volume=True)
        assert out.empty


def test_the_bar_of_a_public_holiday_never_becomes_the_previous_close():
    """London was shut on Monday 28 December 2026, yet Yahoo sent a bar for it."""
    from markets import market_pulse_write

    days = pd.DatetimeIndex(["2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29"])
    daily = pd.DataFrame({"Close": [100.0, 101.0, 90.0, 102.0], "Volume": [5.0, 5.0, 1.0, 5.0]}, index=days)
    bars, _ = market_pulse_write._frames_for_ticker("ZZHOL.L", {"ZZHOL.L": daily}, {}, {})
    assert list(bars["Close"]) == [100.0, 101.0, 102.0]
    with patch("markets.market_pulse_write.yahoo_engine.get_single_ticker_history", return_value=daily):
        fallback, _ = market_pulse_write._frames_for_ticker("ZZHOL.L", {}, {}, {})
    assert list(fallback["Close"]) == [100.0, 101.0, 102.0]


@pytest.mark.restore_tables("quant_signals", "score_history", "predicted_movers_history", "data_migrations")
class TestDeleteMisdatedQuantRows:
    """28 Dec 2026 is a London bank holiday on which New York trades; 27 Dec 2026 is a Sunday."""

    @staticmethod
    def _insert(table, *rows):
        conn = get_connection()
        try:
            for row in rows:
                conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _rows(sql, *params):
        conn = get_connection()
        try:
            return [tuple(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def _days(self, ticker, table="quant_signals"):
        return [day for (day,) in self._rows(f"SELECT date FROM {table} WHERE ticker = ? ORDER BY date", ticker)]

    def test_only_priced_rows_of_a_day_the_tickers_own_exchange_was_shut_go(self, tmp_path):
        for ticker in ("ZZSHUT.L", "ZZSHUT", "ZZUSD=X"):
            self._insert("quant_signals", *({"ticker": ticker, "date": day, "close_price": 5.0} for day in ("2026-12-24", "2026-12-27", "2026-12-28")))
        self._insert("quant_signals", {"ticker": "ZZSHUT.L", "date": "2026-12-26", "sentiment_score": 0.4})

        delete_misdated_quant_rows(tmp_path)

        assert self._days("ZZSHUT.L") == ["2026-12-24", "2026-12-26"]
        assert self._days("ZZSHUT") == ["2026-12-24", "2026-12-28"]
        assert self._days("ZZUSD=X") == ["2026-12-24", "2026-12-27", "2026-12-28"]

    def test_scores_of_shut_days_go_and_their_price_range_outcomes_are_opened_again(self, tmp_path):
        self._insert("score_history", *({"ticker": "ZZSHUT.L", "date": day, "score": 60, "signal": "BUY", "close_price": 5.0} for day in ("2026-12-24", "2026-12-28")))
        outcome = {"ticker": "ZZSHUT.L", "predicted_ts": "x", "price_q10": 1.0, "price_q90": 9.0, "actual_price": 5.0, "within_band_correct": 1}
        self._insert("predicted_movers_history",
                     {**outcome, "predicted_date": "2026-12-10", "target_date": "2026-12-24", "actual_date": "2026-12-24"},
                     {**outcome, "predicted_date": "2026-12-11", "target_date": "2026-12-25", "actual_date": "2026-12-28"})

        delete_misdated_quant_rows(tmp_path)

        assert self._days("ZZSHUT.L", "score_history") == ["2026-12-24"]
        found = self._rows("SELECT actual_date, actual_price, within_band_correct FROM predicted_movers_history WHERE ticker = 'ZZSHUT.L' ORDER BY predicted_date")
        assert found == [("2026-12-24", 5.0, 1), (None, None, None)]

    def test_a_row_holding_the_next_sessions_volume_goes_and_one_with_its_own_stays(self, tmp_path):
        index = pd.DatetimeIndex(["2025-10-08", "2025-10-09", "2025-10-10", "2025-10-13"])
        pd.DataFrame({"Volume": [100.0, 200.0, 300.0, 300.0]}, index=index).to_parquet(tmp_path / "SVT.L.parquet")
        volumes = {"2025-10-08": 200, "2025-10-09": 200, "2025-10-10": 300, "2025-10-12": 300, "2025-10-13": 999}
        self._insert("quant_signals", *({"ticker": "SVT.L", "date": day, "close_price": 5.0, "volume": volume} for day, volume in volumes.items()))

        delete_misdated_quant_rows(tmp_path)

        assert self._days("SVT.L") == ["2025-10-09", "2025-10-10", "2025-10-13"]

    def test_an_unreadable_history_holds_back_only_its_own_rows_and_is_reported(self, tmp_path):
        self._insert("quant_signals", {"ticker": "UU.L", "date": "2025-10-09", "close_price": 5.0, "volume": 7}, {"ticker": "ZZOTHER.L", "date": "2026-12-28", "close_price": 5.0})
        with pytest.raises(PriceRepairError, match="UU.L"):
            delete_misdated_quant_rows(tmp_path)
        assert self._days("UU.L") == ["2025-10-09"]
        assert self._days("ZZOTHER.L") == []

    def test_migrate_db_runs_it_once(self, tmp_path):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'quant_signals_misdated_rows'")
            conn.commit()
            with patch("db.schema.HISTORICAL_DIR", tmp_path):
                for expected in ([], ["2026-12-28"]):
                    self._insert("quant_signals", {"ticker": "ZZONCE.L", "date": "2026-12-28", "close_price": 5.0})
                    db_schema.migrate_db(conn, conn.cursor())
                    assert self._days("ZZONCE.L") == expected
        finally:
            conn.close()


@pytest.mark.parametrize("ticker, kept", [("ES=F", True), ("AAPL", False)])
def test_a_close_only_bar_of_a_future_does_not_replace_a_stored_full_bar(ticker, kept):
    from daily_history_writer import _keep_full_future_bars
    days = pd.to_datetime(["2026-12-28", "2026-12-29"])
    stored = pd.DataFrame({"Open": [1.0, 2.0], "High": [3.0, 4.0], "Low": [0.5, 1.5], "Close": [2.0, 3.0], "Volume": [10, 20]}, index=days)
    answer = pd.DataFrame({"Open": [1.1, 3.1], "High": [3.1, 3.1], "Low": [0.6, 3.1], "Close": [2.1, 3.1], "Volume": [11, 0]}, index=days)
    got = _keep_full_future_bars(ticker, answer, stored)
    assert got["High"].tolist() == ([3.1, 4.0] if kept else [3.1, 3.1]) and got["Close"].tolist() == [2.1, 3.0 if kept else 3.1]


class TestHoldBackUnadjustedSplit:
    """Yahoo can answer with older bars on the pre-split scale after the stored file already has them adjusted."""

    @staticmethod
    def _raw(n, at=20):
        return _bars([1.0] * at + [10.0] * (n - at), 1000)

    @pytest.mark.parametrize("newer, held", [(0, True), (5, True), (6, False)])
    def test_held_until_the_answer_has_more_than_five_newer_bars(self, tmp_path, newer, held):
        path = tmp_path / "ZZSPLIT.parquet"
        _bars([10.0] * 40, 1000).to_parquet(path)
        before = path.stat().st_mtime_ns
        with patch.object(writer.recent_bars, "save") as recent, patch.object(writer, "_mark_replaced_fills") as marked, \
             patch.object(writer, "_open_fills", return_value={"2000-01-03": 1.0}):
            returned = writer.write_daily_history(self._raw(40 + newer), path)
        saved = pd.read_parquet(path)
        assert saved["Close"].min() == (10.0 if held else 1.0)
        if held:
            assert len(saved) == len(returned) == 40 and path.stat().st_mtime_ns == before
            recent.assert_not_called()
            marked.assert_not_called()

    def test_fallback_fills_do_not_postpone_the_release(self, tmp_path):
        path = tmp_path / "ZZSPLIT.parquet"
        stored = _bars([10.0] * 46, 1000)
        stored.to_parquet(path)
        fills = {str(day.date()): 1.0 for day in stored.index[40:]}
        with patch.object(writer, "_open_fills", return_value=fills):
            writer.write_daily_history(self._raw(46), path)
        assert pd.read_parquet(path)["Close"].min() == 1.0

    @pytest.mark.parametrize("stored, answer", [
        ([10.0] * 10, [10.0] * 10 + [50.0]),                                    # the move is on a day not stored yet
        ([10.0] * 4 + [6.0, 20.0], [10.0] * 4 + [6.0, 20.0, 30.0]),             # stored as the newest bar, before it was lasting
        ([1.0] * 5 + [10.0] * 5, [1.0] * 5 + [10.0] * 6),                       # the stored file has the jump too
    ])
    def test_a_move_the_stored_file_does_not_contradict_is_written(self, tmp_path, stored, answer):
        path = tmp_path / "ZZMOVE.parquet"
        _bars(stored, 1000).to_parquet(path)
        writer.write_daily_history(_bars(answer, 1000), path)
        assert pd.read_parquet(path)["Close"].tolist() == answer

    @pytest.mark.parametrize("name", ["^ZZI", "ZZFX=X", "SP500_BASELINE"])
    def test_indices_and_currencies_are_never_held(self, tmp_path, name):
        path = tmp_path / f"{name}.parquet"
        _bars([10.0] * 40, 1000).to_parquet(path)
        writer.write_daily_history(self._raw(40), path)
        assert pd.read_parquet(path)["Close"].min() == 1.0
