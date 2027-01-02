import json
import logging
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from accounts.accounts_engine import (
    account_summary, add_watchlist_ticker, confirm_autotopup, create_transfer,
    delete_transaction_with_pair, dismiss_autotopup, export_transactions_csv,
    fx_rate_on_date, held_tickers_lightweight,
    queue_ticker_data, read_account_inputs, reconcile_cash, refresh_performance_cache, resnapshot_account,
    sync_house_purchase_price, sync_pension_opening_balance,
    tickers_needing_refresh, value_history_for_chart, watchlist_summary,
)
from accounts.account_csv_import_engine import import_csv_activities
from accounts.account_csv_reconcile_engine import IMPORT_MODES, apply_csv, preview_csv
from accounts.pending_actions import pending_account_actions
from accounts.account_scraper_engine import (
    config_error, header_error, import_price_csv, run_scrape_for_account, test_scrape,
)
from accounts.portfolio_metrics_engine import (
    account_metrics_list, cached_holdings_list, cached_portfolio_totals,
    invalidate_portfolio_totals_cache, other_accounts_list, queue_holdings_list_refresh, queue_portfolio_totals_refresh,
    PositionTargetError, set_position_target,
)
from notifications import notification_engine
from db.account_reminders import get_reminders
from db.helpers import local_ticker_scopes, search_local_tickers
from api.deps import FiniteModel, job_busy_response, limiter, refuse_writes_during_restore, _error_500
from config import load_config
from constants import (
    ACCOUNT_NAME_MAX_CHARS, CSV_IMPORT_MAX_BYTES, CSV_IMPORT_MAX_ROWS, HA_REFRESH_WAIT_SECONDS, PRICE_CSV_MAX_CHARS,
    TICKER_QUICK_SEARCH_RESULTS, TICKER_SEARCH_MAX_CHARS,
)
from db.database import (
    get_accounts,
    get_account,
    get_price_as_of,
    get_scraper_headers,
    create_account,
    update_account,
    soft_delete_account,
    get_transactions,
    get_transaction,
    get_account_traded_tickers,
    add_transaction,
    update_transaction,
    get_performance_cache,
    get_watchlist_items,
    delete_watchlist_items,
    get_treasury_bill,
    update_treasury_bill_auto_reinvest,
)
from markets.live_price_stream import STREAM
from markets.market_pulse_write import fetch_and_save_pulse
from markets.markets_engine import registry_lookup_tickers
from notifications.notification_engine import notify
from helpers.portfolio_service import persisted_fx_reads
from scheduling.scheduler_engine import (
    get_all_job_last_runs, register_account_scraper_job, register_account_topup_job,
    run_account_value_snapshot, run_manual_job, run_treasury_bill_maturity_sweep,
    unregister_account_reminder_job, unregister_account_scraper_job, unregister_account_topup_job,
)
from accounts.treasury_bill_engine import (
    buy_treasury_bill, confirm_ytm, delete_treasury_bill, list_treasury_bills, sweep_matured_bills,
)
from utils import (
    INVALID_TICKER_MESSAGE, attachment_content_disposition, is_currency_code,
    is_iso_date, is_valid_ticker, measure_request_stage, normalize_ticker,
)
from data_sources.yahoo_engine import yahoo_engine

logger = logging.getLogger(__name__)

accounts_router = APIRouter(dependencies=[Depends(refuse_writes_during_restore)])

_TXN_TYPES = frozenset({"Buy", "Sell", "Fee", "Dividend", "Interest", "Cash", "Transfer"})
_ACCOUNT_TYPES = frozenset({"Trading", "House", "Pension", "Watchlist"})


class AccountBody(FiniteModel):
    name: str = Field(max_length=ACCOUNT_NAME_MAX_CHARS)
    currency: str
    initial_cash: float = 0.0
    note: Optional[str] = None
    opened_date: Optional[str] = None
    account_type: str = "Trading"
    pension_start_date: Optional[str] = None
    opening_balance_units: Optional[float] = None
    pension_ticker_label: Optional[str] = None


class TransactionBody(FiniteModel):
    txn_type: str
    txn_date: str
    ticker: Optional[str] = None
    isin: Optional[str] = None
    company_name: Optional[str] = None
    currency: Optional[str] = None
    quantity: Optional[float] = None
    unit_price: Optional[float] = None
    fee: float = 0.0
    exchange_rate: Optional[float] = None
    fee_currency: Optional[str] = None
    fee_exchange_rate: Optional[float] = None
    notes: Optional[str] = None
    update_cash: bool = True
    price_in_pence: bool = False


class ReconcileCashBody(FiniteModel):
    actual_balance: float


class WatchlistItemBody(BaseModel):
    ticker: str


class WatchlistBulkDeleteBody(BaseModel):
    ids: list[int]


class ScraperConfigBody(BaseModel):
    scraper_url: str
    scraper_selector: str
    scraper_headers: Optional[dict] = None
    scrape_time: str = "02:00"
    scrape_interval_hours: Optional[Literal[1, 2, 3, 4, 6, 8, 12]] = None
    scraper_enabled: bool = False


class ScraperTestBody(BaseModel):
    url: str
    selector: str
    headers: Optional[dict] = None


class AutoTopupConfigBody(FiniteModel):
    enabled: bool = False
    amount: Optional[float] = None
    frequency: Optional[str] = None
    day_of_month: Optional[int] = None
    day_of_week: Optional[int] = None
    notes: Optional[str] = None


class AutoTopupConfirmBody(FiniteModel):
    pending_id: int
    amount: float
    txn_date: str


class AutoTopupDismissBody(BaseModel):
    pending_id: int


class PriceCsvImportBody(BaseModel):
    csv_text: str = Field(max_length=PRICE_CSV_MAX_CHARS)


class HoldingPriceLimitBody(FiniteModel):
    account_id: int
    ticker: str
    low_limit: Optional[float] = None
    high_limit: Optional[float] = None
    low_reset_on_reach: bool = True
    high_reset_on_reach: bool = True


class TreasuryBillBuyBody(FiniteModel):
    purchase_date: str
    face_value: float
    purchase_price: float
    maturity_date: str
    auto_reinvest: bool = False
    notes: Optional[str] = None
    indicative_ytm: Optional[float] = None


class TreasuryBillAutoReinvestBody(BaseModel):
    auto_reinvest: bool


class TreasuryBillConfirmYtmBody(FiniteModel):
    confirmed_ytm: Optional[float] = None
    face_value: Optional[float] = None


