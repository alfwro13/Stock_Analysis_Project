"""Stock Detail earnings history table and upcoming-report timing/estimate text."""
from datetime import date, timedelta

import pytest

from db import database as db
from pages.page_data_stock_panels import earnings_panel

pytestmark = pytest.mark.restore_tables("earnings_events", "stock_signals")

_BLANK = {
    "timing": None, "fiscal_period": None, "fiscal_end_date": None, "eps_est": None, "eps_act": None,
    "eps_surprise": None, "rev_est": None, "rev_act": None, "currency": None, "fetched_at": "2026-12-01 00:00:00",
}


def _event(ticker, report_date, source="finviz", **fields):
    row = {**_BLANK, "ticker": ticker, "report_date": report_date, "source": source, **fields}
    conn = db.get_connection()
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO earnings_events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
        conn.commit()
    finally:
        conn.close()


def _signal(ticker, next_earnings_date=None):
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, next_earnings_date) VALUES (?, 10.0, ?)",
            (ticker, next_earnings_date),
        )
        conn.commit()
    finally:
        conn.close()


def test_panel_without_rows_is_empty():
    assert earnings_panel("ZZERN0", {}) == {"upcoming": {}, "rows": []}


def test_panel_formats_rows_and_missing_values():
    _event("ZZERN1", "2026-10-20", fiscal_period="Q3 2026", eps_est=1.5, eps_act=1.62, eps_surprise=0.052,
           rev_est=1.2e9, rev_act=1.234e9, currency="USD")
    _event("ZZERN1", "2026-07-20", source="lsedata", eps_act=-0.3, eps_surprise=-0.1)
    rows = earnings_panel("ZZERN1", {})["rows"]
    assert rows[0] == {
        "date": "2026-10-20", "period": "Q3 2026", "eps_est": "1.50", "eps_act": "1.62", "surprise": "+5.2%",
        "surprise_class": "text-success", "rev_est": "1.20B USD", "rev_act": "1.23B USD",
    }
    assert rows[1]["period"] == "—" and rows[1]["eps_est"] == "—"
    assert rows[1]["rev_act"] == "—" and rows[1]["surprise"] == "-10.0%"
    assert rows[1]["surprise_class"] == "text-danger"


def test_panel_upcoming_timing_and_estimate_only_for_today_or_later():
    future = (date.today() + timedelta(days=10)).isoformat()
    past = (date.today() - timedelta(days=10)).isoformat()
    _event("ZZERN2", future, timing="AMC", eps_est=2.0, currency="GBP")
    _event("ZZERN2", past, timing="BMO", eps_est=3.0)
    assert earnings_panel("ZZERN2", {"next_earnings_date": future})["upcoming"] == {
        "timing": "after the close", "eps_est": "2.00 GBP"}
    assert earnings_panel("ZZERN2", {"next_earnings_date": past})["upcoming"] == {}


@pytest.mark.pages
def test_stock_detail_renders_history_table(client):
    _signal("ZZERN3")
    _event("ZZERN3", "2026-10-20", fiscal_period="Q3 2026", eps_est=1.5, eps_act=1.62, eps_surprise=0.052,
           rev_est=1.2e9, rev_act=1.234e9, currency="USD")
    _event("ZZERN3", "2026-07-20", eps_act=0.9)
    resp = client.get("/stock/ZZERN3")
    assert resp.status_code == 200
    assert 'id="earnings-history"' in resp.text
    assert "Earnings history" in resp.text
    assert "+5.2%" in resp.text and "1.23B USD" in resp.text and "Q3 2026" in resp.text
    assert "—" in resp.text.split('id="earnings-history"')[1].split("</table>")[0]


@pytest.mark.pages
def test_stock_detail_hides_section_without_rows(client):
    _signal("ZZERN4")
    resp = client.get("/stock/ZZERN4")
    assert resp.status_code == 200
    assert 'id="earnings-history"' not in resp.text


@pytest.mark.pages
def test_stock_detail_shows_upcoming_timing_and_estimate(client):
    future = (date.today() + timedelta(days=5)).isoformat()
    _signal("ZZERN5", future)
    _event("ZZERN5", future, timing="BMO", eps_est=0.75, currency="USD")
    resp = client.get("/stock/ZZERN5")
    assert resp.status_code == 200
    assert "Reports before the open." in resp.text
    assert "EPS estimate 0.75 USD." in resp.text


@pytest.mark.pages
@pytest.mark.parametrize("flag, marked", [(1, True), (0, False), (None, False)])
def test_stock_detail_marks_only_a_date_yahoo_estimates(client, flag, marked):
    _signal("ZZERN6", (date.today() + timedelta(days=10)).isoformat())
    conn = db.get_connection()
    try:
        conn.execute("UPDATE stock_signals SET next_earnings_is_estimate = ? WHERE ticker = 'ZZERN6'", (flag,))
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/stock/ZZERN6")
    assert resp.status_code == 200
    assert "Next Earnings Report is scheduled for" in resp.text
    assert ("marks this date as an estimate" in resp.text) is marked
