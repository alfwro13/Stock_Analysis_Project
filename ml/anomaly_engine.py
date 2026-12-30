from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import ta
from sklearn.ensemble import IsolationForest

from config import ANOMALY_MODELS_DIR
from constants import ANOMALY_MIN_PAST_DAYS
from data_sources.bar_fills import first_open_days
from db.database import get_connection
from helpers.cpu_helpers import compute_threads
from helpers.percentile_helpers import expanding_percentiles
from helpers.price_history_helpers import dividend_adjusted, pending_dividend_adjustment
from ml.model_compatibility_engine import dump_sklearn_artifact, load_sklearn_artifact
from utils import safe_ticker_filename

logger = logging.getLogger(__name__)

# GUI name: "Isolation Forest Anomaly Detection". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

_N_ESTIMATORS = 100
_RSI_WINDOW = 14
_SMA_WINDOW = 50
_VOL_WINDOW = 20
_TRADING_DAYS = 252
_NEWEST_DAYS_KEPT = 5

_FEATURE_COLS = ['volume_ratio', 'rsi_14', 'daily_return_pct', 'sma50_dist_pct', 'hist_vol_20']
_REQUIRED_PAYLOAD_KEYS = {'model', 'days', 'normality', 'trained_at'}


def _trained_at_path(model_path: Path) -> Path:
    return model_path.with_name(f"{model_path.name}.trained-at.json")


def _read_sidecar(model_path: Path) -> dict:
    try:
        sidecar = json.loads(_trained_at_path(model_path).read_text())
    except (OSError, ValueError):
        return {}
    return sidecar if isinstance(sidecar, dict) else {}


def read_trained_at(model_path: Path) -> str | None:
    """Reads the sidecar so the Diagnostics panel never has to unpickle a model to learn its age."""
    return _read_sidecar(model_path).get("trained_at")


def _write_sidecar(model_path: Path, trained_at: str, stored_through: str, newest_days: dict | None = None) -> None:
    """`stored_through` is the last day whose closing percentile was given to the database, `newest_days` the percentiles fill_newest_days() can still store without the model."""
    sidecar = {"trained_at": trained_at, "stored_through": stored_through}
    if newest_days:
        sidecar["newest_days"] = newest_days
    _trained_at_path(model_path).write_text(json.dumps(sidecar))


def forget_newest_days(ticker: str) -> None:
    """For a ticker whose bars were corrected: its kept percentiles rank the bars as they were, so the next training stores them again."""
    model_path = _ticker_file(ANOMALY_MODELS_DIR, ticker, ".joblib")
    sidecar = _read_sidecar(model_path) if model_path is not None else {}
    if sidecar.pop("newest_days", None):
        _trained_at_path(model_path).write_text(json.dumps(sidecar))


def _ticker_file(directory: Path, ticker: str, suffix: str) -> Path | None:
    safe_ticker = safe_ticker_filename(ticker)
    return directory / f"{safe_ticker}{suffix}" if safe_ticker else None


