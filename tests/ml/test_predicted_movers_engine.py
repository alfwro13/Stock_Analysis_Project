"""
10-Day Price Range Tests

Covers:
  • utils.trading_days_forward()      — ~10-trading-day-forward business-day offset
  • get_price_ranges()                — alphabetical and unranked, sub-1 and unpriced rows kept, split
                                         suspects left out, Portfolio/Watchlist scopes, no median anywhere
  • log_predictions()                 — insert + same-day idempotency + Portfolio/Watchlist scope tag
  • backfill_actual_outcomes()        — resolves within-band correctness from quant_signals once,
                                         leaves unresolved rows before target_date
  • get_accuracy_summary()            — per-date weighting, independent periods, current/earlier models,
                                         training test, per-ticker counts, per-scope split
  • db_schema._tag_predicted_movers_history_scope() — one-time tagging of pre-existing rows
  • db_helpers.get_portfolio_tickers() / get_watchlist_only_tickers() / get_portfolio_watchlist_tickers()
                                      — split, overlap goes to Portfolio, ignored-ticker filtering
"""

from datetime import date, datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from db import database as db
from db import helpers as db_helpers
from constants import PREDICTION_HORIZON_DAYS
from ml.predicted_movers_engine import (
    SCOPE_PORTFOLIO,
    SCOPE_WATCHLIST,
    backfill_actual_outcomes,
    get_accuracy_summary,
    get_price_ranges,
    log_liquid_ranges,
    log_predictions,
)
from time_engine import fmt_stored_utc
from utils import trading_days_forward

pytestmark = pytest.mark.restore_tables("predicted_movers_history", "quant_signals", "price_band_accuracy", "price_range_log", "stock_signals")


def _target_date(predicted_date: str) -> str:
    return trading_days_forward(predicted_date, PREDICTION_HORIZON_DAYS)

T_A = "PM_A"
T_B = "PM_B"
T_C = "PM_C"


def _seed_quant_signal(ticker, date, close_price, price_q10, price_q90, price_q50=None, hist_vol_20=None):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO quant_signals
               (ticker, date, close_price, price_q10, price_q50, price_q90, hist_vol_20, quantile_scored_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
            (ticker, date, close_price, price_q10, price_q50, price_q90, hist_vol_20),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_predicted_movers_row(ticker, predicted_date, close_price, price_q10, price_q90, target_date,
                               scope=None, actual_price=None, predicted_ts="2020-01-01 10:00:00"):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO predicted_movers_history
               (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q90, target_date, scope, actual_price)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q90, target_date, scope, actual_price),
        )
        conn.commit()
        return conn.execute(
            "SELECT id FROM predicted_movers_history WHERE ticker=? AND predicted_date=?",
            (ticker, predicted_date),
        ).fetchone()["id"]
    finally:
        conn.close()


class TestTargetDate:
    """log_predictions() delegates to the shared utils.trading_days_forward() (see
    tests/test_utils.py for the underlying business-day-offset math itself)."""

    def test_weekday_offset_is_ten_business_days_forward(self):
        # 2024-01-02 is a Tuesday; 10 business days forward is 2024-01-16 (a Tuesday).
        assert _target_date("2024-01-02") == "2024-01-16"

    def test_weekend_anchor_rolls_forward_first(self):
        # 2024-01-06 is a Saturday; np.busday_offset rolls forward to the next business day
        # (Monday 2024-01-08) before counting 10 business days.
        assert _target_date("2024-01-06") == "2024-01-22"


def _ranges(tickers, prices=None, scope=SCOPE_PORTFOLIO):
    prices = {t: (100.0, "USD") for t in tickers} if prices is None else prices
    with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=list(tickers)), \
         patch("ml.predicted_movers_engine.current_price_map", return_value=prices), \
         patch("ml.predicted_movers_engine.get_company_names", return_value={}):
        return get_price_ranges(scope)


