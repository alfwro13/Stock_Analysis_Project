"""Integrity of learn/learn_cards_seed.py and its
1:1 coverage against every glossary term-box (templates/glossary/_*.html)."""

import html
import re
from pathlib import Path

import pytest

from learn import learn_cards_seed

GLOSSARY_DIR = Path(__file__).parent.parent.parent / "templates" / "glossary"

TERM_TITLE_RE = re.compile(r'<span class="term-title">(.*?)</span>', re.DOTALL)
TERM_BOX_RE = re.compile(
    r'<span class="term-title">(.*?)</span>(.*?)(?=<div class="term-box">|\Z)', re.DOTALL
)


def _glossary_candle_html_by_title() -> dict:
    result = {}
    for path in GLOSSARY_DIR.glob("_*.html"):
        content = path.read_text(encoding="utf-8")
        for title, body in TERM_BOX_RE.findall(content):
            if 'class="candle-display"' not in body:
                continue
            start = body.index('<div class="candle-display">')
            end = body.index("</div>", body.index("candle-explanation", start))
            end = body.index("</div>", end + 6) + len("</div>")
            result[_normalize(title)] = body[start:end].strip()
    return result


def _normalize(text: str) -> str:
    return " ".join(html.unescape(text).split())


def _plain_text(markup: str) -> str:
    return _normalize(re.sub(r"<[^>]+>", " ", markup))


def _glossary_term_titles() -> set:
    titles = set()
    for path in GLOSSARY_DIR.glob("_*.html"):
        content = path.read_text(encoding="utf-8")
        for match in TERM_TITLE_RE.findall(content):
            titles.add(_normalize(match))
    return titles


def test_term_keys_are_unique():
    keys = [c["term_key"] for c in learn_cards_seed.CARDS]
    assert len(keys) == len(set(keys))


def test_term_titles_are_unique():
    titles = [c["term_title"] for c in learn_cards_seed.CARDS]
    assert len(titles) == len(set(titles))


def test_every_card_has_exactly_3_distinct_nonempty_distractors():
    for card in learn_cards_seed.CARDS:
        distractors = card["distractors"]
        assert len(distractors) == 3, card["term_key"]
        assert len(set(distractors)) == 3, card["term_key"]
        assert all(d.strip() for d in distractors), card["term_key"]


def test_answer_not_among_distractors():
    for card in learn_cards_seed.CARDS:
        assert card["answer"] not in card["distractors"], card["term_key"]


def test_every_level_section_is_nonempty():
    section_ids = {c["section_id"] for c in learn_cards_seed.CARDS}
    for section_id, _ in learn_cards_seed.LEVELS:
        assert section_id in section_ids, f"level '{section_id}' has no cards"


def test_every_card_section_id_is_a_declared_level():
    level_ids = {section_id for section_id, _ in learn_cards_seed.LEVELS}
    for card in learn_cards_seed.CARDS:
        assert card["section_id"] in level_ids, card["term_key"]


def test_glossary_coverage_every_term_box_has_a_seed_card():
    glossary_titles = _glossary_term_titles()
    seed_titles = {_normalize(c["term_title"]) for c in learn_cards_seed.CARDS}
    missing = glossary_titles - seed_titles
    assert not missing, f"glossary term-boxes with no seed card: {missing}"


def test_glossary_coverage_no_orphan_seed_cards():
    glossary_titles = _glossary_term_titles()
    seed_titles = {_normalize(c["term_title"]) for c in learn_cards_seed.CARDS}
    orphans = seed_titles - glossary_titles
    assert not orphans, f"seed cards with no matching glossary term-box: {orphans}"


def test_mcp_server_cards_say_the_same_as_the_glossary():
    content = (GLOSSARY_DIR / "_mcp_server.html").read_text(encoding="utf-8")
    boxes = {_plain_text(title): _plain_text(body) for title, body in TERM_BOX_RE.findall(content)}
    cards = {_plain_text(c["term_title"]): _plain_text(c["explanation"]) for c in learn_cards_seed.CARDS if c["section_id"] == "mcp-server"}
    assert cards == boxes


def test_every_card_has_a_nonempty_explanation():
    for card in learn_cards_seed.CARDS:
        assert card.get("explanation", "").strip(), card["term_key"]


def test_candle_html_cards_contain_candle_display_markup():
    for card in learn_cards_seed.CARDS:
        candle_html = card.get("candle_html")
        if candle_html is not None:
            assert "candle-display" in candle_html, card["term_key"]


def test_candle_html_is_well_formed():
    for card in learn_cards_seed.CARDS:
        candle_html = card.get("candle_html")
        if candle_html is not None:
            opens = len(re.findall(r"<div", candle_html))
            closes = len(re.findall(r"</div>", candle_html))
            assert opens == closes, f"{card['term_key']}: unbalanced <div> tags in candle_html"
            assert candle_html.strip().endswith("</div>"), card["term_key"]


def test_candle_html_matches_glossary_term_box_markup():
    glossary_candle_html = _glossary_candle_html_by_title()
    for card in learn_cards_seed.CARDS:
        candle_html = card.get("candle_html")
        if candle_html is None:
            continue
        title = _normalize(card["term_title"])
        assert title in glossary_candle_html, card["term_key"]
        assert candle_html.strip() == glossary_candle_html[title], card["term_key"]


def test_progress_on_the_old_mcp_server_card_key_moves_to_the_new_key():
    """migrate_db runs before the seed deletes unseeded keys, so the MCP Server card keeps its review history."""
    import sqlite3

    from db.schema import migrate_db

    assert "mcp-server" in {c["term_key"] for c in learn_cards_seed.CARDS}
    assert "claude-mcp-server" not in {c["term_key"] for c in learn_cards_seed.CARDS}
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE learn_term_state (term_key TEXT PRIMARY KEY, box INTEGER NOT NULL DEFAULT 0, total_reviews INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT INTO learn_term_state (term_key, box, total_reviews) VALUES ('claude-mcp-server', 3, 7)")
    conn.commit()
    migrate_db(conn, conn.cursor())
    migrate_db(conn, conn.cursor())
    rows = [tuple(r) for r in conn.execute("SELECT term_key, box, total_reviews FROM learn_term_state")]
    conn.close()
    assert rows == [("mcp-server", 3, 7)]


def test_the_answer_is_not_much_longer_than_every_wrong_option():
    given_away = [c["term_key"] for c in learn_cards_seed.CARDS if len(c["answer"]) > 1.4 * max(map(len, c["distractors"]))]
    assert not given_away, f"shorten the answer or write fuller wrong options: {given_away}"


def test_picking_the_longest_option_does_not_pass_the_quiz():
    longest = [c["term_key"] for c in learn_cards_seed.CARDS if len(c["answer"]) > max(map(len, c["distractors"]))]
    assert len(longest) <= len(learn_cards_seed.CARDS) / 3
