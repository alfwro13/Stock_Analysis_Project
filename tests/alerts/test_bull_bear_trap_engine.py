"""
tests/test_bull_bear_trap_engine.py — Market Trap & Recovery Monitor Tests

Covers:
  • _phase_severity()    — severity index is monotonically ordered
  • _derive_phase()      — priority ordering for all 7 lifecycle labels
  • _detect_bull_trap()  — SAFE / ACTIVE_SELLOFF / SEVERE_TRAP_RISK / ELEVATED_RISK paths
  • _analyse_ticker()    — full pipeline returns a valid result dict
  • _save_results()      — DB upsert round-trip; second write overwrites first
  • _load_history()      — auto-fetches and writes Parquet when the file is absent;
                           returns None gracefully when the fetch fails or returns nothing
"""

import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import ta

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from db import database as db
from alerts import alert_referee_engine as are
from alerts.bull_bear_trap_engine import TrapEngine, _phase_severity, _PHASE_ORDER, fill_trap_phase_actuals, phase_label

pytestmark = pytest.mark.restore_tables("scheduler_run_log", "trap_phase_history")

# ── minimal config ─────────────────────────────────────────────────────────────

_CFG = {
    "NOTIFICATIONS": {"TRAP_MONITOR_ALERTS": {}},
    "SCHEDULING": {"TRAP_MONITORS": {}},
}


# ── DataFrame helpers ──────────────────────────────────────────────────────────

def _make_bull_trap_df(
    n_decline: int = 20,
    n_bounce: int = 5,
    base: float = 100.0,
    decline_frac: float = 0.15,
    down_vol: float = 2_000_000.0,
    up_vol: float = 300_000.0,
) -> pd.DataFrame:
    """
    Price declines ~15 % over n_decline bars then bounces weakly on low volume.
    EMA-20 trails well above the current close (price still below EMA).
    vol_ratio = up_vol / down_vol — caller controls severity tier.
    """
    bottom = base * (1.0 - decline_frac)
    decline = np.linspace(base, bottom, n_decline)
    bounce  = np.linspace(bottom + 0.5, bottom + 1.5, n_bounce)
    prices  = np.concatenate([decline, bounce])
    vols    = np.concatenate([np.full(n_decline, down_vol), np.full(n_bounce, up_vol)])
    return pd.DataFrame({
        "Open": prices, "High": prices + 1.0,
        "Low":  prices - 1.0, "Close": prices,
        "Volume": vols,
    })


def _make_rising_df(n: int = 25, base: float = 80.0, top: float = 100.0) -> pd.DataFrame:
    """Steadily rising prices — close will be above EMA-20 → SAFE."""
    prices = np.linspace(base, top, n)
    return pd.DataFrame({
        "Open": prices, "High": prices + 1.0,
        "Low":  prices - 1.0, "Close": prices,
        "Volume": np.full(n, 1_000_000.0),
    })


def _make_active_selloff_df() -> pd.DataFrame:
    """
    8 stable bars at 100, then a zigzag decline (every 3rd step bounces slightly).
    Guarantees: close << EMA (EMA anchored from stable period), at least some up
    days in the recent window (so the vol-ratio branch is reached), and the last
    bar is always a down day → ACTIVE_SELLOFF.
    """
    stable = list(np.full(8, 100.0))
    prices = stable[:]
    p = 100.0
    for i in range(17):
        p = p + 0.5 if i % 3 == 1 else p - 2.5
        prices.append(p)
    prices = np.array(prices)
    prices[-1] = prices[-2] - 1.0  # force last bar down
    return pd.DataFrame({
        "Open": prices, "High": prices + 0.5,
        "Low":  prices - 0.5, "Close": prices,
        "Volume": np.full(25, 1_000_000.0),
    })


def _make_fetch_df(n: int = 60) -> pd.DataFrame:
    """Minimal yfinance-style DataFrame with a tz-aware DatetimeIndex."""
    prices = np.linspace(90.0, 100.0, n)
    idx = pd.date_range("2026-01-01", periods=n, freq="B", tz="UTC")
    return pd.DataFrame({
        "Open": prices, "High": prices + 1.0,
        "Low":  prices - 1.0, "Close": prices,
        "Volume": np.full(n, 1_000_000.0),
    }, index=idx)


# ── _phase_severity() ──────────────────────────────────────────────────────────

class TestPhaseSeverity:
    def test_active_selloff_is_most_severe(self):
        assert _phase_severity("ACTIVE_SELLOFF") == 0

    def test_neutral_is_least_severe(self):
        assert _phase_severity("NEUTRAL") == len(_PHASE_ORDER) - 1

    def test_ordering_is_monotonic(self):
        scores = [_phase_severity(p) for p in _PHASE_ORDER]
        assert scores == sorted(scores), "Severity must increase along _PHASE_ORDER"

    def test_unknown_phase_returns_sentinel(self):
        assert _phase_severity("UNKNOWN") == len(_PHASE_ORDER)


# ── _derive_phase() ────────────────────────────────────────────────────────────

