// Stock Detail live views: draws GET /api/live-prices/{ticker}/stream (markets/live_price_view.py) in place of the 5-minute chart.
(function () {
    var STORE_KEY = 'stockDetailIntradayView';
    var VIEWS = ['chart', 'closes', 'ticks', 'candles'];
    var MAX_TICKS = 3000;
    var SESSIONS = { pre: ['Pre-market', '#ffaa00'], regular: ['Live price', '#4da6ff'], post: ['After hours', '#c792ea'] };

    var buttons = document.querySelectorAll('#intraday-view [data-view]');
    var wrapper = document.getElementById('live-price-wrapper');
    var plot = document.getElementById('live-price-chart');
    var chartWrapper = document.getElementById('intraday-wrapper');
    var note = document.getElementById('live-price-note');
    if (!buttons.length || !wrapper || !plot || !chartWrapper || !note) return;

    var source = null, view = 'chart', bars = [], ticks = [], offset = 0, barSeconds = 300, drawTimer = null;

    function stored() {
        try {
            var saved = localStorage.getItem(STORE_KEY);
            return VIEWS.indexOf(saved) >= 0 ? saved : 'chart';
        } catch (e) { return 'chart'; }
    }

    function store(value) {
        try { localStorage.setItem(STORE_KEY, value); } catch (e) { /* private window: the choice lasts for this page */ }
    }

    // The server sends UTC seconds and the display timezone's offset; Plotly draws the shifted time as written.
    function at(seconds) { return new Date((seconds + offset) * 1000).toISOString().slice(0, 23); }

    function barsFromTicks() {
        var merged = bars.map(function (b) { return b.slice(); });
        var lastStart = merged.length ? merged[merged.length - 1][0] : -Infinity;
        ticks.forEach(function (t) {
            if (t[2] !== 'regular') return;
            var start = Math.floor(t[0] / barSeconds) * barSeconds;
            if (start < lastStart) return;
            var last = merged[merged.length - 1];
            if (last && last[0] === start) {
                last[2] = Math.max(last[2], t[1]);
                last[3] = Math.min(last[3], t[1]);
                last[4] = t[1];
            } else {
                merged.push([start, t[1], t[1], t[1], t[1]]);
                lastStart = start;
            }
        });
        return merged;
    }

    function lineTraces(shown) {
        return Object.keys(SESSIONS).map(function (key) {
            var own = shown.filter(function (t) { return t[2] === key; });
            return { type: 'scatter', mode: own.length > 1 ? 'lines' : 'markers', name: SESSIONS[key][0], line: { color: SESSIONS[key][1], width: 2 },
                marker: { color: SESSIONS[key][1], size: 6 }, x: own.map(function (t) { return at(t[0]); }), y: own.map(function (t) { return t[1]; }) };
        }).filter(function (trace) { return trace.x.length; });
    }

    function traces() {
        if (view === 'candles') {
            var candles = barsFromTicks();
            var extended = ticks.filter(function (t) { return t[2] !== 'regular'; });
            var trace = { type: 'candlestick', name: '5-minute bars', x: candles.map(function (b) { return at(b[0]); }) };
            ['open', 'high', 'low', 'close'].forEach(function (key, i) { trace[key] = candles.map(function (b) { return b[i + 1]; }); });
            return (candles.length ? [trace] : []).concat(lineTraces(extended));
        }
        var drawn = lineTraces(ticks);
        if (view === 'closes' && bars.length) {
            var firstTick = ticks.length ? ticks[0][0] : Infinity;
            // A bar's close is made at its end; a bar still running when the ticks begin is drawn by them.
            var closes = bars.filter(function (b) { return b[0] + barSeconds <= firstTick; });
            if (closes.length) {
                drawn.unshift({ type: 'scatter', mode: 'lines', name: '5-minute closes', line: { color: '#8a94a6', width: 2 },
                    x: closes.map(function (b) { return at(b[0] + barSeconds); }), y: closes.map(function (b) { return b[4]; }) });
            }
        }
        return drawn;
    }

    function draw() {
        drawTimer = null;
        if (view === 'chart' || !window.Plotly) return;
        var last = ticks[ticks.length - 1];
        var title = { closes: '5-Minute Closes, Then Live Ticks', ticks: 'Live Ticks', candles: 'Live 5-Minute Candles' }[view] + ' - ' + window.STOCK_TICKER;
        if (last && last[2] !== 'regular') title += '<br><span style="color:' + SESSIONS[last[2]][1] + '">' + SESSIONS[last[2]][0] + ' price, not the regular-session price</span>';
        else if (!last) title += '<br>Waiting for the first live price';
        var fullscreen = wrapper.classList.contains('is-fullscreen');
        var drawn = traces();
        Plotly.react(plot, drawn, {
            paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)', font: { color: '#e0e0e0' },
            height: fullscreen ? window.innerHeight - 120 : 400, margin: { l: 20, r: 20, t: 70, b: 60 },
            title: { text: title, x: 0.5, xanchor: 'center' }, showlegend: true, legend: { orientation: 'h', yanchor: 'top', x: 0.5, xanchor: 'center', y: -0.15 },
            hovermode: 'x unified', hoverlabel: { align: 'left' }, uirevision: view,
            xaxis: { visible: drawn.length > 0, rangeslider: { visible: false }, gridcolor: 'rgba(255,255,255,0.08)' }, yaxis: { visible: drawn.length > 0, automargin: true, gridcolor: 'rgba(255,255,255,0.08)' }
        }, { responsive: true, displaylogo: false });
    }

    function scheduleDraw() { if (!drawTimer) drawTimer = setTimeout(draw, 250); }

    function addTicks(fresh) {
        fresh.forEach(function (t) {
            var last = ticks[ticks.length - 1];
            if (last && Math.floor(last[0]) === Math.floor(t[0])) ticks[ticks.length - 1] = t;
            else if (!last || t[0] > last[0]) ticks.push(t);
        });
        if (ticks.length > MAX_TICKS) ticks = ticks.slice(-MAX_TICKS);
        scheduleDraw();
    }

    function showLive(live) {
        wrapper.classList.toggle('d-none', !live);
        chartWrapper.classList.toggle('d-none', live);
        window.INTRADAY_PAUSED = live;
        if (!live && window.refreshIntradayChart) window.refreshIntradayChart();
        // A chart drawn or left hidden has a stale width.
        window.dispatchEvent(new Event('resize'));
    }

    function disconnect() {
        if (source) source.close();
        source = null;
    }

    function fallBack(reason) {
        disconnect();
        note.textContent = reason + ' Showing the 5-minute chart.';
        note.classList.remove('d-none');
        showLive(false);
    }

    function connect() {
        disconnect();
        source = new EventSource('/api/live-prices/' + encodeURIComponent(window.STOCK_TICKER) + '/stream');
        source.addEventListener('start', function (event) {
            var data = JSON.parse(event.data);
            bars = data.bars; offset = data.utc_offset; barSeconds = data.bar_seconds;
            addTicks(data.ticks);
            scheduleDraw();
        });
        source.addEventListener('ticks', function (event) { addTicks(JSON.parse(event.data).ticks); });
        source.addEventListener('unavailable', function (event) { fallBack(JSON.parse(event.data).reason); });
        source.addEventListener('error', function () {
            // The browser reconnects by itself after a dropped or finished stream; it gives up only on a refused request.
            if (source && source.readyState === EventSource.CLOSED) fallBack('The live prices could not be loaded.');
        });
    }

    function apply(chosen) {
        view = chosen;
        buttons.forEach(function (button) {
            var active = button.dataset.view === view;
            button.classList.toggle('active', active);
            button.setAttribute('aria-pressed', String(active));
        });
        note.classList.add('d-none');
        if (view === 'chart') {
            disconnect();
            showLive(false);
            return;
        }
        showLive(true);
        draw();
        if (!source && !document.hidden) connect();
    }

    buttons.forEach(function (button) {
        button.addEventListener('click', function () { store(button.dataset.view); apply(button.dataset.view); });
    });
    document.addEventListener('visibilitychange', function () {
        if (view === 'chart') return;
        if (document.hidden) disconnect();
        else apply(view);
    });
    window.addEventListener('pagehide', disconnect);

    if (stored() !== 'chart') apply(stored());
})();
