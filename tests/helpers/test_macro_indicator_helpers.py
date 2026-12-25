"""latest_macro_values() and macro_values_on(): the age of a value counts from the day its series last published."""

import pandas as pd
import pytest

from db.database import get_connection
from helpers.macro_indicator_helpers import MACRO_MAX_AGE_DAYS, latest_macro_values, macro_values_on

pytestmark = pytest.mark.restore_tables("macro_indicators", "macro_publication_dates")

AS_OF = pd.Timestamp("2099-06-30")


def _day(days_before):
    return (AS_OF - pd.Timedelta(days=days_before)).strftime("%Y-%m-%d")


def _store(rows, published=()):
    """Replace both tables with (date, {column: value}) rows and (column, date) publication dates."""
    conn = get_connection()
    conn.execute("DELETE FROM macro_indicators")
    conn.execute("DELETE FROM macro_publication_dates")
    for date, values in rows:
        columns = ["date", *values]
        conn.execute(
            f"INSERT INTO macro_indicators ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            [date, *values.values()],
        )
    conn.executemany("INSERT INTO macro_publication_dates (indicator, published_on) VALUES (?, ?)", published)
    conn.commit()
    conn.close()


def _read(column, as_of=AS_OF):
    conn = get_connection()
    try:
        return latest_macro_values(conn.cursor(), (column,), as_of.strftime("%Y-%m-%d"))[column]
    finally:
        conn.close()


@pytest.mark.parametrize("column, max_age", [
    ("us_yield_curve", 14), ("us_high_yield_spread", 14), ("us_real_yield_10y", 14), ("uk_corporate_spread", 14),
    ("us_cpi_inflation", 75), ("uk_cpi_inflation", 75), ("us_m2", 75), ("uk_m4", 75),
    ("us_fed_funds_rate", 45), ("uk_base_rate", 45),
])
def test_a_series_that_stopped_publishing_is_dropped_although_rows_continue(column, max_age):
    for age, expected in ((max_age, 2.5), (max_age + 1, None)):
        _store([(_day(d), {column: 2.5}) for d in range(age, -1, -1)], [(column, _day(age))])
        assert _read(column) == expected
    assert MACRO_MAX_AGE_DAYS[column] == max_age


@pytest.mark.parametrize("published", [[], [("us_yield_curve", "2099-07-01")], [("uk_base_rate", _day(200))]])
def test_without_a_publication_date_on_or_before_the_day_the_row_date_counts(published):
    for age, expected in ((14, 0.4), (15, None)):
        _store([(_day(age), {"us_yield_curve": 0.4})], published)
        assert _read("us_yield_curve") == expected


def test_the_newest_stored_value_counts_and_later_rows_are_ignored():
    _store([
        ("2099-06-25", {"us_yield_curve": 0.3, "us_high_yield_spread": 4.0}),
        ("2099-06-29", {"us_yield_curve": None, "us_high_yield_spread": 4.5}),
        ("2099-07-01", {"us_yield_curve": -1.0, "us_high_yield_spread": 9.0}),
    ])
    conn = get_connection()
    try:
        values = latest_macro_values(conn.cursor(), ("us_yield_curve", "us_high_yield_spread", "us_cpi_inflation"), "2099-06-30")
    finally:
        conn.close()
    assert values == {"us_yield_curve": 0.3, "us_high_yield_spread": 4.5, "us_cpi_inflation": None}


@pytest.mark.parametrize("column, rows, published", [
    ("us_yield_curve", pd.bdate_range("2099-01-05", "2099-04-30"), ["2099-01-05", "2099-01-20", "2099-02-27", "2099-03-02"]),
    ("us_yield_curve", pd.bdate_range("2099-01-05", "2099-04-30"), []),
    ("us_yield_curve", pd.bdate_range("2099-01-05", "2099-04-30"), ["2099-03-10"]),
    ("uk_base_rate", pd.bdate_range("2099-01-05", "2099-04-30"), ["2098-12-01", "2099-02-02"]),
    ("us_cpi_inflation", pd.DatetimeIndex(["2099-01-10", "2099-02-10"]), ["2099-01-10"]),
    ("us_yield_curve", pd.DatetimeIndex([]), ["2099-01-05"]),
    ("us_yield_curve", pd.DatetimeIndex([]), []),
])
def test_the_many_date_helper_agrees_with_the_one_date_helper(column, rows, published):
    stored = [(d.strftime("%Y-%m-%d"), {column: None if i % 7 == 3 else float(i)}) for i, d in enumerate(rows)]
    _store(stored, [(column, d) for d in published])
    dates = pd.date_range("2098-12-20", "2099-07-31", freq="D")
    conn = get_connection()
    try:
        many = macro_values_on(conn, column, dates)
        one = [latest_macro_values(conn.cursor(), (column,), d.strftime("%Y-%m-%d"))[column] for d in dates]
    finally:
        conn.close()
    assert [None if pd.isna(v) else v for v in many] == one
