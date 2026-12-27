"""
tests/ml/test_ml_training_engine.py — ML training unit tests

Covers:
  • _load_training_history reads in batches without changing rows and closes its connection on failure
  • train_global_ml_model / train_quantile_models complete after releasing intermediates
  • train_global_ml_model stages: search budget by RAM, target labels, temporal split purged by label
    exit date, walk-forward folds and the saved feature statistics
  • the label's bars: every priced row counts, a row with a missing feature is no training row, and a
    label ending too many exchange sessions late (a hole in the ticker's rows) is left out
"""

from unittest.mock import MagicMock, patch

import joblib
import numpy as np
import pandas as pd
import pytest

from db import database as _db_module
from ml.ml_features import exchange_groups


@pytest.fixture
def training_history(fake_inference_df):
    tickers = [f"MEMTEST{i:02d}" for i in range(12)]
    dates = pd.date_range("2025-01-01", periods=220, freq="B").strftime("%Y-%m-%d")
    frame = fake_inference_df(tickers * len(dates))
    frame["date"] = np.repeat(dates, len(tickers))
    from ml.ml_features import FUNDAMENTAL_FEATURES

    rows = frame.drop(columns=FUNDAMENTAL_FEATURES + ["sector"])
    conn = None
    try:
        conn = _db_module.get_connection()
        rows.to_sql("quant_signals", conn, if_exists="append", index=False)
        yield frame
    finally:
        if conn:
            conn.execute("DELETE FROM quant_signals WHERE ticker LIKE 'MEMTEST%'")
            conn.commit()
            conn.close()


def test_training_load_uses_batches_without_changing_rows(training_history):
    from ml import ml_training_engine as engine

    read_sql = pd.read_sql_query
    queries = []

    def read_batches(query, conn, **kwargs):
        assert kwargs["chunksize"] == 10_000
        queries.append(query)
        return read_sql(query, conn, chunksize=137)

    with patch.object(engine.pd, "read_sql_query", side_effect=read_batches):
        actual = engine._load_training_history()
    conn = None
    try:
        conn = _db_module.get_connection()
        expected = read_sql(queries[0], conn)
    finally:
        if conn:
            conn.close()
    empty = [c for c in expected.columns[expected.isna().all()] if c != "sector"]
    pd.testing.assert_frame_equal(actual, expected.astype(dict.fromkeys(empty, float)))
    assert actual.index.equals(pd.RangeIndex(len(actual)))
    assert set(training_history["ticker"]) <= set(actual["ticker"])


def test_training_load_keeps_a_column_numeric_that_is_empty_in_one_batch(training_history):
    """An object column is several times larger, which the RAM check after the load counts, and np.log1p fails on it."""
    from ml import ml_training_engine as engine

    read_sql = pd.read_sql_query
    first_date = training_history["date"].min()
    batch = int((training_history["date"] == first_date).sum())
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("UPDATE quant_signals SET mom_12m_skip1m = NULL, volume = NULL WHERE date = ?", (first_date,))
        conn.commit()
    finally:
        if conn:
            conn.close()

    with patch.object(engine.pd, "read_sql_query", side_effect=lambda query, conn, **_: read_sql(query, conn, chunksize=batch)):
        actual = engine._load_training_history()

    assert actual["mom_12m_skip1m"].isna().any() and actual["mom_12m_skip1m"].notna().any()
    assert actual["mom_12m_skip1m"].dtype == actual["volume"].dtype == np.float64


def test_training_load_closes_connection_after_partial_read_failure():
    import sqlite3
    from ml import ml_training_engine as engine

    connections = []
    get_connection = engine.get_connection

    def opened_connection():
        conn = get_connection()
        connections.append(conn)
        return conn

    def failing_batches(*args, **kwargs):
        yield pd.DataFrame({"ticker": ["TEST"]})
        raise RuntimeError("read failed")

    with patch.object(engine, "get_connection", side_effect=opened_connection), \
         patch.object(engine.pd, "read_sql_query", side_effect=failing_batches):
        with pytest.raises(RuntimeError, match="read failed"):
            engine._load_training_history()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


@pytest.mark.restore_tables("price_band_accuracy")
@pytest.mark.parametrize("kind", ["classifier", "quantile"])
def test_training_completes_after_releasing_intermediates(training_history, tmp_path, kind):
    from ml import ml_training_engine as engine
    from constants import ML_FEATURES, ML_LABEL
    from ml.ml_calibration import POOLED, ExchangeRankBetaEnsemble
    from ml.ml_features import WHOLE_DATE

    search_class = engine.RandomizedSearchCV
    regressor_class = engine.XGBRegressor

    def small_search(**kwargs):
        kwargs["param_distributions"] = {"n_estimators": [2], "max_depth": [2]}
        kwargs["n_iter"] = 1
        return search_class(**kwargs)

    def small_regressor(**kwargs):
        kwargs["n_estimators"] = 2
        kwargs["max_depth"] = 2
        return regressor_class(**kwargs)

    paths = ["MODEL_PATH", "FEATURE_STATS_PATH", "QUANTILE_Q10_PATH", "QUANTILE_Q50_PATH", "QUANTILE_Q90_PATH"]
    from contextlib import ExitStack

    with ExitStack() as stack:
        for name in paths:
            suffix = ".json" if name == "FEATURE_STATS_PATH" else ".joblib"
            stack.enter_context(patch.object(engine, name, tmp_path / (name + suffix)))
        stack.enter_context(patch.object(engine, "RandomizedSearchCV", side_effect=small_search))
        stack.enter_context(patch.object(engine, "XGBRegressor", side_effect=small_regressor))
        notify = stack.enter_context(patch.object(engine, "log_notification"))
        stack.enter_context(patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0))
        if kind == "classifier":
            assert engine.train_global_ml_model() is True
            assert "Peak RSS" in notify.call_args.args[1]
            model = joblib.load(engine.MODEL_PATH)
            X = pd.DataFrame(np.zeros((2, len(engine.FEATURE_COLS))), columns=engine.FEATURE_COLS)
            scores = model.probabilities(X, pd.Series(["2026-01-01"] * 2), pd.Series([WHOLE_DATE] * 2))
            assert np.isfinite(scores).all()
            assert isinstance(model, ExchangeRankBetaEnsemble)
            assert POOLED in model.calibrators_
            assert model.label_ == ML_LABEL
            assert engine.FEATURE_STATS_PATH.exists()
        else:
            assert engine.train_quantile_models() is True
            assert "Peak RSS" in notify.call_args.args[1]
            for path in [engine.QUANTILE_Q10_PATH, engine.QUANTILE_Q50_PATH, engine.QUANTILE_Q90_PATH]:
                model = joblib.load(path)
                scores = model.predict(pd.DataFrame(np.zeros((2, len(engine.FEATURE_COLS))), columns=engine.FEATURE_COLS))
                assert np.isfinite(scores).all()
                assert model.label_ == ML_FEATURES


