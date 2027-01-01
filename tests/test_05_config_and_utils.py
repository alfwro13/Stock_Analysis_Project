"""
tests/test_05_config_and_utils.py  ── CONFIGURATION & UTILITIES

Verifies:
  • config.load_config() always returns a dict with required top-level keys
  • config.load_config() never raises an exception (even with empty/missing file)
  • Schema merging: missing keys in stored config are filled with defaults
  • utils.normalize_ticker() handles edge cases correctly
  • constants.py values are within expected sane ranges (guards against typos)
  • Scheduler job names match what the DB expects

No network calls.  No database connection required.
"""

import sys
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from scheduling.scheduler_engine import reload_scheduler, scheduler
from utils import format_currency, price_in_major_unit


# ── Config loading ────────────────────────────────────────────────────────────

@pytest.mark.config
def test_load_config_returns_dict():
    """load_config() must always return a dict (never raises, never returns None)."""
    from config import load_config
    result = load_config()
    assert isinstance(result, dict), f"load_config() returned {type(result)}, expected dict"


@pytest.mark.config
def test_load_config_has_required_top_level_keys():
    """load_config() must contain all the top-level keys that page routes depend on."""
    from config import load_config
    config = load_config()
    required = {
        "UI_PREFERENCES",
        "POSITION_SIZING",
        "SCHEDULING",
        "NOTIFICATIONS",
    }
    missing = required - set(config.keys())
    assert not missing, f"config.json is missing required top-level keys: {missing}"


@pytest.mark.config
def test_load_config_ui_preferences_has_required_keys():
    """UI_PREFERENCES must contain keys that the portfolio/watchlist pages read."""
    from config import load_config
    ui = load_config().get("UI_PREFERENCES", {})
    required = {"LIVE_PORTFOLIO", "LIVE_WATCHLIST", "LIVE_DETAILS", "REFRESH_RATE"}
    missing = required - set(ui.keys())
    assert not missing, f"UI_PREFERENCES missing keys: {missing}"


@pytest.mark.config
def test_load_config_position_sizing_has_required_keys():
    from config import DEFAULT_CONFIG, load_config
    assert set(DEFAULT_CONFIG["POSITION_SIZING"]) <= set(load_config()["POSITION_SIZING"])


@pytest.mark.config
def test_load_config_does_not_raise_with_missing_file(tmp_path):
    """load_config() must not raise even when the config file does not exist."""
    import config as _config
    original_path = _config.SECRETS_PATH
    try:
        _config.SECRETS_PATH = tmp_path / "nonexistent_config.json"
        result = _config.load_config()
        assert isinstance(result, dict), "load_config() must return defaults, not None"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_does_not_raise_with_corrupt_json(tmp_path):
    """load_config() must not raise when the config file contains invalid JSON."""
    import config as _config
    original_path = _config.SECRETS_PATH
    corrupt_file = tmp_path / "corrupt.json"
    corrupt_file.write_text("{this is not valid json}")
    try:
        _config.SECRETS_PATH = corrupt_file
        result = _config.load_config()
        assert isinstance(result, dict), "load_config() must return defaults on corrupt JSON"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_migrates_legacy_head_shoulders_scheduling(tmp_path):
    """A config.json predating the unified Pattern Detection tool (flat SCHEDULING.HEAD_SHOULDERS
    / NOTIFICATIONS.HEAD_SHOULDERS_ALERTS) must have its values folded into the new nested
    PATTERN_DETECTION / PATTERN_DETECTION_ALERTS shape, not silently reset to defaults."""
    import config as _config
    original_path = _config.SECRETS_PATH
    legacy_config_path = tmp_path / "legacy_config.json"
    legacy_config_path.write_text(json.dumps({
        "SCHEDULING": {
            "HEAD_SHOULDERS": {
                "ENABLED": True, "REGULAR_ENABLED": False, "INVERSE_ENABLED": True,
                "MONITOR_PORTFOLIO": True, "MONITOR_WATCHLIST": True,
                "DAYS": ["mon", "tue", "wed", "thu", "fri"], "TIME": "23:45",
            },
        },
        "NOTIFICATIONS": {
            "HEAD_SHOULDERS_ALERTS": {
                "COOLDOWN_MINUTES": 90, "RETRIGGER_PERCENT": 4.0, "REARM_PERCENT": 6.0,
                "PRIOR_TREND_MIN_PCT": 10.0, "VOLUME_CONFIRM_MULTIPLIER": 2.0,
            },
        },
    }))
    try:
        _config.SECRETS_PATH = legacy_config_path
        result = _config.load_config()

        pd_sched = result["SCHEDULING"]["PATTERN_DETECTION"]
        assert pd_sched["ENABLED"] is True
        assert pd_sched["MONITOR_WATCHLIST"] is True
        assert pd_sched["TIME"] == "23:45"
        assert pd_sched["HEAD_SHOULDERS"]["REGULAR_ENABLED"] is False
        assert pd_sched["HEAD_SHOULDERS"]["INVERSE_ENABLED"] is True
        assert "HEAD_SHOULDERS" not in result["SCHEDULING"]

        pd_alerts = result["NOTIFICATIONS"]["PATTERN_DETECTION_ALERTS"]
        assert pd_alerts["COOLDOWN_MINUTES"] == 90
        assert pd_alerts["HEAD_SHOULDERS"]["PRIOR_TREND_MIN_PCT"] == 10.0
        assert pd_alerts["HEAD_SHOULDERS"]["VOLUME_CONFIRM_MULTIPLIER"] == 2.0
        assert "HEAD_SHOULDERS_ALERTS" not in result["NOTIFICATIONS"]
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_update_config_atomic_persists_changes(tmp_path):
    """update_config_atomic() must write changes that are readable by load_config()."""
    import config as _config
    original_path = _config.SECRETS_PATH
    test_config_path = tmp_path / "test_config.json"
    try:
        _config.SECRETS_PATH = test_config_path
        _config.update_config_atomic({"TEST_KEY": "test_value_123"})
        result = _config.load_config()
        assert result.get("TEST_KEY") == "test_value_123", (
            "update_config_atomic() wrote a value that load_config() could not read back"
        )
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_update_config_atomic_strips_sensitive_keys(tmp_path):
    """update_config_atomic() must never write SENSITIVE_KEYS into config.json at all."""
    import config as _config
    original_path = _config.SECRETS_PATH
    test_config_path = tmp_path / "test_config.json"
    try:
        _config.SECRETS_PATH = test_config_path
        _config.update_config_atomic({"API_TOKEN": "secret-credential-value", "PORT": 9999})
        raw = json.loads(test_config_path.read_text())
        for key in _config.SENSITIVE_KEYS:
            assert key not in raw, f"Sensitive key '{key}' must never appear in config.json"
        assert raw.get("PORT") == 9999, "Non-sensitive key must still be written"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_strips_deprecated_schedule_keys(tmp_path):
    """load_config() must silently drop DEPRECATED_SCHEDULE_KEYS from a saved config."""
    import config as _config
    original_path = _config.SECRETS_PATH
    stale_config_path = tmp_path / "stale.json"
    stale = {"SCHEDULING": {"UNIVERSE_FUNDAMENTALS": {"ENABLED": True}, "ALERT_REFEREE_TRAINING": {"ENABLED": True}, "ALERT_REFEREE_TRAINING_CONFLUENCE": {"ENABLED": True}, "QUANT_ANALYSIS": {"TIME": "18:00"}}}
    stale_config_path.write_text(json.dumps(stale))
    try:
        _config.SECRETS_PATH = stale_config_path
        result = _config.load_config()
        scheduling = result.get("SCHEDULING", {})
        assert "UNIVERSE_FUNDAMENTALS" not in scheduling, (
            "Deprecated UNIVERSE_FUNDAMENTALS key must be stripped during load"
        )
        assert "ALERT_REFEREE_TRAINING" not in scheduling
        assert "ALERT_REFEREE_TRAINING_CONFLUENCE" not in scheduling
        assert "QUANT_ANALYSIS" in scheduling, "Valid scheduling keys must be preserved"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_drops_retired_schedule_fields_but_keeps_the_switch(tmp_path):
    """An old config.json that still holds DAYS/TIME for a chained job loads without them and keeps its ENABLED value."""
    import config as _config
    original_path = _config.SECRETS_PATH
    stale_config_path = tmp_path / "stale.json"
    stale_config_path.write_text(json.dumps({"SCHEDULING": {"SECTOR_RELATIVE_MOMENTUM": {"ENABLED": False, "DAYS": ["mon"], "TIME": "07:00"}}}))
    try:
        _config.SECRETS_PATH = stale_config_path
        block = _config.load_config()["SCHEDULING"]["SECTOR_RELATIVE_MOMENTUM"]
        assert block == {"ENABLED": False}
        assert _config.DEFAULT_CONFIG["SCHEDULING"]["SECTOR_RELATIVE_MOMENTUM"] == {"ENABLED": True}
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_keeps_a_saved_sentiment_window_and_seeds_the_intraday_scan(tmp_path):
    """09:30 and 16:00 are the operator's own Sentiment window; only the Intraday Scan seeding reads them as old defaults."""
    import config as _config
    original_path = _config.SECRETS_PATH
    legacy_config_path = tmp_path / "legacy.json"
    legacy = {
        "SCHEDULING": {
            "SENTIMENT_ENGINE": {"START_TIME": "09:30", "END_TIME": "16:00"},
            "CRASH_ALERTS":     {"START_TIME": "09:30", "END_TIME": "16:00"},
        }
    }
    legacy_config_path.write_text(json.dumps(legacy))
    try:
        _config.SECRETS_PATH = legacy_config_path
        result = _config.load_config()
        windows = {key: (result["SCHEDULING"][key]["START_TIME"], result["SCHEDULING"][key]["END_TIME"]) for key in ("SENTIMENT_ENGINE", "INTRADAY_SCAN")}
        assert windows == {"SENTIMENT_ENGINE": ("09:30", "16:00"), "INTRADAY_SCAN": ("08:00", "21:00")}
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_fills_missing_xray_and_file_logging_sub_keys_from_defaults(tmp_path):
    """load_config() must 2-level-merge XRAY_TARGETS, REGIME_TARGETS, FILE_LOGGING
    and REPORTS_DEFAULTS so that a partial stored value does not silently discard
    unmentioned defaults (regression guard for the fix that added these keys to the merge list)."""
    import config as _config
    original_path = _config.SECRETS_PATH
    partial_path = tmp_path / "partial.json"
    partial_path.write_text(json.dumps({
        "FILE_LOGGING": {"ENABLED": True},
        "REPORTS_DEFAULTS": {"MR_MAX_RSI": 25},
        "XRAY_TARGETS": {"concentration_targets": {"max_single_position_pct": 20.0}},
    }))
    try:
        _config.SECRETS_PATH = partial_path
        result = _config.load_config()
        fl = result["FILE_LOGGING"]
        assert fl.get("ENABLED") is True, "Stored FILE_LOGGING.ENABLED must be applied"
        assert "LEVEL" in fl, "Default FILE_LOGGING.LEVEL must be preserved"
        assert "DAYS_TO_KEEP" in fl, "Default FILE_LOGGING.DAYS_TO_KEEP must be preserved"
        rd = result["REPORTS_DEFAULTS"]
        assert rd.get("MR_MAX_RSI") == 25, "Stored REPORTS_DEFAULTS.MR_MAX_RSI must be applied"
        assert "DIV_MIN_YIELD" in rd, "Default REPORTS_DEFAULTS.DIV_MIN_YIELD must be preserved"
        xt = result["XRAY_TARGETS"]
        assert xt["concentration_targets"]["max_single_position_pct"] == 20.0
        assert "sector_targets" in xt, "Default XRAY_TARGETS.sector_targets must be preserved"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_load_config_drops_retired_regime_labels_and_the_macro_training_time(tmp_path, monkeypatch):
    import config as _config
    late_cycle = {"equities": [10.0, 20.0], "bonds": [30.0, 40.0], "commodities": [1.0, 2.0], "cash": [3.0, 4.0]}
    stored = tmp_path / "old.json"
    stored.write_text(json.dumps({
        "REGIME_TARGETS": {"Risk-On": late_cycle, "Recovery": late_cycle, "Contraction": late_cycle, "Late Cycle": late_cycle},
        "SCHEDULING": {"MACRO_ENGINE": {"TRAINING_TIME": "06:15", "DATA_TIME": "05:00"}},
    }))
    monkeypatch.setattr(_config, "SECRETS_PATH", stored)
    _config._clear_config_cache()
    try:
        result = _config.load_config()
    finally:
        monkeypatch.undo()
        _config._clear_config_cache()
    assert set(result["REGIME_TARGETS"]) == {"Late Cycle", "Stagflation"}
    assert result["REGIME_TARGETS"]["Late Cycle"] == late_cycle
    assert "TRAINING_TIME" not in result["SCHEDULING"]["MACRO_ENGINE"]
    assert result["SCHEDULING"]["MACRO_ENGINE"]["DATA_TIME"] == "05:00"


@pytest.mark.config
@pytest.mark.parametrize("odd", [
    {"UI_PREFERENCES": {"PORTFOLIO_COLUMN_ORDER": [{"a": 1}], "PORTFOLIO_VIEWS": [{"filter": {"conditions": [{"key": ["x"]}]}}]}},
    {"UI_PREFERENCES": {"PORTFOLIO_VIEWS": 5, "WATCHLIST_VIEWS": True}},
    {"UI_PREFERENCES": None},
    {"UI_PREFERENCES": []},
    {"POSITION_SIZING": None},
    {"POSITION_SIZING": [1]},
])
def test_load_config_keeps_the_saved_config_when_a_retired_setting_holds_an_odd_value(tmp_path, odd):
    import config as _config

    saved = tmp_path / "odd.json"
    saved.write_text(json.dumps({"HOME_EXCHANGE": "NYSE", **odd}))

    with patch.object(_config, "SECRETS_PATH", saved):
        assert _config.load_config()["HOME_EXCHANGE"] == "NYSE"


