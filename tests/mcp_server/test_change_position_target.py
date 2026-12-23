"""Position Target changes through change_position_target and undo_change."""
import json
from unittest.mock import patch

import pytest

from constants import MCP_TARGET_PRICE_MAX, MCP_WRITE_LIMIT_DEFAULTS
from db import mcp_keys as db_mcp_keys
from db.account_store import (
    add_transaction, add_watchlist_item, create_account, get_holding_price_limits_for_ticker,
    get_watchlist_account, soft_delete_account, upsert_holding_price_limit,
)
from db.database import get_connection
from mcp_server import keys, writes

from .helpers import MCP_KEY, call, error_text, tool_data

pytestmark = pytest.mark.restore_tables(
    "watchlist_items", "holding_price_limits", "watchlist_target_changes", "mcp_api_keys", "accounts", "account_transactions",
    "account_performance_cache", "account_value_history", "account_value_history_currency",
)

TICKER = "ZZTARGET"
OTHER = "ZZTARGETB"
PRICE = 100.0


@pytest.fixture
def limits(monkeypatch):
    values = dict(MCP_WRITE_LIMIT_DEFAULTS)
    monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": True, "MCP_WRITE_LIMITS": values})
    return values


@pytest.fixture
def writes_on(limits):
    db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)


@pytest.fixture
def price(monkeypatch):
    """The cached price the plausibility check reads; a test edits price['value'] (None = nothing cached)."""
    state = {"value": PRICE, "currency": "USD"}
    monkeypatch.setattr("mcp_server.writes._last_price", lambda ticker: (state["value"], state["currency"]))
    return state


@pytest.fixture
def watched(price):
    wl = get_watchlist_account()["id"]
    add_watchlist_item(wl, TICKER)
    yield wl
    conn = get_connection()
    try:
        conn.execute("DELETE FROM watchlist_items WHERE ticker IN (?, ?)", (TICKER, OTHER))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def held(price):
    account_id = create_account("Target Test Account", "USD")
    add_transaction(account_id, "Buy", "2026-01-05", ticker=TICKER, currency="USD", quantity=10, unit_price=90, exchange_rate=1.0)
    return account_id


def sell_all(account_id):
    add_transaction(account_id, "Sell", "2026-02-05", ticker=TICKER, currency="USD", quantity=10, unit_price=95, exchange_rate=1.0)


def change(client, account, ticker=TICKER, **arguments):
    return tool_data(call(client, "change_position_target", {"account": account, "ticker": ticker, **arguments}))["data"]


def refusal(client, account, ticker=TICKER, **arguments):
    return error_text(call(client, "change_position_target", {"account": account, "ticker": ticker, **arguments}))


def undo(client, change_id):
    return tool_data(call(client, "undo_change", {"change_id": change_id}))["data"]


def stored(account_id, ticker=TICKER):
    return get_holding_price_limits_for_ticker(ticker).get(account_id)


def log_rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_write_log ORDER BY created_at, id")]
    finally:
        conn.close()


class TestGates:
    def test_changes_are_off_by_default(self, mcp_client, watched):
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.NOT_ENABLED
        assert log_rows() == []
        assert stored(watched) is None

    def test_the_global_switch_alone_is_not_enough(self, mcp_client, watched, limits):
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.NOT_ENABLED

    def test_the_key_flag_alone_is_not_enough(self, mcp_client, watched, monkeypatch):
        monkeypatch.setattr("mcp_server.writes.load_config", lambda: {"MCP_WRITES_ENABLED": False, "MCP_WRITE_LIMITS": dict(MCP_WRITE_LIMIT_DEFAULTS)})
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.NOT_ENABLED
        assert stored(watched) is None

    def test_turning_the_flag_off_stops_further_changes(self, mcp_client, writes_on, watched):
        change(mcp_client, "watchlist", low_limit=90.0)
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), False)
        assert refusal(mcp_client, "watchlist", high_limit=110.0) == writes.NOT_ENABLED
        assert stored(watched) == {"low_limit": 90.0, "high_limit": None}

    def test_another_credential_cannot_undo_it(self, mcp_client, writes_on, watched):
        change_id = change(mcp_client, "watchlist", low_limit=90.0)["change_id"]
        other = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(other["id"], True)
        assert error_text(call(mcp_client, "undo_change", {"change_id": change_id}, key=other["key"])) == writes.NOT_UNDOABLE
        assert stored(watched)["low_limit"] == 90.0


