"""get_changes tool: window bounds, each part against seeded start and latest rows, short histories named in missing, null never zero, read-only."""
import math
import typing
from datetime import timedelta
from unittest.mock import patch

import pandas as pd
import pytest

from constants import HEAT_INDEX_METHOD_VERSION, MCP_CHANGES_ALERT_MAX_ROWS, MCP_CHANGES_ALERT_TEXT_MAX_CHARS, MCP_CHANGES_ALERT_ROW_TYPES, MCP_CHANGES_LOG_MAX_ROWS, MCP_CHANGES_MAX_DAYS, MCP_CHANGES_NEWS_TICKERS, MCP_CHANGES_TOP_MOVERS
from db.change_history import record_change
from db.database import add_transaction, create_account, get_connection, upsert_value_snapshot
from db.helpers import parse_utc_epoch
from mcp_server.tools.get_changes import _PARTS, SectionName
from time_engine import home_exchange_local_date

from .helpers import call, emptied_tables, rpc, table_counts, tool_data

pytestmark = pytest.mark.restore_tables(
    "score_history", "buy_recommendation_history", "portfolio_heat_index", "portfolio_heat_index_history", "market_regimes", "price_hmm_states",
    "market_stress_states", "fear_greed_history", "watchlist_target_changes", "account_value_history", "news_articles", "quant_signals",
    "system_notifications", "stock_signals", "accounts", "account_transactions", "data_migrations", "scheduler_run_history",
)
TODAY = home_exchange_local_date()
_TABLES = (
    "score_history", "buy_recommendation_history", "portfolio_heat_index", "portfolio_heat_index_history", "market_regimes", "price_hmm_states",
    "market_stress_states", "fear_greed_history", "watchlist_target_changes", "account_value_history", "news_articles", "quant_signals",
    "system_notifications", "stock_signals",
)
TICKERS = ["ZZCHA", "ZZCHB", "ZZCHC", "ZZCHD"]


def day(offset):
    return (TODAY - timedelta(days=offset)).isoformat()


def stamp(offset_days, hours=12):
    return f"{day(offset_days)} {hours:02d}:00:00"


def sql(statement, params=()):
    conn = get_connection()
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def score(ticker, offset, value, signal):
    sql("INSERT INTO score_history (ticker, date, score, signal) VALUES (?, ?, ?, ?)", (ticker, day(offset), value, signal))


def buy_rec(ticker, offset, recommended, direction=None, rr=None):
    sql(
        "INSERT INTO buy_recommendation_history (ticker, snapshot_date, recommended, confluence_direction, rr_ratio, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
        (ticker, day(offset), 1 if recommended else 0, direction, rr, stamp(offset)),
    )


def heat_history(scope, offset, phi, tier="GREEN", var_tier="GREEN", method=HEAT_INDEX_METHOD_VERSION):
    sql(
        "INSERT INTO portfolio_heat_index_history (scope, snapshot_date, phi_score, tier, var_tier, correlation_tier, drawdown_tier, method_version, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, 'GREEN', 'GREEN', ?, ?)",
        (scope, day(offset), phi, tier, var_tier, method, stamp(offset)),
    )


def heat_now(scope, label, phi, tier, method=HEAT_INDEX_METHOD_VERSION):
    sql(
        "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_tier, correlation_tier, drawdown_tier, method_version, last_updated) "
        "VALUES (?, ?, ?, ?, 'GREEN', 'GREEN', 'GREEN', ?, ?)",
        (scope, label, phi, tier, method, stamp(0)),
    )


def vol(ticker, annual_vol):
    sql("INSERT OR REPLACE INTO quant_signals (ticker, date, hist_vol_20) VALUES (?, ?, ?)", (ticker, day(0), annual_vol))


def closes(*values, end_offset=0):
    """Daily closes on consecutive calendar days ending `end_offset` days ago."""
    index = pd.DatetimeIndex([pd.Timestamp(TODAY - timedelta(days=end_offset + len(values) - 1 - i)) for i in range(len(values))])
    return pd.Series(values, index=index, dtype=float)


@pytest.fixture
def book():
    with emptied_tables(*_TABLES):
        yield


@pytest.fixture(autouse=True)
def watched(monkeypatch):
    monkeypatch.setattr("mcp_server.tools.get_changes.get_portfolio_watchlist_tickers", lambda: list(TICKERS))
    monkeypatch.setattr("mcp_server.tools.get_changes.load_daily_close", lambda ticker, **kwargs: None)


def changes(client, **arguments):
    return tool_data(call(client, "get_changes", arguments))


def part(client, name, **arguments):
    return changes(client, **arguments)["data"][name]


class TestWindow:
    @pytest.mark.parametrize("days", [0, -1, MCP_CHANGES_MAX_DAYS + 1, 365])
    def test_days_outside_one_to_thirty_is_refused(self, mcp_client, book, days):
        assert call(mcp_client, "get_changes", {"days": days}).json()["result"]["isError"] is True

    def test_default_is_seven_days_and_the_cap_is_accepted(self, mcp_client, book):
        data = changes(mcp_client)["data"]
        assert (data["days"], data["since"], data["through"]) == (7, day(7), day(0))
        assert changes(mcp_client, days=MCP_CHANGES_MAX_DAYS)["data"]["since"] == day(MCP_CHANGES_MAX_DAYS)

    def test_listed_read_only_with_a_bounded_days_argument(self, mcp_client):
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        days = tools["get_changes"]["inputSchema"]["properties"]["days"]
        assert (days["minimum"], days["maximum"], days["default"]) == (1, MCP_CHANGES_MAX_DAYS, 7)
        assert tools["get_changes"]["annotations"]["readOnlyHint"] is True

    def test_units_explain_every_part_the_sigma_rule_and_null(self, mcp_client, book):
        units = changes(mcp_client)["units"]
        for key in ("days/since/through", "null", "alerts", "signal_flips", "buy_recommendation_flips", "big_moves", "heat_index", "regime", "watchlist_and_targets", "transactions", "account_values", "news", "note"):
            assert key in units
        assert "sigma" in units["big_moves"] and "never zero" in units["null"]

    def test_an_empty_book_reports_every_part_without_failing(self, mcp_client, book):
        answer = changes(mcp_client)
        assert answer["incomplete"] is True
        assert answer["data"]["alerts"]["total"] == 0 and answer["data"]["signal_flips"]["flips"] == []
        assert answer["data"]["heat_index"]["scopes"] == [] and answer["data"]["regime"]["market_regime"] is None


