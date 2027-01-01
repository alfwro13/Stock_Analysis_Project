import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from constants import ML_FEATURE_MAX_AGE_TRADING_DAYS, ML_FEATURES, ML_LABEL, ML_MIN_BARS
from data_sources import outage
from db.helpers import get_portfolio_watchlist_tickers, ml_fresh_cutoff_date, ml_fresh_since
from helpers.price_history_helpers import short_history_tickers
from ml.model_compatibility_engine import load_sklearn_artifact
from db.database import get_connection, log_notification
from ml.ml_features import (
    MODEL_PATH, FEATURE_STATS_PATH, QUANTILE_Q10_PATH, QUANTILE_Q50_PATH, QUANTILE_Q90_PATH, FEATURE_COLS,
    CONTINUOUS_FEATURES, INFERENCE_WINDOW_QUERY, build_model_features,
    inference_cross_section, load_feature_stats, newest_row_per_ticker,
)
from notifications.notification_engine import notify
from time_engine import ticker_exchange_from_suffix

logger = logging.getLogger(__name__)

# GUI name: "Daily ML Inference". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

_MAX_TICKERS_IN_WARNING = 15
_STALE_FEATURES_ENGINE = "ml_inference_stale_features"


def _coverage_threshold(saved_stats: Optional[Dict[str, Any]]) -> Tuple[int, Optional[int]]:
    train_universe_size = saved_stats.get('_meta', {}).get('train_universe_size') if saved_stats is not None else None
    threshold = max(30, int(0.25 * train_universe_size)) if train_universe_size is not None else 30
    return threshold, train_universe_size


def _log_cross_section(summary: Dict[str, Any], threshold: int) -> None:
    per_date = ', '.join(f'{d}={n}' for d, n in list(summary['date_counts'].items())[:6])
    logger.info(
        'Inference cross-section: %s of %s tickers in the last %s trading days have a row on a usable date (dates %s to %s); '
        '%s have rows only on dates below the %s-ticker coverage threshold. Tickers per date: %s.',
        summary['usable_tickers'], summary['window_tickers'], ML_FEATURE_MAX_AGE_TRADING_DAYS,
        summary['min_date'], summary['max_date'], summary['window_tickers'] - summary['usable_tickers'],
        threshold, per_date,
    )


def _without_filled_dates(conn: Any, df: pd.DataFrame) -> pd.DataFrame:
    """Leaves out an exchange's rows of a date on which most of them rest on fallback bars: those are its most traded shares only, and z-scores over them are not what the model was trained on."""
    filled = {(row[0], row[1]) for row in conn.execute("SELECT ticker, bar_date FROM daily_bar_fills WHERE replaced_at IS NULL AND bar_date >= ?", (_window_start(),))}
    if not filled or df.empty:
        return df
    exchange = df['ticker'].map(ticker_exchange_from_suffix)
    is_fill = pd.Series([pair in filled for pair in zip(df['ticker'], df['date'])], index=df.index)
    return df[is_fill.groupby([df['date'], exchange]).transform('mean') <= 0.5]


def _window_start() -> str:
    return ml_fresh_cutoff_date(datetime.now(timezone.utc).date()).isoformat()


def _ever_scored(cursor: Any, tickers: set) -> set:
    if not tickers:
        return set()
    placeholders = ",".join("?" for _ in tickers)
    cursor.execute(
        f"SELECT DISTINCT ticker FROM quant_signals WHERE ml_scored_at IS NOT NULL AND ticker IN ({placeholders})",
        sorted(tickers),
    )
    return {row[0] for row in cursor.fetchall()}


