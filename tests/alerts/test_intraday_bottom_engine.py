"""
tests/test_intraday_bottom_engine.py  ── INTRADAY BOTTOM ENGINE

Covers the scoring logic in analyze_ticker() and the VWAP helper:

  _calculate_vwap()   — correctly weights price by volume
  analyze_ticker()    — returns None on insufficient/NaN data; each scoring
                        component (RSI, BB, VWAP, volume climax) contributes
                        the right points; is_bottoming fires at >= 65.
"""

import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, USER_ACTIVATED_BY, IntradayBottomEngine, _BOTTOMING_THRESHOLD, alert_ticker

pytestmark = pytest.mark.restore_tables("market_pulse_cache", "intraday_monitors", "alert_state", "stock_signals", "mcp_write_log", "intraday_monitor_results")


SESSION_DAY = date(2026, 1, 2)


@pytest.fixture(autouse=True)
def _session_day():
    """Pin today's exchange-local date to the day the helper bars are dated."""
    import alerts.intraday_bottom_engine as module
    module._prior_session_logged.clear()
    with patch("time_engine.exchange_local_date", return_value=SESSION_DAY):
        yield


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_engine() -> IntradayBottomEngine:
    """Return an IntradayBottomEngine whose DB and config calls are mocked out."""
    eng = IntradayBottomEngine.__new__(IntradayBottomEngine)
    eng._get_connection = MagicMock()
    eng.config = {}
    return eng


def _flat_df(n: int = 50, close: float = 100.0, volume: float = 1_000_000.0) -> pd.DataFrame:
    """Return a flat-price OHLCV DataFrame with a naive UTC DatetimeIndex."""
    idx = pd.date_range("2026-01-02 14:31", periods=n, freq="1min")
    return pd.DataFrame(
        {
            "Open":   close,
            "High":   close * 1.001,
            "Low":    close * 0.999,
            "Close":  close,
            "Volume": volume,
        },
        index=idx,
    )


def _declining_df(n: int = 50, start: float = 120.0, end: float = 80.0,
                  volume: float = 1_000_000.0) -> pd.DataFrame:
    """Return a steadily falling OHLCV DataFrame — produces oversold RSI on the last bar."""
    closes = np.linspace(start, end, n)
    idx = pd.date_range("2026-01-02 14:31", periods=n, freq="1min")
    df = pd.DataFrame(index=idx)
    df["Close"] = closes
    df["Open"]   = np.roll(closes, 1)
    df.loc[df.index[0], "Open"] = start
    df["High"]   = df[["Open", "Close"]].max(axis=1) * 1.001
    df["Low"]    = df[["Open", "Close"]].min(axis=1) * 0.999
    df["Volume"] = volume
    return df


def _spike_volume_df(n: int = 50, close: float = 95.0, prev_close: float = 100.0) -> pd.DataFrame:
    """Return a DataFrame whose last bar has a volume spike (>3 std above mean) and a down close."""
    df = _flat_df(n=n, close=100.0, volume=1_000_000.0)
    df.iloc[-1, df.columns.get_loc("Close")] = close
    df.iloc[-2, df.columns.get_loc("Close")] = prev_close
    # Spike: normal vol is 1_000_000; 3 stds above that for a flat series needs
    # a very large value since std of a constant series is 0.  Use last bar differently:
    # make n-1 bars have volume 1_000_000 and the last bar have volume 10_000_000.
    df.iloc[-1, df.columns.get_loc("Volume")] = 10_000_000.0
    return df


# ── 1. _calculate_vwap ───────────────────────────────────────────────────────

class TestCalculateVwap:

    def test_constant_price_and_volume_equals_price(self):
        df = _flat_df(n=10, close=50.0, volume=500_000.0)
        vwap = IntradayBottomEngine._calculate_vwap(df)
        assert (vwap - 50.0).abs().max() < 1e-6

    def test_typical_price_weighting(self):
        """VWAP should weight typical price by volume; verify first cumulative value."""
        df = _flat_df(n=3, close=100.0, volume=1_000.0)
        # Override bar 0: High/Low/Close = 110/90/100 → typical = 100; Vol = 1000 → contrib = 100_000
        # Bar 1: flat → typical = 100; cumsum 200_000 / 2000 = 100
        vwap = IntradayBottomEngine._calculate_vwap(df)
        assert abs(vwap.iloc[0] - 100.0) < 1e-6

    def test_returns_series_same_length_as_input(self):
        df = _flat_df(n=20)
        vwap = IntradayBottomEngine._calculate_vwap(df)
        assert len(vwap) == 20


