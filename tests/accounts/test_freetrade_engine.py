"""
tests/accounts/test_freetrade_engine.py  ── FREETRADE ENGINE

Covers resolve_ticker() routing:
  - MUTUAL_FUND_EXCHANGE → (None, False): UK funds resolve through freetrade_listings, never by a guessed symbol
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

pytestmark = pytest.mark.restore_tables("market_universe", "freetrade_listings")

FT_CONFIG = {
    "US_MICS": ["XNAS", "XNYS", "BATS"],
    "EXCHANGES": {
        "XLON": {"ui_name": "London Stock Exchange"},
        "MUTUAL_FUND_EXCHANGE": {"ui_name": "Mutual Funds"},
    },
}


class TestMutualFundExchange:

    @pytest.mark.parametrize("symbol", ["VWRL", "GB00B3X7QG63", "ABC.X"])
    def test_a_fund_is_never_resolved_by_a_guess(self, symbol):
        assert resolve_ticker(symbol, "MUTUAL_FUND_EXCHANGE", FT_CONFIG) == (None, False)


class TestUsMics:

    def test_xnas_ticker_returned_uppercased(self):
        ticker, mapped = resolve_ticker("aapl", "XNAS", FT_CONFIG)
        assert ticker == "AAPL"
        assert mapped is True

    def test_dot_replaced_with_hyphen_for_us(self):
        """BRK.B must become BRK-B, not BRK.B."""
        ticker, mapped = resolve_ticker("BRK.B", "XNYS", FT_CONFIG)
        assert ticker == "BRK-B"
        assert mapped is True

    def test_bats_mic_treated_as_us(self):
        ticker, mapped = resolve_ticker("SPY", "BATS", FT_CONFIG)
        assert ticker == "SPY"
        assert mapped is True


class TestUnsupportedMic:

    def test_xetr_not_in_exchanges_returns_none_false(self):
        ticker, mapped = resolve_ticker("SAP", "XETR", FT_CONFIG)
        assert ticker is None
        assert mapped is False

    def test_xpar_not_in_exchanges_returns_none_false(self):
        ticker, mapped = resolve_ticker("AIR", "XPAR", FT_CONFIG)
        assert ticker is None
        assert mapped is False

    def test_unknown_mic_returns_none_false(self):
        ticker, mapped = resolve_ticker("XYZ", "UNKN", FT_CONFIG)
        assert ticker is None
        assert mapped is False


class TestLondonEquities:

    def test_xlon_appends_dot_l(self):
        ticker, mapped = resolve_ticker("SHEL", "XLON", FT_CONFIG)
        assert ticker == "SHEL.L"
        assert mapped is True

    def test_trailing_dot_stripped_before_appending_l(self):
        """Freetrade exports RR. and BP. — must not become RR..L."""
        ticker, mapped = resolve_ticker("RR.", "XLON", FT_CONFIG)
        assert ticker == "RR.L"
        assert mapped is True

    def test_internal_dot_becomes_hyphen_for_a_london_share_class(self):
        """Freetrade exports BT.A; Yahoo's symbol is BT-A.L, which is what index_engine and lse_scraper write."""
        ticker, mapped = resolve_ticker("BT.A", "XLON", FT_CONFIG)
        assert ticker == "BT-A.L"
        assert mapped is True

    def test_whitespace_stripped_from_symbol(self):
        ticker, mapped = resolve_ticker("  BP  ", "XLON", FT_CONFIG)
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


def _listing(country, symbol, status="pending", **cols):
    cols = {"status": status, **cols}
    conn = get_connection()
    try:
        names = ", ".join(["country", "symbol", *cols])
        marks = ", ".join("?" * (len(cols) + 2))
        conn.execute(f"INSERT OR REPLACE INTO freetrade_listings ({names}) VALUES ({marks})", (country, symbol, *cols.values()))
        conn.commit()
    finally:
        conn.close()


def _listing_row(country, symbol):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM freetrade_listings WHERE country = ? AND symbol = ?", (country, symbol)).fetchone()
    finally:
        conn.close()


