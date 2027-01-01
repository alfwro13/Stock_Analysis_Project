"""Stock Detail Expectations & Reverse DCF panel context and page rendering."""
import html

import pytest

from config import load_config
from db import database as db
from db.account_store import add_watchlist_item, get_watchlist_account
from helpers import fundamentals_helpers as fh
from pages import page_routes_portfolio
from pages.page_data_stock_panels import reverse_dcf_panel
from visuals.ticker_charts import create_reverse_dcf_chart

pytestmark = pytest.mark.restore_tables("reverse_dcf")

_OK_ROW = {
    "ticker": "ZZDCF1", "computed_at": "2026-11-28 02:00:00", "status": "ok", "na_reason": None,
    "implied_fcf_cagr": 0.0864, "historical_cagr": 0.05, "anchor_type": "fcf_cagr", "expectation_gap": 0.0364,
    "verdict": "Stretched", "discount_rate": 0.09, "terminal_growth": 0.025, "risk_free": 0.043,
    "risk_free_source": "TNX_BASELINE", "beta": 1.1, "fcf_base": 1.0e9, "fcf_base_type": "ttm",
    "market_cap": 2.0e10, "enterprise_value": 2.1e10, "currency": "USD", "implied_revenue_cagr": None,
    "revenue_status": None, "target_margin": None, "target_margin_source": None, "current_margin": None,
    "recent_first_period": "2022-12-31", "recent_last_period": "2025-12-31",
}


def _long_term(gap=-0.02, anchor_type="fcf_cagr", implied=_OK_ROW["implied_fcf_cagr"]):
    return {
        "long_term_cagr": implied - gap, "long_term_anchor_type": anchor_type, "long_term_gap": gap,
        "long_term_verdict": fh.expectation_verdict(implied, gap), "long_term_years": 10,
        "long_term_first_period": "2016-12-31", "long_term_last_period": "2025-12-31",
    }


def _insert(**overrides):
    row = {**_OK_ROW, **overrides}
    columns = ", ".join(row)
    conn = db.get_connection()
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO reverse_dcf ({columns}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
        conn.commit()
    finally:
        conn.close()


def test_panel_without_row_has_no_data():
    assert reverse_dcf_panel("ZZDCFNONE") == {"row": None}


def test_panel_ok_row_builds_display_strings_chart_and_grid():
    _insert()
    panel = reverse_dcf_panel("ZZDCF1")
    assert panel["implied"] == "8.6%"
    assert panel["recent"] == {
        "growth": "+5.0%", "anchor_label": "FCF CAGR", "gap": "+3.6 pp", "verdict": "Stretched",
        "verdict_class": "dcf-verdict-stretched", "years": "2022\u20132025",
    }
    assert panel["long_term"] is None and panel["reading"] is None and panel["reading_text"] is None
    assert panel["long_term_na_reason"] == "it has not been calculated yet"
    assert "Recent FCF CAGR" in panel["chart_html"] and "Long-term" not in panel["chart_html"]
    assert panel["risk_free_source"] == "US 10Y Treasury"
    assert panel["fcf_base_label"] == "TTM"
    assert panel["market_cap"] == "20.00B USD"
    assert panel["chart_html"]
    assert len(panel["sensitivity"]["rows"]) == 3
    bases = [cell["base"] for row in panel["sensitivity"]["rows"] for cell in row["cells"]]
    assert bases.count(True) == 1 and bases[4] is True


@pytest.mark.parametrize("source, label", [("lsedata_UK10Y", "UK 10Y gilt (LSE Data)"), ("lsedata_US10Y", "US 10Y Treasury (LSE Data)")])
def test_panel_names_an_lsedata_risk_free_source(source, label):
    _insert(ticker="ZZDCF3", risk_free_source=source)
    assert reverse_dcf_panel("ZZDCF3")["risk_free_source"] == label


def test_panel_ok_row_without_anchor_and_missing_values_render_na():
    _insert(ticker="ZZDCF2", historical_cagr=None, anchor_type=None, expectation_gap=None, verdict=None, beta=None,
            recent_first_period=None, recent_last_period=None)
    panel = reverse_dcf_panel("ZZDCF2")
    assert panel["beta"] == "N/A"
    assert panel["recent"] == {"growth": "N/A", "anchor_label": None, "gap": "N/A", "verdict": None, "verdict_class": "", "years": None}


def test_panel_not_applicable_row_has_no_chart_or_grid():
    _insert(
        ticker="ZZDCF3", status="not_applicable", na_reason="Not meaningful for banks.", implied_fcf_cagr=None,
        historical_cagr=None, anchor_type=None, expectation_gap=None, verdict=None, discount_rate=None,
        terminal_growth=None, fcf_base=None, fcf_base_type=None,
    )
    panel = reverse_dcf_panel("ZZDCF3")
    assert panel["row"]["na_reason"] == "Not meaningful for banks."
    assert panel["chart_html"] is None
    assert panel["sensitivity"] is None


@pytest.mark.pages
def test_stock_detail_renders_reverse_dcf_panel(client):
    _insert(ticker="ZZDCF4")
    conn = db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price) VALUES ('ZZDCF4', 10.0)")
        conn.commit()
    finally:
        conn.close()
    try:
        resp = client.get("/stock/ZZDCF4")
        assert resp.status_code == 200
        assert 'id="reverse-dcf"' in resp.text
        assert "Implied 10Y FCF Growth" in resp.text
        assert "dcf-verdict-stretched" in resp.text
        assert "Recent trend" in resp.text and "2022\u20132025" in resp.text
        assert "Long-term view not available: it has not been calculated yet." in resp.text
        assert "reverse_dcf.js" in resp.text
        for heading in ("How to read this chart:</span>", "How to read this table:", "How to use this sandbox:"):
            assert heading in resp.text
    finally:
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZDCF4'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_explains_missing_reverse_dcf_row(client):
    conn = db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price) VALUES ('ZZDCF5', 10.0)")
        conn.commit()
    finally:
        conn.close()
    try:
        resp = client.get("/stock/ZZDCF5")
        assert resp.status_code == 200
        assert "nightly Quantamental Analysis Engine" in resp.text
    finally:
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZDCF5'")
            conn.commit()
        finally:
            conn.close()


