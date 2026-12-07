import time
from typing import Annotated, Any, Optional

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from accounts.accounts_engine import get_combined_holdings, native_currencies, position_target_accounts
from constants import MCP_TICKER_MAX_CHARS, ML_FEATURE_MAX_AGE_TRADING_DAYS, QUANT_SCAN_MIN_BARS, QUOTE_CLOSE_GRACE_SECONDS
from data_engine import DataEngine
from db.database import get_watchlist_tickers
from db.account_store import get_holding_price_limits_for_ticker
from db.helpers import get_next_earnings_dates, get_sentiment_checked_at, get_tracked_since, parse_utc_epoch, sentiment_fresh_since, sentiment_max_age_days
from helpers.fundamentals_helpers import REVERSE_DCF_VERDICTS
from helpers.price_history_helpers import short_history_tickers
from markets.market_pulse_write import upsert_live_price
from markets.market_session_helpers import extended_quote_from_snapshot, regular_change_from_snapshot
from pages.page_data_stock import QUANT_ONLY_SIGNAL, UNKNOWN_SIGNAL, load_stock_row
from scheduling.scheduler_engine import next_run_epoch
from scheduling.scheduler_manifest import job_label
from universe.reverse_dcf_engine import get_reverse_dcf_values
from utils import cached_fundamentals_extra, is_iso_date, is_missing_sector, upcoming_iso_date
from data_sources import router
from data_sources.types import Dataset

from .. import freshness, research
from ..envelope import ML_CONFIDENCE_UNITS, NIGHTLY_STALE_AFTER_SECONDS, ExpectedGap, date_epoch, dated_part, envelope, iso_utc, split_units
from ..prices import extended_part, cached_price
from ..scope import valid_ticker
from ..server import READ_ONLY, server

TickerArg = Annotated[str, Field(max_length=MCP_TICKER_MAX_CHARS)]

_MISSING_ML_CONFIDENCE = (
    f"No ML Confidence score from the last {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days "
    "(Daily ML Inference has not scored this ticker since): ml.confidence and ml.confidence_as_of are null; "
    f"Daily ML Inference scores only tickers the Quant Scan has scored, which needs {QUANT_SCAN_MIN_BARS} daily bars, so a recent listing has none"
)
_MISSING_ML_BAND = (
    f"No ML price band from the last {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days: ml.price_q10 and ml.price_q90 are null; "
    "Daily ML Inference has not written a band for this ticker in that window"
)
_WEEKLY_STALE_AFTER_SECONDS = 9 * 86400
_SENTIMENT_DAILY_JOB = "sentiment_scan_job"  # DataEngine.get_all_tickers(): held, watched and account-traded
_SENTIMENT_WEEKLY_JOB = "universe_routine_job"
_FORENSIC_OUT_OF_SCOPE = (
    "Forensic scores are computed only for held, watched and account-traded tickers, and this one is none of these: "
    "forensic_scores values are null by design, not a fault"
)

