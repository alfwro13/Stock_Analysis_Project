"""finviz adapter: value parsing, the gate session, block handling and the quote-page and statement datasets, all on saved pages.

tests/data_sources/finviz_pages/ holds anonymous copies of the AAPL and SPY quote pages and the AAPL annual income statement, fetched on 2026-12-10 at about 05:51 UTC. Tests that infer years pass that capture time (CAPTURED_AT) and reference date explicitly, so they do not change as time passes.
"""
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
import requests
from finvizfinance import util as finviz_util
from finvizfinance.quote import finvizfinance

from data_sources import finviz
from data_sources import gate as gate_module
from data_sources.gate import ProviderGate
from data_sources.types import Dataset, Market
from db.database import get_connection
from helpers.outbound_fetch_helpers import FetchRedirected

pytestmark = pytest.mark.restore_tables("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols", "alert_state", "system_notifications")

PAGES = Path(__file__).parent / "finviz_pages"
CAPTURED_AT = datetime(2026, 12, 10, 5, 51, tzinfo=timezone.utc).timestamp()
REFERENCE = date(2026, 12, 10)
LIMITS = {"enabled": True, "calls_per_minute": 13}
QUOTE_URL = "https://finviz.com/stock?t=AAPL"


def page(name):
    return (PAGES / name).read_text(encoding="utf-8")


def http_error(status, headers=None, body=b""):
    error = requests.HTTPError("HTTP %s" % status, response=SimpleNamespace(status_code=status))
    error.error_body = body
    error.sent_headers = dict(headers or {})
    return error


