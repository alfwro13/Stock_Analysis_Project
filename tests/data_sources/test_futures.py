import time

import pytest

from data_sources import futures
from data_sources.futures import StoredQuote, on_yahoo_contract


@pytest.fixture(autouse=True)
def _no_ratios():
    futures._ratios.clear()
    yield
    futures._ratios.clear()


def stored(price, previous_close, source="yahoo", age=300):
    return StoredQuote(price, previous_close, time.time() - age, source)


def test_the_price_moves_onto_yahoos_contract_and_keeps_the_day_change():
    price, previous = on_yahoo_contract("BZ=F", 94.0, 100.0, stored(92.1, 98.0))
    assert (price, previous) == (pytest.approx(92.12), pytest.approx(98.0))


def test_the_ratio_is_kept_while_the_outage_lasts_even_after_the_previous_close_moves_on():
    on_yahoo_contract("BZ=F", 94.0, 100.0, stored(92.1, 98.0))
    price, previous = on_yahoo_contract("BZ=F", 95.0, 94.0, stored(92.12, 98.0, "finviz"))
    assert (price, previous) == (pytest.approx(93.1), pytest.approx(92.12))


def test_a_new_outage_measures_again():
    on_yahoo_contract("BZ=F", 94.0, 100.0, stored(92.1, 98.0))
    assert on_yahoo_contract("BZ=F", 94.0, 100.0, stored(94.0, 100.0))[0] == pytest.approx(94.0)


def test_after_a_restart_the_converted_quote_gives_the_ratio_back():
    assert on_yahoo_contract("BZ=F", 94.5, 100.0, stored(92.12, 98.0, "finviz"))[0] == pytest.approx(92.61)


@pytest.mark.parametrize("quote", [None, stored(92.1, 98.0, age=7200), stored(92.1, 94.0), stored(92.1, 0.0)],
                         ids=["nothing stored", "too old", "another trading day", "no previous close"])
def test_without_a_comparable_quote_finvizs_own_price_is_kept_for_the_whole_outage(quote):
    assert on_yahoo_contract("BZ=F", 94.0, 100.0, quote) == (94.0, 100.0)
    assert on_yahoo_contract("BZ=F", 93.0, 100.0, stored(94.0, 100.0, "finviz")) == (93.0, 100.0)


def test_the_dollar_nikkei_is_shown_converted_or_not_at_all():
    assert on_yahoo_contract("NIY=F", 40400.0, 40000.0, None) is None
    assert on_yahoo_contract("NIY=F", 40400.0, 40000.0, stored(40300.0, 39900.0))[0] == pytest.approx(40299.0)
