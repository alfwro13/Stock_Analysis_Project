"""research_tickers: the gates, the caps, validation, the queued reply, the research thread's outcome rows, reuse and in-flight skips, cancel, credential binding and the snapshot's research part."""
import contextvars
import json
import math
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from constants import MCP_RESEARCH_LIMIT_BOUNDS, MCP_RESEARCH_LIMIT_DEFAULTS
from db import mcp_write_log as log
from db.database import get_connection
from mcp_server import caller, keys, research, writes

from .helpers import MCP_KEY, RESEARCH_NOT_ENABLED, call, error_text, rpc, tool_data, tool_units

pytestmark = [
    pytest.mark.usefixtures("offline_yahoo"),
    pytest.mark.restore_tables("mcp_write_log", "mcp_api_keys", "mcp_oauth_grants", "stock_signals", "quant_signals", "market_pulse_cache"),
]

A, B, C = "ZZRSA", "ZZRSB", "ZZRSC"
OTHER_KEY = 987654
_DONE = [{"step": "profile", "label": "Profile", "result": "done", "reason": None}, {"step": "news", "label": "News", "result": "skipped", "reason": "no feed"}]
_NOTHING = [{"step": "profile", "label": "Profile", "result": "failed", "reason": "no data"}]


class _Deferred:
    """Stands in for the research thread: queued runs execute when the test calls run()."""

    def __init__(self):
        self.pending = []

    def submit(self, fn, *args):
        self.pending.append((fn, args))

    def run(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)


@pytest.fixture
def settings(monkeypatch):
    """The saved research switch and limits that mcp_server.research reads; mutable so a test can change them."""
    values = {"MCP_RESEARCH_ENABLED": True, "MCP_RESEARCH_LIMITS": dict(MCP_RESEARCH_LIMIT_DEFAULTS)}
    monkeypatch.setattr("mcp_server.research.load_config", lambda: values)
    return values


@pytest.fixture
def thread(monkeypatch, settings):
    """Research enabled for the key behind mcp_client, a deferred research thread and a refresh that finishes every ticker."""
    keys.set_research_allowed(keys.match(MCP_KEY), True)
    deferred = _Deferred()
    monkeypatch.setattr(research, "_executor", deferred)
    monkeypatch.setattr(research, "MCP_RESEARCH_TICKER_PAUSE_SECONDS", 0)
    monkeypatch.setattr(research, "_last_end", 0.0)
    monkeypatch.setattr(research, "_runs", {})
    refresh = MagicMock(return_value=_DONE)
    monkeypatch.setattr("data_engine.refresh_single_ticker", refresh)
    deferred.refresh = refresh
    return deferred


def rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_write_log ORDER BY rowid")]
    finally:
        conn.close()


