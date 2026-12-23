"""send_talk_message: the gates, validation, the hourly cap, the Recent Changes row and the Talk outcome."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from constants import MCP_TALK_LOG_SUMMARY_CHARS, MCP_TALK_MESSAGE_MAX_CHARS, MCP_TALK_MESSAGES_PER_HOUR_DEFAULT
from db import mcp_write_log as log
from db.database import get_connection
from mcp_server import caller, keys, oauth, talk_messages, writes

from .helpers import MCP_KEY, TALK_ARGUMENTS, TALK_NOT_ENABLED, call, error_text, tool_data
from .test_oauth_server import remote, sql, tokens  # noqa: F401  remote is a fixture

pytestmark = pytest.mark.restore_tables("mcp_api_keys")


class _Sent(list):
    def __init__(self):
        super().__init__()
        self.result = {"value": "sent"}


@pytest.fixture
def settings(monkeypatch):
    """The saved Talk switch and limit the tool reads; mutable so a test can change them."""
    values = {"MCP_TALK_ENABLED": True, "MCP_TALK_MESSAGES_PER_HOUR": MCP_TALK_MESSAGES_PER_HOUR_DEFAULT}
    monkeypatch.setattr("mcp_server.talk_messages.load_config", lambda: values)
    return values


@pytest.fixture
def talk(monkeypatch, settings):
    """The key behind mcp_client may send Talk messages; notify() is recorded and returns True (sent)."""
    keys.set_talk_allowed(keys.match(MCP_KEY), True)
    monkeypatch.setattr("notifications.nextcloud_talk.is_configured", lambda config, sender="notification": True)
    sent = _Sent()

    def fake_notify(source, message_type, text, **kwargs):
        sent.append({"source": source, "type": message_type, "text": text, **kwargs})
        return sent.result["value"]

    monkeypatch.setattr("mcp_server.talk_messages.notify", fake_notify)
    return sent


def _raise(*args, **kwargs):
    raise RuntimeError("log write failed")


def rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_write_log ORDER BY rowid")]
    finally:
        conn.close()


def send(client, message="Briefing: markets are calm."):
    return call(client, "send_talk_message", {"message": message})


class TestGates:
    def test_the_switch_off_refuses(self, mcp_client, talk, settings):
        settings["MCP_TALK_ENABLED"] = False
        assert error_text(send(mcp_client)) == TALK_NOT_ENABLED
        assert talk == [] and rows() == []

    def test_the_credential_flag_off_refuses_with_the_same_text(self, mcp_client, talk):
        keys.set_talk_allowed(keys.match(MCP_KEY), False)
        assert error_text(send(mcp_client)) == TALK_NOT_ENABLED
        assert talk == [] and rows() == []

    def test_the_write_flags_do_not_open_it(self, mcp_client, talk):
        keys.set_talk_allowed(keys.match(MCP_KEY), False)
        keys.set_write_allowed(keys.match(MCP_KEY), True)
        assert error_text(send(mcp_client)) == TALK_NOT_ENABLED

    def test_the_flags_are_read_live(self, mcp_client, talk, settings):
        tool_data(send(mcp_client))
        settings["MCP_TALK_ENABLED"] = False
        assert error_text(send(mcp_client)) == TALK_NOT_ENABLED

    def test_no_caller_refuses(self, talk):
        with pytest.raises(Exception, match="not enabled for this connection"):
            talk_messages.send("hello")

    def test_a_grant_needs_its_own_live_flag(self, remote, talk, settings):
        tokens(remote)
        grant_id = sql("SELECT id FROM mcp_oauth_grants")[0]["id"]
        who = caller.Caller("oauth", grant_id, "127.0.0.1")
        token = caller.current.set(who)
        try:
            with pytest.raises(Exception, match="not enabled for this connection"):
                talk_messages.send("hello")
            assert oauth.set_grant_talk_allowed(grant_id, True)
            assert talk_messages.send("hello")["status"] == "sent"
            conn = get_connection()
            try:
                conn.execute("UPDATE mcp_oauth_grants SET revoked_at = '2020-01-01 00:00:00' WHERE id = ?", (grant_id,))
                conn.commit()
            finally:
                conn.close()
            with pytest.raises(Exception, match="not enabled for this connection"):
                talk_messages.send("hello")
        finally:
            caller.current.reset(token)

    def test_every_refusal_has_the_identical_text(self, mcp_client, talk, settings):
        texts = set()
        settings["MCP_TALK_ENABLED"] = False
        texts.add(error_text(send(mcp_client)))
        settings["MCP_TALK_ENABLED"] = True
        keys.set_talk_allowed(keys.match(MCP_KEY), False)
        texts.add(error_text(send(mcp_client)))
        assert texts == {TALK_NOT_ENABLED}


class TestValidation:
    @pytest.mark.parametrize("message", ["", "   \n\t ", "​"])
    def test_an_empty_message_is_refused_and_nothing_is_logged(self, mcp_client, talk, message):
        assert error_text(send(mcp_client, message)) == talk_messages.TALK_EMPTY
        assert talk == [] and rows() == []

    def test_a_too_long_message_gets_the_fixed_text_without_an_echo_and_nothing_is_logged(self, mcp_client, talk):
        assert error_text(send(mcp_client, "secret-" + "x" * MCP_TALK_MESSAGE_MAX_CHARS)) == talk_messages.TALK_TOO_LONG
        assert talk == [] and rows() == []

    def test_a_message_of_exactly_the_limit_is_sent(self, mcp_client, talk):
        tool_data(send(mcp_client, "y" * MCP_TALK_MESSAGE_MAX_CHARS))
        assert len(talk[0]["nextcloud_text"]) == MCP_TALK_MESSAGE_MAX_CHARS

    def test_the_service_refuses_an_over_long_message_even_without_the_schema(self, talk, mcp_client):
        who = caller.Caller("key", keys.match(MCP_KEY), "127.0.0.1")
        token = caller.current.set(who)
        try:
            with pytest.raises(Exception) as refused:
                talk_messages.send("z" * (MCP_TALK_MESSAGE_MAX_CHARS + 1))
        finally:
            caller.current.reset(token)
        assert str(refused.value) == talk_messages.TALK_TOO_LONG

    def test_talk_not_set_up_is_refused_and_nothing_is_logged(self, mcp_client, talk, monkeypatch):
        monkeypatch.setattr("notifications.nextcloud_talk.is_configured", lambda config, sender="notification": False)
        assert error_text(send(mcp_client)) == talk_messages.TALK_NOT_CONFIGURED
        assert talk == [] and rows() == []

    def test_the_mcp_sender_is_the_one_checked_for_configuration(self, mcp_client, talk, monkeypatch):
        seen = []
        monkeypatch.setattr("notifications.nextcloud_talk.is_configured", lambda config, sender="notification": seen.append(sender) or True)
        tool_data(send(mcp_client))
        assert seen == ["mcp"]

    def test_a_restore_in_progress_refuses(self, mcp_client, talk):
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            assert error_text(send(mcp_client)) == writes.RESTORING
        assert talk == [] and rows() == []

    def test_a_restore_that_starts_after_the_early_check_refuses_inside_the_claim(self, mcp_client, talk, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.restore_in_progress", lambda: False)
        monkeypatch.setattr("scheduling.scheduler_engine._restore_in_progress", True)
        assert error_text(send(mcp_client)) == writes.RESTORING
        assert talk == [] and rows() == []


class TestCap:
    def test_the_limit_is_enforced_per_connection_with_a_fixed_text(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 2
        assert tool_data(send(mcp_client))["data"]["messages_left_this_hour"] == 1
        assert tool_data(send(mcp_client))["data"]["messages_left_this_hour"] == 0
        assert error_text(send(mcp_client, "private text")) == "Talk message limit reached: 2 per connection per rolling hour (Settings → MCP Server)."
        assert len(talk) == 2 and len(rows()) == 2

    def test_a_limit_of_zero_turns_it_off(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 0
        assert error_text(send(mcp_client)) == talk_messages.TALK_OFF
        assert talk == [] and rows() == []

    def test_the_limit_is_read_live(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1
        tool_data(send(mcp_client))
        assert "limit reached" in error_text(send(mcp_client))
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 2
        tool_data(send(mcp_client))

    def test_a_message_older_than_an_hour_no_longer_counts(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1
        old = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        log.insert({
            "id": "OLDTALK001", "kind": "talk_message", "credential_kind": "key", "credential_id": keys.match(MCP_KEY), "ticker": "",
            "expected": "{}", "proposed": "{}", "summary": "old", "status": "executed", "created_at": old, "expires_at": old,
        })
        tool_data(send(mcp_client))
        assert "limit reached" in error_text(send(mcp_client))

    def test_another_connections_messages_do_not_count(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        log.insert({
            "id": "OTHERTALK1", "kind": "talk_message", "credential_kind": "key", "credential_id": keys.match(MCP_KEY) + 1000, "ticker": "",
            "expected": "{}", "proposed": "{}", "summary": "other", "status": "executed", "created_at": now, "expires_at": now,
        })
        tool_data(send(mcp_client))

    def test_a_failed_send_uses_up_the_limit(self, mcp_client, talk, settings, monkeypatch):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1

        def boom(*args, **kwargs):
            raise RuntimeError("secret detail")

        monkeypatch.setattr("mcp_server.talk_messages.notify", boom)
        assert error_text(send(mcp_client)) == writes.FAILED
        monkeypatch.setattr("mcp_server.talk_messages.notify", lambda *a, **k: "sent")
        assert "limit reached" in error_text(send(mcp_client))
        assert [r["status"] for r in rows()] == ["failed"]

    def test_a_message_being_sent_counts(self, mcp_client, talk, settings):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        log.insert({
            "id": "EXECUTING1", "kind": "talk_message", "credential_kind": "key", "credential_id": keys.match(MCP_KEY), "ticker": "",
            "expected": "{}", "proposed": "{}", "summary": "running", "status": "executing", "created_at": now, "expires_at": now,
        })
        assert "limit reached" in error_text(send(mcp_client))

    def test_two_concurrent_calls_at_one_below_the_limit_cannot_both_pass(self, talk, settings, monkeypatch):
        limit = 3
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = limit
        key_id = keys.match(MCP_KEY)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for n in range(limit - 1):
            log.insert({
                "id": f"PRIORTALK{n}", "kind": "talk_message", "credential_kind": "key", "credential_id": key_id, "ticker": None,
                "expected": "{}", "proposed": "{}", "summary": "prior", "status": "executed", "created_at": now, "expires_at": now,
            })
        barrier = threading.Barrier(2)
        real_count_since = log.count_since

        def slow_count_since(*args, **kwargs):
            used = real_count_since(*args, **kwargs)
            time.sleep(0.2)
            return used

        monkeypatch.setattr(log, "count_since", slow_count_since)
        outcomes = []

        def attempt():
            caller.current.set(caller.Caller("key", key_id, "127.0.0.1"))
            barrier.wait(timeout=10)
            try:
                outcomes.append(("sent", talk_messages.send("Briefing: markets are calm.")))
            except ToolError as e:
                outcomes.append(("refused", str(e)))

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads)
        assert sorted(kind for kind, _ in outcomes) == ["refused", "sent"]
        assert dict(outcomes)["refused"] == talk_messages._talk_limit_text(limit)
        assert dict(outcomes)["sent"]["messages_left_this_hour"] == 0
        assert len(talk) == 1 and len(rows()) == limit


class TestSendAndLog:
    def test_it_posts_through_the_router_as_the_mcp_bot_with_the_message_unchanged(self, mcp_client, talk):
        tool_data(send(mcp_client, "## Briefing\n\n- one\n- two"))
        (call_,) = talk
        assert call_["source"] == "mcp_talk_message" and call_["sender"] == "mcp"
        assert call_["nextcloud_text"] == "## Briefing\n\n- one\n- two"

    def test_the_log_and_the_in_app_notification_get_only_the_one_line_clip(self, mcp_client, talk):
        tool_data(send(mcp_client, "line one\n" + "x" * 5000))
        (call_,) = talk
        assert len(call_["nextcloud_text"]) == 5009
        assert len(call_["text"]) <= MCP_TALK_LOG_SUMMARY_CHARS and "\n" not in call_["text"]

    @pytest.mark.restore_tables("mcp_api_keys", "system_notifications")
    def test_through_the_real_router_only_talk_gets_the_full_text(self, mcp_client, settings, monkeypatch, caplog):
        keys.set_talk_allowed(keys.match(MCP_KEY), True)
        posted = []
        monkeypatch.setattr("notifications.nextcloud_talk.is_configured", lambda config, sender="notification": True)
        monkeypatch.setattr("notifications.notification_engine._pending_talk", [])
        # patch, not monkeypatch: monkeypatch is undone after conftest's own patch of this function and would leave that mock in place.
        with patch("notifications.nextcloud_talk.send_text_message", lambda text, *args, **kwargs: posted.append(text) or True), caplog.at_level("INFO"):
            for _ in range(2):
                tool_data(send(mcp_client, "Briefing " + "x" * 300 + " ENDMARKER"))
        assert len(posted) == 2 and all(text.endswith("ENDMARKER") for text in posted)
        stored = sql("SELECT message_text FROM system_notifications WHERE message_text LIKE 'Briefing xxx%'")
        assert stored and all("ENDMARKER" not in r["message_text"] for r in stored)
        assert "ENDMARKER" not in caplog.text

    def test_a_sent_message_is_reported_sent_when_its_log_row_cannot_be_finished(self, mcp_client, talk, monkeypatch):
        monkeypatch.setattr(log, "finish", _raise)
        assert tool_data(send(mcp_client))["data"]["status"] == "sent"
        assert len(talk) == 1

    def test_the_result_is_sent_with_the_change_id_and_counts(self, mcp_client, talk):
        data = tool_data(send(mcp_client, "  hello  "))["data"]
        assert data["status"] == "sent" and data["characters"] == 5
        assert data["messages_left_this_hour"] == MCP_TALK_MESSAGES_PER_HOUR_DEFAULT - 1
        assert [r["id"] for r in rows()] == [data["change_id"]]

    def test_a_message_talk_did_not_accept_yet_is_queued(self, mcp_client, talk):
        talk.result["value"] = "queued"
        data = tool_data(send(mcp_client))["data"]
        assert data["status"] == "queued"
        assert rows()[0]["status"] == "executed"

    @pytest.mark.parametrize("outcome, text, reason", [
        ("rejected", talk_messages.TALK_REJECTED, "talk_rejected"),
        ("not_configured", talk_messages.TALK_NOT_CONFIGURED, "not_configured"),
    ])
    def test_a_message_talk_refuses_is_an_error_and_a_failed_row_that_counts(self, mcp_client, talk, settings, outcome, text, reason):
        settings["MCP_TALK_MESSAGES_PER_HOUR"] = 1
        talk.result["value"] = outcome
        assert error_text(send(mcp_client)) == text
        (row,) = rows()
        assert (row["status"], row["failure_reason"], row["ticker"]) == ("failed", reason, None)
        talk.result["value"] = "sent"
        assert "limit reached" in error_text(send(mcp_client))
        assert len(rows()) == 1

    def test_the_row_is_a_finished_talk_message_of_the_caller(self, mcp_client, talk):
        tool_data(send(mcp_client))
        (row,) = rows()
        assert (row["kind"], row["status"], row["credential_kind"], row["credential_id"]) == ("talk_message", "executed", "key", keys.match(MCP_KEY))
        assert row["ticker"] is None and row["executed_at"] and row["created_at"] == row["expires_at"] and row["failure_reason"] is None

    def test_the_summary_is_one_line_and_clipped_to_the_limit(self, mcp_client, talk):
        tool_data(send(mcp_client, "line one\nline two\n" + "x" * 1000))
        (row,) = rows()
        assert "\n" not in row["summary"] and row["summary"].startswith("line one line two x")
        assert len(row["summary"]) == MCP_TALK_LOG_SUMMARY_CHARS

    def test_a_failed_send_finishes_the_row_failed_without_exception_text(self, mcp_client, talk, monkeypatch, caplog):
        def boom(*args, **kwargs):
            raise RuntimeError("secret detail")

        monkeypatch.setattr("mcp_server.talk_messages.notify", boom)
        response = send(mcp_client, "private words")
        assert error_text(response) == writes.FAILED
        (row,) = rows()
        assert row["status"] == "failed" and row["failure_reason"] == "send_failed"
        assert "secret detail" not in caplog.text and "private words" not in caplog.text and row["id"] in caplog.text

    def test_it_is_not_counted_in_the_daily_changes(self, mcp_client, talk):
        tool_data(send(mcp_client))
        assert log.counts("key", keys.match(MCP_KEY), "2000-01-01 00:00:00") == (0, 0)

    def test_it_sends_no_grouped_change_notification(self, mcp_client, talk, remote_notifications):
        tool_data(send(mcp_client))
        assert remote_notifications == []

    def test_a_talk_message_cannot_be_undone(self, mcp_client, talk):
        change_id = tool_data(send(mcp_client))["data"]["change_id"]
        keys.set_write_allowed(keys.match(MCP_KEY), True)
        with patch("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True}):
            assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.NOT_UNDOABLE
        assert rows()[0]["status"] == "executed"

    def test_the_tool_is_marked_as_posting_to_an_external_service(self, mcp_client):
        from .helpers import rpc
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        tool = tools["send_talk_message"]
        assert tool["annotations"]["readOnlyHint"] is False and tool["annotations"]["openWorldHint"] is True
        assert "Claude" not in tool["description"] and "user's own message" in tool["description"]
        assert "maxLength" not in tool["inputSchema"]["properties"]["message"] and str(MCP_TALK_MESSAGE_MAX_CHARS) in tool["description"]

    def test_the_same_message_twice_is_two_messages(self, mcp_client, talk):
        tool_data(send(mcp_client))
        tool_data(send(mcp_client))
        assert len(talk) == 2 and len(rows()) == 2
        assert json.loads(rows()[0]["expected"]) == {}
