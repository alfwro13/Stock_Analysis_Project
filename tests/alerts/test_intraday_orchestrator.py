"""
tests/alerts/test_intraday_orchestrator.py  ── INTRADAY ORCHESTRATOR

Covers the pure helper function that had no tests:

  build_stock_url()  — port appended for IP/localhost, dropped for domain names,
                       no double-port when base already contains one
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import time_engine
from db.database import create_account, get_connection, get_performance_cache
from db.helpers import get_intraday_volume_coverage, save_intraday_volume_coverage
from alerts.intraday_orchestrator import IntradayOrchestrator, build_stock_url
from ml.anomaly_engine import AnomalyEngine

pytestmark = [pytest.mark.restore_tables("account_benchmark_tickers", "account_performance_cache", "alert_state", "asset_profiles", "intraday_volume_coverage", "stock_signals", "system_notifications", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]


@pytest.fixture(autouse=True)
def _clear_coverage_attempts():
    from alerts import intraday_orchestrator
    intraday_orchestrator._coverage_attempted.clear()
    yield
    intraday_orchestrator._coverage_attempted.clear()


# ── build_stock_url ───────────────────────────────────────────────────────────

class TestBuildStockUrl:

    def test_localhost_without_port_appends_port(self):
        url = build_stock_url("http://localhost", 8090, "AAPL")
        assert url == "http://localhost:8090/stock/AAPL"

    def test_localhost_with_port_already_in_base_does_not_double(self):
        url = build_stock_url("http://localhost:8090", 8090, "AAPL")
        assert url == "http://localhost:8090/stock/AAPL"

    def test_ip_address_without_port_appends_port(self):
        url = build_stock_url("http://192.0.2.10", 8090, "MSFT")
        assert url == "http://192.0.2.10:8090/stock/MSFT"

    def test_ip_address_with_port_already_in_base_does_not_double(self):
        url = build_stock_url("http://192.0.2.10:8090", 8090, "MSFT")
        assert url == "http://192.0.2.10:8090/stock/MSFT"

    def test_domain_name_no_port_appended(self):
        url = build_stock_url("https://stocks.example.com", 8090, "TSLA")
        assert url == "https://stocks.example.com/stock/TSLA"

    def test_domain_name_trailing_slash_stripped(self):
        url = build_stock_url("https://stocks.example.com/", 8090, "TSLA")
        assert url == "https://stocks.example.com/stock/TSLA"

    def test_ticker_included_in_path(self):
        url = build_stock_url("http://localhost", 8090, "NVDA")
        assert "/stock/NVDA" in url

    def test_lse_ticker_with_dot(self):
        url = build_stock_url("http://localhost", 8090, "BARC.L")
        assert url.endswith("/stock/BARC.L")


# ── _settled_close ────────────────────────────────────────────────────────────

class TestSettledClose:
    """Yahoo's 5m intraday feed returns the still-forming current bucket as its last row; using
    it directly as "current price" can catch a transient print that revises substantially once
    the bucket finishes filling. _settled_close() falls back to the prior, fully-closed bar
    whenever the last bar's own bucket hasn't finished yet."""

    def _bars(self, closes, minutes_ago_last):
        now = pd.Timestamp.now(tz=timezone.utc)
        idx = [now - pd.Timedelta(minutes=minutes_ago_last + 5 * (len(closes) - 1 - i)) for i in range(len(closes))]
        return pd.DataFrame({"Close": closes}, index=pd.DatetimeIndex(idx))

    def test_still_forming_last_bar_falls_back_to_prior_close(self):
        df = self._bars([100.0, 105.0], minutes_ago_last=1)
        assert IntradayOrchestrator()._settled_close(df) == 100.0

    def test_settled_last_bar_used_directly(self):
        df = self._bars([100.0, 105.0], minutes_ago_last=6)
        assert IntradayOrchestrator()._settled_close(df) == 105.0

    def test_single_row_has_no_fallback(self):
        df = self._bars([100.0], minutes_ago_last=1)
        assert IntradayOrchestrator()._settled_close(df) == 100.0


class TestCorporateActionToday:
    """A split today, or a dividend that makes up at least half of the fall, holds back the crash alert; a day without any answer is asked again, never remembered as "none"."""

    @staticmethod
    def _ask(answers):
        from data_sources.types import Fetched
        from alerts import intraday_orchestrator as module

        today = pd.Timestamp(datetime.now(timezone.utc).date())
        frames = {
            "today": pd.DataFrame({"Stock Splits": [4.0]}, index=[today]), "today_local": pd.DataFrame({"Stock Splits": [4.0]}, index=[today.tz_localize("Europe/London")]),
            "old": pd.DataFrame({"Dividends": [0.5]}, index=[today - pd.Timedelta(days=30)]), "empty": pd.DataFrame(),
        }
        replies = [None if a is None else Fetched(value=frames[a], source="lsedata", fetched_at=0.0) for a in answers]
        with patch.object(module.router, "get", side_effect=replies) as get:
            orchestrator = IntradayOrchestrator()
            found = [bool(orchestrator._corporate_action_explains("ZZACT", 80.0, 100.0)) for _ in range(2)]
        return found, get.call_count

    @pytest.mark.parametrize("answer,expected", [("today", True), ("today_local", True), ("old", False), ("empty", False)])
    def test_an_answer_is_kept_for_the_day(self, answer, expected):
        assert self._ask([answer]) == ([expected, expected], 1)

    def test_no_answer_is_asked_again(self):
        assert self._ask([None, "today"]) == ([False, True], 2)

    @pytest.mark.parametrize("dividend, price, explains", [(1.0, 80.0, False), (19.0, 80.0, True), (10.0, 80.0, True), (19.0, 120.0, False)])
    def test_only_a_dividend_as_large_as_the_fall_explains_it(self, dividend, price, explains):
        from alerts import intraday_orchestrator as module
        from data_sources.types import Fetched

        today = pd.Timestamp(datetime.now(timezone.utc).date())
        frame = pd.DataFrame({"Dividends": [dividend], "Stock Splits": [0.0]}, index=[today])
        with patch.object(module.router, "get", return_value=Fetched(value=frame, source="yahoo", fetched_at=0.0)):
            assert IntradayOrchestrator()._corporate_action_explains("ZZACT", price, 100.0) is explains

    @pytest.mark.parametrize("unit, quoted, amount, explains", [("GBP", "GBp", 0.19, True), ("GBX", "GBP", 19.0, False), ("USD", "GBp", 19.0, False), ("GBX", "GBp", 19.0, True)])
    def test_an_lse_data_dividend_is_read_in_the_quote_currency(self, unit, quoted, amount, explains):
        from alerts import intraday_orchestrator as module
        from data_sources.types import Fetched

        today = pd.Timestamp(datetime.now(timezone.utc).date())
        frame = pd.DataFrame({"Dividends": [amount], "Stock Splits": [0.0]}, index=[today])
        with patch.object(module.router, "get", return_value=Fetched(value=frame, source="lsedata", fetched_at=0.0, currency=unit)), \
             patch.object(module.accounts_engine, "native_currencies", return_value={"ZZACT.L": quoted}):
            assert IntradayOrchestrator()._corporate_action_explains("ZZACT.L", 80.0, 100.0) is explains


class TestBulkChangePct:
    @staticmethod
    def _frame(closes, minutes_ago_last=10):
        end = pd.Timestamp.now(tz=timezone.utc) - pd.Timedelta(minutes=minutes_ago_last)
        idx = pd.date_range(end=end, periods=len(closes), freq="5min")
        return pd.DataFrame({"Close": closes}, index=idx)

    def test_a_name_that_gapped_down_then_went_flat_shows_the_gap(self):
        df = self._frame([92.0, 92.0, 92.0, 92.0])
        with patch("alerts.intraday_orchestrator.previous_settled_close", return_value=100.0) as prev:
            pct = IntradayOrchestrator()._bulk_change_pct(df, ["AAA"], "AAA")
        prev.assert_called_once_with("AAA", df.index[-1].date())
        assert pct == pytest.approx(-8.0)

    def test_multiindex_frame_slices_the_ticker(self):
        df = self._frame([92.0, 92.0, 92.0])
        bulk = pd.concat({"AAA": df, "BBB": df * 0 + 50.0}, axis=1)
        with patch("alerts.intraday_orchestrator.previous_settled_close", return_value=100.0):
            assert IntradayOrchestrator()._bulk_change_pct(bulk, ["AAA", "BBB"], "AAA") == pytest.approx(-8.0)

    def test_none_without_a_previous_close(self):
        df = self._frame([92.0, 92.0, 92.0])
        with patch("alerts.intraday_orchestrator.previous_settled_close", return_value=None):
            assert IntradayOrchestrator()._bulk_change_pct(df, ["AAA"], "AAA") is None


# ── _refresh_account_performance_cache ────────────────────────────────────────

class TestRefreshAccountPerformanceCache:
    """Job-runner-level coverage per AGENTS.md: confirms the scan cycle actually populates
    account_performance_cache for Trading accounts, not just that accounts_engine's own
    refresh_performance_cache() works in isolation."""

    @pytest.mark.db
    def test_populates_cache_for_trading_accounts(self):
        aid = create_account("IntradayScanAcc", "GBP", initial_cash=1000.0)

        IntradayOrchestrator()._refresh_account_performance_cache()

        cached = get_performance_cache(aid)
        assert cached is not None
        assert cached["total_value"] == 1000.0

    @pytest.mark.db
    def test_skips_non_trading_accounts(self):
        aid = create_account("IntradayScanPensionAcc", "GBP", account_type="Pension")

        IntradayOrchestrator()._refresh_account_performance_cache()

        assert get_performance_cache(aid) is None


# ── get_portfolio_tickers ─────────────────────────────────────────────────────

class TestGetPortfolioTickers:
    """TBILL-{txn_id} synthetic tickers aren't real Yahoo Finance symbols -- including one in the
    bulk 5m fetch produces a guaranteed-failing request every ~10 minutes (repeating 'possibly
    delisted' errors in production logs) for a ticker that can never have real market data."""

    def test_excludes_tbill_synthetic_tickers(self):
        combined = {"TBILL-606": {"ticker": "TBILL-606"}, "AAPL": {"ticker": "AAPL"}}
        with patch("accounts.accounts_engine.get_combined_holdings", return_value=combined):
            tickers = IntradayOrchestrator().get_portfolio_tickers()

        assert "TBILL-606" not in tickers
        assert "AAPL" in tickers


# ── _run schedule-bounds gating ─────────────────────────────────────────────────

def _fake_datetime(fixed_utc):
    """Return a datetime subclass whose .now() always returns fixed_utc."""
    class _Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc
    return _Fake


class TestScheduleBoundsGating:
    """INTRADAY_SCAN START_TIME/END_TIME are entered in the Settings UI as USER_TIMEZONE wall-clock
    time and the scheduler fires this job on a
    CronTrigger(timezone=user_tz) — so the in-job bounds check must localize before comparing to UTC
    'now'. A bare string compare silently delayed the first successful daily scan by the DST offset
    during BST (fixed 2026-07-08)."""

    @pytest.mark.db
    def test_bst_morning_within_local_window_is_not_aborted(self):
        # 07:10 UTC on a July (BST, UTC+1) day = 08:10 Europe/London.
        now_utc = datetime(2026, 7, 8, 7, 10, 0, tzinfo=timezone.utc)
        orchestrator = IntradayOrchestrator()
        orchestrator.config.setdefault("SCHEDULING", {})["INTRADAY_SCAN"] = {
            "START_TIME": "08:00", "END_TIME": "21:00",
        }
        with patch("alerts.intraday_orchestrator.datetime", _fake_datetime(now_utc)), \
             patch("time_engine._load_config", return_value={"USER_TIMEZONE": "Europe/London"}), \
             patch.object(IntradayOrchestrator, "get_portfolio_tickers", return_value=[]) as mock_tickers:
            orchestrator._run(get_connection())

        mock_tickers.assert_called_once()

    @pytest.mark.db
    def test_bst_morning_before_local_window_is_aborted(self):
        # 07:10 UTC on a July (BST, UTC+1) day = 08:10 Europe/London — before a 09:30 local start.
        now_utc = datetime(2026, 7, 8, 7, 10, 0, tzinfo=timezone.utc)
        orchestrator = IntradayOrchestrator()
        orchestrator.config.setdefault("SCHEDULING", {})["INTRADAY_SCAN"] = {
            "START_TIME": "09:30", "END_TIME": "21:00",
        }
        with patch("alerts.intraday_orchestrator.datetime", _fake_datetime(now_utc)), \
             patch("time_engine._load_config", return_value={"USER_TIMEZONE": "Europe/London"}), \
             patch.object(IntradayOrchestrator, "get_portfolio_tickers", return_value=[]) as mock_tickers:
            orchestrator._run(get_connection())

        mock_tickers.assert_not_called()

    @pytest.mark.db
    def test_a_blank_stored_window_is_the_default_window_not_the_exchange_hours(self, tmp_path, monkeypatch):
        import config
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"SCHEDULING": {"INTRADAY_SCAN": {"START_TIME": "", "END_TIME": None}}}))
        monkeypatch.setattr(config, "SECRETS_PATH", path)
        config._clear_config_cache()
        try:
            orchestrator = IntradayOrchestrator()
        finally:
            monkeypatch.undo()
            config._clear_config_cache()
        now_utc = datetime(2026, 7, 8, 10, 0, 0, tzinfo=timezone.utc)
        with patch("alerts.intraday_orchestrator.datetime", _fake_datetime(now_utc)), \
             patch("time_engine._load_config", return_value={"USER_TIMEZONE": "Europe/London"}), \
             patch("time_engine.market_window_utc") as exchange_hours, \
             patch.object(IntradayOrchestrator, "get_portfolio_tickers", return_value=[]) as mock_tickers:
            orchestrator._run(get_connection())

        exchange_hours.assert_not_called()
        mock_tickers.assert_called_once()


