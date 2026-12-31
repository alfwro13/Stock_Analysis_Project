import logging
import sqlite3
from bisect import bisect_right
from typing import Any, Dict, List, NamedTuple, Tuple

import numpy as np
import pandas as pd
from xgboost import XGBClassifier, XGBRegressor
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import average_precision_score
from sklearn.base import clone
from sklearn.model_selection import TimeSeriesSplit, RandomizedSearchCV

import memory_helpers
from helpers.cpu_helpers import compute_threads
from ml.model_compatibility_engine import dump_sklearn_artifact
from db.database import get_connection, log_notification
from scheduling.scheduler_manifest import job_label
from constants import (
    ML_TRAINING_ABORT_AVAILABLE_GB, ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB, ML_TRAINING_POST_LOAD_TABLE_MULTIPLE,
    ML_TRAINING_SEARCH_ITERATIONS,
    ML_LABEL, ML_LABEL_MAX_LATE_SESSIONS, ML_FEATURES, ML_CONFIDENCE_HIGH, ML_CONFIDENCE_LOW, PREDICTION_HORIZON_DAYS,
)
from ml.band_accuracy import Q_HIGH, Q_LOW, band_accuracy_text, log_band_accuracy, measure_band_accuracy, save_band_accuracy
from ml.ml_calibration import ExchangeRankBetaEnsemble, calibrate, fit_exchange_calibrators, rank_quantile
from ml.ml_features import (
    MODEL_PATH, FEATURE_STATS_PATH, QUANTILE_Q10_PATH, QUANTILE_Q50_PATH, QUANTILE_Q90_PATH, FEATURE_COLS,
    CONTINUOUS_FEATURES, FUNDAMENTAL_FEATURES, TRAINING_HISTORY_QUERY, TRAINING_REQUIRED_COLS,
    build_model_features, save_feature_stats, within_exchange,
)
from time_engine import exchange_sessions, ticker_exchange_from_suffix

logger = logging.getLogger(__name__)

# GUI name: "Global Model Training (Walk-Forward)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.


LABEL_COLS = ['next_close', 'future_close', 'exit_date']


def _load_training_history() -> pd.DataFrame:
    """Bound SQLite row-object allocations without sampling or changing the training population."""
    conn = None
    try:
        conn = get_connection()
        chunks = []
        for chunk in pd.read_sql_query(TRAINING_HISTORY_QUERY, conn, chunksize=10_000):
            # A column that is empty in a whole chunk arrives as object, and one such chunk would make the full column object.
            empty = [c for c in chunk.columns[chunk.isna().all()] if c != 'sector' and chunk[c].dtype == object]
            chunks.append(chunk.astype(dict.fromkeys(empty, float)))
        df = pd.concat(chunks, ignore_index=True)
        del chunks
    finally:
        if conn:
            conn.close()
    logger.info(
        "Training history loaded: %d rows, %.1f MiB table, %.1f MiB process RSS, %.1f MiB available",
        len(df), df.memory_usage(deep=True).sum() / 1024**2,
        memory_helpers.rss_mib(),
        memory_helpers.available_mib(),
    )
    return df


class _Split(NamedTuple):
    X_train: pd.DataFrame
    y_train: pd.Series
    X_calib: pd.DataFrame
    y_calib: pd.Series
    X_test: pd.DataFrame
    y_test: pd.Series
    train_dates: pd.Series
    train_exits: pd.Series
    calib_dates: pd.Series
    calib_groups: pd.Series
    test_dates: pd.Series
    test_groups: pd.Series


def _memory_gate(label: str, avail_gb: float, minimum_gb: float, when: str = "") -> bool:
    if avail_gb >= minimum_gb:
        return True
    msg = (
        f"{label} aborted{when}: only {avail_gb:.1f} GB RAM available "
        f"(minimum {minimum_gb:.2f} GB required). Free memory and retry."
    )
    logger.error(msg)
    log_notification("Error", msg)
    return False


