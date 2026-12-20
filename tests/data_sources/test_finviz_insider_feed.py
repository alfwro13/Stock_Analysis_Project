"""finviz's market-wide insider lists: which lists the FINVIZ_INSIDER_FEED switches call for, the ticker read from the cell's attribute, and the rows kept per switched-on kind."""
from datetime import date

import pytest
import requests
from bs4 import BeautifulSoup

from data_sources import finviz, health

from .test_finviz import FakeFinviz, http_error, page
from .test_finviz import _isolated  # noqa: F401  (the autouse gate and clock fixtures of the finviz tests)

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols", "alert_state", "system_notifications")

REFERENCE = date(2026, 12, 10)
ALL_OFF = {"BUY": False, "SALE": False, "OPTION_EXERCISE": False, "PROPOSED_SALE": False}
LATEST = "insider_latest.html"


def serve(monkeypatch, *responses):
    fake = FakeFinviz(*responses)
    monkeypatch.setattr(finviz, "fetch_body", fake)
    return fake


def switches(**on):
    return {**ALL_OFF, **on}


class TestFeedRows:
    def rows(self):
        return finviz.insider_feed_rows(BeautifulSoup(page(LATEST), "lxml"), REFERENCE)

    def test_the_ticker_comes_from_the_attribute_not_the_doubled_cell_text(self):
        cells = BeautifulSoup(page(LATEST), "lxml").find_all("tr")[1].find_all("td")
        assert cells[0].get_text(strip=True) == "AAPI"
        assert [r["ticker"] for r in self.rows()] == ["API", "DAL", "API", "MSFT", "BRK-B"]

    def test_a_row_has_the_shape_of_a_quote_page_row(self):
        first = self.rows()[0]
        assert first == {
            "ticker": "API", "insider": "Doe Jane", "relationship": "Director", "date": "2026-12-08", "transaction": "Buy",
            "cost": 12.5, "shares": 8000.0, "value": 100000.0, "shares_total": 58000.0,
            "filed_at": first["filed_at"], "filing_url": "https://www.sec.gov/Archives/edgar/data/1234567/form4.xml", "insider_id": "1234567",
        }
        assert first["filed_at"] is not None

    def test_the_ticker_falls_back_to_the_quote_link_when_the_attribute_is_missing(self):
        html = page(LATEST).replace(' data-boxover-ticker="API"', "", 1)
        assert finviz.insider_feed_rows(BeautifulSoup(html, "lxml"), REFERENCE)[0]["ticker"] == "API"

    def test_rows_without_any_readable_ticker_are_a_layout_change(self):
        html = page(LATEST).replace("data-boxover-ticker", "data-x").replace("stock?t=", "stock?q=")
        with pytest.raises(ValueError):
            finviz.insider_feed_rows(BeautifulSoup(html, "lxml"), REFERENCE)

    def test_a_page_without_the_table_raises(self):
        with pytest.raises(AttributeError):
            finviz.insider_feed_rows(BeautifulSoup("<html><body><table><tr><th>Name</th></tr></table></body></html>", "lxml"), REFERENCE)


class TestLists:
    @pytest.mark.parametrize("on,expected", [
        ({}, ()),
        ({"BUY": True}, ("latest buys", "top week buys")),
        ({"SALE": True}, ("latest sales", "top week sales")),
        ({"BUY": True, "SALE": True}, ("latest buys", "top week buys", "latest sales", "top week sales")),
        ({"OPTION_EXERCISE": True}, ("latest", "top week")),
        ({"PROPOSED_SALE": True}, ("latest", "top week")),
        ({"BUY": True, "OPTION_EXERCISE": True, "PROPOSED_SALE": True}, ("latest buys", "top week buys", "latest", "top week")),
    ])
    def test_the_switches_choose_the_lists(self, on, expected):
        assert finviz.insider_lists(switches(**on)) == expected

    def test_every_list_has_its_finviz_query(self):
        assert finviz.INSIDER_QUERIES["latest buys"] == "?tc=1"
        assert finviz.INSIDER_QUERIES["top week sales"] == "?or=-10&tv=100000&tc=2&o=-transactionValue"
        assert finviz.INSIDER_QUERIES["latest"] == ""


class TestFetch:
    def test_all_switches_off_fetch_nothing(self, monkeypatch):
        fake = serve(monkeypatch)
        assert finviz.insider_feed(ALL_OFF) == finviz.InsiderFeed([], 0)
        assert fake.calls == []

    def test_buys_ask_the_two_buy_lists_and_keep_each_trade_once(self, monkeypatch):
        fake = serve(monkeypatch, page(LATEST), page(LATEST))
        feed = finviz.insider_feed(switches(BUY=True))
        assert [c["url"] for c in fake.calls] == ["https://finviz.com/insidertrading?tc=1", "https://finviz.com/insidertrading?or=-10&tv=100000&tc=1&o=-transactionValue"]
        assert feed.failed == 0
        assert [(r["ticker"], r["transaction"]) for r in feed.rows] == [("API", "Buy"), ("API", "Buy")]
        assert {r["insider"] for r in feed.rows} == {"Doe Jane", "Smith Alex"}

    def test_option_exercises_and_proposed_sales_come_from_the_unfiltered_lists_and_drop_the_other_kinds(self, monkeypatch):
        fake = serve(monkeypatch, page(LATEST), page(LATEST))
        feed = finviz.insider_feed(switches(OPTION_EXERCISE=True, PROPOSED_SALE=True))
        assert [c["url"] for c in fake.calls] == ["https://finviz.com/insidertrading", "https://finviz.com/insidertrading?or=-10&tv=100000&tc=7&o=-transactionValue"]
        assert sorted(r["transaction"] for r in feed.rows) == ["Option Exercise", "Proposed Sale"]

    def test_buys_with_an_unfiltered_list_drop_the_sales_that_list_carries(self, monkeypatch):
        serve(monkeypatch, page(LATEST), page(LATEST), page(LATEST), page(LATEST))
        feed = finviz.insider_feed(switches(BUY=True, OPTION_EXERCISE=True))
        assert sorted({r["transaction"] for r in feed.rows}) == ["Buy", "Option Exercise"]

    def test_a_failed_list_ends_the_round_and_is_counted(self, monkeypatch):
        serve(monkeypatch, page(LATEST), http_error(500))
        feed = finviz.insider_feed(switches(BUY=True, SALE=True))
        assert feed.failed == 3 and sorted(r["transaction"] for r in feed.rows) == ["Buy", "Buy", "Sale"]

    def test_a_failed_request_reads_nothing(self, monkeypatch):
        serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.insider_feed(switches(BUY=True)) == finviz.InsiderFeed([], 2)

    def test_a_block_starts_the_cooldown_and_counts_every_list(self, monkeypatch):
        serve(monkeypatch, http_error(403, {"cf-mitigated": "challenge"}))
        assert finviz.insider_feed(switches(BUY=True, SALE=True)).failed == 4
        assert finviz.GATE.cooling

    def test_a_page_that_does_not_parse_is_reported_as_a_layout_change(self, monkeypatch):
        serve(monkeypatch, "<html><body><p>moved</p></body></html>")
        feed = finviz.insider_feed(switches(BUY=True))
        assert feed == finviz.InsiderFeed([], 2)
        assert health._parse_failures.get(finviz.SOURCE) == 1
