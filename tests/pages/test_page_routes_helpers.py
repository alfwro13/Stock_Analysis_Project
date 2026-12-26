"""
tests/pages/test_page_routes_helpers.py

Pure-function tests for the pages/ helpers that contain business logic.
No network calls, no DB access, no template rendering.
"""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from db.helpers import report_quant_fresh_since
from pages.page_routes import _build_rss_base_url
from pages.page_routes_macro import enrich_macro_events, _parse_cb_nlp_message
from pages.page_helpers import (
    _fmt_currency, _fmt_price, _fmt_volume, calculate_pnl, _build_position_sizing_context,
    get_pattern_tags_by_ticker, compute_badge_tags,
)
from db import database as db


# ---------------------------------------------------------------------------
# enrich_macro_events
# ---------------------------------------------------------------------------

def _make_event(name: str, forecast=None, previous=None, currency="USD") -> dict:
    return {
        "event_name": name,
        "event_date": "2026-06-08 09:00:00",
        "forecast_val": forecast,
        "previous_val": previous,
        "currency": currency,
    }


class TestEnrichMacroEvents:
    def test_no_events_returns_empty_list(self):
        assert enrich_macro_events([]) == []

    def test_display_values_prefer_the_number_then_the_vote_split_text(self):
        evt = _make_event("BoE Vote", forecast=None, previous=3.0)
        evt["forecast_text"] = "7-0-2"
        result = enrich_macro_events([evt])[0]
        assert (result["forecast_display"], result["previous_display"]) == ("7-0-2", 3.0)
        assert result["insight"] == ""

    def test_actual_display_prefers_the_number_then_the_text_and_is_none_when_missing(self):
        released = _make_event("US CPI Report", forecast=3.2, previous=3.0)
        released["actual_val"] = 0.0
        assert enrich_macro_events([released])[0]["actual_display"] == 0.0
        vote = _make_event("BoE Vote")
        vote["actual_text"] = "6-0-3"
        assert enrich_macro_events([vote])[0]["actual_display"] == "6-0-3"
        assert enrich_macro_events([_make_event("US CPI Report")])[0]["actual_display"] is None

    def test_us_unemployment_claims_get_their_context_and_no_growth_reading(self):
        evt = enrich_macro_events([_make_event("Unemployment Claims", forecast=190_000.0, previous=181_000.0)])[0]
        assert evt["context"].startswith("US Unemployment filings")
        assert evt["insight"] == "Expected change: +9000.00"

    def test_display_date_always_set(self):
        events = enrich_macro_events([_make_event("Unknown Event X")])
        assert "display_date" in events[0]

    def test_unmatched_event_has_null_context(self):
        events = enrich_macro_events([_make_event("Some Obscure Report XYZ")])
        assert events[0]["context"] is None
        assert events[0]["insight"] == ""

    def test_cpi_matched_and_marked_inverse(self):
        evt = _make_event("US CPI Report", forecast=3.2, previous=3.0)
        result = enrich_macro_events([evt])[0]
        assert result["context"] is not None
        assert "CPI" in result["context"] or "inflation" in result["context"].lower()

    def test_inverse_polarity_delta_negative_is_cooling(self):
        # CPI dropping is Dovish
        evt = _make_event("US CPI Report", forecast=2.8, previous=3.0)
        result = enrich_macro_events([evt])[0]
        assert "Cooling" in result["insight"] or "Dovish" in result["insight"]

    def test_inverse_polarity_delta_positive_is_hawkish(self):
        # CPI rising is Hawkish
        evt = _make_event("US CPI Report", forecast=3.5, previous=3.0)
        result = enrich_macro_events([evt])[0]
        assert "Hot" in result["insight"] or "Hawkish" in result["insight"]

    def test_inverse_polarity_zero_delta_is_unchanged(self):
        evt = _make_event("US CPI Report", forecast=3.0, previous=3.0)
        result = enrich_macro_events([evt])[0]
        assert "unchanged" in result["insight"].lower()

    def test_direct_polarity_delta_positive_is_bullish(self):
        # GDP rising is Bullish
        evt = _make_event("US GDP Q1", forecast=2.5, previous=2.0)
        result = enrich_macro_events([evt])[0]
        assert "Expanding" in result["insight"] or "Bullish" in result["insight"]

    def test_direct_polarity_delta_negative_is_bearish(self):
        evt = _make_event("US GDP Q1", forecast=1.5, previous=2.0)
        result = enrich_macro_events([evt])[0]
        assert "Slowing" in result["insight"] or "Bearish" in result["insight"]

    def test_threshold_polarity_pmi_above_50_is_expansion(self):
        evt = _make_event("Manufacturing PMI", forecast=52.0, previous=50.5)
        result = enrich_macro_events([evt])[0]
        assert "Expansion" in result["insight"]

    def test_threshold_polarity_pmi_below_50_is_contraction(self):
        evt = _make_event("Manufacturing PMI", forecast=48.5, previous=50.0)
        result = enrich_macro_events([evt])[0]
        assert "Contraction" in result["insight"]

    def test_missing_forecast_produces_empty_insight(self):
        evt = _make_event("US CPI Report", forecast=None, previous=3.0)
        result = enrich_macro_events([evt])[0]
        assert result["insight"] == ""

    def test_missing_previous_produces_empty_insight(self):
        evt = _make_event("US CPI Report", forecast=3.0, previous=None)
        result = enrich_macro_events([evt])[0]
        assert result["insight"] == ""

    def test_non_numeric_values_produce_empty_insight(self):
        evt = _make_event("US CPI Report", forecast="TBD", previous="n/a")
        result = enrich_macro_events([evt])[0]
        assert result["insight"] == ""

    def test_multiple_events_all_enriched(self):
        events = [
            _make_event("US CPI Report", forecast=3.2, previous=3.0),
            _make_event("Manufacturing PMI", forecast=51.0, previous=50.0),
        ]
        results = enrich_macro_events(events)
        assert len(results) == 2
        assert results[0]["context"] is not None
        assert results[1]["context"] is not None


