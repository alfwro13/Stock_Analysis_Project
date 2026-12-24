"""Insider Activity report: the finviz rows stored in insider_transactions, filtered by type, period and value, with Portfolio and Watchlist tickers marked and buying clusters flagged; the Markets card's largest buys."""
from datetime import datetime, timedelta, timezone

import pytest

from db.database import get_connection
from reports import insider_activity as report

pytestmark = pytest.mark.restore_tables("insider_transactions")


def day(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def add(ticker, days_ago, insider, txn="Buy", value=200_000.0, source="finviz", role="Director", url="https://www.sec.gov/f.xml"):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO insider_transactions (ticker, source, trade_date, insider, txn_type, shares, relationship, price, value, filing_url, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, 1000, ?, 10.0, ?, ?, '2026-01-01 00:00:00')",
            (ticker, source, day(days_ago), insider, txn, role, value, url),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM insider_transactions")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(report, "get_portfolio_tickers", lambda: ["HELD"])
    monkeypatch.setattr(report, "get_watchlist_only_tickers", lambda: ["WATCH"])
    monkeypatch.setattr(report, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": True}}})


class TestActivity:
    def test_rows_carry_the_report_columns_newest_first(self):
        add("AAA", 3, "Doe Jane", role="CFO")
        add("BBB", 1, "Roe Richard", txn="Sale", value=900_000.0)
        out = report.insider_activity(7)
        assert [r["ticker"] for r in out["data"]] == ["BBB", "AAA"]
        assert out["data"][1] == {
            "ticker": "AAA", "insider": "Doe Jane", "role": "CFO", "type": "Buy", "trade_date": day(3), "price": 10.0, "shares": 1000.0,
            "value": 200_000.0, "filing_url": "https://www.sec.gov/f.xml", "list_name": None, "cluster_insiders": None,
        }

    def test_only_finviz_rows_are_read(self):
        add("AAA", 1, "Doe Jane", source="yahoo")
        assert report.insider_activity(7)["data"] == []

    def test_the_period_filter_keeps_trades_inside_it(self):
        add("AAA", 2, "Doe Jane")
        add("BBB", 9, "Roe Richard")
        assert [r["ticker"] for r in report.insider_activity(7)["data"]] == ["AAA"]
        assert [r["ticker"] for r in report.insider_activity(14)["data"]] == ["AAA", "BBB"]

    def test_the_type_filter_and_the_stored_types(self):
        add("AAA", 1, "Doe Jane", txn="Buy")
        add("BBB", 1, "Roe Richard", txn="Sale")
        add("CCC", 1, "Poe Pat", txn="Option Exercise")
        out = report.insider_activity(7, txn_type="Sale")
        assert [r["ticker"] for r in out["data"]] == ["BBB"]
        assert out["types"] == ["Buy", "Option Exercise", "Sale"]

    def test_the_minimum_value_filter_drops_smaller_and_unvalued_trades(self):
        add("AAA", 1, "Doe Jane", value=50_000.0)
        add("BBB", 1, "Roe Richard", value=500_000.0)
        add("CCC", 1, "Poe Pat", value=None)
        assert [r["ticker"] for r in report.insider_activity(7, min_value=100_000)["data"]] == ["BBB"]
        assert len(report.insider_activity(7)["data"]) == 3

    def test_portfolio_and_watchlist_tickers_are_marked(self):
        add("HELD", 1, "Doe Jane")
        add("WATCH", 1, "Roe Richard")
        add("OTHER", 1, "Poe Pat")
        marks = {r["ticker"]: r["list_name"] for r in report.insider_activity(7)["data"]}
        assert marks == {"HELD": "Portfolio", "WATCH": "Watchlist", "OTHER": None}

    def test_an_unsafe_filing_link_is_dropped(self):
        add("AAA", 1, "Doe Jane", url="javascript:alert(1)")
        assert report.insider_activity(7)["data"][0]["filing_url"] is None

    def test_the_finviz_switch_is_reported(self, monkeypatch):
        monkeypatch.setattr(report, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False}}})
        out = report.insider_activity(7)
        assert out["finviz_enabled"] is False and out["data"] == []


