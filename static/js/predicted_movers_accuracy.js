function _pmaPct(value) {
    return value != null ? `${(Number(value) * 100).toFixed(1)}%` : '—';
}

function _pmaMessage(id, cols, text, cls = 'text-muted') {
    document.getElementById(id).innerHTML = `<tr><td colspan="${cols}" class="text-center p-4 ${cls}">${text}</td></tr>`;
}

function _pmaMarketRow(row, first, count) {
    const period = row.first_date ? `${row.first_date} / ${row.last_date}` : '—';
    return `<tr>
        <td class="tm-th-left">${escapeHtml(row.exchange)}</td>
        <td class="tm-th-left">${escapeHtml(first)}</td>
        <td class="tm-th-right">${_pmaPct(row.inside)}</td>
        <td class="tm-th-right">${_pmaPct(row.below_q10)}</td>
        <td class="tm-th-right">${_pmaPct(row.above_q90)}</td>
        <td class="tm-th-right">${escapeHtml(count)}</td>
        <td class="tm-th-right">${row.dates}</td>
        <td class="tm-th-right">${row.independent_periods || (row.dates ? 'under 1' : 0)}</td>
        <td class="tm-th-right tm-th-dimmed">${escapeHtml(period)}</td>
    </tr>`;
}

function _pmaRenderTraining(rows) {
    if (!rows.length) {
        _pmaMessage('pma-training', 9, 'Not measured yet — Global Model Training (Walk-Forward) fills this table at its next run.');
        return;
    }
    document.getElementById('pma-training').innerHTML = rows
        .map(row => _pmaMarketRow(row, row.trained_local, Number(row.rows).toLocaleString())).join('');
}

function _pmaRenderLive(rows) {
    if (!rows.length) {
        _pmaMessage('pma-live', 9, 'No ranges logged yet — Daily ML Inference logs them on weekday nights.');
        return;
    }
    document.getElementById('pma-live').innerHTML = rows.map(row => _pmaMarketRow(
        row, row.models === 'current' ? 'Current' : 'Earlier', `${row.resolved} checked, ${row.pending} pending`,
    )).join('');
}

function _pmaRenderTickers(rows) {
    document.getElementById('pma-count').textContent = `(${rows.length})`;
    if (!rows.length) {
        _pmaMessage('pma-tbody', 7, 'No ranges logged yet.');
        return;
    }
    document.getElementById('pma-tbody').innerHTML = rows.map(row => `<tr>
        <td class="tm-th-left"><a href="/stock/${encodeURIComponent(row.ticker)}" class="ticker-link">${escapeHtml(row.ticker)}</a></td>
        <td class="tm-th-left">${escapeHtml(row.company_name || '—')}</td>
        <td class="tm-th-right">${row.resolved}</td>
        <td class="tm-th-right">${row.inside}</td>
        <td class="tm-th-right">${row.below}</td>
        <td class="tm-th-right">${row.above}</td>
        <td class="tm-th-right">${row.pending}</td>
    </tr>`).join('');
}

function _pmaLoad() {
    const scope = document.querySelector('input[name="pma-scope"]:checked').value;
    fetch(`/api/predicted-movers/accuracy?scope=${encodeURIComponent(scope)}`)
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error(data.message || 'Failed to load');
            _pmaRenderTraining(data.training);
            _pmaRenderLive(data.live);
            _pmaRenderTickers(data.by_ticker);
        })
        .catch(() => {
            [['pma-training', 9], ['pma-live', 9], ['pma-tbody', 7]].forEach(([id, cols]) => _pmaMessage(id, cols, 'Failed to load accuracy data.', 'text-danger'));
        });
}

document.addEventListener('DOMContentLoaded', () => {
    _pmaLoad();
    document.querySelectorAll('input[name="pma-scope"]').forEach(el => el.addEventListener('change', _pmaLoad));
});
