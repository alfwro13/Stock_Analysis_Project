"""get_market_regime tool: every part with its own as_of and stale flag, missing parts, the HMM row that has a state, Market Pulse scope and extended-hours separation."""
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from db.database import get_connection
from mcp_server.tools import get_market_regime as tool

from .helpers import call, seasonal_card, seasonal_data, seasonal_stat, table_counts, tool_data, tool_description, tool_units

_TABLES = ("market_regimes", "macro_regimes", "treasury_auction_results", "price_hmm_states")
_PULSE = {"ZZMRA": "Test Index A", "ZZMRB": "Test Index B"}
_NO_FEAR_GREED = {"value": None, "label": None, "as_of": None}
_FRESH_FEED = {"newest": None, "stale": False, "stale_after_days": 7}


def _day(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


@pytest.fixture
def regime_tables():
    conn = get_connection()
    try:
        saved = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in _TABLES}
        for t in _TABLES:
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    finally:
        conn.close()
    try:
        yield
    finally:
        conn = get_connection()
        try:
            for t in _TABLES:
                conn.execute(f"DELETE FROM {t}")
                for row in saved[t]:
                    conn.execute(f"INSERT INTO {t} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            for ticker in _PULSE:
                conn.execute("DELETE FROM market_pulse_cache WHERE ticker = ?", (ticker,))
                conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
            conn.commit()
        finally:
            conn.close()


@pytest.fixture(autouse=True)
def _fixed_sources(regime_tables):
    with seasonal_data([]), patch("macro.regime_engine.get_latest_fear_greed", return_value=_NO_FEAR_GREED), \
         patch("mcp_server.tools.get_market_regime.get_pulse_index_tickers", return_value=_PULSE):
        yield


def _hmm(date, label="Bull", prob=0.87, state=0, us="Normal", uk="Raised"):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_prob, us_regime_label, uk_regime_label) VALUES (?, ?, ?, ?, ?, ?)",
            (date, state, label, prob, us, uk),
        )
        conn.commit()
    finally:
        conn.close()


def _stress(date, score=0.42, features=None):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO market_regimes (date, market_stress_score, market_stress_features) VALUES (?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET market_stress_score = excluded.market_stress_score, market_stress_features = excluded.market_stress_features",
            (date, score, json.dumps(features or {"vix_level": 17.5, "spy_return": 0.4})),
        )
        conn.commit()
    finally:
        conn.close()


def _macro(date, us="YELLOW", uk="GREEN", tyx=4.9, dxy=104.2, gilt=4.1, gbpusd=1.27, uk_velocity=4.2):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO macro_regimes (date, tyx_close, tnx_close, dxy_close, uk_gilt_close, gbpusd_close, us_yield_velocity, us_threat_level, uk_yield_velocity, uk_threat_level) "
            "VALUES (?, ?, 4.3, ?, ?, ?, 18.5, ?, ?, ?)",
            (date, tyx, dxy, gilt, gbpusd, us, uk_velocity, uk),
        )
        conn.commit()
    finally:
        conn.close()


def _auction(cusip, auction_date, alert):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO treasury_auction_results (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp, direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired) "
            "VALUES (?, '10Y', ?, 4.31, 2.45, 1.2, 18.0, 65.0, 17.0, 39000, ?)",
            (cusip, auction_date, alert),
        )
        conn.commit()
    finally:
        conn.close()


_SAME_AS_FETCH = object()


def _pulse(ticker, price=5000.0, change_pct=0.5, updated=None, extended=None, tick_time=None, quote_time=_SAME_AS_FETCH, market_state=None):
    extended_price, extended_pct, session = extended or (None, None, None)
    updated = updated or time.time() - 60
    quote_time = updated if quote_time is _SAME_AS_FETCH else quote_time
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated, extended_price, "
            "extended_change_pct, extended_session, extended_quote_time, regular_quote_time, market_state) "
            "VALUES (?, ?, ?, 1.0, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (ticker, _PULSE[ticker], price, change_pct, updated, extended_price, extended_pct, session, tick_time, quote_time, market_state),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_everything():
    today = _day()
    _hmm(today)
    _stress(today)
    _macro(today)
    _auction("ZZMRC1", today, 0)
    _pulse("ZZMRA")
    _pulse("ZZMRB", price=1.27, change_pct=-0.1)


