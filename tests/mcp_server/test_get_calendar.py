"""get_calendar tool: earnings and ex-dividend dates of held and watched tickers inside the window, macro events with their past results and SPY moves, window and row caps, coverage and staleness markers, read-only."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from constants import MCP_CALENDAR_MAX_DAYS, MCP_CALENDAR_MAX_ROWS
from db.database import add_transaction, create_account, get_connection
from db.account_store import add_watchlist_item, get_watchlist_account
from scheduling.scheduler_engine import job_label

from mcp_server.tools.get_calendar import _macro_start

from .helpers import ACCOUNT_TABLES, SEASONAL_COMPUTED_AT, call, emptied_tables, rpc, seasonal_card, seasonal_data, seasonal_stat, table_counts, tool_data

HELD, WATCHED, FAR, UNKNOWN, PAST = "ZZCALH", "ZZCALW", "ZZCALF", "ZZCALU", "ZZCALP"
_TICKERS = (HELD, WATCHED, FAR, UNKNOWN, PAST)
_STAMP = "%Y-%m-%d %H:%M:%S"


def _day(days_from_now=0):
    return (datetime.now(timezone.utc) + timedelta(days=days_from_now)).strftime("%Y-%m-%d")


pytestmark = pytest.mark.restore_tables("watchlist_target_changes", "scheduler_run_history")


def _at(days_from_now=0, hours=14):
    base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (base + timedelta(days=days_from_now, hours=hours)).strftime(_STAMP)


def _filled(finished_at, job_id="macro_calendar_job"):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, 'scheduled', 'success')",
            (job_id, finished_at, finished_at),
        )
        conn.commit()
    finally:
        conn.close()


def _epoch(stamp):
    return datetime.strptime(stamp, _STAMP).replace(tzinfo=timezone.utc).timestamp()


def _due(monkeypatch, default, **per_job):
    """Pins each fill job's last due run (epoch of a stamp); a job set to None is unscheduled."""
    def last_due(job_id, now=None, lookback_days=8):
        stamp = per_job.get(job_id, default)
        return _epoch(stamp) if stamp else None
    monkeypatch.setattr("scheduling.scheduler_engine.last_due_run_epoch", last_due)


def _stamp(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime(_STAMP)


def _signal(conn, ticker, earnings, ex_div, updated):
    conn.execute(
        "INSERT OR REPLACE INTO stock_signals (ticker, company_name, last_updated, next_earnings_date, ex_dividend_date) VALUES (?, ?, ?, ?, ?)",
        (ticker, f"{ticker} Corp", updated, earnings, ex_div),
    )


def _event(conn, event_id, when, name, currency="USD", forecast=None, previous=None, actual=None,
           forecast_text=None, previous_text=None, impact="High"):
    conn.execute(
        "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, forecast_val, previous_val, actual_val, forecast_text, previous_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, when, currency, impact, name, forecast, previous, actual, forecast_text, previous_text),
    )


@pytest.fixture(autouse=True)
def _weekday(monkeypatch):
    monkeypatch.setattr("mcp_server.tools.get_calendar.now_local", lambda: datetime(2026, 11, 25, 12, 0))


@pytest.fixture
def calendar():
    with emptied_tables("macro_calendar", "scheduler_run_log"):
        conn = get_connection()
        try:
            _signal(conn, HELD, _day(3), _day(5), _stamp(hours=2))
            _signal(conn, WATCHED, _day(1), _day(-2), _stamp(hours=2))
            _signal(conn, FAR, _day(20), _day(40), _stamp(hours=2))
            _signal(conn, UNKNOWN, "Unknown", None, _stamp(hours=2))
            _signal(conn, PAST, _day(-3), _day(-10), _stamp(hours=2))
            _event(conn, "zz-cpi", _at(2), "CPI y/y", forecast=3.1, previous=3.0)
            _event(conn, "zz-boe", _at(4, 12), "BoE Official Bank Rate", currency="GBP", forecast=4.5, previous=4.5)
            _event(conn, "zz-mpc", _at(5, 12), "MPC Vote", currency="GBP", forecast_text="7-0-2", previous_text="3-0-6")
            _event(conn, "zz-past", _at(-12), "Old release", actual=1.0)
            _event(conn, "zz-late", _at(25), "Beyond the window")
            conn.execute("INSERT OR REPLACE INTO scheduler_run_log (job_id, last_run) VALUES ('macro_calendar_job', ?)", (_stamp(hours=3),))
            conn.commit()
        finally:
            conn.close()
        account = create_account("CalBookAcc", "GBP", initial_cash=0.0)
        add_transaction(account, "Buy", "2026-01-05", ticker=HELD, currency="GBP", quantity=10, unit_price=100, exchange_rate=1.0)
        book = get_watchlist_account()
        for ticker in (HELD, WATCHED, FAR, UNKNOWN, PAST):
            add_watchlist_item(book["id"], ticker, currency="USD", quote_type="EQUITY")
        try:
            yield
        finally:
            conn = get_connection()
            try:
                for table in ACCOUNT_TABLES:
                    conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account,))
                conn.execute("DELETE FROM accounts WHERE id = ?", (account,))
                conn.execute("DELETE FROM watchlist_items WHERE account_id = ?", (book["id"],))
                conn.executemany("DELETE FROM stock_signals WHERE ticker = ?", [(t,) for t in _TICKERS])
                conn.commit()
            finally:
                conn.close()


