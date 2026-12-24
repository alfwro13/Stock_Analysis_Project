"""LSE Data adapter: request gate (pacing, budget, 429, key latch), UK daily bars, statements and symbol verification, all on invented vendor responses."""
import json
import logging
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import requests

from data_sources import bar_fills, lsedata
from data_sources import gate as gate_module
from data_sources.gate import BreakerOpenError, GateBusyError, ProviderGate
from data_sources.splice import FilledBar
from data_sources.types import Dataset, Market
from db import data_sources as store
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols", "alert_state", "system_notifications",
                                        "daily_bar_fills", "data_provenance")

KEY = "sentinel-key-4f8a91c2"
BARS_HEADER = '"time","open","high","low","close","volume","trades","date"\n'
LIMITS = {"enabled": True, "calls_per_minute": 0, "rows_per_day": 0, "concurrent_downloads": 0}


def bars_csv(rows):
    """rows: (date, close) pairs in the vendor's candle layout."""
    lines = ['"%s",%s,%s,%s,%s,1000,12,"%s"' % (d, c, c, c, c, d) for d, c in rows]
    return BARS_HEADER + "\n".join(lines) + "\n"


def pairs_json(symbol="BP.", name="BP p.l.c.", active=True, unit="GBX"):
    return json.dumps({"pairs": [{"symbol": symbol, "name": name, "active": active, "stock_details": {"price_unit": unit}}]})


def http_error(status, code=None, retry_after=None, headers=None):
    error = requests.HTTPError("HTTP %s" % status, response=SimpleNamespace(status_code=status))
    error.error_body = json.dumps({"code": code, "message": "invented message"}).encode() if code else b""
    error.sent_headers = dict(headers or {})
    if retry_after is not None:
        error.sent_headers["retry-after"] = str(retry_after)
    return error


class FakeVendor:
    """Stands in for fetch_body: answers from a queue (a string body, or an exception to raise) and records each request."""

    def __init__(self, *responses, rows=None):
        self.responses = list(responses)
        self.calls = []
        self.rows = rows

    def __call__(self, url, headers, **kwargs):
        self.calls.append({"url": url, "headers": dict(headers), **kwargs})
        item = self.responses.pop(0)
        out = kwargs.get("response_headers")
        if isinstance(item, Exception):
            if out is not None:
                out.clear()
                out.update(getattr(item, "sent_headers", {}))
            raise item
        if out is not None:
            out.clear()
            if self.rows is not None:
                out["x-export-rows"] = str(self.rows)
        return item


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    fresh = ProviderGate("lsedata", cooldown_seconds=60, persist_cooldown=False)
    monkeypatch.setattr(lsedata, "GATE", fresh)
    monkeypatch.setattr(lsedata, "_auth_refused", False)
    monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": dict(LIMITS)}})
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


def vendor(monkeypatch, *responses, rows=None):
    fake = FakeVendor(*responses, rows=rows)
    monkeypatch.setattr(lsedata, "fetch_body", fake)
    return fake


def set_limits(monkeypatch, **changes):
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {**LIMITS, **changes}}})


def stats():
    gate_module.flush()
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM data_source_call_stats WHERE source = 'lsedata'").fetchall()]
    finally:
        conn.close()


def verified(ticker="BP.L", symbol="BP.", currency="GBp"):
    store.save_symbol(ticker, "lsedata", symbol, currency, "verified", "2031-01-02 00:00:00")


class TestSymbolCandidates:
    @pytest.mark.parametrize("ticker, expected", [
        ("BP.L", ["BP", "BP."]),
        ("BT-A.L", ["BT.A"]),
        ("LLOY.L", ["LLOY", "LLOY."]),
        ("BRK-B", ["BRK.B"]),
        ("AAPL", ["AAPL"]),
    ])
    def test_candidates(self, ticker, expected):
        assert lsedata.market_symbol_candidates(ticker) == expected

    def test_market_for(self):
        assert lsedata.market_for("BP.L") == "uk_stocks"
        assert lsedata.market_for("AAPL") == "us_stocks"


