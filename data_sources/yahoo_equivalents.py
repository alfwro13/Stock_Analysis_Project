"""Recalculates finviz's fundamentals to Yahoo's definitions from finviz's own quarterly statements, so a figure keeps its meaning when the source changes. Definitions and measured gaps: assets/figure_definitions.md."""
import math
from datetime import date
from typing import Optional

from helpers.fundamentals_helpers import yahoo_sector_name

FINANCIAL_SECTOR = "Financial Services"
QUARTER_MATCH_DAYS = 7          # two sources' period ends of the same quarter (52/53-week years end a few days off the calendar quarter)
YEAR_MATCH_DAYS = 20
SAME_QUARTER_BOOK_TOLERANCE = 0.03
SAME_QUARTER_INCOME_TOLERANCE = 0.05
SAME_EPS_TOLERANCE = 0.05
MIN_EPS_FOR_SHARES = 0.05
REVENUE_FACTOR_BAND = (0.2, 2.0)
# finviz key -> the yahoo_json key; Yahoo leaves one of these blank when it judges that the ratio means nothing for the company.
_YAHOO_KEYS = {"Profit Margin": "profit_margin", "ROE": "roe", "Debt/Eq": "debt_to_equity", "P/B": "price_to_book", "P/S": "price_to_sales",
               "Current Ratio": "current_ratio"}


