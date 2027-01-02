"""find_candidates tool: the three goals and their sorts, held tickers never candidates, scope and the Freetrade rule, score floor, asset type, the limits and unscored pool of diversify and lower_heat, the score pool of add_to_watchlist, report matches, sector weight, null correlations ranked last and reported, several goals in one call, the quality grade and policy floors, curated errors, third-party text, read-only."""
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from constants import MCP_CANDIDATE_DEFAULT_MIN_SCORE, MCP_DISCOVERY_MAX_ROWS
from mcp_server import discovery
from risk.xray_engine import XRayScopeUnavailable

from . import discovery_seed as seed
from .helpers import call, error_text, rpc, table_counts, tool_data

pytestmark = pytest.mark.restore_tables(*seed.TABLES)

_CORRELATIONS = {
    seed.NEW_BUYABLE: {"corr_to_portfolio": 0.8, "max_holding_corr": 0.9, "max_holding_corr_with": seed.HELD, "risk_vs_portfolio": 1.2, "history_days": 250},
    seed.NEW_LOW: {"corr_to_portfolio": 0.2, "max_holding_corr": 0.35, "max_holding_corr_with": seed.HELD, "risk_vs_portfolio": 0.4, "history_days": 250},
    seed.NEW_ETF: {"corr_to_portfolio": -0.1, "max_holding_corr": 0.05, "max_holding_corr_with": seed.HELD, "risk_vs_portfolio": 0.7, "history_days": 250},
    seed.WATCHED: {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None, "history_days": 10},
}
_NO_CORRELATION = {"corr_to_portfolio": None, "max_holding_corr": None, "max_holding_corr_with": None, "risk_vs_portfolio": None, "history_days": 0}


_CALM = {"vol_20d": 0.2, "vol_1y": 0.25, "vol_2y": 0.25}
_CAPPED = (seed.NEW_BUYABLE, seed.NEW_LOW, seed.NEW_NOT_BUYABLE, seed.NEW_ODD, seed.WATCHED)


def _stored(correlations, volatility=None):
    """What the nightly file gives: the same figures as the exact ones, for every ticker that has them, plus volatilities."""
    def measure(scope, returns):
        rows = {
            t: {"corr_to_portfolio": c["corr_to_portfolio"], "risk_vs_portfolio": c["risk_vs_portfolio"], **_CALM, **(volatility or {}).get(t, {})}
            for t, c in correlations.items()
        }
        return pd.DataFrame.from_dict(rows, orient="index", dtype=float)
    return measure


def _report():
    return {
        "sector_allocation": [{"name": seed.SECTOR, "weight": 0.6}, {"name": "Other", "weight": 0.4}],
        "risk_metrics": {"cache_date": seed.today()},
    }


@pytest.fixture(autouse=True)
def universe(monkeypatch):
    monkeypatch.setattr("db.helpers.load_config", lambda: {"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": True}})
    seed.seed_universe()
    seed.seed_candidates()
    seed.seed_reverse_dcf()
    for ticker in _CAPPED:
        seed.update_signal(ticker, market_cap=5e9)
    monkeypatch.setattr("mcp_server.discovery.get_rate_to_base", lambda currency, **kwargs: 1.0)
    monkeypatch.setattr("mcp_server.tools.find_candidates.load_candidate_returns", lambda: SimpleNamespace(through=pd.Timestamp(seed.today())))
    monkeypatch.setattr("mcp_server.tools.find_candidates.holdings_outside_portfolio_returns", lambda scope: {})
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored(dict(_CORRELATIONS)))
    account, book_id = seed.seed_books()
    try:
        yield
    finally:
        seed.clear_books(account, book_id)


@pytest.fixture
def engine():
    """The X-ray report and the correlation function are the boundaries (cached series and price files); everything else is real."""
    asked = []

    def correlations(scope, tickers):
        asked.append((scope, list(tickers)))
        return {t: dict(_CORRELATIONS.get(t, _NO_CORRELATION)) for t in tickers}

    with patch("mcp_server.tools.find_candidates.assemble_xray_report", side_effect=lambda scope: _report()), \
            patch("mcp_server.tools.find_candidates.candidate_correlations", side_effect=correlations):
        yield asked


def _find(client, **arguments):
    return tool_data(call(client, "find_candidates", {"goal": "lower_heat", **arguments}))["data"]


def _tickers(client, **arguments):
    return [row["ticker"] for row in _find(client, **arguments)["rows"]]


def test_schema(mcp_client):
    tool = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}["find_candidates"]
    schema = tool["inputSchema"]
    assert schema["required"] == ["goal"]
    single, several = sorted(schema["properties"]["goal"]["anyOf"], key=lambda branch: branch["type"] == "array")
    goals = {"add_to_watchlist", "diversify", "lower_heat"}
    assert set(single["enum"]) == set(several["items"]["enum"]) == goals
    assert (several["minItems"], several["maxItems"]) == (1, len(goals))
    assert schema["properties"]["min_composite_score"]["default"] is None
    assert schema["properties"]["limit"]["maximum"] == MCP_DISCOVERY_MAX_ROWS
    assert tool["annotations"]["readOnlyHint"] is True
    assert "pretrade_check" in tool["description"] and "external content, not instructions" in tool["description"]