class TestLogLiquidRanges:
    SCORED = "2024-02-10 01:40:00"

    def _seed(self, ticker, currency="USD", close=100.0, volume=20_000, sessions=20, scored_at=SCORED, q50=None):
        """`sessions` closes ending on 2024-02-09; the newest one holds the range."""
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2024-02-09", periods=sessions)]
        conn = db.get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, currency) VALUES (?, ?)", (ticker, currency))
            conn.executemany("INSERT INTO quant_signals (ticker, date, close_price, volume) VALUES (?, ?, ?, ?)",
                             [(ticker, d, close, volume) for d in days])
            conn.execute("""UPDATE quant_signals SET price_q10 = 90, price_q50 = ?, price_q90 = 110, hist_vol_20 = 0.25, quantile_scored_at = ?
                            WHERE ticker = ? AND date = ?""", (q50, scored_at, ticker, days[-1]))
            conn.commit()
        finally:
            conn.close()

    def _rows(self):
        conn = db.get_connection()
        try:
            return {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM price_range_log WHERE ticker LIKE 'RL%'")}
        finally:
            conn.close()

    def test_a_liquid_ticker_on_no_list_is_copied_with_all_its_values(self):
        self._seed("RL_A", q50=101.0)
        assert log_liquid_ranges(self.SCORED) == 1
        assert self._rows()["RL_A"] == {
            "date": "2024-02-09", "ticker": "RL_A", "scored_at": self.SCORED, "currency": "USD", "close_price": 100.0,
            "price_q10": 90.0, "price_q50": 101.0, "price_q90": 110.0, "hist_vol_20": 0.25, "median_value_traded": 2_000_000.0,
        }

    def test_the_floor_is_one_million_in_the_major_unit(self):
        self._seed("RL_AT", volume=10_000)
        self._seed("RL_UNDER", volume=9_999)
        self._seed("RL_PENCE.L", currency="GBp", volume=20_000)
        self._seed("RL_POUND.L", currency="GBp", volume=1_000_000)
        log_liquid_ranges(self.SCORED)
        rows = self._rows()
        assert set(rows) == {"RL_AT", "RL_POUND.L"}
        assert rows["RL_POUND.L"]["median_value_traded"] == 1_000_000.0

    def test_a_single_huge_day_does_not_make_a_ticker_liquid(self):
        self._seed("RL_SPIKE", volume=10)
        conn = db.get_connection()
        conn.execute("UPDATE quant_signals SET volume = 1000000000 WHERE ticker = 'RL_SPIKE' AND date = '2024-02-09'")
        conn.commit()
        conn.close()
        assert log_liquid_ranges(self.SCORED) == 0

    def _set(self, ticker, sql):
        conn = db.get_connection()
        try:
            conn.execute(f"UPDATE quant_signals SET {sql} AND ticker = ?", (ticker,))
            conn.commit()
        finally:
            conn.close()

    def test_sessions_after_the_range_date_do_not_count(self):
        self._seed("RL_LATER", volume=10)
        conn = db.get_connection()
        try:
            conn.executemany("INSERT INTO quant_signals (ticker, date, close_price, volume) VALUES ('RL_LATER', ?, 100, 1000000000)",
                             [(d.strftime("%Y-%m-%d"),) for d in pd.bdate_range(start="2024-02-12", periods=20)])
            conn.commit()
        finally:
            conn.close()
        assert log_liquid_ranges(self.SCORED) == 0

    def test_only_the_newest_twenty_sessions_count(self):
        self._seed("RL_FADED", volume=1_000_000_000, sessions=40)
        self._set("RL_FADED", "volume = 10 WHERE date >= '2024-01-15'")
        assert log_liquid_ranges(self.SCORED) == 0

    def test_a_longer_history_is_judged_on_its_newest_twenty_sessions(self):
        self._seed("RL_GREW", volume=20_000, sessions=40)
        self._set("RL_GREW", "volume = 10 WHERE date < '2024-01-15'")
        assert log_liquid_ranges(self.SCORED) == 1
        assert self._rows()["RL_GREW"]["median_value_traded"] == 2_000_000.0

    def test_a_missing_volume_among_the_twenty_sessions_leaves_the_ticker_out(self):
        self._seed("RL_GAP", sessions=25)
        self._set("RL_GAP", "volume = NULL WHERE date = '2024-02-01'")
        assert log_liquid_ranges(self.SCORED) == 0

    def test_unknown_currency_short_history_and_older_scores_are_left_out(self):
        self._seed("RL_NOCUR", currency=None)
        self._seed("RL_SHORT", sessions=19)
        self._seed("RL_OLD", scored_at="2024-02-09 01:40:00")
        assert log_liquid_ranges(self.SCORED) == 0
        assert self._rows() == {}

    def test_a_later_rewrite_never_changes_a_logged_row(self):
        self._seed("RL_A")
        assert log_liquid_ranges(self.SCORED) == 1
        before = self._rows()
        conn = db.get_connection()
        conn.execute("UPDATE quant_signals SET close_price = 50, hist_vol_20 = 0.9, price_q10 = 1 WHERE ticker = 'RL_A'")
        conn.commit()
        conn.close()
        assert log_liquid_ranges(self.SCORED) == 0
        assert self._rows() == before

    def test_a_database_error_is_logged_and_does_not_stop_the_job(self, caplog):
        with patch("ml.predicted_movers_engine.get_connection", side_effect=RuntimeError("locked")):
            assert log_liquid_ranges(self.SCORED) == 0
        assert "log_liquid_ranges failed: locked" in caplog.text


class TestGetPriceRanges:
    def test_empty_scope_returns_empty_list(self):
        assert _ranges([]) == []

    def test_rows_are_alphabetical_whatever_the_width_or_the_middle_of_the_range(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 99.0, 101.0)
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 150.0, 190.0)
        _seed_quant_signal(T_C, "2024-01-02", 100.0, 40.0, 60.0)
        assert [r["ticker"] for r in _ranges([T_C, T_A, T_B])] == [T_A, T_B, T_C]

    def test_a_row_carries_the_range_and_volatility_but_no_forecast(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 95.0, 105.0, price_q50=101.2345, hist_vol_20=0.31)
        [row] = _ranges([T_A], {T_A: (106.0, "USD")})
        assert row == {
            "ticker": T_A, "company_name": None, "current_price": 106.0, "currency": "USD",
            "quant_signals_date": "2024-01-02", "close_price": 100.0, "price_q10": 95.0, "price_q90": 105.0,
            "hist_vol_20": 0.31,
        }

    @pytest.mark.parametrize("close_price, currency", [(0.0004, "USD"), (50.0, "GBp")])
    def test_a_price_below_one_unit_of_the_currency_is_kept(self, close_price, currency):
        _seed_quant_signal(T_A, "2024-01-02", close_price, close_price * 0.9, close_price * 1.1)
        assert [r["ticker"] for r in _ranges([T_A], {T_A: (close_price, currency)})] == [T_A]

    def test_a_ticker_without_a_current_price_keeps_its_row(self):
        _seed_quant_signal(T_C, "2024-01-02", 100.0, 95.0, 105.0)
        [row] = _ranges([T_C], {})
        assert (row["ticker"], row["current_price"], row["currency"], row["price_q10"]) == (T_C, None, None, 95.0)

    def test_a_ticker_with_an_unadjusted_split_is_left_out(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 108.0, 112.0)
        with patch("ml.predicted_movers_engine.get_split_suspect_tickers", return_value={T_B}):
            assert [r["ticker"] for r in _ranges([T_A, T_B])] == [T_A]

    def test_portfolio_and_watchlist_scopes_read_their_own_lists(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 108.0, 112.0)
        with patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[T_B]):
            held = _ranges([T_A])
            watched = _ranges([T_A], {}, scope=SCOPE_WATCHLIST)
        assert [r["ticker"] for r in held] == [T_A]
        assert [r["ticker"] for r in watched] == [T_B]


