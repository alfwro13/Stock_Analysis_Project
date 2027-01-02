"""
tests/test_data_engine.py  ── DATA ENGINE UNIT TESTS

Covers the pure business logic in DataEngine that does not touch the network:
  - get_all_tickers: de-duplication, normalisation, ignored-ticker filtering
"""

import sqlite3
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

pytestmark = pytest.mark.usefixtures("every_day_is_a_session")

sys.path.insert(0, str(Path(__file__).parent.parent))


def _combined(*tickers):
    return {t: {"ticker": t} for t in tickers}


# ── nightly FX pair histories ─────────────────────────────────────────────────

def test_in_scope_fx_pairs_cover_account_and_native_currencies_but_not_the_base_or_universe_members():
    from data_engine import DataEngine

    with patch("accounts.accounts_engine.load_config", return_value={"ACCOUNT_CURRENCIES": ["GBP", "USD"]}), \
         patch("accounts.accounts_engine.native_currencies", return_value={"SAP.DE": "EUR", "VOD.L": "GBp"}):
        pairs = DataEngine.in_scope_fx_pairs(["SAP.DE", "VOD.L"])
    assert pairs == ["EURGBP=X", "USDGBP=X"]


def test_in_scope_fx_pairs_skips_a_pair_already_in_the_universe():
    from data_engine import DataEngine

    with patch("accounts.accounts_engine.load_config", return_value={"ACCOUNT_CURRENCIES": ["GBP", "USD"]}), \
         patch("accounts.accounts_engine.native_currencies", return_value={}):
        assert DataEngine.in_scope_fx_pairs(["USDGBP=X", "AAPL"]) == []


def test_update_all_data_downloads_fx_pair_histories_but_keeps_them_out_of_the_other_steps():
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    with patch.object(engine, "fetch_market_baseline"), patch.object(engine, "_rebuild_outdated_rows"), \
         patch.object(engine, "get_all_tickers", return_value=["AAPL"]), \
         patch.object(DataEngine, "in_scope_fx_pairs", return_value=["USDGBP=X"]), \
         patch.object(engine, "bulk_download_historical") as daily, \
         patch.object(engine, "bulk_download_intraday") as intraday, \
         patch.object(engine, "drip_feed_fundamentals") as fundamentals:
        engine.update_all_data()
    daily.assert_called_once_with(["AAPL", "USDGBP=X"])
    intraday.assert_called_once_with(["AAPL"])
    fundamentals.assert_called_once_with(["AAPL"])


def test_update_all_data_can_leave_the_fundamentals_drip_feed_to_the_caller():
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    with patch.object(engine, "fetch_market_baseline"), patch.object(engine, "_rebuild_outdated_rows"), \
         patch.object(engine, "get_all_tickers", return_value=["AAPL"]), \
         patch.object(DataEngine, "in_scope_fx_pairs", return_value=[]), \
         patch.object(engine, "bulk_download_historical"), \
         patch.object(engine, "bulk_download_intraday"), \
         patch.object(engine, "drip_feed_fundamentals") as fundamentals:
        engine.update_all_data(drip_feed=False)
    fundamentals.assert_not_called()


def test_universe_download_logs_one_timing_line_per_batch_and_a_summary(caplog):
    import logging
    import pandas as pd
    from data_engine import DataEngine

    frame = pd.DataFrame({"Close": [1.0]}, index=pd.DatetimeIndex(["2026-07-01"]))
    engine = DataEngine.__new__(DataEngine)
    tickers = [f"T{i}" for i in range(5)]
    with patch("data_engine.UNIVERSE_HISTORY_BATCH", 2), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=lambda batch, **k: {t: frame for t in batch}), \
         patch("data_engine.persist_daily_history", return_value=True), \
         patch.object(DataEngine, "_pace_universe_batch", return_value=0), \
         patch("data_engine.yahoo_rate_limit_trips", return_value=0), \
         patch.object(DataEngine, "_report_universe_history"), \
         patch("data_engine.profile_engine.record_universe_history_night"), \
         caplog.at_level(logging.INFO, logger="data_engine"):
        engine._bulk_download_universe(tickers)

    batches = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Universe history batch ")]
    assert len(batches) == 3
    assert batches[0].startswith("Universe history batch 1 (attempt 1, repair off): 2 tickers, download ")
    assert "pacing wait" in batches[0]
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Universe history timing: ")]
    assert len(summary) == 1 and "3 batches" in summary[0] and "per asset" in summary[0]


def test_universe_batches_repair_only_listings_outside_the_us():
    from data_engine import DataEngine

    with patch("data_engine.UNIVERSE_HISTORY_BATCH", 2):
        batches = DataEngine._universe_batches(["AAPL", "VOD.L", "BRK-B", "ALSEN.PA", "KO", "VNA.DE"])
    assert batches == [(["AAPL", "BRK-B"], False), (["KO"], False), (["VOD.L", "ALSEN.PA"], True), (["VNA.DE"], True)]


# ── market baseline files ─────────────────────────────────────────────────────

def _baseline_frame():
    import pandas as pd

    return pd.DataFrame(
        {"Open": [0.0, 101.0, 102.0], "High": [0.0, 102.0, 103.0], "Low": [0.0, 100.0, 101.0],
         "Close": [100.0, float("nan"), 104.0], "Volume": [0, 0, 0]},
        index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
    )


def _run_baseline_fetch(tmp_path, frames):
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_price_history", return_value=frames), \
         patch("data_engine.GiltDataService"), \
         patch("time_engine.is_market_open", return_value=False):
        engine.fetch_market_baseline()


def test_market_baseline_is_cleaned_and_written_atomically(tmp_path):
    import pandas as pd

    import daily_history_writer

    with patch("daily_history_writer.write_parquet_atomic", wraps=daily_history_writer.write_parquet_atomic) as writer:
        _run_baseline_fetch(tmp_path, {"^FTSE": _baseline_frame()})
    assert writer.call_args.args[1] == tmp_path / "FTSE_BASELINE.parquet"
    saved = pd.read_parquet(tmp_path / "FTSE_BASELINE.parquet")
    assert saved["Close"].tolist() == [100.0, 104.0]
    assert saved["Open"].iloc[0] == 100.0
    assert not list(tmp_path.glob("*.tmp"))
    assert not (tmp_path / "^FTSE.parquet").exists()


def test_market_baseline_applies_repairs_saved_under_the_real_ticker(tmp_path):
    import pandas as pd

    seen = []

    def repair(ticker, df):
        seen.append(ticker)
        return df.assign(Close=df["Close"] * 2) if ticker == "^GSPC" else df

    with patch("daily_history_writer.apply_saved_repairs", side_effect=repair):
        _run_baseline_fetch(tmp_path, {"^GSPC": _baseline_frame(), "^FTSE": _baseline_frame()})
    assert sorted(seen) == ["^FTSE", "^GSPC"]
    assert pd.read_parquet(tmp_path / "SP500_BASELINE.parquet")["Close"].tolist() == [200.0, 208.0]
    assert pd.read_parquet(tmp_path / "FTSE_BASELINE.parquet")["Close"].tolist() == [100.0, 104.0]


def test_market_baseline_failed_write_keeps_the_previous_file(tmp_path):
    import pandas as pd

    previous = pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.to_datetime(["2026-01-01", "2026-01-02"]))
    previous.to_parquet(tmp_path / "FTSE_BASELINE.parquet")
    with patch.object(pd.DataFrame, "to_parquet", side_effect=OSError("disk full")):
        _run_baseline_fetch(tmp_path, {"^FTSE": _baseline_frame()})
    pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "FTSE_BASELINE.parquet"), previous)
    assert not list(tmp_path.glob("*.tmp"))


def test_market_baseline_skips_missing_and_empty_downloads(tmp_path):
    import pandas as pd

    _run_baseline_fetch(tmp_path, {"^FTSE": pd.DataFrame(), "^GSPC": None})
    assert list(tmp_path.iterdir()) == []


# ── get_all_tickers ───────────────────────────────────────────────────────────

def test_get_all_tickers_deduplicates_portfolio_and_watchlist():
    """Ticker appearing in both portfolio and watchlist must appear only once."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": ["AAPL", "MSFT"]}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("AAPL")):
        tickers = engine.get_all_tickers()

    assert tickers.count("AAPL") == 1
    assert "MSFT" in tickers


def test_get_all_tickers_normalises_case():
    """Tickers are uppercased via normalize_ticker — mixed-case input must be normalised."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("aapl")):
        tickers = engine.get_all_tickers()

    assert "AAPL" in tickers


def test_get_all_tickers_excludes_ignored():
    """Tickers listed in IGNORED_TICKERS must not appear in the result."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": ["TSLA"]}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("TSLA", "AAPL")):
        tickers = engine.get_all_tickers()

    assert "TSLA" not in tickers
    assert "AAPL" in tickers


def test_get_all_tickers_excludes_tbill_synthetic_tickers():
    """TBILL-{txn_id} synthetic tickers aren't real Yahoo Finance symbols -- including one in the
    fetch universe produces a guaranteed-failing request every run (repeating 'possibly delisted'
    errors in production logs) for a ticker that can never have real market data."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("TBILL-606", "AAPL")):
        tickers = engine.get_all_tickers()

    assert "TBILL-606" not in tickers
    assert "AAPL" in tickers


def test_get_all_tickers_empty_inputs_returns_empty_list():
    """With empty portfolio, watchlist, and market ticker registry, result must be an empty list."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}), \
         patch("data_engine.get_registry_spot_future_tickers", return_value=[]):
        tickers = engine.get_all_tickers()

    assert tickers == []


def test_get_all_tickers_includes_market_registry_tickers():
    """Markets page tickers (market_ticker_registry) must be included so the index detail
    page's macro chart and technicals populate from the nightly download without requiring
    a manual per-ticker Refresh click."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}), \
         patch("data_engine.get_registry_spot_future_tickers", return_value=["^GSPC", "ES=F"]):
        tickers = engine.get_all_tickers()

    assert "^GSPC" in tickers
    assert "ES=F" in tickers


def test_get_all_tickers_excludes_ignored_registry_tickers():
    """A registry ticker on the Settings-page Ignored Tickers list must not be fetched."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": ["^GSPC"]}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}), \
         patch("data_engine.get_registry_spot_future_tickers", return_value=["^GSPC"]):
        tickers = engine.get_all_tickers()

    assert "^GSPC" not in tickers


def test_get_all_tickers_excludes_non_yahoo_registry_series_from_every_source():
    """UK10YG (FT/BoE gilt, no Yahoo listing) came back 404 four times a night from the Quantamental Analysis Engine:
    it must be dropped whether it arrives via the registry, the Watchlist, an account ledger or holdings."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": ["uk10yg", "MSFT"]}
    engine.account_tickers = ["UK10YG", "TBILL-606"]

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("UK10YG", "AAPL")), \
         patch("data_engine.get_registry_spot_future_tickers", return_value=["^GSPC", "UK10YG"]):
        tickers = engine.get_all_tickers()

    assert tickers == ["AAPL", "MSFT", "^GSPC"]


def test_get_all_tickers_with_the_seeded_registry_never_includes_uk10yg():
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}):
        tickers = engine.get_all_tickers()

    assert "UK10YG" not in tickers
    assert "^GSPC" in tickers


def test_get_all_tickers_result_is_sorted():
    """Output must be alphabetically sorted."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": ["MSFT"]}
    engine.account_tickers = []

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("ZM", "AAPL")):
        tickers = engine.get_all_tickers()

    assert tickers == sorted(tickers)


def test_get_all_tickers_includes_account_transaction_tickers():
    """Tickers that exist only in account_transactions (e.g. bought in an ISA, never
    watchlisted) must be included — regression test for the missing-Parquet bug."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = ["XUKX.L", "IGLG.L"]

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}):
        tickers = engine.get_all_tickers()

    assert "XUKX.L" in tickers
    assert "IGLG.L" in tickers


def test_get_all_tickers_deduplicates_account_tickers_with_portfolio():
    """An account-only ticker already present in combined holdings must appear once."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = ["AAPL", "MSFT"]

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": []}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value=_combined("AAPL")):
        tickers = engine.get_all_tickers()

    assert tickers.count("AAPL") == 1
    assert "MSFT" in tickers


def test_get_all_tickers_excludes_ignored_account_tickers():
    """IGNORED_TICKERS filtering must still apply to account-sourced tickers."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    engine.watchlist = {"watchlist": []}
    engine.account_tickers = ["XUKX.L", "BADTICKER"]

    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": ["BADTICKER"]}), \
         patch("accounts.accounts_engine.get_combined_holdings", return_value={}):
        tickers = engine.get_all_tickers()

    assert "BADTICKER" not in tickers
    assert "XUKX.L" in tickers


# ── __init__ sources the watchlist/account tickers from the DB, not JSON files ──

def test_init_populates_watchlist_from_db():
    """DataEngine() must source self.watchlist from get_watchlist_tickers(), not a JSON file."""
    from data_engine import DataEngine

    with patch("data_engine.get_watchlist_tickers", return_value=["NVDA", "AMD"]), \
         patch("data_engine.get_all_account_tickers", return_value=[]), \
         patch("data_engine.DataEngine._ensure_directories"):
        engine = DataEngine()

    assert engine.watchlist == {"watchlist": ["NVDA", "AMD"]}


def test_init_populates_account_tickers_from_db():
    """DataEngine() must source self.account_tickers from get_all_account_tickers()."""
    from data_engine import DataEngine

    with patch("data_engine.get_watchlist_tickers", return_value=[]), \
         patch("data_engine.get_all_account_tickers", return_value=["XUKX.L", "IGLG.L"]), \
         patch("data_engine.DataEngine._ensure_directories"):
        engine = DataEngine()

    assert engine.account_tickers == ["XUKX.L", "IGLG.L"]


# ── bulk_download_intraday: mutual funds have no intraday data ───────────────

