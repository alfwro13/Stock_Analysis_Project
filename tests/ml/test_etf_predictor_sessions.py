"""ETF Price Predictor: session dates, starting price and which forecast is stored."""
from datetime import date, datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

import ml.etf_predictor_engine as engine
from db import database as db
from db import schema

pytestmark = [
    pytest.mark.db, pytest.mark.usefixtures("offline_yahoo"),
    pytest.mark.restore_tables("etf_predictor_configs", "etf_predictor_predictions", "data_migrations", "data_source_call_log", "data_source_call_stats"),
]
US = ["AAA", "BBB", "CCC"]


@pytest.fixture
def at(monkeypatch):
    def _set(text):
        fixed = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)

        class _Fake(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
        monkeypatch.setattr("time_engine.datetime", _Fake)
        monkeypatch.setattr("ml.etf_predictor_engine.datetime", _Fake)
        monkeypatch.setattr("markets.price_age.datetime", _Fake)
    return _set


@pytest.fixture
def config_id():
    return db.create_etf_predictor_config(name="Sessions", etf_ticker="ZZETF.L", constituents=[{"ticker": t, "weight": 1 / 3} for t in US])


def _daily(columns, days):
    return pd.DataFrame(columns, index=pd.to_datetime(days))


def _bars(rows):
    return pd.DataFrame({"Close": [price for _, price in rows]}, index=pd.to_datetime([stamp for stamp, _ in rows]))


def _run(config_id, daily, intraday, stored=None):
    with patch.object(engine, "detect_etf_info", return_value={"exchange": "LSE", "currency": "USD", "name": "ZZETF"}), \
         patch.object(engine, "load_daily_close", return_value=stored), \
         patch.object(engine.yahoo_engine, "get_price_history", return_value={}):
        return engine.run_prediction(config_id, daily, intraday)


def _stored(config_id):
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM etf_predictor_predictions WHERE config_id = ? ORDER BY target_date", (config_id,))]
    finally:
        conn.close()


@pytest.mark.parametrize("now, next_open, last_opened", [
    ("2026-12-24 22:00", date(2026, 12, 29), date(2026, 12, 24)),
    ("2026-12-28 13:30", date(2026, 12, 29), date(2026, 12, 24)),
    ("2026-12-29 06:30", date(2026, 12, 29), date(2026, 12, 24)),
    ("2026-12-29 12:30", date(2026, 12, 29), date(2026, 12, 29)),
    ("2026-12-29 22:00", date(2026, 12, 30), date(2026, 12, 29)),
])
def test_dates_follow_the_sessions_of_the_exchange(at, now, next_open, last_opened):
    at(now)
    assert engine.get_next_open_date("LSE") == next_open
    assert engine._last_trading_date_for_exchange("LSE") == last_opened


def test_close_of_a_half_day_is_its_own(at):
    at("2026-12-29 06:30")
    assert engine._exchange_close_utc_dt("LSE", date(2026, 12, 24)) == datetime(2026, 12, 24, 12, 30)


DAYS = ["2026-12-15", "2026-12-16"]


def _morning(etf_closes):
    daily = _daily({"ZZETF.L": etf_closes, **{t: [100.0, 101.0] for t in US}}, DAYS)
    intraday = {t: _bars([("2026-12-16 16:25", 100.0), ("2026-12-16 20:55", 102.0)]) for t in US}
    return daily, intraday


def test_missing_newest_close_comes_from_the_stored_history(at, config_id):
    at("2026-12-17 06:30")
    daily, intraday = _morning([50.0, None])
    stored = pd.Series([50.0, 52.0], index=pd.to_datetime(DAYS))
    result = _run(config_id, daily, intraday, stored)
    assert (result["last_etf_close"], result["base_source"]) == (52.0, "stored_history")
    assert result["predicted_price"] == pytest.approx(53.04)


def test_stored_history_on_another_scale_is_not_used(at, config_id):
    at("2026-12-17 06:30")
    daily, intraday = _morning([50.0, None])
    intraday["ZZETF.L"] = _bars([("2026-12-16 16:20", 52.5), ("2026-12-16 17:30", 99.0)])
    stored = pd.Series([5000.0, 5200.0], index=pd.to_datetime(DAYS))
    result = _run(config_id, daily, intraday, stored)
    assert (result["last_etf_close"], result["base_source"]) == (52.5, "intraday_bar")


def test_no_close_of_the_last_session_is_an_error_and_stores_nothing(at, config_id):
    at("2026-12-17 06:30")
    daily, intraday = _morning([50.0, None])
    assert _run(config_id, daily, intraday)["status"] == "error"
    assert _stored(config_id) == []


def test_move_from_before_the_etf_close_does_not_count_after_a_us_holiday(at, config_id):
    """Tuesday after Labor Day: Friday's US move is already in Monday's London close."""
    at("2026-09-08 06:30")
    daily = _daily({"ZZETF.L": [49.0, 49.5, 50.0], **{t: [100.0, 110.0, None] for t in US}}, ["2026-09-03", "2026-09-04", "2026-09-07"])
    intraday = {t: _bars([("2026-09-04 19:55", 110.0)]) for t in US}
    result = _run(config_id, daily, intraday)
    assert result["predicted_change_pct"] == 0.0
    assert result["predicted_price"] == 50.0


def test_right_after_the_etf_close_the_days_move_is_not_counted_again(at, config_id):
    """16:32 UTC: no US bar after London's close has arrived yet, and the daily data ends the day before."""
    at("2026-12-16 16:32")
    daily = _daily({"ZZETF.L": [49.0, 50.0, 52.0], **{t: [99.0, 100.0, None] for t in US}}, ["2026-12-14", *DAYS])
    intraday = {t: _bars([("2026-12-16 15:00", 103.0), ("2026-12-16 16:25", 104.0)]) for t in US}
    result = _run(config_id, daily, intraday)
    assert (result["predicted_change_pct"], result["prediction_type"], result["next_open_date"]) == (0.0, "next_open", "2026-12-17")


def test_constituent_without_its_last_session_is_left_out(at):
    at("2026-12-17 06:30")
    since = datetime(2026, 12, 16, 16, 30)
    assert engine._daily_return_since(pd.Series([100.0], index=pd.to_datetime(["2026-12-15"])), "NYSE", since) is None
    assert engine._daily_return_since(pd.Series([100.0, 103.0], index=pd.to_datetime(DAYS)), "NYSE", since) == pytest.approx(0.03)


@pytest.mark.parametrize("since", [None, datetime(2026, 12, 29, 16, 30)])
def test_a_constituent_that_stopped_trading_counts_as_zero_and_is_named(since, caplog):
    """Its last stored move is weeks old; the other constituents keep their own move."""
    daily = _daily({t: [100.0, 101.0] for t in US}, ["2026-12-28", "2026-12-29"])
    with patch.object(engine, "last_bar_without_new_price", side_effect=lambda t, *_: date(2026, 12, 16) if t == "AAA" else None), \
         patch.object(engine, "_daily_return_since", return_value=0.01):
        result = engine._compute_holdings_prediction(daily, [{"ticker": t, "weight": 1 / 3} for t in US], None, 50.0, None, None, since)
    moves = {c["ticker"]: c["return_pct"] for c in result["contributions"]}
    assert moves == {"AAA": 0.0, "BBB": 1.0, "CCC": 1.0} and result["n_holdings_used"] == 3
    assert "AAA: no new daily price since 2026-12-16" in caplog.text


def test_fx_move_counts_from_the_etf_close(at):
    intraday = {"GBPUSD=X": _bars([("2026-12-16 16:25", 1.25), ("2026-12-16 21:00", 1.30)])}
    assert engine._fx_level_at("GBPUSD=X", pd.DataFrame(), intraday, datetime(2026, 12, 16, 16, 30)) == 1.25
    assert engine._fx_level_at(None, pd.DataFrame(), {}, datetime(2026, 12, 16, 16, 30)) is None


def test_last_forecast_before_the_open_wins_and_a_later_one_is_not_stored(at, config_id):
    daily, intraday = _morning([50.0, 52.0])
    at("2026-12-16 22:00")
    _run(config_id, daily, intraday)
    at("2026-12-17 06:30")
    intraday = {t: _bars([("2026-12-16 16:25", 100.0), ("2026-12-17 06:00", 104.0)]) for t in US}
    _run(config_id, daily, intraday)
    rows = _stored(config_id)
    assert [(r["target_date"], r["run_at"], r["predicted_price"]) for r in rows] == [("2026-12-17", "2026-12-17 06:30 UTC", 54.08)]
    db.fill_etf_actual(config_id, "2026-12-17", 54.0, "next_open")
    at("2026-12-17 07:00")
    _run(config_id, daily, _morning([50.0, 52.0])[1])
    assert _stored(config_id)[0]["predicted_price"] == 54.08


def test_next_open_forecast_made_while_the_etf_trades_is_not_stored(at, config_id):
    at("2026-12-17 10:00")
    daily = _daily({"ZZETF.L": [50.0, 52.0, 53.0], **{t: [100.0, 101.0, None] for t in US}}, [*DAYS, "2026-12-17"])
    result = _run(config_id, daily, {})
    assert (result["status"], result["base_source"], result["prediction_type"]) == ("success", "live_price", "next_open")
    assert result["stored"] is False
    assert _stored(config_id) == []


def test_overlay_measures_the_etf_from_the_forecasts_starting_price(at, config_id):
    at("2026-12-17 06:30")
    daily = _daily({"ZZETF.L": [50.0, None], **{t: [100.0, 101.0] for t in US}}, DAYS)
    config = db.get_etf_predictor_config(config_id)
    assert engine.get_etf_intraday_overlay_data(config, {"last_etf_close": 52.0}, {}, daily)["etf_last_close"] == 52.0
    assert engine.get_etf_intraday_overlay_data(config, None, {}, daily)["etf_last_close"] == 50.0


def test_closed_day_run_is_skipped_only_without_new_trading(at, config_id):
    config = db.get_etf_predictor_config(config_id)
    at("2026-12-25 06:30")
    assert engine.closed_day_run_adds_nothing(config) is False
    forecast = {"as_of_utc": "2026-12-24 22:00 UTC", "next_open_date": "2026-12-29", "prediction_type": "next_open", "predicted_price": 1.0, "last_etf_close": 1.0}
    db.log_etf_prediction(config_id, forecast)
    assert engine.closed_day_run_adds_nothing(config) is True
    at("2026-12-28 22:00")
    assert engine.closed_day_run_adds_nothing(config) is False
    at("2026-12-29 06:30")
    assert engine.closed_day_run_adds_nothing(config) is False


def test_scheduled_run_keeps_the_stored_forecast_on_a_closed_day(config_id):
    from scheduling import scheduler_jobs
    with patch.object(engine, "closed_day_run_adds_nothing", return_value=True), patch.object(engine, "run_prediction") as run:
        scheduler_jobs.run_etf_predictor_job(config_id)
    run.assert_not_called()


def _log(config_id, run_at, target, base, predicted=101.0):
    db.log_etf_prediction(config_id, {"as_of_utc": run_at, "next_open_date": target, "prediction_type": "next_open",
                                      "predicted_price": predicted, "predicted_change_pct": 1.0, "last_etf_close": base})


def test_migration_deletes_closed_days_and_marks_older_bases(config_id, tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "HISTORICAL_DIR", tmp_path)
    # 2.0 was paid on the 17th, so the file holds the earlier closes lowered: 100 and 104 were traded.
    factor = 102.0 / 104.0
    pd.DataFrame({"Close": [100.0 * factor, 104.0 * factor, 103.0], "Dividends": [0.0, 0.0, 2.0]},
                 index=pd.to_datetime(["2026-12-15", "2026-12-16", "2026-12-17"])).to_parquet(tmp_path / "ZZETF.L.parquet")
    _log(config_id, "2026-12-17 06:30 UTC", "2026-12-17", 100.0)
    _log(config_id, "2026-12-17 22:00 UTC", "2026-12-18", 103.0)
    _log(config_id, "2026-12-16 22:00 UTC", "2026-12-21", 77.0)
    _log(config_id, "2026-12-24 22:00 UTC", "2026-12-25", 103.0)
    conn = db.get_connection()
    try:
        assert schema._check_etf_forecasts(conn.cursor()) == (1, 1, True)
        conn.commit()
    finally:
        conn.close()
    assert [(r["target_date"], r["wrong_base"]) for r in _stored(config_id)] == [("2026-12-17", 1), ("2026-12-18", 0), ("2026-12-21", 0)]


def test_marked_forecasts_do_not_count(config_id):
    _log(config_id, "2026-12-17 06:30 UTC", "2026-12-17", 100.0)
    _log(config_id, "2026-12-18 06:30 UTC", "2026-12-18", 100.0)
    for day in ("2026-12-17", "2026-12-18"):
        db.fill_etf_actual(config_id, day, 101.0, "next_open")
    conn = db.get_connection()
    try:
        conn.execute("UPDATE etf_predictor_predictions SET wrong_base = 1 WHERE config_id = ? AND target_date = '2026-12-17'", (config_id,))
        conn.commit()
    finally:
        conn.close()
    found = db.get_etf_accuracy(config_id)["next_open"]
    assert len(found["rows"]) == 2
    assert (found["summary"]["total_predictions"], found["summary"]["resolved_count"], found["summary"]["wrong_base_count"]) == (1, 1, 1)
    assert len(db.get_recent_prediction_errors(config_id, "next_open")) == 1


def test_regression_skips_pairs_across_a_missing_bar(at):
    """One missing ETF bar must take only its own pair out of the fit."""
    at("2026-12-17 06:30")
    days = pd.bdate_range("2026-10-01", "2026-12-16")
    us = pd.DataFrame({t: range(100, 100 + len(days)) for t in US}, index=days, dtype=float)
    frame = pd.DataFrame({"Open": 50.0, "Close": 50.0}, index=days)
    df = us.assign(**{"ZZETF.L": frame["Close"]})
    counts = []
    for etf in (frame, frame.drop(frame.index[30])):
        with patch.object(engine.yahoo_engine, "get_price_history", return_value={"ZZETF.L": etf}):
            counts.append(engine._compute_regression_prediction(df, "ZZETF.L", 50.0, US, session=date(2026, 12, 16))["n_observations"])
    assert counts[0] - counts[1] == 2
