import tempfile
from contextlib import contextmanager
from datetime import date, datetime
import numpy as np
import pandas as pd
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
from macro import regime_engine
from db import database, schema as db_schema
from macro.regime_engine import (
    calculate_market_regime,
    crash_veto_inputs,
    calculate_systemic_macro_threat,
    classify_regime,
    credit_stress,
    recompute_macro_regime_labels,
    classify_macro_regime,
    _build_if_features,
    _hmm_close_problem,
    run_price_regime_hmm,
    run_market_stress_if,
    _IF_FEATURE_COLS,
)
from constants import REGIME_EXTREME_VOL, REGIME_RAISED_VOL
from data_sources import gate as gate_module
from data_sources import lsedata, provenance
from data_sources.gate import ProviderGate
from data_sources.types import Dataset
from db import data_source_stores
from tests.data_sources.test_lsedata import KEY, LIMITS, FakeVendor, http_error

pytestmark = [pytest.mark.regime, pytest.mark.restore_tables("macro_indicators", "macro_publication_dates", "macro_regimes", "market_regimes", "price_hmm_states", "market_stress_states", "system_notifications", "data_migrations", "bond_yields", "data_provenance", "data_source_call_stats", "data_source_call_log", "data_source_state", "alert_state")]


def _make_spy_vix_ftse(spy_daily_std, ftse_daily_std=None, n=252):
    """Build synthetic SPY, VIX, FTSE DataFrames with controllable vol."""
    if ftse_daily_std is None:
        ftse_daily_std = spy_daily_std
    np.random.seed(0)
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    spy_prices = 100 * np.cumprod(1 + np.random.normal(0, spy_daily_std, n))
    ftse_prices = 7000 * np.cumprod(1 + np.random.normal(0, ftse_daily_std, n))
    spy_df = pd.DataFrame({"Close": spy_prices}, index=dates)
    ftse_df = pd.DataFrame({"Close": ftse_prices}, index=dates)
    vix_df = pd.DataFrame({"Close": np.full(n, 15.0)}, index=dates)
    return spy_df, vix_df, ftse_df


def _make_tnx_df(curr_tnx, past_tnx, n=10):
    """TNX series where iloc[-1]=curr and the date-lookback value = past."""
    dates = pd.date_range("2025-06-02", periods=n, freq="B")
    prices = [past_tnx] * n
    prices[-1] = curr_tnx
    return pd.DataFrame({"Close": prices}, index=dates)


def _ft_gilt(value):
    """Patch the FT gilt scrape so no test reaches the network; value is the live yield or None."""
    return patch("macro.regime_engine.GiltDataService", return_value=MagicMock(fetch_live_ft_yield=MagicMock(return_value=value)))


def _run_macro(curr_tnx, past_tnx):
    """Run calculate_systemic_macro_threat with controlled TNX and no live gilt reading."""
    tnx_df = _make_tnx_df(curr_tnx, past_tnx)
    n = len(tnx_df)
    dates = tnx_df.index
    flat = pd.DataFrame({"Close": [3.5] * n}, index=dates)
    mock_dfs = {"^TYX": flat, "^TNX": tnx_df, "DX-Y.NYB": flat, "GBPUSD=X": flat}

    with (
        patch("macro.regime_engine.yahoo_engine.get_price_history", return_value=mock_dfs),
        patch("macro.regime_engine.HISTORICAL_DIR", new=Path(tempfile.mkdtemp())),
        _ft_gilt(None),
    ):
        calculate_systemic_macro_threat()

    conn = database.get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM macro_regimes ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _newest_regime_row():
    conn = database.get_connection()
    try:
        row = conn.execute("SELECT * FROM market_regimes ORDER BY date DESC LIMIT 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


class TestCalculateMarketRegime:

    def setup_method(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM market_regimes")
            conn.commit()
        finally:
            conn.close()

    def test_high_vol_produces_crash_regime(self):
        spy_df, vix_df, ftse_df = _make_spy_vix_ftse(spy_daily_std=0.03)
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df, "^VIX": vix_df, "^FTSE": ftse_df}), \
             patch("macro.regime_engine.run_price_regime_hmm", return_value={}), \
             patch("macro.regime_engine.run_market_stress_if", return_value={}):
            calculate_market_regime()
        row = _newest_regime_row()
        assert row is not None
        assert row["us_regime_label"] == "Extreme"
        assert row["spy_volatility"] >= REGIME_EXTREME_VOL

    def test_low_vol_produces_normal_regime(self):
        spy_df, vix_df, ftse_df = _make_spy_vix_ftse(spy_daily_std=0.004)
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df, "^VIX": vix_df, "^FTSE": ftse_df}), \
             patch("macro.regime_engine.run_price_regime_hmm", return_value={}), \
             patch("macro.regime_engine.run_market_stress_if", return_value={}):
            calculate_market_regime()
        row = _newest_regime_row()
        assert row is not None
        assert row["us_regime_label"] == "Normal"
        assert row["spy_volatility"] < REGIME_RAISED_VOL

    def test_row_has_all_expected_keys(self):
        spy_df, vix_df, ftse_df = _make_spy_vix_ftse(spy_daily_std=0.01)
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df, "^VIX": vix_df, "^FTSE": ftse_df}), \
             patch("macro.regime_engine.run_market_stress_if", return_value={}):
            calculate_market_regime()
        row = _newest_regime_row()
        assert row is not None
        for key in ("date", "vix_close", "spy_volatility", "us_turbulence",
                    "us_regime_label", "ftse_volatility", "uk_turbulence", "uk_regime_label"):
            assert key in row

    def test_missing_tickers_does_not_raise(self):
        with patch("macro.regime_engine.yahoo_engine.get_price_history", return_value={}):
            calculate_market_regime()  # must not raise

    def test_empty_dataframes_returns_early(self):
        empty = pd.DataFrame()
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": empty, "^VIX": empty, "^FTSE": empty}):
            calculate_market_regime()  # must not raise


class TestCalculateMarketRegimeRerun:

    def test_rerun_keeps_hmm_and_stress_columns_on_the_same_date(self):
        spy_df, vix_df, ftse_df = _make_spy_vix_ftse(spy_daily_std=0.01)
        dfs = {"SPY": spy_df, "^VIX": vix_df, "^FTSE": ftse_df}
        latest = spy_df.index[-1].strftime("%Y-%m-%d")
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM market_regimes WHERE date = ?", (latest,))
            conn.execute(
                "INSERT INTO market_regimes (date, price_hmm_label, market_stress_score) VALUES (?, 'Bull', 0.42)",
                (latest,),
            )
            conn.commit()
        finally:
            conn.close()
        with patch("macro.regime_engine.yahoo_engine.get_price_history", return_value=dfs), \
             patch("macro.regime_engine.run_price_regime_hmm", return_value={}), \
             patch("macro.regime_engine.run_market_stress_if", return_value={}):
            calculate_market_regime()
        conn = database.get_connection()
        try:
            row = conn.execute("SELECT * FROM market_regimes WHERE date = ?", (latest,)).fetchone()
        finally:
            conn.close()
        assert row["vix_close"] == 15.0
        assert row["us_regime_label"] is not None
        assert (row["price_hmm_label"], row["market_stress_score"]) == ("Bull", 0.42)


_TODAY = date(2026, 4, 9)
_AT_LIMIT, _PAST_LIMIT = "2026-04-01", "2026-03-31"
_NO_INPUTS = {"price_hmm_label": None, "price_hmm_mean_return": None, "market_stress_score": None}


def _regime_row(day, **columns):
    conn = database.get_connection()
    try:
        conn.execute(
            f"INSERT INTO market_regimes (date, {', '.join(columns)}) VALUES (?, {', '.join('?' * len(columns))})",
            (day, *columns.values()),
        )
        conn.commit()
    finally:
        conn.close()


def _hmm_row(day, label="Bull", mean_return=0.04, state=0):
    _regime_row(day, price_hmm_state=state, price_hmm_label=label, price_hmm_mean_return=mean_return)


