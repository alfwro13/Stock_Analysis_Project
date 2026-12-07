import time
from typing import Annotated, Any, Literal, Optional

from pydantic import Field

from accounts.accounts_engine import native_currencies
from constants import (
    QUANT_SCAN_MIN_BARS,
    MCP_WATCHLIST_DEFAULT_ROWS,
    MCP_WATCHLIST_MAX_OFFSET,
    MCP_WATCHLIST_MAX_ROWS,
    MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS,
    ML_FEATURE_MAX_AGE_TRADING_DAYS,
    QUOTE_CLOSE_GRACE_SECONDS,
)
from db.database import get_watchlist_tickers
from db.account_store import get_all_holding_price_limits, get_watchlist_account
from db.helpers import get_mutual_fund_tickers, get_next_earnings_dates, parse_utc_epoch
from helpers.fundamentals_helpers import REVERSE_DCF_VERDICTS
from helpers.price_history_helpers import short_history_tickers
from markets.market_pulse import get_all_cached_pulse
from pages.page_data_signal_rows import fetch_watchlist_signal_rows
from quant.score_analysis import (
    compute_regime_weighted_score_batch,
    evaluate_buy_recommendation_batch,
    evaluate_pillar_confluence_batch,
)
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import is_missing_sector, upcoming_iso_date
from risk.xray_engine import BENCHMARK_SYMBOL

from .. import freshness
from ..discovery import CompositeScore, list_flags
from ..envelope import ML_CONFIDENCE_UNITS, NIGHTLY_STALE_AFTER_SECONDS, ExpectedGap, envelope, iso_utc, split_units
from ..server import READ_ONLY, server
from ..prices import cached_price, refresh_behind_quotes

_UNITS = {
    "filters": "scope (all, held, or watchlist_only = not held), min_composite_score and only_buy_recommended all apply before paging; a ticker with no composite score never matches min_composite_score, and one with no Buy Recommendation never matches only_buy_recommended",
    "limit/offset": f"limit is 1 to {MCP_WATCHLIST_MAX_ROWS} (default {MCP_WATCHLIST_DEFAULT_ROWS}), offset counts matching tickers in the Watchlist page's order; a larger limit is refused. total_matches counts every match, truncated says more remain, and next_offset is the offset of the next page (null on the last). missing names only the tickers on the returned page",
    "compact": "when true a field whose value is null is left out of the row (price, position_targets and the like disappear when empty), so an absent field means not available, never zero",
    "price.value": "latest regular-session price in price.currency, in the instrument's own quote unit; GBp means pence, not pounds. Never an extended-hours tick",
    "price.source": "shared_cache: the Market Pulse cache; nightly_price: the nightly stock_signals price, used when the cache was last refreshed before the ticker's own exchange's last close or is stuck behind the nightly price (or the cache has no price)",
    "price.day_change/day_change_pct": "change since the previous regular close: per share in price.currency, and percent. For nightly_price it is the move between the last two stored daily closes, and null when the stored history does not end at that price",
    "price.stale": f"judged on the ticker's own exchange session, not the envelope's markets. While that exchange is open, true when the quote is older than the dashboard's refresh floor (5 minutes or twice the refresh interval); while it is closed, true when the quote was taken more than {QUOTE_CLOSE_GRACE_SECONDS // 60} minutes before that exchange's last close. A call first fetches the behind and missing quotes on its page (mutual funds aside: one NAV a day) and waits up to {MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS} seconds, so a stale row means that fetch had not finished, the exchange has just opened and its delayed feed is not yet settled, or the quote is from before a close that no later fetch or nightly run has replaced yet. A pre-close quote yields to the nightly price only once the nightly run has written a newer one",
    "freshness": "behind when any returned row (mutual funds aside) has price.stale true; freshness.reason names them",
    "held": "true when the ticker is also held in a Trading or Ghostfolio account; the Watchlist page lists held tickers too",
    "overall_signal/composite_score": "the nightly Quant Scan's System Verdict and its -100 to +100 composite score (negative is bearish)",
    "trend_50d/trend_200d": "the direction of the 50- or 200-day average itself, UP when it is above where it stood 21 trading days earlier, else DOWN; it says nothing about the price, so for price against the average use sma_50/sma_200 from get_ticker_snapshot; null when the average or price is missing or fewer than 21 days of the average exist",
    "rsi_14": "0-100",
    "atr_pct, mom_1m, mom_3m, week52_pct": "fractions (0.05 = 5%); week52_pct is the position inside the 52-week range, 0 at the low and 1 at the high",
    "ml_confidence": ML_CONFIDENCE_UNITS,
    "trap_phase": "the ticker's current Market Trap & Recovery Monitor phase, null when it has none",
    "pillar_confluence": "bullish or bearish when at least two of the technical, statistical and ML pillars agree over the last 5 trading days and none disagrees; null means no confluence, not missing data",
    "buy_recommendation": "present only for a bullish pillar confluence with the inputs for a reward:risk estimate; recommended is true when risk_reward (a ratio) reaches the Settings minimum",
    "bullish_confluence_count/buy_recommended_count": "tickers with a bullish Signal Pillar Confluence and tickers with a Buy Recommendation marked recommended, counted over every Watchlist ticker that passes scope and min_composite_score (not only the returned page, and not narrowed by only_buy_recommended). A buy_recommendation column that is null on every row is expected when bullish_confluence_count is 0",
    "regime_weighted_score": "0-100 Regime-Weighted Conviction Score; null when the market regime vetoes it (Crash, or market stress at the threshold), no regime exists yet, or the ticker lacks a composite score or ML confidence",
    "implied_fcf_cagr/expectation_gap/dcf_verdict": "Reverse DCF from the stored run (an equity-based reverse DCF at the cost of equity, not an enterprise-value/WACC model): implied_fcf_cagr is the yearly free-cash-flow growth over 10 years the market cap implies, a fraction (0.07 = 7%); expectation_gap is implied minus the company's own historical growth, in fraction points; dcf_verdict is one of " + ", ".join(REVERSE_DCF_VERDICTS) + "; all three are null when no Reverse DCF is stored or it could not be computed (get_ticker_snapshot gives the status)",
    "position_targets": "the Watchlist's low_limit (buy) and high_limit (sell) prices in price.currency, null when unset",
    "next_earnings_date": "YYYY-MM-DD from the nightly Quant Scan / weekly Universe Fundamentals sync; null when unknown or when Yahoo has not published a date after the last report (a past date is never returned)",
    "signals_as_of": "UTC time of the nightly stock_signals row behind the signals; signals_stale is true when it is older than 5 days (a missed nightly run)",
}


