"""The weekly finviz fundamentals sweep on generated screener pages (the markup finvizfinance reads), never on finviz itself."""
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from html import escape
from unittest.mock import ANY, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from finvizfinance.exceptions import FinvizBlockedError

import config as _config
from data_sources import finviz, fundamentals_sweep
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from db import data_source_stores as stores
from db.database import get_connection
from ops.maintenance_engine import MaintenanceEngine
from scheduling import scheduler_jobs
from scheduling.scheduler_manifest import weekly_us_fundamentals_scheduled

pytestmark = pytest.mark.restore_tables("fundamentals_sweep", "figure_gaps", "market_universe", "data_source_call_stats", "data_source_call_log",
                                        "data_source_state", "alert_state", "system_notifications")

LIMITS = {"enabled": True, "calls_per_minute": 13}
NO_STATEMENTS = {"statements": 0, "statements_no_split": 0, "statements_failed": 0, "statements_left_out": 0, "gaps": ANY}
SAMPLE = {
    "Sector": "Technology", "Industry": "Consumer Electronics", "Country": "USA", "Market Cap": "5026250000000", "P/E": "36.50", "Fwd P/E": "31.20",
    "P/S": "9.10", "P/B": "48.00", "Dividend Yield": "0.33%", "EPS": "7.46", "Sales Q/Q": "11.72%", "Outstanding": "14700000000", "Inst Own": "62.10%",
    "Short Float": "0.85%", "ROE": "151.90%", "Curr R": "0.89", "LTDebt/Eq": "1.05", "Debt/Eq": "1.54", "Profit M": "26.90%", "Beta": "1.09",
    "52W High": "-5.00%", "52W Low": "25.00%", "Recom": "2.00", "Price": "100.00", "Earnings": "Nov 02/a", "Target Price": "120.00",
}


def screener_page(rows, total, headers=finviz.SWEEP_HEADERS):
    ssr = json.dumps({"data": {"totalCount": total, "pageSize": 20, "rows": [{}] * len(rows)}})

    def cell(role, index, text, extra=""):
        return f'<div role="{role}" aria-colindex="{index}" {extra}>{text}</div>'

    head = "".join(cell("columnheader", i + 2, f'<span class="fv-table_header-label">{escape(h)}</span>') for i, h in enumerate(headers))
    body = "".join(
        f'<div role="row" data-row-key="{ticker}">' + "".join(
            cell("gridcell", i + 2, escape(ticker if h == "Ticker" else values.get(h, "-")), f'data-ticker="{ticker}"' if h == "Ticker" else "")
            for i, h in enumerate(headers)) + "</div>"
        for ticker, values in rows)
    return (f'<html><body><script type="application/json" data-ssr-props>{ssr}</script>'
            f'<div role="grid" aria-label="Screener results">{head}{body}</div></body></html>')


def listing(*tickers, total=None, values=SAMPLE):
    return screener_page([(t, values) for t in tickers], total or len(tickers))


def tickers(prefix, count=20):
    return [f"{prefix}{chr(65 + i)}" for i in range(count)]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(LIMITS)}})
    monkeypatch.setattr(fundamentals_sweep, "FUNDAMENTALS_DIR", tmp_path)
    yield
    gate_module.flush()


def serve(monkeypatch, *responses):
    queue, calls = list(responses), []

    def fetch(url, headers, **kwargs):
        calls.append(url)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(finviz, "fetch_body", fetch)
    return calls


def offsets(calls):
    return [parse_qs(urlsplit(url).query)["r"][0] for url in calls]


def read(monkeypatch, *responses):
    calls = serve(monkeypatch, *responses)
    pages = []
    result = finviz.fundamentals_rows(pages.append)
    return result, pages, calls


def universe(*names):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM market_universe")
        conn.executemany("INSERT INTO market_universe (ticker) VALUES (?)", [(n,) for n in names])
        conn.commit()
    finally:
        conn.close()


def stored():
    conn = get_connection()
    try:
        return {(r["ticker"], r["swept_on"]): dict(r) for r in conn.execute("SELECT * FROM fundamentals_sweep").fetchall()}
    finally:
        conn.close()


