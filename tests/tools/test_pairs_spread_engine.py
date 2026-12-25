"""
Pairs Spread Monitor Tests

Covers:
  • utils.normalize_currency_bucket() — GBp/GBP collapse to one bucket
  • compute_spread_zscore()        — known synthetic spread produces the expected z-score/direction
  • build_chart_series()           — normalized-price chart payload shape
  • PairsSpreadEngine._get_universe() — portfolio+watchlist scope vs universe scope
  • PairsSpreadEngine.run_scan()   — correlation threshold + currency bucketing end to end,
                                     full-replace-per-scope persistence into pairs_spread_results
  • run_pairs_spread_monitor_job() — alert gate fires above threshold, suppressed below
  • run_pairs_spread_universe_scan() — never dispatches alerts regardless of z-score
"""

from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from config import DEFAULT_CONFIG
from db import database as db
from db.schema import migrate_db
from utils import normalize_currency_bucket
from tools.pairs_spread_engine import (
    build_chart_series,
    direction_text,
    gap_note,
    PairsSpreadEngine,
    SCOPE_PORTFOLIO_WATCHLIST,
    SCOPE_UNIVERSE,
    compute_spread_zscore,
)

pytestmark = pytest.mark.restore_tables("alert_state", "pairs_spread_results", "scheduler_run_log", "stock_signals", "system_notifications")

T_A = "PSM_A"
T_B = "PSM_B"
T_C = "PSM_C"
T_D = "PSM_D"
T_E = "PSM_E"


ALERTS_ON = {"NOTIFICATIONS": {"PAIRS_SPREAD_MONITOR_ALERTS": {"ENABLED": True}}}


def _make_df(closes: list) -> pd.DataFrame:
    idx = pd.date_range("2025-01-02", periods=len(closes), freq="B")
    return pd.DataFrame({"Close": closes}, index=idx)


def _correlated_pair(n: int = 100, jump: float = 0.5):
    """close_a/close_b track identically for n-1 days, then diverge by `jump` in log-space
    on the final day — high correlation (pairs the threshold) plus an unmistakable z-score."""
    rng = np.random.default_rng(11)
    returns = rng.normal(0.0005, 0.01, n)
    close_a = 100 * np.exp(np.cumsum(returns))
    close_b = close_a.copy()
    close_b[-1] = close_a[-1] / np.exp(jump)
    return close_a.tolist(), close_b.tolist()


def _independent_series(n: int = 100, seed: int = 99):
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.0, 0.01, n)
    return (100 * np.exp(np.cumsum(returns))).tolist()


def _gentle_correlated_pair(n: int = 100):
    """close_b tracks close_a with a small independent noise term on every day — realistic
    ~0.99 return correlation (clears the 0.7 threshold) without any single-day outlier return
    that Pearson correlation would be sensitive to, unlike a one-off large jump."""
    rng = np.random.default_rng(11)
    common = rng.normal(0.0005, 0.01, n)
    noise = rng.normal(0.0, 0.0008, n)
    close_a = 100 * np.exp(np.cumsum(common))
    close_b = 100 * np.exp(np.cumsum(common - noise))
    return close_a.tolist(), close_b.tolist()


def _seed_currency(ticker: str, currency: str) -> None:
    conn = db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, 1.0, ?)",
        (ticker, currency),
    )
    conn.commit()
    conn.close()


def _aligned(a_end: float, b_end: float, n: int = 252) -> pd.DataFrame:
    return pd.DataFrame({"a": np.linspace(100, a_end, n), "b": np.linspace(50, b_end, n)})


