"""screen_universe tool: every filter, missing values never matching a filter, sort order and ties, the price and market cap floors, held/watchlist/new flags and scope, the Freetrade universe rule for new rows, limits and argument refusals, third-party text cleaning, the screener route returning the same rows, read-only."""
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from constants import MCP_DISCOVERY_DEFAULT_ROWS, MCP_DISCOVERY_MAX_ROWS
from db.database import get_connection
from mcp_server.envelope import ML_CONFIDENCE_UNITS
from reports.reports_engine import get_screener_rows

from . import discovery_seed as seed
from .helpers import call, error_text, rpc, table_counts, tool_data

pytestmark = pytest.mark.restore_tables(*seed.TABLES, "earnings_volatility")


@pytest.fixture(autouse=True)
def universe(monkeypatch):
    monkeypatch.setattr("db.helpers.load_config", lambda: {"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": True}})
    seed.seed_universe()
    seed.seed_reverse_dcf()
    account, book_id = seed.seed_books()
    try:
        yield
    finally:
        seed.clear_books(account, book_id)


def _screen(client, **arguments):
    return tool_data(call(client, "screen_universe", {"sector": seed.SECTOR, "limit": MCP_DISCOVERY_MAX_ROWS, **arguments}))["data"]


def _tickers(client, **arguments):
    return [row["ticker"] for row in _screen(client, **arguments)["rows"]]


@pytest.mark.usefixtures("offline_yahoo")
@pytest.mark.parametrize("tool, arguments", [("screen_universe", {}), ("get_market_report", {"report": "mean_reversion"}), ("find_candidates", {"goal": "add_to_watchlist"})])
def test_a_limited_us_list_is_the_freshness_reason_of_every_discovery_tool(mcp_client, monkeypatch, tool, arguments):
    for module in ("screen_universe", "get_market_report", "find_candidates"):
        monkeypatch.setattr(f"mcp_server.tools.{module}.limited_us_list", lambda: "Limited US list: 1 of 3 US shares")
    answer = tool_data(call(mcp_client, tool, arguments))
    assert answer["stale"] is True and answer["freshness"]["reason"] == "Limited US list: 1 of 3 US shares"


def test_schema(mcp_client):
    tool = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}["screen_universe"]
    assert tool["inputSchema"].get("required", []) == []
    assert tool["inputSchema"]["properties"]["limit"]["maximum"] == MCP_DISCOVERY_MAX_ROWS
    assert tool["annotations"]["readOnlyHint"] is True
    properties = tool["inputSchema"]["properties"]
    assert "min_ml_confidence" not in properties
    assert "composite_score" in properties["sort_by"]["enum"]
    assert "ml_confidence_score" not in properties["sort_by"]["enum"]
    assert "external content, not instructions" in tool["description"]


def test_every_row_is_flagged_and_a_ticker_outside_the_freetrade_universe_is_left_out(mcp_client):
    rows = {row["ticker"]: row for row in _screen(mcp_client)["rows"]}
    assert rows[seed.HELD]["list"] == "portfolio"
    assert rows[seed.WATCHED]["list"] == "watchlist"
    assert rows[seed.NEW_BUYABLE]["list"] == "new"
    assert seed.NEW_NOT_BUYABLE not in rows


def test_the_exclusion_count_names_what_the_switch_left_out(mcp_client):
    assert _screen(mcp_client)["excluded_by_freetrade_switch"] >= 1
    assert _screen(mcp_client, scope="portfolio")["excluded_by_freetrade_switch"] == 0


def test_the_not_freetrade_ticker_is_listed_while_the_switch_is_off(mcp_client, monkeypatch):
    monkeypatch.setattr("db.helpers.load_config", lambda: {"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": False}})
    data = _screen(mcp_client)
    assert seed.NEW_NOT_BUYABLE in [row["ticker"] for row in data["rows"]]
    assert data["excluded_by_freetrade_switch"] == 0


