import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import lxml.html
from lxml.etree import ParserError

# The quote page loads its news list with this call of Google's own page API after the page arrives; Google can change
# the call and the item layout without notice: a change is fixed here.
NEWS_RPC_ID = "kA4MVd"
NEWS_ITEM_COUNT = 12
ITEM_URL, ITEM_TITLE, ITEM_SOURCE, ITEM_PUBLISHED = 0, 1, 2, 4

NOT_FOUND_TITLE = "Google Finance"

_NON_LATIN_SHARE = 0.3


@dataclass
class Card:
    title: str
    url: str
    source: str
    published: Optional[datetime]


@dataclass
class NewsAnswer:
    cards: list
    # Items came back but none could be read: the item layout changed. No items at all is a quiet ticker.
    unreadable: bool = False


@dataclass
class QuotePage:
    found: bool
    title: str


def parse_quote_page(html: str) -> QuotePage:
    """The quote page proves a Google symbol exists; its news arrives separately (news_request_body)."""
    if not html or not html.strip():
        return QuotePage(False, "")
    try:
        doc = lxml.html.fromstring(html)
    except ParserError:
        return QuotePage(False, "")
    title = " ".join((doc.findtext(".//title") or "").split())
    # An unknown symbol or exchange still answers 200, with the bare site title.
    return QuotePage(bool(title) and title != NOT_FOUND_TITLE, title)


def news_request_body(listings: list[tuple[str, str]]) -> str:
    """The f.req value asking for the news of every (symbol, exchange), each tagged with its 1-based position."""
    calls = [[NEWS_RPC_ID, json.dumps([5, NEWS_ITEM_COUNT, [[None, [symbol, exchange]]]], separators=(",", ":")), None, str(i)]
             for i, (symbol, exchange) in enumerate(listings, start=1)]
    return json.dumps([calls], separators=(",", ":"))


def _card(item) -> Optional[Card]:
    if not isinstance(item, list) or len(item) <= ITEM_PUBLISHED:
        return None
    url, title, source, published = item[ITEM_URL], item[ITEM_TITLE], item[ITEM_SOURCE], item[ITEM_PUBLISHED]
    if not isinstance(url, str) or not url.startswith("https://") or not isinstance(title, str) or not title.strip():
        return None
    try:
        when = datetime.fromtimestamp(published, timezone.utc) if isinstance(published, (int, float)) and published > 0 else None
    except (OverflowError, OSError, ValueError):
        when = None
    return Card(" ".join(title.split()), url, source if isinstance(source, str) else "", when)


def parse_news_answer(body: str) -> dict[int, NewsAnswer]:
    """{1-based position: answer} for every listing Google answered; a listing missing from the result got no answer, which is not an empty answer."""
    answers: dict[int, NewsAnswer] = {}
    for line in (body or "").splitlines():
        if not line.startswith("[["):
            continue
        try:
            envelopes = json.loads(line)
        except ValueError:
            continue
        for envelope in envelopes:
            if not (isinstance(envelope, list) and len(envelope) > 2 and envelope[:2] == ["wrb.fr", NEWS_RPC_ID]):
                continue
            tag = envelope[-1]
            # A null payload is how this API reports a failed call.
            if not (isinstance(tag, str) and tag.isdigit()) or not isinstance(envelope[2], str):
                continue
            try:
                payload = json.loads(envelope[2])
            except ValueError:
                continue
            items = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], list) else []
            cards, seen = [], set()
            for item in items:
                card = _card(item)
                if card is not None and card.url not in seen:
                    seen.add(card.url)
                    cards.append(card)
            answers[int(tag)] = NewsAnswer(cards, unreadable=bool(items) and not cards)
    return answers


def looks_english_title(title: str) -> bool:
    letters = [c for c in title if c.isalpha()]
    if not letters:
        return True
    return sum(1 for c in letters if ord(c) > 0x24F) / len(letters) < _NON_LATIN_SHARE
