let currentChainData = {};
let strategyLegs = [];
let underlyingPrice = 0;
let fetchRun = 0;                 // a newer Fetch Chain makes the older one's polling stop
const finvizChains = {};          // "TICKER|expiry" -> {state, chain}

const FINVIZ_POLL_MS = 2000;
const FINVIZ_MAX_POLLS = 60;
const CONTRACT_SHARES = 100;
const GREEKS = [['delta', 1], ['gamma', 2], ['theta', 2], ['vega', 2]];   // key, decimals of the strategy total

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const chainKey = (ticker, expiry) => `${ticker}|${expiry}`;

function setSandboxStatus(text) {
    document.getElementById('optionsStatus').textContent = text;
}

async function fetchChain() {
    const ticker = document.getElementById('tickerInput').value.toUpperCase();
    if (!ticker) return;

    const run = ++fetchRun;
    for (const key of Object.keys(finvizChains)) {
        if (finvizChains[key].state !== 'ready' || key.startsWith(`${ticker}|`)) delete finvizChains[key];
    }
    document.getElementById('currentPriceDisplay').innerText = 'Fetching...';
    setSandboxStatus('');

    try {
        const response = await fetch(`/api/options/chain/${ticker}`);
        const data = await response.json();
        if (run !== fetchRun) return;

        if (data.error) {
            alert(data.error);
            document.getElementById('currentPriceDisplay').innerText = '';
            return;
        }

        if (data.source === 'finviz') {
            await loadFinvizChains(data, run);
            return;
        }
        showChain(data);

    } catch (err) {
        if (run === fetchRun) {
            setSandboxStatus('');
            alert('Failed to fetch options chain.');
        }
    }
}

function showChain(data) {
    currentChainData = data;
    underlyingPrice = data.current_price || 0;
    document.getElementById('currentPriceDisplay').innerText = `Current Price: $${underlyingPrice.toFixed(2)}`;

    const expSelect = document.getElementById('expSelect');
    expSelect.replaceChildren(...data.expirations.map(exp => new Option(exp, exp)));
    expSelect.classList.remove('d-none');
    expSelect.classList.add('d-inline-block');
    renderTables();
}

async function pollFinviz(ticker, expiry, run) {
    const query = expiry ? `?expiry=${encodeURIComponent(expiry)}` : '';
    for (let attempt = 0; attempt < FINVIZ_MAX_POLLS && run === fetchRun; attempt++) {
        const response = await fetch(`/api/options/finviz-chain/${encodeURIComponent(ticker)}${query}`);
        if (!response.ok) return null;
        const data = await response.json();
        if (data.state === 'ready') return data;
        if (data.state !== 'loading') return null;
        await pause(FINVIZ_POLL_MS);
    }
    return null;
}

async function loadFinvizChains(handover, run) {
    document.getElementById('currentPriceDisplay').innerText = '';
    setSandboxStatus('Yahoo Finance has no options chain for this ticker. Loading it from Finviz...');
    const first = await pollFinviz(handover.ticker, null, run);
    if (run !== fetchRun) return;
    if (!first || !first.expiry) {
        setSandboxStatus('');
        alert(`No options data available for ${handover.ticker}.`);
        return;
    }
    finvizChains[chainKey(handover.ticker, first.expiry)] = { state: 'ready', chain: first.chain };
    showChain({ ticker: handover.ticker, source: 'finviz', current_price: first.current_price, expirations: first.expirations, chains: { [first.expiry]: first.chain } });
    for (const expiry of first.expirations) {
        if (run !== fetchRun) return;
        await loadFinvizExpiry(handover.ticker, expiry, run);
    }
}

