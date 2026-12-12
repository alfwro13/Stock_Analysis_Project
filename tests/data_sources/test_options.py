"""Options chains: Yahoo first, finviz behind it on job threads, and a page that never waits for finviz."""
from unittest.mock import patch

import pandas as pd
import pytest

from data_sources import options, registry
from data_sources.finviz import OptionsPage
from data_sources.types import Market
from db.data_sources import save_symbol

pytestmark = pytest.mark.restore_tables("data_source_symbols")

NOW = 1_000_000.0
EXPIRIES = ["2026-12-18", "2026-12-24", "2027-01-15"]


def side(*strikes):
    return pd.DataFrame({"strike": [float(s) for s in strikes], "bid": 1.0, "ask": 1.2})


def finviz_page(expiry="2026-12-18", calls=None, puts=None, fetched_at=NOW):
    return OptionsPage("AAPL", fetched_at, expiry, EXPIRIES, 100.0, side(100) if calls is None else calls, side(100) if puts is None else puts)


class Finviz:
    """Answers each expiry with its own page and records the requests."""

    def __init__(self):
        self.calls = []
        self.pages = {None: finviz_page(), **{e: finviz_page(e) for e in EXPIRIES}}

    def __call__(self, ticker, expiry=None):
        self.calls.append(expiry)
        return self.pages[expiry]


@pytest.fixture
def source(monkeypatch):
    fake = Finviz()
    monkeypatch.setattr(options, "_pages", {})
    monkeypatch.setattr(options.finviz, "options_page", fake)
    monkeypatch.setattr(options.finviz.ADAPTER, "unavailable", lambda: None, raising=False)
    monkeypatch.setattr(options.registry, "market_of", lambda ticker: Market.UK if ticker.endswith(".L") else Market.US)
    monkeypatch.setattr(options.time, "time", lambda: NOW)
    save_symbol("AAPL", "finviz", "AAPL", "USD", "verified", "2026-12-12 00:00:00")
    return fake


@pytest.fixture
def yahoo():
    with patch.object(options, "yahoo_engine") as engine:
        engine.get_options_expirations.return_value = list(EXPIRIES)
        engine.get_options_chain.return_value = (side(100), side(100))
        yield engine