class TestDerivePhase:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def _derive(
        self,
        bull_level: str = "SAFE",
        bear_level: str = "SAFE",
        cap_level:  str = "NONE",
        wyk_level:  str = "NONE",
        ema_dist:   float = 0.0,
    ) -> str:
        return self.engine._derive_phase(
            {"level": bull_level}, {"level": bear_level},
            {"level": cap_level},  {"level": wyk_level},
            ema_dist,
        )

    def test_active_selloff_beats_everything(self):
        # Even when capitulation is also signalling, ACTIVE_SELLOFF wins
        assert self._derive(bull_level="ACTIVE_SELLOFF", cap_level="CAPITULATION_FORMING") == "ACTIVE_SELLOFF"

    def test_capitulation_forming_beats_bull_trap(self):
        assert self._derive(bull_level="SEVERE_TRAP_RISK", cap_level="CAPITULATION_FORMING") == "CAPITULATION_FORMING"

    def test_bull_trap_risk_from_severe(self):
        assert self._derive(bull_level="SEVERE_TRAP_RISK") == "BULL_TRAP_RISK"

    def test_bull_trap_risk_from_elevated(self):
        assert self._derive(bull_level="ELEVATED_RISK") == "BULL_TRAP_RISK"

    def test_bull_trap_beats_bear_trap(self):
        assert self._derive(bull_level="ELEVATED_RISK", bear_level="CONFIRMED_BEAR_TRAP") == "BULL_TRAP_RISK"

    def test_bear_trap_risk_from_confirmed(self):
        assert self._derive(bear_level="CONFIRMED_BEAR_TRAP") == "BEAR_TRAP_RISK"

    def test_bear_trap_risk_from_possible(self):
        assert self._derive(bear_level="POSSIBLE_BEAR_TRAP") == "BEAR_TRAP_RISK"

    def test_accumulation_from_wyckoff_phase(self):
        assert self._derive(wyk_level="ACCUMULATION_PHASE") == "ACCUMULATION"

    def test_caution_from_capitulation_watch(self):
        assert self._derive(cap_level="WATCH") == "CAUTION"

    def test_caution_from_wyckoff_squeeze(self):
        assert self._derive(wyk_level="SQUEEZE_FORMING") == "CAUTION"

    def test_neutral_when_all_safe(self):
        assert self._derive() == "NEUTRAL"


# ── _detect_bull_trap() ────────────────────────────────────────────────────────

class TestDetectBullTrap:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def _run(self, df: pd.DataFrame) -> dict:
        close = df["Close"]
        vol   = df["Volume"]
        ema20 = ta.trend.EMAIndicator(close=close, window=20).ema_indicator()
        rsi14 = ta.momentum.RSIIndicator(close=close, window=14).rsi()
        return self.engine._detect_bull_trap(df, close, vol, ema20, rsi14)

    def test_safe_when_price_above_ema(self):
        result = self._run(_make_rising_df())
        assert result["level"] == "SAFE"

    def test_active_selloff_when_price_still_declining_below_ema(self):
        result = self._run(_make_active_selloff_df())
        assert result["level"] == "ACTIVE_SELLOFF"

    def test_severe_trap_risk_on_very_low_volume_bounce(self):
        # vol_ratio = 300 K / 2 M = 0.15, well below the 0.75 severe threshold
        result = self._run(_make_bull_trap_df(down_vol=2_000_000.0, up_vol=300_000.0))
        assert result["level"] == "SEVERE_TRAP_RISK"

    def test_elevated_risk_on_moderate_volume_bounce(self):
        # vol_ratio ≈ 0.82: below 0.90 elevated threshold, above 0.75 severe threshold
        result = self._run(_make_bull_trap_df(down_vol=1_000_000.0, up_vol=820_000.0))
        assert result["level"] == "ELEVATED_RISK"

    def test_vol_ratio_present_on_elevated_or_severe(self):
        result = self._run(_make_bull_trap_df())
        assert "vol_ratio" in result
        assert 0.0 < result["vol_ratio"] < 1.0

    def test_notes_non_empty_on_severe(self):
        result = self._run(_make_bull_trap_df())
        assert result.get("notes"), "Expected notes string on SEVERE_TRAP_RISK"


# ── _analyse_ticker() integration ─────────────────────────────────────────────

class TestAnalyseTicker:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def test_returns_none_for_insufficient_data(self):
        # 12 rows < 22 minimum
        df = _make_bull_trap_df(n_decline=10, n_bounce=2)
        assert self.engine._analyse_ticker("TEST", df) is None

    def test_result_has_required_keys(self):
        result = self.engine._analyse_ticker("FAKE", _make_bull_trap_df())
        assert result is not None
        for key in ("ticker", "phase", "bull_trap_level", "bear_trap_level",
                    "cap_level", "wyckoff_level", "ema_distance", "rsi", "scan_ts"):
            assert key in result, f"Missing key in result: {key}"

    def test_ticker_preserved_in_result(self):
        result = self.engine._analyse_ticker("NVDA", _make_bull_trap_df())
        assert result["ticker"] == "NVDA"

    def test_bull_trap_scenario_sets_correct_phase_and_level(self):
        # down_vol 2 M vs up_vol 300 K → vol_ratio 0.15 → SEVERE_TRAP_RISK → phase BULL_TRAP_RISK
        result = self.engine._analyse_ticker("TEST", _make_bull_trap_df(
            down_vol=2_000_000.0, up_vol=300_000.0,
        ))
        assert result["phase"] == "BULL_TRAP_RISK"
        assert result["bull_trap_level"] == "SEVERE_TRAP_RISK"


# ── _save_results() / DB round-trip ───────────────────────────────────────────

