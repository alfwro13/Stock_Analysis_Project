(function () {

    // ─── Dip Reset Time ───────────────────────────────────────────────────────────
    function formatDipResetLocalTime() {
        try {
            const now = new Date();
            const nyDate = new Intl.DateTimeFormat('sv-SE', { timeZone: 'America/New_York' }).format(now);
            const [y, m, d] = nyDate.split('-').map(Number);
            // 16:05 ET can be 20:05 UTC (EDT) or 21:05 UTC (EST)
            for (const utcHour of [20, 21]) {
                const candidate = new Date(Date.UTC(y, m - 1, d, utcHour, 5));
                const nyHour = parseInt(
                    new Intl.DateTimeFormat('en', {
                        timeZone: 'America/New_York', hour: 'numeric', hour12: false
                    }).format(candidate)
                );
                if (nyHour === 16) {
                    return candidate.toLocaleTimeString([], {
                        hour: '2-digit', minute: '2-digit', timeZoneName: 'short'
                    });
                }
            }
        } catch (e) {}
        return '16:05 ET';
    }

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('.dip-reset-time').forEach(function (el) {
            el.textContent = formatDipResetLocalTime();
        });
    });

    // ─── Dip Radar ────────────────────────────────────────────────────────────────
    let dipRadarTimer = null;

    function startDipRadarPolling() {
        if (dipRadarTimer === null) dipRadarTimer = setInterval(pollDipRadar, 120000);
        pollDipRadar();
    }

    function stopDipRadarPolling() {
        clearInterval(dipRadarTimer);
        dipRadarTimer = null;
    }

    async function toggleDipRadar(enable) {
        const ticker = window.STOCK_TICKER;
        const toggle = document.getElementById('dip-radar-toggle');
        const daysEl = document.getElementById('dip-radar-days');
        const days = parseInt(daysEl.value, 10) || 1;
        toggle.disabled = true;
        let switched = false;
        try {
            const resp = await fetch(enable ? '/api/intraday-monitor/add' : '/api/intraday-monitor/remove', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(enable ? { ticker: ticker, days: days } : { ticker: ticker })
            });
            switched = resp.ok && (await resp.json()).status === 'ok';
        } catch (e) { console.error('DipRadar toggle error:', e); }
        toggle.disabled = false;
        if (!switched) {
            toggle.checked = !enable;
            alert('Dip Radar could not be switched ' + (enable ? 'on' : 'off') + '. Please try again.');
            return;
        }
        daysEl.disabled = enable;
        document.getElementById('dip-radar-result').classList.toggle('d-none', !enable);
        if (enable) {
            document.getElementById('dip-score-display').textContent = 'Waiting for first scan (runs every 2 minutes during market hours)...';
            startDipRadarPolling();
        } else {
            stopDipRadarPolling();
        }
    }

    async function pollDipRadar() {
        const ticker = window.STOCK_TICKER;
        try {
            const resp = await fetch('/api/intraday-monitor/analysis/' + ticker);
            if (!resp.ok) return;
            const data = await resp.json();
            if (!data) return;

            const score  = data.reversal_score || 0;
            const clr    = score >= 65 ? '#00cc66' : score >= 40 ? '#ffaa00' : '#ff4d4d';
            const label  = score >= 65 ? '&#x2705; BOTTOMING ZONE' : score >= 40 ? '&#x26A0;&#xFE0F; WATCHING' : '&mdash; Not triggered';

            const rsi        = data.rsi;
            const rsiFired   = rsi != null && rsi < 30;
            const rsiPts     = rsi != null ? (rsi < 25 ? 30 : rsi < 30 ? 15 : 0) : 0;
            const rsiSub     = rsi != null ? (rsi < 25 ? 'Extreme oversold' : rsi < 30 ? 'Oversold' : 'Neutral') : '';

            const price      = data.current_price;
            const bbFired    = data.bb_lower != null && price < data.bb_lower;
            const vwapFired  = data.vwap_lower != null && price < data.vwap_lower;
            const volFired   = data.vol_climax === true;

            var TIP_RSI  = 'Relative Strength Index (14-period, 1-min bars). Below 30 = oversold (+15 pts). Below 25 = extreme oversold (+30 pts).';
            var TIP_BB   = 'Lower Bollinger Band (20-bar SMA minus 2.5 standard deviations). Dip Radar uses 2.5σ instead of the standard 2σ so only truly extreme sell-offs score. Price below this line is expected less than 1.2% of the time. +25 pts.';
            var TIP_VWAP = 'Volume Weighted Average Price — the intraday fair-value benchmark used by institutional desks. Trading 2.5σ below VWAP signals an extreme discount to where the majority of today\'s volume traded. +20 pts.';
            var TIP_VOL  = 'Volume Capitulation: the current down-candle\'s volume exceeds the 20-bar rolling average by 3+ standard deviations. The footprint of forced selling (margin calls, stop-loss cascades) exhausting supply. +25 pts.';

            function tile(lbl, val, pts, fired, sub, tooltip) {
                var bg  = fired ? 'rgba(0,204,102,.1)'      : 'rgba(255,255,255,.04)';
                var bdr = fired ? '1px solid rgba(0,204,102,.35)' : '1px solid rgba(255,255,255,.1)';
                var ic  = fired ? '&#x2705;' : '&#x274C;';
                var pc  = fired ? '#00cc66' : '#555';
                var labelHtml = tooltip
                    ? '<abbr title="' + tooltip.replace(/"/g, '&quot;') + '">' + lbl + '</abbr>'
                    : lbl;
                return '<div style="background:' + bg + ';border:' + bdr + ';border-radius:6px;padding:9px 10px;min-width:0;">' +
                    '<div style="color:#888;font-size:10px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:3px;">' + labelHtml + '</div>' +
                    '<div style="color:#e8e8e8;font-size:13px;font-weight:bold;margin-bottom:1px;">' + (val != null ? val : '&mdash;') + '</div>' +
                    '<div style="color:' + pc + ';font-size:11px;">' + ic + ' ' + pts + ' pts</div>' +
                    (sub ? '<div style="color:#666;font-size:10px;margin-top:2px;">' + sub + '</div>' : '') +
                    '</div>';
            }

            document.getElementById('dip-score-display').innerHTML =
                '<div style="margin-bottom:10px;">' +
                  '<div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:5px;">' +
                    '<span style="color:#999;font-size:11px;text-transform:uppercase;letter-spacing:.5px;">Reversal Score</span>' +
                    '<span style="color:' + clr + ';font-size:17px;font-weight:bold;">' + score +
                      '<span style="font-size:11px;color:#555;"> / 100</span></span>' +
                  '</div>' +
                  '<div style="background:#1c1c1c;border-radius:4px;height:7px;overflow:hidden;">' +
                    '<div style="background:' + clr + ';width:' + score + '%;height:100%;border-radius:4px;"></div>' +
                  '</div>' +
                  '<div style="text-align:right;margin-top:3px;font-size:11px;color:' + clr + ';">' + label + '</div>' +
                '</div>' +
                '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(78px,1fr));gap:7px;margin-bottom:9px;">' +
                  tile('RSI 14',    rsi != null ? rsi.toFixed(1) : null, rsiPts, rsiFired, rsiSub, TIP_RSI) +
                  tile('BB Lower',  data.bb_lower  != null ? formatCurrency(data.bb_lower, window.STOCK_CURRENCY)  : null, bbFired   ? 25 : 0, bbFired,   bbFired   ? 'Price &lt; 2.5&sigma; band' : '', TIP_BB) +
                  tile('VWAP &minus;2.5&sigma;', data.vwap_lower != null ? formatCurrency(data.vwap_lower, window.STOCK_CURRENCY) : null, vwapFired ? 20 : 0, vwapFired, vwapFired ? 'VWAP deviation' : '', TIP_VWAP) +
                  tile('Vol Climax', volFired ? 'YES' : (data.vol_climax != null ? 'No' : null), volFired ? 25 : 0, volFired, volFired ? 'High-vol down-bar' : '', TIP_VOL) +
                '</div>' +
                '<div style="color:#555;font-size:11px;border-top:1px solid #222;padding-top:6px;">' +
                  'Price: <span style="color:#bbb;">' + (price != null ? formatCurrency(price, window.STOCK_CURRENCY) : '&mdash;') + '</span>' +
                  (data.vwap != null ? ' &nbsp;&middot;&nbsp; VWAP: <span style="color:#bbb;">' + formatCurrency(data.vwap, window.STOCK_CURRENCY) + '</span>' : '') +
                  ' &nbsp;&middot;&nbsp; Scan: <span style="color:#bbb;">' + (data.scan_ts || '&mdash;') + '</span>' +
                '</div>';
        } catch (e) { console.error('DipRadar poll error:', e); }
    }

    window.toggleDipRadar = toggleDipRadar;

    if (window.IS_DIP_MONITORED) startDipRadarPolling();

    // ─── Watchlist Toggle ─────────────────────────────────────────────────────────
    var isInWatchlist = window.IS_IN_WATCHLIST;

    async function toggleWatchlist() {
        const ticker = window.STOCK_TICKER;
        const star = document.getElementById('watchlist-star');
        star.classList.add('syncing');
        const endpoint = isInWatchlist ? '/api/watchlist/remove' : '/api/watchlist/add';
        try {
            const response = await fetch(endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ticker: ticker })
            });
            const data = await response.json();
            if (response.ok && data.status === 'success') {
                isInWatchlist = !isInWatchlist;
                star.innerText = isInWatchlist ? '★' : '☆';
                const msg = document.createElement('span');
                msg.innerText = " Syncing...";
                msg.className = "star-sync-msg";
                star.parentNode.appendChild(msg);
                setTimeout(function () { msg.remove(); }, 2000);
            } else {
                alert("Failed to update watchlist: " + (data.message || "Unknown error"));
            }
        } catch (e) {
            alert("Network error updating watchlist.");
        }
        star.classList.remove('syncing');
    }

    window.toggleWatchlist = toggleWatchlist;

    // ─── Intraday Auto-Refresh ────────────────────────────────────────────────────
    var _intradayBusy = false;
    var _intradayTimer = null;
    var _intradayRevision = window.INTRADAY_REVISION || null;
    var _intradayRefreshFailed = false;
    window.INTRADAY_PAUSED = false;

    async function _refreshIntradayChart() {
        const ticker = window.STOCK_TICKER;
        if (_intradayBusy || document.hidden || window.INTRADAY_PAUSED) return;
        _intradayBusy = true;
        try {
            const resp = await fetch('/api/intraday-chart/refresh', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ticker: ticker, revision: _intradayRevision })
            });
            if (!resp.ok) {
                _intradayRefreshFailed = true;
                return;
            }
            const data = await resp.json();
            _intradayRefreshFailed = !data || !!data.refresh_failed;
            if (!data || !data.html) return;
            _intradayRevision = data.revision || null;
            const wrapper = document.getElementById('intraday-wrapper');
            if (!wrapper) return;
            const btn = wrapper.querySelector('.fullscreen-btn');
            Array.from(wrapper.children).forEach(function (child) {
                if (child !== btn) child.remove();
            });
            const tmp = document.createElement('div');
            tmp.innerHTML = data.html;
            Array.from(tmp.childNodes).forEach(function (node) {
                if (node.nodeName !== 'SCRIPT') {
                    wrapper.appendChild(node.cloneNode(true));
                }
            });
            tmp.querySelectorAll('script').forEach(function (oldScript) {
                const s = document.createElement('script');
                Array.from(oldScript.attributes).forEach(function (attr) {
                    s.setAttribute(attr.name, attr.value);
                });
                s.textContent = oldScript.textContent;
                wrapper.appendChild(s);
            });
            ChartFullscreen.relayoutForCurrentState('intraday-wrapper', _stockChartOpts('intraday-wrapper'));
        } catch (e) {
            _intradayRefreshFailed = true;
        } finally {
            _intradayBusy = false;
        }
    }

    window.refreshIntradayChart = _refreshIntradayChart;

    function startIntradayAutoRefresh() {
        if (_intradayTimer) clearInterval(_intradayTimer);
        _intradayTimer = null;
        if (!window.ENABLE_LIVE_ASSETS || document.hidden) return;
        if (window.STOCK_QUOTE_TYPE === 'MUTUALFUND') return;
        const intervalMs = (window.REFRESH_RATE_MS && window.REFRESH_RATE_MS > 0)
            ? window.REFRESH_RATE_MS : 60000;
        _refreshIntradayChart();
        _intradayTimer = setInterval(function () {
            resetCountdown();
            _refreshIntradayChart();
        }, intervalMs);
    }

    // ─── Refresh Status Countdown ─────────────────────────────────────────────────
    var _countdownSecs = 0;
    var _countdownTick = null;

    function updateCountdownDisplay() {
        const el = document.getElementById('refresh-status');
        if (!el) return;
        if (_intradayRefreshFailed) {
            el.innerHTML = '<span class="stale-text">Intraday update unavailable — keeping the last chart</span>';
            return;
        }
        const m = Math.floor(_countdownSecs / 60);
        const s = _countdownSecs % 60;
        el.innerHTML = '<span class="pulse-dot pulse-dot-live"></span> Next update in ' + m + ':' + String(s).padStart(2, '0');
    }

    function resetCountdown() {
        _countdownSecs = Math.round((window.REFRESH_RATE_MS || 60000) / 1000);
        updateCountdownDisplay();
    }

    function initRefreshStatus() {
        const el = document.getElementById('refresh-status');
        if (!el) return;
        if (!window.ENABLE_LIVE_ASSETS) {
            el.innerHTML = '<span class="pulse-dot offline"></span> Manual updates only';
            return;
        }
        resetCountdown();
        _countdownTick = setInterval(function () {
            if (document.hidden) return;
            _countdownSecs = Math.max(0, _countdownSecs - 1);
            updateCountdownDisplay();
        }, 1000);
    }

    document.addEventListener('visibilitychange', function () {
        startIntradayAutoRefresh();
        if (!document.hidden) resetCountdown();
    });

    startIntradayAutoRefresh();
    document.addEventListener('DOMContentLoaded', initRefreshStatus);

    // ─── Single Asset Refresh ─────────────────────────────────────────────────────
    async function refreshSingleData() {
        const ticker = window.STOCK_TICKER;
        document.getElementById('refreshDropdown')?.classList.remove('show');
        _intradayBusy = true;
        if (_intradayTimer) clearInterval(_intradayTimer);

        const btn = document.getElementById('refreshDataBtn');
        btn.disabled = true;
        btn.innerHTML = '<span class="btn-icon spin-icon">&#8635;</span> Crunching...';

        try {
            const response = await fetch('/api/data/refresh-single', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ticker: ticker })
            });
            const data = await response.json();
            if (response.ok && data.status === 'success') {
                const failed = (data.steps || []).filter(s => s.result === 'failed');
                if (failed.length) {
                    alert(data.message + "\n" + failed.map(s => `${s.label}: ${s.reason}`).join("\n"));
                }
                window.location.reload();
            } else {
                alert("Failed to refresh data: " + (data.message || "Unknown error"));
                btn.disabled = false;
                btn.innerHTML = '<span class="btn-icon">&#8635;</span> Refresh';
                _intradayBusy = false;
                startIntradayAutoRefresh();
            }
        } catch (e) {
            alert("Network error refreshing data.");
            btn.disabled = false;
            btn.innerHTML = '<span class="btn-icon">&#8635;</span> Refresh';
            _intradayBusy = false;
            startIntradayAutoRefresh();
        }
    }

    window.refreshSingleData = refreshSingleData;

    function toggleRefreshDropdown(event) {
        event.stopPropagation();
        const menu = document.getElementById('refreshDropdown');
        const open = menu.classList.toggle('show');
        document.getElementById('refreshDataBtn').setAttribute('aria-expanded', String(open));
    }
    window.toggleRefreshDropdown = toggleRefreshDropdown;
    document.addEventListener('click', event => {
        if (!event.target.closest('#refreshDropdown')) {
            document.getElementById('refreshDropdown')?.classList.remove('show');
            document.getElementById('refreshDataBtn')?.setAttribute('aria-expanded', 'false');
        }
    });
    document.getElementById('refreshDropdown')?.addEventListener('click', () => {
        document.getElementById('refreshDropdown').classList.remove('show');
        document.getElementById('refreshDataBtn').setAttribute('aria-expanded', 'false');
    });

    const repairModal = document.getElementById('price-repair-modal');
    if (repairModal) {
        const dateInput = document.getElementById('price-repair-date');
        const result = document.getElementById('price-repair-result');
        const sourcePanel = document.getElementById('price-repair-source');
        const mode = document.getElementById('price-repair-mode');
        const manual = document.getElementById('price-repair-manual');
        const checkButton = document.getElementById('price-repair-check');
        const applyButton = document.getElementById('price-repair-apply');
        const removeButton = document.getElementById('price-repair-remove');
        const manualGuidance = document.getElementById('price-repair-manual-guidance');
        let checked = null;
        const fields = ['Open', 'High', 'Low', 'Close', 'Volume'];

        function showRepairMessage(message) {
            result.replaceChildren();
            const paragraph = document.createElement('p');
            paragraph.textContent = message;
            result.appendChild(paragraph);
        }

        function updateRepairControls() {
            manual.hidden = mode.value !== 'manual';
            manualGuidance.hidden = mode.value !== 'manual';
            applyButton.disabled = !checked || (mode.value === 'yahoo' && !checked.yahoo_usable);
        }

        function showRepairComparison(check) {
            const table = document.createElement('table');
            table.className = 'table table-sm table-hover';
            const head = table.createTHead().insertRow();
            ['Source', ...fields].forEach(label => {
                const cell = document.createElement('th');
                cell.textContent = label;
                head.appendChild(cell);
            });
            const body = table.createTBody();
            [['Stored', check.stored], ['Fresh Yahoo', check.yahoo], ['Previous day', check.previous], ['Next day', check.next]].forEach(([label, bar]) => {
                const row = body.insertRow();
                [label, ...fields.map(field => bar ? String(bar[field]) : 'Unavailable')].forEach(value => {
                    const cell = row.insertCell();
                    cell.textContent = value;
                });
            });
            result.replaceChildren(table);
            const yahooStatus = document.createElement('p');
            yahooStatus.className = check.yahoo_usable ? 'text-muted' : 'text-warning';
            yahooStatus.textContent = check.yahoo_note;
            result.appendChild(yahooStatus);
            if (check.yahoo && fields.every(field => check.yahoo[field] === check.stored[field])) {
                const match = document.createElement('p');
                match.className = 'text-warning';
                match.textContent = 'Fresh Yahoo matches the stored bar exactly, so it cannot correct this value.';
                result.appendChild(match);
            }
            const note = document.createElement('p');
            note.textContent = `Related records: quant close ${check.quant_close ?? 'none'}, score history close ${check.score_close ?? 'none'}, current stock price ${check.current_price ?? 'none'}. Repair updates the selected daily bar and direct price records, recomputes stored indicator history from that date forward, recalculates the current Quant Score Band, and refreshes the Portfolio X-ray risk cache, Portfolio Heat Index and account performance figures when the ticker is held or watched. Score history, account value snapshots and alerts already sent are not rewritten.`;
            result.appendChild(note);
            if (check.saved_repair) {
                const saved = document.createElement('p');
                saved.textContent = 'A saved correction already exists for this date and will be reapplied after future Yahoo downloads.';
                result.appendChild(saved);
            }
        }

        mode.addEventListener('change', () => {
            updateRepairControls();
        });
        dateInput.addEventListener('change', () => {
            checked = null;
            sourcePanel.hidden = true;
            applyButton.disabled = true;
            removeButton.disabled = true;
            result.replaceChildren();
        });
        checkButton.addEventListener('click', async () => {
            checked = null;
            applyButton.disabled = true;
            removeButton.disabled = true;
            sourcePanel.hidden = true;
            checkButton.disabled = true;
            showRepairMessage('Checking stored history and Yahoo...');
            try {
                const params = new URLSearchParams({ ticker: window.STOCK_TICKER });
                if (dateInput.value) params.set('date', dateInput.value);
                const response = await fetch('/api/price-repair/check?' + params);
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || data.message || 'Check failed.');
                checked = data.check;
                dateInput.value = checked.date;
                showRepairComparison(checked);
                sourcePanel.hidden = false;
                removeButton.disabled = !checked.previous && !checked.next;
                const yahooOption = document.getElementById('price-repair-yahoo-option');
                yahooOption.disabled = !checked.yahoo_usable;
                mode.value = checked.yahoo_usable ? 'yahoo' : 'manual';
                updateRepairControls();
            } catch (error) {
                showRepairMessage(error.message);
            } finally {
                checkButton.disabled = false;
            }
        });
        removeButton.addEventListener('click', async () => {
            if (!checked || removeButton.disabled) return;
            if (!window.confirm(`Remove the ${checked.date} bar for ${checked.ticker}? This creates a gap in the price history.`)) return;
            removeButton.disabled = true;
            showRepairMessage('Removing invalid daily bar...');
            try {
                const response = await fetch('/api/price-repair/remove', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ticker: checked.ticker, date: checked.date, fingerprint: checked.fingerprint })
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || data.message || 'Removal failed.');
                showRepairMessage('Invalid bar removed. Reloading Stock Detail...');
                window.location.reload();
            } catch (error) {
                showRepairMessage(error.message);
                removeButton.disabled = false;
            }
        });
        applyButton.addEventListener('click', async () => {
            if (!checked) return;
            if (mode.value === 'manual' && (checked.previous || checked.next)) {
                const neighborLimit = Math.max(checked.previous?.Close || 0, checked.next?.Close || 0) * 10;
                for (const field of ['Open', 'High', 'Low', 'Close']) {
                    const value = Number(document.getElementById('price-repair-' + field.toLowerCase()).value);
                    if (value > neighborLimit) {
                        showRepairMessage('Replacement rejected: prices are over 10 times neighboring closes. Verify OHLCV for this exact date, or remove the invalid bar.');
                        return;
                    }
                }
            }
            const request = {
                ticker: window.STOCK_TICKER, date: checked.date,
                fingerprint: checked.fingerprint, source: mode.value,
                checked_yahoo_bar: checked.yahoo
            };
            if (mode.value === 'manual') {
                request.manual_bar = {};
                for (const field of fields) {
                    const input = document.getElementById('price-repair-' + field.toLowerCase());
                    if (input.value === '') {
                        showRepairMessage('Enter all five OHLCV values.');
                        return;
                    }
                    request.manual_bar[field] = Number(input.value);
                }
            }
            applyButton.disabled = true;
            showRepairMessage('Repairing daily price...');
            try {
                const response = await fetch('/api/price-repair/repair', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(request)
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || data.message || 'Repair failed.');
                showRepairMessage('Repair complete. Reloading Stock Detail...');
                window.location.reload();
            } catch (error) {
                showRepairMessage(error.message);
                applyButton.disabled = false;
            }
        });
    }

    // ─── Fullscreen Toggle ────────────────────────────────────────────────────────
    // These charts are server-rendered (visuals/ticker_charts.py's fig.to_html()), so
    // config.responsive never actually reacts to container size changes (rotation,
    // fullscreen) — width/height must be relayout'd explicitly, per AGENTS.md rule 18.
    var _STOCK_CHART_IDS = ['intraday-wrapper', 'live-price-wrapper', 'macro-wrapper', 'anomaly-wrapper', 'reverse-dcf-wrapper',
        'eps-estimates-wrapper', 'analyst-ratings-wrapper', 'price-targets-wrapper'];
    var _chartDefaultHeights = { 'live-price-wrapper': 400 };

    // styles.css gives every Plotly div a 400px minimum on mobile; a shorter chart would leave a gap.
    function _closedChartHeight(id) {
        var height = _chartDefaultHeights[id];
        return height && window.innerWidth <= 768 ? Math.max(height, 400) : height;
    }

    function _captureChartDefaultHeights() {
        _STOCK_CHART_IDS.forEach(function (id) {
            var wrapper = document.getElementById(id);
            var plotEl = wrapper && wrapper.querySelector('.js-plotly-plot');
            if (!plotEl || !plotEl.layout) return;
            _chartDefaultHeights[id] = plotEl.layout.height;
            if (_closedChartHeight(id) !== plotEl.layout.height) ChartFullscreen.relayoutForCurrentState(id, _stockChartOpts(id));
        });
    }

    // On desktop the chart wrapper lives inside .detail-right-column which has
    // position:sticky. Sticky elements form a CSS stacking context with z-index:auto
    // (paint step 7), so Bootstrap's navbar (z-index:1020, step 8) always paints on
    // top — making the fullscreen chart partially obscured. Fix: hide the navbar for
    // the duration of fullscreen mode. Also elevate the sticky column's z-index so the
    // fixed wrapper is above any other root-level stacking contexts.
    function _stockChartOpts(wrapperId) {
        return {
            forceWidth: true,
            getHeight: function () { return _closedChartHeight(wrapperId); },
            onEnter: function (wrapper) {
                var navbar = document.querySelector('.app-navbar');
                var stickyCol = wrapper.closest('.detail-right-column');
                if (navbar) navbar.style.display = 'none';
                if (stickyCol) stickyCol.style.zIndex = '10000';
            },
            onExit: function (wrapper) {
                var navbar = document.querySelector('.app-navbar');
                var stickyCol = wrapper.closest('.detail-right-column');
                if (navbar) navbar.style.display = '';
                if (stickyCol) stickyCol.style.zIndex = '';
            },
        };
    }

    function toggleFullscreen(wrapperId) {
        ChartFullscreen.toggle(wrapperId, _stockChartOpts(wrapperId));
    }

    window.toggleFullscreen = toggleFullscreen;

    document.addEventListener('DOMContentLoaded', _captureChartDefaultHeights);

    window.addEventListener('resize', function () {
        _STOCK_CHART_IDS.forEach(function (id) {
            ChartFullscreen.relayoutForCurrentState(id, _stockChartOpts(id));
        });
    });

    // ─── Risk-Based Position Sizing ───────────────────────────────────────────────
    let _sizingTimer = null;
    let _sizingRequest = 0;

    function setSizingText(id, text) {
        document.getElementById(id).textContent = text;
    }

    function queueSizing() {
        clearTimeout(_sizingTimer);
        _sizingTimer = setTimeout(loadSizing, 400);
    }

    function loadSizing() {
        const request = ++_sizingRequest;
        const query = new URLSearchParams({ ticker: window.STOCK_TICKER, account: document.getElementById("ps-account").value });
        const risk = parseFloat(document.getElementById("ps-risk-pct").value);
        const stop = parseFloat(document.getElementById("ps-stop-multiple").value);
        if (risk > 0) query.set("risk_pct", risk);
        if (stop > 0) query.set("stop_multiple", stop);
        fetch("/api/position-sizing?" + query)
            .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
            .then(function (data) { if (request === _sizingRequest) renderSizing(data.sizing); })
            .catch(function () {
                if (request === _sizingRequest) renderSizing({ problem: "failed", problem_text: "The position size could not be worked out. Try again.", notes: [] });
            });
    }

    function sizingSharesText(s) {
        if (s.amount <= 0) return "0";
        if (s.shares === 0) {
            return s.shares_fractional + " — one whole share costs " + formatCurrency(s.one_share_value, window.BASE_CURRENCY) + ", more than this limit";
        }
        return s.shares.toLocaleString() + " whole (" + s.shares_fractional.toLocaleString(undefined, { maximumFractionDigits: 4 }) + ")";
    }

    function renderSizing(s) {
        const base = window.BASE_CURRENCY;
        const money = value => value == null ? "—" : formatCurrency(value, base);
        const sized = !s.problem;

        const problem = document.getElementById("ps-problem");
        problem.textContent = s.problem_text || "";
        problem.classList.toggle("d-none", sized);

        setSizingText("ps-current-price", s.price ? formatCurrency(s.price, s.currency) : "—");
        setSizingText("ps-account-value", money(s.account_value));
        setSizingText("ps-atr", s.atr_pct ? (s.atr_pct * 100).toFixed(2) + "%" + (s.price ? " (" + formatCurrency(s.price * s.atr_pct, s.currency) + ")" : "") : "—");
        setSizingText("ps-stop-loss", sized && s.stop_price != null ? formatCurrency(s.stop_price, s.currency) : "—");
        setSizingText("ps-held", money(s.held_value));
        setSizingText("ps-amount", sized ? money(s.amount) : "—");
        setSizingText("ps-shares", sized ? sizingSharesText(s) : "—");
        setSizingText("ps-rule", sized ? s.rule_label : "—");
        setSizingText("ps-buy-now", sized ? money(s.buy_now_amount) : "—");
        setSizingText("ps-position-value", sized ? money(s.position_value) + " (" + s.position_weight_pct + "% of the account)" : "—");
        setSizingText("ps-at-risk", sized ? money(s.stop_loss) : "—");
        setSizingText("ps-gap-loss", sized
            ? money(s.gap_loss) + " at " + s.gap_pct + "% down" + (s.gap_risk_multiple != null && s.gap_loss > 0 ? ", " + s.gap_risk_multiple + " times your risk per position" : "")
            : "—");

        const notes = document.getElementById("ps-notes");
        notes.replaceChildren(...(s.notes || []).map(function (text) {
            const item = document.createElement("li");
            item.textContent = text;
            return item;
        }));
        notes.classList.toggle("d-none", !(s.notes || []).length);

        queuePretradeCheck(window.STOCK_TICKER, sized ? s.amount : null, document.getElementById("ps-account").value);
    }

    var _pretradeCheckTimer = null;
    var _pretradeRequest = 0;

    function queuePretradeCheck(ticker, positionValueBase, scope) {
        const verdictEl = document.getElementById("ps-pretrade-verdict");
        const detailRow = document.getElementById("ps-pretrade-detail-row");
        const detailEl  = document.getElementById("ps-pretrade-detail");
        if (!verdictEl) return;

        if (_pretradeCheckTimer) clearTimeout(_pretradeCheckTimer);
        const request = ++_pretradeRequest;

        if (positionValueBase == null || positionValueBase <= 0) {
            verdictEl.textContent = "—";
            verdictEl.className = "ps-value";
            if (detailRow) detailRow.classList.add("d-none");
            return;
        }

        verdictEl.textContent = "Checking…";
        verdictEl.className = "ps-value";
        if (detailRow) detailRow.classList.add("d-none");

        _pretradeCheckTimer = setTimeout(function () {
            fetch("/api/risk-orchestrator/pretrade-check?ticker=" + encodeURIComponent(ticker) +
                "&value=" + encodeURIComponent(positionValueBase) + "&scope=" + encodeURIComponent(scope))
                .then(function (r) { return r.json(); })
                .then(function (data) {
                    if (request !== _pretradeRequest) return;
                    if (data.code === "no_holdings") {
                        renderPretradeVerdict({ verdict: null, data_warnings: ["This account holds nothing yet, so there is no portfolio to compare with."] }, verdictEl, detailRow, detailEl);
                        return;
                    }
                    if (data.status !== "success") {
                        verdictEl.textContent = "Unavailable";
                        verdictEl.className = "ps-value";
                        return;
                    }
                    renderPretradeVerdict(data.check, verdictEl, detailRow, detailEl);
                })
                .catch(function () {
                    if (request !== _pretradeRequest) return;
                    verdictEl.textContent = "Unavailable";
                    verdictEl.className = "ps-value";
                });
        }, 500);
    }

    var _pretradeVerdictClass = { approve: "metric-excellent", warn: "metric-neutral", reject: "metric-poor" };
    var _pretradeVerdictLabel = { approve: "Approve", warn: "Warn", reject: "Reject" };

    function renderPretradeVerdict(check, verdictEl, detailRow, detailEl) {
        if (check.verdict == null) {
            verdictEl.textContent = "No verdict";
            verdictEl.className = "ps-value";
            if (detailRow && detailEl) {
                const reasons = [];
                if (check.unavailable_inputs && check.unavailable_inputs.length) {
                    reasons.push("could not compute " + check.unavailable_inputs.join(", "));
                }
                (check.data_warnings || []).forEach(function (w) { reasons.push(w); });
                if (check.price_note) reasons.push(check.price_note);
                detailEl.textContent = reasons.join(" — ") || "Risk inputs unavailable.";
                detailRow.classList.remove("d-none");
            }
            return;
        }

        const cls = _pretradeVerdictClass[check.verdict] || "";
        verdictEl.textContent = _pretradeVerdictLabel[check.verdict] || check.verdict;
        verdictEl.className = "ps-value " + cls;

        if ((check.verdict === "approve" && !check.price_note) || !detailRow || !detailEl) {
            if (detailRow) detailRow.classList.add("d-none");
            return;
        }

        var parts = [];
        if (check.phi_score_before != null && check.phi_score != null) {
            parts.push("Heat Index " + check.phi_score_before + " \u2192 " + check.phi_score);
        }
        if (check.red_constraints && check.red_constraints.length) {
            parts.push(check.red_constraints.join(", ") + " Red");
        } else if (check.breached_constraint) {
            parts.push(check.breached_constraint + " constraint");
        }
        if (check.suggested_reduced_value != null) {
            parts.push("try up to " + formatCurrency(check.suggested_reduced_value, window.BASE_CURRENCY));
        }
        if (check.price_note) parts.push(check.price_note);
        detailEl.textContent = parts.length ? parts.join(" — ") : "Elevated portfolio risk tier.";
        detailRow.classList.remove("d-none");
    }

    document.addEventListener("DOMContentLoaded", function () {
        // The panel is left out while the quote currency is not known.
        const panel = document.getElementById("position-sizing-panel");
        if (!panel) return;
        ["ps-account", "ps-risk-pct", "ps-stop-multiple"].forEach(function (id) {
            document.getElementById(id).addEventListener("input", queueSizing);
        });
        panel.addEventListener("toggle", function () { if (panel.open) loadSizing(); });
    });

})();

