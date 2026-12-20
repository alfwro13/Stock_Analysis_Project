(function () {
    "use strict";

    const COLORS = {
        planned: "#2f6fd6",
        plannedProblem: "#ef5350",
        overlap: "#ff9800",
        whisker: "#ff7043",
        margin: "#ffb300",
        overrun: "rgba(239, 83, 80, 0.75)",
        actual: "#43a047",
        failed: "#ef5350",
        band: "rgba(120, 130, 140, 0.8)",
        tight: "#ffb300",
        violation: "#ef5350",
        ok: "rgba(170, 170, 170, 0.6)",
        parent: "#4dd0e1",
        child: "#ba68c8",
        grid: "#2a2a2a",
        rowLine: "#262626",
        day: "#666",
        now: "#ef5350",
        past: "rgba(255, 255, 255, 0.035)",
        noHistory: "rgba(120, 120, 120, 0.12)",
    };
    const MOBILE_BP = 768;
    const PROPOSAL_ACK_MS = 1500;
    const ROW_PX = 56;
    const FREQUENT_H = 0.7;
    const ALL_ARROWS_MAX_MS = 2 * 86400000;
    const MARGIN_T = 6;
    const AXIS_H = 100;
    const LABEL_PX = 300;
    const LABEL_PX_MOBILE = 160;
    const RIGHT_PX = 20;
    const CORNER_PX = 10;
    const ARROW_CLASSES = ["ok", "tight", "violation", "parent", "child"];
    const ARROW_WIDTH = { ok: 1.3, tight: 2, violation: 2.5, parent: 2.5, child: 2.5 };
    const MARGIN_B = 30;
    const BLOCK = { offset: 0.06, width: 0.56 };
    const STRIP = { offset: 0.66, width: 0.08, line: 0.7 };
    const RUN = { offset: 0.78, width: 0.16 };
    const ARROW_DEBOUNCE_MS = 150;
    const WEEK_VIEW_MS = 7 * 86400000;
    const FOCUS_SPAN_MS = 6 * 3600000;
    const CACHE_TTL_MS = 5 * 60 * 1000;

    const state = { start: null, view: "day", data: null, rows: [], fig: null, selected: null, focus: null, hideFrequent: false, separators: [], proposal: null };
    const cache = new Map();
    const chartEl = document.getElementById("jstChart");
    const axisEl = document.getElementById("jstAxis");
    const stickyEl = document.getElementById("jstSticky");
    const statusEl = document.getElementById("jstStatus");

    function toMs(stamp) {
        const [d, t] = stamp.split(" ");
        const [y, mo, da] = d.split("-").map(Number);
        const [h, mi, s] = (t || "00:00:00").split(":").map(Number);
        return Date.UTC(y, mo - 1, da, h, mi, s || 0);
    }

    function fromMs(ms) {
        return new Date(ms).toISOString().slice(0, 19).replace("T", " ");
    }

    function fmtDur(sec) {
        if (sec === null || sec === undefined) return "unknown";
        if (sec < 90) return `${Math.round(sec)} s`;
        const min = sec / 60;
        if (min < 90) return `${min.toFixed(1)} min`;
        return `${Math.floor(min / 60)} h ${Math.round(min % 60)} min`;
    }

    function hm(stamp) {
        return stamp ? stamp.slice(5, 16) : "—";
    }

    function totalUnits() {
        return state.rows.reduce((sum, r) => sum + r.h, 0) || 1;
    }

    function labelPx() {
        return window.innerWidth < MOBILE_BP ? LABEL_PX_MOBILE : LABEL_PX;
    }

    function shortLabel(text) {
        const fit = Math.floor((labelPx() - 16) / 7.5);
        return text.length <= fit ? text : `${text.slice(0, fit - 1)}…`;
    }

    function chartHeight() {
        const h = totalUnits() * ROW_PX + MARGIN_T + MARGIN_B;
        return window.innerWidth < MOBILE_BP ? Math.max(400, h) : h;
    }

    function setStatus(text) {
        statusEl.textContent = text || "";
    }

    function jobsById() {
        const map = {};
        (state.data.jobs || []).forEach((j) => { map[j.id] = j; });
        return map;
    }

    function problemOf(dep) {
        if (dep.backwards || dep.overlap === "violation" || dep.recent_overrun) return "violation";
        if (dep.overlap === "tight" || dep.overlap === "unknown") return "tight";
        return "ok";
    }

    function depMessage(dep, jobs) {
        const p = (jobs[dep.from] || {}).label || dep.from;
        const c = (jobs[dep.to] || {}).label || dep.to;
        const parts = [];
        if (dep.backwards) parts.push(`${c} runs before ${p}, its upstream producer, so it uses the previous cycle's output.`);
        if (dep.overlap === "violation") parts.push(`${c} depends on ${p}, but starts ${dep.gap_min} min after it, before ${p} is expected to complete.`);
        if (dep.overlap === "tight") parts.push(`${c} starts inside ${p}'s ${dep.margin_min}-min safety margin (gap ${dep.gap_min} min).`);
        if (dep.overlap === "unknown") parts.push(`${p}'s typical run time is not yet known; ${c} starts ${dep.gap_min} min after it.`);
        if (dep.recent_overrun) parts.push(`${p}'s longest recent run would still be running when ${c} starts.`);
        if (!parts.length) parts.push(`${c} starts ${dep.gap_min === null ? "?" : dep.gap_min} min after ${p}; order and buffer are fine.`);
        return parts.join(" ");
    }

    function orderingPair(a, b) {
        return (state.data.ordering || []).find((o) => o.before === a && o.after === b);
    }

    function overlapMessage(jobId, otherId, jobs) {
        const me = (jobs[jobId] || {}).label || jobId;
        const other = (jobs[otherId] || {}).label || otherId;
        if (orderingPair(otherId, jobId)) return `Overlaps ${other}: ${me} uses its data, so ${me} should start after ${other} finishes.`;
        if (orderingPair(jobId, otherId)) return `Overlaps ${other}: ${other} uses this job's data, so ${other} should start after ${me} finishes.`;
        return `Overlaps ${other}: no data link between them, so their order does not matter.`;
    }

    function buildRows() {
        const d = state.data;
        const rows = [];
        let top = 0;
        const add = (row) => { row.top = top; top += row.h; rows.push(row); };
        const separators = [];
        let lastGroup = null;
        d.jobs.forEach((j) => {
            if (j.row === "frequent" && state.hideFrequent) return;
            if (lastGroup !== null && j.group !== lastGroup) separators.push(top);
            lastGroup = j.group;
            const move = state.proposal ? state.proposal.moves.find((m) => m.job_id === j.id) : null;
            const text = move ? `${move.from}→${move.to} ${j.label}` : j.label;
            add({ key: `job:${j.id}`, text, job: j.id, h: j.row === "frequent" ? FREQUENT_H : 1 });
        });
        state.separators = separators;
        state.rows = rows;
        const index = {};
        rows.forEach((r) => { index[r.key] = r; });
        return index;
    }

    function blockMid(row) {
        return row.top + (BLOCK.offset + BLOCK.width / 2) * row.h;
    }

    function barTrace(name, items, band, opts) {
        return Object.assign({
            type: "bar",
            orientation: "h",
            name,
            y: items.map((i) => i.row.top),
            base: items.map((i) => i.start),
            x: items.map((i) => Math.max(toMs(i.end) - toMs(i.start), 1000)),
            offset: items.map((i) => band.offset * i.row.h),
            width: items.map((i) => band.width * i.row.h),
            hovertext: items.map((i) => i.hover),
            hovertemplate: "%{hovertext}<extra></extra>",
            customdata: items.map((i) => i.custom || null),
            showlegend: false,
        }, opts);
    }

    function buildFigure() {
        const d = state.data;
        const jobs = jobsById();
        const rowIndex = buildRows();
        const blocksByJob = {};
        d.blocks.forEach((b) => { (blocksByJob[b.job_id] = blocksByJob[b.job_id] || []).push(b); });

        const problemConsumers = {};
        d.dependencies.forEach((dep) => {
            if (problemOf(dep) !== "ok") {
                const key = `${dep.to}|${dep.consumer_start}`;
                (problemConsumers[key] = problemConsumers[key] || []).push(dep);
            }
        });

        const planned = d.blocks.map((b, idx) => {
            const job = jobs[b.job_id] || {};
            const deps = problemConsumers[`${b.job_id}|${b.start}`] || [];
            const lines = [
                `<b>${escapeHtml(job.label || b.job_id)}</b>`,
                `Scheduled start: ${escapeHtml(b.start)}`,
                `Expected end: ${escapeHtml(b.end)} (latest run ${escapeHtml(fmtDur(job.planned_duration_sec))})`,
            ];
            if (job.recent_max_sec) lines.push(`Recent longest run: ${escapeHtml(fmtDur(job.recent_max_sec))}`);
            b.overlap_with.forEach((id) => lines.push(escapeHtml(overlapMessage(b.job_id, id, jobs))));
            deps.forEach((dep) => lines.push(`&#9888; ${escapeHtml(depMessage(dep, jobs))}`));
            return {
                row: rowIndex[`job:${b.job_id}`], start: b.start, end: b.end, hover: lines.join("<br>"),
                custom: { kind: "block", idx }, problem: deps.length > 0, overlap: b.overlap_with.length > 0,
            };
        });

        const traces = [];
        traces.push(barTrace("Planned run", planned, BLOCK, {
            marker: {
                color: COLORS.planned,
                line: {
                    color: planned.map((p) => (p.problem ? COLORS.plannedProblem : (p.overlap ? COLORS.overlap : "rgba(0,0,0,0)"))),
                    width: 3,
                },
            },
        }));

        const wx = [], wy = [], wt = [];
        d.blocks.forEach((b) => {
            if (!b.whisker_end) return;
            const job = jobs[b.job_id] || {};
            const row = rowIndex[`job:${b.job_id}`];
            const y = row.top + STRIP.line * row.h;
            const text = escapeHtml(`${job.label || b.job_id}: recent longest run ${fmtDur(job.recent_max_sec)}, would end ${b.whisker_end}`);
            wx.push(b.end, b.whisker_end, null);
            wy.push(y, y, null);
            wt.push(text, text, null);
        });
        traces.push({
            type: "scatter", mode: "lines", name: "Recent longest run", x: wx, y: wy, hovertext: wt,
            hovertemplate: "%{hovertext}<extra></extra>", line: { color: COLORS.whisker, width: 4 }, showlegend: false,
        });

        const buffers = {};
        d.dependencies.forEach((dep) => {
            if (!dep.producer_end || dep.backwards) return;
            const key = `${dep.from}|${dep.producer_start}`;
            if (!buffers[key] || toMs(dep.consumer_start) < toMs(buffers[key].consumer_start)) buffers[key] = dep;
        });
        const margins = [], overruns = [];
        Object.values(buffers).forEach((dep) => {
            const block = (blocksByJob[dep.from] || []).find((b) => b.start === dep.producer_start);
            if (!block) return;
            const row = rowIndex[`job:${block.job_id}`];
            const pEnd = toMs(dep.producer_end), cStart = toMs(dep.consumer_start);
            const label = escapeHtml(`${(jobs[dep.from] || {}).label} → ${(jobs[dep.to] || {}).label}`);
            if (cStart <= pEnd) {
                overruns.push({ row, start: dep.consumer_start, end: dep.producer_end, hover: `${label}<br>No buffer: the next job starts before the expected end` });
                return;
            }
            const marginEnd = Math.min(pEnd + dep.margin_min * 60000, cStart);
            margins.push({ row, start: dep.producer_end, end: fromMs(marginEnd), hover: `${label}<br>Safety margin: ${escapeHtml(fmtDur((marginEnd - pEnd) / 1000))}; gap to next job ${escapeHtml(fmtDur((cStart - pEnd) / 1000))}` });
        });
        traces.push(barTrace("Safety margin", margins, STRIP, { marker: { color: COLORS.margin } }));
        traces.push(barTrace("No buffer", overruns, STRIP, { marker: { color: COLORS.overrun } }));

        if (!state.hideFrequent) {
            const bands = d.bands.filter((b) => rowIndex[`job:${b.job_id}`]).map((b) => ({
                row: rowIndex[`job:${b.job_id}`], start: b.start, end: b.end,
                hover: `<b>${escapeHtml((jobs[b.job_id] || {}).label || b.job_id)}</b><br>${escapeHtml(String(b.fires))} runs, ${escapeHtml(hm(b.start))} – ${escapeHtml(hm(b.end))}<br>Latest run: ${escapeHtml(fmtDur((jobs[b.job_id] || {}).planned_duration_sec))}`,
                custom: { kind: "job", job: b.job_id },
            }));
            traces.push(barTrace("High-frequency band", bands, BLOCK, { marker: { color: COLORS.band } }));
        }

        const runs = [];
        d.runs.forEach((r) => {
            const job = jobs[r.job_id] || {};
            const row = rowIndex[`job:${r.job_id}`];
            if (!row) return;
            runs.push({
                row, start: r.start, end: r.end, status: r.status,
                hover: `<b>${escapeHtml(job.label || r.job_id)}</b> (actual, ${escapeHtml(r.trigger)})<br>${escapeHtml(r.start)} → ${escapeHtml(r.end)}<br>Duration: ${escapeHtml(fmtDur(r.duration_sec))} · ${escapeHtml(r.status)}`,
                custom: { kind: "job", job: r.job_id },
            });
        });
        traces.push(barTrace("Actual run", runs, RUN, {
            marker: { color: runs.map((r) => (r.status === "error" ? COLORS.failed : COLORS.actual)) },
        }));

        const warnX = [], warnY = [], warnT = [];
        Object.entries(problemConsumers).forEach(([key, deps]) => {
            const [jobId, start] = key.split("|");
            const block = (blocksByJob[jobId] || []).find((b) => b.start === start);
            if (!block) return;
            warnX.push(start);
            warnY.push(blockMid(rowIndex[`job:${block.job_id}`]));
            warnT.push(deps.map((dep) => escapeHtml(depMessage(dep, jobs))).join("<br>"));
        });
        traces.push({
            type: "scatter", mode: "text", name: "Dependency warning", x: warnX, y: warnY, text: warnX.map(() => "⚠"),
            textposition: "middle left", textfont: { color: COLORS.violation, size: 18 }, hovertext: warnT,
            hovertemplate: "%{hovertext}<extra></extra>", showlegend: false,
        });

        state.fig = { rowIndex, blocksByJob, jobs, arrowIndex: traces.length };
        const arrows = buildArrows();
        ARROW_CLASSES.forEach((cls) => {
            traces.push({
                type: "scatter", mode: "lines", name: `Data hand-off (${cls})`, x: arrows[cls].x, y: arrows[cls].y,
                line: { color: COLORS[cls], width: ARROW_WIDTH[cls] }, hoverinfo: "skip", showlegend: false,
            });
        });
        ARROW_CLASSES.forEach((cls) => {
            traces.push({
                type: "scatter", mode: "markers", name: `Data hand-off end (${cls})`, x: arrows[cls].hx, y: arrows[cls].hy,
                marker: { color: COLORS[cls], size: 11, symbol: arrows[cls].hs }, hovertext: arrows[cls].ht,
                hovertemplate: "%{hovertext}<extra></extra>", showlegend: false,
            });
        });
        return { traces, shapes: buildShapes(rowIndex) };
    }

    function visibleRange() {
        const xa = chartEl._fullLayout && chartEl._fullLayout.xaxis;
        if (xa && xa.range) return [xa.r2l(xa.range[0]), xa.r2l(xa.range[1])];
        return viewRange().map(toMs);
    }

    function pxPerMs(lo, hi) {
        const xa = chartEl._fullLayout && chartEl._fullLayout.xaxis;
        const width = xa ? xa._length : Math.max(chartEl.clientWidth - labelPx() - RIGHT_PX, 200);
        return width / Math.max(hi - lo, 1);
    }

    function routeArrow(out, px, py, cx, cy, scaleX) {
        const v = cy >= py ? 1 : -1;
        const sx = cx >= px ? 1 : -1;
        const rx = Math.min(CORNER_PX / scaleX, Math.abs(cx - px) / 2);
        const ry = Math.min(CORNER_PX / ROW_PX, Math.abs(cy - py) / 2);
        out.x.push(fromMs(px));
        out.y.push(py);
        for (let i = 0; i <= 6; i++) {
            const phi = (Math.PI / 2) * (i / 6);
            out.x.push(fromMs(px + sx * rx * (1 - Math.cos(phi))));
            out.y.push(cy - v * ry + v * ry * Math.sin(phi));
        }
        out.x.push(fromMs(cx), null);
        out.y.push(cy, null);
        out.hx.push(fromMs(cx));
        out.hy.push(cy);
        out.hs.push(sx > 0 ? "triangle-right" : "triangle-left");
    }

    function buildArrows() {
        const { rowIndex, blocksByJob, jobs } = state.fig;
        const [lo, hi] = visibleRange();
        const scaleX = pxPerMs(lo, hi);
        const showAll = hi - lo <= ALL_ARROWS_MAX_MS;
        const out = {};
        ARROW_CLASSES.forEach((cls) => { out[cls] = { x: [], y: [], hx: [], hy: [], hs: [], ht: [] }; });
        state.data.dependencies.forEach((dep) => {
            const problem = problemOf(dep);
            const selected = state.selected && (dep.from === state.selected || dep.to === state.selected);
            if (problem === "ok" && !selected && !showAll) return;
            let cls = problem;
            if (state.selected) cls = dep.to === state.selected ? "parent" : (dep.from === state.selected ? "child" : "ok");
            const fromNext = dep.backwards && dep.producer_next_start;
            const pStart = fromNext ? dep.producer_next_start : dep.producer_start;
            if (!pStart) return;
            const pEnd = fromNext ? dep.producer_next_end : dep.producer_end;
            const cMs = toMs(dep.consumer_start), pMs = toMs(pEnd || pStart);
            if (Math.max(cMs, pMs) < lo || Math.min(cMs, pMs) > hi) return;
            const pRow = rowIndex[`job:${dep.from}`], cRow = rowIndex[`job:${dep.to}`];
            const pBlock = (blocksByJob[dep.from] || []).find((b) => b.start === pStart);
            const cBlock = (blocksByJob[dep.to] || []).find((b) => b.start === dep.consumer_start);
            if (!pRow || !cRow || !pBlock || !cBlock) return;
            const below = cRow.top >= pRow.top;
            const py = pRow.top + (below ? BLOCK.offset + BLOCK.width : BLOCK.offset) * pRow.h;
            routeArrow(out[cls], pMs, py, cMs, blockMid(cRow), scaleX);
            out[cls].ht.push(escapeHtml(depMessage(dep, jobs)));
        });
        return out;
    }

    function buildShapes(rowIndex) {
        const d = state.data;
        const shapes = [];
        const startMs = toMs(d.window.start), endMs = toMs(d.window.end), nowMs = toMs(d.window.now);
        state.rows.forEach((r) => {
            if (r.top > 0) shapes.push({ type: "line", xref: "paper", yref: "y", x0: 0, x1: 1, y0: r.top, y1: r.top, line: { color: COLORS.rowLine, width: 1 }, layer: "below" });
        });
        state.separators.forEach((y) => {
            shapes.push({ type: "line", xref: "paper", yref: "y", x0: 0, x1: 1, y0: y, y1: y, line: { color: COLORS.day, width: 2 } });
        });
        for (let t = startMs; t <= endMs; t += 86400000) {
            shapes.push({ type: "line", xref: "x", yref: "paper", x0: fromMs(t), x1: fromMs(t), y0: 0, y1: 1, line: { color: COLORS.day, width: 1.5 } });
        }
        if (nowMs > startMs) {
            shapes.push({ type: "rect", xref: "x", yref: "paper", x0: d.window.start, x1: fromMs(Math.min(nowMs, endMs)), y0: 0, y1: 1, fillcolor: COLORS.past, line: { width: 0 }, layer: "below" });
        }
        if (nowMs >= startMs && nowMs <= endMs) {
            shapes.push({ type: "line", xref: "x", yref: "paper", x0: d.window.now, x1: d.window.now, y0: 0, y1: 1, line: { color: COLORS.now, width: 2, dash: "dot" } });
        }
        d.jobs.forEach((j) => {
            const row = rowIndex[`job:${j.id}`];
            if (!j.history_from || !row || toMs(j.history_from) <= startMs) return;
            shapes.push({ type: "rect", xref: "x", yref: "y", x0: d.window.start, x1: j.history_from, y0: row.top, y1: row.top + row.h, fillcolor: COLORS.noHistory, line: { width: 0 }, layer: "below" });
        });
        return shapes;
    }

    function viewRange() {
        const d = state.data;
        const startMs = toMs(d.window.start), endMs = toMs(d.window.end), nowMs = toMs(d.window.now);
        const anchor = nowMs >= startMs && nowMs <= endMs ? nowMs : startMs;
        if (state.view === "week") return [d.window.start, fromMs(startMs + WEEK_VIEW_MS)];
        if (state.view === "6h") return [fromMs(anchor - 3 * 3600000), fromMs(anchor + 3 * 3600000)];
        const dayStart = startMs + Math.floor((anchor - startMs) / 86400000) * 86400000;
        return [fromMs(dayStart), fromMs(dayStart + 86400000)];
    }

    let arrowTimer = null;
    function scheduleArrows() {
        clearTimeout(arrowTimer);
        arrowTimer = setTimeout(refreshArrows, ARROW_DEBOUNCE_MS);
    }

    function applyHeight(height) {
        chartEl.style.height = `${height}px`;
        const c = chartEl.querySelector(".plot-container");
        if (c) c.style.height = `${height}px`;
    }

    let eventsBound = false;
    let syncing = false;
    function syncRange(fromEl, toEl, ev) {
        if (syncing || !ev || !Object.keys(ev).some((k) => k.startsWith("xaxis"))) return false;
        const range = fromEl.layout.xaxis.range;
        if (!range || !toEl.layout) return true;
        syncing = true;
        Plotly.relayout(toEl, { "xaxis.range": range.slice() }).finally(() => { syncing = false; });
        return true;
    }

    function bindEvents() {
        if (eventsBound) return;
        eventsBound = true;
        chartEl.on("plotly_relayout", (ev) => {
            if (syncRange(chartEl, axisEl, ev)) scheduleArrows();
        });
        chartEl.on("plotly_afterplot", bindLabelClicks);
        axisEl.on("plotly_relayout", (ev) => {
            if (syncRange(axisEl, chartEl, ev)) scheduleArrows();
        });
        chartEl.on("plotly_click", (ev) => {
            const pt = ev.points && ev.points[0];
            const custom = pt && pt.customdata;
            if (!custom) return;
            if (custom.kind === "block") {
                const block = state.data.blocks[custom.idx];
                const list = occurrences(block.job_id);
                const t = toMs(block.start);
                let nearest = 0;
                list.forEach((o, i) => { if (Math.abs(toMs(o.start) - t) < Math.abs(toMs(list[nearest].start) - t)) nearest = i; });
                state.focus = { jobId: block.job_id, idx: nearest };
                showPanel(block.job_id, block);
            } else if (custom.kind === "job") {
                showPanel(custom.job, null);
            }
        });
    }

    function render() {
        const fig = buildFigure();
        const height = chartHeight();
        const units = totalUnits();
        const layout = {
            height,
            barmode: "overlay",
            dragmode: "pan",
            hovermode: "closest",
            paper_bgcolor: "rgba(0,0,0,0)",
            plot_bgcolor: "rgba(0,0,0,0)",
            font: { color: "#ccc", size: 13 },
            margin: { l: labelPx(), r: RIGHT_PX, t: MARGIN_T, b: MARGIN_B },
            xaxis: { type: "date", range: viewRange(), showgrid: true, gridcolor: COLORS.grid, showticklabels: false },
            yaxis: {
                automargin: false, showgrid: false, zeroline: false, fixedrange: true, tickfont: { size: 13 },
                tickvals: state.rows.map((r) => blockMid(r)), ticktext: state.rows.map((r) => escapeHtml(shortLabel(r.text))),
                range: [units, 0],
            },
            shapes: fig.shapes,
            showlegend: false,
            uirevision: `${state.start}|${state.view}`,
        };
        const config = { responsive: true, scrollZoom: true, displaylogo: false };
        Object.assign(state.fig, { traces: fig.traces, layout, config });
        Promise.all([
            Plotly.react(chartEl, fig.traces, layout, config),
            Plotly.react(axisEl, [], axisLayout(), Object.assign({}, config, { displayModeBar: false })),
        ]).then(() => {
            applyHeight(height);
            bindEvents();
            setStickyHeight();
            refreshArrows();
        });
    }

    function axisLayout() {
        return {
            title: { text: "Jobs in data-flow order: each job sits below the jobs it takes data from", x: 0.5, xanchor: "center", y: 0.97, yref: "container", yanchor: "top", font: { size: 16 } },
            height: AXIS_H,
            dragmode: "pan",
            paper_bgcolor: "rgba(0,0,0,0)",
            plot_bgcolor: "rgba(0,0,0,0)",
            font: { color: "#ccc", size: 13 },
            margin: { l: labelPx(), r: RIGHT_PX, t: 36, b: 44 },
            xaxis: {
                type: "date", range: viewRange(), showgrid: true, gridcolor: COLORS.grid, tickfont: { size: 13 },
                tickformatstops: [
                    { dtickrange: [null, 86400000], value: "%H:%M\n%a %d %b" },
                    { dtickrange: [86400000, null], value: "%a %d %b" },
                ],
            },
            yaxis: { visible: false, fixedrange: true, range: [0, 1] },
            showlegend: false,
            uirevision: `${state.start}|${state.view}`,
        };
    }

    function bindLabelClicks() {
        const byMid = new Map(state.rows.map((r) => [blockMid(r), r]));
        chartEl.querySelectorAll(".ytick").forEach((tick) => {
            const row = tick.__data__ && byMid.get(tick.__data__.x);
            const text = tick.querySelector("text");
            if (!row || !text) return;
            text.classList.add("jst-row-label");
            text.onclick = () => focusJob(row.job);
        });
    }

    function occurrences(jobId) {
        const nowMs = toMs(state.data.window.now);
        const actual = state.data.runs.filter((r) => r.job_id === jobId)
            .map((r) => ({ start: r.start, end: r.end, kind: `actual, ${r.status}` }));
        const planned = state.data.blocks.filter((b) => b.job_id === jobId && toMs(b.start) > nowMs)
            .map((b) => ({ start: b.start, end: b.end, kind: "planned" }));
        return actual.concat(planned).sort((a, b) => toMs(a.start) - toMs(b.start));
    }

    function focusRun(jobId, idx) {
        const list = occurrences(jobId);
        if (!list.length) return;
        const i = Math.max(0, Math.min(idx, list.length - 1));
        state.focus = { jobId, idx: i };
        const occ = list[i];
        const [lo, hi] = visibleRange();
        const span = hi - lo > 86400000 ? FOCUS_SPAN_MS : hi - lo;
        const mid = (toMs(occ.start) + toMs(occ.end)) / 2;
        Plotly.relayout(chartEl, { "xaxis.range": [fromMs(mid - span / 2), fromMs(mid + span / 2)] });
    }

    function focusJob(jobId) {
        const list = occurrences(jobId);
        const nowMs = toMs(state.data.window.now);
        let last = -1;
        list.forEach((o, i) => { if (o.kind !== "planned" && toMs(o.start) <= nowMs) last = i; });
        if (last < 0) last = list.findIndex((o) => o.kind === "planned");
        state.focus = { jobId, idx: Math.max(last, 0) };
        showPanel(jobId, null);
        if (list.length) focusRun(jobId, state.focus.idx);
    }

    function addRunNav(content, jobId) {
        const list = occurrences(jobId);
        const nav = document.createElement("div");
        nav.className = "jst-run-nav";
        if (!list.length) {
            nav.textContent = "No runs in the loaded weeks.";
            content.appendChild(nav);
            return;
        }
        if (!state.focus || state.focus.jobId !== jobId) state.focus = { jobId, idx: list.length - 1 };
        const i = Math.min(state.focus.idx, list.length - 1);
        const occ = list[i];
        const step = (delta) => {
            focusRun(jobId, i + delta);
            showPanel(jobId, null);
        };
        const prev = document.createElement("button");
        prev.type = "button";
        prev.className = "btn btn-sm btn-outline-secondary";
        prev.textContent = "◀ Previous run";
        prev.disabled = i === 0;
        prev.addEventListener("click", () => step(-1));
        const next = document.createElement("button");
        next.type = "button";
        next.className = "btn btn-sm btn-outline-secondary";
        next.textContent = "Next run ▶";
        next.disabled = i === list.length - 1;
        next.addEventListener("click", () => step(1));
        const label = document.createElement("span");
        label.className = "jst-run-nav-label";
        label.textContent = `Run ${i + 1} of ${list.length} (${occ.kind}): ${hm(occ.start)} → ${hm(occ.end)}`;
        nav.append(prev, label, next);
        content.appendChild(nav);
    }

    function setStickyHeight() {
        document.documentElement.style.setProperty("--jst-sticky-h", `${stickyEl.offsetHeight}px`);
    }

    function refreshArrows() {
        if (!state.fig || !state.fig.traces || !chartEl.data) return;
        const arrows = buildArrows();
        const { traces, layout, config, arrowIndex } = state.fig;
        ARROW_CLASSES.forEach((cls, i) => {
            Object.assign(traces[arrowIndex + i], { x: arrows[cls].x, y: arrows[cls].y });
            const head = traces[arrowIndex + ARROW_CLASSES.length + i];
            Object.assign(head, { x: arrows[cls].hx, y: arrows[cls].hy, hovertext: arrows[cls].ht });
            head.marker = Object.assign({}, head.marker, { symbol: arrows[cls].hs });
        });
        layout.datarevision = (layout.datarevision || 0) + 1;
        Plotly.react(chartEl, traces, layout, config);
    }

    function addRow(container, key, value) {
        const row = document.createElement("div");
        row.className = "jst-pnl-row";
        const k = document.createElement("span");
        k.className = "jst-pnl-key";
        k.textContent = key;
        const v = document.createElement("span");
        v.className = "jst-pnl-val";
        v.textContent = value;
        row.append(k, v);
        container.appendChild(row);
    }

    function showPanel(jobId, block) {
        const jobs = jobsById();
        const job = jobs[jobId];
        if (!job) return;
        state.selected = jobId;
        const panel = document.getElementById("jstPanel");
        const content = document.getElementById("jstPanelContent");
        content.replaceChildren();
        const title = document.createElement("div");
        title.className = "jst-pnl-title";
        title.textContent = job.label;
        content.appendChild(title);
        addRunNav(content, jobId);
        addRow(content, "Status", `${job.running ? "running" : job.status_reason}`);
        addRow(content, "Frequency", job.frequency || "unknown");
        addRow(content, "Row", job.row === "scheduled" ? "Scheduled jobs" : `High-frequency (up to ${job.max_fires_per_day} runs a day)`);
        if (block) {
            addRow(content, "Scheduled start", block.start);
            addRow(content, "Expected end", block.end);
        }
        addRow(content, "Latest run time", fmtDur(job.planned_duration_sec));
        addRow(content, "Average run time", fmtDur(job.avg_duration_sec));
        addRow(content, "Recent longest run", fmtDur(job.recent_max_sec));
        const runs = state.data.runs.filter((r) => r.job_id === jobId);
        if (runs.length) {
            const last = runs[0];
            addRow(content, "Latest run in view", `${last.start} → ${last.end} (${last.status})`);
        }
        addRow(content, "Next run", job.next_run ? `${job.next_run} → ${job.next_run_end || "end unknown"} (planned)` : "not scheduled");
        if (job.history_from) addRow(content, "History from", job.history_from);
        addRow(content, "Upstream", job.upstream.length ? job.upstream.join(", ") : "none");
        addRow(content, "Downstream", job.downstream.length ? job.downstream.join(", ") : "none");
        const issues = state.data.dependencies.filter((dep) => (dep.to === jobId || dep.from === jobId) && problemOf(dep) !== "ok");
        const seen = new Set();
        issues.forEach((dep) => {
            const msg = depMessage(dep, jobs);
            if (seen.has(msg)) return;
            seen.add(msg);
            const p = document.createElement("p");
            p.className = `jst-pnl-issue jst-pnl-${problemOf(dep)}`;
            p.textContent = `⚠ ${msg}`;
            content.appendChild(p);
        });
        if (job.settings_anchor) {
            const a = document.createElement("a");
            a.className = "btn btn-sm btn-outline-info mt-2";
            a.href = `/settings#${encodeURIComponent(job.settings_anchor)}`;
            a.target = "_blank";
            a.rel = "noopener";
            a.textContent = "Open in Settings";
            content.appendChild(a);
        }
        panel.classList.remove("d-none");
        refreshArrows();
    }

    function closePanel() {
        state.selected = null;
        document.getElementById("jstPanel").classList.add("d-none");
        refreshArrows();
    }

    function weekKey(start) {
        return start || "";
    }

    function proposalOverrides() {
        return state.proposal ? JSON.stringify(Object.fromEntries(state.proposal.moves.map((m) => [m.job_id, m.to]))) : null;
    }

    async function fetchWeek(start) {
        const params = new URLSearchParams({ days: "7" });
        if (start) params.set("start", start);
        const overrides = proposalOverrides();
        if (overrides) params.set("overrides", overrides);
        const resp = await fetch(`/api/workflow-monitor/timeline?${params}`);
        const data = await resp.json();
        if (data.status !== "success") throw new Error("Request failed.");
        return data;
    }

    function getWeek(start, force) {
        if (state.proposal) return fetchWeek(start);
        const key = weekKey(start);
        const hit = cache.get(key);
        if (force || !hit || Date.now() - hit.at > CACHE_TTL_MS) {
            const entry = { at: Date.now(), pending: fetchWeek(start) };
            cache.set(key, entry);
            entry.pending.then((data) => cache.set(data.window.start.slice(0, 10), entry)).catch(() => cache.delete(key));
            return entry.pending;
        }
        return hit.pending;
    }

    function shiftDate(date, days) {
        return fromMs(toMs(`${date} 00:00:00`) + days * 86400000).slice(0, 10);
    }

    async function load(force) {
        setStatus("Loading…");
        try {
            const data = await getWeek(state.start, force);
            state.data = data;
            state.start = data.window.start.slice(0, 10);
            document.getElementById("jstTz").textContent = data.timezone;
            const problems = data.dependencies.filter((dep) => problemOf(dep) === "violation").length;
            const shown = state.proposal ? "proposed start times" : "configured start times";
            setStatus(`Week of ${state.start} with the ${shown}: ${data.jobs.length} jobs, ${problems} dependency problem(s) in view.`);
            render();
            if (!state.proposal) [-7, 7].forEach((days) => getWeek(shiftDate(state.start, days), false).catch(() => {}));
        } catch (e) {
            setStatus("Failed to load the Job Scheduling Timeline.");
        }
    }

    function shiftWeek(days) {
        state.start = shiftDate(state.start, days);
        load(false);
    }

    document.querySelectorAll("[data-jst-view]").forEach((btn) => {
        btn.addEventListener("click", () => {
            state.view = btn.dataset.jstView;
            if (state.data) Plotly.relayout(chartEl, { "xaxis.range": viewRange() });
        });
    });
    document.getElementById("jstPrev").addEventListener("click", () => shiftWeek(-7));
    document.getElementById("jstNext").addEventListener("click", () => shiftWeek(7));
    document.getElementById("jstNow").addEventListener("click", () => { state.start = null; load(false); });
    document.getElementById("jstRefresh").addEventListener("click", () => load(true));

    const proposalEl = document.getElementById("jstProposal");
    const proposalResult = document.getElementById("jstProposalResult");

    function closeProposal() {
        state.proposal = null;
        proposalEl.classList.add("d-none");
        load(false);
    }

    async function showProposal() {
        setStatus("Working out new start times…");
        let proposal;
        try {
            proposal = await wfFetchProposal();
        } catch (e) {
            setStatus("Failed to work out new start times.");
            return;
        }
        state.proposal = proposal;
        wfRenderProposal(document.getElementById("jstProposalBody"), proposal);
        document.getElementById("jstProposalYes").classList.toggle("d-none", !proposal.moves.length);
        document.getElementById("jstProposalNo").textContent = proposal.moves.length ? "No" : "Close";
        proposalResult.replaceChildren();
        proposalEl.classList.remove("d-none");
        load(true);
    }

    function settingsLink(times) {
        const pairs = Object.entries(times).map(([id, value]) => `${id}=${value}`).join(",");
        const a = document.createElement("a");
        a.href = `/settings?${new URLSearchParams({ [WF_SCHEDULE_QUERY]: pairs })}#workflow-monitor-card`;
        a.target = "_blank";
        a.rel = "noopener";
        a.className = "btn btn-sm btn-primary";
        a.textContent = "Open Settings with these times";
        return a;
    }

    function acceptProposal() {
        const times = wfProposalTimes(state.proposal);
        document.getElementById("jstProposalYes").classList.add("d-none");
        document.getElementById("jstProposalNo").textContent = "Close";
        proposalResult.textContent = "Sending the times to Settings…";
        const channel = "BroadcastChannel" in window ? new BroadcastChannel(WF_SCHEDULE_CHANNEL) : null;
        const id = `${Date.now()}-${Math.random()}`;
        let answered = false;
        const fallback = () => {
            if (answered) return;
            answered = true;
            if (channel) channel.close();
            proposalResult.replaceChildren(document.createTextNode("No open Settings page took the times. "), settingsLink(times));
        };
        if (!channel) return fallback();
        channel.onmessage = (event) => {
            const msg = event.data || {};
            if (msg.type !== "applied" || msg.id !== id || answered) return;
            answered = true;
            channel.close();
            proposalResult.textContent = `${msg.count} start time(s) filled in on the open Settings page. Press Save there to keep them.`;
        };
        channel.postMessage({ type: "apply", id, times });
        setTimeout(fallback, PROPOSAL_ACK_MS);
    }

    document.getElementById("jstResolve").addEventListener("click", showProposal);
    document.getElementById("jstProposalYes").addEventListener("click", acceptProposal);
    document.getElementById("jstProposalNo").addEventListener("click", closeProposal);
    document.getElementById("jstPanelClose").addEventListener("click", closePanel);
    document.getElementById("jstHideFrequent").addEventListener("change", (e) => {
        state.hideFrequent = e.target.checked;
        if (state.data) render();
    });
    let resizeTimer = null;
    window.addEventListener("resize", () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => { if (state.data) render(); }, ARROW_DEBOUNCE_MS);
    });

    load(false);
})();
