"""Skills over MCP: the io.modelcontextprotocol/skills extension, skill files, manifests and the names the skills cite."""
import hashlib
import re
import typing

import pytest
import yaml

from mcp_server import audit, skills
from mcp_server.discovery import OMITTED_WHEN_NULL, market_cap_reader, policy_floors
from mcp_server.tools.find_candidates import GoalArg
from mcp_server.tools.get_market_report import ReportArg

from .helpers import CHANGE_TOOLS, EXPECTED_TOOLS, NOT_READ_ONLY_TOOLS, TOOL_PROMPTS, get_prompt, prompt_text, rpc, table_counts
from .test_prompts import RENDER_ARGUMENTS

ENVELOPE_TERMS = {"behind", "market_closed", "pending_features", "units", "stale", "age_seconds", "change_id", "research", "buy", "sell"}
XRAY_FIELDS = {"currency_look_through"}
SKILL_NAMES = {"dashboard-guide", "investing-principles", "what-to-buy", "sell-or-trim", "news-buy-ideas", "policy-review", "watch-for-a-bottom", "dash-menu"}
DECISION_SKILLS = {"what-to-buy", "sell-or-trim", "news-buy-ideas", "policy-review", "watch-for-a-bottom"}
DIP_RADAR_FIELDS = {"action", "days", "days_max", "dip_radar", "ended", "last_fired_at", "mcp_may_start", "mcp_monitors_max", "mcp_monitors_running", "started_by"}
PART_ARGUMENTS = {"sections", "big_moves", "tickers", "detail"}
SNAPSHOT_PARTS = {"insider_90d", "analyst_90d", "eps"}
DASH_MENU_FIELDS = {"menu", "picked", "closed"}
HEAT_INDEX_FIELDS = {"top_risk_contributors"}
MODERN_PROTOCOL = "2026-07-28"
MIRRORS = [
    ("sell-or-trim", "## Steps", "sell_or_trim"),
    ("news-buy-ideas", "## Steps", "news_buy_ideas"),
    ("policy-review", "## Steps", "policy_review"),
    ("watch-for-a-bottom", "## Start", "watch_for_a_bottom"),
    ("watch-for-a-bottom", "## Follow-up", "dip_radar_follow_up"),
]
SETTINGS_CAPPED_TOOLS = {"research_tickers", "change_dip_radar"}
HARD_CODED_CAP = re.compile(r"\b(?:at most|up to|no more than|a maximum of)\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I)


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
    def test_every_cited_name_exists(self, mcp_client, skill_dir):
        tools = rpc(mcp_client, "tools/list").json()["result"]["tools"]
        arguments = {name for tool in tools for name in tool["inputSchema"].get("properties", {})}
        result_fields = set(OMITTED_WHEN_NULL) | set(policy_floors([], market_cap_reader(), {"USD": 1, "GBP": 1, "EUR": 1}, 1)[1])
        allowed = EXPECTED_TOOLS | set(typing.get_args(GoalArg)) | set(typing.get_args(ReportArg)) | ENVELOPE_TERMS | DIP_RADAR_FIELDS | DASH_MENU_FIELDS | HEAT_INDEX_FIELDS | XRAY_FIELDS | PART_ARGUMENTS | SNAPSHOT_PARTS | arguments | result_fields
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        cited = set(re.findall(r"`([a-z_]+)`", text))
        prefixes = {name for name in cited if name.endswith("_") and any(field.startswith(name) for field in result_fields)}
        assert cited - allowed - prefixes == set()

    @pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda d: d.name)
    def test_every_description_says_when_to_load_it(self, skill_dir):
        description = skills.parse_frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8"))["description"]
        assert description.startswith("Load this before the first Stock Dashboard tool call")

    def test_server_instructions_tell_the_model_to_load_the_guide_before_any_tool(self):
        from mcp_server.server import server
        assert "Before the first tool call" in server.instructions
        assert server.instructions.index("dashboard-guide") < server.instructions.index("Each answer")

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


def _skill_section(name: str, heading: str) -> str:
    text = (skills.SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
    section = text[text.index(f"\n{heading}") + 1:]
    end = section.find("\n## ")
    return section if end == -1 else section[:end]


def _prompt_steps(client, name: str) -> str:
    text = prompt_text(get_prompt(client, name, {}))
    return text[text.index("Do these steps"):text.index("Then answer")]


def _read_tool_order(names: list[str]) -> list[str]:
    read_tools = EXPECTED_TOOLS - CHANGE_TOOLS - {"get_investment_policy"}
    order = []
    for name in names:
        if name in read_tools and name not in order:
            order.append(name)
    return order


def _every_text(client) -> dict[str, str]:
    texts = {f"skill {d.name}": (d / "SKILL.md").read_text(encoding="utf-8") for d in _skill_dirs()}
    for name in sorted(TOOL_PROMPTS):
        for i, arguments in enumerate(RENDER_ARGUMENTS[name]):
            texts[f"prompt {name} #{i}"] = prompt_text(get_prompt(client, name, arguments))
    return texts


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.;:])\s+|\n+", text) if s.strip()]


