"""
Covers:
  • Scoring functions — known metric values → expected point totals
  • _flag_from_score() — threshold boundary conditions
  • _record_history() + _backfill_outcomes() — DB round-trip
  • run_bubble_scan() — full pipeline with mocked data sources
  • API endpoints: GET/POST /api/bubble-radar/*
"""

from datetime import date, datetime, timezone, timedelta
from unittest.mock import patch, MagicMock

import json

import pytest

from db import database as db
from data_sources import provenance
from data_sources.types import Dataset, Fetched
from risk.bubble_radar_engine import (
    _in_one_currency,
    _score_sma_ext,
    _score_rsi,
    _score_ps,
    _score_peg,
    _score_fcf_yield_gap,
    _score_iv_skew,
    _score_spy_rsp,
    _flag_from_score,
    _get_fundamentals,
    _get_real_yield,
    _record_history,
    _backfill_outcomes,
    _compute_iv_skew,
    get_bubble_radar_data,
    get_bubble_ticker_detail,
    get_bubble_radar_history,
    run_bubble_scan,
    flag_label,
)

pytestmark = pytest.mark.restore_tables("scheduler_run_history", "scheduler_run_log")


# ── Scoring functions ────────────────────────────────────────────────────────

class TestScoreSmaExt:
    def test_none_returns_zero(self):
        assert _score_sma_ext(None) == 0

    def test_below_15_returns_zero(self):
        assert _score_sma_ext(10.0) == 0
        assert _score_sma_ext(0.0) == 0

    def test_15_to_25_returns_5(self):
        assert _score_sma_ext(20.0) == 5

    def test_25_to_40_returns_12(self):
        assert _score_sma_ext(30.0) == 12

    def test_40_to_60_returns_20(self):
        assert _score_sma_ext(50.0) == 20

    def test_above_60_returns_25(self):
        assert _score_sma_ext(65.0) == 25

    def test_negative_returns_zero(self):
        assert _score_sma_ext(-10.0) == 0


class TestScoreRsi:
    def test_none_returns_zero(self):
        assert _score_rsi(None) == 0

    def test_below_60_returns_zero(self):
        assert _score_rsi(55.0) == 0

    def test_60_to_65_returns_5(self):
        assert _score_rsi(62.0) == 5

    def test_65_to_70_returns_10(self):
        assert _score_rsi(67.0) == 10

    def test_70_to_75_returns_15(self):
        assert _score_rsi(72.0) == 15

    def test_above_75_returns_20(self):
        assert _score_rsi(78.0) == 20


class TestScorePs:
    def test_none_returns_zero(self):
        assert _score_ps(None) == 0

    def test_below_5_returns_zero(self):
        assert _score_ps(3.0) == 0

    def test_5_to_10_returns_5(self):
        assert _score_ps(7.5) == 5

    def test_10_to_20_returns_10(self):
        assert _score_ps(15.0) == 10

    def test_above_20_returns_15(self):
        assert _score_ps(25.0) == 15


class TestScorePeg:
    @pytest.mark.parametrize("peg, expected", [
        (None, 0), (0.0, 0), (-1.0, 0), (1.0, 0), (1.01, 5), (1.5, 5), (1.51, 10), (2.0, 10), (2.5, 10), (2.6, 15), (4.5, 15),
    ])
    def test_tiers_follow_the_peter_lynch_cut_offs(self, peg, expected):
        assert _score_peg(peg) == expected


# ── Score sum integration ────────────────────────────────────────────────────

def test_max_score_does_not_exceed_100():
    total = (
        _score_sma_ext(99.0)
        + _score_rsi(99.0)
        + _score_ps(99.0)
        + _score_peg(99.0)
        + _score_fcf_yield_gap(-50.0, 5.0)
        + _score_iv_skew(2.0)
        + _score_spy_rsp(15.0)
    )
    assert total == 100, f"Expected max 100, got {total}"


def test_all_none_metrics_gives_zero_score():
    total = (
        _score_sma_ext(None)
        + _score_rsi(None)
        + _score_ps(None)
        + _score_peg(None)
        + _score_fcf_yield_gap(None, None)
        + _score_iv_skew(None)
        + _score_spy_rsp(None)
    )
    assert total == 0


# ── DB round-trips ────────────────────────────────────────────────────────────