# ---------------------------------------------------------------------------
# _build_rss_base_url
# ---------------------------------------------------------------------------

class TestBuildRssBaseUrl:
    def test_localhost_no_port_appends_port(self):
        result = _build_rss_base_url("http://localhost", 8090)
        assert result == "http://localhost:8090"

    def test_ip_address_no_port_appends_port(self):
        result = _build_rss_base_url("http://192.0.2.100", 8090)
        assert result == "http://192.0.2.100:8090"

    def test_domain_name_no_port_does_not_append_port(self):
        result = _build_rss_base_url("https://dashboard.example.com", 8090)
        assert result == "https://dashboard.example.com"

    def test_url_with_explicit_port_unchanged(self):
        result = _build_rss_base_url("http://localhost:9000", 8090)
        assert result == "http://localhost:9000"

    def test_trailing_slash_stripped(self):
        result = _build_rss_base_url("http://localhost/", 8090)
        assert result.endswith(":8090") and not result.endswith("/")

    def test_ip_v4_public_appends_port(self):
        result = _build_rss_base_url("http://10.0.0.5", 8090)
        assert ":8090" in result


# ---------------------------------------------------------------------------
# _parse_cb_nlp_message
# ---------------------------------------------------------------------------

HAWKISH_MSG = (
    "**Event:** ECB Rate Decision (EUR)\n"
    "**Calculated Tone:** HAWKISH\n"
    "**Expected Equity Impact:** Negative — rate hike expected\n"
    "**Analyzed FinBERT Score:** -0.82"
)

DOVISH_MSG = (
    "**Event:** Fed Press Conference (USD)\n"
    "**Calculated Tone:** DOVISH\n"
    "**Expected Equity Impact:** Positive — pivot signalled\n"
    "**Analyzed FinBERT Score:** +0.71"
)

