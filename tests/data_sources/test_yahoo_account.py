import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data_sources import health, yahoo_account, yahoo_engine as engine_module
from data_sources.types import Dataset
from data_sources.yahoo_engine import YahooEngine, _bars_are_full, _quote_is_current, _yahoo_call
from data_sources.yahoo_transport import YF_STATE, note_answer, yfinance_state

pytestmark = pytest.mark.restore_tables("data_source_state", "data_source_call_log", "data_source_call_stats", "alert_state", "system_notifications")
BARS = Dataset.INTRADAY_BARS.value
DAILY = Dataset.DAILY_BARS.value
NEWS = Dataset.NEWS.value


@pytest.fixture(autouse=True)
def sign_in(monkeypatch):
    """A switched-on sign-in with cookies, no memory of earlier answers and no stored request count."""
    settings = {"enabled": True, "requests_per_day": 2000}
    monkeypatch.setattr(yahoo_account, "_settings", lambda: settings)
    monkeypatch.setenv("YAHOO_COOKIE_T", "t-value")
    monkeypatch.setenv("YAHOO_COOKIE_Y", "y-value")
    monkeypatch.setattr(yahoo_account.store, "rows_used", lambda source, day: 0)
    monkeypatch.setattr(yahoo_account, "_own_tickers", lambda: {"AAPL"})
    monkeypatch.setattr(yahoo_account, "_check_when_due", MagicMock())
    monkeypatch.setattr(health, "report", MagicMock())
    for name in ("_needs_sign_in", "_no_better_until", "_missed", "_requests", "_crumb_state"):
        getattr(yahoo_account, name).clear()
    for name, value in (("_lapsed", False), ("_failed_checks", 0), ("_checked_at", None), ("_session", None), ("_session_key", None)):
        monkeypatch.setattr(yahoo_account, name, value)
    return settings


@pytest.fixture
def yahoo(monkeypatch):
    """Records who was asked: signed_out and signed_in are the answers by ticker."""
    asked = []

    class Yahoo:
        calls = asked
        signed_out: dict = {}
        signed_in: dict = {}

        def fetch(self, who, ticker):
            asked.append((who, ticker))
            answer = getattr(self, who).get(ticker)
            if isinstance(answer, Exception):
                raise answer
            return answer

    fake = Yahoo()
    fake.signed_out, fake.signed_in = {}, {}
    fake.interrupted = False
    monkeypatch.setattr(engine_module, "last_call_interrupted", lambda: fake.interrupted)
    monkeypatch.setattr(engine_module, "_yahoo_call_signed_out", lambda context, fetch, **kwargs: fetch("signed_out"))
    monkeypatch.setattr(yahoo_account, "ask", lambda context, fetch, dataset: fetch("signed_in"))
    return fake


def _call(yahoo, ticker, dataset=NEWS):
    return _yahoo_call("x", lambda who: yahoo.fetch(who, ticker), dataset=dataset, ticker=ticker)