def test_load_config_drops_retired_settings_and_column_keys(tmp_path):
    import config as _config

    retired = ["pillar_confluence", "regime_weighted_score", "buy_recommendation", "earnings_edge_score", "quant_shortlist_member", "quant_shortlist_rank"]
    kept = ["ticker", "price"]
    preferences = {}
    for page in ("PORTFOLIO", "WATCHLIST"):
        for name in ("COLUMN_ORDER", "HIDDEN_CORE_COLUMNS", "SHOWN_OPTIONAL_COLUMNS"):
            preferences[f"{page}_{name}"] = kept + retired
        conditions = [{"key": key, "operator": "gt", "value": 1} for key in retired + kept]
        preferences[f"{page}_VIEWS"] = [{
            "name": "Mine", "columns": retired + kept, "column_order": kept + retired,
            "filter": {"match": "all", "conditions": conditions},
        }]
    saved = tmp_path / "retired.json"
    saved.write_text(json.dumps({
        "META_SCORING": {"CRASH_VETO": {"MARKET_STRESS_THRESHOLD": 0.9}},
        "SCHEDULING": {"STABLE_SHORTLIST": {"ENABLED": True, "TOPK": 8}, "SEASONALITY": {"TIME": "08:45"}},
        "POSITION_SIZING": {"ACCOUNT_VALUE": 500, "RISK_PCT": 2.0, "MIN_RISK_REWARD": 1.8, "STOP_MULTIPLE": 3.0},
        "NOTIFICATIONS": {"ANOMALY_ALERTS": {"ENABLED": False, "THRESHOLD": 0.7, "RETRIGGER_PERCENT": 2.0, "REARM_PERCENT": 3.0}},
        "UI_PREFERENCES": preferences,
    }))

    with patch.object(_config, "SECRETS_PATH", saved):
        result = _config.load_config()

    assert "META_SCORING" not in result
    assert "STABLE_SHORTLIST" not in result["SCHEDULING"]
    assert result["SCHEDULING"]["SEASONALITY"]["TIME"] == "08:45"
    assert result["POSITION_SIZING"] == {**_config.DEFAULT_CONFIG["POSITION_SIZING"], "STOP_MULTIPLE": 3.0}
    anomaly = result["NOTIFICATIONS"]["ANOMALY_ALERTS"]
    assert not {"THRESHOLD", "RETRIGGER_PERCENT", "REARM_PERCENT"} & set(anomaly)
    assert (anomaly["MIN_PERCENTILE"], anomaly["ENABLED"]) == (0.98, False)
    ui = result["UI_PREFERENCES"]
    for page in ("PORTFOLIO", "WATCHLIST"):
        for name in ("COLUMN_ORDER", "HIDDEN_CORE_COLUMNS", "SHOWN_OPTIONAL_COLUMNS"):
            stored = ui[f"{page}_{name}"]
            assert not set(stored) & set(retired)
            assert set(kept) <= set(stored)
        [view] = ui[f"{page}_VIEWS"]
        assert (view["columns"], view["column_order"]) == (kept, kept)
        assert [c["key"] for c in view["filter"]["conditions"]] == kept


@pytest.mark.config
@pytest.mark.parametrize("saved, expected", [
    ("Strong Buy", "HIGH TECHNICAL SCORE"), ("NEUTRAL", "LOW TECHNICAL SCORE"), ("toxic / avoid", "NEGATIVE TECHNICAL SCORE"), ("buy", "buy"),
])
def test_load_config_renames_the_score_labels_in_saved_filters(tmp_path, saved, expected):
    import config as _config
    conditions = [{"key": "signal", "operator": "eq", "value": saved}, {"key": "company_name", "operator": "contains", "value": saved}]
    path = tmp_path / "filters.json"
    path.write_text(json.dumps({"UI_PREFERENCES": {"PORTFOLIO_VIEWS": [{"name": "Mine", "filter": {"logic": "AND", "conditions": conditions}}]}}))
    with patch.object(_config, "SECRETS_PATH", path):
        [view] = _config.load_config()["UI_PREFERENCES"]["PORTFOLIO_VIEWS"]
    assert [c["value"] for c in view["filter"]["conditions"]] == [expected, saved]


@pytest.mark.config
def test_load_config_fills_missing_scheduling_sub_keys_from_defaults(tmp_path):
    """load_config() must fill in missing keys within a SCHEDULING sub-block from defaults.

    If config.json stores only {"SCHEDULING": {"QUANT_ANALYSIS": {"TIME": "20:00"}}},
    the merged result must still include all default QUANT_ANALYSIS keys (ENABLED,
    FREQUENCY, etc.) so that scheduling.scheduler_engine never gets a KeyError.
    """
    import config as _config
    original_path = _config.SECRETS_PATH
    partial_config_path = tmp_path / "partial.json"
    partial_config_path.write_text(json.dumps({
        "SCHEDULING": {
            "QUANT_ANALYSIS": {"TIME": "20:00"}
        }
    }))
    try:
        _config.SECRETS_PATH = partial_config_path
        result = _config.load_config()
        qa = result["SCHEDULING"]["QUANT_ANALYSIS"]
        assert qa.get("TIME") == "20:00", "Stored TIME must be applied"
        assert "ENABLED" in qa, "Default ENABLED key must be filled in from defaults"
        assert "FREQUENCY" in qa, "Default FREQUENCY key must be filled in from defaults"
    finally:
        _config.SECRETS_PATH = original_path


@pytest.mark.config
def test_update_config_atomic_deep_merge_preserves_sibling_keys(tmp_path):
    """update_config_atomic() deep_merge must not clobber sibling sub-keys.

    Updating only {"SCHEDULING": {"QUANT_ANALYSIS": {"TIME": "22:00"}}} must leave
    all other SCHEDULING entries (e.g. MAINTENANCE) untouched.
    """
    import config as _config
    original_path = _config.SECRETS_PATH
    test_config_path = tmp_path / "deep.json"
    try:
        _config.SECRETS_PATH = test_config_path
        # Write an initial full config via the first atomic write.
        _config.update_config_atomic({"PORT": 8090})
        # Now update only one nested key.
        _config.update_config_atomic({"SCHEDULING": {"QUANT_ANALYSIS": {"TIME": "22:00"}}})
        result = _config.load_config()
        assert result["SCHEDULING"]["QUANT_ANALYSIS"]["TIME"] == "22:00", "Updated key must be applied"
        assert "MAINTENANCE" in result["SCHEDULING"], "Sibling MAINTENANCE block must be preserved"
    finally:
        _config.SECRETS_PATH = original_path


def _stored_config(tmp_path, monkeypatch, content):
    import config as _config
    path = tmp_path / "config.json"
    path.write_text(json.dumps(content))
    monkeypatch.setattr(_config, "SECRETS_PATH", path)
    _config._clear_config_cache()
    return _config, path


@pytest.mark.config
@pytest.mark.parametrize("blank", ["", None])
def test_load_config_gives_a_blank_time_its_default(tmp_path, monkeypatch, blank):
    _config, _ = _stored_config(tmp_path, monkeypatch, {
        "SCHEDULING": {
            "SENTIMENT_ENGINE": {"START_TIME": blank, "END_TIME": "17:45", "FREQUENCY": blank},
            "MACRO_ENGINE": {"DATA_TIME": blank, "CALENDAR_TIME": "04:10"},
            "QUANT_ANALYSIS": {"TIME": blank},
            "UNKNOWN_BLOCK": {"TIME": blank},
        },
        "NOTIFICATIONS": {"MARKET_SENTIMENT": {"TIME": blank}, "EARNINGS_ALERTS": {"TIME": "06:05"}},
    })
    try:
        result = _config.load_config()
    finally:
        monkeypatch.undo()
        _config._clear_config_cache()
    scheduling, notifications, defaults = result["SCHEDULING"], result["NOTIFICATIONS"], _config.DEFAULT_CONFIG
    assert scheduling["SENTIMENT_ENGINE"]["START_TIME"] == defaults["SCHEDULING"]["SENTIMENT_ENGINE"]["START_TIME"]
    assert scheduling["SENTIMENT_ENGINE"]["END_TIME"] == "17:45"
    assert scheduling["SENTIMENT_ENGINE"]["FREQUENCY"] == blank
    assert scheduling["MACRO_ENGINE"]["DATA_TIME"] == defaults["SCHEDULING"]["MACRO_ENGINE"]["DATA_TIME"]
    assert scheduling["MACRO_ENGINE"]["CALENDAR_TIME"] == "04:10"
    assert scheduling["QUANT_ANALYSIS"]["TIME"] == defaults["SCHEDULING"]["QUANT_ANALYSIS"]["TIME"]
    assert scheduling["UNKNOWN_BLOCK"] == {"TIME": blank}
    assert notifications["MARKET_SENTIMENT"]["TIME"] == defaults["NOTIFICATIONS"]["MARKET_SENTIMENT"]["TIME"]
    assert notifications["EARNINGS_ALERTS"]["TIME"] == "06:05"


@pytest.mark.config
def test_merged_settings_is_the_config_as_stored_without_secrets_or_a_write(tmp_path, monkeypatch):
    _config, path = _stored_config(tmp_path, monkeypatch, {"SCHEDULING": {"QUANT_ANALYSIS": {"TIME": "20:00"}}})
    try:
        _config.load_config()
        before = path.read_text()
        sensitive = next(iter(_config.SENSITIVE_KEYS))
        merged = _config.merged_settings({sensitive: "secret-value", "SCHEDULING": {"QUANT_ANALYSIS": {"TIME": ""}}})
        assert not set(_config.SENSITIVE_KEYS) & set(merged)
        assert merged["SCHEDULING"]["QUANT_ANALYSIS"]["TIME"] == _config.DEFAULT_CONFIG["SCHEDULING"]["QUANT_ANALYSIS"]["TIME"]
        assert path.read_text() == before
        assert _config.load_config()["SCHEDULING"]["QUANT_ANALYSIS"]["TIME"] == "20:00"
    finally:
        monkeypatch.undo()
        _config._clear_config_cache()


# ── Ticker normalisation ──────────────────────────────────────────────────────

@pytest.mark.config
def test_normalize_ticker_uppercase():
    """normalize_ticker() must return tickers in uppercase."""
    from utils import normalize_ticker
    assert normalize_ticker("aapl") == "AAPL"
    assert normalize_ticker("msft") == "MSFT"


@pytest.mark.config
def test_normalize_ticker_strips_whitespace():
    """normalize_ticker() must strip leading/trailing whitespace."""
    from utils import normalize_ticker
    assert normalize_ticker("  AAPL  ") == "AAPL"
    assert normalize_ticker("\tGOOGL\n") == "GOOGL"


@pytest.mark.config
def test_normalize_ticker_preserves_lse_suffix():
    """normalize_ticker() must preserve .L suffix for London Stock Exchange tickers."""
    from utils import normalize_ticker
    result = normalize_ticker("lloy.l")
    assert result == "LLOY.L", f"Expected 'LLOY.L', got '{result}'"


@pytest.mark.config
def test_normalize_ticker_already_uppercase():
    """normalize_ticker() must be idempotent — running it twice gives the same result."""
    from utils import normalize_ticker
    assert normalize_ticker("AAPL") == normalize_ticker(normalize_ticker("AAPL"))


@pytest.mark.config
def test_safe_ticker_filename_rejects_markup_traversal_and_trailing_newline():
    """safe_ticker_filename() is the guard behind every ticker-built parquet path; markup,
    separators and a trailing newline (which a '$'-anchored match let through) must be refused."""
    from utils import safe_ticker_filename
    for good in ("AAPL", "BRK-B", "LLOY.L", "^GSPC", "GC=F", "EURUSD=X", "0P0000XYZ.L"):
        assert safe_ticker_filename(good) == good
    for bad in ("", None, "../X", "A/B", "A\\B", "<img src=x>", "A B", "AAPL\n", "&lt;SPAN&gt;"):
        assert safe_ticker_filename(bad) is None, bad
    assert safe_ticker_filename("A" * 64) == "A" * 64
    assert safe_ticker_filename("A" * 65) is None


@pytest.mark.config
def test_is_valid_ticker_is_safe_ticker_filename_as_a_predicate_and_keeps_case():
    """Entry points that store a ticker use one pattern with the path builders; a lowercase
    Ghostfolio asset UUID is a stored ticker and must pass unchanged."""
    from utils import is_valid_ticker
    uuid_ticker = "9a1c1fdc-7d0e-4d3b-8a75-1e2d3c4b5a69"
    for good in ("AAPL", "BRK-B", "^FTSE", "GC=F", "PENSION-12", "TBILL-7", uuid_ticker):
        assert is_valid_ticker(good), good
    for bad in ("", None, 5, "../X", "/X/Y", "../../Z", "A/B", "A B", "AAPL\n", "<b>", "A" * 65):
        assert not is_valid_ticker(bad), bad


@pytest.mark.config
def test_csv_safe_cell_prefixes_formula_starters_and_leaves_numbers_alone():
    from utils import csv_safe_cell
    for text in ("=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1"):
        assert csv_safe_cell(text) == "'" + text, text
    for untouched in ("AAPL", "", "a=b", "'=1", " =1", -600.0, 0, None):
        assert csv_safe_cell(untouched) == untouched, untouched


@pytest.mark.config
def test_attachment_content_disposition_plain_name_has_no_filename_star():
    from utils import attachment_content_disposition
    assert attachment_content_disposition("My ISA", "_transactions.csv") == 'attachment; filename="My_ISA_transactions.csv"'


