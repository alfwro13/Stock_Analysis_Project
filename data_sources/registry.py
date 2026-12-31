from data_sources.finviz import ADAPTER as FINVIZ_ADAPTER
from data_sources.lsedata import ADAPTER as LSEDATA_ADAPTER
from data_sources.types import UNROUTED, Dataset, Market
from data_sources.yahoo import YahooAdapter
from data_sources.yahoo_account import YahooAccountAdapter
from daily_history_writer import history_exchange

US_EXCHANGES = frozenset({"NYSE"})

ADAPTERS: dict = {"yahoo": YahooAdapter(), "yahooaccount": YahooAccountAdapter(), "lsedata": LSEDATA_ADAPTER, "finviz": FINVIZ_ADAPTER}

ROUTES: dict[tuple[Dataset, Market], tuple[str, ...]] = {(dataset, market): ("yahoo",) for dataset in Dataset if dataset not in UNROUTED for market in Market}
ROUTES.update({(Dataset.CORPORATE_ACTIONS, market): ("yahoo", "lsedata") for market in (Market.US, Market.UK)})
ROUTES[(Dataset.FX_RATE, Market.OTHER)] = ("yahoo", "lsedata")

# Asked only by a background worker for tickers the ROUTES sources did not answer, never on a request path: finviz paces 4 s between requests.
BACKGROUND_FALLBACKS: dict[tuple[Dataset, Market], tuple[str, ...]] = {(Dataset.QUOTE_SNAPSHOT, market): ("finviz",) for market in (Market.US, Market.OTHER)}

# stock_signals.next_earnings_date: stored upcoming dates (never fetched by the writers), first upcoming one wins.
NEXT_EARNINGS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("finviz", "yahoo", "lsedata"), Market.UK: ("yahoo", "lsedata"), Market.OTHER: ("yahoo",)}

# Insider Trading Alerts: the first source with current data answers (finviz only from a current stored quote page, never a fetch).
INSIDER_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("finviz", "yahoo"), Market.UK: ("yahoo",), Market.OTHER: ("yahoo",)}
# Analyst Action Alerts: same rule as INSIDER_ORDER.
ANALYST_ACTIONS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("finviz", "yahoo"), Market.UK: ("yahoo",), Market.OTHER: ("yahoo",)}

# The fundamental columns of stock_signals (data_sources/fundamentals.py): a later source fills what Yahoo leaves blank, from stored rows only (LSE Data: the UK ex-dividend date alone).
FUNDAMENTALS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("yahoo", "finviz"), Market.UK: ("yahoo", "lsedata"), Market.OTHER: ("yahoo",)}

# Blank sector, industry, country and summary of a share (data_sources/profiles.py): the first later source that knows the sector, asked once.
PROFILE_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("yahoo", "lsedata", "finviz"), Market.UK: ("yahoo", "lsedata"), Market.OTHER: ("yahoo",)}

# data/historical: a later source only fills the sessions Yahoo has no bar for, converted onto Yahoo's adjusted basis (data_sources/splice.py), only by the Data Source Collector. LSE Data's US bars include extended hours and must never be listed.
DAILY_BARS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("yahoo", "finviz"), Market.UK: ("yahoo", "lsedata"), Market.OTHER: ("yahoo",)}

# Annual statements: a ticker's Forensic scores come from one source's whole set, a later source only where Yahoo has no annual statements (data_sources/statements.py).
STATEMENTS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("yahoo", "lsedata"), Market.UK: ("yahoo", "lsedata"), Market.OTHER: ("yahoo",)}

# Options chains (data_sources/options.py): finviz paces 4 s between requests, so only job threads and background workers ask it, never a web request.
OPTIONS_ORDER: dict[Market, tuple[str, ...]] = {Market.US: ("yahoo", "finviz"), Market.UK: ("yahoo",), Market.OTHER: ("yahoo",)}


def market_of(ticker: str) -> Market:
    """Suffix-only classification: ticker_exchange() would call a plain ticker like AAPL a HOME_EXCHANGE ticker."""
    if ticker.endswith(("=X", "=F")) or ticker.startswith(("^", "0P")):
        return Market.OTHER
    if "." in ticker:
        return Market.UK if ticker.upper().endswith(".L") else Market.OTHER
    return Market.US if history_exchange(ticker) in US_EXCHANGES else Market.OTHER


def chain(dataset: Dataset, market: Market) -> tuple[str, ...]:
    return ROUTES.get((dataset, market), ())