class FakeFinviz:
    """Stands in for fetch_body: answers from a queue (a body, or an exception to raise) and records each request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, **kwargs):
        self.calls.append({"url": url, "headers": dict(headers), **kwargs})
        item = self.responses.pop(0)
        out = kwargs.get("response_headers")
        if isinstance(item, Exception):
            if out is not None:
                out.clear()
                out.update(getattr(item, "sent_headers", {}))
            raise item
        if out is not None:
            out.clear()
        return item


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    fresh = ProviderGate("finviz", cooldown_seconds=120, persist_cooldown=False)
    monkeypatch.setattr(fresh, "pace", lambda interval=None: None)
    monkeypatch.setattr(finviz, "GATE", fresh)
    monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": dict(LIMITS)}})
    monkeypatch.setattr(finviz.time, "time", lambda: CAPTURED_AT)
    conn = get_connection()
    try:
        for table in ("data_source_call_stats", "data_source_call_log", "data_source_state", "data_source_symbols"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
    finally:
        conn.close()
    yield
    gate_module.flush()


def serve(monkeypatch, *responses):
    fake = FakeFinviz(*responses)
    monkeypatch.setattr(finviz, "fetch_body", fake)
    return fake


def stats():
    gate_module.flush()
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM data_source_call_stats WHERE source = 'finviz'").fetchall()]
    finally:
        conn.close()


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class TestParseNumber:
    @pytest.mark.parametrize("text", ["-", "", "\n\n", None, "  "])
    def test_blank_is_none(self, text):
        assert finviz.parse_number(text) is None

    @pytest.mark.parametrize("text, expected", [
        ("5119.25B", 5119.25e9), ("143.47M", 143.47e6), ("1.5K", 1500.0), ("2T", 2e12),
        ("-3.53%", -0.0353), ("34,402,713", 34402713.0), ("12.5", 12.5),
    ])
    def test_numbers(self, text, expected):
        assert finviz.parse_number(text) == pytest.approx(expected)

    @pytest.mark.parametrize("text", ["abc", "Nov 02", "AMC", "1.2.3"])
    def test_non_numbers_are_unparsed(self, text):
        assert finviz.parse_number(text) is finviz._UNPARSED


class TestParseSnapshot:
    def test_price_and_distance_pairs(self):
        out = finviz.parse_snapshot({"52W High": "360.83 -2.37%", "52W Low": "243.42 44.72%"}, REFERENCE)
        assert out["52W High"] == 360.83 and out["52W High Distance"] == pytest.approx(-0.0237)
        assert out["52W Low"] == 243.42 and out["52W Low Distance"] == pytest.approx(0.4472)

    def test_dividend_amount_and_yield(self):
        out = finviz.parse_snapshot({"Dividend Est.": "1.11 (0.32%)", "Dividend TTM": "1.07 (0.30%)"}, REFERENCE)
        assert out["Dividend Est."] == 1.11 and out["Dividend Est. Yield"] == pytest.approx(0.0032)
        assert out["Dividend TTM"] == 1.07 and out["Dividend TTM Yield"] == pytest.approx(0.003)

    def test_missing_dividend_is_none(self):
        out = finviz.parse_snapshot({"Dividend Est.": "-"}, REFERENCE)
        assert out["Dividend Est."] is None and out["Dividend Est. Yield"] is None

    def test_percent_pairs(self):
        out = finviz.parse_snapshot({
            "Dividend Gr. 3/5Y": "4.09% 4.51%", "EPS past 3/5Y": "13.54% 9.85%",
            "Sales past 3/5Y": "7.70% 5.53%", "EPS/Sales Surpr.": "5.56% 0.95%",
        }, REFERENCE)
        assert out["Dividend Gr. 3Y"] == pytest.approx(0.0409) and out["Dividend Gr. 5Y"] == pytest.approx(0.0451)
        assert out["EPS past 3Y"] == pytest.approx(0.1354) and out["EPS past 5Y"] == pytest.approx(0.0985)
        assert out["Sales past 3Y"] == pytest.approx(0.077) and out["Sales past 5Y"] == pytest.approx(0.0553)
        assert out["EPS Surpr."] == pytest.approx(0.0556) and out["Sales Surpr."] == pytest.approx(0.0095)

    def test_a_percent_pair_with_one_dash_keeps_the_other(self):
        out = finviz.parse_snapshot({"Dividend Gr. 3/5Y": "- 4.51%"}, REFERENCE)
        assert out["Dividend Gr. 3Y"] is None and out["Dividend Gr. 5Y"] == pytest.approx(0.0451)

    def test_option_short_flags(self):
        assert finviz.parse_snapshot({"Option/Short": "Yes / Yes"}, REFERENCE) == {"Optionable": True, "Shortable": True}
        assert finviz.parse_snapshot({"Option/Short": "Yes / No"}, REFERENCE) == {"Optionable": True, "Shortable": False}
        assert finviz.parse_snapshot({"Option/Short": "- / -"}, REFERENCE) == {"Optionable": None, "Shortable": None}

    def test_index_list_drops_the_ellipsis(self):
        assert finviz.parse_snapshot({"Index": "DJIA, NDX, S&P 500, RUI..."}, REFERENCE)["Index"] == ["DJIA", "NDX", "S&P 500", "RUI"]
        assert finviz.parse_snapshot({"Index": "-"}, REFERENCE)["Index"] == []

    def test_earnings_date_and_timing(self):
        out = finviz.parse_snapshot({"Earnings": "Nov 02 AMC"}, date(2026, 12, 10))
        assert (out["Earnings"], out["Earnings Timing"]) == ("2026-11-02", "AMC")

    def test_earnings_across_the_year_end(self):
        out = finviz.parse_snapshot({"Earnings": "Dec 30 BMO"}, date(2027, 1, 5))
        assert (out["Earnings"], out["Earnings Timing"]) == ("2026-12-30", "BMO")

    def test_earnings_without_timing_or_date(self):
        assert finviz.parse_snapshot({"Earnings": "Nov 02"}, REFERENCE)["Earnings Timing"] is None
        assert finviz.parse_snapshot({"Earnings": "-"}, REFERENCE) == {"Earnings": None, "Earnings Timing": None}

    def test_trades_is_dropped(self):
        assert "Trades" not in finviz.parse_snapshot({"Trades": "\n\n\n", "Price": "10"}, REFERENCE)

    def test_blank_market_cap_is_none(self):
        assert finviz.parse_snapshot({"Market Cap": "\n\n"}, REFERENCE) == {"Market Cap": None}

    def test_iso_dates(self):
        out = finviz.parse_snapshot({"Dividend Ex-Date": "Nov 12, 2026", "IPO": "Dec 12, 1980", "Dividend Ex-Date ": "x"}, REFERENCE)
        assert out["Dividend Ex-Date"] == "2026-11-12" and out["IPO"] == "1980-12-12"
        assert finviz.parse_snapshot({"IPO": "-"}, REFERENCE)["IPO"] is None

    def test_text_fields_and_unparsed_values_stay_text(self):
        out = finviz.parse_snapshot({"Company": " Apple Inc ", "Sector": "-", "Category": "US Equities"}, REFERENCE)
        assert out == {"Company": "Apple Inc", "Sector": None, "Category": "US Equities"}

    def test_the_saved_snapshot(self, monkeypatch):
        serve(monkeypatch, page("AAPL.html"))
        out = finviz.quote_page("AAPL").snapshot
        assert out["Market Cap"] == pytest.approx(5119.25e9)
        assert out["Optionable"] is True and out["Shortable"] is True
        assert out["Earnings"] == "2026-11-02" and out["Earnings Timing"] == "AMC"
        assert out["52W High"] == 360.83 and "Trades" not in out


class TestNearestYear:
    @pytest.mark.parametrize("text, fmt, reference, expected", [
        ("Dec 30", "%b %d", date(2027, 1, 5), datetime(2026, 12, 30)),
        ("Jan 03", "%b %d", date(2026, 12, 28), datetime(2027, 1, 3)),
        ("Nov 02", "%b %d", date(2026, 12, 10), datetime(2026, 11, 2)),
        ("Dec 03 06:35 PM", "%b %d %I:%M %p", date(2026, 12, 10), datetime(2026, 12, 3, 18, 35)),
    ])
    def test_picks_the_closest_year(self, text, fmt, reference, expected):
        assert finviz.nearest_year(text, fmt, reference) == expected

    def test_a_non_date_is_none(self):
        assert finviz.nearest_year("nonsense", "%b %d", REFERENCE) is None

    def test_feb_29_resolves_to_a_leap_year(self):
        assert finviz.nearest_year("Feb 29", "%b %d", date(2028, 3, 1)) == datetime(2028, 2, 29)


class TestRows:
    def test_news_times_are_eastern_converted_to_utc(self):
        frame = pd.DataFrame({
            "Date": [pd.Timestamp("2026-12-09 22:07"), pd.Timestamp("2026-07-01 10:00")],
            "Title": ["  Spaced \n  title  ", "Summer"],
            "Link": ["https://example.com/a", "https://example.com/b"],
            "Source": ["Wire", "Wire"],
        })
        rows = finviz.news_rows(frame)
        assert rows[0]["published_at"] == utc(2026, 12, 10, 3, 7)
        assert rows[1]["published_at"] == utc(2026, 7, 1, 14, 0)
        assert rows[0]["title"] == "Spaced title"
        assert rows[0]["url"] == "https://example.com/a" and rows[0]["publisher"] == "Wire"

    def test_empty_frames_give_no_rows(self):
        assert finviz.news_rows(None) == [] and finviz.news_rows(pd.DataFrame()) == []
        assert finviz.insider_rows(None, REFERENCE) == [] and finviz.ratings_rows(pd.DataFrame()) == []

    def test_insider_dates(self):
        frame = pd.DataFrame([{
            "Insider Trading": "Doe Jane", "Relationship": "CFO", "Date": "Dec 01 '26", "Transaction": "Sale",
            "Cost": 350.93, "#Shares": 2398, "Value ($)": 841530, "#Shares Total": 20404,
            "SEC Form 4": "Dec 03 06:35 PM", "SEC Form 4 Link": "https://example.com/f4", "Insider_id": "42",
        }])
        row = finviz.insider_rows(frame, REFERENCE)[0]
        assert row["date"] == "2026-12-01"
        assert row["filed_at"] == utc(2026, 12, 3, 23, 35)
        assert (row["insider"], row["shares"], row["value"], row["insider_id"]) == ("Doe Jane", 2398.0, 841530.0, "42")

    def test_insider_filing_in_january_for_a_december_reference(self):
        frame = pd.DataFrame([{"Date": "Dec 30 '26", "SEC Form 4": "Jan 02 09:00 AM"}])
        assert finviz.insider_rows(frame, date(2026, 12, 31))[0]["filed_at"] == utc(2027, 1, 2, 14, 0)

    def test_ratings_arrows_and_targets(self):
        frame = pd.DataFrame([
            {"Date": pd.Timestamp("2026-11-11"), "Status": "Upgrade", "Outer": "Firm A", "Rating": "Hold → Buy", "Price": "$300 → $350"},
            {"Date": pd.Timestamp("2026-11-10"), "Status": "Reiterated", "Outer": "Firm B", "Rating": "Buy", "Price": "$425"},
            {"Date": pd.Timestamp("2026-11-09"), "Status": "", "Outer": "Firm C", "Rating": "", "Price": ""},
        ])
        first, second, third = finviz.ratings_rows(frame)
        assert (first["rating_from"], first["rating_to"], first["target_from"], first["target_to"]) == ("Hold", "Buy", 300.0, 350.0)
        assert (second["rating_from"], second["rating_to"], second["target_from"], second["target_to"]) == (None, "Buy", None, 425.0)
        assert (third["rating_to"], third["target_to"], third["action"]) == (None, None, None)
        assert first["date"] == "2026-11-11" and first["firm"] == "Firm A"


class TestBarsAndEvents:
    def quote_data(self, **changes):
        data = {
            "date": [utc(2026, 12, 9, 5, 0), utc(2026, 12, 8, 5, 0), utc(2026, 12, 9, 0, 0)],
            "open": [1, 2, 3], "high": [2, 3, 4], "low": [0.5, 1, 2], "close": [1.5, 2.5, 3.5], "volume": [10, 20, 30],
        }
        data.update(changes)
        return data

    def test_session_dates_are_new_york_dates_and_the_frame_is_sorted(self):
        frame = finviz.bars_frame(self.quote_data())
        assert [d.date().isoformat() for d in frame.index] == ["2026-12-08", "2026-12-08", "2026-12-09"]
        assert list(frame.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert frame.attrs["adjustment"] == "none" and frame.attrs["session"] == "regular" and frame.attrs["currency"] == "USD"

    def test_a_missing_value_is_nan(self):
        frame = finviz.bars_frame(self.quote_data(close=[1.5, None, 3.5]))
        assert frame["Close"].isna().sum() == 1

    def test_a_length_mismatch_raises(self):
        with pytest.raises(ValueError):
            finviz.bars_frame(self.quote_data(volume=[1, 2]))

    def test_chart_events_are_sorted_and_sales_stay_in_millions(self):
        data = {"chartEvents": [
            {"eventType": "chartEvent/earnings", "dateTimestamp": utc(2026, 11, 2, 21, 30), "fiscalPeriod": "2026Q4",
             "fiscalEndDate": utc(2026, 9, 30, 4, 0), "epsActual": 2.1, "epsEstimate": 1.99, "salesActual": 114477.0, "salesEstimate": 113404.2},
            {"eventType": "chartEvent/earnings", "dateTimestamp": utc(2026, 8, 1, 21, 30), "fiscalPeriod": "2026Q3", "epsActual": 1.5},
            {"eventType": "chartEvent/dividends", "dateTimestamp": utc(2026, 11, 12, 14, 30), "ordinary": 0.27},
            {"eventType": "chartEvent/dividends", "dateTimestamp": utc(2026, 8, 12, 14, 30), "ordinary": 0.26, "special": 1.0},
            {"eventType": "chartEvent/ratings", "dateTimestamp": utc(2026, 8, 12, 14, 30)},
            {"eventType": "chartEvent/earnings", "dateTimestamp": None},
        ]}
        earnings, dividends = finviz.chart_events(data)
        assert [e["fiscal_period"] for e in earnings] == ["2026Q3", "2026Q4"]
        assert earnings[1]["sales_actual"] == 114477.0 and earnings[1]["date"] == "2026-11-02"
        assert earnings[1]["fiscal_end_date"] == "2026-09-30" and earnings[0]["fiscal_end_date"] is None
        assert [d["ex_date"] for d in dividends] == ["2026-08-12", "2026-11-12"]
        assert dividends[0]["special"] == 1.0 and dividends[1]["special"] is None

    def test_no_events(self):
        assert finviz.chart_events({}) == ([], [])


class TestCheckSymbol:
    @pytest.mark.parametrize("ticker, expected", [("BRK-B", "BRK-B"), ("aapl", "AAPL"), (" msft ", "MSFT")])
    def test_accepted(self, ticker, expected):
        assert finviz.check_symbol(ticker) == expected

    @pytest.mark.parametrize("ticker", ["VOD.L", "^GSPC", "EURUSD=X", "", "TOOLONGSYMBOL"])
    def test_refused(self, ticker):
        with pytest.raises(ValueError):
            finviz.check_symbol(ticker)


class TestRequestInterval:
    @pytest.mark.parametrize("per_minute, expected", [(15, 60 / (15 * 0.9)), (1, 60 / 0.9)])
    def test_paced_by_the_setting(self, monkeypatch, per_minute, expected):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "calls_per_minute": per_minute}}})
        assert finviz.request_interval() == pytest.approx(expected)

    def test_the_floor_holds_for_a_high_setting(self, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "calls_per_minute": 100}}})
        assert finviz.request_interval() == 4.0

    def test_the_documented_values(self, monkeypatch):
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "calls_per_minute": 15}}})
        assert finviz.request_interval() == pytest.approx(4.44, abs=0.01)
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**LIMITS, "calls_per_minute": 1}}})
        assert finviz.request_interval() == pytest.approx(66.7, abs=0.05)


class TestQuotePage:
    def test_aapl_is_one_request_with_every_dataset(self, monkeypatch):
        fake = serve(monkeypatch, page("AAPL.html"))
        result = finviz.quote_page("AAPL")
        assert result.found is True and result.ticker == "AAPL" and result.fetched_at == CAPTURED_AT
        for name in ("snapshot", "classification", "bars", "earnings", "dividends", "ratings", "news", "insider", "peers", "etf_holders", "description"):
            value = getattr(result, name)
            assert value is not None and len(value) > 0, name
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["url"] == QUOTE_URL
        assert call["headers"].get("User-Agent")
        assert call.get("max_redirects", 0) == 0
        assert call.get("max_bytes") == finviz.MAX_BODY_BYTES
        assert result.classification["sector"] == "Technology" and result.classification["country"] == "United States"
        assert "AAPL" not in result.peers
        assert result.bars.attrs["adjustment"] == "none"
        assert [e["date"] for e in result.earnings] == sorted(e["date"] for e in result.earnings)
        assert stats()[0]["ok"] == 1

    def test_spy_has_no_company_classification_ratings_or_insider(self, monkeypatch):
        serve(monkeypatch, page("SPY.html"))
        result = finviz.quote_page("SPY")
        assert result.found is True
        assert result.classification["sector"] is None and result.classification["industry"] is None and result.classification["country"] is None
        assert result.ratings == [] and result.insider == []
        assert result.snapshot["Market Cap"] is None
        assert len(result.bars) > 0

    def test_a_404_is_not_listed(self, monkeypatch):
        serve(monkeypatch, http_error(404))
        result = finviz.quote_page("ZZZZ")
        assert result.found is False and result.snapshot == {} and result.bars is None
        assert result.earnings == [] and result.news == [] and result.peers == [] and result.description is None
        assert not finviz.GATE.cooling

    def test_a_not_found_page_is_not_listed(self, monkeypatch):
        serve(monkeypatch, '<html><body><table><tr><td class="body-text">Ticker symbol ZZZZ not found.</td></tr></table></body></html>')
        result = finviz.quote_page("ZZZZ")
        assert result.found is False and result.snapshot == {} and result.bars is None

    def test_a_check_symbol_failure_raises_without_fetching(self, monkeypatch):
        fake = serve(monkeypatch)
        with pytest.raises(ValueError):
            finviz.quote_page("VOD.L")
        assert fake.calls == []


class TestBlocks:
    def test_a_cloudflare_challenge_trips_the_gate(self, monkeypatch):
        fake = serve(monkeypatch, http_error(403, {"cf-mitigated": "challenge"}), page("AAPL.html"))
        assert finviz.quote_page("AAPL") is None
        assert finviz.GATE.cooling
        assert stats()[0]["rate_limited"] == 1
        assert finviz.quote_page("AAPL") is None
        assert len(fake.calls) == 1

    def test_429_uses_retry_after(self, monkeypatch):
        seen = []
        real_trip = finviz.GATE.trip
        monkeypatch.setattr(finviz.GATE, "trip", lambda reason, *, cooldown_seconds=None: seen.append(cooldown_seconds) or real_trip(reason, cooldown_seconds=cooldown_seconds))
        fake = serve(monkeypatch, http_error(429, {"retry-after": "30"}))
        assert finviz.quote_page("AAPL") is None
        assert seen == [30.0]
        assert finviz.quote_page("AAPL") is None
        assert len(fake.calls) == 1

    def test_a_block_without_retry_after_uses_the_default(self, monkeypatch):
        seen = []
        monkeypatch.setattr(finviz.GATE, "trip", lambda reason, *, cooldown_seconds=None: seen.append(cooldown_seconds) or True)
        serve(monkeypatch, http_error(403, {}, b"<html>Just a moment...</html>"))
        assert finviz.quote_page("AAPL") is None
        assert seen == [finviz.COOLDOWN_SECONDS]

    def test_a_huge_retry_after_is_capped(self, monkeypatch):
        seen = []
        monkeypatch.setattr(finviz.GATE, "trip", lambda reason, *, cooldown_seconds=None: seen.append(cooldown_seconds) or True)
        serve(monkeypatch, http_error(429, {"retry-after": "9999999"}))
        assert finviz.quote_page("AAPL") is None
        assert seen == [finviz.MAX_COOLDOWN_SECONDS]

    def test_a_redirect_is_a_failure_logged_at_info(self, monkeypatch, caplog):
        serve(monkeypatch, FetchRedirected("redirect", "https://finviz.com/elsewhere"))
        with caplog.at_level("INFO", logger="data_sources.finviz"):
            assert finviz.quote_page("AAPL") is None
        assert "redirected" in caplog.text
        assert {r.levelname for r in caplog.records if "redirected" in r.getMessage()} == {"INFO"}
        assert not finviz.GATE.cooling
        assert stats()[0]["failed"] == 1

    def test_a_symbol_redirect_is_logged_at_info_too(self, monkeypatch, caplog):
        serve(monkeypatch, FetchRedirected("redirect", "https://finviz.com/elsewhere"))
        with caplog.at_level("INFO", logger="data_sources.finviz"):
            finviz.quote_page("AAPL")
        assert {r.levelname for r in caplog.records if "redirected" in r.getMessage()} == {"INFO"}

    def test_a_timeout_is_a_failure_without_a_trip(self, monkeypatch):
        serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.quote_page("AAPL") is None
        assert not finviz.GATE.cooling
        assert stats()[0]["failed"] == 1

    def test_a_server_error_is_a_failure_without_a_trip(self, monkeypatch):
        serve(monkeypatch, http_error(500))
        assert finviz.quote_page("AAPL") is None
        assert not finviz.GATE.cooling


class TestParseDrift:
    def test_a_page_without_a_required_field_is_none(self, monkeypatch):
        html = page("AAPL.html").replace(">Prev Close<", ">Previous Close<", 1)
        serve(monkeypatch, html)
        assert finviz.quote_page("AAPL") is None
        assert stats()[0]["failed"] == 1

    def test_a_page_without_quote_data_is_none(self, monkeypatch):
        serve(monkeypatch, page("AAPL.html").replace('"quoteData":', '"quoteInfo":'))
        assert finviz.quote_page("AAPL") is None

    def test_required_fields_are_checked(self):
        assert set(finviz.REQUIRED_SNAPSHOT_FIELDS) == {"Price", "Prev Close", "52W High", "52W Low", "Volume"}


class TestGateSession:
    def test_max_retries_is_zero_after_a_call(self, monkeypatch):
        serve(monkeypatch, page("AAPL.html"))
        monkeypatch.setattr(finviz_util, "MAX_RETRIES", 5)
        finviz.quote_page("AAPL")
        assert finviz_util.MAX_RETRIES == 0

    def test_the_session_is_restored_after_a_call_and_after_an_exception(self, monkeypatch):
        sentinel = object()
        token = finviz_util._session_var.set(sentinel)
        try:
            serve(monkeypatch, page("AAPL.html"), requests.Timeout("slow"))
            finviz.quote_page("AAPL")
            assert finviz_util._session_var.get() is sentinel
            finviz.quote_page("AAPL")
            assert finviz_util._session_var.get() is sentinel
            with pytest.raises(RuntimeError):
                with finviz._gate_session():
                    assert isinstance(finviz_util._session_var.get(), finviz._GateSession)
                    raise RuntimeError("boom")
            assert finviz_util._session_var.get() is sentinel
        finally:
            finviz_util._session_var.reset(token)

    def test_no_session_is_left_when_none_was_set(self, monkeypatch):
        serve(monkeypatch, page("AAPL.html"))
        finviz.quote_page("AAPL")
        assert finviz_util._session_var.get() is None

    def test_an_unexpected_url_is_refused_without_fetching(self, monkeypatch):
        fake = serve(monkeypatch)
        session = finviz._GateSession()
        for url in ("https://finviz.com/api/chart.ashx?t=AAPL", "https://finviz.com/futures.ashx", "https://example.com/quote.ashx?t=AAPL", "http://finviz.com/quote.ashx?t=AAPL"):
            with pytest.raises(finviz.FinvizError) as caught:
                session.get(url)
            assert caught.value.reason == "unexpected-url"
        assert fake.calls == []

    def test_the_library_chart_call_is_refused_through_the_session(self, monkeypatch):
        fake = serve(monkeypatch)
        with finviz._gate_session():
            with pytest.raises(finviz.FinvizError) as caught:
                finviz_util.web_scrap("https://finviz.com/api/quote.ashx", {})
        assert caught.value.reason == "unexpected-url" and fake.calls == []

    def test_stream_is_refused(self, monkeypatch):
        fake = serve(monkeypatch)
        with pytest.raises(finviz.FinvizError) as caught:
            finviz._GateSession().get("https://finviz.com/quote.ashx?t=AAPL", stream=True)
        assert caught.value.reason == "stream-refused" and fake.calls == []

    def test_old_urls_are_rewritten_and_params_appended(self, monkeypatch):
        fake = serve(monkeypatch, "a", "b")
        session = finviz._GateSession()
        session.get("https://finviz.com/quote.ashx", params={"t": "AAPL"}, headers={"User-Agent": "x"})
        session.get("https://finviz.com/api/statement.ashx?t=AAPL&s=IA")
        assert [c["url"] for c in fake.calls] == ["https://finviz.com/stock?t=AAPL", "https://finviz.com/api/statement?t=AAPL&s=IA"]

    def test_requests_go_one_at_a_time_and_are_paced(self, monkeypatch):
        paced = []
        monkeypatch.setattr(finviz.GATE, "pace", lambda interval=None: paced.append(interval))
        serve(monkeypatch, page("AAPL.html"))
        finviz.quote_page("AAPL")
        assert paced == [pytest.approx(60 / (13 * 0.9))]

    def test_the_library_object_is_built_from_the_session(self, monkeypatch):
        serve(monkeypatch, page("AAPL.html"))
        with finviz._gate_session():
            assert finvizfinance("AAPL").flag is True


class TestStatements:
    def test_the_saved_income_statement(self, monkeypatch):
        fake = serve(monkeypatch, page("statement_AAPL_IA.json"))
        frame = finviz.statements("AAPL")
        assert fake.calls[0]["url"] == "https://finviz.com/api/statement?t=AAPL&s=IA"
        assert frame.attrs["currency"] == "USD"
        assert not frame.empty
        assert json.loads(page("statement_AAPL_IA.json"))["currency"] == "USD"
        assert stats()[0]["ok"] == 1

    def test_a_404_is_an_empty_frame(self, monkeypatch):
        serve(monkeypatch, http_error(404))
        frame = finviz.statements("ZZZZ")
        assert isinstance(frame, pd.DataFrame) and frame.empty

    def test_a_failed_request_is_none(self, monkeypatch):
        serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.statements("AAPL") is None

    def test_a_block_trips_the_gate(self, monkeypatch):
        serve(monkeypatch, http_error(429, {"retry-after": "30"}))
        assert finviz.statements("AAPL") is None
        assert finviz.GATE.cooling

    def test_an_unparseable_body_is_none(self, monkeypatch):
        serve(monkeypatch, "not json")
        assert finviz.statements("AAPL") is None

    @pytest.mark.parametrize("kind, period", [("X", "A"), ("I", "X"), ("i", "A"), ("I", "")])
    def test_bad_kind_or_period_raises(self, monkeypatch, kind, period):
        fake = serve(monkeypatch)
        with pytest.raises(ValueError):
            finviz.statements("AAPL", kind, period)
        assert fake.calls == []

    def test_quarterly_balance_sheet_url(self, monkeypatch):
        fake = serve(monkeypatch, page("statement_AAPL_IA.json"))
        finviz.statements("AAPL", "B", "Q")
        assert fake.calls[0]["url"] == "https://finviz.com/api/statement?t=AAPL&s=BQ"


class TestAdapter:
    def test_disabled_when_switched_off(self, monkeypatch):
        from constants import DATA_SOURCE_LIMIT_DEFAULTS
        monkeypatch.setattr(finviz, "load_config", lambda: {"DATA_SOURCES": {"finviz": {**DATA_SOURCE_LIMIT_DEFAULTS["finviz"], "enabled": False}}})
        assert finviz.ADAPTER.unavailable() == "disabled"

    def test_available_when_enabled(self):
        assert finviz.ADAPTER.unavailable() is None

    def test_cooling_down(self):
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        assert finviz.ADAPTER.unavailable() == "cooling down"

    def test_only_quotes_are_served(self):
        assert finviz.ADAPTER.capabilities == {Dataset.QUOTE_SNAPSHOT: frozenset({Market.US, Market.OTHER})}
        with pytest.raises(ValueError):
            finviz.ADAPTER.fetch(Dataset.DAILY_BARS, "AAPL")


SCREENER = "screener_earnings_nextweek.html"


@pytest.fixture
def captured_clock(monkeypatch):
    """The calendar infers each date's year from today's Eastern date; pin it to the saved page's capture time."""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(CAPTURED_AT, tz)

    monkeypatch.setattr(finviz, "datetime", Fixed)


