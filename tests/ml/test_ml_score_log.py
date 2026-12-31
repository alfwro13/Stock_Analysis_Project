"""
ML Confidence Score test data (ml.ml_score_log): what is copied into ml_score_log and
ml_score_log_runs, which shares and dates are left out, the largest stored price move, the
missing-night warning and the progress counts. The module's clock is patched throughout.
"""
import os
import sqlite3
from datetime import date, datetime, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from constants import ML_FEATURES, ML_LABEL, ML_SCORE_LOG_MOVE_WINDOW
from db import database as db
from ml.ml_score_log import (
    _largest_move, log_liquid_scores, long_volatility_and_beta, score_test_progress, warn_about_missing_scores,
)
from notifications.notification_engine import NOTIFICATION_SOURCES
from time_engine import exchange_sessions

pytestmark = pytest.mark.restore_tables("quant_signals", "stock_signals", "ml_score_log_runs")

NOW = "2024-02-10 02:00:00"
SCORED = "2024-02-10 01:40:00"
LAST = date(2024, 2, 9)


def _execute(sql, params=()):
    conn = db.get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _query(sql):
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def _utc(stamp):
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _log():
    return {r["ticker"]: r for r in _query("SELECT * FROM ml_score_log")}


def _runs():
    return _query("SELECT * FROM ml_score_log_runs ORDER BY date, exchange")


@pytest.fixture(autouse=True)
def empty_tables():
    # ml_score_log is WITHOUT ROWID, which the restore_tables marker cannot handle.
    _execute("DELETE FROM ml_score_log")
    _execute("DELETE FROM ml_score_log_runs")
    _execute("DELETE FROM quant_signals")
    yield
    _execute("DELETE FROM ml_score_log")


@pytest.fixture(autouse=True)
def model_file(tmp_path, monkeypatch):
    path = tmp_path / "ml_ensemble.joblib"
    path.write_bytes(b"model")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr("ml.ml_score_log.MODEL_PATH", path)
    return path


@pytest.fixture(autouse=True)
def history_dir(tmp_path, monkeypatch):
    folder = tmp_path / "historical"
    folder.mkdir()
    monkeypatch.setattr("ml.ml_score_log.HISTORICAL_DIR", folder)
    monkeypatch.setattr("ml.ml_score_log.running_commit", lambda: "abc123")
    return folder


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The module's "now"; a test moves it with clock("2024-02-12 15:00:00")."""
    now = [_utc(NOW)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr("ml.ml_score_log.datetime", Clock)
    return lambda stamp: now.__setitem__(0, _utc(stamp))


@pytest.fixture
def small_minimums(monkeypatch):
    monkeypatch.setattr("ml.ml_score_log.ML_SCORE_LOG_MIN_SHARES", {"NYSE": 2, "LSE": 1})


def _sessions(exchange, count, end=LAST):
    return [d.isoformat() for d in exchange_sessions(exchange, date(2023, 1, 1), end)[-count:]]


def _score(ticker, day, scored_at, raw=0.4):
    _execute("""UPDATE quant_signals SET ml_confidence_score = 61.5, ml_raw_score = ?, ml_scored_at = ?
                WHERE ticker = ? AND date = ?""", (raw, scored_at, ticker, day))


def _seed(ticker, currency="USD", volume=20_000, sessions=20, scored_at=SCORED, quote_type="EQUITY", closes=None, end=LAST, raw=0.4, split=0):
    """`sessions` closes of the ticker's exchange ending on `end`; the newest one holds the score."""
    days = _sessions("LSE" if ticker.endswith(".L") else "NYSE", sessions, end)
    closes = [100.0] * len(days) if closes is None else list(closes)
    conn = db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, currency, quote_type) VALUES (?, ?, ?)",
                     (ticker, currency, quote_type))
        conn.executemany("INSERT INTO quant_signals (ticker, date, close_price, volume) VALUES (?, ?, ?, ?)",
                         [(ticker, d, c, volume) for d, c in zip(days, closes)])
        conn.execute("""UPDATE quant_signals SET ml_confidence_score = 61.5, ml_raw_score = ?, ml_scored_at = ?, split_suspect = ?,
                        mom_12m_skip1m = 0.12, mom_1m = 0.03, hist_vol_20 = 0.25, atr_pct = 0.02 WHERE ticker = ? AND date = ?""",
                     (raw, scored_at, split, ticker, days[-1]))
        conn.commit()
    finally:
        conn.close()


def _history(folder, ticker, closes, end="2024-02-09"):
    pd.DataFrame({"Close": [float(c) for c in closes]}, index=pd.bdate_range(end=end, periods=len(closes))) \
        .to_parquet(folder / f"{ticker}.parquet")


