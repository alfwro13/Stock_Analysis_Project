"""
tests/test_ml_backfill_engine.py — ML Historical Backfill unit tests

Covers:
  • run_historical_backfill resume logic:
      - resumes from next ticker after last_processed_ticker
      - new run creates IN_PROGRESS state row
      - completed run marks state COMPLETED
  • rel_strength survives a one-day SPY lag
  • rebuild_quant_history rewrites only rows from the repair date forward
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db import database as _db_module

pytestmark = pytest.mark.restore_tables("system_notifications")


# ---------------------------------------------------------------------------
# run_historical_backfill resume logic
# ---------------------------------------------------------------------------

def _today():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def _wipe_backfill_rows():
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("DELETE FROM quant_scan_states WHERE scan_type LIKE 'ml_backfill%'")
        conn.execute(
            "DELETE FROM quant_signals WHERE ticker IN ('ZZBACKFILLRS', 'ZZREBUILDQH', 'ZZREBUILDSHORT', 'ZZREBUILDCOPY', 'ZZREBUILDLVL', 'ZZBACKFILLW52')"
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


@pytest.fixture(autouse=True)
def clean_backfill_state():
    """Wipe the backfill scan state and this module's quant_signals rows before and after each test."""
    _wipe_backfill_rows()
    yield
    _wipe_backfill_rows()


def _seed_position(scan_type, last_ticker, days_ago=0):
    scan_date = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime('%Y-%m-%d')
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute(
            "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, ?, 'IN_PROGRESS')",
            (scan_date, scan_type, last_ticker),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _open_scan_types():
    conn = None
    try:
        conn = _db_module.get_connection()
        return [r["scan_type"] for r in conn.execute(
            "SELECT scan_type FROM quant_scan_states WHERE scan_type LIKE 'ml_backfill%' AND status = 'IN_PROGRESS'")]
    finally:
        if conn:
            conn.close()


def _run_backfill_mocked(tickers, **kwargs):
    """Run run_historical_backfill with all external I/O mocked out. Returns list of tickers fetched."""
    from ml.ml_backfill_engine import run_historical_backfill
    fetched = []

    def _fake_get_price(ticker):
        fetched.append(ticker)
        return None

    with (
        patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=None),
        patch("ml.ml_backfill_engine.load_or_fetch_daily_history") as mock_fetch,
        patch("ml.ml_backfill_engine.time"),
    ):
        mock_fetch.side_effect = _fake_get_price
        run_historical_backfill(tickers, **kwargs)

    return fetched


