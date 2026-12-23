"""Stock Detail upcoming-report timing and estimate text."""
from datetime import datetime, timedelta, timezone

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


def test_panel_without_an_upcoming_report_is_empty():
    assert earnings_panel("ZZERN0", {}) == {}


def test_panel_upcoming_timing_and_estimate_only_for_today_or_later():
    future = (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat()
    past = (datetime.now(timezone.utc).date() - timedelta(days=10)).isoformat()
    _event("ZZERN2", future, timing="AMC", eps_est=2.0, currency="GBP")
    _event("ZZERN2", past, timing="BMO", eps_est=3.0)
    assert earnings_panel("ZZERN2", {"next_earnings_date": future}) == {
        "timing": "after the close", "eps_est": "2.00 GBP"}
    assert earnings_panel("ZZERN2", {"next_earnings_date": past}) == {}


@pytest.mark.pages
def test_stock_detail_shows_upcoming_timing_and_estimate(client):
    future = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
    _signal("ZZERN5", future)
    _event("ZZERN5", future, timing="BMO", eps_est=0.75, currency="USD")
    resp = client.get("/stock/ZZERN5")
    assert resp.status_code == 200
    assert "Reports before the open." in resp.text
    assert "EPS estimate 0.75 USD." in resp.text


@pytest.mark.pages
@pytest.mark.parametrize("flag, marked", [(1, True), (0, False), (None, False)])
def test_stock_detail_marks_only_a_date_yahoo_estimates(client, flag, marked):
    _signal("ZZERN6", (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat())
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
