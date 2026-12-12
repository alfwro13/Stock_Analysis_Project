"""LSE Data bond yields: stored per day by the collector, read back as a stand-in only while recent and while LSE Data is on."""
from datetime import datetime, timezone

import pytest

from constants import DATA_SOURCE_YIELD_MAX_AGE_DAYS
from data_sources import gate as gate_module
from data_sources import lsedata, yields
from data_sources.gate import ProviderGate
from db import data_source_stores as stores
from db.database import get_connection

from .test_lsedata import KEY, LIMITS, FakeVendor, http_error

pytestmark = pytest.mark.restore_tables("bond_yields", "data_source_call_stats", "data_source_call_log", "data_source_state", "alert_state", "system_notifications")

NOW = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _lsedata_on(monkeypatch):
    monkeypatch.setattr(lsedata, "GATE", ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False))
    monkeypatch.setattr(lsedata, "_auth_refused", False)
    monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LIMITS)}})
    conn = get_connection()
    try:
        conn.execute("DELETE FROM bond_yields")
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


def serve(monkeypatch, *responses):
    fake = FakeVendor(*responses)
    monkeypatch.setattr(lsedata, "fetch_body", fake)
    return fake


def csv(*rows):
    return '"date","close"\n' + "".join('"%s",%s\n' % row for row in rows)


class TestCollect:
    def test_stores_the_closes_and_a_re_read_day_takes_the_newer_figure(self, monkeypatch):
        fake = serve(monkeypatch, csv(("2030-01-08", 4.40), ("2030-01-09", 4.50)), csv(("2030-01-09", 4.52), ("2030-01-10", 4.60)))
        assert yields.collect(yields.UK10Y, NOW) == 2
        assert "symbol=UK10Y" in fake.calls[0]["url"] and "to=2030-01-10" in fake.calls[0]["url"]
        assert yields.collect(yields.UK10Y, NOW) == 2
        assert [(r["date"], r["close"]) for r in stores.bond_yield_closes("UK10Y", "lsedata", "2030-01-01")] == [
            ("2030-01-08", 4.40), ("2030-01-09", 4.52), ("2030-01-10", 4.60)]

    def test_a_failed_call_returns_none_and_keeps_the_stored_rows(self, monkeypatch):
        serve(monkeypatch, csv(("2030-01-09", 4.50)), http_error(500))
        yields.collect(yields.US10Y, NOW)
        assert yields.collect(yields.US10Y, NOW) is None
        assert len(stores.bond_yield_closes("US10Y", "lsedata", "2030-01-01")) == 1

    def test_lsedata_off_makes_no_call(self, monkeypatch):
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, "enabled": False}}})
        fake = serve(monkeypatch)
        assert yields.collect(yields.UK10Y, NOW) is None and fake.calls == []


class TestLatest:
    def test_the_newest_close_with_its_date_and_source(self):
        stores.save_bond_yields("UK10Y", "lsedata", "2030-01-10 06:00:00", [("2030-01-08", 4.40), ("2030-01-09", 4.50)])
        found = yields.latest(yields.UK10Y, NOW)
        assert (found.value, found.source) == (4.50, "lsedata")
        assert datetime.fromtimestamp(found.as_of, timezone.utc).date().isoformat() == "2030-01-09"

    def test_the_series_are_kept_apart(self):
        stores.save_bond_yields("US10Y", "lsedata", "2030-01-10 06:00:00", [("2030-01-09", 4.10)])
        assert yields.latest(yields.UK10Y, NOW) is None

    def test_none_when_the_newest_is_older_than_the_limit(self):
        stale = f"2030-01-{10 - DATA_SOURCE_YIELD_MAX_AGE_DAYS - 1:02d}"
        stores.save_bond_yields("UK10Y", "lsedata", "2030-01-10 06:00:00", [(stale, 4.50)])
        assert yields.latest(yields.UK10Y, NOW) is None
        stores.save_bond_yields("UK10Y", "lsedata", "2030-01-10 06:00:00", [(f"2030-01-{10 - DATA_SOURCE_YIELD_MAX_AGE_DAYS:02d}", 4.45)])
        assert yields.latest(yields.UK10Y, NOW).value == 4.45

    def test_none_when_nothing_is_stored(self):
        assert yields.latest(yields.UK10Y, NOW) is None and yields.recent_closes(yields.UK10Y, NOW).empty

    def test_none_while_lsedata_is_off(self, monkeypatch):
        stores.save_bond_yields("UK10Y", "lsedata", "2030-01-10 06:00:00", [("2030-01-09", 4.50)])
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, "enabled": False}}})
        assert yields.latest(yields.UK10Y, NOW) is None
