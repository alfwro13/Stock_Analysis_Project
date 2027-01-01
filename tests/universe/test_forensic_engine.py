"""Forensic engine: annual statements file freshness and the stock_signals score write."""
import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from db.database import get_connection
from helpers.fundamentals_helpers import FORENSIC_MODELS, INDUSTRY_UNKNOWN
from universe import forensic_engine as eng

pytestmark = [pytest.mark.restore_tables("stock_signals", "asset_profiles", "data_provenance", "alert_state"), pytest.mark.usefixtures("offline_yahoo")]

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def forensic_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "FORENSIC_DIR", tmp_path)
    return tmp_path


def _write_statements(directory, ticker, age_days=0):
    path = directory / f"{ticker}.json"
    path.write_text(json.dumps({"balance_sheet": {"2025-12-31": {"Total Assets": 10.0}}, "financials": {}, "cashflow": {}}))
    mtime = NOW.timestamp() - age_days * 86400
    os.utime(path, (mtime, mtime))


def _signals(ticker):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, company_name, forensic_flags, forensic_unsuited FROM stock_signals WHERE ticker=?",
            (ticker,),
        ).fetchone()
    finally:
        conn.close()


def _score(ticker, ts="2026-12-04 12:00:00", info=None, altman=3.2):
    with patch("universe.universe_fundamentals_engine._fetch_info", return_value={"sector": "Technology", "industry": "Semiconductors"} if info is None else info), \
         patch.object(eng, "calculate_piotroski_f_score", return_value=(7, 9)), \
         patch.object(eng, "calculate_altman_z_score", return_value=altman), \
         patch.object(eng, "calculate_beneish_m_score", return_value=-2.5):
        return eng.score_ticker(ticker, ts)


