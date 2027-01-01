# GUI name: "LSE Data (London Strategic Edge)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""LSE Data REST adapter; the vendor's Python client (https://github.com/londonstrategicedge/lse-data) is never imported, since its own requests and retries would bypass ProviderGate, but its source is the reference for behaviour the vendor docs leave out (null markers, the websocket protocol)."""
import csv
import io
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import requests

from config import load_config
from constants import DATA_SOURCE_API_KEY_ENV, DATA_SOURCE_FX_MAX_AGE_SECONDS, DATA_SOURCE_PACING_HEADROOM, DATA_SOURCE_SLOT_TIMEOUT_SECONDS
from data_sources import bar_fills, health
from data_sources.gate import BreakerOpenError, GateBusyError, ProviderGate
from data_sources.splice import iso_days
from data_sources.symbol_checks import names_agree, prices_agree
from data_sources.types import Dataset, Fetched, Market
from db import data_sources as store
from helpers.outbound_fetch_helpers import FetchRefused, fetch_body
from time_engine import exchange_had_session, last_fx_trading_instant, parse_stored_utc
from tools.network_engine import single_route
from utils import utc_today_iso

logger = logging.getLogger(__name__)

SOURCE = "lsedata"
LABEL = "LSE Data (London Strategic Edge)"
HOST = "download.londonstrategicedge.com"
BASE_URL = f"https://{HOST}/v3/"
KEY_HEADER = "X-API-Key"
DEFAULT_HISTORY_DAYS = 730
MAX_COOLDOWN_SECONDS = 86400
MAX_BODY_BYTES = 16 * 1024 * 1024
UK_MARKET = "uk_stocks"
US_MARKET = "us_stocks"
EXCHANGE = "LSE"
# A UK close is sometimes a stray print at the day's extreme, far from the auction close (about 16% on several large caps in one session).
STRAY_CLOSE_MOVE = 0.05
STRAY_CLOSE_EXTREME = 0.0025
VERIFY_LOOKBACK_DAYS = 21
# The vendor's documented refusals that mean "this key may not be used" rather than "this request failed".
AUTH_CODES = frozenset({"key-missing", "key-unknown", "key-withheld", "plan-ended"})
# Vendor `stock_details.price_unit` as the app's currency codes (pence are GBp, as Yahoo quotes them).
PRICE_UNIT_CURRENCY = {"GBX": "GBp"}
FOREX_MARKET = "forex"
# The vendor's currency pairs (/v3/pairs, market forex). It has no onshore yuan: USD_CNH is the offshore rate and never stands in for CNY.
FOREX_PAIRS = frozenset(
    "AUD_CHF AUD_HKD AUD_JPY AUD_NZD AUD_USD CAD_HKD CAD_JPY CHF_HKD CHF_JPY CHF_ZAR EUR_AUD EUR_CAD EUR_CHF EUR_CZK EUR_DKK EUR_GBP EUR_HKD EUR_HUF "
    "EUR_JPY EUR_NOK EUR_NZD EUR_PLN EUR_SEK EUR_SGD EUR_TRY EUR_USD EUR_ZAR GBP_AUD GBP_CAD GBP_CHF GBP_HKD GBP_JPY GBP_NZD GBP_PLN GBP_SGD GBP_USD "
    "GBP_ZAR HKD_JPY NZD_CAD NZD_CHF NZD_HKD NZD_JPY NZD_USD SGD_CHF SGD_JPY USD_CAD USD_CHF USD_CNH USD_CZK USD_DKK USD_HKD USD_HUF USD_JPY USD_MXN "
    "USD_NOK USD_PLN USD_SEK USD_SGD USD_TRY USD_ZAR".split()
)
_YAHOO_FX_PAIR = re.compile(r"([A-Z]{3})([A-Z]{3})=X")

GATE = ProviderGate(SOURCE, cooldown_seconds=60.0, persist_cooldown=True)
# Set when the vendor refuses the key; a key can only change through the save route (which clears it) or an .env edit and restart.
_auth_refused = False


class LseDataError(Exception):
    """A failed LSE Data request; the text carries only the HTTP status and the vendor's refusal code, never a URL, header or body."""

    def __init__(self, status: Optional[int], code: str):
        super().__init__("LSE Data request failed (HTTP %s, %s)" % (status if status is not None else "none", code))
        self.status = status
        self.code = code