class TestRequest:
    def test_success_sends_the_key_header_and_records_rows(self, monkeypatch):
        fake = vendor(monkeypatch, "body", rows=250)
        body, headers = lsedata.request("export", {"symbol": "BP."}, dataset="daily_bars", download=True)
        assert body == "body"
        assert fake.calls[0]["headers"] == {"X-API-Key": KEY}
        assert fake.calls[0]["url"].startswith("https://download.londonstrategicedge.com/v3/export?symbol=BP.")
        rows = stats()
        assert len(rows) == 1
        assert (rows[0]["calls"], rows[0]["ok"], rows[0]["rows"]) == (1, 1, 250)

    def test_a_missing_rows_header_counts_zero(self, monkeypatch):
        vendor(monkeypatch, "body")
        lsedata.request("pairs", {}, dataset="pairs")
        assert stats()[0]["rows"] == 0

    def test_no_key_raises_without_sending(self, monkeypatch):
        fake = vendor(monkeypatch)
        monkeypatch.setenv("LSE_DATA_API_KEY", "  ")
        with pytest.raises(lsedata.LseDataError) as caught:
            lsedata.request("pairs", {}, dataset="pairs")
        assert caught.value.code == "no-key"
        assert fake.calls == []

    def test_429_trips_the_gate_for_the_retry_after_seconds(self, monkeypatch):
        vendor(monkeypatch, http_error(429, "rate-limit-exceeded", retry_after=120))
        with pytest.raises(lsedata.LseDataError) as caught:
            lsedata.request("pairs", {}, dataset="pairs")
        assert (caught.value.status, caught.value.code) == (429, "rate-limit-exceeded")
        assert lsedata.GATE.cooling
        with pytest.raises(BreakerOpenError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert stats()[0]["rate_limited"] == 1

    def test_429_without_retry_after_uses_the_gate_default_and_a_huge_value_is_capped(self, monkeypatch):
        seen = []
        monkeypatch.setattr(lsedata.GATE, "trip", lambda reason, *, cooldown_seconds=None: seen.append(cooldown_seconds) or True)
        vendor(monkeypatch, http_error(429, "slow-down"), http_error(429, "slow-down", retry_after=10 ** 7))
        for _ in range(2):
            with pytest.raises(lsedata.LseDataError):
                lsedata.request("pairs", {}, dataset="pairs")
        assert seen == [60, lsedata.MAX_COOLDOWN_SECONDS]

    def test_401_latches_the_key_so_the_next_call_is_not_sent(self, monkeypatch):
        fake = vendor(monkeypatch, http_error(401, "key-unknown"))
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert len(fake.calls) == 1
        with pytest.raises(lsedata.LseDataError) as caught:
            lsedata.request("pairs", {}, dataset="pairs")
        assert caught.value.code == "key-refused-earlier"
        assert len(fake.calls) == 1
        assert store.get_state("lsedata")["auth_failed_at"]

    @pytest.mark.parametrize("code", sorted(lsedata.AUTH_CODES))
    def test_each_auth_code_latches_even_on_another_status(self, monkeypatch, code):
        vendor(monkeypatch, http_error(403, code))
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert lsedata._auth_refused is True

    def test_a_new_key_sends_again_once_saved(self, monkeypatch):
        """The latch holds until a save clears it (the key route calls clear_auth_refusal), then the new key goes out."""
        fake = vendor(monkeypatch, http_error(401, "key-unknown"), "ok body")
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        monkeypatch.setenv("LSE_DATA_API_KEY", "another-key-99")
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert len(fake.calls) == 1
        lsedata.clear_auth_refusal()
        assert lsedata.request("pairs", {}, dataset="pairs")[0] == "ok body"
        assert fake.calls[1]["headers"] == {"X-API-Key": "another-key-99"}

    def test_clear_auth_refusal_unlatches_and_clears_the_stamp(self, monkeypatch):
        fake = vendor(monkeypatch, http_error(401, "key-unknown"), "fine")
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        lsedata.clear_auth_refusal()
        assert store.get_state("lsedata")["auth_failed_at"] is None
        assert lsedata.request("pairs", {}, dataset="pairs")[0] == "fine"
        assert len(fake.calls) == 2

    def test_a_non_auth_failure_does_not_latch(self, monkeypatch):
        fake = vendor(monkeypatch, http_error(500, "server-error"), "fine")
        with pytest.raises(lsedata.LseDataError):
            lsedata.request("pairs", {}, dataset="pairs")
        assert lsedata.request("pairs", {}, dataset="pairs")[0] == "fine"
        assert len(fake.calls) == 2
        assert stats()[0]["failed"] == 1

    def test_data_unavailable_is_recorded_ok_and_the_caller_gets_no_data(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "data-unavailable"))
        assert lsedata.ADAPTER.earnings_calendar("BP.L") == []
        row = stats()[0]
        assert (row["calls"], row["ok"], row["failed"]) == (1, 1, 0)

    def test_an_unknown_symbol_is_failed_but_not_counted_toward_the_failure_streak(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "symbol-unknown"), http_error(500, "server-error"))
        for _ in range(2):
            with pytest.raises(lsedata.LseDataError):
                lsedata.request("pairs", {}, dataset="pairs")
        assert stats()[0]["failed"] == 2
        assert store.get_state("lsedata")["consecutive_failures"] == 1

    def test_data_unavailable_still_raises_from_request(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "data-unavailable"))
        with pytest.raises(lsedata.LseDataError) as raised:
            lsedata.request("reference/export", {}, dataset="earnings_dates")
        assert raised.value.code == "data-unavailable"

    def test_a_server_error_is_still_recorded_failed(self, monkeypatch):
        vendor(monkeypatch, http_error(500))
        assert lsedata.ADAPTER.earnings_calendar("BP.L") is None
        row = stats()[0]
        assert (row["calls"], row["ok"], row["failed"]) == (1, 0, 1)

    def test_the_key_never_reaches_logs_or_exception_text(self, monkeypatch, caplog):
        vendor(monkeypatch, http_error(401, "key-unknown"), requests.ConnectionError("connect failed for key " + KEY))
        caplog.set_level(logging.DEBUG)
        texts = []
        with pytest.raises(lsedata.LseDataError) as first:
            lsedata.request("pairs", {}, dataset="pairs")
        texts.append(str(first.value))
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        with pytest.raises(lsedata.LseDataError) as second:
            lsedata.request("pairs", {}, dataset="pairs")
        texts.append(str(second.value))
        with pytest.raises(lsedata.LseDataError) as third:
            monkeypatch.setattr(lsedata, "_auth_refused", True)
            lsedata.request("pairs", {}, dataset="pairs")
        texts.append(str(third.value))
        assert all(KEY not in t for t in texts)
        assert KEY not in caplog.text
        assert "HTTP 401, key-unknown" in texts[0]
        assert "ConnectionError" in texts[1]

    def test_an_unreadable_or_odd_refusal_body_gives_a_fixed_code(self):
        garbled = requests.HTTPError("x", response=SimpleNamespace(status_code=400))
        garbled.error_body = b"<html>not json</html>"
        assert lsedata._refusal_code(garbled) == "unreadable"
        odd = requests.HTTPError("x", response=SimpleNamespace(status_code=400))
        odd.error_body = json.dumps({"code": "Bad Code With Spaces " + KEY}).encode()
        assert lsedata._refusal_code(odd) == "unknown"

    def test_the_row_budget_refuses_downloads_once_spent(self, monkeypatch):
        set_limits(monkeypatch, rows_per_day=100)
        fake = vendor(monkeypatch, "a", "b", rows=100)
        assert lsedata.request("export", {}, dataset="daily_bars", download=True)[0] == "a"
        gate_module.flush()
        with pytest.raises(lsedata.LseDataError) as caught:
            lsedata.request("export", {}, dataset="daily_bars", download=True)
        assert caught.value.code == "row-budget-spent"
        assert len(fake.calls) == 1
        assert lsedata.request("pairs", {}, dataset="pairs")[0] == "b"

    def test_a_zero_budget_means_no_limit(self, monkeypatch):
        fake = vendor(monkeypatch, "a", "b", rows=10 ** 9)
        for _ in range(2):
            lsedata.request("export", {}, dataset="daily_bars", download=True)
            gate_module.flush()
        assert len(fake.calls) == 2

    def test_a_download_waits_on_the_concurrency_slot_and_gives_up(self, monkeypatch):
        set_limits(monkeypatch, concurrent_downloads=1)
        monkeypatch.setattr(lsedata, "DATA_SOURCE_SLOT_TIMEOUT_SECONDS", 0.05)
        fake = vendor(monkeypatch)
        with lsedata.GATE.concurrency(1, 1):
            with pytest.raises(GateBusyError):
                lsedata.request("export", {}, dataset="daily_bars", download=True)
        assert fake.calls == []

    def test_calls_per_minute_sets_the_pacing_interval(self, monkeypatch):
        set_limits(monkeypatch, calls_per_minute=30)
        seen = []
        monkeypatch.setattr(lsedata.GATE, "pace", lambda interval=None: seen.append(interval))
        vendor(monkeypatch, "x")
        lsedata.request("pairs", {}, dataset="pairs")
        assert seen == [pytest.approx(60.0 / (30 * lsedata.DATA_SOURCE_PACING_HEADROOM))]

    def test_zero_calls_per_minute_does_not_pace(self, monkeypatch):
        seen = []
        monkeypatch.setattr(lsedata.GATE, "pace", lambda interval=None: seen.append(interval))
        vendor(monkeypatch, "x")
        lsedata.request("pairs", {}, dataset="pairs")
        assert seen == [0.0]


