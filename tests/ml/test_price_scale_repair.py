"""Stored quant_signals rows follow the history file's price scale after a split or a quote-unit change.

The "true" history has 420 bars; the file holds its last 340, so stored rows exist before the file's first bar,
in its first 252 bars (too few earlier bars to compute every column) and after them.
"""
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db.database import get_connection
from ml.ml_backfill_engine import rebuild_quant_history, spy_benchmark_frame
from ml.price_scale_repair import FULL_SWEEP_SCAN_TYPE, rebuild_rescaled_rows
from quant.indicators import QUANT_HISTORY_COLUMNS, compute_quant_indicator_frame

from .test_anomaly_engine import _make_ohlcv_dated

pytestmark = pytest.mark.restore_tables("quant_signals", "quant_scan_states", "score_history")

BARS, BEFORE_FILE = 420, 80
COLUMNS = (*QUANT_HISTORY_COLUMNS, "week52_pct")
PRICES = ["Open", "High", "Low", "Close"]
BANDS = {"price_q10": 0.9, "price_q50": 1.02, "price_q90": 1.1, "vp_poc": 0.95}
TODAY = datetime.now(timezone.utc)


def rescaled(frame, days, factor, split=True):
    """The frame as it read before a split (price times factor, volume divided by it) or before a unit change."""
    frame = frame.copy()
    frame.iloc[days, [frame.columns.get_loc(column) for column in PRICES]] *= factor
    if split:
        frame.iloc[days, frame.columns.get_loc("Volume")] /= factor
    return frame


class World:
    def __init__(self):
        true = _make_ohlcv_dated(BARS)
        true["Volume"] *= 2
        true.index = pd.bdate_range(end=TODAY.date(), periods=BARS)
        self.true = true
        self.files = {}
        self.spy = spy_benchmark_frame(true)
        self.spy_loads = 0

    def load(self, ticker, **_):
        return self.files.get(ticker)

    def load_spy(self):
        self.spy_loads += 1
        return self.spy

    def seed(self, ticker, as_stored, skip=(), **extra):
        """Rows as a scan stored them, each indicator computed over as_stored; the file is the true history's end."""
        self.files.setdefault(ticker, self.true.iloc[BEFORE_FILE:])
        indicators = compute_quant_indicator_frame(as_stored, self.spy)
        columns = ("close_price", "volume", *COLUMNS, *BANDS, "quantile_scored_at", "anomaly_score")
        conn = get_connection()
        try:
            for at, (stamp, bar) in enumerate(as_stored.iterrows()):
                if at in skip:
                    continue
                values = [None if pd.isna(indicators.at[stamp, column]) else float(indicators.at[stamp, column]) for column in COLUMNS]
                conn.execute(f"INSERT INTO quant_signals (ticker, date, {', '.join(columns)}) VALUES (?, ?, {', '.join('?' * len(columns))})",
                             (ticker, day_of(stamp), float(bar["Close"]), int(bar["Volume"]), *values, *(bar["Close"] * share for share in BANDS.values()), "2026-01-01 00:00:00", 0.5))
            conn.commit()
        finally:
            conn.close()


@pytest.fixture
def world():
    conn = get_connection()
    conn.execute("DELETE FROM quant_signals")
    conn.execute("DELETE FROM quant_scan_states")
    conn.commit()
    conn.close()
    world = World()
    with patch("ml.price_scale_repair.load_or_fetch_daily_history", side_effect=world.load), \
         patch("ml.price_scale_repair.download_spy_benchmark", side_effect=world.load_spy):
        yield world


def day_of(stamp):
    return stamp.strftime("%Y-%m-%d")


def stored(ticker="ZZS"):
    conn = get_connection()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM quant_signals WHERE ticker = ? ORDER BY date", (ticker,)).fetchall()]
    finally:
        conn.close()


def execute(sql, *values):
    conn = get_connection()
    try:
        conn.execute(sql, values)
        conn.commit()
    finally:
        conn.close()


def sweep_again():
    execute("DELETE FROM quant_scan_states")
    return rebuild_rescaled_rows()


def file_indicators(world):
    return compute_quant_indicator_frame(world.true.iloc[BEFORE_FILE:], world.spy)


