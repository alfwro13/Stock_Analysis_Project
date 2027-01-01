"""Market cap is shown in the quote currency and the statement figures in the company's reporting
currency, for a London share quoted in pence that reports in dollars."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import config
from db.database import get_connection
from helpers import table_columns_helpers as tch
from pages.page_data_portfolio import watchlist_column_cells
from pages.page_data_signal_rows import fetch_watchlist_signal_rows

pytestmark = [pytest.mark.restore_tables("stock_signals", "reverse_dcf"), pytest.mark.usefixtures("offline_yahoo"), pytest.mark.pages]

_KEYS = ("market_cap", "free_cash_flow", "operating_cash_flow")


_STATEMENT = {"fetched_at": "2026-06-30 00:00:00", "quarter": None, "as_of": "2026-06-30",
              "free_cash_flow": 3e8, "operating_cash_flow": 4e8, "capital_expenditure": -1e8, "stock_compensation": None}


def _seed(ticker, reporting_currency=None, currency="GBp"):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, market_cap, free_cash_flow, operating_cash_flow) "
            "VALUES (?, 500, ?, 'EQUITY', 2.5e9, 3e8, 4e8)",
            (ticker, currency),
        )
        if reporting_currency:
            conn.execute(
                "INSERT OR REPLACE INTO reverse_dcf (ticker, computed_at, status, currency) VALUES (?, '2031-01-02 00:00:00', 'insufficient_data', ?)",
                (ticker, reporting_currency),
            )
        conn.commit()
    finally:
        conn.close()


def _displayed(ticker):
    db_rows, _ = fetch_watchlist_signal_rows("SPY", [ticker])
    columns = [col for col in tch.columns_for_page("watchlist") if col["key"] in _KEYS]
    return {cell["key"]: cell["display"] for cell in watchlist_column_cells(db_rows, [ticker], columns)[ticker]}


def test_columns_use_the_reporting_currency_for_cash_flows():
    _seed("ZZCUR1.L", reporting_currency="USD")
    assert _displayed("ZZCUR1.L") == {"market_cap": "£2.50B", "free_cash_flow": "$300.0M", "operating_cash_flow": "$400.0M"}


def test_columns_show_bare_cash_flows_without_a_reverse_dcf_row():
    _seed("ZZCUR2.L")
    assert _displayed("ZZCUR2.L") == {"market_cap": "£2.50B", "free_cash_flow": "300.0M", "operating_cash_flow": "400.0M"}


def test_stock_detail_uses_both_currencies(client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDAMENTALS_DIR", tmp_path)
    (tmp_path / "ZZCUR3.L.json").write_text(json.dumps({
        "marketCap": 2.5e9, "currency": "GBp", "financialCurrency": "USD",
        "trailingCashFlowStatement": _STATEMENT, "operatingCashflow": 4e8, "totalDebt": 9e8, "totalCash": 2e8,
    }))
    _seed("ZZCUR3.L")

    text = client.get("/stock/ZZCUR3.L").text

    for label, shown in (
        ("Market Cap:", "£2.50B"), ("Operating Cash Flow:", "$400.0M"), ("Free Cash Flow:", "$300.0M"),
        ("Total Debt:", "$900.0M"), ("Total Cash:", "$200.0M"), ("Net Cash:", "-$700.0M"),
    ):
        assert label in text, label
        row = text.split(label, 1)[1].split('<div class="data-row">', 1)[0]
        assert shown in row, (label, shown)


def test_stock_detail_takes_the_quote_currency_when_the_dump_names_no_reporting_currency(client, tmp_path, monkeypatch):
    """The Reverse DCF behind the columns falls back the same way, so both show the same figure alike."""
    monkeypatch.setattr(config, "FUNDAMENTALS_DIR", tmp_path)
    (tmp_path / "ZZCUR5.L.json").write_text(json.dumps({"marketCap": 2.5e9, "currency": "GBp", "trailingCashFlowStatement": _STATEMENT, "operatingCashflow": 4e8}))
    _seed("ZZCUR5.L")

    text = client.get("/stock/ZZCUR5.L").text

    assert "£300.0M" in text.split("Free Cash Flow:", 1)[1].split('<div class="data-row">', 1)[0]


@pytest.mark.parametrize("currency, shown, row_currency", [
    ("GBp", "£5.00", "GBp"), ("USD", "$500.00", "USD"), ("KRW", "500.00 KRW", "KRW"), (None, "500.00", ""),
])
def test_watchlist_price_never_borrows_the_dollar_sign(client, monkeypatch, currency, shown, row_currency):
    import pages.page_routes_portfolio as routes
    ticker = "ZZCUR4"
    _seed(ticker, currency=currency)
    monkeypatch.setattr(routes, "get_watchlist_tickers", lambda: [ticker])

    text = client.get("/watchlist").text

    cell = text.split(f'id="price-{ticker}"', 1)[1].split(">", 1)[1].split("</span>", 1)[0]
    assert " ".join(cell.split()) == shown
    assert f'data-ticker="{ticker}" data-currency="{row_currency}"' in text


_GARP_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let table = null;
const $ = () => ({ready(fn) { fn(); }, on() { return this; }, DataTable(options) { table = options; return {}; }});
$.fn = {dataTable: {ext: {errMode: '', search: []}}};
const context = {$, window: {}, document: {}, Intl, console};
vm.createContext(context);
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
const render = table.columns.find(column => column.data === 'market_cap').render;
const shown = (value, currency) => render(value, 'display', {currency});
assert.equal(shown(2.5e9, 'USD'), '$2.50B');
assert.equal(shown(2.5e9, 'GBp'), '£2.50B');
assert.equal(shown(2.5e12, 'EUR'), '€2.50T');
assert.equal(shown(2.5e9, 'KRW'), '2.50B KRW');
assert.equal(shown(2.5e6, null), '3M');
assert.ok(!shown(2.5e9, '<img src=x>').includes('<img'));
assert.equal(render(2.5e9, 'sort', {currency: 'KRW'}), 2.5e9);
"""


def test_garp_market_cap_uses_the_row_currency():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    js = Path(__file__).resolve().parents[2] / "static" / "js"
    result = subprocess.run([node, "-e", _GARP_SCRIPT, str(js / "utils.js"), str(js / "garp_tenbaggers.js")], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
