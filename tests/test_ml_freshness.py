"""
tests/test_ml_freshness.py — AGE-BOUNDED ML SCORES

Daily ML Inference serves from the newest usable-date quant_signals row of every ticker. A score carries
quant_signals.ml_scored_at, and:
  - ml_fresh_cutoff_date()/ml_fresh_since() count ML_FEATURE_MAX_AGE_TRADING_DAYS trading days, not calendar days
  - inference_cross_section() keeps every window row on dates that meet the coverage threshold (distinct tickers
    per date); the age limit is the window start the inference query receives
  - the readers that carry the latest non-NULL score forward (Portfolio/Watchlist rows, Stock Detail) hide a
    score once it is older than the cutoff, and still show one when a newer row has no score yet; Stock Detail
    also returns that score's own ml_scored_at, and its universe-scan-only row applies the same cutoff
  - the readers of the latest row's own score (Dividend Harvest and GARP reports, AI prompt, alert metadata,
    Screener) hide a score once it is older than the cutoff
  - the 10-Day Price Range readers do the same with quant_signals.quantile_scored_at, on the latest row
    (Portfolio/Watchlist rows, Stock Detail) and carried forward (get_latest_quantile_bands)
  - the universe indicator refresh reads Parquet only and does not sleep
"""

import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ai_prompts import ai_engine
from db import database as _db
from db import helpers as db_helpers
from pages import page_data_signal_rows
from pages import page_data_stock
from scheduling import scheduler_jobs
from alerts.intraday_orchestrator import IntradayOrchestrator
from ml.ml_features import inference_cross_section, newest_row_per_ticker
from reports.reports_engine import get_dividend_harvest_setups, get_garp_tenbaggers

pytestmark = [pytest.mark.restore_tables("buy_recommendation_history", "market_pulse_cache", "quant_scan_states", "scheduler_run_log", "system_notifications", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]

TICKERS = ("MLFRESH_1", "MLFRESH_2", "MLFRESH_3")


def _conn():
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _utc(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture(autouse=True)
def _clean_rows():
    yield
    conn = _conn()
    for table in ("quant_signals", "stock_signals", "market_universe"):
        conn.executemany(f"DELETE FROM {table} WHERE ticker = ?", [(t,) for t in TICKERS])
    conn.commit()
    conn.close()


def _seed(conn, ticker, older_scored_at, latest_score=None, latest_scored_at=None):
    conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, last_updated) VALUES (?, ?)", (ticker, _utc(0)))
    conn.execute(
        "INSERT OR REPLACE INTO market_universe (ticker, company_name, is_freetrade) VALUES (?, ?, 1)", (ticker, ticker),
    )
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, ml_confidence_score, ml_scored_at) VALUES (?, ?, ?, ?)",
        (ticker, "2026-10-08", 61.0, older_scored_at),
    )
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, ml_confidence_score, ml_scored_at) VALUES (?, ?, ?, ?)",
        (ticker, "2026-10-09", latest_score, latest_scored_at),
    )
    conn.commit()


