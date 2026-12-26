"""
helpers/table_columns_helpers.py is the single source of truth for every optional column
offered by the Portfolio/Watchlist column picker. These tests guard the structural
invariants the templates and column_picker.js rely on (unique keys, stable index
ordering) plus the per-fmt-type formatting logic.
"""


import re
from pathlib import Path

import pytest

from helpers import table_columns_helpers as tch


# ── Registry structure ───────────────────────────────────────────────────────

@pytest.mark.config
def test_optional_columns_have_required_fields():
    required = {"key", "label", "category", "pages", "fmt"}
    for col in tch.OPTIONAL_COLUMNS:
        missing = required - col.keys()
        assert not missing, f"{col.get('key')} missing fields: {missing}"
        assert set(col["pages"]) <= {"portfolio", "watchlist"}


@pytest.mark.config
def test_optional_columns_keys_are_unique():
    keys = [c["key"] for c in tch.OPTIONAL_COLUMNS]
    assert len(keys) == len(set(keys)), "duplicate key in OPTIONAL_COLUMNS"


@pytest.mark.config
@pytest.mark.parametrize("core_columns", [tch.PORTFOLIO_CORE_COLUMNS, tch.WATCHLIST_CORE_COLUMNS])
def test_core_columns_have_a_known_fmt(core_columns):
    """static/js/advanced_filter.js maps fmt -> operator family (numeric/text/date/bool);
    every core column needs one even though _format_value() never touches this list."""
    known_fmts = {
        "pct_from_fraction", "pp_from_fraction", "pct_raw", "ratio2", "price", "price_raw",
        "money_quote", "money_reported", "money_base", "volume", "date", "text", "bool01", "int",
    }
    for col in core_columns:
        assert "fmt" in col, f"{col['key']} missing fmt"
        assert col["fmt"] in known_fmts, f"{col['key']} has unknown fmt {col['fmt']!r}"


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_every_column_fmt_is_known_to_the_advanced_filter(page):
    """A fmt missing from FMT_FAMILY leaves that column without filter operators."""
    script = (Path(__file__).resolve().parents[2] / "static/js/advanced_filter.js").read_text()
    families = re.search(r"var FMT_FAMILY = \{(.*?)\};", script, re.S).group(1)
    known = set(re.findall(r"(\w+):", families))
    unknown = {c["key"]: c["fmt"] for c in tch.all_columns_for_page(page) if c.get("fmt") and c["fmt"] not in known}
    assert not unknown


@pytest.mark.config
def test_format_value_money_takes_the_currency_of_its_kind():
    assert tch._format_value(2.5e9, "money_quote", "GBp", "USD") == (2.5e9, "£2.50B")
    assert tch._format_value(-3e8, "money_reported", "GBp", "USD") == (-3e8, "-$300.0M")
    assert tch._format_value(3e8, "money_reported", "GBp", None) == (3e8, "300.0M")


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_all_columns_for_page_has_no_duplicate_keys(page):
    all_cols = tch.all_columns_for_page(page)
    keys = [c["key"] for c in all_cols]
    assert len(keys) == len(set(keys)), f"duplicate column key on {page}: {keys}"


@pytest.mark.config
def test_ticker_is_the_only_pinned_column_on_both_pages():
    for page in ("portfolio", "watchlist"):
        pinned = [c["key"] for c in tch.all_columns_for_page(page) if c.get("pinned")]
        assert pinned == ["ticker"]


@pytest.mark.config
def test_all_columns_for_page_tags_core_and_optional_type():
    all_cols = tch.all_columns_for_page("portfolio")
    core_count = len(tch.PORTFOLIO_CORE_COLUMNS)
    assert all(c["type"] == "core" for c in all_cols[:core_count])
    assert all(c["type"] == "optional" for c in all_cols[core_count:])