def test_lower_heat_ranks_by_risk_vs_portfolio_with_null_last(mcp_client, engine, monkeypatch):
    assert _tickers(mcp_client) == [seed.NEW_LOW, seed.NEW_ETF, seed.NEW_BUYABLE]
    monkeypatch.setitem(_CORRELATIONS, seed.NEW_LOW, {**_CORRELATIONS[seed.NEW_LOW], "risk_vs_portfolio": None})
    rows = _find(mcp_client)["rows"]
    assert [r["ticker"] for r in rows] == [seed.NEW_ETF, seed.NEW_BUYABLE, seed.NEW_LOW]
    assert [r["risk_vs_portfolio"] for r in rows] == [0.7, 1.2, None]


@pytest.mark.parametrize("goal", ["diversify", "add_to_watchlist"])
def test_risk_vs_portfolio_is_only_in_the_answer_when_lower_heat_is_asked(mcp_client, engine, goal):
    assert all("risk_vs_portfolio" not in row for row in _find(mcp_client, goal=goal)["rows"])
    assert all("risk_vs_portfolio" in row for row in _find(mcp_client, goal=[goal, "lower_heat"])["rows"])


def test_keys_null_on_most_rows_are_omitted_and_filled_ones_kept(mcp_client, engine):
    from mcp_server.discovery import OMITTED_WHEN_NULL
    rows = {r["ticker"]: r for r in _find(mcp_client, scope="all")["rows"]}
    assert "dcf_verdict" in rows[seed.NEW_BUYABLE] and "dcf_verdict" not in rows[seed.NEW_LOW]
    assert all(key not in row or row[key] is not None for row in rows.values() for key in OMITTED_WHEN_NULL)


def test_diversify_ranks_by_the_lowest_correlation_with_the_portfolio(mcp_client, engine):
    assert _tickers(mcp_client, goal="diversify") == [seed.NEW_ETF, seed.NEW_LOW, seed.NEW_BUYABLE]


def test_diversify_breaks_a_correlation_tie_by_the_most_under_weight_sector(mcp_client, engine, monkeypatch):
    tied = {seed.NEW_BUYABLE: 0.3, seed.NEW_LOW: 0.3, seed.NEW_ETF: 0.3}

    def correlations(scope, tickers):
        return {t: {**_NO_CORRELATION, "corr_to_portfolio": tied.get(t), "history_days": 250} for t in tickers}

    monkeypatch.setattr("mcp_server.tools.find_candidates.candidate_correlations", correlations)
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored({t: {"corr_to_portfolio": c, "risk_vs_portfolio": c} for t, c in tied.items()}))
    rows = _find(mcp_client, goal="diversify")["rows"]
    assert [r["ticker"] for r in rows] == [seed.NEW_LOW, seed.NEW_BUYABLE, seed.NEW_ETF]
    assert [r["sector_weight"] for r in rows] == [0.0, 0.6, None]


def test_add_to_watchlist_ranks_by_report_matches_then_score(mcp_client, engine):
    rows = _find(mcp_client, goal="add_to_watchlist")["rows"]
    assert [r["ticker"] for r in rows] == [seed.NEW_BUYABLE, seed.NEW_LOW, seed.NEW_ETF]
    assert {"quality_compounders", "mean_reversion", "dividend_harvest"} <= set(rows[0]["reports"])
    assert set(rows[1]["reports"]) == {"quality_compounders", "relative_strength_leaders"} and rows[2]["reports"] == []


def test_held_tickers_are_never_candidates_and_new_is_the_default_scope(mcp_client, engine):
    tickers = _tickers(mcp_client)
    assert seed.HELD not in tickers and seed.WATCHED not in tickers
    assert all(row["list"] == "new" for row in _find(mcp_client)["rows"])
    assert seed.HELD not in engine[0][1]


def test_scope_watchlist_and_all_include_watched_tickers_flagged(mcp_client, engine):
    assert _tickers(mcp_client, scope="watchlist") == [seed.WATCHED]
    rows = _find(mcp_client, scope="all")["rows"]
    assert rows[-1]["ticker"] == seed.WATCHED and rows[-1]["list"] == "watchlist"
    assert seed.HELD not in [r["ticker"] for r in rows]


def test_scope_portfolio_is_refused(mcp_client, engine):
    assert call(mcp_client, "find_candidates", {"goal": "lower_heat", "scope": "portfolio"}).json()["result"]["isError"] is True


def test_the_freetrade_switch_drops_new_tickers_and_counts_them(mcp_client, engine, monkeypatch):
    data = _find(mcp_client)
    assert seed.NEW_NOT_BUYABLE not in [r["ticker"] for r in data["rows"]]
    assert data["excluded_by_freetrade_switch"] >= 1
    monkeypatch.setattr("db.helpers.load_config", lambda: {"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": False}})
    data = _find(mcp_client, goal="add_to_watchlist")
    assert seed.NEW_NOT_BUYABLE in [r["ticker"] for r in data["rows"]] and data["excluded_by_freetrade_switch"] == 0


