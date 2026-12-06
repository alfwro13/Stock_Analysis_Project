let _workflowLoaded = false;
let _workflowRenderSeq = 0;

if (window.mermaid) {
    // Mermaid defaults to 500 edges / 50000 characters, which the job graph outgrows; both can only be set here.
    mermaid.initialize({ startOnLoad: false, theme: "dark", securityLevel: "loose", layout: "dagre", maxEdges: 20000, maxTextSize: 2000000, flowchart: { useMaxWidth: false, wrappingWidth: 200 } });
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

document.addEventListener("DOMContentLoaded", () => {
    const card = document.getElementById("workflow-monitor-card");
    if (!card) return;
    card.addEventListener("toggle", () => {
        if (card.open && !_workflowLoaded) loadWorkflowMonitor();
    });
});
