"""
tests/api/test_04_page_routes.py  ── HTML PAGE ROUTES

Verifies that every page in the application:
  1. Returns HTTP 200 (or 302 for redirect pages)
  2. Returns HTML content (not a JSON error or empty body)
  3. Does NOT crash with an unhandled 500 error

These tests run against an empty database, so they also verify that pages
handle the "no data yet" state gracefully — a common source of crashes after
a refactor.
"""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = [pytest.mark.restore_tables("watchlist_target_changes", "account_benchmark_tickers", "account_performance_cache", "account_price_history", "account_transactions", "earnings_volatility", "etf_predictor_configs", "macro_calendar", "stock_signals", "asset_profiles", "system_notifications", "data_source_call_log", "data_source_call_stats"), pytest.mark.usefixtures("offline_yahoo")]



# ── helpers ───────────────────────────────────────────────────────────────────

def _assert_page_ok(client, url: str, *, follow_redirects: bool = True, label: str = ""):
    resp = client.get(url, follow_redirects=follow_redirects)
    name = label or url
    assert resp.status_code < 500, (
        f"Page '{name}' crashed with HTTP {resp.status_code}.\n"
        f"Body (first 500 chars): {resp.text[:500]}"
    )
    assert resp.status_code in (200, 301, 302, 303, 307, 308), (
        f"Page '{name}' returned unexpected status {resp.status_code}"
    )


# ── Redirect ──────────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_root_redirects_to_portfolio(client):
    """GET / must redirect to /portfolio (not crash)."""
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code in (301, 302, 307, 308), (
        f"Expected redirect from /, got {resp.status_code}"
    )


# ── Core Pages ────────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_portfolio_page_loads(client):
    """GET /portfolio must load without crashing, even with an empty database."""
    _assert_page_ok(client, "/portfolio", label="Portfolio")


@pytest.mark.pages
def test_watchlist_page_loads(client):
    """GET /watchlist must load without crashing, even with an empty database."""
    _assert_page_ok(client, "/watchlist", label="Watchlist")


@pytest.mark.pages
def test_portfolio_and_watchlist_tables_render_dt_init_pending(client):
    """The table must render dt-init-pending so it starts hidden until DataTables applies the saved View."""
    for url in ("/portfolio", "/watchlist"):
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'id="dataTable" class="table table-hover w-100 dt-init-pending"' in resp.text


@pytest.mark.pages
def test_settings_page_loads(client):
    """GET /settings must load the configuration page."""
    _assert_page_ok(client, "/settings", label="Settings")


@pytest.mark.pages
def test_settings_workflow_monitor_card_links_to_the_job_scheduling_timeline(client):
    html = client.get("/settings").text
    assert 'href="/workflow-monitor/timeline"' in html and "Open Job Scheduling Timeline" in html


@pytest.mark.pages
def test_settings_page_renders_the_cores_left_free_input(client):
    import re
    html = client.get("/settings").text
    tag = re.search(r'<input[^>]*id="CPU_RESERVED_CORES"[^>]*>', html)
    assert tag and 'type="number"' in tag.group(0)


@pytest.mark.pages
def test_settings_page_renders_auto_collapse_checkbox_checked_by_default(client):
    import re
    from config import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["UI_PREFERENCES"]["SETTINGS_AUTO_COLLAPSE"] is True
    html = client.get("/settings").text
    tag = re.search(r'<input[^>]*id="SETTINGS_AUTO_COLLAPSE"[^>]*>', html)
    assert tag and "checked" in tag.group(0)


_HEAT_LIMIT_INPUTS = {
    "RO_T_VAR_INDEX_RED": ("VAR_PCT_INDEX_RED", 3.0), "RO_T_WCORR_YELLOW": ("WEIGHTED_CORR_YELLOW", 0.5),
    "RO_T_WCORR_RED": ("WEIGHTED_CORR_RED", 0.75), "RO_T_PDD_YELLOW": ("PORTFOLIO_DRAWDOWN_PCT_YELLOW", 10.0),
    "RO_T_PDD_RED": ("PORTFOLIO_DRAWDOWN_PCT_RED", 20.0),
}


@pytest.mark.pages
def test_settings_page_renders_the_heat_index_limits_a_stored_config_lacks(client):
    import copy
    from config import load_config
    stored = copy.deepcopy(load_config())
    for key, _ in _HEAT_LIMIT_INPUTS.values():
        stored["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"].pop(key, None)
    with patch("pages.page_routes.load_config", return_value=stored):
        html = client.get("/settings").text
    for input_id, (_, default) in _HEAT_LIMIT_INPUTS.items():
        tag = re.search(rf'<input[^>]*id="{input_id}"[^>]*>', html)
        assert tag and f'value="{default}"' in tag.group(0), input_id


@pytest.mark.pages
@pytest.mark.parametrize("currency, symbol", [("GBP", "£"), ("USD", "$"), ("CHF", "CHF ")])
def test_performance_analytics_page_shows_the_base_currency(client, currency, symbol):
    from config import load_config
    with patch("pages.page_routes.load_config", return_value={**load_config(), "BASE_CURRENCY": currency}):
        html = client.get("/performance-analytics").text
    assert f'data-base-currency="{currency}"' in html
    assert f"tracks how {symbol}100 invested" in html


@pytest.mark.pages
def test_settings_page_never_renders_stored_secrets(client):
    import os
    stored = {
        "EMBED_TOKEN": "zz-embed-token-value",
        "NEXTCLOUD_APP_PASSWORD": "zz-nextcloud-password", "NEXTCLOUD_CONVERSATION_TOKEN": "zz-conversation-token",
        "NEXTCLOUD_MCP_APP_PASSWORD": "zz-mcp-password", "NEXTCLOUD_MCP_CONVERSATION_TOKEN": "zz-mcp-conversation",
        "GHOSTFOLIO_TOKEN": "zz-ghostfolio-token", "FRED_API_KEY": "zz-fred-key",
        "HF_TOKEN": "zz-hf-token", "SMTP_PASS": "zz-smtp-password",
    }
    with patch.dict(os.environ, stored):
        resp = client.get("/settings")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    for value in [*stored.values(), os.environ["API_KEY"]]:
        assert value not in resp.text
    assert "An API key is set" in resp.text
    assert "An embed token is set" in resp.text
    assert "Notification Bot Username" in resp.text
    assert "Send MCP Bot Test Message" in resp.text
    for field_id in ("HF_TOKEN", "FRED_API_KEY", "SMTP_PASS", "APP_PASSWORD", "CONVERSATION_TOKEN", "API_TOKEN",
                     "MCP_APP_PASSWORD", "MCP_CONVERSATION_TOKEN"):
        assert f'id="{field_id}"' in resp.text
        assert f'id="{field_id}" class="form-control" autocomplete="new-password" data-secret-set="1"' in resp.text


@pytest.mark.pages
def test_settings_page_marks_unset_secrets_as_not_set(client):
    import os
    names = ("HF_TOKEN", "FRED_API_KEY", "SMTP_PASS", "NEXTCLOUD_APP_PASSWORD",
             "NEXTCLOUD_CONVERSATION_TOKEN", "NEXTCLOUD_MCP_APP_PASSWORD",
             "NEXTCLOUD_MCP_CONVERSATION_TOKEN", "GHOSTFOLIO_TOKEN", "EMBED_TOKEN")
    with patch.dict(os.environ, {name: "" for name in names}):
        resp = client.get("/settings")
    assert resp.status_code == 200
    assert 'id="HF_TOKEN" class="form-control" autocomplete="new-password" data-secret-set="0"' in resp.text
    assert "No embed token set" in resp.text


@pytest.mark.pages
def test_settings_scheduler_job_names_keep_plain_table_text(client):
    resp = client.get("/settings")
    assert resp.status_code == 200
    assert '<span role="button" tabindex="0" class="scheduler-job-history-btn"' in resp.text
    assert 'btn-link p-0 text-start font-bold scheduler-job-history-btn' not in resp.text


@pytest.mark.pages
def test_settings_inline_handlers_resolve_to_loaded_scripts(client):
    """Splitting settings_system.js / _system.html must not orphan an inline on*= handler."""
    import re
    resp = client.get("/settings")
    assert resp.status_code == 200
    for card_id in ("diagnostics-panel", "backup-recovery-card", "core-system-card", "ghostfolio-integration-card",
                    "mcp-server-card", "investment-policy-card", "tools-card", "workflow-monitor-card",
                    "etf-predictors-section", "bubble-radar-settings-section", "pairs-spread-monitor-card",
                    "sector-relative-momentum-card", "pattern-detection-card",
                    "forensic-screener-card"):
        assert f'id="{card_id}"' in resp.text
    scripts = re.findall(r'<script src="/static/js/([\w.]+\.js)', resp.text)
    for name in ("settings_system.js", "settings_data_sources.js", "settings_account.js", "settings_backup.js"):
        assert name in scripts
    static_js = Path(__file__).resolve().parents[2] / "static" / "js"
    source = "\n".join((static_js / name).read_text(encoding="utf-8") for name in scripts)
    handlers = set(re.findall(r'\bon(?:click|change|toggle|input)="\s*(?:return\s+)?([A-Za-z_]\w*)\(', resp.text))
    assert handlers
    window_methods = {"confirm", "alert"}
    missing = sorted(h for h in handlers - window_methods if not re.search(rf"\bfunction\s+{h}\s*\(", source))
    assert not missing, f"Settings inline handlers with no function in a loaded script: {missing}"


@pytest.mark.pages
def test_settings_sector_relative_momentum_is_chained_with_no_schedule_fields(client):
    """The card keeps the enable switch and Run Now but has no days/time fields, and the Matrix names the job it follows."""
    resp = client.get("/settings")
    assert 'id="SECTOR_RELATIVE_MOMENTUM_ENABLED"' in resp.text
    assert "triggerSectorRelativeMomentumRun()" in resp.text
    assert "SECTOR_RELATIVE_MOMENTUM_TIME" not in resp.text and "SECTOR_RELATIVE_MOMENTUM_FREQ" not in resp.text
    assert "After Quantamental Analysis Engine" in resp.text


