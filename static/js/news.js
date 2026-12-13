let allArticles = [];
let currentSource = 'portfolio';
let selectedId = null;

const FS_MIN = 1, FS_MAX = 7, FS_DEFAULT = 3;
const FS_SIZES = ['', '0.76em', '0.84em', '0.92em', '1.02em', '1.12em', '1.24em', '1.38em'];

function relTime(ts, precision) {
    const diff = Math.floor(Date.now() / 1000) - ts;
    const approx = precision ? '~' : '';
    if (diff < 60)    return `${approx}${diff}s ago`;
    if (diff < 3600)  return `${approx}${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${approx}${Math.floor(diff / 3600)}h ago`;
    return `${approx}${Math.floor(diff / 86400)}d ago`;
}

function sourceBadge(src) {
    const label = {portfolio: 'Portfolio', watchlist: 'Watchlist', both: 'Both', index: 'Index', market: 'General'};
    return `<span class="art-source-badge art-source-${escapeHtml(src)}">${escapeHtml(label[src] || src)}</span>`;
}

function feedBadge(feed) {
    const label = {google: 'Google', yahoo: 'Yahoo', finviz: 'Finviz'};
    const fetcher = {google: 'Google News Fetcher', finviz: 'Finviz News Fetcher'};
    return `<span class="art-feed-badge art-feed-${escapeHtml(feed || '')}" title="Fetched by the ${fetcher[feed] || 'News Feed'}">${escapeHtml(label[feed] || feed || '')}</span>`;
}

function sentimentBadge(label, score) {
    if (!label) return '';
    const icon = label === 'positive' ? '▲' : label === 'negative' ? '▼' : '●';
    const pct = score != null ? ` ${Math.round(Math.abs(score) * 100)}%` : '';
    return `<span class="sent-badge sent-${escapeHtml(label)}" title="Sentiment: ${escapeHtml(label)}${pct}">${icon}${pct}</span>`;
}

function looksLikeHeading(text) {
    const t = text.trim();
    if (t.length < 5 || t.length > 80) return false;
    if (/[.,;!?]$/.test(t)) return false;
    const words = t.split(/\s+/);
    if (words.length > 10) return false;
    const capWords = words.filter(w => /^[A-Z0-9]/.test(w)).length;
    return capWords / words.length >= 0.7;
}

function formatArticleBody(text, ticker) {
    if (!text) return '';
    const blocks = text.replace(/\r\n/g, '\n').split(/\n+/);
    let tickerRe = null;
    if (ticker) {
        const esc = ticker.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        tickerRe = new RegExp('(?<![A-Za-z])' + esc + '(?![A-Za-z])', 'g');
    }
    return blocks.map(block => {
        block = block.trim();
        if (!block) return '';
        const safe = escapeHtml(block);
        const lit = tickerRe ? safe.replace(tickerRe, m => `<span class="reader-ticker">${m}</span>`) : safe;
        if (looksLikeHeading(block)) {
            return `<h3 class="reader-h3">${lit}</h3>`;
        }
        return `<p class="reader-p">${lit.replace(/\n/g, '<br>')}</p>`;
    }).join('');
}

function applyFontSize(fs) {
    const el = document.getElementById('articleReader');
    el.dataset.fs = fs;
    el.style.setProperty('--reader-fs', FS_SIZES[fs]);
    document.getElementById('fontDecBtn').disabled = (fs <= FS_MIN);
    document.getElementById('fontIncBtn').disabled = (fs >= FS_MAX);
}

function changeFontSize(delta) {
    const current = parseInt(document.getElementById('articleReader').dataset.fs || FS_DEFAULT, 10);
    const next = Math.min(FS_MAX, Math.max(FS_MIN, current + delta));
    localStorage.setItem('news-reader-fs', next);
    applyFontSize(next);
}

function renderList(articles) {
    const inner = document.getElementById('articleListInner');
    const empty = document.getElementById('noArticles');
    if (!articles.length) {
        inner.innerHTML = '';
        empty.style.display = 'block';
        return;
    }
    empty.style.display = 'none';
    inner.innerHTML = articles.map(a => `
        <div class="article-item${a.id === selectedId ? ' selected' : ''}"
             id="art-${a.id}" onclick="selectArticle(${a.id})">
            <div class="art-headline">${escapeHtml(a.headline)}</div>
            <div class="art-meta">
                <span class="art-ticker-badge">${escapeHtml(a.ticker)}</span>
                ${sourceBadge(a.source_list)}
                ${feedBadge(a.feed_source)}
                ${sentimentBadge(a.sentiment_label, a.sentiment_score)}
                <span>${escapeHtml(a.publisher || '')}</span>
                <span>${relTime(a.published_at, a.published_precision)}</span>
            </div>
        </div>
    `).join('');
}

