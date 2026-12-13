"""finviz news datasets: the per-ticker headline cards of the screener news view and the market news list, on saved pages.

tests/data_sources/finviz_pages/ holds screener_news_stocks.html (AAPL, MSFT), screener_news_etfs.html (SPY, QQQ) and market_news.html, fetched on 2026-12-13 at about 06:40 UTC; the second card of each screener page is relabelled.
"""
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pandas as pd
import pytest
import requests
from bs4 import BeautifulSoup

from data_sources import finviz
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from db.database import get_connection
from tests.data_sources.test_finviz import LIMITS, page, serve

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols", "alert_state", "system_notifications")

CAPTURED_AT = datetime(2026, 12, 13, 6, 40, tzinfo=timezone.utc).timestamp()
REFERENCE = date(2026, 12, 13)
STOCK_NEWS = "screener_news_stocks.html"
ETF_NEWS = "screener_news_etfs.html"


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(LIMITS)}})
    monkeypatch.setattr(finviz.time, "time", lambda: CAPTURED_AT)
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


def soup(html):
    return BeautifulSoup(html, "lxml")


def news_row(stamp, title="A headline", source="Wire", href="https://finance.yahoo.com/news/a-1.html"):
    return (
        f'<tr><td align="right" width="130">{stamp}</td><td align="left"><div class="news-link-container"><div class="news-link-left">'
        f'<a class="tab-link-news" href="{href}">{title}</a></div><div class="news-link-right"><span>({source})</span></div></div></td></tr>'
    )


def card(tickers, *rows):
    links = "".join(f'<a href="/quote?t={t}&amp;b=1">{t}</a>' for t in tickers)
    return f'<div class="card">{links}<table class="news-table"><tbody>{"".join(rows)}</tbody></table></div>'


def news_page(*cards):
    return "<html><body><div>%s</div></body></html>" % "".join(cards)


def single_page(tickers):
    return news_page(*(card([t], news_row("Dec-12-26 09:00AM", f"{t} headline", href=f"https://finance.yahoo.com/news/{t.lower()}.html")) for t in tickers))