def _listing_keys():
    conn = get_connection()
    try:
        return {(r[0], r[1]) for r in conn.execute("SELECT country, symbol FROM freetrade_listings")}
    finally:
        conn.close()


@pytest.fixture
def sync_env():
    with patch("accounts.freetrade_engine.load_isin_cache", return_value={}), \
         patch("accounts.freetrade_engine.time.sleep"), \
         patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[]), \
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
        ("DE", "SAPd", None),
        ("FR", "ELECp", None),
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


FUND_ISIN, FUND2_ISIN = "GB00ZZFTFUN1", "GB00ZZFTFUN2"
FUND_INFO = {"regularMarketPrice": 101.5, "exchange": "LSE", "currency": "GBp"}


def _fund_yahoo(symbol="0PZZFT1.L", info=FUND_INFO):
    return (patch("accounts.freetrade_eu.yahoo_engine.isin_listings",
                  return_value=[{"symbol": symbol, "exchange": "LSE", "quote_type": None}]),
            patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=info))


@pytest.mark.usefixtures("sync_env")
@patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0)
class TestSyncFunds:

    def test_a_fund_is_registered_pending_without_a_ticker_and_is_not_flagged_before_its_check(self):
        with patch("accounts.freetrade_engine.FREETRADE_FUND_CHECKS_PER_RUN", 0):
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        row = _listing_row("GB", FUND_ISIN)
        assert (row["status"], row["ticker"], row["isin"]) == ("pending", None, FUND_ISIN)
        assert result["pages"] == {"ZZFTUS": ("US", "ZZFTUS")}

    def test_a_pending_fund_with_a_legacy_ticker_stays_flagged_until_checked(self):
        with patch("accounts.freetrade_engine.load_isin_cache", return_value={FUND_ISIN: "0PZZFTOLD.L"}), \
             patch("accounts.freetrade_engine.FREETRADE_FUND_CHECKS_PER_RUN", 0):
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        row = _listing_row("GB", FUND_ISIN)
        assert (row["status"], row["ticker"]) == ("pending", "0PZZFTOLD.L")
        uni = _row("0PZZFTOLD.L")
        assert (uni["is_freetrade"], uni["exchange"], uni["quote_type"]) == (1, "Mutual Funds", "MUTUALFUND")
        assert result["pages"]["0PZZFTOLD.L"] == ("GB", FUND_ISIN)

    def test_the_legacy_cache_seeds_only_a_newly_registered_fund(self):
        _listing("GB", FUND_ISIN, "resolved", ticker="0PZZFT1.L", isin=FUND_ISIN)
        with patch("accounts.freetrade_engine.load_isin_cache", return_value={FUND_ISIN: "0PZZFTOLD.L"}):
            _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        assert _listing_row("GB", FUND_ISIN)["ticker"] == "0PZZFT1.L"

    def test_a_checked_fund_is_resolved_flagged_with_the_fund_label_and_gets_a_page(self):
        listings, info = _fund_yahoo()
        with listings, info:
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        row = _listing_row("GB", FUND_ISIN)
        assert (row["status"], row["ticker"], row["reason"]) == ("resolved", "0PZZFT1.L", None) and row["checked_at"]
        uni = _row("0PZZFT1.L")
        assert (uni["is_freetrade"], uni["exchange"], uni["quote_type"]) == (1, "Mutual Funds", "MUTUALFUND")
        assert result["pages"]["0PZZFT1.L"] == ("GB", FUND_ISIN)
        assert result["listed"] == 2 and result["new"] == 2

    def test_an_unresolved_fund_drops_its_legacy_flag_and_is_not_checked_again(self):
        with patch("accounts.freetrade_engine.load_isin_cache", return_value={FUND_ISIN: "0PZZFTOLD.L"}), \
             patch("accounts.freetrade_engine.FREETRADE_FUND_CHECKS_PER_RUN", 0):
            _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[]) as listings:
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
            _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        row = _listing_row("GB", FUND_ISIN)
        assert (row["status"], row["ticker"]) == ("unresolved", None) and "London Stock Exchange" in row["reason"]
        assert _row("0PZZFTOLD.L")["is_freetrade"] == 0
        assert "0PZZFTOLD.L" not in result["pages"]
        listings.assert_called_once_with(FUND_ISIN)

    def test_a_yahoo_failure_leaves_the_fund_pending_and_flagged(self):
        _listing("GB", FUND_ISIN, "pending", ticker="0PZZFTOLD.L", isin=FUND_ISIN)
        _seed("0PZZFTOLD.L", quote_type="MUTUALFUND")
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", side_effect=RuntimeError("HTTP 429")):
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        assert _listing_row("GB", FUND_ISIN)["status"] == "pending"
        assert _row("0PZZFTOLD.L")["is_freetrade"] == 1
        assert "0PZZFTOLD.L" in result["pages"]

    def test_repeated_yahoo_failures_end_the_check_run(self):
        isins = [f"GB00ZZFTF{i:03d}" for i in range(ft.FREETRADE_ENRICH_MAX_FAILURES + 3)]
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", side_effect=RuntimeError("HTTP 429")) as listings:
            _run_sync(_sitemap(("US", "ZZFTUS"), *[("GB", i) for i in isins]))
        assert listings.call_count == ft.FREETRADE_ENRICH_MAX_FAILURES

    def test_the_run_checks_at_most_the_per_run_limit_and_tickerless_funds_first(self):
        _listing("GB", FUND2_ISIN, "pending", ticker="0PZZFTOLD2.L", isin=FUND2_ISIN)
        with patch("accounts.freetrade_engine.FREETRADE_FUND_CHECKS_PER_RUN", 1), \
             patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[]) as listings:
            _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN), ("GB", FUND2_ISIN)))
        listings.assert_called_once_with(FUND_ISIN)
        assert _listing_row("GB", FUND2_ISIN)["status"] == "pending"

    def test_a_blacklisted_resolved_fund_is_not_flagged(self):
        listings, info = _fund_yahoo()
        with listings, info, patch("accounts.freetrade_engine.load_blacklist", return_value={"0PZZFT1.L"}):
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        assert _listing_row("GB", FUND_ISIN)["status"] == "resolved"
        assert _row("0PZZFT1.L") is None and "0PZZFT1.L" not in result["pages"]

    def test_a_full_run_prunes_a_fund_the_sitemap_dropped_and_keeps_a_listed_one(self):
        _listing("GB", FUND_ISIN, "resolved", ticker="0PZZFT1.L", isin=FUND_ISIN)
        _listing("GB", FUND2_ISIN, "resolved", ticker="0PZZFT2.L", isin=FUND2_ISIN)
        _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)))
        assert ("GB", FUND_ISIN) in _listing_keys() and ("GB", FUND2_ISIN) not in _listing_keys()

    def test_a_us_only_run_checks_no_funds(self):
        _listing("GB", FUND_ISIN, "pending", isin=FUND_ISIN)
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings") as listings:
            _run_sync(_sitemap(("US", "ZZFTUS"), ("GB", FUND_ISIN)), country="US")
        listings.assert_not_called()

    def test_fund_entries_are_not_mapped_as_london_equities(self):
        with patch("accounts.freetrade_engine.FREETRADE_FUND_CHECKS_PER_RUN", 0):
            result = _run_sync(_sitemap(("GB", "ZZFTSHEL"), ("GB", FUND_ISIN)))
        assert set(result["pages"]) == {"ZZFTSHEL.L"}


