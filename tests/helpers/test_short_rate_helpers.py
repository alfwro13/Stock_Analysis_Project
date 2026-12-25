"""short_rates_on(): the stored central bank rate of each date, and an assumed one where none is stored."""

from unittest.mock import patch

import pandas as pd
import pytest

from db.database import get_connection
from helpers.short_rate_helpers import short_rates_on

pytestmark = pytest.mark.restore_tables("macro_indicators", "macro_publication_dates")


@pytest.fixture(autouse=True)
def _rates():
    conn = get_connection()
    conn.execute("DELETE FROM macro_indicators")
    conn.executemany(
        "INSERT INTO macro_indicators (date, uk_base_rate, us_fed_funds_rate) VALUES (?, ?, ?)",
        [("2031-01-02", 4.0, 2.0), ("2031-01-06", 5.0, None)],
    )
    conn.commit()
    conn.close()
    with patch("helpers.short_rate_helpers.load_config", return_value={"RISK_FREE_RATE": 0.03}):
        yield


def _dates(*days):
    return pd.DatetimeIndex(days)


def test_each_date_takes_the_latest_stored_bank_rate():
    rates, note = short_rates_on(_dates("2031-01-02", "2031-01-03", "2031-01-06", "2031-01-07"), "GBP")
    assert rates.tolist() == pytest.approx([0.04, 0.04, 0.05, 0.05])
    assert note is None


def test_pence_is_sterling_and_dollars_read_the_fed_funds_rate():
    assert short_rates_on(_dates("2031-01-07"), "GBp")[0].tolist() == pytest.approx([0.05])
    # The 6 January row has no Fed funds rate, so the 2 January one still applies
    assert short_rates_on(_dates("2031-01-07"), "USD")[0].tolist() == pytest.approx([0.02])


def test_a_rate_is_used_for_45_days_and_the_note_counts_the_assumed_ones():
    rates, note = short_rates_on(_dates("2031-01-01", "2031-02-20", "2031-02-21"), "GBP")
    assert rates.tolist() == pytest.approx([0.03, 0.05, 0.03])
    assert note == "Risk-free rate: 3.00% a year is assumed for 2 of 3 days, because no recent Bank Rate is stored for those dates."


def test_the_caller_can_give_the_assumed_rate():
    rates, note = short_rates_on(_dates("2031-01-01", "2031-01-02"), "GBP", 0.01)
    assert rates.tolist() == pytest.approx([0.01, 0.04])
    assert note.startswith("Risk-free rate: 1.00% a year is assumed for 1 of 2 days")


def test_a_currency_without_a_stored_history_is_assumed_throughout():
    rates, note = short_rates_on(_dates("2031-01-02", "2031-01-03"), "EUR")
    assert rates.tolist() == pytest.approx([0.03, 0.03])
    assert "2 of 2 days, because no short-rate history is stored for EUR" in note


def test_a_bank_rate_that_stopped_publishing_is_assumed_although_rows_continue():
    conn = get_connection()
    conn.execute("DELETE FROM macro_indicators")
    conn.executemany("INSERT INTO macro_indicators (date, uk_base_rate) VALUES (?, 4.0)",
                     [(d.strftime("%Y-%m-%d"),) for d in pd.date_range("2031-01-02", "2031-03-31")])
    conn.execute("INSERT INTO macro_publication_dates (indicator, published_on) VALUES ('uk_base_rate', '2031-01-02')")
    conn.commit()
    conn.close()
    rates, note = short_rates_on(_dates("2031-02-16", "2031-02-17"), "GBP")
    assert rates.tolist() == pytest.approx([0.04, 0.03])
    assert note == "Risk-free rate: 3.00% a year is assumed for 1 of 2 days, because no recent Bank Rate is stored for those dates."
