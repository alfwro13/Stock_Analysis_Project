"""Skills over MCP: the io.modelcontextprotocol/skills extension, skill files, manifests and the names the skills cite."""
import hashlib
import re
import typing

import pytest
import yaml

from mcp_server import audit, skills
from mcp_server.tools.find_candidates import GoalArg
from mcp_server.tools.get_market_report import ReportArg

from .helpers import EXPECTED_TOOLS, NOT_READ_ONLY_TOOLS, TOOL_PROMPTS, rpc, table_counts

ENVELOPE_TERMS = {"behind", "market_closed", "pending_features", "units", "stale", "age_seconds", "change_id", "research", "buy", "sell"}
SKILL_NAMES = {"dashboard-guide", "investing-principles", "what-to-buy", "sell-or-trim", "news-buy-ideas", "policy-review", "watch-for-a-bottom", "dash-menu"}
DECISION_SKILLS = {"what-to-buy", "sell-or-trim", "news-buy-ideas", "policy-review", "watch-for-a-bottom"}
DIP_RADAR_FIELDS = {"action", "days", "days_max", "dip_radar", "ended", "last_fired_at", "mcp_may_start", "mcp_monitors_max", "mcp_monitors_running", "started_by"}
DASH_MENU_FIELDS = {"menu", "picked", "closed"}
HEAT_INDEX_FIELDS = {"top_risk_contributors"}
MODERN_PROTOCOL = "2026-07-28"


def _result(response):
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def _skill_dirs():
    return sorted(p for p in skills.SKILLS_DIR.iterdir() if p.is_dir())


