"""get_dip_radar tool, the envelope's dip_radar block, get_alerts' DipRadar fields and the readers behind them."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from alerts import intraday_bottom_engine as engine_module
from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, USER_ACTIVATED_BY, alert_ticker, monitor_overview, scan_epoch
from constants import MCP_DIP_RADAR_SCAN_STALE_SECONDS
from db import mcp_keys as db_mcp_keys
from db import mcp_write_log as log
from db.database import get_connection
from mcp_server import envelope as envelope_module, keys

from .helpers import MCP_KEY, call, emptied_tables, tool_data

pytestmark = pytest.mark.restore_tables("mcp_api_keys")

_STAMP = "%Y-%m-%d %H:%M:%S"
_TABLES = ("intraday_monitors", "intraday_monitor_results", "alert_state", "stock_signals", "system_notifications")
NOW = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc)
LAST_SESSION = ("2026-12-01", datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc).timestamp())
CONFIG = {"MCP_DIP_RADAR_ENABLED": True, "MCP_WRITE_LIMITS": {"dip_radar_monitors": 5, "dip_radar_days": 10, "changes_per_day": 50, "adds_per_day": 20}}


def _utc(**delta):
    return (NOW - timedelta(**delta)).strftime(_STAMP)


def _monitor(ticker, owner, expire="2026-12-05", added="2026-12-01", active=1, armed=None, fired=None, currency="USD"):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO stock_signals (ticker, currency) VALUES (?, ?)", (ticker, currency))
        conn.execute("INSERT INTO intraday_monitors (ticker, date_added, expire_date, is_active, activated_by) VALUES (?, ?, ?, ?, ?)", (ticker, added, expire, active, owner))
        if armed is not None or fired:
            conn.execute("INSERT INTO alert_state (engine, ticker, armed, last_fired_utc, fire_count, state_date) VALUES ('dip_radar', ?, ?, ?, 1, '2026-12-02')", (ticker, 1 if armed else 0, fired))
        conn.commit()
    finally:
        conn.close()


def _scan(ticker, scan_ts="2026-12-02 09:55 EST", score=70, reasons=("deep sell-off",)):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO intraday_monitor_results (ticker, scan_ts, current_price, reversal_score, is_bottoming, reasons_json, rsi, bb_lower, vwap, vwap_lower, vwap_deviation, vol_climax) "
            "VALUES (?, ?, 10.5, ?, ?, ?, 21.5, 10.6, 11.0, 10.7, -0.5, 1)",
            (ticker, scan_ts, score, 1 if score >= 65 else 0, json.dumps(list(reasons))),
        )
        conn.commit()
    finally:
        conn.close()


def _start_row(ticker, change_id, active_before=False, status="executed", created=None, credential=("key", 7)):
    log.insert({
        "id": change_id, "kind": "dip_radar_start", "credential_kind": credential[0], "credential_id": credential[1], "ticker": ticker,
        "expected": "{}", "proposed": "{}", "summary": "s", "status": status, "created_at": created or _utc(hours=3), "expires_at": created or _utc(hours=3),
        "previous_state": json.dumps({"active": active_before, "expire_date": None, "activated_by": None}), "new_state": "{}",
    })


@pytest.fixture
def dip_tables():
    with emptied_tables(*_TABLES):
        yield


@pytest.fixture
def clock():
    with patch("mcp_server.tools.get_dip_radar._now", return_value=NOW.timestamp()), \
         patch("alerts.intraday_bottom_engine.datetime") as fake, \
         patch("mcp_server.tools.get_dip_radar._last_session", return_value=LAST_SESSION), \
         patch("mcp_server.tools.get_dip_radar.load_config", return_value=CONFIG):
        fake.now.return_value = NOW
        fake.strptime = datetime.strptime
        yield


@pytest.fixture
def market_shut():
    with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=False), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=False):
        yield


def _dip(mcp_client):
    return tool_data(call(mcp_client, "get_dip_radar"))


class TestGetDipRadar:
    def test_mcp_and_operator_monitors_with_scan_and_change_id(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, armed=True)
        _monitor("ZZDB", USER_ACTIVATED_BY, armed=False, fired=_utc(hours=1))
        _scan("ZZDA")
        _start_row("ZZDA", "STARTAAAAA")
        data = _dip(mcp_client)
        rows = {r["ticker"]: r for r in data["data"]["monitors"]}
        assert rows["ZZDA"]["started_by"] == "mcp" and rows["ZZDA"]["change_id"] == "STARTAAAAA" and rows["ZZDA"]["alert_armed"] is True
        assert rows["ZZDA"]["last_fired_at"] is None and rows["ZZDA"]["started"] == "2026-12-01" and rows["ZZDA"]["expires"] == "2026-12-05"
        assert rows["ZZDB"]["started_by"] == "operator" and rows["ZZDB"]["change_id"] is None and rows["ZZDB"]["alert_armed"] is False
        assert rows["ZZDB"]["last_fired_at"] == "2026-12-02T14:00:00Z" and rows["ZZDB"]["scan"] is None
        assert rows["ZZDA"]["scan"] == {
            "at": "2026-12-02T14:55:00Z", "price": 10.5, "score": 70, "bottoming": True, "reasons": ["deep sell-off"], "rsi": 21.5,
            "bb_lower": 10.6, "vwap": 11.0, "vwap_lower": 10.7, "vwap_deviation": -0.5, "vol_climax": True,
        }
        assert data["data"]["ended"] == [] and data["as_of"] == "2026-12-02T14:55:00Z"

    def test_limits_block(self, mcp_client, dip_tables, clock, market_shut):
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        _monitor("ZZDB", USER_ACTIVATED_BY)
        assert _dip(mcp_client)["data"]["limits"] == {"mcp_may_start": True, "mcp_monitors_max": 5, "mcp_monitors_running": 1, "days_max": 10}

    def test_a_read_only_credential_may_not_start_monitors_although_the_switch_is_on(self, mcp_client, dip_tables, clock, market_shut):
        assert _dip(mcp_client)["data"]["limits"]["mcp_may_start"] is False

    def test_the_switch_off_wins_over_a_writing_credential(self, mcp_client, dip_tables, clock, market_shut):
        db_mcp_keys.set_key_write_allowed(keys.match(MCP_KEY), True)
        with patch("mcp_server.tools.get_dip_radar.load_config", return_value={**CONFIG, "MCP_DIP_RADAR_ENABLED": False}):
            assert _dip(mcp_client)["data"]["limits"]["mcp_may_start"] is False

    def test_each_credential_sees_its_own_permission(self, mcp_client, dip_tables, clock, market_shut):
        writer = keys.create_key("Second key")
        db_mcp_keys.set_key_write_allowed(writer["id"], True)
        assert tool_data(call(mcp_client, "get_dip_radar", key=writer["key"]))["data"]["limits"]["mcp_may_start"] is True
        assert _dip(mcp_client)["data"]["limits"]["mcp_may_start"] is False

    def test_ended_lists_only_recent_mcp_monitors(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, expire="2026-12-01", active=0)
        _monitor("ZZDB", MCP_ACTIVATED_BY, expire="2026-11-20", active=0, armed=False, fired=_utc(days=1))
        _monitor("ZZDC", MCP_ACTIVATED_BY, expire="2026-11-20", active=0)
        _monitor("ZZDD", USER_ACTIVATED_BY, expire="2026-12-01", active=0)
        data = _dip(mcp_client)["data"]
        assert data["monitors"] == [] and sorted(r["ticker"] for r in data["ended"]) == ["ZZDA", "ZZDB"]

    def test_no_monitors_is_empty_without_as_of(self, mcp_client, dip_tables, clock, market_shut):
        data = _dip(mcp_client)
        assert data["data"]["monitors"] == [] and data["data"]["ended"] == [] and data["as_of"] is None and data["stale"] is False

    def test_currency_comes_from_stock_signals(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA.L", MCP_ACTIVATED_BY, currency="GBp")
        _scan("ZZDA.L", "2026-12-02 14:55 GMT")
        row = _dip(mcp_client)["data"]["monitors"][0]
        assert row["currency"] == "GBp" and row["scan"]["at"] == "2026-12-02T14:55:00Z"

    def test_old_scan_is_behind_only_while_the_market_is_open(self, mcp_client, dip_tables, clock):
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        _scan("ZZDA", "2026-12-02 09:30 EST")
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=True), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=True):
            data = _dip(mcp_client)
        assert data["freshness"]["status"] == "behind" and "ZZDA" in data["freshness"]["reason"] and data["stale"] is True
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=False), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=False):
            assert _dip(mcp_client)["stale"] is False

    def test_fresh_scan_is_not_behind_while_open(self, mcp_client, dip_tables, clock):
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        _scan("ZZDA", "2026-12-02 09:58 EST")
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=True), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=True):
            data = _dip(mcp_client)
        assert data["stale"] is False and data["missing"] == [] and MCP_DIP_RADAR_SCAN_STALE_SECONDS == 900

    def test_scan_of_the_last_session_is_current_before_the_regular_session_opens(self, mcp_client, dip_tables, clock):
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        _scan("ZZDA", "2026-12-01 15:58 EST")

        def pre_market(exchange, include_premarket=False):
            return include_premarket

        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", side_effect=pre_market), patch("mcp_server.tools.get_dip_radar.is_quote_settled", side_effect=pre_market):
            data = _dip(mcp_client)
        assert data["stale"] is False and data["freshness"]["status"] != "behind" and data["missing"] == []

    def test_scan_of_the_last_session_is_behind_during_the_regular_session(self, mcp_client, dip_tables, clock):
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        _scan("ZZDA", "2026-12-01 15:58 EST")
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=True), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=True):
            data = _dip(mcp_client)
        assert data["freshness"]["status"] == "behind" and "ZZDA" in data["freshness"]["reason"]

    def test_missing_line_only_for_an_unscanned_monitor_on_an_open_market(self, mcp_client, dip_tables, clock):
        _monitor("ZZDA", MCP_ACTIVATED_BY)
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=True), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=True):
            data = _dip(mcp_client)
        assert data["incomplete"] is True and "ZZDA" in data["missing"][0] and data["stale"] is False
        with patch("mcp_server.tools.get_dip_radar.is_exchange_open", return_value=False), patch("mcp_server.tools.get_dip_radar.is_quote_settled", return_value=False):
            assert _dip(mcp_client)["missing"] == []


class TestLastSessionScanBehind:
    def test_scan_cut_short_of_the_close_by_a_monitor_running_all_session_is_behind(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-11-30")
        _scan("ZZDA", "2026-12-01 14:35 EST")
        data = _dip(mcp_client)
        assert data["stale"] is True and data["freshness"]["status"] == "behind"
        assert "ZZDA" in data["freshness"]["reason"] and "last close" in data["freshness"]["reason"]

    def test_scan_at_the_close_is_not_behind(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-11-30")
        _scan("ZZDA", "2026-12-01 15:58 EST")
        data = _dip(mcp_client)
        assert data["stale"] is False and data["freshness"]["status"] != "behind"

    def test_monitor_added_on_the_session_day_with_an_early_scan_of_that_day_is_behind(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-12-01")
        _scan("ZZDA", "2026-12-01 14:35 EST")
        data = _dip(mcp_client)
        assert data["stale"] is True and "ZZDA" in data["freshness"]["reason"]

    def test_monitor_restarted_after_the_close_keeps_an_older_scan_without_being_behind(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-12-01")
        _scan("ZZDA", "2026-11-20 15:58 EST")
        assert _dip(mcp_client)["stale"] is False

    def test_unscanned_monitor_is_missing_only_when_it_ran_the_whole_session(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-11-30")
        _monitor("ZZDB", MCP_ACTIVATED_BY, added="2026-12-01")
        data = _dip(mcp_client)
        lines = [m for m in data["missing"] if "ZZDA" in m]
        assert len(lines) == 1 and "2026-12-01" in lines[0]
        assert not any("ZZDB" in m for m in data["missing"])

    def test_no_known_last_session_is_not_behind(self, mcp_client, dip_tables, clock, market_shut):
        _monitor("ZZDA", MCP_ACTIVATED_BY, added="2026-11-30")
        _scan("ZZDA", "2026-12-01 14:35 EST")
        with patch("mcp_server.tools.get_dip_radar._last_session", return_value=None):
            data = _dip(mcp_client)
        assert data["stale"] is False and data["missing"] == []


class TestLastSession:
    def test_nyse_close_in_utc(self):
        from datetime import date

        from mcp_server.tools import get_dip_radar as tool

        with patch("time_engine.session_neighbours", return_value={"last_session": date(2026, 12, 4)}):
            assert tool._last_session("AAPL", "USD") == ("2026-12-04", datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc).timestamp())

    def test_lse_close_less_the_quote_delay(self):
        from datetime import date

        from mcp_server.tools import get_dip_radar as tool

        with patch("time_engine.session_neighbours", return_value={"last_session": date(2026, 12, 4)}):
            assert tool._last_session("VOD.L", "GBp") == ("2026-12-04", datetime(2026, 12, 4, 16, 15, tzinfo=timezone.utc).timestamp())

    def test_none_without_a_last_session(self):
        from mcp_server.tools import get_dip_radar as tool

        with patch("time_engine.session_neighbours", return_value={"last_session": None}):
            assert tool._last_session("AAPL", "USD") is None


class TestScanEpoch:
    def test_us_winter_time_is_converted_to_utc(self):
        assert scan_epoch("AAPL", "USD", "2026-12-02 09:55 EST") == datetime(2026, 12, 2, 14, 55, tzinfo=timezone.utc).timestamp()

    def test_london_summer_time_is_converted_to_utc(self):
        assert scan_epoch("VOD.L", "GBp", "2026-07-01 10:00 BST") == datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc).timestamp()

    @pytest.mark.parametrize("text", [None, "", "garbage", "2026-12-02 14:55:00+00:00", "2026-13-40 99:99 EST"])
    def test_unparsable_is_none(self, text):
        assert scan_epoch("AAPL", "USD", text) is None


class TestMonitorOverview:
    def test_active_monitors_and_recent_mcp_ones_only(self, dip_tables):
        today = datetime.now(timezone.utc).date()
        since = (today - timedelta(days=2)).isoformat()
        _monitor("ZZOA", USER_ACTIVATED_BY, expire=today.isoformat())
        _monitor("ZZOB", USER_ACTIVATED_BY, expire=today.isoformat(), active=0)
        _monitor("ZZOC", MCP_ACTIVATED_BY, expire=(today - timedelta(days=1)).isoformat())
        _monitor("ZZOD", MCP_ACTIVATED_BY, expire=(today - timedelta(days=9)).isoformat())
        by_ticker = {m["ticker"]: m for m in monitor_overview(since)}
        assert set(by_ticker) == {"ZZOA", "ZZOC"} and by_ticker["ZZOA"]["is_active"] is True and by_ticker["ZZOC"]["is_active"] is False

    def test_an_expired_monitor_still_marked_active_is_not_active(self, dip_tables):
        _monitor("ZZOA", MCP_ACTIVATED_BY, expire="2000-01-01")
        assert monitor_overview("2000-01-01")[0]["is_active"] is False


class TestDipRadarStart:
    def test_newest_fresh_start_not_extension_or_failed(self, dip_tables):
        _start_row("ZZST", "OLDSTARTAA", created=_utc(days=2), credential=("key", 3))
        _start_row("ZZST", "EXTENDAAAA", active_before=True, created=_utc(days=1))
        _start_row("ZZST", "FAILEDAAAA", status="failed", created=_utc(hours=5))
        found = log.dip_radar_start("ZZST", NOW.strftime(_STAMP))
        assert found == {"id": "OLDSTARTAA", "credential_kind": "key", "credential_id": 3}

    def test_start_after_the_cut_off_is_ignored_and_undone_counts(self, dip_tables):
        _start_row("ZZST", "LATERSTART", created=_utc(hours=1))
        _start_row("ZZST", "UNDONESTAR", status="undone", created=_utc(hours=5))
        assert log.dip_radar_start("ZZST", _utc(hours=2))["id"] == "UNDONESTAR"
        assert log.dip_radar_start("ZZNONE", NOW.strftime(_STAMP)) is None


class TestEnvelopeBlock:
    def test_lists_running_and_recently_fired_mcp_monitors_only(self, dip_tables):
        today = datetime.now(timezone.utc).date()
        fired = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime(_STAMP)
        _monitor("ZZEA", MCP_ACTIVATED_BY, expire=(today + timedelta(days=3)).isoformat())
        _scan("ZZEA", score=40)
        _monitor("ZZEB", MCP_ACTIVATED_BY, expire=(today - timedelta(days=1)).isoformat(), active=0, armed=False, fired=fired)
        _monitor("ZZEC", MCP_ACTIVATED_BY, expire=(today - timedelta(days=1)).isoformat(), active=0)
        _monitor("ZZED", USER_ACTIVATED_BY, expire=(today + timedelta(days=3)).isoformat())
        block = {b["ticker"]: b for b in envelope_module._dip_radar_block()}
        assert set(block) == {"ZZEA", "ZZEB"}
        assert block["ZZEA"]["score"] == 40 and block["ZZEA"]["fired_at"] is None and block["ZZEA"]["expires"] == (today + timedelta(days=3)).isoformat()
        assert block["ZZEB"]["fired_at"].endswith("Z") and block["ZZEB"]["score"] is None

    def test_empty_list_when_none(self, dip_tables):
        assert envelope_module._dip_radar_block() == []

    def test_read_failure_gives_null_and_never_fails_the_tool(self, mcp_client, dip_tables):
        with patch("alerts.intraday_bottom_engine.monitor_overview", side_effect=RuntimeError("db down")):
            body = tool_data(call(mcp_client, "get_watchlist"))
        assert body["dip_radar"] is None and "data" in body

    def test_every_tool_response_carries_the_block(self, mcp_client, dip_tables):
        assert tool_data(call(mcp_client, "get_watchlist"))["dip_radar"] == []


class TestGetAlertsDipRadarFields:
    def _notify(self, text, message_type="DipRadar"):
        # get_alerts looks back from the real clock, so the alert is dated a minute ago rather than from the pinned NOW.
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime(_STAMP)
        conn = get_connection()
        try:
            conn.execute("INSERT INTO system_notifications (timestamp, message_type, message_text, status) VALUES (?, ?, ?, 'sent')", (stamp, message_type, text))
            conn.commit()
        finally:
            conn.close()

    def _rows(self, mcp_client):
        return {r["text"]: r for r in tool_data(call(mcp_client, "get_alerts", {"days": 1}))["data"]["notifications"]["rows"]}

    def test_mcp_alert_carries_ticker_and_start_change_id_operator_alert_none(self, mcp_client, dip_tables):
        _start_row("ZZAL", "ALERTSTART", created=_utc(hours=4))
        self._notify("🎯 Dip Radar | ZZAL @ 10.5 | Score: 70/100 | MCP monitor (key #7 (Desk)) — deep")
        self._notify("🎯 Dip Radar | ZZOP @ 5 | Score: 66/100 — deep")
        self._notify("Plain Earnings text", "Earnings")
        self._notify("🎯 Dip Radar | not parsable", "DipRadar")
        rows = self._rows(mcp_client)
        mcp = rows["🎯 Dip Radar | ZZAL @ 10.5 | Score: 70/100 | MCP monitor (key #7 (Desk)) — deep"]
        assert mcp["ticker"] == "ZZAL" and mcp["monitor"] == {"started_by": "mcp", "change_id": "ALERTSTART"}
        operator = rows["🎯 Dip Radar | ZZOP @ 5 | Score: 66/100 — deep"]
        assert operator["ticker"] == "ZZOP" and operator["monitor"] == {"started_by": "operator", "change_id": None}
        assert "ticker" not in rows["Plain Earnings text"] and "monitor" not in rows["Plain Earnings text"]
        assert "ticker" not in rows["🎯 Dip Radar | not parsable"]


class TestAlertTicker:
    def test_parses_the_fixed_formats(self):
        assert alert_ticker("🎯 Dip Radar | BRK-B @ 1 | Score: 70/100 — x") == ("BRK-B", "operator")
        assert alert_ticker("🎯 Dip Radar | VOD.L @ 1 | Score: 70/100 | MCP monitor — x") == ("VOD.L", "mcp")

    @pytest.mark.parametrize("text", [None, "", "Dip Radar | X @ 1", "🎯 Dip Radar | no at sign here"])
    def test_other_text_is_none(self, text):
        assert alert_ticker(text) is None
