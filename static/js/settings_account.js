async function triggerGhostfolioSync() {
    const btn = document.getElementById('syncBtn');
    btn.innerText = "Syncing JSON..."; btn.disabled = true;
    try {
        const job = await postJobTrigger('/api/sync-ghostfolio');
        alert(job.ok ? "Sync initiated in the background! Wait a few moments, then hit 'Force Update Analysis'." : (job.message || "The server did not start the job."));
    } catch (e) { }
    setTimeout(() => { btn.innerText = "⬇️ Sync Ghostfolio Data"; btn.disabled = false; }, 5000);
}

function showGeneratedSecret(id, value) {
    document.getElementById(id).value = value;
    document.getElementById(id + '_once').classList.remove('d-none');
    const state = document.getElementById(id + '_state');
    state.textContent = 'Set. The new value is shown below, once.';
    state.classList.replace('text-warning', 'text-success');
}

function copyGeneratedSecret(id, btn) {
    const input = document.getElementById(id);
    if (!navigator.clipboard) {
        input.select();
        return;
    }
    navigator.clipboard.writeText(input.value).then(() => {
        const orig = btn.innerText;
        btn.innerText = 'Copied!';
        setTimeout(() => { btn.innerText = orig; }, 1500);
    }).catch(() => input.select());
}

async function generateApiKey() {
    if (!confirm('Generate a new API key? The current key will stop working immediately.')) return;
    setStatus('ua-apikey-msg', 'info', 'Generating…');
    const res = await stepUpFetch('/api/generate-api-key', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        showGeneratedSecret('ua_api_key', data.api_key);
        setStatus('ua-apikey-msg', 'success', 'New API key generated and saved. Copy it now — it will not be shown again.');
    } else {
        setStatus('ua-apikey-msg', 'error', data.detail || 'Failed to generate key.');
    }
}

function mcpLanEnabled() {
    return document.getElementById('MCP_LAN_ENABLED').checked;
}

function applyMcpLanState() {
    const off = !mcpLanEnabled();
    document.getElementById('mcp_key_name').disabled = off;
    document.getElementById('mcp-key-create-btn').disabled = off;
    document.querySelectorAll('#mcp-keys-body button[data-key-id]').forEach(btn => { btn.disabled = off; });
}

async function toggleMcpLan(box) {
    const enabled = box.checked;
    setStatus('mcp-lan-enabled-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const res = enabled ? await stepUpFetch('/api/mcp-lan/enabled', options) : await fetch('/api/mcp-lan/enabled', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-lan-enabled-msg', 'success', enabled ? 'Local/LAN Access enabled.' : 'Local/LAN Access disabled. Requests to /mcp from your network are refused.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-lan-enabled-msg', 'error', data.detail || 'Failed to save.');
    }
    applyMcpLanState();
}

async function toggleMcpSwitch(box, url, msgId, onText, offText) {
    const enabled = box.checked;
    setStatus(msgId, 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus(msgId, 'success', enabled ? onText : offText);
    } else {
        box.checked = !enabled;
        setStatus(msgId, 'error', typeof data.detail === 'string' ? data.detail : 'Failed to save.');
    }
}

function toggleMcpWrites(box) {
    return toggleMcpSwitch(box, '/api/mcp-writes/enabled', 'mcp-writes-enabled-msg',
        'MCP Write Access enabled. Keys and apps with their Changes box ticked can now change the Watchlist and Position Targets when you ask.',
        'MCP Write Access disabled. MCP connections can no longer change the Watchlist or Position Targets.');
}

function toggleMcpDipRadar(box) {
    return toggleMcpSwitch(box, '/api/mcp-dip-radar/enabled', 'mcp-dip-radar-enabled-msg',
        'MCP connections may now start, extend and stop Dip Radar monitors through keys and apps with their Changes box ticked.',
        'MCP connections can no longer start or change Dip Radar monitors.');
}

function toggleMcpTalk(box) {
    return toggleMcpSwitch(box, '/api/mcp-talk/enabled', 'mcp-talk-enabled-msg',
        'MCP connections with their Talk box ticked may now send messages to Nextcloud Talk when you ask.',
        'MCP connections can no longer send Talk messages.');
}

