"""
tests/api/test_03_api_post_endpoints.py  ── API POST ENDPOINTS

Verifies that every POST endpoint:
  1. Returns HTTP 200 (not a crash)
  2. Returns {"status": "success"} for action / trigger endpoints
  3. Returns a proper error response (not 500) for invalid input

"Trigger" endpoints (quant scan, ML training, sentiment, etc.) kick off
background tasks and return immediately — they are the most likely to
break after a code change without being obvious to the developer.

Endpoints that call external services (Ghostfolio, Nextcloud, yfinance)
have those services mocked to avoid network dependency.
"""

import itertools
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, AsyncMock

import pytest
from starlette.background import BackgroundTasks as _StarletteBackgroundTasks

from constants import POSITION_SIZING_GROUP_MAX_CHARS, POSITION_SIZING_INDEX_FUNDS_MAX, RESTART_WAIT_MAX_SEC, RESTART_WAIT_POLL_SEC

pytestmark = [pytest.mark.restore_tables("watchlist_target_changes", "account_transactions", "alert_state", "asset_profiles", "freetrade_listings", "market_pulse_cache", "market_universe", "quant_scan_states", "stock_signals", "system_notifications", "xray_returns_cache", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]



# ── helpers ───────────────────────────────────────────────────────────────────

def _json(resp) -> dict:
    try:
        return resp.json()
    except Exception as exc:
        raise AssertionError(
            f"Response is not valid JSON.\nStatus: {resp.status_code}\nBody: {resp.text[:500]}"
        ) from exc


def _assert_success(resp, endpoint: str):
    assert resp.status_code == 200, f"{endpoint}: Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", (
        f"{endpoint}: Expected {{status: 'success'}}, got: {data}"
    )


@pytest.fixture
def restore_config_file():
    import config as _config
    path = _config.SECRETS_PATH
    before = path.read_bytes() if path.exists() else None
    yield
    if before is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(before)
    _config._clear_config_cache()


# ── Index refresh ─────────────────────────────────────────────────────────────

@pytest.mark.api
@pytest.mark.parametrize("ticker", ["UK10YG", "TBILL-606"])
def test_post_index_refresh_rejects_non_yahoo_tickers_before_any_fetch(client, ticker):
    with patch("api.routes.fetch_and_save_pulse") as pulse, patch("api.routes.DataEngine") as engine:
        resp = client.post("/api/index/refresh", json={"ticker": ticker})
    assert resp.status_code == 422
    assert _json(resp)["status"] == "error"
    pulse.assert_not_called()
    engine.assert_not_called()


@pytest.mark.api
def test_post_index_refresh_still_refreshes_a_yahoo_index(client):
    with patch("api.routes.fetch_and_save_pulse") as pulse, \
         patch("api.routes.DataEngine") as engine, \
         patch("api.routes.QuantEngine"), \
         patch("api.routes.update_all_tail_risks"), \
         patch("api.routes.update_all_sentiment"):
        engine.return_value.fetch_and_save_data.return_value = True
        resp = client.post("/api/index/refresh", json={"ticker": "^GSPC"})
    _assert_success(resp, "/api/index/refresh")
    pulse.assert_called_once_with(["^GSPC"])


# ── Notification CRUD ─────────────────────────────────────────────────────────

@pytest.mark.api
def test_post_notifications_mark_read(client):
    """POST /api/notifications/mark-read must mark all notifications as read."""
    resp = client.post("/api/notifications/mark-read")
    _assert_success(resp, "POST /api/notifications/mark-read")


@pytest.mark.api
def test_post_notifications_purge(client):
    """POST /api/notifications/purge must delete all notifications without crashing."""
    resp = client.post("/api/notifications/purge")
    _assert_success(resp, "POST /api/notifications/purge")


@pytest.mark.api
def test_post_notifications_purge_then_latest_empty(client):
    """After purging, GET /api/notifications/latest must return an empty list."""
    client.post("/api/notifications/purge")
    resp = client.get("/api/notifications/latest")
    data = _json(resp)
    assert data["notifications"] == [], "Notifications list must be empty after purge"


# ── Background-task trigger endpoints ────────────────────────────────────────
# These endpoints add a task to FastAPI's BackgroundTasks queue and return
# immediately with {"status": "success"}.  The actual work is done in the
# background.  We verify the HTTP contract only.

TRIGGER_ENDPOINTS = [
    ("/api/trigger-quant-scan",          "Quant Scan"),
    ("/api/trigger-earnings-scan",       "Earnings Scan"),
    ("/api/trigger-universe-update",     "Universe Update"),
    ("/api/trigger-universe-quant-scan", "Universe Quant Scan"),
    ("/api/trigger-sentiment-scan",      "Sentiment Scan"),
    ("/api/ml/trigger-backfill",         "ML Historical Backfill"),
    ("/api/ml/trigger-training",         "ML Training"),
    ("/api/ml/trigger-inference",        "ML Inference"),
    ("/api/macro/init-pipeline",         "Macro Init Pipeline"),
    ("/api/macro/run-pipeline",          "Macro Run Pipeline"),
    ("/api/seasonality/run",            "Seasonal Windows"),
    ("/api/universe/sync-indices",       "Sync Indices"),
    ("/api/universe/sync-profiler",      "Sync Profiler"),
    ("/api/universe/deep-sync",          "Universe Deep Sync"),
    ("/api/update",                      "Full Data Update"),
    ("/api/sync-ghostfolio",             "Ghostfolio Sync"),
    ("/api/trigger-freetrade-sync",      "Freetrade Sync"),
    ("/api/news-feed/run-now",           "News Feed Run Now"),
    ("/api/backup/run",                  "Automated Backup"),
    ("/api/trigger-treasury-auction-check", "Treasury Auction Check"),
]


@pytest.mark.api
@pytest.mark.parametrize("endpoint,label", TRIGGER_ENDPOINTS, ids=[t[1] for t in TRIGGER_ENDPOINTS])
def test_trigger_endpoint_returns_success(client, endpoint, label):
    """
    Every background-task trigger must return HTTP 200 with status='success'.

    BackgroundTasks.add_task is patched to prevent the actual heavy work
    (yfinance downloads, ML training, etc.) from running during tests.
    We are only testing the HTTP contract here — that the handler does not
    crash before queuing the task and returning the response.
    """
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post(endpoint)
    assert resp.status_code == 200, f"{label}: Expected 200, got {resp.status_code}"
    data = _json(resp)
    assert data.get("status") == "success", (
        f"{label}: Expected {{status: 'success'}}, got: {data}"
    )


@pytest.mark.api
@pytest.mark.parametrize("endpoint,label", TRIGGER_ENDPOINTS, ids=[t[1] for t in TRIGGER_ENDPOINTS])
def test_trigger_endpoint_answers_409_busy_while_the_job_is_running(client, endpoint, label):
    """A manual trigger for a job that is already running is refused before any task is queued."""
    with patch("scheduling.scheduler_engine.is_job_running", return_value=True), \
         patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
        resp = client.post(endpoint)
    assert resp.status_code == 409, f"{label}: expected 409, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "busy"
    assert "already running" in data["message"]
    add_task.assert_not_called()


@pytest.mark.api
@pytest.mark.parametrize("endpoint", [
    "/api/ai-contagion/trigger", "/api/trap-monitor/run",
    "/api/bubble-radar/run", "/api/risk-orchestrator/run",
    "/api/pairs-spread/run", "/api/pairs-spread/run-universe", "/api/pattern-detection/run",
    "/api/pattern-detection/backfill", "/api/market-regime/run", "/api/sector-relative-momentum/run",
    "/api/predicted-movers/shortlist/run", "/api/forensic-scores/run-fetch", "/api/forensic-scores/run-score",
    "/api/xray/trigger", "/api/accounts/value-snapshot/trigger",
    "/api/accounts/treasury-bills/maturity-sweep/trigger", "/api/gfetcher/run-now", "/api/gfetcher/probe", "/api/finviz-news/run-now",
    "/api/markets/sector-performance/run", "/api/trigger-freetrade-enrichment", "/api/data-sources/collector/run", "/api/data-sources/check/run",
    "/api/test-analyst-alert",
])
def test_other_trigger_endpoints_answer_409_busy_while_the_job_is_running(client, endpoint):
    with patch("scheduling.scheduler_engine.is_job_running", return_value=True), \
         patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
        resp = client.post(endpoint)
    assert resp.status_code == 409, f"{endpoint}: expected 409, got {resp.status_code}"
    assert _json(resp)["status"] == "busy"
    add_task.assert_not_called()


@pytest.mark.api
def test_analyst_alert_route_returns_the_runners_message(client):
    with patch("api.routes_system.run_analyst_alert", return_value=(True, "Analyst action check complete. 2 new upgrade(s)/downgrade(s) alerted.")) as runner:
        resp = client.post("/api/test-analyst-alert")
    assert resp.status_code == 200
    assert _json(resp) == {"status": "success", "message": "Analyst action check complete. 2 new upgrade(s)/downgrade(s) alerted."}
    runner.assert_called_once_with()


@pytest.mark.api
def test_analyst_alert_route_reports_a_failed_run_as_500(client):
    with patch("api.routes_system.run_analyst_alert", return_value=(False, "System Crash: see application log for details.")):
        resp = client.post("/api/test-analyst-alert")
    assert resp.status_code == 500
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_analyst_alert_route_refuses_while_the_job_runs_and_never_calls_the_runner(client):
    with patch("scheduling.scheduler_engine.is_job_running", return_value=True), \
         patch("api.routes_system.run_analyst_alert") as runner:
        resp = client.post("/api/test-analyst-alert")
    assert resp.status_code == 409 and _json(resp)["status"] == "busy"
    runner.assert_not_called()


@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["/api/trap-monitor/run", "/api/bubble-radar/run", "/api/backup/run"])
def test_trigger_endpoints_answer_409_while_a_restore_is_in_progress(client, endpoint):
    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True), \
         patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
        resp = client.post(endpoint)
    assert resp.status_code == 409
    data = _json(resp)
    assert data["status"] == "busy"
    assert "restore is in progress" in data["message"]
    add_task.assert_not_called()


@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["/api/system/restart", "/api/system/force-restart"])
def test_restart_is_refused_while_a_restore_is_in_progress(client, step_up_headers, endpoint):
    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True), \
         patch("api.routes_system.execute_restart", new=AsyncMock()) as mock_restart:
        resp = client.post(endpoint, headers=step_up_headers)
    assert resp.status_code == 409
    assert "restore is in progress" in _json(resp)["message"]
    mock_restart.assert_not_called()


@pytest.mark.api
@pytest.mark.parametrize("endpoint, body", [
    ("/api/watchlist/add", {"ticker": "AAPL"}),
    ("/api/strategy-backtester/run", {}),
    ("/api/accounts", {"name": "Restore Guard"}),
    ("/api/accounts/1/transactions", {}),
])
def test_state_changing_routes_that_queue_tasks_are_refused_during_a_restore(client, endpoint, body):
    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True), \
         patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
        resp = client.post(endpoint, json=body)
    assert resp.status_code == 409, f"{endpoint}: expected 409, got {resp.status_code}"
    data = _json(resp)
    assert data["status"] == "busy"
    assert "restore is in progress" in data["message"]
    add_task.assert_not_called()


@pytest.mark.api
def test_account_reads_still_work_during_a_restore(client):
    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
        resp = client.get("/api/accounts")
    assert resp.status_code != 409


@pytest.mark.api
def test_every_accounts_route_that_queues_a_task_sits_behind_the_restore_refusal():
    import api.routes_accounts
    import api.routes_pension
    from api.deps import refuse_writes_during_restore

    for router in (api.routes_accounts.accounts_router, api.routes_pension.pension_router):
        assert any(d.dependency is refuse_writes_during_restore for d in router.dependencies)


@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["/api/system/restart", "/api/system/force-restart"])
def test_a_queued_restart_holds_the_restore_off_until_it_is_released(client, step_up_headers, endpoint, restart_env):
    from scheduling import scheduler_engine

    with patch("api.routes_system.execute_restart", new=AsyncMock()):
        resp = client.post(endpoint, headers=step_up_headers)
    assert resp.status_code == 200
    try:
        with scheduler_engine.scheduler_quiesced() as running:
            assert list(running) == [scheduler_engine.RESTART_ACTIVITY_NAME]
    finally:
        scheduler_engine.release_restart()
    with scheduler_engine.scheduler_quiesced() as running:
        assert running == {}


@pytest.mark.api
@pytest.mark.parametrize("started,status,body", [(True, 200, "success"), (False, 409, "busy")])
def test_trigger_freetrade_enrichment_starts_a_run_or_answers_busy(client, started, status, body):
    with patch("api.routes_triggers.start_freetrade_enrichment", return_value=started) as start:
        resp = client.post("/api/trigger-freetrade-enrichment")
    assert resp.status_code == status
    assert _json(resp)["status"] == body
    start.assert_called_once_with()


def _seed_eu_listing(symbol, status="pending", **cols):
    from db.database import get_connection

    cols = {"status": status, **cols}
    conn = get_connection()
    try:
        names = ", ".join(["country", "symbol", *cols])
        marks = ", ".join("?" * (len(cols) + 2))
        conn.execute(f"INSERT OR REPLACE INTO freetrade_listings ({names}) VALUES ({marks})", ("FI", symbol, *cols.values()))
        conn.commit()
    finally:
        conn.close()


def _eu_status(symbol):
    from db.database import get_connection

    conn = get_connection()
    try:
        return conn.execute("SELECT status, ticker FROM freetrade_listings WHERE symbol = ?", (symbol,)).fetchone()
    finally:
        conn.close()


@pytest.mark.api
def test_freetrade_eu_mapping_sets_and_clears_a_manual_ticker(client):
    _seed_eu_listing("ZZAPIKh", currency="EUR")
    info = {"regularMarketPrice": 8.1, "exchange": "HEL", "currency": "EUR"}
    with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=info):
        resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": "zzapik.he"})
    assert resp.status_code == 200, resp.text
    body = _json(resp)
    assert body["ticker"] == "ZZAPIK.HE" and "ZZAPIK.HE" in body["message"]
    assert tuple(_eu_status("ZZAPIKh")) == ("manual", "ZZAPIK.HE")

    resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": "  "})
    assert resp.status_code == 200, resp.text
    assert _json(resp)["ticker"] is None and "cleared" in _json(resp)["message"]
    assert tuple(_eu_status("ZZAPIKh")) == ("pending", None)


@pytest.mark.api
@pytest.mark.parametrize("ticker", ["ZZAPIK.HE", None])
def test_freetrade_eu_mapping_response_status_is_success_per_the_api_convention(client, ticker):
    _seed_eu_listing("ZZAPIKh", currency="EUR")
    info = {"regularMarketPrice": 8.1, "exchange": "HEL", "currency": "EUR"}
    with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=info):
        resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": ticker})
    assert resp.status_code == 200 and _json(resp)["status"] == "success"


@pytest.mark.api
def test_freetrade_eu_mapping_answers_404_for_an_unknown_entry(client):
    resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZNOPEh", "ticker": "ZZNOPE.HE"})
    assert resp.status_code == 404
    assert _json(resp)["status"] == "error"


@pytest.mark.api
@pytest.mark.parametrize("ticker,info,fragment", [
    ("ZZAPIK.L", None, "covered EU venue"),
    ("ZZAPIK.HE", {"regularMarketPrice": None, "currency": "EUR"}, "no quote"),
    ("ZZAPIK.HE", {"regularMarketPrice": 1.0, "currency": "SEK"}, "another currency"),
])
def test_freetrade_eu_mapping_answers_422_with_the_reason_and_stores_nothing(client, ticker, info, fragment):
    _seed_eu_listing("ZZAPIKh", currency="EUR")
    with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=info):
        resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": ticker})
    assert resp.status_code == 422
    assert fragment in _json(resp)["message"]
    assert tuple(_eu_status("ZZAPIKh")) == ("pending", None)


@pytest.mark.api
def test_freetrade_eu_mapping_answers_503_with_fixed_text_when_yahoo_fails(client):
    _seed_eu_listing("ZZAPIKh")
    with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", side_effect=RuntimeError("secret detail")):
        resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": "ZZAPIK.HE"})
    assert resp.status_code == 503
    assert "secret detail" not in resp.text
    assert tuple(_eu_status("ZZAPIKh")) == ("pending", None)


@pytest.mark.api
def test_freetrade_eu_mapping_answers_500_not_503_when_the_failure_is_not_yahoo(client):
    """A database failure is not reported as Yahoo being unreachable."""
    _seed_eu_listing("ZZAPIKh")
    with patch("api.routes_triggers.set_manual_mapping", side_effect=RuntimeError("database is locked")):
        resp = client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "ZZAPIKh", "ticker": "ZZAPIK.HE"})
    assert resp.status_code == 500
    assert "database is locked" not in resp.text


@pytest.mark.api
@pytest.mark.parametrize("body", [
    {"country": "fi", "symbol": "X", "ticker": None},
    {"country": "FIN", "symbol": "X"},
    {"country": "FI", "symbol": ""},
    {"country": "FI", "symbol": "X" * 33},
    {"country": "FI", "symbol": "X", "ticker": "T" * 33},
    {"symbol": "X"},
])
def test_freetrade_eu_mapping_rejects_a_malformed_body(client, body):
    resp = client.post("/api/universe/freetrade-mapping", json=body)
    assert resp.status_code == 422


@pytest.mark.api
def test_freetrade_eu_mapping_needs_a_login(raw_client):
    resp = raw_client.post("/api/universe/freetrade-mapping", json={"country": "FI", "symbol": "X", "ticker": None})
    assert resp.status_code in (302, 401, 403)


@pytest.mark.api
def test_a_restart_that_loses_the_race_to_a_restore_is_refused(client, step_up_headers):
    from scheduling import scheduler_engine

    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=False), \
         patch("scheduling.scheduler_engine.claim_restart", return_value=False), \
         patch("api.routes_system.execute_restart", new=AsyncMock()) as mock_restart:
        resp = client.post("/api/system/force-restart", headers=step_up_headers)
    assert resp.status_code == 409
    assert "restore is in progress" in _json(resp)["message"]
    mock_restart.assert_not_called()


@pytest.mark.api
def test_every_manual_job_route_checks_the_running_guard():
    """A route that queues run_manual_job must call job_busy_response in the same function."""
    import ast
    unguarded = []
    for path in sorted(Path(__file__).resolve().parents[2].glob("api/routes*.py")):
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            if "run_manual_job" in names and "job_busy_response" not in names:
                unguarded.append(f"{path.name}:{fn.name}")
    assert unguarded == []


# ── Settings ──────────────────────────────────────────────────────────────────

@pytest.mark.api
def test_post_settings_with_valid_payload(client, step_up_headers):
    """POST /api/settings with a valid partial payload must return status=success."""
    payload = {
        "UI_PREFERENCES": {
            "LIVE_PORTFOLIO": True,
            "LIVE_WATCHLIST": True,
            "LIVE_DETAILS": False,
            "REFRESH_RATE": 30,
            "FREETRADE_ONLY_MODE": False,
        }
    }
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success, got: {data}"