def today():
    return datetime.now(timezone.utc).date().isoformat()


class TestParsing:
    def test_units_keys_and_distances(self, monkeypatch):
        result, pages, calls = read(monkeypatch, listing("AAPL"))
        (ticker, payload), = pages[0]
        assert result == (1, None) and ticker == "AAPL"
        assert calls[0].startswith("https://finviz.com/screener/stocks?")
        query = parse_qs(urlsplit(calls[0]).query)
        assert query["o"] == ["ticker"] and query["v"] == ["151"]
        assert query["c"] == [",".join(["0", *map(str, finviz.SWEEP_COLUMNS)])]
        assert payload["52W High"] == pytest.approx(100 / 0.95) and payload["52W Low"] == pytest.approx(80.0)
        when = date.fromisoformat(payload.pop("Earnings"))
        assert (when.month, when.day) == (11, 2) and abs((when - date.today()).days) <= 184
        del payload["52W High"], payload["52W Low"]
        assert payload == {
            "Sector": "Technology", "Industry": "Consumer Electronics", "Country": "USA", "Earnings Timing": "AMC",
            "Market Cap": 5026250000000.0, "P/E": 36.5, "Forward P/E": 31.2, "P/S": 9.1, "P/B": 48.0, "Dividend Est. Yield": pytest.approx(0.0033),
            "EPS (ttm)": 7.46, "Sales Q/Q": pytest.approx(0.1172), "Shs Outstand": 14700000000.0, "Inst Own": pytest.approx(0.621),
            "Short Float": pytest.approx(0.0085), "ROE": pytest.approx(1.519), "Current Ratio": 0.89, "LT Debt/Eq": 1.05, "Debt/Eq": 1.54,
            "Profit Margin": pytest.approx(0.269), "Beta": 1.09, "Recom": 2.0, "Price": 100.0, "Target Price": 120.0,
        }

    def test_a_dash_is_missing_never_zero(self, monkeypatch):
        _, pages, _ = read(monkeypatch, listing("AAPL", values={}))
        assert set(pages[0][0][1].values()) == {None}

    def test_a_range_needs_the_price(self, monkeypatch):
        _, pages, _ = read(monkeypatch, listing("AAPL", values={**SAMPLE, "Price": "-"}))
        assert pages[0][0][1]["52W High"] is None and pages[0][0][1]["52W Low"] is None

    @pytest.mark.parametrize("header", ["ROE", "Short Float", "Ticker"])
    def test_a_missing_header_fails_the_parse(self, monkeypatch, header):
        headers = [h if h != header else "ROA" for h in finviz.SWEEP_HEADERS]
        result, pages, _ = read(monkeypatch, screener_page([("AAPL", SAMPLE)], 1, headers))
        assert result == (0, "page did not parse") and pages == []

    def test_an_empty_list_is_not_a_complete_sweep(self, monkeypatch):
        result, pages, _ = read(monkeypatch, "<html><body>No results</body></html>")
        assert result == (0, "page did not parse") and pages == []


