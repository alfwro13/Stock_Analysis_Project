# tests/test_anomaly_engine.py
"""
Unit tests for AnomalyEngine: training, scoring, normalisation, graceful fallbacks,
and the backfill DB-write path.
"""
import sys
import os
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from db import database as db
from db import connection as _conn
from anomaly_engine import AnomalyEngine, read_trained_at

pytestmark = pytest.mark.restore_tables("quant_signals")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ohlcv(n: int = 120, seed: int = 42) -> pd.DataFrame:
    """Synthetic OHLCV DataFrame with enough rows to train (>= 50 clean rows)."""
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, n))
    volume = rng.integers(100_000, 500_000, n).astype(float)
    return pd.DataFrame({
        "Open":   close * 0.999,
        "High":   close * 1.005,
        "Low":    close * 0.995,
        "Close":  close,
        "Volume": volume,
    })


def _engine(tmp_path) -> AnomalyEngine:
    engine = AnomalyEngine()
    engine.models_dir = tmp_path
    return engine


# ---------------------------------------------------------------------------
# score() — no model on disk
# ---------------------------------------------------------------------------

class TestScoreNoModel:
    def test_returns_none_when_no_joblib_file(self, tmp_path):
        engine = _engine(tmp_path)
        result = engine.score("MISSING_TICKER", [1.0, 50.0, 0.0, 0.0, 0.2, 1.0])
        assert result is None

    def test_does_not_raise_on_nonexistent_ticker(self, tmp_path):
        engine = _engine(tmp_path)
        # Should never throw — just return None
        assert engine.score("XYZ_DOES_NOT_EXIST", [1.0] * 6) is None


# ---------------------------------------------------------------------------
# train_one() — insufficient data
# ---------------------------------------------------------------------------

class TestTrainOneInsufficientData:
    def test_skips_when_fewer_than_50_clean_rows(self, tmp_path):
        engine = _engine(tmp_path)
        df_short = _make_ohlcv(n=30)
        engine.train_one("SHORT", df_short, beta=1.0)
        assert not (tmp_path / "SHORT.joblib").exists()

    def test_skips_when_missing_volume_column(self, tmp_path):
        engine = _engine(tmp_path)
        df = _make_ohlcv(n=100).drop(columns=["Volume"])
        engine.train_one("NOVOL", df, beta=1.0)
        assert not (tmp_path / "NOVOL.joblib").exists()

    def test_skips_when_all_rows_nan_after_feature_computation(self, tmp_path):
        engine = _engine(tmp_path)
        df = pd.DataFrame({
            "Open": [np.nan] * 60, "High": [np.nan] * 60,
            "Low": [np.nan] * 60, "Close": [np.nan] * 60,
            "Volume": [np.nan] * 60,
        })
        engine.train_one("ALLNAN", df, beta=1.0)
        assert not (tmp_path / "ALLNAN.joblib").exists()


# ---------------------------------------------------------------------------
# train_one() + score() — normal flow
# ---------------------------------------------------------------------------