class TestScoreTicker:
    def test_returns_none_without_a_statements_file(self, forensic_dir):
        assert _score("ZZFORNOFILE") is None
        assert _signals("ZZFORNOFILE") is None

    def test_writes_the_three_scores_for_a_new_ticker(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFORNEW")
        result = _score("ZZFORNEW")
        assert result == {
            "ticker": "ZZFORNEW", "company_name": "ZZFORNEW", "piotroski": 7, "piotroski_checks": 9, "altman": 3.2, "beneish": -2.5,
            "flags": (), "unsuited": (), "period_end": "2025-12-31", "source_label": "Yahoo Finance",
        }
        row = _signals("ZZFORNEW")
        assert (row["piotroski_f_score"], row["altman_z_score"], row["beneish_m_score"]) == (7, 3.2, -2.5)
        assert row["forensic_last_updated"] == "2026-12-04 12:00:00"

    def test_a_distress_score_of_a_company_without_an_industry_is_stored_unjudged(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFORUNK")
        assert _score("ZZFORUNK", info={"sector": "Financial Services"}, altman=0.2)["flags"] == ()
        row = _signals("ZZFORUNK")
        assert (row["altman_z_score"], row["forensic_flags"], row["forensic_unsuited"]) == (0.2, "", "piotroski,altman,beneish,industry_unknown")

    def test_updates_an_existing_row_and_returns_its_company_name(self, forensic_dir):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, company_name, piotroski_f_score) VALUES ('ZZFOREX', 'Example Corp', 1)")
            conn.commit()
        finally:
            conn.close()
        _write_statements(forensic_dir, "ZZFOREX")
        assert _score("ZZFOREX")["company_name"] == "Example Corp"
        assert _signals("ZZFOREX")["piotroski_f_score"] == 7


class TestStatementsAreFresh:
    def test_recent_file_is_fresh(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFORFRESH", age_days=2)
        assert eng.statements_are_fresh("ZZFORFRESH", NOW) is True

    def test_old_or_missing_file_is_not_fresh(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFOROLD", age_days=eng.FORENSIC_STATEMENTS_FRESH_DAYS + 1)
        assert eng.statements_are_fresh("ZZFOROLD", NOW) is False
        assert eng.statements_are_fresh("ZZFORMISSING", NOW) is False


class TestFetchStatements:
    def _frame(self):
        return pd.DataFrame({pd.Timestamp("2025-12-31"): {"Total Assets": 10.0}})

    def test_writes_the_statements_file(self, forensic_dir):
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(self._frame(), None, None)):
            assert eng.fetch_statements("ZZFORFETCH", NOW) is True
        data = json.loads((forensic_dir / "ZZFORFETCH.json").read_text())
        assert data["ticker"] == "ZZFORFETCH" and data["fetched_utc"] == "2026-12-04 12:00:00"
        assert data["financials"] == {} and data["balance_sheet"]

    def test_missing_balance_sheet_keeps_the_stored_file(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFORKEEP")
        before = (forensic_dir / "ZZFORKEEP.json").read_text()
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(None, None, None)):
            assert eng.fetch_statements("ZZFORKEEP", NOW) is False
        assert (forensic_dir / "ZZFORKEEP.json").read_text() == before

    def test_a_statement_missing_from_the_answer_never_replaces_a_stored_one(self, forensic_dir):
        full, path = (self._frame(),) * 3, forensic_dir / "ZZFORPART.json"
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=full):
            assert eng.fetch_statements("ZZFORPART", NOW) is True
        before = path.read_text()
        for partial in ((self._frame(), None, self._frame()), (self._frame(), self._frame(), None)):
            with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=partial):
                assert eng.fetch_statements("ZZFORPART", NOW) is False
            assert path.read_text() == before

    def test_a_statement_lost_to_a_rate_limit_is_not_stored(self, forensic_dir):
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(self._frame(), self._frame(), None)), \
             patch.object(eng, "yahoo_rate_limit_trips", side_effect=[0, 1]):
            assert eng.fetch_statements("ZZFORLIMIT", NOW) is False
        assert not (forensic_dir / "ZZFORLIMIT.json").exists()

    def test_a_statement_refused_by_an_open_cooldown_is_not_stored(self, forensic_dir):
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(self._frame(), self._frame(), None)), \
             patch.object(eng, "yahoo_rate_limited", return_value=True):
            assert eng.fetch_statements("ZZFORCOOL", NOW) is False
        assert not (forensic_dir / "ZZFORCOOL.json").exists()

    def test_a_stored_file_without_that_statement_is_still_refreshed(self, forensic_dir):
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(self._frame(), self._frame(), None)):
            assert eng.fetch_statements("ZZFORNOCF", NOW) is True
            assert eng.fetch_statements("ZZFORNOCF", NOW) is True

    def test_a_failed_write_keeps_the_stored_file(self, forensic_dir):
        _write_statements(forensic_dir, "ZZFORATOMIC")
        before = (forensic_dir / "ZZFORATOMIC.json").read_text()
        with patch.object(eng.yahoo_engine, "get_annual_financials", return_value=(self._frame(), self._frame(), self._frame())), \
             patch("pathlib.Path.replace", side_effect=OSError("disk full")), \
             pytest.raises(OSError):
            eng.fetch_statements("ZZFORATOMIC", NOW)
        assert (forensic_dir / "ZZFORATOMIC.json").read_text() == before
        assert [p.name for p in forensic_dir.iterdir()] == ["ZZFORATOMIC.json"]


class TestNonEquityTickers:
    def test_lists_non_equity_profiles_only(self):
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, quote_type) VALUES ('ZZFORETF', 'ETF')")
            conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, quote_type) VALUES ('ZZFOREQ', 'EQUITY')")
            conn.commit()
        finally:
            conn.close()
        found = eng.non_equity_tickers()
        assert "ZZFORETF" in found and "ZZFOREQ" not in found


