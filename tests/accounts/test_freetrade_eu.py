"""
tests/accounts/test_freetrade_eu.py  ── FREETRADE EU LISTINGS

Covers the strict resolution of an EU sitemap entry to a Yahoo ticker (resolve_listing), the venue helpers, the
operator's manual mapping and the review list. Yahoo is always patched on accounts.freetrade_eu.yahoo_engine.
"""

from unittest.mock import patch

import pytest

from accounts import freetrade_eu as eu
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("market_universe", "freetrade_eu_listings")

ISIN = "FR0000031023"


def _page(**over):
    d = {"isin": ISIN, "currency": "EUR", "venue_mic": "XPAR"}
    d.update(over)
    return d


def _listing(symbol="PAR", quote_type="EQUITY", exchange="PAR"):
    return {"symbol": symbol, "exchange": exchange, "quote_type": quote_type}


def _info(**over):
    d = {"regularMarketPrice": 12.5, "exchange": "PAR", "currency": "EUR"}
    d.update(over)
    return d


@pytest.fixture
def yahoo():
    with patch("accounts.freetrade_eu.yahoo_engine.isin_listings") as listings, \
         patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info") as info:
        listings.return_value = [_listing("ELEC.PA")]
        info.return_value = _info()
        yield listings, info


def _insert(country, symbol, status="pending", **cols):
    cols = {"status": status, **cols}
    conn = get_connection()
    try:
        names = ", ".join(["country", "symbol", *cols])
        marks = ", ".join("?" * (len(cols) + 2))
        conn.execute(f"INSERT OR REPLACE INTO freetrade_eu_listings ({names}) VALUES ({marks})", (country, symbol, *cols.values()))
        conn.commit()
    finally:
        conn.close()


def _listing_row(country, symbol):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM freetrade_eu_listings WHERE country = ? AND symbol = ?", (country, symbol)).fetchone()
    finally:
        conn.close()


def _universe(ticker):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM market_universe WHERE ticker = ?", (ticker,)).fetchone()
    finally:
        conn.close()


def _seed_universe(ticker, flagged=1):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO market_universe (ticker, is_freetrade, exchange) VALUES (?, ?, 'x')", (ticker, flagged))
        conn.commit()
    finally:
        conn.close()


class TestSitemapVenue:

    @pytest.mark.parametrize("symbol,mic", [
        ("ELECp", "XPAR"), ("PHIAa", "XAMS"), ("LOTBb", "XBRU"), ("EDPu", "XLIS"), ("SAPd", "XETR"),
        ("ENIm", "MTAA"), ("KESKBh", "XHEL"), ("ANDVv", "XWBO"),
    ])
    def test_trailing_letter_names_the_venue(self, symbol, mic):
        assert eu.sitemap_venue(symbol) == mic

    @pytest.mark.parametrize("symbol", ["WALLB", "", "ELECx", "ELEC1"])
    def test_no_lowercase_venue_letter_is_none(self, symbol):
        assert eu.sitemap_venue(symbol) is None


class TestVenueForTicker:

    @pytest.mark.parametrize("ticker,label", [
        ("ELEC.PA", "Euronext Paris"), ("kesko.he", "Nasdaq Helsinki"), ("WALL-B.ST", "Nasdaq Stockholm"),
        ("SAP.DE", "Xetra"), ("ENI.MI", "Borsa Italiana"), ("ANDR.VI", "Wiener Börse"),
    ])
    def test_suffix_gives_the_venue(self, ticker, label):
        assert eu.venue_for_ticker(ticker).label == label

    @pytest.mark.parametrize("ticker", ["AAPL", "SHEL.L", "SAP.F"])
    def test_uncovered_suffix_is_none(self, ticker):
        assert eu.venue_for_ticker(ticker) is None


