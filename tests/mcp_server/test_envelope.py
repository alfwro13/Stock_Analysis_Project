"""Response envelope shared by every tool: fields, stale marker, per-tool stale limit, non-finite numbers."""
from datetime import date
from unittest.mock import patch

import pytest

from constants import MCP_DESCRIPTION_MAX_CHARS
from mcp_server import envelope as envelope_module
from scheduling.scheduler_manifest import job_label
from mcp_server.envelope import NIGHTLY_STALE_AFTER_SECONDS, ExpectedGap, STALE_AFTER_SECONDS, date_epoch, dated_part, envelope, iso_from_stored_utc, lean_envelope, split_units, without_null_keys


class TestEnvelope:
    def test_envelope_fields(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            result = envelope({"x": 1}, as_of=1_700_000_000.0, units={"u": "v"}, missing=[])
        assert set(result) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "units", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert result["as_of"] == "2023-11-14T22:13:20Z"
        assert result["market_state"] == {"LSE": "closed", "NYSE": "closed"}
        assert result["data"] == {"x": 1}
        assert result["base_currency"] == envelope_module.BASE_CURRENCY

    @pytest.mark.parametrize("state, age, missing, stale", [
        ("open", STALE_AFTER_SECONDS + 60, [], True),
        ("open", 10, [], False),
        ("closed", STALE_AFTER_SECONDS * 100, [], False),
        ("post", STALE_AFTER_SECONDS * 100, [], False),
        ("closed", 10, ["account 1: performance snapshot not computed yet"], False),
        ("open", 10, ["account 1: performance snapshot not computed yet"], False),
        ("open", STALE_AFTER_SECONDS + 60, ["account 1: performance snapshot not computed yet"], True),
    ])
    def test_stale_marker_is_about_age_only(self, state, age, missing, stale):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value=state), patch("mcp_server.envelope.time.time", return_value=2_000_000_000.0):
            result = envelope({}, as_of=2_000_000_000.0 - age, units={}, missing=missing)
        assert result["stale"] is stale
        assert result["missing"] == missing

    @pytest.mark.parametrize("missing, incomplete", [([], False), (["x: not available"], True)])
    def test_incomplete_marker_follows_missing(self, missing, incomplete):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            result = envelope({}, as_of=None, units={}, missing=missing)
        assert result["incomplete"] is incomplete

    def test_units_are_omitted_when_none_are_given_and_carried_when_given(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            assert "units" not in envelope({}, as_of=None, missing=[])
            assert "units" not in envelope({}, as_of=None, units=None, missing=[])
            assert envelope({}, as_of=None, units={"u": "v"}, missing=[])["units"] == {"u": "v"}

    def test_expected_gaps_move_to_expected_and_never_make_the_answer_incomplete(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            result = envelope({}, as_of=None, units={}, missing=[ExpectedGap("Recent listing")])
        assert result["expected"] == ["Recent listing"] and type(result["expected"][0]) is str
        assert result["missing"] == [] and result["incomplete"] is False

    def test_expected_and_fault_gaps_are_split_and_only_the_fault_is_incomplete(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            result = envelope({}, as_of=None, units={}, missing=["Fault", ExpectedGap("By design")])
        assert result["missing"] == ["Fault"] and result["expected"] == ["By design"] and result["incomplete"] is True

    def test_no_data_point_is_not_stale_by_age(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            result = envelope({}, as_of=None, units={}, missing=[])
        assert result["as_of"] is None and result["age_seconds"] is None and result["stale"] is False

    @pytest.mark.parametrize("stale_after, stale", [(STALE_AFTER_SECONDS, True), (NIGHTLY_STALE_AFTER_SECONDS, False)])
    def test_stale_after_can_be_widened_per_tool(self, stale_after, stale):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.envelope.time.time", return_value=2_000_000_000.0):
            result = envelope({}, as_of=2_000_000_000.0 - 2 * 86400, units={}, missing=[], stale_after_seconds=stale_after)
        assert result["stale"] is stale

    def test_nightly_tools_are_stale_only_after_a_missed_run(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.envelope.time.time", return_value=2_000_000_000.0):
            overdue = envelope(
                {}, as_of=2_000_000_000.0 - NIGHTLY_STALE_AFTER_SECONDS - 60, units={}, missing=[],
                stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS,
            )
        assert overdue["stale"] is True

    def test_as_of_is_the_newest_data_while_the_stale_verdict_follows_the_freshness_basis(self):
        now = 2_000_000_000.0
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.envelope.time.time", return_value=now):
            mixed = envelope(
                {}, as_of=now - 60, freshness_as_of=now - NIGHTLY_STALE_AFTER_SECONDS - 60, units={}, missing=[],
                stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS,
            )
            fresh = envelope({}, as_of=now - 60, freshness_as_of=now - 120, units={}, missing=[], stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS)
        assert mixed["as_of"] == envelope_module.iso_utc(now - 60) and mixed["age_seconds"] == 60
        assert mixed["stale"] is True and mixed["freshness"]["status"] == "behind"
        assert fresh["stale"] is False

    def test_non_finite_numbers_become_null(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"):
            result = envelope({"a": float("nan"), "b": [float("inf")]}, as_of=None, units={}, missing=[])
        assert result["data"] == {"a": None, "b": [None]}


class TestSessionContext:
    def _near(self, trading_day, last, following, today="2026-11-22"):
        from datetime import date
        return {"today": date.fromisoformat(today), "trading_day": trading_day,
                "last_session": date.fromisoformat(last), "next_session": date.fromisoformat(following)}

    def test_a_weekend_names_the_last_and_next_session(self):
        near = self._near(False, "2026-11-20", "2026-11-23")
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), patch("mcp_server.envelope.session_neighbours", return_value=near):
            session = envelope({}, as_of=None, units={}, missing=[])["session"]
        assert set(session) == {"markets"}
        for exchange in ("LSE", "NYSE"):
            assert session["markets"][exchange] == {"trading_day": False, "last_session": "2026-11-20", "next_session": "2026-11-23"}

    def test_a_trading_day_is_marked_as_one(self):
        near = self._near(True, "2026-11-19", "2026-11-21", today="2026-11-20")
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), patch("mcp_server.envelope.session_neighbours", return_value=near):
            session = envelope({}, as_of=None, units={}, missing=[])["session"]
        assert set(session) == {"markets"}
        assert session["markets"]["NYSE"] == {"trading_day": True, "last_session": "2026-11-19", "next_session": "2026-11-21"}

    def test_a_holiday_on_one_market_marks_only_that_market(self):
        def near(exchange):
            return self._near(exchange == "LSE", "2026-11-25", "2026-11-27", today="2026-11-26")
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), patch("mcp_server.envelope.session_neighbours", side_effect=near):
            session = envelope({}, as_of=None, units={}, missing=[])["session"]
        assert set(session) == {"markets"}
        assert session["markets"]["LSE"]["trading_day"] is True
        assert session["markets"]["NYSE"] == {"trading_day": False, "last_session": "2026-11-25", "next_session": "2026-11-27"}


class TestRepeatedFreshnessDropped:
    NOW = 2_000_000_000.0
    NEXT = "2033-05-19T00:00:00Z"
    BEHIND = "Older than expected: the feed is behind."

    def _answer(self, build, **kwargs):
        near = {"today": date(2033, 5, 22), "trading_day": False, "last_session": date(2033, 5, 20), "next_session": date(2033, 5, 23)}
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), patch("mcp_server.envelope.session_neighbours", return_value=near), \
                patch("mcp_server.envelope.time.time", return_value=self.NOW), patch("mcp_server.envelope._next_update", return_value=self.NEXT):
            return envelope(build(), as_of=self.NOW - 10, units={}, missing=[], **kwargs)

    def _part(self, **kwargs):
        return dated_part(self.NOW - 10, {"x": 1}, **kwargs)

    def test_a_part_matching_the_answer_loses_freshness_and_stale_and_keeps_next_update(self):
        result = self._answer(lambda: {"part": self._part(job_id="quant_scan")})
        assert result["freshness"]["status"] == "market_closed"
        part = result["data"]["part"]
        assert "freshness" not in part and "stale" not in part
        assert list(part) == ["as_of", "next_update", "x"] and part["next_update"] == self.NEXT

    def test_a_matching_part_without_next_update_gets_no_such_key(self):
        def build():
            with patch("mcp_server.envelope._next_update", return_value=None):
                return {"part": self._part()}

        result = self._answer(build)
        assert list(result["data"]["part"]) == ["as_of", "x"]

    def test_a_part_inside_a_list_is_handled(self):
        result = self._answer(lambda: {"rows": [{"name": "a", "inner": self._part(job_id="quant_scan")}, 5, "text"]})
        rows = result["data"]["rows"]
        assert rows[1:] == [5, "text"]
        assert "freshness" not in rows[0]["inner"] and rows[0]["inner"]["next_update"] == self.NEXT

    def test_a_behind_part_under_a_current_answer_keeps_its_freshness(self):
        result = self._answer(lambda: {"part": self._part(ages=False, behind_reason=self.BEHIND)})
        part = result["data"]["part"]
        assert result["stale"] is False
        assert list(part)[:3] == ["as_of", "stale", "freshness"]
        assert part["stale"] is True and part["freshness"]["status"] == "behind" and part["freshness"]["reason"] == self.BEHIND

    def test_a_current_part_under_a_behind_answer_keeps_its_freshness(self):
        result = self._answer(lambda: {"part": self._part()}, behind=True)
        part = result["data"]["part"]
        assert result["stale"] is True
        assert list(part)[:3] == ["as_of", "stale", "freshness"]
        assert part["stale"] is False and part["freshness"]["status"] == "market_closed"

    def test_a_behind_part_matching_a_behind_answer_is_dropped(self):
        result = self._answer(lambda: {"part": self._part(ages=False, behind_reason=self.BEHIND)}, behind=True, behind_reason=self.BEHIND)
        assert "freshness" not in result["data"]["part"] and "stale" not in result["data"]["part"]


class TestLeanEnvelope:
    def test_keys_without_missing(self):
        result = lean_envelope({"policy": "p"}, as_of=1_700_000_000.0, missing=[])
        assert result == {"as_of": "2023-11-14T22:13:20Z", "data": {"policy": "p"}}

    def test_keys_with_missing_and_no_date(self):
        result = lean_envelope({"policy": "p"}, as_of=None, missing=["gap"])
        assert list(result) == ["as_of", "missing", "data"]
        assert result["as_of"] is None and result["missing"] == ["gap"]


class TestWithoutNullKeys:
    def test_only_the_named_null_keys_are_dropped(self):
        row = {"a": None, "b": None, "c": 0, "d": "x"}
        assert without_null_keys(row, ("a", "c", "d")) == {"b": None, "c": 0, "d": "x"}


class TestDateEpoch:
    @pytest.mark.parametrize("day, epoch", [("2023-11-14", 1_699_920_000.0), ("2023-11-14 22:13:20", 1_699_920_000.0), (None, None), ("", None)])
    def test_date_is_midnight_utc(self, day, epoch):
        assert date_epoch(day) == epoch


class TestIsoFromStoredUtc:
    @pytest.mark.parametrize("stored, iso", [("2023-11-14 22:13:20", "2023-11-14T22:13:20Z"), (None, None), ("", None), ("not a date", None)])
    def test_stored_utc_string_becomes_iso_or_null(self, stored, iso):
        assert iso_from_stored_utc(stored) == iso


class TestDatedPart:
    NOW = 2_000_000_000.0

    def part(self, age, **kwargs):
        with patch("mcp_server.envelope.time.time", return_value=self.NOW):
            return dated_part(self.NOW - age, {"x": 1}, **kwargs)

    def test_as_of_is_iso_of_the_epoch_and_payload_follows(self):
        result = self.part(10)
        assert {key: result[key] for key in ("as_of", "stale", "x")} == {"as_of": "2033-05-18T03:33:10Z", "stale": False, "x": 1}
        assert list(result) == ["as_of", "stale", "freshness", "x"]

    @pytest.mark.parametrize("age, stale", [(NIGHTLY_STALE_AFTER_SECONDS - 1, False), (NIGHTLY_STALE_AFTER_SECONDS + 1, True)])
    def test_stale_after_defaults_to_the_nightly_limit(self, age, stale):
        assert self.part(age)["stale"] is stale

    def test_stale_after_can_be_narrowed(self):
        assert self.part(3 * 86400, stale_after=2 * 86400)["stale"] is True

    def test_as_of_can_be_the_raw_data_date(self):
        assert self.part(10, as_of="2033-05-18")["as_of"] == "2033-05-18"

    def test_a_part_behind_its_job_names_the_job_and_its_data_date(self):
        with patch("mcp_server.freshness.schedule_behind", return_value=True):
            part = self.part(10, as_of="2033-05-10", job_id="quant_scan")
        assert part["stale"] is True and part["freshness"]["status"] == "behind"
        assert part["freshness"]["reason"] == f"Older than expected: the newest {job_label('quant_scan')} result is from 2033-05-10, and a later run was due."

    def test_a_part_behind_its_age_limit_without_a_job_names_the_limit(self):
        part = self.part(3 * 86400, as_of="2033-05-15", stale_after=2 * 86400)
        assert part["freshness"]["status"] == "behind"
        assert part["freshness"]["reason"] == "Older than expected: the data is from 2033-05-15, past its 48-hour limit."

    def test_a_behind_reason_marks_the_part_behind_whatever_its_age(self):
        part = self.part(10, ages=False, behind_reason="Older than expected: the feed is behind.")
        assert part["stale"] is True and part["freshness"]["status"] == "behind"
        assert part["freshness"]["reason"] == "Older than expected: the feed is behind."

    def test_part_that_does_not_age_is_never_stale(self):
        assert self.part(100 * 86400, ages=False)["stale"] is False

    def test_no_epoch_is_null_and_not_stale_by_age(self):
        part = dated_part(None, {"x": 1})
        assert {k: part[k] for k in ("as_of", "stale", "x")} == {"as_of": None, "stale": False, "x": 1}
        assert part["freshness"]["status"] != "behind"


class TestSplitUnits:
    def test_units_that_fit_are_appended_to_the_description(self):
        described, inline = split_units("Does a thing.", {"a": "first", "b": "second"})
        assert described == "Does a thing.\n\nResult fields:\n- a: first\n- b: second"
        assert inline is None

    def test_units_that_would_pass_the_limit_stay_with_the_answers(self):
        units = {"a": "x" * MCP_DESCRIPTION_MAX_CHARS}
        described, inline = split_units("Does a thing.", units)
        assert described == "Does a thing." and inline == units

    def test_the_limit_itself_still_fits(self):
        base = "Does a thing."
        room = MCP_DESCRIPTION_MAX_CHARS - len(base + "\n\nResult fields:\n- a: ")
        described, inline = split_units(base, {"a": "x" * room})
        assert len(described) == MCP_DESCRIPTION_MAX_CHARS and inline is None

    def test_a_pinned_tool_keeps_short_units_with_the_answers(self):
        units = {"a": "first"}
        described, inline = split_units("Does a thing.", units, inline=True)
        assert described == "Does a thing." and inline == units


class TestRounding:
    def test_rounded_rounds_floats_and_passes_everything_else_through(self):
        assert envelope_module.rounded(16.739999771118164, envelope_module.PRICE_PLACES) == 16.74
        assert envelope_module.rounded(None, 2) is None
        assert envelope_module.rounded(7, 2) == 7 and isinstance(envelope_module.rounded(7, 2), int)
        assert envelope_module.rounded("GBp", 2) == "GBp"

    def test_rounded_fields_touches_only_the_listed_keys(self):
        row = {"a": 1.23456, "b": 1.23456, "c": None, "d": 3}
        assert envelope_module.rounded_fields(row, {"a": 2, "c": 2, "d": 2}) == {"a": 1.23, "b": 1.23456, "c": None, "d": 3}
