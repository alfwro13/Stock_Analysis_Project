(function () {
    var CATEGORIES = [
        ["external", "External Sources"], ["manual", "Manual Entry"], ["universe", "Universe"], ["data", "Data"],
        ["macro", "Macro"], ["sentiment", "Sentiment"], ["quant", "Quant"], ["ml", "Machine Learning"],
        ["predictor", "Predictors"], ["risk", "Risk"], ["portfolio", "Portfolio"], ["intraday", "Intraday"],
        ["alert", "Alerts"], ["maintenance", "Maintenance"],
    ];
    var MIN_SCALE = 0.03;

    var nodeMap = {};
    var nodes = [];
    var edges = [];
    var graphDrawn = false;
    var graphFitted = false;

    var list = document.getElementById("wf-list");
    var search = document.getElementById("wf-search");
    var zoomControls = document.getElementById("wf-zoom-controls");
    var canvas = document.getElementById("wf-canvas");
    var wrap = document.getElementById("wf-svg-wrap");
    var panel = document.getElementById("wf-panel");
    var pnlContent = document.getElementById("wf-pnl-content");

    var state = { scale: 1, tx: 0, ty: 0 };
    var drag = null;
    var clickTimer = null;

    function applyTransform() {
        wrap.style.transform = "translate(" + state.tx + "px," + state.ty + "px) scale(" + state.scale + ")";
        document.getElementById("wf-zoom-pct").textContent = Math.round(state.scale * 100) + "%";
    }

    function clampScale(s) { return Math.min(4, Math.max(MIN_SCALE, s)); }

    document.getElementById("wf-zoom-in").addEventListener("click", function () { state.scale = clampScale(state.scale * 1.2); applyTransform(); });
    document.getElementById("wf-zoom-out").addEventListener("click", function () { state.scale = clampScale(state.scale / 1.2); applyTransform(); });
    document.getElementById("wf-fit").addEventListener("click", fitGraph);

    function fitGraph() {
        var svg = wrap.querySelector("svg");
        if (!svg || canvas.hidden) return;
        graphFitted = true;
        var width = parseFloat(svg.getAttribute("width"));
        var height = parseFloat(svg.getAttribute("height"));
        var area = canvas.getBoundingClientRect();
        state.scale = clampScale(Math.min(1, area.width / width, area.height / height));
        state.tx = (area.width - width * state.scale) / 2;
        state.ty = (area.height - height * state.scale) / 2;
        applyTransform();
    }

    canvas.addEventListener("wheel", function (e) {
        e.preventDefault();
        var factor = e.deltaY < 0 ? 1.1 : 0.9;
        var rect = canvas.getBoundingClientRect();
        var mx = e.clientX - rect.left;
        var my = e.clientY - rect.top;
        var prevScale = state.scale;
        state.scale = clampScale(prevScale * factor);
        state.tx = mx - (mx - state.tx) * (state.scale / prevScale);
        state.ty = my - (my - state.ty) * (state.scale / prevScale);
        applyTransform();
    }, { passive: false });

    canvas.addEventListener("mousedown", function (e) {
        if (e.button !== 0) return;
        drag = { sx: e.clientX - state.tx, sy: e.clientY - state.ty };
        canvas.classList.add("dragging");
    });
    window.addEventListener("mousemove", function (e) {
        if (!drag) return;
        state.tx = e.clientX - drag.sx;
        state.ty = e.clientY - drag.sy;
        applyTransform();
    });
    window.addEventListener("mouseup", function () {
        drag = null;
        canvas.classList.remove("dragging");
    });

    function resolveNodeId(el) {
        var g = el.closest ? el.closest("g.node") : null;
        if (!g) return null;
        // Mermaid 13 carries the job id in data-id; Mermaid 12 only inside the element id.
        if (nodeMap[g.dataset.id]) return g.dataset.id;
        var raw = g.id || "";
        var m = raw.match(/(?:^|-)flowchart-(.+)-\d+$/);
        if (!m) return null;
        var candidate = m[1];
        if (nodeMap[candidate]) return candidate;
        return null;
    }

    var statusDotClass = { green: "wf-green", amber: "wf-amber", red: "wf-red", disabled: "wf-grey", external: "wf-cyan", manual: "wf-purple" };

    function chips(arr) {
        if (!arr || !arr.length) return '<span class="wf-pnl-val">—</span>';
        return '<div class="wf-pnl-chips">' + arr.map(function (a) { return '<span class="wf-chip">' + escapeHtml(a) + '</span>'; }).join("") + "</div>";
    }

    function showPanel(id) {
        var n = nodeMap[id];
        if (!n) return;
        var dotClass = statusDotClass[n.status] || "wf-grey";
        var rows = [
            ["Status", '<span class="wf-dot wf-status-dot ' + dotClass + '"></span>' + escapeHtml(n.status_reason || n.status)],
            ["Category", escapeHtml(n.category)],
            ["Engine", escapeHtml(n.engine)],
            ["Last run", escapeHtml(n.last_run || "—")],
            ["Avg duration", escapeHtml(formatDuration(n.avg_duration_sec))],
            ["Next run", escapeHtml(n.next_run || "—")],
            ["Produces", chips(n.produces)],
            ["Consumes", chips(n.consumes)],
        ];
        var html = '<div class="wf-pnl-title">' + escapeHtml(n.label) + "</div>";
        rows.forEach(function (r) {
            html += '<div class="wf-pnl-row"><span class="wf-pnl-key">' + r[0] + '</span><span class="wf-pnl-val">' + r[1] + "</span></div>";
        });
        if (location.hash === "#graph") {
            html += '<hr class="wf-pnl-divider"><button class="wf-pnl-btn" data-job="' + escapeHtml(n.id) + '">Show direct links</button>';
        }
        if (n.settings_anchor) {
            html += '<hr class="wf-pnl-divider"><button class="wf-pnl-btn" data-anchor="' + escapeHtml(n.settings_anchor) + '">Open in Settings ↗</button>';
        }
        pnlContent.innerHTML = html;
        panel.classList.add("open");
    }

    document.getElementById("wf-pnl-close").addEventListener("click", function () { panel.classList.remove("open"); });

    pnlContent.addEventListener("click", function (e) {
        var btn = e.target.closest ? e.target.closest(".wf-pnl-btn") : null;
        if (!btn) return;
        if (btn.dataset.job) location.hash = "job=" + btn.dataset.job;
        else navigateToSettings(btn.dataset.anchor);
    });

    function navigateToSettings(anchor) {
        if (!anchor) return;
        try {
            if (window.opener && window.opener.location.pathname === "/settings") {
                var el = window.opener.document.getElementById(anchor);
                if (el) { el.open = true; el.scrollIntoView({ behavior: "smooth" }); return; }
            }
            if (window.opener) { window.opener.location.href = "/settings#" + anchor; return; }
        } catch (_) {}
        window.open("/settings#" + anchor, "_blank");
    }

    wrap.addEventListener("click", function (e) {
        var id = resolveNodeId(e.target);
        if (!id) return;
        if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; return; }
        clickTimer = setTimeout(function () { clickTimer = null; showPanel(id); }, 220);
    });

    wrap.addEventListener("dblclick", function (e) {
        if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; }
        var id = resolveNodeId(e.target);
        if (!id) return;
        var n = nodeMap[id];
        if (n && n.settings_anchor) navigateToSettings(n.settings_anchor);
        else showPanel(id);
    });

    function byLabel(a, b) { return a.label.localeCompare(b.label); }

    function jobBox(n, via) {
        return '<button type="button" class="wfg-job wfg-job-' + escapeHtml(n.status) + '" data-job="' + escapeHtml(n.id) + '">' + escapeHtml(n.label) +
            (via ? '<span class="wfg-job-via">' + escapeHtml(via.join(", ")) + "</span>" : "") + "</button>";
    }

    function renderOverview() {
        if (!nodes.length) return;
        var query = search.value.trim().toLowerCase();
        var matches = nodes.filter(function (n) { return n.label.toLowerCase().includes(query); }).sort(byLabel);
        var known = CATEGORIES.map(function (c) { return c[0]; });
        var others = [...new Set(matches.map(function (n) { return n.category; }))].filter(function (c) { return !known.includes(c); });
        var groups = CATEGORIES.concat(others.map(function (c) { return [c, c]; }));
        var html = groups.map(function (group) {
            var members = matches.filter(function (n) { return n.category === group[0]; });
            if (!members.length) return "";
            return '<section class="wfg-group"><h2 class="wfg-group-title">' + escapeHtml(group[1]) + " (" + members.length + ")</h2>" +
                members.map(function (n) { return jobBox(n); }).join("") + "</section>";
        }).join("");
        list.innerHTML = html ? '<div class="wfg-overview">' + html + "</div>" : '<p class="wfg-msg">No job matches this search.</p>';
    }

    function linkColumn(title, id, ownEnd, otherEnd) {
        var via = {};
        edges.forEach(function (e) {
            if (e[ownEnd] === id) (via[e[otherEnd]] = via[e[otherEnd]] || []).push(e.via);
        });
        var linked = Object.keys(via).map(function (other) { return nodeMap[other]; }).sort(byLabel);
        return '<section><h2 class="wfg-group-title">' + title + " (" + linked.length + ')</h2><div class="wfg-links">' +
            (linked.map(function (n) { return jobBox(n, via[n.id]); }).join("") || '<p class="wfg-msg">None</p>') + "</div></section>";
    }

    function renderFocus(id) {
        list.innerHTML = '<div class="wfg-focus">' +
            linkColumn("Gets data from", id, "to", "from") +
            '<div class="wfg-focus-job"><span class="wfg-arrow">→</span><div class="wfg-job wfg-job-' + escapeHtml(nodeMap[id].status) + '">' +
            escapeHtml(nodeMap[id].label) + '</div><span class="wfg-arrow">→</span></div>' +
            linkColumn("Sends data to", id, "from", "to") + "</div>";
        list.scrollTop = 0;
        showPanel(id);
    }

    async function drawGraph() {
        if (graphDrawn) {
            if (!graphFitted) fitGraph();
            return;
        }
        graphDrawn = true;
        try {
            // Drawing blocks the page, so let the browser paint the "Drawing" message first.
            await new Promise(function (resolve) { setTimeout(resolve, 30); });
            var rendered = await window.mermaid.render("wfGraphTab", _wfBuildMermaid(nodes, edges));
            wrap.innerHTML = rendered.svg;
            fitGraph();
        } catch (e) {
            console.error("Workflow graph failed to draw", e);
            wrap.innerHTML = '<p class="wfg-msg wfg-msg-error">Failed to draw the full graph. Reload the page to retry.</p>';
        }
    }

    function showView() {
        var hash = location.hash;
        var isGraph = hash === "#graph";
        var jobId = hash.startsWith("#job=") ? hash.slice(5) : "";
        list.hidden = isGraph;
        canvas.hidden = !isGraph;
        zoomControls.hidden = !isGraph;
        panel.classList.remove("open");
        if (isGraph) drawGraph();
        else if (nodeMap[jobId]) renderFocus(jobId);
        else renderOverview();
    }

    list.addEventListener("click", function (e) {
        var box = e.target.closest("[data-job]");
        if (box) location.hash = "job=" + box.dataset.job;
    });
    document.getElementById("wf-show-overview").addEventListener("click", function () { search.value = ""; location.hash = ""; showView(); });
    document.getElementById("wf-show-graph").addEventListener("click", function () { location.hash = "graph"; });
    search.addEventListener("input", function () {
        if (location.hash) location.hash = "";
        else renderOverview();
    });
    search.addEventListener("keydown", function (e) {
        var first = e.key === "Enter" && !location.hash ? list.querySelector("[data-job]") : null;
        if (first) location.hash = "job=" + first.dataset.job;
    });

    async function loadPage() {
        try {
            var resp = await fetch("/api/workflow-monitor/status");
            var data = await resp.json();
            if (data.status !== "success") throw new Error("status unavailable");
            nodes = data.nodes;
            edges = data.edges;
            nodes.forEach(function (n) { nodeMap[n.id] = n; });
            document.getElementById("wf-ts").textContent = "Updated: " + new Date().toLocaleString();
            window.addEventListener("hashchange", showView);
            showView();
        } catch (e) {
            console.error("Workflow monitor failed to load", e);
            list.innerHTML = '<p class="wfg-msg wfg-msg-error">Failed to load the jobs. Reload the page to retry.</p>';
        }
    }

    applyTransform();
    loadPage();
}());