async function saveMcpTalkLimit() {
    const input = document.getElementById('mcp-talk-per-hour');
    const value = Number(input.value);
    if (input.value === '' || !Number.isInteger(value) || value < Number(input.min) || value > Number(input.max)) {
        const message = 'Enter a whole number from ' + input.min + ' to ' + input.max + '.';
        setStatus('mcp-talk-limit-msg', 'error', message);
        return { ok: false, message };
    }
    setStatus('mcp-talk-limit-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ messages_per_hour: value }) };
    let res;
    try {
        res = await stepUpFetch('/api/mcp-talk/limit', options);
    } catch (e) {
        setStatus('mcp-talk-limit-msg', 'error', 'Failed to save: the dashboard did not answer.');
        return { ok: false, message: 'the dashboard did not answer.' };
    }
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-talk-limit-msg', 'success', 'Limit saved. It applies to the next message.');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save.';
    setStatus('mcp-talk-limit-msg', 'error', message);
    return { ok: false, message };
}

function toggleMcpResearch(box) {
    return toggleMcpSwitch(box, '/api/mcp-research/enabled', 'mcp-research-enabled-msg',
        'MCP connections with their Research box ticked may now research tickers when you ask.',
        'MCP connections can no longer research tickers.');
}

async function saveMcpResearchLimits() {
    const limits = {};
    for (const input of document.querySelectorAll('[data-research-limit-key]')) {
        limits[input.dataset.researchLimitKey] = input.value === '' ? null : Number(input.value);
    }
    setStatus('mcp-research-limits-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(limits) };
    let res;
    try {
        res = await stepUpFetch('/api/mcp-research/limits', options);
    } catch (e) {
        setStatus('mcp-research-limits-msg', 'error', 'Failed to save: the dashboard did not answer.');
        return { ok: false, message: 'the dashboard did not answer.' };
    }
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-research-limits-msg', 'success', 'Limits saved. They apply to the next research call.');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save: check that every limit is a whole number in range.';
    setStatus('mcp-research-limits-msg', 'error', message);
    return { ok: false, message };
}

async function loadMcpResearchUsage() {
    const line = document.getElementById('mcp-research-usage');
    if (!line) return;
    const res = await fetch('/api/mcp-research/usage');
    if (!res.ok) return;
    const data = await res.json();
    line.textContent = 'Today: ' + data.today + ' tickers · last hour: ' + data.last_hour;
}

async function loadDashMenu() {
    const box = document.getElementById('dash_menu_text');
    if (!box) return;
    setStatus('dash-menu-load-msg', 'info', 'Loading…');
    let data;
    try {
        const res = await fetch('/api/mcp-dash-menu');
        if (!res.ok) throw new Error('bad status');
        data = await res.json();
    } catch (e) {
        setStatus('dash-menu-load-msg', 'error', 'Could not load the Dash Menu.');
        return;
    }
    document.getElementById('dash-menu-load-msg').replaceChildren();
    box.value = data.text || '';
    const list = document.getElementById('dash-menu-playbooks');
    list.replaceChildren();
    for (const pb of data.playbooks || []) {
        const li = document.createElement('li');
        const name = document.createElement('code');
        name.textContent = pb.name;
        li.appendChild(name);
        li.appendChild(document.createTextNode(' (' + pb.kind + ') ' + pb.title));
        list.appendChild(li);
    }
}

async function saveDashMenu() {
    const text = document.getElementById('dash_menu_text').value;
    setStatus('dash-menu-save-msg', 'info', 'Saving…');
    let res;
    try {
        res = await fetch('/api/mcp-dash-menu', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }) });
    } catch (e) {
        setStatus('dash-menu-save-msg', 'error', 'Failed to save: the dashboard did not answer.');
        return { ok: false, message: 'the dashboard did not answer.' };
    }
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        document.getElementById('dash_menu_text').value = data.text || '';
        setStatus('dash-menu-save-msg', 'success', 'Menu saved. The assistant shows it the next time you say "Dash menu".');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save the menu.';
    setStatus('dash-menu-save-msg', 'error', message);
    return { ok: false, message };
}

document.addEventListener('DOMContentLoaded', () => {
    const card = document.getElementById('mcp-server-card');
    if (!card) return;
    let dashMenuLoaded = false;
    const lazyLoad = () => {
        loadMcpResearchUsage();
        if (!dashMenuLoaded) { dashMenuLoaded = true; loadDashMenu(); }
    };
    card.addEventListener('toggle', () => { if (card.open) lazyLoad(); });
    if (card.open) lazyLoad();
});

