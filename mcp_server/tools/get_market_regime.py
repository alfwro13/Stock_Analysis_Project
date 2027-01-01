from typing import Any

from db.helpers import get_ticker_registry
from markets.market_pulse import get_all_cached_pulse, get_pulse_index_tickers
from markets.market_session_helpers import POST_MARKET_STATES, PRE_MARKET_STATES
from data_sources import bar_fills
from macro.regime_engine import current_hmm_regime, latest_volatility_levels, macro_conditions_snapshot
from macro.vix_percentile import vix_snapshot
from macro.treasury_auction_engine import feed_status as auction_feed_status
from utils import NON_YAHOO_REGISTRY_TICKERS

from ..envelope import PERCENT_PLACES, PRICE_PLACES, PROBABILITY_PLACES, SCORE_PLACES, SEASONAL_FIGURES_UNITS, ExpectedGap, date_epoch, dated_part, envelope, iso_utc, rounded, split_units
from ..freshness import pending
from ..seasonal import FEATURE as SEASONAL_FEATURE, seasonal_part
from ..server import READ_ONLY, server

_REGIME_UNITS = {
    "market_regime.label": "Market Regime (HMM on the S&P 500, SPY): Bull, Chop or High Volatility",
    "market_regime.probability": "fraction 0-1: model confidence in the label",
    "market_regime.last_change": "the latest label change in the stored daily HMM history; null when it never changed",
    "market_regime.market_volatility": "Normal, Raised or Extreme: size, not direction, of recent daily moves of the S&P 500 (us) and FTSE 100 (uk); not the HMM label",
    "market_regime.market_volatility_as_of": "YYYY-MM-DD data date of each market's level; can be a session older than the HMM label",
    "vix.percentile": "fraction 0-1: share of trading days since history_from with a lower VIX close (0.95 or more is very high; the VIX shows how large the expected S&P 500 swings are, not their direction)",
    "vix.percentile_1y": "the same against the past year only: context for what is usual lately",
    "macro_threat.*.threat_level": "GREEN, YELLOW or RED from yield_velocity_bps and the yield level; US uses the 10Y (^TNX), UK the gilt",
    "macro_threat.*.yield_velocity_bps": "basis points: change since the newest close at least 4 calendar days earlier (UK gilt: a stored close 4-10 days earlier), not a one-day move",
    "macro_threat.*.yield_pct": "percent: the sovereign yield (us 10Y, us 30Y, uk gilt)",
    "macro_threat.us.dollar_index": "index points (DXY); context only, not in the threat level",
    "macro_threat.uk.gbp_usd": "US dollars per pound; context only, not in the threat level",
    "treasury_auctions.healthy": "false when any recent auction fired a weak-demand alert; the part is null when no auction is stored for the last 30 days: a feed gap, not a healthy reading (auctions run weekly)",
    "treasury_auctions.recent": "up to the 6 latest auctions of the last 30 days; bid_to_cover a ratio, tail_bp basis points",
    "fear_greed.value": "0-100 CNN-style Fear & Greed: Extreme Fear below 25, Fear below 45, Neutral below 56, Greed below 76, else Extreme Greed",
    "market_pulse.tiles": "Market Pulse tiles in registry order, each in its own instrument units (index points, rate, price, yield in percent); change_pct is percent since the previous regular close",
    "market_pulse.tiles.as_of": "UTC time the source stamped on the price (Yahoo regular-market time or last intraday bar), not the fetch time: the last session's time on a weekend or before the open; null when the source sent none (FT gilt yield) or for the nightly fallback",
    "market_pulse.tiles.change_bp": "yield (Rate) tiles only: change since the previous close in basis points (1 bp = 0.01 percentage point); change_pct is relative to the yield (0.30 on a 5.0% yield is 1.5 bp)",
    "market_pulse.tiles.extended": "pre- or post-market move, apart from price and change_pct; omitted outside extended hours and for indexes and yields. as_of is the tick's own UTC time (Yahoo preMarketTime / postMarketTime), null when Yahoo sent none",
    "seasonal_windows": f"calendar windows open today; {SEASONAL_FIGURES_UNITS}",
    "<part>.as_of": "dated parts: the data date (YYYY-MM-DD); Market Pulse: the oldest tile's as_of; treasury_auctions: the latest auction",
}
_MISSING_REGIME = "Market Regime (HMM) has not been computed yet"
_MISSING_VIX = "VIX Percentile has not been computed yet"
_MISSING_MACRO = "Macro threat levels have not been computed yet"
_NO_AUCTIONS_STORED = "Treasury auction health is unknown: no Treasury auction result is stored"
_MISSING_AUCTIONS = (
    "Treasury auction health is unknown: no auction result is stored for the last 30 days (the newest is from {newest}); "
    "Treasury auctions every week, so the auction feed is behind"
)
_AUCTIONS_BEHIND = (
    "Older than expected: the newest stored Treasury auction is from {newest}, more than {days} days ago, "
    "while Treasury auctions every week; the auction feed is behind."
)
_MISSING_FEAR_GREED = "Fear & Greed is unavailable: no CNN Fear & Greed value has been fetched and stored yet"
_NO_TILES = "No Market Pulse tile has a cached quote yet"


