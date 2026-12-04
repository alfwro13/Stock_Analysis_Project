const MCP_REMOTE_POLL_MS = 3000;
let mcpRemoteTimer = null;
let mcpRemoteHasClient = false;
let mcpTokenLifeDefault = 900;

function mcpRemoteCell(text) {
    const td = document.createElement('td');
    td.textContent = text == null || text === '' ? '—' : String(text);
    return td;
}

function mcpRemoteMessageRow(body, text, cssClass) {
    const td = document.createElement('td');
    td.colSpan = body.closest('table').tHead.rows[0].cells.length;
    td.className = cssClass;
    td.textContent = text;
    const tr = document.createElement('tr');
    tr.append(td);
    body.replaceChildren(tr);
}

function mcpRemoteErrorText(data, fallback) {
    if (typeof data.detail === 'string') return data.detail;
    if (Array.isArray(data.detail)) return data.detail.map(d => d.msg).join('; ');
    return data.message || fallback;
}

function renderMcpRemoteRequests(requests, pairingOpen) {
    const body = document.getElementById('mcp-remote-requests-body');
    if (!requests.length) {
        mcpRemoteMessageRow(body, pairingOpen ? 'No connection requests yet.' : 'No connection requests. Open a pairing window first.', 'text-muted');
        return;
    }
    body.replaceChildren(...requests.map(r => {
        const tr = document.createElement('tr');
        const code = mcpRemoteCell(r.code);
        code.className = 'font-monospace';
        const agent = mcpRemoteCell(r.user_agent);
        agent.className = 'text-break';
        const actions = document.createElement('td');
        const approve = document.createElement('button');
        approve.type = 'button';
        approve.className = 'btn btn-primary mt-0';
        approve.dataset.action = 'approve';
        approve.dataset.requestId = r.id;
        approve.textContent = '✅ Approve';
        const deny = document.createElement('button');
        deny.type = 'button';
        deny.className = 'btn btn-danger mt-0';
        deny.dataset.action = 'deny';
        deny.dataset.requestId = r.id;
        deny.textContent = '🚫 Deny';
        actions.append(approve, ' ', deny);
        tr.append(code, mcpRemoteCell(r.requested_display), mcpRemoteCell(r.address), agent, actions);
        return tr;
    }));
}

function renderMcpRemoteApps(apps) {
    const body = document.getElementById('mcp-remote-apps-body');
    if (!apps.length) {
        mcpRemoteMessageRow(body, 'No connected apps.', 'text-muted');
        return;
    }
    body.replaceChildren(...apps.map(a => {
        const tr = document.createElement('tr');
        const actions = document.createElement('td');
        const rename = document.createElement('button');
        rename.type = 'button';
        rename.className = 'btn btn-secondary mt-0';
        rename.dataset.grantRename = a.id;
        rename.dataset.grantName = a.name || '';
        rename.textContent = '✏️ Rename';
        const revoke = document.createElement('button');
        revoke.type = 'button';
        revoke.className = 'btn btn-danger mt-0';
        revoke.dataset.grantId = a.id;
        revoke.textContent = '⛔ Revoke';
        actions.append(rename, ' ', revoke);
        const changes = document.createElement('td');
        const writes = document.createElement('input');
        writes.type = 'checkbox';
        writes.className = 'form-check-input';
        writes.checked = !!a.write_allowed;
        writes.dataset.grantWrites = a.id;
        writes.setAttribute('aria-label', 'Allow app #' + a.id + ' to propose changes');
        changes.append(writes);
        const talkCell = document.createElement('td');
        const talk = document.createElement('input');
        talk.type = 'checkbox';
        talk.className = 'form-check-input';
        talk.checked = !!a.talk_allowed;
        talk.dataset.grantTalk = a.id;
        talk.setAttribute('aria-label', 'Allow app #' + a.id + ' to send Talk messages');
        talkCell.append(talk);
        const researchCell = document.createElement('td');
        const research = document.createElement('input');
        research.type = 'checkbox';
        research.className = 'form-check-input';
        research.checked = !!a.research_allowed;
        research.dataset.grantResearch = a.id;
        research.setAttribute('aria-label', 'Allow app #' + a.id + ' to research tickers');
        researchCell.append(research);
        tr.append(mcpRemoteCell('#' + a.id), mcpRemoteCell(a.name), mcpRemoteCell(a.client_id), mcpRemoteCell(a.connected_display), mcpRemoteCell(a.expires_display),
            mcpRemoteCell(a.last_used_display || 'Never'), mcpRemoteCell(a.last_address), changes, talkCell, researchCell, actions);
        return tr;
    }));
}

