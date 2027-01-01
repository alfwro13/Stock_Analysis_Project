from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import Context, Elicit, ElicitationResult, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, create_model

from accounts.accounts_engine import get_combined_holdings
from config import BASE_CURRENCY
from constants import ACCOUNT_NAME_MAX_CHARS, MCP_PRETRADE_AMOUNT_MAX
from db.helpers import parse_utc_epoch
from helpers.fundamentals_helpers import REVERSE_DCF_VERDICTS, VERDICT_LOW_HURDLE, VERDICT_PERFECTION, VERDICT_STRETCHED, record_shrinking
from markets.price_age import held_risk_note
from pages.page_helpers import get_portfolio_heat_row
from helpers.portfolio_service import persisted_fx_reads
from risk.risk_orchestrator_engine import evaluate_pretrade_check
from universe.reverse_dcf_engine import get_reverse_dcf_values, main_view
from utils import clean_display_text, normalize_ticker
from risk.xray_engine import XRayScopeUnavailable

from ..envelope import FRACTION_PLACES, NIGHTLY_STALE_AFTER_SECONDS, SHRINKING_RECORD_UNITS, date_epoch, envelope, rounded, split_units
from ..freshness import pending
from ..scope import ACCOUNT_ALL, AccountArg, resolve_scope, trading_accounts, valid_ticker
from ..server import READ_ONLY, can_ask_form, server
from .get_heat_index import heat_summary
from .get_ticker_snapshot import TickerArg

AmountArg = Annotated[float, Field(gt=0, le=MCP_PRETRADE_AMOUNT_MAX, allow_inf_nan=False)]

_ALL_ACCOUNTS_TITLE = "All accounts"
_FORM_CLOSED = "The user closed the form without answering; ask in chat whether they still want the check."


def _account_field(accounts: list) -> tuple:
    choices = [{"const": ACCOUNT_ALL, "title": _ALL_ACCOUNTS_TITLE}] + [
        {"const": scope_id, "title": clean_display_text(name, ACCOUNT_NAME_MAX_CHARS) or scope_id} for scope_id, name in accounts
    ]
    return (str, Field(title="Account", json_schema_extra={"oneOf": choices}))


def _ask_buy_inputs(side: str, amount: Optional[float], account: Optional[str], ctx: Context) -> Optional[Elicit]:
    """Asks for a buy's missing amount, and for the account when none was named and there is more than one Trading account."""
    if side != "buy" or not can_ask_form(ctx):
        return None
    fields = {}
    if amount is None:
        fields["amount"] = (AmountArg, Field(title=f"Amount to add ({BASE_CURRENCY})"))
    accounts = trading_accounts() if account is None else []
    if len(accounts) > 1:
        fields["account"] = _account_field(accounts)
    if not fields:
        return None
    return Elicit("Pre-trade check: which amount and account should the Heat Index what-if use?", create_model("BuyInputs", **fields))