class TestResolveListing:

    def test_exact_match_resolves(self, yahoo):
        listings, info = yahoo
        assert eu.resolve_listing("ELECp", _page()) == ("resolved", "ELEC.PA", None)
        listings.assert_called_once_with(ISIN)
        info.assert_called_once_with("ELEC.PA", raise_errors=True)

    def test_page_venue_wins_over_the_sitemap_letter(self, yahoo):
        yahoo[0].return_value = [_listing("LOTB.BR", exchange="BRU")]
        yahoo[1].return_value = _info(exchange="BRU")
        assert eu.resolve_listing("LOTBd", _page(venue_mic="XBRU"))[:2] == ("resolved", "LOTB.BR")

    def test_sitemap_letter_is_used_without_a_page_venue(self, yahoo):
        assert eu.resolve_listing("ELECp", _page(venue_mic=None))[:2] == ("resolved", "ELEC.PA")

    def test_no_venue_is_unresolved_without_asking_yahoo(self, yahoo):
        status, ticker, reason = eu.resolve_listing("WALLB", _page(venue_mic=None, currency=None))
        assert (status, ticker) == ("unresolved", None) and "no trading venue" in reason
        yahoo[0].assert_not_called()

    def test_uncovered_venue_is_unresolved(self, yahoo):
        status, ticker, reason = eu.resolve_listing("XYZp", _page(venue_mic="XMAD"))
        assert (status, ticker) == ("unresolved", None) and "XMAD" in reason
        yahoo[0].assert_not_called()

    def test_page_without_isin_is_unresolved(self, yahoo):
        status, _, reason = eu.resolve_listing("ELECp", _page(isin=None))
        assert status == "unresolved" and "no ISIN" in reason
        yahoo[0].assert_not_called()

    @pytest.mark.parametrize("currency", [None, "UNKNOWN", "EU"])
    def test_page_without_a_currency_code_is_unresolved(self, yahoo, currency):
        status, _, reason = eu.resolve_listing("ELECp", _page(currency=currency))
        assert status == "unresolved" and "no trading currency" in reason
        yahoo[0].assert_not_called()

    def test_yahoo_knowing_no_listing_is_unresolved(self, yahoo):
        yahoo[0].return_value = []
        status, ticker, reason = eu.resolve_listing("KESKBh", _page(isin="FI0009000202", venue_mic="XHEL", currency="EUR"))
        assert (status, ticker) == ("unresolved", None)
        assert "FI0009000202" in reason and "Nasdaq Helsinki" in reason
        yahoo[1].assert_not_called()

    def test_listing_only_on_another_venue_is_unresolved(self, yahoo):
        yahoo[0].return_value = [_listing("LOTB.BR", exchange="BRU")]
        status, ticker, reason = eu.resolve_listing("LOTBb", _page(isin="BE0003604155", venue_mic="XETR"))
        assert (status, ticker) == ("unresolved", None) and "Xetra" in reason
        yahoo[1].assert_not_called()

    def test_listing_with_the_right_suffix_but_another_exchange_code_is_unresolved(self, yahoo):
        yahoo[0].return_value = [_listing("ELEC.PA", exchange="NMS")]
        assert eu.resolve_listing("ELECp", _page())[0] == "unresolved"

    def test_two_listings_on_the_venue_are_unresolved_and_named(self, yahoo):
        yahoo[0].return_value = [_listing("ELEC.PA"), _listing("ELEC2.PA")]
        status, ticker, reason = eu.resolve_listing("ELECp", _page())
        assert (status, ticker) == ("unresolved", None)
        assert "2" in reason and "ELEC.PA" in reason and "ELEC2.PA" in reason
        yahoo[1].assert_not_called()

    def test_other_venues_listings_do_not_count_toward_ambiguity(self, yahoo):
        yahoo[0].return_value = [_listing("ELEC.PA"), _listing("ELEC.MI", exchange="MIL"), _listing("ELEC.F", exchange="FRA")]
        assert eu.resolve_listing("ELECp", _page())[:2] == ("resolved", "ELEC.PA")

    @pytest.mark.parametrize("info", [None, {}, _info(regularMarketPrice=None)])
    def test_yahoo_info_without_a_price_is_unresolved(self, yahoo, info):
        yahoo[1].return_value = info
        status, ticker, reason = eu.resolve_listing("ELECp", _page())
        assert (status, ticker) == ("unresolved", None) and "no quote" in reason

    def test_yahoo_info_on_another_exchange_is_unresolved(self, yahoo):
        yahoo[1].return_value = _info(exchange="FRA")
        status, _, reason = eu.resolve_listing("ELECp", _page())
        assert status == "unresolved" and "FRA" in reason

    def test_yahoo_info_in_another_currency_is_unresolved(self, yahoo):
        yahoo[1].return_value = _info(currency="USD")
        status, _, reason = eu.resolve_listing("ELECp", _page())
        assert status == "unresolved" and "USD" in reason and "EUR" in reason

    def test_currency_comparison_ignores_case(self, yahoo):
        yahoo[1].return_value = _info(currency="eur")
        assert eu.resolve_listing("ELECp", _page())[0] == "resolved"

    @pytest.mark.parametrize("target", ["isin_listings", "get_ticker_info"])
    def test_a_yahoo_exception_propagates_so_the_entry_stays_pending(self, yahoo, target):
        index = 0 if target == "isin_listings" else 1
        yahoo[index].side_effect = RuntimeError("HTTP 429")
        with pytest.raises(RuntimeError, match="429"):
            eu.resolve_listing("ELECp", _page())