def test_bulk_download_intraday_excludes_mutual_funds():
    """Mutual funds print one NAV/day and have no 5m bars — fetching them always returns
    empty and logs a misleading 'possibly delisted' error, so they must be filtered out
    before the Yahoo Finance call is even made."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)

    with patch("data_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={}) as mock_intraday:
        engine.bulk_download_intraday(["0P00018XAR.L", "AAPL"])

    mock_intraday.assert_called_once_with(["AAPL"], period="1d", interval="5m")


def test_bulk_download_intraday_skips_yahoo_call_when_all_mutual_funds():
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)

    with patch("data_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}), \
         patch("data_engine.yahoo_engine.get_intraday") as mock_intraday:
        engine.bulk_download_intraday(["0P00018XAR.L"])

    mock_intraday.assert_not_called()


# ── drip_feed_fundamentals: nightly universe fetch's fundamentals JSON writer ──

GOOD_INFO = {"quoteType": "EQUITY", "sector": "Technology"}

def test_drip_feed_fundamentals_writes_json_for_each_ticker(tmp_path):
    """Regression test for the same NameError('json' not defined) covered in
    test_fetch_and_save_data_writes_fundamentals_json, but for the nightly
    update_all_data() path — it swallows the error per-ticker (logs a warning),
    so a broken import here would silently drop every fundamentals refresh."""
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)

    with (
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value=GOOD_INFO) as info,
        patch("data_engine.yahoo_engine.get_trailing_cash_flow", return_value={"Free Cash Flow": 5.0}) as statement,
        patch("data_engine.time.sleep"),
    ):
        engine.drip_feed_fundamentals(["AAPL", "MSFT"])
        assert [c.kwargs for c in info.call_args_list] == [{"retry_rate_limit": True}] * 2
        assert [c.kwargs for c in statement.call_args_list] == [{"retry_rate_limit": True}] * 2

    import json as json_module
    for ticker in ("AAPL", "MSFT"):
        stored = json_module.loads((tmp_path / f"{ticker}.json").read_text())
        assert stored.pop("trailingCashFlowStatement")["free_cash_flow"] == 5.0
        assert stored == GOOD_INFO


def test_drip_feed_fundamentals_keeps_the_existing_dump_when_yahoo_answers_without_quote_type(tmp_path):
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    (tmp_path / "AAPL.json").write_text('{"quoteType": "EQUITY", "old": 1}')
    with (
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={"regularMarketPrice": 1}),
        patch("data_engine.time.sleep"),
    ):
        engine.drip_feed_fundamentals(["AAPL", "MSFT"])

    assert (tmp_path / "AAPL.json").read_text() == '{"quoteType": "EQUITY", "old": 1}'
    assert not (tmp_path / "MSFT.json").exists()


# ── load_or_fetch_daily_history ────────────────────────────────────────────────

class TestLoadOrFetchDailyHistory:

    def test_reads_existing_parquet_without_fetching(self, tmp_path):
        import pandas as pd
        from data_engine import load_or_fetch_daily_history

        df = pd.DataFrame(
            {"Open": [1.0], "High": [1.5], "Low": [0.9], "Close": [1.2], "Volume": [100]},
            index=pd.DatetimeIndex(["2026-01-01"]),
        )
        df.to_parquet(tmp_path / "AAPL.parquet", engine="pyarrow")

        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history") as mock_fetch,
        ):
            result = load_or_fetch_daily_history("AAPL")

        mock_fetch.assert_not_called()
        assert result is not None
        assert result["Close"].iloc[0] == 1.2

    def test_fetches_and_caches_when_parquet_missing(self, tmp_path):
        import pandas as pd
        from data_engine import load_or_fetch_daily_history

        fetched_df = pd.DataFrame(
            {"Open": [1.0], "High": [1.5], "Low": [0.9], "Close": [1.2], "Volume": [100]},
            index=pd.DatetimeIndex(["2026-01-01"]),
        )

        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history", return_value={"NEWTICK": fetched_df}) as mock_fetch,
        ):
            result = load_or_fetch_daily_history("NEWTICK")

        mock_fetch.assert_called_once_with(["NEWTICK"], period="2y", interval="1d", repair=True)
        assert result is not None
        assert result["Close"].iloc[0] == 1.2
        assert (tmp_path / "NEWTICK.parquet").exists()

    def test_returns_none_when_fetch_returns_empty(self, tmp_path):
        from data_engine import load_or_fetch_daily_history

        with (
            patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
            patch("data_engine.yahoo_engine.get_price_history", return_value={}),
        ):
            result = load_or_fetch_daily_history("MISSING")

        assert result is None
        assert not (tmp_path / "MISSING.parquet").exists()


# ── fetch_and_save_data: manual single-ticker refresh (details-page button) ────

def test_fetch_and_save_data_writes_fundamentals_json(tmp_path):
    """Regression test for a NameError('json' not defined) that broke the manual
    details-page refresh button: json.dump was called with no `import json`."""
    import pandas as pd
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    price_df = pd.DataFrame(
        {"Open": [1.0], "High": [1.5], "Low": [0.9], "Close": [1.2], "Volume": [100]},
        index=pd.DatetimeIndex(["2026-01-01"]),
    )

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path),
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"KO": price_df}),
        patch("data_engine.yahoo_engine.get_intraday", return_value={}),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={"quoteType": "EQUITY", "sector": "Consumer Defensive"}),
        patch("data_engine.yahoo_engine.get_trailing_cash_flow", return_value={}),
    ):
        result = engine.fetch_and_save_data("KO")

    assert result is True
    assert (tmp_path / "KO.json").exists()


def test_fetch_and_save_data_keeps_the_existing_dump_when_yahoo_answers_without_quote_type(tmp_path):
    import pandas as pd
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    price_df = pd.DataFrame(
        {"Open": [1.0], "High": [1.5], "Low": [0.9], "Close": [1.2], "Volume": [100]},
        index=pd.DatetimeIndex(["2026-01-01"]),
    )
    (tmp_path / "KO.json").write_text('{"quoteType": "EQUITY", "old": 1}')

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path),
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path), patch("config.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"KO": price_df}),
        patch("data_engine.yahoo_engine.get_intraday", return_value={}),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={"regularMarketPrice": 1}),
    ):
        engine.fetch_and_save_data("KO")

    assert (tmp_path / "KO.json").read_text() == '{"quoteType": "EQUITY", "old": 1}'


def test_fetch_and_save_data_skips_intraday_for_mutual_fund(tmp_path):
    """Same 'possibly delisted' log-noise bug as bulk_download_intraday, but for the
    manual single-ticker refresh path — a mutual fund has no 5m bars to fetch."""
    import pandas as pd
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    price_df = pd.DataFrame(
        {"Open": [1.0], "High": [1.5], "Low": [0.9], "Close": [1.2], "Volume": [100]},
        index=pd.DatetimeIndex(["2026-01-01"]),
    )

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path),
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"0P00018XAR.L": price_df}),
        patch("data_engine.get_mutual_fund_tickers", return_value={"0P00018XAR.L"}),
        patch("data_engine.yahoo_engine.get_intraday") as mock_intraday,
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={}),
    ):
        result = engine.fetch_and_save_data("0P00018XAR.L")

    assert result is True
    mock_intraday.assert_not_called()


# ── _drop_in_progress_last_bar / poisoned-history regression ───────────────────
# A manual or scheduled historical refresh triggered while a ticker's market is still open can
# have Yahoo return today's still-forming daily bar as the last row; alerts/intraday_orchestrator.py and
# alerts/intraday_bottom_engine.py then read that row as "previous close" via market_pulse_write.upsert_live_price,
# producing a wildly wrong 24h % change that fights with market_pulse_write.fetch_and_save_pulse's correct
# value. These tests cover the fix at its root: the daily history file must never be written with
# an in-progress bar as its last row.

def _ohlcv(dates, closes):
    import pandas as pd
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": [1_000_000] * len(closes)},
        index=pd.DatetimeIndex(dates),
    )


class TestDropInProgressLastBar:
    def test_trims_last_row_when_it_matches_live_feed_date(self):
        """Daily's last date must match BOTH the live feed's date AND today's real calendar date
        to be trimmed -- a hardcoded past date here would test a scenario that's no longer "still
        forming" as real time moves on (see is_daily_bar_still_forming's 2026-07-08 fix)."""
        from datetime import datetime, timedelta, timezone
        from daily_history_writer import _drop_in_progress_last_bar

        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        daily = _ohlcv([yesterday, today], [100.0, 105.0])  # today's bar is still-forming
        live = _ohlcv([f"{today} 09:30", f"{today} 10:00"], [104.0, 105.0])

        result = _drop_in_progress_last_bar(daily, live)

        assert len(result) == 1
        assert result["Close"].iloc[-1] == 100.0

    def test_keeps_last_row_when_daily_predates_live_feed(self):
        from daily_history_writer import _drop_in_progress_last_bar

        daily = _ohlcv(["2026-07-01", "2026-07-02"], [98.0, 100.0])  # genuinely completed close
        live = _ohlcv(["2026-07-06 09:30"], [105.0])

        result = _drop_in_progress_last_bar(daily, live)

        assert len(result) == 2
        assert result["Close"].iloc[-1] == 100.0

    def test_noop_when_no_live_data_available(self):
        import pandas as pd
        from daily_history_writer import _drop_in_progress_last_bar

        daily = _ohlcv(["2026-07-02", "2026-07-06"], [100.0, 105.0])

        assert len(_drop_in_progress_last_bar(daily, None)) == 2
        assert len(_drop_in_progress_last_bar(daily, pd.DataFrame())) == 2

    def test_noop_when_daily_has_fewer_than_two_rows(self):
        from daily_history_writer import _drop_in_progress_last_bar

        daily = _ohlcv(["2026-07-06"], [105.0])
        live = _ohlcv(["2026-07-06 09:30"], [105.0])

        assert len(_drop_in_progress_last_bar(daily, live)) == 1

    def test_keeps_last_row_when_ticker_exchange_confirmed_closed(self):
        """Regression test (found 2026-07-13): passing a ticker resolves its exchange via
        time_engine and consults is_market_open — a closed exchange must keep today's bar even
        though its date matches both the live feed's date and today's real calendar date."""
        from datetime import datetime, timezone
        from unittest.mock import patch as _patch
        from daily_history_writer import _drop_in_progress_last_bar

        today = datetime.now(timezone.utc).date().isoformat()
        daily = _ohlcv(["2026-07-01", today], [100.0, 105.0])
        live = _ohlcv([f"{today} 09:30", f"{today} 10:00"], [104.0, 105.0])

        with _patch("data_engine.time_engine.is_market_open", return_value=False) as mocked:
            result = _drop_in_progress_last_bar(daily, live, "AMD")

        mocked.assert_called_once_with("NYSE")
        assert len(result) == 2
        assert result["Close"].iloc[-1] == 105.0

    def test_trims_last_row_when_ticker_exchange_confirmed_open(self):
        """Same date collision as above, but with the exchange confirmed still open — the bar
        genuinely is still forming and must be trimmed."""
        from datetime import datetime, timezone
        from unittest.mock import patch as _patch
        from daily_history_writer import _drop_in_progress_last_bar

        today = datetime.now(timezone.utc).date().isoformat()
        daily = _ohlcv(["2026-07-01", today], [100.0, 105.0])
        live = _ohlcv([f"{today} 09:30", f"{today} 10:00"], [104.0, 105.0])

        with _patch("data_engine.time_engine.is_market_open", return_value=True):
            result = _drop_in_progress_last_bar(daily, live, "AMD")

        assert len(result) == 1
        assert result["Close"].iloc[-1] == 100.0


def test_bulk_download_historical_trims_in_progress_last_bar(tmp_path):
    """The bulk 2Y historical refresh must not persist today's still-forming bar as if it were
    a completed close — regression for the root cause of the AMD 24h-change flip-flop bug.
    NYSE is mocked open to isolate this from the exchange-open regression test below."""
    import pandas as pd
    from datetime import datetime, timedelta, timezone
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    today = datetime.now(timezone.utc).date().isoformat()
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    daily_df = _ohlcv([yesterday, today], [517.82, 560.86])
    live_df = _ohlcv([f"{today} 09:30", f"{today} 15:45"], [560.86, 566.0])

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"AMD": daily_df}),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_intraday", return_value={"AMD": live_df}),
        patch("data_engine.time_engine.is_market_open", return_value=True),
    ):
        engine.bulk_download_historical(["AMD"])

    saved = pd.read_parquet(tmp_path / "AMD.parquet")
    assert len(saved) == 1
    assert saved["Close"].iloc[-1] == 517.82


def test_bulk_download_historical_keeps_todays_close_when_exchange_already_closed(tmp_path):
    """Regression test (found 2026-07-13): a same-day fetch that happens AFTER the exchange has
    closed (e.g. the 22:30 nightly Quantamental Analysis Engine) produces the same date signature as a
    mid-session fetch — both daily and live feed dates equal today. Without an exchange-open
    signal, this wrongly trimmed the genuinely final close every night, permanently rolling
    stock_signals.current_price one trading day stale. With NYSE mocked closed, today's real
    close must be kept."""
    import pandas as pd
    from datetime import datetime, timedelta, timezone
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    today = datetime.now(timezone.utc).date().isoformat()
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    daily_df = _ohlcv([yesterday, today], [517.82, 560.86])
    live_df = _ohlcv([f"{today} 09:30", f"{today} 15:45"], [560.86, 566.0])

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"AMD": daily_df}),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_intraday", return_value={"AMD": live_df}),
        patch("data_engine.time_engine.is_market_open", return_value=False),
    ):
        engine.bulk_download_historical(["AMD"])

    saved = pd.read_parquet(tmp_path / "AMD.parquet")
    assert len(saved) == 2
    assert saved["Close"].iloc[-1] == 560.86