class TestAdapterState:
    def test_capabilities_are_uk_daily_bars_corporate_actions_and_fx_rates(self):
        assert lsedata.ADAPTER.capabilities == {Dataset.DAILY_BARS: frozenset({Market.UK}), Dataset.CORPORATE_ACTIONS: frozenset({Market.UK, Market.US}),
                                                Dataset.FX_RATE: frozenset({Market.OTHER})}

    def test_unavailable_states(self, monkeypatch):
        adapter = lsedata.ADAPTER
        assert adapter.unavailable() is None
        set_limits(monkeypatch, enabled=False)
        assert adapter.unavailable() == "disabled"
        set_limits(monkeypatch)
        monkeypatch.setenv("LSE_DATA_API_KEY", "")
        assert adapter.unavailable() == "no API key"
        monkeypatch.setenv("LSE_DATA_API_KEY", KEY)
        monkeypatch.setattr(lsedata, "_auth_refused", True)
        assert adapter.unavailable() == "API key refused"
        monkeypatch.setattr(lsedata, "_auth_refused", False)
        lsedata.GATE.trip("slow", cooldown_seconds=30)
        assert adapter.unavailable() == "cooling down"

    def test_fetch_refuses_other_datasets(self):
        with pytest.raises(ValueError):
            lsedata.ADAPTER.fetch(Dataset.STATEMENTS, "BP.L")