function renderMcpRemoteActivity(events) {
    const body = document.getElementById('mcp-remote-activity-body');
    if (!events.length) {
        mcpRemoteMessageRow(body, 'No activity yet.', 'text-muted');
        return;
    }
    body.replaceChildren(...events.map(e => {
        const tr = document.createElement('tr');
        const request = [e.method, e.name].filter(Boolean).join(' ');
        const status = mcpRemoteCell(e.status_code || '—');
        if (e.status_code >= 400) status.className = 'text-danger';
        tr.append(mcpRemoteCell(e.time_display), mcpRemoteCell(e.credential), mcpRemoteCell(e.address), mcpRemoteCell(request), status);
        return tr;
    }));
}

function renderMcpRemoteAddressCheck(trust, last) {
    const proxy = document.getElementById('mcp_remote_proxy_trust');
    const texts = {
        unset: ['FORWARDED_ALLOW_IPS is not set: only a reverse proxy on this machine is trusted. Right only if the proxy runs on the same machine as the app.', 'text-warning'],
        loopback: ['FORWARDED_ALLOW_IPS trusts only this machine (' + trust.value + '). Right only if the reverse proxy runs on the same machine as the app.', 'text-warning'],
        wildcard: ['FORWARDED_ALLOW_IPS is "*": any host that can reach the app could forge a client address. Set it to the reverse proxy\'s address and restart the service.', 'text-danger'],
        list: ['FORWARDED_ALLOW_IPS trusts: ' + trust.value + '.', 'text-muted'],
    };
    const [text, cssClass] = texts[trust.state];
    proxy.textContent = text;
    proxy.className = cssClass;
    const peer = document.getElementById('mcp_remote_last_peer');
    if (!last) {
        peer.textContent = 'No request has reached the public host since the service started.';
        peer.className = 'text-muted';
        return;
    }
    peer.textContent = 'Last request on the public host: ' + last.address + ' at ' + last.at_display + '. ' + (last.proxy_like
        ? 'This is a private address: the reverse proxy is probably not trusted in FORWARDED_ALLOW_IPS, so every caller shares it.'
        : 'Confirm it is the address you sent the test request from.');
    peer.className = last.proxy_like ? 'text-warning' : 'text-muted';
}

function mcpLifeLabel(seconds) {
    if (seconds < 3600) return (seconds / 60) + ' minutes';
    const hours = seconds / 3600;
    return hours + (hours === 1 ? ' hour' : ' hours');
}

function renderMcpTokenLife(life) {
    mcpTokenLifeDefault = life.default_seconds;
    const lifeSelect = document.getElementById('mcp_token_life');
    if (!lifeSelect.options.length) lifeSelect.replaceChildren(...life.choices.map(s => new Option(mcpLifeLabel(s), s)));
    if (lifeSelect.dataset.edited !== '1') lifeSelect.value = String(life.seconds);
    document.getElementById('mcp_token_life_state').textContent = 'Tokens are issued for ' + mcpLifeLabel(life.seconds) + '.';
    const boosted = !!life.boost_until_display;
    const needless = life.seconds >= life.boost_seconds;
    document.getElementById('mcp-token-boost-btn').disabled = needless;
    const state = document.getElementById('mcp_token_boost_state');
    state.textContent = boosted
        ? 'Active until ' + life.boost_until_display + ': tokens issued before then last ' + mcpLifeLabel(life.boost_seconds) + ', then ' + mcpLifeLabel(life.seconds) + ' again.'
        : needless ? 'Not needed: the saved life is already ' + mcpLifeLabel(life.boost_seconds) + ' or longer.' : 'Not active.';
    state.className = boosted ? 'text-warning' : 'text-muted-small';
}

