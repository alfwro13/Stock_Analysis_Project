"""The Stock Detail position sizing panel, run in Node against stubbed page elements and a stubbed fetch."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "static/js/stock_detail.js"

_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const values = { 'ps-account': 'acct:7', 'ps-risk-pct': '0.5', 'ps-stop-multiple': '2' };
const elements = {};
function element(id) {
    if (elements[id]) return elements[id];
    const classes = new Set(['ps-problem', 'ps-notes'].includes(id) ? ['d-none'] : []);
    return elements[id] = {
        value: values[id] ?? '', textContent: '', className: '', style: {}, dataset: {}, open: false, children: [], handlers: {}, classes,
        classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
                     toggle: (c, on) => on ? classes.add(c) : classes.delete(c) },
        addEventListener(name, fn) { this.handlers[name] = fn; },
        replaceChildren(...items) { this.children = items; },
        getAttribute: () => null, querySelector: () => null, querySelectorAll: () => [],
    };
}
const ready = [];
const timers = new Map();
const requests = [];
let timerId = 0;
const context = vm.createContext({
    console, URLSearchParams,
    document: { getElementById: element, querySelectorAll: () => [], querySelector: () => null, createElement: () => ({ textContent: '' }),
                addEventListener: (name, fn) => { if (name === 'DOMContentLoaded') ready.push(fn); } },
    setTimeout: fn => { timers.set(++timerId, fn); return timerId; }, clearTimeout: id => timers.delete(id), setInterval: () => 0,
    fetch: url => new Promise((resolve, reject) => requests.push({ url, resolve, reject })),
});
context.window = context;
context.addEventListener = () => {};
Object.assign(context, { STOCK_TICKER: 'ZZFX', STOCK_CURRENCY: 'USD', BASE_CURRENCY: 'GBP', STOCK_CURRENT_PRICE: 100 });
context.formatCurrency = (value, currency) => value + ' ' + currency;
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
ready.forEach(fn => fn());
timers.clear();

const flush = () => new Promise(resolve => setImmediate(resolve));
const sizingRequests = () => requests.filter(r => r.url.startsWith('/api/position-sizing?'));
const pretradeRequests = () => requests.filter(r => r.url.includes('pretrade-check'));
async function checked(index, data) {
    pretradeRequests()[index].resolve({ json: async () => data });
    await flush();
}
const pretradeUrls = () => requests.map(r => r.url).filter(url => url.includes('pretrade-check'));
async function runTimers() {
    const due = [...timers.values()];
    timers.clear();
    due.forEach(fn => fn());
    await flush();
}
async function openPanel() {
    const panel = element('position-sizing-panel');
    panel.open = true;
    panel.handlers.toggle();
    await flush();
}
async function answer(index, sizing) {
    sizingRequests()[index].resolve({ ok: true, json: async () => ({ status: 'success', sizing }) });
    await flush();
    await runTimers();
}
async function fail(index, how) {
    if (how === 'network') sizingRequests()[index].reject(new Error('offline'));
    else sizingRequests()[index].resolve({ ok: false, status: 500 });
    await flush();
    await runTimers();
}
function panelState() {
    const text = id => element('ps-' + id).textContent;
    return {
        amount: text('amount'), shares: text('shares'), rule: text('rule'), buyNow: text('buy-now'), position: text('position-value'),
        atRisk: text('at-risk'), gap: text('gap-loss'), stop: text('stop-loss'), problem: text('problem'),
        problemShown: !element('ps-problem').classes.has('d-none'), notes: element('ps-notes').children.map(c => c.textContent),
        verdict: text('pretrade-verdict'), verdictDetail: text('pretrade-detail'),
        pretrade: pretradeUrls(), sizing: sizingRequests().map(r => r.url),
    };
}
(async () => {
    const [sizing, steps] = [JSON.parse(process.argv[2]), process.argv[3]];
    await eval('(async () => {' + steps + '})()');
    process.stdout.write(JSON.stringify(panelState()));
})().catch(error => { console.error(error); process.exit(1); });
"""

