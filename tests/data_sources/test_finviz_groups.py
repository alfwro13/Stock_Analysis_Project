"""finviz sector and industry performance (the groups page, custom view), on saved pages.

tests/data_sources/finviz_pages/ holds groups_sector.html and groups_industry.html, fetched on 2026-12-13 at about 07:40 UTC; only the table is kept.
"""
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pandas as pd
import pytest

from data_sources import finviz
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from db.database import get_connection
from tests.data_sources.test_finviz import LIMITS, http_error, page, serve

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols", "alert_state", "system_notifications")

CAPTURED_AT = datetime(2026, 12, 13, 7, 40, tzinfo=timezone.utc).timestamp()
SECTORS = "groups_sector.html"
INDUSTRIES = "groups_industry.html"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(LIMITS)}})
    monkeypatch.setattr(finviz.time, "time", lambda: CAPTURED_AT)
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


def stats():
    gate_module.flush()
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM data_source_call_stats WHERE source = 'finviz'").fetchall()]
    finally:
        conn.close()


def sector_page(drop=None, rows=None):
    """The saved sector page, with one column header removed or only the first `rows` body rows kept."""
    html = page(SECTORS)
    if drop:
        assert html.count(">%s<" % drop) >= 1
        html = re.sub(r"(<th[^>]*>)%s(<|\s)" % re.escape(drop), r"\1Renamed\2", html, count=1)
    if rows is not None:
        body = re.split(r"(?=<tr[ >])", html)
        header_and_rows = [part for part in body if part.startswith("<tr")]
        keep = header_and_rows[: rows + 1]
        html = "<html><body><table class=\"groups_table\">" + "".join(keep) + "</table></body></html>"
    return html


class TestGroupPerformance:
    def test_the_saved_sector_page_gives_the_eleven_sectors(self, monkeypatch):
        serve(monkeypatch, page(SECTORS))
        rows = finviz.group_performance("Sector")
        assert len(rows) == 11
        assert len({r["name"] for r in rows}) == 11

    def test_the_saved_industry_page_gives_144_industries(self, monkeypatch):
        serve(monkeypatch, page(INDUSTRIES))
        rows = finviz.group_performance("Industry")
        assert len(rows) == 144
        assert len({r["name"] for r in rows}) == 144

    def test_figures_are_in_dollars_fractions_and_counts(self, monkeypatch):
        serve(monkeypatch, page(SECTORS))
        row = next(r for r in finviz.group_performance("Sector") if r["name"] == "Basic Materials")
        assert row["market_cap"] == pytest.approx(2613.24e9)
        assert row["change_pct"] == pytest.approx(0.0018)
        assert row["perf_week"] == pytest.approx(-0.0488)
        assert row["stocks"] == 298

    def test_every_figure_the_page_carries_is_a_key_of_each_row(self, monkeypatch):
        serve(monkeypatch, page(SECTORS))
        for row in finviz.group_performance("Sector"):
            assert set(row) == {"name", *finviz.GROUP_COLUMNS.values()}

    def test_finvizs_financial_sector_gets_yahoos_name(self, monkeypatch):
        serve(monkeypatch, page(SECTORS))
        names = {r["name"] for r in finviz.group_performance("Sector")}
        assert "Financial Services" in names and "Financial" not in names

    def test_industry_names_are_kept_as_finviz_has_them(self, monkeypatch):
        serve(monkeypatch, page(INDUSTRIES))
        names = {r["name"] for r in finviz.group_performance("Industry")}
        assert all(name == name.strip() and name for name in names)
        assert "Financial Services" not in names

    def test_one_request_goes_to_the_groups_path_with_the_custom_view(self, monkeypatch):
        fake = serve(monkeypatch, page(SECTORS))
        finviz.group_performance("Sector")
        assert len(fake.calls) == 1
        url = urlsplit(fake.calls[0]["url"])
        query = parse_qs(url.query)
        assert url.path == "/groups"
        assert query["g"] == ["sector"] and query["v"] == ["152"]
        assert len(query["c"][0].split(",")) == len(finviz.GROUP_COLUMNS) + 2

    def test_the_industry_request_asks_for_industries(self, monkeypatch):
        fake = serve(monkeypatch, page(INDUSTRIES))
        finviz.group_performance("Industry")
        assert parse_qs(urlsplit(fake.calls[0]["url"]).query)["g"] == ["industry"]

    def test_an_answered_page_is_one_recorded_call_and_a_parse_success(self, monkeypatch):
        serve(monkeypatch, page(SECTORS))
        with patch.object(finviz.health, "parse_ok") as ok, patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.group_performance("Sector") is not None
        ok.assert_called_once()
        failed.assert_not_called()
        assert sum(r["ok"] for r in stats()) == 1

    @pytest.mark.parametrize("html", [
        pytest.param(lambda: sector_page(drop="Perf Quart"), id="a missing column"),
        pytest.param(lambda: sector_page(rows=5), id="too few rows"),
        pytest.param(lambda: "<html><body><p>Moved</p></body></html>", id="no table"),
    ])
    def test_a_changed_page_is_none_a_failed_call_and_a_parse_failure(self, monkeypatch, html):
        serve(monkeypatch, html())
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.group_performance("Sector") is None
        failed.assert_called_once()
        rows = stats()
        assert sum(r["ok"] for r in rows) == 0 and sum(r["failed"] for r in rows) == 1

    def test_a_429_is_none_and_opens_the_cooldown(self, monkeypatch):
        fake = serve(monkeypatch, http_error(429, {"retry-after": "30"}))
        assert finviz.group_performance("Sector") is None
        assert finviz.GATE.cooling
        assert finviz.group_performance("Sector") is None
        assert len(fake.calls) == 1

    def test_a_timeout_is_none_without_a_cooldown_or_parse_failure(self, monkeypatch):
        import requests
        serve(monkeypatch, requests.Timeout("slow"))
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.group_performance("Sector") is None
        failed.assert_not_called()
        assert not finviz.GATE.cooling


class TestGroupRows:
    COLUMNS = ["Name", *finviz.GROUP_COLUMNS]

    def frame(self, *records):
        return pd.DataFrame(records, columns=self.COLUMNS)

    @staticmethod
    def record(name, market_cap="1.00B", change="1.00%"):
        return [name, market_cap, "10", change] + ["-"] * (len(finviz.GROUP_COLUMNS) - 3)

    def test_a_group_without_a_return_or_market_value_is_left_out(self):
        frame = self.frame(self.record("A"), self.record("B", change="-"), self.record("C", market_cap="-"))
        with patch.dict(finviz.GROUP_MINIMUM, {"Industry": 1}):
            rows = finviz.group_rows(frame, "Industry")
        assert [r["name"] for r in rows] == ["A"]

    def test_too_few_rows_is_an_error(self):
        with pytest.raises(ValueError):
            finviz.group_rows(self.frame(self.record("A")), "Sector")

    def test_a_missing_column_is_an_error(self):
        with pytest.raises(KeyError):
            finviz.group_rows(self.frame(self.record("A")).drop(columns=["Perf Month"]), "Industry")

    def test_the_financial_rename_applies_to_sectors_only(self):
        frame = self.frame(self.record("Financial"))
        with patch.dict(finviz.GROUP_MINIMUM, {"Sector": 1, "Industry": 1}):
            assert finviz.group_rows(frame, "Sector")[0]["name"] == "Financial Services"
            assert finviz.group_rows(frame, "Industry")[0]["name"] == "Financial"