# ── _run per-ticker quote-settlement gating ─────────────────────────────────────

class TestQuoteSettlementGating:
    """LSE's free Yahoo feed lags ~15 min at open; a held LSE ticker scanned in that window must
    not feed a not-yet-settled price into Crash/Moonshot/Anomaly/HoldingLimit or market_pulse_cache
    (the same race already fixed in accounts_engine.tickers_needing_refresh() /
    intraday_bottom_engine.run_scan(), not previously applied to this scan loop)."""

    @staticmethod
    def _intraday_df():
        idx = pd.date_range(end=pd.Timestamp.now(tz=timezone.utc), periods=5, freq="5min")
        return pd.DataFrame(
            {"Open": [100.0] * 5, "Close": [100.0, 101.0, 99.0, 102.0, 100.5], "Volume": [1000] * 5},
            index=idx,
        )

    @staticmethod
    def _hist_df():
        idx = pd.date_range(end=datetime.now(timezone.utc).date(), periods=25, freq="D")
        return pd.DataFrame({"Close": [90.0 + i * 0.1 for i in range(25)], "Volume": [10000.0] * 25}, index=idx)

    def _run_with_ticker(self, tmp_path, ticker="VOD.L", currency="GBP", is_settled=False, anomaly=False, crash=True):
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, currency, company_name) VALUES (?, ?, ?)",
            (ticker, currency, "Test Co"),
        )
        conn.commit()

        self._hist_df().to_parquet(tmp_path / f"{ticker}.parquet", engine="pyarrow")
        fake_dfs = {ticker: self._intraday_df(), "SPY": self._intraday_df(), "^TYX": self._intraday_df()}

        orchestrator = IntradayOrchestrator()
        orchestrator.config.setdefault("SCHEDULING", {})["CRASH_ALERTS"] = {"ENABLED": crash}
        orchestrator.config["SCHEDULING"]["MOONSHOT_ALERTS"] = {"ENABLED": False}
        orchestrator.config["SCHEDULING"]["INTRADAY_SCAN"] = {"START_TIME": "00:00", "END_TIME": "23:59"}
        orchestrator.config.setdefault("NOTIFICATIONS", {})["ANOMALY_ALERTS"] = {"ENABLED": anomaly}

        with (
            patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path),
            patch("alerts.intraday_orchestrator.INTRADAY_DIR", tmp_path),
            patch("time_engine._load_config", return_value={"USER_TIMEZONE": "UTC"}),
            patch.object(IntradayOrchestrator, "get_portfolio_tickers", return_value=[ticker]),
            patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value=fake_dfs),
            patch("alerts.intraday_orchestrator.market_session_helpers.is_quote_settled", return_value=is_settled) as mock_settled,
            patch("alerts.intraday_orchestrator.upsert_live_price") as mock_upsert,
            # The fake OHLCV data can trip real Crash/Moonshot evaluation when is_settled=True —
            # without this, a settled-quote test fires a real Nextcloud Talk alert (see conftest.py's
            # _block_real_nextcloud_send session-wide safety net; this local patch is redundant with
            # it but kept to match this codebase's per-test-file mocking convention).
            patch("notifications.notification_engine.nextcloud_talk.send_text_message", return_value=True),
        ):
            orchestrator._run(conn)

        return mock_settled, mock_upsert

    @pytest.mark.db
    def test_position_targets_are_checked_with_both_alert_switches_off(self, tmp_path):
        with patch.object(IntradayOrchestrator, "_check_holding_limits") as mock_limits:
            self._run_with_ticker(tmp_path, is_settled=True, crash=False)

        mock_limits.assert_called_once()

    @pytest.mark.db
    def test_unsettled_quote_skips_upsert_and_evaluation(self, tmp_path):
        mock_settled, mock_upsert = self._run_with_ticker(tmp_path, is_settled=False)
        mock_settled.assert_called_with("LSE", include_premarket=False)
        mock_upsert.assert_not_called()

    @pytest.mark.db
    def test_settled_quote_proceeds_to_upsert(self, tmp_path):
        mock_settled, mock_upsert = self._run_with_ticker(tmp_path, is_settled=True)
        mock_settled.assert_called_with("LSE", include_premarket=False)
        mock_upsert.assert_called_once()

    @pytest.mark.db
    def test_nyse_ticker_checked_with_premarket_true(self, tmp_path):
        mock_settled, _ = self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True)
        mock_settled.assert_called_with("NYSE", include_premarket=True)


    @pytest.mark.db
    def test_spy_change_is_injected_from_the_previous_close(self, tmp_path):
        seen = {}

        def capture(engine, *args, **kwargs):
            seen["spy"] = engine.spy_change_pct
            seen["bench"] = dict(engine.benchmark_changes)

        with patch("alerts.crash_engine.CrashEngine.evaluate", autospec=True, side_effect=capture), \
             patch("alerts.intraday_orchestrator.previous_settled_close", return_value=100.0):
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True)
        assert seen["spy"] == pytest.approx(2.0)
        assert seen["bench"]["SPY"] == pytest.approx(2.0)

    @pytest.mark.db
    def test_crash_evaluate_receives_todays_session_volume_and_its_projection(self, tmp_path):
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None) as mock_evaluate, \
             patch.object(IntradayOrchestrator, "_volume_coverage", return_value={"AAPL": 0.9}), \
             patch.object(IntradayOrchestrator, "_projected_volume", return_value=12345.0) as mock_projected:
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True)
        session_volume, projected_volume = mock_evaluate.call_args.args[-2:]
        assert session_volume == pytest.approx(5000.0 / 0.9)
        assert projected_volume == 12345.0
        assert mock_projected.call_args.args[1] == "NYSE"
        assert mock_projected.call_args.args[4] == 0.9

    @pytest.mark.db
    @pytest.mark.parametrize("suppressed", [True, False])
    def test_crash_context_is_built_only_for_an_alert_the_gate_lets_through(self, tmp_path, suppressed):
        from unittest.mock import MagicMock
        context = MagicMock(return_value="ctx")
        alert = {"price": 1.0, "reason": "SESSION CRASH", "kinds": ["session_crash"], "context": context}
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=alert), \
             patch.object(IntradayOrchestrator, "_evaluate_alert_gate", return_value=suppressed):
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True)
        assert context.call_count == (0 if suppressed else 1)

    @pytest.mark.db
    def test_crash_evaluate_gets_no_projection_without_coverage(self, tmp_path):
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None) as mock_evaluate:
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True)
        assert mock_evaluate.call_args.args[-2:] == (None, None)

    @pytest.mark.db
    def test_anomaly_is_not_scored_while_projected_volume_is_none(self, tmp_path):
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None), \
             patch.object(IntradayOrchestrator, "_projected_volume", return_value=None), \
             patch("ml.anomaly_engine.AnomalyEngine.score_live", return_value=None) as mock_score:
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True, anomaly=True)
        mock_score.assert_not_called()

    @pytest.mark.db
    def test_anomaly_is_scored_on_the_live_price_and_projected_volume(self, tmp_path):
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None), \
             patch.object(IntradayOrchestrator, "_projected_volume", return_value=25000.0), \
             patch("ml.anomaly_engine.AnomalyEngine.score_live", return_value=None) as mock_score:
            self._run_with_ticker(tmp_path, ticker="AAPL", currency="USD", is_settled=True, anomaly=True)
        ticker, history, price, volume, day = mock_score.call_args.args
        assert (ticker, price, volume) == ("AAPL", 102.0, 25000.0)
        assert len(history) == 25
        assert day.date() == self._intraday_df().index[-1].date()