_UNITS = {
    "amount/proposed_value": "BASE_CURRENCY (base_currency): value of the position to add",
    "verdict": "approve, warn or reject from the Portfolio Heat Index tier after the addition (Green, Yellow, Red), same limits and weights as the Heat Index, without its step-down delay; when already Red, an addition that lowers the score (and, where VaR alone forces Red, does not raise VaR) is warn, any other is reject; advisory only (no trades are executed); null when an input could not be computed",
    "phi_score": "0-100 Portfolio Heat Index after the addition (higher is hotter)",
    "phi_score_before / tier_before": "the account's Heat Index and tier before the addition, recomputed the same way over the same holdings (can differ slightly from get_heat_index); null when an input is missing",
    "red_constraints": "every input (VaR, Correlation, Drawdown) Red after the addition; breached_constraint names the first",
    "var.pct_of_equity": "percent: 1-day 95% VaR from recent volatility as a share of equity after the addition",
    "weighted_correlation.value": "0 to 1 as in get_heat_index, after the addition",
    "max_drawdown.pct": "percent, absolute value of the account's current worst peak-to-trough fall; not re-simulated for the addition",
    "hypothetical_weight": "fraction of the new portfolio total (0.05 = 5%)",
    "new_portfolio_total_value": "BASE_CURRENCY: account value plus the addition",
    "suggested_reduced_value": "BASE_CURRENCY: the largest smaller addition reaching a better tier; null when none helps (for example a drawdown breach)",
    "reverse_dcf": "context only, never part of the verdict; equity-based reverse DCF at the cost of equity: implied_fcf_cagr is the yearly free-cash-flow growth over 10 years the market cap implies, a fraction (0.07 = 7%); expectation_gap is implied minus the company's growth over the last 4-5 years, in fraction points; verdict is one of " + ", ".join(REVERSE_DCF_VERDICTS) + SHRINKING_RECORD_UNITS + "; long_term_verdict is the same against up to 10 years and is the main verdict where present; status ok, negative_fcf, not_applicable, insufficient_data, fx_unavailable or out_of_range. null when none is stored (buys only)",
    "reverse_dcf_note": "on the main verdict: set only for a Stretched or Priced for Perfection verdict (the price assumes high growth) or Low Hurdle (modest growth), or when the company's own record is shrinking and implied growth is 0 or more; else null",
    "risk_cache_date": "YYYY-MM-DD of the nightly X-ray risk cache behind the figures",
}
_SELL_NOTE = (
    "pretrade_check only models adding a position, so it gives no verdict for a sale. "
    "The account's current Portfolio Heat Index is returned for context."
)


_DCF_NOTES = {
    VERDICT_STRETCHED: "Reverse DCF: the price already assumes high free-cash-flow growth, so there is little room for disappointment. Caution, not a verdict.",
    VERDICT_PERFECTION: "Reverse DCF: the price already assumes very high free-cash-flow growth, so there is little room for disappointment. Caution, not a verdict.",
    VERDICT_LOW_HURDLE: "Reverse DCF: the price assumes only modest free-cash-flow growth. Context, not a verdict.",
}


_SHRINKING_NOTE = "Reverse DCF: the company's cash flow or revenue has been shrinking, and the price needs at least an end to that; implied_fcf_cagr says how much growth it assumes. Caution, not a verdict."


def _reverse_dcf_context(ticker: str) -> tuple:
    row = get_reverse_dcf_values([ticker]).get(ticker)
    if row is None:
        return None, None
    context = {key: rounded(row[key], FRACTION_PLACES) for key in ("implied_fcf_cagr", "expectation_gap", "verdict", "status")}
    if row["long_term_verdict"] is not None:
        context["long_term_verdict"] = row["long_term_verdict"]
    view = main_view(row)
    growth = row["implied_fcf_cagr"]
    if growth is not None and growth >= 0 and record_shrinking(growth, view["gap"]):
        return context, _SHRINKING_NOTE
    return context, _DCF_NOTES.get(view["verdict"])


def _require_open_position(ticker: str, scope: str) -> None:
    accounts = (get_combined_holdings().get(ticker) or {}).get("accounts", [])
    if any(a.get("shares", 0) > 0 and scope in (ACCOUNT_ALL, a.get("id")) for a in accounts):
        return
    where = "any account" if scope == ACCOUNT_ALL else dict(trading_accounts()).get(scope, "that account")
    raise ToolError(f"{ticker} is not held in {where}; a sell check needs an open position.")


def _sell_context(ticker: str, scope: str) -> dict[str, Any]:
    row = get_portfolio_heat_row(scope)
    heat = None
    missing: list[str] = []
    if row is None and not pending("heat_index_method"):
        missing.append("Portfolio Heat Index has not been computed for this account (the Risk Orchestrator Scan has not run, or has no scan for it)")
    elif row is not None:
        heat, missing = heat_summary(row)
    price_note = held_risk_note() if row else None
    as_of = None if row is None else parse_utc_epoch(row["last_updated"]) or None
    return envelope(
        {"side": "sell", "ticker": ticker, "account": scope, "verdict": None, "note": _SELL_NOTE, "heat_index": heat},
        as_of=as_of, units=_INLINE_UNITS, missing=missing, stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS,
        behind=True if price_note else None, behind_reason=price_note, features=("heat_index_method",),
    )