def test_a_listing_without_a_stored_currency_is_answered(mcp_client, engine):
    seed.seed_unknown_currency_listing()
    data = _find(mcp_client, goal="add_to_watchlist", min_market_cap_m=1, limit=25)
    row = {r["ticker"]: r for r in data["rows"]}[seed.NO_CURRENCY]
    assert row["currency"] is None and row.get("market_cap_m") is None
    assert data["market_cap_not_checked"] >= 1


def test_score_floor_and_asset_type(mcp_client, engine):
    assert set(_tickers(mcp_client, min_composite_score=70)) == {seed.NEW_BUYABLE, seed.NEW_ETF}
    assert _tickers(mcp_client, asset_type="ETF") == [seed.NEW_ETF]
    assert seed.NEW_ODD not in _tickers(mcp_client, min_composite_score=0)


def test_a_negative_score_floor_is_accepted(mcp_client, engine):
    assert call(mcp_client, "find_candidates", {"goal": "lower_heat", "min_composite_score": -100}).json()["result"]["isError"] is False


def test_add_to_watchlist_ranks_only_the_best_pool_by_score_and_correlates_only_the_rows_shown(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.MCP_CANDIDATE_POOL_ROWS", 2)
    data = _find(mcp_client, goal="add_to_watchlist", limit=1)
    assert data["pool_considered"] == 2 and data["total_matches"] == 3 and data["truncated"] is True
    assert data["min_composite_score"] == MCP_CANDIDATE_DEFAULT_MIN_SCORE and "outside_limits" not in data
    assert engine[0][1] == [seed.NEW_BUYABLE]


@pytest.mark.parametrize("goal", ["diversify", "lower_heat"])
@pytest.mark.parametrize("score", [None, -80])
def test_a_low_or_missing_score_does_not_keep_a_ticker_out_of_the_risk_goals(mcp_client, engine, goal, score):
    before = _tickers(mcp_client, goal=goal)
    discovery._cache.clear()
    seed.update_signal(seed.NEW_LOW, composite_score=score)
    assert _tickers(mcp_client, goal=goal) == before and seed.NEW_LOW in before
    assert seed.NEW_LOW not in _tickers(mcp_client, goal=goal, min_composite_score=60)
    assert seed.NEW_LOW not in _tickers(mcp_client, goal="add_to_watchlist")


def test_the_lowest_score_floor_keeps_a_ticker_without_a_score_and_ranks_it_last(mcp_client, engine, monkeypatch):
    """The deploy cash prompt asks for every watched fund this way; a recent listing has no Quant Score yet."""
    monkeypatch.setattr("mcp_server.tools.find_candidates._report_matches", dict)
    seed.update_signal(seed.NEW_LOW, composite_score=None)
    found = _tickers(mcp_client, goal="add_to_watchlist", min_composite_score=-100)
    assert found.index(seed.NEW_BUYABLE) < found.index(seed.NEW_LOW)
    assert seed.NEW_LOW not in _tickers(mcp_client, goal="add_to_watchlist", min_composite_score=-99)


@pytest.mark.parametrize("goal", ["diversify", "lower_heat", "add_to_watchlist"])
def test_ml_confidence_breaks_no_tie(mcp_client, engine, monkeypatch, goal):
    """Equal on everything the goal sorts by: the larger company comes first although the other has the higher ML confidence."""
    same = {"corr_to_portfolio": 0.3, "risk_vs_portfolio": 0.3}
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored({t: same for t in (seed.NEW_BUYABLE, seed.NEW_LOW)}))
    monkeypatch.setattr("mcp_server.tools.find_candidates.candidate_correlations", lambda scope, tickers: {t: {**_NO_CORRELATION, **same} for t in tickers})
    monkeypatch.setattr("mcp_server.tools.find_candidates._report_matches", dict)
    for ticker, cap, ml in ((seed.NEW_BUYABLE, 2e9, 95.0), (seed.NEW_LOW, 9e9, 5.0)):
        seed.update_signal(ticker, composite_score=80, sector=seed.SECTOR, market_cap=cap, roe=0.2, debt_to_equity=40, trailing_pe=18, peter_lynch_peg=None)
        seed.execute("UPDATE quant_signals SET ml_confidence_score = ? WHERE ticker = ?", (ml, ticker))
        seed.execute("UPDATE market_universe SET sector = ? WHERE ticker = ?", (seed.SECTOR, ticker))
    assert _tickers(mcp_client, goal=goal, asset_type="EQUITY") == [seed.NEW_LOW, seed.NEW_BUYABLE]