class TestSetManualMapping:

    @pytest.fixture(autouse=True)
    def _yahoo(self):
        with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info") as info:
            info.return_value = _info(exchange="HEL")
            self.info = info
            yield

    def test_unknown_entry_raises_lookup_error(self):
        with pytest.raises(LookupError):
            eu.set_manual_mapping("FI", "NOPEh", "KESKOB.HE")
        self.info.assert_not_called()

    @pytest.mark.parametrize("ticker", ["KESKOB.L", "KESKOB", "AAPL", "bad ticker.HE"])
    def test_ticker_off_the_covered_venues_is_refused_before_asking_yahoo(self, ticker):
        _insert("FI", "KESKBh")
        with pytest.raises(eu.MappingError, match="bad_ticker"):
            eu.set_manual_mapping("FI", "KESKBh", ticker)
        self.info.assert_not_called()
        assert _listing_row("FI", "KESKBh")["status"] == "pending"

    def test_a_failed_yahoo_call_raises_yahoo_check_failed_and_changes_nothing(self):
        _insert("FI", "KESKBh")
        self.info.side_effect = RuntimeError("timeout")
        with pytest.raises(eu.YahooCheckFailed):
            eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _listing_row("FI", "KESKBh")["status"] == "pending"
        assert _universe("KESKOB.HE") is None

    @pytest.mark.parametrize("info", [None, _info(regularMarketPrice=None)])
    def test_ticker_without_a_yahoo_quote_is_refused(self, info):
        _insert("FI", "KESKBh")
        self.info.return_value = info
        with pytest.raises(eu.MappingError, match="no_quote"):
            eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _listing_row("FI", "KESKBh")["status"] == "pending"
        assert _universe("KESKOB.HE") is None

    def test_currency_other_than_the_pages_is_refused(self):
        _insert("FI", "KESKBh", currency="EUR")
        self.info.return_value = _info(exchange="HEL", currency="SEK")
        with pytest.raises(eu.MappingError, match="currency_mismatch"):
            eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _listing_row("FI", "KESKBh")["status"] == "pending"

    def test_an_unknown_page_currency_accepts_any_yahoo_currency(self):
        _insert("SE", "WALLB", "unresolved", reason="no venue", currency=None)
        self.info.return_value = _info(exchange="STO", currency="SEK")
        result = eu.set_manual_mapping("SE", "WALLB", "WALL-B.ST")
        assert result == {"country": "SE", "symbol": "WALLB", "mapping_status": "manual", "ticker": "WALL-B.ST"}

    def test_a_valid_mapping_is_stored_normalised_and_flagged_with_the_venue_label(self):
        _insert("FI", "KESKBh", "unresolved", reason="Yahoo lists none.", currency="EUR")
        result = eu.set_manual_mapping("FI", "KESKBh", " keskob.he ")
        assert result == {"country": "FI", "symbol": "KESKBh", "mapping_status": "manual", "ticker": "KESKOB.HE"}
        self.info.assert_called_once_with("KESKOB.HE", raise_errors=True)
        row = _listing_row("FI", "KESKBh")
        assert (row["status"], row["ticker"], row["reason"]) == ("manual", "KESKOB.HE", None) and row["checked_at"]
        uni = _universe("KESKOB.HE")
        assert (uni["is_freetrade"], uni["exchange"], uni["quote_type"]) == (1, "Nasdaq Helsinki", "EQUITY")

    def test_an_existing_quote_type_is_kept_and_the_ticker_is_reflagged(self):
        _insert("FI", "KESKBh")
        conn = get_connection()
        try:
            conn.execute("INSERT INTO market_universe (ticker, is_freetrade, quote_type) VALUES ('KESKOB.HE', 0, 'ETF')")
            conn.commit()
        finally:
            conn.close()
        eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        uni = _universe("KESKOB.HE")
        assert (uni["is_freetrade"], uni["quote_type"]) == (1, "ETF")

    def test_remapping_unflags_the_previous_ticker_when_nothing_else_uses_it(self):
        _insert("FI", "KESKBh", "manual", ticker="OLD.HE")
        _seed_universe("OLD.HE")
        eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _universe("OLD.HE")["is_freetrade"] == 0
        assert _universe("KESKOB.HE")["is_freetrade"] == 1

    def test_remapping_keeps_the_previous_flag_when_another_entry_maps_to_it(self):
        _insert("FI", "KESKBh", "manual", ticker="OLD.HE")
        _insert("FI", "KESKAh", "resolved", ticker="OLD.HE")
        _seed_universe("OLD.HE")
        eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _universe("OLD.HE")["is_freetrade"] == 1

    def test_mapping_again_to_the_same_ticker_keeps_it_flagged(self):
        _insert("FI", "KESKBh", "manual", ticker="KESKOB.HE")
        _seed_universe("KESKOB.HE")
        eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _universe("KESKOB.HE")["is_freetrade"] == 1

    def test_an_unresolved_entrys_stale_ticker_is_not_treated_as_flagged(self):
        _insert("FI", "KESKBh", "unresolved", ticker="STALE.HE")
        _seed_universe("STALE.HE")
        eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _universe("STALE.HE")["is_freetrade"] == 1

    def test_clearing_returns_the_entry_to_pending_and_unflags_the_ticker(self):
        _insert("FI", "KESKBh", "manual", ticker="KESKOB.HE", reason=None, checked_at="2026-01-01 00:00:00",
                page_missing_at="2026-01-02 00:00:00")
        _seed_universe("KESKOB.HE")
        result = eu.set_manual_mapping("FI", "KESKBh", None)
        assert result == {"country": "FI", "symbol": "KESKBh", "mapping_status": "pending", "ticker": None}
        row = _listing_row("FI", "KESKBh")
        assert (row["status"], row["ticker"], row["checked_at"], row["page_missing_at"]) == ("pending", None, None, None)
        assert _universe("KESKOB.HE")["is_freetrade"] == 0
        self.info.assert_not_called()

    def test_clearing_keeps_the_flag_when_another_entry_still_maps_to_the_ticker(self):
        _insert("FI", "KESKBh", "manual", ticker="KESKOB.HE")
        _insert("FI", "KESKAh", "resolved", ticker="KESKOB.HE")
        _seed_universe("KESKOB.HE")
        eu.set_manual_mapping("FI", "KESKBh", None)
        assert _universe("KESKOB.HE")["is_freetrade"] == 1

    def test_clearing_a_pending_entry_changes_nothing_else(self):
        _insert("FI", "KESKBh")
        assert eu.set_manual_mapping("FI", "KESKBh", None)["mapping_status"] == "pending"

    def test_a_yahoo_exception_propagates_and_changes_nothing(self):
        _insert("FI", "KESKBh")
        self.info.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError):
            eu.set_manual_mapping("FI", "KESKBh", "KESKOB.HE")
        assert _listing_row("FI", "KESKBh")["status"] == "pending"


