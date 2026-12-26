from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from accounts import treasury_bill_engine as tbe
from db import account_store
from db.database import create_account, get_account, get_connection, get_transactions, soft_delete_account

pytestmark = pytest.mark.restore_tables("account_transactions", "account_value_history", "account_value_history_currency", "scheduler_run_log", "system_notifications", "treasury_bills")


@pytest.mark.db
def test_buy_treasury_bill_creates_unique_ticker_and_spends_cash():
    aid = create_account("TBillAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 996.16, "2026-07-29")
    assert "bill_id" in result
    assert result["ticker"] == f"TBILL-{result['txn_id']}"

    acc = get_account(aid)
    from accounts.accounts_engine import cash_balance
    assert cash_balance(aid) == pytest.approx(2000.0 - 996.16)


@pytest.mark.db
def test_buy_treasury_bill_rejects_non_trading_account():
    aid = create_account("TBillHouseAcc", "GBP", account_type="House")
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 996.16, "2026-07-29")
    assert "error" in result


@pytest.mark.db
def test_buy_treasury_bill_rejects_purchase_price_above_face_value():
    aid = create_account("TBillBadPriceAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 1000.0, "2026-07-29")
    assert "error" in result


@pytest.mark.db
def test_buy_treasury_bill_rejects_maturity_before_purchase():
    aid = create_account("TBillBadDateAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-29", 1000.0, 996.16, "2026-07-01")
    assert "error" in result


def test_accreted_price_at_purchase_mid_and_maturity():
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    assert tbe.accreted_price(bill, "2026-07-01") == pytest.approx(996.16)
    assert tbe.accreted_price(bill, "2026-07-29") == pytest.approx(1000.0)
    assert tbe.accreted_price(bill, "2026-07-15") == pytest.approx(998.079, abs=0.01)


def test_accreted_price_clamps_past_maturity():
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    assert tbe.accreted_price(bill, "2026-09-01") == pytest.approx(1000.0)


def test_daily_accretion_change_one_day_after_purchase():
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    daily_increment = (1000.0 - 996.16) / 28
    change, change_pct = tbe.daily_accretion_change(bill, "2026-07-02")
    assert change == pytest.approx(daily_increment)
    assert change_pct == pytest.approx(daily_increment / 996.16 * 100)


def test_daily_accretion_change_on_purchase_day_is_zero():
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    change, change_pct = tbe.daily_accretion_change(bill, "2026-07-01")
    assert change == pytest.approx(0.0, abs=1e-9)
    assert change_pct == pytest.approx(0.0, abs=1e-9)


def test_daily_accretion_change_day_after_maturity_is_zero():
    # Maturity day itself still shows a normal increment; only elapsed > total_days gets clamped.
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    change, change_pct = tbe.daily_accretion_change(bill, "2026-07-30")
    assert change == pytest.approx(0.0, abs=1e-9)
    assert change_pct == pytest.approx(0.0, abs=1e-9)


def test_daily_accretion_change_well_past_maturity_is_zero():
    bill = {"purchase_price": 996.16, "face_value": 1000.0,
            "purchase_date": "2026-07-01", "maturity_date": "2026-07-29"}
    change, change_pct = tbe.daily_accretion_change(bill, "2026-09-01")
    assert change == pytest.approx(0.0, abs=1e-9)
    assert change_pct == pytest.approx(0.0, abs=1e-9)


def test_estimate_face_value_matches_hand_computed_example():
    # £500 paid, 3.72% indicative YTM, 28-day window (09/07 -> 06/08) -> ~£501.43 estimated redemption.
    est = tbe.estimate_face_value(500.0, 3.72, "2026-07-09", "2026-08-06")
    assert est == pytest.approx(500.0 * (1 + 0.0372 * 28 / 365))
    assert est == pytest.approx(501.4268, abs=0.001)


def test_estimate_face_value_zero_or_negative_window_returns_purchase_price():
    assert tbe.estimate_face_value(500.0, 3.72, "2026-07-09", "2026-07-09") == 500.0
    assert tbe.estimate_face_value(500.0, 3.72, "2026-07-09", "2026-07-01") == 500.0


@pytest.mark.db
def test_buy_treasury_bill_stores_indicative_ytm_for_later_display():
    aid = create_account("TBillYTMAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-09", 501.43, 500.0, "2026-08-06", indicative_ytm=3.72)
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["indicative_ytm"] == pytest.approx(3.72)


@pytest.mark.db
def test_buy_treasury_bill_indicative_ytm_is_optional():
    aid = create_account("TBillNoYTMAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-09", 501.43, 500.0, "2026-08-06")
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["indicative_ytm"] is None


@pytest.mark.db
def test_buy_treasury_bill_with_indicative_ytm_needs_confirmation():
    aid = create_account("TBillNeedsConfirmAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-09", 501.43, 500.0, "2026-08-06", indicative_ytm=3.72)
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["ytm_confirmed"] == 0


@pytest.mark.db
def test_buy_treasury_bill_without_indicative_ytm_needs_no_confirmation():
    aid = create_account("TBillNoConfirmNeededAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-09", 501.43, 500.0, "2026-08-06")
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["ytm_confirmed"] == 1


@pytest.mark.db
def test_bills_pending_ytm_confirmation_excludes_future_start_dates():
    aid = create_account("TBillFutureStartAcc", "GBP", initial_cash=2000.0)
    today = datetime.now(timezone.utc).date()
    start = (today + timedelta(days=1)).isoformat()
    maturity = (today + timedelta(days=29)).isoformat()
    tbe.buy_treasury_bill(aid, start, 1000.0, 990.0, maturity, indicative_ytm=3.5)
    assert tbe.bills_pending_ytm_confirmation(aid) == []


@pytest.mark.db
def test_bills_pending_ytm_confirmation_includes_started_unconfirmed_bill():
    aid = create_account("TBillStartedAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 501.43, 500.0, "2026-07-29", indicative_ytm=3.72)
    pending = tbe.bills_pending_ytm_confirmation(aid)
    assert len(pending) == 1
    assert pending[0]["id"] == result["bill_id"]


@pytest.mark.db
def test_confirm_ytm_with_real_rate_recomputes_face_value_and_clears_pending():
    aid = create_account("TBillConfirmRealAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 501.43, 500.0, "2026-07-29", indicative_ytm=3.72)

    outcome = tbe.confirm_ytm(result["bill_id"], confirmed_ytm=4.0)
    assert outcome["indicative_ytm"] == 4.0
    assert outcome["face_value"] == pytest.approx(tbe.estimate_face_value(500.0, 4.0, "2026-07-01", "2026-07-29"), abs=0.01)

    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["ytm_confirmed"] == 1
    assert bill["indicative_ytm"] == 4.0
    assert tbe.bills_pending_ytm_confirmation(aid) == []


@pytest.mark.db
def test_confirm_ytm_keep_estimate_leaves_values_unchanged():
    aid = create_account("TBillKeepEstimateAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 501.43, 500.0, "2026-07-29", indicative_ytm=3.72)

    outcome = tbe.confirm_ytm(result["bill_id"])
    assert outcome["indicative_ytm"] == pytest.approx(3.72)
    assert outcome["face_value"] == pytest.approx(501.43)

    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["ytm_confirmed"] == 1
    assert bill["face_value"] == pytest.approx(501.43)
    assert tbe.bills_pending_ytm_confirmation(aid) == []


@pytest.mark.db
def test_confirm_ytm_accepts_direct_face_value_override():
    aid = create_account("TBillDirectFaceValueAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 501.43, 500.0, "2026-07-29", indicative_ytm=3.72)

    outcome = tbe.confirm_ytm(result["bill_id"], face_value=502.00)
    assert outcome["face_value"] == 502.00
    # indicative_ytm is left as the prior estimate when only face_value is supplied directly.
    assert outcome["indicative_ytm"] == pytest.approx(3.72)

    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["face_value"] == 502.00


@pytest.mark.db
def test_confirm_ytm_rejects_face_value_not_exceeding_purchase_price():
    aid = create_account("TBillEditBadFaceValueAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 501.43, 500.0, "2026-07-29", indicative_ytm=3.72)

    outcome = tbe.confirm_ytm(result["bill_id"], face_value=499.0)
    assert "error" in outcome
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["face_value"] == pytest.approx(501.43)


@pytest.mark.db
def test_confirm_ytm_on_matured_bill_corrects_sell_transaction_and_cash():
    """Regression guard for the flagged edge case: editing a bill's valuation after it has already
    matured must correct the posted maturity Sell too, not just the treasury_bills row, otherwise
    the account's cash balance would silently disagree with the corrected face value."""
    from accounts.accounts_engine import cash_balance
    from db.database import get_transaction

    aid = create_account("TBillEditMaturedAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-05-01", 501.43, 500.0, "2026-05-29", indicative_ytm=3.72)
    tbe.sweep_matured_bills()
    assert cash_balance(aid) == pytest.approx(2000.0 - 500.0 + 501.43)

    outcome = tbe.confirm_ytm(result["bill_id"], confirmed_ytm=4.0)
    corrected_face_value = outcome["face_value"]
    assert corrected_face_value != pytest.approx(501.43)

    assert cash_balance(aid) == pytest.approx(2000.0 - 500.0 + corrected_face_value)
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["status"] == "Matured"
    assert bill["face_value"] == pytest.approx(corrected_face_value)
    sell_txn = get_transaction(bill["maturity_txn_id"])
    assert sell_txn["unit_price"] == pytest.approx(corrected_face_value)


@pytest.mark.db
def test_two_concurrent_bills_do_not_blend_cost_basis():
    """Regression guard: concurrently-held bills must get different tickers so
    _ledger_for_account never averages their discount prices together."""
    aid = create_account("TBillConcurrentAcc", "GBP", initial_cash=5000.0)
    r1 = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 996.16, "2026-07-29")
    r2 = tbe.buy_treasury_bill(aid, "2026-07-08", 2000.0, 1990.00, "2026-08-05")
    assert r1["ticker"] != r2["ticker"]

    from accounts.accounts_engine import holdings_with_market_value
    holdings = {h["ticker"]: h for h in holdings_with_market_value(aid)}
    assert holdings[r1["ticker"]]["buy_price"] == pytest.approx(996.16)
    assert holdings[r2["ticker"]]["buy_price"] == pytest.approx(1990.00)


@pytest.mark.db
def test_current_price_map_dispatches_tbill_ticker_to_accretion():
    from accounts.accounts_engine import current_price_map
    aid = create_account("TBillPriceMapAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 996.16, "2026-07-29")
    priced = current_price_map([result["ticker"]])
    assert result["ticker"] in priced
    price, currency = priced[result["ticker"]]
    assert 996.16 <= price <= 1000.0
    assert currency == "GBP"


@pytest.mark.db
def test_sweep_matured_bills_closes_position_and_credits_cash():
    aid = create_account("TBillSweepAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29")

    tbe.sweep_matured_bills()

    from accounts.accounts_engine import cash_balance, holdings_with_market_value
    assert cash_balance(aid) == pytest.approx(2000.0 - 996.16 + 1000.0)
    open_tickers = {h["ticker"] for h in holdings_with_market_value(aid)}
    assert result["ticker"] not in open_tickers

    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["status"] == "Matured"
    assert bill["maturity_txn_id"] is not None


@pytest.mark.db
def test_sweep_matured_bills_is_idempotent():
    aid = create_account("TBillSweepIdempotentAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29")
    tbe.sweep_matured_bills()
    bill_after_first_sweep = tbe.get_treasury_bill(result["bill_id"])
    tbe.sweep_matured_bills()
    bill_after_second_sweep = tbe.get_treasury_bill(result["bill_id"])
    # A second sweep must not post a duplicate maturity transaction for an already-matured bill.
    assert bill_after_first_sweep["maturity_txn_id"] == bill_after_second_sweep["maturity_txn_id"]


@pytest.mark.db
def test_sweep_matured_bills_fires_reminder_notification_when_auto_reinvest():
    from unittest.mock import patch
    aid = create_account("TBillReminderAcc", "GBP", initial_cash=2000.0)
    tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29", auto_reinvest=True)

    with patch("accounts.treasury_bill_engine.notify") as mock_notify:
        tbe.sweep_matured_bills()
    mock_notify.assert_called_once()
    args, _kwargs = mock_notify.call_args
    assert args[0] == "treasury_bill_reminder"


@pytest.mark.db
def test_sweep_matured_bills_no_reminder_without_auto_reinvest():
    from unittest.mock import patch
    aid = create_account("TBillNoReminderAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29", auto_reinvest=False)

    with patch("accounts.treasury_bill_engine.notify") as mock_notify:
        tbe.sweep_matured_bills()
    assert all(call.args[0] != "treasury_bill_reminder" for call in mock_notify.call_args_list)
    bill = tbe.get_treasury_bill(result["bill_id"])
    assert bill["status"] == "Matured"


@pytest.mark.db
def test_run_treasury_bill_maturity_sweep_job_runner_is_wired():
    """scheduling.scheduler_jobs.run_treasury_bill_maturity_sweep must actually call
    treasury_bill_engine.sweep_matured_bills — a regression guard for the job runner's
    import wiring, not just the engine function in isolation."""
    from scheduling import scheduler_jobs
    aid = create_account("TBillJobRunnerAcc", "GBP", initial_cash=2000.0)
    tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29")

    scheduler_jobs.run_treasury_bill_maturity_sweep()

    from accounts.accounts_engine import cash_balance
    assert cash_balance(aid) == pytest.approx(2000.0 - 996.16 + 1000.0)

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT last_run FROM scheduler_run_log WHERE job_id = 'treasury_bill_maturity_sweep_job'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row["last_run"] is not None


@pytest.mark.db
def test_delete_treasury_bill_removes_bill_and_linked_transactions():
    aid = create_account("TBillDeleteAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-07-01", 1000.0, 996.16, "2026-07-29")

    outcome = tbe.delete_treasury_bill(result["bill_id"])
    assert outcome.get("deleted") is True
    assert tbe.get_treasury_bill(result["bill_id"]) is None

    from db.database import get_transaction
    assert get_transaction(result["txn_id"]) is None


@pytest.mark.db
def test_delete_treasury_bill_removes_maturity_leg_too():
    aid = create_account("TBillDeleteMaturedAcc", "GBP", initial_cash=2000.0)
    result = tbe.buy_treasury_bill(aid, "2026-05-01", 1000.0, 996.16, "2026-05-29")
    tbe.sweep_matured_bills()
    bill = tbe.get_treasury_bill(result["bill_id"])
    maturity_txn_id = bill["maturity_txn_id"]

    tbe.delete_treasury_bill(result["bill_id"])

    from db.database import get_transaction
    assert get_transaction(maturity_txn_id) is None


def _cash(aid):
    from accounts.accounts_engine import cash_balance
    return cash_balance(aid)


def _day(offset):
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


@pytest.mark.db
def test_rollover_closes_the_maturing_bill_on_the_new_order_date():
    """A new bill bought for exactly the payout of a bill maturing days later leaves cash untouched, and
    neither a later booking nor the sweep pays the old bill out a second time."""
    aid = create_account("TBillRollAcc", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    new = tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    assert _cash(aid) == pytest.approx(10.0)

    bill = tbe.get_treasury_bill(old["bill_id"])
    assert (bill["status"], bill["rolled_into_bill_id"]) == ("Matured", new["bill_id"])
    listed = next(b for b in tbe.list_treasury_bills(aid) if b["id"] == old["bill_id"])
    assert listed["current_value"] == 992.50
    from db.database import get_transaction
    assert get_transaction(bill["maturity_txn_id"])["txn_date"] == _day(-2)

    assert tbe.close_rolled_over_bills(aid) == 0
    tbe.sweep_matured_bills()
    assert _cash(aid) == pytest.approx(10.0)
    assert tbe.get_treasury_bill(new["bill_id"])["status"] == "Open"


@pytest.mark.db
@pytest.mark.parametrize("cost, old_maturity", [(992.49, 3), (992.51, 3), (992.50, 6)])
def test_no_rollover_when_the_amount_or_the_gap_differs(cost, old_maturity):
    """A penny of difference, or a maturity more than 7 days after the order, leaves the old bill open."""
    aid = create_account(f"TBillNoRoll{cost}-{old_maturity}", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(old_maturity))
    tbe.buy_treasury_bill(aid, _day(-2), 1000.0, cost, _day(31))
    assert tbe.get_treasury_bill(old["bill_id"])["status"] == "Open"
    assert _cash(aid) == pytest.approx(1000.0 - 990.0 - cost)


@pytest.mark.db
def test_rollover_never_crosses_accounts():
    first = create_account("TBillRollOne", "GBP", initial_cash=1000.0)
    second = create_account("TBillRollTwo", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(first, _day(-30), 992.50, 990.0, _day(3))
    tbe.buy_treasury_bill(second, _day(-2), 995.0, 992.50, _day(31))
    assert tbe.get_treasury_bill(old["bill_id"])["status"] == "Open"


@pytest.mark.db
def test_one_new_bill_closes_only_one_of_two_identical_bills():
    aid = create_account("TBillRollTwins", "GBP", initial_cash=3000.0)
    twins = [tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))["bill_id"] for _ in range(2)]
    tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    tbe.close_rolled_over_bills(aid)
    assert [tbe.get_treasury_bill(b)["status"] for b in twins] == ["Matured", "Open"]
    tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    assert [tbe.get_treasury_bill(b)["status"] for b in twins] == ["Matured", "Matured"]


@pytest.mark.db
def test_rollover_chain_booked_newest_first():
    """A broker export lists the newest order first, so each bill is booked before the one it was rolled from."""
    aid = create_account("TBillRollChain", "GBP", initial_cash=1000.0)
    tbe.buy_treasury_bill(aid, _day(-2), 997.0, 995.0, _day(31))
    tbe.buy_treasury_bill(aid, _day(-30), 995.0, 992.50, _day(3))
    tbe.buy_treasury_bill(aid, _day(-58), 992.50, 990.0, _day(-27))
    assert _cash(aid) == pytest.approx(10.0)
    assert [b["status"] for b in tbe.get_treasury_bills_for_account(aid)] == ["Matured", "Matured", "Open"]


@pytest.mark.db
def test_sweep_rolls_over_bills_stored_before_the_match_was_made():
    """Bills already in the ledger with the old one still open are settled by the daily job, with no reinvest reminder."""
    from unittest.mock import patch
    aid = create_account("TBillRollSweep", "GBP", initial_cash=1000.0)
    with patch.object(tbe, "close_rolled_over_bills"):
        old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3), auto_reinvest=True)
        tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    assert _cash(aid) == pytest.approx(-982.50)
    with patch.object(tbe, "notify") as mock_notify:
        result = tbe.sweep_matured_bills()
    assert result["rolled_over"] == 1
    mock_notify.assert_not_called()
    assert tbe.get_treasury_bill(old["bill_id"])["status"] == "Matured"
    assert _cash(aid) == pytest.approx(10.0)


@pytest.mark.db
def test_deleting_the_new_bill_reopens_the_old_one():
    aid = create_account("TBillRollUndo", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    new = tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    payout_id = tbe.get_treasury_bill(old["bill_id"])["maturity_txn_id"]
    assert tbe.delete_treasury_bill(new["bill_id"])["deleted"]
    bill = tbe.get_treasury_bill(old["bill_id"])
    assert (bill["status"], bill["maturity_txn_id"], bill["rolled_into_bill_id"]) == ("Open", None, None)
    from db.database import get_transaction
    assert get_transaction(payout_id) is None
    assert _cash(aid) == pytest.approx(10.0)


@pytest.mark.db
def test_deleting_the_new_bill_after_the_old_maturity_date_keeps_the_payout():
    aid = create_account("TBillRollUndoLate", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-40), 992.50, 990.0, _day(-7))
    new = tbe.buy_treasury_bill(aid, _day(-10), 995.0, 992.50, _day(20))
    tbe.delete_treasury_bill(new["bill_id"])
    bill = tbe.get_treasury_bill(old["bill_id"])
    from db.database import get_transaction
    assert get_transaction(bill["maturity_txn_id"])["txn_date"] == _day(-7)
    assert bill["rolled_into_bill_id"] is None
    assert _cash(aid) == pytest.approx(1002.50)


@pytest.mark.db
def test_rebooking_either_bill_of_a_rollover_keeps_the_pair_matched():
    """The CSV reconcile Replace books the file's bill first and then deletes the stored one."""
    aid = create_account("TBillRollRebook", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    new = tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))

    rebooked_new = tbe.buy_treasury_bill(aid, _day(-2), 995.5, 992.50, _day(31))
    tbe.delete_treasury_bill(new["bill_id"])
    assert tbe.get_treasury_bill(old["bill_id"])["rolled_into_bill_id"] == rebooked_new["bill_id"]
    assert _cash(aid) == pytest.approx(10.0)

    rebooked_old = tbe.buy_treasury_bill(aid, _day(-31), 992.50, 990.0, _day(3))
    tbe.delete_treasury_bill(old["bill_id"])
    assert tbe.get_treasury_bill(rebooked_old["bill_id"])["rolled_into_bill_id"] == rebooked_new["bill_id"]
    assert _cash(aid) == pytest.approx(10.0)


@pytest.mark.db
def test_correcting_the_face_value_to_the_new_cost_completes_the_rollover():
    aid = create_account("TBillRollConfirm", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.40, 990.0, _day(3), indicative_ytm=3.0)
    tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    assert tbe.get_treasury_bill(old["bill_id"])["status"] == "Open"
    tbe.confirm_ytm(old["bill_id"], face_value=992.50)
    assert tbe.get_treasury_bill(old["bill_id"])["status"] == "Matured"
    assert _cash(aid) == pytest.approx(10.0)


def _sql(statement):
    conn = get_connection()
    try:
        conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def _refusing(*events):
    """Makes SQLite abort each given write, e.g. "UPDATE OF status ON treasury_bills"."""
    names = [f"tbill_refuse_{i}" for i in range(len(events))]
    try:
        for name, event in zip(names, events):
            _sql(f"CREATE TRIGGER {name} BEFORE {event} BEGIN SELECT RAISE(ABORT, 'refused'); END")
        yield
    finally:
        for name in names:
            _sql(f"DROP TRIGGER IF EXISTS {name}")


@pytest.mark.db
def test_a_failure_between_the_payout_and_the_closed_status_leaves_neither():
    """Deletes are refused too, so a payout committed on its own could not be taken back, as after a crash."""
    aid = create_account("TBillMarkFails", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(-1))["bill_id"]
    bill, txns = tbe.get_treasury_bill(bill_id), get_transactions(aid)

    with _refusing("UPDATE OF status ON treasury_bills", "DELETE ON account_transactions"):
        assert tbe.sweep_matured_bills()["matured"] == 0
    assert tbe.get_treasury_bill(bill_id) == bill
    assert get_transactions(aid) == txns

    assert tbe.sweep_matured_bills()["matured"] == 1
    assert tbe.sweep_matured_bills()["matured"] == 0
    assert [t["txn_type"] for t in get_transactions(aid)].count("Sell") == 1
    assert _cash(aid) == pytest.approx(1002.50)


@pytest.mark.db
def test_a_failed_valuation_of_a_matured_bill_leaves_the_bill_and_its_payout_unchanged():
    aid = create_account("TBillValuationFails", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(-1), indicative_ytm=3.0)["bill_id"]
    tbe.sweep_matured_bills()
    bill, txns = tbe.get_treasury_bill(bill_id), get_transactions(aid)

    with _refusing("UPDATE ON account_transactions"):
        assert "error" in tbe.confirm_ytm(bill_id, face_value=993.0)
    assert tbe.get_treasury_bill(bill_id) == bill
    assert get_transactions(aid) == txns


@pytest.mark.db
def test_a_failed_valuation_that_ends_a_rollover_leaves_the_bill_and_its_payout_unchanged():
    aid = create_account("TBillReopenFails", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    bill, txns = tbe.get_treasury_bill(old["bill_id"]), get_transactions(aid)
    assert bill["status"] == "Matured"

    with _refusing("UPDATE OF status ON treasury_bills"):
        assert "error" in tbe.confirm_ytm(old["bill_id"], face_value=991.50)
    assert tbe.get_treasury_bill(old["bill_id"]) == bill
    assert get_transactions(aid) == txns


@pytest.mark.db
def test_closing_a_matured_bill_posts_nothing():
    aid = create_account("TBillCloseTwice", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))["bill_id"]
    assert tbe.close_treasury_bill(bill_id, _day(0), "payout")
    bill, txns = tbe.get_treasury_bill(bill_id), get_transactions(aid)

    assert tbe.close_treasury_bill(bill_id, _day(0), "payout") is False
    assert tbe.get_treasury_bill(bill_id) == bill
    assert get_transactions(aid) == txns


@pytest.mark.db
def test_the_payout_and_a_valuation_tell_the_ledger_listeners_the_account(monkeypatch):
    aid = create_account("TBillListeners", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))["bill_id"]
    seen = []
    monkeypatch.setattr(account_store, "_ledger_listeners", [seen.append])

    assert tbe.close_treasury_bill(bill_id, _day(0), "payout")
    assert tbe.save_treasury_bill_valuation(bill_id, 993.0, None)
    assert seen == [aid, aid]


@pytest.mark.db
def test_the_sweep_pays_nothing_into_a_deleted_account_and_goes_on():
    deleted = create_account("TBillDeletedAccount", "GBP", initial_cash=1000.0)
    kept = create_account("TBillKeptAccount", "GBP", initial_cash=1000.0)
    old_bill = tbe.buy_treasury_bill(deleted, _day(-30), 992.50, 990.0, _day(-1), auto_reinvest=True)["bill_id"]
    kept_bill = tbe.buy_treasury_bill(kept, _day(-30), 992.50, 990.0, _day(-1))["bill_id"]
    assert soft_delete_account(deleted)
    txns = get_transactions(deleted)

    tbe.sweep_matured_bills()

    assert get_transactions(deleted) == txns
    assert tbe.get_treasury_bill(old_bill)["status"] == "Open"
    assert tbe.get_treasury_bill(kept_bill)["status"] == "Matured"


@pytest.mark.db
def test_closing_a_bill_refuses_an_invalid_date():
    aid = create_account("TBillBadCloseDate", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))["bill_id"]
    txns = get_transactions(aid)

    assert tbe.close_treasury_bill(bill_id, "2026-02-30", "payout") is False
    assert tbe.get_treasury_bill(bill_id)["status"] == "Open"
    assert get_transactions(aid) == txns


@pytest.mark.db
@pytest.mark.parametrize("old_maturity, status, cash", [(3, "Open", -982.50), (-1, "Matured", 9.0)])
def test_editing_a_rolled_over_bill_to_another_amount_reopens_it(old_maturity, status, cash):
    """The payout no longer equals the new bill's cost, so the bill waits for its own maturity date, or is paid on it if that has passed."""
    aid = create_account(f"TBillRollEdit{old_maturity}", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(old_maturity))
    new = tbe.buy_treasury_bill(aid, _day(-4), 995.0, 992.50, _day(31))
    assert tbe.get_treasury_bill(old["bill_id"])["rolled_into_bill_id"] == new["bill_id"]

    assert "error" not in tbe.confirm_ytm(old["bill_id"], face_value=991.50)
    bill = tbe.get_treasury_bill(old["bill_id"])
    assert (bill["status"], bill["rolled_into_bill_id"]) == (status, None)
    assert _cash(aid) == pytest.approx(cash)

    tbe.confirm_ytm(old["bill_id"], face_value=992.50)
    assert _cash(aid) == pytest.approx(10.0)


@pytest.mark.db
def test_keeping_the_amount_of_a_rolled_over_bill_keeps_the_rollover():
    aid = create_account("TBillRollKeep", "GBP", initial_cash=1000.0)
    old = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    before = tbe.get_treasury_bill(old["bill_id"])
    tbe.confirm_ytm(old["bill_id"])
    after = tbe.get_treasury_bill(old["bill_id"])
    assert after["maturity_txn_id"] == before["maturity_txn_id"]
    assert after["rolled_into_bill_id"] == before["rolled_into_bill_id"]


@pytest.mark.db
def test_a_failed_delete_leaves_the_bill_its_transactions_and_the_rollover_untouched():
    aid = create_account("TBillDeleteFails", "GBP", initial_cash=1000.0)
    tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(3))
    new = tbe.buy_treasury_bill(aid, _day(-2), 995.0, 992.50, _day(31))
    bills, txns = tbe.get_treasury_bills_for_account(aid), get_transactions(aid)

    with _refusing("DELETE ON treasury_bills"):
        assert "error" in tbe.delete_treasury_bill(new["bill_id"])
    assert tbe.get_treasury_bills_for_account(aid) == bills
    assert get_transactions(aid) == txns


@pytest.mark.db
def test_confirming_an_overdue_bill_leaves_the_payout_and_its_reminder_to_the_sweep():
    from unittest.mock import patch
    aid = create_account("TBillConfirmOverdue", "GBP", initial_cash=1000.0)
    bill_id = tbe.buy_treasury_bill(aid, _day(-30), 992.50, 990.0, _day(-1), auto_reinvest=True, indicative_ytm=3.0)["bill_id"]
    tbe.confirm_ytm(bill_id)
    assert tbe.get_treasury_bill(bill_id)["status"] == "Open"
    with patch.object(tbe, "notify") as mock_notify:
        assert tbe.sweep_matured_bills()["matured"] == 1
    mock_notify.assert_called_once()
