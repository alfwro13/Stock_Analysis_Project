"""Analyst actions: Yahoo's upgrades_downgrades mapped to analyst_actions rows, which source answers per market, storing and showing them."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from data_sources import analyst
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection

pytestmark = [pytest.mark.restore_tables("analyst_actions", "fundamentals_snapshots", "data_source_call_log", "data_source_call_stats"),
              pytest.mark.usefixtures("offline_yahoo")]

US, UK = "AAPL", "BP.L"
NOW = datetime.now(timezone.utc)
TODAY = NOW.date().isoformat()
YAHOO_FETCH = "data_sources.yahoo_engine.yahoo_engine.get_upgrades_downgrades"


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


def seed(ticker, source, firm="Big Bank", action="Upgrade", date=TODAY, rating_from="Hold", rating_to="Buy", pt_from=None, pt_to=None):
    stores.save_analyst_actions(ticker, source, stamp(), [(date, firm, action, rating_from, rating_to, pt_from, pt_to)])


def frame(*records):
    """A yfinance upgrades_downgrades frame: GradeDate index; each record overrides the defaults (`date` sets the index)."""
    base = {"Firm": "Big Bank", "ToGrade": "Buy", "FromGrade": "Hold", "Action": "up", "priceTargetAction": "Raises",
            "currentPriceTarget": 170.0, "priorPriceTarget": 150.0}
    merged = [{**base, **r} for r in records]
    index = pd.DatetimeIndex([pd.Timestamp(m.pop("date", TODAY)) for m in merged], name="GradeDate")
    return pd.DataFrame(merged, index=index)


def finviz_on(enabled=True):
    return patch("data_sources.finviz.limits", return_value={"enabled": enabled})


class TestYahooRows:

    def test_actions_are_mapped_and_main_is_dropped(self):
        rows = analyst.yahoo_rows(frame(
            {"Action": "up", "Firm": "A"}, {"Action": "down", "Firm": "B", "ToGrade": "Sell", "FromGrade": "Hold"},
            {"Action": "init", "Firm": "C", "FromGrade": ""}, {"Action": "reit", "Firm": "D"}, {"Action": "main", "Firm": "E"}), with_targets=True)
        assert [(r[1], r[2]) for r in rows] == [("A", "Upgrade"), ("B", "Downgrade"), ("C", "Initiated"), ("D", "Reiterated")]

    def test_row_columns_and_targets(self):
        [row] = analyst.yahoo_rows(frame({}), with_targets=True)
        assert row == (TODAY, "Big Bank", "Upgrade", "Hold", "Buy", 150.0, 170.0)

    def test_non_positive_targets_become_none(self):
        [row] = analyst.yahoo_rows(frame({"currentPriceTarget": 0.0, "priorPriceTarget": -1.0}), with_targets=True)
        assert row[5] is None and row[6] is None

    def test_missing_targets_become_none(self):
        [row] = analyst.yahoo_rows(frame({"currentPriceTarget": None, "priorPriceTarget": float("nan")}), with_targets=True)
        assert row[5] is None and row[6] is None

    def test_no_targets_when_not_requested(self):
        [row] = analyst.yahoo_rows(frame({}), with_targets=False)
        assert row[5] is None and row[6] is None

    def test_blank_grades_become_none_and_firm_less_rows_are_dropped(self):
        rows = analyst.yahoo_rows(frame({"FromGrade": "  "}, {"Firm": " "}), with_targets=True)
        assert len(rows) == 1 and rows[0][3] is None

    @pytest.mark.parametrize("value", [None, pd.DataFrame()])
    def test_empty_answer_gives_no_rows(self, value):
        assert analyst.yahoo_rows(value, with_targets=True) == []


class TestPreferredSource:

    def test_current_finviz_page_for_a_us_ticker_wins_without_a_yahoo_call(self):
        seed_page(US)
        with finviz_on(), patch(YAHOO_FETCH) as yahoo:
            assert analyst.preferred_source(US) == "finviz"
            found = analyst.recent_actions(US, "2000-01-01")
        assert found == ("finviz", [])
        yahoo.assert_not_called()

    def test_stale_page_uses_yahoo(self):
        seed_page(US, days_ago=400)
        with finviz_on():
            assert analyst.preferred_source(US) == "yahoo"

    def test_finviz_off_uses_yahoo(self):
        seed_page(US)
        with finviz_on(False):
            assert analyst.preferred_source(US) == "yahoo"

    def test_uk_ticker_uses_yahoo_even_with_a_finviz_page(self):
        seed_page(UK)
        with finviz_on():
            assert analyst.preferred_source(UK) == "yahoo"

    def test_us_ticker_without_a_page_uses_yahoo(self):
        with finviz_on():
            assert analyst.preferred_source(US) == "yahoo"


class TestRefreshYahoo:

    def test_rows_are_stored_with_source_yahoo_and_new_ones_counted(self):
        with patch(YAHOO_FETCH, return_value=frame({}, {"Firm": "Other", "Action": "down"})):
            assert analyst.refresh_yahoo(US) == 2
            assert analyst.refresh_yahoo(US) == 0
        stored = stores.analyst_actions(US, "yahoo")
        assert {r["firm"] for r in stored} == {"Big Bank", "Other"}
        assert stores.analyst_actions(US, "finviz") == []
        assert next(r for r in stored if r["firm"] == "Big Bank")["pt_to"] == 170.0

    def test_uk_targets_are_not_stored(self):
        with patch(YAHOO_FETCH, return_value=frame({})):
            assert analyst.refresh_yahoo(UK) == 1
        [row] = stores.analyst_actions(UK, "yahoo")
        assert row["pt_from"] is None and row["pt_to"] is None

    def test_empty_answer_is_zero_new_rows(self):
        with patch(YAHOO_FETCH, return_value=pd.DataFrame()):
            assert analyst.refresh_yahoo(US) == 0

    def test_failed_call_returns_none_and_stores_nothing(self):
        with patch(YAHOO_FETCH, return_value=None):
            assert analyst.refresh_yahoo(US) is None
        assert stores.analyst_actions(US, "yahoo") == []

    def test_recent_actions_of_the_yahoo_path_fetches_first_and_filters_by_date(self):
        old = (NOW - timedelta(days=30)).date().isoformat()
        with finviz_on(False), patch(YAHOO_FETCH, return_value=frame({}, {"Firm": "Old", "date": old})):
            source, rows = analyst.recent_actions(US, (NOW - timedelta(days=7)).date().isoformat())
        assert source == "yahoo" and [r["firm"] for r in rows] == ["Big Bank"]

    def test_recent_actions_is_none_when_yahoo_failed(self):
        with finviz_on(False), patch(YAHOO_FETCH, return_value=None):
            assert analyst.recent_actions(US, "2000-01-01") is None


class TestShownActions:

    def test_one_source_only_the_preferred_one(self):
        seed_page(US)
        seed(US, "finviz", firm="Finviz Bank")
        seed(US, "yahoo", firm="Yahoo Bank")
        with finviz_on(), patch(YAHOO_FETCH) as yahoo:
            source, rows = analyst.shown_actions(US, 20)
        assert source == "finviz" and [r["firm"] for r in rows] == ["Finviz Bank"]
        yahoo.assert_not_called()

    def test_yahoo_preferred_shows_only_yahoo(self):
        seed(US, "finviz", firm="Finviz Bank")
        seed(US, "yahoo", firm="Yahoo Bank")
        with finviz_on(False):
            source, rows = analyst.shown_actions(US, 20)
        assert source == "yahoo" and [r["firm"] for r in rows] == ["Yahoo Bank"]

    def test_falls_back_to_the_other_source_when_the_preferred_one_has_no_rows(self):
        seed(US, "finviz", firm="Finviz Bank")
        with finviz_on(False):
            assert analyst.shown_actions(US, 20)[0] == "finviz"
        seed_page(US)
        seed(UK, "yahoo", firm="Yahoo Bank")
        with finviz_on():
            assert analyst.shown_actions(UK, 20)[0] == "yahoo"

    def test_preferred_finviz_without_rows_falls_back_to_yahoo(self):
        seed_page(US)
        seed(US, "yahoo", firm="Yahoo Bank")
        with finviz_on():
            source, rows = analyst.shown_actions(US, 20)
        assert source == "yahoo" and len(rows) == 1

    def test_nothing_stored(self):
        with finviz_on(False):
            assert analyst.shown_actions(US, 20) == (None, [])

    def test_limit_keeps_the_newest(self):
        for day, firm in ((3, "Old"), (1, "New")):
            seed(US, "yahoo", firm=firm, date=(NOW - timedelta(days=day)).date().isoformat())
        with finviz_on(False):
            assert [r["firm"] for r in analyst.shown_actions(US, 1)[1]] == ["New"]


class TestTexts:

    @pytest.mark.parametrize("action, expected", [
        ({"rating_from": "Hold", "rating_to": "Buy"}, "Hold → Buy"),
        ({"rating_from": None, "rating_to": "Buy"}, "Buy"),
        ({"rating_from": "Buy", "rating_to": "Buy"}, "Buy"),
        ({"rating_from": "Hold", "rating_to": None}, "Hold"),
        ({"rating_from": None, "rating_to": None}, "—"),
    ])
    def test_rating_text(self, action, expected):
        assert analyst.rating_text(action) == expected

    @pytest.mark.parametrize("action, currency, expected", [
        ({"pt_from": 150.0, "pt_to": 170.0}, "USD", "$150.00 → $170.00"),
        ({"pt_from": None, "pt_to": 170.0}, "USD", "$170.00"),
        ({"pt_from": 170.0, "pt_to": 170.0}, "USD", "$170.00"),
        ({"pt_from": 150.0, "pt_to": None}, "USD", "$150.00"),
        ({"pt_from": None, "pt_to": None}, "USD", "—"),
        ({"pt_from": None, "pt_to": 170.0}, None, "$170.00"),
    ])
    def test_target_text(self, action, currency, expected):
        assert analyst.target_text(action, currency) == expected

    def test_source_label(self):
        assert analyst.source_label("yahoo") == "Yahoo Finance"
        assert analyst.source_label("finviz")