def _trend(label: Optional[str], average: Optional[float], price: Optional[float]) -> Optional[str]:
    return label if price and average is not None else None


def _confluence(result: Optional[dict]) -> Optional[dict]:
    if not result or not result.get("confluence"):
        return None
    pillars = result["bullish_pillars"] if result["direction"] == "bullish" else result["bearish_pillars"]
    return {"direction": result["direction"], "pillars": pillars}


def _buy_recommendation(result: Optional[dict]) -> Optional[dict]:
    if not result:
        return None
    return {"recommended": result["recommended"], "risk_reward": result["risk_reward"]["risk_reward"]}


def _regime_score(result: Optional[dict]) -> Optional[dict]:
    return None if not result else {"score": result["score"], "regime": result["regime"]}


def _page_prices(page: list, currencies: dict) -> dict:
    pulse = get_all_cached_pulse()
    return {ticker: cached_price(ticker, currencies[ticker], pulse) for ticker in page}


def _behind(priced_by_ticker: dict, funds: set, include_unpriced: bool) -> list:
    return [
        ticker for ticker, priced in priced_by_ticker.items()
        if ticker not in funds and (priced[0]["stale"] if priced else include_unpriced)
    ]


def _stale_reason(stale: list, cap: int = 10) -> Optional[str]:
    if not stale:
        return None
    named = ", ".join(stale[:cap]) + (f" and {len(stale) - cap} more" if len(stale) > cap else "")
    return f"{len(stale)} returned Watchlist ticker(s) have price.stale true (see units price.stale): {named}"


