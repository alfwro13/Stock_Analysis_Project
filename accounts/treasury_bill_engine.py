# GUI name: "UK Treasury Bills". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from db import account_store
from db.account_store import (
    add_transaction, confirm_treasury_bill_ytm, create_treasury_bill, delete_transaction,
    get_account, get_treasury_bill, get_treasury_bill_by_ticker, get_treasury_bills_for_account,
    get_treasury_bills_pending_ytm_confirmation, get_open_treasury_bills_due,
    mark_treasury_bill_matured, reopen_treasury_bill, update_transaction,
)
from notifications.notification_engine import notify

logger = logging.getLogger(__name__)

# Longest gap between a rollover order and the old bill's maturity: Friday order to Monday maturity, plus bank holidays.
ROLLOVER_MAX_DAYS = 7
_MATURITY_NOTE = "Treasury Bill maturity payout"
_TBILL_TICKER_RE = re.compile(r'^TBILL-(\d+)$')


def tbill_ticker(buy_txn_id: int) -> str:
    return f"TBILL-{buy_txn_id}"


def parse_tbill_buy_txn_id(ticker: Optional[str]) -> Optional[int]:
    if not ticker:
        return None
    match = _TBILL_TICKER_RE.match(ticker)
    return int(match.group(1)) if match else None


def _parse_date(date_str: str):
    return datetime.strptime(date_str[:10], "%Y-%m-%d").date()


def estimate_face_value(purchase_price: float, indicative_ytm: float, purchase_date: str, maturity_date: str) -> float:
    """Freetrade never states a Treasury Bill's face value directly — only the amount paid and an
    indicative yield, which is itself just an estimate ('you'll receive your yield on top of your
    original investment') since the real yield isn't fixed until the Friday DMO tender. Estimates
    the eventual redemption amount as amount + (amount x annualised yield x days/365), for the
    operator to accept or correct by hand before saving."""
    days = (_parse_date(maturity_date) - _parse_date(purchase_date)).days
    if days <= 0:
        return purchase_price
    return purchase_price * (1 + (indicative_ytm / 100.0) * (days / 365.0))


def buy_treasury_bill(
    account_id: int,
    purchase_date: str,
    face_value: float,
    purchase_price: float,
    maturity_date: str,
    auto_reinvest: bool = False,
    notes: Optional[str] = None,
    indicative_ytm: Optional[float] = None,
) -> dict:
    """Books a purchase as a Buy against a unique per-purchase synthetic ticker (`TBILL-{txn_id}`),
    so concurrently-held bills never blend cost basis the way a shared ticker would in the
    average-cost ledger (_ledger_for_account). The ticker embeds the transaction's own id, so it
    can only be assigned after the row exists — insert, then backfill the ticker onto that same
    row, mirroring how create_transfer() links its two legs after each is inserted. `face_value` is
    an estimate the caller computed (see estimate_face_value()) and may have hand-corrected — it's
    the exact amount the maturity sweep will later credit to cash, not re-derived from
    `indicative_ytm` at maturity time, since the real yield is never confirmed back to this app."""
    acc = get_account(account_id)
    if not acc:
        return {"error": "Account not found."}
    if acc["account_type"] != "Trading":
        return {"error": "UK Treasury Bills can only be bought in a Trading account."}
    if face_value <= 0 or purchase_price <= 0:
        return {"error": "Face value and purchase price must be greater than 0."}
    if purchase_price >= face_value:
        return {"error": "Purchase price must be less than face value — a Treasury Bill is bought at a discount."}
    if maturity_date <= purchase_date:
        return {"error": "Maturity date must be after the purchase date."}

    txn_id = add_transaction(
        account_id, "Buy", purchase_date, company_name="UK Treasury Bill",
        currency=acc["currency"], quantity=1, unit_price=purchase_price,
        update_cash=True, price_in_pence=False, notes=notes,
    )
    if txn_id is None:
        return {"error": "Failed to record the purchase."}

    ticker = tbill_ticker(txn_id)
    if not update_transaction(txn_id, ticker=ticker):
        delete_transaction(txn_id)
        return {"error": "Failed to assign a ticker to the purchase."}

    bill_id = create_treasury_bill(
        account_id, txn_id, ticker, face_value, purchase_price,
        purchase_date, maturity_date, auto_reinvest, notes, indicative_ytm,
        ytm_confirmed=indicative_ytm is None,
    )
    if bill_id is None:
        delete_transaction(txn_id)
        return {"error": "Failed to save the Treasury Bill record."}
    close_rolled_over_bills(account_id)
    return {"bill_id": bill_id, "txn_id": txn_id, "ticker": ticker}