class TestLseDataFallback:
    """LSE Data's statements are scored only where Yahoo has none, never for financial companies, and without Beneish for UK companies."""

    @pytest.fixture
    def lse_statements(self, forensic_dir, monkeypatch):
        data = {"fetched_utc": "2026-12-04 11:00:00", "balance_sheet": {"2025-12-31": {"Total Assets": 10.0}}, "financials": {}, "cashflow": {}}
        monkeypatch.setattr(eng.statements, "load", lambda ticker: data)

    def _sector(self, ticker, sector):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, sector) VALUES (?, ?)", (ticker, sector))
            conn.commit()
        finally:
            conn.close()

    def _source(self, ticker):
        return eng.provenance.non_yahoo(eng.Dataset.STATEMENTS, ticker)

    def test_a_us_company_without_yahoo_statements_is_scored_and_marked(self, lse_statements):
        self._sector("ZZFORLSE", "Energy")
        result = _score("ZZFORLSE")
        assert result["beneish"] == -2.5 and result["source_label"] == "LSE Data (London Strategic Edge)"
        assert self._source("ZZFORLSE") == {"forensic_scores": "lsedata"}

    def test_a_uk_company_gets_no_beneish_score(self, lse_statements):
        self._sector("ZZFORLSE.L", "Industrials")
        result = _score("ZZFORLSE.L")
        assert (result["piotroski"], result["altman"], result["beneish"]) == (7, 3.2, None)
        assert _signals("ZZFORLSE.L")["beneish_m_score"] is None

    @pytest.mark.parametrize("sector", ["Financial Services", None])
    def test_financial_and_unknown_sectors_stay_unscored(self, lse_statements, sector):
        self._sector("ZZFORBANK", sector)
        assert _score("ZZFORBANK") is None and _signals("ZZFORBANK")["piotroski_f_score"] is None

    def test_yahoo_statements_win_and_clear_the_mark(self, lse_statements, forensic_dir):
        self._sector("ZZFORBACK", "Energy")
        _score("ZZFORBACK")
        _write_statements(forensic_dir, "ZZFORBACK")
        assert _score("ZZFORBACK")["source_label"] == "Yahoo Finance" and self._source("ZZFORBACK") == {}


class TestLoadYahooStatements:
    """Yahoo omits Total Revenue from annual income statements: it is rebuilt from the file, else taken from LSE Data for a non-financial company reporting in the same currency."""

    def _file(self, directory, ticker, financials):
        (directory / f"{ticker}.json").write_text(json.dumps({"balance_sheet": {}, "financials": financials, "cashflow": {}}))

    def _sector(self, ticker, sector):
        conn = get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, sector) VALUES (?, ?)", (ticker, sector))
            conn.commit()
        finally:
            conn.close()

    def _backup(self, monkeypatch, currency="USD", dump_currency="USD"):
        lse = {"currency": currency, "financials": {"2025-12-28": {"Total Revenue": 500.0}}}
        monkeypatch.setattr(eng.statements, "load", lambda ticker: lse)
        monkeypatch.setattr(eng, "load_fundamentals_dump", lambda ticker: {"financialCurrency": dump_currency})

    def test_no_file_gives_none(self, forensic_dir):
        assert eng.load_yahoo_statements("ZZFORNOYF") is None

    def test_rebuilds_revenue_from_the_file(self, forensic_dir):
        self._file(forensic_dir, "ZZFORREB", {"2025-12-31": {"Gross Profit": 40.0, "Cost Of Revenue": 60.0}})
        assert eng.load_yahoo_statements("ZZFORREB")["financials"]["2025-12-31"]["Total Revenue"] == 100.0

    def test_rebuilt_revenue_reaches_the_scores(self, forensic_dir):
        def period(year, revenue):
            return {"Gross Profit": revenue * 0.4, "Cost Of Revenue": revenue * 0.6, "Operating Income": 20.0, "Net Income": 10.0}

        def bs(assets):
            return {"Total Assets": assets, "Current Assets": 50.0, "Current Liabilities": 30.0, "Retained Earnings": 40.0,
                    "Stockholders Equity": 60.0, "Total Liabilities Net Minority Interest": 40.0, "Accounts Receivable": 10.0}

        (forensic_dir / "ZZFORSCORE.json").write_text(json.dumps({
            "balance_sheet": {"2025-12-31": bs(100.0), "2024-12-31": bs(90.0)},
            "financials": {"2025-12-31": period(2025, 200.0), "2024-12-31": period(2024, 180.0)},
            "cashflow": {"2025-12-31": {"Operating Cash Flow": 25.0}, "2024-12-31": {"Operating Cash Flow": 22.0}},
        }))
        with patch("universe.universe_fundamentals_engine._fetch_info", return_value={"marketCap": 500.0}):
            result = eng.score_ticker("ZZFORSCORE", "2026-12-04 12:00:00")
        assert result["altman"] is not None and result["beneish"] is not None

    def test_lse_data_revenue_fills_a_year_with_no_rebuild(self, forensic_dir, monkeypatch):
        self._file(forensic_dir, "ZZFORLB", {"2025-12-31": {"Net Income": 1.0}})
        self._sector("ZZFORLB", "Energy")
        self._backup(monkeypatch)
        assert eng.load_yahoo_statements("ZZFORLB")["financials"]["2025-12-31"]["Total Revenue"] == 500.0

    def test_financial_services_get_no_backup(self, forensic_dir, monkeypatch):
        self._file(forensic_dir, "ZZFORLBK", {"2025-12-31": {"Net Income": 1.0}})
        self._sector("ZZFORLBK", "Financial Services")
        self._backup(monkeypatch)
        assert "Total Revenue" not in eng.load_yahoo_statements("ZZFORLBK")["financials"]["2025-12-31"]

    def test_unknown_sector_gets_no_backup(self, forensic_dir, monkeypatch):
        self._file(forensic_dir, "ZZFORLBU", {"2025-12-31": {"Net Income": 1.0}})
        self._backup(monkeypatch)
        assert "Total Revenue" not in eng.load_yahoo_statements("ZZFORLBU")["financials"]["2025-12-31"]

    def test_currency_mismatch_gets_no_backup(self, forensic_dir, monkeypatch):
        self._file(forensic_dir, "ZZFORLBC", {"2025-12-31": {"Net Income": 1.0}})
        self._sector("ZZFORLBC", "Energy")
        self._backup(monkeypatch, currency="EUR", dump_currency="USD")
        assert "Total Revenue" not in eng.load_yahoo_statements("ZZFORLBC")["financials"]["2025-12-31"]

    def test_backup_is_not_read_when_every_year_rebuilds(self, forensic_dir, monkeypatch):
        self._file(forensic_dir, "ZZFORLBN", {"2025-12-31": {"Operating Revenue": 7.0}})
        monkeypatch.setattr(eng, "_revenue_backup", lambda ticker: pytest.fail("backup read"))
        assert eng.load_yahoo_statements("ZZFORLBN")["financials"]["2025-12-31"]["Total Revenue"] == 7.0


