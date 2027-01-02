"""Yahoo's own dividend amounts against yfinance's price repair (data_sources/dividend_repair.py)."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import data_sources.yahoo_engine as yahoo_engine_module
from data_sources import dividend_repair
from data_sources.dividend_repair import keep_plausible_dividends
from db.database import get_connection
from ml import ml_backfill_engine

pytestmark = pytest.mark.restore_tables("dividend_corrections", "quant_signals", "score_history")
DAYS = pd.bdate_range(end="2026-12-24", periods=120)
EX = 80


def _frame(close, dividends, share=None, unit=1.0):
    """Adj Close holds `share` of the price for each (position, amount) dividend, by default the amount itself."""
    frame = pd.DataFrame({"Close": np.asarray(close, float) * unit, "Dividends": 0.0}, index=DAYS)
    factor = np.ones(len(DAYS))
    for position, amount in dividends:
        frame.iloc[position, 1] = amount * unit
        factor[:position] *= 1 - (amount / close[position - 1] if share is None else share)
    frame["Adj Close"] = frame["Close"] * factor
    return frame


def _step(frame, position=EX):
    factor = frame["Adj Close"] / frame["Close"]
    return 1 - factor.iloc[position - 1] / factor.iloc[position]


@pytest.mark.parametrize("unit", [1.0, 0.01])
@pytest.mark.parametrize("repaired, share", [(0.262, 0.00042), (2620.0, 26.2 / 624), (26.2, 0.00042)], ids=["too small", "too large", "only the adjustment"])
def test_a_plausible_amount_is_kept_and_carried_in_full(unit, repaired, share):
    close = np.full(120, 624.0)
    fixed, cases = keep_plausible_dividends(_frame(close, [(EX, 26.2)]), _frame(close, [(EX, repaired)], share, unit), unit)
    assert fixed["Dividends"].iloc[EX] == pytest.approx(26.2 * unit) and _step(fixed) == pytest.approx(26.2 / 624.0)
    assert fixed["Adj Close"].iloc[EX:].tolist() == fixed["Close"].iloc[EX:].tolist()
    [case] = cases
    assert (case.ex_date, case.amount, case.repaired_amount) == (DAYS[EX].date().isoformat(), pytest.approx(26.2), pytest.approx(repaired))


@pytest.mark.parametrize("yahoo, repaired", [(1232.0, 12.32), (0.2273, 22.73), (0.35, 0.35)], ids=["more than the price", "almost nothing", "low yield"])
def test_an_implausible_amount_keeps_the_repair(yahoo, repaired):
    close = np.full(120, 624.0)
    held = _frame(close, [(EX, repaired)])
    fixed, cases = keep_plausible_dividends(_frame(close, [(EX, yahoo)]), held, 1.0)
    assert fixed is held and cases == []


def test_a_right_repair_and_a_moved_dividend_are_left_alone():
    close = np.full(120, 624.0)
    right = _frame(close, [(EX, 26.2)])
    assert keep_plausible_dividends(right, right, 1.0) == (right, [])
    moved = _frame(close, [(EX + 2, 26.2)])
    assert keep_plausible_dividends(right, moved, 1.0) == (moved, [])


def test_each_dividend_gets_its_own_step_and_a_stray_or_missing_close_does_not_judge_it():
    close = np.full(120, 624.0)
    yahoo = _frame(close, [(30, 13.0), (EX, 26.2)])
    yahoo.iloc[EX - 1, 0], yahoo.iloc[30, 0] = 6.24, np.nan
    fixed, cases = keep_plausible_dividends(yahoo, _frame(close, [(30, 0.13), (EX, 0.262)]), 1.0)
    assert _step(fixed, 30) == pytest.approx(13.0 / 624.0) and _step(fixed) == pytest.approx(26.2 / 624.0) and len(cases) == 2


def test_a_dividend_on_the_first_bar_has_only_its_amount_corrected():
    yahoo = _frame(np.full(120, 624.0), [])
    repaired = yahoo.copy()
    yahoo.iloc[0, 1], repaired.iloc[0, 1] = 6.2, 620.0
    fixed, [case] = keep_plausible_dividends(yahoo, repaired, 1.0)
    assert fixed["Dividends"].iloc[0] == 6.2 and case.repaired_share is None and (fixed["Adj Close"] == repaired["Adj Close"]).all()


@pytest.mark.parametrize("amount", [26.2, 2.0])
def test_the_repair_of_yfinance_runs_first_and_its_wrong_unit_is_overruled(amount):
    """Runs yfinance's own _standardise_currency and _fix_bad_div_adjust, so a release that changes or renames them fails here. Yahoo adjusts pence prices by the amount in pounds."""
    close = 624.0 * np.exp(np.cumsum(np.random.default_rng(3).normal(0, 0.01, 120)))
    frame = _frame(close, [(EX, amount)], amount / 100 / close[EX - 1])
    for column in ("Open", "High", "Low"):
        frame[column] = frame["Close"]
    frame["Volume"], frame["Stock Splits"] = 1000, 0.0
    frame.index = frame.index.tz_localize("Europe/London")
    history = yahoo_engine_module.PriceHistory(None, "ZZA.L", "Europe/London")
    history._history_metadata = {"currency": "GBp", "regularMarketPrice": close[-1]}
    original = yahoo_engine_module._yf_fix_bad_div_adjust

    def too_small(self, df, *args):
        result = original(self, df, *args).copy()
        result.loc[result.index[EX], "Dividends"] = amount / 10000
        return result

    with patch.object(yahoo_engine_module, "_yf_fix_bad_div_adjust", too_small):
        converted, currency, _ = history._standardise_currency(frame, "GBp")
        history._history_metadata["currency"] = currency
        result = history._fix_bad_div_adjust(converted, "1d", False, currency)
    assert _rows("ZZA.L") == []
    dividend_repair.record_noted()
    assert result["Dividends"].iloc[EX] == pytest.approx(amount / 100) and _step(result) == pytest.approx(amount / close[EX - 1], rel=1e-3)
    assert _rows("ZZA.L") == [(DAYS[EX].date().isoformat(), pytest.approx(amount), None)]