class TestMLBackfillResume:

    def test_fresh_run_creates_in_progress_state(self):
        _run_backfill_mocked(["AAPL", "MSFT"])
        conn = None
        try:
            conn = _db_module.get_connection()
            row = conn.execute(
                "SELECT status FROM quant_scan_states WHERE scan_type = 'ml_backfill_universe'"
            ).fetchone()
        finally:
            if conn:
                conn.close()
        assert row is not None

    def test_completed_run_marks_state_completed(self):
        _run_backfill_mocked(["AAPL"])
        conn = None
        try:
            conn = _db_module.get_connection()
            row = conn.execute(
                "SELECT status FROM quant_scan_states WHERE scan_type = 'ml_backfill_universe'"
            ).fetchone()
        finally:
            if conn:
                conn.close()
        assert row["status"] == "COMPLETED"

    def test_resume_skips_already_processed_tickers(self):
        """Seed IN_PROGRESS with last_processed_ticker='MSFT'; only NVDA must be fetched."""
        conn = None
        try:
            conn = _db_module.get_connection()
            conn.execute(
                "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) "
                "VALUES (?, 'ml_backfill_universe', 'MSFT', 'IN_PROGRESS')",
                (_today(),),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

        fetched = _run_backfill_mocked(["AAPL", "MSFT", "NVDA"])
        assert "AAPL" not in fetched, "AAPL already processed — must be skipped"
        assert "MSFT" not in fetched, "MSFT already processed — must be skipped"
        assert "NVDA" in fetched

    @pytest.mark.parametrize("days_ago, expected", [(1, ["MSFT"]), (7, ["AAPL", "MSFT"])], ids=["yesterday", "last week"])
    def test_only_a_recent_position_is_resumed(self, days_ago, expected):
        _seed_position("ml_backfill_universe", "AAPL", days_ago)
        assert _run_backfill_mocked(["AAPL", "MSFT"]) == expected

    def test_the_random_default_list_never_resumes(self):
        _seed_position("ml_backfill", "MSFT")
        with patch("ml.ml_backfill_engine.get_target_tickers", return_value=["AAPL", "MSFT", "NVDA"]):
            assert _run_backfill_mocked(None) == ["AAPL", "MSFT", "NVDA"]
        assert _open_scan_types() == []

    @pytest.mark.parametrize("other, tickers", [("ml_backfill", ["AAPL", "MSFT"]), ("ml_backfill_universe", None)], ids=["universe run", "default run"])
    def test_a_run_leaves_the_position_of_the_other_kind_alone(self, other, tickers):
        _seed_position(other, "AAPL")
        with patch("ml.ml_backfill_engine.get_target_tickers", return_value=["AAPL", "MSFT"]):
            assert _run_backfill_mocked(tickers) == ["AAPL", "MSFT"]
        assert _open_scan_types() == [other]

    def test_each_ticker_list_keeps_its_own_position(self):
        from ml.ml_backfill_engine import ROUTINE_BACKFILL_SCAN_TYPE

        _seed_position("ml_backfill_universe", "MSFT")
        fetched = _run_backfill_mocked(["AAPL", "MSFT", "NVDA"], list_scan_type=ROUTINE_BACKFILL_SCAN_TYPE)
        assert fetched == ["AAPL", "MSFT", "NVDA"]
        assert _open_scan_types() == ["ml_backfill_universe"]

    def test_second_run_on_the_same_day_processes_every_ticker(self):
        assert _run_backfill_mocked(["AAPL", "MSFT"]) == ["AAPL", "MSFT"]
        assert _run_backfill_mocked(["MSFT", "NVDA"]) == ["MSFT", "NVDA"]
        conn = None
        try:
            conn = _db_module.get_connection()
            rows = conn.execute("SELECT status FROM quant_scan_states WHERE scan_type = 'ml_backfill_universe'").fetchall()
        finally:
            if conn:
                conn.close()
        assert [r["status"] for r in rows] == ["COMPLETED"]

    def test_fatal_error_is_raised_and_notified_after_the_open_transaction_ends(self):
        from ml.ml_backfill_engine import run_historical_backfill
        opened, open_at_notify = [], []

        def _connect():
            opened.append(_db_module.get_connection())
            return opened[-1]

        def _fail_inside_a_transaction():
            opened[0].execute("UPDATE quant_scan_states SET status = status WHERE scan_type = 'ml_backfill_universe'")
            assert opened[0].in_transaction
            raise RuntimeError("boom")

        with (
            patch("ml.ml_backfill_engine.get_connection", side_effect=_connect),
            patch("ml.ml_backfill_engine.download_spy_benchmark", side_effect=_fail_inside_a_transaction),
            patch("ml.ml_backfill_engine.log_notification",
                  side_effect=lambda kind, text: open_at_notify.append((kind, opened[0].in_transaction))),
            pytest.raises(RuntimeError, match="boom"),
        ):
            run_historical_backfill(["AAPL"])
        assert open_at_notify == [("Error", False)]

    def test_empty_ticker_list_returns_without_state(self):
        from ml.ml_backfill_engine import run_historical_backfill
        run_historical_backfill([])
        conn = None
        try:
            conn = _db_module.get_connection()
            row = conn.execute(
                "SELECT 1 FROM quant_scan_states WHERE scan_type LIKE 'ml_backfill%'"
            ).fetchone()
        finally:
            if conn:
                conn.close()
        assert row is None


def _fake_ohlcv(n: int = 260, start: str = "2024-01-01") -> pd.DataFrame:
    """Deterministic OHLCV DataFrame with n business-day rows, long enough to clear the
    252-row SMA-200/momentum warm-up window inside run_historical_backfill."""
    idx = pd.date_range(start, periods=n, freq="B")
    price = np.linspace(100.0, 130.0, n)
    return pd.DataFrame(
        {
            "Open":   price * 0.99,
            "High":   price * 1.01,
            "Low":    price * 0.98,
            "Close":  price,
            "Volume": np.full(n, 1_000_000, dtype=float),
        },
        index=idx,
    )


class TestShortHistorySummary:

    def test_short_history_tickers_logged_in_one_summary_line(self, caplog):
        import logging
        from ml.ml_backfill_engine import run_historical_backfill
        with (
            patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=None),
            patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv(n=100)),
            patch("ml.ml_backfill_engine.time"),
            caplog.at_level(logging.INFO, logger="ml.ml_backfill_engine"),
        ):
            run_historical_backfill(["ZZSHORTA", "ZZSHORTB"])

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        summaries = [r for r in caplog.records if "wrote no rows for" in r.getMessage()]
        assert len(summaries) == 1
        assert summaries[0].levelno == logging.INFO
        assert "2 ticker(s)" in summaries[0].getMessage()
        assert "ZZSHORTA, ZZSHORTB" in summaries[0].getMessage()

    def test_no_summary_when_every_ticker_has_enough_history(self, caplog):
        import logging
        from ml.ml_backfill_engine import run_historical_backfill
        with (
            patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=_fake_ohlcv(n=260)),
            patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=_fake_ohlcv(n=260)),
            patch("ml.ml_backfill_engine.time"),
            caplog.at_level(logging.INFO, logger="ml.ml_backfill_engine"),
        ):
            run_historical_backfill(["ZZBACKFILLRS"])

        assert not [r for r in caplog.records if "wrote no rows for" in r.getMessage()]