class TestResult:
    def test_the_change_is_made_at_once_and_the_answer_says_what_happened(self, mcp_client, writes_on, watched):
        upsert_holding_price_limit(watched, TICKER, low_limit=80.0, high_limit=120.0)
        result = change(mcp_client, "watchlist", low_limit=90.0)
        assert stored(watched) == {"low_limit": 90.0, "high_limit": 120.0}
        assert result["status"] == "executed" and result["kind"] == "target_set"
        assert result["previous"] == {"low_limit": 80.0, "high_limit": 120.0} and result["new"] == {"low_limit": 90.0, "high_limit": 120.0}
        assert result["summary"].startswith(f"Position Target of {TICKER} in the Watchlist: set the low target to")
        assert result["undo"] == writes.UNDO_HINT and len(result["change_id"]) == 10
        [row] = log_rows()
        assert row["id"] == result["change_id"] and row["status"] == "executed" and row["account_id"] == watched

    def test_no_proposal_fields_are_returned(self, mcp_client, writes_on, watched):
        result = change(mcp_client, "watchlist", low_limit=90.0)
        assert not {"proposal_id", "expires_at", "current", "proposed", "instruction"} & set(result)

    def test_the_ticker_is_upper_cased(self, mcp_client, writes_on, watched):
        assert change(mcp_client, "watchlist", TICKER.lower(), low_limit=90.0)["summary"].split()[3] == TICKER

    def test_a_pence_quote_is_shown_in_both_units(self, mcp_client, writes_on, watched, price):
        price.update(value=10000.0, currency="GBp")
        assert "9,850.00 GBp (£98.50)" in change(mcp_client, "watchlist", low_limit=9850.0)["summary"]

    def test_the_audit_log_never_holds_the_ticker(self, mcp_client, writes_on, watched):
        change(mcp_client, "watchlist", low_limit=90.0)
        conn = get_connection()
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM mcp_audit_log WHERE mcp_name = 'change_position_target'")]
        finally:
            conn.close()
        assert len(rows) == 1 and TICKER not in json.dumps(rows)

    def test_a_retried_identical_change_is_refused_as_unchanged(self, mcp_client, writes_on, watched):
        change(mcp_client, "watchlist", low_limit=90.0)
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.TARGET_UNCHANGED
        assert len(log_rows()) == 1