_UNITS = {
    "price.value": "latest regular-session price in price.currency, in the instrument's own quote unit; GBp means pence, not pounds. Never an extended-hours tick",
    "price.source": "shared_cache: the Market Pulse cache; nightly_price: the nightly stock_signals price, used when the cache was last refreshed before the ticker's own exchange's last close or is stuck behind the nightly price (or the cache has no price); yahoo_live: one live Yahoo quote, used only when no cached price exists; it is saved to the Market Pulse cache for the next caller",
    "price.day_change/day_change_pct": "change since the previous regular close: per share in price.currency, and percent. For nightly_price it is the move between the last two stored daily closes, and null when the stored history does not end at that price",
    "price.stale": f"shared_cache and nightly_price: judged on the ticker's own exchange session, not the envelope's markets. While that exchange is open, true when the quote is older than the dashboard's refresh floor (5 minutes or twice the refresh interval); while it is closed, true when the quote was taken more than {QUOTE_CLOSE_GRACE_SECONDS // 60} minutes before that exchange's last close, so a Watchlist quote nothing has refreshed since an earlier session is stale. A mutual fund (one NAV a day) and a Markets-registry instrument are never stale for being past the last close. yahoo_live is never stale",
    "price.market_state": "Yahoo's own session state (REGULAR, PRE, POST, CLOSED ...); only present for yahoo_live",
    "extended_hours": "pre- or post-market price in price.currency and its change in percent versus the regular close; a separate object, never mixed into price; null outside extended hours (pre-market and post-market windows) and always null for LSE tickers. as_of is the UTC time of the tick itself (Yahoo's preMarketTime / postMarketTime), not of the dashboard's last fetch, and null when Yahoo sent none; a thinly traded name's last print can be old, and there is no stale flag: compare as_of with the envelope's clock",
    "trend": "trend_50d/trend_200d: the direction of the SMA itself, UP when the 50- or 200-day SMA is above where it stood 21 trading days earlier, else DOWN; it says nothing about the price, so compare price with sma_50/sma_200 to see whether the price is above or below the SMA; null when the SMA or price is missing or fewer than 21 days of the SMA exist. SMAs and 52-week range in price.currency; atr_stop_loss is a price",
    "technicals": "rsi_14 0-100; macd, macd_signal, macd_hist in price units; atr_pct, hist_vol_20, mom_* and rel_strength_* are fractions (0.05 = 5%); volume in shares; close_price is the quant scan's daily close",
    "valuation": "trailing_pe, forward_pe, peter_lynch_peg, price_to_book, price_to_sales, beta are ratios (peter_lynch_peg is the dashboard's own PEG: P/E divided by earnings growth plus dividend yield, null when the latest quarter's earnings growth is above 100%; 1.0 or below is Lynch's fair-value line); dividend_yield, short_interest and institutional_ownership are fractions (0.03 = 3%); target_price is the analyst mean target in price.currency; ex_dividend_date is YYYY-MM-DD",
    "fundamentals": "roe, profit_margin and revenue_growth are fractions (0.15 = 15%); debt_to_equity is on Yahoo's own scale where 30 means 30% (not 0.30); current_ratio is a ratio; free_cash_flow and operating_cash_flow are amounts in the company's financial currency (extra.financial_currency)",
    "fundamentals.extra": "from the cached Yahoo company dump: market_cap in the major unit of the quote currency (GBP for a GBp quote); eps, free_cash_flow, total_debt, total_cash and net_cash in financial_currency; roa, earnings_growth, insider_ownership and payout_ratio are fractions; quick_ratio a ratio; average_volume in shares; null when the dump is not cached",
    "reverse_dcf": "an equity-based reverse DCF: the free-cash-flow growth rate the current market cap implies over 10 years, discounted at the CAPM cost of equity (assumptions.discount_rate), not an enterprise-value/WACC model. implied_fcf_cagr, historical_cagr, implied_revenue_cagr, discount_rate, terminal_growth and risk_free are fractions (0.07 = 7%) and beta a ratio; expectation_gap is implied minus historical growth in fraction points (anchor_type says whether the history is fcf_cagr or revenue_cagr). verdict is one of " + ", ".join(REVERSE_DCF_VERDICTS) + ", null when status is not ok. status: ok, negative_fcf, not_applicable, insufficient_data, fx_unavailable or out_of_range, with na_reason saying why when it is not ok. fcf_base (ttm, or normalised_3y: the median of the last three annual free-cash-flow margins times the latest annual revenue from the same statements, per fcf_base_type), market_cap and enterprise_value are in assumptions.currency, the financial reporting currency's major unit",
    "forensic_scores": "piotroski_f_score 0-9 (higher is stronger); altman_z_score is the non-manufacturer Z' (above 2.6 safe, 1.1 to 2.6 grey, below 1.1 distress); beneish_m_score above -1.78 signals possible manipulation; each is null when too few inputs could be computed; as_of is the time of the last forensic run. Computed only for held, watched and account-traded tickers, so a stock seen only in the universe scan never gets them",
    "ml": (
        f"confidence is {ML_CONFIDENCE_UNITS}; confidence_as_of is the UTC time it was scored. price_q10/price_q90 are the ML Quantile "
        f"Price Band in price.currency, scored separately at price_band_as_of; each value is null once it was scored more than "
        f"{ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days ago. as_of is the older of the two times"
    ),
    "tail_risk": "var_95 and cvar_95 are one-day 95% historical Value at Risk and Conditional VaR (expected loss beyond VaR) as positive fractions of the price (0.03 = a 3% one-day loss); as_of is the date of the quant scan row they were computed on. Held and watched tickers get them daily, other universe tickers weekly",
    "sentiment": "score is the FinBERT news sentiment averaged over recent headlines, from -1 (negative) to +1 (positive); 0 is neutral. as_of is when it was scored; null when no fresh headlines were scored in the sentiment window",
    "research": "the newest on-demand research_tickers run for this ticker: status queued, running, done, failed or interrupted (the app restarted while it ran); researched_at is when it finished; steps counts the refresh steps by result. Null when this ticker was never researched on demand",
    "position": "held: in any Trading or Ghostfolio account; total_shares across them",
    "position_targets": "one row per Trading account holding the ticker, plus the Watchlist when it is watched; low_limit (buy) and high_limit (sell) are prices in price.currency, null when unset; shares is null for the Watchlist",
    "next_earnings": "date is YYYY-MM-DD from the nightly Quant Scan / weekly Universe Fundamentals sync; null when unknown or when Yahoo has not published a date after the last report (a past date is never returned)",
    "<part>.as_of": "the data date or UTC time of the oldest source behind that part; stale is true when it is older than 5 days (a missed nightly run); reverse_dcf is judged against the Quantamental Analysis Engine's schedule instead",
}