@pytest.mark.api
@pytest.mark.parametrize("value", [False, True])
def test_post_settings_persists_settings_auto_collapse(client, step_up_headers, value):
    """POST /api/settings must persist UI_PREFERENCES.SETTINGS_AUTO_COLLAPSE for both bool values."""
    import config as _config
    resp = client.post("/api/settings", json={"UI_PREFERENCES": {"SETTINGS_AUTO_COLLAPSE": value}}, headers=step_up_headers)
    assert resp.status_code == 200, resp.text
    assert _json(resp).get("status") == "success"
    assert _config.load_config()["UI_PREFERENCES"]["SETTINGS_AUTO_COLLAPSE"] is value


@pytest.mark.api
def test_post_settings_rejects_non_bool_settings_auto_collapse(client, step_up_headers):
    resp = client.post("/api/settings", json={"UI_PREFERENCES": {"SETTINGS_AUTO_COLLAPSE": "maybe"}}, headers=step_up_headers)
    assert resp.status_code == 422


@pytest.mark.api
def test_post_settings_persists_cpu_reserved_cores(client, step_up_headers):
    import config as _config
    original = _config.load_config()["CPU_RESERVED_CORES"]
    try:
        resp = client.post("/api/settings", json={"CPU_RESERVED_CORES": 2}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["CPU_RESERVED_CORES"] == 2
    finally:
        client.post("/api/settings", json={"CPU_RESERVED_CORES": original}, headers=step_up_headers)


@pytest.mark.api
@pytest.mark.parametrize("value", [-1, 65])
def test_post_settings_rejects_cpu_reserved_cores_out_of_range(client, step_up_headers, value):
    resp = client.post("/api/settings", json={"CPU_RESERVED_CORES": value}, headers=step_up_headers)
    assert resp.status_code == 422


@pytest.mark.api
def test_post_settings_with_account_currencies(client, step_up_headers):
    """POST /api/settings with ACCOUNT_CURRENCIES must persist and round-trip via load_config."""
    import config as _config
    payload = {"ACCOUNT_CURRENCIES": ["GBP", "GBp", "USD", "EUR", "JPY"]}
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    assert _config.load_config().get("ACCOUNT_CURRENCIES") == ["GBP", "GBp", "USD", "EUR", "JPY"]


@pytest.mark.api
def test_post_settings_with_notification_routing(client, step_up_headers):
    """POST /api/settings with NOTIFICATION_ROUTING must persist and round-trip via load_config."""
    import config as _config
    payload = {
        "NOTIFICATION_ROUTING": {
            "crash_alert": {"log_file": True, "in_app": True, "nextcloud_talk": False},
            "quant_analysis_job": {"log_file": False, "in_app": True, "nextcloud_talk": True},
        }
    }
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    routing = _config.load_config().get("NOTIFICATION_ROUTING", {})
    assert routing.get("crash_alert", {}).get("nextcloud_talk") is False
    assert routing.get("quant_analysis_job", {}).get("nextcloud_talk") is True


@pytest.mark.api
def test_post_settings_round_trips_the_heat_index_limits(client, step_up_headers):
    import config as _config
    defaults = _config.DEFAULT_CONFIG["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"]
    changed = {"VAR_PCT_INDEX_RED": 3.5, "WEIGHTED_CORR_YELLOW": 0.4, "WEIGHTED_CORR_RED": 0.8,
               "PORTFOLIO_DRAWDOWN_PCT_YELLOW": 12.0, "PORTFOLIO_DRAWDOWN_PCT_RED": 25.0}

    def save(thresholds):
        payload = {"SCHEDULING": {"RISK_ORCHESTRATOR": {"THRESHOLDS": thresholds}}}
        return client.post("/api/settings", json=payload, headers=step_up_headers)

    try:
        assert _json(save(changed))["status"] == "success"
        stored = _config.load_config()["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"]
        assert {key: stored[key] for key in changed} == changed
    finally:
        save({key: defaults[key] for key in changed})


@pytest.mark.api
def test_post_settings_with_risk_orchestrator(client, step_up_headers):
    """POST /api/settings with SCHEDULING.RISK_ORCHESTRATOR (weights/thresholds) and
    RISK_ORCHESTRATOR_DIGEST must persist and round-trip via load_config — regression for a
    bug where SchedulingConfig had no RISK_ORCHESTRATOR field at all, so the whole block was
    silently dropped by Pydantic on every save."""
    import config as _config
    payload = {
        "SCHEDULING": {
            "RISK_ORCHESTRATOR": {
                "ENABLED": True,
                "TIME": "20:05",
                "WEIGHTS": {"VAR": 0.5, "CORRELATION": 0.25, "DRAWDOWN": 0.25},
                "THRESHOLDS": {"PHI_YELLOW": 35, "PHI_RED": 70},
            },
            "RISK_ORCHESTRATOR_DIGEST": {"ENABLED": True, "TIME": "20:20"},
        }
    }
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    scheduling = _config.load_config().get("SCHEDULING", {})
    ro = scheduling.get("RISK_ORCHESTRATOR", {})
    assert ro.get("TIME") == "20:05"
    assert ro.get("WEIGHTS", {}).get("VAR") == 0.5
    assert ro.get("THRESHOLDS", {}).get("PHI_YELLOW") == 35
    digest = scheduling.get("RISK_ORCHESTRATOR_DIGEST", {})
    assert digest.get("ENABLED") is True
    assert digest.get("TIME") == "20:20"


@pytest.mark.api
def test_post_settings_anomaly_alerts_round_trips(client, step_up_headers):
    """NOTIFICATIONS.ANOMALY_ALERTS ENABLED and MIN_PERCENTILE must persist without dropping sibling keys."""
    import config as _config
    original = _config.load_config().get("NOTIFICATIONS", {}).get("ANOMALY_ALERTS", {})
    try:
        resp = client.post("/api/settings", json={"NOTIFICATIONS": {"ANOMALY_ALERTS": {"ENABLED": False, "TIME": "23:15", "MIN_PERCENTILE": 0.5}}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        saved = _config.load_config()["NOTIFICATIONS"]
        assert saved["ANOMALY_ALERTS"]["ENABLED"] is False
        assert saved["ANOMALY_ALERTS"]["MIN_PERCENTILE"] == 0.5
        assert saved["ANOMALY_ALERTS"]["TIME"] == "23:15"
        assert "CRASH_ALERTS" in saved
    finally:
        client.post("/api/settings", json={"NOTIFICATIONS": {"ANOMALY_ALERTS": {k: original[k] for k in ("ENABLED", "TIME", "MIN_PERCENTILE") if k in original}}}, headers=step_up_headers)


@pytest.mark.api
@pytest.mark.parametrize("value", [1.0, 0.49, 1.5, -0.1])
def test_post_settings_rejects_out_of_range_anomaly_percentile(client, step_up_headers, value):
    resp = client.post("/api/settings", json={"NOTIFICATIONS": {"ANOMALY_ALERTS": {"MIN_PERCENTILE": value}}}, headers=step_up_headers)
    assert resp.status_code == 422, resp.text


@pytest.mark.api
def test_post_settings_with_xray_risk_cache_time_round_trips(client, step_up_headers):
    """SCHEDULING.XRAY_RISK_CACHE must be a field of SchedulingConfig, or Pydantic drops the X-ray Risk Cache run time on every save."""
    import config as _config
    original = _config.load_config().get("SCHEDULING", {}).get("XRAY_RISK_CACHE", {}).get("TIME", "19:00")
    try:
        resp = client.post("/api/settings", json={"SCHEDULING": {"XRAY_RISK_CACHE": {"DAYS": ["mon", "tue", "wed", "thu", "fri"], "TIME": "23:00"}}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["SCHEDULING"]["XRAY_RISK_CACHE"]["TIME"] == "23:00"
    finally:
        client.post("/api/settings", json={"SCHEDULING": {"XRAY_RISK_CACHE": {"TIME": original}}}, headers=step_up_headers)


@pytest.mark.api
def test_post_settings_with_macro_actuals_fill_round_trips_and_rejects_bad_times(client, step_up_headers):
    """SCHEDULING.MACRO_ENGINE must keep the Macro Actuals Fill switch and its two Eastern Time runs, and reject a malformed time."""
    import config as _config
    original = _config.load_config().get("SCHEDULING", {}).get("MACRO_ENGINE", {})
    block = {"ACTUALS_ENABLED": False, "ACTUALS_AM_TIME": "09:30", "ACTUALS_PM_TIME": "12:05"}
    try:
        resp = client.post("/api/settings", json={"SCHEDULING": {"MACRO_ENGINE": block}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        saved = _config.load_config()["SCHEDULING"]["MACRO_ENGINE"]
        assert {k: saved[k] for k in block} == block
        bad = client.post("/api/settings", json={"SCHEDULING": {"MACRO_ENGINE": {"ACTUALS_AM_TIME": "9:15"}}}, headers=step_up_headers)
        assert bad.status_code == 422
    finally:
        restore = {k: original.get(k, v) for k, v in {"ACTUALS_ENABLED": True, "ACTUALS_AM_TIME": "09:15", "ACTUALS_PM_TIME": "11:00"}.items()}
        client.post("/api/settings", json={"SCHEDULING": {"MACRO_ENGINE": restore}}, headers=step_up_headers)


@pytest.mark.api
def test_post_settings_with_stable_shortlist_round_trips(client, step_up_headers):
    """POST /api/settings with SCHEDULING.STABLE_SHORTLIST must persist every field and reload the scheduler."""
    import config as _config
    block = {"ENABLED": True, "DAYS": ["thu"], "TIME": "20:15", "TOPK": 8, "N_DROP": 3, "HOLD_THRESH": 1,
             "SECTOR_CAP": 3, "MAX_SIGNAL_AGE_DAYS": 5, "MIN_QUANT_SCORE": 60}
    resp = client.post("/api/settings", json={"SCHEDULING": {"STABLE_SHORTLIST": block}},
                       headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    saved = _config.load_config()["SCHEDULING"]["STABLE_SHORTLIST"]
    assert {k: saved[k] for k in block} == block


@pytest.mark.api
def test_post_settings_with_seasonality_round_trips(client, step_up_headers):
    """POST /api/settings with SCHEDULING.SEASONALITY must persist every field and reload the scheduler."""
    import config as _config
    block = {"ENABLED": True, "DAYS": ["sat"], "TIME": "08:45"}
    resp = client.post("/api/settings", json={"SCHEDULING": {"SEASONALITY": block}}, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    saved = _config.load_config()["SCHEDULING"]["SEASONALITY"]
    assert {k: saved[k] for k in block} == block


@pytest.mark.api
@pytest.mark.parametrize("field,value", [
    ("TOPK", 0), ("TOPK", 51), ("N_DROP", -1), ("HOLD_THRESH", 13), ("SECTOR_CAP", 0),
    ("MAX_SIGNAL_AGE_DAYS", 0), ("MIN_QUANT_SCORE", 101),
])
def test_post_settings_rejects_out_of_range_stable_shortlist_values(client, step_up_headers, field, value):
    """The Stable Shortlist turnover settings are bounded at the settings boundary."""
    resp = client.post("/api/settings", json={"SCHEDULING": {"STABLE_SHORTLIST": {field: value}}},
                       headers=step_up_headers)
    assert resp.status_code == 422, f"{field}={value} → {resp.status_code}"


@pytest.mark.api
@pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "NaN", "1e999"])
@pytest.mark.parametrize("template", [
    '{"POSITION_SIZING": {"GAP_PCT": %s}}',
    '{"REPORTS_DEFAULTS": {"DIV_MIN_YIELD": %s}}',
    '{"SCHEDULING": {"SYNC_INDICES": {"FLASH_CRASH_THRESHOLD": %s}}}',
    '{"SCHEDULING": {"RISK_ORCHESTRATOR": {"WEIGHTS": {"VAR": %s}}}}',
    '{"NOTIFICATIONS": {"CRASH_ALERTS": {"DROP_PERCENT": %s}}}',
    '{"NOTIFICATIONS": {"PATTERN_DETECTION_ALERTS": {"HEAD_SHOULDERS": {"NUM_STD": %s}}}}',
    '{"XRAY_TARGETS": {"concentration_targets": {"max_single_position_pct": %s}}}',
    '{"NOTIFICATION_ROUTING": {"sentiment": {"weight": %s}}}',
    '{"FREETRADE_MAPPINGS": {"EXCHANGES": {"XLON": %s}}}',
    '{"UI_PREFERENCES": {"PORTFOLIO_VIEWS": [{"name": "v", "min": %s}]}}',
    '{"GHOSTFOLIO_ACCOUNTS": {"discovered": [{"id": "a", "balance": %s}]}}',
])
def test_post_settings_rejects_non_finite_numbers(client, step_up_headers, template, literal):
    """A non-finite number anywhere in the settings body, typed or free-form, is a 422 and never reaches config.json."""
    headers = {**step_up_headers, "Content-Type": "application/json"}
    resp = client.post("/api/settings", content=template % literal, headers=headers)
    assert resp.status_code == 422, f"{template % literal} → {resp.status_code}"


@pytest.mark.api
def test_post_settings_still_accepts_finite_numbers_in_free_form_blocks(client, step_up_headers, restore_config_file):
    import config as _config
    payload = {"XRAY_TARGETS": {"concentration_targets": {"max_single_position_pct": 22.5}},
               "POSITION_SIZING": {"GAP_PCT": 45.5}}
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    saved = _config.load_config()
    assert saved["XRAY_TARGETS"]["concentration_targets"]["max_single_position_pct"] == 22.5
    assert saved["POSITION_SIZING"]["GAP_PCT"] == 45.5


@pytest.mark.api
def test_post_settings_with_crash_alerts_flash_crash_threshold(client, step_up_headers):
    """POST /api/settings with NOTIFICATIONS.CRASH_ALERTS.FLASH_CRASH_THRESHOLD must persist and
    round-trip via load_config — regression for a bug where NotificationItemConfig had no
    FLASH_CRASH_THRESHOLD field, so the Crash & Moonshot Alerts card's Flash Crash Threshold
    input was silently dropped on every save and alerts/crash_engine.py always ran on the hardcoded
    3.0 default."""
    import config as _config
    payload = {
        "NOTIFICATIONS": {
            "CRASH_ALERTS": {
                "DROP_PERCENT": 6.0,
                "DROP_DAYS": 3,
                "SMA_LENGTH": 10,
                "SMA_GAP_PERCENT": 2.0,
                "FLASH_CRASH_THRESHOLD": 4.5,
            }
        }
    }
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    block = _config.load_config().get("NOTIFICATIONS", {}).get("CRASH_ALERTS", {})
    assert block.get("FLASH_CRASH_THRESHOLD") == 4.5


@pytest.mark.api
def test_post_settings_with_risk_orchestrator_alerts(client, step_up_headers):
    """POST /api/settings with NOTIFICATIONS.RISK_ORCHESTRATOR_ALERTS (Pillar C2's shared
    cooldown block for PHI/correlation/stop-breach escalations) must persist and round-trip."""
    import config as _config
    payload = {
        "NOTIFICATIONS": {
            "RISK_ORCHESTRATOR_ALERTS": {
                "ENABLED": True, "COOLDOWN_MINUTES": 45.0, "RETRIGGER_PERCENT": 4.0, "REARM_PERCENT": 8.0,
            }
        }
    }
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    block = _config.load_config().get("NOTIFICATIONS", {}).get("RISK_ORCHESTRATOR_ALERTS", {})
    assert block.get("ENABLED") is True
    assert block.get("COOLDOWN_MINUTES") == 45.0
    assert block.get("RETRIGGER_PERCENT") == 4.0
    assert block.get("REARM_PERCENT") == 8.0


@pytest.mark.api
def test_post_settings_with_pairs_spread_alerts_switch(client, step_up_headers):
    """The Pairs Spread Monitor alert switch must persist and round-trip through POST /api/settings."""
    import config as _config
    for enabled in (True, False):
        payload = {"NOTIFICATIONS": {"PAIRS_SPREAD_MONITOR_ALERTS": {"ENABLED": enabled}}}
        resp = client.post("/api/settings", json=payload, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["NOTIFICATIONS"]["PAIRS_SPREAD_MONITOR_ALERTS"]["ENABLED"] is enabled


@pytest.mark.api
def test_post_settings_ghostfolio_disabled_purges_files_and_clears_accounts(client, step_up_headers):
    """POST /api/settings with GHOSTFOLIO_ENABLED=False must purge portfolio.json/watchlist.json,
    clear GHOSTFOLIO_ACCOUNTS, and force GHOSTFOLIO_SYNC.ENABLED off."""
    import config as _config
    payload = {
        "GHOSTFOLIO_ENABLED": False,
        "GHOSTFOLIO_ACCOUNTS": {"discovered": [{"id": "acc-1", "name": "Test", "currency": "GBP"}], "active": ["acc-1"]},
        "SCHEDULING": {"GHOSTFOLIO_SYNC": {"ENABLED": True, "FREQUENCY": "mon-fri", "INTERVAL_HOURS": 0, "TIME": "06:00"}},
    }
    with patch("api.routes_system.purge_ghostfolio_files") as mock_purge:
        resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    assert _json(resp).get("status") == "success"
    mock_purge.assert_called_once()
    cfg = _config.load_config()
    assert cfg.get("GHOSTFOLIO_ENABLED") is False
    assert cfg.get("GHOSTFOLIO_ACCOUNTS") == {"discovered": [], "active": []}
    assert cfg.get("SCHEDULING", {}).get("GHOSTFOLIO_SYNC", {}).get("ENABLED") is False


@pytest.mark.api
def test_post_settings_ghostfolio_enabled_does_not_purge(client, step_up_headers):
    """POST /api/settings with GHOSTFOLIO_ENABLED=True must not touch portfolio.json/watchlist.json."""
    payload = {"GHOSTFOLIO_ENABLED": True}
    with patch("api.routes_system.purge_ghostfolio_files") as mock_purge:
        resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200
    assert _json(resp).get("status") == "success"
    mock_purge.assert_not_called()


def _post_sizing(client, headers, **sizing):
    return client.post("/api/settings", json={"POSITION_SIZING": sizing}, headers=headers)


def _saved_sizing():
    import config as _config
    return _config.load_config()["POSITION_SIZING"]


@pytest.mark.api
def test_post_settings_with_position_sizing(client, step_up_headers, restore_config_file):
    values = {"DEFAULT_ACCOUNT": "acct:1", "RISK_PER_POSITION_PCT": 0.5, "STOP_MULTIPLE": 3.0, "GAP_PCT": 40.0,
              "PURCHASE_CAP_PCT": 4.0, "SHARE_CAP_PCT": 8.0, "FUND_CAP_PCT": 25.0}
    resp = _post_sizing(client, step_up_headers, **values)
    _assert_success(resp, "/api/settings")
    assert {key: _saved_sizing()[key] for key in values} == values


@pytest.mark.api
def test_post_settings_saves_index_funds_and_a_shorter_list_stays_shorter(client, step_up_headers, restore_config_file):
    sent = [{"TICKER": "zzfunda.l", "GROUP": "  World  "}, {"TICKER": "ZZFUNDB.L", "GROUP": "World"}]
    stored = [{"TICKER": "ZZFUNDA.L", "GROUP": "World"}, {"TICKER": "ZZFUNDB.L", "GROUP": "World"}]
    for funds, expected in ((sent, stored), (sent[:1], stored[:1]), ([], [])):
        _assert_success(_post_sizing(client, step_up_headers, INDEX_FUNDS=funds), "/api/settings")
        assert _saved_sizing()["INDEX_FUNDS"] == expected


@pytest.mark.api
@pytest.mark.parametrize("sizing", [
    *({key: value} for key, maximum in (("RISK_PER_POSITION_PCT", 100), ("STOP_MULTIPLE", 20), ("GAP_PCT", 100),
                                        ("PURCHASE_CAP_PCT", 100), ("SHARE_CAP_PCT", 100), ("FUND_CAP_PCT", 100))
      for value in (0, maximum + 0.5)),
    {"INDEX_FUNDS": [{"TICKER": "zzfunda.l", "GROUP": "World"}, {"TICKER": "ZZFUNDA.L", "GROUP": "Europe"}]},
    {"INDEX_FUNDS": [{"TICKER": "ZZFUNDA.L", "GROUP": "  "}]},
    {"INDEX_FUNDS": [{"TICKER": "../x", "GROUP": "World"}]},
    {"INDEX_FUNDS": [{"TICKER": "ZZFUNDA.L", "GROUP": "x" * (POSITION_SIZING_GROUP_MAX_CHARS + 1)}]},
    {"INDEX_FUNDS": [{"TICKER": f"ZZ{i}.L", "GROUP": "World"} for i in range(POSITION_SIZING_INDEX_FUNDS_MAX + 1)]},
])
def test_post_settings_refuses_a_bad_position_sizing_value(client, step_up_headers, restore_config_file, sizing):
    before = _saved_sizing()
    resp = _post_sizing(client, step_up_headers, **sizing)
    assert resp.status_code == 422, resp.text
    assert _saved_sizing() == before


# ── Watchlist (native store, no Ghostfolio) ──────────────────────────────────

@pytest.mark.api
def test_post_watchlist_add_with_mock(client):
    """POST /api/watchlist/add inserts into watchlist_items (Yahoo profile/history calls mocked out)."""
    from db import database as _db
    fake_meta = {"company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker"),
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "AAPL"})
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"
    wl = _db.get_watchlist_account()
    assert "AAPL" in _db.get_watchlist_tickers()
    _db.remove_watchlist_ticker(wl["id"], "AAPL")


@pytest.mark.api
def test_post_watchlist_add_unknown_ticker_triggers_yahoo_fetch(client):
    """A ticker with no existing asset_profiles row must get an immediate profile + price-history
    fetch queued, not wait for the next nightly scan cycle."""
    from db import database as _db
    fake_meta = {"company_name": "Zzz Corp.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "ZZZNOTREAL3"})
    assert resp.status_code == 200
    mock_profile.assert_called_once_with("ZZZNOTREAL3")
    mock_fetch.assert_called_once_with("ZZZNOTREAL3")

    wl = _db.get_watchlist_account()
    _db.remove_watchlist_ticker(wl["id"], "ZZZNOTREAL3")


@pytest.mark.api
def test_post_watchlist_add_known_ticker_skips_yahoo_fetch(client):
    """A ticker that already has an asset_profiles row must not re-trigger a background fetch."""
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)",
            ("AAPL", "Apple Inc."),
        )
        conn.commit()
    finally:
        conn.close()

    fake_meta = {"company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("accounts.accounts_engine.has_cached_fundamentals", return_value=True),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "AAPL"})
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_not_called()

    wl = _db.get_watchlist_account()
    _db.remove_watchlist_ticker(wl["id"], "AAPL")


@pytest.mark.api
def test_post_watchlist_add_known_ticker_without_fundamentals_dump_fetches_it(client):
    """A universe-scraped ticker has a profile but no fundamentals dump; analysing it without one would write
    USD/EQUITY/Unknown defaults over the profile, so the add queues the fetch (the same gates as the Accounts route)."""
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)", ("ZZNODUMP", "No Dump Inc."))
        conn.commit()
    finally:
        conn.close()
    fake_meta = {"company_name": "No Dump Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("accounts.accounts_engine.has_cached_fundamentals", return_value=False),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "ZZNODUMP"})
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_called_once_with("ZZNODUMP")
    _db.remove_watchlist_ticker(_db.get_watchlist_account()["id"], "ZZNODUMP")
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'ZZNODUMP'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.api
def test_post_watchlist_add_ticker_excluded_from_yahoo_is_added_without_a_fetch(client):
    from db import database as _db
    fake_meta = {"company_name": None, "currency": None, "quote_type": None, "exchange": None}
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("accounts.accounts_engine.is_excluded_from_yahoo_fetch", return_value=True),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine") as mock_engine,
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "ZZEXCLUDED"})
    assert resp.status_code == 200
    assert "ZZEXCLUDED" in _db.get_watchlist_tickers()
    mock_profile.assert_not_called()
    mock_fetch.assert_not_called()
    mock_engine.assert_not_called()
    _db.remove_watchlist_ticker(_db.get_watchlist_account()["id"], "ZZEXCLUDED")


@pytest.mark.api
def test_post_watchlist_add_missing_stock_signals_row_triggers_analyze(client):
    """A ticker that's already 'known' (asset_profiles exists) but has no stock_signals row yet
    (e.g. profile/parquet were fetched but the quant scan never ran) must still get an immediate
    analyze_ticker() call queued — otherwise it silently never appears on the Watchlist page,
    since that page's query filters FROM stock_signals."""
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)",
            ("ZZANALYZEME", "Analyze Me Inc."),
        )
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZANALYZEME'")
        conn.commit()
    finally:
        conn.close()

    fake_meta = {"company_name": "Analyze Me Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    mock_engine = MagicMock()
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("accounts.accounts_engine.has_cached_fundamentals", return_value=True),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "ZZANALYZEME"})
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_not_called()
    mock_engine.analyze_ticker.assert_called_once_with("ZZANALYZEME")

    wl = _db.get_watchlist_account()
    _db.remove_watchlist_ticker(wl["id"], "ZZANALYZEME")
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'ZZANALYZEME'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.api
def test_post_watchlist_add_existing_stock_signals_row_skips_analyze(client):
    """A ticker that already has a stock_signals row must not re-trigger analyze_ticker()."""
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)",
            ("AAPL", "Apple Inc."),
        )
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker) VALUES ('AAPL')")
        conn.commit()
    finally:
        conn.close()

    fake_meta = {"company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE"}
    mock_engine = MagicMock()
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value=fake_meta),
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker"),
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post("/api/watchlist/add", json={"ticker": "AAPL"})
    assert resp.status_code == 200
    mock_engine.analyze_ticker.assert_not_called()

    wl = _db.get_watchlist_account()
    _db.remove_watchlist_ticker(wl["id"], "AAPL")
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'AAPL'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.api
def test_post_watchlist_remove_with_mock(client):
    """POST /api/watchlist/remove deletes from watchlist_items."""
    from db import database as _db
    wl = _db.get_watchlist_account()
    _db.add_watchlist_item(wl["id"], "MSFT", "Microsoft Corp.", "USD", "EQUITY", "NYSE")

    resp = client.post("/api/watchlist/remove", json={"ticker": "MSFT"})
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"
    assert "MSFT" not in _db.get_watchlist_tickers()


