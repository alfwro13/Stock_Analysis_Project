"""MCP write access: Watchlist changes and their undo, the credential gates, the caps and what a change leaves behind."""
import contextvars
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from constants import MCP_WRITE_LIMIT_DEFAULTS
from db import mcp_keys as db_mcp_keys, mcp_write_log
from db.account_store import get_holding_price_limits_for_ticker, get_watchlist_account, get_watchlist_tickers, upsert_holding_price_limit
from db.database import get_connection
from mcp_server import caller, events, keys, writes

from .helpers import MCP_KEY, call, error_text, tool_data
from .test_oauth_server import remote, sql, tokens  # noqa: F401  remote is a fixture

pytestmark = pytest.mark.restore_tables("watchlist_items", "holding_price_limits", "watchlist_target_changes", "mcp_api_keys")

TICKER = "ZZWRITE"
OTHER = "ZZWRITEB"
META = {"company_name": "Zz Write Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}


class Clock:
    def __init__(self):
        self.moment = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.moment

    def advance(self, **delta):
        self.moment += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(writes, "_now", fake)
    return fake


@pytest.fixture
def fetches(monkeypatch):
    """The data fetches a Watchlist add queues, run inline against mocks, and the Yahoo metadata lookup answered offline."""
    ran = []
    monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lambda ticker: dict(META))
    monkeypatch.setattr("mcp_server.writes.request_cache_refresh", lambda key, refresh: ran.append(key) or refresh())
    with patch("universe.profile_engine.update_single_profile"), patch("data_engine.fetch_and_save_single_ticker"), patch("data_engine.score_forensics_in_background"), patch("quant.quant_signals.QuantEngine"):
        yield ran


@pytest.fixture
def limits(monkeypatch):
    """The live MCP_WRITE_LIMITS dict the patched config serves; a test edits it between calls like the Settings route edits config.json."""
    values = dict(MCP_WRITE_LIMIT_DEFAULTS)
    monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": values})
    return values


@pytest.fixture
def writes_on(monkeypatch, fetches, limits):
    db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)


@pytest.fixture(autouse=True)
def _clean_watchlist():
    yield
    watchlist = get_watchlist_account()
    for ticker in (TICKER, OTHER):
        from db.account_store import remove_watchlist_ticker
        remove_watchlist_ticker(watchlist["id"], ticker)


def change(client, action, ticker=TICKER):
    return tool_data(call(client, "change_watchlist", {"action": action, "ticker": ticker}))["data"]


def undo(client, change_id):
    return tool_data(call(client, "undo_change", {"change_id": change_id}))["data"]


def refusal(client, name, arguments):
    return error_text(call(client, name, arguments))


def log_rows(*where):
    return sql_rows("SELECT * FROM mcp_write_log " + (f"WHERE {where[0]} " if where else "") + "ORDER BY created_at, id", *where[1:])


def sql_rows(query, *args):
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(query, args)]
    finally:
        conn.close()


