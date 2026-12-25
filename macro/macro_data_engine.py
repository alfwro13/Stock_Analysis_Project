import logging
import os
import requests
import io
import sqlite3
import pandas as pd
from datetime import date, datetime, timedelta
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from typing import Dict, List, Optional, Tuple

from data_sources.providers import watch
from db.database import get_connection, init_db
from helpers.macro_indicator_helpers import latest_macro_values
import time_engine
from log_config import redact_secrets

logger = logging.getLogger(__name__)

# GUI name: "Macroeconomic Automation Schedulers (Data)". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

# Standard headers to bypass WAF challenges
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/csv'
}

ONS_TAXONOMY: Dict[str, str] = {
    "D7G7": "/economy/inflationandpriceindices/timeseries/d7g7/mm23/data",
    "BCJD": "/employmentandlabourmarket/peoplenotinwork/outofworkbenefits/timeseries/bcjd/unem/data"
}

# Read only for released-event actuals; a series in ONS_TAXONOMY is also ingested into macro_indicators.
ONS_RELEASE_TAXONOMY: Dict[str, str] = {
    "ECYX": "/economy/grossdomesticproductgdp/timeseries/ecyx/mgdp/data",
    "MGSX": "/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms/data",
    "KAC3": "/employmentandlabourmarket/peopleinwork/earningsandworkinghours/timeseries/kac3/lms/data"
}

# PN2 is the GDP first-estimate dataset: it publishes ~6 weeks after quarter end, unlike QNA/UKEA (~13 weeks).
ONS_QUARTERLY_TAXONOMY: Dict[str, str] = {
    "YBHA": "/economy/grossdomesticproductgdp/timeseries/ybha/pn2/data"
}

FRED_QUARTERLY_SERIES = {'GDP'}
_MACRO_INDICATOR_VALUE_COLUMNS = (
    'us_m2', 'us_jobless_claims', 'us_high_yield_spread', 'us_yield_curve',
    'uk_m4', 'uk_corporate_spread', 'uk_cpi_inflation', 'uk_claimant_count',
    'us_cpi_inflation', 'us_fed_funds_rate', 'us_real_yield_10y', 'uk_base_rate',
    'us_nominal_gdp_yoy', 'uk_nominal_gdp_yoy',
)
# Series whose readers limit the age of a value (MACRO_MAX_AGE_DAYS).
_PUBLICATION_DATE_COLUMNS = {
    'T10Y2Y': 'us_yield_curve', 'BAMLH0A0HYM2': 'us_high_yield_spread', 'DFII10': 'us_real_yield_10y', 'BAMLHE00EHYIOAS': 'uk_corporate_spread',
    'CPIAUCSL': 'us_cpi_inflation', 'D7G7': 'uk_cpi_inflation', 'WM2NS': 'us_m2', 'LPMAUYN': 'uk_m4',
    'FEDFUNDS': 'us_fed_funds_rate', 'IUDBEDR': 'uk_base_rate',
    'US_GDP_YOY': 'us_nominal_gdp_yoy', 'UK_GDP_YOY': 'uk_nominal_gdp_yoy',
}
US_GDP_RELEASE_LAG_DAYS = 30
# FRED publishes weekly claims (dated by the week-ending Saturday) the following Thursday.
FRED_WEEKLY_CLAIMS_LAG_DAYS = 5
# Rows this recent are restated on each run so late publications land; older rows stay point-in-time.
MACRO_INDICATORS_RESTATE_DAYS = 45
UK_GDP_RELEASE_LAG_DAYS = 45
GDP_HISTORY_DAYS = 600
# Index levels are not stored, so the past YoY values and the labels built on them are corrected by the first fetch, not by migrate_db().
CPI_SAME_MONTH_MIGRATION = "us_cpi_same_month_yoy"

GDP_YOY_COLUMNS = {"US": "us_nominal_gdp_yoy", "UK": "uk_nominal_gdp_yoy"}
_YIELD_CLOSE_KEYS = {"US": "tnx_close", "UK": "uk_gilt_close"}


