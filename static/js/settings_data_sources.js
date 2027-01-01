const DS_LIMIT_LABELS = {
    calls_per_minute: ['Calls per minute', 'Most requests the app sends to this source in one minute.'],
    requests_per_day: ['Requests per day', 'Most requests the app sends with your Yahoo sign-in in one day (UTC). Futures, holdings and the Watchlist come first; other tickers may use half of it.'],
    rows_per_day: ['Rows per day', 'Most rows the app downloads from this source in one day.'],
    concurrent_downloads: ['Concurrent downloads', 'Most downloads that may run at the same time.'],
};
const DS_WARNING_TEXT = {
    cooldown: 'Refused requests',
    key_refused: 'API key refused',
    layout: 'Page layout may have changed',
    failing: 'Several calls in a row failed',
    overdue: 'No successful call for longer than its schedule allows',
};

let _dsRows = [];

function _dsEl(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = text;
    if (className) el.className = className;
    return el;
}

function _dsStateClass(state) {
    if (state === 'ok') return 'text-success';
    if (['disabled', 'not configured', 'no calls yet'].includes(state)) return 'text-muted';
    if (['API key refused', 'failing', 'format changed'].includes(state)) return 'text-danger';
    return 'text-warning';
}

function _dsPillClass(state) {
    if (state === 'ok') return 'status-pill-ok';
    if (state === 'disabled') return 'status-pill-off';
    if (state === 'API key refused') return 'status-pill-severe';
    return 'status-pill-elevated';
}

function _dsHasRows(row) {
    return !!(row.settings && 'rows_per_day' in row.settings);
}

function _dsLimitInput(row, key) {
    const wrap = _dsEl('div', null, 'form-group');
    const id = 'ds-' + row.source + '-' + key;
    const label = _dsEl('label');
    label.htmlFor = id;
    const meta = DS_LIMIT_LABELS[key] || [key, ''];
    const range = (row.limit_ranges || {})[key] || [0, 1000000];
    const abbr = _dsEl('abbr', meta[0]);
    abbr.title = meta[1] + (range[0] === 0 ? ' 0 = no limit.' : '');
    label.appendChild(abbr);
    const input = _dsEl('input', null, 'form-control');
    input.type = 'number';
    input.id = id;
    input.step = '1';
    input.min = range[0];
    input.max = range[1];
    input.value = row.settings[key];
    input.dataset.dsSource = row.source;
    input.dataset.dsKey = key;
    wrap.appendChild(label);
    wrap.appendChild(input);
    return wrap;
}

function _dsStat(label, value, className, title) {
    const stat = _dsEl('div');
    const name = stat.appendChild(_dsEl('span', title ? null : label, 'ds-stat-label'));
    if (title) name.appendChild(_dsEl('abbr', label)).title = title;
    stat.appendChild(_dsEl('span', typeof value === 'number' ? value.toLocaleString() : value, 'ds-stat-value ' + (className || '')));
    return stat;
}

function _dsEnabledSwitch(row) {
    const wrap = _dsEl('div', null, 'checkbox-group');
    const cb = _dsEl('input');
    cb.type = 'checkbox';
    cb.id = 'ds-' + row.source + '-enabled';
    cb.checked = !!row.settings.enabled;
    cb.dataset.dsSource = row.source;
    cb.dataset.dsKey = 'enabled';
    const label = _dsEl('label', 'Enabled');
    label.htmlFor = cb.id;
    wrap.appendChild(cb);
    wrap.appendChild(label);
    return wrap;
}

