"""The figures the app takes from outside sources: one name, unit and period each, and how every source's figure becomes the same figure. The words (formula, cause of each gap) are in assets/figure_definitions.md, which the tests hold equal to this table; a source or figure in use without an entry here fails them."""
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, NamedTuple, Optional

from data_sources.types import Dataset
from helpers.fundamentals_helpers import debt_to_equity_percent_scale, yahoo_sector_name

YAHOO, FINVIZ, LSEDATA = "yahoo", "finviz", "lsedata"


class Use(str, Enum):
    AS_IS = "as it is"  # the same figure, unit changes included
    CONVERTED = "converted"  # moved onto Yahoo's basis (adjusted prices, Yahoo's contract month)
    RECALCULATED = "recalculated"  # rebuilt from the source's own inputs
    NEVER = "never"  # another figure under a similar name


class Gap(NamedTuple):
    """Recorded relative difference from Yahoo's figure, the source's figure as it is: median and 90th percentile over companies."""

    median: float
    p90: float


class Agreement(NamedTuple):
    """Recorded share of company-years within 1% of Yahoo's annual statement, companies outside finance; None when not measured."""

    us: Optional[float]
    uk: Optional[float]


@dataclass(frozen=True)
class Check:
    """How far the source's figure may lie from Yahoo's. floor is an absolute difference that always agrees, for values near zero; scaled figures move with the price, so the source's value is moved to the price of Yahoo's file first; a figure that does not notify differs by definition, analyst panel or update time and is stored and shown only. tolerance None: the two must be equal."""

    tolerance: Optional[float]
    floor: float = 0.0
    scaled: bool = False
    notifies: bool = True
    convert: Optional[Callable] = None


@dataclass(frozen=True)
class SourceRule:
    field: str
    use: Use = Use.AS_IS
    check: Optional[Check] = None
    gap: Optional[Gap] = None
    lender_gap: Optional[Gap] = None
    agreement: Optional[Agreement] = None


@dataclass(frozen=True)
class Figure:
    key: str
    name: str
    unit: str
    period: str
    dataset: Dataset
    sources: dict = field(default_factory=dict)


RATIO, FRACTION, PERCENT, PERCENT_SCALE = "ratio", "fraction", "percent", "percent scale"
QUOTE_UNIT, QUOTE_CURRENCY, REPORTING, NAMED_CURRENCY = "quote unit", "quote currency", "reporting currency", "currency stored with it"
SHARES, COUNT, ISO_DATE, TEXT = "shares", "count", "ISO date", "text"
LATEST, QUARTER_END, TTM, YEAR, SESSION = "latest", "latest quarter", "last 12 months", "fiscal year", "session"


def _info(key, name, unit, period, yahoo, finviz=None, lsedata=None, dataset=Dataset.INFO) -> Figure:
    rules = {YAHOO: SourceRule(yahoo) if isinstance(yahoo, str) else yahoo, FINVIZ: finviz, LSEDATA: lsedata}
    return Figure(key, name, unit, period, dataset, {source: rule for source, rule in rules.items() if rule})


def _line(label, lsedata, us, uk, unit=REPORTING) -> Figure:
    return Figure(label, label, unit, YEAR, Dataset.STATEMENTS,
                  {YAHOO: SourceRule(label), LSEDATA: SourceRule(lsedata, agreement=Agreement(us, uk))})


_NEVER = Use.NEVER
_RECALC = Use.RECALCULATED