@pytest.mark.config
def test_portfolio_only_and_watchlist_only_columns_scoped_correctly():
    portfolio_keys = {c["key"] for c in tch.columns_for_page("portfolio")}
    watchlist_keys = {c["key"] for c in tch.columns_for_page("watchlist")}
    # Parity-gap columns must only appear on the page that was missing them.
    for key in ("target_price", "piotroski_f_score", "altman_z_score", "beneish_m_score", "low_target", "high_target"):
        assert key in portfolio_keys
        assert key not in watchlist_keys
    assert "vp_exit_zone" in watchlist_keys
    assert "vp_exit_zone" not in portfolio_keys


# ── Formatting ────────────────────────────────────────────────────────────────

@pytest.mark.config
def test_format_value_pct_from_fraction():
    sort, display = tch._format_value(0.153, "pct_from_fraction", None)
    assert sort == pytest.approx(0.153)
    assert display == "15.30%"


@pytest.mark.config
def test_format_value_pct_raw_no_multiply():
    sort, display = tch._format_value(30.0, "pct_raw", None)
    assert sort == pytest.approx(30.0)
    assert display == "30.0%"


@pytest.mark.config
def test_format_value_ratio2():
    _, display = tch._format_value(1.23456, "ratio2", None)
    assert display == "1.23"


@pytest.mark.config
def test_format_value_price_applies_gbp_halving_and_symbol():
    _, display = tch._format_value(543.2, "price", "GBp")
    assert display == "£5.43"


@pytest.mark.config
def test_format_value_price_usd_no_halving():
    _, display = tch._format_value(150.5, "price", "USD")
    assert display == "$150.50"


@pytest.mark.config
def test_format_value_bool01():
    assert tch._format_value(1, "bool01", None)[1] == "Yes"
    assert tch._format_value(0, "bool01", None)[1] == "No"


@pytest.mark.config
def test_format_value_date_unknown_becomes_placeholder():
    sort, display = tch._format_value("Unknown", "date", None)
    assert sort == "9999-12-31"
    assert display == "N/A"


@pytest.mark.config
def test_format_value_missing_returns_placeholder():
    for fmt in ("ratio2", "pct_from_fraction", "price", "money_quote", "money_reported", "volume", "int"):
        sort, display = tch._format_value(None, fmt, None)
        assert display == "N/A"


@pytest.mark.config
@pytest.mark.parametrize("base, shown", [("GBP", "£543.20"), ("USD", "$543.20")])
def test_format_value_money_base_ignores_the_row_currency(monkeypatch, base, shown):
    monkeypatch.setattr(tch, "BASE_CURRENCY", base)
    assert tch._format_value(543.2, "money_base", "GBp") == (543.2, shown)


# ── build_optional_column_cells ─────────────────────────────────────────────

@pytest.mark.config
def test_build_optional_column_cells_matches_columns_for_page_order():
    row = {"currency": "USD"}
    cells = tch.build_optional_column_cells(row, "portfolio")
    expected_keys = [c["key"] for c in tch.columns_for_page("portfolio")]
    assert [c["key"] for c in cells] == expected_keys


@pytest.mark.config
@pytest.mark.parametrize("value, na_reason, note", [(None, "why not", None), (0, None, "which limit")])
def test_sizing_cells_carry_the_reason_when_empty_and_the_note_when_filled(value, na_reason, note):
    row = {"currency": "USD", "sizing_na_reason": "why not", "sizing_note": "which limit",
           **dict.fromkeys(tch.SIZING_KEYS, value)}
    cells = {c["key"]: c for c in tch.build_optional_column_cells(row, "portfolio")}
    for key in tch.SIZING_KEYS:
        assert (cells[key]["na_reason"], cells[key]["note"]) == (na_reason, note), key
    assert cells["trailing_pe"]["na_reason"] is None and cells["trailing_pe"]["note"] is None


