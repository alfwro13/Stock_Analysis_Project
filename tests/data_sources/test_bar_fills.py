"""Daily bar fills: the ledger, persist_fallback_bars() and how write_daily_history() treats open fills when Yahoo answers again."""
import os
import sqlite3

import numpy as np
import pandas as pd
import pytest

import daily_history_writer as writer
from data_sources import bar_fills, provenance
from data_sources.splice import FilledBar
from data_sources.types import Dataset
from db.database import get_connection
from utils import write_parquet_atomic

from .test_splice import DAYS, GAP, GAP_DAYS, YAHOO_DAYS, adjust_yahoo, bars_from, iso, raw_closes, source_frame, yahoo_frame

pytestmark = pytest.mark.restore_tables("daily_bar_fills", "data_provenance")

OLD_MTIME = 1_700_000_000.0
GAP_RAW = raw_closes(GAP_DAYS).to_numpy()
EX_DIVIDEND = [{"ex_date": GAP[0], "ordinary": 0.40, "special": 0.10}]


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(writer, "HISTORICAL_DIR", tmp_path)
    return tmp_path


def store(history, ticker="ZZA", frame=None):
    path = history / f"{ticker}.parquet"
    write_parquet_atomic(yahoo_frame() if frame is None else frame, str(path))
    os.utime(path, (OLD_MTIME, OLD_MTIME))
    return str(path)


def fill(path, ticker="ZZA", dividends=(), days=GAP_DAYS):
    source = source_frame(DAYS[:30 + len(days)])
    return writer.persist_fallback_bars(ticker, "finviz", source, list(dividends), 1_700_000_100.0)


def ledger(ticker="ZZA"):
    conn = get_connection()
    try:
        return {r["bar_date"]: dict(r) for r in conn.execute("SELECT * FROM daily_bar_fills WHERE ticker = ?", (ticker,)).fetchall()}
    finally:
        conn.close()


def answer(days, scale=1.0):
    """What Yahoo returns for `days` on the basis of the stored history (raw closes scaled by `scale`)."""
    frame = bars_from(raw_closes(days) * scale)
    frame["Dividends"] = 0.0
    return frame.rename_axis("Date")


def closes_on(path):
    frame = pd.read_parquet(path)
    return pd.Series(frame["Close"].to_numpy(float), index=[iso(d) for d in frame.index])


class TestPersistFallbackBars:
    def test_writes_the_bars_the_ledger_and_the_provenance_and_keeps_the_mtime(self, history):
        path = store(history)
        assert fill(path) == 3
        assert len(pd.read_parquet(path)) == 33
        rows = ledger()
        assert sorted(rows) == GAP and {r["source"] for r in rows.values()} == {"finviz"}
        assert all(r["replaced_at"] is None and r["rebuilt_at"] is None for r in rows.values())
        assert rows[GAP[0]]["close"] == pytest.approx(GAP_RAW[0])
        for day in GAP:
            assert provenance.non_yahoo(Dataset.DAILY_BARS, f"ZZA:{day}") == {"bar": "finviz"}
        assert provenance.non_yahoo(Dataset.DAILY_BARS, f"ZZA:{iso(YAHOO_DAYS[-1])}") == {}
        assert os.stat(path).st_mtime == OLD_MTIME

    def test_a_second_identical_call_fills_nothing(self, history):
        path = store(history)
        fill(path)
        assert fill(path) == 0
        assert len(ledger()) == 3

    def test_impossible_stored_bars_are_left_out_of_the_file_it_fills(self, history, caplog):
        frame = yahoo_frame()
        frame.loc[frame.index[[10, 11]], ["Open", "High", "Low", "Close"]] = -5.0
        path = store(history, frame=frame)

        with caplog.at_level("ERROR", logger=writer.logger.name):
            assert fill(path) == 3

        saved = pd.read_parquet(path)
        assert len(saved) == 31 and (saved["Close"] > 0).all()
        assert not caplog.records

    def test_spy_is_never_filled(self, history):
        path = store(history, "SPY")
        assert fill(path, "SPY") == 0
        assert len(pd.read_parquet(path)) == 30 and ledger("SPY") == {}

    def test_a_missing_parquet_returns_zero(self, history):
        assert fill(str(history / "ZZA.parquet")) == 0 and ledger() == {}

    def test_a_file_rewritten_between_read_and_write_is_left_alone(self, history, monkeypatch):
        path = store(history)
        rewritten = yahoo_frame(YAHOO_DAYS[:25])
        real_record = bar_fills.record

        def record_then_rewrite(*args, **kwargs):
            real_record(*args, **kwargs)
            write_parquet_atomic(rewritten, path)

        monkeypatch.setattr(bar_fills, "record", record_then_rewrite)
        assert fill(path) == 0
        assert len(pd.read_parquet(path)) == 25