function startNameEdit() {
    document.getElementById('name-edit-input').value =
        document.getElementById('company-name-display').textContent.trim();
    document.getElementById('name-edit-form').hidden = false;
    document.getElementById('name-edit-btn').hidden = true;
    document.getElementById('name-edit-input').focus();
}

function cancelNameEdit() {
    document.getElementById('name-edit-form').hidden = true;
    document.getElementById('name-edit-btn').hidden = false;
}

function toggleSetTargetsPanel() {
    var panel = document.getElementById('setTargetsPanel');
    if (panel) panel.classList.toggle('d-none');
}

function toggleTargetAllAccountsMode() {
    var allRow = document.getElementById('targetAllAccountsRow');
    var perAccountRows = document.getElementById('targetPerAccountRows');
    var useAll = document.getElementById('targetSetForAll').checked;
    if (allRow) allRow.classList.toggle('d-none', !useAll);
    if (perAccountRows) perAccountRows.classList.toggle('d-none', useAll);
}

function _targetInputValue(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    var raw = el.value.trim();
    if (raw === '') return null;
    var num = parseFloat(raw);
    if (isNaN(num) || num <= 0) return null;
    if (window.STOCK_CURRENCY === 'GBp') num = num * 100.0;
    return num;
}

function _targetResetChecked(id) {
    var el = document.getElementById(id);
    return el ? el.checked : true;
}