class TestCrashVetoInputs:

    @pytest.fixture(autouse=True)
    def _empty_table_on_a_fixed_day(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM market_regimes")
            conn.commit()
        finally:
            conn.close()
        with patch("time_engine.now_local", return_value=datetime.combine(_TODAY, datetime.min.time())):
            yield

    def test_an_empty_table_gives_no_inputs(self):
        assert crash_veto_inputs() == _NO_INPUTS

    def test_a_newest_row_with_only_stress_keeps_the_regime_of_an_earlier_row(self):
        _hmm_row("2026-04-08", label="Chop", mean_return=0.01, state=1)
        _regime_row("2026-04-09", market_stress_score=0.3)
        assert crash_veto_inputs() == {"price_hmm_label": "Chop", "price_hmm_mean_return": 0.01, "market_stress_score": 0.3}

    def test_a_newest_row_with_only_the_regime_keeps_the_stress_of_an_earlier_row(self):
        _regime_row("2026-04-08", market_stress_score=0.9)
        _hmm_row("2026-04-09")
        assert crash_veto_inputs() == {"price_hmm_label": "Bull", "price_hmm_mean_return": 0.04, "market_stress_score": 0.9}

    def test_a_newest_row_with_only_the_volatility_labels_hides_neither_part(self):
        _regime_row("2026-04-08", price_hmm_state=0, price_hmm_label="Bull", price_hmm_mean_return=0.04, market_stress_score=0.2)
        _regime_row("2026-04-09", us_regime_label="Extreme")
        assert crash_veto_inputs() == {"price_hmm_label": "Bull", "price_hmm_mean_return": 0.04, "market_stress_score": 0.2}

    @pytest.mark.parametrize("day, current", [(_AT_LIMIT, True), (_PAST_LIMIT, False)])
    def test_the_regime_counts_for_five_sessions_across_a_weekend_and_a_holiday(self, day, current):
        _hmm_row(day)
        _regime_row("2026-04-09", market_stress_score=0.3)
        assert crash_veto_inputs() == {
            "price_hmm_label": "Bull" if current else None, "price_hmm_mean_return": 0.04 if current else None, "market_stress_score": 0.3,
        }

    @pytest.mark.parametrize("day, current", [(_AT_LIMIT, True), (_PAST_LIMIT, False)])
    def test_the_stress_score_counts_for_five_sessions_across_a_weekend_and_a_holiday(self, day, current):
        _regime_row(day, market_stress_score=0.9)
        _hmm_row("2026-04-09")
        assert crash_veto_inputs() == {"price_hmm_label": "Bull", "price_hmm_mean_return": 0.04, "market_stress_score": 0.9 if current else None}

    def test_a_failing_second_read_gives_no_inputs(self):
        _regime_row("2026-04-09", price_hmm_state=0, price_hmm_label="Bull", price_hmm_mean_return=0.04, market_stress_score=0.3)
        real = database.get_connection()
        queries = []

        def execute(sql, *args):
            queries.append(sql)
            if len(queries) == 2:
                raise RuntimeError("read failed")
            return real.execute(sql, *args)

        proxy = MagicMock(execute=execute, close=MagicMock(side_effect=real.close))
        with patch("macro.regime_engine.get_connection", return_value=proxy):
            assert crash_veto_inputs() == _NO_INPUTS
        assert len(queries) == 2
        proxy.close.assert_called_once()


class TestMacroThreatVelocityRules:

    def test_high_velocity_us_red(self):
        # 35 bps velocity >= 30 threshold (margin avoids float rounding edge)
        row = _run_macro(curr_tnx=4.60, past_tnx=4.25)
        assert row["us_threat_level"] == "RED"

    def test_high_absolute_level_us_red(self):
        # 4.8% >= 4.75 threshold, minimal velocity
        row = _run_macro(curr_tnx=4.80, past_tnx=4.79)
        assert row["us_threat_level"] == "RED"

    def test_medium_velocity_us_yellow(self):
        # 18 bps velocity >= 15 threshold (margin avoids float rounding edge)
        row = _run_macro(curr_tnx=4.00, past_tnx=3.82)
        assert row["us_threat_level"] == "YELLOW"

    def test_medium_absolute_level_us_yellow(self):
        # level >= 4.25, minimal velocity
        row = _run_macro(curr_tnx=4.30, past_tnx=4.29)
        assert row["us_threat_level"] == "YELLOW"

    def test_low_velocity_low_level_us_green(self):
        row = _run_macro(curr_tnx=3.50, past_tnx=3.48)
        assert row["us_threat_level"] == "GREEN"

    def test_db_row_has_expected_keys(self):
        row = _run_macro(curr_tnx=3.50, past_tnx=3.48)
        assert row is not None
        for key in ("date", "tnx_close", "us_threat_level", "uk_threat_level", "us_yield_velocity"):
            assert key in row

    def test_velocity_stored_in_basis_points(self):
        # 20 bps velocity
        row = _run_macro(curr_tnx=4.20, past_tnx=4.00)
        assert row is not None
        assert abs(row["us_yield_velocity"] - 20.0) < 0.5


class TestMacroThreatFailedFetches:
    """A failed fetch is stored as NULL, never as 0.0 or as a substitute taken from another series."""

    _EMPTY = pd.DataFrame()

    def _run(self, empty=(), live_gilt=None, gilt_history=(), tnx=(4.30, 4.29), tnx_df=None, boe_file=None):
        tnx_df = _make_tnx_df(*tnx) if tnx_df is None else tnx_df
        flat = pd.DataFrame({"Close": [3.5] * len(tnx_df)}, index=tnx_df.index)
        dfs = {"^TYX": flat, "^TNX": tnx_df, "DX-Y.NYB": flat, "GBPUSD=X": flat}
        for ticker in empty:
            dfs[ticker] = self._EMPTY
        history_dir = Path(tempfile.mkdtemp())
        if boe_file is not None:
            boe_file.to_parquet(history_dir / "UK_GILT_BASELINE.parquet")
        conn = database.get_connection()
        try:
            for date, close in gilt_history:
                conn.execute("INSERT OR REPLACE INTO macro_regimes (date, tnx_close, uk_gilt_close) VALUES (?, 4.0, ?)", (date, close))
            conn.commit()
        finally:
            conn.close()
        with (
            patch("macro.regime_engine.yahoo_engine.get_price_history", return_value=dfs),
            patch("macro.regime_engine.HISTORICAL_DIR", new=history_dir),
            _ft_gilt(live_gilt),
        ):
            calculate_systemic_macro_threat()
        return self._row(tnx_df.index[-1].strftime("%Y-%m-%d"))

    @staticmethod
    def _row(date):
        conn = database.get_connection()
        try:
            row = conn.execute("SELECT * FROM macro_regimes WHERE date=?", (date,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def test_failed_dollar_sterling_and_30y_fetches_are_null(self, isolated_regime_tables):
        row = self._run(empty=("^TYX", "DX-Y.NYB", "GBPUSD=X"))
        assert row["tyx_close"] is None
        assert row["dxy_close"] is None
        assert row["gbpusd_close"] is None
        assert row["tnx_close"] == 4.3 and row["us_threat_level"] == "YELLOW"

    def test_a_weekend_bar_with_no_close_is_not_the_latest_reading(self, isolated_regime_tables):
        tnx_df = _make_tnx_df(4.60, 4.20)
        weekend = pd.DataFrame({"Close": [float("nan")]}, index=[tnx_df.index[-1] + pd.Timedelta(days=1)])
        padded = pd.concat([tnx_df, weekend])
        flat = pd.DataFrame({"Close": [3.5] * len(padded)}, index=padded.index)
        flat.iloc[-1] = float("nan")
        dfs = {"^TYX": flat, "^TNX": padded, "DX-Y.NYB": flat, "GBPUSD=X": flat}
        with (
            patch("macro.regime_engine.yahoo_engine.get_price_history", return_value=dfs),
            patch("macro.regime_engine.HISTORICAL_DIR", new=Path(tempfile.mkdtemp())),
            _ft_gilt(None),
        ):
            calculate_systemic_macro_threat()
        assert self._row(weekend.index[0].strftime("%Y-%m-%d")) is None
        row = self._row(tnx_df.index[-1].strftime("%Y-%m-%d"))
        assert row["tnx_close"] == 4.6 and row["us_threat_level"] == "RED"
        assert (row["tyx_close"], row["dxy_close"], row["gbpusd_close"]) == (3.5, 3.5, 3.5)

    def test_successful_fetches_are_stored(self, isolated_regime_tables):
        row = self._run()
        assert (row["tyx_close"], row["dxy_close"], row["gbpusd_close"]) == (3.5, 3.5, 3.5)

    def test_unreadable_ft_yield_leaves_the_uk_side_null_and_the_us_side_computed(self, isolated_regime_tables):
        row = self._run(gilt_history=[("2025-06-09", 4.0)])
        assert row["uk_gilt_close"] is None
        assert row["uk_yield_velocity"] is None
        assert row["uk_threat_level"] is None
        assert row["us_threat_level"] == "YELLOW"

    def test_ft_yield_with_an_ft_reading_four_days_back_is_scored(self, isolated_regime_tables):
        row = self._run(live_gilt=4.6, gilt_history=[("2025-06-09", 4.0)])
        assert row["uk_gilt_close"] == 4.6
        assert row["uk_threat_level"] == "RED"
        assert abs(row["uk_yield_velocity"] - 60.0) < 0.5

    def test_velocity_compares_the_ft_yield_with_the_stored_ft_yield_and_never_reads_the_boe_baseline_file(self, isolated_regime_tables):
        boe = pd.DataFrame({"Close": [3.0] * 10}, index=pd.date_range("2025-06-02", periods=10, freq="B"))
        row = self._run(live_gilt=4.05, gilt_history=[("2025-06-09", 4.0)], boe_file=boe)
        assert row["uk_gilt_close"] == 4.05
        assert abs(row["uk_yield_velocity"] - 5.0) < 0.5
        assert row["uk_threat_level"] == "GREEN"

    def test_newest_reading_at_least_four_days_back_is_the_reference(self, isolated_regime_tables):
        row = self._run(live_gilt=4.3, gilt_history=[("2025-06-04", 3.0), ("2025-06-09", 4.2), ("2025-06-10", 9.0)])
        assert abs(row["uk_yield_velocity"] - 10.0) < 0.5

    def test_null_gilt_rows_are_skipped_when_looking_back(self, isolated_regime_tables):
        conn = database.get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO macro_regimes (date, tnx_close, uk_gilt_close) VALUES ('2025-06-09', 4.0, NULL)")
            conn.commit()
        finally:
            conn.close()
        row = self._run(live_gilt=4.3, gilt_history=[("2025-06-06", 4.2)])
        assert abs(row["uk_yield_velocity"] - 10.0) < 0.5

    def test_reading_inside_the_four_day_window_is_not_a_reference(self, isolated_regime_tables):
        row = self._run(live_gilt=4.6, gilt_history=[("2025-06-10", 4.0), ("2025-06-12", 4.0)])
        assert row["uk_gilt_close"] == 4.6
        assert row["uk_yield_velocity"] is None and row["uk_threat_level"] is None

    def test_reading_older_than_ten_days_is_not_a_reference(self, isolated_regime_tables):
        row = self._run(live_gilt=4.6, gilt_history=[("2025-06-02", 4.0)])
        assert row["uk_gilt_close"] == 4.6
        assert row["uk_yield_velocity"] is None and row["uk_threat_level"] is None

    def test_ft_yield_without_a_prior_reading_stores_the_level_and_leaves_velocity_and_threat_null(self, isolated_regime_tables):
        row = self._run(live_gilt=5.2)
        assert row["uk_gilt_close"] == 5.2
        assert row["uk_yield_velocity"] is None and row["uk_threat_level"] is None
        assert row["us_threat_level"] == "YELLOW"

    @staticmethod
    def _tnx_without_a_value_four_days_back():
        return pd.DataFrame({"Close": [4.0, 4.1, 4.2, 4.9]}, index=pd.date_range("2025-06-02", periods=4, freq="D"))

    def test_tnx_without_a_value_four_days_back_leaves_the_us_velocity_and_level_null(self, isolated_regime_tables):
        row = self._run(tnx_df=self._tnx_without_a_value_four_days_back())
        assert row["us_yield_velocity"] is None and row["us_threat_level"] is None
        assert row["tnx_close"] == 4.9
        assert (row["tyx_close"], row["dxy_close"], row["gbpusd_close"]) == (3.5, 3.5, 3.5)

    def test_tnx_without_a_value_four_days_back_still_scores_the_uk_side(self, isolated_regime_tables):
        row = self._run(tnx_df=self._tnx_without_a_value_four_days_back(), live_gilt=4.6, gilt_history=[("2025-05-30", 4.0)])
        assert row["us_threat_level"] is None
        assert row["uk_threat_level"] == "RED"

    def test_us_rerun_without_history_keeps_the_values_an_earlier_run_stored(self, isolated_regime_tables):
        full_history = pd.DataFrame({"Close": [4.0] * 9 + [4.9]}, index=pd.date_range("2025-05-26", periods=10, freq="D"))
        good = self._run(tnx_df=full_history)
        rerun = self._run(tnx_df=full_history.iloc[-4:])
        assert good["us_threat_level"] == "RED" and rerun["us_threat_level"] == "RED"
        assert rerun["us_yield_velocity"] == good["us_yield_velocity"] is not None

    def test_failed_rerun_keeps_the_good_values_stored_for_the_same_date(self, isolated_regime_tables):
        good = self._run(live_gilt=4.6, gilt_history=[("2025-06-09", 4.0)])
        rerun = self._run(empty=("^TYX", "DX-Y.NYB", "GBPUSD=X"))
        for column in ("tyx_close", "dxy_close", "gbpusd_close", "uk_gilt_close", "uk_yield_velocity", "uk_threat_level"):
            assert rerun[column] == good[column] and rerun[column] is not None

    def test_successful_rerun_replaces_the_stored_values(self, isolated_regime_tables):
        self._run(live_gilt=4.6, gilt_history=[("2025-06-09", 4.0)])
        rerun = self._run(live_gilt=4.0, gilt_history=[("2025-06-09", 4.0)])
        assert rerun["uk_gilt_close"] == 4.0 and rerun["uk_threat_level"] == "GREEN"


class TestMacroThreatLseDataStandIn:
    """^TNX or the FT gilt yield missing: LSE Data's stored closes stand in and data_provenance names them. Closes are dated by the real clock (the readers use it), always yesterday and earlier."""

    _EMPTY = pd.DataFrame()
    _run = TestMacroThreatFailedFetches._run
    _row = staticmethod(TestMacroThreatFailedFetches._row)

    @pytest.fixture(autouse=True)
    def lsedata_on(self, monkeypatch, isolated_regime_tables):
        monkeypatch.setattr(lsedata, "GATE", ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False))
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LIMITS)}})
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM bond_yields")
            conn.commit()
        finally:
            conn.close()
        yield
        gate_module.flush()

    @staticmethod
    def vendor(monkeypatch, *responses):
        fake = FakeVendor(*responses)
        monkeypatch.setattr(lsedata, "fetch_body", fake)
        return fake

    @staticmethod
    def days(count):
        today = pd.Timestamp.now(tz="UTC").normalize().tz_localize(None)
        return [(today - pd.Timedelta(days=n)).strftime("%Y-%m-%d") for n in range(count, 0, -1)]

    def closes_csv(self, last, base=4.0):
        days = self.days(8)
        return '"date","close"\n' + "".join('"%s",%s\n' % (d, last if d == days[-1] else base) for d in days)

    def test_an_empty_tnx_is_replaced_by_lsedata_closes_and_the_provenance_says_so(self, monkeypatch):
        self.vendor(monkeypatch, self.closes_csv(4.6), http_error(500))
        self._run(empty=("^TNX",))
        day = self.days(1)[0]
        row = self._row(day)
        assert row["tnx_close"] == 4.6 and row["us_threat_level"] == "RED" and row["uk_gilt_close"] is None
        assert provenance.non_yahoo(Dataset.MACRO_REGIME, day) == {"tnx_close": "lsedata"}

    def test_a_missing_ft_gilt_yield_uses_the_stored_lsedata_close(self, monkeypatch):
        self.vendor(monkeypatch, http_error(500))
        data_source_stores.save_bond_yields("UK10Y", "lsedata", "2030-01-01 00:00:00", [(self.days(1)[0], 4.33)])
        row = self._run()
        assert row["uk_gilt_close"] == 4.33 and row["tnx_close"] == 4.3
        assert provenance.non_yahoo(Dataset.MACRO_REGIME, row["date"]) == {"uk_gilt_close": "lsedata"}

    def test_both_sources_failing_keeps_the_previous_behaviour(self, monkeypatch):
        self.vendor(monkeypatch, http_error(500), http_error(500))
        self._run(empty=("^TNX",))
        conn = database.get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM macro_regimes").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM data_provenance WHERE dataset = 'macro_regime'").fetchone()[0] == 0
        finally:
            conn.close()
        self.vendor(monkeypatch, http_error(500))
        row = self._run()
        assert row["uk_gilt_close"] is None and row["uk_threat_level"] is None and row["us_threat_level"] == "YELLOW"

    def test_a_normal_run_writes_no_provenance_row(self, monkeypatch):
        fake = self.vendor(monkeypatch)
        row = self._run(live_gilt=4.5)
        assert row["uk_gilt_close"] == 4.5 and fake.calls == []
        assert provenance.non_yahoo(Dataset.MACRO_REGIME, row["date"]) == {}


