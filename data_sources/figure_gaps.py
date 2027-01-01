"""Measures again, on stored data only, how far each figure lies from its definition: finviz's figures as they are and as the app would convert them against Yahoo's, LSE Data's annual statements against Yahoo's, and Yahoo's own figures against its annual statements. Run at the end of Weekly US Fundamentals; the recorded gaps are in data_sources/definitions.py."""
import json
import logging
import math
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional

from config import FORENSIC_DIR, FUNDAMENTALS_DIR
from constants import FUNDAMENTALS_SWEEP_MAX_AGE_DAYS, FUNDAMENTALS_SWEEP_PAIRS_READ
from data_sources import definitions, statements
from data_sources.check import FINVIZ_FIELDS, NOT_COMPARED, UK_CLOSE, YAHOO_ZERO_NOT_COMPARED, FieldCheck, finite_number, verdict
from data_sources.definitions import FINVIZ, LSEDATA, YAHOO, Gap
from data_sources.registry import market_of
from data_sources.types import Dataset, Market
from data_sources.yahoo_equivalents import FINANCIAL_SECTOR, QUARTER_MATCH_DAYS, accounts_agree, to_yahoo_definitions
from db import figure_gaps as store
from db.data_source_stores import paired_sweep_tickers, sweep_history
from helpers.fundamentals_helpers import with_total_revenue, yahoo_sector_name
from utils import epoch_to_iso_date

logger = logging.getLogger(__name__)

MIN_COMPANIES = {"companies": 30, "lenders": 20}
MIN_STATEMENT_PAIRS = 30
MAX_SHARE_BEYOND = 1 / 3        # one company in ten lies beyond the recorded 90th percentile; a third means that the source changed
MAX_AGREEMENT_LOSS = 0.15
MAX_REJECTED = 0.5              # paired companies whose two sources are not on the same accounts
MIN_CHANGED = 10
WITHIN = 0.01
PLAIN, CONVERTED, NIGHTLY, STATEMENT = "as it is", "converted", "in the Data Source Check", "annual statements"
# Share of companies whose Yahoo figure lies within 1% of the formula in assets/figure_definitions.md, on 20 to 30 large companies; None where Yahoo's formula is unknown.
YAHOO_FORMULAS = {"operating_cash_flow": 0.83, "profit_margin": 0.92, "roe": 0.90, "debt_to_equity": 0.57, "current_ratio": 0.80, "free_cash_flow": None}
_PAIR_CHECKS = tuple(c for c in FINVIZ_FIELDS if c.tolerance is not None and c.field != "price")  # the pair's two prices are of different days


class Measured(NamedTuple):
    figure: str
    source: str
    version: str
    companies: str  # which companies: "companies" outside finance, "lenders", "US", "UK"
    n: int
    typical: Optional[float]  # median relative difference; for statements the share within 1%
    p90: Optional[float]
    over: bool  # further from Yahoo's than recorded


def _each(companies: Iterable, read: Callable, what: str) -> Iterator:
    """read(company) of each, None left out; stored data of an unexpected shape costs that company only. ValueError when it is most of them: then the format changed, and an empty measurement would look like a good one."""
    damaged, seen = [], 0
    for company in companies:
        seen += 1
        try:
            found = read(company)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as e:
            damaged.append(f"{getattr(company, 'stem', company)} ({type(e).__name__})")
            continue
        if found is not None:
            yield found
    if damaged:
        logger.warning("Figure gaps: %s of %d companies left out as unreadable: %s", what, len(damaged), ", ".join(damaged[:10]))
    if len(damaged) >= MIN_COMPANIES["companies"] and len(damaged) > seen / 2:
        raise ValueError(f"{what} of {len(damaged)} of {seen} companies could not be read")


def _distance(check: FieldCheck, value: Any, theirs: Any) -> Optional[float]:
    """Relative difference, 0 inside the check's absolute floor; None when one side is missing."""
    result, relative = verdict(check, value, theirs)
    if result == NOT_COMPARED:
        return None
    if abs(value - theirs) <= check.floor:
        return 0.0
    return math.inf if relative is None else relative