class TestSaveResults:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    @staticmethod
    def _row(ticker: str, phase: str = "BULL_TRAP_RISK") -> dict:
        return {
            "ticker": ticker, "phase": phase,
            "bull_trap_level": "SEVERE_TRAP_RISK", "bull_trap_vol_ratio": 0.42,
            "bull_trap_notes": "Test note.",
            "bear_trap_level": "SAFE",   "bear_trap_notes": None,
            "cap_level": "NONE",         "cap_vol_zscore": 1.1, "cap_notes": None,
            "wyckoff_level": "NONE",     "wyckoff_bb_width": 3.5, "wyckoff_notes": None,
            "ema_distance": -5.2, "rsi": 38.0,
            "scan_ts": "2026-06-10 12:00:00",
        }

    def test_row_readable_after_save(self):
        self.engine._save_results([self._row("TSTT1")])
        conn = db.get_connection()
        try:
            saved = conn.execute(
                "SELECT * FROM trap_monitor_results WHERE ticker = 'TSTT1'"
            ).fetchone()
        finally:
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'TSTT1'")
            conn.commit()
            conn.close()
        assert saved is not None
        assert saved["phase"] == "BULL_TRAP_RISK"
        assert abs(saved["bull_trap_vol_ratio"] - 0.42) < 1e-6
        assert abs(saved["ema_distance"] - (-5.2)) < 1e-6

    def test_upsert_overwrites_existing_row(self):
        self.engine._save_results([self._row("TSTT2", phase="NEUTRAL")])
        self.engine._save_results([self._row("TSTT2", phase="ACCUMULATION")])
        conn = db.get_connection()
        try:
            rows = conn.execute(
                "SELECT phase FROM trap_monitor_results WHERE ticker = 'TSTT2'"
            ).fetchall()
        finally:
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'TSTT2'")
            conn.commit()
            conn.close()
        assert len(rows) == 1, "Upsert must not create duplicate rows"
        assert rows[0]["phase"] == "ACCUMULATION"

    def test_multiple_tickers_saved_in_one_call(self):
        rows = [self._row(f"TSTT{i}") for i in range(3, 6)]
        self.engine._save_results(rows)
        conn = db.get_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM trap_monitor_results "
                "WHERE ticker IN ('TSTT3', 'TSTT4', 'TSTT5')"
            ).fetchone()[0]
        finally:
            conn.execute(
                "DELETE FROM trap_monitor_results WHERE ticker IN ('TSTT3','TSTT4','TSTT5')"
            )
            conn.commit()
            conn.close()
        assert count == 3

    def test_save_results_populates_trap_phase_history_features(self):
        self.engine._save_results([self._row("TSTT7")])
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT rsi, ema_distance, bull_trap_vol_ratio, cap_vol_zscore, wyckoff_bb_width "
                "FROM trap_phase_history WHERE ticker = 'TSTT7'"
            ).fetchone()
        finally:
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'TSTT7'")
            conn.execute("DELETE FROM trap_phase_history WHERE ticker = 'TSTT7'")
            conn.commit()
            conn.close()
        assert row is not None
        assert abs(row["rsi"] - 38.0) < 1e-6
        assert abs(row["ema_distance"] - (-5.2)) < 1e-6
        assert abs(row["bull_trap_vol_ratio"] - 0.42) < 1e-6
        assert abs(row["cap_vol_zscore"] - 1.1) < 1e-6
        assert abs(row["wyckoff_bb_width"] - 3.5) < 1e-6

    def test_save_results_populates_confluence_columns_and_flags_new_row(self):
        confluence = {"TSTT8": {"bullish_pillars": ["technical", "ml"], "bearish_pillars": [], "direction": "bullish"}}
        regime_score = {"TSTT8": {"score": 77.0, "regime": "Bull", "components": {}}}
        rows = [self._row("TSTT8")]
        with patch("quant.score_analysis.evaluate_pillar_confluence_batch", return_value=confluence), \
             patch("quant.score_analysis.compute_regime_weighted_score_batch", return_value=regime_score):
            self.engine._save_results(rows)
        conn = db.get_connection()
        try:
            saved = conn.execute(
                "SELECT pillar_technical, pillar_statistical, pillar_ml, regime_weighted_score, confluence_features_ts "
                "FROM trap_phase_history WHERE ticker = 'TSTT8'"
            ).fetchone()
        finally:
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'TSTT8'")
            conn.execute("DELETE FROM trap_phase_history WHERE ticker = 'TSTT8'")
            conn.commit()
            conn.close()
        assert saved["pillar_technical"] == "up"
        assert saved["pillar_statistical"] is None
        assert saved["pillar_ml"] == "up"
        assert saved["regime_weighted_score"] == 77.0
        assert saved["confluence_features_ts"] is not None
        assert rows[0]["confluence_direction"] == "bullish"
        assert rows[0]["_new_trap_history_row"] is True

    def test_second_scan_same_day_does_not_flag_new_row(self):
        """trap_phase_history's UNIQUE(ticker, scan_date) means the second call for the same
        ticker/day is a silent INSERT OR IGNORE no-op — _new_trap_history_row must reflect that,
        since scheduling.scheduler_jobs.run_trap_monitor_job() uses it to gate the Confluence referee's
        shadow evaluation to once per ticker per day."""
        empty_confluence = {"TSTT9": {"bullish_pillars": [], "bearish_pillars": [], "direction": None}}
        with patch("quant.score_analysis.evaluate_pillar_confluence_batch", return_value=empty_confluence), \
             patch("quant.score_analysis.compute_regime_weighted_score_batch", return_value={"TSTT9": None}):
            self.engine._save_results([self._row("TSTT9")])
            second_rows = [self._row("TSTT9")]
            self.engine._save_results(second_rows)
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'TSTT9'")
            conn.execute("DELETE FROM trap_phase_history WHERE ticker = 'TSTT9'")
            conn.commit()
        finally:
            conn.close()
        assert second_rows[0]["_new_trap_history_row"] is False


# ── run_trap_monitor_job() — market-hours alert gating ────────────────────────

