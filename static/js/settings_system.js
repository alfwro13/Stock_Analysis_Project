async function triggerUpdate() {
    const btn = document.getElementById('updateBtn');
    btn.innerText = "Updating..."; btn.disabled = true;
    try {
        const job = await postJobTrigger('/api/update');
        alert(job.ok ? "Analysis initiated in the background! The system is building fresh mathematical models." : (job.message || "The server did not start the job."));
    } catch (e) { }
    setTimeout(() => { btn.innerText = "↻ Force Update Analysis Models"; btn.disabled = false; }, 15000);
}

async function runMaintenanceNow() {
    const btn = document.getElementById('maintenanceRunBtn');
    btn.innerText = "Running..."; btn.disabled = true;
    try {
        const resp = await fetch('/api/maintenance/run', { method: 'POST' });
        const data = await resp.json();
        if (data.status === 'success') {
            setBoxStatus('maintenance-dry-run-content', 'success', '✅ ' + data.message);
        } else {
            alert('Maintenance failed: ' + (data.message || 'Unknown error'));
        }
    } catch (e) {
        alert('Network error triggering maintenance.');
    }
    setTimeout(() => { btn.innerText = "▶ Run Now"; btn.disabled = false; }, 8000);
}

async function runMaintenanceDryRun() {
    const btn = document.getElementById('maintenanceDryRunBtn');
    const outputBox = document.getElementById('maintenance-dry-run-output');
    const content = document.getElementById('maintenance-dry-run-content');
    btn.innerText = "Scanning..."; btn.disabled = true;
    outputBox.classList.remove('d-none');
    content.innerText = 'Scanning file system...';
    try {
        const resp = await fetch('/api/maintenance/dry-run', { method: 'POST' });
        const data = await resp.json();
        if (data.status === 'success') {
            const r = data.results;
            const s = r.summary;
            let out = `DRY RUN — no files were deleted\n`;
            out += `Retention threshold : ${r.days_to_keep_files} days\n`;
            out += `Active tickers in DB: ${r.active_tickers_count}\n`;
            out += `─────────────────────────────────────────\n`;
            out += `Would DELETE  : ${s.delete_count} file(s)\n`;
            out += `Kept (active) : ${s.keep_active_count} file(s)\n`;
            out += `Kept (fresh)  : ${s.keep_fresh_count} file(s)\n`;
            if (r.would_delete.length > 0) {
                out += `\n── Files that WOULD be deleted ──\n`;
                r.would_delete.forEach(f => { out += `  ✗  ${f.file}  (${f.age_days}d old)\n`; });
            }
            if (r.would_keep_fresh.length > 0) {
                out += `\n── Files kept because they are not yet old enough ──\n`;
                r.would_keep_fresh.forEach(f => { out += `  ⏳  ${f.file}  (${f.reason})\n`; });
            }
            content.innerText = out;
        } else {
            content.innerText = 'Error: ' + (data.message || 'Unknown error');
        }
    } catch (e) {
        content.innerText = 'Network error during dry run.';
    }
    btn.innerText = "🔍 Dry Run"; btn.disabled = false;
}

async function fetchNetworkStatus() {
    try {
        const response = await fetch('/api/settings/network-status');
        const data = await response.json();
        const badge = document.getElementById('network-route-badge');
        const details = document.getElementById('network-route-details');
        badge.innerText = data.route;
        if (data.indicator === 'green') {
            setBoxStatus('network-route-badge', 'success', data.route);
        } else if (data.indicator === 'yellow') {
            setBoxStatus('network-route-badge', 'warning', data.route);
        } else {
            setBoxStatus('network-route-badge', 'error', data.route);
        }
        details.innerText = data.message;
    } catch (e) {
        console.error("Failed to fetch network status", e);
    }
}

async function fetchSystemChecks() {
    try {
        const data = await fetch('/api/system/checks').then(r => r.json());
        const banner = document.getElementById('system-checks-banner');
        if (!data.issues || data.issues.length === 0) { banner.hidden = true; return; }
        const hasError = data.issues.some(i => i.level === 'error');
        const colorClass = hasError ? 'macro-banner-red' : 'macro-banner-yellow';
        const icon = hasError ? '✖' : '⚠';
        const title = hasError ? 'System Errors Detected' : 'Configuration Warnings';
        const items = data.issues.map(i => `<li>${i.message}</li>`).join('');
        banner.className = `macro-banner ${colorClass} settings-health-banner`;
        banner.innerHTML = `<strong>${icon} ${title}</strong><ul class="system-checks-list">${items}</ul>`;
        banner.hidden = false;
    } catch (_) { }
}

