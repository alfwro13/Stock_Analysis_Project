"""The Portfolio and Watchlist price refresh of static/js/macro_cards.js, run in Node with a stub row."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_JS = Path(__file__).resolve().parent.parent / "static" / "js"

_SCRIPT = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const [utils, changePeriod, macroCards, input] = process.argv.slice(1);
const {period, asset} = JSON.parse(input);
const row = {
    dataset: {ticker: 'AAA', close5d: '100', close1m: '80'},
    getAttribute(name) { return name === 'data-currency' ? 'USD' : null; },
    setAttribute() {},
};
const cell = {setAttribute() {}};
const els = {
    'price-AAA': {closest: () => row},
    'change-AAA': {closest: () => cell, classList: {contains: () => false}},
};
const context = {
    window: {PORTFOLIO_CHANGE_PERIOD: period}, console, setInterval() {}, clearInterval() {},
    document: {getElementById: id => els[id] || null, addEventListener() {}, querySelectorAll: () => []},
};
context.window.addEventListener = () => {};
vm.createContext(context);
[utils, changePeriod, macroCards].forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), context));
context.updateAssetPrices([asset]);
process.stdout.write(JSON.stringify({dataset: row.dataset, change: els['change-AAA'].innerText}));
"""


def _refresh(period, **asset):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the price refresh check")
    asset = {"ticker": "AAA", "price": 121.0, "change_pct": 1.0, "is_positive": True, "is_stale": False, **asset}
    files = [str(_JS / name) for name in ("utils.js", "change_period.js", "macro_cards.js")]
    result = subprocess.run([node, "-e", _SCRIPT, *files, json.dumps({"period": period, "asset": asset})], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_REQUEST_SCRIPT = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const [macroCards, globals] = process.argv.slice(1);
let body;
const context = {
    window: JSON.parse(globals), console, setInterval() {}, clearInterval() {},
    document: {addEventListener() {}, querySelectorAll: () => []},
    fetch: async (url, options) => { body = options.body; return {ok: false, json: async () => ({})}; },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(macroCards, 'utf8'), context);
context.fetchMarketPulse().then(() => process.stdout.write(body));
"""


@pytest.mark.parametrize("page_globals,asked", [
    ({"PORTFOLIO_CHANGE_PERIOD": "1d"}, True),
    ({"WATCHLIST_CHANGE_PERIOD": "5d"}, True),
    ({}, False),
])
def test_only_a_page_with_change_period_buttons_asks_for_anchors(page_globals, asked):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the price refresh check")
    command = [node, "-e", _REQUEST_SCRIPT, str(_JS / "macro_cards.js"), json.dumps(page_globals)]
    result = subprocess.run(command, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["period_anchors"] is asked


def test_the_anchor_sent_with_a_price_is_used_for_that_price_and_kept_on_the_row():
    shown = _refresh("5d", period_anchors={"5d": 110.0, "1m": 88.0})
    assert shown["change"] == "+10.00%"
    assert float(shown["dataset"]["close5d"]) == 110.0 and float(shown["dataset"]["close1m"]) == 88.0


def test_an_anchor_that_is_not_stored_clears_the_old_one():
    shown = _refresh("5d", period_anchors={"5d": None, "1m": 88.0})
    assert shown["change"] == "N/A"
    assert shown["dataset"]["close5d"] == ""


def test_a_quote_without_anchors_keeps_those_of_the_row():
    shown = _refresh("5d", is_stale=True)
    assert shown["change"] == "+21.00%"
    assert shown["dataset"]["close5d"] == "100"


_TILE_SCRIPT = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const [utils, macroCards, markets] = process.argv.slice(1);
const container = {innerHTML: '', querySelector: () => null};
const context = {
    window: {addEventListener() {}, innerWidth: 1600, matchMedia: () => ({matches: false})}, console, setInterval() {}, clearInterval() {},
    document: {getElementById: () => container, addEventListener() {}, querySelectorAll: () => [], querySelector: () => container, cookie: ''},
};
vm.createContext(context);
[utils, macroCards, markets].forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), context));
const quote = {ticker: 'YLD', name: 'Yield', display_name: 'Yield', price: 4.4, currency: 'GBP', asset_type: 'Rate', invert_color: true, sparkline: [[1, 4.3], [2, 4.4]], is_stale: false, market_state: 'open', stale_data: false};
const tile = extra => context.marketsTileHTML({...quote, ...extra});
process.stdout.write(JSON.stringify({unknown: tile({change_pct: null, is_positive: null}), up: tile({change_pct: 1, is_positive: true})}));
"""


def test_a_tile_without_a_known_change_shows_neither_a_colour_nor_a_zero():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the tile check")
    files = [str(_JS / name) for name in ("utils.js", "macro_cards.js", "markets.js")]
    result = subprocess.run([node, "-e", _TILE_SCRIPT, *files], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    tiles = json.loads(result.stdout)
    assert "Change n/a" in tiles["unknown"] and "0.00%" not in tiles["unknown"] and "positive" not in tiles["unknown"] and "negative" not in tiles["unknown"]
    assert "+1.00%" in tiles["up"] and "macro-card negative" in tiles["up"] and "macro-sparkline positive" in tiles["up"]