def _enough_memory_before_load(label: str) -> bool:
    return _memory_gate(label, memory_helpers.available_mib() / 1024, ML_TRAINING_ABORT_AVAILABLE_GB)


def _enough_memory_after_load(label: str, history: pd.DataFrame) -> bool:
    """The pre-load gate cannot see the history's own footprint, and the feature build grows the child in proportion to it: a fixed minimum passed a history that later outgrew the host."""
    table_gb = history.memory_usage(deep=True).sum() / 1024**3
    return _memory_gate(
        label, memory_helpers.available_mib() / 1024,
        max(ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB, table_gb * ML_TRAINING_POST_LOAD_TABLE_MULTIPLE),
        " after loading the history",
    )


def _model_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Drops the raw columns before the dropna, the target and the sort copy the frame; float32 features change no model, because RandomForest and XGBoost cast their input to float32 themselves."""
    frame = df[FEATURE_COLS + ['ticker', 'date', 'close_price', 'exchange_group'] + LABEL_COLS]
    return frame.astype({col: np.float32 for col in FEATURE_COLS})


def _peak_rss_text() -> str:
    peak = memory_helpers.peak_rss_mib()
    return "" if peak is None else f" Peak RSS {peak:,.0f} MiB."


def _log_remaining_fundamental_nulls(df: pd.DataFrame) -> None:
    for col in FUNDAMENTAL_FEATURES:
        remaining_nulls = df[col].isna().sum()
        if remaining_nulls > 0:
            logger.warning(
                '  %s: %s NULLs remain after imputation (dates with zero equity coverage — will be dropped by dropna).',
                col,
                remaining_nulls,
            )


def _save_feature_stats(df: pd.DataFrame) -> None:
    """Written for the inference coverage guard and the train-vs-serve drift diagnostic in update_daily_ml_predictions."""
    logger.info("Computing and saving training population statistics...")
    train_universe_size = int(df.groupby('date')['ticker'].size().median())
    feature_stats: Dict[str, Any] = {
        '_meta': {'train_universe_size': train_universe_size},
        'features': {},
    }
    for col in CONTINUOUS_FEATURES:
        col_data = df[col].dropna()
        feature_stats['features'][col] = {
            'mean': float(col_data.mean()),
            'std':  float(col_data.std())
        }
        logger.info(
            "  Feature '%s': mean=%s, std=%s  (n=%s)",
            col,
            format(feature_stats['features'][col]['mean'], '.4f'),
            format(feature_stats['features'][col]['std'], '.4f'),
            format(len(col_data), ','),
        )
    logger.info('  Training universe size (median tickers/date): %s', format(train_universe_size, ','))
    save_feature_stats(feature_stats, FEATURE_STATS_PATH)
    logger.info('✅ Feature statistics saved to %s', FEATURE_STATS_PATH)


def _exits_late(df: pd.DataFrame) -> pd.Series:
    """True where the exit lies more than ML_LABEL_MAX_LATE_SESSIONS sessions of the ticker's exchange past the horizon: a ticker outside the nightly scan for a while has no rows for that time, and its 10th row is then weeks or months away."""
    late = pd.Series(False, index=df.index)
    known = df.loc[df['exit_date'].notna(), ['ticker', 'date', 'exit_date']]
    exchange = known['ticker'].map({t: ticker_exchange_from_suffix(t) for t in known['ticker'].unique()})
    for name, rows in known.groupby(exchange):
        sessions = [d.isoformat() for d in exchange_sessions(name, rows['date'].min(), rows['exit_date'].max())]
        position = {day: bisect_right(sessions, day) for day in set(rows['date'].unique()) | set(rows['exit_date'].unique())}
        spanned = rows['exit_date'].map(position) - rows['date'].map(position)
        late.loc[rows.index] = spanned > PREDICTION_HORIZON_DAYS + ML_LABEL_MAX_LATE_SESSIONS
    return late


