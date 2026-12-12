"""Stock Detail Expectations & Reverse DCF panel context and page rendering."""
import pytest

from db import database as db
from pages.page_data_stock_panels import reverse_dcf_panel

pytestmark = pytest.mark.restore_tables("reverse_dcf", "reverse_dcf_shadow")

_OK_ROW = {
    "ticker": "ZZDCF1", "computed_at": "2026-11-28 02:00:00", "status": "ok", "na_reason": None,
    "implied_fcf_cagr": 0.0864, "historical_cagr": 0.05, "anchor_type": "fcf_cagr", "expectation_gap": 0.0364,
    "verdict": "Stretched", "discount_rate": 0.09, "terminal_growth": 0.025, "risk_free": 0.043,
    "risk_free_source": "TNX_BASELINE", "beta": 1.1, "fcf_base": 1.0e9, "fcf_base_type": "ttm",
    "market_cap": 2.0e10, "enterprise_value": 2.1e10, "currency": "USD", "implied_revenue_cagr": None,
    "revenue_status": None, "target_margin": None, "target_margin_source": None, "current_margin": None,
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
    assert panel["gap"] == "+3.6 pp"
    assert panel["anchor_label"] == "FCF CAGR"
    assert panel["verdict_class"] == "dcf-verdict-stretched"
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
    _insert(ticker="ZZDCF2", historical_cagr=None, anchor_type=None, expectation_gap=None, verdict=None, beta=None)
    panel = reverse_dcf_panel("ZZDCF2")
    assert panel["historical"] == "N/A"
    assert panel["gap"] == "N/A"
    assert panel["beta"] == "N/A"
    assert panel["anchor_label"] is None
    assert panel["verdict_class"] == ""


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
        assert "reverse_dcf.js" in resp.text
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


def _insert_shadow(**overrides):
    row = {
        "ticker": "ZZDCF1", "computed_at": "2026-12-12 02:00:00", "source": "lsedata", "status": "ok", "na_reason": None, "implied_fcf_cagr": 0.0864,
        "historical_cagr": 0.12, "anchor_type": "fcf_cagr", "expectation_gap": -0.0336, "verdict": "Low Hurdle", "fcf_base": 1.0e9,
        "fcf_base_type": "ttm", "currency": "USD", "anchor_years": 10, "anchor_first_period": "2016-12-31", "anchor_last_period": "2025-12-31",
        "live_anchor_years": 4, **overrides,
    }
    conn = db.get_connection()
    try:
        conn.execute(f"INSERT OR REPLACE INTO reverse_dcf_shadow ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        conn.commit()
    finally:
        conn.close()


def test_the_ten_year_line_sits_beside_an_unchanged_live_panel():
    _insert()
    assert reverse_dcf_panel("ZZDCF1")["shadow"] is None
    live = {k: v for k, v in reverse_dcf_panel("ZZDCF1").items() if k not in ("shadow", "chart_html")}
    _insert_shadow()
    panel = reverse_dcf_panel("ZZDCF1")
    assert {k: v for k, v in panel.items() if k not in ("shadow", "chart_html")} == live
    long = panel["shadow"]["long"]
    assert (long["historical"], long["gap"], long["verdict"], long["years"]) == ("12.0%", "-3.4 pp", "Low Hurdle", 10)
    assert (panel["shadow"]["first_year"], panel["shadow"]["last_year"]) == ("2016", "2025")


def test_stock_detail_shows_the_ten_year_line(client):
    _insert()
    _insert_shadow()
    text = client.get("/stock/ZZDCF1").text
    assert "On 10-year history" in text and "Low Hurdle" in text and "2016&ndash;2025" in text


def test_the_comparison_page_shows_both_sides_and_counts_changed_verdicts(client):
    _insert()
    _insert_shadow()
    _insert(ticker="ZZDCF2", status="negative_fcf", verdict=None, historical_cagr=None, anchor_type=None, expectation_gap=None, implied_fcf_cagr=None)
    _insert_shadow(ticker="ZZDCF2", status="negative_fcf", verdict=None, historical_cagr=None, anchor_type=None, expectation_gap=None,
                   implied_fcf_cagr=None, anchor_years=None, anchor_first_period=None, anchor_last_period=None, live_anchor_years=None)
    text = client.get("/data-sources/reverse-dcf-comparison").text
    assert "<strong>1</strong> of 2 verdicts differ" in text
    assert "Stretched" in text and "Low Hurdle" in text and "FCF CAGR, 10 years" in text and "FCF CAGR, 4 years" in text
    assert "Free cash flow is zero or negative" in text


def test_the_comparison_page_explains_an_empty_table(client):
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM reverse_dcf_shadow")
        conn.commit()
    finally:
        conn.close()
    assert "Nothing to compare yet" in client.get("/data-sources/reverse-dcf-comparison").text
