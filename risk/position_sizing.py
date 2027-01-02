# GUI name: "Risk-Based Position Sizing".
import math
from typing import Any, Dict, List, Optional

from config import DEFAULT_CONFIG

ALL_ACCOUNTS = "all"

RULE_LABELS = {
    "risk": "risk per position",
    "purchase_cap": "cap per purchase",
    "share_cap": "limit for one share",
    "fund_cap": "limit for one index fund group",
    "below_cost": "price below your average cost",
}
PROBLEM_TEXTS = {
    "choose_account": "Choose an account: a position size belongs to one account.",
    "unknown_account": "This account is not available.",
    "cash_unknown": "The cash of this account is not known here, so its full value is not known.",
    "no_value": "This account has no value to size from.",
    "no_price": "No current price.",
    "no_fx": "No exchange rate for this currency.",
    "no_atr": "No ATR yet, so the stop distance is not known.",
    "stop_too_wide": "The stop distance is larger than the price.",
    "held_at_cost": "The current value of this holding, or of a fund in its group, is not known.",
}


def get_position_sizing_config(config_data: dict) -> dict:
    """The POSITION_SIZING block with a default for every missing or unusable value."""
    saved = config_data.get("POSITION_SIZING")
    saved = saved if isinstance(saved, dict) else {}
    result = {}
    for key, default in DEFAULT_CONFIG["POSITION_SIZING"].items():
        value = saved.get(key)
        if isinstance(default, float):
            usable = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
            result[key] = float(value) if usable else default
        else:
            result[key] = value if isinstance(value, type(default)) else default
    return result


def index_fund_groups(sizing: dict) -> Dict[str, str]:
    """{ticker: index group} of the funds the user marked as broad index funds; letter case and spacing do not make a new group."""
    return {row["TICKER"]: " ".join(row["GROUP"].split()).casefold() for row in sizing["INDEX_FUNDS"]
            if isinstance(row, dict) and row.get("TICKER") and row.get("GROUP")}


def _no_size(problem: str) -> Dict[str, Any]:
    return {"problem": problem, "problem_text": PROBLEM_TEXTS[problem]}


def calculate_position_size(
    *,
    sizing: dict,
    account_value: Optional[float],
    price: Optional[float],
    fx_rate: Optional[float],
    atr_pct: Optional[float],
    held_shares: float = 0.0,
    average_cost: Optional[float] = None,
    group_value: Optional[float] = None,
) -> Dict[str, Any]:
    """What may still be bought of one ticker in one account. `price` is in the quote currency, every other amount in the base currency; `group_value` is what the ticker's index group holds and marks a broad index fund."""
    if not account_value or account_value <= 0:
        return _no_size("no_value")
    if not price or price <= 0:
        return _no_size("no_price")
    if not fx_rate or fx_rate <= 0:
        return _no_size("no_fx")

    is_index_fund = group_value is not None
    stop_fraction = atr_pct * sizing["STOP_MULTIPLE"] if atr_pct and atr_pct > 0 else None
    if stop_fraction is not None and stop_fraction >= 1:
        if not is_index_fund:
            return _no_size("stop_too_wide")
        stop_fraction = None
    if stop_fraction is None and not is_index_fund:
        return _no_size("no_atr")

    share_price = price * fx_rate
    held_value = held_shares * share_price
    if is_index_fund:
        limits = {"fund_cap": account_value * sizing["FUND_CAP_PCT"] / 100 - group_value}
    else:
        limits = {
            "risk": account_value * sizing["RISK_PER_POSITION_PCT"] / 100 / stop_fraction - held_value,
            "purchase_cap": account_value * sizing["PURCHASE_CAP_PCT"] / 100,
            "share_cap": account_value * sizing["SHARE_CAP_PCT"] / 100 - held_value,
        }
        if held_shares > 0 and average_cost and share_price < average_cost * (1 - stop_fraction):
            limits["below_cost"] = 0.0
    rule = min(limits, key=limits.get)
    amount = max(0.0, limits[rule])
    if limits.get("below_cost") == 0.0 and amount == 0.0:
        rule = "below_cost"

    shares = math.floor(amount / share_price + 1e-9)
    position = held_value + amount
    gap_fraction = max(sizing["GAP_PCT"] / 100, stop_fraction or 0.0)
    risk_budget = account_value * sizing["RISK_PER_POSITION_PCT"] / 100
    return {
        "problem": None,
        "rule": rule,
        "rule_label": RULE_LABELS[rule],
        "is_index_fund": is_index_fund,
        "amount": round(amount, 2),
        "shares": shares,
        "shares_fractional": round(amount / share_price, 4),
        "one_share_value": round(share_price, 2),
        "held_value": round(held_value, 2),
        "position_value": round(position, 2),
        "position_weight_pct": round(position / account_value * 100, 2),
        "stop_price": None if stop_fraction is None else round(price * (1 - stop_fraction), 4),
        "stop_loss": None if stop_fraction is None else round(position * stop_fraction, 2),
        "gap_loss": round(position * gap_fraction, 2),
        "gap_pct": round(gap_fraction * 100, 2),
        "gap_risk_multiple": None if is_index_fund else round(position * gap_fraction / risk_budget, 1),
    }