@pytest.mark.pages
def test_settings_active_jobs_show_running_time_in_the_average_units():
    """A job running 274 min with a 3h 35m 10s average reads 'running 4h 34m · avg 3h 35m 10s', not '274 min'."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const display = {innerHTML: ''};
const ago = ms => new Date(Date.now() - ms).toISOString().slice(0, -1);
const context = {
    document: {getElementById: id => (id === 'active-jobs-display' ? display : null), addEventListener: () => {}},
    window: {},
    setInterval: () => {},
    fetch: async () => ({json: async () => ({
        busy: true,
        active_jobs: {'Global Model Training (Walk-Forward)': ago(274 * 60000 + 20000), 'Quick Job': ago(40000)},
        active_job_avg_sec: {'Global Model Training (Walk-Forward)': 12910},
    })}),
};
vm.createContext(context);
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
context.refreshActiveJobs().then(() => {
    const html = display.innerHTML;
    assert.ok(html.includes('Global Model Training (Walk-Forward) <span class="text-muted">(running 4h 34m · '), html);
    assert.ok(html.includes('</abbr> 3h 35m 10s)'), html);
    assert.ok(html.includes('Quick Job <span class="text-muted">(running 0m)'), html);
    assert.ok(!html.includes(' min'), html);
}).catch(err => { console.error(err); process.exit(1); });
"""
    root = Path(__file__).resolve().parents[2] / "static/js"
    result = subprocess.run(
        [node, "-e", script, str(root / "utils.js"), str(root / "settings_backup.js")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


_SETTINGS_RESTART_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const display = {innerHTML: ''};
const statuses = [];
let reloads = 0, clock = 0, answers = [];
class FakeDate extends Date { static now() { return clock; } }
const context = {
    Date: FakeDate,
    document: {getElementById: id => (id === 'active-jobs-display' ? display : null), addEventListener: () => {}},
    window: {location: {reload: () => { reloads += 1; }}},
    setInterval: () => {},
    setTimeout: (fn, ms) => { clock += ms; setImmediate(fn); },
    setStatus: (id, type, msg) => statuses.push(`${type}: ${msg}`),
    fetch: async () => {
        const next = answers.length > 1 ? answers.shift() : answers[0];
        if (next === undefined) throw new Error('down');
        return {ok: true, redirected: false, ...next.resp, json: async () => ({active_jobs: {}, ...next})};
    },
};
vm.createContext(context);
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
const wait = async list => { answers = list; statuses.length = 0; reloads = 0; return context.waitForServiceRestart('x', 'old', 'Waiting'); };
const old = (state, extra) => ({boot_id: 'old', dependency_install: {state, command: 'pip'}, ...extra});
"""


def _run_settings_restart_js(body):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    root = Path(__file__).resolve().parents[2] / "static/js"
    script = _SETTINGS_RESTART_HARNESS + "(async () => {" + body + "})().catch(err => { console.error(err); process.exit(1); });"
    result = subprocess.run([node, "-e", script, str(root / "utils.js"), str(root / "settings_backup.js")], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.pages
def test_settings_restart_reloads_only_when_another_process_answers():
    """The old process keeps answering until it exits, so an answer alone is no sign of a restart."""
    _run_settings_restart_js("""
        assert.equal(await wait([old('idle'), old('idle'), {boot_id: 'new'}]), true);
        assert.equal(reloads, 1);
        assert.equal(statuses.length, 2);

        const waiting = old('postponed', {restart_blocked_by: ['Automated Backup']});
        assert.equal(await wait([old('running'), ...Array(200).fill(waiting), {boot_id: 'new'}]), true);
        assert.ok(statuses[1].includes('waits for Automated Backup'), statuses[1]);
        assert.equal(reloads, 1);

        assert.equal(await wait([{boot_id: 'old', resp: {redirected: true}}]), true);
        assert.equal(reloads, 1);
    """)


@pytest.mark.pages
def test_settings_restart_says_why_it_ended_without_a_restart():
    _run_settings_restart_js("""
        for (const [answer, text] of [[old('failed'), 'error: Dependency installation failed'], [old('abandoned'), 'warning: The service was not restarted'],
                                      [old('idle'), 'error: Service is taking longer']]) {
            assert.equal(await wait([answer]), false);
            assert.ok(statuses.at(-1).startsWith(text), statuses.at(-1));
            assert.equal(reloads, 0);
        }
    """)


@pytest.mark.pages
def test_settings_restart_without_a_boot_id_waits_for_an_outage_before_reloading():
    _run_settings_restart_js("""
        answers = [{boot_id: 'old'}, {boot_id: 'old'}, undefined, {boot_id: 'new'}];
        assert.equal(await context.waitForServiceRestart('x', null, 'Waiting'), true);
        assert.equal(reloads, 1);
        assert.equal(statuses.length, 3);
    """)


@pytest.mark.pages
def test_settings_active_jobs_never_say_safe_to_restart_while_a_tracked_job_runs():
    _run_settings_restart_js("""
        answers = [{busy: false, restart_blocked_by: ['Automated Backup']}];
        await context.refreshActiveJobs();
        assert.ok(display.innerHTML.includes('Automated Backup') && !display.innerHTML.includes('safe to restart'), display.innerHTML);
        answers = [{busy: false, restart_blocked_by: [], restore_in_progress: true}];
        await context.refreshActiveJobs();
        assert.ok(display.innerHTML.includes('Backup restore') && !display.innerHTML.includes('safe to restart'), display.innerHTML);
        answers = [{busy: false, restart_blocked_by: []}];
        await context.refreshActiveJobs();
        assert.ok(display.innerHTML.includes('safe to restart'), display.innerHTML);
    """)


@pytest.mark.pages
def test_notifications_page_loads(client):
    """GET /notifications must load the notification center."""
    _assert_page_ok(client, "/notifications", label="Notifications")


@pytest.mark.pages
def test_notifications_page_converts_timestamp_to_local_time(client):
    """Notification timestamps are stored in UTC and must be displayed in local time — regression
    for a bug where the raw UTC string was rendered as-is, showing the wrong hour whenever local
    time differs from UTC (e.g. British Summer Time)."""
    from db import database as _db
    from datetime import datetime, timezone
    import time_engine

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT INTO system_notifications (message_type, message_text, timestamp) VALUES (?, ?, ?)",
            ("Scheduler", "Regression test notification — tz check", "2026-01-15 01:00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    expected_local = time_engine.fmt_datetime(datetime(2026, 1, 15, 1, 0, 0, tzinfo=timezone.utc))
    resp = client.get("/notifications")
    assert resp.status_code == 200
    assert expected_local in resp.text
    assert "2026-01-15 01:00:00" not in resp.text


@pytest.mark.pages
def test_notifications_page_has_mcp_filter_button(client):
    resp = client.get("/notifications")
    assert resp.status_code == 200
    assert 'data-filter="MCP"' in resp.text


@pytest.mark.pages
def test_notifications_mcp_filter_matches_every_mcp_type_card():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const store = {};
const makeCard = (type, unread) => {
    const classes = new Set(['notification-card']);
    if (unread) classes.add('unread');
    return {dataset: {type}, style: {display: ''}, classList: {contains: c => classes.has(c)}};
};
const cards = ['MCP Talk Message', 'MCP Remote Access', 'MCP Write Access', 'Crash', 'DipRadar'].map(t => makeCard(t, true));
const byType = Object.fromEntries(cards.map(c => [c.dataset.type, c]));
const context = {
    localStorage: {getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; }},
    document: {
        querySelectorAll: sel => (sel.includes('notification-card') ? cards : []),
        getElementById: () => null,
    },
    window: {},
    setInterval: () => 0,
    fetch: async () => ({ok: false, json: async () => ({})}),
    console,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const shown = () => cards.filter(c => c.style.display === '').map(c => c.dataset.type);
assert.equal(shown().length, 5);
context.toggleTypeFilter({dataset: {filter: 'MCP'}});
assert.deepEqual(shown(), ['MCP Talk Message', 'MCP Remote Access', 'MCP Write Access']);
assert.equal(byType['Crash'].style.display, 'none');
assert.equal(byType['DipRadar'].style.display, 'none');
assert.equal(context.typeMatches('MCP Talk Message'), true);
assert.equal(context.typeMatches('MCPX Thing'), false);
assert.equal(context.typeMatches('Crash'), false);
context.toggleTypeFilter({dataset: {filter: 'Crash'}});
assert.deepEqual(shown().sort(), ['Crash', 'MCP Remote Access', 'MCP Talk Message', 'MCP Write Access']);
context.toggleTypeFilter({dataset: {filter: 'MCP'}});
assert.deepEqual(shown(), ['Crash']);
"""
    result = subprocess.run(
        [node, "-e", script, str(Path(__file__).resolve().parents[2] / "static/js/notifications.js")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.pages
def test_glossary_page_loads(client):
    """GET /glossary must load the educational glossary."""
    _assert_page_ok(client, "/glossary", label="Glossary")


@pytest.mark.pages
def test_glossary_page_has_learn_button(client):
    """The Glossary page must link to the Glossary Learning page (button next to the header)."""
    resp = client.get("/glossary")
    assert resp.status_code == 200
    assert '/glossary/learn' in resp.text


@pytest.mark.pages
def test_glossary_learn_page_loads(client):
    """GET /glossary/learn must load the Glossary Learning study page."""
    _assert_page_ok(client, "/glossary/learn", label="Glossary Learning")


# ── Screener Pages ────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_market_screener_page_loads(client):
    """GET /market-screener must load the full market screener results."""
    _assert_page_ok(client, "/market-screener", label="Market Screener")


# ── Analysis Pages ────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_quality_compounders_page_loads(client):
    """GET /quality-compounders must load the Quality Compounders report page."""
    _assert_page_ok(client, "/quality-compounders", label="Quality Compounders")
    assert "covers only stocks with fundamentals:" in client.get("/quality-compounders").text


@pytest.mark.pages
def test_garp_tenbaggers_page_loads(client):
    """GET /garp-tenbaggers must load the GARP Tenbaggers report page."""
    _assert_page_ok(client, "/garp-tenbaggers", label="GARP Tenbaggers")


@pytest.mark.pages
def test_quality_on_sale_page_loads(client):
    """GET /quality-on-sale must load the Quality on Sale report page."""
    _assert_page_ok(client, "/quality-on-sale", label="Quality on Sale")
    assert "covers only stocks with fundamentals:" in client.get("/quality-on-sale").text


@pytest.mark.pages
def test_sector_trends_page_loads(client):
    """GET /sector-trends must load the Sector Trends report page."""
    _assert_page_ok(client, "/sector-trends", label="Sector Trends")


@pytest.mark.pages
def test_relative_strength_leaders_page_loads(client):
    """GET /relative-strength-leaders must load the Relative Strength Leaders report page."""
    _assert_page_ok(client, "/relative-strength-leaders", label="Relative Strength Leaders")


@pytest.mark.pages
def test_mean_reversion_page_loads(client):
    """GET /mean-reversion must load the Mean Reversion Screener report page."""
    _assert_page_ok(client, "/mean-reversion", label="Mean Reversion")


@pytest.mark.pages
def test_dividend_harvest_page_loads(client):
    """GET /dividend-harvest must load the Dividend Harvest report page."""
    _assert_page_ok(client, "/dividend-harvest", label="Dividend Harvest")


@pytest.mark.pages
def test_market_sentiment_page_loads(client):
    """GET /market-sentiment must load the sentiment dashboard."""
    _assert_page_ok(client, "/market-sentiment", label="Market Sentiment")


@pytest.mark.pages
@pytest.mark.parametrize("url", ["/portfolio", "/watchlist", "/market-screener", "/garp-tenbaggers", "/dividend-harvest"])
def test_the_ml_confidence_column_header_says_not_proven(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    assert re.search(r'<abbr title="[^"]*base rate 50%[^"]*Not proven[^"]*">ML(?: Conf)?</abbr>', resp.text)


@pytest.mark.pages
@pytest.mark.restore_tables("stock_signals")
@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
def test_the_stock_detail_ml_confidence_label_says_not_proven(client, quote_type):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) VALUES ('ZZMLTIP', 10.0, 'USD', ?)", (quote_type,))
        conn.commit()
    finally:
        conn.close()
    html = client.get("/stock/ZZMLTIP").text
    assert re.search(r'<abbr title="[^"]*base rate 50%[^"]*Not proven[^"]*">ML Confidence:</abbr>', html)


def _days_ago(days):
    from datetime import timedelta
    import time_engine
    return (time_engine.now_local().date() - timedelta(days=days)).isoformat()


_GDP_ROWS = ((_days_ago(59), 4.0, 3.9), (_days_ago(15), 5.1, 4.0))
_US_BELOW_LINE = 'class="positive-val">10Y 4.30% vs nominal GDP growth 5.10% &rarr; yield is 0.8 pp below growth which is accommodative: a tailwind for growth and equity valuations.'
_UK_ABOVE_LINE = 'class="warning-text">10Y 4.60% vs nominal GDP growth 4.00% &rarr; yield is 0.6 pp above growth which is restrictive: a headwind for growth and equity valuations.'


def _fake_yield_parquet(parquet_name, start_date):
    import numpy as np
    import pandas as pd
    index = [d.date() for d in pd.date_range(_GDP_ROWS[0][0], periods=60, freq="D")]
    return pd.DataFrame({f"{parquet_name.split('_')[0]}_Close": np.linspace(4.0, 5.5, 60)}, index=index)


@pytest.fixture
def seeded_macro_regime():
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO macro_regimes
               (date, us_threat_level, uk_threat_level, us_yield_velocity, uk_yield_velocity, tnx_close, uk_gilt_close)
               VALUES ('2999-12-31', 'GREEN', 'GREEN', 0.5, 0.5, 4.30, 4.60)"""
        )
        conn.commit()
    finally:
        conn.close()
    yield
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM macro_regimes WHERE date = '2999-12-31'")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def seeded_nominal_gdp():
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO macro_indicators (date, us_nominal_gdp_yoy, uk_nominal_gdp_yoy) VALUES (?, ?, ?)",
            _GDP_ROWS,
        )
        conn.commit()
    finally:
        conn.close()
    yield
    conn = _db.get_connection()
    try:
        conn.executemany("DELETE FROM macro_indicators WHERE date = ?", [(row[0],) for row in _GDP_ROWS])
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
def test_market_sentiment_shows_yield_vs_nominal_gdp_line_and_charts(client, seeded_macro_regime, seeded_nominal_gdp):
    with patch("pages.page_routes_macro.fetch_parquet_data", side_effect=_fake_yield_parquet):
        resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    assert _US_BELOW_LINE in resp.text
    assert _UK_ABOVE_LINE in resp.text
    for wrapper in ("us-yield-gdp-wrapper", "uk-yield-gdp-wrapper"):
        block = resp.text.split(f'id="{wrapper}"')[1].split("sentiment-footer")[0]
        assert "Yield below growth" in block and "Yield above growth" in block


def _seed_calendar_events(rows):
    from datetime import datetime, timedelta, timezone
    from db import database as _db
    stamp = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    conn = _db.get_connection()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO macro_calendar (event_id, event_date, currency, impact, event_name, forecast_val, previous_val, actual_val) VALUES (?, ?, ?, 'High', ?, ?, ?, ?)",
            [(event_id, stamp, currency, name, forecast, previous, actual) for event_id, currency, name, forecast, previous, actual in rows],
        )
        conn.commit()
    finally:
        conn.close()


def _calendar_table(html, table_id):
    return html.split(f'id="{table_id}"')[1].split("</table>")[0]


@pytest.mark.pages
def test_market_sentiment_calendar_tables_have_an_actual_column_after_previous(client, seeded_macro_regime):
    _seed_calendar_events([("ZZPAGEACT1", "USD", "ZZ Released Report", 3.1, 3.0, 3.3), ("ZZPAGEACT2", "GBP", "ZZ Released UK Report", 1.0, 0.9, 1.2)])
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    for table_id in ("usCalendarTable", "ukCalendarTable"):
        head = _calendar_table(resp.text, table_id).split("</thead>")[0]
        headers = [h.strip() for h in head.split("<th>")[1:]]
        assert [h.split("</th>")[0] for h in headers] == ["Date (GMT)", "Event", "Forecast", "Previous", "Actual", "Market Insight"]
    assert "Actual: " in resp.text.split("URGENT TIER-1")[1].split("sentiment-footer")[0]
    assert '<td class="font-bold">3.3</td>' in _calendar_table(resp.text, "usCalendarTable")
    assert '<td class="font-bold">1.2</td>' in _calendar_table(resp.text, "ukCalendarTable")


@pytest.mark.pages
def test_market_sentiment_missing_calendar_values_render_blank_not_none(client, seeded_macro_regime):
    _seed_calendar_events([("ZZPAGEACT3", "USD", "ZZ Unreleased Report", None, None, None), ("ZZPAGEACT4", "GBP", "ZZ Unreleased UK Report", None, None, None)])
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    for table_id, name in (("usCalendarTable", "ZZ Unreleased Report"), ("ukCalendarTable", "ZZ Unreleased UK Report")):
        row = _calendar_table(resp.text, table_id).split(name)[1].split("</tr>")[0]
        assert "None" not in row
        assert '<td class="font-bold"></td>' in row
    banner = resp.text.split("URGENT TIER-1")[1].split("sentiment-footer")[0]
    assert "None" not in banner and "Actual:" not in banner


def _seed_cb_notifications(*rows):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM system_notifications WHERE message_type = 'Macro NLP'")
        conn.executemany("INSERT INTO system_notifications (timestamp, message_type, message_text) VALUES (?, 'Macro NLP', ?)", rows)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
def test_market_sentiment_lists_the_latest_central_bank_headlines_after_its_dispatch_status_row(client, seeded_macro_regime):
    _seed_cb_notifications(
        ("2099-01-01 19:08:00", "**Event:** ZZ Rate Decision (USD)\n**Headlines:**\n- ZZ first <b>ZZ</b> headline\n- ZZ second headline"),
        ("2099-01-01 19:08:01", "Central Bank NLP Alert dispatched for: ZZ Rate Decision"),
    )
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    assert "Latest Central Bank NLP Alert — ZZ Rate Decision (USD)" in resp.text
    assert "<li>ZZ first &lt;b&gt;ZZ&lt;/b&gt; headline</li>" in resp.text
    assert "<li>ZZ second headline</li>" in resp.text
    assert "<b>ZZ</b>" not in resp.text


@pytest.mark.pages
def test_market_sentiment_hides_a_stored_central_bank_message_that_carries_a_tone(client, seeded_macro_regime):
    _seed_cb_notifications(
        ("2099-01-01 19:08:00", "**Event:** ZZ Rate Decision (USD)\n**Calculated Tone:** NEUTRAL\n**Analyzed FinBERT Score:** +0.010"),
    )
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    assert "Latest Central Bank NLP" not in resp.text
    assert "ZZ Rate Decision" not in resp.text


@pytest.mark.pages
def test_market_sentiment_without_gdp_data_omits_the_line_and_charts(client, seeded_macro_regime):
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    assert "vs nominal GDP growth" not in resp.text
    assert "Yield below growth" not in resp.text
    assert "Data unavailable." in resp.text.split('id="us-yield-gdp-wrapper"')[1].split("sentiment-footer")[0]


@pytest.mark.pages
def test_portfolio_shows_yield_vs_nominal_gdp_line_in_both_warning_boxes(client, seeded_macro_regime, seeded_nominal_gdp):
    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert _US_BELOW_LINE in resp.text
    assert _UK_ABOVE_LINE in resp.text


@pytest.mark.pages
def test_portfolio_without_gdp_data_omits_the_line(client, seeded_macro_regime):
    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert "3-Day Velocity" in resp.text
    assert "vs nominal GDP growth" not in resp.text


def _replace_macro_tables(rows, published):
    """Empties both macro tables, then stores (date, {column: value}) rows and (column, date) publication dates."""
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM macro_indicators")
        conn.execute("DELETE FROM macro_publication_dates")
        for date, values in rows:
            conn.execute(f"INSERT INTO macro_indicators (date, {', '.join(values)}) VALUES ({', '.join('?' * (len(values) + 1))})",
                         [date, *values.values()])
        conn.executemany("INSERT INTO macro_publication_dates (indicator, published_on) VALUES (?, ?)", published)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
@pytest.mark.restore_tables("macro_indicators", "macro_publication_dates")
@pytest.mark.parametrize("path", ["/portfolio", "/market-sentiment"])
def test_a_gdp_figure_past_its_age_limit_leaves_the_line_out(client, seeded_macro_regime, path):
    _replace_macro_tables(
        [(_days_ago(0), {"us_nominal_gdp_yoy": 5.1, "uk_nominal_gdp_yoy": 4.0})],
        [("us_nominal_gdp_yoy", _days_ago(201)), ("uk_nominal_gdp_yoy", _days_ago(201))],
    )
    resp = client.get(path)
    assert resp.status_code == 200
    assert "3-Day Velocity" in resp.text
    assert "vs nominal GDP growth" not in resp.text


@pytest.mark.pages
@pytest.mark.restore_tables("macro_indicators", "macro_publication_dates")
def test_market_sentiment_passes_a_middle_outage_to_the_chart_as_a_gap(client):
    _replace_macro_tables(
        [(_days_ago(n), {"us_yield_curve": 0.5}) for n in range(60, -1, -1)],
        [("us_yield_curve", _days_ago(n)) for n in (60, 10)],
    )
    captured = []
    with patch("plotly.graph_objects.Figure.to_html", autospec=True,
               side_effect=lambda fig, **kw: captured.append(fig) or "<div></div>"):
        assert client.get("/market-sentiment").status_code == 200
    line = next(t for fig in captured for t in fig.data if t.name == "10Y-2Y Spread")
    known = [value == value for value in line.y]
    assert known == [True] * 15 + [False] * 35 + [True] * 11


@pytest.mark.pages
@pytest.mark.restore_tables("market_regimes")
def test_market_sentiment_keeps_the_labelled_volatility_after_a_newer_hmm_row(client):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM market_regimes")
        conn.execute("INSERT INTO market_regimes (date, us_regime_label, us_turbulence, uk_regime_label, uk_turbulence) "
                     "VALUES ('2031-03-01', 'Normal', 14.0, 'Raised', 24.0)")
        conn.execute("INSERT INTO market_regimes (date, price_hmm_state, price_hmm_label) VALUES ('2031-03-02', 1, 'Chop')")
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/market-sentiment")
    assert resp.status_code == 200
    assert "14.00% a year</abbr>, as of 2031-03-01)" in resp.text
    assert "24.00% a year</abbr>, as of 2031-03-01)" in resp.text
    assert "larger than usual in at least one market" in resp.text


@pytest.mark.pages
def test_portfolio_shows_the_uk_gilt_box_as_unavailable_when_the_threat_level_is_null(client, seeded_macro_regime):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("UPDATE macro_regimes SET uk_threat_level=NULL, uk_yield_velocity=NULL, uk_gilt_close=NULL WHERE date='2999-12-31'")
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert "UK 10Y Gilt: N/A" in resp.text
    assert "UK yields are stable or falling" not in resp.text
    assert "US yields are stable or falling" in resp.text


@pytest.mark.pages
def test_portfolio_shows_the_us_treasury_box_as_unavailable_when_the_threat_level_is_null(client, seeded_macro_regime):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("UPDATE macro_regimes SET us_threat_level=NULL, us_yield_velocity=NULL WHERE date='2999-12-31'")
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/portfolio")
    assert resp.status_code == 200
    assert "US 10Y Treasury: N/A" in resp.text
    assert "US yields are stable or falling" not in resp.text
    assert "UK yields are stable or falling" in resp.text


@pytest.mark.pages
def test_earnings_volatility_page_loads(client):
    """GET /earnings-volatility must load the earnings volatility scanner."""
    _assert_page_ok(client, "/earnings-volatility", label="Earnings Volatility")


@pytest.mark.pages
def test_earnings_volatility_accuracy_page_loads(client):
    """GET /earnings-volatility/accuracy must load the prediction accuracy scorecard."""
    _assert_page_ok(client, "/earnings-volatility/accuracy", label="Earnings Volatility Accuracy")


@pytest.mark.pages
def test_earnings_volatility_page_renders_row_without_historical_move(client):
    """A ticker Yahoo has no past earnings for is stored with a NULL Historical Avg Move and still renders."""
    from db import database as _db
    from datetime import datetime, timedelta, timezone

    next_earnings = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO earnings_volatility "
            "(ticker, next_earnings_date, drift_sample_size_1d, last_updated) "
            "VALUES ('ZZNOHIST', ?, 0, datetime('now'))",
            (next_earnings,),
        )
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, next_earnings_date) VALUES ('ZZNOHIST', ?)", (next_earnings,))
        conn.commit()
    finally:
        conn.close()
    try:
        resp = client.get("/earnings-volatility")
        assert resp.status_code == 200
        assert "/stock/ZZNOHIST" in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM earnings_volatility WHERE ticker = 'ZZNOHIST'")
            conn.commit()
        finally:
            conn.close()


_EV_CUTOFF = "2026-07-19"


def _seed_earnings_vol_cases():
    """ZZEVOK matches stock_signals and is upcoming; ZZEVPAST matches but is before the cutoff; ZZEVMOVED is upcoming but stock_signals carries another date."""
    from db import database as _db

    cases = {
        "ZZEVOK": ("2026-07-25", "2026-07-25", 4.0),
        "ZZEVPAST": ("2026-07-10", "2026-07-10", 5.0),
        "ZZEVMOVED": ("2026-07-25", "2026-08-05", 6.0),
    }
    conn = _db.get_connection()
    try:
        for ticker, (ev_date, sig_date, implied) in cases.items():
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, next_earnings_date) VALUES (?, 10.0, 'USD', 'EQUITY', ?)",
                (ticker, sig_date),
            )
            conn.execute(
                "INSERT OR REPLACE INTO earnings_volatility (ticker, next_earnings_date, implied_move_pct, past_move_min_pct, past_move_max_pct, past_move_count, move_sessions, options_volume, last_updated) "
                "VALUES (?, ?, ?, 2.5, 7.25, 3, 2, 100, '2026-07-19')",
                (ticker, ev_date, implied),
            )
        conn.commit()
    finally:
        conn.close()
    return list(cases)


def _delete_earnings_vol_cases(tickers):
    from db import database as _db

    conn = _db.get_connection()
    try:
        for ticker in tickers:
            conn.execute("DELETE FROM earnings_volatility WHERE ticker = ?", (ticker,))
            conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
def test_signal_rows_blank_earnings_vol_when_past_or_date_moved():
    """Implied Move % stays populated only for a future date matching stock_signals; the row itself is always returned."""
    from pages.page_data_signal_rows import fetch_watchlist_signal_rows

    tickers = _seed_earnings_vol_cases()
    try:
        with patch("pages.page_data_signal_rows.earnings_vol_cutoff", return_value=_EV_CUTOFF):
            rows, _ = fetch_watchlist_signal_rows("SPY", tickers)
        by_ticker = {r["ticker"]: r for r in rows}
        assert set(by_ticker) == set(tickers)
        assert by_ticker["ZZEVOK"]["earnings_implied_move"] == 4.0
        for ticker in ("ZZEVPAST", "ZZEVMOVED"):
            assert by_ticker[ticker]["earnings_implied_move"] is None
    finally:
        _delete_earnings_vol_cases(tickers)


@pytest.mark.pages
def test_earnings_volatility_page_lists_only_current_rows(client):
    """The scanner page lists a future row matching stock_signals and hides past and date-mismatched rows."""
    tickers = _seed_earnings_vol_cases()
    try:
        with patch("pages.page_routes.earnings_vol_cutoff", return_value=_EV_CUTOFF):
            resp = client.get("/earnings-volatility")
        assert resp.status_code == 200
        assert "/stock/ZZEVOK" in resp.text
        assert "/stock/ZZEVPAST" not in resp.text
        assert "/stock/ZZEVMOVED" not in resp.text
        for heading in ("Implied Move", "Past Moves", "Open Interest"):
            assert f">{heading}</abbr></th>" in resp.text
        assert "Edge Score" not in resp.text
        assert "4.00%" in resp.text and "2.50% &ndash; 7.25%" in resp.text
    finally:
        _delete_earnings_vol_cases(tickers)


@pytest.mark.pages
def test_earnings_volatility_page_scope_filter(client):
    """The Scope selector defaults to Portfolio, and each row carries data-portfolio/
    data-watchlist attributes reflecting the ticker's actual membership so the
    client-side DataTables filter can default to showing Portfolio-only rows."""
    from db import database as _db
    from datetime import datetime, timedelta, timezone
    from db.account_store import get_watchlist_account, add_watchlist_item

    next_earnings = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO earnings_volatility "
            "(ticker, next_earnings_date, historical_avg_move_pct, last_updated) "
            "VALUES ('ZZSCOPEVOL', ?, 5.0, datetime('now'))",
            (next_earnings,),
        )
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, next_earnings_date) VALUES ('ZZSCOPEVOL', ?)", (next_earnings,))
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZSCOPEVOL", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/earnings-volatility")
        assert resp.status_code == 200
        assert 'id="scopeFilter"' in resp.text
        assert '<option value="portfolio" selected>Portfolio</option>' in resp.text
        assert '<option value="watchlist">Watchlist</option>' in resp.text
        assert '<option value="all">All</option>' in resp.text
        assert 'data-portfolio="0" data-watchlist="1"' in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZSCOPEVOL"))
            conn.execute("DELETE FROM earnings_volatility WHERE ticker = 'ZZSCOPEVOL'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_options_sandbox_page_loads(client):
    """GET /options-sandbox must load the options payoff calculator."""
    _assert_page_ok(client, "/options-sandbox", label="Options Sandbox")


@pytest.mark.pages
def test_news_page_loads(client):
    """GET /news must load the news feed reader page without a server error."""
    _assert_page_ok(client, "/news", label="News Feed")


@pytest.mark.pages
def test_tools_page_loads(client):
    """GET /tools must load the tools launcher page without a server error."""
    _assert_page_ok(client, "/tools", label="Tools")


@pytest.mark.pages
def test_markets_page_loads(client):
    """GET /markets must load the Markets page without a server error."""
    _assert_page_ok(client, "/markets", label="Markets")


@pytest.mark.pages
def test_markets_page_defaults_to_dynamic_view_with_no_cookie(client):
    resp = client.get("/markets")
    assert resp.status_code == 200
    assert 'window.MARKETS_DEFAULT_VIEW = "dynamic"' in resp.text


@pytest.mark.pages
def test_markets_page_respects_static_view_cookie(client):
    resp = client.get("/markets", cookies={"markets_view": "static"})
    assert resp.status_code == 200
    assert 'window.MARKETS_DEFAULT_VIEW = "static"' in resp.text


@pytest.mark.pages
def test_markets_page_rejects_invalid_view_cookie(client):
    resp = client.get("/markets", cookies={"markets_view": "bogus"})
    assert resp.status_code == 200
    assert 'window.MARKETS_DEFAULT_VIEW = "dynamic"' in resp.text


@pytest.mark.pages
def test_markets_page_defaults_to_showing_futures_with_no_cookie(client):
    resp = client.get("/markets")
    assert resp.status_code == 200
    assert "window.MARKETS_HIDE_US_FUTURES = false" in resp.text


@pytest.mark.pages
def test_markets_page_respects_hide_us_futures_cookie(client):
    resp = client.get("/markets", cookies={"markets_hide_us_futures": "1"})
    assert resp.status_code == 200
    assert "window.MARKETS_HIDE_US_FUTURES = true" in resp.text


# ── Index Detail (Markets page registry) ────────────────────────────────────────

@pytest.mark.pages
def test_index_detail_future_ticker_renders_its_own_page(client):
    """A direct hit on a future ticker's own URL renders that future's own detail page (the
    Markets page's tiles now link straight to it) rather than redirecting to its paired spot."""
    resp = client.get("/index/ES=F", follow_redirects=False)
    assert resp.status_code == 200
    assert "S&amp;P 500 Futures (ES=F)" in resp.text
    assert "Futures contract for" in resp.text
    assert '/index/^GSPC">US S&amp;P 500 (^GSPC)' in resp.text


@pytest.mark.pages
def test_index_detail_unknown_ticker_does_not_crash(client):
    """A ticker with no registry row at all (not spot, not a paired future) must not 500."""
    resp = client.get("/index/NOT_A_REAL_TICKER")
    assert resp.status_code == 200
    assert "NOT_A_REAL_TICKER" in resp.text


@pytest.mark.pages
def test_index_detail_new_ticker_shows_no_historical_data_placeholder(client, tmp_path, monkeypatch):
    """A newly-seeded ticker with no baseline_parquet must show the existing placeholder,
    not crash — confirmed no new bootstrap code path is needed. HISTORICAL_DIR is redirected
    to an empty tmp dir so this doesn't depend on ^AXJO genuinely lacking a real fetched
    parquet on disk — it's a tracked market_ticker_registry index (ASX 200) since the Markets
    page feature, so a dev/prod checkout that has ever run a daily fetch will have real data
    for it, which used to make this test's "no data" assumption false (found 2026-07-10)."""
    monkeypatch.setattr("pages.page_routes_macro.HISTORICAL_DIR", tmp_path)
    resp = client.get("/index/%5EAXJO")
    assert resp.status_code == 200
    assert "No historical data yet" in resp.text


@pytest.mark.pages
def test_index_detail_shows_futures_banner_when_cash_market_closed(client):
    with patch("pages.page_routes_macro.markets_engine.resolve_tile", return_value=("ES=F", "S&P 500 Futures", True)):
        resp = client.get("/index/%5EGSPC")
    assert resp.status_code == 200
    assert "Cash market closed" in resp.text
    assert '/index/ES=F">S&amp;P 500 Futures (ES=F)' in resp.text


@pytest.mark.pages
def test_index_detail_no_futures_banner_when_cash_market_open(client):
    with patch("pages.page_routes_macro.markets_engine.resolve_tile", return_value=("^GSPC", "US S&P 500", False)):
        resp = client.get("/index/%5EGSPC")
    assert resp.status_code == 200
    assert "cash market closed" not in resp.text


@pytest.mark.pages
def test_index_detail_wires_intraday_auto_refresh_globals(client):
    """The intraday chart must auto-refresh on load, mirroring the Stock Detail page —
    the refresh-status countdown element and the ENABLE_LIVE_ASSETS/INDEX_REFRESH_RATE_MS
    globals index_detail.js reads to drive it must be present."""
    resp = client.get("/index/%5EGSPC")
    assert resp.status_code == 200
    assert 'id="refresh-status"' in resp.text
    assert "window.ENABLE_LIVE_ASSETS" in resp.text
    assert "window.INDEX_REFRESH_RATE_MS" in resp.text


def _write_gilt_baseline(tmp_path, rows=700):
    import numpy as np
    import pandas as pd

    close = 4.0 + np.cumsum(np.random.default_rng(3).normal(0, 0.02, rows))
    pd.DataFrame({"Close": close}, index=pd.bdate_range("2024-01-01", periods=rows)).to_parquet(
        tmp_path / "UK_GILT_BASELINE.parquet"
    )


@pytest.mark.pages
def test_index_detail_gilt_renders_yield_history_from_close_only_baseline(client, tmp_path, monkeypatch):
    """UK10YG is an FT/BoE series whose baseline holds only Close: the candlestick/OBV macro chart,
    pivot levels, volume and Yahoo-refresh controls cannot apply, so the page shows a yield-history chart
    and Close-derived ranges and technicals instead of a failure placeholder."""
    _write_gilt_baseline(tmp_path)
    monkeypatch.setattr("pages.page_routes_macro.HISTORICAL_DIR", tmp_path)
    resp = client.get("/index/UK10YG")
    assert resp.status_code == 200
    assert "Chart unavailable" not in resp.text
    assert "UK10YG Yield - 2-Year Daily History" in resp.text
    assert "Yield Ranges" in resp.text
    assert "1-Year Low" in resp.text
    assert "Currency: GBP" in resp.text
    assert "window.INDEX_CLOSE_ONLY = true" in resp.text
    assert 'href="https://markets.ft.com/data/bonds/tearsheet/summary?s=UK10YG"' in resp.text
    for absent in ("refreshDataBtn", "Pivot Points", "Daily Low", "Volume:", "ATR %", "VaR (95%)", "Media Sentiment"):
        assert absent not in resp.text


@pytest.mark.pages
def test_index_detail_gilt_intraday_slot_plots_accumulated_ft_readings(client, tmp_path, monkeypatch):
    _write_gilt_baseline(tmp_path)
    monkeypatch.setattr("pages.page_routes_macro.HISTORICAL_DIR", tmp_path)
    with patch("pages.page_routes_macro.get_intraday_points", return_value=[[1_000_000.0, 5.40], [1_000_300.0, 5.42]]):
        resp = client.get("/index/UK10YG")
    assert "Today&#x27;s FT Yield Readings" in resp.text or "Today's FT Yield Readings" in resp.text
    assert "Not enough readings yet" not in resp.text


@pytest.mark.pages
def test_index_detail_gilt_with_a_single_reading_shows_the_placeholder(client, tmp_path, monkeypatch):
    _write_gilt_baseline(tmp_path)
    monkeypatch.setattr("pages.page_routes_macro.HISTORICAL_DIR", tmp_path)
    with patch("pages.page_routes_macro.get_intraday_points", return_value=[[1_000_000.0, 5.40]]):
        resp = client.get("/index/UK10YG")
    assert "Not enough readings yet" in resp.text


@pytest.mark.pages
def test_index_detail_yahoo_sourced_index_keeps_refresh_button_and_pivot_levels(client):
    resp = client.get("/index/%5EGSPC")
    assert resp.status_code == 200
    assert "refreshDataBtn" in resp.text
    assert "window.INDEX_CLOSE_ONLY = false" in resp.text


# ── Stock Detail ──────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_stock_detail_unknown_ticker_does_not_crash(client):
    """GET /stock/FAKEXYZ must not return 500 — the page renders a 'data not found' state."""
    resp = client.get("/stock/FAKEXYZ", follow_redirects=True)
    assert resp.status_code < 500, (
        f"Stock detail page crashed for unknown ticker: HTTP {resp.status_code}\n"
        f"Body: {resp.text[:500]}"
    )


@pytest.mark.pages
def test_stock_detail_missing_data_does_not_crash(client):
    """GET /stock/ZZNOTREAL99 must not return 500 (renders 'data not found' fallback)."""
    resp = client.get("/stock/ZZNOTREAL99", follow_redirects=True)
    assert resp.status_code < 500, (
        f"Stock detail page crashed for unknown ticker: HTTP {resp.status_code}"
    )


@pytest.mark.pages
def test_job_scheduling_timeline_page_renders_without_navbar(client):
    resp = client.get("/workflow-monitor/timeline")
    assert resp.status_code == 200
    assert "Job Scheduling Timeline" in resp.text
    assert "/static/js/job_scheduling_timeline.js" in resp.text
    assert 'id="jstChart"' in resp.text
    assert 'id="jstAxis"' in resp.text
    assert resp.text.index('id="jstSticky"') < resp.text.index("jst-legend") < resp.text.index('id="jstChart"')
    assert "app-navbar" not in resp.text


@pytest.mark.pages
def test_workflow_monitor_graph_page_renders_without_navbar(client):
    resp = client.get("/workflow-monitor/graph")
    assert resp.status_code == 200
    assert "Workflow Monitor — Dependency Graph" in resp.text
    assert 'id="wf-svg-wrap"' in resp.text
    assert "/static/js/workflow_tab.js" in resp.text
    assert "/static/js/workflow_monitor.js" in resp.text
    assert "app-navbar" not in resp.text
    assert "<style" not in resp.text and 'style="' not in resp.text


@pytest.mark.pages
@pytest.mark.restore_tables("market_pulse_cache", "stock_signals", "data_provenance")
@pytest.mark.parametrize("source, hidden", [("finviz", False), (None, True)], ids=["finviz", "yahoo"])
def test_stock_detail_names_the_source_of_a_price_that_is_not_from_yahoo(client, source, hidden):
    import time
    from db.database import get_connection

    conn = get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, last_updated, currency, quote_type, current_price) VALUES ('ZZQSRC', '2026-12-01 00:00:00', 'USD', 'EQUITY', 99.0)")
        conn.execute("INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) VALUES ('ZZQSRC', 'Q', 100.0, 1.0, 1.0, 1, ?)", (time.time(),))
        if source:
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('quote_snapshot', 'ZZQSRC', 'price', ?, '2026-12-01 00:00:00')", (source,))
        conn.commit()
    finally:
        conn.close()
    html = client.get("/stock/ZZQSRC").text
    badge = html.split('id="quote-source-ZZQSRC"', 1)[1].split("</span>", 1)[0]
    assert ("d-none" in badge) is hidden and ("Finviz" in badge) is not hidden


def test_stock_detail_embed_mode_still_shows_back_button(client):
    """Embed mode hides the full anchor nav (Verdict/Charts/Glossary etc.) and macro cards,
    but a bare Back button must still render — otherwise an embedded iframe (e.g. Home
    Assistant) has no way to return to the Watchlist/Portfolio page it was opened from."""
    resp = client.get("/stock/ZZNOTREAL99?embed=true", follow_redirects=True)
    assert resp.status_code < 500
    assert "history.back()" in resp.text
    assert "Verdict</a>" not in resp.text


@pytest.mark.pages
@pytest.mark.parametrize("path", [
    "/stock/%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E",
    "/stock/%26lt%3BSPAN%26gt%3BXSS",
    "/stock/A%20B",
])
def test_stock_detail_rejects_unsafe_ticker_with_404(client, path):
    """A ticker that fails safe_ticker_filename() must 404 rather than render a page that
    interpolates it (SEC 5/27, S5-1)."""
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 404
    assert "onerror" not in resp.text and "SPAN" not in resp.text


@pytest.mark.pages
def test_stock_detail_overlong_ticker_returns_404_not_500(client):
    """A charset-valid ticker beyond the file-name limit used to raise ENAMETOOLONG from
    intraday_chart_revision(); safe_ticker_filename() now refuses it, so the route 404s."""
    resp = client.get("/stock/ZZ" + "A" * 260, follow_redirects=False)
    assert resp.status_code == 404


@pytest.mark.pages
def test_stock_detail_chart_error_shows_fixed_message_not_exception_text(client, tmp_path, monkeypatch):
    import pandas as pd

    df = pd.DataFrame({
        "Open": [100.0, 101.0], "High": [102.0, 103.0],
        "Low": [99.0, 100.0], "Close": [101.0, 102.0], "Volume": [1000, 1100],
    }, index=pd.date_range("2026-01-01", periods=2))
    df.to_parquet(tmp_path / "ZZXSSCHART.parquet")
    monkeypatch.setattr("pages.page_data_stock_panels.HISTORICAL_DIR", tmp_path)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("<img src=x onerror=alert(1)> /opt/secret/path")

    monkeypatch.setattr("pages.page_data_stock_panels.create_macro_chart", _boom)
    resp = client.get("/stock/ZZXSSCHART", follow_redirects=True)
    assert resp.status_code == 200
    assert "Chart unavailable" in resp.text
    assert "See the server log for details." in resp.text
    assert "onerror=alert" not in resp.text
    assert "/opt/secret/path" not in resp.text


@pytest.mark.pages
def test_index_detail_chart_error_shows_fixed_message_not_exception_text(client, tmp_path, monkeypatch):
    import pandas as pd

    df = pd.DataFrame({
        "Open": [100.0, 101.0], "High": [102.0, 103.0],
        "Low": [99.0, 100.0], "Close": [101.0, 102.0], "Volume": [1000, 1100],
    }, index=pd.date_range("2026-01-01", periods=2))
    df.to_parquet(tmp_path / "^GSPC.parquet")
    monkeypatch.setattr("pages.page_routes_macro.HISTORICAL_DIR", tmp_path)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("<img src=x onerror=alert(1)> /opt/secret/path")

    monkeypatch.setattr("pages.page_routes_macro.create_macro_chart", _boom)
    resp = client.get("/index/%5EGSPC")
    assert resp.status_code == 200
    assert "Chart unavailable" in resp.text
    assert "onerror=alert" not in resp.text
    assert "/opt/secret/path" not in resp.text


@pytest.mark.pages
def test_stock_detail_quant_signals_only_does_not_crash(client, tmp_path, monkeypatch):
    """A ticker that has a quant_signals row but no stock_signals row yet (e.g. freshly
    fetched, before the full nightly pipeline has run) hits the 'UNIVERSE SCAN ONLY'
    fallback in pages/page_data_stock.py — that dict must carry every key stock_detail.html reads
    (fifty_two_week_low/high, ma_50_day, ma_200_day, country), or the template 500s.
    The page_action block that reads those keys only renders when a daily Parquet file
    exists for the ticker, so one must be written here to actually exercise that path."""
    import pandas as pd
    from db import database as _db

    historical_dir = tmp_path / "historical"
    historical_dir.mkdir()
    df = pd.DataFrame({
        "Open": [100.0, 101.0], "High": [102.0, 103.0],
        "Low": [99.0, 100.0], "Close": [101.0, 102.0], "Volume": [1000, 1100],
    }, index=pd.date_range("2026-01-01", periods=2))
    df.to_parquet(historical_dir / "ZZQUANTONLY.parquet")
    monkeypatch.setattr("pages.page_data_stock_panels.HISTORICAL_DIR", historical_dir)

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT INTO quant_signals (ticker, date, close_price, volume, sma_50, sma_200) "
            "VALUES ('ZZQUANTONLY', '2026-01-05', 100.0, 1000, 95.0, 90.0)"
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.get("/stock/ZZQUANTONLY", follow_redirects=True)
    assert resp.status_code < 500, (
        f"Stock detail page crashed for quant_signals-only ticker: HTTP {resp.status_code}\n"
        f"Body: {resp.text[:500]}"
    )

    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM quant_signals WHERE ticker = 'ZZQUANTONLY'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
def test_stock_detail_shows_setup_and_derived_tags(client):
    """Stock Detail must show the same badge-style tags as Portfolio/Watchlist —
    setup_tags (candlestick patterns), Trap Monitor phase, and every currently-active
    Pattern Detection family (not just Head & Shoulders) — next to the header."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, setup_tags) "
            "VALUES ('ZZTAGGED', 50.0, 'USD', 'EQUITY', ?)",
            ('[{"name": "Bullish Engulfing", "tooltip": "A bullish reversal candlestick pattern."}]',),
        )
        conn.execute(
            "INSERT INTO trap_monitor_results (ticker, phase) VALUES ('ZZTAGGED', 'BULL_TRAP')"
        )
        conn.execute(
            """INSERT INTO pattern_detection_results
               (ticker, pattern_family, pattern_type, phase, points_json, lines_json, scan_ts)
               VALUES ('ZZTAGGED', 'head_shoulders', 'regular', 'CONFIRMED', '[]', '[]', '2026-01-01 00:00:00')"""
        )
        conn.execute(
            """INSERT INTO pattern_detection_results
               (ticker, pattern_family, pattern_type, phase, points_json, lines_json, scan_ts)
               VALUES ('ZZTAGGED', 'double_top_bottom', 'double_bottom', 'FORMING', '[]', '[]', '2026-01-01 00:00:00')"""
        )
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZTAGGED", follow_redirects=True)
        assert resp.status_code < 500
        assert "Bullish Engulfing" in resp.text
        assert "setup-tag" in resp.text
        assert "Head &amp; Shoulders (Confirmed)" in resp.text
        assert "Double Bottom (Forming)" in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZTAGGED'")
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'ZZTAGGED'")
            conn.execute("DELETE FROM pattern_detection_results WHERE ticker = 'ZZTAGGED'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
@pytest.mark.parametrize("ticker, pe, debt_to_equity, expected", [
    ("ZZYSDE843", None, 84.3, False),
    ("ZZYSDE843PE", 20.0, 84.3, False),
    ("ZZYSDE180", 20.0, 180.0, True),
])
def test_stock_detail_yield_sensitive_tag_reads_debt_to_equity_as_percent(client, ticker, pe, debt_to_equity, expected):
    """stock_signals.debt_to_equity is on Yahoo's percent scale (84.3 = 0.84x), so the tag's debt threshold is 150, not 1.5."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, yield_correlation, trailing_pe, debt_to_equity) "
            "VALUES (?, 50.0, 'USD', 'EQUITY', -0.5, ?, ?)",
            (ticker, pe, debt_to_equity),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get(f"/stock/{ticker}", follow_redirects=True)
        assert resp.status_code == 200
        assert ("Yield Sensitive" in resp.text) is expected
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (ticker,))
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_shows_a_funds_ytd_return_as_the_percent_yahoo_gives(client):
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, ytd_return) VALUES ('ZZYTDFUND', 50.0, 'USD', 'ETF', 8.70917)")
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZYTDFUND", follow_redirects=True)
        assert resp.status_code == 200 and "8.71%" in resp.text and "870.92%" not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZYTDFUND'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_trap_phase_button_shown_when_not_neutral(client):
    """A ticker with a non-NEUTRAL Trap Monitor phase must get a sub-menu button labeled
    with the phase's display name, linking to the shared /trap-monitor page."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZTRAPBTN', 50.0, 'USD', 'EQUITY')"
        )
        conn.execute(
            "INSERT INTO trap_monitor_results (ticker, phase) VALUES ('ZZTRAPBTN', 'ACTIVE_SELLOFF')"
        )
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZTRAPBTN", follow_redirects=True)
        assert resp.status_code < 500
        assert '<a href="/trap-monitor" class="btn btn-outline-secondary btn-sm">Active Selloff</a>' in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZTRAPBTN'")
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'ZZTRAPBTN'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_trap_phase_button_hidden_when_neutral(client):
    """A ticker whose Trap Monitor phase is NEUTRAL must not show the trap-phase button."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZTRAPNEUT', 50.0, 'USD', 'EQUITY')"
        )
        conn.execute(
            "INSERT INTO trap_monitor_results (ticker, phase) VALUES ('ZZTRAPNEUT', 'NEUTRAL')"
        )
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZTRAPNEUT", follow_redirects=True)
        assert resp.status_code < 500
        assert '<a href="/trap-monitor"' not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZTRAPNEUT'")
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'ZZTRAPNEUT'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_etf_predictor_button_shown_when_configured(client):
    """A ticker configured as an ETF Predictor's etf_ticker must get a sub-menu button
    linking to that config's detail page."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZETFBTN', 50.0, 'USD', 'ETF')"
        )
        cursor = conn.execute(
            "INSERT INTO etf_predictor_configs (name, etf_ticker, constituents) "
            "VALUES ('ZZETFBTN Test Config', 'ZZETFBTN', '[]')"
        )
        config_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZETFBTN", follow_redirects=True)
        assert resp.status_code < 500
        assert f'<a href="/etf-predictor/{config_id}" class="btn btn-outline-secondary btn-sm">&#128202; ETF Predictor</a>' in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZETFBTN'")
            conn.execute("DELETE FROM etf_predictor_configs WHERE etf_ticker = 'ZZETFBTN'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_etf_predictor_button_hidden_when_not_configured(client):
    """A ticker with no matching ETF Predictor config must not show the button."""
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZNOETFBTN', 50.0, 'USD', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    try:
        resp = client.get("/stock/ZZNOETFBTN", follow_redirects=True)
        assert resp.status_code < 500
        assert "ETF Predictor</a>" not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZNOETFBTN'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_held_ticker_without_a_price_still_shows_position_targets_box(client):
    """A held ticker with no stock_signals price has no "Your Position" box (its P&L math needs a
    price) but the Position Targets box needs none, so it must still list the holding account."""
    from db import database as _db

    account_id = _db.create_account("Unpriced Held Account", "GBP", initial_cash=0.0)
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="ZZUNPRICED", currency="GBP",
                        quantity=3, unit_price=10, exchange_rate=1.0)
    try:
        resp = client.get("/stock/ZZUNPRICED", follow_redirects=True)
        assert resp.status_code < 500
        assert "Position Targets" in resp.text
        assert "Unpriced Held Account" in resp.text
        assert "Your Position (Global Aggregation)" not in resp.text
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_stock_detail_watchlist_only_ticker_shows_position_targets_box(client):
    """A ticker with no built-in-account holding but present on the Watchlist has no
    "Your Position" box (portfolio_math is None), but must still get a standalone
    "Position Targets" box with a Watchlist row, since Set Targets no longer lives
    inside the Your Position box."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZWATCHONLY', 50.0, 'USD', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZWATCHONLY", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/stock/ZZWATCHONLY", follow_redirects=True)
        assert resp.status_code < 500
        assert "Position Targets" in resp.text
        assert "Watchlist" in resp.text
        assert "Your Position (Global Aggregation)" not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZWATCHONLY"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZWATCHONLY'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_gbp_target_input_prefilled_in_pounds_not_pence(client):
    """A GBp (LSE pence) holding_price_limits row stored as raw pence (e.g. 637) must
    prefill the Position Targets input box in pounds (6.37), matching the ML suggestion's
    units — not the raw pence value, which previously redisplayed as 0.06 after a user
    typed the suggested pounds figure and it was saved unconverted."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item, upsert_holding_price_limit

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZGBPTARGET.L', 637.0, 'GBp', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZGBPTARGET.L", currency="GBp", quote_type="EQUITY")
    upsert_holding_price_limit(wl["id"], "ZZGBPTARGET.L", low_limit=637.0, high_limit=650.0)

    try:
        resp = client.get("/stock/ZZGBPTARGET.L", follow_redirects=True)
        assert resp.status_code < 500
        assert 'value="6.37"' in resp.text
        assert 'value="6.5"' in resp.text
        assert 'value="637.0"' not in resp.text
        assert 'value="650.0"' not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZGBPTARGET.L"))
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZGBPTARGET.L"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZGBPTARGET.L'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_gbp_ticker_no_target_set_does_not_crash(client):
    """A GBp (LSE pence) watchlist ticker with no holding_price_limits row at all must not
    500 — limits.get('low_limit') is None (real None), not Jinja Undefined, so the pence
    conversion's `is not none` check must correctly skip the division."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZNOTARGET.L', 637.0, 'GBp', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZNOTARGET.L", currency="GBp", quote_type="EQUITY")

    try:
        resp = client.get("/stock/ZZNOTARGET.L", follow_redirects=True)
        assert resp.status_code < 500
        assert "Position Targets" in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZNOTARGET.L"))
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZNOTARGET.L"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZNOTARGET.L'")
            conn.commit()
        finally:
            conn.close()