@pytest.mark.parametrize("available_gb, enough", [(0.5, False), (1.0, True), (8.0, True)])
def test_pre_load_gate_only_checks_the_abort_minimum(available_gb, enough):
    from ml import ml_training_engine as engine

    with patch.object(engine.memory_helpers, "available_mib", return_value=available_gb * 1024), \
         patch.object(engine, "log_notification") as notify:
        assert engine._enough_memory_before_load("ML Training") is enough
    assert notify.called is (not enough)


def test_search_draws_the_configured_iteration_budget():
    from ml import ml_training_engine as engine
    from constants import ML_TRAINING_SEARCH_ITERATIONS

    with patch.object(engine, "RandomizedSearchCV") as search:
        search.return_value.best_score_ = 0.3
        engine._search_hyperparameters(pd.DataFrame({"a": [0, 1]}), pd.Series([0, 1]), [])
    assert [c.kwargs["n_iter"] for c in search.call_args_list] == [ML_TRAINING_SEARCH_ITERATIONS] * 2


def test_search_estimators_use_the_compute_threads_while_the_searches_stay_single_process():
    from ml import ml_training_engine as engine

    with patch.object(engine, "RandomizedSearchCV") as search, patch.object(engine, "compute_threads", return_value=3):
        search.return_value.best_score_ = 0.3
        engine._search_hyperparameters(pd.DataFrame({"a": [0, 1]}), pd.Series([0, 1]), [])
    assert [c.kwargs["estimator"].n_jobs for c in search.call_args_list] == [3, 3]
    assert [c.kwargs["n_jobs"] for c in search.call_args_list] == [1, 1]


def test_classifier_target_labels_beating_the_dates_median_return_and_drops_unresolved_rows():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    n = 30
    big_jump = np.where(np.arange(n) >= 13, 106.0, 100.0)
    small_jump = np.where(np.arange(n) >= 13, 101.0, 100.0)
    df = pd.DataFrame({
        "ticker": ["BIG"] * n + ["MID"] * n + ["SMALL"] * n,
        "date": list(range(n)) * 3,
        "close_price": np.concatenate([np.where(np.arange(n) >= 13, 130.0, 100.0), big_jump, small_jump]),
    })
    df["exchange_group"] = exchange_groups(df)
    engine._add_label_bars(df)
    df.dropna(subset=engine.LABEL_COLS, inplace=True)
    result = engine._add_classifier_target(df)

    assert len(result) == 3 * (n - PREDICTION_HORIZON_DAYS)
    rows = result[result["date"] == 3].set_index("ticker")["target"].to_dict()
    assert rows == {"BIG": 1, "MID": 0, "SMALL": 0}


def test_classifier_target_gives_a_small_rise_above_the_median_a_positive_label():
    from ml import ml_training_engine as engine

    n = 30
    flat = np.full(n, 100.0)
    df = pd.DataFrame({
        "ticker": ["FALL"] * n + ["FLAT"] * n + ["TINY"] * n,
        "date": list(range(n)) * 3,
        "close_price": np.concatenate([np.where(np.arange(n) >= 13, 90.0, 100.0), flat, np.where(np.arange(n) >= 13, 100.5, 100.0)]),
    })
    df["exchange_group"] = exchange_groups(df)
    engine._add_label_bars(df)
    result = engine._add_classifier_target(df)

    row = result[result["date"] == 3].set_index("ticker")["target"].to_dict()
    assert row == {"FALL": 0, "FLAT": 0, "TINY": 1}


@pytest.fixture
def small_exchange_threshold():
    with patch("ml.ml_features.ML_EXCHANGE_MIN_TICKERS", 2):
        yield


def test_classifier_target_takes_the_median_per_exchange_not_pooled(small_exchange_threshold):
    from ml import ml_training_engine as engine

    n = 30
    after = np.arange(n) >= 13
    df = pd.DataFrame({
        "ticker": ["LA.L"] * n + ["LB.L"] * n + ["UA"] * n + ["UB"] * n,
        "date": list(range(n)) * 4,
        "close_price": np.concatenate([
            np.where(after, 150.0, 100.0), np.where(after, 140.0, 100.0),
            np.where(after, 105.0, 100.0), np.where(after, 102.0, 100.0),
        ]),
    })
    df["exchange_group"] = exchange_groups(df)
    engine._add_label_bars(df)
    result = engine._add_classifier_target(df)

    row = result[result["date"] == 3].set_index("ticker")["target"].to_dict()
    assert row == {"LA.L": 1, "LB.L": 0, "UA": 1, "UB": 0}