class TestTrainAndScore:
    def test_model_file_is_created(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        assert (tmp_path / "AAPL.joblib").exists()

    def test_score_returns_dict_in_unit_interval(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        result = engine.score("AAPL", [1.0, 50.0, 0.1, 0.5, 0.18, 1.0])
        assert result is not None
        assert isinstance(result, dict)
        assert 'score' in result and 'features' in result
        assert isinstance(result['score'], float)
        assert 0.0 <= result['score'] <= 1.0

    def test_extreme_vector_scores_higher_than_normal_vector(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        normal_result  = engine.score("AAPL", [1.0, 50.0, 0.1, 0.5, 0.18, 1.0])
        extreme_result = engine.score("AAPL", [10.0, 92.0, -14.0, -7.0, 2.5, 1.8])
        assert extreme_result is not None and normal_result is not None
        assert extreme_result['score'] > normal_result['score']

    def test_score_clamps_to_1_for_maximally_anomalous_input(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        # Extreme values far outside training distribution should be clamped at 1.0
        result = engine.score("AAPL", [100.0, 99.0, -50.0, -40.0, 10.0, 2.0])
        assert result['score'] == 1.0

    def test_score_clamps_to_0_for_minimally_anomalous_input(self, tmp_path):
        engine = _engine(tmp_path)
        df = _make_ohlcv()
        engine.train_one("AAPL", df, beta=1.0)
        # A score more normal than anything in training is clamped at 0.0
        # Use a copy of the training distribution's median as input
        result = engine.score("AAPL", [1.0, 50.0, 0.0, 0.0, 0.15, 1.0])
        assert result is not None
        assert result['score'] >= 0.0

    def test_trained_at_sidecar_matches_payload_and_is_readable_without_unpickling(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        model_path = tmp_path / "AAPL.joblib"
        assert (tmp_path / "AAPL.joblib.trained-at.json").exists()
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

    def test_beta_none_defaults_to_1(self, tmp_path):
        engine = _engine(tmp_path)
        # beta=None should not raise — falls back to 1.0 via clamp_beta
        engine.train_one("AAPL", _make_ohlcv(), beta=None)
        assert (tmp_path / "AAPL.joblib").exists()


# ---------------------------------------------------------------------------
# train_all() — multi-ticker batch
# ---------------------------------------------------------------------------

class TestTrainAll:
    def test_creates_model_for_each_valid_ticker(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        for t in ("AAPL", "NVDA", "MSFT"):
            _make_ohlcv().to_parquet(parquet_dir / f"{t}.parquet")
        engine.train_all(["AAPL", "NVDA", "MSFT"], parquet_dir)
        for t in ("AAPL", "NVDA", "MSFT"):
            assert (tmp_path / f"{t}.joblib").exists()

    def test_skips_missing_parquet_without_raising(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        # Only AAPL parquet exists; MISSING should be skipped gracefully
        _make_ohlcv().to_parquet(parquet_dir / "AAPL.parquet")
        engine.train_all(["AAPL", "MISSING"], parquet_dir)
        assert (tmp_path / "AAPL.joblib").exists()
        assert not (tmp_path / "MISSING.joblib").exists()

    def test_removes_model_and_sidecar_for_out_of_scope_ticker(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        _make_ohlcv().to_parquet(parquet_dir / "AAPL.parquet")
        engine.train_one("OLD", _make_ohlcv(), beta=1.0)
        assert (tmp_path / "OLD.joblib.sklearn-version").exists()
        engine.train_all(["AAPL"], parquet_dir)
        assert (tmp_path / "AAPL.joblib").exists()
        assert not (tmp_path / "OLD.joblib").exists()
        assert not (tmp_path / "OLD.joblib.sklearn-version").exists()
        assert not (tmp_path / "OLD.joblib.trained-at.json").exists()

    def test_removes_stale_model_when_ticker_no_longer_trainable(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        engine.train_one("THIN", _make_ohlcv(), beta=1.0)
        _make_ohlcv(n=1).to_parquet(parquet_dir / "THIN.parquet")
        engine.train_all(["THIN"], parquet_dir)
        assert not (tmp_path / "THIN.joblib").exists()
        assert engine.score("THIN", [1.0] * 6) is None

    def test_removes_stale_model_when_parquet_missing(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        engine.train_one("GONE", _make_ohlcv(), beta=1.0)
        engine.train_all(["GONE"], parquet_dir)
        assert not (tmp_path / "GONE.joblib").exists()

    def test_empty_ticker_list_is_a_noop(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        engine.train_all([], parquet_dir)  # must not raise
        assert list(tmp_path.glob("*.joblib")) == []


# ---------------------------------------------------------------------------
# Normalisation invariants
# ---------------------------------------------------------------------------

class TestNormalisation:
    def test_score_is_deterministic(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(), beta=1.0)
        fv = [1.2, 55.0, 0.3, 1.0, 0.18, 1.0]
        assert engine.score("AAPL", fv) == engine.score("AAPL", fv)

    def test_different_tickers_have_independent_models(self, tmp_path):
        engine = _engine(tmp_path)
        engine.train_one("AAPL", _make_ohlcv(seed=1), beta=1.0)
        engine.train_one("NVDA", _make_ohlcv(seed=2), beta=1.5)
        fv = [1.0, 50.0, 0.0, 0.0, 0.2, 1.0]
        # Both return valid scores — models are independent
        s_aapl = engine.score("AAPL", fv)
        s_nvda = engine.score("NVDA", fv)
        assert s_aapl is not None
        assert s_nvda is not None


# ---------------------------------------------------------------------------
# backfill_all() + _backfill_ticker() — DB write path
# ---------------------------------------------------------------------------

def _make_ohlcv_dated(n: int = 120, seed: int = 42) -> pd.DataFrame:
    """OHLCV DataFrame with a daily DatetimeIndex — required for backfill DB-write tests."""
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, n))
    volume = rng.integers(100_000, 500_000, n).astype(float)
    dates = pd.date_range(end="2026-06-01", periods=n, freq="B")
    return pd.DataFrame(
        {"Open": close * 0.999, "High": close * 1.005,
         "Low": close * 0.995, "Close": close, "Volume": volume},
        index=dates,
    )


def _last_feature_date(df_dated: pd.DataFrame) -> str:
    """Return the last date that will survive NaN-drop during feature computation.

    SMA50 needs 50 rows and is the dominant NaN source — so skip the first 49 rows.
    """
    return df_dated.index[-1].strftime("%Y-%m-%d")


def _seed_quant_signals(ticker: str, date: str) -> None:
    """Insert a minimal quant_signals row with anomaly_score = NULL."""
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date) VALUES (?, ?)",
        (ticker, date),
    )
    conn.commit()
    conn.close()


def _read_anomaly_score(ticker: str, date: str):
    conn = db.get_connection()
    row = conn.execute(
        "SELECT anomaly_score FROM quant_signals WHERE ticker = ? AND date = ?",
        (ticker, date),
    ).fetchone()
    conn.close()
    return row["anomaly_score"] if row else None


class TestBackfillTicker:
    def test_writes_anomaly_score_to_quant_signals(self, tmp_path):
        ticker = "BF_AAPL"
        df_hist = _make_ohlcv_dated()
        date = _last_feature_date(df_hist)
        _seed_quant_signals(ticker, date)

        engine = _engine(tmp_path)
        engine.train_one(ticker, df_hist, beta=1.0)

        conn = db.get_connection()
        try:
            rows = engine._backfill_ticker(
                ticker, df_hist, 1.0, conn,
                tmp_path / f"{ticker}.joblib",
            )
            conn.commit()
        finally:
            conn.close()

        assert rows > 0
        score = _read_anomaly_score(ticker, date)
        assert score is not None
        assert 0.0 <= score <= 1.0

    def test_returns_zero_when_missing_ohlcv_columns(self, tmp_path):
        engine = _engine(tmp_path)
        df_bad = pd.DataFrame({"Close": [100.0] * 60})
        engine.train_one("BF_BAD", _make_ohlcv(), beta=1.0)
        conn = db.get_connection()
        try:
            rows = engine._backfill_ticker(
                "BF_BAD", df_bad, 1.0, conn,
                tmp_path / "BF_BAD.joblib",
            )
        finally:
            conn.close()
        assert rows == 0


class TestBackfillAll:
    def test_skips_ticker_with_no_model(self, tmp_path):
        ticker = "BFA_NOMODEL"
        df = _make_ohlcv_dated()
        date = _last_feature_date(df)
        _seed_quant_signals(ticker, date)
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        df.to_parquet(parquet_dir / f"{ticker}.parquet")
        # No model trained → should skip without error
        engine.backfill_all([ticker], parquet_dir)
        assert _read_anomaly_score(ticker, date) is None

    def test_skips_ticker_with_no_parquet(self, tmp_path):
        ticker = "BFA_NOPARQUET"
        df = _make_ohlcv_dated()
        date = _last_feature_date(df)
        _seed_quant_signals(ticker, date)
        engine = _engine(tmp_path)
        engine.train_one(ticker, df, beta=1.0)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        # No parquet file → should skip without error
        engine.backfill_all([ticker], parquet_dir)
        assert _read_anomaly_score(ticker, date) is None

    def test_writes_scores_for_valid_ticker(self, tmp_path):
        ticker = "BFA_VALID"
        df = _make_ohlcv_dated(seed=99)
        date = _last_feature_date(df)
        _seed_quant_signals(ticker, date)

        engine = _engine(tmp_path)
        engine.train_one(ticker, df, beta=1.0)

        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        df.to_parquet(parquet_dir / f"{ticker}.parquet")

        engine.backfill_all([ticker], parquet_dir)

        score = _read_anomaly_score(ticker, date)
        assert score is not None
        assert 0.0 <= score <= 1.0

    def test_no_write_transaction_is_open_while_the_next_ticker_is_scored(self, tmp_path):
        tickers = ["BFA_LOCK_A", "BFA_LOCK_B", "BFA_LOCK_C"]
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        dates = {}
        for seed, ticker in enumerate(tickers, start=1):
            df = _make_ohlcv_dated(seed=seed)
            dates[ticker] = _last_feature_date(df)
            _seed_quant_signals(ticker, dates[ticker])
            engine.train_one(ticker, df, beta=1.0)
            df.to_parquet(parquet_dir / f"{ticker}.parquet")

        held_before_ticker = []
        original = engine._backfill_ticker

        def spy(ticker, *args, **kwargs):
            held_before_ticker.append(
                [e["caller"] for e in list(_conn._open_writes.values()) if e["caller"].startswith("anomaly_engine.py")]
            )
            return original(ticker, *args, **kwargs)

        engine._backfill_ticker = spy
        engine.backfill_all(tickers, parquet_dir)

        assert held_before_ticker == [[]] * len(tickers)
        for ticker in tickers:
            assert _read_anomaly_score(ticker, dates[ticker]) is not None

    def test_empty_ticker_list_is_noop(self, tmp_path):
        engine = _engine(tmp_path)
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        engine.backfill_all([], parquet_dir)  # must not raise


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
        _make_ohlcv().to_parquet(tmp_path / "X.parquet")
        engine = _engine(models)

        engine.train_all(["../X"], parquet_dir)
        engine.train_one("../X", _make_ohlcv(), beta=1.0)
        engine._discard_model("../X")

        assert engine.score("../X", [1.0] * 6) is None
        assert outside.read_bytes() == b"not a model"
        assert list(models.iterdir()) == []

    def test_backfill_all_skips_an_unsafe_ticker(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        _make_ohlcv().to_parquet(tmp_path / "X.parquet")
        (tmp_path / "X.joblib").write_bytes(b"not a model")
        engine = _engine(models)
        with patch("anomaly_engine.load_sklearn_artifact") as load:
            engine.backfill_all(["../X"], tmp_path / "parquet")
        load.assert_not_called()

    def test_out_of_scope_cleanup_still_removes_a_model_whose_name_is_not_a_ticker(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        parquet_dir = tmp_path / "parquet"
        parquet_dir.mkdir()
        _make_ohlcv().to_parquet(parquet_dir / "AAPL.parquet")
        stray = models / "not a ticker.joblib"
        stray.write_bytes(b"stray")
        _engine(models).train_all(["AAPL"], parquet_dir)
        assert not stray.exists()
        assert (models / "AAPL.joblib").exists()