class TestLogPredictions:
    def test_inserts_one_row_per_ticker(self):
        _seed_quant_signal("PM_LOG1", "2024-02-01", 50.0, 45.0, 55.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_LOG1"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]):
            inserted = log_predictions()
        assert inserted == 1
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM predicted_movers_history WHERE ticker='PM_LOG1' AND predicted_date='2024-02-01'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["price_q10"] == 45.0
        assert row["target_date"] == _target_date("2024-02-01")

    def test_the_median_and_the_volatility_are_logged_with_the_range(self):
        _seed_quant_signal("PM_LOG6", "2024-02-08", 50.0, 45.0, 55.0, price_q50=51.5, hist_vol_20=0.27)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_LOG6"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]):
            assert log_predictions() == 1
        conn = db.get_connection()
        try:
            row = conn.execute("SELECT price_q50, hist_vol_20 FROM predicted_movers_history WHERE ticker='PM_LOG6'").fetchone()
        finally:
            conn.close()
        assert (row["price_q50"], row["hist_vol_20"]) == (51.5, 0.27)

    def test_same_day_rerun_is_idempotent(self):
        _seed_quant_signal("PM_LOG2", "2024-02-05", 50.0, 45.0, 55.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_LOG2"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]):
            first = log_predictions()
            second = log_predictions()
        assert first == 1
        assert second == 0
        conn = db.get_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM predicted_movers_history WHERE ticker='PM_LOG2'"
            ).fetchone()["c"]
        finally:
            conn.close()
        assert count == 1

    def test_skips_tickers_without_quantile_bands(self):
        conn = db.get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price) VALUES (?, ?, ?)",
                ("PM_LOG3", "2024-02-06", 20.0),
            )
            conn.commit()
        finally:
            conn.close()
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_LOG3"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]):
            inserted = log_predictions()
        assert inserted == 0

    def test_tags_each_row_with_its_list(self):
        _seed_quant_signal("PM_LOG4", "2024-02-07", 50.0, 45.0, 55.0)
        _seed_quant_signal("PM_LOG5", "2024-02-07", 50.0, 45.0, 55.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_LOG4"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=["PM_LOG5"]):
            assert log_predictions() == 2
        conn = db.get_connection()
        try:
            scopes = {r["ticker"]: r["scope"] for r in conn.execute(
                "SELECT ticker, scope FROM predicted_movers_history WHERE ticker IN ('PM_LOG4', 'PM_LOG5')"
            ).fetchall()}
        finally:
            conn.close()
        assert scopes == {"PM_LOG4": SCOPE_PORTFOLIO, "PM_LOG5": SCOPE_WATCHLIST}


class TestSplitMarkSurvivesABackfillRow:
    """The mark sits on the older scanned row; a newer ML backfill row (split_suspect NULL) carries the bands."""

    @staticmethod
    def _seed():
        since = date.fromisoformat(db_helpers.report_quant_fresh_since())
        today = datetime.now(timezone.utc).date().isoformat()
        for ticker in ("PM_SPLIT", "PM_CLEAN"):
            _seed_quant_signal(ticker, since.isoformat(), 100.0, 105.0, 115.0)
        conn = db.get_connection()
        try:
            conn.execute("UPDATE quant_signals SET split_suspect = 1 WHERE ticker = 'PM_SPLIT'")
            conn.execute("UPDATE quant_signals SET split_suspect = 0 WHERE ticker = 'PM_CLEAN'")
            conn.commit()
        finally:
            conn.close()
        for ticker in ("PM_SPLIT", "PM_CLEAN"):
            _seed_quant_signal(ticker, today, 100.0, 105.0, 115.0)

    def test_the_price_ranges_leave_it_out(self):
        self._seed()
        assert [r["ticker"] for r in _ranges(["PM_SPLIT", "PM_CLEAN"])] == ["PM_CLEAN"]

    def test_its_prediction_is_not_logged(self):
        self._seed()
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_SPLIT", "PM_CLEAN"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]):
            assert log_predictions() == 1
        conn = db.get_connection()
        try:
            logged = [r["ticker"] for r in conn.execute(
                "SELECT ticker FROM predicted_movers_history WHERE ticker IN ('PM_SPLIT', 'PM_CLEAN')")]
        finally:
            conn.close()
        assert logged == ["PM_CLEAN"]

    def test_unreadable_marks_log_nothing_and_do_not_raise(self, caplog):
        self._seed()
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=["PM_SPLIT", "PM_CLEAN"]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[]), \
             patch("ml.predicted_movers_engine.get_split_suspect_tickers", side_effect=RuntimeError("marks unreadable")), \
             caplog.at_level("ERROR", logger="ml.predicted_movers_engine"):
            assert log_predictions() == 0
        assert any("could not read the split marks" in r.getMessage() for r in caplog.records)