def _seed_without_signal_currency(ticker, price, profile_currency=None):
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) VALUES (?, ?, NULL, 'EQUITY')",
            (ticker, price),
        )
        if profile_currency:
            conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, currency) VALUES (?, ?)", (ticker, profile_currency))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
def test_stock_detail_with_an_unknown_currency_shows_no_profit_sizing_or_targets(client, tmp_path, monkeypatch):
    import pandas as pd
    from db import database as _db

    pd.DataFrame(
        {"Open": [630.0, 634.0], "High": [640.0, 641.0], "Low": [625.0, 630.0], "Close": [634.0, 637.0], "Volume": [1000, 1100]},
        index=pd.date_range("2026-01-01", periods=2),
    ).to_parquet(tmp_path / "ZZNOCCY.L.parquet")
    monkeypatch.setattr("pages.page_data_stock_panels.HISTORICAL_DIR", tmp_path)
    _seed_without_signal_currency("ZZNOCCY.L", 637.0)
    account_id = _db.create_account("Unknown Currency Account", "GBP", initial_cash=0.0)
    _db.add_transaction(account_id, "Buy", "2026-01-05", ticker="ZZNOCCY.L", currency="GBP",
                        quantity=3, unit_price=5, exchange_rate=1.0)
    try:
        resp = client.get("/stock/ZZNOCCY.L")
        assert resp.status_code == 200
        html = resp.text
        assert "Currency: not known" in html
        assert "Currency not known, so value and profit cannot be worked out." in html
        assert "Currency not known, so targets cannot be set here." in html
        assert "Currency not known, so a position size cannot be worked out." in html
        assert "Position Targets" in html
        # The price and the day high from the daily file, so the checks below cannot pass on panels that never rendered.
        assert "637.00" in html and "641.00" in html
        for absent in ('id="position-sizing-panel"', 'id="setTargetsToggle"', "Unrealized P&amp;L", "Avg VWAP Cost",
                       "Currency: None", 'data-currency="None"'):
            assert absent not in html, absent
        assert not re.search(r"\d\s+(None|USD)\b", html)
        assert re.search(r"window\.STOCK_CURRENCY\s+= null;", html)
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
@pytest.mark.parametrize("ticker, price, profile, currency, shown", [
    ("ZZNOCCYUS", 50.0, None, "USD", "50.00 USD"),
    ("ZZPROFCCY.L", 637.0, "GBp", "GBp", "6.37 GBP"),
])
def test_stock_detail_currency_without_a_signal_currency(client, ticker, price, profile, currency, shown):
    _seed_without_signal_currency(ticker, price, profile)

    resp = client.get(f"/stock/{ticker}")

    assert resp.status_code == 200
    assert f"Currency: {currency}" in resp.text
    assert shown in resp.text
    assert 'id="position-sizing-panel"' in resp.text


