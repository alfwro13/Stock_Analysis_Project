"""
Predicted Movers Tests

Covers:
  • utils.trading_days_forward()      — ~10-trading-day-forward business-day offset
  • get_leaderboard()                 — sort modes, missing-price drop, empty scope, Portfolio/Watchlist/Universe scopes
  • log_predictions()                 — insert + same-day idempotency + Portfolio/Watchlist scope tag
  • backfill_actual_outcomes()        — resolves direction/within-band correctness from
                                         quant_signals, leaves unresolved rows before target_date
  • get_accuracy_summary()            — empty + aggregate cases, per-scope split
  • db_schema._tag_predicted_movers_history_scope() — one-time tagging of pre-existing rows
  • db_helpers.get_portfolio_tickers() / get_watchlist_only_tickers() / get_portfolio_watchlist_tickers()
                                      — split, overlap goes to Portfolio, ignored-ticker filtering
"""

from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from db import database as db
from db import helpers as db_helpers
from constants import PREDICTION_HORIZON_DAYS
from ml.predicted_movers_engine import (
    SCOPE_PORTFOLIO,
    SCOPE_UNIVERSE,
    SCOPE_WATCHLIST,
    SORT_GAINERS,
    SORT_LOSERS,
    SORT_MOVERS,
    backfill_actual_outcomes,
    get_accuracy_summary,
    get_leaderboard,
    log_predictions,
)
from utils import trading_days_forward

pytestmark = pytest.mark.restore_tables("predicted_movers_history", "quant_signals")


def _target_date(predicted_date: str) -> str:
    return trading_days_forward(predicted_date, PREDICTION_HORIZON_DAYS)

T_A = "PM_A"
T_B = "PM_B"
T_C = "PM_C"


