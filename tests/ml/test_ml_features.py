"""
tests/test_ml_features.py — ML feature registry unit tests

Covers pure business logic:
  • cross_sectional_zscore: normal case, zero-std guard, NaN passthrough
  • _winsorize_and_impute_fundamentals:
      - clipping to FUNDAMENTAL_BOUNDS
      - negative trailing_pe → NaN (loss-making company signal)
      - cross-sectional median imputation per date
      - columns absent from FUNDAMENTAL_FEATURES are left untouched
  • build_model_features: derived columns, inf cleaning, sector fallback, per-date z-scores
  • save_feature_stats / load_feature_stats: JSON round trip, null for a missing measurement,
    None for an absent, corrupt or wrongly-shaped file
"""

import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db.database import get_connection
from ml.ml_features import (
    INFERENCE_WINDOW_QUERY,
    CONTINUOUS_FEATURES,
    FEATURE_COLS,
    WHOLE_DATE,
    cross_sectional_zscore,
    exchange_groups,
    within_exchange,
    _winsorize_and_impute_fundamentals,
    FUNDAMENTAL_BOUNDS,
    build_model_features,
    load_feature_stats,
    newest_row_per_ticker,
    save_feature_stats,
)


pytestmark = pytest.mark.restore_tables("quant_signals", "stock_signals")


# ── cross_sectional_zscore ────────────────────────────────────────────────────

