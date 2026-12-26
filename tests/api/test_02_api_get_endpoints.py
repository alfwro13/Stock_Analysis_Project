"""
tests/api/test_02_api_get_endpoints.py  ── API GET ENDPOINTS

Verifies that every GET endpoint in the application:
  1. Returns HTTP 200 (not a crash / 500 Internal Server Error)
  2. Returns valid JSON (not garbled output)
  3. Contains the expected top-level keys in its response

Tests use the session-scoped TestClient from conftest.py which runs against
the temp database.  No live network calls are made.

All "trigger" POST endpoints are tested separately in test_03_*.
"""

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

pytestmark = [pytest.mark.restore_tables("watchlist_target_changes", "account_transactions", "freetrade_listings", "macro_regimes", "market_pulse_cache", "market_regimes", "scheduler_run_history", "stock_signals", "system_notifications", "treasury_auction_results", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]



# ── helpers ───────────────────────────────────────────────────────────────────

def _json(resp) -> dict:
    """Parse response body as JSON, raise a clear error if it fails."""
    try:
        return resp.json()
    except Exception as exc:
        raise AssertionError(
            f"Response body is not valid JSON.\n"
            f"Status: {resp.status_code}\n"
            f"Body (first 500 chars): {resp.text[:500]}"
        ) from exc


# ── Notifications ─────────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_notifications_latest_returns_200(client):
    """GET /api/notifications/latest must return 200 with a notifications list."""
    resp = client.get("/api/notifications/latest")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "notifications" in data, f"Missing 'notifications' key in response: {data}"
    assert isinstance(data["notifications"], list), "'notifications' must be a list"


@pytest.mark.api
def test_get_workflow_monitor_status_returns_200(client):
    """GET /api/workflow-monitor/status must return nodes, edges and conflicts lists."""
    resp = client.get("/api/workflow-monitor/status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    for key in ("nodes", "edges", "conflicts"):
        assert isinstance(data[key], list), f"'{key}' must be a list"
    assert data["nodes"], "workflow graph must expose at least one job node"
    sample = data["nodes"][0]
    for key in ("id", "label", "category", "status", "produces", "consumes"):
        assert key in sample, f"node missing '{key}'"


@pytest.mark.api
def test_get_workflow_monitor_timeline_returns_expected_shape(client):
    """GET /api/workflow-monitor/timeline must return the window, ordering and the five timeline collections."""
    resp = client.get("/api/workflow-monitor/timeline?start=2026-11-23&days=3")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["window"]["start"] == "2026-11-23 00:00:00" and data["window"]["end"] == "2026-11-26 00:00:00"
    assert data["timezone"] and "lanes" not in data
    for key in ("jobs", "blocks", "bands", "runs", "dependencies", "ordering"):
        assert isinstance(data[key], list), f"'{key}' must be a list"
    for job in data["jobs"]:
        assert job["row"] in ("scheduled", "frequent")
        assert job["group"] in ("main", "linked", "lone", "frequent")
        assert {"frequency", "next_run", "next_run_end"} <= job.keys()
    for edge in data["ordering"]:
        assert isinstance(edge["against_flow"], bool) and "cycle" not in edge


@pytest.mark.api
def test_get_workflow_monitor_timeline_defaults_to_a_monday_window_reaching_a_week_past_now(client):
    data = _json(client.get("/api/workflow-monitor/timeline"))
    assert data["status"] == "success"
    fmt = "%Y-%m-%d %H:%M:%S"
    start = datetime.strptime(data["window"]["start"], fmt)
    end = datetime.strptime(data["window"]["end"], fmt)
    now = datetime.strptime(data["window"]["now"], fmt)
    assert start.weekday() == 0
    assert 7 <= (end - start).days <= 14
    assert end - now >= timedelta(days=7)


@pytest.mark.api
@pytest.mark.parametrize("query", ["days=0", "days=15", "days=abc", "start=not-a-date", "start=2026-13-45"])
def test_get_workflow_monitor_timeline_rejects_bad_parameters(client, query):
    assert client.get(f"/api/workflow-monitor/timeline?{query}").status_code == 422


@pytest.mark.api
def test_get_scheduler_job_runs_returns_history(client):
    from db import database

    conn = None
    try:
        conn = database.get_connection()
        conn.execute(
            "INSERT INTO scheduler_run_history "
            "(job_id, started_at, finished_at, duration_sec, trigger_source, status, error_detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "maintenance_job", "2026-01-01 10:00:00", "2026-01-01 10:00:05",
                5.0, "manual", "error", "test failure",
            ),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    resp = client.get("/api/system/scheduler-jobs/maintenance_job/runs")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["job_label"] == "Database & File Maintenance"
    assert data["runs"][0]["trigger_source"] == "manual"
    assert data["runs"][0]["error_detail"] == "test failure"
    assert data["runs"][0]["started_at_display"]


@pytest.mark.api
def test_get_scheduler_job_runs_rejects_unknown_job(client):
    resp = client.get("/api/system/scheduler-jobs/not-a-real-job/runs")
    assert resp.status_code == 404
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_get_notifications_with_last_id_filter(client):
    """GET /api/notifications/latest?last_id=9999 must return an empty list (no notifications above that ID)."""
    resp = client.get("/api/notifications/latest?last_id=9999999")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["notifications"] == [], "Expected empty list for very high last_id filter"


# ── Screener & Freshness ──────────────────────────────────────────────────────

@pytest.mark.api
def test_get_screener_data_returns_200(client):
    """GET /api/screener-data must return 200 with a data list (may be empty)."""
    resp = client.get("/api/screener-data")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "data" in data, f"Missing 'data' key in response: {data}"
    assert isinstance(data["data"], list), "'data' must be a list"


@pytest.mark.api
def test_get_freshness_returns_200(client):
    """GET /api/freshness must return 200 with model and price freshness fields."""
    resp = client.get("/api/freshness")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    expected_keys = {"model_state", "prices_state"}
    missing = expected_keys - set(data.keys())
    assert not missing, f"Response missing expected freshness keys: {missing}"


@pytest.mark.api
@pytest.mark.parametrize("today,expected", [
    (datetime(2026, 11, 7, 10, 0), "freshness-fresh"),
    (datetime(2026, 11, 9, 9, 0), "freshness-fresh"),
    (datetime(2026, 11, 11, 9, 0), "freshness-warn"),
    (datetime(2026, 11, 13, 9, 0), "freshness-stale"),
])
def test_freshness_prices_state_counts_trading_days_only(monkeypatch, today, expected):
    """A Friday bar stays green over the weekend and on Monday; only missed trading days turn it amber/red."""
    import api.routes
    import time_engine

    monkeypatch.setattr(api.routes, "get_latest_quant_date", lambda: "2026-11-06")
    monkeypatch.setattr(time_engine, "now_local", lambda: today)
    monkeypatch.setattr(time_engine, "_load_config", lambda: {"HOME_EXCHANGE": "LSE"})

    body = json.loads(api.routes.get_data_freshness().body)
    assert body["prices_date"] == "2026-11-06"
    assert body["prices_state"] == expected


# ── System Metrics ────────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_system_metrics_returns_200(client):
    """GET /api/system/metrics must return 200 with system diagnostic data."""
    resp = client.get("/api/system/metrics")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    body = _json(resp)
    assert isinstance(body, dict), "System metrics response must be a JSON object"
    assert "scheduler_last_runs" in body, "Missing 'scheduler_last_runs' key in system metrics"
    assert isinstance(body["scheduler_last_runs"], dict), "'scheduler_last_runs' must be a dict"


@pytest.mark.api
def test_get_system_metrics_includes_auction_job_keys(client):
    """The Master APScheduler Matrix keys its auction rows by job id, not config key — both must be present."""
    resp = client.get("/api/system/metrics")
    body = _json(resp)
    assert "macro_auction_job_am" in body["scheduler_last_runs"]
    assert "macro_auction_job_pm" in body["scheduler_last_runs"]


@pytest.mark.api
def test_get_system_metrics_reports_nextcloud_talk_counters(client):
    """The System Diagnostics Nextcloud Talk row reads today's sent/failed counters and a state of idle, ok or failing."""
    from db.database import get_connection, record_nextcloud_talk_attempt
    conn = get_connection()
    try:
        conn.execute("DELETE FROM nextcloud_talk_stats")
        conn.commit()
    finally:
        conn.close()
    try:
        idle = _json(client.get("/api/system/metrics"))["nextcloud_talk"]
        assert idle == {"sent": 0, "failed": 0, "state": "idle", "last_error": None}

        record_nextcloud_talk_attempt(True)
        record_nextcloud_talk_attempt(False, "HTTP 404")
        failing = _json(client.get("/api/system/metrics"))["nextcloud_talk"]
        assert failing == {"sent": 1, "failed": 1, "state": "failing", "last_error": "HTTP 404"}
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM nextcloud_talk_stats")
            conn.commit()
        finally:
            conn.close()


# ── Network / Settings ────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_network_status_returns_200(client):
    """GET /api/settings/network-status must return 200 with route and indicator fields."""
    resp = client.get("/api/settings/network-status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "route" in data, f"Missing 'route' in network status: {data}"
    assert "indicator" in data, f"Missing 'indicator' in network status: {data}"
    assert "routing_mode" in data, f"Missing 'routing_mode' in network status: {data}"


@pytest.mark.api
def test_get_data_source_stats_returns_200(client):
    """GET /api/data-sources/yahoo/stats must return 200 with rows list."""
    resp = client.get("/api/data-sources/yahoo/stats")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["source"] == "yahoo"
    assert isinstance(data["rows"], list)


@pytest.mark.api
def test_get_data_source_stats_unknown_source_is_404(client):
    assert client.get("/api/data-sources/nosuch/stats").status_code == 404
    assert client.get("/api/data-sources/nosuch/stats/2026-07-01").status_code == 404


@pytest.mark.api
def test_get_data_source_stats_detail_returns_200(client):
    """GET /api/data-sources/{source}/stats/{date} must return 200 with buckets/job_labels/series."""
    resp = client.get("/api/data-sources/yahoo/stats/2026-07-01")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["date"] == "2026-07-01"
    assert len(data["buckets"]) == 96
    assert isinstance(data["job_labels"], list)
    assert isinstance(data["series"], dict)
    assert len(data["errors_by_bucket"]) == 96
    assert len(data["lib_logged_errors_by_bucket"]) == 96


@pytest.mark.api
def test_get_data_source_stats_detail_rejects_bad_date(client):
    resp = client.get("/api/data-sources/yahoo/stats/not-a-date")
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}"
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_get_data_source_stats_detail_reflects_call_log_rows(client):
    from db import database as db
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT INTO data_source_call_log (call_time, date, source, interface, status, job_id, action_context) "
            "VALUES ('2026-07-02 09:05:00', '2026-07-02', 'yahoo', 'ipv4', 'ok', 'quant_analysis_job', 'Ticker Info: AAPL')"
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/api/data-sources/yahoo/stats/2026-07-02")
    data = _json(resp)
    assert data["job_labels"], f"Expected at least one job label: {data}"
    total_calls = sum(sum(v) for v in data["series"].values())
    assert total_calls == 1
    assert sum(data["errors_by_bucket"]) == 0


@pytest.mark.api
def test_get_data_source_stats_detail_counts_non_ok_statuses_as_errors_and_stays_per_source(client):
    from db import database as db
    conn = db.get_connection()
    try:
        for source, status in (("lsedata", "rate_limited"), ("lsedata", "failed"), ("lsedata", "ok"), ("finviz", "failed")):
            conn.execute(
                "INSERT INTO data_source_call_log (call_time, date, source, interface, status, job_id, lib_logged_errors) "
                "VALUES ('2026-07-03 09:05:00', '2026-07-03', ?, 'ipv4', ?, NULL, 2)", (source, status))
        conn.commit()
    finally:
        conn.close()
    data = _json(client.get("/api/data-sources/lsedata/stats/2026-07-03"))
    assert sum(sum(v) for v in data["series"].values()) == 3
    assert sum(data["errors_by_bucket"]) == 2
    assert sum(data["lib_logged_errors_by_bucket"]) == 6
    assert "Manual / On-Demand" in data["job_labels"]


# ── Market Status (Home Assistant) ────────────────────────────────────────────

@pytest.mark.api
def test_get_market_status_returns_200_with_expected_keys(client):
    """GET /api/system/market-status must return 200 with the four status fields."""
    resp = client.get("/api/system/market-status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    for key in ("us_market_open", "uk_market_open", "yahoo_ok", "system_ok"):
        assert key in data, f"Missing '{key}' in market-status response: {data}"


@pytest.mark.api
def test_get_market_status_reflects_trading_session_true(client):
    with patch("api.routes_system.is_exchange_open", side_effect=lambda exchange: exchange == "NYSE"):
        resp = client.get("/api/system/market-status")
    data = _json(resp)
    assert data["us_market_open"] is True
    assert data["uk_market_open"] is False


@pytest.mark.api
def test_get_market_status_reflects_trading_session_false(client):
    with patch("api.routes_system.is_exchange_open", return_value=False):
        resp = client.get("/api/system/market-status")
    data = _json(resp)
    assert data["us_market_open"] is False
    assert data["uk_market_open"] is False


@pytest.mark.api
def test_get_market_status_self_triggers_refresh_for_stale_proxy_tickers(client):
    """Regression test: without this, a caller that only ever polls market-status (e.g. Home
    Assistant, with no browser dashboard open to drive /api/market-pulse's own polling) would
    never populate market_state at all, and us_market_open/uk_market_open would silently fall
    back to the naive weekday/hours heuristic forever."""
    with patch("api.routes_system.proxy_tickers_needing_refresh", return_value=["^GSPC", "^FTSE"]), \
         patch("api.routes_system.markets_engine.registry_lookup_tickers", return_value=[]), \
         patch("api.routes_system.registry_tickers_needing_refresh", return_value=[]), \
         patch("api.routes_system.fetch_and_save_pulse") as mock_fetch:
        resp = client.get("/api/system/market-status")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert set(mock_fetch.call_args[0][0]) == {"^GSPC", "^FTSE"}


@pytest.mark.api
def test_get_market_status_does_not_trigger_refresh_when_proxies_fresh(client):
    with patch("api.routes_system.proxy_tickers_needing_refresh", return_value=[]), \
         patch("api.routes_system.markets_engine.registry_lookup_tickers", return_value=[]), \
         patch("api.routes_system.registry_tickers_needing_refresh", return_value=[]), \
         patch("api.routes_system.fetch_and_save_pulse") as mock_fetch:
        resp = client.get("/api/system/market-status")
    assert resp.status_code == 200
    mock_fetch.assert_not_called()


@pytest.mark.api
def test_get_market_status_self_triggers_refresh_for_stale_registry_tickers(client):
    """Home Assistant's coordinator poll of this endpoint is now the only reliable background
    warm-up for the Markets registry on installs that never press "Refresh Data" and never have
    /markets open in a browser tab — added 2026-07-10 after tiles were observed showing stale
    ("crossed over") data on cold visits."""
    with patch("api.routes_system.proxy_tickers_needing_refresh", return_value=[]), \
         patch("api.routes_system.markets_engine.registry_lookup_tickers", return_value=["^KS200", "GC=F"]), \
         patch("api.routes_system.registry_tickers_needing_refresh", return_value=["^KS200", "GC=F"]), \
         patch("api.routes_system.fetch_and_save_pulse") as mock_fetch:
        resp = client.get("/api/system/market-status")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert set(mock_fetch.call_args[0][0]) == {"^KS200", "GC=F"}


@pytest.mark.api
def test_get_market_status_yahoo_ok_true_when_recent_success(client):
    with patch(
        "db.data_sources.call_stats",
        return_value=[{"date": "2026-07-01", "total_calls": 10, "ipv4_calls": 10, "ipv6_calls": 0, "rate_limited": 0, "failed": 0}],
    ):
        resp = client.get("/api/system/market-status")
    assert _json(resp)["yahoo_ok"] is True


@pytest.mark.api
def test_get_market_status_yahoo_ok_false_when_no_recent_calls(client):
    with patch("db.data_sources.call_stats", return_value=[]):
        resp = client.get("/api/system/market-status")
    assert _json(resp)["yahoo_ok"] is False


@pytest.mark.api
def test_get_market_status_yahoo_ok_false_when_all_calls_errored(client):
    with patch(
        "db.data_sources.call_stats",
        return_value=[{"date": "2026-07-01", "total_calls": 5, "ipv4_calls": 5, "ipv6_calls": 0, "rate_limited": 5, "failed": 0}],
    ):
        resp = client.get("/api/system/market-status")
    assert _json(resp)["yahoo_ok"] is False


@pytest.mark.api
def test_get_market_status_system_ok_reflects_issue_count(client):
    with patch("ops.system_check_engine.run_system_checks", return_value=[]):
        resp = client.get("/api/system/market-status")
    assert _json(resp)["system_ok"] is True

    with patch("ops.system_check_engine.run_system_checks", return_value=[{"key": "x", "level": "warning", "message": "m"}]):
        resp = client.get("/api/system/market-status")
    assert _json(resp)["system_ok"] is False


# ── Market Pulse ──────────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_market_pulse_returns_200(client):
    """GET /api/market-pulse must return 200 (cache may be empty, but no crash)."""
    resp = client.get("/api/market-pulse")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    _json(resp)  # just verify valid JSON


@pytest.mark.api
def test_get_market_pulse_index_items_include_invert_color_and_asset_type(client):
    resp = client.get("/api/market-pulse")
    data = _json(resp)["data"]
    assert len(data) > 0
    for item in data:
        assert "invert_color" in item
        assert "asset_type" in item
        assert "is_pulse_mobile" in item
        assert "currency" in item


@pytest.mark.api
def test_get_market_pulse_dynamic_mode_returns_dynamic_selection(client):
    from unittest.mock import patch as _patch
    with _patch("markets.market_pulse.load_config", return_value={"UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": True, "MARKET_PULSE_DESKTOP_COUNT": 3}}), \
         _patch("api.routes_system.load_config", return_value={"UI_PREFERENCES": {"MARKET_PULSE_DYNAMIC": True, "MARKET_PULSE_DESKTOP_COUNT": 3}}):
        resp = client.get("/api/market-pulse")
    data = _json(resp)["data"]
    assert len(data) == 3


# ── Markets page ──────────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_markets_dynamic_view_returns_200(client):
    resp = client.get("/api/markets")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["data"]["view"] == "dynamic"
    regions = {r["region"] for r in data["data"]["regions"]}
    assert regions == {"Europe", "US", "Asia", "Commodities_FX"}


@pytest.mark.api
def test_get_markets_self_triggers_refresh_for_stale_proxy_tickers(client):
    """Regression test: a region's open/closed badge must not stay stuck on a stale exchange
    proxy's market_state forever just because no tile ticker on this page happened to need a
    price refresh — without this, a region can report "open" indefinitely once no page traffic
    refreshes its proxy (see the analogous GET /api/system/market-status fix)."""
    with patch("api.routes_system.proxy_tickers_needing_refresh", return_value=["^N225", "^HSI"]), \
         patch("api.routes_system.fetch_and_save_pulse") as mock_fetch:
        resp = client.get("/api/markets")
    assert resp.status_code == 200
    assert mock_fetch.called
    fetched = set(mock_fetch.call_args[0][0])
    assert {"^N225", "^HSI"}.issubset(fetched)


@pytest.mark.api
def test_get_markets_refreshes_the_future_card_not_resolved_for_the_tile(client):
    """The spot is the resolved ticker while its exchange is open, so ES=F was never fetched by
    page traffic and its card sat on stale stripes; the registry sweep must add it."""
    with patch("api.routes_system.proxy_tickers_needing_refresh", return_value=[]), \
         patch("api.routes_system.registry_tickers_needing_refresh", return_value=["ES=F"]) as mock_sweep, \
         patch("api.routes_system.load_config", return_value={"UI_PREFERENCES": {"REFRESH_RATE": 45}}), \
         patch("api.routes_system.fetch_and_save_pulse") as mock_fetch:
        resp = client.get("/api/markets")
    assert resp.status_code == 200
    assert "ES=F" in set(mock_fetch.call_args[0][0])
    assert mock_sweep.call_args[0][1] == 45


@pytest.mark.api
def test_get_markets_static_view_returns_fixed_order(client):
    resp = client.get("/api/markets?view=static")
    assert resp.status_code == 200
    data = _json(resp)["data"]
    assert data["view"] == "static"
    assert [r["region"] for r in data["regions"]] == ["Europe", "US", "Asia", "Commodities_FX"]


@pytest.mark.api
def test_get_markets_tile_response_has_no_leaked_needs_refresh_field(client):
    resp = client.get("/api/markets")
    data = _json(resp)["data"]
    for region in data["regions"]:
        for tile in region["tiles"]:
            assert "needs_refresh" not in tile


@pytest.mark.api
def test_get_market_status_all_returns_exchanges_and_regions(client):
    resp = client.get("/api/system/market-status/all")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert "NYSE" in data["exchanges"]
    assert "LSE" in data["exchanges"]
    assert set(data["regions"].keys()) == {"US", "Europe", "Asia"}


@pytest.mark.api
def test_get_market_status_all_does_not_change_existing_market_status_contract(client):
    """The original two-exchange /system/market-status endpoint must stay untouched — the
    Home Assistant integration binds to exactly these four fields."""
    resp = client.get("/api/system/market-status")
    data = _json(resp)
    for key in ("status", "us_market_open", "uk_market_open", "yahoo_ok", "system_ok"):
        assert key in data
    assert "exchanges" not in data


@pytest.mark.api
def test_get_markets_registry_returns_seeded_tickers(client):
    resp = client.get("/api/markets/registry")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    tickers = {row["ticker"] for row in data["registry"]}
    assert "^GSPC" in tickers
    assert "GC=F" in tickers


# ── Universe ──────────────────────────────────────────────────────────────────

@pytest.mark.api
def test_get_universe_profiler_status_returns_200(client):
    """GET /api/universe/profiler-status must return 200 with queue breakdown."""
    resp = client.get("/api/universe/profiler-status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    _json(resp)


@pytest.mark.api
def test_get_universe_freetrade_enrichment_status_returns_200(client):
    """GET /api/universe/freetrade-enrichment-status must return the queue breakdown and run state."""
    resp = client.get("/api/universe/freetrade-enrichment-status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert {"eligible_count", "pending_count", "days_to_clear", "refresh_days"} <= set(data["breakdown"])
    assert isinstance(data["running"], bool)
    assert {"page_missing_count", "listing_pending_count", "listing_resolved_count", "listing_manual_count", "listing_unresolved_count"} <= set(data["breakdown"])


@pytest.mark.api
def test_get_universe_freetrade_listings_returns_the_review_list_and_counts(client):
    """GET /api/universe/freetrade-listings lists unresolved and hand-mapped EU entries with the per-status counts."""
    from db.database import get_connection

    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO freetrade_listings (country, symbol, status, isin, venue_mic, currency, reason) "
            "VALUES ('DE', 'ZZAPIEUd', 'unresolved', 'BE0003604155', 'XETR', 'EUR', 'Yahoo lists none.')"
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/api/universe/freetrade-listings")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    row = next(l for l in data["listings"] if l["symbol"] == "ZZAPIEUd")
    assert (row["country"], row["status"], row["venue"], row["reason"]) == ("DE", "unresolved", "Xetra", "Yahoo lists none.")
    assert data["counts"]["unresolved"] >= 1 and {"pending", "resolved", "manual", "page_missing"} <= set(data["counts"])


@pytest.mark.api
def test_get_universe_freetrade_listings_hides_a_failure(client):
    with patch("api.routes_triggers.eu_listings_for_review", side_effect=RuntimeError("secret detail")):
        resp = client.get("/api/universe/freetrade-listings")
    assert resp.status_code == 500
    assert "secret detail" not in resp.text


@pytest.mark.api
def test_get_universe_imports_list_returns_200(client):
    """GET /api/universe/imports/list must return 200 with a files list."""
    resp = client.get("/api/universe/imports/list")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "files" in data, f"Missing 'files' key in response: {data}"
    assert isinstance(data["files"], list), "'files' must be a list"


# ── Reports (7 report types) ──────────────────────────────────────────────────

REPORT_ENDPOINTS = [
    ("/api/reports/quality-compounders", "Quality Compounders"),
    ("/api/reports/quality-on-sale",     "Quality On Sale"),
    ("/api/reports/garp-tenbaggers",     "GARP 10-Baggers"),
    ("/api/reports/sectors",             "Sector Trends"),
    ("/api/reports/mean-reversion",      "Mean Reversion Setups"),
    ("/api/reports/leaders",             "Leaders & Laggards"),
    ("/api/reports/dividends",           "Dividend Harvest"),
]


@pytest.mark.api
@pytest.mark.parametrize("endpoint,label", REPORT_ENDPOINTS, ids=[r[1] for r in REPORT_ENDPOINTS])
def test_report_endpoint_returns_200(client, endpoint, label):
    """Every report endpoint must return 200 with a 'data' list (may be empty)."""
    resp = client.get(endpoint)
    assert resp.status_code == 200, f"{label}: Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "data" in data, f"{label}: Missing 'data' key in response: {data}"
    assert isinstance(data["data"], list), f"{label}: 'data' must be a list"


@pytest.mark.api
@pytest.mark.parametrize("endpoint,label", REPORT_ENDPOINTS, ids=[r[1] for r in REPORT_ENDPOINTS])
def test_report_endpoint_database_error_is_a_500_not_an_empty_screen(client, endpoint, label):
    """A failed query must answer 500 with the fixed message, never 200 with an empty 'data' list."""
    with patch("reports.reports_engine.get_connection", side_effect=RuntimeError("secret-path /etc/shadow")):
        resp = client.get(endpoint)
    assert resp.status_code == 500, f"{label}: Expected 500, got {resp.status_code}"
    assert "data" not in _json(resp)
    assert "secret-path" not in resp.text


# ── AI Prompt (missing ticker → 404, not 500) ─────────────────────────────────

@pytest.mark.api
def test_get_ai_prompt_unknown_ticker_returns_404(client):
    """GET /api/ai-prompt/UNKNOWN must return 404 for a ticker not in the database (not a 500 crash)."""
    resp = client.get("/api/ai-prompt/UNKNOWN")
    assert resp.status_code == 404, (
        f"Expected 404 for unknown ticker, got {resp.status_code}. "
        "A 500 here means the AI prompt engine crashed."
    )


# ── Response speed sanity check ───────────────────────────────────────────────

@pytest.mark.api
def test_no_endpoint_returns_500(client):
    """
    All GET endpoints must return a non-500 status.
    A 500 means the code threw an unhandled exception — a regression.
    """
    get_endpoints = [
        "/api/notifications/latest",
        "/api/screener-data",
        "/api/freshness",
        "/api/system/metrics",
        "/api/settings/network-status",
        "/api/market-pulse",
        "/api/universe/profiler-status",
        "/api/universe/blacklist",
        "/api/universe/imports/list",
        "/api/reports/quality-compounders",
        "/api/reports/quality-on-sale",
        "/api/reports/garp-tenbaggers",
        "/api/reports/sectors",
        "/api/reports/mean-reversion",
        "/api/reports/leaders",
        "/api/reports/dividends",
        "/api/intraday-monitor/list",
        "/api/intraday-monitor/analysis/AAPL",
        "/api/trap-monitor/results",
        "/api/macro-regime-allocation",
        "/api/pairs-spread/results",
        "/api/sector-relative-momentum/results",
        "/api/predicted-movers/leaderboard",
        "/api/predicted-movers/accuracy",
        "/api/predicted-movers/shortlist",
        "/api/earnings-volatility/accuracy",
    ]
    failures = []
    for url in get_endpoints:
        r = client.get(url)
        if r.status_code >= 500:
            failures.append(f"  {url} → HTTP {r.status_code}")

    assert not failures, (
        "The following GET endpoints returned server errors (500+):\n"
        + "\n".join(failures)
        + "\nThis means code in those routes crashed.  Check logs above for the traceback."
    )


# ── Intraday Dip Radar ────────────────────────────────────────────────────────

@pytest.mark.api
def test_intraday_monitor_list_returns_200(client):
    """GET /api/intraday-monitor/list must return 200 with a monitors list."""
    resp = client.get("/api/intraday-monitor/list")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "monitors" in data, f"Missing 'monitors' key in response: {data}"
    assert isinstance(data["monitors"], list), "'monitors' must be a list"


@pytest.mark.api
def test_intraday_monitor_list_is_empty_on_fresh_db(client):
    """On a fresh test database, no monitors exist so the list must be empty."""
    resp = client.get("/api/intraday-monitor/list")
    data = _json(resp)
    assert data["monitors"] == [], (
        "Expected empty list on fresh DB — found unexpected monitors: "
        + str(data["monitors"])
    )


@pytest.mark.api
def test_intraday_monitor_analysis_unknown_ticker_returns_null(client):
    """GET /api/intraday-monitor/analysis/ZZNONE must return 200 with null body (no crash)."""
    resp = client.get("/api/intraday-monitor/analysis/ZZNONE")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    assert resp.json() is None, (
        "Expected null for a ticker with no scan results, got: " + resp.text[:200]
    )


@pytest.mark.api
def test_intraday_monitor_analysis_returns_data_after_result_inserted(client):
    """After inserting a result row, GET /api/intraday-monitor/analysis/{ticker} must return it."""
    import json
    from db import database as _db

    conn = _db.get_connection()
    reasons = ["Extreme Oversold (RSI: 21.5)", "Volume Capitulation detected"]
    try:
        conn.execute(
            """INSERT OR REPLACE INTO intraday_monitor_results
               (ticker, scan_ts, current_price, reversal_score, is_bottoming,
                reasons_json, rsi, vwap, vwap_deviation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("TESTRADAR", "2025-01-15 10:32", 110.5, 75, 1,
             json.dumps(reasons), 21.5, 113.0, -2.5),
        )
        conn.commit()

        resp = client.get("/api/intraday-monitor/analysis/TESTRADAR")
        assert resp.status_code == 200
        data = _json(resp)
        assert data is not None, "Expected a result dict, got null"
        assert data["ticker"] == "TESTRADAR"
        assert data["reversal_score"] == 75
        assert data["is_bottoming"] == 1
        assert isinstance(data["reasons"], list), "'reasons' must be a decoded list"
        assert len(data["reasons"]) == 2
    finally:
        conn.execute("DELETE FROM intraday_monitor_results WHERE ticker = 'TESTRADAR'")
        conn.commit()
        conn.close()


# ── News Feed API ─────────────────────────────────────────────────────────────

@pytest.mark.api
def test_news_feed_returns_200(client):
    """GET /api/news-feed must return 200."""
    resp = client.get("/api/news-feed")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text[:300]}"


@pytest.mark.api
def test_news_feed_response_shape(client):
    """GET /api/news-feed must return a JSON object with 'articles' (list) and 'total' (int)."""
    resp = client.get("/api/news-feed")
    data = _json(resp)
    assert "articles" in data, f"Missing 'articles' key: {data}"
    assert "total" in data, f"Missing 'total' key: {data}"
    assert isinstance(data["articles"], list), "'articles' must be a list"
    assert isinstance(data["total"], int), "'total' must be an int"


@pytest.mark.api
def test_news_feed_source_filter_accepted(client):
    """GET /api/news-feed?source=portfolio must return 200 without server error."""
    for src in ("portfolio", "watchlist", "both", "all"):
        resp = client.get(f"/api/news-feed?source={src}")
        assert resp.status_code == 200, (
            f"source={src} returned HTTP {resp.status_code}: {resp.text[:200]}"
        )


@pytest.mark.api
def test_news_feed_pagination_params_accepted(client):
    """GET /api/news-feed?limit=10&offset=0 must return 200 without server error."""
    resp = client.get("/api/news-feed?limit=10&offset=0")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "articles" in data


@pytest.mark.api
def test_news_feed_returns_inserted_article(client):
    """After inserting an article directly, GET /api/news-feed must include it."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO news_articles
               (article_id, ticker, source_list, headline, published_at, fetched_at,
                sentiment_score, sentiment_label)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("api-test-article-001", "MSFT", "portfolio",
             "API test headline for news feed", 1700000100, 1700001100, 0.55, "positive"),
        )
        conn.commit()

        resp = client.get("/api/news-feed?source=all&limit=200")
        assert resp.status_code == 200
        data = _json(resp)
        ids = [a.get("article_id") for a in data["articles"]]
        assert "api-test-article-001" in ids, (
            "Inserted article not found in /api/news-feed response. "
            f"article_ids returned: {ids[:10]}"
        )
    finally:
        conn.execute("DELETE FROM news_articles WHERE article_id = 'api-test-article-001'")
        conn.commit()
        conn.close()



# ── Market Trap & Recovery Monitor ────────────────────────────────────────────

@pytest.mark.api
def test_trap_monitor_results_returns_200(client):
    """GET /api/trap-monitor/results must return 200 with a 'results' list."""
    resp = client.get("/api/trap-monitor/results")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success status: {data}"
    assert "results" in data, f"Missing 'results' key: {data}"
    assert isinstance(data["results"], list), "'results' must be a list"


@pytest.mark.api
def test_trap_monitor_results_empty_on_fresh_db(client):
    """On a fresh test database, trap_monitor_results must be an empty list."""
    resp = client.get("/api/trap-monitor/results")
    data = _json(resp)
    assert data["results"] == [], (
        "Expected empty list on fresh DB, got: " + str(data["results"])
    )


@pytest.mark.api
def test_trap_monitor_results_includes_scope_ticker_sets(client):
    """Response must carry portfolio_tickers/watchlist_tickers so the page's Scope filter works."""
    with patch("accounts.accounts_engine.get_combined_holdings", return_value={"AAPL": {}}), \
         patch("db.database.get_watchlist_tickers", return_value=["MSFT"]):
        resp = client.get("/api/trap-monitor/results")
    data = _json(resp)
    assert data["portfolio_tickers"] == ["AAPL"], f"Unexpected portfolio_tickers: {data}"
    assert data["watchlist_tickers"] == ["MSFT"], f"Unexpected watchlist_tickers: {data}"


# ── Pairs Spread Monitor ──────────────────────────────────────────────────────

@pytest.mark.api
def test_pairs_spread_results_returns_200(client):
    """GET /api/pairs-spread/results must return 200 with a 'results' list."""
    resp = client.get("/api/pairs-spread/results")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success status: {data}"
    assert "results" in data, f"Missing 'results' key: {data}"
    assert isinstance(data["results"], list), "'results' must be a list"


@pytest.mark.api
def test_pairs_spread_results_accepts_universe_scope(client):
    """GET /api/pairs-spread/results?scope=universe must return 200, not the default scope's error."""
    resp = client.get("/api/pairs-spread/results?scope=universe")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success"


@pytest.mark.api
def test_pairs_spread_results_rejects_invalid_scope(client):
    """GET /api/pairs-spread/results?scope=bogus must 422 (FastAPI Query pattern validation), not 500."""
    resp = client.get("/api/pairs-spread/results?scope=bogus")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


@pytest.mark.api
def test_sector_relative_momentum_results_returns_200(client):
    """GET /api/sector-relative-momentum/results must return 200 with a 'results' list and the available windows."""
    resp = client.get("/api/sector-relative-momentum/results")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert isinstance(data["results"], list)
    assert data["window"] == 63 and data["windows"] == [63, 126]


@pytest.mark.api
@pytest.mark.parametrize("query", ["window=126", "scope=universe", "scope=universe&window=126"])
def test_sector_relative_momentum_results_accepts_scope_and_window(client, query):
    assert client.get(f"/api/sector-relative-momentum/results?{query}").status_code == 200


@pytest.mark.api
@pytest.mark.parametrize("query", ["window=64", "scope=bogus"])
def test_sector_relative_momentum_results_rejects_invalid_params(client, query):
    assert client.get(f"/api/sector-relative-momentum/results?{query}").status_code == 422


@pytest.mark.api
def test_pairs_spread_chart_uses_the_configured_threshold(client):
    """The chart answer carries direction and a gap note judged against the configured z-score threshold."""
    import pandas as pd
    idx = pd.date_range("2025-01-02", periods=100, freq="B")
    closes = {"ZZPSA": pd.Series([100.0] * 99 + [120.0], index=idx), "ZZPSB": pd.Series([50.0] * 99 + [51.0], index=idx)}
    for threshold, start in ((2.0, "Today's gap is far from its average"), (50.0, "Today's gap is 9.")):
        config = {"SCHEDULING": {"PAIRS_SPREAD_MONITOR": {"ZSCORE_THRESHOLD": threshold}}}
        with patch("tools.pairs_spread_engine.load_daily_close", side_effect=lambda t, **_kwargs: closes[t]), \
             patch("api.routes_analysis.load_config", return_value=config):
            resp = client.get("/api/pairs-spread/chart/ZZPSA/ZZPSB")
        assert resp.status_code == 200, resp.text
        chart = _json(resp)["chart"]
        assert chart["direction"] == "ZZPSA has risen more than ZZPSB over the past 100 trading days"
        assert chart["gap_note"].startswith(start)


@pytest.mark.api
def test_pairs_spread_chart_returns_404_for_unknown_pair(client):
    """GET /api/pairs-spread/chart/{a}/{b} must 404, not 500, when there's no overlapping history."""
    resp = client.get("/api/pairs-spread/chart/NOSUCHTICKERA/NOSUCHTICKERB")
    assert resp.status_code == 404, f"Expected 404, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "error"


# ── Risk Orchestrator: Pre-Trade Gatekeeper (Pillar A) ─────────────────────────

@pytest.mark.api
def test_pretrade_check_returns_200_and_logs_verdict(client):
    """GET /api/risk-orchestrator/pretrade-check must return the verdict and persist it."""
    fake_result = {
        "scope": "all", "ticker": "AAPL", "proposed_value": 1000.0, "verdict": "approve",
        "breached_constraint": None, "phi_score": 10.0, "tier": "GREEN",
        "var_pct_of_equity": 0.5, "var_tier": "GREEN", "weighted_correlation": 0.1,
        "correlation_tier": "GREEN", "drawdown_pct": 1.0, "drawdown_tier": "GREEN",
        "hypothetical_weight": 0.05, "new_portfolio_total_value": 21000.0,
        "suggested_reduced_value": None, "data_warnings": [],
    }
    with patch("risk.risk_orchestrator_engine.evaluate_pretrade_check", return_value=fake_result):
        resp = client.get("/api/risk-orchestrator/pretrade-check?ticker=AAPL&value=1000&scope=all")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success"
    assert data["check"]["verdict"] == "approve"

    from db import database
    conn = database.get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM pretrade_check_log WHERE ticker='AAPL' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert (row["verdict"], row["weighted_correlation"], row["max_correlation"]) == ("approve", 0.1, None)
    finally:
        conn.execute("DELETE FROM pretrade_check_log WHERE ticker='AAPL'")
        conn.commit()
        conn.close()


@pytest.mark.api
def test_pretrade_check_heat_lowering_buy_while_red_logs_warn(client):
    """A buy that lowers an already-Red Heat Index is a warn, and the log row records it."""
    fake_result = {
        "scope": "all", "ticker": "ZZRW", "proposed_value": 1000.0, "verdict": "warn",
        "breached_constraint": "Correlation", "red_constraints": ["Correlation", "Drawdown"],
        "phi_score": 84.0, "tier": "RED", "phi_score_before": 100.0, "tier_before": "RED",
        "var_pct_of_equity": 2.4, "var_tier": "YELLOW", "weighted_correlation": 0.8,
        "correlation_tier": "RED", "drawdown_pct": 20.0, "drawdown_tier": "RED",
        "hypothetical_weight": 0.05, "new_portfolio_total_value": 21000.0,
        "suggested_reduced_value": None, "data_warnings": [],
    }
    with patch("risk.risk_orchestrator_engine.evaluate_pretrade_check", return_value=fake_result):
        resp = client.get("/api/risk-orchestrator/pretrade-check?ticker=ZZRW&value=1000&scope=all")
    assert resp.status_code == 200
    check = _json(resp)["check"]
    assert (check["verdict"], check["phi_score_before"], check["tier_before"]) == ("warn", 100.0, "RED")

    from db import database
    conn = database.get_connection()
    try:
        row = conn.execute("SELECT * FROM pretrade_check_log WHERE ticker='ZZRW' ORDER BY id DESC LIMIT 1").fetchone()
        assert row is not None and row["verdict"] == "warn" and row["phi_score"] == 84.0
    finally:
        conn.execute("DELETE FROM pretrade_check_log WHERE ticker='ZZRW'")
        conn.commit()
        conn.close()


@pytest.mark.api
def test_pretrade_check_without_verdict_returns_null_and_logs_unavailable(client):
    """A check whose input could not be computed passes the null verdict on and logs it as 'unavailable'."""
    fake_result = {
        "scope": "all", "ticker": "ZZNV", "proposed_value": 1000.0, "verdict": None,
        "breached_constraint": None, "phi_score": None, "tier": None,
        "var_pct_of_equity": None, "var_tier": None, "weighted_correlation": None,
        "correlation_tier": None, "drawdown_pct": 1.0, "drawdown_tier": "GREEN",
        "hypothetical_weight": None, "new_portfolio_total_value": 21000.0,
        "suggested_reduced_value": None, "unavailable_inputs": ["VaR", "correlation"],
        "data_warnings": ["No usable return history for ZZNV (need at least 10 daily observations)."],
    }
    with patch("risk.risk_orchestrator_engine.evaluate_pretrade_check", return_value=fake_result):
        resp = client.get("/api/risk-orchestrator/pretrade-check?ticker=ZZNV&value=1000&scope=all")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["check"]["verdict"] is None and data["check"]["unavailable_inputs"] == ["VaR", "correlation"]

    from db import database
    conn = database.get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM pretrade_check_log WHERE ticker='ZZNV' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["verdict"] == "unavailable"
        assert row["phi_score"] is None
    finally:
        conn.execute("DELETE FROM pretrade_check_log WHERE ticker='ZZNV'")
        conn.commit()
        conn.close()


@pytest.mark.api
@pytest.mark.restore_tables("portfolio_heat_index", "portfolio_heat_index_history", "ticker_risk_contribution")
def test_risk_orchestrator_status_gives_only_rows_of_the_current_method(client):
    from constants import HEAT_INDEX_METHOD_VERSION
    from db import database
    conn = database.get_connection()
    try:
        conn.execute("DELETE FROM portfolio_heat_index")
        conn.execute("DELETE FROM portfolio_heat_index_history")
        conn.executemany(
            "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, method_version, last_updated) "
            "VALUES (?, ?, 10.0, 'GREEN', ?, '2026-10-15 19:00:00')",
            [("all", "All Accounts", HEAT_INDEX_METHOD_VERSION), ("acct:1", "Older", HEAT_INDEX_METHOD_VERSION - 1), ("acct:2", "Oldest", None)],
        )
        conn.commit()
    finally:
        conn.close()
    data = _json(client.get("/api/risk-orchestrator/status"))
    assert [s["scope"] for s in data["scopes"]] == ["all"]
    assert "method_note" in data and data["method_note"] is None


@pytest.mark.api
@pytest.mark.restore_tables("portfolio_heat_index", "ticker_risk_contribution")
def test_risk_orchestrator_status_lists_tickers_only_beside_a_current_score(client):
    from constants import HEAT_INDEX_METHOD_VERSION
    from db import database
    from risk.risk_orchestrator_engine import persist_ticker_contributions

    persist_ticker_contributions([{"ticker": "ZZH1", "risk_score": 80.0, "risk_tier": "RED", "marginal_var_contribution_pct": 12.5,
                                   "max_pairwise_correlation": 0.7, "stop_distance_pct": 3.2}])
    for version, expected in ((HEAT_INDEX_METHOD_VERSION - 1, []), (HEAT_INDEX_METHOD_VERSION, ["ZZH1"])):
        conn = database.get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, method_version, last_updated) "
                "VALUES ('all', 'All Accounts', 10.0, 'GREEN', ?, '2026-10-15 19:00:00')", (version,))
            conn.commit()
        finally:
            conn.close()
        assert [t["ticker"] for t in _json(client.get("/api/risk-orchestrator/status"))["tickers"]] == expected


@pytest.mark.api
def test_pretrade_check_missing_params_returns_422(client):
    """GET /api/risk-orchestrator/pretrade-check without required query params must 422, not 500."""
    resp = client.get("/api/risk-orchestrator/pretrade-check")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


@pytest.mark.api
def test_pretrade_check_empty_scope_returns_400_not_500(client):
    """An empty/unreachable scope (RuntimeError from the engine) must surface as 400, not crash."""
    with patch("risk.risk_orchestrator_engine.evaluate_pretrade_check",
               side_effect=RuntimeError("No holdings found for this scope.")):
        resp = client.get("/api/risk-orchestrator/pretrade-check?ticker=AAPL&value=1000&scope=all")
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "error"


# ── Predicted Movers ──────────────────────────────────────────────────────────

@pytest.mark.api
def test_predicted_movers_leaderboard_returns_200(client):
    """GET /api/predicted-movers/leaderboard must return 200 with a 'results' list."""
    resp = client.get("/api/predicted-movers/leaderboard")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success status: {data}"
    assert "results" in data, f"Missing 'results' key: {data}"
    assert isinstance(data["results"], list), "'results' must be a list"


@pytest.mark.api
def test_predicted_movers_leaderboard_accepts_universe_scope_and_all_sorts(client):
    """GET /api/predicted-movers/leaderboard must accept scope=universe and every sort mode."""
    for scope in ("portfolio", "watchlist", "universe"):
        for sort in ("gainers", "losers", "movers"):
            resp = client.get(f"/api/predicted-movers/leaderboard?scope={scope}&sort={sort}")
            assert resp.status_code == 200, f"scope={scope} sort={sort} → {resp.status_code}"
            assert _json(resp).get("status") == "success"


@pytest.mark.api
def test_predicted_movers_leaderboard_rejects_invalid_scope(client):
    """GET /api/predicted-movers/leaderboard?scope=bogus must 422, not 500."""
    resp = client.get("/api/predicted-movers/leaderboard?scope=bogus")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


@pytest.mark.api
def test_predicted_movers_leaderboard_rejects_the_retired_combined_scope(client):
    """The combined portfolio_watchlist scope was split into portfolio and watchlist."""
    resp = client.get("/api/predicted-movers/leaderboard?scope=portfolio_watchlist")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


@pytest.mark.api
def test_predicted_movers_leaderboard_rejects_invalid_sort(client):
    """GET /api/predicted-movers/leaderboard?sort=bogus must 422, not 500."""
    resp = client.get("/api/predicted-movers/leaderboard?sort=bogus")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


@pytest.mark.api
def test_predicted_movers_accuracy_accepts_each_scope_and_rejects_others(client):
    """GET /api/predicted-movers/accuracy takes scope=portfolio|watchlist only."""
    for scope in ("portfolio", "watchlist"):
        resp = client.get(f"/api/predicted-movers/accuracy?scope={scope}")
        assert resp.status_code == 200, f"scope={scope} → {resp.status_code}"
        assert _json(resp).get("status") == "success"
    for scope in ("universe", "portfolio_watchlist", "bogus"):
        assert client.get(f"/api/predicted-movers/accuracy?scope={scope}").status_code == 422


@pytest.mark.api
def test_predicted_movers_shortlist_returns_empty_payload_without_a_snapshot(client):
    """GET /api/predicted-movers/shortlist must return the list shape even before the first snapshot."""
    for signal in ("ml_upside", "quant_score"):
        for scope in ("portfolio", "watchlist"):
            resp = client.get(f"/api/predicted-movers/shortlist?signal={signal}&scope={scope}")
            assert resp.status_code == 200, f"{signal}/{scope} → {resp.status_code}"
            data = _json(resp)
            assert data.get("status") == "success"
            for key in ("snapshot", "members", "changes", "others", "evaluation", "schedule", "label"):
                assert key in data, f"Missing '{key}': {data}"
            assert isinstance(data["members"], list)


@pytest.mark.api
def test_predicted_movers_shortlist_rejects_invalid_parameters(client):
    """GET /api/predicted-movers/shortlist with an unknown signal or scope must 422, not 500."""
    assert client.get("/api/predicted-movers/shortlist?signal=bogus").status_code == 422
    assert client.get("/api/predicted-movers/shortlist?scope=universe").status_code == 422


@pytest.mark.api
def test_predicted_movers_accuracy_returns_200(client):
    """GET /api/predicted-movers/accuracy must return 200 with by_ticker/overall shape."""
    resp = client.get("/api/predicted-movers/accuracy")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success status: {data}"
    assert "by_ticker" in data
    assert "overall" in data
    assert isinstance(data["by_ticker"], list)


@pytest.mark.api
def test_earnings_volatility_accuracy_returns_200(client):
    """GET /api/earnings-volatility/accuracy must return 200 with by_ticker/overall shape."""
    resp = client.get("/api/earnings-volatility/accuracy")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success status: {data}"
    assert "by_ticker" in data
    assert "overall" in data
    assert isinstance(data["by_ticker"], list)


# ── Log Viewer API ────────────────────────────────────────────────────────────

@pytest.mark.api
def test_logs_tail_returns_200(client):
    """GET /api/logs/tail must return 200 regardless of whether logging is enabled."""
    resp = client.get("/api/logs/tail")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert "status" in data, f"Missing 'status' key: {data}"


@pytest.mark.api
def test_logs_tail_returns_valid_shape(client):
    """GET /api/logs/tail must return status=success with lines list, or status=error with message."""
    resp = client.get("/api/logs/tail")
    data = _json(resp)
    assert data["status"] in ("success", "error"), f"Unexpected status value: {data}"
    if data["status"] == "success":
        assert "lines" in data, f"Missing 'lines' key in success response: {data}"
        assert isinstance(data["lines"], list), "'lines' must be a list"
    else:
        assert "message" in data, f"Missing 'message' key in error response: {data}"


@pytest.mark.api
def test_logs_tail_lines_param_accepted(client):
    """GET /api/logs/tail?lines=100 must not crash (invalid param boundary check)."""
    resp = client.get("/api/logs/tail?lines=100")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"


@pytest.mark.api
def test_logs_tail_lines_param_below_min_rejected(client):
    """GET /api/logs/tail?lines=0 must return 422 (below minimum of 1)."""
    resp = client.get("/api/logs/tail?lines=0")
    assert resp.status_code == 422, f"Expected 422 for lines=0, got {resp.status_code}"


@pytest.mark.api
def test_logs_tail_full_param_accepted(client):
    """GET /api/logs/tail?full=true must not crash and returns the same success/error shape."""
    resp = client.get("/api/logs/tail?full=true")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] in ("success", "error"), f"Unexpected status value: {data}"
    if data["status"] == "success":
        assert isinstance(data["lines"], list), "'lines' must be a list"


# ── FX Drag API ───────────────────────────────────────────────────────────────

@pytest.mark.api
def test_fx_drag_returns_200(client):
    """GET /api/fx-drag must return 200."""
    resp = client.get("/api/fx-drag")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text[:300]}"