async function _postHoldingPriceLimit(accountId, ticker, target) {
    const response = await fetch('/api/accounts/holding-price-limit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ account_id: accountId, ticker: ticker }, target))
    });
    const data = await response.json();
    if (!response.ok || data.status !== 'success') {
        throw new Error(data.message || 'Failed to save target.');
    }
    return data;
}

function renderCurrentTargetsDisplay(limitsByAccount) {
    var container = document.getElementById('currentTargetsDisplay');
    if (!container) return;
    var currency = window.STOCK_CURRENCY;
    var fmt = formatCurrency;
    var rows = (window.TARGET_ACCOUNTS || [])
        .map(function (acc) {
            var limits = limitsByAccount[acc.account_id] || {};
            if (limits.low_limit == null && limits.high_limit == null) return null;
            var low = limits.low_limit != null ? fmt(limits.low_limit, currency) : 'Not set';
            var high = limits.high_limit != null ? fmt(limits.high_limit, currency) : 'Not set';
            return '<div class="sub-account-row"><div class="sub-account-name">' +
                escapeHtml(acc.name) + '</div><div>Low: <strong>' + low +
                '</strong> &nbsp;|&nbsp; High: <strong>' + high + '</strong></div></div>';
        })
        .filter(function (html) { return html !== null; });
    container.innerHTML = rows.length
        ? '<h3 class="text-sm-caps">Your Targets</h3>' + rows.join('')
        : '';
}

