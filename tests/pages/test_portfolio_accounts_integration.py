"""Portfolio page integration coverage for built-in accounts coexisting with Ghostfolio."""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from db.account_store import add_watchlist_item, get_watchlist_account
from db.database import get_connection, create_account, add_transaction

pytestmark = pytest.mark.restore_tables("watchlist_items", "watchlist_target_changes", "account_transactions", "market_pulse_cache", "stock_signals", "system_notifications")


def _seed_stock_signal(ticker: str, price: float, currency: str) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES (?, ?, ?)",
            (ticker, price, currency),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _seed_market_pulse(ticker: str, price: float) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, "
            "is_positive, last_updated) VALUES (?, ?, ?, 0, 0, 1, ?)",
            (ticker, ticker, price, time.time()),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def _global_market_value(html: str, ticker: str) -> float:
    """global_market_value is the 5th <td data-sort> cell in the row — see portfolio.html."""
    row = re.search(rf'data-ticker="{ticker}".*?</tr>', html, re.DOTALL)
    assert row, f"no row found for ticker {ticker}"
    cells = re.findall(r'<td data-sort="([^"]*)"', row.group(0))
    assert len(cells) >= 5, f"expected global_market_value as the 5th <td data-sort> cell, row had {cells}"
    return float(cells[4])


