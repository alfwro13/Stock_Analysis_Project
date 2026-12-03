"""
tests/accounts/test_freetrade_engine.py  ── FREETRADE ENGINE

Covers resolve_ticker() for all 5 routing branches:
  - MUTUAL_FUND_EXCHANGE + ISIN in cache → returns cached value
  - MUTUAL_FUND_EXCHANGE + ISIN not in cache, HTTP success → resolves via Yahoo
  - MUTUAL_FUND_EXCHANGE + no ISIN / HTTP failure → appends .L fallback
  - US MIC → dots replaced with hyphens, uppercased
  - Unsupported MIC → (None, False)
  - Supported non-US MIC → appends .L
  - Symbol trailing dot stripped (e.g. RR. → RR.L not RR..L)
  - Internal dot becomes a hyphen on every branch (e.g. BT.A → BT-A.L, not BT.A.L)

Also covers the sitemap sync, the instrument-page parser, Freetrade Data Enrichment and its breakdown.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import requests

from accounts import freetrade_engine as ft
from accounts.freetrade_engine import resolve_ticker
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("market_universe")

FT_CONFIG = {
    "US_MICS": ["XNAS", "XNYS", "BATS"],
    "EXCHANGES": {
        "XLON": {"ui_name": "London Stock Exchange"},
        "MUTUAL_FUND_EXCHANGE": {"ui_name": "Mutual Funds"},
    },
}


class TestMutualFundExchange:

    def test_isin_in_cache_returns_cached_symbol(self):
        cache = {"GB00B3X7QG63": "VWRL.L"}
        ticker, mapped = resolve_ticker("VWRL", "GB00B3X7QG63", "MUTUAL_FUND_EXCHANGE", cache, FT_CONFIG)
        assert ticker == "VWRL.L"
        assert mapped is True

    def test_isin_not_in_cache_http_success_resolves_symbol(self):
        cache = {}
        with patch("accounts.freetrade_engine.yahoo_engine.search_by_isin", return_value="VANEA.L"), \
             patch("accounts.freetrade_engine.time.sleep"):
            ticker, mapped = resolve_ticker("VANEA", "IE00B3RBWM25", "MUTUAL_FUND_EXCHANGE", cache, FT_CONFIG)

        assert ticker == "VANEA.L"
        assert mapped is True
        assert cache.get("IE00B3RBWM25") == "VANEA.L"

    def test_isin_not_in_cache_http_failure_falls_back_to_dot_l(self):
        cache = {}
        with patch("accounts.freetrade_engine.yahoo_engine.search_by_isin", side_effect=Exception("timeout")), \
             patch("accounts.freetrade_engine.time.sleep"):
            ticker, mapped = resolve_ticker("ACWI", "IE00B6R52259", "MUTUAL_FUND_EXCHANGE", cache, FT_CONFIG)

        assert ticker == "ACWI.L"
        assert mapped is True

    def test_nan_isin_falls_back_to_dot_l(self):
        cache = {}
        ticker, mapped = resolve_ticker("HSBA", float("nan"), "MUTUAL_FUND_EXCHANGE", cache, FT_CONFIG)
        assert ticker == "HSBA.L"
        assert mapped is True

    def test_empty_isin_string_falls_back_to_dot_l(self):
        cache = {}
        ticker, mapped = resolve_ticker("HSBA", "   ", "MUTUAL_FUND_EXCHANGE", cache, FT_CONFIG)
        assert ticker == "HSBA.L"
        assert mapped is True


class TestUsMics:

    def test_xnas_ticker_returned_uppercased(self):
        ticker, mapped = resolve_ticker("aapl", None, "XNAS", {}, FT_CONFIG)
        assert ticker == "AAPL"
        assert mapped is True

    def test_dot_replaced_with_hyphen_for_us(self):
        """BRK.B must become BRK-B, not BRK.B."""
        ticker, mapped = resolve_ticker("BRK.B", None, "XNYS", {}, FT_CONFIG)
        assert ticker == "BRK-B"
        assert mapped is True

    def test_bats_mic_treated_as_us(self):
        ticker, mapped = resolve_ticker("SPY", None, "BATS", {}, FT_CONFIG)
        assert ticker == "SPY"
        assert mapped is True


class TestUnsupportedMic:

    def test_xetr_not_in_exchanges_returns_none_false(self):
        ticker, mapped = resolve_ticker("SAP", None, "XETR", {}, FT_CONFIG)
        assert ticker is None
        assert mapped is False

    def test_xpar_not_in_exchanges_returns_none_false(self):
        ticker, mapped = resolve_ticker("AIR", None, "XPAR", {}, FT_CONFIG)
        assert ticker is None
        assert mapped is False

    def test_unknown_mic_returns_none_false(self):
        ticker, mapped = resolve_ticker("XYZ", None, "UNKN", {}, FT_CONFIG)
        assert ticker is None
        assert mapped is False


class TestLondonEquities:

    def test_xlon_appends_dot_l(self):
        ticker, mapped = resolve_ticker("SHEL", None, "XLON", {}, FT_CONFIG)
        assert ticker == "SHEL.L"
        assert mapped is True

    def test_trailing_dot_stripped_before_appending_l(self):
        """Freetrade exports RR. and BP. — must not become RR..L."""
        ticker, mapped = resolve_ticker("RR.", None, "XLON", {}, FT_CONFIG)
        assert ticker == "RR.L"
        assert mapped is True

    def test_internal_dot_becomes_hyphen_for_a_london_share_class(self):
        """Freetrade exports BT.A; Yahoo's symbol is BT-A.L, which is what index_engine and lse_scraper write."""
        ticker, mapped = resolve_ticker("BT.A", None, "XLON", {}, FT_CONFIG)
        assert ticker == "BT-A.L"
        assert mapped is True

    def test_internal_dot_becomes_hyphen_in_the_mutual_fund_fallback(self):
        ticker, mapped = resolve_ticker("ABC.X", None, "MUTUAL_FUND_EXCHANGE", {}, FT_CONFIG)
        assert ticker == "ABC-X.L"
        assert mapped is True

    def test_whitespace_stripped_from_symbol(self):
        ticker, mapped = resolve_ticker("  BP  ", None, "XLON", {}, FT_CONFIG)
        assert ticker == "BP.L"
        assert mapped is True