async function saveMcpWriteLimits() {
    const limits = {};
    for (const input of document.querySelectorAll('[data-limit-key]')) {
        limits[input.dataset.limitKey] = input.value === '' ? null : Number(input.value);
    }
    setStatus('mcp-write-limits-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(limits) };
    const res = await stepUpFetch('/api/mcp-writes/limits', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-write-limits-msg', 'success', 'Limits saved. They apply to the next request.');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save. Check every value is a whole number within its range.';
    setStatus('mcp-write-limits-msg', 'error', message);
    return { ok: false, message };
}

async function setMcpKeyWrites(box) {
    const enabled = box.checked;
    setStatus('mcp-key-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-keys/' + encodeURIComponent(box.dataset.keyWrites) + '/writes';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-key-msg', 'success', enabled ? 'This key may now propose Watchlist and Position Target changes.' : 'This key can no longer make changes.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to save.');
    }
}

async function setMcpKeyTalk(box) {
    const enabled = box.checked;
    setStatus('mcp-key-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-keys/' + encodeURIComponent(box.dataset.keyTalk) + '/talk';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-key-msg', 'success', enabled ? 'This key may now send Talk messages.' : 'This key can no longer send Talk messages.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to save.');
    }
}

async function setMcpKeyResearch(box) {
    const enabled = box.checked;
    setStatus('mcp-key-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-keys/' + encodeURIComponent(box.dataset.keyResearch) + '/research';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-key-msg', 'success', enabled ? 'This key may now research tickers.' : 'This key can no longer research tickers.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to save.');
    }
}

async function loadMcpKeys() {
    const body = document.getElementById('mcp-keys-body');
    const res = await fetch('/api/mcp-keys');
    if (!res.ok) {
        body.innerHTML = '<tr><td colspan="7" class="text-muted">Could not load the keys.</td></tr>';
        return;
    }
    const keys = (await res.json()).keys;
    if (!keys.length) {
        body.innerHTML = '<tr><td colspan="7" class="text-warning">No MCP keys yet — create one below.</td></tr>';
        return;
    }
    body.innerHTML = keys.map(k => `<tr><td>${escapeHtml(k.name)}</td><td>${escapeHtml(k.created_at)}</td><td>${escapeHtml(k.last_used_at || 'Never')}</td>`
        + `<td><input type="checkbox" class="form-check-input" data-key-writes="${escapeHtml(String(k.id))}" aria-label="Allow ${escapeHtml(k.name)} to propose changes"${k.write_allowed ? ' checked' : ''}></td>`
        + `<td><input type="checkbox" class="form-check-input" data-key-talk="${escapeHtml(String(k.id))}" aria-label="Allow ${escapeHtml(k.name)} to send Talk messages"${k.talk_allowed ? ' checked' : ''}></td>`
        + `<td><input type="checkbox" class="form-check-input" data-key-research="${escapeHtml(String(k.id))}" aria-label="Allow ${escapeHtml(k.name)} to research tickers"${k.research_allowed ? ' checked' : ''}></td>`
        + `<td><button type="button" class="btn btn-secondary mt-0" data-key-rename="${escapeHtml(String(k.id))}" data-key-name="${escapeHtml(k.name)}">✏️ Rename</button> `
        + `<button type="button" class="btn btn-danger mt-0" data-key-id="${escapeHtml(String(k.id))}" data-key-name="${escapeHtml(k.name)}">🗑️ Delete</button></td></tr>`).join('');
    applyMcpLanState();
}

async function createMcpKey() {
    const input = document.getElementById('mcp_key_name');
    const name = input.value.trim();
    if (!name) { setStatus('mcp-key-msg', 'error', 'Enter a name for the key.'); return; }
    setStatus('mcp-key-msg', 'info', 'Creating…');
    const res = await stepUpFetch('/api/mcp-keys', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        document.getElementById('mcp_new_key').value = data.key;
        document.getElementById('mcp_key_once').classList.remove('d-none');
        input.value = '';
        setStatus('mcp-key-msg', 'success', 'Key created. Copy it now — it will not be shown again.');
        loadMcpKeys();
    } else {
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to create the key.');
    }
}

async function renameMcpKey(id, current) {
    const name = prompt(`New name for the MCP key "${current}":`, current);
    if (name === null) return;
    if (!name.trim()) { setStatus('mcp-key-msg', 'error', 'Enter a name for the key.'); return; }
    setStatus('mcp-key-msg', 'info', 'Renaming…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: name.trim() }) };
    const res = await stepUpFetch('/api/mcp-keys/' + encodeURIComponent(id) + '/name', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-key-msg', 'success', 'Key renamed.');
        loadMcpKeys();
    } else {
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to rename the key.');
    }
}

async function deleteMcpKey(id, name) {
    if (!confirm(`Delete the MCP key "${name}"? Any client using it stops working immediately.`)) return;
    setStatus('mcp-key-msg', 'info', 'Deleting…');
    const res = await stepUpFetch('/api/mcp-keys/' + encodeURIComponent(id), { method: 'DELETE' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-key-msg', 'success', 'Key deleted.');
        loadMcpKeys();
    } else {
        setStatus('mcp-key-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to delete the key.');
    }
}

document.addEventListener('DOMContentLoaded', () => {
    const url = document.getElementById('mcp_endpoint_url');
    if (url) url.textContent = window.location.origin + '/mcp';
    const keysBody = document.getElementById('mcp-keys-body');
    if (!keysBody) return;
    keysBody.addEventListener('click', e => {
        const rename = e.target.closest('button[data-key-rename]');
        if (rename) renameMcpKey(rename.dataset.keyRename, rename.dataset.keyName);
        const btn = e.target.closest('button[data-key-id]');
        if (btn) deleteMcpKey(btn.dataset.keyId, btn.dataset.keyName);
    });
    keysBody.addEventListener('change', e => {
        if (e.target.matches('input[data-key-writes]')) setMcpKeyWrites(e.target);
        if (e.target.matches('input[data-key-talk]')) setMcpKeyTalk(e.target);
        if (e.target.matches('input[data-key-research]')) setMcpKeyResearch(e.target);
    });
    loadMcpKeys();
});

const MCP_CHANGE_STATUS_LABELS = {
    pending: 'Waiting for approval', executing: 'Running', executed: 'Done', undone: 'Undone',
    refused: 'Refused', failed: 'Failed',
};
let mcpChangesLoaded = false;

function mcpChangesCell(text) {
    const td = document.createElement('td');
    td.textContent = text == null || text === '' ? '—' : String(text);
    return td;
}

function mcpChangesMessageRow(body, text) {
    const td = document.createElement('td');
    td.colSpan = 5;
    td.className = 'text-muted';
    td.textContent = text;
    const tr = document.createElement('tr');
    tr.append(td);
    body.replaceChildren(tr);
}

function mcpChangesTime(iso) {
    if (!iso) return '';
    const d = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : iso + 'Z');
    return isNaN(d) ? iso : d.toLocaleString();
}

function renderMcpChangeConnections(connections) {
    const select = document.getElementById('mcp-changes-connection');
    const current = select.value;
    select.replaceChildren(new Option('All', ''), ...connections.map(c => new Option(c.label, c.value)));
    select.value = connections.some(c => c.value === current) ? current : '';
}

function renderMcpChanges(changes) {
    const body = document.getElementById('mcp-changes-body');
    if (!changes.length) {
        mcpChangesMessageRow(body, 'No changes match these filters.');
        return;
    }
    body.replaceChildren(...changes.map(c => {
        const tr = document.createElement('tr');
        const label = MCP_CHANGE_STATUS_LABELS[c.status] || c.status;
        const action = document.createElement('td');
        if (c.undoable) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-danger mt-0';
            btn.dataset.changeId = c.id;
            btn.dataset.changeSummary = c.summary;
            btn.textContent = '↩️ Undo';
            action.append(btn);
        }
        tr.append(mcpChangesCell(mcpChangesTime(c.created_at)), mcpChangesCell(c.connection), mcpChangesCell(c.summary),
            mcpChangesCell(c.reason ? label + ' — ' + c.reason : label), action);
        return tr;
    }));
}

async function loadMcpChanges() {
    const params = new URLSearchParams();
    document.querySelectorAll('input[data-changes-status]:checked').forEach(box => params.append('status', box.dataset.changesStatus));
    const kind = document.getElementById('mcp-changes-kind').value;
    const connection = document.getElementById('mcp-changes-connection').value;
    if (kind) params.set('kind', kind);
    if (connection) params.set('connection', connection);
    const body = document.getElementById('mcp-changes-body');
    if (!params.has('status')) {
        mcpChangesMessageRow(body, 'Tick at least one status to list changes.');
        return;
    }
    const res = await fetch('/api/mcp-writes/changes?' + params.toString());
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        mcpChangesMessageRow(body, 'Could not load the changes.');
        return;
    }
    renderMcpChangeConnections(data.connections || []);
    renderMcpChanges(data.changes || []);
    mcpChangesLoaded = true;
}

async function undoMcpChange(id, summary) {
    if (!confirm('Undo this change? ' + summary)) return;
    setStatus('mcp-changes-msg', 'info', 'Undoing…');
    const res = await fetch('/api/mcp-writes/changes/' + encodeURIComponent(id) + '/undo', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-changes-msg', 'success', data.summary ? 'Undone: ' + data.summary : 'Change undone.');
    } else {
        setStatus('mcp-changes-msg', 'error', typeof data.message === 'string' ? data.message : (typeof data.detail === 'string' ? data.detail : 'Failed to undo the change.'));
    }
    loadMcpChanges();
}

document.addEventListener('DOMContentLoaded', () => {
    const card = document.getElementById('mcp-server-card');
    const body = document.getElementById('mcp-changes-body');
    if (!card || !body) return;
    const panel = document.getElementById('mcp-write-panel');
    panel.addEventListener('change', e => {
        if (e.target.matches('input[data-changes-status], #mcp-changes-kind, #mcp-changes-connection')) loadMcpChanges();
    });
    document.getElementById('mcp-changes-refresh-btn').addEventListener('click', loadMcpChanges);
    body.addEventListener('click', e => {
        const btn = e.target.closest('button[data-change-id]');
        if (btn) undoMcpChange(btn.dataset.changeId, btn.dataset.changeSummary);
    });
    card.addEventListener('toggle', () => { if (card.open && !mcpChangesLoaded) loadMcpChanges(); });
    if (card.open) loadMcpChanges();
});

const MCP_PROBLEM_KIND_LABELS = { tool_error: 'Tool error', behind: 'Behind', missing: 'Missing', assistant_report: 'Assistant report' };
const MCP_PROBLEM_STATUS_LABELS = { open: 'Open', fixed: 'Fixed', clarified: 'Clarified', dismissed: 'Dismissed' };
let mcpProblemsLoaded = false;

function renderMcpProblemSelect(id, options, current) {
    const select = document.getElementById(id);
    select.replaceChildren(new Option('All', ''), ...options);
    select.value = options.some(o => o.value === current) ? current : '';
}

function renderMcpProblems(problems) {
    const body = document.getElementById('mcp-problems-body');
    if (!problems.length) {
        mcpProblemsMessageRow(body, 'No MCP problems recorded.');
        return;
    }
    body.replaceChildren(...problems.map(p => {
        const tr = document.createElement('tr');
        tr.append(mcpChangesCell(mcpChangesTime(p.last_seen)), mcpChangesCell(p.count > 1 ? '×' + p.count : '1'),
            mcpChangesCell(MCP_PROBLEM_KIND_LABELS[p.kind] || p.kind), mcpChangesCell(p.tool),
            mcpChangesCell(p.connection), mcpChangesCell([p.ticker, p.field].filter(Boolean).join(' · ')), mcpChangesCell(p.text),
            mcpChangesCell(MCP_PROBLEM_STATUS_LABELS[p.status] || p.status), mcpProblemStatusCell(p));
        return tr;
    }));
}

function mcpProblemStatusCell(p) {
    const select = document.createElement('select');
    select.className = 'form-control';
    select.setAttribute('aria-label', 'Status');
    for (const [value, label] of Object.entries(MCP_PROBLEM_STATUS_LABELS)) select.append(new Option(label, value));
    select.value = p.status;
    const note = document.createElement('input');
    note.type = 'text';
    note.className = 'form-control';
    note.maxLength = 500;
    note.placeholder = 'Resolution note';
    note.setAttribute('aria-label', 'Resolution note');
    note.value = p.resolution || '';
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'btn btn-primary mt-0';
    save.textContent = 'Apply';
    save.addEventListener('click', () => saveMcpProblemStatus(p.id, select.value, note.value, save));
    const td = document.createElement('td');
    td.className = 'mcp-problem-status-cell';
    td.append(select, note, save);
    return td;
}

async function saveMcpProblemStatus(id, status, resolution, button) {
    button.disabled = true;
    setStatus('mcp-problems-msg', 'info', 'Saving…');
    try {
        const res = await fetch('/api/mcp-problems/' + encodeURIComponent(id) + '/status', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status, resolution: resolution.trim() || null }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            setStatus('mcp-problems-msg', 'error', typeof data.detail === 'string' ? data.detail : 'Failed to save the status.');
            return;
        }
        setStatus('mcp-problems-msg', 'success', 'Status saved.');
        await loadMcpProblems();
    } catch (_) {
        setStatus('mcp-problems-msg', 'error', 'Failed to save the status.');
    } finally {
        button.disabled = false;
    }
}

