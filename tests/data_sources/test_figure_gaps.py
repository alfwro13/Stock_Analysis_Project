"""The weekly measurement of every figure against its definition, on generated pairs and statement files."""
import json

import pytest

from data_sources import definitions, figure_gaps, statements
from data_sources.definitions import FINVIZ, LSEDATA, YAHOO
from db import data_source_stores as stores, figure_gaps as store
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("fundamentals_sweep", "figure_gaps", "data_source_checks", "data_source_check_runs")

M = 1e6
DAY, WEEK_BEFORE, EARLIER = "2031-02-08", "2031-02-01", "2030-11-02"
QUARTER, QUARTER_BEFORE = "2030-12-31", "2030-09-30"
PAYLOAD = {"Price": 100.0, "Market Cap": 1000 * M, "P/B": 2.0, "P/S": 2.0, "P/E": 20.0, "Profit Margin": 0.2, "ROE": 0.30, "Debt/Eq": 1.0, "Sales Q/Q": 0.1,
           "Current Ratio": 1.5, "Forward P/E": 18.0, "Sector": "Industrials"}
YAHOO_FIGURES = {"financialCurrency": "USD", "mostRecentQuarter": QUARTER, "bookValue": 50.0, "netIncomeToCommon": 100 * M, "totalRevenue": 500 * M, "totalDebt": None,
                 "price": 100.0, "sector": "Industrials", "market_cap": 1000 * M, "price_to_book": 2.0, "price_to_sales": 2.0, "trailing_pe": 20.0, "forward_pe": 18.0,
                 "profit_margin": 0.2, "roe": 0.30, "debt_to_equity": 100.0, "revenue_growth": 0.1, "current_ratio": 1.5}


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    for name in ("quarterly", "lsedata_statements"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(figure_gaps, "FUNDAMENTALS_DIR", tmp_path)
    monkeypatch.setattr(figure_gaps, "FORENSIC_DIR", tmp_path / "quarterly")
    monkeypatch.setattr(statements, "LSEDATA_STATEMENTS_DIR", tmp_path / "lsedata_statements")
    monkeypatch.setattr(statements, "in_use", lambda: True)
    monkeypatch.setattr(figure_gaps, "paired_sweep_tickers", lambda days: _paired())
    return tmp_path


def _paired():
    conn = get_connection()
    try:
        return [r["ticker"] for r in conn.execute("SELECT DISTINCT ticker FROM fundamentals_sweep WHERE yahoo_json IS NOT NULL ORDER BY ticker")]
    finally:
        conn.close()


def pair(ticker, day=DAY, statement=None, payload=None, **yahoo):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO fundamentals_sweep (ticker, swept_on, fetched_at, payload_json, yahoo_json, yahoo_at, statement_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (ticker, day, f"{day} 17:00:00", json.dumps({**PAYLOAD, **(payload or {})}), json.dumps({**YAHOO_FIGURES, **yahoo}), f"{day} 16:00:00",
                      json.dumps(statement) if statement else None))
        conn.commit()
    finally:
        conn.close()


def measured(day=DAY):
    result = figure_gaps.measure(day)
    conn = get_connection()
    try:
        rows = {(r["figure"], r["source"], r["version"], r["companies"]): dict(r) for r in conn.execute("SELECT * FROM figure_gaps WHERE measured_on = ?", (day,))}
    finally:
        conn.close()
    return result, rows


def equity_statement(newest=QUARTER):
    """Debt 50 on equity 100: debt to equity 50 by Yahoo's formula."""
    year, month, _ = newest.split("-")
    ends = [newest, "2030-09-30" if month == "12" else "2030-06-30", "2030-06-30" if month == "12" else "2030-03-31", "2030-03-31" if month == "12" else "2029-12-31",
            "2029-12-31" if month == "12" else "2029-09-30"]
    return {"income": [{"period_end": e, "bank_revenue": None, "total_revenue": None, "net_income": None, "eps_diluted": None, "consolidated_net_income": None} for e in ends],
            "balance": [{"period_end": e, "short_term_debt": 0.0, "long_term_debt": 50 * M, "total_equity": 100 * M, "minority_interest": None} for e in ends]}


class TestFinviz:
    def test_equal_figures_have_no_gap_and_nothing_is_reported(self):
        for i in range(30):
            pair(f"ZZ{i:02}")
        result, rows = measured()
        row = rows["roe", FINVIZ, "as it is", "companies"]
        assert (row["n"], row["typical"], row["over"]) == (30, 0.0, 0)
        assert result["pairs"] == 30 and result["new_over"] == [] and not figure_gaps.trouble(result)

    def test_figures_that_move_with_the_price_are_compared_at_yahoos_price(self):
        pair("ZZA", payload={"Forward P/E": 9.0}, price=200.0)
        _, rows = measured()
        assert rows["forward_pe", FINVIZ, "as it is", "companies"]["typical"] == pytest.approx(0.0)

    def test_a_third_of_the_companies_beyond_the_recorded_gap_is_reported_once(self):
        for i in range(30):
            pair(f"ZZ{i:02}", roe=0.60 if i < 11 else 0.30)
        result, rows = measured("2031-02-08")
        assert rows["roe", FINVIZ, "as it is", "companies"]["over"] == 1
        assert result["new_over"] == ["ROE (Finviz as it is, companies)"] and figure_gaps.trouble(result)
        assert measured("2031-02-15")[0]["new_over"] == []

    def test_a_repeat_on_the_same_day_reports_again(self):
        for i in range(30):
            pair(f"ZZ{i:02}", roe=0.60)
        assert measured()[0]["new_over"] == measured()[0]["new_over"] != []

    def test_too_few_companies_are_not_judged(self):
        for i in range(29):
            pair(f"ZZ{i:02}", roe=0.60)
        result, rows = measured()
        assert rows["roe", FINVIZ, "as it is", "companies"]["n"] == 29 and result["new_over"] == []

    def test_lenders_are_measured_apart(self):
        pair("ZZA")
        pair("ZZB", payload={"Sector": "Financial"}, sector="Financial Services", profit_margin=0.4)
        _, rows = measured()
        assert rows["profit_margin", FINVIZ, "as it is", "companies"]["typical"] == 0.0
        assert rows["profit_margin", FINVIZ, "as it is", "lenders"]["typical"] == pytest.approx(0.5)

    def test_sources_on_different_accounts_are_counted_and_foreign_reporters_left_out(self):
        pair("ZZA", bookValue=30.0)
        pair("ZZB", financialCurrency="TWD")
        result, rows = measured()
        assert (result["pairs"], result["rejected"]) == (0, 1) and not rows

    def test_a_pair_without_figures_to_match_is_not_called_different_accounts(self):
        pair("ZZA", bookValue=None, netIncomeToCommon=None)
        result, rows = measured()
        assert (result["pairs"], result["rejected"]) == (0, 0) and not rows

    def test_mostly_different_accounts_is_a_problem(self):
        for i in range(30):
            pair(f"ZZ{i:02}", bookValue=30.0)
        result, _ = measured()
        assert figure_gaps.trouble(result) and "30 companies could not be compared" in figure_gaps.summary(result)


    def test_a_profit_margin_of_0_at_yahoo_is_not_compared(self):
        pair("ZZA", profit_margin=0.0)
        _, rows = measured()
        assert ("profit_margin", FINVIZ, "as it is", "companies") not in rows and ("roe", FINVIZ, "as it is", "companies") in rows

    def test_a_damaged_pair_costs_only_its_company(self, caplog):
        pair("ZZA", mostRecentQuarter="soon")
        pair("ZZA", WEEK_BEFORE)
        pair("ZZB")
        result, rows = measured()
        assert result["pairs"] == 1 and rows["roe", FINVIZ, "as it is", "companies"]["n"] == 1 and "ZZA (ValueError)" in caplog.text


class TestHeldOut:
    """Yahoo's figures of the tested quarter must not reach the recalculation they are compared with."""

    def test_the_conversion_is_not_measured_without_a_pair_of_an_earlier_quarter(self):
        pair("ZZA", statement=equity_statement())
        pair("ZZA", WEEK_BEFORE)
        result, rows = measured()
        assert result["held_out"] == 0 and not [key for key in rows if key[2] == "converted"]

    def test_the_lease_amount_comes_from_the_earlier_quarter_only(self):
        pair("ZZA", EARLIER, totalDebt=70 * M, mostRecentQuarter=QUARTER_BEFORE, debt_to_equity=70.0)
        pair("ZZA", statement=equity_statement(), totalDebt=90 * M, debt_to_equity=90.0)
        _, rows = measured()
        # 50 of debt and 20 of leases at the earlier quarter on equity of 100, against Yahoo's 90; the tested quarter's own 40 of leases would give 90
        assert rows["debt_to_equity", FINVIZ, "converted", "companies"]["typical"] == pytest.approx(20 / 90)

    def test_no_yahoo_figure_of_the_tested_quarter_changes_the_conversion(self):
        kept = ("sector", "mostRecentQuarter", "financialCurrency")
        pair("ZZA", EARLIER, totalDebt=70 * M, mostRecentQuarter=QUARTER_BEFORE, debt_to_equity=70.0)
        pair("ZZA", WEEK_BEFORE, totalDebt=90 * M, debt_to_equity=90.0)
        pair("ZZA", statement=equity_statement(), totalDebt=90 * M, debt_to_equity=90.0)
        rows = stores.sweep_history("ZZA")
        expected = figure_gaps._held_out(rows)
        for row in rows[:2]:
            row["yahoo"] = {key: value if key in kept else 12345.0 for key, value in row["yahoo"].items()}
        assert expected["Debt/Eq"] == pytest.approx(0.7) and figure_gaps._held_out(rows) == expected

    def test_a_statement_of_another_quarter_is_not_used(self):
        pair("ZZA", EARLIER, mostRecentQuarter=QUARTER_BEFORE)
        pair("ZZA", statement=equity_statement(QUARTER_BEFORE))
        assert measured()[0]["held_out"] == 0

    def test_a_conversion_that_makes_most_companies_worse_is_reported(self):
        for i in range(30):
            pair(f"ZZ{i:02}", EARLIER, totalDebt=50 * M, mostRecentQuarter=QUARTER_BEFORE, debt_to_equity=50.0)
            pair(f"ZZ{i:02}", statement=equity_statement())
        result, rows = measured()
        assert rows["debt_to_equity", FINVIZ, "converted", "companies"]["over"] == 1
        assert "Debt/Equity (Finviz converted, companies)" in result["new_over"]


def write(path, data):
    path.write_text(json.dumps(data))


INFO_2030 = 1924905600  # 2030-12-31


def company(folder, ticker, yahoo_sections, lsedata_sections=None, **info):
    write(folder / f"{ticker}.json", {"sector": "Industrials", "lastFiscalYearEnd": INFO_2030, "mostRecentQuarter": INFO_2030, **info})
    write(folder / "quarterly" / f"{ticker}.json", {"balance_sheet": {}, "financials": {}, "cashflow": {}, **yahoo_sections})
    if lsedata_sections:
        write(folder / "lsedata_statements" / f"{ticker}.json", {"balance_sheet": {"2030-12-31": {}}, "financials": {}, "cashflow": {}, **lsedata_sections})


class TestStatements:
    def test_lines_are_matched_by_fiscal_year_and_market(self, folders):
        company(folders, "ZZA", {"financials": {"2030-12-31": {"Net Income": 100.0, "EBIT": float("nan")}, "2029-12-31": {"Net Income": 90.0}}},
                {"financials": {"2030-12-28": {"Net Income": 100.5, "EBIT": 5.0}, "2029-12-31": {"Net Income": 50.0}, "2028-12-31": {"Net Income": 1.0}}})
        company(folders, "ZZB.L", {"financials": {"2030-12-31": {"Net Income": 100.0}}}, {"financials": {"2030-12-31": {"Net Income": 102.0}}})
        _, rows = measured()
        us, uk = (rows["Net Income", LSEDATA, "annual statements", market] for market in ("US", "UK"))
        assert (us["n"], us["typical"]) == (2, 0.5) and (uk["n"], uk["typical"]) == (1, 0.0)
        assert ("EBIT", LSEDATA, "annual statements", "US") not in rows

    def test_a_source_that_stops_agreeing_is_reported(self, folders):
        for i in range(30):
            company(folders, f"ZZ{i:02}", {"financials": {"2030-12-31": {"Net Income": 100.0}}}, {"financials": {"2030-12-31": {"Net Income": 100.0 if i < 20 else 130.0}}})
        assert measured()[0]["new_over"] == ["Net Income (LSE Data annual statements, US)"]

    def test_financial_companies_are_left_out(self, folders):
        company(folders, "ZZA", {"financials": {"2030-12-31": {"Net Income": 100.0}}}, {"financials": {"2030-12-31": {"Net Income": 100.0}}}, sector="Financial Services")
        assert not measured()[1]


    @pytest.mark.parametrize("name, text", [
        ("lsedata_statements/ZZA.json", "{broken"),
        ("lsedata_statements/ZZA.json", '{"source": "lsedata"}'),
        ("lsedata_statements/ZZA.json", '{"balance_sheet": {"2030-12-31": {}}, "financials": {"FY30": {"Net Income": 1.0}}}'),
        ("quarterly/ZZA.json", "{broken"),
        ("quarterly/ZZA.json", "null"),
        ("quarterly/ZZA.json", '{"financials": {"2030-12-31": 5}}'),
        ("ZZA.json", "[1]"),
    ])
    def test_a_damaged_file_costs_only_its_company(self, folders, caplog, name, text):
        for ticker in ("ZZA", "ZZB"):
            company(folders, ticker, {"financials": {"2030-12-31": {"Net Income": 100.0}}}, {"financials": {"2030-12-31": {"Net Income": 100.0}}})
        (folders / name).write_text(text)
        _, rows = measured()
        assert rows["Net Income", LSEDATA, "annual statements", "US"]["n"] == 1 and "ZZA (" in caplog.text

    def test_mostly_damaged_files_fail_the_measurement(self, folders):
        for i in range(30):
            company(folders, f"ZZ{i:02}", {})
            (folders / "quarterly" / f"ZZ{i:02}.json").write_text("{broken")
        with pytest.raises(ValueError, match="30 of 30 companies"):
            figure_gaps.measure(DAY)

    def test_odd_values_are_not_compared(self, folders):
        company(folders, "ZZA", {"financials": {"2030-12-31": {"Net Income": 100.0, "EBIT": "Infinity", "Gross Profit": 5.0}}},
                {"financials": {"2030-12-31": {"Net Income": "n/a", "EBIT": 5.0, "Gross Profit": float("nan")}, "2029-12-31": None}}, lastFiscalYearEnd=1e30)
        assert not measured()[1]


class TestYahooAgainstItself:
    SECTIONS = {
        "balance_sheet": {"2030-12-31": {"Total Equity Gross Minority Interest": 120.0, "Total Debt": 60.0, "Current Assets": 30.0, "Current Liabilities": 20.0},
                          "2029-12-31": {"Total Equity Gross Minority Interest": 80.0}},
        "financials": {"2030-12-31": {"Total Revenue": 200.0, "Net Income Common Stockholders": 18.0, "Net Income Including Noncontrolling Interests": 20.0}},
        "cashflow": {"2030-12-31": {"Operating Cash Flow": 40.0, "Capital Expenditure": -10.0}}}
    FIGURES = {"operatingCashflow": 40.0, "profitMargins": 0.09, "returnOnEquity": 0.2, "debtToEquity": 50.0, "currentRatio": 1.5, "freeCashflow": 11.0}

    def test_the_formulas_give_yahoos_own_figures(self, folders):
        company(folders, "ZZA", self.SECTIONS, **self.FIGURES)
        _, rows = measured()
        shares = {key[0]: row["typical"] for key, row in rows.items() if key[1] == YAHOO}
        assert shares == {"operating_cash_flow": 1.0, "profit_margin": 1.0, "roe": 1.0, "debt_to_equity": 1.0, "current_ratio": 1.0, "free_cash_flow": 0.0}

    def test_a_newer_quarter_than_the_fiscal_year_is_left_out(self, folders):
        company(folders, "ZZA", self.SECTIONS, **self.FIGURES, mostRecentQuarter=INFO_2030 + 90 * 86400)
        assert not measured()[1]

    def test_free_cash_flow_is_never_reported_since_yahoos_formula_is_unknown(self, folders):
        for i in range(40):
            company(folders, f"ZZ{i:02}", self.SECTIONS, **self.FIGURES)
        assert measured()[0]["new_over"] == []


def test_figures_outside_the_pairs_come_from_the_newest_finished_nightly_check():
    conn = get_connection()
    try:
        for run, finished, yahoo in ((9001, "2031-02-07 23:00:00", 1.0), (9002, None, 9.0)):
            conn.execute("INSERT INTO data_source_check_runs (run_id, started_at, checked_on, finished_at) VALUES (?, '2031-02-07 22:55:00', '2031-02-07', ?)", (run, finished))
            conn.execute("INSERT INTO data_source_checks (run_id, checked_on, ticker, source, field, as_of, value, yahoo_value, diff, tolerance, verdict, notifies) "
                         "VALUES (?, '2031-02-07', 'ZZA', 'finviz', 'beta', '2031-02-07', 1.1, ?, 0.1, 0.25, 'agree', 0)", (run, yahoo))
            conn.execute("INSERT INTO data_source_checks (run_id, checked_on, ticker, source, field, as_of, value, yahoo_value, diff, tolerance, verdict, notifies) "
                         "VALUES (?, '2031-02-07', 'ZZB.L', 'lsedata', 'close', '2031-02-06', 101.0, 100.0, 0.01, 0.02, 'agree', 1)", (run,))
        conn.commit()
    finally:
        conn.close()
    _, rows = measured()
    assert rows["beta", FINVIZ, "in the Data Source Check", "companies"]["typical"] == pytest.approx(0.1)
    assert rows["price", LSEDATA, "in the Data Source Check", "companies"]["typical"] == pytest.approx(0.01)


def test_recent_pairs_only(monkeypatch):
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    pair("ZZA", (today - timedelta(days=3)).isoformat())
    pair("ZZB", (today - timedelta(days=60)).isoformat())
    found = stores.paired_sweep_tickers(15)
    assert "ZZA" in found and "ZZB" not in found


def test_every_yahoo_formula_names_a_defined_figure():
    assert all(YAHOO in definitions.BY_KEY[figure].sources for figure in figure_gaps.YAHOO_FORMULAS)
    assert store.over_at_last_measurement("2031-01-01") == set()
