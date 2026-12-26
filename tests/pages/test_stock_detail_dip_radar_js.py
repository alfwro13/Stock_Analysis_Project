"""The Dip Radar switch of the Stock Detail page, run in Node against stubbed page elements."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.pages

_SCRIPT = Path(__file__).resolve().parents[2] / "static/js/stock_detail.js"

_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const scenario = JSON.parse(process.argv[2]);
const classList = names => {
    const classes = new Set(names);
    return {
        add: n => classes.add(n), remove: n => classes.delete(n), contains: n => classes.has(n),
        toggle: (n, on = !classes.has(n)) => { if (on) classes.add(n); else classes.delete(n); return on; },
    };
};
const elements = {};
const element = id => elements[id] ??= {
    value: '3', checked: false, disabled: false, textContent: '', innerHTML: '', style: {}, dataset: {},
    classList: classList(id === 'dip-radar-result' && !scenario.monitored ? ['d-none'] : []),
    addEventListener() {}, getAttribute: () => null, querySelector: () => null, querySelectorAll: () => [],
};
const timers = new Map();
let nextTimer = 0;
const alerts = [];
const posts = [];
let polls = 0;
const analysis = { reversal_score: 40, rsi: 28, current_price: 10, bb_lower: 9, vwap_lower: 9, vwap: 11, vol_climax: false, scan_ts: 'now' };
const context = vm.createContext({
    console: { error() {} }, URLSearchParams, alert: text => alerts.push(text),
    document: { getElementById: element, querySelectorAll: () => [], querySelector: () => null, addEventListener() {} },
    setTimeout: () => 1, clearTimeout() {},
    setInterval: (fn, ms) => { timers.set(++nextTimer, { fn, ms }); return nextTimer; },
    clearInterval: id => timers.delete(id),
    fetch: async (url, options) => {
        if (url.startsWith('/api/intraday-monitor/analysis/')) { polls += 1; return { ok: true, json: async () => analysis }; }
        posts.push([url, JSON.parse(options.body)]);
        if (scenario.answer === 'network') throw new Error('offline');
        return { ok: scenario.answer === 'ok', json: async () => ({ status: scenario.answer === 'ok' ? 'ok' : 'error' }) };
    },
});
context.window = context;
context.addEventListener = () => {};
context.formatCurrency = value => String(value);
Object.assign(context, { STOCK_TICKER: 'ZZDIP', STOCK_CURRENCY: 'USD', IS_DIP_MONITORED: scenario.monitored });
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
    const toggle = element('dip-radar-toggle');
    toggle.checked = scenario.monitored;
    element('dip-radar-days').disabled = scenario.monitored;
    for (const on of scenario.clicks) {
        toggle.checked = on;
        await context.toggleDipRadar(on);
        await new Promise(setImmediate);
    }
    process.stdout.write(JSON.stringify({
        posts, alerts, polls, checked: toggle.checked, switch_disabled: toggle.disabled,
        days_disabled: element('dip-radar-days').disabled,
        hidden: element('dip-radar-result').classList.contains('d-none'),
        tiles: element('dip-score-display').innerHTML.includes('Reversal Score'),
        refreshes: [...timers.values()].filter(t => t.ms === 120000).length,
    }));
})();
"""


def _switch(clicks, *, monitored, answer="ok"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Dip Radar script checks")
    scenario = json.dumps({"clicks": clicks, "monitored": monitored, "answer": answer})
    result = subprocess.run([node, "-e", _HARNESS, str(_SCRIPT), scenario], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_switching_on_shows_the_scores_and_starts_one_refresh():
    page = _switch([True], monitored=False)
    assert page["posts"] == [["/api/intraday-monitor/add", {"ticker": "ZZDIP", "days": 3}]]
    assert (page["hidden"], page["tiles"], page["refreshes"], page["polls"]) == (False, True, 1, 1)
    assert (page["checked"], page["days_disabled"], page["switch_disabled"], page["alerts"]) == (True, True, False, [])


def test_switching_off_hides_the_scores_and_stops_the_refresh():
    page = _switch([False], monitored=True)
    assert page["posts"] == [["/api/intraday-monitor/remove", {"ticker": "ZZDIP"}]]
    assert (page["hidden"], page["refreshes"], page["checked"], page["days_disabled"]) == (True, 0, False, False)


def test_off_and_on_again_leaves_one_refresh():
    page = _switch([False, True], monitored=True)
    assert (page["hidden"], page["refreshes"]) == (False, 1)


@pytest.mark.parametrize("answer", ["refused", "network"])
@pytest.mark.parametrize("monitored", [False, True])
def test_a_failed_request_sets_the_switch_back_with_a_message(monitored, answer):
    page = _switch([not monitored], monitored=monitored, answer=answer)
    assert page["alerts"] == [f"Dip Radar could not be switched {'off' if monitored else 'on'}. Please try again."]
    assert (page["checked"], page["days_disabled"], page["switch_disabled"]) == (monitored, monitored, False)
    assert (page["hidden"], page["refreshes"]) == (not monitored, int(monitored))
