"""get_holdings tool: cost basis, P/L, allocation, day change, extended hours, pence quotes, unavailable FX."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.portfolio_metrics_engine import set_position_target
from constants import MCP_DESCRIPTION_MAX_CHARS, MCP_HOLDINGS_MAX_TICKERS
from db.database import get_connection

from .helpers import call, table_counts, tool_data, tool_description, tool_units


pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "reverse_dcf", "holding_price_limits")


def _merged_rows(data):
    """Map (account id, ticker) to the position merged with its ticker block."""
    tickers = data["data"]["tickers"]
    rows = {}
    for acct in data["data"]["accounts"]:
        account_id = int(acct["scope_id"].removeprefix("acct:"))
        for position in acct["positions"]:
            rows[(account_id, position["ticker"])] = {**tickers[position["ticker"]], **position, "scope_id": acct["scope_id"]}
    return rows


class TestGetHoldings:
    def _rows(self, mcp_client, account="all"):
        data = tool_data(call(mcp_client, "get_holdings", {"account": account}))
        return data, _merged_rows(data)

    def test_envelope_and_units(self, mcp_client, holdings_book):
        data, _ = self._rows(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert tool_units(mcp_client, "get_holdings")["allocation_pct"].startswith("percent of its own account")
        assert tool_units(mcp_client, "get_holdings")["market_price"].count("GBp = pence")

    def test_priced_position_with_cost_basis_pnl_weight_and_day_change(self, mcp_client, holdings_book):
        _, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        row = rows[(holdings_book["first"], "ZZMCPA")]
        assert row["scope_id"] == f"acct:{holdings_book['first']}"
        assert (row["shares"], row["total_investment"], row["average_buy_price"]) == (10, 1000.0, 100.0)
        assert (row["market_price"], row["market_price_currency"], row["market_price_in_base_currency"]) == (120.0, "GBP", 120.0)
        assert (row["market_value"], row["gain_value"], row["gain_pct"]) == (1200.0, 200.0, 20.0)
        assert row["allocation_pct"] == pytest.approx(1200 / 1450 * 100, abs=0.01)
        assert (row["day_change"], row["day_change_pct"]) == (1.5, 1.27)
        assert "priced_at_cost" not in row
        assert rows[(holdings_book["first"], "ZZMCPB")]["allocation_pct"] == pytest.approx(250 / 1450 * 100, abs=0.01)

    def test_position_targets_show_the_stored_limits_and_are_omitted_when_unset(self, mcp_client, holdings_book):
        set_position_target(holdings_book["first"], "ZZMCPA", low_limit=90.0, high_limit=150.0)
        data, rows = self._rows(mcp_client)
        assert rows[(holdings_book["first"], "ZZMCPA")]["position_targets"] == {"low_limit": 90.0, "high_limit": 150.0}
        assert "position_targets" not in rows[(holdings_book["first"], "ZZMCPB")]
        assert "Position Target" in tool_units(mcp_client, "get_holdings")["position_targets"]

    def test_long_floats_are_rounded_where_the_row_is_built(self):
        from mcp_server.tools.get_holdings import _position, _ticker_block
        held = {
            "account_id": 1, "account_name": "A", "ticker": "ZZ", "company_name": "Z", "asset_class": "EQUITY", "shares": 1,
            "market_price": 16.739999771118164, "market_price_currency": "GBP", "market_price_in_base_currency": 16.74,
            "average_buy_price": 10.123456789, "total_investment": 10.0, "market_value": 16.74, "gain_value": 6.74, "gain_pct": 67.4,
            "allocation_pct": 50.0, "accumulated_dividends": 0.0, "market_change_24h": 0.30000001192, "market_change_pct_24h": 1.8234567,
            "pre_market_change_pct": 0.123456, "post_market_change_pct": None, "extended_quote_time": 1_700_000_000.0,
            "low_limit": 9.87654321, "high_limit": None, "priced_at_cost": False,
        }
        block = _ticker_block(held, None, {"implied_fcf_cagr": 0.0712345678, "expectation_gap": -0.0123456789, "verdict": "x"}, 1_700_000_000.0, {"overall_signal": "BUY", "composite_score": 41.26})
        row = {**block, **_position(held)}
        assert (row["market_price"], row["average_buy_price"], row["day_change"], row["day_change_pct"]) == (16.74, 10.1235, 0.3, 1.82)
        assert (row["pre_market_change_pct"], row["implied_fcf_cagr"], row["expectation_gap"]) == (0.12, 0.0712, -0.0123)
        assert (row["overall_signal"], row["composite_score"]) == ("BUY", 41.3)
        assert row["position_targets"] == {"low_limit": 9.8765} and "post_market_change_pct" not in row

    def test_the_nightly_signal_is_on_each_ticker_and_left_out_without_one(self, mcp_client, holdings_book):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET overall_signal = 'SELL', composite_score = -41.26 WHERE ticker = 'ZZMCPA'")
            conn.execute("UPDATE stock_signals SET overall_signal = NULL, composite_score = NULL WHERE ticker = 'ZZMCPB'")
            conn.commit()
        finally:
            conn.close()
        tickers = self._rows(mcp_client)[0]["data"]["tickers"]
        assert (tickers["ZZMCPA"]["overall_signal"], tickers["ZZMCPA"]["composite_score"]) == ("SELL", -41.3)
        assert "overall_signal" not in tickers["ZZMCPB"] and "composite_score" not in tickers["ZZMCPB"]
        assert "overall_signal/composite_score" in tool_units(mcp_client, "get_holdings")

    def test_reverse_dcf_fields_come_from_the_stored_row_and_are_null_without_one(self, mcp_client, holdings_book):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, expectation_gap, verdict) "
                "VALUES ('ZZMCPA', datetime('now'), 'ok', 0.09, -0.01, 'Low Hurdle')"
            )
            conn.commit()
        finally:
            conn.close()
        data, rows = self._rows(mcp_client)
        row = rows[(holdings_book["first"], "ZZMCPA")]
        assert (row["implied_fcf_cagr"], row["expectation_gap"], row["dcf_verdict"]) == (0.09, -0.01, "Low Hurdle")
        other = rows[(holdings_book["first"], "ZZMCPB")]
        assert not {"implied_fcf_cagr", "expectation_gap", "dcf_verdict"} & set(other)
        units = tool_units(mcp_client, "get_holdings")["implied_fcf_cagr/expectation_gap/dcf_verdict/dcf_long_term_verdict"]
        assert "0.07 = 7%" in units and "fraction points" in units and "equity-based" in units and "Priced for Perfection" in units

    def test_the_long_term_verdict_is_listed_beside_the_recent_one_only_when_stored(self, mcp_client, holdings_book):
        conn = get_connection()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, expectation_gap, verdict, long_term_gap, long_term_verdict) "
                "VALUES (?, datetime('now'), 'ok', 0.09, 0.08, 'Stretched', ?, ?)",
                [("ZZMCPA", -0.05, "Low Hurdle"), ("ZZMCPB", None, None)],
            )
            conn.commit()
        finally:
            conn.close()
        data, rows = self._rows(mcp_client)
        row = rows[(holdings_book["first"], "ZZMCPA")]
        assert (row["expectation_gap"], row["dcf_verdict"], row["dcf_long_term_verdict"]) == (0.08, "Stretched", "Low Hurdle")
        assert "dcf_long_term_verdict" not in rows[(holdings_book["first"], "ZZMCPB")]
        description = tool_description(mcp_client, "get_holdings")
        assert len(description) <= MCP_DESCRIPTION_MAX_CHARS and "dcf_long_term_verdict: the same against up to 10 years" in description
        assert "units" not in data

    def test_week_change_is_the_five_session_move_with_a_live_flag(self, mcp_client, holdings_book):
        def change(ticker, price, sessions, previous_close=None, fund=False, quote_time=None):
            assert sessions == 5
            return (12.3456789, False) if ticker == "ZZMCPA" else (-3.21, True) if ticker == "ZZMCPU" else None
        with patch("mcp_server.tools.get_holdings.session_window_change_pct", side_effect=change):
            data, rows = self._rows(mcp_client)
        for account in ("first", "second"):
            row = rows[(holdings_book[account], "ZZMCPA")]
            assert (row["week_change_pct"], row["week_change_is_live"]) == (12.3457, False)
        unpriced = rows[(holdings_book["first"], "ZZMCPB")]
        assert "week_change_pct" not in unpriced and "week_change_is_live" not in unpriced
        line = next(m for m in data["missing"] if "week_change_pct" in m)
        assert "ZZMCPB" in line and "ZZMCPA" not in line
        assert "week_change_pct" in tool_units(mcp_client, "get_holdings") and "week_change_is_live" in tool_units(mcp_client, "get_holdings")

    def test_week_change_is_given_the_quotes_previous_close_and_time(self, mcp_client, holdings_book):
        seen, times = {}, {}
        made = holdings_book["live_epoch"] - 3600
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET regular_quote_time = ? WHERE ticker = 'ZZMCPA'", (made,))
            conn.commit()
        finally:
            conn.close()

        def change(ticker, price, sessions, previous_close=None, fund=False, quote_time=None):
            seen[ticker] = (price, previous_close)
            times[ticker] = quote_time
            return None
        with patch("mcp_server.tools.get_holdings.session_window_change_pct", side_effect=change):
            self._rows(mcp_client)
        assert seen["ZZMCPA"][0] == 120.0 and seen["ZZMCPA"][1] == pytest.approx(118.5)
        assert times["ZZMCPA"] == pytest.approx(made)

    def test_week_change_missing_line_names_only_tickers_without_a_value(self, mcp_client, holdings_book):
        with patch("mcp_server.tools.get_holdings.session_window_change_pct", return_value=None):
            data, _ = self._rows(mcp_client)
        lines = [m for m in data["missing"] if "week_change_pct" in m]
        assert len(lines) == 1 and "while their market is open" not in lines[0]
        assert lines[0].startswith("4 ticker(s)") and lines[0].endswith(": ZZMCPA, ZZMCPB, ZZMCPP, ZZMCPU")
        with patch("mcp_server.tools.get_holdings.session_window_change_pct", return_value=(1.0, True)):
            data, _ = self._rows(mcp_client)
        assert not any("week_change_pct" in m for m in data["missing"])

    def test_extended_hours_move_is_a_separate_field_never_merged_into_the_price(self, mcp_client, holdings_book):
        _, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        row = rows[(holdings_book["first"], "ZZMCPA")]
        assert row["market_price"] == 120.0 and row["day_change_pct"] == 1.27
        assert row["pre_market_change_pct"] == 4.2 and "post_market_change_pct" not in row

    def test_extended_hours_as_of_is_the_tick_time_and_omitted_without_a_tick(self, mcp_client, holdings_book):
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        assert rows[(holdings_book["first"], "ZZMCPA")]["extended_hours_as_of"].endswith("Z")
        assert "extended_hours_as_of" not in rows[(holdings_book["first"], "ZZMCPB")]
        assert "pre_market_change_pct" not in rows[(holdings_book["first"], "ZZMCPB")]
        assert not any("extended-hours tick" in item for item in data["missing"])
        assert "tick itself, not the fetch time" in tool_units(mcp_client, "get_holdings")["extended_hours_as_of"]

    def test_a_tick_without_a_time_is_named_in_missing(self, mcp_client, holdings_book):
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET extended_quote_time = NULL WHERE ticker = 'ZZMCPA'")
            conn.commit()
        finally:
            conn.close()
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        assert "extended_hours_as_of" not in rows[(holdings_book["first"], "ZZMCPA")]
        assert any("ZZMCPA" in item and "extended_hours_as_of is omitted" in item for item in data["missing"])

    def test_same_ticker_in_two_accounts_has_one_market_data_block_and_two_positions(self, mcp_client, holdings_book):
        data, rows = self._rows(mcp_client)
        assert list(data["data"]["tickers"]).count("ZZMCPA") == 1
        positions = [p for a in data["data"]["accounts"] for p in a["positions"] if p["ticker"] == "ZZMCPA"]
        assert len(positions) == 2
        assert all("market_price" not in p and "company_name" not in p for p in positions)
        assert rows[(holdings_book["first"], "ZZMCPA")]["shares"] == 10
        assert rows[(holdings_book["second"], "ZZMCPA")]["shares"] == 2

    def test_null_keys_are_left_out_and_priced_at_cost_only_when_true(self, mcp_client, holdings_book):
        data, _ = self._rows(mcp_client)
        blocks = data["data"]["tickers"].values()
        positions = [p for a in data["data"]["accounts"] for p in a["positions"]]
        assert all(value is not None for block in blocks for value in block.values())
        assert all(value is not None and value != {} for p in positions for value in p.values())
        assert "pre_market_change_pct" in data["data"]["tickers"]["ZZMCPA"] and "pre_market_change_pct" not in data["data"]["tickers"]["ZZMCPB"]
        assert [p["ticker"] for p in positions if "priced_at_cost" in p] == ["ZZMCPU"]
        assert all(p["priced_at_cost"] is True for p in positions if "priced_at_cost" in p)
        assert all("account_id" not in a for a in data["data"]["accounts"])

    def test_account_scope_returns_only_that_account(self, mcp_client, holdings_book):
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['second']}")
        assert {account_id for account_id, _ in rows} == {holdings_book["second"]}
        assert data["data"]["account"] == f"acct:{holdings_book['second']}"

    def _picked(self, mcp_client, tickers, account="all"):
        data = tool_data(call(mcp_client, "get_holdings", {"account": account, "tickers": tickers}))
        return data, _merged_rows(data)

    def test_tickers_returns_only_those_positions_with_unchanged_figures(self, mcp_client, holdings_book):
        _, every = self._rows(mcp_client)
        data, rows = self._picked(mcp_client, ["ZZMCPA"])
        assert set(rows) == {(holdings_book["first"], "ZZMCPA"), (holdings_book["second"], "ZZMCPA")}
        assert all(rows[key]["allocation_pct"] == every[key]["allocation_pct"] for key in rows)
        assert set(data["data"]["tickers"]) == {"ZZMCPA"} and "not_held" not in data["data"]

    def test_tickers_without_a_position_in_the_scope_are_named(self, mcp_client, holdings_book):
        data, rows = self._picked(mcp_client, ["zzmcpa", "ZZMCPA", "ZZMCPU", "ZZNONE"], f"acct:{holdings_book['first']}")
        assert set(rows) == {(holdings_book["first"], "ZZMCPA")}
        assert data["data"]["not_held"] == ["ZZMCPU", "ZZNONE"]

    def test_only_unheld_tickers_give_an_empty_answer_not_an_error(self, mcp_client, holdings_book):
        data, rows = self._picked(mcp_client, ["ZZNONE"])
        assert rows == {} and data["data"]["not_held"] == ["ZZNONE"] and data["as_of"] is None and data["stale"] is False

    def test_an_empty_too_long_or_invalid_ticker_list_is_refused(self, mcp_client, holdings_book):
        for tickers in ([], ["ZZMCPA"] * (MCP_HOLDINGS_MAX_TICKERS + 1), ["not a ticker!"]):
            response = call(mcp_client, "get_holdings", {"tickers": tickers})
            assert response.json()["result"]["isError"] is True and "not a ticker!" not in response.text

    def test_pence_quoted_instrument_keeps_its_native_price_and_converts_through_fx(self, mcp_client, holdings_book):
        _, rows = self._rows(mcp_client, f"acct:{holdings_book['second']}")
        row = rows[(holdings_book["second"], "ZZMCPP")]
        assert (row["market_price"], row["market_price_currency"]) == (5000.0, "GBp")
        assert row["market_price_in_base_currency"] == 50.0
        assert row["market_value"] == 100.0

    def test_unavailable_fx_gives_nulls_a_marker_and_incomplete(self, mcp_client, holdings_book):
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['second']}")
        row = rows[(holdings_book["second"], "ZZMCPU")]
        assert row["priced_at_cost"] is True
        assert row["market_price"] == 10.0 and row["market_price_currency"] == "USD"
        assert "market_price_in_base_currency" not in row
        assert not {"market_value", "gain_value", "gain_pct", "allocation_pct"} & set(row)
        assert row["total_investment"] == 19.2
        assert any(item.startswith("ZZMCPU (McpBookB)") for item in data["missing"])
        assert data["incomplete"] is True
        assert all("priced_at_cost" not in rows[key] for key in rows if key[1] != "ZZMCPU")

    def test_as_of_is_the_newest_quote_and_each_row_carries_its_own_quote_time(self, mcp_client, holdings_book):
        from accounts.accounts_engine import quote_times
        from mcp_server.envelope import iso_utc

        data, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        epochs = quote_times(sorted({key[1] for key in rows}))
        assert epochs and len(set(epochs.values())) > 1
        assert data["as_of"] == iso_utc(max(epochs.values()))
        for (_, ticker), row in rows.items():
            assert row.get("market_price_as_of") == (iso_utc(epochs[ticker]) if ticker in epochs else None)
        assert "market_price_as_of" in tool_units(mcp_client, "get_holdings")

    def test_a_row_shows_when_its_price_was_made_not_when_it_was_fetched(self, mcp_client, holdings_book):
        from db.database import get_connection
        from mcp_server.envelope import iso_utc

        made = holdings_book["live_epoch"] - 13 * 3600
        conn = get_connection()
        try:
            conn.execute("UPDATE market_pulse_cache SET regular_quote_time = ? WHERE ticker = 'ZZMCPA'", (made,))
            conn.commit()
        finally:
            conn.close()
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        assert rows[(holdings_book["first"], "ZZMCPA")]["market_price_as_of"] == iso_utc(made)
        assert data["as_of"] == iso_utc(made)

    def test_an_older_quote_still_makes_the_answer_behind_while_as_of_is_the_newest(self, mcp_client, holdings_book):
        with patch("mcp_server.tools.get_holdings.stale_holding_tickers", return_value=["ZZMCPB"]):
            data, _ = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        assert data["stale"] is True and data["freshness"]["status"] == "behind"
        assert data["as_of"] > "2026-10-01T09:00:00Z"

    def test_a_daily_priced_fund_does_not_set_as_of(self, mcp_client, holdings_book):
        from db.database import add_transaction, get_connection

        fund = "0PZZMCPFUND.L"
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, last_updated) "
                "VALUES (?, 285.0, 'GBP', 'MUTUALFUND', '2026-09-01 09:00:00')", (fund,),
            )
            conn.commit()
            add_transaction(holdings_book["first"], "Buy", "2026-01-07", ticker=fund, currency="GBP", quantity=1, unit_price=250, exchange_rate=1.0)
            data, rows = self._rows(mcp_client)
            assert (holdings_book["first"], fund) in rows
            assert data["as_of"] != "2026-09-01T09:00:00Z"
        finally:
            conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (fund,))
            conn.commit()
            conn.close()

    def test_account_with_no_positions_is_empty_with_no_as_of(self, mcp_client, holdings_book):
        data, rows = self._rows(mcp_client, f"acct:{holdings_book['empty']}")
        assert rows == {} and data["data"]["accounts"] == [] and data["data"]["tickers"] == {}
        assert data["as_of"] is None and data["missing"] == [] and data["stale"] is False

    def test_all_notes_that_ghostfolio_accounts_are_not_covered(self, mcp_client, holdings_book):
        with patch("mcp_server.scope.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": ["gf-uuid-1"]}}):
            data, _ = self._rows(mcp_client)
            scoped, _ = self._rows(mcp_client, f"acct:{holdings_book['first']}")
        assert any("Ghostfolio accounts are not covered" in item for item in data["missing"])
        assert not any("Ghostfolio" in item for item in scoped["missing"])

    def test_fx_is_read_from_the_persisted_quote(self, mcp_client):
        from helpers.portfolio_service import _persisted_fx_reads
        seen = []

        def spy():
            seen.append(_persisted_fx_reads.get())
            return {"holdings": []}

        with patch("mcp_server.tools.get_holdings.portfolio_metrics_engine.holdings_with_metrics_all_accounts", side_effect=spy):
            tool_data(call(mcp_client, "get_holdings"))
        assert seen == [True]

    def test_failure_returns_fixed_text_not_the_exception(self, mcp_client):
        with patch("mcp_server.tools.get_holdings.portfolio_metrics_engine.holdings_with_metrics_all_accounts", side_effect=RuntimeError("secret-path /etc/shadow")):
            response = call(mcp_client, "get_holdings")
        assert response.json()["result"]["isError"] is True
        assert "secret-path" not in response.text and "/etc/shadow" not in response.text

    def test_leaves_the_database_unchanged(self, mcp_client, holdings_book):
        before = table_counts()
        tool_data(call(mcp_client, "get_holdings"))
        assert table_counts() == before


class TestSessionAwareBehind:
    """Holdings are behind only when a held ticker's quote is stale on its own exchange's session, never because another exchange's quotes are older."""

    NOW = 1_800_000_000.0
    FLOOR = NOW - 7200

    def _judge(self, open_tickers):
        class Judge:
            def __init__(self, tickers):
                pass

            def session(self, ticker, currency):
                return (True, None) if ticker in open_tickers else (False, TestSessionAwareBehind.FLOOR)
        return Judge

    def _holdings(self, mcp_client, epochs, open_tickers, waited=0, tool="get_holdings"):
        with patch("mcp_server.prices.quote_epochs", return_value=epochs), \
             patch("mcp_server.prices.QuoteSessionJudge", self._judge(open_tickers)), \
             patch("mcp_server.prices.time", SimpleNamespace(time=lambda: self.NOW - waited)), \
             patch("markets.market_pulse.time", SimpleNamespace(time=lambda: self.NOW)):
            return tool_data(call(mcp_client, tool))

    def test_mixed_sessions_after_the_lse_close_are_not_behind(self, mcp_client, holdings_book):
        epochs = {"ZZMCPA": self.NOW - 60, "ZZMCPB": self.FLOOR + 600, "ZZMCPP": self.FLOOR + 600}
        data = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"})
        assert data["stale"] is False and data["freshness"]["status"] != "behind"
        assert data["as_of"] > "2026-10-01T09:00:00Z"

    def test_an_open_session_quote_older_than_the_refresh_floor_is_behind_and_named(self, mcp_client, holdings_book):
        epochs = {"ZZMCPA": self.NOW - 3600, "ZZMCPB": self.FLOOR + 600, "ZZMCPP": self.FLOOR + 600}
        data = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"})
        assert data["stale"] is True and data["freshness"]["status"] == "behind"
        assert "ZZMCPA" in data["freshness"]["reason"] and "ZZMCPB" not in data["freshness"]["reason"]

    def test_an_open_session_quote_between_five_and_ten_minutes_old_is_not_behind(self, mcp_client, holdings_book):
        epochs = {"ZZMCPA": self.NOW - 450, "ZZMCPB": self.FLOOR + 600, "ZZMCPP": self.FLOOR + 600}
        data = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"})
        assert data["stale"] is False and data["freshness"]["status"] != "behind"

    def test_an_open_session_quote_older_than_ten_minutes_is_behind_with_the_new_reason(self, mcp_client, holdings_book):
        epochs = {"ZZMCPA": self.NOW - 650, "ZZMCPB": self.FLOOR + 600, "ZZMCPP": self.FLOOR + 600}
        data = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"})
        assert data["stale"] is True and "ZZMCPA" in data["freshness"]["reason"]
        assert "older than 10 minutes while their exchange is open, or from before its last close" in data["freshness"]["reason"]

    @pytest.mark.parametrize("tool", ["get_holdings", "get_accounts"])
    def test_a_quote_that_passes_the_limit_while_the_call_waits_is_not_behind(self, mcp_client, holdings_book, tool):
        epochs = {"ZZMCPA": self.NOW - 615, "ZZMCPB": self.FLOOR + 600, "ZZMCPP": self.FLOOR + 600}
        waited = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"}, waited=30, tool=tool)
        assert "older than 10 minutes" not in str(waited["freshness"])
        assert "older than 10 minutes" in str(self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"}, tool=tool)["freshness"])

    def test_a_closed_session_quote_older_than_its_last_close_is_behind(self, mcp_client, holdings_book):
        epochs = {"ZZMCPA": self.NOW - 60, "ZZMCPB": self.FLOOR - 3600, "ZZMCPP": self.FLOOR + 600}
        data = self._holdings(mcp_client, epochs, open_tickers={"ZZMCPA"})
        assert data["stale"] is True and "ZZMCPB" in data["freshness"]["reason"]


class TestStaleHoldingTickers:
    def _row(self, ticker, price=10.0, at_cost=False, currency="GBP"):
        return {"ticker": ticker, "market_price": price, "priced_at_cost": at_cost, "market_price_currency": currency}

    def test_funds_synthetic_tickers_unpriced_and_at_cost_rows_are_never_judged(self):
        from mcp_server import prices

        rows = [
            self._row("0PFUND.L"), self._row("TBILL-704"), self._row("PENSION-3"),
            self._row("ZZNOPRICE", price=None), self._row("ZZATCOST", at_cost=True),
        ]
        with patch("mcp_server.prices.get_mutual_fund_tickers", return_value={"0PFUND.L"}), \
             patch("mcp_server.prices.quote_epochs", return_value={}) as epochs:
            assert prices.stale_holding_tickers(rows) == []
        epochs.assert_not_called()

    def test_a_ticker_without_a_stored_quote_time_is_not_judged(self):
        from mcp_server import prices

        class Judge:
            def __init__(self, tickers):
                pass

            def session(self, ticker, currency):
                return True, None

        with patch("mcp_server.prices.get_mutual_fund_tickers", return_value=set()), \
             patch("mcp_server.prices.quote_epochs", return_value={}), patch("mcp_server.prices.QuoteSessionJudge", Judge):
            assert prices.stale_holding_tickers([self._row("ZZQ")]) == []

    def test_the_reason_names_up_to_five_tickers_and_counts_the_rest(self):
        from mcp_server import prices

        assert prices.stale_quotes_reason([]) is None
        reason = prices.stale_quotes_reason(["A", "B", "C", "D", "E", "F", "G"])
        assert reason.startswith("7 held ticker(s)") and "A, B, C, D, E and 2 more" in reason


class TestRefreshBehindHeldQuotes:
    NOW = 1_800_000_000.0
    FLOOR = NOW - 7200

    @staticmethod
    def _row(ticker):
        return {"ticker": ticker, "market_price": 10.0, "priced_at_cost": False, "market_price_currency": "GBP"}

    @staticmethod
    def _inline_submit(key, refresh, **kwargs):
        from concurrent.futures import Future
        future = Future()
        future.set_result(refresh())
        return future

    def _patched(self, stale, due, submit=None):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch("mcp_server.prices.stale_holding_tickers", return_value=stale))
        stack.enter_context(patch("mcp_server.prices.tickers_needing_refresh", return_value=due))
        stack.enter_context(patch("mcp_server.prices.submit_cache_refresh", side_effect=submit or self._inline_submit))
        return stack

    def test_nothing_stale_returns_false_without_submitting(self, quote_fetches):
        from mcp_server import prices
        with patch("mcp_server.prices.stale_holding_tickers", return_value=[]), \
             patch("mcp_server.prices.tickers_needing_refresh") as due, \
             patch("mcp_server.prices.submit_cache_refresh") as submit:
            assert prices.refresh_behind_held_quotes([self._row("ZZA")]) is False
        due.assert_not_called()
        submit.assert_not_called()
        assert quote_fetches == []

    def test_stale_and_due_tickers_are_fetched_exactly_and_true_is_returned(self, quote_fetches):
        from mcp_server import prices
        with self._patched(["ZZA", "ZZB"], ["ZZB"]) as _, patch("mcp_server.prices.submit_cache_refresh", side_effect=self._inline_submit) as submit:
            assert prices.refresh_behind_held_quotes([self._row("ZZA"), self._row("ZZB")]) is True
        assert quote_fetches == [["ZZB"]]
        assert submit.call_args.args[0] == "mcp_held_quotes:ZZB"

    def test_a_concurrent_call_for_other_tickers_gets_its_own_fetch(self, monkeypatch):
        """Call A's fetch for ZZA is still running when call B needs ZZB: through the real refresh
        coordinator B must fetch ZZB itself, not be handed A's in-flight ZZA fetch."""
        import threading
        from mcp_server import prices
        release_a = threading.Event()
        fetched = []

        def fetch(tickers, wait_seconds=None):
            if tickers == ["ZZA"]:
                release_a.wait(5)
            fetched.append(list(tickers))
            return True

        monkeypatch.setattr("mcp_server.prices.fetch_and_save_pulse", fetch)
        with patch("mcp_server.prices.stale_holding_tickers", side_effect=lambda rows, now=None: [r["ticker"] for r in rows]), \
             patch("mcp_server.prices.tickers_needing_refresh", side_effect=lambda stale, rate: list(stale)), \
             patch("mcp_server.prices.MCP_QUOTE_REFRESH_WAIT_SECONDS", 5):
            call_a = threading.Thread(target=prices.refresh_behind_held_quotes, args=([self._row("ZZA")],))
            call_a.start()
            try:
                assert prices.refresh_behind_held_quotes([self._row("ZZB")]) is True
                assert fetched == [["ZZB"]]
            finally:
                release_a.set()
                call_a.join(5)
        assert sorted(fetched) == [["ZZA"], ["ZZB"]]

    def test_excluded_and_synthetic_tickers_are_never_fetched(self, quote_fetches):
        from mcp_server import prices
        with self._patched(["ZZA", "TBILL-704", "PENSION-3"], ["ZZA", "TBILL-704", "PENSION-3"]):
            assert prices.refresh_behind_held_quotes([self._row("ZZA")]) is True
        assert quote_fetches == [["ZZA"]]

    def test_only_excluded_tickers_due_means_no_fetch(self, quote_fetches):
        from mcp_server import prices
        with patch("mcp_server.prices.stale_holding_tickers", return_value=["TBILL-704"]), \
             patch("mcp_server.prices.tickers_needing_refresh", return_value=["TBILL-704"]), \
             patch("mcp_server.prices.submit_cache_refresh") as submit:
            assert prices.refresh_behind_held_quotes([self._row("TBILL-704")]) is False
        submit.assert_not_called()
        assert quote_fetches == []

    def test_a_ticker_inside_the_settle_window_is_not_fetched(self, quote_fetches):
        from mcp_server import prices
        with patch("mcp_server.prices.stale_holding_tickers", return_value=["ZZA"]), \
             patch("mcp_server.prices.tickers_needing_refresh", return_value=[]), \
             patch("mcp_server.prices.submit_cache_refresh") as submit:
            assert prices.refresh_behind_held_quotes([self._row("ZZA")]) is False
        submit.assert_not_called()
        assert quote_fetches == []

    def test_a_refused_submit_returns_false(self, quote_fetches):
        from mcp_server import prices
        with self._patched(["ZZA"], ["ZZA"], submit=lambda *a, **k: None):
            assert prices.refresh_behind_held_quotes([self._row("ZZA")]) is False
        assert quote_fetches == []

    def test_a_fetch_still_running_after_the_wait_returns_false_and_logs(self, caplog):
        from concurrent.futures import Future
        from mcp_server import prices
        pending = Future()
        with self._patched(["ZZA"], ["ZZA"], submit=lambda *a, **k: pending), \
             patch("mcp_server.prices.MCP_QUOTE_REFRESH_WAIT_SECONDS", 0.01), caplog.at_level("INFO", logger="mcp_server.prices"):
            assert prices.refresh_behind_held_quotes([self._row("ZZA")]) is False
        assert "still running" in caplog.text