class TestScreenerNewsRows:
    def test_the_saved_stock_page_gives_one_card_per_ticker(self):
        found = finviz.screener_news_rows(soup(page(STOCK_NEWS)), REFERENCE)
        assert list(found) == ["AAPL", "MSFT"]
        assert [len(rows) for rows in found.values()] == [4, 4]

    def test_a_headline_has_its_eastern_time_as_utc_epoch_and_no_publisher_in_the_title(self):
        first = finviz.screener_news_rows(soup(page(STOCK_NEWS)), REFERENCE)["AAPL"][0]
        assert first["published_at"] == utc(2026, 12, 12, 5, 57)
        assert first["publisher"] == "Stocktwits"
        assert first["title"].startswith("Dan Ives Stock Picks 2027") and "(Stocktwits)" not in first["title"]
        assert "  " not in first["title"]

    def test_a_row_without_a_date_continues_the_day_above(self):
        rows = finviz.screener_news_rows(soup(page(STOCK_NEWS)), REFERENCE)["MSFT"]
        assert rows[0]["published_at"] == rows[1]["published_at"] == utc(2026, 12, 12, 13, 0)
        assert [r["publisher"] for r in rows[:2]] == ["Business Wire", "PR Newswire"]

    def test_the_etf_page(self):
        found = finviz.screener_news_rows(soup(page(ETF_NEWS)), REFERENCE)
        assert list(found) == ["SPY", "QQQ"]
        assert found["SPY"][0]["published_at"] == utc(2026, 12, 11, 14, 23)

    def test_winter_time_is_five_hours_behind_utc_and_summer_time_four(self):
        html = news_page(card(["KO"], news_row("Jan-15-26 09:30AM"), news_row("Jul-15-26 09:30AM")))
        rows = finviz.screener_news_rows(soup(html), REFERENCE)["KO"]
        assert [r["published_at"] for r in rows] == [utc(2026, 1, 15, 14, 30), utc(2026, 7, 15, 13, 30)]

    def test_today_is_the_reference_day(self):
        html = news_page(card(["KO"], news_row("Today 03:15PM"), news_row("11:00AM")))
        rows = finviz.screener_news_rows(soup(html), date(2026, 12, 14))["KO"]
        assert [r["published_at"] for r in rows] == [utc(2026, 12, 14, 20, 15), utc(2026, 12, 14, 16, 0)]

    def test_noon_and_midnight_clock_times(self):
        html = news_page(card(["KO"], news_row("Dec-12-26 12:05PM"), news_row("12:05AM")))
        rows = finviz.screener_news_rows(soup(html), REFERENCE)["KO"]
        assert [r["published_at"] for r in rows] == [utc(2026, 12, 12, 17, 5), utc(2026, 12, 12, 5, 5)]

    def test_a_first_row_without_a_date_is_an_error(self):
        with pytest.raises(ValueError, match="no date"):
            finviz.screener_news_rows(soup(news_page(card(["KO"], news_row("09:30AM")))), REFERENCE)

    def test_a_card_naming_two_tickers_is_an_error(self):
        with pytest.raises(ValueError, match="several tickers"):
            finviz.screener_news_rows(soup(news_page(card(["KO", "PEP"], news_row("Dec-12-26 09:30AM")))), REFERENCE)

    def test_a_card_naming_no_ticker_is_an_error(self):
        with pytest.raises(ValueError, match="no ticker"):
            finviz.screener_news_rows(soup(news_page(card([], news_row("Dec-12-26 09:30AM")))), REFERENCE)

    def test_an_unreadable_date_is_an_error(self):
        with pytest.raises(ValueError):
            finviz.screener_news_rows(soup(news_page(card(["KO"], news_row("Someday 09:30AM")))), REFERENCE)

    def test_relative_links_are_made_absolute(self):
        html = news_page(card(["KO"], news_row("Dec-12-26 09:30AM", href="/news/123/a-story")))
        assert finviz.screener_news_rows(soup(html), REFERENCE)["KO"][0]["url"] == "https://finviz.com/news/123/a-story"

    def test_the_saved_pages_hold_a_hosted_press_release_with_an_absolute_link(self):
        urls = [r["url"] for rows in finviz.screener_news_rows(soup(page(STOCK_NEWS)), REFERENCE).values() for r in rows]
        assert any(u.startswith("https://finviz.com/news/") for u in urls)
        assert all(u.startswith("https://") for u in urls)

    def test_a_page_without_cards_is_empty(self):
        assert finviz.screener_news_rows(soup("<html><body><p>No results</p></body></html>"), REFERENCE) == {}


class TestMarketNewsRows:
    FETCHED_AT = utc(2026, 12, 13, 15, 0)

    @staticmethod
    def frame(*rows):
        return pd.DataFrame(rows, columns=["Date", "Title", "Link"])

    def test_a_clock_time_is_today_in_eastern_time(self):
        row = finviz.market_news_rows(self.frame(("09:30AM", "  Spaced   title ", "https://www.example.com/a/b")), self.FETCHED_AT)[0]
        assert row["published_at"] == utc(2026, 12, 13, 14, 30)
        assert row["published_precision"] is None
        assert row["title"] == "Spaced title"
        assert row["publisher"] == finviz.publisher_from_url("https://www.example.com/a/b")

    def test_a_date_only_row_is_noon_eastern_with_day_precision(self):
        row = finviz.market_news_rows(self.frame(("Dec-12", "Older", "https://www.example.com/a")), self.FETCHED_AT)[0]
        assert row["published_at"] == utc(2026, 12, 12, 17, 0)
        assert row["published_precision"] == "day"

    def test_summer_noon_is_four_hours_behind_utc(self):
        row = finviz.market_news_rows(self.frame(("Jul-02", "Summer", "https://www.example.com/a")), utc(2026, 7, 3, 15, 0))[0]
        assert row["published_at"] == utc(2026, 7, 2, 16, 0)

    @pytest.mark.parametrize("stamp, fetched", [("11:30AM", utc(2026, 12, 13, 15, 0)), ("Dec-13", utc(2026, 12, 13, 14, 0)), ("11:55PM", utc(2026, 12, 13, 15, 0))],
                             ids=["clock later than the fetch", "today's noon not yet reached", "late evening"])
    def test_a_row_is_never_after_the_fetch(self, stamp, fetched):
        row = finviz.market_news_rows(self.frame((stamp, "Early", "https://www.example.com/a")), fetched)[0]
        assert row["published_at"] <= fetched

    def test_a_december_list_read_in_early_january_dates_the_rows_in_the_old_year(self):
        row = finviz.market_news_rows(self.frame(("Dec-31", "Old", "https://www.example.com/a")), utc(2027, 1, 2, 15, 0))[0]
        assert row["published_at"] == utc(2026, 12, 31, 17, 0)

    def test_a_missing_link_has_no_url_or_publisher(self):
        row = finviz.market_news_rows(self.frame(("09:30AM", "No link", None)), self.FETCHED_AT)[0]
        assert row["url"] is None and not row["publisher"]

    def test_relative_links_are_made_absolute(self):
        row = finviz.market_news_rows(self.frame(("09:30AM", "Hosted", "/news/9/story")), self.FETCHED_AT)[0]
        assert row["url"] == "https://finviz.com/news/9/story"

    def test_no_frame_gives_no_rows(self):
        assert finviz.market_news_rows(None, self.FETCHED_AT) == []

    def test_an_unreadable_date_is_an_error(self):
        with pytest.raises(ValueError):
            finviz.market_news_rows(self.frame(("Whenever", "Bad", "https://www.example.com/a")), self.FETCHED_AT)


