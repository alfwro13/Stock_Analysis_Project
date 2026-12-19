(function () {
    var H = window.SeasonalDetail.helpers;
    var DAY_MS = 86400000;
    var current = null;
    var currentIndex = null;

    function el(id) { return document.getElementById(id); }

    function timelineHeight(rows) {
        return Math.max(400, rows * 34 + 170);
    }

    function allCards(d) { return (d.windows || []).concat(d.barometers || []); }

    function showMessage(text) {
        current = null;
        el('sc-body').classList.add('d-none');
        var m = el('sc-message');
        m.textContent = text;
        m.classList.remove('d-none');
    }

    function renderBarometers(d) {
        var box = el('sc-barometers');
        var cards = d.barometers || [];
        box.innerHTML = cards.map(function (c) {
            var r = c.reading;
            var html = '<div class="sw-barometer-card"><div class="sw-card-name">' + escapeHtml(c.name) + '</div>';
            if (!r) {
                html += '<div class="sw-unmeasured">' + escapeHtml(H.NOT_MEASURED) + '</div></div>';
                return html;
            }
            var ty = r.this_year;
            if (ty) {
                html += '<div class="sw-state">This year\'s signal: <span class="' + H.pctClass(ty.signal_return) + '">' + escapeHtml(H.pct(ty.signal_return, 2, true)) + '</span> ' +
                    (ty.complete ? '(complete)' : '(still running' + (ty.through ? ', through ' + escapeHtml(ty.through) : '') + ')') + '</div>';
            } else {
                html += '<div class="sw-state">No signal yet this year.</div>';
            }
            html += '<div class="sw-stats-line">Rest of the year rose ' + escapeHtml(H.pct(r.after_up.rest_up_rate, 0)) + ' of the time after an up signal (' + escapeHtml(String(r.after_up.count)) +
                ') and ' + escapeHtml(H.pct(r.after_down.rest_up_rate, 0)) + ' after a down signal (' + escapeHtml(String(r.after_down.count)) + ').</div></div>';
            return html;
        }).join('');
        el('sc-barometers-heading').classList.toggle('d-none', !cards.length);
    }

    function renderTable(d) {
        el('sc-tbody').innerHTML = allCards(d).map(function (c) {
            var st = c.stats;
            var k = H.kindClass(c.kind);
            var state = c.state || {};
            return '<tr tabindex="0" data-window="' + escapeHtml(c.window_id) + '" data-index="' + escapeHtml(c.index) + '">' +
                '<td class="sw-card-name">' + escapeHtml(c.name) + '</td>' +
                '<td>' + H.directionHtml(k) + '</td>' +
                '<td class="d-none d-md-table-cell">' + escapeHtml(c.usual || '') + '</td>' +
                '<td>' + escapeHtml(state.text || '') + '</td>' +
                '<td>' + (st ? escapeHtml(H.hitText(c)) : '<span class="sw-empty">Not measured yet</span>') + '</td>' +
                '<td>' + (st ? escapeHtml(H.pct(st.median_return, 1, true)) : '\u2014') + '</td>' +
                '<td class="d-none d-md-table-cell">' + (st ? escapeHtml(H.yearsText(c)) : '\u2014') + '</td>' +
                '<td>' + (st && H.verdictHtml(c) || '\u2014') + '</td>' +
                '<td class="d-none d-lg-table-cell sw-why">' + escapeHtml(c.drivers || '') + '</td></tr>';
        }).join('');
    }

    function drawTimeline(d) {
        var node = el('sc-timeline');
        var cards = allCards(d);
        var year = parseInt(String(d.today).slice(0, 4), 10);
        var names = cards.map(function (c) { return c.name; });
        var byKind = {};
        cards.forEach(function (c) {
            var k = H.kindClass(c.kind);
            var tr = byKind[k] || (byKind[k] = { x: [], base: [], y: [], opacity: [], text: [], customdata: [] });
            var significant = !!(c.stats && c.stats.badge === 'Significant');
            var hit = c.stats && H.showHitRate(c) ? 'historical hit rate ' + H.pct(c.stats.hit_rate, 0) : 'not measured yet';
            ((c.state && c.state.this_year) || []).forEach(function (o) {
                var start = Date.parse(o.start + 'T00:00:00Z');
                var end = Date.parse(o.end + 'T00:00:00Z');
                tr.x.push(end - start + DAY_MS);
                tr.base.push(o.start);
                tr.y.push(c.name);
                tr.opacity.push(significant ? 0.95 : 0.45);
                tr.text.push(escapeHtml(c.name) + '<br>' + escapeHtml(o.start) + ' to ' + escapeHtml(o.end) + '<br>' + escapeHtml(hit));
                tr.customdata.push(c.window_id);
            });
        });
        var traces = Object.keys(byKind).map(function (k) {
            var tr = byKind[k];
            return {
                type: 'bar', orientation: 'h', name: H.KIND_LABEL[k], x: tr.x, base: tr.base, y: tr.y,
                marker: { color: H.KIND_COLOR[k], opacity: tr.opacity }, text: tr.text, customdata: tr.customdata,
                hovertemplate: '%{text}<extra></extra>'
            };
        });
        var layout = {
            title: { text: d.index_name + ' \u2014 seasonal windows in ' + year, x: 0.5, xanchor: 'center' },
            template: 'plotly_dark', height: timelineHeight(cards.length),
            margin: { l: 180, r: 20, t: 50, b: 70 },
            legend: { orientation: 'h', yanchor: 'top', y: -0.15, xanchor: 'center', x: 0.5 },
            paper_bgcolor: '#1e1e1e', plot_bgcolor: '#1e1e1e', font: { color: '#ccc' },
            xaxis: { type: 'date', range: [year + '-01-01', year + '-12-31'], automargin: true },
            yaxis: { automargin: true, categoryorder: 'array', categoryarray: names, autorange: 'reversed' },
            barmode: 'overlay',
            shapes: [{ type: 'line', xref: 'x', yref: 'paper', x0: d.today, x1: d.today, y0: 0, y1: 1, line: { color: '#ffffff', width: 2, dash: 'dot' } }],
            annotations: [{ xref: 'x', yref: 'paper', x: d.today, y: 1, text: 'today', showarrow: false, yanchor: 'bottom', font: { color: '#ffffff' } }]
        };
        node.innerHTML = '';
        Plotly.newPlot(node, traces, layout, { responsive: true, displaylogo: false });
        if (node.on) {
            node.on('plotly_click', function (ev) {
                var p = ev.points && ev.points[0];
                if (p && p.customdata) window.SeasonalDetail.open(p.customdata, currentIndex);
            });
        }
    }

    function render(d) {
        current = d;
        currentIndex = d.index;
        var sel = el('sc-index');
        sel.innerHTML = '';
        (d.indices || []).forEach(function (i) { sel.appendChild(new Option(i.name, i.index, false, i.index === d.index)); });
        el('sc-status').textContent = d.computed_at_text || '';
        el('sc-message').classList.add('d-none');
        el('sc-body').classList.remove('d-none');
        renderBarometers(d);
        renderTable(d);
        drawTimeline(d);
        var measured = allCards(d).some(function (c) { return c.stats; });
        if (!measured) {
            var m = el('sc-message');
            m.textContent = H.NOT_MEASURED;
            m.classList.remove('d-none');
        }
    }

    function load(index) {
        var url = '/api/seasonality/calendar' + (index ? '?index=' + encodeURIComponent(index) : '');
        fetch(url).then(function (r) { return r.json(); }).then(function (res) {
            if (res.status !== 'success') throw new Error('failed');
            render(res.data);
        }).catch(function (e) { console.error(e); showMessage('The seasonal calendar could not be loaded.'); });
    }

    function fsOpts() {
        return { innerWrapperId: 'sc-timeline', getHeight: function () { return current ? timelineHeight(allCards(current).length) : 400; } };
    }

    function openRow(target) {
        var row = target.closest('tr[data-window]');
        if (row) window.SeasonalDetail.open(row.dataset.window, row.dataset.index);
    }

    document.addEventListener('DOMContentLoaded', function () {
        var tbody = el('sc-tbody');
        if (!tbody) return;
        tbody.addEventListener('click', function (e) {
            if (e.target.closest('abbr')) return;
            openRow(e.target);
        });
        tbody.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                openRow(e.target);
            }
        });
        el('sc-index').addEventListener('change', function (e) {
            var url = new URL(window.location.href);
            url.searchParams.set('index', e.target.value);
            history.replaceState(null, '', url);
            load(e.target.value);
        });
        el('sc-timeline-fs').addEventListener('click', function () { ChartFullscreen.toggle('sc-timeline-wrapper', fsOpts()); });
        window.addEventListener('resize', function () {
            if (current) ChartFullscreen.relayoutForCurrentState('sc-timeline-wrapper', fsOpts());
        });
        load(new URLSearchParams(window.location.search).get('index') || '^GSPC');
    });
})();
