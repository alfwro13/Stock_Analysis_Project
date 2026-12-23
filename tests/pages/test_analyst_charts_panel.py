"""Stock Detail analyst charts: EPS estimates, analyst ratings and price targets, their sources, empty states and hidden section for funds."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from pages import page_data_stock_panels as panels
from visuals import ticker_charts

pytestmark = [pytest.mark.restore_tables("analyst_ratings", "eps_quarters", "earnings_events", "stock_signals"), pytest.mark.usefixtures("offline_yahoo")]

NOW = datetime.now(timezone.utc)
STAMP = store.utc_stamp(NOW)
QUARTERS = [
    ("2026-06-30", "Q3 26", 1.89, 2.02, "USD", None, None),
    ("2026-09-30", "Q4 26", 1.98, 1.90, "USD", None, None),
    ("2026-12-31", "Q1 27", 2.92, None, "USD", 156.6e9, "USD"),
]
DUMP = {"targetHighPrice": 425.0, "targetMedianPrice": 360.0, "targetLowPrice": 250.0, "numberOfAnalystOpinions": 38}


@pytest.fixture(autouse=True)
def dump(monkeypatch):
    holder = dict(DUMP)
    monkeypatch.setattr(panels, "load_fundamentals_dump", lambda ticker: holder)
    return holder


def _signal(ticker, quote_type="EQUITY", currency="USD"):
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, quote_type, currency) VALUES (?, 341.55, ?, ?)", (ticker, quote_type, currency))
        conn.commit()
    finally:
        conn.close()


def _estimates(ticker, ratings=(6, 20, 12, 3, 3), quarters=QUARTERS):
    stores.save_analyst_estimates(ticker, STAMP, ratings, quarters)


def _report(ticker, day, source="finviz", eps_est=1.0, eps_act=1.1, rev_est=None, rev_act=None, currency="USD"):
    stores.save_earnings_events(ticker, source, STAMP, [(day, None, None, None, eps_est, eps_act, None, rev_est, rev_act, currency)])


def _points(ticker):
    """The points the EPS chart is drawn from, and the panel's chart entry."""
    with patch.object(panels, "create_eps_estimates_chart", return_value="<div></div>") as draw:
        entry = panels.analyst_charts_panel(ticker, {"currency": "USD"}, 341.55)["eps"]
    return (draw.call_args.args if draw.called else None), entry


def test_yahoo_quarters_take_reported_revenue_from_the_report_that_followed():
    _estimates("ZZCH1")
    _report("ZZCH1", "2026-07-30", rev_est=1.2e9, rev_act=1.234e9)
    _report("ZZCH1", "2026-11-02", rev_est=2.2e9, rev_act=2.1e9)
    (points, currency), entry = _points("ZZCH1")
    assert currency == "USD" and entry["source"] == "Yahoo Finance"
    assert [(p["label"], p["estimate"], p["actual"]) for p in points] == [("Q3 26", 1.89, 2.02), ("Q4 26", 1.98, 1.90), ("Q1 27", 2.92, None)]
    assert points[0]["detail"] == ["Quarter ending 30 Jun 2026", "Reported 2026-07-30", "Revenue estimate: 1.20B USD", "Revenue actual: 1.23B USD"]
    assert points[1]["detail"][1] == "Reported 2026-11-02"
    assert points[2]["detail"] == ["Quarter ending 31 Dec 2026", "Revenue estimate: 156.60B USD"]


def test_a_quarter_without_a_stored_report_takes_no_other_quarters_revenue():
    _estimates("ZZCH2")
    _report("ZZCH2", "2026-11-02", rev_act=2.1e9)
    (points, _), _ = _points("ZZCH2")
    assert points[0]["detail"] == ["Quarter ending 30 Jun 2026"]


def test_without_yahoo_quarters_one_stored_source_fills_the_whole_chart():
    _estimates("ZZCH3.L", quarters=[])
    due = (NOW + timedelta(days=20)).date().isoformat()
    _report("ZZCH3.L", "2026-01-13", "lsedata", currency="GBP")
    _report("ZZCH3.L", "2026-07-28", "lsedata", eps_act=1.3, currency="GBP")
    _report("ZZCH3.L", due, "lsedata", eps_est=1.5, eps_act=None, currency="GBP")
    (points, currency), entry = _points("ZZCH3.L")
    assert currency == "GBP" and entry["source"].startswith("LSE Data")
    assert [(p["label"], p["actual"]) for p in points[:2]] == [("Jan 26", 1.1), ("Jul 26", 1.3)]
    assert points[2]["estimate"] == 1.5 and points[2]["actual"] is None and points[2]["detail"] == [f"Report due {due}"]


def test_the_fallback_reads_every_quarter_and_the_next_estimate_from_one_source():
    due = (NOW + timedelta(days=20)).date().isoformat()
    for day in ("2026-01-28", "2026-04-28"):
        _report("ZZCHA", day, "finviz", eps_act=2.0)
        _report("ZZCHA", day, "lsedata", eps_act=7.0)
    _report("ZZCHA", "2026-07-28", "finviz", eps_act=2.1)
    _report("ZZCHA", "2026-07-29", "lsedata", eps_act=7.1)
    _report("ZZCHA", due, "finviz", eps_est=2.2, eps_act=None)
    _report("ZZCHA", due, "lsedata", eps_est=7.2, eps_act=None)
    (points, _), entry = _points("ZZCHA")
    assert entry["source"] == "Finviz"
    assert [(p["estimate"], p["actual"]) for p in points] == [(1.0, 2.0), (1.0, 2.0), (1.0, 2.1), (2.2, None)]


