(function () {
    'use strict';

    const STORAGE_KEY = 'sector_performance_panel';
    const CHOICES = {
        view: ['heatmap', 'rotation', 'table'],
        period: ['change_pct', 'perf_week', 'perf_month', 'perf_quarter', 'perf_half', 'perf_year', 'perf_ytd'],
        level: ['sector', 'industry'],
    };
    const PERIOD_LABELS = {
        change_pct: 'Day', perf_week: 'Week', perf_month: 'Month', perf_quarter: 'Quarter',
        perf_half: 'Half year', perf_year: 'Year', perf_ytd: 'Year to date',
    };
    const PERIOD_YEARS = { change_pct: 1 / 252, perf_week: 5 / 252, perf_month: 1 / 12, perf_quarter: 0.25, perf_half: 0.5, perf_year: 1 };
    const FULL_COLOUR_YEAR = 0.4;
    const HELP = {
        heatmap: 'Block size is market value, colour is the return. Select a sector to zoom into its industries, and the bar at the top to go back.',
        rotation: 'Each bubble is a sector, sized by market value. Across: its quarter against the whole US market; up: its month. Sectors tend to move clockwise, from Improving through Leading and Weakening to Lagging. The line behind a bubble is its path over the last sessions and grows as sessions are stored.',
        table: 'Returns are shaded by size, each period on its own scale.',
    };
    const QUADRANTS = [
        { name: 'Leading', colour: '#3fb950', x: 1, y: 1 },
        { name: 'Weakening', colour: '#e3b341', x: 1, y: -1 },
        { name: 'Lagging', colour: '#f85149', x: -1, y: -1 },
        { name: 'Improving', colour: '#58a6ff', x: -1, y: 1 },
    ];
    const POLL_MS = 5 * 60 * 1000;
    const UNCLASSIFIED = 'Other industries';

    const choice = loadChoice();
    let data = null;
    let table = null;
    let heatmapLevel = '';
    let drawnView = null;

    function loadChoice() {
        let saved = {};
        try { saved = JSON.parse(localStorage.getItem(STORAGE_KEY)) || {}; } catch (e) { saved = {}; }
        const out = {};
        Object.keys(CHOICES).forEach(key => { out[key] = CHOICES[key].includes(saved[key]) ? saved[key] : CHOICES[key][0]; });
        return out;
    }

    function saveChoice() {
        try { localStorage.setItem(STORAGE_KEY, JSON.stringify(choice)); } catch (e) { /* private browsing: the choice lasts for this visit */ }
    }

    const byId = id => document.getElementById(id);
    const known = value => value !== null && value !== undefined;

    function percent(value, digits) {
        if (!known(value)) return '—';
        return (value > 0 ? '+' : '') + (value * 100).toFixed(digits === undefined ? 2 : digits) + '%';
    }

    function dollars(value) {
        if (!known(value)) return '—';
        if (value >= 1e12) return '$' + (value / 1e12).toFixed(2) + 'T';
        if (value >= 1e9) return '$' + (value / 1e9).toFixed(1) + 'B';
        return '$' + (value / 1e6).toFixed(0) + 'M';
    }

    // The return drawn in full colour grows with the square root of the period, as price swings do.
    function fullColourAt(period) {
        let years = PERIOD_YEARS[period];
        if (period === 'perf_ytd') {
            const session = new Date(data.session_date + 'T00:00:00Z');
            years = Math.max((session - Date.UTC(session.getUTCFullYear(), 0, 1)) / (365 * 86400000), PERIOD_YEARS.change_pct);
        }
        return FULL_COLOUR_YEAR * Math.sqrt(years);
    }

    function shade(value, period) {
        if (!known(value)) return '';
        const strength = Math.min(Math.abs(value) / fullColourAt(period), 1) * 0.55;
        return 'rgba(' + (value >= 0 ? '46, 160, 67' : '218, 54, 51') + ', ' + strength.toFixed(3) + ')';
    }

    const isNarrow = () => window.innerWidth < 768;
    const chartHeight = () => (isNarrow() ? 480 : 640);

    function baseLayout(title) {
        return {
            title: { text: title, x: 0.5, xanchor: 'center', font: { color: '#e0e0e0' } },
            height: byId('sp-chart-wrapper').classList.contains('is-fullscreen') ? window.innerHeight - 120 : chartHeight(),
            paper_bgcolor: '#1e1e1e', plot_bgcolor: '#1e1e1e', font: { color: '#cccccc' }, showlegend: false,
        };
    }

    function heatmapTrace() {
        const sectors = data.groups.filter(g => g.group_type === 'sector');
        const industries = data.groups.filter(g => g.group_type === 'industry' && g.market_cap)
            .map(g => ({ ...g, market_cap: Math.round(g.market_cap) })); // whole dollars add up exactly, which the treemap's totals need
        const names = new Set(sectors.map(s => s.name));
        const parentOf = row => (names.has(row.sector) ? row.sector : UNCLASSIFIED);
        const sums = {};
        industries.forEach(row => { sums[parentOf(row)] = (sums[parentOf(row)] || 0) + row.market_cap; });
        const trace = { ids: [], labels: [], parents: [], values: [], text: [], customdata: [], colors: [] };
        const add = (id, label, parent, value, row) => {
            const change = row ? row[choice.period] : null;
            trace.ids.push(id);
            trace.labels.push(escapeHtml(label));
            trace.parents.push(parent);
            trace.values.push(value);
            trace.text.push(percent(change));
            trace.customdata.push([dollars(value), row && known(row.stocks) ? row.stocks : '—']);
            trace.colors.push(known(change) ? change : 0);
        };
        add('market', 'US market', '', Object.values(sums).reduce((a, b) => a + b, 0), {
            ...data.market, stocks: sectors.reduce((total, s) => total + (s.stocks || 0), 0),
        });
        Object.keys(sums).sort().forEach(name => add('sector:' + name, name, 'market', sums[name], sectors.find(s => s.name === name)));
        industries.forEach(row => add('industry:' + row.name, row.name, 'sector:' + parentOf(row), row.market_cap, row));
        return trace;
    }

    function drawHeatmap() {
        const parts = heatmapTrace();
        const limit = fullColourAt(choice.period);
        const trace = {
            type: 'treemap', branchvalues: 'total', maxdepth: isNarrow() ? 2 : 3, level: parts.ids.includes(heatmapLevel) ? heatmapLevel : 'market',
            ids: parts.ids, labels: parts.labels, parents: parts.parents, values: parts.values, text: parts.text, customdata: parts.customdata,
            texttemplate: '%{label}<br>%{text}', textposition: 'middle center',
            hovertemplate: '<b>%{label}</b><br>' + PERIOD_LABELS[choice.period] + ': %{text}<br>Market value: %{customdata[0]}<br>Stocks: %{customdata[1]}<extra></extra>',
            textfont: { color: '#ffffff' },
            marker: {
                colors: parts.colors, cmin: -limit, cmid: 0, cmax: limit,
                colorscale: [[0, '#b62324'], [0.5, '#2c2c2c'], [1, '#238636']],
                line: { width: 1, color: '#121212' }, pad: { t: 22, l: 2, r: 2, b: 2 },
                showscale: !isNarrow(), colorbar: { tickformat: '+.1~%', thickness: 12, outlinewidth: 0 },
            },
            pathbar: { visible: true },
        };
        const layout = { ...baseLayout('Return by sector and industry: ' + PERIOD_LABELS[choice.period]), margin: { t: 60, l: 5, r: 5, b: 60 } };
        return plot([trace], layout);
    }

    function quadrantOf(point) {
        return QUADRANTS.find(q => q.x === (point.x >= 0 ? 1 : -1) && q.y === (point.y >= 0 ? 1 : -1));
    }

    function drawRotation() {
        const caps = {};
        data.groups.forEach(g => { if (g.group_type === 'sector') caps[g.name] = g.market_cap; });
        const paths = data.rotation.filter(path => path.points.length && path.points[path.points.length - 1].session_date === data.session_date);
        const largest = Math.max(...paths.map(path => caps[path.name] || 0), 1);
        const traces = [];
        paths.forEach(path => {
            if (path.points.length < 2) return;
            traces.push({
                type: 'scatter', mode: 'lines+markers', x: path.points.map(p => p.x), y: path.points.map(p => p.y),
                line: { color: quadrantOf(path.points[path.points.length - 1]).colour, width: 1.5, shape: 'spline' },
                marker: { size: 4 }, opacity: 0.45,
                text: path.points.map(p => p.session_date), hovertemplate: escapeHtml(path.name) + '<br>%{text}<extra></extra>',
            });
        });
        const now = paths.map(path => ({ name: path.name, ...path.points[path.points.length - 1] }));
        traces.push({
            type: 'scatter', mode: 'markers+text', x: now.map(p => p.x), y: now.map(p => p.y),
            text: now.map(p => escapeHtml(p.name)), textposition: 'top center', cliponaxis: false,
            customdata: now.map(p => [quadrantOf(p).name, dollars(caps[p.name])]),
            marker: {
                size: now.map(p => 12 + 34 * Math.sqrt((caps[p.name] || 0) / largest)),
                color: now.map(p => quadrantOf(p).colour), opacity: 0.85, line: { color: '#121212', width: 1 },
            },
            hovertemplate: '<b>%{text}</b> (%{customdata[0]})<br>Quarter against the market: %{x:+.1%}<br>Month against the market: %{y:+.1%}<br>Market value: %{customdata[1]}<extra></extra>',
        });
        const axis = title => ({
            title: { text: title }, tickformat: '+.0%', automargin: true, gridcolor: '#333333',
            zeroline: true, zerolinecolor: '#888888', zerolinewidth: 1,
        });
        const layout = {
            ...baseLayout('Sector rotation against the US market'),
            margin: { t: 60, l: 60, r: 30, b: 60 }, hovermode: 'closest',
            xaxis: axis('Quarter, against the market'), yaxis: axis('Month, against the market'),
            annotations: QUADRANTS.map(q => ({
                text: q.name, xref: 'paper', yref: 'paper', x: q.x > 0 ? 0.99 : 0.01, y: q.y > 0 ? 0.99 : 0.01,
                xanchor: q.x > 0 ? 'right' : 'left', yanchor: q.y > 0 ? 'top' : 'bottom', showarrow: false, opacity: 0.8, font: { color: q.colour, size: 15 },
            })),
        };
        return plot(traces, layout);
    }

    function plot(traces, layout) {
        const el = byId('sp-chart');
        if (drawnView !== choice.view) Plotly.purge(el);
        const drawn = Plotly.react(el, traces, layout, { responsive: true, displayModeBar: false });
        if (drawnView !== choice.view && choice.view === 'heatmap') {
            el.on('plotly_treemapclick', event => { heatmapLevel = event.nextLevel || 'market'; });
        }
        drawnView = choice.view;
        return drawn;
    }

    const returnColumn = (period, priority) => ({
        data: period, responsivePriority: priority, className: 'text-end',
        render: (value, type) => (type === 'display' ? percent(value) : value),
        createdCell: (cell, value) => { cell.style.backgroundColor = shade(value, period); },
    });

    const figureColumn = (key, format) => ({
        data: key, responsivePriority: 20, className: 'text-end',
        render: (value, type) => (type === 'display' ? (known(value) ? format(value) : '—') : value),
    });

    function nameCell(value, type, row) {
        if (type !== 'display') return value;
        const text = escapeHtml(value);
        return row.group_type === 'sector'
            ? `<a href="/market-screener?sector=${encodeURIComponent(value)}" class="text-accent-bold">${text}</a>` : text;
    }

    function drawTable() {
        const rows = data.groups.filter(g => g.group_type === choice.level);
        if (!table) {
            table = $('#sp-table').DataTable({
                data: rows, responsive: true, paging: false, info: false, searching: false, order: [[2, 'desc']],
                columns: [
                    { data: 'name', responsivePriority: 1, render: nameCell },
                    { data: 'sector', name: 'sector', responsivePriority: 30, render: (value, type) => (type === 'display' ? escapeHtml(value || '—') : value) },
                    returnColumn('change_pct', 2), returnColumn('perf_week', 4), returnColumn('perf_month', 3), returnColumn('perf_quarter', 5),
                    returnColumn('perf_half', 7), returnColumn('perf_year', 8), returnColumn('perf_ytd', 6),
                    figureColumn('stocks', value => value), figureColumn('market_cap', dollars), figureColumn('forward_pe', value => value.toFixed(1)),
                    figureColumn('analyst_rating', value => value.toFixed(2)), figureColumn('short_float', value => (value * 100).toFixed(1) + '%'),
                ],
            });
        } else {
            table.clear().rows.add(rows);
        }
        table.column('sector:name').visible(choice.level === 'industry', false);
        table.columns.adjust().draw();
        table.responsive.recalc();
    }

    function showStatus() {
        const day = new Date(data.session_date + 'T00:00:00Z').toLocaleDateString('en-GB', { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
        const state = data.is_final ? (data.is_behind ? 'not updated since' : 'at the close') : (data.is_behind ? 'closing figures missing' : 'session in progress');
        byId('sp-status').textContent = `${day}, ${state} · fetched ${data.fetched_at_text}`;
    }

    function draw() {
        if (!data || !data.session_date) return;
        document.querySelectorAll('[data-sp-key]').forEach(button => {
            const active = choice[button.dataset.spKey] === button.dataset.spValue;
            button.classList.toggle('btn-primary', active);
            button.classList.toggle('btn-outline-secondary', !active);
            button.setAttribute('aria-pressed', String(active));
        });
        byId('sp-periods').classList.toggle('d-none', choice.view !== 'heatmap');
        byId('sp-levels').classList.toggle('d-none', choice.view !== 'table');
        byId('sp-chart-wrapper').classList.toggle('d-none', choice.view === 'table');
        byId('sp-table-wrapper').classList.toggle('d-none', choice.view !== 'table');
        byId('sp-help').textContent = HELP[choice.view];
        if (choice.view === 'heatmap') drawHeatmap();
        else if (choice.view === 'rotation') drawRotation();
        else drawTable();
    }

    async function refresh() {
        let fresh;
        try {
            const response = await fetch('/api/markets/sector-performance');
            const result = await response.json();
            if (!response.ok || result.status !== 'success') throw new Error('unavailable');
            fresh = result.data;
        } catch (e) {
            if (!data) showEmpty('Sector and industry figures could not be loaded.');
            return;
        }
        const changed = !data || data.fetched_at !== fresh.fetched_at;
        data = fresh;
        if (!data.session_date) {
            showEmpty(data.unavailable ? `No figures yet: ${data.unavailable}.` : 'No figures yet. They arrive with the next run during US market hours, or use Run Now in Settings → Markets & Market Pulse.');
            return;
        }
        byId('sp-empty').classList.add('d-none');
        byId('sp-body').classList.remove('d-none');
        showStatus();
        if (changed) draw();
    }

    function showEmpty(text) {
        byId('sp-empty').textContent = text;
        byId('sp-empty').classList.remove('d-none');
        byId('sp-body').classList.add('d-none');
    }

    const fullscreenOptions = { getHeight: chartHeight };

    document.addEventListener('DOMContentLoaded', () => {
        byId('sector-performance').addEventListener('click', event => {
            const button = event.target.closest('[data-sp-key]');
            if (!button) return;
            choice[button.dataset.spKey] = button.dataset.spValue;
            saveChoice();
            draw();
        });
        byId('sp-fullscreen').addEventListener('click', () => ChartFullscreen.toggle('sp-chart-wrapper', fullscreenOptions));
        window.addEventListener('resize', () => {
            if (drawnView && choice.view !== 'table') ChartFullscreen.relayoutForCurrentState('sp-chart-wrapper', fullscreenOptions);
        });
        refresh();
        setInterval(refresh, POLL_MS);
    });
})();