def seed(count, *, credential=("key", OTHER_KEY), at=None, status="executed", prefix="ZZOLD"):
    moment = (at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(count):
        log.insert({
            "id": f"{prefix}{credential[1]}{i}{status[:2]}{moment[-8:].replace(':', '')}"[:20], "kind": "research_ticker", "credential_kind": credential[0],
            "credential_id": credential[1], "ticker": f"{prefix}{i}", "expected": "{}", "proposed": "{}", "summary": "seed",
            "status": status, "created_at": moment, "expires_at": moment,
        })


def research_call(client, tickers):
    return call(client, "research_tickers", {"tickers": tickers})


def queued(client, tickers):
    return tool_data(research_call(client, tickers))["data"]


def by_ticker(data):
    return {t["ticker"]: t for t in data["tickers"]}


class TestGates:
    def test_the_switch_off_refuses_and_writes_nothing(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_ENABLED"] = False
        assert error_text(research_call(mcp_client, [A])) == RESEARCH_NOT_ENABLED
        assert rows() == [] and thread.pending == []

    def test_the_credential_flag_off_refuses_with_the_same_text(self, mcp_client, thread):
        keys.set_research_allowed(keys.match(MCP_KEY), False)
        assert error_text(research_call(mcp_client, [A])) == RESEARCH_NOT_ENABLED
        assert rows() == [] and thread.pending == []

    def test_both_off_gives_the_same_text(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_ENABLED"] = False
        keys.set_research_allowed(keys.match(MCP_KEY), False)
        assert error_text(research_call(mcp_client, [A])) == RESEARCH_NOT_ENABLED
        assert rows() == []

    def test_the_write_flag_does_not_open_research(self, mcp_client, thread):
        keys.set_research_allowed(keys.match(MCP_KEY), False)
        keys.set_write_allowed(keys.match(MCP_KEY), True)
        assert error_text(research_call(mcp_client, [A])) == RESEARCH_NOT_ENABLED

    def test_the_flags_are_read_live(self, mcp_client, thread, settings):
        queued(mcp_client, [A])
        settings["MCP_RESEARCH_ENABLED"] = False
        assert error_text(research_call(mcp_client, [B])) == RESEARCH_NOT_ENABLED


class TestCaps:
    def test_more_tickers_than_the_per_call_limit_are_refused_whole(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_call"] = 2
        assert error_text(research_call(mcp_client, [A, B, C])) == "Too many tickers: at most 2 per call (Settings → MCP Server → MCP Research)."
        assert rows() == [] and thread.pending == []

    def test_the_per_call_limit_counts_the_asked_tickers_not_the_new_ones(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_call"] = 2
        queued(mcp_client, [A])
        thread.run()
        assert error_text(research_call(mcp_client, [A, B, C])).startswith("Too many tickers")

    def test_the_hourly_limit_is_per_connection_and_names_what_is_left(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_hour"] = 3
        seed(2, credential=("key", keys.match(MCP_KEY)), at=datetime.now(timezone.utc) - timedelta(minutes=30))
        before = rows()
        assert error_text(research_call(mcp_client, [A, B])) == (
            "Research limit reached: 3 tickers per connection per rolling hour, 1 left (Settings → MCP Server → MCP Research)."
        )
        assert rows() == before and thread.pending == []
        assert queued(mcp_client, [A])["tickers"][0]["status"] == "queued"

    def test_rows_older_than_an_hour_and_other_connections_do_not_count_against_the_hourly_limit(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_hour"] = 2
        seed(2, credential=("key", keys.match(MCP_KEY)), at=datetime.now(timezone.utc) - timedelta(minutes=90), prefix="ZZHR")
        seed(5, credential=("key", OTHER_KEY), prefix="ZZOT")
        assert len(queued(mcp_client, [A, B])["tickers"]) == 2

    def test_the_daily_limit_counts_all_connections(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_day"] = 3
        seed(2, credential=("key", OTHER_KEY))
        before = rows()
        assert error_text(research_call(mcp_client, [A, B])) == (
            "Research limit reached: 3 tickers per UTC day across all connections, 1 left (Settings → MCP Server → MCP Research)."
        )
        assert rows() == before and thread.pending == []

    def test_refused_rows_do_not_count(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_day"] = 2
        seed(5, status="refused")
        assert len(queued(mcp_client, [A, B])["tickers"]) == 2

    @pytest.mark.parametrize("limit", ["tickers_per_call", "tickers_per_hour", "tickers_per_day"])
    def test_a_zero_limit_turns_research_off(self, mcp_client, thread, settings, limit):
        settings["MCP_RESEARCH_LIMITS"][limit] = 0
        assert error_text(research_call(mcp_client, [A])) == "Research is turned off (a limit is 0) in Settings → MCP Server → MCP Research."
        assert rows() == [] and thread.pending == []


    def test_the_schema_accepts_as_many_tickers_as_the_highest_limit_that_can_be_saved(self, mcp_client):
        tools = rpc(mcp_client, "tools/list").json()["result"]["tools"]
        schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "research_tickers")
        assert schema["properties"]["tickers"]["maxItems"] == MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_call"][1]

    def test_more_tickers_than_any_saved_limit_allows_are_refused(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_LIMITS"] = {key: high for key, (_, high) in MCP_RESEARCH_LIMIT_BOUNDS.items()}
        response = research_call(mcp_client, [f"ZZRSM{n}" for n in range(MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_call"][1] + 1)])
        body = response.json()
        assert "error" in body or body["result"]["isError"] is True
        assert rows() == []

    @pytest.mark.parametrize("cap, credentials", [("tickers_per_hour", [1] * 8), ("tickers_per_day", range(1, 9))])
    def test_simultaneous_calls_never_pass_a_cap(self, thread, settings, monkeypatch, cap, credentials):
        """The slow count lets eight calls race: without one locked step for count and write, all would be queued."""
        settings["MCP_RESEARCH_LIMITS"][cap] = 3
        monkeypatch.setattr(research, "_allowed", lambda who: True)
        real = log.research_count

        def slow(*args):
            used = real(*args)
            time.sleep(0.05)
            return used

        monkeypatch.setattr(log, "research_count", slow)

        def run(credential_id, ticker):
            caller.current.set(caller.Caller("key", credential_id, "192.0.2.1"))
            try:
                research.start([ticker])
                return "queued"
            except Exception as e:
                return str(e)

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda n, credential: contextvars.copy_context().run(run, credential, f"ZZRSP{n}"), range(8), credentials))
        assert outcomes.count("queued") == 3 and len(rows()) == 3
        assert sum("Research limit reached: 3 tickers" in text for text in outcomes) == 5


class TestValidation:
    def test_an_invalid_ticker_refuses_the_whole_call(self, mcp_client, thread):
        assert error_text(research_call(mcp_client, [A, "A;B"])).startswith("Invalid ticker:")
        assert rows() == []

    def test_an_empty_list_is_refused(self, mcp_client, thread):
        assert research_call(mcp_client, []).json()["result"]["isError"] is True
        assert rows() == []

    def test_a_registry_series_without_a_yahoo_listing_is_refused(self, mcp_client, thread):
        assert error_text(research_call(mcp_client, [A, "UK10YG"])) == (
            "UK10YG cannot be researched: it has no Yahoo Finance listing or is on the Ignored Tickers list."
        )
        assert rows() == []

    def test_an_ignored_ticker_is_refused(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("mcp_server.research.ignored_tickers_set", lambda: {A})
        assert "cannot be researched" in error_text(research_call(mcp_client, [A]))
        assert rows() == []

    def test_tickers_are_uppercased_and_deduplicated_in_order(self, mcp_client, thread):
        data = queued(mcp_client, ["zzrsb", A, f" {B} ", A.lower()])
        assert [t["ticker"] for t in data["tickers"]] == [B, A]
        assert sorted(r["ticker"] for r in rows()) == [A, B]


class TestQueuedReply:
    def test_the_reply_lists_each_ticker_queued_with_its_change_id_and_an_estimate(self, mcp_client, thread):
        data = queued(mcp_client, [A, B])
        assert data["state"] == "working" and data["run_id"]
        assert data["estimated_minutes"] == math.ceil(2 * research.SECONDS_PER_TICKER / 60)
        assert [(t["ticker"], t["status"], t["reason"], t["steps"]) for t in data["tickers"]] == [(A, "queued", None, []), (B, "queued", None, [])]
        assert {t["change_id"] for t in data["tickers"]} == {r["id"] for r in rows()}
        assert data["status_message"] == "0 of 2 tickers finished; waiting for the research thread."
        thread.refresh.assert_not_called()

    def test_each_queued_ticker_gets_one_executing_row_of_the_connection(self, mcp_client, thread):
        queued(mcp_client, [A, B])
        found = rows()
        assert [(r["kind"], r["ticker"], r["status"], r["credential_kind"], r["credential_id"]) for r in found] == [
            ("research_ticker", A, "executing", "key", keys.match(MCP_KEY)), ("research_ticker", B, "executing", "key", keys.match(MCP_KEY)),
        ]
        assert len(thread.pending) == 1

    def test_the_envelope_marks_nothing_missing(self, mcp_client, thread):
        data = tool_data(research_call(mcp_client, [A]))
        assert data["missing"] == [] and "run_id" in tool_units(mcp_client, "research_tickers") and "estimated_minutes" in tool_units(mcp_client, "research_tickers")


class TestWorker:
    def test_a_ticker_with_a_done_step_finishes_executed_with_its_steps(self, mcp_client, thread):
        run_id = queued(mcp_client, [A])["run_id"]
        thread.run()
        thread.refresh.assert_called_once_with(A)
        (row,) = rows()
        assert row["status"] == "executed" and row["executed_at"] and row["failure_reason"] is None
        assert json.loads(row["new_state"]) == {"steps": _DONE}
        assert research.get_run(run_id, caller.Caller("key", keys.match(MCP_KEY), "x")).items[0].status == "done"

    def test_the_uk_earnings_export_runs_before_the_refresh(self, mcp_client, thread, monkeypatch):
        order = []
        monkeypatch.setattr("data_sources.earnings.research_uk_earnings", lambda ticker: order.append(("earnings", ticker)))
        thread.refresh.side_effect = lambda ticker: order.append(("refresh", ticker)) or _DONE
        queued(mcp_client, [A])
        thread.run()
        assert order == [("earnings", A), ("refresh", A)]

    def test_a_failing_uk_earnings_export_does_not_stop_the_refresh(self, mcp_client, thread, monkeypatch):
        def fail(ticker):
            raise RuntimeError("boom")

        monkeypatch.setattr("data_sources.earnings.research_uk_earnings", fail)
        queued(mcp_client, [A])
        thread.run()
        assert [r["status"] for r in rows()] == ["executed"]

    @pytest.mark.parametrize("how", ["switch", "flag", "deleted key"])
    def test_switching_research_off_stops_the_queued_tickers(self, mcp_client, thread, settings, how):
        key_id = keys.match(MCP_KEY)

        def refresh(ticker):
            if how == "switch":
                settings["MCP_RESEARCH_ENABLED"] = False
            elif how == "flag":
                keys.set_research_allowed(key_id, False)
            else:
                keys.delete_key(key_id)
            return _DONE

        thread.refresh.side_effect = refresh
        run_id = queued(mcp_client, [A, B, C])["run_id"]
        thread.run()
        assert [c.args[0] for c in thread.refresh.call_args_list] == [A]
        assert [(r["ticker"], r["status"], r["failure_reason"]) for r in rows()] == [(A, "executed", None), (B, "failed", "not_allowed"), (C, "failed", "not_allowed")]
        data = research.run_data(research.get_run(run_id, caller.Caller("key", key_id, "x")))
        assert data["state"] == "completed" and by_ticker(data)[C]["reason"] == "research was switched off for this connection"

    def test_a_ticker_with_no_done_step_fails(self, mcp_client, thread):
        thread.refresh.return_value = _NOTHING
        queued(mcp_client, [A])
        thread.run()
        (row,) = rows()
        assert (row["status"], row["failure_reason"]) == ("failed", "nothing_refreshed")

    def test_an_exception_fails_that_ticker_only_and_the_next_still_runs(self, mcp_client, thread):
        thread.refresh.side_effect = [RuntimeError("boom"), _DONE]
        run_id = queued(mcp_client, [A, B])["run_id"]
        thread.run()
        found = {r["ticker"]: r for r in rows()}
        assert (found[A]["status"], found[A]["failure_reason"]) == ("failed", "error")
        assert found[B]["status"] == "executed"
        data = research.run_data(research.get_run(run_id, caller.Caller("key", keys.match(MCP_KEY), "x")))
        assert data["state"] == "completed" and data["estimated_minutes"] == 0
        assert [(t["ticker"], t["status"]) for t in data["tickers"]] == [(A, "failed"), (B, "done")]
        assert data["status_message"] == "Research finished: 1 done, 1 failed."

    def test_a_log_write_that_fails_strands_no_ticker(self, mcp_client, thread, monkeypatch):
        """A DB error while finishing one ticker's row does not leave the run working: the next ticker still runs and the run completes."""
        run_id = queued(mcp_client, [A, B])["run_id"]
        real_finish = log.finish
        calls = []

        def finish(change_id, status, **fields):
            calls.append(change_id)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            real_finish(change_id, status, **fields)

        monkeypatch.setattr("mcp_server.research.log.finish", finish)
        thread.run()
        data = research.run_data(research.get_run(run_id, caller.Caller("key", keys.match(MCP_KEY), "x")))
        assert data["state"] == "completed"
        assert [t["status"] for t in data["tickers"]] == ["done", "done"]
        assert {r["ticker"]: r["status"] for r in rows()}[B] == "executed"

    def test_tickers_run_in_order_one_at_a_time(self, mcp_client, thread):
        queued(mcp_client, [B, A, C])
        thread.run()
        assert [c.args[0] for c in thread.refresh.call_args_list] == [B, A, C]

    def test_a_restore_that_starts_while_queued_fails_the_ticker(self, mcp_client, thread, monkeypatch):
        queued(mcp_client, [A])
        monkeypatch.setattr("scheduling.scheduler_engine._restore_in_progress", True)
        thread.run()
        thread.refresh.assert_not_called()
        (row,) = rows()
        assert (row["status"], row["failure_reason"]) == ("failed", "restoring")


class TestSkips:
    def test_a_ticker_researched_recently_is_skipped_and_costs_no_row(self, mcp_client, thread):
        queued(mcp_client, [A])
        thread.run()
        data = queued(mcp_client, [A, B])
        found = by_ticker(data)
        assert found[A]["status"] == "skipped" and found[A]["reason"].startswith("researched at ") and found[A]["change_id"] is None
        assert found[B]["status"] == "queued"
        assert len(rows()) == 2

    def test_a_failed_or_old_research_is_run_again(self, mcp_client, thread, settings):
        thread.refresh.return_value = _NOTHING
        queued(mcp_client, [A])
        thread.run()
        thread.refresh.return_value = _DONE
        assert by_ticker(queued(mcp_client, [A]))[A]["status"] == "queued"
        thread.run()
        old = (datetime.now(timezone.utc) - timedelta(seconds=research.MCP_RESEARCH_REUSE_SECONDS + 60)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_connection()
        try:
            conn.execute("UPDATE mcp_write_log SET created_at = ?", (old,))
            conn.commit()
        finally:
            conn.close()
        assert by_ticker(queued(mcp_client, [A]))[A]["status"] == "queued"

    def test_a_ticker_already_in_flight_is_skipped_for_the_second_request(self, mcp_client, thread):
        queued(mcp_client, [A])
        second = by_ticker(queued(mcp_client, [A, B]))
        assert second[A] == {**second[A], "status": "skipped", "reason": "already being researched for another request", "change_id": None}
        assert second[B]["status"] == "queued"
        thread.run()
        assert [c.args[0] for c in thread.refresh.call_args_list] == [A, B]
        assert len(rows()) == 2

    def test_a_request_of_only_skipped_tickers_queues_no_work_and_ignores_the_new_ticker_caps(self, mcp_client, thread, settings):
        queued(mcp_client, [A])
        settings["MCP_RESEARCH_LIMITS"]["tickers_per_hour"] = 1
        pending = len(thread.pending)
        assert by_ticker(queued(mcp_client, [A]))[A]["status"] == "skipped"
        assert len(thread.pending) == pending

    def test_the_restore_refusal_writes_nothing(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.restore_in_progress", lambda: True)
        assert error_text(research_call(mcp_client, [A])) == writes.RESTORING
        assert rows() == [] and thread.pending == []

    def test_a_restore_that_starts_after_the_early_check_refuses_inside_the_claim(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.restore_in_progress", lambda: False)
        monkeypatch.setattr("scheduling.scheduler_engine._restore_in_progress", True)
        assert error_text(research_call(mcp_client, [A])) == writes.RESTORING
        assert rows() == [] and thread.pending == []

class TestCancelAndBinding:
    def _caller(self):
        return caller.Caller("key", keys.match(MCP_KEY), "x")

    def test_cancel_drops_queued_tickers_with_a_cancelled_reason(self, mcp_client, thread):
        run_id = queued(mcp_client, [A, B])["run_id"]
        research.cancel(research.get_run(run_id, self._caller()))
        assert sorted((r["ticker"], r["status"], r["failure_reason"]) for r in rows()) == [(A, "failed", "cancelled"), (B, "failed", "cancelled")]
        thread.run()
        thread.refresh.assert_not_called()
        run = research.get_run(run_id, self._caller())
        assert research.run_state(run) == "cancelled"
        assert research.status_message(run) == "Research finished: 2 cancelled."

    def test_a_cancelled_ticker_can_be_researched_again(self, mcp_client, thread):
        research.cancel(research.get_run(queued(mcp_client, [A])["run_id"], self._caller()))
        assert by_ticker(queued(mcp_client, [A]))[A]["status"] == "queued"

    def test_a_run_is_readable_only_by_the_connection_that_started_it(self, mcp_client, thread):
        run_id = queued(mcp_client, [A])["run_id"]
        assert research.get_run(run_id, self._caller()) is not None
        assert research.get_run(run_id, caller.Caller("key", OTHER_KEY, "x")) is None
        assert research.get_run(run_id, caller.Caller("grant", keys.match(MCP_KEY), "x")) is None
        assert research.get_run(run_id, None) is None
        assert research.get_run("nope", self._caller()) is None


class TestAccounting:
    def test_research_rows_do_not_count_towards_changes_per_day(self, mcp_client, thread):
        queued(mcp_client, [A, B])
        thread.run()
        day_start = writes._day_start(datetime.now(timezone.utc))
        assert [r["status"] for r in rows()] == ["executed", "executed"]
        assert log.counts("key", keys.match(MCP_KEY), day_start) == (0, 0)
        assert log.research_count(day_start) == 2
        assert log.research_count(day_start, ("key", OTHER_KEY)) == 0


class TestSnapshotResearchPart:
    @pytest.fixture(autouse=True)
    def _quote(self):
        with patch("data_sources.yahoo.yahoo_engine") as engine:
            engine.get_quote_snapshot.return_value = None
            yield engine

    def _research(self, client, ticker):
        return tool_data(call(client, "get_ticker_snapshot", {"ticker": ticker}))["data"]

    def test_a_ticker_unknown_to_the_dashboard_is_served_while_its_research_is_queued(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)
        queued(mcp_client, [A])
        body = self._research(mcp_client, A)
        assert body["coverage"] == "none" and body["ticker"] == A
        assert body["research"] == {"status": "queued", "researched_at": None, "steps": None}

    def test_the_research_part_moves_from_queued_to_done(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)
        queued(mcp_client, [A])
        thread.run()
        part = self._research(mcp_client, A)["research"]
        assert part["status"] == "done" and part["researched_at"] and part["steps"] == {"done": 1, "skipped": 1, "failed": 0}

    def test_a_failed_research_is_reported_failed_with_its_reason(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)
        thread.refresh.return_value = _NOTHING
        queued(mcp_client, [A])
        thread.run()
        part = self._research(mcp_client, A)["research"]
        assert (part["status"], part["reason"]) == ("failed", "nothing_refreshed")

    def test_an_interrupted_run_is_reported_interrupted(self, mcp_client, thread, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)
        queued(mcp_client, [A])
        research._runs.clear()
        assert research.ticker_research(A)["status"] == "interrupted"

    def test_a_ticker_never_researched_has_a_null_research_part(self, mcp_client, thread):
        assert research.ticker_research(B) is None