class TestDailyBars:
    def test_unverified_symbol_returns_none_without_sending(self, monkeypatch):
        fake = vendor(monkeypatch)
        assert lsedata.ADAPTER.daily_bars("BP.L") is None
        store.save_symbol("BP.L", "lsedata", "BP.", "GBp", "price_mismatch", "2031-01-02 00:00:00")
        assert lsedata.ADAPTER.daily_bars("BP.L") is None
        assert fake.calls == []

    def test_verified_symbol_returns_the_candles_frame(self, monkeypatch):
        verified()
        fake = vendor(monkeypatch, bars_csv([("2031-01-03", 450.5), ("2031-01-02", 448.0)]), rows=2)
        frame = lsedata.ADAPTER.daily_bars("BP.L")
        assert list(frame.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert frame.index.name == "Date"
        assert list(frame["Close"]) == [448.0, 450.5]
        assert frame.index.is_monotonic_increasing
        assert frame.attrs["adjustment"] == "split"
        assert frame.attrs["session"] == "regular"
        assert frame.attrs["currency"] == "GBp"
        assert "symbol=BP." in fake.calls[0]["url"] and "market=uk_stocks" in fake.calls[0]["url"]

    def test_data_unavailable_is_an_authoritative_empty_frame(self, monkeypatch):
        verified()
        vendor(monkeypatch, http_error(404, "data-unavailable"))
        frame = lsedata.ADAPTER.daily_bars("BP.L")
        assert frame is not None and frame.empty
        assert frame.attrs["currency"] == "GBp"

    def test_symbol_unknown_is_none(self, monkeypatch):
        verified()
        vendor(monkeypatch, http_error(404, "symbol-unknown"))
        assert lsedata.ADAPTER.daily_bars("BP.L") is None

    def test_other_failures_are_none(self, monkeypatch):
        verified()
        vendor(monkeypatch, requests.ConnectionError("down"), http_error(500))
        assert lsedata.ADAPTER.daily_bars("BP.L") is None
        assert lsedata.ADAPTER.daily_bars("BP.L") is None

    def test_a_tripped_gate_is_none(self, monkeypatch):
        verified()
        vendor(monkeypatch)
        lsedata.GATE.trip("slow", cooldown_seconds=30)
        assert lsedata.ADAPTER.daily_bars("BP.L") is None

    def test_null_markers_become_nan(self, monkeypatch):
        verified()
        body = BARS_HEADER + '"2031-01-02",\\N,\\N,\\N,448.0,\\N,,"2031-01-02"\n'
        vendor(monkeypatch, body)
        frame = lsedata.ADAPTER.daily_bars("BP.L")
        assert pd.isna(frame["Open"].iloc[0]) and pd.isna(frame["Volume"].iloc[0])
        assert frame["Close"].iloc[0] == 448.0

    def test_fetch_wraps_the_frame(self, monkeypatch):
        verified()
        vendor(monkeypatch, bars_csv([("2031-01-02", 448.0)]))
        fetched = lsedata.ADAPTER.fetch(Dataset.DAILY_BARS, "BP.L")
        assert fetched.source == "lsedata" and fetched.currency == "GBp"
        assert fetched.as_of == pd.Timestamp("2031-01-02").timestamp()


class TestCsvRows:
    def test_null_markers_and_empty_cells_become_none(self):
        rows = lsedata._csv_rows('"a","b","c"\n1,\\N,\n')
        assert rows == [{"a": "1", "b": None, "c": None}]


REPORTS = (
    '"report_type","date","fiscal_year","period","reported_currency","data"\n'
    '"income","2030-12-31","2030","FY","GBP","{""revenue"": 10}"\n'
    '"balance","2030-12-31","2030","FY","GBP","{""assets"": 99}"\n'
    '"income","2030-09-30","2030","Q3","GBP","not json"\n'
    '"income","2030-06-30","2030","Q2",\\N,""\n'
)


class TestStatements:
    def test_all_reports_with_parsed_data(self, monkeypatch):
        fake = vendor(monkeypatch, REPORTS)
        reports = lsedata.ADAPTER.statements("BP.L")
        assert [r["report_type"] for r in reports] == ["income", "balance", "income", "income"]
        assert reports[0]["data"] == {"revenue": 10}
        assert reports[2]["data"] is None
        assert reports[3]["reported_currency"] is None and reports[3]["data"] == {}
        assert "dataset=financial_reports" in fake.calls[0]["url"] and "symbol=BP.L" in fake.calls[0]["url"]

    def test_filters_by_type_and_period_locally(self, monkeypatch):
        vendor(monkeypatch, REPORTS, REPORTS, REPORTS)
        assert [r["period"] for r in lsedata.ADAPTER.statements("BP.L", report_type="income")] == ["FY", "Q3", "Q2"]
        assert [r["report_type"] for r in lsedata.ADAPTER.statements("BP.L", period="fy")] == ["income", "balance"]
        only = lsedata.ADAPTER.statements("BP.L", report_type="balance", period="FY")
        assert len(only) == 1 and only[0]["data"] == {"assets": 99}

    def test_data_unavailable_is_empty_and_failure_is_none(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "data-unavailable"), http_error(500))
        assert lsedata.ADAPTER.statements("BP.L") == []
        assert lsedata.ADAPTER.statements("BP.L") is None


NO_PAIRS = json.dumps({"pairs": []})
LOCAL_DATES = ["2031-01-02", "2031-01-03", "2031-01-06", "2031-01-07"]


@pytest.fixture
def local_env(monkeypatch):
    """Local Yahoo data for BP.L: name, native currency and four daily closes; each piece can be overridden by a test."""
    state = {
        "name": "BP p.l.c.", "currency": "GBp",
        "closes": pd.Series([450.0, 452.0, 451.0, 455.0], index=pd.DatetimeIndex(LOCAL_DATES, tz="UTC")),
    }
    monkeypatch.setattr("db.helpers.get_company_names", lambda tickers: {tickers[0]: state["name"]} if state["name"] else {})
    monkeypatch.setattr("accounts.accounts_engine.native_currencies", lambda tickers: {tickers[0]: state["currency"]})
    monkeypatch.setattr("helpers.price_history_helpers.load_daily_close", lambda ticker, read_only=False, **kw: state["closes"])
    return state


def saved(ticker="BP.L"):
    return store.get_symbol(ticker, "lsedata")


