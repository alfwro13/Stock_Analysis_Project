function _pensionChartHeight() {
    // Mobile can't go below 400 — static/css/styles.css forces a 400px min-height
    // on .js-plotly-plot under 768px (for the Macro chart); a smaller value here
    // leaves the chart pinned short inside a taller, CSS-floored container.
    return window.innerWidth < 768 ? 400 : 350;
}

const _PENSION_CHART_WRAPPERS = ['pension-price-chart-outer-wrapper', 'pension-value-chart-outer-wrapper'];

// These charts are embedded server-side (visuals/ticker_charts.py's fig.to_html()) rather than created via
// the Plotly JS API, and their `config.responsive` never actually reacts to container size
// changes (rotation, fullscreen) — so width/height must be relayout'd explicitly on every resize.
const _PENSION_CHART_OPTS = { getHeight: _pensionChartHeight, forceWidth: true };

function toggleFullscreen(wrapperId) {
    ChartFullscreen.toggle(wrapperId, _PENSION_CHART_OPTS);
}

document.addEventListener('DOMContentLoaded', () => {
    _PENSION_CHART_WRAPPERS.forEach(id => ChartFullscreen.relayoutForCurrentState(id, _PENSION_CHART_OPTS));
    window.addEventListener('resize', () => {
        _PENSION_CHART_WRAPPERS.forEach(id => ChartFullscreen.relayoutForCurrentState(id, _PENSION_CHART_OPTS));
    });
});

window.onTransactionChanged = function () {
    location.reload();
};

function _pensionContributionModal() {
    return bootstrap.Modal.getOrCreateInstance(document.getElementById('pensionContributionModal'));
}

function _pensionFeeModal() {
    return bootstrap.Modal.getOrCreateInstance(document.getElementById('pensionFeeModal'));
}

async function _fetchPricePoint(accountId, date) {
    if (!date) return null;
    try {
        const r = await fetch(`/api/accounts/${accountId}/price-history/at-date?date=${encodeURIComponent(date)}`);
        const data = await r.json();
        return data.status === 'success' && data.price !== null ? { price: data.price, date: data.price_date } : null;
    } catch (e) {
        return null;
    }
}

async function _fetchPriceAtDate(accountId, date) {
    const point = await _fetchPricePoint(accountId, date);
    return point ? point.price : null;
}

async function _fetchPensionUnitsAsOf(accountId, date) {
    if (!date) return null;
    try {
        const r = await fetch(`/api/accounts/${accountId}/pension/units-as-of?date=${encodeURIComponent(date)}`);
        const data = await r.json();
        return data.status === 'success' ? data.units : null;
    } catch (e) {
        return null;
    }
}

let _pensionContribUnitsHeld = null;
let _pensionContribLatestPrice = null;
let _pensionContribReminderId = null;
let _pensionContribRequest = 0;
let _pensionContribSearch = 0;

function openPensionContributionModal(accountId, options = {}) {
    document.getElementById('pension-contrib-account-id').value = accountId;
    _pensionContribReminderId = options.reminderPendingId ?? null;
    document.getElementById('pension-contrib-date').value = options.date || new Date().toISOString().slice(0, 10);
    document.getElementById('pension-contrib-amount').value = '';
    document.getElementById('pension-contrib-price').value = '';
    document.getElementById('pension-contrib-total-units').value = '';
    document.getElementById('pension-contrib-preview').innerHTML = '';
    document.getElementById('pension-contrib-status').innerHTML = '';
    _clearPensionDateSearch();
    _pensionContribUnitsHeld = null;
    _pensionContribLatestPrice = null;
    _pensionContributionModal().show();
    _loadPensionContribTotals(accountId);
    _onPensionContribDateChange();
}

async function _loadPensionContribTotals(accountId) {
    const today = new Date().toISOString().slice(0, 10);
    [_pensionContribUnitsHeld, _pensionContribLatestPrice] = await Promise.all([
        _fetchPensionUnitsAsOf(accountId, today),
        _fetchPricePoint(accountId, today),
    ]);
    _updatePensionContribPreview();
}

async function _onPensionContribDateChange() {
    const accountId = document.getElementById('pension-contrib-account-id').value;
    const date = document.getElementById('pension-contrib-date').value;
    const request = ++_pensionContribRequest;
    const price = await _fetchPriceAtDate(accountId, date);
    if (request !== _pensionContribRequest) return;
    document.getElementById('pension-contrib-price').value = price === null ? '' : price;
    _updatePensionContribPreview();
}