@pytest.mark.config
def test_attachment_content_disposition_neutralises_header_breaking_characters():
    from urllib.parse import unquote
    from utils import attachment_content_disposition
    hostile = 'a"b;c\r\nSet-Cookie: x=1\x00\u202eevil/..\\z'
    header = attachment_content_disposition(hostile, "_transactions.csv")
    assert "\r" not in header and "\n" not in header and "\x00" not in header and "\u202e" not in header
    ascii_part, _, star_part = header.partition("; filename*=UTF-8''")
    assert ascii_part.startswith('attachment; filename="') and ascii_part.endswith('_transactions.csv"')
    assert ascii_part.count('"') == 2 and ";" not in ascii_part[len("attachment;"):]
    decoded = unquote(star_part)
    assert not any(ch in decoded for ch in '"\\/;\r\n\x00\u202e')
    assert decoded.endswith("_transactions.csv")


@pytest.mark.config
def test_attachment_content_disposition_non_ascii_name_uses_rfc5987_and_caps_length():
    from urllib.parse import unquote
    from utils import attachment_content_disposition
    header = attachment_content_disposition("Caf\u00e9 ISA", "_transactions.csv")
    assert header.startswith('attachment; filename="Caf_ISA_transactions.csv"; filename*=UTF-8\'\'')
    assert unquote(header.split("filename*=UTF-8''")[1]) == "Caf\u00e9_ISA_transactions.csv"
    header.encode("latin-1")

    long_header = attachment_content_disposition("x" * 500, "_transactions.csv")
    assert long_header == 'attachment; filename="' + "x" * 64 + '_transactions.csv"'


@pytest.mark.config
def test_attachment_content_disposition_falls_back_when_nothing_ascii_remains():
    from utils import attachment_content_disposition
    assert attachment_content_disposition("\u65e5\u672c", "_transactions.csv").startswith('attachment; filename="download_transactions.csv"; filename*=')
    assert attachment_content_disposition("...", "_transactions.csv") == 'attachment; filename="download_transactions.csv"'
    assert attachment_content_disposition(".hidden", "_t.csv") == 'attachment; filename="hidden_t.csv"'


def test_safe_local_path_accepts_only_same_origin_relative_paths():
    """safe_local_path() backs the score-history Back link and the login redirect: a tab/CR/LF
    is dropped by browsers before URL parsing, so '/<TAB>/host' would become '//host'."""
    from utils import safe_local_path
    for good in ("/", "/portfolio", "/stock/AAPL?embed=true&embed_token=abc", "/score-history?filter=all"):
        assert safe_local_path(good) == good
    for bad in (
        None, "", "portfolio", "javascript:alert(1)", "https://evil.example/", "//evil.example",
        "/\\evil.example", "/a\\b", "/\t/evil.example", "/\n/evil.example", "/\r/evil.example",
        "/ok\x00", "/ok\x7f",
    ):
        assert safe_local_path(bad) is None, repr(bad)


@pytest.mark.config
def test_is_currency_code_accepts_three_letters_and_keeps_pence_case():
    """is_currency_code() guards a currency before it is stored or interpolated into a pair name:
    'GBp' must pass, markup, padding, digits and a trailing newline must not."""
    from utils import is_currency_code
    for good in ("GBP", "GBp", "USD", "ZAc", "ILA", "usd"):
        assert is_currency_code(good) is True, good
    for bad in (None, "", "GB", "GBPP", "G1P", "<b>", "<img src=x onerror=alert(1)>", " GBP", "GBP\n", "GB P", "ÉUR", 123):
        assert is_currency_code(bad) is False, repr(bad)


@pytest.mark.config
def test_is_iso_date_accepts_only_real_zero_padded_calendar_dates():
    """is_iso_date() must refuse the forms date.fromisoformat() alone tolerates (compact, week
    dates), impossible dates, markup, non-ASCII digits and a trailing newline."""
    from utils import is_iso_date
    for good in ("2026-01-05", "2024-02-29", "1999-12-31"):
        assert is_iso_date(good) is True, good
    for bad in (
        None, "", "2026-1-5", "20260105", "2026-W02-1", "2026-02-30", "2026-13-01", "05/01/2026",
        "2026-01-05T00:00:00", "2026-01-05\n", " 2026-01-05", "2026-01-05<script>", "２０２６-０１-０５", 20260105,
    ):
        assert is_iso_date(bad) is False, repr(bad)


@pytest.mark.config
def test_epoch_to_iso_date_converts_yahoo_epochs_and_passes_iso_dates_through():
    """epoch_to_iso_date() turns Yahoo's epoch-seconds exDividendDate (int, float or digit string)
    into a UTC YYYY-MM-DD, keeps an ISO date, and answers None for anything else."""
    from utils import epoch_to_iso_date
    assert epoch_to_iso_date(1788220800) == "2026-09-01"
    assert epoch_to_iso_date(1788220800.0) == "2026-09-01"
    assert epoch_to_iso_date("1788220800") == "2026-09-01"
    assert epoch_to_iso_date("2026-09-01") == "2026-09-01"
    for bad in (None, "", "Unknown", "garbage", 0, -5, "2026-13-40", 1e30, float("nan")):
        assert epoch_to_iso_date(bad) is None, repr(bad)


def test_ex_dividend_iso_date_drops_a_non_payers_stale_date_and_keeps_the_rest():
    """A date over EX_DIVIDEND_STALE_DAYS old survives only with a positive dividendYield; recent, future and 365-day-old dates always pass."""
    from datetime import datetime, timedelta, timezone
    from constants import EX_DIVIDEND_STALE_DAYS
    from utils import ex_dividend_iso_date

    today = datetime.now(timezone.utc).date()

    def days_ago(n):
        return (today - timedelta(days=n)).isoformat()

    assert EX_DIVIDEND_STALE_DAYS == 365
    for no_yield in ({"dividendYield": 0}, {}, {"dividendYield": None}, {"dividendYield": -1.5}, {"dividendYield": "n/a"}):
        assert ex_dividend_iso_date({"exDividendDate": "1995-04-27", **no_yield}) is None, no_yield
        assert ex_dividend_iso_date({"exDividendDate": 798940800, **no_yield}) is None, no_yield
    assert ex_dividend_iso_date({"exDividendDate": "1995-04-27", "dividendYield": 2.1}) == "1995-04-27"
    assert ex_dividend_iso_date({"exDividendDate": days_ago(30), "dividendYield": 0}) == days_ago(30)
    assert ex_dividend_iso_date({"exDividendDate": days_ago(-30), "dividendYield": 0}) == days_ago(-30)
    assert ex_dividend_iso_date({"exDividendDate": days_ago(365), "dividendYield": 0}) == days_ago(365)
    assert ex_dividend_iso_date({"exDividendDate": days_ago(366), "dividendYield": 0}) is None
    assert ex_dividend_iso_date({"exDividendDate": days_ago(366), "dividendYield": 1.0}) == days_ago(366)
    for bad in (None, "", "garbage", 0, -5):
        assert ex_dividend_iso_date({"exDividendDate": bad, "dividendYield": 2.0}) is None, repr(bad)
    assert ex_dividend_iso_date({"dividendYield": 2.0}) is None


@pytest.mark.config
def test_utc_today_iso_is_todays_utc_date():
    from datetime import datetime, timezone
    from utils import utc_today_iso

    before = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    value = utc_today_iso()
    after = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert value in (before, after)
    assert len(value) == 10 and value[4] == "-" and value[7] == "-"


@pytest.mark.config
def test_next_earnings_iso_date_prefers_the_upcoming_date_and_keeps_the_last_report_otherwise():
    """`earningsTimestamp` stays on the last report until Yahoo posts the next one, which shows only in
    `earningsTimestampStart`/`End` (TSM: 2026-10-15 last, 2027-01-14 next); with no upcoming date the last one is kept."""
    from datetime import datetime, timedelta, timezone
    from utils import next_earnings_iso_date, upcoming_iso_date

    def epoch(days):
        return int((datetime.now(timezone.utc) + timedelta(days=days)).timestamp())

    def day(days):
        return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")

    assert next_earnings_iso_date({"earningsTimestamp": epoch(-30), "earningsTimestampStart": epoch(60), "earningsTimestampEnd": epoch(60)}) == day(60)
    assert next_earnings_iso_date({"earningsTimestamp": epoch(10), "earningsTimestampStart": epoch(5)}) == day(10)
    assert next_earnings_iso_date({"earningsTimestamp": epoch(-4), "earningsTimestampStart": epoch(-4), "earningsTimestampEnd": epoch(-4)}) == day(-4)
    assert next_earnings_iso_date({"earningsTimestampEnd": epoch(20)}) == day(20)
    assert next_earnings_iso_date({}) is None
    assert next_earnings_iso_date({"earningsTimestamp": None, "earningsTimestampStart": 0}) is None
    assert upcoming_iso_date(day(0)) == day(0)
    assert upcoming_iso_date(day(3)) == day(3)
    for bad in (day(-1), "Unknown", None, "garbage"):
        assert upcoming_iso_date(bad) is None, repr(bad)


@pytest.mark.config
def test_ignored_tickers_set_normalizes_and_uses_supplied_config():
    """ignored_tickers_set() must uppercase/strip entries and honor an explicitly-passed config
    dict rather than always reloading from disk — callers that already hold a loaded config
    (and tests that patch their module's own load_config) rely on this."""
    from utils import ignored_tickers_set
    result = ignored_tickers_set({"IGNORED_TICKERS": [" tsla ", "gme"]})
    assert result == {"TSLA", "GME"}


@pytest.mark.config
def test_ignored_tickers_set_defaults_to_load_config_when_no_config_passed():
    """With no config argument, ignored_tickers_set() must fall back to the real load_config()."""
    from unittest.mock import patch
    from utils import ignored_tickers_set
    with patch("config.load_config", return_value={"IGNORED_TICKERS": ["ZZDEFAULTED"]}):
        result = ignored_tickers_set()
    assert result == {"ZZDEFAULTED"}


@pytest.mark.config
def test_is_synthetic_ticker_true_for_tbill_and_pension():
    """TBILL-{txn_id} and PENSION-{account_id} have no Yahoo Finance listing and must be
    flagged as synthetic — the structural half of is_excluded_from_yahoo_fetch()."""
    from utils import is_synthetic_ticker
    assert is_synthetic_ticker("TBILL-606") is True
    assert is_synthetic_ticker("PENSION-12") is True


@pytest.mark.config
def test_is_synthetic_ticker_false_for_real_ticker():
    from utils import is_synthetic_ticker
    assert is_synthetic_ticker("AAPL") is False


@pytest.mark.config
def test_is_excluded_from_yahoo_fetch_true_for_synthetic_ticker_regardless_of_ignored_list():
    from utils import is_excluded_from_yahoo_fetch
    assert is_excluded_from_yahoo_fetch("TBILL-606", ignored=set()) is True


@pytest.mark.config
def test_is_excluded_from_yahoo_fetch_true_for_registry_series_sourced_outside_yahoo():
    """UK10YG is scraped from FT/BoE; Yahoo lists no such ticker."""
    from utils import is_excluded_from_yahoo_fetch
    assert is_excluded_from_yahoo_fetch("UK10YG", ignored=set()) is True


@pytest.mark.config
def test_is_excluded_from_yahoo_fetch_matches_registry_series_and_synthetic_tickers_case_insensitively():
    from utils import is_excluded_from_yahoo_fetch
    assert is_excluded_from_yahoo_fetch("uk10yg", ignored=set()) is True
    assert is_excluded_from_yahoo_fetch(" tbill-606 ", ignored=set()) is True


def test_is_excluded_from_yahoo_fetch_true_for_ignored_ticker():
    from utils import is_excluded_from_yahoo_fetch
    assert is_excluded_from_yahoo_fetch("gme", ignored={"GME"}) is True


@pytest.mark.config
def test_is_excluded_from_yahoo_fetch_false_for_normal_unignored_ticker():
    from utils import is_excluded_from_yahoo_fetch
    assert is_excluded_from_yahoo_fetch("AAPL", ignored={"GME"}) is False


