// Global notification poller, data-freshness badge and Search box for the Bootstrap navbar in base.html.
// Runs on every non-embed page so background alerts are never missed.
let globalLastNotificationId = null;

function initGlobalBrowserNotifications() {
    if (!("Notification" in window)) return;
    if (Notification.permission !== "granted" && Notification.permission !== "denied") {
        Notification.requestPermission();
    }
}

async function pollGlobalSystemNotifications() {
    if (!("Notification" in window) || Notification.permission !== "granted") return;

    try {
        const response = await fetch(`/api/notifications/latest?last_id=${globalLastNotificationId || 0}`);
        const result = await response.json();

        if (response.ok && result.status === 'success') {
            const notes = result.notifications;
            if (notes.length > 0) {
                if (globalLastNotificationId === null) {
                    globalLastNotificationId = notes[notes.length - 1].id;
                } else {
                    if (notes.length > 5) {
                        const n = new Notification('🚨 Quantamental: Multiple Alerts', {
                            body: `You have ${notes.length} new notifications. Visit the Notifications page to review them.`,
                            icon: '/assets/logo_small.png'
                        });
                        n.onclick = function () { window.open("/notifications", "_blank"); n.close(); };
                    } else {
                        notes.forEach(note => {
                            const n = new Notification(`🚨 Quantamental: ${note.type} Alert`, {
                                body: note.text.substring(0, 120) + (note.text.length > 120 ? '...' : ''),
                                icon: '/assets/logo_small.png'
                            });
                            n.onclick = function () { window.open("/notifications", "_blank"); n.close(); };
                        });
                    }
                    notes.forEach(note => {
                        globalLastNotificationId = Math.max(globalLastNotificationId, note.id);
                    });

                    const badge = document.getElementById('nav-badge');
                    if (badge) {
                        badge.innerText = parseInt(badge.innerText || '0') + notes.length;
                    }
                }
            } else if (globalLastNotificationId === null) {
                globalLastNotificationId = 0;
            }
        }
    } catch (error) {
        console.error("Failed to poll system notifications globally:", error);
    }
}

async function loadAccountsPendingBadge() {
    const badge = document.getElementById('nav-accounts-badge');
    if (!badge) return;
    try {
        const response = await fetch('/api/accounts/pending-actions');
        if (!response.ok) return;
        const result = await response.json();
        const count = result.count || 0;
        badge.textContent = count;
        badge.title = `${count} pending account action${count === 1 ? '' : 's'}`;
        badge.classList.toggle('d-none', count === 0);
    } catch (error) {
        console.error("Failed to load pending account actions:", error);
    }
}

async function loadFreshnessBadge() {
    const slot = document.getElementById('freshness-badge-slot');
    if (!slot) return;
    try {
        const resp = await fetch('/api/freshness');
        if (!resp.ok) { slot.style.display = 'none'; return; }
        const d = await resp.json();
        const strip = document.getElementById('outage-strip');
        if (strip) {
            strip.textContent = d.outage ? d.outage.text : '';
            strip.classList.toggle('d-none', !d.outage);
        }
        const modelLabel = d.model_date
            ? `Model: ${d.model_date} (${d.model_days_ago}d ago)`
            : 'Model: not trained';
        const pricesLabel = d.prices_date ? `Quant: ${d.prices_date}` : 'Quant: no data';
        slot.innerHTML =
            `<span class="${d.model_state}">${modelLabel}</span>` +
            `<span class="${d.prices_state}">${pricesLabel}</span>`;
        if (window.renderWatchlistFxBadge) window.renderWatchlistFxBadge();
    } catch (e) { /* fail silently — badge is non-critical */ }
}

const NAV_SEARCH_IDLE = '🔍 Search';
const NAV_SEARCH_ACTIVE = '🔍 Search ticker or name...';
const NAV_SEARCH_SCOPES = { Portfolio: 'scope-portfolio', Watchlist: 'scope-watchlist', Universe: 'scope-universe' };

async function _navSearchFetch(url) {
    try {
        const r = await fetch(url);
        const d = await r.json();
        return r.ok && d.status === 'success' ? (d.results || []) : null;
    } catch (e) {
        return null;
    }
}

