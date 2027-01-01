# GUI name: "Strategy Backtester". What a trade costs per ticker: the flat presets, UK stamp duty on purchases and the broker's FX fee.

from datetime import datetime, timezone
from typing import Dict, List, Optional

import time_engine
from accounts.accounts_engine import native_currencies
from config import BASE_CURRENCY
from db.database import get_connection
from data_sources.yahoo_engine import yahoo_engine
from utils import is_excluded_from_yahoo_fetch, normalize_currency_bucket, price_in_major_unit

COST_PRESETS = {
    "none": {"label": "None (also no stamp duty or FX fee)", "commission_bps": 0.0, "spread_bps": 0.0, "slippage_bps": 0.0},
    "low": {"label": "Low (10 bps per side)", "commission_bps": 5.0, "spread_bps": 3.0, "slippage_bps": 2.0},
    "typical": {"label": "Typical (25 bps per side)", "commission_bps": 10.0, "spread_bps": 10.0, "slippage_bps": 5.0},
}
STAMP_DUTY_BPS = 50.0
FX_FEE_PLANS = {
    "standard": {"label": "Freetrade Standard (0.59%)", "bps": 59.0},
    "basic": {"label": "Freetrade Basic (0.99%)", "bps": 99.0},
    "none": {"label": "None (I hold the foreign currency)", "bps": 0.0},
}
LEDGER_DUTY_BPS = (45.0, 55.0)  # fees are stored to the penny, so a small purchase never shows exactly 50
DUTY_COUNTRY = "United Kingdom"
STERLING = "GBP"
DEFAULT_BENCHMARKS = {"GBP": "SWDA.L", "USD": "SPY"}  # funds, so never charged even when no quote type is stored


def _shows_duty(buy) -> bool:
    value = buy["quantity"] * price_in_major_unit(buy["unit_price"], "GBp" if buy["price_in_pence"] else buy["currency"])
    fee = price_in_major_unit(buy["fee"], buy["fee_currency"] or buy["currency"])
    return value > 0 and LEDGER_DUTY_BPS[0] <= fee / value * 10000.0 <= LEDGER_DUTY_BPS[1]


def _duty(charged: bool, reason: str, assumed: bool = False, answer: Optional[bool] = None) -> Dict:
    return {"charged": charged, "assumed": assumed, "reason": reason, "answer": answer}


def _classify(row, answer: Optional[bool], ledger_isin: Optional[str], paid_duty: bool) -> Dict:
    if answer is not None:
        return _duty(answer, "your answer", answer=answer)
    if row["ticker"] in DEFAULT_BENCHMARKS.values() or (row["quote_type"] and row["quote_type"].upper() != "EQUITY"):
        return _duty(False, "a fund")
    if paid_duty:
        return _duty(True, "you paid it on a past purchase")
    isin = ledger_isin or row["isin"]
    if isin and not isin.startswith("GB"):
        return _duty(False, "not a UK company")
    if not isin and row["country"] != DUTY_COUNTRY:
        if row["country"]:
            return _duty(False, "not a UK company")
        return _duty(True, "company country unknown", assumed=True)
    if "FTSE100" in (row["index_membership"] or ""):
        return _duty(True, "a FTSE 100 company")
    return _duty(True, "a UK company; AIM and new listings are exempt", assumed=True)


def _with_yahoo_profile(row, ledger_isin: Optional[str]) -> Dict:
    """The row with Yahoo's quote type and country where nothing is stored; unchanged when the stored data says as much as Yahoo could, the ticker is excluded from Yahoo, or Yahoo does not answer."""
    row = dict(row)
    settled = row["quote_type"] and (row["country"] or row["isin"] or ledger_isin)
    if settled or is_excluded_from_yahoo_fetch(row["ticker"]):
        return row
    info = yahoo_engine.get_ticker_info(row["ticker"]) or {}
    return {**row, "quote_type": row["quote_type"] or info.get("quoteType"), "country": row["country"] or info.get("country")}