def test_classifier_target_labels_a_lone_small_exchange_ticker_against_the_whole_date(small_exchange_threshold):
    from ml import ml_training_engine as engine
    from ml.ml_features import WHOLE_DATE
    from time_engine import ticker_exchange_from_suffix

    n = 30
    after = np.arange(n) >= 13
    df = pd.DataFrame({
        "ticker": ["LA.L"] * n + ["LB.L"] * n + ["LONE.PA"] * n,
        "date": list(range(n)) * 3,
        "close_price": np.concatenate([
            np.where(after, 100.0, 100.0), np.where(after, 90.0, 100.0), np.where(after, 130.0, 100.0),
        ]),
    })
    df["exchange_group"] = exchange_groups(df)
    engine._add_label_bars(df)
    result = engine._add_classifier_target(df)

    rows = result[result["date"] == 3].set_index("ticker")
    lse = ticker_exchange_from_suffix("LA.L")
    assert rows["exchange_group"].to_dict() == {"LA.L": lse, "LB.L": lse, "LONE.PA": WHOLE_DATE}
    assert rows["target"].to_dict() == {"LA.L": 1, "LB.L": 0, "LONE.PA": 1}


def test_refit_production_ensemble_calibrates_on_calib_and_test_ranks_and_carries_the_label():
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.tree import DecisionTreeClassifier
    from ml import ml_training_engine as engine
    from ml.ml_calibration import POOLED, ExchangeRankBetaEnsemble
    from ml.ml_features import WHOLE_DATE
    from constants import ML_LABEL

    rng = np.random.default_rng(0)

    def region(n_dates, per_date):
        n = n_dates * per_date
        X = pd.DataFrame(rng.normal(size=(n, 3)), columns=list("abc"))
        dates = pd.Series(np.repeat([f"2025-01-{d + 1:02d}" for d in range(n_dates)], per_date))
        return X, pd.Series((X["a"] > 0).astype(int)), dates, pd.Series([WHOLE_DATE] * n)

    X_train, y_train, _, _ = region(6, 20)
    X_calib, y_calib, calib_dates, calib_groups = region(3, 20)
    X_test, y_test, test_dates, test_groups = region(3, 20)
    split = engine._Split(
        X_train=X_train, y_train=y_train, X_calib=X_calib, y_calib=y_calib, X_test=X_test, y_test=y_test,
        train_dates=pd.Series(dtype=str), train_exits=pd.Series(dtype=str), calib_dates=calib_dates, calib_groups=calib_groups,
        test_dates=test_dates, test_groups=test_groups,
    )
    calib_u = np.tile(np.linspace(0.025, 0.975, 20), 3)

    ensemble = engine._refit_production_ensemble(
        RandomForestClassifier(n_estimators=5, random_state=0),
        DecisionTreeClassifier(max_depth=3, random_state=0),
        pd.concat([X_train, X_calib]), pd.concat([y_train, y_calib]), split, calib_u,
    )

    assert isinstance(ensemble, ExchangeRankBetaEnsemble)
    assert ensemble.label_ == ML_LABEL
    assert list(ensemble.calibrators_) == [POOLED]
    probs = ensemble.probabilities(X_test, test_dates, test_groups)
    assert probs.shape == (60,) and ((probs > 0) & (probs < 1)).all()


