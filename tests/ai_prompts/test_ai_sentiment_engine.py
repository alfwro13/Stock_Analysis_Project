"""
tests/test_ai_sentiment_engine.py — AISentimentPromptEngine unit tests

Covers:
  • _fmt_events: empty list returns "no events" placeholder; populated list includes event names
  • generate_us_prompt: raises ValueError for unknown mode; returns non-empty string for all 4
    US modes; result is cached on second call
  • generate_uk_prompt: raises ValueError for unknown mode; returns non-empty string for all 5
    UK modes; "UK vs US Comparison" and "UK Investor in US Exposure" include both data blocks
"""

import sys
from pathlib import Path

import pytest
from datetime import timedelta

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import time_engine
from db import database as _db_module
from ai_prompts.ai_sentiment_engine import AISentimentPromptEngine, _ALLOWED_US_MODES, _ALLOWED_UK_MODES


# ── seed helpers ──────────────────────────────────────────────────────────────

def _seed(conn):
    conn.execute(
        """INSERT OR REPLACE INTO market_regimes
           (date, us_regime_label, us_turbulence, uk_regime_label, uk_turbulence,
            ai_hmm_state, vix_close, spy_volatility, ftse_volatility,
            price_hmm_state, price_hmm_label, price_hmm_prob)
           VALUES ('2026-06-20','Low Vol',0.4,'Low Vol',0.3,1,14.5,10.2,9.8,0,'Bull',0.88)"""
    )
    conn.execute(
        """INSERT OR REPLACE INTO macro_indicators
           (date, us_cpi_inflation, us_yield_curve, us_high_yield_spread, us_m2,
            uk_cpi_inflation, uk_corporate_spread, uk_m4)
           VALUES ('2026-06-20', 3.2, -0.5, 3.1, 21000.0, 2.8, 1.5, 3100.0)"""
    )
    conn.execute(
        """INSERT OR REPLACE INTO macro_regimes
           (date, tnx_close, tyx_close, dxy_close, us_threat_level, us_yield_velocity,
            yield_curve_inverted, days_inverted, uk_gilt_close, gbpusd_close,
            uk_threat_level, uk_yield_velocity)
           VALUES ('2026-06-20', 4.5, 4.8, 104.2, 'GREEN', 0.05, 0, 0, 4.1, 1.27, 'GREEN', 0.02)"""
    )
    conn.execute(
        """INSERT OR REPLACE INTO ai_contagion_snapshots
           (scan_ts, leader_count, etf_count, alert_fired, payload_json)
           VALUES ('2026-06-20 12:00:00', 0, 0, 0, '{"tickers":[],"severity_score":0.0}')"""
    )
    conn.commit()


def _unseed():
    conn = None
    try:
        conn = _db_module.get_connection()
        conn.execute("DELETE FROM ai_contagion_snapshots WHERE scan_ts = '2026-06-20 12:00:00'")
        conn.execute("DELETE FROM macro_regimes WHERE date = '2026-06-20'")
        conn.execute("DELETE FROM macro_indicators WHERE date = '2026-06-20'")
        conn.execute("DELETE FROM market_regimes WHERE date = '2026-06-20'")
        conn.commit()
    finally:
        if conn:
            conn.close()


# ── _fmt_events ───────────────────────────────────────────────────────────────

class TestFmtEvents:
    def setup_method(self):
        self.engine = AISentimentPromptEngine()

    def test_empty_list_returns_placeholder(self):
        result = self.engine._fmt_events([])
        assert "No events found" in result

    def test_an_event_with_history_adds_its_sentences(self):
        events = [{"event_name": "CPI", "event_date": "2026-06-21", "forecast_val": 3.1, "previous_val": 3.3,
                   "history": {"results": 12, "above": 7, "in_line": 2, "below": 3}}]
        result = self.engine._fmt_events(events)
        assert "CPI on 2026-06-21: forecast=3.1, prev=3.3. Last 3 years: above forecast 7 of 12 times, in line 2, below 3." in result

    def test_an_event_without_history_ends_after_the_previous_value(self):
        events = [{"event_name": "NFP", "event_date": "2026-06-21", "forecast_val": 180, "previous_val": 175, "history": {}}]
        assert self.engine._fmt_events(events).endswith("forecast=180, prev=175")

    def test_multiple_events_all_appear_in_the_order_given(self):
        events = [
            {"event_name": "CPI", "event_date": "2026-06-21", "forecast_val": 3.1, "previous_val": 3.3, "history": {}},
            {"event_name": "NFP", "event_date": "2026-06-22", "forecast_val": 180, "previous_val": 175, "history": {}},
        ]
        result = self.engine._fmt_events(events)
        assert result.index("CPI") < result.index("NFP")


# ── generate_us_prompt ────────────────────────────────────────────────────────