def _resolve(ticker: str) -> tuple:
    stripped = valid_ticker(ticker)
    holdings = get_combined_holdings()
    watchlist = set(get_watchlist_tickers())
    for candidate in dict.fromkeys((stripped, stripped.upper())):
        row, _ = load_stock_row(candidate)
        asset = holdings.get(candidate)
        watched = candidate in watchlist
        if row["overall_signal"] != UNKNOWN_SIGNAL or asset or watched or research.ticker_research(candidate):
            return candidate, row, asset, watched
    raise ToolError(
        "Unknown ticker. get_ticker_snapshot serves tickers the dashboard already tracks: "
        "a Portfolio or Watchlist holding, or a stock in its universe scan. "
        "Use find_ticker to check the ticker, then research_tickers to fetch its data."
    )


def _risk_parts(row: dict, followed: bool, missing: list) -> tuple:
    """Tail risk and sentiment are scanned daily for held and watched tickers, weekly for the rest of the universe."""
    stale_after = NIGHTLY_STALE_AFTER_SECONDS if followed else _WEEKLY_STALE_AFTER_SECONDS
    tail_risk = sentiment = None
    if row["tail_risk_date"] is None:
        missing.append("No tail risk (VaR) has been computed for this ticker yet: tail_risk is null")
    else:
        tail_risk = dated_part(date_epoch(row["tail_risk_date"]), {"var_95": row["var_95"], "cvar_95": row["cvar_95"]}, stale_after=stale_after)
    scored_at = row["sentiment_scored_at"]
    if row["sentiment_score"] is None or scored_at is None or scored_at < sentiment_fresh_since():
        job_id = _SENTIMENT_DAILY_JOB if row["ticker"] in DataEngine().get_all_tickers() else _SENTIMENT_WEEKLY_JOB
        if freshness.stamp_on_schedule(get_sentiment_checked_at(row["ticker"]), job_id):
            missing.append(ExpectedGap(
                f"No news sentiment in the last {sentiment_max_age_days()} days because the latest sentiment check found no headline about this ticker in either news feed, "
                f"and no {job_label(job_id)} run has been missed since: sentiment is null"
            ))
        else:
            missing.append(
                f"No news sentiment scored in the last {sentiment_max_age_days()} days, and no sentiment check of this ticker has completed since the last due "
                f"{job_label(job_id)} run (a failed headline fetch or a missed run): sentiment is null"
            )
    else:
        sentiment = dated_part(parse_utc_epoch(scored_at), {"score": row["sentiment_score"]}, stale_after=stale_after)
    return tail_risk, sentiment


def _oldest(*epochs) -> Optional[float]:
    known = [e for e in epochs if e]
    return min(known) if known else None