def test_bulk_download_historical_keeps_completed_close_unchanged(tmp_path):
    """When the refresh runs after close (no same-day live bar), the daily download is saved as-is."""
    import pandas as pd
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    daily_df = _ohlcv(["2026-07-01", "2026-07-02"], [538.16, 517.82])

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"AMD": daily_df}),
        patch("data_engine.yahoo_engine.get_intraday", return_value={}),
    ):
        engine.bulk_download_historical(["AMD"])

    saved = pd.read_parquet(tmp_path / "AMD.parquet")
    assert len(saved) == 2
    assert saved["Close"].iloc[-1] == 517.82


def test_fetch_and_save_data_trims_in_progress_last_bar(tmp_path):
    """Single-ticker manual refresh (details-page button / POST /api/data/refresh-single) must
    apply the same in-progress-bar guard as the bulk path."""
    import pandas as pd
    from datetime import datetime, timedelta, timezone
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    today = datetime.now(timezone.utc).date().isoformat()
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    daily_df = _ohlcv([yesterday, today], [517.82, 560.86])
    live_df = _ohlcv([f"{today} 09:30", f"{today} 15:45"], [560.86, 566.0])

    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path),
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_intraday", return_value={"AMD": live_df}),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"AMD": daily_df}),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={}),
        patch("data_engine.time_engine.is_market_open", return_value=True),
    ):
        result = engine.fetch_and_save_data("AMD")

    assert result is True
    saved = pd.read_parquet(tmp_path / "AMD.parquet")
    assert len(saved) == 1
    assert saved["Close"].iloc[-1] == 517.82


def test_fetch_and_save_data_drops_rows_without_close(tmp_path):
    import pandas as pd
    from data_engine import DataEngine

    engine = DataEngine.__new__(DataEngine)
    daily_df = pd.DataFrame(
        {"Open": [10.0, 11.0], "High": [10.0, 11.0], "Low": [10.0, 11.0],
         "Close": [10.0, float("nan")], "Volume": [100, 100]},
        index=pd.to_datetime(["2026-01-01", "2026-01-02"]),
    )
    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path),
        patch("data_engine.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_intraday", return_value={}),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZNAN": daily_df}),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={}),
        patch("data_engine.time_engine.is_market_open", return_value=False),
    ):
        assert engine.fetch_and_save_data("ZZNAN") is True

    saved = pd.read_parquet(tmp_path / "ZZNAN.parquet")
    assert saved["Close"].tolist() == [10.0]


def _settled_close_hours_ago(hours):
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def test_cache_only_missing_history_schedules_without_fetch(tmp_path):
    from data_engine import load_or_fetch_daily_history

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.yahoo_engine.get_price_history") as network, patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        assert load_or_fetch_daily_history("ZZCOLD", cache_only=True) is None
    network.assert_not_called()
    refresh.assert_called_once()
    assert refresh.call_args.args[0] == "daily:ZZCOLD"
    assert not (tmp_path / "ZZCOLD.parquet").exists()


def test_cache_only_stale_history_returns_last_good_after_failed_refresh(tmp_path):
    import os
    import time
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    path = tmp_path / "ZZSTALE.parquet"
    df = pd.DataFrame({"Close": [100.0]}, index=pd.to_datetime(["2026-01-01"]))
    df.to_parquet(path)
    os.utime(path, (time.time() - 86400, time.time() - 86400))
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.yahoo_engine.get_price_history", return_value={}), patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh, \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)):
        result = load_or_fetch_daily_history("ZZSTALE", cache_only=True)
        assert result["Close"].iloc[-1] == 100.0
        assert refresh.call_args.args[1]() is None
        pd.testing.assert_frame_equal(pd.read_parquet(path), df)


@pytest.mark.parametrize("ticker", ["TBILL-999", "PENSION-999", "GBP"])
def test_cache_only_history_never_refreshes_excluded_tickers(tmp_path, ticker):
    from data_engine import load_or_fetch_daily_history

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("config.load_config", return_value={"IGNORED_TICKERS": ["GBP"]}), patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        assert load_or_fetch_daily_history(ticker, cache_only=True) is None
    refresh.assert_not_called()


@pytest.mark.parametrize("market_open,expected_rows", [(True, 2), (False, 3)])
def test_history_refresh_preserves_completed_bar_rules(tmp_path, market_open, expected_rows):
    from datetime import datetime, timezone
    import pandas as pd
    from daily_history_writer import fetch_daily_history

    today = datetime.now(timezone.utc).date()
    df = pd.DataFrame({"Close": [10.0, 11.0, 12.0]}, index=pd.date_range(end=today, periods=3))
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZBAR": df}), patch("time_engine.is_market_open", return_value=market_open):
        fetched = fetch_daily_history("ZZBAR")
    assert len(fetched) == expected_rows
    assert len(pd.read_parquet(tmp_path / "ZZBAR.parquet")) == expected_rows


def test_history_refresh_drops_rows_without_close(tmp_path):
    import pandas as pd
    from daily_history_writer import fetch_daily_history

    df = pd.DataFrame(
        {"Close": [10.0, float("nan")], "Volume": [100, 100]},
        index=pd.to_datetime(["2026-01-01", "2026-01-02"]),
    )
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZNAN": df}), \
         patch("time_engine.is_market_open", return_value=False):
        fetched = fetch_daily_history("ZZNAN")

    saved = pd.read_parquet(tmp_path / "ZZNAN.parquet")
    assert fetched["Close"].tolist() == [10.0]
    pd.testing.assert_frame_equal(saved, fetched)


def test_cache_only_fresh_history_does_not_schedule_refresh(tmp_path):
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    pd.DataFrame({"Close": [10.0]}, index=pd.to_datetime(["2026-01-01"])).to_parquet(tmp_path / "ZZFRESH.parquet")
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        assert load_or_fetch_daily_history("ZZFRESH", cache_only=True)["Close"].iloc[-1] == 10.0
    refresh.assert_not_called()


def test_stale_daily_refresh_bypasses_partial_yahoo_memory_cache(tmp_path):
    import pandas as pd
    import os
    import time
    from datetime import datetime, timezone
    from data_engine import load_or_fetch_daily_history

    ticker = "ZZSETTLED"
    path = tmp_path / (ticker + ".parquet")
    today = datetime.now(timezone.utc).date()
    old = pd.DataFrame({"Close": [10.0, 11.0]}, index=pd.date_range(end=today, periods=2))
    old.to_parquet(path)
    os.utime(path, (time.time() - 86400, time.time() - 86400))
    settled = old.copy()
    settled.iloc[-1, 0] = 12.0
    def history(tickers, **kwargs):
        return {ticker: settled if kwargs.get("force_refresh") else old}
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.yahoo_engine.get_price_history", side_effect=history) as fetch, patch("time_engine.is_market_open", return_value=False), patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh, \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)):
        assert load_or_fetch_daily_history(ticker, cache_only=True)["Close"].iloc[-1] == 11.0
        assert refresh.call_args.args[1]()["Close"].iloc[-1] == 12.0
    fetch.assert_called_once_with([ticker], period="2y", interval="1d", force_refresh=True, repair=True)
    assert pd.read_parquet(path)["Close"].iloc[-1] == 12.0


def test_cache_only_history_rejects_symlink_outside_cache_root(tmp_path):
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    outside = tmp_path / "outside.parquet"
    pd.DataFrame({"Close": [99.0]}).to_parquet(outside)
    (cache_root / "ZZLINK.parquet").symlink_to(outside)
    with patch("data_engine.HISTORICAL_DIR", cache_root), patch("daily_history_writer.HISTORICAL_DIR", cache_root), patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        assert load_or_fetch_daily_history("ZZLINK", cache_only=True) is None
    refresh.assert_not_called()


def test_history_refresh_rejects_symlink_outside_cache_root(tmp_path):
    from daily_history_writer import fetch_daily_history

    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    outside = tmp_path / "outside.parquet"
    outside.write_bytes(b"unchanged")
    (cache_root / "ZZLINK.parquet").symlink_to(outside)
    with patch("data_engine.HISTORICAL_DIR", cache_root), patch("daily_history_writer.HISTORICAL_DIR", cache_root), patch("data_engine.yahoo_engine.get_price_history") as fetch:
        assert fetch_daily_history("ZZLINK") is None
    fetch.assert_not_called()
    assert outside.read_bytes() == b"unchanged"


@pytest.mark.parametrize("age", [0, 86400 * 3])
def test_intraday_history_reuses_only_fresh_file(tmp_path, age):
    import os
    import time
    import pandas as pd
    from data_engine import load_or_fetch_intraday_history

    path = tmp_path / "STEP4FRESH_intraday.parquet"
    df = pd.DataFrame({"Close": [10]}, index=pd.to_datetime(["2026-10-02 14:00"]))
    df.to_parquet(path)
    os.utime(path, (time.time() - age, time.time() - age))
    new = df * 2
    with patch("data_engine.INTRADAY_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={"STEP4FRESH": new}) as fetch:
        result = load_or_fetch_intraday_history("STEP4FRESH")
    assert result.iloc[-1]["Close"] == (10 if age == 0 else 20)
    assert fetch.call_count == (0 if age == 0 else 1)


def test_bulk_intraday_download_replaces_files_atomically(tmp_path):
    import pandas as pd
    from data_engine import DataEngine

    frame = pd.DataFrame({"Close": [10.0, float("nan"), 11.0]},
                         index=pd.to_datetime(["2026-10-02 14:00", "2026-10-02 14:05", "2026-10-02 14:10"]))
    engine = DataEngine.__new__(DataEngine)
    with patch("data_engine.INTRADAY_DIR", tmp_path), \
         patch("data_engine.get_mutual_fund_tickers", return_value=set()), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={"AAA": frame}):
        engine.bulk_download_intraday(["AAA"])
        assert pd.read_parquet(tmp_path / "AAA_intraday.parquet")["Close"].tolist() == [10.0, 11.0]
        with patch.object(pd.DataFrame, "to_parquet", side_effect=OSError("disk full")):
            engine.bulk_download_intraday(["AAA"])

    assert pd.read_parquet(tmp_path / "AAA_intraday.parquet")["Close"].tolist() == [10.0, 11.0]
    assert [p.name for p in tmp_path.iterdir()] == ["AAA_intraday.parquet"]