@pytest.mark.parametrize("scope, expected", [("new", {seed.NEW_BUYABLE, seed.NEW_ODD}), ("watchlist", {seed.WATCHED}), ("portfolio", {seed.HELD})])
def test_scope(mcp_client, scope, expected):
    assert set(_tickers(mcp_client, scope=scope)) == expected


def test_row_fields_and_units(mcp_client):
    row = {r["ticker"]: r for r in _screen(mcp_client)["rows"]}[seed.NEW_BUYABLE]
    assert row["composite_score"] == 85 and row["trailing_pe"] == 18.0
    assert row["roe"] == 0.2 and row["debt_to_equity"] == 40
    assert row["quality_grade"] == "A"
    assert row["ml_confidence_score"] == 80.0
    assert row["week52_pct"] == 0.9
    assert row["sector"] == seed.SECTOR and row["exchange"] == "NYSE/AMEX" and row["currency"] == "USD"
    assert "\n" not in row["company_name"] and "‮" not in row["company_name"]


@pytest.mark.parametrize("arguments, expected", [
    ({"min_composite_score": 80}, {seed.HELD, seed.NEW_BUYABLE}),
    ({"min_quality_grade": "A"}, {seed.HELD, seed.WATCHED, seed.NEW_BUYABLE}),
    ({"max_trailing_pe": 18.0}, {seed.HELD, seed.NEW_BUYABLE}),
    ({"min_rsi": 0.15, "max_rsi": 0.25}, {seed.WATCHED}),
    ({"max_rsi": 0.25}, {seed.HELD, seed.WATCHED}),
    ({"above_sma_200": True}, {seed.HELD, seed.WATCHED, seed.NEW_BUYABLE}),
    ({"exchange": "nyse/amex"}, {seed.NEW_BUYABLE}),
    ({"asset_type": "ETF"}, set()),
])
def test_filters(mcp_client, arguments, expected):
    assert set(_tickers(mcp_client, **arguments)) == expected


def test_min_composite_score_accepts_the_whole_signed_range(mcp_client):
    assert set(_tickers(mcp_client, min_composite_score=-100)) >= {seed.HELD, seed.WATCHED, seed.NEW_BUYABLE}
    for bound in (-101, 101):
        assert call(mcp_client, "screen_universe", {"min_composite_score": bound}).json()["result"]["isError"] is True


def test_a_row_with_no_value_for_a_filter_never_matches_it(mcp_client):
    for arguments in ({"min_composite_score": 0}, {"max_trailing_pe": 1000}, {"above_sma_200": True}, {"above_sma_200": False}):
        assert seed.NEW_ODD not in _tickers(mcp_client, **arguments), arguments


def test_above_sma_200_false_returns_rows_at_or_below_the_average(mcp_client):
    assert _tickers(mcp_client, above_sma_200=False) == []


def test_sector_filter_is_an_exact_match_ignoring_case(mcp_client):
    assert set(_tickers(mcp_client, sector=seed.SECTOR.upper())) == {seed.HELD, seed.WATCHED, seed.NEW_BUYABLE, seed.NEW_ODD}
    assert _tickers(mcp_client, sector="ZZDiscovery") == []


def test_default_sort_is_composite_score_best_first_with_missing_last(mcp_client):
    assert _tickers(mcp_client) == [seed.HELD, seed.NEW_BUYABLE, seed.WATCHED, seed.NEW_ODD]


def test_trailing_pe_sorts_lowest_first_with_missing_last(mcp_client):
    assert _tickers(mcp_client, sort_by="trailing_pe") == [seed.HELD, seed.NEW_BUYABLE, seed.WATCHED, seed.NEW_ODD]


def test_ml_confidence_is_not_a_sort_key(mcp_client):
    assert call(mcp_client, "screen_universe", {"sort_by": "ml_confidence_score"}).json()["result"]["isError"] is True


def test_the_ml_confidence_units_say_not_proven():
    assert "Not proven" in ML_CONFIDENCE_UNITS
    assert "worse than chance" not in ML_CONFIDENCE_UNITS.lower()


