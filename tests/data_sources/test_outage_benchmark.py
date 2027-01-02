"""SPY in a declared Yahoo outage: the fill and its second source, the US regimes on it, what stays Yahoo's own, and the recompute afterwards."""
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import data_engine
import daily_history_writer
from data_sources import bar_fills, collector, finviz, lsedata, outage, outage_fill
from data_sources.splice import FilledBar
from db.database import get_connection
from macro import regime_engine
from ml import ml_backfill_engine as backfill
from ml.ml_features import TRAINING_HISTORY_QUERY
from time_engine import exchange_sessions

pytestmark = [pytest.mark.restore_tables("data_source_outages", "daily_bar_fills", "data_provenance", "quant_signals", "market_regimes", "price_hmm_states", "alert_state", "system_notifications"),
              pytest.mark.usefixtures("offline_yahoo")]
SESSIONS = pd.DatetimeIndex(exchange_sessions("NYSE", date(2025, 1, 2), date(2026, 12, 11)), name="Date")
GAP = [d.strftime("%Y-%m-%d") for d in SESSIONS[-3:]]


def prices():
    """Calm, normal and wild thirds in turn, so the three HMM states each hold days."""
    spread = np.repeat([0.003, 0.009, 0.025], 40)
    rng = np.random.default_rng(4)
    close = 500 * np.exp(np.cumsum(rng.normal(0, 1, len(SESSIONS)) * np.resize(spread, len(SESSIONS))))
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 5e7}, index=SESSIONS)


def sql(statement, *rows):
    conn = get_connection()
    try:
        out = [tuple(r) for r in conn.execute(statement)] if not rows else conn.executemany(statement, rows) and None
        conn.commit()
        return out
    finally:
        conn.close()


@pytest.fixture
def spy(monkeypatch, tmp_path):
    """Yahoo's SPY file ends three sessions before finviz's page; LSE Data has after-hours closes 0.3% away."""
    for table in ("daily_bar_fills", "data_source_outages", "market_regimes", "price_hmm_states", "quant_signals"):
        sql(f"DELETE FROM {table}")
    full = prices()
    for module in (data_engine, daily_history_writer):
        monkeypatch.setattr(module, "HISTORICAL_DIR", tmp_path)
    monkeypatch.setattr(regime_engine, "_HMM_CACHE_PATH", tmp_path / "SPY_hmm.parquet")
    full.iloc[:-3].to_parquet(tmp_path / "SPY.parquet")
    (full.iloc[:-3][["Close"]] * 0.5).to_parquet(tmp_path / "SPY_hmm.parquet")  # another adjustment basis
    monkeypatch.setattr(outage, "current", lambda: {"source": "yahoo", "started_at": "2026-12-08 21:00:00"})
    monkeypatch.setattr(collector, "finviz_unavailable", lambda: None)
    monkeypatch.setattr(collector, "lsedata_unavailable", lambda: None)
    page = SimpleNamespace(found=True, ticker="SPY", bars=full.tail(60), dividends=[], fetched_at=pd.Timestamp("2026-12-11T23:25:00Z").timestamp())
    monkeypatch.setattr(finviz, "quote_page", lambda ticker: page)
    state = SimpleNamespace(full=full, second=full.tail(5) * 1.003, dir=tmp_path)
    monkeypatch.setattr(lsedata.ADAPTER, "us_daily_bars", lambda symbol, start, end: state.second)
    return state


def fill():
    counts = collector.empty_counts()
    outage_fill.fill_benchmark(counts)
    return counts


def filled_days():
    return sorted(bar_fills.open_fills("SPY"))