def test_an_lse_data_chart_never_takes_finvizs_next_estimate():
    due = (NOW + timedelta(days=20)).date().isoformat()
    _report("ZZCHB", "2026-07-29", "lsedata", eps_act=7.1)
    _report("ZZCHB", due, "finviz", eps_est=2.2, eps_act=None)
    _report("ZZCHB", due, "lsedata", eps_est=7.2, eps_act=None)
    (points, _), _entry = _points("ZZCHB")
    assert [p["estimate"] for p in points] == [1.0, 7.2]


def test_a_report_published_today_is_drawn_once():
    _report("ZZCHC", NOW.date().isoformat(), "lsedata", eps_act=1.2)
    (points, _), _entry = _points("ZZCHC")
    assert [p["actual"] for p in points] == [1.2]


def test_nothing_stored_draws_nothing(dump):
    dump.clear()
    panel = panels.analyst_charts_panel("ZZCH4", {"currency": "USD"}, 10.0)
    assert [panel[key]["html"] for key in ("eps", "ratings", "targets")] == [None, None, None]


def test_price_targets_need_a_price():
    assert panels.analyst_charts_panel("ZZCH5", {"currency": "USD"}, None)["targets"]["html"] is None


def _figure(create, *args):
    with patch.object(ticker_charts.go.Figure, "to_html", autospec=True, side_effect=lambda fig, **_: fig):
        return create(*args)


def test_eps_chart_marks_a_miss_and_escapes_source_text():
    points = [{"label": "Q1", "detail": ["<img src=x>"], "estimate": 1.0, "actual": 1.0},
              {"label": "Q2", "detail": [], "estimate": 1.0, "actual": 0.9},
              {"label": "Q3", "detail": [], "estimate": None, "actual": 0.5},
              {"label": "Q4", "detail": [], "estimate": 1.2, "actual": None}]
    traces = {t.name: t for t in _figure(ticker_charts.create_eps_estimates_chart, points, "USD").data}
    assert list(traces["Estimate"].x) == [0, 1, 3]
    assert list(traces["Actual"].x) == [0, 2]
    assert list(traces["Actual, below estimate"].x) == [1]
    assert "&lt;img src=x&gt;" in traces["Actual"].hovertext[0]
    assert "Surprise: -10.0%" in traces["Actual, below estimate"].hovertext[0]


def test_ratings_chart_shares():
    fig = _figure(ticker_charts.create_analyst_ratings_chart, {"strong_buy": 6, "buy": 20, "hold": 12, "sell": 3, "strong_sell": 3})
    assert [a.text for a in fig.layout.annotations] == ["59% Favourable", "27% Neutral", "14% Unfavourable"]


@pytest.mark.parametrize("price, targets, row", [
    (341.55, (425, 360, 250), 0.832), (392.5, (425, 360, 250), 1.5), (425, (425, 360, 250), 2), (500, (425, 360, 250), 2.5),
    (149, (220, 219.5, 219), -0.5), (100, (100, 100, 100), 2), (90, (100, 100, 100), -0.5), (110, (120, 100, 100), 1.5)])
def test_price_sits_between_the_evenly_spaced_targets(price, targets, row):
    assert ticker_charts._target_row(price, *targets) == pytest.approx(row, abs=0.001)


def test_pence_targets_are_shown_in_pounds(dump):
    dump.update(targetHighPrice=20633.71, targetMedianPrice=17163.512, targetLowPrice=12581.53)
    with patch.object(ticker_charts.go.Figure, "to_html", autospec=True, side_effect=lambda fig, **_: fig):
        fig = panels.analyst_charts_panel("ZZCH6.L", {"currency": "GBp"}, 13828.0)["targets"]["html"]
    texts = [a.text for a in fig.layout.annotations]
    assert "£206.34" in texts[0] and "+49.2%" in texts[0] and "£138.28" in texts[-1]


@pytest.mark.pages
def test_stock_detail_renders_the_three_charts_and_neither_table(client):
    _signal("ZZCH7")
    _estimates("ZZCH7")
    text = client.get("/stock/ZZCH7").text
    for wrapper in ("eps-estimates-wrapper", "analyst-ratings-wrapper", "price-targets-wrapper"):
        assert text.count(f'id="{wrapper}"') == 1
    assert "44 analyst ratings" in text and "38 analyst targets" in text
    assert 'id="earnings-history"' not in text and 'id="analyst-actions"' not in text


@pytest.mark.pages
@pytest.mark.parametrize("running, message", [(MagicMock(), "The analyst ratings are being fetched from Yahoo Finance."), (None, "No analyst ratings available for this stock.")])
def test_stock_detail_empty_states(client, dump, running, message):
    dump.clear()
    _signal("ZZCH8")
    with patch("data_sources.analyst.request_cache_refresh", return_value=running):
        text = client.get("/stock/ZZCH8").text
    assert message in text and "eps estimates" not in text and "No analyst price targets available" in text
    assert "analyst-ratings-wrapper" not in text


@pytest.mark.pages
def test_stock_detail_has_no_section_for_an_etf(client):
    _signal("ZZCH9", quote_type="ETF")
    with patch("data_sources.analyst.request_cache_refresh") as request:
        text = client.get("/stock/ZZCH9").text
    assert 'id="analyst-charts"' not in text
    request.assert_not_called()