def test_a_failing_check_keeps_the_repair_of_yfinance():
    frame = _frame(np.full(120, 624.0), [(EX, 26.2)])
    history = yahoo_engine_module.PriceHistory(None, "ZZA.L", "Europe/London")
    history._yahoo_dividends, history._price_unit = frame["Dividends"], 1.0
    repaired = frame.copy()
    with patch.object(yahoo_engine_module, "_yf_fix_bad_div_adjust", return_value=repaired), \
         patch.object(dividend_repair, "keep_plausible_dividends", side_effect=ValueError):
        assert history._fix_bad_div_adjust(frame, "1d", False, "GBP") is repaired


def test_a_history_with_capital_gains_is_left_alone():
    close = np.full(120, 624.0)
    held = _frame(close, [(EX, 2.0)], 0.05)
    held["Capital Gains"] = 0.0
    held.iloc[EX, held.columns.get_loc("Capital Gains")] = 31.2
    fixed, cases = keep_plausible_dividends(_frame(close, [(EX, 2.0)]), held, 1.0)
    assert fixed is held and cases == []


def test_a_zero_adjusted_close_before_the_ex_date_does_not_break_the_check():
    close = np.full(120, 624.0)
    held = _frame(close, [(EX, 0.262)])
    held.iloc[EX - 1, held.columns.get_loc("Adj Close")] = 0.0
    fixed, [case] = keep_plausible_dividends(_frame(close, [(EX, 26.2)]), held, 1.0)
    assert fixed["Dividends"].iloc[EX] == 26.2 and np.isfinite(fixed["Adj Close"]).all() and case.repaired_share == pytest.approx(0.262 / 624.0)


def _rows(ticker):
    conn = get_connection()
    try:
        return [tuple(row) for row in conn.execute("SELECT ex_date, amount, rebuilt_at FROM dividend_corrections WHERE ticker = ? ORDER BY ex_date", (ticker,))]
    finally:
        conn.close()