class TestClassifyRegime:
    """classify_regime(curve, cpi, spread, real_yield, in_credit_stress): fixed rules, first match wins."""

    @pytest.mark.parametrize("curve, cpi, spread, real_yield, stress, expected", [
        (0.50, 2.5, 3.0, 1.2, False, "Neutral"),
        (0.50, 4.5, 5.5, 0.5, False, "Stagflation"),
        (0.50, 4.1, 3.0, -0.3, False, "Stagflation"),
        (0.50, 4.5, 3.5, 1.0, False, "Neutral"),
        (0.50, 4.0, 7.0, -1.0, False, "Neutral"),
        (0.50, 4.5, 5.0, 0.0, False, "Neutral"),
        (0.10, 4.5, 7.0, -1.0, True, "Stagflation"),
        (0.10, 3.5, 7.0, 1.0, True, "Credit Stress"),
        (0.10, 3.5, 4.2, 1.1, False, "Late Cycle"),
        (0.20, 3.2, 4.0, 1.0, False, "Late Cycle"),
        (-0.80, 3.2, 4.0, 1.0, False, "Late Cycle"),
        (0.21, 3.2, 4.0, 1.0, False, "Neutral"),
        (0.10, 3.0, 4.0, 1.0, False, "Neutral"),
        (-0.30, 2.0, 6.5, 1.0, True, "Credit Stress"),
    ])
    def test_each_rule_and_its_limits(self, curve, cpi, spread, real_yield, stress, expected):
        assert classify_regime(curve, cpi, spread, real_yield, stress) == expected

    @pytest.mark.parametrize("curve, cpi, spread, real_yield, stress, expected", [
        (0.50, 5.0, None, -0.5, None, "Stagflation"),
        (0.50, 5.0, 5.5, None, False, "Stagflation"),
        (0.50, 5.0, 4.0, None, False, "Not enough data"),
        (0.50, None, 7.0, 1.0, True, "Not enough data"),
        (0.50, None, 4.0, 1.0, False, "Neutral"),
        (0.10, None, 4.0, 1.0, False, "Not enough data"),
        (None, 2.5, 7.0, 1.0, True, "Credit Stress"),
        (None, 2.5, 4.0, 1.0, False, "Neutral"),
        (None, 3.5, 4.0, 1.0, False, "Not enough data"),
        (0.50, 2.5, None, 1.0, None, "Not enough data"),
        (0.50, 2.5, 4.0, None, False, "Neutral"),
        (None, None, None, None, None, "Not enough data"),
    ])
    def test_a_missing_input_matters_only_where_it_could_change_the_result(self, curve, cpi, spread, real_yield, stress, expected):
        assert classify_regime(curve, cpi, spread, real_yield, stress) == expected


