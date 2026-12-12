"""LSE Data annual statements: mapping onto Yahoo's line labels, the stored file and when it is fetched again. All figures are invented."""
import json
import os
from datetime import datetime, timezone

import pytest

from data_sources import lsedata, statements
from universe import forensic_engine

NOW = datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)


def report(kind, year, data, date=None, currency="USD"):
    return {"report_type": kind, "date": date or f"{year}-12-31", "fiscal_year": str(year), "period": "FY", "reported_currency": currency, "data": data}


def company_year(year, date=None, currency="USD", capex=-20, scale=1.0):
    """One plausible company year as the vendor sends it."""
    return [
        report("balance", year, {
            "totalAssets": 1000 * scale, "totalCurrentAssets": 400, "totalCurrentLiabilities": 200, "totalLiabilities": 500,
            "totalStockholdersEquity": 500, "retainedEarnings": 300, "longTermDebt": 100, "accountsReceivables": 80, "netReceivables": 90,
            "propertyPlantEquipmentNet": 250,
        }, date, currency),
        report("income", year, {
            "revenue": 900 * scale, "grossProfit": 400, "netIncome": 90, "ebit": 130, "operatingIncome": 120,
            "sellingGeneralAndAdministrativeExpenses": 150, "weightedAverageShsOut": 50,
        }, date, currency),
        report("cashflow", year, {
            "operatingCashFlow": 140, "freeCashFlow": 140 + capex, "capitalExpenditure": capex, "depreciationAndAmortization": 30,
        }, date, currency),
    ]


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(statements, "LSEDATA_STATEMENTS_DIR", tmp_path)
    monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {"enabled": True}}})
    return tmp_path


def serve(monkeypatch, answer):
    monkeypatch.setattr(lsedata.ADAPTER, "statements", lambda ticker, **kwargs: answer)


class TestAnnualPayload:
    def test_lines_take_yahoos_labels_and_the_three_scores_compute(self):
        data = statements.annual_payload("ZZA", company_year(2024) + company_year(2025, scale=1.1), NOW)
        assert data["currency"] == "USD" and data["source"] == "lsedata" and data["fetched_utc"] == "2026-12-12 23:30:00"
        assert data["balance_sheet"]["2025-12-31"]["Net PPE"] == 250 and data["balance_sheet"]["2025-12-31"]["Ordinary Shares Number"] == 50
        assert data["financials"]["2025-12-31"]["Total Revenue"] == pytest.approx(990)
        frames = [forensic_engine._statement_frame(data, key) for key in ("balance_sheet", "financials", "cashflow")]
        assert forensic_engine.calculate_piotroski_f_score(*frames) is not None
        assert forensic_engine.calculate_altman_z_score({}, *frames[:2]) is not None
        assert forensic_engine.calculate_beneish_m_score(*frames) is not None

    def test_receivables_come_from_the_total_the_vendor_keeps_consistent(self):
        sheet = statements.annual_payload("ZZA", company_year(2025), NOW)["balance_sheet"]["2025-12-31"]
        assert sheet["Receivables"] == 90 and "Accounts Receivable" not in sheet

    def test_a_zero_is_a_missing_line(self):
        rows = company_year(2025)
        rows[0]["data"]["longTermDebt"] = 0
        assert statements.annual_payload("ZZA", rows, NOW)["balance_sheet"]["2025-12-31"]["Long Term Debt"] is None

    def test_a_year_without_capital_expenditure_has_no_free_cash_flow(self):
        """A preliminary filing has capital expenditure 0, so the vendor's free cash flow for it is the operating cash flow."""
        data = statements.annual_payload("ZZA", company_year(2024) + company_year(2025, capex=0), NOW)
        assert data["cashflow"]["2024-12-31"]["Free Cash Flow"] == 120 and data["cashflow"]["2025-12-31"]["Free Cash Flow"] is None

    def test_a_company_that_never_reports_capital_expenditure_keeps_its_free_cash_flow(self):
        data = statements.annual_payload("ZZA", company_year(2024, capex=0) + company_year(2025, capex=0), NOW)
        assert [items["Free Cash Flow"] for items in data["cashflow"].values()] == [140, 140]

    def test_a_fiscal_year_listed_twice_counts_once_at_the_period_most_statements_share(self):
        extra_income = [r for r in company_year(2025, date="2025-12-31") if r["report_type"] == "income"]
        data = statements.annual_payload("ZZA", company_year(2025, date="2025-12-28") + extra_income, NOW)
        assert list(data["balance_sheet"]) == list(data["financials"]) == list(data["cashflow"]) == ["2025-12-28"]

    def test_a_53_week_year_ending_in_january_stays_apart_from_the_next_year(self):
        data = statements.annual_payload("ZZA", company_year(2020, date="2021-01-03") + company_year(2021, date="2021-12-31"), NOW)
        assert list(data["balance_sheet"]) == ["2021-12-31", "2021-01-03"]

    def test_years_in_another_reporting_currency_are_left_out(self):
        data = statements.annual_payload("ZZA", company_year(2023, currency="GBP") + company_year(2024) + company_year(2025), NOW)
        assert data["currency"] == "USD" and list(data["financials"]) == ["2025-12-31", "2024-12-31"]

    def test_unreadable_and_other_reports_give_no_years(self):
        rows = [{**r, "data": None} for r in company_year(2025)] + [report("ratios", 2025, {"peRatio": 12})]
        data = statements.annual_payload("ZZA", rows, NOW)
        assert data["balance_sheet"] == {} and data["currency"] is None