@pytest.mark.usefixtures("sync_env")
@patch("accounts.freetrade_engine.FREETRADE_SITEMAP_MIN_SHARE", 0.0)
class TestSyncEuListings:

    def test_eu_entries_are_registered_pending_and_have_no_page_of_their_own(self):
        xml = _sitemap(("US", "ZZFTUS"), ("FR", "ELECp"), ("SE", "WALLB"), ("DE", "LOTBb"))
        result = _run_sync(xml)
        assert {k for k in _listing_keys() if k[1] in ("ELECp", "WALLB", "LOTBb")} == {("FR", "ELECp"), ("SE", "WALLB"), ("DE", "LOTBb")}
        assert _listing_row("FR", "ELECp")["status"] == "pending"
        assert result["pages"] == {"ZZFTUS": ("US", "ZZFTUS")}
        assert result["listed"] == 1

    def test_registering_again_keeps_the_stored_resolution(self):
        _listing("FR", "ELECp", "resolved", ticker="ELEC.PA")
        _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "ELECp")))
        assert _listing_row("FR", "ELECp")["status"] == "resolved"

    def test_a_full_run_prunes_entries_the_sitemap_no_longer_lists(self):
        _listing("DE", "GONEd")
        _listing("FR", "KEEPp")
        _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "KEEPp")))
        assert ("DE", "GONEd") not in _listing_keys()
        assert ("FR", "KEEPp") in _listing_keys()

    def test_a_country_or_limit_run_does_not_prune(self):
        _listing("DE", "GONEd")
        _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "KEEPp")), country="US")
        _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "KEEPp")), limit=1)
        assert ("DE", "GONEd") in _listing_keys()

    def test_resolved_and_manual_entries_are_flagged_with_the_venue_label_and_get_a_page(self):
        _seed("ZZFTOLD", is_freetrade=1)
        _listing("FR", "ELECp", "resolved", ticker="ELEC.PA")
        _listing("FI", "KESKBh", "manual", ticker="KESKOB.HE")
        _listing("SE", "WALLB", "unresolved", reason="No venue.")
        _listing("DE", "LOTBb", "pending")
        result = _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "ELECp"), ("FI", "KESKBh"), ("SE", "WALLB"), ("DE", "LOTBb")))
        assert _row("ZZFTOLD")["is_freetrade"] == 0
        assert (_row("ELEC.PA")["is_freetrade"], _row("ELEC.PA")["exchange"], _row("ELEC.PA")["quote_type"]) == (1, "Euronext Paris", "EQUITY")
        assert (_row("KESKOB.HE")["is_freetrade"], _row("KESKOB.HE")["exchange"]) == (1, "Nasdaq Helsinki")
        assert result["pages"] == {"ZZFTUS": ("US", "ZZFTUS"), "ELEC.PA": ("FR", "ELECp"), "KESKOB.HE": ("FI", "KESKBh")}
        assert result["listed"] == 3

    def test_a_blacklisted_resolved_ticker_is_not_flagged(self):
        _listing("FR", "ELECp", "resolved", ticker="ELEC.PA")
        with patch("accounts.freetrade_engine.load_blacklist", return_value={"ELEC.PA"}):
            result = _run_sync(_sitemap(("US", "ZZFTUS"), ("FR", "ELECp")))
        assert _row("ELEC.PA") is None
        assert "ELEC.PA" not in result["pages"]

    def test_a_sitemap_of_only_pending_eu_entries_has_nothing_to_flag_and_raises(self):
        with pytest.raises(RuntimeError, match="no instruments"):
            _run_sync(_sitemap(("FR", "ELECp")))


