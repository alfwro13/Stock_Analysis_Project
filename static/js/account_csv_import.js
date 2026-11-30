const _CSV_KIND_LABELS = {
    Buy: 'Buy', Sell: 'Sell', Dividend: 'Dividend', Interest: 'Interest',
    Cash: 'Deposit', Transfer: 'Internal transfer', TBill: 'UK T-Bill',
};
const _CSV_ACTION_LABELS = {
    import: 'Import', reconcile: 'Mark reconciled', keep: 'Keep mine, mark reconciled',
    replace: 'Replace with Freetrade values', skip: 'Skip',
};
const _CSV_DIFF_LABELS = { date: 'date', amount: 'amount', quantity: 'quantity', maturity_date: 'maturity date' };

let _csvPreviewMode = null;

function _csvImportModal() {
    return bootstrap.Modal.getOrCreateInstance(document.getElementById('csvImportModal'));
}

function _csvEl(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = text;
    if (className) el.className = className;
    return el;
}

function _csvSetStatus(text, kind) {
    const status = document.getElementById('csv-import-status');
    status.replaceChildren();
    if (text) status.appendChild(_csvEl('span', text, `msg-${kind}`));
}

function _csvKind() {
    const picked = document.querySelector('input[name="csv-import-kind"]:checked');
    return picked ? picked.value : null;
}

function _csvMode() {
    return document.querySelector('input[name="csv-import-mode"]:checked').value;
}

function _csvResetPreview() {
    _csvPreviewMode = null;
    document.getElementById('csv-preview').replaceChildren();
    document.getElementById('csv-import-apply').classList.add('d-none');
    const go = document.getElementById('csv-import-go');
    go.classList.remove('d-none');
    go.textContent = _csvKind() === 'initial' ? 'Import' : 'Preview';
    document.getElementById('csv-new-options').classList.toggle('d-none', _csvKind() !== 'new');
}

async function importCsv(accountId) {
    document.getElementById('csv-import-account-id').value = accountId;
    document.getElementById('csv-import-file').value = '';
    _csvSetStatus('');
    const initialWrap = document.getElementById('csv-mode-initial-wrap');
    let hasTransactions = true;
    try {
        const r = await fetch(`/api/accounts/${accountId}/transactions`);
        const data = await r.json();
        hasTransactions = data.status !== 'success' || data.transactions.length > 0;
    } catch (e) {
        hasTransactions = true;
    }
    initialWrap.classList.toggle('d-none', hasTransactions);
    document.getElementById(hasTransactions ? 'csv-mode-new' : 'csv-mode-initial').checked = true;
    _csvResetPreview();
    _csvImportModal().show();
}

function _skippedRowsHtml(skippedRows) {
    if (!skippedRows || skippedRows.length === 0) return '';
    const items = skippedRows.map(r =>
        `<li>${escapeHtml(r.date || '?')} — ${escapeHtml(r.ticker || '?')}: ${escapeHtml(r.reason)}</li>`
    ).join('');
    return `<ul class="small text-muted mb-0 mt-1">${items}</ul>`;
}

function _csvAfterImport(accountId, html) {
    const pageStatus = document.getElementById(`account-import-status-${accountId}`);
    if (pageStatus) pageStatus.innerHTML = html;
    _csvImportModal().hide();
    const box = document.getElementById(`account-txns-${accountId}`);
    if (box && !box.classList.contains('d-none')) {
        box.classList.add('d-none');
        toggleTransactions(accountId);
    }
    if (typeof window.onTransactionChanged === 'function') window.onTransactionChanged();
}

async function confirmImportCsv() {
    const accountId = document.getElementById('csv-import-account-id').value;
    const file = document.getElementById('csv-import-file').files[0];
    if (!file) {
        _csvSetStatus('Choose a CSV file.', 'error');
        return;
    }
    if (_csvKind() === 'initial') {
        await _csvInitialImport(accountId, file);
    } else {
        await _csvPreview(accountId, file);
    }
}

