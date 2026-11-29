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

    const KIND_STORAGE_KEY = 'lv_mcp_active_kinds';
    const REFRESH_MS = 30000;
    const KINDS = {
        tool_error: { label: 'Tool error', cls: 'lv-lvl-error', row: 'lv-row-error' },
        behind: { label: 'Behind', cls: 'lv-lvl-warning', row: 'lv-row-warning' },
        missing: { label: 'Missing', cls: 'lv-lvl-info', row: 'lv-row-info' },
    };

    let problems = [];
    let timer = null;
    let loadSeq = 0;

    function loadStoredKinds() {
        try {
            const raw = localStorage.getItem(KIND_STORAGE_KEY);
            const arr = raw ? JSON.parse(raw) : null;
            return Array.isArray(arr) ? arr : null;
        } catch (_) {
            return null;
        }
    }

    function activeKinds() {
        return new Set(kindCheckboxes.filter(c => c.checked).map(c => c.value));
    }

    const storedKinds = loadStoredKinds();
    if (storedKinds) {
        kindCheckboxes.forEach(chk => { chk.checked = storedKinds.includes(chk.value); });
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

    function buildRow(p) {
        const kind = KINDS[p.kind] || { label: p.kind, cls: '', row: '' };
        const row = document.createElement('div');
        row.className = 'lv-row ' + kind.row;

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
            span('lv-msg', p.text)
        );
        return row;
    }

    function render() {
        const kinds = activeKinds();
        const needle = searchInput.value.trim().toLowerCase();
        const shown = problems.filter(p => kinds.has(p.kind) &&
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

    function schedule() {
        clearInterval(timer);
        timer = autoRefreshChk.checked ? setInterval(load, REFRESH_MS) : null;
    }

    kindCheckboxes.forEach(chk => {
        chk.addEventListener('change', () => {
            try {
                localStorage.setItem(KIND_STORAGE_KEY, JSON.stringify(Array.from(activeKinds())));
            } catch (_) {}
            render();
        });
    });
    searchInput.addEventListener('input', render);
    toolSelect.addEventListener('change', load);
    connectionSelect.addEventListener('change', load);
    refreshBtn.addEventListener('click', load);
    autoRefreshChk.addEventListener('change', () => { schedule(); load(); });

    schedule();
    load();
}());
