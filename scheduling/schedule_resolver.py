# GUI name: "Resolve Conflicts" (Workflow Monitor and Job Scheduling Timeline). Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import math

from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB, TIME_INPUT_IDS
from scheduling.scheduler_monitor import _OVERLAP_BUFFER_MIN, _UNKNOWN_GAP_MIN, _fire_times, build_workflow_graph, detect_workflow_conflicts, reschedulable

_SCHEDULE_CONFLICTS = ("overlap_risk", "backwards_ordering")
_WEIGHT = {"critical": 3, "warning": 2, "info": 1}
_STEP_MIN = 5
_DAY_MIN = 24 * 60
_MAX_ROUNDS = 40
_MAX_CASCADE = 12


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _schedule_conflicts(graph: dict) -> list[dict]:
    return [c for c in detect_workflow_conflicts(graph) if c["type"] in _SCHEDULE_CONFLICTS]


def _score(conflicts: list[dict]) -> int:
    return sum(_WEIGHT[c["severity"]] for c in conflicts)


def _key(conflict: dict) -> tuple[str, str, str]:
    return conflict["type"], conflict["job_id"], conflict["related"]


def _need_min(node: dict) -> int:
    """Minutes a consumer must wait after this producer's start: the same bound classify_dependency_gap applies."""
    duration = node.get("planned_duration_sec")
    if duration is None:
        return _UNKNOWN_GAP_MIN
    return math.ceil(duration / 60.0 + _OVERLAP_BUFFER_MIN)