def _snapshot_extended(snapshot: dict) -> Optional[dict]:
    tick = extended_quote_from_snapshot(snapshot)
    return None if tick is None else extended_part(tick["session"], tick["price"], tick["change"], tick["change_pct"], tick["time"])


def _price(ticker: str, currency: Optional[str], missing: list) -> tuple:
    """(price part, extended-hours part, epoch of the quote): shared cache first, one live Yahoo quote only when no cached price exists."""
    cached = cached_price(ticker, currency)
    if cached:
        if cached[0]["day_change"] is None:
            missing.append("No day change is available for the cached price: price.day_change is null")
        return cached

    fetched = router.get(Dataset.QUOTE_SNAPSHOT, ticker, purpose="store")
    if fetched is None:
        missing.append("No cached price and no live Yahoo quote is available: price is null")
        return None, None, None
    snapshot = fetched.value
    upsert_live_price(ticker, ticker, snapshot["regular_price"], snapshot["regular_previous_close"], source=fetched.source,
                      quote_time=snapshot.get("regular_market_time"))
    now = time.time()
    day_change, day_change_pct = regular_change_from_snapshot(snapshot, ticker) or (None, None)
    return {
        "value": snapshot["regular_price"], "currency": currency, "source": f"{fetched.source}_live",
        "as_of": iso_utc(now), "stale": False,
        "day_change": day_change, "day_change_pct": day_change_pct,
        "previous_close": snapshot["regular_previous_close"], "market_state": snapshot["market_state"],
    }, _snapshot_extended(snapshot), now


def _position_targets(ticker: str, asset: Optional[dict], watched: bool) -> list:
    limits = get_holding_price_limits_for_ticker(ticker)

    def limits_of(account_id: int) -> dict:
        found = limits.get(account_id) or {}
        return {"low_limit": found.get("low_limit"), "high_limit": found.get("high_limit")}

    return [
        {
            "account_type": row["account_type"], "scope_id": row["scope_id"], "account_name": row["name"],
            "shares": row["shares"], **limits_of(row["account_id"]),
        }
        for row in position_target_accounts(asset, watched)
    ]


def _flag(value) -> Optional[bool]:
    return None if value is None else bool(value)


def _trend(row: dict) -> dict:
    price_known = bool(row["current_price"])
    return {
        "trend_50d": row.get("trend_50d") if price_known and row["sma_50"] is not None else None,
        "trend_200d": row.get("trend_200d") if price_known and row["sma_200"] is not None else None,
        "sma_50": row["sma_50"], "sma_200": row["sma_200"],
        "fifty_two_week_low": row["fifty_two_week_low"], "fifty_two_week_high": row["fifty_two_week_high"],
        "atr_stop_loss": row["atr_stop_loss"],
    }


def _technicals(row: dict, covered: bool) -> dict:
    return {
        "rsi_14": row["rsi_14"], "macd": row["macd"], "macd_signal": row["macd_signal"], "macd_hist": row["macd_hist"],
        "atr_pct": row["atr_pct"], "hist_vol_20": row["hist_vol_20"],
        "mom_1m": row["mom_1m"], "mom_3m": row["mom_3m"], "mom_6m": row["mom_6m"], "mom_12m_skip1m": row["mom_12m_skip1m"],
        "rel_strength_5d": row["rel_strength_5d"], "rel_strength_20d": row["rel_strength_20d"],
        "volume": row["volume"], "volume_surge": _flag(row["volume_surge"]), "bullish_cross": _flag(row["bullish_cross"]),
        "close_price": row["quant_close_price"] if covered else row["current_price"] or None,
    }


def _valuation(row: dict) -> dict:
    return {key: row[key] for key in (
        "trailing_pe", "forward_pe", "peter_lynch_peg", "price_to_book", "price_to_sales", "dividend_yield",
        "ex_dividend_date", "target_price", "analyst_rating", "beta", "short_interest", "institutional_ownership",
    )}


def _fundamentals(row: dict) -> dict:
    extra = cached_fundamentals_extra(row["ticker"])
    if extra is not None:
        extra.pop("website")
        extra.pop("long_name")
    return {
        "roe": row["roe"], "debt_to_equity": row["debt_to_equity"], "profit_margin": row["profit_margin"],
        "revenue_growth": row["revenue_growth"], "current_ratio": row["current_ratio"],
        "free_cash_flow": row["free_cash_flow"], "operating_cash_flow": row["operating_cash_flow"],
        "extra": extra,
    }