@pytest.mark.pages
def test_portfolio_page_shows_builtin_holdings(client):
    aid = create_account("Integ Builtin", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPGI1", company_name="Integ One",
                     currency="GBP", quantity=4, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZPGI1", 100.0, "GBP")

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    assert 'data-ticker="ZZPGI1"' in resp.text


@pytest.mark.pages
def test_portfolio_page_triggers_background_refresh_for_stale_held_ticker(client):
    """Loading /portfolio must itself trigger a live price refresh for a stale held ticker, the
    same way the Home Assistant-polled JSON endpoints already do (api/routes_accounts.py's
    maybe_trigger_price_refresh) — previously the page only ever showed whatever a background
    scan had last written, so it could sit on yesterday's close until that scan next ran."""
    aid = create_account("Integ PageRefresh", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPGREFRESH", company_name="Page Refresh Co",
                     currency="GBP", quantity=2, unit_price=50, exchange_rate=1.0)

    with patch("api.routes_accounts.fetch_and_save_pulse") as mock_fetch, \
         patch("accounts.accounts_engine.market_session_helpers.is_exchange_open", return_value=True):
        resp = client.get("/portfolio")
    assert resp.status_code == 200
    mock_fetch.assert_called_once()
    assert "ZZPGREFRESH" in mock_fetch.call_args[0][0]


@pytest.mark.pages
def test_account_dropdown_includes_builtin_accounts(client):
    aid = create_account("Integ Dropdown", "GBP")

    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert f'value="acct:{aid}"' in resp.text
    assert "Integ Dropdown" in resp.text


@pytest.mark.pages
def test_account_dropdown_excludes_non_trading_account(client):
    aid = create_account("Integ House", "GBP", account_type="House")

    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert f'value="acct:{aid}"' not in resp.text


@pytest.mark.pages
def test_summary_math_correct_for_builtin_account(client):
    aid = create_account("Integ Summary", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPGI2", company_name="Integ Two",
                     currency="GBP", quantity=3, unit_price=80, exchange_rate=1.0)
    _seed_stock_signal("ZZPGI2", 80.0, "GBP")

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    assert "summary-mv-val" in resp.text
    cost_val = re.search(r'id="summary-cost-val"[^>]*>([^<]*)<', resp.text)
    mv_val = re.search(r'id="summary-mv-val"[^>]*>([^<]*)<', resp.text)
    assert cost_val and "240.00" in cost_val.group(1)
    assert mv_val and "240.00" in mv_val.group(1)


@pytest.mark.pages
@pytest.mark.parametrize("base, shown", [("GBP", "£240.00"), ("USD", "$240.00"), ("CHF", "CHF 240.00")])
def test_global_value_and_pnl_carry_the_base_currency(client, monkeypatch, base, shown):
    from config import load_config
    aid = create_account(f"Integ Base {base}", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZBASECUR", company_name="Base Co",
                     currency="GBP", quantity=3, unit_price=80, exchange_rate=1.0)
    _seed_stock_signal("ZZBASECUR", 80.0, "GBP")
    config_data = {**load_config(), "BASE_CURRENCY": base}
    monkeypatch.setattr("pages.page_routes_portfolio.load_config", lambda: config_data)
    monkeypatch.setattr("pages.page_routes_portfolio._build_position_sizing_context",
                        lambda *_: {"fx_rates": {"GBP": 1.0}, "fx_status": {}, "base_currency": base})

    html = client.get(f"/portfolio?account_id=acct:{aid}").text

    cells = {key: re.sub(r"<[^>]+>|\s+", " ", html.split(f'id="{key}-ZZBASECUR">', 1)[1].split("</td>", 1)[0]) for key in ("gv", "gpnl")}
    assert " ".join(cells["gv"].split()) == shown
    assert " ".join(cells["gpnl"].split()).startswith("+" + shown.replace("240.00", "0.00"))


@pytest.mark.pages
def test_same_ticker_coexistence_sums(client, tmp_path, monkeypatch):
    portfolio_json_path = tmp_path / "portfolio.json"
    portfolio_json_path.write_text(json.dumps({
        "ZZCOEX": {
            "ticker": "ZZCOEX", "company_name": "Coex Co", "currency": "GBP",
            "price_in_pence": False,
            "global_shares": 2.0, "global_buy_price": 100.0,
            "accounts": [{"id": "gf:1", "name": "GF Acc", "shares": 2.0,
                          "buy_price": 100.0, "total_investment": 200.0}],
        }
    }))
    monkeypatch.setattr("accounts.accounts_engine.PORTFOLIO_PATH", portfolio_json_path)
    from config import load_config
    monkeypatch.setattr("accounts.accounts_engine.load_config", lambda: {**load_config(), "GHOSTFOLIO_ENABLED": True})

    aid = create_account("Integ Coex", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCOEX", company_name="Coex Co",
                     currency="GBP", quantity=3, unit_price=50, exchange_rate=1.0)
    _seed_stock_signal("ZZCOEX", 70.0, "GBP")

    resp = client.get("/portfolio")
    assert resp.status_code == 200
    mv = _global_market_value(resp.text, "ZZCOEX")
    assert mv == pytest.approx(350.0)


@pytest.mark.pages
def test_change_period_defaults_to_1d_and_renders_change_header(client):
    aid = create_account("Integ ChangeDef", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCHG1", company_name="Change One",
                     currency="GBP", quantity=1, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZCHG1", 100.0, "GBP")
    _seed_market_pulse("ZZCHG1", 110.0)

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    assert 'window.PORTFOLIO_CHANGE_PERIOD = "1d";' in resp.text
    assert '<th data-col-key="change">Change</th>' in resp.text
    assert "<th>Daily Change</th>" not in resp.text


@pytest.mark.pages
def test_change_period_invalid_cookie_falls_back_to_1d(client):
    resp = client.get("/portfolio", cookies={"portfolio_change_period": "bogus"})
    assert resp.status_code == 200
    assert 'window.PORTFOLIO_CHANGE_PERIOD = "1d";' in resp.text


@pytest.mark.pages
def test_change_period_cookie_reflects_anchor_close_not_1d(client, monkeypatch):
    aid = create_account("Integ Change6M", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCHG6M", company_name="Change Six Month",
                     currency="GBP", quantity=1, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZCHG6M", 100.0, "GBP")
    _seed_market_pulse("ZZCHG6M", 120.0)  # live price used as the numerator for every period

    monkeypatch.setattr(
        "helpers.price_history_helpers.get_period_anchor_closes",
        lambda tickers, **kwargs: {t: {"5d": None, "1m": None, "6m": 80.0, "ytd": None, "1y": None} for t in tickers},
    )

    resp = client.get(f"/portfolio?account_id=acct:{aid}", cookies={"portfolio_change_period": "6m"})
    assert resp.status_code == 200
    assert 'window.PORTFOLIO_CHANGE_PERIOD = "6m";' in resp.text
    assert 'data-close6m="80.0"' in resp.text
    row = re.search(r'data-ticker="ZZCHG6M".*?</tr>', resp.text, re.DOTALL).group(0)
    # (120 - 80) / 80 * 100 == 50.00 — must reflect the 6M anchor, not the 1D change_pct (0 seeded above).
    assert "+50.00%" in row


@pytest.mark.pages
def test_ignored_ticker_excluded_from_period_anchor_fetch(client, monkeypatch):
    """A ticker on the Ignored Tickers list must never reach price_history_helpers'
    Yahoo-touching anchor-close lookup, even though it's a genuine held position."""
    from config import load_config as _real_load_config

    aid = create_account("Integ IgnoredAnchor", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZKEEP", company_name="Keep Co",
                     currency="GBP", quantity=1, unit_price=100, exchange_rate=1.0)
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZDROP", company_name="Drop Co",
                     currency="GBP", quantity=1, unit_price=50, exchange_rate=1.0)
    _seed_stock_signal("ZZKEEP", 100.0, "GBP")

    merged_config = {**_real_load_config(), "IGNORED_TICKERS": ["ZZDROP"]}
    monkeypatch.setattr("pages.page_routes_portfolio.load_config", lambda: merged_config)

    captured = {}
    def _fake_anchor_closes(tickers, **kwargs):
        captured["tickers"] = tickers
        return {t: {"5d": None, "1m": None, "6m": None, "ytd": None, "1y": None} for t in tickers}
    monkeypatch.setattr("helpers.price_history_helpers.get_period_anchor_closes", _fake_anchor_closes)

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    assert "ZZKEEP" in captured["tickers"]
    assert "ZZDROP" not in captured["tickers"]


@pytest.mark.pages
@pytest.mark.parametrize("page", ["/portfolio", "/watchlist"])
def test_period_anchors_are_given_the_quotes_the_page_shows(client, monkeypatch, page):
    """A fund's 5D anchor depends on which session its shown price belongs to."""
    aid = create_account("Integ AnchorQuotes", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZQUOTE", company_name="Quote Co",
                     currency="GBP", quantity=1, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZQUOTE", 100.0, "GBP")
    _seed_market_pulse("ZZQUOTE", 120.0)

    captured = {}
    def _fake_anchor_closes(tickers, **kwargs):
        captured.update(kwargs)
        return {}
    monkeypatch.setattr("helpers.price_history_helpers.get_period_anchor_closes", _fake_anchor_closes)

    assert client.get(page).status_code == 200
    assert captured["quotes"]["ZZQUOTE"]["price"] == 120.0


@pytest.mark.pages
def test_change_period_missing_history_renders_na(client, monkeypatch):
    aid = create_account("Integ ChangeNA", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZCHGNA", company_name="Change NA",
                     currency="GBP", quantity=1, unit_price=100, exchange_rate=1.0)
    _seed_stock_signal("ZZCHGNA", 100.0, "GBP")
    _seed_market_pulse("ZZCHGNA", 120.0)

    monkeypatch.setattr(
        "helpers.price_history_helpers.get_period_anchor_closes",
        lambda tickers, **kwargs: {t: {"5d": None, "1m": None, "6m": None, "ytd": None, "1y": None} for t in tickers},
    )

    resp = client.get(f"/portfolio?account_id=acct:{aid}", cookies={"portfolio_change_period": "1y"})
    assert resp.status_code == 200
    row = re.search(r'data-ticker="ZZCHGNA".*?</tr>', resp.text, re.DOTALL).group(0)
    assert "N/A" in row
    assert 'data-close1y=""' in row


@pytest.mark.pages
def test_stock_detail_position_value_matches_portfolio_page_live_price(client):
    """Regression: stock_detail's 'Your Position' math must use the same live price as the
    Portfolio page (a fresher market_pulse_cache row), not the stale stock_signals.current_price
    — previously it ignored market_pulse_cache entirely, disagreeing with every other page."""
    aid = create_account("Integ LivePx", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZLIVEPX", company_name="Live Price Co",
                     currency="GBP", quantity=10, unit_price=80, exchange_rate=1.0)
    _seed_stock_signal("ZZLIVEPX", 80.0, "GBP")
    _seed_market_pulse("ZZLIVEPX", 100.0)

    portfolio_resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert portfolio_resp.status_code == 200
    portfolio_mv = _global_market_value(portfolio_resp.text, "ZZLIVEPX")
    assert portfolio_mv == pytest.approx(1000.0)

    detail_resp = client.get("/stock/ZZLIVEPX")
    assert detail_resp.status_code == 200
    match = re.search(r'Current Value:</span>\s*<strong>([^<]*)</strong>', detail_resp.text)
    assert match, "Current Value not found on stock detail page"
    detail_value = float(match.group(1).replace(",", "").replace("GBP", "").strip())
    assert detail_value == pytest.approx(portfolio_mv)


def test_portfolio_signal_query_scopes_enrichment_and_keeps_global_freshness():
    from pages.page_data_signal_rows import fetch_portfolio_signal_rows

    held = "ZZSTEP2HELD"
    unrelated = [f"ZZSTEP2UNRELATED{i:04d}" for i in range(1200)]
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO stock_signals (ticker, last_updated, company_name, currency, current_price) "
            "VALUES (?, ?, ?, ?, ?)",
            (held, "2026-10-01 10:00:00", "Signal Name", "USD", 100.0),
        )
        conn.executemany(
            "INSERT INTO stock_signals (ticker, last_updated, currency) VALUES (?, ?, ?)",
            [(ticker, "9999-01-01 00:00:00", "JPY") for ticker in unrelated],
        )
        conn.execute(
            "INSERT INTO company_name_overrides (ticker, display_name) VALUES (?, ?)",
            (held, "Preferred Name"),
        )
        conn.executemany(
            "INSERT INTO quant_signals (ticker, date, ml_confidence_score, ml_scored_at, var_95, atr_pct) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (held, "2026-09-29", 0.62, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), 4.0, 1.0),
                (held, "2026-09-30", None, None, 5.0, 2.0),
            ],
        )
        conn.commit()

        rows, macro, updated = fetch_portfolio_signal_rows("SPY", [*(f"ZZSTEP2MISSING{i:04d}" for i in range(900)), held])
        assert [row["ticker"] for row in rows] == [held]
        assert rows[0]["resolved_company_name"] == "Preferred Name"
        assert rows[0]["ml_confidence_score"] == pytest.approx(0.62)
        assert rows[0]["var_95"] == pytest.approx(5.0)
        assert rows[0]["atr_pct"] == pytest.approx(2.0)
        assert updated == "9999-01-01 00:00:00"
        assert macro is None or isinstance(macro, dict)

        empty_rows, _, empty_updated = fetch_portfolio_signal_rows("SPY", [])
        assert empty_rows == []
        assert empty_updated == updated
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (held,))
        conn.execute("DELETE FROM company_name_overrides WHERE ticker = ?", (held,))
        conn.execute("DELETE FROM stock_signals WHERE ticker = ? OR ticker LIKE 'ZZSTEP2UNRELATED%'", (held,))
        conn.commit()
        conn.close()


