"""Tests for the built-in Accounts API endpoints (api/routes_accounts.py)."""
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

pytestmark = [pytest.mark.restore_tables("account_autotopup_pending", "account_benchmark_tickers", "account_performance_cache", "account_price_history", "account_import_links", "account_transactions", "account_value_history", "account_value_history_currency", "asset_profiles", "atr_stop_history", "holding_price_limits", "market_pulse_cache", "scheduler_run_history", "scheduler_run_log", "score_history", "stock_signals", "system_notifications", "treasury_bills", "watchlist_target_changes", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]


def _json(resp) -> dict:
    try:
        return resp.json()
    except Exception as exc:
        raise AssertionError(
            f"Response is not valid JSON.\nStatus: {resp.status_code}\nBody: {resp.text[:500]}"
        ) from exc


def _create_account(client, **overrides) -> int:
    body = {"name": "API Test Account", "currency": "GBP", "initial_cash": 1000.0, "note": "test"}
    body.update(overrides)
    resp = client.post("/api/accounts", json=body)
    return _json(resp)["id"]


def _post_txn(client, account_id, txn_type, ticker, quantity):
    with patch("api.routes_accounts.resnapshot_account"), patch("universe.profile_engine.update_single_profile"):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": txn_type, "txn_date": "2026-01-15", "ticker": ticker,
            "currency": "GBP", "quantity": quantity, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": False,
        })
    assert resp.status_code == 200, resp.text


def _drop_limit_rows(account_id):
    from db.database import get_connection
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM holding_price_limits WHERE account_id = ?", (account_id,))
        conn.commit()
    finally:
        if conn:
            conn.close()


@pytest.mark.api
def test_create_account_returns_id(client):
    resp = client.post("/api/accounts", json={"name": "ISA", "currency": "GBP", "initial_cash": 500.0})
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert "id" in data

    from db import database as _db
    _db.soft_delete_account(data["id"])


@pytest.mark.api
def test_list_accounts_includes_created(client):
    account_id = _create_account(client, name="List Test Account")
    resp = client.get("/api/accounts")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert any(a["id"] == account_id for a in data["accounts"])

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_account(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "Renamed Account", "currency": "USD", "initial_cash": 250.0, "note": None,
    })
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"

    from db import database as _db
    acc = _db.get_account(account_id)
    assert acc["name"] == "Renamed Account"
    assert acc["currency"] == "USD"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_account_defaults_to_trading_type(client):
    account_id = _create_account(client)
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["account_type"] == "Trading"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_account_with_each_valid_account_type(client):
    from db import database as _db
    for account_type in ("Trading", "House", "Pension"):
        account_id = _create_account(client, name=f"{account_type} Acc", account_type=account_type)
        resp = client.get("/api/accounts")
        acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
        assert acc["account_type"] == account_type
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_account_rejects_watchlist_type(client):
    resp = client.post("/api/accounts", json={
        "name": "Sneaky Watchlist", "currency": "GBP", "account_type": "Watchlist",
    })
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_update_account_rejects_converting_into_watchlist(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "Renamed", "currency": "GBP", "account_type": "Watchlist",
    })
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_account_rejects_converting_watchlist_out(client):
    from db import database as _db
    wl = _db.get_watchlist_account()
    resp = client.put(f"/api/accounts/{wl['id']}", json={
        "name": wl["name"], "currency": wl["currency"], "account_type": "Trading",
    })
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_delete_watchlist_account_rejected(client):
    from db import database as _db
    wl = _db.get_watchlist_account()
    resp = client.delete(f"/api/accounts/{wl['id']}")
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"
    assert _db.get_account(wl["id"]) is not None


@pytest.mark.api
def test_create_account_rejects_invalid_account_type(client):
    resp = client.post("/api/accounts", json={
        "name": "Bad Type Acc", "currency": "GBP", "account_type": "Bogus",
    })
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"


@pytest.mark.api
def test_update_account_rejects_invalid_account_type(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "Renamed", "currency": "GBP", "account_type": "Bogus",
    })
    assert resp.status_code == 400
    assert _json(resp)["status"] == "error"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_and_update_account_opened_date_roundtrip(client):
    account_id = _create_account(client, opened_date="2020-03-15")

    from db import database as _db
    assert _db.get_account(account_id)["opened_date"] == "2020-03-15"

    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "Renamed", "currency": "GBP", "initial_cash": 0, "opened_date": "2019-01-01",
    })
    assert resp.status_code == 200
    assert _db.get_account(account_id)["opened_date"] == "2019-01-01"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_nonexistent_account_returns_404(client):
    resp = client.put("/api/accounts/999999", json={"name": "X", "currency": "GBP"})
    assert resp.status_code == 404


@pytest.mark.api
def test_delete_account_excludes_from_list(client):
    account_id = _create_account(client)
    resp = client.delete(f"/api/accounts/{account_id}")
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"

    list_resp = _json(client.get("/api/accounts"))
    assert not any(a["id"] == account_id for a in list_resp["accounts"])


@pytest.mark.api
def test_delete_nonexistent_account_returns_404(client):
    resp = client.delete("/api/accounts/999998")
    assert resp.status_code == 404


@pytest.mark.api
def test_create_transaction_for_unknown_account_returns_404(client):
    resp = client.post("/api/accounts/999997/transactions", json={
        "txn_type": "Cash", "txn_date": "2026-01-01", "update_cash": True,
    })
    assert resp.status_code == 404


@pytest.mark.api
def test_value_history_unknown_account_returns_404(client):
    resp = client.get("/api/accounts/999998/value-history")
    assert resp.status_code == 404


@pytest.mark.api
def test_value_history_filters_by_period(client):
    from datetime import datetime, timedelta, timezone
    from db import database as _db

    account_id = _create_account(client)
    today = datetime.now(timezone.utc).date()
    _db.upsert_value_snapshot(account_id, (today - timedelta(days=400)).isoformat(), 100, 100, 0, 0)
    _db.upsert_value_snapshot(account_id, today.isoformat(), 130, 130, 0, 0)

    resp = client.get(f"/api/accounts/{account_id}/value-history?period=1y")
    data = _json(resp)
    assert data["status"] == "success"
    assert data["period"] == "1y"
    assert len(data["data"]) == 1
    assert data["data"][0]["total_value"] == 130

    resp_max = _json(client.get(f"/api/accounts/{account_id}/value-history?period=max"))
    assert len(resp_max["data"]) == 2

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_live_performance_unknown_account_returns_404(client):
    resp = client.get("/api/accounts/999996/live-performance")
    assert resp.status_code == 404


@pytest.mark.api
def test_live_performance_rejects_non_trading_account_type(client):
    account_id = _create_account(client, account_type="House")
    resp = client.get(f"/api/accounts/{account_id}/live-performance")
    assert resp.status_code == 400


@pytest.mark.api
def test_live_performance_returns_cached_row_without_recomputing(client):
    from db import database as _db

    account_id = _create_account(client)
    _db.upsert_performance_cache(
        account_id, total_value=999.0, equity_value=0.0, cash_balance=999.0,
        unrealized_pnl=0.0, return_1d=1.0, return_1w=2.0, return_1m=3.0,
        return_3m=4.0, return_6m=5.0, return_1y=6.0, mwrr=7.0, last_updated=123.0,
    )

    resp = client.get(f"/api/accounts/{account_id}/live-performance")
    data = _json(resp)

    assert resp.status_code == 200
    assert data["status"] == "success"
    assert data["total_value"] == 999.0        # proves it served the seeded cache row, not a recompute
    assert data["mwrr"] == 7.0

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_live_performance_computes_on_first_view_when_no_cache_row_yet(client):
    from db import database as _db

    account_id = _create_account(client)
    assert _db.get_performance_cache(account_id) is None

    resp = client.get(f"/api/accounts/{account_id}/live-performance")
    data = _json(resp)

    assert resp.status_code == 200
    assert data["status"] == "success"
    assert data["total_value"] == 1000.0        # initial_cash from _create_account's default body
    assert _db.get_performance_cache(account_id) is not None

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_reconcile_cash_unknown_account_returns_404(client):
    resp = client.post("/api/accounts/999996/reconcile-cash", json={"actual_balance": 100.0})
    assert resp.status_code == 404


@pytest.mark.api
def test_reconcile_cash_books_adjustment(client):
    from db import database as _db

    account_id = _create_account(client)
    resp = client.post(f"/api/accounts/{account_id}/reconcile-cash", json={"actual_balance": 1005.0})
    data = _json(resp)
    assert data["status"] == "success"
    assert data["delta"] == 5.0
    assert data["txn_id"] is not None

    list_resp = _json(client.get(f"/api/accounts/{account_id}/transactions"))
    adj = next(t for t in list_resp["transactions"] if t["id"] == data["txn_id"])
    assert adj["txn_type"] == "Cash"
    assert bool(adj["is_adjustment"]) is True

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_reconcile_cash_noop_when_already_balanced(client):
    from db import database as _db

    account_id = _create_account(client)
    resp = client.post(f"/api/accounts/{account_id}/reconcile-cash", json={"actual_balance": 1000.0})
    data = _json(resp)
    assert data["status"] == "success"
    assert data["delta"] == 0.0
    assert "txn_id" not in data or data.get("txn_id") is None

    list_resp = _json(client.get(f"/api/accounts/{account_id}/transactions"))
    assert list_resp["transactions"] == []

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_rejects_invalid_txn_type(client):
    account_id = _create_account(client)
    resp = client.post(f"/api/accounts/{account_id}/transactions", json={
        "txn_type": "NotAType", "txn_date": "2026-01-01",
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("field,value,fragment", [
    ("txn_date", "<img src=x onerror=alert(1)>", "txn_date"),
    ("txn_date", "2026-02-30", "txn_date"),
    ("txn_date", "15/01/2026", "txn_date"),
    ("currency", "<script>alert(1)</script>", "currency"),
    ("currency", "US", "currency"),
    ("fee_currency", "<b>", "fee_currency"),
])
def test_create_transaction_rejects_unstorable_date_or_currency(client, field, value, fragment):
    account_id = _create_account(client)
    body = {
        "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL", "currency": "USD",
        "quantity": 1, "unit_price": 100.0, "exchange_rate": 0.8,
    }
    body[field] = value
    with patch("universe.profile_engine.update_single_profile") as mock_profile:
        resp = client.post(f"/api/accounts/{account_id}/transactions", json=body)
    assert resp.status_code == 422
    assert fragment in _json(resp)["message"]
    mock_profile.assert_not_called()

    from db import database as _db
    assert _db.get_transactions(account_id) == []
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_transaction_rejects_unstorable_date_or_currency(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        txn_id = _json(client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "MSFT",
            "currency": "USD", "quantity": 5, "unit_price": 300.0, "exchange_rate": 0.8,
        }))["id"]

    good = {"txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "MSFT",
            "currency": "USD", "quantity": 5, "unit_price": 300.0, "exchange_rate": 0.8}
    for field, value in (("txn_date", "<script>"), ("currency", "<b>"), ("fee_currency", "XX")):
        resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={**good, field: value})
        assert resp.status_code == 422, field
        assert field in _json(resp)["message"]

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["txn_date"] == "2026-01-15"
    assert txn["currency"] == "USD"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_falls_back_to_the_account_currency_when_blank(client):
    account_id = _create_account(client)
    resp = client.post(f"/api/accounts/{account_id}/transactions", json={
        "txn_type": "Cash", "txn_date": "2026-01-15", "currency": "", "fee_currency": "",
        "quantity": 1, "unit_price": 50.0, "exchange_rate": 1.0,
    })
    assert resp.status_code == 200
    from db import database as _db
    assert _db.get_transaction(_json(resp)["id"])["currency"] == "GBP"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_account_rejects_unstorable_currency_and_opened_date(client):
    for body in (
        {"name": "BadCcyAcc", "currency": "<b>"},
        {"name": "BadOpenedAcc", "currency": "GBP", "opened_date": "<script>"},
    ):
        resp = client.post("/api/accounts", json=body)
        assert resp.status_code == 422, body
    from db import database as _db
    assert not any(a["name"] in ("BadCcyAcc", "BadOpenedAcc") for a in _db.get_accounts())


@pytest.mark.api
def test_create_transfer_rejects_a_malformed_date(client):
    src = _create_account(client, name="TransferApiBadDate", initial_cash=1000.0)
    dst = _create_account(client, name="TransferApiBadDateDst", initial_cash=0.0)
    resp = client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": dst, "amount": 100.0, "txn_date": "<img src=x onerror=alert(1)>",
    })
    assert resp.status_code == 422
    assert "txn_date" in _json(resp)["message"]

    from db import database as _db
    assert _db.get_transactions(src) == []
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_csv_import_skip_notification_quotes_and_truncates_raw_values():
    from api.routes_accounts import _notify_csv_import_skips
    hostile = "<img src=x onerror=alert(1)>\nFAKE  — injected line"
    rows = [
        {"date": hostile, "ticker": "A" * 200, "reason": "unparseable date"},
        {"date": "2021-02-01", "ticker": None, "reason": "no ticker in file"},
    ]
    with patch("api.routes_accounts.notification_engine.notify") as mock_notify:
        _notify_csv_import_skips(1, "Acc", rows)
    text = mock_notify.call_args[0][2]
    body_lines = text.split("\n")[1:]
    assert len(body_lines) == 2
    assert body_lines[0].startswith("'<img src=x onerror=alert(1)>\\nFAKE")
    assert "'" + "A" * 40 + "…'" in body_lines[0]
    assert "A" * 41 not in body_lines[0]
    assert body_lines[1] == "'2021-02-01'  ?  — no ticker in file"


