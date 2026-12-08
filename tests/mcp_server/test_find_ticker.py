"""find_ticker: dashboard data first, Yahoo Finance search only without a strong local match, deduplication, filtering, field shapes and clipping."""
from unittest.mock import patch

import pytest

from constants import MCP_DISCOVERY_NAME_MAX_CHARS, MCP_FIND_TICKER_MAX_RESULTS
from db.database import get_connection

from .helpers import call, tool_data, tool_units

pytestmark = [pytest.mark.usefixtures("offline_yahoo"), pytest.mark.restore_tables("stock_signals")]

LOCAL, UNRELATED = "ZZFNDA", "ZZFNDU"


@pytest.fixture
def local_rows():
    conn = get_connection()
    try:
        for ticker, name in ((LOCAL, "ZZFound Alpha Corp"), (UNRELATED, "Unrelated Holdings")):
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, overall_signal) "
                "VALUES (?, datetime('now'), ?, 'USD', 'EQUITY', 'HOLD')",
                (ticker, name),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def yahoo():
    with patch("mcp_server.tools.find_ticker.yahoo_engine") as engine:
        engine.search_ticker.return_value = []
        yield engine


def found(client, query):
    return tool_data(call(client, "find_ticker", {"query": query}))


def hit(ticker, name="Some Company", quote_type="EQUITY", exchange="NasdaqGS"):
    return {"ticker": ticker, "company_name": name, "quote_type": quote_type, "exchange": exchange}


class TestLocalOnly:
    @pytest.mark.parametrize("query", [LOCAL, LOCAL.lower(), f"  {LOCAL}  ", "ZZFound Alpha", "zzfound"])
    def test_a_ticker_or_name_prefix_match_never_asks_yahoo(self, mcp_client, local_rows, yahoo, query):
        data = found(mcp_client, query)["data"]
        assert [m["ticker"] for m in data["matches"]] == [LOCAL]
        yahoo.search_ticker.assert_not_called()

    def test_a_dashboard_match_has_scope_data_and_no_exchange(self, mcp_client, local_rows, yahoo):
        (match,) = found(mcp_client, LOCAL)["data"]["matches"]
        assert match == {"ticker": LOCAL, "name": "ZZFound Alpha Corp", "quote_type": None, "exchange": None, "scope": "Universe", "has_data": True, "source": "dashboard"}

    def test_the_base_ticker_before_the_exchange_suffix_counts_as_equal(self, mcp_client, local_rows, yahoo):
        with patch("mcp_server.tools.find_ticker.search_local_tickers_all", return_value=[{"ticker": "ZZFNDB.L", "company_name": "Other", "quote_type": None, "scope": "Universe"}]):
            assert [m["ticker"] for m in found(mcp_client, "ZZFNDB")["data"]["matches"]] == ["ZZFNDB.L"]
        yahoo.search_ticker.assert_not_called()