NEUTRAL_MSG = (
    "**Event:** BoE Minutes (GBP)\n"
    "**Calculated Tone:** NEUTRAL\n"
    "**Expected Equity Impact:** Mixed\n"
    "**Analyzed FinBERT Score:** +0.05"
)

INCOMPLETE_MSG = "Some message with no tone field at all."


class TestParseCbNlpMessage:
    def test_hawkish_returns_red_class(self):
        result = _parse_cb_nlp_message(HAWKISH_MSG, "2026-06-08 09:00:00")
        assert result is not None
        assert result["css_class"] == "risk-summary-red"
        assert result["header_class"] == "red"

    def test_dovish_returns_green_class(self):
        result = _parse_cb_nlp_message(DOVISH_MSG, "2026-06-08 09:00:00")
        assert result is not None
        assert result["css_class"] == "risk-summary-green"
        assert result["header_class"] == "green"

    def test_neutral_returns_yellow_class(self):
        result = _parse_cb_nlp_message(NEUTRAL_MSG, "2026-06-08 09:00:00")
        assert result is not None
        assert result["css_class"] == "risk-summary-yellow"
        assert result["header_class"] == "yellow"

    def test_missing_tone_returns_none(self):
        result = _parse_cb_nlp_message(INCOMPLETE_MSG, "2026-06-08 09:00:00")
        assert result is None

    def test_event_name_parsed_correctly(self):
        result = _parse_cb_nlp_message(HAWKISH_MSG, "2026-06-08 09:00:00")
        assert result["event_name"] == "ECB Rate Decision"

    def test_currency_parsed_correctly(self):
        result = _parse_cb_nlp_message(HAWKISH_MSG, "2026-06-08 09:00:00")
        assert result["currency"] == "EUR"

    def test_timestamp_converted_to_local_time(self):
        """Regression: the raw UTC timestamp must be converted for display, not passed through
        as-is — otherwise the page shows the wrong hour whenever local time differs from UTC."""
        from datetime import datetime, timezone
        import time_engine
        ts = "2026-06-08 09:30:00"
        result = _parse_cb_nlp_message(DOVISH_MSG, ts)
        expected = time_engine.fmt_datetime(datetime(2026, 6, 8, 9, 30, 0, tzinfo=timezone.utc))
        assert result["timestamp"] == expected


# ---------------------------------------------------------------------------
# _fmt_currency
# ---------------------------------------------------------------------------

class TestFmtCurrency:
    def test_none_returns_none(self):
        assert _fmt_currency(None, "USD") is None

    def test_trillion(self):
        assert _fmt_currency(2.5e12, "USD") == "$2.50T"

    def test_billion(self):
        assert _fmt_currency(1.23e9, "USD") == "$1.23B"

    def test_million(self):
        assert _fmt_currency(5.6e6, "USD") == "$5.6M"

    def test_small_value(self):
        assert _fmt_currency(1234, "USD") == "$1,234"

    def test_negative_billion(self):
        assert _fmt_currency(-3e9, "USD") == "-$3.00B"

    def test_zero(self):
        assert _fmt_currency(0, "USD") == "$0"

    @pytest.mark.parametrize("currency, positive, negative", [
        ("USD", "$1.23B", "-$1.23B"),
        ("GBP", "£1.23B", "-£1.23B"),
        ("GBp", "£1.23B", "-£1.23B"),
        ("EUR", "€1.23B", "-€1.23B"),
        ("KRW", "1.23B KRW", "-1.23B KRW"),
        (None, "1.23B", "-1.23B"),
    ])
    def test_each_currency_gets_its_symbol_code_or_nothing(self, currency, positive, negative):
        """A pence quote's company figures are already in pounds, so GBp does not divide."""
        assert _fmt_currency(1.23e9, currency) == positive
        assert _fmt_currency(-1.23e9, currency) == negative