function _updatePensionContribPreview() {
    const preview = document.getElementById('pension-contrib-preview');
    const amount = parseFloat(document.getElementById('pension-contrib-amount').value);
    const price = parseFloat(document.getElementById('pension-contrib-price').value);
    if (!amount || !price) {
        preview.textContent = '';
        return;
    }
    const unitsAdded = amount / price;
    if (_pensionContribUnitsHeld === null) {
        preview.textContent = `This will add ${unitsAdded.toFixed(6)} units.`;
        return;
    }
    const newTotal = _pensionContribUnitsHeld + unitsAdded;
    const lines = [document.createTextNode(`This will add ${unitsAdded.toFixed(6)} units (new total: ${newTotal.toFixed(6)} units).`)];
    if (_pensionContribLatestPrice) {
        const currency = (window.CURRENT_ACCOUNT && window.CURRENT_ACCOUNT.currency) || '';
        const latest = _pensionContribLatestPrice;
        lines.push(
            document.createElement('br'),
            document.createTextNode(`Pension value will be: ${(newTotal * latest.price).toFixed(2)} ${currency} (at the latest unit price, ${latest.price} on ${latest.date}).`),
        );
    }
    preview.replaceChildren(...lines);
}

function _clearPensionDateSearch() {
    _pensionContribSearch++;
    document.getElementById('pension-contrib-search').replaceChildren();
}

function _pensionSearchLine(text, className) {
    const line = document.createElement('div');
    line.className = className;
    line.textContent = text;
    return line;
}

function _pensionCandidateDates(candidate) {
    return candidate.last_date === candidate.date ? candidate.date : `${candidate.date} to ${candidate.last_date}`;
}

function _applyPensionCandidate(candidate) {
    _pensionContribRequest++;
    document.getElementById('pension-contrib-date').value = candidate.date;
    document.getElementById('pension-contrib-price').value = candidate.unit_price;
    _updatePensionContribPreview();
}

function _renderPensionDateSearch(data) {
    const lines = [];
    const [best] = data.candidates;
    if (data.matched && data.candidates.length === 1) {
        _applyPensionCandidate(best);
        lines.push(_pensionSearchLine(`Match: ${_pensionCandidateDates(best)} at ${best.unit_price}. Date and Unit Price are filled in.`, 'msg-success'));
        if (best.last_date !== best.date) {
            lines.push(_pensionSearchLine('The unit price was the same on all these days, so the first one is used.', 'msg-info'));
        }
    } else {
        lines.push(data.matched
            ? _pensionSearchLine(`Several dates match${data.expected_date ? `; the closest to your usual pay-in date (about ${data.expected_date}) is first` : ''}. Choose one:`, 'msg-info')
            : _pensionSearchLine(`No date matches exactly. These figures imply a unit price of ${data.implied_price}. Closest dates:`, 'msg-error'));
        data.candidates.forEach(candidate => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn btn-outline-secondary btn-sm mt-1 d-block';
            const sign = candidate.difference > 0 ? '+' : '';
            const off = data.matched ? '' : ` (${sign}${candidate.difference.toFixed(4)} units off)`;
            button.textContent = `${_pensionCandidateDates(candidate)} at ${candidate.unit_price}${off}`;
            button.addEventListener('click', () => _applyPensionCandidate(candidate));
            lines.push(button);
        });
    }
    if (data.fee_due_date) {
        lines.push(_pensionSearchLine(`Going by earlier fees, an Admin Fee is due about ${data.fee_due_date} and is not recorded here. If the provider has already taken it, record it first and search again.`, 'msg-error'));
    }
    document.getElementById('pension-contrib-search').replaceChildren(...lines);
}

async function findPensionContribDate() {
    _clearPensionDateSearch();
    const search = _pensionContribSearch;
    const box = document.getElementById('pension-contrib-search');
    const accountId = document.getElementById('pension-contrib-account-id').value;
    const amount = parseFloat(document.getElementById('pension-contrib-amount').value);
    const totalUnits = parseFloat(document.getElementById('pension-contrib-total-units').value);
    if (!(amount > 0) || !(totalUnits > 0)) {
        box.replaceChildren(_pensionSearchLine('Enter the amount paid in and the total units first.', 'msg-error'));
        return;
    }
    box.replaceChildren(_pensionSearchLine('Searching...', 'msg-info'));
    try {
        const params = new URLSearchParams({ amount, total_units: totalUnits });
        const r = await fetch(`/api/accounts/${accountId}/pension/contribution-date?${params}`);
        const data = await r.json();
        if (search !== _pensionContribSearch) return;
        if (data.status === 'success') {
            _renderPensionDateSearch(data);
        } else {
            box.replaceChildren(_pensionSearchLine(data.message || 'Search failed.', 'msg-error'));
        }
    } catch (e) {
        if (search === _pensionContribSearch) box.replaceChildren(_pensionSearchLine(e.message, 'msg-error'));
    }
}