class TestCalendarRows:
    def test_dates_get_the_year_nearest_the_reference_and_tags_become_timing(self):
        frame = pd.DataFrame({"Ticker": ["zdge", "ORCL", "ABC"], "Earnings": ["Dec 14/b", "Dec 14/a", "Dec 15"]})
        assert finviz.calendar_rows(frame, date(2026, 12, 10)) == [
            {"ticker": "ZDGE", "date": "2026-12-14", "timing": "BMO"},
            {"ticker": "ORCL", "date": "2026-12-14", "timing": "AMC"},
            {"ticker": "ABC", "date": "2026-12-15", "timing": None},
        ]

    def test_a_january_date_in_late_december_is_next_year(self):
        frame = pd.DataFrame({"Ticker": ["ABC"], "Earnings": ["Jan 05/a"]})
        assert finviz.calendar_rows(frame, date(2026, 12, 28))[0]["date"] == "2027-01-05"

    def test_rows_without_a_ticker_or_a_readable_date_are_dropped(self):
        frame = pd.DataFrame({"Ticker": ["ABC", "", "DEF"], "Earnings": ["Dec 14/b", "Dec 14/b", "-"]})
        assert [r["ticker"] for r in finviz.calendar_rows(frame, REFERENCE)] == ["ABC"]

    def test_no_frame_gives_no_rows(self):
        assert finviz.calendar_rows(None, REFERENCE) == [] and finviz.calendar_rows(pd.DataFrame(), REFERENCE) == []