def _sitemap(*entries):
    locs = "".join(f"<url><loc>https://web.freetrade.io/universe/{c}/{s}</loc></url>" for c, s in entries)
    return f'<?xml version="1.0"?><urlset>{locs}</urlset>'


def _row(ticker):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM market_universe WHERE ticker = ?", (ticker,)).fetchone()
    finally:
        conn.close()


def _seed(ticker, **cols):
    cols = {"is_freetrade": 1, **cols}
    conn = get_connection()
    try:
        names = ", ".join(["ticker", *cols])
        marks = ", ".join("?" * (len(cols) + 1))
        conn.execute(f"INSERT OR REPLACE INTO market_universe ({names}) VALUES ({marks})", (ticker, *cols.values()))
        conn.commit()
    finally:
        conn.close()


def _stamp(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def sync_env():
    with patch("accounts.freetrade_engine.load_isin_cache", return_value={}), \
         patch("accounts.freetrade_engine.save_isin_cache"), \
         patch("accounts.freetrade_engine.load_blacklist", return_value=set()), \
         patch("accounts.freetrade_engine.load_config", return_value={"FREETRADE_MAPPINGS": FT_CONFIG}):
        yield


def _run_sync(xml, **kw):
    with patch("accounts.freetrade_engine.fetch_body", return_value=xml):
        return ft.sync_freetrade_universe(**kw)


class TestParseSitemap:

    def test_entries_are_country_and_symbol_and_amp_is_unescaped(self):
        xml = _sitemap(("US", "AAPL"), ("GB", "AT&amp;T"), ("GB", "GB00B3X7QG63"))
        assert ft.parse_sitemap(xml) == [("US", "AAPL"), ("GB", "AT&T"), ("GB", "GB00B3X7QG63")]

    def test_other_urls_are_ignored(self):
        xml = "<loc>https://web.freetrade.io/about</loc><loc>https://example.com/universe/US/X</loc>"
        assert ft.parse_sitemap(xml) == []


class TestSitemapMic:

    @pytest.mark.parametrize("country,symbol,mic", [
        ("US", "AAPL", "XNAS"),
        ("GB", "SHEL", "XLON"),
        ("GB", "GB00B3X7QG63", "MUTUAL_FUND_EXCHANGE"),
        ("US", "GB00B3X7QG63", "XNAS"),
        ("DE", "SAP", None),
    ])
    def test_mapping(self, country, symbol, mic):
        assert ft.sitemap_mic(country, symbol) == mic


@pytest.mark.usefixtures("sync_env")
class TestSyncFreetradeUniverse:

    def test_unknown_countries_warn_and_ignored_ones_are_silent(self, caplog):
        xml = _sitemap(("US", "ZZFTA"), ("FR", "AIR"), ("DE", "SAP"), ("JP", "7203"))
        with caplog.at_level(logging.WARNING, logger="accounts.freetrade_engine"):
            _run_sync(xml, country=None, limit=None)
        warning = next(r.getMessage() for r in caplog.records if "not covered" in r.getMessage())
        assert "JP" in warning and "FR" not in warning and "DE" not in warning

    def test_full_run_resets_flags_and_flags_listed_tickers(self):
        _seed("ZZFTOLD", is_freetrade=1)
        _seed("ZZFTKEEP", is_freetrade=1)
        _seed("ZZFTIDX", is_freetrade=0)
        xml = _sitemap(("US", "ZZFTKEEP"), ("US", "ZZFTIDX"))
        with patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0):
            result = _run_sync(xml)
        assert _row("ZZFTOLD")["is_freetrade"] == 0
        assert _row("ZZFTKEEP")["is_freetrade"] == 1
        assert _row("ZZFTIDX")["is_freetrade"] == 1
        assert _row("ZZFTKEEP")["exchange"] == "US Equities"
        assert result["listed"] == 2
        assert result["pages"] == {"ZZFTKEEP": ("US", "ZZFTKEEP"), "ZZFTIDX": ("US", "ZZFTIDX")}

    def test_new_count_only_counts_tickers_not_flagged_before(self):
        _seed("ZZFTHAVE")
        xml = _sitemap(("US", "ZZFTHAVE"), ("US", "ZZFTFRESH"))
        with patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0):
            result = _run_sync(xml)
        assert result["new"] == 1

    def test_existing_name_subtitle_url_and_quote_type_are_preserved(self):
        _seed("ZZFTNAME", company_name="Kept Name", freetrade_subtitle="Kept sub",
              freetrade_url="https://example.com/kiid.pdf", quote_type="ETF")
        with patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0):
            _run_sync(_sitemap(("US", "ZZFTNAME")))
        row = _row("ZZFTNAME")
        assert (row["company_name"], row["freetrade_subtitle"], row["freetrade_url"], row["quote_type"]) == (
            "Kept Name", "Kept sub", "https://example.com/kiid.pdf", "ETF")

    def test_quote_type_is_filled_when_missing(self):
        _seed("ZZFTQT", quote_type=None)
        with patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0):
            _run_sync(_sitemap(("US", "ZZFTQT")))
        assert _row("ZZFTQT")["quote_type"] == "EQUITY"

    def test_incomplete_sitemap_raises_and_changes_no_flags(self):
        for i in range(10):
            _seed(f"ZZFTG{i}")
        conn = get_connection()
        try:
            flagged = conn.execute("SELECT COUNT(*) FROM market_universe WHERE is_freetrade = 1").fetchone()[0]
        finally:
            conn.close()
        with pytest.raises(RuntimeError, match="incomplete"):
            _run_sync(_sitemap(("US", "ZZFTG0")))
        conn = get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM market_universe WHERE is_freetrade = 1").fetchone()[0] == flagged
        finally:
            conn.close()
        assert _row("ZZFTG5")["is_freetrade"] == 1

    def test_partial_run_neither_resets_nor_guards(self):
        _seed("ZZFTOTHER")
        result = _run_sync(_sitemap(("US", "ZZFTPART"), ("GB", "ZZFTGB")), country="US")
        assert _row("ZZFTOTHER")["is_freetrade"] == 1
        assert _row("ZZFTPART")["is_freetrade"] == 1
        assert _row("ZZFTGB") is None
        assert result["listed"] == 1

    def test_limit_run_does_not_reset(self):
        _seed("ZZFTOTHER2")
        _run_sync(_sitemap(("US", "ZZFTLIM1"), ("US", "ZZFTLIM2")), limit=1)
        assert _row("ZZFTOTHER2")["is_freetrade"] == 1
        assert _row("ZZFTLIM1")["is_freetrade"] == 1
        assert _row("ZZFTLIM2") is None

    def test_empty_sitemap_raises(self):
        with pytest.raises(RuntimeError, match="no instruments"):
            _run_sync("<urlset></urlset>")

    def test_fund_symbol_resolves_through_the_isin_and_is_a_mutual_fund(self):
        with patch("accounts.freetrade_engine.yahoo_engine.search_by_isin", return_value="ZZFTFUND.L"), \
             patch("accounts.freetrade_engine.time.sleep"):
            result = _run_sync(_sitemap(("GB", "GB00B3X7QG63")), country="GB")
        assert result["pages"] == {"ZZFTFUND.L": ("GB", "GB00B3X7QG63")}
        assert _row("ZZFTFUND.L")["quote_type"] == "MUTUALFUND"