class TestPaging:
    def test_one_request_a_page_and_none_past_the_list(self, monkeypatch):
        result, pages, calls = read(monkeypatch, listing(*tickers("A"), total=45), listing(*tickers("B"), total=45), listing(*tickers("C", 5), total=45))
        assert result == (3, None) and [len(p) for p in pages] == [20, 20, 5]
        assert offsets(calls) == ["1", "21", "41"]
        gate_module.flush()
        conn = get_connection()
        try:
            row = conn.execute("SELECT SUM(ok), SUM(failed) FROM data_source_call_stats WHERE source = 'finviz'").fetchone()
        finally:
            conn.close()
        assert tuple(row) == (3, 0)

    @pytest.mark.parametrize("failure, reason", [
        (requests.Timeout("slow"), "request failed (Timeout)"),
        (requests.HTTPError("404", response=type("R", (), {"status_code": 404})()), "page not found"),
        (requests.HTTPError("429", response=type("R", (), {"status_code": 429})()), "request failed (blocked)"),
    ])
    def test_a_stop_keeps_the_earlier_pages(self, monkeypatch, failure, reason):
        result, pages, calls = read(monkeypatch, listing(*tickers("A"), total=60), failure)
        assert result == (1, reason) and len(pages) == 1 and len(calls) == 2

    def test_a_wall_the_library_sees_itself_keeps_the_earlier_pages(self, monkeypatch):
        view = finviz._SweepScreen.screener_view

        def walled(self, **kwargs):
            if kwargs["select_page"] == 2:
                raise FinvizBlockedError(url="https://finviz.com/screener/stocks")
            return view(self, **kwargs)

        monkeypatch.setattr(finviz._SweepScreen, "screener_view", walled)
        result, pages, _ = read(monkeypatch, listing(*tickers("A"), total=60))
        assert result == (1, "request failed (refused)") and len(pages) == 1

    def test_a_repeated_page_ends_it(self, monkeypatch):
        first = listing(*tickers("A"), total=60)
        result, pages, calls = read(monkeypatch, first, first)
        assert result == (1, "repeated page") and len(pages) == 1 and len(calls) == 2

    def test_a_repeated_last_page_is_not_handed_over_again(self, monkeypatch):
        first = listing(*tickers("A"), total=40)
        result, pages, calls = read(monkeypatch, first, first)
        assert result == (1, None) and len(pages) == 1 and len(calls) == 2

    def test_a_blank_page_after_the_first_is_not_a_complete_sweep(self, monkeypatch):
        result, pages, calls = read(monkeypatch, listing(*tickers("A"), total=60), "<html><body>No results</body></html>")
        assert result == (1, "page did not parse") and len(pages) == 1 and len(calls) == 2

    def test_a_list_that_drops_by_more_than_a_page_is_not_complete(self, monkeypatch):
        result, pages, _ = read(monkeypatch, listing(*tickers("A"), total=60), listing(*tickers("B"), total=60), listing(*tickers("A"), total=20))
        assert result == (2, "page did not parse") and len(pages) == 2

    def test_a_list_that_shrank_ends_the_read(self, monkeypatch):
        result, pages, calls = read(monkeypatch, listing(*tickers("A"), total=40), listing(*tickers("A"), total=20))
        assert result == (1, None) and len(pages) == 1 and len(calls) == 2


def dump(tmp_path, ticker, age_days=1, **fields):
    info = {
        "quoteType": "EQUITY", "currency": "USD", "financialCurrency": "USD", "sector": "Technology", "country": "United States",
        "trailingPE": 36.4, "forwardPE": 31.0, "priceToBook": 48.1, "priceToSalesTrailing12Months": 9.0, "profitMargins": 0.27, "returnOnEquity": 1.5,
        "revenueGrowth": 0.1, "debtToEquity": 154.0, "currentRatio": 0.9, "marketCap": 5000000000000, "regularMarketPrice": 99.5,
        "mostRecentQuarter": 1790726400, "lastFiscalYearEnd": 1767139200, "totalDebt": 100, "totalRevenue": 400, "netIncomeToCommon": 90, "bookValue": 4.4,
        "sharesOutstanding": 14700000000, "trailingEps": 7.4, **fields,
    }
    path = tmp_path / f"{ticker}.json"
    path.write_text(json.dumps(info))
    written = time.time() - age_days * 86400
    os.utime(path, (written, written))
    return path