def test_portfolio_and_watchlist_signal_rows_share_columns_and_keep_page_specific_extras():
    from pages.page_data_signal_rows import fetch_portfolio_signal_rows, fetch_watchlist_signal_rows

    ticker = "ZZPARITY1"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO stock_signals (ticker, last_updated, company_name, currency, current_price) "
            "VALUES (?, ?, ?, ?, ?)",
            (ticker, "2026-10-01 10:00:00", "Parity Name", "USD", 10.0),
        )
        conn.execute(
            "INSERT INTO quant_signals (ticker, date, ml_confidence_score, ml_scored_at, atr_pct) VALUES (?, ?, ?, ?, ?)",
            (ticker, "2026-09-30", 0.5, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), 1.5),
        )
        conn.commit()

        portfolio_row = dict(fetch_portfolio_signal_rows("SPY", [ticker])[0][0])
        watchlist_row = next(
            dict(row) for row in fetch_watchlist_signal_rows("SPY", [ticker])[0] if row["ticker"] == ticker
        )

        assert "heat_index_tier" in portfolio_row and "is_freetrade" not in portfolio_row
        assert "is_freetrade" in watchlist_row and "heat_index_tier" not in watchlist_row
        shared_portfolio = {k: v for k, v in portfolio_row.items() if k != "heat_index_tier"}
        shared_watchlist = {k: v for k, v in watchlist_row.items() if k != "is_freetrade"}
        assert shared_portfolio == shared_watchlist
        assert watchlist_row["resolved_company_name"] == "Parity Name"
        assert portfolio_row["quant_date"] == watchlist_row["quant_date"] == "2026-09-30"
        assert watchlist_row["ml_confidence_score"] == pytest.approx(0.5)
    finally:
        conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (ticker,))
        conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
        conn.commit()
        conn.close()