class TestSections:
    def test_only_the_parts_asked_for_are_read_and_explained(self, mcp_client, book):
        with patch.dict("mcp_server.tools.get_changes._PARTS", {"news": lambda window, missing: pytest.fail("news was read")}):
            answer = changes(mcp_client, sections=["big_moves", "alerts"])
        assert set(answer["data"]) == {"days", "since", "through", "alerts", "big_moves"}
        assert set(answer["units"]) == {"days/since/through", "null", "alerts", "big_moves", "note", "as_of"}
        assert not any("Heat Index" in line or "news" in line.lower() for line in answer["missing"])

    def test_a_part_reads_the_same_alone_and_in_the_full_answer(self, mcp_client, book):
        score("ZZCHA", 7, 10, "Hold")
        score("ZZCHA", 0, 60, "Buy")
        alone, full = (part(mcp_client, "signal_flips", **arguments) for arguments in ({"sections": ["signal_flips"]}, {}))
        assert alone["flips"] == full["flips"] and len(alone["flips"]) == 1

    def test_the_answers_date_and_verdict_come_from_the_parts_returned(self, mcp_client, book):
        score("ZZCHA", 25, 10, "Hold")
        score("ZZCHA", 20, 60, "Buy")
        heat_now("all", "All", 40, "GREEN")
        heat_history("all", 0, 40)
        assert changes(mcp_client, days=30, sections=["heat_index"])["as_of"].startswith(day(0))
        assert changes(mcp_client, days=30, sections=["signal_flips"])["as_of"].startswith(day(20))
        assert changes(mcp_client, sections=["transactions"])["as_of"] is None

    def test_an_unknown_or_empty_list_is_refused_naming_the_parts(self, mcp_client, book):
        for sections in ([], ["everything"]):
            result = call(mcp_client, "get_changes", {"sections": sections}).json()["result"]
            assert result["isError"] is True and "big_moves" in result["content"][0]["text"] and "everything" not in result["content"][0]["text"]

    def test_the_argument_lists_every_part(self):
        assert typing.get_args(SectionName) == tuple(_PARTS)


class TestAlerts:
    def test_counts_per_type_over_the_window_and_the_newest_rows(self, mcp_client, book):
        for offset, kind, text in ((1, "Crash", "ZZCHA fell"), (2, "Crash", "ZZCHB fell"), (3, "HoldingLimit", "ZZCHC reached"), (3, "Moonshot", "ZZCHD rose"), (20, "Crash", "too old")):
            sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, ?, ?, 'sent')", (stamp(offset), kind, text))
        sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, 'Info', 'a digest', 'sent')", (stamp(1),))
        alerts = part(mcp_client, "alerts")
        assert alerts["total"] == 4 and alerts["counts"] == {"Crash": 2, "HoldingLimit": 1, "Moonshot": 1}
        assert sorted(r["text"] for r in alerts["rows"]) == ["ZZCHA fell", "ZZCHB fell", "ZZCHC reached"] and alerts["truncated"] is False and "note" not in alerts
        assert {r["type"] for r in alerts["rows"]} <= set(MCP_CHANGES_ALERT_ROW_TYPES)
        assert set(alerts["rows"][0]) == {"id", "at", "type", "text"}

    def test_mcp_write_access_notices_are_left_out_of_rows_counts_and_total(self, mcp_client, book):
        for kind in ("Crash", "MCP Write Access", "MCP Write Access"):
            sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, ?, ?, 'sent')", (stamp(1), kind, f"{kind} text"))
        alerts = part(mcp_client, "alerts")
        assert alerts["total"] == 1 and alerts["counts"] == {"Crash": 1}
        assert [r["type"] for r in alerts["rows"]] == ["Crash"]

    def test_row_text_is_cut_to_the_get_changes_limit(self, mcp_client, book):
        sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, 'Crash', ?, 'sent')", (stamp(1), "word " * 200))
        assert len(part(mcp_client, "alerts")["rows"][0]["text"]) <= MCP_CHANGES_ALERT_TEXT_MAX_CHARS

    def test_rows_are_capped_and_truncated_while_counts_cover_everything(self, mcp_client, book):
        for index in range(MCP_CHANGES_ALERT_MAX_ROWS + 4):
            sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, 'Crash', ?, 'sent')", (stamp(1, hours=1 + index % 20), f"n{index}"))
        alerts = part(mcp_client, "alerts")
        assert len(alerts["rows"]) == MCP_CHANGES_ALERT_MAX_ROWS and alerts["truncated"] is True and alerts["counts"]["Crash"] == MCP_CHANGES_ALERT_MAX_ROWS + 4
        assert alerts["note"] == f"Showing {MCP_CHANGES_ALERT_MAX_ROWS} of {MCP_CHANGES_ALERT_MAX_ROWS + 4} alerts; call get_alerts for the rest"

    def test_count_only_types_do_not_use_up_the_row_cap_or_truncate(self, mcp_client, book):
        for index in range(MCP_CHANGES_ALERT_MAX_ROWS + 3):
            sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, 'Moonshot', ?, 'sent')", (stamp(1, hours=1 + index % 20), f"m{index}"))
        sql("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, 'DipRadar', 'ZZCHA bottom', 'sent')", (stamp(2),))
        alerts = part(mcp_client, "alerts")
        assert alerts["total"] == MCP_CHANGES_ALERT_MAX_ROWS + 4 and alerts["counts"]["Moonshot"] == MCP_CHANGES_ALERT_MAX_ROWS + 3
        assert [r["type"] for r in alerts["rows"]] == ["DipRadar"] and alerts["truncated"] is False and "note" not in alerts


