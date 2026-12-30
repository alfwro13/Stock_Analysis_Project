"""
AnomalyEngine: training, the stored percentile of closed days, the live percentile of today's running bar and graceful fallbacks.
"""
import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db import database as db
from db import connection as _conn
from ml.anomaly_engine import AnomalyEngine, build_features, forget_newest_days, read_trained_at
from ml.model_compatibility_engine import dump_sklearn_artifact

pytestmark = pytest.mark.restore_tables("quant_signals")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ohlcv_dated(n: int = 200, seed: int = 42) -> pd.DataFrame:
    """OHLCV DataFrame with a daily DatetimeIndex; the features are complete from the 50th bar on."""
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, n))
    volume = rng.integers(100_000, 500_000, n).astype(float)
    dates = pd.date_range(end="2026-06-01", periods=n, freq="B")
    return pd.DataFrame(
        {"Open": close * 0.999, "High": close * 1.005,
         "Low": close * 0.995, "Close": close, "Volume": volume},
        index=dates,
    )


def _engine(tmp_path) -> AnomalyEngine:
    engine = AnomalyEngine()
    engine.models_dir = tmp_path
    return engine


def _dates(frame) -> list:
    return [d.strftime("%Y-%m-%d") for d in frame.index]


def _sql(statement, params=(), many=False):
    conn = db.get_connection()
    try:
        cursor = conn.executemany(statement, params) if many else conn.execute(statement, params)
        rows = cursor.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _seed_rows(ticker, dates):
    _sql("INSERT OR REPLACE INTO quant_signals (ticker, date) VALUES (?, ?)", [(ticker, d) for d in dates], many=True)


def _scores(ticker) -> dict:
    return {r["date"]: r["anomaly_score"] for r in _sql("SELECT date, anomaly_score FROM quant_signals WHERE ticker = ? ORDER BY date", (ticker,))}


def _set_score(ticker, date, value):
    _sql("UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ?", (value, ticker, date))


def _night(engine, ticker, history):
    engine.train_one(ticker, history)
    engine.backfill_all([ticker])


def _expected_percentiles(engine, ticker) -> dict:
    """Share of earlier training days with a higher normality value, None with fewer than 60 of them."""
    payload = engine._model_cache[ticker]
    values = payload["normality"]
    return {
        day: float(np.mean(values[:i] > values[i])) if i >= 60 else None
        for i, day in enumerate(payload["days"])
    }


# ---------------------------------------------------------------------------
# train_one()
# ---------------------------------------------------------------------------

class TestTrainOne:
    @pytest.mark.parametrize("bars, saved", [(30, False), (109, False), (110, True)])
    def test_a_model_needs_more_than_60_complete_days(self, tmp_path, bars, saved):
        _engine(tmp_path).train_one("SHORT", _make_ohlcv_dated(bars))
        assert (tmp_path / "SHORT.joblib").exists() is saved

    @pytest.mark.parametrize("frame", [
        lambda: _make_ohlcv_dated().drop(columns=["Volume"]),
        lambda: _make_ohlcv_dated().assign(Close=np.nan, Volume=np.nan),
        lambda: _make_ohlcv_dated().assign(Volume=0.0),
        lambda: _make_ohlcv_dated().assign(Close=100.0, Volume=1000.0),
    ], ids=["no volume column", "all missing", "zero volume", "every day alike"])
    def test_an_untrainable_history_leaves_no_model(self, tmp_path, frame):
        _engine(tmp_path).train_one("BAD", frame())
        assert not (tmp_path / "BAD.joblib").exists()

    def test_the_model_keeps_one_normality_value_per_complete_day(self, tmp_path):
        history = _make_ohlcv_dated()
        engine = _engine(tmp_path)
        engine.train_one("AAPL", history)
        payload = engine._model_cache["AAPL"]
        assert payload["days"] == _dates(history)[49:]
        assert len(payload["normality"]) == len(payload["days"])

    def test_beta_is_not_an_input(self):
        assert list(build_features(_make_ohlcv_dated()).columns) == [
            "volume_ratio", "rsi_14", "daily_return_pct", "sma50_dist_pct", "hist_vol_20",
        ]

    def test_trained_at_sidecar_matches_payload_and_is_readable_without_unpickling(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv_dated())
        model_path = tmp_path / "AAPL.joblib"
        with patch("ml.model_compatibility_engine.joblib.load", side_effect=AssertionError("unpickled")):
            trained_at = read_trained_at(model_path)
        assert trained_at == engine._model_cache["AAPL"]["trained_at"]

    def test_read_trained_at_is_none_without_a_usable_sidecar(self, tmp_path):
        model_path = tmp_path / "AAPL.joblib"
        assert read_trained_at(model_path) is None
        (tmp_path / "AAPL.joblib.trained-at.json").write_text("not json")
        assert read_trained_at(model_path) is None
        (tmp_path / "AAPL.joblib.trained-at.json").write_text("[1, 2]")
        assert read_trained_at(model_path) is None