class TestFmtPrice:
    @pytest.mark.parametrize("currency, positive, negative", [
        ("USD", "$1,250.00", "$-1,250.00"),
        ("GBP", "£1,250.00", "£-1,250.00"),
        ("GBp", "£12.50", "£-12.50"),
        ("GBX", "£12.50", "£-12.50"),
        ("EUR", "€1,250.00", "€-1,250.00"),
        ("KRW", "1,250.00 KRW", "-1,250.00 KRW"),
        (None, "1,250.00", "-1,250.00"),
    ])
    def test_each_currency_gets_its_symbol_code_or_nothing(self, currency, positive, negative):
        assert _fmt_price(1250, currency) == positive
        assert _fmt_price(-1250, currency) == negative

    def test_none_returns_none(self):
        assert _fmt_price(None, "USD") is None

    def test_without_a_symbol_pence_are_still_converted(self):
        assert _fmt_price(1250, "GBp", decimals=3, with_symbol=False) == "12.500"


# ---------------------------------------------------------------------------
# _fmt_volume
# ---------------------------------------------------------------------------

class TestFmtVolume:
    def test_none_returns_none(self):
        assert _fmt_volume(None) is None

    def test_billions(self):
        assert _fmt_volume(2e9) == "2.0B"

    def test_millions(self):
        assert _fmt_volume(3.5e6) == "3.5M"

    def test_thousands(self):
        assert _fmt_volume(4000) == "4K"

    def test_small_value(self):
        assert _fmt_volume(42) == "42"

    def test_exact_billion_boundary(self):
        result = _fmt_volume(1e9)
        assert "B" in result

    def test_exact_million_boundary(self):
        result = _fmt_volume(1e6)
        assert "M" in result


# ---------------------------------------------------------------------------
# calculate_pnl
# ---------------------------------------------------------------------------

class TestCalculatePnl:
    def test_zero_shares_returns_none(self):
        assert calculate_pnl(0, 10.0, 1.0, 100.0) is None

    def test_negative_shares_returns_none(self):
        assert calculate_pnl(-5, 10.0, 1.0, 100.0) is None

    def test_basic_profit(self):
        # 10 shares, buy at £10, current at £12, no FX, no pence conversion
        result = calculate_pnl(10, 10.0, 1.0, 12.0)
        assert result is not None
        assert result["pnl"] == pytest.approx(20.0)
        assert result["pnl_pct"] == pytest.approx(20.0)

    def test_basic_loss(self):
        result = calculate_pnl(10, 10.0, 1.0, 8.0)
        assert result["pnl"] == pytest.approx(-20.0)
        assert result["pnl_pct"] == pytest.approx(-20.0)

    def test_fx_exchange_rate_applied_to_buy_price(self):
        # buy_price_base=10 in USD, exchange_rate=0.8 → bp_adj=8 GBP
        result = calculate_pnl(1, 10.0, 0.8, 9.0)
        assert result["buy_price"] == pytest.approx(8.0)
        assert result["pnl"] == pytest.approx(1.0)

    def test_price_in_pence_converts_buy_price_to_pence(self):
        # buy_price_base=10 GBP, exchange_rate=1.0, current_price=1050p
        # bp_adj becomes 1000p; pnl = 1*(1050-1000) = 50p
        result = calculate_pnl(1, 10.0, 1.0, 1050.0, price_in_pence=True)
        assert result["buy_price"] == pytest.approx(1000.0)
        assert result["pnl"] == pytest.approx(50.0)
        assert result["pnl_pct"] == pytest.approx(5.0)

    def test_zero_cost_basis_pnl_pct_is_zero(self):
        result = calculate_pnl(1, 0.0, 1.0, 100.0)
        assert result["pnl_pct"] == 0

    def test_result_keys_present(self):
        result = calculate_pnl(5, 10.0, 1.0, 15.0)
        assert set(result.keys()) == {"shares", "buy_price", "current_value", "pnl", "pnl_pct"}

    def test_shares_rounded_to_4dp(self):
        result = calculate_pnl(1.23456789, 10.0, 1.0, 10.0)
        assert result["shares"] == 1.2346


# ---------------------------------------------------------------------------
# _build_position_sizing_context
# ---------------------------------------------------------------------------

