"""Dip Radar monitors started, extended and stopped through change_dip_radar, and their undo."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, USER_ACTIVATED_BY, IntradayBottomEngine
from constants import MCP_WRITE_LIMIT_DEFAULTS
from db import mcp_keys as db_mcp_keys
from db.account_store import add_watchlist_item, get_watchlist_account
from db.database import get_connection
from mcp_server import dip_radar_writes, keys, writes
from mcp_server.tools import change_dip_radar as change_dip_radar_tool

from .helpers import MCP_KEY, call, error_text, tool_data
from .test_remote_access import _plain

SKILLS_DIR = Path(__file__).resolve().parents[2] / "mcp_server" / "skills"

pytestmark = pytest.mark.restore_tables("intraday_monitors", "alert_state", "watchlist_items", "mcp_api_keys")

TICKER = "ZZDIP"
OTHER = "ZZDIPB"
THIRD = "ZZDIPC"
ACTOR = "key #"


@pytest.fixture
def config_state():
    return {"MCP_WRITES_ENABLED": False, "MCP_DIP_RADAR_ENABLED": True, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)}


@pytest.fixture
def limits(monkeypatch, config_state):
    monkeypatch.setattr("mcp_server.writes.load_config", lambda: config_state)
    return config_state["MCP_WRITE_LIMITS"]


@pytest.fixture
def dip_on(limits):
    db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)


@pytest.fixture
def watched(limits):
    wl = get_watchlist_account()["id"]
    for ticker in (TICKER, OTHER, THIRD):
        add_watchlist_item(wl, ticker)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Pins the UTC clock of the write path and of the engine to noon, so no test straddles UTC midnight."""
    moment = {"now": datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)}

    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment["now"]

    monkeypatch.setattr("alerts.intraday_bottom_engine.datetime", Pinned)
    monkeypatch.setattr("mcp_server.writes._now", lambda: moment["now"])
    return moment


def today():
    return writes._now().date()


def day(offset=0):
    return (today() + timedelta(days=offset)).isoformat()


def day_text(offset=0):
    moment = today() + timedelta(days=offset)
    return f"{moment:%a} {moment.day} {moment:%b}"


def start(client, ticker=TICKER, days=5):
    arguments = {"action": "start", "ticker": ticker}
    if days is not None:
        arguments["days"] = days
    return tool_data(call(client, "change_dip_radar", arguments))["data"]


def stop(client, ticker=TICKER):
    return tool_data(call(client, "change_dip_radar", {"action": "stop", "ticker": ticker}))["data"]


def refusal(client, action="start", ticker=TICKER, days=5):
    arguments = {"action": action, "ticker": ticker}
    if days is not None:
        arguments["days"] = days
    return error_text(call(client, "change_dip_radar", arguments))


def undo(client, change_id):
    return tool_data(call(client, "undo_change", {"change_id": change_id}))["data"]


def state(ticker=TICKER):
    return IntradayBottomEngine().monitor_state(ticker)


def run_operator_monitor(ticker=TICKER, offset=2):
    IntradayBottomEngine().start_monitor(ticker, day(offset), USER_ACTIVATED_BY)


def armed(ticker=TICKER):
    conn = get_connection()
    try:
        row = conn.execute("SELECT armed FROM alert_state WHERE engine = 'dip_radar' AND ticker = ?", (ticker,)).fetchone()
        return None if row is None else row["armed"]
    finally:
        conn.close()