@pytest.mark.config
def test_write_parquet_atomic_replaces_file_and_keeps_last_good_one_on_failure(tmp_path):
    import pandas as pd
    from unittest.mock import patch
    from utils import write_parquet_atomic

    path = tmp_path / "AAA.parquet"
    good = pd.DataFrame({"Close": [10.0]}, index=pd.to_datetime(["2026-07-01"]))
    write_parquet_atomic(good, path)
    with patch.object(pd.DataFrame, "to_parquet", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            write_parquet_atomic(pd.DataFrame({"Close": [11.0]}, index=pd.to_datetime(["2026-07-02"])), str(path))

    assert pd.read_parquet(path)["Close"].tolist() == [10.0]
    assert [p.name for p in tmp_path.iterdir()] == ["AAA.parquet"]


@pytest.mark.config
def test_write_parquet_atomic_creates_missing_folder(tmp_path):
    import pandas as pd
    from utils import write_parquet_atomic

    path = tmp_path / "nested" / "BBB.parquet"
    write_parquet_atomic(pd.DataFrame({"Close": [1.0]}), path)
    assert pd.read_parquet(path)["Close"].tolist() == [1.0]


@pytest.mark.config
def test_is_daily_bar_still_forming_true_when_daily_matches_live_date_and_is_today():
    """A daily bar dated the same as (or after) the live feed's last tick, and matching today's
    real calendar date, is still-forming, not a completed close."""
    from datetime import datetime, timezone
    from utils import is_daily_bar_still_forming
    today = datetime.now(timezone.utc).date()
    assert is_daily_bar_still_forming(today, today) is True


@pytest.mark.config
def test_is_daily_bar_still_forming_false_when_daily_predates_live():
    """A daily bar dated before the live feed's last tick is a genuinely completed prior close."""
    from datetime import date
    from utils import is_daily_bar_still_forming
    assert is_daily_bar_still_forming(date(2026, 7, 2), date(2026, 7, 6)) is False


@pytest.mark.config
def test_is_daily_bar_still_forming_false_when_market_closed_and_both_dates_lag_today():
    """Regression test (found 2026-07-08): when the market is currently closed (pre-market,
    after-hours, weekend), the live feed's last available session can share daily's last date even
    though daily has already correctly caught up to a completed prior close -- e.g. querying at
    09:00 UTC before NYSE opens, when both feeds' last date is still yesterday. This must not be
    mistaken for an in-progress session just because the two dates match each other; it's only
    genuinely forming if that shared date is also today's real calendar date."""
    from datetime import datetime, timedelta, timezone
    from utils import is_daily_bar_still_forming
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    assert is_daily_bar_still_forming(yesterday, yesterday) is False


@pytest.mark.config
def test_is_daily_bar_still_forming_false_when_exchange_confirmed_closed():
    """Regression test (found 2026-07-13): a same-day post-close fetch (e.g. the nightly Update
    Pipeline, run well after the relevant exchange has closed) produces the exact same date
    signature as a genuine mid-session fetch -- both daily and live feed dates equal today. An
    explicit exchange_currently_open=False must override the date-only heuristic so a fully
    final close is never mistaken for still-forming just because the fetch happened later the
    same UTC calendar day."""
    from datetime import datetime, timezone
    from utils import is_daily_bar_still_forming
    today = datetime.now(timezone.utc).date()
    assert is_daily_bar_still_forming(today, today, exchange_currently_open=False) is False


@pytest.mark.config
def test_is_daily_bar_still_forming_true_when_exchange_confirmed_open():
    """exchange_currently_open=True (or omitted) preserves the existing date-only behaviour for
    callers that already only run while the exchange is confirmed open."""
    from datetime import datetime, timezone
    from utils import is_daily_bar_still_forming
    today = datetime.now(timezone.utc).date()
    assert is_daily_bar_still_forming(today, today, exchange_currently_open=True) is True


def test_trading_days_forward_weekday_offset():
    """2024-01-02 is a Tuesday; 10 business days forward is 2024-01-16 (a Tuesday)."""
    from utils import trading_days_forward
    assert trading_days_forward("2024-01-02", 10) == "2024-01-16"


def test_trading_days_forward_weekend_anchor_rolls_forward_first():
    """2024-01-06 is a Saturday; np.busday_offset rolls forward to the next business day
    (Monday 2024-01-08) before counting 10 business days."""
    from utils import trading_days_forward
    assert trading_days_forward("2024-01-06", 10) == "2024-01-22"


def test_trading_days_forward_small_horizon():
    # 2024-01-02 is a Tuesday; 1 business day forward is 2024-01-03 (Wednesday).
    from utils import trading_days_forward
    assert trading_days_forward("2024-01-02", 1) == "2024-01-03"


# ── Constants sanity checks ───────────────────────────────────────────────────

@pytest.mark.config
def test_earnings_drift_horizons_are_positive_and_ascending():
    from constants import EARNINGS_DRIFT_HORIZONS
    assert list(EARNINGS_DRIFT_HORIZONS) == sorted(EARNINGS_DRIFT_HORIZONS)
    assert all(isinstance(h, int) and h > 0 for h in EARNINGS_DRIFT_HORIZONS)


@pytest.mark.config
def test_ml_horizon_is_positive_integer():
    """ML prediction horizon must be a positive integer (trading days)."""
    from constants import PREDICTION_HORIZON_DAYS
    assert isinstance(PREDICTION_HORIZON_DAYS, int), "PREDICTION_HORIZON_DAYS must be an integer"
    assert PREDICTION_HORIZON_DAYS > 0, f"PREDICTION_HORIZON_DAYS must be positive, got {PREDICTION_HORIZON_DAYS}"


@pytest.mark.config
def test_ml_confidence_cutoffs_are_ordered_around_the_base_rate():
    """Low < base rate < high, all percentages."""
    from constants import ML_CONFIDENCE_BASE_RATE, ML_CONFIDENCE_HIGH, ML_CONFIDENCE_LOW
    assert 0 <= ML_CONFIDENCE_LOW < ML_CONFIDENCE_BASE_RATE < ML_CONFIDENCE_HIGH <= 100


@pytest.mark.config
def test_regime_thresholds_ordered():
    """Market Volatility cut-offs must be ordered: Raised < Extreme."""
    from constants import REGIME_RAISED_VOL, REGIME_EXTREME_VOL
    assert REGIME_RAISED_VOL < REGIME_EXTREME_VOL, (
        f"Regime thresholds are not ordered: "
        f"raised={REGIME_RAISED_VOL}, extreme={REGIME_EXTREME_VOL}"
    )


@pytest.mark.config
@pytest.mark.parametrize("name, ending", [("QUANT_SCORE_BANDS", "TECHNICAL SCORE"), ("FUNDAMENTAL_SCORE_BANDS", "FUNDAMENTALS")])
def test_score_bands_run_from_best_to_worst_and_cover_every_score(name, ending):
    import constants

    bounds, labels = zip(*getattr(constants, name))
    assert list(bounds) == sorted(set(bounds), reverse=True)
    assert bounds[-1] == float("-inf")
    assert all(label.endswith(ending) for label in labels)


@pytest.mark.config
def test_freshness_thresholds_ordered():
    """Staleness warning threshold must be strictly less than stale threshold for both model and price data."""
    from constants import (
        FRESHNESS_MODEL_WARN_DAYS, FRESHNESS_MODEL_STALE_DAYS,
        FRESHNESS_PRICES_WARN_DAYS, FRESHNESS_PRICES_STALE_DAYS,
    )
    assert FRESHNESS_MODEL_WARN_DAYS < FRESHNESS_MODEL_STALE_DAYS, (
        f"Model freshness thresholds wrong: warn={FRESHNESS_MODEL_WARN_DAYS}, stale={FRESHNESS_MODEL_STALE_DAYS}"
    )
    assert FRESHNESS_PRICES_WARN_DAYS < FRESHNESS_PRICES_STALE_DAYS, (
        f"Price freshness thresholds wrong: warn={FRESHNESS_PRICES_WARN_DAYS}, stale={FRESHNESS_PRICES_STALE_DAYS}"
    )


@pytest.mark.config
def test_rsi_healthy_band_ordered():
    """RSI_HEALTHY_MIN must be strictly less than RSI_HEALTHY_MAX."""
    from constants import RSI_HEALTHY_MIN, RSI_HEALTHY_MAX
    assert RSI_HEALTHY_MIN < RSI_HEALTHY_MAX, (
        f"RSI healthy band inverted: min={RSI_HEALTHY_MIN}, max={RSI_HEALTHY_MAX}"
    )


@pytest.mark.config
def test_css_version_is_nonempty_string():
    """CSS_VERSION must be a non-empty string so cache-busting query parameters are always applied."""
    from constants import CSS_VERSION
    assert isinstance(CSS_VERSION, str) and CSS_VERSION.strip(), (
        f"CSS_VERSION must be a non-empty string, got {CSS_VERSION!r}"
    )


# ── Indicator functions exist and are callable ───────────────────────────────

@pytest.mark.config
def test_indicators_module_exports_required_functions():
    """quant/indicators.py must export all the canonical indicator functions."""
    from quant import indicators
    required_functions = [
        "compute_rsi",
        "compute_macd",
        "compute_smas",
        "compute_atr",
        "compute_volume_sma",
        "compute_volume_surge",
        "compute_bullish_cross",
    ]
    for fn_name in required_functions:
        assert hasattr(indicators, fn_name), (
            f"quant/indicators.py is missing '{fn_name}' — "
            "this will break any engine that calls it"
        )
        assert callable(getattr(indicators, fn_name)), (
            f"indicators.{fn_name} is not callable"
        )


# ── news.news_feed_engine: _label_from_score ───────────────────────────────────────

@pytest.mark.utils
def test_label_from_score_positive():
    """Scores above 0.15 must map to 'positive'."""
    from news.news_feed_engine import _label_from_score
    assert _label_from_score(0.16) == "positive"
    assert _label_from_score(0.5)  == "positive"
    assert _label_from_score(1.0)  == "positive"


@pytest.mark.utils
def test_label_from_score_negative():
    """Scores below -0.15 must map to 'negative'."""
    from news.news_feed_engine import _label_from_score
    assert _label_from_score(-0.16) == "negative"
    assert _label_from_score(-0.5)  == "negative"
    assert _label_from_score(-1.0)  == "negative"


@pytest.mark.utils
def test_label_from_score_neutral_boundary():
    """Scores in [-0.15, 0.15] inclusive boundaries must map to 'neutral'."""
    from news.news_feed_engine import _label_from_score
    assert _label_from_score(0.0)   == "neutral"
    assert _label_from_score(0.15)  == "neutral"
    assert _label_from_score(-0.15) == "neutral"
    assert _label_from_score(0.14)  == "neutral"
    assert _label_from_score(-0.14) == "neutral"


@pytest.mark.utils
def test_label_from_score_exact_boundary_positive():
    """0.151 is just over threshold — must be 'positive', 0.15 must be 'neutral'."""
    from news.news_feed_engine import _label_from_score
    assert _label_from_score(0.151) == "positive"
    assert _label_from_score(0.15)  == "neutral"


@pytest.mark.utils
def test_label_from_score_exact_boundary_negative():
    """-0.151 is just under threshold — must be 'negative', -0.15 must be 'neutral'."""
    from news.news_feed_engine import _label_from_score
    assert _label_from_score(-0.151) == "negative"
    assert _label_from_score(-0.15)  == "neutral"


# ---------------------------------------------------------------------------
# utils.clamp_beta
# ---------------------------------------------------------------------------

@pytest.mark.utils
def test_clamp_beta_normal_value():
    from utils import clamp_beta
    assert clamp_beta(1.2) == pytest.approx(1.2)


@pytest.mark.utils
def test_clamp_beta_clamps_high():
    from utils import clamp_beta
    assert clamp_beta(3.0) == pytest.approx(2.0)


@pytest.mark.utils
def test_clamp_beta_clamps_low():
    from utils import clamp_beta
    assert clamp_beta(0.1) == pytest.approx(0.5)


@pytest.mark.utils
def test_clamp_beta_scales_a_negative_beta_by_its_size():
    from utils import clamp_beta
    assert clamp_beta(-3.83) == pytest.approx(2.0)
    assert clamp_beta(-1.2) == pytest.approx(1.2)
    assert clamp_beta(-0.209) == pytest.approx(0.5)


@pytest.mark.utils
def test_clamp_beta_none_returns_default():
    from utils import clamp_beta
    assert clamp_beta(None) == pytest.approx(1.0)


@pytest.mark.utils
def test_clamp_beta_empty_string_returns_default():
    from utils import clamp_beta
    assert clamp_beta("") == pytest.approx(1.0)


@pytest.mark.utils
def test_clamp_beta_non_numeric_string_returns_default():
    from utils import clamp_beta
    assert clamp_beta("bad") == pytest.approx(1.0)


@pytest.mark.utils
def test_clamp_beta_custom_bounds():
    from utils import clamp_beta
    assert clamp_beta(0.0, lo=0.2, hi=1.5) == pytest.approx(0.2)
    assert clamp_beta(2.0, lo=0.2, hi=1.5) == pytest.approx(1.5)


@pytest.mark.utils
def test_clamp_beta_exact_boundary_not_clamped():
    from utils import clamp_beta
    assert clamp_beta(0.5) == pytest.approx(0.5)
    assert clamp_beta(2.0) == pytest.approx(2.0)


# ── Requirements drift detection ──────────────────────────────────────────────

def _installed_version(pkg):
    import importlib.metadata
    return importlib.metadata.version(pkg)


@pytest.mark.utils
def test_check_requirements_drift_no_mismatch_for_satisfied_exact_pin(tmp_path):
    from utils import check_requirements_drift
    version = _installed_version("pytest")
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(f"pytest=={version}\n")
    assert check_requirements_drift(str(req_file)) == []


@pytest.mark.utils
def test_check_requirements_drift_detects_exact_pin_mismatch(tmp_path):
    from utils import check_requirements_drift
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("pytest==0.0.0.dev0\n")
    mismatches = check_requirements_drift(str(req_file))
    assert len(mismatches) == 1
    assert "pytest" in mismatches[0]
    assert "0.0.0.dev0" in mismatches[0]


@pytest.mark.utils
def test_check_requirements_drift_no_mismatch_for_satisfied_floor(tmp_path):
    from utils import check_requirements_drift
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("pytest>=0.0.1\n")
    assert check_requirements_drift(str(req_file)) == []


@pytest.mark.utils
def test_check_requirements_drift_detects_floor_violation(tmp_path):
    from utils import check_requirements_drift
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("pytest>=9999.0.0\n")
    mismatches = check_requirements_drift(str(req_file))
    assert len(mismatches) == 1
    assert "pytest" in mismatches[0]
    assert "9999.0.0" in mismatches[0]


@pytest.mark.utils
def test_check_requirements_drift_detects_missing_package(tmp_path):
    from utils import check_requirements_drift
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("this-package-does-not-exist-anywhere==1.0.0\n")
    mismatches = check_requirements_drift(str(req_file))
    assert len(mismatches) == 1
    assert "not installed" in mismatches[0]


@pytest.mark.utils
def test_check_requirements_drift_ignores_unpinned_package(tmp_path):
    from utils import check_requirements_drift
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("pytest\n")
    assert check_requirements_drift(str(req_file)) == []


@pytest.mark.utils
def test_check_requirements_drift_ignores_comments_and_blank_lines(tmp_path):
    from utils import check_requirements_drift
    version = _installed_version("pytest")
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(f"# a comment\n\npytest=={version}  # inline comment\n")
    assert check_requirements_drift(str(req_file)) == []


@pytest.mark.utils
def test_check_requirements_drift_missing_file_returns_empty_list(tmp_path):
    from utils import check_requirements_drift
    assert check_requirements_drift(str(tmp_path / "does_not_exist.txt")) == []


@pytest.mark.utils
def test_notify_requirements_drift_sends_notification_on_mismatch(monkeypatch):
    import shlex
    import utils
    monkeypatch.setattr(utils, "check_requirements_drift", lambda: ["pytest: installed 1.0, requirements.lock pins ==2.0"])
    calls = []
    monkeypatch.setattr("notifications.notification_engine.notify", lambda *a, **kw: calls.append((a, kw)))
    utils.notify_requirements_drift()
    assert len(calls) == 1
    assert calls[0][0][0] == "system_update_status"
    assert "pytest" in calls[0][0][2]
    assert shlex.join(utils.pip_install_command()) in calls[0][0][2]


@pytest.mark.utils
def test_pip_install_command_uses_the_running_interpreter_and_hashed_lock():
    """The hand-run fallback must not depend on venv/bin/pip or `activate`, which stay stale when a venv is moved."""
    import utils
    command = utils.pip_install_command()
    assert command[:6] == [sys.executable, "-m", "pip", "install", "--require-hashes", "-r"]
    assert command[6] == str(Path(utils.__file__).resolve().parent / "requirements.lock")


@pytest.mark.utils
def test_check_requirements_drift_reads_hashed_lock_syntax(tmp_path):
    """Continuation lines, --hash options and `# via` comments of a --generate-hashes lock must not be mistaken for packages."""
    from utils import check_requirements_drift
    version = _installed_version("pytest")
    lock = tmp_path / "requirements.lock"
    lock.write_text(
        "# This file was autogenerated by uv\n"
        f"pytest=={version} \\\n"
        "    --hash=sha256:" + "0" * 64 + " \\\n"
        "    --hash=sha256:" + "1" * 64 + "\n"
        "    # via -r requirements.txt\n"
    )
    assert check_requirements_drift(str(lock)) == []
    lock.write_text(f"pytest==0.0.0.dev0 \\\n    --hash=sha256:{'0' * 64}\n")
    mismatches = check_requirements_drift(str(lock))
    assert len(mismatches) == 1
    assert "requirements.lock pins ==0.0.0.dev0" in mismatches[0]


@pytest.mark.utils
def test_check_requirements_drift_honours_environment_markers(tmp_path):
    """A pin whose marker is false here (another platform or interpreter) is not a missing package."""
    from utils import check_requirements_drift
    lock = tmp_path / "requirements.lock"
    lock.write_text(
        "this-package-does-not-exist-anywhere==1.0.0 ; sys_platform == 'win32'\n"
        "this-package-also-does-not-exist==1.0.0 ; python_full_version < '3.0'\n"
    )
    assert check_requirements_drift(str(lock)) == []
    lock.write_text("this-package-does-not-exist-anywhere==1.0.0 ; python_full_version >= '3.0'\n")
    assert "not installed" in check_requirements_drift(str(lock))[0]


@pytest.mark.utils
def test_requirements_lock_covers_every_requirement_and_is_fully_hashed():
    """The lock is what CI, prod and drift detection install, so it must satisfy requirements.txt and carry a hash for every pin."""
    import re
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    import utils

    lock_text = utils.requirements_lock_path().read_text()
    pins = {}
    for block in re.split(r"\n(?=[A-Za-z0-9])", lock_text):
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)", block)
        if not m:
            continue
        assert "--hash=sha256:" in block, f"{m.group(1)} has no hash in requirements.lock"
        pins[canonicalize_name(m.group(1))] = Version(m.group(2))

    requirements_txt = Path(utils.__file__).resolve().parent / "requirements.txt"
    for raw in requirements_txt.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        req = Requirement(line)
        name = canonicalize_name(req.name)
        assert name in pins, f"{req.name} is in requirements.txt but not in requirements.lock; regenerate the lock"
        assert req.specifier.contains(pins[name], prereleases=True), (
            f"requirements.lock pins {req.name}=={pins[name]}, which requirements.txt ({req.specifier}) excludes; regenerate the lock"
        )