class TestBuildPositionSizingContext:
    def _make_row(self, currency):
        """Return a dict-like object that behaves like an sqlite3.Row."""
        class _Row(dict):
            def keys(self):
                return super().keys()
        return _Row({"currency": currency})

    def test_returns_required_keys(self):
        with patch("pages.page_helpers.get_position_sizing_config", return_value={}), \
             patch("pages.page_helpers.get_rate_to_base", return_value=1.25):
            result = _build_position_sizing_context({"BASE_CURRENCY": "GBP"}, [])
        assert set(result.keys()) == {"config", "fx_rates", "fx_status", "base_currency"}
        assert result["fx_status"] == []

    def test_base_currency_always_has_rate_1(self):
        with patch("pages.page_helpers.get_position_sizing_config", return_value={}), \
             patch("pages.page_helpers.get_rate_to_base", return_value=1.25):
            result = _build_position_sizing_context({"BASE_CURRENCY": "GBP"}, [])
        assert result["fx_rates"]["GBP"] == 1.0

    def test_foreign_currency_from_rows_included(self):
        rows = [self._make_row("USD")]
        with patch("pages.page_helpers.get_position_sizing_config", return_value={}), \
             patch("pages.page_helpers.get_rate_to_base", return_value=0.79):
            result = _build_position_sizing_context({"BASE_CURRENCY": "GBP"}, rows)
        assert "USD" in result["fx_rates"]
        assert result["fx_rates"]["USD"] == pytest.approx(0.79)

    def test_failed_fx_lookup_does_not_raise(self):
        rows = [self._make_row("EUR")]
        with patch("pages.page_helpers.get_position_sizing_config", return_value={}), \
             patch("pages.page_helpers.get_rate_to_base", side_effect=Exception("network")):
            result = _build_position_sizing_context({"BASE_CURRENCY": "GBP"}, rows)
        assert result["fx_rates"]["GBP"] == 1.0
        assert "EUR" not in result["fx_rates"]

    def test_none_rate_excluded(self):
        rows = [self._make_row("JPY")]
        with patch("pages.page_helpers.get_position_sizing_config", return_value={}), \
             patch("pages.page_helpers.get_rate_to_base", return_value=None):
            result = _build_position_sizing_context({"BASE_CURRENCY": "GBP"}, rows)
        assert "JPY" not in result["fx_rates"]


class TestGetPatternTagsByTicker:
    @staticmethod
    def _cleanup(tickers):
        conn = db.get_connection()
        try:
            placeholders = ",".join("?" * len(tickers))
            conn.execute(f"DELETE FROM pattern_detection_results WHERE ticker IN ({placeholders})", tickers)
            conn.commit()
        finally:
            conn.close()

    def test_empty_ticker_list_returns_empty_dict(self):
        assert get_pattern_tags_by_ticker([]) == {}

    def test_resolves_label_and_direction_across_families(self):
        conn = db.get_connection()
        tickers = ["PGTTST1"]
        try:
            conn.execute(
                """INSERT INTO pattern_detection_results
                   (ticker, pattern_family, pattern_type, phase, points_json, lines_json, scan_ts)
                   VALUES (?, 'head_shoulders', 'regular', 'CONFIRMED', '[]', '[]', '2026-01-01 00:00:00')""",
                ("PGTTST1",),
            )
            conn.execute(
                """INSERT INTO pattern_detection_results
                   (ticker, pattern_family, pattern_type, phase, points_json, lines_json, scan_ts)
                   VALUES (?, 'double_top_bottom', 'double_bottom', 'FORMING', '[]', '[]', '2026-01-01 00:00:00')""",
                ("PGTTST1",),
            )
            conn.commit()
            conn.close()
            conn = None

            result = get_pattern_tags_by_ticker(tickers)
            tags = {t["label"]: t for t in result["PGTTST1"]}
            assert "Head & Shoulders (Confirmed)" in tags
            assert tags["Head & Shoulders (Confirmed)"]["direction"] == "down"
            assert "Double Bottom (Forming)" in tags
            assert tags["Double Bottom (Forming)"]["direction"] == "up"
        finally:
            if conn:
                conn.close()
            self._cleanup(tickers)

    def test_ticker_with_no_patterns_absent_from_result(self):
        result = get_pattern_tags_by_ticker(["ZZZNOPATTERNS"])
        assert "ZZZNOPATTERNS" not in result


