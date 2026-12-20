let iaDataTable;
let iaTypes = null;

$.fn.dataTable.ext.errMode = 'none';

function iaNotice(json) {
    const notice = document.getElementById('iaNotice');
    let text = '';
    if (!json.finviz_enabled) {
        text = 'Finviz is switched off in Settings \u2192 Data Sources, so no new insider trades are stored.' + (json.data.length ? ' The trades below were stored earlier.' : '');
    } else if (!json.data.length) {
        text = 'No insider trades match. The Data Source Collector stores them once a day; none are stored yet, or the filters hide them.';
    }
    notice.textContent = text;
    notice.classList.toggle('d-none', !text);
}

function iaFillTypes(types) {
    const select = document.getElementById('iaType');
    const chosen = select.value;
    select.replaceChildren(new Option('All stored types', ''));
    types.forEach(function(name) { select.add(new Option(name, name)); });
    select.value = types.indexOf(chosen) >= 0 ? chosen : '';
}

function iaUrl() {
    const params = new URLSearchParams({
        days: document.getElementById('iaDays').value || 7,
        min_value: document.getElementById('iaMinValue').value || 0,
    });
    const type = document.getElementById('iaType').value;
    if (type) params.set('txn_type', type);
    return '/api/reports/insider-activity?' + params.toString();
}

function iaNumber(data, type) {
    return type === 'display' && data != null ? Number(data).toLocaleString('en-US', {maximumFractionDigits: 0}) : data;
}

$(document).ready(function() {
    iaDataTable = $('#iaTable').DataTable({
        deferRender: true,
        responsive: true,
        pageLength: 25,
        order: [[4, 'desc'], [7, 'desc']],
        language: { emptyTable: 'No insider trades to show.' },
        ajax: {
            url: '/api/reports/insider-activity',
            dataSrc: function(json) {
                iaNotice(json);
                if (iaTypes === null || json.types.join('|') !== iaTypes.join('|')) {
                    iaTypes = json.types;
                    iaFillTypes(json.types);
                }
                return json.data;
            }
        },
        createdRow: function(tr, row) {
            if (row.cluster_insiders) tr.classList.add('insider-cluster-row');
        },
        columnDefs: [
            { responsivePriority: 1, targets: [0, 7] },
            { responsivePriority: 2, targets: [3, 4] },
            { responsivePriority: 3, targets: [1, 8] },
            { responsivePriority: 4, targets: [2, 5, 6] }
        ],
        columns: [
            {
                data: 'ticker',
                render: function(data, type, row) {
                    if (type !== 'display') return data;
                    let html = '<a href="/stock/' + encodeURIComponent(data) + '" class="ticker-link">' + escapeHtml(data) + '</a>';
                    if (row.list_name) html += ' <span class="badge-source">' + escapeHtml(row.list_name) + '</span>';
                    if (row.cluster_insiders) html += ' <span class="badge-warn">Cluster &middot; ' + escapeHtml(String(row.cluster_insiders)) + ' insiders</span>';
                    return html;
                }
            },
            { data: 'insider', render: function(data, type) { return type === 'display' ? escapeHtml(data) : data; } },
            { data: 'role', render: function(data, type) { return type === 'display' ? escapeHtml(data || '') : data; } },
            { data: 'type', render: function(data, type) { return type === 'display' ? escapeHtml(data) : data; } },
            { data: 'trade_date', render: function(data, type) { return type === 'display' ? escapeHtml(data) : data; } },
            { data: 'price', render: function(data, type) { return type === 'display' ? formatCurrency(data, 'USD') : data; } },
            { data: 'shares', render: iaNumber },
            { data: 'value', render: function(data, type) { return type === 'display' ? formatCurrency(data, 'USD') : data; } },
            {
                data: 'filing_url',
                render: function(data, type) {
                    if (type !== 'display') return data;
                    const href = safeHttpUrl(data);
                    return href ? '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener noreferrer">SEC</a>' : '';
                }
            }
        ]
    });

    $('#iaTable').on('error.dt', function() {
        showTableError('#iaTable', 9);
    });

    $('#iaDays, #iaType, #iaMinValue').on('change', function() {
        iaDataTable.ajax.url(iaUrl()).load();
    });
});