def test_intraday_history_uses_fetch_timestamp_not_rewrite_time(tmp_path):
    import time
    import pandas as pd
    from data_engine import load_or_fetch_intraday_history

    df = pd.DataFrame({"Close": [10]}, index=pd.to_datetime(["2026-10-02 14:00"]))
    df.attrs["yahoo_fetched_at"] = time.time() - 600
    df.to_parquet(tmp_path / "STEP4STAMP_intraday.parquet")
    with patch("data_engine.INTRADAY_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={}) as fetch:
        assert load_or_fetch_intraday_history("STEP4STAMP") is None
    fetch.assert_called_once()
    assert pd.read_parquet(tmp_path / "STEP4STAMP_intraday.parquet").iloc[-1]["Close"] == 10


def test_intraday_history_coalesces_concurrent_fetches_and_awaits(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import pandas as pd
    from data_engine import load_or_fetch_intraday_history

    entered, release = Event(), Event()
    df = pd.DataFrame({"Close": [10]}, index=pd.to_datetime(["2026-10-02 14:00"]))

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return {"STEP4SHARED": df}

    with patch("data_engine.INTRADAY_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_intraday", side_effect=fetch) as network:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(load_or_fetch_intraday_history, "STEP4SHARED")
            try:
                assert entered.wait(5)
                second = pool.submit(load_or_fetch_intraday_history, "STEP4SHARED")
                assert not first.done()
            finally:
                release.set()
            assert first.result(timeout=5).equals(df)
            assert second.result(timeout=5).equals(df)
    assert network.call_count == 1


@pytest.mark.parametrize("ticker", ["0P00018XAR.L", "../ESCAPE", "TBILL-123", "IGNORED"])
def test_intraday_history_exclusions_do_not_fetch(tmp_path, ticker):
    from data_engine import load_or_fetch_intraday_history

    with patch("data_engine.INTRADAY_DIR", tmp_path), \
         patch("utils.ignored_tickers_set", return_value={"IGNORED"}), \
         patch("data_engine.yahoo_engine.get_intraday") as fetch:
        assert load_or_fetch_intraday_history(ticker) is None
    fetch.assert_not_called()


@pytest.mark.parametrize("outside_directory", ["outside", "cache-sibling"])
def test_intraday_history_rejects_symlink_escape(tmp_path, outside_directory):
    from data_engine import load_or_fetch_intraday_history

    root = tmp_path / "cache"
    root.mkdir()
    outside_root = tmp_path / outside_directory
    outside_root.mkdir()
    outside = outside_root / "outside.parquet"
    outside.write_text("untouched")
    (root / "STEP4ESCAPE_intraday.parquet").symlink_to(outside)
    with patch("data_engine.INTRADAY_DIR", root), \
         patch("data_engine.yahoo_engine.get_intraday") as fetch:
        assert load_or_fetch_intraday_history("STEP4ESCAPE") is None
    fetch.assert_not_called()
    assert outside.read_text() == "untouched"


@pytest.mark.parametrize("written_after_close,expected_refreshes", [(True, 0), (False, 1)])
def test_cache_only_history_refreshes_only_when_latest_session_missing(tmp_path, written_after_close, expected_refreshes):
    import os
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    path = tmp_path / "ZZSESSION.parquet"
    pd.DataFrame({"Close": [10.0]}, index=pd.to_datetime(["2026-01-01"])).to_parquet(path)
    settled = _settled_close_hours_ago(30)
    mtime = settled.timestamp() + (60 if written_after_close else -60)
    os.utime(path, (mtime, mtime))
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_settled_session_close_utc", return_value=settled), \
         patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        assert load_or_fetch_daily_history("ZZSESSION", cache_only=True)["Close"].iloc[-1] == 10.0
    assert refresh.call_count == expected_refreshes


def test_navigation_history_refresh_applies_saved_repairs_and_bar_cleaning(tmp_path):
    import pandas as pd
    from daily_history_writer import fetch_daily_history

    index = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"])
    downloaded = pd.DataFrame({
        "Open": [10.0, 0.0, 120.0], "High": [11.0, 0.0, 130.0], "Low": [9.0, 0.0, 110.0],
        "Close": [10.5, 11.5, 125.0], "Volume": [100, 100, 100],
    }, index=index)
    repairs = {"ZZREPAIR": {
        "2026-01-07": {"Open": 12.0, "High": 13.0, "Low": 11.0, "Close": 12.5, "Volume": 90},
        "_removed_dates": ["2026-01-05"],
    }}
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZREPAIR": downloaded}), \
         patch("time_engine.is_market_open", return_value=False), \
         patch("ops.price_repair_engine._saved_repairs", return_value=repairs):
        fetched = fetch_daily_history("ZZREPAIR", force_refresh=True)

    saved = pd.read_parquet(tmp_path / "ZZREPAIR.parquet")
    pd.testing.assert_frame_equal(saved, fetched)
    assert list(saved.index) == list(index[1:])
    assert saved.loc["2026-01-06", ["Open", "High", "Low"]].tolist() == [11.5, 11.5, 11.5]
    assert saved.loc["2026-01-07", "Close"] == 12.5


def test_awaited_refresh_is_not_starved_by_full_background_queue():
    from threading import Event
    from helpers import cache_refresh_helpers as refresh_helpers

    release = Event()
    def stalled():
        release.wait(10)
        return True
    background = []
    try:
        for i in range(100):
            future = refresh_helpers._submit(f"zz-saturate:{i}", stalled, force=False, awaited=False)
            if future is None:
                break
            background.append(future)
        assert future is None
        awaited = refresh_helpers.submit_cache_refresh("zz-saturate-awaited", lambda: 1.25)
        assert awaited.result(timeout=5) == 1.25
        assert not release.is_set()
    finally:
        release.set()
        for future in background:
            future.result(timeout=10)


def test_awaited_refresh_promotes_queued_background_job():
    from threading import Event
    from helpers import cache_refresh_helpers as refresh_helpers

    release = Event()
    ran = []
    def stalled():
        release.wait(10)
        return True
    blockers = [refresh_helpers._submit(f"zz-block:{i}", stalled, force=False, awaited=False) for i in range(2)]
    queued = refresh_helpers._submit("zz-promote", lambda: ran.append("background") or True, force=False, awaited=False)
    try:
        promoted = refresh_helpers.submit_cache_refresh("zz-promote", lambda: ran.append("awaited") or 2.0)
        assert promoted.result(timeout=5) == 2.0
        assert queued.cancelled()
        assert ran == ["awaited"]
    finally:
        release.set()
        for future in blockers:
            future.result(timeout=10)


def test_await_cache_refresh_returns_the_result():
    from helpers import cache_refresh_helpers as refresh_helpers

    assert refresh_helpers.await_cache_refresh("zz-await-ok", lambda: 3.5) == 3.5


def test_await_cache_refresh_gives_up_on_a_stuck_refresh(monkeypatch):
    from threading import Event
    from helpers import cache_refresh_helpers as refresh_helpers

    release = Event()
    monkeypatch.setattr(refresh_helpers, "CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS", 0.2)
    try:
        assert refresh_helpers.await_cache_refresh("zz-await-stuck", lambda: release.wait(10) or 1.0) is None
        assert not release.is_set()
    finally:
        release.set()
        refresh_helpers._pending["zz-await-stuck"].result(timeout=10)


# ── universe history refresh ──────────────────────────────────────────────────

def _universe_engine():
    from data_engine import DataEngine

    return DataEngine.__new__(DataEngine)


@pytest.fixture(autouse=True)
def universe_notify():
    """No test sleeps for the universe step's pacing or sends a real notification; the pacing tests set their own values."""
    with patch("data_engine.UNIVERSE_HISTORY_MIN_BATCH_SECONDS", 0), patch("data_engine.UNIVERSE_HISTORY_SETTLE_SECONDS", 0), \
         patch("data_engine.notify") as notify:
        yield notify


def test_universe_history_pool_is_scored_tickers_outside_nightly_ignored_and_synthetic():
    engine = _universe_engine()
    with patch("data_engine.load_config", return_value={"IGNORED_TICKERS": ["DEAD"]}), \
         patch.object(engine, "get_all_tickers", return_value=["AAPL", "MSFT"]), \
         patch("data_engine.QuantEngine._scan_scope", return_value=None), \
         patch("data_engine.get_stock_signal_tickers",
               return_value=["aapl", "NVDA", "dead", "TBILL-7", "PENSION-2", "NVDA", "VOD.L"]):
        assert engine.get_universe_history_pool() == ["NVDA", "VOD.L"]


def test_universe_history_pool_skips_tickers_the_quant_scan_no_longer_refreshes():
    engine = _universe_engine()
    with patch("data_engine.load_config", return_value={}), \
         patch.object(engine, "get_all_tickers", return_value=["AAPL"]), \
         patch.object(engine, "in_scope_fx_pairs", return_value=[]), \
         patch("data_engine.QuantEngine._scan_scope", return_value={"AAPL", "NVDA", "EURGBP=X", "VOD.L"}), \
         patch("data_engine.get_stock_signal_tickers",
               return_value=["AAPL", "NVDA", "PAVE", "SND.DE", "EURGBP=X", "VOD.L"]):
        assert engine.get_universe_history_pool() == ["EURGBP=X", "NVDA", "VOD.L"]


def test_universe_history_pool_is_not_narrowed_when_the_scan_scope_is_unavailable():
    engine = _universe_engine()
    with patch("data_engine.load_config", return_value={}), \
         patch.object(engine, "get_all_tickers", return_value=[]), \
         patch("data_engine.QuantEngine._scan_scope", return_value=None), \
         patch("data_engine.get_stock_signal_tickers", return_value=["PAVE", "NVDA"]):
        assert engine.get_universe_history_pool() == ["NVDA", "PAVE"]


def test_universe_history_is_downloaded_in_batches_without_live_bars(tmp_path):
    import pandas as pd

    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])

    def fake_history(batch, **kwargs):
        assert kwargs["force_refresh"] is True
        return {t: frame.copy() for t in batch if t != "GONE"}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.UNIVERSE_HISTORY_BATCH", 2), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history) as history, \
         patch("data_engine.yahoo_engine.get_intraday") as intraday:
        engine.bulk_download_historical([], universe=["AAA", "BBB", "GONE", "CCC", "DDD"])

    assert [c.args[0] for c in history.call_args_list] == [["AAA", "BBB"], ["GONE", "CCC"], ["DDD"], ["GONE"]]
    intraday.assert_not_called()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["AAA.parquet", "BBB.parquet", "CCC.parquet", "DDD.parquet"]
    assert pd.read_parquet(tmp_path / "AAA.parquet")["Close"].tolist() == [10.0, 11.0]


def test_universe_download_repairs_only_london_batches_and_keeps_it_on_retry(tmp_path):
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    engine = _universe_engine()
    calls = []

    def fake_history(batch, **kwargs):
        calls.append((list(batch), kwargs["repair"]))
        return {t: frame.copy() for t in batch if t not in {"GONE", "GONE.L"}}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.UNIVERSE_HISTORY_BATCH", 2), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history), \
         patch("data_engine.yahoo_engine.get_intraday") as intraday:
        engine.bulk_download_historical([], universe=["AAA", "BBB.L", "GONE.L", "CCC", "GONE", "DDD.L"])

    assert calls == [
        (["AAA", "CCC"], False), (["GONE"], False), (["BBB.L", "GONE.L"], True), (["DDD.L"], True),
        (["GONE"], False), (["GONE.L"], True),
    ]
    intraday.assert_not_called()


def test_the_history_writers_ask_yahoo_for_repaired_bars_and_the_baselines_do_not(tmp_path):
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    engine = _universe_engine()
    calls = []

    def fake_history(tickers, **kwargs):
        calls.append((tuple(tickers), kwargs.get("repair", False)))
        return {t: frame.copy() for t in tickers}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={}), \
         patch("data_engine.get_mutual_fund_tickers", return_value=set()), \
         patch("data_engine.GiltDataService"):
        engine.bulk_download_historical(["AAA"], universe=["BBB", "CCC.L"])
        engine.fetch_market_baseline()

    repair_by_first_ticker = {tickers[0]: repair for tickers, repair in calls}
    assert repair_by_first_ticker["AAA"] is True
    assert repair_by_first_ticker["BBB"] is False
    assert repair_by_first_ticker["CCC.L"] is True
    assert repair_by_first_ticker["^GSPC"] is False


def test_universe_history_runs_the_shared_cleaning_path(tmp_path):
    import pandas as pd
    from datetime import datetime, timedelta, timezone

    engine = _universe_engine()
    today = datetime.now(timezone.utc).date()
    frame = _ohlcv([(today - timedelta(days=1)).isoformat(), today.isoformat()], [10.0, 11.0])

    for market_open, expected in ((True, [10.0]), (False, [10.0, 11.0])):
        with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
             patch("data_engine.time_engine.is_market_open", return_value=market_open), \
             patch("data_engine.yahoo_engine.get_price_history", return_value={"AAA": frame.copy()}):
            engine.bulk_download_historical([], universe=["AAA"])
        assert pd.read_parquet(tmp_path / "AAA.parquet")["Close"].tolist() == expected


def test_universe_history_failed_batch_does_not_stop_later_batches_and_is_retried(tmp_path):
    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    calls = []

    def fake_history(batch, **kwargs):
        calls.append(batch)
        if len(calls) == 1:
            raise RuntimeError("429")
        return {t: frame.copy() for t in batch}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.UNIVERSE_HISTORY_BATCH", 1), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history):
        engine.bulk_download_historical([], universe=["AAA", "BBB"])

    assert calls == [["AAA"], ["BBB"], ["AAA"]]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["AAA.parquet", "BBB.parquet"]


def _universe_download(tmp_path, universe, answers):
    """Runs the universe step with `answers(batch, repair)` as Yahoo; returns the (batch, repair, dividends) calls."""
    calls = []

    def fake_history(batch, **kwargs):
        calls.append((list(batch), kwargs["repair"], kwargs["dividends"]))
        return answers(batch, kwargs["repair"])

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history):
        _universe_engine().bulk_download_historical([], universe=universe)
    return calls


FULL_WEEK = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]


def test_universe_history_asks_again_with_repair_for_us_tickers_that_lack_sessions(tmp_path, universe_notify):
    """A session Yahoo leaves out of one ticker comes back as a row without a Close when another ticker of the batch has it."""
    full, gappy = _ohlcv(FULL_WEEK, [10.0, 11.0, 12.0, 13.0, 14.0]), _ohlcv(FULL_WEEK, [10.0, 11.0, float("nan"), float("nan"), 12.0])
    lacking = {"LARK", "EURUSD=X", "^GSPC", "VOD.L"}

    calls = _universe_download(tmp_path, ["AAPL", "EURUSD=X", "LARK", "VOD.L", "^GSPC"],
                               lambda batch, repair: {t: (gappy if t in lacking and batch != ["LARK"] else full).copy() for t in batch})

    assert calls == [(["AAPL", "EURUSD=X", "LARK", "^GSPC"], False, True), (["VOD.L"], True, True), (["LARK"], True, True)]
    assert {t: len(pd.read_parquet(tmp_path / f"{t}.parquet")) for t in ("AAPL", "LARK", "EURUSD=X", "VOD.L")} == {"AAPL": 5, "LARK": 5, "EURUSD=X": 3, "VOD.L": 3}
    universe_notify.assert_not_called()


def test_universe_history_asks_again_with_repair_for_us_tickers_with_a_lasting_price_jump(tmp_path):
    """A reverse split whose older bars Yahoo left unadjusted: the repaired answer is kept when it has fewer jumps and is not much shorter."""
    raw, adjusted = _ohlcv(FULL_WEEK, [1.0, 1.0, 10.0, 10.0, 10.0]), _ohlcv(FULL_WEEK, [10.0] * 5)
    repaired = {"FIXED": adjusted, "SHORT": adjusted.iloc[1:], "REAL": raw}

    calls = _universe_download(tmp_path, ["AAPL", "FIXED", "REAL", "SHORT"],
                               lambda batch, repair: {t: (repaired[t] if repair else adjusted if t == "AAPL" else raw).copy() for t in batch})

    assert calls[-1] == (["FIXED", "REAL", "SHORT"], True, True) and len(calls) == 2
    first = {t: pd.read_parquet(tmp_path / f"{t}.parquet")["Close"].iloc[0] for t in ("AAPL", "FIXED", "REAL", "SHORT")}
    assert first == {"AAPL": 10.0, "FIXED": 10.0, "REAL": 1.0, "SHORT": 10.0}


def _long_history(closes):
    return _ohlcv(pd.bdate_range(end="2026-12-04", periods=len(closes)), closes)


def test_universe_history_repairs_a_jump_that_has_left_the_momentum_window(tmp_path):
    raw = _long_history([1.0] * 20 + [10.0] * 380)

    calls = _universe_download(tmp_path, ["OLD"], lambda batch, repair: {t: (_long_history([10.0] * 400) if repair else raw).copy() for t in batch})

    assert [c[:2] for c in calls] == [(["OLD"], False), (["OLD"], True)]
    assert pd.read_parquet(tmp_path / "OLD.parquet")["Close"].min() == 10.0


@pytest.mark.parametrize("lost, adopted", [(5, True), (6, False)])
def test_universe_history_takes_the_repaired_answer_that_keeps_only_the_real_jump(tmp_path, lost, adopted):
    raw = _long_history([1.0] * 100 + [10.0] * 290 + [50.0] * 10)
    fixed = _long_history([10.0] * 390 + [50.0] * 10).iloc[lost:]

    _universe_download(tmp_path, ["TWO"], lambda batch, repair: {t: (fixed if repair else raw).copy() for t in batch})

    assert pd.read_parquet(tmp_path / "TWO.parquet")["Close"].min() == (10.0 if adopted else 1.0)