def _seed_signal(ticker, day="2026-12-23"):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO quant_signals (ticker, date, close_price) VALUES (?, ?, 1.0)", (ticker, day))
        conn.commit()
    finally:
        conn.close()


def _case(day=EX, amount=26.2):
    return dividend_repair.Correction(DAYS[day].date().isoformat(), amount, amount / 100, 0.0004)


def _rebuild(history, spy_days=DAYS, written_at=float("inf")):
    spy = pd.DataFrame({"Close": 1.0}, index=spy_days)
    with patch.object(ml_backfill_engine, "download_spy_benchmark", return_value=spy), \
         patch.object(ml_backfill_engine, "load_or_fetch_daily_history", return_value=history), \
         patch.object(ml_backfill_engine, "daily_history_written_at", return_value=written_at), \
         patch.object(ml_backfill_engine, "rebuild_quant_history", return_value=5) as rebuild:
        return ml_backfill_engine.rebuild_corrected_dividends(), rebuild


def test_rows_are_recomputed_once_from_the_first_corrected_day():
    _seed_signal("ZZA.L", DAYS[0].date().isoformat())
    dividend_repair.record("ZZA.L", [_case(), _case(30, 13.0)])
    dividend_repair.record("ZZB.L", [_case()])
    history = _frame(np.full(120, 624.0), [(30, 13.0), (EX, 26.2)])
    done, rebuild = _rebuild(history)
    assert done == 1 and rebuild.call_args.args[0] == "ZZA.L" and rebuild.call_args.args[2] == DAYS[30].date().isoformat()
    dividend_repair.record("ZZA.L", [_case()])
    assert all(row[2] for row in _rows("ZZA.L")) and _rebuild(history)[0] == 0


@pytest.mark.parametrize("amount, spy_days, written_at", [(0.262, DAYS, float("inf")), (26.2, DAYS[:-1], float("inf")), (26.2, DAYS, 0.0)],
                         ids=["file not corrected yet", "SPY behind", "file not written since"])
def test_a_ticker_waits(amount, spy_days, written_at):
    _seed_signal("ZZA.L")
    dividend_repair.record("ZZA.L", [_case(30)])
    done, rebuild = _rebuild(_frame(np.full(120, 624.0), [(30, amount)]), spy_days, written_at)
    assert done == 0 and not rebuild.called and dividend_repair.awaiting_rebuild() == {"ZZA.L": "2026-12-23"}


def test_an_amount_rescaled_with_its_price_counts_as_reached():
    _seed_signal("ZZA.L")
    dividend_repair.record("ZZA.L", [_case(amount=0.262)])
    assert _rebuild(_frame(np.full(120, 624.0), [(EX, 26.2)]))[0] == 1


def test_hourly_bars_loaded_during_the_level_shift_repair_do_not_replace_the_daily_dividends():
    """yfinance's _fix_unexplained_level_shifts calls history() on the same object."""
    history = yahoo_engine_module.PriceHistory(None, "ZZA.L", "Europe/London")
    history._history_metadata = {"currency": "GBp", "regularMarketPrice": 624.0}
    daily = _frame(np.full(120, 624.0), [(EX, 26.2)]).assign(Volume=1000)
    for column in ("Open", "High", "Low"):
        daily[column] = daily["Close"]
    daily.index = daily.index.tz_localize("Europe/London")
    hourly = daily.iloc[:5].assign(Dividends=0.0)
    converted, _, _ = history._standardise_currency(daily, "GBp")

    def loads_hourly_bars(self, df, *args):
        self._standardise_currency(hourly.copy(), "GBP")
        return df

    with patch.object(yahoo_engine_module, "_yf_fix_unexplained_level_shifts", loads_hourly_bars):
        history._fix_unexplained_level_shifts(converted, "1d", "Europe/London")
    assert history._yahoo_dividends.iloc[EX] == 26.2 and history._price_unit == pytest.approx(0.01) and history._prices_converted