def _add_label_bars(df: pd.DataFrame) -> None:
    """Adds the closes each label is measured between and the date of its exit; they stay empty for a row without a usable exit. Runs on every stored row, before those with missing features are dropped, so the bars are counted on the ticker's own rows."""
    by_ticker = df.groupby('ticker')
    df['next_close']   = by_ticker['close_price'].shift(-1)
    df['future_close'] = by_ticker['close_price'].shift(-PREDICTION_HORIZON_DAYS)
    df['exit_date']    = by_ticker['date'].shift(-PREDICTION_HORIZON_DAYS)
    late = _exits_late(df)
    df.loc[late, LABEL_COLS] = None
    logger.info('Training labels left out because they end over %s sessions late: %s', ML_LABEL_MAX_LATE_SESSIONS, format(int(late.sum()), ','))


def _forward_return(df: pd.DataFrame) -> pd.Series:
    """Entry proxy is close[T+1], exit close[T+PREDICTION_HORIZON_DAYS]; a 10-day horizon has a better signal-to-noise ratio than 5."""
    return (df['future_close'] - df['next_close']) / df['next_close']


def _band_return(df: pd.DataFrame) -> pd.Series:
    """Measured from close[T], because score_quantile_predictions multiplies the predicted return by that close."""
    return df['future_close'] / df['close_price'] - 1


def _add_classifier_target(df: pd.DataFrame) -> pd.DataFrame:
    """Positive when the 10-day return beats that date's median on the ticker's own exchange: a fixed return threshold labels volatility, and a pooled median labels one market beating another."""
    forward_return = _forward_return(df)
    df['target'] = (forward_return > within_exchange(forward_return, df['date'], df['exchange_group'], 'median')).astype(int)
    return df


def _purged_row_indices(dates: pd.Series, exit_dates: pd.Series, unique_dates: np.ndarray, region_ends: List[int]) -> List[List[int]]:
    """Row positions of the consecutive date regions ending at `region_ends` plus the remainder. A row whose label exits on or after the next region's first date is left out: a fixed number of calendar dates is not enough, because tickers trade on different days."""
    regions = []
    for start, end in zip([0] + region_ends, region_ends + [None]):
        rows = dates >= unique_dates[start]
        if end is not None:
            rows &= exit_dates < unique_dates[end]
        regions.append(dates.index[rows].tolist())
    return regions


def _log_class_distribution(df: pd.DataFrame) -> None:
    pos = (df['target'] == 1).sum()
    neg = (df['target'] == 0).sum()
    logger.info(
        'Class distribution — Positive (1): %s (%s) | Negative (0): %s (%s)',
        format(pos, ','),
        format(pos / len(df), '.1%'),
        format(neg, ','),
        format(neg / len(df), '.1%'),
    )


def _temporal_split(df: pd.DataFrame) -> _Split:
    """60/20/20 Train/Calib/Test by date, so calibration and the final score only use rows unseen during tuning."""
    df.sort_values('date', inplace=True)
    df.reset_index(drop=True, inplace=True)

    df = df[FEATURE_COLS + ['date', 'exit_date', 'target', 'exchange_group']]
    X_full = df[FEATURE_COLS]
    y_full = df['target']

    unique_dates = np.sort(df['date'].unique())
    date_series  = df['date'].reset_index(drop=True)
    group_series = df['exchange_group']
    n_dates      = len(unique_dates)

    train_end = int(n_dates * 0.60)
    calib_end = int(n_dates * 0.80)

    train_idx, calib_idx, test_idx = _purged_row_indices(date_series, df['exit_date'], unique_dates, [train_end, calib_end])

    split = _Split(
        X_train=X_full.iloc[train_idx], y_train=y_full.iloc[train_idx],
        X_calib=X_full.iloc[calib_idx], y_calib=y_full.iloc[calib_idx],
        X_test=X_full.iloc[test_idx],   y_test=y_full.iloc[test_idx],
        train_dates=date_series.iloc[train_idx].reset_index(drop=True),
        train_exits=df['exit_date'].iloc[train_idx].reset_index(drop=True),
        calib_dates=date_series.iloc[calib_idx], calib_groups=group_series.iloc[calib_idx],
        test_dates=date_series.iloc[test_idx],   test_groups=group_series.iloc[test_idx],
    )

    logger.info(
        'Temporal split — Train: %s rows (%s → %s)  |  Calib: %s rows (%s → %s)  |  Test: %s rows (%s → %s)',
        format(len(split.X_train), ','),
        split.train_dates.min(),
        split.train_dates.max(),
        format(len(split.X_calib), ','),
        split.calib_dates.min(),
        split.calib_dates.max(),
        format(len(split.X_test), ','),
        split.test_dates.min(),
        split.test_dates.max(),
    )
    return split