def _distances(payload: dict, yahoo: dict, checks: tuple) -> dict:
    """{figure: distance} of one stored pair; figures that move with the price are compared at Yahoo's price."""
    price, theirs = finite_number(payload.get("Price")), finite_number(yahoo.get("price"))
    scale = theirs / price if price and theirs else None
    found = {}
    for check in checks:
        value, reference = finite_number(payload.get(check.label)), finite_number(yahoo.get(check.field))
        if check.field in YAHOO_ZERO_NOT_COMPARED and reference == 0 and value:
            continue
        if value is not None and check.convert is not None:
            value = check.convert(value)
        if value is not None and check.scaled:
            value = None if scale is None else value * scale
        distance = _distance(check, value, reference)
        if distance is not None:
            found[check.field] = distance
    return found


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days


def _held_out(rows: list[dict]) -> Optional[dict]:
    """What the app would show for the newest pair had Yahoo stopped answering a quarter earlier: the recalculation may learn only from pairs of earlier quarters, since the lease amount and the choice of version come from Yahoo's own figures. None until such pairs exist, or when the stored statement is of another quarter."""
    newest = rows[0]
    quarter = newest["yahoo"].get("mostRecentQuarter")
    if quarter is None:
        return None
    earlier = [r for r in rows[1:] if (q := r["yahoo"].get("mostRecentQuarter")) and _days(quarter, q) > QUARTER_MATCH_DAYS]
    if not earlier:
        return None
    statement = next((r["statement"] for r in rows if r["statement"] and _days(newest["swept_on"], r["swept_on"]) <= FUNDAMENTALS_SWEEP_MAX_AGE_DAYS), None)
    if statement and (not statement["balance"] or abs(_days(statement["balance"][0]["period_end"], quarter)) > QUARTER_MATCH_DAYS):
        return None
    return to_yahoo_definitions(newest["payload"], statement, earlier[:FUNDAMENTALS_SWEEP_PAIRS_READ], newest["yahoo"].get("sector"))