class TestEuListingsForReview:

    def test_lists_unresolved_and_manual_entries_with_venue_labels_and_counts(self):
        _insert("DE", "LOTBb", "unresolved", isin="BE0003604155", venue_mic="XETR", currency="EUR",
                company_name="Lotus", reason="Yahoo lists none.", checked_at="2026-01-01 00:00:00")
        _insert("FI", "KESKBh", "manual", ticker="KESKOB.HE", venue_mic="XHEL", currency="EUR")
        _insert("SE", "WALLB", "unresolved", venue_mic=None, reason="No venue.")
        _insert("FR", "ELECp", "resolved", ticker="ELEC.PA")
        _insert("FR", "NEWp")
        _insert("IT", "ODDm", "unresolved", venue_mic="XMAD", reason="x")
        out = eu.eu_listings_for_review()
        by_key = {(l["country"], l["symbol"]): l for l in out["listings"]}
        assert set(by_key) == {("DE", "LOTBb"), ("FI", "KESKBh"), ("SE", "WALLB"), ("IT", "ODDm")}
        assert by_key[("DE", "LOTBb")]["venue"] == "Xetra" and by_key[("DE", "LOTBb")]["reason"] == "Yahoo lists none."
        assert by_key[("DE", "LOTBb")]["company_name"] == "Lotus" and by_key[("DE", "LOTBb")]["isin"] == "BE0003604155"
        assert by_key[("FI", "KESKBh")]["ticker"] == "KESKOB.HE"
        assert by_key[("SE", "WALLB")]["venue"] is None
        assert by_key[("IT", "ODDm")]["venue"] == "XMAD"
        assert out["counts"]["pending"] == 1 and out["counts"]["resolved"] == 1
        assert out["counts"]["manual"] == 1 and out["counts"]["unresolved"] == 3

    def test_unresolved_entries_come_before_manual_ones(self):
        _insert("FI", "KESKBh", "manual", ticker="KESKOB.HE")
        _insert("DE", "LOTBb", "unresolved")
        statuses = [l["status"] for l in eu.eu_listings_for_review()["listings"]]
        assert statuses == ["unresolved", "manual"]

    def test_empty_table(self):
        out = eu.eu_listings_for_review()
        assert out["listings"] == []
        assert out["counts"] == {"pending": 0, "resolved": 0, "unresolved": 0, "manual": 0, "page_missing": 0}