class TestEarningsCalendar:
    def test_the_saved_screener_pages_are_parsed(self, monkeypatch, captured_clock):
        fake = serve(monkeypatch, *[page(SCREENER)] * 6)
        rows = finviz.earnings_calendar(("Next Week",))
        assert {"ticker": "ZDGE", "date": "2026-12-14", "timing": "BMO"} in rows and {"ticker": "ORCL", "date": "2026-12-14", "timing": "AMC"} in rows
        assert len(rows) == 40
        assert {r["timing"] for r in rows} == {"BMO", "AMC"}
        assert len(fake.calls) == 2
        assert all(c["url"].startswith("https://finviz.com/screener/stocks?") for c in fake.calls)
        assert "earningsdate_nextweek" in fake.calls[0]["url"]

    def test_every_answered_page_is_one_recorded_call(self, monkeypatch, captured_clock):
        fake = serve(monkeypatch, *[page(SCREENER)] * 6)
        finviz.earnings_calendar(("Next Week",))
        assert sum(r["ok"] for r in stats()) == len(fake.calls) and not sum(r["failed"] for r in stats())

    def test_both_windows_are_asked_by_default(self, monkeypatch, captured_clock):
        fake = serve(monkeypatch, *[page(SCREENER)] * 8)
        finviz.earnings_calendar()
        urls = [c["url"] for c in fake.calls]
        assert any("earningsdate_thisweek" in u for u in urls) and any("earningsdate_nextweek" in u for u in urls)

    def test_an_empty_window_is_an_empty_list_not_a_parse_failure(self, monkeypatch, captured_clock):
        serve(monkeypatch, "<html><body><p>No results</p></body></html>")
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.earnings_calendar(("Next Week",)) == []
        failed.assert_not_called()

    def test_a_page_without_the_columns_is_none_and_a_parse_failure(self, monkeypatch, captured_clock):
        serve(monkeypatch, page(SCREENER).replace(">Earnings<", ">Report<"))
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.earnings_calendar(("Next Week",)) is None
        failed.assert_called_once()

    def test_a_failed_request_is_none(self, monkeypatch, captured_clock):
        serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.earnings_calendar(("Next Week",)) is None

    def test_a_cooling_gate_is_none_without_a_request(self, monkeypatch, captured_clock):
        fake = serve(monkeypatch)
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        assert finviz.earnings_calendar(("Next Week",)) is None and fake.calls == []