@pytest.mark.utils
def test_notify_requirements_drift_noop_when_no_mismatch(monkeypatch):
    import utils
    monkeypatch.setattr(utils, "check_requirements_drift", lambda: [])
    calls = []
    monkeypatch.setattr("notifications.notification_engine.notify", lambda *a, **kw: calls.append((a, kw)))
    utils.notify_requirements_drift()
    assert calls == []


@pytest.mark.config
def test_performance_settings_merge_and_reload(tmp_path, monkeypatch):
    import config

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config, "SECRETS_PATH", config_path)
    config_path.write_text(json.dumps({"PERFORMANCE": {"FX_FRESH_SECONDS": 120}}))
    first = config.load_config()["PERFORMANCE"]
    assert first["FX_FRESH_SECONDS"] == 120
    assert first["FX_MAX_USABLE_SECONDS"] == 604800
    config_path.write_text(json.dumps({"PERFORMANCE": {"FX_FRESH_SECONDS": 300, "FX_MAX_USABLE_SECONDS": 3600}}))
    assert config.load_config()["PERFORMANCE"]["FX_FRESH_SECONDS"] == 300
    assert config.load_config()["PERFORMANCE"]["FX_MAX_USABLE_SECONDS"] == 3600


@pytest.mark.parametrize("settings", [{"FX_FRESH_SECONDS": -1}, {"HA_FX_MAX_AGE_SECONDS": "3600"}, {"FX_FRESH_SECONDS": "600"}, {"FX_FRESH_SECONDS": 100, "FX_MAX_USABLE_SECONDS": 50}])
def test_invalid_performance_settings_reset_only_performance_section(tmp_path, monkeypatch, settings):
    import config

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"BASE_CURRENCY": "USD", "USER_TIMEZONE": "America/New_York", "PERFORMANCE": settings}))
    monkeypatch.setattr(config, "SECRETS_PATH", config_path)
    loaded = config.load_config()
    assert loaded["PERFORMANCE"] == config.DEFAULT_CONFIG["PERFORMANCE"]
    assert loaded["BASE_CURRENCY"] == "USD"
    assert loaded["USER_TIMEZONE"] == "America/New_York"


@pytest.mark.config
def test_sanitize_floats_nan_replaced_with_none():
    from utils import sanitize_floats
    assert sanitize_floats(float("nan")) is None


@pytest.mark.config
def test_sanitize_floats_inf_replaced_with_none():
    from utils import sanitize_floats
    assert sanitize_floats(float("inf")) is None


@pytest.mark.config
def test_sanitize_floats_negative_inf_replaced_with_none():
    from utils import sanitize_floats
    assert sanitize_floats(float("-inf")) is None


@pytest.mark.config
def test_sanitize_floats_finite_float_unchanged():
    from utils import sanitize_floats
    assert sanitize_floats(3.14) == pytest.approx(3.14)


@pytest.mark.config
def test_sanitize_floats_dict_values_sanitized():
    from utils import sanitize_floats
    result = sanitize_floats({"a": float("nan"), "b": 1.5})
    assert result["a"] is None
    assert result["b"] == pytest.approx(1.5)


@pytest.mark.config
def test_sanitize_floats_list_values_sanitized():
    from utils import sanitize_floats
    result = sanitize_floats([float("nan"), 2.0, float("inf")])
    assert result[0] is None
    assert result[1] == pytest.approx(2.0)
    assert result[2] is None


@pytest.mark.config
def test_sanitize_floats_nested_structure_sanitized():
    from utils import sanitize_floats
    result = sanitize_floats({"a": [float("nan"), {"b": float("inf")}]})
    assert result["a"][0] is None
    assert result["a"][1]["b"] is None


@pytest.mark.config
def test_sanitize_floats_non_float_passthrough():
    from utils import sanitize_floats
    assert sanitize_floats("string") == "string"
    assert sanitize_floats(42) == 42
    assert sanitize_floats(None) is None


# ── Runtime file permissions (SEC 2/27, S1-10) ────────────────────────────────

def _mode(path) -> int:
    import os
    import stat
    return stat.S_IMODE(os.lstat(path).st_mode)


def _make_project_tree(root):
    import os
    (root / "data" / "historical").mkdir(parents=True)
    (root / "models").mkdir()
    (root / "logs").mkdir()
    files = {
        "env": root / ".env",
        "config": root / "config.json",
        "parquet": root / "data" / "historical" / "AAPL.parquet",
        "db": root / "data" / "analysis.db",
        "model": root / "models" / "ml_ensemble.joblib",
        "log": root / "logs" / "app.log",
    }
    for path in files.values():
        path.write_text("x")
        os.chmod(path, 0o666)
    os.chmod(root, 0o775)
    for sub in (root / "data", root / "data" / "historical", root / "models", root / "logs"):
        os.chmod(sub, 0o775)
    return files


@pytest.mark.config
def test_harden_runtime_permissions_tightens_secrets_and_write_bits(tmp_path):
    from utils import harden_runtime_permissions
    files = _make_project_tree(tmp_path)

    harden_runtime_permissions(tmp_path)

    assert _mode(tmp_path) == 0o700
    assert _mode(files["env"]) == 0o600
    assert _mode(files["config"]) == 0o600
    assert _mode(files["parquet"]) == 0o644
    assert _mode(files["db"]) == 0o644
    assert _mode(files["model"]) == 0o644
    assert _mode(tmp_path / "data") == 0o755
    assert _mode(tmp_path / "data" / "historical") == 0o755
    assert _mode(tmp_path / "models") == 0o755
    assert _mode(files["log"]) == 0o666
    assert _mode(tmp_path / "logs") == 0o775


@pytest.mark.config
def test_harden_runtime_permissions_never_follows_symlinks(tmp_path):
    import os
    from utils import harden_runtime_permissions
    project = tmp_path / "project"
    outside = tmp_path / "outside.bin"
    project.mkdir()
    outside.write_text("x")
    os.chmod(outside, 0o666)
    (project / "data").mkdir()
    (project / "data" / "link.bin").symlink_to(outside)
    (project / "data" / "linkdir").symlink_to(tmp_path, target_is_directory=True)

    harden_runtime_permissions(project)

    assert _mode(outside) == 0o666


@pytest.mark.config
def test_harden_runtime_permissions_is_idempotent_and_tolerates_missing_paths(tmp_path):
    from utils import harden_runtime_permissions
    project = tmp_path / "empty_project"
    project.mkdir()

    harden_runtime_permissions(project)
    harden_runtime_permissions(project)

    assert _mode(project) == 0o700


@pytest.mark.config
def test_harden_runtime_permissions_reports_unchangeable_path_and_continues(tmp_path, monkeypatch, caplog):
    import os
    import logging
    import utils
    files = _make_project_tree(tmp_path)
    real_chmod = os.chmod

    def flaky_chmod(path, mode, *a, **kw):
        if str(path).endswith("analysis.db"):
            raise PermissionError(1, "Operation not permitted")
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(utils.os, "chmod", flaky_chmod)
    with caplog.at_level(logging.WARNING, logger="utils"):
        utils.harden_runtime_permissions(tmp_path)

    assert _mode(files["db"]) == 0o666
    assert _mode(files["parquet"]) == 0o644
    assert any("Could not tighten permissions on 1 path" in r.getMessage() for r in caplog.records)


@pytest.mark.config
def test_config_json_is_created_private_under_a_loose_umask(tmp_path, monkeypatch):
    import os
    import config
    monkeypatch.setattr(config, "SECRETS_PATH", tmp_path / "config.json")
    previous = os.umask(0o000)
    try:
        config.load_config()
        assert _mode(tmp_path / "config.json") == 0o600

        config.update_config_atomic({"BASE_CURRENCY": "USD"})
        assert _mode(tmp_path / "config.json") == 0o600
        assert not (tmp_path / "config.tmp").exists()
    finally:
        os.umask(previous)


@pytest.mark.config
def test_set_key_creates_env_file_private_under_a_loose_umask(tmp_path):
    import os
    from dotenv import set_key
    previous = os.umask(0o000)
    try:
        set_key(str(tmp_path / ".env"), "API_KEY", "secret")
    finally:
        os.umask(previous)
    assert _mode(tmp_path / ".env") == 0o600


@pytest.mark.config
def test_lifespan_hardens_permissions_before_database_init():
    from pathlib import Path
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import config
    order = []
    with (
        patch("main.run_yfinance_smoke_test"),
        patch("main.start_scheduler"),
        patch("main.reload_scheduler"),
        patch("main.shutdown_scheduler"),
        patch("main.resume_interrupted_scans"),
        patch("main.clean_interrupted_backup"),
        patch("main.start_model_compatibility_guard"),
        patch("main.init_db", side_effect=lambda: order.append("init_db")),
        patch("main.harden_runtime_permissions", side_effect=lambda base: order.append(("harden", Path(base)))),
    ):
        import main
        with TestClient(main.app, raise_server_exceptions=False):
            pass
    assert order == [("harden", config.BASE_DIR), "init_db"]


@pytest.mark.config
def test_safe_http_url_accepts_only_absolute_web_links():
    """safe_http_url() guards Yahoo's `website` before it becomes an href: a `javascript:` value is clickable, and browsers drop tab/CR/LF before reading the scheme."""
    from utils import safe_http_url
    for good in ("https://example.com", "http://example.com/a?b=1", "https://sub.example.co.uk:8443/x"):
        assert safe_http_url(good) == good
    assert safe_http_url("  https://example.com  ") == "https://example.com"
    for bad in (
        None, "", 5, "javascript:alert(1)", "JavaScript:alert(1)", "java\tscript:alert(1)",
        "data:text/html,x", "vbscript:x", "//example.com", "example.com", "/path", "https://",
        "https://exa\nmple.com", "ftp://example.com",
    ):
        assert safe_http_url(bad) is None, repr(bad)


@pytest.mark.config
def test_clean_display_text_makes_third_party_text_one_capped_line():
    """clean_display_text() is the guard for publisher text handed to an MCP client: no line breaks, control or format characters, a hard length cap, None when nothing is left."""
    from utils import clean_display_text
    assert clean_display_text("  a\r\n\tb \x00c\u202ed\u200be  ", 50) == "a b cde"
    assert clean_display_text("x" * 30, 10) == "x" * 9 + "…"
    assert clean_display_text("x" * 10, 10) == "x" * 10
    assert clean_display_text(12, 5) == "12"
    for empty in (None, "", "   \n\t", "\x00\u200b"):
        assert clean_display_text(empty, 10) is None


