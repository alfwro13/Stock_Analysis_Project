let _mcAccountId = "all";

function _mcCurrencySymbol() {
    try {
        return new Intl.NumberFormat("en-US", { style: "currency", currency: window.MC_DEFAULTS.currency })
            .formatToParts(0).find(function (part) { return part.type === "currency"; }).value;
    } catch (e) {
        return "";
    }
}

function _mcFormatMoney(value) {
    if (value === null || value === undefined) return "—";
    const symbol = _mcCurrencySymbol();
    if (value >= 1e6) return symbol + (value / 1e6).toFixed(2) + "M";
    if (value >= 1e3) return symbol + (value / 1e3).toFixed(1) + "K";
    return symbol + Math.round(value).toLocaleString();
}

function _mcChartHeight() {
    return window.innerWidth < 768 ? 400 : 480;
}

const _MC_CHART_OPTS = { getHeight: _mcChartHeight };

function toggleFullscreen(wrapperId) {
    ChartFullscreen.toggle(wrapperId, _MC_CHART_OPTS);
}

window.addEventListener("resize", function () {
    ChartFullscreen.relayoutForCurrentState("mc-chart-outer", _MC_CHART_OPTS);
});

function _mcTargetBasis(data) {
    return data.target_in_todays_money ? "today's money" : "future money";
}

function renderWarnings(warnings) {
    const el = document.getElementById("mc-warnings");
    el.replaceChildren(...warnings.map(function (text) {
        const line = document.createElement("div");
        line.textContent = text;
        return line;
    }));
    el.classList.toggle("d-none", !warnings.length);
}

function _mcAssumptionNote(a) {
    const notes = [];
    if (!a.class_recognised) notes.push("Contents unknown: Global Equity drift used");
    if (!a.volatility_measured) notes.push("Volatility assumed, not measured");
    return notes.join(". ");
}

function renderAssumptions(data) {
    document.getElementById("mc-assumptions-body").replaceChildren(...data.assumptions.map(function (a) {
        const row = document.createElement("tr");
        [
            a.name === a.symbol ? a.symbol : a.name + " (" + a.symbol + ")",
            (a.weight * 100).toFixed(1) + "%",
            a.drift_class,
            a.drift_pct.toFixed(2) + "%",
            (a.volatility * 100).toFixed(1) + "%",
            _mcAssumptionNote(a),
        ].forEach(function (text) {
            const cell = document.createElement("td");
            cell.textContent = text;
            row.appendChild(cell);
        });
        return row;
    }));
    document.getElementById("mc-portfolio-vol").textContent = (data.portfolio_volatility * 100).toFixed(1) + "%";
    document.getElementById("mc-assumptions").classList.remove("d-none");
}

function renderChart(data) {
    const symbol = _mcCurrencySymbol();
    const years = Array.from({ length: data.horizon_years + 1 }, (_, i) => i);
    const p = data.percentiles;
    const pr = data.percentiles_real;

    const nominalColour = "rgba(99,110,250,1)";
    const realColour = "rgba(239,85,59,1)";

    const traces = [
        {
            x: years, y: p.p5, name: "P5 (nominal)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: p.p25, name: "P5–P25 band", fill: "tonexty",
            fillcolor: "rgba(99,110,250,0.12)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: p.p75, name: "P25–P75 band", fill: "tonexty",
            fillcolor: "rgba(99,110,250,0.28)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: p.p95, name: "P75–P95 band", fill: "tonexty",
            fillcolor: "rgba(99,110,250,0.12)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: p.p50, name: "Median (nominal)",
            line: { color: nominalColour, width: 2.5 },
            mode: "lines", hovertemplate: "Year %{x}: " + symbol + "%{y:,.0f}<extra>Median</extra>",
        },
        {
            x: years, y: pr.p5, name: "P5 (real)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: pr.p95, name: "P95 (real)", fill: "tonexty",
            fillcolor: "rgba(239,85,59,0.08)", line: { color: "transparent" },
            showlegend: false, hoverinfo: "skip",
        },
        {
            x: years, y: pr.p50, name: "Median (real)",
            line: { color: realColour, width: 2, dash: "dot" },
            mode: "lines", hovertemplate: "Year %{x}: " + symbol + "%{y:,.0f}<extra>Median (real)</extra>",
        },
    ];

    const target = parseFloat(document.getElementById("mc-target").value) || 0;
    const shapes = [];
    const annotations = [];
    if (target > 0) {
        shapes.push({
            type: "line", x0: 0, x1: data.horizon_years, y0: target, y1: target,
            line: { color: "rgba(255,200,0,0.7)", dash: "dash", width: 1.5 },
        });
        annotations.push({
            x: data.horizon_years, y: target, xanchor: "right", yanchor: "bottom",
            text: "Target (" + _mcTargetBasis(data) + "): " + _mcFormatMoney(target), showarrow: false,
            font: { color: "rgba(255,200,0,0.9)", size: 11 },
        });
    }

    const layout = {
        template: "plotly_dark",
        paper_bgcolor: "transparent",
        plot_bgcolor: "rgba(0,0,0,0)",
        height: document.getElementById("mc-chart-outer").classList.contains("is-fullscreen") ? window.innerHeight - 120 : _mcChartHeight(),
        xaxis: { title: "Year", tickmode: "linear", dtick: 5, gridcolor: "#2a2a2a", zerolinecolor: "#444" },
        yaxis: { title: window.MC_DEFAULTS.currency, tickprefix: symbol, tickformat: ",.0f", gridcolor: "#2a2a2a", zerolinecolor: "#444", automargin: true },
        title: { text: "Portfolio Wealth Projection — 1,000 Simulations", x: 0.5, xanchor: "center", font: { color: "#e0e0e0" } },
        margin: { t: 60, b: 60, l: 80, r: 20 },
        legend: { orientation: "h", yanchor: "top", y: -0.15, x: 0.5, xanchor: "center", font: { color: "#aaa" } },
        hovermode: "x unified",
        shapes: shapes,
        annotations: annotations,
    };

    const el = document.getElementById("mc-chart");
    Plotly.newPlot(el, traces, layout, { responsive: true, displaylogo: false });
}