# ---------------------------------------------------------------------------
# train_all() — multi-ticker batch
# ---------------------------------------------------------------------------

class TestTrainAll:
    @pytest.fixture
    def parquet_dir(self, tmp_path):
        folder = tmp_path / "parquet"
        folder.mkdir()
        return folder

    def test_creates_model_for_each_valid_ticker(self, tmp_path, parquet_dir):
        for t in ("AAPL", "NVDA", "MSFT"):
            _make_ohlcv_dated().to_parquet(parquet_dir / f"{t}.parquet")
        _engine(tmp_path).train_all(["AAPL", "NVDA", "MSFT"], parquet_dir)
        for t in ("AAPL", "NVDA", "MSFT"):
            assert (tmp_path / f"{t}.joblib").exists()

    def test_skips_missing_parquet_without_raising(self, tmp_path, parquet_dir):
        _make_ohlcv_dated().to_parquet(parquet_dir / "AAPL.parquet")
        _engine(tmp_path).train_all(["AAPL", "MISSING"], parquet_dir)
        assert (tmp_path / "AAPL.joblib").exists()
        assert not (tmp_path / "MISSING.joblib").exists()

    def test_removes_the_model_of_an_out_of_scope_ticker_and_keeps_only_its_mark(self, tmp_path, parquet_dir):
        engine = _engine(tmp_path)
        _make_ohlcv_dated().to_parquet(parquet_dir / "AAPL.parquet")
        engine.train_one("OLD", _make_ohlcv_dated())
        assert (tmp_path / "OLD.joblib.sklearn-version").exists()
        engine.train_all(["AAPL"], parquet_dir)
        assert (tmp_path / "AAPL.joblib").exists()
        assert [path.name for path in tmp_path.glob("OLD.joblib*")] == ["OLD.joblib.trained-at.json"]
        assert json.loads((tmp_path / "OLD.joblib.trained-at.json").read_text()) == {"stored_through": _dates(_make_ohlcv_dated())[-2]}
        assert read_trained_at(tmp_path / "OLD.joblib") is None

    def test_discarding_a_model_without_a_mark_leaves_no_sidecar(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("OLD", _make_ohlcv_dated())
        (tmp_path / "OLD.joblib.trained-at.json").write_text(json.dumps({"trained_at": "2026-01-05T00:00:00+00:00"}))
        engine._discard_model("OLD")
        assert not list(tmp_path.glob("OLD.joblib*"))

    def test_removes_stale_model_when_ticker_no_longer_trainable(self, tmp_path, parquet_dir):
        engine = _engine(tmp_path)
        history = _make_ohlcv_dated()
        engine.train_one("THIN", history)
        history.iloc[:1].to_parquet(parquet_dir / "THIN.parquet")
        engine.train_all(["THIN"], parquet_dir)
        assert not (tmp_path / "THIN.joblib").exists()
        assert engine.score_live("THIN", history, 100.0, 1000.0, history.index[-1]) is None

    def test_removes_stale_model_when_parquet_missing(self, tmp_path, parquet_dir):
        engine = _engine(tmp_path)
        engine.train_one("GONE", _make_ohlcv_dated())
        engine.train_all(["GONE"], parquet_dir)
        assert not (tmp_path / "GONE.joblib").exists()

    def test_empty_ticker_list_is_a_noop(self, tmp_path, parquet_dir):
        _engine(tmp_path).train_all([], parquet_dir)
        assert list(tmp_path.glob("*.joblib")) == []


# ---------------------------------------------------------------------------
# backfill_all() — closed days are stored once
# ---------------------------------------------------------------------------

_SENTINEL = 0.123
_INTRADAY = 0.999


class TestBackfill:
    TICKER = "BF_AAPL"

    def _first_night(self, tmp_path):
        history = _make_ohlcv_dated()
        engine = _engine(tmp_path)
        _seed_rows(self.TICKER, _dates(history))
        _night(engine, self.TICKER, history.iloc[:-1])
        return engine, history

    def test_first_run_stores_percentiles_and_leaves_the_first_60_days_null(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        stored = _scores(self.TICKER)
        expected = _expected_percentiles(engine, self.TICKER)
        complete = _dates(history)[49:-1]
        assert [stored[d] for d in complete[:60]] == [None] * 60
        assert [stored[d] for d in complete[60:]] == [pytest.approx(expected[d]) for d in complete[60:]]
        assert all(0.0 <= stored[d] <= 1.0 for d in complete[60:])

    def test_second_night_keeps_closed_days_and_replaces_the_intraday_value(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        dates = _dates(history)
        closed = dates[109:-1]
        for day in closed:
            _set_score(self.TICKER, day, _SENTINEL)
        _set_score(self.TICKER, dates[-1], _INTRADAY)

        _night(engine, self.TICKER, history)

        stored = _scores(self.TICKER)
        assert [stored[d] for d in closed] == [_SENTINEL] * len(closed)
        assert stored[dates[-1]] == pytest.approx(_expected_percentiles(engine, self.TICKER)[dates[-1]])

    def test_a_second_run_on_the_same_bars_changes_nothing(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        _night(engine, self.TICKER, history)
        before = _scores(self.TICKER)
        _night(engine, self.TICKER, history)
        assert _scores(self.TICKER) == before

    def test_a_night_without_a_backfill_is_made_good_by_the_next_one(self, tmp_path):
        history = _make_ohlcv_dated()
        dates = _dates(history)
        engine = _engine(tmp_path)
        _seed_rows(self.TICKER, dates)
        _night(engine, self.TICKER, history.iloc[:-2])
        for day in dates[-2:]:
            _set_score(self.TICKER, day, _INTRADAY)
        engine.train_one(self.TICKER, history.iloc[:-1])  # stopped before the backfill

        _night(engine, self.TICKER, history)

        stored, expected = _scores(self.TICKER), _expected_percentiles(engine, self.TICKER)
        assert [stored[d] for d in dates[-2:]] == [pytest.approx(expected[d]) for d in dates[-2:]]

    def test_a_row_created_after_the_training_gets_its_closing_score_from_the_next_quant_scan(self, tmp_path):
        history = _make_ohlcv_dated()
        dates = _dates(history)
        engine = _engine(tmp_path)
        _seed_rows(self.TICKER, dates[:-1])
        _night(engine, self.TICKER, history)
        _set_score(self.TICKER, dates[-2], _SENTINEL)
        _seed_rows(self.TICKER, dates[-1:])

        fresh = _engine(tmp_path)
        with patch.object(fresh, "_load_model", side_effect=AssertionError("no model may be loaded")):
            fresh.fill_newest_days([self.TICKER, "BF_NOMODEL", "../x"])

        stored = _scores(self.TICKER)
        assert stored[dates[-1]] == pytest.approx(_expected_percentiles(engine, self.TICKER)[dates[-1]])
        assert stored[dates[-2]] == _SENTINEL

    def test_a_corrected_history_waits_for_the_next_training(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        _night(engine, self.TICKER, history)
        newest = _dates(history)[-1]
        _set_score(self.TICKER, newest, None)
        with patch("ml.anomaly_engine.ANOMALY_MODELS_DIR", tmp_path):
            forget_newest_days(self.TICKER)
        engine.fill_newest_days([self.TICKER])
        assert _scores(self.TICKER)[newest] is None

        engine.backfill_all([self.TICKER])
        assert _scores(self.TICKER)[newest] is not None

    def test_a_failed_backfill_does_not_move_the_mark(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        dates = _dates(history)
        _set_score(self.TICKER, dates[-1], _INTRADAY)
        engine.train_one(self.TICKER, history)
        with patch.object(engine, "_backfill_ticker", side_effect=RuntimeError("locked")):
            engine.backfill_all([self.TICKER])
        assert _scores(self.TICKER)[dates[-1]] == _INTRADAY

        engine.backfill_all([self.TICKER])

        assert _scores(self.TICKER)[dates[-1]] == pytest.approx(_expected_percentiles(engine, self.TICKER)[dates[-1]])

    def test_the_intraday_value_of_the_day_a_model_was_discarded_is_replaced_after_a_later_training(self, tmp_path):
        history = _make_ohlcv_dated()
        dates = _dates(history)
        engine = _engine(tmp_path)
        _seed_rows(self.TICKER, dates)
        _night(engine, self.TICKER, history.iloc[:-3])
        closed = dates[109:-3]
        for day in closed:
            _set_score(self.TICKER, day, _SENTINEL)
        _set_score(self.TICKER, dates[-3], _INTRADAY)
        engine._discard_model(self.TICKER)

        _night(engine, self.TICKER, history)

        stored, expected = _scores(self.TICKER), _expected_percentiles(engine, self.TICKER)
        assert [stored[d] for d in closed] == [_SENTINEL] * len(closed)
        assert [stored[d] for d in dates[-3:]] == [pytest.approx(expected[d]) for d in dates[-3:]]

    def test_a_null_in_the_middle_is_filled_and_nothing_else_moves(self, tmp_path):
        engine, history = self._first_night(tmp_path)
        dates = _dates(history)
        for day in dates[109:-1]:
            _set_score(self.TICKER, day, _SENTINEL)
        _set_score(self.TICKER, dates[150], None)

        _night(engine, self.TICKER, history)

        stored = _scores(self.TICKER)
        assert stored[dates[150]] == pytest.approx(_expected_percentiles(engine, self.TICKER)[dates[150]])
        assert {stored[d] for d in dates[109:-1] if d != dates[150]} == {_SENTINEL}

    def test_a_rebuilt_day_is_ranked_again(self, tmp_path):
        from ml.ml_backfill_engine import rebuild_quant_history

        ticker = "BF_REBUILD"
        history = _make_ohlcv_dated(320)
        dates = _dates(history)
        engine = _engine(tmp_path)
        spy = history[["Close"]].assign(spy_ret_5d=history["Close"].pct_change(5), spy_ret_20d=history["Close"].pct_change(20))
        rebuild_quant_history(ticker, history, dates[0], spy_df=spy)
        _night(engine, ticker, history)
        for day in dates[252:]:
            _set_score(ticker, day, _SENTINEL)

        with patch("ml.anomaly_engine.ANOMALY_MODELS_DIR", tmp_path):
            rebuild_quant_history(ticker, history, dates[300], spy_df=spy)
        assert "newest_days" not in json.loads((tmp_path / f"{ticker}.joblib.trained-at.json").read_text())
        cleared = _scores(ticker)
        assert {cleared[d] for d in dates[300:]} == {None}
        assert {cleared[d] for d in dates[252:300]} == {_SENTINEL}

        _night(engine, ticker, history)

        stored = _scores(ticker)
        expected = _expected_percentiles(engine, ticker)
        assert [stored[d] for d in dates[300:]] == [pytest.approx(expected[d]) for d in dates[300:]]
        assert {stored[d] for d in dates[252:300]} == {_SENTINEL}

    def test_skips_ticker_with_no_model(self, tmp_path):
        dates = _dates(_make_ohlcv_dated())
        _seed_rows("BFA_NOMODEL", dates)
        _engine(tmp_path).backfill_all(["BFA_NOMODEL"])
        assert set(_scores("BFA_NOMODEL").values()) == {None}

    def test_no_write_transaction_is_open_while_the_next_ticker_is_scored(self, tmp_path):
        tickers = ["BFA_LOCK_A", "BFA_LOCK_B", "BFA_LOCK_C"]
        engine = _engine(tmp_path)
        for seed, ticker in enumerate(tickers, start=1):
            history = _make_ohlcv_dated(seed=seed)
            _seed_rows(ticker, _dates(history))
            engine.train_one(ticker, history)

        held_before_ticker = []
        original = engine._backfill_ticker

        def spy(ticker, *args, **kwargs):
            held_before_ticker.append(
                [e["caller"] for e in list(_conn._open_writes.values()) if e["caller"].startswith("ml/anomaly_engine.py")]
            )
            return original(ticker, *args, **kwargs)

        engine._backfill_ticker = spy
        engine.backfill_all(tickers)

        assert held_before_ticker == [[]] * len(tickers)
        for ticker in tickers:
            assert any(v is not None for v in _scores(ticker).values())

    def test_empty_ticker_list_is_noop(self, tmp_path):
        _engine(tmp_path).backfill_all([])


# ---------------------------------------------------------------------------
# score_live() — today's running bar
# ---------------------------------------------------------------------------

class TestScoreLive:
    @pytest.fixture
    def trained(self, tmp_path):
        history = _make_ohlcv_dated()
        engine = _engine(tmp_path)
        engine.train_one("AAPL", history.iloc[:-1])
        return engine, history

    @staticmethod
    def _score(engine, earlier, history, day=None):
        today = history.iloc[-1]
        return engine.score_live("AAPL", earlier, today["Close"], today["Volume"], day if day is not None else history.index[-1])

    def test_equals_the_nightly_inputs_of_the_same_day(self, trained):
        engine, history = trained
        payload = engine._model_cache["AAPL"]
        features = build_features(history).iloc[-1]
        normality = payload["model"].score_samples(features.to_numpy(float).reshape(1, -1))[0]

        result = self._score(engine, history.iloc[:-1], history)

        assert result == {
            "percentile": pytest.approx(float(np.mean(payload["normality"] > normality))),
            "days": len(payload["days"]),
            "daily_return_pct": pytest.approx(features["daily_return_pct"]),
        }

    def test_todays_bar_already_in_the_history_is_not_counted_twice(self, trained):
        engine, history = trained
        stored = history.copy()
        stored.iloc[-1, stored.columns.get_loc("Close")] *= 1.5
        stored.iloc[-1, stored.columns.get_loc("Volume")] *= 9
        intraday_stamp = history.index[-1] + pd.Timedelta(hours=15, minutes=35)
        assert self._score(engine, stored, history, intraday_stamp) == self._score(engine, history.iloc[:-1], history)

    def test_a_wild_day_ranks_above_nearly_every_past_day(self, trained):
        engine, history = trained
        result = engine.score_live("AAPL", history.iloc[:-1], history["Close"].iloc[-2] * 0.6, 5_000_000.0, history.index[-1])
        assert result["percentile"] > 0.98
        assert result["daily_return_pct"] == pytest.approx(-40.0)

    @pytest.mark.parametrize("history_volume, running_volume", [(0.0, 0.0), (0.0, 250_000.0)],
                             ids=["no volume at all", "no volume in the history"])
    def test_zero_volume_history_gives_none(self, trained, history_volume, running_volume):
        engine, history = trained
        quiet = history.iloc[:-1].assign(Volume=history_volume)
        assert engine.score_live("AAPL", quiet, 100.0, running_volume, history.index[-1]) is None

    def test_too_short_a_history_gives_none(self, trained):
        engine, history = trained
        assert self._score(engine, history.iloc[-20:-1], history) is None

    def test_missing_model_gives_none(self, tmp_path):
        history = _make_ohlcv_dated()
        assert self._score(_engine(tmp_path), history.iloc[:-1], history) is None

    def test_an_old_format_model_file_gives_none(self, trained, tmp_path):
        engine, history = trained
        dump_sklearn_artifact(
            {"model": engine._model_cache["AAPL"]["model"], "score_min": -0.2, "score_max": 0.2},
            tmp_path / "AAPL.joblib",
        )
        assert self._score(_engine(tmp_path), history.iloc[:-1], history) is None


# ---------------------------------------------------------------------------
# Unsafe ticker — a stored ticker must never reach outside the model/parquet folders
# ---------------------------------------------------------------------------

class TestUnsafeTicker:
    def test_unsafe_ticker_never_touches_files_outside_the_models_dir(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        outside = tmp_path / "X.joblib"
        outside.write_bytes(b"not a model")
        _make_ohlcv_dated().to_parquet(tmp_path / "X.parquet")
        engine = _engine(models)

        engine.train_all(["../X"], parquet_dir)
        engine.train_one("../X", _make_ohlcv_dated())
        engine._discard_model("../X")

        history = _make_ohlcv_dated()
        assert engine.score_live("../X", history, 100.0, 1000.0, history.index[-1]) is None
        assert outside.read_bytes() == b"not a model"
        assert list(models.iterdir()) == []

    def test_backfill_all_skips_an_unsafe_ticker(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        _make_ohlcv_dated().to_parquet(tmp_path / "X.parquet")
        (tmp_path / "X.joblib").write_bytes(b"not a model")
        engine = _engine(models)
        with patch("ml.anomaly_engine.load_sklearn_artifact") as load:
            engine.backfill_all(["../X"])
        load.assert_not_called()

    def test_out_of_scope_cleanup_still_removes_a_model_whose_name_is_not_a_ticker(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        _make_ohlcv_dated().to_parquet(parquet_dir / "AAPL.parquet")
        stray = models / "not a ticker.joblib"
        stray.write_bytes(b"stray")
        _engine(models).train_all(["AAPL"], parquet_dir)
        assert not stray.exists()
        assert (models / "AAPL.joblib").exists()
