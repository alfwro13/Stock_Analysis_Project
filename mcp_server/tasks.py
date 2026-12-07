from typing import Any, Optional

from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, CallToolResult, RequestParams, TextContent
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ConfigDict

from constants import MCP_RESEARCH_POLL_INTERVAL_MS, MCP_RESEARCH_RUN_TTL_SECONDS

from . import caller
from .envelope import iso_utc, result_text

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
TASK_TOOLS = frozenset({"research_tickers"})
UNKNOWN_TASK = "Unknown task"
_MODERN = frozenset(MODERN_PROTOCOL_VERSIONS)


class TaskParams(RequestParams):
    taskId: str


class TaskUpdateParams(TaskParams):
    model_config = ConfigDict(extra="allow")
    inputResponses: Optional[dict] = None


def client_supports_tasks(ctx: Any) -> bool:
    if ctx.protocol_version not in _MODERN:
        return False
    capabilities = ctx.session.client_capabilities
    return bool(capabilities and capabilities.extensions and TASKS_EXTENSION in capabilities.extensions)


def _run(task_id: str) -> Any:
    from . import research

    run = research.get_run(task_id, caller.current.get())
    if run is None:
        raise MCPError(INVALID_PARAMS, UNKNOWN_TASK)
    return run


def _tool_result(run: Any) -> dict[str, Any]:
    from .tools.research_tickers import result_envelope

    data = result_envelope(run)
    result = CallToolResult(content=[TextContent(type="text", text=result_text("research_tickers", data))], structured_content=data)
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def _task(run: Any) -> dict[str, Any]:
    from . import research

    state = research.run_state(run)
    body = {
        "taskId": run.id, "status": state, "statusMessage": research.status_message(run),
        "createdAt": iso_utc(run.created), "lastUpdatedAt": iso_utc(run.updated),
        "ttlMs": MCP_RESEARCH_RUN_TTL_SECONDS * 1000, "pollIntervalMs": MCP_RESEARCH_POLL_INTERVAL_MS,
    }
    if state == "completed":
        body["result"] = _tool_result(run)
    return body


async def _tasks_get(ctx: Any, params: TaskParams) -> dict[str, Any]:
    return {"resultType": "complete", **_task(_run(params.taskId))}


async def _tasks_cancel(ctx: Any, params: TaskParams) -> dict[str, Any]:
    from . import research

    research.cancel(_run(params.taskId))
    return {"resultType": "complete"}


async def _tasks_update(ctx: Any, params: TaskUpdateParams) -> dict[str, Any]:
    _run(params.taskId)
    return {"resultType": "complete"}


class Tasks(Extension):
    """MCP Tasks for research_tickers: a client that declares the extension gets a task to poll; any other client gets the queued reply."""

    identifier = TASKS_EXTENSION

    def settings(self) -> dict[str, Any]:
        return {}

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("tasks/get", TaskParams, _tasks_get, protocol_versions=_MODERN),
            MethodBinding("tasks/cancel", TaskParams, _tasks_cancel, protocol_versions=_MODERN),
            MethodBinding("tasks/update", TaskUpdateParams, _tasks_update, protocol_versions=_MODERN),
        ]

    async def intercept_tool_call(self, params: Any, ctx: Any, call_next: Any) -> Any:
        if params.name not in TASK_TOOLS or not client_supports_tasks(ctx):
            return await call_next(ctx)
        result = await call_next(ctx)
        if result.is_error:
            return result
        from . import research

        run = _run(result.structured_content["data"]["run_id"])
        if research.run_state(run) != "working":
            return result
        return {"resultType": "task", **_task(run)}