def _reverse_dcf(row: dict) -> dict:
    return {
        key: row[key] for key in (
            "implied_fcf_cagr", "historical_cagr", "anchor_type", "expectation_gap", "verdict", "implied_revenue_cagr",
            "revenue_status", "status", "na_reason",
        )
    } | {
        "assumptions": {
            key: row[key] for key in (
                "discount_rate", "terminal_growth", "risk_free", "risk_free_source", "beta", "fcf_base", "fcf_base_type",
                "market_cap", "enterprise_value", "currency",
            )
        }
    }


_DESCRIPTION_TEXT = "One-stop view of a ticker the dashboard tracks (held, watched, in its universe scan, or researched with research_tickers): regular-session price with extended hours kept apart, trend, technicals, valuation, fundamentals, reverse DCF, forensic scores, ML confidence, tail risk (VaR), news sentiment, Position Targets per account, next earnings, and the progress or result of its on-demand research. Each part has its own as_of and stale flag; a part that is not available is null and listed in missing. When no cached price exists the tool makes one live Yahoo quote request and saves it to the shared quote cache."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_ticker_snapshot", annotations=READ_ONLY, description=_DESCRIPTION)
def get_ticker_snapshot(ticker: TickerArg) -> dict[str, Any]:
    ticker, row, asset, watched = _resolve(ticker)
    missing: list[str] = []
    epochs: list = []
    covered = row["overall_signal"] not in (UNKNOWN_SIGNAL, QUANT_ONLY_SIGNAL)
    in_universe = row["overall_signal"] != UNKNOWN_SIGNAL
    currency = native_currencies([ticker]).get(ticker)
    if currency is None:
        missing.append("The quote currency is not known, so price.currency is null")

    price, extended, price_epoch = _price(ticker, currency, missing)
    epochs.append(price_epoch)
    if extended is not None and extended["as_of"] is None:
        missing.append("Yahoo sent no time for the extended-hours tick: extended_hours.as_of is null")

    signals_epoch = parse_utc_epoch(row["last_updated"]) or None
    quant_epoch = date_epoch(row["quant_date"])
    trend = technicals = ml = valuation = fundamentals = forensic = reverse_dcf = tail_risk = sentiment = None
    if in_universe:
        tail_risk, sentiment = _risk_parts(row, bool(asset) or watched, missing)
        technical_epoch = _oldest(signals_epoch if covered else None, quant_epoch)
        trend = dated_part(technical_epoch, _trend(row))
        technicals = dated_part(technical_epoch, _technicals(row, covered))
        confidence_epoch = parse_utc_epoch(row["ml_scored_at"]) or None
        band_epoch = parse_utc_epoch(row["quantile_scored_at"]) or None
        ml_epoch = _oldest(confidence_epoch, band_epoch)
        ml = dated_part(ml_epoch, {
            "confidence": row["ml_confidence_score"],
            "confidence_as_of": None if confidence_epoch is None else iso_utc(confidence_epoch),
            "price_q10": row["price_q10"], "price_q90": row["price_q90"],
            "price_band_as_of": None if band_epoch is None else iso_utc(band_epoch),
        })
        epochs.extend((technical_epoch, ml_epoch))
        if quant_epoch is None:
            line = f"No quant_signals row: technicals and ML values are null; the Quant Scan scores a ticker only with {QUANT_SCAN_MIN_BARS} daily bars, so a recent listing has none"
            missing.append(ExpectedGap(line + "; this ticker has fewer stored bars") if short_history_tickers([ticker]) else line)
        else:
            if row["ml_confidence_score"] is None and not freshness.pending("ml_confidence"):
                missing.append(_MISSING_ML_CONFIDENCE)
            if row["price_q10"] is None or row["price_q90"] is None:
                missing.append(_MISSING_ML_BAND)
    else:
        missing.append("No stock_signals or quant_signals data yet: trend, technicals, valuation, fundamentals, reverse DCF, forensic scores, ML values and earnings are null")
    if covered:
        tracked_since = get_tracked_since([ticker]).get(ticker)
        valuation = dated_part(signals_epoch, _valuation(row))
        fundamentals = dated_part(signals_epoch, _fundamentals(row))
        forensic_epoch = parse_utc_epoch(row["forensic_last_updated"]) or None
        forensic = {
            "as_of": None if forensic_epoch is None else iso_utc(forensic_epoch), "stale": False,
            "piotroski_f_score": row["piotroski_f_score"], "altman_z_score": row["altman_z_score"],
            "beneish_m_score": row["beneish_m_score"],
        }
        epochs.append(signals_epoch)
        dcf_row = get_reverse_dcf_values([ticker]).get(ticker)
        if dcf_row is None:
            if not freshness.pending("reverse_dcf"):
                line = "No Reverse DCF has been computed for this ticker yet: reverse_dcf is null"
                if freshness.added_after_last_run(tracked_since, "quant_analysis_job"):
                    line = ExpectedGap(line + f"; it was added after the last {job_label('quant_analysis_job')} run, which computes it")
                missing.append(line)
        else:
            dcf_epoch = parse_utc_epoch(dcf_row["computed_at"]) or None
            reverse_dcf = dated_part(dcf_epoch, _reverse_dcf(dcf_row), job_id="quant_analysis_job")
            epochs.append(dcf_epoch)
        if row["quote_type"] == "EQUITY" and forensic_epoch is None:
            if ticker in DataEngine().get_all_tickers():
                next_run = next_run_epoch("forensic_scores_job")
                line = (
                    f"Forensic scores have not been computed for this ticker: the monthly {job_label('forensic_scores_job')} run"
                    + ("" if next_run is None else f" (next {iso_utc(next_run)[:10]})")
                    + " scores tickers whose quarterly statements Yahoo supplies; a ticker is also scored when it is added to the Watchlist or first traded, the next run retries one that scoring missed, and one Yahoo has no balance sheet for never gets them"
                )
                missing.append(ExpectedGap(line) if freshness.added_after_last_run(tracked_since, "forensic_scores_job") else line)
            else:
                missing.append(ExpectedGap(_FORENSIC_OUT_OF_SCOPE))
    elif in_universe:
        missing.append("Universe scan only (no stock_signals row): valuation, fundamentals, reverse DCF, forensic scores and earnings are null")

    stored_earnings = (get_next_earnings_dates([ticker]).get(ticker) or {}).get("next_earnings_date")
    earnings_date = upcoming_iso_date(stored_earnings)
    if is_iso_date(stored_earnings) and earnings_date is None:
        missing.append(f"Yahoo has no current earnings date for this ticker: the last one stored ({stored_earnings}) is in the past")
    next_earnings = {"as_of": None if signals_epoch is None else iso_utc(signals_epoch), "date": earnings_date} if covered else None

    sector = None if is_missing_sector(row["sector"]) else row["sector"]
    known = [e for e in epochs if e is not None]
    return envelope(
        {
            "ticker": ticker,
            "name": row["company_name"] if in_universe and row["company_name"] != ticker else None,
            "coverage": "full" if covered else "universe_scan_only" if in_universe else "none",
            "sector": sector if in_universe else None, "industry": row["industry"] if in_universe else None,
            "country": row["country"] if covered else None, "quote_type": row["quote_type"] if covered else None,
            "price": price, "extended_hours": extended, "trend": trend, "technicals": technicals,
            "valuation": valuation, "fundamentals": fundamentals, "reverse_dcf": reverse_dcf, "forensic_scores": forensic, "ml": ml,
            "tail_risk": tail_risk, "sentiment": sentiment, "research": research.ticker_research(ticker),
            "position": {"held": bool(asset), "in_watchlist": watched, "total_shares": asset["global_shares"] if asset else None},
            "position_targets": _position_targets(ticker, asset, watched),
            "next_earnings": next_earnings,
        },
        as_of=min(known) if known else None, units=_INLINE_UNITS, missing=missing,
        stale_after_seconds=NIGHTLY_STALE_AFTER_SECONDS, features=("reverse_dcf", "ml_confidence"),
    )
