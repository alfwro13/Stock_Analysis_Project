"""pretrade_check tool: compute-only what-if for a buy, Heat Index context for a sell, argument validation, no verdict from missing inputs, curated errors, no write to the database and no fetch."""
from unittest.mock import patch

import pytest

from db.database import get_connection
from mcp_server.tools import pretrade_check as pretrade_tool
from risk.xray_engine import XRayScopeUnavailable

from .helpers import call, error_text, table_counts, tool_data, tool_units

pytestmark = pytest.mark.restore_tables("reverse_dcf", "portfolio_heat_index_history", "data_migrations")

_CHECK = {
    "scope": "all", "ticker": "ZZPT", "proposed_value": 1000.0, "verdict": "warn", "breached_constraint": "Correlation",
    "phi_score": 52.5, "tier": "YELLOW", "phi_score_before": 48.0, "tier_before": "YELLOW", "red_constraints": [], "var_pct_of_equity": 1.8, "var_tier": "GREEN", "weighted_correlation": 0.82,
    "correlation_tier": "YELLOW", "drawdown_pct": 6.1, "drawdown_tier": "GREEN", "hypothetical_weight": 0.05,
    "new_portfolio_total_value": 21000.0, "suggested_reduced_value": 400.0, "risk_cache_date": "2026-10-15",
    "unavailable_inputs": [], "data_warnings": [], "price_note": None,
}
_HEAT_ROW = {
    "scope": "all", "scope_label": "All Accounts", "phi_score": 62.5, "tier": "YELLOW",
    "var_pct_of_equity": 2.4, "var_tier": "YELLOW", "max_correlation": 0.93, "weighted_correlation": 0.81, "correlation_tier": "RED",
    "raw_tier": "YELLOW", "fund_contents_unknown": None,
    "drawdown_pct": 6.1, "drawdown_tier": "YELLOW", "breakdown_json": '["VaR (95%, 1-day, recent volatility): 2.4% of equity (YELLOW)"]',
}


def _check(client, **arguments):
    return call(client, "pretrade_check", {"ticker": "ZZPT", "side": "buy", "amount": 1000, **arguments})