def _missing_fx_response(*currencies: Optional[str], txn_date: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"status": "error", "message": f"No exchange rate is available for {' / '.join(c for c in currencies if c)} on {txn_date} — enter the exchange rate manually."},
    )


def _invalid_input_response(
    dates: Optional[dict] = None, currencies: Optional[dict] = None, ticker: Optional[str] = None,
) -> Optional[JSONResponse]:
    """A 422 naming the first date, currency or ticker that cannot be stored; a blank currency or ticker is skipped because every caller falls back to a default for it."""
    for name, value in (dates or {}).items():
        if not is_iso_date(value):
            return JSONResponse(status_code=422, content={"status": "error", "message": f"{name} must be a date in YYYY-MM-DD format."})
    for name, value in (currencies or {}).items():
        if value and not is_currency_code(value):
            return JSONResponse(status_code=422, content={"status": "error", "message": f"{name} must be a 3-letter currency code."})
    if ticker and not is_valid_ticker(ticker):
        return JSONResponse(status_code=422, content={"status": "error", "message": INVALID_TICKER_MESSAGE})
    return None


def _dividend_ticker_error(account_id: int, txn_type: str, ticker: Optional[str], existing: Optional[dict] = None) -> Optional[JSONResponse]:
    """A 422 when a Dividend names a ticker the account never bought or sold; an edit that leaves an existing Dividend's ticker unchanged is exempt so legacy rows stay editable."""
    if txn_type != "Dividend":
        return None
    if existing and existing["txn_type"] == "Dividend" and (existing["ticker"] or "").upper() == (ticker or "").upper():
        return None
    held = {row["ticker"].upper() for row in get_account_traded_tickers(account_id)}
    if ticker and ticker.upper() in held:
        return None
    return JSONResponse(status_code=422, content={
        "status": "error",
        "message": "A dividend needs a ticker that is or was held in this account (it has at least one Buy or Sell here).",
    })


def _resolve_exchange_rate(currency: Optional[str], exchange_rate: Optional[float], txn_date: str) -> Optional[float]:
    if exchange_rate is not None:
        return exchange_rate
    return fx_rate_on_date(currency, txn_date)


def _resolve_fee_currency_and_rate(
    fee_currency: Optional[str], fee_exchange_rate: Optional[float],
    trade_currency: str, trade_exchange_rate: Optional[float], txn_date: str,
) -> tuple:
    """A fee can be billed in a different currency than the trade itself (e.g. a broker's FX spread
    fee already quoted in base currency on a foreign-currency trade) — resolved independently of
    the trade leg so `_cash_delta` never has to reuse the trade's rate for a fee in another currency."""
    resolved_currency = fee_currency or trade_currency
    if fee_exchange_rate is not None:
        return resolved_currency, fee_exchange_rate
    if resolved_currency == trade_currency:
        return resolved_currency, trade_exchange_rate
    return resolved_currency, fx_rate_on_date(resolved_currency, txn_date)


@accounts_router.get("/accounts/pending-actions")
def api_pending_account_actions():
    items = pending_account_actions()
    return JSONResponse(content={"status": "success", "count": len(items), "items": items})


@accounts_router.get("/accounts")
def api_list_accounts():
    accounts = get_accounts()
    job_runs = get_all_job_last_runs()
    pending_by_account: dict = {}
    for item in pending_account_actions():
        pending_by_account.setdefault(item["account_id"], []).append(item)
    account_inputs = read_account_inputs([acc for acc in accounts if acc["account_type"] != "Watchlist"])
    for acc in accounts:
        acc["pending_actions"] = pending_by_account.get(acc["id"], [])
        if acc.get("scraper_enabled"):
            job = job_runs.get(f"account_scraper_{acc['id']}_job")
            acc["scraper_last_status"] = job["last_status"] if job else None
        else:
            acc["scraper_last_status"] = None
        if acc["account_type"] in ("Pension", "House"):
            acc["current_balance"] = account_summary(acc["id"], account_inputs[acc["id"]]).get("equity_value", 0.0)
        elif acc["account_type"] == "Trading":
            summary = account_summary(acc["id"], account_inputs[acc["id"]])
            acc["holdings_count"] = summary.get("holdings_count", 0)
            acc["equity_value"] = summary.get("equity_value", 0.0)
            acc["cash_balance"] = summary.get("cash_balance", 0.0)
        elif acc["account_type"] == "Watchlist":
            breakdown = watchlist_summary(acc["id"])
            acc["watchlist_count"] = breakdown["count"]
            acc["watchlist_breakdown"] = breakdown["by_type"]
    return JSONResponse(content={"status": "success", "accounts": accounts})


@accounts_router.post("/accounts")
@limiter.limit("120/minute")
def api_create_account(request: Request, body: AccountBody, background_tasks: BackgroundTasks):
    try:
        if body.account_type not in _ACCOUNT_TYPES:
            return JSONResponse(status_code=400, content={"status": "error", "message": f"Invalid account_type. Must be one of: {sorted(_ACCOUNT_TYPES)}"})
        if body.account_type == "Watchlist":
            return JSONResponse(status_code=400, content={"status": "error", "message": "Watchlist accounts are created automatically and cannot be created manually."})
        currency = body.currency.upper().strip()
        invalid = _invalid_input_response(
            dates={"opened_date": body.opened_date} if body.opened_date else None, currencies={"currency": currency},
        )
        if invalid:
            return invalid
        account_id = create_account(
            name=body.name.strip(),
            currency=currency,
            initial_cash=body.initial_cash,
            note=body.note,
            opened_date=body.opened_date,
            account_type=body.account_type,
            pension_start_date=body.pension_start_date,
            opening_balance_units=body.opening_balance_units,
            pension_ticker_label=body.pension_ticker_label,
        )
        if account_id is None:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to create account."})
        if body.account_type == "Pension":
            sync_pension_opening_balance(account_id)
        elif body.account_type == "House":
            sync_house_purchase_price(account_id)
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Account created.", "id": account_id})
    except Exception as e:
        logger.error("api_create_account failed: %s", e)
        return _error_500(e)