class TestDirectionText:
    @pytest.mark.parametrize("a_end,b_end,expected", [
        (130, 55, "AAA has risen more than BBB over the past year"),
        (110, 65, "BBB has risen more than AAA over the past year"),
        (90, 30, "AAA has fallen less than BBB over the past year"),
        (120, 40, "AAA has risen and BBB has fallen over the past year"),
        (80, 60, "BBB has risen and AAA has fallen over the past year"),
        (100, 50, "AAA and BBB have changed by the same amount over the past year"),
    ])
    def test_wording_follows_the_price_changes(self, a_end, b_end, expected):
        assert direction_text(_aligned(a_end, b_end), "AAA", "BBB") == expected

    def test_short_window_is_named(self):
        assert direction_text(_aligned(130, 55, n=90), "AAA", "BBB").endswith("over the past 90 trading days")

    def test_direction_ignores_a_zscore_of_the_other_sign(self):
        """A rose far ahead early and gave most of it back: it is still ahead, but the gap is below its average."""
        n = 252
        a = np.concatenate([np.linspace(100, 160, n // 2), np.linspace(160, 105, n - n // 2)])
        result = compute_spread_zscore(T_A, T_B, _make_df(a.tolist())["Close"], _make_df([100.0] * n)["Close"])
        assert result["zscore"] < 0
        assert result["direction"] == f"{T_A} has risen more than {T_B} over the past year"


class TestGapNote:
    def test_far_gap_carries_the_whole_text(self):
        for z, days, period in ((2.0, 252, "year"), (-3.1, 90, "90 trading days")):
            assert gap_note(z, 2.0, days) == (
                f"Today's gap is far from its average over the past {period}. The app does not test whether such gaps close, "
                "and many never do. It is not a sign that either share is cheap or expensive."
            )

    def test_gap_below_the_threshold_is_not_called_far(self):
        note = gap_note(-1.999, 2.0, 252)
        assert "1.99 standard deviations" in note and "below the 2.00" in note
        assert "is far" not in note
        assert note.endswith("It is not a sign that either share is cheap or expensive.")

    def test_chart_carries_direction_and_note(self):
        close_a, close_b = _correlated_pair()
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_kwargs: _make_df(close_a) if t == T_A else _make_df(close_b)):
            far, near = build_chart_series(T_A, T_B, 2.0), build_chart_series(T_A, T_B, 99.0)
        assert far["direction"].startswith(T_A)
        assert far["gap_note"].startswith("Today's gap is far from its average over the past 100 trading days.")
        assert "below the 99.00" in near["gap_note"]


class TestStoredDirectionMigration:
    def test_clears_old_text_and_drops_old_columns(self):
        conn = db.get_connection()
        try:
            conn.execute("ALTER TABLE pairs_spread_results ADD COLUMN cheap_ticker TEXT")
            conn.execute("ALTER TABLE pairs_spread_results ADD COLUMN rich_ticker TEXT")
            new_text = f"{T_A} has risen more than {T_B} over the past year"
            conn.executemany(
                "INSERT INTO pairs_spread_results (pair_key, scope, ticker_a, ticker_b, zscore, direction, scan_ts) VALUES (?, 'universe', ?, ?, 1.5, ?, '2026-01-02')",
                [("zz:old", T_A, T_B, f"{T_A} rich vs {T_B}"), ("zz:new", T_A, T_B, new_text)],
            )
            conn.commit()
            for _ in range(2):
                migrate_db(conn, conn.cursor())
                rows = conn.execute("SELECT * FROM pairs_spread_results WHERE pair_key LIKE 'zz:%'").fetchall()
                assert {r["pair_key"]: (r["zscore"], r["direction"]) for r in rows} == {"zz:old": (1.5, None), "zz:new": (1.5, new_text)}
                assert not {"cheap_ticker", "rich_ticker"} & set(rows[0].keys())
        finally:
            conn.close()


class TestNormalizeCurrency:
    def test_gbp_and_gbx_collapse(self):
        assert normalize_currency_bucket("GBP") == normalize_currency_bucket("GBp") == "GBP"

    def test_other_currency_passthrough(self):
        assert normalize_currency_bucket("USD") == "USD"

    def test_none_passthrough(self):
        assert normalize_currency_bucket(None) is None
        assert normalize_currency_bucket("") is None


class TestComputeSpreadZscore:
    def test_known_divergence_produces_positive_zscore_and_direction(self):
        close_a, close_b = _correlated_pair()
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_kwargs: _make_df(close_a) if t == T_A else _make_df(close_b)):
            result = compute_spread_zscore(T_A, T_B)

        assert result is not None
        assert result["zscore"] > 2.0
        assert result["direction"].startswith((f"{T_A} has risen", f"{T_A} has fallen less"))

    def test_negative_divergence_flips_direction(self):
        close_a, close_b = _correlated_pair(jump=-0.5)
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_kwargs: _make_df(close_a) if t == T_A else _make_df(close_b)):
            result = compute_spread_zscore(T_A, T_B)

        assert result is not None
        assert result["zscore"] < -2.0
        assert result["direction"].startswith((f"{T_B} has risen", f"{T_B} has fallen less"))

    def test_none_when_history_missing(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert compute_spread_zscore(T_A, T_B) is None

    def test_none_when_insufficient_overlap(self):
        short_a = _make_df([100.0] * 10)
        short_b = _make_df([100.0] * 10)
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_kwargs: short_a if t == T_A else short_b):
            assert compute_spread_zscore(T_A, T_B) is None

    def test_accepts_preloaded_closes_without_fetching(self):
        close_a, close_b = _correlated_pair()
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history") as mock_load:
            result = compute_spread_zscore(T_A, T_B, _make_df(close_a)["Close"], _make_df(close_b)["Close"])
        mock_load.assert_not_called()
        assert result is not None