async function testYahooIPv6() {
    const btn = document.getElementById('testIpv6Btn');
    const ipv6Addr = document.getElementById('YAHOO_IPV6_ADDRESS').value.trim();
    if (!ipv6Addr) {
        setBoxStatus('test-ipv6-msg', 'warning', "⚠️ Please enter an IPv6 address before testing.");
        return;
    }
    btn.disabled = true;
    btn.innerText = "⏳ Testing Socket...";
    setBoxStatus('test-ipv6-msg', 'info', "Negotiating IPv6 socket connection with Yahoo Finance edge nodes...");
    try {
        const response = await fetch('/api/settings/test-yahoo-ipv6', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ipv6_address: ipv6Addr })
        });
        const result = await response.json();
        if (response.ok) {
            setBoxStatus('test-ipv6-msg', 'success', result.message);
            btn.classList.add('btn-green');
            btn.classList.remove('btn-cyan', 'btn-red');
        } else {
            setBoxStatus('test-ipv6-msg', 'error', result.message);
            btn.classList.add('btn-red');
            btn.classList.remove('btn-cyan', 'btn-green');
        }
    } catch (error) {
        setBoxStatus('test-ipv6-msg', 'error', "Network Error: Could not reach the backend API to initiate the test.");
        btn.classList.add('btn-red');
        btn.classList.remove('btn-cyan', 'btn-green');
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "🧪 Test IPv6 Connection";
        btn.classList.add('btn-cyan');
        btn.classList.remove('btn-green', 'btn-red');
    }, 3000);
}

let metricsLoaded = false;

function handleDiagnosticsToggle(detailsElement) {
    if (detailsElement.open && !metricsLoaded) {
        fetchSystemMetrics();
        fetchFundamentalsFreshness();
    }
    if (detailsElement.open) {
        loadBackupStatus();
    }
}

const FUND_FRESH_STATE_LABELS = { overdue: 'Overdue', expired: 'Expired', no_dump: 'No dump' };
const FUND_FRESH_STATUS_LABELS = { green: 'OK', amber: 'Overdue', red: 'Attention' };

function fundFreshCell(text, className) {
    const td = document.createElement('td');
    td.textContent = text;
    if (className) td.className = className;
    return td;
}

function fundFreshLastRunText(run) {
    if (!run) return 'Last refresh: no run recorded yet.';
    const when = run.finished_display || run.finished_at;
    if (run.due === null) return `Last refresh: ${when}, could not list the due dumps.`;
    if (run.due === 0) return `Last refresh: ${when}, nothing due.`;
    const stopped = run.stopped_early ? `, stopped early after ${run.rate_limits} Yahoo rate limits` : '';
    return `Last refresh: ${when}, ${run.refreshed.toLocaleString()} of ${run.due.toLocaleString()} due refreshed${stopped}.`;
}

async function fetchFundamentalsFreshness() {
    const body = document.getElementById('fund-fresh-body');
    try {
        const response = await fetch('/api/system/fundamentals-freshness');
        const data = await response.json();
        if (!response.ok || data.status !== 'success') throw new Error('freshness unavailable');
        const t = data.thresholds;
        document.getElementById('fund-fresh-desc').textContent =
            `Age of each ticker's Yahoo fundamentals dump, refetched by the Quantamental Analysis Engine when due. ` +
            `Current: up to ${t.refresh_days} days; Due: up to ${t.overdue_days}; Overdue: up to ${t.max_age_days}; Expired: older. ` +
            `Tickers that are blacklisted, ignored or never sent to Yahoo are left out.` +
            (data.scope_available ? '' : ' The Market Universe is unreadable, so Other scan scope is empty and no refresh runs.');
        body.replaceChildren(...data.rows.map((row) => {
            const tr = document.createElement('tr');
            if (row.key === 'total') tr.className = 'fund-fresh-total';
            tr.append(
                fundFreshCell(row.label),
                ...['tickers', 'current', 'due', 'overdue', 'expired'].map((k) => fundFreshCell(row[k].toLocaleString(), 'sub-val-col')),
                fundFreshCell(row.no_dump.toLocaleString(), row.key === 'other' ? 'sub-val-col fund-fresh-expected' : 'sub-val-col'),
                fundFreshCell(FUND_FRESH_STATUS_LABELS[row.status], `fund-fresh-status fund-fresh-${row.status}`),
            );
            return tr;
        }));
        document.getElementById('fund-fresh-last-run').textContent = fundFreshLastRunText(data.last_run);
        const shown = data.attention.length;
        document.getElementById('fund-fresh-summary').textContent = shown < data.attention_total
            ? `Tickers needing attention (${shown} oldest of ${data.attention_total.toLocaleString()})`
            : `Tickers needing attention (${data.attention_total.toLocaleString()})`;
        document.getElementById('fund-fresh-list').replaceChildren(...data.attention.map((item) => {
            const tr = document.createElement('tr');
            tr.append(
                fundFreshCell(item.ticker),
                fundFreshCell(item.group),
                fundFreshCell(FUND_FRESH_STATE_LABELS[item.state]),
                fundFreshCell(item.age_days === null ? '—' : `${item.age_days} days`, 'sub-val-col'),
            );
            return tr;
        }));
    } catch (e) {
        console.error('Fundamentals Freshness failed to load', e);
        const tr = document.createElement('tr');
        const td = fundFreshCell('Could not load Fundamentals Freshness.');
        td.colSpan = 8;
        tr.append(td);
        body.replaceChildren(tr);
    }
}

