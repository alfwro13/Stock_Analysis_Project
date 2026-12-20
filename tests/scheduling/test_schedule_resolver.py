"""Tests for the Resolve Conflicts proposal: the greedy repair over the Workflow Monitor's own conflict check."""
import json
import re
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

from db.database import get_connection
from scheduling import scheduler_engine, scheduler_monitor
from scheduling.schedule_resolver import propose_schedule, resolve_schedule_conflicts
from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB, TIME_INPUT_IDS
from scheduling.scheduler_monitor import _derive_edges, detect_workflow_conflicts

pytestmark = pytest.mark.restore_tables("scheduler_run_log", "scheduler_run_history")

WEEKDAYS = [0, 1, 2, 3, 4]
LONDON = ZoneInfo("Europe/London")


def _at(hhmm, weekdays=WEEKDAYS):
    hour, minute = map(int, hhmm.split(":"))
    return {"weekdays": weekdays, "minute_of_day": hour * 60 + minute}


def _node(job_id, hhmm, minutes=None, produces=(), consumes=(), weekdays=WEEKDAYS):
    return {
        "id": job_id, "label": job_id, "category": "quant", "engine": "e",
        "produces": list(produces), "consumes": list(consumes), "enabled": True,
        "avg_duration_sec": None, "planned_duration_sec": None if minutes is None else minutes * 60,
        "schedule": _at(hhmm, weekdays), "status": "green", "status_reason": "ok",
    }


def _graph(*nodes):
    return {"nodes": list(nodes), "edges": _derive_edges(list(nodes))}


def _hhmm(proposal, job_id):
    minute = proposal["moves"][job_id][1]
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _evening_chain():
    """The prod evening chain: Quant at 21:20 feeds the Data Source Collector, X-ray and the Friday backfill; X-ray feeds the Risk Orchestrator and its Digest."""
    return _graph(
        _node("quant", "21:20", 95, produces=["bars", "signals"]),
        _node("collector", "23:45", 25, produces=["bars"], consumes=["signals"]),
        _node("xray", "23:50", 1, produces=["xray"], consumes=["bars"]),
        _node("risk", "23:10", 1, produces=["heat"], consumes=["xray", "signals"]),
        _node("digest", "23:20", 1, consumes=["heat"]),
        _node("backfill", "23:50", 7, consumes=["bars"], weekdays=[4]),
    )


def test_evening_chain_is_cleared_without_moving_pinned_quant():
    graph = _evening_chain()
    assert detect_workflow_conflicts(graph)
    proposal = propose_schedule(graph, {"collector", "xray", "risk", "digest", "backfill"})
    assert "quant" not in proposal["moves"]
    assert proposal["remaining"] == [] and proposal["introduced"] == []
    assert {c["type"] for c in proposal["resolved"]} == {"overlap_risk", "backwards_ordering"}


def test_proposed_times_pass_the_conflict_check():
    graph = _evening_chain()
    proposal = propose_schedule(graph, {"collector", "xray", "risk", "digest", "backfill"})
    for node in graph["nodes"]:
        if node["id"] in proposal["moves"]:
            node["schedule"]["minute_of_day"] = proposal["moves"][node["id"]][1]
    assert not [c for c in detect_workflow_conflicts(graph) if c["type"] in ("overlap_risk", "backwards_ordering")]


def test_original_graph_is_left_untouched():
    graph = _evening_chain()
    before = json.dumps(graph, sort_keys=True)
    propose_schedule(graph, {"collector", "xray", "risk", "digest", "backfill"})
    assert json.dumps(graph, sort_keys=True) == before


def test_consumer_moves_straight_after_the_producer_on_a_five_minute_step():
    graph = _graph(_node("p", "10:00", 33, produces=["a"]), _node("c", "10:10", consumes=["a"]))
    proposal = propose_schedule(graph, {"c"})
    assert _hhmm(proposal, "c") == "10:35"


def test_moving_a_job_later_pushes_the_consumer_it_would_overlap():
    graph = _graph(
        _node("p", "10:00", 30, produces=["a"]),
        _node("c", "10:10", 20, produces=["b"], consumes=["a"]),
        _node("d", "10:40", consumes=["b"]),
    )
    proposal = propose_schedule(graph, {"c", "d"})
    assert _hhmm(proposal, "c") == "10:35" and _hhmm(proposal, "d") == "11:00"