def test_temporal_split_regions_are_ordered_and_purged():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    dates = [f"2025-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(100 + PREDICTION_HORIZON_DAYS)]
    rng = np.random.default_rng(0)
    df = pd.DataFrame({
        "date": np.repeat(dates[:100], 3), "exit_date": np.repeat(dates[PREDICTION_HORIZON_DAYS:], 3),
        "target": rng.integers(0, 2, 300), "exchange_group": "whole_date",
    })
    for col in engine.FEATURE_COLS:
        df[col] = rng.normal(size=300)
    df = df.sample(frac=1.0, random_state=1)

    split = engine._temporal_split(df)

    assert len(split.X_train) == 3 * (60 - PREDICTION_HORIZON_DAYS)
    assert len(split.X_calib) == 3 * (20 - PREDICTION_HORIZON_DAYS)
    assert len(split.X_test) == 3 * 20
    assert len(split.train_dates) == len(split.X_train)
    assert split.train_dates.index.equals(pd.RangeIndex(len(split.X_train)))
    assert split.train_dates.max() == dates[60 - PREDICTION_HORIZON_DAYS - 1]
    assert dates[60 - PREDICTION_HORIZON_DAYS] not in set(split.train_dates)
    assert split.train_exits.max() == dates[59]
    assert split.train_exits.index.equals(split.train_dates.index)
    assert len(split.calib_dates) == len(split.calib_groups) == len(split.X_calib)
    assert len(split.test_dates) == len(split.test_groups) == len(split.X_test)


def test_purged_row_indices_drop_rows_exiting_in_the_next_region_and_keep_the_last_region_whole():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    unique_dates = np.arange(100)
    date_series = pd.Series(np.repeat(unique_dates, 2))
    exit_dates = date_series + PREDICTION_HORIZON_DAYS

    train, test = engine._purged_row_indices(date_series, exit_dates, unique_dates, [80])
    assert date_series.iloc[train].max() == 80 - PREDICTION_HORIZON_DAYS - 1
    assert date_series.iloc[test].min() == 80
    assert len(test) == 2 * 20

    train, calib, test = engine._purged_row_indices(date_series, exit_dates, unique_dates, [60, 80])
    assert date_series.iloc[train].max() == 60 - PREDICTION_HORIZON_DAYS - 1
    assert date_series.iloc[calib].min() == 60
    assert date_series.iloc[calib].max() == 80 - PREDICTION_HORIZON_DAYS - 1
    assert date_series.iloc[test].min() == 80


def _uneven_calendar_history():
    """Weekdays for two US and two LSE tickers, with LSE-only holidays and Saturday bars carried by one ticker."""
    weekdays = pd.date_range("2025-01-01", periods=300, freq="B")
    lse = weekdays[np.arange(len(weekdays)) % 7 != 3]
    saturdays = pd.date_range("2025-01-04", weekdays[-1], freq="W-SAT")
    calendars = {"UA": weekdays, "UB": weekdays, "LA.L": lse, "LB.L": lse, "SOLO": weekdays.union(saturdays)}
    return pd.concat(
        [pd.DataFrame({"ticker": ticker, "date": days.strftime("%Y-%m-%d"), "close_price": 100.0})
         for ticker, days in calendars.items()],
        ignore_index=True,
    )


def test_no_label_reaches_the_next_region_when_tickers_trade_on_different_days():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS
    from sklearn.model_selection import TimeSeriesSplit

    df = _uneven_calendar_history()
    engine._add_label_bars(df)
    df.dropna(subset=engine.LABEL_COLS, inplace=True)
    df.sort_values("date", inplace=True)
    df.reset_index(drop=True, inplace=True)
    df["target"], df["exchange_group"] = 0, "whole_date"
    for col in engine.FEATURE_COLS:
        df[col] = 0.0
    row_id = engine.FEATURE_COLS[0]
    df[row_id] = np.arange(len(df))
    dates, exits = df["date"], df["exit_date"]
    unique_dates = np.sort(dates.unique())

    def check_boundary(kept, region, first_next):
        previous = unique_dates[np.searchsorted(unique_dates, first_next) - 1]
        assert set(kept) == set(df.index[region & (exits < first_next)])
        assert (region & (exits == first_next)).any()
        assert set(df.index[region & (exits == previous)]) <= set(kept)
        assert (region & (exits == previous)).any()

    split = engine._temporal_split(df.copy())
    calib_start, test_start = unique_dates[int(len(unique_dates) * 0.60)], unique_dates[int(len(unique_dates) * 0.80)]
    check_boundary(split.X_train[row_id], dates < calib_start, calib_start)
    check_boundary(split.X_calib[row_id], (dates >= calib_start) & (dates < test_start), test_start)
    assert set(split.X_test[row_id]) == set(df.index[dates >= test_start])

    old_train_stop = unique_dates[int(len(unique_dates) * 0.60) - PREDICTION_HORIZON_DAYS]
    assert (exits[dates < old_train_stop] >= calib_start).any()

    train_unique = np.sort(split.train_dates.unique())
    folds = engine._walk_forward_splits(split.train_dates, split.train_exits)
    test_blocks = [train_unique[te] for _, te in TimeSeriesSplit(n_splits=5).split(train_unique)]
    assert len(folds) == len(test_blocks) == 5
    for (train_idx, test_idx), block in zip(folds, test_blocks):
        first_test = block[0]
        previous = train_unique[np.searchsorted(train_unique, first_test) - 1]
        assert (split.train_exits.iloc[train_idx] < first_test).all()
        assert (split.train_exits == first_test).any()
        assert set(split.train_exits.index[split.train_exits == previous]) <= set(train_idx)
        assert (split.train_exits == previous).any()
        assert set(test_idx) == set(split.train_dates.index[split.train_dates.isin(block)])

    train_idx, test_idx = engine._purged_row_indices(dates, exits, unique_dates, [int(len(unique_dates) * 0.80)])
    check_boundary(train_idx, dates < test_start, test_start)
    assert set(test_idx) == set(df.index[dates >= test_start])


@pytest.mark.parametrize("trainer, stop_at", [("train_global_ml_model", "_temporal_split"), ("train_quantile_models", "_band_return")])
def test_a_row_without_a_feature_still_counts_as_a_bar_of_its_tickers_label(trainer, stop_at):
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    n, gap = 400, 100
    dates = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    history = pd.concat(
        [pd.DataFrame({"ticker": ticker, "date": dates, "close_price": (1 + growth) ** np.arange(n)})
         for ticker, growth in [("LOW", 0.001), ("MID", 0.002), ("HIGH", 0.01)]],
        ignore_index=True,
    )
    history["exchange_group"] = "whole_date"
    for col in engine.FEATURE_COLS + engine.TRAINING_REQUIRED_COLS:
        history[col] = 0.0
    history.loc[(history["ticker"] == "HIGH") & (history["date"] == dates[gap]), "mom_1m"] = np.nan
    captured = []

    def capture(df):
        captured.append(df.copy())
        raise RuntimeError("stop after capture")

    with patch.object(engine, "_load_training_history", return_value=history), \
         patch.object(engine, "build_model_features", side_effect=lambda df: df), \
         patch.object(engine, "_save_feature_stats"), \
         patch.object(engine, "_log_remaining_fundamental_nulls"), \
         patch.object(engine, "log_notification"), \
         patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, stop_at, side_effect=capture):
        assert getattr(engine, trainer)() is False

    rows = captured[0].set_index(["ticker", "date"])
    assert ("HIGH", dates[gap]) not in rows.index
    assert rows.loc[("HIGH", dates[gap - PREDICTION_HORIZON_DAYS]), "exit_date"] == dates[gap]
    if stop_at == "_temporal_split":
        assert rows.loc[("MID", dates[gap]), "target"] == 1
        assert rows.loc[("MID", dates[gap - 1]), "target"] == 0