@pytest.mark.parametrize("spreads, expected", [
    ([], None),
    ([6.01], True),
    ([6.0], False),
    ([5.5], False),
    ([4.9, 7.0], False),
    ([5.5, 6.1], True),
    ([5.0, 6.1], True),
    ([6.0, 5.0, 6.1], True),
    ([5.5, 4.9, 7.0], False),
])
def test_credit_stress_starts_above_six_and_ends_below_five(spreads, expected):
    """Newest first."""
    assert credit_stress(spreads) is expected


def _indicators(*rows):
    """Replace macro_indicators with (date, {column: value}) rows."""
    conn = database.get_connection()
    try:
        conn.execute("DELETE FROM macro_indicators")
        for date, values in rows:
            columns = ["date", *values]
            conn.execute(
                f"INSERT INTO macro_indicators ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                [date, *values.values()],
            )
        conn.commit()
    finally:
        conn.close()


class TestRecomputeMacroRegimeLabels:
    def _relabel(self, *dates):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM macro_regimes")
            conn.executemany("INSERT INTO macro_regimes (date, regime_label) VALUES (?, ?)", dates)
            conn.commit()
            count = recompute_macro_regime_labels(conn.cursor())
            conn.commit()
            return count, dict(conn.execute("SELECT date, regime_label FROM macro_regimes").fetchall())
        finally:
            conn.close()

    def test_each_row_uses_only_what_was_known_on_its_date_and_unlabelled_rows_stay_unlabelled(self):
        base = {"us_yield_curve": 0.5, "us_cpi_inflation": 2.5, "us_real_yield_10y": 1.0}
        _indicators(
            ("2099-01-01", {**base, "us_high_yield_spread": 4.0}),
            ("2099-02-01", {**base, "us_high_yield_spread": 6.5}),
            ("2099-03-01", {**base, "us_high_yield_spread": 5.5}),
            ("2099-04-01", {**base, "us_high_yield_spread": 4.5}),
        )
        count, labels = self._relabel(
            ("2099-01-02", "Risk-On"), ("2099-02-02", "Contraction"), ("2099-03-02", "Recovery"),
            ("2099-04-02", "Risk-On"), ("2099-05-02", "Risk-On"), ("2099-03-03", None),
        )
        assert count == 5
        assert labels == {
            "2099-01-02": "Neutral", "2099-02-02": "Credit Stress", "2099-03-02": "Credit Stress",
            "2099-04-02": "Neutral", "2099-05-02": "Not enough data", "2099-03-03": None,
        }

    def test_a_stale_spread_is_missing_even_when_older_rows_show_stress(self):
        _indicators(
            ("2099-01-01", {"us_high_yield_spread": 8.0}),
            ("2099-02-01", {"us_yield_curve": 0.5, "us_cpi_inflation": 2.5, "us_real_yield_10y": 1.0}),
        )
        assert self._relabel(("2099-02-02", "Risk-On"))[1] == {"2099-02-02": "Not enough data"}