async function saveMcpReportLimit() {
    const input = document.getElementById('mcp-reports-per-hour');
    const value = Number(input.value);
    if (input.value === '' || !Number.isInteger(value) || value < Number(input.min) || value > Number(input.max)) {
        const message = 'Enter a whole number from ' + input.min + ' to ' + input.max + '.';
        setStatus('mcp-reports-limit-msg', 'error', message);
        return { ok: false, message };
    }
    setStatus('mcp-reports-limit-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reports_per_hour: value }) };
    let res;
    try {
        res = await stepUpFetch('/api/mcp-problems/report-limit', options);
    } catch (e) {
        setStatus('mcp-reports-limit-msg', 'error', 'Failed to save: the dashboard did not answer.');
        return { ok: false, message: 'the dashboard did not answer.' };
    }
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-reports-limit-msg', 'success', 'Limit saved. It applies to the next report.');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save.';
    setStatus('mcp-reports-limit-msg', 'error', message);
    return { ok: false, message };
}

function mcpProblemsMessageRow(body, text) {
    const td = document.createElement('td');
    td.colSpan = 9;
    td.className = 'text-muted';
    td.textContent = text;
    const tr = document.createElement('tr');
    tr.append(td);
    body.replaceChildren(tr);
}

async function loadMcpProblems() {
    const params = new URLSearchParams({ limit: '50' });
    document.querySelectorAll('input[data-problems-kind]:checked').forEach(box => params.append('kind', box.dataset.problemsKind));
    document.querySelectorAll('input[data-problems-status]:checked').forEach(box => params.append('status', box.dataset.problemsStatus));
    const tool = document.getElementById('mcp-problems-tool').value;
    const connection = document.getElementById('mcp-problems-connection').value;
    if (tool) params.set('tool', tool);
    if (connection) params.set('connection', connection);
    const body = document.getElementById('mcp-problems-body');
    if (!params.has('kind')) {
        mcpProblemsMessageRow(body, 'Tick at least one kind to list problems.');
        return;
    }
    if (!params.has('status')) {
        mcpProblemsMessageRow(body, 'Tick at least one status to list problems.');
        return;
    }
    let res;
    let data;
    try {
        res = await fetch('/api/mcp-problems?' + params.toString());
        data = await res.json().catch(() => ({}));
    } catch (_) {
        mcpProblemsMessageRow(body, 'Could not load the problems.');
        return;
    }
    if (!res.ok) {
        mcpProblemsMessageRow(body, 'Could not load the problems.');
        return;
    }
    renderMcpProblemSelect('mcp-problems-tool', (data.tools || []).map(t => new Option(t, t)), tool);
    renderMcpProblemSelect('mcp-problems-connection', (data.connections || []).map(c => new Option(c.label, c.value)), connection);
    if (Number.isInteger(data.reports_per_hour)) document.getElementById('mcp-reports-per-hour').value = data.reports_per_hour;
    renderMcpProblems(data.problems || []);
    mcpProblemsLoaded = true;
}

document.addEventListener('DOMContentLoaded', () => {
    const card = document.getElementById('mcp-server-card');
    const body = document.getElementById('mcp-problems-body');
    if (!card || !body) return;
    const panel = document.getElementById('mcp-write-panel');
    panel.addEventListener('change', e => {
        if (e.target.matches('input[data-problems-kind], input[data-problems-status], #mcp-problems-tool, #mcp-problems-connection')) loadMcpProblems();
    });
    document.getElementById('mcp-problems-refresh-btn').addEventListener('click', loadMcpProblems);
    card.addEventListener('toggle', () => { if (card.open && !mcpProblemsLoaded) loadMcpProblems(); });
    if (card.open) loadMcpProblems();
});

function updatePolicyCharCount() {
    document.getElementById('policy-char-count').textContent = document.getElementById('investment_policy_text').value.length;
}

async function loadInvestmentPolicy() {
    const box = document.getElementById('investment_policy_text');
    setStatus('policy-load-msg', 'info', 'Loading…');
    const res = await fetch('/api/investment-policy');
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        setStatus('policy-load-msg', 'error', 'Could not load the policy.');
        return;
    }
    box.value = data.text;
    clearSaveGroup('investment-policy');
    updatePolicyCharCount();
    document.getElementById('policy-save-msg').textContent = '';
    const loadMsg = document.getElementById('policy-load-msg');
    if (data.load_error) {
        setStatus('policy-load-msg', 'warning', data.load_error + ' Saving replaces it.');
    } else if (!data.configured) {
        setStatus('policy-load-msg', 'warning', 'No policy saved yet. The text below is the suggested template: replace the placeholders with your own rules before saving, or the assistant will read them as yours.');
    } else {
        loadMsg.textContent = '';
        loadMsg.className = '';
    }
}