class TestRunTrapMonitorJobMarketGating:
    @staticmethod
    def _row(ticker: str, phase: str = "BULL_TRAP_RISK") -> dict:
        return {
            "ticker": ticker, "phase": phase,
            "bull_trap_level": "SEVERE_TRAP_RISK", "bull_trap_vol_ratio": 0.42,
            "bull_trap_notes": "Test note.",
            "bear_trap_level": "SAFE", "bear_trap_notes": None,
            "cap_level": "NONE", "cap_vol_zscore": 1.1, "cap_notes": None,
            "wyckoff_level": "NONE", "wyckoff_bb_width": 3.5, "wyckoff_notes": None,
            "ema_distance": -5.2, "rsi": 38.0,
            "scan_ts": "2026-06-10 12:00:00",
        }

    def test_suppresses_alert_when_ticker_exchange_closed(self):
        from scheduling import scheduler_jobs

        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'TrapMonitor'")
            conn.commit()
        finally:
            conn.close()

        with patch(
            "alerts.bull_bear_trap_engine.TrapEngine.run_scan",
            return_value=[self._row("AAPL")],
        ), patch("scheduling.scheduler_jobs.is_quote_settled", return_value=False) as mock_open, \
           patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs.run_trap_monitor_job()

        mock_open.assert_called()
        mock_notify.assert_not_called()

    def test_proxy_ticker_without_stock_signals_row_resolves_to_nyse(self):
        from scheduling import scheduler_jobs

        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'TrapMonitor'")
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'QQQ'")
            conn.commit()
        finally:
            conn.close()

        with patch(
            "alerts.bull_bear_trap_engine.TrapEngine.run_scan",
            return_value=[self._row("QQQ")],
        ), patch("scheduling.scheduler_jobs.is_quote_settled", return_value=False) as mock_open, \
           patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs.run_trap_monitor_job()

        assert mock_open.call_args.args[0] == "NYSE"
        mock_notify.assert_not_called()

    def test_confluence_shadow_eval_fires_only_on_new_history_row_with_direction(self):
        """The Cross-Engine Alert Referee (Confluence) shadow evaluation must fire once per
        ticker per day (gated on _new_trap_history_row, set by TrapEngine._save_results()'s
        log_trap_phase() insert) and only when a bullish/bearish confluence direction exists."""
        from scheduling import scheduler_jobs

        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'TrapMonitor'")
            conn.commit()
        finally:
            conn.close()

        rows = [
            {**self._row("CONF1", phase="NEUTRAL"), "_new_trap_history_row": True,
             "confluence_direction": "bullish", "pillar_technical": "up",
             "pillar_statistical": "up", "pillar_ml": None, "regime_weighted_score": 80.0},
            {**self._row("CONF2", phase="NEUTRAL"), "_new_trap_history_row": False,
             "confluence_direction": "bullish"},
            {**self._row("CONF3", phase="NEUTRAL"), "_new_trap_history_row": True,
             "confluence_direction": None},
        ]
        with patch("alerts.bull_bear_trap_engine.TrapEngine.run_scan", return_value=rows), \
             patch("scheduling.scheduler_jobs.is_quote_settled", return_value=False), \
             patch("scheduling.scheduler_jobs.notify"), \
             patch("alerts.alert_referee_engine.evaluate_alert") as mock_evaluate_alert:
            mock_evaluate_alert.return_value = are.RefereeVerdict(
                fire_probability=None, vetoed=False, mode="off", model_available=False
            )
            scheduler_jobs.run_trap_monitor_job()

        assert mock_evaluate_alert.call_count == 1
        call_args = mock_evaluate_alert.call_args.args
        assert call_args[0] == are.CONFLUENCE_ENGINE
        assert call_args[1] == "CONF1"
        assert call_args[2] == "bullish"

    def test_fires_alert_when_ticker_exchange_open(self):
        from scheduling import scheduler_jobs

        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'TrapMonitor'")
            conn.commit()
        finally:
            conn.close()

        with patch(
            "alerts.bull_bear_trap_engine.TrapEngine.run_scan",
            return_value=[self._row("AAPL")],
        ), patch("scheduling.scheduler_jobs.is_quote_settled", return_value=True), \
           patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_trap_monitor_job()

        mock_notify.assert_called_once()

    def test_referee_veto_suppresses_alert_before_dedup_gate(self):
        from scheduling import scheduler_jobs
        from alerts.alert_referee_engine import RefereeVerdict

        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'TrapMonitor'")
            conn.commit()
        finally:
            conn.close()

        with patch(
            "alerts.bull_bear_trap_engine.TrapEngine.run_scan",
            return_value=[self._row("AAPL")],
        ), patch("scheduling.scheduler_jobs.is_quote_settled", return_value=True), \
           patch("alerts.alert_referee_engine.evaluate_alert", return_value=RefereeVerdict(
               fire_probability=0.1, vetoed=True, mode="active", model_available=True,
           )) as mock_evaluate, \
           patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs.run_trap_monitor_job()

        mock_evaluate.assert_called_once()
        mock_notify.assert_not_called()

    def test_every_referee_evaluation_in_one_run_shares_one_readiness_cache(self):
        from scheduling import scheduler_jobs
        from alerts.alert_referee_engine import RefereeVerdict

        rows = [self._row(t) for t in ("RDY1", "RDY2", "RDY3")]
        with patch("alerts.bull_bear_trap_engine.TrapEngine.run_scan", return_value=rows), \
             patch("scheduling.scheduler_jobs.is_quote_settled", return_value=True), \
             patch("alerts.alert_referee_engine.evaluate_alert", return_value=RefereeVerdict(
                 fire_probability=0.1, vetoed=True, mode="active", model_available=True,
             )) as mock_evaluate, \
             patch("scheduling.scheduler_jobs.notify"):
            scheduler_jobs.run_trap_monitor_job()

        caches = [call.kwargs["readiness_cache"] for call in mock_evaluate.call_args_list]
        assert len(caches) == 3
        assert caches[0] is caches[1] is caches[2]


# ── _load_history() — auto-fetch ──────────────────────────────────────────────