function _dsRenderPanel(row) {
    const panel = _dsEl('div', null, 'ds-source');
    const head = _dsEl('div', null, 'ds-source-head');
    head.appendChild(_dsEl('h5', row.label));
    head.appendChild(_dsEl('span', row.state, 'status-pill ' + _dsPillClass(row.state)));
    head.appendChild(row.settings ? _dsEnabledSwitch(row) : _dsEl('span', 'Always on, with built-in request pacing', 'ds-source-note'));
    panel.appendChild(head);

    const t = row.last_24h || {};
    const stats = _dsEl('div', null, 'ds-stats');
    stats.appendChild(_dsStat('Last success', row.last_success || '--'));
    stats.appendChild(_dsStat('Calls (24 h)', t.calls || 0));
    stats.appendChild(_dsStat('OK (24 h)', t.ok || 0));
    stats.appendChild(_dsStat('Empty (24 h)', Math.max(0, (t.calls || 0) - (t.ok || 0) - (t.failed || 0) - (t.rate_limited || 0)), '',
        'Calls the source answered without data, as it does for a ticker it has nothing on. They count neither as OK nor as failed.'));
    stats.appendChild(_dsStat('Failed (24 h)', t.failed || 0));
    stats.appendChild(_dsStat('Rate-limited (24 h)', t.rate_limited || 0, t.rate_limited ? 'text-warning' : ''));
    if (_dsHasRows(row)) {
        stats.appendChild(_dsStat('Rows (24 h)', t.rows || 0));
        stats.appendChild(_dsStat('Rows today (UTC)', row.rows_today || 0));
    }
    if (row.requests_today !== null && row.requests_today !== undefined) stats.appendChild(_dsStat('Requests today (UTC)', row.requests_today));
    panel.appendChild(stats);

    const notices = [];
    if (row.state === 'cooling down') {
        notices.push('Cooling down until ' + (row.cooldown_until || '--') + (row.cooldown_reason ? ' (' + row.cooldown_reason + ')' : ''));
    }
    const signIn = row.source === 'yahooaccount';
    if (row.key_refused_at) notices.push((signIn ? 'Sign-in stopped working at: ' : 'API key refused at: ') + row.key_refused_at);
    (row.warnings || []).filter(kind => !(signIn && (kind === 'key_refused' || kind.startsWith('moved:')))).forEach(kind => notices.push('⚠️ ' + (DS_WARNING_TEXT[kind] || kind)));
    notices.forEach(text => panel.appendChild(_dsEl('p', text, 'settings-desc-sm text-warning mb-10')));

    if (row.settings) {
        const limits = _dsEl('div', null, 'settings-field-grid mb-0');
        Object.keys(row.settings).filter(k => k !== 'enabled').forEach(k => limits.appendChild(_dsLimitInput(row, k)));
        panel.appendChild(limits);
    }
    return panel;
}

function _dsProviderRow(row) {
    const t = row.last_24h || {};
    const tr = document.createElement('tr');
    const name = _dsEl('abbr', row.label);
    name.title = row.supplies + '.';
    tr.appendChild(document.createElement('td')).appendChild(name);
    const state = row.state + (row.cooldown_until ? ' until ' + row.cooldown_until : '');
    tr.appendChild(_dsEl('td', state, _dsStateClass(row.state)));
    const problem = row.last_problem ? row.last_problem + ' (' + row.last_problem_at + ')' : '--';
    [row.called, row.last_success || '--', t.calls || 0, t.failed || 0, t.rate_limited || 0, problem]
        .forEach(v => tr.appendChild(_dsEl('td', v)));
    return tr;
}

function _dsRenderDiagnostics(rows) {
    const body = document.getElementById('diag-data-sources-body');
    if (!body) return;
    body.replaceChildren();
    [['data', 'Data providers'], ['connector', 'Connectors']].forEach(([group, title]) => {
        const th = _dsEl('th', title);
        th.colSpan = 8;
        body.appendChild(document.createElement('tr')).appendChild(th);
        rows.filter(row => row.group === group).forEach(row => body.appendChild(_dsProviderRow(row)));
    });
}

function _dsDisagreementCells(row) {
    const pct = v => (v == null ? '--' : (v * 100).toFixed(2) + '%');
    return [row.ticker, row.field_label, row.source, row.as_of || '--', row.value, row.yahoo_value, pct(row.diff), pct(row.tolerance), row.opened_at];
}