def _walk_forward_splits(train_dates: pd.Series, train_exits: pd.Series) -> List[Tuple[List[int], List[int]]]:
    logger.info("Constructing Strict 5-Fold Walk-Forward Splits on training region...")

    train_unique_dates = np.sort(train_dates.unique())

    cv_splits = []
    for _, te_date_idx in TimeSeriesSplit(n_splits=5).split(train_unique_dates):
        first_test, last_test = train_unique_dates[te_date_idx[0]], train_unique_dates[te_date_idx[-1]]
        tr_idx = train_dates.index[train_exits < first_test].tolist()
        te_idx = train_dates.index[train_dates.between(first_test, last_test)].tolist()
        if tr_idx and te_idx:
            cv_splits.append((tr_idx, te_idx))
    return cv_splits


def _search_hyperparameters(X_train, y_train, cv_splits):
    """Randomized search on the Train region only; returns the best (RF, XGB) estimators."""
    # scale_pos_weight derived from train set only to prevent test leakage
    neg_count_train        = (y_train == 0).sum()
    pos_count_train        = (y_train == 1).sum()
    scale_pos_weight_train = (
        neg_count_train / pos_count_train if pos_count_train > 0 else 1.0
    )

    # Threads share one copy of X_train; the searches stay at n_jobs=1 because worker processes would each copy it.
    rf_base = RandomForestClassifier(
        class_weight='balanced', random_state=42, n_jobs=compute_threads()
    )
    xgb_base = XGBClassifier(
        scale_pos_weight=scale_pos_weight_train,
        random_state=42, n_jobs=compute_threads(), eval_metric='logloss'
    )

    rf_param_dist = {
        'n_estimators':     [100, 150, 200, 250],
        'max_depth':        [4, 6, 8, 10],
        'min_samples_leaf': [1, 5, 10]
    }
    xgb_param_dist = {
        'n_estimators':    [100, 150, 200],
        'max_depth':       [3, 5, 7],
        'learning_rate':   [0.01, 0.05, 0.1],
        'subsample':       [0.7, 0.9, 1.0],
        'colsample_bytree': [0.7, 0.9, 1.0]
    }

    logger.info("Executing Randomized Search on training region only...")

    rf_search = RandomizedSearchCV(
        estimator=rf_base, param_distributions=rf_param_dist,
        n_iter=ML_TRAINING_SEARCH_ITERATIONS, cv=cv_splits, scoring='average_precision',
        random_state=42, n_jobs=1
    )
    xgb_search = RandomizedSearchCV(
        estimator=xgb_base, param_distributions=xgb_param_dist,
        n_iter=ML_TRAINING_SEARCH_ITERATIONS, cv=cv_splits, scoring='average_precision',
        random_state=42, n_jobs=1
    )

    rf_search.fit(X_train, y_train)
    xgb_search.fit(X_train, y_train)

    logger.info('Optimal RF Params Found:  %s', rf_search.best_params_)
    logger.info('Optimal XGB Params Found: %s', xgb_search.best_params_)

    # CV score on train region only — informational, not the headline metric
    train_cv_pr_auc = (rf_search.best_score_ + xgb_search.best_score_) / 2.0
    logger.info('Train-region CV Avg-Precision: %s', format(train_cv_pr_auc, '.4f'))

    return rf_search.best_estimator_, xgb_search.best_estimator_