class TestRunSweep:
    def test_only_universe_us_tickers_are_stored_and_a_recent_dump_is_paired(self, monkeypatch, tmp_path):
        universe("AAPL", "MSFT", "OLD", "VOD.L")
        dump(tmp_path, "AAPL", age_days=7.9)
        dump(tmp_path, "OLD", age_days=8.1)
        serve(monkeypatch, listing("AAPL", "MSFT", "NOTOURS", "OLD", "VOD.L"), TOTAL_ONLY, BALANCE)
        assert fundamentals_sweep.run_sweep() == {**NO_STATEMENTS, "statements": 1, "pages": 1, "stored": 3, "paired": 1, "stopped": None, "complete": True}
        rows = stored()
        assert set(rows) == {("AAPL", today()), ("MSFT", today()), ("OLD", today())}
        assert rows[("MSFT", today())]["yahoo_json"] is None and rows[("OLD", today())]["yahoo_at"] is None
        paired = stores.newest_paired_sweep_row("AAPL")
        assert paired["yahoo"] == {
            "trailing_pe": 36.4, "price_to_book": 48.1, "profit_margin": 0.27, "roe": 1.5, "revenue_growth": 0.1, "debt_to_equity": 154.0,
            "forward_pe": 31.0, "price_to_sales": 9.0, "market_cap": 5000000000000, "current_ratio": 0.9, "price": 99.5, "sector": "Technology",
            "country": "United States", "financialCurrency": "USD", "mostRecentQuarter": "2026-09-30", "lastFiscalYearEnd": "2025-12-31", "totalDebt": 100, "totalRevenue": 400,
            "netIncomeToCommon": 90, "bookValue": 4.4, "sharesOutstanding": 14700000000, "trailingEps": 7.4,
        }
        assert paired["payload"]["P/E"] == 36.5
        assert paired["yahoo_at"] < paired["fetched_at"]
        assert stores.newest_paired_sweep_row("MSFT") is None

    def test_absent_and_non_finite_dump_figures_are_null_and_a_corrupt_dump_is_unpaired(self, monkeypatch, tmp_path):
        universe("AAPL", "BAD")
        (tmp_path / "AAPL.json").write_text(json.dumps({"quoteType": "EQUITY", "trailingPE": "Infinity"}))
        (tmp_path / "BAD.json").write_text("{not json")
        serve(monkeypatch, listing("AAPL", "BAD"))
        assert fundamentals_sweep.run_sweep()["paired"] == 1
        assert set(stores.newest_paired_sweep_row("AAPL")["yahoo"].values()) == {None}

    def test_a_second_sweep_on_a_day_replaces_the_row(self, monkeypatch, tmp_path):
        universe("AAPL")
        path = dump(tmp_path, "AAPL")
        serve(monkeypatch, listing("AAPL"), listing("AAPL", values={**SAMPLE, "P/E": "40.00"}))
        fundamentals_sweep.run_sweep()
        path.unlink()
        fundamentals_sweep.run_sweep()
        (row,) = stored().values()
        assert json.loads(row["payload_json"])["P/E"] == 40.0 and row["yahoo_json"] is None and row["yahoo_at"] is None

    def test_nothing_else_is_written(self, monkeypatch, tmp_path):
        universe("AAPL")
        dump(tmp_path, "AAPL")
        serve(monkeypatch, listing("AAPL"))

        def others():
            conn = get_connection()
            try:
                return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()] for t in ("stock_signals", "fundamentals_snapshots")}
            finally:
                conn.close()

        before = others()
        fundamentals_sweep.run_sweep()
        assert others() == before

    def test_a_stopped_sweep_keeps_what_it_read(self, monkeypatch):
        universe("AA", "BA")
        serve(monkeypatch, listing(*tickers("A"), total=40), requests.Timeout("slow"))
        assert fundamentals_sweep.run_sweep() == {**NO_STATEMENTS, "pages": 1, "stored": 1, "paired": 0, "stopped": "request failed (Timeout)", "complete": False}
        assert set(stored()) == {("AA", today())}

    def test_a_storage_error_is_not_reported_as_a_changed_page(self, monkeypatch):
        universe("AAPL")
        serve(monkeypatch, listing("AAPL"))

        def broken(rows):
            raise ValueError("boom")

        monkeypatch.setattr(fundamentals_sweep, "save_sweep_rows", broken)
        with pytest.raises(ValueError, match="boom"):
            fundamentals_sweep.run_sweep()

    def test_finviz_off_or_no_universe_asks_nothing(self, monkeypatch):
        calls = serve(monkeypatch)
        universe("VOD.L")
        assert fundamentals_sweep.run_sweep()["stopped"] == "no US tickers in the universe"
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        assert fundamentals_sweep.run_sweep()["stopped"] == "disabled"
        assert calls == []