class TestRefusals:
    def test_nothing_to_change(self, mcp_client, writes_on, watched):
        assert refusal(mcp_client, "watchlist") == writes.TARGET_NOTHING
        assert refusal(mcp_client, "watchlist", clear=[]) == writes.TARGET_NOTHING

    def test_set_and_clear_of_the_same_limit(self, mcp_client, writes_on, watched):
        assert refusal(mcp_client, "watchlist", low_limit=90.0, clear=["low"]) == writes.TARGET_SET_AND_CLEAR
        assert log_rows() == []

    def test_setting_one_limit_while_clearing_the_other_is_allowed(self, mcp_client, writes_on, watched):
        upsert_holding_price_limit(watched, TICKER, high_limit=120.0)
        result = change(mcp_client, "watchlist", low_limit=90.0, clear=["high"])
        assert result["new"] == {"low_limit": 90.0, "high_limit": None}

    def test_a_no_op(self, mcp_client, writes_on, watched):
        upsert_holding_price_limit(watched, TICKER, low_limit=90.0)
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.TARGET_UNCHANGED
        assert refusal(mcp_client, "watchlist", clear=["high"]) == writes.TARGET_UNCHANGED

    @pytest.mark.parametrize("low,high", [(110.0, 100.0), (100.0, 100.0)])
    def test_low_not_below_high(self, mcp_client, writes_on, watched, low, high):
        assert refusal(mcp_client, "watchlist", low_limit=low, high_limit=high) == writes.TARGET_ORDER

    def test_a_low_above_the_stored_high(self, mcp_client, writes_on, watched):
        upsert_holding_price_limit(watched, TICKER, high_limit=100.0)
        assert refusal(mcp_client, "watchlist", low_limit=100.0) == writes.TARGET_ORDER

    @pytest.mark.parametrize("field,value", [("low_limit", 10000.0), ("high_limit", 10000.0), ("low_limit", 9.0), ("high_limit", 1001.0)])
    def test_an_implausible_limit(self, mcp_client, writes_on, watched, field, value):
        assert refusal(mcp_client, "watchlist", **{field: value}) == writes.TARGET_IMPLAUSIBLE
        assert log_rows() == []

    @pytest.mark.parametrize("field,value", [("low_limit", 10.0), ("high_limit", 1000.0)])
    def test_the_band_edges_are_inside(self, mcp_client, writes_on, watched, field, value):
        assert change(mcp_client, "watchlist", **{field: value})["kind"] == "target_set"

    def test_pence_entered_as_pounds_is_refused(self, mcp_client, writes_on, watched, price):
        price.update(value=10000.0, currency="GBp")
        assert refusal(mcp_client, "watchlist", low_limit=98.5) == writes.TARGET_IMPLAUSIBLE

    def test_no_cached_price_accepts_with_a_note(self, mcp_client, writes_on, watched, price):
        price.update(value=None, currency=None)
        summary = change(mcp_client, "watchlist", low_limit=123456.0)["summary"]
        assert "No price is cached" in summary and "plausibility check was skipped" in summary

    def test_a_clear_needs_no_price_note(self, mcp_client, writes_on, watched, price):
        upsert_holding_price_limit(watched, TICKER, low_limit=90.0)
        price.update(value=None, currency=None)
        assert "skipped" not in change(mcp_client, "watchlist", clear=["low"])["summary"]

    def test_a_refusal_changes_nothing(self, mcp_client, writes_on, watched, remote_notifications):
        assert refusal(mcp_client, "watchlist", low_limit=110.0, high_limit=100.0) == writes.TARGET_ORDER
        assert log_rows() == [] and remote_notifications == [] and stored(watched) is None

    def test_a_ticker_not_held_or_watched(self, mcp_client, writes_on, watched, held):
        assert refusal(mcp_client, "watchlist", OTHER, low_limit=90.0) == "Ticker is not held in or watched by this account."
        assert refusal(mcp_client, f"acct:{held}", OTHER, low_limit=90.0) == "Ticker is not held in or watched by this account."

    def test_a_ticker_held_elsewhere_is_not_known_to_the_watchlist(self, mcp_client, writes_on, held):
        assert refusal(mcp_client, "watchlist", low_limit=90.0) == "Ticker is not held in or watched by this account."

    def test_a_sold_out_position(self, mcp_client, writes_on, held):
        sell_all(held)
        assert refusal(mcp_client, f"acct:{held}", low_limit=90.0) == "Ticker is not held in or watched by this account."

    def test_a_pension_account(self, mcp_client, writes_on, price):
        pension = create_account("Pension Test", "GBP", account_type="Pension", pension_start_date="2026-01-01", opening_balance_units=1.0)
        text = refusal(mcp_client, f"acct:{pension}", low_limit=90.0)
        assert text.startswith("Unknown account. Valid values: watchlist")
        assert f"acct:{pension}" not in text.split("Valid values:")[1]

    @pytest.mark.parametrize("account", ["acct:999999", "nonsense", "", "acct:abc"])
    def test_an_unknown_account(self, mcp_client, writes_on, watched, account):
        text = refusal(mcp_client, account, low_limit=90.0)
        assert text.startswith("Unknown account. Valid values: watchlist")

    def test_a_deleted_account(self, mcp_client, writes_on, held):
        soft_delete_account(held)
        assert refusal(mcp_client, f"acct:{held}", low_limit=90.0).startswith("Unknown account. Valid values:")

    def test_the_valid_values_list_trading_accounts(self, mcp_client, writes_on, held):
        assert f"acct:{held}" in refusal(mcp_client, "acct:999999", low_limit=90.0)

    @pytest.mark.parametrize("value", [0, -1, -0.01, MCP_TARGET_PRICE_MAX + 1, "nan", "inf", "-inf"])
    def test_a_limit_that_fails_validation(self, mcp_client, writes_on, watched, value):
        response = call(mcp_client, "change_position_target", {"account": "watchlist", "ticker": TICKER, "low_limit": value})
        assert response.status_code == 200
        body = response.json()
        assert "error" in body or body["result"]["isError"] is True
        assert log_rows() == [] and stored(watched) is None

    @pytest.mark.parametrize("ticker", ["", "../etc", "a b", "PENSION-1", "TBILL-4", "X" * 80])
    def test_a_ticker_that_cannot_be_stored(self, mcp_client, writes_on, watched, ticker):
        response = call(mcp_client, "change_position_target", {"account": "watchlist", "ticker": ticker, "low_limit": 90.0})
        body = response.json()
        assert "error" in body or body["result"]["isError"] is True
        assert log_rows() == []

    def test_clear_takes_only_low_or_high(self, mcp_client, writes_on, watched):
        response = call(mcp_client, "change_position_target", {"account": "watchlist", "ticker": TICKER, "clear": ["both"]})
        body = response.json()
        assert "error" in body or body["result"]["isError"] is True