def disarm(ticker=TICKER):
    conn = get_connection()
    try:
        conn.execute("UPDATE alert_state SET armed = 0 WHERE engine = 'dip_radar' AND ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


def log_rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_write_log ORDER BY created_at, id")]
    finally:
        conn.close()


class TestGates:
    def test_it_is_off_by_default(self, mcp_client, watched, monkeypatch):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        assert refusal(mcp_client) == writes.NOT_ENABLED
        assert log_rows() == [] and state()["active"] is False

    def test_the_dip_switch_alone_without_the_key_flag_is_not_enough(self, mcp_client, watched):
        assert refusal(mcp_client) == writes.NOT_ENABLED
        assert log_rows() == [] and state()["active"] is False and armed() is None

    def test_the_global_write_switch_alone_is_not_enough(self, mcp_client, watched, config_state):
        config_state.update(MCP_WRITES_ENABLED=True, MCP_DIP_RADAR_ENABLED=False)
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        assert refusal(mcp_client) == writes.NOT_ENABLED
        assert refusal(mcp_client, "stop", days=None) == writes.NOT_ENABLED
        assert log_rows() == [] and state()["active"] is False

    def test_the_global_write_switch_is_not_needed(self, mcp_client, watched, dip_on, config_state):
        assert config_state["MCP_WRITES_ENABLED"] is False
        assert start(mcp_client)["status"] == "executed"

    def test_turning_the_flag_off_stops_further_changes(self, mcp_client, watched, dip_on):
        start(mcp_client)
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        assert refusal(mcp_client, "stop", days=None) == writes.NOT_ENABLED
        assert state()["active"] is True

    def test_turning_the_dip_switch_off_stops_further_changes(self, mcp_client, watched, dip_on, config_state):
        start(mcp_client)
        config_state["MCP_DIP_RADAR_ENABLED"] = False
        assert refusal(mcp_client, "stop", days=None) == writes.NOT_ENABLED
        assert state()["active"] is True

    def test_another_credential_cannot_undo_it(self, mcp_client, watched, dip_on, config_state):
        config_state["MCP_WRITES_ENABLED"] = True
        change_id = start(mcp_client)["change_id"]
        other = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(other["id"], True)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id}, key=other["key"])) == writes.NOT_UNDOABLE
        assert state()["active"] is True


class TestStart:
    def test_a_new_monitor_runs_until_the_last_day_arms_the_alert_and_belongs_to_mcp(self, mcp_client, watched, dip_on):
        result = start(mcp_client, days=5)
        assert state() == {"active": True, "expire_date": day(4), "activated_by": MCP_ACTIVATED_BY}
        assert armed() == 1
        assert result["status"] == "executed" and result["kind"] == "dip_radar_start"
        assert result["previous"] == {"active": False, "expire_date": None, "activated_by": None}
        assert result["new"] == {"active": True, "expire_date": day(4), "activated_by": "mcp"}
        assert result["summary"] == f"Start Dip Radar on {TICKER} for 5 days (until {day_text(4)})."
        assert result["undo"] == writes.UNDO_HINT and len(result["change_id"]) == 10

    def test_one_day_means_today_only(self, mcp_client, watched, dip_on):
        result = start(mcp_client, days=1)
        assert result["new"]["expire_date"] == day(0)
        assert result["summary"] == f"Start Dip Radar on {TICKER} for 1 day (until {day_text(0)})."

    def test_the_row_is_logged_for_the_connection(self, mcp_client, watched, dip_on):
        result = start(mcp_client)
        [row] = log_rows()
        assert row["id"] == result["change_id"] and row["status"] == "executed" and row["kind"] == "dip_radar_start"
        assert (row["credential_kind"], row["ticker"], row["account_id"]) == ("key", TICKER, None)

    def test_a_lowercase_ticker_is_accepted(self, mcp_client, watched, dip_on):
        assert start(mcp_client, ticker=TICKER.lower())["new"]["active"] is True
        assert state()["active"] is True

    def test_no_proposal_fields_are_returned(self, mcp_client, watched, dip_on):
        assert not {"proposal_id", "expires_at", "current", "proposed", "instruction"} & set(start(mcp_client))

    def test_a_stopped_monitor_can_be_started_again(self, mcp_client, watched, dip_on):
        start(mcp_client)
        stop(mcp_client)
        assert start(mcp_client, days=3)["new"]["expire_date"] == day(2)
        assert state()["activated_by"] == MCP_ACTIVATED_BY

    def test_an_expired_monitor_counts_as_none_and_a_start_takes_it_over(self, mcp_client, watched, dip_on):
        IntradayBottomEngine().start_monitor(TICKER, day(-2), USER_ACTIVATED_BY)
        result = start(mcp_client, days=2)
        assert result["previous"]["active"] is False
        assert state() == {"active": True, "expire_date": day(1), "activated_by": MCP_ACTIVATED_BY}