def test_the_newest_row_is_bounded_by_age():
    day = lambda age: (datetime.now(timezone.utc).date() - timedelta(days=age)).isoformat()
    stores.save_sweep_rows([("ZZZ", day(age), "2026-12-01 00:00:00", {"P/E": age}, yahoo, None) for age, yahoo in ((20, {"roe": 1}), (9, None))])
    assert stores.newest_sweep_row("ZZZ", 10)["payload"] == {"P/E": 9}
    assert stores.newest_sweep_row("ZZZ", 8) is None
    assert stores.newest_paired_sweep_row("ZZZ")["swept_on"] == day(20)


def statement(rows):
    return json.dumps({"currency": "USD", "data": rows})


def bank(**rows):
    return statement({
        "Period End Date": ["9/30/2026", "6/30/2026"],
        "Net Interest Income After Loan Loss Provision": ["12,345", "-"],
        "Non-Interest Income": ["1,000.5", "900"],
        "Total Revenue": ["20,000", "-"],
        "Net Income": ["300", "-"],
        "Consolidated Net Income": ["", "-250"],
        "EPS (Diluted)": ["1.25", "-"],
        **rows,
    })


TOTAL_ONLY = statement({"Period End Date": ["9/30/2026"], "Total Revenue": ["500"]})
BALANCE = statement({
    "Period End Date": ["9/30/2026", "6/30/2026"],
    "Short Term Debt Incl. Current Port. of LT Debt": ["1,000", "-"],
    "Long Term Debt": ["2,000", "1,900"],
    "Total Equity": ["5,000", "4,800"],
})


def asked(calls):
    return [(parse_qs(urlsplit(u).query)["t"][0], parse_qs(urlsplit(u).query)["s"][0]) for u in calls]


def blocked():
    return requests.HTTPError("429", response=type("R", (), {"status_code": 429})())


class TestQuarterlyStatements:
    def test_two_quarterly_requests_and_plain_usd(self, monkeypatch):
        calls = serve(monkeypatch, bank(), BALANCE)
        read = finviz.quarterly_statements("BAC")
        assert read.stopped is None
        assert read.statements == {
            "income": [
                {"period_end": "2026-09-30", "bank_revenue": 13345500000.0, "total_revenue": 20000000000.0, "net_income": 300000000.0, "consolidated_net_income": None,
                 "eps_diluted": 1.25},
                {"period_end": "2026-06-30", "bank_revenue": None, "total_revenue": None, "net_income": None, "consolidated_net_income": -250000000.0,
                 "eps_diluted": None},
            ],
            "balance": [
                {"period_end": "2026-09-30", "short_term_debt": 1e9, "long_term_debt": 2e9, "total_equity": 5e9, "minority_interest": None},
                {"period_end": "2026-06-30", "short_term_debt": None, "long_term_debt": 1.9e9, "total_equity": 4.8e9, "minority_interest": None},
            ],
        }
        assert asked(calls) == [("BAC", "IQ"), ("BAC", "BQ")] and {urlsplit(u).path for u in calls} == {"/api/statement"}

    def test_only_the_eight_newest_quarters(self, monkeypatch):
        long = statement({"Period End Date": ["9/30/2026"] * 10, "Total Equity": ["1"] * 10})
        serve(monkeypatch, long, long)
        assert [len(q) for q in finviz.quarterly_statements("BAC").statements.values()] == [8, 8]

    @pytest.mark.parametrize("blank", ["", "-", None])
    def test_a_column_without_a_date_is_left_out(self, monkeypatch, blank):
        answer = statement({"Period End Date": ["9/30/2026", blank], "Total Equity": ["1", "2"]})
        serve(monkeypatch, answer, answer)
        assert [q["period_end"] for q in finviz.quarterly_statements("BAC").statements["balance"]] == ["2026-09-30"]

    def test_without_the_bank_rows_there_is_no_bank_revenue(self, monkeypatch):
        serve(monkeypatch, TOTAL_ONLY, BALANCE)
        (quarter,) = finviz.quarterly_statements("SCHW").statements["income"]
        assert quarter["bank_revenue"] is None and quarter["total_revenue"] == 5e8

    @pytest.mark.parametrize("answer", ["<html></html>", json.dumps({"error": "x"}), statement({}), bank(**{"Period End Date": ["soon", "-"]})])
    def test_an_unreadable_answer_is_not_a_stop(self, monkeypatch, answer):
        calls = serve(monkeypatch, answer)
        assert finviz.quarterly_statements("BAC") == (None, None) and len(calls) == 1

    def test_an_unreadable_balance_sheet_gives_nothing(self, monkeypatch):
        serve(monkeypatch, bank(), "not json")
        assert finviz.quarterly_statements("BAC") == (None, None)

    @pytest.mark.parametrize("failure, reason", [
        (requests.Timeout("slow"), "request failed (Timeout)"),
        (requests.HTTPError("429", response=type("R", (), {"status_code": 429})()), "request failed (blocked)"),
    ])
    def test_a_failed_request_is_a_stop(self, monkeypatch, failure, reason):
        serve(monkeypatch, failure)
        assert finviz.quarterly_statements("BAC") == (None, reason)