async function _csvInitialImport(accountId, file) {
    _csvSetStatus('Importing...', 'info');
    const formData = new FormData();
    formData.append('file', file);
    try {
        const r = await fetch(`/api/accounts/${accountId}/import-csv`, { method: 'POST', body: formData });
        const data = await r.json();
        if (data.status === 'success') {
            _csvAfterImport(accountId, `<span class="msg-success">${escapeHtml(data.message)}</span>`
                + _skippedRowsHtml(data.skipped_rows));
        } else {
            _csvSetStatus(data.message || 'Import failed.', 'error');
        }
    } catch (e) {
        _csvSetStatus(e.message, 'error');
    }
}

async function _csvPreview(accountId, file) {
    _csvSetStatus('Reading file...', 'info');
    const mode = _csvMode();
    const formData = new FormData();
    formData.append('file', file);
    formData.append('mode', mode);
    try {
        const r = await fetch(`/api/accounts/${accountId}/import-csv/preview`, { method: 'POST', body: formData });
        const data = await r.json();
        if (data.status !== 'success') {
            _csvSetStatus(data.message || 'Preview failed.', 'error');
            return;
        }
        _csvSetStatus('');
        _csvPreviewMode = mode;
        _csvRenderPreview(data);
    } catch (e) {
        _csvSetStatus(e.message, 'error');
    }
}

function _csvSummaryText(data) {
    const c = data.counts;
    const existing = c.matched + c.near + c.linked;
    if (data.mode === 'new') {
        return `${c.new} new, ${existing} already in the ledger, ${c.error} cannot be imported, ${data.ignored} statement/ignored row(s).`;
    }
    return `${c.new} new, ${c.matched} match exactly, ${c.near} differ, ${c.linked} already reconciled, `
        + `${c.error} cannot be imported, ${data.ledger_only.length} ledger row(s) not in the file.`;
}

function _csvDescription(entry) {
    const parts = [entry.title || ''];
    if (entry.quantity !== null && entry.quantity !== undefined) parts.push(`qty ${entry.quantity}`);
    if (entry.maturity_date) parts.push(`matures ${entry.maturity_date}`);
    return parts.filter(Boolean).join(' · ');
}

function _csvActionCell(entry) {
    const td = _csvEl('td');
    if (!entry.actions || entry.actions.length === 0) return td;
    if (entry.actions.length === 2 && entry.actions[1] === 'skip') {
        const box = _csvEl('input', null, 'form-check-input csv-decision');
        box.type = 'checkbox';
        box.checked = entry.default_action !== 'skip';
        box.dataset.ref = entry.ref;
        box.dataset.action = entry.actions[0];
        box.setAttribute('aria-label', _CSV_ACTION_LABELS[entry.actions[0]]);
        td.appendChild(box);
        return td;
    }
    const select = _csvEl('select', null, 'form-select form-select-sm csv-decision');
    select.dataset.ref = entry.ref;
    entry.actions.forEach(a => select.add(new Option(_CSV_ACTION_LABELS[a], a, false, a === entry.default_action)));
    td.appendChild(select);
    return td;
}

function _csvLedgerLine(entry) {
    const l = entry.ledger;
    const diffs = (entry.differences || []).map(d => _CSV_DIFF_LABELS[d] || d).join(', ');
    let text = `Your ledger: ${l.date} · ${l.ticker || _CSV_KIND_LABELS[l.kind] || l.txn_type} · ${formatCurrency(l.amount, 'GBP')}`;
    if (l.quantity !== null && entry.kind !== 'Dividend') text += ` · qty ${l.quantity}`;
    if (l.maturity_date) text += ` · matures ${l.maturity_date}`;
    if (diffs) text += ` — differs in: ${diffs}`;
    if (entry.kind === 'TBill' && (entry.differences || []).includes('maturity_date')) {
        text += '. A Treasury Bill is corrected by deleting and re-buying it.';
    }
    return text;
}

function _csvEntryRow(entry) {
    const tr = _csvEl('tr');
    tr.appendChild(_csvActionCell(entry));
    tr.appendChild(_csvEl('td', entry.date || '—'));
    tr.appendChild(_csvEl('td', _CSV_KIND_LABELS[entry.kind] || entry.file_type));
    tr.appendChild(_csvEl('td', entry.ticker || '—'));
    const desc = _csvEl('td', _csvDescription(entry));
    if (entry.ledger && entry.status === 'near') desc.appendChild(_csvEl('div', _csvLedgerLine(entry), 'small text-warning'));
    if (entry.reason) desc.appendChild(_csvEl('div', entry.reason, 'small text-danger'));
    tr.appendChild(desc);
    tr.appendChild(_csvEl('td', entry.amount === null ? '—' : formatCurrency(entry.amount, 'GBP'), 'text-end'));
    return tr;
}

