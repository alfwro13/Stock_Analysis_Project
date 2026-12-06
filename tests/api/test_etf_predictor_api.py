"""Tests for ETF predictor API endpoints."""
from unittest.mock import patch

import pytest

pytestmark = [pytest.mark.restore_tables("etf_predictor_configs", "etf_predictor_predictions", "market_pulse_cache", "scheduler_run_history", "scheduler_run_log", "system_notifications", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]


def _json(resp) -> dict:
    try:
        return resp.json()
    except Exception as exc:
        raise AssertionError(
            f"Response is not valid JSON.\nStatus: {resp.status_code}\nBody: {resp.text[:500]}"
        ) from exc


@pytest.fixture(autouse=True)
def _no_yahoo_price_probe():
    with patch("ml.etf_predictor_engine.find_tickers_without_data", return_value=[]):
        yield


_SAMPLE_BODY = {
    "name": "API Test Predictor",
    "etf_ticker": "TST.L",
    "constituents": [
        {"ticker": "AAPL", "weight": 50.0},
        {"ticker": "MSFT", "weight": 30.0},
        {"ticker": "NVDA", "weight": 20.0},
    ],
    "enabled": True,
    "auto_schedule": False,
    "pre_run_time": "13:30",
    "post_run_time": "22:00",
}


@pytest.mark.api
def test_list_etf_predictors_returns_200(client):
    resp = client.get("/api/etf-predictors")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert "configs" in data
    assert isinstance(data["configs"], list)


@pytest.mark.api
def test_create_etf_predictor(client):
    resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert "id" in data


@pytest.mark.api
def test_create_etf_predictor_normalises_weights(client):
    """Weights should be normalised to sum = 1.0 regardless of input values."""
    resp = client.post("/api/etf-predictors", json={
        **_SAMPLE_BODY,
        "name": "Normalise Test",
        "constituents": [
            {"ticker": "AAA", "weight": 200.0},
            {"ticker": "BBB", "weight": 100.0},
            {"ticker": "CCC", "weight": 100.0},
        ],
    })
    assert resp.status_code == 200
    config_id = _json(resp)["id"]

    from db import database as _db
    cfg = _db.get_etf_predictor_config(config_id)
    total = sum(h["weight"] for h in cfg["constituents"])
    assert abs(total - 1.0) < 1e-6, f"Weights did not normalise to 1.0: total={total}"
    _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_create_rejects_empty_constituents(client):
    resp = client.post("/api/etf-predictors", json={**_SAMPLE_BODY, "constituents": []})
    assert resp.status_code == 422


@pytest.mark.api
def test_create_rejects_zero_weight_constituents(client):
    resp = client.post("/api/etf-predictors", json={
        **_SAMPLE_BODY,
        "constituents": [{"ticker": "AAPL", "weight": 0.0}],
    })
    assert resp.status_code == 422


@pytest.mark.api
def test_update_etf_predictor(client):
    create_resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    config_id = _json(create_resp)["id"]

    updated = {**_SAMPLE_BODY, "name": "Updated Name"}
    resp = client.put(f"/api/etf-predictors/{config_id}", json=updated)
    assert resp.status_code == 200
    assert _json(resp).get("status") == "success"

    from db import database as _db
    cfg = _db.get_etf_predictor_config(config_id)
    assert cfg["name"] == "Updated Name"
    _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_update_nonexistent_returns_404(client):
    resp = client.put("/api/etf-predictors/999999", json=_SAMPLE_BODY)
    assert resp.status_code == 404


@pytest.mark.api
def test_delete_etf_predictor(client):
    create_resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    config_id = _json(create_resp)["id"]

    resp = client.delete(f"/api/etf-predictors/{config_id}")
    assert resp.status_code == 200
    assert _json(resp).get("status") == "success"

    from db import database as _db
    assert _db.get_etf_predictor_config(config_id) is None


@pytest.mark.api
def test_delete_nonexistent_returns_404(client):
    resp = client.delete("/api/etf-predictors/999998")
    assert resp.status_code == 404


@pytest.mark.api
def test_run_now_returns_success(client):
    create_resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    config_id = _json(create_resp)["id"]

    resp = client.post(f"/api/etf-predictors/{config_id}/run")
    assert resp.status_code == 200
    assert _json(resp).get("status") == "success"

    from db import database as _db
    _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_run_nonexistent_returns_404(client):
    resp = client.post("/api/etf-predictors/999997/run")
    assert resp.status_code == 404


@pytest.mark.api
def test_predictions_returns_accuracy_shape(client):
    create_resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    config_id = _json(create_resp)["id"]

    resp = client.get(f"/api/etf-predictors/{config_id}/predictions")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert "next_open" in data
    assert "us_open_impact" in data

    from db import database as _db
    _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_predictions_nonexistent_returns_404(client):
    resp = client.get("/api/etf-predictors/999996/predictions")
    assert resp.status_code == 404


@pytest.mark.api
def test_validate_returns_success_shape(client):
    """Validate endpoint returns etf + constituents + total_weight keys."""
    resp = client.post("/api/etf-predictors/validate", json={
        "etf_ticker": "VUSA.L",
        "constituents": [
            {"ticker": "AAPL", "weight": 60.0},
            {"ticker": "MSFT", "weight": 40.0},
        ],
    })
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert "etf" in data and "ticker" in data["etf"] and "valid" in data["etf"]
    assert "constituents" in data and isinstance(data["constituents"], list)
    assert len(data["constituents"]) == 2
    assert "total_weight" in data
    assert abs(data["total_weight"] - 100.0) < 0.01
    assert "weight_ok" in data


@pytest.mark.api
def test_validate_weight_ok_flag(client):
    """weight_ok is True when total is near 100, False otherwise."""
    resp_ok = client.post("/api/etf-predictors/validate", json={
        "etf_ticker": "TST.L",
        "constituents": [{"ticker": "AAPL", "weight": 100.0}],
    })
    assert _json(resp_ok)["weight_ok"] is True

    resp_bad = client.post("/api/etf-predictors/validate", json={
        "etf_ticker": "TST.L",
        "constituents": [{"ticker": "AAPL", "weight": 50.0}],
    })
    assert _json(resp_bad)["weight_ok"] is False


@pytest.mark.api
def test_validate_rejects_more_constituents_than_the_cap_before_any_lookup(client):
    from constants import ETF_CONSTITUENTS_MAX
    with patch("api.routes_analysis.yahoo_engine.get_ticker_info") as mock_info:
        resp = client.post("/api/etf-predictors/validate", json={
            "etf_ticker": "TST.L",
            "constituents": [{"ticker": f"T{i}", "weight": 1.0} for i in range(ETF_CONSTITUENTS_MAX + 1)],
        })
    assert resp.status_code == 422
    mock_info.assert_not_called()


@pytest.mark.api
def test_validate_rejects_a_non_finite_weight(client):
    resp = client.post(
        "/api/etf-predictors/validate",
        content='{"etf_ticker": "TST.L", "constituents": [{"ticker": "AAPL", "weight": Infinity}]}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422


@pytest.mark.api
def test_create_etf_predictor_rejects_an_unsafe_etf_or_constituent_ticker(client):
    resp = client.post("/api/etf-predictors", json={
        **_SAMPLE_BODY, "name": "Bad Constituent", "etf_ticker": "../X",
        "constituents": [{"ticker": "AAPL", "weight": 50.0}, {"ticker": "/X/Y", "weight": 50.0}],
    })
    assert resp.status_code == 422
    assert "ticker" in _json(resp)["message"]

    from db import database as _db
    assert "Bad Constituent" not in {c["name"] for c in _db.get_etf_predictor_configs()}


@pytest.mark.api
def test_update_etf_predictor_rejects_an_unsafe_ticker_and_keeps_the_config(client):
    from db import database as _db
    config_id = _db.create_etf_predictor_config(
        name="Guard Update Test", etf_ticker="TST.L", constituents=[{"ticker": "AAPL", "weight": 1.0}],
    )
    try:
        resp = client.put(f"/api/etf-predictors/{config_id}", json={**_SAMPLE_BODY, "name": "Guard Update Test", "etf_ticker": "../X"})
        assert resp.status_code == 422
        resp = client.put(f"/api/etf-predictors/{config_id}", json={
            **_SAMPLE_BODY, "name": "Guard Update Test", "constituents": [{"ticker": "../Y", "weight": 1.0}],
        })
        assert resp.status_code == 422
        assert _db.get_etf_predictor_config(config_id)["etf_ticker"] == "TST.L"
    finally:
        _db.soft_delete_etf_predictor_config(config_id)


def _create_config() -> int:
    from db import database as _db
    return _db.create_etf_predictor_config(
        _SAMPLE_BODY["name"], _SAMPLE_BODY["etf_ticker"], _SAMPLE_BODY["constituents"],
    )


@pytest.mark.api
@pytest.mark.parametrize("suffix,job_suffix,phase", [("run", "pre", "pre-open"), ("fill-actuals", "post", "post-close")])
def test_etf_trigger_answers_409_busy_while_its_scheduled_job_runs(client, suffix, job_suffix, phase):
    from starlette.background import BackgroundTasks
    from db import database as _db
    config_id = _create_config()
    checked = []

    def _running(job_id):
        checked.append(job_id)
        return True

    try:
        with patch("scheduling.scheduler_engine.is_job_running", side_effect=_running), \
             patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post(f"/api/etf-predictors/{config_id}/{suffix}")
        assert resp.status_code == 409
        data = _json(resp)
        assert data["status"] == "busy"
        assert f"ETF Price Predictor #{config_id} ({phase}) is already running" in data["message"]
        assert checked == [f"etf_predictor_{config_id}_{job_suffix}_job"]
        add_task.assert_not_called()
    finally:
        _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_etf_run_and_fill_actuals_queue_the_tracked_manual_job(client):
    from starlette.background import BackgroundTasks
    from db import database as _db
    from scheduling import scheduler_engine
    config_id = _create_config()
    try:
        with patch.object(BackgroundTasks, "add_task") as add_task:
            assert client.post(f"/api/etf-predictors/{config_id}/run").status_code == 200
            assert client.post(f"/api/etf-predictors/{config_id}/fill-actuals").status_code == 200
        run_call, fill_call = add_task.call_args_list
        assert run_call.args == (
            scheduler_engine.run_manual_job, f"etf_predictor_{config_id}_pre_job",
            scheduler_engine.run_etf_predictor_job, config_id, False,
        )
        assert fill_call.args == (
            scheduler_engine.run_manual_job, f"etf_predictor_{config_id}_post_job",
            scheduler_engine.run_etf_predictor_fill_actuals_job, config_id,
        )
    finally:
        _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.api
def test_validate_marks_a_ticker_without_price_data_invalid_even_when_info_answers_a_stub(client):
    """Yahoo's .info answers a one-key dict for a symbol it does not list (SES.PA), which is truthy."""
    with patch("ml.etf_predictor_engine.find_tickers_without_data", return_value=["SES.PA"]), \
         patch("api.routes_analysis.yahoo_engine.get_ticker_info", return_value={"quoteType": None}):
        resp = client.post("/api/etf-predictors/validate", json={
            "etf_ticker": "TST.L",
            "constituents": [{"ticker": "SES.PA", "weight": 60.0}, {"ticker": "AAPL", "weight": 40.0}],
        })
    data = _json(resp)
    assert data["etf"]["valid"] is True
    assert {c["ticker"]: c["valid"] for c in data["constituents"]} == {"SES.PA": False, "AAPL": True}


@pytest.mark.api
def test_validate_falls_back_to_info_when_the_price_probe_is_inconclusive(client):
    with patch("ml.etf_predictor_engine.find_tickers_without_data", return_value=None), \
         patch("api.routes_analysis.yahoo_engine.get_ticker_info", return_value={"longName": "X"}):
        resp = client.post("/api/etf-predictors/validate", json={
            "etf_ticker": "TST.L", "constituents": [{"ticker": "AAPL", "weight": 100.0}],
        })
    assert _json(resp)["constituents"][0]["valid"] is True


@pytest.mark.api
def test_create_warns_about_a_ticker_without_price_data_but_still_saves(client):
    with patch("ml.etf_predictor_engine.find_tickers_without_data", return_value=["MSFT"]) as mock_probe:
        resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    data = _json(resp)
    assert data["status"] == "success"
    assert len(data["warnings"]) == 1 and "MSFT" in data["warnings"][0]
    assert mock_probe.call_args.args[0] == ["TST.L", "AAPL", "MSFT", "NVDA"]

    from db import database as _db
    assert _db.get_etf_predictor_config(data["id"]) is not None
    _db.soft_delete_etf_predictor_config(data["id"])


@pytest.mark.api
def test_create_has_no_warnings_when_every_ticker_has_data(client):
    resp = client.post("/api/etf-predictors", json=_SAMPLE_BODY)
    data = _json(resp)
    assert data["warnings"] == []

    from db import database as _db
    _db.soft_delete_etf_predictor_config(data["id"])


@pytest.mark.api
def test_update_warns_about_a_ticker_without_price_data(client):
    config_id = _json(client.post("/api/etf-predictors", json=_SAMPLE_BODY))["id"]
    with patch("ml.etf_predictor_engine.find_tickers_without_data", return_value=["AAPL"]):
        resp = client.put(f"/api/etf-predictors/{config_id}", json=_SAMPLE_BODY)
    data = _json(resp)
    assert data["status"] == "success"
    assert len(data["warnings"]) == 1 and "AAPL" in data["warnings"][0]

    from db import database as _db
    _db.soft_delete_etf_predictor_config(config_id)