@pytest.mark.pages
def test_the_minimum_price_check_gets_the_profile_currency(client):
    from db import database as _db

    _seed_without_signal_currency("ZZLIQ.L", 637.0, "GBp")
    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES ('ZZLIQ.L', 637.0, NULL)")
        conn.commit()
    finally:
        conn.close()
    with patch("pages.page_data_stock.report_liquid_tickers", return_value=set()) as liquid:
        assert client.get("/stock/ZZLIQ.L").status_code == 200
    assert liquid.call_args.args[0][0]["currency"] == "GBp"


@pytest.mark.pages
def test_index_detail_prefers_the_profile_currency_over_the_signal_one(client):
    from db import database as _db

    conn = _db.get_connection()
    try:
        conn.execute("INSERT OR REPLACE INTO asset_profiles (ticker, company_name, currency) VALUES ('^ZZIDX', 'Zz Index', 'KRW')")
        conn.execute("INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency) VALUES ('^ZZIDX', 300.0, 'USD')")
        conn.commit()
    finally:
        conn.close()
    assert "Currency: KRW" in client.get("/index/%5EZZIDX").text


@pytest.mark.pages
def test_index_detail_with_an_unknown_currency_says_not_known(client):
    resp = client.get("/index/%5EZZNOCCY")

    assert resp.status_code == 200
    assert "Currency: not known" in resp.text


@pytest.mark.pages
def test_stock_detail_stale_pulse_fallback_price_does_not_crash(client):
    """get_all_cached_pulse() intentionally sets change_pct/is_positive to None when a
    stuck market_pulse_cache row falls back to stock_signals.current_price (see its own
    docstring) — cp is still truthy in that case, so the template must not assume
    cp.change_pct is numeric just because cp exists. Reproduces a real 500 (TypeError:
    NoneType doesn't define __round__) seen after a market_pulse_cache row went stale."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, last_updated) "
            "VALUES ('ZZSTALEPULSE', 105.0, 'USD', 'EQUITY', datetime('now'))"
        )
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
            "VALUES ('ZZSTALEPULSE', 'ZZ Stale Pulse', 100.0, 5.0, 5.0, 1, 0)"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZSTALEPULSE", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/stock/ZZSTALEPULSE", follow_redirects=True)
        assert resp.status_code < 500, (
            f"Stock detail page crashed on a stale-pulse fallback price: HTTP {resp.status_code}\n"
            f"Body: {resp.text[:500]}"
        )
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZSTALEPULSE"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZSTALEPULSE'")
            conn.execute("DELETE FROM market_pulse_cache WHERE ticker = 'ZZSTALEPULSE'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_shows_drift_stats_with_thumbs_icon(client):
    """The near-earnings panel shows Drift 1D/5D/20D (same drift_avg_pct_Nd/drift_up_count_Nd/
    drift_sample_size_Nd figures as the Earnings Volatility page) instead of Implied Move/Options
    Edge, with a thumbs-up icon next to a horizon whose most recent resolved
    earnings_drift_predictions event moved with the historical-average direction."""
    from db import database as _db
    from datetime import datetime, timedelta, timezone
    from db.account_store import get_watchlist_account, add_watchlist_item

    next_earnings = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    past_earnings = (datetime.now(timezone.utc) - timedelta(days=100)).strftime("%Y-%m-%d")

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, next_earnings_date) "
            "VALUES ('ZZDRIFTDET', 50.0, 'USD', 'EQUITY', ?)",
            (next_earnings,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO earnings_volatility "
            "(ticker, next_earnings_date, drift_avg_pct_1d, drift_up_count_1d, drift_sample_size_1d, "
            " drift_avg_pct_5d, drift_up_count_5d, drift_sample_size_5d, "
            " drift_avg_pct_20d, drift_up_count_20d, drift_sample_size_20d, last_updated) "
            "VALUES ('ZZDRIFTDET', ?, 2.31, 3, 4, 4.10, 3, 4, -1.50, 1, 4, datetime('now'))",
            (next_earnings,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO earnings_drift_predictions "
            "(ticker, earnings_date, predicted_ts, pre_earnings_close, sample_size, direction_correct_1d) "
            "VALUES ('ZZDRIFTDET', ?, datetime('now'), 100.0, 4, 1)",
            (past_earnings,),
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZDRIFTDET", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/stock/ZZDRIFTDET", follow_redirects=True)
        assert resp.status_code < 500
        assert "Drift 1D:" in resp.text
        assert "Drift 5D:" in resp.text
        assert "Drift 20D:" in resp.text
        assert "3/4 up" in resp.text
        assert "&#128077;" in resp.text  # thumbs up for the resolved 1d event
        assert "Implied Move" not in resp.text
        assert "Options Edge" not in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZDRIFTDET"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZDRIFTDET'")
            conn.execute("DELETE FROM earnings_volatility WHERE ticker = 'ZZDRIFTDET'")
            conn.execute("DELETE FROM earnings_drift_predictions WHERE ticker = 'ZZDRIFTDET'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_stock_detail_shows_the_post_earnings_notice_for_a_recently_past_report(client):
    from datetime import datetime, timedelta, timezone
    from db import database as _db

    reported = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, next_earnings_date) "
            "VALUES ('ZZPOSTERN', 50.0, 'USD', 'EQUITY', ?)",
            (reported,),
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.get("/stock/ZZPOSTERN")
    assert resp.status_code == 200
    assert f"Post-Earnings: The report was recently released on {reported}." in resp.text
    assert "Next Earnings Report is scheduled" not in resp.text


@pytest.mark.pages
def test_watchlist_page_stale_pulse_fallback_price_does_not_crash(client):
    """Same fallback scenario as test_stock_detail_stale_pulse_fallback_price_does_not_crash,
    but on the /watchlist table row itself, which reads the same cached_pulse dict."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, last_updated) "
            "VALUES ('ZZSTALEPULSEWL', 105.0, 'USD', 'EQUITY', datetime('now'))"
        )
        conn.execute(
            "INSERT OR REPLACE INTO market_pulse_cache (ticker, name, price, change_pts, change_pct, is_positive, last_updated) "
            "VALUES ('ZZSTALEPULSEWL', 'ZZ Stale Pulse WL', 100.0, 5.0, 5.0, 1, 0)"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    assert wl is not None
    add_watchlist_item(wl["id"], "ZZSTALEPULSEWL", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist", follow_redirects=True)
        assert resp.status_code < 500, (
            f"Watchlist page crashed on a stale-pulse fallback price: HTTP {resp.status_code}\n"
            f"Body: {resp.text[:500]}"
        )
        assert "ZZSTALEPULSEWL" in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZSTALEPULSEWL"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZSTALEPULSEWL'")
            conn.execute("DELETE FROM market_pulse_cache WHERE ticker = 'ZZSTALEPULSEWL'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_watchlist_ticker_link_propagates_embed_token(client):
    """When /watchlist is loaded with ?embed=true&embed_token=..., its ticker links to
    /stock/{ticker} must carry the same embed_token — otherwise clicking through from an
    embedded (no-session-cookie) view hits the login-redirect middleware branch."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZEMBEDLINK', 50.0, 'USD', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZEMBEDLINK", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist?embed=true&embed_token=my-test-token")
        assert resp.status_code < 500
        assert "/stock/ZZEMBEDLINK?embed=true&embed_token=my-test-token" in resp.text
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZEMBEDLINK"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZEMBEDLINK'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_watchlist_page_renders_new_analytics_and_removed_sections(client):
    """The Watchlist analytics overhaul: forensic score columns, Quality Grade / report-screen /
    trap / bubble badges render for a seeded ticker, and the Market Pulse widget + US 10Y
    Treasury / UK 10Y Gilt cards are gone from the page entirely."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (
                ticker, current_price, currency, quote_type, composite_score, sector,
                piotroski_f_score, altman_z_score, beneish_m_score,
                roe, debt_to_equity, profit_margin, revenue_growth, current_ratio, trailing_pe,
                next_earnings_date, last_updated
            ) VALUES (
                'ZZANALYTICS', 100.0, 'USD', 'EQUITY', 70, 'Technology',
                2, 1.2, -1.0,
                0.20, 30, 0.15, 0.10, 2.0, 20,
                NULL, datetime('now')
            )
        """)
        conn.execute(
            "INSERT OR REPLACE INTO trap_monitor_results (ticker, phase) VALUES ('ZZANALYTICS', 'BULL_TRAP_RISK')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO bubble_radar_metrics (ticker, scan_date, flag) VALUES ('ZZANALYTICS', '2026-07-10', 'bubble')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZANALYTICS", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist")
        assert resp.status_code == 200
        body = resp.text
        assert "Grade A" in body
        assert "Quality Compounder" in body
        assert "Bull Trap Risk" in body
        assert "Bubble Risk" in body
        assert "Piotroski" in body
        assert "Altman Z" in body
        assert "Beneish M" in body
        assert "macro-cards-container" not in body
        assert "US 10Y Treasury" not in body
        assert "UK 10Y Gilt" not in body
        assert 'id="sectorFilter"' in body
        assert '<option value="Technology">Technology</option>' in body
        assert '<option value="Quality Compounder">Quality Compounder</option>' in body
        assert '<option value="Bubble Risk">Bubble Risk</option>' in body
        assert 'data-sector="Technology"' in body
        row_html = body[body.index('data-ticker="ZZANALYTICS"'):].split('</tr>')[0]
        assert '<td data-sort="9999-12-31" class="num-cell">-</td>' in row_html
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZANALYTICS"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZANALYTICS'")
            conn.execute("DELETE FROM trap_monitor_results WHERE ticker = 'ZZANALYTICS'")
            conn.execute("DELETE FROM bubble_radar_metrics WHERE ticker = 'ZZANALYTICS'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_portfolio_and_watchlist_thead_th_count_matches_column_registry(client):
    """Regression guard against PORTFOLIO_CORE_COLUMNS/WATCHLIST_CORE_COLUMNS (hand-maintained,
    must mirror the templates' hardcoded <thead> order) drifting from the real rendered markup."""
    from helpers import table_columns_helpers as tch

    for page, url in (("portfolio", "/portfolio"), ("watchlist", "/watchlist")):
        resp = client.get(url)
        assert resp.status_code == 200
        rendered = resp.text.count("data-col-key=")
        # Body rows also carry data-col-key on optional <td>s, but the count of distinct <th>
        # entries is what column_picker.js indexes against — check the <thead> slice only.
        thead = resp.text[resp.text.index("<thead>"):resp.text.index("</thead>")]
        th_count = thead.count("data-col-key=")
        assert th_count == len(tch.all_columns_for_page(page)), (
            f"{page}: rendered {th_count} <th data-col-key> but registry has "
            f"{len(tch.all_columns_for_page(page))} columns"
        )


@pytest.mark.pages
def test_watchlist_page_colours_forensic_scores_by_their_stored_flags(client):
    """A flagged score is metric-poor, a clean one metric-excellent, and one of a model not suited to the company has no colour."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    tickers = {"ZZALTGREY": (1.5, "", ""), "ZZALTDISTRESS": (0.9, "altman", ""), "ZZALTBANK": (0.8, "", "piotroski,altman,beneish")}
    conn = _db.get_connection()
    try:
        for t, (z, flags, unsuited) in tickers.items():
            conn.execute(
                "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, composite_score, altman_z_score, "
                "piotroski_f_score, piotroski_checks, forensic_flags, forensic_unsuited) VALUES (?, 10.0, 'USD', 'EQUITY', 50, ?, 5, 7, ?, ?)", (t, z, flags, unsuited))
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    for t in tickers:
        add_watchlist_item(wl["id"], t, currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist")
        assert resp.status_code == 200
        body = resp.text
        assert "Below 1.1 signals distress risk." in body
        grey_row = body[body.index('data-ticker="ZZALTGREY"'):].split('</tr>')[0]
        distress_row = body[body.index('data-ticker="ZZALTDISTRESS"'):].split('</tr>')[0]
        assert '<span class="metric-excellent">1.50</span>' in grey_row
        assert '<span class="metric-poor">0.90</span>' in distress_row
        bank_row = body[body.index('data-ticker="ZZALTBANK"'):].split('</tr>')[0]
        assert '<span class="">0.80</span>' in bank_row and '<span class="">5 of 7</span>' in bank_row
    finally:
        conn = _db.get_connection()
        try:
            for t in tickers:
                conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], t))
                conn.execute("DELETE FROM stock_signals WHERE ticker = ?", (t,))
            conn.commit()
        finally:
            conn.close()


def _watchlist_config(shown, **overrides):
    """The saved config with `shown` as the Watchlist's visible optional columns; config.json is never written."""
    from config import load_config

    config = load_config()
    return {**config, "UI_PREFERENCES": {**config.get("UI_PREFERENCES", {}), "WATCHLIST_SHOWN_OPTIONAL_COLUMNS": list(shown)}, **overrides}


def _watchlist_table(body):
    """(header count, {ticker: row html}, {ticker: <td> count}) of the Watchlist table."""
    table = body[body.index('id="dataTable"'):].split('</table>')[0]
    headers = len(re.findall(r"<th[\s>]", table.split('</thead>')[0]))
    rows = {re.search(r'data-ticker="([^"]*)"', row).group(1): row
            for row in table.split('<tbody')[1].split('</tr>') if 'data-ticker="' in row}
    return headers, rows, {ticker: len(re.findall(r"<td[\s>]", row)) for ticker, row in rows.items()}


def _deferred_list(body):
    return json.loads(re.search(r"window\.WATCHLIST_DEFERRED_COLUMNS = (.*?);\n", body).group(1))


@pytest.mark.pages
def test_watchlist_page_renders_new_optional_columns_for_seeded_ticker(client):
    """New optional Watchlist columns (Fundamentals + Watchlist's Exit Target parity gap) render
    with the correct GBp-aware/percent formatting for a seeded ticker."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (
                ticker, current_price, currency, quote_type, composite_score, sector,
                trailing_pe, roe
            ) VALUES ('ZZOPTCOL', 500.0, 'GBp', 'EQUITY', 55, 'Technology', 18.5, 0.20)
        """)
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZOPTCOL", currency="GBp", quote_type="EQUITY")

    def get(url, shown=()):
        with patch("pages.page_routes_portfolio.load_config", return_value=_watchlist_config(shown)):
            resp = client.get(url)
        assert resp.status_code == 200
        headers, rows, cell_counts = _watchlist_table(resp.text)
        assert set(cell_counts.values()) == {headers}
        return resp.text, rows

    try:
        body, rows = get("/watchlist")
        for key in ("trailing_pe", "roe", "vp_exit_zone"):
            assert f'<th data-col-key="{key}">' in body
            assert f'data-col-key="{key}"' not in rows["ZZOPTCOL"]
            assert key in _deferred_list(body)
        assert '<td class="num-cell" data-sort=""></td>' in rows["ZZOPTCOL"]
        assert '18.50' not in rows["ZZOPTCOL"] and '20.00%' not in rows["ZZOPTCOL"]
        assert 'data-col-key="position_value"' not in rows["ZZOPTCOL"] and "position_value" in _deferred_list(body)
        assert not re.search(r'<script[^>]*src="[^"]*plotly', body)

        fetched = client.get("/api/watchlist/columns?keys=trailing_pe,roe").json()
        assert fetched["status"] == "success" and set(fetched["rows"]) == set(rows)
        cells = {c["key"]: c["display"] for c in fetched["rows"]["ZZOPTCOL"]}
        assert cells == {"trailing_pe": "18.50", "roe": "20.00%"}

        body, rows = get("/watchlist", shown=["trailing_pe"])
        assert "trailing_pe" not in _deferred_list(body) and "roe" in _deferred_list(body)
        assert 'data-col-key="trailing_pe"' in rows["ZZOPTCOL"] and '18.50' in rows["ZZOPTCOL"]
        assert '20.00%' not in rows["ZZOPTCOL"]

        body, rows = get("/watchlist?embed=true")
        assert _deferred_list(body) == []
        assert '18.50' in rows["ZZOPTCOL"] and '20.00%' in rows["ZZOPTCOL"]
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZOPTCOL"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZOPTCOL'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
@pytest.mark.restore_tables("watchlist_target_changes", "account_benchmark_tickers", "account_performance_cache", "account_price_history", "account_transactions", "earnings_volatility", "etf_predictor_configs", "macro_calendar", "stock_signals", "system_notifications", "data_source_call_log", "data_source_call_stats", "xray_risk_cache", "xray_dividend_cache", "watchlist_items")
@pytest.mark.parametrize("ghostfolio", [True, False])
def test_watchlist_page_renders_xray_and_earnings_vol_columns_for_seeded_ticker(client, ghostfolio):
    """The stage-2 deferred columns (X-ray beta/annualised vol/dividend yield, Earnings
    Volatility implied move) render correctly for a ticker with rows in all three
    backing tables, using the fixed X-ray benchmark (xray_engine.BENCHMARK_SYMBOL)."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item
    from helpers.portfolio_service import risk_currency
    from risk.xray_engine import BENCHMARK_SYMBOL

    conn = _db.get_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type, composite_score, next_earnings_date)
            VALUES ('ZZXRAYVOL', 100.0, 'USD', 'EQUITY', 55, '2026-07-25')
        """)
        conn.execute(
            "INSERT OR REPLACE INTO xray_risk_cache (ticker, benchmark, last_updated, beta, annualized_vol, base_currency) "
            "VALUES ('ZZXRAYVOL', ?, '2026-07-19', 1.234, 0.256, ?)",
            (BENCHMARK_SYMBOL, risk_currency()),
        )
        conn.execute(
            "INSERT OR REPLACE INTO xray_dividend_cache (ticker, data_source, last_updated, dividend_yield_pct, dividend_in_base_currency) "
            "VALUES ('ZZXRAYVOL', 'YAHOO', '2026-07-19', 0.0345, 12.0)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO earnings_volatility (ticker, next_earnings_date, implied_move_pct, options_volume, last_updated) "
            "VALUES ('ZZXRAYVOL', '2026-07-25', 4.23, 500, '2026-07-19')"
        )
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZXRAYVOL", currency="USD", quote_type="EQUITY")

    keys = ("xray_beta", "xray_annualized_vol", "xray_dividend_yield", "earnings_implied_move")
    config = _watchlist_config(keys, GHOSTFOLIO_ENABLED=ghostfolio)
    try:
        with patch("pages.page_data_signal_rows.earnings_vol_cutoff", return_value="2026-07-19"), \
                patch("pages.page_data_signal_rows.load_config", return_value=config), \
                patch("helpers.table_columns_helpers.load_config", return_value=config), \
                patch("pages.page_routes_portfolio.load_config", return_value=config):
            resp = client.get("/watchlist")
        assert resp.status_code == 200
        body = resp.text
        for key in ("xray_beta", "xray_annualized_vol", "earnings_implied_move"):
            assert f'data-col-key="{key}"' in body
        assert ('data-col-key="xray_dividend_yield"' in body) is ghostfolio
        row_html = body[body.index('data-ticker="ZZXRAYVOL"'):].split('</tr>')[0]
        assert "1.23" in row_html       # beta, ratio2
        assert "25.60%" in row_html     # annualized_vol, fraction -> pct_from_fraction
        assert ("3.45%" in row_html) is ghostfolio  # Ghostfolio fraction -> pct_from_fraction; the cache is not read without Ghostfolio
        assert "4.2%" in row_html       # implied move, pct_raw
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZXRAYVOL"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZXRAYVOL'")
            conn.execute("DELETE FROM xray_risk_cache WHERE ticker = 'ZZXRAYVOL'")
            conn.execute("DELETE FROM xray_dividend_cache WHERE ticker = 'ZZXRAYVOL'")
            conn.execute("DELETE FROM earnings_volatility WHERE ticker = 'ZZXRAYVOL'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
@pytest.mark.parametrize("keys", ["no_such_column", "trailing_pe,no_such_column"])
def test_watchlist_columns_rejects_unknown_keys(client, keys):
    resp = client.get(f"/api/watchlist/columns?keys={keys}")
    assert resp.status_code == 400
    assert resp.json() == {"status": "error", "message": "Unknown column."}


@pytest.mark.pages
def test_portfolio_and_watchlist_render_views_bootstrap_with_defaults(client):
    """window.*_VIEWS must be present on both pages and default to the 3 built-in views when
    nothing has been saved yet — this bootstrap script is unconditional (unlike the toolbar
    buttons, which only render once the page has content to act on)."""
    for global_name, url in (("PORTFOLIO_VIEWS", "/portfolio"), ("WATCHLIST_VIEWS", "/watchlist")):
        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.text
        assert f"window.{global_name} = " in body
        assert "Technical Signals" in body
        assert "Position Targets" in body
        assert 'id="targetFilter"' not in body


@pytest.mark.pages
def test_portfolio_page_renders_views_button_when_holdings_exist(client):
    """The Views/Columns toolbar (like the pre-existing Columns button) only renders once the
    Portfolio page has a summary to show — confirm the button appears for a real holding."""
    from db.database import create_account, add_transaction, get_connection as _get_conn

    conn = _get_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type) "
            "VALUES ('ZZVIEWSBTN', 50.0, 'USD', 'EQUITY')"
        )
        conn.commit()
    finally:
        conn.close()

    aid = create_account("Views Button Test Account", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZVIEWSBTN", company_name="Views Btn Co",
                     currency="USD", quantity=2, unit_price=50, exchange_rate=1.0)

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="viewsPickerToggle"' in body
    assert 'id="viewsPickerMenu"' in body