async function fetchSystemMetrics() {
    try {
        const response = await fetch('/api/system/metrics');
        const data = await response.json();
        if (response.ok && data.status === 'success') {
            const fmt = (num) => num.toLocaleString();
            const pct = (num, denom) => denom > 0 ? ((num / denom) * 100).toFixed(1) + '%' : '0.0%';

            document.getElementById('diag-univ-total').innerText = fmt(data.universe.total);
            document.getElementById('diag-univ-idx').innerText = fmt(data.universe.index);
            document.getElementById('diag-univ-idx-sub').innerText = `SP: ${data.universe.sp500} / FTSE: ${data.universe.ftse}`;
            document.getElementById('diag-univ-ft').innerText = fmt(data.universe.freetrade);
            const idxBase = data.universe.index;
            document.getElementById('diag-cov-ss').innerText = fmt(data.universe.coverage.stock_signals);
            document.getElementById('diag-cov-ss-pct').innerText = pct(data.universe.coverage.stock_signals, idxBase);
            document.getElementById('diag-cov-qs').innerText = fmt(data.universe.coverage.quant_signals);
            document.getElementById('diag-cov-qs-pct').innerText = pct(data.universe.coverage.quant_signals, idxBase);
            document.getElementById('diag-cov-ap').innerText = fmt(data.universe.coverage.asset_profiles);
            document.getElementById('diag-cov-ap-pct').innerText = pct(data.universe.coverage.asset_profiles, idxBase);

            if (data.ml.ensemble.exists) {
                document.getElementById('diag-ml-state').innerText = `${data.ml.ensemble.size_mb} MB`;
                document.getElementById('diag-ml-sub').innerText = `${data.ml.ensemble.mtime}`;
            } else {
                document.getElementById('diag-ml-state').innerText = "Missing";
                document.getElementById('diag-ml-state').style.color = "#ff4d4d";
                document.getElementById('diag-ml-sub').innerText = "Awaiting Training";
            }
            document.getElementById('diag-ml-feat').innerText = `${data.ml.feature_count} Dimensions`;
            {
                const cov = data.ml.inference_coverage ?? 0;
                const thr = data.ml.inference_threshold ?? 0;
                const trainSz = data.ml.train_universe_size ?? 0;
                const covEl = document.getElementById('diag-ml-cov');
                const covSub = document.getElementById('diag-ml-cov-sub');
                covEl.innerText = `${cov} tickers`;
                covEl.style.color = (thr > 0 && cov < thr) ? '#ff4d4d' : '#4caf50';
                covSub.innerText = thr > 0 ? `min ${thr} (25% of ${trainSz})` : 'Threshold unknown';
            }
            document.getElementById('diag-mac-hmm').innerText = fmt(data.ml.macro_hmm_outputs);
            document.getElementById('diag-mac-rf').innerText = fmt(data.ml.macro_rf_outputs);
            document.getElementById('diag-mac-ind').innerText = fmt(data.state.macro_ind);
            const staleCount = data.ml.anomaly_stale_count || 0;
            const staleLabel = staleCount > 0 ? ` <span style="color:#ff4d4d">(${staleCount} stale)</span>` : '';
            document.getElementById('diag-anomaly-cnt').innerHTML = `${fmt(data.ml.anomaly_model_count)} Models${staleLabel}`;
            if (data.ml.anomaly_model_count === 0) document.getElementById('diag-anomaly-cnt').style.color = "#ffaa00";
            document.getElementById('diag-notes-sent').innerText = `${fmt(data.state.notes_sent)} Sent`;
            document.getElementById('diag-notes-pending').innerText = `${fmt(data.state.notes_pending)} Pending`;
            if (data.state.notes_pending > 0) document.getElementById('diag-notes-pending').style.color = "#ffaa00";
            {
                const nc = data.nextcloud_talk;
                const ncState = document.getElementById('diag-nc-state');
                document.getElementById('diag-nc-sent').innerText = `${fmt(nc.sent)} Sent`;
                ncState.innerText = nc.state === 'failing'
                    ? `Failing${nc.last_error ? ' (' + nc.last_error + ')' : ''}, ${fmt(nc.failed)} failed`
                    : (nc.state === 'ok' ? 'Working OK' : 'No messages today');
                ncState.classList.toggle('diag-failing', nc.state === 'failing');
                ncState.classList.toggle('diag-working', nc.state === 'ok');
            }
            document.getElementById('diag-mcp-apps').innerText = `${fmt(data.mcp.connected_apps)} Connected`;
            document.getElementById('diag-mcp-pending').innerText = `${fmt(data.mcp.pending_requests)} Pending, window ${data.mcp.pairing_open ? 'open' : 'closed'}`;
            document.getElementById('diag-mcp-requests').innerText = fmt(data.mcp.requests_24h);
            document.getElementById('diag-mcp-refused').innerText = `${fmt(data.mcp.refused_24h)} Refused`;

            document.getElementById('diag-db-size').innerText = `${data.infra.db_size_mb} MB`;
            document.getElementById('diag-hist-size').innerText = `${data.infra.hist_size_mb} MB`;
            document.getElementById('diag-hist-cnt').innerText = `${fmt(data.infra.hist_cnt)} Files`;
            document.getElementById('diag-intra-size').innerText = `${data.infra.intra_size_mb} MB`;
            document.getElementById('diag-intra-cnt').innerText = `${fmt(data.infra.intra_cnt)} Files`;
            document.getElementById('diag-fund-cnt').innerText = `${fmt(data.universe.fundamentals_files)} Files`;
            document.getElementById('diag-json-port').innerText = `${fmt(data.universe.json_trackers.portfolio)} Items`;
            document.getElementById('diag-json-watch').innerText = `${fmt(data.universe.json_trackers.watchlist)} Items`;
            document.getElementById('diag-json-bl').innerText = `${fmt(data.universe.json_trackers.blacklist)} Items`;

            document.getElementById('diag-cpu').innerText = data.infra.cpu.join(', ');
            document.getElementById('diag-disk-tot').innerText = `${data.infra.disk_total_gb} GB`;
            document.getElementById('diag-disk-used').innerText = `${data.infra.disk_used_gb} GB`;
            document.getElementById('diag-disk-pct').innerText = `${data.infra.disk_pct}% Used`;

            {
                const m = data.memory;
                const mib = v => (v === null || v === undefined) ? 'n/a' : `${fmt(Math.round(v))} MiB`;
                document.getElementById('diag-mem-rss').innerText = mib(m.rss_mib);
                document.getElementById('diag-mem-rss-sub').innerText = `Anon ${mib(m.rss_anon_mib)}, File ${mib(m.rss_file_mib)}, THP ${mib(m.anon_huge_mib)}`;
                document.getElementById('diag-mem-peak').innerText = mib(m.rss_peak_mib);
                document.getElementById('diag-mem-peak-sub').innerText = `Up ${m.uptime_hours.toFixed(1)} h, ${m.threads ?? 'n/a'} threads`;
                document.getElementById('diag-mem-avail').innerText = mib(m.available_mib);
                document.getElementById('diag-mem-avail-sub').innerText = `of ${mib(m.total_mib)}`;
                document.getElementById('diag-mem-alloc').innerText = `glibc free ${mib(m.glibc_free_held_mib)}`;
                document.getElementById('diag-mem-alloc-sub').innerText = `Arrow ${mib(m.arrow_mib)} (${m.arrow_backend ?? 'n/a'})`;
            }

            if (data.scheduler_last_runs) {
                const sortMap = data.scheduler_last_runs_sort || {};
                document.querySelectorAll('[data-sched-key]').forEach(td => {
                    const key = td.getAttribute('data-sched-key');
                    const val = data.scheduler_last_runs[key];
                    td.dataset.sort = sortMap[key] || '';
                    if (val && val !== 'Never') {
                        td.innerText = val;
                        td.style.color = '';
                    } else {
                        td.innerText = 'Never';
                        td.style.color = '#666';
                    }
                });
            }

            document.getElementById('metrics-loading').classList.add('d-none');
            document.getElementById('metrics-content').classList.remove('d-none');
            metricsLoaded = true;
        } else {
            document.getElementById('metrics-loading').innerText = "❌ Failed to load diagnostics.";
            document.getElementById('metrics-loading').classList.replace('msg-cyan', 'msg-error');
        }
    } catch (error) {
        document.getElementById('metrics-loading').innerText = "❌ Network error fetching diagnostics.";
        document.getElementById('metrics-loading').classList.replace('msg-cyan', 'msg-error');
    }
}