def test_panel_shows_both_horizons_with_their_year_ranges():
    _insert(**_long_term())
    panel = reverse_dcf_panel("ZZDCF1")
    assert panel["long_term"] == {
        "growth": "+10.6%", "anchor_label": "FCF CAGR", "gap": "-2.0 pp", "verdict": "Reasonable",
        "verdict_class": panel["long_term"]["verdict_class"], "years": "2016\u20132025",
    }
    assert panel["long_term"]["verdict_class"] and panel["recent"]["years"] == "2022\u20132025"
    assert panel["long_term_na_reason"] is None
    assert "Long-term FCF CAGR" in panel["chart_html"] and "Recent FCF CAGR" in panel["chart_html"]


def test_panel_passes_on_the_stored_reason_for_no_long_term_view():
    _insert(long_term_na_reason="LSE Data is off")
    panel = reverse_dcf_panel("ZZDCF1")
    assert panel["long_term"] is None and panel["long_term_na_reason"] == "LSE Data is off"


@pytest.mark.parametrize("overrides, long_term, label, text", [
    ({"implied_fcf_cagr": -0.02}, {"gap": -0.05, "implied": -0.02}, fh.READING_DECLINE, "assumes cash flow will fall"),
    ({"expectation_gap": 0.02}, {"gap": 0.0}, fh.READING_BOTH, "close to or below what the company has delivered"),
    ({"historical_cagr": -0.1, "expectation_gap": 0.1864}, {"gap": -0.02}, fh.READING_RECOVERY,
     "asks for less than the company's long-term pace, but cash flow has been shrinking lately."),
    ({"historical_cagr": 0.01, "expectation_gap": 0.0764}, {"gap": 0.02}, fh.READING_RECOVERY,
     "asks for about the company's long-term pace, but cash flow has fallen short of that pace lately."),
    ({"historical_cagr": 0.01, "expectation_gap": 0.0764, "anchor_type": "revenue_cagr"}, {"gap": -0.02}, fh.READING_RECOVERY,
     "but revenue has fallen short of that pace lately."),
    ({"expectation_gap": -0.01}, {"gap": 0.07}, fh.READING_SURGE, "only its recent record supports that"),
    ({"implied_fcf_cagr": 0.01, "historical_cagr": -0.03, "expectation_gap": 0.04}, {"gap": 0.07, "implied": 0.01}, fh.READING_RECOVERY,
     "but the company's cash flow has been shrinking over the long term and lately."),
    ({"implied_fcf_cagr": 0.01, "historical_cagr": -0.03, "expectation_gap": 0.04}, {"gap": 0.07, "implied": 0.01, "anchor_type": "revenue_cagr"}, fh.READING_RECOVERY,
     "but the company's revenue has been shrinking over the long term and its cash flow lately."),
    ({"implied_fcf_cagr": 0.08, "historical_cagr": -0.03, "expectation_gap": 0.11}, {"gap": 0.12, "implied": 0.08}, fh.READING_NEITHER,
     "but the company's cash flow has been shrinking over the long term and lately."),
    ({"expectation_gap": -0.01}, {"gap": 0.10, "anchor_type": "revenue_cagr"}, fh.READING_SURGE,
     "the company's revenue has been shrinking over the long term, and only its recent record supports the price."),
    ({"implied_fcf_cagr": -0.02, "historical_cagr": -0.10, "expectation_gap": 0.08}, {"gap": -0.05, "implied": -0.02}, fh.READING_DECLINE,
     "by clearly less a year than the company's recent record."),
    ({"implied_fcf_cagr": -0.02, "historical_cagr": -0.05, "expectation_gap": 0.03}, {"gap": -0.05, "implied": -0.02}, fh.READING_DECLINE,
     "whatever the company has delivered."),
    ({"expectation_gap": 0.08}, {"gap": 0.07}, fh.READING_NEITHER, "clearly more growth than the company has delivered"),
    ({"implied_fcf_cagr": 0.2, "expectation_gap": -0.05}, {"gap": -0.05, "implied": 0.2}, fh.READING_NEITHER,
     "needs 20.0% growth a year for ten years"),
], ids=["decline", "both", "recovery-shrinking", "recovery-slower", "recovery-revenue", "surge", "recovery-both-shrinking", "recovery-both-shrinking-mixed", "neither-shrinking", "surge-long-term-shrinking", "decline-slower-than-lately", "decline-like-lately", "neither-gap", "neither-growth"])
def test_panel_reading(overrides, long_term, label, text):
    _insert(**overrides, **_long_term(**long_term))
    panel = reverse_dcf_panel("ZZDCF1")
    assert panel["reading"] == label
    assert text in panel["reading_text"]