def _chunk(text):
    return f'self.__next_f.push([1,{json.dumps(text)}])'


def _page(*chunks):
    return "<html><script>" + "</script><script>".join(_chunk(c) for c in chunks) + "</script></html>"


def _record(**over):
    rec = {"__typename": "UnauthenticatedInstrument", "id": "US0378331005", "name": {"long": "  Apple Inc  "},
           "subtitle": "Tech giant", "kiid": "https://example.com/kiid.pdf", "assetClass": "EQUITY",
           "currency": "USD", "exchange": {"id": "XNAS"}}
    rec.update(over)
    return rec


def _instrument_text(rec):
    return '1:{"a":1,"instrument":' + json.dumps(rec, separators=(",", ":")) + ',"b":2}\n'


class TestParseInstrumentPage:

    def test_reads_the_record(self):
        details = ft.parse_instrument_page(_page('0:"x"\n', _instrument_text(_record())))
        assert details == {"isin": "US0378331005", "company_name": "Apple Inc", "subtitle": "Tech giant",
                           "kiid_url": "https://example.com/kiid.pdf", "quote_type": "EQUITY",
                           "venue_mic": "XNAS", "currency": "USD"}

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

    @pytest.mark.parametrize("over,venue,currency", [
        ({"currency": "UNKNOWN", "exchange": None}, None, None),
        ({"currency": "EUR", "exchange": {"id": "XPAR"}}, "XPAR", "EUR"),
        ({"currency": None, "exchange": {"id": "X PAR"}}, None, None),
        ({"currency": "GBp", "exchange": {}}, None, "GBp"),
    ])
    def test_venue_and_currency_are_read_only_when_well_formed(self, over, venue, currency):
        details = ft.parse_instrument_page(_page(_instrument_text(_record(**over))))
        assert (details["venue_mic"], details["currency"]) == (venue, currency)

    def test_page_without_record_is_none(self):
        assert ft.parse_instrument_page(_page('0:"nothing here"\n')) is None
        assert ft.parse_instrument_page("<html></html>") is None