def _flatten_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse a MultiIndex column header to the first level, return df unchanged otherwise."""
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """The five Isolation Forest inputs of every day in a Close and Volume history."""
    df = df[['Close', 'Volume']].copy()
    vol_ma = df['Volume'].rolling(_VOL_WINDOW).mean()
    traded_before = df['Volume'].shift(1).rolling(_VOL_WINDOW - 1).sum() > 0
    df['volume_ratio'] = df['Volume'] / vol_ma.where(traded_before)
    df['rsi_14'] = ta.momentum.RSIIndicator(close=df['Close'], window=_RSI_WINDOW).rsi()
    df['daily_return_pct'] = df['Close'].pct_change() * 100
    sma = ta.trend.SMAIndicator(close=df['Close'], window=_SMA_WINDOW).sma_indicator()
    df['sma50_dist_pct'] = ((df['Close'] - sma) / sma.replace(0, np.nan)) * 100
    log_ret = np.log(df['Close'] / df['Close'].shift(1))
    df['hist_vol_20'] = log_ret.rolling(_VOL_WINDOW).std() * np.sqrt(_TRADING_DAYS)
    return df[_FEATURE_COLS].replace([np.inf, -np.inf], np.nan)


class AnomalyEngine:
    """
    Per-ticker Isolation Forest anomaly detection: how unusual one day is among the ticker's own days.

    train_all() runs nightly and fits one forest per ticker on the stored daily history (up to about
    two years). The model file keeps the forest's normality value of every training day, so a day is
    expressed as its percentile: the share of earlier days that were less unusual.
    backfill_all() stores the percentile of closed days once; fill_newest_days() does so for the newest
    days after a Quant Scan has created their rows; score_live() ranks today's running bar.
    """

    def __init__(self) -> None:
        self.models_dir = ANOMALY_MODELS_DIR
        self._model_cache: dict[str, dict] = {}

    @staticmethod
    def _validate_payload(payload: dict, ticker: str) -> None:
        missing = _REQUIRED_PAYLOAD_KEYS - set(payload)
        if missing:
            raise ValueError(f"Anomaly payload for {ticker} is missing keys: {missing}")

    def _load_model(self, ticker: str, model_path: Path) -> dict:
        """Return a validated payload dict from cache or disk."""
        if ticker not in self._model_cache:
            payload = load_sklearn_artifact(model_path, "anomaly_training_job")
            self._validate_payload(payload, ticker)
            self._model_cache[ticker] = payload
        return self._model_cache[ticker]

    def _discard_model(self, ticker: str) -> None:
        """Delete a ticker's saved model so an untrainable ticker never leaves an outdated artifact behind."""
        self._model_cache.pop(ticker, None)
        path = _ticker_file(self.models_dir, ticker, ".joblib")
        if path is not None:
            self._discard_model_file(path)

    @staticmethod
    def _discard_model_file(path: Path) -> None:
        """Keeps the mark: a value written during market hours after it is replaced only if a later training of the ticker still knows it."""
        stored_through = _read_sidecar(path).get("stored_through")
        path.unlink(missing_ok=True)
        path.with_name(f"{path.name}.sklearn-version").unlink(missing_ok=True)
        if stored_through:
            _trained_at_path(path).write_text(json.dumps({"stored_through": stored_through}))
        else:
            _trained_at_path(path).unlink(missing_ok=True)

    def train_all(self, tickers: list[str], parquet_dir: Path) -> None:
        """Train one IsolationForest per ticker and persist to disk."""
        if tickers:
            in_scope = set(tickers)
            for model_path in self.models_dir.glob("*.joblib"):
                if model_path.stem not in in_scope:
                    self._model_cache.pop(model_path.stem, None)
                    self._discard_model_file(model_path)
                    logger.info("Removed anomaly model for out-of-scope ticker %s", model_path.stem)
        trained, skipped = 0, 0
        first_fills = first_open_days()
        for ticker in tickers:
            path = _ticker_file(parquet_dir, ticker, ".parquet")
            if path is None:
                logger.warning("Skipping anomaly training for unsafe ticker %r.", ticker)
                skipped += 1
                continue
            if not path.exists():
                logger.warning("Skipping anomaly training for %s: no Parquet at %s", ticker, path)
                self._discard_model(ticker)
                skipped += 1
                continue
            try:
                df = _flatten_columns(pd.read_parquet(path))
                if ticker in first_fills:
                    df = df[df.index < pd.Timestamp(first_fills[ticker])]
                self.train_one(ticker, df)
                trained += 1
            except Exception:
                logger.error("Anomaly training failed for %s", ticker, exc_info=True)
                skipped += 1
        logger.info("Anomaly training complete: %d trained, %d skipped.", trained, skipped)

    def train_one(self, ticker: str, df_hist: pd.DataFrame) -> None:
        """Fit the forest on df_hist and save it with the normality value of each training day."""
        df = _flatten_columns(df_hist.copy())
        if not {'Close', 'Volume'}.issubset(df.columns):
            logger.warning("Skipping %s: missing required Close or Volume column.", ticker)
            self._discard_model(ticker)
            return

        feature_df = build_features(df).dropna()
        if len(feature_df) <= ANOMALY_MIN_PAST_DAYS:
            logger.info("Skipping %s: only %d clean rows (need more than %d).", ticker, len(feature_df), ANOMALY_MIN_PAST_DAYS)
            self._discard_model(ticker)
            return

        model = IsolationForest(n_estimators=_N_ESTIMATORS, random_state=42, n_jobs=compute_threads())
        model.fit(feature_df.values)
        normality = model.score_samples(feature_df.values)
        if normality.max() == normality.min():
            logger.warning("Every day of %s looks the same to the model; skipping save.", ticker)
            self._discard_model(ticker)
            return

        out_path = _ticker_file(self.models_dir, ticker, ".joblib")
        if out_path is None:
            logger.warning("Skipping %r: unsafe ticker.", ticker)
            return
        payload = {
            'model': model,
            'days': [day.strftime('%Y-%m-%d') for day in feature_df.index],
            'normality': normality,
            'trained_at': datetime.now(timezone.utc).isoformat(),
        }
        dump_sklearn_artifact(payload, out_path)
        # Without a mark (the first run) only the newest day can hold a running value. backfill_all() moves the mark once its values are committed.
        _write_sidecar(out_path, payload['trained_at'], _read_sidecar(out_path).get('stored_through') or payload['days'][-2])
        self._model_cache[ticker] = payload  # keep cache current
        logger.debug("Saved anomaly model for %s (%d rows) → %s", ticker, len(feature_df), out_path)

    def backfill_all(self, tickers: list[str]) -> None:
        """Store the percentile of every closed day that has none, and of the days since the last training."""
        conn = get_connection()
        try:
            written, skipped = 0, 0
            for ticker in tickers:
                model_path = _ticker_file(self.models_dir, ticker, ".joblib")
                if model_path is None or not model_path.exists():
                    skipped += 1
                    continue
                try:
                    written += self._backfill_ticker(ticker, conn, model_path)
                    conn.commit()
                    payload = self._load_model(ticker, model_path)
                    _write_sidecar(model_path, payload['trained_at'], payload['days'][-1], dict(self._percentiles(payload)[-_NEWEST_DAYS_KEPT:]))
                except Exception:
                    conn.rollback()
                    logger.error("Backfill failed for %s", ticker, exc_info=True)
                    skipped += 1
            logger.info("Anomaly backfill complete: %d days written, %d tickers skipped.", written, skipped)
        finally:
            conn.close()

    def fill_newest_days(self, tickers: list[str]) -> None:
        """Store the closing percentiles of the last training in rows a Quant Scan has created since; reads the sidecars, never a model."""
        rows = []
        for ticker in tickers:
            model_path = _ticker_file(self.models_dir, ticker, ".joblib")
            if model_path is not None:
                rows += [(percentile, ticker, day) for day, percentile in _read_sidecar(model_path).get("newest_days", {}).items()]
        if not rows:
            return
        conn = None
        try:
            conn = get_connection()
            written = conn.executemany("UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ? AND anomaly_score IS NULL", rows).rowcount
            conn.commit()
        finally:
            if conn:
                conn.close()
        logger.info("Anomaly scores of the newest days: %d filled after the Quant Scan.", written)

    @staticmethod
    def _percentiles(payload: dict) -> list[tuple[str, float]]:
        ranked = zip(payload['days'], expanding_percentiles(-payload['normality'], ANOMALY_MIN_PAST_DAYS))
        return [(day, float(percentile)) for day, percentile in ranked if percentile is not None]

    def _backfill_ticker(self, ticker: str, conn, model_path: Path) -> int:
        payload = self._load_model(ticker, model_path)
        days = payload['days']
        stored_through = _read_sidecar(model_path).get('stored_through') or days[-2]
        rows = [(percentile, ticker, day, day, stored_through) for day, percentile in self._percentiles(payload)]
        # A stored value of a closed day stays: ranking it again on each night's new forest would rewrite the past.
        return conn.executemany(
            "UPDATE quant_signals SET anomaly_score = ? WHERE ticker = ? AND date = ? AND (anomaly_score IS NULL OR ? > ?)",
            rows,
        ).rowcount

    def score_live(self, ticker: str, history: pd.DataFrame, price: float, volume: float, day: pd.Timestamp) -> dict | None:
        """Percentile of today's running bar among the training days: {'percentile', 'days', 'daily_return_pct'}, or None without a model or with any input missing."""
        model_path = _ticker_file(self.models_dir, ticker, ".joblib")
        if model_path is None or not model_path.exists():
            logger.debug("No anomaly model for %s — skipping score.", ticker)
            return None
        try:
            payload = self._load_model(ticker, model_path)
            day = pd.Timestamp(day).normalize()
            history = dividend_adjusted(history, pending_dividend_adjustment(ticker, history, day.date()))
            earlier = history.loc[history.index.normalize() < day, ['Close', 'Volume']]
            running = pd.DataFrame({'Close': [price], 'Volume': [volume]}, index=[day])
            features = build_features(pd.concat([earlier, running])).iloc[-1]
            if features.isna().any():
                return None
            normality = payload['model'].score_samples(features.to_numpy(float).reshape(1, -1))[0]
            past = payload['normality']
            return {
                'percentile': float((past > normality).mean()),
                'days': len(past),
                'daily_return_pct': float(features['daily_return_pct']),
            }
        except ValueError as e:
            logger.debug("No anomaly percentile for %s: %s", ticker, e)
            return None
        except Exception:
            logger.error("Anomaly scoring failed for %s", ticker, exc_info=True)
            return None