function filterArticles() {
    const q = document.getElementById('newsSearchInput').value.toLowerCase();
    const filtered = allArticles.filter(a => {
        const matchSrc = currentSource === 'all' || a.source_list === currentSource
            || (a.source_list === 'both' && (currentSource === 'portfolio' || currentSource === 'watchlist'));
        const matchQ = !q
            || a.headline.toLowerCase().includes(q)
            || (a.ticker || '').toLowerCase().includes(q)
            || (a.company_name || '').toLowerCase().includes(q)
            || (a.publisher || '').toLowerCase().includes(q);
        return matchSrc && matchQ;
    });
    renderList(filtered);
}

function onSearch() {
    const q = document.getElementById('newsSearchInput').value;
    document.getElementById('searchClearBtn').style.display = q ? 'block' : 'none';
    filterArticles();
}

function clearSearch() {
    const input = document.getElementById('newsSearchInput');
    input.value = '';
    document.getElementById('searchClearBtn').style.display = 'none';
    filterArticles();
    input.focus();
}

function setSource(src) {
    currentSource = src;
    document.querySelectorAll('.btn-filter').forEach(b => b.classList.toggle('active', b.dataset.source === src));
    filterArticles();
}

function selectArticle(id) {
    selectedId = id;
    const a = allArticles.find(x => x.id === id);
    if (!a) return;

    document.querySelectorAll('.article-item').forEach(el => el.classList.remove('selected'));
    const item = document.getElementById('art-' + id);
    if (item) item.classList.add('selected');

    document.getElementById('readerPlaceholder').style.display = 'none';
    const reader = document.getElementById('readerContent');
    reader.style.display = 'block';

    document.getElementById('articleReader').scrollTop = 0;

    const pubDate = new Date(a.published_at * 1000).toLocaleString()
        + (a.published_precision ? ` (approx., to the ${a.published_precision})` : '');
    const missingNote = a.feed_source === 'google'
        ? '(Article text not downloaded: the site is paywalled or blocks automated downloads — open the original)'
        : a.feed_source === 'finviz'
        ? '(Finviz lists the headline only — open the original for the article)'
        : '(Full text unavailable — open original for the complete article)';
    const bodyHtml = a.body_fetched && a.full_text
        ? `<div class="reader-body">${formatArticleBody(a.full_text, a.ticker)}</div>`
        : `<div class="reader-body summary-fallback">${formatArticleBody(a.summary || 'No summary available.', a.ticker)}<p class="reader-p"><em class="reader-fulltext-note">${escapeHtml(missingNote)}</em></p></div>`;

    const articleUrl = safeHttpUrl(a.url);
    const headlineHtml = articleUrl
        ? `<a href="${escapeHtml(articleUrl)}" target="_blank" rel="noopener noreferrer" class="reader-headline-link">${escapeHtml(a.headline)}</a>`
        : escapeHtml(a.headline);
    reader.innerHTML = `
        <h2>${headlineHtml}</h2>
        <div class="reader-meta">
            <span class="art-ticker-badge">${escapeHtml(a.ticker)}${a.company_name ? ' · ' + escapeHtml(a.company_name) : ''}</span>
            ${sourceBadge(a.source_list)}
            ${feedBadge(a.feed_source)}
            ${sentimentBadge(a.sentiment_label, a.sentiment_score)}
            <span>${escapeHtml(a.publisher || '')}</span>
            <span>${escapeHtml(pubDate)}</span>
        </div>
        ${bodyHtml}
    `;
}

async function loadArticles() {
    try {
        const resp = await fetch('/api/news-feed?source=all&limit=500');
        const data = await resp.json();
        allArticles = data.articles || [];
        document.getElementById('lastUpdated').textContent =
            `${allArticles.length} articles · ${new Date().toLocaleTimeString()}`;
        filterArticles();
    } catch (e) {
        console.error('Failed to load news feed:', e);
    }
}

async function fetchNow() {
    const btn = document.getElementById('fetchNowBtn');
    btn.disabled = true;
    btn.textContent = '⏳ Fetching...';
    try {
        const job = await postJobTrigger('/api/news-feed/run-now');
        if (!job.ok) {
            btn.textContent = '✗ ' + (job.message || 'Not started');
            setTimeout(() => { btn.textContent = '▶ Fetch Now'; btn.disabled = false; }, 3000);
            return;
        }
        btn.textContent = '✓ Queued';
        setTimeout(() => {
            btn.textContent = '▶ Fetch Now';
            btn.disabled = false;
            loadArticles();
        }, 3000);
    } catch (e) {
        btn.textContent = '✗ Error';
        setTimeout(() => { btn.textContent = '▶ Fetch Now'; btn.disabled = false; }, 3000);
    }
}

document.addEventListener('DOMContentLoaded', () => {
    const stored = parseInt(localStorage.getItem('news-reader-fs'), 10);
    const fs = (stored >= FS_MIN && stored <= FS_MAX) ? stored : FS_DEFAULT;
    applyFontSize(fs);
    loadArticles();
});