def financial(tmp_path, *names):
    for ticker in names:
        dump(tmp_path, ticker, sector="Financial Services")


class TestStatementsInTheSweep:
    def test_only_swept_companies_with_a_dump_of_any_age(self, monkeypatch, tmp_path):
        universe("BAC", "NODUMP", "SCHW", "WFC")
        for ticker in ("BAC", "SCHW", "WFC", "NOTSWEPT"):
            dump(tmp_path, ticker, age_days=100, sector="Financial Services")
        calls = serve(monkeypatch, listing("BAC", "NODUMP", "SCHW", "WFC"), "not json", TOTAL_ONLY, BALANCE, bank(), BALANCE)
        counts = fundamentals_sweep.run_sweep()
        assert (counts["statements"], counts["statements_no_split"], counts["statements_failed"]) == (2, 1, 1)
        assert counts["complete"] and asked(calls[1:]) == [("BAC", "IQ"), ("SCHW", "IQ"), ("SCHW", "BQ"), ("WFC", "IQ"), ("WFC", "BQ")]
        assert stores.newest_statement_row("BAC", 1) is None
        assert set(stores.newest_statement_row("WFC", 1)["statement"]) == {"income", "balance"}

    def test_financial_first_then_the_largest_gap_then_the_unpaired(self, monkeypatch, tmp_path):
        names = ("AGREE", "BANK", "BIG", "EPSGAP", "NEW", "ROEGAP", "SMALL")
        universe(*names)
        same = {"debtToEquity": 154.0, "returnOnEquity": 1.519}
        dump(tmp_path, "AGREE", **same)
        dump(tmp_path, "BANK", sector="Financial Services", **same)
        dump(tmp_path, "BIG", debtToEquity=50.0, returnOnEquity=1.519)
        dump(tmp_path, "EPSGAP", trailingEps=4.0, **same)
        dump(tmp_path, "NEW", age_days=30)
        dump(tmp_path, "ROEGAP", debtToEquity=154.0, returnOnEquity=1.0)
        dump(tmp_path, "SMALL", debtToEquity=140.0, returnOnEquity=1.519)
        calls = serve(monkeypatch, listing(*names), *[TOTAL_ONLY, BALANCE] * 6)
        counts = fundamentals_sweep.run_sweep()
        assert [t for t, kind in asked(calls[1:]) if kind == "IQ"] == ["BANK", "BIG", "EPSGAP", "ROEGAP", "SMALL", "NEW"]
        assert (counts["statements"], counts["statements_no_split"]) == (6, 1)

    def test_the_limit_leaves_the_rest_and_fresh_statements_are_not_read_again(self, monkeypatch, tmp_path):
        monkeypatch.setattr(fundamentals_sweep, "FUNDAMENTALS_SWEEP_STATEMENT_COMPANIES", 1)
        universe("BAC", "WFC")
        financial(tmp_path, "BAC", "WFC")
        page = listing("BAC", "WFC")
        calls = serve(monkeypatch, page, bank(), BALANCE, page, bank(), BALANCE, page)
        first, second, third = (fundamentals_sweep.run_sweep() for _ in range(3))
        assert (first["statements"], first["statements_left_out"]) == (1, 1)
        assert (second["statements"], second["statements_left_out"]) == (1, 0)
        assert (third["statements"], third["statements_left_out"]) == (0, 0)
        assert [t for t, kind in (asked([u])[0] for u in calls if "statement" in u) if kind == "IQ"] == ["BAC", "WFC"]

    @pytest.mark.parametrize("age, read_again", [(5, False), (6, True)])
    def test_statements_under_six_days_old_are_fresh(self, tmp_path, age, read_again):
        financial(tmp_path, "BAC")
        day = (datetime.now(timezone.utc).date() - timedelta(days=age)).isoformat()
        stores.save_sweep_rows([("BAC", day, "2026-12-01 00:00:00", {}, None, None)])
        stores.save_sweep_statement("BAC", day, {"income": [], "balance": []})
        assert fundamentals_sweep._statement_companies(["BAC"]) == (["BAC"] if read_again else [])

    def test_a_block_stops_everything_and_keeps_what_is_stored(self, monkeypatch, tmp_path):
        universe("BAC", "JPM", "WFC")
        financial(tmp_path, "BAC", "JPM", "WFC")
        calls = serve(monkeypatch, listing("BAC", "JPM", "WFC"), bank(), BALANCE, blocked())
        counts = fundamentals_sweep.run_sweep()
        assert (counts["stopped"], counts["complete"], counts["statements"]) == ("request failed (blocked)", False, 1)
        assert len(calls) == 4 and len(stored()) == 3 and stores.newest_statement_row("BAC", 1)
        assert fundamentals_sweep.trouble(counts)
        assert fundamentals_sweep.summary(counts).startswith("Weekly US Fundamentals stopped early: Finviz refused the requests. 3 US companies stored")

    def test_a_stopped_list_reads_no_statement(self, monkeypatch, tmp_path):
        universe("AA")
        financial(tmp_path, "AA")
        calls = serve(monkeypatch, listing(*tickers("A"), total=40), requests.Timeout("slow"))
        fundamentals_sweep.run_sweep()
        assert len(calls) == 2

    def test_a_second_sweep_on_a_day_keeps_the_statement(self, monkeypatch, tmp_path):
        universe("BAC")
        financial(tmp_path, "BAC")
        serve(monkeypatch, listing("BAC"), bank(), BALANCE, listing("BAC"))
        fundamentals_sweep.run_sweep()
        fundamentals_sweep.run_sweep()
        assert len(stores.newest_statement_row("BAC", 1)["statement"]["income"]) == 2