STOCK_QUOTES, ETF_QUOTES = "screener_quotes_stocks.html", "screener_quotes_etfs.html"
STOCKS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "BRK-B", "JPM", "V", "XOM", "UNH", "PG", "JNJ", "HD", "KO", "PEP", "WMT"]


def verify(*tickers, status="verified"):
    conn = get_connection()
    try:
        conn.executemany("INSERT INTO data_source_symbols (ticker, source, source_symbol, status, checked_at) VALUES (?, 'finviz', ?, ?, '2026-12-11 23:30:00')",
                         [(t, t, status) for t in tickers])
        conn.commit()
    finally:
        conn.close()


class TestQuotes:
    """screener_quotes_*.html: the stock and the ETF screener filtered to generic tickers, fetched on Saturday 2026-12-12."""

    def test_stocks_come_from_one_page_and_the_etfs_it_leaves_out_from_the_etf_screener(self, monkeypatch):
        fake = serve(monkeypatch, page(STOCK_QUOTES), page(ETF_QUOTES))
        found = finviz.quotes(STOCKS + ["SPY", "QQQ"])
        assert set(STOCKS + ["SPY", "QQQ"]) <= set(found)
        assert [c["url"].split("?")[0] for c in fake.calls] == ["https://finviz.com/screener/stocks", "https://finviz.com/screener/etf"]
        assert "t=SPY%2CQQQ" in fake.calls[1]["url"]
        assert sum(r["ok"] for r in stats()) == 2

    def test_a_quote_is_the_regular_session_with_no_session_tick_or_trade_time(self, monkeypatch):
        serve(monkeypatch, page(STOCK_QUOTES))
        quote = finviz.quotes(["AAPL"])["AAPL"]
        assert (quote["regular_price"], quote["regular_previous_close"]) == (338.65, 341.43)
        assert quote["regular_change_pct"] == pytest.approx(-0.814, abs=0.001)
        assert all(quote[k] is None for k in quote if k not in ("regular_price", "regular_change", "regular_change_pct", "regular_previous_close"))

    def test_twenty_tickers_go_into_one_request(self, monkeypatch):
        fake = serve(monkeypatch, page(STOCK_QUOTES), page(STOCK_QUOTES), page(ETF_QUOTES))
        finviz.quotes(STOCKS + ["AAA", "BBB", "CCC"])
        assert [c["url"].count("%2C") for c in fake.calls if "/stocks" in c["url"]][:1] == [19 + 4]
        assert len(fake.calls) == 3

    def test_a_failed_request_keeps_the_quotes_already_read(self, monkeypatch):
        serve(monkeypatch, page(STOCK_QUOTES), requests.Timeout("slow"))
        assert set(finviz.quotes(STOCKS + ["SPY"])) >= set(STOCKS)

    def test_rows_without_a_readable_price_are_a_parse_failure(self, monkeypatch):
        serve(monkeypatch, page(STOCK_QUOTES).replace(">Prev Close<", ">Other<"))
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.quotes(["AAPL"]) == {}
        failed.assert_called_once()

    @pytest.mark.parametrize("tickers, failures", [(["AAPL"], 0), (["AAPL", "MSFT", "NVDA", "AMZN", "META"], 1)], ids=["one delisted ticker", "a whole round"])
    def test_an_empty_answer_is_a_parse_failure_only_for_a_whole_round(self, monkeypatch, tickers, failures):
        serve(monkeypatch, *["<html><body><p>No results</p></body></html>"] * 2)
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.quotes(tickers) == {}
        assert failed.call_count == failures

    def test_a_cooling_gate_sends_nothing(self, monkeypatch):
        fake = serve(monkeypatch)
        finviz.GATE.trip("blocked", cooldown_seconds=5)
        assert finviz.quotes(["AAPL"]) == {} and fake.calls == []

    def test_the_adapter_asks_only_for_verified_symbols(self, monkeypatch):
        verify("AAPL")
        verify("MSFT", status="name_mismatch")
        fake = serve(monkeypatch, page(STOCK_QUOTES))
        with patch.object(finviz, "quotes", wraps=finviz.quotes) as quotes:
            found = finviz.ADAPTER.fetch_many(Dataset.QUOTE_SNAPSHOT, ["AAPL", "MSFT", "NVDA"])
        quotes.assert_called_once_with(["AAPL"])
        assert found["AAPL"].source == "finviz" and len(fake.calls) == 1

    def test_no_verified_symbol_sends_nothing(self, monkeypatch):
        fake = serve(monkeypatch)
        assert finviz.ADAPTER.fetch_many(Dataset.QUOTE_SNAPSHOT, ["AAPL"]) == {} and fake.calls == []