def alert_unscored_holdings(unscored: Optional[List[str]]) -> None:
    """Warns once per Portfolio/Watchlist ticker that had a score and lost it (re-arms when scored again); a ticker never scored (short history, fund codes) is only logged."""
    if unscored is None:
        return
    missing = set(unscored) & set(get_portfolio_watchlist_tickers())
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        lost = _ever_scored(cursor, missing)
        cursor.execute("SELECT ticker FROM alert_state WHERE engine = ?", (_STALE_FEATURES_ENGINE,))
        warned = {row[0] for row in cursor.fetchall()}

        never_scored = sorted(missing - lost)
        if never_scored:
            logger.info(
                "Daily ML Inference left %d Portfolio/Watchlist ticker(s) unscored that have never had a score "
                "(typically fewer than %d daily bars, or a fund code): %s",
                len(never_scored), ML_MIN_BARS, ", ".join(never_scored),
            )

        new = lost - warned
        if new:
            shown = sorted(lost)[:_MAX_TICKERS_IN_WARNING]
            extra = f" (+{len(lost) - len(shown)} more)" if len(lost) > len(shown) else ""
            outage_reason = outage.too_few_prices()
            notify(
                _STALE_FEATURES_ENGINE, "Warning",
                f"Daily ML Inference could not score {len(lost)} Portfolio/Watchlist ticker(s) that had a score before: {outage_reason}. Scores return by themselves once Yahoo Finance is back." if outage_reason else
                f"Daily ML Inference could not score {len(lost)} Portfolio/Watchlist ticker(s) that had a score before: "
                f"none of their quant feature rows from the last {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days is on a date with a usable cross-section: "
                f"{', '.join(shown)}{extra}. Check the Daily Quant Screener and the Quantamental Analysis Engine for these tickers.",
                level="warning",
            )

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        cursor.executemany(
            "DELETE FROM alert_state WHERE engine = ? AND ticker = ?",
            [(_STALE_FEATURES_ENGINE, ticker) for ticker in warned - lost],
        )
        cursor.executemany(
            "INSERT INTO alert_state (engine, ticker, last_fired_utc, state_date) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(engine, ticker) DO UPDATE SET last_fired_utc = excluded.last_fired_utc, state_date = excluded.state_date",
            [(_STALE_FEATURES_ENGINE, ticker, now.strftime("%Y-%m-%d %H:%M:%S"), today) for ticker in new],
        )
        cursor.executemany(
            "UPDATE alert_state SET state_date = ? WHERE engine = ? AND ticker = ?",
            [(today, _STALE_FEATURES_ENGINE, ticker) for ticker in warned & lost],
        )
        conn.commit()
    except Exception as e:
        logger.error("Daily ML Inference unscored-holdings alert failed: %s", e)
    finally:
        if conn:
            conn.close()


def _all_too_short(tickers: List[str]) -> bool:
    return all(short_history_tickers([ticker], ML_MIN_BARS) for ticker in sorted(set(tickers)))


def scored_nothing(tickers: List[str], unscored: Optional[List[str]]) -> bool:
    """Whether a run of update_daily_ml_predictions() gave none of the tickers a score although one of them has the history for it."""
    if unscored is None:
        return True
    return set(tickers) <= set(unscored) and not _all_too_short(tickers)


def _clear_lapsed_scores(conn: Any, unscored: List[str]) -> None:
    conn.executemany("""
        UPDATE stock_signals SET ml_confidence = NULL
        WHERE ticker = ? AND ml_confidence IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM quant_signals q
                          WHERE q.ticker = stock_signals.ticker AND q.ml_scored_at >= ?)
    """, [(ticker, ml_fresh_since()) for ticker in unscored])
    conn.commit()


