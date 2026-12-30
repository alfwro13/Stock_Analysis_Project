import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock

from accounts.account_reminders_engine import reminder_job_display_name
from db.account_store import get_account
from scheduling.scheduler_manifest import JOB_GRAPH, TIME_INPUT_IDS, _DYNAMIC_ETF_RE, _DYNAMIC_ACCOUNT_SCRAPER_RE, _DYNAMIC_ACCOUNT_TOPUP_RE, _DYNAMIC_ACCOUNT_REMINDER_RE, _resolve_manifest, job_label, chained_parent
from scheduling.window_trigger import WindowTrigger
from constants import SCHEDULER_RUN_HISTORY_LIMIT
from time_engine import get_user_tz, now_local, parse_stored_utc

_ACCOUNT_TYPE_ARTIFACT = {"Pension": "pension_account_data", "House": "house_account_data"}

_OVERLAP_BUFFER_MIN = 2
_UNKNOWN_GAP_MIN = 30
_WEEK_MIN = 7 * 24 * 60
_BACKWARDS_FOLLOW_MIN = 240
_WEEKLY_FOLLOW_MIN = 24 * 60
_WEEKLY_STALE_MIN = 5 * 24 * 60
_TIMELINE_LOOKBACK = timedelta(days=8)
_TIMELINE_FUTURE = timedelta(days=7)
_TIMELINE_MAX_DAYS = 14
_TIMELINE_MAX_FIRES = 20000
_BAND_MERGE_GAP = timedelta(hours=2)
_RECENT_MAX_RUNS = 5
_MIN_BLOCK_SEC = 60
_LOCAL_STAMP = "%Y-%m-%d %H:%M:%S"
_FIRE_CACHE_MAX = 1024
_fire_cache: dict[tuple, list[datetime]] = {}
_fire_cache_lock = Lock()
_WEEKDAY_TO_INT = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _fire_times(schedule: dict | None) -> list[int]:
    """Minute-of-week slots a cron job fires at; empty for interval/non-cron triggers and crons firing more than once a day."""
    if not schedule or schedule["minute_of_day"] is None:
        return []
    return [wd * 1440 + schedule["minute_of_day"] for wd in schedule["weekdays"]]


def _wd_to_int(token: str) -> int | None:
    token = token.strip().lower()
    if token in _WEEKDAY_TO_INT:
        return _WEEKDAY_TO_INT[token]
    if token.isdigit():
        return int(token) % 7
    return None


def _weekdays_from_expr(expr: str) -> set[int]:
    expr = expr.strip().lower()
    if expr in ("*", "?", ""):
        return set(range(7))
    days: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if "-" in part:
            a, _, b = part.partition("-")
            ai, bi = _wd_to_int(a), _wd_to_int(b)
            if ai is not None and bi is not None:
                days.update(range(ai, bi + 1) if ai <= bi else list(range(ai, 7)) + list(range(0, bi + 1)))
        else:
            wi = _wd_to_int(part)
            if wi is not None:
                days.add(wi)
    return days or set(range(7))


def _schedule_slot(trigger) -> tuple[set[int], int] | None:
    try:
        fields = {f.name: str(f) for f in trigger.fields}
    except AttributeError:
        return None
    day_expr = fields.get("day", "*").strip()
    if day_expr not in ("*", "?", ""):
        return None
    hour, minute = fields.get("hour", "0").strip(), fields.get("minute", "0").strip()
    minute_of_day = int(hour) * 60 + int(minute) if hour.isdigit() and minute.isdigit() else None
    return _weekdays_from_expr(fields.get("day_of_week", "*")), minute_of_day


def _period_days(weekdays: set[int] | None) -> int:
    return 1 if (weekdays is None or len(weekdays) >= 5) else 7


def _job_status(node: dict) -> tuple[str, str]:
    if not node["enabled"]:
        return "disabled", "disabled"
    if node.get("last_status") == "error":
        return "red", "error"
    last_run = parse_stored_utc(node.get("last_run"))
    if last_run is None:
        return "amber", "never_run"
    if node.get("chained_from"):
        return _chained_job_status(node, last_run)
    if not node.get("schedule"):
        return "green", "ok"
    weekdays = set(node["schedule"]["weekdays"])
    period = _period_days(weekdays)
    age_days = (datetime.now(timezone.utc) - last_run).total_seconds() / 86400.0
    if age_days > period * 2 + 2:
        return "red", "overdue"
    if age_days > period + 1:
        return "amber", "stale"
    return "green", "ok"


_CHAINED_GRACE_MIN_SEC = 3600


def _chained_job_status(node: dict, last_run: datetime) -> tuple[str, str]:
    """A chained job has no schedule; it is overdue when its parent succeeded after its last run and the grace for its own runtime has passed."""
    parent_success = parse_stored_utc(node.get("chained_from_last_success"))
    if parent_success is None or parent_success <= last_run:
        return "green", "ok"
    grace = max(_CHAINED_GRACE_MIN_SEC, 2 * (node.get("avg_duration_sec") or 0))
    if (datetime.now(timezone.utc) - parent_success).total_seconds() > grace:
        return "red", "overdue"
    return "green", "ok"