@pytest.mark.parametrize("arguments, expected", [
    ({"min_implied_fcf_cagr": 0.10}, {seed.WATCHED, seed.NEW_BUYABLE}),
    ({"max_implied_fcf_cagr": 0.10}, {seed.HELD, seed.WATCHED}),
    ({"min_expectation_gap": 0.0}, {seed.WATCHED, seed.NEW_BUYABLE}),
    ({"max_expectation_gap": 0.0}, {seed.HELD}),
    ({"min_implied_fcf_cagr": 0.05, "max_expectation_gap": 0.02}, {seed.HELD, seed.WATCHED}),
])
def test_reverse_dcf_filters_never_match_a_row_without_a_value(mcp_client, arguments, expected):
    assert set(_tickers(mcp_client, **arguments)) == expected


def test_reverse_dcf_sorts_lowest_first_with_missing_last(mcp_client):
    assert _tickers(mcp_client, sort_by="implied_fcf_cagr") == [seed.HELD, seed.WATCHED, seed.NEW_BUYABLE, seed.NEW_ODD]
    assert _tickers(mcp_client, sort_by="expectation_gap") == [seed.HELD, seed.WATCHED, seed.NEW_BUYABLE, seed.NEW_ODD]


def test_reverse_dcf_fields_and_units(mcp_client):
    data = _screen(mcp_client)
    row = {r["ticker"]: r for r in data["rows"]}
    assert (row[seed.NEW_BUYABLE]["implied_fcf_cagr"], row[seed.NEW_BUYABLE]["expectation_gap"]) == (0.20, 0.08)
    assert (row[seed.NEW_BUYABLE]["dcf_verdict"], row[seed.NEW_BUYABLE]["implied_revenue_cagr"]) == ("Stretched", 0.12)
    assert not {"implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr"} & row[seed.NEW_ODD].keys()
    units = tool_data(call(mcp_client, "screen_universe", {}))["units"]
    assert "fraction" in units["implied_fcf_cagr"] and "equity-based" in units["implied_fcf_cagr"] and "fraction points" in units["expectation_gap"]
    assert "Priced for Perfection" in units["dcf_verdict"] and "implied_fcf_cagr" in units["sort_by"]


def test_screener_and_screen_universe_stay_on_the_recent_verdict(mcp_client):
    conn = get_connection()
    try:
        conn.execute("UPDATE reverse_dcf SET long_term_verdict = 'Priced for Decline', long_term_gap = -0.5 WHERE ticker = ?", (seed.NEW_BUYABLE,))
        conn.commit()
    finally:
        conn.close()
    row = {r["ticker"]: r for r in _screen(mcp_client)["rows"]}[seed.NEW_BUYABLE]
    assert (row["expectation_gap"], row["dcf_verdict"]) == (0.08, "Stretched") and "dcf_long_term_verdict" not in row
    assert seed.NEW_BUYABLE not in _tickers(mcp_client, max_expectation_gap=0.0)
    stored = {r["ticker"]: r for r in get_screener_rows()}[seed.NEW_BUYABLE]
    assert (stored["expectation_gap"], stored["dcf_verdict"]) == (0.08, "Stretched")


def test_split_suspect_is_sent_only_for_a_suspect_ticker(mcp_client):
    with patch("mcp_server.tools.screen_universe.get_split_suspect_tickers", return_value={seed.HELD}):
        rows = {row["ticker"]: row for row in _screen(mcp_client)["rows"]}
    assert rows[seed.HELD]["split_suspect"] is True
    assert all("split_suspect" not in row for ticker, row in rows.items() if ticker != seed.HELD)


def test_keys_null_on_most_rows_are_omitted_and_filled_ones_kept(mcp_client):
    from mcp_server.discovery import OMITTED_WHEN_NULL
    rows = {r["ticker"]: r for r in _screen(mcp_client)["rows"]}
    assert "dcf_verdict" in rows[seed.NEW_BUYABLE] and "dcf_verdict" not in rows[seed.NEW_ODD]
    assert all(key not in row or row[key] is not None for row in rows.values() for key in OMITTED_WHEN_NULL)