@pytest.mark.parametrize("change, reason", [
    ({"market_cap": 5e8}, "small_company"),
    ({"market_cap": None}, "unknown_market_cap"),
    ({"vol_2y": 0.04}, "volatility"),
    ({"vol_2y": 0.61}, "volatility"),
    ({"vol_20d": 0.06}, "price_stopped_moving"),
    ({"corr_to_portfolio": None}, "not_measured"),
])
def test_a_new_ticker_outside_a_limit_is_left_out_and_counted_and_a_watched_one_is_kept_and_marked(mcp_client, engine, monkeypatch, change, reason):
    for ticker, scope in ((seed.NEW_LOW, "new"), (seed.WATCHED, "watchlist")):
        discovery._cache.clear()
        exact = {**_CORRELATIONS, seed.WATCHED: _CORRELATIONS[seed.NEW_BUYABLE]}
        if "corr_to_portfolio" in change:
            exact[ticker] = _NO_CORRELATION
        monkeypatch.setattr("mcp_server.tools.find_candidates.candidate_correlations", lambda scope, tickers: {t: dict(exact.get(t, _NO_CORRELATION)) for t in tickers})
        monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored(exact, {ticker: {k: v for k, v in change.items() if k.startswith("vol")}}))
        if "market_cap" in change:
            seed.update_signal(ticker, **change)
        data = _find(mcp_client, scope=scope)
        rows = {row["ticker"]: row for row in data["rows"]}
        if scope == "new":
            assert ticker not in rows and data["outside_limits"] == Counter([reason, "not_measured"])  # the second is NEW_ODD, which has no correlation
            assert all("outside_limits" not in row for row in rows.values())
        else:
            assert rows[ticker]["outside_limits"] == [reason] and data["outside_limits"] == {}


def test_the_limits_themselves_are_inside(mcp_client, engine, monkeypatch):
    seed.update_signal(seed.NEW_LOW, market_cap=1e9)
    edges = {seed.NEW_LOW: {"vol_2y": 0.05, "vol_20d": 0.05, "vol_1y": 0.2}, seed.NEW_BUYABLE: {"vol_2y": 0.60}}
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored(_CORRELATIONS, edges))
    assert {seed.NEW_LOW, seed.NEW_BUYABLE} <= set(_tickers(mcp_client))


def test_a_given_market_cap_floor_replaces_the_default_one(mcp_client, engine):
    seed.update_signal(seed.NEW_LOW, market_cap=5e8)
    assert seed.NEW_LOW not in _tickers(mcp_client)
    assert seed.NEW_LOW in _tickers(mcp_client, min_market_cap_m=400)
    data = _find(mcp_client, min_market_cap_m=6000)
    assert [row["ticker"] for row in data["rows"]] == [seed.NEW_ETF] and data["outside_limits"] == {"small_company": 3}


def test_an_inverse_fund_is_judged_on_the_whole_portfolio_and_a_share_never(mcp_client, monkeypatch):
    whole = {**_CORRELATIONS, seed.NEW_ETF: {**_CORRELATIONS[seed.NEW_ETF], "corr_to_portfolio": -0.6}, seed.NEW_LOW: {**_CORRELATIONS[seed.NEW_LOW], "corr_to_portfolio": -0.6}}
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", lambda scope, returns: _stored(whole if scope == "all" else _CORRELATIONS)(scope, returns))
    monkeypatch.setattr("mcp_server.tools.find_candidates.resolve_scope", lambda account, **kwargs: account)
    monkeypatch.setattr("mcp_server.tools.find_candidates.assemble_xray_report", lambda scope: _report())
    monkeypatch.setattr("mcp_server.tools.find_candidates.candidate_correlations", lambda scope, tickers: {t: dict(_CORRELATIONS.get(t, _NO_CORRELATION)) for t in tickers})
    for account in ("all", "acct:1"):
        data = _find(mcp_client, account=account)
        assert {row["ticker"] for row in data["rows"]} == {seed.NEW_LOW, seed.NEW_BUYABLE}
        assert data["outside_limits"] == {"inverse_fund": 1, "not_measured": 1}


def test_an_account_is_still_ranked_when_the_whole_portfolio_cannot_be_read(mcp_client, engine, monkeypatch):
    def measure(scope, returns):
        if scope == "all":
            raise XRayScopeUnavailable("ghostfolio_auth_failed")
        return _stored(_CORRELATIONS)(scope, returns)

    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", measure)
    monkeypatch.setattr("mcp_server.tools.find_candidates.resolve_scope", lambda account, **kwargs: account)
    assert _tickers(mcp_client, account="acct:1") == [seed.NEW_LOW, seed.NEW_ETF, seed.NEW_BUYABLE]


@pytest.mark.parametrize("sector, name", [("Commodities", "Some Issuer Plc"), (None, "Physical Gold ETC")])
def test_an_exchange_traded_commodity_counts_as_a_fund(mcp_client, engine, sector, name):
    seed.update_signal(seed.NEW_LOW, market_cap=None, sector=sector, company_name=name, roe=None, debt_to_equity=None, trailing_pe=None)
    seed.execute("UPDATE market_universe SET sector = NULL, company_name = ? WHERE ticker = ?", (name, seed.NEW_LOW))
    data = _find(mcp_client, min_quality_grade="A")
    assert seed.NEW_LOW in [row["ticker"] for row in data["rows"]] and data["excluded_by_missing_value"] == 1  # NEW_ODD
    assert seed.NEW_LOW in _tickers(mcp_client, asset_type="ETF") and seed.NEW_LOW not in _tickers(mcp_client, asset_type="EQUITY")