def _calendar(client, **arguments):
    return tool_data(call(client, "get_calendar", arguments))


class TestTickerDates:
    def test_only_an_earnings_date_yahoo_estimates_is_marked(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET next_earnings_is_estimate = 1 WHERE ticker = ?", (HELD,))
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)["data"]
        assert {row["ticker"]: row.get("estimated") for row in data["earnings"]["rows"]} == {HELD: True, WATCHED: None}
        assert all("estimated" not in row for row in data["ex_dividends"]["rows"])

    def test_envelope_and_window(self, mcp_client, calendar):
        data = _calendar(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "units", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert (data["data"]["days"], data["data"]["from"], data["data"]["to"]) == (7, _day(0), _day(7))

    def test_earnings_inside_the_window_soonest_first_with_the_list(self, mcp_client, calendar):
        rows = _calendar(mcp_client)["data"]["earnings"]["rows"]
        assert [(r["ticker"], r["list"], r["date"], r["days_until"]) for r in rows] == [
            (WATCHED, "watchlist", _day(1), 1), (HELD, "portfolio", _day(3), 3),
        ]
        assert rows[0]["company_name"] == f"{WATCHED} Corp"

    def test_unknown_past_and_far_dates_are_left_out(self, mcp_client, calendar):
        tickers = {r["ticker"] for r in _calendar(mcp_client)["data"]["earnings"]["rows"]}
        assert not tickers & {FAR, UNKNOWN, PAST}

    def test_only_upcoming_ex_dividend_dates_are_listed(self, mcp_client, calendar):
        rows = _calendar(mcp_client)["data"]["ex_dividends"]["rows"]
        assert [(r["ticker"], r["date"], r["days_until"]) for r in rows] == [(HELD, _day(5), 5)]

    def test_a_longer_window_reaches_the_far_dates(self, mcp_client, calendar):
        data = _calendar(mcp_client, days=30)["data"]
        assert {r["ticker"] for r in data["earnings"]["rows"]} == {WATCHED, HELD, FAR}
        assert {r["ticker"] for r in data["ex_dividends"]["rows"]} == {HELD}
        assert _calendar(mcp_client, days=MCP_CALENDAR_MAX_DAYS)["data"]["to"] == _day(MCP_CALENDAR_MAX_DAYS)

    def test_the_last_day_and_today_are_included(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _signal(conn, PAST, _day(0), _day(7), _stamp(hours=1))
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)["data"]
        assert PAST in {r["ticker"] for r in data["earnings"]["rows"]}
        assert PAST in {r["ticker"] for r in data["ex_dividends"]["rows"]}

    def test_a_non_iso_stored_value_is_skipped_not_guessed(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _signal(conn, PAST, "1900000000", "garbage", _stamp(hours=1))
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client, days=30)["data"]
        assert PAST not in {r["ticker"] for r in data["earnings"]["rows"] + data["ex_dividends"]["rows"]}

    def test_part_as_of_is_the_oldest_stock_row_and_fresh_rows_are_not_stale(self, mcp_client, calendar):
        part = _calendar(mcp_client)["data"]["earnings"]
        assert "stale" not in part and "freshness" not in part
        assert part["as_of"] is not None

    def test_stale_stock_rows_are_flagged(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (_stamp(days=9), HELD))
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)
        assert data["data"]["earnings"]["stale"] is True and data["data"]["ex_dividends"]["stale"] is True

    def test_envelope_as_of_is_the_newest_part_and_an_old_stock_row_still_makes_it_behind(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("UPDATE stock_signals SET last_updated = ? WHERE ticker = ?", (_stamp(days=9), HELD))
            conn.commit()
        finally:
            conn.close()
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            body = _calendar(mcp_client)
        parts = [body["data"][name]["as_of"] for name in ("earnings", "ex_dividends", "macro_events") if body["data"][name]["as_of"]]
        assert len(parts) > 1 and min(parts) < max(parts)
        assert body["as_of"] >= max(parts) > min(parts)
        assert body["stale"] is True and body["freshness"]["status"] == "behind"

    def test_a_held_and_watched_ticker_is_listed_once_as_portfolio(self, mcp_client, calendar):
        rows = _calendar(mcp_client)["data"]["earnings"]["rows"]
        assert [r["ticker"] for r in rows].count(HELD) == 1
        assert next(r for r in rows if r["ticker"] == HELD)["list"] == "portfolio"


def _delete_event(event_id):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM macro_calendar WHERE event_id = ?", (event_id,))
        conn.commit()
    finally:
        conn.close()


class TestMarketClosures:
    @staticmethod
    def _closures(monkeypatch, per_market):
        monkeypatch.setattr("mcp_server.tools.get_calendar.exchange_closures", lambda market, start, end: per_market[market])

    def test_closed_days_and_early_closes_are_listed_by_date(self, mcp_client, calendar, monkeypatch):
        self._closures(monkeypatch, {
            "LSE": [(date(2026, 12, 24), datetime(2026, 12, 24, 12, 30, tzinfo=timezone.utc)), (date(2026, 12, 28), None)],
            "NYSE": [(date(2026, 12, 24), datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)), (date(2026, 12, 25), None)],
        })
        answer = _calendar(mcp_client)
        assert answer["data"]["market_closures"] == [
            {"date": "2026-12-24", "market": "LSE", "closes_at": "2026-12-24T12:30:00Z"},
            {"date": "2026-12-24", "market": "NYSE", "closes_at": "2026-12-24T18:00:00Z"},
            {"date": "2026-12-25", "market": "NYSE"},
            {"date": "2026-12-28", "market": "LSE"},
        ]
        assert "market_closures" in answer["units"]

    def test_the_part_is_left_out_when_no_market_closes(self, mcp_client, calendar, monkeypatch):
        self._closures(monkeypatch, {"LSE": [], "NYSE": []})
        answer = _calendar(mcp_client)
        assert "market_closures" not in answer["data"] and not any("holiday calendar" in line for line in answer["missing"])

    def test_an_unknown_holiday_calendar_is_named_in_missing(self, mcp_client, calendar, monkeypatch):
        self._closures(monkeypatch, {"LSE": None, "NYSE": [(date(2026, 12, 25), None)]})
        answer = _calendar(mcp_client)
        assert answer["data"]["market_closures"] == [{"date": "2026-12-25", "market": "NYSE"}]
        assert [line for line in answer["missing"] if "holiday calendar" in line] == ["The LSE holiday calendar is not available, so its closures and early closes are not listed"]

    def test_the_window_runs_from_today_to_the_last_day(self, mcp_client, calendar, monkeypatch):
        asked = []
        monkeypatch.setattr("mcp_server.tools.get_calendar.exchange_closures", lambda market, start, end: asked.append((market, start, end)) or [])
        data = _calendar(mcp_client, days=9)["data"]
        assert asked == [(market, date.fromisoformat(data["from"]), date.fromisoformat(data["to"])) for market in ("LSE", "NYSE")]