# ── Options payoff (pure math, no external calls) ────────────────────────────

@pytest.mark.api
def test_post_options_payoff_call_option(client):
    """POST /api/options/payoff with a simple call option must return a payoff matrix."""
    payload = {
        "current_price": 150.0,
        "legs": [
            {"type": "call", "strike": 155.0, "premium": 3.50, "position": "long", "quantity": 1}
        ],
    }
    resp = client.post("/api/options/payoff", json=payload)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"
    data = _json(resp)
    assert "payoff" in data or "data" in data or "chart" in data or "prices" in data, (
        f"Options payoff response missing expected key: {data}"
    )


@pytest.mark.api
@pytest.mark.parametrize("field", ["current_price", "strike", "premium"])
def test_post_options_payoff_rejects_non_finite_number(client, field):
    values = {"current_price": "150.0", "strike": "155.0", "premium": "3.5"}
    values[field] = "Infinity"
    body = (
        '{"current_price": %s, "legs": [{"type": "call", "strike": %s, "premium": %s, '
        '"position": "long", "quantity": 1}]}' % (values["current_price"], values["strike"], values["premium"])
    )
    resp = client.post("/api/options/payoff", content=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 422


@pytest.mark.api
def test_validation_error_response_does_not_echo_the_rejected_input(client):
    resp = client.post(
        "/api/options/payoff",
        content='{"current_price": Infinity, "legs": []}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    errors = resp.json()["detail"]
    assert errors and all({"loc", "msg", "type"} <= set(e) and "input" not in e for e in errors)


@pytest.mark.api
def test_post_options_payoff_caps_the_number_of_legs(client):
    from constants import OPTION_LEGS_MAX
    leg = {"type": "call", "strike": 155.0, "premium": 3.5, "position": "long", "quantity": 1}
    ok = client.post("/api/options/payoff", json={"current_price": 150.0, "legs": [leg] * OPTION_LEGS_MAX})
    too_many = client.post("/api/options/payoff", json={"current_price": 150.0, "legs": [leg] * (OPTION_LEGS_MAX + 1)})
    assert ok.status_code == 200
    assert too_many.status_code == 422


@pytest.mark.api
def test_post_options_payoff_is_rate_limited_to_sixty_per_minute(client):
    from api.deps import limiter
    limiter.reset()
    leg = {"type": "call", "strike": 155.0, "premium": 3.5, "position": "long", "quantity": 1}
    try:
        codes = [
            client.post("/api/options/payoff", json={"current_price": 150.0, "legs": [leg]}).status_code
            for _ in range(61)
        ]
    finally:
        limiter.reset()
    assert codes == [200] * 60 + [429]


@pytest.mark.api
def test_post_options_payoff_invalid_input(client):
    """POST /api/options/payoff with missing fields must return 422, not 500."""
    resp = client.post("/api/options/payoff", json={"bad": "payload"})
    assert resp.status_code in (400, 422), (
        f"Expected 400 or 422 for invalid payoff input, got {resp.status_code}"
    )


# ── Market Pulse ──────────────────────────────────────────────────────────────

@pytest.mark.api
def test_post_market_pulse_with_mocked_fetch(client):
    """POST /api/market-pulse must return 200 (fetch is mocked to avoid network calls)."""
    with patch("api.routes.fetch_and_save_pulse") as mock_fetch:
        mock_fetch.return_value = None
        resp = client.post("/api/market-pulse", json={"tickers": ["AAPL", "MSFT"]})
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}\n{resp.text}"


@pytest.mark.api
def test_market_pulse_sends_period_anchors_only_when_asked_and_only_for_fresh_quotes(client):
    def pulse(tickers, refresh_rate):
        rows = [{"ticker": "FRESH", "price": 110.0, "change_pts": 1.0, "is_stale": False}, {"ticker": "STALE", "price": 90.0, "change_pts": 1.0, "is_stale": True}]
        return {"indexes": [], "assets": rows}

    anchors = {"5d": 100.0, "1m": None, "6m": None, "ytd": None, "1y": None}
    with patch("api.routes_system.get_cached_pulse_from_db", side_effect=pulse), \
         patch("helpers.price_history_helpers.get_period_anchor_closes", return_value={"FRESH": anchors}) as read:
        plain = client.post("/api/market-pulse", json={"tickers": ["FRESH", "STALE"]}).json()["data"]["assets"]
        read.assert_not_called()
        asked = client.post("/api/market-pulse", json={"tickers": ["FRESH", "STALE"], "period_anchors": True}).json()["data"]["assets"]
    assert all("period_anchors" not in item for item in plain)
    fresh, stale = asked
    assert fresh["period_anchors"] == anchors
    assert "period_anchors" not in stale
    args, kwargs = read.call_args
    assert args == (["FRESH"],)
    assert kwargs["cache_only"] is True and kwargs["queue_refresh"] is False
    assert kwargs["quotes"]["FRESH"]["price"] == 110.0


# ── Data refresh single (mocked DataEngine) ──────────────────────────────────

_REFRESH_STEPS = [
    {"step": "profile", "label": "Profile", "result": "done", "reason": None},
    {"step": "ml", "label": "ML Confidence", "result": "failed", "reason": "ML inference did not run"},
]


@pytest.mark.api
def test_post_data_refresh_single_returns_the_step_results(client):
    with patch("api.routes.refresh_single_ticker", return_value=_REFRESH_STEPS) as refresh:
        resp = client.post("/api/data/refresh-single", json={"ticker": "aapl"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["message"] == "Refresh finished; 1 step(s) failed."
    assert body["steps"] == _REFRESH_STEPS
    refresh.assert_called_once_with("AAPL")


@pytest.mark.api
def test_post_data_refresh_single_reports_a_clean_run(client):
    steps = [dict(_REFRESH_STEPS[0])]
    with patch("api.routes.refresh_single_ticker", return_value=steps):
        resp = client.post("/api/data/refresh-single", json={"ticker": "AAPL"})
    assert resp.json()["message"] == "Refresh complete."


@pytest.mark.api
@pytest.mark.parametrize("ticker", ["../etc", "A B", "AAPL;DROP"])
def test_post_data_refresh_single_rejects_an_invalid_ticker(client, ticker):
    with patch("api.routes.refresh_single_ticker") as refresh:
        resp = client.post("/api/data/refresh-single", json={"ticker": ticker})
    assert resp.status_code == 422
    assert resp.json()["status"] == "error"
    refresh.assert_not_called()


@pytest.mark.api
def test_post_data_refresh_single_rejects_a_ticker_not_sourced_from_yahoo(client):
    with patch("api.routes.refresh_single_ticker") as refresh:
        resp = client.post("/api/data/refresh-single", json={"ticker": "TBILL-1"})
    assert resp.status_code == 422
    assert resp.json()["status"] == "error"
    refresh.assert_not_called()


@pytest.mark.api
def test_post_data_refresh_single_hides_the_exception_text(client):
    with patch("api.routes.refresh_single_ticker", side_effect=RuntimeError("secret detail")):
        resp = client.post("/api/data/refresh-single", json={"ticker": "AAPL"})
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "message": "An internal error occurred. Check server logs for details."}


@pytest.mark.api
def test_post_data_refresh_single_is_limited_to_six_calls_a_minute(client):
    from api.deps import limiter

    limiter.reset()
    try:
        with patch("api.routes.refresh_single_ticker", return_value=[]):
            codes = [client.post("/api/data/refresh-single", json={"ticker": "AAPL"}).status_code for _ in range(7)]
    finally:
        limiter.reset()
    assert codes == [200] * 6 + [429]


# ── Safety net: no POST trigger returns 500 ──────────────────────────────────

@pytest.mark.api
def test_no_trigger_endpoint_returns_500(client):
    """
    All background-task trigger endpoints must return < 500.
    A 500 means the routing / handler code itself crashed before even
    queuing the background task — that is always a regression.
    """
    failures = []
    for endpoint, label in TRIGGER_ENDPOINTS:
        with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
            r = client.post(endpoint)
        if r.status_code >= 500:
            failures.append(f"  {label} ({endpoint}) → HTTP {r.status_code}")

    assert not failures, (
        "The following POST trigger endpoints returned server errors (500+):\n"
        + "\n".join(failures)
    )


# ── Import security: path traversal ──────────────────────────────────────────

@pytest.mark.api
class TestImportServerSecurity:

    def test_path_traversal_with_dotdot_is_rejected(self, client):
        resp = client.post("/api/universe/import/server", json={"filename": "../../../etc/passwd.csv"})
        assert resp.status_code == 400
        assert _json(resp).get("status") == "error"

    def test_absolute_path_disguised_as_csv_is_rejected(self, client):
        resp = client.post("/api/universe/import/server", json={"filename": "/etc/passwd.csv"})
        assert resp.status_code == 400
        assert _json(resp).get("status") == "error"

    def test_non_csv_extension_is_rejected(self, client):
        resp = client.post("/api/universe/import/server", json={"filename": "data.txt"})
        assert resp.status_code == 400

    def test_valid_filename_passes_path_check(self, client):
        # A well-formed filename should pass the path/extension guards.
        # The file won't exist on disk, so we expect 404 (not 400).
        resp = client.post("/api/universe/import/server", json={"filename": "my_universe.csv"})
        assert resp.status_code == 404


@pytest.mark.api
class TestImportServerJobGuard:
    """The CSV import's quant scan is guarded by its own job id and refused before any DB write while it runs."""

    TICKER = "ZZIMPORTGUARD.L"

    @pytest.fixture(autouse=True)
    def _csv_dir(self, tmp_path, monkeypatch):
        import api.routes_triggers
        from api.deps import limiter
        from db.database import get_connection
        limiter.reset()
        monkeypatch.setattr(api.routes_triggers, "IMPORT_DIR", tmp_path)
        (tmp_path / "guard.csv").write_text(
            "ticker,company_name,sector,industry,currency,country,exchange\n"
            f"{self.TICKER},Guard Co,Technology,Software,GBP,UK,LSE\n"
        )
        yield
        limiter.reset()
        conn = None
        try:
            conn = get_connection()
            conn.execute("DELETE FROM market_universe WHERE ticker = ?", (self.TICKER,))
            conn.commit()
        finally:
            if conn:
                conn.close()

    def _universe_row(self):
        from db.database import get_connection
        conn = None
        try:
            conn = get_connection()
            return conn.execute("SELECT ticker FROM market_universe WHERE ticker = ?", (self.TICKER,)).fetchone()
        finally:
            if conn:
                conn.close()

    def test_busy_answers_409_before_any_write_or_queue(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", return_value=True), \
             patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/universe/import/server", json={"filename": "guard.csv"})
        assert resp.status_code == 409
        data = _json(resp)
        assert data["status"] == "busy"
        assert "Manual Local File Import" in data["message"]
        assert "already running" in data["message"]
        add_task.assert_not_called()
        assert self._universe_row() is None

    def test_import_queues_the_scan_under_its_own_job_id(self, client):
        from scheduling.scheduler_engine import run_manual_job, run_universe_csv_import_scan
        with patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/universe/import/server", json={"filename": "guard.csv"})
        assert resp.status_code == 200
        assert _json(resp)["status"] == "success"
        add_task.assert_called_once()
        assert add_task.call_args.args == (
            run_manual_job, "universe_csv_import_source", run_universe_csv_import_scan, [self.TICKER],
        )
        assert self._universe_row() is not None

    def test_a_running_universe_update_does_not_block_the_import(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", side_effect=lambda job_id: job_id == "universe_routine_job"), \
             patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/universe/import/server", json={"filename": "guard.csv"})
        assert resp.status_code == 200
        add_task.assert_called_once()


@pytest.mark.api
class TestImportServerTickerValidation:
    """A CSV row whose ticker fails utils.is_valid_ticker() is skipped and counted; padding is stripped, case kept."""

    GOOD = ["ZZIMPVAL.L", "zzimpval-uuid", "ZZIMPVAL^X"]
    PADDED = " ZZIMPVALPAD.L "
    BAD = ["ZZ/BAD", "ZZ BAD", "../ZZBAD"]

    @pytest.fixture(autouse=True)
    def _csv_dir(self, tmp_path, monkeypatch):
        import api.routes_triggers
        from api.deps import limiter
        from db.database import get_connection
        limiter.reset()
        monkeypatch.setattr(api.routes_triggers, "IMPORT_DIR", tmp_path)
        header = "ticker,company_name,sector,industry,currency,country,exchange\n"
        rows = "".join(f'"{t}",Co,Technology,Software,GBP,UK,LSE\n' for t in self.GOOD + [self.PADDED] + self.BAD)
        (tmp_path / "mixed.csv").write_text(header + rows)
        (tmp_path / "allbad.csv").write_text(header + "".join(f'"{t}",Co,T,S,GBP,UK,LSE\n' for t in self.BAD))
        yield
        limiter.reset()
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "DELETE FROM market_universe WHERE ticker LIKE 'ZZIMPVAL%' OR ticker LIKE 'zzimpval%' OR ticker LIKE '%ZZBAD%'"
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    def _stored(self):
        from db.database import get_connection
        conn = None
        try:
            conn = get_connection()
            rows = conn.execute(
                "SELECT ticker FROM market_universe WHERE ticker LIKE 'ZZIMPVAL%' OR ticker LIKE 'zzimpval%' OR ticker LIKE '%ZZBAD%'"
            ).fetchall()
            return {r["ticker"] for r in rows}
        finally:
            if conn:
                conn.close()

    def test_invalid_rows_are_skipped_and_reported(self, client):
        from scheduling.scheduler_engine import run_manual_job, run_universe_csv_import_scan
        with patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/universe/import/server", json={"filename": "mixed.csv"})
        assert resp.status_code == 200
        data = _json(resp)
        assert data["status"] == "success"
        assert f"sideloaded {len(self.GOOD) + 1} assets" in data["message"]
        assert f"Skipped {len(self.BAD)} row(s) with an invalid ticker" in data["message"]
        expected = self.GOOD + [self.PADDED.strip()]
        assert self._stored() == set(expected)
        assert add_task.call_args.args == (
            run_manual_job, "universe_csv_import_source", run_universe_csv_import_scan, expected,
        )

    def test_a_clean_file_has_no_skipped_note(self, client, tmp_path):
        (tmp_path / "clean.csv").write_text(
            "ticker,company_name,sector,industry,currency,country,exchange\n"
            "ZZIMPVAL.L,Co,Technology,Software,GBP,UK,LSE\n"
        )
        with patch.object(_StarletteBackgroundTasks, "add_task"):
            resp = client.post("/api/universe/import/server", json={"filename": "clean.csv"})
        assert resp.status_code == 200
        assert "Skipped" not in _json(resp)["message"]

    def test_a_file_of_only_invalid_rows_stores_nothing(self, client):
        with patch.object(_StarletteBackgroundTasks, "add_task"):
            resp = client.post("/api/universe/import/server", json={"filename": "allbad.csv"})
        assert resp.status_code == 200
        data = _json(resp)
        assert "sideloaded 0 assets" in data["message"]
        assert f"Skipped {len(self.BAD)} row(s)" in data["message"]
        assert self._stored() == set()


# ── Intraday Dip Radar ────────────────────────────────────────────────────────

@pytest.mark.api
class TestIntradayDipRadar:

    @pytest.fixture(autouse=True)
    def _clean_monitors(self):
        yield
        from db.database import get_connection
        conn = None
        try:
            conn = get_connection()
            conn.execute("DELETE FROM intraday_monitors")
            conn.commit()
        finally:
            if conn:
                conn.close()

    def test_add_monitor_returns_ok(self, client):
        """POST /api/intraday-monitor/add must return 200 with status='ok' and the ticker."""
        resp = client.post("/api/intraday-monitor/add", json={"ticker": "AAPL"})
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        data = _json(resp)
        assert data.get("status") == "ok", f"Expected status='ok', got: {data}"
        assert data.get("ticker") == "AAPL"

    def test_add_monitor_persists_to_db(self, client):
        """After adding, the ticker must appear as active in the DB."""
        from db import database as _db
        from datetime import date

        client.post("/api/intraday-monitor/add", json={"ticker": "MSFT"})
        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT is_active FROM intraday_monitors WHERE ticker = ? AND date_added = ?",
                ("MSFT", date.today().isoformat()),
            ).fetchone()
            assert row is not None, "Monitor row not found in DB after add"
            assert row["is_active"] == 1, "Monitor was not set to is_active=1"
        finally:
            conn.execute("DELETE FROM intraday_monitors WHERE ticker = 'MSFT'")
            conn.commit()
            conn.close()

    def test_remove_monitor_returns_ok(self, client):
        """POST /api/intraday-monitor/remove must return 200 with status='ok'."""
        client.post("/api/intraday-monitor/add", json={"ticker": "GOOG"})
        resp = client.post("/api/intraday-monitor/remove", json={"ticker": "GOOG"})
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        data = _json(resp)
        assert data.get("status") == "ok"

    def test_remove_monitor_sets_inactive_in_db(self, client):
        """After removing, is_active must be 0 in the DB."""
        from db import database as _db

        client.post("/api/intraday-monitor/add", json={"ticker": "META"})
        client.post("/api/intraday-monitor/remove", json={"ticker": "META"})
        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT is_active FROM intraday_monitors WHERE ticker = 'META'"
            ).fetchone()
            assert row is not None, "Monitor row disappeared after remove"
            assert row["is_active"] == 0, "is_active was not set to 0 after remove"
        finally:
            conn.execute("DELETE FROM intraday_monitors WHERE ticker = 'META'")
            conn.commit()
            conn.close()

    def test_add_monitor_missing_ticker_returns_422(self, client):
        """POST /api/intraday-monitor/add without a ticker body must return 422 (validation error)."""
        resp = client.post("/api/intraday-monitor/add", json={})
        assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"

    def test_add_monitor_idempotent(self, client):
        """Calling add twice for the same ticker must not duplicate the DB row."""
        from db import database as _db

        client.post("/api/intraday-monitor/add", json={"ticker": "NVDA"})
        client.post("/api/intraday-monitor/add", json={"ticker": "NVDA"})
        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM intraday_monitors WHERE ticker = 'NVDA'"
            ).fetchone()
            assert row["cnt"] == 1, "Duplicate row created by idempotent add"
        finally:
            conn.execute("DELETE FROM intraday_monitors WHERE ticker = 'NVDA'")
            conn.commit()
            conn.close()


