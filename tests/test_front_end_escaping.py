"""
tests/test_front_end_escaping.py  ── FRONT-END ESCAPING AND LINK-SCHEME CHECKS

Third-party text (screener names, sectors, news fields) and operator-entered names
(accounts, market registry, workflow nodes) must reach the DOM entity-escaped, and
Yahoo/news links must be http(s) only (SEC 11/27 S5-2, SEC 20/27 S5-8 and S5-9).
The JS checks execute the shipped static/js files in Node and skip when it is missing.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


_S5_2_PAGES = [
    "/market-screener", "/quality-compounders", "/garp-tenbaggers", "/quality-on-sale",
    "/sector-trends", "/relative-strength-leaders", "/bubble-radar", "/forensic-screener",
    "/stress-test", "/news",
]


def _s5_2_run_node(script, *args):
    import shutil
    import subprocess

    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is required for the front-end escaping checks')
    result = subprocess.run([node, '-e', script, *args], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def _s5_2_js(name):
    return str(Path(__file__).resolve().parents[1] / 'static/js' / name)


def test_utils_js_is_loaded_by_base_template_only():
    templates = Path(__file__).resolve().parents[1] / 'templates'
    assert (templates / 'base.html').read_text().count('/static/js/utils.js') == 1
    duplicates = [
        str(p.relative_to(templates)) for p in templates.rglob('*.html')
        if p.name != 'base.html' and '/static/js/utils.js' in p.read_text()
    ]
    assert duplicates == []


@pytest.mark.pages
@pytest.mark.parametrize("path", _S5_2_PAGES)
def test_pages_load_utils_js_once_before_their_own_script(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.text.count('/static/js/utils.js') == 1


@pytest.mark.pages
@pytest.mark.parametrize("path", _S5_2_PAGES[:2])
def test_base_template_renders_navbar_ticker_search(client, path):
    html = client.get(path).text
    assert 'id="navTickerSearchInput"' in html
    assert 'id="navTickerSearchResults"' in html


def test_navbar_ticker_search_builds_rows_with_textcontent_only():
    source = Path(_s5_2_js('navbar.js')).read_text()
    search_code = source[source.index('async function _navSearchFetch'):]
    assert 'innerHTML' not in search_code
    assert 'insertAdjacentHTML' not in search_code
    assert 'textContent = m.ticker' in search_code


def test_news_js_uses_the_shared_escape_helper():
    source = (Path(__file__).resolve().parents[1] / 'static/js/news.js').read_text()
    assert 'escHtml' not in source
    assert 'escapeHtml(' in source


_S5_2_DATATABLE_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const spec = JSON.parse(process.argv[1]);
const payload = '<img src=x onerror=alert(1)>';
class Option { constructor(text, value) { this.text = text; this.value = value; } }
const appended = [];
let tableConfig = null;
function chain() {
    return new Proxy(function () {}, {
        get(_, key) {
            if (key === 'DataTable') return cfg => { tableConfig = cfg; return chain(); };
            if (key === 'append') return (...args) => { appended.push(...args); return chain(); };
            if (key === 'ready') return fn => { fn(); return chain(); };
            if (key === 'ajax') return {url: () => chain()};
            return () => chain();
        },
        apply() { return chain(); },
    });
}
const $ = function () { return chain(); };
$.fn = {dataTable: {ext: {search: [], errMode: ''}, render: {number: () => () => ''}}};
const context = {
    $, Option, URL, URLSearchParams, document: {getElementById: () => ({value: ''})},
    window: {location: {search: ''}},
};
vm.createContext(context);
for (const file of process.argv.slice(2)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
assert.ok(tableConfig, 'DataTable was not constructed');
const col = name => {
    const c = tableConfig.columns.find(x => x.data === name);
    assert.ok(c && c.render, 'missing render for ' + name);
    return c;
};
for (const name of spec.text) {
    const shown = col(name).render(payload, 'display', {});
    assert.ok(!shown.includes('<img'), name + ': ' + shown);
    assert.ok(shown.includes('&lt;img'), name + ': ' + shown);
    assert.equal(col(name).render(payload, 'sort', {}), payload, name + ' sort value');
    assert.equal(col(name).render(payload, 'filter', {}), payload, name + ' filter value');
}
for (const name of spec.links) {
    const shown = col(name).render(payload, 'display', {sector: payload});
    assert.ok(!shown.includes('<img'), name + ': ' + shown);
    assert.ok(shown.includes('&lt;img'), name + ': ' + shown);
}
for (const name of spec.currency) {
    const shown = col(name).render(1.5, 'display', {currency: payload});
    assert.ok(!shown.includes('<img'), name + ': ' + shown);
    assert.equal(col(name).render(1.5, 'sort', {currency: payload}), 1.5);
}
for (const name of spec.rowSector) {
    const shown = col(name).render(1.5, 'display', {sector: payload});
    assert.ok(!shown.includes('<img'), name + ': ' + shown);
}
for (const name of spec.naReason || []) {
    const shown = col(name).render(null, 'display', {dcf_na_reason: payload});
    assert.ok(!shown.includes('<img'), name + ': ' + shown);
    assert.ok(shown.includes('&lt;img'), name + ': ' + shown);
}
if (spec.url) {
    const render = col('freetrade_url').render;
    const ok = render('https://example.com/kiid.pdf', 'display', {});
    assert.ok(ok.includes('<a href="https://example.com/kiid.pdf"'), ok);
    const breakout = render('https://x.test/a"onmouseover="alert(1)', 'display', {});
    assert.ok(!breakout.includes('"onmouseover'), breakout);
    assert.equal(breakout.match(/href="/g).length, 1, breakout);
    for (const bad of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,x', '/relative', 'N/A', '', null]) {
        assert.equal(render(bad, 'display', {}), 'N/A', JSON.stringify(bad));
    }
}
if (spec.options === false) {
    assert.equal(tableConfig.initComplete, undefined, 'unexpected initComplete: add its checks');
} else {
    const values = [payload, 'Technology'];
    const each = cb => values.forEach(cb);
    const api = {column: () => ({data: () => ({unique: () => ({sort: () => ({each})})})})};
    tableConfig.initComplete.call({api: () => api});
    assert.ok(appended.some(a => a instanceof Option && a.text === payload && a.value === payload));
    assert.ok(!appended.some(a => typeof a === 'string' && a.includes(payload)));
}
"""


@pytest.mark.parametrize("script_name,spec", [
    ("market_screener.js", {
        "text": ["company_name", "freetrade_subtitle", "sector", "exchange", "dcf_verdict"],
        "links": ["ticker"], "currency": ["close_price", "sma_50", "sma_200"],
        "rowSector": [], "url": True,
        "naReason": ["implied_fcf_cagr", "expectation_gap", "dcf_verdict", "implied_revenue_cagr"],
    }),
    ("quality_compounders.js", {
        "text": ["company_name", "sector"], "links": ["ticker"],
        "currency": ["close_price"], "rowSector": [], "url": False,
    }),
    ("quality_on_sale.js", {
        "text": ["company_name", "sector"], "links": ["ticker"],
        "currency": ["close_price"], "rowSector": [], "url": False,
    }),
    ("garp_tenbaggers.js", {
        "text": ["company_name", "sector"], "links": ["ticker"],
        "currency": ["close_price"], "rowSector": [], "url": False,
    }),
    ("relative_strength_leaders.js", {
        "text": ["company_name", "sector", "country"], "links": ["ticker"],
        "currency": ["close_price"], "rowSector": [], "url": False,
    }),
    ("mean_reversion.js", {
        "text": ["company_name", "sector", "country"], "links": ["ticker"],
        "currency": ["close_price", "sma_200"], "rowSector": [], "url": False, "options": False,
    }),
    ("dividend_harvest.js", {
        "text": ["company_name", "sector", "ex_dividend_date"], "links": ["ticker"],
        "currency": ["close_price"], "rowSector": [], "url": False, "options": False,
    }),
    ("insider_activity.js", {
        "text": ["insider", "role", "type", "trade_date"], "links": ["ticker"],
        "currency": ["price", "value"], "rowSector": [], "url": False, "options": False,
    }),
    ("sector_trends.js", {
        "text": [], "links": ["sector"], "currency": [],
        "rowSector": ["pct_above_50d", "pct_bullish_cross"], "url": False,
    }),
])
def test_screener_datatables_escape_third_party_text_for_display_only(script_name, spec):
    import json

    _s5_2_run_node(
        _S5_2_DATATABLE_SCRIPT, json.dumps(spec), _s5_2_js('utils.js'), _s5_2_js(script_name),
    )