class TestBuildChartSeries:
    def test_chart_payload_shape(self):
        close_a, close_b = _correlated_pair()
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history",
                   side_effect=lambda t, **_kwargs: _make_df(close_a) if t == T_A else _make_df(close_b)):
            chart = build_chart_series(T_B, T_A)  # order-independent — sorted internally

        assert chart is not None
        assert chart["ticker_a"] == T_A
        assert chart["ticker_b"] == T_B
        assert len(chart["dates"]) == len(chart["normalized_a"]) == len(chart["normalized_b"])
        assert len(chart["close_a"]) == len(chart["close_b"]) == len(chart["dates"])
        # Both series are indexed to 100 at the start of the window.
        assert chart["normalized_a"][0] == pytest.approx(100.0)
        assert chart["normalized_b"][0] == pytest.approx(100.0)
        assert chart["correlation"] is not None
        assert chart["zscore"] is not None

    def test_none_when_history_missing(self):
        with patch("helpers.price_history_helpers.load_or_fetch_daily_history", return_value=None):
            assert build_chart_series(T_A, T_B) is None


class TestGetUniverse:
    def test_portfolio_watchlist_scope_delegates_to_shared_helper(self):
        engine = PairsSpreadEngine({})
        with patch("tools.pairs_spread_engine.get_portfolio_watchlist_tickers",
                   return_value=[T_A, T_B]) as mock_helper:
            universe = engine._get_universe(SCOPE_PORTFOLIO_WATCHLIST)
        mock_helper.assert_called_once_with()
        assert universe == [T_A, T_B]

    def test_universe_scope_uses_market_universe_not_holdings(self):
        engine = PairsSpreadEngine({})
        with patch("tools.pairs_spread_engine.get_universe_tickers", return_value=[T_A, T_B]), \
             patch("tools.pairs_spread_engine.get_portfolio_watchlist_tickers",
                   return_value=[T_C, T_D]):
            universe = engine._get_universe(SCOPE_UNIVERSE)
        assert universe == sorted([T_A, T_B])


