"""Yahoo's analyst estimates: the installed yfinance's raw answer, its parsing into analyst_ratings and eps_quarters, and when Stock Detail fetches them."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from constants import ANALYST_ESTIMATES_REFRESH_DAYS, FUNDAMENTALS_MAX_AGE_DAYS
from data_sources import analyst
from data_sources import yahoo_engine as engine_module
from data_sources.yahoo_engine import YahooEngine
from db import data_source_stores as stores
from db import data_sources as store

pytestmark = pytest.mark.restore_tables("analyst_ratings", "eps_quarters", "earnings_events")

FETCH = "data_sources.yahoo_engine.yahoo_engine.get_analyst_estimates"
TICKER = "ZZEST"


def _epoch(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


def _history(day, actual, estimate, currency="USD"):
    return {"quarter": {"raw": _epoch(day), "fmt": day}, "currency": currency,
            "epsActual": {"raw": actual} if actual is not None else {}, "epsEstimate": {"raw": estimate} if estimate is not None else {}}


def _trend(period, end, avg=None, currency="USD", revenue=None):
    return {"period": period, "endDate": end, "earningsEstimate": {"avg": {"raw": avg} if avg is not None else {}, "earningsCurrency": currency},
            "revenueEstimate": {"avg": {"raw": revenue} if revenue is not None else {}, "revenueCurrency": currency}}


def modules(**changes):
    """AAPL's answer, whose fiscal year ends in September."""
    return {
        "recommendationTrend": {"trend": [{"period": "0m", "strongBuy": 6, "buy": 20, "hold": 12, "sell": 3, "strongSell": 3},
                                          {"period": "-1m", "strongBuy": 1, "buy": 1, "hold": 1, "sell": 1, "strongSell": 1}]},
        "earningsHistory": {"history": [_history("2025-12-31", 2.84, 2.6708), _history("2026-09-30", 2.10, 1.98483)]},
        "earningsTrend": {"trend": [_trend("0q", "2026-12-31", 2.91853, revenue=156576228620), _trend("+1q", "2027-03-31", 2.14766), _trend("0y", "2027-09-30", 9.4)]},
        **changes,
    }


def test_the_installed_yfinance_answers_the_raw_modules():
    """get_analyst_estimates() rests on a private yfinance method, so an upgrade that moves it must fail here."""
    payload = {"quoteSummary": {"result": [modules()], "error": None}}
    boundary = MagicMock()
    boundary.return_value.__enter__.return_value = None
    boundary.return_value.__exit__.return_value = False
    engine = YahooEngine()
    with patch.object(engine_module, "yahoo_connection_boundary", boundary), patch("yfinance.data.YfData.get_raw_json", return_value=payload) as request:
        assert engine.get_analyst_estimates("AAPL") == modules()
        engine.get_analyst_estimates("AAPL")
    request.assert_called_once()
    assert request.call_args.kwargs["params"]["modules"] == "recommendationTrend,earningsTrend,earningsHistory"


@pytest.mark.parametrize("answer", [None, {"quoteSummary": {"result": None}}])
def test_no_answer_is_none_and_not_cached(answer):
    engine = YahooEngine()
    with patch.object(engine_module, "_yahoo_call", return_value=answer) as call:
        assert engine.get_analyst_estimates("AAPL") is None
        assert engine.get_analyst_estimates("AAPL") is None
    assert call.call_count == 2


def test_rows_of_a_full_answer():
    ratings, quarters = analyst.estimate_rows(modules())
    assert ratings == (6, 20, 12, 3, 3)
    assert quarters == [
        ("2025-12-31", "Q1 26", 2.6708, 2.84, "USD", None, None),
        ("2026-09-30", "Q4 26", 1.98483, 2.10, "USD", None, None),
        ("2026-12-31", "Q1 27", 2.91853, None, "USD", 156576228620.0, "USD"),
        ("2027-03-31", "Q2 27", 2.14766, None, "USD", None, "USD"),
    ]


@pytest.mark.parametrize("period_end, year_end, expected", [
    ("2026-01-31", "2027-01-31", "Q4 26"),
    ("2026-10-31", "2027-01-31", "Q3 27"),
    ("2027-02-28", "2027-08-31", "Q2 27"),
    ("2026-12-31", "2026-12-31", "Q4 26"),
    ("2026-11-30", "2026-12-31", None),
    ("2026-12-31", None, None),
])
def test_fiscal_quarter(period_end, year_end, expected):
    assert analyst.fiscal_quarter(period_end, year_end) == expected


def test_a_quarter_already_reported_keeps_its_actual_and_drops_the_old_estimate():
    trend = {"trend": [_trend("0q", "2026-09-30", 1.5), _trend("+1q", "2026-12-31", 2.9)]}
    _, quarters = analyst.estimate_rows(modules(earningsTrend=trend))
    assert [(q[0], q[3]) for q in quarters] == [("2025-12-31", 2.84), ("2026-09-30", 2.10), ("2026-12-31", None)]


def test_estimates_in_another_currency_than_the_reported_eps_are_left_out():
    trend = {"trend": [_trend("0q", "2026-12-31", 90.0, currency="TWD")]}
    assert len(analyst.estimate_rows(modules(earningsTrend=trend))[1]) == 2