function renderMcpRemote(data) {
    renderMcpTokenLife(data.token_life);
    document.getElementById('MCP_REMOTE_ENABLED').checked = data.enabled;
    const hostInput = document.getElementById('mcp_public_host');
    if (document.activeElement !== hostInput && hostInput.dataset.edited !== '1') hostInput.value = data.public_host;
    const endpoint = document.getElementById('mcp_remote_endpoint');
    endpoint.textContent = data.endpoint_url || 'Save a public host first.';
    if (data.public_host && !data.host_active) {
        setStatus('mcp-remote-host-msg', 'warning', 'The saved host is not active yet. Restart the service to apply it.');
    }
    renderMcpRemoteAddressCheck(data.proxy_trust, data.last_public_request);
    mcpRemoteHasClient = !!data.client;
    document.getElementById('mcp_remote_client_id').textContent = data.client
        ? 'Client ID ' + data.client.client_id + ' (created ' + data.client.created_display + ')'
        : 'No OAuth client yet.';
    document.getElementById('mcp-remote-client-btn').textContent = data.client ? '🔄 Rotate OAuth Client Secret' : '🔑 Create OAuth Client';
    const state = document.getElementById('mcp_remote_pairing_state');
    const minutes = Math.ceil(data.pairing.seconds_left / 60);
    state.textContent = data.pairing.open
        ? 'Pairing window open until ' + data.pairing.until_display + ' (' + minutes + ' min left).'
        : 'Pairing window closed.';
    state.className = data.pairing.open ? 'text-warning' : 'text-muted';
    renderMcpRemoteRequests(data.requests, data.pairing.open);
    renderMcpRemoteApps(data.apps);
}

async function loadMcpRemote() {
    try {
        const [status, activity] = await Promise.all([fetch('/api/mcp-remote'), fetch('/api/mcp-remote/activity')]);
        if (status.ok) renderMcpRemote(await status.json());
        if (activity.ok) renderMcpRemoteActivity((await activity.json()).events);
    } catch (e) {
        // the next poll retries
    }
}

function stopMcpRemotePolling() {
    if (mcpRemoteTimer) clearInterval(mcpRemoteTimer);
    mcpRemoteTimer = null;
}

function startMcpRemotePolling() {
    loadMcpRemote();
    if (mcpRemoteTimer) return;
    mcpRemoteTimer = setInterval(() => { if (!document.hidden) loadMcpRemote(); }, MCP_REMOTE_POLL_MS);
}

