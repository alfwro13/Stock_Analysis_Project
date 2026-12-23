"""The Recent Changes read route and the dashboard Undo route of MCP Write Access (rows left pending by an earlier version stay listed)."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from constants import MCP_WRITE_CHANGES_ROWS, MCP_WRITE_LIMIT_DEFAULTS
from db import mcp_keys as db_mcp_keys, mcp_write_log
from db.account_store import (
    add_watchlist_item, get_holding_price_limits_for_ticker, get_watchlist_account, get_watchlist_tickers,
    remove_watchlist_ticker, upsert_holding_price_limit,
)
from mcp_server import keys, writes

from .helpers import MCP_KEY, call, tool_data
from .test_oauth_server import remote, sql, tokens  # noqa: F401  remote is a fixture
from .test_remote_access import _plain

pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "watchlist_items", "holding_price_limits", "mcp_api_keys")

CHANGES = "/api/mcp-writes/changes"
TICKER = "ZZRECENT"
META = {"company_name": "Zz Recent Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}


def _stamp(**delta):
    return writes._stamp(datetime.now(timezone.utc) + timedelta(**delta))


def seed(row_id, kind="watchlist_add", status="executed", credential=("key", 1), created=None, expires=None, **extra):
    mcp_write_log.insert({
        "id": row_id, "kind": kind, "credential_kind": credential[0], "credential_id": credential[1], "ticker": TICKER,
        "expected": "{}", "proposed": "{}", "summary": f"summary {row_id}", "status": status,
        "created_at": created or _stamp(), "expires_at": expires or _stamp(minutes=10), **extra,
    })


def listed(client, auth_cookies, query=""):
    response = client.get(f"{CHANGES}{query}", headers=_plain(auth_cookies))
    assert response.status_code == 200, response.text
    return response.json()


def ids(payload):
    return [c["id"] for c in payload["changes"]]


class TestReadRoute:
    def test_it_needs_a_login(self, raw_client):
        assert raw_client.get(CHANGES).status_code in (302, 401, 403)

    def test_no_filter_lists_every_status_newest_first(self, client, auth_cookies):
        for i, status in enumerate(("pending", "executing", "executed", "undone", "refused", "failed")):
            seed(f"ROW{i}", status=status, created=_stamp(seconds=-100 + i), expires=_stamp(hours=1))
        payload = listed(client, auth_cookies)
        assert ids(payload) == [f"ROW{i}" for i in range(5, -1, -1)]
        assert payload["limit"] == MCP_WRITE_CHANGES_ROWS
        assert payload["status"] == "success"

    def test_status_filter_accepts_repeats(self, client, auth_cookies):
        seed("EXE", status="executed")
        seed("UND", status="undone")
        seed("REF", status="refused")
        assert ids(listed(client, auth_cookies, "?status=executed")) == ["EXE"]
        assert sorted(ids(listed(client, auth_cookies, "?status=executed&status=undone"))) == ["EXE", "UND"]

    def test_kind_filter_groups_kinds(self, client, auth_cookies):
        seed("ADD", kind="watchlist_add")
        seed("REM", kind="watchlist_remove")
        seed("TGT", kind="target_set")
        seed("UNA", kind="undo_watchlist_add")
        seed("UNT", kind="undo_target_set")
        assert sorted(ids(listed(client, auth_cookies, "?kind=watchlist"))) == ["ADD", "REM"]
        assert ids(listed(client, auth_cookies, "?kind=target")) == ["TGT"]
        assert sorted(ids(listed(client, auth_cookies, "?kind=undo"))) == ["UNA", "UNT"]

    def test_the_talk_filter_lists_only_talk_messages(self, client, auth_cookies):
        seed("TLK", kind="talk_message")
        seed("ADD", kind="watchlist_add")
        assert ids(listed(client, auth_cookies, "?kind=talk")) == ["TLK"]
        assert ids(listed(client, auth_cookies, "?kind=watchlist")) == ["ADD"]

    def test_a_talk_message_is_listed_without_an_undo(self, client, auth_cookies):
        seed("TLK", kind="talk_message")
        seed("FAILED", kind="talk_message", status="failed", failure_reason="send_failed")
        by_id = {c["id"]: c for c in listed(client, auth_cookies)["changes"]}
        assert by_id["TLK"]["undoable"] is False and by_id["TLK"]["status"] == "executed"
        assert by_id["FAILED"]["reason"] == "the message could not be sent"

    def test_the_settings_page_offers_the_talk_filter(self, client):
        assert '<option value="talk">Talk messages</option>' in client.get("/settings").text

    def test_the_research_filter_lists_only_research_rows_without_an_undo(self, client, auth_cookies):
        seed("RSR", kind="research_ticker")
        seed("ADD", kind="watchlist_add")
        assert ids(listed(client, auth_cookies, "?kind=research")) == ["RSR"]
        assert ids(listed(client, auth_cookies, "?kind=watchlist")) == ["ADD"]
        assert {c["id"]: c for c in listed(client, auth_cookies, "?kind=research")["changes"]}["RSR"]["undoable"] is False

    def test_the_settings_page_offers_the_research_filter(self, client):
        assert '<option value="research">Research</option>' in client.get("/settings").text

    def test_connection_filter_and_its_options(self, client, auth_cookies):
        seed("KEYROW", credential=("key", 1))
        seed("GRANT", credential=("oauth", 4))
        seed("DASH", credential=("dashboard", 0))
        assert ids(listed(client, auth_cookies, "?connection=oauth:4")) == ["GRANT"]
        assert ids(listed(client, auth_cookies, "?connection=dashboard:0")) == ["DASH"]
        values = {c["value"] for c in listed(client, auth_cookies)["connections"]}
        assert values == {"key:1", "oauth:4", "dashboard:0"}

    def test_a_row_left_pending_by_an_earlier_version_is_listed_but_not_filterable(self, client, auth_cookies):
        seed("OLD", status="pending", created=_stamp(minutes=-30), expires=_stamp(minutes=-20))
        by_id = {c["id"]: c for c in listed(client, auth_cookies)["changes"]}
        assert by_id["OLD"]["status"] == "pending" and by_id["OLD"]["undoable"] is False
        for status in ("pending", "expired"):
            assert client.get(f"{CHANGES}?status={status}", headers=_plain(auth_cookies)).status_code == 400

    def test_an_old_executing_row_is_shown_failed_as_interrupted(self, client, auth_cookies):
        seed("STUCK", status="executing", created=_stamp(minutes=-10), expires=_stamp(minutes=-5))
        seed("BUSY", status="executing")
        by_id = {c["id"]: c for c in listed(client, auth_cookies)["changes"]}
        assert by_id["STUCK"]["status"] == "failed" and by_id["STUCK"]["reason"] == "interrupted by a restart"
        assert by_id["BUSY"]["status"] == "executing" and by_id["BUSY"]["reason"] is None

    def test_a_cap_refused_row_shows_the_reason_text(self, client, auth_cookies):
        seed("CAPPED", status="refused", failure_reason="changes_per_day")
        seed("CHANGED", status="refused", failure_reason="state_changed")
        by_id = {c["id"]: c for c in listed(client, auth_cookies)["changes"]}
        assert by_id["CAPPED"]["reason"] == writes._REASON_TEXT["changes_per_day"] and by_id["CAPPED"]["reason"]
        assert by_id["CHANGED"]["reason"] == "the data changed while it was being made"

    def test_only_executed_undoable_kinds_are_undoable(self, client, auth_cookies):
        for kind in ("watchlist_add", "watchlist_remove", "target_set", "undo_watchlist_add", "undo_watchlist_remove", "undo_target_set"):
            seed(f"X-{kind}", kind=kind, status="executed")
        seed("UNDONE", status="undone")
        seed("PENDING", status="pending")
        by_id = {c["id"]: c["undoable"] for c in listed(client, auth_cookies)["changes"]}
        assert {i for i, ok in by_id.items() if ok} == {"X-watchlist_add", "X-watchlist_remove", "X-target_set"}

    def test_connection_labels(self, client, auth_cookies):
        live = keys.match(MCP_KEY)
        name = next(k["name"] for k in keys.list_keys() if k["id"] == live)
        seed("LIVE", credential=("key", live))
        seed("GONE", credential=("key", 999999))
        seed("GRANT", credential=("oauth", 7))
        seed("DASH", credential=("dashboard", 0))
        by_id = {c["id"]: c["connection"] for c in listed(client, auth_cookies)["changes"]}
        assert by_id["LIVE"] == f"key #{live} ({name})"
        assert by_id["GONE"] == "key #999999 (deleted)"
        assert by_id["GRANT"] == "remote grant #7"
        assert by_id["DASH"] == "Settings (you)"

    def test_rows_are_capped(self, client, auth_cookies):
        for i in range(MCP_WRITE_CHANGES_ROWS + 5):
            seed(f"BULK{i:03d}", created=_stamp(seconds=-1000 + i))
        payload = listed(client, auth_cookies)
        assert len(payload["changes"]) == MCP_WRITE_CHANGES_ROWS
        assert payload["changes"][0]["id"] == f"BULK{MCP_WRITE_CHANGES_ROWS + 4:03d}"

    def test_unknown_status_or_kind_is_400(self, client, auth_cookies):
        assert client.get(f"{CHANGES}?status=bogus", headers=_plain(auth_cookies)).status_code == 400
        assert client.get(f"{CHANGES}?status=executed&status=bogus", headers=_plain(auth_cookies)).status_code == 400
        assert client.get(f"{CHANGES}?kind=bogus", headers=_plain(auth_cookies)).status_code == 400

    @pytest.mark.parametrize("connection", ["key", "key:", "key:abc", "other:1", "key:1234567890", "key:1;x", "oauth:-1"])
    def test_a_bad_connection_is_422(self, client, auth_cookies, connection):
        assert client.get(CHANGES, params={"connection": connection}, headers=_plain(auth_cookies)).status_code == 422


@pytest.fixture
def fetches(monkeypatch):
    ran = []
    monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lambda ticker: dict(META))
    monkeypatch.setattr("mcp_server.writes.request_cache_refresh", lambda key, refresh: ran.append(key) or refresh())
    with patch("universe.profile_engine.update_single_profile"), patch("data_engine.fetch_and_save_single_ticker"), patch("data_engine.score_forensics_in_background"), patch("quant.quant_signals.QuantEngine"):
        yield ran


@pytest.fixture
def limits(monkeypatch):
    values = dict(MCP_WRITE_LIMIT_DEFAULTS)
    monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": values})
    return values


@pytest.fixture
def writes_on(fetches, limits):
    db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)


@pytest.fixture(autouse=True)
def _clean_watchlist():
    yield
    remove_watchlist_ticker(get_watchlist_account()["id"], TICKER)


@pytest.fixture
def price(monkeypatch):
    monkeypatch.setattr("mcp_server.writes._last_price", lambda ticker: (100.0, "USD"))


def mcp_change(client, tool, arguments):
    return tool_data(call(client, tool, arguments))["data"]


def add_change(client):
    return mcp_change(client, "change_watchlist", {"action": "add", "ticker": TICKER})


def remove_change(client):
    return mcp_change(client, "change_watchlist", {"action": "remove", "ticker": TICKER})


def undo_url(change_id):
    return f"{CHANGES}/{change_id}/undo"


def dash_undo(client, auth_cookies, change_id):
    return client.post(undo_url(change_id), headers=_plain(auth_cookies))


def write_rows(where="1 = 1", *args):
    return sql(f"SELECT * FROM mcp_write_log WHERE {where} ORDER BY created_at, id", *args)


class TestDashboardUndo:
    def test_a_talk_message_cannot_be_undone_from_settings(self, client, auth_cookies):
        seed("TLK", kind="talk_message")
        response = dash_undo(client, auth_cookies, "TLK")
        assert response.status_code == 409 and response.json()["message"] == writes.NOT_UNDOABLE
        assert write_rows("id = 'TLK'")[0]["status"] == "executed"

    def test_undoing_an_add_removes_the_ticker(self, client, auth_cookies, mcp_client, writes_on):
        change = add_change(mcp_client)
        response = dash_undo(client, auth_cookies, change["change_id"])
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "success" and body["change_id"] and "Undo the Watchlist addition" in body["summary"]
        assert TICKER not in get_watchlist_tickers()
        assert write_rows("id = ?", change["change_id"])[0]["status"] == "undone"
        [undo] = write_rows("kind = 'undo_watchlist_add'")
        assert undo["id"] == body["change_id"] and undo["status"] == "executed"
        assert (undo["credential_kind"], undo["credential_id"], undo["undo_of"]) == ("dashboard", 0, change["change_id"])

    def test_undoing_a_remove_re_adds_the_ticker_and_its_target(self, client, auth_cookies, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        add_change(mcp_client)
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5, high_limit=12.0)
        removed = remove_change(mcp_client)
        assert TICKER not in get_watchlist_tickers()
        assert dash_undo(client, auth_cookies, removed["change_id"]).status_code == 200
        assert TICKER in get_watchlist_tickers()
        assert get_holding_price_limits_for_ticker(TICKER)[wl] == {"low_limit": 9.5, "high_limit": 12.0}

    def test_undoing_a_target_change_restores_the_previous_limits(self, client, auth_cookies, mcp_client, writes_on, price):
        wl = get_watchlist_account()["id"]
        add_watchlist_item(wl, TICKER)
        upsert_holding_price_limit(wl, TICKER, low_limit=80.0, high_limit=120.0)
        change = mcp_change(mcp_client, "change_position_target", {"account": "watchlist", "ticker": TICKER, "low_limit": 90.0})
        assert get_holding_price_limits_for_ticker(TICKER)[wl]["low_limit"] == 90.0
        response = dash_undo(client, auth_cookies, change["change_id"])
        assert response.status_code == 200, response.text
        assert get_holding_price_limits_for_ticker(TICKER)[wl] == {"low_limit": 80.0, "high_limit": 120.0}
        assert write_rows("id = ?", change["change_id"])[0]["status"] == "undone"

    def test_it_works_with_every_write_flag_off(self, client, auth_cookies, mcp_client, writes_on, monkeypatch):
        change = add_change(mcp_client)
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": False, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        assert dash_undo(client, auth_cookies, change["change_id"]).status_code == 200
        assert TICKER not in get_watchlist_tickers()

    def test_a_second_undo_is_refused_and_changes_nothing(self, client, auth_cookies, mcp_client, writes_on):
        change = add_change(mcp_client)
        assert dash_undo(client, auth_cookies, change["change_id"]).status_code == 200
        rows_before = write_rows()
        second = dash_undo(client, auth_cookies, change["change_id"])
        assert second.status_code == 409
        assert second.json() == {"status": "error", "message": writes.NOT_UNDOABLE}
        assert write_rows() == rows_before

    def test_an_undo_after_a_manual_change_is_refused(self, client, auth_cookies, mcp_client, writes_on):
        wl = get_watchlist_account()["id"]
        change = add_change(mcp_client)
        upsert_holding_price_limit(wl, TICKER, low_limit=9.5)
        response = dash_undo(client, auth_cookies, change["change_id"])
        assert response.status_code == 409 and response.json()["message"] == writes.UNDO_STALE
        assert TICKER in get_watchlist_tickers()
        assert write_rows("id = ?", change["change_id"])[0]["status"] == "executed"
        assert write_rows("credential_kind = 'dashboard'") == []

    def test_an_unknown_id_is_refused(self, client, auth_cookies, writes_on):
        response = dash_undo(client, auth_cookies, "ABCDEFGHJK")
        assert response.status_code == 409 and response.json() == {"status": "error", "message": writes.NOT_UNDOABLE}

    def test_an_overlong_id_is_404(self, client, auth_cookies):
        assert dash_undo(client, auth_cookies, "A" * 33).status_code == 404

    def test_a_row_left_pending_by_an_earlier_version_cannot_be_undone(self, client, auth_cookies):
        seed("PEND", status="pending", expires=_stamp(minutes=5))
        assert dash_undo(client, auth_cookies, "PEND").status_code == 409

    def test_it_needs_a_login(self, raw_client):
        assert raw_client.post(undo_url("ABCDEFGHJK")).status_code in (302, 401, 403)

    def test_it_needs_the_csrf_token(self, raw_client, auth_cookies, writes_on, mcp_client):
        change = add_change(mcp_client)
        cookie = "; ".join(f"{k}={v}" for k, v in auth_cookies.items())
        response = raw_client.post(undo_url(change["change_id"]), headers={"Cookie": cookie})
        assert response.status_code == 403
        assert TICKER in get_watchlist_tickers()

    def test_it_needs_no_step_up(self, client, auth_cookies, mcp_client, writes_on):
        response = dash_undo(client, auth_cookies, add_change(mcp_client)["change_id"])
        assert response.status_code == 200 and "X-Step-Up-Required" not in response.headers

    def test_it_is_refused_while_a_restore_runs(self, client, auth_cookies, mcp_client, writes_on):
        change = add_change(mcp_client)
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            response = dash_undo(client, auth_cookies, change["change_id"])
        assert response.status_code == 409
        assert TICKER in get_watchlist_tickers()
        assert write_rows("id = ?", change["change_id"])[0]["status"] == "executed"

    def test_it_sends_one_notification_and_writes_one_audit_row_without_the_ticker(self, client, auth_cookies, mcp_client, writes_on, remote_notifications):
        change = add_change(mcp_client)
        remote_notifications.clear()
        sql("DELETE FROM mcp_audit_log WHERE mcp_method = 'dashboard'")
        response = dash_undo(client, auth_cookies, change["change_id"])
        assert response.status_code == 200
        [sent] = remote_notifications
        assert sent["text"].startswith("You (Settings) undid the Watchlist addition of ")
        rows = sql("SELECT credential_kind, mcp_method, mcp_name FROM mcp_audit_log WHERE mcp_method = 'dashboard'")
        assert rows == [{"credential_kind": "session", "mcp_method": "dashboard", "mcp_name": f"change undone: {response.json()['change_id']}"}]
        assert TICKER not in rows[0]["mcp_name"]

    def test_a_dashboard_undo_does_not_count_toward_the_keys_daily_cap(self, client, auth_cookies, mcp_client, writes_on):
        day = writes._day_start(writes._now())
        key_id = keys.match(MCP_KEY)
        change = add_change(mcp_client)
        before = mcp_write_log.counts("key", key_id, day)
        assert dash_undo(client, auth_cookies, change["change_id"]).status_code == 200
        assert mcp_write_log.counts("key", key_id, day) == before == (1, 1)
        assert mcp_write_log.counts("dashboard", 0, day) == (1, 0)

    def test_the_key_cannot_undo_a_change_already_undone_in_settings(self, client, auth_cookies, mcp_client, writes_on):
        change = add_change(mcp_client)
        assert dash_undo(client, auth_cookies, change["change_id"]).status_code == 200
        result = call(mcp_client, "undo_change", {"change_id": change["change_id"]}).json()["result"]
        assert result["isError"] is True and writes.NOT_UNDOABLE in result["content"][0]["text"]

    def test_the_undone_change_and_its_undo_show_in_the_list(self, client, auth_cookies, mcp_client, writes_on):
        change = add_change(mcp_client)
        undo = dash_undo(client, auth_cookies, change["change_id"]).json()
        by_id = {c["id"]: c for c in listed(client, auth_cookies)["changes"]}
        assert by_id[change["change_id"]]["status"] == "undone" and by_id[change["change_id"]]["undoable"] is False
        assert by_id[undo["change_id"]]["connection"] == "Settings (you)" and by_id[undo["change_id"]]["undoable"] is False
