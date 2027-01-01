"""Every figure the app takes from an outside source has one definition, and assets/figure_definitions.md says the same as data_sources/definitions.py."""
import re
from pathlib import Path

import pytest

from data_sources import check, figure_gaps, fundamentals, registry, statements
from data_sources.definitions import BY_KEY, FIGURES, FINVIZ, LSEDATA, YAHOO, Use, of_source
from data_sources.types import Dataset

DOCUMENT = (Path(__file__).resolve().parents[2] / "assets" / "figure_definitions.md").read_text()
# The dataset each order of sources is about; a new *_ORDER fails test_every_order_of_sources_is_known until it is added.
ORDERS = {"NEXT_EARNINGS_ORDER": Dataset.EARNINGS_DATES, "INSIDER_ORDER": Dataset.INSIDER_TX, "ANALYST_ACTIONS_ORDER": Dataset.ANALYST_ACTIONS,
          "FUNDAMENTALS_ORDER": Dataset.INFO, "PROFILE_ORDER": Dataset.PROFILE, "DAILY_BARS_ORDER": Dataset.DAILY_BARS, "STATEMENTS_ORDER": Dataset.STATEMENTS,
          "OPTIONS_ORDER": Dataset.OPTIONS_CHAIN}
# Datasets without a figure of their own: news is text, intraday bars are the daily bars' prices, and the macro calendar holds events.
WITHOUT_FIGURES = {Dataset.NEWS, Dataset.INTRADAY_BARS, Dataset.MACRO_EVENT}


def defined(source, dataset):
    return bool(of_source(source, dataset))


def table_rows(heading):
    """Cells of the rows of the table under a heading, backticks removed."""
    section = DOCUMENT.split(f"\n{heading}\n", 1)[1]
    section = re.split(r"\n## |\n### ", section, maxsplit=1)[0]
    rows = [[cell.strip().replace("`", "") for cell in line.strip().strip("|").split(" | ")] for line in section.splitlines() if line.startswith("|")]
    return rows[2:]


def percent(value):
    return f"{value * 100:.1f}%"


class TestEveryFigureInUseIsDefined:
    def test_every_order_of_sources_is_known(self):
        assert {name for name in vars(registry) if name.endswith("_ORDER")} == set(ORDERS)

    @pytest.mark.parametrize("name", ORDERS)
    def test_every_source_of_an_order_has_figures(self, name):
        sources = {source for order in getattr(registry, name).values() for source in order}
        assert not [source for source in sources if not defined(source, ORDERS[name])]

    def test_every_route_has_figures(self):
        routes = {**registry.ROUTES, **{key: registry.ROUTES.get(key, ()) + sources for key, sources in registry.BACKGROUND_FALLBACKS.items()}}
        assert not [(dataset, source) for (dataset, _), sources in routes.items() for source in sources
                    if dataset not in WITHOUT_FIGURES and not defined(source, dataset)]

    def test_every_dataset_has_figures(self):
        assert set(Dataset) - {figure.dataset for figure in FIGURES} == WITHOUT_FIGURES

    def test_every_stored_fundamental_column(self):
        assert set(fundamentals.yahoo_columns("ZZA", {}, None, "USD")) <= set(BY_KEY)
        for field in (*fundamentals.GAP_FIELDS, *fundamentals.WHOLE_DUMP_FIELDS):
            assert field in BY_KEY and BY_KEY[field].sources[FINVIZ].use is not Use.NEVER, field

    def test_every_statement_line(self):
        lines = {label: field for _, labels in statements._LINES.values() for field, label in labels.items()}
        assert {f.key: f.sources[LSEDATA].field for f in of_source(LSEDATA, Dataset.STATEMENTS)} == lines | {"Ordinary Shares Number": "weightedAverageShsOut"}

    def test_every_checked_figure_has_a_recorded_gap(self):
        assert [f.key for f in of_source(FINVIZ) if (rule := f.sources[FINVIZ]).check and rule.check.tolerance is not None and not rule.gap] == []


def test_keys_are_unique_and_names_are_the_apps():
    assert len(BY_KEY) == len(FIGURES)
    assert set(check.FIELD_LABELS.values()) <= {figure.name for figure in FIGURES}


class TestDocumentSaysTheSame:
    def test_every_figure_has_one_row(self):
        rows = [row for heading in re.findall(r"\n(### 3\.\d+ .*)", DOCUMENT) for row in table_rows(heading)]
        assert {row[0]: (row[1], row[3], row[4]) for row in rows} == {f.key: (f.name, f.unit, f.period) for f in FIGURES}
        assert len(rows) == len(FIGURES)

    def test_every_source_field_is_named(self):
        rows = {row[0]: row for heading in re.findall(r"\n(### 3\.\d+ .*)", DOCUMENT) for row in table_rows(heading)}
        for figure in FIGURES:
            for column, source in ((6, YAHOO), (7, FINVIZ), (8, LSEDATA)):
                cell = rows[figure.key][column]
                rule = figure.sources.get(source)
                assert cell == (f"{rule.field}; {rule.use.value}" if rule else "-"), (figure.key, source)

    def test_recorded_gaps(self):
        rows = {(row[0], row[1]): row[2:6] for row in table_rows("### 4.1 Finviz and LSE Data against Yahoo")}
        names = {FINVIZ: "Finviz", LSEDATA: "LSE Data"}
        recorded = {}
        for figure in FIGURES:
            for source, rule in figure.sources.items():
                if rule.gap:
                    lender = rule.lender_gap
                    recorded[figure.name, names[source]] = [percent(rule.gap.median), percent(rule.gap.p90), *([percent(lender.median), percent(lender.p90)] if lender else ["-", "-"])]
        assert rows == recorded

    def test_recorded_statement_agreement(self):
        rows = {row[0]: row[1:3] for row in table_rows("### 4.2 LSE Data's annual statements against Yahoo's")}
        assert rows == {f.name: [f"{a.us:.0%}", "-" if a.uk is None else f"{a.uk:.0%}"] for f in of_source(LSEDATA, Dataset.STATEMENTS) for a in [f.sources[LSEDATA].agreement]}

    def test_recorded_formula_shares(self):
        rows = {row[0]: row[1] for row in table_rows("### 4.3 Yahoo's figures against Yahoo's own statements")}
        assert rows == {BY_KEY[key].name: "formula unknown" if share is None else f"{share:.0%}" for key, share in figure_gaps.YAHOO_FORMULAS.items()}
