from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from data_sources.finviz import OptionsPage
from tools.options_engine import fetch_finviz_chain, fetch_front_month_chain, fetch_options_chain


def _chain_df():
    calls = pd.DataFrame({
        "strike": [100.0], "lastPrice": [1.0], "bid": [0.9], "ask": [1.1],
        "volume": [10], "openInterest": [20], "impliedVolatility": [0.5],
    })
    puts = pd.DataFrame({
        "strike": [90.0], "lastPrice": [1.0], "bid": [0.9], "ask": [1.1],
        "volume": [10], "openInterest": [20], "impliedVolatility": [0.4],
    })
    return calls, puts


@patch("tools.options_engine.options.job_chain")
def test_fetch_front_month_chain_names_the_source_of_the_nearest_expiry(job_chain):
    calls, puts = _chain_df()
    job_chain.return_value = SimpleNamespace(expiry="2026-01-01", calls=calls, puts=puts, source="finviz")
    result = fetch_front_month_chain("aapl")
    job_chain.assert_called_once_with("AAPL")
    assert (result["expiration"], result["source"]) == ("2026-01-01", "finviz")
    assert result["calls"][0]["strike"] == 100.0 and result["puts"][0]["strike"] == 90.0


@patch("tools.options_engine.options.job_chain", return_value=None)
def test_fetch_front_month_chain_without_a_chain_returns_error(_job_chain):
    assert "error" in fetch_front_month_chain("AAPL")


@patch("tools.options_engine.yahoo_engine")
def test_fetch_options_chain_fetches_up_to_five_expirations(mock_engine):
    mock_engine.get_options_expirations.return_value = ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01"]
    mock_engine.get_options_chain.return_value = _chain_df()
    mock_engine.get_intraday.return_value = {}
    result = fetch_options_chain("AAPL")
    assert mock_engine.get_options_chain.call_count == 5
    assert len(result["chains"]) == 5 and result["source"] == "yahoo"


@patch("tools.options_engine.finviz.options_page")
@patch("tools.options_engine.yahoo_engine")
def test_the_sandbox_request_never_waits_for_finviz(mock_engine, options_page):
    for expirations, chain in ((None, None), (["2026-01-01"], None)):
        mock_engine.get_options_expirations.return_value = expirations
        mock_engine.get_options_chain.return_value = chain
        with patch("tools.options_engine.options.display_page", return_value=("loading", None)):
            result = fetch_options_chain("AAPL")
        assert result == {"ticker": "AAPL", "source": "finviz", "current_price": 0.0, "expirations": [], "chains": {}}
        with patch("tools.options_engine.options.display_page", return_value=("unavailable", None)):
            assert "error" in fetch_options_chain("AAPL")
    options_page.assert_not_called()


def test_the_finviz_chain_answer_is_json_safe():
    calls, puts = _chain_df()
    calls = calls.assign(delta=0.5, gamma=float("nan"), theta=-0.1, vega=0.2, lastPrice=float("nan"))
    page = OptionsPage("AAPL", 1.0, "2026-01-01", ["2026-01-01"], 100.5, calls, puts.assign(delta=-0.4, gamma=0.1, theta=-0.1, vega=0.2))
    with patch("tools.options_engine.options.display_page", return_value=("ready", page)):
        result = fetch_finviz_chain("AAPL")
    row = result["chain"]["calls"][0]
    assert (result["state"], result["expiry"], result["current_price"]) == ("ready", "2026-01-01", 100.5)
    assert row["delta"] == 0.5 and row["gamma"] is None and row["lastPrice"] == 0


def test_the_finviz_chain_route(client):
    with patch("tools.options_engine.options.display_page", return_value=("loading", None)) as display_page:
        response = client.get("/api/options/finviz-chain/AAPL?expiry=2026-12-18")
    assert response.status_code == 200 and response.json() == {"status": "success", "state": "loading"}
    display_page.assert_called_once_with("AAPL", "2026-12-18")
    assert client.get("/api/options/finviz-chain/AAPL?expiry=tomorrow").status_code == 422