class TestClusters:
    def test_two_insiders_buying_the_same_ticker_within_a_week_are_a_cluster(self):
        add("AAA", 1, "Doe Jane")
        add("AAA", 5, "Roe Richard")
        add("BBB", 1, "Poe Pat")
        sizes = {(r["ticker"], r["insider"]): r["cluster_insiders"] for r in report.insider_activity(7)["data"]}
        assert sizes == {("AAA", "Doe Jane"): 2, ("AAA", "Roe Richard"): 2, ("BBB", "Poe Pat"): None}

    def test_buys_more_than_a_week_apart_are_no_cluster(self):
        add("AAA", 1, "Doe Jane")
        add("AAA", 12, "Roe Richard")
        assert [r["cluster_insiders"] for r in report.insider_activity(30)["data"]] == [None, None]

    def test_one_insider_buying_twice_is_no_cluster(self):
        add("AAA", 1, "Doe Jane")
        add("AAA", 2, "Doe Jane", value=300_000.0)
        assert [r["cluster_insiders"] for r in report.insider_activity(7)["data"]] == [None, None]

    def test_sales_never_make_a_cluster(self):
        add("AAA", 1, "Doe Jane", txn="Sale")
        add("AAA", 2, "Roe Richard", txn="Sale")
        assert [r["cluster_insiders"] for r in report.insider_activity(7)["data"]] == [None, None]

    def test_a_buy_just_before_the_period_still_clusters_with_one_inside_it(self):
        add("AAA", 9, "Roe Richard")
        add("AAA", 5, "Doe Jane")
        out = report.insider_activity(7)["data"]
        assert [(r["insider"], r["cluster_insiders"]) for r in out] == [("Doe Jane", 2)]

    def test_the_cluster_stays_flagged_when_the_value_filter_hides_a_partner(self):
        add("AAA", 1, "Doe Jane", value=500_000.0)
        add("AAA", 2, "Roe Richard", value=1_000.0)
        out = report.insider_activity(7, min_value=100_000)["data"]
        assert [(r["insider"], r["cluster_insiders"]) for r in out] == [("Doe Jane", 2)]


class TestWeekTopBuys:
    def test_the_largest_buys_of_the_week_first_and_limited(self):
        add("AAA", 1, "Doe Jane", value=100_000.0)
        add("BBB", 2, "Roe Richard", value=900_000.0)
        add("CCC", 3, "Poe Pat", value=500_000.0)
        add("DDD", 1, "Lee Sam", txn="Sale", value=9_000_000.0)
        add("EEE", 10, "Kay Kim", value=8_000_000.0)
        out = report.week_top_buys(7, 2)
        assert [r["ticker"] for r in out["data"]] == ["BBB", "CCC"]
        assert set(out["data"][0]) == {"ticker", "role", "insider", "value", "trade_date", "list_name"}


class TestRoutes:
    def test_the_data_endpoint_filters_by_query(self, client):
        add("AAA", 1, "Doe Jane", value=500_000.0)
        add("BBB", 1, "Roe Richard", txn="Sale", value=500_000.0)
        add("CCC", 20, "Poe Pat")
        body = client.get("/api/reports/insider-activity?days=7&min_value=100000&txn_type=Buy").json()
        assert body["status"] == "success" and [r["ticker"] for r in body["data"]] == ["AAA"]
        assert body["types"] == ["Buy", "Sale"]

    def test_the_data_endpoint_defaults_to_a_week(self, client):
        add("AAA", 3, "Doe Jane")
        add("BBB", 20, "Roe Richard")
        assert [r["ticker"] for r in client.get("/api/reports/insider-activity").json()["data"]] == ["AAA"]

    @pytest.mark.parametrize("query", ["days=0", "days=366", "min_value=-1", "min_value=nan", "txn_type=%3Cb%3E"])
    def test_the_data_endpoint_rejects_bad_parameters(self, client, query):
        assert client.get("/api/reports/insider-activity?" + query).status_code == 422

    def test_the_markets_endpoint_lists_the_week_top_buys(self, client):
        add("AAA", 1, "Doe Jane", value=700_000.0)
        body = client.get("/api/markets/insider-buying").json()
        assert body["status"] == "success" and [r["ticker"] for r in body["data"]["data"]] == ["AAA"]

    def test_the_page_and_its_links_render(self, client):
        page = client.get("/insider-activity")
        assert page.status_code == 200 and "insider_activity.js" in page.text and 'id="iaTable"' in page.text
        assert 'href="/insider-activity"' in client.get("/reports").text
        markets = client.get("/markets").text
        assert 'id="insider-buying"' in markets and "insider_buying.js" in markets
        assert 'href="/insider-activity"' in markets


class TestBuyingByTicker:
    def test_one_row_per_ticker_largest_total_first_with_its_biggest_buy(self):
        add("AAA", 3, "Doe Jane", value=100_000.0, role="CFO")
        add("AAA", 1, "Roe Richard", value=300_000.0, role="CEO")
        add("BBB", 2, "Poe Pat", value=250_000.0)
        add("BBB", 2, "Poe Pat", txn="Sale", value=9_000_000.0)
        data = report.buying_by_ticker(7)["data"]
        assert [(r["ticker"], r["buyers"], r["trades"], r["value_usd"]) for r in data] == [("AAA", 2, 2, 400_000.0), ("BBB", 1, 1, 250_000.0)]
        assert (data[0]["largest_role"], data[0]["newest_trade"], data[0]["cluster_insiders"]) == ("CEO", day(1), 2)
        assert data[1]["cluster_insiders"] is None