def _read_macro_indicator_series(column: str) -> pd.Series:
    conn = None
    try:
        conn = get_connection()
        df = pd.read_sql_query(f"SELECT date, {column} FROM macro_indicators", conn)
    finally:
        if conn:
            conn.close()
    if df.empty:
        return pd.Series(dtype=float)
    df['date'] = pd.to_datetime(df['date'])
    df.set_index('date', inplace=True)
    return df[column].dropna().sort_index()


def get_uk_cpi_yoy_series() -> pd.Series:
    """Single source of truth for UK CPI YoY% — read by the Pension account's CPI+target overlay."""
    return _read_macro_indicator_series('uk_cpi_inflation')


def get_nominal_gdp_yoy_series(region: str) -> pd.Series:
    """Single source of truth for nominal GDP YoY% ('US' or 'UK') — feeds the Yield vs Nominal GDP chart."""
    return _read_macro_indicator_series(GDP_YOY_COLUMNS[region])


def yield_gdp_link(macro_regime: Optional[dict]) -> Dict[str, Optional[dict]]:
    """Per-region 10Y yield vs latest nominal GDP YoY; a region without both values maps to None."""
    link: Dict[str, Optional[dict]] = {region: None for region in _YIELD_CLOSE_KEYS}
    conn = None
    try:
        conn = get_connection()
        latest_gdp = latest_macro_values(conn.cursor(), GDP_YOY_COLUMNS.values(), time_engine.now_local().date().isoformat())
    finally:
        if conn:
            conn.close()
    for region, close_key in _YIELD_CLOSE_KEYS.items():
        yield_pct = (macro_regime or {}).get(close_key)
        if yield_pct is None or pd.isna(yield_pct):
            continue
        gdp_yoy = latest_gdp[GDP_YOY_COLUMNS[region]]
        if gdp_yoy is None:
            continue
        gap_pp = float(yield_pct) - gdp_yoy
        link[region] = {
            "yield_pct": float(yield_pct),
            "gdp_yoy": gdp_yoy,
            "gap_pp": gap_pp,
            "status": "ABOVE" if gap_pp > 0 else "BELOW",
        }
    return link


def nominal_gdp_yoy_by_release(levels: pd.Series, window_start: datetime) -> pd.Series:
    """YoY % of a release-dated quarterly level series, seeded at window_start with the prior release so the line has no leading gap."""
    levels = levels.sort_index()
    levels = levels[~levels.index.duplicated(keep='last')]
    # Compared by quarter, not by row, so a missing quarter leaves a gap. The longer lag gives the right quarter for both regions.
    quarters = (levels.index - pd.DateOffset(days=UK_GDP_RELEASE_LAG_DAYS)).to_period('Q')
    by_quarter = pd.Series(levels.to_numpy(dtype=float), index=quarters).reindex(pd.period_range(quarters.min(), quarters.max(), freq='Q'))
    yoy = pd.Series((by_quarter.pct_change(periods=4, fill_method=None) * 100).reindex(quarters).to_numpy(), index=levels.index).dropna()
    start = pd.Timestamp(window_start.date())
    prior = yoy[yoy.index < start].tail(1)
    window = yoy[yoy.index >= start]
    if prior.empty or (not window.empty and window.index[0] == start):
        return window
    prior.index = pd.DatetimeIndex([start])
    return pd.concat([prior, window])