def limits() -> dict:
    return load_config()["DATA_SOURCES"][SOURCE]


def api_key() -> str:
    """Read at call time, so a key saved in Settings applies without a restart."""
    return os.environ.get(DATA_SOURCE_API_KEY_ENV[SOURCE], "").strip()


def clear_auth_refusal() -> None:
    global _auth_refused
    _auth_refused = False
    store.set_auth_failed(SOURCE, None)
    health.recovered(SOURCE, (health.KEY_REFUSED,), notice=False)


def refuse_key(reason: str) -> None:
    """The vendor refused the key, on a request or on the live price stream: nothing is asked with it again."""
    global _auth_refused
    _auth_refused = True
    store.set_auth_failed(SOURCE, store.utc_stamp(datetime.now(timezone.utc)))
    logger.warning("LSE Data refused the API key (%s); calls stop until a key is saved in Settings or the app restarts", reason)
    health.report(SOURCE, health.KEY_REFUSED, f"{LABEL} refused the API key ({reason}); its calls stop until a key is saved in Settings → Data Sources.")


def _refusal_code(error: requests.HTTPError) -> str:
    try:
        code = json.loads(getattr(error, "error_body", b"") or b"{}").get("code")
    except (ValueError, AttributeError):
        return "unreadable"
    return code if isinstance(code, str) and re.fullmatch(r"[a-z0-9-]{1,40}", code) else "unknown"


def _retry_after(headers: dict) -> Optional[float]:
    value = (headers.get("retry-after") or "").strip()
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if 0 < seconds < float("inf") else None


def request(path: str, params: dict, *, dataset: str, download: bool = False) -> tuple[str, dict]:
    """One GET on the gate: paced to calls_per_minute, downloads held to concurrent_downloads and refused once today's rows reach rows_per_day (0 = no limit)."""
    key = api_key()
    if not key:
        raise LseDataError(None, "no-key")
    if _auth_refused:
        raise LseDataError(None, "key-refused-earlier")
    settings = limits()
    GATE.raise_if_cooling()
    if download and settings["rows_per_day"] and store.rows_used(SOURCE, utc_today_iso()) >= settings["rows_per_day"]:
        raise LseDataError(None, "row-budget-spent")
    per_minute = settings["calls_per_minute"]
    GATE.pace(60.0 / (per_minute * DATA_SOURCE_PACING_HEADROOM) if per_minute else 0.0)
    interface, family, source_address = single_route()
    headers: dict = {}
    with GATE.concurrency(settings["concurrent_downloads"] if download else 0, DATA_SOURCE_SLOT_TIMEOUT_SECONDS):
        try:
            body = fetch_body(
                BASE_URL + path + "?" + urlencode(params), {KEY_HEADER: key}, max_bytes=MAX_BODY_BYTES,
                family=family, source_address=source_address, response_headers=headers,
            )
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            code = _refusal_code(e)
            if status == 429:
                wait = min(_retry_after(headers) or GATE.cooldown_seconds, MAX_COOLDOWN_SECONDS)
                GATE.trip(code, cooldown_seconds=wait)
                GATE.record_call(interface, "rate_limited", dataset=dataset)
                health.report(SOURCE, health.COOLDOWN, f"{LABEL} refused requests (HTTP 429, {code}); its calls pause for {wait:.0f} s and then resume.")
            elif code == "data-unavailable":
                GATE.record_call(interface, "ok", dataset=dataset)
            else:
                # Any other 404 is about the one symbol asked for.
                GATE.record_call(interface, "failed", dataset=dataset, counts=status != 404)
            if status == 401 or code in AUTH_CODES:
                refuse_key(f"HTTP {status if status is not None else 'none'}, {code}")
            raise LseDataError(status, code) from None
        except (requests.RequestException, FetchRefused, OSError) as e:
            GATE.record_call(interface, "failed", dataset=dataset)
            raise LseDataError(None, type(e).__name__) from None
    rows = headers.get("x-export-rows", "")
    GATE.record_call(interface, "ok", dataset=dataset, rows=int(rows) if rows.isdigit() else 0)
    return body, headers