class TestOneTicker:
    def test_a_complete_signed_out_answer_never_uses_the_sign_in(self, yahoo):
        yahoo.signed_out["AAPL"] = [1]
        assert _call(yahoo, "AAPL") == [1]
        assert yahoo.calls == [("signed_out", "AAPL")]

    def test_a_future_is_asked_signed_out_once_then_goes_to_the_sign_in(self, yahoo):
        yahoo.signed_in = {"ES=F": [1], "GC=F": [2]}
        assert (_call(yahoo, "ES=F"), _call(yahoo, "GC=F")) == ([1], [2])
        assert yahoo.calls == [("signed_out", "ES=F"), ("signed_in", "ES=F"), ("signed_in", "GC=F")]

    def test_one_share_without_an_answer_is_its_own_gap_but_a_run_of_them_is_not(self, yahoo):
        yahoo.signed_in = {t: [1] for t in "ABCD"}
        assert [_call(yahoo, t) for t in "ABCD"] == [None, None, [1], [1]]
        assert yahoo.calls[-1] == ("signed_in", "D")
        assert "US shares" in health.report.call_args.args[2]

    def test_an_answered_share_ends_the_run(self, yahoo):
        yahoo.signed_out["B"] = [1]
        yahoo.signed_in = {t: [1] for t in "ACDE"}
        assert [_call(yahoo, t) for t in "ABCD"] == [None, [1], None, None]

    def test_the_signed_out_way_is_tried_again_and_kept_when_it_works(self, yahoo, monkeypatch):
        yahoo.signed_in["ES=F"] = [1]
        _call(yahoo, "ES=F")
        yahoo.signed_out["ES=F"] = [2]
        assert _call(yahoo, "ES=F") == [1]
        yahoo_account._needs_sign_in[(NEWS, "futures")] = time.monotonic() - 1
        assert _call(yahoo, "ES=F") == [2] and _call(yahoo, "ES=F") == [2]
        assert yahoo.calls[-1] == ("signed_out", "ES=F")

    def test_a_kind_in_use_all_day_still_gets_its_signed_out_try(self, yahoo):
        yahoo.signed_in["ES=F"] = [1]
        _call(yahoo, "ES=F")
        due = yahoo_account._needs_sign_in[(NEWS, "futures")]
        _call(yahoo, "ES=F")
        assert yahoo_account._needs_sign_in[(NEWS, "futures")] == due

    def test_a_kind_open_again_may_be_warned_about_a_second_time(self, monkeypatch):
        monkeypatch.setattr(health, "recovered", MagicMock())
        yahoo_account.learn(NEWS, {"A": True})
        yahoo_account.worth_asking(NEWS, {"A": True})
        assert health.recovered.call_args.args[1] == (health.report.call_args.args[1],)

    def test_an_answer_cut_short_by_a_swallowed_error_never_reaches_the_account(self, yahoo):
        """yfinance answers a rate-limited or broken request with nothing."""
        yahoo.interrupted = True
        yahoo.signed_in["ES=F"] = [1]
        assert _call(yahoo, "ES=F") is None and yahoo.calls == [("signed_out", "ES=F")]
        engine_module._yahoo_bulk_call("x", lambda who, tickers: [yahoo.fetch(who, t) for t in tickers], ["ES=F"], lambda t: False, dataset=BARS)
        assert "signed_in" not in {who for who, _ in yahoo.calls} and not yahoo_account._needs_sign_in

    def test_a_failed_signed_in_request_teaches_nothing(self, yahoo, monkeypatch):
        monkeypatch.setattr(yahoo_account, "ask", lambda context, fetch, dataset: yahoo_account.FAILED)
        assert _call(yahoo, "ES=F") is None and not yahoo_account._no_better_until
        yahoo_account.learn(NEWS, {"ES=F": True})
        yahoo.signed_out["ES=F"] = [2]
        assert _call(yahoo, "ES=F") == [2] and yahoo_account._needs_sign_in

    def test_one_thin_ticker_does_not_end_what_its_kind_needs(self):
        yahoo_account.learn(NEWS, {"A": True})
        yahoo_account.learn(NEWS, {"B": False})
        yahoo_account.learn(NEWS, {"C": False})
        assert yahoo_account.goes_first(NEWS, ["A"]) == ["A"]
        yahoo_account.learn(NEWS, {"D": False})
        assert yahoo_account.goes_first(NEWS, ["A"]) == []

    def test_an_expired_sign_in_stays_expired_after_a_restart(self, monkeypatch):
        monkeypatch.setattr(yahoo_account, "_lapsed", None)
        monkeypatch.setattr(yahoo_account.store, "get_state", lambda source: {"auth_failed_at": "2026-12-30 10:00:00"})
        assert yahoo_account.unavailable() == "sign-in expired"

    def test_when_neither_has_it_the_sign_in_rests(self, yahoo):
        assert _call(yahoo, "ES=F") is None and _call(yahoo, "ES=F") is None
        assert yahoo.calls == [("signed_out", "ES=F"), ("signed_in", "ES=F"), ("signed_out", "ES=F")]
        yahoo_account._check_when_due.assert_called_once()

    def test_a_signed_in_failure_falls_back_to_signed_out(self, yahoo):
        yahoo.signed_in["ES=F"] = [1]
        _call(yahoo, "ES=F")
        yahoo.signed_in.clear()
        yahoo.signed_out["ES=F"] = [3]
        assert _call(yahoo, "ES=F") == [3]

    def test_a_signed_out_error_is_raised_when_the_sign_in_has_nothing_either(self, yahoo):
        yahoo.signed_out["ES=F"] = ValueError("x")
        with pytest.raises(ValueError):
            _call(yahoo, "ES=F")
        yahoo_account._no_better_until.clear()
        yahoo.signed_in["ES=F"] = [1]
        assert _call(yahoo, "ES=F") == [1]

    def test_a_rate_limit_is_never_worked_around_with_the_account(self, yahoo):
        yahoo.signed_out["ES=F"] = engine_module._RateLimitedError("429")
        with pytest.raises(engine_module._RateLimitedError):
            _call(yahoo, "ES=F")
        assert yahoo.calls == [("signed_out", "ES=F")]

    @pytest.mark.parametrize("change, state", [
        ({"enabled": False}, "disabled"), ({"requests_per_day": 1}, "daily limit reached"), ("cookie", "no cookies"), ("lapsed", "sign-in expired")])
    def test_an_unusable_sign_in_is_not_asked(self, yahoo, sign_in, monkeypatch, change, state):
        if change == "cookie":
            monkeypatch.setenv("YAHOO_COOKIE_Y", "")
        elif change == "lapsed":
            monkeypatch.setattr(yahoo_account, "_lapsed", True)
        else:
            sign_in.update(change)
            monkeypatch.setattr(yahoo_account.store, "rows_used", lambda source, day: 1)
        yahoo.signed_in["ES=F"] = [1]
        assert yahoo_account.unavailable() == state
        assert _call(yahoo, "ES=F") is None and yahoo.calls == [("signed_out", "ES=F")]
        assert yahoo_account.never_signed_out("ES=F") and not yahoo_account.never_signed_out("AAPL")