@pytest.mark.api
def test_fx_drag_response_shape(client):
    """GET /api/fx-drag must return JSON with 'status', 'period', and 'data' (list)."""
    resp = client.get("/api/fx-drag")
    data = _json(resp)
    assert data.get("status") == "success", f"Unexpected status: {data}"
    assert "period" in data, f"Missing 'period' key: {data}"
    assert "data" in data, f"Missing 'data' key: {data}"
    assert isinstance(data["data"], list), "'data' must be a list"


@pytest.mark.api
def test_fx_drag_period_variants_accepted(client):
    """GET /api/fx-drag?period=ytd|1y|2y|lifetime must all return 200."""
    for period in ("ytd", "1y", "2y", "lifetime"):
        resp = client.get(f"/api/fx-drag?period={period}")
        assert resp.status_code == 200, (
            f"period={period} returned HTTP {resp.status_code}: {resp.text[:200]}"
        )


@pytest.mark.api
def test_fx_drag_invalid_period_rejected(client):
    """GET /api/fx-drag?period=invalid must return 422."""
    resp = client.get("/api/fx-drag?period=invalid")
    assert resp.status_code == 422, f"Expected 422 for invalid period, got {resp.status_code}"


@pytest.mark.api
def test_get_forensic_scores_returns_200(client):
    """GET /api/forensic-scores must return 200 with a results list."""
    resp = client.get("/api/forensic-scores")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "results" in data
    assert isinstance(data["results"], list)