@pytest.mark.restore_tables("price_band_accuracy")
def test_quantile_training_splits_80_20_by_label_exit_date_and_stores_the_band_accuracy_of_the_20(training_history, tmp_path, small_exchange_threshold):
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    captured = {}
    real = engine._purged_row_indices
    regressor_class = engine.XGBRegressor

    def small_regressor(**kwargs):
        return regressor_class(**{**kwargs, "n_estimators": 2, "max_depth": 2})

    def spy(date_series, exit_dates, unique_dates, region_ends):
        regions = real(date_series, exit_dates, unique_dates, region_ends)
        captured.update(dates=date_series, exits=exit_dates, unique=unique_dates, ends=region_ends, regions=regions)
        return regions

    with patch.object(engine, "_purged_row_indices", side_effect=spy), \
         patch.object(engine, "QUANTILE_Q10_PATH", tmp_path / "q10.joblib"), \
         patch.object(engine, "QUANTILE_Q50_PATH", tmp_path / "q50.joblib"), \
         patch.object(engine, "QUANTILE_Q90_PATH", tmp_path / "q90.joblib"), \
         patch.object(engine, "log_notification"), \
         patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, "XGBRegressor", side_effect=small_regressor):
        assert engine.train_quantile_models() is True

    unique = captured["unique"]
    conn = None
    try:
        conn = _db_module.get_connection()
        stored = {r["market_days"]: r for r in conn.execute("SELECT * FROM price_band_accuracy")}
    finally:
        if conn:
            conn.close()
    first_test = unique[captured["ends"][0]]
    assert joblib.load(tmp_path / "q50.joblib").get_params()["quantile_alpha"] == 0.5
    from constants import ML_FEATURES
    assert joblib.load(tmp_path / "q50.joblib").label_ == ML_FEATURES
    for column in ("plain_inside", "plain_below", "plain_above", "plain_pinball_loss",
                   "q50_error", "no_change_error", "usual_return_error"):
        assert all(row[column] is not None for row in stored.values()), column
    assert set(stored) == {"all", "calm", "middle", "stressed"}
    assert (stored["all"]["first_date"], stored["all"]["last_date"]) == (first_test, unique[-1])
    assert stored["all"]["inside"] + stored["all"]["below_q10"] + stored["all"]["above_q90"] == pytest.approx(1.0)
    assert captured["ends"] == [int(len(unique) * 0.80)]
    train_idx, test_idx = captured["regions"]
    assert (captured["exits"].iloc[train_idx] < first_test).all()
    assert captured["dates"].iloc[test_idx].min() == first_test
    calendar = pd.Index(np.sort(training_history["date"].unique()))
    bars_ahead = calendar.get_indexer(captured["exits"]) - calendar.get_indexer(captured["dates"])
    assert (bars_ahead == PREDICTION_HORIZON_DAYS).all()


@pytest.mark.restore_tables("price_band_accuracy")
def test_a_failed_accuracy_write_does_not_lose_the_trained_bands(training_history, tmp_path, small_exchange_threshold):
    import sqlite3
    from ml import ml_training_engine as engine

    regressor_class = engine.XGBRegressor
    with patch.object(engine, "save_band_accuracy", side_effect=sqlite3.OperationalError("database is locked")), \
         patch.object(engine, "QUANTILE_Q10_PATH", tmp_path / "q10.joblib"), \
         patch.object(engine, "QUANTILE_Q50_PATH", tmp_path / "q50.joblib"), \
         patch.object(engine, "QUANTILE_Q90_PATH", tmp_path / "q90.joblib"), \
         patch.object(engine, "log_notification") as notified, \
         patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, "XGBRegressor", side_effect=lambda **kw: regressor_class(**{**kw, "n_estimators": 2, "max_depth": 2})):
        assert engine.train_quantile_models() is True
    assert (tmp_path / "q10.joblib").exists() and (tmp_path / "q90.joblib").exists()
    assert "inside the range (target 80%)" in notified.call_args.args[1]


def test_band_return_starts_at_the_signal_close_and_the_classifier_return_a_day_later():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    closes = [100.0, 110.0] + [120.0] * (PREDICTION_HORIZON_DAYS - 2) + [132.0, 140.0]
    frame = pd.DataFrame({"ticker": "A", "date": range(len(closes)), "close_price": closes})
    engine._add_label_bars(frame)
    frame.dropna(subset=engine.LABEL_COLS, inplace=True)

    assert frame["exit_date"].tolist() == [PREDICTION_HORIZON_DAYS, PREDICTION_HORIZON_DAYS + 1]
    assert engine._band_return(frame).tolist() == pytest.approx([0.32, 140 / 110 - 1])
    assert engine._forward_return(frame).tolist() == pytest.approx([0.2, 140 / 120 - 1])


def test_walk_forward_folds_train_only_on_labels_resolved_before_the_test_block():
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    n_dates = 60
    train_dates = pd.Series(np.repeat(np.arange(n_dates), 2))
    folds = engine._walk_forward_splits(train_dates, train_dates + PREDICTION_HORIZON_DAYS)

    assert len(folds) == 4
    for train_idx, test_idx in folds:
        gap = train_dates.iloc[test_idx].min() - train_dates.iloc[train_idx].max()
        assert gap > PREDICTION_HORIZON_DAYS