function loadDataSourceDisagreements() {
    const body = document.getElementById('diag-data-source-disagreements-body');
    if (!body) return Promise.resolve();
    return fetch('/api/data-sources/check/disagreements')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            document.getElementById('diag-data-source-disagreements-count').textContent = ' (' + data.rows.length + ')';
            body.replaceChildren();
            if (!data.rows.length) {
                const td = _dsEl('td', 'No open disagreements.');
                td.colSpan = 9;
                body.appendChild(document.createElement('tr')).appendChild(td);
                return;
            }
            data.rows.forEach(row => {
                const tr = document.createElement('tr');
                _dsDisagreementCells(row).forEach(v => tr.appendChild(_dsEl('td', v == null ? '--' : v)));
                body.appendChild(tr);
            });
        })
        .catch(() => {
            document.getElementById('diag-data-source-disagreements-count').textContent = '';
            body.replaceChildren();
            const td = _dsEl('td', 'Failed to load disagreements.', 'text-danger');
            td.colSpan = 9;
            body.appendChild(document.createElement('tr')).appendChild(td);
        });
}

function _dsSyncUsageSelect(rows) {
    const select = document.getElementById('data-sources-usage-select');
    if (!select) return;
    if (select.options.length === rows.length) return;
    const previous = select.value;
    select.replaceChildren();
    rows.forEach(r => select.add(new Option(r.label, r.source)));
    if (previous && rows.some(r => r.source === previous)) select.value = previous;
    loadDataSourceUsage();
}

function loadDataSources() {
    return fetch('/api/data-sources/status')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            _dsRows = data.sources || [];
            const container = document.getElementById('data-sources-panels');
            const edits = {};
            if (container && settingsMainDirty) {
                container.querySelectorAll('[data-ds-key]').forEach(el => { edits[el.id] = el.type === 'checkbox' ? el.checked : el.value; });
            }
            if (container) container.replaceChildren(..._dsRows.map(_dsRenderPanel));
            Object.keys(edits).forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                if (el.type === 'checkbox') el.checked = edits[id]; else el.value = edits[id];
            });
            _dsRenderDiagnostics(data.providers);
            loadDataSourceDisagreements();
            _dsSyncUsageSelect(_dsRows);
        })
        .catch(() => {
            const container = document.getElementById('data-sources-panels');
            if (container) container.replaceChildren(_dsEl('p', 'Failed to load data sources.', 'text-danger'));
        });
}

function _dsUsageCell(tr, value, className) {
    tr.appendChild(_dsEl('td', value, className));
}

function loadDataSourceUsage() {
    const select = document.getElementById('data-sources-usage-select');
    const container = document.getElementById('data-sources-usage-container');
    if (!select || !container || !select.value) return;
    const source = select.value;
    const row = _dsRows.find(r => r.source === source) || {};
    const isYahoo = source === 'yahoo';
    const withRows = _dsHasRows(row);
    fetch('/api/data-sources/' + encodeURIComponent(source) + '/stats')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            if (!data.rows || data.rows.length === 0) {
                container.replaceChildren(_dsEl('p', 'No data yet — stats are recorded as ' + (row.label || source) + ' requests are made.', 'text-muted'));
                return;
            }
            const table = _dsEl('table', null, 'table table-hover table-sm w-100');
            const trh = document.createElement('tr');
            ['Date', 'Total', 'IPv4', 'IPv6', 'Rate-limited', 'Failed'].forEach(h => trh.appendChild(_dsEl('th', h)));
            if (isYahoo) {
                const th = document.createElement('th');
                const abbr = _dsEl('abbr', 'yfinance-logged');
                abbr.title = 'ERROR-level lines yfinance itself logged (e.g. a ticker with no data for the requested range, a 404 on a module Yahoo does not support for that instrument) without raising an exception. Most are about one ticker and are no failure; a refusal by Yahoo is also counted under Failed.';
                th.appendChild(abbr);
                trh.appendChild(th);
            }
            if (withRows) trh.appendChild(_dsEl('th', 'Rows'));
            const thead = document.createElement('thead');
            thead.appendChild(trh);
            const tbody = document.createElement('tbody');
            data.rows.forEach(r => {
                const tr = _dsEl('tr', null, 'data-source-stats-row-clickable');
                tr.title = 'Click to view usage detail chart';
                tr.dataset.dsSource = source;
                tr.dataset.dsDate = r.date;
                _dsUsageCell(tr, r.date);
                _dsUsageCell(tr, r.total_calls);
                _dsUsageCell(tr, r.ipv4_calls);
                _dsUsageCell(tr, r.ipv6_calls);
                _dsUsageCell(tr, r.rate_limited, r.rate_limited > 0 ? 'text-warning' : '');
                _dsUsageCell(tr, r.failed);
                if (isYahoo) _dsUsageCell(tr, r.lib_logged_errors, r.lib_logged_errors > 0 ? 'text-warning' : '');
                if (withRows) _dsUsageCell(tr, r.rows);
                tbody.appendChild(tr);
            });
            table.appendChild(thead);
            table.appendChild(tbody);
            container.replaceChildren(table);
        })
        .catch(() => {
            container.replaceChildren(_dsEl('p', 'Failed to load API stats.', 'text-danger'));
        });
}