def update_daily_ml_predictions(tickers: List[str]) -> Optional[List[str]]:
    """Scores `tickers` from each one's newest quant row in the freshness window, z-scored per date over the whole cross-section as in training; returns the requested tickers left unscored, all of them when no date holds usable features (None when inference did not run: no ticker, no model or an error)."""
    if not tickers:
        logger.warning("Empty ticker list. Skipping inference.")
        return None

    if not MODEL_PATH.exists():
        logger.warning('Model not found at %s. Awaiting training cycle.', MODEL_PATH)
        return None

    logger.info('Initiating ML Inference for %s assets...', len(tickers))

    conn = None
    try:
        model = load_sklearn_artifact(MODEL_PATH, "ml_training_job", ML_LABEL)
        conn  = get_connection()
        df = _without_filled_dates(conn, pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=(_window_start(),)))

        if df.empty:
            logger.warning("No ML scores: %s.", outage.too_few_prices() or "no data with a complete feature set found; re-run the backfill first")
            _clear_lapsed_scores(conn, tickers)
            return sorted(set(tickers))

        saved_stats: Optional[Dict[str, Any]] = load_feature_stats(FEATURE_STATS_PATH)
        threshold, train_universe_size = _coverage_threshold(saved_stats)

        df, summary = inference_cross_section(df, threshold)
        _log_cross_section(summary, threshold)
        if df.empty:
            outage_reason = outage.too_few_prices()
            msg = f"No ML scores: {outage_reason}. Scoring starts again by itself once Yahoo Finance is back." if outage_reason else (
                f"No date holds a usable cross-section for inference: no date within the last "
                f"{ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days has {threshold} tickers "
                f"(25% of training universe {train_universe_size}). "
                "Skipping inference — run a full quant scan first."
            )
            logger.log(logging.WARNING if outage_reason else logging.ERROR, "%s", msg)
            log_notification("Warning" if outage_reason else "Error", msg)
            _clear_lapsed_scores(conn, tickers)
            return sorted(set(tickers))

        df = build_model_features(df)
        complete = df[FEATURE_COLS].notna().all(axis=1)
        df['ml_prob'] = np.nan
        df['ml_raw'] = np.nan
        scored = df[complete]
        raw = model.raw_scores(scored[FEATURE_COLS])
        df.loc[complete, 'ml_raw'] = raw
        df.loc[complete, 'ml_prob'] = model.probabilities(scored[FEATURE_COLS], scored['date'], scored['exchange_group'], raw=raw)
        df = newest_row_per_ticker(df)

        try:
            if saved_stats is not None:
                train_feature_stats: Dict[str, Dict[str, float]] = (
                    saved_stats.get('features', {})
                )
                drifted: List[str] = []
                for col in CONTINUOUS_FEATURES:
                    if col not in train_feature_stats or col not in df.columns:
                        continue
                    today_mean: float = float(df[col].mean())
                    train_mean: Optional[float] = train_feature_stats[col]['mean']
                    train_std:  Optional[float] = train_feature_stats[col]['std']
                    if train_mean is None or train_std is None:
                        continue
                    if abs(today_mean - train_mean) / (train_std + 1e-9) > 1.0:
                        drifted.append(col)
                if drifted:
                    logger.warning(
                        'Feature drift vs training distribution detected in %s feature(s): %s. Predictions may be less reliable today.',
                        len(drifted),
                        drifted,
                    )
            else:
                logger.info(
                    "Feature drift check skipped — feature_stats.json not found."
                )
        except Exception as _drift_e:
            logger.info('Feature drift check skipped due to error: %s', _drift_e)

        target_set      = set(tickers)
        scored_at       = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        update_payloads = []

        for ticker, date, prob, raw_score in df[['ticker', 'date', 'ml_prob', 'ml_raw']].itertuples(index=False):
            if ticker not in target_set or pd.isna(prob):
                continue
            update_payloads.append((float(round(prob * 100.0, 2)), float(raw_score), scored_at, ticker, date))

        scored_tickers = {payload[3] for payload in update_payloads}
        unscored = sorted(target_set - scored_tickers)

        if update_payloads:
            cursor = conn.cursor()
            cursor.executemany("""
                UPDATE quant_signals
                SET ml_confidence_score = ?, ml_raw_score = ?, ml_scored_at = ?
                WHERE ticker = ? AND date = ?
            """, update_payloads)
            # stock_signals.ml_confidence mirrors the same value onto the one-row-per-ticker
            # snapshot table so consumers that already join off stock_signals don't need a second
            # quant_signals subselect for it.
            cursor.executemany("""
                UPDATE stock_signals
                SET ml_confidence = ?
                WHERE ticker = ?
            """, [(score, ticker) for score, _raw_score, _scored_at, ticker, _date in update_payloads])
            conn.commit()
            logger.info('✅ Executed ML predictions for %s assets.', len(update_payloads))
        elif _all_too_short(target_set):
            logger.info("ML inference scored none of the %s requested tickers: each has fewer than %s daily bars.", len(target_set), ML_MIN_BARS)
        else:
            msg = (
                f"ML inference scored none of the {len(target_set)} requested tickers: none has a "
                "complete feature row on a usable date. Run a full quant scan first."
            )
            logger.error(msg)
            log_notification("Error", msg)

        if unscored:
            _clear_lapsed_scores(conn, unscored)
        return unscored

    except Exception as e:
        logger.error('Fatal error during ML inference: %s', e)
        return None
    finally:
        if conn:
            conn.close()


