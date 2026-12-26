"""VIX Percentile: the stored daily history, its two percentiles, the alert rule and the alert the nightly run sends."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from db.database import get_connection
from macro import regime_engine, vix_percentile
from macro.vix_percentile import update_vix_percentile, vix_alert_text, vix_snapshot
from tests.macro.test_regime_engine import _make_spy_vix_ftse

pytestmark = pytest.mark.restore_tables("vix_percentiles")

# Weekly closes reach back to 1990; the daily tail is what the stored ^VIX and SPY histories hold.
_OLD = pd.date_range("1990-01-05", "2023-12-29", freq="W-FRI")
_RECENT = pd.bdate_range("2024-01-01", periods=400)


def _days(index):
    return [d.strftime("%Y-%m-%d") for d in index]


def _values(n, seed=1):
    return np.round(np.random.default_rng(seed).uniform(10, 40, n), 4)


def _long_frames(vix_index=None, sp500_index=None):
    index = _OLD.append(_RECENT)
    vix_index = index if vix_index is None else vix_index
    sp500_index = index if sp500_index is None else sp500_index
    return {
        "^VIX": pd.DataFrame({"Close": _values(len(vix_index))}, index=vix_index),
        "^GSPC": pd.DataFrame({"Close": np.full(len(sp500_index), 4000.0)}, index=sp500_index),
    }


def _recent(index, values):
    return pd.Series(values, index=_days(index), dtype=float)


def _run(vix, spy, long_frames=None):
    """One nightly update; returns the answer and the long-history download mock."""
    series = {"^VIX": vix, "SPY": spy}
    with patch.object(vix_percentile, "_recent_closes", side_effect=lambda t: None if series[t] is None else series[t].copy()), \
         patch.object(vix_percentile.yahoo_engine, "get_price_history",
                      return_value={k: f.copy() for k, f in (long_frames or {}).items()}) as download:
        return update_vix_percentile(), download


def _stored():
    conn = get_connection()
    try:
        return {r["date"]: dict(r) for r in conn.execute("SELECT * FROM vix_percentiles ORDER BY date")}
    finally:
        conn.close()


def _clear():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM vix_percentiles")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _empty_table():
    _clear()


def _inputs(n=300):
    index = _RECENT[:n]
    return _recent(index, _values(n, seed=2)), _recent(index, np.linspace(400, 500, n))


class TestHistory:
    def test_first_run_stores_the_long_history_on_sp500_sessions_only(self):
        vix, spy = _inputs()
        holiday = pd.Timestamp("1995-07-04")
        no_session = _RECENT[10]
        frames = _long_frames(vix_index=_OLD.append(_RECENT).append(pd.DatetimeIndex([holiday])).sort_values())

        result, _ = _run(vix, spy.drop(no_session.strftime("%Y-%m-%d")), frames)

        stored = _stored()
        assert list(stored)[0] == "1990-01-05"
        assert holiday.strftime("%Y-%m-%d") not in stored
        assert no_session.strftime("%Y-%m-%d") not in stored
        assert len(stored) == len(_OLD) + 299
        rows = list(stored.values())
        assert all(r["percentile"] is None and r["percentile_1y"] is None for r in rows[:252])
        assert all(r["percentile"] is not None for r in rows[252:])
        assert result["date"] == _days(_RECENT)[299]
        assert result["close"] == vix.iloc[-1]
        assert result["percentile"] == rows[-1]["percentile"]

    def test_the_next_run_adds_new_days_and_takes_only_the_newest_stored_close_again(self):
        vix, spy = _inputs(302)
        _run(vix.iloc[:300], spy.iloc[:300], _long_frames())
        before = _stored()

        _, download = _run(vix * 1.5, spy, _long_frames())

        after = _stored()
        download.assert_not_called()
        *older, newest = before
        assert {d: after[d] for d in older} == {d: before[d] for d in older}
        assert after[newest]["close"] == vix.iloc[299] * 1.5 and before[newest]["close"] == vix.iloc[299]
        assert [d for d in after if d not in before] == _days(_RECENT)[300:302]

    def test_a_session_that_one_run_missed_is_added_by_the_next(self):
        vix, spy = _inputs(302)
        _run(vix.iloc[:301].drop(vix.index[298]), spy.iloc[:301], _long_frames())
        before = _stored()
        assert vix.index[298] not in before

        _run(vix, spy)

        after = _stored()
        assert after[vix.index[298]]["close"] == vix.iloc[298]
        assert after[vix.index[299]] == before[vix.index[299]]

    @pytest.mark.parametrize("frames", [
        lambda: _long_frames(vix_index=_RECENT, sp500_index=_RECENT),
        lambda: _long_frames(vix_index=_OLD[_OLD >= "1995-01-01"].append(_RECENT)),
        lambda: _long_frames(vix_index=_OLD[_OLD < "1996-01-01"]),
        lambda: _long_frames(vix_index=_OLD[(_OLD < "2001-01-01") | (_OLD > "2001-03-01")].append(_RECENT)),
        lambda: {"^VIX": _long_frames()["^VIX"]},
        lambda: {},
    ], ids=["two years only", "starts in 1995", "ends in 1995", "two months missing", "no S&P 500", "no answer"])
    def test_an_incomplete_long_history_stores_nothing(self, frames):
        vix, spy = _inputs()
        result, download = _run(vix, spy, frames())
        assert result == {}
        download.assert_called_once()
        assert _stored() == {}

    @pytest.mark.parametrize("missing", ["^VIX", "SPY"])
    def test_without_a_daily_history_nothing_happens(self, missing):
        series = dict(zip(("^VIX", "SPY"), _inputs()))
        series[missing] = None
        result, download = _run(series["^VIX"], series["SPY"], _long_frames())
        assert result == {}
        download.assert_not_called()

    def test_the_past_year_percentile_uses_only_the_252_sessions_before_the_day(self):
        vix, spy = _inputs()
        _run(vix, spy, _long_frames())
        rows = list(_stored().values())
        closes = [r["close"] for r in rows]
        for position in (252, len(rows) - 1):
            year = closes[position - 252:position]
            assert rows[position]["percentile_1y"] == pytest.approx(sum(v < closes[position] for v in year) / 252)
            assert rows[position]["percentile"] == pytest.approx(sum(v < closes[position] for v in closes[:position]) / position)
        assert rows[251]["percentile_1y"] is None
        assert rows[-1]["percentile_1y"] != rows[-1]["percentile"]

    def test_the_snapshot_is_the_newest_row_with_the_first_day_of_the_history(self):
        assert vix_snapshot() is None
        vix, spy = _inputs()
        _run(vix, spy, _long_frames())
        newest = list(_stored().values())[-1]
        assert vix_snapshot() == newest | {"history_from": "1990-01-05"}


class TestAlertRule:
    _FELL = [500.0, 499.0, 498.0]

    @pytest.mark.parametrize("percentiles, spy_tail, alert", [
        ((0.95, 0.95), _FELL, True),
        ((0.949, 0.99), _FELL, False),
        ((0.99, 0.949), _FELL, False),
        ((None, 0.99), _FELL, False),
        ((0.99, 0.99), [500.0, 501.0, 502.0], False),
        ((0.99, 0.99), [500.0, 490.0, 500.0], False),
        ((0.99, 0.99), [500.0, 480.0, 499.0], True),
    ], ids=["exactly 0.95", "first session below", "second session below", "one session only",
            "S&P 500 up", "S&P 500 flat over two sessions", "up on the day, down over two"])
    def test_two_very_high_sessions_and_a_falling_sp500(self, percentiles, spy_tail, alert):
        vix, spy = _inputs()
        spy.iloc[-3:] = spy_tail
        with patch.object(vix_percentile, "expanding_percentiles",
                          side_effect=lambda values, _: [0.5] * (len(values) - 2) + list(percentiles)):
            result, _ = _run(vix, spy, _long_frames())
        assert result["alert"] is alert

    def test_no_alert_when_the_vix_has_no_close_for_the_session_between(self):
        vix, spy = _inputs()
        spy.iloc[-3:] = [500.0, 490.0, 480.0]
        with patch.object(vix_percentile, "expanding_percentiles", side_effect=lambda values, _: [0.99] * len(values)):
            assert _run(vix.drop(vix.index[-2]), spy, _long_frames())[0]["alert"] is False
            _clear()
            assert _run(vix, spy, _long_frames())[0]["alert"] is True

    def test_the_alert_text(self):
        text = vix_alert_text({"close": 41.26, "date": "2026-03-03", "percentile": 0.9799, "alert": True})
        assert "the VIX closed at 41.3 on 2026-03-03, higher than on 97% of days since 1990" in text
        assert "The last two sessions were both at 95% or above, and the S&P 500 fell over them." in text
        assert "not a sell signal" in text
        assert "systemic" not in text.lower()


class TestNightlyRegimeStep:
    @pytest.mark.restore_tables("vix_percentiles", "market_regimes")
    @pytest.mark.parametrize("outcome, expected", [({"alert": True}, {"alert": True}), (RuntimeError("boom"), {})])
    def test_the_regime_run_hands_on_the_vix_answer_and_survives_a_failure(self, outcome, expected):
        kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
        spy, vix, ftse = _make_spy_vix_ftse(spy_daily_std=0.01)
        with patch.object(regime_engine.yahoo_engine, "get_price_history", return_value={"SPY": spy, "^VIX": vix, "^FTSE": ftse}), \
             patch.object(regime_engine, "run_price_regime_hmm", return_value={}), \
             patch.object(regime_engine, "update_vix_percentile", **kwargs):
            assert regime_engine.calculate_market_regime() == {"hmm": {}, "vix": expected}
