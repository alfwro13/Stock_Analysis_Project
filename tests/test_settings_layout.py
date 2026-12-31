"""Settings page layout rules: long tables sit in collapsed boxes, limits share rows."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PARTIALS = sorted((ROOT / "templates" / "settings").glob("*.html"))

# Script-filled tables that stay short. A table that can grow goes in a settings-table-box.
SHORT_TABLES = {
    "fund-fresh-body", "diag-data-sources-body", "mcp-remote-requests-body", "mcp-remote-apps-body",
    "mcp-keys-body",
}


class _TableBoxes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.outside = set()
        self.inside = set()
        self.open_boxes = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "details":
            is_box = "settings-table-box" in (attrs.get("class") or "").split()
            self.stack.append(is_box)
            if is_box and "open" in attrs:
                self.open_boxes.append(attrs.get("id"))
        elif tag == "tbody" and attrs.get("id"):
            (self.inside if any(self.stack) else self.outside).add(attrs["id"])

    def handle_endtag(self, tag):
        if tag == "details":
            self.stack.pop()


@pytest.fixture(scope="module")
def tables():
    parser = _TableBoxes()
    for path in PARTIALS:
        parser.feed(path.read_text(encoding="utf-8"))
    assert parser.stack == []
    return parser


def test_long_settings_tables_are_in_collapsed_boxes(tables):
    assert tables.outside - SHORT_TABLES == set(), "put a table that can grow inside <details class=\"settings-table-box\">"
    assert {"ft-eu-tbody", "diag-data-source-disagreements-body", "mcp-remote-activity-body", "mcp-changes-body"} <= tables.inside
    assert tables.open_boxes == []


def test_mcp_card_links_to_log_viewer_without_its_table(client):
    html = client.get("/settings").text
    assert 'href="/mcp-log-viewer"' in html
    assert "mcp-problems-" not in html


def test_report_limit_is_rendered_with_its_saved_value(client):
    import config
    html = client.get("/settings").text
    tag = re.search(r'<input[^>]*id="mcp-reports-per-hour"[^>]*>', html).group(0)
    assert f'value="{config.load_config()["MCP_REPORTS_PER_HOUR"]}"' in tag


def test_mcp_limits_share_rows(client):
    html = client.get("/settings").text
    grids = html.split('class="settings-field-grid"')[1:]
    assert len(grids) == 2
    for field in ("mcp_write_limit_changes_per_day", "mcp-talk-per-hour", "mcp-reports-per-hour"):
        assert f'id="{field}"' in grids[0]
    assert 'id="mcp_research_limit_tickers_per_day"' in grids[1]


@pytest.mark.restore_tables("ml_score_log_runs")
def test_ml_score_test_block_shows_the_collected_dates_of_both_markets(client):
    from constants import ML_FEATURES, ML_LABEL, ML_SCORE_LOG_MIN_SHARES
    from db import database as db
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM ml_score_log_runs")
        conn.executemany("""INSERT INTO ml_score_log_runs (date, exchange, scored_at, on_time, model_trained_at, label, features, rows)
                            VALUES (?, ?, '2024-02-10 01:40:00', 1, NULL, ?, ?, ?)""",
                         [(day, exchange, ML_LABEL, ML_FEATURES, ML_SCORE_LOG_MIN_SHARES[exchange])
                          for day, exchange in (("2024-02-08", "NYSE"), ("2024-02-09", "NYSE"), ("2024-02-09", "LSE"))])
        conn.commit()
    finally:
        conn.close()
    html = client.get("/settings").text
    assert "ML Confidence Score Test" in html
    assert "once 200 trading days are collected" in html
    assert "Collected so far: New York 2, London 1." in html