@pytest.mark.config
def test_deferred_column_keys_are_all_the_hidden_columns():
    columns = tch.columns_for_page("watchlist")
    deferred = tch.deferred_column_keys("watchlist", {"shown_optional_columns": ["trailing_pe", "shares"]})
    assert deferred == {c["key"] for c in columns} - {"trailing_pe", "shares"}
    assert "position_value" in deferred


@pytest.mark.config
def test_build_optional_column_cells_sends_deferred_keys_without_values():
    row = {"currency": "USD", "trailing_pe": 18.5, "roe": 0.2}
    full = tch.build_optional_column_cells(row, "watchlist")
    cells = tch.build_optional_column_cells(row, "watchlist", deferred=frozenset({"roe"}))
    assert cells == [{"key": "roe", "deferred": True} if c["key"] == "roe" else c for c in full]


# ── resolve_column_prefs ────────────────────────────────────────────────────

@pytest.mark.config
def test_resolve_column_prefs_defaults_to_empty_lists():
    prefs = tch.resolve_column_prefs({}, "portfolio")
    assert prefs == {"hidden_core_columns": [], "shown_optional_columns": [],
                     "column_order": [c["key"] for c in tch.all_columns_for_page("portfolio")]}


@pytest.mark.config
def test_resolve_column_prefs_reads_scoped_keys():
    config_data = {"UI_PREFERENCES": {
        "WATCHLIST_HIDDEN_CORE_COLUMNS": ["sentiment"],
        "WATCHLIST_SHOWN_OPTIONAL_COLUMNS": ["beta"],
        "PORTFOLIO_HIDDEN_CORE_COLUMNS": ["score"],
    }}
    assert tch.resolve_column_prefs(config_data, "watchlist") == {
        "hidden_core_columns": ["sentiment"], "shown_optional_columns": ["beta"],
        "column_order": [c["key"] for c in tch.all_columns_for_page("watchlist")],
    }
    assert tch.resolve_column_prefs(config_data, "portfolio") == {
        "hidden_core_columns": ["score"], "shown_optional_columns": [],
        "column_order": [c["key"] for c in tch.all_columns_for_page("portfolio")],
    }


# ── Stage-2 fields (X-ray / Earnings Volatility) ────────────────────────────

@pytest.mark.config
def test_xray_and_earnings_vol_columns_present_on_both_pages():
    keys = {c["key"] for c in tch.OPTIONAL_COLUMNS}
    for key in ("xray_beta", "xray_annualized_vol", "xray_dividend_yield", "earnings_implied_move"):
        assert key in keys
        col = next(c for c in tch.OPTIONAL_COLUMNS if c["key"] == key)
        assert col["pages"] == tch._BOTH


@pytest.mark.config
def test_xray_dividend_yield_is_pct_from_fraction():
    """xray_dividend_cache.dividend_yield_pct holds Ghostfolio's dividendYieldPercent as a
    fraction (0.025 = 2.5%), the same scale as stock_signals.dividend_yield."""
    col = next(c for c in tch.OPTIONAL_COLUMNS if c["key"] == "xray_dividend_yield")
    assert col["fmt"] == "pct_from_fraction"
    _, display = tch._format_value(0.025, col["fmt"], None)
    assert display == "2.50%"


# ── Sector-Relative Momentum ─────────────────────────────────────────────────

@pytest.mark.config
@pytest.mark.parametrize("window", [63, 126])
def test_sector_relative_momentum_columns_on_both_pages(window):
    by_key = {c["key"]: c for c in tch.OPTIONAL_COLUMNS}
    assert by_key[f"sector_rel_mom_{window}"]["pages"] == tch._BOTH
    assert by_key[f"sector_rel_rank_{window}"]["pages"] == tch._BOTH
    assert by_key[f"sector_rel_mom_{window}"]["fmt"] == "ratio2"
    assert by_key[f"sector_rel_rank_{window}"]["fmt"] == "int"