class TestLoadHistoryAutoFetch:
    """_load_history() goes through data_engine.load_or_fetch_daily_history, so a fetched ticker
    gets the same cleaning and atomic write as every other daily-history writer."""

    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def test_returns_df_when_parquet_already_exists(self, tmp_path):
        df = _make_fetch_df()
        pq = tmp_path / "EXIST.parquet"
        df.to_parquet(pq, engine="pyarrow")
        with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path):
            result = self.engine._load_history("EXIST")
        assert result is not None
        assert len(result) == 60
        assert list(result.columns) == ["Open", "High", "Low", "Close", "Volume"]

    def test_auto_fetches_and_writes_parquet_when_missing(self, tmp_path):
        fetch_df = _make_fetch_df()
        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history",
                  return_value={"NEWT": fetch_df}),
            patch("time_engine.is_market_open", return_value=False),
        ):
            result = self.engine._load_history("NEWT")
        assert result is not None, "Expected DataFrame after auto-fetch"
        assert (tmp_path / "NEWT.parquet").exists(), "Parquet must be written to disk"
        assert not list(tmp_path.glob("*.tmp")), "Atomic writer must not leave a temp file behind"

    def test_fetched_history_goes_through_prepare_daily_history(self, tmp_path):
        fetch_df = _make_fetch_df()
        repaired = fetch_df.copy()
        repaired["Close"] = repaired["Close"] * 2
        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history", return_value={"TRAPREPAIR": fetch_df}),
            patch("daily_history_writer.apply_saved_repairs", return_value=repaired.tz_localize(None)) as repair,
            patch("time_engine.is_market_open", return_value=False),
        ):
            result = self.engine._load_history("TRAPREPAIR")
        repair.assert_called_once()
        assert result["Close"].iloc[-1] == pytest.approx(repaired["Close"].iloc[-1])
        saved = pd.read_parquet(tmp_path / "TRAPREPAIR.parquet")
        assert saved["Close"].iloc[-1] == pytest.approx(repaired["Close"].iloc[-1])

    def test_in_progress_bar_is_trimmed_from_fetched_history(self, tmp_path):
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).date()
        n = 60
        idx = pd.date_range(end=pd.Timestamp(today), periods=n, freq="D")
        prices = np.linspace(90.0, 100.0, n)
        fetch_df = pd.DataFrame({
            "Open": prices, "High": prices + 1.0, "Low": prices - 1.0,
            "Close": prices, "Volume": np.full(n, 1_000_000.0),
        }, index=idx)
        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history", return_value={"TRAPFORMING": fetch_df}),
            patch("time_engine.is_market_open", return_value=True),
        ):
            result = self.engine._load_history("TRAPFORMING")
        assert result.index[-1].date() < today
        assert len(pd.read_parquet(tmp_path / "TRAPFORMING.parquet")) == n - 1

    def test_returns_none_when_fetch_returns_empty(self, tmp_path):
        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history",
                  return_value={}),
        ):
            result = self.engine._load_history("NOPE")
        assert result is None
        assert not (tmp_path / "NOPE.parquet").exists()

    def test_returns_none_when_fetch_raises(self, tmp_path):
        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history",
                  side_effect=Exception("network error")),
        ):
            result = self.engine._load_history("FAIL")
        assert result is None

    def test_returns_none_when_parquet_lacks_ohlcv_columns(self, tmp_path):
        pd.DataFrame({"Close": [1.0] * 30}, index=pd.date_range("2026-01-01", periods=30, freq="B")).to_parquet(
            tmp_path / "NOVOL.parquet", engine="pyarrow")
        with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path):
            assert self.engine._load_history("NOVOL") is None


class TestGetTickerList:
    """TBILL-{txn_id} synthetic tickers have no Yahoo Finance listing (see AGENTS.md's
    Treasury Bill section) — must never enter the scan list _load_history() later fetches."""

    def test_tbill_ticker_excluded_from_portfolio_scope(self):
        engine = TrapEngine(_CFG)
        engine.proxy_tickers = []
        engine.monitor_portfolio = True
        holdings = {"AAPL": {}, "TBILL-606": {}}
        with patch("accounts.accounts_engine.get_combined_holdings", return_value=holdings):
            tickers = engine._get_ticker_list()
        assert "AAPL" in tickers
        assert not any(t.startswith("TBILL-") for t in tickers)

    def test_watchlist_excluded_by_default(self):
        engine = TrapEngine(_CFG)
        engine.proxy_tickers = []
        engine.monitor_portfolio = False
        assert engine.monitor_watchlist is False
        with patch("db.database.get_watchlist_tickers", return_value=["NVDA"]) as mock_wl:
            tickers = engine._get_ticker_list()
        mock_wl.assert_not_called()
        assert "NVDA" not in tickers

    def test_watchlist_included_when_enabled(self):
        engine = TrapEngine(_CFG)
        engine.proxy_tickers = []
        engine.monitor_portfolio = False
        engine.monitor_watchlist = True
        with patch("db.database.get_watchlist_tickers", return_value=["nvda"]):
            tickers = engine._get_ticker_list()
        assert "NVDA" in tickers

    def test_watchlist_ignored_ticker_excluded(self):
        engine = TrapEngine(_CFG)
        engine.proxy_tickers = []
        engine.monitor_portfolio = False
        engine.monitor_watchlist = True
        engine.ignored_tickers = {"NVDA"}
        with patch("db.database.get_watchlist_tickers", return_value=["NVDA", "AMD"]):
            tickers = engine._get_ticker_list()
        assert "NVDA" not in tickers
        assert "AMD" in tickers


# ── _detect_bear_trap() ────────────────────────────────────────────────────────

def _make_bear_trap_df(
    n: int = 30,
    breakdown_low: float = 97.0,
    breakdown_close: float = 100.5,
    vol_ratio: float = 0.8,
) -> pd.DataFrame:
    """
    Prices flat at 100 for n-1 bars (lows at 99.9); one breakdown bar where the low
    clearly breaches the prior-20-day low (99.9) and the close recovers above it.
    The BB lower band (~99.8) serves as the computed support level.
    """
    base_vol      = 1_000_000.0
    stable_prices = np.full(n - 1, 100.0)
    stable_lows   = np.full(n - 1, 99.9)
    prices = np.append(stable_prices, breakdown_close)
    lows   = np.append(stable_lows, breakdown_low)
    vols   = np.append(np.full(n - 1, base_vol), base_vol * vol_ratio)
    return pd.DataFrame({
        "Open": prices, "High": prices + 0.1,
        "Low":  lows, "Close": prices, "Volume": vols,
    })