async function saveInvestmentPolicy() {
    const text = document.getElementById('investment_policy_text').value;
    setStatus('policy-save-msg', 'info', 'Saving…');
    const res = await fetch('/api/investment-policy', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }) });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        await loadInvestmentPolicy();
        setStatus('policy-save-msg', 'success', data.configured ? 'Policy saved. The assistant reads it on its next request.' : 'The policy is empty, so the assistant is told it is not configured.');
        return { ok: true };
    }
    const message = typeof data.detail === 'string' ? data.detail : 'Failed to save the policy. Check that it is within the character limit.';
    setStatus('policy-save-msg', 'error', message);
    return { ok: false, message };
}

document.addEventListener('DOMContentLoaded', () => {
    const box = document.getElementById('investment_policy_text');
    if (!box) return;
    box.addEventListener('input', updatePolicyCharCount);
    loadInvestmentPolicy();
});

async function generateEmbedToken() {
    if (!confirm('Generate a new embed token? The current token will stop working immediately.')) return;
    setStatus('ua-embedtoken-msg', 'info', 'Generating…');
    const res = await stepUpFetch('/api/generate-embed-token', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        showGeneratedSecret('ua_embed_token', data.embed_token);
        setStatus('ua-embedtoken-msg', 'success', 'New embed token generated and saved. Copy it now — it will not be shown again.');
    } else {
        setStatus('ua-embedtoken-msg', 'error', data.detail || 'Failed to generate token.');
    }
}