class TestMismatchedStatements:
    def _write(self, directory, ticker, income_year, age_days):
        path = directory / f"{ticker}.json"
        path.write_text(json.dumps({
            "balance_sheet": {"2025-10-31": {"Total Assets": 10.0}}, "financials": {f"{income_year}-10-31": {"Net Income": 1.0}}, "cashflow": {"2025-10-31": {}},
        }))
        mtime = NOW.timestamp() - age_days * 86400
        os.utime(path, (mtime, mtime))

    def test_a_mismatched_file_is_due_after_a_week(self, forensic_dir):
        self._write(forensic_dir, "ZZFORMIS", 2026, 8)
        self._write(forensic_dir, "ZZFORSAME", 2025, 8)
        self._write(forensic_dir, "ZZFORMISNEW", 2026, 2)
        assert not eng.statements_are_fresh("ZZFORMIS", NOW)
        assert eng.statements_are_fresh("ZZFORSAME", NOW)
        assert eng.statements_are_fresh("ZZFORMISNEW", NOW)

    def test_an_unreadable_file_is_due_instead_of_stopping_the_run(self, forensic_dir):
        path = forensic_dir / "ZZFORBAD.json"
        path.write_text("{")
        os.utime(path, (NOW.timestamp() - 8 * 86400,) * 2)
        assert not eng.statements_are_fresh("ZZFORBAD", NOW)


def _result(ticker, flags=(), period_end="2025-12-31", unsuited=(), **scores):
    values = {"piotroski": 8, "piotroski_checks": 9, "altman": 5.0, "beneish": -3.0, **scores}
    return {"ticker": ticker, "company_name": f"{ticker} Inc", "flags": tuple(flags), "unsuited": tuple(unsuited), "period_end": period_end, "source_label": "Yahoo Finance", **values}