def _details(**over):
    d = {"isin": "US0378331005", "company_name": "Apple Inc", "subtitle": "Tech", "kiid_url": "https://example.com/k.pdf",
         "quote_type": "EQUITY", "venue_mic": "XNAS", "currency": "USD"}
    d.update(over)
    return d


def _summary(**over):
    base = {"queued": 0, "enriched": 0, "resolved": 0, "unresolved": 0, "missing": 0, "failed": 0, "stopped": None}
    base.update(over)
    return base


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


    def test_a_missing_page_is_left_out_for_the_retry_days_then_queued_after_everything_else(self):
        _seed("ZZEQNEVER", freetrade_enriched_at=None)
        _seed("ZZEQOLD", freetrade_enriched_at=_stamp(200))
        _seed("ZZEQEXPIRED", freetrade_enriched_at=None, freetrade_page_missing_at=_stamp(ft.FREETRADE_PAGE_MISSING_RETRY_DAYS + 3))
        _seed("ZZEQRECENT", freetrade_enriched_at=None, freetrade_page_missing_at=_stamp(1))
        with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=[]):
            queue = [t for t in ft.enrichment_queue() if t.startswith("ZZEQ")]
        assert queue == ["ZZEQNEVER", "ZZEQOLD", "ZZEQEXPIRED"]


