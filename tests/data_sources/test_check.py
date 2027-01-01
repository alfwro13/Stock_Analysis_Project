"""Data Source Check: field verdicts, the finviz and LSE Data row builders, the presence ledger (Rule 19) and the runner."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from constants import DAILY_DIVIDEND_COLUMN
from data_sources import check, finviz, lsedata, provenance
from data_sources.types import Dataset, Fetched
from db import data_source_checks as checks
from db import data_source_stores as stores
from db import data_sources as store
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("data_source_checks", "data_source_check_runs", "alert_state", "fundamentals_snapshots",
                                        "stock_signals", "data_source_symbols", "system_notifications", "scheduler_run_log", "data_provenance",
                                        "daily_bar_fills")

FIELDS = {c.field: c for c in check.FINVIZ_FIELDS}
AS_OF = "2026-12-09"


def _rows_by_field(rows):
    return {r[0]: r for r in rows}


def _closes(**by_day):
    return pd.Series(list(by_day.values()), index=pd.DatetimeIndex([d.replace("_", "-") for d in by_day], tz="UTC"))


class TestVerdict:
    def test_a_relative_difference_within_the_tolerance_agrees(self):
        assert check.verdict(FIELDS["price"], 100.4, 100.0)[0] == "agree"

    def test_a_relative_difference_beyond_the_tolerance_disagrees(self):
        result, diff = check.verdict(FIELDS["price"], 101.0, 100.0)
        assert result == "disagree" and diff == pytest.approx(0.01)

    def test_the_floor_agrees_near_zero(self):
        assert check.verdict(FIELDS["profit_margin"], 0.004, 0.0)[0] == "agree"
        assert check.verdict(FIELDS["profit_margin"], 0.02, 0.0)[0] == "disagree"

    def test_exact_fields_compare_equal_values_only(self):
        assert check.verdict(FIELDS["sector"], "Technology", "Technology")[0] == "agree"
        assert check.verdict(FIELDS["sector"], "Technology", "Energy")[0] == "disagree"

    @pytest.mark.parametrize("value, yahoo", [(None, 10.0), (10.0, None), ("", "x"), ("x", "")])
    def test_a_missing_value_is_not_compared(self, value, yahoo):
        field = FIELDS["sector"] if isinstance(yahoo, str) or isinstance(value, str) else FIELDS["price"]
        assert check.verdict(field, value, yahoo)[0] == "not_compared"

    @pytest.mark.parametrize("value, yahoo", [("12", 12.0), (True, 1.0), (12.0, "n/a"), (float("nan"), 1.0)])
    def test_text_bool_and_non_finite_numbers_are_not_compared(self, value, yahoo):
        assert check.verdict(FIELDS["price"], value, yahoo)[0] == "not_compared"


class TestFinvizRows:
    def snapshot(self, **payload):
        return {"as_of_date": AS_OF, "last_seen_at": "2026-12-09 22:00:00", "payload": payload}

    def test_a_scaled_field_moves_to_the_dump_price_first(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Price=100, **{"P/E": 30}), {"trailing_pe": 33.0},
                                                {"currentPrice": 110.0}, None))
        assert rows["trailing_pe"][2] == pytest.approx(33.0) and rows["trailing_pe"][6] == "agree"

    def test_debt_to_equity_is_converted_to_the_yahoo_percent_scale(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Debt/Eq": 0.84}), {"debt_to_equity": 84.0}, None, None))
        assert rows["debt_to_equity"][2] == pytest.approx(84.0) and rows["debt_to_equity"][6] == "agree"

    def test_the_finviz_sector_name_is_mapped_to_yahoos(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Sector="Financial"), {"sector": "Financial Services"}, None, None))
        assert rows["sector"][6] == "agree"

    def test_the_price_is_compared_with_the_yahoo_close_of_the_snapshot_date_only(self):
        closes = _closes(**{"2026_12_08": 50.0, AS_OF.replace("-", "_"): 100.2, "2026_12_10": 70.0})
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Price=100.0), {}, None, closes))
        assert rows["price"][3] == pytest.approx(100.2) and rows["price"][6] == "agree"

    def test_a_snapshot_date_without_a_yahoo_close_is_not_compared(self):
        closes = _closes(**{"2026_12_08": 100.0})
        assert _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Price=100.0), {}, None, closes))["price"][6] == "not_compared"

    def test_close_fields_never_notify_and_the_others_do(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Beta=1.5), {"beta": 3.0}, None, None))
        assert rows["beta"][6] == "disagree" and rows["beta"][7] == 0 and rows["price"][7] == 1

    @pytest.mark.parametrize("field", ["fifty_two_week_high", "fifty_two_week_low", "trailing_pe", "forward_pe", "price_to_book", "roe",
                                       "debt_to_equity", "target_price", "dividend_yield"])
    def test_the_nine_silenced_fields_do_not_notify(self, field):
        assert FIELDS[field].notifies is False

    def test_the_silenced_fields_are_still_logged_with_their_verdict(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Target Price": 150.0}), {"target_price": 100.0}, None, None))
        assert rows["target_price"][6] == "disagree" and rows["target_price"][7] == 0

    @pytest.mark.parametrize("field, label, value, yahoo", [("profit_margin", "Profit Margin", 0.2, 0.5), ("price_to_sales", "P/S", 4.0, 9.0),
                                                            ("revenue_growth", "Sales Q/Q", 0.1, 0.4), ("current_ratio", "Current Ratio", 1.5, 3.0)])
    def test_a_financial_sector_field_is_logged_but_not_compared(self, field, label, value, yahoo):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Price=100.0, **{label: value}),
                                                {"sector": "Financial Services", field: yahoo}, {"currentPrice": 100.0}, None))
        assert rows[field][6] == "not_compared" and rows[field][7] == 0 and rows[field][4] is None
        assert rows[field][2] == pytest.approx(value) and rows[field][3] == yahoo

    def test_a_non_financial_sector_is_still_compared(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Profit Margin": 0.2}), {"sector": "Technology", "profit_margin": 0.5}, None, None))
        assert rows["profit_margin"][6] == "disagree" and rows["profit_margin"][7] == 1

    def test_the_finviz_sector_decides_when_yahoo_has_none(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Sector="Financial", **{"Current Ratio": 1.5}), {"current_ratio": 3.0}, None, None))
        assert rows["current_ratio"][6] == "not_compared" and rows["current_ratio"][7] == 0

    def test_other_fields_of_a_financial_company_are_still_compared(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(Beta=1.5, Price=100.0), {"sector": "Financial Services", "beta": 3.0}, None, None))
        assert rows["beta"][6] == "disagree"

    def test_the_sales_growth_of_a_non_usd_reporter_is_not_compared(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Sales Q/Q": 0.1}), {"revenue_growth": 0.4}, {"financialCurrency": "EUR"}, None))
        assert rows["revenue_growth"][6] == "not_compared" and rows["revenue_growth"][7] == 0

    @pytest.mark.parametrize("info", [{"financialCurrency": "USD"}, {}, None])
    def test_the_sales_growth_of_a_usd_or_unknown_reporter_is_compared(self, info):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Sales Q/Q": 0.1}), {"revenue_growth": 0.4}, info, None))
        assert rows["revenue_growth"][6] == "disagree" and rows["revenue_growth"][7] == 1

    @pytest.mark.parametrize("field, label", [("profit_margin", "Profit Margin"), ("dividend_yield", "Dividend Est. Yield")])
    def test_a_yahoo_zero_against_a_finviz_figure_is_not_compared(self, field, label):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{label: 0.05}), {field: 0.0}, None, None))
        assert rows[field][6] == "not_compared" and rows[field][7] == 0 and rows[field][3] == 0.0

    @pytest.mark.parametrize("finviz_value", [0.0, None])
    def test_a_yahoo_zero_against_a_finviz_zero_or_blank_is_not_flagged_by_the_rule(self, finviz_value):
        payload = {} if finviz_value is None else {"Profit Margin": finviz_value}
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**payload), {"profit_margin": 0.0}, None, None))
        assert rows["profit_margin"][6] == ("agree" if finviz_value == 0.0 else "not_compared") and rows["profit_margin"][7] == 1

    def test_a_non_zero_yahoo_margin_is_compared(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Profit Margin": 0.2}), {"profit_margin": 0.5}, None, None))
        assert rows["profit_margin"][6] == "disagree"

    def test_the_zero_rule_does_not_reach_other_fields(self):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Current Ratio": 1.5}), {"current_ratio": 0.0}, None, None))
        assert rows["current_ratio"][6] == "disagree"

    @pytest.mark.parametrize("finviz_date, yahoo_date", [("2026-12-20", "2026-12-01"), ("2026-12-01", "2026-12-20")])
    def test_an_ex_dividend_date_after_the_snapshot_date_on_one_side_only_is_not_compared(self, finviz_date, yahoo_date):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Dividend Ex-Date": finviz_date}), {"ex_dividend_date": yahoo_date}, None, None))
        assert rows["ex_dividend_date"][6] == "not_compared" and rows["ex_dividend_date"][7] == 0

    @pytest.mark.parametrize("finviz_date, yahoo_date", [("2026-12-02", "2026-12-01"), ("2026-12-20", "2026-12-21")])
    def test_ex_dividend_dates_on_the_same_side_are_compared(self, finviz_date, yahoo_date):
        rows = _rows_by_field(check.finviz_rows("ZZA", self.snapshot(**{"Dividend Ex-Date": finviz_date}), {"ex_dividend_date": yahoo_date}, None, None))
        assert rows["ex_dividend_date"][6] == "disagree" and rows["ex_dividend_date"][7] == 1


class TestUkCloseRows:
    def bars(self):
        return pd.DataFrame({"Close": [10.0, 10.0, 10.0]}, index=pd.DatetimeIndex(["2026-12-01", "2026-12-02", "2026-12-03"]))

    def history(self, ex_date=None, days=("2026-12-01", "2026-12-02", "2026-12-03")):
        frame = pd.DataFrame({"Close": [10.0] * len(days)}, index=pd.DatetimeIndex(days))
        if ex_date:
            frame[DAILY_DIVIDEND_COLUMN] = [1.0 if d == ex_date else 0.0 for d in days]
        return frame

    def test_dates_before_the_latest_ex_dividend_date_in_the_bars_are_not_compared(self):
        rows = check.uk_close_rows("ZZ.L", self.bars(), self.history(ex_date="2026-12-02"), None)
        assert [r[6] for r in rows] == ["not_compared", "agree", "agree"]

    def test_the_dump_ex_dividend_date_gives_the_same_cut(self):
        epoch = int(datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp())
        rows = check.uk_close_rows("ZZ.L", self.bars(), self.history(), {"exDividendDate": epoch})
        assert [r[6] for r in rows] == ["not_compared", "not_compared", "agree"]

    def test_a_date_yahoo_lacks_is_not_compared(self):
        rows = check.uk_close_rows("ZZ.L", self.bars(), self.history(days=("2026-12-01", "2026-12-03")), None)
        assert [r[6] for r in rows] == ["agree", "not_compared", "agree"]

    def test_a_close_beyond_two_percent_disagrees(self):
        history = self.history()
        history["Close"] = [10.0, 10.5, 10.0]
        assert [r[6] for r in check.uk_close_rows("ZZ.L", self.bars(), history, None)] == ["agree", "disagree", "agree"]


def _signal(ticker="ZZA", **columns):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
        names = ["ticker", *columns]
        conn.execute(f"INSERT INTO stock_signals ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", [ticker, *columns.values()])
        conn.commit()
    finally:
        conn.close()


def _snapshot(ticker="ZZA", seen_at=None, **payload):
    seen = seen_at or store.utc_stamp(datetime.now(timezone.utc))
    stores.save_page(ticker, finviz.SOURCE, AS_OF, seen, payload, [], [], [])


def _alert_keys():
    conn = get_connection()
    try:
        return sorted(r["ticker"] for r in conn.execute("SELECT ticker FROM alert_state WHERE engine = ?", (check.NOTIFICATION_SOURCE,)).fetchall())
    finally:
        conn.close()


@pytest.fixture
def world(monkeypatch):
    """Finviz on and LSE Data off; one US ticker whose Yahoo close on the snapshot date is set per test."""
    state = {"close": 100.0, "us": ["ZZA"], "uk": []}
    monkeypatch.setattr(check.finviz, "limits", lambda: {"enabled": True})
    monkeypatch.setattr(check.lsedata, "limits", lambda: {"enabled": False})
    monkeypatch.setattr(check, "check_tickers", lambda: (state["us"], state["uk"]))
    monkeypatch.setattr(finviz, "quote_page", lambda *a, **k: pytest.fail("the check must never fetch a finviz page"))
    router_get = patch.object(check.router, "get")
    monkeypatch.setattr("data_engine.load_or_fetch_daily_history",
                        lambda ticker, read_only=False: pd.DataFrame({"Close": [state["close"]]}, index=pd.DatetimeIndex([AS_OF], tz="UTC")))
    monkeypatch.setattr("utils.load_fundamentals_dump", lambda ticker: {"currentPrice": 100.0})
    _signal()
    _snapshot(Price=100.0, Beta=1.5)
    state["router_get"] = router_get.start()
    yield state
    router_get.stop()


def _run():
    with patch("notifications.notification_engine.notify") as notify:
        counts = check.run_data_source_check()
    return counts, notify


class TestLedger:
    def test_one_disagreeing_run_opens_nothing(self, world):
        world["close"] = 120.0
        counts, notify = _run()
        assert counts["disagree"] >= 1 and counts["opened"] == 0
        notify.assert_not_called()
        assert _alert_keys() == []

    def test_two_runs_in_a_row_open_once_and_send_one_digest(self, world):
        world["close"] = 120.0
        _run()
        counts, notify = _run()
        assert counts["opened"] == 1 and _alert_keys() == ["finviz:ZZA:price"]
        notify.assert_called_once()
        assert notify.call_args.args[:2] == (check.NOTIFICATION_SOURCE, "Warning") and "ZZA Daily close" in notify.call_args.args[2]

    def test_open_disagreements_lists_the_open_key_with_its_newest_disagreeing_row(self, world):
        world["close"] = 120.0
        _run()
        _run()
        rows = checks.open_disagreements(check.NOTIFICATION_SOURCE)
        assert [(r["ledger_key"], r["verdict"], r["value"], r["yahoo_value"]) for r in rows] == [("finviz:ZZA:price", "disagree", 100.0, 120.0)]

    def test_a_later_run_on_a_later_utc_date_does_not_fire_again(self, world):
        world["close"] = 120.0
        _run()
        _run()

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=3)

        with patch.object(check, "datetime", Later):
            counts, notify = _run()
        assert counts["opened"] == 0 and _alert_keys() == ["finviz:ZZA:price"]
        notify.assert_not_called()

    def test_agreement_re_arms_and_a_later_two_run_disagreement_fires_again(self, world):
        world["close"] = 120.0
        _run()
        _run()
        world["close"] = 100.0
        counts, notify = _run()
        assert counts["closed"] == 1 and _alert_keys() == []
        notify.assert_not_called()
        world["close"] = 120.0
        _run()
        counts, notify = _run()
        assert counts["opened"] == 1
        notify.assert_called_once()

    def test_close_fields_never_open(self, world):
        _signal(beta=3.0)
        for _ in range(3):
            counts, notify = _run()
            notify.assert_not_called()
        assert _alert_keys() == []
        assert [r["notifies"] for r in checks.check_log(field="beta")] == [0, 0, 0]

    def _open(self, *keys):
        checks.update_ledger(check.NOTIFICATION_SOURCE, list(keys), [], [], "2026-12-09 22:00:00", "2026-12-09")

    def test_an_open_entry_of_a_silenced_field_is_closed_and_an_unrelated_one_stays(self, world):
        _signal(target_price=100.0)
        _snapshot(Price=100.0, **{"Target Price": 150.0})
        self._open("finviz:ZZA:target_price", "finviz:ZZB:price")
        counts, notify = _run()
        assert counts["closed"] == 1 and _alert_keys() == ["finviz:ZZB:price"]
        notify.assert_not_called()

    def test_an_open_entry_of_a_rule_skipped_key_is_closed(self, world):
        _signal(sector="Financial Services", profit_margin=0.5)
        _snapshot(Price=100.0, **{"Profit Margin": 0.2})
        self._open("finviz:ZZA:profit_margin", "finviz:ZZB:price")
        counts, _ = _run()
        assert counts["closed"] == 1 and _alert_keys() == ["finviz:ZZB:price"]
        assert [r["verdict"] for r in checks.check_log(field="profit_margin")] == ["not_compared"]

    def _fill(self, *fields):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_provenance WHERE key = 'ZZA'")
            provenance.record(conn, Dataset.INFO, "ZZA", {f: Fetched(value=0.2, source="finviz", fetched_at=1.0) for f in fields})
            conn.commit()
        finally:
            conn.close()

    def test_an_open_entry_closes_once_finviz_fills_the_field_and_a_real_disagreement_opens_it_again(self, world):
        _signal(profit_margin=0.5)
        _snapshot(Price=100.0, **{"Profit Margin": 0.2})
        _run()
        _run()
        assert _alert_keys() == ["finviz:ZZA:profit_margin"]
        _signal(profit_margin=0.2)
        self._fill("profit_margin")
        counts, notify = _run()
        assert counts["closed"] == 1 and _alert_keys() == []
        notify.assert_not_called()
        self._fill()
        _signal(profit_margin=0.5)
        counts, _ = _run()
        assert counts["opened"] == 0
        counts, notify = _run()
        assert counts["opened"] == 1 and _alert_keys() == ["finviz:ZZA:profit_margin"]
        notify.assert_called_once()

    def test_an_open_entry_stays_while_yahoos_value_is_only_missing(self, world):
        _signal(profit_margin=None)
        _snapshot(Price=100.0, **{"Profit Margin": 0.2})
        self._open("finviz:ZZA:profit_margin")
        counts, _ = _run()
        assert counts["closed"] == 0 and _alert_keys() == ["finviz:ZZA:profit_margin"]

    def test_a_silenced_field_never_opens_after_repeated_disagreement(self, world):
        _signal(target_price=100.0)
        _snapshot(Price=100.0, **{"Target Price": 150.0})
        for _ in range(3):
            _, notify = _run()
            notify.assert_not_called()
        assert _alert_keys() == []


class TestRunner:
    def test_the_check_never_fetches_a_finviz_page_and_skips_lse_data_while_it_is_off(self, world):
        counts, _ = _run()
        assert counts["tickers"] == 1 and counts["stopped"] is None
        world["router_get"].assert_not_called()
        assert len(checks.recent_runs()) == 1

    def test_a_stale_snapshot_is_skipped(self, world):
        _snapshot(seen_at="2020-01-02 22:00:00", Price=101.0)
        conn = get_connection()
        try:
            conn.execute("UPDATE fundamentals_snapshots SET last_seen_at = '2020-01-02 22:00:00'")
            conn.commit()
        finally:
            conn.close()
        counts, _ = _run()
        assert counts["stale_snapshots"] == 1 and counts["tickers"] == 0 and checks.check_log() == []

    def test_both_sources_off_stops_without_a_run_row(self, world, monkeypatch):
        monkeypatch.setattr(check.finviz, "limits", lambda: {"enabled": False})
        counts, _ = _run()
        assert counts["stopped"] and checks.recent_runs() == []
        assert "did not run" in check.summary(counts)
        assert check.unavailable() is not None

    def test_lse_data_bars_are_fetched_with_the_check_purpose_only_from_lse_data(self, world, monkeypatch):
        monkeypatch.setattr(check.lsedata, "limits", lambda: {"enabled": True})
        monkeypatch.setattr(check.lsedata.ADAPTER, "unavailable", lambda: None)
        world["us"], world["uk"] = [], ["ZZ.L"]
        bars = pd.DataFrame({"Close": [10.0]}, index=pd.DatetimeIndex(["2026-12-03"]))
        world["router_get"].return_value = SimpleNamespace(value=bars)
        monkeypatch.setattr("data_engine.load_or_fetch_daily_history",
                            lambda ticker, read_only=False: pd.DataFrame({"Close": [10.0]}, index=pd.DatetimeIndex(["2026-12-03"])))
        counts, _ = _run()
        kwargs = world["router_get"].call_args.kwargs
        assert kwargs["purpose"] == "check" and kwargs["only"] == lsedata.SOURCE
        assert counts["agree"] == 1 and counts["tickers"] == 1

    def test_a_failed_lse_data_fetch_is_counted(self, world, monkeypatch):
        monkeypatch.setattr(check.lsedata, "limits", lambda: {"enabled": True})
        monkeypatch.setattr(check.lsedata.ADAPTER, "unavailable", lambda: None)
        world["us"], world["uk"] = [], ["ZZ.L"]
        world["router_get"].return_value = None
        counts, _ = _run()
        assert counts["uk_failed"] == 1 and "LSE Data fetches failed" in check.summary(counts)

    def test_a_filled_as_of_day_is_not_compared_with_its_own_fill(self, world):
        world["close"] = 120.0
        conn = get_connection()
        try:
            conn.execute("INSERT INTO daily_bar_fills (ticker, bar_date, source, close, close_ratio, volume_ratio, filled_at) "
                         "VALUES ('ZZA', ?, 'finviz', 100.0, 1.0, 1.0, '2026-12-10 01:00:00')", (AS_OF,))
            conn.commit()
        finally:
            conn.close()
        _run()
        price = checks.check_log(ticker="ZZA", field="price")
        assert [r["verdict"] for r in price] == ["not_compared"]

    def test_a_day_filled_from_lse_data_is_not_compared_with_its_own_fill(self, world, monkeypatch):
        monkeypatch.setattr(check.lsedata, "limits", lambda: {"enabled": True})
        monkeypatch.setattr(check.lsedata.ADAPTER, "unavailable", lambda: None)
        world["us"], world["uk"] = [], ["ZZ.L"]
        days = pd.DatetimeIndex(["2026-12-02", "2026-12-03"])
        world["router_get"].return_value = SimpleNamespace(value=pd.DataFrame({"Close": [10.0, 10.2]}, index=days))
        monkeypatch.setattr("data_engine.load_or_fetch_daily_history",
                            lambda ticker, read_only=False: pd.DataFrame({"Open": [10.0, 10.2], "High": [10.0, 10.2], "Low": [10.0, 10.2],
                                                                          "Close": [10.0, 10.2], "Volume": [1.0, 1.0]}, index=days))
        conn = get_connection()
        try:
            conn.execute("INSERT INTO daily_bar_fills (ticker, bar_date, source, close, close_ratio, volume_ratio, filled_at) "
                         "VALUES ('ZZ.L', '2026-12-03', 'lsedata', 10.2, 1.0, 1.0, '2026-12-04 01:00:00')")
            conn.commit()
        finally:
            conn.close()
        _run()
        verdicts = {r["as_of"]: r["verdict"] for r in checks.check_log(ticker="ZZ.L")}
        assert verdicts == {"2026-12-02": "agree", "2026-12-03": "not_compared"}

    def test_a_value_filled_from_finviz_is_not_compared_with_itself(self, world):
        _signal(short_interest=0.04, beta=1.1)
        _snapshot(**{"Price": 100.0, "Beta": 1.1, "Short Float": 0.04})
        conn = get_connection()
        try:
            provenance.record(conn, Dataset.INFO, "ZZA", {"short_interest": Fetched(value=0.04, source="finviz", fetched_at=1.0)})
            conn.commit()
        finally:
            conn.close()
        _run()
        rows = {r["field"]: r for r in checks.check_log()}
        assert rows["short_interest"]["verdict"] == "not_compared" and rows["short_interest"]["yahoo_value"] is None
        assert rows["beta"]["verdict"] == "agree"