function initNavTickerSearch() {
    const input = document.getElementById('navTickerSearchInput');
    if (!input) return;
    const wrap = input.closest('.nav-ticker-search');
    const box = document.getElementById('navTickerSearchResults');
    const state = { seq: 0, timer: null, items: [], active: -1, status: '', openOnResults: false };

    const stockUrl = ticker => '/stock/' + encodeURIComponent(ticker);

    function setOpen(open) {
        box.classList.toggle('d-none', !open);
        input.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function render() {
        box.replaceChildren();
        state.items.forEach((m, i) => {
            const row = document.createElement('a');
            row.className = 'nav-ticker-search-item' + (i === state.active ? ' active' : '');
            row.href = stockUrl(m.ticker);
            row.setAttribute('role', 'option');
            row.addEventListener('mousedown', e => e.preventDefault());
            const ticker = document.createElement('span');
            ticker.className = 'nav-ticker-search-ticker';
            ticker.textContent = m.ticker;
            const name = document.createElement('span');
            name.className = 'nav-ticker-search-name';
            name.textContent = m.company_name || '';
            const scope = document.createElement('span');
            scope.className = 'nav-ticker-search-scope ' + (NAV_SEARCH_SCOPES[m.scope] || 'scope-untracked');
            scope.textContent = m.scope || 'Not tracked';
            row.append(ticker, name, scope);
            box.appendChild(row);
        });
        if (state.status) {
            const note = document.createElement('div');
            note.className = 'nav-ticker-search-status';
            note.textContent = state.status;
            box.appendChild(note);
        }
        setOpen(state.items.length > 0 || state.status !== '');
        if (state.active >= 0) box.children[state.active].scrollIntoView({ block: 'nearest' });
    }

    function openPick() {
        const pick = state.items[state.active >= 0 ? state.active : 0];
        if (pick) window.location.href = stockUrl(pick.ticker);
        return Boolean(pick);
    }

    async function search(query) {
        const id = ++state.seq;
        const q = encodeURIComponent(query);
        state.items = [];
        state.active = -1;
        state.status = 'Searching...';
        render();
        const yahoo = _navSearchFetch(`/api/ticker-search?q=${q}`);
        const local = await _navSearchFetch(`/api/ticker-quick-search?q=${q}`);
        if (id !== state.seq) return;
        state.items = local || [];
        state.status = 'Searching Yahoo Finance...';
        if (state.openOnResults && openPick()) return;
        render();
        const external = await yahoo;
        if (id !== state.seq) return;
        const seen = new Set(state.items.map(m => m.ticker.toUpperCase()));
        (external || []).forEach(m => {
            if (m.ticker && !seen.has(m.ticker.toUpperCase())) {
                seen.add(m.ticker.toUpperCase());
                state.items.push(m);
            }
        });
        state.status = state.items.length ? (external === null ? 'Yahoo Finance search unavailable.' : '') : 'No matches found.';
        if (state.openOnResults && openPick()) return;
        state.openOnResults = false;
        render();
    }

    function reset() {
        clearTimeout(state.timer);
        state.seq++;
        state.items = [];
        state.active = -1;
        state.status = '';
        state.openOnResults = false;
        input.value = '';
        render();
    }

    input.addEventListener('focus', () => {
        input.placeholder = NAV_SEARCH_ACTIVE;
        const roomRight = window.innerWidth - wrap.getBoundingClientRect().left;
        wrap.classList.toggle('align-end', roomRight < box.offsetWidth || roomRight < 450);
    });
    input.addEventListener('blur', () => {
        input.placeholder = NAV_SEARCH_IDLE;
        reset();
    });
    input.addEventListener('input', () => {
        clearTimeout(state.timer);
        state.openOnResults = false;
        const query = input.value.trim();
        if (!query) {
            state.seq++;
            state.items = [];
            state.status = '';
            render();
            return;
        }
        state.timer = setTimeout(() => { state.timer = null; search(query); }, 300);
    });
    input.addEventListener('keydown', e => {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            if (!state.items.length) return;
            e.preventDefault();
            const step = e.key === 'ArrowDown' ? 1 : -1;
            state.active = (state.active + step + state.items.length) % state.items.length;
            render();
        } else if (e.key === 'Enter') {
            e.preventDefault();
            const query = input.value.trim();
            if (!query || openPick()) return;
            state.openOnResults = true;
            if (state.timer) {
                clearTimeout(state.timer);
                state.timer = null;
                search(query);
            }
        } else if (e.key === 'Escape') {
            input.blur();
        }
    });
}

document.addEventListener('DOMContentLoaded', () => {
    initNavTickerSearch();
    initGlobalBrowserNotifications();
    loadFreshnessBadge();
    setInterval(pollGlobalSystemNotifications, 15000);
    pollGlobalSystemNotifications();
    setInterval(loadAccountsPendingBadge, 15000);
    loadAccountsPendingBadge();
});