class TestRelStrengthSurvivesSpyLag:
    """SPY's cached history lagging a ticker's freshly-fetched history by a day used to blank
    rel_strength_5d/20d for that whole row via a blanket dropna() — the exact regression that
    silently broke ML Quantile Bands / Set Targets suggestions in production for over a week
    (found 2026-07-10)."""

    def test_rel_strength_written_despite_one_day_spy_lag(self):
        # A ticker unique to this test file — "MU" is also used by test_quant_engine.py's tests,
        # and a bare "ORDER BY date DESC LIMIT 1" (no date filter) would pick up whichever test's
        # row is newest, silently reading the wrong test's data.
        ticker_df = _fake_ohlcv(n=260)
        spy_df = ticker_df.iloc[:-1]  # SPY missing the newest date

        def _fake_fetch(ticker):
            return spy_df if ticker == "SPY" else ticker_df

        from ml.ml_backfill_engine import run_historical_backfill
        with (
            patch("ml.ml_backfill_engine.load_or_fetch_daily_history", side_effect=_fake_fetch),
            patch("ml.ml_backfill_engine.time"),
        ):
            run_historical_backfill(["ZZBACKFILLRS"])

        conn = None
        try:
            conn = _db_module.get_connection()
            row = conn.execute(
                "SELECT rel_strength_5d, rel_strength_20d FROM quant_signals "
                "WHERE ticker = 'ZZBACKFILLRS' ORDER BY date DESC LIMIT 1"
            ).fetchone()
        finally:
            if conn:
                conn.close()
        assert row is not None
        assert row["rel_strength_5d"] is not None
        assert row["rel_strength_20d"] is not None