async function toggleMcpRemote(box) {
    const enabled = box.checked;
    setStatus('mcp-remote-enabled-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const res = enabled ? await stepUpFetch('/api/mcp-remote/enabled', options) : await fetch('/api/mcp-remote/enabled', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-enabled-msg', 'success', enabled ? 'Remote Access enabled.' : 'Remote Access disabled. The public host answers 404.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-remote-enabled-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
}

async function saveMcpPublicHost() {
    const input = document.getElementById('mcp_public_host');
    setStatus('mcp-remote-host-msg', 'info', 'Saving…');
    const res = await stepUpFetch('/api/settings', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ MCP_PUBLIC_HOST: input.value.trim() }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        input.dataset.edited = '';
        setStatus('mcp-remote-host-msg', 'success', 'Saved. Restart the service for the new host to take effect.');
        loadMcpRemote();
    } else {
        setStatus('mcp-remote-host-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
}

async function saveMcpTokenLife() {
    const seconds = Number(document.getElementById('mcp_token_life').value);
    setStatus('mcp-token-life-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ seconds }) };
    const res = seconds === mcpTokenLifeDefault ? await fetch('/api/mcp-remote/token-life', options) : await stepUpFetch('/api/mcp-remote/token-life', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        document.getElementById('mcp_token_life').dataset.edited = '';
        setStatus('mcp-token-life-msg', 'success', 'Saved. Apps get the new life the next time they refresh.');
        loadMcpRemote();
    } else {
        setStatus('mcp-token-life-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
}

async function startMcpTokenBoost() {
    setStatus('mcp-token-boost-msg', 'info', 'Starting…');
    const res = await stepUpFetch('/api/mcp-remote/token-boost', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-token-boost-msg', 'success', 'Extension started. Apps get the longer token the next time they refresh.');
        loadMcpRemote();
    } else {
        setStatus('mcp-token-boost-msg', 'error', mcpRemoteErrorText(data, 'Failed to start the extension.'));
    }
}

async function createMcpRemoteClient() {
    if (mcpRemoteHasClient && !confirm('Rotate the client secret? Every connected app is signed out and must be added to Claude again.')) return;
    setStatus('mcp-remote-client-msg', 'info', 'Creating…');
    const res = await stepUpFetch('/api/mcp-remote/client', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        document.getElementById('mcp_remote_new_client_id').value = data.client_id;
        document.getElementById('mcp_remote_new_secret').value = data.client_secret;
        document.getElementById('mcp_remote_client_once').classList.remove('d-none');
        setStatus('mcp-remote-client-msg', 'success', 'OAuth client created. Copy the secret now — it will not be shown again.');
        loadMcpRemote();
    } else {
        setStatus('mcp-remote-client-msg', 'error', mcpRemoteErrorText(data, 'Failed to create the OAuth client.'));
    }
}

async function openMcpPairingWindow() {
    setStatus('mcp-remote-pairing-msg', 'info', 'Opening…');
    const res = await stepUpFetch('/api/mcp-remote/pairing', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-pairing-msg', 'success', 'Pairing window open. Start the connection from Claude now.');
        loadMcpRemote();
    } else {
        setStatus('mcp-remote-pairing-msg', 'error', mcpRemoteErrorText(data, 'Failed to open the pairing window.'));
    }
}

async function decideMcpRemoteRequest(action, requestId) {
    let name = null;
    if (action === 'approve') {
        name = prompt('Name this connection (optional), e.g. the assistant app and device. Notifications and Recent Changes show it next to the app number.', '');
        if (name === null) return;
    }
    setStatus('mcp-remote-request-msg', 'info', action === 'approve' ? 'Approving…' : 'Denying…');
    const url = '/api/mcp-remote/requests/' + encodeURIComponent(requestId) + '/' + action;
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: name ? name.trim() : null }) };
    const res = action === 'approve' ? await stepUpFetch(url, options) : await fetch(url, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-request-msg', 'success', action === 'approve' ? 'Request approved.' : 'Request denied.');
    } else {
        setStatus('mcp-remote-request-msg', 'error', mcpRemoteErrorText(data, 'Failed to save the decision.'));
    }
    loadMcpRemote();
}

async function revokeMcpRemoteGrant(grantId) {
    if (!confirm('Revoke app #' + grantId + '? It is signed out at once and must be approved again to reconnect.')) return;
    setStatus('mcp-remote-apps-msg', 'info', 'Revoking…');
    const res = await fetch('/api/mcp-remote/grants/' + encodeURIComponent(grantId) + '/revoke', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', 'App #' + grantId + ' revoked.');
    } else {
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to revoke the app.'));
    }
    loadMcpRemote();
}

async function renameMcpRemoteGrant(grantId, current) {
    const name = prompt('New name for app #' + grantId + ' (leave empty to remove the name):', current);
    if (name === null) return;
    setStatus('mcp-remote-apps-msg', 'info', 'Renaming…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: name.trim() || null }) };
    const res = await stepUpFetch('/api/mcp-remote/grants/' + encodeURIComponent(grantId) + '/name', options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', 'App #' + grantId + ' renamed.');
    } else {
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to rename the app.'));
    }
    loadMcpRemote();
}

async function setMcpRemoteGrantWrites(box) {
    const enabled = box.checked;
    setStatus('mcp-remote-apps-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-remote/grants/' + encodeURIComponent(box.dataset.grantWrites) + '/writes';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', enabled ? 'This app may now propose Watchlist and Position Target changes.' : 'This app can no longer make changes.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
    loadMcpRemote();
}

async function setMcpRemoteGrantTalk(box) {
    const enabled = box.checked;
    setStatus('mcp-remote-apps-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-remote/grants/' + encodeURIComponent(box.dataset.grantTalk) + '/talk';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', enabled ? 'This app may now send Talk messages.' : 'This app can no longer send Talk messages.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
    loadMcpRemote();
}

async function setMcpRemoteGrantResearch(box) {
    const enabled = box.checked;
    setStatus('mcp-remote-apps-msg', 'info', 'Saving…');
    const options = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }) };
    const url = '/api/mcp-remote/grants/' + encodeURIComponent(box.dataset.grantResearch) + '/research';
    const res = enabled ? await stepUpFetch(url, options) : await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', enabled ? 'This app may now research tickers.' : 'This app can no longer research tickers.');
    } else {
        box.checked = !enabled;
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to save.'));
    }
    loadMcpRemote();
}

async function revokeAllMcpRemoteAccess() {
    if (!confirm('Revoke all remote access? Every connected app is signed out, the pairing window closes and waiting connection requests are discarded.')) return;
    setStatus('mcp-remote-apps-msg', 'info', 'Revoking…');
    const res = await fetch('/api/mcp-remote/revoke-all', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
        setStatus('mcp-remote-apps-msg', 'success', 'All remote access revoked (' + data.revoked + ' app(s) signed out).');
    } else {
        setStatus('mcp-remote-apps-msg', 'error', mcpRemoteErrorText(data, 'Failed to revoke remote access.'));
    }
    loadMcpRemote();
}

document.addEventListener('DOMContentLoaded', () => {
    const card = document.getElementById('mcp-server-card');
    if (!card) return;
    document.getElementById('mcp_public_host').addEventListener('input', e => { e.target.dataset.edited = '1'; });
    document.getElementById('mcp_token_life').addEventListener('change', e => { e.target.dataset.edited = '1'; });
    document.getElementById('mcp-remote-requests-body').addEventListener('click', e => {
        const btn = e.target.closest('button[data-request-id]');
        if (btn) decideMcpRemoteRequest(btn.dataset.action, btn.dataset.requestId);
    });
    document.getElementById('mcp-remote-apps-body').addEventListener('click', e => {
        const rename = e.target.closest('button[data-grant-rename]');
        if (rename) renameMcpRemoteGrant(rename.dataset.grantRename, rename.dataset.grantName);
        const btn = e.target.closest('button[data-grant-id]');
        if (btn) revokeMcpRemoteGrant(btn.dataset.grantId);
    });
    document.getElementById('mcp-remote-apps-body').addEventListener('change', e => {
        if (e.target.matches('input[data-grant-writes]')) setMcpRemoteGrantWrites(e.target);
        if (e.target.matches('input[data-grant-talk]')) setMcpRemoteGrantTalk(e.target);
        if (e.target.matches('input[data-grant-research]')) setMcpRemoteGrantResearch(e.target);
    });
    card.addEventListener('toggle', () => { if (card.open) startMcpRemotePolling(); else stopMcpRemotePolling(); });
    if (card.open) startMcpRemotePolling();
});
