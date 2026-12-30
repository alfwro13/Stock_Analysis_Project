"""
Unit tests for run_daily_quant_scan() business logic in quant/quant_engine.py.
All Yahoo Finance calls are mocked; uses the real in-memory SQLite DB from conftest.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import numpy as np
import pandas as pd
import pytest

from db import database

pytestmark = [pytest.mark.restore_tables("quant_scan_states", "quant_signals", "system_notifications"), pytest.mark.usefixtures("offline_yahoo")]


def _fake_ohlcv(n: int = 210) -> pd.DataFrame:
    """Return a deterministic OHLCV DataFrame with n rows and a DatetimeIndex."""
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    price = np.linspace(100.0, 120.0, n)
    df = pd.DataFrame(
        {
            "Open":   price * 0.99,
            "High":   price * 1.01,
            "Low":    price * 0.98,
            "Close":  price,
            "Volume": np.full(n, 1_000_000, dtype=float),
        },
        index=idx,
    )
    return df


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_state(scan_type: str = "test"):
    conn = database.get_connection()
    row = conn.execute(
        "SELECT status, last_processed_ticker FROM quant_scan_states WHERE scan_date = ? AND scan_type = ?",
        (_today(), scan_type),
    ).fetchone()
    conn.close()
    return row


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestEmptyTickerList:

    def test_empty_list_returns_without_error(self):
        from quant.quant_engine import run_daily_quant_scan
        run_daily_quant_scan([], scan_type="empty_test")

    def test_empty_list_creates_no_scan_state(self):
        from quant.quant_engine import run_daily_quant_scan
        run_daily_quant_scan([], scan_type="empty_test2")
        conn = database.get_connection()
        row = conn.execute(
            "SELECT 1 FROM quant_scan_states WHERE scan_type = ?", ("empty_test2",)
        ).fetchone()
        conn.close()
        assert row is None


class TestScanResult:

    def test_an_empty_list_is_not_a_failure(self):
        from quant.quant_engine import run_daily_quant_scan
        assert run_daily_quant_scan([], scan_type="result_empty_test") is True

    def test_a_finished_scan_and_its_bypass_return_true(self):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv()), \
             patch("quant.quant_engine.time"):
            assert run_daily_quant_scan(["AAPL"], scan_type="result_ok_test") is True
            assert run_daily_quant_scan(["AAPL"], scan_type="result_ok_test") is True

    def test_a_scan_that_fails_part_way_returns_false(self):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.download_spy_benchmark", side_effect=RuntimeError("scan boom")):
            assert run_daily_quant_scan(["AAPL"], scan_type="result_failed_test") is False


class TestAnomalyFill:

    @pytest.mark.parametrize("failure", [None, RuntimeError("locked")])
    def test_a_completed_scan_fills_the_anomaly_scores_and_survives_its_failure(self, failure):
        from quant.quant_engine import run_daily_quant_scan
        scan_type = f"anomaly_fill_{failure is None}"
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv()), \
             patch("quant.quant_engine.time"), \
             patch("ml.anomaly_engine.AnomalyEngine.fill_newest_days", side_effect=failure) as fill:
            assert run_daily_quant_scan(["AAPL"], scan_type=scan_type) is True
        fill.assert_called_once_with(["AAPL"])
        assert _get_state(scan_type)["status"] == "COMPLETED"


class TestCompletedScanBypass:

    def test_completed_scan_is_skipped(self):
        """A scan already marked COMPLETED today must not re-process any tickers."""
        scan_type = "bypass_test"
        today = _today()

        conn = database.get_connection()
        conn.execute(
            "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, ?, ?)",
            (today, scan_type, "AAPL", "COMPLETED"),
        )
        conn.commit()
        conn.close()

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            run_daily_quant_scan(["AAPL", "MSFT"], scan_type=scan_type)
            mock_fetch.assert_not_called()


class TestRepeatedDailyScan:
    """On a day whose daily scan is complete, a repeat scans only the tickers without a recent signal row."""

    def _run(self, tickers, scan_type="daily"):
        today = _today()
        old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
        conn = database.get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, 'ZZHAS', 'COMPLETED')", (today, scan_type))
            conn.executemany("INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, sentiment_score) VALUES (?, ?, ?, ?)",
                             [("ZZHAS", today, 10.0, None), ("ZZOLD", old, 10.0, None), ("ZZSENT", today, None, 0.4)])
            conn.commit()
        finally:
            conn.close()
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.scan_ticker", return_value="written") as scan, \
             patch("quant.quant_engine.download_spy_benchmark") as spy, \
             patch("quant.quant_engine.log_notification") as notified, \
             patch("quant.quant_engine.time"):
            assert run_daily_quant_scan(tickers, scan_type=scan_type) is True
        assert _get_state(scan_type)["status"] == "COMPLETED"
        return [c.args[1] for c in scan.call_args_list], spy, [c.args[1] for c in notified.call_args_list]

    def test_only_tickers_without_a_recent_price_row_are_scanned(self):
        scanned, _, notified = self._run(["ZZHAS", "ZZNEW", "ZZOLD", "ZZSENT"])
        assert scanned == ["ZZNEW", "ZZOLD", "ZZSENT"]
        assert notified[-1] == "Daily Quant Screener (Portfolio & Watchlist) (Quant Scan step) completed successfully. All 3 tracked assets processed."

    def test_nothing_is_fetched_when_every_ticker_has_one(self):
        scanned, spy, notified = self._run(["ZZHAS"])
        assert scanned == []
        spy.assert_not_called()
        assert "bypassed (Already Completed)" in notified[-1]

    def test_other_scan_types_stay_skipped(self):
        scanned, _, notified = self._run(["ZZHAS", "ZZNEW"], scan_type="universe")
        assert scanned == []
        assert notified[-1].startswith("Weekend Universe Routine (Quant Scan step) for ")


class TestNewScanCreatesState:

    def test_new_scan_inserts_in_progress_row(self):
        """First call on a fresh day creates a quant_scan_states row with IN_PROGRESS."""
        scan_type = "newstate_test"
        fake_data = {"AAPL": _fake_ohlcv()}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["AAPL"]
            run_daily_quant_scan(["AAPL"], scan_type=scan_type)

        state = _get_state(scan_type)
        assert state is not None

    def test_completed_scan_marks_completed(self):
        """After a successful scan the state row must be COMPLETED."""
        scan_type = "complete_test"
        fake_data = {"AAPL": _fake_ohlcv()}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["AAPL"]
            run_daily_quant_scan(["AAPL"], scan_type=scan_type)

        state = _get_state(scan_type)
        assert state["status"] == "COMPLETED"

    def test_scan_writes_quant_signal_row(self):
        """A valid ticker must produce a row in quant_signals after a successful scan."""
        scan_type = "signal_test"
        fake_data = {"AAPL": _fake_ohlcv()}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["AAPL"]
            run_daily_quant_scan(["AAPL"], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT close_price FROM quant_signals WHERE ticker = 'AAPL' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["close_price"] > 0

    def test_scan_writes_volume_profile_and_keltner_levels(self):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv()), \
             patch("quant.quant_engine.time"):
            run_daily_quant_scan(["ZZSCANLEVELS"], scan_type="levels_test")

        conn = database.get_connection()
        row = conn.execute(
            "SELECT vp_poc, vp_val, vp_vah, kc_z_score, kc_entry_signal, kc_exit_signal "
            "FROM quant_signals WHERE ticker = 'ZZSCANLEVELS' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row["vp_poc"] is not None and row["vp_val"] is not None and row["vp_vah"] is not None
        assert row["kc_z_score"] is not None
        assert row["kc_entry_signal"] in (0, 1) and row["kc_exit_signal"] in (0, 1)


class TestResumability:

    def test_in_progress_resumes_from_next_ticker(self):
        """An IN_PROGRESS state for 'AAPL' in a [AAPL, MSFT, NVDA] list must skip AAPL."""
        scan_type = "resume_test"
        today = _today()

        conn = database.get_connection()
        conn.execute(
            "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, ?, ?)",
            (today, scan_type, "AAPL", "IN_PROGRESS"),
        )
        conn.commit()
        conn.close()

        fake_data = {
            "MSFT": _fake_ohlcv(),
            "NVDA": _fake_ohlcv(),
        }

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.side_effect = lambda ticker: fake_data.get(ticker, pd.DataFrame())
            run_daily_quant_scan(["AAPL", "MSFT", "NVDA"], scan_type=scan_type)

        fetched = [call.args[0] for call in mock_fetch.call_args_list]
        assert "AAPL" not in fetched, "AAPL was already processed; must be skipped on resume"
        assert "MSFT" in fetched
        assert "NVDA" in fetched

    def test_insufficient_data_ticker_skipped_without_error(self):
        """A ticker with fewer than QUANT_SCAN_MIN_BARS rows of history must be silently skipped."""
        scan_type = "short_data_test"
        short_df = _fake_ohlcv(n=50)  # too few rows

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = short_df
            run_daily_quant_scan(["TINY"], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT 1 FROM quant_signals WHERE ticker = 'TINY'"
        ).fetchone()
        conn.close()
        assert row is None

    def test_the_skip_threshold_is_the_shared_constant(self, caplog):
        import logging
        from constants import QUANT_SCAN_MIN_BARS
        from quant.quant_engine import run_daily_quant_scan
        assert QUANT_SCAN_MIN_BARS == 100
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv(n=QUANT_SCAN_MIN_BARS - 1)), \
             patch("quant.quant_engine.download_spy_benchmark", return_value=None), \
             patch("quant.quant_engine.time"), caplog.at_level(logging.INFO, logger="quant.quant_engine"):
            run_daily_quant_scan(["ZZSHORTC"], scan_type="short_threshold_test")
        assert any(f"fewer than {QUANT_SCAN_MIN_BARS} daily bars" in r.getMessage() and "ZZSHORTC" in r.getMessage() for r in caplog.records)

    def test_a_dead_quote_gets_no_row_and_is_named_once(self, caplog):
        import logging
        from quant.quant_engine import run_daily_quant_scan
        df = _fake_ohlcv()
        df.loc[df.index[-40:-3], "Close"] = 264.98
        df.loc[df.index[-40:-3], "Volume"] = 0.0
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=df), \
             patch("quant.quant_engine.download_spy_benchmark", return_value=None), \
             patch("quant.quant_engine.time"), caplog.at_level(logging.INFO, logger="quant.quant_engine"):
            run_daily_quant_scan(["ZZDEADQ"], scan_type="dead_quote_test")
        conn = database.get_connection()
        row = conn.execute("SELECT 1 FROM quant_signals WHERE ticker = 'ZZDEADQ'").fetchone()
        conn.close()
        assert row is None
        assert sum("dead quote" in r.getMessage() and "ZZDEADQ" in r.getMessage() for r in caplog.records) == 1

    def test_a_recent_listing_between_the_scan_and_week52_minimums_is_scored_with_long_windows_null(self):
        from constants import QUANT_SCAN_MIN_BARS, WEEK52_MIN_BARS
        from quant.quant_engine import run_daily_quant_scan
        n = (QUANT_SCAN_MIN_BARS + WEEK52_MIN_BARS) // 2
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv(n=n)), \
             patch("quant.quant_engine.download_spy_benchmark", return_value=None), \
             patch("quant.quant_engine.time"):
            run_daily_quant_scan(["ZZRECENT"], scan_type="recent_listing_test")
        conn = database.get_connection()
        try:
            row = conn.execute("SELECT close_price, rsi_14, sma_50, sma_200, week52_pct, mom_12m_skip1m FROM quant_signals WHERE ticker = 'ZZRECENT'").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["close_price"] is not None and row["rsi_14"] is not None and row["sma_50"] is not None
        assert row["sma_200"] is None and row["week52_pct"] is None and row["mom_12m_skip1m"] is None

    def test_short_history_tickers_logged_in_one_summary_line(self, caplog):
        """Short-history tickers produce no per-ticker warning, only one INFO summary naming them all."""
        import logging
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv(n=50)), \
             patch("quant.quant_engine.download_spy_benchmark", return_value=None), \
             patch("quant.quant_engine.time"), caplog.at_level(logging.INFO, logger="quant.quant_engine"):
            run_daily_quant_scan(["ZZSHORTA", "ZZSHORTB"], scan_type="short_summary_test")

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        summaries = [r for r in caplog.records if "fewer than 100 daily bars" in r.getMessage()]
        assert len(summaries) == 1
        assert summaries[0].levelno == logging.INFO
        assert "2 ticker(s)" in summaries[0].getMessage()
        assert "ZZSHORTA, ZZSHORTB" in summaries[0].getMessage()


class TestMomentumFieldsPersisted:

    def test_mom_1m_3m_6m_written_for_200_row_ticker(self):
        """mom_1m/3m/6m are written even with 200 rows (12m_skip1m stays None with < 252 rows)."""
        scan_type = "mom_200_test"
        fake_data = {"MU": _fake_ohlcv(n=210)}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["MU"]
            run_daily_quant_scan(["MU"], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT mom_1m, mom_3m, mom_6m, mom_12m_skip1m FROM quant_signals WHERE ticker = 'MU' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["mom_1m"] is not None
        assert row["mom_3m"] is not None
        assert row["mom_6m"] is not None
        assert row["mom_12m_skip1m"] is None

    def test_mom_12m_skip1m_written_for_260_row_ticker(self):
        """All 4 momentum fields including 12M Skip-1M are written when >= 252 rows are available."""
        scan_type = "mom_260_test"
        fake_data = {"AAPL": _fake_ohlcv(n=260)}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["AAPL"]
            run_daily_quant_scan(["AAPL"], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT mom_1m, mom_3m, mom_6m, mom_12m_skip1m FROM quant_signals WHERE ticker = 'AAPL' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["mom_1m"] is not None
        assert row["mom_3m"] is not None
        assert row["mom_6m"] is not None
        assert row["mom_12m_skip1m"] is not None
        assert abs(row["mom_12m_skip1m"]) < 1.0

    def test_the_scan_flags_an_unadjusted_split_and_clears_it_once_the_history_is_right(self):
        from db.helpers import get_split_suspect_tickers
        from quant.quant_engine import scan_ticker

        clean = _fake_ohlcv(n=260)
        clean.index = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=260)
        split = clean.copy()
        split.iloc[:-30, [split.columns.get_loc(c) for c in ("Open", "High", "Low", "Close")]] /= 40
        conn = database.get_connection()
        try:
            for frame, expected in ((split, True), (clean, False)):
                with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=frame):
                    assert scan_ticker(conn.cursor(), "ZZSPLIT", None) == "written"
                conn.commit()
                assert ("ZZSPLIT" in get_split_suspect_tickers(["ZZSPLIT"])) is expected
        finally:
            conn.execute("DELETE FROM quant_signals WHERE ticker = 'ZZSPLIT'")
            conn.commit()
            conn.close()

    def test_quant_scan_preserves_ml_score_on_conflict(self):
        """When a quant_signals row already has ml_confidence_score from the ML backfill,
        the quant scan's ON CONFLICT update must leave that score intact."""
        scan_type = "mom_conflict_test"
        fake_data = {"NVDA": _fake_ohlcv(n=260)}

        conn = database.get_connection()
        conn.execute(
            "INSERT INTO quant_signals (ticker, date, close_price, volume, ml_confidence_score) "
            "VALUES ('NVDA', '2025-01-10', 500.0, 1000000, 0.91)"
        )
        conn.commit()
        conn.close()

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data["NVDA"]
            run_daily_quant_scan(["NVDA"], scan_type=scan_type)

        conn = database.get_connection()
        preserved = conn.execute(
            "SELECT ml_confidence_score FROM quant_signals WHERE ticker = 'NVDA' AND date = '2025-01-10'"
        ).fetchone()
        conn.close()
        assert preserved is not None
        assert preserved["ml_confidence_score"] == pytest.approx(0.91)