_SIZED = {
    "problem": None, "rule_label": "cap per purchase", "amount": 500, "shares": 5, "shares_fractional": 5.25, "one_share_value": 95,
    "buy_now_amount": 300, "held_value": 100, "position_value": 600, "position_weight_pct": 6, "stop_price": 90, "stop_loss": 60,
    "gap_loss": 180, "gap_pct": 30, "gap_risk_multiple": 9, "price": 100, "currency": "USD", "atr_pct": 0.05,
    "account_value": 10000, "notes": ["First note."],
}
_PROBLEM = {"problem": "no_atr", "problem_text": "No ATR yet.", "price": 100, "currency": "USD", "account_value": 10000, "notes": []}
_FAILED = "The position size could not be worked out. Try again."


def _run(steps, sizing=_SIZED):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the position sizing script check")
    result = subprocess.run([node, "-e", _HARNESS, str(_SCRIPT), json.dumps(sizing), steps], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.pages
def test_an_answer_fills_the_panel_and_checks_the_amount_in_the_chosen_account():
    page = _run("await openPanel(); await answer(0, sizing);")
    assert page["sizing"] == ["/api/position-sizing?ticker=ZZFX&account=acct%3A7&risk_pct=0.5&stop_multiple=2"]
    assert page["pretrade"] == ["/api/risk-orchestrator/pretrade-check?ticker=ZZFX&value=500&scope=acct%3A7"]
    assert (page["amount"], page["shares"], page["rule"], page["buyNow"]) == ("500 GBP", "5 whole (5.25)", "cap per purchase", "300 GBP")
    assert (page["stop"], page["atRisk"], page["position"]) == ("90 USD", "60 GBP", "600 GBP (6% of the account)")
    assert page["gap"] == "180 GBP at 30% down, 9 times your risk per position"
    assert page["notes"] == ["First note."] and not page["problemShown"]


@pytest.mark.pages
def test_nothing_to_add_shows_zero_and_makes_no_check():
    page = _run("await openPanel(); await answer(0, sizing);", {**_SIZED, "amount": 0, "shares": 0, "shares_fractional": 0, "buy_now_amount": 0})
    assert (page["amount"], page["shares"], page["buyNow"]) == ("0 GBP", "0", "0 GBP")
    assert page["pretrade"] == []


@pytest.mark.pages
@pytest.mark.parametrize("steps, reason", [
    ("await answer(0, sizing);", "No ATR yet."),
    ("await fail(0, 'network');", _FAILED),
    ("await fail(0, 'http');", _FAILED),
])
def test_a_problem_or_a_failed_request_shows_its_reason_and_no_size(steps, reason):
    page = _run("await openPanel(); " + steps, _PROBLEM)
    assert page["problemShown"] and page["problem"] == reason
    assert {page[key] for key in ("amount", "shares", "rule", "buyNow", "position", "atRisk", "gap", "stop")} == {"—"}
    assert page["pretrade"] == []


@pytest.mark.pages
@pytest.mark.parametrize("late", [
    "await answer(0, { ...sizing, amount: 111 });",
    "await fail(0, 'network');",
])
def test_a_late_answer_to_an_earlier_request_is_ignored(late):
    page = _run(
        "await openPanel(); element('ps-account').value = 'acct:8'; element('ps-account').handlers.input(); await runTimers(); "
        "await answer(1, sizing); " + late)
    assert len(page["sizing"]) == 2 and "account=acct%3A8" in page["sizing"][1]
    assert page["amount"] == "500 GBP" and not page["problemShown"]
    assert page["pretrade"] == ["/api/risk-orchestrator/pretrade-check?ticker=ZZFX&value=500&scope=acct%3A8"]


@pytest.mark.pages
def test_a_late_pre_trade_check_of_another_account_is_ignored():
    page = _run(
        "await openPanel(); await answer(0, sizing); element('ps-account').value = 'acct:8'; element('ps-account').handlers.input(); "
        "await runTimers(); await answer(1, sizing); "
        "await checked(1, { status: 'success', check: { verdict: 'approve' } }); await checked(0, { status: 'success', check: { verdict: 'reject' } });")
    assert len(page["pretrade"]) == 2 and page["verdict"] == "Approve"


@pytest.mark.pages
def test_the_first_purchase_of_an_empty_account_says_why_there_is_no_verdict():
    page = _run("await openPanel(); await answer(0, sizing); await checked(0, { status: 'error', code: 'no_holdings', message: 'x' });")
    assert page["verdict"] == "No verdict" and page["verdictDetail"].startswith("This account holds nothing yet")