def _ratio(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    if numerator is None or not denominator or denominator <= 0:
        return None
    value = numerator / denominator
    return value if math.isfinite(value) else None


def _days_apart(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _at(rows: list[dict], period_end: Optional[str], tolerance: int = QUARTER_MATCH_DAYS) -> Optional[int]:
    """Index of the quarter that ends on period_end, give or take tolerance days."""
    if period_end is None:
        return None
    return next((n for n, row in enumerate(rows) if _days_apart(row["period_end"], period_end) <= tolerance), None)


def _year_before(rows: list[dict], index: int) -> Optional[dict]:
    end = date.fromisoformat(rows[index]["period_end"])
    return next((row for row in rows[index + 1:] if abs((end - date.fromisoformat(row["period_end"])).days - 365) <= YEAR_MATCH_DAYS), None)


def _four_quarters(rows: list[dict], index: int, key: str) -> Optional[float]:
    """Sum of the four quarters up to index; None when one is missing or the rows are not consecutive quarters."""
    window = rows[index:index + 4]
    if len(window) < 4 or any(row[key] is None for row in window) or _days_apart(window[0]["period_end"], window[3]["period_end"]) > 300:
        return None
    return sum(row[key] for row in window)


def _finviz_debt(row: dict) -> Optional[float]:
    if row["short_term_debt"] is None or row["long_term_debt"] is None:
        return None
    return row["short_term_debt"] + row["long_term_debt"]


def recalculated(statement: dict, period_end: str, uncounted_debt: float = 0.0) -> dict:
    """{finviz key: value by Yahoo's definition} for the quarter that ends on period_end, plus "bank revenue" (four quarters); a figure without its inputs is left out. Debt to equity counts minority interest as equity, ROE divides consolidated income by the average equity of a year, a bank's revenue is net of interest cost and loan loss provisions."""
    income, balance = statement["income"], statement["balance"]
    found: dict = {}
    at_income, at_balance = _at(income, period_end), _at(balance, period_end)
    if at_balance is not None:
        debt = _finviz_debt(balance[at_balance])
        if debt is not None:
            found["Debt/Eq"] = _ratio(max(debt + uncounted_debt, 0.0), balance[at_balance]["total_equity"])
    if at_income is not None:
        earned = _four_quarters(income, at_income, "consolidated_net_income")
        year_ago = _year_before(balance, at_balance) if at_balance is not None else None
        if year_ago is not None and None not in (balance[at_balance]["total_equity"], year_ago["total_equity"]):
            found["ROE"] = _ratio(earned, (balance[at_balance]["total_equity"] + year_ago["total_equity"]) / 2)
        revenue = _four_quarters(income, at_income, "bank_revenue")
        if revenue is not None and revenue > 0:
            found["bank revenue"] = revenue
            found["Profit Margin"] = _ratio(earned, revenue)
            quarter_year_ago = _year_before(income, at_income)
            if quarter_year_ago is not None and quarter_year_ago["bank_revenue"]:
                found["Sales Q/Q"] = _ratio(income[at_income]["bank_revenue"] - quarter_year_ago["bank_revenue"], quarter_year_ago["bank_revenue"])
    return {key: value for key, value in found.items() if value is not None}


def _eps(rows: list[dict]) -> Optional[float]:
    """Earnings per share of several quarters together: their net income over their average diluted share count."""
    shares = [_diluted_shares(row) for row in rows]
    if None in shares:
        return None
    return sum(row["net_income"] for row in rows) / (sum(shares) / len(shares))


def _diluted_shares(row: dict) -> Optional[float]:
    """Net income over EPS; None for an EPS of a few cents, whose rounding to whole cents would put the count off by 10% or more."""
    usable = row["net_income"] is not None and row["eps_diluted"] is not None and abs(row["eps_diluted"]) >= MIN_EPS_FOR_SHARES
    shares = row["net_income"] / row["eps_diluted"] if usable else None
    return shares if shares and shares > 0 else None


def trailing_eps(income: list[dict], period_end: str, fiscal_year_end: Optional[str]) -> Optional[float]:
    """Yahoo's trailing EPS: the last fiscal year + this year to date - the same part of last year. Four quarterly EPS added up differ from it when the share count or the sign of the earnings changed."""
    start = _at(income, period_end)
    if start is None or fiscal_year_end is None:
        return None
    rows, year_end = income[start:], date.fromisoformat(fiscal_year_end)
    since = next((n for n, row in enumerate(rows[:4])
                  if min((d := abs((date.fromisoformat(row["period_end"]) - year_end).days) % 365), 365 - d) <= YEAR_MATCH_DAYS), None)
    if since is None or len(rows) < 4 + since or _days_apart(rows[0]["period_end"], rows[3 + since]["period_end"]) > 95 * (3 + since):
        return None
    parts = [_eps(rows[since:since + 4])] + ([_eps(rows[:since]), _eps(rows[4:4 + since])] if since else [0.0, 0.0])
    return None if None in parts else parts[0] + parts[1] - parts[2]


def _same_shares(income: list[dict], payload: dict) -> bool:
    """Whether the statement's newest four EPS add up to the EPS behind finviz's P/E: after a split or a newer report the statement no longer fits the price."""
    added = sum(row["eps_diluted"] for row in income[:4]) if len(income) >= 4 and all(row["eps_diluted"] is not None for row in income[:4]) else None
    current = payload.get("EPS (ttm)")
    return added is not None and current is not None and abs(added - current) <= max(SAME_EPS_TOLERANCE * abs(current), 0.02)


def _sales(payload: dict) -> Optional[float]:
    return _ratio(payload.get("Market Cap"), payload.get("P/S"))


def accounts_agree(pair: dict) -> Optional[bool]:
    """Whether finviz and Yahoo reported on the same accounts when the pair was stored: book value per share and net income must agree. None when neither can be compared (a fund, blank figures, or a company not reporting in dollars, whose figures finviz converts)."""
    payload, yahoo = pair["payload"], pair["yahoo"]
    if yahoo.get("financialCurrency") != "USD":
        return None
    sales, margin = _sales(payload), payload.get("Profit Margin")
    checks = (
        (_ratio(payload.get("Price"), payload.get("P/B")), yahoo.get("bookValue"), SAME_QUARTER_BOOK_TOLERANCE),
        (None if sales is None or margin is None else sales * margin, yahoo.get("netIncomeToCommon"), SAME_QUARTER_INCOME_TOLERANCE),
    )
    known = [abs(ours - theirs) <= tolerance * abs(theirs) for ours, theirs, tolerance in checks if ours is not None and theirs]
    return all(known) if known else None


def same_quarter(pair: dict) -> bool:
    return accounts_agree(pair) is True


def _uncounted_debt(statement: dict, yahoo: Optional[dict]) -> float:
    """Leases and other debt Yahoo counts and finviz does not show, as an amount at the quarter of Yahoo's last figures."""
    if not yahoo or yahoo.get("financialCurrency") != "USD" or yahoo.get("totalDebt") is None:
        return 0.0
    index = _at(statement["balance"], yahoo.get("mostRecentQuarter"))
    debt = None if index is None else _finviz_debt(statement["balance"][index])
    return 0.0 if debt is None else yahoo["totalDebt"] - debt


def _recalculation_is_closer(key: str, then: dict, pair: Optional[dict], default: bool) -> bool:
    """Which version of a figure lay closer to Yahoo's when both sources last had the same quarter; default where that cannot be measured."""
    theirs = pair["yahoo"].get({**_YAHOO_KEYS, "Sales Q/Q": "revenue_growth"}[key]) if pair else None
    plain = pair["payload"].get(key) if pair else None
    if theirs is None or plain is None or then.get(key) is None:
        return default
    scale = 100.0 if key == "Debt/Eq" else 1.0
    return abs(then[key] * scale - theirs) < abs(plain * scale - theirs)


def to_yahoo_definitions(payload: dict, statement: Optional[dict], pairs: list[dict], sector: Optional[str]) -> dict:
    """The finviz payload with each figure Yahoo defines differently recalculated, or None where it would mislead. pairs: the ticker's stored rows with Yahoo's figures, newest first."""
    converted = dict(payload)
    pair = next((p for p in pairs if same_quarter(p)), None)
    last_yahoo = pairs[0]["yahoo"] if pairs else None
    now: dict = {}
    if statement and statement["balance"]:
        uncounted = _uncounted_debt(statement, last_yahoo)
        now = recalculated(statement, statement["balance"][0]["period_end"], uncounted)
        quarter = pair["yahoo"].get("mostRecentQuarter") if pair else None
        # Judged without the uncounted debt, which comes from Yahoo's own figure and would always look right.
        then = recalculated(statement, quarter) if quarter else {}
        for key, default in (("Debt/Eq", True), ("ROE", True), ("Profit Margin", True), ("Sales Q/Q", False)):
            closer = _recalculation_is_closer(key, then, pair, default) or (key == "Debt/Eq" and uncounted != 0.0)
            if key in now and closer:
                converted[key] = now[key]
                if key == "Profit Margin":  # margin and P/S rest on the same revenue
                    converted["P/S"] = _ratio(payload.get("Market Cap"), now["bank revenue"])
        fiscal_year_end = pair["yahoo"].get("lastFiscalYearEnd") if pair else None
        eps, eps_then = (trailing_eps(statement["income"], end, fiscal_year_end) if end else None for end in (statement["balance"][0]["period_end"], quarter))
        plain, theirs = (pair["payload"].get("EPS (ttm)"), pair["yahoo"].get("trailingEps")) if pair else (None, None)
        if None not in (eps, eps_then, plain, theirs) and _same_shares(statement["income"], payload) and abs(eps_then - theirs) < abs(plain - theirs):
            converted["P/E"] = _ratio(payload.get("Price"), eps)
    if (yahoo_sector_name(sector) or yahoo_sector_name(payload.get("Sector"))) == FINANCIAL_SECTOR and "Profit Margin" not in now:
        factor = _ratio(pair["yahoo"].get("totalRevenue"), _sales(pair["payload"])) if pair else None
        known = factor is not None and REVENUE_FACTOR_BAND[0] <= factor <= REVENUE_FACTOR_BAND[1]
        for key in ("Profit Margin", "P/S"):
            converted[key] = payload[key] / factor if known and payload.get(key) is not None else None
    if pair:
        for key, column in _YAHOO_KEYS.items():
            if pair["yahoo"].get(column) is None:
                converted[key] = None
    return converted