async function loadFinvizExpiry(ticker, expiry, run) {
    const key = chainKey(ticker, expiry);
    if (finvizChains[key] && finvizChains[key].state !== 'failed') return;
    finvizChains[key] = { state: 'loading' };
    let data = null;
    try {
        data = await pollFinviz(ticker, expiry, run);
    } catch (err) {
        data = null;
    }
    if (run !== fetchRun) return;
    finvizChains[key] = data ? { state: 'ready', chain: data.chain } : { state: 'failed' };
    if (data && !currentChainData.chains[expiry]) currentChainData.chains[expiry] = data.chain;
    if (document.getElementById('expSelect').value === expiry) renderTables(false);
    renderNetGreeks();
}

function greeksOf(ticker, expiry, type, strike) {
    const entry = finvizChains[chainKey(ticker, expiry)];
    if (!entry || entry.state !== 'ready') return null;
    const row = entry.chain[type === 'call' ? 'calls' : 'puts'].find(r => r.strike === strike);
    return row && row.delta !== null ? row : null;
}

function greekCells(ticker, expiry, type, strike) {
    const greeks = greeksOf(ticker, expiry, type, strike);
    return GREEKS.map(([key]) => `<td>${greeks && greeks[key] !== null ? greeks[key].toFixed(3) : '&mdash;'}</td>`).join('');
}

function chainStatus(expiry) {
    const entry = finvizChains[chainKey(currentChainData.ticker, expiry)];
    const loading = !entry || entry.state === 'loading';
    const prices = currentChainData.chains[expiry];
    if (!prices) return loading ? 'Loading this expiry from Finviz...' : 'Finviz has no answer for this expiry. Pick it again later.';
    if (entry && prices === entry.chain) return 'Prices and Greeks: Finviz, up to 20 minutes delayed (Yahoo Finance has no options chain for this expiry).';
    if (loading) return 'Prices: Yahoo Finance. Loading Greeks from Finviz...';
    return entry.state === 'ready' && greeksListed(entry.chain) ? 'Prices: Yahoo Finance. Greeks: Finviz.' : 'Prices: Yahoo Finance. No Greeks available for this expiry.';
}

function greeksListed(chain) {
    return chain.calls.concat(chain.puts).some(row => row.delta !== null);
}

function renderTables(loadMissing = true) {
    const exp = document.getElementById('expSelect').value;
    if (!exp || !currentChainData.chains) return;

    const ticker = currentChainData.ticker;
    if (loadMissing) loadFinvizExpiry(ticker, exp, fetchRun);
    setSandboxStatus(chainStatus(exp));
    const chain = currentChainData.chains[exp] || { calls: [], puts: [] };

    const buildRows = (type, data) => {
        let html = '';
        data.forEach(opt => {
            let mid = opt.lastPrice;
            if (opt.bid > 0 && opt.ask > 0) { mid = (opt.bid + opt.ask) / 2; }

            html += `<tr>
                <td><strong>${opt.strike.toFixed(2)}</strong></td>
                <td>${opt.lastPrice.toFixed(2)}</td>
                <td>${opt.bid.toFixed(2)}</td>
                <td>${opt.ask.toFixed(2)}</td>
                ${greekCells(ticker, exp, type, opt.strike)}
                <td><button class="btn-add" onclick="addLeg('${type}', ${opt.strike}, ${mid})">+</button></td>
            </tr>`;
        });
        return html;
    };

    document.querySelector('#callsTable tbody').innerHTML = buildRows('call', chain.calls);
    document.querySelector('#putsTable tbody').innerHTML = buildRows('put', chain.puts);
}

function addLeg(type, strike, premium) {
    strategyLegs.push({
        id: Date.now(),
        ticker: currentChainData.ticker,
        expiry: document.getElementById('expSelect').value,
        type: type,
        strike: strike,
        premium: premium,
        position: 'long',
        quantity: 1
    });
    renderLegs();
    calculatePayoff();
}

function removeLeg(id) {
    strategyLegs = strategyLegs.filter(leg => leg.id !== id);
    renderLegs();
    calculatePayoff();
}

