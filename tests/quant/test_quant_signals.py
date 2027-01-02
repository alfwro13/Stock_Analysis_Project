"""
Unit tests for quant_signals.QuantEngine.run_all() business logic.
"""

import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from constants import FUNDAMENTALS_MAX_AGE_DAYS
from data_sources import provenance
from data_sources.fundamentals import GAP_FIELDS, WHOLE_DUMP_FIELDS
from data_sources.types import Dataset, Fetched
from db import database as _db
from quant import quant_signals
from quant.quant_signals import QuantEngine, last_bar_without_new_price

pytestmark = pytest.mark.restore_tables("asset_profiles", "atr_stop_history", "data_provenance", "macro_calendar", "market_universe", "quant_signals", "score_history", "stock_signals")


@pytest.fixture(autouse=True)
def _no_scan_scope():
    """An empty Market Universe disables the scope filter; the scope tests patch their own."""
    with patch("quant.quant_signals.get_universe_tickers", return_value=[]):
        yield


def test_run_all_skips_tbill_synthetic_tickers(tmp_path):
    """TBILL-{txn_id} has no Yahoo Finance listing (see AGENTS.md's Treasury Bill section) —
    a stray parquet file for one must never reach analyze_ticker()."""
    (tmp_path / "TBILL-606.parquet").touch()
    (tmp_path / "AAPL.parquet").touch()
    (tmp_path / "SP500_BASELINE.parquet").touch()

    engine = QuantEngine()
    with patch("quant.quant_signals.HISTORICAL_DIR", tmp_path), \
         patch.object(engine, "analyze_ticker") as mock_analyze:
        engine.run_all()

    analyzed = {c.args[0] for c in mock_analyze.call_args_list}
    assert analyzed == {"AAPL"}


def test_run_all_only_and_exclude_split_the_scan_for_the_universe_history_pool(tmp_path):
    """The Quantamental Analysis Engine scans the universe-history pool after its download (only=) and everything else before it (exclude=), so a pool ticker is priced from that night's bar, not the previous one."""
    for name in ("AAPL", "CCEP.L", "IHG.L"):
        (tmp_path / f"{name}.parquet").touch()
    pool = {"CCEP.L", "IHG.L"}

    engine = QuantEngine()
    with patch("quant.quant_signals.HISTORICAL_DIR", tmp_path), \
         patch.object(engine, "_history_kind", return_value="bars"), \
         patch.object(engine, "analyze_ticker") as mock_analyze:
        engine.run_all(exclude=frozenset(pool))
        before = {c.args[0] for c in mock_analyze.call_args_list}
        mock_analyze.reset_mock()
        engine.run_all(only=pool)
        after = {c.args[0] for c in mock_analyze.call_args_list}

    assert before == {"AAPL"}
    assert after == pool


def _write_history(directory, name, closes, bars=True):
    index = pd.date_range("2026-01-01", periods=len(closes), freq="D")
    frame = pd.DataFrame({"Close": closes}, index=index)
    if bars:
        for column in ("Open", "High", "Low"):
            frame[column] = frame["Close"]
        frame["Volume"] = 100
    frame.to_parquet(directory / f"{name}.parquet")


def test_run_all_skips_non_bar_files_and_empty_history(tmp_path, caplog):
    """LR-08: regime caches (no OHLCV columns) and tickers whose stored Close is all NaN (delisted)
    were analysed every night and logged an ERROR each; they are skipped and named once at INFO."""
    _write_history(tmp_path, "AAPL", [1.0, 2.0, 3.0])
    _write_history(tmp_path, "SPY_hmm", [1.0, 2.0], bars=False)
    _write_history(tmp_path, "market_stress_if", [1.0, 2.0], bars=False)
    _write_history(tmp_path, "FUTURE_CACHE", [1.0, 2.0], bars=False)
    _write_history(tmp_path, "SP500_BASELINE", [1.0, 2.0])
    _write_history(tmp_path, "ZNGA", [float("nan")] * 3)
    _write_history(tmp_path, "PFC.L", [float("nan")] * 3)

    engine = QuantEngine()
    with patch("quant.quant_signals.HISTORICAL_DIR", tmp_path), \
         patch.object(engine, "analyze_ticker") as mock_analyze, \
         caplog.at_level("INFO", logger="quant.quant_signals"):
        engine.run_all()

    assert {c.args[0] for c in mock_analyze.call_args_list} == {"AAPL"}
    skipped = {r.getMessage() for r in caplog.records if "skipped" in r.getMessage()}
    assert len(skipped) == 2
    assert any("3 file(s)" in m and "is not daily OHLCV bars" in m and "FUTURE_CACHE, SPY_hmm, market_stress_if" in m for m in skipped)
    assert any("2 file(s)" in m and "has no valid Close" in m and "PFC.L, ZNGA" in m for m in skipped)
    assert all(r.levelname == "INFO" for r in caplog.records if "skipped" in r.getMessage())