class TestAlertLedger:
    @pytest.fixture(autouse=True)
    def empty_ledger(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'Forensic'")
            conn.commit()
        finally:
            conn.close()

    def _run(self, *results, tracked=None):
        due = eng.new_flags(list(results))
        eng.record_flags(list(results), tracked if tracked is not None else [r["ticker"] for r in results], NOW)
        return due if due is None else {r["ticker"]: r["new_flags"] for r in due}

    def test_first_run_is_silent_and_later_ones_tell_only_what_is_new(self):
        old = _result("ZZA", ["altman"], altman=0.5)
        assert self._run(old) is None
        assert self._run(old) == {}
        assert self._run(_result("ZZA", ["altman", "beneish"], altman=0.5, beneish=0.0), _result("ZZB", ["piotroski"])) == {"ZZA": ("beneish",), "ZZB": ("piotroski",)}

    def test_a_later_fiscal_year_tells_again_and_an_older_one_does_not(self):
        self._run(_result("ZZA", ["altman"]))
        assert self._run(_result("ZZA", ["altman"], "2026-12-31")) == {"ZZA": ("altman",)}
        assert self._run(_result("ZZA", ["altman"], "2025-12-31")) == {}
        assert self._run(_result("ZZA", ["altman"], "2026-12-31")) == {}

    def test_a_later_clean_year_rearms_a_flag_but_a_missing_score_or_the_same_year_does_not(self):
        flagged = _result("ZZA", ["altman"])
        self._run(flagged)
        self._run(_result("ZZA", altman=None))
        assert self._run(flagged) == {}
        self._run(_result("ZZA", altman=3.0))
        assert self._run(flagged) == {}
        self._run(_result("ZZA", period_end="2026-12-31", altman=3.0))
        assert self._run(_result("ZZA", ["altman"], "2027-12-31")) == {"ZZA": ("altman",)}

    @pytest.mark.parametrize("told, later, tells", [("2025-12-27", "2025-12-31", False), ("2025-12-31", "2026-01-31", False), ("2025-12-31", "2026-02-01", True)])
    def test_two_sources_dating_one_year_a_few_days_apart_tell_it_once(self, told, later, tells):
        self._run(_result("ZZA", ["altman"], told))
        assert self._run(_result("ZZA", ["altman"], later)) == ({"ZZA": ("altman",)} if tells else {})
        self._run(_result("ZZA", ["altman"], told))
        assert self._run(_result("ZZA", ["altman"], later)) == {}

    def test_a_clean_reading_of_the_same_year_dated_days_later_keeps_the_flag(self):
        self._run(_result("ZZA", ["altman"], "2025-12-27"))
        self._run(_result("ZZA", period_end="2025-12-31"))
        assert self._run(_result("ZZA", ["altman"], "2025-12-31")) == {}

    def test_a_flag_told_without_a_year_takes_the_year_silently(self):
        self._run(_result("ZZA", ["altman"], None))
        self._run(_result("ZZA"))
        assert self._run(_result("ZZA", ["altman"])) == {}
        assert self._run(_result("ZZA", ["altman"], "2026-12-31")) == {"ZZA": ("altman",)}

    def test_an_unknown_industry_keeps_the_told_flag_and_an_unsuited_model_drops_it(self):
        flagged = _result("ZZA", ["altman"])
        self._run(flagged)
        self._run(_result("ZZA", period_end="2026-12-31", unsuited=(*FORENSIC_MODELS, INDUSTRY_UNKNOWN)))
        assert self._run(flagged) == {}
        self._run(_result("ZZA", unsuited=FORENSIC_MODELS))
        assert self._run(flagged) == {"ZZA": ("altman",)}

    def test_a_ticker_that_left_the_lists_is_forgotten_and_a_failed_one_is_not(self):
        a, b = _result("ZZA", ["altman"]), _result("ZZB", ["altman"])
        self._run(a, b)
        self._run(a, tracked=["ZZA", "ZZB"])
        assert self._run(a, b) == {}
        self._run(a, tracked=["ZZA"])
        assert self._run(a, b) == {"ZZB": ("altman",)}

    def test_the_weekly_prune_keeps_the_monthly_ledger(self):
        from alerts.intraday_orchestrator import IntradayOrchestrator
        flagged = _result("ZZA", ["altman"])
        self._run(flagged)
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2020-01-01' WHERE engine = 'Forensic'")
            conn.commit()
            IntradayOrchestrator._prune_alert_state(None, conn)
        finally:
            conn.close()
        assert self._run(flagged) == {}

    def test_one_message_names_every_company_first(self):
        text = eng.alert_text([
            {**_result("ZZA", ["piotroski"], piotroski=2, piotroski_checks=6), "new_flags": ("piotroski",)},
            {**_result("ZZB", ["beneish"], beneish=-1.0), "new_flags": ("beneish",)},
        ])
        assert "2 companies" in text and "• ZZA (ZZA Inc), year to 2025-12-31: Piotroski F-Score 2 of 6" in text
        assert "fast sales growth" in text and "Altman" not in text
