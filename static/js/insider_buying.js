(function () {
    function cell(row, text) {
        var td = document.createElement('td');
        td.textContent = text;
        row.appendChild(td);
        return td;
    }

    function render(d) {
        var table = document.getElementById('ib-table');
        var empty = document.getElementById('ib-empty');
        var body = document.getElementById('ib-body');
        body.replaceChildren();
        var rows = d.data || [];
        table.classList.toggle('d-none', !rows.length);
        empty.classList.toggle('d-none', rows.length > 0);
        if (!rows.length) {
            empty.textContent = d.finviz_enabled
                ? 'No insider buys are stored for the past week yet.'
                : 'Finviz is switched off in Settings \u2192 Data Sources, so no insider trades are stored.';
            return;
        }
        rows.forEach(function (r) {
            var tr = document.createElement('tr');
            var tickerCell = document.createElement('td');
            var link = document.createElement('a');
            link.href = '/stock/' + encodeURIComponent(r.ticker);
            link.className = 'ticker-link';
            link.textContent = r.ticker;
            tickerCell.appendChild(link);
            if (r.list_name) {
                var mark = document.createElement('span');
                mark.className = 'badge-source ms-1';
                mark.textContent = r.list_name;
                tickerCell.appendChild(mark);
            }
            tr.appendChild(tickerCell);
            cell(tr, (r.role || '') + (r.insider ? ' (' + r.insider + ')' : ''));
            cell(tr, formatCurrency(r.value, 'USD')).className = 'text-end';
            cell(tr, r.trade_date);
            body.appendChild(tr);
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        if (!document.getElementById('ib-table')) return;
        fetch('/api/markets/insider-buying').then(function (r) { return r.json(); }).then(function (res) {
            if (res.status !== 'success') throw new Error('failed');
            render(res.data);
        }).catch(function () {
            var empty = document.getElementById('ib-empty');
            empty.textContent = 'Insider buying could not be loaded.';
            empty.classList.remove('d-none');
        });
    });
})();