def accreted_price(bill_row: dict, as_of_date: str) -> float:
    """Straight-line accretion from the discount purchase price to face value — a T-bill's value
    curve needs no external price feed since it's fully determined by the two dates and two
    prices captured at purchase."""
    purchase_price = bill_row["purchase_price"]
    face_value = bill_row["face_value"]
    purchase_date = _parse_date(bill_row["purchase_date"])
    maturity_date = _parse_date(bill_row["maturity_date"])
    total_days = (maturity_date - purchase_date).days
    if total_days <= 0:
        return face_value
    elapsed = (_parse_date(as_of_date) - purchase_date).days
    elapsed = max(0, min(elapsed, total_days))
    return purchase_price + (face_value - purchase_price) * (elapsed / total_days)


def daily_accretion_change(bill_row: dict, as_of_date: str) -> tuple:
    """24h change in accreted value — today's accreted_price() minus yesterday's. Reuses
    accreted_price()'s own day-boundary clamping, so this is automatically ~0 on the purchase
    day and ~0 on/after maturity with no extra guard code needed here."""
    today_price = accreted_price(bill_row, as_of_date)
    yesterday = (_parse_date(as_of_date) - timedelta(days=1)).isoformat()
    yesterday_price = accreted_price(bill_row, yesterday)
    change = today_price - yesterday_price
    change_pct = (change / yesterday_price * 100) if yesterday_price else 0.0
    return (change, change_pct)


def current_price_for_ticker(ticker: str) -> Optional[tuple]:
    """Resolves a `TBILL-{txn_id}` ticker to its accreted value as of today, for
    accounts_engine.current_price_map()'s dispatch — mirrors the Pension synthetic-ticker branch
    but computes the price analytically instead of reading a scraped price table."""
    bill = get_treasury_bill_by_ticker(ticker)
    if not bill:
        return None
    acc = get_account(bill["account_id"])
    if not acc:
        return None
    today = datetime.now(timezone.utc).date().isoformat()
    return (accreted_price(bill, today), acc["currency"])


def _close_bill(bill: dict, close_date: str, notes: str, rolled_into_bill_id: Optional[int] = None) -> bool:
    acc = get_account(bill["account_id"])
    if not acc:
        return False
    sell_txn_id = add_transaction(
        bill["account_id"], "Sell", close_date, ticker=bill["ticker"],
        company_name="UK Treasury Bill", currency=acc["currency"], quantity=1,
        unit_price=bill["face_value"], update_cash=True, price_in_pence=False, notes=notes,
    )
    if sell_txn_id is None:
        logger.error("Failed to post maturity payout for treasury bill %s", bill["id"])
        return False
    if not mark_treasury_bill_matured(bill["id"], sell_txn_id, rolled_into_bill_id):
        logger.error("Failed to mark treasury bill %s matured; removing its payout txn %s", bill["id"], sell_txn_id)
        delete_transaction(sell_txn_id)
        return False
    return True


def _same_amount(a: float, b: float) -> bool:
    return round(a, 2) == round(b, 2)


def _pay_out_if_due(bill_id: int) -> None:
    bill = get_treasury_bill(bill_id)
    if bill and bill["status"] == "Open" and bill["maturity_date"] <= datetime.now(timezone.utc).date().isoformat():
        _close_bill(bill, bill["maturity_date"], _MATURITY_NOTE)


def close_rolled_over_bills(account_id: int) -> int:
    """The broker pays for a rollover order out of the bill about to mature and shows the cash as already netted, so
    the old bill closes on the new order's date. Only a payout equal to the new bill's cost to the penny counts, and
    each new bill closes at most one old one. Returns the number of bills closed."""
    bills = get_treasury_bills_for_account(account_id)
    open_bills = sorted((b for b in bills if b["status"] == "Open"), key=lambda b: (b["maturity_date"], b["id"]))
    funded_ids = {b["rolled_into_bill_id"] for b in bills}
    closed = 0
    for new_bill in sorted(bills, key=lambda b: (b["purchase_date"], b["id"])):
        if new_bill["id"] in funded_ids:
            continue
        ordered = new_bill["purchase_date"][:10]
        latest_maturity = (_parse_date(ordered) + timedelta(days=ROLLOVER_MAX_DAYS)).isoformat()
        old_bill = next((
            b for b in open_bills
            if b["purchase_date"][:10] < ordered < b["maturity_date"][:10] <= latest_maturity
            and _same_amount(b["face_value"], new_bill["purchase_price"])
        ), None)
        if old_bill and _close_bill(old_bill, ordered, "Treasury Bill payout rolled into a new bill", new_bill["id"]):
            open_bills.remove(old_bill)
            closed += 1
    return closed