async function saveTargets() {
    const statusEl = document.getElementById('setTargetsStatus');
    const ticker = window.STOCK_TICKER;
    const useAll = document.getElementById('targetSetForAll').checked;
    statusEl.textContent = 'Saving...';

    const limitsByAccount = Object.assign({}, window.HOLDING_PRICE_LIMITS || {});
    const failedAccounts = [];
    for (const acc of window.TARGET_ACCOUNTS) {
        const suffix = useAll ? 'all' : acc.account_id;
        const target = {
            low_limit: _targetInputValue('target-low-' + suffix),
            high_limit: _targetInputValue('target-high-' + suffix),
            low_reset_on_reach: _targetResetChecked('target-low-reset-' + suffix),
            high_reset_on_reach: _targetResetChecked('target-high-reset-' + suffix)
        };
        try {
            await _postHoldingPriceLimit(acc.account_id, ticker, target);
            limitsByAccount[acc.account_id] = target;
        } catch (e) {
            failedAccounts.push(acc.name);
        }
    }
    window.HOLDING_PRICE_LIMITS = limitsByAccount;
    renderCurrentTargetsDisplay(limitsByAccount);

    if (failedAccounts.length) {
        statusEl.textContent = 'Failed to save for: ' + failedAccounts.join(', ');
    } else {
        statusEl.textContent = 'Saved.';
        setTimeout(function () { statusEl.textContent = ''; }, 3000);
    }
}