async function changePassword() {
    const current = document.getElementById('ua_current_password').value;
    const newPw   = document.getElementById('ua_new_password').value;
    const confirm = document.getElementById('ua_confirm_password').value;
    setStatus('ua-pw-msg', 'info', 'Updating…');
    const res = await fetch('/api/change-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ current_password: current, new_password: newPw, confirm_password: confirm }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('ua-pw-msg', 'success', 'Password updated successfully.');
        document.getElementById('ua_current_password').value = '';
        document.getElementById('ua_new_password').value = '';
        document.getElementById('ua_confirm_password').value = '';
    } else {
        setStatus('ua-pw-msg', 'error', data.detail || 'Failed to update password.');
    }
}

async function discoverGhostfolioAccounts() {
    const btn = document.querySelector('button[onclick="discoverGhostfolioAccounts()"]');
    if (!secretIsSet('API_TOKEN')) {
        alert("Please enter your Ghostfolio URL and API Token before running discovery; they are saved first.");
        return;
    }
    btn.disabled = true;
    btn.innerText = "Querying Ghostfolio API...";
    document.getElementById('discovery-status-msg').innerText = "";
    try {
        if (!(await saveSettings(true))) {
            setStatus('discovery-status-msg', 'error', 'Settings could not be saved, so discovery was not run. Use the Save button to see why.');
            btn.disabled = false;
            btn.innerText = "🔍 Discover Accounts on Server";
            return;
        }
        const response = await fetch('/api/ghostfolio/discover', { method: 'POST' });
        const result = await response.json();
        if (response.ok) {
            setStatus('discovery-status-msg', 'success', result.message);
            setTimeout(() => { window.location.reload(); }, 1500);
        } else {
            setStatus('discovery-status-msg', 'error', result.message);
            btn.disabled = false;
            btn.innerText = "🔍 Discover Accounts on Server";
        }
    } catch (error) {
        setStatus('discovery-status-msg', 'error', "Network Error.");
        btn.disabled = false;
        btn.innerText = "🔍 Discover Accounts on Server";
    }
}

