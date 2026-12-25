"""History recorded for a later get_changes: Heat Index per day, Buy Recommendation per day, and the Watchlist / Position Target change log with its source and retention."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from ops import maintenance_engine
from quant import score_analysis
from accounts import accounts_engine, portfolio_metrics_engine
from constants import CHANGE_HISTORY_RETENTION_DAYS, HEAT_INDEX_METHOD_VERSION
from db import account_store, change_history, schema as db_schema
from db.database import get_connection
from risk.risk_orchestrator_engine import persist_heat_index

pytestmark = pytest.mark.restore_tables(
    "portfolio_heat_index", "portfolio_heat_index_history", "buy_recommendation_history", "watchlist_target_changes",
    "accounts", "account_transactions", "holding_price_limits", "watchlist_items", "data_migrations",
)

TICKER, OTHER = "ZZCHG", "ZZCHGB"
FIELDS = ("kind", "account_id", "ticker", "old_low", "old_high", "new_low", "new_high", "source", "reason")


def rows(query, *args):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(query, args)]
    finally:
        conn.close()


def changes(ticker=TICKER):
    return [tuple(r[f] for f in FIELDS) for r in rows("SELECT * FROM watchlist_target_changes WHERE ticker = ? ORDER BY id", ticker)]


def heat(scope="zz:all", phi=42.5, tier="YELLOW", **extra):
    return {
        "scope": scope, "scope_label": scope, "phi_score": phi, "tier": tier, "var_pct_of_equity": 2.1, "var_tier": "YELLOW",
        "max_correlation": 0.6, "weighted_correlation": 0.55, "raw_tier": "GREEN", "fund_contents_unknown": None, "correlation_tier": "YELLOW", "drawdown_pct": 3.0, "drawdown_tier": "GREEN", "breakdown_json": "[]", **extra,
    }


class TestHeatIndexHistory:
    def test_written_next_to_the_latest_value_with_the_home_exchange_date(self):
        persist_heat_index(heat())
        [row] = rows("SELECT * FROM portfolio_heat_index_history WHERE scope = 'zz:all'")
        assert row["snapshot_date"] == change_history_date()
        assert (row["phi_score"], row["tier"], row["var_pct_of_equity"], row["max_correlation"], row["drawdown_tier"]) == (42.5, "YELLOW", 2.1, 0.6, "GREEN")
        assert (row["weighted_correlation"], row["raw_tier"], row["method_version"]) == (0.55, "GREEN", HEAT_INDEX_METHOD_VERSION)
        assert rows("SELECT phi_score FROM portfolio_heat_index WHERE scope = 'zz:all'") == [{"phi_score": 42.5}]

    def test_the_last_run_of_a_day_wins_and_each_scope_has_one_row(self):
        persist_heat_index(heat(phi=42.5))
        persist_heat_index(heat(phi=80.0, tier="RED"))
        persist_heat_index(heat(scope="zz:acct", phi=10.0, tier="GREEN"))
        history = rows("SELECT scope, phi_score, tier FROM portfolio_heat_index_history WHERE scope LIKE 'zz:%' ORDER BY scope")
        assert history == [{"scope": "zz:acct", "phi_score": 10.0, "tier": "GREEN"}, {"scope": "zz:all", "phi_score": 80.0, "tier": "RED"}]

    def test_an_unavailable_score_is_stored_as_null(self):
        persist_heat_index(heat(phi=None, tier=None, var_pct_of_equity=None))
        [row] = rows("SELECT * FROM portfolio_heat_index_history WHERE scope = 'zz:all'")
        assert row["phi_score"] is None and row["tier"] is None and row["var_pct_of_equity"] is None

    def test_a_later_day_adds_a_row(self):
        persist_heat_index(heat())
        with patch("risk.risk_orchestrator_engine.home_exchange_local_date", return_value=datetime(2030, 1, 2).date()):
            persist_heat_index(heat(phi=11.0))
        assert "2030-01-02" in [r["snapshot_date"] for r in rows("SELECT snapshot_date FROM portfolio_heat_index_history WHERE scope = 'zz:all'")]
        assert len(rows("SELECT 1 FROM portfolio_heat_index_history WHERE scope = 'zz:all'")) == 2


def change_history_date():
    import time_engine
    return time_engine.home_exchange_local_date().isoformat()


def _buy_result(recommended, rr=2.5, score=61.0):
    return {"recommended": recommended, "pillar_confluence": {"direction": "bullish"}, "risk_reward": {"risk_reward": rr, "passes": recommended}, "regime_weighted_score": None if score is None else {"score": score, "regime": "Bull"}}


class TestBuyRecommendationHistory:
    @staticmethod
    def _snapshot(tickers, verdicts, confluence):
        with patch("db.helpers.get_portfolio_watchlist_tickers", return_value=tickers), \
             patch.object(score_analysis, "evaluate_pillar_confluence_batch", return_value=confluence) as pillars, \
             patch.object(score_analysis, "evaluate_buy_recommendation_batch", return_value=verdicts) as batch:
            count = score_analysis.snapshot_buy_recommendations()
        return count, pillars, batch

    def test_every_portfolio_and_watchlist_ticker_is_recorded_with_its_confluence_direction(self):
        tickers = ["ZZBR1", "ZZBR2", "ZZBR3", "ZZBR4", "ZZBR5"]
        verdicts = {"ZZBR1": _buy_result(True), "ZZBR2": _buy_result(False, rr=0.8, score=None), "ZZBR3": None, "ZZBR4": None, "ZZBR5": None}
        confluence = {"ZZBR1": {"direction": "bullish"}, "ZZBR2": {"direction": "bullish"}, "ZZBR3": {"direction": "bearish"}, "ZZBR4": {"direction": None}}
        count, pillars, batch = self._snapshot(tickers, verdicts, confluence)
        assert count == 5
        pillars.assert_called_once_with(tickers)
        batch.assert_called_once_with(tickers, confluence_by_ticker=confluence)
        stored = {r["ticker"]: r for r in rows("SELECT * FROM buy_recommendation_history WHERE ticker LIKE 'ZZBR%'")}
        assert (stored["ZZBR1"]["recommended"], stored["ZZBR1"]["confluence_direction"], stored["ZZBR1"]["rr_ratio"], stored["ZZBR1"]["regime_weighted_score"]) == (1, "bullish", 2.5, 61.0)
        assert (stored["ZZBR2"]["recommended"], stored["ZZBR2"]["rr_ratio"], stored["ZZBR2"]["regime_weighted_score"]) == (0, 0.8, None)
        assert (stored["ZZBR3"]["recommended"], stored["ZZBR3"]["confluence_direction"], stored["ZZBR3"]["rr_ratio"], stored["ZZBR3"]["regime_weighted_score"]) == (0, "bearish", None, None)
        assert (stored["ZZBR4"]["recommended"], stored["ZZBR4"]["confluence_direction"]) == (0, None)
        assert (stored["ZZBR5"]["recommended"], stored["ZZBR5"]["confluence_direction"]) == (0, None)
        assert {r["snapshot_date"] for r in stored.values()} == {change_history_date()}

    def test_a_second_snapshot_of_the_day_replaces_the_first(self):
        self._snapshot(["ZZBR1"], {"ZZBR1": _buy_result(True)}, {"ZZBR1": {"direction": "bullish"}})
        self._snapshot(["ZZBR1"], {"ZZBR1": None}, {"ZZBR1": {"direction": "bearish"}})
        [row] = rows("SELECT * FROM buy_recommendation_history WHERE ticker = 'ZZBR1'")
        assert (row["recommended"], row["rr_ratio"], row["confluence_direction"]) == (0, None, "bearish")


class TestChangeLog:
    @pytest.fixture
    def book(self):
        watchlist = account_store.get_watchlist_account()["id"]
        account = account_store.create_account("ChangeLogAcct", "GBP", initial_cash=0.0)
        account_store.add_transaction(account, "Buy", "2026-01-05", ticker=TICKER, currency="GBP", quantity=10, unit_price=100, exchange_rate=1.0)
        return watchlist, account

    def test_a_watchlist_add_is_recorded_once_and_a_duplicate_add_records_nothing(self, book):
        watchlist, _ = book
        first = account_store.add_watchlist_item(watchlist, TICKER)
        assert account_store.add_watchlist_item(watchlist, TICKER) == first
        assert changes() == [("watchlist_add", None, TICKER, None, None, None, None, "dashboard", None)]

    def test_a_refused_ticker_records_nothing(self, book):
        assert account_store.add_watchlist_item(book[0], "../bad") is None
        assert changes("../bad") == []

    def test_a_watchlist_removal_records_the_removal_and_the_target_it_deleted(self, book):
        watchlist, _ = book
        account_store.add_watchlist_item(watchlist, TICKER)
        account_store.upsert_holding_price_limit(watchlist, TICKER, low_limit=90.0, high_limit=120.0)
        assert account_store.remove_watchlist_ticker(watchlist, TICKER, source="mcp")
        assert changes()[-2:] == [
            ("watchlist_remove", None, TICKER, None, None, None, None, "mcp", None),
            ("target_clear", watchlist, TICKER, 90.0, 120.0, None, None, "mcp", "the ticker left the Watchlist"),
        ]

    def test_an_add_with_limits_stores_the_item_and_its_target_in_one_commit(self, book):
        watchlist, _ = book
        assert account_store.add_watchlist_item(watchlist, TICKER, source="mcp", limits={"low_limit": 90.0, "high_limit": 120.0})
        assert account_store.get_holding_price_limits_for_ticker(TICKER)[watchlist] == {"low_limit": 90.0, "high_limit": 120.0}
        assert changes() == [
            ("watchlist_add", None, TICKER, None, None, None, None, "mcp", None),
            ("target_set", watchlist, TICKER, None, None, 90.0, 120.0, "mcp", None),
        ]

    def test_a_failing_target_write_leaves_neither_the_item_nor_the_target(self, book):
        watchlist, _ = book
        with patch("db.account_store._upsert_holding_price_limit", side_effect=RuntimeError("boom")):
            assert account_store.add_watchlist_item(watchlist, TICKER, limits={"low_limit": 90.0}) is None
        assert TICKER not in account_store.get_watchlist_tickers()
        assert account_store.get_holding_price_limits_for_ticker(TICKER) == {} and changes() == []

    def test_removing_an_unwatched_ticker_records_nothing(self, book):
        assert account_store.remove_watchlist_ticker(book[0], TICKER) is False
        assert changes() == []

    def test_a_bulk_delete_records_one_removal_per_ticker(self, book):
        watchlist, _ = book
        ids = [account_store.add_watchlist_item(watchlist, t) for t in (TICKER, OTHER)]
        account_store.upsert_holding_price_limit(watchlist, OTHER, high_limit=5.0)
        assert account_store.delete_watchlist_items(watchlist, ids) == 2
        assert [c[0] for c in changes()] == ["watchlist_add", "watchlist_remove"]
        assert [c[0] for c in changes(OTHER)] == ["watchlist_add", "target_set", "watchlist_remove", "target_clear"]
        assert changes(OTHER)[-1] == ("target_clear", watchlist, OTHER, None, 5.0, None, None, "dashboard", "the ticker left the Watchlist")

    def test_target_sets_record_old_and_new_limits_and_a_partial_update_keeps_the_other(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0)
        account_store.upsert_holding_price_limit(account, TICKER, high_limit=120.0, source="mcp")
        assert changes() == [
            ("target_set", account, TICKER, None, None, 90.0, None, "dashboard", None),
            ("target_set", account, TICKER, 90.0, None, 90.0, 120.0, "mcp", None),
        ]

    def test_an_unchanged_set_records_nothing(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0, high_limit=120.0)
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0, high_limit=120.0)
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0)
        assert len(changes()) == 1

    def test_a_null_set_without_a_previous_target_records_nothing(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=None, high_limit=None)
        assert changes() == []

    def test_a_set_leaving_both_limits_null_is_a_clear_but_clearing_one_is_a_set(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0, high_limit=120.0)
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=None)
        account_store.upsert_holding_price_limit(account, TICKER, high_limit=None)
        assert [(c[0], c[3:7]) for c in changes()[1:]] == [("target_set", (90.0, 120.0, None, 120.0)), ("target_clear", (None, 120.0, None, None))]

    def test_the_engine_wrappers_default_to_dashboard_and_forward_the_source(self, book, monkeypatch):
        watchlist, _ = book
        monkeypatch.setattr(accounts_engine, "resolve_watchlist_metadata", lambda t: {"company_name": None, "currency": "GBP", "quote_type": "EQUITY", "exchange": None})
        accounts_engine.add_watchlist_ticker(watchlist, TICKER)
        portfolio_metrics_engine.set_position_target(watchlist, TICKER, low_limit=90.0)
        portfolio_metrics_engine.set_holding_price_limit(watchlist, TICKER, high_limit=120.0, source="mcp")
        assert [(c[0], c[7]) for c in changes()] == [("watchlist_add", "dashboard"), ("target_set", "dashboard"), ("target_set", "mcp")]

    def test_a_full_sale_clears_targets_as_automatic_with_its_reason(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0, high_limit=120.0)
        account_store.add_transaction(account, "Sell", "2026-02-05", ticker=TICKER, currency="GBP", quantity=10, unit_price=110, exchange_rate=1.0)
        assert changes()[-1] == ("target_clear", account, TICKER, 90.0, 120.0, None, None, "automatic", "the position is closed")

    def test_a_partial_sale_records_nothing(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0)
        account_store.add_transaction(account, "Sell", "2026-02-05", ticker=TICKER, currency="GBP", quantity=4, unit_price=110, exchange_rate=1.0)
        assert len(changes()) == 1

    def test_deleting_an_account_clears_its_targets_as_automatic(self, book):
        _, account = book
        account_store.upsert_holding_price_limit(account, TICKER, high_limit=130.0)
        account_store.soft_delete_account(account)
        assert changes()[-1] == ("target_clear", account, TICKER, None, 130.0, None, None, "automatic", "the account was deleted")

    def test_the_one_time_migration_pass_records_nothing(self, book):
        watchlist, account = book
        account_store.add_watchlist_item(watchlist, OTHER)
        account_store.upsert_holding_price_limit(account, TICKER, low_limit=90.0)
        account_store.upsert_holding_price_limit(watchlist, TICKER, low_limit=80.0)
        before = rows("SELECT COUNT(*) AS n FROM watchlist_target_changes WHERE ticker IN (?, ?)", TICKER, OTHER)
        accounts_engine.clear_orphaned_position_targets()
        assert rows("SELECT COUNT(*) AS n FROM watchlist_target_changes WHERE ticker IN (?, ?)", TICKER, OTHER) == before
        assert account_store.get_holding_price_limits_for_ticker(TICKER).get(watchlist) is None

    def test_the_pension_benchmark_re_add_is_recorded_as_maintenance(self, monkeypatch):
        monkeypatch.setattr(maintenance_engine, "PENSION_BENCHMARK_WATCHLIST_TICKERS", (TICKER,))
        monkeypatch.setattr(maintenance_engine, "resolve_watchlist_metadata", lambda t: {"company_name": None, "currency": "USD", "quote_type": "ETF", "exchange": None})
        monkeypatch.setattr(maintenance_engine, "get_ticker_notes", lambda t: ["note"])
        maintenance_engine.MaintenanceEngine().ensure_pension_benchmarks_on_watchlist()
        assert changes() == [("watchlist_add", None, TICKER, None, None, None, None, "maintenance", None)]

    def test_an_unknown_source_is_a_programming_error_and_writes_nothing(self, book):
        watchlist, account = book
        with pytest.raises(ValueError):
            account_store.add_watchlist_item(watchlist, TICKER, source="web")
        with pytest.raises(ValueError):
            account_store.upsert_holding_price_limit(account, TICKER, low_limit=1.0, source="")
        with pytest.raises(ValueError):
            account_store.remove_watchlist_ticker(watchlist, TICKER, source="x")
        with pytest.raises(ValueError):
            account_store.delete_watchlist_items(watchlist, [1], source="x")
        assert changes() == [] and account_store.get_watchlist_items(watchlist) == []

    def test_a_failed_change_leaves_no_log_row(self, book, monkeypatch):
        watchlist, _ = book
        monkeypatch.setattr(account_store, "record_change", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        assert account_store.add_watchlist_item(watchlist, TICKER) is None
        assert changes() == [] and account_store.get_watchlist_items(watchlist) == []


class TestPrune:
    def test_rows_older_than_the_retention_are_deleted_from_all_three_tables(self):
        old = (datetime.now(timezone.utc) - timedelta(days=CHANGE_HISTORY_RETENTION_DAYS + 1)).strftime("%Y-%m-%d %H:%M:%S")
        new = (datetime.now(timezone.utc) - timedelta(days=CHANGE_HISTORY_RETENTION_DAYS - 1)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_connection()
        try:
            for stamp, day in ((old, "2020-01-01"), (new, "2030-01-01")):
                conn.execute("INSERT INTO portfolio_heat_index_history (scope, snapshot_date, recorded_at) VALUES ('zz', ?, ?)", (day, stamp))
                conn.execute("INSERT INTO buy_recommendation_history (ticker, snapshot_date, recommended, recorded_at) VALUES ('ZZP', ?, 1, ?)", (day, stamp))
                conn.execute("INSERT INTO watchlist_target_changes (changed_at, kind, ticker, source) VALUES (?, 'watchlist_add', 'ZZP', 'dashboard')", (stamp,))
            conn.commit()
        finally:
            conn.close()
        engine = maintenance_engine.MaintenanceEngine()
        engine.prune_change_history()
        assert engine.metrics["change_history_deleted"] >= 3
        assert [r["recorded_at"] for r in rows("SELECT recorded_at FROM portfolio_heat_index_history WHERE scope = 'zz'")] == [new]
        assert [r["recorded_at"] for r in rows("SELECT recorded_at FROM buy_recommendation_history WHERE ticker = 'ZZP'")] == [new]
        assert [r["changed_at"] for r in rows("SELECT changed_at FROM watchlist_target_changes WHERE ticker = 'ZZP'")] == [new]

    def test_run_prunes_the_change_history(self):
        engine = maintenance_engine.MaintenanceEngine()
        with patch.object(maintenance_engine.MaintenanceEngine, "prune_change_history") as prune:
            for name in ("ensure_pension_benchmarks_on_watchlist", "prune_database_logs", "prune_scheduler_run_history", "prune_mcp_audit_log", "prune_mcp_problem_log", "prune_mcp_write_log",
                         "prune_nextcloud_talk_stats", "prune_fundamentals_refresh_runs", "prune_data_source_checks", "prune_pulse_cache", "garbage_collect_files", "enforce_ghostfolio_disabled", "vacuum_database", "log_notification"):
                setattr(engine, name, lambda: None)
            engine.run()
        prune.assert_called_once_with()


class TestFirstChangeAt:
    def test_is_the_oldest_stored_time_or_none_when_the_log_is_empty(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM watchlist_target_changes")
            conn.commit()
            assert change_history.first_change_at() is None
            for stamp in ("2026-03-02 10:00:00", "2026-03-01 09:30:00"):
                conn.execute("INSERT INTO watchlist_target_changes (changed_at, kind, ticker, source) VALUES (?, 'watchlist_add', ?, 'dashboard')", (stamp, TICKER))
            conn.commit()
        finally:
            conn.close()
        assert change_history.first_change_at() == "2026-03-01 09:30:00"