class TestCrossSectionalZscore:
    def test_standard_case_mean_zero(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        result = cross_sectional_zscore(s)
        assert abs(result.mean()) < 1e-10

    def test_standard_case_std_one(self):
        s = pd.Series([10.0, 20.0, 30.0, 40.0, 50.0])
        result = cross_sectional_zscore(s)
        assert abs(result.std(ddof=0) - 1.0) < 1e-6 or abs(result.std() - 1.0) < 0.05

    def test_zero_std_returns_zero_series(self):
        # All identical values → std=0 → result should be all zeros
        s = pd.Series([5.0, 5.0, 5.0, 5.0])
        result = cross_sectional_zscore(s)
        assert (result == 0.0).all()

    def test_single_value_returns_zero(self):
        s = pd.Series([42.0])
        result = cross_sectional_zscore(s)
        assert result.iloc[0] == 0.0

    def test_positive_values_above_mean_are_positive_z(self):
        s = pd.Series([1.0, 2.0, 3.0])
        result = cross_sectional_zscore(s)
        assert result.iloc[2] > 0  # 3.0 > mean(2.0)
        assert result.iloc[0] < 0  # 1.0 < mean(2.0)

    def test_nan_propagation(self):
        s = pd.Series([1.0, float('nan'), 3.0])
        result = cross_sectional_zscore(s)
        assert pd.isna(result.iloc[1])

    def test_returns_series(self):
        s = pd.Series([1.0, 2.0, 3.0])
        result = cross_sectional_zscore(s)
        assert isinstance(result, pd.Series)


# ── _winsorize_and_impute_fundamentals ────────────────────────────────────────

def _make_fund_df(**col_overrides) -> pd.DataFrame:
    """Minimal two-row DataFrame with all fundamental columns and a date column."""
    base = {
        'date':          ['2026-01-01', '2026-01-01'],
        'trailing_pe':   [20.0, 25.0],
        'price_to_book': [2.0,  3.0],
        'profit_margin': [0.15, 0.20],
        'roe':           [0.18, 0.22],
        'revenue_growth':[0.10, 0.15],
        'debt_to_equity':[50.0, 80.0],
    }
    base.update(col_overrides)
    return pd.DataFrame(base)


class TestWinsorizeAndImputeFundamentals:
    # ── clipping ─────────────────────────────────────────────────────────────

    def test_trailing_pe_clipped_at_upper_bound(self):
        df = _make_fund_df(trailing_pe=[400.0, 10.0])
        result = _winsorize_and_impute_fundamentals(df)
        hi = FUNDAMENTAL_BOUNDS['trailing_pe'][1]
        assert result['trailing_pe'].iloc[0] == hi

    def test_trailing_pe_clipped_at_lower_bound(self):
        # Lower bound for trailing_pe is 0.0
        df = _make_fund_df(trailing_pe=[10.0, 0.5])
        result = _winsorize_and_impute_fundamentals(df)
        lo = FUNDAMENTAL_BOUNDS['trailing_pe'][0]
        assert result['trailing_pe'].iloc[1] >= lo

    def test_price_to_book_clipped_at_upper_bound(self):
        df = _make_fund_df(price_to_book=[200.0, 2.0])
        result = _winsorize_and_impute_fundamentals(df)
        hi = FUNDAMENTAL_BOUNDS['price_to_book'][1]
        assert result['price_to_book'].iloc[0] == hi

    def test_debt_to_equity_clipped_at_upper_bound(self):
        df = _make_fund_df(debt_to_equity=[999.0, 50.0])
        result = _winsorize_and_impute_fundamentals(df)
        hi = FUNDAMENTAL_BOUNDS['debt_to_equity'][1]
        assert result['debt_to_equity'].iloc[0] == hi

    def test_values_within_bounds_are_unchanged(self):
        df = _make_fund_df(trailing_pe=[20.0, 25.0])
        result = _winsorize_and_impute_fundamentals(df)
        assert result['trailing_pe'].iloc[0] == 20.0
        assert result['trailing_pe'].iloc[1] == 25.0

    # ── negative PE → NaN (loss-making company rule) ─────────────────────────

    def test_negative_trailing_pe_becomes_nan_before_imputation(self):
        # Single-row date group so there are no peers to impute from.
        # Negative PE → NaN; group median is also NaN → stays NaN.
        df = pd.DataFrame({
            'date':          ['2026-01-01'],
            'trailing_pe':   [-5.0],
            'price_to_book': [2.0],
            'profit_margin': [0.1],
            'roe':           [0.1],
            'revenue_growth':[0.1],
            'debt_to_equity':[50.0],
        })
        result = _winsorize_and_impute_fundamentals(df)
        assert pd.isna(result['trailing_pe'].iloc[0])

    def test_negative_trailing_pe_gets_peer_median_when_available(self):
        # With a valid peer on the same date, the NaN is imputed.
        df = _make_fund_df(trailing_pe=[-5.0, 20.0])
        result = _winsorize_and_impute_fundamentals(df)
        # Row 0 was NaN; row 1 = 20.0 → group median = 20.0 → imputed to 20.0
        assert result['trailing_pe'].iloc[0] == 20.0

    def test_zero_trailing_pe_becomes_nan_before_imputation(self):
        df = pd.DataFrame({
            'date':          ['2026-01-01'],
            'trailing_pe':   [0.0],
            'price_to_book': [2.0],
            'profit_margin': [0.1],
            'roe':           [0.1],
            'revenue_growth':[0.1],
            'debt_to_equity':[50.0],
        })
        result = _winsorize_and_impute_fundamentals(df)
        assert pd.isna(result['trailing_pe'].iloc[0])

    def test_positive_trailing_pe_not_nulled(self):
        df = _make_fund_df(trailing_pe=[0.01, 20.0])
        result = _winsorize_and_impute_fundamentals(df)
        assert not pd.isna(result['trailing_pe'].iloc[0])

    # ── median imputation ─────────────────────────────────────────────────────

    def test_null_imputed_with_group_median(self):
        # Three rows on the same date; one has NaN trailing_pe.
        # After imputation it should receive the median of the other two.
        df = pd.DataFrame({
            'date':          ['2026-01-01', '2026-01-01', '2026-01-01'],
            'trailing_pe':   [10.0, float('nan'), 30.0],
            'price_to_book': [2.0, 2.0, 2.0],
            'profit_margin': [0.1, 0.1, 0.1],
            'roe':           [0.1, 0.1, 0.1],
            'revenue_growth':[0.1, 0.1, 0.1],
            'debt_to_equity':[50.0, 50.0, 50.0],
        })
        result = _winsorize_and_impute_fundamentals(df)
        expected_median = 20.0  # median(10, 30)
        assert result['trailing_pe'].iloc[1] == expected_median

    def test_all_null_date_group_stays_null(self):
        # A date where ALL rows have NaN → median is NaN → values stay NaN
        df = pd.DataFrame({
            'date':          ['2026-01-01', '2026-01-01'],
            'trailing_pe':   [float('nan'), float('nan')],
            'price_to_book': [2.0, 2.0],
            'profit_margin': [0.1, 0.1],
            'roe':           [0.1, 0.1],
            'revenue_growth':[0.1, 0.1],
            'debt_to_equity':[50.0, 50.0],
        })
        result = _winsorize_and_impute_fundamentals(df)
        assert pd.isna(result['trailing_pe'].iloc[0])
        assert pd.isna(result['trailing_pe'].iloc[1])

    def test_imputation_is_per_date_not_global(self):
        # Two dates with different PE levels; NaN on date2 should get date2's median
        df = pd.DataFrame({
            'date':          ['2026-01-01', '2026-01-01', '2026-01-02', '2026-01-02'],
            'trailing_pe':   [10.0, 20.0, 100.0, float('nan')],
            'price_to_book': [2.0, 2.0, 2.0, 2.0],
            'profit_margin': [0.1, 0.1, 0.1, 0.1],
            'roe':           [0.1, 0.1, 0.1, 0.1],
            'revenue_growth':[0.1, 0.1, 0.1, 0.1],
            'debt_to_equity':[50.0, 50.0, 50.0, 50.0],
        })
        result = _winsorize_and_impute_fundamentals(df)
        # date2 has only one non-null value (100.0) → median = 100.0
        assert result['trailing_pe'].iloc[3] == 100.0


class TestBuildModelFeatures:
    TICKERS = [f"BMF{i:02d}" for i in range(12)]

    def test_adds_every_model_feature_column(self, fake_inference_df):
        result = build_model_features(fake_inference_df(self.TICKERS))
        assert set(FEATURE_COLS) <= set(result.columns)

    def test_derived_columns_follow_their_formulas(self, fake_inference_df):
        raw = fake_inference_df(self.TICKERS)
        row = raw.iloc[0]
        result = build_model_features(raw.copy()).iloc[0]
        assert result["dist_sma_50"] == (row["close_price"] - row["sma_50"]) / row["sma_50"]
        assert result["macd_pct"] == row["macd"] / row["close_price"]
        assert result["dollar_vol_log"] == np.log1p(row["close_price"] * row["volume"])

    def test_z_scores_are_zero_mean_per_date(self, fake_inference_df):
        result = build_model_features(fake_inference_df(self.TICKERS))
        for col in CONTINUOUS_FEATURES:
            assert abs(result[f"{col}_z"].mean()) < 1e-9, col

    def test_z_scores_are_zero_mean_within_each_exchange_even_when_one_exchange_is_shifted(self, fake_inference_df):
        us = [f"BMU{i:02d}" for i in range(12)]
        uk = [f"BML{i:02d}.L" for i in range(12)]
        raw = fake_inference_df(us + uk)
        is_uk = raw["ticker"].str.endswith(".L")
        raw.loc[is_uk, "mom_1m"] += 5.0
        with patch("ml.ml_features.ML_EXCHANGE_MIN_TICKERS", 5):
            result = build_model_features(raw)
        for mask in (is_uk, ~is_uk):
            assert abs(result.loc[mask, "mom_1m_z"].mean()) < 1e-9
            assert result.loc[mask, "mom_1m_z"].std() == pytest.approx(1.0)

    def test_keeps_raw_columns_and_mutates_in_place(self, fake_inference_df):
        raw = fake_inference_df(self.TICKERS)
        raw_rsi = raw["rsi_14"].copy()
        result = build_model_features(raw)
        assert result is raw
        pd.testing.assert_series_equal(result["rsi_14"], raw_rsi)

    def test_zero_divisor_becomes_nan_not_inf(self, fake_inference_df):
        raw = fake_inference_df(self.TICKERS)
        raw.loc[0, "sma_50"] = 0.0
        result = build_model_features(raw)
        assert pd.isna(result.loc[0, "dist_sma_50"])
        assert not np.isinf(result[CONTINUOUS_FEATURES].to_numpy(dtype=float)).any()

    def test_unknown_sector_and_missing_flags_use_defaults(self, fake_inference_df):
        raw = fake_inference_df(self.TICKERS)
        raw.loc[0, "sector"] = "Not A Sector"
        raw.loc[1, "sector"] = None
        raw["volume_surge"] = raw["volume_surge"].astype(float)
        raw.loc[0, "volume_surge"] = np.nan
        result = build_model_features(raw)
        assert list(result.loc[[0, 1], "sector_code"]) == [99, 99]
        assert result.loc[0, "volume_surge"] == 0


class TestFeatureStatsFile:
    STATS = {"_meta": {"train_universe_size": 1200}, "features": {"rsi_14": {"mean": 51.5, "std": 12.0}}}

    def test_round_trip_leaves_no_temp_file(self, tmp_path):
        path = tmp_path / "feature_stats.json"
        save_feature_stats(self.STATS, path)
        assert load_feature_stats(path) == self.STATS
        assert [p.name for p in tmp_path.iterdir()] == ["feature_stats.json"]

    def test_non_finite_moment_is_stored_as_null(self, tmp_path):
        path = tmp_path / "feature_stats.json"
        stats = {"_meta": {"train_universe_size": 5}, "features": {"rsi_14": {"mean": 1.0, "std": float("nan")}}}
        save_feature_stats(stats, path)
        assert json.loads(path.read_text())["features"]["rsi_14"]["std"] is None
        assert load_feature_stats(path)["features"]["rsi_14"]["std"] is None

    def test_missing_file_is_none(self, tmp_path):
        assert load_feature_stats(tmp_path / "absent.json") is None

    def test_corrupt_or_wrongly_shaped_file_is_none(self, tmp_path):
        path = tmp_path / "feature_stats.json"
        for content in ("{not json", "[1, 2]", '{"_meta": 3, "features": {}}', '{"_meta": {}}'):
            path.write_text(content)
            assert load_feature_stats(path) is None

    def test_pickle_is_never_read(self, tmp_path):
        path = tmp_path / "feature_stats.json"
        path.write_bytes(b"\x80\x04N.")
        assert load_feature_stats(path) is None


class TestFeatureQuerySector:
    def test_sector_code_comes_from_stock_signals(self):
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "INSERT INTO quant_signals (ticker, date, close_price, volume, mom_1m, mom_12m_skip1m, atr_pct, "
                "rel_strength_5d, rel_strength_20d) VALUES ('ZZSECQ', '2026-01-02', 10.0, 1000, 0.1, 0.2, 0.02, 0.01, 0.02)"
            )
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, sector) VALUES ('ZZSECQ', 'Technology')")
            conn.commit()
            df = pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=("2026-01-01",))
        finally:
            if conn:
                conn.close()
        row = df[df["ticker"] == "ZZSECQ"]
        assert list(row["sector"]) == ["Technology"]
        assert list(build_model_features(row.copy())["sector_code"]) == [1]