class TestCutoffCountsTradingDays:
    def test_a_monday_cutoff_is_the_previous_wednesday(self):
        assert db_helpers.ml_fresh_cutoff_date(date(2026, 11, 9)) == date(2026, 11, 4)

    def test_a_saturday_cutoff_skips_the_weekend(self):
        assert db_helpers.ml_fresh_cutoff_date(date(2026, 11, 7)) == date(2026, 11, 3)

    def test_trading_day_cutoff_date_counts_the_given_number_of_trading_days(self):
        assert db_helpers.trading_day_cutoff_date(date(2026, 11, 9), 5) == date(2026, 11, 2)

    @pytest.mark.parametrize("today, days, cutoff", [
        (date(2026, 12, 23), 3, date(2026, 12, 18)),
        (date(2026, 12, 30), 3, date(2026, 12, 24)),
        (date(2026, 11, 6), 5, date(2026, 10, 30)),
    ], ids=["a Wednesday reaches Friday", "over a holiday", "a Friday reaches Friday"])
    def test_the_session_before_closed_days_is_as_old_as_they_are(self, today, days, cutoff):
        """The closed days after a session add no trading day to its age."""
        assert db_helpers.trading_day_cutoff_date(today, days) == cutoff

    def test_ml_fresh_since_is_midnight_of_the_cutoff_date(self):
        with patch("db.helpers.datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 9, 1, 30, tzinfo=timezone.utc)
            assert db_helpers.ml_fresh_since() == "2026-11-04 00:00:00"


class TestInferenceCrossSection:
    @staticmethod
    def _frame(spec):
        rows = [(f"T{d}_{i}", d) for d, n in spec.items() for i in range(n)]
        return pd.DataFrame(rows, columns=["ticker", "date"])

    def test_keeps_every_row_on_dates_that_meet_the_threshold(self):
        df = self._frame({"2026-11-06": 40, "2026-11-05": 5, "2026-11-04": 50})
        usable, summary = inference_cross_section(df, 30)
        assert set(usable["date"]) == {"2026-11-06", "2026-11-04"}
        assert len(usable) == 90
        assert (summary["window_tickers"], summary["usable_tickers"]) == (95, 90)
        assert (summary["min_date"], summary["max_date"]) == ("2026-11-04", "2026-11-06")
        assert summary["date_counts"] == {"2026-11-06": 40, "2026-11-05": 5, "2026-11-04": 50}

    def test_a_date_is_counted_in_distinct_tickers(self):
        df = pd.DataFrame({"ticker": ["A", "A", "A", "B"], "date": ["2026-11-06"] * 4})
        usable, summary = inference_cross_section(df, 3)
        assert usable.empty
        assert summary["date_counts"] == {"2026-11-06": 2}

    def test_a_ticker_on_a_thin_and_a_usable_date_counts_as_usable(self):
        thin = pd.DataFrame({"ticker": ["A", "B", "C"], "date": ["2026-11-06"] * 3})
        full = pd.DataFrame({"ticker": [f"A{i}" for i in range(30)], "date": ["2026-11-05"] * 30})
        both = pd.DataFrame({"ticker": ["A"], "date": ["2026-11-05"]})
        usable, summary = inference_cross_section(pd.concat([thin, full, both]), 30)
        assert set(usable["date"]) == {"2026-11-05"}
        assert (summary["window_tickers"], summary["usable_tickers"]) == (33, 31)

    def test_nothing_usable_reports_no_date_range(self):
        usable, summary = inference_cross_section(self._frame({"2026-10-01": 5}), 30)
        assert usable.empty
        assert summary["usable_tickers"] == 0
        assert (summary["min_date"], summary["max_date"]) == (None, None)


class TestNewestRowPerTicker:
    def test_picks_each_tickers_newest_row(self):
        df = pd.DataFrame({
            "ticker": ["A", "B", "A", "B"], "date": ["2026-11-06", "2026-11-05", "2026-11-05", "2026-11-06"],
            "v": [1, 2, 3, 4],
        })
        out = newest_row_per_ticker(df)
        assert sorted(zip(out["ticker"], out["date"])) == [("A", "2026-11-06"), ("B", "2026-11-06")]


class TestReadersBoundMlScoreAge:
    def test_portfolio_watchlist_rows_show_a_recent_score_and_hide_an_old_or_unstamped_one(self):
        conn = _conn()
        _seed(conn, "MLFRESH_1", older_scored_at=_utc(1))
        _seed(conn, "MLFRESH_2", older_scored_at=_utc(30))
        _seed(conn, "MLFRESH_3", older_scored_at=None)
        conn.close()

        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", list(TICKERS))

        scores = {r["ticker"]: r["ml_confidence_score"] for r in rows}
        assert scores == {"MLFRESH_1": pytest.approx(61.0), "MLFRESH_2": None, "MLFRESH_3": None}

    def test_a_newer_row_without_a_score_does_not_hide_a_fresh_older_score(self):
        conn = _conn()
        _seed(conn, "MLFRESH_1", older_scored_at=_utc(0.5), latest_score=None)
        conn.close()
        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", ["MLFRESH_1"])
        assert rows[0]["ml_confidence_score"] == pytest.approx(61.0)

    def test_stock_detail_shows_a_recent_score_and_hides_an_old_one(self):
        conn = _conn()
        _seed(conn, "MLFRESH_1", older_scored_at=_utc(1))
        _seed(conn, "MLFRESH_2", older_scored_at=_utc(30))
        conn.close()

        fresh, _ = page_data_stock.load_stock_row("MLFRESH_1")
        old, _ = page_data_stock.load_stock_row("MLFRESH_2")

        assert fresh["ml_confidence_score"] == pytest.approx(61.0)
        assert old["ml_confidence_score"] is None

    def test_stock_detail_returns_the_scored_at_of_the_score_it_shows(self):
        conn = _conn()
        older = _utc(1)
        _seed(conn, "MLFRESH_1", older_scored_at=older, latest_score=None)
        _seed(conn, "MLFRESH_2", older_scored_at=_utc(30))
        conn.close()

        fresh, _ = page_data_stock.load_stock_row("MLFRESH_1")
        old, _ = page_data_stock.load_stock_row("MLFRESH_2")

        assert (fresh["ml_confidence_score"], fresh["ml_scored_at"]) == (pytest.approx(61.0), older)
        assert (old["ml_confidence_score"], old["ml_scored_at"]) == (None, None)

    def test_universe_scan_only_row_shows_a_recent_score_and_hides_an_old_one(self):
        recent = _utc(1)
        row = {"date": "2026-10-09", "ml_confidence_score": 61.0, "ml_scored_at": recent,
               "price_q10": 90.0, "price_q90": 130.0, "quantile_scored_at": recent}
        fresh = page_data_stock._quant_only_stock("X", row)
        old = page_data_stock._quant_only_stock("X", {**row, "ml_scored_at": _utc(30), "quantile_scored_at": None})

        assert (fresh["ml_confidence_score"], fresh["ml_scored_at"]) == (61.0, recent)
        assert (old["ml_confidence_score"], old["ml_scored_at"]) == (None, None)


def _seed_latest_row(ticker, scored_at, quantile_scored_at=None):
    conn = _conn()
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, company_name, current_price, currency, last_updated, "
        "dividend_yield, ex_dividend_date, composite_score, quote_type, peter_lynch_peg, revenue_growth, roe, forward_pe, market_cap) "
        "VALUES (?, ?, 100.0, 'USD', datetime('now'), 0.05, ?, 100, 'EQUITY', 0.5, 0.3, 0.3, 20, 5e9)",
        (ticker, ticker, (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()),
    )
    conn.execute(
        "INSERT OR REPLACE INTO market_universe (ticker, company_name, is_freetrade, is_index) VALUES (?, ?, 1, 1)",
        (ticker, ticker),
    )
    conn.execute(
        "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, ml_confidence_score, ml_scored_at, "
        "price_q10, price_q90, quantile_scored_at) VALUES (?, '2099-01-01', 100.0, 61.0, ?, 90.0, 130.0, ?)",
        (ticker, scored_at, quantile_scored_at),
    )
    conn.commit()
    conn.close()


class TestLatestRowReadersBoundMlScoreAge:
    def test_dividend_harvest_report_shows_a_recent_score_and_hides_an_old_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(30))
        _seed_latest_row("MLFRESH_3", None)

        rows = get_dividend_harvest_setups(min_yield=0.0, min_score=0)

        scores = {r["ticker"]: r["ml_confidence_score"] for r in rows if r["ticker"] in TICKERS}
        assert scores == {"MLFRESH_1": pytest.approx(61.0), "MLFRESH_2": None, "MLFRESH_3": None}

    def test_garp_report_shows_a_recent_score_and_hides_an_old_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(30))
        _seed_latest_row("MLFRESH_3", None)

        rows = get_garp_tenbaggers()

        scores = {r["ticker"]: r["ml_confidence_score"] for r in rows if r["ticker"] in TICKERS}
        assert scores == {"MLFRESH_1": pytest.approx(61.0), "MLFRESH_2": None, "MLFRESH_3": None}

    def test_screener_shows_a_recent_score_and_hides_an_old_one(self, client):
        _seed_latest_row("MLFRESH_1", _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(30))
        _seed_latest_row("MLFRESH_3", None)

        rows = client.get("/api/screener-data").json()["data"]

        scores = {r["ticker"]: r["ml_confidence_score"] for r in rows if r["ticker"] in TICKERS}
        assert scores == {"MLFRESH_1": pytest.approx(61.0), "MLFRESH_2": None, "MLFRESH_3": None}

    def test_alert_metadata_shows_a_recent_score_and_hides_an_old_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(30))
        _seed_latest_row("MLFRESH_3", None)

        meta = IntradayOrchestrator().get_asset_metadata(list(TICKERS))

        assert meta["MLFRESH_1"]["ml_confidence_score"] == pytest.approx(61.0)
        assert meta["MLFRESH_2"]["ml_confidence_score"] is None
        assert meta["MLFRESH_3"]["ml_confidence_score"] is None

    def test_ai_prompt_shows_a_recent_score_and_hides_an_old_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(30))
        engine = ai_engine.AIPromptEngine()

        fresh = engine.generate_prompt("MLFRESH_1", "Quantamental Deep-Dive")
        old = engine.generate_prompt("MLFRESH_2", "Quantamental Deep-Dive")

        label = (
            "ML Confidence (the model's estimate of the chance that the 10-day return beats the median of stocks on the same exchange; "
            "base rate 50%; not proven to rank returns in liquid shares, so context only, not a buy or sell signal): "
        )
        assert label + "61.0%" in fresh
        assert label + "N/A" in old


