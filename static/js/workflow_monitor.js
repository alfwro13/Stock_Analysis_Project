let _workflowLoaded = false;
let _workflowRenderSeq = 0;

if (window.mermaid) {
    // Mermaid's "dark" theme puts a drop shadow on every box, which slows zooming on a graph this large.
    // Mermaid defaults to 500 edges / 50000 characters, which the job graph outgrows; both can only be set here.
    mermaid.initialize({ startOnLoad: false, theme: "classic-dark", securityLevel: "loose", layout: "dagre", maxEdges: 20000, maxTextSize: 2000000, flowchart: { useMaxWidth: false, wrappingWidth: 200, curve: "basis" } });
}

function _wfSanitizeLabel(text) {
    return String(text).replace(/"/g, "'").replace(/[\[\]]/g, "")
        .replace(/#/g, "#35;").replace(/&/g, "#38;").replace(/</g, "#60;").replace(/>/g, "#62;");
}

function _wfBuildMermaid(nodes, edges) {
    const lines = ["graph LR"];
    nodes.forEach(n => {
        lines.push(`  ${n.id}["${_wfSanitizeLabel(n.label)}"]:::${n.status}`);
    });
    new Set(edges.map(e => `  ${e.from} --> ${e.to}`)).forEach(line => lines.push(line));
    lines.push("classDef green fill:#1b5e20,stroke:#43a047,color:#e8f5e9;");
    lines.push("classDef amber fill:#8a6d00,stroke:#ffb300,color:#fff8e1;");
    lines.push("classDef red fill:#7f1d1d,stroke:#ef5350,color:#ffebee;");
    lines.push("classDef disabled fill:#2a2a2a,stroke:#555,color:#888;");
    lines.push("classDef external fill:#004d54,stroke:#00bcd4,color:#b2ebf2;");
    lines.push("classDef manual fill:#4a148c,stroke:#ab47bc,color:#f3e5f5;");
    return lines.join("\n");
}

function _wfRenderConflicts(conflicts) {
    const container = document.getElementById("workflow-conflicts");
    if (!conflicts.length) {
        container.innerHTML = '<p class="text-muted text-sm">No conflicts detected.</p>';
        return;
    }
    const order = { critical: 0, warning: 1, info: 2 };
    conflicts.sort((a, b) => (order[a.severity] ?? 9) - (order[b.severity] ?? 9));
    container.innerHTML = conflicts.map(c => `
        <div class="wf-conflict wf-conflict-${escapeHtml(c.severity)}">
            <span class="wf-conflict-type">${escapeHtml(String(c.type).replace(/_/g, " "))}</span>
            <span class="wf-conflict-msg">${escapeHtml(c.message)}</span>
        </div>`).join("");
}

async function loadWorkflowMonitor() {
    const container = document.getElementById("workflow-graph-container");
    if (container) container.innerHTML = '<p class="text-muted text-sm">Loading workflow graph…</p>';
    try {
        const resp = await fetch("/api/workflow-monitor/status");
        const data = await resp.json();
        if (data.status !== "success") throw new Error(data.message || "request failed");

        _wfRenderConflicts(data.conflicts || []);

        if (!container) { _workflowLoaded = true; return; }

        if (!window.mermaid) {
            container.innerHTML = '<p class="text-red text-sm">Mermaid library failed to load — reload the page.</p>';
            return;
        }
        const def = _wfBuildMermaid(data.nodes || [], data.edges || []);
        const { svg } = await mermaid.render(`wfGraph${++_workflowRenderSeq}`, def);
        container.innerHTML = svg;
        _workflowLoaded = true;
    } catch (e) {
        if (container) container.innerHTML = `<p class="text-red text-sm">Failed to load workflow graph: ${escapeHtml(e.message)}</p>`;
    }
}

const WF_SCHEDULE_CHANNEL = "schedule-proposal";
const WF_SCHEDULE_QUERY = "schedule_times";
const _WF_TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;

function _wfEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
}

function _wfConflictList(parent, title, conflicts, withReason) {
    if (!conflicts.length) return;
    parent.appendChild(_wfEl("h3", "wf-proposal-heading", title));
    conflicts.forEach(c => {
        const row = _wfEl("div", `wf-conflict wf-conflict-${c.severity}`);
        row.appendChild(_wfEl("span", "wf-conflict-type", String(c.type).replace(/_/g, " ")));
        row.appendChild(_wfEl("span", "wf-conflict-msg", withReason && c.reason ? `${c.message} ${c.reason}` : c.message));
        parent.appendChild(row);
    });
}

function wfRenderProposal(container, proposal) {
    container.replaceChildren();
    if (proposal.moves.length) {
        container.appendChild(_wfEl("h3", "wf-proposal-heading", "Proposed start times"));
        const list = _wfEl("ul", "wf-proposal-moves");
        proposal.moves.forEach(m => list.appendChild(_wfEl("li", "", `${m.label} moves from ${m.from} to ${m.to}.`)));
        container.appendChild(list);
    } else {
        container.appendChild(_wfEl("p", "text-muted text-sm", "No change of start time clears a conflict."));
    }
    _wfConflictList(container, "Cleared", proposal.resolved, false);
    _wfConflictList(container, "Not resolved", proposal.remaining, true);
    _wfConflictList(container, "New with these times", proposal.introduced, false);
    if (proposal.moves.length) container.appendChild(_wfEl("p", "wf-proposal-question", "Do you accept these times?"));
}

function wfProposalTimes(proposal) {
    return Object.fromEntries(proposal.moves.map(m => [m.input_id, m.to]));
}

async function wfFetchProposal() {
    const resp = await fetch("/api/workflow-monitor/resolve");
    const data = await resp.json();
    if (data.status !== "success") throw new Error("request failed");
    return data;
}

function wfApplyScheduleTimes(times) {
    let applied = 0;
    Object.entries(times).forEach(([id, value]) => {
        const el = document.getElementById(id);
        if (!el || el.type !== "time" || !_WF_TIME_RE.test(value)) return;
        el.value = value;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        applied += 1;
    });
    return applied;
}

function _wfAppliedStatus(count) {
    const status = document.getElementById("workflow-resolve-status");
    if (!status) return;
    status.textContent = count
        ? `${count} start time(s) filled in from the conflict proposal. Press Save to keep them.`
        : "No start time could be filled in; reload Settings and try again.";
}

async function resolveWorkflowConflicts() {
    const status = document.getElementById("workflow-resolve-status");
    status.textContent = "Working out new start times…";
    let proposal;
    try {
        proposal = await wfFetchProposal();
    } catch (e) {
        status.textContent = "Failed to work out new start times.";
        return;
    }
    status.textContent = "";
    wfRenderProposal(document.getElementById("wfResolveBody"), proposal);
    const yes = document.getElementById("wfResolveYes");
    yes.classList.toggle("d-none", !proposal.moves.length);
    document.getElementById("wfResolveNo").textContent = proposal.moves.length ? "No" : "Close";
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById("wfResolveModal"));
    yes.onclick = () => {
        _wfAppliedStatus(wfApplyScheduleTimes(wfProposalTimes(proposal)));
        modal.hide();
    };
    modal.show();
}