@pytest.fixture
def heat_row():
    from risk.risk_orchestrator_engine import persist_heat_index
    conn = get_connection()
    try:
        saved = [dict(r) for r in conn.execute("SELECT * FROM portfolio_heat_index")]
        conn.execute("DELETE FROM portfolio_heat_index")
        conn.commit()
    finally:
        conn.close()
    persist_heat_index(dict(_HEAT_ROW))
    try:
        yield
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            for row in saved:
                conn.execute(f"INSERT INTO portfolio_heat_index ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            conn.commit()
        finally:
            conn.close()


class TestBuy:
    def test_envelope_verdict_and_units(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_CHECK)) as engine:
            data = tool_data(_check(mcp_client))
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert tool_units(mcp_client, "pretrade_check")["amount/proposed_value"].startswith("BASE_CURRENCY")
        body = data["data"]
        assert (body["side"], body["ticker"], body["account"], body["proposed_value"]) == ("buy", "ZZPT", "all", 1000.0)
        assert (body["verdict"], body["tier"], body["phi_score"], body["breached_constraint"]) == ("warn", "YELLOW", 52.5, "Correlation")
        assert (body["phi_score_before"], body["tier_before"], body["red_constraints"]) == (48.0, "YELLOW", [])
        assert body["var"] == {"pct_of_equity": 1.8, "tier": "GREEN"}
        assert body["weighted_correlation"] == {"value": 0.82, "tier": "YELLOW"}
        assert body["max_drawdown"] == {"pct": 6.1, "tier": "GREEN"}
        assert (body["hypothetical_weight"], body["new_portfolio_total_value"], body["suggested_reduced_value"]) == (0.05, 21000.0, 400.0)
        assert data["as_of"] == "2026-10-15T00:00:00Z" and data["missing"] == []
        assert engine.call_args.args == ("all", "ZZPT", 1000.0) and engine.call_args.kwargs == {"read_only": True}

    def test_heat_lowering_buy_while_red_is_a_warn_with_before_and_red_inputs(self, mcp_client):
        red = {**_CHECK, "verdict": "warn", "tier": "RED", "phi_score": 84.0, "phi_score_before": 100.0, "tier_before": "RED", "red_constraints": ["Correlation", "Drawdown"]}
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=red):
            data = tool_data(_check(mcp_client))
        body = data["data"]
        assert (body["verdict"], body["tier"], body["phi_score"], body["phi_score_before"], body["tier_before"]) == ("warn", "RED", 84.0, 100.0, "RED")
        assert body["red_constraints"] == ["Correlation", "Drawdown"]
        assert "red_constraints" in tool_units(mcp_client, "pretrade_check") and "phi_score_before / tier_before" in tool_units(mcp_client, "pretrade_check")

    def test_old_prices_mark_the_verdict_behind(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value={**_CHECK, "price_note": "Old prices: 3 of 4 holdings."}):
            data = tool_data(_check(mcp_client))
        assert data["stale"] is True and data["freshness"]["reason"] == "Old prices: 3 of 4 holdings."

    def test_ticker_is_trimmed_and_upper_cased(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_CHECK)) as engine:
            tool_data(_check(mcp_client, ticker="  zzpt "))
        assert engine.call_args.args[1] == "ZZPT"

    def test_account_scope_is_passed_to_the_engine(self, mcp_client, holdings_book):
        scope = f"acct:{holdings_book['first']}"
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_CHECK)) as engine:
            body = tool_data(_check(mcp_client, account=scope))["data"]
        assert body["account"] == scope and engine.call_args.args[0] == scope

    def test_missing_inputs_give_no_verdict_instead_of_an_approval(self, mcp_client):
        inconclusive = {
            **_CHECK, "verdict": None, "tier": None, "phi_score": None, "breached_constraint": None,
            "var_pct_of_equity": None, "weighted_correlation": None, "var_tier": None, "correlation_tier": None,
            "suggested_reduced_value": None, "hypothetical_weight": None, "unavailable_inputs": ["VaR", "correlation"],
            "data_warnings": ["No usable return history for ZZPT (need at least 10 daily observations)."],
        }
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=inconclusive):
            data = tool_data(_check(mcp_client))
        body = data["data"]
        assert (body["verdict"], body["tier"], body["phi_score"], body["breached_constraint"], body["suggested_reduced_value"]) == (None,) * 5
        assert body["var"] == {"pct_of_equity": None, "tier": None}
        assert body["weighted_correlation"] == {"value": None, "tier": None}
        assert body["max_drawdown"] == {"pct": 6.1, "tier": "GREEN"}
        assert data["incomplete"] is True
        assert any("No usable return history" in line for line in data["missing"])
        assert any(line.startswith("No verdict") and "VaR, correlation" in line for line in data["missing"])

    def test_missing_drawdown_alone_also_withholds_the_verdict(self, mcp_client):
        no_drawdown = {
            **_CHECK, "verdict": None, "tier": None, "phi_score": None, "breached_constraint": None,
            "suggested_reduced_value": None, "drawdown_pct": None, "drawdown_tier": None, "unavailable_inputs": ["drawdown"],
        }
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=no_drawdown):
            data = tool_data(_check(mcp_client))
        assert data["data"]["verdict"] is None and data["data"]["max_drawdown"] == {"pct": None, "tier": None}
        assert any(line.startswith("No verdict") and "drawdown" in line for line in data["missing"])

    def test_stale_risk_cache_is_flagged_while_a_market_is_open(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value={**_CHECK, "risk_cache_date": "2020-01-01"}), \
             patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            data = tool_data(_check(mcp_client))
        assert data["stale"] is True

    def test_empty_scope_is_a_curated_error(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", side_effect=XRayScopeUnavailable("no_holdings")):
            assert error_text(_check(mcp_client)).startswith("No holdings found for this scope")

    def test_unexpected_engine_failure_does_not_leak_its_text(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", side_effect=ValueError("secret detail /etc/passwd")):
            response = _check(mcp_client)
        assert "secret detail" not in response.text and "/etc/passwd" not in response.text


class TestReverseDcf:
    @staticmethod
    def _store(verdict, status="ok", implied=0.2, gap=0.08):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, implied_fcf_cagr, expectation_gap, verdict) "
                "VALUES ('ZZPT', datetime('now'), ?, ?, ?, ?)", (status, implied, gap, verdict),
            )
            conn.commit()
        finally:
            conn.close()

    def _buy(self, client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_CHECK)):
            return tool_data(_check(client))

    @pytest.mark.parametrize("verdict, phrase", [
        ("Stretched", "already assumes high"), ("Priced for Perfection", "already assumes very high"), ("Low Hurdle", "assumes only modest"),
    ])
    def test_the_context_and_a_note_for_a_demanding_or_a_modest_price(self, mcp_client, verdict, phrase):
        self._store(verdict)
        data = self._buy(mcp_client)
        body = data["data"]
        assert body["reverse_dcf"] == {"implied_fcf_cagr": 0.2, "expectation_gap": 0.08, "verdict": verdict, "status": "ok"}
        assert phrase in body["reverse_dcf_note"]
        assert body["verdict"] == "warn" and data["missing"] == []
        assert "equity-based" in tool_units(mcp_client, "pretrade_check")["reverse_dcf"] and "fraction points" in tool_units(mcp_client, "pretrade_check")["reverse_dcf"]

    def test_the_growth_figures_are_rounded(self, mcp_client):
        self._store("Reasonable", implied=0.23192265580713672, gap=0.05119999)
        context = self._buy(mcp_client)["data"]["reverse_dcf"]
        assert (context["implied_fcf_cagr"], context["expectation_gap"]) == (0.2319, 0.0512)

    @pytest.mark.parametrize("verdict", ["Reasonable", "Priced for Decline", None])
    def test_other_verdicts_carry_no_note(self, mcp_client, verdict):
        self._store(verdict, status="ok" if verdict else "negative_fcf", implied=None if verdict is None else 0.1, gap=None)
        body = self._buy(mcp_client)["data"]
        assert body["reverse_dcf"]["verdict"] == verdict and body["reverse_dcf_note"] is None

    @pytest.mark.parametrize("recent, long_term, phrase", [
        ("Stretched", "Reasonable", None), ("Reasonable", "Low Hurdle", "assumes only modest"), ("Low Hurdle", "Stretched", "already assumes high"),
    ])
    def test_the_note_follows_the_long_term_verdict(self, mcp_client, recent, long_term, phrase):
        self._store(recent)
        conn = get_connection()
        try:
            conn.execute("UPDATE reverse_dcf SET long_term_verdict = ?, long_term_gap = 0.0 WHERE ticker = 'ZZPT'", (long_term,))
            conn.commit()
        finally:
            conn.close()
        body = self._buy(mcp_client)["data"]
        assert body["reverse_dcf"] == {"implied_fcf_cagr": 0.2, "expectation_gap": 0.08, "verdict": recent, "status": "ok", "long_term_verdict": long_term}
        assert body["reverse_dcf_note"] is None if phrase is None else phrase in body["reverse_dcf_note"]

    @pytest.mark.parametrize("verdict, implied, gap, phrase", [
        ("Reasonable", 0.03, 0.30, "has been shrinking"), ("Priced for Perfection", 0.12, 0.30, "has been shrinking"),
        ("Priced for Decline", -0.02, 0.10, None), ("Reasonable", 0.05, 0.05, None),
    ])
    def test_a_shrinking_record_is_named_instead_of_high_growth(self, mcp_client, verdict, implied, gap, phrase):
        self._store(verdict, implied=implied, gap=gap)
        note = self._buy(mcp_client)["data"]["reverse_dcf_note"]
        assert note is None if phrase is None else phrase in note

    def test_no_stored_row_gives_null_context_and_the_verdict_is_unchanged(self, mcp_client):
        body = self._buy(mcp_client)["data"]
        assert body["reverse_dcf"] is None and body["reverse_dcf_note"] is None and body["verdict"] == "warn"

    def test_a_sell_has_no_reverse_dcf_field(self, mcp_client, heat_row, holdings_book):
        self._store("Stretched")
        assert "reverse_dcf" not in tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))["data"]