function toggleGhostfolioFields() {
    const enabled = document.getElementById('GHOSTFOLIO_ENABLED').checked;
    document.getElementById('ghostfolio-fields-group').classList.toggle('d-none', !enabled);
}

async function sendTestEmail() {
    const btn = document.querySelector('button[onclick="sendTestEmail()"]');
    btn.disabled = true;
    btn.innerText = '⏳ Sending…';
    setStatus('smtp-status-msg', 'info', 'Sending test email…');
    try {
        const res = await stepUpFetch('/api/send-test-email', {
            method: 'POST',
        });
        const data = await res.json().catch(() => ({}));
        setStatus('smtp-status-msg', res.ok ? 'success' : 'error', res.ok ? data.message : (data.detail || 'Send failed.'));
    } catch (e) {
        setStatus('smtp-status-msg', 'error', 'Network error while sending.');
    } finally {
        btn.disabled = false;
        btn.innerText = '🧪 Send Test Email';
    }
}

async function saveGhostfolioSettings() {
    setStatus('ghostfolio-creds-msg', 'info', 'Saving…');
    try {
        const res = await stepUpFetch('/api/save-ghostfolio-settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                GHOSTFOLIO_URL: document.getElementById('GHOSTFOLIO_URL').value.trim(),
                GHOSTFOLIO_TOKEN: secretValue('API_TOKEN').trim(),
                CLEAR_GHOSTFOLIO_TOKEN: secretClear('API_TOKEN'),
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            markSecretSaved('API_TOKEN');
            setStatus('ghostfolio-creds-msg', 'success', 'Ghostfolio credentials saved.');
            return { ok: true };
        }
        const message = data.detail || 'Failed to save.';
        setStatus('ghostfolio-creds-msg', 'error', message);
        return { ok: false, message };
    } catch (e) {
        setStatus('ghostfolio-creds-msg', 'error', 'Network error while saving.');
        return { ok: false, message: 'network error while saving.' };
    }
}

async function saveNextcloudSettings() {
    setStatus('nc-status-msg', 'info', 'Saving…');
    const payload = {
        NEXTCLOUD_URL: document.getElementById('NEXTCLOUD_URL').value.trim(),
        BOT_USERNAME: document.getElementById('BOT_USERNAME').value.trim(),
        APP_PASSWORD: secretValue('APP_PASSWORD'),
        CLEAR_APP_PASSWORD: secretClear('APP_PASSWORD'),
        CONVERSATION_TOKEN: secretValue('CONVERSATION_TOKEN').trim(),
        CLEAR_CONVERSATION_TOKEN: secretClear('CONVERSATION_TOKEN'),
        MCP_BOT_USERNAME: document.getElementById('MCP_BOT_USERNAME').value.trim(),
        MCP_APP_PASSWORD: secretValue('MCP_APP_PASSWORD'),
        CLEAR_MCP_APP_PASSWORD: secretClear('MCP_APP_PASSWORD'),
        MCP_CONVERSATION_TOKEN: secretValue('MCP_CONVERSATION_TOKEN').trim(),
        CLEAR_MCP_CONVERSATION_TOKEN: secretClear('MCP_CONVERSATION_TOKEN'),
    };
    try {
        const res = await stepUpFetch('/api/save-nextcloud-settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            markSecretSaved('APP_PASSWORD');
            markSecretSaved('CONVERSATION_TOKEN');
            markSecretSaved('MCP_APP_PASSWORD');
            markSecretSaved('MCP_CONVERSATION_TOKEN');
            setStatus('nc-status-msg', 'success', 'Nextcloud settings saved to .env.');
            return { ok: true };
        }
        const message = data.detail || 'Failed to save.';
        setStatus('nc-status-msg', 'error', message);
        return { ok: false, message };
    } catch (e) {
        setStatus('nc-status-msg', 'error', 'Network error while saving.');
        return { ok: false, message: 'network error while saving.' };
    }
}