class TestDetectBearTrap:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def _run(self, df: pd.DataFrame) -> dict:
        close = df["Close"]
        vol   = df["Volume"]
        low   = df["Low"]
        bb    = ta.volatility.BollingerBands(close=close, window=20, window_dev=2)
        rsi14 = ta.momentum.RSIIndicator(close=close, window=14).rsi()
        return self.engine._detect_bear_trap(df, close, vol, low, bb, rsi14)

    def test_safe_when_no_support_breach(self):
        # Rising prices, low always above prior 20-day low → no breakdown
        result = self._run(_make_rising_df(n=35))
        assert result["level"] == "SAFE"

    def test_safe_with_insufficient_data(self):
        df = _make_rising_df(n=15)
        result = self._run(df)
        assert result["level"] == "SAFE"

    def test_confirmed_bear_trap_on_very_low_volume(self):
        # vol_ratio=0.5, below default bear_vol_ratio=1.20 → CONFIRMED
        result = self._run(_make_bear_trap_df(vol_ratio=0.5))
        assert result["level"] == "CONFIRMED_BEAR_TRAP"

    def test_possible_bear_trap_on_moderate_volume(self):
        # vol_ratio=1.5, above 1.20 threshold → POSSIBLE
        result = self._run(_make_bear_trap_df(vol_ratio=1.5))
        assert result["level"] == "POSSIBLE_BEAR_TRAP"

    def test_safe_when_close_did_not_recover_above_support(self):
        # breakdown_close=99.0 stays below the computed support (~99.8)
        result = self._run(_make_bear_trap_df(breakdown_close=99.0))
        assert result["level"] == "SAFE"

    def test_notes_present_on_confirmed(self):
        result = self._run(_make_bear_trap_df(vol_ratio=0.5))
        assert result.get("notes"), "Expected notes string on CONFIRMED_BEAR_TRAP"


# ── _detect_capitulation() ─────────────────────────────────────────────────────

def _make_capitulation_df(
    n: int = 40,
    vol_multiplier: float = 5.0,
    rsi_seed_low: bool = True,
    close_in_upper_half: bool = True,
) -> pd.DataFrame:
    """
    Declining prices (to drive RSI below 30) ending in a volume-climax bar.
    Historical volumes vary slightly so rolling std is non-zero (avoids the
    vol_std==0 guard that returns NONE before the gates are evaluated).
    """
    prices   = np.linspace(100.0, 60.0, n - 1) if rsi_seed_low else np.linspace(95.0, 90.0, n - 1)
    base_vol = 1_000_000.0
    rng      = np.random.default_rng(42)
    vols     = base_vol + rng.normal(0, 100_000, n - 1)
    vols     = np.clip(vols, 500_000, 2_000_000)
    cap_high  = prices[-1] + 5.0
    cap_low   = prices[-1] - 10.0
    cap_close = cap_high if close_in_upper_half else prices[-1] - 4.0
    prices = np.append(prices, cap_close)
    vols   = np.append(vols, base_vol * vol_multiplier)
    highs  = np.append(prices[:-1] + 1.0, cap_high)
    lows   = np.append(prices[:-1] - 1.0, cap_low)
    return pd.DataFrame({
        "Open": prices, "High": highs, "Low": lows,
        "Close": prices, "Volume": vols,
    })


class TestDetectCapitulation:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def _run(self, df: pd.DataFrame) -> dict:
        close = df["Close"]
        high  = df["High"]
        low   = df["Low"]
        vol   = df["Volume"]
        ema20 = ta.trend.EMAIndicator(close=close, window=20).ema_indicator()
        rsi14 = ta.momentum.RSIIndicator(close=close, window=14).rsi()
        return self.engine._detect_capitulation(df, close, high, low, vol, ema20, rsi14)

    def test_none_on_insufficient_data(self):
        df = _make_capitulation_df(n=20)
        result = self._run(df)
        assert result["level"] == "NONE"

    def test_none_when_volume_not_elevated(self):
        # vol_multiplier=1 → z-score near 0, gate_vol fails
        result = self._run(_make_capitulation_df(vol_multiplier=1.0))
        assert result["level"] == "NONE"

    def test_capitulation_forming_on_all_gates_met_upper_close(self):
        # Large volume spike + oversold RSI + close in upper half of range
        result = self._run(_make_capitulation_df(vol_multiplier=5.0, close_in_upper_half=True))
        assert result["level"] == "CAPITULATION_FORMING"

    def test_watch_when_close_in_lower_half(self):
        result = self._run(_make_capitulation_df(vol_multiplier=5.0, close_in_upper_half=False))
        assert result["level"] == "WATCH"

    def test_vol_zscore_present_in_result(self):
        result = self._run(_make_capitulation_df(vol_multiplier=5.0))
        assert "vol_zscore" in result


# ── _detect_wyckoff() ─────────────────────────────────────────────────────────

def _make_wyckoff_df() -> pd.DataFrame:
    """
    Three-phase series (n=60):
      Phase 1 (bars 0-29):  downtrend 100→75 — seeds the prior-downtrend gate.
      Phase 2 (bars 30-39): moderate consolidation ±1.5 — widens BB to ~5% so the
                             20-day max BB used by gate_squeeze is clearly larger.
      Phase 3 (bars 40-59): tight squeeze ±0.1 — BB width drops to ~0.3%, well below
                             both the 2% threshold and 70% of the phase-2 max.
    """
    phase1 = np.linspace(100.0, 75.0, 30)
    phase2 = 75.0 + np.sin(np.linspace(0, 2 * np.pi, 10)) * 1.5
    phase3 = 75.0 + np.sin(np.linspace(0, np.pi, 20)) * 0.1
    prices = np.concatenate([phase1, phase2, phase3])
    vols   = np.concatenate([
        np.full(30, 2_000_000.0),
        np.full(10,   800_000.0),
        np.full(20,   200_000.0),
    ])
    return pd.DataFrame({
        "Open": prices, "High": prices + 0.05,
        "Low":  prices - 0.05, "Close": prices,
        "Volume": vols,
    })