def test_repair_feed_summary_joins_a_split_decimal_and_the_glued_heading_only():
    from utils import repair_feed_summary
    assert repair_feed_summary("Key TakeawaysAlphabet is worth $3. 34 trillion against $3.") == "Key Takeaways Alphabet is worth $3.34 trillion against $3."
    assert repair_feed_summary("revenue rose 39% to $782. 5 million, up 15. 5% and 1,234. 5 units") == "revenue rose 39% to $782.5 million, up 15.5% and 1,234.5 units"
    assert repair_feed_summary("It ended in 2025. 3 analysts disagreed. 12 more agreed.") == "It ended in 2025. 3 analysts disagreed. 12 more agreed."
    assert repair_feed_summary("Key Takeaways: fine") == "Key Takeaways: fine"
    assert repair_feed_summary(None) == ""


def test_publisher_from_url_is_the_host_without_www():
    from utils import publisher_from_url
    assert publisher_from_url("https://www.fool.com/investing/x?.tsrc=rss") == "fool.com"
    assert publisher_from_url("https://247wallst.com/a") == "247wallst.com"
    assert publisher_from_url("https://finance.yahoo.com/m/1/x.html") == "finance.yahoo.com"
    assert publisher_from_url("") == "" and publisher_from_url(None) == "" and publisher_from_url("not a url") == ""


class TestSettingsBlockShapeValidators:
    def test_xray_targets_accept_a_new_band_name_and_a_negative_unbounded_threshold(self):
        import config
        value = {
            "country_concentration": {"Germany": {"min": None, "max": 10}},
            "risk_metric_targets": {"portfolio_beta_min": -0.5},
        }
        assert config.validate_xray_targets(value) is value

    def test_xray_targets_cap_the_number_of_band_names(self):
        import config
        too_many = {f"Country {i}": {"max": 1} for i in range(config.XRAY_BAND_NAMES_MAX + 1)}
        with pytest.raises(ValueError, match="more than"):
            config.validate_xray_targets({"country_concentration": too_many})

    def test_xray_targets_reject_non_finite_numbers(self):
        import config
        with pytest.raises(ValueError):
            config.validate_xray_targets({"sector_targets": {"Technology": {"max": float("inf")}}})

    def test_every_default_xray_target_passes_its_own_validator(self):
        import config
        assert config.validate_xray_targets(config.DEFAULT_CONFIG["XRAY_TARGETS"])


@pytest.fixture
def private_config(tmp_path):
    import config as _config
    original_path = _config.SECRETS_PATH
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"HOME_EXCHANGE": "NYSE"}))
    _config.SECRETS_PATH = path
    _config._clear_config_cache()
    yield _config, path
    _config.SECRETS_PATH = original_path
    _config._clear_config_cache()


@pytest.mark.config
def test_load_config_hands_each_caller_an_independent_copy(private_config):
    """Mutating a returned config (top level or nested) must never reach the next caller."""
    _config, _ = private_config
    first = _config.load_config()
    expected = json.loads(json.dumps(first))
    first["HOME_EXCHANGE"] = "TAMPERED"
    first["SCHEDULING"]["TAMPERED"] = True
    first["IGNORED_TICKERS"].append("TAMPERED")
    second = _config.load_config()
    assert json.loads(json.dumps(second)) == expected


@pytest.mark.config
def test_load_config_parses_the_file_once_until_it_changes(private_config):
    _config, path = private_config
    with patch.object(_config, "_read_config", wraps=_config._read_config) as read:
        assert _config.load_config()["HOME_EXCHANGE"] == "NYSE"
        assert _config.load_config()["HOME_EXCHANGE"] == "NYSE"
        assert read.call_count == 1
        path.write_text(json.dumps({"HOME_EXCHANGE": "LSE", "SERVER_URL": "http://changed"}))
        assert _config.load_config()["HOME_EXCHANGE"] == "LSE"
        assert read.call_count == 2


@pytest.mark.config
def test_update_config_atomic_clears_the_cache_even_when_the_file_signature_repeats(private_config, monkeypatch):
    """A same-size rewrite that recycles the inode and mtime tick must not serve the previous config."""
    _config, _ = private_config
    monkeypatch.setattr(_config, "_config_signature", lambda: ("fixed",))
    _config.update_config_atomic({"HOME_EXCHANGE": "NYS"})
    assert _config.load_config()["HOME_EXCHANGE"] == "NYS"
    _config.update_config_atomic({"HOME_EXCHANGE": "LSE"})
    assert _config.load_config()["HOME_EXCHANGE"] == "LSE"


@pytest.mark.config
def test_load_config_does_not_cache_a_failed_read(private_config):
    _config, path = private_config
    path.write_text("{this is not valid json}")
    assert _config.load_config()["HOME_EXCHANGE"] == _config.DEFAULT_CONFIG["HOME_EXCHANGE"]
    assert _config._config_cache is None
    path.write_text(json.dumps({"HOME_EXCHANGE": "ASX", "SERVER_URL": "http://fixed"}))
    assert _config.load_config()["HOME_EXCHANGE"] == "ASX"


def test_count_request_event_counts_inside_a_request_and_ignores_outside_one():
    from utils import _request_counts, count_request_event
    count_request_event("outside")
    counts = {}
    token = _request_counts.set(counts)
    try:
        count_request_event("anchor_hit")
        count_request_event("anchor_hit")
        count_request_event("anchor_miss")
    finally:
        _request_counts.reset(token)
    assert counts == {"anchor_hit": 2, "anchor_miss": 1}


class TestCachedFundamentalsExtra:
    def _dump(self, tmp_path, monkeypatch, name, payload):
        import json

        import config as _config

        monkeypatch.setattr(_config, "FUNDAMENTALS_DIR", tmp_path)
        (tmp_path / f"{name}.json").write_text(payload if isinstance(payload, str) else json.dumps(payload))

    def test_reads_raw_numbers_net_cash_and_the_ex_dividend_date(self, tmp_path, monkeypatch):
        from utils import cached_fundamentals_extra
        self._dump(tmp_path, monkeypatch, "ZZFX", {
            "marketCap": 2.5e9, "totalCash": 900, "totalDebt": 400, "financialCurrency": "USD", "exDividendDate": 1781740800, "dividendYield": 2.1,
            "fullTimeEmployees": 1200, "website": "https://example.com", "payoutRatio": 0.37, "longName": "Invesco EQQQ NASDAQ-100 UCITS ETF",
        })
        extra = cached_fundamentals_extra("ZZFX")
        assert (extra["market_cap"], extra["net_cash"], extra["financial_currency"], extra["payout_ratio"]) == (2.5e9, 500, "USD", 0.37)
        assert (extra["ex_dividend_date"], extra["full_time_employees"], extra["website"]) == ("2026-06-18", 1200, "https://example.com")
        assert extra["long_name"] == "Invesco EQQQ NASDAQ-100 UCITS ETF"
        assert extra["free_cash_flow"] is None and extra["roa"] is None

    @pytest.mark.parametrize("over_age", [False, True])
    def test_an_over_age_dump_answers_identity_only(self, tmp_path, monkeypatch, over_age):
        import os
        import time

        from constants import FUNDAMENTALS_MAX_AGE_DAYS
        from utils import cached_fundamentals_extra
        self._dump(tmp_path, monkeypatch, "ZZFX", {
            "marketCap": 2.5e9, "totalCash": 900, "totalDebt": 400, "financialCurrency": "USD", "exDividendDate": 1781740800,
            "fullTimeEmployees": 1200, "website": "https://example.com", "payoutRatio": 0.37, "longName": "Test Co plc",
        })
        written = time.time() - (FUNDAMENTALS_MAX_AGE_DAYS + (1 if over_age else -1)) * 86400
        os.utime(tmp_path / "ZZFX.json", (written, written))

        extra = cached_fundamentals_extra("ZZFX")

        assert (extra["long_name"], extra["website"], extra["financial_currency"]) == ("Test Co plc", "https://example.com", "USD")
        figures = {key: value for key, value in extra.items() if key not in ("long_name", "website", "financial_currency")}
        if over_age:
            assert all(value is None for value in figures.values()), figures
        else:
            assert (figures["market_cap"], figures["net_cash"], figures["payout_ratio"]) == (2.5e9, 500, 0.37)

    @pytest.mark.parametrize("info, expected", [
        ({}, (80, 7, "2026-06-30")),
        ({"sector": "Financial Services"}, (None, None, None)),
        ({"trailingCashFlowStatement": None, "freeCashflow": 150}, (None, None, None)),
    ], ids=["statement", "lender", "estimate only"])
    def test_cash_flow_figures_come_from_the_statement_only(self, tmp_path, monkeypatch, info, expected):
        from utils import cached_fundamentals_extra
        statement = {"fetched_at": "2026-06-30 00:00:00", "quarter": None, "as_of": "2026-06-30",
                     "free_cash_flow": 80, "operating_cash_flow": 100, "capital_expenditure": -20, "stock_compensation": 7}
        self._dump(tmp_path, monkeypatch, "ZZFX", {"trailingCashFlowStatement": statement, "freeCashflow": 999, **info})
        extra = cached_fundamentals_extra("ZZFX")
        assert (extra["free_cash_flow"], extra["stock_compensation"], extra["cash_flow_as_of"]) == expected

    def test_net_cash_is_null_when_either_side_is_missing(self, tmp_path, monkeypatch):
        from utils import cached_fundamentals_extra
        self._dump(tmp_path, monkeypatch, "ZZFX", {"totalCash": 900})
        assert cached_fundamentals_extra("ZZFX")["net_cash"] is None

    @pytest.mark.parametrize("ticker", ["ZZNOFILE", "../ZZFX", "", None])
    def test_missing_or_unsafe_ticker_is_none(self, tmp_path, monkeypatch, ticker):
        from utils import cached_fundamentals_extra
        self._dump(tmp_path, monkeypatch, "ZZFX", {"marketCap": 1})
        assert cached_fundamentals_extra(ticker) is None

    def test_corrupt_dump_is_none(self, tmp_path, monkeypatch):
        from utils import cached_fundamentals_extra
        self._dump(tmp_path, monkeypatch, "ZZFX", "{not json")
        assert cached_fundamentals_extra("ZZFX") is None

    def test_page_formatter_stays_all_null_without_a_dump_and_formats_with_one(self, tmp_path, monkeypatch):
        from pages import page_helpers
        self._dump(tmp_path, monkeypatch, "ZZFX", {"marketCap": 2.5e9, "totalCash": 900, "totalDebt": 400, "averageVolume": 6772679, "fullTimeEmployees": 1200, "financialCurrency": "USD"})
        shown = page_helpers._load_fundamentals_extra("ZZFX", {"currency": "USD"})
        assert (shown["market_cap_fmt"], shown["net_cash_fmt"], shown["average_volume_fmt"], shown["full_time_employees_fmt"]) == ("$2.50B", "$500", "6.8M", "1,200")
        assert all(value is None for value in page_helpers._load_fundamentals_extra("ZZNOFILE").values())


class TestHasCachedFundamentals:
    def test_true_only_for_a_safe_ticker_whose_dump_exists(self, tmp_path, monkeypatch):
        import config as _config
        from utils import has_cached_fundamentals
        monkeypatch.setattr(_config, "FUNDAMENTALS_DIR", tmp_path)
        (tmp_path / "ZZHAS.json").write_text("{}")
        assert has_cached_fundamentals("ZZHAS") is True
        assert not any(has_cached_fundamentals(t) for t in ("ZZNONE", "../ZZHAS", "", None))


class TestSaveFundamentalsDump:
    OLD = '{"quoteType": "EQUITY", "old": 1}'

    @pytest.fixture
    def dump_dir(self, tmp_path, monkeypatch):
        import config as _config
        monkeypatch.setattr(_config, "FUNDAMENTALS_DIR", tmp_path)
        return tmp_path

    def test_writes_an_answer_carrying_quote_type(self, dump_dir):
        import json
        from datetime import datetime
        from utils import save_fundamentals_dump
        info = {"quoteType": "EQUITY", "when": datetime(2026, 1, 2)}
        assert save_fundamentals_dump("ZZSAVE", info) is True
        assert json.loads((dump_dir / "ZZSAVE.json").read_text()) == {"quoteType": "EQUITY", "when": "2026-01-02 00:00:00"}

    @pytest.mark.parametrize("answer", [None, {}, {"regularMarketPrice": 1}, {"quoteType": ""}])
    def test_a_missing_or_incomplete_answer_keeps_the_old_content_and_mtime(self, dump_dir, answer):
        import os
        from utils import save_fundamentals_dump
        path = dump_dir / "ZZSAVE.json"
        path.write_text(self.OLD)
        os.utime(path, (1_000_000_000, 1_000_000_000))
        assert save_fundamentals_dump("ZZSAVE", answer) is False
        assert path.read_text() == self.OLD
        assert os.path.getmtime(path) == 1_000_000_000

    def test_an_unsafe_ticker_writes_nothing(self, dump_dir):
        from utils import save_fundamentals_dump
        assert save_fundamentals_dump("../ZZSAVE", {"quoteType": "EQUITY"}) is False
        assert not (dump_dir.parent / "ZZSAVE.json").exists()
        assert list(dump_dir.iterdir()) == []


class TestContainedTickerPath:
    def test_returns_the_real_path_for_a_safe_ticker(self, tmp_path):
        from utils import contained_ticker_path
        assert contained_ticker_path(tmp_path, "ZZSAFE", ".parquet") == str(tmp_path.resolve() / "ZZSAFE.parquet")

    def test_refuses_unsafe_tickers(self, tmp_path):
        from utils import contained_ticker_path
        assert not any(contained_ticker_path(tmp_path, t, ".parquet") for t in ("../ZZX", "A/B", "", None, "A" * 65))

    def test_refuses_a_symlink_that_leaves_the_directory(self, tmp_path):
        from utils import contained_ticker_path
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "ZZLINK.parquet").write_text("x")
        root = tmp_path / "root"
        root.mkdir()
        (root / "ZZLINK.parquet").symlink_to(outside / "ZZLINK.parquet")
        assert contained_ticker_path(root, "ZZLINK", ".parquet") is None