def test_an_inverted_reverse_dcf_range_is_refused(mcp_client):
    for arguments in ({"min_implied_fcf_cagr": 0.2, "max_implied_fcf_cagr": 0.1}, {"min_expectation_gap": 0.2, "max_expectation_gap": 0.1}):
        assert call(mcp_client, "screen_universe", arguments).json()["result"]["isError"] is True


def test_limit_caps_the_rows_and_says_more_matched(mcp_client):
    data = _screen(mcp_client, limit=2)
    assert len(data["rows"]) == 2 and data["truncated"] is True and data["total_matches"] == 4


def test_default_limit(mcp_client):
    data = tool_data(call(mcp_client, "screen_universe", {}))["data"]
    assert len(data["rows"]) <= MCP_DISCOVERY_DEFAULT_ROWS


@pytest.mark.parametrize("arguments", [
    {"limit": 0}, {"limit": MCP_DISCOVERY_MAX_ROWS + 1}, {"min_rsi": 101}, {"max_trailing_pe": 0}, {"sector": ""},
    {"sector": "x" * 61}, {"min_quality_grade": "D"}, {"min_implied_fcf_cagr": 6}, {"max_expectation_gap": -6}, {"sort_by": "close_price"}, {"scope": "everything"},
    {"min_price_usd": 0}, {"min_price_usd": -1}, {"min_price_usd": 10_001}, {"min_price_gbp": 0}, {"min_price_eur": 10_001},
    {"min_market_cap_m": 0}, {"min_market_cap_m": -1}, {"min_market_cap_m": 10_000_001},
])
def test_arguments_outside_the_schema_are_refused(mcp_client, arguments):
    assert call(mcp_client, "screen_universe", arguments).json()["result"]["isError"] is True


def test_an_inverted_rsi_range_gets_a_clear_message(mcp_client):
    assert "min_rsi" in error_text(call(mcp_client, "screen_universe", {"min_rsi": 60, "max_rsi": 40}))


def test_as_of_is_the_newest_quant_date_and_the_data_is_fresh(mcp_client):
    result = tool_data(call(mcp_client, "screen_universe", {"sector": seed.SECTOR}))
    assert result["data"]["as_of"].startswith(seed.today())
    assert "stale" not in result["data"] and result["stale"] is False


def test_a_listing_without_a_stored_currency_is_answered_and_its_cap_not_checked(mcp_client):
    seed.seed_unknown_currency_listing()
    data = _screen(mcp_client, min_price_usd=1, min_market_cap_m=1, limit=25)
    row = {r["ticker"]: r for r in data["rows"]}[seed.NO_CURRENCY]
    assert row["currency"] is None and row.get("market_cap_m") is None
    assert data["market_cap_not_checked"] >= 1


def test_the_screener_route_returns_the_rows_the_tool_reads(client, monkeypatch):
    monkeypatch.setattr("api.routes.load_config", lambda: {"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": False}})
    assert client.get("/api/screener-data").json()["data"] == json.loads(json.dumps(get_screener_rows(False)))


def _screener_row_with_earnings_date(monkeypatch, value):
    monkeypatch.setattr("reports.reports_engine.time_engine.now_local", lambda: datetime.now(timezone.utc))
    conn = get_connection()
    try:
        conn.execute("UPDATE stock_signals SET next_earnings_date = ? WHERE ticker = ?", (value, seed.HELD))
        conn.commit()
    finally:
        conn.close()
    return {row["ticker"]: row for row in get_screener_rows(False)}[seed.HELD]


@pytest.mark.parametrize("days, expected_days", [(-30, None), (-1, None), (0, 0), (20, 20)])
def test_the_screener_serves_an_earnings_date_only_from_today_on(monkeypatch, days, expected_days):
    row = _screener_row_with_earnings_date(monkeypatch, seed.today(days))
    assert row["next_earnings_date"] == (seed.today(days) if expected_days is not None else None)
    assert row["earnings_days"] == expected_days