function _dsShowMessage(elId, type, text) {
    setBoxStatus(elId, type, '');
    document.getElementById(elId).textContent = text;
}

async function _dsReadMessage(res) {
    let body = {};
    try { body = await res.json(); } catch (e) { body = {}; }
    const text = body.message || body.detail;
    return typeof text === 'string' ? text : (res.ok ? 'Done.' : 'Request failed.');
}

function collectDataSources() {
    const section = {};
    _dsRows.filter(r => r.settings).forEach(r => {
        const cfg = {};
        Object.keys(r.settings).forEach(k => {
            const el = document.getElementById('ds-' + r.source + '-' + k);
            if (el) cfg[k] = k === 'enabled' ? el.checked : Number(el.value);
        });
        section[r.source] = cfg;
    });
    return Object.keys(section).length ? section : null;
}

async function testDataSourceKey(source) {
    const msgId = 'data-source-key-' + source + '-msg';
    _dsShowMessage(msgId, 'info', 'Testing...');
    try {
        const res = await stepUpFetch('/api/data-sources/' + encodeURIComponent(source) + '/test-key', { method: 'POST' });
        _dsShowMessage(msgId, res.ok ? 'success' : 'error', await _dsReadMessage(res));
        await loadDataSources();
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

async function saveDataSourceKeys() {
    const failed = [];
    for (const el of document.querySelectorAll('[data-ds-key-input]')) {
        const source = el.dataset.dsKeyInput;
        const id = 'data-source-key-' + source;
        if (secretValue(id) === '' && !secretClear(id)) continue;
        const msgId = id + '-msg';
        _dsShowMessage(msgId, 'info', 'Saving...');
        try {
            const res = await stepUpFetch('/api/data-sources/' + encodeURIComponent(source) + '/api-key', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ api_key: secretValue(id), clear: secretClear(id) }),
            });
            const text = await _dsReadMessage(res);
            _dsShowMessage(msgId, res.ok ? 'success' : 'error', text);
            if (res.ok) markSecretSaved(id); else failed.push(source + ': ' + text);
        } catch (e) {
            _dsShowMessage(msgId, 'error', 'Request failed.');
            failed.push(source + ': request failed.');
        }
    }
    await loadDataSources();
    return failed.length ? { ok: false, message: failed.join('; ') } : { ok: true };
}