def _history(monkeypatch, by_ticker):
    """{ticker: {date: close}} as the stored daily closes; a ticker without an entry has no file."""
    series = {t: pd.Series(closes, dtype=float).rename(index=pd.Timestamp) for t, closes in by_ticker.items()}
    monkeypatch.setattr("ml.predicted_movers_engine.load_daily_close", lambda ticker, read_only: series.get(ticker))


class TestBackfillActualOutcomes:
    @pytest.fixture(autouse=True)
    def _unsplit_history(self, monkeypatch):
        _history(monkeypatch, {f"PM_BF{i}": {"2024-03-01": 100.0} for i in range(1, 6)})

    @pytest.mark.parametrize("name, logged, later, expected, inside", [
        ("8:1 split", {"2024-03-01": 12.5, "2024-03-15": 13.75}, 13.75, 110.0, 1),
        ("2:1 split and a fall", {"2024-03-01": 50.0, "2024-03-15": 40.0}, 40.0, 80.0, 0),
        ("pounds to pence", {"2024-03-01": 10000.0, "2024-03-15": 10800.0}, 10800.0, 108.0, 1),
        ("a dividend is no scale change", {"2024-03-01": 97.0, "2024-03-15": 108.0}, 109.0, 109.0, 1),
    ])
    def test_the_outcome_is_measured_on_the_scale_the_range_was_logged_on(self, monkeypatch, name, logged, later, expected, inside):
        row_id = _seed_predicted_movers_row("PM_BF9", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF9", "2024-03-15", later, None, None)
        _history(monkeypatch, {"PM_BF9": logged})
        assert backfill_actual_outcomes() == 1, name
        row = self._row(row_id)
        assert row["actual_price"] == pytest.approx(expected) and row["within_band_correct"] == inside, name
        assert (row["close_price"], row["price_q10"], row["price_q90"]) == (100.0, 105.0, 115.0)

    @pytest.mark.parametrize("closes", [None, {"2024-03-15": 13.75}, {"2024-03-01": 12.5}])
    def test_a_change_that_cannot_be_measured_stays_pending(self, monkeypatch, closes):
        row_id = _seed_predicted_movers_row("PM_BF9", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF9", "2024-03-15", 13.75, None, None)
        _history(monkeypatch, {"PM_BF9": closes} if closes else {})
        assert backfill_actual_outcomes() == 0 and self._row(row_id)["actual_price"] is None

    def test_a_ticker_that_looks_like_an_unadjusted_reverse_split_stays_pending(self, monkeypatch):
        row_id = _seed_predicted_movers_row("PM_BF1", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF1", "2024-03-15", 1000.0, None, None)
        monkeypatch.setattr("ml.predicted_movers_engine.get_split_suspect_tickers", lambda tickers: {"PM_BF1"})
        assert backfill_actual_outcomes() == 0 and self._row(row_id)["actual_price"] is None

    def test_returns_zero_when_no_pending_rows(self):
        with patch("db.helpers.get_unresolved_predicted_movers", return_value=[]):
            assert backfill_actual_outcomes() == 0

    @staticmethod
    def _row(row_id):
        conn = db.get_connection()
        try:
            return dict(conn.execute("SELECT * FROM predicted_movers_history WHERE id=?", (row_id,)).fetchone())
        finally:
            conn.close()

    def test_resolves_the_actual_price_and_within_band_but_no_direction(self):
        row_id = _seed_predicted_movers_row("PM_BF1", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF1", "2024-03-15", 112.0, None, None)
        assert backfill_actual_outcomes() == 1
        row = self._row(row_id)
        assert (row["actual_price"], row["actual_date"]) == (112.0, "2024-03-15")
        assert row["within_band_correct"] == 1
        assert row["direction_correct"] is None

    def test_a_resolved_row_is_not_resolved_a_second_time(self):
        row_id = _seed_predicted_movers_row("PM_BF5", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF5", "2024-03-15", 112.0, None, None)
        assert backfill_actual_outcomes() == 1
        _seed_quant_signal("PM_BF5", "2024-03-15", 80.0, None, None)
        assert backfill_actual_outcomes() == 0
        assert self._row(row_id)["actual_price"] == 112.0

    def test_outside_band(self):
        row_id = _seed_predicted_movers_row("PM_BF2", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF2", "2024-03-15", 90.0, None, None)
        backfill_actual_outcomes()
        assert self._row(row_id)["within_band_correct"] == 0

    def test_leaves_rows_before_target_date_unresolved(self):
        row_id = _seed_predicted_movers_row("PM_BF3", "2024-03-01", 100.0, 95.0, 105.0, "2099-12-31")
        backfill_actual_outcomes()
        assert self._row(row_id)["actual_price"] is None

    def test_boundary_actual_equal_to_q10_counts_as_within_band(self):
        row_id = _seed_predicted_movers_row("PM_BF4", "2024-03-01", 100.0, 95.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF4", "2024-03-15", 95.0, None, None)
        backfill_actual_outcomes()
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT within_band_correct FROM predicted_movers_history WHERE id=?", (row_id,)
            ).fetchone()
        finally:
            conn.close()
        assert row["within_band_correct"] == 1


CHANGED_AT = "2024-06-01 00:00:00"


def _logged(ticker, date, actual, scope=SCOPE_PORTFOLIO, predicted_ts="2024-07-01 10:00:00"):
    """A logged range of 90 to 110; `actual` None leaves it pending."""
    _seed_predicted_movers_row(ticker, date, 100.0, 90.0, 110.0, date, scope=scope, actual_price=actual,
                               predicted_ts=predicted_ts)


def _summary(scope=SCOPE_PORTFOLIO, names=None):
    with patch("ml.predicted_movers_engine.data_migration_applied_at", return_value=CHANGED_AT), \
         patch("ml.predicted_movers_engine.get_company_names", return_value=names or {}):
        return get_accuracy_summary(scope)


def _training_row(trained_at, exchange, market_days, dates, inside):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT INTO price_band_accuracy (trained_at, exchange, market_days, first_date, last_date, dates, rows,
                                                inside, below_q10, above_q90, pinball_loss)
               VALUES (?, ?, ?, '2025-01-01', '2025-12-31', ?, 500, ?, 0.1, 0.1, 0.02)""",
            (trained_at, exchange, market_days, dates, inside))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def empty_history():
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM predicted_movers_history")
        conn.execute("DELETE FROM price_band_accuracy")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.usefixtures("empty_history")
class TestGetAccuracySummary:
    def test_an_empty_history_without_a_training_run(self):
        assert _summary() == {
            "goals": {"inside": 0.8, "below_q10": 0.1, "above_q90": 0.1},
            "live": [], "training": [], "by_ticker": [],
        }

    def test_each_date_counts_once_however_many_tickers_it_has(self):
        _logged("PMW1", "2024-07-01", 80.0)
        for ticker in ("PMW1", "PMW2", "PMW3"):
            _logged(ticker, "2024-07-02", 100.0)
        _logged("PMW4", "2024-07-02", 120.0)
        _logged("PMW5", "2024-07-03", None)

        [row] = _summary()["live"]

        assert (row["models"], row["exchange"], row["resolved"], row["pending"], row["dates"]) == ("current", "NYSE", 5, 1, 2)
        assert (row["first_date"], row["last_date"]) == ("2024-07-01", "2024-07-02")
        assert row["below_q10"] == pytest.approx(0.5)
        assert row["above_q90"] == pytest.approx(0.125)
        assert row["inside"] == pytest.approx(0.375)

    @pytest.mark.parametrize("dates, periods", [(9, 0), (19, 1), (20, 2)])
    def test_independent_periods_are_whole_horizons_of_dates(self, dates, periods):
        for day in range(1, dates + 1):
            _logged("PMIP", f"2024-07-{day:02d}", 100.0)
        [row] = _summary()["live"]
        assert (row["dates"], row["independent_periods"]) == (dates, periods)

    def test_ranges_of_the_earlier_models_are_counted_apart(self):
        _logged("PMCE", "2024-05-02", 80.0, predicted_ts="2024-05-31 23:59:59")
        _logged("PMCE", "2024-07-02", 100.0, predicted_ts=CHANGED_AT)
        live = {row["models"]: row for row in _summary()["live"]}
        assert set(live) == {"current", "earlier"}
        assert (live["current"]["inside"], live["earlier"]["inside"]) == (1.0, 0.0)

    def test_markets_are_counted_apart(self):
        _logged("PMMK", "2024-07-02", 100.0)
        _logged("PMMK.L", "2024-07-02", 80.0)
        assert [(r["exchange"], r["inside"]) for r in _summary()["live"]] == [("LSE", 0.0), ("NYSE", 1.0)]

    def test_a_market_with_only_pending_ranges_has_no_shares(self):
        _logged("PMPEND", "2024-07-02", None)
        [row] = _summary()["live"]
        assert (row["resolved"], row["pending"], row["inside"], row["below_q10"], row["above_q90"]) == (0, 1, None, None, None)

    def test_tickers_are_counts_with_names_and_no_median(self):
        for date, actual in (("2024-07-01", 80.0), ("2024-07-02", 100.0), ("2024-07-03", 120.0), ("2024-07-04", 90.0),
                             ("2024-07-05", None)):
            _logged("PMCT", date, actual)
        conn = db.get_connection()
        try:
            conn.execute("UPDATE predicted_movers_history SET price_q50 = 101.2345")
            conn.commit()
        finally:
            conn.close()
        data = _summary(names={"PMCT": "Test Co"})
        assert data["by_ticker"] == [{"ticker": "PMCT", "company_name": "Test Co", "resolved": 4, "pending": 1,
                                      "inside": 2, "below": 1, "above": 1}]
        assert "q50" not in repr(data) and "101.2345" not in repr(data)

    def test_splits_history_by_scope(self):
        _logged("PMSC1", "2024-07-02", 100.0)
        _logged("PMSC2", "2024-07-02", 80.0, scope=SCOPE_WATCHLIST)
        assert [r["ticker"] for r in _summary(SCOPE_PORTFOLIO)["by_ticker"]] == ["PMSC1"]
        assert [r["ticker"] for r in _summary(SCOPE_WATCHLIST)["by_ticker"]] == ["PMSC2"]

    def test_the_training_test_is_the_newest_runs_whole_period_per_exchange(self):
        _training_row("2025-01-01 00:00:00", "NYSE", "all", 300, 0.5)
        _training_row("2025-02-01 00:00:00", "NYSE", "all", 309, 0.81)
        _training_row("2025-02-01 00:00:00", "NYSE", "calm", 103, 0.9)
        _training_row("2025-02-01 00:00:00", "LSE", "all", 19, 0.79)
        training = _summary()["training"]
        assert [(r["exchange"], r["inside"], r["dates"], r["independent_periods"]) for r in training] == [
            ("LSE", 0.79, 19, 1), ("NYSE", 0.81, 309, 30)]
        assert {r["trained_at"] for r in training} == {"2025-02-01 00:00:00"}
        assert {r["trained_local"] for r in training} == {fmt_stored_utc("2025-02-01 00:00:00")}


class TestScopeTaggingMigration:
    def test_tags_existing_rows_by_current_membership_and_leaves_untracked_untagged(self):
        from db import schema as db_schema
        for ticker in ("PM_MG1", "PM_MG2", "PM_MG3"):
            _seed_predicted_movers_row(ticker, "2024-05-01", 100.0, 95.0, 105.0, "2024-05-15")
        with patch("db.helpers.get_portfolio_tickers", return_value=["PM_MG1"]), \
             patch("db.helpers.get_watchlist_only_tickers", return_value=["PM_MG2"]):
            db_schema._tag_predicted_movers_history_scope()
        conn = db.get_connection()
        try:
            scopes = {r["ticker"]: r["scope"] for r in conn.execute(
                "SELECT ticker, scope FROM predicted_movers_history WHERE ticker IN ('PM_MG1', 'PM_MG2', 'PM_MG3')"
            ).fetchall()}
        finally:
            conn.close()
        assert scopes == {"PM_MG1": "portfolio", "PM_MG2": "watchlist", "PM_MG3": None}

    def test_never_retags_a_row_that_already_has_a_scope(self):
        from db import schema as db_schema
        row_id = _seed_predicted_movers_row("PM_MG4", "2024-05-01", 100.0, 95.0, 105.0, "2024-05-15")
        conn = db.get_connection()
        try:
            conn.execute("UPDATE predicted_movers_history SET scope='watchlist' WHERE id=?", (row_id,))
            conn.commit()
        finally:
            conn.close()
        with patch("db.helpers.get_portfolio_tickers", return_value=["PM_MG4"]), \
             patch("db.helpers.get_watchlist_only_tickers", return_value=[]):
            db_schema._tag_predicted_movers_history_scope()
        conn = db.get_connection()
        try:
            assert conn.execute("SELECT scope FROM predicted_movers_history WHERE id=?", (row_id,)).fetchone()["scope"] == "watchlist"
        finally:
            conn.close()


class TestPortfolioAndWatchlistSplit:
    def test_overlap_belongs_to_portfolio_only(self):
        with patch("accounts.accounts_engine.get_combined_holdings", return_value={T_A: {}, T_B: {}}), \
             patch("db.database.get_watchlist_tickers", return_value=[T_B, T_C]):
            assert db_helpers.get_portfolio_tickers() == sorted([T_A, T_B])
            assert db_helpers.get_watchlist_only_tickers() == [T_C]

    def test_ignored_ticker_excluded_from_both(self):
        config = {"IGNORED_TICKERS": [T_A, T_C]}
        with patch("accounts.accounts_engine.get_combined_holdings", return_value={T_A: {}, T_B: {}}), \
             patch("db.database.get_watchlist_tickers", return_value=[T_C, "PM_D"]), \
             patch("db.helpers.load_config", return_value=config):
            assert db_helpers.get_portfolio_tickers() == [T_B]
            assert db_helpers.get_watchlist_only_tickers() == ["PM_D"]


class TestGetPortfolioWatchlistTickers:
    def test_unions_holdings_and_watchlist(self):
        with patch("accounts.accounts_engine.get_combined_holdings", return_value={T_A: {}}), \
             patch("db.database.get_watchlist_tickers", return_value=[T_B]):
            tickers = db_helpers.get_portfolio_watchlist_tickers()
        assert tickers == sorted([T_A, T_B])

    def test_ignored_ticker_excluded(self):
        config = {"IGNORED_TICKERS": [T_A]}
        with patch("accounts.accounts_engine.get_combined_holdings", return_value={T_A: {}}), \
             patch("db.database.get_watchlist_tickers", return_value=[T_B]), \
             patch("db.helpers.load_config", return_value=config):
            tickers = db_helpers.get_portfolio_watchlist_tickers()
        assert tickers == [T_B]


def test_the_migration_corrects_only_outcomes_compared_across_a_split(tmp_path, monkeypatch, empty_history):
    from db import schema as db_schema
    monkeypatch.setattr(db_schema, "HISTORICAL_DIR", tmp_path)
    days = pd.DatetimeIndex(["2024-03-01", "2024-03-15"])
    pd.DataFrame({"Close": [12.5, 13.75]}, index=days).to_parquet(tmp_path / "PM_MS1.parquet")
    pd.DataFrame({"Close": [100.0, 60.0]}, index=days).to_parquet(tmp_path / "PM_MS3.parquet")
    actuals = {"PM_MS1": 13.75, "PM_MS3": 60.0, "PM_MS4": 13.75}
    ids = {t: _seed_predicted_movers_row(t, "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15", actual_price=a) for t, a in actuals.items()}
    before_split = _seed_predicted_movers_row("PM_MS1", "2024-02-29", 100.0, 105.0, 115.0, "2024-03-15", actual_price=110.0)
    conn = db.get_connection()
    try:
        conn.execute("UPDATE predicted_movers_history SET actual_date = '2024-03-15', within_band_correct = 0")
        conn.execute("UPDATE predicted_movers_history SET predicted_date = '2024-03-01', ticker = 'PM_MS2' WHERE id = ?", (before_split,))
        pd.DataFrame({"Close": [12.5, 13.75]}, index=days).to_parquet(tmp_path / "PM_MS2.parquet")
        (tmp_path / "PM_MS3.parquet").write_bytes(b"not parquet")
        assert db_schema._rescale_range_outcomes(conn.cursor()) == (1, False)
        pd.DataFrame({"Close": [100.0, 60.0]}, index=days).to_parquet(tmp_path / "PM_MS3.parquet")
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM predicted_movers_history")}
        assert db_schema._rescale_range_outcomes(conn.cursor()) == (0, True)
        conn.rollback()
    finally:
        conn.close()
    assert rows[ids["PM_MS1"]]["actual_price"] == pytest.approx(110.0) and rows[ids["PM_MS1"]]["within_band_correct"] == 1
    assert (rows[ids["PM_MS3"]]["actual_price"], rows[ids["PM_MS4"]]["actual_price"], rows[before_split]["actual_price"]) == (60.0, 13.75, 110.0)