def _load_config() -> dict:
    from config import load_config
    return load_config()


def _chained_job_enabled(job_id: str) -> bool:
    """A chained job has no trigger; its Settings switch (the config key mapped to it) decides whether the parent job starts it, and one without a switch always runs."""
    from config import load_config
    from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB
    scheduling = load_config().get("SCHEDULING", {})
    switches = [key for key, mapped in CONFIG_KEY_TO_JOB.items() if mapped == job_id]
    return not switches or any(bool(scheduling.get(key, {}).get("ENABLED")) for key in switches)


def _build_node(job_id: str, meta: dict, job, run_row: dict, parent_run: dict | None = None, config: dict | None = None) -> dict:
    if meta.get("category") == "external":
        return {
            "id": job_id,
            "label": meta["label"],
            "category": "external",
            "engine": meta["engine"],
            "produces": list(meta.get("produces", [])),
            "consumes": list(meta.get("consumes", [])),
            "enabled": True,
            "last_run": None,
            "last_status": None,
            "avg_duration_sec": None,
            "next_run": None,
            "schedule": None,
            "status": "external",
            "status_reason": "External data source — not a scheduled job",
            "settings_anchor": meta.get("settings_anchor"),
        }
    if meta.get("non_job"):
        return {
            "id": job_id,
            "label": meta["label"],
            "category": "manual",
            "engine": meta["engine"],
            "produces": list(meta.get("produces", [])),
            "consumes": list(meta.get("consumes", [])),
            "enabled": True,
            "last_run": None,
            "last_status": None,
            "avg_duration_sec": None,
            "next_run": None,
            "schedule": None,
            "status": "manual",
            "status_reason": "Manual data entry — not a scheduled job",
            "settings_anchor": meta.get("settings_anchor"),
        }
    chained_from = chained_parent(job_id, config if config is not None else _load_config())
    enabled = _chained_job_enabled(job_id) if chained_from else job is not None
    schedule = None
    if enabled and job is not None:
        slot = _schedule_slot(job.trigger)
        if slot is not None:
            weekdays, minute_of_day = slot
            schedule = {"weekdays": sorted(weekdays), "minute_of_day": minute_of_day}
    label = meta["label"]
    consumes = list(meta.get("consumes", []))
    if _DYNAMIC_ETF_RE.match(job_id):
        label = job_label(job_id)
    elif _DYNAMIC_ACCOUNT_SCRAPER_RE.match(job_id):
        account_id = int(job_id.split("_")[2])
        acc = get_account(account_id)
        label = f"Account Price Scraper — {acc['name'] if acc else account_id}"
        artifact = _ACCOUNT_TYPE_ARTIFACT.get(acc["account_type"] if acc else None)
        if artifact:
            consumes = [artifact]
    elif _DYNAMIC_ACCOUNT_TOPUP_RE.match(job_id):
        account_id = int(job_id.split("_")[2])
        acc = get_account(account_id)
        label = f"Account Auto Top-up — {acc['name'] if acc else account_id}"
    elif _DYNAMIC_ACCOUNT_REMINDER_RE.match(job_id):
        label = reminder_job_display_name(int(job_id.split("_")[2]), meta["label"])
    runs = run_row or {}
    next_run = None
    next_run_time = getattr(job, "next_run_time", None) if enabled else None
    if next_run_time is not None:
        next_run = next_run_time.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    node = {
        "id": job_id,
        "label": label,
        "category": meta["category"],
        "engine": meta["engine"],
        "produces": list(meta.get("produces", [])),
        "consumes": consumes,
        "enabled": enabled,
        "last_run": runs.get("last_run"),
        "last_status": runs.get("last_status"),
        "avg_duration_sec": runs.get("avg_duration_sec"),
        "planned_duration_sec": runs.get("planned_duration_sec", runs.get("avg_duration_sec")),
        "next_run": next_run,
        "schedule": schedule,
        "settings_anchor": meta.get("settings_anchor"),
        **({
            "chained_from": chained_from,
            "chained_from_label": job_label(chained_from),
            "chained_from_last_success": (parent_run or {}).get("last_run") if (parent_run or {}).get("last_status") == "success" else None,
        } if chained_from else {}),
    }
    node["status"], node["status_reason"] = _job_status(node)
    return node


def latest_success_durations(history: list[dict]) -> dict[str, float]:
    """Newest successful run time per job; history comes newest first per job."""
    latest: dict[str, float] = {}
    for row in history:
        if row["status"] == "success" and row["job_id"] not in latest:
            latest[row["job_id"]] = row["duration_sec"]
    return latest