def test_universe_history_repair_limit_drops_tickers_without_a_price_jump_first(tmp_path):
    gappy = _ohlcv([FULL_WEEK[0], FULL_WEEK[4]], [10.0, 14.0])
    jumping = _ohlcv(FULL_WEEK, [1.0, 1.0, 10.0, 10.0, 10.0])
    with patch("data_engine.UNIVERSE_HISTORY_MAX_GAP_REPAIRS", 2), \
         patch("data_engine.average_value_traded", return_value={"AAA": 9.0, "BBB": 1.0, "CCC": 2.0}):
        calls = _universe_download(tmp_path, ["AAA", "BBB", "CCC"],
                                   lambda batch, repair: {t: (gappy if t == "AAA" else jumping).copy() for t in batch})

    assert calls[-1][:2] == (["BBB", "CCC"], True)


def test_universe_history_held_ticker_earns_no_strike_and_is_not_asked_a_third_time(tmp_path, universe_notify):
    _long_history([10.0] * 100).to_parquet(tmp_path / "HELD.parquet")
    raw = _long_history([1.0] * 50 + [10.0] * 50)

    calls, strikes = _rejecting_night(tmp_path, ["HELD"], lambda batch, rejected: {"HELD": raw.copy()})

    assert calls == [(["HELD"], False), (["HELD"], True)]
    strikes.assert_called_once_with([])
    assert pd.read_parquet(tmp_path / "HELD.parquet")["Close"].min() == 10.0
    universe_notify.assert_not_called()


@pytest.mark.parametrize("second_answer", [{}, "raises"])
def test_universe_history_keeps_the_first_answer_when_the_repaired_one_does_not_come(tmp_path, universe_notify, second_answer):
    gappy = _ohlcv([FULL_WEEK[0], FULL_WEEK[4]], [10.0, 14.0])

    def answers(batch, repair):
        if repair and second_answer == "raises":
            raise RuntimeError("Yahoo down")
        return {} if repair else {t: gappy.copy() for t in batch}

    calls = _universe_download(tmp_path, ["LARK"], answers)

    assert [c[:2] for c in calls] == [(["LARK"], False), (["LARK"], True)]
    assert len(pd.read_parquet(tmp_path / "LARK.parquet")) == 2
    universe_notify.assert_not_called()


def test_universe_history_keeps_a_storable_first_answer_over_a_longer_one_with_impossible_prices(tmp_path):
    gappy, broken = _ohlcv([FULL_WEEK[0], FULL_WEEK[4]], [10.0, 14.0]), _ohlcv(FULL_WEEK, [-10.0, -11.0, -12.0, -13.0, 14.0])

    _universe_download(tmp_path, ["LARK"], lambda batch, repair: {t: (broken if repair else gappy).copy() for t in batch})

    assert pd.read_parquet(tmp_path / "LARK.parquet")["Close"].tolist() == [10.0, 14.0]


def test_universe_history_keeps_the_stored_bar_of_a_session_yahoo_leaves_out_of_every_ticker(tmp_path):
    """Yahoo omits one finished session for the whole market: tickers that hold it need no repaired download, however many they are."""
    for ticker in ("AAA", "BBB", "CCC"):
        _ohlcv(FULL_WEEK[:4], [10.0, 11.0, 12.0, 13.0]).to_parquet(tmp_path / f"{ticker}.parquet")
    answer = _ohlcv([*FULL_WEEK[:3], FULL_WEEK[4]], [10.0, 11.0, 12.0, 14.0])

    calls = _universe_download(tmp_path, ["AAA", "BBB", "CCC", "NEW"], lambda batch, repair: {t: answer.copy() for t in batch})

    assert [c[:2] for c in calls] == [(["AAA", "BBB", "CCC", "NEW"], False), (["NEW"], True)]
    for ticker in ("AAA", "BBB", "CCC"):
        assert pd.read_parquet(tmp_path / f"{ticker}.parquet")["Close"].tolist() == [10.0, 11.0, 12.0, 13.0, 14.0]


def test_universe_history_asks_again_for_the_most_traded_gapped_tickers_up_to_the_limit(tmp_path, caplog):
    gappy = _ohlcv([FULL_WEEK[0], FULL_WEEK[4]], [10.0, 14.0])
    with patch("data_engine.UNIVERSE_HISTORY_MAX_GAP_REPAIRS", 2), \
         patch("data_engine.average_value_traded", return_value={"AAA": 5.0, "CCC": 9.0, "DDD": 7.0}):
        calls = _universe_download(tmp_path, ["AAA", "BBB", "CCC", "DDD"], lambda batch, repair: {t: gappy.copy() for t in batch})
    assert calls[-1][:2] == (["CCC", "DDD"], True) and len(calls) == 2
    assert all((tmp_path / f"{t}.parquet").exists() for t in ("AAA", "BBB", "CCC", "DDD"))
    assert "2 more US assets lack sessions" in caplog.text


def test_universe_history_counts_a_displaced_ticker_that_cannot_be_stored_once(tmp_path, caplog):
    gappy = _ohlcv([FULL_WEEK[0], FULL_WEEK[4]], [10.0, 14.0])
    with patch("data_engine.UNIVERSE_HISTORY_MAX_GAP_REPAIRS", 2), \
         patch("data_engine.average_value_traded", return_value={"AAA": 5.0, "BBB": 9.0, "CCC": 1.0}), \
         patch("data_engine.UNIVERSE_HISTORY_MIN_WRITTEN", 0.1), \
         patch("data_engine.persist_daily_history", side_effect=lambda ticker, df, live: ticker != "CCC"):
        calls = _universe_download(tmp_path, ["AAA", "BBB", "CCC"], lambda batch, repair: {t: gappy.copy() for t in batch})
    assert [c[:2] for c in calls] == [(["AAA", "BBB", "CCC"], False), (["CCC"], False), (["AAA", "BBB"], True)]
    assert "1 more US assets lack sessions" in caplog.text


def test_universe_history_is_downloaded_when_the_value_traded_cannot_be_read(tmp_path):
    frame = _ohlcv(FULL_WEEK, [10.0, 11.0, 12.0, 13.0, 14.0])
    with patch("data_engine.average_value_traded", side_effect=sqlite3.OperationalError("database is locked")):
        _universe_download(tmp_path, ["AAA"], lambda batch, repair: {t: frame.copy() for t in batch})
    assert (tmp_path / "AAA.parquet").exists()


def test_universe_history_one_ticker_that_cannot_be_stored_does_not_stop_the_batch(tmp_path):
    frame = _ohlcv(FULL_WEEK, [10.0, 11.0, 12.0, 13.0, 14.0])
    stored = []

    def persist(ticker, df, df_live):
        if ticker == "AAA":
            raise ValueError("bad frame")
        stored.append(ticker)
        return True

    with patch("data_engine.persist_daily_history", side_effect=persist), \
         patch("data_engine.UNIVERSE_HISTORY_MIN_WRITTEN", 0.1), \
         patch("data_engine.profile_engine.record_universe_history_night") as strikes:
        _universe_download(tmp_path, ["AAA", "BBB", "GONE"], lambda batch, repair: {t: frame.copy() for t in batch if t != "GONE"})
    assert stored == ["BBB"]
    strikes.assert_called_once_with(["GONE"])


def test_universe_history_pool_leaves_out_the_fx_pairs_the_nightly_step_downloads():
    """The nightly step stores them with repair; a second download without it drops bars such as 1 January."""
    engine = _universe_engine()
    with patch("data_engine.load_config", return_value={}), \
         patch.object(engine, "get_all_tickers", return_value=["AAPL"]), \
         patch.object(engine, "in_scope_fx_pairs", return_value=["USDGBP=X"]) as pairs, \
         patch("data_engine.QuantEngine._scan_scope", return_value=None), \
         patch("data_engine.get_stock_signal_tickers", return_value=["NVDA", "USDGBP=X", "EURUSD=X"]):
        assert engine.get_universe_history_pool() == ["EURUSD=X", "NVDA"]
    pairs.assert_called_once_with(["AAPL"])


def test_universe_history_retries_what_yahoo_did_not_answer_once_not_forever(tmp_path):
    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    nan_frame = frame.copy()
    nan_frame[["Open", "High", "Low", "Close"]] = float("nan")

    def fake_history(batch, **kwargs):
        return {t: (nan_frame.copy() if t == "FAILED" else frame.copy()) for t in batch if t != "ABSENT"}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history) as history:
        engine.bulk_download_historical([], universe=["AAA", "ABSENT", "FAILED"])

    assert [c.args[0] for c in history.call_args_list] == [["AAA", "ABSENT", "FAILED"], ["ABSENT", "FAILED"]]
    assert [p.name for p in tmp_path.iterdir()] == ["AAA.parquet"]


def test_universe_history_waits_out_the_cooldown_and_settles_after_a_rate_limit_trip(tmp_path):
    from unittest.mock import MagicMock

    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    trips = [4]
    events = []
    fake_time = MagicMock()
    fake_time.monotonic.return_value = 0.0
    fake_time.sleep.side_effect = lambda s: events.append(("sleep", s))

    def fake_history(batch, **kwargs):
        events.append(("batch", batch))
        if batch == ["AAA"] and len(events) == 1:
            trips[0] += 1
            return {}
        return {t: frame.copy() for t in batch}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.UNIVERSE_HISTORY_BATCH", 1), \
         patch("data_engine.UNIVERSE_HISTORY_SETTLE_SECONDS", 7), \
         patch("data_engine.yahoo_rate_limit_trips", side_effect=lambda: trips[0]), \
         patch("data_engine.wait_for_yahoo_rate_limit_reset", side_effect=lambda: events.append(("cooldown",))), \
         patch("data_engine.time", fake_time), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history):
        engine.bulk_download_historical([], universe=["AAA", "BBB"])

    assert events == [
        ("batch", ["AAA"]), ("cooldown",), ("sleep", 7), ("batch", ["BBB"]), ("batch", ["AAA"]),
    ]


def test_universe_history_starts_batches_at_least_the_minimum_batch_time_apart(tmp_path):
    import time

    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    started = []

    def fake_history(batch, **kwargs):
        started.append(time.monotonic())
        return {t: frame.copy() for t in batch}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), patch("data_engine.UNIVERSE_HISTORY_BATCH", 1), \
         patch("data_engine.UNIVERSE_HISTORY_MIN_BATCH_SECONDS", 0.2), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history):
        engine.bulk_download_historical([], universe=["AAA", "BBB", "CCC"])

    assert len(started) == 3
    assert all(later - earlier >= 0.19 for earlier, later in zip(started, started[1:]))


def test_universe_history_raises_one_degraded_alert_when_the_retry_still_leaves_a_short_write(tmp_path, universe_notify):
    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    trips = [0]

    def fake_history(batch, **kwargs):
        trips[0] += 1
        return {t: frame.copy() for t in batch if t != "GONE"}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_rate_limit_trips", side_effect=lambda: trips[0]), \
         patch("data_engine.wait_for_yahoo_rate_limit_reset"), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history):
        engine.bulk_download_historical([], universe=["AAA", "BBB", "GONE"])

    universe_notify.assert_called_once()
    source, message_type, text = universe_notify.call_args.args
    assert (source, message_type) == ("universe_history_degraded", "Warning")
    assert universe_notify.call_args.kwargs == {"level": "warning"}
    assert "2 of 3 assets (66.7%)" in text and "Not written: GONE." in text and "rate-limited the step 2 time(s)" in text


def test_universe_history_a_healthy_night_stays_quiet(tmp_path, universe_notify):
    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=lambda batch, **kw: {t: frame.copy() for t in batch}):
        engine.bulk_download_historical([], universe=["AAA", "BBB"])

    universe_notify.assert_not_called()


def test_universe_history_report_threshold_is_a_share_of_the_pool(universe_notify):
    from data_engine import DataEngine

    DataEngine._report_universe_history(99, 100, ["X"], 0)
    universe_notify.assert_not_called()
    DataEngine._report_universe_history(98, 100, [f"T{i}" for i in range(12)], 1)
    universe_notify.assert_called_once()
    assert "Not written: T0, T1, T2, T3, T4, T5, T6, T7, T8, T9, ...." in universe_notify.call_args.args[2]


def test_read_only_history_returns_stale_file_without_queueing_a_refresh(tmp_path):
    import os
    import time
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    path = tmp_path / "ZZSTALE.parquet"
    pd.DataFrame({"Close": [100.0]}, index=pd.to_datetime(["2026-01-01"])).to_parquet(path)
    os.utime(path, (time.time() - 86400, time.time() - 86400))
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("helpers.cache_refresh_helpers.request_cache_refresh") as background, \
         patch("helpers.cache_refresh_helpers.submit_cache_refresh") as awaited, \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)):
        assert load_or_fetch_daily_history("ZZSTALE", cache_only=True, read_only=True)["Close"].iloc[-1] == 100.0
        assert load_or_fetch_daily_history("ZZMISSING", read_only=True) is None
    background.assert_not_called()
    awaited.assert_not_called()


# ── history exchange resolution ───────────────────────────────────────────────

def _history_ending_today(rows=3):
    import pandas as pd
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).date()
    return pd.DataFrame({"Close": [10.0 + i for i in range(rows)]}, index=pd.date_range(end=today, periods=rows))


@pytest.mark.parametrize("ticker,session_open,expected_rows", [
    ("^FTSE", "LSE", 2),
    ("^FTSE", "NYSE", 3),
    ("^N225", "TSE", 2),
    ("^N225", "NYSE", 3),
    ("AAPL", "NYSE", 2),
    ("VOD.L", "LSE", 2),
])
def test_in_progress_trim_follows_the_tickers_own_exchange(ticker, session_open, expected_rows):
    from daily_history_writer import prepare_daily_history

    with patch("time_engine.is_market_open", side_effect=lambda exchange: exchange == session_open), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        assert len(prepare_daily_history(ticker, _history_ending_today(), None)) == expected_rows


