"""Integrity of learn/learn_cards_seed.py, its 1:1 coverage against every glossary
term-box (templates/glossary/_*.html) and the card text learn/glossary_card_text.py
takes from the rendered term-boxes."""

import collections
import html
import logging
import re
import shutil

import jinja2
import pytest

from learn import glossary_card_text, learn_cards_seed

# Deliberately not the module's HTML parser, so that text it drops or mangles shows up.
TERM_BOX_RE = re.compile(
    r'<span class="term-title">(.*?)</span>(.*?)(?=<div class="term-box"|\Z)', re.DOTALL
)
CANDLE_RE = re.compile(
    r'<div class="candle-display">.*?<div class="candle-explanation">.*?</div>\s*</div>', re.DOTALL
)


def _normalize(text: str) -> str:
    return " ".join(html.unescape(text).split())


def _plain_text(markup: str) -> str:
    return _normalize(re.sub(r"<[^>]+>", " ", markup))


def _tags(markup: str) -> collections.Counter:
    return collections.Counter(re.findall(r"<([a-z][a-z0-9]*)", markup))


def _rendered_boxes() -> list:
    boxes = []
    for name in glossary_card_text.partial_names():
        rendered = glossary_card_text.render_partial(name)
        boxes += [(_normalize(title), body) for title, body in TERM_BOX_RE.findall(rendered)]
    return boxes


@pytest.fixture(scope="module")
def boxes() -> dict:
    return dict(_rendered_boxes())


@pytest.fixture(scope="module")
def texts() -> dict:
    return glossary_card_text.derive_card_texts()


def _card_texts(texts) -> list:
    return [(c, *texts[_normalize(c["term_title"])]) for c in learn_cards_seed.CARDS]


def _partials_in(tmp_path, monkeypatch, **partials):
    """Point the module at a glossary folder holding only the given partials."""
    folder = tmp_path / "glossary"
    folder.mkdir()
    for name, body in partials.items():
        (folder / f"_{name}.html").write_text(body, encoding="utf-8")
    monkeypatch.setattr(glossary_card_text, "TEMPLATES_DIR", tmp_path)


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


def test_glossary_coverage_every_term_box_has_a_seed_card(boxes):
    seed_titles = {_normalize(c["term_title"]) for c in learn_cards_seed.CARDS}
    missing = set(boxes) - seed_titles
    assert not missing, f"glossary term-boxes with no seed card: {missing}"


def test_glossary_coverage_no_orphan_seed_cards(boxes):
    seed_titles = {_normalize(c["term_title"]) for c in learn_cards_seed.CARDS}
    orphans = seed_titles - set(boxes)
    assert not orphans, f"seed cards with no matching glossary term-box: {orphans}"


def test_term_box_titles_are_unique():
    titles = [title for title, _ in _rendered_boxes()]
    assert len(titles) == len(set(titles))


def test_every_card_gets_a_nonempty_explanation(texts):
    for card in learn_cards_seed.CARDS:
        explanation, _ = texts.get(_normalize(card["term_title"]), ("", None))
        assert _plain_text(explanation), card["term_key"]


def test_every_card_says_the_same_as_its_term_box(boxes, texts):
    for card, explanation, _ in _card_texts(texts):
        body = CANDLE_RE.sub("", boxes[_normalize(card["term_title"])])
        assert _plain_text(explanation) == _plain_text(body), card["term_key"]
        # The box's slice ends with the closing tags of its containers, so only opening tags are counted.
        assert _tags(explanation) == _tags(body), card["term_key"]


def test_candle_drawing_goes_to_candle_html_and_not_into_the_explanation(boxes, texts):
    with_drawing = 0
    for card, explanation, candle_html in _card_texts(texts):
        drawings = CANDLE_RE.findall(boxes[_normalize(card["term_title"])])
        assert 'class="candle' not in explanation, card["term_key"]
        if not drawings:
            assert candle_html is None, card["term_key"]
            continue
        with_drawing += 1
        assert _plain_text(candle_html) == _plain_text("".join(drawings)), card["term_key"]
        assert _tags(candle_html) == _tags("".join(drawings)), card["term_key"]
        assert candle_html.count("<div") == candle_html.count("</div>"), card["term_key"]
    assert with_drawing


def test_no_card_links_to_a_bare_anchor(texts):
    explanations = [explanation for explanation, _ in texts.values()]
    assert not [e for e in explanations if 'href="#' in e]
    assert any('href="/glossary#' in e for e in explanations)


def test_anchor_links_point_to_the_glossary_page_and_ids_are_dropped(tmp_path, monkeypatch):
    _partials_in(tmp_path, monkeypatch, x=(
        '<div class="term-box" id="box"><span class="term-title">T &amp; U</span>'
        '<p id="para">See <a href="#other">other</a> and <a href="/markets#m">Markets</a>.</p></div>'
    ))
    explanation, candle_html = glossary_card_text.derive_card_texts()["T & U"]
    assert explanation == '<p>See <a href="/glossary#other" target="_blank" rel="noopener">other</a> and <a href="/markets#m">Markets</a>.</p>'
    assert candle_html is None


def test_an_undefined_variable_raises(tmp_path, monkeypatch):
    _partials_in(tmp_path, monkeypatch, x="<p>{{ not_a_glossary_value }}</p>")
    with pytest.raises(jinja2.UndefinedError):
        glossary_card_text.render_partial("glossary/_x.html")


def test_a_box_with_no_text_gives_no_card_text(tmp_path, monkeypatch):
    _partials_in(tmp_path, monkeypatch, x='<div class="term-box"><span class="term-title">Empty</span><p> </p></div>')
    assert glossary_card_text.derive_card_texts() == {}


@pytest.mark.restore_tables("learn_cards", "learn_term_state")
def test_a_partial_that_fails_to_render_keeps_the_stored_text(tmp_path, monkeypatch, caplog):
    from db.database import get_connection
    from db.schema import _seed_learn_cards

    templates = tmp_path / "glossary"
    shutil.copytree(glossary_card_text.TEMPLATES_DIR / "glossary", templates)
    (templates / "_candlesticks.html").write_text("{{ not_a_glossary_value }}", encoding="utf-8")
    monkeypatch.setattr(glossary_card_text, "TEMPLATES_DIR", tmp_path)

    conn = get_connection()
    try:
        stale = "UPDATE learn_cards SET question = 'old', explanation = 'stored', candle_html = 'drawing' WHERE term_key = ?"
        conn.execute(stale, ("hammer-bullish-rejection",))
        conn.execute(stale, ("stocks-and-shares",))
        with caplog.at_level(logging.ERROR):
            _seed_learn_cards(conn.cursor())
        conn.commit()
        rows = {
            r["term_key"]: r for r in conn.execute(
                "SELECT term_key, question, explanation, candle_html FROM learn_cards "
                "WHERE term_key IN ('hammer-bullish-rejection', 'stocks-and-shares')"
            )
        }
    finally:
        conn.close()

    failed, rendered = rows["hammer-bullish-rejection"], rows["stocks-and-shares"]
    assert (failed["explanation"], failed["candle_html"]) == ("stored", "drawing")
    assert failed["question"] != "old"
    assert rendered["explanation"].startswith("<p>") and rendered["candle_html"] is None
    assert "_candlesticks.html could not be read" in caplog.text
    assert "hammer-bullish-rejection" in caplog.text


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