@pytest.mark.api
def test_create_and_list_buy_transaction(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile") as mock_profile:
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL",
            "currency": "USD", "quantity": 10, "unit_price": 150.0, "fee": 1.5,
            "exchange_rate": 0.8, "update_cash": True,
        })
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    txn_id = data["id"]

    list_resp = _json(client.get(f"/api/accounts/{account_id}/transactions"))
    assert any(t["id"] == txn_id and t["ticker"] == "AAPL" and t["exchange_rate"] == 0.8 for t in list_resp["transactions"])

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_with_explicit_fee_currency_and_rate(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL",
            "currency": "USD", "quantity": 10, "unit_price": 150.0, "fee": 1.54,
            "exchange_rate": 0.8, "fee_currency": "GBP", "fee_exchange_rate": 1.0,
        })
    assert resp.status_code == 200
    txn_id = _json(resp)["id"]

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["fee_currency"] == "GBP"
    assert txn["fee_exchange_rate"] == 1.0
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_fee_currency_defaults_to_trade_currency(client):
    """No fee_currency supplied — must default to the trade currency/rate, matching pre-existing
    behaviour where the fee was always assumed to share the trade's currency."""
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL",
            "currency": "USD", "quantity": 10, "unit_price": 150.0, "fee": 1.54,
            "exchange_rate": 0.8,
        })
    assert resp.status_code == 200
    txn_id = _json(resp)["id"]

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["fee_currency"] == "USD"
    assert txn["fee_exchange_rate"] == 0.8
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_preserves_gbp_pence_currency_case(client):
    """Currency must not be uppercased server-side — 'GBp' (pence) and 'GBP' (pounds) are
    distinct codes and uppercasing would silently break the pence-conversion logic."""
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "VOD.L",
            "currency": "GBp", "quantity": 10, "unit_price": 150.0, "exchange_rate": 1.0,
        })
    assert resp.status_code == 200
    txn_id = _json(resp)["id"]

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["currency"] == "GBp"
    assert bool(txn["price_in_pence"]) is True
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_with_unknown_ticker_triggers_profile_update(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile") as mock_profile:
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZZNOTREAL",
            "currency": "USD", "quantity": 1, "unit_price": 1.0, "exchange_rate": 1.0,
        })
        assert resp.status_code == 200
        mock_profile.assert_called_once_with("ZZZNOTREAL")

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_with_unknown_ticker_triggers_price_fetch(client):
    """Regression test: a brand-new ticker must also get an immediate price-history fetch,
    not just a metadata update — otherwise it stays unpriced until the next nightly run."""
    account_id = _create_account(client)
    with (
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
    ):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZZNOTREAL2",
            "currency": "USD", "quantity": 1, "unit_price": 1.0, "exchange_rate": 1.0,
        })
        assert resp.status_code == 200
        mock_fetch.assert_called_once_with("ZZZNOTREAL2")

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_known_ticker_without_signals_row_triggers_analyze(client):
    """A ticker already in asset_profiles (from the universe scrape) but with no stock_signals row
    must still get a fundamentals fetch and an analyze_ticker() call queued on Buy — otherwise it
    never appears on the Portfolio page, which renders FROM stock_signals."""
    from db import database as _db
    account_id = _create_account(client)

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name, currency) VALUES (?, ?, ?)",
            ("ZZBUYANALYZE", "Buy Analyze Ltd.", "GBP"),
        )
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZBUYANALYZE'")
        conn.commit()
    finally:
        conn.close()

    mock_engine = MagicMock()
    with (
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZBUYANALYZE",
            "currency": "GBP", "quantity": 1, "unit_price": 1.0, "exchange_rate": 1.0,
        })
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_called_once_with("ZZBUYANALYZE")
    mock_engine.analyze_ticker.assert_called_once_with("ZZBUYANALYZE")

    _db.soft_delete_account(account_id)
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'ZZBUYANALYZE'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.api
def test_create_transaction_synthetic_ticker_never_reaches_yahoo(client):
    account_id = _create_account(client)
    mock_engine = MagicMock()
    with (
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "TBILL-999",
            "currency": "GBP", "quantity": 1, "unit_price": 1.0, "exchange_rate": 1.0,
        })
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_not_called()
    mock_engine.analyze_ticker.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transaction_blank_exchange_rate_is_auto_filled(client):
    account_id = _create_account(client)
    with (
        patch("universe.profile_engine.update_single_profile"),
        patch("api.routes_accounts.fx_rate_on_date", return_value=1.27) as mock_fx,
    ):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL",
            "currency": "USD", "quantity": 1, "unit_price": 100.0,
        })
    assert resp.status_code == 200
    txn_id = _json(resp)["id"]
    mock_fx.assert_called_once_with("USD", "2026-01-15")

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["exchange_rate"] == 1.27
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_transaction(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        create_resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "MSFT",
            "currency": "USD", "quantity": 5, "unit_price": 300.0, "exchange_rate": 0.8,
        })
    txn_id = _json(create_resp)["id"]

    resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={
        "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "MSFT",
        "currency": "USD", "quantity": 8, "unit_price": 300.0, "exchange_rate": 0.8,
    })
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"

    from db import database as _db
    txn = _db.get_transaction(txn_id)
    assert txn["quantity"] == 8
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_and_update_transaction_isin_roundtrip(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        create_resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "FGP.L", "isin": "GB0003452173",
            "currency": "GBP", "quantity": 6, "unit_price": 0.73,
        })
    txn_id = _json(create_resp)["id"]

    from db import database as _db
    assert _db.get_transaction(txn_id)["isin"] == "GB0003452173"

    resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={
        "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "FGP.L", "isin": "GB00B15FWH70",
        "currency": "GBP", "quantity": 6, "unit_price": 0.73,
    })
    assert resp.status_code == 200
    assert _db.get_transaction(txn_id)["isin"] == "GB00B15FWH70"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_transaction_for_wrong_account_returns_404(client):
    account_a = _create_account(client, name="Account A")
    account_b = _create_account(client, name="Account B")
    with patch("universe.profile_engine.update_single_profile"):
        create_resp = client.post(f"/api/accounts/{account_a}/transactions", json={
            "txn_type": "Cash", "txn_date": "2026-01-01", "currency": "GBP",
        })
    txn_id = _json(create_resp)["id"]

    resp = client.put(f"/api/accounts/{account_b}/transactions/{txn_id}", json={
        "txn_type": "Cash", "txn_date": "2026-01-01", "currency": "GBP",
    })
    assert resp.status_code == 404

    from db import database as _db
    _db.soft_delete_account(account_a)
    _db.soft_delete_account(account_b)


@pytest.mark.api
def test_delete_transaction(client):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile"):
        create_resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Cash", "txn_date": "2026-01-01", "currency": "GBP",
        })
    txn_id = _json(create_resp)["id"]

    resp = client.delete(f"/api/accounts/{account_id}/transactions/{txn_id}")
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"

    list_resp = _json(client.get(f"/api/accounts/{account_id}/transactions"))
    assert not any(t["id"] == txn_id for t in list_resp["transactions"])

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_delete_transaction_nonexistent_returns_404(client):
    account_id = _create_account(client)
    resp = client.delete(f"/api/accounts/{account_id}/transactions/999996")
    assert resp.status_code == 404

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_ticker_lookup_returns_expected_shape(client):
    with patch("api.routes_accounts.yahoo_engine.get_ticker_info", return_value={
        "longName": "Apple Inc.", "currency": "USD", "quoteType": "EQUITY",
    }):
        resp = client.get("/api/ticker-lookup?q=aapl")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["found"] is True
    assert data["ticker"] == "AAPL"
    assert data["company_name"] == "Apple Inc."
    assert data["currency"] == "USD"
    assert data["quote_type"] == "EQUITY"


@pytest.mark.api
def test_ticker_lookup_not_found(client):
    with patch("api.routes_accounts.yahoo_engine.get_ticker_info", return_value=None):
        resp = client.get("/api/ticker-lookup?q=ZZZNOTREAL")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["found"] is False


@pytest.mark.api
def test_ticker_lookup_missing_q_returns_422(client):
    resp = client.get("/api/ticker-lookup")
    assert resp.status_code == 422


@pytest.mark.api
def test_account_value_snapshot_trigger_queues_job(client):
    with patch("api.routes_accounts.run_account_value_snapshot") as mock_run:
        resp = client.post("/api/accounts/value-snapshot/trigger")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "queued"