class TestBudget:
    def test_other_tickers_stop_at_half_the_day_and_futures_and_own_ones_go_on(self, sign_in, monkeypatch):
        sign_in["requests_per_day"] = 10
        tickers = ["X1", "X2", "ES=F", "AAPL", "X3", "X4"]
        assert yahoo_account._within_budget(tickers[:5]) == tickers[:5]
        assert yahoo_account._within_budget(tickers) == ["ES=F", "AAPL", "X1", "X2", "X3"]
        monkeypatch.setattr(yahoo_account.store, "rows_used", lambda source, day: 6)
        assert yahoo_account._within_budget(tickers) == ["ES=F", "AAPL"]
        sign_in["requests_per_day"] = 0
        assert yahoo_account._within_budget(tickers) == tickers


def _frame(high=2.0, low=1.0, days=3):
    return pd.DataFrame({"Open": 1.5, "High": high, "Low": low, "Close": 1.5, "Volume": 1.0}, index=pd.bdate_range("2026-12-28", periods=days))


class TestBulk:
    @pytest.fixture
    def download(self, monkeypatch, yahoo):
        def fake(tickers, session=None, **kwargs):
            frames = {t: f for t in tickers if (f := yahoo.fetch(session, t)) is not None}
            return pd.concat(frames, axis=1) if frames else pd.DataFrame()
        monkeypatch.setattr(engine_module.yf, "download", fake)
        monkeypatch.setattr(YahooEngine, "_notify_intraday_gap", MagicMock())
        return yahoo

    def test_a_mixed_history_download_asks_the_sign_in_for_the_futures_alone(self, download):
        download.signed_out = {"AAPL": _frame(), "ES=F": _frame(high=0.0, low=0.0)}
        download.signed_in = {"ES=F": _frame(), "AAPL": _frame()}
        engine = YahooEngine()
        for _ in range(2):
            found = engine.get_price_history(["AAPL", "ES=F"], force_refresh=True)
            assert found["ES=F"]["High"].iloc[-1] == 2.0 and len(found["AAPL"]) == 3
        assert download.calls == [("signed_out", "AAPL"), ("signed_out", "ES=F"), ("signed_in", "ES=F"), ("signed_out", "AAPL"), ("signed_in", "ES=F")]

    def test_a_close_only_history_stays_when_the_sign_in_brings_nothing(self, download):
        download.signed_out = {"ES=F": _frame(high=0.0, low=0.0)}
        assert len(YahooEngine().get_price_history(["ES=F"], force_refresh=True)["ES=F"]) == 3

    def test_a_delisted_share_among_answered_ones_is_not_asked_for_again(self, download):
        download.signed_out = {"AAPL": _frame()}
        YahooEngine().get_price_history(["AAPL", "GONE1", "GONE2", "GONE3"], force_refresh=True)
        assert "signed_in" not in {who for who, _ in download.calls}

    def test_intraday_bars_of_a_future_come_from_the_sign_in_and_are_cached(self, download):
        download.signed_out, download.signed_in = {"AAPL": _frame()}, {"ES=F": _frame()}
        engine = YahooEngine()
        for _ in range(2):
            assert set(engine.get_intraday(["AAPL", "ES=F"])) == {"AAPL", "ES=F"}
        assert download.calls == [("signed_out", "AAPL"), ("signed_out", "ES=F"), ("signed_in", "ES=F")]

    def test_a_future_without_a_sign_in_raises_no_intraday_warning(self, download, sign_in):
        sign_in["enabled"] = False
        engine = YahooEngine()
        engine.get_intraday(["ES=F", "GONE"])
        assert set(engine._intraday_gap_since) == {"GONE"}