@pytest.mark.db
@pytest.mark.restore_tables("alert_state", "asset_profiles", "intraday_volume_coverage", "market_pulse_cache", "quant_signals", "stock_signals", "system_notifications", "data_source_call_log", "data_source_call_stats")
class TestAnomalyAlert:
    TICKER = "ZZANOM"

    def _scan(self, tmp_path, anomaly, crash=None):
        """One scan with score_live() answering `anomaly`; returns the sent (alert type, Talk text) pairs, leaving out the Macro alert the shared fake ^TYX bars raise."""
        runner = TestQuoteSettlementGating()
        with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None if crash is None else dict(crash)), \
             patch.object(IntradayOrchestrator, "_projected_volume", return_value=25000.0), \
             patch("ml.anomaly_engine.AnomalyEngine.score_live", return_value=anomaly), \
             patch("alerts.intraday_orchestrator._DISPATCH_SLEEP_SECONDS", 0), \
             patch("alerts.intraday_orchestrator.notify") as notify:
            runner._run_with_ticker(tmp_path, ticker=self.TICKER, currency="USD", is_settled=True, anomaly=True)
        return [(c.args[1], c.kwargs["nextcloud_text"]) for c in notify.call_args_list if c.args[1] != "Macro"]

    @staticmethod
    def _answer(percentile, days=400):
        return {"percentile": percentile, "days": days, "daily_return_pct": -4.25}

    @pytest.mark.parametrize("percentile, days, fires", [
        (0.98, 400, True), (0.9799, 400, False), (0.98, 100, True), (1.0, 99, False),
    ])
    def test_alert_levels(self, tmp_path, percentile, days, fires):
        sent = self._scan(tmp_path, self._answer(percentile, days))
        assert [kind for kind, _ in sent] == (["Anomaly"] if fires else [])

    def test_the_percentile_is_stored_on_todays_row(self, tmp_path):
        day = TestQuoteSettlementGating._intraday_df().index[-1].strftime("%Y-%m-%d")
        conn = get_connection()
        conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date) VALUES (?, ?)", (self.TICKER, day))
        conn.commit()
        self._scan(tmp_path, self._answer(0.42))
        row = conn.execute("SELECT anomaly_score FROM quant_signals WHERE ticker = ? AND date = ?", (self.TICKER, day)).fetchone()
        assert row["anomaly_score"] == 0.42

    def test_the_same_condition_does_not_fire_again_when_the_wording_changes(self, tmp_path):
        [(_, first)] = self._scan(tmp_path, self._answer(0.985))
        assert "more unusual than 98% of its 400 past days (price -4.2% today)" in first
        conn = get_connection()
        conn.execute("UPDATE alert_state SET last_fired_utc = '2000-01-01 00:00:00' WHERE engine = 'Anomaly'")
        conn.commit()

        assert self._scan(tmp_path, self._answer(0.985)) == []
        assert self._scan(tmp_path, self._answer(1.0)) == []

    @staticmethod
    def _set_state(**values):
        conn = get_connection()
        conn.execute(f"UPDATE alert_state SET {', '.join(f'{column} = ?' for column in values)} WHERE engine = 'Anomaly'", list(values.values()))
        conn.commit()

    @pytest.mark.parametrize("last_price", [50.0, 102.0, 200.0])
    def test_a_price_move_neither_repeats_nor_rearms_the_alert(self, tmp_path, last_price):
        assert len(self._scan(tmp_path, self._answer(0.985))) == 1
        self._set_state(last_fired_utc="2000-01-01 00:00:00", last_price=last_price)
        assert [self._scan(tmp_path, self._answer(0.985)) for _ in range(2)] == [[], []]

    @pytest.mark.parametrize("low, fires", [(0.94, True), (0.96, False)])
    def test_alerts_again_only_after_the_score_fell_clearly_below_the_level(self, tmp_path, low, fires):
        self._scan(tmp_path, self._answer(0.985))
        self._set_state(last_fired_utc="2000-01-01 00:00:00")
        assert self._scan(tmp_path, self._answer(low)) == []
        assert len(self._scan(tmp_path, self._answer(0.985))) == int(fires)
        assert self._scan(tmp_path, self._answer(0.985)) == []

    def test_a_fall_inside_the_cooldown_counts_once_the_cooldown_has_passed(self, tmp_path):
        self._scan(tmp_path, self._answer(0.985))
        assert self._scan(tmp_path, self._answer(0.5)) == []
        assert self._scan(tmp_path, self._answer(0.985)) == []
        self._set_state(last_fired_utc="2000-01-01 00:00:00")
        assert len(self._scan(tmp_path, self._answer(0.985))) == 1

    @pytest.mark.parametrize("percentile", [0.96, 0.985])
    def test_a_quiet_row_is_kept_from_the_prune(self, tmp_path, percentile):
        self._scan(tmp_path, self._answer(0.985))
        self._set_state(state_date=(datetime.now(timezone.utc) - timedelta(days=6)).strftime("%Y-%m-%d"))
        self._scan(tmp_path, self._answer(percentile))
        row = get_connection().execute("SELECT state_date, armed FROM alert_state WHERE engine = 'Anomaly'").fetchone()
        assert (row["state_date"], row["armed"]) == (datetime.now(timezone.utc).strftime("%Y-%m-%d"), 0)

    def test_a_crash_alert_takes_the_sentence_instead(self, tmp_path):
        crash = {"price": 102.0, "reason": "SESSION CRASH", "kinds": ["session_crash"], "context": lambda: ""}
        sent = self._scan(tmp_path, self._answer(1.0), crash=crash)
        [(kind, text)] = sent
        assert kind == "Crash"
        assert "more unusual than all of its 400 past days" in text
        assert self._scan(tmp_path, self._answer(1.0)) == []

    @pytest.mark.parametrize("percentile, rearmed", [(0.92, 1), (0.9201, 0)])
    def test_a_score_exactly_the_gap_below_the_level_rearms(self, tmp_path, percentile, rearmed):
        self._scan(tmp_path, self._answer(0.985))
        conn = get_connection()
        IntradayOrchestrator()._evaluate_anomaly_gate(self.TICKER, percentile, 0.95, conn)
        assert conn.execute("SELECT armed FROM alert_state WHERE engine = 'Anomaly'").fetchone()["armed"] == rearmed

    def test_a_trained_model_scores_the_running_bar(self, tmp_path):
        """No stand-in for score_live(): a date or type mismatch inside it would only be logged."""
        today = pd.Timestamp(self._day())
        index = pd.date_range(end=today - pd.Timedelta(days=1), periods=200, freq="D")
        history = pd.DataFrame(
            {"Close": [95.0 + (i % 7) for i in range(200)], "Volume": [10000.0 + 137 * (i % 11) for i in range(200)]},
            index=index,
        )
        with patch("ml.anomaly_engine.ANOMALY_MODELS_DIR", tmp_path / "models"):
            (tmp_path / "models").mkdir()
            engine = AnomalyEngine()
            engine.train_one(self.TICKER, history)
            expected = engine.score_live(self.TICKER, history, 102.0, 25000.0, today)
            conn = get_connection()
            conn.execute("INSERT OR REPLACE INTO quant_signals (ticker, date) VALUES (?, ?)", (self.TICKER, self._day()))
            conn.commit()
            runner = TestQuoteSettlementGating()
            with patch("alerts.crash_engine.CrashEngine.evaluate", return_value=None), \
                 patch.object(IntradayOrchestrator, "_projected_volume", return_value=25000.0), \
                 patch.object(TestQuoteSettlementGating, "_hist_df", return_value=history), \
                 patch("alerts.intraday_orchestrator._DISPATCH_SLEEP_SECONDS", 0), \
                 patch("alerts.intraday_orchestrator.notify"):
                runner._run_with_ticker(tmp_path, ticker=self.TICKER, currency="USD", is_settled=True, anomaly=True)
        row = conn.execute("SELECT anomaly_score FROM quant_signals WHERE ticker = ? AND date = ?", (self.TICKER, self._day())).fetchone()
        assert row["anomaly_score"] == pytest.approx(expected["percentile"])

    @staticmethod
    def _day():
        return TestQuoteSettlementGating._intraday_df().index[-1].strftime("%Y-%m-%d")


