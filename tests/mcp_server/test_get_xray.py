"""get_xray tool: summary, findings, missing risk cache, curated errors, caps."""
from unittest.mock import patch

import pytest

from db.database import get_connection
from mcp_server.envelope import ExpectedGap
from mcp_server.tools import get_xray as get_xray_tool
from risk.xray_engine import XRayScopeUnavailable

from .helpers import call, error_text, table_counts, tool_data, tool_units


def _xray_cache(ticker, beta, cache_date):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO xray_risk_cache (ticker, benchmark, last_updated, beta, annualized_vol, base_currency) VALUES (?, 'SWDA.L', ?, ?, 0.2, 'GBP')",
            (ticker, cache_date, beta),
        )
        conn.commit()
    finally:
        conn.close()


def _fake_report(**overrides):
    report = {
        "account_id": "all", "portfolio_total_value": 1000.0, "portfolio_total_investment": 900.0,
        "holdings": [
            {"symbol": f"T{i}", "name": f"Tick {i}", "weight": 0.1, "value": 100.0, "max_pairwise_correlation": 0.5 + i / 100}
            for i in range(12)
        ],
        "concentration": {"hhi": 0.1, "top5_weight": 0.5, "top10_weight": 0.9},
        "sector_allocation": [{"name": f"S{i}", "weight": 0.05} for i in range(12)],
        "geographic_allocation": [{"name": "Europe", "weight": 1.0}],
        "country_allocation": [
            {"name": f"Country {i}", "code": f"C{i}", "continent": "Europe", "weight": 0.1} for i in range(12)
        ],
        "fx_exposure": [{"currency": "GBP", "weight": 1.0}],
        "currency_look_through": [{"currency": "USD", "weight": 0.6}, {"currency": "GBP", "weight": 0.4}],
        "risk_metrics": {
            "portfolio_beta": 1.1, "annualized_vol": 0.2, "max_drawdown": -0.1, "var_95_1d": 20.0, "var_95_1d_undiversified": 28.0, "sharpe_ratio": 0.5,
            "sharpe_range": [-0.9, 1.9], "return_days": 504,
            "benchmark": "SWDA.L", "cache_date": "2026-10-15", "weighted_correlation": 0.45, "avg_pairwise_correlation": 0.3, "max_pairwise_correlation": 0.6,
        },
        "recommendations": {
            "sector": [
                {"category": f"S{i}", "status": "exceeds", "current_value": 20.0, "min": None, "max": 10.0, "unit": "%", "message": f"S{i} high"}
                for i in range(7)
            ] + [{"category": "Fine", "status": "within", "current_value": 5.0, "min": 1.0, "max": 10.0, "unit": "%", "message": "ok"}],
            "concentration": [
                {"category": f"C{i}", "status": "below", "current_value": 1.0, "min": 5.0, "max": None, "unit": "%", "message": f"C{i} low"}
                for i in range(5)
            ],
        },
        "data_warnings": ["one warning"], "price_note": None,
        "income": {"weighted_dividend_yield": 0.018, "projected_annual_income": 180.0, "dividend_covered_weight": 1.0},
    }
    report.update(overrides)
    return report


