"""LSE Data dividends and splits: the stored UK ex-dividend date behind a blank Yahoo one, and the corporate-action answer when Yahoo's call fails."""
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from constants import DATA_SOURCE_DIVIDENDS_MAX_AGE_DAYS
from data_sources import dividends, lsedata, router
from data_sources.fundamentals import resolve_fundamentals
from data_sources.types import Dataset
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("dividend_events", "data_source_symbols")

UK = "ZZDIV.L"
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
INFO = {"quoteType": "ETF", "currency": "GBp", "marketCap": 1e9}


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


def dividend(offset, amount=7.5):
    return {"ex_date": day(offset), "amount": amount, "frequency": "Quarterly", "record_date": day(offset + 1), "payment_date": day(offset + 20), "special": False}


def answer(rows, splits=(), unit="GBX"):
    return json.dumps({"dividends": {"unit": unit, "status": "ok" if rows else "none", "rows": rows}, "splits": list(splits)})


@pytest.fixture(autouse=True)
def vendor(monkeypatch):
    """`body` is the next answer of the vendor's factors call (an exception is raised); `sent` the parameters it got."""
    v = SimpleNamespace(body=answer([]), sent=[], on=True)

    def request(path, params, *, dataset, download=False):
        v.sent.append((path, params))
        if isinstance(v.body, Exception):
            raise v.body
        return v.body, {}

    monkeypatch.setattr(lsedata, "request", request)
    monkeypatch.setattr(lsedata, "limits", lambda: {"enabled": v.on})
    monkeypatch.setattr(lsedata.ADAPTER, "unavailable", lambda: None if v.on else "disabled")
    store.save_symbol(UK, "lsedata", "ZZDIV", "GBp", "verified", store.utc_stamp(NOW))
    return v


def resolved(info=INFO, ticker=UK):
    return resolve_fundamentals(ticker, info, info["quoteType"], info["currency"])["ex_dividend_date"]


class TestExDividendDate:
    @pytest.mark.parametrize("offsets,expected", [((-90, 5, 95), 5), ((-180, -90), -90), ((0, -90), 0), ((-366,), None), ((), None)])
    def test_the_next_date_else_the_latest_one_under_a_year_old(self, vendor, offsets, expected):
        vendor.body = answer([dividend(o) for o in offsets])
        assert dividends.collect(UK) == len(offsets)
        found = resolved()
        assert (found.value, found.source) == ((day(expected), "lsedata") if expected is not None else (None, "yahoo"))

    def test_a_yahoo_date_is_kept(self, vendor):
        vendor.body = answer([dividend(5)])
        dividends.collect(UK)
        found = resolved({**INFO, "exDividendDate": day(-30), "dividendYield": 2.0})
        assert (found.value, found.source) == (day(-30), "yahoo")

    def test_over_age_rows_and_a_switched_off_source_fill_nothing(self, vendor):
        vendor.body = answer([dividend(5)])
        dividends.collect(UK, NOW - timedelta(days=DATA_SOURCE_DIVIDENDS_MAX_AGE_DAYS, minutes=1))
        assert resolved().value is None
        dividends.collect(UK)
        assert resolved().value == day(5)
        vendor.on = False
        assert resolved().value is None

    def test_a_moved_announcement_replaces_the_old_date(self, vendor):
        vendor.body = answer([dividend(5), dividend(-90)])
        dividends.collect(UK)
        vendor.body = answer([dividend(12), dividend(-90)])
        dividends.collect(UK)
        assert resolved().value == day(12)

    def test_amounts_are_stored_with_the_vendors_unit(self, vendor):
        vendor.body = answer([dividend(5, 39.07)])
        dividends.collect(UK)
        conn = get_connection()
        try:
            found = conn.execute("SELECT amount, currency, pay_date FROM dividend_events WHERE ticker = ?", (UK,)).fetchone()
        finally:
            conn.close()
        assert tuple(found) == (39.07, "GBX", day(25))

    def test_a_failed_call_or_an_unverified_symbol_keeps_the_stored_rows(self, vendor):
        vendor.body = answer([dividend(5)])
        dividends.collect(UK)
        for body in (lsedata.LseDataError(500, "unknown"), "not json", "[]"):
            vendor.body = body
            assert dividends.collect(UK) is None
        store.save_symbol(UK, "lsedata", "ZZDIV", "GBp", "price_mismatch", store.utc_stamp(NOW))
        vendor.sent.clear()
        assert not dividends.collectable(UK) and dividends.collect(UK) is None and vendor.sent == []
        assert resolved().value == day(5)

    def test_only_london_tickers_are_collected(self):
        assert dividends.collectable(UK) and not dividends.collectable("KO") and not dividends.collectable("ZZDIV.DE")


class TestCorporateActions:
    def _get(self, monkeypatch, ticker, yahoo=None):
        from data_sources.yahoo_engine import yahoo_engine
        monkeypatch.setattr(yahoo_engine, "get_ticker_actions", lambda t: yahoo)
        return router.get(Dataset.CORPORATE_ACTIONS, ticker, purpose="store")

    def test_a_failed_yahoo_call_is_answered_in_yahoos_shape(self, vendor, monkeypatch):
        split = {"date": "2026-05-11", "price_factor": 0.25, "type": "split", "volume_factor": 4.0}
        vendor.body = answer([{**dividend(0), "ex_date": "2026-12-01", "amount": 0.53}], [split], "USD")
        found = self._get(monkeypatch, "BRK-B")
        assert vendor.sent == [("factors", {"market": "us_stocks", "symbol": "BRK.B"})]
        assert found.source == "lsedata" and [d.date() for d in found.value.index] == [date(2026, 5, 11), date(2026, 12, 1)]
        assert found.value["Stock Splits"].tolist() == [4.0, 0.0] and found.value["Dividends"].tolist() == [0.0, 0.53]

    def test_no_actions_is_an_empty_answer(self, vendor, monkeypatch):
        assert self._get(monkeypatch, UK).value.empty

    def test_yahoo_answering_even_empty_asks_nobody_else(self, vendor, monkeypatch):
        found = self._get(monkeypatch, "KO", pd.DataFrame())
        assert found.source == "yahoo" and vendor.sent == []

    def test_no_source_answering_is_none(self, vendor, monkeypatch):
        vendor.body = lsedata.LseDataError(404, "symbol-unknown")
        assert self._get(monkeypatch, "KO") is None