def test_run_all_skips_leftover_files_outside_every_ticker_scope_and_names_them_once(tmp_path, caplog):
    """A history file no feature reads (an exchange test symbol, a retired ETF) must not re-seed stock_signals every night."""
    for name in ("AAPL", "HELD", "NIGHTLY", "USDGBP=X", "SPY", "ATEST", "XLK"):
        _write_history(tmp_path, name, [1.0, 2.0, 3.0])

    engine = QuantEngine()
    with patch("quant.quant_signals.HISTORICAL_DIR", tmp_path), \
         patch("quant.quant_signals.get_universe_tickers", return_value=["aapl"]) as universe, \
         patch("universe.profile_engine.protected_tickers", return_value={"HELD"}), \
         patch("data_engine.DataEngine") as data_engine, \
         patch.object(engine, "analyze_ticker") as mock_analyze, \
         caplog.at_level("INFO", logger="quant.quant_signals"):
        data_engine.return_value.get_all_tickers.return_value = ["NIGHTLY"]
        data_engine.in_scope_fx_pairs.return_value = ["USDGBP=X"]
        engine.run_all()

    universe.assert_called_once_with()
    assert {c.args[0] for c in mock_analyze.call_args_list} == {"AAPL", "HELD", "NIGHTLY", "USDGBP=X", "SPY"}
    skipped = [r for r in caplog.records if "skipped" in r.getMessage()]
    assert len(skipped) == 1
    assert "2 file(s)" in skipped[0].getMessage() and "ATEST, XLK" in skipped[0].getMessage()
    assert skipped[0].levelname == "INFO"


@pytest.mark.parametrize("mode, flagged, expected", [
    (True, ["ZZSCOPEFT"], {"ZZSCOPEFT"}),
    (False, ["ZZSCOPEFT"], {"ZZSCOPEFT", "ZZSCOPENO"}),
    (True, [], {"ZZSCOPEFT", "ZZSCOPENO"}),
], ids=["mode on", "mode off", "mode on before the first sync"])
def test_scan_scope_follows_freetrade_only_mode(mode, flagged, expected):
    from db.helpers import get_universe_tickers

    conn = _db.get_connection()
    try:
        conn.execute("UPDATE market_universe SET is_freetrade = 0")
        conn.executemany("INSERT OR REPLACE INTO market_universe (ticker, is_freetrade) VALUES (?, ?)",
                         [(t, int(t in flagged)) for t in ("ZZSCOPEFT", "ZZSCOPENO")])
        conn.commit()
    finally:
        conn.close()
    with patch("quant.quant_signals.get_universe_tickers", get_universe_tickers), \
         patch("db.helpers.load_config", return_value={"UI_PREFERENCES": {"FREETRADE_ONLY_MODE": mode}}), \
         patch("universe.profile_engine.protected_tickers", return_value={"ZZHELDNOFT"}), \
         patch("data_engine.DataEngine") as data_engine:
        data_engine.return_value.get_all_tickers.return_value = []
        data_engine.in_scope_fx_pairs.return_value = []
        scope = QuantEngine._scan_scope()
    assert {t for t in scope if t.startswith("ZZSCOPE")} == expected
    assert "ZZHELDNOFT" in scope


def test_run_all_still_analyses_a_file_it_cannot_read(tmp_path):
    """An unreadable parquet is not 'known empty': analyze_ticker reports it as before."""
    (tmp_path / "BROKEN.parquet").write_bytes(b"not parquet")

    engine = QuantEngine()
    with patch("quant.quant_signals.HISTORICAL_DIR", tmp_path), \
         patch.object(engine, "analyze_ticker") as mock_analyze:
        engine.run_all()

    assert {c.args[0] for c in mock_analyze.call_args_list} == {"BROKEN"}


def _fundamentals(**values):
    """The resolver's answer for a ticker with no figures, with `values` on top, all from Yahoo."""
    columns = {**{field: None for field in GAP_FIELDS + WHOLE_DUMP_FIELDS}, "free_cash_flow": None, "operating_cash_flow": None,
               "peter_lynch_peg": None, "analyst_rating": "NONE", **values}
    return {field: Fetched(value=value, source="yahoo", fetched_at=0.0) for field, value in columns.items()}


_SAVE_TO_DB_DEFAULTS = dict(
    company_name="Test Co", sector="Technology", country="US", currency="USD", quote_type="EQUITY",
    price=100.0, ma5=None, ma10=None, ma21=None, ma50=None, ma200=None,
    trend_50d="Neutral", trend_200d="Neutral", rsi=None, stop_loss=None,
    fundamentals=_fundamentals(), ytd_return=None, total_assets=None, nav_price=None,
    next_earnings=Fetched(value=None, source="yahoo", fetched_at=0.0), earnings_estimate=None, yield_correlation=None,
    score=50, signal="NEUTRAL", notes="", tags_json="[]",
)