class TestQuantileBandsBoundAge:
    @staticmethod
    def _bands(row):
        return row["price_q10"], row["price_q90"]

    def test_portfolio_watchlist_rows_show_a_recent_band_and_hide_an_old_or_unstamped_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(1), _utc(30))
        _seed_latest_row("MLFRESH_3", _utc(1), None)

        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", list(TICKERS))

        bands = {r["ticker"]: self._bands(r) for r in rows}
        assert bands == {"MLFRESH_1": (90.0, 130.0), "MLFRESH_2": (None, None), "MLFRESH_3": (None, None)}

    def test_stock_detail_shows_a_recent_band_and_hides_an_old_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(1), _utc(30))

        fresh, _ = page_data_stock.load_stock_row("MLFRESH_1")
        old, _ = page_data_stock.load_stock_row("MLFRESH_2")

        assert self._bands(fresh) == (90.0, 130.0)
        assert self._bands(old) == (None, None)

    def test_a_band_does_not_depend_on_the_score_stamp(self):
        _seed_latest_row("MLFRESH_1", _utc(30), _utc(1))

        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", ["MLFRESH_1"])

        assert (rows[0]["ml_confidence_score"], self._bands(rows[0])) == (None, (90.0, 130.0))

    def test_latest_bands_return_a_recent_band_and_skip_an_old_or_unstamped_one(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(1))
        _seed_latest_row("MLFRESH_2", _utc(1), _utc(30))
        _seed_latest_row("MLFRESH_3", _utc(1), None)

        rows = db_helpers.get_latest_quantile_bands(list(TICKERS))

        assert [(r["ticker"], r["price_q10"], r["price_q90"]) for r in rows] == [("MLFRESH_1", 90.0, 130.0)]

    def test_a_newer_row_without_a_band_does_not_hide_a_fresh_older_band(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(0.5))
        conn = _conn()
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('MLFRESH_1', '2099-01-02', NULL)")
        conn.commit()
        conn.close()

        rows = db_helpers.get_latest_quantile_bands(["MLFRESH_1"])

        assert [(r["date"], r["price_q10"]) for r in rows] == [("2099-01-01", 90.0)]

    def test_a_newer_unbanded_row_with_a_close_keeps_the_band_for_display_with_its_own_stamp(self):
        stamp = _utc(0.5)
        _seed_latest_row("MLFRESH_1", _utc(1), stamp)
        conn = _conn()
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('MLFRESH_1', '2099-01-02', 101.0)")
        conn.commit()
        conn.close()

        assert db_helpers.get_latest_quantile_bands(["MLFRESH_1"]) == []
        rows = db_helpers.get_latest_quantile_bands(["MLFRESH_1"], newest_close_only=False)

        assert [(r["date"], r["price_q10"], r["quantile_scored_at"]) for r in rows] == [("2099-01-01", 90.0, stamp)]

    def test_stock_detail_and_signal_rows_read_the_band_from_an_older_row_when_the_newest_is_unbanded(self):
        stamp = _utc(1)
        _seed_latest_row("MLFRESH_1", _utc(1), stamp)
        conn = _conn()
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('MLFRESH_1', '2099-01-02', 101.0)")
        conn.commit()
        conn.close()

        detail, _ = page_data_stock.load_stock_row("MLFRESH_1")
        rows, _ = page_data_signal_rows.fetch_watchlist_signal_rows("SPY", ["MLFRESH_1"])

        assert (detail["price_q10"], detail["price_q90"], detail["quantile_scored_at"]) == (90.0, 130.0, stamp)
        assert self._bands(rows[0]) == (90.0, 130.0)

    def test_a_band_on_an_older_row_past_the_window_stays_null_beside_a_newer_unbanded_row(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(30))
        conn = _conn()
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('MLFRESH_1', '2099-01-02', 101.0)")
        conn.commit()
        conn.close()

        detail, _ = page_data_stock.load_stock_row("MLFRESH_1")

        assert (detail["price_q10"], detail["price_q90"], detail["quantile_scored_at"]) == (None, None, None)

    def test_a_band_is_dropped_once_a_newer_row_has_a_close(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(0.5))
        _seed_latest_row("MLFRESH_2", _utc(1), _utc(0.5))
        conn = _conn()
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('MLFRESH_1', '2099-01-02', 101.0)")
        conn.commit()
        conn.close()

        rows = db_helpers.get_latest_quantile_bands(["MLFRESH_1", "MLFRESH_2"])

        assert [r["ticker"] for r in rows] == ["MLFRESH_2"]

    def test_an_old_band_is_not_resurrected_by_an_older_fresh_looking_row(self):
        _seed_latest_row("MLFRESH_1", _utc(1), _utc(30))

        assert db_helpers.get_latest_quantile_bands(["MLFRESH_1"]) == []