class TestDetectWyckoff:
    def setup_method(self):
        self.engine = TrapEngine(_CFG)

    def _run(self, df: pd.DataFrame) -> dict:
        close = df["Close"]
        vol   = df["Volume"]
        bb    = ta.volatility.BollingerBands(close=close, window=20, window_dev=2)
        atr   = ta.volatility.AverageTrueRange(
            high=df["High"], low=df["Low"], close=close, window=14
        ).average_true_range()
        return self.engine._detect_wyckoff(df, close, vol, bb, atr)

    def test_none_on_insufficient_data(self):
        df = _make_rising_df(n=20)
        result = self._run(df)
        assert result["level"] == "NONE"

    def test_none_when_prices_rising_and_volatile(self):
        # Rising prices → BB width not at historical minimum → gate fails
        result = self._run(_make_rising_df(n=50))
        assert result["level"] == "NONE"

    def test_accumulation_phase_on_tight_consolidation_after_downtrend(self):
        result = self._run(_make_wyckoff_df())
        assert result["level"] in ("ACCUMULATION_PHASE", "SQUEEZE_FORMING"), (
            f"Expected accumulation signal, got {result['level']!r}"
        )

    def test_bb_width_present_in_result(self):
        result = self._run(_make_wyckoff_df())
        assert "bb_width" in result


# ── Trap Phase History DB functions ───────────────────────────────────────────