@accounts_router.put("/accounts/{account_id}")
@limiter.limit("30/minute")
def api_update_account(request: Request, account_id: int, body: AccountBody, background_tasks: BackgroundTasks):
    try:
        existing = get_account(account_id)
        if existing is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        if body.account_type not in _ACCOUNT_TYPES:
            return JSONResponse(status_code=400, content={"status": "error", "message": f"Invalid account_type. Must be one of: {sorted(_ACCOUNT_TYPES)}"})
        if body.account_type != existing["account_type"]:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Account type cannot be changed after creation."})
        currency = body.currency.upper().strip()
        invalid = _invalid_input_response(
            dates={"opened_date": body.opened_date} if body.opened_date else None, currencies={"currency": currency},
        )
        if invalid:
            return invalid
        ok = update_account(
            account_id,
            name=body.name.strip(),
            currency=currency,
            initial_cash=body.initial_cash,
            note=body.note,
            opened_date=body.opened_date,
            account_type=body.account_type,
            pension_start_date=body.pension_start_date,
            opening_balance_units=body.opening_balance_units,
            pension_ticker_label=body.pension_ticker_label,
        )
        if not ok:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to update account."})
        if body.account_type == "Pension":
            sync_pension_opening_balance(account_id)
            background_tasks.add_task(resnapshot_account, account_id)
        elif body.account_type == "House":
            sync_house_purchase_price(account_id)
            background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Account updated."})
    except Exception as e:
        logger.error("api_update_account %s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.delete("/accounts/{account_id}")
@limiter.limit("30/minute")
def api_delete_account(request: Request, account_id: int):
    try:
        existing = get_account(account_id)
        if existing is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        if existing["account_type"] == "Watchlist":
            return JSONResponse(status_code=400, content={"status": "error", "message": "The Watchlist account is managed by the system and cannot be deleted."})
        soft_delete_account(account_id)
        for reminder in get_reminders(account_id):
            unregister_account_reminder_job(reminder["id"])
        return JSONResponse(content={"status": "success", "message": "Account deleted."})
    except Exception as e:
        logger.error("api_delete_account %s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/accounts/{account_id}/transactions")
def api_list_transactions(account_id: int):
    if get_account(account_id) is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    return JSONResponse(content={"status": "success", "transactions": get_transactions(account_id)})


@accounts_router.get("/accounts/{account_id}/held-tickers")
def api_list_held_tickers(account_id: int):
    try:
        if get_account(account_id) is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        return JSONResponse(content={"status": "success", "tickers": get_account_traded_tickers(account_id)})
    except Exception as e:
        logger.error("api_list_held_tickers account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/accounts/{account_id}/value-history")
def api_account_value_history(
    account_id: int,
    period: str = Query(default="max", pattern=r"^(1m|ytd|1y|max)$"),
):
    if get_account(account_id) is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    history, note = value_history_for_chart(account_id, period)
    return JSONResponse(content={"status": "success", "period": period, "data": history, "note": note})


@accounts_router.get("/accounts/{account_id}/live-performance")
def api_account_live_performance(account_id: int):
    acc = get_account(account_id)
    if acc is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    if acc["account_type"] != "Trading":
        return JSONResponse(status_code=400, content={"status": "error", "message": "Live performance is only available for Trading accounts."})
    STREAM.touch()
    cached = get_performance_cache(account_id)
    if cached is None:
        refresh_performance_cache(account_id)
        cached = get_performance_cache(account_id)
    return JSONResponse(content={"status": "success", **cached})


@accounts_router.post("/accounts/{account_id}/reconcile-cash")
@limiter.limit("30/minute")
def api_reconcile_cash(
    request: Request, account_id: int, body: ReconcileCashBody, background_tasks: BackgroundTasks
):
    if get_account(account_id) is None:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    result = reconcile_cash(account_id, body.actual_balance)
    if result["txn_id"] is None and result["delta"] == 0.0:
        return JSONResponse(content={
            "status": "success", "delta": 0.0, "computed_balance": result["computed_balance"],
            "message": "Already balanced — no adjustment needed.",
        })
    if result["txn_id"] is None:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to book the adjustment transaction."})
    background_tasks.add_task(resnapshot_account, account_id)
    return JSONResponse(content={
        "status": "success", "txn_id": result["txn_id"], "delta": result["delta"],
        "computed_balance": result["computed_balance"],
    })


@accounts_router.post("/accounts/{account_id}/transactions")
@limiter.limit("30/minute")
def api_create_transaction(
    request: Request, account_id: int, body: TransactionBody, background_tasks: BackgroundTasks
):
    try:
        acc = get_account(account_id)
        if acc is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        if body.txn_type not in _TXN_TYPES:
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": f"txn_type must be one of: {', '.join(sorted(_TXN_TYPES))}"},
            )
        if body.txn_type == "Transfer":
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": "Use POST /accounts/{id}/transfer to record a transfer."},
            )
        currency = body.currency or acc["currency"]
        ticker = normalize_ticker(body.ticker) if body.ticker else None
        invalid = _invalid_input_response(
            dates={"txn_date": body.txn_date}, currencies={"currency": currency, "fee_currency": body.fee_currency},
            ticker=ticker,
        )
        if invalid:
            return invalid
        not_held = _dividend_ticker_error(account_id, body.txn_type, ticker)
        if not_held:
            return not_held
        if ticker:
            queue_ticker_data(ticker, background_tasks.add_task)
        exchange_rate = _resolve_exchange_rate(currency, body.exchange_rate, body.txn_date)
        if exchange_rate is None:
            return _missing_fx_response(currency, txn_date=body.txn_date)
        fee_currency, fee_exchange_rate = _resolve_fee_currency_and_rate(
            body.fee_currency, body.fee_exchange_rate, currency, exchange_rate, body.txn_date
        )
        if fee_exchange_rate is None:
            return _missing_fx_response(fee_currency, txn_date=body.txn_date)
        txn_id = add_transaction(
            account_id=account_id,
            txn_type=body.txn_type,
            txn_date=body.txn_date,
            ticker=ticker,
            isin=body.isin,
            company_name=body.company_name,
            currency=currency,
            quantity=body.quantity,
            unit_price=body.unit_price,
            fee=body.fee,
            exchange_rate=exchange_rate,
            fee_currency=fee_currency,
            fee_exchange_rate=fee_exchange_rate,
            notes=body.notes,
            update_cash=body.update_cash,
            price_in_pence=body.price_in_pence or currency == "GBp",
        )
        if txn_id is None:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to add transaction."})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Transaction added.", "id": txn_id})
    except Exception as e:
        logger.error("api_create_transaction account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.put("/accounts/{account_id}/transactions/{txn_id}")
@limiter.limit("30/minute")
def api_update_transaction(
    request: Request, account_id: int, txn_id: int, body: TransactionBody, background_tasks: BackgroundTasks
):
    try:
        acc = get_account(account_id)
        if acc is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        existing = get_transaction(txn_id)
        if existing is None or existing["account_id"] != account_id:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Transaction not found."})
        if existing["txn_type"] == "Transfer" or body.txn_type == "Transfer":
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": "Transfers can't be edited — delete and recreate instead."},
            )
        if existing["ticker"] and existing["ticker"].startswith("TBILL-"):
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": "Treasury Bill transactions can't be edited directly — use the Treasury Bills panel, or delete the bill there to correct a mis-entry."},
            )
        if body.txn_type not in _TXN_TYPES:
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": f"txn_type must be one of: {', '.join(sorted(_TXN_TYPES))}"},
            )
        currency = body.currency or acc["currency"]
        ticker = normalize_ticker(body.ticker) if body.ticker else None
        invalid = _invalid_input_response(
            dates={"txn_date": body.txn_date}, currencies={"currency": currency, "fee_currency": body.fee_currency},
            ticker=ticker,
        )
        if invalid:
            return invalid
        not_held = _dividend_ticker_error(account_id, body.txn_type, ticker, existing)
        if not_held:
            return not_held
        exchange_rate = _resolve_exchange_rate(currency, body.exchange_rate, body.txn_date)
        if exchange_rate is None:
            return _missing_fx_response(currency, txn_date=body.txn_date)
        fee_currency, fee_exchange_rate = _resolve_fee_currency_and_rate(
            body.fee_currency, body.fee_exchange_rate, currency, exchange_rate, body.txn_date
        )
        if fee_exchange_rate is None:
            return _missing_fx_response(fee_currency, txn_date=body.txn_date)
        ok = update_transaction(
            txn_id,
            txn_type=body.txn_type,
            txn_date=body.txn_date,
            ticker=ticker,
            isin=body.isin,
            company_name=body.company_name,
            currency=currency,
            quantity=body.quantity,
            unit_price=body.unit_price,
            fee=body.fee,
            exchange_rate=exchange_rate,
            fee_currency=fee_currency,
            fee_exchange_rate=fee_exchange_rate,
            notes=body.notes,
            update_cash=body.update_cash,
            price_in_pence=body.price_in_pence or currency == "GBp",
        )
        if not ok:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to update transaction."})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Transaction updated."})
    except Exception as e:
        logger.error("api_update_transaction %s failed: %s", txn_id, e)
        return _error_500(e)