let schedulerRunHistoryTable = null;

async function openSchedulerRunHistory(jobId, label) {
    const title = document.getElementById('schedulerRunHistoryTitle');
    const body = document.getElementById('schedulerRunHistoryBody');
    if (schedulerRunHistoryTable) {
        schedulerRunHistoryTable.destroy();
        schedulerRunHistoryTable = null;
    }
    title.textContent = `${label} — Last 20 Runs`;
    body.innerHTML = '<tr><td colspan="6" class="text-muted">Loading run history…</td></tr>';
    bootstrap.Modal.getOrCreateInstance(document.getElementById('schedulerRunHistoryModal')).show();

    try {
        const response = await fetch(`/api/system/scheduler-jobs/${encodeURIComponent(jobId)}/runs`, { cache: 'no-store' });
        const data = await response.json();
        if (!response.ok || data.status !== 'success') {
            body.innerHTML = `<tr><td colspan="6" class="text-danger">${escapeHtml(data.message || 'Failed to load run history.')}</td></tr>`;
            return;
        }
        if (!data.runs.length) {
            body.innerHTML = '<tr><td colspan="6" class="text-muted">No completed runs have been recorded yet.</td></tr>';
            return;
        }
        body.innerHTML = data.runs.map(run => {
            const source = run.trigger_source === 'manual' ? 'Manual' : 'Scheduled';
            const statusClass = run.status === 'success' ? 'text-bg-success' : 'text-bg-danger';
            const status = run.status === 'success' ? 'Success' : 'Error';
            return `<tr>
                <td class="font-monospace">${escapeHtml(run.started_at_display)}</td>
                <td class="font-monospace">${escapeHtml(run.finished_at_display)}</td>
                <td>${escapeHtml(formatDuration(run.duration_sec))}</td>
                <td>${source}</td>
                <td><span class="badge ${statusClass}">${status}</span></td>
                <td class="text-break">${escapeHtml(run.error_detail || '—')}</td>
            </tr>`;
        }).join('');
        schedulerRunHistoryTable = $('#schedulerRunHistoryTable').DataTable({
            responsive: true,
            pageLength: 20,
            lengthChange: false,
            searching: false,
            info: false,
            order: [],
            columnDefs: [
                { responsivePriority: 1, targets: [0, 2, 4] },
                { responsivePriority: 2, targets: [1, 3] },
                { responsivePriority: 3, targets: 5 }
            ]
        });
    } catch (error) {
        body.innerHTML = '<tr><td colspan="6" class="text-danger">Network error while loading run history.</td></tr>';
    }
}

