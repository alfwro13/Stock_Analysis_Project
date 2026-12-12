"""Options Sandbox script: Greeks and the Finviz hand-over run in Node against stubbed page elements."""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "static/js/options_sandbox.js"

_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = {};
const element = id => elements[id] ??= { id, value: '', innerHTML: '', innerText: '', textContent: '', hidden: new Set(),
    classList: { add() {}, remove() {}, toggle(name, on) { on ? elements[id].hidden.add(name) : elements[id].hidden.delete(name); } },
    replaceChildren(...options) { this.options = options; this.value = options.length ? options[0].value : ''; } };
const requests = [];
const alerts = [];
let answer;
const context = vm.createContext({
    document: { getElementById: element, querySelector: element },
    fetch: async url => { requests.push(url); const body = answer(url); return { ok: body !== null, json: async () => body }; },
    Option: function (text, value) { this.text = text; this.value = value; },
    alert: text => alerts.push(text), Plotly: { purge() {}, newPlot() {} }, setTimeout: fn => setImmediate(fn), encodeURIComponent, Date, console,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const run = code => vm.runInContext(code, context);
const settle = async () => { for (let i = 0; i < 60; i++) await new Promise(setImmediate); };
const contract = (strike, greeks = {}) => ({ strike, lastPrice: 1, bid: 1, ask: 2, ...greeks });
const greeks = { delta: 0.5, gamma: 0.1, theta: -0.05, vega: 0.2 };
const page = (expiry, g = greeks) => ({ state: 'ready', expiry, expirations: ['E1', 'E2'], current_price: 101, chain: { calls: [contract(100, g)], puts: [contract(100, { ...g, delta: g.delta === null ? null : -0.5 })] } });
const yahoo = { source: 'yahoo', ticker: 'AAPL', current_price: 100, expirations: ['E1', 'E2'], chains: { E1: { calls: [contract(100)], puts: [contract(100)] }, E2: { calls: [contract(100)], puts: [contract(100)] } } };
element('tickerInput').value = 'aapl';
(async () => {
"""


def _run(body):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Options Sandbox script checks")
    result = subprocess.run([node, "-e", _HARNESS + body + "})().catch(e => { console.error(e); process.exit(1); });", str(SCRIPT)], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_greeks_join_the_yahoo_chain_and_add_up_for_the_strategy():
    _run(r"""
    let polls = 0;
    answer = url => url.includes('finviz-chain') ? (polls++ ? page('E1') : { state: 'loading' }) : yahoo;
    await run('fetchChain()');
    assert.match(element('optionsStatus').textContent, /Loading Greeks from Finviz/);
    assert.match(element('#callsTable tbody').innerHTML, /&mdash;/);
    await settle();
    assert.equal(element('optionsStatus').textContent, 'Prices: Yahoo Finance. Greeks: Finviz.');
    assert.match(element('#callsTable tbody').innerHTML, /<td>0\.500<\/td><td>0\.100<\/td><td>-0\.050<\/td><td>0\.200<\/td>/);
    assert.equal(requests.filter(u => u.includes('expiry=E2')).length, 0);
    run("strategyLegs = [{ ticker: 'AAPL', expiry: 'E1', type: 'call', strike: 100, position: 'long', quantity: 2 }, { ticker: 'AAPL', expiry: 'E1', type: 'put', strike: 100, position: 'short', quantity: 1 }]; renderNetGreeks();");
    assert.equal(element('net-delta').textContent, '150.0');
    assert.equal(element('net-theta').textContent, '-5.00');
    run("strategyLegs[1].expiry = 'E2'; renderNetGreeks();");
    assert.equal(element('net-delta').textContent, '—');
""")


def test_without_a_yahoo_chain_the_page_fills_from_finviz_expiry_by_expiry():
    _run(r"""
    const polls = {};
    answer = url => {
        if (!url.includes('finviz-chain')) return { source: 'finviz', ticker: 'AAPL', current_price: 0, expirations: [], chains: {} };
        polls[url] = (polls[url] || 0) + 1;
        return polls[url] === 1 ? { state: 'loading' } : page(url.includes('E2') ? 'E2' : 'E1');
    };
    await run('fetchChain()');
    await settle();
    assert.equal(element('currentPriceDisplay').innerText, 'Current Price: $101.00');
    assert.match(element('optionsStatus').textContent, /^Prices and Greeks: Finviz/);
    assert.deepEqual(Object.keys(run('currentChainData.chains')), ['E1', 'E2']);
    assert.equal(alerts.length, 0);
""")


def test_a_ticker_neither_source_answers_says_so():
    _run(r"""
    answer = url => url.includes('finviz-chain') ? { state: 'ready', expiry: null, expirations: [], chain: { calls: [], puts: [] } } : { source: 'finviz', ticker: 'SEB', expirations: [], chains: {} };
    await run('fetchChain()');
    assert.deepEqual(alerts, ['No options data available for SEB.']);
""")


def test_prices_stay_when_finviz_has_no_greeks():
    _run(r"""
    answer = url => url.includes('finviz-chain') ? { state: 'unavailable' } : yahoo;
    await run('fetchChain()');
    await settle();
    assert.equal(element('optionsStatus').textContent, 'Prices: Yahoo Finance. No Greeks available for this expiry.');
    assert.match(element('#callsTable tbody').innerHTML, /<td>2\.00<\/td>/);
""")


def test_an_expiry_yahoo_leaves_out_names_finviz_as_its_price_source():
    _run(r"""
    answer = url => url.includes('finviz-chain') ? page(url.includes('E2') ? 'E2' : 'E1') : { ...yahoo, chains: { E1: yahoo.chains.E1 } };
    await run('fetchChain()');
    await settle();
    assert.equal(element('optionsStatus').textContent, 'Prices: Yahoo Finance. Greeks: Finviz.');
    element('expSelect').value = 'E2';
    run('renderTables()');
    await settle();
    assert.match(element('optionsStatus').textContent, /^Prices and Greeks: Finviz/);
""")
