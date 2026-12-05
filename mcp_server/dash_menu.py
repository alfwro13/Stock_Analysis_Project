from typing import Optional

from config import load_config
from constants import MCP_DASH_MENU_MAX_ITEMS, MCP_DASH_MENU_QUESTION_MAX_CHARS
from helpers.portfolio_service import persisted_fx_reads
from utils import clean_display_text

from .server import server
from .skills import SKILLS

# explain_alert has no required argument but refuses to render without an alert_id or a ticker.
_UNRUNNABLE_PROMPTS = frozenset({"explain_alert"})


def playbooks() -> dict:
    """Playbook name -> {kind, title, description}: every skill, and every prompt that renders without arguments."""
    catalogue = {}
    for entry in SKILLS.values():
        frontmatter = entry["frontmatter"]
        catalogue[frontmatter["name"]] = {"kind": "skill", "title": frontmatter["name"], "description": frontmatter["description"], "uri": entry["uri"]}
    for prompt in server._prompt_manager.list_prompts():
        if prompt.name in _UNRUNNABLE_PROMPTS or any(argument.required for argument in prompt.arguments or []):
            continue
        catalogue[prompt.name] = {"kind": "prompt", "title": prompt.title or prompt.name, "description": prompt.description or ""}
    return catalogue


def parse_menu(text: str) -> list:
    """Textarea lines 'Question | playbook' -> stored entries; raises ValueError with a fixed message naming the line."""
    catalogue = playbooks()
    entries = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        question, _, playbook = line.rpartition("|") if "|" in line else (line, "", "")
        question, playbook = question.strip(), playbook.strip() or None
        if not question:
            raise ValueError(f"Line {number}: the question is empty.")
        if len(question) > MCP_DASH_MENU_QUESTION_MAX_CHARS:
            raise ValueError(f"Line {number}: a question can be at most {MCP_DASH_MENU_QUESTION_MAX_CHARS} characters.")
        if clean_display_text(question, MCP_DASH_MENU_QUESTION_MAX_CHARS) != question:
            raise ValueError(f"Line {number}: the question contains characters that cannot be shown.")
        if playbook is not None and playbook not in catalogue:
            raise ValueError(f"Line {number}: unknown playbook. Valid playbooks: " + ", ".join(sorted(catalogue)) + ".")
        entries.append({"question": question, "playbook": playbook})
    if len(entries) > MCP_DASH_MENU_MAX_ITEMS:
        raise ValueError(f"The menu can hold at most {MCP_DASH_MENU_MAX_ITEMS} questions.")
    return entries


def menu_text(entries: list) -> str:
    return "\n".join(f"{e['question']} | {e['playbook']}" if e["playbook"] else e["question"] for e in entries)


def stored_menu() -> list:
    """The saved menu; an entry whose playbook no longer exists keeps its question, with playbook null and the old name in lost_playbook."""
    catalogue = playbooks()
    entries = []
    for entry in load_config().get("MCP_DASH_MENU") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("question"), str):
            continue
        question = clean_display_text(entry["question"], MCP_DASH_MENU_QUESTION_MAX_CHARS)
        playbook = entry.get("playbook") if isinstance(entry.get("playbook"), str) else None
        if question:
            known = playbook in catalogue
            entries.append({"question": question, "playbook": playbook if known else None, "lost_playbook": playbook if playbook and not known else None})
    return entries[:MCP_DASH_MENU_MAX_ITEMS]


def playbook_payload(name: Optional[str]) -> Optional[dict]:
    """A skill's URI to load, or a prompt's rendered text to follow (an assistant cannot start an MCP prompt itself)."""
    if name is None:
        return None
    entry = playbooks().get(name)
    if entry is None:
        return None
    if entry["kind"] == "skill":
        return {"kind": "skill", "name": name, "uri": entry["uri"], "steps": None}
    with persisted_fx_reads():
        steps = server._prompt_manager.get_prompt(name).fn()
    return {"kind": "prompt", "name": name, "uri": None, "steps": steps}