class TestTextsMatchTheTools:
    """Skills and prompts restate tool facts by hand; these checks fail CI when a tool changes and its texts do not."""

    def test_no_skill_or_prompt_uses_the_price_range_as_a_level(self, mcp_client):
        banned = re.compile(r"price_q(10|50|90)|price band|price range", re.IGNORECASE)
        assert {name: banned.search(text).group(0) for name, text in _every_text(mcp_client).items() if banned.search(text)} == {}

    @pytest.mark.parametrize("skill, heading, prompt", MIRRORS, ids=[m[2] for m in MIRRORS])
    def test_skill_and_prompt_mirror_call_the_same_read_tools_in_order(self, mcp_client, skill, heading, prompt):
        section = _skill_section(skill, heading)
        steps = _prompt_steps(mcp_client, prompt)
        assert _read_tool_order(re.findall(r"`([a-z_]+)`", section)) == _read_tool_order(re.findall(r"\b([a-z_]+)\(", steps))
        for tool in re.findall(r"`([a-z_]+)`[^`\n]*?\bwith (?:a|the) ticker\b", section):
            assert f"{tool}(ticker=" in steps, f"{prompt} should call {tool} with a ticker, as skill {skill} does"

    def test_no_text_hard_codes_a_cap_that_settings_or_the_schema_set(self, mcp_client):
        found = [
            f"{where}: {sentence.strip()[:120]}"
            for where, text in _every_text(mcp_client).items() for sentence in _sentences(text)
            if any(tool in sentence for tool in SETTINGS_CAPPED_TOOLS) and HARD_CODED_CAP.search(sentence)
        ]
        assert found == []

    def test_action_values_are_the_schema_values(self, mcp_client):
        tools = {t["name"]: t["inputSchema"] for t in _result(rpc(mcp_client, "tools/list"))["tools"]}
        actions = {name: set(schema["properties"]["action"]["enum"]) for name, schema in tools.items() if "action" in schema.get("properties", {})}
        assert "change_dip_radar" in actions
        for where, text in _every_text(mcp_client).items():
            for tool, value in re.findall(r'\b([a-z_]+)\(action="([a-z_]+)"', text):
                assert value in actions.get(tool, set()), f"{where}: {tool} has no action {value}"
            if "change_dip_radar" in text:
                for value in re.findall(r"`action` ([a-z_]+)", text):
                    assert value in actions["change_dip_radar"], f"{where}: change_dip_radar has no action {value}"

    def test_extending_a_dip_radar_monitor_is_spelled_as_action_start(self, mcp_client):
        found = [
            f"{where}: {sentence.strip()[:120]}"
            for where, text in _every_text(mcp_client).items() for sentence in _sentences(text)
            if "change_dip_radar" in sentence and re.search(r"\bextend(?:s|ed|ing)?\b", sentence) and "start" not in sentence
        ]
        assert found == []


class TestPlaybookTextAlignment:
    """Rules that skills, prompts and the server instructions restate must stay the same in each."""

    ACCOUNT_CHECKED = ("sell-or-trim", "what-to-buy", "news-buy-ideas", "watch-for-a-bottom")
    DISCOVERY_TOOLS = ("find_candidates", "screen_universe", "get_watchlist")

    def test_the_dip_radar_suggestion_rule_is_in_the_ground_rules_and_the_instructions(self):
        from mcp_server.prompts.shared import GROUND_RULES
        from mcp_server.server import server
        for text in (server.instructions, GROUND_RULES):
            assert "still falling" in text and "Dip Radar" in text

    def test_every_pretrade_check_buy_or_sell_in_a_playbook_names_the_account(self, mcp_client):
        found = [
            f"{where}: {line.strip()[:100]}"
            for where, text in _every_text(mcp_client).items()
            if where.split()[1] in (*self.ACCOUNT_CHECKED, "sell_or_trim", "news_buy_ideas", "dip_radar_follow_up", "watch_for_a_bottom")
            for line in text.split("\n")
            if re.search(r"pretrade_check\(|(?:call|with) `pretrade_check`", line) and re.search(r"\b(buy|sell)\b", line) and "account" not in line
        ]
        assert found == []

    def test_dash_menu_checks_closed_before_showing_the_menu(self):
        text = (skills.SKILLS_DIR / "dash-menu" / "SKILL.md").read_text(encoding="utf-8")
        step = next(line for line in text.split("\n") if line.startswith("3. "))
        assert step.index("`closed`") < step.index("`menu`")

    def test_no_text_gives_get_ticker_snapshot_a_quality_grade(self, mcp_client):
        found = [
            f"{where}: {sentence.strip()[:120]}"
            for where, text in _every_text(mcp_client).items() for sentence in _sentences(text)
            if "get_ticker_snapshot" in sentence and re.search(r"quality grade|\bgrade\b", sentence)
            and not any(tool in sentence for tool in self.DISCOVERY_TOOLS) and "discovery" not in sentence
        ]
        assert found == []

    def test_deploy_cash_and_what_to_buy_share_the_watchlist_research_and_dip_radar_steps(self, mcp_client):
        steps = prompt_text(get_prompt(mcp_client, "deploy_cash", {"amount": "100"}))
        skill = (skills.SKILLS_DIR / "what-to-buy" / "SKILL.md").read_text(encoding="utf-8")
        for needle in ("split_suspect", "research_tickers", "Dip Radar"):
            assert needle in steps and needle in skill, needle

    def test_clean_up_targets_says_a_compact_row_without_targets_has_none(self, mcp_client):
        text = prompt_text(get_prompt(mcp_client, "clean_up_targets", {}))
        assert "get_holdings or get_watchlist row without position_targets" in text