def _snap(minute: int, later: bool) -> int:
    snapped = -(-minute // _STEP_MIN) * _STEP_MIN if later else minute // _STEP_MIN * _STEP_MIN
    return snapped if 0 <= snapped < _DAY_MIN else minute


class _Plan:
    def __init__(self, graph: dict, movable: set[str]):
        self.nodes = {n["id"]: {**n, "schedule": dict(n["schedule"]) if n.get("schedule") else None} for n in graph["nodes"]}
        self.graph = {"nodes": list(self.nodes.values()), "edges": graph["edges"]}
        self.original = {job_id: n["schedule"]["minute_of_day"] for job_id, n in self.nodes.items() if _fire_times(n.get("schedule"))}
        self.movable = {j for j in movable if j in self.original}

    def minute(self, job_id: str) -> int:
        return self.nodes[job_id]["schedule"]["minute_of_day"]

    def times(self) -> dict[str, int]:
        return {j: self.minute(j) for j in self.original}

    def restore(self, times: dict[str, int]) -> None:
        for job_id, minute in times.items():
            self.nodes[job_id]["schedule"]["minute_of_day"] = minute

    def shift(self) -> int:
        return sum(abs(self.minute(j) - m) for j, m in self.original.items())

    def can_move(self, job_id: str, minute: int, later: bool) -> bool:
        """Only within the same day: past midnight a weekday job would run on the next day's data, or the previous day's."""
        if job_id not in self.movable or not 0 <= minute < _DAY_MIN:
            return False
        current = self.minute(job_id)
        return minute > current if later else minute < current

    def move(self, job_id: str, minute: int, later: bool) -> None:
        """Moves one job, then pushes the consumers it now runs into (later) or pulls the producers it now runs before (earlier)."""
        moved = {job_id}
        self.nodes[job_id]["schedule"]["minute_of_day"] = minute
        frontier = [job_id]
        for _ in range(_MAX_CASCADE):
            if not frontier:
                break
            touched = set(frontier)
            frontier = []
            for conflict in _schedule_conflicts(self.graph):
                producer, consumer = conflict["related"], conflict["job_id"]
                if later and producer in touched and consumer not in moved:
                    target = _snap(self.minute(producer) + _need_min(self.nodes[producer]), True)
                    if self.can_move(consumer, target, True):
                        self.nodes[consumer]["schedule"]["minute_of_day"] = target
                        moved.add(consumer)
                        frontier.append(consumer)
                elif not later and consumer in touched and producer not in moved:
                    target = _snap(self.minute(consumer) - _need_min(self.nodes[producer]), False)
                    if self.can_move(producer, target, False):
                        self.nodes[producer]["schedule"]["minute_of_day"] = target
                        moved.add(producer)
                        frontier.append(producer)

    def candidates(self, conflict: dict) -> list[tuple[str, int, bool]]:
        """Consumer straight after the producer's planned end, or producer early enough to finish before the consumer."""
        producer, consumer = conflict["related"], conflict["job_id"]
        need = _need_min(self.nodes[producer])
        out = []
        for job_id, minute, later in ((consumer, self.minute(producer) + need, True), (producer, self.minute(consumer) - need, False)):
            snapped = _snap(minute, later)
            chosen = snapped if self.can_move(job_id, snapped, later) else minute
            if self.can_move(job_id, chosen, later):
                out.append((job_id, chosen, later))
        return out


def propose_schedule(graph: dict, movable: set[str]) -> dict:
    """Greedy repair over the Workflow Monitor's own conflict check: each round applies the move (with its push or pull of neighbours) that lowers the weighted conflict count most, the smallest total shift breaking ties; it stops when no move helps."""
    plan = _Plan(graph, movable)
    before = _schedule_conflicts(plan.graph)
    current = before
    for _ in range(_MAX_ROUNDS):
        best, best_rank = None, (_score(current), plan.shift())
        start = plan.times()
        for conflict in current:
            for job_id, minute, later in plan.candidates(conflict):
                plan.move(job_id, minute, later)
                result = _schedule_conflicts(plan.graph)
                rank = (_score(result), plan.shift())
                if rank[0] < _score(current) and rank < best_rank:
                    best, best_rank = (plan.times(), result), rank
                plan.restore(start)
        if best is None:
            break
        plan.restore(best[0])
        current = best[1]
    moves = {j: (m, plan.minute(j)) for j, m in plan.original.items() if plan.minute(j) != m}
    after_keys = {_key(c) for c in current}
    before_keys = {_key(c) for c in before}
    return {
        "moves": moves,
        "resolved": [c for c in before if _key(c) not in after_keys],
        "remaining": [c for c in current if _key(c) in before_keys],
        "introduced": [c for c in current if _key(c) not in before_keys],
    }


def _remaining_reason(conflict: dict, movable: set[str]) -> str:
    jobs = {conflict["job_id"], conflict["related"]}
    if not jobs & movable:
        return "Neither job's start time can be changed here (a fixed, repeating or chained schedule, or the Quantamental Analysis Engine, which must start after the US close)."
    return "No start time on the same day clears this without causing another conflict; it needs a change of days or a manual decision."


def _describe(conflict: dict) -> dict:
    return {k: conflict[k] for k in ("type", "severity", "job_id", "related", "message")}


def resolve_schedule_conflicts() -> dict:
    """Proposal for the live schedule; it changes nothing (Settings saves the accepted times)."""
    from scheduling.scheduler_engine import scheduler
    graph = build_workflow_graph()
    labels = {n["id"]: n["label"] for n in graph["nodes"]}
    live = {j.id: j for j in scheduler.get_jobs()}
    key_for = {job_id: key for key, job_id in CONFIG_KEY_TO_JOB.items() if key in TIME_INPUT_IDS}
    movable = {job_id for job_id, key in key_for.items() if job_id in live and reschedulable(job_id, key, live[job_id].trigger)}
    proposal = propose_schedule(graph, movable)
    return {
        "moves": [
            {
                "job_id": job_id,
                "label": labels[job_id],
                "config_key": key_for[job_id],
                "input_id": TIME_INPUT_IDS[key_for[job_id]],
                "from": _hhmm(old),
                "to": _hhmm(new),
            }
            for job_id, (old, new) in sorted(proposal["moves"].items(), key=lambda item: (item[1][1], labels[item[0]]))
        ],
        "resolved": [_describe(c) for c in proposal["resolved"]],
        "remaining": [{**_describe(c), "reason": _remaining_reason(c, movable)} for c in proposal["remaining"]],
        "introduced": [_describe(c) for c in proposal["introduced"]],
    }
