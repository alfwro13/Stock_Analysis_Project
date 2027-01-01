"""Recalculating finviz's fundamentals to Yahoo's definitions: real quarterly figures of companies whose two sources differ, and when a figure stays as it is or blank."""
import pytest

from data_sources.yahoo_equivalents import recalculated, same_quarter, to_yahoo_definitions, trailing_eps

ENDS = ("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30")
M = 1e6


def statement(income=None, bank=None, short=0.0, long=0.0, equity=0.0, equity_year_ago=0.0, debts=None):
    income = income or [None] * 5
    bank = bank or [None] * 5
    return {
        "income": [{"period_end": end, "bank_revenue": b and b * M, "total_revenue": None, "net_income": None, "eps_diluted": None, "consolidated_net_income": None if i is None else i * M}
                   for end, i, b in zip(ENDS, income, bank)],
        "balance": [{"period_end": end, "short_term_debt": None if short is None else short * M, "long_term_debt": long * M,
                     "total_equity": (equity if n < 4 else equity_year_ago) * M, "minority_interest": None} for n, end in enumerate(ENDS)],
    }


def paired(payload, **yahoo):
    """A stored pair on the same accounts unless a figure is changed."""
    sales = payload["Market Cap"] / payload["P/S"]
    return {"payload": payload, "yahoo": {
        "financialCurrency": "USD", "mostRecentQuarter": ENDS[0], "bookValue": payload["Price"] / payload["P/B"], "netIncomeToCommon": sales * payload["Profit Margin"],
        "profit_margin": 0.1, "roe": 0.1, "debt_to_equity": 50.0, "price_to_book": 2.0, "price_to_sales": 2.0, "current_ratio": 1.0, "revenue_growth": 0.1,
        "totalRevenue": sales, "totalDebt": None, **yahoo}}


PAYLOAD = {"Price": 100.0, "Market Cap": 1000 * M, "P/B": 2.0, "P/S": 2.0, "P/E": 20.0, "Profit Margin": 0.2, "ROE": 0.3, "Debt/Eq": 1.0, "Sales Q/Q": 0.1,
           "Current Ratio": 1.5, "Sector": "Industrials"}


@pytest.mark.parametrize("short, long, equity, yahoo", [(16807, 97125, 74342, 153.254), (3817, 46317, 131556, 38.108), (175.33, 6308.07, 3800.33, 170.601)])
def test_debt_to_equity_counts_minority_interest_as_equity(short, long, equity, yahoo):
    found = recalculated(statement(short=short, long=long, equity=equity, equity_year_ago=equity), ENDS[0])
    assert found["Debt/Eq"] * 100 == pytest.approx(yahoo, abs=0.01)


@pytest.mark.parametrize("income, equity, year_ago, yahoo", [
    ([4367, 2622, 1688, 1093, 2135], 74342, 64596, 0.1406), ([3520, -10848, -4281, -333, 4270], 131556, 116730, -0.0962), ([1289, 649, 4749, 3670, 453], 12538, 9729, 0.9304)])
def test_roe_is_consolidated_income_over_average_equity(income, equity, year_ago, yahoo):
    assert recalculated(statement(income=income, equity=equity, equity_year_ago=year_ago), ENDS[0])["ROE"] == pytest.approx(yahoo, abs=0.0005)


def test_bank_margin_and_price_to_sales_rest_on_revenue_after_interest_and_provisions():
    bank = statement(income=[10, 10, 10, 10, 8], bank=[30, 30, 20, 20, 25], equity=400, equity_year_ago=400)
    found = to_yahoo_definitions({**PAYLOAD, "Sector": "Financial"}, bank, [], None)
    assert found["Profit Margin"] == pytest.approx(0.4)
    assert found["P/S"] == pytest.approx(10.0)
    assert found["Sales Q/Q"] == PAYLOAD["Sales Q/Q"]  # not proven closer, so finviz's own


def test_bank_growth_is_recalculated_where_it_lay_closer_to_yahoo():
    bank = statement(income=[10, 10, 10, 10, 8], bank=[30, 30, 20, 20, 25], equity=400, equity_year_ago=400)
    payload = {**PAYLOAD, "Sector": "Financial"}
    assert to_yahoo_definitions(payload, bank, [paired(payload, revenue_growth=0.21)], None)["Sales Q/Q"] == pytest.approx(0.2)
    assert to_yahoo_definitions(payload, bank, [paired(payload, revenue_growth=0.12)], None)["Sales Q/Q"] == 0.1


def test_the_figure_that_lay_closer_to_yahoo_is_kept():
    rows = statement(income=[10, 10, 10, 10, 8], short=10, long=30, equity=100, equity_year_ago=100)
    closer = to_yahoo_definitions(PAYLOAD, rows, [paired(PAYLOAD, debt_to_equity=41.0, roe=0.39)], None)
    assert (closer["Debt/Eq"], closer["ROE"]) == (pytest.approx(0.4), pytest.approx(0.4))
    plain = to_yahoo_definitions(PAYLOAD, rows, [paired(PAYLOAD, debt_to_equity=99.0, roe=0.31)], None)
    assert (plain["Debt/Eq"], plain["ROE"]) == (1.0, 0.3)


def test_leases_yahoo_counts_are_added_as_an_amount():
    """SIMO's case: finviz shows no debt, Yahoo does."""
    rows = statement(short=0, long=0, equity=200, equity_year_ago=200)
    payload = {**PAYLOAD, "Debt/Eq": 0.0}
    assert to_yahoo_definitions(payload, rows, [paired(payload, totalDebt=50 * M, debt_to_equity=25.0)], None)["Debt/Eq"] == pytest.approx(0.25)
    foreign = paired(payload, totalDebt=50 * M, financialCurrency="TWD")
    assert to_yahoo_definitions(payload, rows, [foreign], None)["Debt/Eq"] == 0.0