def _chunk(text):
    return f'self.__next_f.push([1,{json.dumps(text)}])'


def _page(*chunks):
    return "<html><script>" + "</script><script>".join(_chunk(c) for c in chunks) + "</script></html>"


def _record(**over):
    rec = {"__typename": "UnauthenticatedInstrument", "id": "US0378331005", "name": {"long": "  Apple Inc  "},
           "subtitle": "Tech giant", "kiid": "https://example.com/kiid.pdf", "assetClass": "EQUITY"}
    rec.update(over)
    return rec


def _instrument_text(rec):
    return '1:{"a":1,"instrument":' + json.dumps(rec, separators=(",", ":")) + ',"b":2}\n'


class TestParseInstrumentPage:

    def test_reads_the_record(self):
        details = ft.parse_instrument_page(_page('0:"x"\n', _instrument_text(_record())))
        assert details == {"isin": "US0378331005", "company_name": "Apple Inc", "subtitle": "Tech giant",
                           "kiid_url": "https://example.com/kiid.pdf", "quote_type": "EQUITY"}

    def test_record_split_across_two_chunks(self):
        text = _instrument_text(_record(subtitle="Split subtitle"))
        cut = text.index("Split") + 3
        details = ft.parse_instrument_page(_page(text[:cut], text[cut:]))
        assert details["subtitle"] == "Split subtitle"
        assert details["company_name"] == "Apple Inc"

    def test_non_https_kiid_is_dropped(self):
        details = ft.parse_instrument_page(_page(_instrument_text(_record(kiid="http://example.com/k.pdf"))))
        assert details["kiid_url"] is None

    @pytest.mark.parametrize("asset,expected", [("ETF", "ETF"), ("MUTUAL_FUND", "MUTUALFUND"), ("BOND", None)])
    def test_asset_class_maps_to_quote_type(self, asset, expected):
        details = ft.parse_instrument_page(_page(_instrument_text(_record(assetClass=asset))))
        assert details["quote_type"] == expected

    def test_bad_isin_is_none(self):
        details = ft.parse_instrument_page(_page(_instrument_text(_record(id="nope"))))
        assert details["isin"] is None

    def test_page_without_record_is_none(self):
        assert ft.parse_instrument_page(_page('0:"nothing here"\n')) is None
        assert ft.parse_instrument_page("<html></html>") is None


