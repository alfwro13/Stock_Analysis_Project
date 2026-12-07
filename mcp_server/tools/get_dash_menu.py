from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import Context, Elicit, ElicitationResult, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, create_model

from constants import MCP_DASH_MENU_MAX_ITEMS

from ..dash_menu import playbook_payload, stored_menu
from ..envelope import envelope, split_units
from ..server import READ_ONLY, can_ask_form, server

_UNITS = {
    "menu": "the operator's Dash menu from Settings, in order; number is what to pass as choice",
    "picked": "the question the user chose, with its playbook: for a skill, load uri before answering; for a prompt, follow steps as the user's request; null playbook = answer the question the usual way (skill dashboard-guide)",
    "closed": "true when the user closed the menu form without picking",
}
_EMPTY = "The Dash menu is empty: the operator fills it in Settings → MCP Server → Dash Menu."


def _ask_choice(choice: Optional[int], ctx: Context) -> Optional[Elicit]:
    """Shows the menu as a pick list when the client supports forms and no choice was passed."""
    if choice is not None or not can_ask_form(ctx):
        return None
    entries = stored_menu()
    if not entries:
        return None
    model = create_model("DashMenuChoice", question=(Literal[tuple(_option_labels(entries))], Field(title="Question")))
    return Elicit("Dash menu: which question?", model)


def _option_labels(entries: list) -> list:
    """The pick-list values are the numbered questions themselves: a client may show only the enum values, never oneOf titles."""
    return [f"{n}. {e['question']}" for n, e in enumerate(entries, start=1)]


def _menu_rows(entries: list) -> list:
    return [{"number": n, "question": e["question"], "playbook": e["playbook"]} for n, e in enumerate(entries, start=1)]


_DESCRIPTION_TEXT = "The operator's Dash menu of ready-made questions. Call it when the user says \"Dash menu\". A client that supports forms shows the menu as a pick list and the answer is the picked question with its playbook. Otherwise the answer is the numbered menu: show it, wait for the user's number, then call again with choice=<number>. Follow the picked playbook: load a skill's uri, or follow a prompt's steps. Read-only."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_dash_menu", annotations=READ_ONLY, description=_DESCRIPTION)
def get_dash_menu(
    choice: Annotated[Optional[int], Field(ge=1, le=MCP_DASH_MENU_MAX_ITEMS)] = None,
    asked: Annotated[ElicitationResult[BaseModel], Resolve(_ask_choice)] = None,
) -> dict[str, Any]:
    entries = stored_menu()
    missing = [] if entries else [_EMPTY]
    missing += [f"Menu entry {n}: its playbook {e['lost_playbook']} no longer exists, so answer the question the usual way." for n, e in enumerate(entries, start=1) if e["lost_playbook"]]
    if asked.action != "accept":
        return envelope({"menu": _menu_rows(entries), "picked": None, "closed": True}, as_of=None, units=_INLINE_UNITS, missing=missing, behind=False)
    if asked.data is not None:
        choice = _option_labels(entries).index(asked.data.question) + 1
    if choice is None:
        return envelope({"menu": _menu_rows(entries), "picked": None, "closed": False}, as_of=None, units=_INLINE_UNITS, missing=missing, behind=False)
    if choice > len(entries):
        raise ToolError(f"choice must be a menu number from 1 to {len(entries)}." if entries else _EMPTY)
    entry = entries[choice - 1]
    picked = {"number": choice, "question": entry["question"], "playbook": playbook_payload(entry["playbook"])}
    return envelope({"menu": None, "picked": picked, "closed": False}, as_of=None, units=_INLINE_UNITS, missing=missing, behind=False)