function togglePosition(id) {
    const leg = strategyLegs.find(l => l.id === id);
    if (leg) { leg.position = leg.position === 'long' ? 'short' : 'long'; }
    renderLegs();
    calculatePayoff();
}

function updateQuantity(id, val) {
    const leg = strategyLegs.find(l => l.id === id);
    if (leg) { leg.quantity = parseInt(val) || 1; }
    renderNetGreeks();
    calculatePayoff();
}

function netGreek(legs, key) {
    let total = 0;
    for (const leg of legs) {
        const greeks = greeksOf(leg.ticker, leg.expiry, leg.type, leg.strike);
        if (!greeks || greeks[key] === null) return null;
        total += greeks[key] * (leg.position === 'long' ? 1 : -1) * leg.quantity * CONTRACT_SHARES;
    }
    return total;
}

function renderNetGreeks() {
    document.getElementById('netGreeks').classList.toggle('d-none', strategyLegs.length === 0);
    GREEKS.forEach(([key, digits]) => {
        const total = netGreek(strategyLegs, key);
        document.getElementById(`net-${key}`).textContent = total === null ? '—' : total.toFixed(digits);
    });
}

function renderLegs() {
    const container = document.getElementById('strategyLegs');
    container.innerHTML = '';

    strategyLegs.forEach(leg => {
        const isLong = leg.position === 'long';
        const tagClass = isLong ? 'leg-long' : 'leg-short';
        const btnClass = isLong ? 'btn-add-long' : 'btn-add-short';

        container.innerHTML += `
            <div class="leg-item ${tagClass}">
                <div class="flex-1">
                    <button class="btn-add ${btnClass}" onclick="togglePosition(${leg.id})">${leg.position.toUpperCase()}</button>
                    <span class="leg-strike-text">${leg.strike} ${leg.type.toUpperCase()}</span>
                </div>
                <div class="flex-1">
                    <input type="number" value="${leg.quantity}" min="1" class="leg-qty-input" onchange="updateQuantity(${leg.id}, this.value)">
                    <span class="leg-premium-text">@ $${leg.premium.toFixed(2)}</span>
                </div>
                <button class="btn-remove" onclick="removeLeg(${leg.id})">X</button>
            </div>
        `;
    });
    renderNetGreeks();
}

async function calculatePayoff() {
    if (strategyLegs.length === 0) {
        Plotly.purge('payoff-chart');
        return;
    }

    const payload = {
        current_price: underlyingPrice,
        legs: strategyLegs
    };

    const response = await fetch('/api/options/payoff', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });

    const data = await response.json();
    plotChart(data.prices, data.payoffs);
}

function plotChart(prices, payoffs) {
    const posPayoffs = payoffs.map(y => y >= 0 ? y : null);
    const negPayoffs = payoffs.map(y => y <= 0 ? y : null);

    const tracePos = {
        x: prices, y: posPayoffs,
        mode: 'lines', name: 'Profit',
        line: { color: '#00ff00', width: 3 },
        fill: 'tozeroy', fillcolor: 'rgba(0, 255, 0, 0.1)'
    };

    const traceNeg = {
        x: prices, y: negPayoffs,
        mode: 'lines', name: 'Loss',
        line: { color: '#ff4d4d', width: 3 },
        fill: 'tozeroy', fillcolor: 'rgba(255, 77, 77, 0.1)'
    };

    const layout = {
        title: 'Strategy Payoff at Expiration',
        template: 'plotly_dark',
        paper_bgcolor: '#121212',
        plot_bgcolor: '#121212',
        margin: { l: 40, r: 20, t: 40, b: 30 },
        xaxis: { title: 'Underlying Price at Expiration' },
        yaxis: { title: 'Net P&L ($)', zeroline: true, zerolinecolor: '#888', zerolinewidth: 2 },
        showlegend: false,
        hovermode: 'x unified'
    };

    Plotly.newPlot('payoff-chart', [tracePos, traceNeg], layout, { responsive: true, displayModeBar: false });
}
