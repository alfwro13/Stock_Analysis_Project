"""splice(): another source's unadjusted bars are put on Yahoo's adjusted basis for the sessions Yahoo lacks; pure, on invented frames."""
import numpy as np
import pandas as pd
import pytest

from data_sources.splice import FilledBar, splice, yahoo_bars

DAYS = pd.bdate_range("2026-10-01", periods=40)
YAHOO_DAYS = DAYS[:30]
GAP_DAYS = DAYS[30:33]


def raw_closes(days):
    """Raw (unadjusted) closes: a gentle zigzag so no two days share a value."""
    return pd.Series([100.0 + (i % 7) * 0.8 + i * 0.1 for i in range(len(DAYS))], index=DAYS)[days]


def bars_from(closes: pd.Series, volume=1_000_000.0) -> pd.DataFrame:
    return pd.DataFrame({"Open": closes * 0.99, "High": closes * 1.01, "Low": closes * 0.98, "Close": closes,
                         "Volume": volume + np.arange(len(closes)) * 1000.0}, index=closes.index)


def yahoo_frame(days=YAHOO_DAYS, dividends=None, volume_scale=1.0) -> pd.DataFrame:
    frame = bars_from(raw_closes(days))
    frame["Volume"] = frame["Volume"] * volume_scale
    frame["Dividends"] = 0.0
    for day, amount in (dividends or {}).items():
        frame.loc[pd.Timestamp(day), "Dividends"] = amount
    return frame.rename_axis("Date")


def source_frame(days=DAYS[:33]) -> pd.DataFrame:
    return bars_from(raw_closes(days))


def iso(day) -> str:
    return pd.Timestamp(day).strftime("%Y-%m-%d")


GAP = [iso(d) for d in GAP_DAYS]


def adjust_yahoo(frame, ex_day, amount):
    """What Yahoo does when it books a dividend: earlier bars scaled by 1 - amount / previous raw close."""
    out = frame.copy()
    before = out.index < pd.Timestamp(ex_day)
    prev_close = float(raw_closes(out.index[before]).iloc[-1])
    out.loc[before, ["Open", "High", "Low", "Close"]] *= 1 - amount / prev_close
    out.loc[pd.Timestamp(ex_day), "Dividends"] = amount
    return out


class TestEqualBasis:
    def test_filled_closes_are_the_sources_and_volume_follows_the_median_ratio(self):
        stored = yahoo_frame(volume_scale=1.5)
        frame, filled = splice(stored, {}, source_frame(), [])
        assert len(frame) == 33 and [bar.bar_date for bar in filled] == GAP
        np.testing.assert_allclose(frame["Close"].tail(3), raw_closes(GAP_DAYS))
        assert all(bar.close_ratio == pytest.approx(1.0) for bar in filled)
        assert filled[0].volume_ratio == pytest.approx(1.5)
        expected = (source_frame().loc[GAP_DAYS, "Volume"] * filled[0].volume_ratio).round()
        np.testing.assert_allclose(frame["Volume"].tail(3), expected)
        assert frame["Volume"].notna().all()

    def test_filled_bars_carry_no_dividend_and_yahoo_bars_stay_as_they_were(self):
        stored = yahoo_frame()
        frame, filled = splice(stored, {}, source_frame(), [])
        assert (frame["Dividends"].tail(3) == 0.0).all()
        pd.testing.assert_frame_equal(frame.iloc[:30], stored, check_freq=False)
        assert all(bar.dividend_factor is None for bar in filled)

    def test_a_ratio_of_one_and_volume_median_are_recorded_per_bar(self):
        _, filled = splice(yahoo_frame(volume_scale=2.0), {}, source_frame(), [])
        assert all(isinstance(bar, FilledBar) for bar in filled)
        assert {round(bar.volume_ratio, 6) for bar in filled} == {2.0}

    def test_more_than_ten_missing_sessions_are_all_filled(self):
        stored = yahoo_frame(YAHOO_DAYS)
        longer = pd.bdate_range("2026-10-01", periods=47)
        closes = pd.Series([100.0 + (i % 7) * 0.8 + i * 0.1 for i in range(47)], index=longer)
        frame, filled = splice(stored, {}, bars_from(closes), [])
        assert len(filled) == 17 and len(frame) == 47

    def test_nothing_newer_than_yahoos_newest_bar_is_none(self):
        assert splice(yahoo_frame(), {}, source_frame(YAHOO_DAYS), []) is None