class TestClassifyMacroRegime:
    """Integration tests for classify_macro_regime() — verifies DB round-trip.

    Uses a far-future sentinel date '2099-06-01' so it is always the most-recent
    row in both macro_indicators and macro_regimes, regardless of what other tests
    have inserted.
    """

    _DATE = "2099-06-01"

    def _seed(self, us_yield_curve, us_cpi=2.5, us_hy_spread=3.0, us_real_yield=1.2):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM macro_indicators WHERE date=?", (self._DATE,))
            conn.execute(
                "INSERT INTO macro_indicators "
                "(date, us_yield_curve, us_cpi_inflation, us_high_yield_spread, us_real_yield_10y) "
                "VALUES (?, ?, ?, ?, ?)",
                (self._DATE, us_yield_curve, us_cpi, us_hy_spread, us_real_yield),
            )
            conn.execute("DELETE FROM macro_regimes WHERE date=?", (self._DATE,))
            conn.execute(
                "INSERT INTO macro_regimes (date, tnx_close, us_threat_level, uk_threat_level) "
                "VALUES (?, 4.2, 'GREEN', 'GREEN')",
                (self._DATE,),
            )
            conn.commit()
        finally:
            conn.close()

    def _read_result(self):
        conn = database.get_connection()
        try:
            row = conn.execute(
                "SELECT regime_label, yield_curve_inverted, days_inverted "
                "FROM macro_regimes WHERE date=?",
                (self._DATE,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def test_writes_regime_label_to_db(self):
        self._seed(us_yield_curve=0.50)
        classify_macro_regime()
        result = self._read_result()
        assert result is not None
        assert result["regime_label"] == "Neutral"

    def test_inverted_curve_sets_flag(self):
        self._seed(us_yield_curve=-0.15)
        classify_macro_regime()
        result = self._read_result()
        assert result is not None
        assert result["yield_curve_inverted"] == 1

    def test_positive_curve_clears_flag(self):
        self._seed(us_yield_curve=0.40)
        classify_macro_regime()
        result = self._read_result()
        assert result is not None
        assert result["yield_curve_inverted"] == 0

    def test_a_spread_between_the_two_lines_keeps_credit_stress_from_an_earlier_row(self):
        self._seed(us_yield_curve=0.60, us_cpi=2.0, us_hy_spread=5.5)
        conn = database.get_connection()
        try:
            conn.execute("INSERT INTO macro_indicators (date, us_high_yield_spread) VALUES ('2099-05-01', 6.4)")
            conn.commit()
        finally:
            conn.close()
        classify_macro_regime()
        assert self._read_result()["regime_label"] == "Credit Stress"

    def test_no_macro_indicators_does_not_raise(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM macro_indicators")
            conn.commit()
        finally:
            conn.close()
        self._seed(us_yield_curve=0.50)
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM macro_indicators")
            conn.commit()
        finally:
            conn.close()
        classify_macro_regime()
        assert self._read_result()["regime_label"] == "Not enough data"

    def _freeze(self, column, days_earlier):
        """The row keeps repeating the figure; the series last published `days_earlier` before it."""
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM macro_publication_dates WHERE indicator = ?", (column,))
            conn.execute("INSERT INTO macro_publication_dates (indicator, published_on) VALUES (?, date(?, ?))",
                         (column, self._DATE, f"-{days_earlier} days"))
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("column, age, seed, expected", [
        ("us_high_yield_spread", 15, {"us_yield_curve": 0.5}, "Not enough data"),
        ("us_high_yield_spread", 14, {"us_yield_curve": 0.5}, "Neutral"),
        ("us_cpi_inflation", 76, {"us_yield_curve": 0.1, "us_cpi": 3.5}, "Not enough data"),
        ("us_cpi_inflation", 75, {"us_yield_curve": 0.1, "us_cpi": 3.5}, "Late Cycle"),
        ("us_high_yield_spread", 15, {"us_yield_curve": 0.5, "us_cpi": 4.5, "us_real_yield": -0.5}, "Stagflation"),
    ])
    def test_a_frozen_input_blocks_the_label_only_where_it_decides(self, column, age, seed, expected):
        self._seed(**seed)
        self._freeze(column, age)
        classify_macro_regime()
        assert self._read_result()["regime_label"] == expected

    def test_a_frozen_curve_leaves_the_inversion_fields_empty(self):
        self._seed(us_yield_curve=-0.15)
        self._freeze("us_yield_curve", 15)
        classify_macro_regime()
        result = self._read_result()
        assert result["yield_curve_inverted"] is None and result["days_inverted"] is None


def _make_if_raw(n=60):
    """Build a minimal merged raw-price DataFrame suitable for _build_if_features."""
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    np.random.seed(7)
    return pd.DataFrame({
        "vix_close": np.random.uniform(12, 30, n),
        "hyg_close": np.random.uniform(70, 80, n),
        "tnx_close": np.random.uniform(3.5, 5.0, n),
        "spy_close": 400 * np.cumprod(1 + np.random.normal(0.0003, 0.008, n)),
        "spy_volume": np.random.uniform(50e6, 120e6, n),
    }, index=dates)


def _make_spy_df(n=300):
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    np.random.seed(42)
    prices = 100 * np.cumprod(1 + np.random.normal(0.0003, 0.01, n))
    return pd.DataFrame({"Close": prices}, index=dates)


def _make_if_ticker_dfs(n=300):
    """Build mock Yahoo Finance response for _IF_TICKERS."""
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    np.random.seed(99)
    return {
        "^VIX": pd.DataFrame({"Close": np.random.uniform(12, 30, n)}, index=dates),
        "HYG": pd.DataFrame({"Close": np.random.uniform(70, 80, n)}, index=dates),
        "^TNX": pd.DataFrame({"Close": np.random.uniform(3.5, 5.0, n)}, index=dates),
        "SPY": pd.DataFrame({
            "Close": 400 * np.cumprod(1 + np.random.normal(0.0003, 0.008, n)),
            "Volume": np.random.uniform(50e6, 120e6, n),
        }, index=dates),
    }


class TestBuildIfFeatures:

    def test_output_has_all_feature_cols(self):
        df = _make_if_raw()
        out = _build_if_features(df)
        assert list(out.columns) == _IF_FEATURE_COLS

    def test_vix_level_passthrough(self):
        df = _make_if_raw()
        out = _build_if_features(df)
        pd.testing.assert_series_equal(out["vix_level"], df["vix_close"], check_names=False)

    def test_hyg_return_is_pct_change(self):
        df = _make_if_raw(n=5)
        out = _build_if_features(df)
        expected = df["hyg_close"].pct_change() * 100.0
        pd.testing.assert_series_equal(out["hyg_return"], expected, check_names=False)

    def test_spy_return_is_pct_change(self):
        df = _make_if_raw(n=5)
        out = _build_if_features(df)
        expected = df["spy_close"].pct_change() * 100.0
        pd.testing.assert_series_equal(out["spy_return"], expected, check_names=False)

    def test_tnx_change_is_diff(self):
        df = _make_if_raw(n=5)
        out = _build_if_features(df)
        expected = df["tnx_close"].diff()
        pd.testing.assert_series_equal(out["tnx_change"], expected, check_names=False)

    def test_output_index_matches_input(self):
        df = _make_if_raw(n=40)
        out = _build_if_features(df)
        pd.testing.assert_index_equal(out.index, df.index)


class TestRunPriceRegimeHmm:

    def test_failed_fetch_returns_empty_dict(self):
        with patch("macro.regime_engine.yahoo_engine.get_price_history", return_value={}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=Path(tempfile.mkdtemp()) / "spy_hmm.parquet"):
            result = run_price_regime_hmm()
        assert result == {}

    def test_insufficient_data_returns_empty_dict(self):
        # Only 30 rows — below the 60-row minimum
        spy_df = _make_spy_df(n=30)
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH",
                   new=Path(tempfile.mkdtemp()) / "spy_hmm.parquet"):
            result = run_price_regime_hmm()
        assert result == {}

    def test_success_returns_expected_keys(self):
        spy_df = _make_spy_df(n=300)
        tmp = Path(tempfile.mkdtemp()) / "spy_hmm.parquet"
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=tmp):
            result = run_price_regime_hmm()
        assert set(result.keys()) == {"state", "label", "probability", "previous_state", "previous_label", "date", "mean_return"}

    def test_state_is_valid(self):
        spy_df = _make_spy_df(n=300)
        tmp = Path(tempfile.mkdtemp()) / "spy_hmm.parquet"
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=tmp):
            result = run_price_regime_hmm()
        assert result["state"] in (0, 1, 2)
        assert result["label"] in ("Bull", "Chop", "High Volatility")

    def test_probability_in_unit_interval(self):
        spy_df = _make_spy_df(n=300)
        tmp = Path(tempfile.mkdtemp()) / "spy_hmm.parquet"
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=tmp):
            result = run_price_regime_hmm()
        assert 0.0 <= result["probability"] <= 1.0

    def test_writes_to_price_hmm_states_table(self):
        spy_df = _make_spy_df(n=300)
        tmp = Path(tempfile.mkdtemp()) / "spy_hmm.parquet"
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM price_hmm_states")
            conn.commit()
        finally:
            conn.close()
        with patch("macro.regime_engine.yahoo_engine.get_price_history",
                   return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=tmp):
            run_price_regime_hmm()
        conn = database.get_connection()
        try:
            count = conn.execute("SELECT COUNT(*) FROM price_hmm_states").fetchone()[0]
        finally:
            conn.close()
        assert count > 0


class TestRegimeLabelMigrations:
    def test_stored_crash_hmm_labels_are_renamed(self):
        conn = database.get_connection()
        try:
            conn.execute("INSERT INTO price_hmm_states (date, state, label, probability) VALUES ('2032-01-02', 2, 'Crash', 0.9)")
            conn.execute(
                "INSERT INTO market_regimes (date, us_regime_label, uk_regime_label, price_hmm_state, price_hmm_label, price_hmm_prob) "
                "VALUES ('2032-01-02', 'Crash', 'Volatile', 2, 'Crash', 0.9), ('2032-01-05', 'Normal', NULL, 2, 'Crash', 0.9)"
            )
            conn.commit()
            db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT label FROM price_hmm_states WHERE date = '2032-01-02'").fetchone()[0] == "High Volatility"
            rows = conn.execute("SELECT price_hmm_label, us_regime_label, uk_regime_label FROM market_regimes WHERE date >= '2032-01-02' ORDER BY date").fetchall()
            assert [tuple(r) for r in rows] == [("High Volatility", "Extreme", "Raised"), ("High Volatility", "Normal", None)]
        finally:
            conn.close()


class TestHmmMeanReturnStored:
    def test_today_row_and_state_history_store_the_fitted_mean_return(self):
        spy_df = _make_spy_df(n=300)
        tmp = Path(tempfile.mkdtemp()) / "spy_hmm.parquet"
        with patch("macro.regime_engine.yahoo_engine.get_price_history", return_value={"SPY": spy_df}), \
             patch("macro.regime_engine._HMM_CACHE_PATH", new=tmp):
            result = run_price_regime_hmm()
        assert result["mean_return"] is not None
        conn = database.get_connection()
        try:
            regime = conn.execute(
                "SELECT price_hmm_mean_return, price_hmm_label FROM market_regimes WHERE date = ?", (result["date"],)
            ).fetchone()
            state = conn.execute(
                "SELECT mean_return, label FROM price_hmm_states WHERE date = ?", (result["date"],)
            ).fetchone()
            top = conn.execute("SELECT DISTINCT label FROM price_hmm_states WHERE state = 2").fetchall()
        finally:
            conn.close()
        assert regime["price_hmm_mean_return"] == pytest.approx(result["mean_return"])
        assert state["mean_return"] == pytest.approx(result["mean_return"])
        assert [r["label"] for r in top] in ([], ["High Volatility"])
        assert regime["price_hmm_label"] == state["label"] == result["label"]
        assert result["label"] != "Crash"