@accounts_router.delete("/accounts/{account_id}/transactions/{txn_id}")
@limiter.limit("30/minute")
def api_delete_transaction(request: Request, account_id: int, txn_id: int, background_tasks: BackgroundTasks):
    try:
        existing = get_transaction(txn_id)
        if existing is None or existing["account_id"] != account_id:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Transaction not found."})
        if existing["ticker"] and existing["ticker"].startswith("TBILL-"):
            return JSONResponse(
                status_code=422,
                content={"status": "error", "message": "Treasury Bill transactions can't be deleted directly — delete the bill from the Treasury Bills panel instead."},
            )
        delete_transaction_with_pair(txn_id)
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Transaction deleted."})
    except Exception as e:
        logger.error("api_delete_transaction %s failed: %s", txn_id, e)
        return _error_500(e)


class TransferBody(FiniteModel):
    to_account_id: int
    amount: float
    txn_date: str
    fee: float = 0.0
    notes: Optional[str] = None


@accounts_router.post("/accounts/{account_id}/transfer")
@limiter.limit("30/minute")
def api_create_transfer(request: Request, account_id: int, body: TransferBody, background_tasks: BackgroundTasks):
    try:
        if get_account(account_id) is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        if get_account(body.to_account_id) is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Destination account not found."})
        if body.amount <= 0:
            return JSONResponse(status_code=422, content={"status": "error", "message": "amount must be positive."})
        invalid = _invalid_input_response(dates={"txn_date": body.txn_date})
        if invalid:
            return invalid
        result = create_transfer(account_id, body.to_account_id, body.amount, body.txn_date, body.fee, body.notes)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        background_tasks.add_task(resnapshot_account, account_id)
        background_tasks.add_task(resnapshot_account, body.to_account_id)
        return JSONResponse(content={"status": "success", "message": "Transfer recorded.", **result})
    except Exception as e:
        logger.error("api_create_transfer account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/accounts/{account_id}/export")
@limiter.limit("20/minute")
def api_export_transactions(request: Request, account_id: int):
    try:
        acc = get_account(account_id)
        if acc is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        csv_text = export_transactions_csv(account_id)
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": attachment_content_disposition(acc["name"], "_transactions.csv")},
        )
    except Exception as e:
        logger.error("api_export_transactions account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/fx-rate")
@limiter.limit("30/minute")
def api_fx_rate(request: Request, currency: str, date: str):
    try:
        rate = fx_rate_on_date(currency, date)
        if rate is None:
            return JSONResponse(content={"status": "error", "message": f"No {currency} exchange rate is available for {date}."})
        return JSONResponse(content={"status": "success", "rate": rate})
    except Exception as e:
        logger.error("api_fx_rate failed for %r/%r: %s", currency, date, e)
        return _error_500(e)


@accounts_router.get("/ticker-lookup")
@limiter.limit("20/minute")
def api_ticker_lookup(request: Request, q: str):
    try:
        ticker = normalize_ticker(q)
        if not ticker:
            return JSONResponse(status_code=422, content={"status": "error", "message": "q is required."})
        info = yahoo_engine.get_ticker_info(ticker)
        if not info:
            return JSONResponse(content={"status": "success", "found": False, "ticker": ticker})
        return JSONResponse(content={
            "status": "success",
            "found": True,
            "ticker": ticker,
            "company_name": info.get("longName") or info.get("shortName") or ticker,
            "currency": info.get("currency"),
            "quote_type": info.get("quoteType"),
        })
    except Exception as e:
        logger.error("api_ticker_lookup failed for %r: %s", q, e)
        return _error_500(e)


@accounts_router.get("/ticker-search")
@limiter.limit("30/minute")
def api_ticker_search(request: Request, q: str = Query(..., max_length=TICKER_SEARCH_MAX_CHARS)):
    try:
        if not q or not q.strip():
            return JSONResponse(status_code=422, content={"status": "error", "message": "q is required."})
        results = yahoo_engine.search_ticker(q.strip()) or []
        scopes = local_ticker_scopes([r["ticker"] for r in results])
        results = [{**r, "scope": scopes.get(r["ticker"].upper())} for r in results]
        return JSONResponse(content={"status": "success", "results": results})
    except Exception as e:
        logger.error("api_ticker_search failed for %r: %s", q, e)
        return _error_500(e)