function _wfScheduleHandoff() {
    const query = new URLSearchParams(window.location.search);
    if (!query.has(WF_SCHEDULE_QUERY)) return null;
    const times = {};
    query.get(WF_SCHEDULE_QUERY).split(",").forEach(pair => {
        const [id, value] = pair.split("=");
        if (id && value) times[id] = value;
    });
    query.delete(WF_SCHEDULE_QUERY);
    const rest = query.toString();
    history.replaceState(null, "", window.location.pathname + (rest ? `?${rest}` : "") + window.location.hash);
    return times;
}

document.addEventListener("DOMContentLoaded", () => {
    const card = document.getElementById("workflow-monitor-card");
    if (!card) return;
    card.addEventListener("toggle", () => {
        if (card.open && !_workflowLoaded) loadWorkflowMonitor();
    });
    const handoff = _wfScheduleHandoff();
    if (handoff) {
        card.open = true;
        _wfAppliedStatus(wfApplyScheduleTimes(handoff));
    }
    if (!("BroadcastChannel" in window)) return;
    const channel = new BroadcastChannel(WF_SCHEDULE_CHANNEL);
    channel.onmessage = (event) => {
        const msg = event.data || {};
        if (msg.type !== "apply" || !msg.times || typeof msg.times !== "object") return;
        const count = wfApplyScheduleTimes(msg.times);
        card.open = true;
        _wfAppliedStatus(count);
        channel.postMessage({ type: "applied", id: msg.id, count });
    };
});