async function submitPensionContribution() {
    const status = document.getElementById('pension-contrib-status');
    const accountId = document.getElementById('pension-contrib-account-id').value;
    const txnDate = document.getElementById('pension-contrib-date').value;
    const amount = parseFloat(document.getElementById('pension-contrib-amount').value);
    if (!txnDate || !amount || amount <= 0) {
        status.innerHTML = '<span class="msg-error">Date and a positive amount are required.</span>';
        return;
    }
    const priceOverride = document.getElementById('pension-contrib-price').value;
    status.innerHTML = '<span class="msg-info">Saving...</span>';
    try {
        const r = await fetch(`/api/accounts/${accountId}/pension/contribution`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                txn_date: txnDate,
                amount,
                unit_price: priceOverride === '' ? null : parseFloat(priceOverride),
                reminder_pending_id: _pensionContribReminderId,
            }),
        });
        const data = await r.json();
        if (data.status === 'success') {
            _pensionContributionModal().hide();
            if (typeof window.onTransactionChanged === 'function') window.onTransactionChanged();
        } else {
            status.innerHTML = `<span class="msg-error">${escapeHtml(data.message || 'Failed.')}</span>`;
        }
    } catch (e) {
        status.innerHTML = `<span class="msg-error">${escapeHtml(e.message)}</span>`;
    }
}

let _pensionFeeUnitsBefore = null;
let _pensionFeeReminderId = null;

function _pensionFeeMode() {
    return document.querySelector('input[name="pension-fee-mode"]:checked').value;
}

function _onPensionFeeModeChange() {
    const mode = _pensionFeeMode();
    document.getElementById('pension-fee-units-after-group').classList.toggle('d-none', mode !== 'after');
    document.getElementById('pension-fee-units-removed-group').classList.toggle('d-none', mode !== 'removed');
    _updatePensionFeePreview();
}

function openPensionFeeModal(accountId, options = {}) {
    document.getElementById('pension-fee-account-id').value = accountId;
    _pensionFeeReminderId = options.reminderPendingId ?? null;
    document.getElementById('pension-fee-date').value = options.date || new Date().toISOString().slice(0, 10);
    document.getElementById('pension-fee-mode-after').checked = true;
    document.getElementById('pension-fee-units-after').value = '';
    document.getElementById('pension-fee-units-removed').value = '';
    document.getElementById('pension-fee-price').value = '';
    document.getElementById('pension-fee-units-before').textContent = '';
    document.getElementById('pension-fee-preview').innerHTML = '';
    document.getElementById('pension-fee-status').innerHTML = '';
    _pensionFeeUnitsBefore = null;
    _onPensionFeeModeChange();
    _pensionFeeModal().show();
    _onPensionFeeDateChange();
}

async function _onPensionFeeDateChange() {
    const accountId = document.getElementById('pension-fee-account-id').value;
    const date = document.getElementById('pension-fee-date').value;
    const [price, unitsBefore] = await Promise.all([
        _fetchPriceAtDate(accountId, date),
        _fetchPensionUnitsAsOf(accountId, date),
    ]);
    document.getElementById('pension-fee-price').value = price === null ? '' : price;
    _pensionFeeUnitsBefore = unitsBefore;
    document.getElementById('pension-fee-units-before').textContent =
        unitsBefore === null ? '' : `Units currently held: ${unitsBefore}`;
    _updatePensionFeePreview();
}

function _updatePensionFeePreview() {
    const preview = document.getElementById('pension-fee-preview');
    const price = parseFloat(document.getElementById('pension-fee-price').value);
    const mode = _pensionFeeMode();
    let removed;
    if (mode === 'after') {
        const unitsAfter = parseFloat(document.getElementById('pension-fee-units-after').value);
        if (_pensionFeeUnitsBefore === null || isNaN(unitsAfter)) {
            preview.textContent = '';
            return;
        }
        removed = _pensionFeeUnitsBefore - unitsAfter;
    } else {
        removed = parseFloat(document.getElementById('pension-fee-units-removed').value);
        if (isNaN(removed)) {
            preview.textContent = '';
            return;
        }
    }
    if (isNaN(price) || _pensionFeeUnitsBefore === null) {
        preview.textContent = '';
        return;
    }
    if (removed <= 0 || (_pensionFeeUnitsBefore !== null && removed > _pensionFeeUnitsBefore)) {
        preview.innerHTML = '<span class="msg-error">Units removed must be positive and no more than the units currently held.</span>';
        return;
    }
    const currency = (window.CURRENT_ACCOUNT && window.CURRENT_ACCOUNT.currency) || '';
    const remainingUnits = _pensionFeeUnitsBefore - removed;
    preview.replaceChildren(
        document.createTextNode(`This will remove ${removed.toFixed(6)} units, costing ${(removed * price).toFixed(2)} ${currency}.`),
        document.createElement('br'),
        document.createTextNode(`Pension value will be: ${(remainingUnits * price).toFixed(2)} ${currency}`),
    );
}