def stamp_duty_status(tickers: List[str], ask_yahoo: bool = False) -> Dict[str, Dict]:
    """Whether buying each ticker is charged stamp duty and why; `assumed` marks one the stored data cannot settle (nothing stored says AIM or newly listed). ask_yahoo looks up what an assumed ticker lacks, one blocking call each."""
    london = [t for t in dict.fromkeys(tickers) if time_engine.ticker_exchange_or_none(t) == "LSE"]
    out = {t: _duty(False, "not listed in London") for t in tickers}
    if not london:
        return out
    marks = ",".join("?" * len(london))
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""WITH asked(ticker) AS (VALUES {','.join('(?)' for _ in london)})
                SELECT a.ticker, COALESCE(p.quote_type, s.quote_type, m.quote_type) AS quote_type,
                       COALESCE(p.country, s.country, m.country) AS country, m.isin, m.index_membership
                FROM asked a LEFT JOIN asset_profiles p ON p.ticker = a.ticker
                LEFT JOIN stock_signals s ON s.ticker = a.ticker LEFT JOIN market_universe m ON m.ticker = a.ticker""", london,
        ).fetchall()
        buys = conn.execute(
            f"""SELECT ticker, isin, currency, quantity, unit_price, fee, fee_currency, price_in_pence FROM account_transactions
                WHERE ticker IN ({marks}) AND txn_type = 'Buy' AND is_adjustment = 0 AND quantity > 0 AND unit_price > 0""", london,
        ).fetchall()
        answers = {
            r["ticker"]: bool(r["charged"])
            for r in conn.execute(f"SELECT ticker, charged FROM stamp_duty_answers WHERE ticker IN ({marks})", london).fetchall()
        }
    finally:
        if conn:
            conn.close()
    quoted = native_currencies(london)
    isins = {b["ticker"]: b["isin"] for b in buys if b["isin"]}
    # The ledger's one fee field also holds FX fees, which can be close to 0.5%, so it is evidence only where no currency was exchanged
    paid = {
        b["ticker"] for b in buys
        if normalize_currency_bucket(quoted.get(b["ticker"])) == normalize_currency_bucket(b["currency"]) == STERLING
        and normalize_currency_bucket(b["fee_currency"] or b["currency"]) == STERLING and _shows_duty(b)
    }
    for row in rows:
        ticker = row["ticker"]
        out[ticker] = _classify(row, answers.get(ticker), isins.get(ticker), ticker in paid)
        if ask_yahoo and out[ticker]["assumed"]:
            out[ticker] = _classify(_with_yahoo_profile(row, isins.get(ticker)), None, isins.get(ticker), False)
    return out


def save_stamp_duty_answer(ticker: str, charged: Optional[bool]) -> Dict:
    """Stores the user's answer for one ticker (None forgets it) and returns the resulting status."""
    conn = None
    try:
        conn = get_connection()
        if charged is None:
            conn.execute("DELETE FROM stamp_duty_answers WHERE ticker = ?", (ticker,))
        else:
            conn.execute(
                "INSERT INTO stamp_duty_answers (ticker, charged, answered_at) VALUES (?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET charged = excluded.charged, answered_at = excluded.answered_at",
                (ticker, int(charged), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
            )
        conn.commit()
    finally:
        if conn:
            conn.close()
    return stamp_duty_status([ticker], ask_yahoo=True)[ticker]


def cost_settings(req: Dict, tickers: List[str], benchmark: Optional[str], benchmark_currency: Optional[str] = None) -> Dict:
    """The run's cost configuration: flat rates for every trade, plus the tickers that pay stamp duty (purchases) or the FX fee (both sides), in basis points."""
    preset = req["cost_preset"]
    source = req if preset == "custom" else COST_PRESETS[preset]
    out = {
        "cost_preset": preset, **{k: source[k] for k in ("commission_bps", "spread_bps", "slippage_bps")},
        "stamp_duty_bps": {}, "stamp_duty_assumed": [], "stamp_duty_assumed_benchmark": None, "fx_fee_bps": {}, "fx_fee_rate_bps": 0.0,
    }
    if preset == "none":
        return out
    priced = list(dict.fromkeys(tickers + ([benchmark] if benchmark else [])))
    if req["stamp_duty"]:
        status = stamp_duty_status(priced, ask_yahoo=True)
        out["stamp_duty_bps"] = {t: STAMP_DUTY_BPS for t in priced if status[t]["charged"]}
        out["stamp_duty_assumed"] = [t for t in tickers if status[t]["assumed"]]
        if benchmark and benchmark not in tickers and status[benchmark]["assumed"]:
            out["stamp_duty_assumed_benchmark"] = benchmark
    rate = req["fx_fee_bps"] if req["fx_fee_plan"] == "custom" else FX_FEE_PLANS[req["fx_fee_plan"]]["bps"]
    if rate:
        base = normalize_currency_bucket(BASE_CURRENCY)
        quoted = native_currencies(priced)
        if benchmark_currency:
            quoted[benchmark] = benchmark_currency  # may be known only from Yahoo, not from the stored rows
        out["fx_fee_rate_bps"] = rate
        out["fx_fee_bps"] = {t: rate for t in priced if normalize_currency_bucket(quoted.get(t)) not in (None, base)}
    return out