class TestSaveToDbDoesNotWipeOtherEnginesColumns:
    """INSERT OR REPLACE used to reset every column not in this statement to its schema default,
    silently wiping top_holdings/sector_weightings/holdings_updated_at (universe.universe_fundamentals_engine's
    sync_etf_holdings_cache) and piotroski_f_score/altman_z_score/beneish_m_score/forensic_last_updated
    (scheduling/scheduler_jobs.py's monthly Forensic job) on every Mon-Fri quant scan run. Fixed via ON CONFLICT
    DO UPDATE with an explicit column list (found/fixed 2026-07-13)."""

    TICKER = "TST_QS_UPSERT_WIPE"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def test_price_time_follows_the_price_and_is_cleared_when_unknown(self):
        def stored():
            conn = _db.get_connection()
            try:
                return conn.execute("SELECT price_time FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()[0]
            finally:
                conn.close()

        QuantEngine().save_to_db(self.TICKER, **{**_SAVE_TO_DB_DEFAULTS, "price_time": "2026-12-04 21:00:00"})
        assert stored() == "2026-12-04 21:00:00"
        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)
        assert stored() is None

    def test_second_write_preserves_other_engines_columns(self):
        conn = _db.get_connection()
        conn.execute(
            "INSERT INTO stock_signals (ticker, top_holdings, sector_weightings, holdings_updated_at, "
            "piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.TICKER, '[{"symbol": "NVDA", "weight": 0.1}]', '[{"name": "Technology", "weight": 1.0}]',
             "2026-07-01 00:00:00", 7.0, 3.2, -2.1, "2026-07-01 00:00:00"),
        )
        conn.execute(
            "UPDATE stock_signals SET piotroski_checks = 8, forensic_flags = 'altman', forensic_unsuited = 'beneish', forensic_period_end = '2025-12-31' WHERE ticker = ?",
            (self.TICKER,),
        )
        conn.commit()
        conn.close()

        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)

        conn = _db.get_connection()
        row = conn.execute(
            "SELECT company_name, top_holdings, sector_weightings, holdings_updated_at, "
            "piotroski_f_score, altman_z_score, beneish_m_score, forensic_last_updated, piotroski_checks, forensic_flags, forensic_unsuited, forensic_period_end "
            "FROM stock_signals WHERE ticker=?",
            (self.TICKER,),
        ).fetchone()
        conn.close()

        assert row["company_name"] == "Test Co"  # confirms the upsert actually ran, not a no-op
        assert row["top_holdings"] == '[{"symbol": "NVDA", "weight": 0.1}]'
        assert row["sector_weightings"] == '[{"name": "Technology", "weight": 1.0}]'
        assert row["holdings_updated_at"] == "2026-07-01 00:00:00"
        assert row["piotroski_f_score"] == 7.0
        assert row["altman_z_score"] == 3.2
        assert row["beneish_m_score"] == -2.1
        assert row["forensic_last_updated"] == "2026-07-01 00:00:00"
        assert (row["piotroski_checks"], row["forensic_flags"], row["forensic_unsuited"], row["forensic_period_end"]) == (8, "altman", "beneish", "2025-12-31")

    @pytest.mark.parametrize("stored", ["UNIVERSE_FUNDAMENTALS", "FORENSIC", None])
    def test_the_scan_marks_its_own_score_so_the_fundamentals_sync_leaves_it_alone(self, stored):
        from universe.universe_fundamentals_engine import _get_pending_tickers
        conn = _db.get_connection()
        conn.execute("INSERT INTO stock_signals (ticker, composite_score, score_method) VALUES (?, 90, ?)", (self.TICKER, stored))
        conn.execute("INSERT INTO market_universe (ticker, is_index) VALUES (?, 1)", (self.TICKER,))
        conn.commit()
        try:
            assert (self.TICKER in _get_pending_tickers(100_000)) is (stored == "UNIVERSE_FUNDAMENTALS")
            QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)
            assert conn.execute("SELECT score_method FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()[0] == "HARDCODED"
            assert self.TICKER not in _get_pending_tickers(100_000)
        finally:
            conn.execute("DELETE FROM market_universe WHERE ticker=?", (self.TICKER,))
            conn.commit()
            conn.close()

    def test_first_insert_still_creates_a_row(self):
        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)
        conn = _db.get_connection()
        row = conn.execute("SELECT company_name FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()
        conn.close()
        assert row["company_name"] == "Test Co"


class TestSaveToDbRecordsEarningsProvenance:
    TICKER = "TST_QS_EPROV"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def _source(self):
        return provenance.lookup(Dataset.EARNINGS_DATES, self.TICKER, ["next_earnings_date"])["next_earnings_date"]

    def test_a_finviz_date_is_recorded_and_a_later_yahoo_date_removes_the_record(self):
        engine = QuantEngine()
        engine.save_to_db(self.TICKER, **{**_SAVE_TO_DB_DEFAULTS, "next_earnings": Fetched(value="2031-02-03", source="finviz", fetched_at=1.0)})
        conn = _db.get_connection()
        try:
            stored = conn.execute("SELECT next_earnings_date FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()[0]
        finally:
            conn.close()
        assert stored == "2031-02-03" and self._source() == "finviz"
        engine.save_to_db(self.TICKER, **{**_SAVE_TO_DB_DEFAULTS, "next_earnings": Fetched(value="2031-02-05", source="yahoo", fetched_at=2.0)})
        assert self._source() == "yahoo"


class TestSaveToDbStoresMarketCap:
    TICKER = "TST_QS_MCAP"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def _stored(self):
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT market_cap FROM stock_signals WHERE ticker=?", (self.TICKER,)).fetchone()["market_cap"]
        finally:
            conn.close()

    def test_stores_the_market_cap_and_a_later_missing_one_writes_null(self):
        QuantEngine().save_to_db(self.TICKER, **dict(_SAVE_TO_DB_DEFAULTS, fundamentals=_fundamentals(market_cap=2.5e9)))
        assert self._stored() == 2.5e9

        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)
        assert self._stored() is None


class TestSaveToDbWritesAtrStopHistory:
    """save_to_db() must also snapshot atr_stop_loss into atr_stop_history so the Risk
    Orchestrator Digest (Pillar C1) can detect stops that moved up day over day."""

    TICKER = "TST_QS_ATR_HISTORY"

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
            conn.execute("DELETE FROM atr_stop_history WHERE ticker=?", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()

    def test_writes_a_row_for_todays_date(self):
        args = dict(_SAVE_TO_DB_DEFAULTS, stop_loss=95.5)
        QuantEngine().save_to_db(self.TICKER, **args)

        conn = _db.get_connection()
        rows = conn.execute(
            "SELECT date, atr_stop_loss FROM atr_stop_history WHERE ticker=?", (self.TICKER,)
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0]["atr_stop_loss"] == 95.5

    def test_second_write_same_day_updates_not_duplicates(self):
        QuantEngine().save_to_db(self.TICKER, **dict(_SAVE_TO_DB_DEFAULTS, stop_loss=90.0))
        QuantEngine().save_to_db(self.TICKER, **dict(_SAVE_TO_DB_DEFAULTS, stop_loss=92.0))

        conn = _db.get_connection()
        rows = conn.execute(
            "SELECT atr_stop_loss FROM atr_stop_history WHERE ticker=?", (self.TICKER,)
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0]["atr_stop_loss"] == 92.0

    @pytest.mark.parametrize("bar_date, rows", [("2026-07-01", 0), (datetime.now(timezone.utc).date().isoformat(), 1)], ids=["old bar", "new bar"])
    def test_a_stop_from_an_old_bar_is_not_written(self, bar_date, rows):
        QuantEngine().save_to_db(self.TICKER, **dict(_SAVE_TO_DB_DEFAULTS, stop_loss=95.5, bar_date=bar_date))
        conn = _db.get_connection()
        try:
            assert len(conn.execute("SELECT * FROM atr_stop_history WHERE ticker=?", (self.TICKER,)).fetchall()) == rows
        finally:
            conn.close()

    def test_none_stop_loss_does_not_write_a_row(self):
        QuantEngine().save_to_db(self.TICKER, **dict(_SAVE_TO_DB_DEFAULTS, stop_loss=None))

        conn = _db.get_connection()
        rows = conn.execute(
            "SELECT * FROM atr_stop_history WHERE ticker=?", (self.TICKER,)
        ).fetchall()
        conn.close()
        assert rows == []


class TestLoadFundamentalsProfileFallback:
    TICKER = "ZZPROFFALL.L"

    def setup_method(self):
        conn = _db.get_connection()
        conn.execute(
            """INSERT OR REPLACE INTO asset_profiles
               (ticker, company_name, sector, country, currency, quote_type)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (self.TICKER, "Profile Fallback ETF", "Unclassified", "Unknown", "GBP", "ETF"),
        )
        conn.commit()
        conn.close()

    def teardown_method(self):
        conn = _db.get_connection()
        conn.execute("DELETE FROM asset_profiles WHERE ticker=?", (self.TICKER,))
        conn.commit()
        conn.close()

    def test_missing_fundamentals_json_falls_back_to_asset_profiles(self, tmp_path):
        with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path):
            info = QuantEngine().load_fundamentals(self.TICKER)
        assert info["currency"] == "GBP"
        assert info["quoteType"] == "ETF"
        assert info["shortName"] == "Profile Fallback ETF"

    def test_missing_fundamentals_and_no_profile_returns_empty(self, tmp_path):
        with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path):
            assert QuantEngine().load_fundamentals("ZZNOPROFILE.L") == {}


class TestOverAgeFundamentalsDump:
    TICKER = "TST_QS_OVERAGE"
    IDENTITY = {"shortName": "Test Co", "currency": "GBp", "quoteType": "EQUITY", "sector": "Technology", "country": "United Kingdom"}
    FIGURES = {"trailingPE": 22.5, "targetMeanPrice": 150.0, "returnOnEquity": 0.3}

    def _dump(self, directory, days_old):
        path = directory / f"{self.TICKER}.json"
        path.write_text(json.dumps({**self.IDENTITY, **self.FIGURES}))
        written = time.time() - days_old * 86400
        os.utime(path, (written, written))

    def test_a_dump_inside_the_age_limit_is_served_whole(self, tmp_path):
        self._dump(tmp_path, FUNDAMENTALS_MAX_AGE_DAYS - 1)
        with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path):
            assert QuantEngine().load_fundamentals(self.TICKER) == {**self.IDENTITY, **self.FIGURES}

    def test_an_over_age_dump_keeps_identity_and_drops_figures(self, tmp_path):
        self._dump(tmp_path, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path):
            assert QuantEngine().load_fundamentals(self.TICKER) == self.IDENTITY

    def test_the_scan_stores_null_figures_for_an_over_age_dump(self, tmp_path):
        self._dump(tmp_path, FUNDAMENTALS_MAX_AGE_DAYS + 1)
        conn = _db.get_connection()
        try:
            conn.execute("INSERT INTO stock_signals (ticker, trailing_pe, target_price) VALUES (?, 99.0, 999.0)", (self.TICKER,))
            conn.commit()
        finally:
            conn.close()
        index = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=260)
        close = pd.Series(range(260), index=index) * 0.1 + 100.0
        frame = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1_000_000.0})

        engine = QuantEngine()
        with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path), patch.object(engine, "load_parquet", return_value=frame):
            engine.analyze_ticker(self.TICKER)

        conn = _db.get_connection()
        try:
            row = conn.execute(
                "SELECT company_name, currency, trailing_pe, target_price FROM stock_signals WHERE ticker=?", (self.TICKER,)
            ).fetchone()
        finally:
            conn.close()
        assert tuple(row) == ("Test Co", "GBp", None, None)


@pytest.mark.parametrize("days_ahead", [None, 20])
def test_the_scan_stores_the_earnings_date_yahoo_gives_or_null(tmp_path, days_ahead):
    ticker = "TST_QS_EARNINGS"
    report = None if days_ahead is None else datetime.now(timezone.utc) + timedelta(days=days_ahead)
    info = {"shortName": "Test Co", "currency": "USD", "quoteType": "EQUITY"}
    if report:
        info.update(earningsTimestamp=int(report.timestamp()), isEarningsDateEstimate=True)
    (tmp_path / f"{ticker}.json").write_text(json.dumps(info))
    conn = _db.get_connection()
    try:
        conn.execute("INSERT INTO stock_signals (ticker, next_earnings_date, next_earnings_is_estimate) VALUES (?, 'stale', 0)", (ticker,))
        conn.commit()
    finally:
        conn.close()
    index = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=260)
    close = pd.Series(range(260), index=index) * 0.1 + 100.0
    frame = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1_000_000.0})

    engine = QuantEngine()
    with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path), patch.object(engine, "load_parquet", return_value=frame):
        engine.analyze_ticker(ticker)

    conn = _db.get_connection()
    try:
        row = conn.execute("SELECT next_earnings_date, next_earnings_is_estimate, price_time FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
    finally:
        conn.close()
    assert row["price_time"].startswith(index[-1].strftime("%Y-%m-%d"))
    assert row["next_earnings_date"] == (report.strftime("%Y-%m-%d") if report else None)
    assert row["next_earnings_is_estimate"] == (1 if report else None)


def test_quant_cache_readers_reject_symlinks_outside_cache_roots(tmp_path):
    history_root = tmp_path / "history"
    fundamentals_root = tmp_path / "fundamentals"
    history_root.mkdir()
    fundamentals_root.mkdir()
    outside_parquet = tmp_path / "outside.parquet"
    outside_json = tmp_path / "outside.json"
    pd.DataFrame({"Close": [123.0]}).to_parquet(outside_parquet)
    outside_json.write_text('{"currency": "USD"}')
    (history_root / "ZZLINK.parquet").symlink_to(outside_parquet)
    (fundamentals_root / "ZZLINK.json").symlink_to(outside_json)
    with patch("quant.quant_signals.HISTORICAL_DIR", history_root), patch("quant.quant_signals.FUNDAMENTALS_DIR", fundamentals_root):
        engine = QuantEngine()
        assert engine.load_parquet("ZZLINK") is None
        assert engine.load_fundamentals("ZZLINK") == {}


class TestEducationalNotesEscapeExternalValues:
    """educational_notes is rendered |safe on stock_detail, so Yahoo's currency must be escaped by the writer (SEC 11/27, S5-2)."""

    TICKER = "TST_QS_NOTES_XSS"

    def test_yahoo_currency_is_html_escaped_in_the_stop_loss_note(self):
        import numpy as np

        idx = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=260)
        close = np.linspace(100.0, 130.0, len(idx))
        df = pd.DataFrame(
            {"Open": close * 0.99, "High": close * 1.01, "Low": close * 0.98,
             "Close": close, "Volume": np.full(len(idx), 1_000_000.0)},
            index=idx,
        )
        payload = "<img src=x onerror=alert(1)>"
        engine = QuantEngine()
        try:
            with patch.object(engine, "load_parquet", return_value=df), \
                 patch.object(engine, "load_fundamentals", return_value={"currency": payload, "shortName": "Test Co"}):
                engine.analyze_ticker(self.TICKER)

            conn = _db.get_connection()
            try:
                row = conn.execute(
                    "SELECT educational_notes FROM stock_signals WHERE ticker=?", (self.TICKER,)
                ).fetchone()
            finally:
                conn.close()
            assert row is not None
            notes = row["educational_notes"]
            assert "Dynamic ATR Stop-Loss" in notes
            assert "<img" not in notes
            assert "&lt;img src=x onerror=alert(1)&gt;" in notes
        finally:
            conn = _db.get_connection()
            try:
                conn.execute("DELETE FROM stock_signals WHERE ticker=?", (self.TICKER,))
                conn.execute("DELETE FROM atr_stop_history WHERE ticker=?", (self.TICKER,))
                conn.commit()
            finally:
                conn.close()


class TestPartialSkipWarning:
    def test_warns_once_per_ticker_then_demotes_to_debug(self, caplog):
        quant_signals._PARTIAL_SKIP_WARNED.discard("ZZPSKIP.L")
        try:
            with caplog.at_level(logging.DEBUG, logger="quant.quant_signals"):
                quant_signals._log_partial_skip("ZZPSKIP.L")
                quant_signals._log_partial_skip("ZZPSKIP.L")
            levels = [r.levelno for r in caplog.records if "ZZPSKIP.L" in r.getMessage()]
            assert levels == [logging.WARNING, logging.DEBUG]
        finally:
            quant_signals._PARTIAL_SKIP_WARNED.discard("ZZPSKIP.L")


class TestAtrStopMultiplier:
    """The stop sits 2 ATR below the price, 2.5 while volatility expands and 1.8 while it dies down; macro calendar rows do not move it."""

    def _stop_and_atr(self, recent_half_range):
        import inspect
        import ta

        index = pd.date_range(end=datetime.now(), periods=260, freq="B")
        half = pd.Series(1.0, index=index)
        half.iloc[-10:] = recent_half_range
        frame = pd.DataFrame({"Open": 100.0, "High": 100.0 + half, "Low": 100.0 - half, "Close": 100.0, "Volume": 1_000_000.0}, index=index)
        atr = ta.volatility.AverageTrueRange(high=frame["High"], low=frame["Low"], close=frame["Close"], window=14).average_true_range()
        engine = QuantEngine()
        try:
            with patch.object(engine, "load_parquet", return_value=frame), patch.object(engine, "load_fundamentals", return_value={}), \
                    patch.object(engine, "save_to_db") as save, patch("quant.quant_signals.log_score_event"):
                engine.analyze_ticker("ZZDEF")
        finally:
            engine.close()
        bound = inspect.signature(QuantEngine.save_to_db).bind(None, *save.call_args.args, **save.call_args.kwargs)
        return bound.arguments["stop_loss"], atr.iloc[-1], atr.iloc[-1] / atr.rolling(20).mean().iloc[-1]

    @pytest.mark.parametrize("recent_half_range, multiplier", [(1.0, 2.0), (4.0, 2.5), (0.1, 1.8)])
    def test_the_multiplier_follows_volatility_stability(self, recent_half_range, multiplier):
        stop, atr, stability = self._stop_and_atr(recent_half_range)
        assert (stability > 1.2, stability < 0.8) == (multiplier == 2.5, multiplier == 1.8)
        assert stop == pytest.approx(100.0 - multiplier * atr)

    def test_a_high_impact_calendar_row_does_not_widen_the_stop(self):
        conn = _db.get_connection()
        try:
            conn.execute(
                "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name) "
                "VALUES ('zz-defense', datetime('now'), 'USD', 'High', 'ZZ Defense')"
            )
            conn.commit()
        finally:
            conn.close()
        stop, atr, _ = self._stop_and_atr(1.0)
        assert stop == pytest.approx(100.0 - 2.0 * atr)


class TestMissingProfileFieldsAreNull:
    TICKERS = ("ZZQSNULL1", "ZZQSNULL2", "ZZQSNULL3", "ZZQSNULL4.L")

    def _row(self, ticker, info):
        import numpy as np

        idx = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=260)
        close = np.linspace(100.0, 130.0, len(idx))
        df = pd.DataFrame(
            {"Open": close * 0.99, "High": close * 1.01, "Low": close * 0.98,
             "Close": close, "Volume": np.full(len(idx), 1_000_000.0)},
            index=idx,
        )
        engine = QuantEngine()
        try:
            with patch.object(engine, "load_parquet", return_value=df), \
                 patch.object(engine, "load_fundamentals", return_value=info):
                engine.analyze_ticker(ticker)
        finally:
            engine.close()
        conn = _db.get_connection()
        try:
            return conn.execute("SELECT sector, country, trailing_pe, currency, quote_type, educational_notes FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        finally:
            conn.close()

    def teardown_method(self):
        conn = _db.get_connection()
        try:
            for ticker in self.TICKERS:
                conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
                conn.execute("DELETE FROM atr_stop_history WHERE ticker=?", (ticker,))
            conn.commit()
        finally:
            conn.close()

    def test_equity_without_sector_or_country_stores_null_and_keeps_pe(self):
        row = self._row(self.TICKERS[0], {"shortName": "Test Co", "quoteType": "EQUITY", "currency": "USD", "trailingPE": 18.5})
        assert row["sector"] is None and row["country"] is None
        assert row["trailing_pe"] == 18.5

    def test_empty_string_sector_and_country_store_null(self):
        row = self._row(self.TICKERS[1], {"shortName": "Test Co", "quoteType": "EQUITY", "currency": "USD", "sector": "", "country": ""})
        assert row["sector"] is None and row["country"] is None

    def test_real_sector_and_country_are_kept(self):
        row = self._row(self.TICKERS[1], {"shortName": "Test Co", "quoteType": "EQUITY", "currency": "USD",
                                           "sector": "Technology", "country": "United Kingdom"})
        assert (row["sector"], row["country"]) == ("Technology", "UK")

    def test_fund_trailing_pe_is_null_and_sector_falls_back_to_fund(self):
        row = self._row(self.TICKERS[2], {"shortName": "Test ETF", "quoteType": "ETF", "currency": "USD", "trailingPE": 25.0})
        assert row["trailing_pe"] is None
        assert row["sector"] == "Fund"

    def test_non_us_listing_without_currency_stores_null_and_note_never_says_none(self):
        row = self._row(self.TICKERS[3], {"shortName": "Test Plc", "quoteType": "EQUITY"})
        assert row["currency"] is None
        assert "None" not in (row["educational_notes"] or "")
        assert "Stop-Loss</abbr> is" in row["educational_notes"]

    def test_non_us_listing_without_quote_type_stores_null(self):
        row = self._row(self.TICKERS[3], {"shortName": "Test Plc", "currency": "GBp"})
        assert row["quote_type"] is None and row["currency"] == "GBp"

    def test_plain_ticker_without_currency_or_quote_type_defaults_to_us_equity(self):
        row = self._row(self.TICKERS[0], {"shortName": "Test Co"})
        assert (row["currency"], row["quote_type"]) == ("USD", "EQUITY")


def _scan_args(tmp_path, bars, closes=None):
    ticker = "TST_QS_TREND"
    (tmp_path / f"{ticker}.json").write_text(json.dumps({"shortName": "Test Co", "currency": "USD", "quoteType": "EQUITY"}))
    index = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=bars)
    close = pd.Series(range(bars), index=index) * 0.1 + 100.0 if closes is None else pd.Series(closes, index=index)
    frame = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1_000_000.0})
    engine = QuantEngine()
    with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path), patch.object(engine, "load_parquet", return_value=frame), \
            patch.object(engine, "save_to_db") as save:
        engine.analyze_ticker(ticker)
    return save.call_args.args


