window.SeasonalDetail = (function () {
    var KIND_LABEL = { bullish: 'Bullish', bearish: 'Bearish', volatility: 'Volatility', barometer: 'Barometer' };
    var KIND_TIP = {
        bullish: 'Bullish window: historically the index rose more than its normal drift during it.',
        bearish: 'Bearish window: historically the index lagged its normal drift during it.',
        volatility: 'Volatility window: daily swings have historically been larger than in the year before.',
        barometer: 'Barometer: an early-year signal whose direction is compared with the rest of the year.'
    };
    var BADGE_TIP = {
        'Significant': 'The hit rate is unlikely to be luck after correcting for the many windows tested.',
        'Fading': 'The window worked over 20 years but has worked much less in recent years.',
        'Not significant': 'The hit rate is within what chance alone could produce.',
        'Too few years': 'Too few measured years to show a reliable hit rate.'
    };
    var NOT_MEASURED = 'Not measured yet: runs weekly (Settings \u2192 Markets \u2192 Seasonal Windows).';
    var KIND_COLOR = { bullish: '#4caf50', bearish: '#ff4d4d', volatility: '#ffaa00', barometer: '#6c8ebf' };

    var data = null;
    var shown = false;
    var currentId = null;
    var currentIndex = null;
    var loadToken = 0;

    function kindClass(kind) { return KIND_LABEL[kind] ? kind : 'barometer'; }

    function pct(v, digits, signed) {
        if (v === null || v === undefined || !isFinite(v)) return '\u2014';
        var n = v * 100;
        var s = n.toFixed(digits === undefined ? 1 : digits);
        return (signed && n > 0 ? '+' : '') + s + '%';
    }

    function pctClass(v) {
        if (v === null || v === undefined || !isFinite(v)) return '';
        return v >= 0 ? 'sw-pos' : 'sw-neg';
    }

    function showHitRate(card) {
        return !!(card.stats && card.stats.badge !== 'Too few years' && card.stats.hit_rate !== null && card.stats.hit_rate !== undefined);
    }

    function hitText(card) {
        return showHitRate(card) ? pct(card.stats.hit_rate, 0) : '\u2014';
    }

    function badgeHtml(badge) {
        if (!badge) return '';
        var cls = 'sw-pill sw-pill-' + String(badge).toLowerCase().replace(/[^a-z]+/g, '-');
        var tip = BADGE_TIP[badge] || '';
        return '<span class="' + escapeHtml(cls) + '"><abbr title="' + escapeHtml(tip) + '">' + escapeHtml(badge) + '</abbr></span>';
    }

    function verdictHtml(card) {
        if (card.info_only) {
            return '<span class="sw-pill sw-pill-context-only"><abbr title="Few cycles since 1950, so no significance test is applied.">Context only</abbr></span>';
        }
        return card.stats && card.stats.badge ? badgeHtml(card.stats.badge) : '';
    }

    function directionHtml(kind) {
        var k = kindClass(kind);
        return '<span class="sw-dir sw-' + k + '"><abbr title="' + escapeHtml(KIND_TIP[k]) + '">' + escapeHtml(KIND_LABEL[k]) + '</abbr></span>';
    }

    function yearsText(card) {
        var st = card.stats;
        if (!st) return '';
        if (card.pooled) return st.instances + ' occurrences over ' + st.years + ' years';
        return st.years + ' years';
    }

    function chartHeight() { return window.innerWidth <= 768 ? 400 : 440; }

    function el(id) { return document.getElementById(id); }

    function setText(id, text) { el(id).textContent = text === null || text === undefined ? '' : String(text); }

    function statRow(label, tip, valueHtml) {
        return '<tr><th scope="row" class="fw-normal text-secondary"><abbr title="' + escapeHtml(tip) + '">' + escapeHtml(label) + '</abbr></th><td>' + valueHtml + '</td></tr>';
    }

    function renderStats(card) {
        var tbody = el('sd-stats');
        var st = card.stats;
        if (!st) {
            tbody.innerHTML = '<tr><td class="text-secondary">' + escapeHtml(NOT_MEASURED) + '</td></tr>';
            return;
        }
        var k = card.kind;
        var hitTip = k === 'bearish' ? 'Share of past years the window lagged the index\'s normal drift.'
            : k === 'volatility' ? 'Share of past years daily swings were larger than in the year before.'
            : k === 'barometer' ? 'Share of past years the signal\'s direction matched the rest of the year.'
            : 'Share of past years the window beat the index\'s normal drift.';
        var medTip = k === 'volatility' ? 'Typical change in volatility, not a price return.'
            : card.benchmark ? 'Typical return of the index minus its benchmark over the window.'
            : 'Typical return over the window.';
        var rows = [];
        rows.push(statRow('Historical hit rate', hitTip, showHitRate(card) ? escapeHtml(pct(st.hit_rate, 0)) + ' <span class="text-secondary">(' + escapeHtml(yearsText(card)) + ')</span>' : '\u2014'));
        rows.push(statRow('Index simply rose', 'Share of years the index simply rose during the window, the folklore figure.', escapeHtml(pct(st.raw_positive_rate, 0))));
        rows.push(statRow('Median', medTip, escapeHtml(pct(st.median_return, 2, true))));
        rows.push(statRow('Winsorized mean', 'Average with the most extreme years pulled in, so one crash or boom does not dominate.', escapeHtml(pct(st.winsorized_mean, 2, true))));
        rows.push(statRow('25\u201375% range', 'Half of all past years fell between these two returns.', escapeHtml(pct(st.p25_return, 2, true) + ' to ' + pct(st.p75_return, 2, true))));
        rows.push(statRow('Last 20 years vs recent', 'Hit rate over the last 20 years, then a rate that weights recent years more.', escapeHtml(pct(st.long_hit_rate, 0) + ' vs ' + pct(st.recent_hit_rate, 0))));
        rows.push(statRow('p value', 'Chance of a hit rate this high from luck alone, before correcting for the number of windows tested.', escapeHtml(st.p_value === null || st.p_value === undefined ? '\u2014' : Number(st.p_value).toFixed(3))));
        rows.push(statRow('q value', 'The p value corrected for testing many windows at once; below 0.10 counts as significant.', escapeHtml(st.q_value === null || st.q_value === undefined ? '\u2014' : Number(st.q_value).toFixed(3))));
        rows.push(statRow('Verdict', 'Whether the hit rate is statistically convincing.', verdictHtml(card) || '\u2014'));
        tbody.innerHTML = rows.join('');
    }

    function baseLayout(title, yTitle) {
        return {
            title: { text: title, x: 0.5, xanchor: 'center' },
            template: 'plotly_dark', height: chartHeight(),
            margin: { l: 50, r: 20, t: 50, b: 70 },
            legend: { orientation: 'h', yanchor: 'top', y: -0.15, xanchor: 'center', x: 0.5 },
            paper_bgcolor: '#1e1e1e', plot_bgcolor: '#1e1e1e', font: { color: '#ccc' },
            yaxis: { title: yTitle, automargin: true, ticksuffix: '%' }
        };
    }

    function drawCone(d) {
        var node = el('sd-cone');
        var cone = d.cone || [];
        var xs = cone.map(function (c) { return c.session_offset; });
        var scale = function (key) { return cone.map(function (c) { return c[key] === null || c[key] === undefined ? null : c[key] * 100; }); };
        var color = KIND_COLOR[kindClass(d.kind)];
        var traces = [
            { x: xs, y: scale('p25'), type: 'scatter', mode: 'lines', line: { width: 0 }, hoverinfo: 'skip', showlegend: false },
            { x: xs, y: scale('p75'), type: 'scatter', mode: 'lines', line: { width: 0 }, fill: 'tonexty', fillcolor: 'rgba(77,166,255,0.18)', name: '25\u201375% of years', hovertemplate: '%{y:.2f}%' },
            { x: xs, y: scale('median'), type: 'scatter', mode: 'lines', line: { color: '#4da6ff', width: 2 }, name: 'Median year', hovertemplate: '%{y:.2f}%' },
            { x: xs, y: scale('failed_median'), type: 'scatter', mode: 'lines', line: { color: '#ff4d4d', width: 2, dash: 'dash' }, name: 'Median of years that failed', hovertemplate: '%{y:.2f}%' }
        ];
        var cur = d.current;
        if (cur && cur.points && cur.points.length) {
            traces.push({
                x: cur.points.map(function (p) { return p.session_offset; }),
                y: cur.points.map(function (p) { return p.value * 100; }),
                type: 'scatter', mode: 'lines', line: { color: color, width: 4 },
                name: cur.active ? 'This occurrence' : 'Last occurrence', hovertemplate: '%{y:.2f}%'
            });
        }
        var layout = baseLayout(d.name + ' \u2014 return path by session', 'Return');
        layout.xaxis = { title: 'Sessions since window start', automargin: true };
        Plotly.newPlot(node, traces, layout, { responsive: true, displaylogo: false });
    }

    function drawYears(d) {
        var node = el('sd-years');
        var years = d.years || [];
        var barometer = d.kind === 'barometer';
        var vals = years.map(function (y) {
            var v = barometer ? y.raw_return : y.abnormal_return;
            return v === null || v === undefined ? null : v * 100;
        });
        var trace = {
            x: years.map(function (y) { return y.year; }), y: vals, type: 'bar',
            marker: { color: years.map(function (y) { return y.hit ? '#4caf50' : '#ff4d4d'; }) },
            customdata: years.map(function (y) { return [y.start_date, y.end_date]; }),
            hovertemplate: '%{x}: %{y:.2f}%<br>%{customdata[0]} to %{customdata[1]}<extra></extra>',
            showlegend: false
        };
        var title = d.name + (barometer ? ' \u2014 signal by year' : ' \u2014 return vs normal drift by year');
        var layout = baseLayout(title, barometer ? 'Signal return' : 'Return vs drift');
        layout.xaxis = { title: 'Year', automargin: true };
        layout.annotations = [{ xref: 'paper', yref: 'paper', x: 0.5, y: -0.2, xanchor: 'center', yanchor: 'top', showarrow: false, text: 'Green: hit, red: miss' }];
        Plotly.newPlot(node, [trace], layout, { responsive: true, displaylogo: false });
    }

    function draw() {
        if (!data || !shown || !window.Plotly) return;
        el('sd-cone').innerHTML = '';
        el('sd-years').innerHTML = '';
        drawCone(data);
        drawYears(data);
    }

    function render(d) {
        data = d;
        setText('sd-title', d.name);
        var sel = el('sd-index');
        sel.innerHTML = '';
        var list = [{ index: d.index, name: d.index_name }].concat(d.other_indices || []);
        list.forEach(function (i) { sel.appendChild(new Option(i.name, i.index, false, i.index === d.index)); });
        el('sd-direction').innerHTML = directionHtml(d.kind);
        el('sd-badge').innerHTML = verdictHtml(d);
        setText('sd-usual', d.usual);
        setText('sd-state', d.state && d.state.text);
        setText('sd-drivers', d.drivers);
        renderStats(d);
        el('sd-message').classList.add('d-none');
        el('sd-body').classList.remove('d-none');
        draw();
    }

    function showMessage(text) {
        data = null;
        el('sd-body').classList.add('d-none');
        var m = el('sd-message');
        m.textContent = text;
        m.classList.remove('d-none');
    }

    function load(windowId, index) {
        currentId = windowId;
        currentIndex = index;
        var token = ++loadToken;
        showMessage('Loading\u2026');
        var url = '/api/seasonality/window/' + encodeURIComponent(windowId) + (index ? '?index=' + encodeURIComponent(index) : '');
        fetch(url).then(function (r) { return r.json(); }).then(function (res) {
            if (token !== loadToken) return;
            if (res.status !== 'success') throw new Error('failed');
            render(res.data);
        }).catch(function () {
            if (token === loadToken) showMessage('Could not load this window.');
        });
    }

    function fsOpts(innerId) {
        return { innerWrapperId: innerId, getHeight: chartHeight };
    }

    function open(windowId, index) {
        var modalEl = el('sd-modal');
        if (!modalEl) return;
        load(windowId, index);
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }

    document.addEventListener('DOMContentLoaded', function () {
        var modalEl = el('sd-modal');
        if (!modalEl) return;
        modalEl.addEventListener('shown.bs.modal', function () { shown = true; draw(); });
        modalEl.addEventListener('hidden.bs.modal', function () { shown = false; });
        el('sd-index').addEventListener('change', function (e) { load(currentId, e.target.value); });
        el('sd-cone-fs').addEventListener('click', function () { ChartFullscreen.toggle('sd-cone-wrapper', fsOpts('sd-cone')); });
        el('sd-years-fs').addEventListener('click', function () { ChartFullscreen.toggle('sd-years-wrapper', fsOpts('sd-years')); });
        window.addEventListener('resize', function () {
            if (!shown || !data) return;
            ChartFullscreen.relayoutForCurrentState('sd-cone-wrapper', fsOpts('sd-cone'));
            ChartFullscreen.relayoutForCurrentState('sd-years-wrapper', fsOpts('sd-years'));
        });
    });

    return {
        open: open,
        helpers: {
            pct: pct, pctClass: pctClass, hitText: hitText, showHitRate: showHitRate, badgeHtml: badgeHtml, verdictHtml: verdictHtml,
            directionHtml: directionHtml, yearsText: yearsText, kindClass: kindClass, NOT_MEASURED: NOT_MEASURED,
            KIND_COLOR: KIND_COLOR, KIND_LABEL: KIND_LABEL
        }
    };
})();