FUND_ISIN = "GB00ZZEUFND1"
FUND_INFO = {"regularMarketPrice": 101.5, "exchange": "LSE", "currency": "GBp"}


def _lse(symbol="0PZZEU1.L", exchange="LSE", quote_type=None):
    return {"symbol": symbol, "exchange": exchange, "quote_type": quote_type}


class TestResolveFund:

    @pytest.fixture(autouse=True)
    def _yahoo(self):
        with patch("accounts.freetrade_eu.yahoo_engine.isin_listings") as listings, \
             patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info") as info:
            listings.return_value = [_lse()]
            info.return_value = dict(FUND_INFO)
            self.listings, self.info = listings, info
            yield

    @pytest.mark.parametrize("currency", ["GBP", "GBp", "GBX"])
    def test_one_lse_listing_with_a_sterling_quote_resolves_whatever_its_quote_type(self, currency):
        self.info.return_value = dict(FUND_INFO, currency=currency)
        assert eu.resolve_fund(FUND_ISIN) == ("resolved", "0PZZEU1.L", None)
        self.info.assert_called_once_with("0PZZEU1.L", raise_errors=True)

    def test_other_exchanges_and_symbols_are_ignored_and_a_repeated_symbol_counts_once(self):
        self.listings.return_value = [_lse("0PZZEU1.L"), _lse("0PZZEU1.L"), _lse("ZZEU.DE", "GER"), _lse("ZZEU", "LSE")]
        assert eu.resolve_fund(FUND_ISIN)[:2] == ("resolved", "0PZZEU1.L")

    def test_no_lse_listing_is_unresolved_without_asking_for_a_quote(self):
        self.listings.return_value = [_lse("ZZEU.DE", "GER")]
        status, ticker, reason = eu.resolve_fund(FUND_ISIN)
        assert (status, ticker) == ("unresolved", None) and FUND_ISIN in reason and "London Stock Exchange" in reason
        self.info.assert_not_called()

    def test_two_lse_listings_are_unresolved_and_named(self):
        self.listings.return_value = [_lse("0PZZEU1.L"), _lse("0PZZEU2.L")]
        status, ticker, reason = eu.resolve_fund(FUND_ISIN)
        assert (status, ticker) == ("unresolved", None) and "0PZZEU1.L" in reason and "0PZZEU2.L" in reason
        self.info.assert_not_called()

    @pytest.mark.parametrize("info,text", [
        (None, "no quote"),
        (dict(FUND_INFO, regularMarketPrice=None), "no quote"),
        (dict(FUND_INFO, exchange="IOB"), "IOB"),
        (dict(FUND_INFO, currency="EUR"), "not sterling"),
        (dict(FUND_INFO, currency=None), "not sterling"),
    ])
    def test_a_quote_that_does_not_fit_is_unresolved(self, info, text):
        self.info.return_value = info
        status, ticker, reason = eu.resolve_fund(FUND_ISIN)
        assert (status, ticker) == ("unresolved", None) and text in reason

    @pytest.mark.parametrize("target", ["listings", "info"])
    def test_a_failed_yahoo_call_raises(self, target):
        getattr(self, target).side_effect = RuntimeError("HTTP 429")
        with pytest.raises(RuntimeError):
            eu.resolve_fund(FUND_ISIN)