@pytest.fixture()
def conn():
    c = db.get_connection()
    yield c
    c.close()


def test_record_history_inserts_row(conn):
    scan_date = "2026-01-10"
    _record_history("TSTBBL", scan_date, "bubble", 100.0, conn)
    conn.commit()
    row = conn.execute(
        "SELECT * FROM bubble_radar_history WHERE ticker='TSTBBL' AND flagged_date=?", (scan_date,)
    ).fetchone()
    assert row is not None
    assert row["flag_level"] == "bubble"
    assert row["price_at_flag"] == pytest.approx(100.0)
    conn.execute("DELETE FROM bubble_radar_history WHERE ticker='TSTBBL'")
    conn.commit()


def test_record_history_is_idempotent(conn):
    scan_date = "2026-01-11"
    _record_history("TSTBBL2", scan_date, "watch", 50.0, conn)
    _record_history("TSTBBL2", scan_date, "bubble", 55.0, conn)
    conn.commit()
    rows = conn.execute(
        "SELECT * FROM bubble_radar_history WHERE ticker='TSTBBL2' AND flagged_date=?", (scan_date,)
    ).fetchall()
    assert len(rows) == 1, "INSERT OR IGNORE should keep only the first row"
    conn.execute("DELETE FROM bubble_radar_history WHERE ticker='TSTBBL2'")
    conn.commit()


def test_backfill_outcomes_fills_correct(conn):
    flagged_date = (datetime.now(timezone.utc) - timedelta(weeks=5)).strftime("%Y-%m-%d")
    price_at_flag = 200.0
    conn.execute(
        "INSERT OR IGNORE INTO bubble_radar_history (ticker, flagged_date, flag_level, price_at_flag) VALUES (?,?,?,?)",
        ("TSTBCK", flagged_date, "bubble", price_at_flag),
    )
    target_date = (datetime.now(timezone.utc) - timedelta(weeks=1)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT OR IGNORE INTO quant_signals (ticker, date, close_price) VALUES (?,?,?)",
        ("TSTBCK", target_date, 180.0),
    )
    conn.commit()
    _backfill_outcomes(conn)
    conn.commit()
    row = conn.execute(
        "SELECT * FROM bubble_radar_history WHERE ticker='TSTBCK'"
    ).fetchone()
    assert row["price_4w"] == pytest.approx(180.0)
    assert row["outcome_4w"] == "correct"
    conn.execute("DELETE FROM bubble_radar_history WHERE ticker='TSTBCK'")
    conn.execute("DELETE FROM quant_signals WHERE ticker='TSTBCK'")
    conn.commit()


@pytest.mark.restore_tables("bubble_radar_history", "quant_signals")
@pytest.mark.parametrize("closes_days_before_the_flag", [0, 2])
def test_backfill_outcomes_measures_across_a_split_on_the_flags_scale(conn, closes_days_before_the_flag):
    """A 2:1 split halved the stored closes after the flag: 200 then reads 100, and a rise to 110 is 220 on the flag's scale."""
    flagged = datetime.now(timezone.utc) - timedelta(weeks=5)
    conn.execute("INSERT INTO bubble_radar_history (ticker, flagged_date, flag_level, price_at_flag) VALUES ('TSTSPL', ?, 'bubble', 200.0)", (flagged.strftime("%Y-%m-%d"),))
    for day, close in ((flagged - timedelta(days=closes_days_before_the_flag), 100.0), (flagged + timedelta(weeks=4), None), (flagged + timedelta(weeks=4, days=1), 110.0)):
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('TSTSPL', ?, ?)", (day.strftime("%Y-%m-%d"), close))
    conn.commit()
    _backfill_outcomes(conn)
    conn.commit()
    row = conn.execute("SELECT price_4w, outcome_4w FROM bubble_radar_history WHERE ticker = 'TSTSPL'").fetchone()
    assert row["price_4w"] == pytest.approx(220.0)
    assert row["outcome_4w"] == "incorrect"


