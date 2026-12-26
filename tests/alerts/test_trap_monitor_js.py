"""The Trap Monitor situation card and signal strips, run in Node against stubbed page elements and responses."""
import json
import re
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
    textContent: '', innerHTML: '', style: {}, classes: new Set(),
    classList: { add(name) { elements[id].classes.add(name); }, remove(name) { elements[id].classes.delete(name); },
                 toggle(name, on) { on ? elements[id].classes.add(name) : elements[id].classes.delete(name); } },
    addEventListener() {},
};
const bodies = {
    '/api/trap-monitor/results': { status: 'success', results: scenario.trap, portfolio_tickers: [], watchlist_tickers: [] },
    '/api/market-regime/current': { status: 'success', current: scenario.hmm, last_change: null },
    '/api/vix-percentile': { status: 'success', current: scenario.vix, elevated_level: scenario.elevated_level, alert_level: scenario.alert_level, regime_is_current: scenario.regime_is_current },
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


def _vix(percentile, is_current=True, percentile_1y=0.5):
    return {"date": "2026-03-03", "close": 21.34, "percentile": percentile, "percentile_1y": percentile_1y,
            "history_from": "1990-01-02", "is_current": is_current}


def _render_many(scenarios):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Trap Monitor script checks")
    pages = []
    for scenario in scenarios:
        result = subprocess.run([node, "-e", _HARNESS, str(_SCRIPT), json.dumps(scenario)], text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr
        page = json.loads(result.stdout)
        assert page["errors"] == []
        pages.append(page)
    return pages


def _scenario(hmm, vix, *, trap=(), elevated_level=0.80, alert_level=0.95, regime_is_current=True):
    return {"hmm": hmm, "vix": vix, "trap": list(trap), "elevated_level": elevated_level,
            "alert_level": alert_level, "regime_is_current": regime_is_current}


def _render(hmm, vix, **kwargs):
    return _render_many([_scenario(hmm, vix, **kwargs)])[0]


def _card(page):
    return page["sit-severity-label"]["text"], page["sit-title"]["text"], page["sit-narrative"]["text"]


@pytest.mark.parametrize("percentile, severity, title, strip", [
    (0.50, "CALM", "Clear conditions — bull market, no active traps", "USUAL RANGE"),
    (0.7999, "CALM", "Clear conditions — bull market, no active traps", "USUAL RANGE"),
    (0.80, "CAUTION", "VIX higher than usual in a Bull regime", "HIGHER THAN USUAL"),
    (0.9499, "CAUTION", "VIX higher than usual in a Bull regime", "HIGHER THAN USUAL"),
    (0.95, "DANGER", "Very high VIX in a Bull regime", "VERY HIGH"),
])
def test_the_usual_higher_and_very_high_readings(percentile, severity, title, strip):
    page = _render(_hmm(), _vix(percentile))
    assert _card(page)[:2] == (severity, title)
    assert page["strip-vix-label"]["text"] == strip
    assert page["strip-vix-percentile"]["text"] == f"{int(percentile * 100 + 1e-9)}%"


def test_the_reading_is_stated_with_the_close_the_history_and_the_past_year():
    page = _render(_hmm(), _vix(0.97, percentile_1y=0.88))
    assert "The VIX closed at 21.3, higher than on 97% of trading days since 1990." in _card(page)[2]
    assert page["strip-vix-details"]["text"] == "VIX 21.3 · past year: higher than on 88% of days · history since 1990"
    assert "past year" not in _render(_hmm(), _vix(0.97, percentile_1y=None))["strip-vix-details"]["text"]


@pytest.mark.parametrize("label, trap", [("Bull", []), ("Chop", []), ("Chop", [{"ticker": "ZZTRAP", "phase": "BULL_TRAP_RISK"}])])
def test_a_higher_than_usual_vix_is_a_caution_and_never_reads_as_calm(label, trap):
    severity, title, narrative = _card(_render(_hmm(label), _vix(0.85), trap=trap))
    assert severity == "CAUTION"
    assert title == f"VIX higher than usual in a {label} regime"
    assert "calm" not in narrative


def test_a_flagged_phase_without_its_own_bull_reading_is_not_called_clear():
    for phase in ("ACTIVE_SELLOFF", "CAPITULATION_FORMING", "BEAR_TRAP_RISK"):
        severity, title, narrative = _card(_render(_hmm(), _vix(0.30), trap=[{"ticker": "ZZTRAP", "phase": phase}]))
        assert severity == "WATCH", phase
        assert "no active traps" not in title
        assert "No trap" not in narrative


@pytest.mark.parametrize("phase", ["ACTIVE_SELLOFF", "BEAR_TRAP_RISK"])
def test_a_dominant_phase_in_high_volatility_is_named(phase):
    _, title, narrative = _card(_render(_hmm("High Volatility"), _vix(0.30), trap=[{"ticker": "ZZTRAP", "phase": phase}]))
    label = phase.replace("_", " ")
    assert label in title
    assert label in narrative
    assert "no single dominant" not in narrative


@pytest.mark.parametrize("vix, strip", [(None, "NOT KNOWN"), (_vix(0.99, is_current=False), "OUT OF DATE: 2026-03-03")])
def test_a_missing_or_old_vix_percentile_is_reported_as_not_known(vix, strip):
    page = _render(_hmm(), vix)
    severity, title, narrative = _card(page)
    assert severity == "WATCH"
    assert title == "Bull regime — VIX percentile not known"
    assert "higher than on" not in narrative
    assert page["strip-vix-label"]["text"] == strip


@pytest.mark.parametrize("hmm, regime_is_current, strip_id, strip", [
    (None, False, "strip-hmm-conf", "Not known"),
    (_hmm(), False, "strip-hmm-change", "Out of date: last reading 2026-03-02"),
])
def test_a_missing_or_old_regime_is_reported_as_not_known(hmm, regime_is_current, strip_id, strip):
    page = _render(hmm, _vix(0.30), regime_is_current=regime_is_current)
    severity, title, narrative = _card(page)
    assert severity == "WATCH"
    assert title == "Market regime not known"
    assert "bull market" not in narrative
    assert page[strip_id]["text"] == strip


def test_levels_from_the_server_move_the_readings():
    page = _render(_hmm(), _vix(0.65), elevated_level=0.50, alert_level=0.60)
    severity, title, _ = _card(page)
    assert (severity, title) == ("DANGER", "Very high VIX in a Bull regime")
    assert page["strip-vix-label"]["text"] == "VERY HIGH"
    assert (page["strip-vix-elevated-level"]["text"], page["strip-vix-alert-level"]["text"]) == ("50%", "60%")


_REMOVED_INPUTS = re.compile(r"systemic|credit|HYG|10-year", re.IGNORECASE)


@pytest.mark.parametrize("label", ["Bull", "Chop", "High Volatility", None])
def test_no_reading_mentions_an_input_the_page_does_not_have(label):
    phases = [None, "ACTIVE_SELLOFF", "BULL_TRAP_RISK", "CAPITULATION_FORMING", "BEAR_TRAP_RISK", "ACCUMULATION"]
    scenarios = [
        _scenario(_hmm(label) if label else None, vix, trap=[{"ticker": "ZZTRAP", "phase": phase}] if phase else [])
        for vix in (None, _vix(0.30), _vix(0.85), _vix(0.97))
        for phase in phases
    ]
    for page in _render_many(scenarios):
        for element in page.values():
            if isinstance(element, dict):
                assert not _REMOVED_INPUTS.search(element["text"] + element["html"])


def test_the_page_text_mentions_no_input_it_does_not_have():
    template = _SCRIPT.parents[2] / "templates/trap_monitor.html"
    assert not _REMOVED_INPUTS.search(template.read_text())