@pytest.mark.api
def test_create_account_triggers_backfill_in_background(client):
    with patch("api.routes_accounts.resnapshot_account") as mock_resnapshot:
        account_id = _create_account(client, name="BackfillTriggerAcc")
    mock_resnapshot.assert_called_once_with(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_returns_counts(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvImportApiAcc", initial_cash=0.0)
    csv_bytes = b"Title,Type,Timestamp\nTop up,TOP_UP,01/02/2021\n"
    with (
        patch("api.routes_accounts.import_csv_activities", return_value={
            "imported": 1, "skipped": 0, "ignored": 0, "skipped_rows": [], "adjusted_rows": [], "warnings": [],
        }) as mock_import,
        patch("api.routes_accounts.resnapshot_account"),
    ):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", csv_bytes, "text/csv")},
        )
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["imported"] == 1
    assert data["skipped_rows"] == []
    mock_import.assert_called_once_with(account_id, "Title,Type,Timestamp\nTop up,TOP_UP,01/02/2021\n")

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_message_and_body_carry_adjusted_rows_and_warnings(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvImportApiAdjustedAcc", initial_cash=0.0)
    adjusted = [{"date": "2021-02-03", "ticker": "AMZN", "reason": "restated in post-split units (AMZN 20:1 split, 2022-06-06)"}]
    warnings = [{"date": "2021-02-03", "ticker": "AMZN", "reason": "units not checked"}]
    with (
        patch("api.routes_accounts.import_csv_activities", return_value={
            "imported": 1, "skipped": 0, "ignored": 0, "skipped_rows": [], "adjusted_rows": adjusted, "warnings": warnings,
        }),
        patch("api.routes_accounts.resnapshot_account"),
    ):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", b"Title,Type,Timestamp\n", "text/csv")},
        )
    data = _json(resp)
    assert data["adjusted_rows"] == adjusted and data["warnings"] == warnings
    assert "1 row(s) adjusted" in data["message"] and "1 warning(s) to review" in data["message"]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_reports_skipped_rows_with_date_and_ticker(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvImportApiUnresolvedAcc", initial_cash=0.0)
    csv_bytes = b"Title,Type,Timestamp\nDelisted,ORDER,01/02/2021\n"
    skipped_rows = [{"date": "2021-02-01", "ticker": "ZZZNOPE", "reason": "ticker not found (possibly delisted or mistyped)"}]
    with (
        patch("api.routes_accounts.import_csv_activities", return_value={
            "imported": 0, "skipped": 1, "ignored": 0, "skipped_rows": skipped_rows, "adjusted_rows": [], "warnings": [],
        }),
        patch("api.routes_accounts.resnapshot_account"),
        patch("api.routes_accounts.notification_engine.notify") as mock_notify,
    ):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", csv_bytes, "text/csv")},
        )
    assert resp.status_code == 200
    data = _json(resp)
    assert data["skipped_rows"] == skipped_rows
    assert "Notifications panel" in data["message"]
    mock_notify.assert_called_once()
    notify_args = mock_notify.call_args[0]
    assert notify_args[0] == "accounts_csv_import"
    assert "ZZZNOPE" in notify_args[2]
    assert "2021-02-01" in notify_args[2]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_missing_column_returns_422(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvImportApiBadColAcc", initial_cash=0.0)
    csv_bytes = b"Title,Type,Timestamp\nTop up,TOP_UP,01/02/2021\n"
    with patch("api.routes_accounts.import_csv_activities", return_value={
        "error": "CSV is missing required column(s): Account Currency"
    }):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", csv_bytes, "text/csv")},
        )
    assert resp.status_code == 422
    assert _json(resp)["status"] == "error"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_initial_setup_refuses_an_account_with_transactions(client):
    """Initial Setup is only for an empty account: one that already has a ledger row gets 409 and the importer is never called."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvInitialSetup409Acc", initial_cash=0.0)
    from db.account_store import add_transaction
    add_transaction(account_id, "Cash", "2026-01-15", currency="GBP", unit_price=500.0, exchange_rate=1.0)
    with patch("api.routes_accounts.import_csv_activities") as mock_import:
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", b"Title,Type,Timestamp\n", "text/csv")},
        )
    assert resp.status_code == 409
    assert "Import New Transactions" in _json(resp)["message"]
    mock_import.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_preview_rejects_an_unknown_mode(client):
    """The preview route answers 422 for a mode other than new/reconcile without reading the file."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvPreviewBadModeAcc", initial_cash=0.0)
    with patch("api.routes_accounts.preview_csv") as mock_preview:
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/preview",
            files={"file": ("activity.csv", b"x", "text/csv")}, data={"mode": "bogus"},
        )
    assert resp.status_code == 422
    mock_preview.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_preview_returns_the_analysis(client):
    """A valid preview request returns the engine's result with status success; the importer error path maps to 422."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvPreviewOkAcc", initial_cash=0.0)
    result = {"mode": "reconcile", "entries": [], "ledger_only": [], "counts": {}, "ignored": 0}
    with patch("api.routes_accounts.preview_csv", return_value=result) as mock_preview:
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/preview",
            files={"file": ("activity.csv", b"Title\n", "text/csv")}, data={"mode": "reconcile"},
        )
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"
    mock_preview.assert_called_once_with(account_id, "Title\n", "reconcile")
    with patch("api.routes_accounts.preview_csv", return_value={"error": "CSV is missing required column(s): Type"}):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/preview",
            files={"file": ("activity.csv", b"Title\n", "text/csv")}, data={"mode": "new"},
        )
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("decisions", ["not json", "[1]", '{"a": 1}'], ids=["not-json", "not-object", "non-string-action"])
def test_import_csv_apply_rejects_bad_decisions(client, decisions):
    """The apply route answers 422 when decisions is not a JSON object of string actions, and never calls the engine."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvApplyBadDecAcc", initial_cash=0.0)
    with patch("api.routes_accounts.apply_csv") as mock_apply:
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/apply",
            files={"file": ("activity.csv", b"x", "text/csv")}, data={"mode": "new", "decisions": decisions},
        )
    assert resp.status_code == 422
    mock_apply.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_apply_rejects_an_unknown_mode(client):
    """Apply validates the mode before parsing decisions or reading the file."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvApplyBadModeAcc", initial_cash=0.0)
    with patch("api.routes_accounts.apply_csv") as mock_apply:
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/apply",
            files={"file": ("activity.csv", b"x", "text/csv")}, data={"mode": "bogus", "decisions": "{}"},
        )
    assert resp.status_code == 422
    mock_apply.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_apply_runs_the_engine_and_queues_follow_ups(client):
    """A successful apply passes the decisions and the wrong-file confirmation through, queues ticker data and a T-Bill sweep, resnapshots the account and reports the counts."""
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvApplyOkAcc", initial_cash=0.0)
    result = {"imported": 2, "reconciled": 1, "replaced": 0, "deleted": 1, "failed": [], "new_tickers": ["ZZAPPLY.L"],
              "tbills_imported": 1, "adjusted_rows": [], "warnings": []}
    with (
        patch("api.routes_accounts.apply_csv", return_value=result) as mock_apply,
        patch("api.routes_accounts.queue_ticker_data") as mock_queue,
        patch("api.routes_accounts.sweep_matured_bills") as mock_sweep,
        patch("api.routes_accounts.resnapshot_account") as mock_resnapshot,
    ):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv/apply",
            files={"file": ("activity.csv", b"Title\n", "text/csv")},
            data={"mode": "reconcile", "decisions": '{"ft:order:1": "import"}', "confirm_unrelated": "true"},
        )
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert "Imported 2, reconciled 1, replaced 0, deleted 1" in data["message"]
    mock_apply.assert_called_once_with(account_id, "Title\n", "reconcile", {"ft:order:1": "import"}, True)
    assert mock_queue.call_args[0][0] == "ZZAPPLY.L"
    mock_sweep.assert_called_once()
    mock_resnapshot.assert_called_once_with(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_import_csv_unknown_account_returns_404(client):
    csv_bytes = b"Title,Type,Timestamp\n"
    resp = client.post(
        "/api/accounts/999999/import-csv",
        files={"file": ("activity.csv", csv_bytes, "text/csv")},
    )
    assert resp.status_code == 404


@pytest.mark.api
def test_create_transfer_moves_cash_between_accounts(client):
    src = _create_account(client, name="TransferApiSrc", initial_cash=1000.0)
    dst = _create_account(client, name="TransferApiDst", initial_cash=0.0)

    resp = client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": dst, "amount": 250.0, "txn_date": "2026-01-10", "fee": 0,
    })
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert "out_txn_id" in data and "in_txn_id" in data

    from db import database as _db
    assert _db.get_account(src) is not None
    from accounts import accounts_engine
    assert accounts_engine.cash_balance(src) == 750.0
    assert accounts_engine.cash_balance(dst) == 250.0
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_create_transfer_rejects_unknown_destination(client):
    src = _create_account(client, name="TransferApiBadDst")
    resp = client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": 999999, "amount": 100.0, "txn_date": "2026-01-10",
    })
    assert resp.status_code == 404

    from db import database as _db
    _db.soft_delete_account(src)


@pytest.mark.api
def test_create_transfer_rejects_nonpositive_amount(client):
    src = _create_account(client, name="TransferApiZeroAmt")
    dst = _create_account(client, name="TransferApiZeroAmtDst")
    resp = client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": dst, "amount": 0, "txn_date": "2026-01-10",
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_create_transaction_rejects_transfer_type(client):
    aid = _create_account(client, name="DirectTransferRejectAcc")
    resp = client.post(f"/api/accounts/{aid}/transactions", json={
        "txn_type": "Transfer", "txn_date": "2026-01-10", "unit_price": 100,
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(aid)


@pytest.mark.api
def test_delete_transaction_cascades_transfer_pair(client):
    src = _create_account(client, name="TransferDeleteCascadeSrc", initial_cash=500.0)
    dst = _create_account(client, name="TransferDeleteCascadeDst")
    xfer = _json(client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": dst, "amount": 100.0, "txn_date": "2026-01-10",
    }))

    resp = client.delete(f"/api/accounts/{src}/transactions/{xfer['out_txn_id']}")
    assert resp.status_code == 200

    from db import database as _db
    assert _db.get_transaction(xfer["out_txn_id"]) is None
    assert _db.get_transaction(xfer["in_txn_id"]) is None
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_update_transaction_rejects_transfer_edit(client):
    src = _create_account(client, name="TransferEditRejectSrc")
    dst = _create_account(client, name="TransferEditRejectDst")
    xfer = _json(client.post(f"/api/accounts/{src}/transfer", json={
        "to_account_id": dst, "amount": 100.0, "txn_date": "2026-01-10",
    }))

    resp = client.put(f"/api/accounts/{src}/transactions/{xfer['out_txn_id']}", json={
        "txn_type": "Transfer", "txn_date": "2026-01-11", "unit_price": -200,
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_create_transaction_triggers_resnapshot_in_background(client):
    account_id = _create_account(client, name="ResnapCreateAcc")
    with patch("api.routes_accounts.resnapshot_account") as mock_resnapshot:
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Cash", "txn_date": "2026-01-01", "unit_price": 100,
        })
    assert resp.status_code == 200
    mock_resnapshot.assert_called_once_with(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_transaction_triggers_resnapshot_in_background(client):
    account_id = _create_account(client, name="ResnapUpdateAcc")
    create_resp = client.post(f"/api/accounts/{account_id}/transactions", json={
        "txn_type": "Cash", "txn_date": "2026-01-01", "unit_price": 100,
    })
    txn_id = _json(create_resp)["id"]

    with patch("api.routes_accounts.resnapshot_account") as mock_resnapshot:
        resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={
            "txn_type": "Cash", "txn_date": "2026-01-01", "unit_price": 200,
        })
    assert resp.status_code == 200
    mock_resnapshot.assert_called_once_with(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_delete_transaction_triggers_resnapshot_in_background(client):
    account_id = _create_account(client, name="ResnapDeleteAcc")
    create_resp = client.post(f"/api/accounts/{account_id}/transactions", json={
        "txn_type": "Cash", "txn_date": "2026-01-01", "unit_price": 100,
    })
    txn_id = _json(create_resp)["id"]

    with patch("api.routes_accounts.resnapshot_account") as mock_resnapshot:
        resp = client.delete(f"/api/accounts/{account_id}/transactions/{txn_id}")
    assert resp.status_code == 200
    mock_resnapshot.assert_called_once_with(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_create_transfer_triggers_resnapshot_for_both_accounts(client):
    src = _create_account(client, name="ResnapTransferSrc")
    dst = _create_account(client, name="ResnapTransferDst")

    with patch("api.routes_accounts.resnapshot_account") as mock_resnapshot:
        resp = client.post(f"/api/accounts/{src}/transfer", json={
            "to_account_id": dst, "amount": 50.0, "txn_date": "2026-01-10",
        })
    assert resp.status_code == 200
    mock_resnapshot.assert_any_call(src)
    mock_resnapshot.assert_any_call(dst)
    assert mock_resnapshot.call_count == 2

    from db import database as _db
    _db.soft_delete_account(src)
    _db.soft_delete_account(dst)


@pytest.mark.api
def test_export_transactions_returns_csv(client):
    account_id = _create_account(client, name="ExportApiAcc")
    with patch("universe.profile_engine.update_single_profile"):
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Cash", "txn_date": "2026-01-01", "unit_price": 100,
        })

    resp = client.get(f"/api/accounts/{account_id}/export")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.text.startswith("Title,Type,Timestamp,Account Currency")
    assert ",TOP_UP," in resp.text

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_export_transactions_hostile_account_name_cannot_alter_the_header(client):
    from db.database import update_account, soft_delete_account
    account_id = _create_account(client, name="HostileExportAcc")
    try:
        assert update_account(account_id, name='Evil"; x=y\r\nSet-Cookie: a=b\u00e9' + "z" * 300)
        resp = client.get(f"/api/accounts/{account_id}/export")
        assert resp.status_code == 200
        disposition = resp.headers["content-disposition"]
        assert "set-cookie" not in resp.headers
        assert disposition.startswith('attachment; filename="Evil_x_y_Set-Cookie_a_b')
        assert disposition.count('"') == 2
        assert "filename*=UTF-8''" in disposition
        assert len(disposition) < 400
    finally:
        soft_delete_account(account_id)


@pytest.mark.api
def test_account_name_is_capped_on_create_and_update(client):
    from constants import ACCOUNT_NAME_MAX_CHARS
    too_long = "n" * (ACCOUNT_NAME_MAX_CHARS + 1)
    resp = client.post("/api/accounts", json={"name": too_long, "currency": "GBP"})
    assert resp.status_code == 422

    account_id = _create_account(client, name="n" * ACCOUNT_NAME_MAX_CHARS)
    try:
        resp = client.put(f"/api/accounts/{account_id}", json={"name": too_long, "currency": "GBP"})
        assert resp.status_code == 422
    finally:
        from db import database as _db
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_export_transactions_unknown_account_returns_404(client):
    resp = client.get("/api/accounts/999999/export")
    assert resp.status_code == 404


@pytest.mark.api
def test_fx_rate_endpoint_returns_rate(client):
    with patch("api.routes_accounts.fx_rate_on_date", return_value=0.79) as mock_fx:
        resp = client.get("/api/fx-rate?currency=USD&date=2026-01-15")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["rate"] == 0.79
    mock_fx.assert_called_once_with("USD", "2026-01-15")


@pytest.mark.api
def test_watchlist_account_auto_created_and_singular(client):
    from db import database as _db
    wl = _db.get_watchlist_account()
    assert wl is not None
    assert wl["account_type"] == "Watchlist"
    accounts = _db.get_accounts()
    assert sum(1 for a in accounts if a["account_type"] == "Watchlist") == 1

    from db.schema import _ensure_watchlist_account
    _ensure_watchlist_account()
    accounts_after = _db.get_accounts()
    assert sum(1 for a in accounts_after if a["account_type"] == "Watchlist") == 1


@pytest.mark.api
def test_ticker_search_returns_mapped_fields(client):
    fake_quotes = [{"symbol": "AAPL", "longname": "Apple Inc.", "quoteType": "EQUITY"}]
    with patch("api.routes_accounts.yahoo_engine.search_ticker", return_value=[
        {"ticker": q["symbol"], "company_name": q["longname"], "quote_type": q["quoteType"]} for q in fake_quotes
    ]) as mock_search, patch("api.routes_accounts.local_ticker_scopes", return_value={"AAPL": "Watchlist"}):
        resp = client.get("/api/ticker-search?q=Apple")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["results"] == [
        {"ticker": "AAPL", "company_name": "Apple Inc.", "quote_type": "EQUITY", "scope": "Watchlist"}
    ]
    mock_search.assert_called_once_with("Apple")


@pytest.mark.api
def test_ticker_search_scope_is_null_for_untracked_ticker(client):
    found = [{"ticker": "ZZNEW", "company_name": "New Co", "quote_type": "EQUITY"}]
    with patch("api.routes_accounts.yahoo_engine.search_ticker", return_value=found), \
         patch("api.routes_accounts.local_ticker_scopes", return_value={}):
        data = _json(client.get("/api/ticker-search?q=new"))
    assert data["results"][0]["scope"] is None


@pytest.mark.api
def test_ticker_search_answers_a_failed_yahoo_search_with_no_results(client):
    with patch("api.routes_accounts.yahoo_engine.search_ticker", return_value=None):
        resp = client.get("/api/ticker-search?q=new")
    assert resp.status_code == 200
    assert _json(resp) == {"status": "success", "results": []}


@pytest.mark.api
def test_ticker_search_rejects_overlong_query(client):
    assert client.get("/api/ticker-search?q=" + "a" * 101).status_code == 422


@pytest.mark.api
def test_ticker_quick_search_returns_local_matches_without_yahoo(client):
    found = [{"ticker": "AAPL", "company_name": "Apple Inc.", "quote_type": "EQUITY", "scope": "Portfolio"}]
    with patch("api.routes_accounts.search_local_tickers", return_value=found) as mock_search, \
         patch("api.routes_accounts.yahoo_engine.search_ticker") as mock_yahoo:
        resp = client.get("/api/ticker-quick-search?q=app")
    assert resp.status_code == 200
    data = _json(resp)
    assert data == {"status": "success", "results": found}
    mock_search.assert_called_once_with("app", 8)
    mock_yahoo.assert_not_called()


@pytest.mark.api
@pytest.mark.parametrize("query", ["", "%20%20"])
def test_ticker_quick_search_requires_query(client, query):
    assert client.get("/api/ticker-quick-search?q=" + query).status_code == 422


@pytest.mark.api
def test_ticker_quick_search_rejects_overlong_query(client):
    assert client.get("/api/ticker-quick-search?q=" + "a" * 101).status_code == 422
    assert client.get("/api/ticker-quick-search?q=" + "a" * 100).status_code == 200


@pytest.mark.api
def test_ticker_search_requires_query(client):
    resp = client.get("/api/ticker-search?q=")
    assert resp.status_code == 422


@pytest.mark.api
def test_watchlist_items_add_list_and_bulk_delete(client):
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]

    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={
            "company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
        }),
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker"),
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "AAPL"})
    assert resp.status_code == 200
    item_id = _json(resp)["id"]

    resp = client.get(f"/api/accounts/{wl_id}/watchlist-items")
    assert resp.status_code == 200
    items = _json(resp)["items"]
    added = next(i for i in items if i["id"] == item_id)
    assert added["ticker"] == "AAPL"
    assert added["company_name"] == "Apple Inc."
    assert added["exchange"] == "NYSE"

    resp = client.post(f"/api/accounts/{wl_id}/watchlist-items/bulk-delete", json={"ids": [item_id]})
    assert resp.status_code == 200
    assert _json(resp)["deleted"] == 1

    resp = client.get(f"/api/accounts/{wl_id}/watchlist-items")
    assert not any(i["id"] == item_id for i in _json(resp)["items"])


@pytest.mark.api
def test_watchlist_item_readd_is_idempotent(client):
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]

    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={
            "company_name": "Microsoft Corp.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
        }),
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker"),
        patch("quant.quant_signals.QuantEngine"),
    ):
        first = _json(client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "MSFT"}))
        second = _json(client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "MSFT"}))
    assert first["id"] == second["id"]

    _db.delete_watchlist_items(wl_id, [first["id"]])


@pytest.mark.api
def test_watchlist_items_endpoints_reject_non_watchlist_account(client):
    account_id = _create_account(client)
    resp = client.get(f"/api/accounts/{account_id}/watchlist-items")
    assert resp.status_code == 400

    resp = client.post(f"/api/accounts/{account_id}/watchlist-items", json={"ticker": "AAPL"})
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_add_watchlist_item_unknown_ticker_triggers_yahoo_fetch(client):
    """A ticker with no existing asset_profiles row must get an immediate profile + price-history
    fetch queued when added via the Accounts page, matching the Buy-transaction behaviour."""
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]

    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={
            "company_name": "Zzz Corp.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
        }),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine"),
    ):
        resp = client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "ZZZNOTREAL4"})
    assert resp.status_code == 200
    mock_profile.assert_called_once_with("ZZZNOTREAL4")
    mock_fetch.assert_called_once_with("ZZZNOTREAL4")

    item_id = _json(resp)["id"]
    _db.delete_watchlist_items(wl_id, [item_id])


@pytest.mark.api
def test_add_watchlist_item_missing_stock_signals_row_triggers_analyze(client):
    """A ticker that's already 'known' (asset_profiles exists) but has no stock_signals row yet
    must still get an immediate analyze_ticker() call queued when added via the Accounts page —
    otherwise it silently never appears on the Watchlist page."""
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)",
            ("ZZANALYZEME2", "Analyze Me Too Inc."),
        )
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZANALYZEME2'")
        conn.commit()
    finally:
        conn.close()

    mock_engine = MagicMock()
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={
            "company_name": "Analyze Me Too Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
        }),
        patch("universe.profile_engine.update_single_profile") as mock_profile,
        patch("data_engine.fetch_and_save_single_ticker") as mock_fetch,
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "ZZANALYZEME2"})
    assert resp.status_code == 200
    mock_profile.assert_not_called()
    mock_fetch.assert_called_once_with("ZZANALYZEME2")
    mock_engine.analyze_ticker.assert_called_once_with("ZZANALYZEME2")

    item_id = _json(resp)["id"]
    _db.delete_watchlist_items(wl_id, [item_id])
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = 'ZZANALYZEME2'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.api
def test_add_watchlist_item_existing_stock_signals_row_skips_analyze(client):
    """A ticker that already has a stock_signals row must not re-trigger analyze_ticker()."""
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO asset_profiles (ticker, company_name) VALUES (?, ?)",
            ("AAPL", "Apple Inc."),
        )
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker) VALUES ('AAPL')")
        conn.commit()
    finally:
        conn.close()

    mock_engine = MagicMock()
    with (
        patch("accounts.accounts_engine.resolve_watchlist_metadata", return_value={
            "company_name": "Apple Inc.", "currency": "USD", "quote_type": "EQUITY", "exchange": "NYSE",
        }),
        patch("universe.profile_engine.update_single_profile"),
        patch("data_engine.fetch_and_save_single_ticker"),
        patch("quant.quant_signals.QuantEngine", return_value=mock_engine),
    ):
        resp = client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "AAPL"})
    assert resp.status_code == 200
    mock_engine.analyze_ticker.assert_not_called()

    item_id = _json(resp)["id"]
    _db.delete_watchlist_items(wl_id, [item_id])
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = 'AAPL'")
        conn.commit()
    finally:
        conn.close()


def _patch_scraper_body(text: str):
    return patch("accounts.account_scraper_engine._fetch_body", return_value=text)


@pytest.mark.api
def test_scraper_config_endpoints_reject_trading_account(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
        "scraper_url": "https://example.test/x.html", "scraper_selector": "#gf-price",
    })
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_test_endpoint_does_not_persist(client):
    account_id = _create_account(client, account_type="House")
    from db import database as _db
    before = _db.get_price_history(account_id)   # House creation seeds a purchase-value row — not the Test action's concern

    with _patch_scraper_body('<div id="gf-price">487000</div>'):
        resp = client.post(f"/api/accounts/{account_id}/scraper/test", json={
            "url": "https://example.test/house.html", "selector": "#gf-price",
        })
    assert resp.status_code == 200
    assert _json(resp)["price"] == 487000.0

    assert _db.get_price_history(account_id) == before
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_save_and_run_now_round_trip(client):
    account_id = _create_account(client, account_type="House")
    resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
        "scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price",
        "scrape_time": "03:00", "scraper_enabled": True,
    })
    assert resp.status_code == 200

    with _patch_scraper_body('<div id="gf-price">512345</div>'):
        resp = client.post(f"/api/accounts/{account_id}/scraper/run-now")
    assert resp.status_code == 200
    assert _json(resp)["price"] == 512345.0

    from db import database as _db
    history = _db.get_price_history(account_id)
    assert history and history[-1]["price"] == 512345.0

    from scheduling import scheduler_engine
    live_ids = {j.id for j in scheduler_engine.scheduler.get_jobs()}
    assert f"account_scraper_{account_id}_job" in live_ids

    _db.soft_delete_account(account_id)


def _headers_sent(mock_fetch) -> dict:
    return mock_fetch.call_args.args[1]


@pytest.mark.api
def test_scraper_headers_are_write_only_and_kept_when_omitted(client):
    from db import database as _db
    account_id = _create_account(client, account_type="House")
    base = {"scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price"}
    try:
        resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
            **base, "scraper_headers": {"Authorization": "Bearer s3cret"},
        })
        assert resp.status_code == 200

        listed = {a["id"]: a for a in _json(client.get("/api/accounts"))["accounts"]}[account_id]
        assert "scraper_headers" not in listed
        assert listed["scraper_headers_set"] is True
        assert "s3cret" not in client.get("/api/accounts").text
        assert "scraper_headers" not in _db.get_account(account_id)

        resp = client.put(f"/api/accounts/{account_id}/scraper-config", json=base)
        assert resp.status_code == 200
        assert _db.get_scraper_headers(account_id) == {"Authorization": "Bearer s3cret"}

        with _patch_scraper_body('<div id="gf-price">1</div>') as mock_fetch:
            assert client.post(f"/api/accounts/{account_id}/scraper/run-now").status_code == 200
        assert _headers_sent(mock_fetch)["Authorization"] == "Bearer s3cret"

        with _patch_scraper_body('<div id="gf-price">1</div>') as mock_fetch:
            resp = client.post(f"/api/accounts/{account_id}/scraper/test", json={
                "url": base["scraper_url"], "selector": base["scraper_selector"],
            })
        assert resp.status_code == 200
        assert _headers_sent(mock_fetch)["Authorization"] == "Bearer s3cret"

        with _patch_scraper_body('<div id="gf-price">1</div>') as mock_fetch:
            client.post(f"/api/accounts/{account_id}/scraper/test", json={
                "url": base["scraper_url"], "selector": base["scraper_selector"], "headers": {"Accept-Language": "en"},
            })
        assert "Authorization" not in _headers_sent(mock_fetch)
        assert _headers_sent(mock_fetch)["Accept-Language"] == "en"
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_config_rejects_http_url_and_disallowed_headers(client):
    from db import database as _db
    account_id = _create_account(client, account_type="House")
    base = {"scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price"}
    try:
        resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
            **base, "scraper_url": "http://example.test/house.html",
        })
        assert resp.status_code == 400
        assert "https" in _json(resp)["message"]

        resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
            **base, "scraper_headers": {"Host": "internal.example"},
        })
        assert resp.status_code == 400
        assert "not allowed" in _json(resp)["message"]
        assert _db.get_account(account_id)["scraper_url"] in (None, "")
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_test_endpoint_refuses_a_loopback_target_without_connecting(client):
    from db import database as _db
    account_id = _create_account(client, account_type="House")
    try:
        with patch("helpers.outbound_fetch_helpers._get_pinned") as pinned:
            resp = client.post(f"/api/accounts/{account_id}/scraper/test", json={
                "url": "https://127.0.0.1:8090/api/settings", "selector": "#gf-price",
            })
        assert resp.status_code == 422
        assert "not allowed" in _json(resp)["message"]
        pinned.assert_not_called()
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_headers_empty_object_clears_stored_headers(client):
    from db import database as _db
    account_id = _create_account(client, account_type="House")
    base = {"scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price"}
    try:
        client.put(f"/api/accounts/{account_id}/scraper-config", json={**base, "scraper_headers": {"Cookie": "a=b"}})
        client.put(f"/api/accounts/{account_id}/scraper-config", json={**base, "scraper_headers": {}})

        listed = {a["id"]: a for a in _json(client.get("/api/accounts"))["accounts"]}[account_id]
        assert listed["scraper_headers_set"] is False
        assert _db.get_scraper_headers(account_id) == {}
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_account_detail_page_does_not_embed_scraper_headers(client):
    from db import database as _db
    account_id = _create_account(client, account_type="House")
    try:
        client.put(f"/api/accounts/{account_id}/scraper-config", json={
            "scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price",
            "scraper_headers": {"Authorization": "Bearer pagesecret"},
        })
        resp = client.get(f"/accounts/{account_id}/house")
        assert resp.status_code == 200
        assert "pagesecret" not in resp.text
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_config_save_with_disabled_unregisters_job(client):
    account_id = _create_account(client, account_type="House")
    client.put(f"/api/accounts/{account_id}/scraper-config", json={
        "scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price",
        "scraper_enabled": True,
    })
    resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={
        "scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price",
        "scraper_enabled": False,
    })
    assert resp.status_code == 200

    from scheduling import scheduler_engine
    live_ids = {j.id for j in scheduler_engine.scheduler.get_jobs()}
    assert f"account_scraper_{account_id}_job" not in live_ids

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_history_import_csv_endpoint(client):
    account_id = _create_account(client, account_type="Pension")
    resp = client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "date;marketPrice\n2026-01-01;1.50\n2026-01-02;1.55\n",
    })
    assert resp.status_code == 200
    data = _json(resp)
    assert data["imported"] == 2

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_contribution_and_fee_endpoints(client):
    account_id = _create_account(client, account_type="Pension")
    client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "date;marketPrice\n2026-01-01;1.00\n",
    })
    resp = client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-01-01", "amount": 500.0,
    })
    assert resp.status_code == 200
    data = _json(resp)
    assert data["units"] == 500.0

    resp = client.post(f"/api/accounts/{account_id}/pension/fee", json={
        "txn_date": "2026-01-01", "units_after": 498.0,
    })
    assert resp.status_code == 200
    fee_data = _json(resp)
    assert fee_data["units_removed"] == 2.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_fee_endpoint_accepts_units_removed_directly(client):
    account_id = _create_account(client, account_type="Pension")
    client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "date;marketPrice\n2026-01-01;1.00\n",
    })
    client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-01-01", "amount": 500.0,
    })

    resp = client.post(f"/api/accounts/{account_id}/pension/fee", json={
        "txn_date": "2026-01-01", "units_removed": 2.0,
    })
    assert resp.status_code == 200
    assert _json(resp)["units_removed"] == 2.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_fee_endpoint_rejects_neither_or_both_units_args(client):
    account_id = _create_account(client, account_type="Pension")
    client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "date;marketPrice\n2026-01-01;1.00\n",
    })
    client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-01-01", "amount": 500.0,
    })

    resp = client.post(f"/api/accounts/{account_id}/pension/fee", json={"txn_date": "2026-01-01"})
    assert resp.status_code == 422

    resp = client.post(f"/api/accounts/{account_id}/pension/fee", json={
        "txn_date": "2026-01-01", "units_after": 498.0, "units_removed": 2.0,
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_endpoints_reject_non_pension_account(client):
    account_id = _create_account(client, account_type="House")
    resp = client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-01-01", "amount": 100.0, "unit_price": 1.0,
    })
    assert resp.status_code == 400

    resp = client.post(f"/api/accounts/{account_id}/pension/fee", json={
        "txn_date": "2026-01-01", "units_after": 1.0, "unit_price": 1.0,
    })
    assert resp.status_code == 400


@pytest.mark.api
def test_pension_benchmark_config_defaults_on_create(client):
    account_id = _create_account(client, account_type="Pension")
    resp = client.get(f"/api/accounts/{account_id}/benchmark-config")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["cpi_target_pct"] == 4.0
    tickers = {t["ticker"]: t["display_name"] for t in data["tickers"]}
    assert tickers == {"URTH": "MSCI World Index", "VWRL.L": "FTSE All-World Index"}

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_benchmark_config_save_roundtrip(client):
    account_id = _create_account(client, account_type="Pension")
    resp = client.put(f"/api/accounts/{account_id}/benchmark-config", json={
        "cpi_target_pct": 5.5,
        "tickers": [{"ticker": "spy", "display_name": "S&P 500"}],
    })
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"

    resp = client.get(f"/api/accounts/{account_id}/benchmark-config")
    data = _json(resp)
    assert data["cpi_target_pct"] == 5.5
    assert len(data["tickers"]) == 1
    assert data["tickers"][0]["ticker"] == "SPY"
    assert data["tickers"][0]["display_name"] == "S&P 500"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_benchmark_config_rejects_non_pension_account(client):
    account_id = _create_account(client, account_type="House")
    resp = client.get(f"/api/accounts/{account_id}/benchmark-config")
    assert resp.status_code == 400
    resp = client.put(f"/api/accounts/{account_id}/benchmark-config", json={"cpi_target_pct": 4.0, "tickers": []})
    assert resp.status_code == 400


@pytest.mark.api
def test_treasury_bill_buy_and_list_endpoints(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 1000.0, "purchase_price": 996.16,
        "maturity_date": "2026-07-29", "auto_reinvest": True,
    })
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    bill_id = data["bill_id"]

    resp = client.get(f"/api/accounts/{account_id}/treasury-bills")
    assert resp.status_code == 200
    bills = _json(resp)["treasury_bills"]
    assert len(bills) == 1
    assert bills[0]["id"] == bill_id
    assert bills[0]["face_value"] == 1000.0
    assert bills[0]["status"] == "Open"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_buy_stores_and_returns_indicative_ytm(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-09", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-08-06", "indicative_ytm": 3.72,
    })
    assert resp.status_code == 200

    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills[0]["indicative_ytm"] == pytest.approx(3.72)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_buy_rejects_purchase_price_above_face_value(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 1000.0, "purchase_price": 1000.0,
        "maturity_date": "2026-07-29",
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_buy_rejects_maturity_before_purchase(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-29", "face_value": 1000.0, "purchase_price": 996.16,
        "maturity_date": "2026-07-01",
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_endpoints_reject_non_trading_account(client):
    account_id = _create_account(client, account_type="House")
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 1000.0, "purchase_price": 996.16,
        "maturity_date": "2026-07-29",
    })
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_toggle_auto_reinvest_and_delete(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 1000.0, "purchase_price": 996.16,
        "maturity_date": "2026-07-29",
    })
    bill_id = _json(resp)["bill_id"]

    resp = client.put(f"/api/accounts/{account_id}/treasury-bills/{bill_id}", json={"auto_reinvest": True})
    assert resp.status_code == 200
    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills[0]["auto_reinvest"] == 1

    resp = client.delete(f"/api/accounts/{account_id}/treasury-bills/{bill_id}")
    assert resp.status_code == 200
    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills == []

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_confirm_ytm_with_real_rate_recomputes_face_value(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-07-29", "indicative_ytm": 3.72,
    })
    bill_id = _json(resp)["bill_id"]

    resp = client.post(f"/api/accounts/{account_id}/treasury-bills/{bill_id}/confirm-ytm", json={"confirmed_ytm": 4.0})
    assert resp.status_code == 200
    data = _json(resp)
    assert data["indicative_ytm"] == 4.0
    assert data["face_value"] != 501.43

    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills[0]["ytm_confirmed"] == 1
    assert bills[0]["indicative_ytm"] == 4.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_confirm_ytm_keep_estimate_leaves_face_value_unchanged(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-07-29", "indicative_ytm": 3.72,
    })
    bill_id = _json(resp)["bill_id"]

    resp = client.post(f"/api/accounts/{account_id}/treasury-bills/{bill_id}/confirm-ytm", json={"confirmed_ytm": None})
    assert resp.status_code == 200
    data = _json(resp)
    assert data["face_value"] == pytest.approx(501.43)
    assert data["indicative_ytm"] == pytest.approx(3.72)

    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills[0]["ytm_confirmed"] == 1

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_edit_endpoint_accepts_direct_face_value(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-07-29", "indicative_ytm": 3.72,
    })
    bill_id = _json(resp)["bill_id"]

    resp = client.post(f"/api/accounts/{account_id}/treasury-bills/{bill_id}/confirm-ytm", json={"face_value": 502.0})
    assert resp.status_code == 200
    assert _json(resp)["face_value"] == 502.0

    bills = _json(client.get(f"/api/accounts/{account_id}/treasury-bills"))["treasury_bills"]
    assert bills[0]["face_value"] == 502.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_treasury_bill_edit_after_maturity_corrects_cash_via_api(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-05-01", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-05-29", "indicative_ytm": 3.72,
    })
    bill_id = _json(resp)["bill_id"]

    from accounts import treasury_bill_engine as tbe
    tbe.sweep_matured_bills()

    resp = client.post(f"/api/accounts/{account_id}/treasury-bills/{bill_id}/confirm-ytm", json={"confirmed_ytm": 4.0})
    assert resp.status_code == 200
    corrected_face_value = _json(resp)["face_value"]
    assert corrected_face_value != 501.43

    from accounts.accounts_engine import cash_balance
    assert cash_balance(account_id) == pytest.approx(2000.0 - 500.0 + corrected_face_value)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_generic_transaction_endpoints_reject_tbill_ticker(client):
    account_id = _create_account(client, initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-07-01", "face_value": 1000.0, "purchase_price": 996.16,
        "maturity_date": "2026-07-29",
    })
    txn_id = _json(resp)["txn_id"]

    resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={
        "txn_type": "Buy", "txn_date": "2026-07-01", "ticker": "TBILL-999", "quantity": 1, "unit_price": 1.0,
    })
    assert resp.status_code == 422

    resp = client.delete(f"/api/accounts/{account_id}/transactions/{txn_id}")
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_at_date_endpoint(client):
    account_id = _create_account(client, account_type="Pension")
    client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "date;marketPrice\n2026-01-01;1.50\n2026-01-10;1.60\n",
    })
    resp = client.get(f"/api/accounts/{account_id}/price-history/at-date?date=2026-01-05")
    assert resp.status_code == 200
    assert _json(resp)["price"] == 1.5

    resp = client.get(f"/api/accounts/{account_id}/price-history/at-date?date=2025-01-01")
    assert _json(resp)["price"] is None

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_at_date_endpoint_rejects_trading_account(client):
    account_id = _create_account(client)
    resp = client.get(f"/api/accounts/{account_id}/price-history/at-date?date=2026-01-05")
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_units_as_of_endpoint(client):
    account_id = _create_account(client, account_type="Pension")
    client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-01-01", "amount": 500.0, "unit_price": 1.0,
    })
    resp = client.get(f"/api/accounts/{account_id}/pension/units-as-of?date=2026-01-01")
    assert resp.status_code == 200
    assert _json(resp)["units"] == 500.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_start_date_create_and_update_roundtrip(client):
    resp = client.post("/api/accounts", json={
        "name": "PensionStartDateApiAcc", "currency": "GBP", "account_type": "Pension",
        "pension_start_date": "2015-03-01",
    })
    account_id = _json(resp)["id"]

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["pension_start_date"] == "2015-03-01"

    client.put(f"/api/accounts/{account_id}", json={
        "name": "PensionStartDateApiAcc", "currency": "GBP", "account_type": "Pension",
        "pension_start_date": "2016-04-01",
    })
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["pension_start_date"] == "2016-04-01"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_opening_balance_units_create_and_update_roundtrip(client):
    resp = client.post("/api/accounts", json={
        "name": "OpeningBalanceUnitsApiAcc", "currency": "GBP", "account_type": "Pension",
        "opening_balance_units": 3125.5,
    })
    account_id = _json(resp)["id"]

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["opening_balance_units"] == 3125.5

    client.put(f"/api/accounts/{account_id}", json={
        "name": "OpeningBalanceUnitsApiAcc", "currency": "GBP", "account_type": "Pension",
        "opening_balance_units": 4000.0,
    })
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["opening_balance_units"] == 4000.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_ticker_label_create_and_update_roundtrip(client):
    resp = client.post("/api/accounts", json={
        "name": "PensionLabelApiAcc", "currency": "GBP", "account_type": "Pension",
        "pension_ticker_label": "My Workplace Pension",
    })
    account_id = _json(resp)["id"]

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["pension_ticker_label"] == "My Workplace Pension"

    client.put(f"/api/accounts/{account_id}", json={
        "name": "PensionLabelApiAcc", "currency": "GBP", "account_type": "Pension",
        "pension_ticker_label": "Renamed Pension",
    })
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["pension_ticker_label"] == "Renamed Pension"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_list_accounts_includes_scraper_last_status(client):
    account_id = _create_account(client, account_type="House")
    client.put(f"/api/accounts/{account_id}/scraper-config", json={
        "scraper_url": "https://example.com", "scraper_selector": "#price", "scraper_enabled": True,
    })

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["scraper_last_status"] is None   # scraper job has never run yet

    from db import database as _db
    conn = _db.get_connection()
    conn.execute(
        "INSERT INTO scheduler_run_log (job_id, last_run, last_status) VALUES (?, datetime('now'), 'success')",
        (f"account_scraper_{account_id}_job",)
    )
    conn.commit()
    conn.close()
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["scraper_last_status"] == "success"

    conn = _db.get_connection()
    conn.execute(
        "UPDATE scheduler_run_log SET last_status = 'error' WHERE job_id = ?",
        (f"account_scraper_{account_id}_job",)
    )
    conn.commit()
    conn.close()
    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["scraper_last_status"] == "error"

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_list_accounts_includes_current_balance_for_pension_and_house(client):
    """The tile shows the live equity value ('Current Balance'), not the static initial_cash —
    computed for Pension and House, where the account's own scraped price is the source of truth."""
    pension_id = _create_account(client, account_type="Pension", opening_balance_units=100.0, initial_cash=200.0)
    house_id = _create_account(client, account_type="House", initial_cash=300000.0)
    trading_id = _create_account(client, account_type="Trading")

    resp = client.get("/api/accounts")
    accounts = _json(resp)["accounts"]
    pension_acc = next(a for a in accounts if a["id"] == pension_id)
    house_acc = next(a for a in accounts if a["id"] == house_id)
    trading_acc = next(a for a in accounts if a["id"] == trading_id)

    assert pension_acc["current_balance"] == 200.0   # no scraped price yet — falls back to cost basis
    assert house_acc["current_balance"] == 300000.0  # House's purchase value seeds account_price_history
    assert "current_balance" not in trading_acc

    from db import database as _db
    _db.soft_delete_account(pension_id)
    _db.soft_delete_account(house_id)
    _db.soft_delete_account(trading_id)