class TestFill:
    def test_the_missing_sessions_are_filled_and_both_us_regimes_follow_them(self, spy):
        counts = fill()
        assert (counts["benchmark_filled"], counts["benchmark_held"], filled_days()) == (3, None, GAP)
        assert counts["hmm"]["date"] == GAP[-1] and counts["hmm"]["price_source"] == "finviz"
        assert json.loads(json.dumps(counts)) == counts  # the collector's child process sends them as JSON
        assert sql(f"SELECT us_regime_label IS NOT NULL, price_hmm_label IS NOT NULL FROM market_regimes WHERE date = '{GAP[-1]}'") == [(1, 1)]
        assert bar_fills.benchmark_source(GAP[-1]) == "finviz"
        assert "SPY: 3 daily bar(s) filled from Finviz after a check against LSE Data" in collector.summary({**counts, "ran": True})

    def test_the_five_year_file_keeps_yahoos_closes_only(self, spy):
        fill()
        kept = pd.read_parquet(spy.dir / "SPY_hmm.parquet")
        assert kept.index[-1] == SESSIONS[-4] and len(kept) == len(SESSIONS) - 3

    def test_filled_closes_continue_on_the_basis_of_the_series_they_follow(self, spy):
        fill()
        half = bar_fills.with_filled_benchmark(spy.full["Close"].iloc[:-3] * 0.5)
        pd.testing.assert_series_equal(half, spy.full["Close"] * 0.5, check_freq=False, check_index_type=False, rtol=1e-6)

    def test_a_running_price_of_the_first_filled_day_does_not_hold_the_regime_back(self, spy):
        """A daytime Market Regime (HMM) run stores the unfinished bar in its five-year file; SPY.parquet never has it."""
        running = spy.full[["Close"]].iloc[:-2] * 0.5
        running.iloc[-1] *= 1.01
        running.to_parquet(spy.dir / "SPY_hmm.parquet")
        counts = fill()
        assert counts["hmm"]["date"] == GAP[-1] and counts["hmm"]["price_source"] == "finviz"
        pd.testing.assert_series_equal(bar_fills.with_filled_benchmark(running["Close"]), spy.full["Close"] * 0.5, check_freq=False, check_index_type=False, rtol=1e-6)

    def test_the_settled_closes_of_an_answering_yahoo_are_left_alone(self, spy, monkeypatch):
        fill()
        monkeypatch.setattr(outage, "current", lambda: None)
        own = spy.full["Close"] * 1.001
        assert bar_fills.with_filled_benchmark(own) is own

    @pytest.mark.parametrize("change, kept", [(lambda s: s.iloc[:-1], 2), (lambda s: s.assign(Close=s["Close"] * [1, 1, 1, 1.02, 1]), 1), (lambda s: s * 1.05, 0), (lambda s: None, 0)],
                             ids=["newest missing", "second differs", "all differ", "no answer"])
    def test_only_sessions_the_second_source_confirms_are_filled(self, spy, change, kept):
        spy.second = change(spy.second)
        counts = fill()
        assert filled_days() == GAP[:kept] and counts["benchmark_filled"] == kept and "LSE Data did not confirm" in counts["benchmark_held"]

    def test_without_lse_data_nothing_is_filled_and_the_reason_is_told(self, spy, monkeypatch):
        monkeypatch.setattr(collector, "lsedata_unavailable", lambda: "LSE Data has no API key")
        counts = fill()
        assert filled_days() == [] and counts["hmm"] is None and "LSE Data has no API key" in collector.summary({**counts, "ran": True})

    def test_outside_an_outage_no_page_is_asked_for(self, spy, monkeypatch):
        monkeypatch.setattr(outage, "current", lambda: None)
        with patch.object(finviz, "quote_page", side_effect=AssertionError("asked")):
            assert fill() == collector.empty_counts()

    def test_no_other_path_can_fill_spy(self, spy):
        assert daily_history_writer.persist_fallback_bars("SPY", "finviz", spy.full.tail(60), [], 0.0) == 0


def signals(*rows):
    sql("INSERT INTO quant_signals (ticker, date, close_price, mom_1m, rel_strength_5d, rel_strength_20d) VALUES (?, ?, 10.0, 0.1, 0.9, 0.9)", *rows)


def trained():
    return {(r[0], r[1]) for r in sql(TRAINING_HISTORY_QUERY.replace("SELECT", "SELECT qs.ticker, qs.date,", 1))}