@pytest.mark.restore_tables("bubble_radar_history", "quant_signals")
def test_backfill_outcomes_reads_a_move_on_the_flags_day_as_a_price_move(conn):
    flagged = datetime.now(timezone.utc) - timedelta(weeks=5)
    conn.execute("INSERT INTO bubble_radar_history (ticker, flagged_date, flag_level, price_at_flag) VALUES ('TSTMOV', ?, 'bubble', 100.0)", (flagged.strftime("%Y-%m-%d"),))
    for day, close in ((flagged, 110.0), (flagged + timedelta(weeks=4), 105.0)):
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('TSTMOV', ?, ?)", (day.strftime("%Y-%m-%d"), close))
    conn.commit()
    _backfill_outcomes(conn)
    conn.commit()
    row = conn.execute("SELECT price_4w, outcome_4w FROM bubble_radar_history WHERE ticker = 'TSTMOV'").fetchone()
    assert (row["price_4w"], row["outcome_4w"]) == (105.0, "incorrect")


@pytest.mark.restore_tables("bubble_radar_history", "quant_signals")
@pytest.mark.parametrize("file_closes, age_days, expected", [
    ({0: 50.0, 27: 54.0, 28: 55.0}, 1, (110.0, "incorrect")),
    ({0: 100.0, 27: 104.0, 28: 55.0}, 1, (None, None)),
    ({0: 100.0, 27: 104.0, 28: 55.0, 29: 56.0}, 1, (55.0, "correct")),
    (None, 1, (None, None)),
    (None, 40, (None, "unresolvable")),
], ids=["file adjusted", "file ends on the jump", "a real fall", "no file", "no file for too long"])
def test_outcome_on_the_day_of_a_split(conn, file_closes, age_days, expected):
    """The stored close of the flag is still on the old scale (100), the outcome's is not (55)."""
    import pandas as pd
    flagged = datetime.now(timezone.utc) - timedelta(days=28 + age_days)
    conn.execute("INSERT INTO bubble_radar_history (ticker, flagged_date, flag_level, price_at_flag) VALUES ('TSTDAY', ?, 'bubble', 100.0)", (flagged.strftime("%Y-%m-%d"),))
    for days, close in ((0, 100.0), (28, 55.0)):
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('TSTDAY', ?, ?)", ((flagged + timedelta(days=days)).strftime("%Y-%m-%d"), close))
    conn.commit()
    closes = file_closes and pd.Series({pd.Timestamp((flagged + timedelta(days=d)).date()): c for d, c in file_closes.items()})
    with patch("helpers.price_history_helpers.load_daily_close", return_value=closes):
        _backfill_outcomes(conn)
    conn.commit()
    row = conn.execute("SELECT price_4w, outcome_4w FROM bubble_radar_history WHERE ticker = 'TSTDAY'").fetchone()
    assert (row["price_4w"] and pytest.approx(row["price_4w"]), row["outcome_4w"]) == expected


@pytest.mark.restore_tables("bubble_radar_history", "quant_signals")
def test_a_stored_outcome_is_kept_while_later_ones_are_open(conn):
    flagged = datetime.now(timezone.utc) - timedelta(days=70)
    conn.execute("INSERT INTO bubble_radar_history (ticker, flagged_date, flag_level, price_at_flag, price_4w, outcome_4w) VALUES ('TSTKEEP', ?, 'bubble', 100.0, 70.0, 'correct')", (flagged.strftime("%Y-%m-%d"),))
    for days, close in ((0, 100.0), (28, 70.0)):
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES ('TSTKEEP', ?, ?)", ((flagged + timedelta(days=days)).strftime("%Y-%m-%d"), close))
    conn.commit()
    with patch("helpers.price_history_helpers.load_daily_close", return_value=None):
        _backfill_outcomes(conn)
    conn.commit()
    assert tuple(conn.execute("SELECT price_4w, outcome_4w FROM bubble_radar_history WHERE ticker = 'TSTKEEP'").fetchone()) == (70.0, "correct")


