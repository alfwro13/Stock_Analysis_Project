"""
tests/test_ai_regime_engine.py — AI Regime Prompt Engine unit tests

Covers:
  • _compute_transition_matrix: normal 3-state history, single-state (no transitions),
    empty input, unknown state values are ignored
  • _days_since_last_transition: steady state (never changed), recent transition,
    too-short history returns None
  • generate_prompt: raises ValueError for unknown mode, returns non-empty string
    for each allowed mode when DB has regime data, caches result within same day
"""

import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from db import database as _db_module
from ai_prompts.ai_regime_engine import AIRegimePromptEngine, _ALLOWED_MODES


# ── helpers ───────────────────────────────────────────────────────────────────

_SEED_DATE = "2026-06-20"


def _seed_regime(conn, date_str, state=0, label="Bull", prob=0.85, vix=15.0):
    conn.execute(
        """INSERT OR REPLACE INTO market_regimes
           (date, price_hmm_state, price_hmm_label, price_hmm_prob, vix_close, spy_volatility,
            us_turbulence, uk_turbulence, us_regime_label, uk_regime_label)
           VALUES (?, ?, ?, ?, ?, ?, 0.5, 0.5, 'Low Vol', 'Low Vol')""",
        (date_str, state, label, prob, vix, 12.0),
    )
    conn.execute(
        """INSERT OR REPLACE INTO macro_regimes
           (date, us_threat_level, tnx_close, tyx_close, yield_curve_inverted, days_inverted)
           VALUES (?, 'GREEN', 4.5, 4.8, 0, 0)""",
        (date_str,),
    )
    conn.commit()


# ── _compute_transition_matrix ────────────────────────────────────────────────

class TestComputeTransitionMatrix:
    def setup_method(self):
        self.engine = AIRegimePromptEngine()

    def test_empty_returns_no_data_lines(self):
        result = self.engine._compute_transition_matrix([])
        assert "no data" in result["text"]

    def test_single_entry_returns_no_data(self):
        result = self.engine._compute_transition_matrix([{"price_hmm_state": 0}])
        assert "no data" in result["text"]

    def test_steady_bull_100_pct_self_transition(self):
        history = [{"price_hmm_state": 0}] * 10
        result = self.engine._compute_transition_matrix(history)
        assert "100.0%" in result["text"]

    def test_transitions_between_two_states(self):
        # Alternating Bull→Chop→Bull→Chop...
        history = [{"price_hmm_state": i % 2} for i in range(10)]
        result = self.engine._compute_transition_matrix(history)
        text = result["text"]
        assert "Bull" in text
        assert "Chop" in text

    def test_unknown_state_ignored(self):
        history = [
            {"price_hmm_state": 0},
            {"price_hmm_state": 99},   # out-of-range
            {"price_hmm_state": 0},
        ]
        # Should not raise
        result = self.engine._compute_transition_matrix(history)
        assert "text" in result

    def test_none_state_ignored(self):
        history = [
            {"price_hmm_state": 0},
            {"price_hmm_state": None},
            {"price_hmm_state": 1},
        ]
        result = self.engine._compute_transition_matrix(history)
        assert "text" in result


# ── _days_since_last_transition ───────────────────────────────────────────────

class TestDaysSinceLastTransition:
    def setup_method(self):
        self.engine = AIRegimePromptEngine()

    def test_empty_returns_none(self):
        assert self.engine._days_since_last_transition([]) is None

    def test_single_entry_returns_none(self):
        assert self.engine._days_since_last_transition([{"price_hmm_state": 0, "date": "2026-01-01"}]) is None

    def test_all_same_state_returns_none(self):
        history = [{"price_hmm_state": 0, "date": f"2026-01-{d:02d}"} for d in range(1, 6)]
        # Never transitioned so the loop exhausts without finding a change
        assert self.engine._days_since_last_transition(history) is None

    def test_recent_transition_returns_positive_int(self):
        today = datetime.now(timezone.utc).date()
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()
        history = [
            {"price_hmm_state": 0, "date": str(yesterday)},
            {"price_hmm_state": 1, "date": str(today)},
        ]
        result = self.engine._days_since_last_transition(history)
        assert isinstance(result, int)
        assert result == 0   # transition happened today

    def test_transition_three_days_ago(self):
        base = datetime.now(timezone.utc)
        history = [
            {"price_hmm_state": 0, "date": (base - timedelta(days=5)).strftime("%Y-%m-%d")},
            {"price_hmm_state": 1, "date": (base - timedelta(days=3)).strftime("%Y-%m-%d")},
            {"price_hmm_state": 1, "date": (base - timedelta(days=2)).strftime("%Y-%m-%d")},
            {"price_hmm_state": 1, "date": (base - timedelta(days=1)).strftime("%Y-%m-%d")},
            {"price_hmm_state": 1, "date": base.strftime("%Y-%m-%d")},
        ]
        result = self.engine._days_since_last_transition(history)
        assert result == 3


# ── generate_prompt ───────────────────────────────────────────────────────────