@pytest.mark.api
def test_list_accounts_includes_holdings_count_equity_value_cash_balance_for_trading(client):
    trading_id = _create_account(client, account_type="Trading", initial_cash=1000.0)
    client.post(f"/api/accounts/{trading_id}/transactions", json={
        "txn_type": "Buy", "txn_date": "2026-01-01", "ticker": "AAPL", "currency": "USD",
        "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
    })

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == trading_id)
    assert acc["holdings_count"] == 1
    assert "equity_value" in acc
    assert "cash_balance" in acc

    from db import database as _db
    _db.soft_delete_account(trading_id)


@pytest.mark.api
def test_list_accounts_includes_watchlist_count_and_breakdown(client):
    from db import database as _db
    wl = _db.get_watchlist_account()
    _db.add_watchlist_item(wl["id"], "AAPL", quote_type="EQUITY")
    _db.add_watchlist_item(wl["id"], "VUSA.L", quote_type="ETF")

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == wl["id"])
    assert acc["watchlist_count"] == 2
    assert acc["watchlist_breakdown"] == {"equity": 1, "etf": 1, "fund": 0, "other": 0}

    _db.remove_watchlist_ticker(wl["id"], "AAPL")
    _db.remove_watchlist_ticker(wl["id"], "VUSA.L")