@pytest.mark.pages
def test_watchlist_page_renders_views_button(client):
    resp = client.get("/watchlist")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="viewsPickerToggle"' in body
    assert 'id="viewsPickerMenu"' in body


@pytest.mark.pages
def test_portfolio_page_renders_watchlist_parity_columns_for_builtin_holding(client):
    """Portfolio previously had no Piotroski/Altman/Beneish/Target Price columns at all, even
    though Watchlist already showed them from the same stock_signals row — this is the parity
    gap the optional-columns catalog closes."""
    from db.database import create_account, add_transaction, get_connection as _get_conn

    conn = _get_conn()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (
                ticker, current_price, currency, quote_type, composite_score,
                piotroski_f_score, altman_z_score, beneish_m_score, target_price
            ) VALUES ('ZZPGPARITY', 50.0, 'USD', 'EQUITY', 60, 7, 3.2, -2.1, 65.0)
        """)
        conn.commit()
    finally:
        conn.close()

    aid = create_account("Parity Test Account", "GBP")
    add_transaction(aid, "Buy", "2026-01-05", ticker="ZZPGPARITY", company_name="Parity Co",
                     currency="USD", quantity=2, unit_price=50, exchange_rate=1.0)

    resp = client.get(f"/portfolio?account_id=acct:{aid}")
    assert resp.status_code == 200
    body = resp.text
    assert 'data-col-key="piotroski_f_score"' in body
    assert 'data-col-key="altman_z_score"' in body
    assert 'data-col-key="beneish_m_score"' in body
    assert 'data-col-key="target_price"' in body
    row_html = body[body.index('data-ticker="ZZPGPARITY"'):].split('</tr>')[0]
    assert '>7</td>' in row_html
    assert '$65.00' in row_html


@pytest.mark.pages
def test_watchlist_filters_only_show_present_values(client):
    """Filter dropdowns must only offer options with at least one matching row — an option with
    zero matches would filter the table down to nothing for no useful reason."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    conn = _db.get_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (
                ticker, current_price, currency, quote_type, composite_score, overall_signal, sector
            ) VALUES (
                'ZZFILTERONLY', 50.0, 'USD', 'EQUITY', 65, 'HIGH TECHNICAL SCORE', 'Utilities'
            )
        """)
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZFILTERONLY", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist")
        assert resp.status_code == 200
        body = resp.text
        assert '<option value="HIGH TECHNICAL SCORE">High technical score</option>' in body
        assert '<option value="60">60' in body
        assert '<option value="Utilities">Utilities</option>' in body
        # This ticker has no fundamentals set, so it can't qualify for any report-screen tag —
        # if it's the only watchlist row, that option must not render.
        assert 'value="Quality Compounder"' not in body
        assert 'value="LOW TECHNICAL SCORE"' not in body
        assert 'value="STRONG FUNDAMENTALS"' not in body
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZFILTERONLY"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZFILTERONLY'")
            conn.commit()
        finally:
            conn.close()


@pytest.mark.pages
def test_watchlist_target_column_no_longer_has_a_filter(client):
    """The 'Has Target Set' filter dropdown was removed in favor of the Views feature — Low/High
    Target render as plain always-available columns regardless of whether any ticker has a
    target set, and #targetFilter must never appear."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item, upsert_holding_price_limit

    conn = _db.get_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO stock_signals (ticker, current_price, currency, quote_type)
            VALUES ('ZZTARGET', 50.0, 'USD', 'EQUITY')
        """)
        conn.commit()
    finally:
        conn.close()

    wl = get_watchlist_account()
    add_watchlist_item(wl["id"], "ZZTARGET", currency="USD", quote_type="EQUITY")

    try:
        resp = client.get("/watchlist")
        assert resp.status_code == 200
        assert 'id="targetFilter"' not in resp.text

        upsert_holding_price_limit(wl["id"], "ZZTARGET", low_limit=40.0, high_limit=60.0)

        resp = client.get("/watchlist")
        assert resp.status_code == 200
        body = resp.text
        assert 'id="targetFilter"' not in body
        assert 'data-has-target' not in body
        assert "40.00" in body and "60.00" in body
    finally:
        conn = _db.get_connection()
        try:
            conn.execute("DELETE FROM watchlist_items WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZTARGET"))
            conn.execute("DELETE FROM stock_signals WHERE ticker = 'ZZTARGET'")
            conn.execute("DELETE FROM holding_price_limits WHERE account_id = ? AND ticker = ?", (wl["id"], "ZZTARGET"))
            conn.commit()
        finally:
            conn.close()


# ── Safety net: no page returns 500 ──────────────────────────────────────────

@pytest.mark.pages
def test_no_page_route_returns_500(client):
    """
    All page routes must return < 500 status code.
    A 500 means the template rendering or DB query code crashed — a regression.
    """
    pages = [
        ("/portfolio",          "Portfolio"),
        ("/accounts",           "Accounts"),
        ("/watchlist",          "Watchlist"),
        ("/settings",           "Settings"),
        ("/notifications",      "Notifications"),
        ("/glossary",           "Glossary"),
        ("/glossary/learn",     "Glossary Learning"),
        ("/market-screener",    "Market Screener"),
        ("/quality-compounders", "Quality Compounders"),
        ("/garp-tenbaggers",    "GARP Tenbaggers"),
        ("/quality-on-sale",    "Quality on Sale"),
        ("/sector-trends",      "Sector Trends"),
        ("/relative-strength-leaders", "Relative Strength Leaders"),
        ("/mean-reversion",     "Mean Reversion"),
        ("/dividend-harvest",   "Dividend Harvest"),
        ("/market-sentiment",   "Market Sentiment"),
        ("/earnings-volatility","Earnings Volatility"),
        ("/earnings-volatility/accuracy","Earnings Volatility Accuracy"),
        ("/options-sandbox",    "Options Sandbox"),
        ("/news",               "News Feed"),
        ("/tools",              "Tools"),
        ("/stress-test",        "Historical Stress Tester"),
        ("/trap-monitor",       "Trap Monitor"),
        ("/ai-contagion",       "AI Sector Contagion Monitor"),
        ("/bubble-radar",       "Bubble Radar"),
        ("/change-password",    "Change Password"),
        ("/reset-password",     "Reset Password"),
        ("/dip-radar",          "Dip Radar Summary"),
        ("/forensic-screener",  "Forensic Screener"),
        ("/fx-drag",            "FX Drag Analyzer"),
        ("/seasonal-calendar",  "Seasonal Calendar"),
        ("/monte-carlo",        "Monte Carlo Wealth Simulator"),
        ("/performance-analytics", "Portfolio Tearsheet"),
        ("/portfolio-optimizer", "Portfolio Optimizer"),
        ("/strategy-backtester", "Strategy Backtester"),
        ("/index/%5EGSPC",      "Index Detail (S&P 500)"),
        ("/index/%5EAXJO",      "Index Detail (ASX 200, no baseline parquet)"),
        ("/index/000001.SS",    "Index Detail (Shanghai Composite)"),
        ("/markets",            "Markets"),
        ("/login",              "Login"),
        ("/market-regime",      "Market Regime (HMM)"),
        ("/score-history",      "Score History"),
        ("/treasury-auctions",  "Sovereign Debt Auction Monitor"),
        ("/data-sources/usage", "Data Sources API Usage"),
        ("/data-sources/check-log", "Data Source Check Log"),
        ("/pairs-spread",       "Pairs Spread Monitor"),
        ("/sector-relative-momentum", "Sector-Relative Momentum"),
        ("/predicted-movers",   "10-Day Price Range"),
        ("/predicted-movers/accuracy", "10-Day Price Range Accuracy"),
        ("/reports",            "Reports"),
        ("/pattern-detection",  "Pattern Detection"),
        ("/pattern-detection/NOTAREALTICKER", "Pattern Detection Detail"),
    ]
    failures = []
    for url, label in pages:
        r = client.get(url, follow_redirects=True)
        if r.status_code >= 500:
            failures.append(f"  {label} ({url}) → HTTP {r.status_code}")
        assert "highly actionable" not in r.text.lower(), url

    assert not failures, (
        "The following pages crashed with a server error (500+):\n"
        + "\n".join(failures)
        + "\n\nThis means the page template or its database query threw an exception."
    )


# ── Market Trap & Recovery Monitor ────────────────────────────────────────────

@pytest.mark.pages
def test_trap_monitor_page_loads(client):
    """GET /trap-monitor must load with an empty results table without crashing."""
    _assert_page_ok(client, "/trap-monitor", label="Trap Monitor")


# ── Pairs Spread Monitor ──────────────────────────────────────────────────────

@pytest.mark.pages
def test_pairs_spread_monitor_page_loads(client):
    """GET /pairs-spread must load with an empty results table without crashing."""
    _assert_page_ok(client, "/pairs-spread", label="Pairs Spread Monitor")


def test_pairs_spread_monitor_page_links_back_to_reports(client):
    """GET /pairs-spread must link back to the Reports hub, not the old Tools hub."""
    resp = client.get("/pairs-spread")
    assert resp.status_code == 200
    assert b'href="/reports"' in resp.content


# ── Pattern Detection ─────────────────────────────────────────────────────────

@pytest.mark.pages
def test_pattern_detection_page_loads(client):
    """GET /pattern-detection must load with an empty results table without crashing."""
    _assert_page_ok(client, "/pattern-detection", label="Pattern Detection")


@pytest.mark.pages
def test_pattern_detection_detail_page_loads_for_unknown_ticker(client):
    """GET /pattern-detection/{ticker} must not crash even for a ticker with no data on
    file — the page is a thin shell that fetches everything client-side."""
    resp = client.get("/pattern-detection/NOTAREALTICKER")
    assert resp.status_code == 200
    assert b"NOTAREALTICKER" in resp.content


@pytest.mark.pages
def test_head_shoulders_redirects_to_pattern_detection(client):
    """The old /head-shoulders route must redirect to the unified /pattern-detection page."""
    resp = client.get("/head-shoulders", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/pattern-detection"


# ── Reports Menu ───────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_reports_page_loads(client):
    """GET /reports must load the reports launcher page without a server error."""
    _assert_page_ok(client, "/reports", label="Reports")


def test_reports_page_links_to_pairs_spread(client):
    """GET /reports must link to the Pairs Spread Monitor report."""
    resp = client.get("/reports")
    assert resp.status_code == 200
    assert b'href="/pairs-spread"' in resp.content


def test_reports_page_links_to_sector_relative_momentum(client):
    """GET /reports must link to the Sector-Relative Momentum report."""
    resp = client.get("/reports")
    assert resp.status_code == 200
    assert b'href="/sector-relative-momentum"' in resp.content


@pytest.mark.pages
def test_sector_relative_momentum_page_loads(client):
    """GET /sector-relative-momentum must load with an empty results table without crashing."""
    _assert_page_ok(client, "/sector-relative-momentum", label="Sector-Relative Momentum")
    resp = client.get("/sector-relative-momentum")
    assert b'href="/reports"' in resp.content


@pytest.mark.pages
def test_price_range_page_has_the_ranges_and_no_shortlist(client):
    """GET /predicted-movers must offer the price ranges with a Portfolio/Watchlist split, and no shortlist or ranking."""
    resp = client.get("/predicted-movers")
    assert resp.status_code == 200
    for fragment in (b'id="pm-table"', b'id="pm-scope-portfolio"', b'id="pm-scope-watchlist"'):
        assert fragment in resp.content, f"Missing {fragment!r}"
    for gone in (b"Shortlist", b'id="pm-scope-universe"', b'id="pm-scope-pw"'):
        assert gone not in resp.content, f"Unexpected {gone!r}"


@pytest.mark.pages
def test_predicted_movers_accuracy_page_has_scope_toggle(client):
    """GET /predicted-movers/accuracy must offer the Portfolio/Watchlist split."""
    resp = client.get("/predicted-movers/accuracy")
    assert resp.status_code == 200
    assert b'id="pma-scope-portfolio"' in resp.content
    assert b'id="pma-scope-watchlist"' in resp.content


# ── Data Sources API Usage ────────────────────────────────────────────────────

@pytest.mark.pages
def test_data_sources_usage_page_unknown_source_is_404(client):
    assert client.get("/data-sources/usage?source=nosuch").status_code == 404


@pytest.mark.pages
@pytest.mark.parametrize("source", ["finviz", "lsedata"])
def test_data_sources_usage_page_renders_source(client, source):
    resp = client.get(f"/data-sources/usage?source={source}&date=2026-07-01")
    assert resp.status_code == 200
    assert "Data Sources API Usage" in resp.text
    assert f'window.DATA_SOURCES_USAGE_SOURCE = "{source}"' in resp.text


# ── Sovereign Debt Auction Monitor ────────────────────────────────────────────

@pytest.mark.pages
def test_treasury_auctions_page_has_back_to_tools_and_run_now(client):
    """GET /treasury-auctions must expose a Back to Tools link and a Run Now trigger button."""
    resp = client.get("/treasury-auctions")
    assert resp.status_code == 200
    assert b'href="/tools"' in resp.content
    assert b'id="btn-run-auction-check"' in resp.content
    assert b'/api/trigger-treasury-auction-check' in resp.content


@pytest.mark.pages
def test_treasury_auctions_page_shows_plain_english_alert_in_summary(client):
    """The Data Summary callout must additively surface the same plain-English text as the notification."""
    from db import database as db
    conn = db.get_connection()
    try:
        conn.executemany(
            """INSERT INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired)
               VALUES (?, '10Y', ?, 4.40, ?, 1.0, NULL, NULL, NULL, NULL, 0)""",
            [
                ("PAGEWEAK01", "2026-05-01", 2.8),
                ("PAGEWEAK02", "2026-04-01", 2.9),
                ("PAGEWEAK03", "2026-03-01", 2.7),
            ],
        )
        conn.execute(
            """INSERT INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp,
                direct_pct, indirect_pct, dealer_pct, offering_amt, alert_fired)
               VALUES ('PAGEWEAKNOW', '10Y', '2026-06-01', 4.52, 2.3, 2.0, NULL, NULL, NULL, NULL, 1)"""
        )
        conn.commit()

        resp = client.get("/treasury-auctions")
        assert resp.status_code == 200
        assert "Most recent alert" in resp.text
        assert "Why it matters" in resp.text
        assert "Demand (bid-to-cover)" in resp.text
    finally:
        conn.execute("DELETE FROM treasury_auction_results WHERE cusip LIKE 'PAGEWEAK%'")
        conn.commit()
        conn.close()


@pytest.mark.pages
def test_treasury_auctions_page_highlights_bid_to_cover_by_the_series_threshold(client):
    """A 0.3 bid-to-cover drop is red for a note (0.2 rule) but not for a bill (0.4 rule)."""
    import re
    from db import database as db
    conn = db.get_connection()
    try:
        conn.executemany(
            """INSERT INTO treasury_auction_results
               (cusip, maturity_label, auction_date, high_yield, bid_to_cover, tail_bp, alert_fired)
               VALUES (?, ?, ?, NULL, ?, 1.0, ?)""",
            [
                ("PAGETIER01", "4W", "2026-03-02", 2.8, 0), ("PAGETIER02", "4W", "2026-04-02", 2.8, 0),
                ("PAGETIER03", "4W", "2026-05-02", 2.8, 0), ("PAGETIER04", "4W", "2026-06-02", 2.5, 1),
                ("PAGETIER11", "10Y", "2026-03-03", 2.8, 0), ("PAGETIER12", "10Y", "2026-04-03", 2.8, 0),
                ("PAGETIER13", "10Y", "2026-05-03", 2.8, 0), ("PAGETIER14", "10Y", "2026-06-03", 2.5, 1),
            ],
        )
        conn.commit()

        resp = client.get("/treasury-auctions")
        assert resp.status_code == 200
        rows = {
            m.group(1): m.group(0)
            for m in re.finditer(r"<tr[^>]*>.*?(2026-06-0[23]).*?</tr>", resp.text, re.DOTALL)
        }
        bid_to_cover_cell = lambda row: row.split("<td")[3]
        assert "negative-val" not in bid_to_cover_cell(rows["2026-06-02"])
        assert "negative-val" in bid_to_cover_cell(rows["2026-06-03"])
    finally:
        conn.execute("DELETE FROM treasury_auction_results WHERE cusip LIKE 'PAGETIER%'")
        conn.commit()
        conn.close()


# ── Log Viewer ────────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_log_viewer_page_loads(client):
    """GET /log-viewer must return 200 without crashing."""
    _assert_page_ok(client, "/log-viewer", label="Log Viewer")


# ── Retired Admin Password Reset ──────────────────────────────────────────────

@pytest.mark.pages
def test_admin_reset_password_page_no_longer_exists(client):
    """The unauthenticated admin reset page was retired (S1-5); the route must be a 404."""
    resp = client.get("/admin-reset-password", follow_redirects=False)
    assert resp.status_code == 404


# ── ETF Predictor ─────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_etf_predictor_index_page_loads(client):
    """GET /etf-predictor must render with an empty config list without crashing."""
    _assert_page_ok(client, "/etf-predictor", label="ETF Predictor Index")


@pytest.mark.pages
def test_etf_predictor_detail_unknown_id_redirects(client):
    """GET /etf-predictor/99999 with no such config must redirect (not 500)."""
    resp = client.get("/etf-predictor/99999", follow_redirects=False)
    assert resp.status_code in (302, 303, 307, 308), (
        f"Expected redirect for unknown ETF config id, got {resp.status_code}"
    )
    assert "/etf-predictor" in resp.headers["location"]


@pytest.mark.pages
def test_etf_predictor_detail_renders_bias_and_blend_tiles(client, monkeypatch):
    """GET /etf-predictor/{id} must render the new Bias-Corrected/Blend tiles without a Jinja crash."""
    from db import database as _db
    import pandas as pd
    from ml import etf_predictor_engine

    config_id = _db.create_etf_predictor_config(
        name="Page Test ETF", etf_ticker="PTEST.L",
        constituents=[{"ticker": "A", "weight": 1.0}],
    )
    fake_prediction = {
        "status": "success",
        "config_id": config_id,
        "predicted_price": 101.0,
        "last_etf_close": 100.0,
        "predicted_change_pct": 1.0,
        "data_source": "holdings",
        "signal_source": "intraday_premarket",
        "prediction_type": "us_open_impact",
        "session_relationship": "behind",
        "constituent_exchanges": ["NYSE"],
        "fx_rate": 1.0,
        "fx_pair": None,
        "as_of_utc": "2026-07-06 12:00 UTC",
        "as_of_local": "2026-07-06 12:00",
        "next_open_date": "2026-07-07",
        "n_holdings_used": 1,
        "holdings_engine": {"predicted_price": 101.0, "predicted_change_pct": 1.0, "contributions": [], "fx_adjustment_pct": 0.0},
        "regression_engine": None,
        "bias_corrected_price": 101.5,
        "bias_corrected_change_pct": 1.5,
        "blended_price": 101.2,
        "blended_change_pct": 1.2,
        "constituent_snapshot": "[]",
        "etf_info": {"exchange": "LSE", "currency": "GBP", "name": "PTEST.L"},
        "error": None,
    }
    try:
        monkeypatch.setattr(
            etf_predictor_engine, "fetch_shared_prediction_data",
            lambda cfg: (pd.DataFrame(), {}),
        )
        monkeypatch.setattr(
            etf_predictor_engine, "run_prediction",
            lambda cid, daily_df=None, intraday_data=None: fake_prediction,
        )
        monkeypatch.setattr(
            etf_predictor_engine, "get_etf_correlation_data",
            lambda cfg, days=60, daily_df=None: {
                "normalized_df": pd.DataFrame(), "rolling_corr": pd.Series(dtype=float), "error": "No data",
            },
        )
        monkeypatch.setattr(
            etf_predictor_engine, "get_etf_intraday_overlay_data",
            lambda cfg, prediction=None, intraday_data=None, daily_df=None: {
                "etf_series": pd.Series(dtype=float), "constituent_series": {}, "now_utc": None,
                "trading_date": None, "etf_last_close": 100.0, "constituent_prev_closes": {},
                "prediction": prediction or {}, "next_open_date": None,
                "constituent_exchanges": ["NYSE"], "session_relationship": "behind",
            },
        )
        resp = client.get(f"/etf-predictor/{config_id}")
        assert resp.status_code == 200
        assert "Bias-Corrected" in resp.text
        assert "Confidence-Weighted Blend" in resp.text
        assert "101.5" in resp.text
        assert "101.2" in resp.text
    finally:
        _db.soft_delete_etf_predictor_config(config_id)


@pytest.mark.pages
def test_etf_predictor_detail_prediction_chart_survives_correlation_failure(client, monkeypatch):
    """A raising get_etf_correlation_data must not blank the prediction chart or the page."""
    from db import database as _db
    import pandas as pd
    from ml import etf_predictor_engine

    config_id = _db.create_etf_predictor_config(
        name="Corr Fail ETF", etf_ticker="CFAIL.L",
        constituents=[{"ticker": "A", "weight": 1.0}],
    )
    daily = pd.DataFrame(
        {"CFAIL.L": [100.0 + i for i in range(10)]}, index=pd.date_range("2026-07-01", periods=10)
    )
    fake_prediction = {
        "status": "success", "config_id": config_id, "predicted_price": 110.0,
        "last_etf_close": 109.0, "predicted_change_pct": 0.9, "data_source": "holdings",
        "signal_source": "daily_close", "prediction_type": "next_open",
        "session_relationship": "behind", "constituent_exchanges": ["NYSE"], "fx_rate": 1.0,
        "fx_pair": None, "as_of_utc": "2026-07-06 12:00 UTC", "as_of_local": "2026-07-06 12:00",
        "next_open_date": "2026-07-07", "n_holdings_used": 1, "holdings_engine": None,
        "regression_engine": None, "bias_corrected_price": None, "bias_corrected_change_pct": None,
        "blended_price": None, "blended_change_pct": None, "constituent_snapshot": "[]",
        "etf_info": {"exchange": "LSE", "currency": "GBP", "name": "CFAIL.L"}, "error": None,
    }
    captured = {}

    def fake_chart(ticker, currency, etf_hist, prediction):
        captured["etf_hist"] = etf_hist
        return "<div id='fake-prediction-chart'></div>"

    def boom(cfg, days=60, daily_df=None):
        raise RuntimeError("corr exploded")

    try:
        monkeypatch.setattr(etf_predictor_engine, "fetch_shared_prediction_data", lambda cfg: (daily, {}))
        monkeypatch.setattr(
            etf_predictor_engine, "run_prediction",
            lambda cid, daily_df=None, intraday_data=None: fake_prediction,
        )
        monkeypatch.setattr(etf_predictor_engine, "get_etf_correlation_data", boom)
        monkeypatch.setattr(
            etf_predictor_engine, "get_etf_intraday_overlay_data",
            lambda cfg, prediction=None, intraday_data=None, daily_df=None: (_ for _ in ()).throw(RuntimeError("skip")),
        )
        from pages import page_routes_etf
        monkeypatch.setattr(page_routes_etf, "create_etf_prediction_chart", fake_chart)
        resp = client.get(f"/etf-predictor/{config_id}")
        assert resp.status_code == 200
        assert "fake-prediction-chart" in resp.text
        assert list(captured["etf_hist"].values)[-1] == 109.0
    finally:
        _db.soft_delete_etf_predictor_config(config_id)


# ── Account Detail ──────────────────────────────────────────────────────────────

@pytest.mark.pages
def test_account_detail_unknown_id_redirects(client):
    """GET /accounts/99999 with no such account must redirect (not 500)."""
    resp = client.get("/accounts/99999", follow_redirects=False)
    assert resp.status_code in (302, 303, 307, 308), (
        f"Expected redirect for unknown account id, got {resp.status_code}"
    )
    assert "/accounts" in resp.headers["location"]


@pytest.mark.pages
def test_account_detail_page_loads_for_real_account(client):
    """GET /accounts/{id} for a real account (with a transaction) must render without crashing."""
    from db import database as _db
    account_id = _db.create_account("Page Test Account", "GBP", initial_cash=100.0)
    _db.add_transaction(account_id, "Cash", "2026-01-01", unit_price=50)
    try:
        _assert_page_ok(client, f"/accounts/{account_id}", label="Account Detail")
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_account_detail_page_renders_compact_view_for_watchlist_account(client):
    """GET /accounts/{watchlist_id} must render the compact watchlist_account_detail.html, not the ledger view."""
    from db import database as _db
    wl = _db.get_watchlist_account()
    resp = client.get(f"/accounts/{wl['id']}")
    assert resp.status_code == 200
    assert "wl-items-table" in resp.text
    assert "watchlist_account.js" in resp.text


@pytest.mark.pages
def test_account_detail_page_redirects_house_to_dedicated_page(client):
    """The generic ledger page is for Trading only now — House has its own dedicated page."""
    from db import database as _db
    account_id = _db.create_account("Page Test House", "GBP", account_type="House")
    try:
        resp = client.get(f"/accounts/{account_id}", follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 308)
        assert resp.headers["location"] == f"/accounts/{account_id}/house"
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_house_detail_unknown_id_redirects(client):
    """GET /accounts/99999/house with no such account must redirect (not 500)."""
    resp = client.get("/accounts/99999/house", follow_redirects=False)
    assert resp.status_code in (302, 303, 307, 308)
    assert "/accounts" in resp.headers["location"]


@pytest.mark.pages
def test_house_detail_rejects_non_house_account(client):
    """GET /accounts/{id}/house for a non-House account must redirect, not render the wrong page."""
    from db import database as _db
    account_id = _db.create_account("Page Test Trading2", "GBP", account_type="Trading")
    try:
        resp = client.get(f"/accounts/{account_id}/house", follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 308)
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_house_detail_page_loads_with_chart_and_scraper(client):
    """House's dedicated page renders the value chart and the Scraper action, with no
    holdings/closed-positions/activities tables (House has no transaction ledger concept)."""
    from db import database as _db
    account_id = _db.create_account("Page Test House", "GBP", account_type="House")
    _db.add_price_history(account_id, "2026-01-01", 300000.0, source="purchase")
    try:
        _assert_page_ok(client, f"/accounts/{account_id}/house", label="House Account Detail")
        resp = client.get(f"/accounts/{account_id}/house")
        assert "Scraper" in resp.text
        assert "House Value Over Time" in resp.text
        assert 'id="holdingsTable"' not in resp.text
        assert 'id="closedTable"' not in resp.text
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_account_detail_page_redirects_pension_to_dedicated_page(client):
    """The generic ledger page is for Trading/House — Pension has its own dedicated page now."""
    from db import database as _db
    account_id = _db.create_account("Page Test Pension", "GBP", account_type="Pension")
    try:
        resp = client.get(f"/accounts/{account_id}", follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 308)
        assert resp.headers["location"] == f"/accounts/{account_id}/pension"
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_pension_detail_unknown_id_redirects(client):
    """GET /accounts/99999/pension with no such account must redirect (not 500)."""
    resp = client.get("/accounts/99999/pension", follow_redirects=False)
    assert resp.status_code in (302, 303, 307, 308)
    assert "/accounts" in resp.headers["location"]


@pytest.mark.pages
def test_pension_detail_rejects_non_pension_account(client):
    """GET /accounts/{id}/pension for a non-Pension account must redirect, not render the wrong page."""
    from db import database as _db
    account_id = _db.create_account("Page Test Trading", "GBP", account_type="Trading")
    try:
        resp = client.get(f"/accounts/{account_id}/pension", follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 308)
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_pension_detail_page_loads_with_actions(client):
    """Pension's dedicated page renders both charts, the Pay In / Admin Fee actions, and the
    Running Total Units / Notes activities columns."""
    from db import database as _db
    account_id = _db.create_account("Page Test Pension", "GBP", account_type="Pension")
    _db.add_transaction(
        account_id, "Buy", "2026-01-01", ticker=f"PENSION-{account_id}",
        quantity=10, unit_price=1.0, update_cash=False, notes="Opening balance",
    )
    try:
        _assert_page_ok(client, f"/accounts/{account_id}/pension", label="Pension Account Detail")
        resp = client.get(f"/accounts/{account_id}/pension")
        assert "Pay In" in resp.text
        assert "Admin Fee" in resp.text
        assert "Running Total Units" in resp.text
        assert "Pension Value" in resp.text
        assert "1y Fee" in resp.text
    finally:
        _db.soft_delete_account(account_id)


def test_pension_admin_fee_preview_shows_post_fee_account_value():
    script = (Path(__file__).resolve().parents[2] / "static" / "js" / "account_detail_pension.js").read_text()
    assert "isNaN(price) || _pensionFeeUnitsBefore === null" in script
    assert "const remainingUnits = _pensionFeeUnitsBefore - removed;" in script
    assert "Pension value will be: ${(remainingUnits * price).toFixed(2)} ${currency}" in script
    assert "document.createElement('br')" in script


@pytest.mark.pages
def test_pension_activities_table_has_no_edit_button(client):
    """Every Pension activity row is system-generated (Opening Balance / Pay In / Admin Fee) —
    editing one through the generic Buy/Sell modal silently forces update_cash back to True,
    corrupting the cash-free Pension ledger. Edit must not be offered; Delete still is."""
    from db import database as _db
    account_id = _db.create_account("Page Test Pension NoEdit", "GBP", account_type="Pension")
    _db.add_transaction(
        account_id, "Buy", "2026-01-01", ticker=f"PENSION-{account_id}",
        quantity=10, unit_price=1.0, update_cash=False, notes="Opening balance",
    )
    try:
        resp = client.get(f"/accounts/{account_id}/pension")
        assert "editTransaction(" not in resp.text
        assert "deleteTransaction(" in resp.text
    finally:
        _db.soft_delete_account(account_id)


@pytest.mark.pages
def test_danger_zone_with_delete_confirmation_on_all_three_detail_pages(client):
    """Delete moved off the account tile onto each detail page's Danger Zone, gated behind a
    checkbox-confirmation modal rather than a one-click browser confirm()."""
    from db import database as _db
    trading_id = _db.create_account("Danger Zone Trading", "GBP", account_type="Trading")
    pension_id = _db.create_account("Danger Zone Pension", "GBP", account_type="Pension")
    house_id = _db.create_account("Danger Zone House", "GBP", account_type="House")
    try:
        for url in (f"/accounts/{trading_id}", f"/accounts/{pension_id}/pension", f"/accounts/{house_id}/house"):
            resp = client.get(url)
            assert resp.status_code == 200
            assert "Danger Zone" in resp.text
            assert 'id="deleteAccountModal"' in resp.text
            assert 'id="delete-account-confirm-checkbox"' in resp.text
            assert "account_danger_zone.js" in resp.text
    finally:
        _db.soft_delete_account(trading_id)
        _db.soft_delete_account(pension_id)
        _db.soft_delete_account(house_id)


def test_request_timing_reports_stages_without_query_values(client, caplog):
    import logging

    with caplog.at_level(logging.DEBUG, logger="main"):
        response = client.get("/portfolio?embed_token=private-marker")
    assert response.status_code == 200
    timing = response.headers["Server-Timing"]
    assert "app;dur=" in timing
    assert "sql;dur=" in timing
    app_log = "\n".join(r.getMessage() for r in caplog.records if r.name == "main")
    assert "private-marker" not in app_log
    assert "route=/portfolio" in app_log
    assert " counts=" in app_log
    assert "embed_token" not in app_log


def test_request_timing_logs_fast_requests_at_info_only_when_they_have_counts(client, caplog):
    import logging
    from utils import count_request_event

    def counted_anchors(tickers, **kwargs):
        count_request_event("anchor_hit")
        return {}

    with caplog.at_level(logging.INFO, logger="main"), patch("helpers.price_history_helpers.get_period_anchor_closes", counted_anchors):
        assert client.get("/watchlist").status_code == 200
        assert client.get("/api/accounts/other-accounts-list").status_code == 200
    timing = [record for record in caplog.records if "request_timing" in record.getMessage()]
    assert [record.levelno for record in timing] == [logging.INFO]
    assert "route=/watchlist" in timing[0].getMessage()
    assert "counts=anchor_hit:1" in timing[0].getMessage()


def test_portfolio_and_watchlist_timing_cover_row_building_stages(client):
    portfolio = client.get("/portfolio").headers["Server-Timing"]
    for stage in ("holdings", "sql", "fx_context", "enrichment", "row_build", "pulse",
                  "current_price_map", "history_anchors", "row_finalize", "template"):
        assert f"{stage};dur=" in portfolio
    watchlist = client.get("/watchlist").headers["Server-Timing"]
    for stage in ("sql", "enrichment", "history_anchors", "fx_context", "template"):
        assert f"{stage};dur=" in watchlist


def test_account_request_timing_keeps_response_contract(client):
    response = client.get("/api/accounts/other-accounts-list")
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert "metrics;dur=" in response.headers["Server-Timing"]


def test_holdings_list_timing_reports_handler_and_metrics_stages(client):
    response = client.get("/api/accounts/holdings-list")
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    timing = response.headers["Server-Timing"]
    for stage in ("handler", "metrics"):
        assert f"{stage};dur=" in timing


def test_intraday_timing_measures_stubbed_upstream(client):
    import time

    def stalled_fetch(*args, **kwargs):
        time.sleep(0.03)
        return {}

    with patch("api.routes.yahoo_engine.get_intraday", side_effect=stalled_fetch):
        response = client.post("/api/intraday-chart/refresh", json={"ticker": "TSTTIMING"})
    assert response.status_code == 200
    timing = response.headers["Server-Timing"]
    assert "yahoo_fetch;dur=" in timing
    value = float(timing.split("yahoo_fetch;dur=")[1].split(",")[0])
    assert value >= 20


def test_event_loop_lag_probe_reports_blocked_loop():
    """Captures on the main logger, not with caplog: the first import of main runs basicConfig(force=True), which drops caplog's root handler when this test runs alone."""
    import asyncio
    import logging
    import time
    from db.connection import _retry_on_locked
    from main import _watch_event_loop_lag

    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    async def exercise():
        task = asyncio.create_task(_watch_event_loop_lag())
        await asyncio.sleep(0.01)
        _retry_on_locked(time.sleep, 0.5)
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    handler = _Capture(level=logging.WARNING)
    target = logging.getLogger("main")
    target.addHandler(handler)
    try:
        asyncio.run(exercise())
    finally:
        target.removeHandler(handler)
    text = "\n".join(records)
    assert "event_loop_lag lag_ms=" in text
    assert "suspected_blocker=db/connection.py:_retry_on_locked:" in text
    assert "callers=tests/api/test_04_page_routes.py:exercise:" in text
    assert "loop_frame=db/connection.py:_retry_on_locked:" in text
    assert "gc_ms=" in text
    assert "busy_threads=" in text