function _csvSection(title, entries, buildRow) {
    const wrap = _csvEl('div', null, 'mt-3');
    wrap.appendChild(_csvEl('h6', `${title} (${entries.length})`));
    const table = _csvEl('table', null, 'table table-sm table-hover w-100');
    const head = _csvEl('tr');
    ['', 'Date', 'Type', 'Ticker', 'Details', 'Amount'].forEach(h => head.appendChild(_csvEl('th', h)));
    table.appendChild(_csvEl('thead')).appendChild(head);
    const body = _csvEl('tbody');
    entries.forEach(e => body.appendChild(buildRow(e)));
    table.appendChild(body);
    wrap.appendChild(table);
    return wrap;
}

function _csvLedgerOnlyRow(row) {
    const tr = _csvEl('tr');
    tr.appendChild(_csvEl('td'));
    tr.appendChild(_csvEl('td', row.date));
    tr.appendChild(_csvEl('td', _CSV_KIND_LABELS[row.kind] || row.txn_type));
    tr.appendChild(_csvEl('td', row.ticker || '—'));
    tr.appendChild(_csvEl('td', row.notes || 'Not in the Freetrade file — check whether it should be edited or deleted.'));
    tr.appendChild(_csvEl('td', formatCurrency(row.amount, 'GBP'), 'text-end'));
    return tr;
}

function _csvRenderPreview(data) {
    const box = document.getElementById('csv-preview');
    box.replaceChildren(_csvEl('p', _csvSummaryText(data), 'fw-semibold'));
    const by = status => data.entries.filter(e => e.status === status);
    const sections = [
        ['Needs your decision', by('near')],
        ['New transactions', by('new')],
        ['Match exactly — will be marked reconciled', by('matched')],
        ['Cannot be imported', by('error')],
    ];
    sections.forEach(([title, entries]) => {
        if (entries.length) box.appendChild(_csvSection(title, entries, _csvEntryRow));
    });
    if (data.ledger_only.length) {
        box.appendChild(_csvSection('In your ledger but not in the file', data.ledger_only, _csvLedgerOnlyRow));
    }
    const actionable = data.entries.some(e => e.actions && e.actions.length);
    document.getElementById('csv-import-apply').classList.toggle('d-none', !actionable);
    document.getElementById('csv-import-go').classList.add('d-none');
}

function _csvDecisions() {
    const decisions = {};
    document.querySelectorAll('#csv-preview .csv-decision').forEach(el => {
        if (el.type === 'checkbox') {
            if (el.checked) decisions[el.dataset.ref] = el.dataset.action;
        } else if (el.value !== 'skip') {
            decisions[el.dataset.ref] = el.value;
        }
    });
    return decisions;
}

async function applyCsvImport() {
    const accountId = document.getElementById('csv-import-account-id').value;
    const file = document.getElementById('csv-import-file').files[0];
    if (!file || !_csvPreviewMode) return;
    const decisions = _csvDecisions();
    if (Object.keys(decisions).length === 0) {
        _csvSetStatus('Nothing is selected.', 'error');
        return;
    }
    _csvSetStatus('Importing...', 'info');
    const formData = new FormData();
    formData.append('file', file);
    formData.append('mode', _csvPreviewMode);
    formData.append('decisions', JSON.stringify(decisions));
    try {
        const r = await fetch(`/api/accounts/${accountId}/import-csv/apply`, { method: 'POST', body: formData });
        const data = await r.json();
        if (data.status === 'success') {
            const failed = (data.failed || []).map(f => ({ date: f.date, ticker: f.ticker || f.title, reason: 'could not be saved' }));
            _csvAfterImport(accountId, `<span class="msg-success">${escapeHtml(data.message)}</span>` + _skippedRowsHtml(failed));
        } else {
            _csvSetStatus(data.message || 'Import failed.', 'error');
        }
    } catch (e) {
        _csvSetStatus(e.message, 'error');
    }
}

document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('input[name="csv-import-kind"], input[name="csv-import-mode"], #csv-import-file')
        .forEach(el => el.addEventListener('change', _csvResetPreview));
});