class TestRunScan:
    def _seed_universe_and_prices(self):
        close_a, close_b = _gentle_correlated_pair()
        close_c = _independent_series(seed=7)
        _seed_currency(T_A, "USD")
        _seed_currency(T_B, "USD")
        _seed_currency(T_C, "USD")
        _seed_currency(T_D, "GBP")  # different currency bucket than A/B/C

        def _loader(t, **_kwargs):
            return {
                T_A: _make_df(close_a),
                T_B: _make_df(close_b),
                T_C: _make_df(close_c),
                T_D: _make_df(close_a),  # would correlate with A if currency didn't split it out
            }.get(t)

        return _loader

    def _run(self, engine, loader, scope=SCOPE_PORTFOLIO_WATCHLIST):
        with patch("tools.pairs_spread_engine.get_portfolio_watchlist_tickers",
                   return_value=sorted([T_A, T_B, T_C, T_D])), \
             patch("helpers.price_history_helpers.load_or_fetch_daily_history", side_effect=loader):
            return engine.run_scan(scope=scope)

    def test_correlated_same_currency_pair_saved(self):
        loader = self._seed_universe_and_prices()
        engine = PairsSpreadEngine({})
        results = self._run(engine, loader)

        pairs = {r["pair_key"] for r in results}
        assert f"{SCOPE_PORTFOLIO_WATCHLIST}:{T_A}:{T_B}" in pairs, "Highly correlated same-currency pair must be flagged"
        assert all(r["scope"] == SCOPE_PORTFOLIO_WATCHLIST for r in results)

    def test_uncorrelated_pair_excluded(self):
        loader = self._seed_universe_and_prices()
        engine = PairsSpreadEngine({})
        results = self._run(engine, loader)

        pairs = {(r["ticker_a"], r["ticker_b"]) for r in results}
        assert not any(T_C in p for p in pairs), "Uncorrelated ticker must never appear in a pair"

    def test_cross_currency_pair_excluded(self):
        loader = self._seed_universe_and_prices()
        engine = PairsSpreadEngine({})
        results = self._run(engine, loader)

        pairs = {(r["ticker_a"], r["ticker_b"]) for r in results}
        assert not any(T_D in p for p in pairs), "GBP ticker must never pair with a USD ticker"

    def test_strongly_negative_pair_is_left_out(self):
        rng = np.random.default_rng(11)
        returns = rng.normal(0.0, 0.01, 100)
        returns_df = pd.DataFrame({T_A: returns, T_B: -returns, T_C: returns + rng.normal(0.0, 0.0008, 100)})
        closes = {t: 100 * np.exp(returns_df[t].cumsum()) for t in returns_df}
        with patch("tools.pairs_spread_engine.load_daily_close", side_effect=lambda t, **_kwargs: closes[t]):
            pairs = PairsSpreadEngine({})._scan_bucket(returns_df, "USD", [T_A, T_B, T_C], SCOPE_UNIVERSE, "2026-01-02 00:00:00")

        assert returns_df.corr().loc[T_A, T_B] < -0.99
        assert [(p["ticker_a"], p["ticker_b"]) for p in pairs] == [tuple(sorted((T_A, T_C)))]

    def test_results_persisted_and_full_replace_scoped(self):
        loader = self._seed_universe_and_prices()
        engine = PairsSpreadEngine({})
        self._run(engine, loader)

        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM pairs_spread_results WHERE pair_key = ?",
                (f"{SCOPE_PORTFOLIO_WATCHLIST}:{T_A}:{T_B}",),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["correlation"] > 0.7
        assert row["scope"] == SCOPE_PORTFOLIO_WATCHLIST
        assert row["direction"].endswith("over the past 100 trading days")

        # A universe scan must not clear the portfolio_watchlist scope's rows.
        with patch("tools.pairs_spread_engine.get_universe_tickers", return_value=[]):
            engine.run_scan(scope=SCOPE_UNIVERSE)

        conn = db.get_connection()
        try:
            still_there = conn.execute(
                "SELECT COUNT(*) AS c FROM pairs_spread_results WHERE scope = ?",
                (SCOPE_PORTFOLIO_WATCHLIST,),
            ).fetchone()["c"]
        finally:
            conn.close()
        assert still_there > 0, "Universe scan must not clear portfolio_watchlist scope's rows"

        # Empty universe on the next portfolio_watchlist scan must clear its own stale rows.
        with patch("tools.pairs_spread_engine.get_portfolio_watchlist_tickers", return_value=[]):
            engine.run_scan(scope=SCOPE_PORTFOLIO_WATCHLIST)

        conn = db.get_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM pairs_spread_results WHERE scope = ?",
                (SCOPE_PORTFOLIO_WATCHLIST,),
            ).fetchone()["c"]
        finally:
            conn.close()
        assert count == 0


