"""Seasonal Windows endpoints: radar, calendar and window detail reads, and the manual run trigger."""
from unittest.mock import patch

import pytest
from starlette.background import BackgroundTasks as _StarletteBackgroundTasks

pytestmark = pytest.mark.restore_tables("seasonal_window_stats", "seasonal_window_years", "seasonal_window_paths")


@pytest.mark.api
def test_radar_answers_cards_and_the_horizon(client):
    resp = client.get("/api/seasonality/radar")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert set(body["data"]) >= {"cards", "computed_at", "horizon_sessions"}
    assert isinstance(body["data"]["cards"], list)


@pytest.mark.api
def test_calendar_answers_windows_barometers_and_indices(client):
    resp = client.get("/api/seasonality/calendar", params={"index": "^GSPC"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["index"] == "^GSPC"
    assert any(w["window_id"] == "santa_claus_rally" for w in data["windows"])
    assert {b["window_id"] for b in data["barometers"]} == {"santa_claus_barometer", "first_five_days", "january_barometer"}
    assert any(i["index"] == "^FTMC" for i in data["indices"])


@pytest.mark.api
def test_calendar_defaults_to_the_sp500(client):
    assert client.get("/api/seasonality/calendar").json()["data"]["index"] == "^GSPC"


@pytest.mark.api
def test_window_detail_answers_the_card_with_years_and_cone(client):
    resp = client.get("/api/seasonality/window/santa_claus_rally", params={"index": "^GSPC"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["window_id"] == "santa_claus_rally" and data["name"] == "Santa Claus Rally"
    assert {"years", "cone", "current", "other_indices", "state", "stats", "drivers"} <= set(data)


@pytest.mark.api
@pytest.mark.parametrize("url,params", [
    ("/api/seasonality/window/no_such_window", {"index": "^GSPC"}),
    ("/api/seasonality/window/santa_claus_rally", {"index": "^ZZZ"}),
    ("/api/seasonality/window/isa_sipp_season", {"index": "^GSPC"}),
    ("/api/seasonality/calendar", {"index": "^ZZZ"}),
])
def test_an_unknown_window_or_index_answers_404(client, url, params):
    resp = client.get(url, params=params)
    assert resp.status_code == 404
    assert resp.json()["status"] == "error"


@pytest.mark.api
def test_window_detail_requires_an_index(client):
    assert client.get("/api/seasonality/window/santa_claus_rally").status_code == 422


@pytest.mark.api
def test_run_queues_the_job_through_the_manual_runner(client):
    with patch.object(_StarletteBackgroundTasks, "add_task", return_value=None) as add_task:
        resp = client.post("/api/seasonality/run")
    assert resp.status_code == 200 and resp.json()["status"] == "success"
    assert add_task.call_args.args[1] == "seasonality_job"


@pytest.mark.api
def test_run_answers_409_while_the_job_is_running(client):
    with patch("scheduling.scheduler_engine.is_job_running", return_value=True), \
         patch.object(_StarletteBackgroundTasks, "add_task") as add_task:
        resp = client.post("/api/seasonality/run")
    assert resp.status_code == 409 and resp.json()["status"] == "busy"
    add_task.assert_not_called()