class TestExecution:
    def test_a_low_limit_on_a_watchlist_ticker(self, mcp_client, writes_on, watched, remote_notifications):
        result = change(mcp_client, "watchlist", low_limit=90.0)
        assert stored(watched) == {"low_limit": 90.0, "high_limit": None}
        [row] = log_rows()
        assert row["status"] == "executed" and row["kind"] == "target_set" and row["executed_at"]
        assert json.loads(row["previous_state"]) == {"low_limit": None, "high_limit": None}
        assert json.loads(row["new_state"]) == {"low_limit": 90.0, "high_limit": None}
        assert result["change_id"] == row["id"]

    def test_both_limits_on_a_trading_holding(self, mcp_client, writes_on, held):
        result = change(mcp_client, f"acct:{held}", low_limit=80.0, high_limit=120.0)
        assert result["summary"].startswith(f"Position Target of {TICKER} in Target Test Account:")
        assert stored(held) == {"low_limit": 80.0, "high_limit": 120.0}
        assert log_rows()[0]["account_id"] == held

    def test_clearing_one_limit_keeps_the_other(self, mcp_client, writes_on, held):
        upsert_holding_price_limit(held, TICKER, low_limit=80.0, high_limit=120.0)
        result = change(mcp_client, f"acct:{held}", clear=["low"])
        assert "clear the low target" in result["summary"]
        assert stored(held) == {"low_limit": None, "high_limit": 120.0}

    def test_a_target_change_does_not_touch_other_accounts(self, mcp_client, writes_on, watched, held):
        upsert_holding_price_limit(held, TICKER, low_limit=70.0)
        change(mcp_client, "watchlist", low_limit=90.0)
        assert stored(held) == {"low_limit": 70.0, "high_limit": None}

    def test_one_notification_with_only_validated_text(self, mcp_client, writes_on, remote_notifications):
        account_id = create_account("Evil\nName\x07 <b>x</b>", "USD")
        add_transaction(account_id, "Buy", "2026-01-05", ticker=TICKER, currency="USD", quantity=10, unit_price=90, exchange_rate=1.0)
        change(mcp_client, f"acct:{account_id}", low_limit=80.0, high_limit=120.0)
        [sent] = remote_notifications
        assert sent["source"] == "mcp_write_alert" and sent["type"] == "MCP Write Access"
        assert sent["text"].startswith("key #") and f"changed the Position Target of {TICKER} in " in sent["text"]
        assert "low unset -> " in sent["text"] and "high unset -> " in sent["text"]
        assert "\n" not in sent["text"] and "\x07" not in sent["text"]

    def test_a_pence_change_is_notified_in_both_units(self, mcp_client, writes_on, watched, price, remote_notifications):
        price.update(value=10000.0, currency="GBp")
        change(mcp_client, "watchlist", low_limit=9850.0)
        assert "9,850.00 GBp (£98.50)" in remote_notifications[0]["text"]

    def test_a_failed_write_leaves_the_target_untouched_and_hides_the_exception(self, mcp_client, writes_on, watched, monkeypatch, remote_notifications):
        monkeypatch.setattr("mcp_server.writes.set_position_target", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret-path /etc/shadow")))
        text = refusal(mcp_client, "watchlist", low_limit=90.0)
        assert text == writes.FAILED and "shadow" not in text
        assert stored(watched) is None and remote_notifications == []
        assert log_rows()[0]["status"] == "failed" and log_rows()[0]["failure_reason"] == "write_failed"

    def test_a_restore_in_progress_writes_nothing(self, mcp_client, writes_on, watched):
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            assert refusal(mcp_client, "watchlist", low_limit=90.0) == writes.RESTORING
        assert stored(watched) is None and log_rows() == []


class TestUndo:
    def test_undo_restores_the_previous_values(self, mcp_client, writes_on, watched, remote_notifications):
        upsert_holding_price_limit(watched, TICKER, low_limit=80.0, high_limit=120.0)
        made = change(mcp_client, "watchlist", low_limit=90.0)
        result = undo(mcp_client, made["change_id"])
        assert result["status"] == "executed" and result["kind"] == "undo_target_set"
        assert result["summary"].startswith("Undo the Position Target change of ")
        assert stored(watched) == {"low_limit": 80.0, "high_limit": 120.0}
        original = [r for r in log_rows() if r["id"] == made["change_id"]][0]
        assert original["status"] == "undone"
        undone = [r for r in log_rows() if r["kind"] == "undo_target_set"][0]
        assert undone["account_id"] == watched and undone["undo_of"] == made["change_id"] and undone["status"] == "executed"
        assert "undid a change to the Position Target of" in remote_notifications[-1]["text"]

    def test_undoing_a_set_from_nothing_clears_it(self, mcp_client, writes_on, held):
        made = change(mcp_client, f"acct:{held}", low_limit=80.0, high_limit=120.0)
        undo(mcp_client, made["change_id"])
        assert stored(held) == {"low_limit": None, "high_limit": None}

    def test_undoing_a_clear_puts_the_limit_back(self, mcp_client, writes_on, held):
        upsert_holding_price_limit(held, TICKER, low_limit=80.0, high_limit=120.0)
        made = change(mcp_client, f"acct:{held}", clear=["high"])
        undo(mcp_client, made["change_id"])
        assert stored(held) == {"low_limit": 80.0, "high_limit": 120.0}

    def test_a_change_can_be_undone_once(self, mcp_client, writes_on, watched):
        made = change(mcp_client, "watchlist", low_limit=90.0)
        undo(mcp_client, made["change_id"])
        assert error_text(call(mcp_client, "undo_change", {"change_id": made["change_id"]})) == writes.NOT_UNDOABLE

    def test_an_undo_after_a_manual_change_is_refused_and_logged(self, mcp_client, writes_on, watched):
        made = change(mcp_client, "watchlist", low_limit=90.0)
        upsert_holding_price_limit(watched, TICKER, low_limit=95.0)
        assert error_text(call(mcp_client, "undo_change", {"change_id": made["change_id"]})) == writes.UNDO_STALE
        assert stored(watched)["low_limit"] == 95.0
        assert [r for r in log_rows() if r["id"] == made["change_id"]][0]["status"] == "executed"

    def test_another_credential_cannot_undo(self, mcp_client, writes_on, watched):
        made = change(mcp_client, "watchlist", low_limit=90.0)
        other = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(other["id"], True)
        assert error_text(call(mcp_client, "undo_change", {"change_id": made["change_id"]}, key=other["key"])) == writes.NOT_UNDOABLE


class TestCaps:
    def test_a_target_change_does_not_count_toward_adds_per_day(self, mcp_client, writes_on, watched, limits, monkeypatch):
        monkeypatch.setattr("accounts.accounts_engine.resolve_watchlist_metadata", lambda ticker: {})
        limits["adds_per_day"] = 0
        assert change(mcp_client, "watchlist", low_limit=90.0)["status"] == "executed"
        assert refusal_watchlist_add(mcp_client) == writes._CAP_TEXT["adds_per_day"]

    def test_the_daily_change_cap_applies(self, mcp_client, writes_on, watched, limits):
        limits["changes_per_day"] = 1
        change(mcp_client, "watchlist", low_limit=90.0)
        assert refusal(mcp_client, "watchlist", high_limit=110.0) == writes._CAP_TEXT["changes_per_day"]
        assert stored(watched) == {"low_limit": 90.0, "high_limit": None}


def refusal_watchlist_add(client):
    return error_text(call(client, "change_watchlist", {"action": "add", "ticker": OTHER}))


def change_log():
    conn = get_connection()
    try:
        return [(r["kind"], r["account_id"], r["old_low"], r["old_high"], r["new_low"], r["new_high"], r["source"]) for r in conn.execute("SELECT * FROM watchlist_target_changes WHERE ticker = ? ORDER BY id", (TICKER,))]
    finally:
        conn.close()


class TestChangeLog:
    def test_a_target_change_and_its_undo_are_logged_as_mcp(self, mcp_client, writes_on, watched):
        before = len(change_log())
        made = change(mcp_client, "watchlist", low_limit=90.0, high_limit=120.0)
        assert change_log()[before:] == [("target_set", watched, None, None, 90.0, 120.0, "mcp")]
        undo(mcp_client, made["change_id"])
        assert change_log()[before + 1:] == [("target_clear", watched, 90.0, 120.0, None, None, "mcp")]

    def test_a_refused_change_logs_nothing(self, mcp_client, writes_on, watched):
        before = len(change_log())
        refusal(mcp_client, "watchlist", low_limit=110.0, high_limit=100.0)
        assert len(change_log()) == before
