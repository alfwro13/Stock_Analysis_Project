"""MCP-26: report_data_issue (the assistant's report of suspected wrong data) and its triage columns, routes and report limit."""
import contextvars
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from constants import MCP_PROBLEM_MERGE_SECONDS, MCP_REPORT_ARG_MAX_CHARS, MCP_REPORT_FIELD_MAX_CHARS, MCP_REPORT_PART_MAX_CHARS, MCP_REPORTS_PER_HOUR_BOUNDS, MCP_REPORTS_PER_HOUR_DEFAULT
from db import mcp_problems
from db.database import get_connection
from db.schema import migrate_db
from mcp_server import caller, problems, writes

from .helpers import MCP_KEY, call, error_text, tool_data
from .test_remote_access import _plain

pytestmark = pytest.mark.restore_tables("mcp_report_log")

URL = "/api/mcp-problems"
ARGS = {"tool": "get_holdings", "observed": "price 0", "why": "get_ticker_snapshot shows 101.5"}


@pytest.fixture
def limit(monkeypatch):
    """The saved MCP_REPORTS_PER_HOUR the tool reads; the dict is mutable so a test can change it."""
    values = {"MCP_REPORTS_PER_HOUR": MCP_REPORTS_PER_HOUR_DEFAULT}
    monkeypatch.setattr("mcp_server.problems.load_config", lambda: values)
    return values


def rows():
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_problem_log ORDER BY id")]
    finally:
        conn.close()


def report_log_count():
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM mcp_report_log").fetchone()[0]
    finally:
        conn.close()


def report(client, **changes):
    return call(client, "report_data_issue", {**ARGS, **changes})


class TestTool:
    def test_a_report_is_stored_as_an_open_assistant_report_row(self, mcp_client, limit):
        data = tool_data(report(mcp_client, ticker="aapl", field="pe_ratio"))
        assert data["data"] == {"logged": True, "merged": False, "times_reported": 1, "reports_left_this_hour": MCP_REPORTS_PER_HOUR_DEFAULT - 1}
        (row,) = rows()
        assert (row["kind"], row["tool"], row["ticker"], row["field"], row["status"]) == ("assistant_report", "get_holdings", "AAPL", "pe_ratio", "open")
        assert row["text"] == "price 0 | Why: get_ticker_snapshot shows 101.5"
        assert row["count"] == 1 and row["credential_kind"] == "key" and row["resolution"] is None and row["resolved_at"] is None

    def test_ticker_and_field_are_optional_and_stored_as_null(self, mcp_client, limit):
        tool_data(report(mcp_client))
        (row,) = rows()
        assert row["ticker"] is None and row["field"] is None

    def test_observed_and_why_are_cleaned_to_one_line_and_clipped(self, mcp_client, limit):
        tool_data(report(mcp_client, observed="a\nb\x1b[31m" + "x" * 2000, why="y" * 2000, field="f" * 64))
        (row,) = rows()
        observed, why = row["text"].split(" | Why: ")
        assert "\n" not in row["text"] and "\x1b" not in row["text"]
        assert len(observed) == MCP_REPORT_PART_MAX_CHARS and len(why) == MCP_REPORT_PART_MAX_CHARS
        assert len(row["field"]) <= MCP_REPORT_FIELD_MAX_CHARS

    def test_an_unregistered_tool_is_refused_and_nothing_is_stored(self, mcp_client, limit):
        assert error_text(report(mcp_client, tool="not_a_tool")) == problems.REPORT_UNKNOWN_TOOL
        assert rows() == []

    @pytest.mark.parametrize("ticker", ["BAD TICKER", "A;B", "../x"])
    def test_a_bad_ticker_is_refused(self, mcp_client, limit, ticker):
        assert report(mcp_client, ticker=ticker).json()["result"]["isError"] is True
        assert rows() == []

    @pytest.mark.parametrize("changes", [{"observed": ""}, {"why": "   "}, {"observed": "\x00\n"}])
    def test_an_empty_part_is_refused(self, mcp_client, limit, changes):
        assert error_text(report(mcp_client, **changes)) == problems.REPORT_EMPTY
        assert rows() == []

    def test_an_overlong_argument_is_refused(self, mcp_client, limit):
        assert report(mcp_client, observed="x" * (MCP_REPORT_ARG_MAX_CHARS + 1)).json()["result"]["isError"] is True
        assert rows() == []

    def test_it_works_while_mcp_write_access_is_off(self, mcp_client, limit):
        assert config.load_config().get("MCP_WRITES_ENABLED") is False
        assert tool_data(report(mcp_client))["data"]["logged"] is True
        assert len(rows()) == 1

    def test_it_writes_no_other_table(self, mcp_client, limit):
        from .helpers import table_counts
        before = table_counts()
        tool_data(report(mcp_client))
        assert table_counts() == before

    def test_the_tool_refuses_a_bad_ticker_itself_when_the_schema_lets_it_through(self, limit):
        token = caller.current.set(caller.Caller("key", 1, "192.0.2.1"))
        try:
            with pytest.raises(Exception, match="not a valid ticker"):
                problems.report("get_holdings", "BAD TICKER", None, "a", "b")
        finally:
            caller.current.reset(token)
        assert rows() == []

    def test_without_a_named_connection_it_is_refused(self, limit):
        assert caller.current.get() is None
        with pytest.raises(Exception, match="named MCP key or a Remote Access grant"):
            problems.report("get_holdings", None, None, "a", "b")
        assert rows() == []


