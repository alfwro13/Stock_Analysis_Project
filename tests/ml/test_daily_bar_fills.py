"""Filled daily bars (data_sources/bar_fills.py) in ML: training leaves out rows and bars from the first fill on until Yahoo's bar has replaced it and the rows were recomputed."""
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data_sources import bar_fills
from data_sources.splice import FilledBar
from db.database import get_connection
from ml.anomaly_engine import AnomalyEngine
from ml.ml_features import TRAINING_HISTORY_QUERY

from .test_anomaly_engine import _make_ohlcv_dated

pytestmark = pytest.mark.restore_tables("quant_signals", "daily_bar_fills", "data_provenance")

DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-11-02", periods=8)]


def seed_quant_rows(*tickers):
    conn = get_connection()
    try:
        for ticker in tickers:
            for day in DATES:
                conn.execute(
                    "INSERT INTO quant_signals (ticker, date, close_price, volume, mom_1m, mom_12m_skip1m, atr_pct, hist_vol_20, rel_strength_5d, rel_strength_20d) "
                    "VALUES (?, ?, 100.0, 1000, 0.1, 0.2, 0.02, 0.3, 0.01, 0.02)", (ticker, day))
        conn.commit()
    finally:
        conn.close()


def training_rows():
    conn = get_connection()
    try:
        found = {}
        for row in conn.execute(TRAINING_HISTORY_QUERY).fetchall():
            if row["ticker"].startswith("ZZQ"):
                found.setdefault(row["ticker"], []).append(row["date"])
        return found
    finally:
        conn.close()


def fill(ticker, *days):
    bar_fills.record(ticker, "finviz", [FilledBar(day, 100.0, 1.0, 1.0, None) for day in days], 1_700_000_000.0)


class TestTrainingHistoryQuery:
    def test_rows_stop_before_the_first_open_fill_and_other_tickers_are_unaffected(self):
        seed_quant_rows("ZZQ1", "ZZQ2")
        fill("ZZQ1", DATES[5], DATES[6])
        rows = training_rows()
        assert rows["ZZQ1"] == DATES[:5]
        assert rows["ZZQ2"] == DATES

    def test_a_replaced_fill_still_withholds_the_rows_until_they_are_recomputed(self):
        seed_quant_rows("ZZQ1")
        fill("ZZQ1", DATES[5])
        bar_fills.mark_replaced("ZZQ1", {DATES[5]: 100.5})
        assert training_rows()["ZZQ1"] == DATES[:5]

    def test_all_rows_are_read_again_once_the_rebuild_is_marked(self):
        seed_quant_rows("ZZQ1")
        fill("ZZQ1", DATES[5])
        bar_fills.mark_replaced("ZZQ1", {DATES[5]: 100.5})
        bar_fills.mark_rebuilt("ZZQ1", [DATES[5]])
        assert training_rows()["ZZQ1"] == DATES

    def test_a_ticker_whose_only_fill_is_on_its_first_row_has_no_training_rows(self):
        seed_quant_rows("ZZQ1")
        fill("ZZQ1", DATES[0])
        assert "ZZQ1" not in training_rows()


class TestRebuildReplacedFills:
    @pytest.fixture
    def world(self):
        history = _make_ohlcv_dated(300)
        spy = history.copy()
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=spy) as spy_call, \
             patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=history), \
             patch("ml.ml_backfill_engine.rebuild_quant_history", return_value=5) as rebuild:
            yield {"history": history, "spy": spy, "rebuild": rebuild, "spy_call": spy_call}

    def days(self, world):
        return [d.strftime("%Y-%m-%d") for d in world["history"].index[-3:]]

    def test_recomputes_from_the_first_replaced_day_and_marks_it_rebuilt(self, world):
        from ml.ml_backfill_engine import rebuild_replaced_fills

        days = self.days(world)
        fill("ZZR", *days)
        bar_fills.mark_replaced("ZZR", {days[1]: 100.0, days[2]: 100.0})
        assert rebuild_replaced_fills() == 1
        args = world["rebuild"].call_args
        assert args.args[0] == "ZZR" and args.args[2] == days[1] and args.kwargs["spy_df"] is world["spy"]
        assert bar_fills.awaiting_rebuild() == {}
        assert bar_fills.first_open_days() == {"ZZR": days[0]}

    def test_an_open_fill_is_not_rebuilt(self, world):
        from ml.ml_backfill_engine import rebuild_replaced_fills

        fill("ZZR", *self.days(world))
        assert rebuild_replaced_fills() == 0
        world["rebuild"].assert_not_called()
        world["spy_call"].assert_not_called()

    def test_waits_while_spys_history_ends_before_the_replaced_day(self, world):
        from ml.ml_backfill_engine import rebuild_replaced_fills

        days = self.days(world)
        fill("ZZR", days[2])
        bar_fills.mark_replaced("ZZR", {days[2]: 100.0})
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=world["spy"].iloc[:-1]):
            assert rebuild_replaced_fills() == 0
        world["rebuild"].assert_not_called()
        assert bar_fills.awaiting_rebuild() == {"ZZR": [days[2]]}

    def test_a_failing_ticker_stays_waiting_and_does_not_stop_the_others(self, world):
        from ml.ml_backfill_engine import rebuild_replaced_fills

        days = self.days(world)
        for ticker in ("ZZR1", "ZZR2"):
            fill(ticker, days[0])
            bar_fills.mark_replaced(ticker, {days[0]: 100.0})
        world["rebuild"].side_effect = [RuntimeError("boom"), 5]
        assert rebuild_replaced_fills() == 1
        assert list(bar_fills.awaiting_rebuild()) == ["ZZR1"]


