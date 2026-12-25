from datetime import date
from typing import Dict, Iterable, Optional

import pandas as pd

# Days since a series last published a value. The data is fetched weekly, so a daily series' newest value is up to 9 days old around a
# market holiday; one monthly CPI figure can be missing altogether (a US government shutdown), which leaves 62 days plus the weekly fetch.
MACRO_MAX_AGE_DAYS = {
    "us_yield_curve": 14, "us_high_yield_spread": 14, "us_real_yield_10y": 14, "uk_corporate_spread": 14,
    "us_cpi_inflation": 75, "uk_cpi_inflation": 75, "us_m2": 75, "uk_m4": 75,
    "us_fed_funds_rate": 45, "uk_base_rate": 45,
    # Quarterly: one missing quarter leaves 184 days plus the weekly fetch.
    "us_nominal_gdp_yoy": 200, "uk_nominal_gdp_yoy": 200,
}


def latest_macro_values(cursor, columns: Iterable[str], as_of: str) -> Dict[str, Optional[float]]:
    """Newest stored value of each macro_indicators column on or before `as_of`, None when its series last published more than MACRO_MAX_AGE_DAYS earlier. A row repeats the last published value, so the age comes from macro_publication_dates; the row's own date counts only where no publication date is stored."""
    values: Dict[str, Optional[float]] = {}
    for column in columns:
        max_age = MACRO_MAX_AGE_DAYS[column]
        row = cursor.execute(
            f"SELECT date, {column} FROM macro_indicators WHERE {column} IS NOT NULL AND date <= ? ORDER BY date DESC LIMIT 1", (as_of,)
        ).fetchone()
        published = cursor.execute(
            "SELECT MAX(published_on) FROM macro_publication_dates WHERE indicator = ? AND published_on <= ?", (column, as_of)
        ).fetchone()[0]
        newest = published or (row[0] if row else None)
        fresh = row is not None and (date.fromisoformat(as_of) - date.fromisoformat(newest)).days <= max_age
        values[column] = row[1] if fresh else None
    return values


def macro_values_on(conn, column: str, dates: pd.DatetimeIndex) -> pd.Series:
    """latest_macro_values() for one column on many dates, NaN where it is None."""
    max_age = pd.Timedelta(days=MACRO_MAX_AGE_DAYS[column])
    rows = conn.execute(f"SELECT date, {column} FROM macro_indicators WHERE {column} IS NOT NULL ORDER BY date").fetchall()
    if not rows:
        return pd.Series(float("nan"), index=dates, dtype=float)
    stored = pd.Series([float(r[1]) for r in rows], index=pd.DatetimeIndex([r[0] for r in rows]))
    row_dates = pd.Series(stored.index, index=stored.index).reindex(dates, method="ffill")
    published = pd.DatetimeIndex([r[0] for r in conn.execute(
        "SELECT published_on FROM macro_publication_dates WHERE indicator = ? ORDER BY published_on", (column,)).fetchall()])
    published_dates = pd.Series(published, index=published, dtype="datetime64[ns]").reindex(dates, method="ffill")
    newest = published_dates.fillna(row_dates)
    return stored.reindex(dates, method="ffill").where((dates - newest) <= max_age)


def macro_history(conn, column: str) -> pd.Series:
    """One column on every stored date from its first figure on, NaN where the series had stopped publishing, so a chart line ends there."""
    rows = conn.execute("SELECT date FROM macro_indicators ORDER BY date").fetchall()
    values = macro_values_on(conn, column, pd.DatetimeIndex([r[0] for r in rows]))
    return values[values.notna().cumsum() > 0]