def _polluted_spy_cache():
    """The cache found on prod: a synthetic series near 100, a 144-day gap, then real prices near 700."""
    synthetic = pd.DataFrame(
        {"Close": 100 + np.random.default_rng(0).normal(0, 1, 252).cumsum() * 0.2},
        index=pd.date_range("2025-01-01", periods=252, freq="B"),
    )
    real = pd.DataFrame(
        {"Close": 700 + np.random.default_rng(1).normal(0, 2, 130).cumsum() * 0.2},
        index=pd.date_range("2026-05-11", periods=130, freq="B"),
    )
    return pd.concat([synthetic, real])


def _history_by_period(full, tail):
    calls = []

    def fake(tickers, period="2y", interval="1d", force_refresh=False, repair=False):
        calls.append((period, repair))
        frame = full if period == "5y" else tail
        return {} if frame is None else {"SPY": frame}

    return fake, calls


class TestHmmCacheValidation:

    def test_regime_caches_are_not_the_real_historical_files(self):
        assert regime_engine._HMM_CACHE_PATH.parent != config.HISTORICAL_DIR
        assert regime_engine._IF_MODEL_PATH.parent != config.HISTORICAL_DIR

    @pytest.mark.parametrize("frame, expected", [
        (lambda: _make_spy_df(n=300), None),
        (lambda: _make_spy_df(n=100), "100 bars"),
        (lambda: _polluted_spy_cache(), "-day gap between bars"),
        (lambda: _make_spy_df(n=300).assign(Close=lambda d: d.Close.where(d.index != d.index[150], d.Close * 1.5)), "one-day log return"),
        (lambda: _make_spy_df(n=300).assign(Close=lambda d: d.Close.where(d.index != d.index[150], -1.0)), "non-positive"),
        (lambda: _make_spy_df(n=300).iloc[::-1], "out of order"),
    ])
    def test_close_problem(self, frame, expected):
        problem = _hmm_close_problem(frame())
        if expected is None:
            assert problem is None
        else:
            assert expected in problem

    def test_polluted_cache_is_rebuilt_from_a_full_fetch(self):
        full = _make_spy_df(n=400)
        tail = full.iloc[-20:]
        _polluted_spy_cache().to_parquet(regime_engine._HMM_CACHE_PATH, engine="pyarrow")
        fake, calls = _history_by_period(full, tail)
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            result = run_price_regime_hmm()
        assert [c[0] for c in calls] == ["1mo", "5y"]
        assert result["date"] == full.index[-1].strftime("%Y-%m-%d")
        stored = pd.read_parquet(regime_engine._HMM_CACHE_PATH)
        assert len(stored) == 400 and float(stored.Close.max()) < 1000
        assert _hmm_close_problem(stored) is None

    def test_valid_cache_gets_only_the_tail(self):
        full = _make_spy_df(n=400)
        full.iloc[:380].to_parquet(regime_engine._HMM_CACHE_PATH, engine="pyarrow")
        fake, calls = _history_by_period(full, full.iloc[-25:])
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            result = run_price_regime_hmm()
        assert [c[0] for c in calls] == ["1mo"]
        assert result["date"] == full.index[-1].strftime("%Y-%m-%d")
        assert len(pd.read_parquet(regime_engine._HMM_CACHE_PATH)) == 400

    def test_failed_tail_fetch_keeps_a_valid_cache(self):
        full = _make_spy_df(n=300)
        full.to_parquet(regime_engine._HMM_CACHE_PATH, engine="pyarrow")
        fake, calls = _history_by_period(None, None)
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            result = run_price_regime_hmm()
        assert [c[0] for c in calls] == ["1mo"]
        assert result["date"] == full.index[-1].strftime("%Y-%m-%d")

    def test_unreadable_cache_is_rebuilt(self):
        regime_engine._HMM_CACHE_PATH.write_bytes(b"not a parquet file")
        full = _make_spy_df(n=300)
        fake, calls = _history_by_period(full, None)
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            result = run_price_regime_hmm()
        assert [c[0] for c in calls] == ["5y"]
        assert result["date"] == full.index[-1].strftime("%Y-%m-%d")
        assert len(pd.read_parquet(regime_engine._HMM_CACHE_PATH)) == 300

    def test_both_fetches_ask_yahoo_to_repair(self):
        full = _make_spy_df(n=400)
        _polluted_spy_cache().to_parquet(regime_engine._HMM_CACHE_PATH, engine="pyarrow")
        fake, calls = _history_by_period(full, full.iloc[-20:])
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            run_price_regime_hmm()
        assert calls == [("1mo", True), ("5y", True)]

    def test_invalid_full_fetch_stores_nothing(self):
        full = _make_spy_df(n=300)
        full.iloc[150:, 0] *= 1.6
        fake, _ = _history_by_period(full, None)
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake):
            result = run_price_regime_hmm()
        assert result == {}
        assert not regime_engine._HMM_CACHE_PATH.exists()

    def test_degenerate_fit_is_not_stored(self):
        full = _make_spy_df(n=300)
        fake, _ = _history_by_period(full, None)
        model = MagicMock()
        model.means_ = np.array([[0.0, 1.0], [0.0, 2.0], [0.0, 3.0]])
        states = np.zeros(299, dtype=int)
        states[-1] = 2
        model.predict.return_value = states
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM price_hmm_states")
            conn.commit()
        finally:
            conn.close()
        with patch("macro.regime_engine.yahoo_engine.get_price_history", side_effect=fake), \
             patch("hmmlearn.hmm.GaussianHMM", return_value=model):
            result = run_price_regime_hmm()
        assert result == {}
        conn = database.get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM price_hmm_states").fetchone()[0] == 0
        finally:
            conn.close()