class TestVerifySymbol:
    def test_matching_name_currency_and_prices_verify(self, monkeypatch, local_env):
        fake = vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv(zip(LOCAL_DATES, [450.5, 451.5, 451.2, 454.0])))
        assert lsedata.verify_symbol("BP.L") == "verified"
        row = saved()
        assert (row["source_symbol"], row["currency"], row["status"]) == ("BP.", "GBp", "verified")
        assert row["verified_at"] == row["checked_at"]
        assert "from=2030-12-17" in fake.calls[2]["url"] and "to=2031-01-07" in fake.calls[2]["url"]

    def test_first_candidate_missing_tries_the_dot_form(self, monkeypatch, local_env):
        fake = vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv(zip(LOCAL_DATES, [450.0, 452.0, 451.0, 455.0])))
        assert lsedata.verify_symbol("BP.L") == "verified"
        assert "symbol=BP&" in fake.calls[0]["url"] and "symbol=BP." in fake.calls[1]["url"]

    def test_not_found_is_stored(self, monkeypatch, local_env):
        vendor(monkeypatch, NO_PAIRS, NO_PAIRS)
        assert lsedata.verify_symbol("BP.L") == "not_found"
        assert saved()["status"] == "not_found" and saved()["verified_at"] is None

    def test_an_inactive_or_other_symbol_is_not_found(self, monkeypatch, local_env):
        vendor(monkeypatch, pairs_json(symbol="BP", active=False), pairs_json(active=False))
        assert lsedata.verify_symbol("BP.L") == "not_found"

    def test_name_mismatch(self, monkeypatch, local_env):
        local_env["name"] = "Barclays PLC"
        vendor(monkeypatch, NO_PAIRS, pairs_json())
        assert lsedata.verify_symbol("BP.L") == "name_mismatch"
        assert saved()["status"] == "name_mismatch" and saved()["source_symbol"] == "BP."

    @pytest.mark.parametrize("unit, local_currency", [("GBX", "GBP"), ("GBP", "GBp"), ("", "GBp")])
    def test_currency_mismatch(self, monkeypatch, local_env, unit, local_currency):
        local_env["currency"] = local_currency
        vendor(monkeypatch, NO_PAIRS, pairs_json(unit=unit))
        assert lsedata.verify_symbol("BP.L") == "currency_mismatch"

    def test_a_pound_priced_symbol_matches_a_pound_listing(self, monkeypatch, local_env):
        local_env["currency"] = "GBP"
        vendor(monkeypatch, NO_PAIRS, pairs_json(unit="GBP"), bars_csv(zip(LOCAL_DATES, [450.0, 452.0, 451.0, 455.0])))
        assert lsedata.verify_symbol("BP.L") == "verified"
        assert saved()["currency"] == "GBP"

    def test_price_mismatch(self, monkeypatch, local_env):
        vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv(zip(LOCAL_DATES, [4.5, 4.52, 4.51, 4.55])))
        assert lsedata.verify_symbol("BP.L") == "price_mismatch"
        assert saved()["verified_at"] is None
        assert lsedata.ADAPTER.daily_bars("BP.L") is None

    def test_too_few_shared_dates_is_unchecked(self, monkeypatch, local_env):
        vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv([(LOCAL_DATES[0], 450.0), (LOCAL_DATES[1], 452.0)]))
        assert lsedata.verify_symbol("BP.L") == "unchecked"

    def test_no_local_history_is_unchecked_without_a_bars_call(self, monkeypatch, local_env):
        local_env["closes"] = None
        fake = vendor(monkeypatch, NO_PAIRS, pairs_json())
        assert lsedata.verify_symbol("BP.L") == "unchecked"
        assert len(fake.calls) == 2

    def test_data_unavailable_bars_are_unchecked(self, monkeypatch, local_env):
        vendor(monkeypatch, NO_PAIRS, pairs_json(), http_error(404, "data-unavailable"))
        assert lsedata.verify_symbol("BP.L") == "unchecked"

    def test_failed_lookup_stores_nothing(self, monkeypatch, local_env):
        vendor(monkeypatch, http_error(500))
        assert lsedata.verify_symbol("BP.L") == "failed"
        assert saved() is None

    def test_failed_bars_call_stores_nothing(self, monkeypatch, local_env):
        vendor(monkeypatch, NO_PAIRS, pairs_json(), http_error(500, "server-error"))
        assert lsedata.verify_symbol("BP.L") == "failed"
        assert saved() is None

    def test_a_reverification_replaces_the_row(self, monkeypatch, local_env):
        store.save_symbol("BP.L", "lsedata", "OLD", "GBp", "verified", "2030-01-01 00:00:00")
        vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv(zip(LOCAL_DATES, [4.5, 4.52, 4.51, 4.55])))
        lsedata.verify_symbol("BP.L")
        assert saved()["status"] == "price_mismatch" and saved()["verified_at"] is None


    def test_a_filled_day_is_left_out_of_the_comparison(self, monkeypatch, local_env):
        """A fill is LSE Data's own bar, so it neither anchors the window nor counts as a local close."""
        filled_day = "2031-01-08"
        local_env["closes"] = pd.concat([local_env["closes"], pd.Series([900.0], index=pd.DatetimeIndex([filled_day], tz="UTC"))])
        bar_fills.record("BP.L", "lsedata", [FilledBar(filled_day, 900.0, 1.0, 1.0, None)], 1_700_000_000.0)
        fake = vendor(monkeypatch, NO_PAIRS, pairs_json(), bars_csv([*zip(LOCAL_DATES, [450.0, 452.0, 451.0, 455.0]), (filled_day, 460.0)]))
        assert lsedata.verify_symbol("BP.L") == "verified"
        assert f"to={LOCAL_DATES[-1]}" in fake.calls[2]["url"]


def ohlc(*bars):
    """A UK candle frame from (open, high, low, close) rows, one per session."""
    frame = pd.DataFrame(list(bars), columns=["Open", "High", "Low", "Close"], index=pd.bdate_range("2026-02-03", periods=len(bars)), dtype=float)
    frame["Volume"] = [1000.0 + i for i in range(len(bars))]
    return frame


FIRST = (99.0, 101.0, 98.0, 100.0)


def kept(frame):
    """Positions of the bars reliable_bars() keeps."""
    return [frame.index.get_loc(day) for day in lsedata.reliable_bars(frame).index]


class TestReliableBars:
    def test_a_bar_repeating_the_one_before_it_is_dropped_whatever_its_volume(self):
        bar = (100.0, 105.0, 95.0, 102.0)
        assert kept(ohlc(bar, bar, (102.0, 106.0, 101.0, 103.0))) == [0, 2]

    def test_a_stray_close_at_the_high_is_dropped_and_the_good_bar_after_it_is_kept(self):
        frame = ohlc(FIRST, (100.0, 116.0, 99.0, 116.0), (101.0, 102.0, 99.5, 101.9))
        assert kept(frame) == [0, 2]

    def test_a_stray_close_at_the_low_is_dropped_and_the_good_bar_after_it_is_kept(self):
        frame = ohlc(FIRST, (100.0, 101.0, 84.0, 84.0), (99.0, 101.0, 98.0, 98.1))
        assert kept(frame) == [0, 2]

    def test_a_big_move_closing_within_the_range_is_kept(self):
        assert kept(ohlc(FIRST, (100.0, 125.0, 99.0, 116.0))) == [0, 1]

    def test_a_small_move_closing_at_the_high_is_kept(self):
        assert kept(ohlc(FIRST, (100.0, 103.0, 99.0, 103.0))) == [0, 1]

    def test_rows_with_a_missing_value_are_dropped(self):
        frame = ohlc(FIRST, (np.nan, 102.0, 99.0, 101.0), (101.0, 103.0, 100.0, 102.0))
        assert kept(frame) == [0, 2]

    def test_an_empty_frame_stays_empty(self):
        out = lsedata.reliable_bars(lsedata._bars_frame([]))
        assert out.empty and list(out.columns) == ["Open", "High", "Low", "Close", "Volume"]


