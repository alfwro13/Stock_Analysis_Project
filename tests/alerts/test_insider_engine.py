"""
Covers:
  run_insider_alert()          — config loading, ticker filters, alert dispatch, guard paths
  presence ledger (Rule 19)    — one alert per trade, no re-fire on later runs or day rollover
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from alerts import insider_engine
from alerts.insider_engine import ENGINE, run_insider_alert, trade_key
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection
from scheduling.scheduler_manifest import JOB_GRAPH

pytestmark = [
    pytest.mark.restore_tables("insider_transactions", "alert_state", "fundamentals_snapshots", "stock_signals", "system_notifications",
                               "data_source_call_log", "data_source_call_stats"),
    pytest.mark.usefixtures("offline_yahoo"),
]

YAHOO_FETCH = "data_sources.yahoo_engine.yahoo_engine.get_insider_transactions"
NOW = datetime.now(timezone.utc)


def _day(days_ago):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


def _insider_df(days_ago=1, action="Purchase", value=100_000, shares=500, insider="Jane Doe"):
    """Minimal yfinance insider_transactions frame."""
    return pd.DataFrame([{
        "Start Date": _day(days_ago),
        "Text": action,
        "Value": f"${value:,}",
        "Shares": f"{shares:,}",
        "Insider": insider,
        "Position": "CEO",
    }])


def _cfg(min_value=50_000, days_back=7, portfolio=True, watchlist=False):
    return {"NOTIFICATIONS": {"INSIDER_TRADING": {
        "ENABLED_PORTFOLIO": portfolio, "ENABLED_WATCHLIST": watchlist,
        "MIN_VALUE": min_value, "DAYS_BACK": days_back,
    }}}


def _holdings(*tickers):
    return patch("accounts.accounts_engine.get_combined_holdings", return_value={t: {"ticker": t} for t in tickers})


def _run(cfg=None, tickers=("AAPL",), frame=None, finviz_enabled=False):
    """One run_insider_alert() with Yahoo answering `frame`; returns (ok, message, captured notify messages)."""
    sent = []
    with patch("alerts.insider_engine.load_config", return_value=cfg or _cfg()), _holdings(*tickers), \
         patch("data_sources.insider.finviz.limits", return_value={"enabled": finviz_enabled}), \
         patch("alerts.insider_engine.notify", side_effect=lambda kind, typ, msg, *a, **k: sent.append((kind, typ, msg))), \
         patch(YAHOO_FETCH, return_value=frame):
        ok, msg = run_insider_alert()
    return ok, msg, sent


def _seed_signal(ticker, name, score, atr_stop, price):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, company_name, composite_score, atr_stop_loss, current_price) VALUES (?, ?, ?, ?, ?)",
            (ticker, name, score, atr_stop, price))
        conn.commit()
    finally:
        conn.close()


def _ledger():
    conn = get_connection()
    try:
        return {r["ticker"]: dict(r) for r in conn.execute("SELECT * FROM alert_state WHERE engine = ?", (ENGINE,)).fetchall()}
    finally:
        conn.close()


class TestWatchlistSourcedFromDb:

    def test_enabled_watchlist_uses_get_watchlist_tickers(self):
        with patch("alerts.insider_engine.load_config", return_value=_cfg(portfolio=False, watchlist=True)), \
             patch("db.database.get_watchlist_tickers", return_value=["AAPL"]) as mock_wl, \
             patch("alerts.insider_engine.recent_trades", return_value=None):
            run_insider_alert()
        mock_wl.assert_called_once()


class TestRunInsiderAlertGuards:

    def test_both_toggles_disabled_returns_skipped(self):
        ok, msg, sent = _run(_cfg(portfolio=False, watchlist=False))
        assert ok is True
        assert "skipped" in msg.lower()
        assert sent == []

    def test_no_valid_tickers_returns_early(self):
        with patch("alerts.insider_engine.load_config", return_value=_cfg()), \
             patch("accounts.accounts_engine.get_combined_holdings", return_value={}):
            ok, msg = run_insider_alert()
        assert ok is True
        assert "no valid" in msg.lower()

    @pytest.mark.parametrize("tickers", [
        ("0P0000ABC", "0P9999XYZ"),
        ("ES=F", "NQ=F"),
        ("GBP=X", "EUR=X"),
        ("^GSPC", "^FTSE"),
        ("GBP", "USD"),
    ])
    def test_non_equity_tickers_excluded(self, tickers):
        cfg = _cfg()
        cfg["IGNORED_TICKERS"] = ["GBP", "USD"]
        with patch("alerts.insider_engine.recent_trades") as recent:
            ok, msg, sent = _run(cfg, tickers=tickers)
        assert ok is True
        assert "no valid" in msg.lower()
        recent.assert_not_called()

    def test_non_equity_quote_type_excluded(self):
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, quote_type) VALUES ('ZZETF', 'ETF')")
            conn.commit()
        finally:
            conn.close()
        ok, msg, _ = _run(tickers=("ZZETF",), frame=_insider_df())
        assert "no valid" in msg.lower()

    def test_fatal_config_error_returns_false(self):
        with patch("alerts.insider_engine.load_config", side_effect=RuntimeError("config missing")):
            ok, msg = run_insider_alert()
        assert ok is False
        assert "crash" in msg.lower()


class TestRunInsiderAlertFiltering:

    def test_old_transaction_skipped(self):
        ok, msg, sent = _run(_cfg(days_back=7), frame=_insider_df(days_ago=30, value=200_000))
        assert ok is True and sent == []

    @pytest.mark.parametrize("action", ["Sale at price 10.00 per share.", "Proposed Sale", "Conversion of Exercise of derivative security"])
    def test_non_buy_transactions_never_alert(self, action):
        ok, msg, sent = _run(frame=_insider_df(action=action, value=500_000))
        assert sent == [] and _ledger() == {}

    def test_value_below_min_skipped(self):
        ok, msg, sent = _run(_cfg(min_value=100_000), frame=_insider_df(value=10_000))
        assert sent == []

    def test_value_equal_to_min_alerts(self):
        ok, msg, sent = _run(_cfg(min_value=100_000), frame=_insider_df(value=100_000))
        assert len(sent) == 1

    def test_qualifying_buy_notifies_once_with_count(self):
        ok, msg, sent = _run(frame=_insider_df(value=200_000, shares=1000))
        assert ok is True
        assert len(sent) == 1
        kind, typ, text = sent[0]
        assert (kind, typ) == ("insider_alert", "Insider")
        assert "AAPL" in text and "Bought 1,000 shares" in text
        assert "1 alerts" in msg

    def test_real_notify_writes_in_app_row(self):
        cfg = _cfg()
        with patch("alerts.insider_engine.load_config", return_value=cfg), _holdings("AAPL"), \
             patch("data_sources.insider.finviz.limits", return_value={"enabled": False}), \
             patch("notifications.notification_engine.load_config", return_value=cfg), \
             patch("notifications.notification_engine.nextcloud_talk.send_text_message", return_value=False), \
             patch(YAHOO_FETCH, return_value=_insider_df(value=200_000)):
            run_insider_alert()
        conn = get_connection()
        try:
            rows = conn.execute("SELECT message_type, message_text FROM system_notifications WHERE message_type = 'Insider'").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1 and "AAPL" in rows[0]["message_text"]

    def test_empty_frame_skips_ticker(self):
        ok, msg, sent = _run(frame=pd.DataFrame())
        assert ok is True and sent == []

    def test_failed_yahoo_skips_ticker(self):
        ok, msg, sent = _run(frame=None)
        assert ok is True and sent == []

    def test_ticker_exception_continues_to_next_ticker(self):
        """A per-ticker failure must not abort the run: the second ticker is still evaluated."""
        def recent(ticker, since):
            if ticker == "BADFEED":
                raise RuntimeError("API down")
            return "yahoo", [{"trade_date": _day(1), "insider": "A B", "txn_type": "Buy", "shares": 10.0, "relationship": "CEO",
                              "price": None, "value": 200_000.0, "filing_url": None}]
        sent = []
        with patch("alerts.insider_engine.load_config", return_value=_cfg()), _holdings("BADFEED", "GOOD"), \
             patch("alerts.insider_engine.recent_trades", side_effect=recent), \
             patch("alerts.insider_engine.notify", side_effect=lambda *a, **k: sent.append(a)):
            ok, _ = run_insider_alert()
        assert ok is True and len(sent) == 1 and "GOOD" in sent[0][2]

    def test_engine_has_no_direct_yahoo_or_frame_dependency(self):
        assert not hasattr(insider_engine, "yahoo_engine") and not hasattr(insider_engine, "pd")


class TestPresenceLedger:
    """Rule 19: a trade alerts once; later runs only refresh state_date, also across a calendar-day rollover."""

    def test_first_run_alerts_each_trade_once(self):
        frame = pd.concat([_insider_df(insider="Jane Doe", shares=500), _insider_df(insider="John Roe", shares=900)])
        ok, msg, sent = _run(frame=frame)
        assert len(sent) == 2
        assert len(_ledger()) == 2

    def test_second_run_alerts_nothing_and_refreshes_state_date(self):
        frame = _insider_df()
        _run(frame=frame)
        key = next(iter(_ledger()))
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2000-01-01' WHERE engine = ? AND ticker = ?", (ENGINE, key))
            conn.commit()
        finally:
            conn.close()
        ok, msg, sent = _run(frame=frame)
        assert sent == []
        assert _ledger()[key]["state_date"] == store.utc_stamp(datetime.now(timezone.utc))[:10]

    def test_day_rollover_does_not_refire(self):
        frame = _insider_df()
        _run(frame=frame)
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = ?, last_fired_utc = ? WHERE engine = ?",
                         (_day(1), store.utc_stamp(NOW - timedelta(days=1)), ENGINE))
            conn.commit()
        finally:
            conn.close()
        ok, msg, sent = _run(frame=frame)
        assert sent == []
        assert len(_ledger()) == 1

    def test_failed_fetch_refreshes_state_date_of_the_tickers_ledger_rows(self):
        _run(frame=_insider_df())
        key = next(iter(_ledger()))
        conn = get_connection()
        try:
            conn.execute("UPDATE alert_state SET state_date = '2000-01-01' WHERE engine = ? AND ticker = ?", (ENGINE, key))
            conn.commit()
        finally:
            conn.close()
        ok, msg, sent = _run(frame=None)
        assert sent == []
        assert _ledger()[key]["state_date"] == store.utc_stamp(datetime.now(timezone.utc))[:10]

    def test_new_trade_alerts_beside_ledgered_one(self):
        _run(frame=_insider_df(shares=500))
        ok, msg, sent = _run(frame=pd.concat([_insider_df(shares=500), _insider_df(shares=700)]))
        assert len(sent) == 1 and "700" in sent[0][2]
        assert len(_ledger()) == 2

    def test_trade_key_is_case_and_space_insensitive(self):
        a = trade_key("AAPL", {"trade_date": "2026-01-02", "insider": "Jane  DOE", "shares": 500.0})
        b = trade_key("AAPL", {"trade_date": "2026-01-02", "insider": "jane doe", "shares": 500.0})
        assert a == b == "AAPL:2026-01-02:jane doe:500"

    def test_below_min_trade_not_ledgered(self):
        _run(_cfg(min_value=100_000), frame=_insider_df(value=10_000))
        assert _ledger() == {}


class TestFinvizTradesAndMessage:

    def _seed_finviz_page(self, ticker="AAPL"):
        stamp = store.utc_stamp(NOW)
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO fundamentals_snapshots (ticker, source, as_of_date, payload_json, payload_hash, fetched_at, last_seen_at) "
                "VALUES (?, 'finviz', ?, '{}', 'h', ?, ?)", (ticker, _day(0), stamp, stamp))
            conn.commit()
        finally:
            conn.close()
        stores.save_insider_trades(ticker, "finviz", stamp, [(_day(1), "Finviz Person", "Buy", 1000.0, "CFO", 12.5, 12_500_000.0, None, None, "https://example.com/filing")])

    def test_finviz_row_used_and_message_has_price_and_filing(self):
        self._seed_finviz_page()
        ok, msg, sent = _run(frame=None, finviz_enabled=True)
        assert len(sent) == 1
        text = sent[0][2]
        assert "Price: $12.50" in text and "Filing: https://example.com/filing" in text
        assert "Finviz Person (CFO)" in text

    def test_yahoo_row_without_url_has_no_filing_line(self):
        ok, msg, sent = _run(frame=_insider_df(action="Purchase at price 20.00 per share."))
        text = sent[0][2]
        assert "Price: $20.00" in text and "Filing:" not in text

    def test_price_line_absent_when_price_unknown(self):
        ok, msg, sent = _run(frame=_insider_df(action="Purchase"))
        assert "Price:" not in sent[0][2]


class TestQuantamentalAlignment:

    def test_high_score_adds_alignment_banner(self):
        _seed_signal("AAPL", "Apple Inc.", 75.0, 100.0, 150.0)
        ok, msg, sent = _run(frame=_insider_df(value=200_000))
        assert "QUANTAMENTAL" in sent[0][2] and "Apple Inc." in sent[0][2]

    def test_low_score_no_alignment_banner(self):
        _seed_signal("AAPL", "Apple Inc.", 30.0, 100.0, 200.0)
        ok, msg, sent = _run(frame=_insider_df(value=200_000))
        assert "QUANTAMENTAL" not in sent[0][2]

    def test_dip_zone_adds_alignment_banner(self):
        _seed_signal("AAPL", "Apple Inc.", 30.0, 100.0, 108.0)
        ok, msg, sent = _run(frame=_insider_df(value=200_000))
        assert "Institutional Pullback" in sent[0][2]


class TestUtcCutoff:

    def test_todays_transaction_included(self):
        ok, msg, sent = _run(_cfg(min_value=1), frame=_insider_df(days_ago=0, value=5_000))
        assert len(sent) == 1


class TestManifest:

    def test_job_graph_entry(self):
        entry = JOB_GRAPH["insider_alert_job"]
        assert entry["produces"] == ["insider_transactions"]
        assert set(entry["consumes"]) == {"data_source_stores", "portfolio", "watchlist_items", "yahoo_price_data"}


def test_a_london_alert_shows_the_trade_in_dollars_and_the_quote_in_pounds():
    trade = {"trade_date": "2026-12-01", "insider": "Jane Doe", "relationship": "CEO", "shares": 1000.0, "price": 1.35, "value": 1350.0}
    text = insider_engine._message("ZZ.L", trade, {"composite_score": 30.0, "atr_stop_loss": 100.0, "current_price": 108.0, "currency": "GBp"})
    assert "Price (£1.08)" in text and "Floor (£1.00)" in text
    assert "Value: US$1,350.00" in text and "Price: US$1.35" in text


def test_a_dollar_quoted_share_keeps_the_plain_dollar_sign():
    trade = {"trade_date": "2026-12-01", "insider": "Jane Doe", "relationship": "CEO", "shares": 1000.0, "price": 1.35, "value": 1350.0}
    text = insider_engine._message("ZZZ", trade, {"currency": "USD"})
    assert "Value: $1,350.00" in text and "Price: $1.35" in text