@accounts_router.get("/ticker-quick-search")
@limiter.limit("120/minute")
def api_ticker_quick_search(request: Request, q: str = Query(..., max_length=TICKER_SEARCH_MAX_CHARS)):
    try:
        if not q.strip():
            return JSONResponse(status_code=422, content={"status": "error", "message": "q is required."})
        return JSONResponse(content={"status": "success", "results": search_local_tickers(q, TICKER_QUICK_SEARCH_RESULTS)})
    except Exception as e:
        logger.error("api_ticker_quick_search failed for %r: %s", q, e)
        return _error_500(e)


def _require_watchlist_account(account_id: int):
    acc = get_account(account_id)
    if acc is None:
        return None, JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    if acc["account_type"] != "Watchlist":
        return None, JSONResponse(status_code=400, content={"status": "error", "message": "This account is not a Watchlist account."})
    return acc, None


@accounts_router.get("/accounts/{account_id}/watchlist-items")
def api_list_watchlist_items(account_id: int):
    acc, error = _require_watchlist_account(account_id)
    if error:
        return error
    return JSONResponse(content={"status": "success", "items": get_watchlist_items(acc["id"])})


@accounts_router.post("/accounts/{account_id}/watchlist-items")
@limiter.limit("30/minute")
def api_add_watchlist_item(request: Request, account_id: int, body: WatchlistItemBody, background_tasks: BackgroundTasks):
    try:
        acc, error = _require_watchlist_account(account_id)
        if error:
            return error
        ticker = normalize_ticker(body.ticker)
        if not ticker:
            return JSONResponse(status_code=422, content={"status": "error", "message": "ticker is required."})
        invalid = _invalid_input_response(ticker=ticker)
        if invalid:
            return invalid
        item_id = add_watchlist_ticker(acc["id"], ticker)
        if item_id is None:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to add ticker to watchlist."})
        queue_ticker_data(ticker, background_tasks.add_task)
        return JSONResponse(content={"status": "success", "id": item_id})
    except Exception as e:
        logger.error("api_add_watchlist_item failed for account %s: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/watchlist-items/bulk-delete")
@limiter.limit("30/minute")
def api_bulk_delete_watchlist_items(request: Request, account_id: int, body: WatchlistBulkDeleteBody):
    try:
        acc, error = _require_watchlist_account(account_id)
        if error:
            return error
        deleted = delete_watchlist_items(acc["id"], body.ids)
        return JSONResponse(content={"status": "success", "deleted": deleted})
    except Exception as e:
        logger.error("api_bulk_delete_watchlist_items failed for account %s: %s", account_id, e)
        return _error_500(e)


_SKIP_VALUE_MAX_CHARS = 40


def _quoted_skip_value(value: Optional[str]) -> str:
    """repr() keeps a newline or control character in a raw CSV cell from forging extra lines in the notification; the cap keeps one cell from filling it."""
    if not value:
        return "?"
    shown = value if len(value) <= _SKIP_VALUE_MAX_CHARS else value[:_SKIP_VALUE_MAX_CHARS] + "…"
    return repr(shown)


def _notify_csv_import_skips(account_id: int, account_name: str, skipped_rows: list) -> None:
    lines = [
        f"{_quoted_skip_value(r['date'])}  {_quoted_skip_value(r['ticker'])}  — {r['reason']}"
        for r in skipped_rows
    ]
    notification_engine.notify(
        "accounts_csv_import",
        "CSV Import — Skipped Rows",
        f"Account '{account_name}': {len(skipped_rows)} row(s) skipped during CSV import:\n" + "\n".join(lines),
        level="warning",
    )


def _read_csv_upload(file: UploadFile) -> tuple:
    raw = file.file.read(CSV_IMPORT_MAX_BYTES + 1)
    if len(raw) > CSV_IMPORT_MAX_BYTES:
        return None, JSONResponse(status_code=413, content={
            "status": "error",
            "message": f"CSV file is larger than {CSV_IMPORT_MAX_BYTES // (1024 * 1024)} MB.",
        })
    return raw.decode("utf-8-sig"), None


def _import_mode_error(mode: str) -> Optional[JSONResponse]:
    if mode in IMPORT_MODES:
        return None
    return JSONResponse(status_code=422, content={"status": "error", "message": "Unknown import mode."})


def _parse_import_decisions(raw: str) -> Optional[dict]:
    try:
        decisions = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(decisions, dict) or len(decisions) > CSV_IMPORT_MAX_ROWS:
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in decisions.items()):
        return None
    return decisions


def _import_review_text(result: dict) -> str:
    text = ""
    if result["adjusted_rows"]:
        text += f" {len(result['adjusted_rows'])} row(s) adjusted (split units or rounding dust)."
    if result["warnings"]:
        text += f" {len(result['warnings'])} warning(s) to review."
    return text


@accounts_router.post("/accounts/{account_id}/import-csv/preview")
@limiter.limit("10/minute")
def api_import_csv_preview(request: Request, account_id: int, file: UploadFile = File(...), mode: str = Form("new")):
    try:
        if get_account(account_id) is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        mode_error = _import_mode_error(mode)
        if mode_error:
            return mode_error
        csv_text, too_large = _read_csv_upload(file)
        if too_large:
            return too_large
        result = preview_csv(account_id, csv_text, mode)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        return JSONResponse(content=dict(result, status="success"))
    except UnicodeDecodeError:
        return JSONResponse(status_code=422, content={"status": "error", "message": "File is not a valid UTF-8 CSV."})
    except Exception as e:
        logger.error("api_import_csv_preview account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/import-csv/apply")
@limiter.limit("10/minute")
def api_import_csv_apply(
    request: Request, account_id: int, background_tasks: BackgroundTasks,
    file: UploadFile = File(...), mode: str = Form("new"), decisions: str = Form(...),
    confirm_unrelated: bool = Form(False),
):
    try:
        if get_account(account_id) is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        mode_error = _import_mode_error(mode)
        if mode_error:
            return mode_error
        parsed = _parse_import_decisions(decisions)
        if parsed is None:
            return JSONResponse(status_code=422, content={"status": "error", "message": "Invalid import selection."})
        csv_text, too_large = _read_csv_upload(file)
        if too_large:
            return too_large
        result = apply_csv(account_id, csv_text, mode, parsed, confirm_unrelated)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        for ticker in result["new_tickers"]:
            queue_ticker_data(ticker, background_tasks.add_task)
        if result["tbills_imported"]:
            background_tasks.add_task(sweep_matured_bills)
        background_tasks.add_task(resnapshot_account, account_id)
        message = (f"Imported {result['imported']}, reconciled {result['reconciled']}, "
                   f"replaced {result['replaced']}, deleted {result['deleted']} transaction(s).")
        if result["failed"]:
            message += f" {len(result['failed'])} row(s) could not be saved."
        message += _import_review_text(result)
        return JSONResponse(content=dict(result, status="success", message=message))
    except UnicodeDecodeError:
        return JSONResponse(status_code=422, content={"status": "error", "message": "File is not a valid UTF-8 CSV."})
    except Exception as e:
        logger.error("api_import_csv_apply account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/import-csv")