def build_workflow_graph(history: list[dict] | None = None) -> dict:
    """Each node's planned_duration_sec is its newest successful run, else its mean: after a change in run time the mean of the last 20 runs takes weeks to catch up."""
    from scheduling.scheduler_engine import scheduler, get_all_job_last_runs, get_all_job_run_history
    runs = get_all_job_last_runs()
    for job_id, duration in latest_success_durations(get_all_job_run_history() if history is None else history).items():
        runs.setdefault(job_id, {})["planned_duration_sec"] = duration
    live = {j.id: j for j in scheduler.get_jobs()}
    config = _load_config()
    nodes, seen = [], set()
    for job_id, meta in JOB_GRAPH.items():
        if meta.get("dynamic"):
            continue
        parent_id = chained_parent(job_id, config)
        parent_run = runs.get(parent_id) if parent_id else None
        nodes.append(_build_node(job_id, meta, live.get(job_id), runs.get(job_id, {}), parent_run, config))
        seen.add(job_id)
    for job_id, job in live.items():
        if job_id in seen:
            continue
        meta = _resolve_manifest(job_id)
        if meta is not None:
            nodes.append(_build_node(job_id, meta, job, runs.get(job_id, {}), None, config))
    edges = _derive_edges(nodes)
    return {"nodes": nodes, "edges": edges}


def _derive_edges(nodes: list[dict]) -> list[dict]:
    producers = defaultdict(list)
    for n in nodes:
        for artifact in n["produces"]:
            producers[artifact].append(n["id"])
    edges, seen = [], set()
    for n in nodes:
        for artifact in n["consumes"]:
            for producer_id in producers.get(artifact, []):
                if producer_id == n["id"]:
                    continue
                key = (producer_id, n["id"], artifact)
                if key in seen:
                    continue
                seen.add(key)
                edges.append({"from": producer_id, "to": n["id"], "via": artifact})
    return edges


def classify_dependency_gap(back_gap_min: float, fwd_gap_min: float, duration_sec: float | None) -> tuple[str, bool]:
    """Shared by the Workflow Monitor conflict check, the Job Scheduling Timeline and the conflict resolver so all judge a producer→consumer gap identically; *duration_sec* is the producer's planned run time."""
    if duration_sec is None:
        overlap = "unknown" if back_gap_min < _UNKNOWN_GAP_MIN else "ok"
    elif back_gap_min < duration_sec / 60.0:
        overlap = "violation"
    elif back_gap_min < duration_sec / 60.0 + _OVERLAP_BUFFER_MIN:
        overlap = "tight"
    else:
        overlap = "ok"
    # Overnight-to-morning daily chains are intended, so a daily producer counts only when it follows closely; output almost a week old is never intended when the next run is under a day away (older than a week means a less frequent producer, such as a monthly one).
    backwards = (fwd_gap_min <= _BACKWARDS_FOLLOW_MIN and back_gap_min > _BACKWARDS_FOLLOW_MIN) or (
        fwd_gap_min <= _WEEKLY_FOLLOW_MIN and _WEEKLY_STALE_MIN < back_gap_min <= _WEEK_MIN)
    return overlap, backwards


def weekly_gaps(producer_schedule: dict, consumer_schedule: dict) -> tuple[int, int]:
    """(back, forward) minutes from the consumer's nearest earlier and later producer fire across the week."""
    p_fires, c_fires = _fire_times(producer_schedule), _fire_times(consumer_schedule)
    back = min((cf - pf) % _WEEK_MIN for cf in c_fires for pf in p_fires)
    fwd = min((pf - cf) % _WEEK_MIN for cf in c_fires for pf in p_fires)
    return back, fwd


def backwards_exempt_edges(graph: dict) -> set[tuple[str, str, str]]:
    """Edges whose consumer cannot be ordered after the producer by a time change, or does not need to be.

    A consumer that fires on more weekdays than its producer picks the output up on its next run; an edge that closes a data cycle is a one-cycle lag by design; and an artifact another enabled producer wrote within the same window before the consumer is not stale.
    """
    nodes = {n["id"]: n for n in graph["nodes"]}
    timed = {job_id for job_id, n in nodes.items() if n["enabled"] and _fire_times(n.get("schedule"))}

    def less_frequent(producer: dict, consumer: dict) -> bool:
        return len(consumer["schedule"]["weekdays"]) > len(producer["schedule"]["weekdays"])

    successors: dict[str, set[str]] = defaultdict(set)
    for edge in graph["edges"]:
        if edge["from"] in timed and edge["to"] in timed and not less_frequent(nodes[edge["from"]], nodes[edge["to"]]):
            successors[edge["from"]].add(edge["to"])

    def reaches(start: str, target: str) -> bool:
        seen, stack = {start}, [start]
        while stack:
            for nxt in successors[stack.pop()]:
                if nxt == target:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    def delivers_fresh(producer: dict, consumer: dict) -> bool:
        return weekly_gaps(producer["schedule"], consumer["schedule"])[0] <= _BACKWARDS_FOLLOW_MIN

    exempt = set()
    for edge in graph["edges"]:
        producer, consumer = nodes.get(edge["from"]), nodes.get(edge["to"])
        if not producer or not consumer or not _fire_times(producer.get("schedule")) or not _fire_times(consumer.get("schedule")):
            continue
        key = (edge["from"], edge["to"], edge["via"])
        if less_frequent(producer, consumer) or reaches(edge["to"], edge["from"]):
            exempt.add(key)
            continue
        others = (nodes[e["from"]] for e in graph["edges"] if e["to"] == edge["to"] and e["via"] == edge["via"] and e["from"] != edge["from"])
        if any(o["enabled"] and _fire_times(o.get("schedule")) and delivers_fresh(o, consumer) for o in others):
            exempt.add(key)
    return exempt