class TestArguments:
    def test_amount_is_required_for_a_buy(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            text = error_text(call(mcp_client, "pretrade_check", {"ticker": "ZZPT", "side": "buy"}))
        assert text.startswith("amount is required for a buy") and "GBP" in text
        engine.assert_not_called()

    @pytest.mark.parametrize("side", ["hold", "BUY", "", "short"])
    def test_side_must_be_buy_or_sell(self, mcp_client, side):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            response = call(mcp_client, "pretrade_check", {"ticker": "ZZPT", "side": side, "amount": 1000})
        assert response.json()["result"]["isError"] is True
        engine.assert_not_called()

    @pytest.mark.parametrize("amount", [0, -5, 1e13, "1e999", "abc"])
    def test_amount_must_be_positive_finite_and_capped(self, mcp_client, amount):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            response = _check(mcp_client, amount=amount)
        assert response.json()["result"]["isError"] is True
        engine.assert_not_called()

    @pytest.mark.parametrize("ticker", ["", "../etc/passwd", "A B", "X" * 65])
    def test_malformed_ticker_is_refused_before_any_work(self, mcp_client, ticker):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            response = _check(mcp_client, ticker=ticker)
        assert response.json()["result"]["isError"] is True
        assert "etc/passwd" not in response.text
        engine.assert_not_called()

    def test_unknown_account_is_refused_without_echoing_it(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            text = error_text(_check(mcp_client, account="acct:999999"))
        assert text.startswith("Unknown account. Valid values:") and "999999" not in text
        engine.assert_not_called()


class TestSell:
    def test_a_sell_of_an_unheld_ticker_is_refused(self, mcp_client, heat_row, holdings_book):
        text = error_text(call(mcp_client, "pretrade_check", {"ticker": "ZZNOTHELD", "side": "sell"}))
        assert text == "ZZNOTHELD is not held in any account; a sell check needs an open position."
        text = error_text(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPU", "side": "sell", "account": f"acct:{holdings_book['first']}"}))
        assert text == "ZZMCPU is not held in McpBookA; a sell check needs an open position."

    def test_a_sell_of_a_held_ticker_still_gives_the_heat_index(self, mcp_client, heat_row, holdings_book):
        for account in ("all", f"acct:{holdings_book['first']}"):
            body = tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell", "account": account}))["data"]
            assert body["verdict"] is None and body["account"] == account
        assert tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))["data"]["heat_index"]["tier"] == "YELLOW"

    def test_sell_gives_no_verdict_but_the_account_heat_index(self, mcp_client, heat_row, holdings_book):
        with patch.object(pretrade_tool, "evaluate_pretrade_check") as engine:
            data = tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))
        body = data["data"]
        assert (body["side"], body["ticker"], body["account"], body["verdict"]) == ("sell", "ZZMCPA", "all", None)
        assert "only models adding a position" in body["note"]
        assert (body["heat_index"]["phi_score"], body["heat_index"]["tier"]) == (62.5, "YELLOW")
        assert data["as_of"] is not None and data["missing"] == []
        engine.assert_not_called()

    def test_amount_is_not_needed_and_is_ignored(self, mcp_client, heat_row, holdings_book):
        body = tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell", "amount": 500}))["data"]
        assert body["verdict"] is None and "proposed_value" not in body

    def test_no_heat_index_yet_is_null_and_marked_missing(self, mcp_client, holdings_book, monkeypatch):
        monkeypatch.setattr(pretrade_tool, "pending", lambda key: None)  # as after the first job run, when an empty table is a real gap
        conn = get_connection()
        try:
            saved = [dict(r) for r in conn.execute("SELECT * FROM portfolio_heat_index")]
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.commit()
        finally:
            conn.close()
        try:
            data = tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))
        finally:
            conn = get_connection()
            try:
                for row in saved:
                    conn.execute(f"INSERT INTO portfolio_heat_index ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
                conn.commit()
            finally:
                conn.close()
        assert data["data"]["heat_index"] is None and data["as_of"] is None
        assert any("has not been computed" in line for line in data["missing"])


class TestPendingWhileNew:
    @pytest.fixture(autouse=True)
    def _live_since_now(self):
        conn = get_connection()
        try:
            for feature in ("base_currency_risk", "heat_index_method"):
                conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES (?, '2999-01-01 00:00:00')", (f"feature_live:{feature}",))
            conn.commit()
        finally:
            conn.close()

    def test_a_buy_lists_the_base_currency_figures(self, mcp_client):
        with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_CHECK)):
            data = tool_data(_check(mcp_client))
        assert [entry["feature"] for entry in data["pending_features"]] == ["Risk figures in the base currency"]

    def test_a_sell_before_the_first_scan_of_the_method_is_pending_not_missing(self, mcp_client, heat_row, holdings_book):
        conn = get_connection()
        try:
            conn.execute("UPDATE portfolio_heat_index SET method_version = NULL")
            conn.commit()
        finally:
            conn.close()
        data = tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))
        assert data["data"]["heat_index"] is None and data["missing"] == []
        assert [entry["feature"] for entry in data["pending_features"]] == ["Heat Index by recent volatility"]


class TestReadOnly:
    def test_real_engine_buy_check_leaves_the_database_unchanged_and_logs_nothing(self, mcp_client, holdings_book):
        before = table_counts()
        with patch("risk.xray_engine.load_daily_close", return_value=None) as loader:
            response = call(mcp_client, "pretrade_check", {"ticker": "ZZPTNEW", "side": "buy", "amount": 500, "account": f"acct:{holdings_book['first']}"})
        assert response.status_code == 200
        assert table_counts() == before
        assert all(call_.kwargs.get("read_only") is True for call_ in loader.call_args_list)

    def test_sell_leaves_the_database_unchanged(self, mcp_client, heat_row, holdings_book):
        before = table_counts()
        tool_data(call(mcp_client, "pretrade_check", {"ticker": "ZZMCPA", "side": "sell"}))
        assert table_counts() == before

    def test_the_route_still_logs_its_verdict(self):
        import inspect
        import api.routes_analysis
        assert "log_pretrade_check" in inspect.getsource(api.routes_analysis.get_risk_orchestrator_pretrade_check)
        assert "log_pretrade_check" not in inspect.getsource(pretrade_tool)