def get_retry_session() -> requests.Session:
    session = requests.Session()
    retry_strategy = Retry(
        total=5,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(HEADERS)
    return session

def fetch_fred_api(session: requests.Session, series_id: str, start_date: datetime, end_date: datetime, api_key: str) -> pd.DataFrame:
    cosd = start_date.strftime('%Y-%m-%d')
    coed = end_date.strftime('%Y-%m-%d')
    
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "observation_start": cosd,
        "observation_end": coed
    }
    
    try:
        with watch("fred", series_id) as call:
            response = session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()
            if 'observations' not in data:
                call.bad_format("no observations list")

        if 'observations' not in data or not data['observations']:
            return pd.DataFrame()
            
        df = pd.DataFrame(data['observations'])
        df['value'] = pd.to_numeric(df['value'].replace('.', pd.NA), errors='coerce')
        df['date'] = pd.to_datetime(df['date'], errors='coerce')
        
        if series_id in FRED_QUARTERLY_SERIES:
            # FRED dates a quarter by its first day; the advance estimate lands ~30 days after the quarter ENDS.
            df['publication_date'] = df['date'] + pd.offsets.QuarterEnd(0) + pd.DateOffset(days=US_GDP_RELEASE_LAG_DAYS)
        else:
            # Daily market metrics (Credit Spreads/Yield Curves) are instant.
            # Structural economic data (M2/Claims) lags by ~30 days.
            if series_id in ['BAMLH0A0HYM2', 'BAMLHE00EHYIOAS', 'T10Y2Y', 'DFII10', 'DFEDTARU']:
                lag_days = 0
            elif series_id == 'ICSA':
                lag_days = FRED_WEEKLY_CLAIMS_LAG_DAYS
            else:
                lag_days = 30
            df['publication_date'] = df['date'] + pd.DateOffset(days=lag_days)

        df.dropna(subset=['publication_date'], inplace=True)
        df.set_index('publication_date', inplace=True)
        df.rename(columns={'value': series_id}, inplace=True)
        
        return df[[series_id]]
        
    except Exception as e:
        logger.error("Failed to fetch FRED %s: %s", series_id, redact_secrets(str(e)))
        return pd.DataFrame()

def fetch_fred_vintages(session: requests.Session, series_id: str, freq: str, observation_start: date, realtime_start: date, api_key: str) -> List[Tuple[pd.Period, date, date, float]]:
    """Every vintage of a weekly ('W'), monthly ('M') or quarterly ('Q') FRED series in force since `realtime_start`, as (observation period, vintage first day, vintage last day, value); empty on a failed fetch."""
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "observation_start": observation_start.isoformat(),
        "realtime_start": realtime_start.isoformat(),
        "realtime_end": "9999-12-31",
    }
    try:
        with watch("fred", series_id) as call:
            response = session.get("https://api.stlouisfed.org/fred/series/observations", params=params, timeout=30)
            response.raise_for_status()
            answer = response.json()
            if "observations" not in answer:
                call.bad_format("no observations list")
        observations = answer.get("observations") or []
    except Exception as e:
        logger.error("Failed to fetch FRED %s vintages: %s", series_id, redact_secrets(str(e)))
        return []
    rows = []
    for obs in observations:
        try:
            rows.append((pd.Period(obs["date"], freq=freq), date.fromisoformat(obs["realtime_start"]), date.fromisoformat(obs["realtime_end"]), float(obs["value"])))
        except (KeyError, ValueError):
            continue
    return rows

def fetch_boe_data(session: requests.Session, series_code: str, start_date: datetime, end_date: datetime, lag_days: int = 30) -> pd.DataFrame:
    fmt_start = start_date.strftime("%d/%b/%Y")
    fmt_end = end_date.strftime("%d/%b/%Y")

    url = (
        f"https://www.bankofengland.co.uk/boeapps/database/_iadb-FromShowColumns.asp?"
        f"csv.x=yes&Datefrom={fmt_start}&Dateto={fmt_end}&SeriesCodes={series_code}"
        f"&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N"
    )

    try:
        with watch("boe", series_code) as call:
            response = session.get(url, timeout=30)
            response.raise_for_status()

            if "<html" in response.text.lower():
                call.bad_format("a web page instead of CSV")
                logger.error("BoE returned HTML instead of CSV for %s.", series_code)
                return pd.DataFrame()

            df = pd.read_csv(io.StringIO(response.text))
            if 'DATE' not in df.columns:
                call.bad_format("no DATE column")

        if df.empty or 'DATE' not in df.columns:
            return pd.DataFrame()

        df['DATE'] = pd.to_datetime(df['DATE'], errors='coerce')

        df['PUBLICATION_DATE'] = df['DATE'] + pd.DateOffset(days=lag_days)

        df.dropna(subset=['PUBLICATION_DATE'], inplace=True)
        df.set_index('PUBLICATION_DATE', inplace=True)
        
        df.rename(columns={col: series_code for col in df.columns if series_code in col}, inplace=True)
        if series_code in df.columns:
            return df[[series_code]]
        else:
            val_col = [c for c in df.columns if c != 'DATE'][0]
            df.rename(columns={val_col: series_code}, inplace=True)
            return df[[series_code]]
        
    except Exception as e:
        logger.error("Failed to fetch BoE %s: %s", series_code, e)
        return pd.DataFrame()

