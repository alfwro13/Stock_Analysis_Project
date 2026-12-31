"""Card text of the Glossary Learning feature, taken from the rendered glossary partials."""

import copy
import html
import logging
from pathlib import Path

import jinja2
import lxml.html

from constants import (
    ML_CONFIDENCE_BASE_RATE,
    PREDICTION_HORIZON_DAYS,
    PRICE_ALERT_BLIND_SCANS,
    PRICE_ALERT_MIN_TICKERS,
)

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def glossary_context() -> dict:
    """The variables of the glossary partials, shared by the glossary page and the cards."""
    return {
        "prediction_horizon": PREDICTION_HORIZON_DAYS,
        "ml_confidence_base_rate": int(ML_CONFIDENCE_BASE_RATE),
        "price_alert_blind_scans": PRICE_ALERT_BLIND_SCANS,
        "price_alert_min_tickers": PRICE_ALERT_MIN_TICKERS,
    }


def normalize_title(title: str) -> str:
    return " ".join(html.unescape(title).split())


def partial_names() -> list:
    return sorted(f"glossary/{path.name}" for path in (TEMPLATES_DIR / "glossary").glob("_*.html"))


def render_partial(name: str) -> str:
    """Strict: a variable missing from glossary_context() raises instead of rendering as nothing."""
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR), undefined=jinja2.StrictUndefined, autoescape=True
    )
    return environment.get_template(name).render(glossary_context())


def _box_text(box) -> tuple:
    box = copy.deepcopy(box)
    title_element = box.find_class("term-title")[0]
    title = normalize_title(title_element.text_content())
    title_element.drop_tree()

    for element in box.iterdescendants():
        element.attrib.pop("id", None)
    for link in box.iter("a"):
        if link.get("href", "").startswith("#"):
            link.set("href", "/glossary" + link.get("href"))
            # In the same tab it would end the running study session.
            link.set("target", "_blank")
            link.set("rel", "noopener")

    candles = []
    for candle in box.find_class("candle-display"):
        candles.append(lxml.html.tostring(candle, encoding="unicode", with_tail=False))
        candle.drop_tree()

    explanation = ""
    if box.text_content().strip():
        explanation = html.escape(box.text or "", quote=False) + "".join(
            lxml.html.tostring(child, encoding="unicode") for child in box
        )
    return title, explanation.strip(), "\n".join(candles) or None


def derive_card_texts() -> dict:
    """{term title: (explanation HTML, candle HTML or None)}. A partial that fails is logged and left out."""
    texts = {}
    for name in partial_names():
        try:
            boxes = lxml.html.fromstring(render_partial(name)).find_class("term-box")
            for title, explanation, candle_html in map(_box_text, boxes):
                if explanation:
                    texts[title] = (explanation, candle_html)
        except Exception as e:
            logger.error("Learn card text: %s could not be read: %s", name, e)
    return texts