def test_a_half_yearly_company_has_ratings_and_no_quarters():
    answer = {"recommendationTrend": {"trend": [{"period": "0m", "strongBuy": 0, "buy": 2, "hold": 1, "sell": 0, "strongSell": 0}]},
              "earningsHistory": {"history": []}, "earningsTrend": {"trend": [_trend("0q", None, revenue=0), _trend("0y", "2027-05-31", 6.1)]}}
    assert analyst.estimate_rows(answer) == ((0, 2, 1, 0, 0), [])


def test_no_coverage_is_stored_as_an_answer():
    with patch(FETCH, return_value={"recommendationTrend": {"trend": [{"period": "0m", "strongBuy": 0, "buy": 0, "hold": 0, "sell": 0, "strongSell": 0}]}}):
        assert analyst.refresh_estimates(TICKER) is True
    stored = stores.analyst_estimates(TICKER)
    assert stored["ratings"] is None and stored["quarters"] == [] and stored["fetched_at"]


def test_a_new_answer_replaces_every_stored_quarter_and_a_failed_call_none():
    with patch(FETCH, return_value=modules()):
        analyst.refresh_estimates(TICKER)
    with patch(FETCH, return_value=None):
        assert analyst.refresh_estimates(TICKER) is None
    assert len(stores.analyst_estimates(TICKER)["quarters"]) == 4
    halved = modules(earningsHistory={"history": [_history("2026-09-30", 1.05, 0.99)]}, earningsTrend={"trend": []})
    with patch(FETCH, return_value=halved):
        analyst.refresh_estimates(TICKER)
    assert [(q["period_end"], q["eps_act"]) for q in stores.analyst_estimates(TICKER)["quarters"]] == [("2026-09-30", 1.05)]


@pytest.mark.parametrize("age_days, queued, shown", [
    (None, True, False), (1, False, True), (ANALYST_ESTIMATES_REFRESH_DAYS + 1, True, True), (FUNDAMENTALS_MAX_AGE_DAYS + 1, True, False)])
def test_the_page_fetches_missing_or_due_estimates_and_hides_old_ones(age_days, queued, shown):
    if age_days is not None:
        stores.save_analyst_estimates(TICKER, store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=age_days)), (1, 1, 1, 1, 1), [])
    with patch("data_sources.analyst.request_cache_refresh", return_value=MagicMock()) as request:
        stored, refreshing = analyst.page_estimates(TICKER)
    assert (stored is not None, refreshing) == (shown, queued)
    assert request.called is queued


def _report(source, report_date, actual=1.1, estimate=1.0):
    stores.save_earnings_events(TICKER, source, store.utc_stamp(datetime.now(timezone.utc)),
                                [(report_date, None, None, None, estimate, actual, None, None, None, "USD")])


@pytest.mark.parametrize("days_old,served", [(0, True), (ANALYST_ESTIMATES_REFRESH_DAYS + 1, True), (FUNDAMENTALS_MAX_AGE_DAYS + 1, False)])
def test_current_estimates_serves_stored_rows_by_age_and_never_fetches(days_old, served):
    seen = store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=days_old))
    stores.save_analyst_estimates(TICKER, seen, (1, 2, 3, 0, 0), [])
    with patch.object(analyst, "request_cache_refresh", side_effect=AssertionError("must not fetch")):
        assert (analyst.current_estimates(TICKER) is not None) is served


def test_current_estimates_of_a_ticker_never_fetched():
    assert analyst.current_estimates(TICKER) is None


def test_other_source_reports_takes_one_source_finviz_first():
    assert analyst.other_source_reports(TICKER, 4) == (None, [])
    _report("lsedata", "2026-08-01")
    assert analyst.other_source_reports(TICKER, 4)[0] == "lsedata"
    _report("finviz", "2026-05-01")
    source, reports = analyst.other_source_reports(TICKER, 4)
    assert source == "finviz" and [r["report_date"] for r in reports] == ["2026-05-01"]


def test_reported_eps_takes_yahoos_newest_reported_quarters():
    _report("finviz", "2026-05-01")
    quarters = [{"period_end": day, "eps_est": 1.0, "eps_act": actual, "currency": "USD"}
                for day, actual in (("2026-03-31", 0.9), ("2026-06-30", 1.1), ("2026-09-30", 1.2), ("2026-12-31", None))]
    source, rows = analyst.reported_eps(TICKER, {"quarters": quarters}, 2)
    assert source == "yahoo" and [r["quarter_end"] for r in rows] == ["2026-09-30", "2026-06-30"]
    assert rows[1]["surprise"] == pytest.approx(0.1)


def test_reported_eps_falls_back_when_yahoo_has_only_estimates():
    estimates = {"quarters": [{"period_end": "2026-12-31", "eps_est": 1.0, "eps_act": None, "currency": "USD"}]}
    assert analyst.reported_eps(TICKER, estimates, 4) == (None, [])
    _report("lsedata", "2026-08-01", actual=0.8)
    source, rows = analyst.reported_eps(TICKER, None, 4)
    assert source == "lsedata"
    assert rows == [{"report_date": "2026-08-01", "eps_est": 1.0, "eps_act": 0.8, "surprise": pytest.approx(-0.2), "currency": "USD"}]