def _quantile(values: list, share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _stored(value: float) -> Optional[float]:
    return value if math.isfinite(value) else None


def _pair_distances(ticker: str) -> Optional[tuple[Optional[str], dict, dict]]:
    """(group, distances of finviz's figures as they are, distances of the held-out conversion) of a company's newest pair; group None when its two sources are on different accounts, None when its accounts cannot be compared."""
    rows = sweep_history(ticker)
    newest = rows[0]
    agreed = accounts_agree(newest)
    if agreed is None:
        return None
    if not agreed:
        return None, {}, {}
    payload = _held_out(rows)
    return ("lenders" if yahoo_sector_name(newest["yahoo"].get("sector")) == FINANCIAL_SECTOR else "companies",
            _distances(newest["payload"], newest["yahoo"], _PAIR_CHECKS), {} if payload is None else _distances(payload, newest["yahoo"], _PAIR_CHECKS))


def _finviz_gaps() -> tuple[list[Measured], int, int]:
    """(measurements, companies with a usable pair, pairs on different accounts)."""
    plain: dict = defaultdict(list)
    converted: dict = defaultdict(list)
    usable = rejected = 0
    for group, before, after in _each(paired_sweep_tickers(FUNDAMENTALS_SWEEP_MAX_AGE_DAYS), _pair_distances, "stored pairs"):
        if group is None:
            rejected += 1
            continue
        usable += 1
        for figure, distance in before.items():
            plain[figure, group].append(distance)
        for figure, distance in after.items():
            converted[figure, group].append((distance, before.get(figure)))
    found = []
    for (figure, group), distances in sorted(plain.items()):
        rule = definitions.BY_KEY[figure].sources[FINVIZ]
        found.append(_gap_row(figure, FINVIZ, PLAIN, group, distances, rule.gap if group == "companies" else rule.lender_gap))
    for (figure, group), pairs in sorted(converted.items()):
        changed = [(now, was) for now, was in pairs if was is not None and now != was]
        worse = sum(now > was for now, was in changed)
        over = len(pairs) >= MIN_COMPANIES[group] and len(changed) >= MIN_CHANGED and worse > len(changed) / 2
        distances = [now for now, _ in pairs]
        found.append(Measured(figure, FINVIZ, CONVERTED, group, len(pairs), _stored(median(distances)), _stored(_quantile(distances, 0.9)), over))
    return found, usable, rejected


def _gap_row(figure: str, source: str, version: str, group: str, distances: list, recorded: Optional[Gap]) -> Measured:
    over = False
    if recorded and len(distances) >= MIN_COMPANIES[group]:
        limit = max(recorded.p90, definitions.BY_KEY[figure].sources[source].check.tolerance)
        over = sum(d > limit for d in distances) > MAX_SHARE_BEYOND * len(distances)
    return Measured(figure, source, version, group, len(distances), _stored(median(distances)), _stored(_quantile(distances, 0.9)), over)


def _nightly_gaps(measured: set) -> list[Measured]:
    """The figures the weekly pairs do not hold, from the newest finished Data Source Check run; lenders are not told apart there."""
    distances: dict = defaultdict(list)
    for row in store.newest_check_values():
        figure = "price" if row["field"] == UK_CLOSE.field else row["field"]
        rule = definitions.BY_KEY[figure].sources.get(row["source"])
        if (figure, row["source"]) in measured or rule is None or rule.check is None or rule.check.tolerance is None:
            continue
        distance = _distance(FieldCheck(figure, rule.field, rule.check.tolerance, rule.check.floor), finite_number(row["value"]), finite_number(row["yahoo_value"]))
        if distance is not None:
            distances[figure, row["source"]].append(distance)
    return [_gap_row(figure, source, NIGHTLY, "companies", found, definitions.BY_KEY[figure].sources[source].gap)
            for (figure, source), found in sorted(distances.items())]


def _year(periods: dict, end: str) -> dict:
    """The fiscal year that ends on end, give or take a few days (52/53-week years)."""
    return next((items or {} for period, items in periods.items() if abs(_days(period, end)) <= QUARTER_MATCH_DAYS), {})


def _share_row(figure: str, source: str, version: str, group: str, hits: list, recorded: Optional[float]) -> Measured:
    share = sum(hits) / len(hits)
    over = recorded is not None and len(hits) >= MIN_STATEMENT_PAIRS and share < recorded - MAX_AGREEMENT_LOSS
    return Measured(figure, source, version, group, len(hits), share, None, over)


def _statement_gaps(yahoo_files: dict) -> list[Measured]:
    """LSE Data's annual statements against Yahoo's, line by line over the fiscal years both report. Yahoo's revenue of a lender is net of interest cost and LSE Data's is not, and the app never uses LSE Data's statements for financial companies."""
    hits: dict = defaultdict(list)
    lines = {f.key: f.sources[LSEDATA].agreement for f in definitions.of_source(LSEDATA, Dataset.STATEMENTS)}

    def compared(ticker: str) -> Optional[list[tuple]]:
        ours, theirs = statements.load(ticker), yahoo_files[ticker]
        if not ours:
            return None
        group, found = "UK" if market_of(ticker) is Market.UK else "US", []
        for section in ("balance_sheet", "financials", "cashflow"):
            for end, items in (ours.get(section) or {}).items():
                year = _year(theirs.get(section) or {}, end)
                for line, value in (items or {}).items():
                    value, reference = finite_number(value), finite_number(year.get(line))
                    if line in lines and value is not None and reference:
                        found.append(((line, group), abs(value - reference) <= WITHIN * abs(reference)))
        return found

    for found in _each(yahoo_files, compared, "LSE Data statements"):
        for key, hit in found:
            hits[key].append(hit)
    return [_share_row(line, LSEDATA, STATEMENT, group, found, lines[line].us if group == "US" else lines[line].uk)
            for (line, group), found in sorted(hits.items())]


def _sum(items: dict, *names: str) -> Optional[float]:
    values = [finite_number(items.get(name)) for name in names]
    return None if None in values else sum(values)


def _over(top: Optional[float], bottom: Optional[float]) -> Optional[float]:
    return top / bottom if top is not None and bottom else None


def _by_formula(balance: dict, before: dict, income: dict, cash: dict) -> dict:
    """Yahoo's figures rebuilt from its own annual statements, in Yahoo's units, by the formulas of assets/figure_definitions.md."""
    equity, equity_before = (finite_number(b.get("Total Equity Gross Minority Interest")) for b in (balance, before))
    average = None if None in (equity, equity_before) else (equity + equity_before) / 2
    debt = _over(finite_number(balance.get("Total Debt")), equity)
    earned = finite_number(income.get("Net Income Including Noncontrolling Interests"))
    revenue = finite_number(income.get("Total Revenue"))
    return {
        "operatingCashflow": finite_number(cash.get("Operating Cash Flow")),
        "freeCashflow": _sum(cash, "Operating Cash Flow", "Capital Expenditure"),
        "profitMargins": _over(finite_number(income.get("Net Income Common Stockholders")), revenue),
        "returnOnEquity": _over(earned, average),
        "debtToEquity": None if debt is None else debt * 100,
        "currentRatio": _over(finite_number(balance.get("Current Assets")), finite_number(balance.get("Current Liabilities"))),
    }


def _yahoo_gaps(yahoo_files: dict) -> list[Measured]:
    """Yahoo's figures against its own annual statements, for companies whose newest quarter is the end of their fiscal year (the last 12 months are that year then)."""
    hits: dict = defaultdict(list)

    def compared(ticker: str) -> Optional[list[tuple]]:
        theirs = yahoo_files[ticker]
        info = theirs["info"]
        end = epoch_to_iso_date(info.get("lastFiscalYearEnd"))
        if end is None or end != epoch_to_iso_date(info.get("mostRecentQuarter")):
            return None
        year_before = f"{int(end[:4]) - 1}{end[4:]}".replace("-02-29", "-02-28")
        balance = theirs.get("balance_sheet") or {}
        rebuilt = _by_formula(_year(balance, end), _year(balance, year_before), _year(theirs.get("financials") or {}, end), _year(theirs.get("cashflow") or {}, end))
        found = []
        for figure in YAHOO_FORMULAS:
            field = definitions.BY_KEY[figure].sources[YAHOO].field
            stated, value = finite_number(info.get(field)), rebuilt[field]
            if stated and value is not None:
                found.append((figure, abs(value - stated) <= WITHIN * abs(stated)))
        return found

    for found in _each(yahoo_files, compared, "Yahoo statements"):
        for figure, hit in found:
            hits[figure].append(hit)
    return [_share_row(figure, YAHOO, STATEMENT, "companies", found, YAHOO_FORMULAS[figure]) for figure, found in sorted(hits.items())]


def _yahoo_statement_file(path: Path) -> Optional[tuple[str, dict]]:
    info_path = FUNDAMENTALS_DIR / path.name
    info = json.loads(info_path.read_text()) if info_path.exists() else {}
    if info.get("sector") in (None, FINANCIAL_SECTOR):
        return None
    data = json.loads(path.read_text())
    return path.stem, {**data, "info": info, "financials": with_total_revenue(data.get("financials") or {})}


def _yahoo_statement_files() -> dict:
    """{ticker: Yahoo's stored annual statements, its .info under "info"} of companies outside finance; a revenue line Yahoo omits is rebuilt from Yahoo's own lines only, never from LSE Data, which is compared with it."""
    return dict(_each(sorted(FORENSIC_DIR.glob("*.json")), _yahoo_statement_file, "Yahoo files"))


def measure(measured_on: Optional[str] = None) -> dict:
    """Measures and stores every figure's gap; {figures, new_over (texts of the figures further apart than recorded and not already so at the last measurement), pairs, rejected, held_out (companies the conversion could be tested on)}."""
    measured_on = measured_on or datetime.now(timezone.utc).date().isoformat()
    previous = store.over_at_last_measurement(measured_on)
    finviz_rows, usable, rejected = _finviz_gaps()
    files = _yahoo_statement_files()
    rows = finviz_rows + _nightly_gaps({(row.figure, row.source) for row in finviz_rows}) + _statement_gaps(files) + _yahoo_gaps(files)
    store.save(measured_on, [tuple(row) for row in rows])
    new = [row for row in rows if row.over and (row.figure, row.source, row.version, row.companies) not in previous]
    return {
        "figures": len({(row.figure, row.source) for row in rows}), "pairs": usable, "rejected": rejected,
        "held_out": max((row.n for row in rows if row.version == CONVERTED), default=0),
        "new_over": [f"{definitions.BY_KEY[row.figure].name} ({_SOURCE_NAMES[row.source]} {row.version}, {row.companies})" for row in new],
    }


_SOURCE_NAMES = {FINVIZ: "Finviz", LSEDATA: "LSE Data", YAHOO: "Yahoo"}


def trouble(result: dict) -> bool:
    return bool(result["new_over"]) or _mostly_rejected(result)


def _mostly_rejected(result: dict) -> bool:
    compared = result["pairs"] + result["rejected"]
    return compared >= MIN_COMPANIES["companies"] and result["rejected"] > MAX_REJECTED * compared


def summary(result: dict) -> str:
    text = f"Definitions checked for {result['figures']} figures on {result['pairs']} companies"
    text += f"; further from Yahoo than recorded: {', '.join(result['new_over'])}" if result["new_over"] else "; none newly further from Yahoo than recorded"
    if _mostly_rejected(result):
        text += f"; {result['rejected']} companies could not be compared because the two sources disagree on book value or net income"
    return text + "."