def fetch_ons_observations(session: requests.Session, series_id: str) -> Dict[pd.Period, float]:
    """An ONS taxonomy series' observations keyed by the month or quarter they measure, with no publication lag; empty for an unknown series or a failed fetch."""
    quarterly = series_id in ONS_QUARTERLY_TAXONOMY
    taxonomy_path = ONS_QUARTERLY_TAXONOMY[series_id] if quarterly else ONS_TAXONOMY.get(series_id) or ONS_RELEASE_TAXONOMY.get(series_id)
    if not taxonomy_path:
        return {}
    try:
        period_key = 'quarters' if quarterly else 'months'
        with watch("ons", series_id) as call:
            response = session.get(f"https://www.ons.gov.uk{taxonomy_path}", timeout=15)
            response.raise_for_status()
            answer = response.json()
            if period_key not in answer:
                call.bad_format(f"no {period_key} list")
        observations = answer.get(period_key) or []
    except Exception as e:
        logger.error("Failed to fetch ONS %s: %s", series_id, e)
        return {}
    values: Dict[pd.Period, float] = {}
    for obs in observations:
        raw_date, val = obs.get('date'), obs.get('value')
        if not (raw_date and val):
            continue
        try:
            if quarterly:
                period = pd.Period(raw_date.replace(' ', ''), freq='Q')
            else:
                period = pd.Period(datetime.strptime(raw_date, '%Y %b'), freq='M')
            values[period] = float(val)
        except ValueError:
            continue
    return values

def fetch_ons_taxonomy_data(session: requests.Session, series_id: str, start_date: datetime) -> pd.DataFrame:
    quarterly = series_id in ONS_QUARTERLY_TAXONOMY
    records = []
    for period, value in fetch_ons_observations(session, series_id).items():
        if quarterly:
            dt = period.end_time.normalize() + pd.DateOffset(days=UK_GDP_RELEASE_LAG_DAYS)
        else:
            # End-of-month + 30-day publication lag avoids using data before it was publicly available.
            dt = period.to_timestamp() + pd.offsets.MonthEnd(1) + pd.DateOffset(days=30)
        if dt >= start_date:
            records.append({'DATE': dt, series_id: value})
    if not records:
        return pd.DataFrame()
    return pd.DataFrame(records).set_index('DATE').sort_index()[[series_id]]