class TestFundMapping:

    @pytest.fixture(autouse=True)
    def _yahoo(self):
        with patch("accounts.freetrade_eu.yahoo_engine.get_ticker_info") as info:
            info.return_value = dict(FUND_INFO)
            self.info = info
            yield

    def test_a_l_ticker_is_accepted_for_a_fund_and_flagged_as_a_mutual_fund(self):
        _insert("GB", FUND_ISIN, "unresolved", reason="x", isin=FUND_ISIN)
        result = eu.set_manual_mapping("GB", FUND_ISIN, " 0pzzeu1.l ")
        assert result == {"country": "GB", "symbol": FUND_ISIN, "mapping_status": "manual", "ticker": "0PZZEU1.L"}
        assert _listing_row("GB", FUND_ISIN)["status"] == "manual"
        uni = _universe("0PZZEU1.L")
        assert (uni["is_freetrade"], uni["quote_type"], uni["exchange"]) == (1, "MUTUALFUND", "UK Mutual Fund")

    def test_the_same_l_ticker_is_refused_for_an_eu_entry(self):
        _insert("FI", "KESKBh")
        with pytest.raises(eu.MappingError, match="bad_ticker"):
            eu.set_manual_mapping("FI", "KESKBh", "0PZZEU1.L")
        self.info.assert_not_called()

    @pytest.mark.parametrize("ticker", ["ZZEU.HE", "ZZEU", "AAPL"])
    def test_a_fund_needs_a_l_ticker(self, ticker):
        _insert("GB", FUND_ISIN, isin=FUND_ISIN)
        with pytest.raises(eu.MappingError, match="bad_fund_ticker"):
            eu.set_manual_mapping("GB", FUND_ISIN, ticker)
        self.info.assert_not_called()

    def test_a_non_sterling_fund_quote_is_refused(self):
        _insert("GB", FUND_ISIN, isin=FUND_ISIN)
        self.info.return_value = dict(FUND_INFO, currency="USD")
        with pytest.raises(eu.MappingError, match="fund_currency_mismatch"):
            eu.set_manual_mapping("GB", FUND_ISIN, "0PZZEU1.L")
        assert _listing_row("GB", FUND_ISIN)["status"] == "pending"

    def test_remapping_a_pending_fund_unflags_its_legacy_ticker_and_clearing_returns_it_to_pending(self):
        _insert("GB", FUND_ISIN, ticker="0PZZEUOLD.L", isin=FUND_ISIN)
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO market_universe (ticker, is_freetrade) VALUES ('0PZZEUOLD.L', 1)")
            conn.commit()
        finally:
            conn.close()
        eu.set_manual_mapping("GB", FUND_ISIN, "0PZZEU1.L")
        assert _universe("0PZZEUOLD.L")["is_freetrade"] == 0
        assert eu.set_manual_mapping("GB", FUND_ISIN, None)["mapping_status"] == "pending"
        row = _listing_row("GB", FUND_ISIN)
        assert (row["status"], row["ticker"]) == ("pending", None)
        assert _universe("0PZZEU1.L")["is_freetrade"] == 0


class TestFundListings:

    def test_fund_rows_are_in_the_review_list_with_the_fund_label_and_never_due_for_a_page(self):
        _insert("GB", FUND_ISIN, "unresolved", reason="Yahoo lists none.", isin=FUND_ISIN)
        _insert("GB", "GB00ZZEUFND2", "pending", isin="GB00ZZEUFND2")
        out = eu.eu_listings_for_review()
        row = next(l for l in out["listings"] if l["symbol"] == FUND_ISIN)
        assert (row["venue"], row["status"]) == ("UK Mutual Fund", "unresolved")
        conn = get_connection()
        try:
            assert ("GB", "GB00ZZEUFND2") not in eu.due_listings(conn.cursor())
            assert eu.pending_funds(conn.cursor(), 10).count("GB00ZZEUFND2") == 1
        finally:
            conn.close()

    def test_only_a_gb_fund_with_a_stored_ticker_is_flagged_while_pending(self):
        _insert("GB", FUND_ISIN, "pending", ticker="0PZZEUOLD.L", isin=FUND_ISIN)
        _insert("FI", "KESKBh", "pending", ticker="KESKOB.HE")
        conn = get_connection()
        try:
            flagged = {t for _, _, t in eu.flagged_listings(conn.cursor())}
        finally:
            conn.close()
        assert "0PZZEUOLD.L" in flagged and "KESKOB.HE" not in flagged