def test_feature_stats_record_universe_size_and_feature_moments(tmp_path):
    import json
    from ml import ml_training_engine as engine

    rng = np.random.default_rng(2)
    df = pd.DataFrame({
        "ticker": ["A", "B", "C", "A", "B"],
        "date": ["d1", "d1", "d1", "d2", "d2"],
    })
    for col in engine.CONTINUOUS_FEATURES:
        df[col] = rng.normal(size=5)
    path = tmp_path / "stats.json"
    with patch.object(engine, "FEATURE_STATS_PATH", path):
        engine._save_feature_stats(df)

    stats = json.loads(path.read_text())
    assert stats["_meta"]["train_universe_size"] == 2
    assert set(stats["features"]) == set(engine.CONTINUOUS_FEATURES)
    assert stats["features"]["rsi_14"]["mean"] == pytest.approx(float(df["rsi_14"].mean()))


@pytest.mark.parametrize("trainer, label", [("train_global_ml_model", "ML Training"), ("train_quantile_models", "Quantile training")])
def test_training_refuses_to_start_below_the_pre_load_minimum_with_one_notification(trainer, label):
    from ml import ml_training_engine as engine
    from constants import ML_TRAINING_ABORT_AVAILABLE_GB

    with patch.object(engine.memory_helpers, "available_mib", return_value=(ML_TRAINING_ABORT_AVAILABLE_GB - 0.1) * 1024), \
         patch.object(engine, "_load_training_history", side_effect=AssertionError("history must not be loaded")), \
         patch.object(engine, "log_notification") as notify:
        assert getattr(engine, trainer)() is False

    errors = [c.args[1] for c in notify.call_args_list if c.args[0] == "Error"]
    assert len(errors) == 1
    assert errors[0].startswith(f"{label} aborted: only")
    assert "Free memory and retry." in errors[0]


@pytest.mark.parametrize("available_mib, enough", [(512.0, False), (1024.0, False), (1.4 * 1024, False), (1.5 * 1024, True), (4096.0, True)])
def test_post_load_guard_falls_back_to_the_fixed_minimum_for_a_small_history(available_mib, enough):
    from ml import ml_training_engine as engine
    from constants import ML_TRAINING_ABORT_AVAILABLE_GB, ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB

    assert ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB > ML_TRAINING_ABORT_AVAILABLE_GB
    history = pd.DataFrame({"close_price": [1.0, 2.0]})
    with patch.object(engine.memory_helpers, "available_mib", return_value=available_mib), \
         patch.object(engine, "log_notification") as notify:
        assert engine._enough_memory_after_load("ML Training", history) is enough
    assert notify.called is (not enough)


def test_post_load_guard_scales_with_the_loaded_table():
    from ml import ml_training_engine as engine
    from constants import ML_TRAINING_POST_LOAD_TABLE_MULTIPLE

    rows = 1_500_000
    history = pd.DataFrame({"close_price": np.zeros(rows), "volume": np.zeros(rows)})
    table_gb = history.memory_usage(deep=True).sum() / 1024**3
    needed_gb = table_gb * ML_TRAINING_POST_LOAD_TABLE_MULTIPLE
    floor_gb = 0.01
    assert needed_gb > floor_gb

    between_gb = (floor_gb + needed_gb) / 2
    with patch.object(engine, "ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB", floor_gb), \
         patch.object(engine.memory_helpers, "available_mib", return_value=between_gb * 1024), \
         patch.object(engine, "log_notification") as notify:
        assert engine._enough_memory_after_load("ML Training", history) is False
    assert f"(minimum {needed_gb:.2f} GB required)" in notify.call_args.args[1]

    with patch.object(engine, "ML_TRAINING_POST_LOAD_MIN_AVAILABLE_GB", floor_gb), \
         patch.object(engine.memory_helpers, "available_mib", return_value=(needed_gb + 0.1) * 1024), \
         patch.object(engine, "log_notification") as notify:
        assert engine._enough_memory_after_load("ML Training", history) is True
    notify.assert_not_called()


def _frame_with_extra_columns(n=6):
    from ml.ml_training_engine import FEATURE_COLS

    rng = np.random.default_rng(0)
    data = {col: rng.normal(size=n) for col in FEATURE_COLS}
    data.update(ticker=list("ABCABC")[:n], date=pd.date_range("2025-01-01", periods=n),
                close_price=rng.uniform(1, 9, n), exchange_group="US",
                next_close=1.0, future_close=2.0, exit_date="2025-02-01",
                open_price=1.0, volume=5, raw_extra="x")
    return pd.DataFrame(data)


def test_model_frame_keeps_only_the_model_columns_as_float32_with_order_and_nans():
    from ml import ml_training_engine as engine

    df = _frame_with_extra_columns()
    df = df.sample(frac=1, random_state=1)
    df.loc[df.index[2], engine.FEATURE_COLS[0]] = np.nan
    out = engine._model_frame(df)

    assert list(out.columns) == engine.FEATURE_COLS + [
        "ticker", "date", "close_price", "exchange_group", "next_close", "future_close", "exit_date"]
    assert all(out[col].dtype == np.float32 for col in engine.FEATURE_COLS)
    assert out["close_price"].dtype == np.float64
    assert list(out.index) == list(df.index)
    assert out[engine.FEATURE_COLS[0]].isna().tolist() == df[engine.FEATURE_COLS[0]].isna().tolist()
    np.testing.assert_array_equal(
        out[engine.FEATURE_COLS[1]].to_numpy(), df[engine.FEATURE_COLS[1]].to_numpy().astype(np.float32))


