"""Risk-Based Position Sizing: the rules on hand-worked figures, and one real account read through the ledger."""
import pytest

from config import DEFAULT_CONFIG
from db.database import get_connection
from risk import position_sizing as ps

pytestmark = pytest.mark.restore_tables("accounts", "account_transactions", "market_pulse_cache", "stock_signals", "asset_profiles", "quant_signals")

SIZING = dict(DEFAULT_CONFIG["POSITION_SIZING"])


def size(**changes):
    values = dict(sizing=SIZING, account_value=10_000.0, price=10.0, fx_rate=1.0, atr_pct=0.01)
    return ps.calculate_position_size(**{**values, **changes})


def test_a_calm_share_stops_at_the_cap_per_purchase():
    # risk size 0.2% of 10,000 / 2% = 1,000; one purchase at most 5% = 500
    result = size()
    assert (result["rule"], result["amount"], result["shares"]) == ("purchase_cap", 500.0, 50)
    assert (result["stop_price"], result["stop_loss"], result["gap_loss"], result["gap_risk_multiple"]) == (9.8, 10.0, 150.0, 7.5)


def test_a_volatile_share_is_sized_by_its_risk():
    # 20 / (5% x 2) = 200
    result = size(atr_pct=0.05)
    assert (result["rule"], result["amount"], result["stop_loss"]) == ("risk", 200.0, 20.0)


def test_shares_already_held_count_and_the_purchase_cap_still_applies():
    held_little = size(held_shares=10, average_cost=10.0)
    assert (held_little["rule"], held_little["amount"], held_little["position_value"]) == ("purchase_cap", 500.0, 600.0)
    held_more = size(held_shares=80, average_cost=10.0)  # risk target 1,000 less 800 held
    assert (held_more["rule"], held_more["amount"], held_more["stop_loss"]) == ("risk", 200.0, 20.0)
    assert size(held_shares=150, average_cost=10.0)["amount"] == 0.0


def test_the_share_cap_wins_over_a_larger_risk_size():
    # ATR 0.1%: risk size 10,000; 10% cap less 800 held = 200
    result = size(atr_pct=0.001, held_shares=80, average_cost=10.0)
    assert (result["rule"], result["amount"]) == ("share_cap", 200.0)


@pytest.mark.parametrize("average_cost, rule, amount", [(10.21, "below_cost", 0.0), (10.20, "purchase_cap", 500.0)])
def test_nothing_is_added_more_than_one_stop_distance_below_the_average_cost(average_cost, rule, amount):
    result = size(held_shares=10, average_cost=average_cost)
    assert (result["rule"], result["amount"]) == (rule, amount)


def test_a_marked_index_fund_has_only_its_group_limit():
    result = size(group_value=1500.0, held_shares=50, average_cost=20.0, atr_pct=None)
    assert (result["rule"], result["amount"], result["held_value"]) == ("fund_cap", 500.0, 500.0)
    assert result["stop_price"] is None and result["stop_loss"] is None and result["gap_loss"] == 300.0


def test_pence_prices_use_the_rate_and_an_expensive_share_shows_a_part():
    result = size(price=150_000.0, fx_rate=0.01, atr_pct=0.02)
    assert (result["amount"], result["shares"], result["shares_fractional"], result["one_share_value"]) == (500.0, 0, 0.3333, 1500.0)


def test_a_stop_wider_than_the_assumed_gap_sets_the_gap_loss():
    result = size(atr_pct=0.2)
    assert result["gap_pct"] == 40.0 and result["gap_loss"] == result["stop_loss"]


@pytest.mark.parametrize("changes, problem", [
    ({"account_value": 0.0}, "no_value"), ({"price": None}, "no_price"), ({"fx_rate": None}, "no_fx"),
    ({"atr_pct": None}, "no_atr"), ({"atr_pct": 0.5}, "stop_too_wide"),
])
def test_a_missing_input_gives_a_reason_and_no_size(changes, problem):
    assert size(**changes) == {"problem": problem, "problem_text": ps.PROBLEM_TEXTS[problem]}


def test_unusable_saved_settings_fall_back_to_the_defaults():
    saved = {"POSITION_SIZING": {"RISK_PER_POSITION_PCT": 0, "GAP_PCT": "x", "SHARE_CAP_PCT": 12, "INDEX_FUNDS": None}}
    result = ps.get_position_sizing_config(saved)
    assert result == {**SIZING, "SHARE_CAP_PCT": 12.0}
    assert ps.get_position_sizing_config({"POSITION_SIZING": None}) == SIZING