class TestLogLiquidScores:
    def test_a_liquid_share_is_copied_with_all_its_values_and_a_run_row(self):
        _seed("MS_A", split=1)
        assert log_liquid_scores() == 1
        [run] = _runs()
        assert run == {
            "id": run["id"], "date": "2024-02-09", "exchange": "NYSE", "scored_at": SCORED, "on_time": 1,
            "model_trained_at": "2023-11-14 22:13:20", "code_version": "abc123", "label": ML_LABEL, "features": ML_FEATURES, "rows": 1,
        }
        assert _log() == {"MS_A": {
            "date": "2024-02-09", "ticker": "MS_A", "run_id": run["id"], "currency": "USD", "close_price": 100.0,
            "raw_score": 0.4, "ml_confidence_score": 61.5, "split_suspect": 1,
            "max_move_370": None, "mom_12m_skip1m": 0.12, "mom_1m": 0.03, "hist_vol_20": 0.25, "atr_pct": 0.02,
            "volatility_120": None, "beta_120": None, "median_value_traded": 2_000_000.0,
        }}

    def test_the_floor_is_one_million_in_the_major_unit(self):
        _seed("MS_AT", volume=10_000)
        _seed("MS_UNDER", volume=9_999)
        _seed("MS_PENCE.L", currency="GBp", volume=20_000)
        _seed("MS_POUND.L", currency="GBp", volume=1_000_000)
        assert log_liquid_scores() == 2
        rows = _log()
        assert set(rows) == {"MS_AT", "MS_POUND.L"}
        assert rows["MS_POUND.L"]["median_value_traded"] == 1_000_000.0
        assert [(r["exchange"], r["rows"]) for r in _runs()] == [("LSE", 1), ("NYSE", 1)]

    def test_fifteen_of_the_last_twenty_sessions_are_enough_and_fourteen_are_not(self):
        _seed("MS_15")
        _seed("MS_14")
        days = _sessions("NYSE", 20)
        for ticker, missing in (("MS_15", 5), ("MS_14", 6)):
            for day in days[:missing]:
                _execute("UPDATE quant_signals SET volume = NULL WHERE ticker = ? AND date = ?", (ticker, day))
        log_liquid_scores()
        assert set(_log()) == {"MS_15"}

    def test_funds_unknown_currencies_and_other_exchanges_are_left_out(self):
        _seed("MS_FUND", quote_type="ETF")
        _seed("MS_NOCUR", currency=None)
        _seed("MS_BLANK", currency="")
        _seed("MS_DE.DE", currency="EUR")
        assert log_liquid_scores() == 0
        assert _log() == {}
        assert _runs() == []

    def test_only_the_lookback_days_are_copied(self):
        _seed("MS_OLD", scored_at="2024-02-06 01:59:59", end=date(2024, 2, 5))
        _seed("MS_AT", scored_at="2024-02-06 02:00:00", end=date(2024, 2, 5))
        assert log_liquid_scores() == 1
        assert set(_log()) == {"MS_AT"}

    def test_a_row_without_a_raw_score_is_left_out(self):
        _seed("MS_NORAW", raw=None)
        assert log_liquid_scores() == 0
        assert _runs() == []

    def test_a_flat_calibration_still_stores_each_shares_own_raw_score(self):
        for ticker, raw in (("MS_R1", 0.11), ("MS_R2", 0.22), ("MS_R3", 0.33)):
            _seed(ticker, raw=raw)
        assert log_liquid_scores() == 3
        assert {t: (r["ml_confidence_score"], r["raw_score"]) for t, r in _log().items()} == {
            "MS_R1": (61.5, 0.11), "MS_R2": (61.5, 0.22), "MS_R3": (61.5, 0.33)}

    def test_a_logged_row_is_never_changed_and_leaves_no_empty_run_row(self):
        _seed("MS_A")
        assert log_liquid_scores() == 1
        before = _log(), _runs()
        _execute("""UPDATE quant_signals SET close_price = 50, ml_confidence_score = 12, ml_raw_score = 0.9, mom_1m = 0.9,
                    hist_vol_20 = 0.9, ml_scored_at = '2024-02-10 01:50:00' WHERE ticker = 'MS_A' AND date = '2024-02-09'""")
        assert log_liquid_scores() == 0
        assert (_log(), _runs()) == before

    def test_a_failed_night_is_caught_up_with_its_own_score_time(self, clock):
        _seed("MS_A", scored_at=None)
        _score("MS_A", "2024-02-08", "2024-02-09 01:40:00")
        clock("2024-02-09 02:00:00")
        with patch("ml.ml_score_log.get_connection", side_effect=RuntimeError("locked")):
            assert log_liquid_scores() == 0
        _score("MS_A", "2024-02-09", SCORED)
        clock(NOW)
        assert log_liquid_scores() == 2
        assert [(r["date"], r["scored_at"], r["on_time"], r["rows"]) for r in _runs()] == [
            ("2024-02-08", "2024-02-09 01:40:00", 1, 1), ("2024-02-09", SCORED, 1, 1)]

    def test_one_late_rescored_share_does_not_make_the_others_late(self, clock, small_minimums):
        _seed("MS_A")
        _seed("MS_B")
        _seed("MS_LATE", scored_at="2024-02-12 15:00:00")
        clock("2024-02-12 16:00:00")
        assert log_liquid_scores() == 3
        assert [(r["scored_at"], r["on_time"], r["rows"]) for r in sorted(_runs(), key=lambda r: r["scored_at"])] == [
            (SCORED, 1, 2), ("2024-02-12 15:00:00", 0, 1)]
        assert score_test_progress()["dates"]["NYSE"] == 1

    def test_the_model_time_is_null_for_a_score_older_than_the_model_file(self, model_file):
        os.utime(model_file, (_utc("2024-02-10 01:45:00").timestamp(),) * 2)
        _seed("MS_A")
        assert log_liquid_scores() == 1
        assert _runs()[0]["model_trained_at"] is None

    def test_the_largest_move_is_read_from_the_stored_daily_history(self, history_dir):
        _seed("MS_A")
        _history(history_dir, "MS_A", [100, 100, 250, 250])
        assert log_liquid_scores() == 1
        assert _log()["MS_A"]["max_move_370"] == 2.5

    def test_a_row_dated_on_a_day_without_a_session_is_left_out(self):
        # 2024-01-15 is a New York holiday and a London session.
        for ticker, currency in (("MS_US", "USD"), ("MS_UK.L", "GBP")):
            _seed(ticker, currency=currency, sessions=60, scored_at=None)
            _execute("""INSERT OR REPLACE INTO quant_signals
                        (ticker, date, close_price, volume, ml_confidence_score, ml_raw_score, ml_scored_at)
                        VALUES (?, '2024-01-15', 100, 20000, 61.5, 0.4, ?)""", (ticker, SCORED))
        assert log_liquid_scores() == 1
        assert set(_log()) == {"MS_UK.L"}
        assert [(r["date"], r["exchange"]) for r in _runs()] == [("2024-01-15", "LSE")]

    @pytest.mark.parametrize("ticker, scored_at, on_time", [
        ("MS_US", "2024-02-09 21:00:00", 1),
        ("MS_US", SCORED, 1),
        ("MS_US", "2024-02-12 10:00:00", 1),
        ("MS_US", "2024-02-12 14:29:59", 1),
        ("MS_US", "2024-02-12 14:30:00", 0),
        ("MS_UK.L", "2024-02-09 16:30:00", 1),
        ("MS_UK.L", "2024-02-12 07:59:59", 1),
        ("MS_UK.L", "2024-02-12 08:00:00", 0),
    ])
    def test_on_time_ends_at_the_next_open_over_a_weekend(self, clock, ticker, scored_at, on_time):
        _seed(ticker, currency="GBP" if ticker.endswith(".L") else "USD", scored_at=scored_at)
        clock("2024-02-12 15:00:00")
        assert log_liquid_scores() == 1
        [run] = _runs()
        assert run["on_time"] == on_time

    @pytest.mark.parametrize("ticker, intraday", [("MS_US", "2024-02-09 20:59:59"), ("MS_UK.L", "2024-02-09 16:29:59")])
    def test_an_intraday_score_is_not_stored_and_the_final_one_of_that_date_is(self, ticker, intraday):
        _seed(ticker, currency="GBP" if ticker.endswith(".L") else "USD", scored_at=intraday)
        assert log_liquid_scores() == 0
        assert _log() == {}
        assert _runs() == []
        _score(ticker, "2024-02-09", SCORED, raw=0.7)
        assert log_liquid_scores() == 1
        assert _log()[ticker]["raw_score"] == 0.7
        assert [(r["scored_at"], r["on_time"]) for r in _runs()] == [(SCORED, 1)]

    @pytest.mark.parametrize("scored_at, on_time", [("2024-02-09 01:40:00", 1), ("2024-02-09 14:30:00", 0)])
    def test_on_time_on_a_weeknight_ends_at_the_next_days_open(self, scored_at, on_time):
        _seed("MS_US", scored_at=scored_at, end=date(2024, 2, 8))
        assert log_liquid_scores() == 1
        [run] = _runs()
        assert (run["date"], run["on_time"]) == ("2024-02-08", on_time)

    @pytest.mark.parametrize("sessions, measured", [(90, False), (91, True)])
    def test_long_run_values_need_ninety_returns(self, sessions, measured):
        market = np.where(np.arange(sessions - 1) % 2, 0.01, -0.008)
        for ticker, offset in (("MS_HIGH", 0.005), ("MS_MID", 0.0), ("MS_LOW", -0.005)):
            _seed(ticker, sessions=sessions, closes=100 * np.cumprod(np.r_[1.0, 1 + market + offset]))
        assert log_liquid_scores() == 3
        row = _log()["MS_MID"]
        if measured:
            assert row["beta_120"] == pytest.approx(1.0)
            assert row["volatility_120"] == pytest.approx(np.std(market, ddof=1))
        else:
            assert row["beta_120"] is None and row["volatility_120"] is None

    def test_a_failure_after_the_first_market_is_logged_and_stores_nothing(self, caplog):
        _seed("MS_US")
        _seed("MS_UK.L", currency="GBP")
        with patch("ml.ml_score_log._scored_before_next_open", side_effect=[True, RuntimeError("boom")]):
            assert log_liquid_scores() == 0
        assert "log_liquid_scores failed: boom" in caplog.text
        assert _log() == {}
        assert _runs() == []

    def test_a_missing_model_file_is_logged_and_stores_nothing(self, model_file, caplog):
        _seed("MS_A")
        model_file.unlink()
        assert log_liquid_scores() == 0
        assert "log_liquid_scores failed" in caplog.text
        assert _runs() == []