def performance_page(kind, rows):
    return '<html><body><script id="%s-perf-init-data" type="application/json">%s</script></body></html>' % (kind, json.dumps({"rows": rows}))


FUTURE_ROWS = [{"ticker": "ES", "label": "S&P 500", "last": 5050.0, "perfDayPct": 1.0, "perfDayRawPct": 0.5},
               {"ticker": "QA", "label": "Crude Oil Brent", "last": 94.0, "perfDayPct": -6, "perfDayRawPct": -5},
               {"ticker": "NKD", "label": "Nikkei 225", "last": 40000, "perfDayPct": 0.4, "perfDayRawPct": 0.4}]
FOREX_ROWS = [{"ticker": "GBPUSD", "label": "GBP/USD", "last": 1.2625, "perfDayPct": 1.0}]


class TestPerformanceQuotes:
    def test_futures_take_one_request_whatever_their_number_and_give_the_day_change_in_percent(self, monkeypatch):
        fake = serve(monkeypatch, performance_page("futures", FUTURE_ROWS))
        found = finviz.performance_quotes(["ES=F", "BZ=F"])
        assert len(fake.calls) == 1
        assert found["ES=F"]["regular_price"] == 5050.0 and found["ES=F"]["regular_previous_close"] == pytest.approx(5000.0)
        assert found["BZ=F"]["regular_change_pct"] == pytest.approx(-6.0) and found["BZ=F"]["regular_previous_close"] == pytest.approx(100.0)
        assert found["ES=F"]["regular_market_time"] is None

    def test_currencies_come_out_in_percent_too(self, monkeypatch):
        serve(monkeypatch, performance_page("forex", FOREX_ROWS))
        quote = finviz.performance_quotes(["GBPUSD=X"])["GBPUSD=X"]
        assert quote["regular_change_pct"] == pytest.approx(1.0) and quote["regular_previous_close"] == pytest.approx(1.25)

    def test_the_addresses_asked_are_the_ones_finviz_serves_today(self, monkeypatch):
        asked = []
        pages = {"futures": performance_page("futures", FUTURE_ROWS), "forex": performance_page("forex", FOREX_ROWS)}

        def fetch(url, headers, **kwargs):
            asked.append(url)
            return pages["futures" if "futures" in url else "forex"]

        monkeypatch.setattr(finviz, "fetch_body", fetch)
        assert set(finviz.performance_quotes(["ES=F", "GBPUSD=X"])) == {"ES=F", "GBPUSD=X"}
        assert asked == ["https://finviz.com/futures/performance", "https://finviz.com/forex/performance"]

    def test_a_page_without_the_wanted_rows_is_a_parse_failure_and_the_other_page_is_still_read(self, monkeypatch):
        serve(monkeypatch, performance_page("futures", []), performance_page("forex", FOREX_ROWS))
        with patch.object(finviz.health, "parse_failed") as failed:
            assert set(finviz.performance_quotes(["ES=F", "GBPUSD=X"])) == {"GBPUSD=X"}
        failed.assert_called_once()

    def test_a_failed_request_ends_the_round(self, monkeypatch):
        fake = serve(monkeypatch, requests.Timeout("slow"))
        assert finviz.performance_quotes(["ES=F", "GBPUSD=X"]) == {} and len(fake.calls) == 1

    def test_of_the_other_markets_only_mapped_instruments_are_served(self):
        assert all(finviz.ADAPTER.serves(t) for t in ("ES=F", "NIY=F", "EURUSD=X", "AAPL", "BRK-B"))
        assert not any(finviz.ADAPTER.serves(t) for t in ("ZC=F", "USDGBP=X", "^GSPC", "SAP.DE", "DX-Y.NYB"))