function runSimulation(e) {
    e.preventDefault();
    const btn = document.getElementById("mc-run-btn");
    const errEl = document.getElementById("mc-error");
    errEl.classList.add("d-none");

    const pv = parseFloat(document.getElementById("mc-pv").value);
    if (!pv || pv <= 0) {
        errEl.textContent = "Portfolio value must be greater than 0.";
        errEl.classList.remove("d-none");
        return;
    }

    const horizonEl = document.querySelector("input[name='mc-horizon']:checked");
    if (!horizonEl) return;

    const rawDrifts = {
        "Global Equity ETF": parseFloat(document.getElementById("mc-drift-global").value),
        "UK Equity": parseFloat(document.getElementById("mc-drift-uk").value),
        "Bond/Fixed Income": parseFloat(document.getElementById("mc-drift-bond").value),
        "Cash": parseFloat(document.getElementById("mc-drift-cash").value),
    };
    const drift_overrides = {};
    for (const [k, v] of Object.entries(rawDrifts)) {
        if (!isNaN(v)) drift_overrides[k] = v;
    }

    const payload = {
        portfolio_value: pv,
        monthly_contribution: parseFloat(document.getElementById("mc-contrib").value) || 0,
        horizon_years: parseInt(horizonEl.value),
        target_wealth: parseFloat(document.getElementById("mc-target").value) || 0,
        drift_overrides: drift_overrides,
        inflation_pct: parseFloat(document.getElementById("mc-inflation").value) || 0,
        account_id: _mcAccountId,
        target_in_todays_money: document.getElementById("mc-target-real").checked,
    };

    btn.disabled = true;
    btn.textContent = "Running…";

    fetch("/api/monte-carlo/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
    })
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
            if (data.status !== "success") {
                errEl.textContent = data.message || "Simulation failed.";
                errEl.classList.remove("d-none");
                return;
            }

            document.getElementById("mc-placeholder").classList.add("d-none");
            document.getElementById("mc-chart-outer").classList.remove("d-none");
            renderChart(data);
            renderWarnings(data.warnings);
            renderAssumptions(data);

            document.getElementById("mc-median-final").textContent = _mcFormatMoney(data.median_final);
            document.getElementById("mc-p5-final").textContent = _mcFormatMoney(data.p5_final);
            const prob = data.probability_of_success;
            document.getElementById("mc-prob-success").textContent =
                prob !== null ? (prob * 100).toFixed(1) + "%" : "N/A (no target set)";
            document.getElementById("mc-prob-basis").textContent =
                prob !== null ? "Target in " + _mcTargetBasis(data) : "";
            document.getElementById("mc-summary").classList.remove("d-none");
        })
        .catch(function (err) {
            errEl.textContent = "Request failed: " + err.message;
            errEl.classList.remove("d-none");
        })
        .finally(function () {
            btn.disabled = false;
            btn.textContent = "▶ Run Simulation";
        });
}

function _setActiveTile(btn) {
    document.querySelectorAll(".mc-account-tile").forEach(function (t) {
        t.classList.remove("mc-account-tile--active");
    });
    btn.classList.add("mc-account-tile--active");
    document.getElementById("mc-pv").value = btn.dataset.value;
    _mcAccountId = btn.dataset.accountId;
}

function loadAccounts() {
    fetch("/api/monte-carlo/accounts")
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
            if (data.status !== "success" || !data.accounts || !data.accounts.length) return;
            const bar = document.getElementById("mc-accounts-bar");
            const container = document.getElementById("mc-accounts-tiles");

            var tiles = data.accounts.map(function (acc) {
                return { id: acc.id, name: acc.name, value: acc.value };
            });
            tiles.push({ id: "all", name: "Total", value: data.total, isTotal: true });

            tiles.forEach(function (tile) {
                var btn = document.createElement("button");
                btn.type = "button";
                btn.className = "mc-account-tile";
                btn.dataset.value = Math.round(tile.value);
                btn.dataset.accountId = tile.id;
                btn.innerHTML =
                    '<div class="mc-account-tile-name">' + escapeHtml(tile.name) + "</div>" +
                    '<div class="mc-account-tile-value">' + _mcFormatMoney(tile.value) + "</div>";
                btn.addEventListener("click", function () { _setActiveTile(btn); });
                if (tile.isTotal) {
                    btn.classList.add("mc-account-tile--active");
                }
                container.appendChild(btn);
            });

            document.getElementById("mc-pv").value = Math.round(data.total);
            bar.classList.remove("d-none");
        })
        .catch(function () {});
}

function initPage() {
    const drifts = window.MC_DEFAULTS.drifts;
    document.getElementById("mc-drift-global").value = drifts["Global Equity ETF"];
    document.getElementById("mc-drift-uk").value = drifts["UK Equity"];
    document.getElementById("mc-drift-bond").value = drifts["Bond/Fixed Income"];
    document.getElementById("mc-drift-cash").value = drifts["Cash"];
    document.getElementById("mc-inflation").value = window.MC_DEFAULTS.inflation;

    loadAccounts();

    document.getElementById("mc-form").addEventListener("submit", runSimulation);
}

document.addEventListener("DOMContentLoaded", initPage);