class TestSelectedRowsKeepTheirWholeDateZscore:
    def test_zscore_of_a_selected_row_comes_from_every_ticker_on_its_date(self, fake_inference_df):
        full_tickers = [f"ZZ{i:02d}" for i in range(30)]
        full = fake_inference_df(full_tickers, date_str="2026-11-05")
        thin = fake_inference_df(full_tickers[:3], date_str="2026-11-06")
        thin["mom_1m"] = thin["mom_1m"] + 10.0

        reference = build_model_features(full.copy()).set_index("ticker")
        picked = newest_row_per_ticker(build_model_features(pd.concat([full, thin], ignore_index=True)))
        picked = picked.set_index("ticker")

        from_full_date = full_tickers[3:]
        assert picked.loc[from_full_date, "mom_1m_z"].tolist() == pytest.approx(
            reference.loc[from_full_date, "mom_1m_z"].tolist()
        )
        assert set(picked.loc[full_tickers[:3], "date"]) == {"2026-11-06"}

        selected_only = build_model_features(full[full["ticker"].isin(from_full_date)].copy()).set_index("ticker")
        assert selected_only.loc[from_full_date, "mom_1m_z"].tolist() != pytest.approx(
            reference.loc[from_full_date, "mom_1m_z"].tolist()
        )