@pytest.mark.api
def test_creating_pension_account_with_opening_balance_creates_real_holding(client):
    """Regression: opening_balance_units entered via the API must actually show up as units held,
    not just sit on the account row — otherwise Admin Fee has nothing to deduct from."""
    resp = client.post("/api/accounts", json={
        "name": "OpeningBalanceHoldingAcc", "currency": "GBP", "account_type": "Pension",
        "initial_cash": 70000.0, "opening_balance_units": 70000.0, "opened_date": "2024-01-01",
    })
    account_id = _json(resp)["id"]

    resp = client.get(f"/api/accounts/{account_id}/pension/units-as-of?date=2024-01-01")
    assert _json(resp)["units"] == 70000.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_editing_pension_opening_balance_updates_holding_not_duplicates(client):
    account_id = _create_account(client, account_type="Pension", initial_cash=1000.0, opening_balance_units=1000.0)

    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "API Test Account", "currency": "GBP", "account_type": "Pension",
        "initial_cash": 2000.0, "opening_balance_units": 1000.0,
    })
    assert resp.status_code == 200

    resp = client.get(f"/api/accounts/{account_id}/transactions")
    buys = [t for t in _json(resp)["transactions"] if t["txn_type"] == "Buy"]
    assert len(buys) == 1
    assert buys[0]["unit_price"] == 2.0

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_creating_house_account_seeds_purchase_price_history(client):
    resp = client.post("/api/accounts", json={
        "name": "HousePurchaseApiAcc", "currency": "GBP", "account_type": "House",
        "initial_cash": 300000.0, "opened_date": "2020-03-15",
    })
    account_id = _json(resp)["id"]

    from db import database as _db
    history = _db.get_price_history(account_id)
    assert len(history) == 1
    assert history[0]["price_date"] == "2020-03-15"
    assert history[0]["price"] == 300000.0
    assert history[0]["source"] == "purchase"

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_editing_house_purchase_value_updates_price_history_in_place(client):
    account_id = _create_account(client, account_type="House", initial_cash=300000.0, opened_date="2020-03-15")

    client.put(f"/api/accounts/{account_id}", json={
        "name": "API Test Account", "currency": "GBP", "account_type": "House",
        "initial_cash": 325000.0, "opened_date": "2020-03-15",
    })

    from db import database as _db
    history = _db.get_price_history(account_id)
    assert len(history) == 1
    assert history[0]["price"] == 325000.0

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_account_rejects_changing_account_type_between_real_types(client):
    """account_type is immutable after creation for every type, not just Watchlist — changing it
    could silently corrupt the ledger (e.g. House->Pension would expose a non-existent synthetic
    holding ticker)."""
    account_id = _create_account(client, account_type="Trading")
    resp = client.put(f"/api/accounts/{account_id}", json={
        "name": "API Test Account", "currency": "GBP", "account_type": "House",
    })
    assert resp.status_code == 400

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert acc["account_type"] == "Trading"   # unchanged

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_config_rejects_non_trading_account(client):
    account_id = _create_account(client, account_type="House")
    resp = client.put(f"/api/accounts/{account_id}/autotopup-config", json={
        "enabled": True, "amount": 100.0, "frequency": "monthly", "day_of_month": 26,
    })
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_config_validates_required_fields_when_enabling(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}/autotopup-config", json={"enabled": True})
    assert resp.status_code == 400

    resp = client.put(f"/api/accounts/{account_id}/autotopup-config", json={
        "enabled": True, "amount": 50.0, "frequency": "weekly", "day_of_week": 6,
    })
    assert resp.status_code == 400

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_config_save_registers_and_unregister_disable(client):
    account_id = _create_account(client)
    resp = client.put(f"/api/accounts/{account_id}/autotopup-config", json={
        "enabled": True, "amount": 300.0, "frequency": "monthly", "day_of_month": 26,
    })
    assert resp.status_code == 200

    from scheduling import scheduler_engine
    live_ids = {j.id for j in scheduler_engine.scheduler.get_jobs()}
    assert f"account_autotopup_{account_id}_job" in live_ids

    resp = client.put(f"/api/accounts/{account_id}/autotopup-config", json={"enabled": False})
    assert resp.status_code == 200
    live_ids = {j.id for j in scheduler_engine.scheduler.get_jobs()}
    assert f"account_autotopup_{account_id}_job" not in live_ids

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_job_runner_creates_pending_not_a_transaction(client):
    """Direct runner-level test per AGENTS.md — exercising only the engine wouldn't catch a
    wiring bug in the job function itself. notify() is mocked, same as
    test_run_account_value_snapshot_notifies_on_success_and_failure, so this doesn't fire a real
    Nextcloud message — account_autotopup_status defaults to nextcloud_talk=True."""
    account_id = _create_account(client, initial_cash=500.0)
    client.put(f"/api/accounts/{account_id}/autotopup-config", json={
        "enabled": True, "amount": 200.0, "frequency": "monthly", "day_of_month": 26,
    })

    from scheduling import scheduler_jobs
    with patch("scheduling.scheduler_jobs.notify"):
        scheduler_jobs._run_account_topup_job(account_id)

    from db import database as _db
    pending = _db.get_unresolved_pending_topups(account_id)
    assert len(pending) == 1
    assert pending[0]["expected_amount"] == 200.0

    from accounts.accounts_engine import account_summary
    assert account_summary(account_id)["cash_balance"] == 500.0   # unchanged until confirmed

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_confirm_posts_cash_transaction_and_updates_balance(client):
    account_id = _create_account(client, initial_cash=1000.0)
    from db import database as _db
    pending_id = _db.create_pending_topup(account_id, "2026-06-26", 250.0)

    resp = client.post(f"/api/accounts/{account_id}/autotopup/confirm", json={
        "pending_id": pending_id, "amount": 252.0, "txn_date": "2026-06-27",
    })
    assert resp.status_code == 200
    txn_id = _json(resp)["txn_id"]

    from accounts.accounts_engine import account_summary
    assert account_summary(account_id)["cash_balance"] == 1252.0

    pending = _db.get_pending_topup(pending_id)
    assert pending["status"] == "confirmed"
    assert pending["txn_id"] == txn_id
    assert pending["confirmed_amount"] == 252.0

    assert _db.get_unresolved_pending_topups(account_id) == []
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_confirm_rejects_already_resolved_pending(client):
    account_id = _create_account(client)
    from db import database as _db
    pending_id = _db.create_pending_topup(account_id, "2026-06-26", 100.0)
    client.post(f"/api/accounts/{account_id}/autotopup/dismiss", json={"pending_id": pending_id})

    resp = client.post(f"/api/accounts/{account_id}/autotopup/confirm", json={
        "pending_id": pending_id, "amount": 100.0, "txn_date": "2026-06-27",
    })
    assert resp.status_code == 400

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_confirm_rejects_pending_id_belonging_to_another_account(client):
    """A pending row created for one account must not be confirmable/dismissable through a
    different account's URL — the route's account_id must be cross-checked, not just used for
    the Trading-type gate."""
    account_a = _create_account(client, initial_cash=0.0)
    account_b = _create_account(client, initial_cash=0.0)
    from db import database as _db
    pending_id = _db.create_pending_topup(account_a, "2026-06-26", 100.0)

    resp = client.post(f"/api/accounts/{account_b}/autotopup/confirm", json={
        "pending_id": pending_id, "amount": 100.0, "txn_date": "2026-06-27",
    })
    assert resp.status_code == 400

    resp = client.post(f"/api/accounts/{account_b}/autotopup/dismiss", json={"pending_id": pending_id})
    assert resp.status_code == 400

    assert _db.get_pending_topup(pending_id)["status"] == "pending"

    _db.soft_delete_account(account_a)
    _db.soft_delete_account(account_b)


@pytest.mark.api
def test_autotopup_dismiss_does_not_post_a_transaction(client):
    account_id = _create_account(client, initial_cash=1000.0)
    from db import database as _db
    pending_id = _db.create_pending_topup(account_id, "2026-06-26", 250.0)

    resp = client.post(f"/api/accounts/{account_id}/autotopup/dismiss", json={"pending_id": pending_id})
    assert resp.status_code == 200

    from accounts.accounts_engine import account_summary
    assert account_summary(account_id)["cash_balance"] == 1000.0
    assert _db.get_pending_topup(pending_id)["status"] == "dismissed"

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_autotopup_pending_topups_stack_and_resolve_independently(client):
    account_id = _create_account(client)
    from db import database as _db
    pid1 = _db.create_pending_topup(account_id, "2026-05-26", 100.0)
    pid2 = _db.create_pending_topup(account_id, "2026-06-26", 100.0)

    unresolved = _db.get_unresolved_pending_topups(account_id)
    assert [p["id"] for p in unresolved] == [pid1, pid2]   # oldest first

    client.post(f"/api/accounts/{account_id}/autotopup/dismiss", json={"pending_id": pid1})
    unresolved = _db.get_unresolved_pending_topups(account_id)
    assert [p["id"] for p in unresolved] == [pid2]

    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_list_accounts_includes_pending_actions_for_trading(client):
    account_id = _create_account(client)
    from db import database as _db
    _db.create_pending_topup(account_id, "2026-06-26", 100.0)

    resp = client.get("/api/accounts")
    acc = next(a for a in _json(resp)["accounts"] if a["id"] == account_id)
    assert [i["kind"] for i in acc["pending_actions"]] == ["autotopup"]

    _db.soft_delete_account(account_id)


# ── Home Assistant integration endpoints ──────────────────────────────────────

@pytest.mark.api
def test_portfolio_totals_happy_path_with_trading_account(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="PortfolioTotalsAcc")

    resp = client.get("/api/accounts/portfolio-totals")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    for key in (
        "account_count", "base_currency", "current_value", "total_investment",
        "portfolio_gain", "portfolio_gain_fx", "unrealized_pnl", "twr_pct",
        "twr_fx_pct", "portfolio_dividends",
    ):
        assert key in data, f"Missing '{key}' in portfolio-totals response: {data}"
    assert data["account_count"] >= 1

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_ha_reads_use_persisted_fx_quote_instead_of_awaiting_yahoo(client):
    import time
    from db import database as _db
    from db.helpers import upsert_fx_quote
    from data_sources.yahoo_engine import yahoo_engine

    conn = None
    try:
        conn = _db.get_connection()
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker IN ('USDGBP=X', 'GBPUSD=X')")
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES ('ZZHAFX', 100.0, 'USD')"
        )
        conn.commit()
    finally:
        if conn:
            conn.close()
    upsert_fx_quote("USDGBP=X", 0.8, time.time() - 1800)
    account_id = _db.create_account("HaFxAcc", "GBP")
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="ZZHAFX", currency="USD",
                        quantity=1, unit_price=90, exchange_rate=0.8)
    try:
        with patch.object(yahoo_engine, "get_fx_rate", side_effect=AssertionError("awaited live FX")):
            holdings = _json(client.get("/api/accounts/holdings-list"))["holdings"]
            assert client.get("/api/accounts/portfolio-totals").status_code == 200
            assert client.get("/api/accounts/other-accounts-list").status_code == 200
        row = next(r for r in holdings if r["ticker"] == "ZZHAFX")
        assert row["market_price_in_base_currency"] == pytest.approx(80.0)
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_portfolio_totals_zero_trading_accounts_returns_all_zero_shape(client):
    from db import database as _db
    for acc in _db.get_accounts():
        if acc["account_type"] == "Trading":
            _db.soft_delete_account(acc["id"])

    resp = client.get("/api/accounts/portfolio-totals")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["account_count"] == 0
    assert data["current_value"] == 0.0
    assert data["total_investment"] == 0.0
    assert data["portfolio_gain"] == 0.0
    assert data["portfolio_gain_pct"] is None
    assert data["twr_pct"] is None


@pytest.mark.api
def test_refresh_now_completes_before_responding(client):
    # The Home Assistant "Refresh Data" button re-polls its coordinator immediately after this
    # call returns, so the portfolio-holdings fetch must be genuinely finished (not just queued)
    # by response time. The Markets page registry warm-up is a second, background-task call.
    with patch("api.routes_accounts.held_tickers_lightweight", return_value=["ZZHELD"]), \
         patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("api.routes_accounts.refresh_performance_cache") as mock_refresh:
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert mock_fetch.call_count == 2
    mock_refresh.assert_not_called()  # no Trading accounts created in this test