def _raw_scores(rf, xgb, X) -> np.ndarray:
    return (rf.predict_proba(X)[:, 1] + xgb.predict_proba(X)[:, 1]) / 2.0


def _log_score_spread(region: str, probs: np.ndarray, groups: pd.Series) -> None:
    scores = pd.Series(probs * 100.0, index=groups.index)
    for name, part in [('all', scores)] + list(scores.groupby(groups)):
        logger.info(
            '%s ML Confidence spread (%s): n=%s, mean %.1f, >= %s: %s, < %s: %s',
            region, name, format(len(part), ','), part.mean(),
            ML_CONFIDENCE_HIGH, format(float((part >= ML_CONFIDENCE_HIGH).mean()), '.1%'),
            ML_CONFIDENCE_LOW, format(float((part < ML_CONFIDENCE_LOW).mean()), '.1%'),
        )


def _holdout_pr_auc(best_rf, best_xgb, split: _Split) -> Tuple[float, float, np.ndarray]:
    """The only honest PR-AUC: the calibration is fitted on Calib ranks and scored on Test, which tuning and calibration never touched. Also returns the Calib ranks, which the production calibration reuses."""
    logger.info("Calibrating on held-out calibration region (never seen during tuning)...")

    calib_u = rank_quantile(_raw_scores(best_rf, best_xgb, split.X_calib), split.calib_dates, split.calib_groups)
    calibrators = fit_exchange_calibrators(calib_u, split.y_calib.to_numpy(), split.calib_groups)

    test_u = rank_quantile(_raw_scores(best_rf, best_xgb, split.X_test), split.test_dates, split.test_groups)
    ensemble_probs_test = calibrate(calibrators, test_u, split.test_groups)
    true_oos_pr_auc  = average_precision_score(split.y_test, ensemble_probs_test)
    true_oos_baseline = float(split.y_test.mean())
    logger.info(
        '✅ True OOS PR-AUC (clean holdout): %s  (random baseline = %s)',
        format(true_oos_pr_auc, '.4f'),
        format(true_oos_baseline, '.4f'),
    )
    _log_score_spread('Holdout', ensemble_probs_test, split.test_groups)
    return true_oos_pr_auc, true_oos_baseline, calib_u


def _refit_production_ensemble(final_rf, final_xgb, X_prod, y_prod, split: _Split, calib_u: np.ndarray) -> ExchangeRankBetaEnsemble:
    """Hyperparameters are fixed; refit on Train + Calib for more signal, then calibrate on out-of-sample ranks only: the Calib ranks of the Train-fitted models plus the Test ranks of the refit, about 40% of dates instead of one 20% regime. Ranks put both models on one scale."""
    final_rf.fit(X_prod, y_prod)
    final_xgb.fit(X_prod, y_prod)

    test_u = rank_quantile(_raw_scores(final_rf, final_xgb, split.X_test), split.test_dates, split.test_groups)
    groups = pd.concat([split.calib_groups, split.test_groups])
    calibrators = fit_exchange_calibrators(
        np.concatenate([calib_u, test_u]), np.concatenate([split.y_calib.to_numpy(), split.y_test.to_numpy()]), groups,
    )
    for exchange, (a, b, c) in calibrators.items():
        logger.info('Beta calibration %s: a=%.4f, b=%.4f, c=%.4f', exchange, a, b, c)
    _log_score_spread('Production calibration', calibrate(calibrators, np.concatenate([calib_u, test_u]), groups), groups)
    return ExchangeRankBetaEnsemble([final_rf, final_xgb], calibrators, ML_LABEL)