@pytest.mark.config
def test_sector_relative_momentum_cells_render_value_and_unavailable():
    scored = {c["key"]: c for c in tch.build_optional_column_cells(
        {"sector_rel_mom_63": -4.256, "sector_rel_rank_63": 7}, "portfolio")}
    assert scored["sector_rel_mom_63"]["display"] == "-4.26"
    assert scored["sector_rel_rank_63"]["display"] == "7"
    unscored = {c["key"]: c for c in tch.build_optional_column_cells({}, "watchlist")}
    assert unscored["sector_rel_mom_126"]["display"] == "N/A"
    assert unscored["sector_rel_rank_126"]["display"] == "N/A"


# ── Stable Shortlist ─────────────────────────────────────────────────────────

@pytest.mark.config
@pytest.mark.parametrize("prefix", ["ml_shortlist", "quant_shortlist"])
def test_stable_shortlist_columns_on_both_pages(prefix):
    by_key = {c["key"]: c for c in tch.OPTIONAL_COLUMNS}
    assert by_key[f"{prefix}_member"]["pages"] == tch._BOTH
    assert by_key[f"{prefix}_rank"]["pages"] == tch._BOTH
    assert by_key[f"{prefix}_member"]["fmt"] == "bool01"
    assert by_key[f"{prefix}_rank"]["fmt"] == "int"


@pytest.mark.config
def test_stable_shortlist_cells_render_member_rank_and_unlisted():
    member = {c["key"]: c for c in tch.build_optional_column_cells(
        {"ml_shortlist_member": 1, "ml_shortlist_rank": 2, "quant_shortlist_member": 0, "quant_shortlist_rank": 8}, "portfolio")}
    assert member["ml_shortlist_member"]["display"] == "Yes"
    assert member["ml_shortlist_rank"]["display"] == "2"
    assert member["quant_shortlist_member"]["display"] == "No"
    assert member["quant_shortlist_rank"]["display"] == "8"
    unlisted = {c["key"]: c for c in tch.build_optional_column_cells({}, "watchlist")}
    assert unlisted["ml_shortlist_member"]["display"] == "N/A"
    assert unlisted["quant_shortlist_rank"]["display"] == "N/A"


# ── Views ────────────────────────────────────────────────────────────────────

@pytest.mark.config
def test_resolve_views_falls_back_to_defaults_when_unset():
    assert tch.resolve_views({}, "portfolio") == tch.DEFAULT_PORTFOLIO_VIEWS
    assert tch.resolve_views({}, "watchlist") == tch.DEFAULT_WATCHLIST_VIEWS


@pytest.mark.config
def test_resolve_views_returns_saved_views_when_present():
    custom = [{"name": "My View", "columns": ["ticker", "price"]}]
    config_data = {"UI_PREFERENCES": {"PORTFOLIO_VIEWS": custom}}
    assert tch.resolve_views(config_data, "portfolio") == custom


@pytest.mark.config
@pytest.mark.parametrize("page,views", [("portfolio", tch.DEFAULT_PORTFOLIO_VIEWS), ("watchlist", tch.DEFAULT_WATCHLIST_VIEWS)])
def test_default_views_only_reference_real_column_keys(page, views):
    valid_keys = {c["key"] for c in tch.all_columns_for_page(page)}
    for view in views:
        unknown = set(view["columns"]) - valid_keys
        assert not unknown, f"{page} view {view['name']!r} references unknown keys: {unknown}"


@pytest.mark.config
@pytest.mark.parametrize("page,views", [("portfolio", tch.DEFAULT_PORTFOLIO_VIEWS), ("watchlist", tch.DEFAULT_WATCHLIST_VIEWS)])
def test_default_views_stay_within_24_columns(page, views):
    for view in views:
        assert len(view["columns"]) <= 24, f"{page} view {view['name']!r} has {len(view['columns'])} columns"