class TestTrapPhaseHistoryDB:
    def test_trap_phase_history_table_created(self):
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='trap_phase_history'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None

    def test_log_trap_phase_insert_and_ignore(self):
        db.log_trap_phase("TESTIGN1", "BULL_TRAP_RISK", "2020-01-01", 100.0, "2020-01-01 10:00:00")
        db.log_trap_phase("TESTIGN1", "NEUTRAL", "2020-01-01", 99.0, "2020-01-01 14:00:00")
        conn = db.get_connection()
        try:
            rows = conn.execute(
                "SELECT phase, close_price FROM trap_phase_history WHERE ticker='TESTIGN1' AND scan_date='2020-01-01'"
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["phase"] == "BULL_TRAP_RISK"
        assert rows[0]["close_price"] == 100.0

    def test_log_trap_phase_stores_referee_feature_columns(self):
        db.log_trap_phase(
            "TESTFEAT1", "BULL_TRAP_RISK", "2020-02-01", 100.0, "2020-02-01 10:00:00",
            rsi=38.5, ema_distance=-4.2, bull_trap_vol_ratio=0.6, cap_vol_zscore=1.2, wyckoff_bb_width=2.5,
        )
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT rsi, ema_distance, bull_trap_vol_ratio, cap_vol_zscore, wyckoff_bb_width "
                "FROM trap_phase_history WHERE ticker='TESTFEAT1' AND scan_date='2020-02-01'"
            ).fetchone()
        finally:
            conn.close()
        assert row["rsi"] == 38.5
        assert row["ema_distance"] == -4.2
        assert row["bull_trap_vol_ratio"] == 0.6
        assert row["cap_vol_zscore"] == 1.2
        assert row["wyckoff_bb_width"] == 2.5

    def test_get_unresolved_trap_phases_filters(self):
        db.log_trap_phase("TESTFILT1", "BEAR_TRAP_RISK", "2019-01-01", 50.0, "2019-01-01 10:00:00")
        db.log_trap_phase("TESTFILT2", "ACCUMULATION",  "2099-12-31", 80.0, "2099-12-31 10:00:00")
        rows = db.get_unresolved_trap_phases("2020-01-01", "2020-01-01")
        tickers = [r["ticker"] for r in rows]
        assert "TESTFILT1" in tickers
        assert "TESTFILT2" not in tickers

    def test_update_trap_phase_actual_14d(self):
        db.log_trap_phase("TESTUPD14", "CAPITULATION_FORMING", "2019-02-01", 60.0, "2019-02-01 09:00:00")
        conn = db.get_connection()
        try:
            row_id = conn.execute(
                "SELECT id FROM trap_phase_history WHERE ticker='TESTUPD14'"
            ).fetchone()["id"]
        finally:
            conn.close()
        db.update_trap_phase_actual(row_id, 14, 65.0, "2019-02-15", 1)
        conn = db.get_connection()
        try:
            updated = dict(conn.execute(
                "SELECT actual_price_14d, actual_date_14d, direction_correct_14d FROM trap_phase_history WHERE id=?",
                (row_id,)
            ).fetchone())
        finally:
            conn.close()
        assert updated["actual_price_14d"] == 65.0
        assert updated["actual_date_14d"] == "2019-02-15"
        assert updated["direction_correct_14d"] == 1

    def test_update_trap_phase_actual_30d(self):
        db.log_trap_phase("TESTUPD30", "ACTIVE_SELLOFF", "2019-03-01", 100.0, "2019-03-01 09:00:00")
        conn = db.get_connection()
        try:
            row_id = conn.execute(
                "SELECT id FROM trap_phase_history WHERE ticker='TESTUPD30'"
            ).fetchone()["id"]
        finally:
            conn.close()
        db.update_trap_phase_actual(row_id, 30, 88.0, "2019-03-31", 1)
        conn = db.get_connection()
        try:
            updated = dict(conn.execute(
                "SELECT actual_price_30d, actual_date_30d, direction_correct_30d FROM trap_phase_history WHERE id=?",
                (row_id,)
            ).fetchone())
        finally:
            conn.close()
        assert updated["actual_price_30d"] == 88.0
        assert updated["actual_date_30d"] == "2019-03-31"
        assert updated["direction_correct_30d"] == 1

    def test_get_trap_phase_accuracy_empty(self):
        result = db.get_trap_phase_accuracy()
        assert "phases" in result
        assert "overall" in result
        assert isinstance(result["phases"], list)

    def test_get_trap_phase_accuracy_aggregates(self):
        conn = db.get_connection()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO trap_phase_history
                   (ticker, phase, scan_date, scan_ts, close_price, direction_correct_14d, direction_correct_30d)
                   VALUES (?,?,?,?,?,?,?)""",
                ("TESTAGG1", "BULL_TRAP_RISK", "2018-01-01", "2018-01-01 10:00:00", 100.0, 1, 1),
            )
            conn.execute(
                """INSERT OR IGNORE INTO trap_phase_history
                   (ticker, phase, scan_date, scan_ts, close_price, direction_correct_14d, direction_correct_30d)
                   VALUES (?,?,?,?,?,?,?)""",
                ("TESTAGG2", "BULL_TRAP_RISK", "2018-01-02", "2018-01-02 10:00:00", 100.0, 0, 0),
            )
            conn.commit()
        finally:
            conn.close()
        result = db.get_trap_phase_accuracy()
        bt_row = next((r for r in result["phases"] if r["phase"] == "BULL_TRAP_RISK"), None)
        assert bt_row is not None
        assert bt_row["resolved_14d"] >= 2
        assert bt_row["accuracy_14d"] == 50.0


class TestTrapAccuracyAPIEndpoint:
    def test_trap_accuracy_api_returns_200(self, client):
        resp = client.get("/api/trap-monitor/accuracy")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert "phases" in data
        assert "overall" in data


# ── fill_trap_phase_actuals() ─────────────────────────────────────────────────

class TestFillTrapPhaseActuals:
    """
    fill_trap_phase_actuals() back-fills actual prices and direction_correct flags
    for trap_phase_history rows whose horizon (14d / 30d) has elapsed.
    """

    @staticmethod
    def _seed_phase(scan_date: str, phase: str = "BULL_TRAP_RISK", close_price: float = 100.0) -> int:
        conn = db.get_connection()
        try:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO trap_phase_history
                   (ticker, phase, scan_date, scan_ts, close_price)
                   VALUES ('FTATST', ?, ?, ?, ?)""",
                (phase, scan_date, f"{scan_date} 10:00:00", close_price),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def _cleanup():
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM trap_phase_history WHERE ticker='FTATST'")
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _read_row(scan_date: str) -> dict:
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM trap_phase_history WHERE ticker='FTATST' AND scan_date=?",
                (scan_date,),
            ).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()

    def test_returns_zero_when_no_pending_rows(self):
        count = fill_trap_phase_actuals()
        assert count == 0

    def test_back_fills_14d_outcome_from_parquet(self, tmp_path):
        # Seed a BULL_TRAP_RISK phase flagged 20 days ago at close=100.
        from datetime import date, timedelta
        scan_date = (date.today() - timedelta(days=20)).strftime("%Y-%m-%d")
        self._seed_phase(scan_date, close_price=100.0)
        try:
            # Build a parquet file covering scan_date through today with price going down (correct prediction).
            n = 30
            idx = pd.date_range(scan_date, periods=n, freq="D")
            prices = np.linspace(100.0, 90.0, n)  # declining — BULL_TRAP "down" prediction correct
            df = pd.DataFrame({"Close": prices, "Open": prices, "High": prices + 1, "Low": prices - 1, "Volume": np.ones(n)}, index=idx)
            pq_path = tmp_path / "FTATST.parquet"
            df.to_parquet(pq_path, engine="pyarrow")

            with patch("alerts.bull_bear_trap_engine.HISTORICAL_DIR", tmp_path):
                count = fill_trap_phase_actuals()

            row = self._read_row(scan_date)
            assert count >= 1, "Expected at least one outcome filled"
            assert row.get("actual_price_14d") is not None, "14d actual price must be recorded"
            assert row.get("direction_correct_14d") == 1, "Declining price is correct for BULL_TRAP_RISK (expected 'down')"
        finally:
            self._cleanup()

    def test_neutral_phase_skipped(self, tmp_path):
        # NEUTRAL rows are excluded by get_unresolved_trap_phases (phase != 'NEUTRAL').
        from datetime import date, timedelta
        scan_date = (date.today() - timedelta(days=20)).strftime("%Y-%m-%d")
        conn = db.get_connection()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO trap_phase_history
                   (ticker, phase, scan_date, scan_ts, close_price)
                   VALUES ('FTATST', 'NEUTRAL', ?, ?, 100.0)""",
                (scan_date, f"{scan_date} 10:00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        try:
            n = 30
            idx = pd.date_range(scan_date, periods=n, freq="D")
            prices = np.linspace(100.0, 90.0, n)
            df = pd.DataFrame({"Close": prices, "Open": prices, "High": prices + 1, "Low": prices - 1, "Volume": np.ones(n)}, index=idx)
            (tmp_path / "FTATST.parquet").write_bytes(b"")  # parquet intentionally absent → 0 outcomes
            with patch("alerts.bull_bear_trap_engine.HISTORICAL_DIR", tmp_path):
                count = fill_trap_phase_actuals()
            assert count == 0, "NEUTRAL phase rows must not be resolved"
        finally:
            self._cleanup()


class TestPhaseLabel:
    def test_known_phases(self):
        assert phase_label("BULL_TRAP_RISK") == "Bull Trap Risk"
        assert phase_label("CAPITULATION_FORMING") == "Capitulation"
        assert phase_label("BEAR_TRAP_RISK") == "Bear Trap Risk"
        assert phase_label("ACCUMULATION") == "Accumulation"
        assert phase_label("ACTIVE_SELLOFF") == "Active Selloff"
        assert phase_label("NEUTRAL") == "Neutral"

    def test_unknown_phase_falls_back_to_raw_value(self):
        assert phase_label("SOME_FUTURE_PHASE") == "SOME_FUTURE_PHASE"

    def test_none_falls_back_to_neutral(self):
        assert phase_label(None) == "Neutral"
