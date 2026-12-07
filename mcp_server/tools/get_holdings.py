from typing import Any, Optional

from accounts import portfolio_metrics_engine
from accounts.accounts_engine import oldest_quote_epoch
from constants import MCP_WEEK_CHANGE_SESSIONS, MCP_HELD_QUOTE_FLOOR_SECONDS, MCP_QUOTE_REFRESH_WAIT_SECONDS
from helpers.fundamentals_helpers import REVERSE_DCF_VERDICTS
from helpers.price_history_helpers import session_window_change_pct
from helpers.portfolio_service import persisted_fx_reads
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import is_synthetic_ticker

from ..envelope import envelope, iso_utc, split_units
from ..prices import refresh_behind_held_quotes, stale_holding_tickers, stale_quotes_reason
from ..scope import ACCOUNT_ALL, AccountArg, ghostfolio_scope_ids, resolve_scope
from ..server import READ_ONLY, server

_HOLDING_UNITS = {
    "amounts": "BASE_CURRENCY (base_currency) unless a field says otherwise",
    "market_price": "latest cached quote in the instrument's own currency (market_price_currency); GBp means pence, not pounds",
    "market_price_in_base_currency": "market_price converted to the base currency; null when no usable FX rate exists",
    "average_buy_price": "base currency per share",
    "gain_pct": "percent versus total_investment",
    "allocation_pct": "percent of that row's own account equity (an account's rows add up to 100), not of the whole portfolio; get_xray has portfolio-wide weights",
    "day_change": "change since the previous close, per share, in market_price_currency",
    "day_change_pct": "percent change since the previous close (regular session only)",
    "week_change_pct": f"percent change over the last {MCP_WEEK_CHANGE_SESSIONS} trading sessions: from the daily close that many sessions back to the last stored close when stored history ends at market_price (week_change_is_live false), or, from today's session open until its daily bar is stored (in session or after the close), from the stored close {MCP_WEEK_CHANGE_SESSIONS} sessions before today's session to market_price (week_change_is_live true, never stored); null (named in missing) otherwise",
    "week_change_is_live": "true when week_change_pct is measured to a market_price not yet in stored history (the live quote in session, today's close after it), false when it is measured to the last stored daily close; null when week_change_pct is null",
    "pre_market_change_pct/post_market_change_pct": "percent versus the regular close, extended-hours only; never mixed into market_price or day_change; null outside the pre- or post-market window and always null for LSE tickers",
    "extended_hours_as_of": "UTC time of the pre- or post-market tick itself (Yahoo's preMarketTime / postMarketTime), not of the dashboard's last fetch; null when the row has no extended-hours tick or Yahoo sent no time",
    "implied_fcf_cagr/expectation_gap/dcf_verdict": "Reverse DCF from the stored run (an equity-based reverse DCF at the cost of equity, not an enterprise-value/WACC model): implied_fcf_cagr is the yearly free-cash-flow growth over 10 years the market cap implies, a fraction (0.07 = 7%); expectation_gap is implied minus the company's own historical growth, in fraction points; dcf_verdict is one of " + ", ".join(REVERSE_DCF_VERDICTS) + "; all three are null when no Reverse DCF is stored or it could not be computed (get_ticker_snapshot gives the status)",
    "position_targets": "the holding's low_limit (buy) and high_limit (sell) Position Target prices in market_price_currency (GBp means pence), null when unset; change_position_target sets or clears them",
    "priced_at_cost": "true when no usable price or FX rate exists; market_value, gain_value, gain_pct and allocation_pct are then null",
    "as_of": f"oldest market quote behind the prices; Treasury Bills are priced analytically and mutual funds are priced once a day, so neither sets it. stale/freshness.behind judge each held ticker's quote on its own exchange's session (open: taken within the last {MCP_HELD_QUOTE_FLOOR_SECONDS // 60} minutes; closed: taken at or after its last close); a call that finds behind quotes first fetches them and waits up to {MCP_QUOTE_REFRESH_WAIT_SECONDS} seconds, so behind means the fetch had not finished or the exchange has just opened and its delayed feed is not yet settled, never the oldest quote across exchanges",
}


