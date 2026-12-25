import time
from statistics import median_high
from typing import Annotated, Any, Literal, Optional

from pydantic import Field

from accounts.accounts_engine import native_currencies
from constants import (
    ML_MIN_BARS,
    WEEK52_MIN_BARS,
    MCP_WATCHLIST_DEFAULT_ROWS,
    MCP_WATCHLIST_MAX_OFFSET,
    MCP_WATCHLIST_MAX_ROWS,
    MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS,
    ML_FEATURE_MAX_AGE_TRADING_DAYS,
    QUOTE_CLOSE_GRACE_SECONDS,
    REGIME_INPUT_MAX_AGE_TRADING_DAYS,
)
from data_sources import lsedata
from db.database import get_watchlist_tickers
from db.account_store import get_all_holding_price_limits, get_watchlist_account
from db.helpers import get_mutual_fund_tickers, get_next_earnings_dates, parse_utc_epoch
from helpers.price_history_helpers import short_history_tickers
from macro.regime_engine import crash_veto_inputs
from markets.market_pulse import get_all_cached_pulse
from pages.page_data_signal_rows import fetch_watchlist_signal_rows
from quant.score_analysis import (
    compute_regime_weighted_score_batch,
    crash_veto_reason,
    evaluate_buy_recommendation_batch,
    evaluate_pillar_confluence_batch,
)
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import is_missing_sector, upcoming_iso_date
from risk.xray_engine import BENCHMARK_SYMBOL

from .. import freshness
from ..discovery import CompositeScore, list_flags
from ..envelope import COMPOSITE_SCORE_UNITS, EARNINGS_ESTIMATE_UNITS, ML_CONFIDENCE_UNITS, NEXT_EARNINGS_UNITS, NIGHTLY_STALE_AFTER_SECONDS, PRICE_DAY_CHANGE_UNITS, PRICE_VALUE_UNITS, REVERSE_DCF_COLUMNS_UNITS, FRACTION_PLACES, PRICE_PLACES, SCORE_PLACES, ExpectedGap, envelope, iso_utc, rounded, split_units, without_null_keys, without_nulls
from ..server import READ_ONLY, server
from ..prices import cached_price, judging_time, refresh_behind_quotes, shown_times, use_live_prices

