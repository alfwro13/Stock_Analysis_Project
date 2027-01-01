var SB_CONVERT = "__convert__";

function sbSelectedCurrency() {
    return sbEl("sb-currency").value;
}

function sbConverting() {
    return sbSelectedCurrency() === SB_CONVERT;
}

function sbReportingCurrency() {
    return sbConverting() ? sbState.meta.base_currency : sbSelectedCurrency();
}

function sbHistoryLabel(history) {
    if (!history || !history.standard) return "no history";
    var label = history.standard.sessions + "d";
    if (history.extended) label += history.extended_usable ? " / " + history.extended.sessions + "d ext." : " / ext. stale";
    return label;
}

function sbCandidateRow(c) {
    var id = "sb-cand-" + escapeHtml(c.symbol);
    return '<div class="form-check po-candidate-row">'
        + '<input class="form-check-input" type="checkbox" value="' + escapeHtml(c.symbol) + '" id="' + id + '"'
        + (c.held ? " checked" : "") + ' data-held="' + c.held + '">'
        + '<label class="form-check-label small po-candidate-label" for="' + id + '">'
        + '<span class="po-candidate-symbol">' + escapeHtml(c.symbol) + "</span>"
        + '<span class="po-candidate-name">' + (c.name && c.name !== c.symbol ? escapeHtml(c.name) : "") + "</span>"
        + '<span class="po-candidate-days">' + escapeHtml(sbHistoryLabel(c.history)) + "</span>"
        + "</label></div>";
}

function sbRenderAccountCandidates() {
    var currency = sbSelectedCurrency();
    var inBucket = sbState.candidates.filter(function (c) { return sbConverting() || String(c.currency) === currency; });
    var held = inBucket.filter(function (c) { return c.held; });
    var watch = inBucket.filter(function (c) { return !c.held; });
    var html = "";
    if (held.length) html += '<div class="po-candidates-group-label">Your Holdings (' + held.length + ")</div>" + held.map(sbCandidateRow).join("");
    if (watch.length) html += '<div class="po-candidates-group-label">Watchlist — tick to include (' + watch.length + ")</div>" + watch.map(sbCandidateRow).join("");
    sbEl("sb-candidates-list").innerHTML = html;
    var others = sbState.candidates.length - inBucket.length;
    sbEl("sb-candidates-count").textContent = held.length + " held, " + watch.length + " on your Watchlist"
        + (sbConverting() ? ", all converted to " + sbReportingCurrency() : " in " + currency)
        + (others ? ". " + others + " in other currencies are hidden." : ".")
        + " The figures on the right are days of price history (standard / extended).";
    sbApplyPrefillTickers();
    sbRenderExplanations();
    sbRenderDuty();
}

var SB_DUTY_ANSWERS = [["", "Not answered"], ["yes", "Pays stamp duty"], ["no", "Exempt"]];

function sbRenderDuty() {
    var selected = new Set(sbSelectedTickers());
    var shown = sbState.candidates.filter(function (c) { return selected.has(c.symbol); });
    var benchmark = sbState.benchmarkDuty;
    if (benchmark && !selected.has(benchmark.symbol)) shown.push(benchmark);
    var rows = shown.filter(function (c) { return c.stamp_duty.charged || c.stamp_duty.answer !== null; });
    var on = sbEl("sb-stamp-duty").checked && sbEl("sb-cost-preset").value !== "none";
    sbShow("sb-duty-box", on && rows.length > 0);
    var charged = rows.filter(function (c) { return c.stamp_duty.charged; }).length;
    var assumed = rows.filter(function (c) { return c.stamp_duty.assumed; }).length;
    sbEl("sb-duty-summary").textContent = "Stamp Duty per Share: " + charged + " charged" + (assumed ? ", " + assumed + " of them assumed" : "");
    var list = sbEl("sb-duty-list");
    list.textContent = "";
    rows.forEach(function (c) {
        var row = document.createElement("div");
        row.className = "d-flex justify-content-between align-items-center gap-2 mb-1 small";
        var text = document.createElement("span");
        text.textContent = c.symbol + (c === benchmark ? " (benchmark)" : "") + ": " + (c.stamp_duty.charged ? (c.stamp_duty.assumed ? "assumed" : "charged") : "exempt") + " (" + c.stamp_duty.reason + ")";
        var select = document.createElement("select");
        select.className = "form-select form-select-sm w-auto";
        select.dataset.ticker = c.symbol;
        select.setAttribute("aria-label", "Stamp duty for " + c.symbol);
        SB_DUTY_ANSWERS.forEach(function (o) { select.add(new Option(o[1], o[0])); });
        select.value = c.stamp_duty.answer === null ? "" : (c.stamp_duty.answer ? "yes" : "no");
        row.append(text, select);
        list.append(row);
    });
}

