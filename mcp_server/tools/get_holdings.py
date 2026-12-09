from typing import Any, Optional

from accounts import portfolio_metrics_engine
from accounts.accounts_engine import newest_quote_epoch, oldest_quote_epoch, quote_epochs
from constants import MCP_WEEK_CHANGE_SESSIONS, MCP_HELD_QUOTE_FLOOR_SECONDS, MCP_QUOTE_REFRESH_WAIT_SECONDS
from helpers.price_history_helpers import LAGGING_PRICE_MAX_BARS, session_window_change_pct
from helpers.portfolio_service import persisted_fx_reads
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import is_synthetic_ticker

from ..envelope import FRACTION_PLACES, PERCENT_PLACES, PRICE_PLACES, REVERSE_DCF_COLUMNS_UNITS, envelope, iso_utc, rounded, split_units
from ..prices import refresh_behind_held_quotes, stale_holding_tickers, stale_quotes_reason
from ..scope import ACCOUNT_ALL, AccountArg, ghostfolio_scope_ids, resolve_scope
from ..server import READ_ONLY, server

_HOLDING_UNITS = {
    "amounts": "BASE_CURRENCY (base_currency) unless a field says otherwise",
    "market_price": "latest cached quote in market_price_currency (GBp = pence, not pounds)",
    "market_price_in_base_currency": "market_price in the base currency; null without a usable FX rate",
    "average_buy_price": "base currency per share",
    "gain_pct": "percent versus total_investment",
    "allocation_pct": "percent of the row's own account equity (an account's rows add to 100), not of the whole portfolio (get_xray has that)",
    "day_change": "per share since the previous close, in market_price_currency",
    "day_change_pct": "percent since the previous close (regular session only)",
    "week_change_pct": f"percent over the last {MCP_WEEK_CHANGE_SESSIONS} sessions: to the stored close equal to market_price when stored history ends there or up to {LAGGING_PRICE_MAX_BARS} bars later (week_change_is_live false); from today's open until today's bar is stored, from the close {MCP_WEEK_CHANGE_SESSIONS} sessions before today to market_price (week_change_is_live true); otherwise null (named in missing)",
    "week_change_is_live": "true when week_change_pct runs to a market_price not yet in stored history (live quote, or today's close before its bar is stored); null with week_change_pct",
    "pre_market_change_pct/post_market_change_pct": "percent versus the regular close, extended hours only, never mixed into market_price or day_change; omitted outside those windows and always for LSE",
    "extended_hours_as_of": "UTC time of the extended-hours tick itself (Yahoo preMarketTime / postMarketTime), not the fetch time; omitted without a tick or time",
    "implied_fcf_cagr/expectation_gap/dcf_verdict": REVERSE_DCF_COLUMNS_UNITS,
    "position_targets": "low_limit (buy) and high_limit (sell) Position Target prices in market_price_currency (GBp = pence); each limit and the whole key omitted when unset; change_position_target sets or clears them",
    "priced_at_cost": "true when no usable price or FX rate exists; market_value, gain_value, gain_pct and allocation_pct are then null",
    "market_price_as_of": "UTC time of the quote behind market_price; null for Treasury Bills, Pension and unpriced rows",
    "as_of": f"newest quote behind the prices (Treasury Bills and mutual funds aside). stale judges each quote on its own exchange (open: within {MCP_HELD_QUOTE_FLOOR_SECONDS // 60} minutes; closed: at or after its last close); behind quotes are fetched first with a {MCP_QUOTE_REFRESH_WAIT_SECONDS}-second wait, so behind means that fetch had not finished or the exchange just opened, never the oldest quote across exchanges",
}


def _holding_row(h: dict, week: Optional[tuple], dcf: Optional[dict], quote_epoch: Optional[float]) -> dict:
    dcf = dcf or {}
    unpriced = h["priced_at_cost"]
    row = {
        "account_id": h["account_id"], "account_name": h["account_name"], "scope_id": f"acct:{h['account_id']}",
        "ticker": h["ticker"], "company_name": h["company_name"], "asset_class": h["asset_class"], "shares": h["shares"],
        "market_price": rounded(h["market_price"], PRICE_PLACES), "market_price_currency": h["market_price_currency"],
        "market_price_as_of": None if quote_epoch is None else iso_utc(quote_epoch),
        "market_price_in_base_currency": h["market_price_in_base_currency"],
        "average_buy_price": rounded(h["average_buy_price"], PRICE_PLACES), "total_investment": h["total_investment"],
        "market_value": None if unpriced else h["market_value"],
        "gain_value": None if unpriced else h["gain_value"],
        "gain_pct": None if unpriced else h["gain_pct"],
        "allocation_pct": None if unpriced else h["allocation_pct"],
        "accumulated_dividends": h["accumulated_dividends"],
        "day_change": rounded(h["market_change_24h"], PRICE_PLACES), "day_change_pct": rounded(h["market_change_pct_24h"], PERCENT_PLACES),
        "week_change_pct": None if week is None else week[0], "week_change_is_live": None if week is None else week[1],
        "priced_at_cost": unpriced,
        "implied_fcf_cagr": rounded(dcf.get("implied_fcf_cagr"), FRACTION_PLACES), "expectation_gap": rounded(dcf.get("expectation_gap"), FRACTION_PLACES),
        "dcf_verdict": dcf.get("verdict"),
    }
    optional = {
        "pre_market_change_pct": rounded(h["pre_market_change_pct"], PERCENT_PLACES),
        "post_market_change_pct": rounded(h["post_market_change_pct"], PERCENT_PLACES),
        "extended_hours_as_of": None if h["extended_quote_time"] is None else iso_utc(h["extended_quote_time"]),
        "position_targets": {key: rounded(h[key], PRICE_PLACES) for key in ("low_limit", "high_limit") if h[key] is not None},
    }
    return {**row, **{key: value for key, value in optional.items() if value not in (None, {})}}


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
        f"{r['ticker']} ({r['account_name']}): Yahoo sent no time for the extended-hours tick, so extended_hours_as_of is omitted"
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
    tickers = sorted({r["ticker"] for r in rows})
    epochs = quote_epochs(tickers)
    return envelope(
        {"account": scope, "holdings": [_holding_row(r, week.get(r["ticker"]), reverse_dcf.get(r["ticker"]), epochs.get(r["ticker"])) for r in rows]},
        as_of=newest_quote_epoch(tickers, skip_daily_priced=True),
        freshness_as_of=oldest_quote_epoch(tickers, skip_daily_priced=True),
        units=_INLINE_UNITS,
        missing=missing,
        behind=bool(stale), behind_reason=stale_quotes_reason(stale),
        features=("reverse_dcf",),
    )