@pytest.mark.api
@pytest.mark.parametrize("method, path, patch_target, stub_result, kwargs", [
    ("post", "/api/accounts/refresh-now", "api.routes_accounts.held_tickers_lightweight", [], {}),
    ("post", "/api/accounts/1/import-csv", "api.routes_accounts.get_account", None,
     {"files": {"file": ("activity.csv", b"Title,Type,Timestamp\n", "text/csv")}}),
], ids=["refresh-now-holdings-read", "import-csv-account-lookup"])
def test_accounts_blocking_call_does_not_stall_unrelated_request(
    client, method, path, patch_target, stub_result, kwargs,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered = Event()
    release = Event()

    def stalled_call(*args, **kw):
        entered.set()
        assert release.wait(10)
        return stub_result

    with patch(patch_target, side_effect=stalled_call), \
         patch("api.routes_accounts._run_refresh_now"), \
         patch("api.routes_accounts._refresh_markets_registry"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(lambda: client.request(method, path, **kwargs))
            try:
                assert entered.wait(10)
                unrelated = pool.submit(client.get, "/static/css/styles.css")
                assert unrelated.result(timeout=3).status_code == 200
                assert not slow.done()
            finally:
                release.set()
            assert slow.result(timeout=20).status_code in (200, 404)


@pytest.mark.api
def test_refresh_now_invokes_background_task_functions(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="RefreshNowAcc")

    with patch("api.routes_accounts.held_tickers_lightweight", return_value=["ZZHELD"]), \
         patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("api.routes_accounts.refresh_performance_cache") as mock_refresh, \
         patch("api.routes_accounts.notify") as mock_notify:
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"
    assert mock_fetch.call_count == 2
    mock_refresh.assert_called_once_with(account_id)
    mock_notify.assert_called_once()
    assert mock_notify.call_args[0][0] == "ha_refresh_now_status"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("fetched, message, level, order", [
    (True, "Refresh complete.", "info", ["performance", "notify", "registry"]),
    (False, "Live prices were not refreshed", "warning", ["notify", "performance", "registry"]),
])
def test_refresh_now_waits_for_the_prices_and_answers_first_when_they_were_not_refreshed(client, fetched, message, level, order):
    from constants import HA_REFRESH_WAIT_SECONDS
    steps = []
    with patch("api.routes_accounts.held_tickers_lightweight", return_value=["ZZWAIT"]), \
         patch("api.routes_accounts.fetch_and_save_pulse", return_value=fetched) as mock_fetch, \
         patch("api.routes_accounts._refresh_fx_and_performance", side_effect=lambda tickers: steps.append("performance")), \
         patch("api.routes_accounts._refresh_markets_registry", side_effect=lambda: steps.append("registry")), \
         patch("api.routes_accounts.notify", side_effect=lambda *a, **k: steps.append("notify")) as mock_notify:
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success" and _json(resp)["message"].startswith(message)
    mock_fetch.assert_called_once_with(["ZZWAIT"], wait_seconds=HA_REFRESH_WAIT_SECONDS)
    mock_notify.assert_called_once()
    assert mock_notify.call_args.kwargs["level"] == level
    assert steps == order


@pytest.mark.api
def test_refresh_now_reports_a_failure_in_the_part_after_the_answer(client):
    with patch("api.routes_accounts.held_tickers_lightweight", return_value=["ZZWAIT"]), \
         patch("api.routes_accounts.fetch_and_save_pulse", return_value=False), \
         patch("api.routes_accounts._refresh_fx_and_performance", side_effect=RuntimeError("FX refresh failed")), \
         patch("api.routes_accounts.notify") as mock_notify:
        assert client.post("/api/accounts/refresh-now").status_code == 200
    assert [c.kwargs["level"] for c in mock_notify.call_args_list] == ["warning", "error"]


@pytest.mark.api
def test_refresh_now_without_holdings_does_not_wait_for_a_price_fetch(client):
    with patch("api.routes_accounts.held_tickers_lightweight", return_value=[]), \
         patch("api.routes_accounts._refresh_fx_and_performance"), \
         patch("api.routes_accounts._refresh_markets_registry"), \
         patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch:
        assert _json(client.post("/api/accounts/refresh-now"))["message"] == "Refresh complete."
    mock_fetch.assert_not_called()


@pytest.mark.api
def test_refresh_now_also_warms_markets_page_registry_cache(client):
    # A single HA-triggered refresh should also fetch the Markets page's full ticker registry
    # (not just portfolio holdings), so open Markets tabs see fresh data on their next poll.
    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch:
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 200
    from markets.markets_engine import registry_lookup_tickers
    registry_call = next(
        (c for c in mock_fetch.call_args_list if c.args and c.args[0] == registry_lookup_tickers()),
        None,
    )
    assert registry_call is not None


@pytest.mark.api
def test_holdings_list_triggers_background_refresh_for_stale_held_ticker(client):
    """Regression test: polling GET /accounts/holdings-list (what the Home Assistant
    integration polls) must itself trigger a real Yahoo Finance refresh for a held ticker
    whose market_pulse_cache is due — not just read whatever's already cached."""
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="HoldingsListRefreshTriggerAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZTRIGGERREF",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.is_exchange_open", return_value=True):
        resp = client.get("/api/accounts/holdings-list")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert "ZZTRIGGERREF" in mock_fetch.call_args[0][0]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holdings_list_does_not_trigger_refresh_for_cached_ticker_when_market_closed(client):
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="HoldingsListNoRefreshAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZNOTRIGGERREF",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })
    import time
    from db import database as _db
    conn = _db.get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO market_pulse_cache "
        "(ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
        "VALUES ('ZZNOTRIGGERREF', 'ZZNOTRIGGERREF', 100.0, 0, 0, 1, ?)",
        (time.time() - 3600,),
    )
    conn.commit()
    conn.close()

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.get_exchange_session_state", return_value="closed"):
        resp = client.get("/api/accounts/holdings-list")
    assert resp.status_code == 200
    mock_fetch.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holdings_list_bootstraps_missing_ticker_even_when_market_closed(client):
    # Weekend/restart regression: a held ticker with no market_pulse_cache row at all must
    # still get refreshed even while the market is closed, or it can never self-heal.
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="HoldingsListBootstrapAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZBOOTSTRAPREF",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.get_exchange_session_state", return_value="closed"):
        resp = client.get("/api/accounts/holdings-list")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert "ZZBOOTSTRAPREF" in mock_fetch.call_args[0][0]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_portfolio_totals_triggers_background_refresh_for_stale_held_ticker(client):
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="PortfolioTotalsRefreshTriggerAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZPTTRIGGERREF",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.is_exchange_open", return_value=True):
        resp = client.get("/api/accounts/portfolio-totals")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert "ZZPTTRIGGERREF" in mock_fetch.call_args[0][0]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_refresh_is_followed_by_a_portfolio_totals_refresh(client):
    """Without the follow-up, every poll that triggers a price fetch finds a changed fingerprint and serves the previous figures, so Home Assistant would run one poll behind all market hours (LR-10)."""
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="PriceRefreshTotalsFollowUpAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZPTFOLLOWUP",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    order = []
    with patch("api.routes_accounts.fetch_and_save_pulse", side_effect=lambda *a, **k: order.append("fetch")), \
         patch("api.routes_accounts.queue_portfolio_totals_refresh", side_effect=lambda: order.append("refresh")), \
         patch("accounts.accounts_engine.market_session_helpers.is_exchange_open", return_value=True):
        resp = client.get("/api/accounts/portfolio-totals")
    assert resp.status_code == 200
    assert order == ["fetch", "refresh"]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("path", ["/api/accounts/portfolio-totals", "/api/accounts/list-with-metrics", "/api/accounts/holdings-list"])
def test_the_staleness_check_waits_until_the_answer_is_built(client, path):
    from fastapi import BackgroundTasks

    queued = []
    with patch("api.routes_accounts.tickers_needing_refresh") as check, \
         patch.object(BackgroundTasks, "add_task", lambda self, task, *args: queued.append(task.__name__)):
        assert client.get(path).status_code == 200
    check.assert_not_called()
    assert queued == ["_refresh_stale_held_prices"]


@pytest.mark.api
def test_no_portfolio_totals_refresh_is_queued_when_no_price_fetch_is_due(client):
    with patch("api.routes_accounts.tickers_needing_refresh", return_value=[]), \
         patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("api.routes_accounts.queue_portfolio_totals_refresh") as mock_queue:
        resp = client.get("/api/accounts/portfolio-totals")
    assert resp.status_code == 200
    mock_fetch.assert_not_called()
    mock_queue.assert_not_called()


@pytest.mark.api
def test_list_with_metrics_triggers_background_refresh_for_stale_held_ticker(client):
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="ListWithMetricsRefreshTriggerAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZLWMTRIGGERREF",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.is_exchange_open", return_value=True):
        resp = client.get("/api/accounts/list-with-metrics")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert "ZZLWMTRIGGERREF" in mock_fetch.call_args[0][0]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_refresh_now_excludes_treasury_bill_synthetic_ticker(client):
    # TBILL-{txn_id} has no Yahoo Finance listing (see AGENTS.md's Treasury Bill section) —
    # the "Refresh Data" button must not pass it to fetch_and_save_pulse.
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="RefreshNowTBillAcc", initial_cash=2000.0)
    resp = client.post(f"/api/accounts/{account_id}/treasury-bills", json={
        "purchase_date": "2026-05-01", "face_value": 501.43, "purchase_price": 500.0,
        "maturity_date": "2026-05-29", "indicative_ytm": 3.72,
    })
    assert resp.status_code == 200

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("api.routes_accounts.refresh_performance_cache"):
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 200
    portfolio_call_tickers = mock_fetch.call_args_list[0].args[0]
    assert not any(t.startswith("TBILL-") for t in portfolio_call_tickers)

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_refresh_now_notifies_error_on_failure(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="RefreshNowFailAcc")

    with patch("api.routes_accounts.held_tickers_lightweight", return_value=["ZZHELD"]), \
         patch("api.routes_accounts.fetch_and_save_pulse", side_effect=RuntimeError("boom")), \
         patch("api.routes_accounts.notify") as mock_notify:
        resp = client.post("/api/accounts/refresh-now")
    assert resp.status_code == 500
    assert _json(resp)["status"] == "error"
    mock_notify.assert_called_once()
    assert mock_notify.call_args[0][0] == "ha_refresh_now_status"
    assert mock_notify.call_args[0][1] == "Error"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_accounts_list_with_metrics_happy_path_with_trading_account(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="AcctListMetricsAcc")

    resp = client.get("/api/accounts/list-with-metrics")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["base_currency"]
    assert isinstance(data["accounts"], list)
    row = next(r for r in data["accounts"] if r["account_id"] == account_id)
    for key in (
        "account_id", "name", "cash_balance", "equity_value", "unrealized_pnl",
        "realized_pnl", "dividend_income", "interest_income",
        "gain_1d", "gain_1w", "gain_1m", "gain_3m", "gain_1y", "mwrr_pct",
        "priced_at_cost_count",
    ):
        assert key in row, f"Missing '{key}' in list-with-metrics account row: {row}"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_accounts_list_with_metrics_zero_trading_accounts_returns_empty_list(client):
    from db import database as _db
    for acc in _db.get_accounts():
        if acc["account_type"] == "Trading":
            _db.soft_delete_account(acc["id"])

    resp = client.get("/api/accounts/list-with-metrics")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["accounts"] == []


@pytest.mark.api
def test_api_holdings_list_status_success(client):
    with patch("api.routes_accounts.resnapshot_account"), \
         patch("universe.profile_engine.update_single_profile"):
        account_id = _create_account(client, name="HoldingsListAcc")
        client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "ZZHOLDLIST",
            "currency": "GBP", "quantity": 5, "unit_price": 100.0, "exchange_rate": 1.0,
            "update_cash": True,
        })

    resp = client.get("/api/accounts/holdings-list")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["base_currency"]
    row = next(r for r in data["holdings"] if r["ticker"] == "ZZHOLDLIST" and r["account_id"] == account_id)
    for key in (
        "account_id", "account_name", "ticker", "shares", "market_value", "total_investment",
        "gain_value", "gain_pct", "profit_and_loss", "accumulated_dividends", "trend_vs_buy",
        "asset_class", "data_source", "market_change_24h", "market_change_pct_24h",
        "pre_market_change_pct", "post_market_change_pct", "extended_quote_time", "rsi",
        "trend_50d", "trend_200d", "next_earnings_date", "low_limit_set", "high_limit_set",
        "low_limit_reached", "high_limit_reached",
    ):
        assert key in row, f"Missing '{key}' in holdings-list row: {row}"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_api_other_accounts_list_status_success(client):
    account_id = _create_account(client, name="OtherAcctsApiPension", account_type="Pension")
    client.post(f"/api/accounts/{account_id}/pension/contribution", json={
        "txn_date": "2026-06-01", "amount": 150.0, "unit_price": 1.5,
    })

    resp = client.get("/api/accounts/other-accounts-list")
    assert resp.status_code == 200
    data = _json(resp)
    assert data["status"] == "success"
    assert data["base_currency"]
    row = next(r for r in data["accounts"] if r["account_id"] == account_id)
    for key in ("account_id", "name", "account_type", "currency", "current_value", "performance", "last_updated"):
        assert key in row, f"Missing '{key}' in other-accounts-list row: {row}"
    assert row["account_type"] == "Pension"

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_api_holding_price_limit_and_watchlist_removal_are_logged_as_dashboard(client):
    from db.database import get_connection
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitLogAcc")
    _post_txn(client, account_id, "Buy", "ZZLIMITLOG", 5)
    assert client.post("/api/accounts/holding-price-limit", json={"account_id": account_id, "ticker": "ZZLIMITLOG", "low_limit": 10.0}).status_code == 200
    assert client.post("/api/accounts/holding-price-limit", json={"account_id": account_id, "ticker": "ZZLIMITLOG", "low_limit": 10.0}).status_code == 200
    assert client.post("/api/accounts/holding-price-limit", json={"account_id": account_id, "ticker": "ZZLIMITLOG", "low_limit": None}).status_code == 200
    conn = get_connection()
    try:
        logged = [(r["kind"], r["old_low"], r["new_low"], r["source"]) for r in conn.execute("SELECT * FROM watchlist_target_changes WHERE ticker = 'ZZLIMITLOG' ORDER BY id")]
    finally:
        conn.close()
    assert logged == [("target_set", None, 10.0, "dashboard"), ("target_clear", 10.0, None, "dashboard")]
    _drop_limit_rows(account_id)


@pytest.mark.api
def test_api_set_holding_price_limit_low_only_does_not_clear_high(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitApiAcc")
    _post_txn(client, account_id, "Buy", "ZZLIMITAPI", 5)

    resp1 = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZLIMITAPI", "low_limit": 10.0,
    })
    assert resp1.status_code == 200
    assert _json(resp1)["status"] == "success"

    resp2 = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZLIMITAPI", "high_limit": 20.0,
    })
    assert resp2.status_code == 200
    assert _json(resp2)["status"] == "success"

    from db.account_store import get_all_holding_price_limits
    limits = get_all_holding_price_limits()[(account_id, "ZZLIMITAPI")]
    assert limits["low_limit"] == 10.0
    assert limits["high_limit"] == 20.0

    _drop_limit_rows(account_id)
    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_refresh_now_awaits_fx_and_reports_fx_failure(client, monkeypatch):
    completed = []
    refreshed_accounts = []
    monkeypatch.setattr("api.routes_accounts.get_accounts", lambda: [{"id": 7, "account_type": "Trading"}])
    monkeypatch.setattr("api.routes_accounts.refresh_performance_cache", refreshed_accounts.append)
    monkeypatch.setattr("accounts.accounts_engine.native_currencies", lambda tickers: {"ZZFX": "USD"})
    def refresh(currencies):
        completed.extend(currencies)
    monkeypatch.setattr("helpers.portfolio_service.refresh_fx_rates", refresh)
    response = client.post("/api/accounts/refresh-now")
    assert response.status_code == 200
    assert completed == ["USD"]
    def failed(currencies):
        raise RuntimeError("FX refresh failed; cached data retained")
    monkeypatch.setattr("helpers.portfolio_service.refresh_fx_rates", failed)
    response = client.post("/api/accounts/refresh-now")
    assert response.status_code == 500
    assert response.json()["status"] == "error"
    assert refreshed_accounts == [7, 7]