class TestComputeBadgeTagsPatternPassthrough:
    def test_pattern_detections_passed_through_as_pattern_tags(self):
        row = {"pattern_detections": [{"label": "Double Top (Confirmed)", "phase": "CONFIRMED", "direction": "down"}]}
        result = compute_badge_tags(row)
        assert result["pattern_tags"] == row["pattern_detections"]

    def test_missing_pattern_detections_defaults_to_empty_list(self):
        result = compute_badge_tags({})
        assert result["pattern_tags"] == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_intraday_chart_revision_tracks_files_and_display_inputs(tmp_path):
    from pages.page_helpers import intraday_chart_revision
    from unittest.mock import patch

    with patch("pages.page_helpers.INTRADAY_DIR", tmp_path), \
         patch("pages.page_helpers.HISTORICAL_DIR", tmp_path), \
         patch("pages.page_helpers.load_config", return_value={"USER_TIMEZONE": "configured-zone"}):
        before = intraday_chart_revision("STEP4REV")
        (tmp_path / "STEP4REV_intraday.parquet").write_bytes(b"intraday")
        intraday = intraday_chart_revision("STEP4REV")
        assert intraday != before
        assert intraday_chart_revision("STEP4REV") == intraday
        (tmp_path / "STEP4REV.parquet").write_bytes(b"historical")
        history = intraday_chart_revision("STEP4REV")
        assert history != intraday
        assert intraday_chart_revision("STEP4REV", "GBp") != history
        assert intraday_chart_revision("STEP4REV", None) == intraday_chart_revision("STEP4REV", "")
        with patch("pages.page_helpers.load_config", return_value={"USER_TIMEZONE": "changed-zone"}):
            assert intraday_chart_revision("STEP4REV") != history
        assert intraday_chart_revision("../ESCAPE") == ""


class TestScoredScreenBadgesNeedAFreshScore:
    ROW = {
        "roe": 0.20, "debt_to_equity": 50, "profit_margin": 0.15, "revenue_growth": 0.20, "current_ratio": 2.0, "trailing_pe": 20,
        "composite_score": 70, "peter_lynch_peg": 0.8, "forward_pe": 25, "market_cap": 1_000_000_000,
    }

    @pytest.mark.parametrize("last_updated, tagged", [(None, False), ("2000-01-01 00:00:00", False), ("now", True)], ids=["missing", "old", "fresh"])
    def test_compounder_and_garp_tags(self, last_updated, tagged):
        from datetime import datetime, timezone

        if last_updated == "now":
            last_updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        names = {t["name"] for t in compute_badge_tags({**self.ROW, "last_updated": last_updated})["report_tags"]}
        assert {"Quality Compounder", "GARP Tenbagger"} & names == ({"Quality Compounder", "GARP Tenbagger"} if tagged else set())


class TestCloseBasedBadgesNeedAFreshClose:
    ROW = {
        "quant_close_price": 110, "sma_200": 100, "rsi_14": 25, "report_liquid": True,
        "fifty_two_week_low": 100, "roe": 0.20, "debt_to_equity": 50, "profit_margin": 0.15,
        "trailing_pe": 20, "composite_score": 70, "dividend_yield": 0.03,
    }
    TAGS = {"Quality on Sale", "Mean Reversion Setup", "Dividend Harvest"}

    @pytest.mark.parametrize("days_before_cutoff, tagged", [(None, False), (1, False), (0, True)], ids=["missing", "old", "fresh"])
    def test_close_based_tags(self, days_before_cutoff, tagged):
        quant_date = None
        if days_before_cutoff is not None:
            quant_date = (date.fromisoformat(report_quant_fresh_since()) - timedelta(days=days_before_cutoff)).isoformat()
        ex_date = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
        row = {**self.ROW, "quant_date": quant_date, "ex_dividend_date": ex_date}
        names = {t["name"] for t in compute_badge_tags(row)["report_tags"]}
        assert names & self.TAGS == (self.TAGS if tagged else set())