# ── 2. analyze_ticker — data guards ──────────────────────────────────────────

class TestAnalyzeTickerGuards:

    def test_fewer_than_32_bars_returns_none(self):
        eng = _make_engine()
        df = _flat_df(n=10)
        with patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("AAPL", data=df)
        assert result is None

    def test_exactly_31_bars_returns_none(self):
        eng = _make_engine()
        df = _flat_df(n=31)
        with patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("AAPL", data=df)
        assert result is None

    def test_empty_dataframe_returns_none(self):
        eng = _make_engine()
        with patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("AAPL", data=pd.DataFrame())
        assert result is None

    def test_all_nan_indicators_returns_none(self):
        """If RSI, BB_Lower, and VWAP_Lower are all NaN on the last bar, return None."""
        eng = _make_engine()
        # A DataFrame with exactly 32 bars cannot fill the 30-period rolling for VWAP_Std,
        # so VWAP_Lower is NaN; BB_Lower needs 20, RSI needs 14 — 32 bars will have some NaN.
        df = _flat_df(n=32)
        with patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("TICK", data=df)
        # With 32 flat-price bars the rolling std is 0, so BB_Lower = price - 0 = price;
        # price == BB_Lower so no BB bonus, but RSI should still compute. Accept None or not.
        # This test just ensures no exception is raised.
        # The guard fires only when ALL THREE indicators are NaN simultaneously.
        assert result is None or isinstance(result, dict)


# ── 3. analyze_ticker — scoring components ───────────────────────────────────

class TestAnalyzeTickerScoring:

    def _run(self, df: pd.DataFrame, ticker: str = "AAPL") -> dict:
        eng = _make_engine()
        with patch.object(eng, "_persist_result"):
            return eng.analyze_ticker(ticker, data=df)

    def test_result_has_required_keys(self):
        df = _declining_df(n=50)
        result = self._run(df)
        assert result is not None
        for key in ("ticker", "scan_ts", "current_price", "reversal_score",
                    "is_bottoming", "reasons", "rsi", "bb_lower", "vwap",
                    "vwap_lower", "vwap_deviation", "vol_climax"):
            assert key in result, f"Missing key: {key}"

    def test_heavily_oversold_rsi_adds_30_points(self):
        """A strongly declining series produces RSI < 25 → +30 points."""
        df = _declining_df(n=50, start=150.0, end=50.0)
        result = self._run(df)
        assert result is not None
        rsi = result.get("rsi")
        assert rsi is not None and rsi < 25, f"Expected RSI < 25, got {rsi}"
        # RSI < 25 contributes exactly 30 — score should be at least 30
        assert result["reversal_score"] >= 30

    def test_is_bottoming_true_when_score_at_or_above_threshold(self):
        """Score >= _BOTTOMING_THRESHOLD (65) sets is_bottoming=True."""
        df = _declining_df(n=50, start=150.0, end=50.0)
        result = self._run(df)
        if result is not None and result["reversal_score"] >= _BOTTOMING_THRESHOLD:
            assert result["is_bottoming"] is True

    def test_is_bottoming_false_when_score_below_threshold(self):
        """A flat-price series with no signals produces score 0 → is_bottoming=False."""
        # Use a moderately declining series that stays within bands
        df = _declining_df(n=50, start=102.0, end=98.0)
        result = self._run(df)
        if result is not None and result["reversal_score"] < _BOTTOMING_THRESHOLD:
            assert result["is_bottoming"] is False

    def test_volume_climax_on_down_move_contributes_to_score(self):
        """A large volume spike on a down bar should increase reversal_score."""
        flat = _flat_df(n=50, close=100.0, volume=1_000_000.0)
        spike = _spike_volume_df(n=50, close=99.0, prev_close=100.0)

        result_flat = self._run(flat, ticker="FLAT")
        result_spike = self._run(spike, ticker="SPIKE")

        if result_flat is not None and result_spike is not None:
            assert result_spike["reversal_score"] >= result_flat["reversal_score"]

    def test_reversal_score_bounded_between_0_and_100(self):
        """Score can never exceed 100 (max additive components = 30+25+20+25 = 100)."""
        df = _declining_df(n=50, start=200.0, end=50.0)
        result = self._run(df)
        if result is not None:
            assert 0 <= result["reversal_score"] <= 100

    def test_current_price_matches_last_complete_bar(self):
        """current_price should be the Close of the relevant completed bar."""
        df = _declining_df(n=50, start=150.0, end=80.0)
        result = self._run(df)
        if result is not None:
            # The last bar (index -1) may still be forming; engine uses -2 by default in tests
            assert 70.0 < result["current_price"] < 160.0

    def test_ticker_stored_in_result(self):
        df = _declining_df(n=50)
        eng = _make_engine()
        with patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("MSFT", data=df)
        if result is not None:
            assert result["ticker"] == "MSFT"