def train_global_ml_model() -> bool:
    """Fundamentals are joined and preprocessed for drift diagnostics only; FEATURE_COLS excludes them (see ml/ml_features.py). False when training did not finish."""
    logger.info("Initiating Global ML Model Training pipeline with Hyperparameter Optimization...")

    if not _enough_memory_before_load("ML Training"):
        return False

    log_notification("Info", f"{job_label('ml_training_job')} initiated.")

    try:
        df = _load_training_history()

        if df.empty:
            logger.warning("No data found in DB. Aborting ML training.")
            return False

        if not _enough_memory_after_load("ML Training", df):
            return False

        _add_label_bars(df)
        df.dropna(subset=TRAINING_REQUIRED_COLS, inplace=True)

        if df.empty:
            logger.warning("No rows with every required feature. Aborting ML training.")
            return False

        logger.info('Extracting features from %s historical records...', len(df))

        df = build_model_features(df)
        _log_remaining_fundamental_nulls(df)
        _save_feature_stats(df)

        df = _model_frame(df)
        memory_helpers.log_sample("ML Training after the feature build")
        df.dropna(subset=FEATURE_COLS + LABEL_COLS, inplace=True)
        df = _add_classifier_target(df)

        if len(df) < 1000:
            logger.warning('Insufficient training samples (%s).', len(df))
            return False

        _log_class_distribution(df)

        split = _temporal_split(df)
        del df
        memory_helpers.log_sample("ML Training after the temporal split")

        cv_splits = _walk_forward_splits(split.train_dates, split.train_exits)
        best_rf, best_xgb = _search_hyperparameters(split.X_train, split.y_train, cv_splits)
        del cv_splits

        true_oos_pr_auc, true_oos_baseline, calib_u = _holdout_pr_auc(best_rf, best_xgb, split)

        logger.info("Refitting production model on Train + Calib region (80% of data); calibrating on the Calib and Test regions...")

        X_prod = pd.concat([split.X_train, split.X_calib])
        y_prod = pd.concat([split.y_train, split.y_calib])

        final_rf = clone(best_rf)
        final_xgb = clone(best_xgb)
        del best_rf, best_xgb
        split = split._replace(X_train=None, X_calib=None)
        production_ensemble = _refit_production_ensemble(final_rf, final_xgb, X_prod, y_prod, split, calib_u)
        del split

        dump_sklearn_artifact(production_ensemble, MODEL_PATH)
        logger.info('✅ Production ML Ensemble saved to %s', MODEL_PATH)
        log_notification(
            "Success",
            f"ML Model trained — True OOS PR-AUC: {true_oos_pr_auc:.2%}  "
            f"(baseline: {true_oos_baseline:.2%}). Not proven in liquid shares: the score is context only.{_peak_rss_text()}"
        )
        return True

    except Exception as e:
        logger.error('Fatal error during ML training: %s', e)
        log_notification("Error", f"ML Model Training failed: {str(e)}")
        return False