@pytest.mark.api
def test_get_forensic_scores_flags_altman_only_in_distress_zone(client):
    """flag_altman is set below the Z' distress cutoff of 1.1, not in the grey zone above it."""
    from db.database import get_connection

    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, altman_z_score, score_method) VALUES ('ZZALTGREY', 1.5, 'FORENSIC')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, altman_z_score, score_method) VALUES ('ZZALTDISTRESS', 0.9, 'FORENSIC')"
        )
        conn.commit()
    finally:
        conn.close()
    try:
        rows = {r["ticker"]: r for r in _json(client.get("/api/forensic-scores"))["results"]}
        assert rows["ZZALTGREY"]["flag_altman"] is False
        assert rows["ZZALTDISTRESS"]["flag_altman"] is True
        assert rows["ZZALTDISTRESS"]["statements_source"] is None
        conn = get_connection()
        try:
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('statements', 'ZZALTGREY', 'forensic_scores', 'lsedata', '2026-12-12 23:30:00')")
            conn.commit()
        finally:
            conn.close()
        rows = {r["ticker"]: r for r in _json(client.get("/api/forensic-scores"))["results"]}
        assert rows["ZZALTGREY"]["statements_source"] == "LSE Data (London Strategic Edge)"
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker IN ('ZZALTGREY', 'ZZALTDISTRESS')")
            conn.execute("DELETE FROM data_provenance WHERE dataset = 'statements' AND key = 'ZZALTGREY'")
            conn.commit()
        finally:
            conn.close()