class TestHmmHistoryMigration:

    def test_clears_the_stored_hmm_history_once(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = 'price_hmm_history_clean_input'")
            conn.execute("INSERT INTO price_hmm_states (date, state, label, probability) VALUES ('2031-01-02', 1, 'Chop', 1.0)")
            conn.execute(
                "INSERT INTO market_regimes (date, vix_close, us_regime_label, price_hmm_state, price_hmm_label, price_hmm_prob, market_stress_score) "
                "VALUES ('2031-01-02', 21.5, 'Raised', 0, 'Bull', 1.0, 0.4)"
            )
            conn.commit()
            db_schema.migrate_db(conn, conn.cursor())
            row = conn.execute("SELECT * FROM market_regimes WHERE date = '2031-01-02'").fetchone()
            assert (row["price_hmm_state"], row["price_hmm_label"], row["price_hmm_prob"]) == (None, None, None)
            assert (row["vix_close"], row["us_regime_label"], row["market_stress_score"]) == (21.5, "Raised", 0.4)
            assert conn.execute("SELECT COUNT(*) FROM price_hmm_states").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'price_hmm_history_clean_input'").fetchone()[0] == 1

            conn.execute("INSERT INTO price_hmm_states (date, state, label, probability) VALUES ('2031-01-03', 2, 'High Volatility', 0.9)")
            conn.execute("UPDATE market_regimes SET price_hmm_state = 2, price_hmm_label = 'High Volatility', price_hmm_prob = 0.9 WHERE date = '2031-01-02'")
            conn.commit()
            db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT COUNT(*) FROM price_hmm_states").fetchone()[0] == 1
            assert conn.execute("SELECT price_hmm_label FROM market_regimes WHERE date = '2031-01-02'").fetchone()[0] == "High Volatility"
        finally:
            conn.close()


@contextmanager
def _if_history(frames, stale=(), fetch=None):
    """Serve the four stress inputs from `frames` as the canonical daily history; `stale` names the tickers reported stale."""
    fetch = fetch if fetch is not None else MagicMock()
    with patch("data_engine.daily_history_is_stale", side_effect=lambda t: t in stale), \
         patch("data_engine.load_or_fetch_daily_history", side_effect=lambda t, **kw: frames.get(t)), \
         patch("daily_history_writer.fetch_daily_history", fetch):
        yield fetch


class TestRunMarketStressIf:

    @pytest.fixture(autouse=True)
    def _model_path(self, tmp_path):
        with patch("macro.regime_engine._IF_MODEL_PATH", new=tmp_path / "if.joblib"):
            yield

    def test_missing_history_returns_empty_dict(self):
        frames = _make_if_ticker_dfs(n=300)
        del frames["HYG"]
        with _if_history(frames):
            assert run_market_stress_if() == {}

    def test_missing_spy_volume_returns_empty_dict(self):
        frames = _make_if_ticker_dfs(n=300)
        frames["SPY"] = frames["SPY"][["Close"]]
        with _if_history(frames):
            assert run_market_stress_if() == {}

    def test_insufficient_rows_returns_empty_dict(self):
        with _if_history(_make_if_ticker_dfs(n=5)):
            assert run_market_stress_if() == {}

    def test_success_returns_expected_keys(self):
        with _if_history(_make_if_ticker_dfs(n=300)):
            result = run_market_stress_if()
        assert set(result.keys()) == {"score", "features", "alert", "date"}

    def test_score_in_unit_interval(self):
        with _if_history(_make_if_ticker_dfs(n=300)):
            result = run_market_stress_if()
        assert 0.0 <= result["score"] <= 1.0

    def test_features_has_all_if_feature_cols(self):
        with _if_history(_make_if_ticker_dfs(n=300)):
            result = run_market_stress_if()
        assert set(result["features"].keys()) == set(_IF_FEATURE_COLS)

    def test_alert_is_bool(self):
        with _if_history(_make_if_ticker_dfs(n=300)):
            result = run_market_stress_if()
        assert isinstance(result["alert"], bool)

    def test_vix_only_holiday_bar_does_not_stop_the_score_dating_the_next_session(self):
        frames = _make_if_ticker_dfs(n=300)
        last = frames["SPY"].index[-1]
        holiday = last - pd.Timedelta(days=3)
        for t in ("SPY", "HYG", "^TNX"):
            frames[t] = frames[t].drop(holiday)
        extra = frames["^VIX"].loc[[holiday]].rename(index={holiday: holiday + pd.Timedelta(days=1)})
        frames["^VIX"] = pd.concat([frames["^VIX"], extra]).sort_index()
        with _if_history(frames):
            result = run_market_stress_if()
        assert result["date"] == last.strftime("%Y-%m-%d")

    def test_only_stale_tickers_are_refetched(self):
        with _if_history(_make_if_ticker_dfs(n=300), stale=("HYG", "SPY")) as fetch:
            run_market_stress_if()
        assert sorted(c.args[0] for c in fetch.call_args_list) == ["HYG", "SPY"]
        assert all(c.kwargs == {"force_refresh": True} for c in fetch.call_args_list)

    def test_fresh_history_is_not_refetched(self):
        with _if_history(_make_if_ticker_dfs(n=300)) as fetch:
            run_market_stress_if()
        fetch.assert_not_called()

    def test_failed_refetch_scores_from_the_stored_bars(self):
        with _if_history(_make_if_ticker_dfs(n=300), stale=("^VIX",), fetch=MagicMock(side_effect=RuntimeError("down"))) as fetch:
            result = run_market_stress_if()
        fetch.assert_called_once()
        assert set(result.keys()) == {"score", "features", "alert", "date"}

    def _run_stress(self, tmp_dir):
        with _if_history(_make_if_ticker_dfs(n=300)), \
             patch("macro.regime_engine._IF_MODEL_PATH", new=tmp_dir / "if.joblib"):
            return run_market_stress_if()

    def test_writes_the_whole_score_series_to_market_stress_states(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM market_stress_states")
            conn.commit()
        finally:
            conn.close()
        result = self._run_stress(Path(tempfile.mkdtemp()))
        conn = database.get_connection()
        try:
            rows = conn.execute("SELECT date, score FROM market_stress_states ORDER BY date").fetchall()
        finally:
            conn.close()
        assert len(rows) > 100
        assert all(0.0 <= r["score"] <= 1.0 for r in rows)
        assert rows[-1]["date"] == result["date"]
        assert rows[-1]["score"] == pytest.approx(result["score"], abs=1e-4)

    def test_rerun_keeps_an_existing_past_date_and_updates_the_latest(self):
        tmp_dir = Path(tempfile.mkdtemp())
        result = self._run_stress(tmp_dir)
        conn = database.get_connection()
        try:
            past = conn.execute("SELECT date FROM market_stress_states ORDER BY date LIMIT 1").fetchone()[0]
            conn.execute("UPDATE market_stress_states SET score = 0.777 WHERE date = ?", (past,))
            conn.execute("UPDATE market_stress_states SET score = 0.888 WHERE date = ?", (result["date"],))
            conn.commit()
        finally:
            conn.close()
        self._run_stress(tmp_dir)
        conn = database.get_connection()
        try:
            kept = conn.execute("SELECT score FROM market_stress_states WHERE date = ?", (past,)).fetchone()[0]
            latest = conn.execute("SELECT score FROM market_stress_states WHERE date = ?", (result["date"],)).fetchone()[0]
        finally:
            conn.close()
        assert kept == 0.777
        assert latest == pytest.approx(result["score"], abs=1e-4)


@pytest.fixture
def isolated_regime_tables():
    tables = ("market_regimes", "macro_regimes", "treasury_auction_results", "price_hmm_states")
    conn = database.get_connection()
    try:
        saved = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
        for t in tables:
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    finally:
        conn.close()
    try:
        yield
    finally:
        conn = database.get_connection()
        try:
            for t in tables:
                conn.execute(f"DELETE FROM {t}")
                for row in saved[t]:
                    conn.execute(f"INSERT INTO {t} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            conn.commit()
        finally:
            conn.close()


def _insert_regime_row(date, **columns):
    names = ["date", *columns]
    conn = database.get_connection()
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO market_regimes ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            [date, *columns.values()],
        )
        conn.commit()
    finally:
        conn.close()


def _seed_hmm_states(*rows):
    conn = database.get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO price_hmm_states (date, state, label, probability) VALUES (?, ?, ?, 0.9)", rows
        )
        conn.commit()
    finally:
        conn.close()


class TestSnapshotsSayWhetherTheReadingIsCurrent:
    @pytest.fixture(autouse=True)
    def _fixed_day(self, isolated_regime_tables):
        with patch("time_engine.now_local", return_value=datetime.combine(_TODAY, datetime.min.time())):
            yield

    @pytest.mark.parametrize("day, current", [(_AT_LIMIT, True), (_PAST_LIMIT, False)])
    def test_the_stress_route_says_whether_the_regime_is_current_and_the_home_assistant_answer_keeps_its_keys(self, client, day, current):
        _insert_regime_row(day, price_hmm_state=0, price_hmm_label="Bull", price_hmm_prob=0.9)
        assert client.get("/api/market-stress").json()["regime_is_current"] is current
        regime = client.get("/api/market-regime/current").json()["current"]
        assert set(regime) == {"state", "label", "probability", "as_of", "us_regime_label", "uk_regime_label"}
        assert (regime["label"], regime["as_of"]) == ("Bull", day)

    @pytest.mark.parametrize("day, current", [(_AT_LIMIT, True), (_PAST_LIMIT, False)])
    def test_a_stress_score_past_the_age_limit_is_marked_and_still_returned(self, day, current):
        from macro.regime_engine import market_stress_snapshot
        _insert_regime_row(day, market_stress_score=0.6)
        result = market_stress_snapshot()["current"]
        assert result["is_current"] is current
        assert (result["score"], result["date"]) == (0.6, day)


class TestCurrentHmmRegime:
    def test_empty_table(self, isolated_regime_tables):
        from macro.regime_engine import current_hmm_regime
        assert current_hmm_regime() == {"current": None, "last_change": None}

    def test_skips_a_newer_row_that_has_no_hmm_state(self, isolated_regime_tables):
        from macro.regime_engine import current_hmm_regime
        _insert_regime_row("2026-05-01", price_hmm_state=1, price_hmm_label="Chop", price_hmm_prob=0.7, us_regime_label="Normal", uk_regime_label="Raised")
        _insert_regime_row("2026-05-02", market_stress_score=0.3)
        result = current_hmm_regime()
        assert result["current"] == {
            "state": 1, "label": "Chop", "probability": 0.7, "as_of": "2026-05-01",
            "us_regime_label": "Normal", "uk_regime_label": "Raised",
        }
        assert result["last_change"] is None

    def test_last_change_names_the_first_day_of_the_current_label(self, isolated_regime_tables):
        from macro.regime_engine import current_hmm_regime
        _insert_regime_row("2026-05-04", price_hmm_state=2, price_hmm_label="High Volatility", price_hmm_prob=0.9)
        _seed_hmm_states(("2026-05-01", 0, "Bull"), ("2026-05-02", 0, "Bull"), ("2026-05-03", 2, "High Volatility"), ("2026-05-04", 2, "High Volatility"))
        assert current_hmm_regime()["last_change"] == {"date": "2026-05-03", "from_label": "Bull", "to_label": "High Volatility"}

    def test_last_change_found_when_market_regimes_holds_only_the_current_night(self, isolated_regime_tables):
        from macro.regime_engine import current_hmm_regime
        _insert_regime_row("2026-05-10", price_hmm_state=0, price_hmm_label="Bull", price_hmm_prob=0.9)
        _seed_hmm_states(("2026-05-07", 1, "Chop"), ("2026-05-08", 1, "Chop"), ("2026-05-09", 0, "Bull"), ("2026-05-10", 0, "Bull"))
        assert current_hmm_regime()["last_change"] == {"date": "2026-05-09", "from_label": "Chop", "to_label": "Bull"}

    def test_a_change_more_than_sixty_rows_back_is_still_found(self, isolated_regime_tables):
        from datetime import date, timedelta
        from macro.regime_engine import current_hmm_regime
        start = date(2026, 1, 1)
        rows = [((start + timedelta(days=i)).isoformat(), 1, "Chop") for i in range(5)]
        rows += [((start + timedelta(days=i)).isoformat(), 0, "Bull") for i in range(5, 105)]
        _seed_hmm_states(*rows)
        _insert_regime_row(rows[-1][0], price_hmm_state=0, price_hmm_label="Bull", price_hmm_prob=0.9)
        assert current_hmm_regime()["last_change"] == {"date": rows[5][0], "from_label": "Chop", "to_label": "Bull"}

    def test_no_change_when_history_holds_one_label(self, isolated_regime_tables):
        from macro.regime_engine import current_hmm_regime
        _insert_regime_row("2026-05-02", price_hmm_state=0, price_hmm_label="Bull", price_hmm_prob=0.9)
        _seed_hmm_states(("2026-05-01", 0, "Bull"), ("2026-05-02", 0, "Bull"))
        assert current_hmm_regime()["last_change"] is None


class TestMarketStressSnapshot:
    def test_empty_table(self, isolated_regime_tables):
        from macro.regime_engine import market_stress_snapshot
        assert market_stress_snapshot() == {"current": None, "history": []}

    def test_current_and_history_oldest_first(self, isolated_regime_tables):
        from macro.regime_engine import market_stress_snapshot
        _insert_regime_row("2026-05-01", market_stress_score=0.11112, market_stress_features='{"vix_level": 14.0}')
        _insert_regime_row("2026-05-02", market_stress_score=0.55556, market_stress_features='{"vix_level": 21.0}')
        result = market_stress_snapshot()
        assert result["current"] == {"score": 0.5556, "features": {"vix_level": 21.0}, "date": "2026-05-02", "is_current": False}
        assert result["history"] == [{"date": "2026-05-01", "score": 0.1111}, {"date": "2026-05-02", "score": 0.5556}]

    def test_unreadable_features_become_empty(self, isolated_regime_tables):
        from macro.regime_engine import market_stress_snapshot
        _insert_regime_row("2026-05-01", market_stress_score=0.2, market_stress_features="not json")
        assert market_stress_snapshot()["current"]["features"] == {}


class TestMacroConditionsSnapshot:
    HA_FIELDS = {
        "as_of", "us_threat_level", "uk_threat_level", "us_yield_velocity", "uk_yield_velocity",
        "tyx_close", "tnx_close", "uk_gilt_close", "dxy_close", "gbpusd_close", "treasury_auction", "fear_greed",
    }

    def test_keys_are_the_ones_the_route_and_home_assistant_read(self, isolated_regime_tables):
        from macro.regime_engine import macro_conditions_snapshot
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": 50.0, "label": "Neutral", "as_of": "2026-05-01"}):
            result = macro_conditions_snapshot()
        assert set(result) == self.HA_FIELDS
        assert result["as_of"] is None and result["treasury_auction"] == {"healthy": None, "recent": []}
        assert result["fear_greed"]["label"] == "Neutral"

    def test_unavailable_closes_come_through_as_null(self, isolated_regime_tables):
        from macro.regime_engine import macro_conditions_snapshot
        conn = database.get_connection()
        try:
            conn.execute("INSERT INTO macro_regimes (date, tnx_close, us_threat_level, us_yield_velocity) VALUES ('2026-05-01', 4.3, 'YELLOW', 18.5)")
            conn.commit()
        finally:
            conn.close()
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": None, "label": None, "as_of": None}):
            result = macro_conditions_snapshot()
        assert result["tnx_close"] == 4.3 and result["us_threat_level"] == "YELLOW"
        for key in ("tyx_close", "dxy_close", "gbpusd_close", "uk_gilt_close", "uk_yield_velocity", "uk_threat_level"):
            assert result[key] is None

    def test_route_wraps_the_snapshot_with_status_only(self, client, isolated_regime_tables):
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": None, "label": None, "as_of": None}):
            body = client.get("/api/macro-conditions").json()
        assert set(body) == self.HA_FIELDS | {"status"} and body["status"] == "success"


class TestRegimeRoutesWrapTheSnapshots:
    def test_market_regime_current(self, client, isolated_regime_tables):
        _insert_regime_row("2026-05-01", price_hmm_state=0, price_hmm_label="Bull", price_hmm_prob=0.8)
        body = client.get("/api/market-regime/current").json()
        assert set(body) == {"status", "current", "last_change"}
        assert body["current"]["label"] == "Bull" and body["current"]["us_regime_label"] is None

    def test_market_stress(self, client, isolated_regime_tables):
        _insert_regime_row("2026-05-01", market_stress_score=0.4, market_stress_features='{"vix_level": 15.0}')
        body = client.get("/api/market-stress").json()
        assert set(body) == {"status", "current", "history", "alert_level", "crash_veto", "regime_is_current"}
        assert body["current"] == {"score": 0.4, "features": {"vix_level": 15.0}, "date": "2026-05-01", "is_current": False}
        assert body["history"] == [{"date": "2026-05-01", "score": 0.4}]


class TestCrashVetoMeanReturnFloor:
    def test_default_and_configured(self):
        from macro.regime_engine import crash_veto_mean_return_floor
        with patch("config.load_config", return_value={}):
            assert crash_veto_mean_return_floor() == 0.0
        with patch("config.load_config", return_value={"META_SCORING": {"CRASH_VETO": {"HMM_MEAN_RETURN_FLOOR": -0.1}}}):
            assert crash_veto_mean_return_floor() == -0.1


class TestCrashVetoStressThreshold:
    def test_default_and_configured(self):
        from macro.regime_engine import crash_veto_stress_threshold
        with patch("config.load_config", return_value={}):
            assert crash_veto_stress_threshold() == 0.75
        with patch("config.load_config", return_value={"META_SCORING": {"CRASH_VETO": {"MARKET_STRESS_THRESHOLD": 0.6}}}):
            assert crash_veto_stress_threshold() == 0.6


class TestMarketStressHistoryMigration:
    _NAME = "market_stress_history_from_daily_history"

    def test_clears_the_history_once(self):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self._NAME,))
            conn.execute("INSERT INTO market_stress_states (date, score) VALUES ('2031-01-02', 0.4)")
            conn.commit()
            db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT COUNT(*) FROM market_stress_states").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = ?", (self._NAME,)).fetchone()[0] == 1

            conn.execute("INSERT INTO market_stress_states (date, score) VALUES ('2031-01-03', 0.5)")
            conn.commit()
            db_schema.migrate_db(conn, conn.cursor())
            assert conn.execute("SELECT COUNT(*) FROM market_stress_states").fetchone()[0] == 1
        finally:
            conn.close()