_S5_2_DOM_PRELUDE = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const payload = '<img src=x onerror=alert(1)>';
const els = {};
const listeners = {};
function el(id) {
    if (!els[id]) {
        const handlers = {};
        els[id] = {
            id, innerHTML: '', textContent: '', value: 'all', disabled: false, style: {}, dataset: {}, handlers,
            classList: {add() {}, remove() {}, toggle() {}, contains: () => false},
            addEventListener(type, fn) { handlers[type] = fn; },
            scrollIntoView() {},
        };
    }
    return els[id];
}
const settle = () => new Promise(resolve => setTimeout(resolve, 20));
function load(context, files) {
    vm.createContext(context);
    for (const file of files) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
}
"""

_S5_2_FORENSIC_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const context = {
    window: {FORENSIC_CFG: {}}, alert() {}, setTimeout, console,
    document: {
        getElementById: el,
        addEventListener(type, fn) { listeners[type] = fn; },
    },
    fetch: async () => ({json: async () => ({results: [{
        ticker: payload, company_name: payload, sector: payload, source: 'portfolio',
        forensic_last_updated: payload, piotroski_f_score: 5, altman_z_score: 2.0, beneish_m_score: -2.0,
    }]})}),
};
load(context, process.argv.slice(1));
(async () => {
    listeners.DOMContentLoaded();
    await settle();
    const html = els['forensic-tbody'].innerHTML;
    assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'), html);
    assert.ok(!html.includes('<img'), html);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""

_S5_2_BUBBLE_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const fetched = [];
const context = {
    window: {BUBBLE_RADAR_CFG: {watchThreshold: 30, flagThreshold: 60}}, setTimeout,
    document: {
        getElementById: el, querySelectorAll: () => [],
        addEventListener(type, fn) { listeners[type] = fn; },
    },
    fetch: async url => {
        fetched.push(url);
        const body = url.endsWith('/data')
            ? {results: [{ticker: payload, company_name: payload, flag: 'bubble', bubble_score: 70,
                sma_ext_pct: 1, rsi_avg_20d: 1, ps_ratio: 1, peter_lynch_peg: 1, scan_date: payload}]}
            : {result: {flag: 'watch', bubble_score: 50, scan_date: payload,
                metric_scores: {a: {label: payload, value: 1, score: 2}}}};
        return {json: async () => body};
    },
};
load(context, process.argv.slice(1));
(async () => {
    listeners.DOMContentLoaded();
    await settle();
    const rows = els['br-flagged-body'].innerHTML;
    assert.ok(!rows.includes('<img'), rows);
    assert.ok(!rows.includes('onclick'), rows);
    assert.ok(rows.includes('&lt;img src=x onerror=alert(1)&gt;'), rows);
    els['br-flagged-body'].handlers.click({target: {closest: () => ({dataset: {ticker: payload}})}});
    await settle();
    assert.equal(fetched[fetched.length - 1], '/api/bubble-radar/ticker/' + encodeURIComponent(payload));
    const detail = els['br-detail-body'].innerHTML;
    assert.ok(!detail.includes('<img'), detail);
    assert.ok(detail.includes('&lt;img'), detail);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""

_S5_2_STRESS_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const context = {
    window: {STRESS_BASE_CURRENCY: 'GBP'}, console,
    document: {getElementById: el, querySelectorAll: () => []},
    fetch: async () => ({json: async () => ({status: 'success', result: {
        scenario: {name: 'GFC'}, scenario_id: 'gfc_2008', estimated_loss: -100, estimated_loss_pct: -5,
        portfolio_value: 2000, portfolio_currency: 'GBP', data_warnings: [payload],
        sector_impact: [{sector: payload, estimated_loss: -50, weight: 0.5}],
        holdings: [{symbol: payload, name: payload, sector: payload, weight: 0.5, beta: 1,
            sector_weight: 0.6, sector_drop_pct: -12, estimated_drop_pct: -10, estimated_loss: -50}],
    }})}),
};
load(context, process.argv.slice(1));
(async () => {
    context.window.runStressTest();
    await settle();
    for (const id of ['result-warnings-list', 'sector-bars', 'holdings-tbody']) {
        const html = els[id].innerHTML;
        assert.ok(html.length > 0, id);
        assert.ok(!html.includes('<img'), id + ': ' + html);
        assert.ok(html.includes('&lt;img'), id + ': ' + html);
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


_FORENSIC_COLOUR_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const row = (ticker, extra) => Object.assign({
    ticker, company_name: ticker, sector: '', source: 'portfolio', unsuited_models: [],
    piotroski_f_score: 2, piotroski_checks: 6, altman_z_score: 0.9, beneish_m_score: -1.0,
    flag_piotroski: true, flag_altman: true, flag_beneish: true,
}, extra);
const context = {
    window: {FORENSIC_CFG: {}}, alert() {}, setTimeout, console,
    document: {getElementById: el, addEventListener(type, fn) { listeners[type] = fn; }},
    fetch: async () => ({json: async () => ({results: [
        row('FLAGGED', {}),
        row('UNSUITED', {unsuited_models: ['piotroski', 'altman', 'beneish'], flag_piotroski: false, flag_altman: false, flag_beneish: false}),
        row('UNKNOWN', {unsuited_models: ['piotroski', 'altman', 'beneish'], industry_unknown: true, flag_piotroski: false, flag_altman: false, flag_beneish: false}),
        row('UNKNOWN_EMPTY', {unsuited_models: ['piotroski', 'altman', 'beneish'], industry_unknown: true, piotroski_f_score: null, altman_z_score: null, beneish_m_score: null, flag_piotroski: false, flag_altman: false, flag_beneish: false}),
        row('UNJUDGED', {piotroski_checks: null, flag_piotroski: null, flag_altman: null, flag_beneish: null}),
        row('EMPTY', {piotroski_f_score: null, altman_z_score: null, beneish_m_score: null, flag_piotroski: false, flag_altman: false, flag_beneish: false}),
    ]})}),
};
load(context, process.argv.slice(1));
(async () => {
    listeners.DOMContentLoaded();
    await settle();
    const [flagged, unsuited, unknown, unknownEmpty, unjudged, empty] = els['forensic-tbody'].innerHTML.split('</tr>');
    assert.ok(flagged.includes('bg-danger">2 of 6<') && flagged.includes('text-danger fw-semibold">0.90<'), flagged);
    for (const html of [unsuited, unknown, unjudged]) {
        assert.ok(html.includes('text-secondary">0.90<') && html.includes('text-secondary">-1.000<'), html);
        assert.ok(!html.includes('bg-danger') && !html.includes('text-danger'), html);
    }
    assert.ok(unsuited.includes('Not suited') && unsuited.includes('>2 of 6<'), unsuited);
    assert.ok(unknown.includes('Industry unknown') && !unknown.includes('Not suited') && !unknown.includes('Clean'), unknown);
    assert.ok(unknownEmpty.includes('Industry unknown') && !unknownEmpty.includes('No score'), unknownEmpty);
    assert.ok(unjudged.includes('Not judged yet') && unjudged.includes('>2<'), unjudged);
    assert.equal(empty.split('>N/A<').length - 1, 3, empty);
    assert.ok(empty.includes('No score') && !empty.includes('Clean'), empty);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_forensic_screener_colours_scores_by_their_stored_flags():
    _s5_2_run_node(_FORENSIC_COLOUR_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('forensic_screener.js'))


@pytest.mark.parametrize("script,file", [
    (_S5_2_FORENSIC_SCRIPT, 'forensic_screener.js'),
    (_S5_2_BUBBLE_SCRIPT, 'bubble_radar.js'),
    (_S5_2_STRESS_SCRIPT, 'stress_test.js'),
], ids=['forensic_screener', 'bubble_radar', 'stress_test'])
def test_dom_built_screener_tables_escape_third_party_text(script, file):
    _s5_2_run_node(script, _s5_2_js('utils.js'), _s5_2_js(file))


def test_format_currency_never_echoes_a_malformed_currency_code():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const context = {};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const payload = '<img src=x onerror=alert(1)>';
assert.equal(context.formatCurrency(1234.5, payload), '1,234.50');
assert.equal(context.formatCurrency(1234.5, 'USD'), '$1,234.50');
assert.equal(context.formatCurrency(12345, 'GBp'), '\u00a3123.45');
assert.equal(context.formatCurrency(1234.5, ''), '1,234.50');
assert.equal(context.formatCurrency(1234.5, null), '1,234.50');
assert.equal(context.formatCurrency(null, payload), '\u2014');
"""
    _s5_2_run_node(script, _s5_2_js('utils.js'))


_S5_8_UTILS_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const context = {URL};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.equal(context.safeHttpUrl('https://example.com/a'), 'https://example.com/a');
assert.equal(context.safeHttpUrl(' http://example.com '), 'http://example.com/');
for (const bad of [
    'javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'java\tscript:alert(1)', '\x01javascript:alert(1)',
    'data:text/html,x', 'vbscript:x', '/relative', '//example.com', 'example.com', '', null, undefined,
]) {
    assert.equal(context.safeHttpUrl(bad), '', JSON.stringify(bad));
}
"""


def test_safe_http_url_js_keeps_only_absolute_http_links():
    _s5_2_run_node(_S5_8_UTILS_SCRIPT, _s5_2_js('utils.js'))


@pytest.mark.parametrize("website,expected", [
    ("https://www.example.com", "https://www.example.com"),
    ("http://example.com/about", "http://example.com/about"),
    ("javascript:alert(1)", None),
    ("JAVASCRIPT:alert(1)", None),
    ("data:text/html,<script>alert(1)</script>", None),
    ("//example.com", None),
    ("example.com", None),
    ("https://", None),
    (None, None),
])
def test_fundamentals_extra_website_is_a_web_link_or_none(tmp_path, monkeypatch, website, expected):
    import json

    import config
    from pages import page_helpers

    (tmp_path / "ZZWEB.json").write_text(json.dumps({"website": website}))
    monkeypatch.setattr(config, "FUNDAMENTALS_DIR", tmp_path)
    assert page_helpers._load_fundamentals_extra("ZZWEB")["website"] == expected


_S5_8_NEWS_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const context = {
    window: {}, URL, console,
    document: {
        getElementById: el, querySelectorAll: () => [],
        addEventListener(type, fn) { listeners[type] = fn; },
    },
};
load(context, process.argv.slice(1));
const show = (url, extra = {}) => {
    vm.runInContext('allArticles = ' + JSON.stringify([{
        id: 1, url, headline: 'Headline', ticker: 'AAA', source_list: 'portfolio',
        sentiment_label: 'positive', sentiment_score: 0.5, publisher: 'P', published_at: 1,
        summary: 'S', body_fetched: 0, ...extra,
    }]), context);
    context.selectArticle(1);
    return els.readerContent.innerHTML;
};
assert.ok(show('https://example.com/a').includes('href="https://example.com/a"'));
for (const bad of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,x', '/relative', '']) {
    const html = show(bad);
    assert.ok(!html.includes('<a '), bad + ': ' + html);
    assert.ok(html.includes('Headline'), html);
}
const html = show('https://example.com/', {source_list: payload, sentiment_label: payload});
assert.ok(!html.includes('<img'), html);
assert.ok(html.includes('&lt;img'), html);
"""