class TestGeneratePrompt:
    @pytest.fixture(autouse=True)
    def _restore_regime_rows(self):
        tables = ("market_regimes", "macro_regimes")
        conn = None
        try:
            conn = _db_module.get_connection()
            saved = {t: conn.execute(f"SELECT * FROM {t} WHERE date = ?", (_SEED_DATE,)).fetchall() for t in tables}
        finally:
            if conn:
                conn.close()
        yield
        conn = None
        try:
            conn = _db_module.get_connection()
            for table, rows in saved.items():
                conn.execute(f"DELETE FROM {table} WHERE date = ?", (_SEED_DATE,))
                for row in rows:
                    cols = row.keys()
                    conn.execute(
                        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(row)
                    )
            conn.commit()
        finally:
            if conn:
                conn.close()

    def setup_method(self):
        self.engine = AIRegimePromptEngine()

    def test_invalid_mode_raises(self):
        with pytest.raises(ValueError):
            self.engine.generate_prompt("Not A Real Mode")

    @pytest.mark.parametrize("mode", list(_ALLOWED_MODES))
    def test_all_modes_return_nonempty_string(self, mode):
        conn = _db_module.get_connection()
        _seed_regime(conn, _SEED_DATE)
        conn.close()
        result = self.engine.generate_prompt(mode)
        assert isinstance(result, str)
        assert len(result) > 50

    def test_prompt_contains_data_block_header(self):
        conn = _db_module.get_connection()
        _seed_regime(conn, _SEED_DATE, state=2, label="High Volatility", prob=0.91)
        conn.close()
        result = self.engine.generate_prompt("Plain English Briefing")
        assert "MARKET REGIME SNAPSHOT" in result
        assert "High Volatility" in result

    def test_result_is_cached(self):
        conn = _db_module.get_connection()
        _seed_regime(conn, _SEED_DATE)
        conn.close()
        mode = "Red Flags Check"
        r1 = self.engine.generate_prompt(mode)
        r2 = self.engine.generate_prompt(mode)
        assert r1 is r2   # same object from cache

    def test_cache_clears_on_new_day(self):
        conn = _db_module.get_connection()
        _seed_regime(conn, _SEED_DATE)
        conn.close()
        mode = "Plain English Briefing"
        with patch("ai_prompts.ai_regime_engine.datetime") as mock_dt:
            mock_dt.now.return_value.strftime.return_value = "2026-06-20"
            self.engine.generate_prompt(mode)
            cache_size_day1 = len(self.engine._cache)

        # Simulate new day
        self.engine._cache_date = "2026-06-19"   # force stale
        with patch("ai_prompts.ai_regime_engine.datetime") as mock_dt:
            mock_dt.now.return_value.strftime.return_value = "2026-06-20"
            self.engine.generate_prompt(mode)

        assert len(self.engine._cache) == cache_size_day1


@pytest.mark.restore_tables("market_regimes", "macro_regimes", "price_hmm_states")
class TestGatherDataRegimeDaily:
    def test_regime_daily_comes_from_price_hmm_states_oldest_first(self):
        conn = _db_module.get_connection()
        try:
            conn.execute("DELETE FROM market_regimes")
            conn.execute("DELETE FROM price_hmm_states")
            _seed_regime(conn, "2026-06-22", state=0, label="Bull", prob=0.8)
            for date, state, label, prob in (
                ("2026-06-20", 1, "Chop", 0.6),
                ("2026-06-21", 2, "High Volatility", 0.7),
                ("2026-06-22", 0, "Bull", 0.8),
            ):
                conn.execute(
                    "INSERT INTO price_hmm_states (date, state, label, probability) VALUES (?, ?, ?, ?)",
                    (date, state, label, prob),
                )
            conn.commit()
        finally:
            conn.close()
        daily = AIRegimePromptEngine()._gather_data()["regime_daily"]
        assert daily == [
            {"date": "2026-06-20", "price_hmm_state": 1, "price_hmm_label": "Chop", "price_hmm_prob": 0.6},
            {"date": "2026-06-21", "price_hmm_state": 2, "price_hmm_label": "High Volatility", "price_hmm_prob": 0.7},
            {"date": "2026-06-22", "price_hmm_state": 0, "price_hmm_label": "Bull", "price_hmm_prob": 0.8},
        ]


@pytest.mark.restore_tables("market_regimes", "macro_regimes", "price_hmm_states")
@pytest.mark.parametrize("inverted, shown", [(None, "N/A"), (0, "No"), (1, "Yes")])
def test_prompt_shows_unknown_inversion_as_na(inverted, shown):
    conn = _db_module.get_connection()
    _seed_regime(conn, _SEED_DATE)
    conn.execute("INSERT OR REPLACE INTO macro_regimes (date, yield_curve_inverted) VALUES ('2099-01-01', ?)", (inverted,))
    conn.commit()
    conn.close()
    prompt = AIRegimePromptEngine().generate_prompt("Plain English Briefing")
    assert f"Yield Curve Inverted: {shown}\n" in prompt


@pytest.mark.restore_tables("market_regimes", "macro_regimes", "price_hmm_states")
def test_hmm_fields_and_volatility_fields_come_from_their_own_rows_and_dates():
    conn = _db_module.get_connection()
    conn.execute("DELETE FROM market_regimes")
    conn.execute("INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_prob, us_regime_label, vix_close, spy_volatility) "
                 "VALUES ('2031-03-01', 0, 'Bull', 0.8, 'Normal', 15.5, 12.25)")
    conn.execute("INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_prob) VALUES ('2031-03-02', 1, 'Chop', 0.7)")
    conn.execute("INSERT INTO market_regimes (date, market_stress_score) VALUES ('2031-03-03', 0.2)")
    conn.commit()
    conn.close()
    engine = AIRegimePromptEngine()
    data = engine._gather_data()
    assert data["regime"] == {"date": "2031-03-02", "price_hmm_state": 1, "price_hmm_label": "Chop", "price_hmm_prob": 0.7}
    assert data["volatility"] == {"date": "2031-03-01", "vix_close": 15.5, "spy_volatility": 12.25}
    prompt = engine.generate_prompt("Plain English Briefing")
    assert "VIX (Fear Gauge): 15.50\nSPY Annualised Volatility: 12.25%\nDate of VIX and SPY Volatility: 2031-03-01\n" in prompt
    assert "Chop" in prompt and "2031-03-02" in prompt