class TestSignalFlips:
    def test_a_flip_is_listed_and_an_unchanged_signal_is_not(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 8, 60, "Buy")
        score("ZZCHB", 0, 64, "Buy")
        flips = part(mcp_client, "signal_flips")
        assert flips["flips"] == [{"ticker": "ZZCHA", "from_signal": "Hold", "to_signal": "Buy", "from_score": 40, "to_score": 71}]
        assert (flips["from_date"], flips["to_date"]) == (day(8), day(0))
        assert [m["ticker"] for m in flips["score_moves"]] == ["ZZCHB"] and flips["score_moves"][0]["to_score"] == 64
        assert "from_date" not in flips["score_moves"][0] and "note" not in flips

    def test_a_row_keeps_its_own_date_only_when_it_differs_from_the_section(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 3, 60, "Buy")
        score("ZZCHB", 1, 64, "Buy")
        flips = part(mcp_client, "signal_flips")
        assert (flips["from_date"], flips["to_date"]) == (day(8), day(0))
        move = flips["score_moves"][0]
        assert (move["ticker"], move["from_date"], move["to_date"]) == ("ZZCHB", day(3), day(1))
        assert "from_date" not in flips["flips"][0] and "to_date" not in flips["flips"][0]

    def test_score_moves_keep_the_five_largest_absolute_changes(self, mcp_client, book):
        tickers = [f"ZZCH{c}" for c in "ABCDEFG"]
        with patch("mcp_server.tools.get_changes.get_portfolio_watchlist_tickers", return_value=tickers):
            for index, ticker in enumerate(tickers):
                score(ticker, 8, 50, "Hold")
                score(ticker, 0, 50 + (index + 1) * (-1 if index % 2 else 1), "Hold")
            moves = part(mcp_client, "signal_flips")["score_moves"]
        assert len(moves) == MCP_CHANGES_TOP_MOVERS
        assert [abs(m["to_score"] - m["from_score"]) for m in moves] == [7, 6, 5, 4, 3]

    def test_a_history_shorter_than_the_window_names_where_it_starts(self, mcp_client, book):
        score("ZZCHA", 3, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        answer = changes(mcp_client)
        assert any(f"Signal history starts on {day(3)}, so its change covers 3 days" in line for line in answer["missing"])
        assert answer["data"]["signal_flips"]["from_date"] == day(3) and "from_date" not in answer["data"]["signal_flips"]["flips"][0]

    def test_a_history_that_starts_late_for_some_tickers_says_how_many(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 3, 40, "Hold")
        score("ZZCHB", 0, 45, "Hold")
        missing = changes(mcp_client)["missing"]
        assert any(f"Signal history starts on {day(3)} for 1 of 2 tickers, so their change covers 3 days" in line for line in missing)
        score("ZZCHC", 5, 40, "Hold")
        score("ZZCHC", 0, 45, "Hold")
        missing = changes(mcp_client)["missing"]
        assert any(f"Signal history starts between {day(5)} and {day(3)} for 2 of 3 tickers, so their change covers fewer than 7 days" in line for line in missing)

    def test_a_late_signal_history_of_a_recent_listing_is_expected_and_of_an_established_ticker_missing(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 3, 40, "Hold")
        score("ZZCHB", 0, 45, "Hold")
        late = f"Signal history starts on {day(3)} for 1 of 2 tickers, so their change covers 3 days"
        with patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHB"}):
            answer = changes(mcp_client)
        assert [line for line in answer["expected"] if "Signal history starts" in line] == [late.replace("2 tickers,", "2 tickers (recent listings),")]
        assert not any("Signal history starts" in line for line in answer["missing"])
        with patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHA"}):
            answer = changes(mcp_client)
        assert any(late in line for line in answer["missing"])
        assert not any("Signal history starts" in line for line in answer["expected"])

    def test_a_mixed_late_signal_history_gives_one_line_in_each_list(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 3, 40, "Hold")
        score("ZZCHB", 0, 45, "Hold")
        score("ZZCHC", 5, 40, "Hold")
        score("ZZCHC", 0, 45, "Hold")
        with patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHB"}):
            answer = changes(mcp_client)
        assert [line for line in answer["expected"] if "Signal history starts" in line] == [
            f"Signal history starts on {day(3)} for 1 of 3 tickers (recent listings), so their change covers 3 days"
        ]
        assert [line for line in answer["missing"] if "Signal history starts" in line] == [
            f"Signal history starts on {day(5)} for 1 of 3 tickers, so their change covers 5 days"
        ]

    @pytest.mark.parametrize("tracked_offset, first_offset, stamped, expected", [
        (3, 3, True, True), (3, 4, True, True), (3, 3, False, True), (7, 6, False, True), (9, 3, True, False), (6, 0, True, False), (0, 6, True, False),
    ], ids=["added", "session before the add", "first trade", "first day of the window", "followed before the window", "scored too late", "scored long before the add"])
    def test_a_late_history_of_a_ticker_added_in_the_window_is_expected(self, mcp_client, book, monkeypatch, tracked_offset, first_offset, stamped, expected):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", first_offset, 40, "Hold")
        if first_offset:
            score("ZZCHB", 0, 45, "Hold")
        since = stamp(tracked_offset) if stamped else day(tracked_offset)
        monkeypatch.setattr("mcp_server.tools.get_changes.get_tracked_since", lambda tickers: {t: since for t in tickers})
        answer = changes(mcp_client)
        line = f"Signal history starts on {day(first_offset)} for 1 of 2 tickers"
        assert [x for x in answer["expected"] if line in x] == ([f"{line} (added in this period), so their change covers {first_offset} days"] if expected else [])
        assert any(line in x for x in answer["missing"]) is not expected

    @pytest.mark.parametrize("tracked_offset, listed", [(1, "expected"), (20, "missing")])
    @pytest.mark.parametrize("scored", [True, False], ids=["one score", "no score"])
    def test_a_ticker_added_days_ago_with_one_score_or_none_is_expected(self, mcp_client, book, monkeypatch, scored, tracked_offset, listed):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        if scored:
            score("ZZCHB", 0, 45, "Hold")
        monkeypatch.setattr("mcp_server.tools.get_changes.get_portfolio_watchlist_tickers", lambda: ["ZZCHA", "ZZCHB"])
        monkeypatch.setattr("mcp_server.tools.get_changes.get_tracked_since", lambda tickers: {t: stamp(tracked_offset) for t in tickers})
        answer = changes(mcp_client)
        found = {part: [x for x in answer[part] if "Signal" in x and "ZZCHB" in x] for part in ("expected", "missing")}
        assert len(found.pop(listed)) == 1 and not any(found.values())

    def test_flips_are_capped_by_the_largest_score_change_with_totals_and_pairs(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_changes.MCP_CHANGES_FLIPS_MAX_ROWS", 2)
        for ticker, start, start_signal, end, end_signal in (
            ("ZZCHA", 40, "Hold", 45, "Buy"), ("ZZCHB", 40, "Hold", 70, "Buy"), ("ZZCHC", 60, "Buy", 50, "Hold"), ("ZZCHD", 30, "Hold", 35, "Sell"),
        ):
            score(ticker, 8, start, start_signal)
            score(ticker, 0, end, end_signal)
        flips = part(mcp_client, "signal_flips")
        assert flips["flips_total"] == 4 and flips["flips_truncated"] is True
        assert flips["note"] == "Showing 2 of 4 flips, the largest score changes; flip_pairs counts them all"
        assert [f["ticker"] for f in flips["flips"]] == ["ZZCHB", "ZZCHC"]
        assert flips["flip_pairs"] == {"Hold->Buy": 2, "Buy->Hold": 1, "Hold->Sell": 1}
        assert list(flips["flip_pairs"]) == ["Hold->Buy", "Buy->Hold", "Hold->Sell"]

    def test_flips_under_the_cap_are_not_truncated(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        flips = part(mcp_client, "signal_flips")
        assert (flips["flips_total"], flips["flips_truncated"], flips["flip_pairs"]) == (1, False, {"Hold->Buy": 1})

    def test_a_ticker_with_one_point_is_null_not_unchanged(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        score("ZZCHB", 0, 55, "Hold")
        answer = changes(mcp_client)
        assert answer["data"]["signal_flips"]["tickers_compared"] == 1
        assert any("single stored point for ZZCHB" in line for line in answer["missing"])
        assert any("No Signal history for" in line and "ZZCHC" in line and "only once it has 100 daily bars" in line for line in answer["missing"])

    def test_a_short_history_ticker_without_signal_history_is_expected_and_the_others_a_missing_line(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        with patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHC"}):
            answer = changes(mcp_client)
        expected = [line for line in answer["expected"] if "No Signal history for" in line]
        assert len(expected) == 1 and "ZZCHC" in expected[0] and expected[0].endswith("; these have fewer stored bars")
        assert not any("No Signal history for" in line and "ZZCHC" in line for line in answer["missing"])
        with patch("mcp_server.tools.get_changes.short_history_tickers", return_value=set()):
            answer = changes(mcp_client)
        assert any("No Signal history for" in line and "ZZCHC" in line for line in answer["missing"])
        assert not any("No Signal history for" in line for line in answer["expected"])


class TestBuyRecommendationFlips:
    def test_a_flip_carries_both_ends_and_a_confluence_change_is_listed(self, mcp_client, book):
        buy_rec("ZZCHA", 8, False, None, 1.2)
        buy_rec("ZZCHA", 0, True, "Bullish", 2.6)
        buy_rec("ZZCHB", 8, True, "Bullish", 2.0)
        buy_rec("ZZCHB", 0, True, None, 2.1)
        buy_rec("ZZCHC", 8, False, None, None)
        buy_rec("ZZCHC", 0, False, None, None)
        part_ = part(mcp_client, "buy_recommendation_flips")
        assert part_["flips"] == [{
            "ticker": "ZZCHA", "from_recommended": False, "to_recommended": True, "from_rr_ratio": 1.2, "to_rr_ratio": 2.6,
            "from_confluence_direction": None, "to_confluence_direction": "Bullish",
        }]
        assert [c["ticker"] for c in part_["confluence_changes"]] == ["ZZCHA", "ZZCHB"]
        assert part_["confluence_changes"][1] == {"ticker": "ZZCHB", "from_direction": "Bullish", "to_direction": None}
        assert (part_["from_date"], part_["to_date"]) == (day(8), day(0))

    def test_a_section_without_rows_carries_no_dates(self, mcp_client, book):
        buy_rec("ZZCHC", 8, False, None, None)
        buy_rec("ZZCHC", 0, False, None, None)
        part_ = part(mcp_client, "buy_recommendation_flips")
        assert part_["flips"] == [] and not {"from_date", "to_date"} & set(part_)

    def test_confluence_changes_are_capped_reversals_first_then_by_ticker_with_pairs(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_changes.MCP_CHANGES_FLIPS_MAX_ROWS", 2)
        for ticker, start, end in (("ZZCHA", None, "Bullish"), ("ZZCHB", "Bullish", None), ("ZZCHC", "Bearish", "Bullish"), ("ZZCHD", "Bullish", "Bearish")):
            buy_rec(ticker, 8, False, start)
            buy_rec(ticker, 0, False, end)
        part_ = part(mcp_client, "buy_recommendation_flips")
        assert part_["confluence_total"] == 4 and part_["confluence_truncated"] is True
        assert part_["note"] == "Showing 2 of 4 confluence changes, reversals first; confluence_pairs counts them all"
        assert [c["ticker"] for c in part_["confluence_changes"]] == ["ZZCHC", "ZZCHD"]
        assert part_["confluence_pairs"] == {"Bearish->Bullish": 1, "Bullish->Bearish": 1, "Bullish->none": 1, "none->Bullish": 1}

    def test_history_that_starts_late_says_so_and_empty_history_is_named(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_changes.pending", lambda key: None)  # after the first job run: no longer a pending feature
        answer = changes(mcp_client)
        assert any("Buy Recommendation history is empty" in line for line in answer["data"]["buy_recommendation_flips"]["notes"])
        assert not any("Buy Recommendation" in line for line in answer["missing"])
        buy_rec("ZZCHA", 2, False)
        buy_rec("ZZCHA", 0, True)
        answer = changes(mcp_client)
        assert any(f"Buy Recommendation history starts on {day(2)}, so its change covers 2 days" in line for line in answer["data"]["buy_recommendation_flips"]["notes"])
        assert not any("Buy Recommendation" in line for line in answer["missing"])
        assert answer["data"]["buy_recommendation_flips"]["flips"][0]["to_recommended"] is True


class TestBigMoves:
    def _series(self, mapping):
        return lambda ticker, **kwargs: mapping.get(ticker)

    def test_a_move_beyond_two_normal_moves_is_big_and_a_quiet_stock_is_only_a_top_mover(self, mcp_client, book):
        vol("ZZCHA", 0.20)
        vol("ZZCHB", 0.20)
        series = {"ZZCHA": closes(100.0, 105.0, 112.0, 118.0, 120.0, 121.0, 122.0, 125.0, 130.0), "ZZCHB": closes(100.0, 99.0, 100.5, 100.0, 101.0, 101.5, 101.0, 102.0, 101.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            moves = part(mcp_client, "big_moves", days=7)
        normal = 0.20 / math.sqrt(252) * math.sqrt(7) * 100
        big = moves["rows"]
        assert [r["ticker"] for r in big] == ["ZZCHA"]
        assert big[0]["move_pct"] == round((130 / 105 - 1) * 100, 2) and big[0]["normal_move_pct"] == round(normal, 2)
        assert big[0]["sigma"] == pytest.approx(big[0]["move_pct"] / normal, abs=0.01)
        assert (big[0]["from_close"], big[0]["to_close"]) == (105.0, 130.0) and not {"from_date", "to_date"} & set(big[0])
        assert [r["ticker"] for r in moves["top_movers"]] == ["ZZCHB"]
        assert abs(moves["top_movers"][0]["sigma"]) < 2 and moves["sigma_threshold"] == 2.0

    def test_top_movers_lists_only_the_largest_moves_among_tickers_not_in_rows(self, mcp_client, book):
        for ticker in TICKERS:
            vol(ticker, 0.20)
        series = {
            "ZZCHA": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 150.0),
            "ZZCHB": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 101.0),
            "ZZCHC": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 102.0),
            "ZZCHD": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 99.0),
        }
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            moves = part(mcp_client, "big_moves", days=7)
        assert [r["ticker"] for r in moves["rows"]] == ["ZZCHA"]
        assert [r["ticker"] for r in moves["top_movers"]] == ["ZZCHC", "ZZCHB", "ZZCHD"]

    def test_dates_most_rows_share_sit_on_the_section_and_a_different_one_on_its_row(self, mcp_client, book):
        for ticker in TICKERS[:3]:
            vol(ticker, 0.20)
        series = {"ZZCHA": closes(*[100.0] * 9), "ZZCHB": closes(*[100.0] * 9), "ZZCHC": closes(100.0, 110.0, 130.0, end_offset=1)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            moves = part(mcp_client, "big_moves", days=7)
        assert (moves["from_date"], moves["to_date"]) == (day(7), day(0))
        rows = {r["ticker"]: r for r in moves["rows"] + moves["top_movers"]}
        assert (rows["ZZCHC"]["from_date"], rows["ZZCHC"]["to_date"]) == (day(3), day(1))
        assert not {"from_date", "to_date"} & (set(rows["ZZCHA"]) | set(rows["ZZCHB"]))

    def test_a_ticker_without_volatility_has_null_sigma_never_big_and_is_named(self, mcp_client, book):
        series = {"ZZCHC": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 150.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            answer = changes(mcp_client)
        moves = answer["data"]["big_moves"]
        assert moves["rows"] == [] and moves["top_movers"][0]["ticker"] == "ZZCHC"
        assert moves["top_movers"][0]["normal_move_pct"] is None and moves["top_movers"][0]["sigma"] is None
        assert any("No hist_vol_20 for ZZCHC" in line and "only once it has 100 daily bars" in line for line in answer["missing"])

    def test_a_short_history_ticker_without_volatility_is_expected_and_the_others_a_missing_line(self, mcp_client, book):
        series = {"ZZCHC": closes(100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 150.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)), \
             patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHC"}):
            answer = changes(mcp_client)
        expected = [line for line in answer["expected"] if "No hist_vol_20 for" in line]
        assert len(expected) == 1 and "ZZCHC" in expected[0] and expected[0].endswith("; these have fewer stored bars")
        assert not any("No hist_vol_20 for" in line for line in answer["missing"])
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)), \
             patch("mcp_server.tools.get_changes.short_history_tickers", return_value=set()):
            answer = changes(mcp_client)
        assert any("No hist_vol_20 for ZZCHC" in line for line in answer["missing"])
        assert not any("No hist_vol_20 for" in line for line in answer["expected"])

    def test_a_short_price_history_starts_inside_the_window_and_is_named(self, mcp_client, book):
        vol("ZZCHA", 0.20)
        series = {"ZZCHA": closes(100.0, 110.0, 130.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            answer = changes(mcp_client, days=7)
        moves = answer["data"]["big_moves"]
        assert moves["from_date"] == day(2) and moves["rows"][0]["move_pct"] == 30.0
        assert any(f"Daily close history starts after {day(7)} for ZZCHA" in line for line in answer["missing"])

    def test_a_short_price_history_of_a_recent_listing_is_expected_and_of_an_established_ticker_missing(self, mcp_client, book):
        vol("ZZCHA", 0.20)
        vol("ZZCHB", 0.20)
        series = {"ZZCHA": closes(100.0, 110.0, 130.0), "ZZCHB": closes(100.0, 110.0, 130.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)), \
             patch("mcp_server.tools.get_changes.short_history_tickers", return_value={"ZZCHA"}):
            answer = changes(mcp_client, days=7)
        expected = [line for line in answer["expected"] if "Daily close history starts after" in line]
        assert len(expected) == 1 and "ZZCHA" in expected[0] and "ZZCHB" not in expected[0] and expected[0].endswith("; these are recent listings")
        missing = [line for line in answer["missing"] if "Daily close history starts after" in line]
        assert len(missing) == 1 and "ZZCHB" in missing[0] and "ZZCHA" not in missing[0] and "recent listings" not in missing[0]

    def test_tickers_without_two_closes_are_named_not_zero_moves(self, mcp_client, book):
        series = {"ZZCHA": closes(100.0)}
        with patch("mcp_server.tools.get_changes.load_daily_close", self._series(series)):
            answer = changes(mcp_client)
        assert answer["data"]["big_moves"]["top_movers"] == [] and any("No move for ZZCHA, ZZCHB, ZZCHC, ZZCHD" in line for line in answer["missing"])

    def test_synthetic_tickers_are_skipped(self, mcp_client, book):
        asked = []

        def loader(ticker, **kwargs):
            asked.append(ticker)
            return None

        with patch("mcp_server.tools.get_changes.get_portfolio_watchlist_tickers", return_value=["TBILL-5", "PENSION-2", "ZZCHA"]), patch("mcp_server.tools.get_changes.load_daily_close", loader):
            changes(mcp_client)
        assert asked == ["ZZCHA"]

    def test_loaders_never_fetch(self, mcp_client, book):
        flags = []

        def loader(ticker, **kwargs):
            flags.append(kwargs.get("read_only"))
            return None

        with patch("mcp_server.tools.get_changes.load_daily_close", loader):
            changes(mcp_client)
        assert flags and all(flags)


class TestHeatIndex:
    def test_start_and_latest_per_scope_with_component_tiers(self, mcp_client, book):
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_now("acct:1", "Main ISA", 30.0, "GREEN")
        heat_history("all", 8, 40.0, "YELLOW", "GREEN")
        heat_history("all", 0, 62.0, "YELLOW", "RED")
        heat_history("acct:1", 8, 31.0)
        heat_history("acct:1", 0, 30.0)
        scopes = {s["scope"]: s for s in part(mcp_client, "heat_index")["scopes"]}
        assert scopes["all"]["label"] == "All Accounts" and scopes["all"]["phi_change"] == 22.0
        assert scopes["all"]["start"] == {"phi_score": 40.0, "tier": "YELLOW", "var_tier": "GREEN", "correlation_tier": "GREEN", "drawdown_tier": "GREEN", "date": day(8)}
        assert scopes["all"]["latest"]["var_tier"] == "RED" and scopes["acct:1"]["phi_change"] == -1.0

    def test_empty_history_falls_back_to_the_current_value_with_a_null_change(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_changes.pending", lambda key: None)  # after the first job run: no longer a pending feature
        heat_now("all", "All Accounts", 55.0, "YELLOW")
        answer = changes(mcp_client)
        entry = answer["data"]["heat_index"]["scopes"][0]
        assert entry["start"] is None and entry["phi_change"] is None and entry["latest"]["phi_score"] == 55.0 and entry["latest"]["date"] == day(0)
        assert any("Heat Index history is empty for All Accounts" in line for line in answer["data"]["heat_index"]["notes"])
        assert not any("Heat Index history" in line for line in answer["missing"])

    def test_history_starting_inside_the_window_says_where_and_how_long(self, mcp_client, book):
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_history("all", 3, 50.0)
        heat_history("all", 0, 62.0)
        answer = changes(mcp_client)
        assert any(f"Heat Index history starts on {day(3)}, so its change covers 3 days" in line for line in answer["data"]["heat_index"]["notes"])
        assert not any("Heat Index history" in line for line in answer["missing"])
        assert answer["data"]["heat_index"]["scopes"][0]["start"]["date"] == day(3)

    def test_a_null_score_gives_a_null_change(self, mcp_client, book):
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_history("all", 8, None, None)
        heat_history("all", 0, 62.0, "YELLOW")
        answer = changes(mcp_client)
        assert answer["data"]["heat_index"]["scopes"][0]["phi_change"] is None
        assert any("unavailable at the start or now for All Accounts" in line for line in answer["missing"])

    @pytest.mark.parametrize("older", [None, HEAT_INDEX_METHOD_VERSION - 1])
    def test_history_of_an_older_method_is_never_compared(self, mcp_client, book, older):
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_history("all", 8, 90.0, "RED", method=older)
        heat_history("all", 3, 50.0)
        heat_history("all", 0, 62.0, "YELLOW")
        entry = part(mcp_client, "heat_index")["scopes"][0]
        assert (entry["start"]["date"], entry["start"]["phi_score"], entry["phi_change"]) == (day(3), 50.0, 12.0)

    def test_with_only_older_history_the_change_is_null(self, mcp_client, book):
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_now("acct:1", "Older only", 30.0, "GREEN", method=None)
        heat_history("all", 8, 90.0, "RED", method=None)
        scopes = part(mcp_client, "heat_index")["scopes"]
        assert [s["scope"] for s in scopes] == ["all"]
        assert scopes[0]["start"] is None and scopes[0]["phi_change"] is None and scopes[0]["latest"]["phi_score"] == 62.0


class TestRegime:
    def _seed(self):
        sql("INSERT INTO market_regimes (date, us_regime_label, uk_regime_label) VALUES (?, 'Normal', 'Normal')", (day(8),))
        sql("INSERT INTO market_regimes (date, us_regime_label, uk_regime_label) VALUES (?, 'Raised', 'Normal')", (day(0),))
        sql("INSERT INTO price_hmm_states (date, state, label, probability) VALUES (?, 0, 'Bull', 0.9)", (day(8),))
        sql("INSERT INTO price_hmm_states (date, state, label, probability) VALUES (?, 1, 'Chop', 0.7)", (day(0),))
        sql("INSERT INTO market_stress_states (date, score) VALUES (?, 0.30)", (day(8),))
        sql("INSERT INTO market_stress_states (date, score) VALUES (?, 0.55)", (day(0),))
        sql("INSERT INTO fear_greed_history (date, value, fetched_at) VALUES (?, 60.0, ?)", (day(8), stamp(8)))
        sql("INSERT INTO fear_greed_history (date, value, fetched_at) VALUES (?, 20.0, ?)", (day(0), stamp(0)))

    def test_every_series_reports_start_latest_and_dates(self, mcp_client, book):
        self._seed()
        regime = part(mcp_client, "regime")
        assert regime["market_regime"] == {"from": "Bull", "to": "Chop", "changed": True, "from_date": day(8), "to_date": day(0)}
        assert regime["market_volatility"]["us"]["changed"] is True and regime["market_volatility"]["us"]["to"] == "Raised"
        assert regime["market_volatility"]["uk"]["changed"] is False
        assert regime["market_stress"] == {"from": 0.3, "to": 0.55, "change": 0.25, "from_date": day(8), "to_date": day(0)}
        assert regime["fear_greed"]["change"] == -40.0 and (regime["fear_greed"]["from_label"], regime["fear_greed"]["to_label"]) == ("Greed", "Extreme Fear")

    def test_a_series_with_one_point_is_null_and_named(self, mcp_client, book):
        sql("INSERT INTO price_hmm_states (date, state, label, probability) VALUES (?, 1, 'Chop', 0.7)", (day(0),))
        answer = changes(mcp_client)
        assert answer["data"]["regime"]["market_regime"] is None
        assert any("Market Regime (HMM) has a single stored point" in line for line in answer["missing"])
        assert any("Fear & Greed history is empty" in line for line in answer["missing"])

    def test_a_late_series_names_its_start(self, mcp_client, book):
        sql("INSERT INTO fear_greed_history (date, value, fetched_at) VALUES (?, 50.0, ?)", (day(4), stamp(4)))
        sql("INSERT INTO fear_greed_history (date, value, fetched_at) VALUES (?, 70.0, ?)", (day(0), stamp(0)))
        answer = changes(mcp_client)
        assert answer["data"]["regime"]["fear_greed"]["from_date"] == day(4)
        assert any(f"Fear & Greed history starts on {day(4)}, so its change covers 4 days" in line for line in answer["missing"])


class TestWatchlistAndTargets:
    def _record(self, kind, ticker, source, account_id=None, old=(None, None), new=(None, None), reason=None, offset=1):
        conn = get_connection()
        try:
            record_change(conn.cursor(), kind, ticker, source, account_id=account_id, old=old, new=new, reason=reason)
            conn.execute("UPDATE watchlist_target_changes SET changed_at = ? WHERE id = (SELECT MAX(id) FROM watchlist_target_changes)", (stamp(offset),))
            conn.commit()
        finally:
            conn.close()

    def test_rows_since_the_window_start_newest_first_with_source_and_reason(self, mcp_client, book):
        account = create_account("ZZChTargetAcc", "GBP")
        try:
            self._record("watchlist_add", "ZZCHA", "mcp", offset=3)
            self._record("target_set", "ZZCHB", "dashboard", account, new=(10.0, 20.0), offset=2)
            self._record("target_clear", "ZZCHB", "automatic", account, old=(10.0, 20.0), reason="Position closed", offset=1)
            self._record("watchlist_remove", "ZZCHC", "dashboard", offset=30)
            rows = part(mcp_client, "watchlist_and_targets")["rows"]
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
            conn.commit()
            conn.close()
        assert [(r["kind"], r["ticker"], r["source"], r["account"]) for r in rows] == [
            ("target_clear", "ZZCHB", "automatic", "ZZChTargetAcc"), ("target_set", "ZZCHB", "dashboard", "ZZChTargetAcc"), ("watchlist_add", "ZZCHA", "mcp", "Watchlist"),
        ]
        assert rows[0]["reason"] == "Position closed" and (rows[0]["old_low"], rows[0]["old_high"]) == (10.0, 20.0)
        assert not {"new_low", "new_high"} & rows[0].keys()
        assert rows[1]["new_high"] == 20.0 and not {"reason", "old_low", "old_high"} & rows[1].keys()
        assert not {"old_low", "old_high", "new_low", "new_high", "reason"} & rows[2].keys()

    def test_a_log_that_starts_inside_the_window_says_so(self, mcp_client, book):
        self._record("watchlist_add", "ZZCHA", "dashboard", offset=3)
        expected = changes(mcp_client, days=7)["expected"]
        assert f"Watchlist and Position Target change log starts on {day(3)}, so changes before it are not listed" in expected

    def test_the_log_start_line_is_expected_not_missing(self, mcp_client, book):
        self._record("watchlist_add", "ZZCHA", "dashboard", offset=3)
        answer = changes(mcp_client, days=7)
        line = f"Watchlist and Position Target change log starts on {day(3)}, so changes before it are not listed"
        assert line in answer["expected"]
        assert not any("change log starts on" in entry for entry in answer["missing"])

    def test_a_log_row_older_than_the_window_start_adds_no_start_line(self, mcp_client, book):
        self._record("watchlist_add", "ZZCHA", "dashboard", offset=20)
        self._record("watchlist_add", "ZZCHB", "dashboard", offset=2)
        assert not any("change log starts on" in line for line in changes(mcp_client, days=7)["missing"])

    def test_rows_are_capped_and_truncated(self, mcp_client, book):
        for index in range(MCP_CHANGES_LOG_MAX_ROWS + 2):
            self._record("watchlist_add", f"ZZCH{index}", "dashboard")
        part_ = part(mcp_client, "watchlist_and_targets")
        assert len(part_["rows"]) == MCP_CHANGES_LOG_MAX_ROWS and part_["truncated"] is True
        assert part_["note"] == f"Showing the newest {MCP_CHANGES_LOG_MAX_ROWS} changes; older ones in the window are not listed"


class TestTransactions:
    def test_only_the_window_and_trading_accounts_newest_first(self, mcp_client, book):
        trading = create_account("ZZChTrade", "GBP", initial_cash=5000.0)
        pension = create_account("ZZChPension", "GBP", account_type="Pension")
        try:
            add_transaction(trading, "Buy", day(5), ticker="ZZCHA", currency="GBP", quantity=2, unit_price=10.0, exchange_rate=1.0)
            add_transaction(trading, "Dividend", day(1), ticker="ZZCHA", currency="GBP", quantity=2, unit_price=0.5, exchange_rate=1.0)
            add_transaction(trading, "Sell", day(20), ticker="ZZCHB", currency="GBP", quantity=1, unit_price=9.0, exchange_rate=1.0)
            add_transaction(trading, "Cash", day(2), currency="GBP", quantity=1, unit_price=100.0)
            add_transaction(pension, "Buy", day(2), ticker="PENSION-ZZ", currency="GBP", quantity=1, unit_price=1.0)
            rows = part(mcp_client, "transactions")["rows"]
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_transactions WHERE account_id IN (?, ?)", (trading, pension))
            conn.execute("DELETE FROM accounts WHERE id IN (?, ?)", (trading, pension))
            conn.commit()
            conn.close()
        assert [(r["date"], r["type"], r["ticker"], r["account"]) for r in rows] == [(day(1), "Dividend", "ZZCHA", "ZZChTrade"), (day(5), "Buy", "ZZCHA", "ZZChTrade")]
        assert rows[1]["shares"] == 2 and rows[1]["unit_price"] == 10.0 and rows[1]["currency"] == "GBP" and rows[1]["price_in_pence"] is False

    def test_rows_are_capped_with_a_note_and_a_short_list_has_none(self, mcp_client, book, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_changes.MCP_ALERTS_MAX_ROWS", 2)
        trading = create_account("ZZChCap", "GBP", initial_cash=5000.0)
        try:
            for offset in (1, 2):
                add_transaction(trading, "Buy", day(offset), ticker="ZZCHA", currency="GBP", quantity=1, unit_price=10.0, exchange_rate=1.0)
            assert "note" not in part(mcp_client, "transactions")
            add_transaction(trading, "Buy", day(3), ticker="ZZCHA", currency="GBP", quantity=1, unit_price=10.0, exchange_rate=1.0)
            part_ = part(mcp_client, "transactions")
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_transactions WHERE account_id = ?", (trading,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (trading,))
            conn.commit()
            conn.close()
        assert len(part_["rows"]) == 2 and part_["truncated"] is True
        assert part_["note"] == "Showing the newest 2 transactions; older ones in the window are not listed"

    def test_a_treasury_bill_ledger_row_is_included(self, mcp_client, book):
        trading = create_account("ZZChTbill", "GBP", initial_cash=5000.0)
        try:
            add_transaction(trading, "Buy", day(1), ticker="TBILL-99", currency="GBP", quantity=1, unit_price=980.0, exchange_rate=1.0)
            rows = part(mcp_client, "transactions")["rows"]
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_transactions WHERE account_id = ?", (trading,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (trading,))
            conn.commit()
            conn.close()
        assert [r["ticker"] for r in rows] == ["TBILL-99"]


class TestAccountValues:
    def test_start_latest_change_and_percent_per_trading_account(self, mcp_client, book):
        account = create_account("ZZChValue", "GBP")
        pension = create_account("ZZChValuePension", "GBP", account_type="Pension")
        try:
            upsert_value_snapshot(account, day(8), 1000.0, 200.0, 800.0)
            upsert_value_snapshot(account, day(0), 1100.0, 200.0, 900.0)
            upsert_value_snapshot(pension, day(8), 50.0, 0.0, 50.0)
            upsert_value_snapshot(pension, day(0), 60.0, 0.0, 60.0)
            accounts = part(mcp_client, "account_values")["accounts"]
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_value_history WHERE account_id IN (?, ?)", (account, pension))
            conn.execute("DELETE FROM accounts WHERE id IN (?, ?)", (account, pension))
            conn.commit()
            conn.close()
        assert accounts == [{
            "account_id": account, "scope_id": f"acct:{account}", "name": "ZZChValue", "from_date": day(8), "to_date": day(0),
            "from_value": 1000.0, "to_value": 1100.0, "change": 100.0, "change_pct": 10.0,
        }]

    def test_a_zero_start_value_gives_a_null_percent(self, mcp_client, book):
        account = create_account("ZZChZero", "GBP")
        try:
            upsert_value_snapshot(account, day(8), 0.0, 0.0, 0.0)
            upsert_value_snapshot(account, day(0), 100.0, 100.0, 0.0)
            row = part(mcp_client, "account_values")["accounts"][0]
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_value_history WHERE account_id = ?", (account,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
            conn.commit()
            conn.close()
        assert row["change"] == 100.0 and row["change_pct"] is None

    def test_an_account_with_one_snapshot_is_null_and_named(self, mcp_client, book):
        account = create_account("ZZChOne", "GBP")
        try:
            upsert_value_snapshot(account, day(0), 100.0, 100.0, 0.0)
            answer = changes(mcp_client)
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM account_value_history WHERE account_id = ?", (account,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
            conn.commit()
            conn.close()
        assert answer["data"]["account_values"]["accounts"] == []
        assert any("single stored point for" in line and "Account value" in line for line in answer["missing"])


class TestNews:
    def _article(self, index, ticker, offset_days, feed="yahoo"):
        published = int(parse_utc_epoch(stamp(offset_days)))
        sql(
            "INSERT INTO news_articles (article_id, ticker, source_list, headline, published_at, fetched_at, feed_source) VALUES (?, ?, 'portfolio', 'h', ?, ?, ?)",
            (f"zzch-{index}", ticker, published, published, feed),
        )

    def test_counts_per_watched_ticker_across_both_feeds_in_the_window_only(self, mcp_client, book):
        for index, (ticker, offset, feed) in enumerate((("ZZCHA", 1, "yahoo"), ("ZZCHA", 2, "google"), ("ZZCHA", 3, "yahoo"), ("ZZCHB", 1, "google"), ("ZZCHA", 12, "yahoo"), ("ZZOTHER", 1, "yahoo"))):
            self._article(index, ticker, offset, feed)
        news = part(mcp_client, "news")
        assert news["articles"] == 4 and news["tickers_with_news"] == 2
        assert [(t["ticker"], t["articles"]) for t in news["tickers"]] == [("ZZCHA", 3), ("ZZCHB", 1)]
        assert news["tickers"][0]["newest_at"] == f"{day(1)}T12:00:00Z" and "headline" not in news["tickers"][0]

    def test_only_the_busiest_tickers_are_listed(self, mcp_client, book):
        tickers = [f"ZZN{index:02d}" for index in range(MCP_CHANGES_NEWS_TICKERS + 3)]
        with patch("mcp_server.tools.get_changes.get_portfolio_watchlist_tickers", return_value=tickers):
            for index, ticker in enumerate(tickers):
                self._article(index, ticker, 1)
            news = part(mcp_client, "news")
        assert len(news["tickers"]) == MCP_CHANGES_NEWS_TICKERS and news["tickers_with_news"] == len(tickers)

    def test_a_window_longer_than_the_retention_names_the_days_kept(self, mcp_client, book):
        self._article(1, "ZZCHA", 3)
        with patch("mcp_server.tools.get_changes.load_config", return_value={"SCHEDULING": {"NEWS_FEED": {"MAX_AGE_DAYS": 7}, "GFETCHER": {"MAX_AGE_DAYS": 7}}}):
            answer = changes(mcp_client, days=10)
        assert any(f"News is kept for 7 days (oldest stored article {day(3)}), so its counts cover 7 days" in line for line in answer["expected"])
        assert not any(line.startswith("News is kept") for line in answer["missing"])

    def test_retention_is_read_from_the_settings_and_the_shorter_feed_counts(self, mcp_client, book):
        self._article(1, "ZZCHA", 2)
        with patch("mcp_server.tools.get_changes.load_config", return_value={"SCHEDULING": {"NEWS_FEED": {"MAX_AGE_DAYS": 14}, "GFETCHER": {"MAX_AGE_DAYS": 5}}}):
            answer = changes(mcp_client, days=6)
        assert any("News is kept for 5 days" in line and "cover 5 days" in line for line in answer["expected"])

    def test_a_window_within_the_retention_has_no_news_line(self, mcp_client, book):
        self._article(1, "ZZCHA", 3)
        with patch("mcp_server.tools.get_changes.load_config", return_value={"SCHEDULING": {"NEWS_FEED": {"MAX_AGE_DAYS": 7}, "GFETCHER": {"MAX_AGE_DAYS": 7}}}):
            answer = changes(mcp_client, days=7)
        assert not any(line.startswith("News is kept") for line in answer["missing"])

    def test_no_stored_news_is_reported_not_zero_articles_silently(self, mcp_client, book):
        answer = changes(mcp_client)
        assert any("No news articles are stored" in line for line in answer["missing"])


class TestEnvelope:
    def test_as_of_is_the_newest_snapshot_date_and_matching_parts_share_the_answers_freshness(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        answer = changes(mcp_client)
        assert answer["as_of"] == f"{day(0)}T00:00:00Z"
        signals = answer["data"]["signal_flips"]
        assert signals["as_of"] == day(0) and "stale" not in signals and "freshness" not in signals and "status" in answer["freshness"]

    def test_an_old_snapshot_part_makes_the_answer_stale_while_as_of_stays_the_newest(self, mcp_client, book):
        import time

        now = time.time()
        epochs = [now - 60] * 5 + [now - 6 * 86400]
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.tools.get_changes._as_of_epoch", side_effect=epochs):
            answer = changes(mcp_client)
        assert answer["stale"] is True and answer["freshness"]["status"] == "behind"
        assert answer["age_seconds"] < 3600
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.tools.get_changes._as_of_epoch", side_effect=[now - 60] * 6):
            assert changes(mcp_client)["stale"] is False

    def test_a_part_that_cannot_be_read_is_null_and_named_without_exception_text(self, mcp_client, book):
        with patch("mcp_server.tools.get_changes.history_window", side_effect=RuntimeError("secret detail")):
            answer = changes(mcp_client)
        assert answer["data"]["signal_flips"] is None and "Signal history could not be read" in answer["missing"]
        assert "secret detail" not in str(answer)

    def test_missing_makes_the_answer_incomplete(self, mcp_client, book):
        assert changes(mcp_client)["incomplete"] is True


class TestReadOnly:
    def test_a_fully_seeded_call_writes_nothing(self, mcp_client, book):
        score("ZZCHA", 8, 40, "Hold")
        score("ZZCHA", 0, 71, "Buy")
        heat_now("all", "All Accounts", 62.0, "YELLOW")
        heat_history("all", 8, 40.0)
        heat_history("all", 0, 62.0)
        vol("ZZCHA", 0.2)
        before = table_counts()
        with patch("mcp_server.tools.get_changes.load_daily_close", lambda ticker, **kwargs: closes(100.0, 101.0, 130.0) if ticker == "ZZCHA" else None):
            changes(mcp_client)
        assert table_counts() == before


class TestNewHistoriesArePendingFeatures:
    MARKS = ("feature_live:heat_index_method", "feature_live:buy_recommendation_history")

    @pytest.fixture(autouse=True)
    def _live_since_now(self, monkeypatch):
        from scheduling import scheduler_engine
        from types import SimpleNamespace
        from apscheduler.triggers.cron import CronTrigger
        conn = get_connection()
        try:
            for mark in self.MARKS:
                conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES (?, '2999-01-01 00:00:00')", (mark,))
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(scheduler_engine.scheduler, "get_job", lambda job_id: SimpleNamespace(next_run_time=None, trigger=CronTrigger(hour=1, timezone="UTC")))

    def test_until_their_job_runs_they_are_pending_not_missing(self, mcp_client):
        with emptied_tables("portfolio_heat_index_history", "buy_recommendation_history"):
            answer = changes(mcp_client)
        pending = {entry["feature"] for entry in answer["pending_features"]}
        assert {"Heat Index by recent volatility", "Buy Recommendation history"} <= pending
        assert not any("Heat Index history" in line or "Buy Recommendation" in line for line in answer["missing"])
        assert answer["data"]["buy_recommendation_flips"]["notes"] == []
        assert not any("Heat Index history is empty" in line for line in (answer["data"]["heat_index"] or {}).get("notes", []))

    def test_a_part_left_out_lists_no_pending_feature(self, mcp_client):
        with emptied_tables("portfolio_heat_index_history", "buy_recommendation_history"):
            pending = {entry["feature"] for entry in changes(mcp_client, sections=["heat_index"])["pending_features"]}
        assert "Heat Index by recent volatility" in pending and "Buy Recommendation history" not in pending


    def test_rows_of_an_older_method_are_pending_not_reported_as_never_computed(self, mcp_client):
        with emptied_tables("portfolio_heat_index", "portfolio_heat_index_history"):
            heat_now("all", "All Accounts", 90.0, "RED", method=None)
            answer = changes(mcp_client, sections=["heat_index"])
        assert answer["data"]["heat_index"]["scopes"] == []
        assert not any("Heat Index" in line for line in answer["missing"])
        assert "Heat Index by recent volatility" in {entry["feature"] for entry in answer["pending_features"]}