def _trading_account_scopes() -> List[str]:
    from db.account_store import get_accounts
    return [f"acct:{account['id']}" for account in get_accounts() if account["account_type"] == "Trading"]


def default_account(config_data: dict) -> str:
    """The Default Account setting, else the only Trading account, else "all", which gives no size."""
    scopes = _trading_account_scopes()
    chosen = get_position_sizing_config(config_data)["DEFAULT_ACCOUNT"]
    if chosen in scopes:
        return chosen
    return scopes[0] if len(scopes) == 1 else ALL_ACCOUNTS


class SizingAccount:
    """One account's live value, cash and holdings, read once and used for every ticker sized in it."""

    def __init__(self, scope: str, config_data: dict):
        self.scope = scope
        self.name = ""
        self.sizing = get_position_sizing_config(config_data)
        self.groups = index_fund_groups(self.sizing)
        self.problem: Optional[str] = None
        self.value: Optional[float] = None
        self.cash: Optional[float] = None
        self.priced_at_cost = False
        self.holdings: Dict[str, dict] = {}
        if scope == ALL_ACCOUNTS:
            self.problem = "choose_account"
        elif scope in config_data.get("GHOSTFOLIO_ACCOUNTS", {}).get("active", []):
            self.problem = "cash_unknown"
        elif scope not in _trading_account_scopes():
            self.problem = "unknown_account"
        else:
            self._load(int(scope.split(":", 1)[1]))

    def _load(self, account_id: int) -> None:
        from accounts.accounts_engine import AccountInputs, cash_balance, holdings_with_market_value
        inputs = AccountInputs(account_id)
        self.name = inputs.account["name"]
        self.holdings = {row["ticker"]: row for row in holdings_with_market_value(account_id, inputs, cached_rates=True)}
        self.cash = cash_balance(account_id, inputs)
        self.value = round(self.cash + sum(row["market_value"] for row in self.holdings.values()), 2)
        self.priced_at_cost = any(row["priced_at_cost"] for row in self.holdings.values())

    def _group_rows(self, ticker: str) -> List[dict]:
        group = self.groups[ticker]
        return [row for held, row in self.holdings.items() if self.groups.get(held) == group]

    def size(self, ticker: str, price: Optional[float], fx_rate: Optional[float], atr_pct: Optional[float],
             sizing: Optional[dict] = None) -> Dict[str, Any]:
        if self.problem:
            return _no_size(self.problem)
        held = self.holdings.get(ticker)
        group_rows = self._group_rows(ticker) if ticker in self.groups else None
        if any(row["priced_at_cost"] for row in (group_rows or []) + ([held] if held else [])):
            return _no_size("held_at_cost")
        result = calculate_position_size(
            sizing=sizing or self.sizing,
            account_value=self.value,
            price=price,
            fx_rate=fx_rate,
            atr_pct=atr_pct,
            held_shares=held["shares"] if held else 0.0,
            average_cost=held["buy_price"] if held else None,
            group_value=None if group_rows is None else sum(row["market_value"] for row in group_rows),
        )
        if result["problem"] is None:
            result["buy_now_amount"] = round(min(result["amount"], max(0.0, self.cash)), 2)
        return result

    def add_to_row(self, row: dict, price: Optional[float], fx_rate: Optional[float]) -> None:
        """Fills the Risk-Based Position Sizing columns of a Portfolio or Watchlist row."""
        result = self.size(row["ticker"], price, fx_rate, row.get("atr_pct"))
        problem = result["problem"]
        row["position_value"] = None if problem else result["amount"]
        row["shares"] = None if problem else result["shares"]
        row["stop_price"] = None if problem else result["stop_price"]
        row["risk_amount"] = None if problem else result["stop_loss"]
        row["sizing_na_reason"] = result.get("problem_text") or "No usable stop distance, so there is no stop price. The index fund limit does not need one."
        row["sizing_note"] = None if problem else f"{self.name}. Decided by: {result['rule_label']}. Loss at Stop counts the whole position, shares already held included."