def test_in_progress_trim_with_live_feed_follows_the_tickers_own_exchange():
    import pandas as pd
    from daily_history_writer import prepare_daily_history

    daily = _history_ending_today()
    live = pd.DataFrame({"Close": [1.0]}, index=pd.DatetimeIndex([daily.index[-1]]))
    with patch("time_engine.is_market_open", side_effect=lambda exchange: exchange == "TSE"), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        assert len(prepare_daily_history("^N225", daily, live)) == 2
        assert len(prepare_daily_history("^FTSE", daily, live)) == 3


def test_plain_ticker_is_not_judged_against_the_home_exchange():
    from daily_history_writer import prepare_daily_history

    with patch("time_engine._load_config", return_value={"HOME_EXCHANGE": "LSE"}), \
         patch("time_engine.is_market_open", side_effect=lambda exchange: exchange == "LSE"), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        assert len(prepare_daily_history("AAPL", _history_ending_today(), None)) == 3


def test_history_staleness_check_uses_the_registry_exchange(tmp_path):
    from data_engine import daily_history_cache_revision

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)) as settled, \
         patch("helpers.cache_refresh_helpers.request_cache_refresh"):
        daily_history_cache_revision("^N225", refresh_stale=True)
        daily_history_cache_revision("AAPL", refresh_stale=True)
    assert [call.args[0] for call in settled.call_args_list] == ["TSE", "NYSE"]


# ── Yahoo-reported sessions (FX, futures, rates) ──────────────────────────────

@pytest.fixture
def reported_sessions():
    import daily_history_writer
    from markets import market_session_helpers
    from db.database import get_connection

    market_session_helpers._instrument_sessions.clear()
    daily_history_writer._session_lookup_failed.clear()
    yield market_session_helpers._instrument_sessions
    market_session_helpers._instrument_sessions.clear()
    daily_history_writer._session_lookup_failed.clear()
    conn = get_connection()
    try:
        conn.execute("DELETE FROM instrument_sessions")
        conn.commit()
    finally:
        conn.close()


def _stored_session(tz, end, updated_at=None):
    import time

    return {"tz": tz, "regular_end": end, "updated_at": time.time() if updated_at is None else updated_at}


def _frame_with_last_bar(last_bar):
    import pandas as pd

    return pd.DataFrame({"Close": [10.0, 11.0, 12.0]}, index=pd.date_range(end=last_bar, periods=3))


def _prepare_at(now, ticker, frame, *, exchange_open=False):
    from daily_history_writer import prepare_daily_history

    with patch("time_engine.datetime", _fake_datetime_for_data_engine(now)), \
         patch("time_engine.is_market_open", return_value=exchange_open), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        return prepare_daily_history(ticker, frame, None)


def _fake_datetime_for_data_engine(fixed_utc):
    from datetime import datetime

    class _Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc

        @classmethod
        def combine(cls, *a, **kw):
            return datetime.combine(*a, **kw)

    return _Fake


def test_fx_bar_is_trimmed_until_the_london_day_ends_even_after_nyse_closed(reported_sessions):
    from datetime import datetime, timezone

    reported_sessions["GBPUSD=X"] = _stored_session("Europe/London", "23:59")
    nightly_run = datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc)
    assert len(_prepare_at(nightly_run, "GBPUSD=X", _frame_with_last_bar("2026-10-09"))) == 2
    after_midnight = datetime(2026, 10, 9, 23, 30, tzinfo=timezone.utc)
    assert len(_prepare_at(after_midnight, "GBPUSD=X", _frame_with_last_bar("2026-10-09"))) == 3


def test_futures_bar_follows_the_new_york_day_not_the_utc_date(reported_sessions):
    from datetime import datetime, timezone

    reported_sessions["GC=F"] = _stored_session("America/New_York", "23:59")
    evening = datetime(2026, 10, 10, 2, 0, tzinfo=timezone.utc)
    assert len(_prepare_at(evening, "GC=F", _frame_with_last_bar("2026-10-09"))) == 2


def test_rate_bar_is_kept_once_the_cboe_window_has_ended(reported_sessions):
    from datetime import datetime, timezone

    reported_sessions["^TNX"] = _stored_session("America/Chicago", "14:00")
    assert len(_prepare_at(datetime(2026, 10, 9, 18, 30, tzinfo=timezone.utc), "^TNX", _frame_with_last_bar("2026-10-09"))) == 2
    assert len(_prepare_at(datetime(2026, 10, 9, 19, 30, tzinfo=timezone.utc), "^TNX", _frame_with_last_bar("2026-10-09"))) == 3


def test_unregistered_fx_pair_uses_its_reported_session(reported_sessions):
    from datetime import datetime, timezone

    reported_sessions["EURGBP=X"] = _stored_session("Europe/London", "23:59")
    assert len(_prepare_at(datetime(2026, 10, 9, 21, 33, tzinfo=timezone.utc), "EURGBP=X", _frame_with_last_bar("2026-10-09"))) == 2


@pytest.mark.parametrize("exchange_open,expected_rows", [(False, 3), (True, 2)])
def test_unknown_session_falls_back_to_the_exchange_judgement(reported_sessions, exchange_open, expected_rows):
    from daily_history_writer import prepare_daily_history

    with patch("time_engine.is_market_open", return_value=exchange_open), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        assert len(prepare_daily_history("GC=F", _history_ending_today(), None)) == expected_rows


def test_registry_exchange_wins_over_a_stored_session(reported_sessions):
    from datetime import datetime, timezone

    reported_sessions["^FTSE"] = _stored_session("Asia/Tokyo", "23:59")
    now = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)
    with patch("time_engine.is_market_open", side_effect=lambda exchange: exchange == "LSE"), \
         patch("time_engine.datetime", _fake_datetime_for_data_engine(now)), \
         patch("daily_history_writer.apply_saved_repairs", side_effect=lambda t, df: df):
        from daily_history_writer import prepare_daily_history

        assert len(prepare_daily_history("^FTSE", _frame_with_last_bar("2026-10-09"), None)) == 3


def test_history_staleness_uses_the_reported_window_end(tmp_path, reported_sessions):
    import os
    import time

    import pandas as pd
    from data_engine import daily_history_cache_revision

    reported_sessions["GBPUSD=X"] = _stored_session("Europe/London", "23:59")
    path = tmp_path / "GBPUSD=X.parquet"
    pd.DataFrame({"Close": [1.3]}, index=pd.to_datetime(["2026-10-08"])).to_parquet(path)
    os.utime(path, (time.time() - 7200, time.time() - 7200))
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_reported_session_end_utc", return_value=_settled_close_hours_ago(1)) as window, \
         patch("time_engine.last_settled_session_close_utc") as exchange_close, \
         patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        daily_history_cache_revision("GBPUSD=X", refresh_stale=True)
    window.assert_called_once_with("Europe/London", "23:59")
    exchange_close.assert_not_called()
    refresh.assert_called_once()


def test_a_held_back_answer_is_not_asked_for_again_before_the_next_close(tmp_path, monkeypatch):
    import os
    import time

    import pandas as pd
    import daily_history_writer
    from data_engine import daily_history_cache_revision, daily_history_is_stale

    monkeypatch.setattr(daily_history_writer, "_held_back_at", {})
    path = tmp_path / "HELD.parquet"
    days = pd.bdate_range("2026-09-01", periods=30)
    stored = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1000}, index=days)
    stored.to_parquet(path)
    written = time.time() - 7200
    os.utime(path, (written, written))
    answer = stored.copy()
    answer.loc[days[:15], ["Open", "High", "Low", "Close"]] /= 40.0

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)) as settled, \
         patch("helpers.cache_refresh_helpers.request_cache_refresh") as refresh:
        daily_history_cache_revision("HELD", refresh_stale=True)
        assert refresh.call_count == 1
        assert daily_history_writer.write_daily_history(answer, str(path))["Close"].iloc[0] == 100.0
        assert abs(os.stat(path).st_mtime - written) < 1
        daily_history_cache_revision("HELD", refresh_stale=True)
        assert refresh.call_count == 1
        assert daily_history_is_stale("HELD")
        settled.return_value = _settled_close_hours_ago(-1)
        daily_history_cache_revision("HELD", refresh_stale=True)
        assert refresh.call_count == 2


def _history_file(tmp_path, age_hours, name="AAPL"):
    import os
    import time

    import pandas as pd

    path = tmp_path / f"{name}.parquet"
    pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-10-08"])).to_parquet(path)
    os.utime(path, (time.time() - age_hours * 3600, time.time() - age_hours * 3600))


@pytest.mark.parametrize("age_hours, expected", [(None, True), (0.5, False), (2, True)])
def test_daily_history_is_stale_compares_the_file_to_the_settled_close(tmp_path, reported_sessions, age_hours, expected):
    from data_engine import daily_history_is_stale

    if age_hours is not None:
        _history_file(tmp_path, age_hours)
    with patch("data_engine.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_settled_session_close_utc", return_value=_settled_close_hours_ago(1)):
        assert daily_history_is_stale("AAPL") is expected


def test_daily_history_is_stale_uses_the_reported_window_end(tmp_path, reported_sessions):
    from data_engine import daily_history_is_stale

    reported_sessions["GBPUSD=X"] = _stored_session("Europe/London", "23:59")
    _history_file(tmp_path, 2, "GBPUSD=X")
    with patch("data_engine.HISTORICAL_DIR", tmp_path), \
         patch("time_engine.last_reported_session_end_utc", return_value=_settled_close_hours_ago(3)) as window, \
         patch("time_engine.last_settled_session_close_utc") as exchange_close:
        assert daily_history_is_stale("GBPUSD=X") is False
    window.assert_called_once_with("Europe/London", "23:59")
    exchange_close.assert_not_called()


def test_session_is_learned_once_from_yahoo_and_persisted(reported_sessions):
    import daily_history_writer
    from markets import market_session_helpers
    from db.database import get_instrument_sessions

    shape = {"tz": "America/Chicago", "regular_end": 1791572400}
    with patch("daily_history_writer.yahoo_engine.get_session_shape", return_value=shape) as lookup:
        daily_history_writer._learn_reported_session("^TNX")
        daily_history_writer._learn_reported_session("^TNX")
    lookup.assert_called_once_with("^TNX")
    assert market_session_helpers.reported_session("^TNX") == ("America/Chicago", "14:00")
    assert get_instrument_sessions()["^TNX"]["regular_end"] == "14:00"
    reported_sessions.clear()
    assert market_session_helpers.reported_session("^TNX") == ("America/Chicago", "14:00")


def test_failed_session_lookup_is_not_retried_within_the_retry_window(reported_sessions):
    import daily_history_writer
    from markets import market_session_helpers

    with patch("daily_history_writer.yahoo_engine.get_session_shape", return_value=None) as lookup:
        daily_history_writer._learn_reported_session("GC=F")
        daily_history_writer._learn_reported_session("GC=F")
    lookup.assert_called_once_with("GC=F")
    assert market_session_helpers.reported_session("GC=F") is None


def test_stored_session_survives_a_failed_refresh(reported_sessions):
    import daily_history_writer
    from markets import market_session_helpers

    old = _stored_session("America/Chicago", "14:00", updated_at=0.0)
    reported_sessions["^TNX"] = old
    with patch("daily_history_writer.yahoo_engine.get_session_shape", return_value=None) as lookup:
        daily_history_writer._learn_reported_session("^TNX")
    lookup.assert_called_once()
    assert market_session_helpers.reported_session("^TNX") == ("America/Chicago", "14:00")


@pytest.mark.parametrize("ticker", ["AAPL", "VOD.L", "^FTSE", "^GSPC", "UK10YG", "TBILL-606"])
def test_session_lookup_is_skipped_for_exchange_listed_and_unfetchable_tickers(reported_sessions, ticker):
    import daily_history_writer

    with patch("daily_history_writer.yahoo_engine.get_session_shape") as lookup:
        daily_history_writer._learn_reported_session(ticker)
    lookup.assert_not_called()


@pytest.mark.parametrize("ticker,expected", [
    ("GBPUSD=X", True), ("DX-Y.NYB", True), ("^TNX", True), ("ES=F", True), ("EURGBP=X", True), ("^SOX", True),
    ("^FTSE", False), ("^N225", False), ("AAPL", False), ("VOD.L", False),
])
def test_reported_session_applies_only_to_instruments_without_an_exchange_calendar(ticker, expected):
    from markets.market_session_helpers import has_reported_session

    assert has_reported_session(ticker) is expected


def test_history_columns_argument_limits_the_parquet_read(tmp_path):
    import pandas as pd
    from data_engine import load_or_fetch_daily_history

    pd.DataFrame({"Open": [1.0], "Close": [2.0]}, index=pd.to_datetime(["2026-01-01"])).to_parquet(tmp_path / "ZZCOLS.parquet")
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path):
        frame = load_or_fetch_daily_history("ZZCOLS", read_only=True, columns=["Close"])
        full = load_or_fetch_daily_history("ZZCOLS", read_only=True)
    assert list(frame.columns) == ["Close"]
    assert list(full.columns) == ["Open", "Close"]


# ── stored history survives a collapsed Yahoo answer ──────────────────────────

def _stored_history(tmp_path, ticker="ZZKEEP", periods=300, start="2025-01-01", close=100.0):
    import pandas as pd

    dates = pd.bdate_range(start, periods=periods)
    frame = _ohlcv(dates, [close + i for i in range(periods)])
    frame.to_parquet(tmp_path / f"{ticker}.parquet")
    return frame


def test_write_daily_history_merges_a_single_newer_bar_into_the_stored_history(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path)
    newest = _ohlcv(["2026-06-01"], [500.0])
    written = write_daily_history(newest, tmp_path / "ZZKEEP.parquet")

    saved = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert len(saved) == len(stored) + 1
    assert saved.index[-1] == pd.Timestamp("2026-06-01")
    assert saved["Close"].iloc[-2] == stored["Close"].iloc[-1]
    pd.testing.assert_frame_equal(saved, written)