class TestFallbackSourceTolerance:
    """LSE Data's own UK closes may miss single Yahoo closes; finviz's may not."""

    @staticmethod
    def one_bad_bar():
        source = source_frame()
        source.loc[DAYS[25], "Close"] *= 1.05
        return source

    def test_lsedata_fills_past_one_bad_overlap_bar_and_records_its_own_name(self, history):
        path = store(history)
        assert writer.persist_fallback_bars("ZZA", "lsedata", self.one_bad_bar(), [], 1_700_000_100.0) == 3
        assert len(pd.read_parquet(path)) == 33
        rows = ledger()
        assert sorted(rows) == GAP and {r["source"] for r in rows.values()} == {"lsedata"}
        for day in GAP:
            assert provenance.non_yahoo(Dataset.DAILY_BARS, f"ZZA:{day}") == {"bar": "lsedata"}

    def test_finviz_refuses_the_same_bars(self, history):
        path = store(history)
        assert writer.persist_fallback_bars("ZZA", "finviz", self.one_bad_bar(), [], 1_700_000_100.0) == 0
        assert len(pd.read_parquet(path)) == 30 and ledger() == {}


class TestWriteDailyHistory:
    def test_yahoos_answer_with_the_date_replaces_the_fill(self, history):
        path = store(history)
        fill(path)
        yahoo = answer(DAYS[:31], scale=1.001)
        writer.write_daily_history(yahoo, path)
        closes = closes_on(path)
        assert closes[GAP[0]] == pytest.approx(yahoo["Close"].iloc[-1])
        row = ledger()[GAP[0]]
        assert row["replaced_at"] is not None and row["yahoo_close"] == pytest.approx(yahoo["Close"].iloc[-1])
        assert provenance.non_yahoo(Dataset.DAILY_BARS, f"ZZA:{GAP[0]}") == {}
        assert ledger()[GAP[1]]["replaced_at"] is None
        assert closes[GAP[1]] == pytest.approx(GAP_RAW[1])

    def test_a_dividend_scaling_the_fill_applied_is_gone_once_yahoo_books_it(self, history):
        path = store(history)
        fill(path, dividends=EX_DIVIDEND)
        factor = ledger()[GAP[0]]["dividend_factor"]
        assert factor is not None and factor < 1.0
        yahoo = adjust_yahoo(answer(DAYS[:31]), GAP[0], 0.50)
        writer.write_daily_history(yahoo, path)
        stored = pd.read_parquet(path)
        np.testing.assert_allclose(stored["Close"].iloc[:31], yahoo["Close"])
        assert stored["Dividends"].iloc[:31].sum() == pytest.approx(0.50)

    def test_a_failed_marking_does_not_stop_the_write_of_the_following_tickers(self, history, monkeypatch):
        path = store(history)
        fill(path)

        def broken(ticker, closes):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(bar_fills, "mark_replaced", broken)
        writer.write_daily_history(answer(DAYS[:31], scale=1.001), path)
        assert closes_on(path)[GAP[0]] == pytest.approx(answer(DAYS[:31], scale=1.001)["Close"].iloc[-1])

    def test_a_marking_that_meets_a_locked_database_is_left_to_yahoos_next_answer(self, history, monkeypatch):
        path = store(history)
        fill(path)
        deferred = []

        def locked():
            raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as patched:
            patched.setattr("db.connection.defer_write", lambda *args: deferred.append(args))
            patched.setattr(bar_fills, "get_connection", locked)
            patched.setattr(writer, "_open_fills", lambda ticker: dict.fromkeys(GAP))
            writer.write_daily_history(answer(DAYS[:31]), path)
        assert not deferred and ledger()[GAP[0]]["replaced_at"] is None
        writer.write_daily_history(answer(DAYS[:31]), path)
        assert ledger()[GAP[0]]["replaced_at"] is not None

    def test_an_answer_still_lacking_the_date_keeps_the_fill_and_the_row_open(self, history):
        path = store(history)
        fill(path)
        writer.write_daily_history(answer(YAHOO_DAYS), path)
        closes = closes_on(path)
        assert len(closes) == 33
        np.testing.assert_allclose(closes[GAP].to_numpy(), GAP_RAW)
        assert all(r["replaced_at"] is None for r in ledger().values())

    def test_a_gap_dividend_scales_yahoos_bars_by_the_fills_factor(self, history):
        path = store(history)
        fill(path, dividends=[{"ex_date": GAP[1], "ordinary": 0.40, "special": 0.0}])
        factor = ledger()[GAP[1]]["dividend_factor"]
        writer.write_daily_history(answer(YAHOO_DAYS), path)
        closes = closes_on(path)
        np.testing.assert_allclose(closes.iloc[:30].to_numpy(), raw_closes(YAHOO_DAYS) * factor)
        np.testing.assert_allclose(closes[GAP].to_numpy(), GAP_RAW * [factor, 1.0, 1.0])
        assert ledger()[GAP[1]]["replaced_at"] is None

    def test_later_yahoo_bars_without_the_filled_day_keep_it_in_the_middle(self, history):
        path = store(history)
        fill(path)
        later = answer([*YAHOO_DAYS, *GAP_DAYS[1:]], scale=1.001)
        writer.write_daily_history(later, path)
        closes = closes_on(path)
        assert list(closes.index[-3:]) == GAP
        assert closes[GAP[0]] == pytest.approx(GAP_RAW[0] * 1.001)
        assert closes[GAP[1]] == pytest.approx(GAP_RAW[1] * 1.001)
        rows = ledger()
        assert rows[GAP[0]]["replaced_at"] is None
        assert rows[GAP[1]]["replaced_at"] is not None and rows[GAP[2]]["replaced_at"] is not None

    def test_an_answer_restated_by_a_split_drops_the_fill(self, history):
        path = store(history)
        fill(path)
        writer.write_daily_history(answer(YAHOO_DAYS, scale=0.5), path)
        closes = closes_on(path)
        assert list(closes.index) == [iso(d) for d in YAHOO_DAYS]
        np.testing.assert_allclose(closes.to_numpy(), raw_closes(YAHOO_DAYS) * 0.5)

    def test_an_unreadable_ledger_still_stores_yahoos_answer(self, history, monkeypatch):
        path = store(history)
        fill(path)

        def broken(ticker):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(bar_fills, "open_fills", broken)
        yahoo = answer(DAYS[:31], scale=1.002)
        writer.write_daily_history(yahoo, path)
        closes = closes_on(path)
        assert list(closes.index) == [iso(d) for d in DAYS[:31]]
        assert closes.iloc[-1] == pytest.approx(yahoo["Close"].iloc[-1])