def sweep_matured_bills() -> dict:
    """Daily job body: closes every rolled-over bill, then every Treasury Bill whose maturity date has arrived by
    posting the par-value Sell leg, and fires a reminder — never an automatic re-purchase, since the actual
    next yield isn't known until Friday's DMO tender — for any matured bill flagged to auto-reinvest."""
    from accounts.accounts_engine import resnapshot_account

    today = datetime.now(timezone.utc).date()
    rolled_over = 0
    for account_id in {b["account_id"] for b in get_open_treasury_bills_due((today + timedelta(days=ROLLOVER_MAX_DAYS)).isoformat())}:
        closed = close_rolled_over_bills(account_id)
        if closed:
            rolled_over += closed
            resnapshot_account(account_id)

    matured = 0
    reminders = 0
    for bill in get_open_treasury_bills_due(today.isoformat()):
        if not _close_bill(bill, bill["maturity_date"], _MATURITY_NOTE):
            continue
        matured += 1
        resnapshot_account(bill["account_id"])
        if bill["auto_reinvest"]:
            acc = get_account(bill["account_id"])
            notify(
                "treasury_bill_reminder", "Reminder",
                f"A UK Treasury Bill in '{acc['name']}' matured today ({bill['face_value']:.2f} {acc['currency']} "
                f"received) and is flagged to auto-reinvest — place your next order and log it here once filled.",
                level="info",
            )
            reminders += 1
    return {"matured": matured, "rolled_over": rolled_over, "reminders": reminders}


def list_treasury_bills(account_id: int) -> list:
    today = datetime.now(timezone.utc).date().isoformat()
    bills = get_treasury_bills_for_account(account_id)
    for bill in bills:
        value = bill["face_value"] if bill["status"] == "Matured" else accreted_price(bill, today)
        bill["current_value"] = round(value, 2)
    return bills


def bills_pending_ytm_confirmation(account_id: Optional[int] = None) -> list:
    """Bills bought with an indicative (pre-tender) YTM whose Start Date has arrived — by then the
    Friday DMO tender has already happened, so the operator can now confirm the real yield instead
    of the last-week estimate the Buy T-Bill modal computed Face Value from."""
    today = datetime.now(timezone.utc).date().isoformat()
    return get_treasury_bills_pending_ytm_confirmation(today, account_id)


def confirm_ytm(bill_id: int, confirmed_ytm: Optional[float] = None, face_value: Optional[float] = None) -> dict:
    """Resolves the YTM-confirmation banner, and doubles as the general 'Edit' action for a bill's
    valuation at any time — Open or already Matured. `face_value` (if given directly, e.g. the
    operator knows the exact redemption figure) wins over recomputing from `confirmed_ytm`; given
    neither, leaves Face Value/indicative_ytm untouched ('Keep Estimate'). If the bill has already
    matured, also corrects the posted maturity Sell's amount to match, since that transaction — not
    this row — is what the account's cash balance actually derives from. A rolled-over bill whose
    corrected amount differs from the new bill's cost was no rollover: it reopens and is matched again."""
    bill = get_treasury_bill(bill_id)
    if not bill:
        return {"error": "Treasury Bill not found."}
    if face_value is not None:
        new_face_value = face_value
        new_indicative_ytm = confirmed_ytm if confirmed_ytm is not None else bill["indicative_ytm"]
    elif confirmed_ytm is not None:
        new_face_value = round(estimate_face_value(bill["purchase_price"], confirmed_ytm, bill["purchase_date"], bill["maturity_date"]), 2)
        new_indicative_ytm = confirmed_ytm
    else:
        new_face_value = bill["face_value"]
        new_indicative_ytm = bill["indicative_ytm"]
    if new_face_value <= bill["purchase_price"]:
        return {"error": "Face value must be greater than the amount paid — a Treasury Bill is bought at a discount."}

    if not confirm_treasury_bill_ytm(bill_id, new_face_value, new_indicative_ytm):
        return {"error": "Failed to update the Treasury Bill."}

    new_bill = get_treasury_bill(bill["rolled_into_bill_id"]) if bill["rolled_into_bill_id"] else None
    no_longer_matches = new_bill is not None and not _same_amount(new_face_value, new_bill["purchase_price"])
    if no_longer_matches:
        if not reopen_treasury_bill(bill_id):
            return {"error": "Failed to reopen the rolled-over Treasury Bill."}
    elif bill["status"] == "Matured" and bill["maturity_txn_id"]:
        update_transaction(bill["maturity_txn_id"], unit_price=new_face_value)
    close_rolled_over_bills(bill["account_id"])
    if no_longer_matches:
        _pay_out_if_due(bill_id)

    return {"face_value": round(new_face_value, 2), "indicative_ytm": new_indicative_ytm}


def delete_treasury_bill(bill_id: int) -> dict:
    """Removes a mis-entered bill: the Buy leg, the maturity Sell leg if it has matured, and the
    treasury_bills row itself — there is no other edit path for a bought bill. A bill that was rolled
    into this one reopens, and pays out on its own maturity date unless another new bill took its place."""
    bill = get_treasury_bill(bill_id)
    if not bill:
        return {"error": "Treasury Bill not found."}
    reopened = [b["id"] for b in get_treasury_bills_for_account(bill["account_id"]) if b["rolled_into_bill_id"] == bill_id]
    if not account_store.delete_treasury_bill(bill_id):
        return {"error": "Failed to delete the Treasury Bill record."}
    close_rolled_over_bills(bill["account_id"])
    for reopened_id in reopened:
        _pay_out_if_due(reopened_id)
    return {"deleted": True, "account_id": bill["account_id"]}