class TestLatestVolatilityLevels:
    def test_empty_table_gives_none_for_both_markets(self, isolated_regime_tables):
        from macro.regime_engine import latest_volatility_levels
        assert latest_volatility_levels() == {"us": None, "uk": None}

    def test_skips_a_newer_row_without_labels_and_dates_each_label(self, isolated_regime_tables):
        from macro.regime_engine import latest_volatility_levels
        _insert_regime_row("2026-05-01", us_regime_label="Normal", us_turbulence=14.0, uk_regime_label="Raised", uk_turbulence=24.0)
        _insert_regime_row("2026-05-02", price_hmm_state=1, price_hmm_label="Chop", price_hmm_prob=0.7)
        assert latest_volatility_levels() == {
            "us": {"label": "Normal", "yearly_rate": 14.0, "as_of": "2026-05-01"},
            "uk": {"label": "Raised", "yearly_rate": 24.0, "as_of": "2026-05-01"},
        }

    def test_one_market_null_falls_back_independently_of_the_other(self, isolated_regime_tables):
        from macro.regime_engine import latest_volatility_levels
        _insert_regime_row("2026-05-01", us_regime_label="Extreme", uk_regime_label="Normal")
        _insert_regime_row("2026-05-02", us_regime_label="Raised", uk_regime_label=None)
        assert latest_volatility_levels() == {
            "us": {"label": "Raised", "yearly_rate": None, "as_of": "2026-05-02"},
            "uk": {"label": "Normal", "yearly_rate": None, "as_of": "2026-05-01"},
        }

    def test_a_market_never_labelled_is_none(self, isolated_regime_tables):
        from macro.regime_engine import latest_volatility_levels
        _insert_regime_row("2026-05-02", us_regime_label="Normal")
        assert latest_volatility_levels() == {"us": {"label": "Normal", "yearly_rate": None, "as_of": "2026-05-02"}, "uk": None}