def test_write_daily_history_keeps_accumulating_when_yahoo_keeps_returning_one_bar(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    pd.DataFrame({"Close": [10.0]}, index=pd.to_datetime(["2026-10-15"])).to_parquet(tmp_path / "ZZNEW.parquet")
    write_daily_history(pd.DataFrame({"Close": [11.0]}, index=pd.to_datetime(["2026-10-16"])), tmp_path / "ZZNEW.parquet")
    write_daily_history(pd.DataFrame({"Close": [12.0]}, index=pd.to_datetime(["2026-10-19"])), tmp_path / "ZZNEW.parquet")

    assert pd.read_parquet(tmp_path / "ZZNEW.parquet")["Close"].tolist() == [10.0, 11.0, 12.0]


def test_write_daily_history_is_idempotent_when_the_same_last_bar_comes_back(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path)
    last = stored.iloc[[-1]].assign(Close=999.0)
    write_daily_history(last, tmp_path / "ZZKEEP.parquet")
    write_daily_history(last, tmp_path / "ZZKEEP.parquet")

    saved = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert len(saved) == len(stored)
    assert saved["Close"].iloc[-1] == 999.0
    assert saved.index.is_unique and saved.index.is_monotonic_increasing


def test_write_daily_history_replaces_the_file_with_a_full_answer(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path, periods=300)
    fresh = _ohlcv(stored.index.append(pd.DatetimeIndex(["2026-03-02"])), [1.0 + i for i in range(301)])
    write_daily_history(fresh, tmp_path / "ZZKEEP.parquet")

    saved = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert len(saved) == 301
    assert saved["Close"].iloc[0] == 1.0


def test_write_daily_history_lets_a_rolling_window_drop_bars_older_than_two_years(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path, periods=520, start="2024-01-01")
    newer = stored.iloc[-10:].copy()
    newer.index = pd.bdate_range(stored.index[-1] + pd.offsets.BDay(), periods=10)
    extended = pd.concat([stored, newer])
    window = extended[extended.index >= extended.index[-1] - pd.DateOffset(years=2)]
    write_daily_history(window, tmp_path / "ZZKEEP.parquet")

    written = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert len(written) == len(window)
    assert written.index[0] == window.index[0] > stored.index[0]


def test_write_daily_history_writes_when_nothing_is_stored_or_the_stored_file_is_unreadable(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    first = _ohlcv(["2026-01-05"], [5.0])
    write_daily_history(first, tmp_path / "ZZFIRST.parquet")
    assert pd.read_parquet(tmp_path / "ZZFIRST.parquet")["Close"].tolist() == [5.0]

    (tmp_path / "ZZBAD.parquet").write_bytes(b"not a parquet file")
    write_daily_history(first, tmp_path / "ZZBAD.parquet")
    assert pd.read_parquet(tmp_path / "ZZBAD.parquet")["Close"].tolist() == [5.0]


def test_write_daily_history_trims_the_merged_history_to_two_years(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path, periods=520, start="2024-01-01")
    newest = _ohlcv([stored.index[-1] + pd.Timedelta(days=3)], [900.0])
    write_daily_history(newest, tmp_path / "ZZKEEP.parquet")

    saved = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert saved.index[0] >= saved.index[-1] - pd.DateOffset(years=2)
    assert saved["Close"].iloc[-1] == 900.0


def test_write_daily_history_aligns_datetime_resolutions_between_stored_and_new_bars(tmp_path):
    import pandas as pd
    from daily_history_writer import write_daily_history

    stored = _stored_history(tmp_path)
    stored.index = stored.index.astype("datetime64[ms]")
    stored.to_parquet(tmp_path / "ZZKEEP.parquet")
    newest = _ohlcv(pd.DatetimeIndex(["2026-06-01"]).astype("datetime64[ns]"), [500.0])
    write_daily_history(newest, tmp_path / "ZZKEEP.parquet")

    saved = pd.read_parquet(tmp_path / "ZZKEEP.parquet")
    assert len(saved) == len(stored) + 1
    assert saved.index.is_unique


def test_bulk_download_keeps_stored_history_when_yahoo_returns_the_newest_bar_only(tmp_path):
    import pandas as pd
    from data_engine import DataEngine

    stored = _stored_history(tmp_path)
    newest = _ohlcv(["2026-06-01"], [500.0])
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZKEEP": newest}), \
         patch("time_engine.is_market_open", return_value=False):
        DataEngine.__new__(DataEngine).bulk_download_historical([], universe=["ZZKEEP"])

    assert len(pd.read_parquet(tmp_path / "ZZKEEP.parquet")) == len(stored) + 1


def test_navigation_refresh_returns_and_keeps_the_merged_history(tmp_path):
    import pandas as pd
    from daily_history_writer import fetch_daily_history

    stored = _stored_history(tmp_path)
    newest = _ohlcv(["2026-06-01"], [500.0])
    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZKEEP": newest}), \
         patch("time_engine.is_market_open", return_value=False):
        fetched = fetch_daily_history("ZZKEEP", force_refresh=True)

    assert len(fetched) == len(stored) + 1
    pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "ZZKEEP.parquet"), fetched)


def test_single_ticker_refresh_keeps_stored_history_when_yahoo_returns_the_newest_bar_only(tmp_path):
    import pandas as pd
    from data_engine import DataEngine

    stored = _stored_history(tmp_path)
    newest = _ohlcv(["2026-06-01"], [500.0])
    with (
        patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path),
        patch("data_engine.INTRADAY_DIR", tmp_path), patch("data_engine.FUNDAMENTALS_DIR", tmp_path),
        patch("data_engine.get_mutual_fund_tickers", return_value=set()),
        patch("data_engine.yahoo_engine.get_intraday", return_value={}),
        patch("data_engine.yahoo_engine.get_price_history", return_value={"ZZKEEP": newest}),
        patch("data_engine.yahoo_engine.get_ticker_info", return_value={}),
        patch("data_engine.time_engine.is_market_open", return_value=False),
    ):
        assert DataEngine.__new__(DataEngine).fetch_and_save_data("ZZKEEP") is True

    assert len(pd.read_parquet(tmp_path / "ZZKEEP.parquet")) == len(stored) + 1


def test_market_baseline_keeps_stored_history_when_yahoo_returns_the_newest_bar_only(tmp_path):
    import pandas as pd

    stored = _stored_history(tmp_path, ticker="FTSE_BASELINE")
    _run_baseline_fetch(tmp_path, {"^FTSE": _ohlcv(["2026-06-01"], [500.0])})

    assert len(pd.read_parquet(tmp_path / "FTSE_BASELINE.parquet")) == len(stored) + 1


def _run_universe_night(tmp_path, pool_size, missing, trips_per_call=0, rejected=frozenset()):
    engine = _universe_engine()
    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    bad_frame = _ohlcv(["2026-07-01", "2026-07-02"], [-5.0, -5.0])
    tickers = [f"U{i:03d}" for i in range(pool_size)] + sorted(t for t in rejected if "." in t)
    trips = [0]

    def fake_history(batch, **kwargs):
        trips[0] += trips_per_call
        return {t: (bad_frame if t in rejected else frame).copy() for t in batch if t not in missing}

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.yahoo_rate_limit_trips", side_effect=lambda: trips[0]), \
         patch("data_engine.wait_for_yahoo_rate_limit_reset"), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history), \
         patch("data_engine.profile_engine.record_universe_history_night") as record:
        engine.bulk_download_historical([], universe=tickers)
    return record


def test_universe_history_clean_night_counts_the_unwritten_tickers(tmp_path):
    record = _run_universe_night(tmp_path, 100, {"U007"})

    record.assert_called_once()
    assert list(record.call_args.args[0]) == ["U007"]


def test_universe_history_rejected_answer_earns_no_strike(tmp_path):
    # Three unwritten tickers would need a pool of 300 to count as a healthy night at the real share.
    with patch("data_engine.UNIVERSE_HISTORY_MIN_WRITTEN", 0.95):
        record = _run_universe_night(tmp_path, 100, {"U007"}, rejected={"U008", "U009.L"})

    assert list(record.call_args.args[0]) == ["U007"]


def test_universe_history_night_with_a_rate_limit_trip_counts_nothing(tmp_path):
    assert not _run_universe_night(tmp_path, 100, {"U007"}, trips_per_call=1).called


def test_universe_history_degraded_night_counts_nothing(tmp_path, universe_notify):
    record = _run_universe_night(tmp_path, 100, {f"U{i:03d}" for i in range(10)})

    universe_notify.assert_called_once()
    assert not record.called


def test_universe_history_strike_failure_does_not_fail_the_step(tmp_path, caplog):
    with patch("data_engine.profile_engine.record_universe_history_night", side_effect=RuntimeError("locked")), \
         caplog.at_level("ERROR", logger="data_engine"):
        engine = _universe_engine()
        frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
        with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
             patch("data_engine.time_engine.is_market_open", return_value=False), \
             patch("data_engine.yahoo_engine.get_price_history", side_effect=lambda batch, **kw: {t: frame.copy() for t in batch}):
            engine.bulk_download_historical([], universe=["AAA", "BBB"])

    assert "Counting unwritten universe history tickers failed: locked" in caplog.text


# ── Universe history: impossible prices ──────────────────────────────────────

def _rejecting_night(tmp_path, universe, answers):
    """Runs the universe step with `answers(batch, rejected)` as Yahoo; returns the (batch, repair) calls and the strike mock."""
    calls = []

    def fake_history(batch, **kwargs):
        calls.append((list(batch), kwargs["repair"]))
        return answers(batch, kwargs.get("rejected"))

    with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("daily_history_writer.HISTORICAL_DIR", tmp_path), \
         patch("data_engine.UNIVERSE_HISTORY_MIN_WRITTEN", 0), \
         patch("data_engine.time_engine.is_market_open", return_value=False), \
         patch("data_engine.yahoo_engine.get_price_history", side_effect=fake_history), \
         patch("data_engine.profile_engine.record_universe_history_night") as strikes:
        _universe_engine().bulk_download_historical([], universe=universe)
    return calls, strikes


def _impossible(dates=tuple(FULL_WEEK)):
    return _ohlcv(list(dates), [-5.0] * len(dates))


def _impossible_price_warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and r.getMessage().startswith("Yahoo gave impossible prices")]


def test_universe_history_does_not_ask_again_for_an_impossible_answer_or_strike_it(tmp_path, caplog):
    calls, strikes = _rejecting_night(
        tmp_path, ["BAD", "BAD.L", "GONE"], lambda batch, rejected: {t: _impossible() for t in batch if t != "GONE"})

    assert calls == [(["BAD", "GONE"], False), (["BAD.L"], True), (["GONE"], False)]
    strikes.assert_called_once_with(["GONE"])
    assert list(tmp_path.iterdir()) == []
    [warning] = _impossible_price_warnings(caplog)
    assert warning.startswith("Yahoo gave impossible prices (0 or less) for 2 universe assets") and warning.endswith(": BAD, BAD.L")


def test_universe_history_asks_again_when_the_download_without_repair_failed_and_never_strikes_it(tmp_path, caplog):
    def answers(batch, rejected):
        if rejected is not None and "LOST.L" in batch:
            rejected.add("LOST.L")
        return {}

    calls, strikes = _rejecting_night(tmp_path, ["GONE.L", "LOST.L"], answers)

    assert calls == [(["GONE.L", "LOST.L"], True)] * 2
    strikes.assert_called_once_with(["GONE.L"])
    [warning] = _impossible_price_warnings(caplog)
    assert warning.endswith(": LOST.L")


def test_universe_history_a_ticker_written_on_the_second_attempt_is_neither_reported_nor_struck(tmp_path, caplog):
    asked = []

    def answers(batch, rejected):
        asked.append(batch)
        failed = batch if len(asked) == 1 else ["LOST.L"]
        if rejected is not None:
            rejected.update(failed)
        return {t: _ohlcv(FULL_WEEK, [10.0] * 5) for t in batch if t not in failed}

    calls, strikes = _rejecting_night(tmp_path, ["BACK.L", "LOST.L"], answers)

    assert calls == [(["BACK.L", "LOST.L"], True)] * 2
    strikes.assert_called_once_with([])
    assert [p.name for p in tmp_path.iterdir()] == ["BACK.L.parquet"]
    [warning] = _impossible_price_warnings(caplog)
    assert "for 1 universe assets" in warning and warning.endswith(": LOST.L")


def test_universe_history_reports_an_impossible_repaired_answer_for_a_gapped_ticker(tmp_path, caplog):
    gappy = (FULL_WEEK[0], FULL_WEEK[4])

    calls, strikes = _rejecting_night(tmp_path, ["HOLE"], lambda batch, rejected: {"HOLE": _impossible(gappy)})

    assert calls == [(["HOLE"], False), (["HOLE"], True)]
    strikes.assert_called_once_with([])
    [warning] = _impossible_price_warnings(caplog)
    assert warning.endswith(": HOLE")


def test_universe_history_still_asks_again_after_a_storing_error(tmp_path, caplog):
    def persist(ticker, df, df_live):
        if ticker == "AAA":
            raise ValueError("bad frame")
        return True

    with patch("data_engine.persist_daily_history", side_effect=persist):
        calls, strikes = _rejecting_night(
            tmp_path, ["AAA", "BBB"], lambda batch, rejected: {t: _ohlcv(FULL_WEEK, [10.0] * 5) for t in batch})

    assert calls == [(["AAA", "BBB"], False), (["AAA"], False)]
    strikes.assert_called_once_with([])
    assert _impossible_price_warnings(caplog) == []