# ── Market Trap & Recovery Monitor ────────────────────────────────────────────

@pytest.mark.api
def test_trap_monitor_run_returns_success(client):
    """POST /api/trap-monitor/run must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/trap-monitor/run")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


# ── Pairs Spread Monitor ──────────────────────────────────────────────────────

@pytest.mark.api
def test_pairs_spread_run_returns_success(client):
    """POST /api/pairs-spread/run must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/pairs-spread/run")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


@pytest.mark.api
def test_pairs_spread_run_universe_returns_success(client):
    """POST /api/pairs-spread/run-universe must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/pairs-spread/run-universe")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


# ── Sector-Relative Momentum ──────────────────────────────────────────────────

@pytest.mark.api
def test_sector_relative_momentum_run_returns_success(client):
    """POST /api/sector-relative-momentum/run must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None) as add_task:
        resp = client.post("/api/sector-relative-momentum/run")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    assert resp.json().get("status") == "success"
    assert add_task.call_args.args[1] == "sector_relative_momentum_job"


# ── Stable Shortlist ──────────────────────────────────────────────────────────

@pytest.mark.api
def test_stable_shortlist_run_returns_success(client):
    """POST /api/predicted-movers/shortlist/run must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None) as add_task:
        resp = client.post("/api/predicted-movers/shortlist/run")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    assert resp.json().get("status") == "success"
    assert add_task.call_args.args[1] == "stable_shortlist_job"


# ── Forensic Screener ──────────────────────────────────────────────────────────

@pytest.mark.api
def test_forensic_run_fetch_returns_success(client):
    """POST /api/forensic-scores/run-fetch must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/forensic-scores/run-fetch")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


@pytest.mark.api
def test_forensic_run_score_returns_success(client):
    """POST /api/forensic-scores/run-score must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/forensic-scores/run-score")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


# ── AI Sector Contagion ───────────────────────────────────────────────────────

@pytest.mark.api
def test_ai_contagion_trigger_returns_success(client):
    """POST /api/ai-contagion/trigger must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/ai-contagion/trigger")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


# ── Market Regime ─────────────────────────────────────────────────────────────

@pytest.mark.api
def test_market_regime_run_returns_success(client):
    """POST /api/market-regime/run must return 200 {status: success} immediately."""
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None):
        resp = client.post("/api/market-regime/run")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "success", f"Expected success, got: {data}"


# ── Stress Test ───────────────────────────────────────────────────────────────

@pytest.mark.api
def test_stress_test_run_rejects_unknown_scenario(client):
    """POST /api/stress-test/run with an unknown scenario_id must return 400."""
    resp = client.post("/api/stress-test/run", json={"scenario_id": "NONEXISTENT_SCENARIO_XYZ"})
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}"
    data = resp.json()
    assert data.get("status") == "error"


@pytest.mark.api
def test_stress_test_run_valid_scenario(client):
    """POST /api/stress-test/run with a known scenario must return 200 or 400 (not 500)."""
    from risk.stress_engine import SCENARIOS
    scenario_id = next(iter(SCENARIOS))
    resp = client.post("/api/stress-test/run", json={"scenario_id": scenario_id, "account_id": "all"})
    assert resp.status_code in (200, 400), f"Must not 500, got {resp.status_code}: {resp.text}"


# ── Monte Carlo ───────────────────────────────────────────────────────────────

@pytest.mark.api
def test_monte_carlo_run_returns_success(client):
    """POST /api/monte-carlo/run must return 200 with status=success and required keys."""
    payload = {
        "portfolio_value": 50_000.0,
        "monthly_contribution": 0.0,
        "horizon_years": 10,
        "target_wealth": 100_000.0,
        "drift_overrides": {},
        "inflation_pct": 2.5,
    }
    resp = client.post("/api/monte-carlo/run", json=payload)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data.get("status") == "success", f"Expected success, got: {data}"
    for key in ("percentiles", "percentiles_real", "probability_of_success", "median_final", "p5_final"):
        assert key in data, f"Missing key '{key}' in response"
    for pkey in ("p5", "p25", "p50", "p75", "p95"):
        assert pkey in data["percentiles"], f"Missing percentile '{pkey}'"
        assert len(data["percentiles"][pkey]) == 11  # year 0..10


def test_monte_carlo_rejects_horizon_above_50(client):
    """horizon_years > 50 must be rejected with 422 (Field le=50 constraint)."""
    payload = {"portfolio_value": 50_000.0, "horizon_years": 51}
    resp = client.post("/api/monte-carlo/run", json=payload)
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}"


def test_monte_carlo_rejects_nonpositive_portfolio_value(client):
    """portfolio_value <= 0 must be rejected with 422 (Field gt=0 constraint)."""
    for bad_value in (0.0, -1.0):
        payload = {"portfolio_value": bad_value, "horizon_years": 10}
        resp = client.post("/api/monte-carlo/run", json=payload)
        assert resp.status_code == 422, f"Expected 422 for pv={bad_value}, got {resp.status_code}"


def test_monte_carlo_rejects_an_unknown_account(client):
    payload = {"portfolio_value": 50_000.0, "horizon_years": 10, "account_id": "acct:99999999"}
    resp = client.post("/api/monte-carlo/run", json=payload)
    assert resp.status_code == 404
    assert _json(resp)["message"].startswith("Unknown account scope")