document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.scheduler-job-history-btn').forEach(button => {
        button.addEventListener('click', () => openSchedulerRunHistory(button.dataset.jobId, button.dataset.jobLabel));
        button.addEventListener('keydown', event => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                button.click();
            }
        });
    });
});

let _schedSortAsc = true;
function sortSchedulerMatrix() {
    const tbody = document.querySelector('#scheduler-matrix tbody');
    if (!tbody) return;
    _schedSortAsc = !_schedSortAsc;
    const dir = _schedSortAsc ? 1 : -1;
    Array.from(tbody.rows)
        .sort((a, b) => {
            const av = a.querySelector('[data-sched-key]')?.dataset.sort || '';
            const bv = b.querySelector('[data-sched-key]')?.dataset.sort || '';
            return av === bv ? 0 : (av > bv ? dir : -dir);
        })
        .forEach(r => tbody.appendChild(r));
    const arrow = document.getElementById('sched-sort-arrow');
    if (arrow) arrow.textContent = _schedSortAsc ? '▲' : '▼';
}

const DS_LIMIT_LABELS = {
    calls_per_minute: ['Calls per minute', 'Most requests the app sends to this source in one minute.'],
    rows_per_day: ['Rows per day', 'Most rows the app downloads from this source in one day.'],
    concurrent_downloads: ['Concurrent downloads', 'Most downloads that may run at the same time.'],
};
const DS_WARNING_TEXT = {
    cooldown: 'Refused requests',
    key_refused: 'API key refused',
    layout: 'Page layout may have changed',
};

let _dsRows = [];

function _dsEl(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = text;
    if (className) el.className = className;
    return el;
}

function _dsStateClass(state) {
    if (state === 'ok') return 'text-success';
    if (state === 'disabled') return 'text-muted';
    return 'text-warning';
}

function _dsHasRows(row) {
    return !!(row.settings && 'rows_per_day' in row.settings);
}