class TestCompleteness:
    def test_bars(self):
        assert _bars_are_full("ES=F", _frame()) and not _bars_are_full("ES=F", _frame(high=1.5, low=1.5)) and not _bars_are_full("ES=F", None)
        assert _bars_are_full("0P0000X.L", _frame(high=1.5, low=1.5))

    def test_a_future_quote_must_be_recent(self, monkeypatch):
        now = time.time()
        monkeypatch.setattr("markets.market_session_helpers.quote_session_floor", lambda ticker: (True, now - 9000))
        assert _quote_is_current("ES=F", {"regularMarketPrice": 1, "regularMarketTime": now - 660})
        assert not _quote_is_current("ES=F", {"regularMarketPrice": 1, "regularMarketTime": now - 3000})
        assert _quote_is_current("THIN.L", {"regularMarketPrice": 1, "regularMarketTime": now - 90000})
        monkeypatch.setattr("markets.market_session_helpers.quote_session_floor", lambda ticker: (False, now - 9000))
        assert _quote_is_current("ES=F", {"regularMarketPrice": 1, "regularMarketTime": now - 9500})


class _Response:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        assert self.status_code < 400


class TestSession:
    @pytest.fixture
    def network(self, monkeypatch):
        """The curl session's own request, below the counting wrapper."""
        sent = MagicMock(return_value=_Response(body={"chart": {"result": [{"timestamp": [1]}]}}))

        class Session:
            def __init__(self, **kwargs):
                self.cookies = MagicMock()

            def request(self, *args, **kwargs):
                return sent(*args, **kwargs)

            def get(self, url, **kwargs):
                return self.request("GET", url, **kwargs)

            def close(self):
                pass
        monkeypatch.setattr(yahoo_account, "cffi_requests", SimpleNamespace(Session=Session))
        monkeypatch.setattr(yahoo_account.GATE, "record_call", MagicMock())
        return sent

    def test_yfinance_gets_its_signed_out_state_back_even_after_a_failure(self, network):
        data = yfinance_state()
        before = {name: getattr(data, name) for name in YF_STATE}
        with pytest.raises(KeyError):
            with yahoo_account.signed_in("x", NEWS) as session:
                assert data._session is session and data._logged_in is True
                data._crumb = "signed-in crumb"
                raise KeyError
        assert {name: getattr(data, name) for name in YF_STATE} == before
        with yahoo_account.signed_in("x", NEWS):
            assert data._crumb == "signed-in crumb"
        assert data._crumb == before["_crumb"]

    def test_requests_are_counted_and_stop_at_the_limit(self, network, sign_in):
        sign_in["requests_per_day"] = 2
        assert yahoo_account.signed_in_chart_has_bars() and yahoo_account.signed_in_chart_has_bars()
        assert yahoo_account.GATE.record_call.call_args.kwargs["rows"] == 1
        with pytest.raises(yahoo_account.SignInUnavailable):
            yahoo_account.signed_in_chart_has_bars()
        assert network.call_count == 2 and yahoo_account.ask("x", lambda session: session.get("u"), NEWS) is yahoo_account.FAILED

    def test_a_chart_without_bars_is_a_failed_call(self, network):
        network.return_value = _Response(body={"chart": {"result": [{}]}})
        assert yahoo_account.signed_in_chart_has_bars() is False
        assert yahoo_account.GATE.record_call.call_args.args[1] == "failed"

    def test_a_429_pauses_the_sign_in_alone(self, network, monkeypatch):
        from data_sources.yahoo_transport import GATE as signed_out_gate
        trip = MagicMock()
        monkeypatch.setattr(yahoo_account.GATE, "trip", trip)
        network.return_value = _Response(429)
        yahoo_account.ask("x", lambda session: session.get("u"), NEWS)
        trip.assert_called_once()
        assert not signed_out_gate.cooling

    def test_the_account_cookies_never_meet_yfinances_cookie_file(self, network, monkeypatch):
        files = MagicMock()
        monkeypatch.setattr("yfinance.cache.get_cookie_cache", files)
        data = yfinance_state()
        with yahoo_account.signed_in("x", NEWS):
            data._set_cookie_strategy("csrf")
            assert data._save_cookie_curlCffi() is False and data._load_cookie_curlCffi() is False
        assert not files.called
        assert "_save_cookie_curlCffi" not in vars(data) and "_load_cookie_curlCffi" not in vars(data)

    def test_a_request_error_yfinance_swallows_is_a_failure(self, network):
        network.return_value = _Response(503)
        assert yahoo_account.ask("x", lambda session: session.get("u") and None, NEWS) is yahoo_account.FAILED

    @pytest.mark.parametrize("statuses, answer, stored", [
        ((403,), None, "failed"), ((401, 200), None, "empty"), ((401, 200), [1], "ok"), ((404,), None, "empty"), ((503,), None, "failed"),
    ], ids=["refused", "refused then answered empty", "refused then answered", "unknown symbol", "server error"])
    def test_what_a_signed_in_call_is_stored_as(self, network, statuses, answer, stored):
        network.side_effect = [_Response(status) for status in statuses]

        def fetch(session):
            for _ in statuses:
                session.get("https://q.example/quote/A?crumb=x")
            note_answer(answer is not None)
            return answer

        yahoo_account.ask("x", fetch, NEWS)
        assert yahoo_account.GATE.record_call.call_args.args[1] == stored

    def test_new_cookies_open_a_new_session(self, network, monkeypatch):
        first = yahoo_account._signed_session()[0]
        assert yahoo_account._signed_session()[0] is first
        monkeypatch.setenv("YAHOO_COOKIE_T", "other")
        assert yahoo_account._signed_session()[0] is not first

    def test_no_log_line_or_error_holds_a_cookie(self, network, caplog):
        network.side_effect = RuntimeError("t-value y-value")
        assert yahoo_account.ask("x", lambda session: session.get("u"), NEWS) is yahoo_account.FAILED
        assert "RuntimeError" in caplog.text and "-value" not in caplog.text