class TestWorkQueue:

    def _pages(self, *tickers):
        return {t: ("US", t) for t in tickers}

    def test_order_is_priority_then_eu_entries_then_the_rest(self):
        _seed("ZZWQHELD", freetrade_enriched_at=_stamp(100))
        _seed("ZZWQREST", freetrade_enriched_at=None)
        _listing("FR", "ZZWQ1p")
        _listing("DE", "ZZWQ2d")
        with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=["ZZWQHELD"]):
            queue = ft._work_queue(self._pages("ZZWQHELD", "ZZWQREST"), 10)
        assert queue == [("ZZWQHELD", "US", "ZZWQHELD"), (None, "DE", "ZZWQ2d"), (None, "FR", "ZZWQ1p"), ("ZZWQREST", "US", "ZZWQREST")]

    def test_eu_entries_in_back_off_are_left_out_and_expired_ones_come_last(self):
        _listing("FR", "ZZWQNEWp")
        _listing("DE", "ZZWQRECd", page_missing_at=_stamp(1))
        _listing("IT", "ZZWQEXPm", page_missing_at=_stamp(ft.FREETRADE_PAGE_MISSING_RETRY_DAYS + 2))
        _listing("NL", "ZZWQDONEa", "unresolved", reason="x")
        with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=[]):
            queue = ft._work_queue({}, 10)
        assert queue == [(None, "FR", "ZZWQNEWp"), (None, "IT", "ZZWQEXPm")]

    def test_batch_size_caps_the_combined_queue(self):
        _seed("ZZWQB1", freetrade_enriched_at=None)
        _listing("FR", "ZZWQB2p")
        with patch("accounts.freetrade_engine.get_portfolio_watchlist_tickers", return_value=[]):
            assert ft._work_queue(self._pages("ZZWQB1"), 1) == [(None, "FR", "ZZWQB2p")]
            assert ft._work_queue(self._pages("ZZWQB1"), 0) == []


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
        assert summary == _summary(queued=2, enriched=2)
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

    @pytest.mark.parametrize("http_status, outcome, problem", [(404, "ok", None), (500, "failed", "HTTP 500")])
    def test_the_instrument_page_request_records_its_outcome(self, no_priority, provider_calls, http_status, outcome, problem):
        _seed("ZZENOUT")
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENOUT"]), \
             patch("accounts.freetrade_engine.fetch_body", side_effect=_http_error(http_status)):
            ft.enrich_freetrade_instruments({"ZZENOUT": ("US", "ZZENOUT")}, batch_size=10)
        assert [(c.source, c.status, c.dataset, c.problem) for c in provider_calls] == [("freetrade", outcome, "instrument_page", problem)]

    def test_404_is_stamped_missing_and_not_a_failure(self, no_priority):
        _seed("ZZEN404")
        _seed("ZZEN200")
        pages = {"ZZEN404": ("US", "ZZEN404"), "ZZEN200": ("US", "ZZEN200")}
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZEN404", "ZZEN200"]), \
             patch("accounts.freetrade_engine.fetch_body", side_effect=[_http_error(404), "page"]), \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            summary = ft.enrich_freetrade_instruments(pages, batch_size=10)
        assert summary == _summary(queued=2, enriched=1, missing=1)
        assert _row("ZZEN404")["freetrade_page_missing_at"] >= _stamp(0)[:10]
        assert _row("ZZEN404")["freetrade_enriched_at"] is None
        assert _row("ZZEN200")["freetrade_page_missing_at"] is None

    def test_a_page_without_a_record_is_stamped_missing_and_still_counts_as_a_failure(self, no_priority):
        _seed("ZZENNR")
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENNR"]), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page"), \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=None):
            summary = ft.enrich_freetrade_instruments({"ZZENNR": ("US", "ZZENNR")}, batch_size=10)
        assert summary == _summary(queued=1, failed=1)
        assert _row("ZZENNR")["freetrade_page_missing_at"] >= _stamp(0)[:10]

    def test_a_failed_fetch_is_not_stamped_missing(self, no_priority):
        _seed("ZZENNET")
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENNET"]), \
             patch("accounts.freetrade_engine.fetch_body", side_effect=_http_error(500)):
            summary = ft.enrich_freetrade_instruments({"ZZENNET": ("US", "ZZENNET")}, batch_size=10)
        assert summary["failed"] == 1
        assert _row("ZZENNET")["freetrade_page_missing_at"] is None

    def test_a_good_page_clears_an_earlier_missing_stamp(self, no_priority):
        _seed("ZZENBACK", freetrade_page_missing_at=_stamp(30))
        with patch("accounts.freetrade_engine.enrichment_queue", return_value=["ZZENBACK"]), \
             patch("accounts.freetrade_engine.fetch_body", return_value="page"), \
             patch("accounts.freetrade_engine.parse_instrument_page", return_value=_details()):
            ft.enrich_freetrade_instruments({"ZZENBACK": ("US", "ZZENBACK")}, batch_size=10)
        assert _row("ZZENBACK")["freetrade_page_missing_at"] is None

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
        assert summary == _summary(queued=8, enriched=1, failed=7)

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


EU_DETAILS = dict(isin="FR0000031023", company_name="Elec SA", subtitle="Utilities", kiid_url=None, quote_type="EQUITY",
                  venue_mic="XPAR", currency="EUR")
ELEC_INFO = {"regularMarketPrice": 10.0, "exchange": "PAR", "currency": "EUR"}