class TestDividends:
    def test_a_dividend_yahoo_booked_in_the_overlap_does_not_stop_the_fill(self):
        ex_day = iso(DAYS[20])
        stored = adjust_yahoo(yahoo_frame(), ex_day, 0.50)
        result = splice(stored, {}, source_frame(), [{"ex_date": ex_day, "ordinary": 0.50, "special": 0.0}])
        assert result is not None
        frame, filled = result
        assert [bar.bar_date for bar in filled] == GAP
        np.testing.assert_allclose(frame["Close"].tail(3), raw_closes(GAP_DAYS))

    def test_a_dividend_in_the_gap_scales_earlier_bars_and_records_the_full_amount(self):
        ex_day = GAP[1]
        stored = yahoo_frame()
        frame, filled = splice(stored, {}, source_frame(), [{"ex_date": ex_day, "ordinary": 0.40, "special": 0.10}])
        prior = float(raw_closes(DAYS)[DAYS[30]])
        factor = 1 - 0.40 / prior
        by_day = {bar.bar_date: bar for bar in filled}
        assert by_day[ex_day].dividend_factor == pytest.approx(factor)
        assert by_day[GAP[0]].dividend_factor is None and by_day[GAP[2]].dividend_factor is None
        assert frame.loc[pd.Timestamp(ex_day), "Dividends"] == pytest.approx(0.50)
        np.testing.assert_allclose(frame["Close"].iloc[:31], raw_closes(DAYS[:31]) * factor)
        np.testing.assert_allclose(frame["Close"].iloc[31:], raw_closes(DAYS[31:33]))
        assert frame["Dividends"].sum() == pytest.approx(0.50)

    def test_a_special_only_dividend_scales_nothing_but_is_recorded(self):
        ex_day = GAP[1]
        stored = yahoo_frame()
        frame, filled = splice(stored, {}, source_frame(), [{"ex_date": ex_day, "ordinary": 0.0, "special": 2.0}])
        assert next(bar for bar in filled if bar.bar_date == ex_day).dividend_factor == 1.0
        np.testing.assert_allclose(frame["Close"], raw_closes(DAYS[:33]))
        assert frame.loc[pd.Timestamp(ex_day), "Dividends"] == pytest.approx(2.0)

    def test_a_second_night_on_top_of_the_first_equals_filling_the_whole_gap_at_once(self):
        dividends = [{"ex_date": GAP[1], "ordinary": 0.40, "special": 0.0}]
        stored = yahoo_frame()
        whole, _ = splice(stored, {}, source_frame(), dividends)
        first_frame, first_filled = splice(stored, {}, source_frame(DAYS[:32]), dividends)
        open_fills = {bar.bar_date: bar.dividend_factor for bar in first_filled}
        assert len(first_filled) == 2
        second, filled = splice(first_frame, open_fills, source_frame(), dividends)
        assert [bar.bar_date for bar in filled] == GAP
        pd.testing.assert_frame_equal(second, whole, check_freq=False)


class TestRefusals:
    def test_a_split_in_the_source_history_is_none(self):
        source = source_frame()
        source.loc[source.index < GAP_DAYS[0], ["Open", "High", "Low", "Close"]] /= 2
        assert splice(yahoo_frame(), {}, source, []) is None

    def test_fewer_than_five_shared_dates_is_none(self):
        assert splice(yahoo_frame(), {}, source_frame(DAYS[26:33]), []) is None

    def test_one_wild_overlap_ratio_is_none(self):
        source = source_frame()
        source.loc[DAYS[25], "Close"] *= 1.05
        assert splice(yahoo_frame(), {}, source, []) is None

    def test_an_empty_stored_history_is_none(self):
        assert splice(yahoo_frame().iloc[:0], {}, source_frame(), []) is None


class TestAgreeingShare:
    """The last 20 shared bars are compared; agreeing_share is the part of them that must lie close to the median ratio."""

    @staticmethod
    def with_bad_bars(count):
        source = source_frame()
        source.loc[DAYS[10:10 + count], "Close"] *= 1.05
        return source

    def test_one_bad_overlap_bar_fills_with_a_lower_share_and_not_with_the_default(self):
        source = self.with_bad_bars(1)
        assert splice(yahoo_frame(), {}, source, []) is None
        frame, filled = splice(yahoo_frame(), {}, source, [], agreeing_share=0.8)
        assert [bar.bar_date for bar in filled] == GAP
        np.testing.assert_allclose(frame["Close"].tail(3), raw_closes(GAP_DAYS))

    def test_a_fifth_of_bad_bars_is_the_limit(self):
        assert splice(yahoo_frame(), {}, self.with_bad_bars(4), [], agreeing_share=0.8) is not None
        assert splice(yahoo_frame(), {}, self.with_bad_bars(5), [], agreeing_share=0.8) is None

    def test_a_median_ratio_off_by_one_percent_refuses_whatever_the_share(self):
        source = source_frame()
        source[["Open", "High", "Low", "Close"]] *= 1.01
        assert splice(yahoo_frame(), {}, source, [], agreeing_share=0.8) is None


class TestYahooBars:
    def test_fills_are_dropped_and_their_dividend_factors_taken_out_again(self):
        dividends = [{"ex_date": GAP[1], "ordinary": 0.40, "special": 0.0}]
        stored = yahoo_frame()
        frame, filled = splice(stored, {}, source_frame(), dividends)
        open_fills = {bar.bar_date: bar.dividend_factor for bar in filled}
        back = yahoo_bars(frame, open_fills)
        assert len(back) == 30
        pd.testing.assert_frame_equal(back, stored, check_freq=False)

    def test_without_fills_the_history_is_returned_whole(self):
        stored = yahoo_frame()
        pd.testing.assert_frame_equal(yahoo_bars(stored, {}), stored, check_freq=False)

    def test_a_history_of_fills_only_gives_nothing(self):
        stored = yahoo_frame()
        assert yahoo_bars(stored, {iso(d): None for d in stored.index}).empty