class TestSmaSlopeTrendIsNullWhenHistoryIsShort:
    def test_fewer_than_21_sma_values_store_null_and_skip_the_score_line(self, tmp_path):
        args = _scan_args(tmp_path, 60)
        assert args[12] is None and args[13] is None
        assert not any(isinstance(a, str) and "200D Trend" in a for a in args)

    def test_a_rising_sma_stores_up_and_scores_it(self, tmp_path):
        args = _scan_args(tmp_path, 260)
        assert args[12] == "UP" and args[13] == "UP"
        assert any(isinstance(a, str) and "+20: 200D Trend UP" in a for a in args)

    def test_a_falling_sma_stores_down_and_scores_it(self, tmp_path):
        args = _scan_args(tmp_path, 260, closes=[200.0 - i * 0.2 for i in range(260)])
        assert args[12] == "DOWN" and args[13] == "DOWN"
        assert any(isinstance(a, str) and "-10: 200D Trend DOWN" in a for a in args)


class TestScoreStampsTheScoredBarDate:
    TICKER = "TST_QS_STAMP"

    def _seed(self, rows):
        conn = _db.get_connection()
        try:
            conn.executemany("INSERT INTO quant_signals (ticker, date, close_price, composite_score, overall_signal) VALUES (?, ?, 1.0, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

    def _scores(self):
        conn = _db.get_connection()
        try:
            return {r["date"]: (r["composite_score"], r["overall_signal"]) for r in conn.execute(
                "SELECT date, composite_score, overall_signal FROM quant_signals WHERE ticker = ?", (self.TICKER,))}
        finally:
            conn.close()

    def test_stamps_the_bar_date_row_and_not_the_newest_row(self):
        self._seed([("TST_QS_STAMP", "2031-03-03", None, None), ("TST_QS_STAMP", "2031-03-04", None, None), ("TST_QS_STAMP", "2031-03-05", None, None)])
        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS, bar_date="2031-03-04")
        assert self._scores() == {"2031-03-03": (None, None), "2031-03-04": (50, "NEUTRAL"), "2031-03-05": (None, None)}

    def test_stamps_nothing_when_the_bar_row_does_not_exist_yet(self):
        self._seed([("TST_QS_STAMP", "2031-03-03", None, None)])
        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS, bar_date="2031-03-04")
        assert self._scores() == {"2031-03-03": (None, None)}

    def test_stamps_nothing_without_a_bar_date(self):
        self._seed([("TST_QS_STAMP", "2031-03-03", None, None)])
        QuantEngine().save_to_db(self.TICKER, **_SAVE_TO_DB_DEFAULTS)
        assert self._scores() == {"2031-03-03": (None, None)}

    def test_analyze_ticker_passes_the_last_bar_date_and_none_without_technical_history(self, tmp_path):
        (tmp_path / f"{self.TICKER}.json").write_text(json.dumps({"shortName": "Test Co", "currency": "USD", "quoteType": "EQUITY"}))
        for bars, has_bar_date in ((60, True), (10, False)):
            index = pd.bdate_range(end=datetime.now(timezone.utc).date(), periods=bars)
            frame = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1_000_000.0}, index=index)
            engine = QuantEngine()
            with patch("quant.quant_signals.FUNDAMENTALS_DIR", tmp_path), patch.object(engine, "load_parquet", return_value=frame), \
                    patch.object(engine, "save_to_db") as save, patch("quant.quant_signals.log_score_event") as log:
                engine.analyze_ticker(self.TICKER)
            assert save.call_args.kwargs["bar_date"] == (index[-1].strftime("%Y-%m-%d") if has_bar_date else None)
            assert log.called is has_bar_date


