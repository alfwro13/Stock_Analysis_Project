"""
tests/backtesting/test_strategy_backtest_costs.py — which purchases the Strategy Backtester charges UK stamp duty on

Covers:
  • The order of evidence: the user's answer, fund, duty seen in the ledger, ISIN, company country, FTSE 100 membership
  • The ledger's one fee field holding an FX fee close to 0.5% is not read as stamp duty
  • Answers stored, changed and forgotten over the API
"""

import pytest

from backtesting.strategy_backtest_costs import stamp_duty_status
from db import database as db
from db.database import add_transaction, create_account

pytestmark = [
    pytest.mark.restore_tables("account_transactions", "asset_profiles", "market_universe", "stock_signals", "stamp_duty_answers"),
    pytest.mark.usefixtures("offline_yahoo"),
]

SHARE = "ZZDUTY.L"


def _seed(ticker=SHARE, quote_type="EQUITY", country="United Kingdom", isin=None, membership=None, currency="GBp"):
    conn = db.get_connection()
    conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, quote_type, country) VALUES (?, ?, ?)", (ticker, quote_type, country))
    conn.execute("INSERT OR REPLACE INTO market_universe (ticker, isin, index_membership) VALUES (?, ?, ?)", (ticker, isin, membership))
    conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, 100.0, ?)", (ticker, currency))
    conn.commit()
    conn.close()


def _buy(fee, ticker=SHARE, currency="GBP", unit_price=10.0, **fields):
    add_transaction(create_account("Duty test", "GBP"), "Buy", "2026-05-05", ticker=ticker, currency=currency, quantity=100, unit_price=unit_price, fee=fee, **fields)


def _status(ticker=SHARE):
    return stamp_duty_status([ticker])[ticker]


@pytest.mark.parametrize("seed, charged, assumed", [
    ({}, True, True),
    ({"isin": "GB00B0000001"}, True, True),
    ({"membership": "FTSE100"}, True, False),
    ({"isin": "JE00B0000001"}, False, False),
    ({"country": "Guernsey"}, False, False),
    ({"country": "Bermuda", "isin": "GB00B0000001"}, True, True),
    ({"country": None}, True, True),
    ({"quote_type": "ETF", "country": None}, False, False),
    ({"quote_type": "MUTUALFUND", "isin": "GB00B0000001"}, False, False),
])
def test_stored_facts_decide(seed, charged, assumed):
    _seed(**seed)
    status = _status()
    assert (status["charged"], status["assumed"]) == (charged, assumed)


def test_a_default_benchmark_is_a_fund_even_with_nothing_stored():
    assert _status("SWDA.L")["charged"] is False


def test_a_share_listed_outside_london_is_never_charged():
    _seed("ZZDUTY", currency="USD")
    assert _status("ZZDUTY")["charged"] is False


@pytest.mark.parametrize("buy", [
    {"fee": 5.0},
    {"fee": 5.0, "currency": "GBp", "unit_price": 1000.0, "fee_currency": "GBP", "price_in_pence": True},
    {"fee": 500.0, "currency": "GBp", "unit_price": 1000.0, "price_in_pence": True},
])
def test_duty_paid_on_a_past_purchase_settles_it(buy):
    _seed()
    _buy(**buy)
    assert _status() == {"charged": True, "assumed": False, "reason": "you paid it on a past purchase", "answer": None}


def test_a_purchase_without_a_fee_is_no_proof_of_exemption():
    _seed()
    _buy(0.0)
    assert _status()["charged"] and _status()["assumed"]


def test_an_fx_fee_close_to_half_a_percent_is_not_read_as_duty():
    _seed(currency="USD")
    _buy(5.4)
    assert _status()["assumed"] is True


def test_the_isin_of_a_past_purchase_beats_the_company_country():
    _seed()
    _buy(0.0, isin="GG00B0000001")
    assert _status()["charged"] is False


def test_an_answer_is_stored_used_first_and_can_be_forgotten(client):
    _seed(membership="FTSE100")
    url = "/api/strategy-backtester/stamp-duty"
    saved = client.post(url, json={"ticker": SHARE, "charged": False}).json()
    assert saved["stamp_duty"] == {"charged": False, "assumed": False, "reason": "your answer", "answer": False}
    assert _status()["charged"] is False
    assert client.post(url, json={"ticker": SHARE, "charged": True}).json()["stamp_duty"]["answer"] is True
    assert client.post(url, json={"ticker": SHARE, "charged": None}).json()["stamp_duty"]["reason"] == "a FTSE 100 company"


def test_an_invalid_ticker_is_refused(client):
    assert client.post("/api/strategy-backtester/stamp-duty", json={"ticker": "../x", "charged": True}).status_code == 422
