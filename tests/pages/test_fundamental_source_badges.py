"""Stock Detail marks every fundamental that does not come from Yahoo, for shares and funds."""
from unittest.mock import patch

import pytest

from data_sources import provenance
from data_sources.types import Dataset, Fetched
from db.database import get_connection

pytestmark = [pytest.mark.restore_tables("stock_signals", "data_provenance"), pytest.mark.usefixtures("offline_yahoo"), pytest.mark.pages]

BADGE = 'class="badge-source-fallback"><abbr title="Yahoo Finance has no value for this field, so it comes from Finviz.">Finviz</abbr>'


def _seed(ticker, filled=(), **columns):
    conn = get_connection()
    try:
        names = ["ticker", "current_price", "currency", *columns]
        conn.execute(f"INSERT OR REPLACE INTO stock_signals ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", [ticker, 10.0, "USD", *columns.values()])
        provenance.record(conn, Dataset.INFO, ticker, {field: Fetched(value=columns[field], source="finviz", fetched_at=1.0) for field in filled})
        conn.commit()
    finally:
        conn.close()


def _row(text, label):
    assert label in text, label
    return text.split(label, 1)[1].split("</div>", 1)[0]


def test_a_share_marks_only_the_filled_fields(client):
    _seed("ZZBDG1", filled=("beta", "market_cap", "ex_dividend_date"), quote_type="EQUITY", beta=1.4, market_cap=6e9, ex_dividend_date="2031-02-03", roe=0.3)
    text = client.get("/stock/ZZBDG1").text
    for label, shown in (("Beta (Risk):", "1.4"), ("Market Cap:", "$6.00B"), ("Ex-Dividend Date:", "2031-02-03")):
        assert shown in _row(text, label) and BADGE in _row(text, label)
    assert "30.0%" in _row(text, ">ROE:") and BADGE not in _row(text, ">ROE:")


def test_a_fund_shows_fee_beta_and_ex_dividend_date_with_their_source(client):
    _seed("ZZBDG2", filled=("expense_ratio", "beta", "ex_dividend_date"), quote_type="ETF", expense_ratio=0.0008, beta=-3.83, ex_dividend_date="2031-02-03")
    text = client.get("/stock/ZZBDG2").text
    for label, shown in (("Expense Ratio:", "0.08%"), ("Beta (Risk):", "-3.83"), ("Ex-Dividend Date:", "2031-02-03")):
        assert shown in _row(text, label) and BADGE in _row(text, label)


def test_yahoo_values_carry_no_mark(client):
    _seed("ZZBDG3", quote_type="ETF", expense_ratio=0.0, beta=1.0)
    text = client.get("/stock/ZZBDG3").text
    assert "0.0%" in _row(text, "Expense Ratio:") and "it comes from Finviz" not in text


def test_the_yahoo_dump_wins_over_the_stored_market_cap():
    from pages import page_helpers
    with patch.object(page_helpers, "cached_fundamentals_extra", return_value={"market_cap": 5e9, "ex_dividend_date": None}):
        shown = page_helpers._load_fundamentals_extra("ZZBDG4", {"market_cap": 6e9, "ex_dividend_date": "2031-02-03", "currency": "USD"})
    assert shown["market_cap_fmt"] == "$5.00B" and shown["ex_dividend_date_fmt"] == "2031-02-03"