def test_a_pair_on_different_quarters_is_passed_over():
    assert same_quarter(paired(PAYLOAD))
    assert not same_quarter(paired(PAYLOAD, netIncomeToCommon=60 * M))
    assert not same_quarter(paired(PAYLOAD, bookValue=45.0))
    assert not same_quarter(paired(PAYLOAD, financialCurrency="EUR"))
    lender = {**PAYLOAD, "Sector": "Financial"}
    pairs = [paired(lender, totalRevenue=100 * M, netIncomeToCommon=60 * M), paired(lender, totalRevenue=250 * M)]
    found = to_yahoo_definitions(lender, None, pairs, None)
    assert (found["Profit Margin"], found["P/S"]) == (pytest.approx(0.4), pytest.approx(4.0))


def test_a_lender_without_consolidated_income_does_not_keep_finvizs_own_margin():
    bank = statement(income=[None] * 5, bank=[30, 30, 20, 20, 25], equity=400, equity_year_ago=400)
    found = to_yahoo_definitions({**PAYLOAD, "Sector": "Financial"}, bank, [], None)
    assert found["Profit Margin"] is None and found["P/S"] is None


@pytest.mark.parametrize("pairs", [[], [{"totalRevenue": 50 * M}], [{"totalRevenue": None}]])
def test_a_lender_without_split_or_usable_pair_has_no_margin(pairs):
    lender = {**PAYLOAD, "Sector": "Financial"}
    found = to_yahoo_definitions(lender, None, [paired(lender, **p) for p in pairs], None)
    assert found["Profit Margin"] is None and found["P/S"] is None and found["ROE"] == 0.3


def test_a_figure_yahoo_left_blank_stays_blank_and_the_rest_is_untouched():
    found = to_yahoo_definitions(PAYLOAD, None, [paired(PAYLOAD, roe=None, debt_to_equity=None)], None)
    assert found == {**PAYLOAD, "ROE": None, "Debt/Eq": None}
    assert to_yahoo_definitions(PAYLOAD, None, [], "Industrials") == PAYLOAD


@pytest.mark.parametrize("change", ["gap", "missing", "short"])
def test_incomplete_statements_leave_the_figure_out(change):
    rows = statement(income=[10, 10, 10, 10, 8], short=10, long=30, equity=100, equity_year_ago=100)
    if change == "gap":
        del rows["income"][1]
    elif change == "missing":
        rows["income"][2]["consolidated_net_income"] = None
    else:
        rows["income"] = rows["income"][:3]
    assert "ROE" not in recalculated(rows, ENDS[0])


OMC_ENDS = ("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30", "2025-06-30", "2025-03-31")
OMC_INCOME = (656.0, 584.8, 405.2, -941.1, 341.3, 257.6, 287.7)
OMC_EPS = (2.38, 2.08, 1.35, -4.02, 1.75, 1.31, 1.45)


def omc():
    rows = statement(equity=100, equity_year_ago=100)
    rows["income"] = [{"period_end": e, "bank_revenue": None, "total_revenue": None, "consolidated_net_income": None, "net_income": n * M, "eps_diluted": x}
                      for e, n, x in zip(OMC_ENDS, OMC_INCOME, OMC_EPS)]
    return rows


OMC_PAYLOAD = {**PAYLOAD, "Price": 90.0, "P/E": 50.0, "EPS (ttm)": 1.8}


class TestTrailingEps:
    def test_last_year_plus_this_year_to_date_minus_last_years_same_part(self):
        """Yahoo gives 0.99; the four quarters add up to 1.79."""
        assert trailing_eps(omc()["income"], OMC_ENDS[0], "2025-12-31") == pytest.approx(0.99, abs=0.03)

    def test_right_after_the_year_end_it_is_the_year(self):
        assert trailing_eps(omc()["income"][3:], OMC_ENDS[3], "2025-12-31") == pytest.approx(-0.26, abs=0.03)

    def test_a_year_end_from_an_older_pair_still_names_the_month(self):
        assert trailing_eps(omc()["income"], OMC_ENDS[0], "2024-12-31") == trailing_eps(omc()["income"], OMC_ENDS[0], "2025-12-31")

    @pytest.mark.parametrize("break_it", [lambda r: r.pop(5), lambda r: r[1].update(eps_diluted=None), lambda r: r[1].update(eps_diluted=-2.0), lambda r: r[1].update(eps_diluted=0.04)])
    def test_no_figure_from_incomplete_or_contradicting_quarters(self, break_it):
        rows = omc()["income"]
        break_it(rows)
        assert trailing_eps(rows, OMC_ENDS[0], "2025-12-31") is None

    @pytest.mark.parametrize("yahoo_eps, changes, expected", [(0.99, {}, 90.0 / 0.99), (1.78, {}, 50.0), (0.99, {"EPS (ttm)": 0.9}, 50.0)],
                             ids=["closer", "plain is closer", "split since"])
    def test_price_to_earnings_follows_where_it_lay_closer(self, yahoo_eps, changes, expected):
        pair = paired(OMC_PAYLOAD, trailingEps=yahoo_eps, lastFiscalYearEnd="2025-12-31")
        assert to_yahoo_definitions({**OMC_PAYLOAD, **changes}, omc(), [pair], None)["P/E"] == pytest.approx(expected, rel=0.04)