class TestInferenceWindowQuery:
    @staticmethod
    def _seed(ticker, day):
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, volume, mom_1m, mom_12m_skip1m, atr_pct, "
                "rel_strength_5d, rel_strength_20d) VALUES (?, ?, 10.0, 1000, 0.1, 0.2, 0.02, 0.01, 0.02)",
                (ticker, day),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    def test_returns_every_complete_row_from_the_window_start_on(self):
        for day in ("2026-02-02", "2026-02-03", "2026-02-04"):
            self._seed("ZZWIN", day)
        conn = None
        try:
            conn = get_connection()
            df = pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=("2026-02-03",))
        finally:
            if conn:
                conn.close()
        assert sorted(df[df["ticker"] == "ZZWIN"]["date"]) == ["2026-02-03", "2026-02-04"]

    def test_skips_a_recent_listing_row_without_twelve_month_momentum(self):
        self._seed("ZZWIN3", "2026-02-04")
        conn = None
        try:
            conn = get_connection()
            conn.execute("UPDATE quant_signals SET mom_12m_skip1m = NULL WHERE ticker = 'ZZWIN3'")
            conn.commit()
            df = pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=("2026-02-03",))
        finally:
            if conn:
                conn.close()
        assert "ZZWIN3" not in set(df["ticker"])

    def test_skips_rows_with_missing_features(self):
        conn = None
        try:
            conn = get_connection()
            conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date, close_price) VALUES ('ZZWIN2', '2026-02-04', 10.0)")
            conn.commit()
            df = pd.read_sql_query(INFERENCE_WINDOW_QUERY, conn, params=("2026-02-01",))
        finally:
            if conn:
                conn.close()
        assert "ZZWIN2" not in set(df["ticker"])