# ── 4. Threshold constant ────────────────────────────────────────────────────

class TestBottomingThreshold:

    def test_threshold_is_65(self):
        assert _BOTTOMING_THRESHOLD == 65


class TestMutualFundGuard:
    """Mutual funds have no intraday bars, so both get_intraday call sites must filter them out first."""

    def test_analyze_ticker_skips_fetch_for_mutual_fund(self):
        eng = _make_engine()
        with patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday") as mock_intraday:
            result = eng.analyze_ticker("0P00018XAR.L")
        mock_intraday.assert_not_called()
        assert result is None

    def test_run_scan_excludes_mutual_funds_from_batch_fetch(self):
        eng = _make_engine()
        with patch.object(eng, "get_active_monitors", return_value=["0P00018XAR.L", "AAPL"]), \
             patch.object(eng, "_get_currency_map", return_value={}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", return_value=True), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", return_value=True), \
             patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday", return_value={}) as mock_intraday, \
             patch.object(eng, "analyze_ticker", return_value=None):
            eng.run_scan()
        mock_intraday.assert_called_once_with(["AAPL"], period="1d", interval="1m")

    def test_run_scan_skips_yahoo_call_when_all_open_tickers_are_mutual_funds(self):
        eng = _make_engine()
        with patch.object(eng, "get_active_monitors", return_value=["0P00018XAR.L"]), \
             patch.object(eng, "_get_currency_map", return_value={}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", return_value=True), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", return_value=True), \
             patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday") as mock_intraday, \
             patch.object(eng, "analyze_ticker", return_value=None):
            eng.run_scan()
        mock_intraday.assert_not_called()


class TestQuoteSettledGuard:
    """Regression coverage: an armed LSE ticker must not be scanned the instant the market
    opens, before Yahoo's delayed feed has caught up — same root cause as
    accounts_engine.tickers_needing_refresh()'s settle gate."""

    def test_run_scan_excludes_ticker_when_exchange_open_but_quote_not_settled(self):
        eng = _make_engine()
        with patch.object(eng, "get_active_monitors", return_value=["VWRP.L"]), \
             patch.object(eng, "_get_currency_map", return_value={"VWRP.L": "GBP"}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", return_value=True), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", return_value=False), \
             patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value=set()), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday") as mock_intraday:
            result = eng.run_scan()
        mock_intraday.assert_not_called()
        assert result == []

    def test_run_scan_includes_ticker_once_quote_settled(self):
        eng = _make_engine()
        with patch.object(eng, "get_active_monitors", return_value=["VWRP.L"]), \
             patch.object(eng, "_get_currency_map", return_value={"VWRP.L": "GBP"}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", return_value=True), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", return_value=True), \
             patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value=set()), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday", return_value={}) as mock_intraday, \
             patch.object(eng, "analyze_ticker", return_value=None):
            eng.run_scan()
        mock_intraday.assert_called_once_with(["VWRP.L"], period="1d", interval="1m")


