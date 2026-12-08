"""Fixtures shared by the account CSV import tests."""
from unittest.mock import patch

import pandas as pd
import pytest

from data_sources.yahoo_engine import yahoo_engine


class SplitMarket:
    """Yahoo splits and unadjusted closes for the CSV importer; a ticker without an entry has no splits and no closes."""

    def __init__(self):
        self.splits: dict[str, dict[str, float]] = {}
        self.closes: dict[str, dict[str, float]] = {}
        self.unavailable: set[str] = set()
        self.actions_calls: list[str] = []

    def actions(self, ticker):
        self.actions_calls.append(ticker)
        if ticker in self.unavailable:
            return None
        splits = self.splits.get(ticker, {})
        index = pd.DatetimeIndex(list(splits), tz="America/New_York")
        return pd.DataFrame({"Dividends": [0.0] * len(splits), "Stock Splits": list(splits.values())}, index=index)

    def history(self, ticker):
        closes = self.closes.get(ticker)
        if not closes:
            return None
        return pd.DataFrame({"Close": list(closes.values())}, index=pd.DatetimeIndex(list(closes)))


@pytest.fixture
def split_market():
    market = SplitMarket()
    with patch.object(yahoo_engine, "get_ticker_actions", side_effect=market.actions), \
         patch.object(yahoo_engine, "get_unadjusted_history", side_effect=market.history):
        yield market