def test_watchlist_signal_query_scopes_rows_and_keeps_global_freshness():
    from pages.page_data_signal_rows import fetch_watchlist_signal_rows

    watched = "ZZPERF3WATCHED"
    unrelated = [f"ZZPERF3UNRELATED{i:04d}" for i in range(1200)]
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO stock_signals (ticker, last_updated, company_name, currency, current_price) "
            "VALUES (?, ?, ?, ?, ?)",
            (watched, "2026-10-01 10:00:00", "Signal Name", "USD", 100.0),
        )
        conn.executemany(
            "INSERT INTO stock_signals (ticker, last_updated, currency) VALUES (?, ?, ?)",
            [(ticker, "9999-01-01 00:00:00", "JPY") for ticker in unrelated],
        )
        conn.execute(
            "INSERT INTO company_name_overrides (ticker, display_name) VALUES (?, ?)",
            (watched, "Preferred Name"),
        )
        conn.commit()

        padding = [f"ZZPERF3MISSING{i:04d}" for i in range(900)]
        rows, updated = fetch_watchlist_signal_rows("SPY", [*padding, watched])
        assert [row["ticker"] for row in rows] == [watched]
        assert rows[0]["resolved_company_name"] == "Preferred Name"
        assert "is_freetrade" in rows[0].keys()
        assert updated == "9999-01-01 00:00:00"

        empty_rows, empty_updated = fetch_watchlist_signal_rows("SPY", [])
        assert empty_rows == []
        assert empty_updated == updated
    finally:
        conn.execute("DELETE FROM company_name_overrides WHERE ticker = ?", (watched,))
        conn.execute("DELETE FROM stock_signals WHERE ticker = ? OR ticker LIKE 'ZZPERF3UNRELATED%'", (watched,))
        conn.commit()
        conn.close()