@pytest.mark.parametrize("body", [
    '{"portfolio_value": 1, "horizon_years": 10, "drift_overrides": {"Cash": 1e999}}',
    '{"portfolio_value": 1, "horizon_years": 10, "drift_overrides": {"Gold": 5}}',
    '{"portfolio_value": 1, "horizon_years": 10, "account_id": "' + "x" * 65 + '"}',
])
def test_monte_carlo_rejects_bad_drifts_and_long_account_ids(client, body):
    resp = client.post("/api/monte-carlo/run", content=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 422


# ── Portfolio Optimizer ─────────────────────────────────────────────────────────

@pytest.mark.api
def test_portfolio_optimizer_run_returns_200_for_empty_scope(client):
    """POST /api/portfolio-optimizer/run must return 200 with status=error (not a 500) for a
    freshly created account with zero holdings — mirrors optimize_portfolio()'s
    RuntimeError-to-error-status contract for a real, holdings-free account id."""
    from db import database as _db

    account_id = _db.create_account("POA Empty Test", "GBP")
    resp = client.post("/api/portfolio-optimizer/run", json={"account_id": f"acct:{account_id}"})
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data["status"] == "error"


@pytest.mark.api
def test_portfolio_optimizer_run_full_report(client):
    """POST /api/portfolio-optimizer/run with two held tickers plus 252 days of cached returns
    must return closed-form Min-Variance weights and an efficient frontier."""
    import json as _json_mod
    import numpy as np
    import pandas as pd
    from db import database as _db
    from risk.xray_engine import BENCHMARK_SYMBOL

    conn = _db.get_connection()
    try:
        for ticker in ("POAT1", "POAT2"):
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
                (ticker, 100.0, "GBP"),
            )
        rng = np.random.default_rng(11)
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=252)]
        for ticker, mean, vol in (("POAT1", 0.0004, 0.012), ("POAT2", 0.0003, 0.009)):
            rets = rng.normal(mean, vol, 252).tolist()
            conn.execute(
                """INSERT OR REPLACE INTO xray_returns_cache
                   (ticker, benchmark, last_updated, dates_json, returns_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (ticker, BENCHMARK_SYMBOL, "2026-06-03", _json_mod.dumps(dates), _json_mod.dumps(rets)),
            )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("POA Full Test", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="POAT1", currency="GBP",
                         quantity=10, unit_price=80, exchange_rate=1.0)
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="POAT2", currency="GBP",
                         quantity=5, unit_price=50, exchange_rate=1.0)

    with patch("risk.xray_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}, "RISK_FREE_RATE": 0.045}), \
         patch("backtesting.portfolio_optimizer_engine.load_config", return_value={"RISK_FREE_RATE": 0.045}):
        resp = client.post("/api/portfolio-optimizer/run", json={"account_id": f"acct:{account_id}"})

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["weights"] is not None
    assert {w["symbol"] for w in data["weights"]} == {"POAT1", "POAT2"}
    assert data["efficient_frontier"] is not None
    assert data["mode"] == "unconstrained"
    assert all("suggested_weight_ew" in w for w in data["weights"])


@pytest.mark.api
def test_portfolio_optimizer_run_long_only_respects_cap(client):
    """Long-Only weights must stay within [0, max_weight] and sum to 1 − cash_reserve."""
    import json as _json_mod
    import numpy as np
    import pandas as pd
    from db import database as _db
    from risk.xray_engine import BENCHMARK_SYMBOL

    tickers = ("POAL1", "POAL2", "POAL3", "POAL4")
    conn = _db.get_connection()
    try:
        rng = np.random.default_rng(12)
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=252)]
        for i, ticker in enumerate(tickers):
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
                (ticker, 100.0, "GBP"),
            )
            rets = rng.normal(0.0003 + 0.0001 * i, 0.008 + 0.002 * i, 252).tolist()
            conn.execute(
                """INSERT OR REPLACE INTO xray_returns_cache
                   (ticker, benchmark, last_updated, dates_json, returns_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (ticker, BENCHMARK_SYMBOL, "2026-06-03", _json_mod.dumps(dates), _json_mod.dumps(rets)),
            )
        conn.commit()
    finally:
        conn.close()

    account_id = _db.create_account("POA Long-Only Test", "GBP")
    for ticker in tickers:
        _db.add_transaction(account_id, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                             quantity=10, unit_price=80, exchange_rate=1.0)

    with patch("risk.xray_engine.load_config", return_value={"GHOSTFOLIO_ACCOUNTS": {"active": []}, "RISK_FREE_RATE": 0.045}), \
         patch("backtesting.portfolio_optimizer_engine.load_config", return_value={"RISK_FREE_RATE": 0.045}):
        resp = client.post("/api/portfolio-optimizer/run", json={
            "account_id": f"acct:{account_id}", "include_tickers": list(tickers),
            "mode": "long_only", "max_weight": 0.3, "cash_reserve": 0.05,
        })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = _json(resp)
    assert data["status"] == "success"
    assert data["mode"] == "long_only"
    assert data["max_weight"] == 0.3
    assert data["cash_reserve"] == 0.05
    mv = [w["suggested_weight_mv"] for w in data["weights"]]
    assert sum(mv) == pytest.approx(0.95, abs=1e-3)
    assert min(mv) >= 0 and max(mv) <= 0.3 + 1e-4
    assert data["efficient_frontier"]["equal_weight"] is not None
    assert data["estimation_window"]["trading_days"] == 252


@pytest.mark.api
@pytest.mark.parametrize("body", [
    {"mode": "short_only"},
    {"strategy": "max_sharpe"},
    {"mode": "long_only", "max_weight": 0},
    {"mode": "long_only", "max_weight": 1.5},
    {"mode": "long_only", "cash_reserve": 1.0},
    {"mode": "long_only", "cash_reserve": -0.1},
    {"min_history_days": -1},
    {"min_history_days": 300},
    {"strategy": "not_a_strategy"},
])
def test_portfolio_optimizer_run_rejects_invalid_rules(client, body):
    """Mode, Weight Cap and Cash Reserve are validated at the API boundary (422)."""
    resp = client.post("/api/portfolio-optimizer/run", json={"account_id": "all", **body})
    assert resp.status_code == 422, f"Expected 422 for {body}, got {resp.status_code}"


# ── Backup & Recovery ────────────────────────────────────────────────────────

@pytest.mark.api
def test_backup_restore_without_step_up_returns_403(client):
    """POST /api/backup/restore without a step-up cookie must return 403 and flag the step-up prompt."""
    resp = client.post("/api/backup/restore", json={"filename": "backup_20260101_000000.tar.gz"})
    assert resp.status_code == 403, f"Expected 403, got {resp.status_code}"
    assert resp.headers.get("X-Step-Up-Required") == "1"


@pytest.mark.api
def test_backup_restore_rejects_path_traversal(client, step_up_headers):
    """POST /api/backup/restore with a path-traversal filename must return 400, not touch disk."""
    resp = client.post(
        "/api/backup/restore",
        json={"filename": "../../etc/passwd"},
        headers=step_up_headers,
    )
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"
    assert _json(resp).get("status") == "error"


@pytest.mark.api
def test_backup_restore_success(client, step_up_headers):
    """POST /api/backup/restore with a valid filename must return status=success when the engine succeeds."""
    with patch("api.routes_triggers.restore_backup", return_value={"status": "success", "message": "Restore completed."}):
        resp = client.post(
            "/api/backup/restore",
            json={"filename": "backup_20260101_000000.tar.gz"},
            headers=step_up_headers,
        )
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert _json(resp).get("status") == "success"


@pytest.mark.api
def test_backup_restore_engine_error_returns_500(client, step_up_headers):
    """POST /api/backup/restore must surface an engine-level failure as a 500 with status=error."""
    with patch("api.routes_triggers.restore_backup", return_value={"status": "error", "message": "Backup file not found"}):
        resp = client.post(
            "/api/backup/restore",
            json={"filename": "backup_missing.tar.gz"},
            headers=step_up_headers,
        )
    assert resp.status_code == 500, f"Expected 500, got {resp.status_code}"
    assert _json(resp).get("status") == "error"


@pytest.mark.api
def test_git_pull_flags_requirements_lock_change(client, step_up_headers, pull_restart):
    """POST /api/system/git-pull must flag requirements_changed when requirements.lock appears in the pulled diff."""
    import api.routes_system

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Updating oldsha..newsha\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout="requirements.lock\nmain.py\n", stderr="")
        if cmd[:2] == ["git", "log"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    api.routes_system._requirements_changed_pending = False
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["requirements_changed"] is True
    assert api.routes_system._requirements_changed_pending is True
    api.routes_system._requirements_changed_pending = False


def _pull_with_locks(client, step_up_headers, old_lock, new_lock):
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Updating oldsha..newsha\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout="requirements.lock\n", stderr="")
        if cmd[:2] == ["git", "log"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    with (
        patch("api.routes_system.subprocess.run", side_effect=fake_run),
        patch("api.routes_system.Path.read_text", side_effect=[old_lock, new_lock]),
    ):
        return client.post("/api/system/git-pull", headers=step_up_headers)


@pytest.fixture
def clean_model_library_changes():
    import api.routes_system
    api.routes_system._requirements_changed_pending = False
    api.routes_system._model_library_changes_pending = []
    yield
    api.routes_system._requirements_changed_pending = False
    api.routes_system._model_library_changes_pending = []


@pytest.mark.api
def test_git_pull_warns_when_scikit_learn_pin_changes(client, step_up_headers, pull_restart, clean_model_library_changes):
    resp = _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.0\n", "scikit-learn==1.9.1\n")

    body = _json(resp)
    assert resp.status_code == 200
    assert body["model_library_changes"] == [{"package": "scikit-learn", "from_version": "1.9.0", "to_version": "1.9.1"}]
    assert "scikit-learn 1.9.0 → 1.9.1" in body["message"]
    assert "normally within seconds" in body["message"]
    assert "scikit_learn_changed" not in body

    status = _json(client.get("/api/system/active-jobs"))
    assert status["model_library_changes"] == body["model_library_changes"]
    assert "scikit_learn_change_pending" not in status


@pytest.mark.api
def test_git_pull_warns_when_only_xgboost_pin_changes(client, step_up_headers, pull_restart, clean_model_library_changes):
    resp = _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.0\nxgboost==3.0.0\n", "scikit-learn==1.9.0\nxgboost==3.1.0\n")

    body = _json(resp)
    assert body["model_library_changes"] == [{"package": "xgboost", "from_version": "3.0.0", "to_version": "3.1.0"}]
    assert "xgboost 3.0.0 → 3.1.0" in body["message"]
    assert "normally within seconds" in body["message"]
    assert _json(client.get("/api/system/active-jobs"))["model_library_changes"] == body["model_library_changes"]


@pytest.mark.api
def test_git_pull_lists_both_model_libraries_and_keeps_earliest_pending_version(client, step_up_headers, pull_restart, clean_model_library_changes):
    both = _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.0\nxgboost==3.0.0\n", "scikit-learn==1.9.1\nxgboost==3.1.0\n")
    assert [c["package"] for c in _json(both)["model_library_changes"]] == ["scikit-learn", "xgboost"]

    again = _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.1\nxgboost==3.1.0\n", "scikit-learn==1.9.1\nxgboost==3.2.0\n")
    assert _json(again)["model_library_changes"] == [
        {"package": "scikit-learn", "from_version": "1.9.0", "to_version": "1.9.1"},
        {"package": "xgboost", "from_version": "3.0.0", "to_version": "3.2.0"},
    ]


@pytest.mark.api
def test_git_pull_drops_model_library_that_returns_to_its_first_version(client, step_up_headers, pull_restart, clean_model_library_changes):
    _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.0\nxgboost==3.0.0\n", "scikit-learn==1.9.1\nxgboost==3.1.0\n")
    back = _pull_with_locks(client, step_up_headers, "scikit-learn==1.9.1\nxgboost==3.1.0\n", "scikit-learn==1.9.0\nxgboost==3.1.0\n")

    body = _json(back)
    assert body["model_library_changes"] == []
    assert "normally within seconds" not in body["message"]
    assert _json(client.get("/api/system/active-jobs"))["model_library_changes"] == [
        {"package": "xgboost", "from_version": "3.0.0", "to_version": "3.1.0"}
    ]


_API_TEST_TABLES = ("watchlist_target_changes", "account_transactions", "alert_state", "asset_profiles", "freetrade_listings", "market_pulse_cache", "market_universe", "quant_scan_states", "stock_signals", "system_notifications", "xray_returns_cache", "data_source_call_log", "data_source_call_stats")


def _lock_with_other_scikit_learn():
    from config import BASE_DIR
    from ops.dependency_update import pinned_version

    lock = (BASE_DIR / "requirements.lock").read_text()
    return lock.replace(f"scikit-learn=={pinned_version(lock, 'scikit-learn')}", "scikit-learn==0.0.1", 1)


@pytest.fixture
def clean_scheduled_update():
    from ops import dependency_update
    from scheduling.scheduler_engine import scheduler

    dependency_update.clear()
    yield dependency_update
    dependency_update.clear()
    while scheduler.get_job(dependency_update.JOB_ID) is not None:
        scheduler.remove_job(dependency_update.JOB_ID)


@pytest.mark.api
@pytest.mark.restore_tables("scheduled_dependency_update", *_API_TEST_TABLES)
def test_git_pull_holds_back_an_update_that_changes_scikit_learn(client, step_up_headers, pull_restart, clean_scheduled_update):
    from datetime import datetime, timezone

    planned = datetime(2031, 3, 4, 2, 0, tzinfo=timezone.utc)
    with patch("api.routes_system.subprocess.run", side_effect=AssertionError("nothing may be pulled")) as run, \
         patch("ops.dependency_update.incoming_lock", return_value=_lock_with_other_scikit_learn()), \
         patch("ops.dependency_update.plan_start", return_value=planned):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    run.assert_not_called()
    pull_restart.assert_not_called()
    body = _json(resp)
    assert body["restarting"] is False and body["installing"] is False and body["requirements_changed"] is False
    assert "Not pulled yet" in body["message"]
    assert list(body["scheduled_update"]["changes"]) == ["scikit-learn"]
    assert body["scheduled_update"]["changes"]["scikit-learn"]["to_version"] == "0.0.1"
    stored = clean_scheduled_update.pending()
    assert stored["scheduled_for"] == planned and list(stored["changes"]) == ["scikit-learn"]

    status = _json(client.get("/api/system/active-jobs"))["scheduled_dependency_update"]
    assert status["scheduled_for"] == body["scheduled_update"]["scheduled_for"]
    assert "scikit-learn" in status["changes"]


@pytest.mark.api
@pytest.mark.restore_tables("scheduled_dependency_update", *_API_TEST_TABLES)
def test_git_pull_pulls_when_the_incoming_lock_leaves_the_model_packages_alone(client, step_up_headers, pull_restart, clean_scheduled_update):
    from config import BASE_DIR

    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")), \
         patch("ops.dependency_update.incoming_lock", return_value=(BASE_DIR / "requirements.lock").read_text()):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert "scheduled_update" not in _json(resp)
    assert clean_scheduled_update.pending() is None


@pytest.mark.api
@pytest.mark.restore_tables("scheduled_dependency_update", *_API_TEST_TABLES)
def test_git_pull_apply_now_pulls_and_clears_the_plan(client, step_up_headers, pull_restart, clean_scheduled_update):
    from datetime import datetime, timedelta, timezone

    clean_scheduled_update.schedule({"scikit-learn": {"from_version": "1", "to_version": "2"}}, datetime.now(timezone.utc) + timedelta(hours=5))
    assert clean_scheduled_update.pending() is not None
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")) as run, \
         patch("ops.dependency_update.incoming_lock", side_effect=AssertionError("apply_now must not ask for the incoming lock")):
        resp = client.post("/api/system/git-pull?apply_now=true", headers=step_up_headers)
    assert resp.status_code == 200
    assert any(call.args[0][:2] == ["git", "pull"] for call in run.call_args_list)
    body = _json(resp)
    assert body["restarting"] is True and "scheduled_update" not in body
    pull_restart.assert_called_once()
    assert clean_scheduled_update.pending() is None
    assert _json(client.get("/api/system/active-jobs"))["scheduled_dependency_update"] is None


@pytest.mark.api
def test_git_pull_does_not_flag_unrelated_changes(client, step_up_headers, pull_restart):
    """POST /api/system/git-pull must not flag requirements_changed when requirements.lock wasn't touched; the input file alone changes nothing that is installed."""
    import api.routes_system

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Updating oldsha..newsha\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout="main.py\nrequirements.txt\n", stderr="")
        if cmd[:2] == ["git", "log"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    api.routes_system._requirements_changed_pending = False
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    assert _json(resp)["requirements_changed"] is False
    assert api.routes_system._requirements_changed_pending is False


@pytest.mark.api
def test_active_jobs_reports_requirements_changed_pending(client):
    """GET /api/system/active-jobs must surface the pending pip-install flag."""
    import api.routes_system

    api.routes_system._requirements_changed_pending = True
    resp = client.get("/api/system/active-jobs")
    assert resp.status_code == 200
    assert _json(resp)["requirements_changed_pending"] is True
    api.routes_system._requirements_changed_pending = False


@pytest.mark.api
@pytest.mark.parametrize(
    "running_head, current_head, expected",
    [
        ("aaa111", "aaa111", False),
        ("aaa111", "bbb222", True),
        (None, "bbb222", False),
        ("aaa111", None, False),
    ],
)
def test_active_jobs_restart_pending_compares_running_and_disk_commit(client, monkeypatch, running_head, current_head, expected):
    """GET /api/system/active-jobs flags restart_pending only when both commits are known and differ."""
    import api.routes_system

    monkeypatch.setattr(api.routes_system, "_RUNNING_HEAD", running_head)
    monkeypatch.setattr(api.routes_system, "_git_head", lambda: current_head)
    resp = client.get("/api/system/active-jobs")
    assert resp.status_code == 200
    assert _json(resp)["restart_pending"] is expected


@pytest.mark.api
def test_restart_pending_survives_second_pull_that_is_already_up_to_date(client, step_up_headers, monkeypatch):
    """A second Pull Latest click reporting 'Already up to date' must not clear the restart-pending state."""
    import api.routes_system

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout="newsha\n", stderr="")
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Already up to date.\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    monkeypatch.setattr(api.routes_system, "_RUNNING_HEAD", "oldsha")
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        pull = client.post("/api/system/git-pull", headers=step_up_headers)
        status = client.get("/api/system/active-jobs")
    assert pull.status_code == 200
    assert _json(status)["restart_pending"] is True


@pytest.mark.parametrize(
    "outcome",
    [
        MagicMock(returncode=128, stdout="", stderr="fatal: not a git repository"),
        OSError("git not installed"),
    ],
)
def test_git_head_returns_none_when_git_unavailable(outcome):
    import api.routes_system

    kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    with patch("api.routes_system.subprocess.run", **kwargs):
        assert api.routes_system._git_head() is None


@pytest.mark.api
def test_active_jobs_reports_average_duration_per_running_job(client):
    """GET /api/system/active-jobs must return each running job's average duration beside its start time."""
    from scheduling import scheduler_engine

    name = "Account Price Scraper — API Test"
    with patch.object(scheduler_engine, "get_all_job_last_runs", return_value={"account_scraper_99_job": {"avg_duration_sec": 42.5}}):
        scheduler_engine._mark_job_started(name, "account_scraper_99_job")
        try:
            body = _json(client.get("/api/system/active-jobs"))
        finally:
            scheduler_engine._mark_job_done(name)
    assert name in body["active_jobs"]
    assert body["active_job_avg_sec"][name] == 42.5


@pytest.fixture
def restart_wait_loop():
    """The real wait, taken before restart_env replaces it."""
    from api.routes_system import _restart_when_idle
    return _restart_when_idle


@pytest.fixture
def restart_env(tmp_path, monkeypatch):
    import api.routes_system

    monkeypatch.setattr(api.routes_system, "_pip_tmp_dir", lambda: tmp_path / "pip_tmp")
    monkeypatch.setattr(api.routes_system, "_requirements_changed_pending", False)
    monkeypatch.setattr(api.routes_system, "check_requirements_drift", lambda: [])
    monkeypatch.setitem(api.routes_system._dependency_install, "state", "idle")
    monkeypatch.setitem(api.routes_system._dependency_install, "command", None)
    # A real wait would outlive the test and signal the test process once os.kill is no longer patched.
    monkeypatch.setattr(api.routes_system, "_restart_when_idle", api.routes_system._restart_wait_lock.release)
    yield api.routes_system
    from scheduling import scheduler_engine
    scheduler_engine._pending_restarts = 0


@pytest.fixture
def pull_restart(restart_env):
    """Idle scheduler and a stubbed execute_restart, so a pull that needs a restart never signals the test process; yields the stub."""
    from scheduling import scheduler_engine

    with patch("scheduling.scheduler_engine.get_active_jobs", return_value={}), \
         patch("api.routes_system.execute_restart", new=AsyncMock()) as restart:
        try:
            yield restart
        finally:
            scheduler_engine._pending_restarts = 0


def _run_execute_restart(module, pip_result=None, pip_side_effect=None):
    import asyncio

    with (
        patch("api.routes_system.subprocess.run", return_value=pip_result, side_effect=pip_side_effect) as mock_run,
        patch("api.routes_system.notify") as mock_notify,
        patch("api.routes_system.asyncio.sleep", new=AsyncMock()),
        patch("api.routes_system.os.kill") as mock_kill,
    ):
        asyncio.run(module.execute_restart())
    return mock_run, mock_notify, mock_kill


def _manual_pip_command():
    import shlex
    from config import BASE_DIR

    return shlex.join([sys.executable, "-m", "pip", "install", "--require-hashes", "-r", str(BASE_DIR / "requirements.lock")])


def test_execute_restart_installs_pip_dependencies_when_pending(restart_env, tmp_path):
    """execute_restart() must run pip install before signalling shutdown when requirements.lock changed."""
    from constants import DEPENDENCY_INSTALL_TIMEOUT_SECONDS

    restart_env._requirements_changed_pending = True
    mock_run, mock_notify, mock_kill = _run_execute_restart(
        restart_env, pip_result=MagicMock(returncode=0, stdout="", stderr=""),
    )

    args, kwargs = mock_run.call_args
    assert args[0][:6] == [sys.executable, "-m", "pip", "install", "--require-hashes", "-r"]
    assert "--resume-retries" in args[0]
    assert kwargs["timeout"] == DEPENDENCY_INSTALL_TIMEOUT_SECONDS
    assert kwargs["env"]["TMPDIR"] == str(tmp_path / "pip_tmp")
    assert not (tmp_path / "pip_tmp").exists()
    mock_notify.assert_called_once()
    assert mock_notify.call_args[0][:2] == ("system_update_status", "Success")
    mock_kill.assert_called_once()
    assert restart_env._requirements_changed_pending is False
    assert restart_env._dependency_install["state"] == "restarting"


def test_execute_restart_keeps_the_restart_claim_once_it_signals_shutdown(restart_env):
    """After os.kill the process is shutting down; releasing the claim then would let a restore start inside the shutdown."""
    from scheduling import scheduler_engine

    assert scheduler_engine.claim_restart()
    try:
        _run_execute_restart(restart_env)
        with scheduler_engine.scheduler_quiesced() as running:
            assert list(running) == [scheduler_engine.RESTART_ACTIVITY_NAME]
    finally:
        scheduler_engine.release_restart()


def test_execute_restart_releases_the_restart_claim_when_pip_fails(restart_env):
    from scheduling import scheduler_engine

    restart_env._requirements_changed_pending = True
    assert scheduler_engine.claim_restart()
    _, _, mock_kill = _run_execute_restart(restart_env, pip_result=MagicMock(returncode=1, stdout="", stderr="boom"))

    mock_kill.assert_not_called()
    with scheduler_engine.scheduler_quiesced() as running:
        assert running == {}


@pytest.fixture
def running_backup():
    """The Automated Backup as a tracked run that is not in Active Jobs."""
    from scheduling import scheduler_engine

    with patch.dict(scheduler_engine._active_jobs, clear=True), patch.dict(scheduler_engine._active_job_ids, clear=True), \
            patch.dict(scheduler_engine._running_job_runs, {"backup_job": 1}, clear=True):
        yield scheduler_engine.job_label("backup_job")


def test_restart_is_refused_while_a_job_outside_active_jobs_runs(client, step_up_headers, restart_env, running_backup):
    with patch("api.routes_system.execute_restart", new=AsyncMock()) as restart:
        response = client.post("/api/system/restart", headers=step_up_headers)
    assert response.status_code == 409
    assert running_backup in response.json()["message"]
    restart.assert_not_called()


def test_git_pull_does_not_restart_while_a_job_outside_active_jobs_runs(client, step_up_headers, restart_env, running_backup):
    with patch("api.routes_system.execute_restart", new=AsyncMock()) as restart:
        with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")):
            body = _json(client.post("/api/system/git-pull", headers=step_up_headers))
    assert body["restarting"] is False
    assert running_backup in body["message"]
    restart.assert_not_called()


def test_force_restart_bypasses_a_running_job(client, step_up_headers, restart_env, running_backup):
    with patch("api.routes_system.execute_restart", new=AsyncMock()) as restart:
        assert client.post("/api/system/force-restart", headers=step_up_headers).status_code == 200
    restart.assert_called_once_with(True)


def test_execute_restart_is_postponed_when_a_job_started_meanwhile(restart_env, running_backup):
    from scheduling import scheduler_engine

    assert scheduler_engine.claim_restart()
    _, mock_notify, mock_kill = _run_execute_restart(restart_env)
    mock_kill.assert_not_called()
    assert restart_env._dependency_install["state"] == "postponed"
    assert running_backup in mock_notify.call_args.args[2]
    assert scheduler_engine._pending_restarts == 0