def _details(**over):
    d = {"isin": "US0378331005", "company_name": "Apple Inc", "subtitle": "Tech", "kiid_url": "https://example.com/k.pdf",
         "quote_type": "EQUITY"}
    d.update(over)
    return d


def _http_error(status):
    resp = requests.Response()
    resp.status_code = status
    return requests.HTTPError(response=resp)


@pytest.fixture
def no_priority():
    with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=[]), \
         patch("accounts.freetrade_engine.time.sleep") as sleep:
        yield sleep


class TestEnrichmentQueue:

    def test_order_is_priority_then_never_enriched_then_oldest_and_fresh_rows_are_excluded(self):
        _seed("ZZEQFRESH", freetrade_enriched_at=_stamp(1))
        _seed("ZZEQOLD", freetrade_enriched_at=_stamp(200))
        _seed("ZZEQOLDER", freetrade_enriched_at=_stamp(300))
        _seed("ZZEQNEVER", freetrade_enriched_at=None)
        _seed("ZZEQHELD", freetrade_enriched_at=_stamp(100))
        _seed("ZZEQOFF", is_freetrade=0, freetrade_enriched_at=None)
        with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=["ZZEQHELD"]):
            queue = [t for t in ft.enrichment_queue() if t.startswith("ZZEQ")]
        assert queue == ["ZZEQHELD", "ZZEQNEVER", "ZZEQOLDER", "ZZEQOLD"]