class TestGenerateUsPrompt:
    def setup_method(self):
        self.engine = AISentimentPromptEngine()
        conn = _db_module.get_connection()
        _seed(conn)
        conn.close()

    def teardown_method(self):
        _unseed()

    def test_invalid_mode_raises(self):
        with pytest.raises(ValueError):
            self.engine.generate_us_prompt("Not A Real Mode")

    @pytest.mark.parametrize("mode", list(_ALLOWED_US_MODES))
    def test_all_us_modes_return_nonempty_string(self, mode):
        result = self.engine.generate_us_prompt(mode)
        assert isinstance(result, str)
        assert len(result) > 50

    def test_us_data_block_header_present(self):
        result = self.engine.generate_us_prompt("US Market Health Check")
        assert "US MARKET DATA" in result

    def test_result_is_cached(self):
        mode = "Recession Radar"
        r1 = self.engine.generate_us_prompt(mode)
        r2 = self.engine.generate_us_prompt(mode)
        assert r1 is r2


# ── generate_uk_prompt ────────────────────────────────────────────────────────

class TestGenerateUkPrompt:
    def setup_method(self):
        self.engine = AISentimentPromptEngine()
        conn = _db_module.get_connection()
        _seed(conn)
        conn.close()

    def teardown_method(self):
        _unseed()

    def test_invalid_mode_raises(self):
        with pytest.raises(ValueError):
            self.engine.generate_uk_prompt("Not A Real Mode")

    @pytest.mark.parametrize("mode", list(_ALLOWED_UK_MODES))
    def test_all_uk_modes_return_nonempty_string(self, mode):
        result = self.engine.generate_uk_prompt(mode)
        assert isinstance(result, str)
        assert len(result) > 50

    def test_uk_data_block_header_present(self):
        result = self.engine.generate_uk_prompt("UK Market Health Check")
        assert "UK MARKET DATA" in result

    def test_comparison_modes_include_us_block(self):
        for mode in ("UK vs US Comparison", "UK Investor in US Exposure"):
            result = self.engine.generate_uk_prompt(mode)
            assert "US MARKET DATA" in result
            assert "UK MARKET DATA" in result

    def test_non_comparison_modes_exclude_us_block(self):
        result = self.engine.generate_uk_prompt("UK Market Health Check")
        assert "US MARKET DATA" not in result

    def test_result_is_cached(self):
        mode = "Pound & Gilt Impact"
        r1 = self.engine.generate_uk_prompt(mode)
        r2 = self.engine.generate_uk_prompt(mode)
        assert r1 is r2


@pytest.mark.restore_tables("macro_indicators", "macro_publication_dates", "macro_regimes")
@pytest.mark.parametrize("inverted, shown", [(None, "N/A"), (0, "No"), (1, "Yes")])
def test_us_prompt_shows_unknown_inversion_and_frozen_figures_as_na(inverted, shown):
    today = time_engine.now_local().date()
    conn = _db_module.get_connection()
    conn.execute("DELETE FROM macro_indicators")
    conn.execute("DELETE FROM macro_publication_dates")
    conn.execute("INSERT INTO macro_indicators (date, us_cpi_inflation, us_yield_curve) VALUES (?, 3.2, 0.5)", (today.isoformat(),))
    conn.execute("INSERT INTO macro_publication_dates (indicator, published_on) VALUES ('us_cpi_inflation', ?)",
                 ((today - timedelta(days=76)).isoformat(),))
    conn.execute("INSERT OR REPLACE INTO macro_regimes (date, yield_curve_inverted) VALUES ('2099-01-01', ?)", (inverted,))
    conn.commit()
    conn.close()
    prompt = AISentimentPromptEngine().generate_us_prompt("US Market Health Check")
    assert f"Yield Curve Inverted: {shown}\n" in prompt
    assert "US CPI Inflation (YoY): N/A\n" in prompt
    assert "US Yield Curve Spread: 0.500%" in prompt


@pytest.mark.restore_tables("market_regimes")
def test_a_newer_hmm_row_without_labels_leaves_the_labelled_volatility_and_its_date():
    conn = _db_module.get_connection()
    conn.execute("DELETE FROM market_regimes")
    conn.execute("INSERT INTO market_regimes (date, us_regime_label, us_turbulence, uk_regime_label, uk_turbulence, vix_close, ftse_volatility) "
                 "VALUES ('2031-03-01', 'Normal', 14.0, 'Raised', 24.0, 15.5, 23.0)")
    conn.execute("INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label) VALUES ('2031-03-02', 1, 'Chop')")
    conn.commit()
    conn.close()
    engine = AISentimentPromptEngine()
    us = engine.generate_us_prompt("US Market Health Check")
    uk = engine.generate_uk_prompt("UK Market Health Check")
    assert "(Normal, Raised or Extreme): Normal\nMarket Volatility, as of: 2031-03-01\nMarket Volatility, yearly rate: 14.00%\nVIX (Fear Gauge): 15.50" in us
    assert "(Normal, Raised or Extreme): Raised\nMarket Volatility, as of: 2031-03-01\nMarket Volatility, yearly rate: 24.00%\nFTSE Volatility: 23.00%" in uk
