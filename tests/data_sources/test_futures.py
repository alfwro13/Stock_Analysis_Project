import time
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from data_sources import futures
from data_sources.futures import StoredQuote, on_yahoo_contract


@pytest.fixture(autouse=True)
def _no_ratios():
    futures._ratios.clear()
    futures._measured_on.clear()
    yield
    futures._ratios.clear()
    futures._measured_on.clear()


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


@pytest.fixture
def previous_session(monkeypatch):
    def at(day):
        monkeypatch.setattr(futures, "_previous_session", lambda: day)
    return at


def test_each_new_daily_close_measures_the_ratio_again_across_a_contract_roll(previous_session):
    on_yahoo_contract("ES=F", 100.0, 100.0, stored(100.0, 100.0))
    previous_session(date(2026, 12, 17))
    assert on_yahoo_contract("ES=F", 101.0, 100.0, None, (date(2026, 12, 17), 100.0))[0] == pytest.approx(101.0)
    previous_session(date(2026, 12, 18))
    assert on_yahoo_contract("ES=F", 101.0, 100.0, None, (date(2026, 12, 18), 101.0))[0] == pytest.approx(102.01)
    assert on_yahoo_contract("ES=F", 101.0, 102.0, None, (date(2026, 12, 18), 101.0))[0] == pytest.approx(102.01)


@pytest.mark.parametrize("day, close", [(18, 105.0), (17, 102.0)])
def test_a_close_far_from_the_kept_ratio_or_of_an_older_session_is_not_used(previous_session, day, close):
    previous_session(date(2026, 12, 18))
    on_yahoo_contract("ES=F", 100.0, 100.0, stored(100.0, 100.0))
    assert on_yahoo_contract("ES=F", 101.0, 100.0, None, (date(2026, 12, day), close))[0] == pytest.approx(101.0)


@pytest.mark.parametrize("now, expected", [
    ("2026-12-30 15:00", "2026-12-29"), ("2026-12-30 22:30", "2026-12-29"), ("2026-12-30 23:30", "2026-12-30"), ("2026-12-31 04:00", "2026-12-30"),
    ("2027-01-03 23:30", "2027-01-01"), ("2027-01-04 15:00", "2027-01-01"), ("2027-01-02 12:00", "2027-01-01")])
def test_the_previous_session_follows_the_new_york_evening(monkeypatch, now, expected):
    moment = datetime.fromisoformat(now).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(futures, "datetime", SimpleNamespace(now=lambda tz: moment))
    assert futures._previous_session().isoformat() == expected