@limiter.limit("10/minute")
def api_import_csv(request: Request, account_id: int, background_tasks: BackgroundTasks, file: UploadFile = File(...)):
    try:
        acc = get_account(account_id)
        if acc is None:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
        if get_transactions(account_id):
            return JSONResponse(status_code=409, content={
                "status": "error",
                "message": "Initial Setup is only for an account with no transactions. Use Import New Transactions instead.",
            })
        csv_text, too_large = _read_csv_upload(file)
        if too_large:
            return too_large
        result = import_csv_activities(account_id, csv_text)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        tickers = {txn["ticker"] for txn in get_transactions(account_id) if txn["ticker"]}
        for ticker in tickers:
            queue_ticker_data(ticker, background_tasks.add_task)
        background_tasks.add_task(resnapshot_account, account_id)
        skipped_rows = result["skipped_rows"]
        if skipped_rows:
            background_tasks.add_task(_notify_csv_import_skips, account_id, acc["name"], skipped_rows)
        message = f"Imported {result['imported']} rows ({result['skipped']} skipped, {result['ignored']} ignored)."
        if skipped_rows:
            message += " See the Notifications panel for the per-row detail (date, ticker, reason)."
        message += _import_review_text(result)
        return JSONResponse(content={
            "status": "success",
            "message": message,
            "imported": result["imported"],
            "skipped": result["skipped"],
            "ignored": result["ignored"],
            "skipped_rows": skipped_rows,
            "adjusted_rows": result["adjusted_rows"],
            "warnings": result["warnings"],
        })
    except UnicodeDecodeError:
        return JSONResponse(status_code=422, content={"status": "error", "message": "File is not a valid UTF-8 CSV."})
    except Exception as e:
        logger.error("api_import_csv account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/value-snapshot/trigger")