class TestSplit:
    def test_every_stored_row_moves_to_the_files_scale(self, world):
        split = 380
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0), skip=(150, 400))
        before = stored()
        assert rebuild_rescaled_rows() == 1
        rows = stored()
        assert len(rows) == len(before) == BARS - 2
        true_close = dict(zip(map(day_of, world.true.index), world.true["Close"]))
        true_volume = dict(zip(map(day_of, world.true.index), world.true["Volume"]))
        assert [row["close_price"] for row in rows] == pytest.approx([true_close[row["date"]] for row in rows])
        assert [row["volume"] for row in rows] == pytest.approx([true_volume[row["date"]] for row in rows], abs=2)
        # The newest bar's volume-profile levels are computed again.
        for row in rows[:-1]:
            assert [row[column] / row["close_price"] for column in BANDS] == pytest.approx(list(BANDS.values()))
            assert row["quantile_scored_at"] == "2026-01-01 00:00:00"

    def test_computable_rows_are_recomputed_in_full(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        execute("INSERT INTO score_history (ticker, date, score, signal) VALUES ('ZZS', ?, 31, 'NEUTRAL')", day_of(world.true.index[-1]))
        rebuild_rescaled_rows()
        expected = file_indicators(world)
        rows = stored()[BEFORE_FILE + 252:]
        for row, (_, values) in zip(rows, expected.iloc[252:].iterrows()):
            assert [row[column] for column in COLUMNS] == pytest.approx([values[column] for column in COLUMNS]), row["date"]
            assert row["anomaly_score"] is None
        assert rows[-1]["composite_score"] == 31

    def test_older_rows_take_full_windows_from_the_file_and_scale_the_rest(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        before = stored()
        rebuild_rescaled_rows()
        rows, computed = stored(), file_indicators(world)

        at_150, old, values = rows[BEFORE_FILE + 150], before[BEFORE_FILE + 150], computed.iloc[150]
        for column in ("rsi_14", "macd", "macd_signal", "macd_hist", "sma_50", "volume_surge", "bullish_cross", "mom_1m", "mom_3m", "mom_6m",
                       "atr_pct", "hist_vol_20", "rel_strength_5d", "rel_strength_20d"):
            assert at_150[column] == pytest.approx(values[column]), column
        assert at_150["sma_200"] == pytest.approx(old["sma_200"] / 2)
        assert at_150["week52_pct"] == old["week52_pct"]
        assert at_150["anomaly_score"] == 0.5

        at_10, old = rows[BEFORE_FILE + 10], before[BEFORE_FILE + 10]
        for column in ("rsi_14", "atr_pct", "bullish_cross", "volume_surge", "mom_1m", "hist_vol_20"):
            assert at_10[column] == old[column] is not None, column
        for column in ("macd", "macd_signal", "macd_hist", "sma_50"):
            assert at_10[column] == pytest.approx(old[column] / 2), column

        before_file, old = rows[60], before[60]
        assert before_file["sma_50"] == pytest.approx(old["sma_50"] / 2)
        assert before_file["rsi_14"] == old["rsi_14"] and before_file["mom_1m"] == old["mom_1m"]

    def test_a_look_back_across_the_step_is_recomputed_or_emptied(self, world):
        split = BEFORE_FILE + 100
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0))
        rebuild_rescaled_rows()
        rows, computed = stored(), file_indicators(world)
        for at in (100, 110, 120):
            assert rows[BEFORE_FILE + at]["sma_200"] is None and rows[BEFORE_FILE + at]["week52_pct"] is None
        for at in (121, 160, 225, 230, 250):
            row = rows[BEFORE_FILE + at]
            assert row["mom_1m"] == pytest.approx(computed["mom_1m"].iloc[at])
            assert row["mom_6m"] == (pytest.approx(computed["mom_6m"].iloc[at]) if at >= 126 else None)
            assert row["sma_200"] == (pytest.approx(computed["sma_200"].iloc[at]) if at >= 199 else None)
            assert row["mom_12m_skip1m"] is None and row["week52_pct"] is None
        assert rows[split - 1]["mom_6m"] is not None
        newest = rows[BEFORE_FILE + 300]
        assert newest["mom_12m_skip1m"] == pytest.approx(computed["mom_12m_skip1m"].iloc[300])

    def test_a_momentum_whose_two_closes_lie_before_the_step_stays(self, world):
        """mom_12m_skip1m compares the closes 21 and 252 bars back."""
        split = BEFORE_FILE + 190
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0))
        before = stored()
        rebuild_rescaled_rows()
        rows = stored()
        for at in (split, split + 20):
            assert rows[at]["mom_12m_skip1m"] == before[at]["mom_12m_skip1m"] is not None
        assert rows[split + 21]["mom_12m_skip1m"] is None

    def test_values_still_warming_up_across_the_step_are_emptied(self, world):
        split = BEFORE_FILE + 10
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0))
        before = stored()
        rebuild_rescaled_rows()
        rows, computed = stored(), file_indicators(world)
        smoothed = ("rsi_14", "macd", "macd_signal", "macd_hist", "atr_pct", "bullish_cross")
        for at in (split, split + 30, split + 89):
            assert [rows[at][column] for column in smoothed] == [None] * 6, at
        for column in ("rsi_14", "atr_pct", "bullish_cross", "hist_vol_20", "volume_surge", "rel_strength_20d"):
            assert rows[split - 1][column] == before[split - 1][column] is not None, column
        for at, column, empty in ((4, "rel_strength_5d", False), (8, "volume_surge", True), (9, "volume_surge", False),
                                  (9, "hist_vol_20", True), (10, "hist_vol_20", False), (9, "rel_strength_20d", True)):
            assert (rows[split + at][column] is None) == empty, (at, column)
        assert rows[split + 90]["rsi_14"] == pytest.approx(computed["rsi_14"].iloc[100])

    def test_a_day_without_a_bar_after_the_step_loses_its_false_look_backs(self, world):
        split = 360
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0))
        missing = [split - 1, split, split + 1, split + 30]
        world.files["ZZS"] = world.true.drop(world.true.index[missing]).iloc[BEFORE_FILE:]
        before = stored()
        rebuild_rescaled_rows()
        rows = stored()
        assert [row["close_price"] for row in rows] == pytest.approx(world.true["Close"].tolist())
        assert rows[split - 1]["mom_1m"] == before[split - 1]["mom_1m"] and rows[split - 1]["sma_200"] is not None
        for at in (split, split + 1):
            assert [rows[at][column] for column in ("mom_1m", "sma_50", "sma_200", "rsi_14", "hist_vol_20")] == [None] * 5
            assert rows[at]["mom_12m_skip1m"] == before[at]["mom_12m_skip1m"]
        assert rows[split + 30]["mom_1m"] == before[split + 30]["mom_1m"] is not None
        assert rows[split + 30]["mom_3m"] is None and rows[split + 30]["mom_12m_skip1m"] is None

    def test_rows_stored_after_the_file_was_adjusted_keep_their_look_backs(self, world):
        split = BEFORE_FILE + 100
        world.seed("ZZS", rescaled(world.true, slice(0, split), 2.0))
        right = compute_quant_indicator_frame(world.true, world.spy)
        for stamp, values in right.iloc[split:].iterrows():
            execute(f"UPDATE quant_signals SET {', '.join(f'{column} = ?' for column in COLUMNS)} WHERE ticker = 'ZZS' AND date = ?",
                    *(None if pd.isna(values[column]) else float(values[column]) for column in COLUMNS), day_of(stamp))
        rebuild_rescaled_rows()
        rows = stored()
        for at in range(split + 80, split + 152):
            for column in ("sma_200", "mom_12m_skip1m", "week52_pct"):
                expected = right[column].iloc[at]
                assert rows[at][column] == (None if pd.isna(expected) else pytest.approx(expected)), (at, column)

    def test_rows_older_than_the_file_that_stay_unconverted_are_logged(self, world, caplog):
        """A real fall of half before the file's first bar looks like the split itself, so the conversion stops there."""
        real = world.true.copy()
        real.iloc[:40, [real.columns.get_loc(column) for column in PRICES]] *= 0.5
        world.seed("ZZS", rescaled(real, slice(0, 400), 2.0))
        with caplog.at_level(logging.WARNING, logger="ml.price_scale_repair"):
            assert rebuild_rescaled_rows() == 1
        assert "keep their stored scale" in caplog.text

    def test_a_second_run_changes_nothing(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0), skip=(150,))
        assert rebuild_rescaled_rows() == 1
        after = stored()
        with patch("ml.price_scale_repair.mark_quant_signals_written") as mark:
            assert sweep_again() == 0
        mark.assert_not_called()
        assert stored() == after

    def test_a_change_marks_the_reports_as_outdated(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        with patch("ml.price_scale_repair.mark_quant_signals_written") as mark:
            rebuild_rescaled_rows()
        mark.assert_called_once_with()

    def test_a_row_without_a_close_stays_without_one(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0), skip=(390,))
        day = day_of(world.true.index[390])
        execute("INSERT INTO quant_signals (ticker, date, sentiment_score) VALUES ('ZZS', ?, 0.3)", day)
        rebuild_rescaled_rows()
        row = next(row for row in stored() if row["date"] == day)
        assert row["close_price"] is None and row["sma_50"] is None and row["sentiment_score"] == 0.3