def detect_workflow_conflicts(graph: dict) -> list[dict]:
    nodes = {n["id"]: n for n in graph["nodes"]}
    enabled_producers: dict[str, list[str]] = defaultdict(list)
    for n in graph["nodes"]:
        if n["enabled"]:
            for artifact in n["produces"]:
                enabled_producers[artifact].append(n["id"])
    conflicts = []
    exempt = backwards_exempt_edges(graph)
    timed_vias: dict[tuple[str, str], list[str]] = defaultdict(list)
    for edge in graph["edges"]:
        producer, consumer = nodes.get(edge["from"]), nodes.get(edge["to"])
        if not producer or not consumer:
            continue
        if not consumer["enabled"]:
            continue
        if not producer["enabled"]:
            if enabled_producers.get(edge["via"]):
                continue
            conflicts.append({
                "type": "disabled_upstream", "severity": "warning",
                "job_id": consumer["id"], "related": producer["id"],
                "message": f"{consumer['label']} depends on {producer['label']} (via {edge['via']}), which is disabled — its inputs may be stale or missing.",
            })
            continue
        if _fire_times(producer.get("schedule")) and _fire_times(consumer.get("schedule")):
            timed_vias[(edge["from"], edge["to"])].append(edge["via"])
    for (producer_id, consumer_id), vias in timed_vias.items():
        producer, consumer = nodes[producer_id], nodes[consumer_id]
        back_gap, fwd_gap = weekly_gaps(producer["schedule"], consumer["schedule"])
        planned = producer.get("planned_duration_sec")
        overlap, backwards = classify_dependency_gap(back_gap, fwd_gap, planned)
        stale_vias = [via for via in vias if (producer_id, consumer_id, via) not in exempt]
        source = ", ".join(sorted(vias))
        if overlap == "unknown":
            conflicts.append({
                "type": "overlap_risk", "severity": "info",
                "job_id": consumer_id, "related": producer_id,
                "message": f"{consumer['label']} starts {back_gap} min after {producer['label']} (its source of {source}); the producer has no recorded run time yet, so overlap cannot be ruled out.",
            })
        elif overlap in ("tight", "violation"):
            conflicts.append({
                "type": "overlap_risk", "severity": "warning",
                "job_id": consumer_id, "related": producer_id,
                "message": f"{consumer['label']} starts {back_gap} min after {producer['label']} (its source of {source}), but {producer['label']}'s latest run took ~{planned / 60.0:.0f} min — it may still be running, so {consumer['label']} could read incomplete data.",
            })
        if backwards and stale_vias:
            conflicts.append({
                "type": "backwards_ordering", "severity": "critical",
                "job_id": consumer_id, "related": producer_id,
                "message": f"{consumer['label']} runs {fwd_gap} min before {producer['label']}, the upstream producer of {', '.join(sorted(stale_vias))} — it cannot use the same cycle's output and falls back on data at least {back_gap // 60}h old.",
            })
    for node in graph["nodes"]:
        reason = node.get("status_reason")
        if reason == "error":
            conflicts.append({
                "type": "last_run_error", "severity": "critical",
                "job_id": node["id"], "related": None,
                "message": f"{node['label']} failed on its last run.",
            })
        elif reason == "overdue":
            if node.get("chained_from"):
                message = (f"{node['label']} is enabled but did not run after {node['chained_from_label']}'s last successful run "
                           f"({node['chained_from_last_success']}); its last run: {node['last_run']}.")
            else:
                message = f"{node['label']} is enabled but has not run recently (last run: {node.get('last_run') or 'never'})."
            conflicts.append({
                "type": "stale_never_run", "severity": "warning",
                "job_id": node["id"], "related": None,
                "message": message,
            })
        elif reason == "never_run":
            trigger = f"runs after {node['chained_from_label']}" if node.get("chained_from") else "scheduled"
            conflicts.append({
                "type": "stale_never_run", "severity": "info",
                "job_id": node["id"], "related": None,
                "message": f"{node['label']} is enabled and {trigger} but has never recorded a run.",
            })
    return conflicts


_DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
_DAY_ORDER = list(_DAY_NAMES)