def test_bubble_radar_metrics_upsert(conn):
    ticker = "UPSTTST"
    scan_date = "2026-06-01"
    conn.execute(
        """INSERT OR REPLACE INTO bubble_radar_metrics
           (ticker, scan_date, bubble_score, flag, sma_ext_pct, rsi_avg_20d,
            ps_ratio, peter_lynch_peg, fcf_yield, riskfree_rate, iv_call_skew, spy_rsp_spread)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ticker, scan_date, 88.0, "bubble", 45.0, 77.0, 22.0, 4.5, -1.0, 2.5, 1.4, 6.0),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM bubble_radar_metrics WHERE ticker=? AND scan_date=?", (ticker, scan_date)
    ).fetchone()
    assert row is not None
    assert row["bubble_score"] == pytest.approx(88.0)
    assert row["flag"] == "bubble"
    conn.execute("DELETE FROM bubble_radar_metrics WHERE ticker=?", (ticker,))
    conn.commit()


# ── _get_fundamentals — missing row path ─────────────────────────────────────

def test_get_fundamentals_returns_five_nones_when_ticker_absent(conn):
    # The early return must match the unpacking at the call site, or unknown tickers are dropped by a ValueError.
    assert _get_fundamentals("NOTINTABLE", conn) == (None, None, None, None, None)


def test_get_fundamentals_fcf_yield_uses_stock_signals_market_cap(conn):
    ticker = "TSTFCFY"
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, current_price, price_to_sales, free_cash_flow, market_cap, peter_lynch_peg) "
        "VALUES (?,?,?,?,?,?)",
        (ticker, 10.0, 4.0, 5_000_000.0, 500_000_000.0, 2.0),
    )
    conn.commit()
    try:
        assert _get_fundamentals(ticker, conn) == (4.0, pytest.approx(1.0), 2.0, 10.0, None)
        conn.execute("UPDATE stock_signals SET market_cap = NULL WHERE ticker=?", (ticker,))
        conn.commit()
        assert _get_fundamentals(ticker, conn)[1] is None
    finally:
        conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
        conn.commit()


@pytest.mark.restore_tables("stock_signals", "bubble_radar_metrics", "bubble_radar_history", "data_provenance")
@pytest.mark.parametrize("quote, reporting, rates, fcf, expected_yield, expected_score", [
    ("USD", "TWD", {"USD": 0.8, "TWD": 0.025}, 160e6, 1.0, 5),
    ("USD", "TWD", {"USD": 0.8}, 160e6, None, 0),
    ("GBp", "GBP", {}, 5e6, 1.0, 5),
    ("USD", "USD", {}, 5e6, 1.0, 5),
    ("USD", None, {}, 5e6, 1.0, 5),
], ids=["converted", "no rate", "pence and pounds", "same currency", "no reporting currency"])
def test_the_scan_compares_the_cash_flow_yield_in_one_currency(conn, tmp_path, monkeypatch, quote, reporting, rates, fcf, expected_yield, expected_score):
    monkeypatch.setattr("config.FUNDAMENTALS_DIR", tmp_path)
    (tmp_path / "ZZFXY.json").write_text(json.dumps({"quoteType": "EQUITY", "financialCurrency": reporting}))
    conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, currency, free_cash_flow, market_cap) VALUES ('ZZFXY', ?, ?, 5e8)", (quote, fcf))
    conn.commit()

    def rate(currency):
        assert quote != reporting and currency in ("USD", "TWD"), "a same-currency listing needs no exchange rate"
        return rates.get(currency)

    with patch("helpers.portfolio_service.get_rate_to_base", side_effect=rate), \
         patch("risk.bubble_radar_engine._get_real_yield", return_value=2.0), patch("risk.bubble_radar_engine._is_us_ticker", return_value=False), \
         patch("risk.bubble_radar_engine._get_spy_rsp_spread", return_value=None), patch("risk.bubble_radar_engine._backfill_outcomes"):
        results = run_bubble_scan(["ZZFXY"])

    assert results["ZZFXY"]["score"] == expected_score
    stored = conn.execute("SELECT fcf_yield FROM bubble_radar_metrics WHERE ticker = 'ZZFXY'").fetchone()[0]
    assert stored == (None if expected_yield is None else pytest.approx(expected_yield))


@pytest.mark.restore_tables("stock_signals", "bubble_radar_metrics", "bubble_radar_history", "data_provenance")
def test_an_unreadable_dump_does_not_stop_the_scan(conn, tmp_path, monkeypatch):
    monkeypatch.setattr("config.FUNDAMENTALS_DIR", tmp_path)
    (tmp_path / "ZZBAD.json").write_text("{not json")
    conn.executemany("INSERT OR REPLACE INTO stock_signals (ticker, currency, free_cash_flow, market_cap) VALUES (?, 'USD', 5e6, 5e8)", [("ZZBAD",), ("ZZGOOD",)])
    conn.commit()
    with patch("risk.bubble_radar_engine._get_real_yield", return_value=2.0), patch("risk.bubble_radar_engine._is_us_ticker", return_value=False), \
         patch("risk.bubble_radar_engine._get_spy_rsp_spread", return_value=None), patch("risk.bubble_radar_engine._backfill_outcomes"):
        assert set(run_bubble_scan(["ZZBAD", "ZZGOOD"])) == {"ZZBAD", "ZZGOOD"}


def test_a_currency_pair_without_a_rate_is_asked_for_once_per_scan(tmp_path, monkeypatch):
    monkeypatch.setattr("config.FUNDAMENTALS_DIR", tmp_path)
    for ticker in ("ZZA", "ZZB"):
        (tmp_path / f"{ticker}.json").write_text(json.dumps({"financialCurrency": "TWD"}))
    factors = {}
    with patch("risk.bubble_radar_engine.currency_factor", return_value=None) as factor:
        assert [_in_one_currency(t, 5.0, "USD", factors) for t in ("ZZA", "ZZB")] == [None, None]
    factor.assert_called_once_with("USD", "TWD")


# ── _compute_iv_skew ─────────────────────────────────────────────────────────

def test_compute_iv_skew_returns_none_without_price():
    # No Yahoo call should happen at all if the caller has no current price to compare strikes against.
    assert _compute_iv_skew("AAPL", None) is None
    assert _compute_iv_skew("AAPL", 0) is None


@patch("tools.options_engine.fetch_front_month_chain")
def test_compute_iv_skew_uses_front_month_chain(mock_fetch):
    mock_fetch.return_value = {
        "source": "finviz",
        "calls": [{"strike": 110.0, "impliedVolatility": 0.6}],
        "puts": [{"strike": 90.0, "impliedVolatility": 0.4}],
    }
    result = _compute_iv_skew("AAPL", 100.0)
    mock_fetch.assert_called_once_with("AAPL")
    assert result.value == pytest.approx(0.6 / 0.4, rel=1e-3)
    assert result.source == "finviz"


@patch("tools.options_engine.fetch_front_month_chain", return_value={"error": "no data"})
def test_compute_iv_skew_returns_none_on_error(mock_fetch):
    assert _compute_iv_skew("AAPL", 100.0) is None


# ── run_bubble_scan integration ───────────────────────────────────────────────

@patch("risk.bubble_radar_engine._get_spy_rsp_spread", return_value=None)
@patch("risk.bubble_radar_engine._compute_iv_skew", return_value=None)
@patch("risk.bubble_radar_engine._is_us_ticker", return_value=False)
@patch("risk.bubble_radar_engine._backfill_outcomes")
def test_run_bubble_scan_returns_dict(mock_bf, mock_us, mock_iv, mock_spread, conn):
    ticker = "SCANTST"
    scan_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT OR IGNORE INTO quant_signals (ticker, date, close_price, sma_200, rsi_14) VALUES (?,?,?,?,?)",
        (ticker, scan_date, 150.0, 100.0, 78.0),
    )
    conn.execute(
        "INSERT OR IGNORE INTO stock_signals (ticker, current_price, price_to_sales, free_cash_flow, market_cap, peter_lynch_peg) VALUES (?,?,?,?,?,?)",
        (ticker, 150.0, 25.0, 5_000_000.0, 500_000_000.0, 5.0),
    )
    conn.commit()

    with patch("risk.bubble_radar_engine.load_config", return_value={
        "SCHEDULING": {"BUBBLE_RADAR": {"WATCH_THRESHOLD": 70, "FLAG_THRESHOLD": 85}}
    }):
        results = run_bubble_scan([ticker])

    assert ticker in results
    assert "score" in results[ticker]
    assert results[ticker]["score"] >= 0

    conn.execute("DELETE FROM bubble_radar_metrics WHERE ticker=?", (ticker,))
    conn.execute("DELETE FROM bubble_radar_history WHERE ticker=?", (ticker,))
    conn.execute("DELETE FROM quant_signals WHERE ticker=?", (ticker,))
    conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
    conn.commit()


def test_the_scan_records_a_finviz_skew_and_a_yahoo_one_clears_it(conn):
    ticker, key = "SCANFV", "SCANFV:" + datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        for skew, expected in ((Fetched(1.3, "finviz", 1.0), {"iv_call_skew": "finviz"}), (Fetched(1.3, "yahoo", 1.0), {}), (Fetched(1.3, "finviz", 1.0), {"iv_call_skew": "finviz"}), (None, {})):
            with patch("risk.bubble_radar_engine._compute_iv_skew", return_value=skew), patch("risk.bubble_radar_engine._is_us_ticker", return_value=True), \
                 patch("risk.bubble_radar_engine._get_spy_rsp_spread", return_value=None), patch("risk.bubble_radar_engine._backfill_outcomes"):
                run_bubble_scan([ticker])
            assert provenance.non_yahoo(Dataset.OPTIONS_CHAIN, key) == expected
            stored = conn.execute("SELECT iv_call_skew FROM bubble_radar_metrics WHERE ticker=?", (ticker,)).fetchone()[0]
            assert stored == (skew.value if skew else None)
    finally:
        conn.execute("DELETE FROM bubble_radar_metrics WHERE ticker=?", (ticker,))
        conn.execute("DELETE FROM data_provenance WHERE key=?", (key,))
        conn.commit()


@pytest.mark.restore_tables("macro_indicators", "macro_publication_dates", "bubble_radar_metrics", "bubble_radar_history", "data_provenance")
def test_a_frozen_real_yield_is_not_used_and_the_scan_stores_none(conn):
    today = date.today()
    conn.execute("DELETE FROM macro_indicators")
    conn.execute("DELETE FROM macro_publication_dates")
    conn.execute("INSERT INTO macro_indicators (date, us_real_yield_10y) VALUES (?, 2.0)", (today.isoformat(),))
    conn.commit()
    assert _get_real_yield(conn) == 2.0
    conn.execute("INSERT INTO macro_publication_dates (indicator, published_on) VALUES ('us_real_yield_10y', ?)",
                 ((today - timedelta(days=16)).isoformat(),))
    conn.commit()
    assert _get_real_yield(conn) is None

    with patch("risk.bubble_radar_engine._compute_iv_skew", return_value=None), patch("risk.bubble_radar_engine._is_us_ticker", return_value=False), \
         patch("risk.bubble_radar_engine._get_spy_rsp_spread", return_value=None), patch("risk.bubble_radar_engine._backfill_outcomes"):
        results = run_bubble_scan(["SCANOLD"])

    assert "SCANOLD" in results
    assert conn.execute("SELECT riskfree_rate FROM bubble_radar_metrics WHERE ticker='SCANOLD'").fetchone()[0] is None


# ── API endpoints ─────────────────────────────────────────────────────────────

def _json(resp):
    return resp.json()


@pytest.mark.api
def test_bubble_radar_data_returns_200(client):
    resp = client.get("/api/bubble-radar/data")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert isinstance(data.get("results"), list)


@pytest.mark.api
def test_bubble_radar_data_empty_on_fresh_db(client):
    resp = client.get("/api/bubble-radar/data")
    data = _json(resp)
    assert data["results"] == []


@pytest.mark.api
def test_bubble_radar_ticker_returns_200(client):
    resp = client.get("/api/bubble-radar/ticker/NVDA")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert "result" in data


@pytest.mark.api
def test_bubble_radar_ticker_unknown_returns_null_result(client):
    resp = client.get("/api/bubble-radar/ticker/XXXTICKER")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert data.get("result") is None


@pytest.mark.api
def test_bubble_radar_history_returns_200(client):
    resp = client.get("/api/bubble-radar/history")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"
    assert isinstance(data.get("results"), list)


@pytest.mark.api
def test_bubble_radar_run_post_returns_success(client):
    with patch("scheduling.scheduler_engine.run_bubble_radar_job"):
        resp = client.post("/api/bubble-radar/run")
    assert resp.status_code == 200
    data = _json(resp)
    assert data.get("status") == "success"


class TestFlagLabel:
    def test_bubble_flag(self):
        assert flag_label("bubble") == "Bubble Risk"

    def test_watch_flag(self):
        assert flag_label("watch") == "Bubble Watch"

    def test_none_returns_none(self):
        assert flag_label(None) is None
