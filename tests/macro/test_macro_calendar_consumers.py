"""
tests/test_macro_calendar_consumers.py  ── MACRO CALENDAR READERS

Covers the consumers that read upcoming events through db_helpers.get_upcoming_macro_events():
  • ai_engine's 7-day Tier-1 radar: High impact only, soonest first, at most 12 rows, window [now, now + 7d]
  • the Market Sentiment page: urgent (48h, every currency), US and UK lists from one 7-day read
  • the Market Sentiment prompts: per-currency list in [now, now + 7d], soonest first, at most 5
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from pages import page_routes_macro
from ai_prompts.ai_engine import AIPromptEngine
from ai_prompts.ai_sentiment_engine import AISentimentPromptEngine
from db.database import get_connection

pytestmark = [pytest.mark.restore_tables("data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]

_STAMP = "%Y-%m-%d %H:%M:%S"


def _at(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime(_STAMP)


def _insert(conn, event_id, when, name, currency="USD", impact="High", forecast=None, previous=None,
            forecast_text=None, previous_text=None):
    conn.execute(
        "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, forecast_val, previous_val, "
        "forecast_text, previous_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, when, currency, impact, name, forecast, previous, forecast_text, previous_text),
    )


@pytest.fixture
def calendar():
    conn = get_connection()
    try:
        saved = [dict(r) for r in conn.execute("SELECT * FROM macro_calendar")]
        conn.execute("DELETE FROM macro_calendar")
        conn.commit()
    finally:
        conn.close()
    yield
    conn = get_connection()
    try:
        conn.execute("DELETE FROM macro_calendar")
        for row in saved:
            conn.execute(
                f"INSERT INTO macro_calendar ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values())
            )
        conn.commit()
    finally:
        conn.close()


def _seed(events):
    conn = get_connection()
    try:
        for index, event in enumerate(events):
            _insert(conn, f"zz-consumer-{index}", **event)
        conn.commit()
    finally:
        conn.close()


class TestAiEngineRadar:
    def _radar(self) -> list:
        text = AIPromptEngine()._get_macro_context()
        return [line for line in text.splitlines() if line.startswith("  - [")]

    def test_lists_only_high_impact_events_inside_the_window_soonest_first(self, calendar):
        _seed([
            {"when": _at(days=3), "name": "ZZ Later High", "currency": "GBP", "forecast": 4.5, "previous": 4.25},
            {"when": _at(hours=2), "name": "ZZ Sooner High", "forecast": 3.1, "previous": 3.0},
            {"when": _at(days=1), "name": "ZZ Medium", "impact": "Medium"},
            {"when": _at(days=9), "name": "ZZ Beyond Window"},
            {"when": _at(hours=-3), "name": "ZZ Already Past"},
        ])
        radar = self._radar()
        assert len(radar) == 2
        assert "USD ZZ Sooner High (Est: 3.10 | Prev: 3.00)" in radar[0]
        assert "GBP ZZ Later High" in radar[1]

    def test_a_vote_split_is_shown_as_written(self, calendar):
        _seed([{"when": _at(hours=2), "name": "ZZ MPC Vote", "currency": "GBP", "forecast_text": "7-0-2", "previous_text": "3-0-6"}])
        assert "GBP ZZ MPC Vote (Est: 7-0-2 | Prev: 3-0-6)" in self._radar()[0]

    def test_caps_the_radar_at_twelve_rows(self, calendar):
        _seed([{"when": _at(hours=1 + n), "name": f"ZZ High {n:02d}"} for n in range(15)])
        radar = self._radar()
        assert len(radar) == 12
        assert "ZZ High 00" in radar[0] and "ZZ High 11" in radar[-1]

    def test_no_events_leaves_the_heading_out(self, calendar):
        assert "7-Day Radar" not in AIPromptEngine()._get_macro_context()

    def test_an_unlabelled_regime_row_reads_as_unknown_without_a_unit(self, calendar):
        levels = {"us": None, "uk": {"label": "Raised", "yearly_rate": 24.0, "as_of": "2031-03-01"}}
        with patch("ai_prompts.ai_engine.latest_volatility_levels", return_value=levels):
            context = AIPromptEngine()._get_macro_context()
        assert "US: Unknown (yearly rate N/A) | UK: Raised (yearly rate 24.00%, 2031-03-01)" in context


class TestMarketSentimentPage:
    def _context(self, client) -> dict:
        real = page_routes_macro.templates.TemplateResponse
        captured = {}

        def spy(*args, **kwargs):
            captured.update(args[2] if len(args) > 2 else kwargs.get("context", {}))
            return real(*args, **kwargs)

        with patch.object(page_routes_macro.templates, "TemplateResponse", side_effect=spy):
            assert client.get("/market-sentiment").status_code == 200
        return captured

    _UNRATED = {"label": "Normal", "yearly_rate": None, "as_of": "2031-03-01"}

    @pytest.mark.parametrize("levels", [{"us": None, "uk": None}, {"us": _UNRATED, "uk": _UNRATED}])
    def test_missing_market_volatility_is_not_shown_as_a_number(self, client, calendar, levels):
        with patch.object(page_routes_macro, "latest_volatility_levels", return_value=levels):
            response = client.get("/market-sentiment")
        assert response.status_code == 200
        assert response.text.count("no reading</abbr>") == 2

    @pytest.mark.parametrize("uk_label, banner", [("Normal", "not available for every market"), ("Raised", "larger than usual in at least one market")])
    def test_the_banner_with_one_market_known(self, client, calendar, uk_label, banner):
        levels = {"us": None, "uk": {"label": uk_label, "yearly_rate": 24.0, "as_of": "2031-03-01"}}
        with patch.object(page_routes_macro, "latest_volatility_levels", return_value=levels):
            response = client.get("/market-sentiment")
        assert response.status_code == 200
        assert f"<strong>{banner}</strong>" in response.text
        assert "0.00% a year" not in response.text and ">None</abbr>" not in response.text

    def test_one_week_read_is_split_into_urgent_us_and_uk_lists(self, client, calendar):
        _seed([
            {"when": _at(hours=2), "name": "ZZ Urgent USD", "forecast": 3.1, "previous": 3.0},
            {"when": _at(hours=5), "name": "ZZ Urgent GBP", "currency": "GBP"},
            {"when": _at(days=4), "name": "ZZ Midweek USD"},
            {"when": _at(days=4, hours=1), "name": "ZZ Midweek GBP", "currency": "GBP", "impact": "Medium"},
            {"when": _at(days=9), "name": "ZZ Beyond Window"},
        ])
        context = self._context(client)
        names = lambda key: [e["event_name"] for e in context[key]]
        assert names("urgent_events") == ["ZZ Urgent USD", "ZZ Urgent GBP"]
        assert names("us_events") == ["ZZ Urgent USD", "ZZ Midweek USD"]
        assert [e["impact"] for e in context["uk_events"]] == ["High", "Medium"]
        assert names("uk_events") == ["ZZ Urgent GBP", "ZZ Midweek GBP"]

    def test_medium_events_are_listed_by_currency_but_never_urgent(self, client, calendar):
        _seed([
            {"when": _at(hours=2), "name": "ZZ Medium Soon USD", "impact": "Medium"},
            {"when": _at(hours=3), "name": "ZZ High Soon USD"},
        ])
        context = self._context(client)
        assert [e["event_name"] for e in context["urgent_events"]] == ["ZZ High Soon USD"]
        assert [e["event_name"] for e in context["us_events"]] == ["ZZ Medium Soon USD", "ZZ High Soon USD"]

    def test_events_are_enriched_for_the_template(self, client, calendar):
        _seed([{"when": _at(hours=2), "name": "ZZ Urgent USD", "forecast": 3.1, "previous": 3.0}])
        event = self._context(client)["urgent_events"][0]
        assert event["display_date"] and event["insight"]
        assert event["history"] == {}

    def test_a_vote_split_reaches_the_template_as_display_text(self, client, calendar):
        _seed([{"when": _at(hours=2), "name": "ZZ MPC Vote", "currency": "GBP", "forecast_text": "7-0-2", "previous": 3.0}])
        event = self._context(client)["urgent_events"][0]
        assert (event["forecast_display"], event["previous_display"]) == ("7-0-2", 3.0)
        assert event["insight"] == ""

    def test_an_empty_calendar_yields_empty_lists(self, client, calendar):
        context = self._context(client)
        assert context["urgent_events"] == [] and context["us_events"] == [] and context["uk_events"] == []


class TestSentimentPromptEvents:
    def test_each_currency_gets_its_own_events_soonest_first(self, calendar):
        _seed([
            {"when": _at(days=3), "name": "ZZ Third USD"},
            {"when": _at(days=1), "name": "ZZ First USD"},
            {"when": _at(days=2), "name": "ZZ Second USD"},
            {"when": _at(days=1), "name": "ZZ Only GBP", "currency": "GBP"},
            {"when": _at(days=9), "name": "ZZ Beyond Window"},
            {"when": _at(hours=-3), "name": "ZZ Already Past"},
        ])
        engine = AISentimentPromptEngine()
        assert [e["event_name"] for e in engine._upcoming_events("USD")] == ["ZZ First USD", "ZZ Second USD", "ZZ Third USD"]
        assert [e["event_name"] for e in engine._upcoming_events("GBP")] == ["ZZ Only GBP"]

    def test_keeps_the_five_soonest_and_ignores_every_other_impact_level(self, calendar):
        _seed([
            {"when": _at(hours=1 + n), "name": f"ZZ Event {n}", "impact": {0: "Low", 1: "Medium"}.get(n, "High")}
            for n in range(10)
        ])
        names = [e["event_name"] for e in AISentimentPromptEngine()._upcoming_events("USD")]
        assert names == [f"ZZ Event {n}" for n in (2, 3, 4, 5, 6)]

    def test_prompt_data_carries_the_events(self, calendar):
        _seed([{"when": _at(days=1), "name": "ZZ Prompt USD"}, {"when": _at(days=1), "name": "ZZ Prompt GBP", "currency": "GBP"}])
        engine = AISentimentPromptEngine()
        assert [e["event_name"] for e in engine._gather_us_data()["us_events"]] == ["ZZ Prompt USD"]
        assert [e["event_name"] for e in engine._gather_uk_data()["uk_events"]] == ["ZZ Prompt GBP"]

    def test_the_prompt_text_shows_a_vote_split(self, calendar):
        _seed([{"when": _at(days=1), "name": "ZZ MPC Vote", "currency": "GBP", "forecast_text": "7-0-2", "previous_text": "3-0-6"}])
        events = AISentimentPromptEngine()._upcoming_events("GBP")
        assert "forecast=7-0-2, prev=3-0-6" in AISentimentPromptEngine()._fmt_events(events)

    def test_a_failed_read_leaves_an_empty_list(self):
        with patch("ai_prompts.ai_sentiment_engine.get_upcoming_macro_events", side_effect=RuntimeError("db down")):
            assert AISentimentPromptEngine()._upcoming_events("USD") == []