def _describe_days(expr: str) -> tuple[str, int]:
    days = sorted(_weekdays_from_expr(expr))
    if len(days) == 7:
        return "every day", 7
    if days == [0, 1, 2, 3, 4]:
        return "weekdays (Mon–Fri)", 5
    if days == [5, 6]:
        return "weekends", 2
    names = [_DAY_NAMES[_DAY_ORDER[d]] for d in days]
    return (names[0] if len(names) == 1 else ", ".join(n[:3] for n in names)), len(days)


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def describe_frequency(trigger) -> str | None:
    """Plain-words schedule of a trigger, e.g. "Daily at 22:00" or "Every 2 min, 07:00–21:58, weekdays (Mon–Fri)"."""
    interval = getattr(trigger, "interval", None)
    if interval is not None:
        minutes = int(interval.total_seconds() // 60)
        if minutes and minutes % 1440 == 0:
            return f"Every {_plural(minutes // 1440, 'day')}"
        if minutes and minutes % 60 == 0:
            return f"Every {_plural(minutes // 60, 'hour')}"
        return f"Every {minutes} min"
    try:
        fields = {f.name: str(f) for f in trigger.fields}
    except AttributeError:
        return None
    hour, minute = fields.get("hour", "*"), fields.get("minute", "*")
    day = fields.get("day", "*")
    days_text, n_days = _describe_days(fields.get("day_of_week", "*"))
    if isinstance(trigger, WindowTrigger):
        return f"{trigger.times[0].upper()}{trigger.times[1:]}, {days_text}"
    hours = hour.split(",")
    if all(h.isdigit() for h in hours) and minute.isdigit():
        step_hours = 24 // len(hours)
        if len(hours) >= 6 and 24 % len(hours) == 0 and n_days == 7 and day in ("*", "?") and [int(h) for h in hours] == list(range(int(hours[0]), 24, step_hours)):
            return f"Every {'hour' if step_hours == 1 else _plural(step_hours, 'hour')} from {int(hours[0]):02d}:{int(minute):02d}"
        at = ", ".join(f"{int(h):02d}:{int(minute):02d}" for h in hours)
        if day not in ("*", "?"):
            return f"Monthly on day {day} at {at}"
        if n_days == 7:
            return f"Daily at {at}"
        if n_days == 1:
            return f"Weekly on {days_text} at {at}"
        return f"{days_text[0].upper()}{days_text[1:]} at {at}"
    step = minute.split("/")[1] if "/" in minute else None
    if step and step.isdigit():
        window = ""
        if "-" in hour:
            first, last = hour.split("-", 1)
            if first.isdigit() and last.isdigit():
                window = f", {int(first):02d}:00–{int(last):02d}:59"
        return f"Every {step} min{window}, {days_text}"
    return f"Several times a day ({hour} h, minute {minute}), {days_text}"


def timeline_window_start(day: date | None) -> datetime:
    """UTC instant of local midnight on *day*, defaulting to Monday of the current local week."""
    if day is None:
        today = now_local().date()
        day = today - timedelta(days=today.weekday())
    return datetime.combine(day, time(0), tzinfo=get_user_tz()).astimezone(timezone.utc)


def timeline_days(start_utc: datetime, days: int) -> int:
    """Stretch a window that contains now so planned runs reach at least a week past now, capped at the 14-day maximum."""
    now = datetime.now(timezone.utc)
    if not start_utc <= now < start_utc + timedelta(days=days):
        return days
    needed = (now + _TIMELINE_FUTURE - start_utc).total_seconds() / 86400.0
    return min(_TIMELINE_MAX_DAYS, max(days, math.ceil(needed)))


def _expand_fires(trigger, start: datetime, end: datetime) -> list[datetime]:
    """Cached per trigger and window: walking a 2-minute cron across a week costs far more than the rest of the timeline."""
    key = (repr(trigger), start, end)
    with _fire_cache_lock:
        cached = _fire_cache.get(key)
    if cached is not None:
        return list(cached)
    fires = _walk_fires(trigger, start, end)
    with _fire_cache_lock:
        if len(_fire_cache) >= _FIRE_CACHE_MAX:
            _fire_cache.clear()
        _fire_cache[key] = fires
    return list(fires)


def _walk_fires(trigger, start: datetime, end: datetime) -> list[datetime]:
    fires, prev, now = [], None, start
    while len(fires) < _TIMELINE_MAX_FIRES:
        nxt = trigger.get_next_fire_time(prev, now)
        if nxt is None or nxt >= end:
            break
        if nxt >= start:
            fires.append(nxt.astimezone(timezone.utc))
        prev, now = nxt, nxt + timedelta(microseconds=1)
    return fires


def _apply_override(fires: list[datetime], hhmm: str, tz) -> list[datetime]:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return sorted(f.astimezone(tz).replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(timezone.utc) for f in fires)


def _single_daily_time(trigger) -> bool:
    try:
        fields = {f.name: str(f) for f in trigger.fields}
    except AttributeError:
        return False
    return fields.get("day", "*") in ("*", "?") and fields.get("hour", "").isdigit() and fields.get("minute", "").isdigit()


# The Quantamental Analysis Engine has to start after the US close, which no data-flow rule knows.
RESCHEDULE_PINNED = frozenset({"quant_analysis_job"})


def reschedulable(job_id: str, config_key: str | None, trigger) -> bool:
    """A start time the conflict resolver may change: one daily time with a Settings field."""
    return config_key in TIME_INPUT_IDS and job_id not in RESCHEDULE_PINNED and _single_daily_time(trigger)


def _local(dt: datetime | None, tz) -> str | None:
    return None if dt is None else dt.astimezone(tz).strftime(_LOCAL_STAMP)


def _max_fires_per_day(fires: list[datetime], tz) -> int:
    per_day = defaultdict(int)
    for f in fires:
        per_day[f.astimezone(tz).date()] += 1
    return max(per_day.values(), default=0)


def _mark_overlaps(blocks: list[dict]) -> None:
    ordered = sorted(blocks, key=lambda b: b["_start"])
    for i, b in enumerate(ordered):
        for other in ordered[i + 1:]:
            if other["_start"] >= b["_end"]:
                break
            if other["job_id"] != b["job_id"]:
                b["overlap_with"].append(other["job_id"])
                other["overlap_with"].append(b["job_id"])


def _on_cycle(remaining: set[str], successors: dict[str, set[str]]) -> list[str]:
    on_cycle = []
    for start in remaining:
        stack, seen = [c for c in successors[start] if c in remaining], set()
        while stack:
            node = stack.pop()
            if node == start:
                on_cycle.append(start)
                break
            if node not in seen:
                seen.add(node)
                stack.extend(c for c in successors[node] if c in remaining)
    return on_cycle


def _data_flow_layout(job_ids: list[str], edge_gaps: dict[tuple[str, str], float], minute_of_day: dict[str, int]) -> tuple[dict[str, int], dict[str, str]]:
    """Row order and group per job: the job feeding the most others leads ("main") with everything downstream of it, then the rest of its linked group; other linked groups follow by time of day ("linked"); jobs with no links go last ("lone"). Within a group a job follows the last of its producers, a producer's consumers go by how soon they start after it, and a cycle is broken only at a job on it."""
    ids = set(job_ids)
    producers: dict[str, set[str]] = defaultdict(set)
    successors: dict[str, set[str]] = defaultdict(set)
    for producer, consumer in edge_gaps:
        if producer in ids and consumer in ids and producer != consumer:
            successors[producer].add(consumer)
            producers[consumer].add(producer)
    linked = {j for j in ids if producers[j] or successors[j]}
    placed: set[str] = set()
    order: list[str] = []
    group: dict[str, str] = {}

    def visit(job_id: str, scope: set[str], label: str) -> None:
        order.append(job_id)
        placed.add(job_id)
        group[job_id] = label
        for consumer in sorted(successors[job_id], key=lambda c: (edge_gaps[(job_id, c)], minute_of_day[c], c)):
            if consumer in scope and consumer not in placed and (producers[consumer] & scope) <= placed:
                visit(consumer, scope, label)

    def place(scope: set[str], label: str) -> None:
        while scope - placed:
            remaining = scope - placed
            ready = [j for j in remaining if (producers[j] & scope) <= placed] or _on_cycle(remaining, successors) or sorted(remaining)
            visit(min(ready, key=lambda j: (minute_of_day[j], j)), scope, label)

    def reach(start: str, edges: dict[str, set[str]], within: set[str]) -> set[str]:
        seen, stack = {start}, [start]
        while stack:
            for nxt in edges[stack.pop()]:
                if nxt in within and nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    neighbours = {j: successors[j] | producers[j] for j in linked}
    components, unassigned = [], set(linked)
    while unassigned:
        component = reach(min(unassigned), neighbours, linked)
        components.append(component)
        unassigned -= component
    if components:
        hub = min(linked, key=lambda j: (-len(successors[j]), minute_of_day[j], j))
        main = next(c for c in components if hub in c)
        visit(hub, reach(hub, successors, main), "main")
        place(reach(hub, successors, main), "main")
        place(main, "main")
        for component in sorted((c for c in components if c is not main), key=lambda c: (min(minute_of_day[j] for j in c), min(c))):
            place(component, "linked")
    place(ids - linked, "lone")
    return {j: i for i, j in enumerate(order)}, group


def _merge_bands(job_id: str, fires: list[datetime], duration_sec: float, tz) -> list[dict]:
    bands, dur = [], timedelta(seconds=duration_sec)
    if not fires:
        return bands
    band_start = prev = fires[0]
    count = 1
    for f in fires[1:]:
        if f - prev <= _BAND_MERGE_GAP:
            prev, count = f, count + 1
            continue
        bands.append({"job_id": job_id, "start": _local(band_start, tz), "end": _local(prev + dur, tz), "fires": count})
        band_start = prev = f
        count = 1
    bands.append({"job_id": job_id, "start": _local(band_start, tz), "end": _local(prev + dur, tz), "fires": count})
    return bands


def build_schedule_timeline(start_utc: datetime, days: int, overrides: dict[str, str] | None = None) -> dict:
    """Planned, actual and dependency data for the Job Scheduling Timeline; *overrides* ({job_id: "HH:MM"}) re-times single-time daily jobs for what-if checks."""
    from scheduling.scheduler_engine import scheduler, get_all_job_last_runs, get_all_job_run_history
    from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB
    overrides = overrides or {}
    end_utc = start_utc + timedelta(days=days)
    user_tz = get_user_tz()
    all_history = get_all_job_run_history()
    graph = build_workflow_graph(all_history)
    for node in graph["nodes"]:
        if node["id"] in overrides and _fire_times(node.get("schedule")):
            hour, minute = (int(part) for part in overrides[node["id"]].split(":"))
            node["schedule"] = {**node["schedule"], "minute_of_day": hour * 60 + minute}
    live = {j.id: j for j in scheduler.get_jobs()}
    last_runs = get_all_job_last_runs()
    history: dict[str, list[dict]] = defaultdict(list)
    for row in all_history:
        history[row["job_id"]].append(row)
    config_key_for = {job_id: key for key, job_id in CONFIG_KEY_TO_JOB.items()}
    nodes = {n["id"]: n for n in graph["nodes"] if n["id"] in live and n["category"] not in ("external", "manual")}
    labels = {n["id"]: n["label"] for n in graph["nodes"]}

    fires: dict[str, list[datetime]] = {}
    rows: dict[str, str] = {}
    per_day: dict[str, int] = {}
    for job_id in nodes:
        trigger = live[job_id].trigger
        window_fires = _expand_fires(trigger, start_utc, end_utc)
        per_day[job_id] = _max_fires_per_day(window_fires, user_tz)
        rows[job_id] = "scheduled" if per_day[job_id] <= 1 else "frequent"
        if rows[job_id] == "scheduled":
            window_fires = _expand_fires(trigger, start_utc - _TIMELINE_LOOKBACK, start_utc) + window_fires
            if job_id in overrides and _single_daily_time(trigger):
                window_fires = _apply_override(window_fires, overrides[job_id], getattr(trigger, "timezone", None) or user_tz)
        fires[job_id] = window_fires

    upstream, downstream = defaultdict(set), defaultdict(set)
    dep_vias: dict[tuple[str, str], list[str]] = defaultdict(list)
    for edge in graph["edges"]:
        upstream[edge["to"]].add(edge["from"])
        downstream[edge["from"]].add(edge["to"])
        if rows.get(edge["from"]) == "scheduled" and rows.get(edge["to"]) == "scheduled":
            dep_vias[(edge["from"], edge["to"])].append(edge["via"])

    jobs, recent_max, planned = [], {}, {}
    for job_id, node in nodes.items():
        runs = history.get(job_id, [])
        ok = [r["duration_sec"] for r in runs if r["status"] == "success"][:_RECENT_MAX_RUNS]
        recent_max[job_id] = max(ok) if ok else None
        planned[job_id] = node.get("planned_duration_sec")
        lr = last_runs.get(job_id, {})
        started, finished = parse_stored_utc(lr.get("last_started")), parse_stored_utc(lr.get("last_run"))
        trigger = live[job_id].trigger
        config_key = config_key_for.get(job_id)
        jobs.append({
            "id": job_id,
            "label": node["label"],
            "category": node["category"],
            "row": rows[job_id],
            "max_fires_per_day": per_day[job_id],
            "avg_duration_sec": node.get("avg_duration_sec"),
            "planned_duration_sec": planned[job_id],
            "recent_max_sec": recent_max[job_id],
            "status": node["status"],
            "status_reason": node["status_reason"],
            "running": started is not None and (finished is None or started > finished),
            "settings_anchor": node.get("settings_anchor"),
            "upstream": sorted(labels.get(j, j) for j in upstream[job_id]),
            "downstream": sorted(labels.get(j, j) for j in downstream[job_id]),
            "upstream_ids": sorted(upstream[job_id]),
            "downstream_ids": sorted(downstream[job_id]),
            "frequency": describe_frequency(trigger),
            "next_run": _local(parse_stored_utc(node.get("next_run")), user_tz),
            "next_run_end": _local(parse_stored_utc(node.get("next_run")) + timedelta(seconds=planned[job_id]), user_tz) if node.get("next_run") and planned[job_id] is not None else None,
            "history_from": _local(parse_stored_utc(runs[-1]["started_at"]), user_tz) if len(runs) >= SCHEDULER_RUN_HISTORY_LIMIT else None,
            "reschedule": None if config_key is None else {
                "config_key": config_key,
                "field": "TIME",
                "input_id": TIME_INPUT_IDS.get(config_key),
                "editable": rows[job_id] == "scheduled" and reschedulable(job_id, config_key, trigger),
            },
        })

    blocks, bands = [], []
    draw_from = start_utc - timedelta(days=1)
    for job_id in nodes:
        dur = max(planned[job_id] or 0, _MIN_BLOCK_SEC)
        if rows[job_id] == "frequent":
            bands.extend(_merge_bands(job_id, fires[job_id], dur, user_tz))
            continue
        for f in fires[job_id]:
            if f < draw_from:
                continue
            whisker = recent_max[job_id] if recent_max[job_id] and recent_max[job_id] > dur else None
            blocks.append({
                "job_id": job_id,
                "_start": f,
                "_end": f + timedelta(seconds=dur),
                "start": _local(f, user_tz),
                "end": _local(f + timedelta(seconds=dur), user_tz),
                "whisker_end": _local(f + timedelta(seconds=whisker), user_tz) if whisker else None,
                "overlap_with": [],
            })
    _mark_overlaps(blocks)
    for b in blocks:
        del b["_start"], b["_end"]
        b["overlap_with"] = sorted(set(b["overlap_with"]))

    dependencies = []
    exempt = backwards_exempt_edges(graph)
    edge_gaps: dict[tuple[str, str], float] = {}
    lookback_min = _TIMELINE_LOOKBACK.total_seconds() / 60.0
    for (producer_id, consumer_id), vias in dep_vias.items():
        p_fires = fires[producer_id]
        p_planned, p_max = planned[producer_id], recent_max[producer_id]
        exempt_pair = all((producer_id, consumer_id, via) in exempt for via in vias)
        for c in fires[consumer_id]:
            if c < start_utc:
                continue
            i_prev, i_next = bisect_right(p_fires, c), bisect_left(p_fires, c)
            p_prev = p_fires[i_prev - 1] if i_prev else None
            p_next = p_fires[i_next] if i_next < len(p_fires) else None
            back_gap = (c - p_prev).total_seconds() / 60.0 if p_prev else lookback_min
            fwd_gap = (p_next - c).total_seconds() / 60.0 if p_next else float("inf")
            overlap, backwards = classify_dependency_gap(back_gap, fwd_gap, p_planned)
            backwards = backwards and not exempt_pair
            edge_gaps[(producer_id, consumer_id)] = min(back_gap, edge_gaps.get((producer_id, consumer_id), back_gap))
            dependencies.append({
                "from": producer_id,
                "to": consumer_id,
                "via": sorted(vias),
                "producer_start": _local(p_prev, user_tz),
                "producer_end": _local(p_prev + timedelta(seconds=p_planned), user_tz) if p_prev and p_planned is not None else None,
                "consumer_start": _local(c, user_tz),
                "producer_next_start": _local(p_next, user_tz),
                "producer_next_end": _local(p_next + timedelta(seconds=p_planned), user_tz) if p_next and p_planned is not None else None,
                "gap_min": round(back_gap, 1) if p_prev else None,
                "overlap": overlap,
                "backwards": backwards,
                "recent_overrun": bool(p_prev and p_max and p_prev + timedelta(seconds=p_max) > c),
                "margin_min": _OVERLAP_BUFFER_MIN,
            })

    runs_out = []
    for job_id in nodes:
        for r in history.get(job_id, []):
            started, finished = parse_stored_utc(r["started_at"]), parse_stored_utc(r["finished_at"])
            if started is None or finished is None or finished < draw_from or started >= end_utc:
                continue
            runs_out.append({
                "job_id": job_id, "start": _local(started, user_tz), "end": _local(finished, user_tz),
                "duration_sec": round(r["duration_sec"], 1), "status": r["status"], "trigger": r["trigger_source"],
            })

    scheduled_ids = [j for j in nodes if rows[j] == "scheduled"]
    minute_of_day = {}
    for job_id in scheduled_ids:
        in_window = [f.astimezone(user_tz) for f in fires[job_id] if f >= start_utc]
        minute_of_day[job_id] = min((f.hour * 60 + f.minute for f in in_window), default=24 * 60)
    for edge in dep_vias:
        edge_gaps.setdefault(edge, lookback_min)
    sequence, group = _data_flow_layout(scheduled_ids, edge_gaps, minute_of_day)
    for job in jobs:
        job["sequence"] = sequence.get(job["id"])
        job["group"] = group.get(job["id"], "frequent")
    jobs.sort(key=lambda j: (j["row"] == "scheduled", j["sequence"] if j["sequence"] is not None else 0, j["category"], j["label"]))
    return {
        "timezone": str(user_tz),
        "window": {"start": _local(start_utc, user_tz), "end": _local(end_utc, user_tz), "now": _local(datetime.now(timezone.utc), user_tz)},
        "jobs": jobs,
        "blocks": blocks,
        "bands": bands,
        "runs": runs_out,
        "dependencies": dependencies,
        "ordering": [
            {"before": p, "after": c, "via": sorted(v), "against_flow": sequence[p] > sequence[c]}
            for (p, c), v in sorted(dep_vias.items())
        ],
    }


def quiet_window_start(need_sec: float, earliest: datetime, horizon: timedelta, heavy_min_sec: float) -> datetime | None:
    """First instant at or after *earliest* from which *need_sec* passes with no planned run of a job whose typical run lasts *heavy_min_sec* or more; a job's run is as long as the longer of its mean and its longest recent successful run. None when no such stretch starts within *horizon*."""
    from scheduling.scheduler_engine import scheduler, get_all_job_last_runs, get_all_job_run_history
    last_runs = get_all_job_last_runs()
    recent: dict[str, list[float]] = defaultdict(list)
    for row in get_all_job_run_history():
        if row["status"] == "success" and len(recent[row["job_id"]]) < _RECENT_MAX_RUNS:
            recent[row["job_id"]].append(row["duration_sec"])
    end = earliest + horizon + timedelta(seconds=need_sec)
    busy = []
    for job in scheduler.get_jobs():
        typical = max([last_runs.get(job.id, {}).get("avg_duration_sec") or 0, *recent[job.id]])
        if typical < heavy_min_sec:
            continue
        span = timedelta(seconds=typical)
        busy.extend((f, f + span) for f in _walk_fires(job.trigger, earliest - span, end))
    busy.sort()
    need = timedelta(seconds=need_sec)
    candidate = earliest
    for start, stop in busy:
        if stop <= candidate:
            continue
        if start >= candidate + need:
            break
        candidate = stop
    return candidate if candidate <= earliest + horizon else None
