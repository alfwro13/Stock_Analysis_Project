"""MCP-24: the MCP problem log (tool errors, behind answers, missing entries), its merge rule, capture off the event loop and the read route."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from constants import MCP_PROBLEM_BODY_MAX_BYTES, MCP_PROBLEM_ROWS, MCP_PROBLEM_TEXT_MAX_CHARS
from db import mcp_keys as db_mcp_keys
from db import mcp_problems
from db.database import get_connection
from mcp_server import audit, problems

from .helpers import EXPECTED_TOOLS, call, rpc
from .test_remote_access import _plain

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
URL = "/api/mcp-problems"

pytestmark = pytest.mark.usefixtures("problem_writer")


def rows():
    audit._executor.submit(lambda: None).result()  # the writer thread is single, so this waits for every queued write
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_problem_log ORDER BY id")]
    finally:
        conn.close()


def answer(result=None, **extra):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result, **extra}).encode()


def failure(text):
    return answer({"content": [{"type": "text", "text": text}], "isError": True})


def enveloped(status="current", reason=None, missing=(), structured=True):
    envelope = {"freshness": {"status": status, "reason": reason}, "missing": list(missing), "data": {"secret": "DATA-VALUE"}}
    if structured:
        return answer({"content": [{"type": "text", "text": "ignored"}], "structuredContent": envelope, "isError": False})
    return answer({"content": [{"type": "text", "text": json.dumps(envelope)}], "isError": False})


def current_key_id():
    return next(row["id"] for row in db_mcp_keys.list_keys() if row["name"] == "Test key")


class TestParse:
    def test_our_own_tool_error_text_is_kept_without_the_sdk_prefix(self):
        body = failure("Error executing tool get_holdings: Unknown account. Valid values: all.")
        assert problems.parse(body, "get_holdings") == [("tool_error", "Unknown account. Valid values: all.")]

    def test_a_validation_error_is_a_fixed_text_and_never_echoes_the_value(self):
        body = failure("Error executing tool get_news: 1 validation error for get_newsArguments\nlimit\n  Input should be a valid integer [input_value='SECRET-ARG']")
        assert problems.parse(body, "get_news") == [("tool_error", "Invalid arguments")]

    @pytest.mark.parametrize("text", ["Error executing tool get_news", "Error executing tool get_news: Error executing tool get_article", ""])
    def test_a_crash_is_a_fixed_text(self, text):
        assert problems.parse(failure(text), "get_news") == [("tool_error", "Unexpected error")]

    def test_an_unknown_tool_name_is_not_stored(self):
        assert problems.parse(failure("Unknown tool: SECRET-NAME"), "SECRET-NAME") == [("tool_error", "Unknown tool")]

    def test_an_unknown_tool_is_stored_under_a_fixed_name_not_the_callers(self):
        problems._store("key", 1, "SECRET-NAME", failure("Unknown tool: SECRET-NAME"), datetime.now(timezone.utc))
        rows = mcp_problems.recent(10)
        assert [(r["tool"], r["text"]) for r in rows] == [(problems.UNKNOWN_TOOL_NAME, "Unknown tool")]
        assert "SECRET-NAME" not in json.dumps(rows)

    def test_a_behind_answer_stores_the_reason(self):
        body = enveloped("behind", "Prices are 2 hours old while NYSE is open")
        assert problems.parse(body, "get_holdings") == [("behind", "Prices are 2 hours old while NYSE is open")]

    def test_every_missing_entry_is_one_problem_and_repeats_in_one_answer_count_once(self):
        body = enveloped("market_closed", missing=["No price for A", "No price for B", "No price for A"])
        assert problems.parse(body, "get_holdings") == [("missing", "No price for A"), ("missing", "No price for B")]

    def test_expected_entries_are_never_a_problem(self):
        envelope = {"freshness": {"status": "current", "reason": None}, "missing": ["Gap"], "expected": ["Recent listing"], "data": {}}
        body = answer({"content": [{"type": "text", "text": "ignored"}], "structuredContent": envelope, "isError": False})
        assert problems.parse(body, "get_holdings") == [("missing", "Gap")]

    def test_the_envelope_is_read_from_the_text_when_there_is_no_structured_content(self):
        body = enveloped("behind", "Old", missing=["Gap"], structured=False)
        assert problems.parse(body, "get_holdings") == [("behind", "Old"), ("missing", "Gap")]

    def test_current_and_market_closed_answers_are_not_problems(self):
        assert problems.parse(enveloped("current"), "t") == []
        assert problems.parse(enveloped("market_closed"), "t") == []

    def test_no_data_value_is_ever_returned(self):
        found = problems.parse(enveloped("behind", "Old", missing=["Gap"]), "t")
        assert "DATA-VALUE" not in json.dumps(found)

    def test_text_is_cleaned_and_clipped(self):
        found = problems.parse(enveloped(missing=["a\nb  " + "x" * 2000]), "t")
        assert len(found[0][1]) == MCP_PROBLEM_TEXT_MAX_CHARS and "\n" not in found[0][1] and found[0][1].startswith("a b ")

    @pytest.mark.parametrize("body", [answer(None, error={"code": -32602}), b'{"jsonrpc":"2.0","id":1,"error":{"code":-1}}', b"[]", answer({"content": []})])
    def test_answers_without_a_readable_result_are_no_problem(self, body):
        assert problems.parse(body, "t") == []

    def test_unreadable_bytes_raise_for_the_caller_to_ignore(self):
        with pytest.raises(ValueError):
            problems.parse(b"{not json", "t")


class TestStore:
    def test_an_unreadable_body_is_ignored_with_a_debug_log(self, caplog):
        with caplog.at_level("DEBUG", logger="mcp_server.problems"):
            problems._store("key", 1, "get_accounts", b"\xff{", NOW)
        assert rows() == [] and "problem log" in caplog.text

    def test_rows_are_recorded_with_the_clean_tool_name(self):
        problems._store("key", 1, "get_accounts", enveloped(missing=["Gap"]), NOW)
        assert [(r["credential_kind"], r["credential_id"], r["tool"], r["kind"], r["text"], r["count"]) for r in rows()] == [("key", 1, "get_accounts", "missing", "Gap", 1)]


class TestCapture:
    def test_no_credential_no_tool_or_an_empty_body_is_skipped(self, monkeypatch):
        submitted = []
        monkeypatch.setattr(audit, "submit_task", lambda *a: submitted.append(a))
        body = enveloped(missing=["Gap"])
        problems.capture(None, None, "get_accounts", body)
        problems.capture("key", None, "get_accounts", body)
        problems.capture("key", 1, None, body)
        problems.capture("key", 1, "get_accounts", b"")
        assert submitted == []

    def test_a_body_over_the_cap_is_skipped(self, monkeypatch):
        submitted = []
        monkeypatch.setattr(audit, "submit_task", lambda *a: submitted.append(a))
        problems.capture("key", 1, "get_accounts", b"x" * (MCP_PROBLEM_BODY_MAX_BYTES + 1))
        assert submitted == []
        problems.capture("key", 1, "get_accounts", b"x" * MCP_PROBLEM_BODY_MAX_BYTES)
        assert len(submitted) == 1

    def test_a_full_audit_queue_drops_the_problem_not_the_request(self, monkeypatch):
        monkeypatch.setattr(audit, "_pending", 10_000)
        problems.capture("key", 1, "get_accounts", enveloped(missing=["Gap"]))
        monkeypatch.setattr(audit, "_pending", 0)
        assert rows() == []


class TestThroughTheTransport:
    def test_a_tool_error_is_recorded_for_the_calling_key(self, mcp_client):
        assert call(mcp_client, "get_holdings", {"account": "SECRET-SCOPE"}).json()["result"]["isError"] is True
        (row,) = rows()
        assert (row["credential_kind"], row["credential_id"], row["tool"], row["kind"], row["count"]) == ("key", current_key_id(), "get_holdings", "tool_error", 1)
        assert "SECRET-SCOPE" not in json.dumps(row)

    def test_a_validation_error_never_stores_the_argument_value(self, mcp_client):
        assert call(mcp_client, "get_news", {"limit": "SECRET-LIMIT"}).json()["result"]["isError"] is True
        (row,) = rows()
        assert (row["kind"], row["text"]) == ("tool_error", "Invalid arguments: limit must be a whole number from 1 to 50.")
        assert "SECRET-LIMIT" not in json.dumps(row)

    def test_a_missing_entry_is_recorded(self, mcp_client, monkeypatch):
        monkeypatch.setattr("mcp_server.freshness.pending", lambda key: None)
        data = call(mcp_client, "get_heat_index").json()["result"]["structuredContent"]
        assert data["missing"]
        assert {r["text"] for r in rows() if r["kind"] == "missing"} == set(data["missing"])

    def test_the_same_error_twice_is_one_row_with_a_count(self, mcp_client):
        for _ in range(2):
            call(mcp_client, "get_holdings", {"account": "nope"})
        (row,) = rows()
        assert row["count"] == 2

    def test_only_tool_calls_are_read(self, mcp_client):
        rpc(mcp_client, "tools/list")
        rpc(mcp_client, "prompts/list")
        assert rows() == []

    def test_a_request_without_a_credential_records_nothing(self, mcp_client):
        assert call(mcp_client, "get_holdings", {"account": "nope"}, key="wrong-key").status_code == 401
        assert rows() == []

    def test_an_oversized_answer_is_not_read(self, mcp_client, monkeypatch):
        monkeypatch.setattr("mcp_server.transport.MCP_PROBLEM_BODY_MAX_BYTES", 10)
        assert call(mcp_client, "get_holdings", {"account": "nope"}).status_code == 200
        assert rows() == []

    def test_a_parse_failure_does_not_break_the_request(self, mcp_client, monkeypatch):
        monkeypatch.setattr(problems, "parse", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        assert call(mcp_client, "get_holdings", {"account": "nope"}).status_code == 200
        assert rows() == []

    def test_the_answer_is_parsed_and_written_on_the_audit_thread_not_the_caller(self, mcp_client, monkeypatch):
        threads = []
        real = problems.parse

        def spy(body, tool):
            threads.append(threading.current_thread().name)
            return real(body, tool)

        monkeypatch.setattr(problems, "parse", spy)
        call(mcp_client, "get_holdings", {"account": "nope"})
        assert len(rows()) == 1
        assert threads and all(t.startswith("mcp-audit") for t in threads)


class TestDatabaseMerge:
    def record(self, at, text="Gap", credential=("key", 1), tool="get_accounts", kind="missing", window=3600):
        return mcp_problems.record(credential[0], credential[1], tool, kind, text, at, window)

    def test_record_returns_the_rows_running_count(self):
        assert [self.record(NOW + timedelta(minutes=m)) for m in (0, 1, 2)] == [1, 2, 3]
        assert self.record(NOW + timedelta(hours=5)) == 1

    def test_a_merge_without_text_matching_takes_the_newest_text(self):
        mcp_problems.record("key", 1, "get_accounts", "missing", "old", NOW, 3600, merge_on_text=False)
        assert mcp_problems.record("key", 1, "get_accounts", "missing", "new", NOW + timedelta(minutes=1), 3600, merge_on_text=False) == 2
        (row,) = rows()
        assert row["text"] == "new"

    def test_the_same_problem_inside_the_window_is_one_row(self):
        self.record(NOW)
        self.record(NOW + timedelta(minutes=59))
        (row,) = rows()
        assert row["count"] == 2 and row["first_seen"] == "2026-11-29 12:00:00" and row["last_seen"] == "2026-11-29 12:59:00"

    def test_the_window_slides_with_the_last_sighting(self):
        for minutes in (0, 50, 100):
            self.record(NOW + timedelta(minutes=minutes))
        (row,) = rows()
        assert row["count"] == 3

    def test_after_the_window_it_is_a_new_row(self):
        self.record(NOW)
        self.record(NOW + timedelta(hours=1, seconds=1))
        assert [r["count"] for r in rows()] == [1, 1]

    @pytest.mark.parametrize("change", [{"text": "Other"}, {"credential": ("key", 2)}, {"credential": ("oauth", 1)}, {"tool": "get_heat_index"}, {"kind": "behind"}])
    def test_any_difference_in_the_merge_key_is_a_new_row(self, change):
        self.record(NOW)
        self.record(NOW + timedelta(minutes=1), **change)
        assert len(rows()) == 2

    def test_a_returning_problem_counts_into_the_newest_row(self):
        self.record(NOW)
        self.record(NOW + timedelta(hours=2))
        self.record(NOW + timedelta(hours=2, minutes=5))
        assert [r["count"] for r in rows()] == [1, 2]

    def test_concurrent_sightings_of_one_problem_all_count(self):
        self.record(NOW)
        with ThreadPoolExecutor(max_workers=8) as pool:
            for future in [pool.submit(self.record, NOW + timedelta(seconds=i)) for i in range(1, 201)]:
                future.result()
        (row,) = rows()
        assert row["count"] == 201

    def test_recent_filters_orders_and_limits(self):
        self.record(NOW, "A", tool="get_accounts", kind="missing")
        self.record(NOW + timedelta(minutes=1), "B", tool="get_heat_index", kind="behind", credential=("oauth", 3))
        self.record(NOW + timedelta(minutes=2), "C", tool="get_accounts", kind="tool_error")
        assert [r["text"] for r in mcp_problems.recent(10)] == ["C", "B", "A"]
        assert [r["text"] for r in mcp_problems.recent(2)] == ["C", "B"]
        assert [r["text"] for r in mcp_problems.recent(10, kinds=["missing", "behind"])] == ["B", "A"]
        assert [r["text"] for r in mcp_problems.recent(10, tool="get_accounts")] == ["C", "A"]
        assert [r["text"] for r in mcp_problems.recent(10, credential=("oauth", 3))] == ["B"]
        assert mcp_problems.tools() == ["get_accounts", "get_heat_index"]
        assert mcp_problems.credentials() == [("key", 1), ("oauth", 3)]

    def test_prune_removes_rows_last_seen_before_the_cutoff(self):
        self.record(NOW - timedelta(days=100), "Old")
        self.record(NOW, "New")
        assert mcp_problems.prune_older_than("2026-10-01 00:00:00") == 1
        assert [r["text"] for r in rows()] == ["New"]


def stamp(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


def seed(text, **kwargs):
    mcp_problems.record(kwargs.pop("credential_kind", "key"), kwargs.pop("credential_id", current_key_id()), kwargs.pop("tool", "get_accounts"), kwargs.pop("kind", "missing"), text, kwargs.pop("at", stamp()), 3600)


class TestReadRoute:
    def listed(self, client, auth_cookies, query=""):
        response = client.get(f"{URL}{query}", headers=_plain(auth_cookies))
        assert response.status_code == 200, response.text
        return response.json()

    def test_it_needs_a_login(self, raw_client):
        assert raw_client.get(URL).status_code in (302, 401, 403)

    def test_the_contract(self, client, auth_cookies):
        seed("Gap", at=stamp(minutes=-5))
        seed("Late", tool="get_heat_index", kind="behind", at=stamp())
        payload = self.listed(client, auth_cookies)
        assert set(payload) == {"status", "problems", "tools", "connections", "limit", "reports_per_hour"}
        assert payload["status"] == "success" and payload["limit"] == MCP_PROBLEM_ROWS
        assert [p["text"] for p in payload["problems"]] == ["Late", "Gap"]
        first = payload["problems"][0]
        assert set(first) == {"id", "first_seen", "last_seen", "count", "connection", "tool", "kind", "text", "ticker", "field", "status", "resolution", "resolved_at"}
        assert first["connection"] == f"key #{current_key_id()} (Test key)" and first["count"] == 1
        assert first["kind"] == "behind" and first["tool"] == "get_heat_index"
        assert first["last_seen"].endswith("Z") and "T" in first["last_seen"] and first["first_seen"].endswith("Z")
        assert payload["tools"] == ["get_accounts", "get_heat_index"]
        assert payload["connections"] == [{"value": f"key:{current_key_id()}", "label": f"key #{current_key_id()} (Test key)"}]

    def test_connection_labels_for_deleted_keys_and_remote_grants(self, client, auth_cookies):
        seed("A", credential_id=9999)
        seed("B", credential_kind="oauth", credential_id=4)
        labels = {c["value"]: c["label"] for c in self.listed(client, auth_cookies)["connections"]}
        assert labels["key:9999"] == "key #9999 (deleted)" and labels["oauth:4"] == "remote grant #4"

    def test_filters(self, client, auth_cookies):
        seed("A", kind="missing")
        seed("B", kind="behind", tool="get_heat_index", credential_kind="oauth", credential_id=4)
        seed("C", kind="tool_error")
        texts = lambda q: sorted(p["text"] for p in self.listed(client, auth_cookies, q)["problems"])  # noqa: E731
        assert texts("?kind=missing&kind=behind") == ["A", "B"]
        assert texts("?kind=tool_error") == ["C"]
        assert texts("?tool=get_heat_index") == ["B"]
        assert texts("?connection=oauth:4") == ["B"]
        assert texts(f"?connection=key:{current_key_id()}&kind=missing") == ["A"]
        assert len(self.listed(client, auth_cookies, "?limit=2")["problems"]) == 2
        assert self.listed(client, auth_cookies, "?limit=2")["limit"] == 2

    def test_an_empty_log_is_an_empty_payload(self, client, auth_cookies):
        payload = self.listed(client, auth_cookies)
        assert payload["problems"] == [] and payload["tools"] == [] and payload["connections"] == []

    @pytest.mark.parametrize("query", ["?kind=nope", "?kind=missing&kind=bogus", "?tool=not_a_tool", "?tool=" + "x" * 64])
    def test_an_unknown_kind_or_tool_is_400(self, client, auth_cookies, query):
        assert client.get(f"{URL}{query}", headers=_plain(auth_cookies)).status_code == 400

    @pytest.mark.parametrize("query", [f"?limit={MCP_PROBLEM_ROWS + 1}", "?limit=0", "?limit=x", "?connection=dashboard:1", "?connection=key:abc", "?connection=key:1234567890", "?tool=" + "x" * 65])
    def test_out_of_bounds_values_are_422(self, client, auth_cookies, query):
        assert client.get(f"{URL}{query}", headers=_plain(auth_cookies)).status_code == 422

    def test_every_registered_tool_name_is_accepted(self, client, auth_cookies):
        assert problems.registered_tools() == EXPECTED_TOOLS
        for tool in sorted(EXPECTED_TOOLS):
            assert client.get(f"{URL}?tool={tool}", headers=_plain(auth_cookies)).status_code == 200