function _dsLimitInput(row, key) {
    const wrap = _dsEl('div', null, 'form-group mb-10');
    const id = 'ds-' + row.source + '-' + key;
    const label = _dsEl('label');
    label.htmlFor = id;
    const meta = DS_LIMIT_LABELS[key] || [key, ''];
    const range = (row.limit_ranges || {})[key] || [0, 1000000];
    const abbr = _dsEl('abbr', meta[0]);
    abbr.title = meta[1] + (range[0] === 0 ? ' 0 = no limit.' : '');
    label.appendChild(abbr);
    const input = _dsEl('input', null, 'form-control');
    input.type = 'number';
    input.id = id;
    input.step = '1';
    input.min = range[0];
    input.max = range[1];
    input.value = row.settings[key];
    input.dataset.dsSource = row.source;
    input.dataset.dsKey = key;
    wrap.appendChild(label);
    wrap.appendChild(input);
    return wrap;
}

function _dsRenderPanel(row) {
    const panel = _dsEl('div', null, 'mb-15');
    const head = _dsEl('h5', row.label + ' ', 'settings-panel-header text-cyan');
    head.appendChild(_dsEl('span', row.state, _dsStateClass(row.state)));
    panel.appendChild(head);
    if (!row.settings) {
        panel.appendChild(_dsEl('p', 'Always on, with built-in request pacing.', 'settings-desc-sm mb-10'));
    }
    const lines = [];
    if (row.state === 'cooling down') {
        lines.push('Cooling down until ' + (row.cooldown_until || '--') + (row.cooldown_reason ? ' (' + row.cooldown_reason + ')' : ''));
    }
    lines.push('Last success: ' + (row.last_success || '--'));
    if (row.key_refused_at) lines.push('API key refused at: ' + row.key_refused_at);
    const t = row.today || {};
    let today = 'Today: ' + (t.calls || 0) + ' calls, ' + (t.ok || 0) + ' ok, ' + (t.failed || 0) + ' failed, ' + (t.rate_limited || 0) + ' rate-limited';
    if (_dsHasRows(row)) today += ', ' + (t.rows || 0) + ' rows';
    lines.push(today);
    lines.forEach(text => panel.appendChild(_dsEl('p', text, 'settings-desc-sm mb-5')));
    (row.warnings || []).forEach(kind => {
        panel.appendChild(_dsEl('p', '⚠️ ' + (DS_WARNING_TEXT[kind] || kind), 'settings-desc-sm text-warning mb-5'));
    });
    if (row.settings) {
        const enabledWrap = _dsEl('div', null, 'checkbox-group');
        const cb = _dsEl('input');
        cb.type = 'checkbox';
        cb.id = 'ds-' + row.source + '-enabled';
        cb.checked = !!row.settings.enabled;
        cb.dataset.dsSource = row.source;
        cb.dataset.dsKey = 'enabled';
        const lab = _dsEl('label', 'Enabled');
        lab.htmlFor = cb.id;
        enabledWrap.appendChild(cb);
        enabledWrap.appendChild(lab);
        panel.appendChild(enabledWrap);
        Object.keys(row.settings).filter(k => k !== 'enabled').forEach(k => panel.appendChild(_dsLimitInput(row, k)));
    }
    return panel;
}

function _dsRenderDiagnostics(rows) {
    const body = document.getElementById('diag-data-sources-body');
    if (!body) return;
    body.replaceChildren();
    rows.forEach(row => {
        const t = row.today || {};
        const tr = document.createElement('tr');
        [row.label, row.state, row.last_success || '--', t.calls || 0, t.failed || 0, t.rate_limited || 0, row.cooldown_until || '--']
            .forEach((v, i) => tr.appendChild(_dsEl('td', v, i === 1 ? _dsStateClass(row.state) : '')));
        body.appendChild(tr);
    });
}

function _dsDisagreementCells(row) {
    const pct = v => (v == null ? '--' : (v * 100).toFixed(2) + '%');
    return [row.ticker, row.field_label, row.source, row.as_of || '--', row.value, row.yahoo_value, pct(row.diff), pct(row.tolerance), row.opened_at];
}

function loadDataSourceDisagreements() {
    const body = document.getElementById('diag-data-source-disagreements-body');
    if (!body) return Promise.resolve();
    return fetch('/api/data-sources/check/disagreements')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            body.replaceChildren();
            if (!data.rows.length) {
                const td = _dsEl('td', 'No open disagreements.');
                td.colSpan = 9;
                body.appendChild(document.createElement('tr')).appendChild(td);
                return;
            }
            data.rows.forEach(row => {
                const tr = document.createElement('tr');
                _dsDisagreementCells(row).forEach(v => tr.appendChild(_dsEl('td', v == null ? '--' : v)));
                body.appendChild(tr);
            });
        })
        .catch(() => {
            body.replaceChildren();
            const td = _dsEl('td', 'Failed to load disagreements.', 'text-danger');
            td.colSpan = 9;
            body.appendChild(document.createElement('tr')).appendChild(td);
        });
}

