"""Navbar Search helpers: search_local_tickers ranking and matching, local_ticker_scopes."""

from unittest.mock import patch

import pytest

from db import database as _db
from db import helpers as db_helpers

pytestmark = [
    pytest.mark.db,
    pytest.mark.restore_tables("market_universe", "stock_signals", "asset_profiles", "company_name_overrides"),
]


def _universe(ticker, name=None):
    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO market_universe (ticker, company_name) VALUES (?, ?)", (ticker, name))
        conn.commit()
    finally:
        conn.close()


def _signals(ticker, name=None):
    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, company_name) VALUES (?, ?)", (ticker, name))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def held_watched():
    state = {"held": set(), "watched": set(), "ignored": []}
    with patch("db.helpers._held_and_watched_tickers", side_effect=lambda: (state["held"], state["watched"])), \
         patch("db.helpers.load_config", side_effect=lambda: {"IGNORED_TICKERS": state["ignored"]}):
        yield state


def _tickers(query, limit=20):
    return [r["ticker"] for r in db_helpers.search_local_tickers(query, limit)]


def test_exact_ticker_ranks_before_scope_and_prefix_matches(held_watched):
    _universe("ZQXA", "Zqx Alpha")
    _universe("ZQX", "Zqx Exact")
    _universe("ZQXB", "Zqx Beta")
    held_watched["held"] = {"ZQXB"}
    held_watched["watched"] = {"ZQXA"}
    assert _tickers("zqx") == ["ZQX", "ZQXB", "ZQXA"]


def test_scope_order_portfolio_watchlist_universe(held_watched):
    for t in ("ZQXU", "ZQXW", "ZQXP"):
        _universe(t, "Zqx Co")
    held_watched["held"] = {"ZQXP"}
    held_watched["watched"] = {"ZQXW"}
    result = db_helpers.search_local_tickers("ZQX", 10)
    assert [(r["ticker"], r["scope"]) for r in result] == [
        ("ZQXP", "Portfolio"), ("ZQXW", "Watchlist"), ("ZQXU", "Universe"),
    ]
    assert set(result[0]) == {"ticker", "company_name", "quote_type", "scope"}


def test_held_substring_hit_ranks_below_universe_prefix_hits(held_watched):
    """Query 'Zqapple': held 'Pine Zqapple' only contains it, so every universe ticker/name prefix hit
    comes first; among prefix hits the held name-prefix hit still leads the universe ticker-prefix hit."""
    _universe("ZQPF", "Pine Zqapple Financial")
    _universe("ZQPW", "Maui Zqapple Land")
    _universe("ZQAPPLEX", "Other Co")
    _universe("ZQAA", "Zqapple Inc")
    _universe("ZQAH", "Zqapple Hospitality")
    held_watched["held"] = {"ZQPF", "ZQAH"}
    held_watched["watched"] = {"ZQPW"}
    assert _tickers("zqapple") == ["ZQAH", "ZQAPPLEX", "ZQAA", "ZQPF", "ZQPW"]


def test_name_matches_only_at_a_word_start(held_watched):
    """'Pinezqapple' contains the query mid-word and is left out, even when held; a word start after a
    space or punctuation matches, and a ticker containing the query anywhere still matches."""
    _universe("ZQM1", "Pinezqapple Co")
    _universe("ZQM2", "IncomeShares Zqapple ETP")
    _universe("ZQM3", "Maui (Zqapple) Land")
    _universe("XZQAPPLE", "Unrelated Co")
    held_watched["held"] = {"ZQM1"}
    assert _tickers("zqapple") == ["XZQAPPLE", "ZQM2", "ZQM3"]


def test_base_ticker_matches_suffixed_listing_first(held_watched):
    _universe("ZQV.L", "Zqv London")
    _universe("ZQVA", "Zqv Alpha")
    held_watched["held"] = {"ZQVA"}
    assert _tickers("ZQV") == ["ZQV.L", "ZQVA"]