class TestJobChain:
    def test_yahoo_answers_and_finviz_is_not_asked(self, source, yahoo):
        chain = options.job_chain("AAPL", "2026-12-20")
        assert (chain.expiry, chain.source) == ("2026-12-24", "yahoo")
        assert source.calls == []

    def test_without_yahoo_expiries_finviz_picks_the_first_one_on_or_after_the_date(self, source, yahoo):
        yahoo.get_options_expirations.return_value = None
        assert options.job_chain("AAPL").expiry == "2026-12-18"
        assert options.job_chain("AAPL", "2027-01-02").expiry == "2027-01-15"
        assert source.calls == [None, "2027-01-15"]

    @pytest.mark.parametrize("answer", [None, (side(), side(100))])
    def test_a_missing_or_one_sided_yahoo_chain_is_fetched_for_the_same_expiry(self, source, yahoo, answer):
        yahoo.get_options_chain.return_value = answer
        chain = options.job_chain("AAPL", "2026-12-20")
        assert (chain.expiry, chain.source, source.calls) == ("2026-12-24", "finviz", ["2026-12-24"])

    def test_yahoo_without_a_late_enough_expiry_is_an_answer(self, source, yahoo):
        assert options.job_chain("AAPL", "2027-06-01") is None
        assert source.calls == []

    def test_an_incomplete_yahoo_chain_is_replaced_only_by_a_complete_one(self, source, yahoo):
        yahoo.get_options_chain.return_value = (side(95, 100), side(95))
        complete = lambda calls, puts: 100.0 in set(calls["strike"]) & set(puts["strike"])
        assert options.job_chain("AAPL", complete=complete).source == "finviz"
        options._pages.clear()
        source.pages["2026-12-18"] = finviz_page(puts=side(95))
        assert options.job_chain("AAPL", complete=complete).source == "yahoo"

    def test_another_expiry_than_the_one_asked_for_is_no_answer(self, source, yahoo):
        yahoo.get_options_chain.return_value = None
        source.pages["2026-12-18"] = finviz_page("2026-12-24")
        assert options.job_chain("AAPL") is None

    def test_a_stock_without_options_is_no_chain(self, source, yahoo):
        yahoo.get_options_expirations.return_value = None
        source.pages[None] = OptionsPage("AAPL", NOW)
        assert options.job_chain("AAPL") is None

    @pytest.mark.parametrize("ticker, status", [("AAPL", "unchecked"), ("AAPL", "name_mismatch"), ("NEWCO", None), ("VOD.L", None)])
    def test_only_a_verified_us_symbol_reaches_finviz(self, source, yahoo, ticker, status):
        yahoo.get_options_expirations.return_value = None
        if status:
            save_symbol(ticker, "finviz", ticker, "USD", status, "2026-12-12 00:00:00")
        assert options.job_chain(ticker) is None
        assert source.calls == []

    def test_finviz_switched_off_or_cooling_down_is_not_asked(self, source, yahoo, monkeypatch):
        yahoo.get_options_expirations.return_value = None
        monkeypatch.setattr(options.finviz.ADAPTER, "unavailable", lambda: "disabled", raising=False)
        assert options.job_chain("AAPL") is None
        assert source.calls == []

    def test_a_page_is_reused_for_fifteen_minutes(self, source, yahoo, monkeypatch):
        yahoo.get_options_expirations.return_value = None
        options.job_chain("AAPL"), options.job_chain("AAPL")
        assert source.calls == [None]
        monkeypatch.setattr(options.time, "time", lambda: NOW + 901)
        options.job_chain("AAPL")
        assert source.calls == [None, None]


class TestDisplayPage:
    @pytest.fixture
    def queued(self):
        with patch.object(options, "request_cache_refresh") as request:
            yield request

    def test_it_queues_the_fetch_and_serves_the_page_on_a_later_poll(self, source, queued):
        assert options.display_page("AAPL") == (options.LOADING, None)
        assert source.calls == []
        key, fetch = queued.call_args.args
        assert key == "options:AAPL:nearest"
        fetch()
        assert options.display_page("AAPL")[1].expiry == "2026-12-18"
        assert options.display_page("AAPL", "2026-12-18")[0] == options.READY
        assert queued.call_count == 1

    def test_a_refused_or_backed_off_refresh_is_unavailable(self, source, queued):
        queued.return_value = None
        assert options.display_page("AAPL") == (options.UNAVAILABLE, None)

    def test_a_page_of_another_expiry_is_unavailable(self, source, queued):
        source.pages["2026-12-24"] = finviz_page("2026-12-18")
        options.display_page("AAPL", "2026-12-24")
        queued.call_args.args[1]()
        assert options.display_page("AAPL", "2026-12-24") == (options.UNAVAILABLE, None)

    def test_an_unchecked_ticker_is_shown_but_a_mismatched_one_is_not(self, source, queued):
        assert options.display_page("NEWCO")[0] == options.LOADING
        save_symbol("AAPL", "finviz", "AAPL", "USD", "name_mismatch", "2026-12-12 00:00:00")
        assert options.display_page("AAPL")[0] == options.UNAVAILABLE

    def test_a_london_ticker_is_never_asked(self, source, queued):
        assert options.display_page("VOD.L")[0] == options.UNAVAILABLE
        queued.assert_not_called()


def test_only_us_listings_have_a_second_source():
    assert registry.OPTIONS_ORDER == {Market.US: ("yahoo", "finviz"), Market.UK: ("yahoo",), Market.OTHER: ("yahoo",)}