class TestYahooFallback:
    def test_a_weak_local_match_adds_the_yahoo_results_after_it(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit("ZZFNDY", "Alpha Corp Group", "EQUITY", "NasdaqGS")]
        data = found(mcp_client, "Alpha Corp")["data"]
        assert [(m["ticker"], m["source"]) for m in data["matches"]] == [(LOCAL, "dashboard"), ("ZZFNDY", "yahoo")]
        yahoo.search_ticker.assert_called_once_with("Alpha Corp", MCP_FIND_TICKER_MAX_RESULTS)

    def test_a_failed_yahoo_search_leaves_only_the_dashboard_matches(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = None
        data = found(mcp_client, "Alpha Corp")["data"]
        assert [(m["ticker"], m["source"]) for m in data["matches"]] == [(LOCAL, "dashboard")]

    def test_an_untracked_yahoo_result_has_no_scope_no_data_and_an_exchange(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit("ZZFNDY", "Alpha Corp Group", "EQUITY", "NasdaqGS")]
        match = found(mcp_client, "Alpha Corp")["data"]["matches"][1]
        assert match == {"ticker": "ZZFNDY", "name": "Alpha Corp Group", "quote_type": "EQUITY", "exchange": "NasdaqGS", "scope": None, "has_data": False, "source": "yahoo"}

    def test_a_yahoo_result_the_dashboard_tracks_carries_its_scope_and_has_data(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit(UNRELATED, "Alpha Corp Rebrand")]
        match = found(mcp_client, "Alpha Corp")["data"]["matches"][1]
        assert (match["ticker"], match["scope"], match["has_data"], match["source"]) == (UNRELATED, "Universe", True, "yahoo")

    def test_results_already_found_locally_are_dropped(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit(LOCAL.lower()), hit(LOCAL), hit("ZZFNDY")]
        assert [m["ticker"] for m in found(mcp_client, "Alpha Corp")["data"]["matches"]] == [LOCAL, "ZZFNDY"]

    def test_invalid_and_ignored_tickers_are_dropped(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit("A;B"), hit("bad ticker"), hit("UK10YG"), hit("ZZFNDI"), hit("ZZFNDY")]
        with patch("mcp_server.tools.find_ticker.ignored_tickers_set", return_value={"ZZFNDI"}):
            data = found(mcp_client, "Nothing Local")["data"]
        assert [m["ticker"] for m in data["matches"]] == ["ZZFNDY"]

    def test_names_and_exchanges_are_one_line_and_clipped(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit("ZZFNDY", "Long\nName " + "x" * 300, exchange="E" * 300)]
        match = found(mcp_client, "Nothing Local")["data"]["matches"][0]
        assert len(match["name"]) == MCP_DISCOVERY_NAME_MAX_CHARS and match["name"].startswith("Long Name ") and match["name"].endswith("…")
        assert len(match["exchange"]) == MCP_DISCOVERY_NAME_MAX_CHARS

    def test_the_list_is_capped(self, mcp_client, local_rows, yahoo):
        yahoo.search_ticker.return_value = [hit(f"ZZFNX{i}") for i in range(MCP_FIND_TICKER_MAX_RESULTS + 5)]
        assert len(found(mcp_client, "Nothing Local")["data"]["matches"]) == MCP_FIND_TICKER_MAX_RESULTS


class TestTotalAndTruncated:
    def test_a_short_list_is_complete(self, mcp_client, local_rows, yahoo):
        data = found(mcp_client, LOCAL)["data"]
        assert (data["total"], data["truncated"]) == (1, False)

    def test_local_matches_beyond_the_cap_are_counted_and_flagged(self, mcp_client, yahoo):
        conn = get_connection()
        try:
            for i in range(MCP_FIND_TICKER_MAX_RESULTS + 3):
                conn.execute(
                    "INSERT OR REPLACE INTO stock_signals (ticker, last_updated, company_name, currency, quote_type, overall_signal) "
                    "VALUES (?, datetime('now'), ?, 'USD', 'EQUITY', 'HOLD')",
                    (f"ZZFNB{i:02d}", f"ZZFnBank Number {i}"),
                )
            conn.commit()
        finally:
            conn.close()
        data = found(mcp_client, "ZZFnBank")["data"]
        assert len(data["matches"]) == MCP_FIND_TICKER_MAX_RESULTS
        assert (data["total"], data["truncated"]) == (MCP_FIND_TICKER_MAX_RESULTS + 3, True)

    def test_yahoo_results_beyond_the_cap_count_in_total(self, mcp_client, yahoo):
        yahoo.search_ticker.return_value = [hit(f"ZZFNX{i}") for i in range(MCP_FIND_TICKER_MAX_RESULTS + 2)]
        data = found(mcp_client, "Nothing Local")["data"]
        assert (data["total"], data["truncated"]) == (MCP_FIND_TICKER_MAX_RESULTS + 2, True)

    def test_a_yahoo_hit_matching_a_local_row_past_the_cap_counts_once(self, mcp_client, yahoo):
        local = [{"ticker": f"ZZFNL{i:02d}", "company_name": "Other", "quote_type": None, "scope": "Universe"} for i in range(MCP_FIND_TICKER_MAX_RESULTS + 2)]
        yahoo.search_ticker.return_value = [hit(local[-1]["ticker"]), hit("ZZFNNEW")]
        with patch("mcp_server.tools.find_ticker.search_local_tickers_all", return_value=local):
            data = found(mcp_client, "Nothing Local")["data"]
        assert (data["total"], data["truncated"]) == (MCP_FIND_TICKER_MAX_RESULTS + 3, True)


class TestEmptyAndArguments:
    def test_nothing_found_is_an_empty_list_not_an_error(self, mcp_client, local_rows, yahoo):
        data = found(mcp_client, "Nothing Local")
        assert data["data"] == {"matches": [], "total": 0, "truncated": False} and data["missing"] == []

    def test_a_blank_query_finds_nothing_and_never_asks_yahoo(self, mcp_client, yahoo):
        assert found(mcp_client, "   ")["data"] == {"matches": [], "total": 0, "truncated": False}
        yahoo.search_ticker.assert_not_called()

    def test_an_empty_or_over_long_query_is_refused(self, mcp_client, yahoo):
        assert call(mcp_client, "find_ticker", {"query": ""}).json()["result"]["isError"] is True
        assert call(mcp_client, "find_ticker", {"query": "A" * 500}).json()["result"]["isError"] is True
        yahoo.search_ticker.assert_not_called()

    def test_the_envelope_documents_every_field(self, mcp_client, yahoo):
        units = tool_units(mcp_client, "find_ticker")
        assert {"matches", "scope", "has_data", "source", "exchange"} <= set(units)
