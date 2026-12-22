"""LSE Data's annual statements as files in the shape of universe.forensic_engine's Yahoo statement files (Yahoo line labels, one entry per fiscal year): fetched only by the Data Source Collector, read by the Forensic scores when Yahoo has none and by the Reverse DCF's long-term view."""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config import LSEDATA_STATEMENTS_DIR
from constants import DATA_SOURCE_STATEMENTS_REFRESH_DAYS
from data_sources import lsedata
from data_sources.registry import STATEMENTS_ORDER, market_of
from db import data_sources as store
from utils import safe_ticker_filename, write_text_atomic

logger = logging.getLogger(__name__)

SOURCE = lsedata.SOURCE

# Vendor report type -> (statement file section, {vendor field: Yahoo line label}). Its accountsReceivables is left out: a company's receivables can move between that field and others from one year to the next, which the Beneish score reads as a jump.
_LINES = {
    "balance": ("balance_sheet", {
        "totalAssets": "Total Assets", "totalCurrentAssets": "Current Assets", "totalCurrentLiabilities": "Current Liabilities",
        "totalLiabilities": "Total Liabilities Net Minority Interest", "totalStockholdersEquity": "Common Stock Equity",
        "retainedEarnings": "Retained Earnings", "longTermDebt": "Long Term Debt",
        "netReceivables": "Receivables", "propertyPlantEquipmentNet": "Net PPE",
    }),
    "income": ("financials", {
        "revenue": "Total Revenue", "grossProfit": "Gross Profit", "netIncome": "Net Income", "ebit": "EBIT",
        "operatingIncome": "Operating Income", "sellingGeneralAndAdministrativeExpenses": "Selling General And Administration",
    }),
    "cashflow": ("cashflow", {
        "operatingCashFlow": "Operating Cash Flow", "freeCashFlow": "Free Cash Flow", "capitalExpenditure": "Capital Expenditure",
        "depreciationAndAmortization": "Depreciation And Amortization",
    }),
}


def _value(report: dict, field: str) -> Optional[float]:
    """The vendor writes 0 for a line it does not have (a preliminary filing's capital expenditure, EBIT or debt), so 0 is missing."""
    value = report["data"].get(field)
    return float(value) if isinstance(value, (int, float)) and value else None


def _fiscal_years(reports: list[dict]) -> dict:
    """{fiscal year: (period end, {report type: report})}: the vendor lists some years twice a few days apart (52/53-week years), and the two can differ, so one period end is taken per year: the one most statements share, then the fuller one."""
    grouped: dict = {}
    for report in reports:
        if report["report_type"] in _LINES and report["date"] and report["fiscal_year"] and isinstance(report["data"], dict):
            grouped.setdefault(str(report["fiscal_year"]), {}).setdefault(report["date"][:10], {})[report["report_type"]] = report
    years = {}
    for year, by_date in grouped.items():
        period = max(by_date, key=lambda d: (len(by_date[d]), sum(1 for r in by_date[d].values() for v in r["data"].values() if v), d))
        years[year] = (period, by_date[period])
    return years


def annual_payload(ticker: str, reports: list[dict], now: datetime) -> dict:
    """financial_reports rows as a statements file; `currency` is the newest year's reporting currency, and years reported in another one are left out."""
    years = _fiscal_years(reports)
    payload: dict = {
        "ticker": ticker, "source": SOURCE, "fetched_utc": store.utc_stamp(now), "currency": None,
        **{section: {} for section, _ in _LINES.values()},
    }
    if not years:
        return payload

    def currency_of(by_type: dict) -> Optional[str]:
        return next((r["reported_currency"] for r in by_type.values() if r["reported_currency"]), None)

    payload["currency"] = currency_of(years[max(years)][1])
    kept = {period: by_type for period, by_type in years.values() if currency_of(by_type) == payload["currency"]}
    for period in sorted(kept, reverse=True):
        for report_type, report in kept[period].items():
            section, lines = _LINES[report_type]
            payload[section][period] = {label: _value(report, field) for field, label in lines.items()}
        # The vendor's balance sheet has no share count; the year's average shares stand in for the year-end count Yahoo gives.
        if period in payload["balance_sheet"] and "income" in kept[period]:
            payload["balance_sheet"][period]["Ordinary Shares Number"] = _value(kept[period]["income"], "weightedAverageShsOut")
    cashflow = payload["cashflow"].values()
    if any(items["Capital Expenditure"] is not None for items in cashflow):
        for items in cashflow:
            # Without its capital expenditure a year's vendor free cash flow is just the operating cash flow.
            if items["Capital Expenditure"] is None:
                items["Free Cash Flow"] = None
    return payload


def _path(ticker: str) -> Optional[Path]:
    safe = safe_ticker_filename(ticker)
    return LSEDATA_STATEMENTS_DIR / f"{safe}.json" if safe else None


def in_use() -> bool:
    return bool(lsedata.limits()["enabled"])


def load(ticker: str) -> Optional[dict]:
    """The stored LSE Data statements; None while LSE Data is switched off, for a market it does not serve, or when it has none."""
    path = _path(ticker)
    if path is None or SOURCE not in STATEMENTS_ORDER[market_of(ticker)] or not in_use() or not path.exists():
        return None
    data = json.loads(path.read_text())
    return data if data["balance_sheet"] else None


def collection_due(ticker: str, now: datetime) -> bool:
    path = _path(ticker)
    if path is None or SOURCE not in STATEMENTS_ORDER[market_of(ticker)]:
        return False
    try:
        age_days = (now.timestamp() - path.stat().st_mtime) / 86400
    except OSError:
        return True
    return age_days >= DATA_SOURCE_STATEMENTS_REFRESH_DAYS


def collect(ticker: str, now: Optional[datetime] = None) -> Optional[int]:
    """Fetches and stores one ticker's statements (job threads only: the call is paced); the fiscal years stored, or None when the call failed. An empty answer is stored only where there is no file, so known years are never lost."""
    now = now or datetime.now(timezone.utc)
    reports = lsedata.ADAPTER.statements(ticker, period="FY")
    if reports is None:
        return None
    payload = annual_payload(ticker, reports, now)
    path = _path(ticker)
    years = len(payload["balance_sheet"])
    if years or not path.exists():
        LSEDATA_STATEMENTS_DIR.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(payload))
    return years