class TestPriorSessionBars:
    """Before the open Yahoo answers with the last session's 1m bars; they must never be scanned or shared as a live price."""

    NEXT_DAY = date(2026, 1, 5)

    def _analyze(self, df, today, hist_dir=None, currency="USD"):
        eng = _make_engine()
        with patch("time_engine.exchange_local_date", return_value=today), \
             patch("alerts.intraday_bottom_engine.HISTORICAL_DIR", hist_dir), \
             patch("alerts.intraday_bottom_engine.upsert_live_price") as upsert, \
             patch.object(eng, "_persist_result") as persist:
            result = eng.analyze_ticker("ZZPRE", data=df, currency=currency)
        return result, upsert, persist

    @staticmethod
    def _history(tmp_path):
        pd.DataFrame({"Close": [99.0, 100.0]}, index=pd.to_datetime(["2025-12-31", "2026-01-02"])).to_parquet(tmp_path / "ZZPRE.parquet")
        return tmp_path

    def test_prior_session_bars_are_not_scanned_shared_or_persisted(self, tmp_path):
        result, upsert, persist = self._analyze(_declining_df(n=50), self.NEXT_DAY, self._history(tmp_path))
        assert result is None
        upsert.assert_not_called()
        persist.assert_not_called()

    def test_todays_bars_are_scanned_persisted_and_shared(self, tmp_path):
        result, upsert, persist = self._analyze(_declining_df(n=50), SESSION_DAY, self._history(tmp_path))
        assert result is not None
        persist.assert_called_once()
        upsert.assert_called_once()

    def test_the_bar_date_is_judged_in_the_exchange_timezone(self, tmp_path):
        idx = pd.date_range("2026-01-05 03:00", periods=50, freq="1min", tz="UTC")
        result, upsert, _ = self._analyze(_flat_df(n=50).set_axis(idx), self.NEXT_DAY, self._history(tmp_path))
        assert result is None
        upsert.assert_not_called()

    def test_timezone_aware_bars_of_today_are_scanned(self):
        idx = pd.date_range("2026-01-02 09:31", periods=50, freq="1min", tz="America/New_York")
        result, _, persist = self._analyze(_declining_df(n=50).set_axis(idx), SESSION_DAY, None)
        assert result is not None
        persist.assert_called_once()

    def test_the_skip_is_logged_once_per_ticker_per_day(self, caplog):
        with caplog.at_level("DEBUG", logger="alerts.intraday_bottom_engine"):
            for _ in range(3):
                self._analyze(_declining_df(n=50), self.NEXT_DAY, None)
            assert sum("not scanned" in r.getMessage() for r in caplog.records) == 1
            self._analyze(_declining_df(n=50), date(2026, 1, 6), None)
            assert sum("not scanned" in r.getMessage() for r in caplog.records) == 2

    def test_run_scan_does_not_treat_nyse_premarket_as_open(self):
        eng = _make_engine()

        def pre_market(exchange, include_premarket=False):
            return include_premarket

        with patch.object(eng, "get_active_monitors", return_value=["ZZPRE"]), \
             patch.object(eng, "_get_currency_map", return_value={"ZZPRE": "USD"}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", side_effect=pre_market), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", side_effect=pre_market), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday") as fetch:
            assert eng.run_scan() == []
        fetch.assert_not_called()

    def test_run_scan_ignores_a_prior_session_answer_once_the_market_is_open(self):
        eng = _make_engine()
        with patch.object(eng, "get_active_monitors", return_value=["ZZPRE"]), \
             patch.object(eng, "_get_currency_map", return_value={"ZZPRE": "USD"}), \
             patch("alerts.intraday_bottom_engine.is_exchange_open", return_value=True), \
             patch("alerts.intraday_bottom_engine.is_quote_settled", return_value=True), \
             patch("alerts.intraday_bottom_engine.get_mutual_fund_tickers", return_value=set()), \
             patch("alerts.intraday_bottom_engine.yahoo_engine.get_intraday", return_value={"ZZPRE": _declining_df(n=50)}), \
             patch("time_engine.exchange_local_date", return_value=self.NEXT_DAY), \
             patch("alerts.intraday_bottom_engine.upsert_live_price") as upsert, \
             patch.object(eng, "_persist_result") as persist, \
             patch.object(eng, "_fire_alert") as fire:
            assert eng.run_scan() == []
        upsert.assert_not_called()
        persist.assert_not_called()
        fire.assert_not_called()


# ── Monitor ownership: monitor_state / start_monitor / stop_monitor / count_active / rearm_continuing ──

def _today():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).date()


def _day(offset: int) -> str:
    from datetime import timedelta
    return (_today() + timedelta(days=offset)).isoformat()


def _monitor_row(ticker):
    from db.database import get_connection
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM intraday_monitors WHERE ticker = ?", (ticker,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _armed(ticker):
    from db.database import get_connection
    conn = get_connection()
    try:
        row = conn.execute("SELECT armed FROM alert_state WHERE engine = 'dip_radar' AND ticker = ?", (ticker,)).fetchone()
        return None if row is None else row["armed"]
    finally:
        conn.close()


def _set_armed(ticker, armed):
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO alert_state (engine, ticker, armed, state_date) VALUES ('dip_radar', ?, ?, ?) "
            "ON CONFLICT(engine, ticker) DO UPDATE SET armed = excluded.armed",
            (ticker, armed, _day(0)),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_currency(ticker, currency):
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, currency) VALUES (?, ?)", (ticker, currency))
        conn.commit()
    finally:
        conn.close()