class TestRelStrengthAndHistVol:
    """rel_strength_5d/20d and hist_vol_20 used to be written only by the weekly ML backfill
    job, never by this daily scan — leaving them stale for up to a week and breaking any same-date
    feature query (e.g. score_quantile_predictions) that requires all of them non-null at once."""

    def test_hist_vol_20_written_independent_of_spy(self):
        """hist_vol_20 has no SPY dependency and must populate even when SPY data is unavailable."""
        scan_type = "hist_vol_no_spy_test"
        ticker = "ZZHISTVOL"
        fake_data = {ticker: _fake_ohlcv(n=210)}

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.download_spy_benchmark", return_value=None), \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = fake_data[ticker]
            run_daily_quant_scan([ticker], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT hist_vol_20, rel_strength_5d, rel_strength_20d FROM quant_signals "
            "WHERE ticker = ? ORDER BY date DESC LIMIT 1", (ticker,)
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["hist_vol_20"] is not None
        assert row["rel_strength_5d"] is None
        assert row["rel_strength_20d"] is None

    def test_rel_strength_written_when_spy_available(self):
        """With SPY data present, rel_strength_5d/20d must be written as real floats."""
        scan_type = "rel_strength_test"
        ticker = "ZZRELSTR1"
        ticker_df = _fake_ohlcv(n=210)

        spy_df = ticker_df[["Close"]].copy()
        spy_df["spy_ret_5d"] = spy_df["Close"].pct_change(5)
        spy_df["spy_ret_20d"] = spy_df["Close"].pct_change(20)

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.download_spy_benchmark", return_value=spy_df), \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = ticker_df
            run_daily_quant_scan([ticker], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT rel_strength_5d, rel_strength_20d FROM quant_signals "
            "WHERE ticker = ? ORDER BY date DESC LIMIT 1", (ticker,)
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["rel_strength_5d"] is not None
        assert row["rel_strength_20d"] is not None

    def test_rel_strength_survives_one_day_spy_lag(self):
        """SPY's cached history lagging the ticker's by one day must not blank rel_strength_5d —
        the exact regression that silently broke ML Quantile Bands for a week in production."""
        scan_type = "rel_strength_lag_test"
        ticker = "ZZRELSTR2"
        ticker_df = _fake_ohlcv(n=210)

        spy_df = ticker_df[["Close"]].copy().iloc[:-1]  # SPY missing the newest date
        spy_df["spy_ret_5d"] = spy_df["Close"].pct_change(5)
        spy_df["spy_ret_20d"] = spy_df["Close"].pct_change(20)

        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history") as mock_fetch, \
             patch("quant.quant_engine.download_spy_benchmark", return_value=spy_df), \
             patch("quant.quant_engine.time"):
            mock_fetch.return_value = ticker_df
            run_daily_quant_scan([ticker], scan_type=scan_type)

        conn = database.get_connection()
        row = conn.execute(
            "SELECT rel_strength_5d, rel_strength_20d FROM quant_signals "
            "WHERE ticker = ? ORDER BY date DESC LIMIT 1", (ticker,)
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["rel_strength_5d"] is not None
        assert row["rel_strength_20d"] is not None


class TestScreenerAndBackfillAgree:
    """The Daily Quant Screener and the ML backfill (and Repair Data's rebuild) write the same
    quant_signals indicator columns; for one price history they must produce identical values."""

    SHARED = (
        "close_price", "volume", "rsi_14", "macd", "macd_signal", "macd_hist", "sma_50", "sma_200",
        "volume_surge", "bullish_cross", "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m",
        "atr_pct", "hist_vol_20", "rel_strength_5d", "rel_strength_20d",
    )

    @staticmethod
    def _noisy_ohlcv(n=320):
        rng = np.random.default_rng(11)
        idx = pd.date_range("2024-01-01", periods=n, freq="B")
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.015, n)))
        return pd.DataFrame(
            {"Open": close * 0.995, "High": close * 1.012, "Low": close * 0.985, "Close": close,
             "Volume": rng.integers(500_000, 2_000_000, n).astype(float)},
            index=idx,
        )

    @staticmethod
    def _spy(df):
        spy = df[["Close"]].copy()
        spy["Close"] = spy["Close"] * 0.9 + np.sin(np.arange(len(spy)))
        spy["spy_ret_5d"] = spy["Close"].pct_change(5)
        spy["spy_ret_20d"] = spy["Close"].pct_change(20)
        return spy

    def test_latest_row_matches_between_screener_and_rebuild(self):
        from ml.ml_backfill_engine import rebuild_quant_history
        from quant.quant_engine import run_daily_quant_scan

        df, spy = self._noisy_ohlcv(), self._spy(self._noisy_ohlcv())
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=df.copy()), \
             patch("quant.quant_engine.download_spy_benchmark", return_value=spy), \
             patch("quant.quant_engine.time"):
            run_daily_quant_scan(["ZZAGREESCAN"], scan_type="agree_test")
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=spy):
            rebuild_quant_history("ZZAGREEBACK", df, "2024-01-01")

        conn = database.get_connection()
        try:
            query = f"SELECT {', '.join(self.SHARED)} FROM quant_signals WHERE ticker = ? ORDER BY date DESC LIMIT 1"
            scan_row = conn.execute(query, ("ZZAGREESCAN",)).fetchone()
            back_row = conn.execute(query, ("ZZAGREEBACK",)).fetchone()
        finally:
            conn.close()
        assert scan_row is not None and back_row is not None
        for column in self.SHARED:
            assert scan_row[column] == pytest.approx(back_row[column]), column