class TestLongVolatilityAndBeta:
    @staticmethod
    def _closes(**returns):
        return pd.DataFrame({name: 100 * np.cumprod(np.r_[1.0, 1 + r]) for name, r in returns.items()})

    def test_a_share_equal_to_the_market_average_has_beta_one(self):
        market = np.where(np.arange(120) % 2, 0.02, -0.01)
        out = long_volatility_and_beta(self._closes(high=market + 0.005, mid=market, low=market - 0.005))
        assert out.loc["mid", "beta_120"] == pytest.approx(1.0)
        assert out.loc["mid", "volatility_120"] == pytest.approx(np.std(market, ddof=1))

    def test_a_flat_share_has_no_volatility(self):
        moving = np.where(np.arange(120) % 2, 0.02, -0.01)
        out = long_volatility_and_beta(self._closes(flat=np.zeros(120), still=np.zeros(120), moving=moving))
        assert out.loc["flat", "volatility_120"] == 0
        assert out.loc["flat", "beta_120"] == pytest.approx(0.0)


def _run(day, rows, exchange="NYSE", on_time=1, label=ML_LABEL, features=ML_FEATURES):
    _execute("""INSERT INTO ml_score_log_runs (date, exchange, scored_at, on_time, model_trained_at, code_version, label, features, rows)
                VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)""", (day, exchange, SCORED, on_time, label, features, rows))