def _holding_row(h: dict, week: Optional[tuple], dcf: Optional[dict]) -> dict:
    dcf = dcf or {}
    unpriced = h["priced_at_cost"]
    return {
        "account_id": h["account_id"], "account_name": h["account_name"], "scope_id": f"acct:{h['account_id']}",
        "ticker": h["ticker"], "company_name": h["company_name"], "asset_class": h["asset_class"], "shares": h["shares"],
        "market_price": h["market_price"], "market_price_currency": h["market_price_currency"],
        "market_price_in_base_currency": h["market_price_in_base_currency"],
        "average_buy_price": h["average_buy_price"], "total_investment": h["total_investment"],
        "market_value": None if unpriced else h["market_value"],
        "gain_value": None if unpriced else h["gain_value"],
        "gain_pct": None if unpriced else h["gain_pct"],
        "allocation_pct": None if unpriced else h["allocation_pct"],
        "accumulated_dividends": h["accumulated_dividends"],
        "day_change": h["market_change_24h"], "day_change_pct": h["market_change_pct_24h"],
        "week_change_pct": None if week is None else week[0], "week_change_is_live": None if week is None else week[1],
        "pre_market_change_pct": h["pre_market_change_pct"], "post_market_change_pct": h["post_market_change_pct"],
        "extended_hours_as_of": None if h["extended_quote_time"] is None else iso_utc(h["extended_quote_time"]),
        "position_targets": {"low_limit": h["low_limit"], "high_limit": h["high_limit"]},
        "priced_at_cost": unpriced,
        "implied_fcf_cagr": dcf.get("implied_fcf_cagr"), "expectation_gap": dcf.get("expectation_gap"), "dcf_verdict": dcf.get("verdict"),
    }


_DESCRIPTION_TEXT = "Open positions per built-in Trading account (shares, cost basis, market value, P/L, allocation within the account, day change, 5-session week change, Position Targets); account is \"all\" or a scope_id from get_accounts."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _HOLDING_UNITS)


@server.tool(name="get_holdings", annotations=READ_ONLY, description=_DESCRIPTION)
def get_holdings(account: AccountArg = ACCOUNT_ALL) -> dict[str, Any]:
    scope = resolve_scope(account, allow_ghostfolio=False)
    with persisted_fx_reads():
        rows = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
        if refresh_behind_held_quotes(rows):
            rows = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
    if scope != ACCOUNT_ALL:
        account_id = int(scope.split(":", 1)[1])
        rows = [r for r in rows if r["account_id"] == account_id]

    missing = [
        f"{r['ticker']} ({r['account_name']}): no usable price or FX rate, so market value, gain and allocation are null"
        for r in rows if r["priced_at_cost"]
    ]
    missing += [
        f"{r['ticker']} ({r['account_name']}): Yahoo sent no time for the extended-hours tick, so extended_hours_as_of is null"
        for r in rows if r["extended_quote_time"] is None and (r["pre_market_change_pct"] is not None or r["post_market_change_pct"] is not None)
    ]
    week = {}
    for ticker in sorted({r["ticker"] for r in rows if r["market_price"] and not is_synthetic_ticker(r["ticker"])}):
        price = next(r["market_price"] for r in rows if r["ticker"] == ticker and r["market_price"])
        change = session_window_change_pct(ticker, price, MCP_WEEK_CHANGE_SESSIONS)
        week[ticker] = None if change is None else (round(change[0], 4), change[1])
    no_week = sorted(ticker for ticker, change in week.items() if change is None)
    if no_week:
        missing.append(f"{len(no_week)} ticker(s) have no week_change_pct because the stored daily history does not end at market_price and no move from today's session could be measured from it (history missing a session, or shorter than {MCP_WEEK_CHANGE_SESSIONS + 1} sessions): " + ", ".join(no_week))
    if scope == ACCOUNT_ALL and ghostfolio_scope_ids():
        missing.append("Ghostfolio accounts are not covered by get_holdings; get_xray includes them")
    reverse_dcf = get_reverse_dcf_values(sorted({r["ticker"] for r in rows}))
    stale = stale_holding_tickers(rows)
    return envelope(
        {"account": scope, "holdings": [_holding_row(r, week.get(r["ticker"]), reverse_dcf.get(r["ticker"])) for r in rows]},
        as_of=oldest_quote_epoch(sorted({r["ticker"] for r in rows}), skip_daily_priced=True),
        units=_INLINE_UNITS,
        missing=missing,
        behind=bool(stale), behind_reason=stale_quotes_reason(stale),
        features=("reverse_dcf",),
    )