def _without_nulls(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    kept = {key: _without_nulls(item) for key, item in value.items()}
    return {key: item for key, item in kept.items() if item is not None and item != {}}


_DESCRIPTION_TEXT = "Watchlist tickers with their key signals, as the Watchlist page shows them and in its order: regular-session price, System Verdict and composite score, trend, RSI, momentum, ML confidence, Trap Monitor phase, Signal Pillar Confluence, Buy Recommendation, Regime-Weighted Conviction Score, Position Targets and next earnings. Tickers you also hold are included and flagged held. Returns one page (default 25, at most 50 tickers); total_matches, truncated and next_offset say whether to ask for more with offset, and scope, min_composite_score and only_buy_recommended narrow the list first. Behind quotes on the returned page are fetched first (a short wait), so prices are as fresh as the market allows. A value that is not available is null and listed in missing."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_watchlist", annotations=READ_ONLY, description=_DESCRIPTION)
def get_watchlist(
    scope: Annotated[Literal["all", "held", "watchlist_only"], Field(description="all, only tickers you also hold, or only tickers you do not hold")] = "all",
    min_composite_score: Annotated[Optional[CompositeScore], Field(description="keep tickers whose composite score is at least this (-100 to 100); a ticker with no score is left out")] = None,
    only_buy_recommended: Annotated[bool, Field(description="keep only tickers with a Buy Recommendation marked recommended")] = False,
    limit: Annotated[int, Field(ge=1, le=MCP_WATCHLIST_MAX_ROWS)] = MCP_WATCHLIST_DEFAULT_ROWS,
    offset: Annotated[int, Field(ge=0, le=MCP_WATCHLIST_MAX_OFFSET, description="matching tickers to skip, to read the next page")] = 0,
    compact: Annotated[bool, Field(description="leave out every field that is null, to shorten each row")] = False,
) -> dict[str, Any]:
    tickers = list(dict.fromkeys(get_watchlist_tickers()))
    held = {ticker for ticker, flag in list_flags().items() if flag == "portfolio"}
    if scope != "all":
        tickers = [t for t in tickers if (t in held) == (scope == "held")]
    rows, _ = fetch_watchlist_signal_rows(BENCHMARK_SYMBOL, tickers)
    by_ticker = {row["ticker"]: dict(row) for row in rows}
    if min_composite_score is not None:
        tickers = [
            t for t in tickers
            if t in by_ticker and by_ticker[t]["composite_score"] is not None and by_ticker[t]["composite_score"] >= min_composite_score
        ]

    confluence = evaluate_pillar_confluence_batch(tickers)
    regime_scores = compute_regime_weighted_score_batch(tickers)
    recommendations = evaluate_buy_recommendation_batch(
        tickers, confluence_by_ticker=confluence, regime_score_by_ticker=regime_scores,
    )
    bullish_confluences = sum(1 for t in tickers if (confluence.get(t) or {}).get("direction") == "bullish")
    buy_recommended = sum(1 for t in tickers if (recommendations.get(t) or {}).get("recommended"))
    if only_buy_recommended:
        tickers = [t for t in tickers if (recommendations.get(t) or {}).get("recommended")]
    total = len(tickers)
    page = tickers[offset:offset + limit]

    currencies = native_currencies(page)
    row_currency = {t: (by_ticker.get(t) or {}).get("currency") or currencies.get(t) for t in page}
    funds = get_mutual_fund_tickers(page)
    priced_by_ticker = _page_prices(page, row_currency)
    if refresh_behind_quotes(_behind(priced_by_ticker, funds, include_unpriced=True), "watchlist", MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS):
        priced_by_ticker = _page_prices(page, row_currency)
    stale_rows = _behind(priced_by_ticker, funds, include_unpriced=False)
    earnings = get_next_earnings_dates(page)
    reverse_dcf = get_reverse_dcf_values(page)
    account = get_watchlist_account()
    limits = get_all_holding_price_limits()

    entries = []
    epochs = []
    no_signals = []
    no_price = []
    no_change = []
    no_ml = []
    no_week52 = []
    for ticker in page:
        row = by_ticker.get(ticker)
        currency = row_currency[ticker]
        priced = priced_by_ticker[ticker]
        price = priced[0] if priced else None
        if priced:
            epochs.append(priced[2])
            if price["day_change"] is None:
                no_change.append(ticker)
        else:
            no_price.append(ticker)

        signals_epoch = None
        if row is None:
            no_signals.append(ticker)
        else:
            signals_epoch = parse_utc_epoch(row["last_updated"]) or None
            epochs.append(signals_epoch)
            if row["ml_confidence_score"] is None:
                no_ml.append(ticker)
            if row["week52_pct"] is None:
                no_week52.append(ticker)

        earnings_date = (earnings.get(ticker) or {}).get("next_earnings_date")
        target = limits.get((account["id"], ticker), {}) if account else {}
        name = row["resolved_company_name"] if row else None
        entry = {
            "ticker": ticker,
            "name": None if name == ticker else name,
            "sector": None if row is None or is_missing_sector(row["sector"]) else row["sector"],
            "currency": currency,
            "held": ticker in held,
            "price": price,
            "overall_signal": row["overall_signal"] if row else None,
            "composite_score": row["composite_score"] if row else None,
            "trend_50d": _trend(row["trend_50d"], row["ma_50_day"], row["current_price"]) if row else None,
            "trend_200d": _trend(row["trend_200d"], row["ma_200_day"], row["current_price"]) if row else None,
            "rsi_14": row["rsi_14"] if row else None,
            "atr_pct": row["atr_pct"] if row else None,
            "mom_1m": row["mom_1m"] if row else None,
            "mom_3m": row["mom_3m"] if row else None,
            "week52_pct": row["week52_pct"] if row else None,
            "ml_confidence": row["ml_confidence_score"] if row else None,
            "trap_phase": row["trap_phase"] if row else None,
            "pillar_confluence": _confluence(confluence.get(ticker)),
            "buy_recommendation": _buy_recommendation(recommendations.get(ticker)),
            "regime_weighted_score": _regime_score(regime_scores.get(ticker)),
            "implied_fcf_cagr": (reverse_dcf.get(ticker) or {}).get("implied_fcf_cagr"),
            "expectation_gap": (reverse_dcf.get(ticker) or {}).get("expectation_gap"),
            "dcf_verdict": (reverse_dcf.get(ticker) or {}).get("verdict"),
            "position_targets": {"low_limit": target.get("low_limit"), "high_limit": target.get("high_limit")},
            "next_earnings_date": upcoming_iso_date(earnings_date),
            "signals_as_of": None if signals_epoch is None else iso_utc(signals_epoch),
            "signals_stale": signals_epoch is not None and time.time() - signals_epoch > NIGHTLY_STALE_AFTER_SECONDS,
        }
        entries.append(_without_nulls(entry) if compact else entry)

    missing = []
    if no_signals:
        missing.append(f"{len(no_signals)} Watchlist ticker(s) have no stock_signals row yet, so their signals are null: " + ", ".join(no_signals))
    if no_price:
        missing.append(f"{len(no_price)} Watchlist ticker(s) have no cached price, so price is null: " + ", ".join(no_price))
    if no_change:
        missing.append(f"{len(no_change)} Watchlist ticker(s) have no day change, so price.day_change and day_change_pct are null: " + ", ".join(no_change))
    short = short_history_tickers(no_ml + no_week52)
    for group, gap in (([t for t in no_week52 if t not in short], str), ([t for t in no_week52 if t in short], ExpectedGap)):
        if group:
            missing.append(gap(
                f"{len(group)} Watchlist ticker(s) have no week52_pct on their newest Quant Scan row, so week52_pct is null "
                f"(it needs {QUANT_SCAN_MIN_BARS} daily bars)" + ("; these have fewer stored bars" if gap is ExpectedGap else "") + ": " + ", ".join(group)
            ))
    if no_ml and not freshness.pending("ml_confidence"):
        for group, gap in (([t for t in no_ml if t not in short], str), ([t for t in no_ml if t in short], ExpectedGap)):
            if group:
                missing.append(gap(
                    f"{len(group)} Watchlist ticker(s) have no ML Confidence score from the last {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days, "
                    f"so ml_confidence is null and regime_weighted_score, which needs it, is null too (Daily ML Inference scores only tickers the Quant Scan has scored, which needs {QUANT_SCAN_MIN_BARS} daily bars, so a recent listing has none)"
                    + ("; these have fewer stored bars" if gap is ExpectedGap else "") + ": " + ", ".join(group)
                ))
    known = [e for e in epochs if e is not None]
    next_offset = offset + len(entries) if offset + len(entries) < total else None
    return envelope(
        {
            "count": len(entries), "total_matches": total, "truncated": next_offset is not None, "next_offset": next_offset,
            "bullish_confluence_count": bullish_confluences, "buy_recommended_count": buy_recommended, "tickers": entries,
        },
        as_of=min(known) if known else None, units=_INLINE_UNITS, missing=missing,
        stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, behind=True if stale_rows else None, behind_reason=_stale_reason(stale_rows),
        features=("reverse_dcf", "ml_confidence"),
    )
