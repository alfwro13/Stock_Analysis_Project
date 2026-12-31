from datetime import datetime, timedelta, timezone
from typing import Any

from accounts import portfolio_metrics_engine
from accounts.accounts_engine import last_day_at_cost, list_scope_accounts_with_values
from db.account_store import get_history_state, get_performance_cache
from helpers.portfolio_service import persisted_fx_reads
from time_engine import last_settled_session_close_utc

from ..envelope import ENVELOPE_EXCHANGES, ExpectedGap, envelope, iso_utc, split_units
from ..prices import judging_time, refresh_behind_held_quotes, stale_holding_tickers, stale_quotes_reason, use_live_prices
from ..server import READ_ONLY, server

SNAPSHOT_AFTER_CLOSE_GRACE_SECONDS = 2 * 3600  # the performance refresh after each close lands within this, so an older snapshot means a missed refresh

_ACCOUNT_UNITS = {
    "amounts": "BASE_CURRENCY (base_currency), not the account's own currency",
    "equity_value": "market value of holdings; cash_balance is separate, total is their sum",
    "gain_1d/1w/1m/3m/1y": "BASE_CURRENCY gain (an amount, not a percent) excluding deposits and withdrawals, from the nightly account-value snapshot that many days back. gain_1d runs from yesterday's close snapshot, not over the last session: 0 until quotes move past that close (0 on a non-trading day = no move) and it includes currency moves; day_pnl is the last session's move",
    "day_pnl": "Trading only: the last regular session's move in BASE_CURRENCY, sum over open positions of day_change x shares at today's FX rate (as get_holdings; no currency or extended-hours moves). null, with a missing line, when any position lacks a day change or FX rate, never a partial sum",
    "mwrr_pct": "percent since inception (Modified Dietz)",
    "performance_pct": "percent over 1m / ytd / 1y from the scraped price history (Pension and House only)",
    "snapshot_at": "UTC time of the performance snapshot behind the Trading row",
    "price_as_of": "date of the latest scraped price (Pension and House only)",
    "priced_at_cost_count": "Trading only: holdings without a usable price or FX rate, valued at cost; above 0, equity_value, unrealized_pnl, gain_* and mwrr_pct are null",
    "scope_id": "account id for scope-aware tools; null when the account has no holdings",
}


_COST_BASIS_DEPENDENT = (
    "equity_value", "unrealized_pnl", "gain_1d", "gain_1w", "gain_1m", "gain_3m", "gain_1y", "mwrr_pct",
)


_DESCRIPTION_TEXT = "List every account (Trading, Pension, House, plus Ghostfolio accounts when enabled) with cash, equity value, P/L, period gains and the last session's move (day_pnl) in the base currency."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _ACCOUNT_UNITS)


@server.tool(name="get_accounts", annotations=READ_ONLY, description=_DESCRIPTION)
def get_accounts() -> dict[str, Any]:
    missing = []
    use_live_prices()
    judged_at = judging_time()
    with persisted_fx_reads():
        holdings = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
        if refresh_behind_held_quotes(holdings, judged_at):
            holdings = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
        stale = stale_holding_tickers(holdings, judged_at)
        scope_accounts, _ = list_scope_accounts_with_values()
        trading = portfolio_metrics_engine.account_metrics_list(refresh_missing=False)["accounts"]
        other = portfolio_metrics_engine.other_accounts_list()["accounts"]
        day_pnl = portfolio_metrics_engine.account_day_pnl()

    scope_by_id = {a["id"]: a for a in scope_accounts}
    rows = []
    snapshot_times = []
    a_year_ago = (datetime.now(timezone.utc).date() - timedelta(days=366)).isoformat()
    for metrics in trading:
        account_id = metrics["account_id"]
        snapshot = get_performance_cache(account_id)
        snapshot_at = snapshot["last_updated"] if snapshot else None
        if snapshot_at is None:
            missing.append(f"account {account_id}: performance snapshot not computed yet")
        else:
            snapshot_times.append(snapshot_at)
        unpriced = metrics.get("priced_at_cost_count")
        if unpriced:
            metrics = {**metrics, **dict.fromkeys(_COST_BASIS_DEPENDENT)}
            missing.append(f"account {account_id}: {unpriced} holding(s) have no usable price or FX rate and are valued at cost, so equity, P/L, period gains and MWRR are unavailable")
        elif (day_at_cost := last_day_at_cost(account_id, a_year_ago)) is not None:
            missing.append(ExpectedGap(f"account {account_id}: on past days up to {day_at_cost} a holding without a price counts at cost, so a period gain that starts there is approximate"))
        if (problem := get_history_state(account_id)["problem"]) is not None:
            missing.append(f"account {account_id}: some past values could not be calculated ({problem} could not be read), so a period gain can be null; the next nightly snapshot tries again")
        account_day_pnl = day_pnl.get(account_id, {"day_pnl": None, "unavailable": []})
        if account_day_pnl["day_pnl"] is None and not unpriced:
            missing.append(f"account {account_id}: day_pnl unavailable, no day change or FX rate for {', '.join(account_day_pnl['unavailable']) or 'a position'}")
        scope_id = f"acct:{account_id}"
        rows.append({
            **metrics,
            "day_pnl": account_day_pnl["day_pnl"],
            "account_type": "Trading",
            "scope_id": scope_id if scope_id in scope_by_id else None,
            "snapshot_at": None if snapshot_at is None else iso_utc(snapshot_at),
        })

    for scope_id, scope in scope_by_id.items():
        if not scope_id.startswith("acct:"):
            rows.append({
                "account_id": None, "name": scope["name"], "account_type": "Ghostfolio",
                "scope_id": scope_id, "equity_value": scope["value"],
            })

    for account in other:
        price_as_of = account["last_updated"]
        if price_as_of is None:
            missing.append(f"account {account['account_id']}: no price history, value unavailable")
        rows.append({
            "account_id": account["account_id"], "name": account["name"], "account_type": account["account_type"],
            "scope_id": None, "account_currency": account["currency"],
            "equity_value": None if price_as_of is None else account["current_value"],
            "performance_pct": account["performance"], "price_as_of": price_as_of,
        })

    oldest = min(snapshot_times) if snapshot_times else None
    behind, reason = bool(stale), stale_quotes_reason(stale)
    unsnapped = [row["name"] for row in rows if row["account_type"] == "Trading" and row["snapshot_at"] is None]
    if not behind and unsnapped:
        behind, reason = True, "No snapshot yet for: " + ", ".join(unsnapped) + "."
    elif not behind and oldest is not None:
        last_close = max(last_settled_session_close_utc(exchange) for exchange in ENVELOPE_EXCHANGES).timestamp()
        if oldest < last_close - SNAPSHOT_AFTER_CLOSE_GRACE_SECONDS:
            behind, reason = True, f"The account snapshot ({iso_utc(oldest)}) is older than the last market close ({iso_utc(last_close)})."
    return envelope({"accounts": rows}, as_of=max(snapshot_times) if snapshot_times else None, units=_INLINE_UNITS, missing=missing, behind=behind, behind_reason=reason)