LAST_YAHOO, LAST_LSE = "2031-03-10", "2031-03-14"
IN_GAP, BEFORE_GAP = "2031-03-12", "2031-03-05"


def found(unit, *dividends):
    return {"unit": unit, "dividends": list(dividends), "splits": []}


def paid(ex_date, amount=2.0, **extra):
    return {"ex_date": ex_date, "amount": amount, **extra}


class TestGapDividends:
    @pytest.mark.parametrize("unit, currency, expected", [
        ("GBX", "GBp", 2.0), ("GBX", "GBP", 0.02), ("GBP", "GBp", 200.0), ("GBP", "GBP", 2.0), ("USD", "USD", 2.0),
    ])
    def test_amounts_are_converted_to_the_quote_currency(self, unit, currency, expected):
        out = lsedata.gap_dividends(found(unit, paid(IN_GAP)), currency, LAST_YAHOO, LAST_LSE)
        assert out == [{"ex_date": IN_GAP, "ordinary": pytest.approx(expected), "special": 0.0}]

    def test_an_unconvertible_unit_with_a_gap_dividend_is_none(self):
        assert lsedata.gap_dividends(found("USD", paid(IN_GAP)), "GBp", LAST_YAHOO, LAST_LSE) is None

    def test_an_unconvertible_unit_before_the_gap_is_left_out(self):
        assert lsedata.gap_dividends(found("USD", paid(BEFORE_GAP)), "GBp", LAST_YAHOO, LAST_LSE) == []

    @pytest.mark.parametrize("dividend", [{"special": True}, {"amount": None}])
    def test_a_special_or_amountless_dividend_refuses_only_after_yahoos_last_day(self, dividend):
        after = found("GBX", {**paid(IN_GAP), **dividend})
        assert lsedata.gap_dividends(after, "GBp", LAST_YAHOO, LAST_LSE) is None
        for day in (BEFORE_GAP, LAST_YAHOO):
            earlier = found("GBX", {**paid(day), **dividend}, paid(IN_GAP, 3.0))
            assert lsedata.gap_dividends(earlier, "GBp", LAST_YAHOO, LAST_LSE) == [{"ex_date": IN_GAP, "ordinary": 3.0, "special": 0.0}]

    def test_ex_dates_after_the_last_bar_and_missing_ones_are_ignored(self):
        actions = found("GBX", paid("2031-03-17", special=True), paid("2031-03-18"), paid(None), paid(LAST_LSE))
        assert lsedata.gap_dividends(actions, "GBp", LAST_YAHOO, LAST_LSE) == [{"ex_date": LAST_LSE, "ordinary": 2.0, "special": 0.0}]


class TestVerifySymbols:
    def test_only_london_listings_are_verified_and_funds_are_excluded(self, monkeypatch):
        seen = []
        monkeypatch.setattr(lsedata, "verify_symbol", lambda t: seen.append(t) or ("verified" if t == "BP.L" else "not_found"))
        counts = lsedata.verify_symbols(["BP.L", "0P0000XXXX.L", "AAPL", "VOD.L", "SAP.DE"])
        assert seen == ["BP.L", "VOD.L"]
        assert counts == {"verified": 1, "not_found": 1}

    def test_default_list_is_portfolio_and_watchlist(self, monkeypatch):
        monkeypatch.setattr("db.helpers.get_portfolio_watchlist_tickers", lambda: ["LLOY.L", "MSFT"])
        seen = []
        monkeypatch.setattr(lsedata, "verify_symbol", lambda t: seen.append(t) or "unchecked")
        assert lsedata.verify_symbols() == {"unchecked": 1}
        assert seen == ["LLOY.L"]


EARNINGS_HEADER = '"id","symbol","date","eps_estimated","eps_actual","revenue_estimated","revenue_actual","last_updated","created_at","updated_at"\n'


def earnings_csv(*rows):
    """rows: (date, eps_estimated, eps_actual, revenue_estimated, revenue_actual, last_updated) in the vendor's export layout."""
    lines = ['%d,"BP.L","%s",%s,%s,%s,%s,"%s","2030-01-01 00:00:00","2030-01-01 00:00:00"' % (i, *row[:1], *row[1:5], row[5])
             for i, row in enumerate(rows, 1)]
    return EARNINGS_HEADER + "\n".join(lines) + "\n"


class TestEarningsRows:
    TODAY = "2031-03-10"

    def rows(self, *rows):
        return lsedata.earnings_rows(lsedata._csv_rows(earnings_csv(*rows)), self.TODAY)

    def test_a_moved_date_keeps_the_row_the_vendor_updated_last(self):
        kept = self.rows(("2031-03-20", "0.4", "\\N", "\\N", "\\N", "2031-03-01 08:00:00"),
                         ("2031-03-27", "0.5", "\\N", "\\N", "\\N", "2031-03-05 08:00:00"))
        assert [r["date"] for r in kept] == ["2031-03-27"] and kept[0]["eps_est"] == 0.5

    def test_a_tie_on_the_update_time_keeps_the_later_date(self):
        kept = self.rows(("2031-03-20", "\\N", "\\N", "\\N", "\\N", "2031-03-01 08:00:00"),
                         ("2031-03-27", "\\N", "\\N", "\\N", "\\N", "2031-03-01 08:00:00"))
        assert [r["date"] for r in kept] == ["2031-03-27"]

    def test_a_past_row_without_an_actual_never_happened(self):
        kept = self.rows(("2031-03-02", "0.4", "\\N", "\\N", "\\N", "2031-02-01 08:00:00"),
                         ("2031-03-27", "0.5", "\\N", "\\N", "\\N", "2031-03-05 08:00:00"))
        assert [r["date"] for r in kept] == ["2031-03-27"]

    def test_reported_quarters_are_kept_with_their_numbers_and_sorted(self):
        kept = self.rows(("2031-03-10", "0.4", "0.45", "100", "110", "2031-03-10 20:00:00"),
                         ("2030-12-05", "0.3", "0.28", "\\N", "\\N", "2030-12-06 08:00:00"),
                         ("2031-06-20", "0.5", "\\N", "\\N", "\\N", "2031-03-11 08:00:00"))
        assert [r["date"] for r in kept] == ["2030-12-05", "2031-03-10", "2031-06-20"]
        assert (kept[1]["eps_est"], kept[1]["eps_act"], kept[1]["rev_est"], kept[1]["rev_act"]) == (0.4, 0.45, 100.0, 110.0)
        assert kept[0]["rev_est"] is None and "updated" not in kept[0]

    def test_a_row_dated_today_with_an_actual_counts_as_reported(self):
        kept = self.rows(("2031-03-10", "0.4", "0.45", "\\N", "\\N", "2031-03-10 20:00:00"),
                         ("2031-06-20", "0.5", "\\N", "\\N", "\\N", "2031-03-11 08:00:00"))
        assert [(r["date"], r["eps_act"]) for r in kept] == [("2031-03-10", 0.45), ("2031-06-20", None)]


