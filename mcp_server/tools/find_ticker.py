import time
from typing import Annotated, Any

from pydantic import Field

from constants import MCP_DISCOVERY_NAME_MAX_CHARS, MCP_FIND_TICKER_MAX_RESULTS, TICKER_SEARCH_MAX_CHARS
from db.helpers import get_stock_signal_tickers, local_ticker_scopes, search_local_tickers_all
from utils import clean_display_text, ignored_tickers_set, is_excluded_from_yahoo_fetch, is_valid_ticker
from data_sources.yahoo_engine import yahoo_engine
from ..envelope import envelope, split_units
from ..server import READ_ONLY, server

_UNITS = {
    "matches": "empty when nothing matches; best first: an exact ticker, then dashboard tickers or names that start with the query, then other dashboard matches (the query inside a ticker or at a word start in a name; each group Portfolio, Watchlist, universe), then Yahoo Finance search results the dashboard does not track",
    "total": f"matches found; dashboard matches counted in full, Yahoo Finance search returns at most {MCP_FIND_TICKER_MAX_RESULTS}",
    "truncated": "true when matches holds fewer than total: narrow the query",
    "scope": "Portfolio (held), Watchlist, Universe (in the dashboard's scanned universe), or null when the dashboard does not track the ticker",
    "has_data": "true when get_ticker_snapshot can answer for the ticker now; otherwise research_tickers fetches its data first",
    "source": "dashboard (local data) or yahoo (Yahoo Finance search, cached for an hour)",
    "exchange": "exchange name from Yahoo Finance search; null for a dashboard match",
}

_DESCRIPTION_TEXT = (
    "Finds tickers by company name or ticker, including companies outside the Portfolio, Watchlist and the dashboard's universe. "
    "Searches dashboard data first and asks Yahoo Finance only when no dashboard ticker or company name starts with the query. "
    "Each match gives ticker, name, quote type, scope (Portfolio, Watchlist, Universe or not tracked), has_data (get_ticker_snapshot answers now) "
    "and source. Use it before research_tickers or get_ticker_snapshot when you have a name, or to check a ticker exists."
)


def _strong_local_match(query: str, matches: list) -> bool:
    needle = query.upper()
    return any(
        needle in (m["ticker"].upper(), m["ticker"].upper().split(".")[0]) or (m["company_name"] or "").upper().startswith(needle)
        for m in matches
    )


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="find_ticker", description=_DESCRIPTION, annotations=READ_ONLY)
def find_ticker(query: Annotated[str, Field(min_length=1, max_length=TICKER_SEARCH_MAX_CHARS)]) -> dict[str, Any]:
    text = query.strip()
    every_local = search_local_tickers_all(text)
    local = every_local[:MCP_FIND_TICKER_MAX_RESULTS]
    total = len(every_local)
    matches = [{**m, "exchange": None, "source": "dashboard"} for m in local]
    if text and not _strong_local_match(text, local):
        seen = {m["ticker"].upper() for m in every_local}
        ignored = ignored_tickers_set()
        found = [
            r for r in (yahoo_engine.search_ticker(text, MCP_FIND_TICKER_MAX_RESULTS) or [])
            if is_valid_ticker(r["ticker"]) and r["ticker"].upper() not in seen and not is_excluded_from_yahoo_fetch(r["ticker"], ignored)
        ]
        scopes = local_ticker_scopes([r["ticker"] for r in found])
        total += len(found)
        matches += [{**r, "scope": scopes.get(r["ticker"].upper()), "source": "yahoo"} for r in found]
    scored = set(get_stock_signal_tickers())
    rows = [
        {
            "ticker": m["ticker"], "name": clean_display_text(m["company_name"], MCP_DISCOVERY_NAME_MAX_CHARS), "quote_type": m["quote_type"],
            "exchange": clean_display_text(m["exchange"], MCP_DISCOVERY_NAME_MAX_CHARS), "scope": m["scope"],
            "has_data": m["ticker"] in scored or m["scope"] in ("Portfolio", "Watchlist"), "source": m["source"],
        }
        for m in matches[:MCP_FIND_TICKER_MAX_RESULTS]
    ]
    return envelope({"matches": rows, "total": total, "truncated": total > len(rows)}, as_of=time.time(), units=_INLINE_UNITS, missing=[])
