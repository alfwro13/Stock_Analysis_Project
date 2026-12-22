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


def _exchanges(monkeypatch, **by_ticker):
    monkeypatch.setattr(store, "yahoo_exchange", lambda ticker: by_ticker.get(ticker.replace(".", "_").replace("-", "_")))


def _no_google(monkeypatch):
    fake = FakeGoogle({})
    monkeypatch.setattr(client, "fetch_body", fake)
    return fake


@pytest.mark.parametrize("ticker,exchange,expected", [
    ("DAL", "NYQ", ("DAL", "NYSE")),
    ("OKTA", "NMS", ("OKTA", "NASDAQ")),
    ("ABCD", "NCM", ("ABCD", "NASDAQ")),
    ("ABCD", "NGM", ("ABCD", "NASDAQ")),
    ("LLOY.L", "LSE", ("LLOY", "LON")),
    ("BT-A.L", "LSE", None),
    ("BRK-B", "NYQ", None),
    ("NSRGY", "PNK", None),
    ("SPY", "PCX", None),
    ("VNA.DE", "GER", None),
    ("AIR.PA", "NYQ", None),
])
def test_derived_listing(ticker, exchange, expected):
    assert symbols.derived_listing(ticker, exchange) == (symbols.Resolved(*expected) if expected else None)


def test_the_yahoo_exchange_is_read_from_the_profile():
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, exchange) VALUES ('ZZGF', 'NYQ')")
        conn.commit()
        assert store.yahoo_exchange("ZZGF") == "NYQ" and store.yahoo_exchange("ZZNONE") is None
    finally:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'ZZGF'")
        conn.commit()
        conn.close()


@pytest.mark.parametrize("before", [None, "not_found", "redirected", "skipped"])
def test_a_listing_is_derived_and_stored_without_asking_google(monkeypatch, before):
    fake, now = _no_google(monkeypatch), client._now()
    _exchanges(monkeypatch, DAL="NYQ")
    if before:
        store.save_symbol("DAL", None, None, "listing", now, None, before)
    for force in (False, True):
        assert symbols.resolve("DAL", _client(), now, force=force) == symbols.Resolved("DAL", "NYSE")
    row = store.get_symbol("DAL")
    assert (row.google_symbol, row.google_exchange, row.last_probe_status) == ("DAL", "NYSE", "derived")
    assert fake.urls == []


def test_a_derived_listing_follows_an_exchange_change_and_survives_a_missing_profile(monkeypatch):
    _no_google(monkeypatch)
    now = client._now()
    store.save_symbol("DAL", "DAL", "NYSE", "listing", now, None, "derived")
    _exchanges(monkeypatch)
    assert symbols.resolve("DAL", _client(), now) == symbols.Resolved("DAL", "NYSE")
    _exchanges(monkeypatch, DAL="NMS")
    assert symbols.resolve("DAL", _client(), now) == symbols.Resolved("DAL", "NASDAQ")
    assert store.get_symbol("DAL").google_exchange == "NASDAQ"


def test_an_uncovered_ticker_is_stored_as_skipped_and_never_asked_for(monkeypatch):
    fake, now = _no_google(monkeypatch), client._now()
    _exchanges(monkeypatch, BRK_B="NYQ", NSRGY="PNK")
    store.save_symbol("NSRGY", None, None, "listing", now - timedelta(days=8), None, "redirected")
    for ticker in ("BRK-B", "NSRGY"):
        assert symbols.resolve(ticker, _client(), now) is None
        row = store.get_symbol(ticker)
        assert (row.google_symbol, row.google_exchange, row.last_probe_status) == (None, None, "skipped")
    assert fake.urls == []


@pytest.mark.parametrize("ticker", ["ZZNEW", "^FTAS", "GBPUSD=X"])
def test_a_ticker_without_an_exchange_stores_nothing(monkeypatch, ticker):
    fake = _no_google(monkeypatch)
    _exchanges(monkeypatch)
    assert symbols.resolve(ticker, _client(), client._now()) is None
    assert store.get_symbol(ticker) is None and fake.urls == []