async function saveYahooSignIn() {
    const ids = ['yahoo-cookie-t', 'yahoo-cookie-y'];
    const clear = ids.some(secretClear);
    if (!clear && ids.every(id => secretValue(id) === '')) return { ok: true };
    _dsShowMessage('yahoo-sign-in-msg', 'info', 'Saving...');
    try {
        const res = await stepUpFetch('/api/data-sources/yahoo-sign-in', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ cookie_t: clear ? '' : secretValue(ids[0]), cookie_y: clear ? '' : secretValue(ids[1]), clear }),
        });
        const text = await _dsReadMessage(res);
        _dsShowMessage('yahoo-sign-in-msg', res.ok ? 'success' : 'error', text);
        if (!res.ok) return { ok: false, message: text };
        ids.forEach(markSecretSaved);
    } catch (e) {
        _dsShowMessage('yahoo-sign-in-msg', 'error', 'Request failed.');
        return { ok: false, message: 'Yahoo sign-in: request failed.' };
    }
    await loadDataSources();
    return { ok: true };
}

async function testYahooSignIn() {
    _dsShowMessage('yahoo-sign-in-msg', 'info', 'Testing...');
    try {
        const res = await stepUpFetch('/api/data-sources/yahoo-sign-in/test', { method: 'POST' });
        _dsShowMessage('yahoo-sign-in-msg', res.ok ? 'success' : 'error', await _dsReadMessage(res));
        await loadDataSources();
    } catch (e) {
        _dsShowMessage('yahoo-sign-in-msg', 'error', 'Request failed.');
    }
}

registerSaveGroup('yahoo-sign-in', 'Yahoo sign-in', saveYahooSignIn);
registerSaveGroup('data-source-keys', 'Data Sources API keys', saveDataSourceKeys);

async function runDataSourceCollector() {
    const msgId = 'data-source-collector-msg';
    try {
        const job = await postJobTrigger('/api/data-sources/collector/run');
        _dsShowMessage(msgId, job.ok ? 'success' : 'error', job.message || (job.ok ? 'Started.' : 'The server did not start the job.'));
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

async function runWeeklyUsFundamentals() {
    const msgId = 'weekly-us-fundamentals-msg';
    try {
        const job = await postJobTrigger('/api/data-sources/weekly-fundamentals/run');
        _dsShowMessage(msgId, job.ok ? 'success' : 'error', job.message || (job.ok ? 'Started.' : 'The server did not start the job.'));
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

async function runDataSourceCheck() {
    const msgId = 'data-source-check-msg';
    try {
        const job = await postJobTrigger('/api/data-sources/check/run');
        _dsShowMessage(msgId, job.ok ? 'success' : 'error', job.message || (job.ok ? 'Started.' : 'The server did not start the job.'));
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('data-sources-usage-select');
    if (select) select.addEventListener('change', loadDataSourceUsage);
    const usage = document.getElementById('data-sources-usage-container');
    if (usage) {
        usage.addEventListener('click', event => {
            const tr = event.target.closest('tr[data-ds-date]');
            if (!tr) return;
            window.open('/data-sources/usage?source=' + encodeURIComponent(tr.dataset.dsSource) + '&date=' + encodeURIComponent(tr.dataset.dsDate), '_blank');
        });
    }
    const signInTest = document.getElementById('yahoo-sign-in-test');
    if (signInTest) signInTest.addEventListener('click', testYahooSignIn);
    document.querySelectorAll('[data-ds-test-key]').forEach(btn => {
        btn.addEventListener('click', () => testDataSourceKey(btn.dataset.dsTestKey));
    });
    const collectorRun = document.getElementById('data-source-collector-run');
    if (collectorRun) collectorRun.addEventListener('click', runDataSourceCollector);
    const sweepRun = document.getElementById('weekly-us-fundamentals-run');
    if (sweepRun) sweepRun.addEventListener('click', runWeeklyUsFundamentals);
    const checkRun = document.getElementById('data-source-check-run');
    if (checkRun) checkRun.addEventListener('click', runDataSourceCheck);
    const checkAfter = document.getElementById('DATA_SOURCE_CHECK_AFTER_COLLECTOR');
    if (checkAfter) checkAfter.addEventListener('change', () => {
        document.getElementById('DATA_SOURCE_CHECK_TIME_GROUP').classList.toggle('d-none', checkAfter.checked);
    });
});
