from typing import Annotated, Any, Optional

from pydantic import Field

from accounts import portfolio_metrics_engine
from accounts.accounts_engine import exchange_quote_times, newest_quote_time, oldest_quote_epoch, quote_times
from constants import MCP_HOLDINGS_MAX_TICKERS, MCP_TICKER_MAX_CHARS, MCP_WEEK_CHANGE_SESSIONS, MCP_HELD_QUOTE_FLOOR_SECONDS, MCP_QUOTE_REFRESH_WAIT_SECONDS
from db.helpers import get_alert_signal_rows, get_mutual_fund_tickers
from helpers.price_history_helpers import LAGGING_PRICE_MAX_BARS, session_window_change_pct
from helpers.portfolio_service import persisted_fx_reads
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import is_synthetic_ticker, normalize_ticker

from .. import freshness
from ..envelope import COMPOSITE_SCORE_UNITS, FRACTION_PLACES, PERCENT_PLACES, PRICE_PLACES, REVERSE_DCF_COLUMNS_UNITS, SCORE_PLACES, envelope, iso_utc, rounded, split_units, without_nulls
from ..prices import judging_time, refresh_behind_held_quotes, stale_holding_tickers, stale_quotes_reason, use_live_prices
from ..scope import ACCOUNT_ALL, AccountArg, ghostfolio_scope_ids, resolve_scope, valid_ticker
from ..server import READ_ONLY, server

TickersArg = Annotated[Optional[list[Annotated[str, Field(max_length=MCP_TICKER_MAX_CHARS)]]], Field(
    min_length=1, max_length=MCP_HOLDINGS_MAX_TICKERS,
    description="only the positions in these tickers, for a much shorter answer (left out: every position); not_held lists those without a position in the account scope",
)]

_HOLDING_UNITS = {
    "tickers": "market data once per held ticker (keyed by ticker); a key left out is null (not available), never zero",
    "accounts": "one entry per Trading account (scope_id, account_name) with its positions: shares, cost, value, P/L, allocation, dividends and Position Targets of that account; each position's ticker keys into tickers; a key left out is null",
    "amounts": "BASE_CURRENCY (base_currency) unless a field says otherwise",
    "market_price": "latest cached quote in market_price_currency (GBp = pence, not pounds)",
    "market_price_in_base_currency": "null without a usable FX rate",
    "average_buy_price": "base currency per share",
    "gain_pct": "percent versus total_investment",
    "allocation_pct": "percent of its own account's equity (an account's positions add to 100), not of the whole portfolio (get_xray has that)",
    "day_change": "per share since the previous close, in market_price_currency",
    "day_change_pct": "percent since the previous close (regular session only)",
    "week_change_pct": f"percent over the last {MCP_WEEK_CHANGE_SESSIONS} sessions: when market_price is from a session after the last stored close (by its quote time, not for funds, or its previous close is that close), from the close {MCP_WEEK_CHANGE_SESSIONS} sessions before that session (week_change_is_live true); else to the stored close equal to market_price, the last one or up to {LAGGING_PRICE_MAX_BARS} bars back (false); except for funds, from today's open until today's bar is stored at it, from {MCP_WEEK_CHANGE_SESSIONS} sessions before today (true); also from {MCP_WEEK_CHANGE_SESSIONS} sessions before the last bar when that bar is a provisional close of market_price's session (true); otherwise null (named in missing)",
    "week_change_is_live": "true when week_change_pct runs to a market_price not yet in stored history (live quote, today's close before its bar is stored at it, or a fund NAV one session ahead of stored history); left out with week_change_pct",
    "pre_market_change_pct/post_market_change_pct": "percent versus the regular close, extended hours only, never mixed into market_price or day_change; omitted outside those windows and always for LSE",
    "extended_hours_as_of": "UTC time of the extended-hours tick itself, not the fetch time; omitted without one",
    "implied_fcf_cagr/expectation_gap/dcf_verdict/dcf_long_term_verdict": REVERSE_DCF_COLUMNS_UNITS,
    "overall_signal/composite_score": f"Quant Score Band and its {COMPOSITE_SCORE_UNITS}",
    "position_targets": "low_limit (buy) and high_limit (sell) Position Target prices in market_price_currency (GBp = pence); each limit and the whole key omitted when unset; change_position_target sets or clears them",
    "priced_at_cost": "present (true) only when no usable price or FX rate exists; market_value, gain_value, gain_pct and allocation_pct are then left out",
    "market_price_as_of": "UTC time the price was made (fetch time if unknown); left out for Treasury Bills, Pension and unpriced tickers",
    "as_of": f"newest quote behind the prices (Treasury Bills and mutual funds aside). stale judges each quote on its own exchange (open: within {MCP_HELD_QUOTE_FLOOR_SECONDS // 60} minutes; closed: at or after its last close); behind quotes are fetched first with a {MCP_QUOTE_REFRESH_WAIT_SECONDS}-second wait, so behind means that fetch had not finished or the exchange just opened, never the oldest quote across exchanges",
}