@pytest.mark.parametrize("info,price", [({"regularMarketPrice": 635.75, "navPrice": 628.59}, 635.75), ({}, 263.24)])
def test_a_dead_quote_is_stored_as_insufficient_data_with_a_price(info, price):
    """yfinance's repair rebuilds the newest bars of such a line at another scale on each download, which scored 65 (STRONG BUY) with an RSI near 100."""
    ticker = "TST_QS_DEAD.L"
    closes = [264.98] * 300 + [451.86, 451.64, 263.24]
    frame = pd.DataFrame({c: closes for c in ("Open", "High", "Low", "Close")}, index=pd.bdate_range("2025-01-02", periods=len(closes)))
    frame["Volume"] = [0.0] * 301 + [111.0, 51.0]
    engine = QuantEngine()
    with patch.object(engine, "load_parquet", side_effect=lambda name: frame.copy() if name == ticker else None), \
         patch.object(engine, "load_fundamentals", return_value={"currency": "USD", "quoteType": "ETF", "shortName": "Test ETF", **info}), \
         patch("quant.quant_signals.log_score_event") as score_event:
        engine.analyze_ticker(ticker)

    conn = _db.get_connection()
    try:
        row = conn.execute("SELECT overall_signal, current_price, rsi_14, trend_200d FROM stock_signals WHERE ticker=?", (ticker,)).fetchone()
        conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
        conn.commit()
    finally:
        conn.close()
    assert tuple(row) == ("INSUFFICIENT DATA", pytest.approx(price), None, None)
    score_event.assert_not_called()