class TestLargestMove:
    @pytest.mark.parametrize("closes", [[100, 100, 300, 300], [300, 300, 100, 100]])
    def test_an_up_and_a_down_jump_give_the_same_ratio(self, history_dir, closes):
        _history(history_dir, "MS_A", closes)
        assert _largest_move("MS_A", "2024-02-09") == pytest.approx(3.0)

    def test_bars_after_the_date_are_ignored(self, history_dir):
        _history(history_dir, "MS_A", [100, 200, 200, 1000], end="2024-02-12")
        assert _largest_move("MS_A", "2024-02-09") == 2.0

    @pytest.mark.parametrize("returns_back, expected", [(ML_SCORE_LOG_MOVE_WINDOW, 2.0), (ML_SCORE_LOG_MOVE_WINDOW + 1, 1.0)])
    def test_only_the_newest_returns_of_the_window_are_searched(self, history_dir, returns_back, expected):
        _history(history_dir, "MS_A", [50] * (401 - returns_back) + [100] * returns_back)
        assert _largest_move("MS_A", "2024-02-09") == expected

    def test_a_missing_or_corrupt_file_gives_none(self, history_dir):
        (history_dir / "MS_BAD.parquet").write_bytes(b"not parquet")
        assert _largest_move("MS_NONE", "2024-02-09") is None
        assert _largest_move("MS_BAD", "2024-02-09") is None

    def test_a_history_without_dates_gives_none(self, history_dir):
        pd.DataFrame({"Close": [1.0, 5.0]}).to_parquet(history_dir / "MS_ODD.parquet")
        assert _largest_move("MS_ODD", "2024-02-09") is None

    def test_an_unsafe_ticker_name_gives_none(self, history_dir):
        assert _largest_move("../MS_A", "2024-02-09") is None


