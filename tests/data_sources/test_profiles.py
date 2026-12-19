"""Blank company profiles: which source fills them, how commodity products are labelled, that each ticker is asked once, and that every writer keeps the fill with its source."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from constants import DATA_SOURCE_PROFILE_RECHECK_DAYS, DATA_SOURCE_REDIRECT_RETRY_DAYS
from data_sources import finviz, lsedata, profiles, provenance
from data_sources.types import Dataset
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from quant.quant_signals import QuantEngine
from universe import profile_engine
from universe.universe_fundamentals_engine import _upsert_fundamentals

pytestmark = pytest.mark.restore_tables("asset_profiles", "source_profiles", "data_provenance", "stock_signals", "quant_signals", "profile_empty_strikes", "atr_stop_history", "score_history", "data_source_symbols")

NOW = datetime.now(timezone.utc)
UK, US = "ZZPRA.L", "ZZPRB"
TRUST = {"company_name": "Zed Trust plc", "sector": "Financial Services", "industry": "Asset Management - Income", "country": "GB", "description": "A trust.", "is_etf": "0"}
GOLD = {"company_name": "Zed Physical Gold ETC", "sector": "Financial Services", "industry": "Asset Management", "country": "IE", "description": "Tracks gold.", "is_etf": "1"}
INDEX_ETP = {**GOLD, "company_name": "Zed FTSE 100 3x Daily", "description": "Amplified exposure to the index."}


@pytest.fixture(autouse=True)
def sources(monkeypatch):
    """LSE Data and finviz answer from these dicts (a missing ticker: not known, None: the call failed); `asked` lists the calls."""
    s = SimpleNamespace(lse={}, pages={}, off=set(), asked=[])

    def lse_profile(ticker):
        s.asked.append(("lsedata", ticker))
        return s.lse.get(ticker, {})

    def quote_page(ticker):
        s.asked.append(("finviz", ticker))
        return s.pages.get(ticker, finviz.QuotePage(ticker=ticker, found=False, fetched_at=0.0))

    monkeypatch.setattr(lsedata.ADAPTER, "company_profile", lse_profile)
    monkeypatch.setattr(finviz, "quote_page", quote_page)
    monkeypatch.setattr(lsedata.ADAPTER, "unavailable", lambda: "disabled" if "lsedata" in s.off else None)
    monkeypatch.setattr(finviz.ADAPTER, "unavailable", lambda: "disabled" if "finviz" in s.off else None)
    monkeypatch.setattr(profile_engine, "get_portfolio_watchlist_tickers", lambda: [US])
    conn = get_connection()
    try:
        conn.execute("DELETE FROM asset_profiles")
        conn.execute("DELETE FROM source_profiles")
        conn.commit()
    finally:
        conn.close()
    return s


def page(ticker, **classification):
    found = {"company": "Zed Corp", "sector": "Technology", "industry": "Semiconductors", "country": "United States", **classification}
    return finviz.QuotePage(ticker=ticker, found=True, fetched_at=0.0, classification=found, description="Makes chips.")


def seed(ticker, name, quote_type="EQUITY", **fields):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO asset_profiles (ticker, company_name, quote_type, sector, industry, country, business_summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticker, name, quote_type, *(fields.get(f) for f in profiles.FIELDS)),
        )
        conn.commit()
    finally:
        conn.close()


def row(table, ticker):
    conn = get_connection()
    try:
        found = conn.execute("SELECT * FROM %s WHERE ticker = ?" % table, (ticker,)).fetchone()
        return dict(found) if found else None
    finally:
        conn.close()


def fields_of(ticker):
    found = row("asset_profiles", ticker)
    return tuple(found[f] for f in profiles.FIELDS)


class TestFillBlankProfiles:
    def test_a_trust_gets_all_four_fields_in_yahoo_names(self, sources):
        seed(UK, "ZED TRUST PLC ORD 1P")
        sources.lse[UK] = TRUST
        assert profile_engine.fill_blank_profiles() == 1
        assert fields_of(UK) == ("Financial Services", "Asset Management", "United Kingdom", "A trust.")
        assert provenance.non_yahoo(Dataset.PROFILE, UK) == dict.fromkeys(profiles.FIELDS, "lsedata")

    @pytest.mark.parametrize("profile,expected", [
        (GOLD, "Commodities"),
        ({**GOLD, "company_name": "Zed Coffee", "description": "An Exchange Traded Commodity."}, "Commodities"),
        (INDEX_ETP, None),
        ({**GOLD, "company_name": "Zed World", "description": "Physical replication of a low carbon index."}, None),
        ({**GOLD, "company_name": "Zed Gold Miners", "description": "Shares of mining companies."}, None),
    ])
    def test_an_exchange_traded_product_is_a_commodity_or_has_no_sector_never_a_financial_company(self, sources, profile, expected):
        seed(UK, "ZED PHYSICAL METALS PLC ZED")
        sources.lse[UK] = profile
        profile_engine.fill_blank_profiles()
        assert fields_of(UK) == (expected, None, "Ireland", profile["description"])

    def test_yahoos_own_fields_are_kept(self, sources):
        seed(UK, "Zed Trust", country="Guernsey")
        sources.lse[UK] = TRUST
        profile_engine.fill_blank_profiles()
        assert fields_of(UK)[2] == "Guernsey" and "country" not in provenance.non_yahoo(Dataset.PROFILE, UK)

    def test_finviz_answers_for_a_us_share_lse_data_does_not_know(self, sources):
        seed(US, "Zed Corporation")
        sources.pages[US] = page(US)
        profile_engine.fill_blank_profiles()
        assert fields_of(US) == ("Technology", "Semiconductors", "United States", "Makes chips.")
        assert set(provenance.non_yahoo(Dataset.PROFILE, US).values()) == {"finviz"}

    def test_finviz_is_never_asked_about_a_london_share_or_when_lse_data_knows(self, sources):
        seed(UK, "Zed")
        seed(US, "Zed Trust")
        sources.lse[US] = TRUST
        profile_engine.fill_blank_profiles()
        assert sources.asked == [("lsedata", US), ("lsedata", UK)]

    def test_a_profile_naming_another_company_is_not_used(self, sources):
        seed(UK, "Other Business")
        sources.lse[UK] = TRUST
        assert profile_engine.fill_blank_profiles() == 0
        assert fields_of(UK) == (None,) * 4

    def test_each_ticker_is_asked_once(self, sources):
        seed(UK, "Zed Trust")
        seed(US, "Unknown Inc")
        sources.lse[UK] = {**TRUST, "description": None}
        profile_engine.fill_blank_profiles()
        sources.asked.clear()
        profile_engine.fill_blank_profiles()
        assert sources.asked == []

    def test_an_unknown_ticker_is_asked_again_after_the_recheck_time(self):
        old = {"source": None, "fetched_at": store.utc_stamp(NOW - timedelta(days=DATA_SOURCE_PROFILE_RECHECK_DAYS))}
        assert profiles.due(UK, old, NOW)
        assert not profiles.due(UK, {**old, "fetched_at": store.utc_stamp(NOW)}, NOW)
        assert not profiles.due(UK, {**old, "source": "lsedata"}, NOW)
        assert not profiles.due("ZZPR.DE", None, NOW)

    def test_a_ticker_whose_finviz_page_redirected_is_skipped_until_the_retry_days_pass(self, sources):
        seed(US, "Zed Corp")
        sources.pages[US] = page(US)
        store.mark_symbol_redirected(US, "finviz", store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_REDIRECT_RETRY_DAYS - 1)))
        assert profile_engine.fill_blank_profiles() == 0 and sources.asked == []
        store.mark_symbol_redirected(US, "finviz", store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_REDIRECT_RETRY_DAYS, minutes=1)))
        assert profile_engine.fill_blank_profiles() == 1
        assert ("finviz", US) in sources.asked

    def test_the_redirect_stamp_holds_back_only_that_ticker(self, sources):
        seed(US, "Zed Corp")
        seed("ZZPRC", "Zed Other")
        store.mark_symbol_redirected(US, "finviz", store.utc_stamp(datetime.now(timezone.utc)))
        profile_engine.fill_blank_profiles()
        assert {t for _, t in sources.asked} == {"ZZPRC"}

    def test_a_failed_or_switched_off_source_leaves_the_ticker_due(self, sources):
        seed(UK, "Zed Trust")
        sources.lse[UK] = None
        profile_engine.fill_blank_profiles()
        assert stores.profile(UK) is None
        seed(US, "Zed Corp")
        sources.off.add("finviz")
        profile_engine.fill_blank_profiles()
        assert stores.profile(US) is None

    def test_a_profile_without_a_sector_waits_for_the_source_that_is_off(self, sources):
        seed(US, "Zed Trust")
        sources.lse[US] = {**TRUST, "sector": None}
        sources.off.add("finviz")
        profile_engine.fill_blank_profiles()
        assert stores.profile(US) is None
        sources.off.clear()
        profile_engine.fill_blank_profiles()
        assert stores.profile(US)["source"] == "lsedata" and fields_of(US)[2] == "United Kingdom"

    def test_nothing_is_asked_while_both_sources_are_off(self, sources):
        seed(UK, "Zed Trust")
        sources.off.update(("lsedata", "finviz"))
        assert profile_engine.fill_blank_profiles() == 0 and sources.asked == []

    def test_london_shares_take_no_place_in_the_batch_while_lse_data_is_off(self, sources, monkeypatch):
        monkeypatch.setattr(profile_engine, "get_portfolio_watchlist_tickers", lambda: ["AAZPR.L"])
        seed("AAZPR.L", "Zed Trust")
        seed(US, "Zed Corporation")
        sources.off.add("lsedata")
        sources.pages[US] = page(US)
        assert profile_engine.fill_blank_profiles(limit=1) == 1
        assert fields_of(US)[0] == "Technology"

    def test_portfolio_first_up_to_the_limit_and_funds_left_out(self, sources):
        seed(UK, "Zed Trust")
        seed(US, "Zed Corp")
        seed("ZZPRF.L", "Zed Fund", quote_type="ETF")
        profile_engine.fill_blank_profiles(limit=1)
        assert {t for _, t in sources.asked} == {US}
        profile_engine.fill_blank_profiles()
        assert {t for _, t in sources.asked} == {US, UK}

    def test_one_failing_ticker_does_not_stop_the_rest(self, sources, monkeypatch):
        seed(US, "Zed Corp")
        seed(UK, "Zed Trust")
        sources.lse[UK] = TRUST
        real = profiles.collect
        monkeypatch.setattr(profiles, "collect", lambda t, name: 1 / 0 if t == US else real(t, name))
        assert profile_engine.fill_blank_profiles() == 1


class TestWritersKeepTheFill:
    INFO = {"shortName": "ZED TRUST PLC", "symbol": UK, "quoteType": "EQUITY", "currency": "GBp"}

    @pytest.fixture(autouse=True)
    def stored(self):
        stores.save_profile(UK, "lsedata", store.utc_stamp(NOW), {"sector": "Financial Services", "industry": "Asset Management", "country": "United Kingdom", "business_summary": "A trust."})

    def _update(self, info):
        with patch.object(profile_engine.yahoo_engine, "get_ticker_info", return_value=info), patch.object(profile_engine, "load_blacklist", return_value=set()):
            assert profile_engine.update_single_profile(UK)

    def test_a_later_yahoo_profile_write_refills_the_blanks_without_a_call(self, sources):
        self._update(self.INFO)
        assert fields_of(UK) == ("Financial Services", "Asset Management", "United Kingdom", "A trust.") and sources.asked == []
        assert provenance.non_yahoo(Dataset.PROFILE, UK)["sector"] == "lsedata"

    def test_yahoos_value_wins_once_it_has_one(self):
        self._update(self.INFO)
        self._update({**self.INFO, "sector": "Utilities"})
        assert fields_of(UK)[0] == "Utilities" and "sector" not in provenance.non_yahoo(Dataset.PROFILE, UK)

    def _quant(self):
        engine = QuantEngine()
        try:
            with patch.object(engine, "load_parquet", return_value=None), patch.object(engine, "load_fundamentals", return_value=dict(self.INFO)):
                engine.analyze_ticker(UK)
        finally:
            engine.close()

    @pytest.mark.parametrize("writer", ["quant", "universe"])
    def test_both_stock_signals_writers_store_the_sector_and_country(self, writer):
        if writer == "quant":
            self._quant()
        else:
            _upsert_fundamentals(UK, self.INFO)
        stored = row("stock_signals", UK)
        assert (stored["sector"], stored["country"]) == ("Financial Services", "UK")
        sources = provenance.non_yahoo(Dataset.INFO, UK)
        assert (sources["sector"], sources["country"]) == ("lsedata", "lsedata")

    def test_a_fund_keeps_its_yahoo_category(self):
        values = profiles.fill_blank(UK, "ETF", {"sector": None, "country": None})
        assert all(f.value is None and f.source == "yahoo" for f in values.values())