class TestEnrichFreetradeInstruments:

    def test_writes_details_with_coalesce_and_stamp(self, no_priority):
        _seed("ZZENR1", company_name="Existing Name", quote_type="ETF")
        _seed("ZZENR2", company_name=None, quote_type=None)
        pages = {"ZZENR1": ("US", "ZZENR1"), "ZZENR2": ("US", "ZZENR2")}
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENR1", "ZZENR2"]), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page"), \
             patch("accounts.freetrade_engine.parse_instrument_page", side_effect=[
                 _details(quote_type=None), _details(isin="GB00B3X7QG63")]):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert summary == {"queued": 2, "enriched": 2, "failed": 0, "stopped": None}
        one, two = _row("ZZENR1"), _row("ZZENR2")
        assert (one["company_name"], one["quote_type"]) == ("Existing Name", "ETF")
        assert (two["company_name"], two["quote_type"]) == ("Apple Inc", "EQUITY")
        assert one["isin"] == "US0378331005" and one["freetrade_subtitle"] == "Tech"
        assert one["freetrade_url"] == "https://example.com/k.pdf"
        assert two["isin"] == "GB00B3X7QG63"
        assert one["freetrade_enriched_at"] >= _stamp(0)[:10]
        assert no_priority.call_count == 1

    def test_429_stops_the_run(self, no_priority):
        _seed("ZZENS1")
        _seed("ZZENS2")
        pages = {"ZZENS1": ("US", "ZZENS1"), "ZZENS2": ("US", "ZZENS2")}
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENS1", "ZZENS2"]), \
             patch("accounts.freetrade_engine.fetch_body", side_effect=_http_error(429)) as fetch:
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert "429" in summary["stopped"]
        assert fetch.call_count == 1
        assert _row("ZZENS1")["freetrade_enriched_at"] is None

    def test_404_is_skipped_and_not_a_failure(self, no_priority):
        _seed("ZZEN404")
        _seed("ZZEN200")
        pages = {"ZZEN404": ("US", "ZZEN404"), "ZZEN200": ("US", "ZZEN200")}
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZEN404", "ZZEN200"]), \
             patch("accounts.freetrade_engine.fetch_body", side_effect=[_http_error(404), "page"]), \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert summary == {"queued": 2, "enriched": 1, "failed": 0, "stopped": None}

    def test_consecutive_failures_stop_the_run(self, no_priority):
        tickers = [f"ZZENF{i}" for i in range(8)]
        pages = {t: ("US", t) for t in tickers}
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=tickers), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page") as fetch, \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=None):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert summary["failed"] == ft.FREETRADE_ENRICH_MAX_FAILURES == fetch.call_count
        assert summary["stopped"] and summary["enriched"] == 0

    def test_a_success_resets_the_failure_streak(self, no_priority):
        tickers = [f"ZZENR{i}" for i in range(9, 17)]
        pages = {t: ("US", t) for t in tickers}
        for t in tickers:
            _seed(t)
        results = [None] * 4 + [_details()] + [None] * 3
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=tickers), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page"), \
             patch("accounts.freetrade_engine.parse_instrument_page", side_effect=results):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert summary == {"queued": 8, "enriched": 1, "failed": 7, "stopped": None}

    def test_tickers_missing_from_the_page_map_are_skipped(self, no_priority):
        _seed("ZZENM1")
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENM1", "ZZENM2"]), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page") as fetch, \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            summary = ft.enrich_freetrade_instruments({"ZZENM1": ("US", "ZZENM1")}, batch_size=10)
        assert summary["queued"] == 1 and fetch.call_count == 1

    def test_batch_size_caps_the_queue(self, no_priority):
        tickers = [f"ZZENB{i}" for i in range(4)]
        pages = {t: ("US", t) for t in tickers}
        for t in tickers:
            _seed(t)
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=tickers), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page"), \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=2)
        assert summary["queued"] == 2 and summary["enriched"] == 2

    def test_symbol_is_url_quoted_in_the_page_url(self, no_priority):
        _seed("ZZENQ")
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENQ"]), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page") as fetch, \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            ft.enrich_freetrade_instruments({"ZZENQ": ("GB", "A/B")}, batch_size=1)
        assert fetch.call_args.args[0] == "https://web.freetrade.io/universe/GB/A%2FB"