@pytest.mark.parametrize("force", [False, True])
def test_a_found_listing_is_used_as_stored(monkeypatch, force):
    fake, now = _no_google(monkeypatch), client._now()
    _exchanges(monkeypatch, SPY="PCX")
    store.save_symbol("SPY", "SPY", "NYSEARCA", "listing", now, "SPDR", "found")
    assert symbols.resolve("SPY", _client(), now, force=force) == symbols.Resolved("SPY", "NYSEARCA")
    assert store.get_symbol("SPY").last_probe_status == "found" and fake.urls == []


FTSE_PAGE = "https://www.google.com/finance/quote/UKX:INDEXFTSE?hl=en"


def test_an_index_page_is_checked_once_and_again_only_when_forced(monkeypatch):
    fake = FakeGoogle({"UKX:INDEXFTSE": quote_page(title="FTSE 100 - Google Finance")})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    for _ in range(2):
        assert symbols.resolve("^FTSE", _client(), now) == symbols.Resolved("UKX", "INDEXFTSE")
    assert store.get_symbol("^FTSE").last_probe_status == "found" and fake.urls == [FTSE_PAGE]
    assert symbols.resolve("^FTSE", _client(), now, force=True) == symbols.Resolved("UKX", "INDEXFTSE")
    assert fake.urls == [FTSE_PAGE] * 2


def test_an_index_google_does_not_know_is_not_asked_again_for_a_week(monkeypatch):
    fake = FakeGoogle({"": NOT_FOUND_PAGE})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    for days, asked in ((0, 1), (6, 1), (8, 2)):
        assert symbols.resolve("^FTSE", _client(), now + timedelta(days=days)) is None
        assert len(fake.urls) == asked


def test_a_transient_error_stores_nothing(monkeypatch):
    from .helpers import http_error
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": http_error(500)}))
    assert symbols.resolve("^FTSE", _client(), client._now()) is None
    assert store.get_symbol("^FTSE") is None


SGSYNC = FetchRedirected("redirected", "https://www.google.com/sgsync?url=x")


def test_a_redirected_quote_page_leaves_the_index_alone_for_a_week(monkeypatch):
    fake = FakeGoogle({"": SGSYNC})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    skipped = []
    assert symbols.resolve("^FTSE", _client(), now, skipped=skipped) is None
    assert len(fake.urls) == 1 and skipped == []
    assert store.get_symbol("^FTSE").last_probe_status == "redirected"
    assert symbols.resolve("^FTSE", _client(), now + timedelta(days=6), skipped=skipped) is None
    assert len(fake.urls) == 1 and skipped == ["^FTSE"]
    assert symbols.resolve("^FTSE", _client(), now + timedelta(days=8), skipped=skipped) is None
    assert len(fake.urls) == 2


def test_a_page_answering_after_a_redirect_replaces_the_stamp(monkeypatch):
    fake = FakeGoogle({"UKX:INDEXFTSE": quote_page(title="FTSE 100 - Google Finance")})
    monkeypatch.setattr(client, "fetch_body", fake)
    now = client._now()
    store.save_symbol("^FTSE", None, None, "index", now - timedelta(days=8), None, "redirected")
    assert symbols.resolve("^FTSE", _client(), now) == symbols.Resolved("UKX", "INDEXFTSE")
    assert store.get_symbol("^FTSE").last_probe_status == "found"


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
    store.save_symbol("^FTSE", None, None, "index", now, None, "redirected")
    symbols.resolve("^FTSE", _client(), now, force=True)
    assert len(fake.urls) == 1


def test_a_captcha_redirect_cools_the_route_and_stamps_nothing(monkeypatch):
    monkeypatch.setattr(client, "fetch_body", FakeGoogle({"": FetchRedirected("redirected", "https://www.google.com/sorry/index?continue=x")}))
    with pytest.raises(client.GoogleRefused):
        symbols.resolve("^FTSE", _client(), client._now())
    assert store.get_symbol("^FTSE") is None
