"""The Trap Monitor situation card and signal strips, run in Node against stubbed page elements and responses."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "static/js/trap_monitor.js"

_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const scenario = JSON.parse(process.argv[2]);
const elements = {};
const element = id => elements[id] ??= {
    textContent: '', innerHTML: '', style: {}, classes: new Set(id === 'sit-veto' ? ['d-none'] : []),
    classList: { add(name) { elements[id].classes.add(name); }, remove(name) { elements[id].classes.delete(name); },
                 toggle(name, on) { on ? elements[id].classes.add(name) : elements[id].classes.delete(name); } },
    addEventListener() {},
};
const bodies = {
    '/api/trap-monitor/results': { status: 'success', results: scenario.trap, portfolio_tickers: [], watchlist_tickers: [] },
    '/api/market-regime/current': { status: 'success', current: scenario.hmm, last_change: null },
    '/api/market-stress': { status: 'success', current: scenario.stress, alert_level: scenario.alert_level, crash_veto: scenario.crash_veto, regime_is_current: scenario.regime_is_current },
    '/api/trap-monitor/accuracy': { status: 'error' },
};
// The page's own .catch turns a rendering error into a "not known" input, so record what reaches it.
const errors = [];
const chain = promise => ({
    then: fn => chain(promise.then(fn)),
    catch: fn => chain(promise.catch(e => { errors.push(String(e.stack || e)); return fn(e); })),
});
const context = vm.createContext({
    window: {}, console,
    document: { getElementById: element, querySelectorAll: () => [] },
    fetch: url => chain(Promise.resolve({ json: () => bodies[url] })),
    setInterval: () => 1, clearInterval() {}, setTimeout() {},
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
setImmediate(() => setImmediate(() => {
    const out = { errors };
    for (const [id, el] of Object.entries(elements)) out[id] = { text: el.textContent, html: el.innerHTML, hidden: el.classes.has('d-none') };
    process.stdout.write(JSON.stringify(out));
}));
"""


def _hmm(label="Bull"):
    return {"label": label, "probability": 0.9, "as_of": "2026-03-02"}


def _stress(score, is_current=True):
    return {"score": score, "features": {}, "date": "2026-03-03", "is_current": is_current}


def _render(hmm, stress, *, trap=(), alert_level=0.75, crash_veto=None, regime_is_current=True):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Trap Monitor script checks")
    scenario = {"hmm": hmm, "stress": stress, "trap": list(trap), "alert_level": alert_level, "crash_veto": crash_veto, "regime_is_current": regime_is_current}
    result = subprocess.run([node, "-e", _HARNESS, str(_SCRIPT), json.dumps(scenario)], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    page = json.loads(result.stdout)
    assert page["errors"] == []
    return page


def _card(page):
    return page["sit-severity-label"]["text"], page["sit-title"]["text"], page["sit-narrative"]["text"]


@pytest.mark.parametrize("label, trap", [
    ("Bull", []),
    ("Chop", []),
    ("Chop", [{"ticker": "ZZTRAP", "phase": "BULL_TRAP_RISK"}]),
])
def test_a_raised_stress_score_is_a_caution_and_never_reads_as_calm(label, trap):
    severity, title, narrative = _card(_render(_hmm(label), _stress(0.60), trap=trap))
    assert severity == "CAUTION"
    assert title == f"Raised macro stress in a {label} regime"
    assert "calm" not in narrative


def test_a_flagged_phase_without_its_own_bull_reading_is_not_called_clear():
    for phase in ("ACTIVE_SELLOFF", "CAPITULATION_FORMING", "BEAR_TRAP_RISK"):
        severity, title, narrative = _card(_render(_hmm(), _stress(0.30), trap=[{"ticker": "ZZTRAP", "phase": phase}]))
        assert severity == "WATCH", phase
        assert "no active traps" not in title
        assert "No trap" not in narrative


@pytest.mark.parametrize("phase", ["ACTIVE_SELLOFF", "BEAR_TRAP_RISK"])
def test_a_dominant_phase_in_high_volatility_is_named(phase):
    _, title, narrative = _card(_render(_hmm("High Volatility"), _stress(0.30), trap=[{"ticker": "ZZTRAP", "phase": phase}]))
    label = phase.replace("_", " ")
    assert label in title
    assert label in narrative
    assert "no single dominant" not in narrative


def test_a_quiet_bull_market_stays_calm():
    severity, title, narrative = _card(_render(_hmm(), _stress(0.30)))
    assert severity == "CALM"
    assert title.startswith("Clear conditions")
    assert "Macro conditions are calm" in narrative


@pytest.mark.parametrize("stress, strip", [(None, "NOT KNOWN"), (_stress(0.20, is_current=False), "OUT OF DATE: 2026-03-03")])
def test_a_missing_or_old_stress_score_is_reported_as_not_known(stress, strip):
    page = _render(_hmm(), stress)
    severity, title, narrative = _card(page)
    assert severity == "WATCH"
    assert title == "Bull regime — macro stress not known"
    assert "Macro conditions are calm" not in narrative
    assert page["strip-stress-label"]["text"] == strip


@pytest.mark.parametrize("hmm, regime_is_current, strip_id, strip", [
    (None, False, "strip-hmm-conf", "Not known"),
    (_hmm(), False, "strip-hmm-change", "Out of date: last reading 2026-03-02"),
])
def test_a_missing_or_old_regime_is_reported_as_not_known(hmm, regime_is_current, strip_id, strip):
    page = _render(hmm, _stress(0.30), regime_is_current=regime_is_current)
    severity, title, narrative = _card(page)
    assert severity == "WATCH"
    assert title == "Market regime not known"
    assert "bull market" not in narrative
    assert page[strip_id]["text"] == strip


def test_an_alert_level_from_the_server_moves_the_stress_alert():
    page = _render(_hmm(), _stress(0.65), alert_level=0.60)
    severity, title, _ = _card(page)
    assert severity == "DANGER"
    assert title.startswith("Macro stress alert")
    assert page["strip-stress-label"]["text"] == "STRESS ALERT"
    assert page["strip-stress-alert-level"]["text"] == "0.6"


@pytest.mark.parametrize("reason", [None, "market stress score 0.95 is at or above 0.75"])
def test_the_crash_veto_line_shows_only_while_the_veto_is_on(reason):
    page = _render(_hmm(), _stress(0.30), crash_veto=reason)
    assert page["sit-veto"]["hidden"] is (reason is None)
    assert page["sit-veto-reason"]["text"] == (reason or "")