@pytest.mark.config
def test_default_views_include_a_position_targets_view_on_both_pages():
    for views in (tch.DEFAULT_PORTFOLIO_VIEWS, tch.DEFAULT_WATCHLIST_VIEWS):
        names = {v["name"] for v in views}
        assert "Position Targets" in names


@pytest.mark.config
def test_heat_index_column_is_portfolio_only_and_resolves_as_text():
    col = next(c for c in tch.OPTIONAL_COLUMNS if c["key"] == "heat_index")
    assert col["pages"] == ("portfolio",)
    assert col["fmt"] == "text"
    _, display = tch._format_value("Red", "text", None)
    assert display == "Red"


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_column_order_pins_ticker_deduplicates_and_appends_missing_columns(page):
    result = tch.normalize_column_order(["score", "removed_column", "price", "score", "ticker"], page)
    assert result[:3] == ["ticker", "score", "price"]
    keys = [c["key"] for c in tch.all_columns_for_page(page)]
    assert result[3:] == [key for key in keys if key not in result[:3]]
    assert len(result) == len(set(result)) == len(keys)


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_column_order_preferences_and_views_resolve_saved_order(page):
    order = ["score", "price"]
    view = {"name": "Ordered", "columns": ["ticker", "score"], "column_order": order}
    config = {"UI_PREFERENCES": {f"{page.upper()}_COLUMN_ORDER": order,
                               f"{page.upper()}_VIEWS": [view]}}
    expected = tch.normalize_column_order(order, page)
    assert tch.resolve_column_prefs(config, page)["column_order"] == expected
    assert tch.resolve_views(config, page)[0]["column_order"] == expected
    assert view["column_order"] == order
    other_page = "watchlist" if page == "portfolio" else "portfolio"
    assert tch.resolve_column_prefs(config, other_page)["column_order"] == tch.normalize_column_order([], other_page)


@pytest.mark.config
def test_format_value_pp_from_fraction_sorts_in_pp_and_handles_none():
    assert tch._format_value(0.032, "pp_from_fraction", None) == (pytest.approx(3.2), "+3.2 pp")
    assert tch._format_value(-0.05, "pp_from_fraction", None) == (pytest.approx(-5.0), "-5.0 pp")
    assert tch._format_value(None, "pp_from_fraction", None) == (tch._NUMERIC_MISSING_SORT, "N/A")


@pytest.mark.config
def test_reverse_dcf_columns_on_both_pages():
    by_key = {c["key"]: c for c in tch.OPTIONAL_COLUMNS}
    fmts = {"implied_fcf_cagr": "pct_from_fraction", "expectation_gap": "pp_from_fraction",
            "dcf_verdict": "text", "dcf_reading": "text", "implied_revenue_cagr": "pct_from_fraction"}
    for key, fmt in fmts.items():
        assert by_key[key]["pages"] == tch._BOTH
        assert by_key[key]["fmt"] == fmt


@pytest.mark.config
def test_reverse_dcf_cells_carry_verdict_class_and_na_reason():
    values = {"implied_fcf_cagr": 0.07, "expectation_gap": 0.03, "dcf_verdict": "Stretched", "implied_revenue_cagr": 0.05}
    cells = {c["key"]: c for c in tch.build_optional_column_cells(values, "portfolio")}
    assert cells["implied_fcf_cagr"]["display"] == "7.00%"
    assert cells["expectation_gap"]["display"] == "+3.0 pp"
    assert cells["expectation_gap"]["css"] == cells["dcf_verdict"]["css"] == "dcf-verdict-stretched"
    assert cells["implied_fcf_cagr"]["css"] == "" and cells["implied_fcf_cagr"]["na_reason"] is None
    missing = {c["key"]: c for c in tch.build_optional_column_cells({"dcf_na_reason": "Negative FCF."}, "watchlist")}
    assert missing["dcf_verdict"]["na_reason"] == "Negative FCF."
    assert missing["expectation_gap"]["css"] == ""
    assert missing["trailing_pe"]["na_reason"] is None