def market_symbol_candidates(ticker: str) -> list[str]:
    """Market-export spellings to look up in /v3/pairs: `.L` dropped, share-class `-` as `.`, and for a London EPIC the dot form (`BP.`) as a second try."""
    upper = ticker.upper()
    if upper.endswith(".L"):
        base = upper[:-2].replace("-", ".")
        return [base] if "." in base else [base, base + "."]
    return [upper.replace("-", ".")]


def market_for(ticker: str) -> str:
    return UK_MARKET if ticker.upper().endswith(".L") else US_MARKET


def _csv_rows(body: str) -> list[dict]:
    """CSV export rows with the vendor's null markers (empty cell, `\\N`) as None, as its own client reads them."""
    return [{k: (None if v in ("", "\\N") else v) for k, v in row.items()} for row in csv.DictReader(io.StringIO(body))]


def _bars_frame(rows: list[dict]) -> pd.DataFrame:
    """Vendor candles as yahoo_engine's daily frame: session-date index, Open/High/Low/Close/Volume; UK prices stay in pence (GBp)."""
    frame = pd.DataFrame(
        {column: [float("nan") if r[field] is None else float(r[field]) for r in rows]
         for column, field in (("Open", "open"), ("High", "high"), ("Low", "low"), ("Close", "close"), ("Volume", "volume"))},
        index=pd.DatetimeIndex([r["date"] for r in rows], name="Date"),
    )
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    frame.attrs.update(adjustment="split", session="regular")
    return frame


def reliable_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """UK candles fit to fill a gap: without a day London did not trade (Yahoo would never replace it), without a bar that repeats the one before it (a stale feed) and without a stray close, one at the day's high or low more than STRAY_CLOSE_MOVE away from the last close kept."""
    bars = bars.dropna()
    bars = bars[np.array([exchange_had_session(EXCHANGE, stamp.date()) for stamp in bars.index], dtype=bool)]
    keep, previous, last_close = [], None, None
    for bar in bars[["Open", "High", "Low", "Close"]].itertuples(index=False, name=None):
        _, high, low, close = bar
        at_extreme = close > 0 and min(high / close - 1.0, 1.0 - low / close) <= STRAY_CLOSE_EXTREME
        stray = last_close is not None and at_extreme and abs(close / last_close - 1.0) > STRAY_CLOSE_MOVE
        kept = close > 0 and bar != previous and not stray
        keep.append(kept)
        previous = bar
        if kept:
            last_close = close
    return bars[np.array(keep, dtype=bool)]


def dividend_scale(unit: Optional[str], currency: Optional[str]) -> Optional[float]:
    """Factor from a corporate_actions() amount's unit to the quote currency; None when it cannot be converted."""
    unit = PRICE_UNIT_CURRENCY.get(unit, unit)
    return 1.0 if unit == currency else {("GBP", "GBp"): 100.0, ("GBp", "GBP"): 0.01}.get((unit, currency))


def gap_dividends(found: dict, currency: str, last_yahoo_day: str, last_day: str) -> Optional[list[dict]]:
    """corporate_actions() dividends in splice()'s shape and the quote currency; None when one after `last_yahoo_day` cannot be converted. The vendor flags a combined ordinary and special payment as special with one amount, so the ordinary part Yahoo adjusts prices for is unknown."""
    scale = dividend_scale(found["unit"], currency)
    ordinary: dict[str, float] = {}
    for dividend in found["dividends"]:
        ex_date, amount = dividend.get("ex_date"), _number(str(dividend.get("amount")))
        if not ex_date or ex_date > last_day:
            continue
        if scale is None or amount is None or dividend.get("special"):
            if ex_date > last_yahoo_day:
                return None
            continue
        ordinary[ex_date] = ordinary.get(ex_date, 0.0) + amount * scale
    return [{"ex_date": ex_date, "ordinary": amount, "special": 0.0} for ex_date, amount in ordinary.items()]


def _number(text: Optional[str]) -> Optional[float]:
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


def earnings_rows(rows: list[dict], today: str) -> list[dict]:
    """The vendor keeps a moved report date beside its new one: a past date without an actual never happened and is dropped, and of the upcoming dates only the one it updated last is kept."""
    events = [{
        "date": r.get("date"), "updated": r.get("last_updated") or "",
        "eps_est": _number(r.get("eps_estimated")), "eps_act": _number(r.get("eps_actual")),
        "rev_est": _number(r.get("revenue_estimated")), "rev_act": _number(r.get("revenue_actual")),
    } for r in rows if r.get("date")]
    reported = [e for e in events if e["date"] <= today and e["eps_act"] is not None]
    upcoming = [e for e in events if e["date"] >= today and e["eps_act"] is None]
    if upcoming:
        reported.append(max(upcoming, key=lambda e: (e["updated"], e["date"])))
    return [{k: v for k, v in e.items() if k != "updated"} for e in sorted(reported, key=lambda e: e["date"])]