def _spin_until(stop):
    while not stop:
        pass


def test_event_loop_lag_lists_busy_threads_not_waiting_ones():
    import asyncio
    import logging
    import threading
    import time
    from main import _watch_event_loop_lag

    stop = []
    release = threading.Event()
    spinner = threading.Thread(target=_spin_until, args=(stop,), name="spinner")
    waiter = threading.Thread(target=release.wait, name="idle-waiter")
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    async def exercise():
        task = asyncio.create_task(_watch_event_loop_lag())
        await asyncio.sleep(0.01)
        time.sleep(0.5)
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    handler = _Capture(level=logging.WARNING)
    target = logging.getLogger("main")
    target.addHandler(handler)
    spinner.start()
    waiter.start()
    try:
        asyncio.run(exercise())
    finally:
        stop.append(True)
        release.set()
        spinner.join()
        waiter.join()
        target.removeHandler(handler)
    lines = [m for m in records if m.startswith("event_loop_lag")]
    assert lines
    busy = ";".join(line.split("busy_threads=")[1] for line in lines)
    assert "spinner@tests/api/test_04_page_routes.py:_spin_until:" in busy
    assert "idle-waiter" not in busy


def test_event_loop_lag_sampler_accounts_gc_pause_and_unregisters_callback(monkeypatch):
    """The fake clock answers only this thread: the session client's lag watcher also reads main.perf_counter and would use up the ticks."""
    import gc
    import threading
    import main

    ticks = iter([10.0, 10.04, 20.0, 20.01])
    real_clock = main.perf_counter
    test_thread = threading.get_ident()
    monkeypatch.setattr(main, "perf_counter", lambda: next(ticks) if threading.get_ident() == test_thread else real_clock())
    sampler = main._EventLoopLagSampler(loop_thread_id=0)
    sampler.start()
    try:
        assert sampler._on_gc in gc.callbacks
        sampler._on_gc("start", {})
        sampler._on_gc("stop", {})
        sampler._on_gc("start", {})
        sampler._on_gc("stop", {})
        assert sampler.gc_seconds == pytest.approx(0.05)
        sampler._on_gc("stop", {})
        assert sampler.gc_seconds == pytest.approx(0.05)
    finally:
        sampler.stop()
    assert sampler._on_gc not in gc.callbacks