class TestGates:
    def test_changes_are_off_by_default_everywhere(self, mcp_client, fetches):
        for name, arguments in (("change_watchlist", {"action": "add", "ticker": TICKER}), ("undo_change", {"change_id": "ABCDEFGHJK"})):
            assert refusal(mcp_client, name, arguments) == writes.NOT_ENABLED
        assert log_rows() == [] and TICKER not in get_watchlist_tickers()

    def test_the_global_switch_alone_is_not_enough(self, mcp_client, monkeypatch, fetches):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.NOT_ENABLED
        assert TICKER not in get_watchlist_tickers()

    def test_the_key_flag_alone_is_not_enough(self, mcp_client, monkeypatch, fetches):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": False, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.NOT_ENABLED
        assert TICKER not in get_watchlist_tickers()

    def test_both_on_lets_a_change_through(self, mcp_client, writes_on):
        assert change(mcp_client, "add")["kind"] == "watchlist_add"
        assert TICKER in get_watchlist_tickers()

    def test_turning_the_key_flag_off_stops_the_next_change_and_the_undo(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        assert refusal(mcp_client, "change_watchlist", {"action": "remove", "ticker": TICKER}) == writes.NOT_ENABLED
        assert refusal(mcp_client, "undo_change", {"change_id": made["change_id"]}) == writes.NOT_ENABLED
        assert TICKER in get_watchlist_tickers()

    def test_a_call_with_no_credential_in_context_cannot_write(self, writes_on):
        assert caller.current.get() is None
        with pytest.raises(Exception, match=writes.NOT_ENABLED):
            writes.change_watchlist("add", TICKER)
        assert TICKER not in get_watchlist_tickers()


class TestRetiredFlow:
    def test_the_proposal_and_confirm_tools_are_gone(self, mcp_client, writes_on):
        for name in ("propose_watchlist_change", "propose_target_change", "propose_undo", "confirm_change"):
            response = call(mcp_client, name, {})
            body = response.json()
            assert "error" in body or body["result"]["isError"] is True
        assert log_rows() == []


class TestChange:
    def test_a_change_is_made_at_once_and_logged_executed(self, mcp_client, writes_on, fetches, remote_notifications):
        result = change(mcp_client, "add")
        assert result["status"] == "executed" and result["kind"] == "watchlist_add" and result["undo"] == writes.UNDO_HINT
        assert result["summary"] == f"Add {TICKER} to the Watchlist."
        assert result["previous"] == {"watched": False} and result["new"] == {"watched": True, "targets": None}
        assert len(result["change_id"]) == 10 and result["change_id"].isalnum()
        assert TICKER in get_watchlist_tickers()
        [row] = log_rows()
        assert row["id"] == result["change_id"] and row["status"] == "executed" and row["executed_at"] and row["credential_kind"] == "key"
        assert json.loads(row["expected"]) == {"watched": False} and json.loads(row["proposed"]) == {"watched": True}
        assert json.loads(row["previous_state"]) == {"watched": False}
        assert len(fetches) == 4 and all(key[0] == "mcp-watchlist-add" and key[-1] == TICKER for key in fetches)

    def test_no_proposal_fields_are_returned(self, mcp_client, writes_on):
        assert not {"proposal_id", "expires_at", "current", "proposed", "instruction"} & set(change(mcp_client, "add"))

    def test_the_ticker_is_upper_cased_and_the_summary_names_only_validated_text(self, mcp_client, writes_on):
        assert change(mcp_client, "add", TICKER.lower())["summary"] == f"Add {TICKER} to the Watchlist."
        assert TICKER in get_watchlist_tickers()

    @pytest.mark.parametrize("ticker", ["", "../etc", "a b", "PENSION-1", "TBILL-4", "0a1b2c3d-1111-2222-3333-444455556666", "X" * 80])
    def test_a_ticker_that_cannot_be_stored_is_refused_without_echo(self, mcp_client, writes_on, ticker):
        text = refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": ticker})
        assert text.startswith("Invalid ticker") or "at most" in text or "too long" in text.lower()
        assert ticker.strip() == "" or ticker not in text
        assert log_rows() == []

    def test_adding_a_watched_ticker_and_removing_an_unwatched_one_are_refused_before_anything_is_written(self, mcp_client, writes_on, remote_notifications):
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.ALREADY_WATCHED
        assert refusal(mcp_client, "change_watchlist", {"action": "remove", "ticker": OTHER}) == writes.NOT_WATCHED
        assert len(log_rows()) == 1 and len(remote_notifications) == 1

    def test_a_retried_identical_add_is_refused_as_already_watched(self, mcp_client, writes_on):
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.ALREADY_WATCHED
        assert get_watchlist_tickers().count(TICKER) == 1 and len(log_rows()) == 1

    def test_the_audit_log_names_the_tool_and_never_the_ticker(self, mcp_client, writes_on):
        change(mcp_client, "add")
        rows = sql_rows("SELECT * FROM mcp_audit_log WHERE mcp_name = 'change_watchlist'")
        assert len(rows) == 1
        assert TICKER not in json.dumps(rows)
        assert rows[0]["mcp_method"] == "tools/call" and rows[0]["status"] == 200

    def test_one_notification_per_executed_change(self, mcp_client, writes_on, remote_notifications):
        change(mcp_client, "add")
        [sent] = remote_notifications
        assert sent["source"] == "mcp_write_alert" and sent["type"] == "MCP Write Access"
        assert sent["text"].startswith("key #") and f"added {TICKER} to the Watchlist." in sent["text"]
        assert sent["nextcloud_text"] == "MCP Write Access: " + sent["text"]

    def test_the_notification_names_the_connection_by_its_current_key_name(self, mcp_client, writes_on, remote_notifications):
        key_id = db_mcp_keys.list_keys()[0]["id"]
        assert db_mcp_keys.rename_key(key_id, "Desk laptop")
        change(mcp_client, "add")
        [sent] = remote_notifications
        assert sent["text"].startswith(f"key #{key_id} (Desk laptop) ") and "Claude" not in sent["text"]

    def test_a_restore_in_progress_refuses_and_writes_nothing(self, mcp_client, writes_on, remote_notifications):
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.RESTORING
        assert log_rows() == [] and TICKER not in get_watchlist_tickers() and remote_notifications == []
        assert change(mcp_client, "add")["status"] == "executed"

    def test_a_restore_that_starts_after_the_early_check_refuses_inside_the_lock_and_writes_nothing(self, mcp_client, writes_on, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.restore_in_progress", lambda: False)
        monkeypatch.setattr("scheduling.scheduler_engine._restore_in_progress", True)
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.RESTORING
        assert log_rows() == [] and TICKER not in get_watchlist_tickers()

    def test_the_metadata_lookup_runs_outside_the_write_lock(self, mcp_client, writes_on, monkeypatch):
        held = []

        def lookup(ticker):
            held.append(writes._write_lock.locked())
            return dict(META)

        monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lookup)
        change(mcp_client, "add")
        removed = change(mcp_client, "remove")
        undo(mcp_client, removed["change_id"])
        assert held == [False, False]

    def test_a_failing_data_queue_after_the_add_still_reports_it_executed(self, mcp_client, writes_on, caplog):
        with patch("mcp_server.writes.queue_ticker_data", side_effect=RuntimeError("secret detail")):
            result = change(mcp_client, "add")
        assert result["status"] == "executed" and TICKER in get_watchlist_tickers()
        assert log_rows("id = ?", result["change_id"])[0]["status"] == "executed"
        assert "secret detail" not in caplog.text and "RuntimeError" in caplog.text

    def test_a_failed_write_is_logged_not_notified_and_leaves_no_partial_state(self, mcp_client, writes_on, remote_notifications):
        with patch("mcp_server.writes.add_watchlist_ticker", return_value=None):
            assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.FAILED
        assert [r["status"] for r in log_rows()] == ["failed"] and log_rows()[0]["failure_reason"] == "write_failed"
        assert TICKER not in get_watchlist_tickers() and remote_notifications == []

    def test_an_exception_text_never_reaches_the_client(self, mcp_client, writes_on):
        with patch("mcp_server.writes.add_watchlist_ticker", side_effect=RuntimeError("secret-path /etc/shadow")):
            text = refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER})
        assert text == writes.FAILED and "shadow" not in text

    def test_a_failed_write_logs_only_the_exception_type(self, mcp_client, writes_on, caplog):
        with patch("mcp_server.writes.add_watchlist_ticker", side_effect=RuntimeError("secret-path /etc/shadow")):
            refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER})
        assert "RuntimeError" in caplog.text and "shadow" not in caplog.text

    def test_the_state_changing_under_the_lock_refuses_and_marks_the_row(self, mcp_client, writes_on, remote_notifications):
        real = writes._state
        calls = []

        def racing_state(ticker):
            calls.append(ticker)
            return real(ticker) if len(calls) == 1 else {"watched": True, "targets": None}

        with patch("mcp_server.writes._state", racing_state):
            assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes.CHANGED
        assert log_rows()[0]["status"] == "refused" and log_rows()[0]["failure_reason"] == "state_changed"
        assert TICKER not in get_watchlist_tickers() and remote_notifications == []

    def test_two_changes_at_once_execute_once(self, writes_on, fetches, remote_notifications):
        who = caller.Caller("key", keys.match(MCP_KEY), "127.0.0.1")

        def run():
            caller.current.set(who)
            try:
                return writes.change_watchlist("add", TICKER)["status"]
            except Exception as e:
                return str(e)

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: contextvars.copy_context().run(run), range(6)))
        assert outcomes.count("executed") == 1
        assert all(o in ("executed", writes.ALREADY_WATCHED, writes.CHANGED) for o in outcomes)
        assert get_watchlist_tickers().count(TICKER) == 1 and len(remote_notifications) == 1
        assert [r["status"] for r in log_rows() if r["status"] == "executed"] == ["executed"]

    def test_every_execution_runs_under_the_write_lock(self, mcp_client, writes_on, monkeypatch):
        held = []
        real = writes._execute

        def watching(row, meta):
            held.append(writes._write_lock.locked())
            return real(row, meta)

        monkeypatch.setattr(writes, "_execute", watching)
        made = change(mcp_client, "add")
        undo(mcp_client, made["change_id"])
        assert held == [True, True]

    def test_the_daily_caps_are_counted_under_the_write_lock(self, mcp_client, writes_on, monkeypatch):
        """Two calls of one connection racing past the cap check would both execute; the binding count happens inside the lock (an add also pre-checks before its Yahoo lookup)."""
        held = []
        real = writes._check_caps

        def watching(*args):
            held.append(writes._write_lock.locked())
            return real(*args)

        monkeypatch.setattr(writes, "_check_caps", watching)
        change(mcp_client, "add")
        assert held == [False, True]
        change(mcp_client, "remove")
        assert held == [False, True, True]

    def test_a_failed_notification_still_reports_the_change_as_made(self, mcp_client, writes_on, monkeypatch, remote_notifications):
        def broken(*args):
            raise RuntimeError("price cache unreadable")

        monkeypatch.setattr(writes, "_event", broken)
        result = change(mcp_client, "add")
        assert result["status"] == "executed" and TICKER in get_watchlist_tickers()
        assert log_rows("id = ?", result["change_id"])[0]["status"] == "executed" and remote_notifications == []

    def test_a_failed_notification_logs_only_the_exception_type(self, mcp_client, writes_on, monkeypatch, caplog):
        def broken(*args):
            raise RuntimeError("price cache unreadable")

        monkeypatch.setattr(writes, "_event", broken)
        change(mcp_client, "add")
        assert "RuntimeError" in caplog.text and "price cache unreadable" not in caplog.text