class TestEnrichmentBreakdown:

    def _cfg(self, **over):
        cfg = {"ENABLED": True, "ENRICH_ENABLED": True, "BATCH_SIZE": 2, "FREQUENCY": "mon-fri"}
        cfg.update(over)
        return {"SCHEDULING": {"FREETRADE_SYNC": cfg}}

    def _seed_mix(self):
        conn = get_connection()
        try:
            conn.execute("UPDATE market_universe SET is_freetrade = 0")
            conn.commit()
        finally:
            conn.close()
        _seed("ZZEB1", freetrade_enriched_at=None)
        _seed("ZZEB2", freetrade_enriched_at=None)
        _seed("ZZEB3", freetrade_enriched_at=None)
        _seed("ZZEB4", freetrade_enriched_at=_stamp(200))
        _seed("ZZEB5", freetrade_enriched_at=_stamp(0))

    def test_counts_and_days_to_clear(self):
        self._seed_mix()
        with patch("accounts.freetrade_engine.load_config", return_value=self._cfg()):
            b = ft.enrichment_breakdown()
        assert (b["eligible_count"], b["enriched_count"], b["stale_count"], b["pending_count"],
                b["refreshed_24h_count"]) == (5, 2, 1, 4, 1)
        assert b["batch_size"] == 2 and b["runs_to_clear"] == 2
        assert b["days_to_clear"] == 3
        assert b["refresh_days"] == ft.FREETRADE_ENRICH_REFRESH_DAYS

    def test_days_to_clear_follows_the_frequency(self):
        self._seed_mix()
        with patch("accounts.freetrade_engine.load_config", return_value=self._cfg(FREQUENCY="sat,sun")):
            assert ft.enrichment_breakdown()["days_to_clear"] == 7

    @pytest.mark.parametrize("over", [{"ENRICH_ENABLED": False}, {"ENABLED": False}])
    def test_days_to_clear_is_none_unless_scheduled(self, over):
        self._seed_mix()
        with patch("accounts.freetrade_engine.load_config", return_value=self._cfg(**over)):
            b = ft.enrichment_breakdown()
        assert b["days_to_clear"] is None and b["runs_to_clear"] == 2