def test_float32_features_leave_the_fitted_models_unchanged():
    from sklearn.ensemble import RandomForestClassifier
    from xgboost import XGBClassifier, XGBRegressor
    from ml import ml_training_engine as engine

    rng = np.random.default_rng(42)
    X64 = pd.DataFrame(rng.normal(size=(3000, len(engine.FEATURE_COLS))) * 3.7, columns=engine.FEATURE_COLS)
    y_class = (X64.iloc[:, 0] + rng.normal(size=3000) > 0).astype(int).to_numpy()
    y_return = (X64.iloc[:, 1] * 0.01 + rng.normal(scale=0.02, size=3000)).to_numpy()
    X32 = X64.astype(np.float32)

    def fitted(make, X, y):
        return make().fit(X, y)

    for make in (
        lambda: RandomForestClassifier(n_estimators=15, max_depth=6, random_state=7, n_jobs=1),
        lambda: XGBClassifier(n_estimators=15, max_depth=3, random_state=7, n_jobs=1),
    ):
        a, b = fitted(make, X64, y_class), fitted(make, X32, y_class)
        assert np.array_equal(a.predict_proba(X64), b.predict_proba(X32))
        assert np.array_equal(a.predict_proba(X64), b.predict_proba(X64))

    def quantile():
        return XGBRegressor(objective="reg:quantileerror", quantile_alpha=0.9, n_estimators=15, max_depth=3,
                            random_state=7, n_jobs=1)

    a, b = fitted(quantile, X64, y_return), fitted(quantile, X32, y_return)
    assert np.array_equal(a.predict(X64), b.predict(X32))
    assert np.array_equal(a.predict(X64), b.predict(X64))


@pytest.mark.parametrize("trainer", ["train_global_ml_model", "train_quantile_models"])
def test_training_aborts_with_a_notification_when_the_history_load_leaves_too_little_memory(trainer):
    from ml import ml_training_engine as engine

    history = pd.DataFrame({"ticker": ["A"], "date": ["2025-01-01"], "close_price": [1.0]})
    with patch.object(engine.memory_helpers, "available_mib", side_effect=[8 * 1024.0, 1.0 * 1024]), \
         patch.object(engine, "_load_training_history", return_value=history), \
         patch.object(engine, "build_model_features", side_effect=AssertionError("features must not be built")), \
         patch.object(engine, "log_notification") as notify:
        assert getattr(engine, trainer)() is False

    errors = [c.args[1] for c in notify.call_args_list if c.args[0] == "Error"]
    assert len(errors) == 1
    assert "after loading the history" in errors[0]


@pytest.mark.parametrize("trainer", ["train_global_ml_model", "train_quantile_models"])
def test_training_reports_failure_for_an_empty_history(trainer):
    from ml import ml_training_engine as engine

    with patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, "_load_training_history", return_value=pd.DataFrame()), \
         patch.object(engine, "log_notification"):
        assert getattr(engine, trainer)() is False


@pytest.mark.parametrize("trainer", ["train_global_ml_model", "train_quantile_models"])
def test_training_reports_failure_when_a_stage_raises(trainer):
    from ml import ml_training_engine as engine

    with patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, "_load_training_history", side_effect=RuntimeError("read failed")), \
         patch.object(engine, "log_notification") as notify:
        assert getattr(engine, trainer)() is False
    assert any("read failed" in c.args[1] for c in notify.call_args_list)


def _sessions(exchange, start, end):
    from time_engine import exchange_sessions

    return [day.isoformat() for day in exchange_sessions(exchange, start, end)]


def _seed_history(fake_inference_df, rows):
    """Stores (ticker, date) rows in quant_signals with every indicator filled and returns them."""
    from ml.ml_features import FUNDAMENTAL_FEATURES

    frame = fake_inference_df([ticker for ticker, _ in rows])
    frame["date"] = [day for _, day in rows]
    frame = frame.drop(columns=FUNDAMENTAL_FEATURES + ["sector"])
    conn = None
    try:
        conn = _db_module.get_connection()
        frame.to_sql("quant_signals", conn, if_exists="append", index=False)
    finally:
        if conn:
            conn.close()
    return frame


def _trained_rows(trainer):
    """The rows a training run hands to its split, from the stored history through the real query and feature build."""
    from ml import ml_training_engine as engine

    captured = []

    def capture(df):
        captured.append(df.copy())
        raise RuntimeError("stop after capture")

    stop_at = "_temporal_split" if trainer == "train_global_ml_model" else "_band_return"
    with patch.object(engine, "_save_feature_stats"), \
         patch.object(engine, "log_notification"), \
         patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0), \
         patch.object(engine, stop_at, side_effect=capture):
        assert getattr(engine, trainer)() is False
    return captured[0].set_index(["ticker", "date"])


TRAINERS = ["train_global_ml_model", "train_quantile_models"]