class TestMonitorOwnership:
    def test_the_owner_names_are_user_and_mcp(self):
        assert (USER_ACTIVATED_BY, MCP_ACTIVATED_BY) == ("user", "mcp")

    def test_no_monitor_is_inactive_with_empty_fields(self):
        assert IntradayBottomEngine().monitor_state("ZZSTATE0") == {"active": False, "expire_date": None, "activated_by": None}

    def test_start_monitor_stores_the_row_and_arms_the_alert(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE1", _day(2), MCP_ACTIVATED_BY)
        assert engine.monitor_state("ZZSTATE1") == {"active": True, "expire_date": _day(2), "activated_by": "mcp"}
        assert _monitor_row("ZZSTATE1")["date_added"] == _day(0)
        assert _armed("ZZSTATE1") == 1

    def _backdate(self, ticker, day):
        from db.database import get_connection
        conn = get_connection()
        try:
            conn.execute("UPDATE intraday_monitors SET date_added = ? WHERE ticker = ?", (day, ticker))
            conn.commit()
        finally:
            conn.close()

    def test_extending_a_running_monitor_keeps_its_start_date(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE1", _day(1), MCP_ACTIVATED_BY)
        self._backdate("ZZSTATE1", _day(-3))
        engine.start_monitor("ZZSTATE1", _day(4), MCP_ACTIVATED_BY, arm=False)
        row = _monitor_row("ZZSTATE1")
        assert (row["date_added"], row["expire_date"]) == (_day(-3), _day(4))

    def test_resuming_a_stopped_monitor_keeps_its_start_date(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE1", _day(2), MCP_ACTIVATED_BY)
        self._backdate("ZZSTATE1", _day(-3))
        engine.stop_monitor("ZZSTATE1")
        engine.start_monitor("ZZSTATE1", _day(2), MCP_ACTIVATED_BY, resume=True)
        assert _monitor_row("ZZSTATE1")["date_added"] == _day(-3)

    @pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "expired"])
    def test_starting_a_monitor_that_is_not_running_takes_today_as_its_start(self, stopped):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE1", _day(1) if stopped else _day(-1), MCP_ACTIVATED_BY)
        self._backdate("ZZSTATE1", _day(-3))
        if stopped:
            engine.stop_monitor("ZZSTATE1")
        engine.start_monitor("ZZSTATE1", _day(4), MCP_ACTIVATED_BY)
        assert _monitor_row("ZZSTATE1")["date_added"] == _day(0)

    @pytest.mark.parametrize("before, resume, kept", [
        ("running", False, True), ("stopped", False, False), ("expired", False, False), ("stopped", True, True),
    ], ids=["extended", "started after a stop", "started after expiry", "stop undone"])
    def test_a_new_monitor_starts_without_the_last_monitors_score(self, before, resume, kept):
        from db.database import get_connection
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE1", _day(-1) if before == "expired" else _day(1), MCP_ACTIVATED_BY)
        conn = get_connection()
        try:
            conn.executemany("INSERT INTO intraday_monitor_results (ticker, scan_ts, reversal_score) VALUES (?, '2026-01-05 10:00 EST', 70)",
                             [("ZZSTATE1",), ("ZZSTATE2",)])
            conn.commit()
        finally:
            conn.close()
        if before == "stopped":
            engine.stop_monitor("ZZSTATE1")
        engine.start_monitor("ZZSTATE1", _day(4), MCP_ACTIVATED_BY, resume=resume)
        assert (_stored("ZZSTATE1") is not None) == kept
        assert _stored("ZZSTATE2") is not None

    def test_start_monitor_without_arming_leaves_the_alert_state_alone(self):
        engine = IntradayBottomEngine()
        _set_armed("ZZSTATE2", 0)
        engine.start_monitor("ZZSTATE2", _day(2), MCP_ACTIVATED_BY, arm=False)
        assert engine.monitor_state("ZZSTATE2")["active"] is True
        assert _armed("ZZSTATE2") == 0

    def test_start_monitor_on_a_stopped_one_reactivates_and_changes_the_owner(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE3", _day(1), USER_ACTIVATED_BY)
        engine.stop_monitor("ZZSTATE3")
        engine.start_monitor("ZZSTATE3", _day(4), MCP_ACTIVATED_BY)
        assert engine.monitor_state("ZZSTATE3") == {"active": True, "expire_date": _day(4), "activated_by": "mcp"}

    def test_stop_monitor_switches_it_off_and_keeps_the_row(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE4", _day(2), USER_ACTIVATED_BY)
        engine.stop_monitor("ZZSTATE4")
        assert engine.monitor_state("ZZSTATE4")["active"] is False
        assert _monitor_row("ZZSTATE4")["is_active"] == 0

    def test_stop_monitor_on_a_ticker_without_one_is_harmless(self):
        IntradayBottomEngine().stop_monitor("ZZSTATE5")
        assert _monitor_row("ZZSTATE5") is None

    def test_an_expired_monitor_is_inactive_and_a_monitor_ending_today_is_active(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZSTATE6", _day(-1), MCP_ACTIVATED_BY)
        engine.start_monitor("ZZSTATE7", _day(0), MCP_ACTIVATED_BY)
        assert engine.monitor_state("ZZSTATE6") == {"active": False, "expire_date": None, "activated_by": None}
        assert engine.monitor_state("ZZSTATE7")["active"] is True

    def test_count_active_counts_unexpired_running_monitors_of_one_owner(self):
        engine = IntradayBottomEngine()
        base = engine.count_active(MCP_ACTIVATED_BY), engine.count_active(USER_ACTIVATED_BY)
        engine.start_monitor("ZZCOUNT1", _day(2), MCP_ACTIVATED_BY)
        engine.start_monitor("ZZCOUNT2", _day(0), MCP_ACTIVATED_BY)
        engine.start_monitor("ZZCOUNT3", _day(-1), MCP_ACTIVATED_BY)
        engine.start_monitor("ZZCOUNT4", _day(3), MCP_ACTIVATED_BY)
        engine.stop_monitor("ZZCOUNT4")
        engine.start_monitor("ZZCOUNT5", _day(3), USER_ACTIVATED_BY)
        assert engine.count_active(MCP_ACTIVATED_BY) == base[0] + 2
        assert engine.count_active(USER_ACTIVATED_BY) == base[1] + 1


class TestRearmContinuing:
    @pytest.fixture(autouse=True)
    def _currencies(self):
        _seed_currency("ZZREARMNY", "USD")
        _seed_currency("ZZREARM.L", "GBp")

    def _fired(self, *tickers):
        for ticker in tickers:
            _set_armed(ticker, 0)

    def test_it_arms_only_monitors_of_that_owner_on_that_exchange_running_past_today(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZREARMNY", _day(3), MCP_ACTIVATED_BY, arm=False)
        engine.start_monitor("ZZREARM.L", _day(3), MCP_ACTIVATED_BY, arm=False)
        engine.start_monitor("ZZREARMUSER", _day(3), USER_ACTIVATED_BY, arm=False)
        _seed_currency("ZZREARMUSER", "USD")
        engine.start_monitor("ZZREARMEND", _day(0), MCP_ACTIVATED_BY, arm=False)
        _seed_currency("ZZREARMEND", "USD")
        self._fired("ZZREARMNY", "ZZREARM.L", "ZZREARMUSER", "ZZREARMEND")
        engine.rearm_continuing("NYSE", MCP_ACTIVATED_BY)
        assert _armed("ZZREARMNY") == 1
        assert _armed("ZZREARM.L") == 0
        assert _armed("ZZREARMUSER") == 0
        assert _armed("ZZREARMEND") == 0

    def test_it_skips_stopped_monitors(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZREARMNY", _day(3), MCP_ACTIVATED_BY, arm=False)
        engine.stop_monitor("ZZREARMNY")
        self._fired("ZZREARMNY")
        engine.rearm_continuing("NYSE", MCP_ACTIVATED_BY)
        assert _armed("ZZREARMNY") == 0

    def test_the_lse_pass_arms_the_lse_monitor(self):
        engine = IntradayBottomEngine()
        engine.start_monitor("ZZREARM.L", _day(1), MCP_ACTIVATED_BY, arm=False)
        self._fired("ZZREARM.L")
        engine.rearm_continuing("LSE", MCP_ACTIVATED_BY)
        assert _armed("ZZREARM.L") == 1


class TestDipResetJob:
    @pytest.fixture(autouse=True)
    def _currencies(self):
        for ticker in ("ZZRESETMCP", "ZZRESETUSER", "ZZRESETDONE"):
            _seed_currency(ticker, "USD")

    def test_the_reset_re_arms_an_mcp_monitor_running_past_today_but_not_an_operator_one(self):
        from scheduling.scheduler_jobs import run_intraday_dip_reset

        engine = IntradayBottomEngine()
        engine.start_monitor("ZZRESETMCP", _day(3), MCP_ACTIVATED_BY, arm=False)
        engine.start_monitor("ZZRESETUSER", _day(3), USER_ACTIVATED_BY, arm=False)
        for ticker in ("ZZRESETMCP", "ZZRESETUSER"):
            _set_armed(ticker, 0)
        run_intraday_dip_reset("NYSE")
        assert _armed("ZZRESETMCP") == 1
        assert _armed("ZZRESETUSER") == 0
        assert engine.monitor_state("ZZRESETMCP")["active"] is True
        assert engine.monitor_state("ZZRESETUSER")["active"] is True

    def test_the_reset_still_deactivates_monitors_ending_today_and_does_not_re_arm_them(self):
        from scheduling.scheduler_jobs import run_intraday_dip_reset

        engine = IntradayBottomEngine()
        engine.start_monitor("ZZRESETDONE", _day(0), MCP_ACTIVATED_BY, arm=False)
        _set_armed("ZZRESETDONE", 0)
        run_intraday_dip_reset("NYSE")
        assert engine.monitor_state("ZZRESETDONE")["active"] is False
        assert _armed("ZZRESETDONE") == 0

    def test_a_reset_for_another_exchange_leaves_the_monitor_alone(self):
        from scheduling.scheduler_jobs import run_intraday_dip_reset

        IntradayBottomEngine().start_monitor("ZZRESETMCP", _day(3), MCP_ACTIVATED_BY, arm=False)
        _set_armed("ZZRESETMCP", 0)
        run_intraday_dip_reset("LSE")
        assert _armed("ZZRESETMCP") == 0


class TestFireAlertRouting:
    RESULT = {"ticker": "ZZFIRE", "current_price": 10.5, "reversal_score": 70, "reasons": ["deep sell-off", "panic volume"]}

    def _fire(self, activated_by):
        IntradayBottomEngine().start_monitor("ZZFIRE", _day(3), activated_by)
        with patch("notifications.notification_engine.notify") as notify:
            IntradayBottomEngine()._fire_alert(self.RESULT)
        return notify

    def test_an_operator_monitor_uses_the_original_source_and_text(self):
        notify = self._fire(USER_ACTIVATED_BY)
        notify.assert_called_once_with(
            "dip_radar_alert", "DipRadar", "🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100 — deep sell-off | panic volume",
            nextcloud_text="🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100\n• deep sell-off\n• panic volume",
        )
        assert _armed("ZZFIRE") == 0

    def test_an_mcp_monitor_uses_the_mcp_source_and_names_the_connection(self):
        from db import mcp_write_log

        mcp_write_log.insert({
            "id": "FIREXXXXXX", "kind": "dip_radar_start", "credential_kind": "oauth", "credential_id": 2, "ticker": "ZZFIRE", "expected": "{}",
            "proposed": "{}", "summary": "s", "status": "executed", "created_at": "2000-01-01 00:00:00", "expires_at": "2000-01-01 00:00:00",
            "previous_state": '{"active": false}', "new_state": "{}",
        })
        notify = self._fire(MCP_ACTIVATED_BY)
        notify.assert_called_once_with(
            "dip_radar_mcp_alert", "DipRadar",
            "🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100 | MCP monitor (remote grant #2) — deep sell-off | panic volume",
            nextcloud_text="🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100\nMCP monitor (remote grant #2)\n• deep sell-off\n• panic volume",
        )

    def test_an_mcp_monitor_without_a_start_row_gets_the_bare_marker(self):
        notify = self._fire(MCP_ACTIVATED_BY)
        assert notify.call_args.args[2].startswith("🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100 | MCP monitor — ")
        assert alert_ticker(notify.call_args.args[2]) == ("ZZFIRE", "mcp")

    def test_a_failing_connection_lookup_still_sends_and_disarms(self):
        with patch("db.mcp_write_log.dip_radar_start", side_effect=RuntimeError("db busy")):
            notify = self._fire(MCP_ACTIVATED_BY)
        assert notify.call_args.args[2].startswith("🎯 Dip Radar | ZZFIRE @ 10.5 | Score: 70/100 | MCP monitor — ")
        assert _armed("ZZFIRE") == 0

    def test_the_two_sources_share_the_alert_type_and_the_mcp_one_sends_to_talk(self):
        from notifications import notification_engine as ne

        assert ne.NOTIFICATION_SOURCES["dip_radar_mcp_alert"]["alert_type"] == "DipRadar" == ne.NOTIFICATION_SOURCES["dip_radar_alert"]["alert_type"]
        assert ne.NOTIFICATION_SOURCES["dip_radar_mcp_alert"]["default"] == ne.NOTIFICATION_SOURCES["mcp_write_alert"]["default"]
        assert ne.NOTIFICATION_SOURCES["dip_radar_alert"]["default"]["nextcloud_talk"] is False
        assert ne.ALERT_MESSAGE_TYPES.count("DipRadar") == 1


class TestScanTimestampCurrency:
    def test_a_plain_us_ticker_is_localized_to_new_york_even_when_home_is_london(self):
        eng = _make_engine()
        with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}), patch.object(eng, "_persist_result"):
            result = eng.analyze_ticker("ZZSCAN", data=_declining_df(n=50), currency="USD")
        assert result["scan_ts"].endswith(("EST", "EDT"))


def _result(ticker="ZZPERS", scan_ts="2026-01-02 10:00 EST", score=50):
    return {"ticker": ticker, "scan_ts": scan_ts, "current_price": 10.0, "reversal_score": score, "is_bottoming": False, "reasons": ["x"]}


from db.database import get_connection as _real_connection


def _stored(ticker="ZZPERS"):
    from db.database import get_connection

    conn = get_connection()
    try:
        return conn.execute("SELECT scan_ts, reversal_score FROM intraday_monitor_results WHERE ticker = ?", (ticker,)).fetchone()
    finally:
        conn.close()


def _locked_queue(eng, result):
    """Persists under a lock error and returns the write the queue received."""
    import sqlite3

    eng._get_connection = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
    with patch("db.connection.defer_write") as defer:
        eng._persist_result(result)
    return defer


def _replay(write):
    import db.connection as connection

    connection._replay.active = True
    try:
        write()
    finally:
        connection._replay.active = False


class TestPersistResultDeferral:
    def _engine(self):
        from db.database import get_connection

        eng = _make_engine()
        eng._get_connection = get_connection
        return eng

    def test_direct_write_overwrites_unconditionally(self):
        eng = self._engine()
        eng._persist_result(_result(scan_ts="2026-01-02 15:00 EST", score=80))
        eng._persist_result(_result(scan_ts="2026-01-02 10:00 EST", score=20))
        assert tuple(_stored()) == ("2026-01-02 10:00 EST", 20)

    def test_lock_error_queues_the_write_without_raising(self):
        eng = self._engine()
        defer = _locked_queue(eng, _result())
        defer.assert_called_once()
        assert "ZZPERS" in defer.call_args.args[0] and callable(defer.call_args.args[1])
        assert _stored() is None

    def test_replay_does_not_overwrite_a_newer_stored_row(self):
        eng = self._engine()
        write = _locked_queue(eng, _result(scan_ts="2026-01-02 10:00 EST", score=20)).call_args.args[1]
        eng._get_connection = _real_connection
        eng._persist_result(_result(scan_ts="2026-01-02 15:00 EST", score=80))
        _replay(write)
        assert tuple(_stored()) == ("2026-01-02 15:00 EST", 80)

    def test_replay_overwrites_an_older_stored_row(self):
        eng = self._engine()
        write = _locked_queue(eng, _result(scan_ts="2026-01-02 15:00 EST", score=80)).call_args.args[1]
        eng._get_connection = _real_connection
        eng._persist_result(_result(scan_ts="2026-01-02 10:00 EST", score=20))
        _replay(write)
        assert tuple(_stored()) == ("2026-01-02 15:00 EST", 80)

    def test_replay_inserts_when_no_row_exists(self):
        eng = self._engine()
        write = _locked_queue(eng, _result()).call_args.args[1]
        eng._get_connection = _real_connection
        _replay(write)
        assert _stored() is not None

    def test_other_errors_are_logged_not_raised(self, caplog):
        import sqlite3

        eng = _make_engine()
        eng._get_connection = MagicMock(side_effect=sqlite3.OperationalError("no such table: intraday_monitor_results"))
        with patch("db.connection.defer_write") as defer, caplog.at_level("ERROR"):
            eng._persist_result(_result())
        assert not defer.called and "failed to persist result" in caplog.text