@pytest.fixture
def accounts():
    """Two Trading accounts: the first has 9,000 cash and 100 ZZIDX.L worth 1,000; the second only 1,000 cash."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM account_transactions")
        ids = [conn.execute("INSERT INTO accounts (name, account_type, currency, initial_cash) VALUES (?, 'Trading', 'GBP', ?)", (name, cash)).lastrowid
               for name, cash in (("One", 9000.0), ("Two", 1000.0))]
        conn.execute(
            "INSERT INTO account_transactions (account_id, txn_type, ticker, quantity, unit_price, currency, exchange_rate, txn_date, update_cash) "
            "VALUES (?, 'Buy', 'ZZIDX.L', 100, 10, 'GBP', 1, '2026-01-05', 0)", (ids[0],))
        for ticker, price in (("ZZIDX.L", 1000.0), ("ZZOTH.L", 500.0)):
            conn.execute("INSERT INTO stock_signals (ticker, current_price, currency, quote_type, last_updated) VALUES (?, ?, 'GBp', 'ETF', datetime('now'))", (ticker, price))
            conn.execute("INSERT INTO quant_signals (ticker, date, atr_pct) VALUES (?, '2026-01-06', 0.01)", (ticker,))
        conn.commit()
    finally:
        conn.close()
    return [f"acct:{i}" for i in ids]


def config(**sizing):
    return {"GHOSTFOLIO_ACCOUNTS": {"active": ["ghost"]}, "POSITION_SIZING": {**SIZING, **sizing}}


def test_the_account_value_includes_cash_and_the_group_counts_together(accounts):
    funds = [{"TICKER": "ZZIDX.L", "GROUP": "World"}, {"TICKER": "ZZOTH.L", "GROUP": "world "}]
    result = ps.size_ticker_in_account("ZZOTH.L", accounts[0], config(INDEX_FUNDS=funds))
    assert (result["account_value"], result["rule"], result["amount"], result["shares"]) == (10_000.0, "fund_cap", 1000.0, 200)
    assert result["currency"] == "GBp" and result["notes"] == []


def test_a_ticker_known_only_from_the_market_scan_uses_its_last_close_and_says_so(accounts):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO quant_signals (ticker, date, atr_pct, close_price) VALUES ('ZZSCAN.L', '2026-01-06', 0.01, 500)")
        conn.execute("INSERT INTO asset_profiles (ticker, currency, quote_type) VALUES ('ZZSCAN.L', 'GBp', 'EQUITY')")
        conn.commit()
    finally:
        conn.close()
    result = ps.size_ticker_in_account("ZZSCAN.L", accounts[0], config())
    assert (result["price"], result["currency"], result["amount"], result["shares"]) == (500.0, "GBp", 500.0, 100)
    assert result["notes"] == ["No live price, so this uses the close of 2026-01-06."]
    unsized = ps.size_ticker_in_account("ZZSCAN.L", "all", config())
    assert unsized["problem"] == "choose_account" and unsized["notes"] == result["notes"]


def test_an_unmarked_fund_follows_the_share_rules_and_says_so(accounts):
    result = ps.size_ticker_in_account("ZZOTH.L", accounts[0], config())
    assert (result["rule"], result["amount"]) == ("purchase_cap", 500.0)
    assert "in no index group" in result["notes"][0]
    marked = ps.size_ticker_in_account("ZZOTH.L", accounts[0], config(INDEX_FUNDS=[{"TICKER": "ZZOTH.L", "GROUP": "World"}]))
    assert "ZZIDX.L" in marked["notes"][0]


def test_the_combined_holding_is_a_warning_and_not_a_limit(accounts):
    result = ps.size_ticker_in_account("ZZIDX.L", accounts[1], config())
    assert result["amount"] == 50.0  # 5% of the second account alone
    combined = [note for note in result["notes"] if note.startswith("All your built-in Trading accounts together")]
    assert not combined  # 1,050 of 11,000 is under 10%
    strict = ps.size_ticker_in_account("ZZIDX.L", accounts[1], config(SHARE_CAP_PCT=8.0))
    assert strict["amount"] == 50.0 and any("9.5%" in note for note in strict["notes"])


@pytest.mark.parametrize("scope, problem", [("all", "choose_account"), ("ghost", "cash_unknown"), ("acct:999999", "unknown_account")])
def test_a_scope_that_is_not_one_known_account_gives_no_size(accounts, scope, problem):
    assert ps.size_ticker_in_account("ZZIDX.L", scope, config())["problem"] == problem


def test_the_account_value_equals_the_one_on_the_account_page(accounts):
    from accounts.accounts_engine import total_value
    account = ps.SizingAccount(accounts[0], config())
    assert account.value == total_value(int(accounts[0][5:])) == 10_000.0


def test_the_default_account_is_the_chosen_one_or_the_only_one(accounts):
    assert ps.default_account(config()) == "all"
    assert ps.default_account(config(DEFAULT_ACCOUNT=accounts[1])) == accounts[1]
    conn = get_connection()
    try:
        conn.execute("DELETE FROM accounts WHERE name = 'Two'")
        conn.commit()
    finally:
        conn.close()
    assert ps.default_account(config(DEFAULT_ACCOUNT="acct:999999")) == accounts[0]


def test_a_row_tells_nothing_to_add_from_not_known(accounts):
    account = ps.SizingAccount(accounts[0], config())
    row = {"ticker": "ZZOTH.L", "atr_pct": None}
    account.add_to_row(row, 500.0, 0.01)
    assert row["position_value"] is None and "ATR" in row["sizing_na_reason"]
    full = {"ticker": "ZZIDX.L", "atr_pct": 0.01}
    account.add_to_row(full, 1000.0, 0.01)  # 1,000 held is the whole risk size and the whole share cap
    assert (full["position_value"], full["shares"], full["risk_amount"]) == (0.0, 0, 20.0)


def test_the_endpoint_sizes_the_default_account_and_checks_its_input(client, accounts, monkeypatch):
    monkeypatch.setattr("api.routes_analysis.load_config", lambda: config(DEFAULT_ACCOUNT=accounts[0]))
    body = client.get("/api/position-sizing", params={"ticker": "zzoth.l", "risk_pct": 0.02}).json()
    assert body["account"] == accounts[0] and (body["sizing"]["rule"], body["sizing"]["amount"]) == ("risk", 100.0)
    assert client.get("/api/position-sizing", params={"ticker": "../x"}).status_code == 422
    assert client.get("/api/position-sizing", params={"ticker": "ZZOTH.L", "risk_pct": "inf"}).status_code == 422