function _dsSyncUsageSelect(rows) {
    const select = document.getElementById('data-sources-usage-select');
    if (!select) return;
    if (select.options.length === rows.length) return;
    const previous = select.value;
    select.replaceChildren();
    rows.forEach(r => select.add(new Option(r.label, r.source)));
    if (previous && rows.some(r => r.source === previous)) select.value = previous;
    loadDataSourceUsage();
}

function loadDataSources() {
    return fetch('/api/data-sources/status')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            _dsRows = data.sources || [];
            const container = document.getElementById('data-sources-panels');
            const edits = {};
            if (container && settingsMainDirty) {
                container.querySelectorAll('[data-ds-key]').forEach(el => { edits[el.id] = el.type === 'checkbox' ? el.checked : el.value; });
            }
            if (container) container.replaceChildren(..._dsRows.map(_dsRenderPanel));
            Object.keys(edits).forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                if (el.type === 'checkbox') el.checked = edits[id]; else el.value = edits[id];
            });
            _dsRenderDiagnostics(_dsRows);
            loadDataSourceDisagreements();
            _dsSyncUsageSelect(_dsRows);
        })
        .catch(() => {
            const container = document.getElementById('data-sources-panels');
            if (container) container.replaceChildren(_dsEl('p', 'Failed to load data sources.', 'text-danger'));
        });
}

function _dsUsageCell(tr, value, className) {
    tr.appendChild(_dsEl('td', value, className));
}

function loadDataSourceUsage() {
    const select = document.getElementById('data-sources-usage-select');
    const container = document.getElementById('data-sources-usage-container');
    if (!select || !container || !select.value) return;
    const source = select.value;
    const row = _dsRows.find(r => r.source === source) || {};
    const isYahoo = source === 'yahoo';
    const withRows = _dsHasRows(row);
    fetch('/api/data-sources/' + encodeURIComponent(source) + '/stats')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'success') throw new Error('status');
            if (!data.rows || data.rows.length === 0) {
                container.replaceChildren(_dsEl('p', 'No data yet — stats are recorded as ' + (row.label || source) + ' requests are made.', 'text-muted'));
                return;
            }
            const table = _dsEl('table', null, 'table table-hover table-sm w-100');
            const trh = document.createElement('tr');
            ['Date', 'Total', 'IPv4', 'IPv6', 'Rate-limited', 'Failed'].forEach(h => trh.appendChild(_dsEl('th', h)));
            if (isYahoo) {
                const th = document.createElement('th');
                const abbr = _dsEl('abbr', 'yfinance-logged');
                abbr.title = 'ERROR-level lines yfinance itself logged (e.g. a ticker with no data for the requested range, a 404 on a module Yahoo does not support for that instrument) without raising an exception — so the request did not count as a failure above.';
                th.appendChild(abbr);
                trh.appendChild(th);
            }
            if (withRows) trh.appendChild(_dsEl('th', 'Rows'));
            const thead = document.createElement('thead');
            thead.appendChild(trh);
            const tbody = document.createElement('tbody');
            data.rows.forEach(r => {
                const tr = _dsEl('tr', null, 'data-source-stats-row-clickable');
                tr.title = 'Click to view usage detail chart';
                tr.dataset.dsSource = source;
                tr.dataset.dsDate = r.date;
                _dsUsageCell(tr, r.date);
                _dsUsageCell(tr, r.total_calls);
                _dsUsageCell(tr, r.ipv4_calls);
                _dsUsageCell(tr, r.ipv6_calls);
                _dsUsageCell(tr, r.rate_limited, r.rate_limited > 0 ? 'text-warning' : '');
                _dsUsageCell(tr, r.failed, r.failed > 0 ? 'text-danger' : '');
                if (isYahoo) _dsUsageCell(tr, r.lib_logged_errors, r.lib_logged_errors > 0 ? 'text-warning' : '');
                if (withRows) _dsUsageCell(tr, r.rows);
                tbody.appendChild(tr);
            });
            table.appendChild(thead);
            table.appendChild(tbody);
            container.replaceChildren(table);
        })
        .catch(() => {
            container.replaceChildren(_dsEl('p', 'Failed to load API stats.', 'text-danger'));
        });
}