@pytest.fixture
def eu_env(no_priority):
    with patch("accounts.freetrade_engine.load_blacklist", return_value=set()), \
         patch("accounts.freetrade_engine.fetch_body", return_value="page") as fetch:
        yield fetch


class TestEnrichEuListings:

    def _enrich(self, details=EU_DETAILS, batch_size=10):
        with patch("accounts.freetrade_engine.parse_instrument_page", return_value=dict(details)):
            return ft.enrich_freetrade_instruments({}, batch_size=batch_size)

    def test_a_resolved_entry_is_stored_flagged_and_enriched_from_its_page(self, eu_env):
        _listing("FR", "ELECp")
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[
                {"symbol": "ELEC.PA", "exchange": "PAR", "quote_type": "EQUITY"}]), \
             patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=ELEC_INFO):
            summary = self._enrich()
        assert summary == _summary(queued=1, resolved=1)
        assert eu_env.call_args.args[0] == "https://web.freetrade.io/universe/FR/ELECp"
        listing = _listing_row("FR", "ELECp")
        assert (listing["status"], listing["ticker"], listing["isin"], listing["venue_mic"], listing["currency"], listing["reason"]) == (
            "resolved", "ELEC.PA", "FR0000031023", "XPAR", "EUR", None)
        row = _row("ELEC.PA")
        assert (row["is_freetrade"], row["exchange"], row["isin"], row["company_name"], row["quote_type"]) == (
            1, "Euronext Paris", "FR0000031023", "Elec SA", "EQUITY")
        assert row["freetrade_enriched_at"] >= _stamp(0)[:10]

    def test_a_blacklisted_resolved_ticker_is_recorded_but_not_flagged(self, eu_env):
        _listing("FR", "ELECp")
        with patch("accounts.freetrade_engine.load_blacklist", return_value={"ELEC.PA"}), \
             patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[
                 {"symbol": "ELEC.PA", "exchange": "PAR", "quote_type": "EQUITY"}]), \
             patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info", return_value=ELEC_INFO):
            self._enrich()
        assert _listing_row("FR", "ELECp")["status"] == "resolved"
        assert _row("ELEC.PA") is None

    def test_an_unresolved_entry_keeps_its_reason_and_is_never_queued_again(self, eu_env):
        _listing("DE", "LOTBb")
        details = dict(EU_DETAILS, isin="BE0003604155", venue_mic="XETR")
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[
                {"symbol": "LOTB.BR", "exchange": "BRU", "quote_type": "EQUITY"}]):
            summary = self._enrich(details)
            again = self._enrich(details)
        assert summary == _summary(queued=1, unresolved=1)
        assert again == _summary()
        assert eu_env.call_count == 1
        listing = _listing_row("DE", "LOTBb")
        assert listing["status"] == "unresolved" and listing["ticker"] is None
        assert "Xetra" in listing["reason"] and "BE0003604155" in listing["reason"]
        assert listing["venue_mic"] == "XETR" and listing["checked_at"]
        assert _row("LOTB.BR") is None

    def test_a_page_without_a_venue_falls_back_to_the_sitemap_letter_and_is_stored_with_it(self, eu_env):
        _listing("SE", "WALLB")
        self._enrich(dict(EU_DETAILS, venue_mic=None, currency=None))
        listing = _listing_row("SE", "WALLB")
        assert listing["status"] == "unresolved" and listing["venue_mic"] is None
        _listing("FR", "ELECp")
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", return_value=[]):
            self._enrich(dict(EU_DETAILS, venue_mic=None))
        assert _listing_row("FR", "ELECp")["venue_mic"] == "XPAR"

    def test_a_yahoo_failure_leaves_the_entry_pending_and_does_not_end_the_run(self, eu_env):
        for i in range(ft.FREETRADE_ENRICH_MAX_FAILURES + 1):
            _listing("FR", f"ZZEUY{i}p")
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings", side_effect=RuntimeError("HTTP 429")):
            summary = self._enrich()
        assert summary == _summary(queued=6, failed=6)
        assert all(_listing_row("FR", f"ZZEUY{i}p")["status"] == "pending" for i in range(6))
        assert _listing_row("FR", "ZZEUY0p")["checked_at"] is None

    def test_a_404_page_stamps_the_entry_and_leaves_it_pending(self, eu_env):
        _listing("FR", "GONEp")
        eu_env.side_effect = _http_error(404)
        summary = ft.enrich_freetrade_instruments({}, batch_size=10)
        assert summary == _summary(queued=1, missing=1)
        listing = _listing_row("FR", "GONEp")
        assert listing["status"] == "pending" and listing["page_missing_at"] >= _stamp(0)[:10]
        assert ft._work_queue({}, 10) == []

    def test_a_page_without_a_record_stamps_the_entry_and_counts_as_a_failure(self, eu_env):
        _listing("FR", "NORECp")
        with patch("accounts.freetrade_engine.parse_instrument_page", return_value=None):
            summary = ft.enrich_freetrade_instruments({}, batch_size=10)
        assert summary == _summary(queued=1, failed=1)
        assert _listing_row("FR", "NORECp")["page_missing_at"] >= _stamp(0)[:10]

    def test_a_blocked_run_stops_before_touching_the_entry(self, eu_env):
        _listing("FR", "ELECp")
        eu_env.side_effect = _http_error(429)
        summary = ft.enrich_freetrade_instruments({}, batch_size=10)
        assert "429" in summary["stopped"]
        assert _listing_row("FR", "ELECp")["page_missing_at"] is None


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

    def test_page_missing_and_eu_counts(self):
        self._seed_mix()
        _seed("ZZEB6", freetrade_enriched_at=None, freetrade_page_missing_at=_stamp(1))
        _listing("FR", "ZZEBAp")
        _listing("DE", "ZZEBBd", page_missing_at=_stamp(1))
        _listing("IT", "ZZEBCm", page_missing_at=_stamp(ft.FREETRADE_PAGE_MISSING_RETRY_DAYS + 2))
        _listing("NL", "ZZEBDa", "resolved", ticker="ZZEBD.AS")
        _listing("BE", "ZZEBEb", "manual", ticker="ZZEBE.BR")
        _listing("SE", "ZZEBFs", "unresolved", reason="x")
        _listing("SE", "ZZEBGs", "unresolved", reason="x")
        with patch("accounts.freetrade_engine.load_config", return_value=self._cfg()):
            b = ft.enrichment_breakdown()
        assert b["eligible_count"] == 6
        assert b["pending_count"] == 4 + 2
        assert b["page_missing_count"] == 2
        assert (b["listing_pending_count"], b["listing_resolved_count"], b["listing_manual_count"], b["listing_unresolved_count"]) == (3, 1, 1, 2)
        assert b["page_missing_retry_days"] == ft.FREETRADE_PAGE_MISSING_RETRY_DAYS
        assert b["runs_to_clear"] == 3

    def test_pending_uk_funds_count_in_the_tiles_but_are_not_queued_for_a_page(self):
        _listing("GB", "GB00ZZEBFND1", "pending", isin="GB00ZZEBFND1")
        with patch("accounts.freetrade_engine.load_config", return_value=self._cfg()):
            b = ft.enrichment_breakdown()
        assert b["listing_pending_count"] == 1
        conn = get_connection()
        try:
            assert ft.due_listings(conn.cursor()) == []
        finally:
            conn.close()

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


class TestProviderOutcomes:
    def test_sitemap_with_and_without_instruments(self, provider_calls):
        with patch("accounts.freetrade_engine.fetch_body", return_value=_sitemap(("US", "ZZFTA"))):
            ft._fetch_sitemap()
        with patch("accounts.freetrade_engine.fetch_body", return_value="<urlset></urlset>"), pytest.raises(RuntimeError):
            ft._fetch_sitemap()
        assert [(c.source, c.status, c.dataset, c.format_changed) for c in provider_calls] == [("freetrade", "ok", "sitemap", False), ("freetrade", "failed", "sitemap", True)]