def _buy_check(ticker: str, scope: str, amount: float) -> dict[str, Any]:
    try:
        with persisted_fx_reads():
            check = evaluate_pretrade_check(scope, ticker, amount, read_only=True)
    except XRayScopeUnavailable as e:
        raise ToolError(str(e)) from e
    missing = list(check["data_warnings"])
    if check["unavailable_inputs"]:
        missing.append(
            "No verdict: the " + ", ".join(check["unavailable_inputs"]) + " input could not be computed, and the Heat Index would count it as zero risk"
        )
    reverse_dcf, reverse_dcf_note = _reverse_dcf_context(ticker)
    return envelope(
        {
            "side": "buy", "ticker": ticker, "account": scope, "proposed_value": check["proposed_value"],
            "verdict": check["verdict"],
            "tier": check["tier"],
            "phi_score": check["phi_score"],
            "phi_score_before": check["phi_score_before"],
            "tier_before": check["tier_before"],
            "breached_constraint": check["breached_constraint"],
            "red_constraints": check["red_constraints"],
            "var": {"pct_of_equity": check["var_pct_of_equity"], "tier": check["var_tier"]},
            "weighted_correlation": {"value": check["weighted_correlation"], "tier": check["correlation_tier"]},
            "max_drawdown": {"pct": check["drawdown_pct"], "tier": check["drawdown_tier"]},
            "hypothetical_weight": check["hypothetical_weight"],
            "new_portfolio_total_value": check["new_portfolio_total_value"],
            "suggested_reduced_value": check["suggested_reduced_value"],
            "risk_cache_date": check["risk_cache_date"],
            "reverse_dcf": reverse_dcf, "reverse_dcf_note": reverse_dcf_note,
        },
        as_of=date_epoch(check["risk_cache_date"]), units=_INLINE_UNITS, missing=missing,
        stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, behind=True if check["price_note"] else None, behind_reason=check["price_note"], features=("base_currency_risk",),
    )


_DESCRIPTION_TEXT = "Advisory what-if for adding amount (in the base currency) of ticker to account (\"all\", the default, or a scope_id from get_accounts): approve, warn or reject from the Portfolio Heat Index tier after the addition (an addition that lowers an already-Red score is warn), with the score before and after, the VaR, correlation and drawdown behind it and a smaller size that would help. side buy requires amount; a client that supports forms is asked for a missing amount, and for the account when none is named and there are several. side sell gives no verdict, only the account's current Heat Index, and is refused for a ticker the account does not hold. Nothing is stored and no data is fetched: a ticker without cached price history gets no verdict."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="pretrade_check", annotations=READ_ONLY, description=_DESCRIPTION)
def pretrade_check(
    ticker: TickerArg, side: Literal["buy", "sell"], amount: Optional[AmountArg] = None, account: Optional[AccountArg] = None,
    asked: Annotated[ElicitationResult[BaseModel], Resolve(_ask_buy_inputs)] = None,
) -> dict[str, Any]:
    if asked.action != "accept":
        raise ToolError(_FORM_CLOSED)
    if asked.data is not None:
        amount = getattr(asked.data, "amount", amount)
        account = getattr(asked.data, "account", account)
    ticker = normalize_ticker(valid_ticker(ticker))
    scope = resolve_scope(account or ACCOUNT_ALL, allow_ghostfolio=True)
    if side == "sell":
        _require_open_position(ticker, scope)
        return _sell_context(ticker, scope)
    if amount is None:
        raise ToolError(f"amount is required for a buy: the value to add, in {BASE_CURRENCY}.")
    return _buy_check(ticker, scope, amount)