def score_quantile_predictions(tickers: List[str]) -> None:
    """
    Loads the quantile regressors and writes price_q10 / price_q50 / price_q90
    into quant_signals for each requested ticker.

    price_q10 = close_price * (1 + Q10_return)  — pessimistic 10-day floor
    price_q90 = close_price * (1 + Q90_return)  — optimistic 10-day ceiling
    price_q50 is kept inside that range, and NULL without a Q50 model
    """
    if not tickers:
        return

    if not QUANTILE_Q10_PATH.exists() or not QUANTILE_Q90_PATH.exists():
        logger.info(
            "Quantile models not found — skipping quantile scoring "
            "(run ML training first to generate Q10/Q90 models)."
        )
        return

    logger.info('Scoring the 10-Day Price Range for %s tickers...', len(tickers))

    conn = None
    try:
        q10_model = load_sklearn_artifact(QUANTILE_Q10_PATH, "ml_training_job", ML_FEATURES)
        q90_model = load_sklearn_artifact(QUANTILE_Q90_PATH, "ml_training_job", ML_FEATURES)
        q50_model = load_sklearn_artifact(QUANTILE_Q50_PATH, "ml_training_job", ML_FEATURES) if QUANTILE_Q50_PATH.exists() else None
        conn = get_connection()
        df = _without_filled_dates(conn, pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=(_window_start(),)))

        if df.empty:
            logger.warning("No data for quantile scoring. Re-run quant scan first.")
            return

        threshold, _ = _coverage_threshold(load_feature_stats(FEATURE_STATS_PATH))
        df, summary = inference_cross_section(df, threshold)
        _log_cross_section(summary, threshold)
        if df.empty:
            logger.warning("No date holds a usable cross-section for quantile scoring. Re-run quant scan first.")
            return

        df = newest_row_per_ticker(build_model_features(df))

        target_set = set(tickers)
        scored_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        payloads: List[Tuple[float, Optional[float], float, str, str, str]] = []

        for _, row in df.iterrows():
            if row['ticker'] not in target_set:
                continue
            if pd.isna(row[FEATURE_COLS]).any():
                continue

            X_infer   = pd.DataFrame([row[FEATURE_COLS]])
            # Two separately trained models can cross.
            q10_ret, q90_ret = sorted((float(q10_model.predict(X_infer)[0]), float(q90_model.predict(X_infer)[0])))
            close     = float(row['close_price'])
            price_q10 = close * (1.0 + q10_ret)
            price_q90 = close * (1.0 + q90_ret)
            price_q50 = None
            if q50_model is not None:
                price_q50 = close * (1.0 + min(max(float(q50_model.predict(X_infer)[0]), q10_ret), q90_ret))
            payloads.append((price_q10, price_q50, price_q90, scored_at, row['ticker'], row['date']))

        if payloads:
            cursor = conn.cursor()
            cursor.executemany("""
                UPDATE quant_signals
                SET price_q10 = ?, price_q50 = ?, price_q90 = ?, quantile_scored_at = ?
                WHERE ticker = ? AND date = ?
            """, payloads)
            conn.commit()
            logger.info('✅ 10-Day Price Range written for %s assets.', len(payloads))
        else:
            logger.warning("No valid quantile payloads generated.")

    except Exception as e:
        logger.error('Fatal error during quantile scoring: %s', e)
    finally:
        if conn:
            conn.close()
