from unittest.mock import patch

import pandas as pd
import pytest

from data_sources import router
from data_sources.types import Dataset
from data_sources.yahoo import YahooAdapter
from data_sources.yahoo_engine import yahoo_engine

FRAME = pd.DataFrame({"Close": [1.0, 2.0]})


def get(dataset, ticker="VOD.L", **params):
    return router.get(dataset, ticker, purpose="display", **params)


def patched(method, **kwargs):
    return patch.object(yahoo_engine, method, **kwargs)


def test_quote_snapshot_parity_through_the_router():
    snapshot = {"market_state": "REGULAR", "regular_price": 190.5}
    with patched("get_quote_snapshot", return_value=snapshot) as m:
        fetched = router.get(Dataset.QUOTE_SNAPSHOT, "AAPL", purpose="display")
    assert fetched.value is snapshot and fetched.source == "yahoo" and fetched.fetched_at > 0
    m.assert_called_once_with("AAPL")


def test_daily_bars_is_a_one_ticker_daily_history_call():
    with patched("get_price_history", return_value={"VOD.L": FRAME}) as m:
        assert get(Dataset.DAILY_BARS, period="5d", repair=True).value is FRAME
    m.assert_called_once_with(["VOD.L"], period="5d", interval="1d", repair=True)


def test_daily_bars_a_missing_ticker_is_a_failure():
    with patched("get_price_history", return_value={}):
        assert get(Dataset.DAILY_BARS) is None


def test_intraday_bars():
    with patched("get_intraday", return_value={"VOD.L": FRAME}) as m:
        assert get(Dataset.INTRADAY_BARS, period="1d", interval="5m", prepost=True).value is FRAME
    m.assert_called_once_with(["VOD.L"], period="1d", interval="5m", prepost=True)


@pytest.mark.parametrize("dataset, method, value, params, call", [
    (Dataset.INFO, "get_ticker_info", {"sector": "x"}, {}, (("VOD.L",), {})),
    (Dataset.EARNINGS_DATES, "get_earnings_dates", FRAME, {"limit": 4}, (("VOD.L",), {"limit": 4})),
    (Dataset.INSIDER_TX, "get_insider_transactions", FRAME, {}, (("VOD.L",), {})),
    (Dataset.ANALYST_ACTIONS, "get_upgrades_downgrades", FRAME, {}, (("VOD.L",), {})),
    (Dataset.ANALYST_ESTIMATES, "get_analyst_estimates", {"earningsTrend": {}}, {"retry_rate_limit": True}, (("VOD.L",), {"retry_rate_limit": True})),
    (Dataset.OPTIONS_CHAIN, "get_options_chain", (FRAME, FRAME), {"expiry": "2027-01-15"}, (("VOD.L",), {"expiry": "2027-01-15"})),
    (Dataset.NEWS, "get_news", [{"id": "1"}], {}, (("VOD.L",), {})),
])
def test_single_ticker_mappings(dataset, method, value, params, call):
    with patched(method, return_value=value) as m:
        fetched = get(dataset, **params)
    assert fetched.value is value
    assert (m.call_args.args, m.call_args.kwargs) == call


def test_fx_rate_asks_yahoo_itself_never_the_cached_entry_point_that_runs_the_route():
    with patched("fetch_fx_rate", return_value=1.27) as m, patched("get_fx_rate", side_effect=AssertionError("would wait on its own refresh")):
        fetched = router.get(Dataset.FX_RATE, "GBPUSD=X", purpose="store")
    assert (fetched.value, fetched.source) == (1.27, "yahoo")
    m.assert_called_once_with("GBPUSD=X")


def test_statements_returns_the_triple_unchanged():
    triple = (FRAME, None, FRAME)
    with patched("get_annual_financials", return_value=triple):
        assert get(Dataset.STATEMENTS).value is triple


def test_statements_all_none_is_a_failure():
    with patched("get_annual_financials", return_value=(None, None, None)):
        assert get(Dataset.STATEMENTS) is None


@pytest.mark.parametrize("dataset, method", [
    (Dataset.QUOTE_SNAPSHOT, "get_quote_snapshot"), (Dataset.INFO, "get_ticker_info"),
    (Dataset.EARNINGS_DATES, "get_earnings_dates"), (Dataset.INSIDER_TX, "get_insider_transactions"),
    (Dataset.ANALYST_ACTIONS, "get_upgrades_downgrades"), (Dataset.ANALYST_ESTIMATES, "get_analyst_estimates"), (Dataset.NEWS, "get_news"),
])
def test_none_from_the_engine_is_a_failure(dataset, method):
    with patched(method, return_value=None):
        assert get(dataset) is None


def test_an_empty_value_is_an_answer():
    with patched("get_news", return_value=[]):
        assert get(Dataset.NEWS).value == []


def test_bulk_daily_bars_is_one_engine_call():
    with patched("get_price_history", return_value={"AAA.L": FRAME, "BBB.L": FRAME}) as m:
        got = router.get_many(Dataset.DAILY_BARS, ["AAA.L", "BBB.L"], purpose="store", period="1y")
    assert set(got) == {"AAA.L", "BBB.L"} and got["AAA.L"].value is FRAME
    m.assert_called_once_with(["AAA.L", "BBB.L"], period="1y", interval="1d")


def test_bulk_intraday_misses_are_not_retried_on_the_same_source():
    with patched("get_intraday", return_value={"AAA.L": FRAME}) as m:
        got = router.get_many(Dataset.INTRADAY_BARS, ["AAA.L", "BBB.L"], purpose="store")
    assert set(got) == {"AAA.L"}
    m.assert_called_once()


def test_the_adapter_is_always_available():
    assert YahooAdapter().unavailable() is None