def combined_exposure_warning(ticker: str, extra: float, sizing: dict) -> Optional[str]:
    """A note, never a limit, when all Trading accounts together would hold more of a ticker (or of its index group) than the cap for one account."""
    from accounts.accounts_engine import cash_balance, holdings_with_market_value, read_account_inputs
    from db.account_store import get_accounts
    groups = index_fund_groups(sizing)
    group = groups.get(ticker)
    total = held = 0.0
    trading = [account for account in get_accounts() if account["account_type"] == "Trading"]
    if len(trading) < 2:
        return None
    for account_id, inputs in read_account_inputs(trading).items():
        holdings = holdings_with_market_value(account_id, inputs, cached_rates=True)
        total += cash_balance(account_id, inputs) + sum(row["market_value"] for row in holdings)
        held += sum(row["market_value"] for row in holdings
                    if row["ticker"] == ticker or (group is not None and groups.get(row["ticker"]) == group))
    if total <= 0:
        return None
    weight = (held + extra) / total * 100
    cap = sizing["FUND_CAP_PCT" if group else "SHARE_CAP_PCT"]
    if weight <= cap:
        return None
    return f"All your built-in Trading accounts together would hold {weight:.1f}% in this {'index group' if group else 'ticker'}, above the {cap:g}% you set for one account."


def unmarked_funds(account: SizingAccount, quote_types: Dict[str, Optional[str]]) -> List[str]:
    """Funds held in the account that no index group covers, so they may track an index the group's room does not count."""
    return sorted(t for t in account.holdings if quote_types.get(t) in ("ETF", "MUTUALFUND") and t not in account.groups)


def _newest_scan_and_types(ticker: str, held: List[str]) -> tuple:
    from db.database import get_connection
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT date, atr_pct, close_price FROM quant_signals WHERE ticker = ? ORDER BY date DESC LIMIT 1", (ticker,)).fetchone()
        tickers = sorted({ticker, *held})
        marks = ",".join("?" * len(tickers))
        types = {r["ticker"]: r["quote_type"] for r in conn.execute(
            f"SELECT ticker, quote_type FROM asset_profiles WHERE ticker IN ({marks})", tickers)}
        types.update({r["ticker"]: r["quote_type"] for r in conn.execute(
            f"SELECT ticker, quote_type FROM stock_signals WHERE quote_type IS NOT NULL AND ticker IN ({marks})", tickers)})
        return (dict(row) if row else {}), types
    finally:
        if conn:
            conn.close()


def size_ticker_in_account(ticker: str, scope: str, config_data: dict, risk_pct: Optional[float] = None,
                           stop_multiple: Optional[float] = None) -> Dict[str, Any]:
    """The Stock Detail panel's answer: the size of one ticker in one account, with the notes a person needs to judge it."""
    from accounts.accounts_engine import current_price_map, native_currencies
    from helpers.portfolio_service import get_rate_to_base

    account = SizingAccount(scope, config_data)
    sizing = dict(account.sizing)
    if risk_pct is not None:
        sizing["RISK_PER_POSITION_PCT"] = risk_pct
    if stop_multiple is not None:
        sizing["STOP_MULTIPLE"] = stop_multiple
    scan, quote_types = _newest_scan_and_types(ticker, list(account.holdings))
    atr_pct = scan.get("atr_pct")
    price, currency = current_price_map([ticker]).get(ticker) or (None, None)
    from_scan = not price and bool(scan.get("close_price"))
    if from_scan:
        price, currency = scan["close_price"], currency or native_currencies([ticker]).get(ticker)
    fx_rate = get_rate_to_base(currency, cache_only=True) if currency else None
    result = account.size(ticker, price, fx_rate, atr_pct, sizing)
    result.update(price=price, currency=currency, atr_pct=atr_pct, account_value=account.value, cash=account.cash)

    notes = [f"No live price, so this uses the close of {scan['date']}."] if from_scan else []
    if result["problem"] is None:
        if result["is_index_fund"]:
            others = [t for t in unmarked_funds(account, quote_types) if t != ticker]
            if others:
                notes.append("Not counted, because they are in no index group: " + ", ".join(others) + ". If one tracks the same index, the real room is smaller.")
        elif quote_types.get(ticker) in ("ETF", "MUTUALFUND"):
            notes.append("This fund is in no index group, so the share limits apply. Mark broad index funds in Settings, Risk-Based Position Sizing.")
        if account.priced_at_cost:
            notes.append("Part of the account has no current price and counts at its cost, so the account value is approximate.")
        warning = combined_exposure_warning(ticker, result["amount"], sizing)
        if warning:
            notes.append(warning)
    result["notes"] = notes
    return result