def test_event_loop_lag_sampler_counts_a_collection_whose_stop_callback_has_not_run(monkeypatch):
    import main

    now = [10.0]
    monkeypatch.setattr(main, "perf_counter", lambda: now[0])
    sampler = main._EventLoopLagSampler(loop_thread_id=0)
    before = sampler.gc_seconds
    sampler._on_gc("start", {})
    now[0] += 0.3
    assert sampler.gc_seconds - before == pytest.approx(0.3)
    sampler._on_gc("stop", {})
    now[0] += 5
    assert sampler.gc_seconds - before == pytest.approx(0.3)


@pytest.mark.parametrize("sampled_as", ["loop thread", "other thread"])
def test_event_loop_lag_sampler_keeps_no_sampled_frames(sampled_as):
    """A kept frame would keep the locals of an already-returned function alive until the next sample."""
    import gc
    import threading
    import time
    import weakref
    import main

    class _Local:
        pass

    inside, release = threading.Event(), threading.Event()
    refs = []

    def _hold_a_local():
        local = _Local()
        refs.append(weakref.ref(local))
        inside.set()
        release.wait(5)

    worker = threading.Thread(target=_hold_a_local, name="sampled-worker")
    worker.start()
    sampler = main._EventLoopLagSampler(loop_thread_id=worker.ident if sampled_as == "loop thread" else -1)
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        assert inside.wait(5)
        sampler.start()
        generation = sampler.arm(main.perf_counter() - 1)
        deadline = time.monotonic() + 5
        while sampler.sample(generation) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sampler.sample(generation) is not None
        release.set()
        worker.join(5)
        # The app's own sampler may hold a snapshot for the moment it takes to build its sample.
        deadline = time.monotonic() + 0.5
        while refs[0]() is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert refs[0]() is None
    finally:
        release.set()
        worker.join(5)
        sampler.stop()
        if gc_was_enabled:
            gc.enable()


def _fake_frame(filename, func="work", line=7, back=None):
    from types import SimpleNamespace
    return SimpleNamespace(f_code=SimpleNamespace(co_filename=filename, co_name=func), f_lineno=line, f_back=back)


def test_frame_label_site_packages_project_and_stdlib_paths():
    import os
    from main import _frame_label

    root = os.path.abspath("/srv/app") + os.sep
    site = os.sep.join(["", "srv", "app", "venv", "lib", "python3.12", "site-packages", "jinja2", "environment.py"])
    assert _frame_label(_fake_frame(site, "render", 12), root) == f"jinja2{os.sep}environment.py:render:12"
    assert _frame_label(_fake_frame("/srv/app/db/connection.py", "run", 3), root) == f"db{os.sep}connection.py:run:3"
    stdlib = os.path.join(os.path.dirname(os.__file__), "selectors.py")
    assert _frame_label(_fake_frame(stdlib, "select", 468), root) == "selectors.py:select:468"


def test_event_loop_lag_busy_threads_capped_at_six():
    import threading
    import main

    sampler = main._EventLoopLagSampler(loop_thread_id=-1)
    frames = {1000 + i: _fake_frame(f"/elsewhere/job{i}.py", "crunch") for i in range(10)}
    frames[2000] = _fake_frame("/usr/lib/python3/threading.py", "wait")
    frames[-1] = _fake_frame("/elsewhere/loop.py", "loop")
    frames[threading.get_ident()] = _fake_frame("/elsewhere/self.py", "self")
    busy = sampler._busy_threads(frames)
    assert len(busy) == 6
    assert all("crunch" in entry for entry in busy)


def test_event_loop_lag_busy_threads_skips_idle_pool_worker_only():
    import main

    sampler = main._EventLoopLagSampler(loop_thread_id=-1)
    frames = {
        1: _fake_frame("/usr/lib/python3/concurrent/futures/thread.py", "_worker"),
        2: _fake_frame("/usr/lib/python3/concurrent/futures/thread.py", "run"),
    }
    busy = sampler._busy_threads(frames)
    assert len(busy) == 1
    assert ":run:" in busy[0]


def _stub_connection(rows=None, row=None):
    conn = MagicMock()
    conn.cursor.return_value.fetchall.return_value = rows or []
    conn.cursor.return_value.fetchone.return_value = row
    return conn


@pytest.mark.parametrize(
    "method,path,patch_target,stub_result",
    [
        ("post", "/api/intraday-chart/refresh", "api.routes.yahoo_engine.get_intraday", {}),
        ("get", "/portfolio", "helpers.price_history_helpers.get_period_anchor_closes", {}),
        ("get", "/api/accounts/portfolio-totals", "api.routes_accounts.cached_portfolio_totals", {}),
        ("get", "/api/markets", "markets.markets_engine.assemble_markets_payload", {"regions": []}),
        ("get", "/api/system/market-status", "ops.system_check_engine.run_system_checks", []),
        ("get", "/api/universe/profiler-status", "api.routes_triggers.get_profiler_queue_breakdown", {"pending_count": 3}),
        ("get", "/index/%5EGSPC", "pages.page_routes_macro.intraday_chart_revision", ""),
        ("get", "/market-sentiment", "pages.page_routes_macro.latest_volatility_levels", {"us": None, "uk": None}),
        ("get", "/api/system/metrics", "api.routes_system.get_all_job_last_runs", {}),
        ("get", "/api/notifications/latest", "api.routes_system.get_connection", _stub_connection()),
        ("post", "/api/system/git-pull", "api.routes_system.subprocess.run", MagicMock(returncode=0, stdout="sha\n", stderr="")),
        ("get", "/api/freshness", "api.routes.get_latest_quant_date", None),
        ("get", "/api/fx-drag?period=lifetime", "api.routes.portfolio_lifetime_fx_breakdown", []),
        ("get", "/api/portfolio-optimizer/candidates", "api.routes._po_list_candidates", {"status": "success"}),
        ("get", "/settings", "pages.page_routes.get_unread_count", 0),
        ("get", "/glossary", "pages.page_routes._render_asset_docs", []),
        ("get", "/notifications", "pages.page_routes.get_connection", _stub_connection()),
        ("get", "/tools", "pages.page_routes.get_unread_count", 0),
        ("get", "/fx-drag", "pages.page_routes.portfolio_lifetime_fx_breakdown", []),
        ("get", "/rss/alerts.xml", "pages.page_routes.load_config", {"NOTIFICATIONS": {"RSS_FEED": {"ENABLED": True}}}),
    ],
    ids=[
        "intraday-yahoo", "portfolio-history", "ha-metrics", "markets-payload", "ha-market-status",
        "profiler-status", "index-detail", "market-sentiment", "system-metrics", "latest-notifications",
        "git-pull", "data-freshness", "fx-drag-api", "optimizer-candidates",
        "settings-page", "glossary-page", "notifications-page", "tools-page", "fx-drag-page", "rss-alerts-feed",
    ],
)
def test_blocked_request_does_not_stall_unrelated_request(
    client, step_up_headers, method, path, patch_target, stub_result,
):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from threading import Event

    from scheduling import scheduler_engine

    entered = Event()
    release = Event()

    def stalled_call(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return stub_result

    def request():
        if method == "post":
            return client.post(path, json={"ticker": "TSTBLOCK"}, headers=step_up_headers)
        return client.get(path)

    with ExitStack() as stack:
        stack.enter_context(patch(patch_target, side_effect=stalled_call))
        if path == "/api/system/git-pull":
            stack.enter_context(patch("scheduling.scheduler_engine.get_active_jobs", return_value={}))
            stack.enter_context(patch("api.routes_system.execute_restart", new=AsyncMock()))
            stack.callback(setattr, scheduler_engine, "_pending_restarts", 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(request)
            try:
                assert entered.wait(10)
                unrelated = pool.submit(client.get, "/static/css/styles.css")
                assert unrelated.result(timeout=3).status_code == 200
                assert not slow.done()
            finally:
                release.set()
            assert slow.result(timeout=20).status_code == 200


@pytest.mark.parametrize(
    "method,path,patch_target,stub_result",
    [
        ("post", "/api/watchlist/add", "api.routes.get_watchlist_account", None),
        ("post", "/api/watchlist/remove", "api.routes.get_watchlist_account", None),
        ("post", "/api/test-earnings-alert", "scheduling.scheduler_engine.record_job_run", None),
        ("get", "/etf-predictor/1", "db.database.get_etf_predictor_config", None),
        ("get", "/ai-contagion", "pages.page_routes.get_unread_count", 0),
    ],
)
def test_route_database_work_runs_off_the_event_loop(client, step_up_headers, method, path, patch_target, stub_result):
    import asyncio

    on_loop = []

    def probe(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return stub_result

    with patch(patch_target, side_effect=probe), \
         patch("api.routes_system.run_earnings_alert", return_value=(True, "sent")), \
         patch("alerts.ai_contagion_engine.get_ai_contagion_data", side_effect=ValueError("no data")):
        if method == "post":
            client.post(path, json={"ticker": "TSTLOOP"}, headers=step_up_headers)
        else:
            client.get(path, follow_redirects=False)
    assert on_loop == [False]


def test_etf_predictor_page_never_shows_exception_text(client):
    config = {"id": 1, "etf_ticker": "TSTETF.L", "constituents": [], "name": "Test"}
    with patch("db.database.get_etf_predictor_config", return_value=config), \
         patch("ml.etf_predictor_engine.fetch_shared_prediction_data", side_effect=RuntimeError("no data")), \
         patch("ml.etf_predictor_engine.run_prediction", side_effect=RuntimeError("secret-path-text")), \
         patch("ml.etf_predictor_engine.get_etf_correlation_data", side_effect=RuntimeError("no data")), \
         patch("ml.etf_predictor_engine.get_etf_recent_closes", side_effect=RuntimeError("no data")), \
         patch("ml.etf_predictor_engine.get_etf_intraday_overlay_data", side_effect=RuntimeError("no data")):
        response = client.get("/etf-predictor/1")
    assert response.status_code == 200
    assert "The prediction could not be calculated" in response.text
    assert "secret-path-text" not in response.text


@pytest.mark.parametrize(
    "module_file",
    [
        "api/routes.py", "api/routes_accounts.py", "api/routes_analysis.py", "api/routes_auth.py",
        "api/routes_backtester.py", "api/routes_pension.py", "api/routes_system.py", "api/routes_triggers.py", "pages/page_routes.py",
        "pages/page_routes_etf.py",
    ],
)
def test_async_route_handlers_always_await(module_file):
    """An `async def` handler with no await of its own runs all its blocking DB/file work on the event loop; it must be a plain `def`, or await run_in_threadpool/asyncio.to_thread."""
    import ast

    def awaits_itself(handler):
        stack = list(handler.body)
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Await):
                return True
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef, ast.Lambda, ast.ClassDef)):
                stack.extend(ast.iter_child_nodes(node))
        return False

    source = (Path(__file__).resolve().parents[2] / module_file).read_text()
    offenders = [
        node.name for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and not awaits_itself(node)
    ]
    assert offenders == []


