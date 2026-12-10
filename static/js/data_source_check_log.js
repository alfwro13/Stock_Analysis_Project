(function () {
    'use strict';

    const IDS = { run: 'dsc-run', ticker: 'dsc-ticker', field: 'dsc-field', source: 'dsc-source', verdict: 'dsc-verdict' };
    const PARAMS = { run: 'run_id', ticker: 'ticker', field: 'field', source: 'source', verdict: 'verdict' };
    const VERDICT_LABELS = { agree: 'Agree', disagree: 'Disagree', not_compared: 'Not compared' };
    const VERDICT_CLASSES = { agree: 'positive-val', disagree: 'negative-val' };

    function el(key) { return document.getElementById(IDS[key]); }

    function pct(v) { return v == null ? '--' : (v * 100).toFixed(2) + '%'; }

    function text(value) { return value == null ? '--' : String(value); }

    function cell(tr, value, className) {
        const td = document.createElement('td');
        td.textContent = text(value);
        if (className) td.className = className;
        tr.appendChild(td);
        return td;
    }

    function messageRow(body, colspan, message) {
        body.replaceChildren();
        const td = document.createElement('td');
        td.colSpan = colspan;
        td.textContent = message;
        body.appendChild(document.createElement('tr')).appendChild(td);
    }

    function showMessage(message) {
        const box = document.getElementById('dsc-message');
        box.textContent = message || '';
        box.classList.toggle('d-none', !message);
    }

    function fillRuns(runs) {
        const select = el('run');
        const previous = select.value;
        select.replaceChildren(new Option('All runs', ''));
        runs.forEach(r => select.add(new Option('#' + r.run_id + ' (' + r.checked_on + ')', String(r.run_id))));
        select.value = previous;
        const body = document.getElementById('dsc-runs-body');
        if (!runs.length) return messageRow(body, 9, 'No runs yet.');
        body.replaceChildren();
        runs.forEach(r => {
            const tr = document.createElement('tr');
            [r.run_id, r.checked_on, r.tickers, r.compared, r.agreed, r.disagreed, r.not_compared, r.opened, r.stopped].forEach(v => cell(tr, v));
            body.appendChild(tr);
        });
    }

    function fillRows(rows) {
        const body = document.getElementById('dsc-body');
        if (!rows.length) return messageRow(body, 12, 'No check rows match.');
        body.replaceChildren();
        rows.forEach(r => {
            const tr = document.createElement('tr');
            cell(tr, r.run_id);
            cell(tr, r.checked_on);
            const link = document.createElement('a');
            link.href = '/stock/' + encodeURIComponent(r.ticker);
            link.className = 'ticker-link';
            link.textContent = r.ticker;
            tr.appendChild(document.createElement('td')).appendChild(link);
            cell(tr, r.field_label);
            cell(tr, r.source);
            cell(tr, r.as_of);
            cell(tr, r.value);
            cell(tr, r.yahoo_value);
            cell(tr, pct(r.diff));
            cell(tr, pct(r.tolerance));
            cell(tr, VERDICT_LABELS[r.verdict] || r.verdict, VERDICT_CLASSES[r.verdict]);
            cell(tr, r.notifies ? 'Yes' : 'No');
            body.appendChild(tr);
        });
    }

    function query() {
        const params = new URLSearchParams();
        Object.keys(IDS).forEach(key => {
            const value = el(key).value.trim();
            if (value) params.set(PARAMS[key], value);
        });
        return params;
    }

    async function load() {
        showMessage('');
        try {
            const res = await fetch('/api/data-sources/check/log?' + query().toString());
            const data = await res.json();
            if (!res.ok || data.status !== 'success') throw new Error('status');
            fillRuns(data.runs);
            fillRows(data.rows);
        } catch (e) {
            showMessage('Failed to load the check log.');
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const initial = new URLSearchParams(window.location.search);
        Object.keys(IDS).forEach(key => {
            const value = initial.get(PARAMS[key]);
            if (value) el(key).value = value;
        });
        document.getElementById('dsc-apply').addEventListener('click', load);
        load();
    });
})();