class TestRunPairsSpreadMonitorJob:
    @staticmethod
    def _row(ticker_a, ticker_b, zscore, correlation=0.9, scope=SCOPE_PORTFOLIO_WATCHLIST):
        return {
            "pair_key": f"{scope}:{ticker_a}:{ticker_b}", "scope": scope,
            "ticker_a": ticker_a, "ticker_b": ticker_b,
            "currency": "USD", "correlation": correlation, "zscore": zscore,
            "spread_mean": 0.0, "spread_std": 0.1, "last_spread": zscore * 0.1,
            "direction": f"{ticker_a} has risen more than {ticker_b} over the past year",
            "window_days": 252,
            "scan_ts": "2026-06-10 19:10:00",
        }

    def test_fires_alert_above_threshold(self):
        from scheduling import scheduler_jobs
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'PairsSpreadMonitor'")
            conn.commit()
        finally:
            conn.close()

        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan",
                   return_value=[self._row(T_A, T_B, 3.0)]), \
             patch("scheduling.scheduler_jobs.load_config", return_value=ALERTS_ON), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_pairs_spread_monitor_job()

        mock_notify.assert_called_once()

    def test_suppresses_alert_below_threshold(self):
        from scheduling import scheduler_jobs
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'PairsSpreadMonitor'")
            conn.commit()
        finally:
            conn.close()

        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan",
                   return_value=[self._row(T_A, T_B, 0.5)]), \
             patch("scheduling.scheduler_jobs.load_config", return_value=ALERTS_ON), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_pairs_spread_monitor_job()

        mock_notify.assert_not_called()

    @staticmethod
    def _run_job(config, row):
        from scheduling import scheduler_jobs
        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan", return_value=[row]) as scan, \
             patch("scheduling.scheduler_jobs.load_config", return_value=config), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as status, \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_pairs_spread_monitor_job()
        return scan, status, mock_notify

    @pytest.mark.parametrize("config", [
        {},
        {"NOTIFICATIONS": {"PAIRS_SPREAD_MONITOR_ALERTS": {"COOLDOWN_MINUTES": 120}}},
        {"NOTIFICATIONS": {"PAIRS_SPREAD_MONITOR_ALERTS": {"ENABLED": False}}},
    ])
    def test_scans_without_alerting_when_alerts_are_off(self, config):
        scan, status, mock_notify = self._run_job(config, self._row(T_A, T_B, 3.0))
        scan.assert_called_once_with(scope=SCOPE_PORTFOLIO_WATCHLIST)
        mock_notify.assert_not_called()
        assert "alerts are off" in status.call_args.args[1]
        conn = db.get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM alert_state WHERE engine = 'PairsSpreadMonitor'").fetchone()[0] == 0
        finally:
            conn.close()

    def test_alerts_default_to_off(self):
        assert DEFAULT_CONFIG["NOTIFICATIONS"]["PAIRS_SPREAD_MONITOR_ALERTS"]["ENABLED"] is False

    def test_alert_text_says_what_the_gap_does_not_mean(self):
        _, _, mock_notify = self._run_job(ALERTS_ON, self._row(T_A, T_B, 3.0))
        for text in (mock_notify.call_args.args[2], mock_notify.call_args.kwargs["nextcloud_text"]):
            assert f"{T_A} has risen more than {T_B} over the past year." in text
            assert gap_note(3.0, 2.0, 252) in text
            assert " rich" not in text

    def test_new_direction_wording_does_not_repeat_the_alert(self):
        first = self._row(T_A, T_B, 3.0)
        assert self._run_job(ALERTS_ON, first)[2].call_count == 1
        reworded = {**first, "direction": f"{T_A} has fallen less than {T_B} over the past year"}
        assert self._run_job(ALERTS_ON, reworded)[2].call_count == 0

    def test_no_results_does_not_call_notify(self):
        from scheduling import scheduler_jobs
        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan", return_value=[]), \
             patch("scheduling.scheduler_jobs.load_config", return_value=ALERTS_ON), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_pairs_spread_monitor_job()

        mock_notify.assert_not_called()

    def test_run_scan_called_with_portfolio_watchlist_scope(self):
        from scheduling import scheduler_jobs
        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan", return_value=[]) as mock_scan, \
             patch("scheduling.scheduler_jobs.notify", return_value=True):
            scheduler_jobs.run_pairs_spread_monitor_job()
        mock_scan.assert_called_once_with(scope=SCOPE_PORTFOLIO_WATCHLIST)


class TestRunPairsSpreadUniverseScan:
    def test_never_calls_notify_even_above_threshold(self):
        from scheduling import scheduler_jobs
        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan",
                   return_value=[TestRunPairsSpreadMonitorJob._row(T_A, T_B, 5.0, scope=SCOPE_UNIVERSE)]), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs.run_pairs_spread_universe_scan()

        mock_notify.assert_not_called()

    def test_run_scan_called_with_universe_scope(self):
        from scheduling import scheduler_jobs
        with patch("tools.pairs_spread_engine.PairsSpreadEngine.run_scan", return_value=[]) as mock_scan:
            scheduler_jobs.run_pairs_spread_universe_scan()
        mock_scan.assert_called_once_with(scope=SCOPE_UNIVERSE)