def test_news_reader_link_needs_http_scheme_and_escapes_badges():
    _s5_2_run_node(_S5_8_NEWS_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('news.js'))


_S5_9_WORKFLOW_MONITOR_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const hostile = '</script><script>alert(1)</script><!--';
const mermaidConfigs = [];
const mermaid = {initialize(config) { mermaidConfigs.push(config); }, render: async () => ({svg: '<svg></svg>'})};
const context = {
    window: {mermaid},
    console, URL,
    fetch: async () => ({json: async () => ({status: 'success', conflicts: [], edges: [], nodes: [
        {id: 'job_1', label: hostile + payload, status: 'green'},
    ]})}),
    mermaid,
    document: {getElementById: el, addEventListener() {}},
};
load(context, process.argv.slice(1));
(async () => {
    assert.equal(mermaidConfigs[0].layout, 'dagre', 'Mermaid 12 defaults to elk: right-angle edges, uniform boxes');
    assert.equal(mermaidConfigs[0].theme, 'classic-dark', 'the dark theme draws a drop shadow on every box');
    assert.equal(mermaidConfigs[0].flowchart.curve, 'basis', 'Mermaid 13 defaults to rounded: right-angle edges');
    assert.equal(mermaidConfigs[0].maxEdges, 20000, 'the Mermaid default of 500 edges is below the job graph');
    assert.equal(mermaidConfigs[0].maxTextSize, 2000000, 'the Mermaid default of 50000 characters is too small');
    const graph = context._wfBuildMermaid([], [
        {from: 'a', to: 'b', via: 'x'}, {from: 'a', to: 'b', via: 'y'}, {from: 'b', to: 'c', via: 'x'},
    ]);
    assert.deepEqual(graph.split('\n').filter(line => line.includes('-->')), ['  a --> b', '  b --> c']);
    context._wfRenderConflicts([{severity: payload, type: payload + '_x', message: payload + ' failed'}]);
    const conflicts = els['workflow-conflicts'].innerHTML;
    assert.ok(!conflicts.includes('<img'), conflicts);
    assert.ok(conflicts.includes('&lt;img'), conflicts);

    await context.loadWorkflowMonitor();
    assert.ok(els['workflow-conflicts'].innerHTML.includes('No conflicts detected'), els['workflow-conflicts'].innerHTML);
    context.fetch = async () => { throw new Error(payload); };
    context.console = {error() {}};
    await context.loadWorkflowMonitor();
    assert.ok(els['workflow-conflicts'].innerHTML.includes('Failed to load'), 'a failed load must not stay on Loading');
    assert.ok(!els['workflow-conflicts'].innerHTML.includes('<img'), els['workflow-conflicts'].innerHTML);

    const label = context._wfSanitizeLabel(payload + ' Fund #1; A&B');
    assert.ok(!/[<>&]/.test(label), label);
    assert.ok(!label.includes('#1;'), label);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""

_S5_9_WORKFLOW_TAB_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const opened = [];
const fetched = [];
const anchor = "x'\"><img src=x>";
const status = {status: 'success', conflicts: [], edges: [
    {from: 'n1', to: 'n2', via: payload}, {from: 'n1', to: 'n2', via: 'prices'},
], nodes: [{id: 'n2', label: 'Second job', status: 'red', category: 'quant'}, {
    id: 'n1', label: payload, status: 'green', status_reason: payload, category: payload,
    engine: payload, last_run: payload, next_run: payload, avg_duration_sec: 5,
    produces: [payload], consumes: [payload], settings_anchor: anchor,
}]};
let draws = 0;
const svg = {getAttribute: name => ({width: '10000', height: '5000'})[name]};
el('wf-svg-wrap').querySelector = () => svg;
el('wf-canvas').getBoundingClientRect = () => ({width: 1000, height: 1000, left: 0, top: 0});
el('wf-search').value = '';
let respond = async () => ({json: async () => status});
const go = hash => { context.location.hash = hash; listeners.hashchange(); };
const context = {
    addEventListener(type, fn) { listeners[type] = fn; }, open: (...args) => opened.push(args),
    location: {hash: ''},
    mermaid: {initialize() {}, render: async () => { draws += 1; return {svg: '<svg></svg>'}; }},
    fetch: url => { fetched.push(url); return respond(); },
    setTimeout, clearTimeout, console,
    document: {getElementById: el, addEventListener() {}},
};
context.window = context;
load(context, process.argv.slice(1));
(async () => {
    await settle();
    assert.deepEqual(fetched, ['/api/workflow-monitor/status']);
    const list = els['wf-list'];
    assert.ok(list.innerHTML.includes('Second job') && list.innerHTML.includes('Quant (1)'), list.innerHTML);
    assert.ok(!list.innerHTML.includes('<img'), list.innerHTML);
    assert.ok(els['wf-canvas'].hidden && !list.hidden);
    els['wf-search'].value = ' SECOND';
    els['wf-search'].handlers.input();
    assert.ok(list.innerHTML.includes('data-job="n2"') && !list.innerHTML.includes('data-job="n1"'), list.innerHTML);
    els['wf-search'].value = 'nothing like this';
    els['wf-search'].handlers.input();
    assert.ok(list.innerHTML.includes('No job matches'), list.innerHTML);

    list.handlers.click({target: {closest: () => ({dataset: {job: 'n2'}})}});
    assert.equal(context.location.hash, 'job=n2');
    go('#job=n2');
    assert.ok(list.innerHTML.includes('Gets data from (1)') && list.innerHTML.includes('Sends data to (0)'), list.innerHTML);
    assert.ok(list.innerHTML.includes(', prices'), 'two shared artifacts make one link naming both');
    assert.ok(!list.innerHTML.includes('<img'), list.innerHTML);
    go('#job=unknown');
    assert.ok(list.innerHTML.includes('No job matches'), 'an unknown job falls back to the overview');

    assert.equal(draws, 0, 'the full graph must not be drawn before it is asked for');
    go('#graph');
    go('');
    await new Promise(resolve => setTimeout(resolve, 60));
    assert.equal(els['wf-svg-wrap'].style.transform, 'translate(0px,0px) scale(1)', 'a hidden canvas has no size to fit');
    go('#graph');
    assert.equal(draws, 1);
    assert.ok(list.hidden && !els['wf-canvas'].hidden);
    assert.equal(els['wf-svg-wrap'].innerHTML, '<svg></svg>');
    assert.equal(els['wf-svg-wrap'].style.transform, 'translate(0px,250px) scale(0.1)', 'the drawn graph is fitted and centred');
    assert.ok(els['wf-ts'].textContent.startsWith('Updated: '));
    els['wf-svg-wrap'].handlers.click({target: {closest: () => ({id: 'flowchart-n1-5', dataset: {}})}});
    await new Promise(resolve => setTimeout(resolve, 300));
    const html = els['wf-pnl-content'].innerHTML;
    assert.ok(!html.includes('<img'), html);
    assert.ok(html.includes('&lt;img'), html);
    assert.ok(!html.includes('onclick'), html);
    assert.ok(html.includes('data-anchor="x&#39;&quot;&gt;&lt;img src=x&gt;"'), html);
    els['wf-pnl-content'].innerHTML = '';
    els['wf-svg-wrap'].handlers.dblclick({target: {closest: () => ({id: 'wfGraphTab3-flowchart-n1-5', dataset: {}})}});
    assert.equal(opened.length, 1, 'Mermaid 11 prefixed node id was not resolved');
    els['wf-svg-wrap'].handlers.dblclick({target: {closest: () => ({id: '', dataset: {id: 'n1'}})}});
    assert.equal(opened.length, 2, 'Mermaid 13 data-id was not resolved');
    els['wf-svg-wrap'].handlers.dblclick({target: {closest: () => ({id: '', dataset: {id: 'unknown'}})}});
    assert.equal(opened.length, 2, 'a node that is not a job must be ignored');
    opened.length = 0;
    els['wf-pnl-content'].handlers.click({target: {closest: () => ({dataset: {anchor: 'abc'}})}});
    assert.deepEqual(opened, [['/settings#abc', '_blank']]);
    els['wf-pnl-content'].handlers.click({target: {closest: () => ({dataset: {job: 'n1'}})}});
    assert.equal(context.location.hash, 'job=n1');
    respond = async () => { throw new Error(payload); };
    const failing = {...context, console: {error() {}}};
    failing.window = failing;
    load(failing, process.argv.slice(1));
    await settle();
    assert.ok(!list.innerHTML.includes(payload), list.innerHTML);
    assert.ok(list.innerHTML.includes('Failed to load'), list.innerHTML);
    failing.location.hash = '';
    els['wf-search'].handlers.input();
    assert.ok(list.innerHTML.includes('Failed to load'), 'searching must not hide the load error');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_workflow_monitor_escapes_account_names_in_labels_and_conflicts():
    _s5_2_run_node(_S5_9_WORKFLOW_MONITOR_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('workflow_monitor.js'))


def test_workflow_tab_panel_escapes_node_text_and_has_no_inline_handler():
    _s5_2_run_node(_S5_9_WORKFLOW_TAB_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('workflow_monitor.js'), _s5_2_js('workflow_tab.js'))


_S5_9_SCHEDULING_TIMELINE_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const figures = [];
const reactTargets = [];
const created = [];
const mkNode = () => {
    const node = {
        innerHTML: '', textContent: '', className: '', dataset: {}, children: [],
        classList: {add() {}, remove() {}, toggle() {}},
        appendChild(child) { node.children.push(child); }, replaceChildren() { node.children = []; },
        append(...kids) { node.children.push(...kids); }, addEventListener() {}, style: {}, setAttribute() {},
    };
    created.push(node);
    return node;
};
const chartHandlers = {};
Object.assign(el('jstChart'), {on(name, fn) { chartHandlers[name] = fn; }, querySelector: () => null, clientWidth: 1200, data: []});
Object.assign(el('jstAxis'), {on() {}, querySelector: () => null});
el('jstSticky');
const panelContent = Object.assign(el('jstPanelContent'), {children: [], replaceChildren() { panelContent.children = []; }, appendChild(child) { panelContent.children.push(child); }, append() {}});
const forbiddenCalls = [];
const chartLayouts = [];
const jobs = ['a', 'b'].map((id, i) => ({
    id, label: payload + id, category: payload, row: 'scheduled', max_fires_per_day: 1, avg_duration_sec: 600,
    recent_max_sec: 1200, status: 'green', status_reason: payload, running: false, settings_anchor: null,
    upstream: i ? [payload] : [], downstream: i ? [] : [payload], history_from: null, reschedule: null,
    frequency: i ? payload : 'Daily at 22:00', next_run: '2026-11-26 22:00:00', next_run_end: i ? null : '2026-11-26 22:10:00',
    upstream_ids: i ? ['a'] : [], downstream_ids: i ? [] : ['b'], sequence: i, group: 'main',
}));
jobs.push({...jobs[0], id: 'f', row: 'frequent', max_fires_per_day: 30, sequence: null, group: 'frequent'});
const data = {
    status: 'success', timezone: payload, jobs,
    window: {start: '2026-11-23 00:00:00', end: '2026-11-30 00:00:00', now: '2026-11-25 12:00:00'},
    blocks: [{job_id: 'a', start: '2026-11-25 22:00:00', end: '2026-11-25 22:10:00', whisker_end: '2026-11-25 22:20:00', overlap_with: ['b']},
        {job_id: 'b', start: '2026-11-25 22:05:00', end: '2026-11-25 22:15:00', whisker_end: '2026-11-25 22:15:00', overlap_with: ['a']},
        {job_id: 'b', start: '2026-11-24 22:05:00', end: '2026-11-24 22:15:00', whisker_end: '2026-11-24 22:15:00', overlap_with: []},
        {job_id: 'b', start: '2026-11-26 22:05:00', end: '2026-11-26 22:15:00', whisker_end: '2026-11-26 22:15:00', overlap_with: []}],
    bands: [{job_id: 'f', start: '2026-11-25 07:00:00', end: '2026-11-25 21:00:00', fires: 3}],
    runs: [{job_id: 'a', start: '2026-11-25 22:00:00', end: '2026-11-25 22:09:00', duration_sec: 540, status: payload, trigger: payload}],
    dependencies: [{from: 'a', to: 'b', via: [payload], producer_start: '2026-11-25 22:00:00', producer_end: '2026-11-25 22:10:00',
        consumer_start: '2026-11-25 22:05:00', gap_min: 5, overlap: 'violation', backwards: false, recent_overrun: true, margin_min: 2},
        {from: 'b', to: 'a', via: [payload], producer_start: '2026-11-24 22:05:00', producer_end: '2026-11-24 22:15:00',
            producer_next_start: '2026-11-26 22:05:00', producer_next_end: '2026-11-26 22:15:00',
            consumer_start: '2026-11-25 22:00:00', gap_min: 1555, overlap: 'ok', backwards: true, recent_overrun: false, margin_min: 2}],
    ordering: [{before: 'a', after: 'b', via: [payload], against_flow: false}],
};
const context = {
    window: {innerWidth: 1400, addEventListener() {}}, console, URLSearchParams, Promise,
    fetch: async () => ({json: async () => data}),
    DOMParser: function () { this.parseFromString = () => ({documentElement: {textContent: ''}}); },
    Plotly: {react: (target, traces, layout) => { reactTargets.push(target); if (target === els['jstChart']) chartLayouts.push(JSON.stringify(layout)); figures.push(JSON.stringify([traces, layout])); return Promise.resolve(); }, relayout() { return Promise.resolve(); }, restyle() { forbiddenCalls.push('restyle'); }, update() { forbiddenCalls.push('update'); }},
    document: {getElementById: el, querySelectorAll: () => [], createElement: mkNode, documentElement: {style: {setProperty() {}}}},
};
context.window.Plotly = context.Plotly;
load(context, process.argv.slice(1));
(async () => {
    await settle();
    assert.ok(figures.length >= 2, 'chart and axis were not both drawn');
    assert.ok(reactTargets.includes(els['jstChart']) && reactTargets.includes(els['jstAxis']), 'chart and axis targets');
    const arrowHeads = JSON.parse(figures[0])[0].filter(t => t.mode === 'markers' && /hand-off end/.test(t.name));
    const headText = arrowHeads.flatMap(t => t.hovertext || []).join('');
    assert.ok(headText.includes('&lt;img') && !headText.includes('<img'), 'arrow head hover text not escaped');
    const violationLines = JSON.parse(figures[0])[0].filter(t => t.mode === 'lines' && /hand-off \(violation\)/.test(t.name));
    const violationX = violationLines.flatMap(t => t.x);
    assert.ok(violationX.includes('2026-11-26 22:15:00'), 'backwards arrow did not start from the producer next run end');
    assert.ok(!violationX.includes('2026-11-24 22:15:00'), 'backwards arrow started from the previous run');
    for (const fig of figures) {
        assert.ok(!fig.includes('<img'), 'unescaped label reached a Plotly text field');
    }
    assert.ok(figures[0].includes('&lt;img'), 'label missing from the figure');
    assert.equal(els['jstTz'].textContent, payload);
    assert.ok(!els['jstStatus'].innerHTML.includes('<img'));
    assert.ok(chartLayouts.length >= 2, 'arrow refresh did not go through Plotly.react');
    for (const layoutJson of chartLayouts) {
        assert.equal(JSON.parse(layoutJson).xaxis.type, 'date', 'chart x-axis lost its date type');
    }
    const handoff = (fig, cls) => fig[0].find(t => t.mode === 'lines' && t.name === `Data hand-off (${cls})`);
    const none = JSON.parse(figures[0]);
    assert.equal(handoff(none, 'parent').x.length, 0, 'parent arrows drawn with nothing selected');
    assert.equal(handoff(none, 'child').x.length, 0, 'child arrows drawn with nothing selected');
    assert.ok(handoff(none, 'violation').x.length > 0);
    const before = figures.length;
    chartHandlers.plotly_click({points: [{customdata: {kind: 'job', job: 'b'}}]});
    await new Promise(resolve => setTimeout(resolve, 400));
    assert.ok(figures.length > before, 'selecting a job did not redraw the arrows');
    const selected = JSON.parse(figures[figures.length - 1]);
    assert.ok(handoff(selected, 'parent').x.filter(v => v !== null).length > 0, 'incoming hand-off not drawn as parent');
    assert.ok(handoff(selected, 'child').x.filter(v => v !== null).length > 0, 'outgoing hand-off not drawn as child');
    assert.equal(handoff(selected, 'violation').x.length, 0, 'other classes must be dimmed while a job is selected');
    const panelRows = () => Object.fromEntries(panelContent.children
        .filter(row => row.className === 'jst-pnl-row')
        .map(row => [row.children[0].textContent, row.children[1]]));
    const hostile = panelRows();
    assert.equal(hostile['Frequency'].textContent, payload, 'frequency not set through textContent');
    assert.equal(hostile['Frequency'].innerHTML, '', 'frequency was parsed as HTML');
    assert.equal(hostile['Next run'].textContent, '2026-11-26 22:00:00 → end unknown (planned)');
    chartHandlers.plotly_click({points: [{customdata: {kind: 'job', job: 'a'}}]});
    const plain = panelRows();
    assert.equal(plain['Frequency'].textContent, 'Daily at 22:00');
    assert.equal(plain['Next run'].textContent, '2026-11-26 22:00:00 → 2026-11-26 22:10:00 (planned)');
    assert.deepEqual(forbiddenCalls, [], 'timeline must not use Plotly.restyle/update (they clear the axis type)');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_job_scheduling_timeline_escapes_labels_in_chart_text_and_uses_textcontent():
    _s5_2_run_node(_S5_9_SCHEDULING_TIMELINE_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('job_scheduling_timeline.js'))


_S5_9_ACCOUNT_TILES_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const tiles = [];
const context = {
    window: {addEventListener() {}}, console, setTimeout,
    document: {
        getElementById: el, querySelectorAll: () => [], addEventListener() {},
        createElement: () => ({
            innerHTML: '', className: '', dataset: {}, classList: {add() {}, remove() {}},
            addEventListener() {},
        }),
    },
    fetch: async () => ({json: async () => ({
        status: 'success', total: 3, accounts: [{id: 1, name: payload, value: 3}],
        candidates: [],
    })}),
};
els['mc-accounts-tiles'] = {appendChild: node => tiles.push(node), classList: {add() {}, remove() {}}};
els['pt-accounts-tiles'] = els['mc-accounts-tiles'];
els['po-accounts-tiles'] = els['mc-accounts-tiles'];
load(context, process.argv.slice(1));
(async () => {
    context.loadAccounts();
    await settle();
    assert.ok(tiles.length >= 2, 'no account tiles were rendered');
    for (const tile of tiles) {
        assert.ok(!tile.innerHTML.includes('<img'), tile.innerHTML);
    }
    assert.ok(tiles[0].innerHTML.includes('&lt;img'), tiles[0].innerHTML);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


@pytest.mark.parametrize("script_name", ["monte_carlo.js", "performance_analytics.js", "portfolio_optimizer.js"])
def test_account_tiles_escape_operator_entered_account_names(script_name):
    _s5_2_run_node(_S5_9_ACCOUNT_TILES_SCRIPT, _s5_2_js('utils.js'), _s5_2_js(script_name))


_MONTE_CARLO_RUN_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const node = () => ({
    children: [], innerHTML: '', textContent: '', className: '', dataset: {}, handlers: {},
    classList: {add() {}, remove() {}, toggle() {}},
    appendChild(child) { this.children.push(child); },
    replaceChildren(...items) { this.children = items; },
    addEventListener(type, fn) { this.handlers[type] = fn; },
});
const posts = [];
let layout = null;
const tiles = [];
const context = {
    window: {MC_DEFAULTS: {currency: 'EUR'}, addEventListener() {}}, console, setTimeout,
    Plotly: {newPlot(target, traces, plotLayout) { layout = plotLayout; }},
    document: {
        getElementById: el, querySelectorAll: () => tiles, addEventListener() {}, createElement: node,
        querySelector: () => ({value: '1'}),
    },
    fetch: async (url, options) => {
        if (!options) return {json: async () => ({
            status: 'success', total: 3, accounts: [{id: 'acct:7', name: 'ISA', value: 2000}],
        })};
        posts.push(JSON.parse(options.body));
        const path = [1, 2];
        const fan = {p5: path, p25: path, p50: path, p75: path, p95: path};
        return {json: async () => ({
            status: 'success', percentiles: fan, percentiles_real: fan, horizon_years: 1, median_final: 2500, p5_final: 1,
            probability_of_success: 0.5, target_in_todays_money: true, portfolio_volatility: 0.18, warnings: [payload],
            assumptions: [{symbol: 'AAA', name: payload, weight: 1, drift_class: 'Cash', drift_pct: 4.4, volatility: 0,
                           class_recognised: false, volatility_measured: true}],
        })};
    },
};
els['mc-accounts-tiles'] = {appendChild: tile => tiles.push(tile)};
for (const id of ['mc-warnings', 'mc-assumptions-body']) els[id] = node();
for (const id of ['mc-pv', 'mc-contrib', 'mc-target', 'mc-inflation', 'mc-drift-global', 'mc-drift-uk', 'mc-drift-bond', 'mc-drift-cash']) {
    el(id).value = '5';
}
el('mc-target-real').checked = true;
load(context, process.argv.slice(1));
(async () => {
    context.loadAccounts();
    await settle();
    context.runSimulation({preventDefault() {}});
    await settle();
    tiles[0].handlers.click();
    context.runSimulation({preventDefault() {}});
    await settle();
    assert.deepEqual(posts.map(p => p.account_id), ['all', 'acct:7']);
    assert.equal(posts[1].portfolio_value, 2000);
    assert.equal(posts[0].target_in_todays_money, true);
    assert.equal(posts[0].drift_overrides['Cash'], 5);
    assert.equal(layout.yaxis.tickprefix, '€');
    assert.ok(layout.annotations[0].text.includes("today's money"), layout.annotations[0].text);
    assert.equal(els['mc-median-final'].textContent, '€2.5K');
    const warning = els['mc-warnings'].children[0];
    const cells = els['mc-assumptions-body'].children[0].children;
    assert.equal(warning.textContent, payload);
    assert.equal(cells[0].textContent, payload + ' (AAA)');
    for (const item of [warning, ...cells]) assert.equal(item.innerHTML, '', 'server text was parsed as HTML');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_monte_carlo_run_sends_the_selected_account_and_renders_text_only():
    _s5_2_run_node(_MONTE_CARLO_RUN_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('monte_carlo.js'))


_S5_9_MARKETS_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const payload = '<img src=x onerror=alert(1)>';
const context = {
    window: {innerWidth: 1400}, console,
    document: {getElementById: () => null, querySelectorAll: () => [], addEventListener() {}},
    setInterval() {}, fetch: async () => ({}),
};
vm.createContext(context);
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
const base = {
    ticker: payload, display_name: payload, name: payload, asset_type: 'Index', price: 1,
    change_pct: 1, currency: 'USD', sparkline: [], sentiment_score: 0.1, is_positive: true,
    invert_color: false, stale_data: false, is_stale: false, market_state: 'open',
};
const check = (html, label) => {
    assert.ok(!html.includes('<img'), label + ': ' + html);
    assert.ok(html.includes('&lt;img'), label + ': ' + html);
    assert.ok(html.includes('data-ticker="&lt;img'), label + ': ' + html);
};
if (context.marketsRegionSectionHTML) {
    const dual = {...base, region: 'Europe', dual_instrument: {spot: base, future: base}};
    check(context.marketsRegionSectionHTML({region: payload, state: 'open', tiles: [base, dual]}), 'markets');
} else {
    const container = {innerHTML: ''};
    context.document.getElementById = () => container;
    context.renderMacroCards([base]);
    check(container.innerHTML, 'macro cards');
}
"""


@pytest.mark.parametrize("script_name", ["markets.js", "macro_cards.js"])
def test_market_cards_escape_registry_names_and_tickers(script_name):
    _s5_2_run_node(_S5_9_MARKETS_SCRIPT, _s5_2_js('utils.js'), _s5_2_js(script_name))


_S5_9_SETTINGS_MARKETS_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const confirmed = [];
const context = {
    window: {MARKET_EXCHANGE_LIST: ['NYSE']}, console, setTimeout,
    confirm: message => { confirmed.push(message); return false; },
    document: {getElementById: el, addEventListener(type, fn) { listeners[type] = fn; }},
    fetch: async () => ({json: async () => ({registry: [{
        ticker: payload, display_name: payload, region: payload, asset_type: payload,
        exchange: payload, currency: payload, future_ticker: payload, future_display_name: payload,
        enabled: true,
    }]})}),
};
load(context, process.argv.slice(1));
(async () => {
    listeners.DOMContentLoaded();
    await settle();
    const html = els['markets-registry-list'].innerHTML;
    assert.ok(html.includes('&lt;img'), html);
    assert.ok(!html.includes('<img'), html);
    assert.ok(!html.includes('onclick'), html);
    els['markets-registry-list'].handlers.click({target: {closest: () => ({dataset: {regAction: 'delete', ticker: payload}})}});
    assert.equal(confirmed.length, 1);
    assert.ok(confirmed[0].includes(payload), confirmed[0]);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_markets_registry_editor_escapes_rows_and_uses_delegated_handlers():
    _s5_2_run_node(_S5_9_SETTINGS_MARKETS_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('settings_markets.js'))


_SETTINGS_AUTO_COLLAPSE_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf("(function() {\n    const searchInput = document.getElementById('settingsSearch')");
assert.ok(start >= 0, 'settings search IIFE not found');

function makeCard(open) {
    const listeners = {};
    const summary = {addEventListener(name, fn) { this[name] = fn; }};
    const card = {
        open, style: {}, innerText: 'card', attrs: {}, scrolled: 0, top: 900,
        querySelector() { return summary; },
        getBoundingClientRect() { return {top: this.top}; },
        scrollIntoView() { this.scrolled++; },
        clickSummary() { summary.click(); this.open = !this.open; listeners.toggle(); },
        addEventListener(name, fn) { listeners[name] = fn; },
        removeAttribute(name) { if (name === 'open') this.open = false; },
        setAttribute(name) { if (name === 'open') this.open = true; },
        hasAttribute() { return false; },
        querySelectorAll() { return []; },
        fireToggle() { listeners.toggle(); },
    };
    return card;
}

function run({checked, query, openStates}) {
    const cards = openStates.map(makeCard);
    const search = {value: query, listeners: {}, addEventListener(n, fn) { this.listeners[n] = fn; }, closest: () => ({offsetHeight: 80})};
    const spacer = {style: {}};
    const rootProps = {};
    const elements = {
        settingsSearch: search, settingsSearchClear: null, 'settings-scroll-spacer': spacer,
        noSettingsResults: {style: {}}, SETTINGS_AUTO_COLLAPSE: {checked},
    };
    const context = {
        document: {
            getElementById: id => elements[id],
            querySelectorAll: () => cards,
            documentElement: {scrollHeight: 2000, style: {setProperty(k, v) { rootProps[k] = v; }}},
        },
        window: {innerHeight: 1000, scrollY: 500},
        getComputedStyle: () => ({top: '60px'}),
        Event: function() {},
    };
    vm.createContext(context);
    vm.runInContext(source.slice(start), context);
    return {cards, search, spacer, rootProps};
}

function typeQuery(search, value) {
    search.value = value;
    search.listeners.input.call(search);
}

let r = run({checked: true, query: '', openStates: [true, false, false]});
r.cards[1].open = true; r.cards[1].fireToggle();
assert.deepEqual(r.cards.map(c => c.open), [false, true, false], 'opening a card closes the others');

r = run({checked: true, query: 'abc', openStates: [true, false]});
r.cards[1].open = true; r.cards[1].fireToggle();
assert.deepEqual(r.cards.map(c => c.open), [true, true], 'no collapse while the search has text');

r = run({checked: true, query: '   ', openStates: [true, false]});
r.cards[1].open = true; r.cards[1].fireToggle();
assert.deepEqual(r.cards.map(c => c.open), [false, true], 'whitespace-only search counts as empty');

r = run({checked: false, query: '', openStates: [true, false]});
r.cards[1].open = true; r.cards[1].fireToggle();
assert.deepEqual(r.cards.map(c => c.open), [true, true], 'no collapse when unchecked');

r = run({checked: true, query: '', openStates: [false, false]});
typeQuery(r.search, 'x');
r.cards.forEach(c => { c.open = true; });
typeQuery(r.search, '');
assert.deepEqual(r.cards.map(c => c.open), [false, false], 'clearing a non-empty search closes all');

r = run({checked: false, query: '', openStates: [false, false]});
typeQuery(r.search, 'x');
r.cards.forEach(c => { c.open = true; });
typeQuery(r.search, '');
assert.deepEqual(r.cards.map(c => c.open), [true, true], 'clearing the search keeps cards open when unchecked');

r = run({checked: true, query: '', openStates: [true, true]});
typeQuery(r.search, '');
assert.deepEqual(r.cards.map(c => c.open), [true, true], 'an empty-to-empty input event does not collapse');

for (const checked of [true, false]) {
    r = run({checked, query: '', openStates: [true, false]});
    assert.equal(r.rootProps['--settings-sticky-h'], '140px', 'offset is the stuck position plus the search bar height');
    r.cards[1].clickSummary();
    assert.deepEqual(r.cards.map(c => c.scrolled), [0, 1], 'opening a card by hand scrolls to it, auto-collapse or not');
    assert.equal(r.spacer.style.height, '260px', 'page is extended by what the card lacks to reach the top');
    r.cards[1].clickSummary();
    assert.equal(r.cards[1].scrolled, 1, 'closing a card does not scroll');
}

r = run({checked: true, query: '', openStates: [false]});
r.cards[0].top = 200;
r.cards[0].clickSummary();
assert.equal(r.spacer.style.height, '0px', 'no extra space when the page is long enough');

r = run({checked: true, query: 'abc', openStates: [false]});
r.cards[0].open = true; r.cards[0].fireToggle();
assert.equal(r.cards[0].scrolled, 0, 'a card opened by the search does not move the page');
"""


def test_settings_card_opening_collapses_others_and_scrolls_to_top():
    _s5_2_run_node(_SETTINGS_AUTO_COLLAPSE_SCRIPT, _s5_2_js('settings_shared.js'))


_DATA_SOURCE_PANEL_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const byId = {};
function makeEl(tag) {
    return {
        tag, children: [], dataset: {}, className: '', _text: '',
        set id(v) { this._id = v; byId[v] = this; }, get id() { return this._id; },
        set textContent(v) { this._text = String(v); },
        get textContent() { return this._text + this.children.map(c => c.textContent).join(' '); },
        appendChild(c) { this.children.push(c); return c; },
    };
}
const context = {
    document: {createElement: makeEl, getElementById: id => byId[id], addEventListener() {}},
    registerSaveGroup() {},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const render = row => { context.row = row; return vm.runInContext('_dsRows = [row]; _dsRenderPanel(row)', context); };

const panel = render({
    source: 'lsedata', label: 'LSE Data', state: 'cooling down', cooldown_until: '10:00', cooldown_reason: 'refused',
    key_refused_at: '09:00', warnings: ['layout'], last_24h: {calls: 7, ok: 4, failed: 2, rate_limited: 1, rows: 30}, rows_today: 12,
    settings: {enabled: true, calls_per_minute: 60, rows_per_day: 500, concurrent_downloads: 1},
});
const text = panel.textContent;
for (const part of ['LSE Data', 'cooling down', 'Cooling down until 10:00 (refused)', 'API key refused at: 09:00', 'Page layout may have changed', 'Calls (24 h) 7', 'OK (24 h) 4', 'Failed (24 h) 2', 'Rate-limited (24 h) 1',
    'Rows (24 h) 30', 'Rows today (UTC) 12'])
    assert.ok(text.includes(part), part);
const statValue = label => panel.children.find(c => c.className === 'ds-stats').children.find(s => s.children[0].textContent === label).children[1];
assert.ok(!statValue('Failed (24 h)').className.includes('text-danger'));
byId['ds-lsedata-calls_per_minute'].value = '45';
byId['ds-lsedata-enabled'].checked = false;
assert.deepEqual(JSON.parse(JSON.stringify(vm.runInContext('collectDataSources()', context))),
    {lsedata: {enabled: false, calls_per_minute: 45, rows_per_day: 500, concurrent_downloads: 1}});

const yahoo = render({source: 'yahoo', label: 'Yahoo Finance', state: 'ok', last_24h: {}});
assert.ok(yahoo.textContent.includes('Always on'));
assert.equal(byId['ds-yahoo-enabled'], undefined);

const pill = state => render({source: 'yahoo', label: 'Yahoo Finance', state, last_24h: {}}).children[0].children[1].className;
assert.equal(pill('ok'), 'status-pill status-pill-ok');
assert.equal(pill('disabled'), 'status-pill status-pill-off');
assert.equal(pill('API key refused'), 'status-pill status-pill-severe');
assert.equal(pill('cooling down'), 'status-pill status-pill-elevated');
assert.equal(pill('no API key'), 'status-pill status-pill-elevated');
assert.equal(vm.runInContext("_dsStateClass('API key refused')", context), 'text-danger');
assert.equal(vm.runInContext('collectDataSources()', context), null);
"""


def test_data_source_panel_shows_health_and_its_fields_are_saved():
    _s5_2_run_node(_DATA_SOURCE_PANEL_SCRIPT, _s5_2_js('settings_data_sources.js'))


_SECTOR_PERFORMANCE_SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const payload = '<img src=x onerror=alert(1)>';
const files = process.argv.slice(1);
const settle = () => new Promise(resolve => setTimeout(resolve, 20));
const SESSION = '2026-12-11';
const figures = {market_cap: null, stocks: 10, change_pct: 0.01, perf_week: 0.02, perf_month: 0.03, perf_quarter: 0.04, perf_half: 0.05,
                 perf_year: 0.06, perf_ytd: 0.07, forward_pe: 20, analyst_rating: 2, short_float: 0.03};
const group = (type, name, sector, cap) => ({group_type: type, name, sector, ...figures, market_cap: cap});
const data = {
    session_date: SESSION, is_final: true, is_behind: false, fetched_at: '2026-12-11 21:30:00', fetched_at_text: '11 Dec 2026, 21:30',
    unavailable: null, market: {change_pct: 0.01, perf_week: 0.02, perf_month: 0.03, perf_quarter: 0.04, perf_half: 0.05, perf_year: 0.06, perf_ytd: 0.07},
    groups: [
        group('sector', payload, payload, 5e12), group('sector', 'Energy', 'Energy', 3580246792.0),
        group('industry', payload, payload, 1234567890.4), group('industry', 'Oil', 'Energy', 1234567890.4),
        group('industry', 'Gas', 'Energy', 2345678901.6), group('industry', 'Orphan', null, 777.5),
    ],
    rotation: [
        {name: payload, points: [{session_date: '2026-12-10', x: 0.01, y: 0.02}, {session_date: SESSION, x: 0.02, y: -0.01}]},
        {name: 'Energy', points: [{session_date: '2026-12-10', x: -0.01, y: 0.01}, {session_date: SESSION, x: -0.02, y: 0.03}]},
    ],
};

function boot(storage, view) {
    const byId = {};
    const listeners = {};
    const buttons = [];
    const calls = {react: [], purge: 0};
    const tables = [];
    const element = id => {
        if (!byId[id]) {
            const handlers = {};
            byId[id] = {
                id, textContent: '', innerHTML: '', handlers, dataset: {},
                classList: {add() {}, remove() {}, toggle() {}, contains: () => false},
                addEventListener(type, fn) { handlers[type] = fn; }, setAttribute() {}, on() {},
            };
        }
        return byId[id];
    };
    const tableApi = {
        clear() { return {rows: {add: rows => { tableApi.rows = rows; }}}; },
        column() { return {visible() {}}; },
        columns: {adjust: () => ({draw() {}})},
        responsive: {recalc() {}},
    };
    const context = {
        console, setInterval() {}, setTimeout, URL, encodeURIComponent,
        window: {innerWidth: 1400, innerHeight: 900, addEventListener() {}},
        localStorage: {
            getItem: key => (key in storage ? storage[key] : null),
            setItem: (key, value) => { storage[key] = String(value); },
        },
        Plotly: {purge() { calls.purge += 1; }, react(el, traces, layout) { calls.react.push({traces, layout}); return Promise.resolve(); }},
        ChartFullscreen: {toggle() {}, relayoutForCurrentState() {}},
        $: () => ({DataTable: cfg => { tables.push(cfg); tableApi.rows = cfg.data; return tableApi; }}),
        document: {
            getElementById: element, addEventListener(type, fn) { listeners[type] = fn; },
            querySelectorAll: () => buttons,
        },
        fetch: async () => ({ok: true, json: async () => ({status: 'success', data})}),
    };
    vm.createContext(context);
    for (const file of files) vm.runInContext(fs.readFileSync(file, 'utf8'), context);
    return {context, calls, tables, byId, buttons, start: async () => { listeners.DOMContentLoaded(); await settle(); }};
}

const noRaw = (text, label) => {
    assert.ok(!text.includes('<img'), label + ': ' + text);
    assert.ok(text.includes('&lt;img'), label + ': ' + text);
};

(async () => {
    // Treemap: labels escaped, totals exact.
    let app = boot({});
    await app.start();
    assert.equal(app.calls.react.length, 1, 'the heatmap is the default view');
    let trace = app.calls.react[0].traces[0];
    assert.equal(trace.type, 'treemap');
    assert.ok(trace.labels.some(label => label.includes('&lt;img')), 'no escaped label');
    trace.labels.forEach(label => assert.ok(!label.includes('<img'), 'raw label: ' + label));
    assert.ok(!trace.hovertemplate.includes('<img') && !trace.texttemplate.includes('<img'));
    const value = id => trace.values[trace.ids.indexOf(id)];
    const childrenSum = id => trace.ids.reduce((sum, child, i) => sum + (trace.parents[i] === id ? trace.values[i] : 0), 0);
    for (const id of trace.ids) {
        if (trace.parents.includes(id)) assert.equal(value(id), childrenSum(id), 'total of ' + id);
    }
    assert.equal(value('sector:Energy'), Math.round(1234567890.4) + Math.round(2345678901.6));
    assert.equal(value('sector:Other industries'), Math.round(777.5));
    assert.equal(value('sector:' + payload), Math.round(1234567890.4));
    assert.equal(value('market'), value('sector:Energy') + value('sector:Other industries') + value('sector:' + payload));

    // Rotation: text and hovertemplate escaped.
    app = boot({sector_performance_panel: JSON.stringify({view: 'rotation'})});
    await app.start();
    assert.equal(app.calls.react.length, 1);
    const traces = app.calls.react[0].traces;
    assert.ok(traces.length >= 3, 'trails and the current positions');
    const names = traces[traces.length - 1];
    assert.ok(names.text.some(text => text.includes('&lt;img')));
    names.text.forEach(text => assert.ok(!text.includes('<img'), text));
    assert.ok(!names.hovertemplate.includes('<img'));
    const trails = traces.slice(0, -1);
    assert.ok(trails.some(t => t.hovertemplate.includes('&lt;img')), 'trail hovertemplate');
    trails.forEach(t => assert.ok(!t.hovertemplate.includes('<img'), t.hovertemplate));

    // Table: names and sectors escaped for display only.
    app = boot({sector_performance_panel: JSON.stringify({view: 'table', level: 'industry'})});
    await app.start();
    assert.equal(app.calls.react.length, 0, 'no chart in the table view');
    assert.equal(app.tables.length, 1);
    const columns = app.tables[0].columns;
    const nameColumn = columns.find(c => c.data === 'name');
    const sectorColumn = columns.find(c => c.data === 'sector' && c.name === 'sector');
    assert.ok(nameColumn && sectorColumn);
    noRaw(nameColumn.render(payload, 'display', {group_type: 'industry', name: payload}), 'industry name');
    const link = nameColumn.render(payload, 'display', {group_type: 'sector', name: payload});
    noRaw(link, 'sector name link');
    assert.ok(link.includes('sector=' + encodeURIComponent(payload)), link);
    noRaw(sectorColumn.render(payload, 'display', {}), 'sector');
    assert.equal(nameColumn.render(payload, 'sort', {group_type: 'sector'}), payload);
    assert.equal(nameColumn.render(payload, 'filter', {group_type: 'industry'}), payload);
    assert.equal(sectorColumn.render(payload, 'sort', {}), payload);
    assert.equal(sectorColumn.render(payload, 'filter', {}), payload);
    assert.equal(sectorColumn.render(null, 'display', {}), '—');
    assert.deepEqual(app.tables[0].data.map(row => row.group_type), ['industry', 'industry', 'industry', 'industry']);

    // A click on a view button is remembered and a fresh load starts with it.
    const storage = {};
    app = boot(storage);
    await app.start();
    assert.equal(app.calls.react[0].traces[0].type, 'treemap');
    const click = (key, value) => app.byId['sector-performance'].handlers.click({target: {closest: () => ({dataset: {spKey: key, spValue: value}})}});
    click('view', 'table');
    assert.equal(JSON.parse(storage.sector_performance_panel).view, 'table');
    assert.equal(app.tables.length, 1, 'the click drew the table');
    click('period', 'perf_year');
    assert.equal(JSON.parse(storage.sector_performance_panel).period, 'perf_year');
    const reopened = boot(storage);
    await reopened.start();
    assert.equal(reopened.calls.react.length, 0);
    assert.equal(reopened.tables.length, 1, 'a fresh load starts in the saved view');

    // The status line says when a finished session has no closing figures.
    for (const [isFinal, isBehind, said] of [[true, false, 'at the close'], [true, true, 'not updated since'], [false, false, 'session in progress'], [false, true, 'closing figures missing']]) {
        Object.assign(data, {is_final: isFinal, is_behind: isBehind});
        const panel = boot({});
        await panel.start();
        assert.ok(panel.byId['sp-status'].textContent.includes(said), said);
    }
    click('view', 'rotation');
    assert.equal(JSON.parse(storage.sector_performance_panel).view, 'rotation');
    const again = boot(storage);
    await again.start();
    assert.equal(again.tables.length, 0);
    assert.equal(again.calls.react[0].traces[0].mode, 'lines+markers');

    // Corrupt or foreign storage falls back to the heatmap.
    for (const bad of ['{not json', 'null', '[]', JSON.stringify({view: '<img src=x>', period: 5, level: {}})]) {
        const fallback = boot({sector_performance_panel: bad});
        await fallback.start();
        assert.equal(fallback.tables.length, 0, bad);
        assert.equal(fallback.calls.react.length, 1, bad);
        assert.equal(fallback.calls.react[0].traces[0].type, 'treemap', bad);
        assert.ok(fallback.calls.react[0].layout.title.text.endsWith('Day'), bad);
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_sector_performance_panel_escapes_group_names_and_keeps_treemap_totals_exact():
    _s5_2_run_node(_SECTOR_PERFORMANCE_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('sector_performance.js'))


_SEASONAL_SCRIPT = _S5_2_DOM_PRELUDE + r"""
const card = {
    window_id: payload, name: payload, kind: 'bullish', pooled: false, index: payload, index_name: payload,
    benchmark: null, benchmark_name: null, usual: payload, drivers: payload,
    state: {status: 'active', text: payload, day: 2, sessions: 7, this_year: [{start: '2026-12-24', end: '2026-12-31'}]},
    stats: {instances: 70, years: 70, hit_rate: 0.8, median_return: 0.01, p25_return: -0.01, p75_return: 0.03,
        badge: payload, p_value: 0.01, q_value: 0.02},
    current: {return: 0.012},
};
const calendar = {index: '^GSPC', index_name: payload, today: '2026-12-19', windows: [card],
    barometers: [Object.assign({}, card, {kind: 'barometer', reading: {after_up: {count: 3, rest_up_rate: 0.5},
        after_down: {count: 2, rest_up_rate: 0.5}, this_year: {signal_return: 0.02, complete: false, through: payload}}})],
    indices: [{index: '^GSPC', name: payload}], computed_at_text: payload};
const ready = [];
el('sc-index').appendChild = () => {};
const context = {
    console, URL, URLSearchParams, Option: function (text, value) { this.text = text; this.value = value; },
    window: {SeasonalDetail: null, location: {search: '', href: 'http://localhost/seasonal-calendar'}, innerWidth: 1200, addEventListener() {}},
    document: {getElementById: el, addEventListener(type, fn) { ready.push(fn); }},
    Plotly: {newPlot() {}},
    fetch: async url => ({json: async () => ({status: 'success', data: url.includes('radar')
        ? {cards: [card], computed_at_text: payload, horizon_sessions: 20} : calendar})}),
};
const sandbox = vm.createContext(context);
const files = process.argv.slice(1);
for (const file of files) vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox);
(async () => {
    for (const fn of ready) fn();
    await settle();
    const shown = [els['sr-cards'], els['sc-tbody'], els['sc-barometers']];
    for (const node of shown) {
        assert.ok(node.innerHTML.length > 0);
        assert.ok(!node.innerHTML.includes('<img'), node.innerHTML);
        assert.ok(node.innerHTML.includes('&lt;img'), node.innerHTML);
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


def test_seasonal_pages_escape_server_text():
    """Radar cards, the calendar table and the barometer boxes never parse server text as HTML."""
    _s5_2_run_node(
        _SEASONAL_SCRIPT, _s5_2_js('utils.js'), _s5_2_js('seasonal_detail.js'),
        _s5_2_js('seasonal_radar.js'), _s5_2_js('seasonal_calendar.js'),
    )


_DEFERRED_COLUMNS_SCRIPT = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
process.exitCode = 1;
const mk = (hidden) => {
    const classes = new Set(hidden ? ['d-none'] : []);
    const node = {attributes: {}, children: [], textContent: '', className: '', title: '', listeners: {},
        classList: {toggle(name, on) { if (on) classes.add(name); else classes.delete(name); }, contains: name => classes.has(name)},
        setAttribute(name, value) { node.attributes[name] = String(value); },
        replaceChildren(...kids) { node.children = kids; },
        addEventListener(type, fn) { node.listeners[type] = fn; },
        set innerHTML(value) { throw new Error('innerHTML used: ' + value); },
        insertAdjacentHTML() { throw new Error('insertAdjacentHTML used'); }};
    return node;
};
const els = {status: mk(true), message: mk(), retry: mk(true)};
const fetches = [];
const context = {window: {}, document: {getElementById: id => els[id], createElement: () => mk()}, encodeURIComponent,
    fetch: url => new Promise((resolve, reject) => fetches.push({url, resolve, reject}))};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);

const cells = {'a:name': mk(), 'b:name': mk(), 'c:name': mk()};
const row = {dataset: {ticker: 'T'}};
const invalidated = [];
const table = {
    rows: () => ({every(fn) { fn.call({node: () => row}, 0); }}),
    cell: (rowIdx, selector) => ({node: () => cells[selector]}),
    cells: (rows, selector) => ({invalidate(source) { invalidated.push([selector, source]); }}),
};
const columns = context.window.DeferredColumns.init(
    {table, keys: ['a', 'b', 'c'], url: '/cols', statusId: 'status', messageId: 'message', retryId: 'retry'});
const html = '<img src=x onerror=alert(1)>';
const answer = values => ({ok: true, json: async () => ({rows: {T: values}})});
const flush = () => new Promise(resolve => setImmediate(resolve));
const shown = el => !el.classList.contains('d-none');

(async () => {
    let runs = 0, failures = 0;
    columns.whenReady(['a', 'b'], () => runs++, () => failures++);
    await flush();
    assert.equal(runs, 0);
    assert.deepStrictEqual(fetches.map(f => f.url), ['/cols?keys=a%2Cb']);
    fetches[0].resolve(answer([{key: 'a', display: html, sort: 1, css: 'x'}, {key: 'b', display: 'v', sort: null, note: html}]));
    await flush();
    assert.equal(runs, 1);
    assert.equal(cells['a:name'].textContent, html);
    assert.equal(cells['a:name'].className, 'num-cell x');
    assert.equal(cells['a:name'].attributes['data-sort'], '1');
    assert.equal(cells['b:name'].attributes['data-sort'], '');
    const abbr = cells['b:name'].children[0];
    assert.equal(abbr.title, html);
    assert.equal(abbr.textContent, 'v');
    assert.equal(invalidated.length, 2);
    assert.equal(shown(els.status), false);
    columns.whenReady(['a'], () => runs++);
    assert.equal(runs, 2);
    assert.equal(fetches.length, 1);

    columns.whenReady(['c'], () => runs++, () => failures++);
    fetches[1].reject(new Error('offline'));
    await flush();
    assert.equal(runs, 2);
    assert.equal(failures, 1);
    assert.equal(shown(els.status), true);
    assert.equal(shown(els.retry), true);

    els.retry.listeners.click();
    assert.equal(shown(els.retry), false);
    fetches[2].resolve(answer([{key: 'c', display: 'ok', sort: 3}]));
    await flush();
    assert.equal(runs, 3);
    assert.equal(failures, 1);
    assert.equal(cells['c:name'].textContent, 'ok');
    assert.equal(shown(els.status), false);

    const late = context.window.DeferredColumns.init(
        {table, keys: ['a'], url: '/cols', statusId: 'status', messageId: 'message', retryId: 'retry'});
    late.whenReady(['a'], () => {});
    fetches[3].reject(new Error('offline'));
    await flush();
    late.whenReady(['a'], () => {});
    fetches[4].resolve(answer([{key: 'a', display: 'v', sort: 1}]));
    await flush();
    els.retry.listeners.click();
    assert.equal(shown(els.status), false, 'Retry with nothing left to load must clear the message');

    const dropped = context.window.DeferredColumns.init(
        {table, keys: ['b'], url: '/cols', statusId: 'status', messageId: 'message', retryId: 'retry'});
    let current = true;
    dropped.whenReady(['b'], () => {}, undefined, () => current);
    current = false;
    dropped.whenReady([], () => {});
    fetches[5].reject(new Error('offline'));
    await flush();
    assert.equal(shown(els.status), false, 'a superseded change must not be reported as not applied');
    process.exitCode = 0;
})().catch(error => { console.error(error); });
"""


def test_deferred_columns_waits_for_the_values_writes_them_as_text_and_retries():
    _s5_2_run_node(_DEFERRED_COLUMNS_SCRIPT, _s5_2_js('deferred_columns.js'))


_LATEST_WINS_SCRIPT = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
process.exitCode = 1;
const queued = [];
const whenReady = (keys, action, onFail, isCurrent) => {
    if (keys.length) queued.push({keys, action, onFail, isCurrent}); else action();
};
const jq = () => ({off() {}});
jq.fn = {dataTable: {ext: {search: []}, ColReorder: function (table, options) { reorder = options; }}};
let reorder;
const viewLink = {dataset: {idx: '0'}, addEventListener(type, fn) { this.click = fn; }};
const viewsMenu = {addEventListener() {}, closest: () => null, querySelector: () => null,
    querySelectorAll: selector => (selector === '.view-name' ? [viewLink] : [])};
const boxes = {};
const menu = {
    set innerHTML(value) {
        for (const match of value.matchAll(/data-key="([^"]*)" ?(checked)?/g)) {
            const box = {dataset: {key: match[1]}, checked: Boolean(match[2]),
                addEventListener(type, fn) { box.change = fn; }};
            boxes[match[1]] = box;
        }
    },
    querySelectorAll: () => Object.values(boxes),
    querySelector: selector => boxes[selector.match(/data-key="([^"]*)"/)[1]] || null,
};
const saved = [];
const context = {window: {matchMedia: () => ({matches: false, addEventListener() {}})}, $: jq,
    document: {getElementById: id => ({menu, views: viewsMenu})[id] || null, createElement: () => ({addEventListener() {}})},
    localStorage: {getItem: () => null, setItem() {}}, escapeHtml: value => String(value), alert() {},
    fetch: async (url, options) => { saved.push(JSON.parse(options.body)); return {ok: true}; }};
vm.createContext(context);
for (const path of process.argv.slice(1)) vm.runInContext(fs.readFileSync(path, 'utf8'), context);

const visible = {};
const columnsApi = Object.assign(() => ({header: () => []}), {adjust: () => ({draw() {}})});
const table = {
    draw() {}, on() {}, table: () => ({node: () => ({classList: {add() {}}})}), columns: columnsApi,
    colReorder: {order: () => [0, 1], enable() {}}, responsive: {recalc() {}},
    column: selector => ({visible(value) { visible[selector] = value; }}),
};
const allColumns = [{key: 'a', label: 'A', type: 'optional', fmt: 'ratio2'}, {key: 'b', label: 'B', type: 'optional', fmt: 'ratio2'}];
const filterOn = key => ({logic: 'AND', conditions: [{key, operator: 'gt', value: '1'}]});
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
    const filter = context.window.AdvancedFilter.init({table, whenReady, scope: 'watchlist', allColumns});
    filter.applyFilter(filterOn('a'));
    filter.applyFilter(filterOn('b'));
    queued[1].action();
    queued[0].action();
    assert.equal(filter.getCurrentFilter().conditions[0].key, 'b');
    filter.applyFilter(filterOn('a'));
    filter.applyFilter({logic: 'AND', conditions: []});
    queued[2].action();
    assert.equal(filter.getCurrentFilter(), null);

    queued.length = 0;
    context.window.ColumnPicker.init({table, whenReady, scope: 'watchlist', allColumns, prefs: {}, menuId: 'menu'});
    const tick = (key, checked) => { boxes[key].checked = checked; boxes[key].change(); };
    tick('a', true);
    tick('a', false);
    queued[0].action();
    await flush();
    assert.equal(visible['a:name'], false);
    assert.equal(boxes.a.checked, false);
    assert.deepStrictEqual(saved.at(-1).shown_optional_columns, []);

    queued.length = 0;
    tick('a', true);
    tick('b', true);
    queued[0].onFail();
    assert.equal(boxes.a.checked, false);
    assert.equal(boxes.b.checked, true, 'a column still loading keeps its tick');
    queued[1].action();
    queued[0].action();
    assert.equal(visible['a:name'], true);
    assert.equal(boxes.a.checked, true, 'a column shown by Retry is ticked');

    const later = {
        nothing: () => {},
        filter: (picker, filter) => filter.applyFilter(filterOn('b')),
        tick: () => tick('b', false),
        drag: () => reorder.reorderCallback(),
    };
    for (const [name, change] of Object.entries(later)) {
        queued.length = 0;
        const picker = context.window.ColumnPicker.init({table, whenReady, scope: 'watchlist', allColumns, prefs: {}, menuId: 'menu'});
        const viewFilter = context.window.AdvancedFilter.init(
            {table, whenReady, onChange: picker.cancelPendingView, scope: 'watchlist', allColumns});
        const applied = [];
        picker.applyView = columns => applied.push(columns);
        context.window.ColumnPicker.initViewsMenu(picker, {menuId: 'views', scope: 'watchlist',
            views: [{name: 'V', columns: ['a'], column_order: ['a', 'b']}]});
        viewLink.click();
        const view = queued[0];
        change(picker, viewFilter);
        assert.equal(view.isCurrent(), name === 'nothing', name);
        view.action();
        assert.equal(applied.length, name === 'nothing' ? 1 : 0, name);
    }
    process.exitCode = 0;
})().catch(error => { console.error(error); });
"""


def test_latest_column_or_filter_request_wins_and_the_picker_ticks_match():
    _s5_2_run_node(_LATEST_WINS_SCRIPT, _s5_2_js('column_picker.js'), _s5_2_js('advanced_filter.js'))
