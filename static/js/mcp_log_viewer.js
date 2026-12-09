(function () {
    'use strict';

    const output = document.getElementById('lv-output');
    const statusEl = document.getElementById('lv-status');
    const lineCountEl = document.getElementById('lv-line-count');
    const searchInput = document.getElementById('lv-search');
    const autoRefreshChk = document.getElementById('lv-autorefresh');
    const refreshBtn = document.getElementById('lv-refresh-btn');
    const toolSelect = document.getElementById('lv-tool');
    const connectionSelect = document.getElementById('lv-connection');
    const kindCheckboxes = Array.from(document.querySelectorAll('.lv-kind-chk'));
    const statusCheckboxes = Array.from(document.querySelectorAll('.lv-status-chk'));
    const selectAllChk = document.getElementById('lv-select-all');
    const bulkNote = document.getElementById('lv-bulk-note');
    const dismissSelectedBtn = document.getElementById('lv-dismiss-selected-btn');
    const dismissShownBtn = document.getElementById('lv-dismiss-shown-btn');

    const KIND_STORAGE_KEY = 'lv_mcp_active_kinds';
    const STATUS_STORAGE_KEY = 'lv_mcp_active_statuses';
    const STATUSES = { open: 'Open', fixed: 'Fixed', clarified: 'Clarified', dismissed: 'Dismissed' };
    const REFRESH_MS = 30000;
    const KINDS = {
        tool_error: { label: 'Tool error', cls: 'lv-lvl-error', row: 'lv-row-error' },
        behind: { label: 'Behind', cls: 'lv-lvl-warning', row: 'lv-row-warning' },
        missing: { label: 'Missing', cls: 'lv-lvl-info', row: 'lv-row-info' },
        assistant_report: { label: 'Assistant report', cls: 'lv-lvl-info', row: 'lv-row-info' },
    };

    let problems = [];
    let shown = [];
    const selected = new Set();
    let timer = null;
    let loadSeq = 0;

    function loadStoredKinds(key) {
        try {
            const raw = localStorage.getItem(key);
            const arr = raw ? JSON.parse(raw) : null;
            return Array.isArray(arr) ? arr : null;
        } catch (_) {
            return null;
        }
    }

    function activeKinds() {
        return new Set(kindCheckboxes.filter(c => c.checked).map(c => c.value));
    }

    function activeStatuses() {
        return statusCheckboxes.filter(c => c.checked).map(c => c.value);
    }

    const storedKinds = loadStoredKinds(KIND_STORAGE_KEY);
    if (storedKinds) {
        const kinds = storedKinds.map(k => (k === 'claude_report' ? 'assistant_report' : k));
        kindCheckboxes.forEach(chk => { chk.checked = kinds.includes(chk.value); });
    }
    const storedStatuses = loadStoredKinds(STATUS_STORAGE_KEY);
    if (storedStatuses) {
        statusCheckboxes.forEach(chk => { chk.checked = storedStatuses.includes(chk.value); });
    }

    function formatTime(iso) {
        if (!iso) return '';
        const d = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : iso + 'Z');
        return isNaN(d) ? iso : d.toLocaleString();
    }

    function span(cls, text) {
        const el = document.createElement('span');
        el.className = cls;
        el.textContent = text;
        return el;
    }

    function buildStatusSetter(p) {
        const select = document.createElement('select');
        select.className = 'lv-select';
        select.setAttribute('aria-label', 'Status');
        for (const [value, label] of Object.entries(STATUSES)) select.append(new Option(label, value));
        select.value = p.status;
        const note = document.createElement('input');
        note.type = 'text';
        note.className = 'lv-status-note';
        note.maxLength = 500;
        note.placeholder = 'Resolution note';
        note.setAttribute('aria-label', 'Resolution note');
        note.value = p.resolution || '';
        const save = document.createElement('button');
        save.type = 'button';
        save.className = 'lv-btn';
        save.textContent = 'Save';
        save.addEventListener('click', async () => {
            save.disabled = true;
            try {
                const res = await fetch('/api/mcp-problems/' + encodeURIComponent(p.id) + '/status', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status: select.value, resolution: note.value.trim() || null }),
                });
                if (!res.ok) {
                    setStatus('Could not save the status.', true);
                    return;
                }
                wrap.dataset.dirty = '';
                await load();
            } catch (_) {
                setStatus('Could not save the status.', true);
            } finally {
                save.disabled = false;
            }
        });
        const markDirty = () => {
            wrap.dataset.dirty = select.value !== p.status || note.value !== (p.resolution || '') ? '1' : '';
        };
        select.addEventListener('input', markDirty);
        note.addEventListener('input', markDirty);
        const wrap = span('lv-status-set', '');
        wrap.append(select, note, save);
        return wrap;
    }

    function buildRow(p) {
        const kind = KINDS[p.kind] || { label: p.kind, cls: '', row: '' };
        const row = document.createElement('div');
        row.className = 'lv-row ' + kind.row;

        const pick = document.createElement('input');
        pick.type = 'checkbox';
        pick.className = 'lv-row-pick';
        pick.setAttribute('aria-label', 'Select problem');
        pick.checked = selected.has(p.id);
        pick.addEventListener('change', () => {
            if (pick.checked) selected.add(p.id); else selected.delete(p.id);
            updateBulkControls();
        });
        row.append(pick);

        const count = span('lv-count', '');
        if (p.count > 1) {
            const abbr = document.createElement('abbr');
            abbr.title = 'First seen ' + formatTime(p.first_seen);
            abbr.textContent = '×' + p.count;
            count.append(abbr);
        }

        row.append(
            span('lv-ts', formatTime(p.last_seen)),
            count,
            span('lv-kind ' + kind.cls, kind.label),
            span('lv-mod', p.tool),
            span('lv-mod', p.connection),
            span('lv-mod', [p.ticker, p.field].filter(Boolean).join(' · ')),
            span('lv-msg', p.text),
            span('lv-kind', STATUSES[p.status] || p.status),
            span('lv-msg', p.resolution || ''),
            buildStatusSetter(p)
        );
        return row;
    }

    function render() {
        const kinds = activeKinds();
        const needle = searchInput.value.trim().toLowerCase();
        shown = problems.filter(p => kinds.has(p.kind) &&
            (!needle || (p.tool + ' ' + p.text).toLowerCase().includes(needle)));
        if (!shown.length) {
            const empty = document.createElement('div');
            empty.className = 'lv-empty';
            empty.textContent = problems.length ? 'No MCP problems match these filters.' : 'No MCP problems recorded.';
            output.replaceChildren(empty);
        } else {
            output.replaceChildren(...shown.map(buildRow));
        }
        lineCountEl.textContent = shown.length + (shown.length === 1 ? ' row' : ' rows');
        updateBulkControls();
    }

    function shownOpenIds() {
        return shown.filter(p => p.status === 'open').map(p => p.id);
    }

    function updateBulkControls() {
        const shownIds = new Set(shown.map(p => p.id));
        for (const id of Array.from(selected)) if (!shownIds.has(id)) selected.delete(id);
        const n = selected.size;
        dismissSelectedBtn.disabled = n === 0;
        dismissSelectedBtn.textContent = n ? 'Dismiss selected (' + n + ')' : 'Dismiss selected';
        dismissShownBtn.disabled = shownOpenIds().length === 0;
        selectAllChk.checked = shown.length > 0 && n === shown.length;
        selectAllChk.indeterminate = n > 0 && n < shown.length;
    }

    async function dismiss(ids, what) {
        if (!ids.length) return;
        if (!window.confirm('Dismiss ' + ids.length + ' ' + what + '? Problems already fixed, clarified or dismissed keep their status.')) return;
        dismissSelectedBtn.disabled = true;
        dismissShownBtn.disabled = true;
        try {
            const res = await fetch('/api/mcp-problems/dismiss', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids: ids, resolution: bulkNote.value.trim() || null }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                setStatus('Could not dismiss the problems.', true);
                updateBulkControls();
                return;
            }
            selected.clear();
            await load();
            setStatus('Dismissed ' + data.dismissed + (data.dismissed === 1 ? ' problem.' : ' problems.'));
        } catch (_) {
            setStatus('Could not dismiss the problems.', true);
            updateBulkControls();
        }
    }

    function setStatus(text, isError) {
        statusEl.textContent = text;
        statusEl.className = isError ? 'lv-status-err' : '';
    }

    function fillSelect(select, options, current) {
        select.replaceChildren(new Option('All', ''), ...options);
        select.value = options.some(o => o.value === current) ? current : '';
    }

    async function load() {
        const mine = ++loadSeq;
        const params = new URLSearchParams({ limit: String(window.MCP_LV_LIMIT || 200) });
        const statuses = activeStatuses();
        if (!statuses.length) {
            problems = [];
            render();
            setStatus('Tick at least one status to list problems.');
            return;
        }
        statuses.forEach(st => params.append('status', st));
        if (toolSelect.value) params.set('tool', toolSelect.value);
        if (connectionSelect.value) params.set('connection', connectionSelect.value);
        try {
            const res = await fetch('/api/mcp-problems?' + params.toString());
            const data = await res.json().catch(() => ({}));
            if (mine !== loadSeq) return;
            if (!res.ok) {
                setStatus('Could not load the MCP problems.', true);
                return;
            }
            fillSelect(toolSelect, (data.tools || []).map(t => new Option(t, t)), toolSelect.value);
            fillSelect(connectionSelect, (data.connections || []).map(c => new Option(c.label, c.value)), connectionSelect.value);
            problems = data.problems || [];
            render();
            setStatus('Updated ' + new Date().toLocaleTimeString() + (autoRefreshChk.checked ? ' — refreshing every 30 s' : ''));
        } catch (_) {
            setStatus('Could not load the MCP problems.', true);
        }
    }

    function editInProgress() {
        const active = document.activeElement;
        return selected.size > 0 || Boolean(output.querySelector('.lv-status-set[data-dirty="1"]')) ||
            Boolean(active && output.contains(active) && active.closest('.lv-status-set'));
    }

    function scheduledLoad() {
        if (!editInProgress()) load();
    }

    function schedule() {
        clearInterval(timer);
        timer = autoRefreshChk.checked ? setInterval(scheduledLoad, REFRESH_MS) : null;
    }

    kindCheckboxes.forEach(chk => {
        chk.addEventListener('change', () => {
            try {
                localStorage.setItem(KIND_STORAGE_KEY, JSON.stringify(Array.from(activeKinds())));
            } catch (_) {}
            render();
        });
    });
    statusCheckboxes.forEach(chk => {
        chk.addEventListener('change', () => {
            try {
                localStorage.setItem(STATUS_STORAGE_KEY, JSON.stringify(activeStatuses()));
            } catch (_) {}
            load();
        });
    });
    searchInput.addEventListener('input', render);
    selectAllChk.addEventListener('change', () => {
        selected.clear();
        if (selectAllChk.checked) shown.forEach(p => selected.add(p.id));
        render();
    });
    dismissSelectedBtn.addEventListener('click', () => dismiss(Array.from(selected), 'selected problems'));
    dismissShownBtn.addEventListener('click', () => dismiss(shownOpenIds(), 'open problems shown by the current filters'));
    toolSelect.addEventListener('change', load);
    connectionSelect.addEventListener('change', load);
    refreshBtn.addEventListener('click', load);
    autoRefreshChk.addEventListener('change', () => { schedule(); load(); });

    schedule();
    load();
}());