def _analyze_ending(sessions_old, info=None, exchange="NYSE", outage_row=None):
    """Runs analyze_ticker on 300 bars, the newest `sessions_old` sessions before the last closed one; (row, whether a score was logged)."""
    import time_engine
    ticker = "TSTSTOP"
    last = time_engine.session_neighbours(exchange)["last_session"]
    newest = time_engine.session_before(exchange, last, sessions_old) if sessions_old else last
    closes = np.linspace(50.0, 80.0, 300)
    frame = pd.DataFrame({c: closes for c in ("Open", "High", "Low", "Close")}, index=pd.bdate_range(end=newest, periods=300))
    frame["Volume"] = 1e6
    engine = QuantEngine()
    with patch.object(engine, "load_parquet", side_effect=lambda name: frame.copy() if name == ticker else None), \
         patch.object(engine, "load_fundamentals", return_value={"currency": "USD", "quoteType": "EQUITY", "shortName": "Stopped Inc", **(info or {})}), \
         patch("quant.quant_signals.outage.current", return_value=outage_row), \
         patch("quant.quant_signals.log_score_event") as score_event:
        engine.analyze_ticker(ticker)
    conn = _db.get_connection()
    try:
        row = dict(conn.execute("SELECT * FROM stock_signals WHERE ticker=?", (ticker,)).fetchone())
        conn.execute("DELETE FROM stock_signals WHERE ticker=?", (ticker,))
        conn.commit()
    finally:
        conn.close()
    return row, newest, score_event.called