def actions_frame(found: dict) -> pd.DataFrame:
    """corporate_actions() in the shape of Yahoo's Ticker.actions."""
    rows: dict = {}
    for dividend in found["dividends"]:
        rows.setdefault(dividend["ex_date"], {})["Dividends"] = _number(str(dividend.get("amount")))
    for split in found["splits"]:
        rows.setdefault(split["date"], {})["Stock Splits"] = split["volume_factor"]
    frame = pd.DataFrame.from_dict(rows, orient="index", columns=["Dividends", "Stock Splits"]).fillna(0.0)
    frame.index = pd.DatetimeIndex(frame.index)
    return frame.sort_index()


def _newest_price(answer: dict) -> tuple:
    """(close, epoch) of the newest one-minute candle of a preview answer."""
    newest = max(answer["rows"], key=lambda candle: candle["time"])
    price, traded_at = float(newest["close"]), parse_stored_utc(newest["time"])
    if traded_at is None or not math.isfinite(price) or price <= 0:
        raise ValueError("no usable price")
    return price, traded_at.timestamp()


def _direct_leg(base: str, quote: str) -> Optional[tuple]:
    """(vendor symbol, whether its price must be inverted) for one listed pair."""
    if f"{base}_{quote}" in FOREX_PAIRS:
        return f"{base}_{quote}", False
    if f"{quote}_{base}" in FOREX_PAIRS:
        return f"{quote}_{base}", True
    return None


def fx_legs(pair: str) -> list[tuple]:
    """The vendor symbols that give a Yahoo pair (USDGBP=X): the pair itself, else a cross over USD or EUR; [] when there is no way."""
    match = _YAHOO_FX_PAIR.fullmatch(pair)
    if not match:
        return []
    base, quote = match.groups()
    direct = _direct_leg(base, quote)
    if direct:
        return [direct]
    for via in ("USD", "EUR"):
        legs = [_direct_leg(base, via), _direct_leg(via, quote)]
        if all(legs):
            return legs
    return []


