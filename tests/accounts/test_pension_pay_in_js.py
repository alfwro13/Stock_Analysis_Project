"""Behaviour of the Pay In dialog script, run in Node against stub form fields."""
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "static/js/account_detail_pension.js"

_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const els = {};
const node = () => ({
    value: '', children: [], className: '', _text: '', listeners: {},
    set textContent(v) { this._text = v; this.children = []; },
    get textContent() { return this._text + this.children.map(c => c.textContent).join('\n'); },
    set innerHTML(v) { this.textContent = v; },
    replaceChildren(...c) { this._text = ''; this.children = c; },
    addEventListener(type, fn) { this.listeners[type] = fn; },
});
const document = {
    getElementById: id => (els[id] ??= node()),
    createElement: () => node(),
    createTextNode: text => ({ textContent: text }),
    addEventListener() {},
};
let handler;
const context = {
    document, URLSearchParams, console,
    window: { CURRENT_ACCOUNT: { currency: 'GBP' } },
    bootstrap: { Modal: { getOrCreateInstance: () => ({ show() {}, hide() {} }) } },
    fetch: async url => ({ json: async () => handler(url) }),
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const settle = () => new Promise(r => setTimeout(r, 5));
const el = id => document.getElementById('pension-contrib-' + id);
const price = (p, d) => ({ status: 'success', price: p, price_date: d });
const candidate = (date, unit_price) => ({ date, last_date: date, unit_price, difference: 0 });
const found = (...candidates) => ({ status: 'success', matched: true, candidates, expected_date: null, fee_due_date: null });
const run = async () => { __BODY__ };
run().catch(e => { console.error(e); process.exit(1); });
"""


def _run(body):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Pay In dialog checks")
    result = subprocess.run([node, "-e", _HARNESS.replace("__BODY__", body), str(_SCRIPT)], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_preview_values_the_pension_at_the_latest_price():
    _run(r"""
        handler = url => url.includes('units-as-of') ? { status: 'success', units: 1000 }
            : url.includes('2026-01-05') ? price(2, '2026-01-05') : price(3, '2026-01-09');
        context.openPensionContributionModal(1, { date: '2026-01-05' });
        await settle();
        el('amount').value = '100';
        context._updatePensionContribPreview();
        assert.match(el('preview').textContent, /add 50\.000000 units \(new total: 1050\.000000 units\)/);
        assert.match(el('preview').textContent, /3150\.00 GBP \(at the latest unit price, 3 on 2026-01-09\)/);
    """)


def test_single_match_fills_the_form_and_a_slow_price_reply_cannot_overwrite_it():
    _run(r"""
        el('amount').value = '100';
        el('total-units').value = '1080';
        el('date').value = '2026-01-05';
        let release;
        const slow = new Promise(r => { release = r; });
        handler = url => url.includes('contribution-date') ? found(candidate('2026-01-06', 1.25)) : slow;
        context._onPensionContribDateChange();
        await context.findPensionContribDate();
        release(price(9, '2026-01-05'));
        await settle();
        assert.equal(el('date').value, '2026-01-06');
        assert.equal(el('price').value, 1.25);
    """)


def test_several_matches_wait_for_a_choice():
    _run(r"""
        el('amount').value = '100';
        el('total-units').value = '1080';
        el('date').value = '2026-01-05';
        handler = () => found(candidate('2026-01-06', 1.25), candidate('2026-01-20', 1.25));
        await context.findPensionContribDate();
        assert.equal(el('date').value, '2026-01-05');
        el('search').children[2].listeners.click();
        assert.equal(el('date').value, '2026-01-20');
        assert.equal(el('price').value, 1.25);
    """)