def test_transaction_fx_calculator_uses_broker_total_and_fee():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const fields = Object.fromEntries([
    ['txn-fx-total', '1.23'], ['txn-quantity', '6'],
    ['txn-price', '0.32'], ['txn-fee', '0.29'],
    ['txn-currency', 'USD'], ['txn-fee-currency', 'USD'],
    ['txn-fx', ''], ['txn-fee-fx', ''],
    ['txn-type', 'Dividend'], ['txn-total-preview', ''],
    ['txn-fx-calc-status', ''],
].map(([id, value]) => [id, {value, textContent: ''}]));
const context = {
    document: {getElementById: id => fields[id], addEventListener: () => {}},
    window: {BASE_CURRENCY: 'GBP'},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
context.calculateTransactionFx();
assert.ok(Math.abs(Number(fields['txn-fx'].value) - 1.23 / 1.63) < 1e-8);
assert.equal(fields['txn-fee-fx'].value, fields['txn-fx'].value);
assert.match(fields['txn-total-preview'].textContent, /Fee \(-0\.29 USD\)/);
assert.match(fields['txn-total-preview'].textContent, /Cash impact: \+1\.23 GBP/);
fields['txn-fee-currency'].value = 'GBP';
fields['txn-fee-fx'].value = '1';
context.calculateTransactionFx();
assert.ok(Math.abs(Number(fields['txn-fx'].value) - 1.52 / 1.92) < 1e-8);
fields['txn-fee-currency'].value = 'USD';
fields['txn-fee'].value = '2';
context.calculateTransactionFx();
assert.match(fields['txn-fx-calc-status'].textContent, /withholding must be less/);
fields['txn-type'].value = 'Buy';
fields['txn-fx-total'].value = '119.20';
fields['txn-quantity'].value = '2.65943182';
fields['txn-price'].value = '58.9186';
fields['txn-fee'].value = '0.70';
fields['txn-fee-currency'].value = 'GBP';
fields['txn-fee-fx'].value = '1';
context.calculateTransactionFx();
assert.ok(Math.abs(Number(fields['txn-fx'].value) - 118.50 / (2.65943182 * 58.9186)) < 1e-8);
assert.match(fields['txn-total-preview'].textContent, /Cash impact: -119\.20 GBP/);
fields['txn-fee-currency'].value = 'USD';
context.calculateTransactionFx();
assert.ok(Math.abs(Number(fields['txn-fx'].value) - 119.20 / (2.65943182 * 58.9186 + 0.70)) < 1e-8);
assert.equal(fields['txn-fee-fx'].value, fields['txn-fx'].value);
fields['txn-fee-currency'].value = 'GBP';
fields['txn-fee-fx'].value = '1';
fields['txn-fee'].value = '120';
context.calculateTransactionFx();
assert.match(fields['txn-fx-calc-status'].textContent, /total cost must exceed the fee/);
"""
    result = subprocess.run(
        [node, "-e", script, str(Path(__file__).resolve().parents[2] / "static/js/accounts.js")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.api
def test_show_transactions_table_escapes_every_field():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const context = {
    document: {getElementById: () => null, addEventListener: () => {}},
    window: {BASE_CURRENCY: 'GBP'},
};
vm.createContext(context);
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
const payload = '<img src=x onerror=alert(1)>';
const html = context._transactionsTableHtml(7, [{
    id: 3, txn_date: payload, txn_type: payload, ticker: payload, quantity: payload,
    unit_price: payload, fee: payload, fee_currency: '<b>FX</b>', currency: payload,
}, {
    id: 4, txn_date: '2026-01-05', txn_type: 'Buy', ticker: 'VOD.L', quantity: 10,
    unit_price: 150.5, fee: 1.5, fee_currency: 'USD', currency: 'GBp',
}]);
assert.ok(!html.includes('<img'), html);
assert.ok(!html.includes('<b>'), html);
assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
assert.ok(html.includes('&lt;b&gt;FX&lt;/b&gt;'));
assert.ok(html.includes('<td>VOD.L</td>'));
assert.ok(html.includes('<td>1.5 USD</td>'));
assert.ok(html.includes('<td>GBp</td>'));
assert.ok(html.includes('editTransaction(7, 3)'));
"""
    root = Path(__file__).resolve().parents[2] / "static/js"
    result = subprocess.run(
        [node, "-e", script, str(root / "utils.js"), str(root / "accounts.js")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.api
def test_create_transaction_without_an_available_exchange_rate_is_rejected(client):
    account_id = _create_account(client)
    with (
        patch("universe.profile_engine.update_single_profile"),
        patch("api.routes_accounts.fx_rate_on_date", return_value=None),
    ):
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "AAPL",
            "currency": "USD", "quantity": 1, "unit_price": 100.0,
        })
    assert resp.status_code == 422
    assert "exchange rate" in _json(resp)["message"]
    from db import database as _db
    assert _db.get_transactions(account_id) == []
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_fx_rate_endpoint_reports_unavailable_rate(client):
    with patch("api.routes_accounts.fx_rate_on_date", return_value=None):
        resp = client.get("/api/fx-rate", params={"currency": "USD", "date": "2026-01-15"})
    assert _json(resp)["status"] == "error"


@pytest.mark.api
@pytest.mark.parametrize("body_extra", [
    '"initial_cash": Infinity', '"initial_cash": NaN', '"initial_cash": 1e999',
])
def test_create_account_rejects_non_finite_number(client, body_extra):
    resp = client.post(
        "/api/accounts",
        content='{"name": "NonFiniteAcc", "currency": "GBP", ' + body_extra + "}",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422


@pytest.mark.api
def test_holding_price_limit_rejects_infinity_and_stores_nothing(client):
    with patch("accounts.portfolio_metrics_engine.set_holding_price_limit") as mock_set:
        resp = client.post(
            "/api/accounts/holding-price-limit",
            content='{"account_id": 1, "ticker": "ZZINF", "low_limit": Infinity}',
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 422
    mock_set.assert_not_called()


@pytest.mark.api
def test_holding_price_limit_accepts_null_to_clear_a_limit(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitNullAcc")
    _post_txn(client, account_id, "Buy", "ZZNULL", 5)
    with patch("accounts.portfolio_metrics_engine.set_holding_price_limit") as mock_set:
        resp = client.post("/api/accounts/holding-price-limit", json={
            "account_id": account_id, "ticker": "ZZNULL", "low_limit": None,
        })
    assert resp.status_code == 200
    mock_set.assert_called_once_with(account_id, "ZZNULL", source="dashboard", low_limit=None)

    from db import database as _db
    _db.soft_delete_account(account_id)


def _stored_limits(account_id):
    from db.account_store import get_all_holding_price_limits
    return {t: v for (a, t), v in get_all_holding_price_limits().items() if a == account_id}


@pytest.mark.api
def test_holding_price_limit_unknown_account_is_404_and_stores_nothing(client):
    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": 999996, "ticker": "ZZORPHAN", "low_limit": 1.0,
    })
    assert resp.status_code == 404
    assert _json(resp)["message"] == "Account not found."
    assert _stored_limits(999996) == {}


@pytest.mark.api
def test_holding_price_limit_soft_deleted_account_is_404(client):
    from db import database as _db
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitDeletedAcc")
    _post_txn(client, account_id, "Buy", "ZZDELETED", 5)
    _db.soft_delete_account(account_id)

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZDELETED", "low_limit": 1.0,
    })
    assert resp.status_code == 404
    assert _stored_limits(account_id) == {}


@pytest.mark.api
def test_holding_price_limit_pension_account_is_400(client):
    from db import database as _db
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitPensionAcc", account_type="Pension")

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": f"PENSION-{account_id}", "low_limit": 1.0,
    })
    assert resp.status_code == 400
    assert _stored_limits(account_id) == {}
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holding_price_limit_ticker_not_held_is_404_and_stores_nothing(client):
    from db import database as _db
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitNotHeldAcc")
    _post_txn(client, account_id, "Buy", "ZZHELD", 5)

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZNOTHELD", "low_limit": 1.0,
    })
    assert resp.status_code == 404
    assert _stored_limits(account_id) == {}
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holding_price_limit_fully_sold_position_is_404(client):
    from db import database as _db
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitSoldAcc")
    _post_txn(client, account_id, "Buy", "ZZSOLD", 5)
    _post_txn(client, account_id, "Sell", "ZZSOLD", 5)

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZSOLD", "high_limit": 1.0,
    })
    assert resp.status_code == 404
    assert _stored_limits(account_id) == {}
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holding_price_limit_normalises_ticker_before_storing(client):
    from db import database as _db
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="LimitCaseAcc")
    _post_txn(client, account_id, "Buy", "ZZCASE", 5)

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "  zzcase ", "low_limit": 7.0,
    })
    assert resp.status_code == 200
    assert _stored_limits(account_id) == {"ZZCASE": {"low_limit": 7.0, "high_limit": None}}
    _drop_limit_rows(account_id)
    _db.soft_delete_account(account_id)


def _limit_account(client, name, ticker):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name=name)
    _post_txn(client, account_id, "Buy", ticker, 5)
    return account_id


def _post_limit(client, account_id, ticker, **limits):
    return client.post("/api/accounts/holding-price-limit", json={"account_id": account_id, "ticker": ticker, **limits})


def _finish_limit_account(account_id):
    from db import database as _db
    _drop_limit_rows(account_id)
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("limits", [{"low_limit": -1.0}, {"high_limit": 0}, {"low_limit": 0.0, "high_limit": 5.0}])
def test_holding_price_limit_rejects_non_positive_and_stores_nothing(client, limits):
    account_id = _limit_account(client, "LimitNonPosAcc", "ZZNONPOS")
    try:
        resp = _post_limit(client, account_id, "ZZNONPOS", **limits)
        assert resp.status_code == 400
        assert _json(resp)["status"] == "error"
        assert _stored_limits(account_id) == {}
    finally:
        _finish_limit_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("low,high", [(10.0, 10.0), (12.0, 10.0)])
def test_holding_price_limit_rejects_low_not_below_high_in_one_body(client, low, high):
    account_id = _limit_account(client, "LimitOrderAcc", "ZZORDER")
    try:
        resp = _post_limit(client, account_id, "ZZORDER", low_limit=low, high_limit=high)
        assert resp.status_code == 400
        assert _json(resp)["status"] == "error"
        assert _stored_limits(account_id) == {}
    finally:
        _finish_limit_account(account_id)


@pytest.mark.api
def test_holding_price_limit_partial_update_crossing_stored_high_is_400_and_unchanged(client):
    account_id = _limit_account(client, "LimitCrossAcc", "ZZCROSS")
    try:
        assert _post_limit(client, account_id, "ZZCROSS", high_limit=20.0).status_code == 200
        resp = _post_limit(client, account_id, "ZZCROSS", low_limit=25.0)
        assert resp.status_code == 400
        assert _stored_limits(account_id) == {"ZZCROSS": {"low_limit": None, "high_limit": 20.0}}
    finally:
        _finish_limit_account(account_id)


@pytest.mark.api
def test_holding_price_limit_partial_update_staying_ordered_is_200(client):
    account_id = _limit_account(client, "LimitOkAcc", "ZZORDOK")
    try:
        assert _post_limit(client, account_id, "ZZORDOK", high_limit=20.0).status_code == 200
        assert _post_limit(client, account_id, "ZZORDOK", low_limit=10.0).status_code == 200
        assert _stored_limits(account_id) == {"ZZORDOK": {"low_limit": 10.0, "high_limit": 20.0}}
    finally:
        _finish_limit_account(account_id)


@pytest.mark.api
def test_holding_price_limit_null_clears_high_while_low_is_set(client):
    account_id = _limit_account(client, "LimitClearAcc", "ZZCLEAR")
    try:
        assert _post_limit(client, account_id, "ZZCLEAR", low_limit=10.0, high_limit=20.0).status_code == 200
        assert _post_limit(client, account_id, "ZZCLEAR", high_limit=None).status_code == 200
        assert _stored_limits(account_id) == {"ZZCLEAR": {"low_limit": 10.0, "high_limit": None}}
    finally:
        _finish_limit_account(account_id)


@pytest.mark.api
def test_holding_price_limit_watchlist_requires_a_watched_ticker(client):
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]
    _db.add_watchlist_item(wl_id, "ZZWATCHED", "Watched Co", "USD", "EQUITY", "NYSE")
    try:
        resp = client.post("/api/accounts/holding-price-limit", json={
            "account_id": wl_id, "ticker": "zzwatched", "low_limit": 3.0,
        })
        assert resp.status_code == 200
        assert _stored_limits(wl_id)["ZZWATCHED"]["low_limit"] == 3.0

        resp = client.post("/api/accounts/holding-price-limit", json={
            "account_id": wl_id, "ticker": "ZZUNWATCHED", "low_limit": 3.0,
        })
        assert resp.status_code == 404
        assert "ZZUNWATCHED" not in _stored_limits(wl_id)
    finally:
        _db.remove_watchlist_ticker(wl_id, "ZZWATCHED")
        from db.database import get_connection
        conn = get_connection()
        try:
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ? AND ticker LIKE 'ZZ%'", (wl_id,))
            conn.commit()
        finally:
            conn.close()


@pytest.mark.api
def test_holding_price_limit_is_rate_limited_to_sixty_per_minute(client):
    from api.deps import limiter
    limiter.reset()
    try:
        with (
            patch("api.routes_accounts.set_position_target", return_value="ZZRATE"),
        ):
            codes = [
                client.post("/api/accounts/holding-price-limit", json={
                    "account_id": 1, "ticker": "ZZRATE", "low_limit": 1.0,
                }).status_code
                for _ in range(61)
            ]
    finally:
        limiter.reset()
    assert codes == [200] * 60 + [429]