_UNITS = {
    "filters": "scope (all, held, or watchlist_only = not held), min_composite_score and only_buy_recommended apply before paging; a ticker without the value never matches that filter",
    "limit/offset": f"limit 1 to {MCP_WATCHLIST_MAX_ROWS} (default {MCP_WATCHLIST_DEFAULT_ROWS}; larger is refused); offset counts matches in the chosen order. total_matches counts all matches, truncated says more remain, next_offset is the next page's offset (null on the last). missing names only this page's tickers",
    "compact": "when true, a row leaves out null fields (not available, never zero), name and sector (get_ticker_snapshot has them) and held when false",
    "view": "full (default) or targets: every row with only ticker, currency, price (value, as_of), atr_pct and position_targets, null fields left out, for reviewing Position Targets; a row without position_targets has none set",
    "price.value": PRICE_VALUE_UNITS,
    "price.currency": "left out when it equals the row's currency",
    "price.source": "nightly_price: the nightly stock_signals price, used when the Market Pulse cache predates the exchange's last close, trails the nightly price or has none; finviz: Finviz, because Yahoo gave no quote; left out for a Yahoo price in the Market Pulse cache (the usual source)",
    "price.day_change/day_change_pct": PRICE_DAY_CHANGE_UNITS,
    "price.stale": f"present (true) only when stale. Judged on the ticker's own exchange session: while open, older than the refresh floor (5 minutes or twice the refresh interval); while closed, taken over {QUOTE_CLOSE_GRACE_SECONDS // 60} minutes before that exchange's last close. Each call first fetches the page's behind and missing quotes (mutual funds aside) and waits up to {MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS} seconds, so stale means that fetch had not finished, the exchange just opened, Yahoo gave no quote, or no fetch or nightly run has replaced a pre-close quote yet",
    "freshness": "behind when any returned row (mutual funds aside) has price.stale true; freshness.reason names them",
    "held": "also held in a Trading or Ghostfolio account (the Watchlist page lists held tickers too)",
    "overall_signal/composite_score": f"the nightly Quant Scan's System Verdict and its {COMPOSITE_SCORE_UNITS}",
    "trend_50d/trend_200d": "the direction of the 50- or 200-day average itself, UP when it is above its level 21 trading days earlier, else DOWN; not the price against it (use sma_50/sma_200 from get_ticker_snapshot); null when the average or price is missing or under 21 days of it exist",
    "rsi_14": "0-100",
    "atr_pct, mom_1m, mom_3m, week52_pct": "fractions (0.05 = 5%); week52_pct is the place in the 52-week range of daily closes, 0 at the low, 1 at the high (the range in get_ticker_snapshot is Yahoo's own and can differ)",
    "ml_confidence": ML_CONFIDENCE_UNITS,
    "trap_phase": "current Market Trap & Recovery Monitor phase, null when NEUTRAL or not scanned",
    "pillar_confluence": "bullish or bearish when at least two of the technical, statistical and ML pillars agree over the last 5 trading days and none disagrees; omitted means no confluence, not missing data",
    "buy_recommendation": "only for a bullish confluence with reward:risk inputs; recommended is true when risk_reward (a ratio) reaches the Settings minimum; omitted otherwise",
    "bullish_confluence_count/buy_recommended_count": "Watchlist tickers passing scope and min_composite_score (all pages, ignoring only_buy_recommended) with a bullish confluence, and with a recommended Buy Recommendation. When bullish_confluence_count is 0, buy_recommendation is omitted on every row by design",
    "regime_weighted_score": "0-100 Regime-Weighted Conviction Score, weighted for the market regime named once beside tickers in regime; null when the Crash Veto blanks every score (expected names the cause), no current regime exists, or composite score or ML confidence is missing",
    "implied_fcf_cagr/expectation_gap/dcf_verdict/dcf_long_term_verdict": REVERSE_DCF_COLUMNS_UNITS,
    "position_targets": "the Watchlist's low_limit (buy) and high_limit (sell) prices in price.currency; each limit and the whole key omitted when unset",
    "next_earnings_date": NEXT_EARNINGS_UNITS,
    "earnings_estimated": EARNINGS_ESTIMATE_UNITS,
    "signals_as_of": "beside tickers: the usual UTC time of the page's nightly stock_signals rows (left out when no row has one); a row carries its own only when over 10 minutes from it (null = time unknown). signals_stale: true on a row over 5 days old (a missed nightly run), else left out",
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


def _shown_units(units: Optional[dict], targets_view: bool) -> Optional[dict]:
    return {key: units[key] for key in _TARGETS_VIEW_UNITS} if units and targets_view else units


def _page_prices(page: list, currencies: dict, now: float) -> dict:
    pulse = get_all_cached_pulse(now)
    return {ticker: cached_price(ticker, currencies[ticker], pulse, now) for ticker in page}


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


_TARGETS_VIEW_FIELDS = ("ticker", "currency", "price", "atr_pct", "position_targets")
_TARGETS_VIEW_UNITS = (
    "filters", "limit/offset", "view", "price.value", "price.currency", "price.stale", "freshness", "atr_pct, mom_1m, mom_3m, week52_pct", "position_targets",
)
_SAME_SIGNALS_RUN_SECONDS = 600
_COMPACT_DROPPED = ("name", "sector")
_OMITTED_WHEN_NULL = ("pillar_confluence", "buy_recommendation", "implied_fcf_cagr", "expectation_gap", "dcf_verdict", "dcf_long_term_verdict")


def _shown_price(price: Optional[dict], currency: Optional[str], targets_view: bool) -> Optional[dict]:
    if price is None:
        return None
    shown = dict(price)
    if shown["source"] in ("shared_cache", lsedata.SOURCE):
        del shown["source"]
    if shown["currency"] == currency:
        del shown["currency"]
    if targets_view:
        shown = {key: shown.get(key) for key in ("value", "currency", "as_of", "stale") if key in shown}
    if shown.get("stale") is False:
        del shown["stale"]
    return shown


def _shown_row(entry: dict, compact: bool, targets_view: bool) -> dict:
    row = {**entry, "price": _shown_price(entry["price"], entry["currency"], targets_view)}
    if targets_view:
        return without_nulls({key: row.get(key) for key in _TARGETS_VIEW_FIELDS})
    if not compact:
        return without_null_keys(row, _OMITTED_WHEN_NULL)
    for key in _COMPACT_DROPPED:
        row.pop(key)
    if row["held"] is False:
        del row["held"]
    return without_nulls(row)


_DESCRIPTION_TEXT = "Watchlist tickers with their key signals, as the Watchlist page shows them, by default in its order: regular-session price, System Verdict and composite score, trend, RSI, momentum, ML confidence, Trap Monitor phase, Signal Pillar Confluence, Buy Recommendation, Regime-Weighted Conviction Score, Position Targets and next earnings. Tickers you also hold are included and flagged held. Returns one page (default 25, at most 50 tickers); total_matches, truncated and next_offset say whether to ask for more with offset, and scope, min_composite_score and only_buy_recommended narrow the list first; view=targets gives only price, atr_pct and Position Targets per row. Behind quotes on the returned page are fetched first (a short wait), so prices are as fresh as the market allows. A value that is not available is null and listed in missing."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_watchlist", annotations=READ_ONLY, description=_DESCRIPTION)
def get_watchlist(
    scope: Annotated[Literal["all", "held", "watchlist_only"], Field(description="all, only tickers you also hold, or only tickers you do not hold")] = "all",
    min_composite_score: Annotated[Optional[CompositeScore], Field(description="keep tickers whose composite score is at least this (-100 to 100); a ticker with no score is left out")] = None,
    only_buy_recommended: Annotated[bool, Field(description="keep only tickers with a Buy Recommendation marked recommended")] = False,
    limit: Annotated[int, Field(ge=1, le=MCP_WATCHLIST_MAX_ROWS)] = MCP_WATCHLIST_DEFAULT_ROWS,
    offset: Annotated[int, Field(ge=0, le=MCP_WATCHLIST_MAX_OFFSET, description="matching tickers to skip, to read the next page")] = 0,
    compact: Annotated[bool, Field(description="leave out null fields, name, sector and held when false, to shorten each row")] = False,
    view: Annotated[Literal["full", "targets"], Field(description="targets: only price, atr_pct and position_targets per row, for reviewing Position Targets")] = "full",
    order: Annotated[Literal["watchlist", "lowest_score"], Field(description="watchlist: the Watchlist page's order; lowest_score: weakest composite score first, tickers without a score last")] = "watchlist",
) -> dict[str, Any]:
    tickers = list(dict.fromkeys(get_watchlist_tickers()))
    held = {ticker for ticker, flag in list_flags().items() if flag == "portfolio"}
    if scope != "all":
        tickers = [t for t in tickers if (t in held) == (scope == "held")]
    use_live_prices()
    rows, _ = fetch_watchlist_signal_rows(BENCHMARK_SYMBOL, tickers)
    by_ticker = {row["ticker"]: dict(row) for row in rows}
    if min_composite_score is not None:
        tickers = [
            t for t in tickers
            if t in by_ticker and by_ticker[t]["composite_score"] is not None and by_ticker[t]["composite_score"] >= min_composite_score
        ]

    targets_view = view == "targets"
    confluence, regime_scores, recommendations = {}, {}, {}
    veto_inputs = None
    if not targets_view or only_buy_recommended:
        veto_inputs = crash_veto_inputs()
        confluence = evaluate_pillar_confluence_batch(tickers)
        regime_scores = compute_regime_weighted_score_batch(tickers, inputs=veto_inputs)
        recommendations = evaluate_buy_recommendation_batch(
            tickers, confluence_by_ticker=confluence, regime_score_by_ticker=regime_scores,
        )
    bullish_confluences = sum(1 for t in tickers if (confluence.get(t) or {}).get("direction") == "bullish")
    buy_recommended = sum(1 for t in tickers if (recommendations.get(t) or {}).get("recommended"))
    if only_buy_recommended:
        tickers = [t for t in tickers if (recommendations.get(t) or {}).get("recommended")]
    if order == "lowest_score":
        scores = {t: (by_ticker.get(t) or {}).get("composite_score") for t in tickers}
        tickers.sort(key=lambda t: (scores[t] is None, scores[t] or 0))
    total = len(tickers)
    page = tickers[offset:offset + limit]

    currencies = native_currencies(page)
    row_currency = {t: (by_ticker.get(t) or {}).get("currency") or currencies.get(t) for t in page}
    funds = get_mutual_fund_tickers(page)
    judged_at = judging_time()
    priced_by_ticker = _page_prices(page, row_currency, judged_at)
    if refresh_behind_quotes(_behind(priced_by_ticker, funds, include_unpriced=True), "watchlist", MCP_WATCHLIST_QUOTE_REFRESH_WAIT_SECONDS):
        priced_by_ticker = _page_prices(page, row_currency, judged_at)
    stale_rows = _behind(priced_by_ticker, funds, include_unpriced=False)
    earnings = get_next_earnings_dates(page)
    reverse_dcf = get_reverse_dcf_values(page)
    account = get_watchlist_account()
    limits = get_all_holding_price_limits()

    signal_epochs = [epoch for t in page if t in by_ticker and (epoch := parse_utc_epoch(by_ticker[t]["last_updated"]))]
    page_signals_epoch = median_high(signal_epochs) if signal_epochs else None

    entries = []
    epochs = []
    shown = []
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
            shown.extend(shown_times(price))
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
            shown.append(signals_epoch)
            if row["ml_confidence_score"] is None:
                no_ml.append(ticker)
            if row["week52_pct"] is None:
                no_week52.append(ticker)

        earnings_reading = earnings.get(ticker) or {}
        earnings_date = upcoming_iso_date(earnings_reading.get("next_earnings_date"))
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
            "rsi_14": rounded(row["rsi_14"], SCORE_PLACES) if row else None,
            "atr_pct": rounded(row["atr_pct"], FRACTION_PLACES) if row else None,
            "mom_1m": rounded(row["mom_1m"], FRACTION_PLACES) if row else None,
            "mom_3m": rounded(row["mom_3m"], FRACTION_PLACES) if row else None,
            "week52_pct": rounded(row["week52_pct"], FRACTION_PLACES) if row else None,
            "ml_confidence": row["ml_confidence_score"] if row else None,
            "trap_phase": row["trap_phase"] if row and row["trap_phase"] != "NEUTRAL" else None,
            "pillar_confluence": _confluence(confluence.get(ticker)),
            "buy_recommendation": _buy_recommendation(recommendations.get(ticker)),
            "regime_weighted_score": (regime_scores.get(ticker) or {}).get("score"),
            "implied_fcf_cagr": rounded((reverse_dcf.get(ticker) or {}).get("implied_fcf_cagr"), FRACTION_PLACES),
            "expectation_gap": rounded((reverse_dcf.get(ticker) or {}).get("expectation_gap"), FRACTION_PLACES),
            "dcf_verdict": (reverse_dcf.get(ticker) or {}).get("verdict"),
            "dcf_long_term_verdict": (reverse_dcf.get(ticker) or {}).get("long_term_verdict"),
            "next_earnings_date": earnings_date,
            **({"earnings_estimated": True} if earnings_date and earnings_reading["next_earnings_is_estimate"] else {}),
        }
        if row and signals_epoch is None:
            entry["signals_as_of"] = None
        elif row and abs(signals_epoch - page_signals_epoch) > _SAME_SIGNALS_RUN_SECONDS:
            entry["signals_as_of"] = iso_utc(signals_epoch)
        if signals_epoch is not None and time.time() - signals_epoch > NIGHTLY_STALE_AFTER_SECONDS:
            entry["signals_stale"] = True
        limits_set = {key: rounded(target[key], PRICE_PLACES) for key in ("low_limit", "high_limit") if target.get(key) is not None}
        if limits_set:
            entry["position_targets"] = limits_set
        entries.append(_shown_row(entry, compact, targets_view))

    if targets_view:
        no_change, no_ml, no_week52 = [], [], []
    missing = []
    if no_signals:
        missing.append(f"{len(no_signals)} Watchlist ticker(s) have no stock_signals row yet, so their signals are null: " + ", ".join(no_signals))
    if no_price:
        missing.append(f"{len(no_price)} Watchlist ticker(s) have no cached price, so price is null: " + ", ".join(no_price))
    if no_change:
        missing.append(f"{len(no_change)} Watchlist ticker(s) have no day change, so price.day_change and day_change_pct are null: " + ", ".join(no_change))
    short = short_history_tickers(no_week52, WEEK52_MIN_BARS)
    for group, gap in (([t for t in no_week52 if t not in short], str), ([t for t in no_week52 if t in short], ExpectedGap)):
        if group:
            missing.append(gap(
                f"{len(group)} Watchlist ticker(s) have no week52_pct on their newest Quant Scan row, so week52_pct is null "
                f"(it needs {WEEK52_MIN_BARS} daily bars)" + ("; these have fewer stored bars" if gap is ExpectedGap else "") + ": " + ", ".join(group)
            ))
    veto = None if targets_view or not entries else crash_veto_reason(veto_inputs)
    if veto:
        missing.append(ExpectedGap(f"regime_weighted_score is null on every row: the Crash Veto is on because {veto} (Settings)"))
    elif not targets_view and entries and veto_inputs["price_hmm_label"] is None:
        missing.append(f"regime_weighted_score is null on every row: no Market Regime (HMM) from the last {REGIME_INPUT_MAX_AGE_TRADING_DAYS} trading days is available")
    if no_ml and not freshness.pending("ml_confidence"):
        short = short_history_tickers(no_ml, ML_MIN_BARS)
        for group, gap in (([t for t in no_ml if t not in short], str), ([t for t in no_ml if t in short], ExpectedGap)):
            if group:
                missing.append(gap(
                    f"{len(group)} Watchlist ticker(s) have no ML Confidence score from the last {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days, "
                    f"so ml_confidence is null and regime_weighted_score, which needs it, is null too (Daily ML Inference scores a ticker only once it has {ML_MIN_BARS} daily bars, so a recent listing has none)"
                    + ("; these have fewer stored bars" if gap is ExpectedGap else "") + ": " + ", ".join(group)
                ))
    known = [e for e in epochs if e is not None]
    page_parts = {} if targets_view else {
        "bullish_confluence_count": bullish_confluences, "buy_recommended_count": buy_recommended,
        **without_nulls({
            "signals_as_of": iso_utc(page_signals_epoch) if page_signals_epoch else None,
            "regime": next((score["regime"] for t in page if (score := regime_scores.get(t))), None),
        }),
    }
    next_offset = offset + len(entries) if offset + len(entries) < total else None
    return envelope(
        {
            "count": len(entries), "total_matches": total, "truncated": next_offset is not None, "next_offset": next_offset,
            **page_parts,
            "tickers": entries,
        },
        as_of=max((e for e in shown if e is not None), default=None), freshness_as_of=min(known) if known else None, units=_shown_units(_INLINE_UNITS, targets_view), missing=missing,
        stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, behind=True if stale_rows else None, behind_reason=_stale_reason(stale_rows),
        features=("reverse_dcf", "ml_confidence"),
    )
