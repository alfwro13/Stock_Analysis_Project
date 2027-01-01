/* Forensic Screener — all Jinja values injected via window.FORENSIC_CFG */
(function () {
    'use strict';

    let _allResults = [];
    let _activeFilter = 'portfolio';

    function unsuited(r, model) {
        return (r.unsuited_models || []).includes(model);
    }

    function fscoreBadge(r) {
        const v = r.piotroski_f_score;
        if (v === null || v === undefined) return '<span class="text-secondary">N/A</span>';
        const n = parseInt(v, 10);
        const checks = r.piotroski_checks;
        const text = checks ? `${n} of ${parseInt(checks, 10)}` : `${n}`;
        if (!checks || unsuited(r, 'piotroski')) return `<span class="text-secondary">${text}</span>`;
        const cls = r.flag_piotroski ? 'bg-danger' : (9 * n >= 7 * checks ? 'bg-success' : 'bg-warning text-dark');
        return `<span class="badge ${cls}">${text}</span>`;
    }

    function altmanCell(r) {
        const v = r.altman_z_score;
        if (v === null || v === undefined) return '<span class="text-secondary">N/A</span>';
        const f = parseFloat(v);
        if (r.flag_altman === null || unsuited(r, 'altman')) return `<span class="text-secondary">${f.toFixed(2)}</span>`;
        const cls = r.flag_altman ? 'text-danger' : (f > 2.6 ? 'text-success' : 'text-warning');
        return `<span class="${cls} fw-semibold">${f.toFixed(2)}</span>`;
    }

    function beneishCell(r) {
        const v = r.beneish_m_score;
        if (v === null || v === undefined) return '<span class="text-secondary">N/A</span>';
        const f = parseFloat(v);
        if (r.flag_beneish === null || unsuited(r, 'beneish')) return `<span class="text-secondary">${f.toFixed(3)}</span>`;
        const cls = r.flag_beneish ? 'text-danger' : (f > -2.22 ? 'text-warning' : 'text-success');
        return `<span class="${cls} fw-semibold">${f.toFixed(3)}</span>`;
    }

    function flagBadges(r) {
        if (r.flag_piotroski === null) return '<span class="text-secondary small">Not judged yet</span>';
        if (r.industry_unknown) return '<span class="text-secondary small">Industry unknown</span>';
        if ([r.piotroski_f_score, r.altman_z_score, r.beneish_m_score].every(v => v === null || v === undefined)) return '<span class="text-secondary small">No score</span>';
        const badges = [];
        if (r.flag_piotroski) badges.push('<span class="badge bg-danger me-1">F weak</span>');
        if (r.flag_altman)    badges.push('<span class="badge bg-danger me-1">Z&lt;1.1</span>');
        if (r.flag_beneish)   badges.push('<span class="badge bg-warning text-dark me-1">M&gt;-1.78</span>');
        if (!badges.length && (r.unsuited_models || []).length === 3) return '<span class="text-secondary small">Not suited</span>';
        return badges.length ? badges.join('') : '<span class="text-success small">&#10003; Clean</span>';
    }

    function applyFilter(results, filter) {
        if (filter === 'all') return results;
        return results.filter(r => r.source === filter);
    }

    function updateFilterButtons(active) {
        ['portfolio', 'watchlist', 'all'].forEach(f => {
            const btn = document.getElementById('filter-' + f);
            if (!btn) return;
            btn.classList.toggle('active', f === active);
            btn.classList.toggle('btn-secondary', f === active);
            btn.classList.toggle('btn-outline-secondary', f !== active);
        });
    }

    function renderTable(results) {
        const loading = document.getElementById('forensic-loading');
        const empty   = document.getElementById('forensic-empty');
        const table   = document.getElementById('forensic-table');
        const tbody   = document.getElementById('forensic-tbody');

        if (loading) loading.classList.add('d-none');

        if (!results || !results.length) {
            if (empty) empty.classList.remove('d-none');
            if (table) table.classList.add('d-none');
            return;
        }

        if (empty) empty.classList.add('d-none');
        if (table) table.classList.remove('d-none');

        tbody.innerHTML = results.map(r => `
            <tr>
                <td><a href="/stock/${escapeHtml(r.ticker)}" class="text-decoration-none fw-bold">${escapeHtml(r.ticker)}</a></td>
                <td>${escapeHtml(r.company_name)}</td>
                <td><span class="text-secondary small">${escapeHtml(r.sector)}</span></td>
                <td>${fscoreBadge(r)}${r.statements_source ? ` <span class="badge-source-fallback">${escapeHtml(r.statements_source)}</span>` : ''}</td>
                <td>${altmanCell(r)}</td>
                <td>${beneishCell(r)}</td>
                <td>${flagBadges(r)}</td>
                <td class="text-secondary small">${escapeHtml(r.forensic_period_end || '—')}</td>
                <td class="text-secondary small">${escapeHtml(r.forensic_last_updated || '—')}</td>
            </tr>`).join('');
    }

    window.setFilter = function (filter) {
        _activeFilter = filter;
        updateFilterButtons(filter);
        renderTable(applyFilter(_allResults, filter));
    };

    function loadScores() {
        fetch('/api/forensic-scores')
            .then(r => r.json())
            .then(d => {
                _allResults = d.results || [];
                updateFilterButtons(_activeFilter);
                renderTable(applyFilter(_allResults, _activeFilter));
            })
            .catch(() => {
                const loading = document.getElementById('forensic-loading');
                if (loading) loading.textContent = 'Failed to load scores.';
            });
    }

    function triggerJob(endpoint, btnId, label) {
        const btn = document.getElementById(btnId);
        if (btn) { btn.disabled = true; btn.textContent = 'Running…'; }
        fetch(endpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' } })
            .then(r => r.json())
            .then(d => {
                if (btn) { btn.disabled = false; btn.textContent = label; }
                const msg = d.message || 'Triggered. Check System Notifications for progress.';
                alert(msg);
            })
            .catch(() => {
                if (btn) { btn.disabled = false; btn.textContent = label; }
                alert('Request failed. Check System Notifications.');
            });
    }

    document.addEventListener('DOMContentLoaded', function () {
        updateFilterButtons(_activeFilter);
        loadScores();

        const btnFetch = document.getElementById('btn-run-fetch');
        if (btnFetch) {
            btnFetch.addEventListener('click', function () {
                triggerJob('/api/forensic-scores/run-fetch', 'btn-run-fetch', 'Run Now');
            });
        }

        const btnScore = document.getElementById('btn-run-score');
        if (btnScore) {
            btnScore.addEventListener('click', function () {
                triggerJob('/api/forensic-scores/run-score', 'btn-run-score', 'Run Now');
                setTimeout(loadScores, 10000);
            });
        }
    });
}());