class TestAssetMetadataPeerGroupAndEtfName:
    def _seed(self, ticker, sector, industry, quote_type="EQUITY"):
        from db.database import get_connection
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, sector, quote_type, currency) VALUES (?, ?, ?, 'USD')",
                (ticker, sector, quote_type),
            )
            conn.execute(
                "INSERT OR REPLACE INTO asset_profiles (ticker, sector, industry, quote_type) VALUES (?, ?, ?, ?)",
                (ticker, sector, industry, quote_type),
            )
            conn.commit()
        finally:
            conn.close()

    def test_peer_group_is_the_industry_when_known_else_the_sector_else_none(self):
        self._seed("PEERG_1", "Technology", "Semiconductors")
        self._seed("PEERG_2", "Technology", "Unclassified")
        self._seed("PEERG_3", "Unclassified", "Unclassified")
        meta = IntradayOrchestrator().get_asset_metadata(["PEERG_1", "PEERG_2", "PEERG_3"])
        assert meta["PEERG_1"]["peer_group"] == "Semiconductors"
        assert meta["PEERG_2"]["peer_group"] == "Technology"
        assert meta["PEERG_3"]["peer_group"] is None

    def test_only_an_etf_carries_the_full_name_from_the_cached_dump(self):
        self._seed("PEERG_ETF", "Fund", "Unclassified", quote_type="ETF")
        self._seed("PEERG_EQ", "Technology", "Semiconductors")
        with patch("alerts.intraday_orchestrator.cached_fundamentals_extra", return_value={"long_name": "Invesco EQQQ NASDAQ-100 UCITS ETF"}) as dump:
            meta = IntradayOrchestrator().get_asset_metadata(["PEERG_ETF", "PEERG_EQ"])
        assert meta["PEERG_ETF"]["long_name"] == "Invesco EQQQ NASDAQ-100 UCITS ETF"
        assert meta["PEERG_EQ"]["long_name"] is None
        dump.assert_called_once_with("PEERG_ETF")


