(function () {
    var POLL_MS = 60000;
    var countdown = POLL_MS / 1000;
    var countdownTimer = null;

    // ── Shared state: populated by each fetch, narrative builds once all three arrive ──
    var _state = { hmm: null, vix: null, trap: null };

    // ── Scope filter: applies to the table and the alert strip; the situation card's
    // narrative/severity and the lifecycle arc highlighting stay market-wide by design ──
    var _tmAllRows = [];
    var _tmPortfolioTickers = new Set();
    var _tmWatchlistTickers = new Set();
    var _tmActiveScope = 'portfolio';

    function _tmInScope(ticker) {
        if (_tmActiveScope === 'portfolio') return _tmPortfolioTickers.has(ticker);
        if (_tmActiveScope === 'watchlist') return _tmWatchlistTickers.has(ticker);
        return true;
    }

    function _tmFilteredRows() {
        return _tmAllRows.filter(function (r) { return _tmInScope(r.ticker); });
    }

    // ── Style maps ──────────────────────────────────────────────────────────────────────
    var PHASE_STYLE = {
        'ACTIVE_SELLOFF':      { bg: 'rgba(255,77,77,.15)',   color: '#ff4d4d',  border: '#ff4d4d',  label: 'ACTIVE SELLOFF' },
        'BULL_TRAP_RISK':      { bg: 'rgba(255,170,0,.12)',   color: '#ffaa00',  border: '#ffaa00',  label: 'BULL TRAP RISK' },
        'CAPITULATION_FORMING':{ bg: 'rgba(255,136,136,.12)', color: '#ff8888',  border: '#ff8888',  label: 'CAPITULATION' },
        'BEAR_TRAP_RISK':      { bg: 'rgba(77,166,255,.12)',  color: '#4da6ff',  border: '#4da6ff',  label: 'BEAR TRAP RISK' },
        'ACCUMULATION':        { bg: 'rgba(0,255,204,.1)',    color: '#00ffcc',  border: '#00ffcc',  label: 'ACCUMULATION' },
        'CAUTION':             { bg: 'rgba(255,204,0,.1)',    color: '#ffcc00',  border: '#ffcc00',  label: 'CAUTION' },
        'NEUTRAL':             { bg: 'rgba(128,128,128,.1)',  color: '#888',     border: '#555',     label: 'NEUTRAL' },
    };
    var HMM_PILL_STYLE = {
        'Bull':  { bg: 'rgba(0,255,0,.15)',   color: '#00ff00', border: '#00cc00' },
        'Chop':  { bg: 'rgba(255,170,0,.15)', color: '#ffaa00', border: '#cc8800' },
        'High Volatility': { bg: 'rgba(255,77,77,.18)', color: '#ff4d4d', border: '#cc2222' },
    };
    var BULL_STYLE  = { 'SEVERE_TRAP_RISK': { color: '#ff4d4d', label: 'SEVERE' }, 'ELEVATED_RISK': { color: '#ffaa00', label: 'ELEVATED' }, 'ACTIVE_SELLOFF': { color: '#ff4d4d', label: 'SELLOFF' }, 'SAFE': { color: '#444', label: '—' } };
    var BEAR_STYLE  = { 'CONFIRMED_BEAR_TRAP': { color: '#4da6ff', label: 'CONFIRMED' }, 'POSSIBLE_BEAR_TRAP': { color: '#88aaff', label: 'POSSIBLE' }, 'SAFE': { color: '#444', label: '—' } };
    var CAP_STYLE   = { 'CAPITULATION_FORMING': { color: '#ff8888', label: 'FORMING' }, 'WATCH': { color: '#ffcc00', label: 'WATCH' }, 'NONE': { color: '#444', label: '—' } };
    var WYK_STYLE   = { 'ACCUMULATION_PHASE': { color: '#00ffcc', label: 'ACTIVE' }, 'SQUEEZE_FORMING': { color: '#00ccaa', label: 'SQUEEZE' }, 'NONE': { color: '#444', label: '—' } };

    // ── Utility ─────────────────────────────────────────────────────────────────────────
    function pill(style, label) {
        return '<span style="display:inline-block;padding:2px 7px;border-radius:10px;font-size:10px;font-weight:700;background:' + style.bg + ';color:' + style.color + ';border:1px solid ' + style.border + ';">' + label + '</span>';
    }
    function signalCell(styleMap, level) {
        var s = styleMap[level] || { color: '#444', label: level || '—' };
        return '<span style="color:' + s.color + ';font-weight:600;font-size:11px;">' + s.label + '</span>';
    }
    function emaColor(val) {
        if (val == null) return '#888';
        return val < -5 ? '#ff4d4d' : val < 0 ? '#ffaa00' : val > 3 ? '#00ff00' : '#aaa';
    }
    function rsiColor(val) {
        if (val == null) return '#888';
        return val < 25 ? '#ff4d4d' : val < 35 ? '#ffaa00' : val > 70 ? '#00ccff' : '#aaa';
    }
    // Overwritten by the levels the server sends.
    var _vixElevatedLevel = 0.80;
    var _vixAlertLevel = 0.95;
    var _regimeIsCurrent = true;
    function vixColor(p) {
        return p >= _vixAlertLevel ? '#ff4d4d' : p >= _vixElevatedLevel ? '#ffaa00' : '#00cc44';
    }
    function vixLabel(p) {
        return p >= _vixAlertLevel ? 'VERY HIGH' : p >= _vixElevatedLevel ? 'HIGHER THAN USUAL' : 'USUAL RANGE';
    }
    // Rounded down, so a value just under a level never shows as the level.
    function wholePercent(p) {
        return Math.floor(p * 100 + 1e-9) + '%';
    }

    // ── Dominant phase helper ────────────────────────────────────────────────────────────
    var ALERT_PHASES = ['ACTIVE_SELLOFF', 'BULL_TRAP_RISK', 'CAPITULATION_FORMING', 'BEAR_TRAP_RISK', 'ACCUMULATION'];
    function dominantPhase(rows) {
        var counts = {};
        (rows || []).forEach(function (r) {
            if (ALERT_PHASES.indexOf(r.phase) >= 0) counts[r.phase] = (counts[r.phase] || 0) + 1;
        });
        var best = null, bestN = 0;
        Object.keys(counts).forEach(function (p) { if (counts[p] > bestN) { best = p; bestN = counts[p]; } });
        return best;
    }
    function alertCount(rows) {
        return (rows || []).filter(function (r) { return ALERT_PHASES.indexOf(r.phase) >= 0; }).length;
    }

    // ── Narrative engine ─────────────────────────────────────────────────────────────────
    //
    // Severity levels: 0=calm(green) 1=watch(blue) 2=caution(amber) 3=danger(red)
    var SEV_COLORS  = ['#00cc44', '#4da6ff', '#ffaa00', '#ff4d4d'];
    var SEV_LABELS  = ['CALM', 'WATCH', 'CAUTION', 'DANGER'];
    var SEV_BG      = ['rgba(0,204,68,.06)', 'rgba(77,166,255,.06)', 'rgba(255,170,0,.07)', 'rgba(255,77,77,.08)'];

    function buildSituation(hmm, vix, trapRows) {
        var hmmLabel  = hmm && _regimeIsCurrent && HMM_PILL_STYLE[hmm.label] ? hmm.label : null;
        var vixValue  = vix && vix.is_current ? vix.percentile : null;
        var dom       = dominantPhase(trapRows);
        var vixUnknown  = vixValue === null;
        var vixVeryHigh = !vixUnknown && vixValue >= _vixAlertLevel;
        var vixHigh     = !vixUnknown && vixValue >= _vixElevatedLevel;
        var vixText     = vixUnknown ? '' : 'The VIX closed at ' + vix.close.toFixed(1) + ', higher than on ' + wholePercent(vixValue) + ' of trading days since ' + vix.history_from.slice(0, 4) + '. ';
        var watchVix    = 'VIX percentile — ' + wholePercent(_vixElevatedLevel) + ' or above is higher than usual, ' + wholePercent(_vixAlertLevel) + ' or above is very high';
        var hmmHighVol  = hmmLabel === 'High Volatility';
        var hmmChop   = hmmLabel === 'Chop';
        var hmmBull   = hmmLabel === 'Bull';

        var sev, title, narrative, watch;

        // Unknown inputs first: every later branch states something about both the regime and the VIX.
        if (!hmmLabel) {
            sev = vixVeryHigh ? 3 : vixHigh ? 2 : 1;
            title = vixVeryHigh ? 'Very high VIX — market regime not known'
                : vixHigh ? 'VIX higher than usual — market regime not known'
                : 'Market regime not known';
            narrative = 'There is no up-to-date Market Regime (HMM) reading, so this page cannot say whether SPY is in a Bull, Chop or High Volatility regime. '
                + (vixUnknown ? 'There is no up-to-date VIX percentile either. ' : vixText)
                + 'The ticker table below does not depend on either reading.';
            watch = ['The next Market Regime (HMM) run — it brings the regime back',
                     'The date shown under each reading in the strip below'];

        } else if (vixUnknown) {
            sev = hmmHighVol ? 2 : 1;
            title = hmmLabel + ' regime — VIX percentile not known';
            narrative = 'SPY is in a ' + hmmLabel + ' regime (HMM), but there is no up-to-date VIX percentile, so this page cannot say how nervous the options market is. '
                + 'Read the ticker signals below without assuming a calm market.';
            watch = ['The next Quantamental Analysis Engine run — it brings the VIX percentile back',
                     'The VIX itself on the Markets page meanwhile'];

        // Priority waterfall — most severe first
        } else if (hmmHighVol && vixVeryHigh) {
            sev = 3;
            title = 'High Volatility regime and a very high VIX';
            narrative = 'SPY is in a High Volatility regime (HMM): its recent daily moves are large. ' + vixText
                + 'So both the past moves and the moves the options market expects are unusually large. '
                + 'Neither reading says which way prices go next, and losses and rebounds are both larger than usual in such markets.';
            watch = [watchVix,
                     'Capitulation signatures in the ticker table — heavy selling with a very low RSI',
                     'HMM state — a change to Chop would show that daily moves are getting smaller'];

        } else if (hmmHighVol && vixHigh) {
            sev = 3;
            title = 'High Volatility regime with a VIX higher than usual';
            narrative = 'SPY is in a High Volatility regime (HMM). ' + vixText
                + 'The options market expects larger moves than on most days, but not extreme ones.';
            watch = [watchVix,
                     'HMM state — a change to Chop would show that daily moves are getting smaller'];

        } else if (hmmHighVol && dom === 'BULL_TRAP_RISK') {
            sev = 3;
            title = 'Bull Trap risk inside a High Volatility regime — high danger';
            narrative = 'SPY is in a High Volatility regime and individual stocks are bouncing on low volume. '
                + 'A Bull Trap in such a regime can come before a second leg down: volume on down days is clearly higher than on up days. '
                + vixText + 'That is within its usual range, so the options market does not expect extreme moves.';
            watch = ['Volume on the next up-day — an increase would be the first sign of real buying interest',
                     watchVix];

        } else if (hmmHighVol && dom === 'CAPITULATION_FORMING') {
            sev = 2;
            title = 'Capitulation signs in a High Volatility regime';
            narrative = 'SPY is in a High Volatility regime and some tickers show capitulation signs: very heavy selling with a low RSI. '
                + 'This can be the last wave of selling before a low, or a step in a longer fall. '
                + 'It is not a buy signal; volume drying up in the next sessions would support a low.';
            watch = ['Wick patterns — a candle closing in the upper half of its range shows buyers stepping in',
                     'Volume in the next sessions — the Wyckoff pattern needs it to shrink after the heavy selling',
                     watchVix];

        } else if (hmmHighVol && dom === 'ACCUMULATION') {
            sev = 2;
            title = 'High Volatility regime, but bases are quietly forming';
            narrative = 'SPY is in a High Volatility regime while some tickers show Wyckoff accumulation patterns: Bollinger Bands squeezing, ATR shrinking, volume drying up. '
                + 'A base that forms in such a regime can come before a recovery, but it can also fail and break lower.';
            watch = ['A breakout above the squeeze range on higher volume',
                     'HMM — a change to Chop would show that daily moves are getting smaller',
                     watchVix];

        } else if (hmmHighVol) {
            sev = 2;
            title = dom ? 'High Volatility regime — ' + PHASE_STYLE[dom].label + ' leads the ticker signals'
                : 'High Volatility regime — no ticker signals';
            narrative = 'SPY is in a High Volatility regime: its recent daily moves are large. '
                + (dom ? 'The most common lifecycle phase among the flagged tickers is ' + PHASE_STYLE[dom].label + '. '
                    : 'No monitored ticker is in an alert phase. ')
                + vixText + 'The range of outcomes from here is wide.';
            watch = ['Changes in the ticker table — a new leading phase would add information',
                     'HMM state — a change to Chop would show that daily moves are getting smaller',
                     watchVix];

        } else if (vixVeryHigh) {
            sev = 3;
            title = 'Very high VIX in a ' + hmmLabel + ' regime';
            narrative = vixText
                + 'The options market expects unusually large S&P 500 moves, while SPY itself is not in a High Volatility regime. '
                + 'Such a reading can come before larger falls, and it can also pass without one. It is not a sell signal.';
            watch = [watchVix,
                     'HMM state — a change to High Volatility would show that the large moves have arrived',
                     'Ticker phases — many ACTIVE SELLOFF signals would show that selling is broad'];

        } else if (vixHigh) {
            sev = 2;
            title = 'VIX higher than usual in a ' + hmmLabel + ' regime';
            narrative = 'SPY is in a ' + hmmLabel + ' regime. ' + vixText
                + 'The options market expects larger moves than on most days. That is a reason for care, not a forecast of a fall.';
            watch = [watchVix,
                     'HMM state — a change to High Volatility would show that the large moves have arrived'];

        } else if (hmmChop && dom === 'BULL_TRAP_RISK') {
            sev = 1;
            title = 'Caution on low-volume bounces';
            narrative = 'SPY is in a Chop regime: daily moves are larger than in a calm market, without a High Volatility reading. '
                + 'Some stocks are bouncing after a sell-off on clearly lower volume than the sell-off had. That is the classic Bull Trap setup. '
                + 'The VIX is in its usual range, so the weakness looks limited to these names so far.';
            watch = ['Volume on the next up-session — a clear increase would show real demand',
                     'HMM state — a change to High Volatility would make this weakness weigh more',
                     watchVix];

        } else if (hmmChop && dom === 'CAPITULATION_FORMING') {
            sev = 1;
            title = 'Capitulation signs in a choppy market';
            narrative = 'SPY is in a Chop regime, while some tickers show very heavy selling with a low RSI. '
                + 'This can mark a local low in these names, or a step in a longer fall. '
                + 'The VIX is in its usual range.';
            watch = ['Wick patterns and closing prices — they show whether buyers step in',
                     'Volume drying up in the next sessions — a Wyckoff base needs it'];

        } else if (hmmChop && dom === 'ACCUMULATION') {
            sev = 1;
            title = 'Accumulation bases forming in a choppy market';
            narrative = 'Some tickers are forming Wyckoff accumulation bases (tight Bollinger squeeze, shrinking ATR) while SPY is in a Chop regime. '
                + 'A base can come before a breakout in either direction. The VIX is in its usual range.';
            watch = ['A breakout from the squeeze range on higher volume',
                     'HMM state — a change to Bull would support a breakout upwards'];

        } else if (hmmChop && dom === 'BEAR_TRAP_RISK') {
            sev = 1;
            title = 'False breakdowns in some tickers';
            narrative = 'SPY is in a Chop regime and some tickers show Bear Trap patterns: short breaks below support on low volume that recover at once. '
                + 'Traders who sold on the break are holding losing positions as the price turns back up. '
                + 'The VIX is in its usual range.';
            watch = ['Volume on the recovery — higher volume supports it',
                     'SPY support levels — a break there would work against these recoveries'];

        } else if (hmmChop && dom === 'ACTIVE_SELLOFF') {
            sev = 2;
            title = 'Active selling pressure in a choppy market';
            narrative = 'Several tickers are in an active selloff while SPY is in a Chop regime. '
                + 'The VIX is in its usual range, so the selling is not showing up in what the options market expects for the whole S&P 500. '
                + 'Selling that starts in a few names can still spread.';
            watch = ['Whether the selling spreads to other sectors',
                     watchVix,
                     'HMM state — a change to High Volatility would show that the whole market is moving more'];

        } else if (hmmChop) {
            sev = 0;
            title = 'Choppy market with no leading signal';
            narrative = 'SPY is in a Chop regime: daily moves are larger than in a calm market, without a High Volatility reading. '
                + 'No trap, capitulation or accumulation pattern leads the ticker table. '
                + 'The VIX is in its usual range.';
            watch = ['A breakout from the recent range on higher volume, up or down',
                     'Bull Trap patterns after a pullback'];

        } else if (hmmBull && dom === 'BULL_TRAP_RISK') {
            sev = 0;
            title = 'Bull market with pockets of weakness';
            narrative = 'SPY is in a Bull regime, but some tickers show Bull Trap patterns after local sell-offs. '
                + 'Weakness in single names is common in a calm market. '
                + 'The VIX is in its usual range.';
            watch = ['Whether the weakness stays in a few names or spreads',
                     'SPY itself — if it starts to weaken too, the regime may change'];

        } else if (hmmBull && dom === 'ACCUMULATION') {
            sev = 0;
            title = 'Bull market with bases forming';
            narrative = 'SPY is in a Bull regime and some tickers are forming Wyckoff accumulation bases. '
                + 'A base can come before a breakout in either direction. '
                + 'The VIX is in its usual range.';
            watch = ['Breakouts from the squeeze range on higher volume',
                     'RSI above 50 on the breakout — momentum is following the price'];

        } else if (dom) {
            sev = 1;
            title = 'Bull market with ' + PHASE_STYLE[dom].label + ' signals in some tickers';
            narrative = 'SPY is in a Bull regime and the VIX is in its usual range, but some monitored tickers are flagged. '
                + 'The most common lifecycle phase among them is ' + PHASE_STYLE[dom].label + '. '
                + 'These are signals in single names, not a reading of the whole market.';
            watch = ['The ticker table — whether more names join the same phase',
                     'HMM state — a change to Chop or High Volatility would make these signals weigh more'];

        } else {
            sev = 0;
            title = 'Clear conditions — bull market, no active traps';
            narrative = 'SPY is in a Bull regime with small daily moves, and the VIX is in its usual range. '
                + 'No trap, capitulation or lifecycle signal is active across the monitored tickers.';
            watch = ['A sudden rise of the VIX',
                     'Bull Trap patterns after a pullback'];

        }

        // ── Render the situation card ────────────────────────────────────────────────────
        var card  = document.getElementById('situation-card');
        var color = SEV_COLORS[sev];
        var bg    = SEV_BG[sev];

        card.style.borderLeftColor = color;
        card.style.background = bg;

        document.getElementById('sit-severity-label').style.color   = color;
        document.getElementById('sit-severity-label').textContent    = SEV_LABELS[sev];
        document.getElementById('sit-title').textContent             = title;
        document.getElementById('sit-narrative').textContent         = narrative;

        var watchHtml = '<strong style="color:#666;font-size:11px;text-transform:uppercase;letter-spacing:0.8px;">Watch for:</strong><ul style="margin:6px 0 0 0;padding-left:18px;">';
        watch.forEach(function (w) { watchHtml += '<li style="margin-bottom:4px;">' + w + '</li>'; });
        watchHtml += '</ul>';
        document.getElementById('sit-watch').innerHTML = watchHtml;

        // Compact "you are here" arc in the header
        var arcPhases = [
            { key: 'ACTIVE_SELLOFF',       label: 'Selloff',   col: '#ff4d4d' },
            { key: 'BULL_TRAP_RISK',        label: 'Bull Trap', col: '#ffaa00' },
            { key: 'CAPITULATION_FORMING',  label: 'Cap',       col: '#ff8888' },
            { key: 'ACCUMULATION',          label: 'Base',      col: '#00ffcc' },
            { key: 'NEUTRAL',               label: 'Recovery',  col: '#00ff00' },
        ];
        var arcHtml = '';
        arcPhases.forEach(function (p, i) {
            var active = dom === p.key;
            var opacity = active ? '1' : '0.28';
            var border  = active ? ('2px solid ' + p.col) : '1px solid rgba(255,255,255,.08)';
            var bg2     = active ? ('rgba(' + hexToRgb(p.col) + ',.18)') : 'transparent';
            arcHtml += '<span style="font-size:10px;padding:3px 8px;border-radius:12px;border:' + border + ';color:' + p.col + ';opacity:' + opacity + ';white-space:nowrap;background:' + bg2 + ';">' + p.label + '</span>';
            if (i < arcPhases.length - 1) arcHtml += '<span style="color:#333;font-size:11px;">&#8594;</span>';
        });
        document.getElementById('sit-arc').innerHTML = arcHtml;

        card.classList.remove('d-none');
    }

    function hexToRgb(hex) {
        var r = parseInt(hex.slice(1,3),16), g = parseInt(hex.slice(3,5),16), b = parseInt(hex.slice(5,7),16);
        return r + ',' + g + ',' + b;
    }

    function tryRenderSituation() {
        if (_state.hmm === undefined || _state.vix === undefined || _state.trap === undefined) return;
        buildSituation(_state.hmm, _state.vix, _state.trap);
        renderVixStrip(_state.vix);
        renderHmmStrip(_state.hmm);
        renderTrapStrip(_state.trap);
    }

    // ── Signal strip renderers ────────────────────────────────────────────────────────────
    function renderHmmStrip(hmm) {
        if (!hmm) {
            document.getElementById('strip-hmm-conf').textContent = 'Not known';
            return;
        }
        var sty = HMM_PILL_STYLE[hmm.label] || {};
        var p = document.getElementById('strip-hmm-pill');
        p.textContent = hmm.label.toUpperCase();
        p.style.background  = sty.bg || '';
        p.style.color       = sty.color || '';
        p.style.borderColor = sty.border || '';
        document.getElementById('strip-hmm-conf').textContent = Math.round(hmm.probability * 100) + '% conf.';
        var chgEl = document.getElementById('strip-hmm-change');
        if (!_regimeIsCurrent) {
            chgEl.textContent = 'Out of date: last reading ' + hmm.as_of;
        } else if (hmm.last_change && hmm.last_change.date) {
            chgEl.textContent = 'Changed from ' + hmm.last_change.from_label + ' on ' + hmm.last_change.date;
        } else {
            chgEl.textContent = 'as of ' + (hmm.as_of || '—');
        }
    }

    function renderVixStrip(vix) {
        document.getElementById('strip-vix-elevated-level').textContent = wholePercent(_vixElevatedLevel);
        document.getElementById('strip-vix-alert-level').textContent = wholePercent(_vixAlertLevel);
        var label = document.getElementById('strip-vix-label');
        if (!vix) {
            label.textContent = 'NOT KNOWN';
            return;
        }
        var color = vix.is_current ? vixColor(vix.percentile) : '#888';
        var value = document.getElementById('strip-vix-percentile');
        value.textContent = wholePercent(vix.percentile);
        value.style.color = color;
        var fill = document.getElementById('strip-vix-fill');
        fill.style.width = wholePercent(vix.percentile);
        fill.style.background = color;
        label.textContent = vix.is_current ? vixLabel(vix.percentile) : 'OUT OF DATE: ' + vix.date;
        label.style.color = color;
        document.getElementById('strip-vix-details').textContent = 'VIX ' + vix.close.toFixed(1)
            + (vix.percentile_1y == null ? '' : ' · past year: higher than on ' + wholePercent(vix.percentile_1y) + ' of days')
            + ' · history since ' + vix.history_from.slice(0, 4);
    }

    function renderTrapStrip(rows) {
        var el = document.getElementById('strip-trap-summary');
        if (!rows || rows.length === 0) { el.innerHTML = '<span style="color:#555;">No scan data</span>'; return; }
        var n   = alertCount(rows);
        var dom = dominantPhase(rows);
        if (n === 0) {
            el.innerHTML = '<span style="color:#4caf50;font-weight:600;">' + rows.length + ' tickers</span><span style="color:#555;"> — no active alerts</span>';
        } else {
            var ps = dom ? (PHASE_STYLE[dom] || PHASE_STYLE['NEUTRAL']) : PHASE_STYLE['NEUTRAL'];
            el.innerHTML = '<span style="color:#ffaa00;font-weight:700;">' + n + ' ticker' + (n > 1 ? 's' : '') + ' flagged</span>' +
                ' <span style="font-size:11px;color:#666;">dominant: </span>' +
                '<span style="color:' + ps.color + ';font-weight:600;">' + (ps.label || '—') + '</span>';
        }
    }

    // ── Table rendering ───────────────────────────────────────────────────────────────────
    function renderTable(rows) {
        var tbody = document.getElementById('trap-tbody');
        if (!rows || rows.length === 0) {
            tbody.innerHTML = '<tr><td colspan="9" class="text-center p-4 text-muted">No scan data yet. Click "Run Scan Now" or enable the scheduled job in Settings.</td></tr>';
            document.getElementById('ticker-count').textContent = '';
            return;
        }
        document.getElementById('ticker-count').textContent = '(' + rows.length + ' tickers)';
        var html = '', latestTs = '';
        rows.forEach(function (r) {
            var ps  = PHASE_STYLE[r.phase] || PHASE_STYLE['NEUTRAL'];
            var emaVal   = r.ema_distance != null ? r.ema_distance.toFixed(1) + '%' : '—';
            var rsiVal   = r.rsi != null ? r.rsi.toFixed(0) : '—';
            var tsDisplay = r.scan_ts ? r.scan_ts.replace('T', ' ').slice(0, 16) : '—';
            if (r.scan_ts && r.scan_ts > latestTs) latestTs = r.scan_ts;
            var volNote = r.bull_trap_vol_ratio != null ? ' <span style="color:#666;font-size:10px;">(ratio ' + r.bull_trap_vol_ratio.toFixed(2) + ')</span>' : '';
            html += '<tr>' +
                '<td style="padding:8px 10px;"><a href="/stock/' + r.ticker + '" style="color:#4da6ff;font-weight:600;text-decoration:none;">' + r.ticker + '</a></td>' +
                '<td style="text-align:center;padding:8px 10px;">' + pill(ps, ps.label) + '</td>' +
                '<td style="text-align:center;padding:8px 10px;">' + signalCell(BULL_STYLE, r.bull_trap_level) + volNote + '</td>' +
                '<td style="text-align:center;padding:8px 10px;">' + signalCell(BEAR_STYLE, r.bear_trap_level) + '</td>' +
                '<td style="text-align:center;padding:8px 10px;">' + signalCell(CAP_STYLE,  r.cap_level) + '</td>' +
                '<td style="text-align:center;padding:8px 10px;">' + signalCell(WYK_STYLE,  r.wyckoff_level) + '</td>' +
                '<td style="text-align:center;padding:8px 6px;color:' + emaColor(r.ema_distance) + ';font-family:monospace;">' + emaVal + '</td>' +
                '<td style="text-align:center;padding:8px 6px;color:' + rsiColor(r.rsi) + ';font-family:monospace;">' + rsiVal + '</td>' +
                '<td style="text-align:right;padding:8px 10px;color:#444;font-size:10px;font-family:monospace;">' + tsDisplay + '</td>' +
                '</tr>';
        });
        tbody.innerHTML = html;
        if (latestTs) document.getElementById('last-scan-ts').textContent = latestTs.replace('T', ' ').slice(0, 16) + ' UTC';
    }

    function renderAlertStrip(rows) {
        var strip = document.getElementById('alert-strip');
        var alerts = (rows || []).filter(function (r) { return ALERT_PHASES.indexOf(r.phase) >= 0; });
        if (alerts.length === 0) { strip.innerHTML = ''; return; }
        var html = '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px;">';
        alerts.forEach(function (r) {
            var ps    = PHASE_STYLE[r.phase] || PHASE_STYLE['NEUTRAL'];
            var notes = r.bull_trap_notes || r.bear_trap_notes || r.cap_notes || r.wyckoff_notes || '';
            html += '<div style="background:' + ps.bg + ';border:1px solid ' + ps.border + ';border-radius:8px;padding:10px 14px;max-width:340px;">' +
                '<div style="color:' + ps.color + ';font-weight:700;font-size:12px;margin-bottom:4px;">' + r.ticker + ' — ' + ps.label + '</div>' +
                '<div style="color:#aaa;font-size:11px;line-height:1.5;">' + (notes.length > 120 ? notes.slice(0, 120) + '…' : notes) + '</div>' +
                '</div>';
        });
        html += '</div>';
        strip.innerHTML = html;
    }

    function highlightArcStep(rows) {
        var phases = (rows || []).map(function (r) { return r.phase; });
        document.querySelectorAll('.arc-step').forEach(function (el) {
            var active = phases.indexOf(el.getAttribute('data-phase')) >= 0;
            el.style.opacity   = active ? '1' : '0.35';
            el.style.transform = active ? 'scale(1.04)' : '';
        });
    }

    // ── Fetchers ──────────────────────────────────────────────────────────────────────────
    function fetchRegime() {
        fetch('/api/market-regime/current')
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data || data.status !== 'success' || !data.current) { _state.hmm = null; tryRenderSituation(); return; }
                _state.hmm = {
                    label:       data.current.label,
                    probability: data.current.probability,
                    as_of:       data.current.as_of,
                    last_change: data.last_change,
                };
                tryRenderSituation();
            })
            .catch(function () { _state.hmm = null; tryRenderSituation(); });
    }

    function fetchVix() {
        fetch('/api/vix-percentile')
            .then(function (r) { return r.json(); })
            .then(function (data) {
                var ok = data && data.status === 'success';
                if (ok) {
                    _vixElevatedLevel = data.elevated_level;
                    _vixAlertLevel = data.alert_level;
                    _regimeIsCurrent = data.regime_is_current;
                }
                _state.vix = ok ? data.current : null;
                tryRenderSituation();
            })
            .catch(function () { _state.vix = null; tryRenderSituation(); });
    }

    function fetchResults() {
        fetch('/api/trap-monitor/results')
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.status === 'success' && data.results) {
                    _state.trap = data.results;
                    _tmAllRows = data.results;
                    _tmPortfolioTickers = new Set(data.portfolio_tickers || []);
                    _tmWatchlistTickers = new Set(data.watchlist_tickers || []);
                    renderTable(_tmFilteredRows());
                    renderAlertStrip(_tmFilteredRows());
                    highlightArcStep(data.results);
                    tryRenderSituation();
                }
            })
            .catch(function (e) { console.warn('trap-monitor fetch failed:', e); });
    }

    function fetchAccuracy() {
        fetch('/api/trap-monitor/accuracy')
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.status !== 'success') return;
                var badge = document.getElementById('trap-acc-overall-badge');
                var body  = document.getElementById('trap-accuracy-body');
                var ov    = data.overall || {};
                var PHASE_LABELS = {
                    'BULL_TRAP_RISK':       'Bull Trap Risk',
                    'CAPITULATION_FORMING': 'Capitulation',
                    'BEAR_TRAP_RISK':       'Bear Trap Risk',
                    'ACCUMULATION':         'Accumulation',
                    'ACTIVE_SELLOFF':       'Active Selloff',
                };
                function accCell(acc, resolved) {
                    if (resolved === 0 || resolved == null) return '<span class="text-muted acc-val">Pending</span>';
                    var cls = acc >= 60 ? 'text-green' : acc >= 50 ? 'text-warning' : 'text-red';
                    var bar = '<span class="acc-bar" style="width:' + Math.round(acc * 0.5) + 'px;background:currentColor;"></span>';
                    return '<span class="' + cls + ' acc-val">' + bar + acc + '%</span>';
                }
                var ov14 = ov.resolved_14d || 0;
                var ov30 = ov.resolved_30d || 0;
                var ovAcc = ov14 > 0 ? ov.accuracy_14d : (ov30 > 0 ? ov.accuracy_30d : null);
                if (ovAcc != null) {
                    var cls = ovAcc >= 60 ? 'text-green' : ovAcc >= 50 ? 'text-warning' : 'text-red';
                    badge.className = 'trap-accuracy-badge ' + cls;
                    badge.textContent = 'Overall ' + ovAcc + '% (14d)';
                } else {
                    badge.textContent = 'Pending data';
                }
                var rows = (data.phases || []).map(function (p) {
                    return '<tr><td><span class="phase-label">' + (PHASE_LABELS[p.phase] || p.phase) + '</span></td>' +
                           '<td class="acc-val">' + (p.total || 0) + '</td>' +
                           '<td>' + accCell(p.accuracy_14d, p.resolved_14d) + '</td>' +
                           '<td class="acc-val text-muted">' + (p.resolved_14d || 0) + '</td>' +
                           '<td>' + accCell(p.accuracy_30d, p.resolved_30d) + '</td>' +
                           '<td class="acc-val text-muted">' + (p.resolved_30d || 0) + '</td></tr>';
                }).join('');
                body.innerHTML = '<table class="trap-accuracy-table">' +
                    '<thead><tr><th>Phase</th><th>Calls</th><th>14d Accuracy</th><th>14d Resolved</th><th>30d Accuracy</th><th>30d Resolved</th></tr></thead>' +
                    '<tbody>' + rows + '</tbody>' +
                    '<tfoot><tr class="trap-accuracy-overall-row">' +
                    '<td>Overall</td><td class="acc-val">' + (ov.total || 0) + '</td>' +
                    '<td>' + accCell(ov.accuracy_14d, ov14) + '</td><td class="acc-val text-muted">' + ov14 + '</td>' +
                    '<td>' + accCell(ov.accuracy_30d, ov30) + '</td><td class="acc-val text-muted">' + ov30 + '</td>' +
                    '</tr></tfoot></table>';
            })
            .catch(function () {});
    }

    // ── Countdown & scan ─────────────────────────────────────────────────────────────────
    function startCountdown() {
        if (countdownTimer) clearInterval(countdownTimer);
        countdown = POLL_MS / 1000;
        countdownTimer = setInterval(function () {
            countdown = Math.max(0, countdown - 1);
            var el = document.getElementById('tm-countdown');
            if (el) el.textContent = countdown;
            if (countdown === 0) { fetchResults(); countdown = POLL_MS / 1000; }
        }, 1000);
    }

    window.runScanNow = function () {
        var btn = document.getElementById('run-now-btn');
        var status = document.getElementById('run-status');
        btn.disabled = true; btn.textContent = 'Scanning…'; status.textContent = '';
        fetch('/api/trap-monitor/run', { method: 'POST' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                status.textContent = data.message || 'Scan triggered.';
                setTimeout(function () {
                    fetchResults();
                    btn.disabled = false; btn.textContent = '▶ Run Scan Now'; status.textContent = 'Done.';
                    startCountdown();
                }, 4000);
            })
            .catch(function () { btn.disabled = false; btn.textContent = '▶ Run Scan Now'; status.textContent = 'Error — check notifications.'; });
    };

    document.getElementById('tm-scope-filter').addEventListener('change', function (e) {
        _tmActiveScope = e.target.value;
        renderTable(_tmFilteredRows());
        renderAlertStrip(_tmFilteredRows());
    });

    // Mark state as "not arrived yet" using undefined so tryRenderSituation knows to wait
    _state.hmm    = undefined;
    _state.vix = undefined;
    _state.trap   = undefined;

    fetchResults();
    fetchRegime();
    fetchVix();
    fetchAccuracy();
    startCountdown();
})();
