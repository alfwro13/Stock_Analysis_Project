import hashlib
from pathlib import Path
from typing import Any, Optional

from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, RequestParams

SKILLS_DIR = Path(__file__).parent / "skills"
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_FILE = "SKILL.md"
SKILL_TTL_MS = 3_600_000
_FRONTMATTER_KEYS = ("name", "description")
_YAML_SPECIAL_START = tuple("'\"[]{}&*!|>%@`#,?:-")


class SkillsListParams(RequestParams):
    cursor: Optional[str] = None


class SkillsGetParams(RequestParams):
    uri: str


def parse_frontmatter(text: str) -> dict[str, str]:
    """Only plain one-line name and description values, so the host's YAML parse gives the same strings without a YAML dependency here."""
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("SKILL.md must start with a --- frontmatter block")
    block = lines[1:lines.index("---", 1)]
    fields = {}
    for line in block:
        key, sep, value = line.partition(": ")
        if not sep or key not in _FRONTMATTER_KEYS or key in fields:
            raise ValueError(f"unexpected frontmatter line: {line!r}")
        if value != value.strip() or not value or value.startswith(_YAML_SPECIAL_START) or ": " in value or " #" in value:
            raise ValueError(f"frontmatter {key} must be a plain one-line value")
        fields[key] = value
    if tuple(fields) != _FRONTMATTER_KEYS:
        raise ValueError("frontmatter needs name then description")
    return fields


def _load(skills_dir: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """(skill URI -> entry, file URI -> text), built once from tracked files; a request never names a path."""
    entries, files = {}, {}
    for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        skill_uri = f"skill://{skill_dir.name}/{SKILL_FILE}"
        manifest = []
        for path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
            raw = path.read_bytes()
            uri = f"skill://{skill_dir.name}/{path.relative_to(skill_dir).as_posix()}"
            files[uri] = raw.decode("utf-8")
            manifest.append({"uri": uri, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)})
        frontmatter = parse_frontmatter(files[skill_uri])
        if frontmatter["name"] != skill_dir.name:
            raise ValueError(f"skill {skill_dir.name}: frontmatter name must equal the directory name")
        entries[skill_uri] = {"uri": skill_uri, "frontmatter": frontmatter, "resources": manifest}
    return entries, files


SKILLS, SKILL_FILES = _load(SKILLS_DIR)


def _result(**fields: Any) -> dict[str, Any]:
    return {**fields, "ttlMs": SKILL_TTL_MS, "cacheScope": "private"}


async def _skills_list(ctx: Any, params: SkillsListParams) -> dict[str, Any]:
    return _result(skills=list(SKILLS.values()))


async def _skills_get(ctx: Any, params: SkillsGetParams) -> dict[str, Any]:
    entry = SKILLS.get(params.uri)
    if entry is None:
        raise MCPError(INVALID_PARAMS, "Unknown skill")
    return _result(skill=entry)


class Skills(Extension):
    identifier = SKILLS_EXTENSION

    def settings(self) -> dict[str, Any]:
        return {"directoryRead": False}

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("skills/list", SkillsListParams, _skills_list),
            MethodBinding("skills/get", SkillsGetParams, _skills_get),
        ]

    def resources(self) -> list[ResourceBinding]:
        return [
            ResourceBinding(TextResource(
                uri=uri, name=uri.removeprefix("skill://"), mime_type="text/markdown", text=text,
                description=SKILLS[uri]["frontmatter"]["description"] if uri in SKILLS else None,
            ))
            for uri, text in SKILL_FILES.items()
        ]