class TestEarningsCalendar:
    def test_the_export_is_asked_for_the_ticker_and_parsed(self, monkeypatch):
        fake = vendor(monkeypatch, earnings_csv(("2020-12-05", "0.3", "0.28", "\\N", "\\N", "2020-12-06 08:00:00")))
        events = lsedata.ADAPTER.earnings_calendar("BP.L")
        assert [e["date"] for e in events] == ["2020-12-05"] and events[0]["eps_act"] == 0.28
        assert "dataset=earnings_calendar" in fake.calls[0]["url"] and "symbol=BP.L" in fake.calls[0]["url"] and "format=csv" in fake.calls[0]["url"]

    def test_data_unavailable_is_empty_and_another_failure_is_none(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "data-unavailable"), http_error(500))
        assert lsedata.ADAPTER.earnings_calendar("BP.L") == []
        assert lsedata.ADAPTER.earnings_calendar("BP.L") is None

    def test_a_live_request_is_blocked_by_the_suite_guard(self):
        with pytest.raises(AssertionError, match="live LSE Data request is blocked"):
            lsedata.ADAPTER.earnings_calendar("BP.L")


CALENDAR_HEADER = '"datetime","event","created_at","actual"\n'


class TestReferenceExports:
    def test_economic_calendar_is_asked_for_the_country_and_window_and_parsed(self, monkeypatch):
        fake = vendor(monkeypatch, CALENDAR_HEADER + '"2030-01-10 13:30:00","Inflation Rate YoY","2030-01-10 13:31:00","3.1%"\n')
        rows = lsedata.ADAPTER.economic_calendar("UK", "2030-01-01", "2030-01-12")
        assert rows == [{"datetime": "2030-01-10 13:30:00", "event": "Inflation Rate YoY", "created_at": "2030-01-10 13:31:00", "actual": "3.1%"}]
        url = fake.calls[0]["url"]
        assert all(part in url for part in ("dataset=economic_calendar", "country=UK", "from=2030-01-01", "to=2030-01-12", "format=csv"))

    def test_bond_yields_are_asked_for_the_symbol_and_window_and_parsed(self, monkeypatch):
        fake = vendor(monkeypatch, '"date","close"\n"2030-01-09",4.51\n"2030-01-10",4.55\n')
        assert lsedata.ADAPTER.bond_yields("UK10Y", "2030-01-01", "2030-01-12") == [("2030-01-09", 4.51), ("2030-01-10", 4.55)]
        url = fake.calls[0]["url"]
        assert all(part in url for part in ("dataset=bond_yields", "symbol=UK10Y", "from=2030-01-01", "to=2030-01-12"))

    def test_a_bond_row_without_a_close_is_dropped(self, monkeypatch):
        vendor(monkeypatch, '"date","close"\n"2030-01-09",\\N\n"2030-01-10",4.55\n')
        assert lsedata.ADAPTER.bond_yields("UK10Y", "2030-01-01", "2030-01-12") == [("2030-01-10", 4.55)]

    def test_data_unavailable_is_empty_and_another_failure_is_none(self, monkeypatch):
        vendor(monkeypatch, http_error(404, "data-unavailable"), http_error(500), http_error(404, "data-unavailable"), http_error(500))
        assert lsedata.ADAPTER.economic_calendar("US", "2030-01-01", "2030-01-02") == []
        assert lsedata.ADAPTER.economic_calendar("US", "2030-01-01", "2030-01-02") is None
        assert lsedata.ADAPTER.bond_yields("US10Y", "2030-01-01", "2030-01-02") == []
        assert lsedata.ADAPTER.bond_yields("US10Y", "2030-01-01", "2030-01-02") is None


class TestConfigured:
    def test_on_with_a_key(self):
        assert lsedata.configured() is True

    def test_off_or_without_a_key(self, monkeypatch):
        set_limits(monkeypatch, enabled=False)
        assert lsedata.configured() is False
        set_limits(monkeypatch)
        monkeypatch.setenv("LSE_DATA_API_KEY", "")
        assert lsedata.configured() is False

    def test_a_cooldown_still_counts_as_configured(self):
        lsedata.GATE.trip("slow", cooldown_seconds=30)
        assert lsedata.ADAPTER.unavailable() == "cooling down"
        assert lsedata.configured() is True


