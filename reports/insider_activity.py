"""Insider Activity report: the insider trades finviz's market-wide lists stored (source finviz in insider_transactions), with Portfolio and Watchlist tickers marked and clusters of buying flagged."""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from config import load_config
from constants import INSIDER_ACTIVITY_MAX_DAYS, INSIDER_CLUSTER_DAYS, INSIDER_CLUSTER_MIN_INSIDERS
from data_sources import finviz
from data_sources.insider import BUY, trade_totals
from db import data_source_stores as stores
from db.helpers import get_portfolio_tickers, get_watchlist_only_tickers
from utils import safe_http_url


def _cluster_sizes(buys: list[dict]) -> dict[int, int]:
    """{index of a buy: most distinct insiders buying the same ticker inside one INSIDER_CLUSTER_DAYS window that holds it}, for buys in a cluster only."""
    by_ticker: dict[str, list[int]] = {}
    for index, row in enumerate(buys):
        by_ticker.setdefault(row["ticker"], []).append(index)
    sizes: dict[int, int] = {}
    for indexes in by_ticker.values():
        indexes.sort(key=lambda i: buys[i]["trade_date"])
        days = [date.fromisoformat(buys[i]["trade_date"]) for i in indexes]
        for start in range(len(indexes)):
            window = [indexes[j] for j in range(start, len(indexes)) if (days[j] - days[start]).days <= INSIDER_CLUSTER_DAYS]
            insiders = {buys[i]["insider"] for i in window}
            if len(insiders) >= INSIDER_CLUSTER_MIN_INSIDERS:
                for i in window:
                    sizes[i] = max(sizes.get(i, 0), len(insiders))
    return sizes


def _marked(rows: list[dict]) -> list[dict]:
    portfolio, watchlist = set(get_portfolio_tickers()), set(get_watchlist_only_tickers())
    for row in rows:
        row["list_name"] = "Portfolio" if row["ticker"] in portfolio else ("Watchlist" if row["ticker"] in watchlist else None)
    return rows


def _with_clusters(rows: list[dict]) -> list[dict]:
    buys = [row for row in rows if row["txn_type"] == BUY]
    sizes = _cluster_sizes(buys)
    for index, row in enumerate(buys):
        row["cluster_insiders"] = sizes.get(index)
    for row in rows:
        row.setdefault("cluster_insiders", None)
    return rows


def _shown(row: dict) -> dict:
    return {
        "ticker": row["ticker"], "insider": row["insider"], "role": row["relationship"], "type": row["txn_type"],
        "trade_date": row["trade_date"], "price": row["price"], "shares": row["shares"], "value": row["value"],
        "filing_url": safe_http_url(row["filing_url"]), "list_name": row["list_name"], "cluster_insiders": row["cluster_insiders"],
    }


def insider_activity(days: int, min_value: float = 0.0, txn_type: Optional[str] = None) -> dict:
    """{finviz_enabled, types (every type stored in the window), data}: finviz trades of the last `days` days worth at least `min_value` dollars (a trade with no value is kept only at 0), of one type or all, newest first. A cluster is counted over every stored buy in the window, whatever the other filters hide."""
    today = datetime.now(timezone.utc).date()
    span = min(days, INSIDER_ACTIVITY_MAX_DAYS)
    since = (today - timedelta(days=span)).isoformat()
    stored = _with_clusters(_marked(stores.insider_trades_since(finviz.SOURCE, (today - timedelta(days=span + INSIDER_CLUSTER_DAYS)).isoformat())))
    window = [row for row in stored if row["trade_date"] >= since]
    kept = [row for row in window
            if (txn_type is None or row["txn_type"] == txn_type) and (min_value <= 0 or (row["value"] is not None and row["value"] >= min_value))]
    return {
        "finviz_enabled": bool(load_config()["DATA_SOURCES"][finviz.SOURCE]["enabled"]),
        "types": sorted({row["txn_type"] for row in window}),
        "data": [_shown(row) for row in kept],
    }


def week_top_buys(days: int, limit: int) -> dict:
    """{finviz_enabled, data}: the `limit` largest Buy trades of the last `days` days (value, then newest) for the Markets page card."""
    since = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    buys = [row for row in _marked(stores.insider_trades_since(finviz.SOURCE, since)) if row["txn_type"] == BUY and row["value"] is not None]
    buys.sort(key=lambda row: (row["value"], row["trade_date"]), reverse=True)
    return {
        "finviz_enabled": bool(load_config()["DATA_SOURCES"][finviz.SOURCE]["enabled"]),
        "data": [{"ticker": r["ticker"], "role": r["relationship"], "insider": r["insider"], "value": r["value"], "trade_date": r["trade_date"], "list_name": r["list_name"]} for r in buys[:limit]],
    }


def buying_by_ticker(days: int) -> dict:
    """{finviz_enabled, data}: one row per ticker insiders bought in the last `days` days, largest total value first."""
    activity = insider_activity(days, txn_type=BUY)
    by_ticker: dict[str, list[dict]] = {}
    for row in activity["data"]:
        by_ticker.setdefault(row["ticker"], []).append({**row, "txn_type": row["type"]})
    rows = []
    for ticker, trades in by_ticker.items():
        totals = trade_totals(trades, BUY)
        largest = max(trades, key=lambda t: t["value"] or 0)
        rows.append({
            "ticker": ticker, "buyers": totals["insiders"], "trades": totals["trades"], "value_usd": totals["value"],
            "largest_role": largest["role"], "largest_price_usd": largest["price"], "newest_trade": max(t["trade_date"] for t in trades),
            "cluster_insiders": max((t["cluster_insiders"] or 0 for t in trades)) or None,
        })
    rows.sort(key=lambda row: (row["value_usd"] or 0, row["newest_trade"]), reverse=True)
    return {"finviz_enabled": activity["finviz_enabled"], "data": rows}