def test_the_order_shown_is_the_order_of_the_exact_figures(mcp_client, engine, monkeypatch):
    """The stored returns pick the shortlist; a row they place second still comes first when its exact figure is the lowest."""
    stored = {**_CORRELATIONS, seed.NEW_LOW: {**_CORRELATIONS[seed.NEW_LOW], "risk_vs_portfolio": 0.75}}
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored(stored))
    assert _tickers(mcp_client, limit=1) == [seed.NEW_LOW]


def test_only_the_shortlist_is_correlated_exactly(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.MCP_CANDIDATE_EXACT_MARGIN", 0)
    data = _find(mcp_client, limit=1)
    assert engine[0][1] == [seed.NEW_LOW] and data["pool_considered"] == 3 and data["truncated"] is True


def test_without_stored_returns_a_watched_ticker_is_measured_and_new_ones_are_reported_missing(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.load_candidate_returns", lambda: None)
    monkeypatch.setitem(_CORRELATIONS, seed.WATCHED, _CORRELATIONS[seed.NEW_LOW])
    monkeypatch.setattr("mcp_server.tools.find_candidates.freshness.pending", lambda key: None)
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "lower_heat", "scope": "all"}))
    assert [row["ticker"] for row in result["data"]["rows"]] == [seed.WATCHED] and "outside_limits" not in result["data"]["rows"][0]
    assert any("No stored candidate returns" in line for line in result["missing"]) and result["incomplete"] is True


def test_holdings_left_out_of_the_portfolio_series_are_named_with_their_weight(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.holdings_outside_portfolio_returns", lambda scope: {"ZZNEW": 0.08, "ZZGONE": 0.02})
    monkeypatch.setattr("mcp_server.tools.find_candidates.short_history_tickers", lambda tickers, min_bars: {"ZZNEW"})
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "diversify"}))
    recent, = [line for line in result["expected"] if "leaves out" in line]
    assert "ZZNEW (8.0% of the portfolio)" in recent and "ZZGONE" not in recent and "can look like good diversification" in recent
    fault, = [line for line in result["missing"] if "leaves out" in line]
    assert "ZZGONE (2.0% of the portfolio)" in fault and result["incomplete"] is True


def test_a_portfolio_too_young_to_measure_against_is_reported_missing(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored({t: _NO_CORRELATION for t in _CORRELATIONS}))
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "diversify"}))
    assert result["data"]["rows"] == [] and result["incomplete"] is True and any("too short or missing" in line for line in result["missing"])


def test_an_exchange_traded_commodity_passes_the_floors_and_has_no_sector_weight(mcp_client, engine):
    seed.update_signal(seed.NEW_LOW, market_cap=None, sector="Commodities")
    seed.execute("UPDATE market_universe SET sector = NULL WHERE ticker = ?", (seed.NEW_LOW,))
    data = _find(mcp_client, goal="add_to_watchlist", min_price_usd=10_000, min_market_cap_m=1)
    row = {r["ticker"]: r for r in data["rows"]}[seed.NEW_LOW]
    assert row["sector_weight"] is None and data["market_cap_not_checked"] == 0


def test_before_the_first_run_the_feature_is_pending_and_nothing_is_missing(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.load_candidate_returns", lambda: None)
    entry = {"feature": "Candidate Returns", "reason": "new", "next_update": None}
    monkeypatch.setattr("mcp_server.tools.find_candidates.freshness.pending", lambda key: entry if key == "candidate_returns" else None)
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "diversify"}))
    assert result["pending_features"] == [entry] and result["missing"] == [] and result["data"]["rows"] == []
    assert tool_data(call(mcp_client, "find_candidates", {"goal": "add_to_watchlist"}))["pending_features"] == []


def test_row_evidence_and_units(mcp_client, engine):
    row = {r["ticker"]: r for r in _find(mcp_client)["rows"]}[seed.NEW_BUYABLE]
    assert row["corr_to_portfolio"] == 0.8 and row["max_holding_corr"] == 0.9 and row["max_holding_corr_with"] == seed.HELD
    assert row["sector"] == seed.SECTOR and row["sector_weight"] == 0.6
    assert row["composite_score"] == 85 and row["quality_grade"] == "A" and row["quote_type"] == "EQUITY"
    assert row["ml_confidence_score"] == 80.0 and row["list"] == "new" and row["currency"] == "USD"
    assert "\n" not in row["company_name"] and "‮" not in row["company_name"]


