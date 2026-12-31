from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from accounts.treasury_bill_engine import parse_tbill_buy_txn_id
from helpers.portfolio_service import persisted_fx_reads
from risk.xray_engine import MIN_ANNUALISED_RETURNS, MIN_RETURN_DAYS, XRayScopeUnavailable, assemble_xray_report

from ..envelope import NIGHTLY_STALE_AFTER_SECONDS, ExpectedGap, date_epoch, envelope, split_units
from ..freshness import pending
from ..scope import ACCOUNT_ALL, AccountArg, resolve_scope
from ..server import READ_ONLY, server

XRAY_TOP_POSITIONS = 5
XRAY_TOP_EXPOSURES = 8
XRAY_MAX_FINDINGS = 10

_XRAY_UNITS = {
    "amounts": "BASE_CURRENCY (base_currency); cash balances are excluded everywhere",
    "weights": "fraction of the holdings' market value, cash excluded, not of cost (0.25 = 25%); ETFs are looked through for sector and geography; UK Treasury Bills count as holdings and appear as 'Cash & Equivalents' in sector, geographic and country exposure",
    "exposure_lists": f"sector_exposure, geographic_exposure, country_exposure, currency_exposure and currency_look_through list the largest {XRAY_TOP_EXPOSURES}; a last 'All others' entry carries the rest's combined weight and count, so each list adds up to 1",
    "risk.annualized_vol": "fraction (0.2 = 20% a year)",
    "risk.max_drawdown": "fraction, negative (-0.18 = an 18% fall from the peak), current mix over the last 252 days",
    "risk.sharpe_ratio": "yearly, on risk.return_days daily returns of today's mix; past, not a forecast. sharpe_range is its 95% range [low, high]: when it includes 0, say the record is too short to tell skill from luck",
    "risk.var_95_1d": "BASE_CURRENCY: 1-day 95% Value at Risk from recent volatility, as in get_heat_index",
    "risk.var_95_1d_undiversified": "BASE_CURRENCY: var_95_1d if every holding fell together; a what-if, not a forecast or maximum loss; never compare with Heat Index limits",
    "risk.portfolio_beta": "versus risk.benchmark, 5-day returns over up to 2 years",
    "correlation": "-1 to 1, pairs of holdings, 5-day returns over up to 2 years; correlation.weighted is 0 to 1 as in get_heat_index (weighted_correlation)",
    "geographic_exposure": "by continent (look-through); see country_exposure",
    "country_exposure": "by country (look-through): a stock counts fully toward its Yahoo country; an ETF or fund is split by its top-10 holdings' countries rescaled to 100% (from the stored profile, else the exchange suffix); 'Unknown' has no known country; code is ISO 3166-1 alpha-2 ('' when not mapped)",
    "currency_exposure": "weight by the currency each position is quoted in (a GBP-listed S&P 500 ETF counts as GBP)",
    "currency_look_through": "weight by underlying currency, an estimate: an ETF or fund is split by its country_exposure countries' currencies, a currency-hedged one counts in its hedge currency; shares keep their quote currency, T-Bills the currency they were bought in; 'UNKNOWN' could not be resolved",
    "income.weighted_dividend_yield": "fraction (0.02 = 2%): sum of weight x yield over holdings with a known yield (a non-payer counts as 0); null when none is known",
    "income.projected_annual_income": "BASE_CURRENCY per year: sum of value x yield over holdings with a known yield; null when none is known",
    "income.dividend_covered_weight": "fraction of the holdings' market value with a known yield (the yield and income figures leave the rest out); UK Treasury Bills pay no dividend and are never covered (expected, not missing)",
    "findings": "breaches of the X-Ray Allocation Targets in Settings: the first findings_cap of findings_total in report order; targets_checked counts every target evaluated",
    "risk_cache_date": "UTC date of the nightly risk cache behind beta, volatility and correlation (as_of is that date at 00:00 UTC)",
}


def _xray_findings(recommendations: dict) -> tuple[int, list]:
    checked = 0
    findings = []
    for section, items in recommendations.items():
        for item in items:
            checked += 1
            if item["status"] in ("exceeds", "below"):
                findings.append({
                    "section": section, "target": item["category"], "status": item["status"],
                    "current_value": item["current_value"], "min": item["min"], "max": item["max"],
                    "unit": item["unit"], "message": item["message"],
                    **({"covered_weight": item["covered_weight"]} if "covered_weight" in item else {}),
                })
    return checked, findings


def _top_exposures(entries: list, label_key: str, keys: tuple) -> list:
    top = [{key: e[key] for key in keys} for e in entries[:XRAY_TOP_EXPOSURES]]
    rest = entries[XRAY_TOP_EXPOSURES:]
    if rest:
        top.append({
            **{key: "" for key in keys}, label_key: "All others",
            "weight": round(sum(e["weight"] for e in rest), 4), "count": len(rest),
        })
    return top


def _income_gaps(income: dict, holdings: list) -> list:
    tbill_weight = sum(
        h["weight"] for h in holdings
        if h.get("dividend_yield_pct") is None and parse_tbill_buy_txn_id(h["symbol"]) is not None
    )
    gaps = []
    if tbill_weight > 0:
        gaps.append(ExpectedGap(
            f"income.dividend_covered_weight: UK Treasury Bills ({tbill_weight:.1%} of the holdings' market value) "
            "pay no dividend, so the yield and income figures leave them out"
        ))
    unexplained = 1 - income["dividend_covered_weight"] - tbill_weight
    if income["weighted_dividend_yield"] is None and unexplained > 0.0001:
        gaps.append("income.weighted_dividend_yield: no holding has a stored dividend yield")
    elif unexplained > 0.0001:
        gaps.append(
            f"income.dividend_covered_weight: dividend yield known for {income['dividend_covered_weight']:.1%} "
            "of the holdings' market value; the yield and income figures leave the rest out"
            + (" (Treasury Bills are listed under expected)" if tbill_weight > 0 else "")
        )
    return gaps