class TestAnomalyTrainAll:
    def test_trains_only_on_the_bars_before_the_first_open_fill(self, tmp_path):
        history = _make_ohlcv_dated(120)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        history.to_parquet(parquet_dir / "ZZA.parquet")
        history.to_parquet(parquet_dir / "ZZB.parquet")
        first_fill = history.index[-2].strftime("%Y-%m-%d")
        fill("ZZA", first_fill, history.index[-1].strftime("%Y-%m-%d"))
        engine = AnomalyEngine()
        engine.models_dir = tmp_path
        engine.train_one = MagicMock()
        engine.train_all(["ZZA", "ZZB"], parquet_dir)
        trained = {call.args[0]: call.args[1] for call in engine.train_one.call_args_list}
        assert trained["ZZA"].index[-1] == history.index[-3] and len(trained["ZZA"]) == 118
        assert len(trained["ZZB"]) == 120


class TestRebuildRescaledRows:
    @pytest.fixture
    def world(self):
        from ml.ml_backfill_engine import spy_benchmark_frame

        history = _make_ohlcv_dated(330)
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=spy_benchmark_frame(history.copy())) as spy_call, \
             patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=history):
            yield {"history": history, "spy_call": spy_call}

    @staticmethod
    def seed(ticker, history, off_scale_days, factor=100.0):
        conn = get_connection()
        try:
            closes = history["Close"]
            for stamp, close in closes.iloc[-40:].items():
                day = stamp.strftime("%Y-%m-%d")
                conn.execute("INSERT INTO quant_signals (ticker, date, close_price, sma_50, price_q10, vp_poc) VALUES (?, ?, ?, 1.0, 2.0, 3.0)",
                             (ticker, day, close * (factor if stamp in closes.index[off_scale_days] else 1.0)))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def closes(ticker):
        conn = get_connection()
        try:
            return [row["close_price"] for row in conn.execute("SELECT close_price FROM quant_signals WHERE ticker = ? ORDER BY date", (ticker,)).fetchall()]
        finally:
            conn.close()

    def test_rows_on_another_scale_follow_the_history_file_once(self, world):
        from ml.ml_backfill_engine import rebuild_rescaled_rows

        self.seed("ZZS", world["history"], slice(-20, -5))
        assert rebuild_rescaled_rows() == 1
        assert self.closes("ZZS") == pytest.approx(world["history"]["Close"].iloc[-40:].tolist())
        conn = get_connection()
        try:
            rows = conn.execute("SELECT price_q10, vp_poc FROM quant_signals WHERE ticker = 'ZZS' ORDER BY date").fetchall()
        finally:
            conn.close()
        assert [row["price_q10"] for row in rows] == [2.0] * 20 + [None] * 15 + [2.0] * 5
        assert [row["vp_poc"] for row in rows[20:35]] == [None] * 15
        assert rebuild_rescaled_rows() == 0

    def test_a_real_price_range_is_left_alone(self, world):
        from ml.ml_backfill_engine import rebuild_rescaled_rows

        self.seed("ZZS", world["history"], slice(-20, -5), factor=50.0)
        before = self.closes("ZZS")
        assert rebuild_rescaled_rows() == 0
        assert self.closes("ZZS") == before
        world["spy_call"].assert_not_called()

    def test_a_jump_the_history_file_holds_too_is_not_recomputed(self, world):
        from ml.ml_backfill_engine import rebuild_rescaled_rows

        world["history"].loc[world["history"].index[-10:], ["Open", "High", "Low", "Close"]] *= 100
        self.seed("ZZS", world["history"], slice(0, 0))
        with patch("ml.ml_backfill_engine.rebuild_quant_history") as rebuild:
            assert rebuild_rescaled_rows() == 0
        rebuild.assert_not_called()


class TestUpdateAllData:
    @staticmethod
    def run(rebuild):
        from data_engine import DataEngine

        engine = DataEngine.__new__(DataEngine)
        order = MagicMock()
        order.attach_mock(rebuild, "rebuild")
        with patch.object(engine, "fetch_market_baseline"), \
             patch.object(engine, "get_all_tickers", return_value=["AAPL"]), \
             patch.object(DataEngine, "in_scope_fx_pairs", return_value=[]), \
             patch.object(engine, "bulk_download_historical") as daily, \
             patch.object(engine, "bulk_download_intraday") as intraday, \
             patch.object(engine, "drip_feed_fundamentals") as fundamentals:
            order.attach_mock(daily, "daily")
            order.attach_mock(intraday, "intraday")
            engine.update_all_data()
        return [call[0] for call in order.mock_calls], fundamentals

    def test_the_rebuild_runs_after_the_bulk_download(self):
        with patch("ml.ml_backfill_engine.rebuild_replaced_fills") as rebuild:
            names, _ = self.run(rebuild)
        assert names[:3] == ["daily", "rebuild", "intraday"]

    def test_a_failing_rebuild_does_not_stop_the_rest_of_the_update(self):
        with patch("ml.ml_backfill_engine.rebuild_replaced_fills", side_effect=RuntimeError("boom")) as rebuild, \
             patch("ml.ml_backfill_engine.rebuild_rescaled_rows", side_effect=RuntimeError("boom")) as rescaled:
            _, fundamentals = self.run(rebuild)
        rescaled.assert_called_once_with()
        fundamentals.assert_called_once_with(["AAPL"])
