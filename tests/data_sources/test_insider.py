"""Insider trades for the Insider Trading Alerts: Yahoo's free-text actions and frames, and which source the resolver reads per market."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from data_sources import insider
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection

pytestmark = [pytest.mark.restore_tables("insider_transactions", "fundamentals_snapshots", "data_source_call_log", "data_source_call_stats"),
              pytest.mark.usefixtures("offline_yahoo")]

US, UK = "AAPL", "BP.L"
NOW = datetime.now(timezone.utc)
TODAY = NOW.date().isoformat()
YAHOO_FETCH = "data_sources.yahoo_engine.yahoo_engine.get_insider_transactions"


def stamp(days_ago=0):
    return store.utc_stamp(NOW - timedelta(days=days_ago))


def seed_page(ticker, days_ago=0):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at) "
            "VALUES (?, 'finviz', ?, '{}', 'h', ?, ?)", (ticker, TODAY, stamp(days_ago), stamp(days_ago)))
        conn.commit()
    finally:
        conn.close()


def seed_finviz(ticker, insider_name="Finviz Person", shares=1000.0, value=200000.0):
    stores.save_insider_trades(ticker, "finviz", stamp(), [(TODAY, insider_name, "Buy", shares, "CEO", 200.0, value, None, None, "https://example.com/f")])


def frame(text="Purchase at price 12.34 per share.", **over):
    row = {"Start Date": TODAY, "Text": text, "Value": 100000, "Shares": 500, "Insider": "Jane Doe", "Position": "CEO", "URL": "https://example.com/y"}
    row.update(over)
    return pd.DataFrame([row])


def finviz_on(enabled=True):
    return patch("data_sources.insider.finviz.limits", return_value={"enabled": enabled})


class TestYahooType:

    @pytest.mark.parametrize("text, expected", [
        ("Purchase at price 12.34 per share.", "Buy"),
        ("Sale at price 1.00 - 2.00 per share.", "Sale"),
        ("Conversion of Exercise of derivative security", "Option Exercise"),
        ("Stock Award(Grant) at price 0.00 per share.", "Stock Award(Grant)"),
        ("P - Purchase", "Buy"),
        ("Acquisition", "Buy"),
    ])
    def test_mapping(self, text, expected):
        assert insider.yahoo_type(text) == expected


class TestYahooRows:

    def test_complete_row_with_single_price(self):
        rows = insider.yahoo_rows(frame())
        assert rows == [(TODAY, "Jane Doe", "Buy", 500.0, "CEO", 12.34, 100000.0, None, None, "https://example.com/y")]

    def test_price_range_is_none(self):
        assert insider.yahoo_rows(frame("Sale at price 1.00 - 2.00 per share."))[0][5] is None

    def test_incomplete_rows_skipped(self):
        bad = pd.concat([frame(**{"Start Date": None}), frame(Text=None), frame(Insider=None), frame(Shares=None), frame()])
        assert len(insider.yahoo_rows(bad)) == 1

    def test_none_and_empty_frames(self):
        assert insider.yahoo_rows(None) == []
        assert insider.yahoo_rows(pd.DataFrame()) == []

    def test_fuzzy_column_names(self):
        renamed = frame().rename(columns={"Start Date": "Transaction Date", "Text": "Transaction"})
        assert len(insider.yahoo_rows(renamed)) == 1


class TestRecentTrades:

    def test_current_finviz_page_used_without_yahoo(self):
        seed_page(US)
        seed_finviz(US)
        with finviz_on(), patch(YAHOO_FETCH) as yahoo:
            source, trades = insider.recent_trades(US, "2000-01-01")
        assert source == "finviz" and len(trades) == 1 and trades[0]["insider"] == "Finviz Person"
        yahoo.assert_not_called()

    def test_stale_page_falls_to_yahoo(self):
        seed_page(US, days_ago=5)
        seed_finviz(US)
        with finviz_on(), patch(YAHOO_FETCH, return_value=frame()):
            source, trades = insider.recent_trades(US, "2000-01-01")
        assert source == "yahoo" and [t["insider"] for t in trades] == ["Jane Doe"]

    def test_page_just_inside_max_age_is_current(self):
        seed_page(US, days_ago=3)
        seed_finviz(US)
        with finviz_on(), patch(YAHOO_FETCH) as yahoo:
            assert insider.recent_trades(US, "2000-01-01")[0] == "finviz"
        yahoo.assert_not_called()

    def test_finviz_disabled_uses_yahoo(self):
        seed_page(US)
        seed_finviz(US)
        with finviz_on(False), patch(YAHOO_FETCH, return_value=frame()):
            assert insider.recent_trades(US, "2000-01-01")[0] == "yahoo"

    def test_uk_ticker_uses_yahoo_even_with_finviz_rows(self):
        seed_page(UK)
        seed_finviz(UK)
        with finviz_on(), patch(YAHOO_FETCH, return_value=frame()):
            source, trades = insider.recent_trades(UK, "2000-01-01")
        assert source == "yahoo" and [t["insider"] for t in trades] == ["Jane Doe"]

    def test_yahoo_rows_stored_with_source_yahoo(self):
        with finviz_on(False), patch(YAHOO_FETCH, return_value=frame()):
            insider.recent_trades(US, "2000-01-01")
        conn = get_connection()
        try:
            rows = conn.execute("SELECT source, txn_type, price FROM insider_transactions WHERE ticker = ?", (US,)).fetchall()
        finally:
            conn.close()
        assert [(r["source"], r["txn_type"], r["price"]) for r in rows] == [("yahoo", "Buy", 12.34)]

    def test_since_date_filters_old_trades(self):
        old = frame(**{"Start Date": (NOW - timedelta(days=30)).date().isoformat()})
        with finviz_on(False), patch(YAHOO_FETCH, return_value=old):
            assert insider.recent_trades(US, TODAY) == ("yahoo", [])

    def test_empty_yahoo_answer_is_an_answer(self):
        with finviz_on(False), patch(YAHOO_FETCH, return_value=pd.DataFrame()):
            assert insider.recent_trades(US, "2000-01-01") == ("yahoo", [])

    def test_failed_yahoo_returns_none(self):
        with finviz_on(False), patch(YAHOO_FETCH, return_value=None):
            assert insider.recent_trades(US, "2000-01-01") is None