class TestUniverseRefreshIsReadOnly:
    @staticmethod
    def _ohlcv(n=210):
        idx = pd.date_range("2024-01-01", periods=n, freq="B")
        price = np.linspace(100.0, 120.0, n)
        return pd.DataFrame(
            {"Open": price * 0.99, "High": price * 1.01, "Low": price * 0.98, "Close": price,
             "Volume": np.full(n, 1_000_000, dtype=float)}, index=idx,
        )

    def test_reads_parquet_only_and_never_sleeps(self):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=self._ohlcv()) as load, \
             patch("quant.quant_engine.time") as clock:
            run_daily_quant_scan(["MLFRESH_1"], scan_type="read_only_test", read_only=True)
        load.assert_called_once_with("MLFRESH_1", read_only=True)
        clock.sleep.assert_not_called()

    def test_a_ticker_without_history_is_skipped_quietly(self):
        from quant.quant_engine import run_daily_quant_scan
        with patch("quant.quant_engine.load_or_fetch_daily_history", return_value=None), \
             patch("quant.quant_engine.time"):
            run_daily_quant_scan(["MLFRESH_2"], scan_type="read_only_missing_test", read_only=True)
        conn = _conn()
        try:
            assert conn.execute("SELECT 1 FROM quant_signals WHERE ticker = 'MLFRESH_2'").fetchone() is None
        finally:
            conn.close()