function sbSaveDutyAnswer(select) {
    var ticker = select.dataset.ticker;
    var save = sbState.dutySaves[ticker] = (sbState.dutySaves[ticker] || 0) + 1;
    sbShowError("");
    sbFetchJson("/api/strategy-backtester/stamp-duty", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ticker: ticker, charged: select.value === "" ? null : select.value === "yes" }),
    }).then(function (data) {
        if (data.status !== "success") throw new Error(data.message || "The answer could not be saved.");
        if (sbState.dutySaves[ticker] !== save) return;  // a slow Yahoo lookup can answer after a later save
        sbState.candidates.forEach(function (c) { if (c.symbol === ticker) c.stamp_duty = data.stamp_duty; });
        if (sbTypedBenchmark() === ticker) sbState.benchmarkDuty = { symbol: ticker, stamp_duty: data.stamp_duty };
        sbRenderDuty();
    }).catch(function (err) { sbShowError(err.message); sbRenderDuty(); });
}

function sbTypedBenchmark() {
    var typed = sbEl("sb-benchmark").value.trim();
    return ["", "auto", "none"].indexOf(typed.toLowerCase()) === -1 ? typed : "";
}

function sbRefreshBenchmarkDuty() {
    var symbol = sbTypedBenchmark();
    sbState.benchmarkDuty = null;
    sbRenderDuty();
    if (!symbol) return;
    var saves = sbState.dutySaves[symbol];
    sbFetchJson("/api/strategy-backtester/stamp-duty?ticker=" + encodeURIComponent(symbol)).then(function (data) {
        if (data.status !== "success" || sbTypedBenchmark() !== symbol || sbState.dutySaves[symbol] !== saves) return;
        sbState.benchmarkDuty = { symbol: symbol, stamp_duty: data.stamp_duty };
        sbRenderDuty();
    }).catch(function () {});
}

function sbRefreshCurrencyOptions(options) {
    var select = sbEl("sb-currency");
    options = options.concat([{ value: SB_CONVERT, label: "All currencies — converted to " + sbState.meta.base_currency }]);
    var previous = select.value;
    if (sbState.prefill && sbState.prefill.convert) {
        previous = SB_CONVERT;
        sbState.prefill.convert = false;
    }
    select.innerHTML = options.map(function (o) {
        return '<option value="' + escapeHtml(String(o.value)) + '">' + escapeHtml(o.label) + "</option>";
    }).join("");
    if (options.some(function (o) { return String(o.value) === previous; })) select.value = previous;
}

function sbRenderBasket() {
    sbRefreshCurrencyOptions(sbState.currencies.map(function (c) {
        return { value: c.currency, label: (c.currency || "Unknown") + " — " + c.held + " held, " + c.watchlist + " watchlist" };
    }));
    sbRenderAccountCandidates();
    sbRefreshHistoryStatus();
}

function sbLoadCandidates(accountId) {
    sbEl("sb-candidates-list").innerHTML = '<p class="text-muted small mb-0">Loading tickers…</p>';
    sbFetchJson("/api/strategy-backtester/candidates?account_id=" + encodeURIComponent(accountId))
        .then(function (data) {
            if (data.status !== "success") {
                sbEl("sb-candidates-list").innerHTML = '<p class="text-muted small mb-0">Could not load tickers.</p>';
                sbShowError(data.message || "Failed to load tickers.");
                return;
            }
            sbState.candidates = data.candidates;
            sbState.currencies = data.currencies;
            sbRenderBasket();
        })
        .catch(function (err) {
            sbEl("sb-candidates-list").innerHTML = '<p class="text-muted small mb-0">Could not load tickers.</p>';
            sbShowError(err.message);
        });
}

