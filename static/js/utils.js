function escapeHtml(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function safeHttpUrl(url) {
    try {
        const parsed = new URL(String(url ?? '').trim());
        return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.href : '';
    } catch (e) {
        return '';
    }
}

function escapeRegExp(s) {
    return String(s ?? '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function exactTagSearchPattern(val) {
    return '(^|\\s)' + escapeRegExp(val) + '(\\s|$)';
}

function currencySymbol(currencyCode) {
    return { GBP: '£', USD: '$', EUR: '€' }[currencyCode] || currencyCode + ' ';
}

function formatCurrency(value, currencyCode) {
    let num = value === null || value === undefined ? NaN : parseFloat(value);
    if (isNaN(num)) return '—';

    if (currencyCode === 'GBp') {
        num = num / 100.0;
        currencyCode = 'GBP';
    }
    if (currencyCode) {
        try {
            return new Intl.NumberFormat('en-US', {
                style: 'currency',
                currency: currencyCode,
                maximumFractionDigits: 2,
            }).format(num);
        } catch (e) {
            // A code Intl rejects is third-party text: drop it, never echo it into callers that write HTML.
        }
    }
    return num.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}

function strategyStepsHtml(steps, params) {
    const items = steps.map(step => '<li>' + escapeHtml(step.replace(/\{(\w+)\}/g, (match, key) => (params[key] === undefined ? match : params[key]))) + '</li>');
    return '<ol class="small text-muted ps-4 mb-2">' + items.join('') + '</ol>';
}

function readStrategyHandoff() {
    const query = new URLSearchParams(window.location.search);
    if (!query.has('account') && !query.has('strategy')) return null;
    const number = (key, min, max) => {
        const value = parseFloat(query.get(key));
        return isFinite(value) && value >= min && value <= max ? value : null;
    };
    return {
        account: query.get('account'),
        tickers: (query.get('tickers') || '').split(',').filter(Boolean),
        strategy: query.get('strategy'),
        maxWeight: number('max_weight', 0.005, 1),
        cashReserve: number('cash_reserve', 0, 0.99),
    };
}

function showTableError(tableSelector, colSpan) {
    $(tableSelector + ' tbody').html(
        '<tr><td colspan="' + colSpan + '" class="table-error-cell">⚠️ Failed to load data. Please refresh the page or try again.</td></tr>'
    );
}

function applyStickyTheadOffset() {
    var navbar = document.querySelector('.app-navbar');
    if (navbar) {
        document.documentElement.style.setProperty('--sticky-thead-top', navbar.getBoundingClientRect().height + 'px');
    }
}

function formatDuration(seconds, showSeconds = true) {
    if (seconds === null || seconds === undefined) return '—';
    const total = Math.max(0, Math.round(Number(seconds)));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (!showSeconds) return hours ? `${hours}h ${minutes}m` : `${minutes}m`;
    if (hours) return `${hours}h ${minutes}m ${secs}s`;
    if (minutes) return `${minutes}m ${secs}s`;
    return `${secs}s`;
}

async function postJobTrigger(url) {
    const res = await fetch(url, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, message: data.message || '' };
}

function quoteSourceBadgeHTML(label) {
    if (!label) return '';
    return `<div class="mt-10"><span class="badge-source-fallback"><abbr title="The usual source gave no live quote, so this price comes from another source and can be older.">${escapeHtml(label)}</abbr></span></div>`;
}
