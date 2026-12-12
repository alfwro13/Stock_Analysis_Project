import pytest

from data_sources import registry
from data_sources.types import UNROUTED, Dataset, Market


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


def test_every_routed_pair_is_yahoo_only_except_us_and_uk_corporate_actions_and_fx_rates():
    with_lsedata = {(Dataset.CORPORATE_ACTIONS, Market.US), (Dataset.CORPORATE_ACTIONS, Market.UK), (Dataset.FX_RATE, Market.OTHER)}
    for dataset in set(Dataset) - UNROUTED:
        for market in Market:
            assert registry.chain(dataset, market) == (("yahoo", "lsedata") if (dataset, market) in with_lsedata else ("yahoo",))


def test_unrouted_datasets_are_never_on_the_router():
    assert all(registry.chain(dataset, market) == () for dataset in UNROUTED for market in Market)


def test_chain_is_empty_for_an_unrouted_pair(fake_sources):
    assert registry.chain(Dataset.FX_RATE, registry.market_of("GBPUSD=X")) == ()


def test_the_yahoo_adapter_declares_every_routed_dataset_for_every_market():
    caps = registry.ADAPTERS["yahoo"].capabilities
    assert set(caps) == set(Dataset) - UNROUTED
    assert all(markets == frozenset(Market) for markets in caps.values())


def test_finviz_serves_only_quotes_and_only_as_a_background_fallback():
    assert "finviz" in registry.ADAPTERS
    assert all("finviz" not in names for names in registry.ROUTES.values())
    assert registry.BACKGROUND_FALLBACKS == {(Dataset.QUOTE_SNAPSHOT, market): ("finviz",) for market in (Market.US, Market.OTHER)}