OPTIONS = "options_KO.html"
OPTIONS_AT = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc).timestamp()


class TestOptionsPage:
    @pytest.fixture(autouse=True)
    def _clock(self, monkeypatch):
        monkeypatch.setattr(finviz.time, "time", lambda: OPTIONS_AT)

    def test_the_saved_page_is_one_expiry_in_yahoo_columns_with_greeks(self, monkeypatch):
        fake = serve(monkeypatch, page(OPTIONS))
        result = finviz.options_page("KO")
        assert (result.expiry, result.underlying, result.expirations[0]) == ("2026-12-18", 94.18, "2026-12-18")
        call, put = (side[side["strike"] == 94.0].iloc[0] for side in (result.calls, result.puts))
        assert (call["bid"], call["ask"], call["lastPrice"], call["openInterest"], call["volume"]) == (1.13, 1.29, 1.2, 959, 163)
        assert call["impliedVolatility"] == pytest.approx(0.2271, abs=1e-4) and call["delta"] == pytest.approx(0.5359, abs=1e-4) and put["delta"] < 0
        assert len(result.calls) + len(result.puts) == 116
        assert [c["url"] for c in fake.calls] == ["https://finviz.com/stock?t=KO&ty=oc"]
        assert [(r["interface"] is not None, r["ok"], r["failed"]) for r in stats()] == [(True, 1, 0)]

    def test_a_contract_that_never_traded_has_no_last_price(self, monkeypatch):
        serve(monkeypatch, page(OPTIONS))
        puts = finviz.options_page("KO").puts
        assert pd.isna(puts[puts["strike"] == 82.0].iloc[0]["lastPrice"])

    def test_the_expiry_is_the_one_finviz_served_not_the_one_asked_for(self, monkeypatch):
        fake = serve(monkeypatch, page(OPTIONS))
        assert finviz.options_page("KO", "2026-12-14").expiry == "2026-12-18"
        assert fake.calls[0]["url"].endswith("&e=2026-12-14")

    def test_a_stock_without_options_is_an_empty_answer(self, monkeypatch):
        payload = {"expiries": [], "currentExpiry": "2026-12-12", "ticker": "SEB", "options": [], "lastClose": 3376.1}
        serve(monkeypatch, f'<html><script id="route-init-data" type="application/json">{json.dumps(payload)}</script></html>')
        with patch.object(finviz.health, "parse_failed") as failed:
            result = finviz.options_page("SEB")
        assert result.expiry is None and result.calls.empty and result.puts.empty
        failed.assert_not_called()

    def test_not_listed_is_an_empty_answer_and_a_failed_request_is_none(self, monkeypatch):
        serve(monkeypatch, http_error(404), http_error(500))
        assert finviz.options_page("LVMUY").calls.empty
        assert finviz.options_page("KO") is None

    @pytest.mark.parametrize("change", [("route-init-data", "other-data"), ('"bidPrice"', '"bidNow"'), ('"exDate":261218', '"exDate":261224')])
    def test_a_changed_page_is_a_parse_failure(self, monkeypatch, change):
        serve(monkeypatch, page(OPTIONS).replace(*change))
        with patch.object(finviz.health, "parse_failed") as failed:
            assert finviz.options_page("KO") is None
        failed.assert_called_once()