def update_macro_indicators() -> None:
    fred_api_key = os.environ.get("FRED_API_KEY", "")
    if not fred_api_key:
        logger.error("FRED_API_KEY is not configured in settings. Aborting FRED API fetch.")

    end_dt = time_engine.now_local().replace(tzinfo=None)
    start_dt = end_dt - timedelta(days=730)
    gdp_start = start_dt - timedelta(days=GDP_HISTORY_DAYS)
    session = get_retry_session()
    
    dfs = []

    if fred_api_key:
        logger.info("Fetching FRED Institutional Data (2-Year History)...")
        
        # No direct UK corporate spread exists on FRED; Euro HY OAS (BAMLHE00EHYIOAS) is used as a
        # UK credit-stress proxy — highly correlated and shares the existing >3.0% circuit-breaker threshold.
        fred_tickers = ['WM2NS', 'ICSA', 'BAMLH0A0HYM2', 'BAMLHE00EHYIOAS', 'T10Y2Y', 'FEDFUNDS', 'DFII10']
        for ticker in fred_tickers:
            df = fetch_fred_api(session, ticker, start_dt, end_dt, fred_api_key)
            if not df.empty:
                dfs.append(df)

        # Fetch 13 extra months: pct_change(12) needs a full year of history before the window start;
        # without it NaN YoY rows leave legacy raw-index values (~313-320) that corrupt the chart.
        cpi_start = start_dt - timedelta(days=395)
        df_cpi_raw = fetch_fred_api(session, 'CPIAUCSL', cpi_start, end_dt, fred_api_key)
        if not df_cpi_raw.empty and 'CPIAUCSL' in df_cpi_raw.columns:
            # fetch_fred_api's index is each observation's date + a flat 30-day publication lag.
            # Resampling on that shifted index directly causes ~5 of every 12 months to collide
            # into the same calendar-month bucket (months have different lengths, the shift doesn't),
            # silently dropping them and desyncing pct_change(12) from a true 12-calendar-month span.
            # Undo the shift to resample on the true observation months, then reapply it to the
            # resulting month-end labels (matching fetch_ons_taxonomy_data's own MonthEnd+30d convention).
            true_dated = df_cpi_raw.copy()
            true_dated.index = true_dated.index - pd.DateOffset(days=30)
            # A month FRED has no figure for stays as an empty row: dropping it would compare the 12 months after it over 13 months.
            monthly_cpi = true_dated['CPIAUCSL'].resample('ME').last()
            cpi_yoy = (monthly_cpi.pct_change(periods=12, fill_method=None) * 100).dropna()
            cpi_yoy.index = cpi_yoy.index + pd.DateOffset(days=30)
            cpi_yoy_window = cpi_yoy[cpi_yoy.index >= pd.Timestamp(start_dt.date())]
            if not cpi_yoy_window.empty:
                dfs.append(cpi_yoy_window.rename('CPIAUCSL').to_frame())

        df_gdp_raw = fetch_fred_api(session, 'GDP', gdp_start, end_dt, fred_api_key)
        if not df_gdp_raw.empty and 'GDP' in df_gdp_raw.columns:
            us_gdp_yoy = nominal_gdp_yoy_by_release(df_gdp_raw['GDP'], start_dt)
            if not us_gdp_yoy.empty:
                dfs.append(us_gdp_yoy.rename('US_GDP_YOY').to_frame())

    logger.info("Fetching Bank of England IADB Data (2-Year History)...")
    df_boe = fetch_boe_data(session, 'LPMAUYN', start_dt, end_dt)
    if not df_boe.empty:
        dfs.append(df_boe)

    df_boe_rate = fetch_boe_data(session, 'IUDBEDR', start_dt, end_dt, lag_days=0)
    if not df_boe_rate.empty:
        dfs.append(df_boe_rate)
        
    logger.info("Fetching UK ONS Taxonomy Data (2-Year History)...")
    for ticker in ONS_TAXONOMY.keys():
        df = fetch_ons_taxonomy_data(session, ticker, start_dt)
        if not df.empty:
            dfs.append(df)

    df_uk_gdp_raw = fetch_ons_taxonomy_data(session, 'YBHA', gdp_start)
    if not df_uk_gdp_raw.empty and 'YBHA' in df_uk_gdp_raw.columns:
        uk_gdp_yoy = nominal_gdp_yoy_by_release(df_uk_gdp_raw['YBHA'], start_dt)
        if not uk_gdp_yoy.empty:
            dfs.append(uk_gdp_yoy.rename('UK_GDP_YOY').to_frame())

    if not dfs:
        logger.error("All data sources returned empty. Engine execution halted.")
        return

    duplicated = [d.columns[0] for d in dfs if d.index.has_duplicates]
    if duplicated:
        logger.warning("Duplicate publication dates in %s; keeping the last row of each before the merge.", duplicated)
        dfs = [d[~d.index.duplicated(keep='last')] for d in dfs]

    # Taken before the fill below, which repeats each value on every later row. The GDP line's seed at the window start is no release.
    seed_day = pd.Timestamp(start_dt.date())
    publication_dates = [
        (_PUBLICATION_DATE_COLUMNS[series_id], day.strftime("%Y-%m-%d"))
        for df in dfs for series_id in df.columns if series_id in _PUBLICATION_DATE_COLUMNS
        for day in df[series_id].dropna().index if day <= end_dt and not (series_id in ('US_GDP_YOY', 'UK_GDP_YOY') and day == seed_day)
    ]

    merged_df = pd.concat(dfs, axis=1, sort=False)
    merged_df.sort_index(inplace=True)
    merged_df.ffill(inplace=True)
    # Publication lags push dates past today; a row is only known once its date has arrived.
    merged_df = merged_df[merged_df.index <= end_dt]

    # No .bfill(): forward-fill only preserves point-in-time knowledge; back-fill would reintroduce lookahead bias.

    records = []
    for dt, row in merged_df.iterrows():
        records.append((
            dt.strftime("%Y-%m-%d"),
            float(row['WM2NS']) if 'WM2NS' in row and pd.notna(row['WM2NS']) else None,
            float(row['ICSA']) if 'ICSA' in row and pd.notna(row['ICSA']) else None,
            float(row['BAMLH0A0HYM2']) if 'BAMLH0A0HYM2' in row and pd.notna(row['BAMLH0A0HYM2']) else None,
            float(row['T10Y2Y']) if 'T10Y2Y' in row and pd.notna(row['T10Y2Y']) else None,
            # LPMAUYN is amounts outstanding in sterling millions; /1000 matches uk_m4's existing billions scale (us_m2's WM2NS is already billions).
            float(row['LPMAUYN']) / 1000 if 'LPMAUYN' in row and pd.notna(row['LPMAUYN']) else None,
            float(row['BAMLHE00EHYIOAS']) if 'BAMLHE00EHYIOAS' in row and pd.notna(row['BAMLHE00EHYIOAS']) else None,
            float(row['D7G7']) if 'D7G7' in row and pd.notna(row['D7G7']) else None,
            float(row['BCJD']) if 'BCJD' in row and pd.notna(row['BCJD']) else None,
            float(row['CPIAUCSL']) if 'CPIAUCSL' in row and pd.notna(row['CPIAUCSL']) else None,
            float(row['FEDFUNDS']) if 'FEDFUNDS' in row and pd.notna(row['FEDFUNDS']) else None,
            float(row['DFII10']) if 'DFII10' in row and pd.notna(row['DFII10']) else None,
            float(row['IUDBEDR']) if 'IUDBEDR' in row and pd.notna(row['IUDBEDR']) else None,
            float(row['US_GDP_YOY']) if 'US_GDP_YOY' in row and pd.notna(row['US_GDP_YOY']) else None,
            float(row['UK_GDP_YOY']) if 'UK_GDP_YOY' in row and pd.notna(row['UK_GDP_YOY']) else None,
        ))

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        # INSERT OR IGNORE: preserves the point-in-time value recorded on each date; late revisions must not overwrite historical training rows older than the restatement window.
        cursor.executemany('''
            INSERT OR IGNORE INTO macro_indicators (
                date, us_m2, us_jobless_claims, us_high_yield_spread, us_yield_curve,
                uk_m4, uk_corporate_spread, uk_cpi_inflation, uk_claimant_count,
                us_cpi_inflation, us_fed_funds_rate, us_real_yield_10y, uk_base_rate,
                us_nominal_gdp_yoy, uk_nominal_gdp_yoy
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', records)
        inserted = cursor.rowcount
        cursor.executemany("INSERT OR IGNORE INTO macro_publication_dates (indicator, published_on) VALUES (?, ?)", publication_dates)
        restate_from = (end_dt - timedelta(days=MACRO_INDICATORS_RESTATE_DAYS)).strftime("%Y-%m-%d")
        recent = [r for r in records if r[0] >= restate_from]
        # COALESCE: a series missing from this fetch leaves the stored value untouched.
        cursor.executemany(
            "UPDATE macro_indicators SET "
            + ", ".join(f"{col} = COALESCE(?, {col})" for col in _MACRO_INDICATOR_VALUE_COLUMNS)
            + " WHERE date = ?",
            [r[1:] + (r[0],) for r in recent],
        )
        # Policy rates are never revised, so a row stored before their columns existed takes the rate of its own date.
        rate_columns = [_MACRO_INDICATOR_VALUE_COLUMNS.index(col) + 1 for col in ("uk_base_rate", "us_fed_funds_rate")]
        cursor.executemany(
            "UPDATE macro_indicators SET uk_base_rate = COALESCE(uk_base_rate, ?), us_fed_funds_rate = COALESCE(us_fed_funds_rate, ?) "
            "WHERE date = ? AND (uk_base_rate IS NULL OR us_fed_funds_rate IS NULL)",
            [tuple(r[i] for i in rate_columns) + (r[0],) for r in records],
        )
        conn.commit()
        logger.info("Successfully bulk-inserted up to %s new Macro Regime historical days; restated %d day(s) from %s.", inserted, len(recent), restate_from)

        # CPI YoY never exceeds 20% in modern history; values > 20 are legacy raw-index artefacts, nullify them.
        cursor.execute("UPDATE macro_indicators SET us_cpi_inflation=NULL WHERE us_cpi_inflation > 20")

        # Every stored date from the first known figure on, not only this fetch's dates: the one-time relabel reads them all.
        known_cpi = merged_df['CPIAUCSL'].dropna() if 'CPIAUCSL' in merged_df.columns else pd.Series(dtype=float)
        if not known_cpi.empty:
            stored = cursor.execute("SELECT date FROM macro_indicators WHERE date >= ?", (known_cpi.index[0].strftime("%Y-%m-%d"),)).fetchall()
            cursor.executemany(
                "UPDATE macro_indicators SET us_cpi_inflation=? WHERE date=?",
                [(float(known_cpi.asof(pd.Timestamp(row[0]))), row[0]) for row in stored],
            )
            if cursor.execute("SELECT 1 FROM data_migrations WHERE name = ?", (CPI_SAME_MONTH_MIGRATION,)).fetchone() is None:
                from macro.regime_engine import recompute_macro_regime_labels
                relabelled = recompute_macro_regime_labels(cursor)
                cursor.execute("INSERT INTO data_migrations (name) VALUES (?)", (CPI_SAME_MONTH_MIGRATION,))
                logger.info("Recomputed %d Macro Regime label(s) from the corrected US CPI history.", relabelled)

        # LPMVWNM (superseded 2026-07) was a monthly growth-rate series miswritten into this billions-scale
        # column; any legacy value in that range is unmistakably wrong (real M4 is always > 1000bn), nullify it.
        cursor.execute("UPDATE macro_indicators SET uk_m4=NULL WHERE uk_m4 IS NOT NULL AND ABS(uk_m4) < 100")

        # Patch all rows in the current window with the correct billions-scale level.
        if 'LPMAUYN' in merged_df.columns:
            m4_patch = [
                (float(row['LPMAUYN']) / 1000 if pd.notna(row['LPMAUYN']) else None, dt.strftime("%Y-%m-%d"))
                for dt, row in merged_df.iterrows()
            ]
            cursor.executemany(
                "UPDATE macro_indicators SET uk_m4=? WHERE date=?",
                [(v, d) for v, d in m4_patch if v is not None],
            )

        # Rows inserted by earlier runs predate these columns, and a revised release must replace the older figure.
        for gdp_key, gdp_column in (('US_GDP_YOY', 'us_nominal_gdp_yoy'), ('UK_GDP_YOY', 'uk_nominal_gdp_yoy')):
            if gdp_key in merged_df.columns:
                cursor.executemany(
                    f"UPDATE macro_indicators SET {gdp_column}=? WHERE date=?",
                    [(float(v), dt.strftime("%Y-%m-%d")) for dt, v in merged_df[gdp_key].items() if pd.notna(v)],
                )
        conn.commit()
    except sqlite3.Error as e:
        logger.error("Database bulk insertion failed: %s", e)
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()

if __name__ == "__main__":
    init_db()
    logger.info("Initializing Master Macro Data Engine...")
    update_macro_indicators()
    logger.info("Macro Data Engine Execution Complete.")