class TestAfterwards:
    def replace_by_yahoo(self, spy):
        daily_history_writer.write_daily_history(spy.full, str(spy.dir / "SPY.parquet"))

    def test_an_open_spy_fill_keeps_every_tickers_later_rows_out_of_training(self, spy):
        signals(("ZZA", GAP[0]), ("ZZA", "2026-12-08"), ("ZZB.L", GAP[2]))
        assert len(trained()) == 3
        bar_fills.record("SPY", "finviz", [FilledBar(GAP[0], 1.0, 1.0, 1.0, None)], 0.0)
        assert trained() == {("ZZA", "2026-12-08")}

    def catch_up(self, spy, monkeypatch, yahoo):
        sql("INSERT INTO data_source_outages (source, started_at, declared_at, ended_at) VALUES ('yahoo', ?, ?, ?)", ("2026-12-08 21:00:00", "2026-12-09 21:00:00", "2026-12-11 23:30:00"))
        monkeypatch.setattr(outage, "current", lambda: None)
        monkeypatch.setattr(backfill, "get_stock_signal_tickers", lambda: ["ZZA"])

        def rebuild(ticker, history, since, spy_df):
            sql("UPDATE quant_signals SET rel_strength_5d = 0.9, rel_strength_20d = 0.9 WHERE ticker = ? AND date = ?", *[(ticker, day) for day in GAP])
            return 1

        monkeypatch.setattr(backfill, "rebuild_quant_history", rebuild)
        spy.full.to_parquet(spy.dir / "ZZA.parquet")
        frames = {"SPY": spy.full, "^VIX": pd.DataFrame({"Close": 20.0}, index=SESSIONS)} if yahoo else {}
        with patch.object(regime_engine.yahoo_engine, "get_price_history", return_value=frames):
            return backfill.add_missed_days()

    def overdue(self, monkeypatch, days):
        monkeypatch.setattr(backfill, "YAHOO_OUTAGE_REPAIR_WAIT_DAYS", days)
        sent = []
        monkeypatch.setattr(backfill, "notify", lambda *args, **kwargs: sent.append(args))
        return sent

    def test_everything_waits_while_yahoo_has_not_replaced_spy(self, spy, monkeypatch):
        fill()
        self.overdue(monkeypatch, 100_000)
        assert self.catch_up(spy, monkeypatch, True) == 0 and filled_days() == GAP
        assert sql("SELECT signals_rebuilt_at FROM data_source_outages") == [(None,)]

    def test_rows_and_regimes_are_recomputed_before_training_reads_them_again(self, spy, monkeypatch):
        fill()
        sql("UPDATE market_regimes SET us_turbulence = ?, price_hmm_label = 'Wrong'", (999.0,))
        signals(("ZZA", GAP[2]), ("ZZB.L", GAP[2]))
        self.replace_by_yahoo(spy)
        assert filled_days() == [] and trained() == set()
        assert self.catch_up(spy, monkeypatch, True) == 2
        assert trained() == {("ZZA", GAP[2]), ("ZZB.L", GAP[2])}
        assert sql(f"SELECT ticker, rel_strength_5d FROM quant_signals WHERE date = '{GAP[2]}' ORDER BY ticker") == [("ZZA", 0.9), ("ZZB.L", None)]
        regimes = sql(f"SELECT date, us_turbulence < 900, price_hmm_label != 'Wrong', vix_close FROM market_regimes WHERE date >= '{GAP[0]}' ORDER BY date")
        assert regimes == [(day, 1, 1, 20.0) for day in GAP]
        assert bar_fills.benchmark_source(GAP[-1]) is None

    def test_a_row_of_a_recomputed_ticker_on_a_day_its_history_lacks_loses_the_filled_value(self, spy, monkeypatch):
        fill()
        signals(("ZZA", "2026-12-12"))
        self.replace_by_yahoo(spy)
        self.catch_up(spy, monkeypatch, True)
        assert sql("SELECT rel_strength_5d, rel_strength_20d FROM quant_signals WHERE ticker = 'ZZA' AND date = '2026-12-12'") == [(None, None)]

    def test_a_filled_spy_bar_removed_in_repair_data_keeps_training_off_until_the_rows_are_recomputed(self, spy, monkeypatch):
        fill()
        signals(("ZZA", GAP[0]), ("ZZA", GAP[2]))
        conn = get_connection()
        try:
            for day in GAP:
                bar_fills.forget(conn, "SPY", day)
            conn.commit()
        finally:
            conn.close()
        assert trained() == set() and filled_days() == [] and bar_fills.benchmark_source(GAP[2]) == "finviz"
        self.replace_by_yahoo(spy)
        self.catch_up(spy, monkeypatch, True)
        assert bar_fills.awaiting_rebuild() == {} and bar_fills.benchmark_source(GAP[2]) is None

    def test_the_us_regimes_of_a_filled_day_yahoo_never_supplied_are_cleared(self, spy, monkeypatch):
        fill()
        sql("INSERT OR REPLACE INTO market_regimes (date, us_regime_label, us_turbulence, uk_regime_label, price_hmm_state, price_hmm_label) VALUES (?, 'Normal', 9.0, 'Raised', 0, 'Bull')", (GAP[1],))
        conn = get_connection()
        try:
            bar_fills.forget(conn, "SPY", GAP[1])
            conn.commit()
        finally:
            conn.close()
        spy.full = spy.full.drop(pd.Timestamp(GAP[1]))
        self.replace_by_yahoo(spy)
        self.catch_up(spy, monkeypatch, True)
        assert bar_fills.awaiting_rebuild() == {}
        assert sql(f"SELECT us_regime_label, us_turbulence, uk_regime_label, price_hmm_state, price_hmm_label FROM market_regimes WHERE date = '{GAP[1]}'") == [(None, None, "Raised", None, None)]
        assert sql(f"SELECT date FROM price_hmm_states WHERE date >= '{GAP[0]}' ORDER BY date") == [(GAP[0],), (GAP[2],)]

    def test_a_failed_regime_recompute_keeps_spy_out_of_training(self, spy, monkeypatch):
        fill()
        self.replace_by_yahoo(spy)
        with pytest.raises(RuntimeError, match="no SPY history"):
            self.catch_up(spy, monkeypatch, False)
        assert bar_fills.awaiting_rebuild()["SPY"] == GAP and bar_fills.benchmark_source(GAP[0]) == "finviz"

    def test_a_filled_spy_bar_yahoo_never_replaces_is_accepted_after_the_wait(self, spy, monkeypatch):
        fill()
        signals(("ZZA", GAP[2]))
        sent = self.overdue(monkeypatch, 100_000)
        assert self.catch_up(spy, monkeypatch, True) == 0 and filled_days() == GAP and sent == []
        sql("DELETE FROM data_source_outages")
        sent = self.overdue(monkeypatch, -100_000)
        assert self.catch_up(spy, monkeypatch, True) == 2
        assert filled_days() == [] and trained() == {("ZZA", GAP[2])}
        assert [(source, kind) for source, kind, _ in sent] == [("yahoo_outage", "Info")] and GAP[0] in sent[0][2]
        assert pd.read_parquet(spy.dir / "SPY.parquet").index[-1] == SESSIONS[-1]

    def test_spy_without_any_price_for_the_outage_is_told_once(self, spy, monkeypatch):
        sent = self.overdue(monkeypatch, -100_000)
        assert self.catch_up(spy, monkeypatch, True) == 0
        assert backfill.add_missed_days() == 0
        assert [(source, kind) for source, kind, _ in sent] == [("yahoo_outage", "Warning")]