def _seed_quant_signal(ticker, date, close_price, price_q10, price_q90):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, price_q10, price_q90, quantile_scored_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))""",
            (ticker, date, close_price, price_q10, price_q90),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_predicted_movers_row(ticker, predicted_date, close_price, price_q10, price_q90, target_date):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO predicted_movers_history
               (ticker, predicted_date, predicted_ts, close_price, price_q10, price_q90, target_date)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ticker, predicted_date, "2020-01-01 10:00:00", close_price, price_q10, price_q90, target_date),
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


class TestGetLeaderboard:
    def test_empty_scope_returns_empty_list(self):
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[]):
            assert get_leaderboard(scope=SCOPE_PORTFOLIO) == []

    def test_a_ticker_with_an_unadjusted_split_is_left_out(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 108.0, 112.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A, T_B]), \
             patch("ml.predicted_movers_engine.get_split_suspect_tickers", return_value={T_B}), \
             patch("ml.predicted_movers_engine.current_price_map", return_value={t: (100.0, "USD") for t in (T_A, T_B)}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            assert [r["ticker"] for r in get_leaderboard(scope=SCOPE_PORTFOLIO)] == [T_A]

    def test_portfolio_and_watchlist_scopes_read_their_own_lists(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 108.0, 112.0)
        prices = {T_A: (100.0, "USD"), T_B: (100.0, "USD")}
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A]), \
             patch("ml.predicted_movers_engine.get_watchlist_only_tickers", return_value=[T_B]), \
             patch("ml.predicted_movers_engine.current_price_map", return_value=prices), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            held = get_leaderboard(scope=SCOPE_PORTFOLIO)
            watched = get_leaderboard(scope=SCOPE_WATCHLIST)
        assert [r["ticker"] for r in held] == [T_A]
        assert [r["ticker"] for r in watched] == [T_B]

    def test_unknown_scope_returns_empty_list(self):
        assert get_leaderboard(scope="portfolio_watchlist") == []

    def test_universe_scope_reads_the_universe(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)
        with patch("ml.predicted_movers_engine.get_universe_tickers", return_value=[T_A]), \
             patch("ml.predicted_movers_engine.current_price_map", return_value={T_A: (100.0, "USD")}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            results = get_leaderboard(scope=SCOPE_UNIVERSE)
        assert [r["ticker"] for r in results] == [T_A]

    def test_sort_modes_order_correctly(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 90.0, 92.0)   # predicted mid 91 → -9%
        _seed_quant_signal(T_B, "2024-01-02", 100.0, 108.0, 112.0)  # predicted mid 110 → +10%
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A, T_B]), \
             patch("ml.predicted_movers_engine.current_price_map",
                   return_value={T_A: (100.0, "USD"), T_B: (100.0, "USD")}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            gainers = get_leaderboard(scope=SCOPE_PORTFOLIO, sort_mode=SORT_GAINERS)
            losers = get_leaderboard(scope=SCOPE_PORTFOLIO, sort_mode=SORT_LOSERS)
            movers = get_leaderboard(scope=SCOPE_PORTFOLIO, sort_mode=SORT_MOVERS)

        assert gainers[0]["ticker"] == T_B
        assert losers[0]["ticker"] == T_A
        assert movers[0]["ticker"] == T_B  # 10% > 9% in absolute terms

    def test_predicted_move_is_measured_from_the_band_close_not_the_current_price(self):
        _seed_quant_signal(T_A, "2024-01-02", 100.0, 95.0, 105.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A]), \
             patch("ml.predicted_movers_engine.current_price_map", return_value={T_A: (106.0, "USD")}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            results = get_leaderboard(scope=SCOPE_PORTFOLIO)
        assert results[0]["predicted_move_pct"] == pytest.approx(0.0)
        assert results[0]["current_price"] == 106.0

    def test_non_positive_band_close_drops_row(self):
        _seed_quant_signal(T_A, "2024-01-02", 0.0, 95.0, 105.0)
        _seed_quant_signal(T_B, "2024-01-02", None, 95.0, 105.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A, T_B]), \
             patch("ml.predicted_movers_engine.current_price_map",
                   return_value={T_A: (100.0, "USD"), T_B: (100.0, "USD")}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            assert get_leaderboard(scope=SCOPE_PORTFOLIO) == []

    def test_missing_current_price_drops_row(self):
        _seed_quant_signal(T_C, "2024-01-02", 100.0, 95.0, 105.0)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_C]), \
             patch("ml.predicted_movers_engine.current_price_map", return_value={}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            results = get_leaderboard(scope=SCOPE_PORTFOLIO)
        assert results == []


    @staticmethod
    def _leaderboard_tickers(close_price, currency):
        _seed_quant_signal(T_A, "2024-01-02", close_price, close_price * 0.9, close_price * 1.1)
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=[T_A]), \
             patch("ml.predicted_movers_engine.current_price_map",
                   return_value={T_A: (close_price, currency)}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            return [r["ticker"] for r in get_leaderboard(scope=SCOPE_PORTFOLIO)]

    def test_sub_dollar_usd_close_is_dropped(self):
        assert self._leaderboard_tickers(0.0004, "USD") == []

    def test_close_of_one_dollar_or_more_is_kept(self):
        assert self._leaderboard_tickers(1.0, "USD") == [T_A]

    def test_pence_close_below_one_pound_is_dropped(self):
        assert self._leaderboard_tickers(50.0, "GBp") == []

    def test_pence_close_above_one_pound_is_kept(self):
        assert self._leaderboard_tickers(150.0, "GBp") == [T_A]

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

    def test_the_leaderboard_leaves_it_out(self):
        self._seed()
        tickers = ["PM_SPLIT", "PM_CLEAN"]
        with patch("ml.predicted_movers_engine.get_portfolio_tickers", return_value=tickers), \
             patch("ml.predicted_movers_engine.current_price_map", return_value={t: (100.0, "USD") for t in tickers}), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            assert [r["ticker"] for r in get_leaderboard(scope=SCOPE_PORTFOLIO)] == ["PM_CLEAN"]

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


class TestBackfillActualOutcomes:
    def test_returns_zero_when_no_pending_rows(self):
        with patch("db.helpers.get_unresolved_predicted_movers", return_value=[]):
            assert backfill_actual_outcomes() == 0

    def test_resolves_direction_correct_and_within_band(self):
        row_id = _seed_predicted_movers_row("PM_BF1", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF1", "2024-03-15", 112.0, None, None)
        resolved = backfill_actual_outcomes()
        assert resolved == 1
        conn = db.get_connection()
        try:
            row = dict(conn.execute(
                "SELECT * FROM predicted_movers_history WHERE id=?", (row_id,)
            ).fetchone())
        finally:
            conn.close()
        assert row["actual_price"] == 112.0
        assert row["actual_date"] == "2024-03-15"
        assert row["direction_correct"] == 1   # predicted mid 110 > 100, actual 112 > 100
        assert row["within_band_correct"] == 1  # 105 <= 112 <= 115

    def test_outside_band_and_wrong_direction(self):
        row_id = _seed_predicted_movers_row("PM_BF2", "2024-03-01", 100.0, 105.0, 115.0, "2024-03-15")
        _seed_quant_signal("PM_BF2", "2024-03-15", 90.0, None, None)  # fell instead of rose
        backfill_actual_outcomes()
        conn = db.get_connection()
        try:
            row = dict(conn.execute(
                "SELECT * FROM predicted_movers_history WHERE id=?", (row_id,)
            ).fetchone())
        finally:
            conn.close()
        assert row["direction_correct"] == 0
        assert row["within_band_correct"] == 0

    def test_leaves_rows_before_target_date_unresolved(self):
        _seed_predicted_movers_row("PM_BF3", "2024-03-01", 100.0, 95.0, 105.0, "2099-12-31")
        backfill_actual_outcomes()
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT direction_correct FROM predicted_movers_history WHERE ticker='PM_BF3'"
            ).fetchone()
        finally:
            conn.close()
        assert row["direction_correct"] is None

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


class TestGetAccuracySummary:
    def test_splits_history_by_scope(self):
        for ticker, scope, correct in (("PM_SC1", SCOPE_PORTFOLIO, 1), ("PM_SC2", SCOPE_WATCHLIST, 0)):
            row_id = _seed_predicted_movers_row(ticker, "2024-04-01", 100.0, 95.0, 105.0, "2024-04-15")
            conn = db.get_connection()
            try:
                conn.execute("UPDATE predicted_movers_history SET scope=?, direction_correct=?, within_band_correct=1 WHERE id=?",
                             (scope, correct, row_id))
                conn.commit()
            finally:
                conn.close()
        with patch("ml.predicted_movers_engine.get_company_names", return_value={}):
            held = get_accuracy_summary(SCOPE_PORTFOLIO)
            watched = get_accuracy_summary(SCOPE_WATCHLIST)
        held_rows = [r for r in held["by_ticker"] if r["ticker"].startswith("PM_SC")]
        watched_rows = [r for r in watched["by_ticker"] if r["ticker"].startswith("PM_SC")]
        assert [r["ticker"] for r in held_rows] == ["PM_SC1"]
        assert [r["ticker"] for r in watched_rows] == ["PM_SC2"]
        assert held_rows[0]["direction_accuracy"] == 100.0
        assert watched_rows[0]["direction_accuracy"] == 0.0

    def test_empty_table_returns_shape(self):
        with patch("ml.predicted_movers_engine.get_predicted_movers_accuracy",
                   return_value={"by_ticker": [], "overall": {}}):
            data = get_accuracy_summary()
        assert data == {"by_ticker": [], "overall": {}}

    def test_enriches_with_company_names(self):
        fake_accuracy = {
            "by_ticker": [{"ticker": "PM_ACC1", "total": 1, "resolved": 1, "pending": 0,
                            "direction_accuracy": 100.0, "within_band_accuracy": 100.0}],
            "overall": {"total": 1, "resolved": 1, "pending": 0,
                        "direction_accuracy": 100.0, "within_band_accuracy": 100.0},
        }
        with patch("ml.predicted_movers_engine.get_predicted_movers_accuracy", return_value=fake_accuracy), \
             patch("ml.predicted_movers_engine.get_company_names", return_value={"PM_ACC1": "Test Co"}):
            data = get_accuracy_summary()
        assert data["by_ticker"][0]["company_name"] == "Test Co"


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