class TestScanPicksUpTheAnalyzerScore:
    """The Quant Scan creates the newest bar's row after the analyzer scored that bar; the score comes from score_history."""
    TICKER = "ZZSCANSCORE"

    def _scan(self, frame):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=frame), patch("quant.quant_engine.time"):
            run_daily_quant_scan([self.TICKER], scan_type=f"scan_score_{id(frame)}")

    def _row(self, date):
        conn = database.get_connection()
        try:
            return conn.execute("SELECT composite_score, overall_signal FROM quant_signals WHERE ticker = ? AND date = ?", (self.TICKER, date)).fetchone()
        finally:
            conn.close()

    def _seed_history(self, rows):
        conn = database.get_connection()
        try:
            conn.executemany("INSERT OR REPLACE INTO score_history (ticker, date, score, signal) VALUES (?, ?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.restore_tables("quant_scan_states", "quant_signals", "score_history", "system_notifications")
    def test_new_row_for_the_bar_gets_that_bars_score_only(self):
        frame = _fake_ohlcv(n=210)
        last, previous = frame.index[-1].strftime("%Y-%m-%d"), frame.index[-2].strftime("%Y-%m-%d")
        self._seed_history([(self.TICKER, last, 42, "NEUTRAL"), (self.TICKER, previous, 7, "BEARISH / CAUTION")])
        self._scan(frame)
        assert tuple(self._row(last)) == (42, "NEUTRAL")
        assert self._row(previous) is None

    @pytest.mark.restore_tables("quant_scan_states", "quant_signals", "score_history", "system_notifications")
    def test_row_without_a_score_history_entry_stays_null(self):
        frame = _fake_ohlcv(n=210)
        self._scan(frame)
        assert tuple(self._row(frame.index[-1].strftime("%Y-%m-%d"))) == (None, None)

    @pytest.mark.restore_tables("quant_scan_states", "quant_signals", "score_history", "system_notifications")
    def test_a_stored_score_is_not_overwritten(self):
        frame = _fake_ohlcv(n=211)
        last = frame.index[-1].strftime("%Y-%m-%d")
        conn = database.get_connection()
        conn.execute("INSERT INTO quant_signals (ticker, date, composite_score, overall_signal) VALUES (?, ?, 88, 'STRONG BUY')", (self.TICKER, last))
        conn.commit()
        conn.close()
        self._seed_history([(self.TICKER, last, 42, "NEUTRAL")])
        self._scan(frame)
        assert tuple(self._row(last)) == (88, "STRONG BUY")
