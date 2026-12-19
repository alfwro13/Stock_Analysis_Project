"""symbols: app ticker -> Google symbol:exchange, the stored mapping first, a not-found ticker left alone for a week."""
from datetime import timedelta

import pytest

from db.database import get_connection
from helpers.outbound_fetch_helpers import FetchRedirected
from news.gfetcher import client, store, symbols

from .helpers import NOT_FOUND_PAGE, TABLES, FakeGoogle, quote_page

pytestmark = pytest.mark.restore_tables(*TABLES)


@pytest.fixture(autouse=True)
def _clean():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM gfetcher_symbol_map")
        conn.execute("DELETE FROM gfetcher_request_log")
        conn.commit()
    finally:
        conn.close()


def _client():
    return client.GoogleClient(3, 100, sleep=lambda s: None)


@pytest.mark.parametrize("ticker,expected", [
    ("LLOY.L", [("LLOY", "LON")]),
    ("^FTSE", [("UKX", "INDEXFTSE")]),
    ("000001.SS", [("000001", "SHA")]),
    ("AAPL", [("AAPL", ex) for ex in symbols.US_EXCHANGES]),
    ("^IBEX", [("I", "INDEXBME")]),
    ("^KS200", [("KOSPI", "KRX")]),
    ("^FTAS", []),
    ("GBPUSD=X", []),
    ("ABC.XX", []),
])
def test_candidates(ticker, expected):
    assert symbols.candidates(ticker) == expected


def test_the_first_exchange_with_a_page_is_stored_and_reused(monkeypatch):
    fake = FakeGoogle({"KO:NASDAQ": NOT_FOUND_PAGE, "KO:NYSE": quote_page(title="Coca-Cola (KO) - Google Finance")})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    resolved = symbols.resolve("KO", _client(), now)
    assert (resolved.symbol, resolved.exchange) == ("KO", "NYSE")
    row = store.get_symbol("KO")
    assert (row.google_symbol, row.google_exchange, row.last_probe_status) == ("KO", "NYSE", "found")
    fake.urls.clear()
    again = symbols.resolve("KO", _client(), now)
    assert (again.symbol, again.exchange) == ("KO", "NYSE")
    assert fake.urls == []


def test_a_found_mapping_is_checked_again_only_when_forced(monkeypatch):
    fake = FakeGoogle({"KO:NYSE": quote_page(title="Coca-Cola (KO) - Google Finance")})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    store.save_symbol("KO", "KO", "NYSE", "listing", now, "Coca-Cola", "found")
    assert symbols.resolve("KO", _client(), now) == symbols.Resolved("KO", "NYSE")
    assert fake.urls == []
    assert symbols.resolve("KO", _client(), now, force=True) == symbols.Resolved("KO", "NYSE")
    assert fake.urls == ["https://www.google.com/finance/quote/KO:NYSE?hl=en"]


def test_a_ticker_google_does_not_know_is_not_asked_again_for_a_week(monkeypatch):
    fake = FakeGoogle({"": NOT_FOUND_PAGE})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    assert symbols.resolve("ZZZZ", _client(), now) is None
    assert len(fake.urls) == len(symbols.US_EXCHANGES)
    assert symbols.resolve("ZZZZ", _client(), now + timedelta(days=6)) is None
    assert len(fake.urls) == len(symbols.US_EXCHANGES)
    symbols.resolve("ZZZZ", _client(), now + timedelta(days=8))
    assert len(fake.urls) == 2 * len(symbols.US_EXCHANGES)


def test_a_transient_error_stores_nothing(monkeypatch):
    from .helpers import http_error
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": http_error(500)}))
    assert symbols.resolve("LLOY.L", _client(), client._now()) is None
    assert store.get_symbol("LLOY.L") is None


SGSYNC = FetchRedirected("redirected", "https://www.google.com/sgsync?url=x")


def test_a_redirected_quote_page_leaves_the_ticker_alone_for_a_week(monkeypatch):
    fake = FakeGoogle({"": SGSYNC})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    skipped = []
    assert symbols.resolve("NSRGY", _client(), now, skipped=skipped) is None
    assert len(fake.urls) == 1 and skipped == []
    assert store.get_symbol("NSRGY").last_probe_status == "redirected"
    assert symbols.resolve("NSRGY", _client(), now + timedelta(days=6), skipped=skipped) is None
    assert len(fake.urls) == 1 and skipped == ["NSRGY"]
    assert symbols.resolve("NSRGY", _client(), now + timedelta(days=8), skipped=skipped) is None
    assert len(fake.urls) == 2


def test_a_page_answering_after_a_redirect_replaces_the_stamp(monkeypatch):
    fake = FakeGoogle({"NSRGY:NASDAQ": quote_page(title="Nestle (NSRGY) - Google Finance")})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    store.save_symbol("NSRGY", None, None, "listing", now - timedelta(days=8), None, "redirected")
    assert symbols.resolve("NSRGY", _client(), now) == symbols.Resolved("NSRGY", "NASDAQ")
    assert store.get_symbol("NSRGY").last_probe_status == "found"


def test_a_forced_check_that_is_redirected_keeps_a_found_mapping(monkeypatch):
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": SGSYNC}))
    now = client._now()
    store.save_symbol("^FTSE", "UKX", "INDEXFTSE", "index", now, "FTSE 100", "found")
    assert symbols.resolve("^FTSE", _client(), now, force=True) is None
    row = store.get_symbol("^FTSE")
    assert (row.google_symbol, row.last_probe_status) == ("UKX", "found")


def test_a_forced_check_ignores_the_redirect_week(monkeypatch):
    fake = FakeGoogle({"": SGSYNC})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    store.save_symbol("NSRGY", None, None, "listing", now, None, "redirected")
    symbols.resolve("NSRGY", _client(), now, force=True)
    assert len(fake.urls) == 1


def test_a_captcha_redirect_cools_the_route_and_stamps_nothing(monkeypatch):
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": FetchRedirected("redirected", "https://www.google.com/sorry/index?continue=x")}))
    with pytest.raises(client.GoogleRefused):
        symbols.resolve("NSRGY", _client(), client._now())
    assert store.get_symbol("NSRGY") is None