class TestSystemdListenFd:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("LISTEN_PID", raising=False)
        monkeypatch.delenv("LISTEN_FDS", raising=False)

    def test_returns_fd_3_for_this_process_with_one_socket(self, monkeypatch):
        import os
        import main
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        monkeypatch.setenv("LISTEN_FDS", "1")
        assert main.systemd_listen_fd() == 3

    def test_none_when_listen_pid_is_another_process(self, monkeypatch):
        import os
        import main
        monkeypatch.setenv("LISTEN_PID", str(os.getpid() + 1))
        monkeypatch.setenv("LISTEN_FDS", "1")
        assert main.systemd_listen_fd() is None

    @pytest.mark.parametrize("fds", [None, "0", "2"])
    def test_none_unless_exactly_one_socket(self, monkeypatch, fds):
        import os
        import main
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        if fds is not None:
            monkeypatch.setenv("LISTEN_FDS", fds)
        assert main.systemd_listen_fd() is None

    def test_none_when_listen_pid_unset(self, monkeypatch):
        import main
        monkeypatch.setenv("LISTEN_FDS", "1")
        assert main.systemd_listen_fd() is None

    def test_uvicorn_serves_on_a_handed_over_socket(self):
        import socket
        import threading
        import time
        import urllib.request
        import uvicorn

        async def asgi(scope, receive, send):
            if scope["type"] != "http":
                return
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"ok"})

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        server = uvicorn.Server(uvicorn.Config(asgi, fd=sock.fileno(), log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while not server.started and time.time() < deadline:
                time.sleep(0.05)
            assert server.started
            url = "http://127.0.0.1:%d/" % sock.getsockname()[1]
            assert urllib.request.urlopen(url, timeout=5).read() == b"ok"
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()


class TestCancelledRequestLogger:
    @staticmethod
    def _drive(inner, scope):
        import asyncio
        from main import CancelledRequestLogger

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            return None

        asyncio.run(CancelledRequestLogger(inner)(scope, receive, send))

    def test_a_cancelled_request_is_logged_with_method_and_path_and_reraised(self, caplog):
        import asyncio
        import logging

        async def inner(scope, receive, send):
            raise asyncio.CancelledError

        scope = {"type": "http", "method": "POST", "path": "/api/slow", "query_string": b"token=secret"}
        with caplog.at_level(logging.WARNING, logger="main"), pytest.raises(asyncio.CancelledError):
            self._drive(inner, scope)
        records = [r for r in caplog.records if "Request cancelled" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        message = records[0].getMessage()
        assert "POST /api/slow" in message
        assert "secret" not in caplog.text and "token=" not in caplog.text

    def test_a_request_that_finishes_logs_nothing(self, caplog):
        import logging
        calls = []

        async def inner(scope, receive, send):
            calls.append(scope["path"])

        with caplog.at_level(logging.WARNING, logger="main"):
            self._drive(inner, {"type": "http", "method": "GET", "path": "/ok", "query_string": b""})
        assert calls == ["/ok"]
        assert "Request cancelled" not in caplog.text

    def test_other_errors_propagate_without_a_cancel_log(self, caplog):
        import logging

        async def inner(scope, receive, send):
            raise RuntimeError("boom")

        with caplog.at_level(logging.WARNING, logger="main"), pytest.raises(RuntimeError):
            self._drive(inner, {"type": "http", "method": "GET", "path": "/x", "query_string": b""})
        assert "Request cancelled" not in caplog.text

    def test_non_http_scopes_pass_through_untouched(self, caplog):
        import asyncio
        import logging
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])
            raise asyncio.CancelledError

        with caplog.at_level(logging.WARNING, logger="main"), pytest.raises(asyncio.CancelledError):
            self._drive(inner, {"type": "websocket", "path": "/ws"})
        assert seen == ["websocket"]
        assert "Request cancelled" not in caplog.text

    @pytest.fixture(autouse=True)
    def _clean_registry(self):
        from main import CancelledRequestLogger
        CancelledRequestLogger._in_flight.clear()
        yield
        CancelledRequestLogger._in_flight.clear()

    def test_finished_and_cancelled_requests_leave_the_registry_empty(self):
        import asyncio
        from main import CancelledRequestLogger

        async def done(scope, receive, send):
            return None

        async def cancelled(scope, receive, send):
            raise asyncio.CancelledError

        self._drive(done, {"type": "http", "method": "GET", "path": "/ok", "query_string": b""})
        assert CancelledRequestLogger._in_flight == {}
        with pytest.raises(asyncio.CancelledError):
            self._drive(cancelled, {"type": "http", "method": "GET", "path": "/c", "query_string": b""})
        assert CancelledRequestLogger._in_flight == {}

    def test_log_in_flight_names_a_running_request_without_its_query_string(self, caplog):
        import asyncio
        import logging
        from main import CancelledRequestLogger

        async def scenario():
            release = asyncio.Event()

            async def inner(scope, receive, send):
                await release.wait()

            async def receive():
                return {"type": "http.request"}

            async def send(message):
                return None

            scope = {"type": "http", "method": "POST", "path": "/api/slow", "query_string": b"token=secret"}
            task = asyncio.ensure_future(CancelledRequestLogger(inner)(scope, receive, send))
            await asyncio.sleep(0)
            assert len(CancelledRequestLogger._in_flight) == 1
            CancelledRequestLogger.log_in_flight()
            release.set()
            await task

        with caplog.at_level(logging.WARNING, logger="main"):
            asyncio.run(scenario())
        records = [r for r in caplog.records if "still running at shutdown" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "POST /api/slow" in records[0].getMessage()
        assert "secret" not in caplog.text and "token=" not in caplog.text
        assert CancelledRequestLogger._in_flight == {}

    def test_log_in_flight_is_silent_when_nothing_is_running(self, caplog):
        import logging
        from main import CancelledRequestLogger

        with caplog.at_level(logging.WARNING, logger="main"):
            CancelledRequestLogger.log_in_flight()
        assert "still running at shutdown" not in caplog.text

    def test_a_lifespan_scope_is_passed_through_and_not_registered(self):
        from main import CancelledRequestLogger
        seen = []

        async def inner(scope, receive, send):
            seen.append((scope["type"], dict(CancelledRequestLogger._in_flight)))

        self._drive(inner, {"type": "lifespan"})
        assert seen == [("lifespan", {})]
        assert CancelledRequestLogger._in_flight == {}

    def test_the_middleware_is_installed_and_shutdown_uses_the_constant(self):
        import main
        from constants import GRACEFUL_SHUTDOWN_SECONDS

        assert any(m.cls is main.CancelledRequestLogger for m in main.app.user_middleware)
        assert f"timeout_graceful_shutdown={GRACEFUL_SHUTDOWN_SECONDS}" not in Path(main.__file__).read_text()
        assert "timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS" in Path(main.__file__).read_text()


class TestFormatCurrency:

    def test_usd_uses_dollar_symbol(self):
        assert format_currency(1234.56, "USD") == "$1,234.56"

    def test_gbp_uses_pound_symbol(self):
        assert format_currency(500.0, "GBP") == "£500.00"

    def test_eur_uses_euro_symbol(self):
        assert format_currency(99.99, "EUR") == "€99.99"

    def test_gbp_pence_scaled_and_converted(self):
        """GBp (pence) is divided by 100 and rendered as GBP."""
        result = format_currency(12345.0, "GBp")
        assert result == "£123.45"

    def test_unknown_currency_uses_3_letter_code(self):
        result = format_currency(42.5, "JPY")
        assert result == "42.50 JPY"

    def test_none_price_returns_na(self):
        assert format_currency(None, "USD") == "N/A"

    @pytest.mark.parametrize("currency", [None, ""])
    def test_an_unknown_currency_shows_the_bare_number(self, currency):
        assert format_currency(1234.5, currency) == "1,234.50"

    def test_thousands_separator_applied(self):
        assert format_currency(1_000_000.0, "USD") == "$1,000,000.00"

    def test_gbp_pence_zero(self):
        assert format_currency(0.0, "GBp") == "£0.00"


class TestPriceInMajorUnit:

    def test_pence_codes_divided_by_100(self):
        assert price_in_major_unit(150.0, "GBp") == 1.5
        assert price_in_major_unit(50.0, "GBX") == 0.5

    def test_other_currencies_unchanged(self):
        assert price_in_major_unit(150.0, "GBP") == 150.0
        assert price_in_major_unit(0.0004, "USD") == 0.0004
        assert price_in_major_unit(7.0, None) == 7.0


def test_listing_name_skips_empty_and_ticker_equal_names():
    from utils import listing_name
    assert listing_name({"shortName": " 0pabc.l ", "longName": "Real Name"}, "0PABC.L") == "Real Name"
    assert listing_name({"shortName": "Short", "longName": "Long"}, "ABC") == "Short"
    assert listing_name({"shortName": "", "longName": None}, "ABC") is None
    assert listing_name({"shortName": "ABC"}, "ABC") is None
    assert listing_name({}, "ABC") is None


def test_listing_identity_defaults_only_for_suffixless_tickers():
    from utils import listing_identity
    assert listing_identity({}, "ABC") == ("EQUITY", "USD")
    assert listing_identity({"quoteType": None, "currency": None}, "ABC") == ("EQUITY", "USD")
    for ticker in ("ABC.L", "ABC.DE"):
        assert listing_identity({}, ticker) == (None, None)


def test_listing_identity_passes_present_values_through():
    from utils import listing_identity
    for ticker in ("ABC", "ABC.L", "ABC.DE"):
        assert listing_identity({"quoteType": "ETF", "currency": "GBp"}, ticker) == ("ETF", "GBp")
    assert listing_identity({"currency": "EUR"}, "ABC.DE") == (None, "EUR")
    assert listing_identity({"quoteType": "ETF"}, "ABC") == ("ETF", "USD")


def test_listing_identity_gives_an_index_no_default_currency():
    from utils import listing_identity
    assert listing_identity({}, "^KS11") == ("EQUITY", None)
    assert listing_identity({"quoteType": "INDEX", "currency": ""}, "^KS11") == ("INDEX", None)


def test_listing_identity_keeps_the_currency_yahoo_sends_for_an_index():
    from utils import listing_identity
    assert listing_identity({"quoteType": "INDEX", "currency": "KRW"}, "^KS11") == ("INDEX", "KRW")


def test_listing_identity_treats_empty_string_as_missing():
    from utils import listing_identity
    assert listing_identity({"quoteType": "", "currency": ""}, "ABC") == ("EQUITY", "USD")
    assert listing_identity({"quoteType": "", "currency": ""}, "ABC.L") == (None, None)


class TestDataSourcesConfig:
    def _defaults(self):
        import copy
        from constants import DATA_SOURCE_LIMIT_DEFAULTS
        return copy.deepcopy(DATA_SOURCE_LIMIT_DEFAULTS)

    @pytest.mark.config
    def test_the_defaults_validate_and_are_the_default_config_section(self):
        import config
        defaults = self._defaults()
        assert config.validate_data_sources(defaults) == defaults
        assert config.DEFAULT_CONFIG["DATA_SOURCES"] == defaults
        assert defaults["lsedata"]["enabled"] is True
        assert defaults["finviz"] == {"enabled": True, "calls_per_minute": 13}

    @pytest.mark.config
    def test_the_validator_returns_a_copy(self):
        import config
        defaults = self._defaults()
        result = config.validate_data_sources(defaults)
        result["lsedata"]["calls_per_minute"] = 1
        assert defaults["lsedata"]["calls_per_minute"] != 1

    @pytest.mark.config
    def test_zero_and_the_maximum_are_accepted(self):
        import config
        from constants import DATA_SOURCE_LIMIT_MAX
        values = self._defaults()
        values["lsedata"].update(calls_per_minute=0, rows_per_day=DATA_SOURCE_LIMIT_MAX, concurrent_downloads=0)
        assert config.validate_data_sources(values) == values

    @pytest.mark.config
    @pytest.mark.parametrize("per_minute", [1, 13, 15])
    def test_finviz_calls_per_minute_within_its_range_is_accepted(self, per_minute):
        import config
        values = self._defaults()
        values["finviz"]["calls_per_minute"] = per_minute
        assert config.validate_data_sources(values) == values

    @pytest.mark.config
    def test_lsedata_still_accepts_zero_calls_per_minute(self):
        import config
        values = self._defaults()
        values["lsedata"]["calls_per_minute"] = 0
        assert config.validate_data_sources(values) == values

    @pytest.mark.config
    @pytest.mark.parametrize("mutate", [
        lambda v: None,
        lambda v: [],
        lambda v: {},
        lambda v: {**v, "other": dict(v["lsedata"])},
        lambda v: {"lsedata": v["lsedata"]},
        lambda v: {"finviz": v["finviz"]},
        lambda v: {**v, "lsedata": None},
        lambda v: {**v, "lsedata": {**v["lsedata"], "extra": 1}},
        lambda v: {**v, "lsedata": {k: x for k, x in v["lsedata"].items() if k != "rows_per_day"}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "enabled": 1}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "calls_per_minute": True}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "calls_per_minute": 1.5}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "rows_per_day": "10"}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "rows_per_day": -1}},
        lambda v: {**v, "lsedata": {**v["lsedata"], "concurrent_downloads": 1_000_000_001}},
        lambda v: {**v, "finviz": {**v["finviz"], "calls_per_minute": 0}},
        lambda v: {**v, "finviz": {**v["finviz"], "calls_per_minute": 16}},
        lambda v: {**v, "finviz": {**v["finviz"], "calls_per_minute": True}},
        lambda v: {**v, "finviz": {"enabled": False}},
    ])
    def test_invalid_sections_are_rejected(self, mutate):
        import config
        with pytest.raises(ValueError):
            config.validate_data_sources(mutate(self._defaults()))

    @pytest.mark.config
    def test_an_invalid_stored_section_falls_back_to_the_defaults_with_a_warning(self, private_config, capsys):
        _config, path = private_config
        path.write_text(json.dumps({"DATA_SOURCES": {"lsedata": {"enabled": True, "rows_per_day": -5}}}))
        _config._clear_config_cache()
        assert _config.load_config()["DATA_SOURCES"] == self._defaults()
        assert "DATA_SOURCES" in capsys.readouterr().out

    @pytest.mark.config
    def test_a_valid_stored_value_is_kept_missing_keys_are_filled_and_unknown_sources_dropped(self, private_config):
        _config, path = private_config
        path.write_text(json.dumps({"DATA_SOURCES": {"lsedata": {"enabled": True, "calls_per_minute": 20}, "retired": {"enabled": True}}}))
        _config._clear_config_cache()
        saved = _config.load_config()["DATA_SOURCES"]
        assert set(saved) == {"yahooaccount", "lsedata", "finviz"}
        assert saved["finviz"] == self._defaults()["finviz"]
        assert saved["lsedata"] == {**self._defaults()["lsedata"], "enabled": True, "calls_per_minute": 20}

    @pytest.mark.config
    def test_the_api_key_is_a_sensitive_key_and_never_written_to_config_json(self):
        import config
        assert "LSE_DATA_API_KEY" in config.SENSITIVE_KEYS