def api_trigger_account_value_snapshot(background_tasks: BackgroundTasks):
    busy = job_busy_response("account_value_snapshot_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "account_value_snapshot_job", run_account_value_snapshot, False)
    return JSONResponse(content={
        "status": "queued",
        "message": "Account Value Snapshot job queued. Check system notifications for completion.",
    })


@accounts_router.post("/accounts/treasury-bills/maturity-sweep/trigger")
def api_trigger_treasury_bill_maturity_sweep(background_tasks: BackgroundTasks):
    busy = job_busy_response("treasury_bill_maturity_sweep_job")
    if busy:
        return busy
    background_tasks.add_task(run_manual_job, "treasury_bill_maturity_sweep_job", run_treasury_bill_maturity_sweep)
    return JSONResponse(content={
        "status": "queued",
        "message": "UK Treasury Bill Maturity Sweep queued. Check system notifications for completion.",
    })


def maybe_trigger_price_refresh(background_tasks: BackgroundTasks) -> None:
    """Backs the Home Assistant integration's polling-driven refresh and the /portfolio page's
    own load: whatever cadence actually hits this (an HA poll, a browser tab, a page reload)
    becomes the real refresh cadence, capped by UI_PREFERENCES.REFRESH_RATE so it doesn't hammer
    Yahoo Finance on every call — the same needs_refresh pattern GET /api/market-pulse already
    uses for the live-ticking widget, extended here to cover every held ticker rather than only
    ones rendered on screen. The staleness check runs after the response too: the answer does not
    depend on it, and it takes about a second while a previous refresh is still computing."""
    background_tasks.add_task(_refresh_stale_held_prices)


def _refresh_stale_held_prices() -> None:
    refresh_rate = int(load_config().get("UI_PREFERENCES", {}).get("REFRESH_RATE", 60))
    stale = tickers_needing_refresh(held_tickers_lightweight(), refresh_rate)
    if stale:
        fetch_and_save_pulse(stale)
        queue_portfolio_totals_refresh()
        queue_holdings_list_refresh()


@accounts_router.get("/accounts/portfolio-totals")
def api_portfolio_totals(background_tasks: BackgroundTasks):
    try:
        maybe_trigger_price_refresh(background_tasks)
        with persisted_fx_reads(), measure_request_stage("metrics"):
            result = cached_portfolio_totals()
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_portfolio_totals failed: %s", e)
        return _error_500(e)


@accounts_router.get("/accounts/list-with-metrics")
def api_accounts_list_with_metrics(background_tasks: BackgroundTasks):
    try:
        maybe_trigger_price_refresh(background_tasks)
        with measure_request_stage("metrics"):
            result = account_metrics_list()
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_accounts_list_with_metrics failed: %s", e)
        return _error_500(e)


@accounts_router.get("/accounts/holdings-list")
def api_holdings_list(background_tasks: BackgroundTasks):
    try:
        with measure_request_stage("handler"):
            maybe_trigger_price_refresh(background_tasks)
            with persisted_fx_reads(), measure_request_stage("metrics"):
                result = cached_holdings_list()
            return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_holdings_list failed: %s", e)
        return _error_500(e)


@accounts_router.get("/accounts/other-accounts-list")
def api_other_accounts_list():
    try:
        with persisted_fx_reads(), measure_request_stage("metrics"):
            result = other_accounts_list()
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_other_accounts_list failed: %s", e)
        return _error_500(e)


@accounts_router.post("/accounts/holding-price-limit")
@limiter.limit("60/minute")
def api_set_holding_price_limit(request: Request, body: HoldingPriceLimitBody):
    try:
        set_position_target(body.account_id, body.ticker, **body.model_dump(include={"low_limit", "high_limit", "low_reset_on_reach", "high_reset_on_reach"}, exclude_unset=True))
        return JSONResponse(content={"status": "success"})
    except PositionTargetError as e:
        return JSONResponse(status_code=e.status, content={"status": "error", "message": e.message})
    except Exception as e:
        logger.error("api_set_holding_price_limit failed: %s", e)
        return _error_500(e)


_PRICES_NOT_REFRESHED = "Live prices were not refreshed: another price fetch is still running or the dashboard is restarting."


def _refresh_fx_and_performance(tickers: list) -> None:
    from accounts.accounts_engine import native_currencies
    from helpers.portfolio_service import refresh_fx_rates
    fx_error = None
    try:
        refresh_fx_rates(native_currencies(tickers).values())
    except RuntimeError as e:
        fx_error = e
    for acc in get_accounts():
        if acc["account_type"] == "Trading":
            refresh_performance_cache(acc["id"])
    if fx_error:
        raise fx_error


def _notify_refresh_failed(error: Exception) -> None:
    logger.error("HA refresh-now failed: %s", error)
    notify("ha_refresh_now_status", "Error", f"Home Assistant refresh-now failed: {error}", level="error")


def _run_refresh_now(tickers: list) -> bool:
    """Refreshes prices, FX rates and account performance. False, with only the prices asked for, when the running price fetch did not end within HA_REFRESH_WAIT_SECONDS."""
    try:
        if tickers and not fetch_and_save_pulse(tickers, wait_seconds=HA_REFRESH_WAIT_SECONDS):
            notify("ha_refresh_now_status", "Warning", f"Home Assistant refresh-now: {_PRICES_NOT_REFRESHED}", level="warning")
            return False
        _refresh_fx_and_performance(tickers)
        notify("ha_refresh_now_status", "Success", "Home Assistant refresh-now completed.", level="info")
        return True
    except Exception as e:
        _notify_refresh_failed(e)
        raise


def _finish_refresh_now(tickers: list) -> None:
    """The FX and performance part after the response: it can wait on the same Yahoo call that held the prices up, past the integration's 30 s limit."""
    try:
        _refresh_fx_and_performance(tickers)
    except Exception as e:
        _notify_refresh_failed(e)
    invalidate_portfolio_totals_cache()


def _refresh_markets_registry() -> None:
    """Piggybacks the Markets page's full ticker registry onto every HA-triggered refresh, so
    open tabs see fresh data on their next poll instead of waiting on their own lazy per-tile
    staleness cycle. Fired as a background task (not awaited by the route) since HA doesn't need
    these tickers back — only the portfolio-holdings fetch above must finish before the response."""
    try:
        fetch_and_save_pulse(registry_lookup_tickers())
    except Exception as e:
        logger.error("HA refresh-now market registry warm failed: %s", e)


@accounts_router.post("/accounts/refresh-now")
async def api_refresh_now(background_tasks: BackgroundTasks):
    # Awaited (via a worker thread, so the event loop stays free for other requests) rather than
    # fired-and-forgotten: the Home Assistant "Refresh Data" button re-polls its coordinator
    # immediately after this call returns, so the fetch must actually be finished by then or the
    # re-poll just sees the still-stale data it was trying to fix.
    tickers = await run_in_threadpool(held_tickers_lightweight)
    try:
        prices_refreshed = await run_in_threadpool(_run_refresh_now, tickers)
    except Exception as e:
        return _error_500(e)
    invalidate_portfolio_totals_cache()
    if not prices_refreshed:
        background_tasks.add_task(_finish_refresh_now, tickers)
    background_tasks.add_task(_refresh_markets_registry)
    return JSONResponse(content={"status": "success", "message": "Refresh complete." if prices_refreshed else _PRICES_NOT_REFRESHED})


def _require_scraper_account(account_id: int):
    acc = get_account(account_id)
    if acc is None:
        return None, JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    if acc["account_type"] not in ("House", "Pension"):
        return None, JSONResponse(status_code=400, content={"status": "error", "message": "Only House and Pension accounts support a price scraper."})
    return acc, None


def _require_trading_account(account_id: int):
    acc = get_account(account_id)
    if acc is None:
        return None, JSONResponse(status_code=404, content={"status": "error", "message": "Account not found."})
    if acc["account_type"] != "Trading":
        return None, JSONResponse(status_code=400, content={"status": "error", "message": "This action is only available on Trading accounts."})
    return acc, None


_AUTOTOPUP_FREQUENCIES = frozenset({"monthly", "weekly"})


@accounts_router.put("/accounts/{account_id}/autotopup-config")
@limiter.limit("30/minute")
def api_update_autotopup_config(request: Request, account_id: int, body: AutoTopupConfigBody):
    try:
        acc, error = _require_trading_account(account_id)
        if error:
            return error
        if body.enabled:
            if not body.amount or body.amount <= 0:
                return JSONResponse(status_code=400, content={"status": "error", "message": "amount must be greater than 0."})
            if body.frequency not in _AUTOTOPUP_FREQUENCIES:
                return JSONResponse(status_code=400, content={"status": "error", "message": "frequency must be 'monthly' or 'weekly'."})
            if body.frequency == "monthly" and not (body.day_of_month and 1 <= body.day_of_month <= 31):
                return JSONResponse(status_code=400, content={"status": "error", "message": "day_of_month must be between 1 and 31."})
            if body.frequency == "weekly" and not (body.day_of_week and 1 <= body.day_of_week <= 5):
                return JSONResponse(status_code=400, content={"status": "error", "message": "day_of_week must be between 1 (Mon) and 5 (Fri)."})
        ok = update_account(
            account_id,
            autotopup_enabled=body.enabled,
            autotopup_amount=body.amount,
            autotopup_frequency=body.frequency,
            autotopup_day_of_month=body.day_of_month,
            autotopup_day_of_week=body.day_of_week,
            autotopup_notes=body.notes,
        )
        if not ok:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save Auto Top-up config."})
        unregister_account_topup_job(account_id)
        if body.enabled:
            register_account_topup_job(get_account(account_id))
        return JSONResponse(content={"status": "success", "message": "Auto Top-up configuration saved."})
    except Exception as e:
        logger.error("api_update_autotopup_config account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/autotopup/confirm")
@limiter.limit("30/minute")
def api_confirm_autotopup(request: Request, account_id: int, body: AutoTopupConfirmBody):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        invalid = _invalid_input_response(dates={"txn_date": body.txn_date})
        if invalid:
            return invalid
        result = confirm_autotopup(account_id, body.pending_id, body.amount, body.txn_date)
        if "error" in result:
            return JSONResponse(status_code=400, content={"status": "error", "message": result["error"]})
        return JSONResponse(content={"status": "success", "message": "Top-up confirmed.", "txn_id": result["txn_id"]})
    except Exception as e:
        logger.error("api_confirm_autotopup account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/autotopup/dismiss")
@limiter.limit("30/minute")
def api_dismiss_autotopup(request: Request, account_id: int, body: AutoTopupDismissBody):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        result = dismiss_autotopup(account_id, body.pending_id)
        if "error" in result:
            return JSONResponse(status_code=400, content={"status": "error", "message": result["error"]})
        return JSONResponse(content={"status": "success", "message": "Top-up dismissed."})
    except Exception as e:
        logger.error("api_dismiss_autotopup account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.put("/accounts/{account_id}/scraper-config")
@limiter.limit("30/minute")
def api_update_scraper_config(request: Request, account_id: int, body: ScraperConfigBody):
    try:
        acc, error = _require_scraper_account(account_id)
        if error:
            return error
        if body.scraper_url.strip():
            error = config_error(body.scraper_url, body.scraper_headers)
        else:
            error = header_error(body.scraper_headers)
        if error:
            return JSONResponse(status_code=400, content={"status": "error", "message": error})
        fields = {
            "scraper_url": body.scraper_url.strip(),
            "scraper_selector": body.scraper_selector.strip(),
            "scrape_time": body.scrape_time,
            "scrape_interval_hours": body.scrape_interval_hours,
            "scraper_enabled": body.scraper_enabled,
        }
        if body.scraper_headers is not None:
            fields["scraper_headers"] = json.dumps(body.scraper_headers)
        ok = update_account(account_id, **fields)
        if not ok:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save scraper config."})
        unregister_account_scraper_job(account_id)
        if body.scraper_enabled:
            register_account_scraper_job(get_account(account_id))
        return JSONResponse(content={"status": "success", "message": "Scraper configuration saved."})
    except Exception as e:
        logger.error("api_update_scraper_config account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/scraper/test")
@limiter.limit("20/minute")
def api_test_scraper(request: Request, account_id: int, body: ScraperTestBody):
    try:
        _acc, error = _require_scraper_account(account_id)
        if error:
            return error
        headers = body.headers if body.headers is not None else get_scraper_headers(account_id)
        result = test_scrape(body.url, body.selector, headers)
        if result["status"] != "success":
            return JSONResponse(status_code=422, content={"status": "error", "message": result["message"]})
        return JSONResponse(content={"status": "success", "price": result["price"]})
    except Exception as e:
        logger.error("api_test_scraper account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/scraper/run-now")
@limiter.limit("20/minute")
def api_run_scraper_now(request: Request, account_id: int, background_tasks: BackgroundTasks):
    try:
        _acc, error = _require_scraper_account(account_id)
        if error:
            return error
        result = run_scrape_for_account(account_id)
        if result["status"] != "success":
            return JSONResponse(status_code=422, content={"status": "error", "message": result["message"]})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "price": result["price"]})
    except Exception as e:
        logger.error("api_run_scraper_now account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/price-history/import-csv")