class TestGetXray:
    def _xray(self, mcp_client, account="all"):
        return tool_data(call(mcp_client, "get_xray", {"account": account}))

    def _patched_targets(self):
        from risk import xray_engine
        real = xray_engine.load_config
        return patch("risk.xray_engine.load_config", side_effect=lambda: {**real(), "XRAY_TARGETS": {"concentration_targets": {"max_single_position_pct": 50.0}}})

    def test_envelope_units_and_summary_for_one_account(self, mcp_client, holdings_book):
        with self._patched_targets():
            data = self._xray(mcp_client, f"acct:{holdings_book['first']}")
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert tool_units(mcp_client, "get_xray")["weights"].startswith("fraction of the holdings' market value, cash excluded")
        body = data["data"]
        assert body["scope_id"] == f"acct:{holdings_book['first']}"
        assert (body["portfolio_total_value"], body["portfolio_total_investment"], body["positions"]) == (1450.0, 1200.0, 2)
        weights = (1200 / 1450, 250 / 1450)
        concentration = body["concentration"]
        assert [p["symbol"] for p in concentration["largest_positions"]] == ["ZZMCPA", "ZZMCPB"]
        assert concentration["largest_positions"][0]["weight"] == pytest.approx(weights[0], abs=1e-4)
        assert concentration["hhi"] == pytest.approx(sum(w * w for w in weights), abs=1e-4)
        assert concentration["top5_weight"] == pytest.approx(1.0, abs=1e-4)
        assert body["currency_exposure"] == [{"currency": "GBP", "weight": 1.0}]
        assert sum(c["weight"] for c in body["currency_look_through"]) == pytest.approx(1.0, abs=1e-3)
        assert body["geographic_exposure"] and body["sector_exposure"]
        assert body["country_exposure"] and set(body["country_exposure"][0]) == {"name", "code", "weight"}
        assert "holdings" not in body and "correlation_matrix" not in body

    def test_target_breaches_become_findings(self, mcp_client, holdings_book):
        with self._patched_targets():
            body = self._xray(mcp_client, f"acct:{holdings_book['first']}")["data"]
        assert body["targets_checked"] >= 1
        finding = next(f for f in body["findings"] if f["target"] == "Max Single Position")
        assert finding["status"] == "exceeds" and finding["max"] == 50.0 and finding["unit"] == "%"
        assert finding["current_value"] == pytest.approx(1200 / 1450 * 100, abs=0.01)

    def test_without_a_risk_cache_the_risk_figures_are_null_and_marked_missing(self, mcp_client, holdings_book, monkeypatch):
        monkeypatch.setattr(get_xray_tool, "pending", lambda key: None)  # as after the first job run, when an empty cache is a real gap
        data = self._xray(mcp_client, f"acct:{holdings_book['first']}")
        assert data["data"]["risk"]["portfolio_beta"] is None
        assert data["as_of"] is None and data["incomplete"] is True
        assert any(item.startswith("risk.portfolio_beta") for item in data["missing"])
        assert any(item.startswith("correlation.maximum") for item in data["missing"])
        assert data["data"]["data_warnings"]

    def test_risk_cache_date_is_the_as_of_and_a_nightly_figure_is_not_stale_in_session(self, mcp_client, holdings_book):
        from datetime import datetime, timedelta, timezone
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
        _xray_cache("ZZMCPA", 1.2, yesterday)
        _xray_cache("ZZMCPB", 0.8, yesterday)
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            data = self._xray(mcp_client, f"acct:{holdings_book['first']}")
        assert data["as_of"] == f"{yesterday}T00:00:00Z"
        assert data["data"]["risk_cache_date"] == yesterday
        assert data["data"]["risk"]["portfolio_beta"] == pytest.approx((1200 * 1.2 + 250 * 0.8) / 1450, abs=0.001)
        assert data["data"]["risk"]["benchmark"] == "SWDA.L"
        assert not any(item.startswith("risk.portfolio_beta") for item in data["missing"])

    def test_empty_scope_returns_the_curated_message(self, mcp_client, holdings_book):
        text = error_text(call(mcp_client, "get_xray", {"account": f"acct:{holdings_book['empty']}"}))
        assert text == "No holdings found for this scope (Ghostfolio and/or built-in accounts may be empty)."

    def test_scope_unavailable_maps_to_its_own_curated_text(self, mcp_client):
        with patch("mcp_server.tools.get_xray.assemble_xray_report", side_effect=XRayScopeUnavailable("ghostfolio_not_configured")):
            text = error_text(call(mcp_client, "get_xray"))
        assert text == "Ghostfolio is not configured (check GHOSTFOLIO_URL / GHOSTFOLIO_TOKEN)."

    def test_other_failures_return_fixed_text_not_the_exception(self, mcp_client):
        with patch("mcp_server.tools.get_xray.assemble_xray_report", side_effect=RuntimeError("secret-path /etc/shadow")):
            response = call(mcp_client, "get_xray")
        assert response.json()["result"]["isError"] is True
        assert "secret-path" not in response.text and "/etc/shadow" not in response.text

    def test_weighted_correlation_and_the_new_figures_pending(self, mcp_client):
        conn = get_connection()
        try:
            saved = conn.execute("SELECT applied_at FROM data_migrations WHERE name = 'feature_live:base_currency_risk'").fetchone()
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES ('feature_live:base_currency_risk', '2999-01-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()
        try:
            report = _fake_report()
            report["risk_metrics"].update(portfolio_beta=None, avg_pairwise_correlation=None, weighted_correlation=0.45)
            with patch("mcp_server.tools.get_xray.assemble_xray_report", return_value=report):
                data = tool_data(call(mcp_client, "get_xray"))
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM data_migrations WHERE name = 'feature_live:base_currency_risk'")
                if saved:
                    conn.execute("INSERT INTO data_migrations (name, applied_at) VALUES ('feature_live:base_currency_risk', ?)", (saved[0],))
                conn.commit()
            finally:
                conn.close()
        assert data["data"]["correlation"]["weighted"] == 0.45
        assert not any("portfolio_beta" in line or "correlation.average" in line for line in data["missing"])
        assert [entry["feature"] for entry in data["pending_features"]] == ["Risk figures in the base currency"]

    def test_default_scope_is_all(self, mcp_client):
        with patch("mcp_server.tools.get_xray.assemble_xray_report", return_value=_fake_report()) as xray:
            tool_data(call(mcp_client, "get_xray"))
        xray.assert_called_once_with("all")

    def test_fx_is_read_from_the_persisted_quote(self, mcp_client):
        from helpers.portfolio_service import _persisted_fx_reads
        seen = []

        def spy(scope):
            seen.append(_persisted_fx_reads.get())
            return _fake_report()

        with patch("mcp_server.tools.get_xray.assemble_xray_report", side_effect=spy):
            tool_data(call(mcp_client, "get_xray"))
        assert seen == [True]

    def test_summary_is_capped_and_ordered(self):
        body, missing = get_xray_tool._xray_summary(_fake_report())
        assert missing == []
        assert len(body["concentration"]["largest_positions"]) == get_xray_tool.XRAY_TOP_POSITIONS
        assert [h["symbol"] for h in body["correlation"]["most_correlated_holdings"]] == ["T11", "T10", "T9"]
        assert len(body["sector_exposure"]) == get_xray_tool.XRAY_TOP_EXPOSURES + 1
        assert body["sector_exposure"][-1]["name"] == "All others"
        assert body["targets_checked"] == 13
        assert body["findings_total"] == 12 and len(body["findings"]) == get_xray_tool.XRAY_MAX_FINDINGS == body["findings_cap"]
        assert [f["target"] for f in body["findings"]][:2] == ["S0", "S1"]
        assert all(f["status"] in ("exceeds", "below") for f in body["findings"])
        assert body["data_warnings"] == ["one warning"]

    def test_income_block_and_full_coverage_has_no_missing_line(self):
        body, missing = get_xray_tool._xray_summary(_fake_report())
        assert body["income"] == {"weighted_dividend_yield": 0.018, "projected_annual_income": 180.0, "dividend_covered_weight": 1.0}
        assert not any(line.startswith("income.") for line in missing)

    def test_partial_dividend_coverage_is_listed_as_missing(self):
        income = {"weighted_dividend_yield": 0.01, "projected_annual_income": 100.0, "dividend_covered_weight": 0.55}
        body, missing = get_xray_tool._xray_summary(_fake_report(income=income))
        assert body["income"]["dividend_covered_weight"] == 0.55
        assert any(line.startswith("income.dividend_covered_weight:") and "55.0%" in line for line in missing)

    def test_unknown_dividend_yield_is_null_and_listed_as_missing(self):
        income = {"weighted_dividend_yield": None, "projected_annual_income": None, "dividend_covered_weight": 0.0}
        body, missing = get_xray_tool._xray_summary(_fake_report(income=income))
        assert body["income"]["weighted_dividend_yield"] is None
        assert body["income"]["projected_annual_income"] is None
        assert any(line.startswith("income.weighted_dividend_yield:") for line in missing)

    def test_dividend_finding_carries_covered_weight(self):
        recs = {"income": [{"category": "Dividend Yield", "status": "below", "current_value": 1.0, "min": 3.0, "max": None,
                            "unit": "%", "message": "low", "covered_weight": 0.6}]}
        body, _ = get_xray_tool._xray_summary(_fake_report(recommendations=recs))
        assert body["findings"][0]["covered_weight"] == 0.6

    def test_country_exposure_is_capped_and_carries_only_name_code_weight(self):
        body, _ = get_xray_tool._xray_summary(_fake_report())
        assert len(body["country_exposure"]) == get_xray_tool.XRAY_TOP_EXPOSURES + 1
        assert body["country_exposure"][0] == {"name": "Country 0", "code": "C0", "weight": 0.1}
        assert set(body["country_exposure"][-1]) == {"name", "code", "weight", "count"}

    def test_unknown_country_share_is_listed_as_missing(self):
        report = _fake_report(country_allocation=[
            {"name": "Germany", "code": "DE", "continent": "Europe", "weight": 0.75},
            {"name": "Unknown", "code": "", "continent": "Other", "weight": 0.25},
        ])
        body, missing = get_xray_tool._xray_summary(report)
        assert missing == ["country_exposure.Unknown: 25.0% of the holdings' market value has no known country"]
        assert [c["name"] for c in body["country_exposure"]] == ["Germany", "Unknown"]

    def test_a_fresh_cache_with_unknown_country_is_incomplete_not_stale(self, mcp_client):
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        report = _fake_report(country_allocation=[
            {"name": "Germany", "code": "DE", "continent": "Europe", "weight": 0.75},
            {"name": "Unknown", "code": "", "continent": "Other", "weight": 0.25},
        ])
        report["risk_metrics"]["cache_date"] = today
        with patch.object(get_xray_tool, "assemble_xray_report", return_value=report), \
             patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            data = self._xray(mcp_client)
        assert data["stale"] is False and data["incomplete"] is True
        assert data["missing"] == ["country_exposure.Unknown: 25.0% of the holdings' market value has no known country"]

    def test_a_sharpe_ratio_missing_for_a_short_window_is_expected(self):
        report = _fake_report()
        report["risk_metrics"].update({"sharpe_ratio": None, "sharpe_range": None, "return_days": 60})
        body, missing = get_xray_tool._xray_summary(report)
        assert [type(line) for line in missing] == [ExpectedGap]
        assert missing[0].startswith("risk.sharpe_ratio: needs 252 days") and "60 exist" in missing[0]
        assert body["risk"]["return_days"] == 60 and body["risk"]["sharpe_range"] is None

    def test_holdings_with_no_shared_day_are_a_fault(self):
        report = _fake_report()
        report["risk_metrics"].update({"sharpe_ratio": None, "sharpe_range": None, "return_days": 0})
        _, missing = get_xray_tool._xray_summary(report)
        assert [type(line) for line in missing] == [str]

    def test_a_sharpe_ratio_missing_without_any_returns_is_a_fault(self):
        report = _fake_report()
        report["risk_metrics"].update({"sharpe_ratio": None, "sharpe_range": None, "return_days": None})
        _, missing = get_xray_tool._xray_summary(report)
        assert missing == ["risk.sharpe_ratio: not available (see data_warnings)"] and type(missing[0]) is str

    def test_null_risk_metrics_are_listed_as_missing(self):
        report = _fake_report()
        report["risk_metrics"].update(portfolio_beta=None, weighted_correlation=None, max_pairwise_correlation=None, cache_date=None)
        body, missing = get_xray_tool._xray_summary(report)
        assert body["risk"]["portfolio_beta"] is None and body["correlation"]["maximum"] is None
        assert body["correlation"]["weighted"] is None
        assert missing == [f"{field}: not available (see data_warnings)" for field in ("risk.portfolio_beta", "correlation.weighted", "correlation.maximum")]

    def test_leaves_the_database_unchanged(self, mcp_client, holdings_book):
        before = table_counts()
        self._xray(mcp_client, f"acct:{holdings_book['first']}")
        assert table_counts() == before


def _tbill_report(holdings, income):
    return _fake_report(holdings=holdings, income=income)


def _holding(symbol, weight, dividend_yield_pct=None):
    return {"symbol": symbol, "name": symbol, "weight": weight, "value": weight * 1000, "max_pairwise_correlation": 0.5,
            "dividend_yield_pct": dividend_yield_pct}


def _income_lines(missing):
    return [line for line in missing if line.startswith("income.")]


class TestTreasuryBillIncomeGap:
    def test_tbill_only_gap_is_expected_not_missing(self):
        holdings = [_holding("TBILL-715", 0.021), _holding("VUSA.L", 0.979, 1.5)]
        income = {"weighted_dividend_yield": 0.015, "projected_annual_income": 15.0, "dividend_covered_weight": 0.979}
        _, missing = get_xray_tool._xray_summary(_tbill_report(holdings, income))
        lines = _income_lines(missing)
        assert len(lines) == 1
        assert isinstance(lines[0], ExpectedGap) and "2.1%" in lines[0] and "Treasury Bills" in lines[0]
        assert not [line for line in lines if not isinstance(line, ExpectedGap)]

    def test_tbill_plus_another_unknown_yield_holding_gives_both_lines(self):
        holdings = [_holding("TBILL-715", 0.1), _holding("NOYIELD", 0.2), _holding("VUSA.L", 0.7, 1.5)]
        income = {"weighted_dividend_yield": 0.01, "projected_annual_income": 10.0, "dividend_covered_weight": 0.7}
        _, missing = get_xray_tool._xray_summary(_tbill_report(holdings, income))
        expected = [line for line in missing if isinstance(line, ExpectedGap)]
        real = [line for line in _income_lines(missing) if not isinstance(line, ExpectedGap)]
        assert len(expected) == 1 and "10.0%" in expected[0]
        assert len(real) == 1 and "70.0%" in real[0] and "(Treasury Bills are listed under expected)" in real[0]

    def test_covered_weight_line_has_no_suffix_without_tbills(self):
        holdings = [_holding("NOYIELD", 0.45), _holding("VUSA.L", 0.55, 1.5)]
        income = {"weighted_dividend_yield": 0.01, "projected_annual_income": 10.0, "dividend_covered_weight": 0.55}
        _, missing = get_xray_tool._xray_summary(_tbill_report(holdings, income))
        assert len(missing) == 1 and "Treasury Bills" not in missing[0] and not isinstance(missing[0], ExpectedGap)

    def test_all_tbill_income_with_null_yield_has_no_missing_line(self):
        holdings = [_holding("TBILL-715", 0.6), _holding("TBILL-716", 0.4)]
        income = {"weighted_dividend_yield": None, "projected_annual_income": None, "dividend_covered_weight": 0.0}
        _, missing = get_xray_tool._xray_summary(_tbill_report(holdings, income))
        lines = _income_lines(missing)
        assert len(lines) == 1 and isinstance(lines[0], ExpectedGap) and "100.0%" in lines[0]

    def test_tbill_with_a_known_yield_is_not_a_gap(self):
        holdings = [_holding("TBILL-715", 0.5, 4.0), _holding("VUSA.L", 0.5, 1.5)]
        income = {"weighted_dividend_yield": 0.02, "projected_annual_income": 20.0, "dividend_covered_weight": 1.0}
        _, missing = get_xray_tool._xray_summary(_tbill_report(holdings, income))
        assert _income_lines(missing) == []

    def test_end_to_end_the_tbill_line_is_expected_and_not_incomplete(self, mcp_client):
        holdings = [_holding("TBILL-715", 0.021), _holding("VUSA.L", 0.979, 1.5)]
        income = {"weighted_dividend_yield": 0.015, "projected_annual_income": 15.0, "dividend_covered_weight": 0.979}
        report = _tbill_report(holdings, income)
        report["risk_metrics"]["cache_date"] = "2026-10-15"
        with patch("mcp_server.tools.get_xray.assemble_xray_report", return_value=report):
            data = tool_data(call(mcp_client, "get_xray"))
        assert any("Treasury Bills" in line and "2.1%" in line for line in data["expected"])
        assert not any(line.startswith("income.") for line in data["missing"])
        assert data["incomplete"] is False


class TestAllOthersExposure:
    def test_rest_is_summed_with_count(self):
        sectors = [{"name": f"S{i}", "weight": 0.1} for i in range(10)]
        body, _ = get_xray_tool._xray_summary(_fake_report(sector_allocation=sectors))
        top = body["sector_exposure"]
        assert [e["name"] for e in top[:8]] == [f"S{i}" for i in range(8)]
        assert top[-1] == {"name": "All others", "weight": 0.2, "count": 2}
        assert sum(e["weight"] for e in top) == pytest.approx(1.0)

    def test_geographic_uses_name_key(self):
        regions = [{"name": f"R{i}", "weight": 0.1} for i in range(9)]
        body, _ = get_xray_tool._xray_summary(_fake_report(geographic_allocation=regions))
        assert body["geographic_exposure"][-1] == {"name": "All others", "weight": 0.1, "count": 1}

    def test_country_entry_has_empty_code(self):
        body, _ = get_xray_tool._xray_summary(_fake_report())
        assert body["country_exposure"][-1] == {"name": "All others", "code": "", "weight": 0.4, "count": 4}

    def test_currency_list_uses_the_currency_key(self):
        fx = [{"currency": f"C{i}", "weight": 0.1} for i in range(10)]
        body, _ = get_xray_tool._xray_summary(_fake_report(fx_exposure=fx))
        last = body["currency_exposure"][-1]
        assert last == {"currency": "All others", "weight": 0.2, "count": 2}
        assert "name" not in last

    def test_currency_look_through_is_capped_with_all_others(self):
        look = [{"currency": f"C{i}", "weight": 0.1} for i in range(9)] + [{"currency": "UNKNOWN", "weight": 0.1}]
        body, _ = get_xray_tool._xray_summary(_fake_report(currency_look_through=look))
        assert len(body["currency_look_through"]) == get_xray_tool.XRAY_TOP_EXPOSURES + 1
        assert body["currency_look_through"][-1] == {"currency": "All others", "weight": 0.2, "count": 2}
        assert body["currency_exposure"] == [{"currency": "GBP", "weight": 1.0}]

    def test_currency_look_through_without_unknown_has_no_missing_line(self):
        body, missing = get_xray_tool._xray_summary(_fake_report())
        assert body["currency_look_through"] == [{"currency": "USD", "weight": 0.6}, {"currency": "GBP", "weight": 0.4}]
        assert missing == []

    def test_unknown_underlying_currency_is_listed_as_missing(self):
        look = [{"currency": "USD", "weight": 0.7}, {"currency": "UNKNOWN", "weight": 0.3}]
        _, missing = get_xray_tool._xray_summary(_fake_report(currency_look_through=look))
        assert missing == ["currency_look_through.UNKNOWN: the underlying currency of 30.0% of the holdings' market value is not known"]

    def test_units_describe_the_look_through_currency_list(self):
        units = get_xray_tool._XRAY_UNITS
        assert "currency_look_through" in units["exposure_lists"]
        assert "hedge currency" in units["currency_look_through"] and "UNKNOWN" in units["currency_look_through"]

    def test_eight_or_fewer_get_no_extra_entry(self):
        sectors = [{"name": f"S{i}", "weight": 0.125} for i in range(8)]
        body, _ = get_xray_tool._xray_summary(_fake_report(sector_allocation=sectors))
        assert len(body["sector_exposure"]) == 8
        assert all(e["name"] != "All others" for e in body["sector_exposure"])

    def test_the_what_if_var_is_returned_and_its_units_forbid_the_misreadings(self):
        body, _ = get_xray_tool._xray_summary(_fake_report())
        assert body["risk"]["var_95_1d_undiversified"] == 28.0
        text = get_xray_tool._XRAY_UNITS["risk.var_95_1d_undiversified"]
        assert "not a forecast" in text and "maximum loss" in text and "Heat Index limits" in text

    def test_units_describe_the_exposure_lists(self):
        units = get_xray_tool._XRAY_UNITS
        assert "All others" in units["exposure_lists"]
        assert "cash balances are excluded everywhere" in units["amounts"]
        assert "Treasury Bills" in units["weights"] and "Treasury Bills" in units["income.dividend_covered_weight"]