@pytest.mark.restore_tables("quant_signals")
@pytest.mark.parametrize("trainer", TRAINERS)
def test_a_row_with_a_missing_feature_is_a_bar_but_no_training_row_nor_part_of_the_z_scores(fake_inference_df, trainer):
    from constants import PREDICTION_HORIZON_DAYS

    tickers = [f"LBLF{i}" for i in range(6)]
    days = _sessions("NYSE", "2019-01-01", "2019-12-31")[:220]
    frame = _seed_history(fake_inference_df, [(t, d) for d in days for t in tickers])
    gap = 100
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("UPDATE quant_signals SET mom_1m = NULL, rsi_14 = 1000 WHERE ticker = ? AND date = ?",
                     (tickers[0], days[gap]))
        conn.commit()
    finally:
        if conn:
            conn.close()

    rows = _trained_rows(trainer)

    assert (tickers[0], days[gap]) not in rows.index
    assert rows.loc[(tickers[0], days[gap - PREDICTION_HORIZON_DAYS]), "exit_date"] == days[gap]
    peers = frame[(frame["date"] == days[gap]) & (frame["ticker"] != tickers[0])].set_index("ticker")["rsi_14"]
    expected = (peers - peers.mean()) / peers.std()
    for ticker in peers.index:
        assert rows.loc[(ticker, days[gap]), "rsi_14_z"] == pytest.approx(expected[ticker], abs=1e-6)


@pytest.mark.restore_tables("quant_signals")
@pytest.mark.parametrize("trainer", TRAINERS)
def test_a_hole_of_weeks_in_a_tickers_rows_costs_only_the_labels_that_cross_it(fake_inference_df, trainer):
    from constants import PREDICTION_HORIZON_DAYS as horizon

    tickers = [f"LBLH{i}" for i in range(6)]
    days = _sessions("NYSE", "2019-01-01", "2019-12-31")[:220]
    hole = range(100, 120)
    _seed_history(fake_inference_df, [
        (t, d) for i, d in enumerate(days) for t in tickers if not (t == tickers[0] and i in hole)])

    rows = _trained_rows(trainer)

    def labelled(ticker):
        return set(rows.loc[ticker].index)

    stored = {d for i, d in enumerate(days) if i not in hole}
    assert labelled(tickers[0]) == stored - set(days[hole.start - horizon:hole.start]) - set(days[-horizon:])
    assert labelled(tickers[1]) == set(days[:-horizon])


@pytest.mark.parametrize("missing, kept", [(5, True), (6, False)])
def test_a_label_may_end_five_sessions_late_and_no_more(missing, kept):
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    assert PREDICTION_HORIZON_DAYS == 10
    days = _sessions("NYSE", "2025-03-03", "2025-05-30")
    stored = days[:5] + days[5 + missing:]
    df = pd.DataFrame({"ticker": "A", "date": stored, "close_price": 100.0})

    engine._add_label_bars(df)

    row = df.set_index("date").loc[days[0]]
    assert days.index(stored[PREDICTION_HORIZON_DAYS]) == PREDICTION_HORIZON_DAYS + missing
    assert row.notna()[["next_close", "future_close", "exit_date"]].tolist() == [kept] * 3


@pytest.mark.parametrize("ticker, exchange", [("A", "NYSE"), ("A.L", "LSE")])
def test_holidays_are_not_counted_as_sessions_a_label_is_late_by(ticker, exchange):
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    days = _sessions(exchange, "2025-12-01", "2026-01-30")
    before_christmas = days.index("2025-12-19")

    def labelled(stored):
        df = pd.DataFrame({"ticker": ticker, "date": stored, "close_price": 100.0})
        engine._add_label_bars(df)
        return df.set_index("date")["exit_date"].dropna()

    exits = labelled(days)
    assert list(exits.index) == days[:-PREDICTION_HORIZON_DAYS]
    assert (pd.Timestamp(exits[days[before_christmas]]) - pd.Timestamp(days[before_christmas])).days > 15

    # Five sessions missing over the holidays: 15 exchange sessions, but more weekdays than that.
    late = labelled(days[:before_christmas + 1] + days[before_christmas + 6:])
    exit_date = late[days[before_christmas]]
    assert days.index(exit_date) - before_christmas == 15
    assert np.busday_count(days[before_christmas], exit_date) > 15


@pytest.mark.restore_tables("quant_signals")
def test_a_sentiment_only_row_is_not_loaded_and_is_no_bar_of_the_label(fake_inference_df):
    from ml import ml_training_engine as engine
    from constants import PREDICTION_HORIZON_DAYS

    days = _sessions("NYSE", "2019-03-01", "2019-04-30")
    _seed_history(fake_inference_df, [("LBLS", d) for d in days])
    saturday = "2019-03-09"
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("INSERT INTO quant_signals (ticker, date, sentiment_score) VALUES ('LBLS', ?, 0.5)", (saturday,))
        conn.commit()
    finally:
        if conn:
            conn.close()

    history = engine._load_training_history()
    history = history[history["ticker"] == "LBLS"].copy()
    engine._add_label_bars(history)

    assert saturday not in set(history["date"])
    assert history["exit_date"].dropna().tolist() == days[PREDICTION_HORIZON_DAYS:]


@pytest.mark.restore_tables("quant_signals")
@pytest.mark.parametrize("trainer", TRAINERS)
def test_training_stops_quietly_when_no_row_has_every_required_feature(fake_inference_df, trainer):
    """A history younger than the 12-month momentum's warm-up has priced rows and no training row."""
    from ml import ml_training_engine as engine

    _seed_history(fake_inference_df, [("LBLW", d) for d in _sessions("NYSE", "2019-03-01", "2019-04-30")])
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("UPDATE quant_signals SET mom_12m_skip1m = NULL")
        conn.commit()
    finally:
        if conn:
            conn.close()

    with patch.object(engine, "_save_feature_stats") as stats, \
         patch.object(engine, "log_notification") as notify, \
         patch.object(engine.memory_helpers, "available_mib", return_value=8 * 1024.0):
        assert getattr(engine, trainer)() is False

    stats.assert_not_called()
    assert not [c for c in notify.call_args_list if c.args[0] == "Error"]