@limiter.limit("10/minute")
def api_import_price_csv(request: Request, account_id: int, body: PriceCsvImportBody, background_tasks: BackgroundTasks):
    try:
        _acc, error = _require_scraper_account(account_id)
        if error:
            return error
        result = import_price_csv(account_id, body.csv_text)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={
            "status": "success",
            "message": f"Imported {result['imported']} price row(s) ({result['skipped']} skipped).",
            "imported": result["imported"],
            "skipped": result["skipped"],
        })
    except Exception as e:
        logger.error("api_import_price_csv account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/accounts/{account_id}/price-history/at-date")
@limiter.limit("60/minute")
def api_price_at_date(request: Request, account_id: int, date: str):
    try:
        _acc, error = _require_scraper_account(account_id)
        if error:
            return error
        row = get_price_as_of(account_id, date)
        return JSONResponse(content={
            "status": "success",
            "price": row["price"] if row else None,
            "price_date": row["price_date"] if row else None,
        })
    except Exception as e:
        logger.error("api_price_at_date account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/treasury-bills")
@limiter.limit("30/minute")
def api_buy_treasury_bill(request: Request, account_id: int, body: TreasuryBillBuyBody, background_tasks: BackgroundTasks):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        invalid = _invalid_input_response(dates={"purchase_date": body.purchase_date, "maturity_date": body.maturity_date})
        if invalid:
            return invalid
        result = buy_treasury_bill(
            account_id, body.purchase_date, body.face_value, body.purchase_price,
            body.maturity_date, body.auto_reinvest, body.notes, body.indicative_ytm,
        )
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_buy_treasury_bill account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.get("/accounts/{account_id}/treasury-bills")
@limiter.limit("60/minute")
def api_list_treasury_bills(request: Request, account_id: int):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        return JSONResponse(content={"status": "success", "treasury_bills": list_treasury_bills(account_id)})
    except Exception as e:
        logger.error("api_list_treasury_bills account=%s failed: %s", account_id, e)
        return _error_500(e)


@accounts_router.put("/accounts/{account_id}/treasury-bills/{bill_id}")
@limiter.limit("30/minute")
def api_update_treasury_bill(request: Request, account_id: int, bill_id: int, body: TreasuryBillAutoReinvestBody):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        bill = get_treasury_bill(bill_id)
        if not bill or bill["account_id"] != account_id:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Treasury Bill not found."})
        if not update_treasury_bill_auto_reinvest(bill_id, body.auto_reinvest):
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to update the Treasury Bill."})
        return JSONResponse(content={"status": "success", "message": "Treasury Bill updated."})
    except Exception as e:
        logger.error("api_update_treasury_bill account=%s bill=%s failed: %s", account_id, bill_id, e)
        return _error_500(e)


@accounts_router.post("/accounts/{account_id}/treasury-bills/{bill_id}/confirm-ytm")
@limiter.limit("30/minute")
def api_confirm_treasury_bill_ytm(request: Request, account_id: int, bill_id: int, body: TreasuryBillConfirmYtmBody, background_tasks: BackgroundTasks):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        bill = get_treasury_bill(bill_id)
        if not bill or bill["account_id"] != account_id:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Treasury Bill not found."})
        result = confirm_ytm(bill_id, body.confirmed_ytm, body.face_value)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", **result})
    except Exception as e:
        logger.error("api_confirm_treasury_bill_ytm account=%s bill=%s failed: %s", account_id, bill_id, e)
        return _error_500(e)


@accounts_router.delete("/accounts/{account_id}/treasury-bills/{bill_id}")
@limiter.limit("20/minute")
def api_delete_treasury_bill(request: Request, account_id: int, bill_id: int, background_tasks: BackgroundTasks):
    try:
        _acc, error = _require_trading_account(account_id)
        if error:
            return error
        bill = get_treasury_bill(bill_id)
        if not bill or bill["account_id"] != account_id:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Treasury Bill not found."})
        result = delete_treasury_bill(bill_id)
        if result.get("error"):
            return JSONResponse(status_code=422, content={"status": "error", "message": result["error"]})
        background_tasks.add_task(resnapshot_account, account_id)
        return JSONResponse(content={"status": "success", "message": "Treasury Bill deleted."})
    except Exception as e:
        logger.error("api_delete_treasury_bill account=%s bill=%s failed: %s", account_id, bill_id, e)
        return _error_500(e)