class TestMeanReversionBadgeLiquidityFloor:
    ROW = {"quant_close_price": 110, "quant_date": datetime.now(timezone.utc).date().isoformat(), "sma_200": 100, "rsi_14": 25}

    @staticmethod
    def _names(row):
        return [t["name"] for t in compute_badge_tags(row)["report_tags"]]

    def test_tag_needs_the_report_liquidity_floor(self):
        assert "Mean Reversion Setup" not in self._names(dict(self.ROW))
        assert "Mean Reversion Setup" not in self._names({**self.ROW, "report_liquid": False})
        assert "Mean Reversion Setup" in self._names({**self.ROW, "report_liquid": True})

    def test_liquid_but_not_oversold_gets_no_tag(self):
        assert "Mean Reversion Setup" not in self._names({**self.ROW, "rsi_14": 50, "report_liquid": True})


class TestBuildRowsSetReportLiquid:
    DB_ROWS = [
        {"ticker": "AAA", "quant_close_price": 110, "quant_date": datetime.now(timezone.utc).date().isoformat(), "currency": "USD", "sma_200": 100, "rsi_14": 25},
        {"ticker": "BBB", "quant_close_price": 110, "quant_date": datetime.now(timezone.utc).date().isoformat(), "currency": "USD", "sma_200": 100, "rsi_14": 25},
        {"ticker": "CCC", "quant_close_price": 110, "quant_date": datetime.now(timezone.utc).date().isoformat(), "currency": "USD", "sma_200": 100, "rsi_14": 25},
    ]

    def test_portfolio_rows_compute_the_liquid_set_in_one_batch(self):
        from pages import page_data_portfolio as pdp
        enrichments = {k: {} for k in ("pattern_tags", "confluence", "regime_score", "buy_recommendation", "sector_momentum", "shortlist", "reverse_dcf")}
        with patch.object(pdp, "load_signal_enrichments", return_value=enrichments), \
             patch.object(pdp, "report_liquid_tickers", return_value={"AAA"}) as liquid:
            rows = pdp.build_portfolio_rows(self.DB_ROWS, ["AAA", "BBB"])
        assert liquid.call_count == 1
        assert {r["ticker"] for r in liquid.call_args.args[0]} == {"AAA", "BBB"}
        by_ticker = {r["ticker"]: r for r in rows}
        assert by_ticker["AAA"]["report_liquid"] is True and by_ticker["BBB"]["report_liquid"] is False
        assert [t["name"] for t in by_ticker["AAA"]["report_tags"]] == ["Mean Reversion Setup"]
        assert by_ticker["BBB"]["report_tags"] == []


# ---------------------------------------------------------------------------
# quote_currency
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ticker, known, registry, expected", [
    ("ZZQC.L", "GBp", "GBP", "GBp"),
    ("ZZQC.L", None, "GBP", "GBP"),
    ("ZZQC.L", None, None, None),
    ("ZZQC", None, None, "USD"),
    ("^ZZQC", None, "JPY", "JPY"),
    ("^ZZQC", None, None, None),
])
def test_quote_currency_assumes_usd_only_for_an_undotted_non_index_ticker(ticker, known, registry, expected):
    from pages.page_helpers import quote_currency

    with patch("accounts.accounts_engine.native_currencies", return_value={ticker: known} if known else {}), \
         patch("db.database.get_ticker_registry_row", return_value=None), \
         patch("db.database.get_ticker_registry_row_by_future", return_value={"currency": registry} if registry else None):
        assert quote_currency(ticker) == expected