@pytest.mark.parametrize("long_term, recent", [(0.12, 0.05), (0.02, 0.15), (None, 0.05)])
def test_chart_label_positions_alternate_in_value_order(monkeypatch, long_term, recent):
    figures = []
    monkeypatch.setattr("plotly.graph_objects.Figure.to_html", lambda self, **kwargs: figures.append(self) or "")
    create_reverse_dcf_chart(0.09, 0.025, None if long_term is None else ("Long-term FCF CAGR", long_term), ("Recent FCF CAGR", recent))
    markers = [trace for trace in figures[0].data if trace.name]
    expected = {"Terminal growth", "Recent FCF CAGR", "Market-implied growth"} | ({"Long-term FCF CAGR"} if long_term else set())
    assert {trace.name for trace in markers} == expected
    values = [trace.x[0] for trace in markers]
    assert values == sorted(values)
    assert [trace.textposition for trace in markers] == ["top center", "bottom center", "top center", "bottom center"][:len(markers)]


@pytest.mark.pages
def test_stock_detail_shows_both_horizons_and_the_reading(client):
    _insert(historical_cagr=-0.1, expectation_gap=0.1864, **_long_term())
    text = html.unescape(client.get("/stock/ZZDCF1").text)
    assert "Long-term" in text and "Recent trend" in text
    assert "2016\u20132025" in text and "2022\u20132025" in text
    assert f"{fh.READING_RECOVERY}:</strong> the price asks for less than the company's long-term pace" in text
    assert "Long-term view not available" not in text


@pytest.mark.pages
@pytest.mark.restore_tables("reverse_dcf", "stock_signals", "watchlist_items", "watchlist_target_changes", "accounts", "account_transactions")
@pytest.mark.parametrize("page", ["watchlist", "portfolio"])
def test_tables_show_the_main_verdict_and_explain_a_fallback(client, page, monkeypatch):
    # The Watchlist sends hidden columns as empty cells, so these three are saved as shown.
    saved = load_config()
    shown = {**saved.get("UI_PREFERENCES", {}), "WATCHLIST_SHOWN_OPTIONAL_COLUMNS": ["dcf_verdict", "expectation_gap", "dcf_reading"]}
    monkeypatch.setattr(page_routes_portfolio, "load_config", lambda: {**saved, "UI_PREFERENCES": shown})
    tickers = ("ZZDCFFALL", "ZZDCFLONG")
    conn = db.get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) VALUES (?, 10.0, 'USD', 'EQUITY')",
            [(t,) for t in tickers],
        )
        conn.commit()
    finally:
        conn.close()
    _insert(ticker="ZZDCFFALL", long_term_na_reason="LSE Data is off")
    _insert(ticker="ZZDCFLONG", historical_cagr=0.0064, expectation_gap=0.08, **_long_term())
    if page == "watchlist":
        account = get_watchlist_account()["id"]
        for ticker in tickers:
            add_watchlist_item(account, ticker, currency="USD", quote_type="EQUITY")
    else:
        account = db.create_account("ZZDcfAccount", "USD", initial_cash=0.0)
        for ticker in tickers:
            db.add_transaction(account, "Buy", "2026-01-05", ticker=ticker, currency="USD", quantity=1, unit_price=10, exchange_rate=1.0)
    body = client.get(f"/{page}").text
    fallback, long_term = (body[body.index(f'data-ticker="{t}"'):].split("</tr>")[0] for t in tickers)
    note = '<abbr title="Recent trend; no long-term view: LSE Data is off.">'
    assert f"{note}Stretched</abbr>" in fallback and f"{note}+3.6 pp</abbr>" in fallback
    assert "Recent trend; no long-term view" not in long_term
    assert "Reasonable" in long_term and "-2.0 pp" in long_term and fh.READING_RECOVERY in long_term