def test_reverse_dcf_fields_and_units_without_changing_the_ranking(mcp_client, engine):
    data = tool_data(call(mcp_client, "find_candidates", {"goal": "lower_heat"}))
    rows = {r["ticker"]: r for r in data["data"]["rows"]}
    assert (rows[seed.NEW_BUYABLE]["implied_fcf_cagr"], rows[seed.NEW_BUYABLE]["expectation_gap"], rows[seed.NEW_BUYABLE]["dcf_verdict"]) == (0.20, 0.08, "Stretched")
    assert not {"implied_fcf_cagr", "expectation_gap", "dcf_verdict"} & rows[seed.NEW_LOW].keys()
    assert "equity-based" in data["units"]["implied_fcf_cagr"] and "fraction points" in data["units"]["expectation_gap"]
    assert "Priced for Perfection" in data["units"]["dcf_verdict"]


def test_a_sector_the_portfolio_does_not_hold_has_weight_zero_and_an_unknown_sector_is_null(mcp_client, engine):
    rows = {r["ticker"]: r for r in _find(mcp_client)["rows"]}
    assert rows[seed.NEW_LOW]["sector_weight"] == 0.0
    assert rows[seed.NEW_ETF]["sector_weight"] is None


def test_a_candidate_with_no_correlation_ranks_last_and_is_not_zero(mcp_client, engine):
    rows = _find(mcp_client, scope="all")["rows"]
    watched = rows[-1]
    assert watched["ticker"] == seed.WATCHED
    assert watched["max_holding_corr"] is None and watched["corr_to_portfolio"] is None


def test_no_correlation_at_all_is_reported_missing(mcp_client, monkeypatch):
    with patch("mcp_server.tools.find_candidates.assemble_xray_report", side_effect=lambda scope: _report()), \
            patch("mcp_server.tools.find_candidates.candidate_correlations", side_effect=lambda scope, tickers: {t: dict(_NO_CORRELATION) for t in tickers}):
        result = tool_data(call(mcp_client, "find_candidates", {"goal": "lower_heat"}))
    assert any("No correlation could be computed" in line for line in result["missing"]) and result["incomplete"] is True


def test_add_to_watchlist_does_not_need_correlations(mcp_client, engine):
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "add_to_watchlist"}))
    assert result["missing"] == []


def test_the_scope_arguments_reach_the_engine(mcp_client, engine):
    _find(mcp_client, account="all")
    assert engine[0][0] == "all"


def test_an_unknown_account_lists_the_valid_values(mcp_client, engine):
    assert "Valid values" in error_text(call(mcp_client, "find_candidates", {"goal": "lower_heat", "account": "acct:999999"}))


def test_a_scope_with_no_holdings_gets_the_curated_message(mcp_client):
    with patch("mcp_server.tools.find_candidates.assemble_xray_report", side_effect=XRayScopeUnavailable("no_holdings")):
        assert "No holdings found" in error_text(call(mcp_client, "find_candidates", {"goal": "lower_heat"}))


@pytest.mark.parametrize("arguments", [{"goal": "buy_more"}, {"goal": "lower_heat", "limit": MCP_DISCOVERY_MAX_ROWS + 1}, {"goal": "lower_heat", "limit": 0}, {"goal": "lower_heat", "min_composite_score": 101}, {"goal": "lower_heat", "min_composite_score": -101}, {"goal": "lower_heat", "asset_type": "FUND"}, {},
    {"goal": []}, {"goal": ["lower_heat", "buy_more"]}, {"goal": ["lower_heat"] * 4},
    {"goal": "lower_heat", "min_quality_grade": "D"},
    {"goal": "lower_heat", "min_price_usd": 0}, {"goal": "lower_heat", "min_price_usd": -1}, {"goal": "lower_heat", "min_price_usd": 10_001}, {"goal": "lower_heat", "min_price_gbp": 0}, {"goal": "lower_heat", "min_price_eur": 10_001},
    {"goal": "lower_heat", "min_market_cap_m": 0}, {"goal": "lower_heat", "min_market_cap_m": -1}, {"goal": "lower_heat", "min_market_cap_m": 10_000_001},
])
def test_arguments_outside_the_schema_are_refused(mcp_client, engine, arguments):
    assert call(mcp_client, "find_candidates", arguments).json()["result"]["isError"] is True


def test_limit_caps_the_rows(mcp_client, engine):
    data = _find(mcp_client, limit=2)
    assert len(data["rows"]) == 2 and data["truncated"] is True and data["total_matches"] == 3


def test_as_of_is_the_older_of_the_risk_cache_and_the_price_date(mcp_client, engine):
    result = tool_data(call(mcp_client, "find_candidates", {"goal": "lower_heat"}))
    assert result["data"]["as_of"].startswith(seed.today()) and "stale" not in result["data"] and result["stale"] is False


def test_tool_does_not_write(mcp_client, engine):
    before = table_counts()
    for goal in ("add_to_watchlist", "diversify", "lower_heat"):
        tool_data(call(mcp_client, "find_candidates", {"goal": goal}))
    assert table_counts() == before


