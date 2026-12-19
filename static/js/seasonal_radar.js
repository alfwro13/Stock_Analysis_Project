(function () {
    var H = window.SeasonalDetail.helpers;

    function progressClass(state) {
        if (!state || state.status !== 'active' || !state.sessions) return '';
        var pct = Math.max(0, Math.min(100, Math.round((state.day / state.sessions) * 10) * 10));
        return 'sw-progress-' + pct;
    }

    function cardHtml(card) {
        var k = H.kindClass(card.kind);
        var st = card.stats;
        var state = card.state || {};
        var html = '<div class="sentiment-widget sw-card sw-' + k + '" role="button" tabindex="0" data-window="' + escapeHtml(card.window_id) + '" data-index="' + escapeHtml(card.index) + '">';
        html += '<div class="sw-card-head"><span class="sw-card-name">' + escapeHtml(card.name) + '</span>' + H.directionHtml(card.kind) + '</div>';
        html += '<div class="sw-card-index">' + escapeHtml(card.index_name) + '</div>';
        html += '<div class="sw-state">' + escapeHtml(state.text || '') + '</div>';
        var pc = progressClass(state);
        if (pc) html += '<div class="sw-progress"><div class="sw-progress-bar ' + pc + '"></div></div>';
        if (!st) {
            html += '<div class="sw-unmeasured">' + escapeHtml(H.NOT_MEASURED) + '</div>';
        } else {
            html += '<div class="sw-hit">' + escapeHtml(H.hitText(card)) + '</div>';
            html += '<div class="sw-hit-label"><abbr title="Share of past years the window did what its direction suggests, measured against the index\'s normal drift. Not a forecast.">historical hit rate</abbr>';
            html += ' &middot; ' + escapeHtml(H.yearsText(card)) + '</div>';
            html += '<div class="sw-stats-line">Median ' + escapeHtml(H.pct(st.median_return, 1, true)) + ' &middot; 25\u201375% range ' + escapeHtml(H.pct(st.p25_return, 1, true)) + ' to ' + escapeHtml(H.pct(st.p75_return, 1, true)) + '</div>';
            var verdict = H.verdictHtml(card);
            if (verdict) html += '<div class="mt-1">' + verdict + '</div>';
        }
        if (card.current && card.current.return !== null && card.current.return !== undefined) {
            html += '<div class="sw-current">This occurrence so far: <span class="' + H.pctClass(card.current.return) + '">' + escapeHtml(H.pct(card.current.return, 2, true)) + '</span></div>';
        }
        return html + '</div>';
    }

    function render(d) {
        var box = document.getElementById('sr-cards');
        var empty = document.getElementById('sr-empty');
        var horizon = d.horizon_sessions;
        document.getElementById('sr-subtitle').textContent = 'Calendar windows open now or opening within ' + horizon + ' sessions; historical figures, not a forecast.';
        document.getElementById('sr-status').textContent = d.computed_at_text || '';
        var cards = d.cards || [];
        box.innerHTML = cards.map(cardHtml).join('');
        empty.classList.toggle('d-none', cards.length > 0);
        if (!cards.length) empty.textContent = 'No seasonal window is open or opens within ' + horizon + ' sessions.';
    }

    function openFrom(target) {
        var card = target.closest('.sw-card');
        if (card) window.SeasonalDetail.open(card.dataset.window, card.dataset.index);
    }

    document.addEventListener('DOMContentLoaded', function () {
        var box = document.getElementById('sr-cards');
        if (!box) return;
        box.addEventListener('click', function (e) {
            if (e.target.closest('abbr')) return;
            openFrom(e.target);
        });
        box.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                openFrom(e.target);
            }
        });
        fetch('/api/seasonality/radar').then(function (r) { return r.json(); }).then(function (res) {
            if (res.status !== 'success') throw new Error('failed');
            render(res.data);
        }).catch(function () {
            var empty = document.getElementById('sr-empty');
            empty.textContent = 'Seasonal windows could not be loaded.';
            empty.classList.remove('d-none');
        });
    });
})();