class TestTickerNews:
    def test_the_saved_stock_page_is_parsed_through_the_gate_session(self, monkeypatch):
        fake = serve(monkeypatch, page(STOCK_NEWS))
        result = finviz.ticker_news(["AAPL", "MSFT"])
        assert result.complete is True and set(result.headlines) == {"AAPL", "MSFT"}
        query = parse_qs(urlsplit(fake.calls[0]["url"]).query)
        assert urlsplit(fake.calls[0]["url"]).path == "/screener/stocks"
        assert query["v"] == ["321"] and query["t"] == ["AAPL,MSFT"]

    def test_five_tickers_go_into_one_request(self, monkeypatch):
        tickers = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L"]
        fake = serve(monkeypatch, single_page(tickers[:5]), single_page(tickers[5:10]), single_page(tickers[10:]))
        result = finviz.ticker_news(tickers)
        assert [len(parse_qs(urlsplit(c["url"]).query)["t"][0].split(",")) for c in fake.calls] == [5, 5, 2]
        assert set(result.headlines) == set(tickers) and result.complete is True

    def test_tickers_left_out_by_the_stock_screener_are_asked_of_the_etf_screener(self, monkeypatch):
        fake = serve(monkeypatch, page(STOCK_NEWS), page(ETF_NEWS))
        result = finviz.ticker_news(["AAPL", "MSFT", "SPY", "QQQ"])
        assert [urlsplit(c["url"]).path for c in fake.calls] == ["/screener/stocks", "/screener/etf"]
        assert parse_qs(urlsplit(fake.calls[1]["url"]).query)["t"] == ["SPY,QQQ"]
        assert set(result.headlines) == {"AAPL", "MSFT", "SPY", "QQQ"} and result.complete is True

    def test_a_card_for_a_ticker_that_was_not_asked_is_dropped(self, monkeypatch):
        serve(monkeypatch, page(STOCK_NEWS))
        assert set(finviz.ticker_news(["AAPL"]).headlines) == {"AAPL"}

    def test_a_failed_request_keeps_the_headlines_read_before_it(self, monkeypatch):
        tickers = ["A", "B", "C", "D", "E", "F", "G"]
        fake = serve(monkeypatch, single_page(tickers[:5]), requests.Timeout("slow"))
        result = finviz.ticker_news(tickers)
        assert set(result.headlines) == set(tickers[:5]) and result.complete is False
        assert len(fake.calls) == 2

    def test_an_unreadable_page_is_a_parse_failure_that_keeps_what_was_read(self, monkeypatch):
        bad = news_page(card(["F"], news_row("09:30AM")))
        serve(monkeypatch, single_page(["A", "B", "C", "D", "E"]), bad)
        with patch.object(finviz.health, "parse_failed") as failed:
            result = finviz.ticker_news(["A", "B", "C", "D", "E", "F"])
        failed.assert_called_once()
        assert set(result.headlines) == {"A", "B", "C", "D", "E"} and result.complete is False

    def test_a_card_naming_two_tickers_is_a_parse_failure(self, monkeypatch):
        serve(monkeypatch, news_page(card(["KO", "PEP"], news_row("Dec-12-26 09:30AM"))))
        with patch.object(finviz.health, "parse_failed") as failed:
            result = finviz.ticker_news(["KO"])
        failed.assert_called_once()
        assert result.headlines == {} and result.complete is False

    @pytest.mark.parametrize("tickers, failures, complete", [(["AAPL"], 0, True), (["AAPL", "MSFT", "NVDA", "AMZN", "META"], 1, False)],
                             ids=["one delisted ticker", "a whole round"])
    def test_an_empty_answer_is_a_parse_failure_only_for_a_whole_round(self, monkeypatch, tickers, failures, complete):
        serve(monkeypatch, *["<html><body><p>No results</p></body></html>"] * 2)
        with patch.object(finviz.health, "parse_failed") as failed:
            result = finviz.ticker_news(tickers)
        assert result.headlines == {} and result.complete is complete
        assert failed.call_count == failures

    def test_a_cooling_gate_sends_nothing(self, monkeypatch):
        fake = serve(monkeypatch)
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        result = finviz.ticker_news(["AAPL"])
        assert result.headlines == {} and result.complete is False and fake.calls == []

    def test_symbols_finviz_cannot_hold_are_never_asked(self, monkeypatch):
        fake = serve(monkeypatch, page(STOCK_NEWS))
        finviz.ticker_news(["VOD.L", "AAPL", "aapl2x3y4z5", "AAPL"])
        assert parse_qs(urlsplit(fake.calls[0]["url"]).query)["t"] == ["AAPL"]

    def test_every_answered_page_is_one_recorded_call(self, monkeypatch):
        serve(monkeypatch, page(STOCK_NEWS), page(ETF_NEWS))
        finviz.ticker_news(["AAPL", "MSFT", "SPY", "QQQ"])
        gate_module.flush()
        conn = get_connection()
        try:
            rows = conn.execute("SELECT ok FROM data_source_call_stats WHERE source = 'finviz'").fetchall()
        finally:
            conn.close()
        assert sum(r["ok"] for r in rows) == 2