@pytest.mark.api
def test_import_csv_over_the_size_cap_returns_413_without_parsing(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="CsvTooBigApiAcc", initial_cash=0.0)
    with (
        patch("api.routes_accounts.CSV_IMPORT_MAX_BYTES", 16),
        patch("api.routes_accounts.import_csv_activities") as mock_import,
    ):
        resp = client.post(
            f"/api/accounts/{account_id}/import-csv",
            files={"file": ("activity.csv", b"x" * 17, "text/csv")},
        )
    assert resp.status_code == 413
    assert _json(resp)["status"] == "error"
    mock_import.assert_not_called()

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_history_import_csv_body_over_the_cap_returns_422(client):
    account_id = _create_account(client, account_type="Pension")
    from constants import PRICE_CSV_MAX_CHARS
    resp = client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
        "csv_text": "x" * (PRICE_CSV_MAX_CHARS + 1),
    })
    assert resp.status_code == 422

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_price_history_import_csv_over_the_row_cap_returns_422(client):
    account_id = _create_account(client, account_type="Pension")
    with patch("accounts.account_scraper_engine.PRICE_CSV_MAX_ROWS", 1):
        resp = client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
            "csv_text": "date;marketPrice\n2026-01-01;1\n2026-01-02;2\n",
        })
    assert resp.status_code == 422
    assert "more than 1 rows" in _json(resp)["message"]

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
@pytest.mark.parametrize("bad", ["../X", "/X/Y", "../../etc/Z", "<img src=x>", "A B"])
def test_create_transaction_rejects_an_unsafe_ticker_before_any_yahoo_work(client, bad):
    account_id = _create_account(client)
    with patch("universe.profile_engine.update_single_profile") as mock_profile:
        resp = client.post(f"/api/accounts/{account_id}/transactions", json={
            "txn_type": "Buy", "txn_date": "2026-01-15", "ticker": bad, "currency": "USD",
            "quantity": 1, "unit_price": 100.0, "exchange_rate": 0.8,
        })
    assert resp.status_code == 422
    assert "ticker" in _json(resp)["message"]
    mock_profile.assert_not_called()

    from db import database as _db
    assert _db.get_transactions(account_id) == []
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_update_transaction_rejects_an_unsafe_ticker(client):
    account_id = _create_account(client)
    good = {"txn_type": "Buy", "txn_date": "2026-01-15", "ticker": "MSFT",
            "currency": "USD", "quantity": 5, "unit_price": 300.0, "exchange_rate": 0.8}
    with patch("universe.profile_engine.update_single_profile"):
        txn_id = _json(client.post(f"/api/accounts/{account_id}/transactions", json=good))["id"]

    resp = client.put(f"/api/accounts/{account_id}/transactions/{txn_id}", json={**good, "ticker": "../X"})
    assert resp.status_code == 422
    assert "ticker" in _json(resp)["message"]

    from db import database as _db
    assert _db.get_transaction(txn_id)["ticker"] == "MSFT"
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_watchlist_items_add_rejects_an_unsafe_ticker_without_a_yahoo_lookup(client):
    from db import database as _db
    wl_id = _db.get_watchlist_account()["id"]
    with patch("accounts.accounts_engine.resolve_watchlist_metadata") as mock_meta:
        resp = client.post(f"/api/accounts/{wl_id}/watchlist-items", json={"ticker": "../X"})
    assert resp.status_code == 422
    assert "ticker" in _json(resp)["message"]
    mock_meta.assert_not_called()
    assert "../X" not in _db.get_watchlist_tickers()


@pytest.mark.api
def test_pension_benchmark_config_rejects_an_unsafe_ticker_and_keeps_the_saved_list(client):
    account_id = _create_account(client, account_type="Pension")
    resp = client.put(f"/api/accounts/{account_id}/benchmark-config", json={
        "cpi_target_pct": 4.0, "tickers": [{"ticker": "../X", "display_name": "Bad"}],
    })
    assert resp.status_code == 422
    tickers = {t["ticker"] for t in _json(client.get(f"/api/accounts/{account_id}/benchmark-config"))["tickers"]}
    assert "../X" not in tickers and "URTH" in tickers

    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_portfolio_totals_route_reuses_its_answer_until_refresh_now(client):
    from db import database as _db
    from accounts import portfolio_metrics_engine

    calls = []

    def stub():
        calls.append(1)
        return {"account_count": 1, "current_value": float(len(calls))}

    portfolio_metrics_engine.invalidate_portfolio_totals_cache()
    try:
        with patch("accounts.portfolio_metrics_engine.portfolio_totals", stub):
            first = _json(client.get("/api/accounts/portfolio-totals"))
            second = _json(client.get("/api/accounts/portfolio-totals"))
            assert len(calls) == 1
            assert second == first

            with patch("api.routes_accounts.fetch_and_save_pulse"):
                assert client.post("/api/accounts/refresh-now").status_code == 200
            third = _json(client.get("/api/accounts/portfolio-totals"))
            assert len(calls) == 2
            assert third["current_value"] == 2.0
    finally:
        portfolio_metrics_engine.invalidate_portfolio_totals_cache()


def _post_dividend(client, account_id, ticker, **extra):
    body = {
        "txn_type": "Dividend", "txn_date": "2026-02-01", "ticker": ticker,
        "currency": "GBP", "quantity": 10, "unit_price": 1.0, "exchange_rate": 1.0,
    }
    body.update(extra)
    with patch("api.routes_accounts.resnapshot_account"), patch("universe.profile_engine.update_single_profile"):
        return client.post(f"/api/accounts/{account_id}/transactions", json=body)


@pytest.mark.api
def test_dividend_is_rejected_for_a_ticker_never_held_in_the_account(client):
    from db import database as _db
    account_id = _create_account(client)
    other_id = _create_account(client, name="Other Dividend Account")
    try:
        _post_txn(client, other_id, "Buy", "ZZDIVOTHER", 5)
        for ticker in ("ZZDIVNEVER", "ZZDIVOTHER", None):
            resp = _post_dividend(client, account_id, ticker)
            assert resp.status_code == 422, ticker
            assert "held in this account" in _json(resp)["message"]
        assert [t for t in _db.get_transactions(account_id) if t["txn_type"] == "Dividend"] == []
    finally:
        _db.soft_delete_account(account_id)
        _db.soft_delete_account(other_id)


@pytest.mark.api
def test_dividend_is_accepted_for_open_and_closed_positions_case_insensitively(client):
    from db import database as _db
    account_id = _create_account(client)
    try:
        _post_txn(client, account_id, "Buy", "ZZDIVOPEN", 5)
        _post_txn(client, account_id, "Buy", "ZZDIVSHUT", 5)
        _post_txn(client, account_id, "Sell", "ZZDIVSHUT", 5)
        assert _post_dividend(client, account_id, "ZZDIVOPEN").status_code == 200
        assert _post_dividend(client, account_id, "zzdivshut").status_code == 200
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_dividend_edit_cannot_move_to_an_unheld_ticker_but_unchanged_ticker_stays_editable(client):
    from db import database as _db
    account_id = _create_account(client)
    try:
        _post_txn(client, account_id, "Buy", "ZZDIVEDIT", 5)
        legacy_id = _db.add_transaction(account_id, "Dividend", "2026-01-20", ticker="ZZDIVLEGACY", unit_price=3.0, quantity=1)
        kept = _json(_post_dividend(client, account_id, "ZZDIVEDIT"))["id"]
        url = f"/api/accounts/{account_id}/transactions/{kept}"
        body = {"txn_type": "Dividend", "txn_date": "2026-02-01", "currency": "GBP", "quantity": 10,
                "unit_price": 1.0, "exchange_rate": 1.0}
        with patch("api.routes_accounts.resnapshot_account"):
            assert client.put(url, json={**body, "ticker": "ZZDIVNEVER"}).status_code == 422
            assert client.put(url, json={**body, "ticker": "ZZDIVEDIT", "notes": "ok"}).status_code == 200
            legacy_url = f"/api/accounts/{account_id}/transactions/{legacy_id}"
            assert client.put(legacy_url, json={**body, "ticker": "ZZDIVLEGACY", "notes": "kept"}).status_code == 200
            buy_id = [t["id"] for t in _db.get_transactions(account_id) if t["txn_type"] == "Buy"][0]
            as_dividend = {**body, "ticker": "ZZDIVEDIT"}
            assert client.put(f"/api/accounts/{account_id}/transactions/{buy_id}", json=as_dividend).status_code == 200
            assert client.put(f"/api/accounts/{account_id}/transactions/{buy_id}", json={**body, "ticker": "ZZDIVNEVER"}).status_code == 422
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_held_tickers_endpoint_lists_buy_sell_tickers_only(client):
    from db import database as _db
    account_id = _create_account(client)
    try:
        for ticker in ("ZZHELDB", "ZZHELDA"):
            _post_txn(client, account_id, "Buy", ticker, 2)
        _db.add_transaction(account_id, "Dividend", "2026-01-20", ticker="ZZHELDDIV", unit_price=1.0, quantity=1)
        _db.add_transaction(account_id, "Buy", "2026-01-21", ticker="TBILL-99", unit_price=1.0, quantity=1)
        data = _json(client.get(f"/api/accounts/{account_id}/held-tickers"))
        assert data["status"] == "success"
        assert [t["ticker"] for t in data["tickers"]] == ["ZZHELDA", "ZZHELDB"]
        assert set(data["tickers"][0]) == {"ticker", "company_name", "currency"}
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_held_tickers_endpoint_unknown_account_returns_404(client):
    assert client.get("/api/accounts/999999/held-tickers").status_code == 404


@pytest.mark.api
def test_dividend_ticker_suggestions_match_by_prefix_only():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const fields = Object.fromEntries(['txn-type', 'txn-ticker', 'txn-account'].map(id => [id, {value: ''}]));
fields['txn-ticker-options'] = {options: [], replaceChildren(...items) { this.options = items; }};
const context = {
    document: {getElementById: id => fields[id], addEventListener: () => {}},
    window: {BASE_CURRENCY: 'GBP'},
    Option: function (text, value) { this.text = text; this.value = value; },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
vm.runInContext(`_heldTickers = [{ticker: 'AAPL', company_name: 'Apple'}, {ticker: 'AA.L', company_name: null}, {ticker: 'MSFT', company_name: 'Microsoft'}];`, context);
const shown = () => fields['txn-ticker-options'].options.map(o => o.value);
fields['txn-type'].value = 'Dividend';
fields['txn-ticker'].value = '';
context._renderTickerSuggestions();
assert.deepEqual(shown(), ['AAPL', 'AA.L', 'MSFT']);
fields['txn-ticker'].value = 'a';
context._renderTickerSuggestions();
assert.deepEqual(shown(), ['AAPL', 'AA.L']);
fields['txn-ticker'].value = 'AAP';
context._renderTickerSuggestions();
assert.deepEqual(shown(), ['AAPL']);
fields['txn-ticker'].value = 'SFT';
context._renderTickerSuggestions();
assert.deepEqual(shown(), []);
fields['txn-type'].value = 'Buy';
fields['txn-ticker'].value = 'A';
context._renderTickerSuggestions();
assert.deepEqual(shown(), []);
"""
    result = subprocess.run(
        [node, "-e", script, str(Path(__file__).resolve().parents[2] / "static/js/accounts.js")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def _reset_flags(account_id, ticker):
    from db.database import get_connection
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT low_reset_on_reach, high_reset_on_reach FROM holding_price_limits WHERE account_id = ? AND ticker = ?",
            (account_id, ticker),
        ).fetchone()
        return (row["low_reset_on_reach"], row["high_reset_on_reach"]) if row else None
    finally:
        if conn:
            conn.close()


@pytest.mark.api
def test_holding_price_limit_reset_flags_default_on_and_survive_omission(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="ResetFlagAcc")
    _post_txn(client, account_id, "Buy", "ZZRESETFLAG", 5)
    url = "/api/accounts/holding-price-limit"

    assert client.post(url, json={"account_id": account_id, "ticker": "ZZRESETFLAG", "low_limit": 10.0}).status_code == 200
    assert _reset_flags(account_id, "ZZRESETFLAG") == (1, 1)

    assert client.post(url, json={"account_id": account_id, "ticker": "ZZRESETFLAG", "high_limit": 20.0, "high_reset_on_reach": False}).status_code == 200
    assert _reset_flags(account_id, "ZZRESETFLAG") == (1, 0)

    assert client.post(url, json={"account_id": account_id, "ticker": "ZZRESETFLAG", "low_limit": 11.0}).status_code == 200
    assert _reset_flags(account_id, "ZZRESETFLAG") == (1, 0)

    _drop_limit_rows(account_id)
    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_holding_price_limit_reset_flag_false_without_limits_is_accepted(client):
    with patch("api.routes_accounts.resnapshot_account"):
        account_id = _create_account(client, name="ResetFlagOnlyAcc")
    _post_txn(client, account_id, "Buy", "ZZRESETONLY", 5)

    resp = client.post("/api/accounts/holding-price-limit", json={
        "account_id": account_id, "ticker": "ZZRESETONLY", "low_reset_on_reach": False,
    })
    assert resp.status_code == 200
    assert _json(resp)["status"] == "success"
    assert _reset_flags(account_id, "ZZRESETONLY") == (0, 1)

    _drop_limit_rows(account_id)
    from db import database as _db
    _db.soft_delete_account(account_id)


@pytest.mark.api
def test_scraper_interval_sets_the_job_hours(client):
    from db import database as _db
    from scheduling import scheduler_engine
    from scheduling.scheduler_monitor import describe_frequency
    account_id = _create_account(client, account_type="House")
    base = {
        "scraper_url": "https://example.test/house.html", "scraper_selector": "#gf-price",
        "scrape_time": "14:30", "scraper_enabled": True,
    }
    try:
        for interval, expected in (
            (6, "Daily at 02:30, 08:30, 14:30, 20:30"), (4, "Every 4 hours from 02:30"),
            (1, "Every hour from 00:30"), (None, "Daily at 14:30"),
        ):
            resp = client.put(f"/api/accounts/{account_id}/scraper-config", json={**base, "scrape_interval_hours": interval})
            assert resp.status_code == 200
            assert _db.get_account(account_id)["scrape_interval_hours"] == interval
            job = scheduler_engine.scheduler.get_job(f"account_scraper_{account_id}_job")
            assert describe_frequency(job.trigger) == expected
        assert client.put(f"/api/accounts/{account_id}/scraper-config", json={**base, "scrape_interval_hours": 5}).status_code == 422
    finally:
        scheduler_engine.unregister_account_scraper_job(account_id)
        _db.soft_delete_account(account_id)


@pytest.mark.api
def test_pension_contribution_date_endpoint(client):
    from db import database as _db
    account_id = _create_account(client, account_type="Pension")
    trading_id = _create_account(client)
    url = f"/api/accounts/{account_id}/pension/contribution-date"
    try:
        client.post(f"/api/accounts/{account_id}/price-history/import-csv", json={
            "csv_text": "date;marketPrice\n2026-01-01;1.00\n2026-01-02;1.25\n",
        })
        resp = client.get(url, params={"amount": 500, "total_units": 400})
        assert resp.status_code == 200
        data = _json(resp)
        assert data["matched"] is True
        assert data["candidates"][0]["date"] == "2026-01-02"
        for params in ({"amount": 0, "total_units": 400}, {"amount": "inf", "total_units": 400}, {"amount": 500}):
            assert client.get(url, params=params).status_code == 422
        resp = client.get(f"/api/accounts/{trading_id}/pension/contribution-date", params={"amount": 500, "total_units": 400})
        assert resp.status_code == 400
        priced = _json(client.get(f"/api/accounts/{account_id}/price-history/at-date?date=2026-01-05"))
        assert (priced["price"], priced["price_date"]) == (1.25, "2026-01-02")
    finally:
        _db.soft_delete_account(account_id)
        _db.soft_delete_account(trading_id)


@pytest.mark.api
def test_account_page_labels_a_rolled_over_treasury_bill(client):
    """A bill closed before its maturity date because its payout bought the next one reads "Rolled over", not "Matured"."""
    from datetime import datetime, timedelta, timezone
    from accounts import treasury_bill_engine as tbe
    from db.database import create_account

    today = datetime.now(timezone.utc).date()
    day = lambda offset: (today + timedelta(days=offset)).isoformat()
    aid = create_account("TBillRollPageAcc", "GBP", initial_cash=1000.0)
    tbe.buy_treasury_bill(aid, day(-30), 992.50, 990.0, day(3))
    assert ">Rolled over</abbr>" not in client.get(f"/accounts/{aid}").text
    tbe.buy_treasury_bill(aid, day(-2), 995.0, 992.50, day(31))
    page = client.get(f"/accounts/{aid}").text
    assert page.count(">Rolled over</abbr>") == 1
    assert "<td>Matured</td>" not in page
