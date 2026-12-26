"""The Risk-Based Position Sizing cells of the Portfolio page and the Watchlist columns route, on hand-worked figures."""
import re
import time

import pytest

from config import load_config
from db.account_store import add_watchlist_item, get_watchlist_account
from db.database import get_connection

pytestmark = [pytest.mark.pages, pytest.mark.restore_tables(
    "accounts", "account_transactions", "watchlist_items", "watchlist_target_changes", "stock_signals", "quant_signals",
    "market_pulse_cache", "system_notifications")]

_KEYS = ("position_value", "shares", "stop_price", "risk_amount")
# 9,500 cash and 50 shares at 1,000p make 10,000; 0.2% risk over a 2% stop is 1,000, of which 500 is held.
_EXPECTED = ["£500.00", "50", "£9.80", "£20.00"]


@pytest.fixture
def account():
    conn = get_connection()
    try:
        account_id = conn.execute(
            "INSERT INTO accounts (name, account_type, currency, initial_cash) VALUES ('Sizing Columns', 'Trading', 'GBP', 9500)").lastrowid
        conn.execute(
            "INSERT INTO account_transactions (account_id, txn_type, ticker, quantity, unit_price, currency, exchange_rate, txn_date, update_cash) "
            "VALUES (?, 'Buy', 'ZZSZCOL.L', 50, 10, 'GBP', 1, '2026-01-05', 0)", (account_id,))
        conn.execute("INSERT INTO stock_signals (ticker, current_price, currency, quote_type) VALUES ('ZZSZCOL.L', 1000, 'GBp', 'EQUITY')")
        conn.execute("INSERT INTO quant_signals (ticker, date, atr_pct) VALUES ('ZZSZCOL.L', '2026-01-06', 0.01)")
        conn.commit()
    finally:
        conn.close()
    add_watchlist_item(get_watchlist_account()["id"], "ZZSZCOL.L", currency="GBp", quote_type="EQUITY")
    return f"acct:{account_id}"


def _portfolio_cells(client, scope):
    html = client.get(f"/portfolio?account_id={scope}").text
    row = next(row for row in html.split("</tr>") if "ZZSZCOL.L" in row and 'data-col-key="position_value"' in row)
    return [re.search(rf'<td data-col-key="{key}"[^>]*>(.*?)</td>', row, re.S).group(1) for key in _KEYS]


def test_the_portfolio_page_fills_the_sizing_cells_of_the_chosen_account(client, account):
    cells = _portfolio_cells(client, account)
    assert [re.sub(r"<[^>]+>", "", cell) for cell in cells] == _EXPECTED
    assert all("Sizing Columns. Decided by: risk per position." in cell for cell in cells)


def test_the_portfolio_page_of_all_accounts_gives_the_reason_instead(client, account):
    for cell in _portfolio_cells(client, "all"):
        assert cell.startswith('<abbr title="Choose an account') and cell.endswith("—</abbr>")


def test_the_watchlist_columns_route_sizes_the_default_account(client, account, monkeypatch):
    config = load_config()
    config = {**config, "POSITION_SIZING": {**config["POSITION_SIZING"], "DEFAULT_ACCOUNT": account}}
    monkeypatch.setattr("pages.page_data_portfolio.load_config", lambda: config)

    body = client.get(f"/api/watchlist/columns?keys={','.join(_KEYS)}").json()

    cells = {cell["key"]: cell for cell in body["rows"]["ZZSZCOL.L"]}
    assert [cells[key]["display"] for key in _KEYS] == _EXPECTED
    assert all(cells[key]["na_reason"] is None and cells[key]["note"].startswith("Sizing Columns.") for key in _KEYS)


def test_the_watchlist_sizes_at_the_live_price_that_the_other_pages_use(client, account, monkeypatch):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO market_pulse_cache (ticker, price, last_updated) VALUES ('ZZSZCOL.L', 800, ?)", (time.time(),))
        conn.commit()
    finally:
        conn.close()
    config = load_config()
    config = {**config, "POSITION_SIZING": {**config["POSITION_SIZING"], "DEFAULT_ACCOUNT": account}}
    monkeypatch.setattr("pages.page_data_portfolio.load_config", lambda: config)

    cells = client.get(f"/api/watchlist/columns?keys={','.join(_KEYS)}").json()["rows"]["ZZSZCOL.L"]

    # 800p is more than one 2% stop below the average cost of 1,000p, so nothing more is suggested.
    amount = next(cell for cell in cells if cell["key"] == "position_value")
    assert amount["display"] == "£0.00" and "price below your average cost" in amount["note"]
    assert re.sub(r"<[^>]+>", "", _portfolio_cells(client, account)[0]) == "£0.00"