class TestMarketNews:
    def test_the_saved_page_gives_the_news_column_and_leaves_the_blogs_out(self, monkeypatch):
        fake = serve(monkeypatch, page("market_news.html"))
        rows = finviz.market_news()
        assert urlsplit(fake.calls[0]["url"]).path == "/news"
        assert len(rows) == 5
        assert not any("zerohedge" in (r["url"] or "") for r in rows)
        assert all(r["title"] and r["url"].startswith("https://") for r in rows)

    def test_the_saved_page_lists_only_dates_so_every_row_is_noon_eastern_with_day_precision(self, monkeypatch):
        serve(monkeypatch, page("market_news.html"))
        rows = finviz.market_news()
        assert {r["published_precision"] for r in rows} == {"day"}
        assert {r["published_at"] for r in rows} == {utc(2026, 12, 12, 17, 0)}

    def test_a_failed_request_is_none(self, monkeypatch):
        serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.market_news() is None

    def test_a_changed_page_is_none_and_a_parse_failure(self, monkeypatch):
        serve(monkeypatch, "<html><body><p>Moved</p></body></html>")
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.market_news() is None
        failed.assert_called_once()

    def test_a_cooling_gate_sends_nothing(self, monkeypatch):
        fake = serve(monkeypatch)
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        assert finviz.market_news() is None and fake.calls == []


class TestArticleUrl:
    def test_the_quote_news_table_makes_hosted_links_absolute(self):
        frame = pd.DataFrame([{"Date": pd.Timestamp("2026-12-10 09:00"), "Title": "T", "Link": "/news/1/x", "Source": "Wire"}])
        assert finviz.news_rows(frame)[0]["url"] == "https://finviz.com/news/1/x"

    def test_an_absolute_link_is_kept(self):
        assert finviz._article_url("https://www.example.com/a?b=1") == "https://www.example.com/a?b=1"

    def test_no_link_is_none(self):
        assert finviz._article_url(None) is None and finviz._article_url("") is None
