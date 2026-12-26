"""The Stock Detail position sizing panel, run in Node against stubbed page elements."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_JS = Path(__file__).resolve().parents[2] / "static/js"

_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const fxRates = JSON.parse(process.argv[2]);
const values = { 'ps-account-value': '10000', 'ps-risk-pct': '1', 'ps-stop-multiple': '2' };
const elements = {};
const element = id => elements[id] ??= {
    value: values[id] ?? '', textContent: '', className: '', style: {}, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, getAttribute: () => null, querySelector: () => null, querySelectorAll: () => [],
};
const ready = [];
const context = vm.createContext({
    console, URLSearchParams,
    document: { getElementById: id => id === 'price-ZZFX' ? null : element(id), querySelectorAll: () => [], querySelector: () => null,
                addEventListener: (name, fn) => { if (name === 'DOMContentLoaded') ready.push(fn); } },
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1,
    fetch: () => new Promise(() => {}),
});
context.window = context;
context.addEventListener = () => {};
Object.assign(context, { STOCK_TICKER: 'ZZFX', STOCK_CURRENCY: 'USD', BASE_CURRENCY: 'GBP', STOCK_ATR_PCT: 0.02,
                         STOCK_CURRENT_PRICE: 100, FX_RATES: fxRates });
context.formatCurrency = value => String(value);
for (const name of ['position_sizing.js', 'stock_detail.js']) {
    vm.runInContext(fs.readFileSync(process.argv[1] + '/' + name, 'utf8'), context);
}
const errors = [];
for (const fn of ready) { try { fn(); } catch (e) { errors.push(String(e)); } }
process.stdout.write(JSON.stringify({ errors, shares: element('ps-shares').textContent }));
"""


@pytest.mark.pages
@pytest.mark.parametrize("fx_rates, shares", [({"GBP": 1.0}, "—"), ({"GBP": 1.0, "USD": 0.8}, "31 shares")])
def test_a_currency_without_an_exchange_rate_is_not_sized_at_one(fx_rates, shares):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the position sizing script check")
    result = subprocess.run([node, "-e", _HARNESS, str(_JS), json.dumps(fx_rates)], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    page = json.loads(result.stdout)
    assert page == {"errors": [], "shares": shares}
