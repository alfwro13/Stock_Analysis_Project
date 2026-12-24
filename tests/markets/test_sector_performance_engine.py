"""Sector & Industry Performance: the session finviz's pages describe, what a run stores, the market's own return, the rotation paths and payload, the runner, schedule, settings and routes."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from starlette.background import BackgroundTasks

import time_engine
from data_sources import finviz
from data_sources.gate import ProviderGate
from db.database import get_connection
from markets import sector_performance_engine as engine
from markets.sector_performance_engine import market_return, rotation
from scheduling import scheduler_engine, scheduler_jobs
from scheduling.scheduler_manifest import CONFIG_KEY_TO_JOB, JOB_GRAPH, display_name_for_config_key, sector_performance_scheduled

pytestmark = pytest.mark.restore_tables("sector_performance", "asset_profiles", "scheduler_run_log", "system_notifications")

ON = {"SCHEDULING": {"SECTOR_PERFORMANCE": {"ENABLED": True, "INTERVAL_MINUTES": 60}}, "DATA_SOURCES": {"finviz": {"enabled": True}}}
TODAY = date(2026, 12, 14)
CLOSE = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)
SETTLED = CLOSE + timedelta(minutes=15)


@pytest.fixture(autouse=True)
def _finviz_on(monkeypatch):
    gate = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(finviz, "GATE", gate)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": True, "calls_per_minute": 13}}})


def group(name, **figures):
    row = {figure: None for figure in engine.FIGURES}
    row.update({"market_cap": 100e9, "stocks": 10, "change_pct": 0.01, **figures})
    return {"name": name, **row}


def seed(kind, name, session, final=True, sector=None, **figures):
    row = {figure: None for figure in engine.FIGURES}
    row.update(figures)
    columns = ["group_type", "name", "session_date", "source", "sector", *engine.FIGURES, "is_final", "fetched_at"]
    values = [kind, name, session, engine.SOURCE, sector, *(row[f] for f in engine.FIGURES), int(final), "2026-12-12 21:30:00"]
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO sector_performance (%s) VALUES (%s)" % (", ".join(columns), ", ".join("?" * len(columns))), values)
        conn.commit()
    finally:
        conn.close()


def stored(**where):
    conn = get_connection()
    try:
        clause = " AND ".join("%s = ?" % key for key in where) or "1 = 1"
        return [dict(r) for r in conn.execute("SELECT * FROM sector_performance WHERE %s ORDER BY group_type, name" % clause, list(where.values())).fetchall()]
    finally:
        conn.close()


def profile(ticker, industry, sector):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO asset_profiles (ticker, industry, sector) VALUES (?, ?, ?)", (ticker, industry, sector))
        conn.commit()
    finally:
        conn.close()


class Clock(datetime):
    now_value = SETTLED

    @classmethod
    def now(cls, tz=None):
        return cls.now_value


class TestDescribedSession:
    @staticmethod
    def pin(monkeypatch, *, now, today=TODAY, trading_day=True, last_session=TODAY, market_open=False, close=CLOSE):
        Clock.now_value = now
        monkeypatch.setattr(engine, "datetime", Clock)
        monkeypatch.setattr(time_engine, "session_neighbours", lambda exchange: {"today": today, "trading_day": trading_day, "last_session": last_session, "next_session": None})
        monkeypatch.setattr(time_engine, "session_close_utc", lambda exchange, day: close)
        monkeypatch.setattr(time_engine, "is_market_open", lambda exchange=None, include_premarket=False: market_open)

    def test_before_the_open_it_is_the_last_session_held_and_final(self, monkeypatch):
        self.pin(monkeypatch, now=datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc), last_session=date(2026, 12, 11))
        assert engine.described_session() == ("2026-12-11", True)

    def test_while_the_session_runs_it_is_today_and_provisional(self, monkeypatch):
        self.pin(monkeypatch, now=datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc), last_session=date(2026, 12, 11), market_open=True)
        assert engine.described_session() == ("2026-12-14", False)

    def test_just_after_the_close_it_is_still_provisional(self, monkeypatch):
        self.pin(monkeypatch, now=CLOSE + timedelta(minutes=5))
        assert engine.described_session() == ("2026-12-14", False)

    def test_one_minute_before_the_settle_time_it_is_provisional(self, monkeypatch):
        self.pin(monkeypatch, now=SETTLED - timedelta(minutes=1))
        assert engine.described_session() == ("2026-12-14", False)

    def test_fifteen_minutes_after_the_close_it_is_final(self, monkeypatch):
        self.pin(monkeypatch, now=SETTLED)
        assert engine.described_session() == ("2026-12-14", True)

    def test_later_in_the_evening_it_is_final(self, monkeypatch):
        self.pin(monkeypatch, now=datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc))
        assert engine.described_session() == ("2026-12-14", True)

    @pytest.mark.parametrize("today", [date(2026, 12, 12), date(2026, 12, 13)], ids=["Saturday", "Sunday"])
    def test_a_weekend_is_the_friday_session_and_final(self, monkeypatch, today):
        self.pin(monkeypatch, now=datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc), today=today, trading_day=False, last_session=date(2026, 12, 11))
        assert engine.described_session() == ("2026-12-11", True)

    def test_a_holiday_is_the_session_before_it_and_final(self, monkeypatch):
        self.pin(monkeypatch, now=datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc), today=date(2026, 12, 25), trading_day=False, last_session=date(2026, 12, 24))
        assert engine.described_session() == ("2026-12-24", True)

    def test_a_half_day_settles_fifteen_minutes_after_its_early_close(self, monkeypatch):
        early = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
        day = date(2026, 12, 24)
        self.pin(monkeypatch, now=early + timedelta(minutes=10), today=day, last_session=day, close=early)
        assert engine.described_session() == ("2026-12-24", False)
        self.pin(monkeypatch, now=early + timedelta(minutes=15), today=day, last_session=day, close=early)
        assert engine.described_session() == ("2026-12-24", True)


class TestRunFetch:
    @pytest.fixture(autouse=True)
    def _session(self, monkeypatch):
        monkeypatch.setattr(engine, "described_session", lambda: ("2026-12-14", True))

    @staticmethod
    def serve(monkeypatch, sectors=None, industries=None):
        calls = []

        def fake(kind):
            calls.append(kind)
            return sectors if kind == "Sector" else industries

        monkeypatch.setattr(finviz, "group_performance", fake)
        return calls

    def test_a_switched_off_finviz_stops_the_run_before_any_request(self, monkeypatch):
        calls = self.serve(monkeypatch, [group("Technology")], [group("Software")])
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False, "calls_per_minute": 13}}})
        result = engine.run_fetch()
        assert result == {"outcome": "stopped", "reason": "Finviz is switched off in Settings → Data Sources"}
        assert calls == [] and stored() == []

    def test_a_cooling_gate_stops_the_run(self, monkeypatch):
        calls = self.serve(monkeypatch, [group("Technology")], [group("Software")])
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        result = engine.run_fetch()
        assert result["outcome"] == "stopped" and "cooling down" in result["reason"]
        assert calls == []

    def test_final_rows_of_the_session_make_the_run_current_without_any_fetch(self, monkeypatch):
        seed("sector", "Technology", "2026-12-14", final=True)
        calls = self.serve(monkeypatch, [group("Technology")], [group("Software")])
        assert engine.run_fetch() == {"outcome": "current", "session_date": "2026-12-14"}
        assert calls == []

    def test_provisional_rows_do_not_make_the_run_current(self, monkeypatch):
        seed("sector", "Technology", "2026-12-14", final=False)
        calls = self.serve(monkeypatch, [group("Technology")], [group("Software")])
        assert engine.run_fetch()["outcome"] == "stored"
        assert calls == ["Sector", "Industry"]

    def test_final_rows_of_another_session_do_not_make_the_run_current(self, monkeypatch):
        seed("sector", "Technology", "2026-12-11", final=True)
        self.serve(monkeypatch, [group("Technology")], [group("Software")])
        assert engine.run_fetch()["outcome"] == "stored"

    def test_force_fetches_again_over_final_rows(self, monkeypatch):
        seed("sector", "Technology", "2026-12-14", final=True, change_pct=0.5)
        calls = self.serve(monkeypatch, [group("Technology", change_pct=0.02)], [group("Software")])
        result = engine.run_fetch(force=True)
        assert result["outcome"] == "stored" and calls == ["Sector", "Industry"]
        assert stored(group_type="sector", name="Technology")[0]["change_pct"] == 0.02

    def test_a_stored_run_reports_counts_and_writes_both_levels_in_fractions(self, monkeypatch):
        self.serve(monkeypatch, [group("Technology"), group("Utilities")], [group("Software"), group("Solar"), group("Gold")])
        result = engine.run_fetch()
        assert result == {"outcome": "stored", "session_date": "2026-12-14", "is_final": True, "sectors": 2, "industries": 3}
        assert len(stored(group_type="sector")) == 2 and len(stored(group_type="industry")) == 3
        row = stored(group_type="sector", name="Technology")[0]
        assert (row["market_cap"], row["stocks"], row["change_pct"], row["is_final"], row["source"]) == (100e9, 10, 0.01, 1, "finviz")
        assert row["fetched_at"]

    def test_a_provisional_session_is_stored_as_not_final(self, monkeypatch):
        monkeypatch.setattr(engine, "described_session", lambda: ("2026-12-14", False))
        self.serve(monkeypatch, [group("Technology")], [group("Software")])
        assert engine.run_fetch()["is_final"] is False
        assert {r["is_final"] for r in stored()} == {0}

    def test_final_rows_overwrite_the_provisional_ones_of_the_session(self, monkeypatch):
        monkeypatch.setattr(engine, "described_session", lambda: ("2026-12-14", False))
        self.serve(monkeypatch, [group("Technology", change_pct=0.01)], [group("Software")])
        engine.run_fetch()
        monkeypatch.setattr(engine, "described_session", lambda: ("2026-12-14", True))
        self.serve(monkeypatch, [group("Technology", change_pct=0.03)], [group("Software")])
        engine.run_fetch()
        rows = stored(group_type="sector")
        assert len(rows) == 1 and rows[0]["change_pct"] == 0.03 and rows[0]["is_final"] == 1

    @pytest.mark.parametrize("sectors, industries, asked", [
        (None, [group("Software")], ["Sector"]),
        ([group("Technology")], None, ["Sector", "Industry"]),
        ([], [group("Software")], ["Sector"]),
    ], ids=["sector page failed", "industry page failed", "empty sector page"])
    def test_a_failed_page_fails_the_run_and_leaves_the_stored_rows_untouched(self, monkeypatch, sectors, industries, asked):
        seed("sector", "Technology", "2026-12-14", final=False, change_pct=0.5)
        calls = self.serve(monkeypatch, sectors, industries)
        assert engine.run_fetch() == {"outcome": "failed", "session_date": "2026-12-14"}
        assert calls == asked
        rows = stored()
        assert len(rows) == 1 and rows[0]["change_pct"] == 0.5 and rows[0]["is_final"] == 0

    def test_an_industrys_sector_is_the_one_most_company_profiles_give(self, monkeypatch):
        profile("A", "Software", "Technology")
        profile("B", "Software", "Technology")
        profile("C", "Software", "Communication Services")
        self.serve(monkeypatch, [group("Technology")], [group("Software")])
        engine.run_fetch()
        assert stored(group_type="industry", name="Software")[0]["sector"] == "Technology"

    def test_a_tie_between_sectors_goes_to_the_first_alphabetically(self, monkeypatch):
        profile("A", "Software", "Technology")
        profile("B", "Software", "Communication Services")
        self.serve(monkeypatch, [group("Technology")], [group("Software")])
        engine.run_fetch()
        assert stored(group_type="industry", name="Software")[0]["sector"] == "Communication Services"

    def test_an_industry_no_profile_names_has_no_sector(self, monkeypatch):
        profile("A", "Software", "Technology")
        profile("B", "Mystery", "")
        profile("C", "Mystery", None)
        self.serve(monkeypatch, [group("Technology")], [group("Software"), group("Mystery"), group("Unseen")])
        engine.run_fetch()
        assert stored(group_type="industry", name="Mystery")[0]["sector"] is None
        assert stored(group_type="industry", name="Unseen")[0]["sector"] is None

    def test_a_sectors_own_sector_is_its_name(self, monkeypatch):
        self.serve(monkeypatch, [group("Technology")], [group("Software")])
        engine.run_fetch()
        assert stored(group_type="sector")[0]["sector"] == "Technology"

    def test_a_null_figure_is_stored_as_null(self, monkeypatch):
        self.serve(monkeypatch, [group("Technology", peg=None, perf_ytd=None)], [group("Software")])
        engine.run_fetch()
        row = stored(group_type="sector")[0]
        assert row["peg"] is None and row["perf_ytd"] is None

    @pytest.mark.parametrize("result, text", [
        ({"outcome": "stopped", "reason": "Finviz is off"}, "did not run: Finviz is off."),
        ({"outcome": "current", "session_date": "2026-12-14"}, "final figures of 2026-12-14 are stored already"),
        ({"outcome": "failed", "session_date": "2026-12-14"}, "the stored figures stay as they are"),
        ({"outcome": "stored", "session_date": "2026-12-14", "is_final": True, "sectors": 11, "industries": 144}, "11 sectors and 144 industries stored for 2026-12-14 (final)"),
        ({"outcome": "stored", "session_date": "2026-12-14", "is_final": False, "sectors": 11, "industries": 144}, "(session in progress)"),
    ])
    def test_the_summary_names_each_outcome(self, result, text):
        assert text in engine.summary(result)


class TestMarketReturn:
    def test_it_weights_each_sector_by_its_value_at_the_start_of_the_period(self):
        rows = [{"market_cap": 120.0, "perf_month": 0.2}, {"market_cap": 100.0, "perf_month": 0.0}]
        # starts 100 and 100, ends 120 and 100
        assert market_return(rows, "perf_month") == pytest.approx(0.1)

    def test_a_fall_and_a_rise_of_equal_start_value_cancel_out(self):
        rows = [{"market_cap": 110.0, "perf_month": 0.1}, {"market_cap": 90.0, "perf_month": -0.1}]
        assert market_return(rows, "perf_month") == pytest.approx(0.0)

    def test_a_sector_without_the_return_or_market_value_is_left_out(self):
        rows = [{"market_cap": 120.0, "perf_month": 0.2}, {"market_cap": 100.0, "perf_month": None}, {"market_cap": None, "perf_month": 0.5}, {"market_cap": 0, "perf_month": 0.5}]
        assert market_return(rows, "perf_month") == pytest.approx(0.2)

    def test_a_total_loss_cannot_be_weighted_and_is_left_out(self):
        rows = [{"market_cap": 50.0, "perf_month": -1.0}, {"market_cap": 110.0, "perf_month": 0.1}]
        assert market_return(rows, "perf_month") == pytest.approx(0.1)

    def test_nothing_known_gives_none(self):
        assert market_return([], "perf_month") is None
        assert market_return([{"market_cap": 100.0, "perf_month": None}], "perf_month") is None


class TestRotation:
    @staticmethod
    def sector(name, session, cap, quarter, month):
        return {"name": name, "session_date": session, "market_cap": cap, "perf_quarter": quarter, "perf_month": month}

    def test_a_point_is_the_sectors_return_less_the_markets(self):
        rows = [self.sector("A", "2026-12-14", 120.0, 0.2, 0.2), self.sector("B", "2026-12-14", 100.0, 0.0, 0.0)]
        paths = {p["name"]: p["points"] for p in rotation(rows)}
        assert paths["A"] == [{"session_date": "2026-12-14", "x": pytest.approx(0.1), "y": pytest.approx(0.1)}]
        assert paths["B"][0]["x"] == pytest.approx(-0.1) and paths["B"][0]["y"] == pytest.approx(-0.1)

    def test_each_session_is_measured_against_its_own_market(self):
        rows = [self.sector("A", "2026-12-14", 120.0, 0.2, 0.2), self.sector("B", "2026-12-14", 100.0, 0.0, 0.0),
                self.sector("A", "2026-12-11", 110.0, 0.1, 0.1), self.sector("B", "2026-12-11", 90.0, -0.1, -0.1)]
        [a, b] = rotation(rows)
        assert [p["session_date"] for p in a["points"]] == ["2026-12-11", "2026-12-14"]
        assert a["points"][0]["x"] == pytest.approx(0.1 - 0.0)

    def test_a_sector_lacking_a_figure_has_no_point_that_session(self):
        rows = [self.sector("A", "2026-12-14", 120.0, 0.2, 0.2), self.sector("B", "2026-12-14", 100.0, None, 0.0)]
        assert [p["name"] for p in rotation(rows)] == ["A"]

    def test_a_session_whose_market_return_is_unknown_has_no_points(self):
        assert rotation([self.sector("A", "2026-12-14", None, 0.2, 0.2)]) == []

    def test_paths_are_ordered_by_name_and_no_rows_give_no_paths(self):
        rows = [self.sector(n, "2026-12-14", 100.0, 0.1, 0.1) for n in ("Utilities", "Energy")]
        assert [p["name"] for p in rotation(rows)] == ["Energy", "Utilities"]
        assert rotation([]) == []


class TestAssemblePayload:
    def test_an_empty_table_gives_an_empty_payload(self):
        payload = engine.assemble_payload()
        assert payload["session_date"] is None and payload["is_final"] is False and payload["is_behind"] is False
        assert payload["fetched_at"] is None and payload["groups"] == [] and payload["rotation"] == []
        assert set(payload["market"]) == set(engine.RETURNS) and set(payload["market"].values()) == {None}
        assert payload["unavailable"] is None

    def test_it_reports_why_finviz_cannot_be_asked(self, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False, "calls_per_minute": 13}}})
        assert engine.assemble_payload()["unavailable"] == "Finviz is switched off in Settings → Data Sources"

    @pytest.fixture
    def stored_rows(self):
        seed("sector", "A", "2026-12-11", market_cap=90e9, stocks=5, change_pct=-0.01, perf_quarter=-0.1, perf_month=-0.1)
        seed("sector", "B", "2026-12-11", market_cap=110e9, stocks=6, change_pct=0.02, perf_quarter=0.1, perf_month=0.1)
        seed("sector", "A", "2026-12-14", market_cap=120e9, stocks=5, change_pct=0.02, perf_quarter=0.2, perf_month=0.2)
        seed("sector", "B", "2026-12-14", market_cap=100e9, stocks=6, change_pct=0.0, perf_quarter=0.0, perf_month=0.0)
        seed("industry", "Software", "2026-12-14", sector="A", market_cap=70e9, stocks=3, change_pct=0.03)
        seed("industry", "Software", "2026-12-11", sector="A", market_cap=60e9, stocks=3, change_pct=-0.03)

    @pytest.fixture
    def neighbours(self, monkeypatch):
        def pin(last_session):
            monkeypatch.setattr(time_engine, "session_neighbours", lambda exchange: {"today": TODAY, "trading_day": True, "last_session": last_session, "next_session": None})
        return pin

    def test_it_serves_only_the_latest_session_of_both_levels(self, stored_rows, neighbours):
        neighbours(TODAY)
        payload = engine.assemble_payload()
        assert payload["session_date"] == "2026-12-14" and payload["is_final"] is True
        assert [(g["group_type"], g["name"]) for g in payload["groups"]] == [("sector", "A"), ("sector", "B"), ("industry", "Software")]
        assert payload["groups"][2]["sector"] == "A"
        assert set(payload["groups"][0]) == {"group_type", "name", "sector", *engine.FIGURES}
        assert payload["fetched_at"] == "2026-12-12 21:30:00" and payload["fetched_at_text"]

    def test_the_market_is_the_latest_sessions_value_weighted_return(self, stored_rows, neighbours):
        neighbours(TODAY)
        market = engine.assemble_payload()["market"]
        assert market["perf_quarter"] == pytest.approx(220 / 200 - 1)
        assert market["perf_month"] == pytest.approx(220 / 200 - 1)
        assert market["perf_week"] is None

    def test_the_rotation_has_a_point_per_stored_session(self, stored_rows, neighbours):
        neighbours(TODAY)
        paths = {p["name"]: p["points"] for p in engine.assemble_payload()["rotation"]}
        assert [p["session_date"] for p in paths["A"]] == ["2026-12-11", "2026-12-14"]
        assert paths["A"][1]["x"] == pytest.approx(0.2 - 0.1)
        assert paths["B"][0]["x"] == pytest.approx(0.1 - 0.0)

    def test_the_payload_is_current_when_it_holds_the_last_session(self, stored_rows, neighbours):
        neighbours(TODAY)
        assert engine.assemble_payload()["is_behind"] is False

    def test_the_payload_is_behind_when_a_later_session_was_held(self, stored_rows, neighbours):
        neighbours(date(2026, 12, 15))
        assert engine.assemble_payload()["is_behind"] is True

    @pytest.mark.parametrize("final, now, due, behind", [
        (False, SETTLED + timedelta(minutes=80), SETTLED + timedelta(minutes=50), True),
        (False, SETTLED + timedelta(minutes=70), CLOSE - timedelta(minutes=55), False),
        (False, SETTLED + timedelta(minutes=29), SETTLED, False),
        (False, SETTLED + timedelta(minutes=30), SETTLED, True),
        (False, SETTLED + timedelta(minutes=30), None, True),
        (False, CLOSE + timedelta(minutes=5), None, False),
        (True, SETTLED + timedelta(hours=5), SETTLED + timedelta(minutes=50), False),
    ], ids=["closing run overdue", "closing run not overdue yet", "within the grace", "grace just over", "no run scheduled", "not settled", "final"])
    def test_a_finished_session_without_its_closing_figures_is_behind_once_the_run_is_overdue(self, monkeypatch, neighbours, final, now, due, behind):
        seed("sector", "A", "2026-12-14", final=final, market_cap=1e9)
        neighbours(TODAY)
        monkeypatch.setattr(time_engine, "session_close_utc", lambda exchange, day: CLOSE)
        monkeypatch.setattr(Clock, "now_value", now)
        monkeypatch.setattr(engine, "datetime", Clock)
        asked = []
        monkeypatch.setattr(scheduler_engine, "last_due_run_epoch", lambda job_id, now=None: asked.append((job_id, now)) or (due and due.timestamp()))
        assert engine.assemble_payload()["is_behind"] is behind
        assert all(call == ("sector_performance_job", now - timedelta(minutes=30)) for call in asked)

    def test_a_running_session_is_not_behind(self, neighbours):
        seed("sector", "A", "2026-12-14", final=False, market_cap=1e9)
        neighbours(date(2026, 12, 11))
        assert engine.assemble_payload()["is_behind"] is False

    def test_a_provisional_latest_session_is_not_final(self, neighbours):
        seed("sector", "A", "2026-12-14", final=False, market_cap=1e9, perf_quarter=0.1, perf_month=0.1)
        neighbours(TODAY)
        assert engine.assemble_payload()["is_final"] is False

    def test_an_older_provisional_session_is_left_out_of_the_rotation(self, neighbours):
        for session, final in (("2026-12-10", True), ("2026-12-11", False), ("2026-12-14", False)):
            seed("sector", "A", session, final=final, market_cap=100e9, perf_quarter=0.1, perf_month=0.1)
        neighbours(TODAY)
        [path] = engine.assemble_payload()["rotation"]
        assert [p["session_date"] for p in path["points"]] == ["2026-12-10", "2026-12-14"]

    @pytest.mark.parametrize("latest_final, expected", [(True, 3), (False, 3)], ids=["latest final", "latest provisional"])
    def test_the_trail_keeps_the_latest_session_and_the_configured_number_before_it(self, monkeypatch, neighbours, latest_final, expected):
        monkeypatch.setattr(engine, "SECTOR_ROTATION_TRAIL_SESSIONS", 2)
        days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]
        for day in days:
            seed("sector", "A", day, final=latest_final or day != days[-1], market_cap=100e9, perf_quarter=0.1, perf_month=0.1)
        neighbours(TODAY)
        [path] = engine.assemble_payload()["rotation"]
        assert [p["session_date"] for p in path["points"]] == ["2026-12-10", "2026-12-11", "2026-12-14"]
        assert len(path["points"]) == expected

    def test_the_default_trail_is_twenty_finished_sessions_and_the_latest(self, neighbours):
        day = date(2026, 11, 2)
        count = 0
        while count < 25:
            if day.weekday() < 5:
                seed("sector", "A", day.isoformat(), market_cap=100e9, perf_quarter=0.1, perf_month=0.1)
                count += 1
            day += timedelta(days=1)
        neighbours(TODAY)
        [path] = engine.assemble_payload()["rotation"]
        assert len(path["points"]) == 21


class TestRunner:
    @pytest.mark.parametrize("result", [
        {"outcome": "stored", "session_date": "2026-12-14", "is_final": True, "sectors": 11, "industries": 144},
        {"outcome": "current", "session_date": "2026-12-14"},
        {"outcome": "stopped", "reason": "Finviz is off"},
    ])
    def test_a_run_that_stored_or_had_nothing_to_do_is_quiet_and_recorded(self, result):
        with patch("markets.sector_performance_engine.run_fetch", return_value=result) as fetch, patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_sector_performance_job()
        fetch.assert_called_once_with(False)
        notify.assert_not_called()
        recorded.assert_called_once_with("sector_performance_job")

    def test_a_failed_run_is_a_warning_with_the_summary(self):
        result = {"outcome": "failed", "session_date": "2026-12-14"}
        with patch("markets.sector_performance_engine.run_fetch", return_value=result), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_sector_performance_job()
        notify.assert_called_once_with("Warning", engine.summary(result))
        recorded.assert_called_once_with("sector_performance_job")

    def test_a_crash_is_an_error_and_still_recorded(self, caplog):
        with patch("markets.sector_performance_engine.run_fetch", side_effect=RuntimeError("boom")), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_sector_performance_job()
        notify.assert_called_once_with("Error", "Sector & Industry Performance failed: boom")
        recorded.assert_called_once_with("sector_performance_job")
        assert any(r.levelname == "ERROR" and "Sector & Industry Performance failed" in r.getMessage() for r in caplog.records)

    def test_force_is_passed_on_to_the_fetch(self):
        with patch("markets.sector_performance_engine.run_fetch", return_value={"outcome": "current", "session_date": "2026-12-14"}) as fetch, \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_sector_performance_job(True)
        fetch.assert_called_once_with(True)

    def test_the_runner_marks_the_job_active_under_its_canonical_name_and_done(self):
        with patch("markets.sector_performance_engine.run_fetch", return_value={"outcome": "current", "session_date": "2026-12-14"}), \
             patch("scheduling.scheduler_jobs.record_job_run"), patch("scheduling.scheduler_jobs._mark_job_started") as started, \
             patch("scheduling.scheduler_jobs._mark_job_done") as done:
            scheduler_jobs.run_sector_performance_job()
        started.assert_called_once_with("Sector & Industry Performance")
        done.assert_called_once_with("Sector & Industry Performance")

    def test_a_crash_still_marks_the_job_done(self):
        with patch("markets.sector_performance_engine.run_fetch", side_effect=RuntimeError("boom")), patch("scheduling.scheduler_jobs.log_sched_notification"), \
             patch("scheduling.scheduler_jobs.record_job_run"), patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done") as done:
            scheduler_jobs.run_sector_performance_job()
        done.assert_called_once_with("Sector & Industry Performance")


class TestSchedule:
    @staticmethod
    def registered(config):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=config):
                scheduler_engine.reload_scheduler()
                return scheduler_engine.scheduler.get_job("sector_performance_job")
        finally:
            scheduler_engine.reload_scheduler()

    @staticmethod
    def with_minutes(minutes, **extra):
        return {**ON, "SCHEDULING": {"SECTOR_PERFORMANCE": {"ENABLED": True, "INTERVAL_MINUTES": minutes, **extra}}}

    def test_the_job_runs_on_weekdays_during_us_hours_in_new_york_time(self):
        job = self.registered(ON)
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "9-17", "5")
        assert str(job.trigger.timezone) == str(time_engine.exchange_tz("NYSE")) == "America/New_York"

    @pytest.mark.parametrize("minutes, expected", [(15, "5-59/15"), (30, "5-59/30"), (60, "5")])
    def test_every_interval_settings_offers_builds_a_valid_trigger(self, minutes, expected):
        job = self.registered(self.with_minutes(minutes))
        assert {f.name: str(f) for f in job.trigger.fields}["minute"] == expected

    def test_it_is_not_registered_while_its_own_switch_is_off(self):
        assert self.registered({**ON, "SCHEDULING": {"SECTOR_PERFORMANCE": {"ENABLED": False, "INTERVAL_MINUTES": 60}}}) is None

    def test_it_is_not_registered_while_finviz_is_off(self):
        assert self.registered({**ON, "DATA_SOURCES": {"finviz": {"enabled": False}}}) is None
        assert self.registered({"SCHEDULING": ON["SCHEDULING"]}) is None

    @pytest.mark.parametrize("config, expected", [
        (ON, True), ({"SCHEDULING": ON["SCHEDULING"]}, False), ({"DATA_SOURCES": ON["DATA_SOURCES"]}, False),
        ({**ON, "DATA_SOURCES": {"finviz": {"enabled": False}}}, False),
        ({**ON, "SCHEDULING": {"SECTOR_PERFORMANCE": {"ENABLED": False}}}, False), ({}, False),
    ])
    def test_sector_performance_scheduled_needs_both_switches(self, config, expected):
        assert sector_performance_scheduled(config) is expected

    def test_the_manifest_names_the_job_once(self):
        assert JOB_GRAPH["sector_performance_job"]["label"] == "Sector & Industry Performance"
        assert CONFIG_KEY_TO_JOB["SECTOR_PERFORMANCE"] == "sector_performance_job"
        assert display_name_for_config_key("SECTOR_PERFORMANCE") == "Sector & Industry Performance"
        assert "sector_performance" in JOB_GRAPH["sector_performance_job"]["produces"]


class TestSettings:
    BLOCK = {"ENABLED": False, "INTERVAL_MINUTES": 15}

    def test_the_default_block_is_on_and_hourly(self):
        import config as _config
        assert _config.DEFAULT_CONFIG["SCHEDULING"]["SECTOR_PERFORMANCE"] == {"ENABLED": True, "INTERVAL_MINUTES": 60}

    def test_settings_save_round_trips_the_block(self, client, step_up_headers):
        import config as _config
        before = _config.load_config()["SCHEDULING"]["SECTOR_PERFORMANCE"]
        try:
            resp = client.post("/api/settings", json={"SCHEDULING": {"SECTOR_PERFORMANCE": self.BLOCK}}, headers=step_up_headers)
            assert resp.status_code == 200, resp.text
            assert _config.load_config()["SCHEDULING"]["SECTOR_PERFORMANCE"] == self.BLOCK
        finally:
            client.post("/api/settings", json={"SCHEDULING": {"SECTOR_PERFORMANCE": before}}, headers=step_up_headers)

    @pytest.mark.parametrize("field, value", [("INTERVAL_MINUTES", 7), ("INTERVAL_MINUTES", 0), ("INTERVAL_MINUTES", 45), ("INTERVAL_MINUTES", 15.5), ("ENABLED", "maybe")])
    def test_settings_save_refuses_a_bad_value(self, client, step_up_headers, field, value):
        resp = client.post("/api/settings", json={"SCHEDULING": {"SECTOR_PERFORMANCE": {**self.BLOCK, field: value}}}, headers=step_up_headers)
        assert resp.status_code == 422


class TestRoutes:
    def test_the_get_route_serves_the_empty_payload(self, client):
        resp = client.get("/api/markets/sector-performance")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success" and body["data"]["session_date"] is None and body["data"]["groups"] == []

    def test_the_get_route_serves_the_stored_payload(self, client):
        seed("sector", "Technology", "2026-12-11", sector="Technology", market_cap=5e12, stocks=100, change_pct=0.012, perf_quarter=0.1, perf_month=0.05)
        seed("industry", "Software", "2026-12-11", sector="Technology", market_cap=1e12, stocks=40, change_pct=0.02)
        data = client.get("/api/markets/sector-performance").json()["data"]
        assert data["session_date"] == "2026-12-11"
        assert [(g["group_type"], g["name"], g["sector"]) for g in data["groups"]] == [("industry", "Software", "Technology"), ("sector", "Technology", "Technology")]
        assert data["groups"][1]["change_pct"] == 0.012
        assert data["market"]["change_pct"] == pytest.approx(0.012)

    def test_the_get_route_hides_a_failure(self, client):
        with patch("markets.sector_performance_engine.assemble_payload", side_effect=RuntimeError("secret detail")):
            resp = client.get("/api/markets/sector-performance")
        assert resp.status_code == 500 and "secret detail" not in resp.text

    def test_run_queues_a_forced_run(self, client):
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/markets/sector-performance/run")
        assert resp.status_code == 200 and resp.json()["status"] == "success"
        assert add_task.call_args.args == (scheduler_engine.run_manual_job, "sector_performance_job", scheduler_jobs.run_sector_performance_job, True)

    def test_run_refuses_while_finviz_is_off(self, client, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {"enabled": False}}})
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/markets/sector-performance/run")
        assert resp.status_code == 409 and resp.json() == {"status": "disabled", "message": "Finviz is switched off in Settings → Data Sources."}
        add_task.assert_not_called()

    def test_run_refuses_while_finviz_is_cooling_down(self, client):
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        with patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/markets/sector-performance/run")
        assert resp.status_code == 409 and resp.json()["status"] == "disabled" and "cooling down" in resp.json()["message"]
        add_task.assert_not_called()

    def test_run_refuses_while_the_job_runs(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", side_effect=lambda job_id: job_id == "sector_performance_job"), \
             patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/markets/sector-performance/run")
        assert resp.status_code == 409 and resp.json()["status"] == "busy" and "Sector & Industry Performance is already running" in resp.json()["message"]
        add_task.assert_not_called()