class LseDataAdapter:
    """LSE Data over REST; on the router it serves dividends and splits, currency rates, and daily bars for the UK only, since its US bars carry extended-hours closes and its UK prices are its own derivation."""

    name = SOURCE
    label = LABEL
    capabilities = {Dataset.DAILY_BARS: frozenset({Market.UK}), Dataset.CORPORATE_ACTIONS: frozenset({Market.UK, Market.US}),
                    Dataset.FX_RATE: frozenset({Market.OTHER})}

    def unavailable(self) -> Optional[str]:
        if not limits()["enabled"]:
            return "disabled"
        key = api_key()
        if not key:
            return "no API key"
        if _auth_refused:
            return "API key refused"
        if GATE.cooling:
            return "cooling down"
        return None

    def fetch(self, dataset: Dataset, ticker: str, **params) -> Optional[Fetched]:
        if dataset is Dataset.CORPORATE_ACTIONS:
            found = self.corporate_actions(ticker)
            return None if found is None else Fetched(value=actions_frame(found), source=SOURCE, fetched_at=time.time(), currency=found["unit"])
        if dataset is Dataset.FX_RATE:
            quote = self.fx_rate(ticker)
            return None if quote is None else Fetched(value=quote[0], source=SOURCE, fetched_at=time.time(), as_of=quote[1])
        if dataset is not Dataset.DAILY_BARS:
            raise ValueError(f"LSE Data does not serve {dataset.value} on the router")
        frame = self.daily_bars(ticker, **params)
        if frame is None:
            return None
        as_of = frame.index[-1].timestamp() if len(frame) else None
        return Fetched(value=frame, source=SOURCE, fetched_at=time.time(), as_of=as_of, currency=frame.attrs.get("currency"))

    def daily_bars(self, ticker: str, start: Optional[str] = None, end: Optional[str] = None) -> Optional[pd.DataFrame]:
        """Split-adjusted daily candles for a verified UK symbol, in the verified quote currency (attrs `currency`); None when the symbol is unverified or the call failed, an empty frame when the vendor has no bars in the window."""
        mapped = store.get_symbol(ticker, SOURCE)
        if not mapped or mapped["status"] != "verified":
            return None
        today = datetime.now(timezone.utc).date()
        frame = self._candles(UK_MARKET, mapped["source_symbol"], start or (today - timedelta(days=DEFAULT_HISTORY_DAYS)).isoformat(), end or today.isoformat())
        if frame is not None:
            frame.attrs["currency"] = mapped["currency"]
        return frame

    def us_daily_bars(self, symbol: str, start: str, end: str) -> Optional[pd.DataFrame]:
        """Split-adjusted daily candles of a US symbol; the close is the last after-hours trade, so they only check another source's closes and never fill a bar. None and empty as in daily_bars()."""
        return self._candles(US_MARKET, symbol, start, end)

    def _candles(self, market: str, symbol: str, start: str, end: str) -> Optional[pd.DataFrame]:
        params = {"market": market, "symbol": symbol, "data": "candles", "timeframe": "1d", "from": start, "to": end, "format": "csv", "adjusted": 1}
        try:
            body, _ = request("export", params, dataset=Dataset.DAILY_BARS.value, download=True)
        except LseDataError as e:
            if e.code != "data-unavailable":
                logger.info("LSE Data daily bars for %s: %s", symbol, e)
                return None
            body = ""
        except (BreakerOpenError, GateBusyError):
            return None
        return _bars_frame(_csv_rows(body))

    def fx_rate(self, pair: str) -> Optional[tuple]:
        """(rate, epoch of its oldest price) of a Yahoo pair from the vendor's newest one-minute prices; None when it cannot give the pair, a call failed, or a price is over DATA_SOURCE_FX_MAX_AGE_SECONDS behind the market."""
        legs = fx_legs(pair)
        if not legs:
            return None
        oldest_allowed = last_fx_trading_instant().timestamp() - DATA_SOURCE_FX_MAX_AGE_SECONDS
        rate, as_of = 1.0, float("inf")
        for symbol, inverted in legs:
            try:
                body, _ = request("preview", {"market": FOREX_MARKET, "symbol": symbol}, dataset=Dataset.FX_RATE.value)
                price, epoch = _newest_price(json.loads(body))
            except LseDataError as e:
                logger.info("LSE Data price of %s: %s", symbol, e)
                return None
            except (BreakerOpenError, GateBusyError):
                return None
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                logger.warning("LSE Data price of %s did not parse (%s)", symbol, type(e).__name__)
                return None
            if epoch < oldest_allowed:
                logger.info("LSE Data price of %s is %.0f minutes behind the market; not used", symbol, (oldest_allowed + DATA_SOURCE_FX_MAX_AGE_SECONDS - epoch) / 60)
                return None
            rate *= 1 / price if inverted else price
            as_of = min(as_of, epoch)
        return rate, as_of

    def statements(self, ticker: str, report_type: Optional[str] = None, period: Optional[str] = None) -> Optional[list[dict]]:
        """financial_reports rows for a Yahoo-style ticker (the reference collections use Yahoo spellings), each with its JSON `data` parsed; filtered locally as the vendor client does. data_sources.statements maps them onto Yahoo's line labels."""
        try:
            body, _ = request("reference/export", {"dataset": "financial_reports", "symbol": ticker, "format": "csv"}, dataset=Dataset.STATEMENTS.value, download=True)
        except LseDataError as e:
            if e.code == "data-unavailable":
                return []
            logger.info("LSE Data statements for %s: %s", ticker, e)
            return None
        except (BreakerOpenError, GateBusyError):
            return None
        reports = []
        for row in _csv_rows(body):
            if report_type and row.get("report_type") != report_type:
                continue
            if period and (row.get("period") or "").upper() != period.upper():
                continue
            try:
                data = json.loads(row.get("data") or "{}")
            except ValueError:
                data = None
            reports.append({
                "report_type": row.get("report_type"), "date": row.get("date"), "fiscal_year": row.get("fiscal_year"),
                "period": row.get("period"), "reported_currency": row.get("reported_currency"), "data": data,
            })
        return reports

    def earnings_calendar(self, ticker: str) -> Optional[list[dict]]:
        """A Yahoo-style ticker's earnings events (EPS and revenue estimate vs actual in the company's reporting currency); [] when the vendor has none, None when the call failed."""
        try:
            body, _ = request("reference/export", {"dataset": "earnings_calendar", "symbol": ticker, "format": "csv"}, dataset=Dataset.EARNINGS_DATES.value, download=True)
        except LseDataError as e:
            if e.code == "data-unavailable":
                return []
            logger.info("LSE Data earnings calendar for %s: %s", ticker, e)
            return None
        except (BreakerOpenError, GateBusyError):
            return None
        return earnings_rows(_csv_rows(body), utc_today_iso())

    def corporate_actions(self, ticker: str) -> Optional[dict]:
        """{unit, dividends, splits} as the vendor lists them, amounts in `unit` (GBX is pence; a UK share paying in dollars is converted to pence by the vendor); None when the call failed or a UK ticker's symbol is not verified."""
        market = market_for(ticker)
        symbol = market_symbol_candidates(ticker)[0]
        if market == UK_MARKET:
            mapped = store.get_symbol(ticker, SOURCE)
            if not mapped or mapped["status"] != "verified":
                return None
            symbol = mapped["source_symbol"]
        try:
            body, _ = request("factors", {"market": market, "symbol": symbol}, dataset=Dataset.CORPORATE_ACTIONS.value)
            answer = json.loads(body)
            dividends = answer["dividends"]
            return {"unit": dividends.get("unit"), "dividends": dividends.get("rows") or [], "splits": answer.get("splits") or []}
        except LseDataError as e:
            logger.info("LSE Data dividends and splits for %s: %s", ticker, e)
            return None
        except (BreakerOpenError, GateBusyError):
            return None
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("LSE Data dividends and splits for %s did not parse (%s)", ticker, type(e).__name__)
            return None

    def company_profile(self, ticker: str) -> Optional[dict]:
        """The company_profiles row of a Yahoo-style ticker; {} when it has none, None when the call failed."""
        try:
            body, _ = request("reference/export", {"dataset": "company_profiles", "symbol": ticker, "format": "csv"}, dataset=Dataset.PROFILE.value, download=True)
        except LseDataError as e:
            if e.code == "data-unavailable":
                return {}
            logger.info("LSE Data profile for %s: %s", ticker, e)
            return None
        except (BreakerOpenError, GateBusyError):
            return None
        rows = _csv_rows(body)
        return rows[-1] if rows else {}

    def _reference_rows(self, params: dict, label: str) -> Optional[list[dict]]:
        try:
            body, _ = request("reference/export", {**params, "format": "csv"}, dataset=params["dataset"], download=True)
        except LseDataError as e:
            if e.code == "data-unavailable":
                return []
            logger.info("LSE Data %s: %s", label, e)
            return None
        except (BreakerOpenError, GateBusyError):
            return None
        return _csv_rows(body)

    def economic_calendar(self, country: str, start: str, end: str) -> Optional[list[dict]]:
        """A country's (US, UK, or GB for UK releases up to early February 2026) releases from `start` to `end` (ISO dates): UTC `datetime`, `event`, `period_hint`, `created_at`, and `consensus`, `previous` and `actual` as the vendor prints them ('0.2%', '7.739M'). A release is often listed several times, earlier rows with an outdated or no actual. [] when there are none, None when the call failed."""
        return self._reference_rows({"dataset": "economic_calendar", "country": country, "from": start, "to": end}, f"economic calendar ({country})")

    def bond_yields(self, symbol: str, start: str, end: str) -> Optional[list[tuple]]:
        """(date, close in percent) per day of a government bond yield such as UK10Y; [] when there are none, None when the call failed."""
        rows = self._reference_rows({"dataset": "bond_yields", "symbol": symbol, "from": start, "to": end}, f"yields of {symbol}")
        return None if rows is None else [(r["date"], close) for r in rows if r.get("date") and (close := _number(r.get("close"))) is not None]

    def find_pair(self, ticker: str) -> Optional[dict]:
        """The active /v3/pairs entry for the first matching spelling; {} when none matches, None when a lookup failed."""
        market = market_for(ticker)
        for candidate in market_symbol_candidates(ticker):
            try:
                body, _ = request("pairs", {"market": market, "symbol": candidate, "limit": 1}, dataset="pairs")
            except (LseDataError, BreakerOpenError, GateBusyError) as e:
                logger.info("LSE Data symbol lookup for %s: %s", ticker, e)
                return None
            try:
                pairs = json.loads(body).get("pairs") or []
            except (ValueError, AttributeError):
                return None
            for pair in pairs:
                if str(pair.get("symbol", "")).upper() == candidate and pair.get("active"):
                    return pair
        return {}