class TestLapse:
    @pytest.fixture
    def check(self, monkeypatch):
        works, opened = MagicMock(return_value=False), MagicMock(return_value=True)
        monkeypatch.setattr(yahoo_account, "signed_in_chart_has_bars", works)
        monkeypatch.setattr(yahoo_account, "_futures_open", opened)
        monkeypatch.setattr(yahoo_account.store, "set_auth_failed", MagicMock())

        def run():
            yahoo_account._checked_at = None
            _REAL_CHECK()
        run.works, run.opened = works, opened
        return run

    def test_two_empty_checks_end_the_sign_in_with_one_warning(self, check):
        check()
        assert yahoo_account.unavailable() is None
        check()
        assert yahoo_account.unavailable() == "sign-in expired"
        check()
        health.report.assert_called_once()
        assert health.report.call_args.args[1] == health.KEY_REFUSED

    def test_a_working_check_a_failed_request_and_a_closed_market_count_as_nothing(self, check):
        check()
        check.works.return_value = True
        check()
        check.works.side_effect = RuntimeError
        check()
        check.works.side_effect, check.works.return_value = None, False
        check.opened.return_value = False
        check()
        assert yahoo_account._lapsed is False and yahoo_account._failed_checks == 0

    def test_the_check_runs_at_most_every_half_hour(self, check):
        check()
        _REAL_CHECK()
        assert check.works.call_count == 1

    def test_new_cookies_start_afresh(self, check, monkeypatch):
        monkeypatch.setattr(health, "recovered", MagicMock())
        check(), check()
        yahoo_account.cookies_changed()
        assert yahoo_account.unavailable() is None


_REAL_CHECK = yahoo_account._check_when_due
