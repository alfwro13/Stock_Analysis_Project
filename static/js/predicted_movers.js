function _pmPrice(value) {
    return value != null ? Number(value).toFixed(2) : '—';
}

function _pmRenderTable(results) {
    const tbody = document.getElementById('pm-tbody');
    document.getElementById('pm-count').textContent = `(${results.length})`;
    if (!results.length) {
        tbody.innerHTML = '<tr><td colspan="8" class="text-center p-4 text-muted">No ranges yet — Daily ML Inference writes them on weekday nights.</td></tr>';
        return;
    }
    tbody.innerHTML = results.map(row => `<tr>
            <td class="tm-th-left"><a href="/stock/${encodeURIComponent(row.ticker)}" class="ticker-link">${escapeHtml(row.ticker)}</a></td>
            <td class="tm-th-left">${escapeHtml(row.company_name || '—')}</td>
            <td class="tm-th-right">${_pmPrice(row.current_price)} ${escapeHtml(row.currency || '')}</td>
            <td class="tm-th-right">${_pmPrice(row.close_price)}</td>
            <td class="tm-th-right">${_pmPrice(row.price_q10)}</td>
            <td class="tm-th-right">${_pmPrice(row.price_q90)}</td>
            <td class="tm-th-right">${row.hist_vol_20 != null ? `${(Number(row.hist_vol_20) * 100).toFixed(0)}%` : '—'}</td>
            <td class="tm-th-right tm-th-dimmed">${escapeHtml(row.quant_signals_date || '')}</td>
        </tr>`).join('');
}

function _pmLoad() {
    const scope = document.querySelector('input[name="pm-scope"]:checked').value;
    fetch(`/api/predicted-movers/ranges?scope=${encodeURIComponent(scope)}`)
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error(data.message || 'Failed to load');
            _pmRenderTable(data.results);
        })
        .catch(() => {
            document.getElementById('pm-tbody').innerHTML = '<tr><td colspan="8" class="text-center p-4 text-danger">Failed to load the ranges.</td></tr>';
        });
}

document.addEventListener('DOMContentLoaded', () => {
    _pmLoad();
    document.querySelectorAll('input[name="pm-scope"]').forEach(el => el.addEventListener('change', _pmLoad));
});