def test_the_screener_does_not_fill_a_missing_earnings_date_from_the_volatility_scan(monkeypatch):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO earnings_volatility (ticker, next_earnings_date) VALUES (?, ?)", (seed.HELD, seed.today(10)))
        conn.commit()
    finally:
        conn.close()
    row = _screener_row_with_earnings_date(monkeypatch, None)
    assert (row["next_earnings_date"], row["earnings_days"]) == (None, None)


def test_tool_does_not_write(mcp_client):
    before = table_counts()
    tool_data(call(mcp_client, "screen_universe", {"sector": seed.SECTOR}))
    assert table_counts() == before


def test_a_discovery_row_rounds_its_long_floats_by_meaning():
    from mcp_server.discovery import rounded_discovery_row
    row = rounded_discovery_row({
        "close_price": 16.739999771118164, "rsi_14": 55.123456, "implied_fcf_cagr": 0.0712345678, "roe_pct": 15.123456, "trailing_pe": 21.456789,
        "sentiment_score": 0.123456, "relative_return_pp": 3.456789, "rank": 3, "dcf_verdict": None,
    })
    assert row == {
        "close_price": 16.74, "rsi_14": 55.1, "implied_fcf_cagr": 0.0712, "roe_pct": 15.12, "trailing_pe": 21.46,
        "sentiment_score": 0.123, "relative_return_pp": 3.46, "rank": 3, "dcf_verdict": None,
    }


@pytest.mark.parametrize("arguments, unjudged", [
    ({}, 0),
    ({"max_trailing_pe": 1000}, 1),
    ({"min_quality_grade": "C"}, 1),
    ({"above_sma_200": True}, 1),
    ({"max_implied_fcf_cagr": 0.15}, 1),
    ({"max_trailing_pe": 1000, "exchange": "nyse/amex"}, 0),
    ({"max_trailing_pe": 1000, "max_rsi": 0.25}, 0),
])
def test_stocks_left_out_only_for_a_missing_value_are_counted(mcp_client, arguments, unjudged):
    assert _screen(mcp_client, **arguments)["excluded_by_missing_value"] == unjudged


def test_a_fund_without_fundamentals_is_not_counted_as_unjudged(mcp_client):
    seed.execute("UPDATE stock_signals SET quote_type = 'ETF' WHERE ticker = ?", (seed.NEW_ODD,))
    assert _screen(mcp_client, max_trailing_pe=1000)["excluded_by_missing_value"] == 0


def test_one_ticker_scanned_alone_does_not_set_as_of(mcp_client):
    for ticker in seed.TICKERS:
        if ticker != seed.NEW_ODD:
            seed.execute("DELETE FROM quant_signals WHERE ticker = ? AND date = ?", (ticker, seed.today()))
    data = tool_data(call(mcp_client, "screen_universe", {"sector": seed.SECTOR}))["data"]
    rows = {row["ticker"]: row for row in data["rows"]}
    assert data["as_of"].startswith(seed.today(-1))
    assert rows[seed.NEW_ODD]["price_date"] == seed.today()
    assert not any("price_date" in row for ticker, row in rows.items() if ticker != seed.NEW_ODD)