ADAPTER = LseDataAdapter()


def configured() -> bool:
    """Switched on with a key saved; a cooldown or an earlier refusal does not count, so it says whether LSE Data is meant to supply a value."""
    return bool(limits()["enabled"] and api_key())


def stream_allowed() -> bool:
    """The live price stream may connect: configured, and the vendor has not refused the key. A pause of the REST calls does not stop it."""
    return configured() and not _auth_refused


def verify_symbol(ticker: str) -> str:
    """Finds a UK ticker's LSE Data symbol and stores it as verified only when the name and recent closes match the local Yahoo data; returns the stored status."""
    from accounts.accounts_engine import native_currencies
    from db.helpers import get_company_names
    from helpers.price_history_helpers import load_daily_close

    checked_at = store.utc_stamp(datetime.now(timezone.utc))
    pair = ADAPTER.find_pair(ticker)
    if pair is None:
        return "failed"
    if not pair:
        store.save_symbol(ticker, SOURCE, None, None, "not_found", checked_at)
        return "not_found"
    symbol = str(pair["symbol"])
    unit = str((pair.get("stock_details") or {}).get("price_unit") or "")
    currency = PRICE_UNIT_CURRENCY.get(unit, unit) or None
    if not names_agree(pair.get("name"), get_company_names([ticker]).get(ticker)):
        store.save_symbol(ticker, SOURCE, symbol, currency, "name_mismatch", checked_at)
        return "name_mismatch"
    if currency is None or currency != native_currencies([ticker]).get(ticker):
        store.save_symbol(ticker, SOURCE, symbol, currency, "currency_mismatch", checked_at)
        return "currency_mismatch"
    local = load_daily_close(ticker, read_only=True)
    if local is not None:
        local = local[~np.isin(iso_days(local), list(bar_fills.open_fills(ticker)))]  # never against LSE Data's own fills
    if local is None or local.empty:
        store.save_symbol(ticker, SOURCE, symbol, currency, "unchecked", checked_at)
        return "unchecked"
    # Anchored on the local history's newest bar, so a host whose Yahoo history is behind still compares the same dates.
    last = pd.Timestamp(local.index[-1]).date()
    params = {
        "market": UK_MARKET, "symbol": symbol, "data": "candles", "timeframe": "1d",
        "from": (last - timedelta(days=VERIFY_LOOKBACK_DAYS)).isoformat(), "to": last.isoformat(), "format": "csv", "adjusted": 1,
    }
    try:
        body, _ = request("export", params, dataset=Dataset.DAILY_BARS.value, download=True)
    except LseDataError as e:
        if e.code != "data-unavailable":
            logger.info("LSE Data verification bars for %s: %s", ticker, e)
            return "failed"
        body = ""
    except (BreakerOpenError, GateBusyError):
        return "failed"
    verdict = prices_agree(_bars_frame(_csv_rows(body))["Close"], local)
    status = "verified" if verdict else ("price_mismatch" if verdict is False else "unchecked")
    store.save_symbol(ticker, SOURCE, symbol, currency, status, checked_at)
    return status


def verify_symbols(tickers: Optional[list[str]] = None) -> dict:
    """Runs verify_symbol over Portfolio/Watchlist London tickers (or the given ones) and counts the outcomes; on a job thread only (paced calls)."""
    from data_sources.registry import market_of
    from db.helpers import get_portfolio_watchlist_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    ignored = ignored_tickers_set()
    candidates = get_portfolio_watchlist_tickers() if tickers is None else tickers
    # The router's own filters: Morningstar 0P... funds end in .L but are no London listing.
    tickers = [t for t in candidates if not is_excluded_from_yahoo_fetch(t, ignored) and market_of(t) is Market.UK]
    counts: dict = {}
    for ticker in tickers:
        status = verify_symbol(ticker)
        counts[status] = counts.get(status, 0) + 1
    return counts