class TestRebuildQuantHistory:
    """A repaired bar shifts every rolling indicator after it; rebuild_quant_history re-derives
    the stored technical columns from the repair date forward and leaves earlier rows alone."""

    @staticmethod
    def _spy(df):
        spy = df[["Close"]].copy()
        spy["spy_ret_5d"] = spy["Close"].pct_change(5)
        spy["spy_ret_20d"] = spy["Close"].pct_change(20)
        return spy

    @staticmethod
    def _rows(ticker):
        conn = None
        try:
            conn = _db_module.get_connection()
            return {
                r["date"]: r for r in conn.execute(
                    "SELECT date, close_price, sma_50, rsi_14, composite_score FROM quant_signals WHERE ticker = ?",
                    (ticker,),
                ).fetchall()
            }
        finally:
            if conn:
                conn.close()

    @pytest.mark.restore_tables("system_notifications", "quant_signals", "score_history")
    def test_new_rows_take_their_score_from_score_history_and_stored_scores_stay(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        ticker = "ZZREBUILDSC"
        df = _fake_ohlcv(n=320)
        dates = [d.strftime("%Y-%m-%d") for d in df.index]
        conn = _db_module.get_connection()
        try:
            conn.executemany("INSERT INTO score_history (ticker, date, score, signal) VALUES (?, ?, ?, ?)",
                             [(ticker, dates[290], 31, "NEUTRAL"), (ticker, dates[291], 32, "NEUTRAL")])
            conn.execute("INSERT INTO quant_signals (ticker, date, composite_score, overall_signal) VALUES (?, ?, 77, 'STRONG BUY')", (ticker, dates[291]))
            conn.commit()
        finally:
            conn.close()
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=self._spy(df)):
            rebuild_quant_history(ticker, df, dates[0])
        rows = self._rows(ticker)
        assert rows[dates[290]]["composite_score"] == 31
        assert rows[dates[291]]["composite_score"] == 77
        assert rows[dates[292]]["composite_score"] is None

    def test_rebuilds_only_rows_from_repair_date_and_keeps_stamped_composites(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        ticker = "ZZREBUILDQH"
        df = _fake_ohlcv(n=320)
        df["Close"] = df["Close"] + np.sin(np.arange(320)) * 2.0
        df["High"] = df["Close"] * 1.01
        df["Low"] = df["Close"] * 0.98
        dates = [d.strftime("%Y-%m-%d") for d in df.index]
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=self._spy(df)):
            assert rebuild_quant_history(ticker, df, dates[0]) == 320 - 252
            conn = _db_module.get_connection()
            try:
                conn.execute("UPDATE quant_signals SET composite_score = 77 WHERE ticker = ? AND date = ?",
                             (ticker, dates[-1]))
                conn.commit()
            finally:
                conn.close()
            before = self._rows(ticker)

            repaired = df.copy()
            repaired.iloc[300, repaired.columns.get_loc("Close")] *= 1.4
            repaired.iloc[300, repaired.columns.get_loc("High")] = repaired.iloc[300]["Close"] * 1.01
            written = rebuild_quant_history(ticker, repaired, dates[300])
        after = self._rows(ticker)

        assert written == 320 - 300
        assert after[dates[299]]["sma_50"] == before[dates[299]]["sma_50"]
        assert after[dates[299]]["rsi_14"] == before[dates[299]]["rsi_14"]
        assert after[dates[300]]["close_price"] == pytest.approx(float(repaired.iloc[300]["Close"]))
        assert after[dates[-1]]["sma_50"] != before[dates[-1]]["sma_50"]
        assert after[dates[-1]]["composite_score"] == 77

    def test_returns_zero_when_history_is_too_short(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        df = _fake_ohlcv(n=100)
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=self._spy(df)):
            assert rebuild_quant_history("ZZREBUILDSHORT", df, "2024-01-01") == 0
        assert self._rows("ZZREBUILDSHORT") == {}

    def test_does_not_mutate_the_callers_frame(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        df = _fake_ohlcv(n=320)
        columns = list(df.columns)
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=self._spy(df)):
            rebuild_quant_history("ZZREBUILDCOPY", df, "2024-01-01")
        assert list(df.columns) == columns
        assert len(df) == 320