class TestSummary:
    COUNTS = {"pages": 2, "stored": 30, "paired": 4, "statements": 3, "statements_no_split": 2, "statements_failed": 1, "statements_left_out": 0, "stopped": None, "complete": True,
              "gaps": {"figures": 21, "pairs": 40, "rejected": 3, "held_out": 0, "new_over": []}}

    def test_a_complete_run(self):
        assert not fundamentals_sweep.trouble(self.COUNTS)
        assert fundamentals_sweep.summary(self.COUNTS) == (
            "Weekly US Fundamentals: 30 US companies stored (4 with Yahoo figures of the same days); quarterly statements read for "
            "3 companies (2 financial ones without bank figures), 1 not readable, 0 left for a later run. Definitions checked for 21 figures on 40 companies; none newly further from Yahoo than recorded.")

    def test_nothing_stored_says_why(self):
        counts = {**self.COUNTS, "stored": 0, "stopped": "disabled", "complete": False}
        assert fundamentals_sweep.trouble(counts)
        assert fundamentals_sweep.summary(counts) == "Weekly US Fundamentals stored nothing: Finviz is switched off."

    def test_a_figure_newly_further_from_yahoo_is_a_problem(self):
        counts = {**self.COUNTS, "gaps": {**self.COUNTS["gaps"], "new_over": ["ROE (Finviz as it is, companies)"]}}
        assert fundamentals_sweep.trouble(counts)
        assert "further from Yahoo than recorded: ROE (Finviz as it is, companies)." in fundamentals_sweep.summary(counts)

    def test_a_failed_measurement_keeps_the_stored_companies(self, monkeypatch):
        universe("AA")
        serve(monkeypatch, listing("AA"))
        monkeypatch.setattr(fundamentals_sweep.figure_gaps, "measure", lambda day: 1 / 0)
        counts = fundamentals_sweep.run_sweep()
        assert counts["stored"] == 1 and counts["gaps"] is None and fundamentals_sweep.trouble(counts)
        assert "could not be checked" in fundamentals_sweep.summary(counts)

    def test_every_statement_unreadable_is_a_problem(self):
        assert fundamentals_sweep.trouble({**self.COUNTS, "statements": 0, "statements_no_split": 0})