FIGURES: tuple[Figure, ...] = (
    # Fundamental columns of stock_signals
    _info("trailing_pe", "Trailing P/E", RATIO, TTM, "trailingPE",
          SourceRule("P/E", _RECALC, Check(0.03, scaled=True, notifies=False), Gap(0.0015, 0.019), Gap(0.0009, 0.0047)), SourceRule("pe_ratio", _NEVER)),
    _info("forward_pe", "Forward P/E", RATIO, "next fiscal year", "forwardPE",
          SourceRule("Forward P/E", check=Check(0.03, scaled=True, notifies=False), gap=Gap(0.0040, 0.033), lender_gap=Gap(0.0050, 0.021))),
    _info("peter_lynch_peg", "Peter Lynch PEG", RATIO, LATEST, "earningsGrowth", SourceRule("PEG", _NEVER)),
    _info("price_to_book", "Price/Book", RATIO, QUARTER_END, "priceToBook",
          SourceRule("P/B", check=Check(0.03, scaled=True, notifies=False), gap=Gap(0.0003, 0.0033), lender_gap=Gap(0.0014, 0.047))),
    _info("price_to_sales", "Price/Sales", RATIO, TTM, "priceToSalesTrailing12Months",
          SourceRule("P/S", _RECALC, Check(0.03, scaled=True), Gap(0.0005, 0.0091), Gap(0.37, 0.53))),
    _info("market_cap", "Market Cap", QUOTE_CURRENCY, LATEST, "marketCap",
          SourceRule("Market Cap", check=Check(0.03, scaled=True), gap=Gap(0.00003, 0.0030), lender_gap=Gap(0.00003, 0.0004)), SourceRule("market_cap", _NEVER)),
    _info("free_cash_flow", "Free Cash Flow", REPORTING, TTM, "Free Cash Flow", SourceRule("P/FCF", _NEVER)),
    _info("operating_cash_flow", "Operating Cash Flow", REPORTING, TTM, "operatingCashflow"),
    _info("profit_margin", "Profit Margin", FRACTION, TTM, "profitMargins",
          SourceRule("Profit Margin", _RECALC, Check(0.05, floor=0.005), Gap(0.0003, 0.011), Gap(0.38, 0.53))),
    _info("roe", "ROE", FRACTION, TTM, "returnOnEquity",
          SourceRule("ROE", _RECALC, Check(0.05, floor=0.005, notifies=False), Gap(0.0003, 0.048), Gap(0.0013, 0.14))),
    _info("revenue_growth", "Revenue Growth", FRACTION, "one quarter against a year earlier", "revenueGrowth",
          SourceRule("Sales Q/Q", _RECALC, Check(0.05, floor=0.005), Gap(0.0010, 0.050), Gap(0.30, 2.26))),
    _info("debt_to_equity", "Debt/Equity", PERCENT_SCALE, QUARTER_END, "debtToEquity",
          SourceRule("Debt/Eq", _RECALC, Check(0.05, floor=1.0, notifies=False, convert=debt_to_equity_percent_scale), Gap(0.010, 0.11), Gap(0.077, 0.62))),
    _info("current_ratio", "Current Ratio", RATIO, QUARTER_END, "currentRatio",
          SourceRule("Current Ratio", check=Check(0.05, floor=0.02), gap=Gap(0.0015, 0.026), lender_gap=Gap(0.27, 1.3))),
    _info("expense_ratio", "Expense Ratio", FRACTION, "a year", "netExpenseRatio", SourceRule("Expense")),
    _info("dividend_yield", "Dividend Yield", FRACTION, "forward", "dividendYield",
          SourceRule("Dividend Est. Yield", check=Check(0.10, floor=0.0005, notifies=False), gap=Gap(0.032, 0.19), lender_gap=Gap(0.051, 0.092)),
          SourceRule("dividend_yield", _NEVER)),
    _info("ex_dividend_date", "Ex-Dividend Date", ISO_DATE, LATEST, "exDividendDate", SourceRule("Dividend Ex-Date", check=Check(None)), SourceRule("ex_date")),
    _info("target_price", "Target Price", QUOTE_UNIT, LATEST, "targetMeanPrice",
          SourceRule("Target Price", check=Check(0.05, notifies=False), gap=Gap(0.010, 0.040), lender_gap=Gap(0.0070, 0.016))),
    _info("analyst_rating", "Analyst Rating", TEXT, LATEST, "recommendationKey", SourceRule("Recom")),
    _info("recommendation_mean", "Analyst Rating Mean", "1 (strong buy) to 5 (sell)", LATEST, "recommendationMean",
          SourceRule("Recom", check=Check(0.25, notifies=False), gap=Gap(0.036, 0.098), lender_gap=Gap(0.032, 0.067))),
    _info("short_interest", "Short Interest", FRACTION, "latest settlement", "shortPercentOfFloat",
          SourceRule("Short Float", check=Check(0.25, floor=0.005, notifies=False), gap=Gap(0.032, 0.24))),
    _info("institutional_ownership", "Institutional Ownership", FRACTION, "latest filing", "heldPercentInstitutions",
          SourceRule("Inst Own", check=Check(0.25, floor=0.01, notifies=False), gap=Gap(0.012, 0.16), lender_gap=Gap(0.017, 0.31))),
    _info("beta", "Beta", RATIO, "about 5 years", "beta", SourceRule("Beta", check=Check(0.25, notifies=False), gap=Gap(0.019, 0.088), lender_gap=Gap(0.018, 0.040))),
    _info("fifty_two_week_low", "52-Week Low", QUOTE_UNIT, "52 weeks", "fiftyTwoWeekLow",
          SourceRule("52W Low", check=Check(0.005, notifies=False), gap=Gap(0.0, 0.0063), lender_gap=Gap(0.0, 0.0))),
    _info("fifty_two_week_high", "52-Week High", QUOTE_UNIT, "52 weeks", "fiftyTwoWeekHigh",
          SourceRule("52W High", check=Check(0.005, notifies=False), gap=Gap(0.0, 0.000003), lender_gap=Gap(0.0, 0.0))),
    _info("ytd_return", "YTD Return", PERCENT, "since 1 January", "ytdReturn", SourceRule("Perf YTD", _NEVER)),
    _info("total_assets", "Total Assets (fund)", QUOTE_CURRENCY, LATEST, "totalAssets", SourceRule("AUM", _NEVER)),
    _info("nav_price", "NAV Price", QUOTE_UNIT, LATEST, "navPrice"),
    # Yahoo's file only, shown on Stock Detail and over MCP
    _info("trailing_eps", "EPS (TTM)", QUOTE_CURRENCY, TTM, "trailingEps", SourceRule("EPS (ttm)", _RECALC)),
    _info("forward_eps", "EPS (Fwd)", QUOTE_CURRENCY, "next fiscal year", "forwardEps"),
    _info("earnings_growth", "Earnings Growth", FRACTION, "one quarter against a year earlier", "earningsGrowth", SourceRule("EPS Q/Q", _NEVER)),
    _info("stock_compensation", "Stock-Based Compensation", REPORTING, TTM, "Stock Based Compensation"),
    _info("total_debt", "Total Debt", REPORTING, QUARTER_END, "totalDebt"),
    _info("total_cash", "Total Cash", REPORTING, QUARTER_END, "totalCash"),
    _info("roa", "ROA", FRACTION, TTM, "returnOnAssets", SourceRule("ROA", _NEVER)),
    _info("quick_ratio", "Quick Ratio", RATIO, QUARTER_END, "quickRatio", SourceRule("Quick Ratio", _NEVER)),
    _info("insider_ownership", "Insider Ownership", FRACTION, "latest filing", "heldPercentInsiders", SourceRule("Insider Own", _NEVER)),
    _info("payout_ratio", "Payout Ratio", FRACTION, TTM, "payoutRatio", SourceRule("Payout", _NEVER)),
    _info("average_volume", "Avg. Volume", SHARES, "3 months", "averageVolume"),
    _info("full_time_employees", "Employees", COUNT, LATEST, "fullTimeEmployees"),
    # Company profile
    _info("sector", "Sector", TEXT, LATEST, "sector", SourceRule("Sector", check=Check(None, convert=yahoo_sector_name)), SourceRule("sector"), Dataset.PROFILE),
    _info("industry", "Industry", TEXT, LATEST, "industry", SourceRule("Industry"), SourceRule("industry"), Dataset.PROFILE),
    _info("country", "Country", TEXT, LATEST, "country", SourceRule("Country"), SourceRule("country"), Dataset.PROFILE),
    # Prices
    _info("live_price", "Live price", QUOTE_UNIT, "regular session", "regularMarketPrice", SourceRule("Price"), SourceRule("websocket price"), Dataset.QUOTE_SNAPSHOT),
    _info("day_change_pct", "Day change", PERCENT, "against the previous close", "regularMarketChangePercent", SourceRule("Change"), None, Dataset.QUOTE_SNAPSHOT),
    _info("extended_price", "Pre-Market / After Hours price", QUOTE_UNIT, "extended hours", "preMarketPrice, postMarketPrice", None, None, Dataset.QUOTE_SNAPSHOT),
    _info("price", "Daily close", QUOTE_UNIT, SESSION, "Close", SourceRule("Price", Use.CONVERTED, Check(0.005), Gap(0.0, 0.00000004), Gap(0.0, 0.00000004)),
          SourceRule("close", Use.CONVERTED, Check(0.02), Gap(0.0002, 0.0034)), Dataset.DAILY_BARS),
    _info("volume", "Volume", SHARES, SESSION, "Volume", SourceRule("volume", Use.CONVERTED), SourceRule("volume", Use.CONVERTED), Dataset.DAILY_BARS),
    _info("fx_rate", "Exchange rate", "base currency per unit", LATEST, "{CCY}{BASE}=X", SourceRule("Price", _NEVER), SourceRule("preview price, direct or crossed"), Dataset.FX_RATE),
    _info("future_price", "Futures price", "contract unit", LATEST, "regularMarketPrice of =F", SourceRule("last", Use.CONVERTED), None, Dataset.QUOTE_SNAPSHOT),
    _info("yield_10y", "10-year government bond yield", PERCENT, LATEST, "^TNX", None, SourceRule("bond_yields close"), Dataset.MACRO_REGIME),
    # Dividends and splits
    _info("dividend", "Dividend per share", QUOTE_UNIT, "ex-date", "Dividends", SourceRule("chartEvents dividends"), SourceRule("factors amount"), Dataset.CORPORATE_ACTIONS),
    _info("stock_split", "Stock split", "new shares per old", "ex-date", "Stock Splits", None, SourceRule("factors splits volume_factor"), Dataset.CORPORATE_ACTIONS),
    # Earnings
    _info("next_earnings_date", "Next Earnings", ISO_DATE, "next report", "earningsTimestamp", SourceRule("earnings calendar"), SourceRule("earnings_calendar date"), Dataset.EARNINGS_DATES),
    _info("eps_act", "EPS actual", NAMED_CURRENCY, "reported quarter", "epsActual", SourceRule("epsActual"), SourceRule("eps_actual"), Dataset.EARNINGS_DATES),
    _info("eps_est", "EPS estimate", NAMED_CURRENCY, "reported quarter", "epsEstimate", SourceRule("epsEstimate"), SourceRule("eps_estimated"), Dataset.EARNINGS_DATES),
    _info("eps_surprise", "EPS surprise", FRACTION, "reported quarter", SourceRule("epsActual, epsEstimate", _RECALC), SourceRule("epsActual, epsEstimate", _RECALC), SourceRule("eps_actual, eps_estimated", _RECALC), Dataset.EARNINGS_DATES),
    _info("rev_act", "Revenue actual", NAMED_CURRENCY, "reported quarter", None, SourceRule("salesActual"), SourceRule("revenue_actual"), Dataset.EARNINGS_DATES),
    _info("rev_est", "Revenue estimate", NAMED_CURRENCY, "reported quarter", "revenueEstimate", SourceRule("salesEstimate"), SourceRule("revenue_estimated"), Dataset.EARNINGS_DATES),
    # Analysts and insiders
    _info("analyst_action", "Analyst action", TEXT, "action date", "upgrades_downgrades", SourceRule("ratings table"), None, Dataset.ANALYST_ACTIONS),
    _info("action_price_target", "Price target of an action", QUOTE_UNIT, "action date", "currentPriceTarget", SourceRule("ratings table Price"), None, Dataset.ANALYST_ACTIONS),
    _info("analyst_rating_counts", "Analyst ratings", COUNT, LATEST, "recommendationTrend", dataset=Dataset.ANALYST_ESTIMATES),
    _info("eps_estimates", "EPS estimates", NAMED_CURRENCY, "each quarter", "earningsTrend, earningsHistory", dataset=Dataset.ANALYST_ESTIMATES),
    _info("insider_shares", "Insider trade shares", SHARES, "trade date", "Shares", SourceRule("#Shares"), None, Dataset.INSIDER_TX),
    _info("insider_price", "Insider trade price", "US dollars", "trade date", "Text", SourceRule("Cost"), None, Dataset.INSIDER_TX),
    _info("insider_value", "Insider trade value", "US dollars", "trade date", "Value", SourceRule("Value ($)"), None, Dataset.INSIDER_TX),
    # Options
    _info("option_price", "Option price", QUOTE_UNIT, "per share of the contract", "bid, ask, lastPrice", SourceRule("bidPrice, askPrice, lastClose"), None, Dataset.OPTIONS_CHAIN),
    _info("option_volume", "Options Volume", "contracts", SESSION, "volume", SourceRule("lastVolume"), None, Dataset.OPTIONS_CHAIN),
    _info("implied_volatility", "Implied volatility", FRACTION, LATEST, "impliedVolatility", SourceRule("iv"), None, Dataset.OPTIONS_CHAIN),
    # Annual statements, by Yahoo's line label
    _line("Total Assets", "totalAssets", 0.99, 0.95),
    _line("Current Assets", "totalCurrentAssets", 0.98, 0.91),
    _line("Current Liabilities", "totalCurrentLiabilities", 0.99, 0.92),
    _line("Total Liabilities Net Minority Interest", "totalLiabilities", 0.97, 0.89),
    _line("Common Stock Equity", "totalStockholdersEquity", 0.97, 0.94),
    _line("Retained Earnings", "retainedEarnings", 0.99, 0.88),
    _line("Long Term Debt", "longTermDebt", 0.89, 0.91),
    _line("Receivables", "netReceivables", 0.9, None),
    _line("Net PPE", "propertyPlantEquipmentNet", 0.89, 0.94),
    _line("Ordinary Shares Number", "weightedAverageShsOut", 0.56, 0.66, SHARES),
    _line("Total Revenue", "revenue", 0.99, 0.88),
    _line("Gross Profit", "grossProfit", 0.86, 0.5),
    _line("Net Income", "netIncome", 0.99, 0.91),
    _line("EBIT", "ebit", 0.78, 0.56),
    _line("Operating Income", "operatingIncome", 0.6, 0.25),
    _line("Selling General And Administration", "sellingGeneralAndAdministrativeExpenses", 0.82, 0.53),
    _line("Operating Cash Flow", "operatingCashFlow", 0.99, 0.7),
    _line("Free Cash Flow", "freeCashFlow", 0.92, 0.56),
    _line("Capital Expenditure", "capitalExpenditure", 0.91, 0.66),
    _line("Depreciation And Amortization", "depreciationAndAmortization", 0.96, 0.77),
)

BY_KEY: dict[str, Figure] = {figure.key: figure for figure in FIGURES}


def of_source(source: str, dataset: Optional[Dataset] = None) -> list[Figure]:
    """The figures a source supplies, those it must never supply left out."""
    return [f for f in FIGURES if source in f.sources and f.sources[source].use is not Use.NEVER and dataset in (None, f.dataset)]