function sbSetActiveTile(btn, accountId) {
    document.querySelectorAll(".mc-account-tile").forEach(function (t) { t.classList.remove("mc-account-tile--active"); });
    btn.classList.add("mc-account-tile--active");
    sbState.accountId = accountId;
    sbLoadCandidates(accountId);
}

function sbLoadAccounts() {
    sbFetchJson("/api/strategy-backtester/accounts").then(function (data) {
        if (data.status !== "success" || !data.accounts || !data.accounts.length) {
            sbEl("sb-candidates-list").innerHTML = '<p class="text-muted small mb-0">No accounts with holdings found.</p>';
            return;
        }
        var container = sbEl("sb-accounts-tiles");
        var tiles = data.accounts.map(function (acc) { return { id: acc.id, name: acc.name }; });
        tiles.push({ id: "all", name: "Global (All Accounts)", isTotal: true });
        var wantedId = sbState.prefill && tiles.some(function (t) { return t.id === sbState.prefill.account; }) ? sbState.prefill.account : "all";
        tiles.forEach(function (tile) {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "mc-account-tile";
            btn.innerHTML = '<div class="mc-account-tile-name">' + escapeHtml(tile.name) + "</div>";
            btn.addEventListener("click", function () { sbSetActiveTile(btn, tile.id); });
            if (tile.id === wantedId) btn.classList.add("mc-account-tile--active");
            container.appendChild(btn);
        });
        sbState.accountId = wantedId;
        sbShow("sb-accounts-bar", true);
        sbLoadCandidates(sbState.accountId);
    }).catch(function () {});
}

function sbHistoryTickers() {
    var tickers = sbSelectedTickers();
    var benchmark = sbEl("sb-benchmark").value.trim();
    if (benchmark.toLowerCase() === "auto") benchmark = sbState.meta.default_benchmarks[sbReportingCurrency()] || "";
    if (benchmark && benchmark.toLowerCase() !== "none" && tickers.indexOf(benchmark) === -1) tickers.push(benchmark);
    return tickers;
}

function sbRenderHistoryStatus(statuses) {
    var tickers = Object.keys(statuses);
    var preparing = false;
    sbEl("sb-history-status").innerHTML = tickers.map(function (t) {
        var s = statuses[t];
        var text;
        if (s.state === "preparing") { text = "preparing…"; preparing = true; }
        else if (s.state === "failed" && !s.extended) text = "download failed";
        else if (!s.extended) text = "not prepared";
        else text = escapeHtml(s.extended.start + " → " + s.extended.end + " (" + s.extended.sessions + "d)") + (s.extended_usable ? "" : " — out of date");
        return "<div>" + escapeHtml(t) + ": " + text + "</div>";
    }).join("");
    clearTimeout(sbState.historyTimer);
    if (preparing) sbState.historyTimer = setTimeout(sbRefreshHistoryStatus, 3000);
}

function sbRefreshHistoryStatus() {
    var show = sbHistoryMode() === "extended";
    sbShow("sb-history-box", show);
    if (!show) return;
    var tickers = sbHistoryTickers();
    if (!tickers.length) { sbEl("sb-history-status").textContent = ""; return; }
    sbFetchJson("/api/strategy-backtester/history-status?tickers=" + encodeURIComponent(tickers.join(",")))
        .then(function (data) { if (data.status === "success") sbRenderHistoryStatus(data.tickers); })
        .catch(function () {});
}

function sbPrepareHistory() {
    var tickers = sbHistoryTickers();
    sbShowError("");
    if (!tickers.length) { sbShowError("Select tickers first."); return; }
    sbFetchJson("/api/strategy-backtester/prepare-history", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tickers: tickers, convert_currency: sbConverting() }),
    }).then(function (data) {
        if (data.status !== "success") { sbShowError(data.message || "Could not start the download."); return; }
        sbRefreshHistoryStatus();
        setTimeout(sbRefreshHistoryStatus, 1000);
    }).catch(function (err) { sbShowError(err.message); });
}