document.addEventListener('DOMContentLoaded', function () {
    if (window.TARGET_ACCOUNTS && window.TARGET_ACCOUNTS.length) {
        renderCurrentTargetsDisplay(window.HOLDING_PRICE_LIMITS || {});
    }
});

function saveNameOverride(reset) {
    var name = reset ? '' : document.getElementById('name-edit-input').value.trim();
    fetch('/api/ticker/' + window.STOCK_TICKER + '/name-override', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ display_name: name })
    })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.status === 'success') {
            location.reload();
        }
    });
}

function toggleAddNotePanel() {
    var panel = document.getElementById('addNotePanel');
    if (panel) panel.classList.toggle('d-none');
}

function saveTickerNote() {
    var statusEl = document.getElementById('addNoteStatus');
    var noteText = document.getElementById('newNoteTextarea').value.trim();
    if (!noteText) return;
    statusEl.textContent = 'Saving...';
    fetch('/api/ticker/' + window.STOCK_TICKER + '/notes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note_text: noteText })
    })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.status === 'success') {
            location.reload();
        } else {
            statusEl.textContent = data.message || 'Failed to save note.';
        }
    })
    .catch(function() { statusEl.textContent = 'Network error saving note.'; });
}

function toggleEditNotePanel(noteId) {
    var view = document.getElementById('note-view-' + noteId);
    var panel = document.getElementById('note-edit-' + noteId);
    if (view) view.classList.toggle('d-none');
    if (panel) panel.classList.toggle('d-none');
}