def train_quantile_models() -> bool:
    """Q10/Q50/Q90 XGBoost regressors on the classifier's feature pipeline with a clipped 10-day return target (inference converts it to prices). False when training did not finish."""
    logger.info("Initiating Quantile Regression model training (Q10 / Q50 / Q90)...")

    if not _enough_memory_before_load("Quantile training"):
        return False

    try:
        df = _load_training_history()

        if df.empty:
            logger.warning("No data found for quantile training. Aborting.")
            return False

        if not _enough_memory_after_load("Quantile training", df):
            return False

        _add_label_bars(df)
        df.dropna(subset=TRAINING_REQUIRED_COLS, inplace=True)
        df = build_model_features(df)
        df = _model_frame(df).assign(hist_vol_20=df['hist_vol_20'].astype(np.float32))
        memory_helpers.log_sample("Quantile training after the feature build")
        df.dropna(subset=FEATURE_COLS + LABEL_COLS, inplace=True)

        df['return_target'] = _band_return(df).clip(-1.0, 1.0)

        if len(df) < 1000:
            logger.warning('Insufficient training samples (%s) for quantile training.', len(df))
            return False

        df.sort_values('date', inplace=True)
        df.reset_index(drop=True, inplace=True)

        df = df[FEATURE_COLS + ['date', 'exit_date', 'return_target', 'exchange_group', 'hist_vol_20']]
        X_full = df[FEATURE_COLS]
        y_full = df['return_target']

        unique_dates = np.sort(df['date'].unique())
        date_series  = df['date'].reset_index(drop=True)
        train_idx, test_idx = _purged_row_indices(date_series, df['exit_date'], unique_dates, [int(len(unique_dates) * 0.80)])

        X_train = X_full.iloc[train_idx]
        y_train = y_full.iloc[train_idx]
        X_test  = X_full.iloc[test_idx]
        y_test  = y_full.iloc[test_idx]

        logger.info(
            'Quantile temporal split — Train: %s rows | Test: %s rows', format(len(X_train), ','), format(len(X_test), ',')
        )
        memory_helpers.log_sample("Quantile training after the temporal split")

        _xgb_params = dict(
            n_estimators=200, max_depth=5, learning_rate=0.05,
            subsample=0.8, colsample_bytree=0.8,
            random_state=42, n_jobs=compute_threads(),
        )

        q10 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=Q_LOW, **_xgb_params)
        q50 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=0.50, **_xgb_params)
        q90 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=Q_HIGH, **_xgb_params)
        q10.fit(X_train, y_train)
        q50.fit(X_train, y_train)
        q90.fit(X_train, y_train)

        q10_preds = q10.predict(X_test)
        q90_preds = q90.predict(X_test)
        crossing_pct = float(np.mean(q10_preds >= q90_preds))
        low, high = np.minimum(q10_preds, q90_preds), np.maximum(q10_preds, q90_preds)
        usual_return = y_train.groupby(df['exchange_group'].iloc[train_idx]).median()
        holdout = df.iloc[test_idx][['date', 'exchange_group', 'hist_vol_20']]
        accuracy = measure_band_accuracy(holdout.assign(
            actual=y_test, q10=low, q50=np.clip(q50.predict(X_test), low, high), q90=high,
            usual_return=holdout['exchange_group'].map(usual_return).fillna(float(y_train.median())),
        ))
        log_band_accuracy(accuracy)
        logger.info(
            'Test-set quantile diagnostics — Q10 median: %s, Q90 median: %s, crossing rate: %s',
            format(float(np.median(q10_preds)), '.4f'),
            format(float(np.median(q90_preds)), '.4f'),
            format(crossing_pct, '.2%'),
        )

        del q10, q50, q90, X_train, y_train, X_test, y_test, holdout, df

        final_q10 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=Q_LOW, **_xgb_params)
        final_q50 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=0.50, **_xgb_params)
        final_q90 = XGBRegressor(objective='reg:quantileerror', quantile_alpha=Q_HIGH, **_xgb_params)
        final_q10.fit(X_full, y_full)
        final_q50.fit(X_full, y_full)
        final_q90.fit(X_full, y_full)
        final_q10.label_ = ML_FEATURES
        final_q50.label_ = ML_FEATURES
        final_q90.label_ = ML_FEATURES

        dump_sklearn_artifact(final_q10, QUANTILE_Q10_PATH)
        dump_sklearn_artifact(final_q90, QUANTILE_Q90_PATH)
        dump_sklearn_artifact(final_q50, QUANTILE_Q50_PATH)
        logger.info(
            '✅ Quantile models saved — Q10: %s, Q50: %s, Q90: %s', QUANTILE_Q10_PATH, QUANTILE_Q50_PATH, QUANTILE_Q90_PATH
        )
        try:
            save_band_accuracy(accuracy)
        except sqlite3.Error as e:
            logger.error('10-Day Price Range accuracy not stored: %s', e)
        log_notification(
            "Success",
            f"Quantile Regression models trained — 10-Day Price Range ready. "
            f"Test crossing rate: {crossing_pct:.2%}.{band_accuracy_text(accuracy)}{_peak_rss_text()}"
        )
        return True

    except Exception as e:
        logger.error('Fatal error during quantile training: %s', e)
        log_notification("Error", f"Quantile Regression Training failed: {str(e)}")
        return False