function _dsShowMessage(elId, type, text) {
    setBoxStatus(elId, type, '');
    document.getElementById(elId).textContent = text;
}

async function _dsReadMessage(res) {
    let body = {};
    try { body = await res.json(); } catch (e) { body = {}; }
    const text = body.message || body.detail;
    return typeof text === 'string' ? text : (res.ok ? 'Done.' : 'Request failed.');
}

function collectDataSources() {
    const section = {};
    _dsRows.filter(r => r.settings).forEach(r => {
        const cfg = {};
        Object.keys(r.settings).forEach(k => {
            const el = document.getElementById('ds-' + r.source + '-' + k);
            if (el) cfg[k] = k === 'enabled' ? el.checked : Number(el.value);
        });
        section[r.source] = cfg;
    });
    return Object.keys(section).length ? section : null;
}

async function testDataSourceKey(source) {
    const msgId = 'data-source-key-' + source + '-msg';
    _dsShowMessage(msgId, 'info', 'Testing...');
    try {
        const res = await stepUpFetch('/api/data-sources/' + encodeURIComponent(source) + '/test-key', { method: 'POST' });
        _dsShowMessage(msgId, res.ok ? 'success' : 'error', await _dsReadMessage(res));
        await loadDataSources();
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

async function saveDataSourceKeys() {
    const failed = [];
    for (const el of document.querySelectorAll('[data-ds-key-input]')) {
        const source = el.dataset.dsKeyInput;
        const id = 'data-source-key-' + source;
        if (secretValue(id) === '' && !secretClear(id)) continue;
        const msgId = id + '-msg';
        _dsShowMessage(msgId, 'info', 'Saving...');
        try {
            const res = await stepUpFetch('/api/data-sources/' + encodeURIComponent(source) + '/api-key', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ api_key: secretValue(id), clear: secretClear(id) }),
            });
            const text = await _dsReadMessage(res);
            _dsShowMessage(msgId, res.ok ? 'success' : 'error', text);
            if (res.ok) markSecretSaved(id); else failed.push(source + ': ' + text);
        } catch (e) {
            _dsShowMessage(msgId, 'error', 'Request failed.');
            failed.push(source + ': request failed.');
        }
    }
    await loadDataSources();
    return failed.length ? { ok: false, message: failed.join('; ') } : { ok: true };
}

registerSaveGroup('data-source-keys', 'Data Sources API keys', saveDataSourceKeys);

async function runDataSourceCollector() {
    const msgId = 'data-source-collector-msg';
    try {
        const job = await postJobTrigger('/api/data-sources/collector/run');
        _dsShowMessage(msgId, job.ok ? 'success' : 'error', job.message || (job.ok ? 'Started.' : 'The server did not start the job.'));
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

async function runDataSourceCheck() {
    const msgId = 'data-source-check-msg';
    try {
        const job = await postJobTrigger('/api/data-sources/check/run');
        _dsShowMessage(msgId, job.ok ? 'success' : 'error', job.message || (job.ok ? 'Started.' : 'The server did not start the job.'));
    } catch (e) {
        _dsShowMessage(msgId, 'error', 'Request failed.');
    }
}

document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('data-sources-usage-select');
    if (select) select.addEventListener('change', loadDataSourceUsage);
    const usage = document.getElementById('data-sources-usage-container');
    if (usage) {
        usage.addEventListener('click', event => {
            const tr = event.target.closest('tr[data-ds-date]');
            if (!tr) return;
            window.open('/data-sources/usage?source=' + encodeURIComponent(tr.dataset.dsSource) + '&date=' + encodeURIComponent(tr.dataset.dsDate), '_blank');
        });
    }
    document.querySelectorAll('[data-ds-test-key]').forEach(btn => {
        btn.addEventListener('click', () => testDataSourceKey(btn.dataset.dsTestKey));
    });
    const collectorRun = document.getElementById('data-source-collector-run');
    if (collectorRun) collectorRun.addEventListener('click', runDataSourceCollector);
    const checkRun = document.getElementById('data-source-check-run');
    if (checkRun) checkRun.addEventListener('click', runDataSourceCheck);
    const checkAfter = document.getElementById('DATA_SOURCE_CHECK_AFTER_COLLECTOR');
    if (checkAfter) checkAfter.addEventListener('change', () => {
        document.getElementById('DATA_SOURCE_CHECK_TIME_GROUP').classList.toggle('d-none', checkAfter.checked);
    });
});

document.addEventListener('DOMContentLoaded', () => {
    fetchNetworkStatus();
    setInterval(fetchNetworkStatus, 10000);
    fetchSystemChecks();
    loadDataSources();
});