@pytest.mark.parametrize("page", ["stock_detail", "index_detail"])
def test_intraday_timer_pauses_and_coalesces_load_and_resume(page):
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for timer behavior checks")
    source = (Path(__file__).resolve().parents[2] / "static" / "js" / (page + ".js")).read_text()
    timer = source[source.index("    var _intradayBusy"):source.index("    // ─── Refresh Status Countdown")]
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const timers = new Map();
let nextId = 0;
let calls = 0;
let release;
const context = {
    window: {ENABLE_LIVE_ASSETS: true, STOCK_QUOTE_TYPE: 'EQUITY', STOCK_TICKER: 'TEST'},
    document: {hidden: false},
    TICKER: 'TEST', refreshRate: 60000,
    setInterval: callback => {timers.set(++nextId, callback); return nextId;},
    clearInterval: id => timers.delete(id),
    resetCountdown: () => {},
    fetch: () => {calls++; return new Promise(resolve => {release = resolve;});}
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(0, 'utf8'), context);
(async () => {
    context.startIntradayAutoRefresh();
    assert.equal(calls, 1);
    assert.equal(timers.size, 1);
    context.startIntradayAutoRefresh();
    assert.equal(timers.size, 1);
    context.document.hidden = true;
    context.startIntradayAutoRefresh();
    assert.equal(timers.size, 0);
    await context._refreshIntradayChart();
    assert.equal(calls, 1);
    context.document.hidden = false;
    context.startIntradayAutoRefresh();
    assert.equal(calls, 1);
    assert.equal(timers.size, 1);
    const pending = context._refreshIntradayChart();
    await context._refreshIntradayChart();
    assert.equal(calls, 1);
    release({ok: false});
    await pending;
    context.window.ENABLE_LIVE_ASSETS = false;
    context.startIntradayAutoRefresh();
    assert.equal(timers.size, 0);
    context.window.ENABLE_LIVE_ASSETS = true;
    context.window.STOCK_QUOTE_TYPE = 'MUTUALFUND';
    context.startIntradayAutoRefresh();
    if (context.window.STOCK_TICKER && process.argv[1] === 'stock_detail') {
        assert.equal(timers.size, 0);
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run([node, "-e", script, page], input=timer, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


_RETIRED_PAGE_TEXT = (
    "STRONG BUY", "BULLISH / HOLD", "BEARISH / CAUTION", "STRONG SELL", "TOXIC / AVOID", "System Verdict", "AI Buy", "AI Disconnect", "⚠️ Divergence",
    "RISK PAUSED", "Pillar Confluence", "Buy Recommendation", "Regime-Weighted", "Edge Score",
)


@pytest.fixture
def held_and_watched_tickers():
    """One held and one watched ticker per case that used to carry a tag: a high score the ML model ranks low, and a low score it ranks high."""
    from db import database as _db
    from db.account_store import get_watchlist_account, add_watchlist_item

    cases = {"ZZBANDH1": (80, 30.0, "HIGH TECHNICAL SCORE"), "ZZBANDH2": (10, 70.0, "LOW TECHNICAL SCORE"),
             "ZZBANDW1": (80, 30.0, "HIGH TECHNICAL SCORE"), "ZZBANDW2": (10, 70.0, "LOW TECHNICAL SCORE")}
    account = _db.create_account("Band Test", "GBP")
    watchlist = get_watchlist_account()
    for ticker, (score, confidence, band) in cases.items():
        conn = _db.get_connection()
        try:
            conn.execute(
                "INSERT INTO stock_signals (ticker, current_price, currency, quote_type, composite_score, overall_signal) VALUES (?, 50, 'GBP', 'EQUITY', ?, ?)",
                (ticker, score, band),
            )
            conn.execute(
                "INSERT INTO quant_signals (ticker, date, ml_confidence_score, ml_scored_at) VALUES (?, date('now'), ?, datetime('now'))",
                (ticker, confidence),
            )
            conn.commit()
        finally:
            conn.close()
        if ticker.startswith("ZZBANDH"):
            _db.add_transaction(account, "Buy", "2026-01-05", ticker=ticker, currency="GBP", quantity=1, unit_price=50)
        else:
            add_watchlist_item(watchlist["id"], ticker, currency="GBP", quote_type="EQUITY")


@pytest.mark.pages
@pytest.mark.restore_tables(
    "accounts", "account_transactions", "watchlist_items", "watchlist_target_changes", "stock_signals", "quant_signals", "asset_profiles", "system_notifications",
    "account_benchmark_tickers", "account_performance_cache", "account_price_history", "earnings_volatility", "etf_predictor_configs", "macro_calendar",
    "data_source_call_log", "data_source_call_stats",
)
@pytest.mark.parametrize("url, ticker, shows_notice", [
    ("/portfolio", "ZZBANDH1", False), ("/watchlist", "ZZBANDW1", True), ("/stock/ZZBANDH1", "ZZBANDH1", True), ("/stock/ZZBANDW2", "ZZBANDW2", True),
])
@pytest.mark.parametrize("tier", ["RED", "YELLOW"])
def test_score_bands_without_retired_labels_and_the_red_heat_index_notice(client, held_and_watched_tickers, url, ticker, shows_notice, tier):
    with patch("pages.page_routes_portfolio.get_all_scope_heat_tier", return_value=tier, create=True), \
         patch("pages.page_routes_stock.get_all_scope_heat_tier", return_value=tier), \
         patch("helpers.cache_refresh_helpers.request_cache_refresh"):
        response = client.get(url)

    assert response.status_code == 200
    assert ticker in response.text
    assert "TECHNICAL SCORE" in response.text
    for text in _RETIRED_PAGE_TEXT:
        assert text not in response.text, text
    assert ("is Red: your portfolio's risk is high" in response.text) is (shows_notice and tier == "RED")


def test_watchlist_fx_details_are_in_centered_modal(client):
    response = client.get('/watchlist')
    assert response.status_code == 200
    assert 'modal-dialog-centered' in response.text
    assert 'id="watchlistFxModal"' in response.text
    assert 'id="watchlistFxRefresh"' in response.text
    assert 'window.WATCHLIST_FX_STATUS =' in response.text
    assert 'window.WATCHLIST_FX_CURRENCIES =' in response.text
    assert 'Refresh requested in the background; reload to see updated values.' not in response.text


def test_watchlist_fx_progress_continues_after_failure_and_cleans_polling():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is required for FX interaction checks')
    source = (Path(__file__).resolve().parents[2] / 'static/js/watchlist.js').read_text()
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const elements = new Map();
function element(id) {
    const el = {id, textContent: '', children: [], dataset: {}, handlers: {},
        appendChild(child) {this.children.push(child); if(child.id) elements.set(child.id, child);},
        replaceChildren() {this.children = [];}, setAttribute() {},
        addEventListener(event, callback) {this.handlers[event] = callback;}};
    if(id) elements.set(id, el);
    return el;
}
['watchlistFxModal','watchlistFxDetails','watchlistFxProgress','watchlistFxRefresh'].forEach(element);
const prices = element();
element('freshness-badge-slot').lastElementChild = prices;
const quote = (currency, updated) => ({pair: currency + 'GBP=X', updated_at: updated,
    updated_display: 'time-' + updated, available: true, stale: true});
const initial = [quote('USD', 200), quote('EUR', 100)];
const requests = [];
const timers = new Map();
let attempts = 0;
const context = {window: {WATCHLIST_FX_STATUS: initial, WATCHLIST_FX_CURRENCIES: ['USD','EUR']},
    document: {getElementById: id => elements.get(id), createElement: () => element(), createTextNode: text => ({textContent: text})},
    setInterval: callback => {timers.set(1, callback); return 1;}, clearInterval: id => timers.delete(id),
    fetch: async (url, options) => {
        requests.push(url);
        if (!options) return {ok: true, json: async () => ({status: 'success', quotes: initial})};
        const currency = JSON.parse(options.body).currency;
        const progress = elements.get('watchlistFxProgress').textContent;
        assert.ok(progress.includes('Refreshing ' + currency + 'GBP=X'));
        if(attempts === 0) assert.ok(progress.includes('0/2 refreshed'));
        attempts++;
        return {ok: true, json: async () => ({status: currency === 'USD' ? 'error' : 'success',
            message: 'failed; cache retained', quotes: [quote(currency, currency === 'USD' ? 200 : 300)]})};
    }};
vm.createContext(context);
vm.runInContext(fs.readFileSync(0, 'utf8'), context);
(async () => {
    assert.equal(elements.get('watchlistFxBadge').textContent, 'FX: time-100');
    assert.equal(prices.children.length, 2);
    context.window.renderWatchlistFxBadge();
    assert.equal(prices.children.length, 2);
    elements.get('watchlistFxModal').handlers['shown.bs.modal']();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(timers.size, 1);
    await elements.get('watchlistFxRefresh').handlers.click();
    assert.equal(attempts, 2);
    assert.ok(elements.get('watchlistFxProgress').textContent.includes('1/2 refreshed, 2/2 completed'));
    assert.equal(elements.get('watchlistFxRefresh').disabled, false);
    assert.ok(elements.get('watchlistFxDetails').children[0].textContent.includes('failed; cache retained'));
    assert.equal(elements.get('watchlistFxBadge').textContent, 'FX: time-200');
    elements.get('watchlistFxModal').handlers['hidden.bs.modal']();
    assert.equal(timers.size, 0);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run([node, '-e', script], input=source[source.rindex('(() => {'):], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_notifications_live_poll_renders_text_without_html_parsing():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is required for the notification poll check')
    source = (Path(__file__).resolve().parents[2] / 'static/js/notifications.js').read_text()
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const htmlWrites = [];
const prepended = [];
function element() {
    return {className: '', textContent: '', dataset: {}, style: {}, children: [],
        append(...nodes) {this.children.push(...nodes);},
        prepend(node) {prepended.push(node);},
        set innerHTML(value) {htmlWrites.push(value);}, get innerHTML() {return '';}};
}
const list = element();
const payload = '<img src=x onerror=alert(1)>';
let poll = null;
const context = {
    window: {LAST_NOTIFICATION_ID: 5},
    localStorage: {getItem: () => null, setItem: () => {}},
    document: {
        querySelectorAll: () => [], getElementById: () => null, createElement: () => element(),
        querySelector: selector => (selector === '.notification-list' ? list : null),
    },
    setInterval: callback => {poll = callback; return 1;},
    fetch: async () => ({ok: true, json: async () => ({status: 'success', notifications: [
        {id: 9, type: payload, timestamp: payload, text: payload + '\nsecond line'},
    ]})}),
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(0, 'utf8'), context);
(async () => {
    await poll();
    assert.equal(prepended.length, 1);
    const [header, body] = prepended[0].children;
    assert.equal(header.children[0].textContent, payload + ' Alert');
    assert.equal(header.children[1].textContent, payload);
    assert.equal(body.textContent, payload + '\nsecond line');
    assert.equal(prepended[0].dataset.type, payload);
    assert.deepEqual(htmlWrites, []);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run([node, '-e', script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


# ── Score History ref / Login next (SEC 5/27, S5-4, S5-6) ─────────────────────

@pytest.mark.pages
def test_score_history_back_link_accepts_same_origin_path(client):
    resp = client.get("/score-history?filter=portfolio&ref=/portfolio")
    assert resp.status_code == 200
    assert '<a href="/portfolio" class="back-btn">' in resp.text


@pytest.mark.pages
@pytest.mark.parametrize("ref", [
    "javascript:alert(1)",
    "//evil.example",
    "https://evil.example/",
    "/%09/evil.example",
    "/%0A/evil.example",
    "/%5Cevil.example",
])
def test_score_history_drops_unsafe_ref(client, ref):
    resp = client.get(f"/score-history?ref={ref}")
    assert resp.status_code == 200
    assert 'class="back-btn"' not in resp.text
    assert "&amp;ref=" not in resp.text


@pytest.mark.pages
def test_score_history_filter_tabs_urlencode_ref(client):
    resp = client.get("/score-history?ref=/portfolio%3Fa%3D1%26b%3D2")
    assert resp.status_code == 200
    assert "filter=all&amp;ref=/portfolio%3Fa%3D1%26b%3D2" in resp.text


@pytest.mark.pages
def test_workflow_graph_page_loads_vendored_mermaid_that_exists_in_the_repo(client):
    import json
    import re
    resp = client.get("/workflow-monitor/graph")
    assert resp.status_code == 200
    srcs = re.findall(r'<script src="(/static/[^"?]+mermaid[^"?]*)', resp.text)
    assert len(srcs) == 1 and srcs[0].startswith("/static/vendor/mermaid/")
    root = Path(__file__).resolve().parents[2]
    assert (root / srcs[0].lstrip("/")).stat().st_size > 0
    declared = json.loads((root / "package.json").read_text())["dependencies"]["mermaid"]
    assert srcs[0].endswith(f"/mermaid-{declared}.min.js"), (
        f"package.json declares mermaid {declared} but the graph page loads {srcs[0]}: "
        "commit the matching dist/mermaid.min.js and update templates/workflow_monitor_graph.html"
    )
    users = [p.name for p in (root / "templates").rglob("*.html") if "/vendor/mermaid/" in p.read_text()]
    assert users == ["workflow_monitor_graph.html"], "refresh-mermaid.yml updates only the graph page's script tag"


@pytest.mark.pages
def test_mcp_log_viewer_page_loads(client):
    """GET /mcp-log-viewer renders the kind chips, filters and output container."""
    resp = client.get("/mcp-log-viewer")
    assert resp.status_code == 200
    html = resp.text
    for marker in ('class="lv-kind-chk" value="tool_error"', 'value="behind"', 'value="missing"',
                   'id="lv-tool"', 'id="lv-connection"', 'id="lv-search"', 'id="lv-output"',
                   "/static/js/mcp_log_viewer.js"):
        assert marker in html


@pytest.mark.pages
def test_mcp_log_viewer_page_requires_login(raw_client):
    resp = raw_client.get("/mcp-log-viewer")
    assert resp.status_code in (302, 303, 307, 401)


_PRICE_ACTION = {"day_low": 1.0, "day_high": 2.0, "month_low": 1.0, "month_high": 2.0, "s1": 1.0, "s2": 1.0}


def _stock_page_text(client, ticker):
    from unittest.mock import patch
    charts = {"macro_html": "", "price_action": _PRICE_ACTION, "intraday_html": "", "intraday_revision": ""}
    with patch("pages.page_routes_stock.price_chart_panels", return_value=charts):
        return client.get(f"/stock/{ticker}", follow_redirects=True).text


def _seed_sma_ticker(ticker, price, sma_50, sma_200):
    from db import database as _db
    conn = _db.get_connection()
    try:
        conn.execute("DELETE FROM quant_signals WHERE ticker=?", (ticker,))
        conn.execute(
            "INSERT OR REPLACE INTO stock_signals (ticker, company_name, current_price, currency, ma_50_day, ma_200_day, "
            "trend_50d, trend_200d, quote_type, last_updated) VALUES (?, ?, ?, 'USD', ?, ?, 'DOWN', 'DOWN', 'EQUITY', datetime('now'))",
            (ticker, ticker, price, sma_50, sma_200),
        )
        conn.execute(
            "INSERT OR REPLACE INTO quant_signals (ticker, date, close_price, sma_50, sma_200) VALUES (?, '2099-01-01', ?, ?, ?)",
            (ticker, price, sma_50, sma_200),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.restore_tables("quant_signals", "stock_signals")
def test_stock_detail_labels_price_against_sma_not_the_stored_slope():
    from pages import page_data_stock
    _seed_sma_ticker("ZZSMAABOVE", 100.0, 90.0, 120.0)
    row, _ = page_data_stock.load_stock_row("ZZSMAABOVE")
    assert row["above_sma_50"] is True and row["above_sma_200"] is False
    assert row["trend_50d"] == "DOWN"


@pytest.mark.restore_tables("quant_signals", "stock_signals")
def test_stock_detail_above_sma_is_null_when_the_sma_is_missing():
    from pages import page_data_stock
    _seed_sma_ticker("ZZSMANULL", 100.0, None, None)
    row, _ = page_data_stock.load_stock_row("ZZSMANULL")
    assert row["above_sma_50"] is None and row["above_sma_200"] is None
    unknown, _ = page_data_stock.load_stock_row("ZZSMAMISSING99")
    assert unknown["above_sma_50"] is None and "trend_50d" not in unknown


@pytest.mark.pages
@pytest.mark.restore_tables("quant_signals", "stock_signals")
def test_stock_detail_page_renders_above_and_below_labels(client):
    _seed_sma_ticker("ZZSMAPAGE", 100.0, 90.0, 120.0)
    text = _stock_page_text(client, "ZZSMAPAGE")
    assert "SMA 50:" in text and "&#9650; Above" in text and "&#9660; Below" in text


@pytest.mark.pages
@pytest.mark.restore_tables("quant_signals", "stock_signals")
def test_stock_detail_page_renders_neither_label_when_price_vs_sma_is_unknown(client):
    _seed_sma_ticker("ZZSMAPAGE2", 100.0, None, None)
    text = _stock_page_text(client, "ZZSMAPAGE2")
    assert "SMA 50:" in text and "&#9650; Above" not in text and "&#9660; Below" not in text


def _seed_index_quant_rows(ticker, rows):
    from db.database import get_connection
    conn = get_connection()
    try:
        conn.execute("DELETE FROM quant_signals WHERE ticker = ?", (ticker,))
        for day, score in rows:
            conn.execute(
                "INSERT INTO quant_signals (ticker, date, close_price, composite_score) VALUES (?, ?, 100.0, ?)",
                (ticker, day, score),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.pages
@pytest.mark.restore_tables("quant_signals")
def test_index_detail_shows_latest_non_null_quant_score_when_newest_row_is_unscored(client):
    _seed_index_quant_rows("^ZZIDXSCORE", [("2026-12-16", 71.5), ("2026-12-17", None)])
    resp = client.get("/index/%5EZZIDXSCORE")
    assert resp.status_code == 200
    assert "Quant Score:" in resp.text
    assert "<strong>71.5</strong>" in resp.text


@pytest.mark.pages
@pytest.mark.restore_tables("quant_signals")
def test_index_detail_hides_quant_score_when_no_row_is_scored(client):
    _seed_index_quant_rows("^ZZIDXNOSCORE", [("2026-12-16", None), ("2026-12-17", None)])
    resp = client.get("/index/%5EZZIDXNOSCORE")
    assert resp.status_code == 200
    assert "Quant Score:" not in resp.text


def test_monte_carlo_page_uses_the_base_currency(client, monkeypatch):
    from config import load_config

    config = {**load_config(), "BASE_CURRENCY": "USD"}
    monkeypatch.setattr("pages.page_routes.load_config", lambda: config)
    html = client.get("/monte-carlo").text
    assert "Portfolio Value (USD)" in html
    assert 'currency: "USD"' in html


def test_monte_carlo_page_shows_the_bond_and_cash_defaults_with_their_sources(client):
    html = client.get("/monte-carlo").text
    assert '"Bond/Fixed Income": 5.0' in html
    assert '"Cash": 3.0' in html
    for figure in ("5.1% a year for UK gilts", "2.9% a year for UK cash"):
        assert f"Rounded from {figure} (J.P. Morgan 2027 Long-Term Capital Market Assumptions" in html
    assert html.count("data of 30 September 2026") == 2


_MONTE_CARLO_RUN_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = {};
const element = id => elements[id] ||= {
    id, value: '1000', checked: false, classes: new Set(['d-none']), replaceChildren: () => {}, appendChild: () => {},
    classList: {add: c => element(id).classes.add(c), remove: c => element(id).classes.delete(c), toggle: (c, on) => element(id).classes[on ? 'add' : 'delete'](c), contains: c => element(id).classes.has(c)},
};
let plotted = null, height = null;
const result = {
    status: 'success', horizon_years: 10, warnings: [], assumptions: [], portfolio_volatility: 0.1, probability_of_success: null,
    percentiles: {p5: [], p25: [], p50: [], p75: [], p95: []}, percentiles_real: {p5: [], p50: [], p95: []},
};
const context = {
    window: {innerWidth: 1200, innerHeight: 1000, addEventListener: () => {}, MC_DEFAULTS: {currency: 'GBP'}},
    document: {getElementById: element, querySelector: () => ({value: '10'}), createElement: () => element('new'), addEventListener: () => {}},
    Plotly: {newPlot: (el, traces, layout) => { plotted = el.id; height = layout.height; }},
    fetch: async () => ({json: async () => result}),
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
context.runSimulation({preventDefault: () => {}});
setImmediate(() => {
    assert.ok(!element('mc-chart-outer').classes.has('d-none'));
    assert.equal(plotted, 'mc-chart');
    assert.equal(height, 480);
    element('mc-chart-outer').classes.add('is-fullscreen');
    context.runSimulation({preventDefault: () => {}});
    setImmediate(() => assert.equal(height, 880));
});
"""


def _node_or_skip():
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    return node


@pytest.mark.pages
def test_currency_symbol_knows_three_currencies_and_prints_the_code_of_any_other():
    import subprocess

    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const context = {};
vm.createContext(context);
vm.runInContext(require('node:fs').readFileSync(process.argv[1], 'utf8'), context);
assert.deepEqual(['GBP', 'USD', 'EUR', 'CHF'].map(code => context.currencySymbol(code)), ['£', '$', '€', 'CHF ']);
"""
    js = Path(__file__).resolve().parents[2] / "static/js/utils.js"
    result = subprocess.run([_node_or_skip(), "-e", script, str(js)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.pages
def test_monte_carlo_chart_has_a_fullscreen_button_outside_the_plot(client):
    html = client.get("/monte-carlo").text
    assert re.search(r'<div id="mc-chart-outer" class="chart-wrapper mc-chart-wrapper d-none">\s*<button type="button" class="fullscreen-btn"[^>]*toggleFullscreen\(\'mc-chart-outer\'\)[^>]*>[^<]*</button>\s*<div id="mc-chart"></div>\s*</div>', html)
    assert 0 <= html.find("/static/js/chart_fullscreen.js") < html.find("/static/js/monte_carlo.js")


@pytest.mark.pages
def test_a_monte_carlo_run_reveals_the_chart_wrapper():
    import subprocess

    js = Path(__file__).resolve().parents[2] / "static/js/monte_carlo.js"
    result = subprocess.run([_node_or_skip(), "-e", _MONTE_CARLO_RUN_HARNESS, str(js)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.pages
@pytest.mark.parametrize("unset", [{}, {"START_TIME": "", "END_TIME": None, "INTERVAL_HOURS": None}])
def test_settings_page_shows_the_default_hourly_windows_for_unset_fields(client, unset):
    import copy
    import config as _config

    saved = copy.deepcopy(_config.load_config())
    for key in ("SENTIMENT_ENGINE", "NEWS_FEED"):
        block = saved["SCHEDULING"][key]
        for field in ("START_TIME", "END_TIME", "INTERVAL_HOURS"):
            block.pop(field, None)
        block.update(unset)
    with patch("pages.page_routes.load_config", return_value=saved):
        html = client.get("/settings").text
    for key in ("SENTIMENT_ENGINE", "NEWS_FEED"):
        default = _config.DEFAULT_CONFIG["SCHEDULING"][key]
        for field, suffix in (("START_TIME", "START"), ("END_TIME", "END"), ("INTERVAL_HOURS", "INTERVAL")):
            assert re.search(rf'id="{key}_{suffix}"[^>]*value="{default[field]}"', html), f"{key}_{suffix}"