class TestGetMarketRegime:
    def _regime(self, mcp_client):
        return tool_data(call(mcp_client, "get_market_regime"))

    def test_every_part_is_present_with_its_own_as_of(self, mcp_client):
        _seed_everything()
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": 61.0, "label": "Greed", "as_of": _day()}):
            body = self._regime(mcp_client)
        data = body["data"]
        assert set(data) == {"market_regime", "market_stress", "macro_threat", "treasury_auctions", "fear_greed", "market_pulse", "seasonal_windows"}
        assert body["missing"] == [] and body["stale"] is False
        assert body["freshness"]["status"] in ("current", "market_closed")
        assert [n for n, part in data.items() if n not in ("market_pulse", "seasonal_windows") and ("freshness" in part or "stale" in part)] == []
        assert {k: v for k, v in data["market_regime"].items() if k != "next_update"} == {
            "as_of": _day(), "label": "Bull", "probability": 0.87,
            "market_volatility": {"us": "Normal", "uk": "Raised"},
            "market_volatility_as_of": {"us": _day(), "uk": _day()}, "last_change": None,
        }
        assert data["market_stress"]["score"] == 0.42 and data["market_stress"]["features"]["vix_level"] == 17.5
        assert data["market_stress"]["as_of"] == _day()
        assert data["macro_threat"]["us"] == {"threat_level": "YELLOW", "yield_velocity_bps": 18.5, "yield_pct": {"10y": 4.3, "30y": 4.9}, "dollar_index": 104.2}
        assert data["macro_threat"]["uk"] == {"threat_level": "GREEN", "yield_velocity_bps": 4.2, "yield_pct": 4.1, "gbp_usd": 1.27}
        assert data["treasury_auctions"]["healthy"] is True and data["treasury_auctions"]["as_of"] == _day()
        assert {k: v for k, v in data["fear_greed"].items() if k != "next_update"} == {"as_of": _day(), "value": 61.0, "label": "Greed"}
        assert [t["ticker"] for t in data["market_pulse"]["tiles"]] == list(_PULSE)
        assert data["market_pulse"]["stale"] is False

    def test_stress_tnx_change_is_in_basis_points(self, mcp_client):
        _stress(_day(), features={"vix_level": 17.5, "tnx_change": -0.054, "spy_return": 0.4})
        assert self._regime(mcp_client)["data"]["market_stress"]["features"] == {"vix_level": 17.5, "tnx_change": -5.4, "spy_return": 0.4}
        _stress(_day(), features={"vix_level": 17.5, "tnx_change": None})
        assert self._regime(mcp_client)["data"]["market_stress"]["features"]["tnx_change"] is None

    def test_returns_conclusions_not_series(self, mcp_client):
        _seed_everything()
        body = self._regime(mcp_client)
        assert "history" not in body["data"]["market_stress"]
        assert set(body["data"]["market_stress"]) == {"as_of", "score", "crash_veto_threshold", "features"} | ({"next_update"} & set(body["data"]["market_stress"]))

    def test_dollar_index_and_sterling_are_returned_next_to_the_yields(self, mcp_client):
        _seed_everything()
        body = self._regime(mcp_client)
        macro = body["data"]["macro_threat"]
        assert set(macro) == {"as_of", "us", "uk"} | ({"next_update"} & set(macro))
        assert macro["us"]["dollar_index"] == 104.2 and macro["us"]["yield_pct"] == {"10y": 4.3, "30y": 4.9}
        assert macro["uk"]["gbp_usd"] == 1.27 and macro["uk"]["yield_pct"] == 4.1
        assert not [m for m in body["missing"] if "is not available for" in m]

    def test_unavailable_closes_are_null_and_listed_never_zero(self, mcp_client):
        _seed_everything()
        _macro(_day(), uk=None, tyx=None, dxy=None, gilt=None, gbpusd=None, uk_velocity=None)
        body = self._regime(mcp_client)
        macro = body["data"]["macro_threat"]
        assert macro["us"]["dollar_index"] is None and macro["us"]["yield_pct"]["30y"] is None
        assert macro["uk"] == {"threat_level": None, "yield_velocity_bps": None, "yield_pct": None, "gbp_usd": None}
        for label in ("US 30Y yield", "US Dollar Index (DXY)", "UK gilt yield and threat level", "GBP/USD"):
            assert f"{label} is not available for {_day()}" in body["missing"]

    def test_nothing_computed_yet_lists_every_part_as_missing(self, mcp_client):
        body = self._regime(mcp_client)
        assert {k: v for k, v in body["data"].items() if k != "seasonal_windows"} == {key: None for key in ("market_regime", "market_stress", "macro_threat", "treasury_auctions", "fear_greed", "market_pulse")}
        assert body["data"]["seasonal_windows"]["rows"] == []
        assert body["as_of"] is None and body["incomplete"] is True
        assert tool._MISSING_REGIME in body["missing"] and tool._MISSING_STRESS in body["missing"]
        assert tool._MISSING_MACRO in body["missing"] and tool._NO_AUCTIONS_STORED in body["missing"]
        assert tool._MISSING_FEAR_GREED in body["missing"] and tool._NO_TILES in body["missing"]
        assert [m for m in body["missing"] if m.startswith("Market Pulse ZZMR")] == [f"Market Pulse {t}: no cached quote" for t in _PULSE]

    def test_hmm_comes_from_the_newest_row_that_has_a_state(self, mcp_client):
        _hmm(_day(3), label="Chop", state=1, prob=0.6)
        _stress(_day(0), score=0.9)
        data = self._regime(mcp_client)["data"]
        assert data["market_regime"]["label"] == "Chop" and data["market_regime"]["as_of"] == _day(3)
        assert data["market_stress"]["as_of"] == _day(0) and data["market_stress"]["score"] == 0.9

    def test_last_change_is_reported(self, mcp_client):
        _hmm(_day(0), label="Chop", state=1)
        conn = get_connection()
        try:
            conn.executemany(
                "INSERT INTO price_hmm_states (date, state, label, probability) VALUES (?, ?, ?, 0.87)",
                [(_day(2), 0, "Bull"), (_day(1), 1, "Chop"), (_day(0), 1, "Chop")],
            )
            conn.commit()
        finally:
            conn.close()
        change = self._regime(mcp_client)["data"]["market_regime"]["last_change"]
        assert change == {"date": _day(1), "from_label": "Bull", "to_label": "Chop"}

    def test_part_older_than_a_missed_nightly_run_is_stale_and_leaves_the_envelope_as_of_at_the_newest_part(self, mcp_client):
        _hmm(_day(9))
        _stress(_day(0))
        body = self._regime(mcp_client)
        assert body["data"]["market_regime"]["stale"] is True
        assert body["data"]["market_stress"]["stale"] is False
        assert body["as_of"] == f"{_day(0)}T00:00:00Z"
        assert body["stale"] is True and body["freshness"]["status"] == "behind"
        assert body["freshness"]["reason"].startswith("Behind: Market Regime")
        assert "Market Stress" not in body["freshness"]["reason"].split(" (")[0]
        assert "each part's own freshness.reason says which run is late" in body["freshness"]["reason"]
        assert "Older than expected" in body["data"]["market_regime"]["freshness"]["reason"]

    def test_a_market_without_any_label_is_listed_while_the_other_keeps_its_own(self, mcp_client):
        _hmm(_day(), us=None, uk="Normal")
        body = self._regime(mcp_client)
        part = body["data"]["market_regime"]
        assert part["market_volatility"] == {"us": None, "uk": "Normal"}
        assert part["market_volatility_as_of"] == {"us": None, "uk": _day()}
        assert "US Market Volatility has not been computed yet" in body["missing"]
        assert not any(m.startswith("UK Market Volatility") for m in body["missing"])

    def test_labels_come_from_the_previous_day_when_the_newest_hmm_row_has_none(self, mcp_client):
        _hmm(_day(1), us="Raised", uk="Extreme", label="Chop", state=1)
        _hmm(_day(0), us=None, uk=None)
        body = self._regime(mcp_client)
        part = body["data"]["market_regime"]
        assert part["as_of"] == _day(0) and part["label"] == "Bull"
        assert part["market_volatility"] == {"us": "Raised", "uk": "Extreme"}
        assert part["market_volatility_as_of"] == {"us": _day(1), "uk": _day(1)}
        assert not any("Market Volatility" in m for m in body["missing"])

    def test_the_answer_holds_only_the_label_and_date_of_each_volatility_level(self, mcp_client):
        _hmm(_day(1), us="Raised", uk="Extreme")
        _hmm(_day(0), us=None, uk=None)
        levels = tool.latest_volatility_levels()
        answer = json.dumps(self._regime(mcp_client)["data"]["market_regime"])
        narrow = {market: {"label": part["label"], "as_of": part["as_of"]} for market, part in levels.items()}
        with patch.object(tool, "latest_volatility_levels", return_value=narrow):
            assert json.dumps(self._regime(mcp_client)["data"]["market_regime"]) == answer
        assert "yearly_rate" not in answer

    def test_no_label_on_any_row_lists_both_markets(self, mcp_client):
        _hmm(_day(0), us=None, uk=None)
        body = self._regime(mcp_client)
        assert body["data"]["market_regime"]["market_volatility"] == {"us": None, "uk": None}
        assert "US Market Volatility has not been computed yet" in body["missing"]
        assert "UK Market Volatility has not been computed yet" in body["missing"]

    def test_units_describe_the_market_volatility_date(self, mcp_client):
        _hmm(_day())
        assert "market_regime.market_volatility_as_of" in tool_units(mcp_client, "get_market_regime")

    def test_weak_auction_makes_treasury_unhealthy_and_does_not_age_by_itself(self, mcp_client):
        _auction("ZZMRC2", _day(25), 1)
        with patch("mcp_server.tools.get_market_regime.auction_feed_status", return_value=_FRESH_FEED):
            treasury = self._regime(mcp_client)["data"]["treasury_auctions"]
        assert treasury["healthy"] is False and "stale" not in treasury
        assert treasury["recent"][0]["maturity_label"] == "10Y"

    def test_recent_auctions_with_a_stale_feed_make_the_part_behind(self, mcp_client):
        _auction("ZZMRC3", _day(10), 0)
        newest = _day(10)
        feed = {"newest": newest, "stale": True, "stale_after_days": 7}
        with patch("mcp_server.tools.get_market_regime.auction_feed_status", return_value=feed):
            treasury = self._regime(mcp_client)["data"]["treasury_auctions"]
        assert treasury["stale"] is True
        assert treasury["freshness"]["status"] == "behind"
        assert newest in treasury["freshness"]["reason"]

    def test_recent_auctions_with_a_fresh_feed_are_not_stale(self, mcp_client):
        _auction("ZZMRC4", _day(2), 0)
        with patch("mcp_server.tools.get_market_regime.auction_feed_status", return_value=_FRESH_FEED):
            treasury = self._regime(mcp_client)["data"]["treasury_auctions"]
        assert "stale" not in treasury and "freshness" not in treasury

    def test_empty_window_with_an_older_stored_auction_names_its_date(self, mcp_client):
        _auction("ZZMRC5", _day(60), 0)
        body = self._regime(mcp_client)
        assert body["data"]["treasury_auctions"] is None
        assert tool._MISSING_AUCTIONS.format(newest=_day(60)) in body["missing"]
        assert tool._NO_AUCTIONS_STORED not in body["missing"]

    def test_crash_veto_threshold_follows_settings(self, mcp_client):
        _stress(_day())
        with patch("config.load_config", return_value={}):
            default = self._regime(mcp_client)["data"]["market_stress"]["crash_veto_threshold"]
        with patch("config.load_config", return_value={"META_SCORING": {"CRASH_VETO": {"MARKET_STRESS_THRESHOLD": 0.9}}}):
            configured = self._regime(mcp_client)["data"]["market_stress"]["crash_veto_threshold"]
        assert (default, configured) == (0.75, 0.9)

    def test_crash_veto_is_omitted_while_it_is_off(self, mcp_client):
        _seed_everything()
        with patch("config.load_config", return_value={}):
            assert "crash_veto" not in self._regime(mcp_client)["data"]["market_regime"]

    def test_crash_veto_gives_the_cause_in_words_while_it_is_on(self, mcp_client):
        _seed_everything()
        _stress(_day(), score=0.9)
        with patch("config.load_config", return_value={}):
            part = self._regime(mcp_client)["data"]["market_regime"]
        assert part["crash_veto"] == "the market stress score, 0.90, is at or above the 0.75 threshold"
        assert part["label"] == "Bull"

    def test_a_newest_row_with_only_the_regime_keeps_the_veto_from_the_earlier_stress_score(self, mcp_client):
        _stress(_day(1), score=0.9)
        _hmm(_day(0))
        with patch("config.load_config", return_value={}):
            data = self._regime(mcp_client)["data"]
        assert data["market_regime"]["as_of"] == _day(0)
        assert data["market_regime"]["crash_veto"] == "the market stress score, 0.90, is at or above the 0.75 threshold"
        assert (data["market_stress"]["as_of"], data["market_stress"]["score"]) == (_day(1), 0.9)

    def test_a_newest_row_with_only_stress_keeps_the_veto_from_the_earlier_regime(self, mcp_client):
        _hmm(_day(1), label="High Volatility", state=2)
        _stress(_day(0), score=0.1)
        with patch("config.load_config", return_value={}):
            data = self._regime(mcp_client)["data"]
        assert data["market_regime"]["as_of"] == _day(1)
        assert "was not stored" in data["market_regime"]["crash_veto"]

    def test_a_stress_score_past_the_age_limit_is_shown_without_a_veto(self, mcp_client):
        _stress(_day(30), score=0.9)
        _hmm(_day(0))
        with patch("config.load_config", return_value={}):
            data = self._regime(mcp_client)["data"]
        assert "crash_veto" not in data["market_regime"]
        assert data["market_stress"]["score"] == 0.9 and data["market_stress"]["stale"] is True

    def test_the_threshold_unit_names_the_age_limit(self, mcp_client):
        assert "over 5 trading days old does not count" in tool._REGIME_UNITS["market_stress.crash_veto_threshold"]

    def test_crash_veto_unit_is_listed_for_the_regime_part(self, mcp_client):
        assert "omitted while it is off" in tool._REGIME_UNITS["market_regime.crash_veto"]

    def test_market_pulse_is_limited_to_the_registry_tiles(self, mcp_client):
        _pulse("ZZMRA")
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, last_updated) VALUES ('ZZMRHELD', 'A held stock', 10.0, ?)", (time.time(),))
            conn.commit()
        finally:
            conn.close()
        try:
            tiles = self._regime(mcp_client)["data"]["market_pulse"]["tiles"]
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM market_pulse_cache WHERE ticker = 'ZZMRHELD'")
                conn.commit()
            finally:
                conn.close()
        assert [t["ticker"] for t in tiles] == ["ZZMRA"]

    def test_extended_hours_move_is_kept_apart_from_the_price(self, mcp_client):
        _pulse("ZZMRA", price=5000.0, change_pct=0.5, extended=(5050.0, 1.0, "post"), tick_time=1795174200.0)
        _pulse("ZZMRB", price=1.27, change_pct=-0.1)
        data = self._regime(mcp_client)
        tiles = {t["ticker"]: t for t in data["data"]["market_pulse"]["tiles"]}
        assert tiles["ZZMRA"]["price"] == 5000.0 and tiles["ZZMRA"]["change_pct"] == 0.5
        assert tiles["ZZMRA"]["extended"] == {"session": "post", "price": 5050.0, "change_pct": 1.0, "as_of": "2026-11-20T11:30:00Z"}
        assert "extended" not in tiles["ZZMRB"]
        assert not any("extended-hours tick" in item for item in data["missing"])

    def test_long_floats_are_rounded_and_the_fear_greed_value_is_a_score(self, mcp_client):
        _pulse("ZZMRA", price=5000.123456789, change_pct=0.512345678, extended=(5050.987654321, 1.0123456, "post"))
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": 61.23456, "label": "Greed", "as_of": _day()}):
            data = self._regime(mcp_client)["data"]
        tile = next(t for t in data["market_pulse"]["tiles"] if t["ticker"] == "ZZMRA")
        assert (tile["price"], tile["change_pct"]) == (5000.1235, 0.51)
        assert (tile["extended"]["price"], tile["extended"]["change_pct"]) == (5050.9877, 1.01)
        assert data["fear_greed"]["value"] == 61.2

    def test_an_extended_tick_without_a_time_is_named_in_missing(self, mcp_client):
        _pulse("ZZMRA", price=5000.0, change_pct=0.5, extended=(5050.0, 1.0, "post"))
        data = self._regime(mcp_client)
        tile = next(t for t in data["data"]["market_pulse"]["tiles"] if t["ticker"] == "ZZMRA")
        assert tile["extended"]["as_of"] is None
        assert any("ZZMRA" in item and "extended.as_of is null" in item for item in data["missing"])

    def test_yield_tiles_carry_the_change_in_basis_points_and_other_tiles_do_not(self, mcp_client):
        _pulse("ZZMRA")
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
                "VALUES ('^TNX', 'US 10Y Yield', 4.998, 0.0149998665, 0.30102077, 1, ?)", (time.time() - 60,),
            )
            conn.commit()
            with patch("mcp_server.tools.get_market_regime.get_pulse_index_tickers", return_value={**_PULSE, "^TNX": "US 10Y Yield"}):
                tiles = {t["ticker"]: t for t in self._regime(mcp_client)["data"]["market_pulse"]["tiles"]}
        finally:
            conn.execute("DELETE FROM market_pulse_cache WHERE ticker = '^TNX'")
            conn.commit()
            conn.close()
        assert tiles["^TNX"]["change_bp"] == 1.5 and tiles["^TNX"]["change_pct"] == 0.3
        assert "change_bp" not in tiles["ZZMRA"]

    def test_a_fallback_price_has_no_as_of_and_is_listed_as_missing(self, mcp_client):
        now = time.time()
        _pulse("ZZMRA", price=297.11, change_pct=35.0, updated=now - 7 * 86400, quote_time=now - 7 * 86400)
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, last_updated) VALUES ('ZZMRA', 219.05, 'USD', ?)",
                (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 3600)),),
            )
            conn.commit()
        finally:
            conn.close()
        part = self._regime(mcp_client)["data"]["market_pulse"]
        tile = part["tiles"][0]
        assert tile["price"] == 219.05 and tile["change_pct"] is None
        assert tile["as_of"] is None and part["as_of"] is None

    def test_tile_as_of_is_the_regular_quote_time_not_the_fetch_time(self, mcp_client):
        now = time.time()
        _pulse("ZZMRA", updated=now - 60, quote_time=now - 5 * 86400)
        _pulse("ZZMRB", price=1.27, updated=now - 60, quote_time=now - 3600)
        part = self._regime(mcp_client)["data"]["market_pulse"]
        tiles = {t["ticker"]: t for t in part["tiles"]}
        assert tiles["ZZMRA"]["as_of"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(now - 5 * 86400)))
        assert part["as_of"] == tiles["ZZMRA"]["as_of"]

    def test_a_tile_without_a_quote_time_is_missing(self, mcp_client):
        _pulse("ZZMRA", quote_time=None)
        body = self._regime(mcp_client)
        assert body["data"]["market_pulse"]["tiles"][0]["as_of"] is None
        assert "Market Pulse ZZMRA: quote time is not known" in body["missing"]
        assert not any("ZZMRA" in line for line in body["expected"])

    def test_the_ft_gilt_without_a_quote_time_is_expected_not_missing(self, mcp_client):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
                "VALUES ('UK10YG', 'UK 10Y Gilt', 4.5, 0.01, 0.2, 1, ?)", (time.time() - 60,),
            )
            conn.commit()
            with patch("mcp_server.tools.get_market_regime.get_pulse_index_tickers", return_value={"UK10YG": "UK 10Y Gilt"}):
                body = self._regime(mcp_client)
        finally:
            conn.execute("DELETE FROM market_pulse_cache WHERE ticker = 'UK10YG'")
            conn.commit()
            conn.close()
        assert not any("UK10YG" in line for line in body["missing"])
        assert any("UK10YG" in line and "without a quote time" in line for line in body["expected"])

    @pytest.mark.parametrize("state,session", [("PRE", "pre"), ("POST", "post"), ("POSTPOST", "post")])
    def test_an_index_in_extended_hours_without_an_extended_price_is_expected(self, mcp_client, state, session):
        _pulse("ZZMRA", market_state=state)
        with patch("mcp_server.tools.get_market_regime.get_ticker_registry", return_value=[{"ticker": "ZZMRA", "asset_type": "Index"}]):
            body = self._regime(mcp_client)
        assert any("ZZMRA" in line and f"without a {session}-market price" in line for line in body["expected"])
        assert not any("ZZMRA" in line for line in body["missing"])

    @pytest.mark.parametrize("state", ["PREPRE", "REGULAR", "CLOSED"])
    def test_an_index_outside_extended_hours_has_no_extended_line(self, mcp_client, state):
        _pulse("ZZMRA", market_state=state)
        with patch("mcp_server.tools.get_market_regime.get_ticker_registry", return_value=[{"ticker": "ZZMRA", "asset_type": "Index"}]):
            body = self._regime(mcp_client)
        assert not any("ZZMRA" in line for line in body["expected"] + body["missing"])

    def test_a_tile_that_is_not_an_index_or_rate_has_no_extended_line(self, mcp_client):
        _pulse("ZZMRA", market_state="PRE")
        with patch("mcp_server.tools.get_market_regime.get_ticker_registry", return_value=[{"ticker": "ZZMRA", "asset_type": "Commodity"}]):
            body = self._regime(mcp_client)
        assert not any("ZZMRA" in line for line in body["expected"] + body["missing"])

    def test_tile_past_its_refresh_interval_makes_the_part_stale(self, mcp_client):
        _pulse("ZZMRA", updated=time.time() - 3600)
        with patch("markets.market_session_helpers.is_trading_session", return_value=True):
            part = self._regime(mcp_client)["data"]["market_pulse"]
        assert part["stale"] is True and part["tiles"][0]["stale"] is True

    def test_a_stale_market_pulse_tile_does_not_make_the_answer_behind(self, mcp_client):
        _seed_everything()
        _pulse("ZZMRA", updated=time.time() - 3600)
        with patch("macro.regime_engine.get_latest_fear_greed", return_value={"value": 61.0, "label": "Greed", "as_of": _day()}), \
             patch("markets.market_session_helpers.is_trading_session", return_value=True):
            body = self._regime(mcp_client)
        assert body["data"]["market_pulse"]["stale"] is True
        assert body["stale"] is False and body["freshness"]["status"] != "behind"

    def test_a_registry_ticker_without_a_quote_is_listed(self, mcp_client):
        _pulse("ZZMRA")
        body = self._regime(mcp_client)
        assert [t["ticker"] for t in body["data"]["market_pulse"]["tiles"]] == ["ZZMRA"]
        assert "Market Pulse ZZMRB: no cached quote" in body["missing"]

    def test_leaves_the_database_unchanged(self, mcp_client):
        _seed_everything()
        before = table_counts()
        self._regime(mcp_client)
        assert table_counts() == before