@pytest.mark.pages
def test_watchlist_scope_limits_sql_and_fx_to_watchlist_tickers(client, monkeypatch):
    from pages import page_routes_portfolio
    from db.account_store import add_watchlist_item, get_watchlist_account

    watched = {"ZZPERF3USD": "USD", "ZZPERF3EUR": "EUR"}
    for ticker, currency in watched.items():
        _seed_stock_signal(ticker, 50.0, currency)
    _seed_stock_signal("ZZPERF3UNIVERSE", 10.0, "JPY")
    wl = get_watchlist_account()
    for ticker, currency in watched.items():
        add_watchlist_item(wl["id"], ticker, currency=currency, quote_type="EQUITY")
    add_watchlist_item(wl["id"], "ZZPERF3NOSIGNAL", currency="CNY", quote_type="EQUITY")

    monkeypatch.setattr("helpers.price_history_helpers.get_period_anchor_closes", lambda tickers, **kwargs: {})
    rates = {"GBP": 1.0, "USD": 0.8, "EUR": 0.9}
    original_fetch = page_routes_portfolio.fetch_watchlist_signal_rows
    original_status = page_routes_portfolio.get_fx_cache_status
    try:
        with patch("pages.page_routes_portfolio.fetch_watchlist_signal_rows", wraps=original_fetch) as fetch, \
             patch("pages.page_routes_portfolio.get_fx_cache_status", wraps=original_status) as status, \
             patch("pages.page_helpers.get_rate_to_base", side_effect=lambda currency, **kwargs: rates.get(currency)) as fx:
            response = client.get("/watchlist")
        assert response.status_code == 200
        requested = fetch.call_args.args[1]
        assert set(watched) | {"ZZPERF3NOSIGNAL"} <= set(requested)
        assert "ZZPERF3UNIVERSE" not in requested
        assert len(requested) == len(set(requested))
        for ticker in watched:
            assert f'data-ticker="{ticker}"' in response.text
        assert 'data-ticker="ZZPERF3UNIVERSE"' not in response.text
        assert 'data-ticker="ZZPERF3NOSIGNAL"' not in response.text
        assert {"USD", "EUR"} <= {call.args[0] for call in fx.call_args_list}
        assert not {"JPY", "CNY"} & {call.args[0] for call in fx.call_args_list}
        assert "JPY" not in status.call_args.args[0]
        assert "CNY" not in status.call_args.args[0]
        modal_currencies = json.loads(re.search(r"window\.WATCHLIST_FX_CURRENCIES = (\[.*?\]);", response.text).group(1))
        assert {"USD", "EUR"} <= set(modal_currencies)
        assert not {"JPY", "CNY"} & set(modal_currencies)
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker LIKE 'ZZPERF3%'", (wl["id"],))
            conn.execute("DELETE FROM stock_signals WHERE ticker LIKE 'ZZPERF3%'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_portfolio_scope_limits_sql_and_fx_to_displayed_holdings(client, tmp_path, monkeypatch):
    from accounts import accounts_engine
    from pages import page_routes_portfolio
    from config import load_config

    first = create_account("Step2 First", "GBP")
    second = create_account("Step2 Second", "GBP")
    holdings = [
        (first, "ZZS2USD", "USD", 100.0, 2.0),
        (first, "ZZS2GBPENCE", "GBp", 500.0, 3.0),
        (first, "ZZS2IGNORED", "JPY", 300.0, 1.0),
        (first, "ZZS2MISSING", "GBP", None, 1.0),
        (second, "ZZS2EUR", "EUR", 50.0, 4.0),
    ]
    for aid, ticker, currency, price, quantity in holdings:
        add_transaction(aid, "Buy", "2026-01-05", ticker=ticker, company_name=ticker,
                        currency="GBP", quantity=quantity, unit_price=10, exchange_rate=1.0)
        if price is not None:
            _seed_stock_signal(ticker, price, currency)
    _seed_stock_signal("ZZS2UNRELATED", 100.0, "ZZZ")
    _seed_stock_signal("ZZS2GHOST", 40.0, "GBP")

    portfolio_path = tmp_path / "portfolio.json"
    portfolio_path.write_text(json.dumps({
        "ZZS2USD": {
            "ticker": "ZZS2USD", "currency": "USD", "global_shares": 1.0,
            "global_buy_price": 10.0,
            "accounts": [{"id": "gf:step2", "name": "Ghostfolio Step2", "shares": 1.0,
                          "buy_price": 10.0, "total_investment": 10.0}],
        },
        "ZZS2GHOST": {
            "ticker": "ZZS2GHOST", "currency": "GBP", "global_shares": 1.0,
            "global_buy_price": 10.0,
            "accounts": [{"id": "gf:step2", "name": "Ghostfolio Step2", "shares": 1.0,
                          "buy_price": 10.0, "total_investment": 10.0}],
        },
    }))
    config = {**load_config(), "GHOSTFOLIO_ENABLED": True, "IGNORED_TICKERS": ["ZZS2IGNORED"]}
    monkeypatch.setattr(accounts_engine, "PORTFOLIO_PATH", portfolio_path)
    monkeypatch.setattr(accounts_engine, "load_config", lambda: config)
    monkeypatch.setattr(page_routes_portfolio, "load_config", lambda: config)
    monkeypatch.setattr("helpers.price_history_helpers.get_period_anchor_closes", lambda tickers, **kwargs: {})

    rates = {"GBP": 1.0, "GBp": 0.01, "USD": 0.8, "EUR": 0.9}
    original_fetch = page_routes_portfolio.fetch_portfolio_signal_rows
    with patch("pages.page_routes_portfolio.fetch_portfolio_signal_rows", wraps=original_fetch) as fetch, \
         patch("pages.page_helpers.get_rate_to_base", side_effect=lambda currency, **kwargs: rates.get(currency, 1.0)) as fx, \
         patch("pages.page_data_portfolio.get_rate_to_base", return_value=1.0) as valuation_fx:
        all_response = client.get("/portfolio")
        assert all_response.status_code == 200
        assert {"ZZS2USD", "ZZS2GBPENCE", "ZZS2EUR", "ZZS2GHOST", "ZZS2MISSING"} <= set(fetch.call_args.args[1])
        assert "ZZS2IGNORED" not in fetch.call_args.args[1]
        assert "ZZS2UNRELATED" not in fetch.call_args.args[1]
        for ticker in ("ZZS2USD", "ZZS2GBPENCE", "ZZS2EUR", "ZZS2GHOST"):
            assert f'data-ticker="{ticker}"' in all_response.text
        for ticker in ("ZZS2IGNORED", "ZZS2MISSING", "ZZS2UNRELATED"):
            assert f'data-ticker="{ticker}"' not in all_response.text
        assert _global_market_value(all_response.text, "ZZS2USD") == pytest.approx(240.0)
        assert _global_market_value(all_response.text, "ZZS2GBPENCE") == pytest.approx(15.0)
        all_fx_currencies = [call.args[0] for call in fx.call_args_list]
        assert {"EUR", "GBP", "GBp", "USD"} <= set(all_fx_currencies)
        assert "ZZZ" not in all_fx_currencies
        assert len(all_fx_currencies) == len(set(all_fx_currencies))

        fx.reset_mock()
        valuation_fx.reset_mock()
        selected = client.get(f"/portfolio?account_id=acct:{first}")
        assert selected.status_code == 200
        assert set(fetch.call_args.args[1]) == {"ZZS2USD", "ZZS2GBPENCE", "ZZS2MISSING"}
        assert _global_market_value(selected.text, "ZZS2USD") == pytest.approx(160.0)
        assert 'data-ticker="ZZS2EUR"' not in selected.text
        assert 'data-ticker="ZZS2GHOST"' not in selected.text
        assert sorted(call.args[0] for call in fx.call_args_list) == ["GBP", "GBp", "USD"]
        assert not valuation_fx.called

        fx.reset_mock()
        valuation_fx.reset_mock()
        ghost = client.get("/portfolio?account_id=gf:step2")
        assert ghost.status_code == 200
        assert set(fetch.call_args.args[1]) == {"ZZS2USD", "ZZS2GHOST"}
        assert _global_market_value(ghost.text, "ZZS2USD") == pytest.approx(80.0)
        assert sorted(call.args[0] for call in fx.call_args_list) == ["GBP", "USD"]
        assert not valuation_fx.called

        fx.reset_mock()
        empty = client.get("/portfolio?account_id=acct:999999")
        assert empty.status_code == 200
        assert fetch.call_args.args[1] == []
        assert sorted(call.args[0] for call in fx.call_args_list) == ["GBP"]


@pytest.mark.pages
def test_cached_navigation_completes_while_upstream_is_blocked(client, tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from helpers import cache_refresh_helpers as refresh_helpers
    import daily_history_writer
    import data_engine
    from db.helpers import upsert_fx_quote
    from data_sources.yahoo_engine import yahoo_engine

    ticker = "ZZSTEP3CACHED"
    _seed_stock_signal(ticker, 100.0, "USD")
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM market_pulse_cache WHERE ticker IN ('USDGBP=X', 'GBPUSD=X')")
        conn.commit()
    finally:
        if conn:
            conn.close()
    upsert_fx_quote("USDGBP=X", 0.8, time.time() - 3600)
    holdings = {ticker: {"ticker": ticker, "global_shares": 2.0, "global_buy_price": 50.0, "accounts": []}}
    monkeypatch.setattr("accounts.accounts_engine.get_combined_holdings", lambda: holdings)
    monkeypatch.setattr(data_engine, "HISTORICAL_DIR", tmp_path)
    monkeypatch.setattr(daily_history_writer, "HISTORICAL_DIR", tmp_path)
    monkeypatch.setattr(refresh_helpers, "request_cache_refresh", refresh_helpers.submit_cache_refresh)
    started, release = threading.Event(), threading.Event()
    def stalled(*args, **kwargs):
        started.set()
        release.wait(10)
        return None
    monkeypatch.setattr(yahoo_engine, "_refresh_fx_rate", stalled)
    monkeypatch.setattr(data_engine, "fetch_daily_history", stalled)
    try:
        started_at = time.perf_counter()
        with ThreadPoolExecutor(max_workers=1) as requests:
            portfolio = requests.submit(client.get, "/portfolio").result(timeout=5)
            assert started.wait(2)
            assert not release.is_set()
            detail = requests.submit(client.get, "/stock/" + ticker).result(timeout=5)
            unrelated = requests.submit(client.get, "/api/accounts/other-accounts-list").result(timeout=5)
        elapsed = time.perf_counter() - started_at
        assert portfolio.status_code == detail.status_code == unrelated.status_code == 200
        assert _global_market_value(portfolio.text, ticker) == pytest.approx(160.0)
        assert "using cached rate" in portfolio.text
        assert "using cached rate" in detail.text
        assert not release.is_set()
        print(f"Cached Portfolio + Detail + HA completed before upstream release in {elapsed:.3f}s")
        for label, response in (("Portfolio", portfolio), ("Detail", detail), ("HA", unrelated)):
            print(label, response.headers.get("Server-Timing"))
    finally:
        release.set()
        with refresh_helpers._lock:
            pending = list(refresh_helpers._pending.values())
        for future in pending:
            future.result(timeout=5)


@pytest.mark.pages
def test_missing_fx_marks_portfolio_total_unavailable(client, monkeypatch):
    ticker = "ZZSTEP3MISSING"
    _seed_stock_signal(ticker, 100.0, "BRL")
    monkeypatch.setattr("accounts.accounts_engine.get_combined_holdings", lambda: {
        ticker: {"ticker": ticker, "global_shares": 2.0, "global_buy_price": 50.0, "accounts": []}
    })
    response = client.get("/portfolio")
    assert response.status_code == 200
    assert "Unavailable — missing FX" in response.text
    assert "conversion unavailable" in response.text
    assert 'window.FX_INCOMPLETE = true;' in response.text
    assert 'data-fx-rate=""' in response.text


@pytest.mark.pages
@pytest.mark.parametrize("quote_currency,trade_currency,pence_flag", [
    ("GBp", "GBP", False),
    ("GBp", "GBp", True),
    ("GBP", "GBp", True),
])
def test_stock_detail_pnl_uses_quote_units_across_accounts(
    client, quote_currency, trade_currency, pence_flag,
):
    ticker = f"ZZPNL{int(quote_currency == 'GBp')}{int(trade_currency == 'GBp')}{int(pence_flag)}.L"
    trade_scale = 100 if trade_currency == "GBp" else 1
    for name, shares, cost in (("First", 10, 10), ("Second", 5, 10)):
        aid = create_account(f"Pnl {name} {ticker}", "GBP")
        add_transaction(
            aid, "Buy", "2026-01-05", ticker=ticker, currency=trade_currency,
            quantity=shares, unit_price=cost * trade_scale,
            exchange_rate=1 / trade_scale, price_in_pence=pence_flag,
        )
    _seed_stock_signal(ticker, 800 if quote_currency == "GBp" else 8, quote_currency)
    _seed_market_pulse(ticker, 900 if quote_currency == "GBp" else 9)

    portfolio = client.get("/portfolio")
    assert portfolio.status_code == 200
    assert _global_market_value(portfolio.text, ticker) == pytest.approx(135)
    row = re.search(rf'data-ticker="{ticker}".*?</tr>', portfolio.text, re.DOTALL)
    assert "-15.00" in row.group(0)

    detail = client.get(f"/stock/{ticker}")
    assert detail.status_code == 200
    position = detail.text.split("Your Position (Global Aggregation)", 1)[1].split("Account Breakdown", 1)[0]
    position = " ".join(position.split())
    assert re.search(r"Current Value:</span>\s*<strong>\s*135.00 GBP\s*</strong>", position)
    assert "-15.00 GBP (-10.0%)" in position
    breakdown = detail.text.split("Account Breakdown", 1)[1].split("Position Targets", 1)[0]
    breakdown = " ".join(breakdown.split())
    assert "-10.00 GBP (-10.0%)" in breakdown
    assert "-5.00 GBP (-10.0%)" in breakdown


@pytest.mark.pages
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_earnings_column_shows_only_a_date_from_today_on(client, page):
    today = datetime.now(timezone.utc).date()
    dates = {"ZZERNPAST": today - timedelta(days=10), "ZZERNTODAY": today, "ZZERNNEXT": today + timedelta(days=20)}
    book = get_watchlist_account()["id"]
    account = create_account("Integ Earnings", "GBP") if page == "portfolio" else None
    try:
        for ticker, day in dates.items():
            _seed_stock_signal(ticker, 100.0, "GBP")
            conn = get_connection()
            try:
                conn.execute("UPDATE stock_signals SET next_earnings_date = ? WHERE ticker = ?", (day.isoformat(), ticker))
                conn.commit()
            finally:
                conn.close()
            if account:
                add_transaction(account, "Buy", "2026-01-05", ticker=ticker, currency="GBP",
                                quantity=1, unit_price=100, exchange_rate=1.0)
            else:
                add_watchlist_item(book, ticker, currency="GBP", quote_type="EQUITY")

        resp = client.get(f"/{page}")
        assert resp.status_code == 200
        rows = {ticker: re.search(rf'data-ticker="{ticker}".*?</tr>', resp.text, re.DOTALL).group(0) for ticker in dates}

        past = rows["ZZERNPAST"]
        assert dates["ZZERNPAST"].isoformat() not in past
        assert re.search(r'<td data-sort="9999-12-31" class="num-cell">-</td>', past)
        for ticker in ("ZZERNTODAY", "ZZERNNEXT"):
            day = dates[ticker].isoformat()
            assert f'<td data-sort="{day}" class="num-cell">{day}</td>' in rows[ticker]
    finally:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker LIKE 'ZZERN%'", (book,))
            if account:
                conn.execute("DELETE FROM account_transactions WHERE account_id = ?", (account,))
                conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
@pytest.mark.parametrize("profile_currency, shown", [("GBp", "16.00 GBP"), (None, "currency of ZZNOCUR.L is not known")])
def test_a_holding_without_a_stored_currency_is_valued_in_its_profile_currency_or_not_at_all(client, monkeypatch, profile_currency, shown):
    ticker = "ZZNOCUR.L"
    _seed_stock_signal(ticker, 800.0, None)
    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, ?)", (ticker, profile_currency))
        conn.commit()
        monkeypatch.setattr("accounts.accounts_engine.get_combined_holdings", lambda: {
            ticker: {"ticker": ticker, "global_shares": 2.0, "global_buy_price": 5.0, "accounts": []}
        })
        response = client.get("/portfolio")
    finally:
        conn.execute("DELETE FROM asset_profiles WHERE ticker = ?", (ticker,))
        conn.commit()
        conn.close()
    assert response.status_code == 200
    assert shown in response.text and "1,600.00" not in response.text
    assert ("£8.00" in response.text) is (profile_currency == "GBp")


@pytest.mark.pages
@pytest.mark.usefixtures("offline_yahoo")
def test_pages_show_dash_for_a_share_without_a_quant_score(client):
    aid = create_account("Integ No Score", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZNOSCOREH", company_name="No Score Held",
                     currency="GBP", quantity=1, unit_price=10, exchange_rate=1.0)
    add_watchlist_item(get_watchlist_account()["id"], "ZZNOSCOREW", "No Score Watched", None)
    for ticker in ("ZZNOSCOREH", "ZZNOSCOREW"):
        _seed_stock_signal(ticker, 10.0, "GBP")
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET composite_score = NULL, overall_signal = 'INSUFFICIENT DATA' "
                         "WHERE ticker = ?", (ticker,))
            conn.commit()
        finally:
            conn.close()

    # The earnings cell anchors the match: other empty columns also sort as -999.
    earnings_then_score = re.compile(
        r'<td data-sort="9999-12-31" class="num-cell">-</td>\s*<td data-sort="-999" class="num-cell">-</td>')
    for url, ticker in ((f"/portfolio?account_id=acct:{aid}", "ZZNOSCOREH"), ("/watchlist", "ZZNOSCOREW")):
        resp = client.get(url)
        assert resp.status_code == 200
        row = re.search(rf'<tr[^>]*data-ticker="{ticker}".*?</tr>', resp.text, re.DOTALL)
        assert row, f"no row for {ticker} on {url}"
        assert earnings_then_score.search(row.group(0)), url

    resp = client.get("/stock/ZZNOSCOREW")
    assert resp.status_code == 200
    assert ">Quant Score Band</abbr>: INSUFFICIENT DATA</h2>" in resp.text
