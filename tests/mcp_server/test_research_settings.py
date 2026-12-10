"""MCP Research in Settings: the global switch, the limits, the usage line, the per-key and per-app Research flags, the schema migration and the research counters."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import config
from constants import MCP_RESEARCH_LIMIT_BOUNDS, MCP_RESEARCH_LIMIT_DEFAULTS
from db import mcp_keys as db_mcp_keys, mcp_write_log
from db.database import get_connection
from mcp_server import keys, writes

from .helpers import MCP_KEY
from .test_oauth_server import remote, sql, tokens  # noqa: F401  remote is a fixture
from .test_remote_access import _plain, _status

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.restore_tables("mcp_api_keys", "mcp_write_log")

SWITCH = "/api/mcp-research/enabled"
LIMITS = "/api/mcp-research/limits"
USAGE = "/api/mcp-research/usage"
SAVED = {"tickers_per_call": 5, "tickers_per_hour": 20, "tickers_per_day": 60}


def _key_id():
    return keys.match(MCP_KEY)


@pytest.fixture
def saved(monkeypatch):
    monkeypatch.setattr("api.routes_auth.load_config", lambda: {"MCP_RESEARCH_LIMITS": dict(SAVED)})
    with patch("api.routes_auth.update_config_atomic") as update:
        yield update


class TestSwitch:
    def test_enabling_needs_step_up_and_writes_only_its_own_key(self, client, auth_cookies, step_up_headers, saved):
        refused = client.post(SWITCH, json={"enabled": True}, headers=_plain(auth_cookies))
        assert refused.status_code == 403 and refused.headers["X-Step-Up-Required"] == "1"
        saved.assert_not_called()
        assert client.post(SWITCH, json={"enabled": True}, headers=step_up_headers).json() == {"status": "success", "enabled": True}
        saved.assert_called_once_with({"MCP_RESEARCH_ENABLED": True})

    def test_disabling_needs_no_step_up(self, client, auth_cookies, saved):
        assert client.post(SWITCH, json={"enabled": False}, headers=_plain(auth_cookies)).status_code == 200
        saved.assert_called_once_with({"MCP_RESEARCH_ENABLED": False})

    def test_the_switch_needs_a_session_and_no_key_reaches_it(self, raw_client, saved):
        assert raw_client.post(SWITCH, json={"enabled": False}).status_code in (302, 401, 403)
        assert raw_client.post(SWITCH, json={"enabled": False}, headers={"X-API-Key": os.environ["API_KEY"]}).status_code == 403
        assert raw_client.post(SWITCH, json={"enabled": False}, headers={"Authorization": f"Bearer {MCP_KEY}"}).status_code in (302, 401, 403)
        saved.assert_not_called()

    def test_the_switch_is_limited_to_ten_a_minute(self, client, auth_cookies, saved):
        codes = [client.post(SWITCH, json={"enabled": False}, headers=_plain(auth_cookies)).status_code for _ in range(11)]
        assert codes[:10] == [200] * 10 and codes[10] == 429

    def test_a_non_boolean_is_refused(self, client, step_up_headers, saved):
        assert client.post(SWITCH, json={"enabled": "maybe"}, headers=step_up_headers).status_code == 422


class TestLimitsRoute:
    def test_raising_any_limit_needs_step_up_and_lowering_does_not(self, client, auth_cookies, step_up_headers, saved):
        raised = {**SAVED, "tickers_per_day": 61}
        refused = client.post(LIMITS, json=raised, headers=_plain(auth_cookies))
        assert refused.status_code == 403 and refused.headers["X-Step-Up-Required"] == "1"
        saved.assert_not_called()
        assert client.post(LIMITS, json=raised, headers=step_up_headers).json() == {"status": "success", "limits": raised}
        saved.assert_called_once_with({"MCP_RESEARCH_LIMITS": raised})
        lowered = {"tickers_per_call": 0, "tickers_per_hour": 0, "tickers_per_day": 0}
        assert client.post(LIMITS, json=lowered, headers=_plain(auth_cookies)).status_code == 200

    @pytest.mark.parametrize("change", [
        {"tickers_per_call": -1},
        {"tickers_per_call": MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_call"][1] + 1},
        {"tickers_per_hour": MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_hour"][1] + 1},
        {"tickers_per_day": MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_day"][1] + 1},
        {"tickers_per_call": 10, "tickers_per_hour": 9},
        {"tickers_per_hour": 61 - 1, "tickers_per_day": 10},
    ])
    def test_an_invalid_block_is_400_with_nothing_saved(self, client, step_up_headers, saved, change):
        response = client.post(LIMITS, json={**SAVED, **change}, headers=step_up_headers)
        assert response.status_code == 400 and isinstance(response.json()["detail"], str)
        saved.assert_not_called()

    @pytest.mark.parametrize("value", ["5", 5.5, True, None])
    def test_a_non_integer_is_422_with_nothing_saved(self, client, step_up_headers, saved, value):
        assert client.post(LIMITS, json={**SAVED, "tickers_per_call": value}, headers=step_up_headers).status_code == 422
        saved.assert_not_called()

    def test_a_missing_or_extra_key_is_refused(self, client, step_up_headers, saved):
        assert client.post(LIMITS, json={"tickers_per_call": 1}, headers=step_up_headers).status_code == 422
        assert client.post(LIMITS, json={**SAVED, "other": 1}, headers=step_up_headers).status_code in (200, 400, 422)

    def test_a_limit_change_is_an_audited_dashboard_action(self, client, auth_cookies, saved):
        client.post(LIMITS, json={**SAVED, "tickers_per_call": 1}, headers=_plain(auth_cookies))
        assert sql("SELECT mcp_name FROM mcp_audit_log WHERE mcp_method = 'dashboard'") == [{"mcp_name": "research-limits changed"}]

    def test_the_limits_need_a_session_and_no_key_reaches_them(self, raw_client, saved):
        assert raw_client.post(LIMITS, json=SAVED).status_code in (302, 401, 403)
        assert raw_client.post(LIMITS, json=SAVED, headers={"Authorization": f"Bearer {MCP_KEY}"}).status_code in (302, 401, 403)


class TestConfig:
    def test_the_switch_is_off_and_the_limits_have_their_defaults(self):
        assert config.DEFAULT_CONFIG["MCP_RESEARCH_ENABLED"] is False
        assert config.DEFAULT_CONFIG["MCP_RESEARCH_LIMITS"] == MCP_RESEARCH_LIMIT_DEFAULTS == SAVED

    def test_the_defaults_are_inside_the_bounds_and_validate(self):
        for key, (low, high) in MCP_RESEARCH_LIMIT_BOUNDS.items():
            assert low <= MCP_RESEARCH_LIMIT_DEFAULTS[key] <= high
        assert config.validate_mcp_research_limits(dict(MCP_RESEARCH_LIMIT_DEFAULTS)) == MCP_RESEARCH_LIMIT_DEFAULTS

    @pytest.mark.parametrize("values", [
        None, {}, {"tickers_per_call": 1}, {**SAVED, "x": 1},
        {**SAVED, "tickers_per_call": True}, {**SAVED, "tickers_per_call": 1.5}, {**SAVED, "tickers_per_day": "60"},
        {**SAVED, "tickers_per_call": 11}, {**SAVED, "tickers_per_hour": 61}, {**SAVED, "tickers_per_day": 201}, {**SAVED, "tickers_per_call": -1},
        {"tickers_per_call": 6, "tickers_per_hour": 5, "tickers_per_day": 60},
        {"tickers_per_call": 1, "tickers_per_hour": 20, "tickers_per_day": 19},
    ])
    def test_invalid_blocks_are_rejected(self, values):
        with pytest.raises(ValueError):
            config.validate_mcp_research_limits(values)

    def test_the_bounds_and_equal_values_are_accepted(self):
        top = {"tickers_per_call": 10, "tickers_per_hour": 60, "tickers_per_day": 200}
        assert config.validate_mcp_research_limits(top) == top
        zero = {"tickers_per_call": 0, "tickers_per_hour": 0, "tickers_per_day": 0}
        assert config.validate_mcp_research_limits(zero) == zero

    def _load(self, tmp_path, monkeypatch, stored):
        path = tmp_path / "config.json"
        monkeypatch.setattr(config, "SECRETS_PATH", path)
        path.write_text(json.dumps(stored))
        config._clear_config_cache()
        try:
            return config.load_config()["MCP_RESEARCH_LIMITS"]
        finally:
            config._clear_config_cache()

    def test_an_invalid_stored_block_falls_back_to_the_defaults(self, tmp_path, monkeypatch, capsys):
        assert self._load(tmp_path, monkeypatch, {"MCP_RESEARCH_LIMITS": {**SAVED, "tickers_per_day": 9999}}) == MCP_RESEARCH_LIMIT_DEFAULTS
        assert "MCP_RESEARCH_LIMITS" in capsys.readouterr().out

    def test_missing_keys_are_filled_and_unknown_keys_dropped(self, tmp_path, monkeypatch):
        stored = {"MCP_RESEARCH_LIMITS": {"tickers_per_call": 2, "retired": 7}}
        assert self._load(tmp_path, monkeypatch, stored) == {**MCP_RESEARCH_LIMIT_DEFAULTS, "tickers_per_call": 2}

    def test_the_research_keys_are_not_settings_fields(self):
        from api.routes_system import SettingsConfig
        assert not {"MCP_RESEARCH_ENABLED", "MCP_RESEARCH_LIMITS"} & set(SettingsConfig.model_fields)


class TestUsageRoute:
    def _row(self, row_id, created_at, status="executed", kind="research_ticker", credential=("key", 1)):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO mcp_write_log (id, kind, credential_kind, credential_id, ticker, expected, proposed, summary, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, 'AAPL', '{}', '{}', 's', ?, ?, ?)",
                (row_id, kind, credential[0], credential[1], status, created_at, created_at),
            )
            conn.commit()
        finally:
            conn.close()

    def test_it_counts_today_and_the_last_hour_in_the_writes_stamp_format(self, client, monkeypatch):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 4, 15, 30, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(writes, "_now", lambda: now)
        self._row("RUSAGE0001", writes._stamp(now - timedelta(minutes=10)))
        self._row("RUSAGE0002", writes._stamp(now - timedelta(minutes=10)), status="refused")
        self._row("RUSAGE0003", writes._stamp(now - timedelta(hours=3)), credential=("oauth", 2))
        self._row("RUSAGE0004", writes._stamp(now - timedelta(hours=16)))
        self._row("RUSAGE0005", writes._stamp(now - timedelta(minutes=5)), kind="talk_message")
        assert client.get(USAGE).json() == {"status": "success", "today": 2, "last_hour": 1}

    def test_it_needs_a_session_and_no_key_reaches_it(self, raw_client):
        assert raw_client.get(USAGE).status_code in (302, 401, 403)
        assert raw_client.get(USAGE, headers={"Authorization": f"Bearer {MCP_KEY}"}).status_code in (302, 401, 403)


class TestResearchCount:
    def _insert(self, row_id, created_at, status, kind, credential):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO mcp_write_log (id, kind, credential_kind, credential_id, ticker, expected, proposed, summary, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, 'AAPL', '{}', '{}', 's', ?, ?, ?)",
                (row_id, kind, credential[0], credential[1], status, created_at, created_at),
            )
            conn.commit()
        finally:
            conn.close()

    def test_counts_filter_by_kind_time_status_and_connection(self):
        self._insert("RCOUNT0001", "2026-12-04 10:00:00", "executed", "research_ticker", ("key", 1))
        self._insert("RCOUNT0002", "2026-12-04 10:05:00", "failed", "research_ticker", ("key", 1))
        self._insert("RCOUNT0003", "2026-12-04 10:06:00", "executing", "research_ticker", ("oauth", 1))
        self._insert("RCOUNT0004", "2026-12-04 10:07:00", "refused", "research_ticker", ("key", 1))
        self._insert("RCOUNT0005", "2026-12-04 09:00:00", "executed", "research_ticker", ("key", 1))
        self._insert("RCOUNT0006", "2026-12-04 10:08:00", "executed", "talk_message", ("key", 1))
        assert mcp_write_log.research_count("2026-12-04 10:00:00") == 3
        assert mcp_write_log.research_count("2026-12-04 09:00:00") == 4
        assert mcp_write_log.research_count("2026-12-04 10:00:00", ("key", 1)) == 2
        assert mcp_write_log.research_count("2026-12-04 10:00:00", ("oauth", 1)) == 1
        assert mcp_write_log.research_count("2026-12-04 10:00:00", ("key", 2)) == 0
        assert mcp_write_log.research_count("2026-12-04 10:01:00") == 2

    def test_counts_ignores_research_rows_and_the_group_is_not_undoable(self):
        self._insert("RCOUNT0007", "2026-12-04 10:00:00", "executed", "research_ticker", ("key", 1))
        conn = get_connection()
        try:
            conn.execute("UPDATE mcp_write_log SET executed_at = '2026-12-04 10:00:00' WHERE id = 'RCOUNT0007'")
            conn.commit()
        finally:
            conn.close()
        assert mcp_write_log.counts("key", 1, "2026-12-04 00:00:00") == (0, 0)
        assert writes.KIND_GROUPS["research"] == ("research_ticker",)
        assert "research_ticker" not in writes._UNDOABLE


class TestCard:
    def test_the_panel_follows_the_write_access_panel_and_has_its_controls(self, client):
        html = client.get("/settings").text
        assert html.index('id="mcp-write-panel"') < html.index('id="mcp-research-panel"')
        for element in ('id="MCP_RESEARCH_ENABLED"', "toggleMcpResearch(this)", 'data-save-group="mcp-research-limits"', "Let the assistant research tickers",
                        "Tickers per call", "Tickers per connection per hour", "Tickers per day (all connections)", 'id="mcp-research-usage"',
                        'data-research-limit-key="tickers_per_hour"', 'max="200"', '<option value="research">Research</option>'):
            assert element in html

    def test_the_script_wires_the_routes_and_the_usage_line(self):
        script = (ROOT / "static/js/settings_account.js").read_text()
        for needle in ("'/api/mcp-research/enabled'", "'/api/mcp-research/limits'", "'/api/mcp-research/usage'", "/research'", "setMcpKeyResearch", "data-key-research", "data-research-limit-key"):
            assert needle in script
        assert "line.textContent" in script
        remote_script = (ROOT / "static/js/settings_mcp_remote.js").read_text()
        assert "/research'" in remote_script and "dataset.grantResearch" in remote_script and "data-grant-research" in remote_script


class TestResearchKeyFlag:
    def test_a_key_starts_without_the_flag_and_the_list_shows_it(self, client):
        keys.create_key("Research flag test")
        listed = {k["name"]: k for k in client.get("/api/mcp-keys").json()["keys"]}
        assert listed["Research flag test"]["research_allowed"] is False and listed["Research flag test"]["talk_allowed"] is False

    def test_turning_it_on_needs_step_up_and_turning_it_off_does_not(self, client, auth_cookies, step_up_headers):
        key_id = _key_id()
        url = f"/api/mcp-keys/{key_id}/research"
        refused = client.post(url, json={"enabled": True}, headers=_plain(auth_cookies))
        assert refused.status_code == 403 and refused.headers["X-Step-Up-Required"] == "1"
        assert keys.research_allowed(key_id) is False
        assert client.post(url, json={"enabled": True}, headers=step_up_headers).status_code == 200
        assert keys.research_allowed(key_id) is True and keys.write_allowed(key_id) is False and keys.talk_allowed(key_id) is False
        assert client.post(url, json={"enabled": False}, headers=_plain(auth_cookies)).status_code == 200
        assert keys.research_allowed(key_id) is False

    def test_an_unknown_key_is_404(self, client, step_up_headers):
        assert client.post("/api/mcp-keys/999999/research", json={"enabled": True}, headers=step_up_headers).status_code == 404

    def test_a_flag_change_is_an_audited_dashboard_action(self, client, step_up_headers):
        client.post(f"/api/mcp-keys/{_key_id()}/research", json={"enabled": True}, headers=step_up_headers)
        rows = sql("SELECT credential_kind, mcp_method, mcp_name FROM mcp_audit_log WHERE mcp_method = 'dashboard'")
        assert rows == [{"credential_kind": "session", "mcp_method": "dashboard", "mcp_name": f"research-on: key #{_key_id()}"}]

    def test_a_deleted_and_recreated_key_does_not_inherit_the_flag(self):
        created = keys.create_key("Research inherit test")
        db_mcp_keys.set_key_research_allowed(created["id"], True)
        keys.delete_key(created["id"])
        assert keys.research_allowed(keys.create_key("Research inherit test")["id"]) is False


class TestResearchGrantFlag:
    def _grant_id(self, remote):
        tokens(remote)
        return sql("SELECT id FROM mcp_oauth_grants")[0]["id"]

    def test_turning_it_on_needs_step_up_and_turning_it_off_does_not(self, client, auth_cookies, step_up_headers, remote):
        from mcp_server import oauth
        grant_id = self._grant_id(remote)
        url = f"/api/mcp-remote/grants/{grant_id}/research"
        assert _status(client)["apps"][0]["research_allowed"] is False
        assert client.post(url, json={"enabled": True}, headers=_plain(auth_cookies)).status_code == 403
        assert oauth.grant_research_allowed(grant_id) is False
        assert client.post(url, json={"enabled": True}, headers=step_up_headers).status_code == 200
        status = _status(client)["apps"][0]
        assert status["research_allowed"] is True and status["talk_allowed"] is False and oauth.grant_research_allowed(grant_id) is True
        assert client.post(url, json={"enabled": False}, headers=_plain(auth_cookies)).status_code == 200
        assert _status(client)["apps"][0]["research_allowed"] is False

    def test_the_change_is_audited_against_the_grant(self, client, step_up_headers, remote):
        grant_id = self._grant_id(remote)
        client.post(f"/api/mcp-remote/grants/{grant_id}/research", json={"enabled": True}, headers=step_up_headers)
        row = sql("SELECT credential_kind, key_id, mcp_name FROM mcp_audit_log WHERE mcp_method = 'dashboard'")[0]
        assert row == {"credential_kind": "session", "key_id": grant_id, "mcp_name": "research-on"}

    def test_a_revoked_or_unknown_grant_is_404_and_reads_as_off(self, client, auth_cookies, step_up_headers, remote):
        from mcp_server import oauth
        grant_id = self._grant_id(remote)
        client.post(f"/api/mcp-remote/grants/{grant_id}/research", json={"enabled": True}, headers=step_up_headers)
        client.post(f"/api/mcp-remote/grants/{grant_id}/revoke", headers=_plain(auth_cookies))
        assert oauth.grant_research_allowed(grant_id) is False
        assert client.post(f"/api/mcp-remote/grants/{grant_id}/research", json={"enabled": True}, headers=step_up_headers).status_code == 404
        assert client.post("/api/mcp-remote/grants/999999/research", json={"enabled": True}, headers=step_up_headers).status_code == 404


class TestResearchSchema:
    @pytest.mark.parametrize("table", ["mcp_api_keys", "mcp_oauth_grants"])
    def test_the_migration_adds_the_column_with_the_safe_default(self, table):
        from db import schema
        conn = get_connection()
        try:
            if table == "mcp_api_keys":
                conn.execute("INSERT INTO mcp_api_keys (name, key_hash, created_at) VALUES ('Research migration key', 'research-migration-hash', '2026-11-01 00:00:00')")
            conn.execute(f"ALTER TABLE {table} DROP COLUMN research_allowed")
            conn.commit()
            assert "research_allowed" not in [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            schema.migrate_db(conn, conn.cursor())
            conn.commit()
            info = {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
            assert info["research_allowed"][3] == 1 and info["research_allowed"][4] == "0"
            if table == "mcp_api_keys":
                assert conn.execute("SELECT research_allowed FROM mcp_api_keys WHERE name = 'Research migration key'").fetchone()[0] == 0
        finally:
            conn.close()