class TestSeasonalWindows:
    def _part(self, mcp_client):
        return tool_data(call(mcp_client, "get_market_regime"))["data"]["seasonal_windows"]

    def test_only_open_windows_are_listed_with_their_figures(self, mcp_client):
        open_card = seasonal_card(active=True, stats=seasonal_stat(), so_far=-0.0215)
        later = seasonal_card("sell_in_may", "Sell in May", "bearish", stats=seasonal_stat())
        with seasonal_data([open_card, later]):
            part = self._part(mcp_client)
        assert [(r["name"], r["status"]) for r in part["rows"]] == [("Santa Claus Rally", "active")]
        assert part["rows"][0]["so_far"] == -0.0215 and part["rows"][0]["hit_rate"] == 0.723
        assert part["as_of"] == "2026-12-14T03:10:00Z"

    def test_the_regime_asks_for_open_windows_only(self, mcp_client):
        with patch("mcp_server.seasonal.radar", return_value={"cards": [], "computed_at": None}) as radar, patch("mcp_server.seasonal.stored_stats", return_value={}):
            self._part(mcp_client)
        radar.assert_called_once_with(until_days=0)

    def test_a_too_few_years_window_has_no_hit_rates(self, mcp_client):
        with seasonal_data([seasonal_card(active=True, stats=seasonal_stat(badge="Too few years", years=3))]):
            row = self._part(mcp_client)["rows"][0]
        assert row["years"] == 3 and "hit_rate" not in row and "median_return" not in row

    def test_a_us_window_also_measured_on_the_ftse_carries_a_uk_block(self, mcp_client):
        stats = {("santa_claus_rally", "^FTSE"): seasonal_stat(hit_rate=0.6)}
        with seasonal_data([seasonal_card(active=True, stats=seasonal_stat())], stats):
            assert self._part(mcp_client)["rows"][0]["uk"]["index"] == "^FTSE"

    def test_missing_statistics_are_reported_unless_the_feature_is_pending(self, mcp_client):
        with seasonal_data([], computed_at=None), patch("mcp_server.seasonal.freshness.pending", return_value=None):
            body = tool_data(call(mcp_client, "get_market_regime"))
        assert "Seasonal window statistics have not been computed yet" in body["missing"]
        with seasonal_data([], computed_at=None), patch("mcp_server.seasonal.freshness.pending", return_value={"feature": "Seasonal Windows", "reason": "new", "next_update": None}):
            body = tool_data(call(mcp_client, "get_market_regime"))
        assert "Seasonal window statistics have not been computed yet" not in body["missing"]

    def test_the_seasonal_windows_part_does_not_move_the_envelope_as_of(self, mcp_client):
        _seed_everything()
        with seasonal_data([], computed_at="2031-01-01 00:00:00"):
            assert not tool_data(call(mcp_client, "get_market_regime"))["as_of"].startswith("2031")

    def test_the_units_are_in_the_description_which_stays_under_the_limit(self, mcp_client):
        assert "seasonal_windows" in tool_units(mcp_client, "get_market_regime")
        assert len(tool_description(mcp_client, "get_market_regime")) <= 4000