class TestExchangeGroups:
    @staticmethod
    def _frame():
        us = [f"U{i}" for i in range(4)]
        uk = [f"L{i}.L" for i in range(2)]
        return pd.DataFrame({
            "ticker": us + uk + us[:1],
            "date": ["2026-01-05"] * 6 + ["2026-01-06"],
        })

    def test_an_exchange_below_the_ticker_minimum_on_a_date_becomes_whole_date(self):
        df = self._frame()
        with patch("ml.ml_features.ML_EXCHANGE_MIN_TICKERS", 3):
            groups = exchange_groups(df)
        assert groups.tolist()[:4] == [groups.iloc[0]] * 4 and groups.iloc[0] != WHOLE_DATE
        assert groups.tolist()[4:] == [WHOLE_DATE] * 3

    def test_an_exchange_at_the_minimum_keeps_its_own_group(self):
        with patch("ml.ml_features.ML_EXCHANGE_MIN_TICKERS", 2):
            groups = exchange_groups(self._frame())
        assert groups.iloc[:6].tolist().count(WHOLE_DATE) == 0
        assert groups.iloc[6] == WHOLE_DATE

    def test_within_exchange_applies_the_function_per_exchange_and_per_whole_date(self):
        values = pd.Series([1.0, 3.0, 10.0, 30.0, 5.0, 7.0])
        dates = pd.Series(["d"] * 6)
        groups = pd.Series(["A", "A", "B", "B", WHOLE_DATE, WHOLE_DATE])
        result = within_exchange(values, dates, groups, "mean")
        assert result.tolist() == pytest.approx([2.0, 2.0, 20.0, 20.0, 56.0 / 6, 56.0 / 6])