# Read from the nightly caches that are keyed by base currency, so empty until the job has written them
_CACHE_FIGURES = ("portfolio_beta", "annualized_vol", "avg_pairwise_correlation", "max_pairwise_correlation")


def _xray_summary(report: dict, caches_pending: bool = False) -> tuple[dict, list]:
    risk = report["risk_metrics"]
    holdings = report["holdings"]
    checked, findings = _xray_findings(report["recommendations"])
    most_correlated = sorted(
        (h for h in holdings if h["max_pairwise_correlation"] is not None),
        key=lambda h: h["max_pairwise_correlation"], reverse=True,
    )[:3]
    days = risk["return_days"]
    days_needed = {"max_drawdown": MIN_RETURN_DAYS, "sharpe_ratio": MIN_ANNUALISED_RETURNS}
    missing = [
        ExpectedGap(f"risk.{key}: needs {days_needed[key]} days of returns shared by all holdings, {days} exist (see data_warnings)")
        if days and days < days_needed.get(key, 0)
        else f"risk.{key}: not available (see data_warnings)"
        for key in ("portfolio_beta", "annualized_vol", "max_drawdown", "var_95_1d", "sharpe_ratio")
        if risk[key] is None and not (caches_pending and key in _CACHE_FIGURES)
    ]
    missing += [
        f"correlation.{label}: not available (see data_warnings)"
        for label, key in (("weighted", "weighted_correlation"), ("average", "avg_pairwise_correlation"), ("maximum", "max_pairwise_correlation"))
        if risk[key] is None and not (caches_pending and key in _CACHE_FIGURES)
    ]
    unknown_country = next((c["weight"] for c in report["country_allocation"] if c["name"] == "Unknown"), 0.0)
    if unknown_country > 0:
        missing.append(f"country_exposure.Unknown: {unknown_country:.1%} of the holdings' market value has no known country")
    unknown_currency = next((c["weight"] for c in report["currency_look_through"] if c["currency"] == "UNKNOWN"), 0.0)
    if unknown_currency > 0:
        missing.append(f"currency_look_through.UNKNOWN: the underlying currency of {unknown_currency:.1%} of the holdings' market value is not known")
    income = report["income"]
    missing += _income_gaps(income, holdings)
    data = {
        "scope_id": report["account_id"],
        "portfolio_total_value": report["portfolio_total_value"],
        "portfolio_total_investment": report["portfolio_total_investment"],
        "positions": len(holdings),
        "concentration": {
            **{key: report["concentration"][key] for key in ("hhi", "top5_weight", "top10_weight")},
            "largest_positions": [
                {key: h[key] for key in ("symbol", "name", "weight", "value")} for h in holdings[:XRAY_TOP_POSITIONS]
            ],
        },
        "risk": {key: risk[key] for key in ("portfolio_beta", "annualized_vol", "max_drawdown", "var_95_1d", "var_95_1d_undiversified", "sharpe_ratio", "sharpe_range", "return_days", "benchmark")},
        "risk_cache_date": risk["cache_date"],
        "correlation": {
            "weighted": risk["weighted_correlation"],
            "average": risk["avg_pairwise_correlation"],
            "maximum": risk["max_pairwise_correlation"],
            "most_correlated_holdings": [
                {"symbol": h["symbol"], "max_pairwise_correlation": h["max_pairwise_correlation"]} for h in most_correlated
            ],
        },
        "sector_exposure": _top_exposures(report["sector_allocation"], "name", ("name", "weight")),
        "geographic_exposure": _top_exposures(report["geographic_allocation"], "name", ("name", "weight")),
        "country_exposure": _top_exposures(report["country_allocation"], "name", ("name", "code", "weight")),
        "currency_exposure": _top_exposures(report["fx_exposure"], "currency", ("currency", "weight")),
        "currency_look_through": _top_exposures(report["currency_look_through"], "currency", ("currency", "weight")),
        "income": {key: income[key] for key in ("weighted_dividend_yield", "projected_annual_income", "dividend_covered_weight")},
        "targets_checked": checked,
        "findings_total": len(findings),
        "findings_cap": XRAY_MAX_FINDINGS,
        "findings": findings[:XRAY_MAX_FINDINGS],
        "data_warnings": report["data_warnings"],
    }
    return data, missing


_DESCRIPTION_TEXT = "Portfolio X-ray summary: concentration, beta, volatility, drawdown, VaR, correlation, sector, continent, country and currency exposure and breaches of the X-Ray Allocation Targets; account is \"all\" or a scope_id from get_accounts."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _XRAY_UNITS)


@server.tool(name="get_xray", annotations=READ_ONLY, description=_DESCRIPTION)
def get_xray(account: AccountArg = ACCOUNT_ALL) -> dict[str, Any]:
    scope = resolve_scope(account, allow_ghostfolio=True)
    try:
        with persisted_fx_reads():
            report = assemble_xray_report(scope)
    except XRayScopeUnavailable as e:
        raise ToolError(str(e)) from e
    data, missing = _xray_summary(report, caches_pending=bool(pending("base_currency_risk")))
    return envelope(
        data, as_of=date_epoch(report["risk_metrics"]["cache_date"]), units=_INLINE_UNITS, missing=missing,
        stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, behind=True if report["price_note"] else None, behind_reason=report["price_note"], features=("base_currency_risk",),
    )