class TestLimit:
    def test_the_cap_is_per_connection_per_hour_with_a_fixed_error(self, mcp_client, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 2
        assert tool_data(report(mcp_client, field="a"))["data"]["reports_left_this_hour"] == 1
        assert tool_data(report(mcp_client, field="b"))["data"]["reports_left_this_hour"] == 0
        refused = error_text(report(mcp_client, field="c"))
        assert refused == problems._report_limit_text(2) and "Report limit reached" in refused
        assert len(rows()) == 2

    def test_every_report_counts_towards_the_cap_whether_or_not_it_merged(self, mcp_client, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 2
        tool_data(report(mcp_client))
        second = tool_data(report(mcp_client, observed="other text"))
        assert [r["count"] for r in rows()] == [2]
        assert second["data"]["reports_left_this_hour"] == 0
        assert error_text(report(mcp_client)) == problems._report_limit_text(2)

    def test_a_long_merged_row_does_not_use_the_hours_cap(self, mcp_client, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 5
        tool_data(report(mcp_client))
        conn = get_connection()
        try:
            conn.execute("UPDATE mcp_problem_log SET count = 40")
            conn.execute("DELETE FROM mcp_report_log")
            conn.commit()
        finally:
            conn.close()
        data = tool_data(report(mcp_client))["data"]
        assert data["times_reported"] == 41 and data["reports_left_this_hour"] == 4

    def test_one_log_row_is_written_per_report_for_its_connection(self, mcp_client, limit):
        tool_data(report(mcp_client))
        tool_data(report(mcp_client))
        conn = get_connection()
        try:
            logged = [tuple(r) for r in conn.execute("SELECT credential_kind, credential_id FROM mcp_report_log")]
        finally:
            conn.close()
        assert logged == [("key", rows()[0]["credential_id"])] * 2

    def test_the_cap_is_per_connection(self, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 1
        for credential in (1, 2):
            token = caller.current.set(caller.Caller("key", credential, "192.0.2.1"))
            try:
                assert problems.report("get_holdings", None, None, "a", "b")["reports_left_this_hour"] == 0
            finally:
                caller.current.reset(token)
        token = caller.current.set(caller.Caller("key", 1, "192.0.2.1"))
        try:
            with pytest.raises(Exception, match="Report limit reached"):
                problems.report("get_holdings", None, None, "a", "b")
        finally:
            caller.current.reset(token)

    def test_a_restore_in_progress_refuses_and_writes_nothing(self, mcp_client, limit):
        with patch("scheduling.scheduler_engine.restore_in_progress", return_value=True):
            assert error_text(report(mcp_client)) == writes.RESTORING
        assert rows() == [] and report_log_count() == 0

    def test_a_restore_that_starts_after_the_early_check_refuses_inside_the_claim(self, mcp_client, limit, monkeypatch):
        monkeypatch.setattr("scheduling.scheduler_engine.restore_in_progress", lambda: False)
        monkeypatch.setattr("scheduling.scheduler_engine._restore_in_progress", True)
        assert error_text(report(mcp_client)) == writes.RESTORING
        assert rows() == [] and report_log_count() == 0

    def test_the_write_holds_a_restore_claim(self, mcp_client, limit, monkeypatch):
        import scheduling.scheduler_engine as engine
        seen = []
        real = mcp_problems.record
        monkeypatch.setattr(mcp_problems, "record", lambda *a, **k: seen.append(engine._mcp_writes) or real(*a, **k))
        tool_data(report(mcp_client))
        assert seen == [1] and engine._mcp_writes == 0

    def test_the_prune_drops_report_log_rows_older_than_the_cutoff(self, limit):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO mcp_report_log (credential_kind, credential_id, reported_at) VALUES ('key', 1, '2020-01-01 00:00:00'), ('key', 1, '2999-01-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()
        mcp_problems.prune_older_than("2021-01-01 00:00:00")
        assert report_log_count() == 1

    def test_reports_older_than_an_hour_do_not_count(self, mcp_client, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 1
        tool_data(report(mcp_client))
        conn = get_connection()
        try:
            old = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("UPDATE mcp_report_log SET reported_at = ?", (old,))
            conn.execute("UPDATE mcp_problem_log SET last_seen = ?", (old,))
            conn.commit()
        finally:
            conn.close()
        assert tool_data(report(mcp_client))["data"]["logged"] is True
        assert len(rows()) == 2

    def test_zero_turns_reports_off(self, mcp_client, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 0
        assert error_text(report(mcp_client)) == problems.REPORTS_OFF
        assert rows() == []

    def test_the_cap_of_one_connection_does_not_use_up_another(self, limit):
        limit["MCP_REPORTS_PER_HOUR"] = 1
        for credential_id in (1, 2):
            token = caller.current.set(caller.Caller("key", credential_id, "192.0.2.1"))
            try:
                assert problems.report("get_holdings", None, None, "a", "b")["logged"] is True
            finally:
                caller.current.reset(token)
        assert sorted(r["credential_id"] for r in rows()) == [1, 2]


    def test_concurrent_reports_of_one_connection_never_pass_the_cap(self, limit, monkeypatch):
        """Eight calls racing past a slow cap count would all be logged; the count and the write happen in one locked step."""
        limit["MCP_REPORTS_PER_HOUR"] = 1
        real = mcp_problems.count_since

        def slow(*args):
            used = real(*args)
            time.sleep(0.05)
            return used

        monkeypatch.setattr(mcp_problems, "count_since", slow)
        who = caller.Caller("key", 1, "192.0.2.1")

        def run(field):
            caller.current.set(who)
            try:
                return problems.report("get_holdings", None, field, "a", "b")["logged"]
            except Exception as e:
                return str(e)

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda i: contextvars.copy_context().run(run, f"f{i}"), range(8)))
        assert outcomes.count(True) == 1
        assert outcomes.count(problems._report_limit_text(1)) == 7
        assert len(rows()) == 1

    def test_the_cap_is_counted_and_the_row_written_under_the_lock(self, mcp_client, limit, monkeypatch):
        held = []
        for name in ("count_since", "record"):
            real = getattr(mcp_problems, name)
            monkeypatch.setattr(mcp_problems, name, lambda *a, _real=real, **k: held.append(problems._report_lock.locked()) or _real(*a, **k))
        tool_data(report(mcp_client))
        assert held == [True, True]


class TestMerge:
    def test_a_repeat_on_the_same_tool_ticker_and_field_merges_and_keeps_the_newest_text(self, mcp_client, limit):
        tool_data(report(mcp_client, ticker="AAPL", field="pe", observed="one"))
        second = tool_data(report(mcp_client, ticker="aapl", field="pe", observed="two", why="another reason"))
        (row,) = rows()
        assert row["count"] == 2 and row["text"] == "two | Why: another reason"
        assert second["data"]["merged"] is True and second["data"]["times_reported"] == 2

    @pytest.mark.parametrize("changes", [{"ticker": "MSFT"}, {"field": "eps"}, {"tool": "get_news"}])
    def test_any_difference_in_tool_ticker_or_field_is_a_new_row(self, mcp_client, limit, changes):
        tool_data(report(mcp_client, ticker="AAPL", field="pe"))
        tool_data(report(mcp_client, **{"ticker": "AAPL", "field": "pe", **changes}))
        assert len(rows()) == 2

    def test_a_triaged_row_is_never_counted_into_and_a_repeat_opens_a_new_row(self, mcp_client, limit):
        tool_data(report(mcp_client))
        (first,) = rows()
        assert problems.set_status(first["id"], "fixed", "pipeline fixed")
        tool_data(report(mcp_client))
        old, new = rows()
        assert (old["count"], old["status"], new["count"], new["status"]) == (1, "fixed", 1, "open")

    def test_the_merge_window_is_one_hour(self):
        assert MCP_PROBLEM_MERGE_SECONDS == 3600


class TestDatabase:
    NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

    def test_set_status_stamps_resolved_at_and_open_clears_it(self):
        mcp_problems.record("key", 1, "get_holdings", "missing", "Gap", self.NOW, 3600)
        (row,) = rows()
        assert mcp_problems.set_status(row["id"], "clarified", "note", self.NOW)
        assert [(r["status"], r["resolution"], r["resolved_at"]) for r in rows()] == [("clarified", "note", "2026-11-29 12:00:00")]
        assert mcp_problems.set_status(row["id"], "open", None, self.NOW)
        assert [(r["status"], r["resolution"], r["resolved_at"]) for r in rows()] == [("open", None, None)]

    def test_set_status_of_an_unknown_id_is_false(self):
        assert mcp_problems.set_status(987654321, "fixed", None, self.NOW) is False

    def test_recent_filters_by_status(self):
        mcp_problems.record("key", 1, "get_holdings", "missing", "A", self.NOW, 3600)
        mcp_problems.record("key", 1, "get_holdings", "missing", "B", self.NOW, 3600)
        first = rows()[0]["id"]
        mcp_problems.set_status(first, "dismissed", None, self.NOW)
        assert [r["text"] for r in mcp_problems.recent(10, statuses=["open"])] == ["B"]
        assert [r["text"] for r in mcp_problems.recent(10, statuses=["dismissed"])] == ["A"]
        assert len(mcp_problems.recent(10, statuses=["open", "dismissed"])) == 2

    def test_an_old_table_without_the_triage_columns_gains_them_and_keeps_its_rows(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE mcp_problem_log (id INTEGER PRIMARY KEY AUTOINCREMENT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, "
            "count INTEGER NOT NULL DEFAULT 1, credential_kind TEXT NOT NULL, credential_id INTEGER NOT NULL, tool TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO mcp_problem_log (first_seen, last_seen, credential_kind, credential_id, tool, kind, text) VALUES ('a', 'b', 'key', 1, 't', 'missing', 'x')")
        conn.commit()
        migrate_db(conn, conn.cursor())
        migrate_db(conn, conn.cursor())
        columns = [r["name"] for r in conn.execute("PRAGMA table_info(mcp_problem_log)")]
        for column in ("ticker", "field", "status", "resolution", "resolved_at"):
            assert column in columns
        row = conn.execute("SELECT ticker, field, status, resolution, resolved_at FROM mcp_problem_log").fetchone()
        conn.close()
        assert tuple(row) == (None, None, "open", None, None)

    def test_a_row_of_the_old_claude_report_kind_is_renamed_to_assistant_report(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE mcp_problem_log (id INTEGER PRIMARY KEY AUTOINCREMENT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, "
            "count INTEGER NOT NULL DEFAULT 1, credential_kind TEXT NOT NULL, credential_id INTEGER NOT NULL, tool TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL)"
        )
        for kind in ("claude_report", "missing"):
            conn.execute("INSERT INTO mcp_problem_log (first_seen, last_seen, credential_kind, credential_id, tool, kind, text) VALUES ('a', 'b', 'key', 1, 't', ?, 'x')", (kind,))
        conn.commit()
        migrate_db(conn, conn.cursor())
        migrate_db(conn, conn.cursor())
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM mcp_problem_log ORDER BY id")]
        conn.close()
        assert kinds == ["assistant_report", "missing"]


class TestRoutes:
    def listed(self, client, auth_cookies, query=""):
        response = client.get(f"{URL}{query}", headers=_plain(auth_cookies))
        assert response.status_code == 200, response.text
        return response.json()

    def seed(self, text="Gap", **kwargs):
        mcp_problems.record("key", 1, "get_holdings", kwargs.pop("kind", "missing"), text, datetime.now(timezone.utc), 3600, **kwargs)
        return max(r["id"] for r in rows())

    def test_the_list_carries_the_triage_fields_and_the_report_limit(self, client, auth_cookies, limit):
        self.seed("R", kind="assistant_report", ticker="AAPL", field="pe")
        payload = self.listed(client, auth_cookies)
        assert payload["reports_per_hour"] == MCP_REPORTS_PER_HOUR_DEFAULT
        (row,) = payload["problems"]
        assert (row["ticker"], row["field"], row["status"], row["resolution"], row["resolved_at"]) == ("AAPL", "pe", "open", None, None)

    def test_the_status_filter(self, client, auth_cookies):
        done, _open = self.seed("A"), self.seed("B")
        problems.set_status(done, "fixed", None)
        texts = lambda q: sorted(p["text"] for p in self.listed(client, auth_cookies, q)["problems"])  # noqa: E731
        assert texts("?status=open") == ["B"]
        assert texts("?status=fixed") == ["A"]
        assert texts("?status=open&status=fixed") == ["A", "B"]
        assert texts("") == ["A", "B"]
        assert texts("?kind=assistant_report") == []

    def test_an_unknown_status_filter_is_400(self, client, auth_cookies):
        assert client.get(f"{URL}?status=bogus", headers=_plain(auth_cookies)).status_code == 400

    def test_setting_a_status_stores_the_cleaned_resolution(self, client, auth_cookies):
        problem_id = self.seed()
        response = client.post(f"{URL}/{problem_id}/status", json={"status": "clarified", "resolution": "Explained\nin docs"}, headers=_plain(auth_cookies))
        assert response.status_code == 200 and response.json() == {"status": "success"}
        (row,) = rows()
        assert (row["status"], row["resolution"]) == ("clarified", "Explained in docs") and row["resolved_at"] is not None
        shown = self.listed(client, auth_cookies)["problems"][0]
        assert shown["status"] == "clarified" and shown["resolved_at"].endswith("Z")

    def test_an_unknown_status_is_400_and_an_unknown_id_404(self, client, auth_cookies):
        problem_id = self.seed()
        assert client.post(f"{URL}/{problem_id}/status", json={"status": "bogus"}, headers=_plain(auth_cookies)).status_code == 400
        assert client.post(f"{URL}/987654321/status", json={"status": "fixed"}, headers=_plain(auth_cookies)).status_code == 404
        assert rows()[0]["status"] == "open"

    def test_the_status_route_needs_a_session_and_csrf(self, raw_client, client, auth_cookies):
        problem_id = self.seed()
        assert raw_client.post(f"{URL}/{problem_id}/status", json={"status": "fixed"}).status_code in (302, 401, 403)
        no_csrf = {"Cookie": "; ".join(f"{k}={v}" for k, v in auth_cookies.items())}
        assert client.post(f"{URL}/{problem_id}/status", json={"status": "fixed"}, headers=no_csrf).status_code in (400, 403)
        assert rows()[0]["status"] == "open"

    def test_bulk_dismiss_closes_only_the_listed_open_rows(self, client, auth_cookies):
        """A row already triaged keeps its status and note; an unlisted open row stays open."""
        first, fixed, untouched = self.seed("A"), self.seed("B"), self.seed("C")
        problems.set_status(fixed, "fixed", "real fix")
        response = client.post(f"{URL}/dismiss", json={"ids": [first, fixed, first, 987654321], "resolution": "Audit\ntest noise"}, headers=_plain(auth_cookies))
        assert response.status_code == 200 and response.json() == {"status": "success", "dismissed": 1}
        by_id = {r["id"]: r for r in rows()}
        assert (by_id[first]["status"], by_id[first]["resolution"]) == ("dismissed", "Audit test noise") and by_id[first]["resolved_at"] is not None
        assert (by_id[fixed]["status"], by_id[fixed]["resolution"]) == ("fixed", "real fix")
        assert by_id[untouched]["status"] == "open"

    def test_bulk_dismiss_rejects_bad_id_lists(self, client, auth_cookies):
        self.seed()
        for ids in ([], [0], ["1"], list(range(1, 202))):
            assert client.post(f"{URL}/dismiss", json={"ids": ids}, headers=_plain(auth_cookies)).status_code == 422, ids
        assert rows()[0]["status"] == "open"

    def test_bulk_dismiss_needs_a_session_and_csrf(self, raw_client, client, auth_cookies):
        problem_id = self.seed()
        assert raw_client.post(f"{URL}/dismiss", json={"ids": [problem_id]}).status_code in (302, 401, 403)
        no_csrf = {"Cookie": "; ".join(f"{k}={v}" for k, v in auth_cookies.items())}
        assert client.post(f"{URL}/dismiss", json={"ids": [problem_id]}, headers=no_csrf).status_code in (400, 403)
        assert rows()[0]["status"] == "open"


class TestReportLimitRoute:
    LIMIT_URL = f"{URL}/report-limit"

    @pytest.fixture
    def saved(self, monkeypatch):
        current = {"MCP_REPORTS_PER_HOUR": 10}
        monkeypatch.setattr("api.routes_auth.load_config", lambda: dict(current))
        with patch("api.routes_auth.update_config_atomic") as update:
            yield update

    def test_raising_needs_step_up_and_saves_nothing_without_it(self, client, auth_cookies, step_up_headers, saved):
        refused = client.post(self.LIMIT_URL, json={"reports_per_hour": 11}, headers=_plain(auth_cookies))
        assert refused.status_code == 403 and refused.headers["X-Step-Up-Required"] == "1"
        saved.assert_not_called()
        allowed = client.post(self.LIMIT_URL, json={"reports_per_hour": 11}, headers=step_up_headers)
        assert allowed.status_code == 200 and allowed.json() == {"status": "success", "reports_per_hour": 11}
        saved.assert_called_once_with({"MCP_REPORTS_PER_HOUR": 11})

    @pytest.mark.parametrize("value", [10, 3, 0])
    def test_lowering_or_keeping_needs_no_step_up(self, client, auth_cookies, saved, value):
        response = client.post(self.LIMIT_URL, json={"reports_per_hour": value}, headers=_plain(auth_cookies))
        assert response.status_code == 200 and response.json()["reports_per_hour"] == value
        saved.assert_called_once_with({"MCP_REPORTS_PER_HOUR": value})

    @pytest.mark.parametrize("value", [-1, MCP_REPORTS_PER_HOUR_BOUNDS[1] + 1])
    def test_a_value_outside_the_bounds_is_400_with_nothing_saved(self, client, step_up_headers, saved, value):
        assert client.post(self.LIMIT_URL, json={"reports_per_hour": value}, headers=step_up_headers).status_code == 400
        saved.assert_not_called()

    @pytest.mark.parametrize("value", ["5", 5.5, True, None])
    def test_a_non_integer_is_422_with_nothing_saved(self, client, step_up_headers, saved, value):
        assert client.post(self.LIMIT_URL, json={"reports_per_hour": value}, headers=step_up_headers).status_code == 422
        saved.assert_not_called()

    def test_it_needs_a_session_and_no_key_reaches_it(self, raw_client, saved):
        assert raw_client.post(self.LIMIT_URL, json={"reports_per_hour": 1}).status_code in (302, 401, 403)
        assert raw_client.post(self.LIMIT_URL, json={"reports_per_hour": 1}, headers={"Authorization": f"Bearer {MCP_KEY}"}).status_code in (302, 401, 403)
        saved.assert_not_called()


class TestReportLimitConfig:
    @pytest.fixture
    def stored(self, monkeypatch, tmp_path):
        path = tmp_path / "config.json"
        monkeypatch.setattr(config, "SECRETS_PATH", path)
        config._clear_config_cache()

        def write(value):
            path.write_text(json.dumps({"MCP_REPORTS_PER_HOUR": value}))
            config._clear_config_cache()

        yield write
        config._clear_config_cache()

    def test_the_default_is_valid_and_in_the_default_config(self):
        assert config.DEFAULT_CONFIG["MCP_REPORTS_PER_HOUR"] == MCP_REPORTS_PER_HOUR_DEFAULT
        assert config.validate_mcp_reports_per_hour(MCP_REPORTS_PER_HOUR_DEFAULT) == MCP_REPORTS_PER_HOUR_DEFAULT

    def test_the_bounds_edges_are_accepted(self):
        for value in MCP_REPORTS_PER_HOUR_BOUNDS:
            assert config.validate_mcp_reports_per_hour(value) == value

    @pytest.mark.parametrize("value", [None, True, "5", 5.0, -1, 61])
    def test_invalid_values_are_rejected(self, value):
        with pytest.raises(ValueError):
            config.validate_mcp_reports_per_hour(value)

    def test_a_valid_stored_value_is_loaded(self, stored):
        stored(7)
        assert config.load_config()["MCP_REPORTS_PER_HOUR"] == 7

    @pytest.mark.parametrize("bad", [999, -3, "many", True, 2.5])
    def test_an_invalid_stored_value_falls_back_to_the_default_with_a_warning(self, stored, capsys, bad):
        stored(bad)
        assert config.load_config()["MCP_REPORTS_PER_HOUR"] == MCP_REPORTS_PER_HOUR_DEFAULT
        assert "Invalid MCP_REPORTS_PER_HOUR" in capsys.readouterr().out
