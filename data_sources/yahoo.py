import time
from typing import Optional

from data_sources.types import UNROUTED, Dataset, Fetched, Market
from data_sources.yahoo_engine import yahoo_engine


def _statements(ticker: str, **params):
    result = yahoo_engine.get_annual_financials(ticker, **params)
    return None if all(part is None for part in result) else result


class YahooAdapter:
    """Yahoo over the yahoo_engine singleton (its TTL cache stays the only cache); fetched_at is when the adapter answered, as the cache hides its fetch time."""

    name = "yahoo"
    label = "Yahoo Finance"
    capabilities = {dataset: frozenset(Market) for dataset in Dataset if dataset not in UNROUTED}

    def unavailable(self) -> Optional[str]:
        return None

    def fetch(self, dataset: Dataset, ticker: str, **params) -> Optional[Fetched]:
        value = self._value(dataset, ticker, params)
        return None if value is None else Fetched(value=value, source=self.name, fetched_at=time.time())

    def fetch_many(self, dataset: Dataset, tickers: list[str], **params) -> dict[str, Fetched]:
        if dataset is Dataset.DAILY_BARS:
            found = yahoo_engine.get_price_history(tickers, **{**params, "interval": "1d"})
        elif dataset is Dataset.INTRADAY_BARS:
            found = yahoo_engine.get_intraday(tickers, **params)
        else:
            raise ValueError(f"Yahoo has no bulk fetch for {dataset.value}")
        now = time.time()
        return {t: Fetched(value=v, source=self.name, fetched_at=now) for t, v in found.items() if v is not None}

    @staticmethod
    def _value(dataset: Dataset, ticker: str, params: dict):
        if dataset is Dataset.QUOTE_SNAPSHOT:
            return yahoo_engine.get_quote_snapshot(ticker, **params)
        if dataset is Dataset.DAILY_BARS:
            return yahoo_engine.get_price_history([ticker], **{**params, "interval": "1d"}).get(ticker)
        if dataset is Dataset.INTRADAY_BARS:
            return yahoo_engine.get_intraday([ticker], **params).get(ticker)
        if dataset is Dataset.INFO:
            return yahoo_engine.get_ticker_info(ticker, **params)
        if dataset is Dataset.EARNINGS_DATES:
            return yahoo_engine.get_earnings_dates(ticker, **params)
        if dataset is Dataset.INSIDER_TX:
            return yahoo_engine.get_insider_transactions(ticker, **params)
        if dataset is Dataset.ANALYST_ACTIONS:
            return yahoo_engine.get_upgrades_downgrades(ticker, **params)
        if dataset is Dataset.ANALYST_ESTIMATES:
            return yahoo_engine.get_analyst_estimates(ticker, **params)
        if dataset is Dataset.OPTIONS_CHAIN:
            return yahoo_engine.get_options_chain(ticker, **params)
        if dataset is Dataset.NEWS:
            return yahoo_engine.get_news(ticker, **params)
        if dataset is Dataset.FX_RATE:
            return yahoo_engine.fetch_fx_rate(ticker)  # get_fx_rate() runs the route itself
        if dataset is Dataset.CORPORATE_ACTIONS:
            return yahoo_engine.get_ticker_actions(ticker)
        if dataset is Dataset.STATEMENTS:
            return _statements(ticker, **params)
        raise ValueError(f"Yahoo does not serve {dataset}")
