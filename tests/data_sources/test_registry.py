import pytest

from data_sources import registry
from data_sources.types import Dataset, Market


@pytest.mark.parametrize("ticker, market", [
    ("AAPL", Market.US),
    ("BRK-B", Market.US),
    ("VOD.L", Market.UK),
    ("0P0000XXXX.L", Market.OTHER),
    ("SAP.DE", Market.OTHER),
    ("GBPUSD=X", Market.OTHER),
    ("CL=F", Market.OTHER),
    ("^GSPC", Market.OTHER),
    ("^FTSE", Market.OTHER),
])
def test_market_of(ticker, market):
    assert registry.market_of(ticker) is market


def test_every_dataset_and_market_routes_to_yahoo_only():
    for dataset in Dataset:
        for market in Market:
            assert registry.chain(dataset, market) == ("yahoo",)


def test_chain_is_empty_for_an_unrouted_pair(fake_sources):
    assert registry.chain(Dataset.FX_RATE, registry.market_of("GBPUSD=X")) == ()


def test_the_yahoo_adapter_declares_every_dataset_for_every_market():
    caps = registry.ADAPTERS["yahoo"].capabilities
    assert set(caps) == set(Dataset)
    assert all(markets == frozenset(Market) for markets in caps.values())


def test_no_route_chain_names_lsedata_and_the_adapter_is_registered():
    assert "lsedata" in registry.ADAPTERS
    assert all("lsedata" not in names for names in registry.ROUTES.values())


def test_finviz_serves_only_us_quotes_and_only_as_a_background_fallback():
    assert "finviz" in registry.ADAPTERS
    assert all("finviz" not in names for names in registry.ROUTES.values())
    assert registry.BACKGROUND_FALLBACKS == {(Dataset.QUOTE_SNAPSHOT, Market.US): ("finviz",)}