class TestHoldingsRebuildAfterRefresh:
    NOW = 1_800_000_000.0

    class _OpenJudge:
        def __init__(self, tickers):
            pass

        def session(self, ticker, currency):
            return True, None

    def _run(self, mcp_client, tool, fetched_price, fetch_finishes=True):
        state = {"fetched": False, "builds": 0}
        engine = "mcp_server.tools.%s.portfolio_metrics_engine.holdings_with_metrics_all_accounts" % tool
        from accounts import portfolio_metrics_engine
        real = portfolio_metrics_engine.holdings_with_metrics_all_accounts

        def build():
            state["builds"] += 1
            return real()

        def fetch(tickers, wait_seconds=None):
            state["fetched"] = True
            conn = get_connection()
            try:
                conn.execute("UPDATE stock_signals SET current_price = ? WHERE ticker = 'ZZMCPB'", (fetched_price,))
                conn.commit()
            finally:
                conn.close()
            return True

        def epochs(tickers=None):
            at = self.NOW - 60 if state["fetched"] else self.NOW - 3600
            return {"ZZMCPA": self.NOW - 60, "ZZMCPB": at, "ZZMCPP": self.NOW - 60}

        from concurrent.futures import Future

        def submit(key, refresh, **kwargs):
            future = Future()
            if fetch_finishes:
                future.set_result(refresh())
            return future

        with patch(engine, side_effect=build), patch("mcp_server.prices.fetch_and_save_pulse", fetch), \
             patch("mcp_server.prices.quote_epochs", side_effect=epochs), \
             patch("mcp_server.prices.QuoteSessionJudge", self._OpenJudge), \
             patch("mcp_server.prices.tickers_needing_refresh", side_effect=lambda stale, rate: list(stale)), \
             patch("mcp_server.prices.submit_cache_refresh", side_effect=submit), \
             patch("mcp_server.prices.MCP_QUOTE_REFRESH_WAIT_SECONDS", 0.01), \
             patch("mcp_server.prices.time", SimpleNamespace(time=lambda: self.NOW)), \
             patch("markets.market_pulse.time", SimpleNamespace(time=lambda: self.NOW)):
            return tool_data(call(mcp_client, tool)), state

    def test_get_holdings_rebuilds_its_rows_after_a_finished_refresh(self, mcp_client, holdings_book):
        data, state = self._run(mcp_client, "get_holdings", 55.0)
        rows = _merged_rows(data)
        assert state["builds"] == 2
        assert rows[(holdings_book["first"], "ZZMCPB")]["market_price"] == 55.0
        assert data["stale"] is False and data["freshness"]["status"] != "behind"

    def test_get_holdings_answers_with_the_cached_rows_and_behind_when_the_fetch_does_not_finish(self, mcp_client, holdings_book):
        data, state = self._run(mcp_client, "get_holdings", 55.0, fetch_finishes=False)
        rows = _merged_rows(data)
        assert state["builds"] == 1
        assert rows[(holdings_book["first"], "ZZMCPB")]["market_price"] == 50.0
        assert data["stale"] is True and data["freshness"]["status"] == "behind"
        assert "ZZMCPB" in data["freshness"]["reason"]


def test_a_feature_without_data_after_a_missed_first_run_is_named(mcp_client, holdings_book, monkeypatch):
    monkeypatch.setattr("mcp_server.freshness.missed_lines", lambda values: [f"no data: {sorted(values)}"])
    lines = [line for line in tool_data(call(mcp_client, "get_holdings", {}))["missing"] if line.startswith("no data: ")]
    assert len(lines) == 1 and "reverse_dcf" in lines[0]
