"""parse: the quote page only proves a symbol exists; the news call's request and answer; the English filter."""
import json
from datetime import datetime, timezone

import pytest

from news.gfetcher.parse import looks_english_title, news_request_body, parse_news_answer, parse_quote_page

from .helpers import NOT_FOUND_PAGE, REAL_ANSWER, card, news_body, quote_page


def test_a_page_with_its_own_title_is_found():
    page = parse_quote_page(quote_page(title="FTSE 250 Index Price - Google Finance"))
    assert page.found and page.title == "FTSE 250 Index Price - Google Finance"


def test_the_bare_site_title_means_google_has_no_page_for_the_symbol():
    assert not parse_quote_page(NOT_FOUND_PAGE).found


@pytest.mark.parametrize("html", ["", "   "])
def test_an_empty_body_is_not_a_page(html):
    assert not parse_quote_page(html).found


def test_the_request_body_asks_for_each_listing_by_its_position():
    assert news_request_body([("MU", "NASDAQ"), ("TSCO", "LON")]) == (
        '[[["kA4MVd","[5,12,[[null,[\\"MU\\",\\"NASDAQ\\"]]]]",null,"1"],'
        '["kA4MVd","[5,12,[[null,[\\"TSCO\\",\\"LON\\"]]]]",null,"2"]]]')


def test_a_real_answer_is_read_by_position_with_google_s_exact_time_and_source():
    answers = parse_news_answer(REAL_ANSWER)
    assert sorted(answers) == [1, 2]
    assert [c.source for c in answers[1].cards] == ["Nacionale", "TradingView", "Nasdaq"]
    assert answers[1].cards[0].title.startswith("What time does Micron report earnings on Thursday")
    assert answers[1].cards[0].url.startswith("https://www.nacionale.com/en/articles/")
    assert [c.published for c in answers[1].cards] == [
        datetime(2026, 12, 16, 7, 41, 55, tzinfo=timezone.utc), datetime(2026, 12, 16, 5, 56, tzinfo=timezone.utc),
        datetime(2026, 12, 16, 5, 20, tzinfo=timezone.utc)]
    assert [(c.source, c.published) for c in answers[2].cards] == [
        ("Yahoo Finance UK", datetime(2026, 12, 16, 7, 1, tzinfo=timezone.utc)),
        ("Yahoo Finance UK", datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc))]
    assert answers[2].cards[0].title == "Tesco: here’s the latest dividend and share price forecast for the next 12 months"


def test_the_order_of_the_answers_does_not_matter():
    a, b = card("https://a.test/1", "One"), card("https://b.test/2", "Two")
    answers = parse_news_answer(news_body({"2": [b], "1": [a]}))
    assert [c.url for c in answers[1].cards] == ["https://a.test/1"] and [c.url for c in answers[2].cards] == ["https://b.test/2"]


def test_a_failed_call_is_absent_while_an_empty_answer_is_an_empty_list():
    answers = parse_news_answer(news_body({"1": [], "2": None, "3": [card("https://a.test/1", "One")]}))
    assert answers[1].cards == [] and 2 not in answers and len(answers[3].cards) == 1


def test_no_items_is_a_quiet_ticker_but_items_none_of_which_read_are_unreadable():
    bad = [card("http://a.test/1", "Plain"), card("https://a.test/2", "  ")]
    answers = parse_news_answer(news_body({"1": [], "2": bad, "3": bad + [card("https://a.test/3", "Ok")]}))
    assert [answers[i].unreadable for i in (1, 2, 3)] == [False, True, False]


def test_a_tag_that_is_not_a_position_is_ignored():
    assert parse_news_answer(news_body({"x": [card("https://a.test/1", "One")], "": []})) == {}


def test_duplicate_non_https_and_untitled_items_are_skipped():
    items = [card("https://a.test/1", "One"), card("https://a.test/1", "One again"), card("http://a.test/2", "Plain"),
             card("https://a.test/3", "  ")]
    assert [c.title for c in parse_news_answer(news_body({"1": items}))[1].cards] == ["One"]


def test_an_item_without_a_time_has_none():
    [c] = parse_news_answer(news_body({"1": [card("https://a.test/1", "One", hours=None)]}))[1].cards
    assert c.published is None


def test_an_out_of_range_time_has_none_and_keeps_the_item():
    [c] = parse_news_answer(news_body({"1": [("https://a.test/1", "One", "Example News", type("Far", (), {"timestamp": lambda self: 10**15})())]}))[1].cards
    assert c.published is None and c.title == "One"


@pytest.mark.parametrize("body", ["", None, "not an answer", ")]}'\n\n5\n[[broken\n", json.dumps([["wrb.fr", "other", "[]", None, None, None, "1"]])])
def test_anything_else_gives_no_answers(body):
    assert parse_news_answer(body) == {}


def test_non_latin_titles_are_not_english():
    assert looks_english_title("Nikkei Surges 2,208 Points on Tuesday")
    assert not looks_english_title("巴士的報 日經指數大漲")