class TestMacroEvents:
    @pytest.fixture(autouse=True)
    def _fill_jobs_on_schedule(self, monkeypatch):
        _due(monkeypatch, _at(-3), macro_actuals_job=None)

    @staticmethod
    def _past(name, currency, results, moves):
        conn = get_connection()
        try:
            for n in range(max(results, moves)):
                _event(conn, f"zz-past-{currency}-{n}", _at(-100 - n), name, currency=currency,
                       forecast=3.0 if n < results else None, actual=(3.1 if n < 7 else 3.0 if n < 9 else 2.9) if n < results else None)
                if n < moves:
                    conn.execute("UPDATE macro_calendar SET post_event_spy_gap = ? WHERE event_id = ?", (0.1234567 * (n + 1), f"zz-past-{currency}-{n}"))
            conn.execute("UPDATE macro_calendar SET is_event_passed = 1 WHERE event_id LIKE 'zz-past-%'")
            conn.commit()
        finally:
            conn.close()

    def test_past_results_and_spy_moves_are_given_with_enough_releases(self, mcp_client, calendar):
        self._past("CPI y/y", "USD", results=12, moves=5)
        data = _calendar(mcp_client)["data"]["macro_events"]
        cpi = data["rows"][0]
        assert cpi["past_results"] == {"releases": 12, "above": 7, "in_line": 2, "below": 3}
        assert cpi["past_spy_move"] == {"releases": 5, "median": 0.37, "min": 0.12, "max": 0.62}

    def test_past_results_and_spy_moves_are_left_out_with_too_few_releases(self, mcp_client, calendar):
        self._past("BoE Official Bank Rate", "GBP", results=11, moves=4)
        boe = _calendar(mcp_client)["data"]["macro_events"]["rows"][1]
        assert boe["name"] == "BoE Official Bank Rate"
        assert "past_results" not in boe and "past_spy_move" not in boe

    def test_events_in_the_window(self, mcp_client, calendar):
        rows = _calendar(mcp_client)["data"]["macro_events"]["rows"]
        assert [r["name"] for r in rows] == ["CPI y/y", "BoE Official Bank Rate", "MPC Vote"]
        cpi = rows[0]
        assert (cpi["currency"], cpi["impact"], cpi["forecast"], cpi["previous"]) == ("USD", "High", 3.1, 3.0)
        assert "actual" not in cpi and not any(key.startswith("ai_") for key in cpi)
        assert cpi["at"].endswith("Z")

    def test_medium_events_are_returned_with_their_impact(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-ism", _at(-1, 1), "ISM Manufacturing PMI", forecast=49.5, previous=48.7, impact="Medium")
            conn.commit()
        finally:
            conn.close()
        try:
            data = _calendar(mcp_client)
            rows = {r["name"]: r for r in data["data"]["macro_events"]["rows"]}
        finally:
            _delete_event("zz-ism")
        ism = rows["ISM Manufacturing PMI"]
        assert (ism["impact"], ism["forecast"], ism["previous"]) == ("Medium", 49.5, 48.7)
        assert rows["CPI y/y"]["impact"] == "High"
        assert not any("ISM" in m for m in data["missing"])
        assert "Medium" in data["units"]["macro_events"]

    def test_a_vote_split_is_text_with_the_number_null(self, mcp_client, calendar):
        rows = _calendar(mcp_client)["data"]["macro_events"]["rows"]
        mpc = next(r for r in rows if r["name"] == "MPC Vote")
        assert (mpc["forecast"], mpc["previous"], mpc["forecast_text"], mpc["previous_text"]) == (None, None, "7-0-2", "3-0-6")
        assert "actual_text" not in mpc and "forecast_text" not in rows[0]

    def test_past_and_later_events_are_left_out(self, mcp_client, calendar):
        names = {r["name"] for r in _calendar(mcp_client)["data"]["macro_events"]["rows"]}
        assert not names & {"Old release", "Beyond the window"}

    def test_a_window_beyond_the_feed_week_is_reported_missing_with_the_week_end(self, mcp_client, calendar):
        assert not any("feed covers" in m for m in _calendar(mcp_client, days=20)["missing"])
        _delete_event("zz-late")
        data = _calendar(mcp_client, days=30)
        covered_to = data["data"]["macro_events"]["covered_to"]
        assert any(f"week ending Saturday {covered_to}" in m for m in data["expected"])
        assert not any("feed covers" in m for m in data["missing"])

    def test_a_feed_week_that_has_ended_says_the_new_week_is_stored_on_the_next_run(self, mcp_client, calendar):
        for event_id in ("zz-cpi", "zz-boe", "zz-mpc", "zz-late", "zz-past"):
            _delete_event(event_id)
        conn = get_connection()
        try:
            _event(conn, "zz-old-week", _at(-10), "Last week release")
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)
        line = next(m for m in data["missing"] if "feed covers" in m)
        assert "has not switched to the new week" in line and "Sunday evening run" in line

    def test_a_window_inside_the_current_feed_week_gets_no_new_week_note(self, mcp_client, calendar):
        _delete_event("zz-late")
        data = _calendar(mcp_client, days=30)
        line = next(m for m in data["expected"] if "feed covers" in m)
        assert "has not switched" not in line

    def test_covered_to_is_the_saturday_ending_the_feed_week_of_the_newest_event(self, mcp_client, calendar):
        _delete_event("zz-late")
        newest = datetime.strptime(_at(5, 12), _STAMP)
        covered_to = datetime.strptime(_calendar(mcp_client)["data"]["macro_events"]["covered_to"], "%Y-%m-%d")
        assert covered_to.weekday() == 5 and 0 <= (covered_to - newest.replace(hour=0)).days <= 6

    def test_a_quiet_day_inside_the_feed_week_is_not_reported_missing(self, mcp_client, calendar):
        _delete_event("zz-late")
        data = _calendar(mcp_client, days=5)
        assert not any("feed covers" in m for m in data["missing"])

    @pytest.mark.parametrize("newest, saturday", [
        ("2026-11-15 10:00:00", "2026-11-21"), ("2026-11-18 10:00:00", "2026-11-21"), ("2026-11-21 23:00:00", "2026-11-21"), ("2026-11-22 00:00:00", "2026-11-28"),
    ])
    def test_the_feed_week_runs_sunday_to_saturday(self, newest, saturday):
        from mcp_server.tools.get_calendar import _feed_week_end
        assert _feed_week_end(newest) == saturday

    def test_released_events_of_the_last_days_are_listed_with_their_actual(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-done", _at(-1), "CPI m/m", forecast=0.3, previous=0.2, actual=0.4)
            _event(conn, "zz-edge", f"{_macro_start(datetime.now(timezone.utc).date())} 01:00:00", "Unemployment Rate", forecast=4.2, previous=4.2, actual=4.3)
            conn.commit()
        finally:
            conn.close()
        rows = _calendar(mcp_client)["data"]["macro_events"]["rows"]
        assert [r["name"] for r in rows][:3] == ["Unemployment Rate", "CPI m/m", "CPI y/y"]
        assert (rows[1]["forecast"], rows[1]["actual"]) == (0.3, 0.4)

    @pytest.mark.parametrize("today, start", [
        ("2026-12-16", "2026-12-14"),  # Wednesday: two days back
        ("2026-12-14", "2026-12-11"),  # Monday: Friday
        ("2026-12-13", "2026-12-11"),  # Sunday
        ("2026-12-28", "2026-12-24"),  # Monday after Christmas: both markets last traded on Thursday
        ("2026-12-29", "2026-12-24"),  # London was shut on Monday
        ("2027-01-04", "2026-12-31"),  # Monday after New Year
    ])
    def test_the_macro_window_reaches_back_to_the_previous_session(self, today, start):
        assert _macro_start(date.fromisoformat(today)) == date.fromisoformat(start)

    def test_a_released_event_whose_actual_is_still_due_is_named_in_missing(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            _event(conn, "zz-speech", _at(-1, 15), "Fed Chairman Warsh Speaks")
            _event(conn, "zz-done", _at(-1, 16), "CPI m/m", actual=0.4)
            _event(conn, "zz-ahead", _at(1, 3), "Core CPI m/m")
            conn.commit()
        finally:
            conn.close()
        _filled(_stamp(hours=1))
        data = _calendar(mcp_client)
        line = next(m for m in data["missing"] if m.startswith("The actual is not stored yet"))
        assert f"Unemployment Rate ({_day(-1)})" in line
        assert "Warsh" not in line and "CPI m/m" not in line and "Core CPI" not in line
        assert data["incomplete"] is True

    def test_a_released_event_with_no_successful_fill_run_is_missing_not_expected(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = 'macro_calendar_job'")
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") for m in data["missing"])
        assert not any(m.startswith("The actual is not stored yet") for m in data["expected"])
        assert data["incomplete"] is True

    def test_an_event_released_after_the_last_fill_run_is_expected_not_missing(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-2))
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") and f"Unemployment Rate ({_day(-1)})" in m for m in data["expected"])
        assert not any(m.startswith("The actual is not stored yet") for m in data["missing"])
        assert data["incomplete"] is False

    def test_an_event_released_after_the_last_fill_run_is_missing_when_a_fill_job_is_behind(self, mcp_client, calendar, monkeypatch):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-2))
        _due(monkeypatch, _at(-3), macro_calendar_job=_at(-1, hours=5))
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") and f"Unemployment Rate ({_day(-1)})" in m for m in data["missing"])
        assert not any(m.startswith("The actual is not stored yet") for m in data["expected"])
        assert data["incomplete"] is True

    def test_a_fill_job_that_never_succeeded_makes_the_awaiting_actual_missing(self, mcp_client, calendar, monkeypatch):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-2))
        _due(monkeypatch, _at(-3))
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") for m in data["missing"])
        assert not any(m.startswith("The actual is not stored yet") for m in data["expected"])

    def test_a_macro_actuals_fill_run_after_the_release_makes_the_awaiting_actual_a_fault(self, mcp_client, calendar, monkeypatch):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-2))
        _filled(_at(-1, hours=16), job_id="macro_actuals_job")
        _due(monkeypatch, _at(-3))
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") and f"Unemployment Rate ({_day(-1)})" in m for m in data["missing"])
        assert not any(m.startswith("The actual is not stored yet") for m in data["expected"])

    @pytest.mark.parametrize("due, listed, other", [(_at(1), "expected", "missing"), (_at(-1, 15), "missing", "expected")])
    def test_an_actual_its_source_publishes_later_is_a_fault_only_after_a_run_past_that_time(self, mcp_client, calendar, monkeypatch, due, listed, other):
        conn = get_connection()
        try:
            _event(conn, "zz-bank", _at(-1), "Official Bank Rate", currency="GBP", forecast=4.0, previous=4.0)
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-1, 16))
        monkeypatch.setattr("mcp_server.tools.get_calendar.actual_due_at", lambda *_: datetime.strptime(due, _STAMP).replace(tzinfo=timezone.utc))
        data = _calendar(mcp_client)
        assert any(m.startswith("The actual is not stored yet") and "Official Bank Rate" in m for m in data[listed])
        assert not any(m.startswith("The actual is not stored yet") for m in data[other])

    def test_released_events_are_split_by_the_last_fill_run(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-old", _at(-2), "Unemployment Rate")
            _event(conn, "zz-new", _at(-1), "Core CPI m/m")
            conn.commit()
        finally:
            conn.close()
        _filled(_at(-2, 20))
        data = _calendar(mcp_client)
        fault = next(m for m in data["missing"] if m.startswith("The actual is not stored yet"))
        expected = next(m for m in data["expected"] if m.startswith("The actual is not stored yet"))
        assert "Unemployment Rate" in fault and "Core CPI" not in fault
        assert "Core CPI m/m" in expected and "Unemployment Rate" not in expected

    @pytest.mark.parametrize("actuals", [{}, {"ACTUALS_AM_TIME": "", "ACTUALS_PM_TIME": None}, {"CALENDAR_TIME": ""}])
    def test_the_missing_actual_line_says_when_the_daily_run_fills_it(self, mcp_client, calendar, actuals):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_stamp(hours=1))
        config = {"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True, "CALENDAR_TIME": "05:30", **actuals}}}
        with patch("mcp_server.tools.get_calendar.load_config", return_value=config), patch("mcp_server.tools.get_calendar.get_user_tz", return_value=ZoneInfo("Europe/London")):
            line = next(m for m in _calendar(mcp_client)["missing"] if m.startswith("The actual is not stored yet"))
        assert f"actuals are filled by the daily {job_label('macro_calendar_job')} run at {'04:00' if 'CALENDAR_TIME' in actuals else '05:30'} Europe/London" in line
        assert f"and by the {job_label('macro_actuals_job')} runs on weekdays at 09:15 and 11:00 America/New_York" in line

    def test_the_missing_actual_line_names_only_the_daily_run_when_the_actuals_fill_is_off(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        config = {"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True, "CALENDAR_TIME": "05:30", "ACTUALS_ENABLED": False}}}
        with patch("mcp_server.tools.get_calendar.load_config", return_value=config), patch("mcp_server.tools.get_calendar.get_user_tz", return_value=ZoneInfo("Europe/London")):
            line = next(m for m in _calendar(mcp_client)["missing"] if m.startswith("The actual is not stored yet"))
        assert job_label("macro_actuals_job") not in line

    def test_the_missing_actual_line_says_when_the_job_is_not_scheduled(self, mcp_client, calendar):
        conn = get_connection()
        try:
            _event(conn, "zz-due", _at(-1), "Unemployment Rate")
            conn.commit()
        finally:
            conn.close()
        _filled(_stamp(hours=1))
        with patch("mcp_server.tools.get_calendar.load_config", return_value={"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": False}}}):
            line = next(m for m in _calendar(mcp_client)["missing"] if m.startswith("The actual is not stored yet"))
        assert "which is not scheduled" in line

    def test_no_recorded_run_and_no_events_are_explicit(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_log WHERE job_id = 'macro_calendar_job'")
            conn.execute("DELETE FROM macro_calendar")
            conn.commit()
        finally:
            conn.close()
        data = _calendar(mcp_client)
        macro = data["data"]["macro_events"]
        assert {k: v for k, v in macro.items() if k != "freshness"} == {"as_of": None, "stale": True, "covered_to": None, "rows": [], "truncated": False}
        assert macro["freshness"]["status"] == "behind"
        assert any("no recorded run" in m for m in data["missing"]) and any("holds no events" in m for m in data["missing"])

    def test_an_old_macro_run_is_flagged_stale(self, mcp_client, calendar):
        conn = get_connection()
        try:
            conn.execute("UPDATE scheduler_run_log SET last_run = ? WHERE job_id = 'macro_calendar_job'", (_stamp(days=4),))
            conn.commit()
        finally:
            conn.close()
        assert _calendar(mcp_client)["data"]["macro_events"]["stale"] is True


class TestArgumentsAndCaps:
    @pytest.mark.parametrize("days", [0, -1, MCP_CALENDAR_MAX_DAYS + 1, 365])
    def test_a_bad_window_is_refused(self, mcp_client, calendar, days):
        assert call(mcp_client, "get_calendar", {"days": days}).json()["result"]["isError"] is True

    def test_the_schema_states_the_window(self, mcp_client):
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        days = tools["get_calendar"]["inputSchema"]["properties"]["days"]
        assert (days["minimum"], days["maximum"], days["default"]) == (1, MCP_CALENDAR_MAX_DAYS, 7)

    def test_rows_per_list_are_capped_and_say_truncated(self, mcp_client, calendar):
        conn = get_connection()
        try:
            for index in range(MCP_CALENDAR_MAX_ROWS + 5):
                _event(conn, f"zz-many-{index}", _at(1, hours=index % 20), f"Many {index}")
            conn.commit()
        finally:
            conn.close()
        macro = _calendar(mcp_client)["data"]["macro_events"]
        assert len(macro["rows"]) == MCP_CALENDAR_MAX_ROWS and macro["truncated"] is True


class TestSeasonalWindows:
    def test_a_row_carries_the_dates_the_sessions_and_the_figures_with_null_keys_left_out(self, mcp_client, calendar):
        card = seasonal_card(stats=seasonal_stat())
        with seasonal_data([card]):
            part = _calendar(mcp_client)["data"]["seasonal_windows"]
        assert part["rows"] == [{
            "name": "Santa Claus Rally", "kind": "bullish", "index": "^GSPC", "status": "upcoming", "start": "2026-12-24", "end": "2027-01-05",
            "sessions": 7, "sessions_until": 4, "hit_rate": 0.723, "recent_hit_rate": 0.6, "median_return": 0.0123, "years": 30, "badge": "Significant",
        }]
        assert part["truncated"] is False and part["as_of"] == "2026-12-14T03:10:00Z"

    def test_an_open_window_has_its_day_and_return_so_far_and_no_sessions_until(self, mcp_client, calendar):
        card = seasonal_card(active=True, stats=seasonal_stat(), so_far=0.0123456, pooled=True, info_only=True)
        with seasonal_data([card]):
            row = _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]
        assert row["status"] == "active" and row["day"] == 3 and row["sessions"] == 7 and row["so_far"] == 0.0123
        assert row["pooled"] is True and row["context_only"] is True and "sessions_until" not in row

    def test_a_window_with_too_few_years_leaves_out_the_hit_rates(self, mcp_client, calendar):
        with seasonal_data([seasonal_card(stats=seasonal_stat(badge="Too few years", years=4))]):
            row = _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]
        assert row["years"] == 4 and row["badge"] == "Too few years"
        assert not {"hit_rate", "recent_hit_rate", "median_return"} & set(row)

    def test_a_window_without_statistics_has_no_figures(self, mcp_client, calendar):
        with seasonal_data([seasonal_card(stats=None)]):
            row = _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]
        assert not {"hit_rate", "years", "badge"} & set(row)

    def test_a_us_window_also_measured_on_the_ftse_gets_a_uk_block(self, mcp_client, calendar):
        stats = {("santa_claus_rally", "^FTSE"): seasonal_stat(hit_rate=0.55, recent_hit_rate=0.5, median_return=0.004, years=25, badge="Not significant")}
        with seasonal_data([seasonal_card(stats=seasonal_stat())], stats):
            row = _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]
        assert row["uk"] == {"index": "^FTSE", "hit_rate": 0.55, "recent_hit_rate": 0.5, "median_return": 0.004, "years": 25, "badge": "Not significant"}

    def test_no_uk_block_without_a_ftse_statistic_or_for_a_london_primary_window(self, mcp_client, calendar):
        with seasonal_data([seasonal_card(stats=seasonal_stat())]):
            assert "uk" not in _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]
        london = seasonal_card("sell_in_may_st_leger", "Sell in May to St Leger", "bearish", "^FTSE", stats=seasonal_stat())
        with seasonal_data([london], {("sell_in_may_st_leger", "^FTMC"): seasonal_stat()}):
            assert "uk" not in _calendar(mcp_client)["data"]["seasonal_windows"]["rows"][0]

    def test_rows_are_capped_and_say_truncated(self, mcp_client, calendar):
        cards = [seasonal_card(name=f"Window {i}", stats=seasonal_stat()) for i in range(MCP_CALENDAR_MAX_ROWS + 3)]
        with seasonal_data(cards):
            part = _calendar(mcp_client)["data"]["seasonal_windows"]
        assert len(part["rows"]) == MCP_CALENDAR_MAX_ROWS and part["truncated"] is True

    def test_the_days_argument_sets_the_calendar_day_horizon(self, mcp_client, calendar):
        with patch("mcp_server.seasonal.radar", return_value={"cards": [], "computed_at": SEASONAL_COMPUTED_AT}) as radar, patch("mcp_server.seasonal.stored_stats", return_value={}):
            _calendar(mcp_client, days=12)
        radar.assert_called_once_with(until_days=12)

    def test_no_statistics_and_no_pending_feature_is_listed_as_missing(self, mcp_client, calendar):
        with seasonal_data([], computed_at=None), patch("mcp_server.seasonal.freshness.pending", return_value=None):
            body = _calendar(mcp_client)
        assert "Seasonal window statistics have not been computed yet" in body["missing"] and body["incomplete"] is True
        assert body["data"]["seasonal_windows"]["rows"] == [] and body["data"]["seasonal_windows"]["as_of"] is None

    def test_a_pending_feature_is_not_a_missing_line(self, mcp_client, calendar):
        pending = {"feature": "Seasonal Windows", "reason": "new", "next_update": None}
        with seasonal_data([], computed_at=None), patch("mcp_server.seasonal.freshness.pending", return_value=pending):
            body = _calendar(mcp_client)
        assert "Seasonal window statistics have not been computed yet" not in body["missing"]

    def test_the_part_does_not_move_the_envelope_as_of(self, mcp_client, calendar):
        with seasonal_data([], computed_at=None):
            without = _calendar(mcp_client)["as_of"]
        with seasonal_data([seasonal_card(stats=seasonal_stat())], computed_at="2030-01-01 00:00:00"):
            assert _calendar(mcp_client)["as_of"] == without

    def test_the_units_explain_the_part(self, mcp_client, calendar):
        with seasonal_data([seasonal_card(stats=seasonal_stat())]):
            units = _calendar(mcp_client)["units"]
        assert {"seasonal_windows", "seasonal_windows.kind", "seasonal_windows.median_return", "seasonal_windows.day",
                "seasonal_windows.so_far", "seasonal_windows.badge"} <= set(units)
        assert "not forecasts" in units["seasonal_windows"]


