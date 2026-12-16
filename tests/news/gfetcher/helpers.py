"""Shared fixtures for the Google News Fetcher tests: synthetic quote pages and fake HTTP answers (no test reaches the network)."""
import html
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import requests

TABLES = (
    "news_articles", "gfetcher_request_log", "gfetcher_state", "gfetcher_symbol_map",
    "gfetcher_publishers", "gfetcher_ticker_state", "gfetcher_leads", "gfetcher_crashes",
)


def card(url, title, source="Example News", hours=2):
    """A news item as (url, title, source, published); `hours` is its age, None for an item Google gave no time."""
    published = None if hours is None else datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours)
    return (url, title, source, published)


class Page(str):
    """A quote page (its HTML is the title) that also carries the news cards FakeGoogle answers for its listing."""

    cards = ()


def quote_page(title="Apple Inc (AAPL) Stock Price & News - Google Finance", cards=()):
    page = Page(f"<html><head><title>{html.escape(title)}</title></head><body></body></html>")
    page.cards = list(cards)
    return page


def news_item(url, title, source, published):
    epoch = None if published is None else int(published.timestamp())
    return [url, title, source, "https://images.example/t.jpg", epoch, False, False, "https://images.example/f.png", None,
            ["/m/0example"], "123", None, 300, 168, epoch, True, "Summary."]


def news_body(by_tag):
    """Google's `)]}'` answer to a news call: {tag: cards, or None for a failed call}; envelopes follow the dict's order."""
    lines = [")]}'", ""]
    for tag, cards in by_tag.items():
        payload = None if cards is None else json.dumps([[news_item(*c) for c in cards], None], separators=(",", ":"))
        line = json.dumps([["wrb.fr", "kA4MVd", payload, None, None, None, tag]], separators=(",", ":"))
        lines += [str(len(line)), line]
    trailer = '[["di",172],["af.httprm",171,"1",8]]'
    return "\n".join(lines + [str(len(trailer)), trailer, "25", '[["e",5,null,null,100]]']) + "\n"


REAL_ANSWER = Path(__file__).with_name("google_news_answer.txt").read_text(encoding="utf-8")
NOT_FOUND_PAGE = "<html><head><title>Google Finance</title></head><body></body></html>"


def http_error(status, retry_after=None):
    response = requests.Response()
    response.status_code = status
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return requests.HTTPError(f"{status}", response=response)


def article_html(words=120, lang="en", date=None):
    meta = f'<meta property="article:published_time" content="{date}">' if date else ""
    body = " ".join(["Shares rose after the company reported strong results."] * (words // 8))
    return f'<html lang="{lang}"><head><title>T</title>{meta}</head><body><article><p>{body}</p></article></body></html>'


class FakeGoogle:
    """Answers Google URLs from a dict keyed by a substring of "SYMBOL:EXCHANGE" or of the URL; a value may be a quote page (carrying the
    cards a news call answers for that listing), an exception to raise, or a dict keyed by socket family for an answer per IP stack.
    `news_script` replaces the answer to the news calls in turn: a body string, an exception to raise, or None for the normal answer."""

    def __init__(self, answers, news_script=()):
        self.answers = answers
        self.news_script = list(news_script)
        self.urls = []
        self.calls = []
        self.headers = []
        self.news_calls = []

    def _answer(self, answer, kwargs):
        if isinstance(answer, dict):
            answer = answer.get(kwargs.get("family"), answer.get(None))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def __call__(self, url, headers, **kwargs):
        self.urls.append(url)
        self.headers.append(headers)
        self.calls.append(kwargs)
        if "batchexecute" in url:
            return self._news(url, kwargs)
        for key, answer in self.answers.items():
            if key in url:
                return self._answer(answer, kwargs)
        raise AssertionError(f"unexpected Google URL {url}")

    def _news(self, url, kwargs):
        form = kwargs.get("form")
        assert form is not None, "a news call must carry a form body"
        listings = [tuple(json.loads(call[1])[2][0][1]) for call in json.loads(parse_qs(form)["f.req"][0])[0]]
        self.news_calls.append(listings)
        scripted = self.news_script.pop(0) if self.news_script else None
        if isinstance(scripted, BaseException):
            raise scripted
        if scripted is not None:
            return scripted
        by_tag = {}
        for position, (symbol, exchange) in enumerate(listings, start=1):
            for key, answer in self.answers.items():
                if key in f"{symbol}:{exchange}":
                    answer = self._answer(answer, kwargs)
                    if answer is not None:
                        by_tag[str(position)] = getattr(answer, "cards", [])
                    break
        return news_body(by_tag)