def test_company_name_only_match(held_watched):
    _universe("ZQN1", "Quuxcorp Holdings")
    assert _tickers("quuxcorp") == ["ZQN1"]


def test_name_resolution_prefers_override_then_profile_and_skips_ticker_names(held_watched):
    _universe("ZQR1", "ZQR1")
    _signals("ZQR1", "Signals Name Zqr")
    _universe("ZQR2", "Universe Name Zqr")
    conn = _db.get_connection()
    try:
        conn.execute("INSERT INTO company_name_overrides (ticker, display_name) VALUES ('ZQR2', 'Override Zqr')")
        conn.execute("INSERT INTO asset_profiles (ticker, company_name, quote_type) VALUES ('ZQR2', 'Profile Zqr', 'EQUITY')")
        conn.commit()
    finally:
        conn.close()
    by_ticker = {r["ticker"]: r for r in db_helpers.search_local_tickers("ZQR", 10)}
    assert by_ticker["ZQR1"]["company_name"] == "Signals Name Zqr"
    assert by_ticker["ZQR2"]["company_name"] == "Override Zqr"
    assert by_ticker["ZQR2"]["quote_type"] == "EQUITY"


def test_held_ticker_without_universe_or_signals_row_is_found(held_watched):
    held_watched["held"] = {"ZQHELD"}
    result = db_helpers.search_local_tickers("ZQHELD", 5)
    assert [(r["ticker"], r["scope"]) for r in result] == [("ZQHELD", "Portfolio")]


@pytest.mark.parametrize("query", ["%", "_", "ZQL%", "ZQ_L", "\\"])
def test_like_wildcards_in_query_are_literal(held_watched, query):
    _universe("ZQLA", "Zql Alpha")
    _universe("ZQLB", "Zql Beta")
    assert _tickers(query) == []


def test_blank_query_returns_nothing(held_watched):
    _universe("ZQLA", "Zql Alpha")
    assert db_helpers.search_local_tickers("   ", 5) == []


def test_ignored_tickers_are_excluded(held_watched):
    _universe("ZQI1", "Zqi One")
    _universe("ZQI2", "Zqi Two")
    held_watched["ignored"] = ["ZQI1"]
    assert _tickers("ZQI") == ["ZQI2"]


def test_limit_is_respected(held_watched):
    for i in range(5):
        _universe(f"ZQM{i}", "Zqm Co")
    assert _tickers("ZQM", limit=3) == ["ZQM0", "ZQM1", "ZQM2"]


def test_local_ticker_scopes_covers_tracked_tickers_only(held_watched):
    _universe("ZQS_U", "Universe Co")
    _signals("ZQS_S", "Signals Co")
    held_watched["held"] = {"ZQS_H"}
    held_watched["watched"] = {"ZQS_W"}
    scopes = db_helpers.local_ticker_scopes(["zqs_u", "ZQS_S", "ZQS_H", "ZQS_W", "ZQS_NONE"])
    assert scopes == {
        "ZQS_U": "Universe", "ZQS_S": "Universe", "ZQS_H": "Portfolio", "ZQS_W": "Watchlist",
    }
    assert db_helpers.local_ticker_scopes([]) == {}


def test_local_ticker_scopes_held_beats_universe(held_watched):
    _universe("ZQS_X", "X Co")
    held_watched["held"] = {"ZQS_X"}
    assert db_helpers.local_ticker_scopes(["ZQS_X"]) == {"ZQS_X": "Portfolio"}


def test_all_returns_every_match_and_the_limited_search_its_head(held_watched):
    for i in range(5):
        _universe(f"ZQT{i}", "Zqt Co")
    every = [r["ticker"] for r in db_helpers.search_local_tickers_all("ZQT")]
    assert every == ["ZQT0", "ZQT1", "ZQT2", "ZQT3", "ZQT4"]
    assert [r["ticker"] for r in db_helpers.search_local_tickers("ZQT", 3)] == every[:3]
    assert db_helpers.search_local_tickers_all("   ") == []