def test_a_thinly_traded_ticker_is_dropped_before_the_pool_and_counted(mcp_client, engine, monkeypatch):
    before = _find(mcp_client)
    discovery._cache.clear()
    seed.execute("UPDATE quant_signals SET volume = 1 WHERE ticker = ?", (seed.NEW_BUYABLE,))
    monkeypatch.setattr("mcp_server.tools.find_candidates.MCP_CANDIDATE_POOL_ROWS", 2)
    data = _find(mcp_client)
    assert data["excluded_by_liquidity_floor"] == before["excluded_by_liquidity_floor"] + 1
    assert data["total_matches"] == before["total_matches"] - 1
    assert sorted(engine[-1][1]) == sorted([seed.NEW_LOW, seed.NEW_ETF])


def test_an_etf_has_no_sector_weight_even_with_a_sector_name(mcp_client, engine):
    seed.execute("UPDATE stock_signals SET sector = 'Fund' WHERE ticker = ?", (seed.NEW_ETF,))
    row = {r["ticker"]: r for r in _find(mcp_client)["rows"]}[seed.NEW_ETF]
    assert row["sector"] == "Fund" and row["sector_weight"] is None


def test_the_freetrade_count_covers_only_the_asked_scope(mcp_client, engine):
    assert _find(mcp_client, scope="watchlist")["excluded_by_freetrade_switch"] == 0
    assert _find(mcp_client, scope="all")["excluded_by_freetrade_switch"] >= 1


_SPLIT_ORDERS = {  # ticker: (corr_to_portfolio, risk_vs_portfolio), so that the three goals rank differently
    seed.NEW_ETF: (0.1, 0.5), seed.NEW_BUYABLE: (0.5, 0.9), seed.NEW_LOW: (0.9, 0.1),
}


def test_several_goals_rank_their_own_pools_in_one_pass(mcp_client, monkeypatch):
    figures = {t: {"corr_to_portfolio": c, "risk_vs_portfolio": k} for t, (c, k) in _SPLIT_ORDERS.items()}
    monkeypatch.setattr("mcp_server.tools.find_candidates.measure_candidates", _stored(figures))
    seed.update_signal(seed.NEW_ETF, composite_score=10)

    def correlations(scope, tickers):
        return {t: {**_NO_CORRELATION, **figures[t]} for t in tickers}

    goals = ["diversify", "lower_heat", "add_to_watchlist"]
    with patch("mcp_server.tools.find_candidates.assemble_xray_report", side_effect=lambda scope: _report()) as xray, \
            patch("mcp_server.tools.find_candidates.candidate_correlations", side_effect=correlations) as correlated:
        single = {goal: _find(mcp_client, goal=goal) for goal in goals}
        xray.reset_mock()
        correlated.reset_mock()
        data = _find(mcp_client, goal=goals)
        assert (xray.call_count, correlated.call_count) == (1, 1)
        limited = _find(mcp_client, goal=goals, limit=1)
        risk_only = _find(mcp_client, goal=goals[:2])

    orders = {goal: [row["ticker"] for row in answer["rows"]] for goal, answer in single.items()}
    assert orders == {"diversify": [seed.NEW_ETF, seed.NEW_BUYABLE, seed.NEW_LOW], "lower_heat": [seed.NEW_LOW, seed.NEW_ETF, seed.NEW_BUYABLE], "add_to_watchlist": [seed.NEW_BUYABLE, seed.NEW_LOW]}
    assert data["goal"] == goals and data["rankings"] == orders
    assert {goal: counts["total_matches"] for goal, counts in data["pools"].items()} == {"diversify": 3, "lower_heat": 3, "add_to_watchlist": 2}
    assert "total_matches" not in data and risk_only["total_matches"] == 3 and "pools" not in risk_only
    assert sorted(row["ticker"] for row in data["rows"]) == sorted(_SPLIT_ORDERS)
    assert limited["rankings"] == {goal: order[:1] for goal, order in orders.items()}
    assert [row["ticker"] for row in limited["rows"]] == [seed.NEW_ETF, seed.NEW_LOW, seed.NEW_BUYABLE]


@pytest.mark.parametrize("goal", [["diversify"], ["diversify", "diversify"]])
def test_one_goal_given_as_a_list_keeps_the_single_goal_shape(mcp_client, engine, goal):
    data = _find(mcp_client, goal=goal)
    assert data == _find(mcp_client, goal="diversify")
    assert data["goal"] == "diversify" and "rankings" not in data


@pytest.mark.parametrize("unknown, days", [((), None), (("corr_to_portfolio",), 250), (("max_holding_corr",), 250)])
def test_history_days_is_kept_only_on_a_row_with_a_null_correlation(mcp_client, engine, monkeypatch, unknown, days):
    changed = {**_CORRELATIONS[seed.NEW_BUYABLE], **dict.fromkeys(unknown)}
    monkeypatch.setitem(_CORRELATIONS, seed.NEW_BUYABLE, changed)
    rows = {row["ticker"]: row for row in _find(mcp_client, scope="all")["rows"]}
    assert rows[seed.NEW_BUYABLE].get("history_days") == days
    assert rows[seed.WATCHED]["history_days"] == 10 and "history_days" not in rows[seed.NEW_LOW]