class TestCollectAndLoad:
    def test_stored_statements_are_loaded(self, store_dir, monkeypatch):
        serve(monkeypatch, company_year(2024) + company_year(2025))
        assert statements.collect("ZZA", NOW) == 2
        assert list(statements.load("ZZA")["balance_sheet"]) == ["2025-12-31", "2024-12-31"]

    def test_a_failed_call_stores_nothing(self, store_dir, monkeypatch):
        serve(monkeypatch, None)
        assert statements.collect("ZZA", NOW) is None and list(store_dir.iterdir()) == []

    def test_an_empty_answer_is_remembered_but_never_replaces_known_years(self, store_dir, monkeypatch):
        serve(monkeypatch, [])
        assert statements.collect("ZZNONE", NOW) == 0
        assert statements.load("ZZNONE") is None and not statements.collection_due("ZZNONE", datetime.now(timezone.utc))
        (store_dir / "ZZA.json").write_text(json.dumps(statements.annual_payload("ZZA", company_year(2025), NOW)))
        statements.collect("ZZA", NOW)
        assert statements.load("ZZA")["balance_sheet"]

    def test_nothing_is_loaded_while_lse_data_is_off(self, store_dir, monkeypatch):
        serve(monkeypatch, company_year(2025))
        statements.collect("ZZA", NOW)
        monkeypatch.setattr(lsedata, "load_config", lambda: {"DATA_SOURCES": {"lsedata": {"enabled": False}}})
        assert statements.load("ZZA") is None

    @pytest.mark.parametrize("age_days,due", [(29, False), (31, True)])
    def test_statements_are_fetched_again_after_a_month(self, store_dir, age_days, due):
        path = store_dir / "ZZA.json"
        path.write_text("{}")
        stamp = NOW.timestamp() - age_days * 86400
        os.utime(path, (stamp, stamp))
        assert statements.collection_due("ZZA", NOW) is due

    @pytest.mark.parametrize("ticker,due", [("ZZNEW", True), ("ZZNEW.L", True), ("ZZNEW.DE", False)])
    def test_only_uk_and_us_tickers_are_asked_for(self, store_dir, ticker, due):
        assert statements.collection_due(ticker, NOW) is due