def test_a_share_without_a_new_price_for_more_than_five_sessions_gets_no_score():
    row, newest, logged = _analyze_ending(7)
    assert (row["composite_score"], row["overall_signal"], row["rsi_14"], row["ma_50_day"]) == (None, "INSUFFICIENT DATA", None, None)
    assert f"no new daily price since {newest.isoformat()}" in row["educational_notes"]
    assert row["current_price"] == pytest.approx(80.0) and row["price_time"].startswith(newest.isoformat())
    assert row["company_name"] == "Stopped Inc" and not logged


@pytest.mark.parametrize("sessions_old, outage_row", [(0, None), (4, None), (7, {"source": "yahoo"})], ids=["today", "four sessions", "Yahoo outage"])
def test_a_recent_bar_or_an_outage_keeps_the_score(sessions_old, outage_row):
    row, _, logged = _analyze_ending(sessions_old, outage_row=outage_row)
    assert row["composite_score"] is not None and row["overall_signal"] != "INSUFFICIENT DATA" and logged


def test_a_quote_later_than_the_last_bar_is_the_price_shown():
    now = datetime.now(timezone.utc)
    row, _, _ = _analyze_ending(7, {"regularMarketPrice": 91.5, "regularMarketTime": now.timestamp()})
    assert row["current_price"] == pytest.approx(91.5) and row["price_time"] == now.strftime("%Y-%m-%d %H:%M:%S") and row["composite_score"] is None


@pytest.mark.parametrize("last_bar, stopped", [(date(2026, 12, 18), False), (date(2026, 12, 17), True)], ids=["five sessions", "six sessions"])
def test_the_limit_counts_exchange_sessions_and_skips_holidays(last_bar, stopped):
    """Up to the close of 28 December NYSE was shut on Christmas Day, so 18 December is five sessions back."""
    frame = pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime([last_bar]))
    due = datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc).timestamp()
    with patch("quant.quant_signals.due_close_epoch", return_value=due), patch("quant.quant_signals.outage.current", return_value=None):
        assert last_bar_without_new_price("TSTSTOP", "USD", frame) == (last_bar if stopped else None)