async function submitPensionFee() {
    const status = document.getElementById('pension-fee-status');
    const accountId = document.getElementById('pension-fee-account-id').value;
    const txnDate = document.getElementById('pension-fee-date').value;
    const mode = _pensionFeeMode();
    const unitsAfter = document.getElementById('pension-fee-units-after').value;
    const unitsRemoved = document.getElementById('pension-fee-units-removed').value;
    if (!txnDate || (mode === 'after' ? unitsAfter === '' : unitsRemoved === '')) {
        status.innerHTML = '<span class="msg-error">Date and the units field are required.</span>';
        return;
    }
    const priceOverride = document.getElementById('pension-fee-price').value;
    status.innerHTML = '<span class="msg-info">Saving...</span>';
    try {
        const r = await fetch(`/api/accounts/${accountId}/pension/fee`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                txn_date: txnDate,
                units_after: mode === 'after' ? parseFloat(unitsAfter) : null,
                units_removed: mode === 'removed' ? parseFloat(unitsRemoved) : null,
                unit_price: priceOverride === '' ? null : parseFloat(priceOverride),
                reminder_pending_id: _pensionFeeReminderId,
            }),
        });
        const data = await r.json();
        if (data.status === 'success') {
            status.innerHTML = `<span class="msg-success">Removed ${data.units_removed} units (cost ${data.fee_cost}).</span>`;
            _pensionFeeModal().hide();
            if (typeof window.onTransactionChanged === 'function') window.onTransactionChanged();
        } else {
            status.innerHTML = `<span class="msg-error">${escapeHtml(data.message || 'Failed.')}</span>`;
        }
    } catch (e) {
        status.innerHTML = `<span class="msg-error">${escapeHtml(e.message)}</span>`;
    }
}

function recordPensionReminder(pendingId) {
    const pending = (window.PENSION_PENDING_REMINDERS || []).find(p => p.id === pendingId);
    if (!pending) return;
    const options = { date: pending.due_date, reminderPendingId: pending.id };
    if (pending.reminder_type === 'pay_in') {
        openPensionContributionModal(window.CURRENT_ACCOUNT.id, options);
    } else {
        openPensionFeeModal(window.CURRENT_ACCOUNT.id, options);
    }
}

async function dismissPensionReminder(pendingId) {
    const status = document.getElementById('pension-reminders-status');
    status.innerHTML = '<span class="msg-info">Dismissing...</span>';
    try {
        const r = await fetch(`/api/accounts/${window.CURRENT_ACCOUNT.id}/reminders/pending/${pendingId}/dismiss`, { method: 'POST' });
        const data = await r.json();
        if (data.status === 'success') {
            location.reload();
        } else {
            status.innerHTML = `<span class="msg-error">${escapeHtml(data.message || 'Failed to dismiss.')}</span>`;
        }
    } catch (e) {
        status.innerHTML = `<span class="msg-error">${escapeHtml(e.message)}</span>`;
    }
}

document.addEventListener('DOMContentLoaded', () => {
    (window.ACCOUNT_TRANSACTIONS || []).forEach(t => { _txnCache[t.id] = t; });
    $('#pensionActivitiesTable').DataTable({
        responsive: true,
        pageLength: 25,
        order: [[0, 'desc']],
        columnDefs: [
            { responsivePriority: 1, targets: [0] },
            { responsivePriority: 2, targets: [1] },
            { responsivePriority: 3, targets: [8] },
            { responsivePriority: 4, targets: [5] },
            { responsivePriority: 5, targets: [3] },
            { responsivePriority: 6, targets: [4] },
            { responsivePriority: 7, targets: [6] },
            { responsivePriority: 8, targets: [2] },
            { responsivePriority: 9, targets: [7] },
        ],
    });
});