def test_the_alert_names_the_source_of_the_price():
    from scheduling import scheduler_jobs
    hmm = {"state": 2, "previous_state": 0, "label": "High Volatility", "previous_label": "Bull", "probability": 0.8, "date": GAP[0], "price_source": "finviz"}
    with patch.object(scheduler_jobs, "notify") as notify, patch.object(scheduler_jobs, "IntradayOrchestrator") as orch:
        orch.return_value._evaluate_alert_gate.return_value = False
        scheduler_jobs._alert_hmm_change(hmm)
        scheduler_jobs._alert_hmm_change({**hmm, "previous_state": 2})
        scheduler_jobs._alert_hmm_change(None)
    assert notify.call_count == 1 and "SPY price comes from Finviz" in notify.call_args.args[2]


def test_the_next_evenings_run_on_the_same_day_does_not_repeat_the_alert():
    from scheduling import scheduler_jobs
    sql("DELETE FROM alert_state WHERE engine = 'HMM'")
    hmm = {"state": 2, "previous_state": 0, "label": "High Volatility", "previous_label": "Bull", "probability": 0.8, "date": GAP[0], "price_source": "finviz"}
    with patch.object(scheduler_jobs, "notify") as notify:
        scheduler_jobs._alert_hmm_change(hmm)
        scheduler_jobs._alert_hmm_change(hmm)
    assert notify.call_count == 1