class TestRefusals:
    def test_a_start_needs_days(self, mcp_client, watched, dip_on):
        assert refusal(mcp_client, days=None) == dip_radar_writes.DIP_NO_DAYS
        assert log_rows() == [] and state()["active"] is False

    def test_a_ticker_that_is_neither_held_nor_watched(self, mcp_client, watched, dip_on):
        assert refusal(mcp_client, ticker="ZZNOTFOLLOWED") == dip_radar_writes.DIP_NOT_FOLLOWED
        assert log_rows() == [] and state("ZZNOTFOLLOWED")["active"] is False and armed("ZZNOTFOLLOWED") is None

    def test_days_above_the_limit(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_days"] = 3
        message = refusal(mcp_client, days=4)
        assert message == "You may run a Dip Radar monitor for at most 3 days."
        assert log_rows() == [] and state()["active"] is False

    def test_days_at_the_limit_are_allowed(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_days"] = 3
        assert start(mcp_client, days=3)["new"]["expire_date"] == day(2)

    def test_days_outside_the_tool_range_are_refused_by_the_schema(self, mcp_client, watched, dip_on):
        for days in (0, 31):
            response = call(mcp_client, "change_dip_radar", {"action": "start", "ticker": TICKER, "days": days})
            assert response.json()["result"]["isError"] is True
        assert log_rows() == []

    def test_an_unknown_action_is_refused_by_the_schema(self, mcp_client, watched, dip_on):
        response = call(mcp_client, "change_dip_radar", {"action": "pause", "ticker": TICKER})
        assert response.json()["result"]["isError"] is True

    def test_a_start_that_would_not_move_the_expiry_later(self, mcp_client, watched, dip_on, remote_notifications):
        start(mcp_client, days=5)
        remote_notifications.clear()
        for days in (5, 4, 1):
            assert refusal(mcp_client, days=days) == f"Dip Radar already runs on that ticker until {day_text(4)}."
        assert len(log_rows()) == 1 and state()["expire_date"] == day(4) and remote_notifications == []

    def test_a_stop_without_a_running_monitor(self, mcp_client, watched, dip_on):
        assert refusal(mcp_client, "stop", days=None) == dip_radar_writes.DIP_NOT_ACTIVE
        assert log_rows() == []

    def test_a_stop_of_an_expired_monitor(self, mcp_client, watched, dip_on):
        IntradayBottomEngine().start_monitor(TICKER, day(-1), MCP_ACTIVATED_BY)
        assert refusal(mcp_client, "stop", days=None) == dip_radar_writes.DIP_NOT_ACTIVE

    def test_a_stop_twice(self, mcp_client, watched, dip_on):
        start(mcp_client)
        stop(mcp_client)
        assert refusal(mcp_client, "stop", days=None) == dip_radar_writes.DIP_NOT_ACTIVE
        assert sorted(r["kind"] for r in log_rows()) == ["dip_radar_start", "dip_radar_stop"]

    @pytest.mark.parametrize("ticker", ["PENSION-1", "TBILL-1"])
    def test_synthetic_tickers_are_refused(self, mcp_client, watched, dip_on, ticker):
        assert refusal(mcp_client, ticker=ticker).startswith("Invalid ticker")
        assert log_rows() == []

    def test_a_refusal_changes_nothing_and_sends_nothing(self, mcp_client, watched, dip_on, remote_notifications):
        refusal(mcp_client, ticker="ZZNOTFOLLOWED")
        refusal(mcp_client, days=None)
        assert log_rows() == [] and remote_notifications == []


class TestExtend:
    def test_a_later_expiry_extends_a_mcp_monitor_without_arming_again(self, mcp_client, watched, dip_on):
        start(mcp_client, days=3)
        disarm()
        result = start(mcp_client, days=6)
        assert result["kind"] == "dip_radar_start"
        assert result["previous"] == {"active": True, "expire_date": day(2), "activated_by": "mcp"}
        assert result["new"] == {"active": True, "expire_date": day(5), "activated_by": "mcp"}
        assert result["summary"] == f"Extend Dip Radar on {TICKER} to {day_text(5)}."
        assert armed() == 0

    def test_an_operator_monitor_stays_the_operators_when_extended(self, mcp_client, watched, dip_on):
        run_operator_monitor(offset=1)
        disarm()
        result = start(mcp_client, days=4)
        assert state() == {"active": True, "expire_date": day(3), "activated_by": "user"}
        assert result["new"]["activated_by"] == "user"
        assert result["summary"] == f"Extend Dip Radar on {TICKER} to {day_text(3)}. It is your monitor."
        assert armed() == 0

    def test_extending_an_operator_monitor_is_not_counted_against_the_monitor_cap(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 0
        run_operator_monitor(offset=1)
        assert start(mcp_client, days=4)["new"]["expire_date"] == day(3)

    def test_extending_a_mcp_monitor_is_not_counted_against_the_monitor_cap(self, mcp_client, watched, dip_on, limits):
        start(mcp_client, days=2)
        limits["dip_radar_monitors"] = 1
        assert start(mcp_client, days=4)["summary"].startswith("Extend")

    def test_an_extension_over_the_days_limit_is_refused(self, mcp_client, watched, dip_on, limits):
        run_operator_monitor(offset=1)
        limits["dip_radar_days"] = 2
        assert refusal(mcp_client, days=3) == "You may run a Dip Radar monitor for at most 2 days."
        assert state()["expire_date"] == day(1)


class TestStop:
    def test_it_stops_a_mcp_monitor(self, mcp_client, watched, dip_on):
        start(mcp_client)
        result = stop(mcp_client)
        assert state()["active"] is False
        assert result["kind"] == "dip_radar_stop"
        assert result["previous"] == {"active": True, "expire_date": day(4), "activated_by": "mcp"}
        assert result["new"] == {"active": False, "expire_date": None, "activated_by": None}
        assert result["summary"] == f"Stop Dip Radar on {TICKER}."

    def test_it_stops_an_operator_monitor_and_says_so(self, mcp_client, watched, dip_on):
        run_operator_monitor()
        result = stop(mcp_client)
        assert state()["active"] is False
        assert result["previous"]["activated_by"] == "user"
        assert result["summary"] == f"Stop Dip Radar on {TICKER}. It is your monitor."

    def test_no_text_says_an_operator_monitor_can_only_be_extended(self):
        """The stop above works on operator monitors, so the tool description and skills must not forbid it."""
        texts = [change_dip_radar_tool._DESCRIPTION] + [
            (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8") for name in ("dashboard-guide", "watch-for-a-bottom")
        ]
        for text in texts:
            assert "only be extended" not in text
        assert "may be stopped" in change_dip_radar_tool._DESCRIPTION

    def test_a_stop_of_a_ticker_that_left_the_watchlist_still_works(self, mcp_client, watched, dip_on):
        start(mcp_client)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE ticker = ?", (TICKER,))
            conn.commit()
        finally:
            conn.close()
        assert stop(mcp_client)["new"]["active"] is False


class TestMonitorCap:
    def test_a_start_over_the_cap_is_refused_with_one_refused_row_and_one_notification(self, mcp_client, watched, dip_on, limits, remote_notifications):
        limits["dip_radar_monitors"] = 1
        start(mcp_client, TICKER)
        remote_notifications.clear()
        assert refusal(mcp_client, ticker=OTHER) == writes._CAP_TEXT["dip_radar_monitors"]
        assert refusal(mcp_client, ticker=OTHER) == writes._CAP_TEXT["dip_radar_monitors"]
        assert state(OTHER)["active"] is False and armed(OTHER) is None
        refused = [r for r in log_rows() if r["status"] == "refused"]
        assert len(refused) == 1
        assert refused[0]["failure_reason"] == "dip_radar_monitors" and refused[0]["kind"] == "dip_radar_start"
        assert len(remote_notifications) == 1
        assert remote_notifications[0]["text"].endswith(" were refused: the limit of Dip Radar monitors MCP connections may run.")

    def test_the_cap_counts_every_connection_together(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        other = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(other["id"], True)
        start(mcp_client, TICKER)
        refused = error_text(call(mcp_client, "change_dip_radar", {"action": "start", "ticker": OTHER, "days": 2}, key=other["key"]))
        assert refused == writes._CAP_TEXT["dip_radar_monitors"]

    def test_an_operator_monitor_does_not_count(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        run_operator_monitor(TICKER)
        assert start(mcp_client, OTHER)["new"]["active"] is True

    def test_an_expired_or_stopped_mcp_monitor_does_not_count(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        IntradayBottomEngine().start_monitor(TICKER, day(-1), MCP_ACTIVATED_BY)
        start(mcp_client, OTHER)
        stop(mcp_client, OTHER)
        assert start(mcp_client, THIRD)["new"]["active"] is True

    def test_a_cap_of_zero_blocks_every_new_monitor(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 0
        assert refusal(mcp_client) == writes._CAP_TEXT["dip_radar_monitors"]
        assert state()["active"] is False

    def test_a_stop_frees_a_slot(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        start(mcp_client, TICKER)
        stop(mcp_client, TICKER)
        assert start(mcp_client, OTHER)["new"]["active"] is True

    def test_the_refused_start_does_not_count_toward_the_daily_changes(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 0
        refusal(mcp_client)
        limits["dip_radar_monitors"] = 5
        limits["changes_per_day"] = 1
        assert start(mcp_client)["status"] == "executed"


class TestDailyChanges:
    def test_every_start_and_extend_counts_toward_the_daily_changes(self, mcp_client, watched, dip_on, limits):
        limits["changes_per_day"] = 2
        start(mcp_client, days=2)
        start(mcp_client, days=4)
        assert refusal(mcp_client, ticker=OTHER) == writes._CAP_TEXT["changes_per_day"]
        assert state(OTHER)["active"] is False

    def test_a_stop_is_allowed_when_the_daily_changes_are_used(self, mcp_client, watched, dip_on, limits):
        limits["changes_per_day"] = 1
        start(mcp_client)
        assert refusal(mcp_client, ticker=OTHER) == writes._CAP_TEXT["changes_per_day"]
        assert stop(mcp_client)["new"]["active"] is False
        assert state()["active"] is False

    def test_a_stop_does_not_use_the_daily_changes(self, mcp_client, watched, dip_on, limits):
        limits["changes_per_day"] = 2
        start(mcp_client)
        stop(mcp_client)
        assert start(mcp_client, ticker=OTHER)["new"]["active"] is True

    def test_the_counts_leave_out_the_stops_of_the_connection(self, mcp_client, watched, dip_on):
        from db import mcp_write_log
        start(mcp_client)
        stop(mcp_client)
        key_id = keys.match(MCP_KEY)
        changes, adds = mcp_write_log.counts("key", key_id, writes._day_start(writes._now()))
        assert (changes, adds) == (1, 0)


class TestFollowedRuleUnderTheLock:
    def test_a_start_whose_ticker_left_the_watchlist_after_the_early_check_is_refused_and_starts_nothing(self, mcp_client, watched, dip_on, monkeypatch):
        real = writes._run

        def unfollow_then_run(*args, **kwargs):
            conn = get_connection()
            try:
                conn.execute("DELETE FROM watchlist_items WHERE ticker = ?", (TICKER,))
                conn.commit()
            finally:
                conn.close()
            return real(*args, **kwargs)

        monkeypatch.setattr(writes, "_run", unfollow_then_run)
        assert refusal(mcp_client) == dip_radar_writes.DIP_NOT_FOLLOWED
        assert state()["active"] is False
        assert [r["status"] for r in log_rows()] == ["refused"]


class TestMonitorCapText:
    def test_the_monitor_cap_text_names_all_connections(self):
        assert writes._CAP_TEXT["dip_radar_monitors"] == "MCP connections already run the most Dip Radar monitors allowed; stop one first."


class TestNotification:
    def test_a_start_is_notified_with_the_days_and_the_last_day(self, mcp_client, watched, dip_on, remote_notifications):
        start(mcp_client, days=5)
        [sent] = remote_notifications
        assert sent["text"].startswith(ACTOR) and sent["text"].endswith(f"started Dip Radar on {TICKER} for 5 days (until {day_text(4)}).")

    def test_an_extension_of_a_mcp_monitor(self, mcp_client, watched, dip_on, remote_notifications):
        start(mcp_client, days=2)
        remote_notifications.clear()
        start(mcp_client, days=5)
        [sent] = remote_notifications
        assert sent["text"].endswith(f"extended Dip Radar on {TICKER} to {day_text(4)}.")

    def test_an_extension_of_an_operator_monitor_says_whose_it_is(self, mcp_client, watched, dip_on, remote_notifications):
        run_operator_monitor(offset=1)
        start(mcp_client, days=5)
        [sent] = remote_notifications
        assert sent["text"].endswith(f"extended Dip Radar on {TICKER} to {day_text(4)} (your monitor).")

    def test_a_stop(self, mcp_client, watched, dip_on, remote_notifications):
        start(mcp_client)
        remote_notifications.clear()
        stop(mcp_client)
        [sent] = remote_notifications
        assert sent["text"].endswith(f"stopped Dip Radar on {TICKER}.")

    def test_several_changes_are_grouped_under_the_headings(self, mcp_client, watched, dip_on, held_changes, remote_notifications):
        from mcp_server import events
        start(mcp_client, TICKER, days=5)
        start(mcp_client, OTHER, days=2)
        start(mcp_client, OTHER, days=4)
        run_operator_monitor(THIRD, offset=1)
        start(mcp_client, THIRD, days=3)
        stop(mcp_client, TICKER)
        assert remote_notifications == []
        events.flush_changes()
        [sent] = remote_notifications
        lines = sent["text"].split("\n")
        assert lines[0].endswith("made 5 changes:")
        assert "Dip Radar started:" in lines
        assert f"• {TICKER} for 5 days (until {day_text(4)})" in lines
        assert f"• {OTHER} for 2 days (until {day_text(1)})" in lines
        assert "Dip Radar extended:" in lines
        assert f"• {OTHER} to {day_text(3)}" in lines
        assert f"• {THIRD} to {day_text(2)} (your monitor)" in lines
        assert f"Dip Radar stopped: {TICKER}" in lines

    def test_the_text_holds_no_other_content_than_validated_values(self, mcp_client, watched, dip_on, remote_notifications):
        start(mcp_client)
        assert "Settings" not in remote_notifications[0]["text"] and "ZZDIPB" not in remote_notifications[0]["text"]


class TestUndo:
    def test_undo_of_a_start_stops_the_monitor(self, mcp_client, watched, dip_on, remote_notifications):
        change_id = start(mcp_client)["change_id"]
        remote_notifications.clear()
        result = undo(mcp_client, change_id)
        assert state()["active"] is False
        assert result["kind"] == "undo_dip_radar_start"
        assert result["summary"] == f"Undo the Dip Radar change on {TICKER}: stop it."
        assert result["previous"]["active"] is True and result["new"]["active"] is False
        rows = {r["id"]: r for r in log_rows()}
        assert rows[change_id]["status"] == "undone"
        assert rows[result["change_id"]]["undo_of"] == change_id
        assert remote_notifications[0]["text"].endswith(f"undid a Dip Radar change on {TICKER}.")

    def test_undo_of_an_extension_restores_the_earlier_expiry_and_keeps_the_owner(self, mcp_client, watched, dip_on):
        run_operator_monitor(offset=1)
        extended = start(mcp_client, days=5)
        result = undo(mcp_client, extended["change_id"])
        assert state() == {"active": True, "expire_date": day(1), "activated_by": "user"}
        assert result["summary"] == f"Undo the Dip Radar change on {TICKER}: run it until {day_text(1)}."

    def test_undo_of_an_extension_does_not_arm_again(self, mcp_client, watched, dip_on):
        start(mcp_client, days=2)
        extended = start(mcp_client, days=5)
        disarm()
        undo(mcp_client, extended["change_id"])
        assert state()["expire_date"] == day(1) and armed() == 0

    def test_undo_of_a_stop_of_a_mcp_monitor_starts_it_again_and_arms_it(self, mcp_client, watched, dip_on):
        start(mcp_client, days=4)
        stopped = stop(mcp_client)
        disarm()
        result = undo(mcp_client, stopped["change_id"])
        assert state() == {"active": True, "expire_date": day(3), "activated_by": "mcp"}
        assert armed() == 1
        assert result["kind"] == "undo_dip_radar_stop"

    def test_undo_of_a_stop_of_an_operator_monitor_restores_it_as_the_operators(self, mcp_client, watched, dip_on):
        run_operator_monitor(offset=2)
        stopped = stop(mcp_client)
        undo(mcp_client, stopped["change_id"])
        assert state() == {"active": True, "expire_date": day(2), "activated_by": "user"}

    def test_undo_of_a_stop_of_a_mcp_monitor_counts_against_the_monitor_cap(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        start(mcp_client, TICKER)
        stopped = stop(mcp_client, TICKER)
        start(mcp_client, OTHER)
        assert error_text(call(mcp_client, "undo_change", {"change_id": stopped["change_id"]})) == writes._CAP_TEXT["dip_radar_monitors"]
        assert state(TICKER)["active"] is False

    def test_undo_of_a_stop_of_an_operator_monitor_is_not_held_to_the_monitor_cap(self, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 0
        run_operator_monitor()
        stopped = stop(mcp_client)
        undo(mcp_client, stopped["change_id"])
        assert state()["activated_by"] == "user"

    def test_a_same_day_undo_of_a_start_passes_a_full_daily_cap_and_counts_as_a_change(self, mcp_client, watched, dip_on, limits):
        limits["changes_per_day"] = 1
        change_id = start(mcp_client)["change_id"]
        assert tool_data(call(mcp_client, "undo_change", {"change_id": change_id}))["data"]["status"] == "executed"
        assert state()["active"] is False
        assert error_text(call(mcp_client, "change_dip_radar", {"action": "start", "ticker": TICKER, "days": 2})) == writes._CAP_TEXT["changes_per_day"]

    def test_an_undo_of_a_stop_keeps_the_start_date(self, mcp_client, watched, dip_on):
        from db.database import get_connection
        start(mcp_client, days=3)
        conn = get_connection()
        try:
            conn.execute("UPDATE intraday_monitors SET date_added = '2020-01-02' WHERE ticker = ?", (TICKER,))
            conn.commit()
            undo(mcp_client, stop(mcp_client)["change_id"])
            assert conn.execute("SELECT date_added FROM intraday_monitors WHERE ticker = ?", (TICKER,)).fetchone()[0] == "2020-01-02"
        finally:
            conn.close()

    def test_an_undo_of_a_stop_is_refused_once_the_old_expiry_has_passed(self, mcp_client, watched, dip_on, clock):
        run_operator_monitor(offset=0)
        changed = stop(mcp_client)
        clock["now"] += timedelta(days=1)
        assert error_text(call(mcp_client, "undo_change", {"change_id": changed["change_id"]})) == writes.UNDO_STALE
        assert state()["active"] is False

    def test_a_repeated_undo_is_refused(self, mcp_client, watched, dip_on):
        change_id = start(mcp_client)["change_id"]
        undo(mcp_client, change_id)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.NOT_UNDOABLE

    def test_an_undo_after_the_monitor_changed_is_refused(self, mcp_client, watched, dip_on):
        change_id = start(mcp_client, days=3)["change_id"]
        IntradayBottomEngine().start_monitor(TICKER, day(8), USER_ACTIVATED_BY)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.UNDO_STALE
        assert state()["expire_date"] == day(8)

    def test_an_undo_after_a_manual_stop_is_refused(self, mcp_client, watched, dip_on):
        change_id = start(mcp_client)["change_id"]
        IntradayBottomEngine().stop_monitor(TICKER)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.UNDO_STALE

    def test_the_undo_row_is_listed_in_the_undo_group(self):
        assert writes.KIND_GROUPS["dip_radar"] == ("dip_radar_start", "dip_radar_stop")
        assert {"undo_dip_radar_start", "undo_dip_radar_stop"} <= set(writes.KIND_GROUPS["undo"])


class TestUndoGate:
    def test_a_dip_undo_needs_the_dip_switch_not_the_global_write_switch(self, mcp_client, watched, dip_on, config_state):
        change_id = start(mcp_client)["change_id"]
        config_state.update(MCP_WRITES_ENABLED=True, MCP_DIP_RADAR_ENABLED=False)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.NOT_ENABLED
        assert state()["active"] is True
        config_state.update(MCP_WRITES_ENABLED=False, MCP_DIP_RADAR_ENABLED=True)
        assert undo(mcp_client, change_id)["new"]["active"] is False

    def test_a_dip_undo_still_needs_the_key_flag(self, mcp_client, watched, dip_on):
        change_id = start(mcp_client)["change_id"]
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id})) == writes.NOT_ENABLED
        assert state()["active"] is True

    def test_a_watchlist_undo_still_needs_the_global_write_switch(self, mcp_client, dip_on, config_state):
        from unittest.mock import patch
        config_state["MCP_WRITES_ENABLED"] = True
        with patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={"company_name": "Zz Dip Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}), \
             patch("mcp_server.writes.request_cache_refresh"), patch("universe.profile_engine.update_single_profile"), \
             patch("data_engine.fetch_and_save_single_ticker"), patch("quant.quant_signals.QuantEngine"):
            added = tool_data(call(mcp_client, "change_watchlist", {"action": "add", "ticker": "ZZDIPW"}))["data"]
            config_state["MCP_WRITES_ENABLED"] = False
            assert error_text(call(mcp_client, "undo_change", {"change_id": added["change_id"]})) == writes.NOT_ENABLED

    def test_an_unknown_change_id_is_not_undoable_while_either_switch_is_on(self, mcp_client, dip_on, config_state):
        assert error_text(call(mcp_client, "undo_change", {"change_id": "ABCDEFGHJK"})) == writes.NOT_UNDOABLE
        config_state.update(MCP_WRITES_ENABLED=True, MCP_DIP_RADAR_ENABLED=False)
        assert error_text(call(mcp_client, "undo_change", {"change_id": "ABCDEFGHJK"})) == writes.NOT_UNDOABLE
        config_state["MCP_WRITES_ENABLED"] = False
        assert error_text(call(mcp_client, "undo_change", {"change_id": "ABCDEFGHJK"})) == writes.NOT_ENABLED


class TestSettingsUndo:
    URL = "/api/mcp-writes/changes/{}/undo"

    def dash_undo(self, client, auth_cookies, change_id):
        return client.post(self.URL.format(change_id), headers=_plain(auth_cookies))

    def test_undoing_a_start_stops_it_with_every_switch_off(self, client, auth_cookies, mcp_client, watched, dip_on, config_state, remote_notifications):
        change_id = start(mcp_client)["change_id"]
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        config_state.update(MCP_WRITES_ENABLED=False, MCP_DIP_RADAR_ENABLED=False)
        remote_notifications.clear()
        response = self.dash_undo(client, auth_cookies, change_id)
        assert response.status_code == 200, response.text
        assert state()["active"] is False
        rows = {r["id"]: r for r in log_rows()}
        assert rows[change_id]["status"] == "undone"
        [undo_row] = [r for r in rows.values() if r["kind"] == "undo_dip_radar_start"]
        assert (undo_row["credential_kind"], undo_row["credential_id"], undo_row["undo_of"]) == ("dashboard", 0, change_id)
        assert remote_notifications[0]["text"] == f"You (Settings) undid a Dip Radar change on {TICKER}."

    def test_undoing_a_stop_of_an_operator_monitor_restores_it(self, client, auth_cookies, mcp_client, watched, dip_on):
        run_operator_monitor(offset=3)
        stopped = stop(mcp_client)
        assert self.dash_undo(client, auth_cookies, stopped["change_id"]).status_code == 200
        assert state() == {"active": True, "expire_date": day(3), "activated_by": "user"}

    def test_undoing_a_stop_is_not_held_to_the_monitor_cap(self, client, auth_cookies, mcp_client, watched, dip_on, limits):
        limits["dip_radar_monitors"] = 1
        start(mcp_client, TICKER)
        stopped = stop(mcp_client, TICKER)
        start(mcp_client, OTHER)
        assert self.dash_undo(client, auth_cookies, stopped["change_id"]).status_code == 200
        assert state(TICKER)["active"] is True

    def test_undoing_an_extension_restores_the_earlier_expiry(self, client, auth_cookies, mcp_client, watched, dip_on):
        start(mcp_client, days=2)
        extended = start(mcp_client, days=6)
        assert self.dash_undo(client, auth_cookies, extended["change_id"]).status_code == 200
        assert state()["expire_date"] == day(1)

    def test_an_undo_after_the_monitor_changed_is_refused(self, client, auth_cookies, mcp_client, watched, dip_on):
        change_id = start(mcp_client, days=2)["change_id"]
        IntradayBottomEngine().start_monitor(TICKER, day(9), USER_ACTIVATED_BY)
        response = self.dash_undo(client, auth_cookies, change_id)
        assert response.status_code == 409 and response.json()["message"] == writes.UNDO_STALE
        assert state()["expire_date"] == day(9)

    def test_the_rows_are_listed_under_the_dip_radar_filter_and_are_undoable(self, client, auth_cookies, mcp_client, watched, dip_on):
        started = start(mcp_client)
        stopped = stop(mcp_client)
        listed = client.get("/api/mcp-writes/changes?kind=dip_radar", headers=_plain(auth_cookies)).json()["changes"]
        assert {c["id"] for c in listed} == {started["change_id"], stopped["change_id"]}
        assert {c["id"]: c["undoable"] for c in listed}[stopped["change_id"]] is True
        undone = undo(mcp_client, stopped["change_id"])
        by_group = client.get("/api/mcp-writes/changes?kind=undo", headers=_plain(auth_cookies)).json()["changes"]
        assert [c["id"] for c in by_group] == [undone["change_id"]]