class TestNewestBarLevelsAndWeek52:
    """Every written row carries week52_pct; only the newest bar carries the volume-profile and
    Keltner levels, and an older row keeps the levels the Quant Scan wrote on its own date."""

    LEVELS = ("vp_poc", "vp_val", "vp_vah", "vp_entry_zone", "vp_exit_zone", "kc_z_score", "kc_entry_signal", "kc_exit_signal")

    @staticmethod
    def _df(n=320):
        df = _fake_ohlcv(n=n)
        df["Close"] = df["Close"] + np.sin(np.arange(n)) * 2.0
        df["High"] = df["Close"] * 1.01
        df["Low"] = df["Close"] * 0.98
        return df

    @staticmethod
    def _rows(ticker):
        conn = _db_module.get_connection()
        try:
            return {r["date"]: r for r in conn.execute(
                "SELECT * FROM quant_signals WHERE ticker = ? ORDER BY date", (ticker,)).fetchall()}
        finally:
            conn.close()

    def test_rebuild_writes_week52_on_every_row_and_levels_on_the_newest_only(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        ticker, df = "ZZREBUILDLVL", self._df()
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=TestRebuildQuantHistory._spy(df)):
            written = rebuild_quant_history(ticker, df, df.index[0].strftime("%Y-%m-%d"))
        rows = self._rows(ticker)
        newest = df.index[-1].strftime("%Y-%m-%d")

        assert written == len(rows) > 1
        assert all(row["week52_pct"] is not None for row in rows.values())
        assert rows[newest]["vp_poc"] is not None and rows[newest]["kc_z_score"] is not None
        assert rows[newest]["kc_entry_signal"] in (0, 1) and rows[newest]["kc_exit_signal"] in (0, 1)
        for date, row in rows.items():
            if date != newest:
                assert [row[column] for column in self.LEVELS] == [None] * len(self.LEVELS), date

    def test_historical_backfill_writes_week52_and_newest_levels(self):
        from ml.ml_backfill_engine import run_historical_backfill

        df = self._df()
        with (
            patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=TestRebuildQuantHistory._spy(df)),
            patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=df),
            patch("ml.ml_backfill_engine.time"),
        ):
            run_historical_backfill(["ZZBACKFILLW52"])
        rows = self._rows("ZZBACKFILLW52")
        newest = df.index[-1].strftime("%Y-%m-%d")
        assert rows and all(row["week52_pct"] is not None for row in rows.values())
        assert rows[newest]["vp_poc"] is not None
        assert [d for d, row in rows.items() if row["vp_poc"] is not None] == [newest]

    def test_a_rebuild_keeps_older_scan_levels_and_overwrites_the_newest_row(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        ticker, df = "ZZREBUILDLVL", self._df()
        dates = [d.strftime("%Y-%m-%d") for d in df.index]
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=TestRebuildQuantHistory._spy(df)):
            rebuild_quant_history(ticker, df, dates[0])
        conn = _db_module.get_connection()
        try:
            for date in (dates[-5], dates[-1]):
                conn.execute(
                    "UPDATE quant_signals SET vp_poc = -1.0, vp_val = -2.0, vp_vah = -3.0, kc_z_score = -9.5, "
                    "kc_entry_signal = 1, kc_exit_signal = 1 WHERE ticker = ? AND date = ?", (ticker, date))
            conn.commit()
        finally:
            conn.close()
        with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=TestRebuildQuantHistory._spy(df)):
            rebuild_quant_history(ticker, df, dates[-10])
        rows = self._rows(ticker)

        older = rows[dates[-5]]
        assert (older["vp_poc"], older["vp_val"], older["vp_vah"], older["kc_z_score"]) == (-1.0, -2.0, -3.0, -9.5)
        assert (older["kc_entry_signal"], older["kc_exit_signal"]) == (1, 1)
        newest = rows[dates[-1]]
        assert newest["vp_poc"] != -1.0 and newest["kc_z_score"] != -9.5
        assert newest["week52_pct"] is not None


def test_no_history_rows_are_computed_on_a_dead_quote():
    """The Quant Scan writes no row for such a ticker, so a backfill must not bring them back."""
    from ml.ml_backfill_engine import quant_history_records, spy_benchmark_frame

    index = pd.bdate_range("2024-01-01", periods=343)
    close = np.concatenate([100.0 + np.sin(np.arange(300)), np.full(40, 264.98), [451.86, 451.64, 635.75]])
    volume = np.concatenate([np.full(300, 1000.0), np.zeros(41), [111.0, 51.0]])
    df = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": volume}, index=index)
    spy = spy_benchmark_frame(pd.DataFrame({"Close": np.linspace(400.0, 500.0, 343)}, index=index))

    days = [record[1] for record in quant_history_records("HLTW.L", df, spy)]

    assert days and days[-1] == index[300].strftime("%Y-%m-%d")