def _regime_part(missing, epochs):
    hmm = current_hmm_regime()
    current = hmm["current"]
    if current is None:
        missing.append(_MISSING_REGIME)
        return None
    volatility = latest_volatility_levels()
    for market, label in (("us", "US"), ("uk", "UK")):
        if volatility[market] is None:
            missing.append(f"{label} Market Volatility has not been computed yet")
    epoch = date_epoch(current["as_of"])
    epochs.append(epoch)
    return dated_part(epoch, {
        "label": current["label"], "probability": current["probability"],
        "market_volatility": {market: part and part["label"] for market, part in volatility.items()},
        "market_volatility_as_of": {market: part and part["as_of"] for market, part in volatility.items()},
        "last_change": hmm["last_change"],
        **({"price_note": "the newest SPY close was filled from Finviz during a Yahoo outage, checked against LSE Data; the US figures are calculated again from Yahoo's prices after the outage"} if bar_fills.benchmark_source(current["as_of"]) else {}),
    }, as_of=current["as_of"])


def _vix_part(missing, epochs):
    current = vix_snapshot()
    if current is None:
        if not pending("vix_percentile"):
            missing.append(_MISSING_VIX)
        return None
    epoch = date_epoch(current["date"])
    epochs.append(epoch)
    return dated_part(epoch, {
        "close": rounded(current["close"], PRICE_PLACES), "percentile": rounded(current["percentile"], PROBABILITY_PLACES),
        "percentile_1y": rounded(current["percentile_1y"], PROBABILITY_PLACES), "history_from": current["history_from"],
    }, as_of=current["date"], job_id="quant_analysis_job")


def _macro_parts(macro, missing, epochs):
    if macro["as_of"] is None:
        missing.append(_MISSING_MACRO)
        threat = None
    else:
        epoch = date_epoch(macro["as_of"])
        epochs.append(epoch)
        for value, label in (
            (macro["tyx_close"], "US 30Y yield"), (macro["dxy_close"], "US Dollar Index (DXY)"),
            (macro["uk_threat_level"], "UK gilt yield and threat level"), (macro["gbpusd_close"], "GBP/USD"),
        ):
            if value is None:
                missing.append(f"{label} is not available for {macro['as_of']}")
        threat = dated_part(epoch, {
            "us": {"threat_level": macro["us_threat_level"], "yield_velocity_bps": macro["us_yield_velocity"],
                   "yield_pct": {"10y": macro["tnx_close"], "30y": macro["tyx_close"]}, "dollar_index": macro["dxy_close"]},
            "uk": {"threat_level": macro["uk_threat_level"], "yield_velocity_bps": macro["uk_yield_velocity"],
                   "yield_pct": macro["uk_gilt_close"], "gbp_usd": macro["gbpusd_close"]},
        }, as_of=macro["as_of"], job_id="quant_analysis_job")

    auctions = macro["treasury_auction"]
    feed = auction_feed_status()
    if auctions["healthy"] is None:
        missing.append(_MISSING_AUCTIONS.format(newest=feed["newest"]) if feed["newest"] else _NO_AUCTIONS_STORED)
        treasury = None
    else:
        behind = _AUCTIONS_BEHIND.format(newest=feed["newest"], days=feed["stale_after_days"]) if feed["stale"] else None
        treasury = dated_part(
            None, {"healthy": auctions["healthy"], "recent": auctions["recent"]}, as_of=auctions["recent"][0]["auction_date"], ages=False,
            behind_reason=behind,
        )

    fear_greed = macro["fear_greed"]
    if fear_greed["value"] is None:
        missing.append(_MISSING_FEAR_GREED)
        sentiment = None
    else:
        epoch = date_epoch(fear_greed["as_of"])
        epochs.append(epoch)
        sentiment = dated_part(epoch, {"value": rounded(fear_greed["value"], SCORE_PLACES), "label": fear_greed["label"]}, as_of=fear_greed["as_of"], job_id="market_sentiment_job", opened_on="NYSE")
    return threat, treasury, sentiment