class TestRemoveAndUndo:
    def test_a_remove_names_the_position_target_that_goes_with_it(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        result = change(mcp_client, "remove")
        assert result["summary"] == f"Remove {TICKER} from the Watchlist. Its Position Target (low 9.5, high 12) is deleted with it."
        assert result["previous"]["targets"] == {"low_limit": 9.5, "high_limit": 12.0}

    def test_a_remove_deletes_the_ticker_and_its_target_and_records_both(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        result = change(mcp_client, "remove")
        assert result["status"] == "executed" and result["new"] == {"watched": False}
        assert TICKER not in get_watchlist_tickers() and get_holding_price_limits_for_ticker(TICKER) == {}

    def test_undoing_an_add_removes_the_ticker_and_marks_the_change(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        result = undo(mcp_client, made["change_id"])
        assert result["status"] == "executed" and result["kind"] == "undo_watchlist_add" and "remove" in result["summary"]
        assert result["change_id"] != made["change_id"]
        assert TICKER not in get_watchlist_tickers()
        assert log_rows("id = ?", made["change_id"])[0]["status"] == "undone"
        assert log_rows("id = ?", result["change_id"])[0]["undo_of"] == made["change_id"]

    def test_undoing_a_remove_adds_the_ticker_back_with_its_target(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        removed = change(mcp_client, "remove")
        result = undo(mcp_client, removed["change_id"])
        assert "Position Target is restored" in result["summary"]
        assert TICKER in get_watchlist_tickers()
        assert get_holding_price_limits_for_ticker(TICKER)[wl] == {"low_limit": 9.5, "high_limit": 12.0}

    def test_a_failing_target_restore_fails_the_undo_and_changes_nothing(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        removed = change(mcp_client, "remove")
        with patch("db.account_store._upsert_holding_price_limit", side_effect=RuntimeError("boom")):
            assert refusal(mcp_client, "undo_change", {"change_id": removed["change_id"]}) == writes.FAILED
        assert TICKER not in get_watchlist_tickers() and get_holding_price_limits_for_ticker(TICKER) == {}
        assert [r["status"] for r in log_rows("undo_of = ?", removed["change_id"])] == ["failed"]
        assert log_rows("id = ?", removed["change_id"])[0]["status"] == "executed"

    def test_two_undos_of_one_change_at_once_execute_once(self, writes_on, fetches, monkeypatch):
        who = caller.Caller("key", keys.match(MCP_KEY), "127.0.0.1")

        def add():
            caller.current.set(who)
            return writes.change_watchlist("add", TICKER)

        made = contextvars.copy_context().run(add)
        planned = []
        both_planned = threading.Event()
        real = writes._undo_plan

        def planning(row):
            plan = real(row)
            planned.append(1)
            if len(planned) == 2:
                both_planned.set()
            return plan

        monkeypatch.setattr(writes, "_undo_plan", planning)

        def run():
            caller.current.set(who)
            try:
                return writes.undo_change(made["change_id"])["status"]
            except Exception as e:
                return str(e)

        with ThreadPoolExecutor(max_workers=2) as pool:
            with writes._write_lock:
                futures = [pool.submit(contextvars.copy_context().run, run) for _ in range(2)]
                assert both_planned.wait(10)
            outcomes = [f.result(timeout=10) for f in futures]
        assert sorted(outcomes) == sorted(["executed", writes.NOT_UNDOABLE])
        undo_rows = log_rows("undo_of = ?", made["change_id"])
        assert [r["status"] for r in undo_rows] == ["executed"]
        assert [r for r in log_rows() if r["status"] == "refused"] == []
        assert TICKER not in get_watchlist_tickers()

    def test_a_change_can_be_undone_once(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        undo(mcp_client, made["change_id"])
        assert refusal(mcp_client, "undo_change", {"change_id": made["change_id"]}) == writes.NOT_UNDOABLE

    def test_an_undo_is_not_itself_undoable(self, mcp_client, writes_on):
        result = undo(mcp_client, change(mcp_client, "add")["change_id"])
        assert refusal(mcp_client, "undo_change", {"change_id": result["change_id"]}) == writes.NOT_UNDOABLE

    def test_an_undo_is_refused_when_the_data_changed_since(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        made = change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5)
        assert refusal(mcp_client, "undo_change", {"change_id": made["change_id"]}) == writes.UNDO_STALE
        assert TICKER in get_watchlist_tickers()
        assert log_rows("id = ?", made["change_id"])[0]["status"] == "executed"

    def test_an_unknown_or_failed_change_cannot_be_undone(self, mcp_client, writes_on):
        with patch("mcp_server.writes.add_watchlist_ticker", return_value=None):
            refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER})
        failed = log_rows()[0]["id"]
        assert refusal(mcp_client, "undo_change", {"change_id": failed}) == writes.NOT_UNDOABLE
        assert refusal(mcp_client, "undo_change", {"change_id": "ABCDEFGHJK"}) == writes.NOT_UNDOABLE

    def test_the_change_id_is_not_case_sensitive(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        assert undo(mcp_client, made["change_id"].lower())["status"] == "executed"

    def test_another_credential_cannot_undo(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        other = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(other["id"], True)
        assert error_text(call(mcp_client, "undo_change", {"change_id": made["change_id"]}, key=other["key"])) == writes.NOT_UNDOABLE
        assert TICKER in get_watchlist_tickers()


class TestCaps:
    def test_changes_per_day_and_the_next_day_starts_fresh(self, mcp_client, writes_on, limits, clock, remote_notifications):
        limits["changes_per_day"] = 1
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["changes_per_day"]
        assert OTHER not in get_watchlist_tickers()
        assert [r["status"] for r in log_rows()].count("refused") == 1
        assert any("Changes from key #" in n["text"] for n in remote_notifications)
        clock.advance(days=1)
        assert change(mcp_client, "add", OTHER)["status"] == "executed"

    def test_a_refusal_row_is_written_once_per_window_so_a_loop_cannot_flood_the_table(self, mcp_client, writes_on, limits):
        limits["changes_per_day"] = 1
        change(mcp_client, "add", "ZZCAPA")
        for _ in range(5):
            refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": "ZZCAPB"})
        assert [r["status"] for r in log_rows()].count("refused") == 1

    def test_refused_and_failed_rows_do_not_count_toward_the_cap(self, mcp_client, writes_on, limits):
        limits["changes_per_day"] = 2
        with patch("mcp_server.writes.add_watchlist_ticker", return_value=None):
            refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER})
        assert change(mcp_client, "add")["status"] == "executed"
        assert change(mcp_client, "add", OTHER)["status"] == "executed"

    def test_adds_per_day_do_not_limit_removes(self, mcp_client, writes_on, limits):
        limits["adds_per_day"] = 1
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["adds_per_day"]
        assert change(mcp_client, "remove")["status"] == "executed"

    def test_an_add_refused_for_a_cap_makes_no_metadata_lookup(self, mcp_client, writes_on, limits, monkeypatch):
        change(mcp_client, "add")
        limits["adds_per_day"] = 1
        looked_up = []
        monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lambda t: looked_up.append(t) or {})
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["adds_per_day"]
        assert looked_up == []

    def test_an_undo_that_re_adds_counts_as_an_add(self, mcp_client, writes_on, limits):
        change(mcp_client, "add")
        removed = change(mcp_client, "remove")
        limits["adds_per_day"] = 1
        assert refusal(mcp_client, "undo_change", {"change_id": removed["change_id"]}) == writes._CAP_TEXT["adds_per_day"]
        assert TICKER not in get_watchlist_tickers()

    def test_an_undo_of_a_change_made_today_is_not_held_to_the_daily_change_cap(self, mcp_client, writes_on, limits, clock):
        limits["changes_per_day"] = 1
        made = change(mcp_client, "add")
        assert undo(mcp_client, made["change_id"])["status"] == "executed"
        assert TICKER not in get_watchlist_tickers()
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["changes_per_day"]

    def test_an_undo_of_a_change_made_on_an_earlier_day_is_held_to_the_daily_change_cap(self, mcp_client, writes_on, limits, clock):
        limits["changes_per_day"] = 1
        made = change(mcp_client, "add")
        clock.advance(days=1)
        change(mcp_client, "add", OTHER)
        assert refusal(mcp_client, "undo_change", {"change_id": made["change_id"]}) == writes._CAP_TEXT["changes_per_day"]
        assert TICKER in get_watchlist_tickers()

    def test_the_counts_are_changes_and_adds_since_the_day_start(self, mcp_client, writes_on):
        change(mcp_client, "add")
        change(mcp_client, "remove")
        assert mcp_write_log.counts("key", keys.match(MCP_KEY), "2000-01-01 00:00:00") == (2, 1)
        assert mcp_write_log.counts("key", keys.match(MCP_KEY), "2999-01-01 00:00:00") == (0, 0)
        assert mcp_write_log.counts("key", keys.match(MCP_KEY) + 1, "2000-01-01 00:00:00") == (0, 0)

    def test_the_settings_undo_is_not_held_to_the_caps(self, mcp_client, writes_on, limits):
        limits["changes_per_day"] = 1
        made = change(mcp_client, "add")
        assert writes.undo_from_dashboard(made["change_id"])["change_id"]
        assert TICKER not in get_watchlist_tickers()


class TestLimitsAreLive:
    def test_changes_per_day_follows_the_config_without_a_restart(self, mcp_client, writes_on, limits):
        limits["changes_per_day"] = 1
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["changes_per_day"]
        limits["changes_per_day"] = 2
        assert change(mcp_client, "add", OTHER)["status"] == "executed"
        limits["changes_per_day"] = 1
        assert refusal(mcp_client, "change_watchlist", {"action": "remove", "ticker": TICKER}) == writes._CAP_TEXT["changes_per_day"]

    def test_adds_per_day_follows_the_config_without_a_restart(self, mcp_client, writes_on, limits):
        limits["adds_per_day"] = 1
        change(mcp_client, "add")
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["adds_per_day"]
        limits["adds_per_day"] = 2
        assert change(mcp_client, "add", OTHER)["status"] == "executed"
        limits["adds_per_day"] = 1
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": "ZZCAPC"}) == writes._CAP_TEXT["adds_per_day"]

    def test_zero_adds_per_day_refuses_adds_but_allows_removes(self, mcp_client, writes_on, limits):
        change(mcp_client, "add")
        limits["adds_per_day"] = 0
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": OTHER}) == writes._CAP_TEXT["adds_per_day"]
        assert change(mcp_client, "remove")["status"] == "executed"

    def test_zero_changes_per_day_blocks_every_change(self, mcp_client, writes_on, limits):
        limits["changes_per_day"] = 0
        assert refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER}) == writes._CAP_TEXT["changes_per_day"]
        assert TICKER not in get_watchlist_tickers()


class TestRemoteGrant:
    def _allow_grants(self):
        conn = get_connection()
        try:
            conn.execute("UPDATE mcp_oauth_grants SET write_allowed = 1")
            conn.commit()
        finally:
            conn.close()

    def test_a_grant_without_the_flag_is_refused_and_with_it_may_write(self, remote, monkeypatch, fetches):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        access = tokens(remote)["access_token"]
        arguments = {"action": "add", "ticker": TICKER}
        assert error_text(call(remote.http, "change_watchlist", arguments, key=access)) == writes.NOT_ENABLED
        grant_id = sql("SELECT id FROM mcp_oauth_grants")[0]["id"]
        assert sql("SELECT write_allowed FROM mcp_oauth_grants")[0]["write_allowed"] == 0
        assert TICKER not in get_watchlist_tickers()
        self._allow_grants()
        result = tool_data(call(remote.http, "change_watchlist", arguments, key=access))["data"]
        assert result["status"] == "executed"
        assert sql("SELECT credential_kind, credential_id FROM mcp_write_log") == [{"credential_kind": "oauth", "credential_id": grant_id}]
        assert TICKER in get_watchlist_tickers()

    def test_a_named_key_cannot_undo_a_grants_change(self, remote, mcp_client, monkeypatch, fetches):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        access = tokens(remote)["access_token"]
        self._allow_grants()
        result = tool_data(call(remote.http, "change_watchlist", {"action": "add", "ticker": TICKER}, key=access))["data"]
        lan = {"Host": "127.0.0.1"}
        assert error_text(call(mcp_client, "undo_change", {"change_id": result["change_id"]}, headers=lan)) == writes.NOT_UNDOABLE
        assert TICKER in get_watchlist_tickers()

    def test_a_revoked_grant_can_no_longer_change_anything(self, remote, monkeypatch, fetches):
        from mcp_server import oauth
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        access = tokens(remote)["access_token"]
        grant_id = sql("SELECT id FROM mcp_oauth_grants")[0]["id"]
        self._allow_grants()
        assert oauth.revoke_grant(grant_id)
        response = call(remote.http, "change_watchlist", {"action": "add", "ticker": TICKER}, key=access)
        assert response.status_code == 401
        assert TICKER not in get_watchlist_tickers()


class TestRegistryAndRetention:
    def test_the_notification_source_has_its_canonical_label_and_is_served_to_clients(self):
        from notifications import notification_engine as ne
        meta = ne.NOTIFICATION_SOURCES["mcp_write_alert"]
        assert meta["label"] == "MCP Write Access" and meta["job_id"] == "mcp_server_source"
        assert meta["alert_type"] == "MCP Write Access" and "MCP Write Access" in ne.ALERT_MESSAGE_TYPES

    def test_the_global_switch_is_off_by_default_and_not_in_the_settings_schema(self):
        import config
        from api.routes_system import SettingsConfig
        assert config.DEFAULT_CONFIG["MCP_WRITES_ENABLED"] is False
        assert "MCP_WRITES_ENABLED" not in SettingsConfig.model_fields
        assert "MCP_WRITE_LIMITS" not in SettingsConfig.model_fields

    def test_old_rows_are_pruned_and_new_ones_kept(self, mcp_client, writes_on):
        change(mcp_client, "add")
        mcp_write_log.insert({
            "id": "OLDROW0001", "kind": "watchlist_add", "credential_kind": "key", "credential_id": 1, "ticker": TICKER,
            "expected": "{}", "proposed": "{}", "summary": "old", "status": "executed", "created_at": "2020-01-01 00:00:00", "expires_at": "2020-01-01 00:10:00",
        })
        assert mcp_write_log.prune_older_than("2026-01-01 00:00:00") == 1
        assert len(log_rows()) == 1


class TestChangeLog:
    def _log(self):
        return [(r["kind"], r["old_low"], r["old_high"], r["new_low"], r["new_high"], r["source"], r["reason"]) for r in sql_rows("SELECT * FROM watchlist_target_changes WHERE ticker = ? ORDER BY id", TICKER)]

    def test_add_remove_and_their_undos_are_logged_as_mcp(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        assert self._log() == [("watchlist_add", None, None, None, None, "mcp", None)]
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        removed = change(mcp_client, "remove")
        undo(mcp_client, removed["change_id"])
        log = self._log()
        assert log[2:] == [
            ("watchlist_remove", None, None, None, None, "mcp", None),
            ("target_clear", 9.5, 12.0, None, None, "mcp", "the ticker left the Watchlist"),
            ("watchlist_add", None, None, None, None, "mcp", None),
            ("target_set", None, None, 9.5, 12.0, "mcp", None),
        ]

    def test_undoing_an_add_is_logged_as_an_mcp_removal(self, mcp_client, writes_on):
        added = change(mcp_client, "add")
        undo(mcp_client, added["change_id"])
        assert [(k, src) for k, *_, src, _ in self._log()] == [("watchlist_add", "mcp"), ("watchlist_remove", "mcp")]


class TestGroupedNotifications:
    def test_back_to_back_changes_are_sent_as_one_readable_message(self, mcp_client, writes_on, held_changes, remote_notifications, monkeypatch):
        monkeypatch.setattr(writes, "_last_price", lambda ticker: (None, "USD"))
        for ticker in (TICKER, OTHER):
            change(mcp_client, "add", ticker)
        for ticker, low in ((TICKER, 90.0), (OTHER, 45.0)):
            tool_data(call(mcp_client, "change_position_target", {"account": "watchlist", "ticker": ticker, "low_limit": low}))
        assert remote_notifications == [] and len(held_changes) == 1 and held_changes[0][0] == pytest.approx(60)
        events.flush_changes()
        [sent] = remote_notifications
        lines = sent["text"].split("\n")
        assert lines[0].startswith("key #") and lines[0].endswith(" made 4 changes:")
        assert lines[1] == f"Added to the Watchlist: {TICKER}, {OTHER}"
        assert lines[2] == "Position Targets changed:"
        assert lines[3].startswith(f"• {TICKER} in the Watchlist: low unset -> ") and lines[4].startswith(f"• {OTHER} in the Watchlist: low unset -> ")
        assert sent["nextcloud_text"] == "MCP Write Access: " + sent["text"]

    def test_each_actor_gets_its_own_message(self, held_changes, remote_notifications):
        events.change_made("key #1 (Test key)", events.Change(f"added {TICKER} to the Watchlist.", "Added to the Watchlist", TICKER))
        events.change_made("You (Settings)", events.Change(f"undid the Watchlist addition of {OTHER}.", "Watchlist additions undone", OTHER))
        events.change_made("key #1 (Test key)", events.Change(f"added {OTHER} to the Watchlist.", "Added to the Watchlist", OTHER))
        events.flush_changes()
        assert sorted(sent["text"] for sent in remote_notifications) == [
            f"You (Settings) undid the Watchlist addition of {OTHER}.",
            f"key #1 (Test key) made 2 changes:\nAdded to the Watchlist: {TICKER}, {OTHER}",
        ]

    def test_a_removal_that_deletes_a_target_names_it_in_the_group(self):
        change = writes._event({"ticker": TICKER, "kind": "watchlist_remove"}, {"targets": {"low_limit": 90.0, "high_limit": None}}, {"watched": False})
        assert change.sentence == f"removed {TICKER} from the Watchlist. Its Position Target (low 90) is deleted with it."
        text = events.changes_text("key #1 (Test key)", [change, events.Change("", "Removed from the Watchlist", OTHER)])
        assert text == f"key #1 (Test key) made 2 changes:\nRemoved from the Watchlist:\n• {TICKER} (Position Target low 90 deleted)\n• {OTHER}"


class TestNotificationWindow:
    @pytest.fixture
    def now(self, monkeypatch, held_changes):
        moment = [1000.0]
        monkeypatch.setattr(events.time, "monotonic", lambda: moment[0])
        return moment

    def _change(self, ticker):
        events.change_made("key #1 (Test key)", events.Change(f"added {ticker} to the Watchlist.", "Added to the Watchlist", ticker))

    def test_the_message_waits_for_a_quiet_minute(self, now, held_changes, remote_notifications):
        self._change(TICKER)
        now[0] += 30
        self._change(OTHER)
        now[0] += 30
        events._flush_due("key #1 (Test key)")
        assert remote_notifications == [] and held_changes[-1] == (pytest.approx(30), "key #1 (Test key)")
        now[0] += 30
        events._flush_due("key #1 (Test key)")
        [sent] = remote_notifications
        assert sent["text"].endswith(f"Added to the Watchlist: {TICKER}, {OTHER}")

    def test_a_steady_stream_is_never_held_past_five_minutes(self, now, remote_notifications):
        self._change(TICKER)
        for _ in range(6):
            now[0] += 50
            self._change(OTHER)
        events._flush_due("key #1 (Test key)")
        [sent] = remote_notifications
        assert "made 7 changes" in sent["text"]
        assert events._changes == {}


class TestUnknownTicker:
    def no_listing(self, monkeypatch):
        monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lambda ticker: {"company_name": None, "currency": None, "quote_type": None, "exchange": None})

    def test_an_add_with_no_listing_and_no_stored_data_is_refused_and_leaves_no_row(self, mcp_client, writes_on, monkeypatch):
        self.no_listing(monkeypatch)
        text = refusal(mcp_client, "change_watchlist", {"action": "add", "ticker": TICKER})
        assert text == writes.UNKNOWN_TICKER and "find_ticker" in text
        assert TICKER not in get_watchlist_tickers() and log_rows() == []

    def test_a_ticker_the_dashboard_knows_is_added_while_yahoo_is_silent(self, mcp_client, writes_on, monkeypatch):
        self.no_listing(monkeypatch)
        monkeypatch.setattr(writes, "local_ticker_scopes", lambda tickers: {tickers[0]: "Universe"})
        assert change(mcp_client, "add")["status"] == "executed"

    def test_a_ticker_excluded_from_yahoo_is_added_without_a_listing(self, mcp_client, writes_on, monkeypatch):
        self.no_listing(monkeypatch)
        monkeypatch.setattr(writes, "is_excluded_from_yahoo_fetch", lambda ticker: ticker == TICKER)
        assert change(mcp_client, "add")["status"] == "executed"

    def test_an_undone_removal_is_restored_while_yahoo_is_silent(self, mcp_client, writes_on, monkeypatch):
        change(mcp_client, "add")
        removed = change(mcp_client, "remove")
        self.no_listing(monkeypatch)
        assert undo(mcp_client, removed["change_id"])["status"] == "executed"
        assert TICKER in get_watchlist_tickers()


class TestUndoAnswers:
    def test_only_a_change_that_can_be_undone_carries_the_undo_hint(self, mcp_client, writes_on):
        made = change(mcp_client, "add")
        assert made["undo"] == writes.UNDO_HINT
        assert "undo" not in undo(mcp_client, made["change_id"])

    def test_an_unknown_id_is_not_undoable_when_only_dip_radar_is_allowed(self, mcp_client, writes_on, monkeypatch):
        made = change(mcp_client, "add")
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": False, "MCP_DIP_RADAR_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        assert refusal(mcp_client, "undo_change", {"change_id": "ABCDEFGHJK"}) == writes.NOT_UNDOABLE
        assert refusal(mcp_client, "undo_change", {"change_id": made["change_id"]}) == writes.NOT_ENABLED

    def test_an_undone_removal_restores_the_reset_when_reached_flags(self, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change(mcp_client, "add")
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=20.0, low_reset_on_reach=0)
        undo(mcp_client, change(mcp_client, "remove")["change_id"])
        assert get_holding_price_limits_for_ticker(TICKER, with_reset=True)[wl] == {
            "low_limit": 9.5, "high_limit": 20.0, "low_reset_on_reach": False, "high_reset_on_reach": True,
        }


class TestLogRowNotFinished:
    def test_a_made_change_is_reported_made_without_the_undo_hint(self, mcp_client, writes_on, monkeypatch):
        def fail(*args, **kwargs):
            raise RuntimeError("log write failed")

        monkeypatch.setattr(mcp_write_log, "finish", fail)
        result = change(mcp_client, "add")
        assert result["status"] == "executed" and "undo" not in result
        assert TICKER in get_watchlist_tickers()

    def test_a_locked_database_queues_the_log_row_for_later(self, mcp_client, writes_on, monkeypatch):
        import sqlite3
        real, queued = mcp_write_log.finish, []

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr("db.connection.defer_write", lambda description, write, reason: queued.append(write))
        monkeypatch.setattr(mcp_write_log, "finish", locked)
        made = change(mcp_client, "add")
        monkeypatch.setattr(mcp_write_log, "finish", real)
        [write] = queued
        write()
        assert log_rows("id = ?", made["change_id"])[0]["status"] == "executed"