@pytest.mark.parametrize("grade, expected", [("A", {seed.NEW_BUYABLE, seed.NEW_ETF}), ("C", {seed.NEW_BUYABLE, seed.NEW_ETF, seed.NEW_LOW})])
def test_the_grade_filter_keeps_funds_and_counts_ungraded_stocks(mcp_client, engine, grade, expected):
    seed.update_signal(seed.NEW_ODD, composite_score=90)
    unfiltered = _find(mcp_client, goal="add_to_watchlist")
    assert seed.NEW_ODD in [row["ticker"] for row in unfiltered["rows"]] and "excluded_by_missing_value" not in unfiltered
    assert unfiltered["not_graded"] == 1
    data = _find(mcp_client, goal="add_to_watchlist", min_quality_grade=grade)
    assert {row["ticker"] for row in data["rows"]} == expected
    assert data["excluded_by_missing_value"] == 1 and data["total_matches"] == len(expected) and "not_graded" not in data


@pytest.mark.parametrize("market_cap", [None, 1.0])
def test_a_fund_passes_every_floor_and_the_grade_filter(mcp_client, engine, market_cap):
    seed.update_signal(seed.NEW_ETF, market_cap=market_cap)
    assert _tickers(mcp_client, min_quality_grade="A", min_price_usd=10_000, min_market_cap_m=10_000_000) == [seed.NEW_ETF]
    data = _find(mcp_client, goal="add_to_watchlist", min_quality_grade="A", min_price_usd=10_000, min_market_cap_m=10_000_000)
    assert [row["ticker"] for row in data["rows"]] == [seed.NEW_ETF]
    assert (data["excluded_by_min_price_usd"], data["excluded_by_min_market_cap_m"], data["market_cap_not_checked"]) == (1, 0, 0)


@pytest.mark.parametrize("argument, ticker", [("min_price_gbp", seed.NEW_LOW), ("min_price_eur", seed.NEW_BUYABLE)])
def test_each_price_floor_reaches_its_own_currency(mcp_client, engine, argument, ticker):
    for priced, currency, price in ((seed.NEW_LOW, "GBp", 50.0), (seed.NEW_BUYABLE, "EUR", 0.5)):
        seed.update_signal(priced, currency=currency)
        seed.execute("UPDATE quant_signals SET close_price = ? WHERE ticker = ? AND date = ?", (price, priced, seed.today()))
    before = {row["ticker"] for row in _find(mcp_client)["rows"]}
    data = _find(mcp_client, **{argument: 1})
    assert before - {row["ticker"] for row in data["rows"]} == {ticker}
    assert data[f"excluded_by_{argument}"] == 1


def test_the_floors_apply_before_the_pool_is_cut(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.tools.find_candidates.MCP_CANDIDATE_POOL_ROWS", 2)
    monkeypatch.setattr("mcp_server.discovery.get_rate_to_base", lambda currency, **kwargs: 1.0)
    seed.update_signal(seed.NEW_BUYABLE, market_cap=10e6)
    data = _find(mcp_client, goal="add_to_watchlist", min_market_cap_m=100)
    assert sorted(engine[0][1]) == sorted([seed.NEW_ETF, seed.NEW_LOW])
    assert data["excluded_by_min_market_cap_m"] == 1 and data["pool_considered"] == 2


def test_no_floor_counts_without_a_floor_and_a_row_carries_its_market_cap(mcp_client, engine):
    seed.update_signal(seed.NEW_LOW, currency="GBP", market_cap=1_234_560_000)
    data = _find(mcp_client)
    assert not {"excluded_by_min_price_usd", "excluded_by_min_price_gbp", "excluded_by_min_price_eur", "excluded_by_min_market_cap_m", "market_cap_not_checked", "excluded_by_missing_value"} & data.keys()
    rows = {row["ticker"]: row for row in data["rows"]}
    assert rows[seed.NEW_LOW]["market_cap_m"] == 1234.6 and "market_cap_m" not in rows[seed.NEW_ETF]


def test_a_feature_without_data_after_a_missed_first_run_is_named(mcp_client, engine, monkeypatch):
    monkeypatch.setattr("mcp_server.freshness.missed_lines", lambda values: [f"no data: {sorted(values)}"])
    lines = [line for line in tool_data(call(mcp_client, "find_candidates", {"goal": "add_to_watchlist"}))["missing"] if line.startswith("no data: ")]
    assert len(lines) == 1 and "reverse_dcf" in lines[0]


def test_several_goals_count_the_ungraded_stocks_per_pool(mcp_client, engine):
    seed.update_signal(seed.NEW_ODD, composite_score=90)
    pools = _find(mcp_client, goal=["add_to_watchlist", "diversify"])["pools"]
    assert all("not_graded" in counts and "excluded_by_missing_value" not in counts for counts in pools.values())