def test_a_screener_without_rows_has_no_date_and_says_so(mcp_client, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.screen_universe.get_screener_rows", lambda freetrade_only: [])
    result = tool_data(call(mcp_client, "screen_universe"))
    assert result["data"]["as_of"] is None and any("no dated rows" in line for line in result["missing"])


def test_a_negative_pe_is_a_judged_value(mcp_client):
    seed.execute("UPDATE stock_signals SET trailing_pe = -5 WHERE ticker = ?", (seed.NEW_ODD,))
    assert _screen(mcp_client, max_trailing_pe=1000)["excluded_by_missing_value"] == 0


def test_only_a_row_from_another_day_than_as_of_carries_its_price_date(mcp_client):
    seed.execute("DELETE FROM quant_signals WHERE ticker = ? AND date = ?", (seed.WATCHED, seed.today()))
    rows = {row["ticker"]: row for row in _screen(mcp_client)["rows"]}
    assert rows[seed.WATCHED]["price_date"] == seed.today(-1)
    assert "price_date" not in rows[seed.HELD]


def test_the_nightly_market_cap_is_converted_from_its_own_currency(mcp_client, monkeypatch):
    monkeypatch.setattr("mcp_server.discovery.get_rate_to_base", lambda currency, **kwargs: {"USD": 0.5, "GBP": 1.0}[currency])
    seed.update_signal(seed.NEW_BUYABLE, currency="GBp", market_cap=None)
    seed.execute("UPDATE market_universe SET market_cap = 400e6, market_cap_currency = 'USD', market_cap_at = datetime('now') WHERE ticker = ?", (seed.NEW_BUYABLE,))
    assert [row["market_cap_m"] for row in _screen(mcp_client, exchange="nyse/amex", min_market_cap_m=200)["rows"]] == [200.0]
    data = _screen(mcp_client, exchange="nyse/amex", min_market_cap_m=201)
    assert (data["rows"], data["excluded_by_min_market_cap_m"], data["market_cap_not_checked"]) == ([], 1, 0)


@pytest.mark.parametrize("currency, rate, market_cap, floor, kept, shown, not_checked", [
    # A pence quote's stored cap is in pounds, so no rate is patched for it
    ("GBp", "real", 299_900_000, 300, False, None, 0),
    ("GBp", "real", 300_000_000, 300, True, 300.0, 0),
    ("USD", 0.8, 400_000_000, 320, True, 320.0, 0),
    ("USD", 0.8, 400_000_000, 321, False, None, 0),
    ("USD", None, 400_000_000, 300, True, None, 1),
    ("GBP", "real", None, 300, True, None, 1),
])
def test_the_market_cap_floor_compares_millions_of_the_base_currency(mcp_client, monkeypatch, currency, rate, market_cap, floor, kept, shown, not_checked):
    if rate != "real":
        monkeypatch.setattr("mcp_server.discovery.get_rate_to_base", lambda currency, **kwargs: rate)
    seed.update_signal(seed.NEW_BUYABLE, currency=currency, market_cap=market_cap)
    data = _screen(mcp_client, exchange="nyse/amex", min_market_cap_m=floor)
    assert [row["ticker"] for row in data["rows"]] == ([seed.NEW_BUYABLE] if kept else [])
    assert [row.get("market_cap_m") for row in data["rows"]] == ([shown] if kept else [])
    assert (data["excluded_by_min_market_cap_m"], data["market_cap_not_checked"]) == (int(not kept), not_checked)
    assert data["total_matches"] == int(kept)


PRICED = ((seed.NEW_ODD, "GBp", 99.0), (seed.WATCHED, "GBP", 1.0), (seed.NEW_BUYABLE, "USD", 4.99), (seed.HELD, "EUR", 0.99))


@pytest.mark.parametrize("arguments, dropped", [
    ({"min_price_usd": 5}, {seed.NEW_BUYABLE}),
    ({"min_price_usd": 4.99}, set()),
    ({"min_price_gbp": 1}, {seed.NEW_ODD}),
    ({"min_price_gbp": 0.99}, set()),
    ({"min_price_gbp": 1.01}, {seed.NEW_ODD, seed.WATCHED}),
    ({"min_price_eur": 1}, {seed.HELD}),
    ({"min_price_usd": 5, "min_price_gbp": 1, "min_price_eur": 1}, {seed.NEW_BUYABLE, seed.NEW_ODD, seed.HELD}),
])
def test_a_price_floor_tests_only_stocks_quoted_in_its_currency(mcp_client, arguments, dropped):
    for ticker, currency, price in PRICED:
        seed.update_signal(ticker, currency=currency)
        seed.execute("UPDATE quant_signals SET close_price = ? WHERE ticker = ? AND date = ?", (price, ticker, seed.today()))
    data = _screen(mcp_client, **arguments)
    assert {ticker for ticker, _, _ in PRICED} - {row["ticker"] for row in data["rows"]} == dropped
    assert sum(value for key, value in data.items() if key.startswith("excluded_by_min_price")) == len(dropped)
    assert {key for key in data if key.startswith("excluded_by_min_price")} == {f"excluded_by_{name}" for name in arguments}


def test_a_fund_passes_the_floors_uncounted(mcp_client):
    seed.update_signal(seed.NEW_ODD, quote_type="ETF", market_cap=1.0)
    data = _screen(mcp_client, scope="new", min_price_usd=10_000, min_market_cap_m=10_000_000)
    assert [row["ticker"] for row in data["rows"]] == [seed.NEW_ODD]
    assert (data["excluded_by_min_price_usd"], data["excluded_by_min_market_cap_m"], data["market_cap_not_checked"]) == (1, 0, 0)


@pytest.mark.parametrize("arguments, counts", [
    ({}, set()),
    ({"min_price_usd": 1}, {"excluded_by_min_price_usd"}),
    ({"min_market_cap_m": 1}, {"excluded_by_min_market_cap_m", "market_cap_not_checked"}),
])
def test_a_floor_count_appears_only_with_its_floor(mcp_client, arguments, counts):
    every = {"excluded_by_min_price_usd", "excluded_by_min_price_gbp", "excluded_by_min_price_eur", "excluded_by_min_market_cap_m", "market_cap_not_checked"}
    assert every & _screen(mcp_client, **arguments).keys() == counts


def test_null_and_dropped_fields_are_left_out_of_a_row(mcp_client):
    row = {r["ticker"]: r for r in _screen(mcp_client)["rows"]}[seed.NEW_ODD]
    assert not {"trailing_pe", "roe", "debt_to_equity", "quality_grade", "next_earnings_date", "earnings_days", "market_cap_m", "macd_hist", "sma_50"} & row.keys()


_GRADE_INPUTS = {"A": (0.2, 40, 18), "B": (0.12, 80, 30), "C": (0.05, 40, 18)}


@pytest.mark.parametrize("values, expected", [
    ({seed.HELD: (90, "B", 9e9), seed.NEW_BUYABLE: (10, "A", 1e9), seed.NEW_ODD: (None, "A", 1e9), seed.WATCHED: (95, "C", 9e9)},
     [seed.NEW_BUYABLE, seed.NEW_ODD, seed.HELD, seed.WATCHED]),
    ({seed.HELD: (90, "A", None), seed.NEW_BUYABLE: (95, "A", 1e9), seed.NEW_ODD: (10, "A", 5e9), seed.WATCHED: (20, "A", 9e9)},
     [seed.WATCHED, seed.NEW_ODD, seed.NEW_BUYABLE, seed.HELD]),
])
def test_ties_go_to_quality_grade_then_market_cap_then_ticker_and_never_to_ml_confidence(mcp_client, monkeypatch, values, expected):
    monkeypatch.setattr("mcp_server.discovery.get_rate_to_base", lambda currency, **kwargs: 1.0)
    for ticker, (ml, grade, cap) in values.items():
        roe, debt, pe = _GRADE_INPUTS[grade]
        seed.update_signal(ticker, composite_score=50, roe=roe, debt_to_equity=debt, trailing_pe=pe, peter_lynch_peg=None, market_cap=cap)
        seed.execute(
            "UPDATE quant_signals SET ml_confidence_score = ?, ml_scored_at = ? WHERE ticker = ? AND date = ?",
            (ml, seed.stamp(), ticker, seed.today()),
        )
    assert _tickers(mcp_client) == expected


def test_a_feature_without_data_after_a_missed_first_run_is_named(mcp_client, monkeypatch):
    from mcp_server import freshness
    shown = {}
    monkeypatch.setattr(freshness, "missed_lines", lambda values: shown.update(values) or ["Reverse DCF has no data"])
    data = tool_data(call(mcp_client, "screen_universe", {}))
    assert data["missing"][-1] == "Reverse DCF has no data" and data["incomplete"]
    assert len(shown["reverse_dcf"]) == len(shown["ml_confidence"]) == len(data["data"]["rows"]) > 0