def _ticker_block(h: dict, week: Optional[tuple], dcf: Optional[dict], quote_epoch: Optional[float], signal: Optional[dict]) -> dict:
    dcf, signal = dcf or {}, signal or {}
    return without_nulls({
        "company_name": h["company_name"], "asset_class": h["asset_class"],
        "market_price": rounded(h["market_price"], PRICE_PLACES), "market_price_currency": h["market_price_currency"],
        "market_price_as_of": None if quote_epoch is None else iso_utc(quote_epoch),
        "market_price_in_base_currency": h["market_price_in_base_currency"],
        "day_change": rounded(h["market_change_24h"], PRICE_PLACES), "day_change_pct": rounded(h["market_change_pct_24h"], PERCENT_PLACES),
        "week_change_pct": None if week is None else week[0], "week_change_is_live": None if week is None else week[1],
        "pre_market_change_pct": rounded(h["pre_market_change_pct"], PERCENT_PLACES),
        "post_market_change_pct": rounded(h["post_market_change_pct"], PERCENT_PLACES),
        "extended_hours_as_of": None if h["extended_quote_time"] is None else iso_utc(h["extended_quote_time"]),
        "implied_fcf_cagr": rounded(dcf.get("implied_fcf_cagr"), FRACTION_PLACES), "expectation_gap": rounded(dcf.get("expectation_gap"), FRACTION_PLACES),
        "dcf_verdict": dcf.get("verdict"), "dcf_long_term_verdict": dcf.get("long_term_verdict"),
        "overall_signal": signal.get("overall_signal"), "composite_score": rounded(signal.get("composite_score"), SCORE_PLACES),
    })


def _position(h: dict) -> dict:
    unpriced = h["priced_at_cost"]
    return without_nulls({
        "ticker": h["ticker"], "shares": h["shares"],
        "average_buy_price": rounded(h["average_buy_price"], PRICE_PLACES), "total_investment": h["total_investment"],
        "market_value": None if unpriced else h["market_value"],
        "gain_value": None if unpriced else h["gain_value"],
        "gain_pct": None if unpriced else h["gain_pct"],
        "allocation_pct": None if unpriced else h["allocation_pct"],
        "accumulated_dividends": h["accumulated_dividends"],
        "priced_at_cost": True if unpriced else None,
        "position_targets": {key: rounded(h[key], PRICE_PLACES) for key in ("low_limit", "high_limit") if h[key] is not None},
    })


def _holdings_data(rows: list, week: dict, reverse_dcf: dict, epochs: dict, signals: dict) -> dict:
    tickers = {}
    accounts = {}
    for h in rows:
        if h["ticker"] not in tickers:
            tickers[h["ticker"]] = _ticker_block(h, week.get(h["ticker"]), reverse_dcf.get(h["ticker"]), epochs.get(h["ticker"]), signals.get(h["ticker"]))
        scope_id = f"acct:{h['account_id']}"
        account = accounts.setdefault(scope_id, {"scope_id": scope_id, "account_name": h["account_name"], "positions": []})
        account["positions"].append(_position(h))
    return {"tickers": tickers, "accounts": list(accounts.values())}