@pytest.mark.config
def test_reverse_dcf_fallback_note_is_on_the_verdict_and_gap_cells_only():
    values = {"implied_fcf_cagr": 0.07, "expectation_gap": 0.03, "dcf_verdict": "Stretched", "dcf_reading": "Achievable on both",
              "dcf_fallback_reason": "LSE Data is off"}
    cells = {c["key"]: c for c in tch.build_optional_column_cells(values, "watchlist")}
    note = "Recent trend; no long-term view: LSE Data is off."
    assert cells["expectation_gap"]["note"] == cells["dcf_verdict"]["note"] == note
    assert cells["implied_fcf_cagr"]["note"] is None and cells["trailing_pe"]["note"] is None
    assert cells["dcf_reading"]["display"] == "Achievable on both" and cells["dcf_reading"]["css"] == ""
    long_term = {c["key"]: c for c in tch.build_optional_column_cells({**values, "dcf_fallback_reason": None}, "watchlist")}
    assert long_term["dcf_verdict"]["note"] is None
    empty = {c["key"]: c for c in tch.build_optional_column_cells({"dcf_fallback_reason": "LSE Data is off"}, "watchlist")}
    assert empty["dcf_verdict"]["note"] is None


# ── Ghostfolio-gated column ──────────────────────────────────────────────────

@pytest.fixture
def ghostfolio(monkeypatch):
    def _set(enabled):
        monkeypatch.setattr(tch, "load_config", lambda: {"GHOSTFOLIO_ENABLED": enabled})
    return _set


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_xray_dividend_yield_absent_when_ghostfolio_off(ghostfolio, page):
    ghostfolio(False)
    assert "xray_dividend_yield" not in {c["key"] for c in tch.columns_for_page(page)}
    assert "xray_dividend_yield" not in {c["key"] for c in tch.all_columns_for_page(page)}
    cells = tch.build_optional_column_cells({"xray_dividend_yield": 0.03}, page)
    assert "xray_dividend_yield" not in {c["key"] for c in cells}


@pytest.mark.config
@pytest.mark.parametrize("page", ["portfolio", "watchlist"])
def test_xray_dividend_yield_present_when_ghostfolio_on(ghostfolio, page):
    ghostfolio(True)
    assert "xray_dividend_yield" in {c["key"] for c in tch.columns_for_page(page)}
    assert "xray_dividend_yield" in {c["key"] for c in tch.all_columns_for_page(page)}
    cells = {c["key"]: c for c in tch.build_optional_column_cells({"xray_dividend_yield": 0.03}, page)}
    assert cells["xray_dividend_yield"]["display"] == "3.00%"


@pytest.mark.config
def test_saved_column_order_with_gated_key_is_ignored_then_restored(ghostfolio):
    prefs = {"UI_PREFERENCES": {"PORTFOLIO_COLUMN_ORDER": ["ticker", "xray_dividend_yield", "price"],
                                "PORTFOLIO_SHOWN_OPTIONAL_COLUMNS": ["xray_dividend_yield"]}}
    ghostfolio(False)
    assert "xray_dividend_yield" not in tch.resolve_column_prefs(prefs, "portfolio")["column_order"]
    ghostfolio(True)
    order = tch.resolve_column_prefs(prefs, "portfolio")["column_order"]
    assert order[:3] == ["ticker", "xray_dividend_yield", "price"]


@pytest.mark.config
def test_build_optional_column_cells_uses_passed_columns_without_reading_config(monkeypatch):
    columns = [c for c in tch.OPTIONAL_COLUMNS if c["key"] == "xray_beta"]
    monkeypatch.setattr(tch, "load_config", lambda: pytest.fail("config read per row"))
    cells = tch.build_optional_column_cells({"xray_beta": 1.5}, "portfolio", columns)
    assert [c["key"] for c in cells] == ["xray_beta"]