def test_never_moves_a_job_past_midnight():
    """Past midnight a weekday job would run on the next day's data, or the previous day's."""
    graph = _graph(_node("p", "23:40", 30, produces=["a"]), _node("c", "23:50", consumes=["a"]))
    proposal = propose_schedule(graph, {"c"})
    assert proposal["moves"] == {}
    assert [(c["job_id"], c["related"]) for c in proposal["remaining"]] == [("c", "p")]


def test_producer_moves_earlier_when_the_consumer_cannot_move():
    graph = _graph(_node("p", "23:40", 30, produces=["a"]), _node("c", "23:50", consumes=["a"]))
    proposal = propose_schedule(graph, {"p"})
    assert _hhmm(proposal, "p") == "23:15"
    assert proposal["remaining"] == []


def test_only_movable_jobs_are_moved():
    graph = _graph(_node("p", "10:00", 30, produces=["a"]), _node("c", "10:10", consumes=["a"]))
    proposal = propose_schedule(graph, set())
    assert proposal["moves"] == {} and len(proposal["remaining"]) == 1


def test_unknown_run_time_waits_the_unknown_gap():
    graph = _graph(_node("p", "10:00", None, produces=["a"]), _node("c", "10:10", consumes=["a"]))
    proposal = propose_schedule(graph, {"c"})
    assert _hhmm(proposal, "c") == "10:30"


def test_every_time_input_id_is_a_time_field_in_settings():
    root = Path(__file__).resolve().parents[2] / "templates"
    html = "\n".join(p.read_text() for p in root.rglob("*.html"))
    for config_key, input_id in TIME_INPUT_IDS.items():
        assert config_key in CONFIG_KEY_TO_JOB
        assert re.search(rf'<input type="time" id="{input_id}"', html), input_id


@pytest.fixture
def _live_evening(monkeypatch):
    monkeypatch.setattr(scheduler_monitor, "get_user_tz", lambda: LONDON)
    conn = get_connection()
    conn.execute("DELETE FROM scheduler_run_log")
    conn.execute("DELETE FROM scheduler_run_history")
    for job_id, seconds in (("quant_analysis_job", 5700), ("data_source_collector_job", 1500), ("xray_risk_cache_job", 30), ("risk_orchestrator_job", 30)):
        conn.execute(
            "INSERT INTO scheduler_run_log (job_id, last_run, last_started, last_duration_sec, avg_duration_sec, last_status) "
            "VALUES (?, '2026-12-18 23:00:00', '2026-12-18 22:00:00', ?, ?, 'success')", (job_id, seconds, seconds))
    conn.commit()
    conn.close()

    def job(job_id, hour, minute):
        return SimpleNamespace(id=job_id, next_run_time=None, trigger=CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone=LONDON))

    jobs = [job("quant_analysis_job", 21, 20), job("data_source_collector_job", 23, 45), job("xray_risk_cache_job", 23, 50), job("risk_orchestrator_job", 23, 10)]
    monkeypatch.setattr(scheduler_engine.scheduler, "get_jobs", lambda: list(jobs))


def test_live_proposal_names_settings_fields(_live_evening):
    result = resolve_schedule_conflicts()
    moved = {m["job_id"]: m for m in result["moves"]}
    assert "quant_analysis_job" not in moved
    assert moved and all(m["input_id"] == TIME_INPUT_IDS[m["config_key"]] for m in moved.values())
    assert all(re.fullmatch(r"\d\d:\d\d", m["from"]) and re.fullmatch(r"\d\d:\d\d", m["to"]) for m in moved.values())
    assert not [c for c in result["remaining"] if c["type"] == "backwards_ordering" and c["job_id"] == "risk_orchestrator_job"]


def test_resolve_route_returns_the_proposal(client, _live_evening):
    resp = client.get("/api/workflow-monitor/resolve")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success" and {"moves", "resolved", "remaining", "introduced"} <= body.keys()


@pytest.mark.parametrize("overrides", ['{"xray_risk_cache_job": "24:00"}', '["x"]', "not json", '{"xray_risk_cache_job": 5}'])
def test_timeline_route_rejects_malformed_overrides(client, overrides):
    resp = client.get("/api/workflow-monitor/timeline", params={"overrides": overrides})
    assert resp.status_code == 422


def test_timeline_route_accepts_overrides(client, _live_evening):
    resp = client.get("/api/workflow-monitor/timeline", params={"overrides": '{"xray_risk_cache_job": "23:00"}'})
    assert resp.status_code == 200
    blocks = [b for b in resp.json()["blocks"] if b["job_id"] == "xray_risk_cache_job"]
    assert blocks and {b["start"][11:16] for b in blocks} == {"23:00"}