class TestLedger:
    def test_refilling_a_replaced_day_reopens_the_row(self):
        bar = FilledBar(GAP[0], 101.0, 1.0, 1.0, None)
        bar_fills.record("ZZA", "finviz", [bar], 1_700_000_100.0)
        bar_fills.mark_replaced("ZZA", {GAP[0]: 101.2})
        bar_fills.mark_rebuilt("ZZA", [GAP[0]])
        row = ledger()[GAP[0]]
        assert row["replaced_at"] and row["yahoo_close"] == 101.2 and row["rebuilt_at"]
        assert bar_fills.open_fills("ZZA") == {}
        bar_fills.record("ZZA", "finviz", [bar], 1_700_000_200.0)
        row = ledger()[GAP[0]]
        assert row["replaced_at"] is None and row["yahoo_close"] is None and row["rebuilt_at"] is None
        assert bar_fills.open_fills("ZZA") == {GAP[0]: None}

    def test_first_open_days_and_awaiting_rebuild(self):
        bars = [FilledBar(day, 100.0, 1.0, 1.0, None) for day in GAP]
        bar_fills.record("ZZA", "finviz", bars, 1_700_000_100.0)
        bar_fills.mark_replaced("ZZA", {GAP[0]: 100.0})
        assert bar_fills.first_open_days()["ZZA"] == GAP[1]
        assert bar_fills.awaiting_rebuild()["ZZA"] == [GAP[0]]
        bar_fills.mark_rebuilt("ZZA", [GAP[0]])
        assert "ZZA" not in bar_fills.awaiting_rebuild()