@pytest.fixture
def restore_gc_state():
    import gc
    thresholds = gc.get_threshold()
    yield
    gc.set_threshold(*thresholds)
    gc.unfreeze()


@pytest.mark.config
def test_lifespan_freezes_startup_objects_and_raises_the_full_collection_threshold(restore_gc_state, caplog):
    import gc
    import logging
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from constants import GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD, GC_GEN2_THRESHOLD
    with (
        patch("main.run_yfinance_smoke_test"),
        patch("main.start_scheduler"),
        patch("main.reload_scheduler"),
        patch("main.shutdown_scheduler"),
        patch("main.resume_interrupted_scans"),
        patch("main.clean_interrupted_backup"),
        patch("main.start_model_compatibility_guard"),
        patch("main.init_db"),
        patch("main.harden_runtime_permissions"),
        patch("main.gc.set_threshold", wraps=gc.set_threshold) as set_threshold,
        caplog.at_level(logging.INFO, logger="main"),
    ):
        import main
        with TestClient(main.app, raise_server_exceptions=False):
            set_threshold.assert_called_once_with(GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD, GC_GEN2_THRESHOLD)
            assert gc.get_threshold()[:2] == (GC_GEN0_THRESHOLD, GC_GEN1_THRESHOLD)
            assert gc.get_freeze_count() > 0
    assert any(r.getMessage().startswith("gc_tuned frozen_objects=") for r in caplog.records)


@pytest.mark.config
def test_gc_callback_logs_only_full_collections_over_the_limit(monkeypatch, caplog):
    import logging
    import threading
    import main
    from constants import GC_SLOW_FULL_COLLECTION_SECONDS
    slow = GC_SLOW_FULL_COLLECTION_SECONDS + 0.05
    ticks = iter([0.0, slow, 10.0, 10.0 + slow, 20.0, 20.0 + GC_SLOW_FULL_COLLECTION_SECONDS / 2])
    real_clock = main.perf_counter
    test_thread = threading.get_ident()
    monkeypatch.setattr(main, "perf_counter", lambda: next(ticks) if threading.get_ident() == test_thread else real_clock())
    sampler = main._EventLoopLagSampler(loop_thread_id=0)
    with caplog.at_level(logging.INFO, logger="main"):
        for generation in (2, 1, 2):
            sampler._on_gc("start", {"generation": generation})
            sampler._on_gc("stop", {"generation": generation, "collected": 7, "uncollectable": 0})
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("gc_full_collection")]
    assert messages == ["gc_full_collection duration_ms=150 collected=7 uncollectable=0"]


class TestFinvizInsiderFeedConfig:
    DEFAULTS = {"BUY": True, "SALE": True, "OPTION_EXERCISE": False, "PROPOSED_SALE": False}

    @pytest.mark.config
    def test_the_defaults_store_buys_and_sales_only(self):
        import config
        assert config.DEFAULT_CONFIG["FINVIZ_INSIDER_FEED"] == self.DEFAULTS
        assert config.validate_finviz_insider_feed(dict(self.DEFAULTS)) == self.DEFAULTS

    @pytest.mark.config
    @pytest.mark.parametrize("value", [
        None, [], {}, {"BUY": True}, {"BUY": True, "SALE": True, "OPTION_EXERCISE": False},
        {**DEFAULTS, "GIFT": True}, {**DEFAULTS, "BUY": "yes"}, {**DEFAULTS, "SALE": 1}, {**DEFAULTS, "BUY": None},
    ])
    def test_the_validator_wants_exactly_the_four_keys_as_bools(self, value):
        import config
        with pytest.raises(ValueError):
            config.validate_finviz_insider_feed(value)

    @pytest.mark.config
    def test_an_invalid_stored_block_falls_back_to_the_defaults_with_a_warning(self, private_config, capsys):
        _config, path = private_config
        path.write_text(json.dumps({"FINVIZ_INSIDER_FEED": {"BUY": "yes", "SALE": True}}))
        _config._clear_config_cache()
        assert _config.load_config()["FINVIZ_INSIDER_FEED"] == self.DEFAULTS
        assert "FINVIZ_INSIDER_FEED" in capsys.readouterr().out

    @pytest.mark.config
    def test_a_stored_value_is_kept_and_missing_keys_are_filled(self, private_config):
        _config, path = private_config
        path.write_text(json.dumps({"FINVIZ_INSIDER_FEED": {"BUY": False, "PROPOSED_SALE": True}}))
        _config._clear_config_cache()
        assert _config.load_config()["FINVIZ_INSIDER_FEED"] == {**self.DEFAULTS, "BUY": False, "PROPOSED_SALE": True}


class TestLivePriceStreamConfig:
    @pytest.mark.config
    def test_it_connects_on_demand_by_default(self):
        import config
        assert config.DEFAULT_CONFIG["LIVE_PRICE_STREAM"] == "on_demand"

    @pytest.mark.config
    @pytest.mark.parametrize("stored, used", [("full_session", "full_session"), ("always", "on_demand"), (None, "on_demand"), ({"mode": "full_session"}, "on_demand")])
    def test_an_unknown_stored_value_falls_back_to_on_demand(self, private_config, stored, used):
        _config, path = private_config
        path.write_text(json.dumps({"LIVE_PRICE_STREAM": stored}))
        _config._clear_config_cache()
        assert _config.load_config()["LIVE_PRICE_STREAM"] == used


class TestDefaultConfig:
    @pytest.mark.config
    def test_index_members_are_scraped_the_evening_before_the_weekend_universe_routine(self):
        import config
        scheduling = config.DEFAULT_CONFIG["SCHEDULING"]
        assert (scheduling["SYNC_INDICES"]["DAYS"], scheduling["UNIVERSE_ENGINE"]["DAYS"]) == (["fri"], ["sat"])

    @pytest.mark.config
    def test_the_security_switches_are_off_and_deployment_values_empty(self):
        import config
        defaults = config.DEFAULT_CONFIG
        for key in ("MCP_LAN_ENABLED", "MCP_WRITES_ENABLED", "MCP_DIP_RADAR_ENABLED", "MCP_TALK_ENABLED",
                    "MCP_RESEARCH_ENABLED", "MCP_REMOTE_ENABLED", "GHOSTFOLIO_ENABLED", "YAHOO_USE_IPV6"):
            assert defaults[key] is False, key
        assert defaults["MCP_PUBLIC_HOST"] == ""
        assert defaults["YAHOO_IPV6_ADDRESS"] == ""
        backup = defaults["SCHEDULING"]["BACKUP"]
        assert (backup["NFS_SERVER"], backup["NFS_PATH"], backup["LOCATION"]) == ("", "", "local")
        assert defaults["SCHEDULING"]["MACRO_ENGINE"]["INITIALIZED"] is False

    @pytest.mark.config
    def test_the_defaults_pass_the_settings_validators(self):
        import config
        from api.routes_system import SchedulingConfig, NotificationsConfig, SettingsConfig
        from notifications.notification_engine import validate_routing_map
        defaults = config.DEFAULT_CONFIG
        assert validate_routing_map(defaults["NOTIFICATION_ROUTING"])
        assert config.validate_xray_targets(defaults["XRAY_TARGETS"])
        SettingsConfig.model_validate({key: defaults[key] for key in ("SCHEDULING", "NOTIFICATIONS", "NOTIFICATION_ROUTING", "UI_PREFERENCES")})
        # SYSTEM_CHECK and MARKET_STRESS_ALERTS have no Settings panel, so the save models do not carry them.
        assert set(defaults["SCHEDULING"]) - {"SYSTEM_CHECK"} <= set(SchedulingConfig.model_fields)
        assert set(defaults["NOTIFICATIONS"]) - {"MARKET_STRESS_ALERTS"} <= set(NotificationsConfig.model_fields)

    @pytest.mark.config
    def test_every_default_routing_key_is_a_known_source_or_job(self):
        import config
        from notifications.notification_engine import NOTIFICATION_SOURCES
        from scheduling.scheduler_manifest import JOB_GRAPH
        unknown = set(config.DEFAULT_CONFIG["NOTIFICATION_ROUTING"]) - set(NOTIFICATION_SOURCES) - set(JOB_GRAPH)
        assert not unknown

    @pytest.mark.config
    @pytest.mark.parametrize("page", ["portfolio", "watchlist"])
    def test_every_default_column_key_is_registered(self, page):
        import config
        from helpers import table_columns_helpers as columns
        core = columns.PORTFOLIO_CORE_COLUMNS if page == "portfolio" else columns.WATCHLIST_CORE_COLUMNS
        core_keys = {c["key"] for c in core}
        optional_keys = {c["key"] for c in columns.OPTIONAL_COLUMNS if page in c["pages"]}
        every = core_keys | optional_keys
        prefs, prefix = config.DEFAULT_CONFIG["UI_PREFERENCES"], page.upper()
        assert set(prefs[f"{prefix}_COLUMN_ORDER"]) - every == set()
        assert set(prefs[f"{prefix}_HIDDEN_CORE_COLUMNS"]) - core_keys == set()
        assert set(prefs[f"{prefix}_SHOWN_OPTIONAL_COLUMNS"]) - optional_keys == set()
        assert prefs[f"{prefix}_VIEWS"]
        for view in prefs[f"{prefix}_VIEWS"]:
            used = set(view["columns"]) | set(view.get("column_order") or [])
            used |= {condition["key"] for condition in view.get("filter", {}).get("conditions", [])}
            assert used - every == set(), view["name"]

    @pytest.mark.config
    def test_the_default_schedule_times_parse(self):
        import config
        from datetime import datetime
        times = []

        def walk(node, path):
            for key, value in node.items():
                if isinstance(value, dict):
                    walk(value, f"{path}.{key}")
                elif key == "TIME" or key.endswith("_TIME"):
                    times.append((f"{path}.{key}", value))

        walk(config.DEFAULT_CONFIG["SCHEDULING"], "SCHEDULING")
        walk(config.DEFAULT_CONFIG["NOTIFICATIONS"], "NOTIFICATIONS")
        assert times
        for path, value in times:
            assert len(value) == 5 and datetime.strptime(value, "%H:%M"), path

    @pytest.mark.config
    def test_the_scheduler_accepts_the_defaults(self, caplog):
        import config
        import copy
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=copy.deepcopy(config.DEFAULT_CONFIG)):
                reload_scheduler()
                scheduled = {job.id for job in scheduler.get_jobs()}
        finally:
            reload_scheduler()
        assert not [r.getMessage() for r in caplog.records if r.name.startswith("scheduling") and r.levelname == "ERROR"]
        assert {"overnight_quant_scan_job", "xray_risk_cache_job", "news_feed_job", "trap_monitor_job", "backup_job"} <= scheduled


@pytest.mark.config
@pytest.mark.parametrize("saved, expected", [
    ({"CRASH_ALERTS": {"ENABLED": True, "START_TIME": "08:30", "END_TIME": "20:00", "INTERVAL_MINUTES": 15}, "MOONSHOT_ALERTS": {"ENABLED": True, "INTERVAL_MINUTES": 58}}, ("08:30", "20:00", 15)),
    ({"CRASH_ALERTS": {"ENABLED": False, "INTERVAL_MINUTES": 15}, "MOONSHOT_ALERTS": {"ENABLED": True, "START_TIME": "09:00", "END_TIME": "18:00", "INTERVAL_MINUTES": 58}}, ("09:00", "18:00", 58)),
    ({"CRASH_ALERTS": {"INTERVAL_MINUTES": 15}, "INTRADAY_SCAN": {"START_TIME": "09:30", "END_TIME": "16:00", "INTERVAL_MINUTES": 5}}, ("09:30", "16:00", 5)),
    ({"CRASH_ALERTS": {"ENABLED": False, "INTERVAL_MINUTES": 15}, "MOONSHOT_ALERTS": {"ENABLED": False, "INTERVAL_MINUTES": 58}}, ("08:16", "21:00", 15)),
    ({"CRASH_ALERTS": {"START_TIME": "", "END_TIME": "", "INTERVAL_MINUTES": 15}}, ("08:16", "21:00", 15)),
    ({}, ("08:16", "21:00", 10)),
])
def test_the_shared_intraday_schedule_takes_over_the_one_the_job_ran_on(tmp_path, monkeypatch, saved, expected):
    import config as _config
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"SCHEDULING": saved}))
    monkeypatch.setattr(_config, "SECRETS_PATH", path)
    schedules = _config.load_config()["SCHEDULING"]
    scan = schedules["INTRADAY_SCAN"]
    assert (scan["START_TIME"], scan["END_TIME"], scan["INTERVAL_MINUTES"]) == expected
    assert not set(_config.INTRADAY_SCAN_FIELDS) & (set(schedules["CRASH_ALERTS"]) | set(schedules["MOONSHOT_ALERTS"]))