@pytest.mark.parametrize("newest, today, notified", [
    ("2026-12-04", "2026-12-04", False),  # 0 sessions behind
    ("2026-12-04", "2026-12-10", False),  # 4
    ("2026-12-04", "2026-12-11", True),   # 5
    ("2026-12-04", "2026-12-14", False),  # 6
    ("2026-12-04", "2026-12-18", True),   # 10
    ("2026-12-05", "2026-12-11", True),   # 5; the newest stored bar is on a day without a session
])
def test_universe_history_notifies_impossible_prices_every_fifth_session_behind(tmp_path, caplog, universe_notify, newest, today, notified):
    _ohlcv(["2026-12-03", newest], [10.0, 11.0]).to_parquet(tmp_path / "BAD.parquet")

    with patch("data_engine.time_engine.exchange_local_date", return_value=date.fromisoformat(today)):
        _rejecting_night(tmp_path, ["BAD", "NEW"], lambda batch, rejected: {t: _impossible() for t in batch})

    assert _impossible_price_warnings(caplog)[0].endswith(": BAD, NEW")
    assert pd.read_parquet(tmp_path / "BAD.parquet")["Close"].tolist() == [10.0, 11.0]
    if not notified:
        universe_notify.assert_not_called()
        return
    universe_notify.assert_called_once()
    source, message_type, text = universe_notify.call_args.args
    assert (source, message_type) == ("universe_history_degraded", "Warning")
    assert universe_notify.call_args.kwargs == {"level": "warning"}
    assert "for 1 universe ticker(s)" in text and text.endswith(f": BAD (last price {newest}).") and "NEW" not in text


def test_universe_history_strikes_are_counted_when_reporting_impossible_prices_fails(tmp_path, caplog):
    with patch("data_engine.history_days", side_effect=RuntimeError("unreadable")):
        _, strikes = _rejecting_night(tmp_path, ["BAD", "GONE"], lambda batch, rejected: {t: _impossible() for t in batch if t != "GONE"})

    strikes.assert_called_once_with(["GONE"])
    assert "Reporting the universe tickers with impossible prices failed: unreadable" in caplog.text


# ── Refresh Values (single ticker) ────────────────────────────────────────────

class TestAwaitCacheRefreshOutcome:
    def _refresh(self, gate, calls):
        def refresh():
            calls.append(1)
            gate.wait(5)
            return "fresh"
        return refresh

    def test_second_wait_rejoins_the_same_fetch_and_returns_its_result(self):
        import threading
        from helpers.cache_refresh_helpers import await_cache_refresh_outcome

        gate, calls = threading.Event(), []
        timer = threading.Timer(0.45, gate.set)
        timer.start()
        try:
            with patch("helpers.cache_refresh_helpers.CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS", 0.3):
                outcome = await_cache_refresh_outcome("test:ZZAWAITA", self._refresh(gate, calls), waits=2)
        finally:
            gate.set()
            timer.cancel()
        assert outcome == ("fresh", False)
        assert len(calls) == 1

    def test_still_running_after_every_wait_reports_it_without_a_second_fetch(self):
        import threading
        from helpers.cache_refresh_helpers import await_cache_refresh_outcome

        gate, calls = threading.Event(), []
        try:
            with patch("helpers.cache_refresh_helpers.CACHE_REFRESH_AWAIT_TIMEOUT_SECONDS", 0.2):
                outcome = await_cache_refresh_outcome("test:ZZAWAITB", self._refresh(gate, calls), waits=2)
        finally:
            gate.set()
        assert outcome == (None, True)
        assert len(calls) == 1

    def test_await_cache_refresh_still_returns_only_the_result(self):
        from helpers.cache_refresh_helpers import await_cache_refresh

        assert await_cache_refresh("test:ZZAWAITC", lambda: "value") == "value"


@pytest.mark.usefixtures("offline_yahoo")
def test_fetch_single_ticker_data_joins_a_daily_fetch_already_running(tmp_path):
    import threading
    from helpers.cache_refresh_helpers import submit_cache_refresh
    from data_engine import fetch_single_ticker_data

    gate = threading.Event()
    submit_cache_refresh("daily:ZZJOIN", lambda: gate.wait(5) or True)
    timer = threading.Timer(0.2, gate.set)
    timer.start()
    try:
        with patch("data_engine.HISTORICAL_DIR", tmp_path), patch("data_engine.INTRADAY_DIR", tmp_path), \
             patch("data_engine.get_mutual_fund_tickers", return_value=["ZZJOIN"]), \
             patch("data_engine.fetch_dump", return_value={"quoteType": "EQUITY"}), \
             patch("data_engine.yahoo_engine.get_price_history") as daily:
            steps = fetch_single_ticker_data("ZZJOIN", waits=1)
    finally:
        gate.set()
        timer.cancel()
    daily.assert_not_called()
    assert steps["prices"] == ("done", None)
    assert steps["intraday"] == ("skipped", "mutual fund")
    assert steps["fundamentals"] == ("done", None)


class TestRefreshSingleTicker:
    TICKER = "ZZREFR"

    @staticmethod
    def _seed_history(tmp_path, ticker):
        import numpy as np
        import pandas as pd

        idx = pd.bdate_range(end=pd.Timestamp.now(tz="UTC").date(), periods=260)
        price = np.linspace(100.0, 130.0, 260)
        df = pd.DataFrame({"Open": price * 0.99, "High": price * 1.01, "Low": price * 0.98, "Close": price,
                           "Volume": np.full(260, 1_000_000.0)}, index=idx)
        df.to_parquet(tmp_path / f"{ticker}.parquet")
        return df

    @staticmethod
    def _quant_rows(ticker):
        from db.database import get_connection

        conn = None
        try:
            conn = get_connection()
            return conn.execute("SELECT COUNT(*) FROM quant_signals WHERE ticker=?", (ticker,)).fetchone()[0]
        finally:
            if conn:
                conn.close()

    def _run(self, tmp_path, *, history=True, budget=None, blacklist=(), events=None, ml=None, tail=None, fetch_steps=None):
        from contextlib import ExitStack
        from unittest.mock import MagicMock
        import pandas as pd
        from data_engine import refresh_single_ticker

        events = events if events is not None else []
        fetched = fetch_steps or {"intraday": ("done", None), "prices": ("done", None), "fundamentals": ("done", None)}
        spy = None
        if history:
            prices = self._seed_history(tmp_path, self.TICKER)["Close"]
            spy = pd.DataFrame({"spy_ret_5d": prices.pct_change(5), "spy_ret_20d": prices.pct_change(20)})
        with ExitStack() as stack:
            def enter(target, **kwargs):
                return stack.enter_context(patch(target, **kwargs))

            enter("data_engine.HISTORICAL_DIR", new=tmp_path)
            enter("daily_history_writer.HISTORICAL_DIR", new=tmp_path)
            if budget is not None:
                enter("data_engine.SINGLE_TICKER_REFRESH_BUDGET_SECONDS", new=budget)
            enter("universe.profile_engine.load_blacklist", return_value=list(blacklist))
            enter("universe.profile_engine.update_single_profile", return_value=True)
            enter("data_engine.fetch_single_ticker_data", return_value=fetched)
            enter("ml.ml_backfill_engine.download_spy_benchmark", return_value=spy)
            enter("data_engine.QuantEngine", new=MagicMock())
            enter("accounts.accounts_engine.native_currencies", return_value={self.TICKER: "USD"})
            enter("helpers.portfolio_service.refresh_fx_rates")
            enter("ml.ml_inference_engine.update_daily_ml_predictions", side_effect=ml or (lambda t: events.append("ml") or []))
            enter("risk.risk_engine.update_all_tail_risks", side_effect=tail or (lambda t: events.append("tail_risk")))
            enter("news.huggingface_engine.update_all_sentiment")
            enter("markets.market_pulse_write.fetch_and_save_pulse", return_value=True)
            enter("news.news_feed_engine.fetch_ticker_news", return_value=2)
            enter("universe.forensic_engine.non_equity_tickers", return_value={self.TICKER})
            enter("universe.reverse_dcf_engine.run_reverse_dcf", return_value={"written": 1, "stale": 0, "ok": 1})
            return refresh_single_ticker(self.TICKER)

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_new_ticker_gets_its_quant_signals_row_before_ml_and_tail_risk_run(self, tmp_path):
        assert self._quant_rows(self.TICKER) == 0
        seen = {}

        def ml(tickers):
            seen["ml"] = self._quant_rows(self.TICKER)
            return []

        def tail(tickers):
            seen["tail_risk"] = self._quant_rows(self.TICKER)

        steps = self._run(tmp_path, ml=ml, tail=tail)
        assert seen == {"ml": 1, "tail_risk": 1}
        by_step = {s["step"]: s for s in steps}
        assert by_step["quant_scan"]["result"] == "done"
        assert by_step["ml"]["result"] == "done"

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_every_step_appears_once_in_label_order_with_a_known_result(self, tmp_path):
        from data_engine import REFRESH_STEP_LABELS

        steps = self._run(tmp_path)
        assert [s["step"] for s in steps] == list(REFRESH_STEP_LABELS)
        for s in steps:
            assert set(s) == {"step", "label", "result", "reason"}
            assert s["label"] == REFRESH_STEP_LABELS[s["step"]]
            assert s["result"] in {"done", "skipped", "failed"}
        by_step = {s["step"]: s for s in steps}
        assert by_step["forensic"] == {"step": "forensic", "label": "Forensic Accounting Scores", "result": "skipped", "reason": "not an equity"}
        assert by_step["reverse_dcf"]["result"] == "done"

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    @pytest.mark.parametrize("answer, result, reason", [(True, "done", None), (None, "failed", "fetch failed")])
    def test_analyst_estimates_step_follows_news(self, tmp_path, answer, result, reason):
        with patch("data_sources.analyst.refresh_estimates", return_value=answer) as refresh:
            steps = self._run(tmp_path)
        assert [s["step"] for s in steps].index("analyst_estimates") == [s["step"] for s in steps].index("news") + 1
        by_step = {s["step"]: s for s in steps}
        assert by_step["analyst_estimates"] == {"step": "analyst_estimates", "label": "Analyst estimates", "result": result, "reason": reason}
        assert by_step["forensic"]["result"] == "skipped"
        refresh.assert_called_once_with(self.TICKER)

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_analyst_estimates_step_skipped_for_a_non_equity(self, tmp_path):
        with patch("db.helpers.filter_equity_tickers", return_value=[]), \
             patch("data_sources.analyst.refresh_estimates") as refresh:
            steps = self._run(tmp_path)
        by_step = {s["step"]: s for s in steps}
        assert (by_step["analyst_estimates"]["result"], by_step["analyst_estimates"]["reason"]) == ("skipped", "not an equity")
        refresh.assert_not_called()

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_steps_without_price_history_are_skipped(self, tmp_path):
        steps = self._run(tmp_path, history=False)
        by_step = {s["step"]: s for s in steps}
        for step in ("quant_scan", "analysis", "tail_risk"):
            assert (by_step[step]["result"], by_step[step]["reason"]) == ("skipped", "no price history")

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_time_budget_skips_every_step_not_yet_started(self, tmp_path):
        events = []
        steps = self._run(tmp_path, budget=-1, events=events)
        by_step = {s["step"]: s for s in steps}
        for step in ("profile", "quant_scan", "analysis", "fx", "ml", "tail_risk", "sentiment", "quote", "news", "analyst_estimates", "forensic", "reverse_dcf"):
            assert (by_step[step]["result"], by_step[step]["reason"]) == ("skipped", "time limit reached")
        assert events == []

    @pytest.mark.restore_tables("quant_signals")
    @pytest.mark.usefixtures("offline_yahoo")
    def test_a_failing_step_is_reported_failed_and_the_rest_still_run(self, tmp_path):
        def ml(tickers):
            raise ValueError("boom")

        events = []
        steps = self._run(tmp_path, ml=ml, events=events)
        by_step = {s["step"]: s for s in steps}
        assert (by_step["ml"]["result"], by_step["ml"]["reason"]) == ("failed", "error")
        assert by_step["tail_risk"]["result"] == "done"
        assert events == ["tail_risk"]

    @pytest.mark.usefixtures("offline_yahoo")
    def test_blacklisted_ticker_returns_only_a_skipped_profile_step(self, tmp_path):
        events = []
        steps = self._run(tmp_path, blacklist=[self.TICKER], events=events)
        assert steps == [{"step": "profile", "label": "Profile", "result": "skipped", "reason": "blacklisted"}]
        assert events == []


def test_one_ticker_that_cannot_be_stored_does_not_stop_the_nightly_history_download():
    from data_engine import DataEngine

    frame = _ohlcv(["2026-07-01", "2026-07-02"], [10.0, 11.0])
    with patch("data_engine.yahoo_engine.get_price_history", return_value={"AAA": frame, "BBB": frame}), \
         patch("data_engine.yahoo_engine.get_intraday", return_value={}), \
         patch("data_engine.get_mutual_fund_tickers", return_value=set()), \
         patch("data_engine.persist_daily_history", side_effect=[ValueError("bad frame"), True]) as persist:
        DataEngine.__new__(DataEngine).bulk_download_historical(["AAA", "BBB"])
    assert [c.args[0] for c in persist.call_args_list] == ["AAA", "BBB"]


def test_universe_history_judges_missing_sessions_without_mutual_funds_and_survives_a_failed_check(tmp_path):
    frame = _ohlcv(FULL_WEEK, [10.0, 11.0, 12.0, 13.0, 14.0])
    with patch("data_engine.get_mutual_fund_tickers", return_value={"FUND.L"}), \
         patch("data_engine.SessionTally.add", side_effect=KeyError("Close")) as add, \
         patch("data_engine.SessionTally.report", side_effect=RuntimeError("no database")) as report:
        _universe_download(tmp_path, ["AAA", "FUND.L"], lambda batch, repair: {t: frame.copy() for t in batch})
    assert [call.args[0] for call in add.call_args_list] == ["AAA"]
    report.assert_called_once()
    assert (tmp_path / "FUND.L.parquet").exists() and (tmp_path / "AAA.parquet").exists()