class TestVolumeCoverageFromBars:
    """Yahoo's 5m bars omit the LSE closing auction and US extended-hours trades, so the ratio of their total to the daily bar's Volume scales the projection."""

    @staticmethod
    def _write_daily(tmp_path, ticker, days, volume):
        idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
        pd.DataFrame({"Close": 1.0, "Volume": float(volume)}, index=idx).to_parquet(tmp_path / f"{ticker}.parquet", engine="pyarrow")

    @staticmethod
    def _bars(days, volumes=(100.0, 200.0)):
        stamps = [pd.Timestamp(f"{d} 15:00") + pd.Timedelta(minutes=5 * i) for d in days for i in range(len(volumes))]
        return pd.DataFrame({"Volume": list(volumes) * len(days)}, index=pd.DatetimeIndex(stamps))

    @staticmethod
    def _past_days(n):
        today = time_engine.exchange_local_date("NYSE")
        return [(today - pd.Timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n, 0, -1)]

    def test_ratio_of_bar_volume_to_daily_volume_excluding_todays_partial_session(self, tmp_path):
        past = self._past_days(12)
        today = time_engine.exchange_local_date("NYSE").strftime("%Y-%m-%d")
        self._write_daily(tmp_path, "AAPL", past + [today], 600.0)
        df5 = pd.concat([self._bars(past), self._bars([today], (50000.0,))])
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            coverage, sessions, dispersion = IntradayOrchestrator._coverage_from_bars("AAPL", df5, "NYSE")
        assert coverage == pytest.approx(0.5)
        assert sessions == 12
        assert dispersion == pytest.approx(0.0)

    def test_only_the_latest_twenty_sessions_are_compared(self, tmp_path):
        past = self._past_days(25)
        self._write_daily(tmp_path, "AAPL", past, 600.0)
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            _, sessions, _ = IntradayOrchestrator._coverage_from_bars("AAPL", self._bars(past), "NYSE")
        assert sessions == 20

    def test_fewer_than_ten_matched_sessions_leave_the_ratio_null(self, tmp_path):
        past = self._past_days(9)
        self._write_daily(tmp_path, "AAPL", past, 600.0)
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            assert IntradayOrchestrator._coverage_from_bars("AAPL", self._bars(past), "NYSE") == (None, 9, None)

    def test_missing_daily_parquet_leaves_the_ratio_null(self, tmp_path):
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            assert IntradayOrchestrator._coverage_from_bars("NOFILE", self._bars(self._past_days(12)), "NYSE") == (None, 0, None)

    def test_stable_series_uses_the_median_ratio(self, tmp_path):
        past = self._past_days(15)
        self._write_daily(tmp_path, "AAPL", past, 600.0)
        bars = pd.concat([self._bars([d], (100.0 + i, 200.0 + i)) for i, d in enumerate(past)])
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            coverage, sessions, dispersion = IntradayOrchestrator._coverage_from_bars("AAPL", bars, "NYSE")
        assert coverage == pytest.approx((300.0 + 2 * 7) / 600.0)
        assert sessions == 15
        assert 0 < dispersion < 0.1

    def test_spiky_series_leaves_the_ratio_null_but_reports_dispersion(self, tmp_path):
        past = self._past_days(20)
        self._write_daily(tmp_path, "AAPL", past, 600.0)
        spike = (3000.0, 6000.0)
        bars = pd.concat([self._bars([d], spike if i % 5 == 0 else (300.0, 300.0)) for i, d in enumerate(past)])
        with patch("alerts.intraday_orchestrator.HISTORICAL_DIR", tmp_path):
            coverage, sessions, dispersion = IntradayOrchestrator._coverage_from_bars("AAPL", bars, "NYSE")
        assert coverage is None
        assert sessions == 20
        assert dispersion > 0.4