class TestRowsBeforeTheFile:
    @pytest.mark.parametrize("first_off, right_rows", [(BEFORE_FILE, BEFORE_FILE), (BEFORE_FILE - 30, BEFORE_FILE - 30)])
    def test_rows_already_on_the_files_scale_stay(self, world, first_off, right_rows):
        """A run on another scale that starts at the file's first bar, or before it."""
        world.seed("ZZS", rescaled(world.true, slice(first_off, 300), 100.0, split=False))
        before = stored()
        assert rebuild_rescaled_rows() == 1
        rows = stored()
        assert rows[:right_rows] == before[:right_rows]
        assert [row["close_price"] for row in rows] == pytest.approx(world.true["Close"].tolist())

    def test_one_bad_first_covered_row_changes_only_itself(self, world):
        world.seed("ZZS", rescaled(world.true, slice(BEFORE_FILE, BEFORE_FILE + 1), 100.0, split=False))
        before = stored()
        assert rebuild_rescaled_rows() == 1
        rows = stored()
        assert rows[:BEFORE_FILE] == before[:BEFORE_FILE]
        assert rows[BEFORE_FILE]["close_price"] == pytest.approx(world.true["Close"].iloc[BEFORE_FILE])


class TestOtherSteps:
    def test_a_unit_change_keeps_the_volume_before_the_file(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 100.0, split=False))
        before = stored()
        rebuild_rescaled_rows()
        rows = stored()
        assert [row["close_price"] for row in rows] == pytest.approx(world.true["Close"].tolist())
        assert [row["volume"] for row in rows] == [row["volume"] for row in before]

    def test_a_flip_in_the_middle_leaves_the_computable_rows_before_it(self, world):
        flipped = rescaled(world.true, slice(360, 380), 100.0, split=False)
        world.seed("ZZS", flipped)
        execute("UPDATE quant_signals SET rsi_14 = 1.0 WHERE ticker = 'ZZS' AND date = ?", day_of(world.true.index[359]))
        before = stored()
        assert rebuild_rescaled_rows() == 1
        rows = stored()
        assert [row["close_price"] for row in rows] == pytest.approx(world.true["Close"].tolist())
        assert rows[BEFORE_FILE + 252:360] == before[BEFORE_FILE + 252:360]
        assert sweep_again() == 0

    def test_a_step_on_a_bar_the_file_cannot_compute_is_settled_in_one_run(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        file = world.true.iloc[BEFORE_FILE:].copy()
        file.iloc[379 - BEFORE_FILE:381 - BEFORE_FILE, file.columns.get_loc("High")] = np.nan
        world.files["ZZS"] = file
        assert rebuild_rescaled_rows() == 1
        assert [row["close_price"] for row in stored()] == pytest.approx(world.true["Close"].tolist())
        assert sweep_again() == 0

    def test_bars_after_a_dead_quote_do_not_bring_the_ticker_back(self, world):
        file = world.true.iloc[BEFORE_FILE:].copy()
        file.iloc[-60:-2, [file.columns.get_loc(column) for column in PRICES]] = 100.0
        file.iloc[-60:-2, file.columns.get_loc("Volume")] = 0.0
        world.files["ZZS"] = file
        as_stored = pd.concat([world.true.iloc[:BEFORE_FILE], file])
        world.seed("ZZS", rescaled(as_stored, slice(-1, None), 3.0))
        before = stored()
        assert rebuild_rescaled_rows() == 0
        assert stored() == before

    def test_slow_dividend_drift_is_left_alone(self, world):
        drift = np.linspace(1.5, 1.0, BARS)
        drifted = world.true.copy()
        for column in PRICES:
            drifted[column] *= drift
        world.seed("ZZS", drifted)
        before = stored()
        assert rebuild_rescaled_rows() == 0
        assert stored() == before
        assert world.spy_loads == 0

    def test_drift_beyond_the_rewritten_rows_is_no_new_step(self, world):
        as_stored = world.true.copy()
        for column in PRICES:
            as_stored[column] *= np.linspace(4.0, 1.0, BARS)
        world.seed("ZZS", rescaled(as_stored, slice(0, BEFORE_FILE + 20), 2.0))
        assert rebuild_rescaled_rows() == 1
        assert [row["close_price"] for row in stored()[BEFORE_FILE:]] == pytest.approx(world.true["Close"].iloc[BEFORE_FILE:].tolist())
        assert sweep_again() == 0

    def test_a_dividend_offset_is_taken_out_through_the_newest_row(self, world):
        as_stored = world.true.copy()
        for column in PRICES:
            as_stored[column] *= 1.08
        world.seed("ZZS", rescaled(as_stored, slice(0, BEFORE_FILE + 20), 2.0))
        rebuild_rescaled_rows()
        assert stored()[-1]["close_price"] == pytest.approx(world.true["Close"].iloc[-1])
        assert stored()[BEFORE_FILE + 280]["close_price"] == pytest.approx(world.true["Close"].iloc[BEFORE_FILE + 280])

    def test_a_jump_the_file_holds_itself_leaves_the_ticker_alone(self, world, caplog):
        world.seed("ZZS", rescaled(world.true, slice(0, 200), 2.0))
        world.files["ZZS"] = rescaled(world.true, slice(300, None), 3.0).iloc[BEFORE_FILE:]
        before = stored()
        with caplog.at_level(logging.INFO, logger="ml.price_scale_repair"):
            assert rebuild_rescaled_rows() == 0
        assert stored() == before
        assert len(caplog.records) == 1 and "1 left alone" in caplog.text

    def test_a_file_that_ends_on_the_old_scale_before_the_newest_rows_is_not_followed(self, world):
        as_stored = rescaled(world.true, slice(200, None), 2.0)
        world.seed("ZZS", as_stored)
        world.files["ZZS"] = world.true.iloc[BEFORE_FILE:-10]
        before = stored()
        assert rebuild_rescaled_rows() == 0
        assert stored() == before


class TestWhichTickersAreChecked:
    def sweeps(self):
        conn = get_connection()
        try:
            return [tuple(row) for row in conn.execute("SELECT scan_date, status FROM quant_scan_states WHERE scan_type = ?", (FULL_SWEEP_SCAN_TYPE,)).fetchall()]
        finally:
            conn.close()

    def mark_sweep(self, days_ago):
        execute("INSERT INTO quant_scan_states (scan_date, scan_type, status) VALUES (?, ?, 'COMPLETED')", day_of(TODAY - timedelta(days=days_ago)), FULL_SWEEP_SCAN_TYPE)

    def test_the_first_night_checks_every_ticker_and_remembers_it(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 200), 2.0))
        assert rebuild_rescaled_rows() == 1
        assert self.sweeps() == [(day_of(TODAY), "COMPLETED")]

    @pytest.mark.parametrize("days_ago, done", [(6, 0), (7, 1)])
    def test_an_old_step_waits_for_the_next_sweep(self, world, days_ago, done):
        world.seed("ZZS", rescaled(world.true, slice(0, 200), 2.0))
        self.mark_sweep(days_ago)
        assert rebuild_rescaled_rows() == done

    def test_a_recent_step_is_repaired_between_sweeps(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, BARS - 3), 2.0))
        world.seed("ZZT", world.true)
        self.mark_sweep(1)
        world.files["ZZT"] = None
        with patch("ml.price_scale_repair.load_or_fetch_daily_history", side_effect=world.load) as load:
            assert rebuild_rescaled_rows() == 1
        assert {call.args[0] for call in load.call_args_list} == {"ZZS"}
        assert len(self.sweeps()) == 1

    def test_a_ticker_waits_for_spys_history_and_keeps_the_sweep_open(self, world):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        before, spy = stored(), world.spy
        world.spy = spy.iloc[:-1]
        assert rebuild_rescaled_rows() == 0
        world.spy = None
        assert rebuild_rescaled_rows() == 0
        assert stored() == before and self.sweeps() == []
        world.spy = spy
        assert rebuild_rescaled_rows() == 1
        assert len(self.sweeps()) == 1

    def test_a_failing_ticker_does_not_stop_the_others(self, world):
        for ticker in ("ZZA", "ZZS"):
            world.seed(ticker, rescaled(world.true, slice(0, 380), 2.0))
        world.files["ZZA"] = pd.DataFrame({"Volume": [1.0]}, index=world.true.index[-1:])
        assert rebuild_rescaled_rows() == 1

    def test_a_failure_keeps_the_sweep_open_for_at_most_three_nights(self, world, caplog):
        world.seed("ZZA", world.true)
        world.files["ZZA"] = pd.DataFrame({"Volume": [1.0]}, index=world.true.index[-1:])
        self.mark_sweep(9)
        statuses = []
        for days_ago in (2, 1, 0):
            with patch("ml.price_scale_repair.datetime") as clock:
                clock.now.return_value = TODAY - timedelta(days=days_ago)
                rebuild_rescaled_rows()
            statuses.append(self.sweeps()[-1])
        assert [status for _, status in statuses] == ["FAILED", "FAILED", "COMPLETED"]
        assert "still fail after 3 nights" in caplog.text
        with patch("ml.price_scale_repair.load_or_fetch_daily_history") as load:
            rebuild_rescaled_rows()
        load.assert_not_called()

    def test_a_repair_is_logged_with_its_extent(self, world, caplog):
        world.seed("ZZS", rescaled(world.true, slice(0, 380), 2.0))
        with caplog.at_level(logging.INFO, logger="ml.price_scale_repair"):
            rebuild_rescaled_rows()
        lines = [record.getMessage() for record in caplog.records if "ZZS" in record.getMessage()]
        assert lines == [f"Price scale of ZZS repaired: 88 row(s) rewritten, {BARS - 88} in part, {day_of(world.true.index[0])} to {day_of(world.true.index[-1])}, largest price factor 0.5."]

    def test_indicators_are_not_computed_without_a_step(self, world):
        world.seed("ZZS", world.true)
        with patch("ml.price_scale_repair.compute_quant_indicator_frame") as frame:
            assert rebuild_rescaled_rows() == 0
        frame.assert_not_called()


def test_a_history_rewrite_keeps_the_predicted_return_of_the_price_bands(world):
    world.seed("ZZS", rescaled(world.true, slice(0, None), 1.1, split=False))
    day, unpriced = (day_of(world.true.index[at]) for at in (-5, -6))
    execute("UPDATE quant_signals SET close_price = NULL WHERE ticker = 'ZZS' AND date = ?", unpriced)
    old = next(row for row in stored() if row["date"] == unpriced)
    rebuild_quant_history("ZZS", world.files["ZZS"], unpriced, spy_df=world.spy)
    rows = {row["date"]: row for row in stored()}
    assert [rows[day][column] / rows[day]["close_price"] for column in BANDS] == pytest.approx(list(BANDS.values()))
    assert rows[day]["quantile_scored_at"] == "2026-01-01 00:00:00"
    assert [rows[unpriced][column] for column in BANDS] == [old[column] for column in BANDS]
    assert rows[day_of(world.true.index[-1])]["vp_poc"] != pytest.approx(world.true["Close"].iloc[-1] * 0.95)