class TestPostponedRestart:
    @pytest.fixture
    def wait(self, restart_wait_loop, restart_env):
        """Runs the wait on this thread with a stubbed execute_restart; each entry of `blocked` is one look at the running jobs."""
        def run(blocked, results=(True,), states=()):
            clock, looks, states_left = [0.0], iter(blocked), list(states)
            attempts = iter(results)

            def sleep(seconds):
                clock[0] += seconds
                if states_left:
                    restart_env._dependency_install["state"] = states_left.pop(0)

            async def attempt():
                return next(attempts)

            restart_env._dependency_install["state"] = "postponed"
            assert restart_env._restart_wait_lock.acquire(blocking=False)
            with patch.object(restart_env, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0])), \
                    patch("scheduling.scheduler_engine.jobs_blocking_restart", side_effect=lambda: next(looks)), \
                    patch("api.routes_system.execute_restart", side_effect=attempt) as restart, \
                    patch("api.routes_system.notify") as notify:
                restart_wait_loop()
            assert not restart_env._restart_wait_lock.locked()
            return restart, notify, clock[0]
        return run

    def test_restarts_at_the_first_look_with_no_job_running(self, wait):
        restart, notify, waited = wait([["Automated Backup"], ["Automated Backup"], []])
        restart.assert_called_once_with()
        notify.assert_not_called()
        assert waited == 3 * RESTART_WAIT_POLL_SEC

    def test_keeps_waiting_when_the_retry_is_postponed_too(self, wait):
        restart, _, _ = wait([[], ["Automated Backup"], []], results=(False, True))
        assert restart.call_count == 2

    def test_gives_up_after_the_limit_with_one_warning(self, wait, restart_env):
        restart, notify, waited = wait(itertools.repeat(["Automated Backup"]))
        restart.assert_not_called()
        notify.assert_called_once()
        assert waited == RESTART_WAIT_MAX_SEC
        assert restart_env._dependency_install["state"] == "abandoned"

    def test_the_limit_leaves_a_restart_under_way_alone(self, wait, restart_env):
        restart, notify, _ = wait([], states=["running"])
        restart.assert_not_called()
        notify.assert_not_called()
        assert restart_env._dependency_install["state"] == "running"

    def test_an_error_while_retrying_ends_the_wait_with_a_warning(self, wait, restart_env):
        restart, notify, _ = wait([[]], results=())
        restart.assert_called_once_with()
        notify.assert_called_once()
        assert restart_env._dependency_install["state"] == "abandoned"

    def test_stops_when_a_dependency_install_failed_meanwhile(self, wait):
        restart, notify, _ = wait([], states=["failed"])
        restart.assert_not_called()
        notify.assert_not_called()

    def test_leaves_a_restart_requested_meanwhile_alone(self, wait):
        restart, _, waited = wait([[]], states=["running", "restarting", "postponed"])
        restart.assert_called_once_with()
        assert waited == 3 * RESTART_WAIT_POLL_SEC

    def test_waits_for_a_backup_restore(self, wait):
        from scheduling import scheduler_engine

        with patch.object(scheduler_engine, "claim_restart", side_effect=[False, True]):
            restart, _, waited = wait([[], []])
        restart.assert_called_once_with()
        assert waited == 2 * RESTART_WAIT_POLL_SEC

    @pytest.fixture
    def waiting(self, restart_env, monkeypatch):
        """A restart that has waited all but one minute of its time."""
        restart_env._dependency_install["state"] = "postponed"
        monkeypatch.setattr(restart_env, "_restart_wait_until", 60.0)
        monkeypatch.setattr(restart_env, "time", SimpleNamespace(monotonic=lambda: 0.0))
        assert restart_env._restart_wait_lock.acquire(blocking=False)
        yield restart_env
        restart_env._restart_wait_lock.release()

    def test_a_restart_request_during_the_wait_renews_it_and_says_so(self, client, step_up_headers, waiting, running_backup):
        response = client.post("/api/system/restart", headers=step_up_headers)
        assert response.status_code == 409
        assert "A restart is already waiting" in response.json()["message"] and running_backup in response.json()["message"]
        assert waiting._restart_wait_until == RESTART_WAIT_MAX_SEC

    def test_a_pull_during_the_wait_renews_it_and_says_so(self, client, step_up_headers, waiting, running_backup):
        with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")):
            body = _json(client.post("/api/system/git-pull", headers=step_up_headers))
        assert "A restart is already waiting" in body["message"] and body["restarting"] is False
        assert waiting._restart_wait_until == RESTART_WAIT_MAX_SEC

    def test_a_restore_during_the_wait_is_named_instead_of_asking_for_a_manual_restart(self, client, step_up_headers, waiting, pull_restart):
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            response = client.post("/api/system/restart", headers=step_up_headers)
            assert response.status_code == 409 and "already waiting because a backup restore" in response.json()["message"]
            with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")):
                message = _json(client.post("/api/system/git-pull", headers=step_up_headers))["message"]
        assert "a backup restore is running. A restart is already waiting" in message and "as soon as possible" not in message
        assert waiting._restart_wait_until == RESTART_WAIT_MAX_SEC

    def test_a_request_accepted_between_two_jobs_renews_the_wait(self, client, step_up_headers, waiting, pull_restart):
        assert client.post("/api/system/restart", headers=step_up_headers).status_code == 200
        assert waiting._restart_wait_until == RESTART_WAIT_MAX_SEC

    def test_the_waits_own_postponed_retry_does_not_renew_it(self, waiting, running_backup, monkeypatch):
        monkeypatch.setattr(waiting, "_restart_wait_until", 60.0)
        _run_execute_restart(waiting)
        assert waiting._restart_wait_until == 60.0

    def test_no_wait_is_claimed_when_none_is_running(self, client, step_up_headers, restart_env, running_backup):
        message = client.post("/api/system/restart", headers=step_up_headers).json()["message"]
        assert message.startswith("Cannot restart:")

    def test_the_loop_runs_until_the_renewed_deadline(self, wait, restart_env):
        looks = [0]

        def blocked():
            while True:
                looks[0] += 1
                if looks[0] == 10:
                    restart_env._renew_restart_wait()
                yield ["Automated Backup"]

        _, notify, waited = wait(blocked())
        assert waited == RESTART_WAIT_MAX_SEC + 10 * RESTART_WAIT_POLL_SEC
        notify.assert_called_once()

    def test_a_second_postponement_neither_warns_again_nor_starts_a_second_wait(self, restart_env, running_backup):
        assert restart_env._restart_wait_lock.acquire(blocking=False)
        try:
            _, notify, _ = _run_execute_restart(restart_env)
        finally:
            restart_env._restart_wait_lock.release()
        notify.assert_not_called()


def test_active_jobs_names_every_job_that_blocks_a_restart(client, restart_env, running_backup):
    body = _json(client.get("/api/system/active-jobs"))
    assert body["busy"] is False and body["active_jobs"] == {}
    assert body["restart_blocked_by"] == [running_backup]
    assert body["boot_id"] == restart_env._BOOT_ID


def test_active_jobs_reports_a_running_backup_restore(client):
    with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
        assert _json(client.get("/api/system/active-jobs"))["restore_in_progress"] is True


def test_execute_restart_skips_pip_install_when_not_pending(restart_env):
    """execute_restart() must not touch pip when nothing is pending and installed packages match requirements.lock."""
    mock_run, mock_notify, mock_kill = _run_execute_restart(restart_env)

    mock_run.assert_not_called()
    mock_notify.assert_not_called()
    mock_kill.assert_called_once()


def test_execute_restart_installs_when_packages_drifted_without_pending_flag(restart_env, monkeypatch):
    """A lost in-memory pull flag must not stop the reinstall while installed packages differ from requirements.lock."""
    monkeypatch.setattr(restart_env, "check_requirements_drift", lambda: ["torch: installed 2.13.0, requirements.lock pins ==2.14.1"])
    mock_run, mock_notify, mock_kill = _run_execute_restart(
        restart_env, pip_result=MagicMock(returncode=0, stdout="", stderr=""),
    )

    mock_run.assert_called_once()
    mock_kill.assert_called_once()
    assert mock_notify.call_args[0][:2] == ("system_update_status", "Success")


def test_execute_restart_aborts_and_gives_shell_command_when_pip_fails(restart_env):
    """A failed install must not restart onto missing packages; the notification carries the command to run by hand."""
    restart_env._requirements_changed_pending = True
    mock_run, mock_notify, mock_kill = _run_execute_restart(
        restart_env, pip_result=MagicMock(returncode=1, stdout="", stderr="ERROR: boom"),
    )

    mock_kill.assert_not_called()
    mock_notify.assert_called_once()
    assert mock_notify.call_args[0][:2] == ("system_update_status", "Error")
    assert _manual_pip_command() in mock_notify.call_args[0][2]
    assert "ERROR: boom" in mock_notify.call_args[0][2]
    assert restart_env._requirements_changed_pending is True
    assert restart_env._dependency_install["state"] == "failed"
    assert restart_env._dependency_install["command"] == _manual_pip_command()
    assert restart_env._dependency_install_lock.acquire(blocking=False)
    restart_env._dependency_install_lock.release()


def test_execute_restart_aborts_when_pip_times_out(restart_env):
    """A pip timeout is a failed install: no restart, flag kept, shell command reported."""
    import subprocess

    restart_env._requirements_changed_pending = True
    _, mock_notify, mock_kill = _run_execute_restart(
        restart_env, pip_side_effect=subprocess.TimeoutExpired(cmd="pip", timeout=1800),
    )

    mock_kill.assert_not_called()
    assert mock_notify.call_args[0][:2] == ("system_update_status", "Error")
    assert "within 30 minutes" in mock_notify.call_args[0][2]
    assert _manual_pip_command() in mock_notify.call_args[0][2]
    assert restart_env._requirements_changed_pending is True
    assert restart_env._dependency_install["state"] == "failed"


def test_execute_restart_does_not_start_a_second_pip_while_one_is_running(restart_env):
    """A second Restart click while pip runs must neither start another pip nor restart the app."""
    restart_env._requirements_changed_pending = True
    assert restart_env._dependency_install_lock.acquire(blocking=False)
    try:
        mock_run, mock_notify, mock_kill = _run_execute_restart(restart_env)
    finally:
        restart_env._dependency_install_lock.release()

    mock_run.assert_not_called()
    mock_notify.assert_not_called()
    mock_kill.assert_not_called()


@pytest.mark.api
def test_restart_reports_installing_when_dependencies_must_be_reinstalled(client, step_up_headers, restart_env):
    restart_env._requirements_changed_pending = True
    with patch("api.routes_system.execute_restart", new=AsyncMock()):
        resp = client.post("/api/system/restart", headers=step_up_headers)

    assert resp.status_code == 200
    body = _json(resp)
    assert body["installing"] is True
    assert "Installing updated dependencies" in body["message"]


@pytest.mark.api
def test_restart_keeps_quick_restart_message_when_nothing_to_install(client, step_up_headers, restart_env):
    with patch("api.routes_system.execute_restart", new=AsyncMock()):
        resp = client.post("/api/system/force-restart", headers=step_up_headers)

    assert resp.status_code == 200
    body = _json(resp)
    assert body["installing"] is False
    assert "back online in ~5-10 seconds" in body["message"]


@pytest.mark.api
def test_restart_is_refused_while_dependencies_are_installing(client, step_up_headers, restart_env):
    restart_env._dependency_install["state"] = "running"
    with patch("api.routes_system.execute_restart", new=AsyncMock()) as mock_restart:
        resp = client.post("/api/system/force-restart", headers=step_up_headers)

    assert resp.status_code == 409
    assert "already being installed" in _json(resp)["message"]
    mock_restart.assert_not_called()


@pytest.mark.api
def test_active_jobs_reports_package_drift_and_install_state(client, restart_env, monkeypatch):
    monkeypatch.setattr(restart_env, "check_requirements_drift", lambda: ["torch: installed 2.13.0, requirements.lock pins ==2.14.1"])
    restart_env._dependency_install.update(state="failed", command="/venv/bin/python3 -m pip install --require-hashes -r requirements.lock")

    body = _json(client.get("/api/system/active-jobs"))

    assert body["requirements_changed_pending"] is True
    assert body["dependency_install"] == {"state": "failed", "command": "/venv/bin/python3 -m pip install --require-hashes -r requirements.lock"}


@pytest.mark.api
def test_active_jobs_never_serves_pip_output_after_failed_install(client, restart_env):
    """pip's stderr belongs to the log and the Error notification; the active-jobs poll every session reads carries only state and command."""
    restart_env._requirements_changed_pending = True
    _, mock_notify, _ = _run_execute_restart(
        restart_env, pip_result=MagicMock(returncode=1, stdout="", stderr="ERROR: pip-secret-marker /srv/private/path"),
    )
    assert "pip-secret-marker" in mock_notify.call_args[0][2]

    resp = client.get("/api/system/active-jobs")

    assert "pip-secret-marker" not in resp.text
    assert set(_json(resp)["dependency_install"]) == {"state", "command"}


def test_bg_execute_ml_inference_runs_quantile_scoring_too():
    """The manual "Run Inference Now" trigger must match the scheduled ml_inference_job's
    behavior (update_daily_ml_predictions + score_quantile_predictions), not just the first
    half — the missing second call previously left price_q10/price_q90 stuck stale until the
    next scheduled run, even after a manual trigger reported success (found 2026-07-10)."""
    import api.routes_triggers

    with (
        patch("api.routes_triggers.get_ml_inference_tickers", return_value=["ZZINFER"]),
        patch("api.routes_triggers.update_daily_ml_predictions") as mock_predict,
        patch("api.routes_triggers.score_quantile_predictions") as mock_quantile,
    ):
        api.routes_triggers.bg_execute_ml_inference()

    mock_predict.assert_called_once_with(["ZZINFER"])
    mock_quantile.assert_called_once_with(["ZZINFER"])


def test_bg_execute_ml_training_runs_the_same_child_process_as_the_scheduled_job():
    """The manual "Run Training Now" trigger must match the scheduled ml_training_job: the classifier child and then the quantile child (the missing-second-call
    pattern of bg_execute_ml_inference)."""
    import api.routes_triggers

    with patch("api.routes_triggers.run_ml_training_children") as mock_child:
        api.routes_triggers.bg_execute_ml_training()

    mock_child.assert_called_once_with()


def test_bg_execute_ml_training_reports_a_failed_child_as_an_error():
    import api.routes_triggers
    from job_process import ChildJobFailed
    from scheduling.scheduler_manifest import job_label

    with patch("api.routes_triggers.run_ml_training_children", side_effect=ChildJobFailed("exited with code 7")), \
            patch("api.routes_triggers.log_sched_notification") as notify:
        api.routes_triggers.bg_execute_ml_training()

    notify.assert_called_once_with("Error", f"{job_label('ml_training_job')} failed: exited with code 7")


@pytest.mark.api
def test_post_learn_session_returns_cards(client):
    resp = client.post("/api/learn/session")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data.get("status") == "success"
    assert isinstance(data.get("cards"), list)
    assert len(data["cards"]) == 10


@pytest.mark.api
def test_post_learn_session_with_section_id_scopes_to_that_section(client):
    resp = client.post("/api/learn/session?section_id=candlesticks&size=30")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data.get("status") == "success"

    from learn import learn_cards_seed
    expected_total = sum(1 for c in learn_cards_seed.CARDS if c["section_id"] == "candlesticks")
    assert len(data["cards"]) == expected_total


@pytest.mark.api
def test_post_learn_answer_creates_state_and_advances_box(client):
    resp = client.post("/api/learn/answer", json={"term_key": "market-capitalisation", "grade": "good"})
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data.get("status") == "success"
    assert data["box"] == 1
    assert data["term_key"] == "market-capitalisation"

    from db import database as _db
    conn = _db.get_connection()
    try:
        row = conn.execute(
            "SELECT box FROM learn_term_state WHERE term_key = 'market-capitalisation'"
        ).fetchone()
        assert row["box"] == 1
    finally:
        conn.execute("DELETE FROM learn_term_state WHERE term_key = 'market-capitalisation'")
        conn.commit()
        conn.close()


@pytest.mark.api
def test_post_learn_answer_invalid_grade_returns_400(client):
    resp = client.post("/api/learn/answer", json={"term_key": "market-capitalisation", "grade": "bogus"})
    assert resp.status_code == 400


@pytest.mark.api
def test_post_learn_answer_unknown_term_key_returns_400(client):
    resp = client.post("/api/learn/answer", json={"term_key": "not-a-real-term", "grade": "good"})
    assert resp.status_code == 400


@pytest.mark.api
def test_post_learn_preference_persists_unlock_all_flag(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/learn/preference", json={"unlock_all": True})
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    mock_update.assert_called_once_with({"UI_PREFERENCES": {"GLOSSARY_LEARN_UNLOCK_ALL": True}})


@pytest.mark.api
def test_post_learn_preference_persists_study_all_flag(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/learn/preference", json={"study_all": True})
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    mock_update.assert_called_once_with({"UI_PREFERENCES": {"GLOSSARY_LEARN_STUDY_ALL": True}})


@pytest.mark.api
def test_post_learn_preference_with_both_fields_persists_both(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/learn/preference", json={"unlock_all": False, "study_all": True})
    assert resp.status_code == 200
    mock_update.assert_called_once_with(
        {"UI_PREFERENCES": {"GLOSSARY_LEARN_UNLOCK_ALL": False, "GLOSSARY_LEARN_STUDY_ALL": True}}
    )


@pytest.mark.api
def test_post_ui_preferences_columns_persists_portfolio_scope(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/columns", json={
            "scope": "portfolio",
            "hidden_core_columns": ["sentiment"],
            "shown_optional_columns": ["trailing_pe", "beta"],
        })
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    mock_update.assert_called_once_with({"UI_PREFERENCES": {
        "PORTFOLIO_HIDDEN_CORE_COLUMNS": ["sentiment"],
        "PORTFOLIO_SHOWN_OPTIONAL_COLUMNS": ["trailing_pe", "beta"],
    }})


@pytest.mark.api
def test_post_ui_preferences_columns_persists_watchlist_scope(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/columns", json={
            "scope": "watchlist",
            "hidden_core_columns": [],
            "shown_optional_columns": ["market_cap"],
        })
    assert resp.status_code == 200
    mock_update.assert_called_once_with({"UI_PREFERENCES": {
        "WATCHLIST_HIDDEN_CORE_COLUMNS": [],
        "WATCHLIST_SHOWN_OPTIONAL_COLUMNS": ["market_cap"],
    }})


@pytest.mark.api
def test_post_ui_preferences_columns_rejects_invalid_scope(client):
    resp = client.post("/api/ui-preferences/columns", json={"scope": "bogus"})
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"


@pytest.mark.api
def test_post_ui_preferences_views_persists_portfolio_scope(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/views", json={
            "scope": "portfolio",
            "views": [{"name": "My View", "columns": ["ticker", "price", "score"]}],
        })
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    mock_update.assert_called_once_with({"UI_PREFERENCES": {
        "PORTFOLIO_VIEWS": [{"name": "My View", "columns": ["ticker", "price", "score"]}],
    }})


@pytest.mark.api
def test_ui_preferences_columns_accept_the_largest_registry_column_list(client):
    from constants import TABLE_COLUMN_KEYS_MAX
    from helpers.table_columns_helpers import all_columns_for_page
    assert max(len(all_columns_for_page(p)) for p in ("portfolio", "watchlist")) <= TABLE_COLUMN_KEYS_MAX
    with patch("api.routes.update_config_atomic"):
        resp = client.post("/api/ui-preferences/columns", json={
            "scope": "portfolio", "column_order": ["ticker"] * TABLE_COLUMN_KEYS_MAX,
        })
    assert resp.status_code == 200


@pytest.mark.api
def test_ui_preferences_columns_reject_oversize_lists_and_keys(client):
    from constants import TABLE_COLUMN_KEY_MAX_CHARS, TABLE_COLUMN_KEYS_MAX
    too_long_list = ["ticker"] * (TABLE_COLUMN_KEYS_MAX + 1)
    too_long_key = "k" * (TABLE_COLUMN_KEY_MAX_CHARS + 1)
    with patch("api.routes.update_config_atomic") as mock_update:
        for body in (
            {"scope": "portfolio", "hidden_core_columns": too_long_list},
            {"scope": "portfolio", "shown_optional_columns": too_long_list},
            {"scope": "portfolio", "column_order": too_long_list},
            {"scope": "portfolio", "shown_optional_columns": [too_long_key]},
        ):
            assert client.post("/api/ui-preferences/columns", json=body).status_code == 422
    mock_update.assert_not_called()


