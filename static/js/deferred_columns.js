// Fills table columns the page sent as empty cells, the first time something needs their values.
window.DeferredColumns = (function () {
    "use strict";

    function fillCell(cell, value, key) {
        const reason = value.na_reason || value.note;
        const text = value.na_reason ? '—' : value.display;
        cell.className = 'num-cell' + (value.css ? ' ' + value.css : '');
        cell.setAttribute('data-col-key', key);
        cell.setAttribute('data-sort', value.sort === null ? '' : value.sort);
        if (reason) {
            const abbr = document.createElement('abbr');
            abbr.title = reason;
            abbr.textContent = text;
            cell.replaceChildren(abbr);
        } else {
            cell.textContent = text;
        }
    }

    function init(opts) {
        const table = opts.table;
        const waiting = new Set(opts.keys || []);
        const loading = new Map();
        const statusEl = document.getElementById(opts.statusId);
        const messageEl = document.getElementById(opts.messageId);
        const retryBtn = document.getElementById(opts.retryId);
        let retries = [];
        let pending = 0;

        function showStatus() {
            retries = retries.filter(function (retry) { return retry.isCurrent(); });
            statusEl.classList.toggle('d-none', !pending && !retries.length);
            retryBtn.classList.toggle('d-none', Boolean(pending) || !retries.length);
            messageEl.textContent = pending ? 'Loading column values…'
                : 'Column values could not be loaded, so the last column or filter change was not applied.';
        }

        async function fetchColumns(keys) {
            const response = await fetch(opts.url + '?keys=' + encodeURIComponent(keys.join(',')));
            if (!response.ok) throw new Error('Column values could not be loaded.');
            const rows = (await response.json()).rows;
            const cells = [];
            table.rows().every(function (rowIdx) {
                // A ticker removed elsewhere since the page opened has no values; the other rows still load.
                const values = rows[this.node().dataset.ticker] || keys.map(function (key) {
                    return { key: key, sort: '', na_reason: 'This ticker is not on the Watchlist any more. Reload the page to remove its row.' };
                });
                values.forEach(function (value) {
                    cells.push([table.cell(rowIdx, value.key + ':name').node(), value]);
                });
            });
            cells.forEach(function (entry) { fillCell(entry[0], entry[1], entry[1].key); });
            keys.forEach(function (key) {
                table.cells(null, key + ':name').invalidate('dom');
                waiting.delete(key);
            });
        }

        function load(keys) {
            const fresh = keys.filter(function (key) { return !loading.has(key); });
            if (fresh.length) {
                const request = fetchColumns(fresh).finally(function () {
                    fresh.forEach(function (key) { loading.delete(key); });
                });
                fresh.forEach(function (key) { loading.set(key, request); });
            }
            return Promise.all(keys.map(function (key) { return loading.get(key); }));
        }

        // Runs `action` at once when every column in `keys` has its values, otherwise after they arrive; `onFail` runs instead when they cannot be loaded. A failure is dropped once `isCurrent` says the user has moved on.
        function whenReady(keys, action, onFail, isCurrent) {
            const missing = Array.from(new Set(keys)).filter(function (key) { return waiting.has(key); });
            if (!missing.length) { action(); showStatus(); return; }
            pending++;
            showStatus();
            load(missing).then(function () { return true; }, function () { return false; }).then(function (loaded) {
                pending--;
                if (!loaded) {
                    retries.push({
                        isCurrent: isCurrent || function () { return true; },
                        run: function () { whenReady(keys, action, onFail, isCurrent); }
                    });
                }
                showStatus();
                if (loaded) action();
                else if (onFail) onFail();
            });
        }

        retryBtn.addEventListener('click', function () {
            const again = retries;
            retries = [];
            again.forEach(function (retry) { retry.run(); });
        });

        return { whenReady: whenReady };
    }

    return { init: init };
})();
