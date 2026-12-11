"""Stock Detail analyst actions table: rows, source line, empty state, and no section for funds."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from pages.page_data_stock_panels import analyst_panel

pytestmark = [pytest.mark.restore_tables("analyst_actions", "stock_signals", "fundamentals_snapshots"), pytest.mark.usefixtures("offline_yahoo")]

NOW = datetime.now(timezone.utc)


def _day(days_ago):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


def _signal(ticker, quote_type="EQUITY", currency="USD"):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, quote_type, currency) VALUES (?, 10.0, ?, ?)", (ticker, quote_type, currency))
        conn.commit()
    finally:
        conn.close()


def _seed(ticker, rows, source="yahoo"):
    stores.save_analyst_actions(ticker, source, store.utc_stamp(NOW), rows)


ROWS = [
    (_day(1), "Big Bank", "Upgrade", "Hold", "Buy", 150.0, 170.0),
    (_day(3), "Small Bank", "Downgrade", "Buy", "Sell", None, None),
    (_day(5), "Third Bank", "Initiated", None, "Buy", None, 99.5),
]


def test_panel_without_rows_has_no_source_and_no_rows():
    assert analyst_panel("ZZANL0", {}) == {"source": None, "rows": []}


def test_panel_formats_rows_classes_and_source():
    _seed("ZZANL1", ROWS)
    panel = analyst_panel("ZZANL1", {"currency": "USD"})
    assert panel["source"] == "Yahoo Finance"
    assert panel["rows"][0] == {"date": _day(1), "firm": "Big Bank", "action": "Upgrade", "action_class": "text-success",
                                "rating": "Hold → Buy", "target": "$150.00 → $170.00"}
    assert panel["rows"][1]["action_class"] == "text-danger" and panel["rows"][1]["target"] == "—"
    assert panel["rows"][2]["action_class"] == "" and panel["rows"][2]["rating"] == "Buy" and panel["rows"][2]["target"] == "$99.50"


def test_panel_is_capped_at_the_shown_limit():
    _seed("ZZANL2", [(_day(i), f"Firm {i}", "Upgrade", None, "Buy", None, None) for i in range(1, 6)])
    with patch("pages.page_data_stock_panels.ANALYST_ACTIONS_SHOWN", 2):
        assert len(analyst_panel("ZZANL2", {})["rows"]) == 2


@pytest.mark.pages
def test_stock_detail_renders_the_table_with_its_source(client):
    _signal("ZZANL3")
    _seed("ZZANL3", ROWS)
    resp = client.get("/stock/ZZANL3")
    assert resp.status_code == 200
    assert 'id="analyst-actions"' in resp.text
    section = resp.text.split('id="analyst-actions"')[1].split("</table>")[0]
    assert "Big Bank" in section and "Upgrade" in section and "Hold → Buy" in section and "$150.00 → $170.00" in section
    assert "Source: Yahoo Finance" in resp.text


@pytest.mark.pages
def test_stock_detail_shows_empty_state_without_rows(client):
    _signal("ZZANL4")
    resp = client.get("/stock/ZZANL4")
    assert resp.status_code == 200
    assert 'id="analyst-actions"' in resp.text
    assert "No analyst actions stored yet." in resp.text
    assert "Source:" not in resp.text.split('id="analyst-actions"')[1].split("</div>")[0]


@pytest.mark.pages
def test_stock_detail_has_no_section_for_an_etf(client):
    _signal("ZZANL5", quote_type="ETF")
    _seed("ZZANL5", ROWS)
    resp = client.get("/stock/ZZANL5")
    assert resp.status_code == 200
    assert 'id="analyst-actions"' not in resp.text


@pytest.mark.pages
def test_stock_detail_escapes_firm_names(client):
    _signal("ZZANL6")
    _seed("ZZANL6", [(_day(1), "<script>x</script> Bank", "Upgrade", "Hold", "Buy", None, None)])
    resp = client.get("/stock/ZZANL6")
    assert "<script>x</script> Bank" not in resp.text and "&lt;script&gt;" in resp.text