@pytest.mark.api
def test_ui_preferences_views_reject_oversize_payloads(client):
    from constants import (
        TABLE_FILTER_CONDITIONS_MAX, TABLE_FILTER_VALUE_MAX_CHARS, TABLE_VIEW_NAME_MAX_CHARS, TABLE_VIEWS_MAX,
    )
    view = {"name": "V", "columns": ["ticker"]}
    condition = {"key": "price", "operator": "gt", "value": "1"}
    payloads = [
        [view] * (TABLE_VIEWS_MAX + 1),
        [{**view, "name": "n" * (TABLE_VIEW_NAME_MAX_CHARS + 1)}],
        [{**view, "columns": ["ticker"] * 201}],
        [{**view, "filter": {"logic": "AND", "conditions": [condition] * (TABLE_FILTER_CONDITIONS_MAX + 1)}}],
        [{**view, "filter": {"conditions": [{**condition, "value": "9" * (TABLE_FILTER_VALUE_MAX_CHARS + 1)}]}}],
    ]
    with patch("api.routes.update_config_atomic") as mock_update:
        for views in payloads:
            resp = client.post("/api/ui-preferences/views", json={"scope": "portfolio", "views": views})
            assert resp.status_code == 422
    mock_update.assert_not_called()


@pytest.mark.api
def test_ui_preferences_views_accept_the_cap(client):
    from constants import TABLE_VIEWS_MAX
    with patch("api.routes.update_config_atomic"):
        resp = client.post("/api/ui-preferences/views", json={
            "scope": "portfolio", "views": [{"name": f"V{i}", "columns": ["ticker"]} for i in range(TABLE_VIEWS_MAX)],
        })
    assert resp.status_code == 200


@pytest.mark.api
def test_post_ui_preferences_views_persists_watchlist_scope(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/views", json={"scope": "watchlist", "views": []})
    assert resp.status_code == 200
    mock_update.assert_called_once_with({"UI_PREFERENCES": {"WATCHLIST_VIEWS": []}})


@pytest.mark.api
def test_post_ui_preferences_views_rejects_invalid_scope(client):
    resp = client.post("/api/ui-preferences/views", json={"scope": "bogus", "views": []})
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"


@pytest.mark.api
def test_post_ui_preferences_views_persists_filter_conditions(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/views", json={
            "scope": "portfolio",
            "views": [{
                "name": "Oversold",
                "columns": ["ticker", "price", "rsi"],
                "filter": {"logic": "AND", "conditions": [{"key": "rsi", "operator": "lt", "value": "30"}]},
            }],
        })
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    mock_update.assert_called_once_with({"UI_PREFERENCES": {
        "PORTFOLIO_VIEWS": [{
            "name": "Oversold",
            "columns": ["ticker", "price", "rsi"],
            "filter": {"logic": "AND", "conditions": [{"key": "rsi", "operator": "lt", "value": "30"}]},
        }],
    }})


@pytest.mark.api
def test_post_ui_preferences_views_persists_or_logic(client):
    """The Low Target / High Target 'has a target set' use case needs OR, not AND."""
    with patch("api.routes.update_config_atomic") as mock_update:
        resp = client.post("/api/ui-preferences/views", json={
            "scope": "watchlist",
            "views": [{
                "name": "Has Target Set",
                "columns": ["ticker", "low_target", "high_target"],
                "filter": {"logic": "OR", "conditions": [
                    {"key": "low_target", "operator": "not_empty"},
                    {"key": "high_target", "operator": "not_empty"},
                ]},
            }],
        })
    assert resp.status_code == 200
    saved_view = mock_update.call_args[0][0]["UI_PREFERENCES"]["WATCHLIST_VIEWS"][0]
    assert saved_view["filter"]["logic"] == "OR"
    assert len(saved_view["filter"]["conditions"]) == 2


@pytest.mark.api
def test_post_ui_preferences_views_defaults_filter_logic_to_and(client):
    with patch("api.routes.update_config_atomic") as mock_update:
        client.post("/api/ui-preferences/views", json={
            "scope": "portfolio",
            "views": [{"name": "V", "columns": ["ticker"], "filter": {"conditions": []}}],
        })
    saved_view = mock_update.call_args[0][0]["UI_PREFERENCES"]["PORTFOLIO_VIEWS"][0]
    assert saved_view["filter"]["logic"] == "AND"


@pytest.mark.api
def test_post_ui_preferences_views_rejects_filter_condition_missing_operator(client):
    resp = client.post("/api/ui-preferences/views", json={
        "scope": "portfolio",
        "views": [{"name": "Bad", "columns": ["ticker"], "filter": {"conditions": [{"key": "rsi"}]}}],
    })
    assert resp.status_code == 422


@pytest.mark.api
def test_post_ui_preferences_views_rejects_invalid_filter_logic(client):
    resp = client.post("/api/ui-preferences/views", json={
        "scope": "portfolio",
        "views": [{"name": "Bad", "columns": ["ticker"], "filter": {"logic": "XOR", "conditions": []}}],
    })
    assert resp.status_code == 422


@pytest.mark.api
def test_post_learn_session_with_study_all_includes_locked_levels(client):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM learn_term_state")
        conn.commit()

        from learn import glossary_learn_engine
        overview_result = glossary_learn_engine.overview()
        level1_total = next(
            lvl["total"] for lvl in overview_result["levels"] if lvl["section_id"] == "market-fundamentals"
        )
        studied = max(level1_total - 25, 0)
        conn.execute(
            """INSERT INTO learn_term_state (term_key, box, total_reviews, due_at)
               SELECT term_key, 1, 1, '2999-01-01 00:00:00' FROM learn_cards WHERE section_id = 'market-fundamentals' ORDER BY term_key LIMIT ?""",
            (studied,))
        conn.commit()
        assert studied / level1_total < glossary_learn_engine.UNLOCK_THRESHOLD, "the studied cards must not unlock level 2"

        gated_resp = client.post("/api/learn/session?size=30")
        assert len(gated_resp.json()["cards"]) == level1_total - studied

        unlocked_resp = client.post("/api/learn/session?size=30&study_all=true")
        assert unlocked_resp.status_code == 200
        assert len(unlocked_resp.json()["cards"]) == 30
    finally:
        conn.execute("DELETE FROM learn_term_state")
        conn.commit()
        conn.close()


@pytest.mark.api
@pytest.mark.parametrize("scope", ["portfolio", "watchlist"])
def test_post_column_order_persists_normalized_order(client, scope):
    from helpers.table_columns_helpers import normalize_column_order
    with patch("api.routes.update_config_atomic") as update:
        response = client.post("/api/ui-preferences/columns", json={
            "scope": scope, "column_order": ["score", "price", "score", "unknown"]})
    assert response.status_code == 200
    assert update.call_args.args[0]["UI_PREFERENCES"][f"{scope.upper()}_COLUMN_ORDER"] == normalize_column_order(["score", "price"], scope)


@pytest.mark.api
@pytest.mark.parametrize("scope", ["portfolio", "watchlist"])
def test_post_view_preserves_order_visibility_and_filter(client, scope):
    from helpers.table_columns_helpers import normalize_column_order
    view = {"name": "Ordered", "columns": ["ticker", "score", "price"],
            "column_order": ["score", "price"],
            "filter": {"logic": "AND", "conditions": [{"key": "score", "operator": "gt", "value": "60"}]}}
    with patch("api.routes.update_config_atomic") as update:
        response = client.post("/api/ui-preferences/views", json={"scope": scope, "views": [view]})
    assert response.status_code == 200
    saved = update.call_args.args[0]["UI_PREFERENCES"][f"{scope.upper()}_VIEWS"][0]
    assert saved == dict(view, column_order=normalize_column_order(view["column_order"], scope))


@pytest.mark.api
@pytest.mark.parametrize("endpoint,payload", [
    ("columns", {"column_order": "price"}),
    ("views", {"views": [{"name": "Invalid", "columns": [], "column_order": [42]}]}),
])
def test_post_column_order_rejects_invalid_types(client, endpoint, payload):
    response = client.post(f"/api/ui-preferences/{endpoint}", json=dict(scope="portfolio", **payload))
    assert response.status_code == 422


@pytest.mark.api
@pytest.mark.parametrize("success", [True, False])
def test_fx_refresh_awaits_force_attempt_and_retains_last_good(client, monkeypatch, success):
    from db.helpers import get_cached_fx_quote, upsert_fx_quote
    from data_sources.yahoo_engine import yahoo_engine

    upsert_fx_quote("CADGBP=X", 0.6, 1000)
    def refresh(pair, *, force):
        assert pair == "CADGBP=X" and force is True
        if success:
            upsert_fx_quote(pair, 0.65, 2000)
            return 0.65
        return None
    monkeypatch.setattr(yahoo_engine, "get_fx_rate", refresh)
    response = client.post("/api/fx/refresh", json={"currency": "CAD"})
    assert response.status_code == 200
    assert response.json()["status"] == ("success" if success else "error")
    assert get_cached_fx_quote("CADGBP=X")["rate"] == (0.65 if success else 0.6)
    assert response.json()["quotes"][0]["updated_at"] == (2000 if success else 1000)


@pytest.mark.api
@pytest.mark.parametrize("currency", ["../USD", "USDGBP=X", "usd", "", "USDD"])
def test_fx_refresh_rejects_invalid_currency(client, currency):
    assert client.post("/api/fx/refresh", json={"currency": currency}).status_code == 422


@pytest.mark.api
@pytest.mark.parametrize("currency", ["GBP", "GBp"])
def test_fx_refresh_base_currency_needs_no_network(client, monkeypatch, currency):
    from data_sources.yahoo_engine import yahoo_engine

    monkeypatch.setattr(yahoo_engine, "get_fx_rate", lambda *args, **kwargs: pytest.fail("base currency must not fetch"))
    response = client.post("/api/fx/refresh", json={"currency": currency})
    assert response.json()["status"] == "success"
    assert response.json()["quotes"] == []


@pytest.mark.api
def test_post_watchlist_add_rejects_an_unsafe_ticker_without_a_yahoo_lookup(client):
    from db import database as _db
    with patch("accounts.accounts_engine.resolve_watchlist_metadata") as mock_meta:
        resp = client.post("/api/watchlist/add", json={"ticker": "../X"})
    assert resp.status_code == 422
    assert "ticker" in _json(resp)["message"]
    mock_meta.assert_not_called()
    assert "../X" not in _db.get_watchlist_tickers()


@pytest.mark.api
def test_post_intraday_monitor_add_rejects_an_unsafe_ticker(client):
    from db import database as _db
    resp = client.post("/api/intraday-monitor/add", json={"ticker": "../X"})
    assert resp.status_code == 422
    conn = _db.get_connection()
    try:
        assert conn.execute("SELECT 1 FROM intraday_monitors WHERE ticker = '../X'").fetchone() is None
    finally:
        conn.close()


@pytest.mark.api
def test_git_pull_failure_does_not_return_git_output(client, step_up_headers):
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
        return MagicMock(returncode=1, stdout="", stderr="error: Your local changes to /opt/secret/path would be overwritten")

    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 500
    assert "/opt/secret/path" not in resp.text


def _pull_with_log(commits, all_files, per_commit_files=None):
    """commits: (sha, subject, body) tuples; per_commit_files maps sha to the stdout of its own diff."""
    log = "".join(f"{sha}\x1f{subject}\x1f{body}\x1e\n" for sha, subject, body in commits)

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Updating abc..def\n secret_file.py | 2 +-\n", stderr="")
        if cmd[:2] == ["git", "log"]:
            return MagicMock(returncode=0, stdout=log, stderr="")
        if cmd[:2] == ["git", "diff"]:
            if cmd[-1] == "HEAD":
                return MagicMock(returncode=0, stdout=all_files, stderr="")
            return MagicMock(returncode=0, stdout=(per_commit_files or {}).get(cmd[-1], ""), stderr="")
        return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
    return fake_run


@pytest.mark.api
def test_git_pull_success_lists_pull_requests_without_git_output(client, step_up_headers, pull_restart):
    fake_run = _pull_with_log([("a1b2c3d", "Add widget (#12)", "")], "main.py\nstatic/js/app.js\n")
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    message = _json(resp)["message"]
    assert message.startswith("Update successful. 1 commit(s) pulled, 2 file(s) changed.")
    assert "Pull requests:\n• #12 Add widget" in message
    assert "Direct commits to main:" not in message
    assert "secret_file.py" not in resp.text
    assert "Updating abc..def" not in resp.text


@pytest.mark.api
def test_git_pull_squash_pr_shows_title_and_number_without_its_files(client, step_up_headers, pull_restart):
    fake_run = _pull_with_log(
        [("a1b2c3d", "Add widget (#12)", ""), ("e4f5a6b", "Fix chart (#13)", "")],
        "main.py\nstatic/js/app.js\n",
        {"a1b2c3d": "main.py\n", "e4f5a6b": "static/js/app.js\n"},
    )
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    message = _json(resp)["message"]
    assert "2 commit(s) pulled" in message
    assert "• #12 Add widget" in message
    assert "• #13 Fix chart" in message
    assert "a1b2c3d" not in message
    assert "main.py" not in message
    assert "static/js/app.js" not in message


@pytest.mark.api
def test_git_pull_direct_commit_is_listed_with_its_files(client, step_up_headers, pull_restart):
    fake_run = _pull_with_log(
        [("9f8e7d6", "Tweak threshold", ""), ("a1b2c3d", "Add widget (#12)", "")],
        "main.py\nREADME.md\nstatic/js/app.js\n",
        {"9f8e7d6": "main.py\nREADME.md\n"},
    )
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    message = _json(resp)["message"]
    assert "3 file(s) changed" in message
    assert "Pull requests:\n• #12 Add widget" in message
    assert "Direct commits to main:\n• 9f8e7d6 Tweak threshold\n   · main.py\n   · README.md" in message
    assert "static/js/app.js" not in message


@pytest.mark.api
def test_git_pull_merge_commit_takes_pr_title_from_body(client, step_up_headers, pull_restart):
    fake_run = _pull_with_log(
        [("c0ffee1", "Merge pull request #7 from someone/feature-x", "\nAdd the x feature\n\nLonger text\n")],
        "main.py\n",
        {"c0ffee1": "main.py\n"},
    )
    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    message = _json(resp)["message"]
    assert "• #7 Add the x feature" in message
    assert "someone/feature-x" not in message
    assert "Direct commits to main:" not in message
    assert "main.py" not in message


@pytest.mark.api
def test_git_pull_reports_already_up_to_date_when_head_unchanged(client, step_up_headers):
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Already up to date.\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="samesha\n", stderr="")

    with patch("api.routes_system.subprocess.run", side_effect=fake_run):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["message"] == "Already up to date."
    assert body["requirements_changed"] is False


def _pull_diff(files):
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "pull"]:
            return MagicMock(returncode=0, stdout="Updating abc..def\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return MagicMock(returncode=0, stdout=files, stderr="")
        if cmd[:2] == ["git", "log"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
    return fake_run


@pytest.mark.api
def test_git_pull_with_code_change_restarts_the_idle_service(client, step_up_headers, pull_restart):
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\nstatic/js/app.js\n")):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["restarting"] is True
    assert body["installing"] is False
    assert "Restarting the service" in body["message"]
    pull_restart.assert_called_once()


@pytest.mark.api
def test_git_pull_with_code_change_and_changed_dependencies_reports_installing(client, step_up_headers, pull_restart):
    import api.routes_system

    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")), \
         patch.object(api.routes_system, "_reinstall_needed", return_value=True):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    body = _json(resp)
    assert body["restarting"] is True
    assert body["installing"] is True
    assert "Installing updated dependencies" in body["message"]
    pull_restart.assert_called_once()


@pytest.mark.api
def test_git_pull_with_only_docs_and_tests_changed_does_not_restart(client, step_up_headers, pull_restart):
    files = "README.md\nassets/x.md\nassets/img/y.png\ntests/test_a.py\n.github/workflows/tests.yml\n"
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff(files)):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["restarting"] is False
    assert body["installing"] is False
    assert "No restart needed" in body["message"]
    pull_restart.assert_not_called()


@pytest.mark.api
def test_git_pull_with_one_code_file_among_docs_restarts(client, step_up_headers, pull_restart):
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("README.md\ntemplates/index.html\n")):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert _json(resp)["restarting"] is True
    pull_restart.assert_called_once()


@pytest.mark.api
def test_git_pull_with_code_change_while_a_job_runs_names_the_job_and_skips_restart(client, step_up_headers, pull_restart):
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")), \
         patch("scheduling.scheduler_engine.get_active_jobs", return_value={"Quantamental Analysis Engine": "2026-01-01T00:00:00"}):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["restarting"] is False
    assert "Not restarted: Quantamental Analysis Engine is running." in body["message"]
    pull_restart.assert_not_called()


@pytest.mark.api
def test_git_pull_with_code_change_during_a_restore_skips_restart(client, step_up_headers, pull_restart):
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")), \
         patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    assert resp.status_code == 200
    body = _json(resp)
    assert body["restarting"] is False
    assert "restore is in progress" in body["message"]
    assert "Not restarted" in body["message"]
    pull_restart.assert_not_called()


@pytest.mark.api
def test_git_pull_with_code_change_during_a_dependency_install_skips_restart(client, step_up_headers, pull_restart, restart_env):
    restart_env._dependency_install["state"] = "running"
    with patch("api.routes_system.subprocess.run", side_effect=_pull_diff("main.py\n")):
        resp = client.post("/api/system/git-pull", headers=step_up_headers)
    body = _json(resp)
    assert body["restarting"] is False
    assert "already being installed" in body["message"]
    pull_restart.assert_not_called()


@pytest.mark.parametrize(
    "path, exempt",
    [
        ("README.md", True),
        ("assets/api_reference.md", True),
        ("assets/logo.png", True),
        ("tests/api/test_x.py", True),
        (".github/workflows/tests.yml", True),
        ("main.py", False),
        ("static/js/app.js", False),
        ("templates/index.html", False),
        ("requirements.lock", False),
        ("api/assets/x.py", False),
        ("testsuite/run.py", False),
    ],
)
def test_pull_needs_restart_exempts_only_docs_and_tests(path, exempt):
    import api.routes_system

    assert api.routes_system._pull_needs_restart(path) is (not exempt)


@pytest.mark.api
def test_yahoo_ipv6_test_hides_unclassified_error_text(client):
    with patch("api.routes_system.cffi_requests.Session"), \
            patch("data_sources.yahoo_engine.fetch_diagnostic_history", side_effect=RuntimeError("curl: (35) TLS handshake to 10.0.0.9 failed")):
        resp = client.post("/api/settings/test-yahoo-ipv6", json={"ipv6_address": "2001:db8::1"})
    assert resp.status_code == 502
    assert "10.0.0.9" not in resp.text and "curl" not in resp.text


@pytest.mark.api
@pytest.mark.parametrize("log_dir", ["/etc", "/var/log/app", "../outside", "logs/../../outside", "", "   "])
def test_post_settings_rejects_a_log_dir_outside_the_project(client, step_up_headers, log_dir):
    resp = client.post("/api/settings", json={"FILE_LOGGING": {"LOG_DIR": log_dir}}, headers=step_up_headers)
    assert resp.status_code == 422, f"{log_dir!r} → {resp.status_code}"


@pytest.mark.api
def test_post_settings_accepts_a_relative_log_dir(client, step_up_headers):
    import config as _config
    resp = client.post("/api/settings", json={"FILE_LOGGING": {"ENABLED": False, "LOG_DIR": "logs/archive"}},
                       headers=step_up_headers)
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["FILE_LOGGING"]["LOG_DIR"] == "logs/archive"
    client.post("/api/settings", json={"FILE_LOGGING": {"LOG_DIR": "logs"}}, headers=step_up_headers)