function saveEditedNote(noteId) {
    var noteText = document.getElementById('note-edit-textarea-' + noteId).value.trim();
    if (!noteText) return;
    fetch('/api/ticker/' + window.STOCK_TICKER + '/notes/' + noteId, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note_text: noteText })
    })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.status === 'success') {
            location.reload();
        } else {
            alert(data.message || 'Failed to save note.');
        }
    });
}

function deleteTickerNote(noteId) {
    if (!confirm('Delete this note? This cannot be undone.')) return;
    fetch('/api/ticker/' + window.STOCK_TICKER + '/notes/' + noteId, { method: 'DELETE' })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.status === 'success') {
            location.reload();
        } else {
            alert(data.message || 'Failed to delete note.');
        }
    });
}

function toggleNotesSection() {
    var body = document.getElementById('notesSectionBody');
    var icon = document.getElementById('notesToggleIcon');
    var visible = !body.classList.contains('d-none');
    if (visible) {
        body.classList.add('d-none');
        icon.innerHTML = '&#9654;';
    } else {
        body.classList.remove('d-none');
        icon.innerHTML = '&#9660;';
    }
}

function toggleNoteTruncate(noteId) {
    var body = document.getElementById('note-view-' + noteId);
    var link = document.getElementById('note-toggle-link-' + noteId);
    var expanded = body.classList.toggle('note-expanded');
    link.textContent = expanded ? 'Show less' : 'Show more';
}