class TestSkillFiles:
    def test_served_skills_are_the_expected_set(self):
        assert {d.name for d in _skill_dirs()} == SKILL_NAMES
        assert set(skills.SKILLS) == {f"skill://{name}/SKILL.md" for name in SKILL_NAMES}

    @pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda d: d.name)
    def test_frontmatter_parses_the_same_as_yaml_and_names_the_directory(self, skill_dir):
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        block = text.split("---\n")[1]
        parsed = skills.parse_frontmatter(text)
        assert yaml.safe_load(block) == parsed
        assert parsed["name"] == skill_dir.name
        assert skills.SKILLS[f"skill://{skill_dir.name}/SKILL.md"]["frontmatter"] == parsed

    @pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda d: d.name)
    def test_every_cited_name_exists(self, skill_dir):
        allowed = EXPECTED_TOOLS | set(typing.get_args(GoalArg)) | set(typing.get_args(ReportArg)) | ENVELOPE_TERMS | DIP_RADAR_FIELDS | DASH_MENU_FIELDS | HEAT_INDEX_FIELDS
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        cited = set(re.findall(r"`([a-z_]+)`", text))
        assert cited - allowed == set()

    @pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda d: d.name)
    def test_every_description_says_when_to_load_it(self, skill_dir):
        description = skills.parse_frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8"))["description"]
        assert description.startswith("Load this before the first Stock Dashboard tool call")

    def test_server_instructions_tell_the_model_to_load_the_guide_before_any_tool(self):
        from mcp_server.server import server
        assert "Before the first tool call" in server.instructions
        assert server.instructions.index("dashboard-guide") < server.instructions.index("Every tool response")

    def test_instructions_name_the_playbooks_and_suggest_dip_radar(self):
        from mcp_server.server import server
        assert "(what-to-buy, sell-or-trim, news-buy-ideas, policy-review, watch-for-a-bottom)" in server.instructions
        assert "suggest watching it with Dip Radar before buying (skill watch-for-a-bottom)" in server.instructions
        assert "Claude" not in server.instructions

    @pytest.mark.parametrize("name", sorted(DECISION_SKILLS))
    def test_every_decision_skill_builds_on_investing_principles(self, name):
        assert "investing-principles skill" in (skills.SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")

    def test_the_guide_points_to_every_other_skill(self):
        guide = (skills.SKILLS_DIR / "dashboard-guide" / "SKILL.md").read_text(encoding="utf-8")
        for name in SKILL_NAMES - {"dashboard-guide"}:
            assert f"- {name}:" in guide

    def test_the_guide_names_every_market_report(self):
        guide = (skills.SKILLS_DIR / "dashboard-guide" / "SKILL.md").read_text(encoding="utf-8")
        assert {f"`{report}`" for report in typing.get_args(ReportArg)} <= set(re.findall(r"`[a-z_]+`", guide))

    def test_the_guide_names_every_tool_driven_prompt(self, mcp_client):
        guide = (skills.SKILLS_DIR / "dashboard-guide" / "SKILL.md").read_text(encoding="utf-8")
        titles = {p["title"] for p in rpc(mcp_client, "prompts/list").json()["result"]["prompts"] if p["name"] in TOOL_PROMPTS}
        assert len(titles) == len(TOOL_PROMPTS)
        assert {title for title in titles if title not in guide} == set()

    def test_the_instructions_opening_names_every_tool_that_writes(self):
        from mcp_server.server import server
        opening = server.instructions.split(". Before the first tool call")[0]
        named_by_tool = NOT_READ_ONLY_TOOLS - {"change_watchlist", "change_position_target", "change_dip_radar", "undo_change"}
        assert {tool for tool in named_by_tool if tool not in opening} == set()
        assert all(change in opening for change in ("Watchlist add or remove", "Position Target change", "the undo of each", "Dip Radar monitors"))

    @pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda d: d.name)
    def test_every_skill_reads_the_policy_first(self, skill_dir):
        assert "`get_investment_policy`" in (skill_dir / "SKILL.md").read_text(encoding="utf-8")

    @pytest.mark.parametrize("text", [
        "no frontmatter\n",
        "---\nname: a\n",
        "---\ndescription: d\nname: a\n---\n",
        "---\nname: a\n---\n",
        "---\nname: a\ndescription: d\nlicense: x\n---\n",
        "---\nname: a\ndescription: 'quoted'\n---\n",
        "---\nname: a\ndescription: key: value\n---\n",
        "---\nname: a\ndescription: text # comment\n---\n",
        "---\nname: a\nname: b\ndescription: d\n---\n",
    ])
    def test_frontmatter_outside_the_plain_two_field_form_is_refused(self, text):
        with pytest.raises(ValueError):
            skills.parse_frontmatter(text)

    def test_directory_name_must_match_the_frontmatter_name(self, tmp_path):
        (tmp_path / "right-name").mkdir()
        (tmp_path / "right-name" / "SKILL.md").write_text("---\nname: other-name\ndescription: d\n---\n", encoding="utf-8")
        with pytest.raises(ValueError):
            skills._load(tmp_path)

    def test_manifest_lists_every_file_with_its_digest_and_size(self, tmp_path):
        skill_dir = tmp_path / "demo"
        (skill_dir / "references").mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo\ndescription: A demo.\n---\nBody\n", encoding="utf-8")
        (skill_dir / "references" / "notes.md").write_text("Zażółć\n", encoding="utf-8")
        entries, files = skills._load(tmp_path)
        manifest = entries["skill://demo/SKILL.md"]["resources"]
        assert [m["uri"] for m in manifest] == ["skill://demo/SKILL.md", "skill://demo/references/notes.md"]
        raw = (skill_dir / "references" / "notes.md").read_bytes()
        assert manifest[1] == {"uri": "skill://demo/references/notes.md", "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        assert files["skill://demo/references/notes.md"] == "Zażółć\n"


class TestSkillsExtension:
    def test_extension_is_advertised_without_directory_read(self, mcp_client):
        meta = {
            "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL, "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {skills.SKILLS_EXTENSION: {}}},
        }
        result = _result(rpc(
            mcp_client, "server/discover", {"_meta": meta},
            headers={"MCP-Protocol-Version": MODERN_PROTOCOL, "Mcp-Method": "server/discover"},
        ))
        assert result["capabilities"]["extensions"][skills.SKILLS_EXTENSION] == {"directoryRead": False}
        assert "resources" in result["capabilities"]

    def test_list_returns_every_skill_with_a_manifest_matching_the_served_bytes(self, mcp_client):
        result = _result(rpc(mcp_client, "skills/list"))
        assert result["ttlMs"] == skills.SKILL_TTL_MS and result["cacheScope"] == "private"
        assert {entry["uri"] for entry in result["skills"]} == set(skills.SKILLS)
        for entry in result["skills"]:
            for item in entry["resources"]:
                contents = _result(rpc(mcp_client, "resources/read", {"uri": item["uri"]}))["contents"]
                served = contents[0]["text"].encode("utf-8")
                assert contents[0]["mimeType"] == "text/markdown"
                assert item["digest"] == "sha256:" + hashlib.sha256(served).hexdigest()
                assert item["size"] == len(served)

    def test_get_returns_the_entry(self, mcp_client):
        uri = "skill://dashboard-guide/SKILL.md"
        result = _result(rpc(mcp_client, "skills/get", {"uri": uri}))
        assert result["skill"] == skills.SKILLS[uri]

    @pytest.mark.parametrize("uri", [
        "skill://nope/SKILL.md", "skill://dashboard-guide/../../../etc/passwd", "skill://dashboard-guide/", "file:///etc/passwd",
    ])
    def test_unknown_or_traversal_uri_is_refused(self, mcp_client, uri):
        body = rpc(mcp_client, "skills/get", {"uri": uri}).json()
        assert body["error"]["code"] == -32602
        assert "etc" not in body["error"]["message"]
        assert "error" in rpc(mcp_client, "resources/read", {"uri": uri}).json()

    def test_skill_methods_need_the_mcp_key(self, mcp_client):
        assert rpc(mcp_client, "skills/list", key=None).status_code == 401

    def test_skill_get_is_audited_with_its_uri(self):
        body = b'{"method":"skills/get","params":{"uri":"skill://dashboard-guide/SKILL.md"}}'
        assert audit.describe_request(body) == ("skills/get", "skill://dashboard-guide/SKILL.md")

    def test_writes_nothing(self, mcp_client):
        before = table_counts()
        _result(rpc(mcp_client, "skills/list"))
        _result(rpc(mcp_client, "skills/get", {"uri": "skill://dashboard-guide/SKILL.md"}))
        assert table_counts() == before