@pytest.mark.api
@pytest.mark.parametrize("routing", [
    {"not_a_source": {"in_app": True}},
    {"crash_alert": True},
    {"crash_alert": ["in_app"]},
    {"crash_alert": {"in_app": "yes"}},
    {"crash_alert": {"in_app": 1}},
    {"crash_alert": {"carrier_pigeon": True}},
    ["crash_alert"],
])
def test_post_settings_rejects_a_malformed_notification_routing(client, step_up_headers, routing):
    resp = client.post("/api/settings", json={"NOTIFICATION_ROUTING": routing}, headers=step_up_headers)
    assert resp.status_code == 422, f"{routing!r} → {resp.status_code}"


@pytest.mark.api
@pytest.mark.parametrize("targets", [
    {"unknown_section": {}},
    {"sector_targets": ["Technology"]},
    {"sector_targets": {"Technology": 35}},
    {"sector_targets": {"Technology": {"max": "35"}}},
    {"sector_targets": {"Technology": {"max": True}}},
    {"sector_targets": {"Technology": {"max": 150}}},
    {"sector_targets": {"Technology": {"max": -1}}},
    {"sector_targets": {"Technology": {"limit": 10}}},
    {"sector_targets": {"": {"max": 10}}},
    {"sector_targets": {"x" * 65: {"max": 10}}},
    {"concentration_targets": {"hhi_max": 2}},
    {"concentration_targets": {"max_single_position_pct": 101}},
    {"concentration_targets": {"made_up_limit": 5}},
    {"risk_metric_targets": {"portfolio_beta_max": "high"}},
    "all",
])
def test_post_settings_rejects_malformed_xray_targets(client, step_up_headers, targets):
    resp = client.post("/api/settings", json={"XRAY_TARGETS": targets}, headers=step_up_headers)
    assert resp.status_code == 422, f"{targets!r} → {resp.status_code}"


@pytest.mark.api
def test_post_settings_accepts_a_full_ui_shaped_xray_targets_payload(client, step_up_headers):
    import config as _config
    payload = {"XRAY_TARGETS": {
        "market_development": {"Developed Markets": {"min": 80, "max": 95}},
        "country_concentration": {"United States": {"min": None, "max": 70}},
        "sector_targets": {"Technology": {"min": None, "max": 35}},
        "concentration_targets": {"max_single_position_pct": 15, "hhi_max": 0.15},
        "risk_metric_targets": {"portfolio_beta_min": 0.6},
        "income_targets": {"dividend_yield_min_pct": None},
    }}
    resp = client.post("/api/settings", json=payload, headers=step_up_headers)
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["XRAY_TARGETS"]["country_concentration"]["United States"]["max"] == 70


@pytest.fixture
def data_sources_restored(client, step_up_headers):
    import config as _config
    original = _config.load_config()["DATA_SOURCES"]
    yield original
    client.post("/api/settings", json={"DATA_SOURCES": original}, headers=step_up_headers)


@pytest.mark.api
def test_post_settings_with_data_sources_round_trips(client, step_up_headers, data_sources_restored):
    import config as _config
    block = {"lsedata": {"enabled": True, "calls_per_minute": 30, "rows_per_day": 1000, "concurrent_downloads": 2},
             "finviz": {"enabled": True, "calls_per_minute": 9}}
    resp = client.post("/api/settings", json={"DATA_SOURCES": block}, headers=step_up_headers)
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["DATA_SOURCES"] == block


@pytest.mark.api
@pytest.mark.parametrize("mutate", [
    lambda b: b["lsedata"].pop("rows_per_day"),
    lambda b: b.pop("finviz"),
    lambda b: b.update(nosuch={"enabled": True}),
    lambda b: b["finviz"].update(calls_per_minute=0),
    lambda b: b["finviz"].update(calls_per_minute=16),
    lambda b: b["finviz"].update(enabled="yes"),
    lambda b: b["lsedata"].update(calls_per_minute=1.5),
    lambda b: b["lsedata"].update(calls_per_minute=-1),
    lambda b: b["lsedata"].update(calls_per_minute=True),
], ids=["missing-limit", "missing-source", "unknown-source", "finviz-0", "finviz-16", "non-bool-enabled", "float-limit", "negative", "bool-limit"])
def test_post_settings_rejects_invalid_data_sources_and_keeps_config(client, step_up_headers, data_sources_restored, mutate):
    import copy
    import config as _config
    block = copy.deepcopy(data_sources_restored)
    mutate(block)
    resp = client.post("/api/settings", json={"DATA_SOURCES": block}, headers=step_up_headers)
    assert resp.status_code == 422, resp.text
    assert _config.load_config()["DATA_SOURCES"] == data_sources_restored


@pytest.mark.api
@pytest.mark.parametrize("literal", ["Infinity", "NaN", "1e999"])
def test_post_settings_rejects_non_finite_data_sources_limits(client, step_up_headers, data_sources_restored, literal):
    import config as _config
    body = '{"DATA_SOURCES": {"lsedata": {"enabled": true, "calls_per_minute": %s, "rows_per_day": 0, "concurrent_downloads": 1}, "finviz": {"enabled": false, "calls_per_minute": 13}}}' % literal
    resp = client.post("/api/settings", content=body, headers={**step_up_headers, "Content-Type": "application/json"})
    assert resp.status_code == 422, resp.text
    assert _config.load_config()["DATA_SOURCES"] == data_sources_restored


@pytest.fixture
def insider_feed_restored(client, step_up_headers):
    import config as _config
    original = _config.load_config()["FINVIZ_INSIDER_FEED"]
    yield original
    client.post("/api/settings", json={"FINVIZ_INSIDER_FEED": original}, headers=step_up_headers)


@pytest.mark.api
def test_post_settings_with_the_insider_feed_round_trips(client, step_up_headers, insider_feed_restored):
    import config as _config
    block = {"BUY": False, "SALE": True, "OPTION_EXERCISE": True, "PROPOSED_SALE": True}
    resp = client.post("/api/settings", json={"FINVIZ_INSIDER_FEED": block}, headers=step_up_headers)
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["FINVIZ_INSIDER_FEED"] == block


@pytest.mark.api
@pytest.mark.parametrize("block", [
    {"BUY": True}, {"BUY": "yes", "SALE": True, "OPTION_EXERCISE": False, "PROPOSED_SALE": False},
    {"BUY": True, "SALE": True, "OPTION_EXERCISE": False, "PROPOSED_SALE": False, "GIFT": True},
], ids=["missing-keys", "non-bool", "unknown-key"])
def test_post_settings_rejects_an_invalid_insider_feed_and_keeps_config(client, step_up_headers, insider_feed_restored, block):
    import config as _config
    resp = client.post("/api/settings", json={"FINVIZ_INSIDER_FEED": block}, headers=step_up_headers)
    assert resp.status_code == 422, resp.text
    assert _config.load_config()["FINVIZ_INSIDER_FEED"] == insider_feed_restored


def test_the_live_price_stream_setting_is_saved_and_checked(client, step_up_headers):
    import config as _config
    original = _config.load_config()["LIVE_PRICE_STREAM"]
    try:
        assert client.post("/api/settings", json={"LIVE_PRICE_STREAM": "full_session"}, headers=step_up_headers).status_code == 200
        assert _config.load_config()["LIVE_PRICE_STREAM"] == "full_session"
        assert client.post("/api/settings", json={"LIVE_PRICE_STREAM": "always"}, headers=step_up_headers).status_code == 422
        assert _config.load_config()["LIVE_PRICE_STREAM"] == "full_session"
    finally:
        client.post("/api/settings", json={"LIVE_PRICE_STREAM": original}, headers=step_up_headers)


@pytest.fixture
def scratch_config(tmp_path, monkeypatch):
    """A config.json of the test's own, so a stored window can be one that POST /api/settings refuses."""
    import config as _config
    from scheduling.scheduler_engine import reload_scheduler
    path = tmp_path / "config.json"

    def write(scheduling=None):
        path.write_text(json.dumps({"SCHEDULING": scheduling or {}}))
        _config._clear_config_cache()

    monkeypatch.setattr(_config, "SECRETS_PATH", path)
    write()
    _config.load_config()
    yield SimpleNamespace(path=path, write=write)
    monkeypatch.undo()
    _config._clear_config_cache()
    reload_scheduler()


def _save(client, headers, payload):
    return client.post("/api/settings", json=payload, headers=headers)


def _assert_refused_and_unwritten(client, headers, scratch, payload, message):
    import config as _config
    file_before, config_before = scratch.path.read_text(), _config.load_config()
    resp = _save(client, headers, payload)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"status": "error", "message": message}
    assert scratch.path.read_text() == file_before
    assert _config.load_config() == config_before


def _order_message(job_id, start, end):
    from scheduling.scheduler_engine import job_label
    return f"{job_label(job_id)}: the end time ({end}) must not be before the start time ({start})."


def _hour_message(job_id, start, end):
    from scheduling.scheduler_engine import job_label
    return f"{job_label(job_id)}: the end time ({end}) must be at least one hour after the start time ({start})."


HOUR_JOBS = {"INTRADAY_SCAN": "intraday_orchestrator_job", "AI_CONTAGION": "ai_contagion_job", "TRAP_MONITORS": "trap_monitor_job"}


@pytest.mark.api
@pytest.mark.parametrize("key", HOUR_JOBS)
@pytest.mark.parametrize("start, end, message", [("21:00", "09:00", _order_message), ("09:00", "09:30", _hour_message), ("09:00", "09:59", _hour_message)])
def test_post_settings_rejects_a_window_that_would_never_run(client, step_up_headers, scratch_config, key, start, end, message):
    payload = {"SCHEDULING": {key: {"ENABLED": True, "START_TIME": start, "END_TIME": end}}}
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, payload, message(HOUR_JOBS[key], start, end))


@pytest.mark.api
@pytest.mark.parametrize("key", HOUR_JOBS)
def test_post_settings_accepts_a_window_of_exactly_one_hour(client, step_up_headers, scratch_config, key):
    import config as _config
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: {"ENABLED": True, "START_TIME": "09:00", "END_TIME": "10:00"}}})
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["SCHEDULING"][key]["END_TIME"] == "10:00"


@pytest.mark.api
@pytest.mark.parametrize("key", HOUR_JOBS)
@pytest.mark.parametrize("minutes", [0, 121])
def test_post_settings_rejects_an_interval_out_of_range(client, step_up_headers, scratch_config, key, minutes):
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: {"INTERVAL_MINUTES": minutes}}})
    assert resp.status_code == 422, resp.text
    assert "INTERVAL_MINUTES" in str(resp.json()["detail"])


@pytest.mark.api
@pytest.mark.parametrize("key, job_id", [("SENTIMENT_ENGINE", "sentiment_scan_job"), ("NEWS_FEED", "news_feed_job"), ("GFETCHER", "gfetcher_job"),
                                         ("FINVIZ_NEWS", "finviz_news_job"), ("CB_NLP_ALERT", "cb_nlp_alert_job")])
def test_post_settings_rejects_a_window_that_ends_before_it_starts(client, step_up_headers, scratch_config, key, job_id):
    payload = {"SCHEDULING": {key: {"ENABLED": True, "START_TIME": "18:00", "END_TIME": "08:00"}}}
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, payload, _order_message(job_id, "18:00", "08:00"))


@pytest.mark.api
@pytest.mark.parametrize("key", ["SENTIMENT_ENGINE", "NEWS_FEED"])
@pytest.mark.parametrize("window, field", [
    ({"START_TIME": "8:00"}, "START_TIME"), ({"END_TIME": "24:00"}, "END_TIME"), ({"INTERVAL_HOURS": 0}, "INTERVAL_HOURS"), ({"INTERVAL_HOURS": 25}, "INTERVAL_HOURS"),
])
def test_post_settings_rejects_a_bad_hourly_window(client, step_up_headers, scratch_config, key, window, field):
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: window}})
    assert resp.status_code == 422, resp.text
    assert field in str([(error["loc"], error["msg"]) for error in resp.json()["detail"]])


@pytest.mark.api
@pytest.mark.parametrize("key, window, field", [
    *[(key, window, field) for key in ("GFETCHER", "FINVIZ_NEWS", "CB_NLP_ALERT") for window, field in
      (({"START_TIME": "8:00"}, "START_TIME"), ({"END_TIME": "8:00"}, "END_TIME"))],
    ("GFETCHER", {"INTERVAL_MINUTES": 45}, "INTERVAL_MINUTES"), ("FINVIZ_NEWS", {"INTERVAL_HOURS": 5}, "INTERVAL_HOURS"),
    ("CB_NLP_ALERT", {"INTERVAL_MINUTES": 0}, "INTERVAL_MINUTES"), ("CB_NLP_ALERT", {"INTERVAL_MINUTES": 1441}, "INTERVAL_MINUTES"),
])
def test_post_settings_rejects_a_bad_minute_window(client, step_up_headers, scratch_config, key, window, field):
    import config as _config
    before = _config.load_config()["SCHEDULING"][key]
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: window}})
    assert resp.status_code == 422, resp.text
    assert field in str([(error["loc"], error["msg"]) for error in resp.json()["detail"]])
    assert _config.load_config()["SCHEDULING"][key] == before


@pytest.mark.api
@pytest.mark.parametrize("key", ["SENTIMENT_ENGINE", "NEWS_FEED"])
def test_post_settings_accepts_an_hourly_window_of_one_moment(client, step_up_headers, scratch_config, key):
    import config as _config
    block = {**_config.load_config()["SCHEDULING"][key], "ENABLED": True, "START_TIME": "09:30", "END_TIME": "09:30", "INTERVAL_HOURS": 24}
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: block}})
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["SCHEDULING"][key] == block


@pytest.mark.api
def test_post_settings_checks_a_posted_end_time_against_the_stored_start(client, step_up_headers, scratch_config):
    scratch_config.write({"NEWS_FEED": {"ENABLED": True, "START_TIME": "10:00", "END_TIME": "20:00"}})
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, {"SCHEDULING": {"NEWS_FEED": {"END_TIME": "09:00"}}},
                                  _order_message("news_feed_job", "10:00", "09:00"))


@pytest.mark.api
def test_post_settings_refuses_to_switch_on_a_job_over_a_bad_stored_window(client, step_up_headers, scratch_config):
    scratch_config.write({"AI_CONTAGION": {"ENABLED": False, "START_TIME": "21:00", "END_TIME": "09:00"}})
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, {"SCHEDULING": {"AI_CONTAGION": {"ENABLED": True}}},
                                  _order_message("ai_contagion_job", "21:00", "09:00"))


@pytest.mark.api
@pytest.mark.parametrize("key", ["SENTIMENT_ENGINE", "AI_CONTAGION", "TRAP_MONITORS", "NEWS_FEED", "GFETCHER", "FINVIZ_NEWS", "CB_NLP_ALERT"])
def test_post_settings_saves_a_bad_window_of_a_switched_off_job(client, step_up_headers, scratch_config, key):
    import config as _config
    resp = _save(client, step_up_headers, {"SCHEDULING": {key: {"ENABLED": False, "START_TIME": "18:00", "END_TIME": "08:00"}}})
    assert resp.status_code == 200, resp.text
    stored = _config.load_config()["SCHEDULING"][key]
    assert (stored["ENABLED"], stored["START_TIME"], stored["END_TIME"]) == (False, "18:00", "08:00")


@pytest.mark.api
def test_post_settings_ignores_a_bad_stored_window_in_a_block_that_was_not_posted(client, step_up_headers, scratch_config):
    import config as _config
    scratch_config.write({"AI_CONTAGION": {"ENABLED": True, "START_TIME": "21:00", "END_TIME": "09:00"}})
    resp = _save(client, step_up_headers, {"SCHEDULING": {"NEWS_FEED": {"END_TIME": "20:00"}}})
    assert resp.status_code == 200, resp.text
    assert _config.load_config()["SCHEDULING"]["NEWS_FEED"]["END_TIME"] == "20:00"


@pytest.mark.api
def test_post_settings_checks_the_intraday_scan_without_a_switch(client, step_up_headers, scratch_config):
    payload = {"SCHEDULING": {"INTRADAY_SCAN": {"END_TIME": "07:00"}}}
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, payload, _order_message("intraday_orchestrator_job", "08:16", "07:00"))


@pytest.mark.api
def test_post_settings_refuses_a_schedule_the_trigger_cannot_build(client, step_up_headers, scratch_config):
    from scheduling.scheduler_engine import job_label
    payload = {"SCHEDULING": {"AI_CONTAGION": {"ENABLED": True, "FREQUENCY": "someday"}}}
    message = f"{job_label('ai_contagion_job')}: no run can be planned from its frequency, start time, end time and interval."
    _assert_refused_and_unwritten(client, step_up_headers, scratch_config, payload, message)


@pytest.mark.api
def test_post_settings_does_not_purge_ghostfolio_files_when_the_save_is_refused(client, step_up_headers, scratch_config):
    payload = {"GHOSTFOLIO_ENABLED": False, "SCHEDULING": {"NEWS_FEED": {"ENABLED": True, "START_TIME": "18:00", "END_TIME": "08:00"}}}
    with patch("api.routes_system.purge_ghostfolio_files") as mock_purge:
        _assert_refused_and_unwritten(client, step_up_headers, scratch_config, payload, _order_message("news_feed_job", "18:00", "08:00"))
    mock_purge.assert_not_called()


@pytest.mark.api
def test_post_settings_stores_an_empty_time_as_the_default(client, step_up_headers, scratch_config):
    import config as _config
    scratch_config.write({"AI_CONTAGION": {"START_TIME": "10:00"}, "QUANT_ANALYSIS": {"TIME": "20:00"}})
    resp = _save(client, step_up_headers, {"SCHEDULING": {"AI_CONTAGION": {"START_TIME": ""}, "QUANT_ANALYSIS": {"TIME": ""}},
                                           "NOTIFICATIONS": {"MARKET_SENTIMENT": {"TIME": ""}}})
    assert resp.status_code == 200, resp.text
    stored, defaults = json.loads(scratch_config.path.read_text()), _config.DEFAULT_CONFIG
    for section, block, field in (("SCHEDULING", "AI_CONTAGION", "START_TIME"), ("SCHEDULING", "QUANT_ANALYSIS", "TIME"),
                                  ("NOTIFICATIONS", "MARKET_SENTIMENT", "TIME")):
        assert stored[section][block][field] == defaults[section][block][field], block


@pytest.mark.api
@pytest.mark.parametrize("bad", ["7am", "24:00"])
@pytest.mark.parametrize("section, key", [
    ("SCHEDULING", "QUANT_ANALYSIS"), ("NOTIFICATIONS", "MARKET_SENTIMENT"), ("SCHEDULING", "STABLE_SHORTLIST"),
    ("SCHEDULING", "PATTERN_DETECTION"), ("SCHEDULING", "RISK_ORCHESTRATOR"), ("SCHEDULING", "SEASONALITY"),
])
def test_post_settings_rejects_a_malformed_time(client, step_up_headers, scratch_config, section, key, bad):
    file_before = scratch_config.path.read_text()
    resp = _save(client, step_up_headers, {section: {key: {"TIME": bad}}})
    assert resp.status_code == 422, resp.text
    assert "TIME" in str([error["loc"] for error in resp.json()["detail"]])
    assert scratch_config.path.read_text() == file_before


def test_every_default_schedule_block_passes_the_settings_model():
    import config as _config
    from api.routes_system import SchedulingConfig
    blocks = _config.DEFAULT_CONFIG["SCHEDULING"]
    for key in SchedulingConfig.model_fields:
        if key in blocks:
            SchedulingConfig(**{key: blocks[key]})