class TestJob:
    @pytest.mark.parametrize("counts, kind", [(TestSummary.COUNTS, "Success"), ({**TestSummary.COUNTS, "complete": False, "stopped": "finviz busy"}, "Warning")])
    def test_the_runner_reports_the_result(self, counts, kind):
        with patch.object(scheduler_jobs, "run_child_job", return_value=counts) as child, patch.object(scheduler_jobs, "log_sched_notification") as notify, \
                patch.object(scheduler_jobs, "record_job_run") as recorded:
            scheduler_jobs.run_weekly_us_fundamentals_job()
        child.assert_called_once_with("weekly_us_fundamentals")
        notify.assert_called_once_with(kind, fundamentals_sweep.summary(counts))
        recorded.assert_called_once_with("weekly_us_fundamentals_job")

    def test_a_failure_gives_a_fixed_text(self):
        with patch.object(scheduler_jobs, "run_child_job", side_effect=RuntimeError("secret detail")), \
                patch.object(scheduler_jobs, "log_sched_notification") as notify, patch.object(scheduler_jobs, "record_job_run"):
            scheduler_jobs.run_weekly_us_fundamentals_job()
        (kind, text), _ = notify.call_args
        assert kind == "Error" and "secret" not in text

    @pytest.mark.parametrize("enabled, finviz_on, expected", [(True, True, True), (False, True, False), (True, False, False)])
    def test_scheduled_only_while_on(self, enabled, finviz_on, expected):
        config = {"SCHEDULING": {"WEEKLY_US_FUNDAMENTALS": {"ENABLED": enabled}}, "DATA_SOURCES": {"finviz": {"enabled": finviz_on}}}
        assert weekly_us_fundamentals_scheduled(config) is expected

    def test_run_now_is_refused_while_finviz_is_off(self, client, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "enabled": False}}})
        response = client.post("/api/data-sources/weekly-fundamentals/run")
        assert response.status_code == 409 and response.json()["message"] == "Finviz is switched off."

    def test_settings_show_the_panel_and_keep_the_schedule(self, client, step_up_headers):
        page = client.get("/settings").text
        for needle in ("WEEKLY_US_FUNDAMENTALS_ENABLED", "WEEKLY_US_FUNDAMENTALS_TIME", "weekly-us-fundamentals-run"):
            assert needle in page
        block = {"ENABLED": False, "DAYS": ["sat"], "TIME": "18:30"}
        before = _config.load_config()["SCHEDULING"]["WEEKLY_US_FUNDAMENTALS"]
        try:
            response = client.post("/api/settings", json={"SCHEDULING": {"WEEKLY_US_FUNDAMENTALS": block}}, headers=step_up_headers)
            assert response.status_code == 200 and _config.load_config()["SCHEDULING"]["WEEKLY_US_FUNDAMENTALS"] == block
        finally:
            client.post("/api/settings", json={"SCHEDULING": {"WEEKLY_US_FUNDAMENTALS": before}}, headers=step_up_headers)


def test_pruning_keeps_the_newest_paired_row():
    day = lambda age: (datetime.now(timezone.utc).date() - timedelta(days=age)).isoformat()
    stores.save_sweep_rows([("ZZZ", day(age), "2025-01-01 00:00:00", {}, yahoo, None)
                            for age, yahoo in ((600, {"roe": 1}), (500, {"roe": 2}), (450, None), (10, None))])
    MaintenanceEngine().prune_fundamentals_sweep()
    assert sorted(swept_on for _, swept_on in stored()) == [day(500), day(10)]