# ── AI Sector Contagion ───────────────────────────────────────────────────────

@pytest.mark.api
def test_ai_contagion_status_returns_200(client):
    """GET /api/ai-contagion/status must return 200 with a snapshots list."""
    resp = client.get("/api/ai-contagion/status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "snapshots" in data
    assert isinstance(data["snapshots"], list)


@pytest.mark.api
def test_ai_contagion_status_empty_on_fresh_db(client):
    """On a fresh test database, ai-contagion snapshots must be an empty list."""
    resp = client.get("/api/ai-contagion/status")
    data = _json(resp)
    assert data["snapshots"] == []


# ── Market Regime ─────────────────────────────────────────────────────────────

@pytest.mark.api
def test_market_regime_current_returns_200(client):
    """GET /api/market-regime/current must return 200 with current/last_change keys."""
    resp = client.get("/api/market-regime/current")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "current" in data
    assert "last_change" in data


@pytest.mark.api
def test_market_regime_current_null_on_fresh_db(client):
    """On a fresh test database with no HMM data, current must be None."""
    resp = client.get("/api/market-regime/current")
    data = _json(resp)
    assert data["current"] is None


@pytest.mark.api
def test_market_regime_current_includes_us_uk_regime_labels(client):
    """Once a row has both HMM and Market Volatility columns, current must expose
    us_regime_label/uk_regime_label alongside the HMM label — a distinct Normal/Raised/Extreme
    taxonomy from the HMM's own Bull/Chop/High Volatility label on the same row.

    Seeds every Market Volatility column (not just the two labels) because this INSERT OR
    REPLACE can make this row "the latest" market_regimes row for the whole shared-session test
    DB."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO market_regimes
               (date, price_hmm_state, price_hmm_label, price_hmm_prob,
                us_regime_label, us_turbulence, uk_regime_label, uk_turbulence,
                vix_close, spy_volatility, ftse_volatility)
               VALUES ('2026-06-11', 0, 'Bull', 0.87, 'Normal', 14.0, 'Raised', 24.0,
                       14.5, 14.0, 24.0)"""
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.get("/api/market-regime/current")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["current"]["label"] == "Bull"
    assert data["current"]["us_regime_label"] == "Normal"
    assert data["current"]["uk_regime_label"] == "Raised"


@pytest.mark.api
def test_market_regime_full_returns_200(client):
    """GET /api/market-regime must return 200 with current/history/transition_matrix/regime_stats keys."""
    resp = client.get("/api/market-regime")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "current" in data
    assert "history" in data


# ── Market Stress ─────────────────────────────────────────────────────────────

@pytest.mark.api
def test_market_stress_returns_200(client):
    """GET /api/market-stress must return 200 with current and history keys."""
    resp = client.get("/api/market-stress")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "current" in data
    assert "history" in data


@pytest.mark.api
def test_market_stress_null_on_fresh_db(client):
    """On a fresh test database with no stress data, current must be None."""
    resp = client.get("/api/market-stress")
    data = _json(resp)
    assert data["current"] is None
    assert data["history"] == []


@pytest.mark.api
@pytest.mark.parametrize("threshold, level", [(0.75, 0.75), (0.6, 0.6), (0.9, 0.75)])
def test_market_stress_alert_level_is_the_lower_of_075_and_the_veto_threshold(client, threshold, level):
    with patch("api.routes_analysis.crash_veto_stress_threshold", return_value=threshold):
        assert _json(client.get("/api/market-stress"))["alert_level"] == level


@pytest.mark.api
@pytest.mark.parametrize("score, vetoed", [(0.2, False), (0.95, True)])
def test_market_stress_gives_the_crash_veto_reason_only_while_the_veto_is_on(client, score, vetoed):
    import time_engine
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM market_regimes")
        conn.execute(
            "INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_mean_return, market_stress_score) "
            "VALUES (?, 0, 'Bull', 0.05, ?)",
            (time_engine.now_local().date().isoformat(), score),
        )
        conn.commit()
    finally:
        conn.close()

    data = _json(client.get("/api/market-stress"))

    assert data["current"]["is_current"] is True
    if vetoed:
        assert "0.95" in data["crash_veto"]
    else:
        assert data["crash_veto"] is None


# ── Macro Conditions ──────────────────────────────────────────────────────────

@pytest.mark.api
def test_macro_conditions_returns_200(client):
    """GET /api/macro-conditions must return 200 with the expected top-level keys."""
    resp = client.get("/api/macro-conditions")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    for key in ("us_threat_level", "uk_threat_level", "treasury_auction", "fear_greed"):
        assert key in data


@pytest.mark.api
def test_macro_conditions_degrades_gracefully_with_no_macro_regimes_row(client):
    """With no macro_regimes row and no recent auctions, threat levels/as_of must be None and
    treasury_auction.healthy must be None (distinct from a false 'Healthy')."""
    resp = client.get("/api/macro-conditions")
    data = _json(resp)
    assert data["as_of"] is None
    assert data["us_threat_level"] is None
    assert data["uk_threat_level"] is None
    assert data["treasury_auction"]["healthy"] is None
    assert data["treasury_auction"]["recent"] == []


@pytest.mark.api
def test_macro_conditions_includes_seeded_threat_levels_and_auction_health(client):
    """Once macro_regimes and treasury_auction_results have rows, the endpoint must surface the
    raw GREEN/YELLOW/RED threat levels and correctly flag auction weakness."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO macro_regimes
               (date, us_threat_level, uk_threat_level, us_yield_velocity, uk_yield_velocity,
                tyx_close, tnx_close, uk_gilt_close, dxy_close, gbpusd_close)
               VALUES ('2026-07-01', 'YELLOW', 'GREEN', 18.5, 4.2, 4.55, 4.30, 4.10, 104.2, 1.27)"""
        )
        conn.execute(
            """INSERT OR REPLACE INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired)
               VALUES ('TESTCUSIP1', '10Y', date('now'), 4.31, 2.45, 1.2, 18.0, 65.0, 17.0, 39000, 1)"""
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.get("/api/macro-conditions")
    data = _json(resp)
    assert data["as_of"] == "2026-07-01"
    assert data["us_threat_level"] == "YELLOW"
    assert data["uk_threat_level"] == "GREEN"
    assert data["treasury_auction"]["healthy"] is False
    assert len(data["treasury_auction"]["recent"]) == 1
    assert data["treasury_auction"]["recent"][0]["maturity_label"] == "10Y"


# ── Stress Test ───────────────────────────────────────────────────────────────

@pytest.mark.api
def test_stress_test_scenarios_returns_200(client):
    """GET /api/stress-test/scenarios must return 200 with a non-empty scenarios dict."""
    resp = client.get("/api/stress-test/scenarios")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert "scenarios" in data
    assert isinstance(data["scenarios"], dict)
    assert len(data["scenarios"]) > 0, "SCENARIOS dict must be non-empty"


# ── AI Prompt — market-level endpoints ────────────────────────────────────────

@pytest.mark.api
def test_ai_prompt_market_regime(client):
    resp = client.get("/api/ai-prompt/market-regime")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert isinstance(data.get("prompt"), str) and len(data["prompt"]) > 0


@pytest.mark.api
def test_ai_prompt_sentiment_us(client):
    resp = client.get("/api/ai-prompt/market-sentiment/us")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert isinstance(data.get("prompt"), str) and len(data["prompt"]) > 0


@pytest.mark.api
def test_ai_prompt_sentiment_uk(client):
    resp = client.get("/api/ai-prompt/market-sentiment/uk")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "success"
    assert isinstance(data.get("prompt"), str) and len(data["prompt"]) > 0


# ── Monte Carlo Accounts ──────────────────────────────────────────────────────

@pytest.mark.api
def test_monte_carlo_accounts_returns_200(client):
    """GET /api/monte-carlo/accounts returns 200; when nothing is configured, status=error."""
    resp = client.get("/api/monte-carlo/accounts")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert "status" in data
    if data["status"] == "success":
        assert "accounts" in data and isinstance(data["accounts"], list)
        assert "total" in data and isinstance(data["total"], (int, float))
    else:
        assert "message" in data


@pytest.mark.api
def test_monte_carlo_accounts_uses_builtin_trading_accounts_when_ghostfolio_disabled(client):
    """With Ghostfolio disabled, a built-in Trading account with holdings must still populate
    the account tiles and total (previously required an active Ghostfolio account)."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
            ("MCTEST", 100.0, "GBP"),
        )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("MC Builtin Test", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="MCTEST", currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

    # list_scope_accounts_with_values() (accounts/accounts_engine.py) is the shared account-tile
    # builder behind this endpoint — patch its own load_config, not api.routes'.
    with patch("accounts.accounts_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
        resp = client.get("/api/monte-carlo/accounts")

    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'MCTEST'")
        conn.commit()
    finally:
        conn.close()

    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert any(a["id"] == f"acct:{account_id}" for a in data["accounts"])
    assert data["total"] >= 1000.0


@pytest.mark.api
def test_performance_analytics_accounts_returns_200(client):
    """GET /api/performance-analytics/accounts returns 200; when nothing is configured, status=error."""
    resp = client.get("/api/performance-analytics/accounts")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert "status" in data
    if data["status"] == "success":
        assert "accounts" in data and isinstance(data["accounts"], list)
        assert "total" in data and isinstance(data["total"], (int, float))
    else:
        assert "message" in data


@pytest.mark.api
def test_performance_analytics_accounts_uses_builtin_trading_accounts_when_ghostfolio_disabled(client):
    """GET /api/performance-analytics/accounts shares the same account-tile builder as Monte
    Carlo — must also populate from a built-in Trading account with Ghostfolio disabled."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
            ("PAETEST", 100.0, "GBP"),
        )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("PAE Builtin Test", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="PAETEST", currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

    with patch("accounts.accounts_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
        resp = client.get("/api/performance-analytics/accounts")

    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'PAETEST'")
        conn.commit()
    finally:
        conn.close()

    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert any(a["id"] == f"acct:{account_id}" for a in data["accounts"])
    assert data["total"] >= 1000.0


# ── Portfolio Tearsheet (Performance Analytics) ────────────────────────────────

@pytest.mark.api
def test_performance_analytics_report_returns_200(client):
    """GET /api/performance-analytics/report returns 200 with a status field even when the
    requested scope has no holdings (status=error) or too little cached history (metrics=None)."""
    resp = client.get("/api/performance-analytics/report?account_id=all")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert "status" in data
    if data["status"] == "success" and data.get("metrics") is not None:
        for group in ("risk_adjusted_ratios", "drawdown_analytics",
                      "distribution_tail_stats", "win_loss_stats"):
            assert group in data["metrics"]
        for chart in ("underwater", "cumulative_growth", "monthly_heatmap", "histogram"):
            assert chart in data["charts"]


# ── Portfolio Optimizer ─────────────────────────────────────────────────────────

@pytest.mark.api
def test_portfolio_optimizer_accounts_returns_200(client):
    """GET /api/portfolio-optimizer/accounts shares the same account-tile builder as Monte
    Carlo/Tearsheet — must also populate from a built-in Trading account with Ghostfolio disabled."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
            ("POATEST", 100.0, "GBP"),
        )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("POA Builtin Test", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="POATEST", currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

    with patch("accounts.accounts_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
        resp = client.get("/api/portfolio-optimizer/accounts")

    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert any(a["id"] == f"acct:{account_id}" for a in data["accounts"])


@pytest.mark.api
def test_portfolio_optimizer_candidates_returns_held_and_watchlist(client):
    """GET /api/portfolio-optimizer/candidates marks held tickers held=True and Watchlist-only
    tickers held=False with current_weight 0.0."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item, remove_watchlist_ticker

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
            ("POCTEST", 100.0, "GBP"),
        )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("POC Builtin Test", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="POCTEST", currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "POCWATCH", company_name="POC Watch Co")
    try:
        with patch("risk.xray_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}}):
            resp = client.get(f"/api/portfolio-optimizer/candidates?account_id=acct:{account_id}")

        assert resp.status_code == 200
        data = _json(resp)
        assert data["status"] == "success"
        by_symbol = {c["symbol"]: c for c in data["candidates"]}
        assert by_symbol["POCTEST"]["held"] is True
        assert by_symbol["POCWATCH"]["held"] is False
        assert by_symbol["POCWATCH"]["current_weight"] == 0.0
    finally:
        remove_watchlist_ticker(wl["id"], "POCWATCH")


# ── Backup & Recovery ──────────────────────────────────────────────────────────

@pytest.mark.api
def test_backup_status_returns_200(client):
    """GET /api/backup/status must return 200 with the expected aggregate shape."""
    fake_status = {
        "last_backup": {"started_at": "2026-06-28 03:30:00", "finished_at": "2026-06-28 03:30:05",
                         "status": "success", "components": "data,models,database",
                         "destination": "/tmp/backups", "size_bytes": 1048576, "error_message": None},
        "stored_count": 2,
        "stored_size_bytes": 2097152,
        "backups": [{"filename": "backup_20260628_033000.tar.gz", "size_bytes": 1048576, "mtime": "2026-06-28 03:30:05"}],
    }
    with patch("api.routes_triggers.get_backup_status", return_value=fake_status):
        resp = client.get("/api/backup/status")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data.get("status") == "success"
    assert data["stored_count"] == 2
    assert data["last_backup"]["status"] == "success"
    assert len(data["backups"]) == 1


@pytest.mark.api
def test_get_learn_overview_returns_200(client):
    """GET /api/learn/overview must return 200 with levels, due_count, weak_terms."""
    resp = client.get("/api/learn/overview")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data.get("status") == "success"
    assert isinstance(data.get("levels"), list)
    from learn import learn_cards_seed
    assert len(data["levels"]) == len(learn_cards_seed.LEVELS)
    assert "due_count" in data
    assert "weak_terms" in data
    assert "total_learned" in data


@pytest.mark.api
def test_fx_status_reads_persisted_fresh_stale_and_missing_quotes(client, monkeypatch):
    import time
    from db.helpers import upsert_fx_quote
    from data_sources.types import Fetched
    from data_sources.yahoo_engine import yahoo_engine

    upsert_fx_quote("USDGBP=X", 0.75, time.time())
    upsert_fx_quote("EURGBP=X", 0.86, time.time() - 3600, fetched=Fetched(value=0.86, source="lsedata", fetched_at=time.time() - 3600))
    monkeypatch.setattr(yahoo_engine, "get_fx_rate", lambda *args, **kwargs: pytest.fail("status must not fetch"))
    data = client.get("/api/fx/status?currencies=USD,EUR,ZZZ,GBP,GBp").json()
    assert data["status"] == "success"
    quotes = {quote["pair"]: quote for quote in data["quotes"]}
    assert set(quotes) == {"USDGBP=X", "EURGBP=X", "ZZZGBP=X"}
    assert not quotes["USDGBP=X"]["stale"]
    assert quotes["EURGBP=X"]["stale"] and quotes["EURGBP=X"]["available"]
    assert quotes["ZZZGBP=X"]["updated_display"] is None
    assert [quotes[pair]["source_label"] for pair in ("USDGBP=X", "EURGBP=X", "ZZZGBP=X")] == [None, "LSE Data (London Strategic Edge)", None]
    assert all("stored_pair" not in quote for quote in data["quotes"])
    assert not quotes["ZZZGBP=X"]["available"]


@pytest.mark.api
@pytest.mark.parametrize("currencies", ["../USD", "usd", "USD,", "USD=X", "USD," * 40 + "USD"])
def test_fx_status_rejects_invalid_currencies(client, currencies):
    assert client.get("/api/fx/status", params={"currencies": currencies}).status_code == 422


@pytest.mark.api
def test_xray_returns_only_the_fixed_scope_message(client):
    from risk.xray_engine import XRayScopeUnavailable
    with patch("api.routes.assemble_xray_report", side_effect=XRayScopeUnavailable("no_holdings")):
        resp = client.get("/api/xray?account_id=all")
    assert resp.status_code == 503
    assert _json(resp)["error"] == "No holdings found for this scope (Ghostfolio and/or built-in accounts may be empty)."


@pytest.mark.api
@pytest.mark.parametrize("account_id", ["typo", "acct:abc", "acct:999999"])
def test_xray_refuses_unknown_account_with_404(client, account_id):
    resp = client.get("/api/xray", params={"account_id": account_id})
    assert resp.status_code == 404
    body = _json(resp)
    assert body["error"].startswith("Unknown account scope")
    assert account_id not in resp.text


@pytest.mark.api
def test_xray_hides_text_of_any_other_error(client):
    with patch("api.routes.assemble_xray_report", side_effect=RuntimeError("db at /home/user/secret.db is locked")):
        resp = client.get("/api/xray?account_id=all")
    assert resp.status_code == 500
    assert "secret.db" not in resp.text


@pytest.mark.api
def test_fundamentals_freshness_returns_the_engine_payload(client):
    payload = {"rows": [], "attention": [], "attention_total": 0, "scope_available": True, "thresholds": {}, "last_run": None}
    with patch("universe.universe_fundamentals_engine.fundamentals_freshness", return_value=payload):
        resp = client.get("/api/system/fundamentals-freshness")
    assert resp.status_code == 200
    assert resp.json() == {"status": "success", **payload}


@pytest.mark.api
def test_fundamentals_freshness_hides_text_of_any_error(client):
    with patch("universe.universe_fundamentals_engine.fundamentals_freshness", side_effect=RuntimeError("db at /home/user/secret.db is locked")):
        resp = client.get("/api/system/fundamentals-freshness")
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "message": "An internal error occurred. Check server logs for details."}