@pytest.mark.restore_tables("system_notifications", "market_universe")
def test_the_default_list_samples_every_listing_but_gilts():
    from ml.ml_backfill_engine import get_target_tickers

    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("DELETE FROM market_universe")
        conn.executemany(
            "INSERT INTO market_universe (ticker, is_freetrade, freetrade_subtitle) VALUES (?, ?, ?)",
            [("ZZSHARE", 0, None), ("ZZGILT.L", 1, "Conventional gilt"), ("ZZGILTETF.L", 1, "UK govt debt ETF")],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()
    with patch("ml.ml_backfill_engine.DataEngine") as engine:
        engine.return_value.get_all_tickers.return_value = ["ZZHELD"]
        assert get_target_tickers() == ["ZZGILTETF.L", "ZZHELD", "ZZSHARE"]


@pytest.mark.restore_tables("system_notifications", "quant_signals", "score_history", "quant_scan_states")
class TestUnadjustedSplitRows:
    """Rows whose 252-bar lookback crosses an unadjusted reverse split are neither written nor kept."""

    @staticmethod
    def _split(n, at):
        df = _fake_ohlcv(n=n)
        df["Close"] = df["Close"] + np.sin(np.arange(n))
        df.iloc[:at, :4] /= 10.0
        df.iloc[at:, df.columns.get_loc("Volume")] /= 10.0
        df["High"], df["Low"] = df["Close"] * 1.01, df["Close"] * 0.98
        return df, [d.strftime("%Y-%m-%d") for d in df.index]

    @staticmethod
    def _seed(ticker, rows):
        conn = _db_module.get_connection()
        try:
            conn.executemany("INSERT INTO quant_signals (ticker, date, close_price, split_suspect) VALUES (?, ?, ?, ?)",
                             [(ticker, *row) for row in rows])
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _dates(ticker):
        conn = _db_module.get_connection()
        try:
            return {r["date"] for r in conn.execute("SELECT date FROM quant_signals WHERE ticker = ?", (ticker,))}
        finally:
            conn.close()

    def test_records_leave_out_the_252_bars_from_the_jump(self):
        from ml.ml_backfill_engine import quant_history_records

        df, dates = self._split(700, 300)
        days = [r[1] for r in quant_history_records("ZZSPLITREC", df, self._spy(df))]
        assert days == dates[252:300] + dates[552:]

    @staticmethod
    def _spy(df):
        return TestRebuildQuantHistory._spy(df)

    @pytest.mark.parametrize("job", ["backfill", "rebuild"])
    def test_stored_rows_are_deleted_even_when_no_row_can_be_written(self, job):
        from ml.ml_backfill_engine import rebuild_quant_history, run_historical_backfill

        df, dates = self._split(500, 250)
        ticker = "ZZSPLITDEL"
        self._seed(ticker, [(dates[249], 1.0, None), (dates[250], 1.0, None), (dates[260], 1.0, 0),
                            (dates[270], 1.0, 1), (dates[280], None, None), (dates[499], 1.0, None)])
        if job == "rebuild":
            assert rebuild_quant_history(ticker, df, dates[0], spy_df=self._spy(df)) == 0
        else:
            with patch("ml.ml_backfill_engine.download_spy_benchmark", return_value=self._spy(df)), \
                 patch("ml.ml_backfill_engine.load_or_fetch_daily_history", return_value=df), \
                 patch("ml.ml_backfill_engine.time"):
                run_historical_backfill([ticker])
        assert self._dates(ticker) == {dates[249], dates[270], dates[280]}

    def test_nothing_is_deleted_without_a_recognised_jump(self):
        from ml.ml_backfill_engine import rebuild_quant_history

        df = _fake_ohlcv(n=100)
        day = df.index[50].strftime("%Y-%m-%d")
        self._seed("ZZNOSPLIT", [(day, 1.0, None)])
        rebuild_quant_history("ZZNOSPLIT", df, day, spy_df=self._spy(df))
        assert self._dates("ZZNOSPLIT") == {day}