class TestVolumeCoverageRefresh:
    def _orch(self):
        return IntradayOrchestrator()

    @staticmethod
    def _store(ticker, coverage, computed_at):
        save_intraday_volume_coverage([(ticker, coverage, 20, 0.1)], {ticker})
        conn = get_connection()
        try:
            conn.execute("UPDATE intraday_volume_coverage SET computed_at = ? WHERE ticker = ?", (computed_at, ticker))
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.db
    def test_row_computed_after_the_last_settled_close_is_not_refetched(self):
        self._store("VCR_FRESH", 0.8, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        with patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={}) as fetch:
            result = self._orch()._volume_coverage(["VCR_FRESH"], {"VCR_FRESH": {"currency": "USD"}})
        assert result == {"VCR_FRESH": 0.8}
        assert not any(c.kwargs.get("period") == "1mo" for c in fetch.call_args_list)

    @pytest.mark.db
    def test_stale_or_missing_row_is_refetched_and_saved(self):
        self._store("VCR_OLD", 0.1, "2000-01-01 00:00:00")
        df5 = pd.DataFrame({"Volume": [1.0]}, index=pd.DatetimeIndex(["2026-01-02 15:00"]))
        with patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={"VCR_OLD": df5, "VCR_NEW": df5}) as fetch, \
             patch.object(IntradayOrchestrator, "_coverage_from_bars", side_effect=[(0.7, 15, 0.1), (None, 3, None)]) as cov:
            result = self._orch()._volume_coverage(["VCR_OLD", "VCR_NEW"], {"VCR_OLD": {"currency": "USD"}, "VCR_NEW": {"currency": "USD"}})
        fetch.assert_called_once_with(["VCR_OLD", "VCR_NEW"], period="1mo", interval="5m")
        assert cov.call_count == 2
        assert result == {"VCR_OLD": 0.7, "VCR_NEW": None}
        saved = get_intraday_volume_coverage(["VCR_OLD", "VCR_NEW"])
        assert saved["VCR_OLD"][0] == 0.7
        assert saved["VCR_NEW"][0] is None
        assert saved["VCR_OLD"][1] > datetime(2026, 1, 1, tzinfo=timezone.utc)

    @pytest.mark.db
    def test_empty_fetch_keeps_the_stored_value(self):
        self._store("VCR_KEEP", 0.6, "2000-01-01 00:00:00")
        with patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={"VCR_KEEP": pd.DataFrame()}):
            result = self._orch()._volume_coverage(["VCR_KEEP"], {"VCR_KEEP": {"currency": "USD"}})
        assert result == {"VCR_KEEP": 0.6}
        assert get_intraday_volume_coverage(["VCR_KEEP"])["VCR_KEEP"][0] == 0.6

    @pytest.mark.db
    def test_ticker_with_no_bars_is_retried_only_at_the_next_settled_session(self):
        first = datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc)
        later = datetime(2026, 6, 2, 20, 0, tzinfo=timezone.utc)
        meta = {"VCR_NONE": {"currency": "USD"}}
        orch = self._orch()

        def fetches(fetch):
            return sum(1 for c in fetch.call_args_list if c.kwargs.get("period") == "1mo")

        with patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={}) as fetch, \
             patch("alerts.intraday_orchestrator.time_engine.last_settled_session_close_utc", return_value=first):
            orch._volume_coverage(["VCR_NONE"], meta)
            orch._volume_coverage(["VCR_NONE"], meta)
            assert fetches(fetch) == 1
        with patch("alerts.intraday_orchestrator.yahoo_engine.get_intraday", return_value={}) as fetch, \
             patch("alerts.intraday_orchestrator.time_engine.last_settled_session_close_utc", return_value=later):
            orch._volume_coverage(["VCR_NONE"], meta)
            assert fetches(fetch) == 1