class TestEmptyAndReadOnly:
    def test_an_empty_book_returns_empty_lists(self, mcp_client):
        with emptied_tables("macro_calendar", "scheduler_run_log"):
            data = _calendar(mcp_client)
        assert data["data"]["earnings"]["rows"] == [] and data["data"]["ex_dividends"]["rows"] == []

    def test_the_tool_writes_nothing(self, mcp_client, calendar):
        before = table_counts()
        _calendar(mcp_client, days=30)
        assert table_counts() == before


class TestWeekendFeedWeek:
    """The feed-week line is the weekend's explanation on a Saturday or Sunday, so it is a note and the answer stays complete; on a weekday it is a missing line."""

    def _feed_ended_week(self, mcp_client):
        _delete_event("zz-late")
        return _calendar(mcp_client, days=30)

    @pytest.mark.parametrize("weekend", [datetime(2026, 11, 28, 12, 0), datetime(2026, 11, 29, 12, 0)])
    def test_on_a_weekend_the_line_is_a_note_not_missing(self, mcp_client, calendar, monkeypatch, weekend):
        monkeypatch.setattr("mcp_server.tools.get_calendar.now_local", lambda: weekend)
        data = self._feed_ended_week(mcp_client)
        macro = data["data"]["macro_events"]
        assert "feed covers the week ending Saturday" in macro["note"]
        assert not any("feed covers" in m for m in data["missing"])
        assert data["incomplete"] is False and data["missing"] == []

    def _stale_feed(self, mcp_client):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM macro_calendar")
            _event(conn, "zz-old-feed", _at(-12), "Fed Chairman Warsh Speaks")
            conn.commit()
        finally:
            conn.close()
        return _calendar(mcp_client, days=30)

    def test_on_a_wednesday_a_feed_that_has_not_switched_stays_in_missing_without_a_note(self, mcp_client, calendar):
        data = self._stale_feed(mcp_client)
        line = next(m for m in data["missing"] if "feed covers the week ending Saturday" in m)
        assert "the feed has not switched to the new week" in line and data["incomplete"] is True
        assert "note" not in data["data"]["macro_events"] and not any("feed covers" in m for m in data["expected"])

    def test_on_a_wednesday_a_current_feed_week_is_expected_not_missing(self, mcp_client, calendar):
        data = self._feed_ended_week(mcp_client)
        assert any("feed covers the week ending Saturday" in m and "has not switched" not in m for m in data["expected"])
        assert not any("feed covers" in m for m in data["missing"])
        assert data["incomplete"] is False and "note" not in data["data"]["macro_events"]

    def test_a_weekend_inside_the_feed_week_has_no_note(self, mcp_client, calendar, monkeypatch):
        monkeypatch.setattr("mcp_server.tools.get_calendar.now_local", lambda: datetime(2026, 11, 28, 12, 0))
        assert "note" not in _calendar(mcp_client, days=7)["data"]["macro_events"]