_DESCRIPTION_TEXT = "Open positions per built-in Trading account (shares, cost basis, market value, P/L, allocation within the account, Position Targets), with each held ticker's market data (price, day change, 5-session week change, Reverse DCF) once in tickers; account is \"all\" or a scope_id from get_accounts."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _HOLDING_UNITS)


@server.tool(name="get_holdings", annotations=READ_ONLY, description=_DESCRIPTION)
def get_holdings(account: AccountArg = ACCOUNT_ALL, tickers: TickersArg = None) -> dict[str, Any]:
    scope = resolve_scope(account, allow_ghostfolio=False)
    wanted = None if tickers is None else list(dict.fromkeys(normalize_ticker(valid_ticker(t)) for t in tickers))
    use_live_prices()
    judged_at = judging_time()
    with persisted_fx_reads():
        rows = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
        if refresh_behind_held_quotes(rows, judged_at):
            rows = portfolio_metrics_engine.holdings_with_metrics_all_accounts()["holdings"]
    if scope != ACCOUNT_ALL:
        account_id = int(scope.split(":", 1)[1])
        rows = [r for r in rows if r["account_id"] == account_id]
    not_held = []
    if wanted is not None:
        rows = [r for r in rows if normalize_ticker(r["ticker"]) in wanted]
        held = {normalize_ticker(r["ticker"]) for r in rows}
        not_held = [t for t in wanted if t not in held]

    missing = [
        f"{r['ticker']} ({r['account_name']}): no usable price or FX rate, so market value, gain and allocation are null"
        for r in rows if r["priced_at_cost"]
    ]
    missing += [
        f"{r['ticker']} ({r['account_name']}): Yahoo sent no time for the extended-hours tick, so extended_hours_as_of is omitted"
        for r in rows if r["extended_quote_time"] is None and (r["pre_market_change_pct"] is not None or r["post_market_change_pct"] is not None)
    ]
    week = {}
    priced = sorted({r["ticker"] for r in rows if r["market_price"] and not is_synthetic_ticker(r["ticker"])})
    funds = get_mutual_fund_tickers(priced)
    made_at = exchange_quote_times(priced)
    for ticker in priced:
        row = next(r for r in rows if r["ticker"] == ticker and r["market_price"])
        price, day_change = row["market_price"], row["market_change_24h"]
        change = session_window_change_pct(ticker, price, MCP_WEEK_CHANGE_SESSIONS, None if day_change is None else price - day_change, fund=ticker in funds, quote_time=made_at.get(ticker))
        week[ticker] = None if change is None else (round(change[0], 4), change[1])
    no_week = sorted(ticker for ticker, change in week.items() if change is None)
    if no_week:
        missing.append(f"{len(no_week)} ticker(s) have no week_change_pct because the stored daily history lacks the close {MCP_WEEK_CHANGE_SESSIONS} sessions back, or holds no close that matches market_price or its previous close: " + ", ".join(no_week))
    if scope == ACCOUNT_ALL and ghostfolio_scope_ids():
        missing.append("Ghostfolio accounts are not covered by get_holdings; get_xray includes them")
    reverse_dcf = get_reverse_dcf_values(sorted({r["ticker"] for r in rows}))
    missing += freshness.missed_lines({"reverse_dcf": [(reverse_dcf.get(r["ticker"]) or {}).get("implied_fcf_cagr") for r in rows]})
    stale = stale_holding_tickers(rows, judged_at)
    held_tickers = sorted({r["ticker"] for r in rows})
    return envelope(
        {"account": scope, **_holdings_data(rows, week, reverse_dcf, quote_times(held_tickers), get_alert_signal_rows(held_tickers)), **({"not_held": not_held} if not_held else {})},
        as_of=newest_quote_time(held_tickers),
        freshness_as_of=oldest_quote_epoch(held_tickers, skip_daily_priced=True),
        units=_INLINE_UNITS,
        missing=missing,
        behind=bool(stale), behind_reason=stale_quotes_reason(stale),
        features=("reverse_dcf",),
    )