async function testNextcloudMessage(sender) {
    const isMcp = sender === 'mcp';
    const label = isMcp ? '🧪 Send MCP Bot Test Message' : '🧪 Send Test Message';
    const btn = document.querySelector(isMcp
        ? 'button[onclick="testNextcloudMessage(\'mcp\')"]'
        : 'button[onclick="testNextcloudMessage()"]');
    btn.disabled = true;
    btn.innerText = '⏳ Sending…';
    setStatus('nc-status-msg', 'info', 'Sending test message…');
    try {
        const res = await stepUpFetch('/api/test-nextcloud-message', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sender: isMcp ? 'mcp' : 'notification' }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            setStatus('nc-status-msg', 'success', data.message || 'Test message sent successfully.');
        } else {
            setStatus('nc-status-msg', 'error', data.message || 'Send failed.');
        }
    } catch (e) {
        setStatus('nc-status-msg', 'error', 'Network error while sending test.');
    } finally {
        btn.disabled = false;
        btn.innerText = label;
    }
}

async function saveAccountEmail() {
    setStatus('ua-email-msg', 'info', 'Saving…');
    try {
        const res = await stepUpFetch('/api/save-account-email', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email: document.getElementById('ua_account_email').value }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            setStatus('ua-email-msg', 'success', 'Email saved.');
            return { ok: true };
        }
        const message = data.detail || 'Failed to save email.';
        setStatus('ua-email-msg', 'error', message);
        return { ok: false, message };
    } catch (e) {
        setStatus('ua-email-msg', 'error', 'Network error while saving.');
        return { ok: false, message: 'network error while saving.' };
    }
}

async function changeUsername() {
    const btn = document.querySelector('button[onclick="changeUsername()"]');
    btn.disabled = true;
    btn.innerText = '⏳ Saving…';
    setStatus('ua-username-msg', 'info', 'Updating…');
    try {
        const res = await stepUpFetch('/api/change-username', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ new_username: document.getElementById('ua_new_username').value }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            const newName = document.getElementById('ua_new_username').value.trim();
            document.getElementById('ua-username-display').innerText = newName;
            document.getElementById('ua_new_username').value = '';
            setStatus('ua-username-msg', 'success', 'Username updated.');
        } else {
            setStatus('ua-username-msg', 'error', data.detail || 'Failed to update username.');
        }
    } catch (e) {
        setStatus('ua-username-msg', 'error', 'Network error while saving.');
    } finally {
        btn.disabled = false;
        btn.innerText = '👤 Update Username';
    }
}

async function rotateAppSecret() {
    if (!confirm('Rotating the app secret will log out ALL active sessions immediately. Continue?')) return;
    const btn = document.querySelector('button[onclick="rotateAppSecret()"]');
    btn.disabled = true;
    btn.innerText = '⏳ Rotating…';
    setStatus('ua-secret-msg', 'info', 'Rotating…');
    try {
        const res = await stepUpFetch('/api/rotate-app-secret', {
            method: 'POST',
        });
        const data = await res.json().catch(() => ({}));
        setStatus('ua-secret-msg', res.ok ? 'success' : 'error',
            res.ok ? 'App secret rotated. All sessions have been invalidated.' : (data.detail || 'Failed to rotate.'));
    } catch (e) {
        setStatus('ua-secret-msg', 'error', 'Network error while rotating.');
    } finally {
        btn.disabled = false;
        btn.innerText = '🔄 Rotate App Secret';
    }
}

async function logoutEverywhere() {
    if (!confirm('This signs out every browser and device, including this one. Continue?')) return;
    const btn = document.querySelector('button[onclick="logoutEverywhere()"]');
    btn.disabled = true;
    setStatus('ua-logout-all-msg', 'info', 'Signing out…');
    try {
        const res = await stepUpFetch('/api/logout-everywhere', { method: 'POST' });
        if (res.ok) {
            window.location.href = '/login';
            return;
        }
        const data = await res.json().catch(() => ({}));
        setStatus('ua-logout-all-msg', 'error', data.detail || 'Failed to sign out everywhere.');
    } catch (e) {
        setStatus('ua-logout-all-msg', 'error', 'Network error while signing out.');
    }
    btn.disabled = false;
}

registerSaveGroup('nextcloud', 'Nextcloud Talk Webhooks', saveNextcloudSettings);
registerSaveGroup('ghostfolio', 'Ghostfolio credentials', saveGhostfolioSettings);
registerSaveGroup('account-email', 'Account Email', saveAccountEmail);
registerSaveGroup('mcp-talk-limit', 'MCP Talk message limit', saveMcpTalkLimit);
registerSaveGroup('mcp-write-limits', 'MCP Write Access limits', saveMcpWriteLimits);
registerSaveGroup('mcp-report-limit', 'MCP assistant report limit', saveMcpReportLimit);
registerSaveGroup('mcp-research-limits', 'MCP Research limits', saveMcpResearchLimits);
registerSaveGroup('dash-menu', 'Dash Menu', saveDashMenu);
registerSaveGroup('investment-policy', 'MCP Investment Policy', saveInvestmentPolicy);