def _pulse_part(missing, epochs):
    cached = get_all_cached_pulse()
    asset_types = {row["ticker"]: row["asset_type"] for row in get_ticker_registry()}
    tiles = []
    tile_epochs = []
    for ticker, name in get_pulse_index_tickers().items():
        row = cached.get(ticker)
        if row is None or row["price"] is None:
            missing.append(f"Market Pulse {ticker}: no cached quote")
            continue
        if row["quote_time"] is not None:
            tile_epochs.append(row["quote_time"])
        elif ticker in NON_YAHOO_REGISTRY_TICKERS and not row["used_fallback"]:
            missing.append(ExpectedGap(f"Market Pulse {ticker}: this yield has no quote time, so as_of is null"))
        else:
            missing.append(f"Market Pulse {ticker}: quote time is not known")
        tile = {
            "ticker": ticker, "name": name, "price": rounded(row["price"], PRICE_PLACES), "change_pct": rounded(row["change_pct"], PERCENT_PLACES),
            "as_of": None if row["quote_time"] is None else iso_utc(row["quote_time"]),
            "stale": row["is_stale"],
        }
        if row["extended_price"] is not None:
            tile["extended"] = {
                "session": row["extended_session"], "price": rounded(row["extended_price"], PRICE_PLACES),
                "change_pct": rounded(row["extended_change_pct"], PERCENT_PLACES),
                "as_of": None if row["extended_quote_time"] is None else iso_utc(row["extended_quote_time"]),
            }
        if row["extended_price"] is not None and row["extended_quote_time"] is None:
            missing.append(f"Market Pulse {ticker}: Yahoo sent no time for the extended-hours tick, so extended.as_of is null")
        if row["extended_price"] is None and asset_types.get(ticker) in ("Index", "Rate"):
            session = "pre" if row["market_state"] in PRE_MARKET_STATES else "post" if row["market_state"] in POST_MARKET_STATES else None
            if session:
                missing.append(ExpectedGap(
                    f"Market Pulse {ticker}: Yahoo quotes an index or a yield without a {session}-market price, so extended is omitted while its market is in {session}-market"
                ))
        if asset_types.get(ticker) == "Rate":
            if row["change_pts"] is None:
                missing.append(f"Market Pulse {ticker}: change since the previous close is not available")
            tile["change_bp"] = None if row["change_pts"] is None else round(row["change_pts"] * 100, 1)
        tiles.append(tile)
    if not tiles:
        missing.append(_NO_TILES)
        return None
    oldest = min(tile_epochs) if tile_epochs else None
    epochs.append(oldest)
    return {"as_of": None if oldest is None else iso_utc(oldest), "stale": any(t["stale"] for t in tiles), "tiles": tiles}


_DESCRIPTION_TEXT = "Market-wide context: Market Regime (HMM) with US/UK Market Volatility, the VIX with its percentile, US/UK sovereign-yield threat levels, Treasury auction health, Fear & Greed, open seasonal windows and the Market Pulse tiles. Each part has its own as_of and stale flag; a part that is not available is null and listed in missing."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _REGIME_UNITS)


@server.tool(name="get_market_regime", annotations=READ_ONLY, description=_DESCRIPTION)
def get_market_regime() -> dict[str, Any]:
    missing: list[str] = []
    epochs: list = []
    regime = _regime_part(missing, epochs)
    vix = _vix_part(missing, epochs)
    threat, treasury, sentiment = _macro_parts(macro_conditions_snapshot(), missing, epochs)
    pulse = _pulse_part(missing, epochs)
    seasonal = seasonal_part(missing, until_days=0, active_only=True)
    known = [e for e in epochs if e is not None]
    # Market Pulse tiles carry their own intraday stale flags; the answer is behind only when a nightly part is
    nightly = {"Market Regime": regime, "VIX Percentile": vix, "Macro threat": threat, "Fear & Greed": sentiment}
    behind_parts = [name for name, part in nightly.items() if isinstance(part, dict) and part.get("stale")]
    return envelope(
        {
            "market_regime": regime, "vix": vix, "macro_threat": threat,
            "treasury_auctions": treasury, "fear_greed": sentiment, "market_pulse": pulse,
            "seasonal_windows": seasonal,
        },
        as_of=max(known) if known else None, units=_INLINE_UNITS, missing=missing, features=(SEASONAL_FEATURE, "vix_percentile"),
        behind=bool(behind_parts),
        behind_reason=f"Behind: {', '.join(behind_parts)} (each part's own freshness.reason says which run is late)" if behind_parts else None,
    )