class TestCompanyProfile:
    def test_the_newest_row_without_the_vendors_null_markers(self, monkeypatch):
        sent = []
        monkeypatch.setattr(lsedata, "request", lambda path, params, **kw: sent.append(params) or ("symbol,sector,ceo\nZZ.L,Energy,\\N\n", {}))
        assert lsedata.ADAPTER.company_profile("ZZ.L") == {"symbol": "ZZ.L", "sector": "Energy", "ceo": None}
        assert sent == [{"dataset": "company_profiles", "symbol": "ZZ.L", "format": "csv"}]

    @pytest.mark.parametrize("code,expected", [("data-unavailable", {}), ("row-budget-spent", None)])
    def test_unknown_is_empty_and_a_failure_is_none(self, monkeypatch, code, expected):
        def refuse(*a, **k):
            raise lsedata.LseDataError(404, code)
        monkeypatch.setattr(lsedata, "request", refuse)
        assert lsedata.ADAPTER.company_profile("ZZ.L") == expected


def preview_json(*candles):
    """candles: (UTC stamp, close) pairs, as the vendor lists its newest one-minute prices."""
    return json.dumps({"market": "forex", "timeframe": "1m", "rows": [{"time": t, "open": c, "high": c, "low": c, "close": c, "volume": 0, "trades": 3} for t, c in candles]})


class TestFxRate:
    AT = "2030-01-09 12:00:00"  # a Wednesday

    @pytest.fixture(autouse=True)
    def _market_clock(self, monkeypatch):
        self.market = lsedata.parse_stored_utc("2030-01-09 12:05:00")
        monkeypatch.setattr(lsedata, "last_fx_trading_instant", lambda: self.market)

    def _serve(self, monkeypatch, *responses):
        fake = FakeVendor(*responses)
        monkeypatch.setattr(lsedata, "fetch_body", fake)
        return fake

    @pytest.mark.parametrize("pair, legs", [
        ("GBPUSD=X", [("GBP_USD", False)]), ("USDGBP=X", [("GBP_USD", True)]), ("DKKGBP=X", [("USD_DKK", True), ("GBP_USD", True)]),
        ("CNYGBP=X", []), ("CNHGBP=X", [("USD_CNH", True), ("GBP_USD", True)]), ("KRWGBP=X", []), ("TWDGBP=X", []), ("ES=F", []),
    ])
    def test_a_pair_is_direct_inverted_or_crossed_and_onshore_yuan_is_never_the_offshore_one(self, pair, legs):
        assert lsedata.fx_legs(pair) == legs

    def test_an_inverted_pair_uses_the_newest_candle_whatever_their_order(self, monkeypatch):
        fake = self._serve(monkeypatch, preview_json((self.AT, 1.25), ("2030-01-09 11:59:00", 9.0)))
        fetched = lsedata.ADAPTER.fetch(Dataset.FX_RATE, "USDGBP=X")
        assert fetched.value == pytest.approx(0.8) and fetched.as_of == lsedata.parse_stored_utc(self.AT).timestamp()
        assert "preview?market=forex&symbol=GBP_USD" in fake.calls[0]["url"]

    def test_a_cross_multiplies_both_legs_and_is_as_old_as_the_older_one(self, monkeypatch):
        self._serve(monkeypatch, preview_json((self.AT, 8.0)), preview_json(("2030-01-09 12:03:00", 1.25)))
        rate, as_of = lsedata.ADAPTER.fx_rate("DKKGBP=X")
        assert rate == pytest.approx(0.1) and as_of == lsedata.parse_stored_utc(self.AT).timestamp()

    def test_a_price_behind_the_market_is_refused(self, monkeypatch):
        self._serve(monkeypatch, preview_json(("2030-01-09 11:49:00", 1.25)))
        assert lsedata.ADAPTER.fx_rate("USDGBP=X") is None

    def test_at_the_weekend_fridays_last_price_is_current(self, monkeypatch):
        self.market = lsedata.parse_stored_utc("2030-01-11 22:00:00")
        self._serve(monkeypatch, preview_json(("2030-01-11 21:59:00", 1.25)))
        assert lsedata.ADAPTER.fx_rate("GBPUSD=X")[0] == 1.25

    @pytest.mark.parametrize("answer", [json.dumps({"rows": []}), preview_json((AT, 0)), json.dumps({}), "not json", http_error(503, "exports-busy")],
                             ids=["no candles", "zero price", "no rows key", "not json", "refused"])
    def test_an_unusable_answer_is_a_failure(self, monkeypatch, answer):
        self._serve(monkeypatch, answer)
        assert lsedata.ADAPTER.fx_rate("GBPUSD=X") is None

    def test_a_pair_without_a_backup_costs_no_call(self, monkeypatch):
        fake = self._serve(monkeypatch)
        assert lsedata.ADAPTER.fetch(Dataset.FX_RATE, "KRWGBP=X") is None and fake.calls == []


class TestUkGapFillInputs:
    def _bars(self, days, closes):
        frame = pd.DataFrame({"Open": closes, "High": [c * 1.02 for c in closes], "Low": [c * 0.98 for c in closes], "Close": closes, "Volume": 1000.0},
                             index=pd.DatetimeIndex(days))
        return frame.astype(float)

    def test_a_day_london_did_not_trade_is_dropped(self):
        bars = self._bars(["2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26"], [100.0, 101.0, 102.0, 103.0])
        assert [d.day for d in lsedata.reliable_bars(bars).index] == [23, 24]

    def test_two_dividends_on_one_ex_date_are_summed(self):
        found = {"unit": "GBX", "dividends": [{"ex_date": "2026-12-10", "amount": 2.0}, {"ex_date": "2026-12-10", "amount": 1.5}]}
        assert lsedata.gap_dividends(found, "GBp", "2026-12-08", "2026-12-11") == [{"ex_date": "2026-12-10", "ordinary": 3.5, "special": 0.0}]

    def test_a_day_listed_twice_keeps_the_last_candle(self):
        row = {"date": "2026-12-10", "open": "1", "high": "2", "low": "1", "close": "1.5", "volume": "10"}
        frame = lsedata._bars_frame([row, {**row, "close": "1.6"}])
        assert frame["Close"].tolist() == [1.6] and frame.attrs["adjustment"] == "split"