@pytest.mark.parametrize("source", ["finviz", None])
def test_the_answers_name_the_source_only_while_it_is_used(source, client):
    from mcp_server.tools import get_market_regime as tool
    sql("INSERT OR REPLACE INTO market_regimes (date, price_hmm_state, price_hmm_label, price_hmm_prob) VALUES (?, 0, 'Bull', 0.9)", ("2026-12-11",))
    sql("DELETE FROM market_regimes WHERE date > '2026-12-11'")
    sql("DELETE FROM daily_bar_fills")
    if source:
        bar_fills.record("SPY", source, [FilledBar("2026-12-11", 1.0, 1.0, 1.0, None)], 0.0)
    assert client.get("/api/market-regime").json()["current"]["price_source"] == source
    assert "price_source" not in str(client.get("/api/market-regime/current").json())  # Home Assistant reads it
    assert ("price_note" in tool._regime_part([], [])) is bool(source)


def test_a_history_that_ends_too_early_is_no_basis_for_the_recompute(spy):
    frames = {"SPY": spy.full.iloc[:-3]}
    with patch.object(regime_engine.yahoo_engine, "get_price_history", return_value=frames), pytest.raises(RuntimeError, match="ends before"):
        regime_engine.recompute_us_regimes(GAP[0], GAP[-1])


@pytest.mark.parametrize("source", ["finviz", None])
def test_the_prompts_and_the_change_report_name_the_source(source):
    from ai_prompts.ai_engine import AIPromptEngine
    from ai_prompts.ai_regime_engine import AIRegimePromptEngine
    from ai_prompts.ai_sentiment_engine import AISentimentPromptEngine
    from mcp_server.tools import get_changes
    for table in ("market_regimes", "price_hmm_states", "daily_bar_fills"):
        sql(f"DELETE FROM {table}")
    for day in ("2026-12-10", "2026-12-11"):
        sql("INSERT INTO market_regimes (date, us_regime_label, us_turbulence, uk_regime_label, uk_turbulence, price_hmm_state, price_hmm_label, price_hmm_prob) VALUES (?, 'Normal', 14.0, 'Normal', 12.0, 0, 'Bull', 0.9)", (day,))
    if source:
        bar_fills.record("SPY", source, [FilledBar("2026-12-11", 1.0, 1.0, 1.0, None)], 0.0)
    note = "2026-12-11 (SPY price filled from Finviz during a Yahoo outage)"
    expected = 1 if source else 0
    assert AIPromptEngine()._get_macro_context().count(note) == expected
    assert AISentimentPromptEngine().generate_us_prompt("US Market Health Check").count(note) == expected
    assert AIRegimePromptEngine().generate_prompt("Plain English Briefing").count(note) == 2 * expected
    window = SimpleNamespace(since="2026-12-01", days=20)
    with patch.object(get_changes, "_history_notes", side_effect=lambda name, series, *a: {"": {"first": series[-1], "last": series[-1]}} if name == "US Market Volatility" else {}), \
            patch.object(get_changes, "history_window", return_value=[{"date": "2026-12-11", "us_regime_label": "Normal"}]):
        assert ("price_note" in get_changes._regime(window, [])) is bool(source)