class TestInferenceRunnersRefreshTheUniverseFirst:
    def test_scheduled_run_refreshes_then_scores_then_warns(self):
        calls = []
        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", side_effect=lambda *a, **k: calls.append(("scan", a, k)) or True), \
             patch("scheduling.scheduler_jobs.update_daily_ml_predictions", side_effect=lambda t: calls.append("score") or ["AAPL"]), \
             patch("scheduling.scheduler_jobs.alert_unscored_holdings", side_effect=lambda u: calls.append(("alert", u))), \
             patch("scheduling.scheduler_jobs.score_quantile_predictions"), \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes", return_value=0), \
             patch("ml.predicted_movers_engine.log_predictions", return_value=0), \
             patch("ml.ml_score_log.log_liquid_scores", return_value=0), \
             patch("ml.ml_score_log.warn_about_missing_scores"), \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_ml_inference()
        assert calls == [("scan", (["AAPL"],), {"scan_type": "universe_refresh", "read_only": True}), "score", ("alert", ["AAPL"])]

    def test_manual_run_does_the_same(self):
        import api.routes_triggers
        calls = []
        with patch("api.routes_triggers.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("api.routes_triggers.run_daily_quant_scan", side_effect=lambda *a, **k: calls.append("scan")), \
             patch("api.routes_triggers.update_daily_ml_predictions", side_effect=lambda t: calls.append("score") or []), \
             patch("api.routes_triggers.alert_unscored_holdings", side_effect=lambda u: calls.append("alert")), \
             patch("api.routes_triggers.score_quantile_predictions", side_effect=lambda t: calls.append("bands")):
            api.routes_triggers.bg_execute_ml_inference()
        assert calls == ["scan", "score", "alert", "bands"]

    def test_manual_run_that_scored_nothing_says_so(self):
        import api.routes_triggers
        with patch("api.routes_triggers.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("api.routes_triggers.run_daily_quant_scan"), \
             patch("api.routes_triggers.update_daily_ml_predictions", return_value=None), \
             patch("api.routes_triggers.alert_unscored_holdings"), \
             patch("api.routes_triggers.score_quantile_predictions"), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            api.routes_triggers.bg_execute_ml_inference()
        assert notify.call_args.args[0] == "Error"