class TestScoreTestProgress:
    def test_a_date_counts_from_each_markets_minimum_of_on_time_rows(self):
        _run("2024-02-07", 999)
        _run("2024-02-08", 1000)
        _run("2024-02-07", 99, exchange="LSE")
        _run("2024-02-08", 100, exchange="LSE")
        assert score_test_progress() == {"needed": 200, "dates": {"NYSE": 1, "LSE": 1}}

    def test_two_runs_of_one_date_add_up_to_one_date(self, small_minimums):
        _run("2024-02-08", 1)
        _run("2024-02-08", 1)
        assert score_test_progress()["dates"] == {"NYSE": 1, "LSE": 0}

    def test_late_rows_do_not_count(self, small_minimums):
        _run("2024-02-08", 1)
        _run("2024-02-08", 5, on_time=0)
        assert score_test_progress()["dates"] == {"NYSE": 0, "LSE": 0}

    @pytest.mark.parametrize("changed", [{"label": "old"}, {"features": "old"}])
    def test_runs_of_another_label_or_feature_set_do_not_count(self, small_minimums, changed):
        _run("2024-02-08", 5, **changed)
        assert score_test_progress()["dates"] == {"NYSE": 0, "LSE": 0}


class TestWarnAboutMissingScores:
    @pytest.fixture
    def notify(self, small_minimums):
        with patch("ml.ml_score_log.notify", autospec=True) as mock:
            yield mock

    @staticmethod
    def _messages(notify):
        return [c.args[2] for c in notify.call_args_list]

    def test_a_missing_newest_session_warns_per_market(self, notify):
        _run("2024-02-08", 2)
        _run("2024-02-08", 1, exchange="LSE")
        warn_about_missing_scores()
        nyse, lse = self._messages(notify)
        assert "too few NYSE scores were copied for 2024-02-09" in nyse
        assert "copied by the next Daily ML Inference within 4 days; if none were made, the day is lost" in nyse
        assert "too few LSE scores were copied for 2024-02-09" in lse
        assert notify.call_args.args[:2] == ("ml_score_log_gap", "Warning")
        assert notify.call_args.kwargs == {"level": "warning"}
        assert "ml_score_log_gap" in NOTIFICATION_SOURCES

    @pytest.mark.parametrize("rows, on_time", [(1, 1), (5, 0)])
    def test_too_few_or_late_rows_on_the_newest_session_still_warn(self, notify, rows, on_time):
        _run("2024-02-08", 2)
        _run("2024-02-09", rows, on_time=on_time)
        warn_about_missing_scores()
        assert len(self._messages(notify)) == 1

    def test_enough_rows_on_the_newest_session_stay_silent(self, notify):
        _run("2024-02-08", 2)
        _run("2024-02-09", 2)
        warn_about_missing_scores()
        notify.assert_not_called()

    def test_a_market_that_never_collected_enough_stays_silent(self, notify):
        _run("2024-02-08", 1)
        warn_about_missing_scores()
        notify.assert_not_called()

    @pytest.mark.parametrize("changed", [{"label": "old"}, {"features": "old"}])
    def test_runs_of_another_label_or_feature_set_do_not_arm_the_warning(self, notify, changed):
        _run("2024-02-08", 5, **changed)
        warn_about_missing_scores()
        notify.assert_not_called()

    def test_a_session_is_expected_only_after_its_close(self, notify, clock):
        _run("2024-02-08", 2)
        _run("2024-02-08", 1, exchange="LSE")
        clock("2024-02-09 20:00:00")
        warn_about_missing_scores()
        [message] = self._messages(notify)
        assert "LSE" in message and "2024-02-09" in message

    def test_the_database_connection_is_closed_before_notifying(self, notify):
        _run("2024-02-08", 2)
        connections = []

        def tracked():
            connections.append(db.get_connection())
            return connections[-1]

        def closed_when_notifying(*args, **kwargs):
            with pytest.raises(sqlite3.ProgrammingError):
                connections[0].execute("SELECT 1")

        notify.side_effect = closed_when_notifying
        with patch("ml.ml_score_log.get_connection", side_effect=tracked):
            warn_about_missing_scores()
        assert notify.call_count == 1 and len(connections) == 1

    def test_an_error_is_logged_and_not_raised(self, notify, caplog):
        with patch("ml.ml_score_log.get_connection", side_effect=RuntimeError("locked")):
            warn_about_missing_scores()
        assert "warn_about_missing_scores failed: locked" in caplog.text
