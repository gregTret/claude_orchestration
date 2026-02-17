// ── Maximize fix for Windows frameless window ────────────
if (window.electronAPI?.onMaximizeChange) {
  window.electronAPI.onMaximizeChange((isMaximized) => {
    document.body.classList.toggle("maximized", isMaximized);
  });
}

// ── State ─────────────────────────────────────────────────
const API = window.electronAPI?.backendUrl || "http://127.0.0.1:8765";
const WS_URL = window.electronAPI?.wsUrl || "ws://127.0.0.1:8765/ws";

let projects = [];
let activeProjectId = null;
let agents = {};  // agent_id -> { status, prompt, project_path, lines[], panelEl, sidebarEl }
let plans = {};   // plan_id -> plan object from backend
let activePlanId = null;
let snapshots = {};  // snapshot_id -> snapshot object from backend
let activeSnapshotId = null;
let activeAgentId = null;  // when set, show only this agent in main area
let contextMenuTarget = null;  // snapshot_id for right-click menu
let agentContextMenuTarget = null;  // agent_id for right-click menu
let continueAgentTarget = null;     // agent_id for continue modal
let ws = null;
let reconnectDelay = 1000;

// ── DOM refs ─────────────────────────────────────────────
const projectList = document.getElementById("project-list");
const projectSelect = document.getElementById("project-select");
const addProjectBtn = document.getElementById("add-project-btn");
const agentList = document.getElementById("agent-list");
const agentCount = document.getElementById("agent-count");
const agentPanels = document.getElementById("agent-panels");
const emptyState = document.getElementById("empty-state");
const promptInput = document.getElementById("prompt-input");
const runBtn = document.getElementById("run-btn");
const wsDot = document.getElementById("ws-dot");
const wsLabel = document.getElementById("ws-label");
const planListEl = document.getElementById("plan-list");
const planDetail = document.getElementById("plan-detail");
const addPlanBtn = document.getElementById("add-plan-btn");

const snapshotDetail = document.getElementById("snapshot-detail");
const snapshotListEl = document.getElementById("snapshot-list");
const addSnapshotBtn = document.getElementById("add-snapshot-btn");
const snapshotModal = document.getElementById("snapshot-modal");
const snapshotNameInput = document.getElementById("snapshot-name-input");
const snapshotFocusInput = document.getElementById("snapshot-focus-input");
const snapshotCreateBtn = document.getElementById("snapshot-create-btn");
const snapshotCancelBtn = document.getElementById("snapshot-cancel-btn");
const snapshotContextMenu = document.getElementById("snapshot-context-menu");
const agentContextMenu = document.getElementById("agent-context-menu");
const continueModal = document.getElementById("continue-modal");
const continuePromptInput = document.getElementById("continue-prompt-input");
const continueSendBtn = document.getElementById("continue-send-btn");
const continueCancelBtn = document.getElementById("continue-cancel-btn");

// Modal refs
const planModal = document.getElementById("plan-modal");
const planNameInput = document.getElementById("plan-name-input");
const planObjectiveInput = document.getElementById("plan-objective-input");
const planCreateBtn = document.getElementById("plan-create-btn");
const planCancelBtn = document.getElementById("plan-cancel-btn");
const taskModal = document.getElementById("task-modal");
const taskPromptInput = document.getElementById("task-prompt-input");
const taskRoleInput = document.getElementById("task-role-input");
const taskDepsList = document.getElementById("task-deps-list");
const taskCreateBtn = document.getElementById("task-create-btn");
const taskCancelBtn = document.getElementById("task-cancel-btn");

// ── Main View Controller ─────────────────────────────────
// Only one thing is visible at a time: a snapshot, a plan, a single agent, or the empty state.
function updateMainView() {
  // Hide everything first
  emptyState.style.display = "none";
  snapshotDetail.style.display = "none";
  planDetail.style.display = "none";
  agentPanels.style.display = "none";

  if (activeSnapshotId) {
    renderSnapshotDetail();
  } else if (activePlanId) {
    renderPlanDetail();
  } else if (activeAgentId && agents[activeAgentId]) {
    // Show only the selected agent's panel
    agentPanels.style.display = "block";
    for (const [id, agent] of Object.entries(agents)) {
      if (agent.panelEl) agent.panelEl.style.display = id === activeAgentId ? "" : "none";
    }
  } else {
    // Nothing selected — show empty state or agent overview for active project
    const projectAgents = Object.entries(agents).filter(
      ([, a]) => !activeProjectId || a.project_id === activeProjectId
    );
    const total = projectAgents.length;
    emptyState.style.display = total > 0 ? "none" : "flex";
    // Show agent panels for active project as default overview
    agentPanels.style.display = total > 0 ? "block" : "none";
    for (const [id, agent] of Object.entries(agents)) {
      if (agent.panelEl) {
        const visible = !activeProjectId || agent.project_id === activeProjectId;
        agent.panelEl.style.display = visible ? "" : "none";
      }
    }
  }
}

function clearActiveView() {
  activeSnapshotId = null;
  activePlanId = null;
  activeAgentId = null;
}

// ── Utilities ────────────────────────────────────────────
function esc(text) {
  const d = document.createElement("div");
  d.textContent = text;
  return d.innerHTML;
}

function extractAgentResult(outputBuffer) {
  if (!outputBuffer || !outputBuffer.length) return null;
  // 1. Look for result type
  for (let i = outputBuffer.length - 1; i >= 0; i--) {
    const line = outputBuffer[i];
    if (line && line.type === "result") {
      return typeof line.result === "string" ? line.result : JSON.stringify(line.result);
    }
  }
  // 2. Fallback: last assistant text
  for (let i = outputBuffer.length - 1; i >= 0; i--) {
    const line = outputBuffer[i];
    if (line && line.type === "assistant") {
      const texts = (line.message?.content || []).filter((b) => b.type === "text").map((b) => b.text);
      if (texts.length) return texts.join("\n");
    }
  }
  return null;
}

// Delegated click handler for "show more / show less" buttons in agent output.
// Inline onclick is blocked by CSP, so we use event delegation instead.
agentPanels.addEventListener("click", (e) => {
  const btn = e.target.closest(".out-expand-btn");
  if (!btn) return;
  const container = btn.closest(".out-expandable");
  if (!container) return;
  const preview = container.querySelector(".out-preview");
  const full = container.querySelector(".out-full");
  if (!preview || !full) return;
  const showing = full.style.display !== "none";
  preview.style.display = showing ? "inline" : "none";
  full.style.display = showing ? "none" : "inline";
  btn.textContent = showing ? "show more" : "show less";
});

function getAgentLabel(id) {
  const agent = agents[id];
  if (!agent) return id;
  const prompt = agent.prompt || "";
  // Plan task agents or enriched direct chats: extract the "Your task:" section
  const taskMatch = prompt.match(/## Your task:\n?([\s\S]*)/);
  if (taskMatch) return taskMatch[1].trim().split("\n")[0].slice(0, 80);
  // Planner agents
  if (prompt.includes("You are a planning agent")) return "Generating tasks...";
  // Snapshot builders
  if (prompt.includes("Explore the following project") || prompt.includes("codebase analyst producing a")) return "Building snapshot...";
  // Default: first line, truncated
  return prompt.split("\n")[0].slice(0, 80) || id;
}

async function api(path, opts = {}) {
  const res = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || res.statusText);
  }
  return res.json();
}

// ── Projects ─────────────────────────────────────────────
async function loadProjects() {
  try { projects = await api("/api/projects"); } catch { projects = []; }
  // Always restore last project on startup
  if (!activeProjectId) {
    try {
      const { last_project_id } = await api("/api/projects/last");
      if (last_project_id && projects.some((p) => p.id === last_project_id)) {
        activeProjectId = last_project_id;
      }
    } catch {}
    // If still no active project and there are projects, pick the first
    if (!activeProjectId && projects.length > 0) {
      activeProjectId = projects[0].id;
      api(`/api/projects/last/${activeProjectId}`, { method: "PUT" }).catch(() => {});
    }
  }
  renderProjects();
  updateRunBtn();
}

function setActiveProject(id) {
  activeProjectId = id;
  renderProjects();
  renderSnapshotSidebar();
  renderPlanSidebar();
  renderAgentSidebar();
  // If the currently viewed item belongs to a different project, clear selection
  if (activeAgentId && agents[activeAgentId] && agents[activeAgentId].project_id !== id) {
    activeAgentId = null;
  }
  if (activePlanId && plans[activePlanId] && plans[activePlanId].project_id !== id) {
    activePlanId = null;
  }
  updateMainView();
  updateRunBtn();
  if (id) {
    api(`/api/projects/last/${id}`, { method: "PUT" }).catch(() => {});
  }
}

function renderProjects() {
  projectList.innerHTML = "";
  projectSelect.innerHTML = '<option value="">No project selected</option>';

  projects.forEach((p) => {
    const div = document.createElement("div");
    div.className = "project-item" + (p.id === activeProjectId ? " active" : "");
    div.innerHTML = `
      <span class="name" title="${esc(p.path)}">${esc(p.name)}</span>
      <button class="delete-btn">&times;</button>
    `;
    div.querySelector(".name").addEventListener("click", () => setActiveProject(p.id));
    div.querySelector(".delete-btn").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`Delete project "${p.name}"?`)) return;
      await api(`/api/projects/${p.id}`, { method: "DELETE" });
      if (activeProjectId === p.id) activeProjectId = null;
      await loadProjects();
      updateRunBtn();
    });
    projectList.appendChild(div);

    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.name;
    if (p.id === activeProjectId) opt.selected = true;
    projectSelect.appendChild(opt);
  });
}

addProjectBtn.addEventListener("click", async () => {
  let dirPath = null;
  if (window.electronAPI?.selectDirectory) {
    dirPath = await window.electronAPI.selectDirectory();
  } else {
    dirPath = prompt("Enter project directory path:");
  }
  if (!dirPath) return;
  try {
    const p = await api("/api/projects", {
      method: "POST",
      body: JSON.stringify({ path: dirPath }),
    });
    setActiveProject(p.id);
    await loadProjects();
  } catch (err) {
    alert("Failed to add project: " + err.message);
  }
});

projectSelect.addEventListener("change", () => {
  setActiveProject(projectSelect.value || null);
});

// ── Agents ───────────────────────────────────────────────
function ensureAgent(id) {
  if (!agents[id]) {
    agents[id] = { status: "running", prompt: "", project_path: "", task_id: null, session_id: null, snapshot_ids: [], project_id: null, lines: [], panelEl: null, sidebarEl: null };
  }
  return agents[id];
}

function updateAgentCount() {
  const projectAgents = Object.values(agents).filter((a) => !activeProjectId || a.project_id === activeProjectId);
  const running = projectAgents.filter((a) => a.status === "running").length;
  const total = projectAgents.length;
  agentCount.textContent = total;
  agentCount.className = "count-badge" + (running > 0 ? " active" : "");
}

function renderSidebarAgent(id) {
  const agent = agents[id];
  const displayLabel = getAgentLabel(id);
  const visible = !activeProjectId || agent.project_id === activeProjectId;
  if (!agent.sidebarEl) {
    agent.sidebarEl = document.createElement("div");
    agent.sidebarEl.className = "agent-sidebar-item";
    agent.sidebarEl.innerHTML = `
      <span class="agent-dot running"></span>
      <span class="agent-label"></span>
      <span class="agent-snap-tags"></span>
    `;
    agent.sidebarEl.addEventListener("click", () => {
      clearActiveView();
      activeAgentId = id;
      renderSnapshotSidebar();
      renderPlanSidebar();
      renderAgentSidebar();
      updateMainView();
    });
    agent.sidebarEl.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      agentContextMenuTarget = id;
      const a = agents[id];
      if (!a) return;

      const isRunning = a.status === "running";
      const isDone = a.status === "done";
      const isError = a.status === "error";
      const isFinished = isDone || isError;
      const hasTaskId = !!a.task_id;
      const hasSession = !!a.session_id;

      const show = (action, visible) => {
        const el = agentContextMenu.querySelector(`[data-action="${action}"]`);
        if (el) el.style.display = visible ? "" : "none";
      };

      // Navigate
      show("go-to-task", hasTaskId);
      show("open-folder", true);
      // Copy
      show("copy-session-id", true);
      show("copy-prompt", true);
      show("copy-result", isDone);
      // Actions
      show("continue", isDone && hasSession);
      show("retry", isError);
      show("rerun", isFinished);
      show("create-plan", isDone && !hasTaskId);
      // Destructive
      show("kill", isRunning);
      show("remove", isFinished);

      // Hide dividers next to empty groups
      agentContextMenu.querySelectorAll(".context-menu-divider").forEach((div) => {
        const prev = div.previousElementSibling;
        const next = div.nextElementSibling;
        const prevHidden = !prev || prev.style.display === "none" || prev.classList.contains("context-menu-divider");
        const nextHidden = !next || next.style.display === "none" || next.classList.contains("context-menu-divider");
        div.style.display = (prevHidden || nextHidden) ? "none" : "";
      });

      agentContextMenu.style.display = "block";
      agentContextMenu.style.left = e.clientX + "px";
      agentContextMenu.style.top = e.clientY + "px";
    });
    agentList.prepend(agent.sidebarEl);
  }
  agent.sidebarEl.className = "agent-sidebar-item" + (id === activeAgentId ? " active" : "");
  agent.sidebarEl.style.display = visible ? "" : "none";
  const dot = agent.sidebarEl.querySelector(".agent-dot");
  dot.className = `agent-dot ${agent.status}`;
  const labelEl = agent.sidebarEl.querySelector(".agent-label");
  labelEl.textContent = displayLabel;
  labelEl.title = displayLabel;
  const tagsEl = agent.sidebarEl.querySelector(".agent-snap-tags");
  if (tagsEl) {
    const ids = agent.snapshot_ids || [];
    tagsEl.innerHTML = ids.map((sid) => {
      const snap = snapshots[sid];
      return snap ? `<span class="agent-snap-tag" title="${esc(snap.name)}">${esc(snap.name)}</span>` : "";
    }).join("");
  }
}

function renderAgentSidebar() {
  for (const [id, agent] of Object.entries(agents)) {
    if (agent.sidebarEl) {
      const visible = !activeProjectId || agent.project_id === activeProjectId;
      agent.sidebarEl.className = "agent-sidebar-item" + (id === activeAgentId ? " active" : "");
      agent.sidebarEl.style.display = visible ? "" : "none";
    }
  }
}

function renderAgentPanel(id) {
  const agent = agents[id];
  const displayLabel = getAgentLabel(id);
  const isFinished = agent.status !== "running";
  const belongsToProject = !activeProjectId || agent.project_id === activeProjectId;

  if (!agent.panelEl) {
    const collapsed = isFinished;
    agent.panelEl = document.createElement("div");
    agent.panelEl.className = "agent-panel";
    const snapTagsHtml = (agent.snapshot_ids || []).map((sid) => {
      const snap = snapshots[sid];
      return snap ? `<span class="agent-snap-tag" title="${esc(snap.name)}">${esc(snap.name)}</span>` : "";
    }).join("");
    agent.panelEl.innerHTML = `
      <div class="agent-panel-header">
        <span class="agent-panel-toggle">${collapsed ? "\u25B6" : "\u25BC"}</span>
        <span class="agent-badge ${agent.status}">${agent.status}</span>
        <span class="agent-panel-label"></span>
        <span class="agent-panel-snap-tags">${snapTagsHtml}</span>
        <div class="agent-panel-actions">
          <button class="kill-btn">Kill</button>
          <button class="retry-btn" style="display:none">Retry</button>
          <button class="remove-btn" style="display:none">Remove</button>
        </div>
      </div>
      <div class="agent-output ${collapsed ? "collapsed" : ""}"></div>
    `;
    agent.panelEl.querySelector(".agent-panel-toggle").addEventListener("click", (e) => {
      e.stopPropagation();
      const output = agent.panelEl.querySelector(".agent-output");
      const toggle = agent.panelEl.querySelector(".agent-panel-toggle");
      output.classList.toggle("collapsed");
      toggle.textContent = output.classList.contains("collapsed") ? "\u25B6" : "\u25BC";
      agent.panelEl.dataset.userToggled = "true";
    });
    agent.panelEl.querySelector(".kill-btn").addEventListener("click", () => killAgent(id));
    agent.panelEl.querySelector(".retry-btn").addEventListener("click", () => retryAgent(id));
    agent.panelEl.querySelector(".remove-btn").addEventListener("click", () => removeAgent(id));
    agentPanels.prepend(agent.panelEl);
  }

  agent.panelEl.querySelector(".agent-panel-label").textContent = displayLabel;
  const badge = agent.panelEl.querySelector(".agent-badge");
  badge.className = `agent-badge ${agent.status}`;
  badge.textContent = agent.status;

  // Auto-collapse when agent finishes (unless user manually toggled)
  if (isFinished && !agent.panelEl.dataset.userToggled) {
    const output = agent.panelEl.querySelector(".agent-output");
    const toggle = agent.panelEl.querySelector(".agent-panel-toggle");
    if (!output.classList.contains("collapsed")) {
      output.classList.add("collapsed");
      toggle.textContent = "\u25B6";
    }
  }

  const killBtn = agent.panelEl.querySelector(".kill-btn");
  const retryBtn = agent.panelEl.querySelector(".retry-btn");
  const removeBtn = agent.panelEl.querySelector(".remove-btn");
  killBtn.style.display = agent.status === "running" ? "" : "none";
  retryBtn.style.display = agent.status === "error" ? "" : "none";
  removeBtn.style.display = agent.status !== "running" ? "" : "none";

  // Hide panel if agent doesn't belong to active project
  agent.panelEl.style.display = belongsToProject ? "" : "none";

  updateAgentCount();
}

function appendOutput(id, html) {
  const agent = agents[id];
  if (!agent?.panelEl) return;
  const out = agent.panelEl.querySelector(".agent-output");
  const isCollapsed = out.classList.contains("collapsed");
  const atBottom = !isCollapsed && out.scrollHeight - out.clientHeight <= out.scrollTop + 40;

  const line = document.createElement("div");
  line.className = "out-line";
  line.innerHTML = html;
  out.appendChild(line);

  while (out.children.length > 1000) out.removeChild(out.firstChild);
  if (atBottom && !isCollapsed) out.scrollTop = out.scrollHeight;
}

function formatLine(parsed) {
  if (!parsed || !parsed.type) {
    return `<span class="out-raw">${esc(JSON.stringify(parsed))}</span>`;
  }
  switch (parsed.type) {
    case "system":
      if (parsed.subtype === "init") {
        return `<span class="out-system">session ${esc(parsed.session_id || "")}</span>`;
      }
      return null;

    case "assistant": {
      const texts = (parsed.message?.content || [])
        .filter((b) => b.type === "text")
        .map((b) => b.text)
        .join("");
      if (!texts) return null;
      return `<span class="out-text">${esc(texts)}</span>`;
    }

    case "tool_use": {
      const name = parsed.name || "unknown";
      const cmd = parsed.input?.command;
      const filePath = parsed.input?.file_path || parsed.input?.path || parsed.input?.pattern || "";
      if (cmd) {
        return `<span class="out-tool"><span class="out-tool-name">${esc(name)}</span> <span class="out-tool-cmd">$ ${esc(cmd)}</span></span>`;
      }
      if (filePath) {
        return `<span class="out-tool"><span class="out-tool-name">${esc(name)}</span> <span class="out-tool-path">${esc(filePath)}</span></span>`;
      }
      return `<span class="out-tool"><span class="out-tool-name">${esc(name)}</span></span>`;
    }

    case "tool_result": {
      const text = typeof parsed.output === "string" ? parsed.output : JSON.stringify(parsed.output || "");
      if (!text || text === '""') return null;
      if (text.length <= 200) {
        return `<span class="out-tool-result">${esc(text)}</span>`;
      }
      const preview = text.slice(0, 200);
      return `<span class="out-tool-result out-expandable"><span class="out-preview">${esc(preview)}...</span><span class="out-full" style="display:none">${esc(text.slice(0, 5000))}${text.length > 5000 ? "\n... (" + text.length + " chars total)" : ""}</span> <button class="out-expand-btn">show more</button></span>`;
    }

    case "result": {
      const r = typeof parsed.result === "string" ? parsed.result : JSON.stringify(parsed.result || "");
      const preview = r.slice(0, 500);
      const hasMore = r.length > 500;
      if (!hasMore) {
        return `<div class="out-result-block"><div class="out-result-label">RESULT</div><span class="out-result">${esc(r)}</span></div>`;
      }
      return `<div class="out-result-block"><div class="out-result-label">RESULT</div><span class="out-result out-expandable"><span class="out-preview">${esc(preview)}...</span><span class="out-full" style="display:none">${esc(r.slice(0, 10000))}${r.length > 10000 ? "\n... (" + r.length + " chars total)" : ""}</span> <button class="out-expand-btn">show more</button></span></div>`;
    }

    case "raw":
      return `<span class="out-raw">${esc(parsed.text || "")}</span>`;

    default:
      return null;
  }
}

async function killAgent(id) {
  try { await api(`/api/agents/${id}/kill`, { method: "POST" }); } catch {}
}

async function retryAgent(id) {
  const agent = agents[id];
  if (!agent) return;
  try {
    await api(`/api/agents/${id}/retry`, { method: "POST" });
    // Remove the old agent from UI — the new one arrives via WebSocket
    if (agent.panelEl) agent.panelEl.remove();
    if (agent.sidebarEl) agent.sidebarEl.remove();
    delete agents[id];
    if (activeAgentId === id) activeAgentId = null;
    updateAgentCount();
    updateMainView();
  } catch (err) {
    alert("Failed to retry agent: " + err.message);
  }
}

async function removeAgent(id) {
  if (!confirm("Remove this agent?")) return;
  try { await api(`/api/agents/${id}`, { method: "DELETE" }); } catch {}
  const agent = agents[id];
  if (agent?.panelEl) agent.panelEl.remove();
  if (agent?.sidebarEl) agent.sidebarEl.remove();
  delete agents[id];
  if (activeAgentId === id) activeAgentId = null;
  updateAgentCount();
  updateMainView();
}

// ── Spawn ────────────────────────────────────────────────
async function spawnAgent() {
  const projectId = activeProjectId || projectSelect.value;
  const prompt = promptInput.value.trim();
  if (!projectId || !prompt) return;

  promptInput.value = "";
  updateRunBtn();

  try {
    await api("/api/agents/spawn", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, prompt }),
    });
  } catch (err) {
    alert("Failed to spawn agent: " + err.message);
  }
}

runBtn.addEventListener("click", spawnAgent);
promptInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    spawnAgent();
  }
});

function updateRunBtn() {
  const projectId = activeProjectId || projectSelect.value;
  runBtn.disabled = !projectId || !promptInput.value.trim();
}

promptInput.addEventListener("input", updateRunBtn);

// ── Plans ────────────────────────────────────────────────
async function loadPlans() {
  try {
    const list = await api("/api/plans");
    plans = {};
    list.forEach((p) => (plans[p.id] = p));
  } catch {
    plans = {};
  }
  renderPlanSidebar();
}

function renderPlanSidebar() {
  planListEl.innerHTML = "";
  Object.values(plans).filter((p) => p.project_id === activeProjectId).forEach((p) => {
    const div = document.createElement("div");
    div.className = "plan-sidebar-item" + (p.id === activePlanId ? " active" : "");
    div.innerHTML = `
      <span class="plan-status-dot ${p.status}"></span>
      <span class="plan-label">${esc(p.name)}</span>
      <button class="delete-btn">&times;</button>
    `;
    div.querySelector(".plan-label").addEventListener("click", () => {
      clearActiveView();
      activePlanId = p.id;
      renderPlanSidebar();
      renderSnapshotSidebar();
      renderAgentSidebar();
      updateMainView();
    });
    div.querySelector(".delete-btn").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`Delete plan "${p.name}"?`)) return;
      try {
        await api(`/api/plans/${p.id}`, { method: "DELETE" });
        delete plans[p.id];
        if (activePlanId === p.id) activePlanId = null;
        renderPlanSidebar();
        updateMainView();
      } catch {}
    });
    planListEl.appendChild(div);
  });
}

function renderPlanDetail() {
  const plan = plans[activePlanId];
  if (!plan) {
    planDetail.style.display = "none";
    return;
  }
  planDetail.style.display = "block";

  const canStart = plan.status === "draft" || plan.status === "error";
  const canGenerate = !plan.planner_agent_id;
  const hasTasks = plan.tasks && plan.tasks.length > 0;
  const hasCompletedTasks = hasTasks && plan.tasks.some((t) => t.status === "done");
  const canValidate = hasCompletedTasks && (plan.status === "running" || plan.status === "done" || plan.status === "error");

  let tasksHtml = "";
  if (hasTasks) {
    tasksHtml = '<div class="plan-task-list">';
    plan.tasks.forEach((t, i) => {
      const depsText = t.depends_on && t.depends_on.length > 0
        ? t.depends_on.map((d) => {
            const depTask = plan.tasks.find((x) => x.id === d);
            return depTask ? `#${plan.tasks.indexOf(depTask) + 1}` : d;
          }).join(", ")
        : "";
      const canDelete = t.status === "pending";
      const canRetry = t.status === "error";
      const hasResult = t.result && t.result.length > 0;
      const hasAgent = t.agent_id;
      const snapBadges = (t.snapshot_ids || []).map((sid) => {
        const snap = snapshots[sid];
        return snap ? `<span class="task-snapshot-badge">${esc(snap.name)}</span>` : "";
      }).join("");
      const snapHtml = snapBadges ? `<span class="task-snapshots">${snapBadges}</span>` : "";

      // Build expanded detail section (always in DOM, toggled via click)
      const editable = t.status !== "running";
      let detailParts = [];

      // --- Editable prompt ---
      if (editable) {
        detailParts.push(`<div class="task-detail-prompt"><div class="task-detail-label">PROMPT</div><textarea class="task-edit-prompt" data-task-id="${t.id}" rows="4">${esc(t.prompt)}</textarea></div>`);
      } else {
        detailParts.push(`<div class="task-detail-prompt"><div class="task-detail-label">PROMPT</div><div class="task-detail-text">${esc(t.prompt)}</div></div>`);
      }

      // --- Editable role ---
      if (editable) {
        detailParts.push(`<div class="task-detail-meta"><span class="task-detail-label" style="margin-bottom:0;margin-right:6px">ROLE</span><select class="task-edit-role" data-task-id="${t.id}"><option value="worker"${t.role === "worker" ? " selected" : ""}>Worker</option><option value="reviewer"${t.role === "reviewer" ? " selected" : ""}>Reviewer</option><option value="plan-update"${t.role === "plan-update" ? " selected" : ""}>Plan Update</option></select></div>`);
      }

      // --- Editable dependencies (checkboxes of other tasks) ---
      if (editable) {
        const otherTasks = plan.tasks.filter((x) => x.id !== t.id);
        if (otherTasks.length > 0) {
          let depsCheckboxes = otherTasks.map((ot, oi) => {
            const idx = plan.tasks.indexOf(ot) + 1;
            const checked = (t.depends_on || []).includes(ot.id) ? "checked" : "";
            return `<label class="task-dep-checkbox"><input type="checkbox" value="${ot.id}" ${checked} /><span>#${idx}</span> <span class="task-dep-label">${esc(ot.prompt.substring(0, 60))}${ot.prompt.length > 60 ? "..." : ""}</span></label>`;
          }).join("");
          detailParts.push(`<div class="task-detail-deps-edit"><div class="task-detail-label">DEPENDENCIES</div><div class="task-deps-checklist" data-task-id="${t.id}">${depsCheckboxes}</div></div>`);
        }
      } else if (depsText) {
        detailParts.push(`<div class="task-detail-meta">Dependencies: ${depsText}</div>`);
      }

      // --- Editable snapshot assignment ---
      const readySnapsForTask = Object.values(snapshots).filter(
        (s) => s.project_id === plan.project_id && s.status === "ready"
      );
      if (editable && readySnapsForTask.length > 0) {
        let snapCheckboxes = readySnapsForTask.map((s) => {
          const checked = (t.snapshot_ids || []).includes(s.id) ? "checked" : "";
          return `<label class="task-dep-checkbox"><input type="checkbox" value="${s.id}" ${checked} /><span class="task-dep-label">${esc(s.name)}</span></label>`;
        }).join("");
        detailParts.push(`<div class="task-detail-snaps-edit"><div class="task-detail-label">SNAPSHOTS</div><div class="task-snaps-checklist" data-task-id="${t.id}">${snapCheckboxes}</div></div>`);
      } else if (snapBadges) {
        detailParts.push(`<div class="task-detail-meta">Snapshots: ${snapBadges}</div>`);
      }

      // --- Save button ---
      if (editable) {
        detailParts.push(`<div class="task-save-row"><button class="task-save-btn modal-btn primary" data-task-id="${t.id}">Save</button></div>`);
      }

      if (hasAgent) {
        detailParts.push(`<div class="task-detail-meta">Agent: <span class="task-agent-link" data-agent-id="${t.agent_id}">${esc(t.agent_id)}</span></div>`);
      }
      if (hasResult) {
        detailParts.push(`<div class="task-detail-result"><div class="task-detail-label">RESULT</div><pre class="task-result-text">${esc(t.result)}</pre></div>`);
      }
      if (t.status === "running") {
        detailParts.push(`<div class="task-detail-running">Agent is working on this task...</div>`);
      }
      if (t.status === "done" && hasAgent) {
        detailParts.push(`<div class="task-continue-section">
          <button class="task-continue-btn" data-agent-id="${t.agent_id}" data-task-id="${t.id}">Continue</button>
          <div class="task-continue-form" style="display:none">
            <textarea class="task-continue-input" placeholder="Follow-up instructions..." rows="3"></textarea>
            <div class="task-continue-actions">
              <button class="task-continue-send" data-agent-id="${t.agent_id}" data-task-id="${t.id}">Send</button>
              <button class="task-continue-cancel">Cancel</button>
            </div>
          </div>
        </div>`);
      }

      tasksHtml += `
        <div class="plan-task-wrap" data-task-id="${t.id}">
          <div class="plan-task" data-task-id="${t.id}">
            <span class="task-index">${i + 1}</span>
            <span class="task-dot ${t.status}"></span>
            <span class="task-prompt">${esc(t.prompt)}</span>
            <span class="task-role ${t.role}">${t.role}</span>
            <span class="task-badge ${t.status}">${t.status}</span>
            ${canRetry ? `<button class="task-retry" data-task-id="${t.id}">Retry</button>` : ""}
            ${canDelete ? `<button class="task-delete" data-task-id="${t.id}">&times;</button>` : ""}
            <span class="task-chevron" data-task-id="${t.id}">&#9662;</span>
          </div>
          <div class="task-detail-panel" data-detail-task="${t.id}" style="display:none">
            ${detailParts.join("")}
          </div>
        </div>`;
    });
    tasksHtml += "</div>";
  } else {
    tasksHtml = '<div class="plan-task-list-empty">No tasks yet. Add tasks manually or generate them with AI.</div>';
  }

  // Show which snapshots the orchestrator will auto-attach (read-only info)
  const readySnaps = Object.values(snapshots).filter(
    (s) => s.project_id === plan.project_id && s.status === "ready"
  );
  let snapshotInfoHtml = "";
  if (readySnaps.length > 0) {
    const names = readySnaps.map((s) => `<span class="task-snapshot-badge">${esc(s.name)}</span>`).join(" ");
    snapshotInfoHtml = `<div class="plan-snapshot-info">Context available: ${names}</div>`;
  }

  planDetail.innerHTML = `
    <div class="plan-header">
      <div class="plan-header-info">
        <h2>${esc(plan.name)} <span class="agent-badge ${plan.status}">${plan.status}</span></h2>
        <p>${esc(plan.objective)}</p>
        ${snapshotInfoHtml}
      </div>
      <div class="plan-header-actions">
        <button id="pd-add-task">Add Task</button>
        <button id="pd-generate" ${canGenerate ? "" : "disabled"}>${plan.planner_agent_id ? "Generating..." : "Generate Tasks"}</button>
        <button id="pd-validate" ${canValidate ? "" : "disabled"}>Validate</button>
        <button id="pd-start" class="primary" ${canStart && hasTasks ? "" : "disabled"}>Start Plan</button>
      </div>
    </div>
    ${tasksHtml}
  `;

  // Wire up plan detail buttons
  planDetail.querySelector("#pd-add-task").addEventListener("click", openAddTaskModal);
  planDetail.querySelector("#pd-generate").addEventListener("click", generatePlanTasks);
  planDetail.querySelector("#pd-validate").addEventListener("click", validatePlan);
  planDetail.querySelector("#pd-start").addEventListener("click", startPlan);

  // Wire up task row clicks — expand/collapse detail panel
  planDetail.querySelectorAll(".plan-task").forEach((row) => {
    row.addEventListener("click", (e) => {
      // Don't toggle if clicking a button or link inside the row
      if (e.target.closest("button") || e.target.closest(".task-agent-link")) return;
      const taskId = row.dataset.taskId;
      const panel = planDetail.querySelector(`[data-detail-task="${taskId}"]`);
      const chevron = row.querySelector(".task-chevron");
      if (panel) {
        const visible = panel.style.display !== "none";
        panel.style.display = visible ? "none" : "block";
        if (chevron) chevron.innerHTML = visible ? "&#9662;" : "&#9652;";
        if (!visible) row.closest(".plan-task-wrap").classList.add("expanded");
        else row.closest(".plan-task-wrap").classList.remove("expanded");
      }
    });
  });

  // Wire up task delete buttons
  planDetail.querySelectorAll(".task-delete").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm("Delete this task?")) return;
      const taskId = btn.dataset.taskId;
      try {
        await api(`/api/plans/${activePlanId}/tasks/${taskId}`, { method: "DELETE" });
        const plan = plans[activePlanId];
        plan.tasks = plan.tasks.filter((t) => t.id !== taskId);
        renderPlanDetail();
      } catch (err) {
        alert("Failed to delete task: " + err.message);
      }
    });
  });

  // Wire up retry buttons
  planDetail.querySelectorAll(".task-retry").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const taskId = btn.dataset.taskId;
      btn.disabled = true;
      btn.textContent = "Retrying...";
      try {
        const updated = await api(`/api/plans/${activePlanId}/tasks/${taskId}/retry`, { method: "POST" });
        plans[activePlanId] = updated;
        renderPlanSidebar();
        renderPlanDetail();
      } catch (err) {
        alert("Failed to retry task: " + err.message);
        btn.disabled = false;
        btn.textContent = "Retry";
      }
    });
  });

  // Wire up agent links — navigate to agent view
  planDetail.querySelectorAll(".task-agent-link").forEach((link) => {
    link.addEventListener("click", (e) => {
      e.stopPropagation();
      const agentId = link.dataset.agentId;
      clearActiveView();
      activeAgentId = agentId;
      renderSnapshotSidebar();
      renderPlanSidebar();
      renderAgentSidebar();
      updateMainView();
    });
  });

  // Wire up continue buttons
  planDetail.querySelectorAll(".task-continue-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const section = btn.closest(".task-continue-section");
      const form = section.querySelector(".task-continue-form");
      btn.style.display = "none";
      form.style.display = "block";
      form.querySelector("textarea").focus();
    });
  });

  planDetail.querySelectorAll(".task-continue-cancel").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const section = btn.closest(".task-continue-section");
      section.querySelector(".task-continue-btn").style.display = "";
      section.querySelector(".task-continue-form").style.display = "none";
    });
  });

  planDetail.querySelectorAll(".task-continue-send").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const section = btn.closest(".task-continue-section");
      const textarea = section.querySelector(".task-continue-input");
      const prompt = textarea.value.trim();
      if (!prompt) return;
      btn.disabled = true;
      btn.textContent = "Sending...";
      try {
        const agentId = btn.dataset.agentId;
        await api(`/api/agents/${agentId}/continue`, {
          method: "POST",
          body: JSON.stringify({ prompt }),
        });
        // Refresh plan data
        const updated = await api(`/api/plans/${activePlanId}`);
        plans[activePlanId] = updated;
        renderPlanSidebar();
        renderPlanDetail();
      } catch (err) {
        alert("Failed to continue: " + err.message);
        btn.disabled = false;
        btn.textContent = "Send";
      }
    });
  });

  // Wire up task Save buttons (edit prompt, role, deps, snapshots)
  planDetail.querySelectorAll(".task-save-btn").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const taskId = btn.dataset.taskId;
      const wrap = btn.closest(".task-detail-panel");

      // Gather edited values
      const promptEl = wrap.querySelector(`.task-edit-prompt[data-task-id="${taskId}"]`);
      const roleEl = wrap.querySelector(`.task-edit-role[data-task-id="${taskId}"]`);
      const depsEl = wrap.querySelector(`.task-deps-checklist[data-task-id="${taskId}"]`);
      const snapsEl = wrap.querySelector(`.task-snaps-checklist[data-task-id="${taskId}"]`);

      const body = {};
      if (promptEl) body.prompt = promptEl.value.trim();
      if (roleEl) body.role = roleEl.value;
      if (depsEl) {
        body.depends_on = Array.from(depsEl.querySelectorAll("input:checked")).map((cb) => cb.value);
      }
      if (snapsEl) {
        body.snapshot_ids = Array.from(snapsEl.querySelectorAll("input:checked")).map((cb) => cb.value);
      }

      if (body.prompt === "") {
        alert("Prompt cannot be empty");
        return;
      }

      btn.disabled = true;
      btn.textContent = "Saving...";
      try {
        await api(`/api/plans/${activePlanId}/tasks/${taskId}`, {
          method: "PUT",
          body: JSON.stringify(body),
        });
        // Update local state
        const updated = await api(`/api/plans/${activePlanId}`);
        plans[activePlanId] = updated;
        renderPlanSidebar();
        renderPlanDetail();
      } catch (err) {
        alert("Failed to save task: " + err.message);
        btn.disabled = false;
        btn.textContent = "Save";
      }
    });
  });
}

async function generatePlanTasks() {
  if (!activePlanId) return;
  try {
    const res = await api(`/api/plans/${activePlanId}/generate`, { method: "POST" });
    plans[activePlanId].planner_agent_id = res.agent_id;
    renderPlanDetail();
  } catch (err) {
    alert("Failed to generate tasks: " + err.message);
  }
}

async function validatePlan() {
  if (!activePlanId) return;
  try {
    await api(`/api/plans/${activePlanId}/validate`, { method: "POST" });
    renderPlanDetail();
  } catch (err) {
    alert("Failed to start validation: " + err.message);
  }
}

async function startPlan() {
  if (!activePlanId) return;
  try {
    const updated = await api(`/api/plans/${activePlanId}/start`, { method: "POST" });
    plans[activePlanId] = updated;
    renderPlanSidebar();
    renderPlanDetail();
  } catch (err) {
    alert("Failed to start plan: " + err.message);
  }
}

// ── Plan Modal ───────────────────────────────────────────
addPlanBtn.addEventListener("click", () => {
  const projectId = activeProjectId || projectSelect.value;
  if (!projectId) {
    alert("Select a project first");
    return;
  }
  planNameInput.value = "";
  planObjectiveInput.value = "";
  planModal.style.display = "flex";
  requestAnimationFrame(() => planNameInput.focus());
});

planCancelBtn.addEventListener("click", () => {
  planModal.style.display = "none";
});

planCreateBtn.addEventListener("click", async () => {
  const name = planNameInput.value.trim();
  const objective = planObjectiveInput.value.trim();
  const projectId = activeProjectId || projectSelect.value;
  if (!name || !objective || !projectId) return;

  try {
    const plan = await api("/api/plans", {
      method: "POST",
      body: JSON.stringify({ name, objective, project_id: projectId }),
    });
    plans[plan.id] = plan;
    clearActiveView();
    activePlanId = plan.id;
    planModal.style.display = "none";
    renderPlanSidebar();
    updateMainView();

    // Auto-trigger task generation immediately after creation
    try {
      const res = await api(`/api/plans/${plan.id}/generate`, { method: "POST" });
      plans[plan.id].planner_agent_id = res.agent_id;
      renderPlanDetail();
    } catch (genErr) {
      // Non-fatal — user can still click Generate manually
      console.warn("Auto-generate failed:", genErr.message);
    }
  } catch (err) {
    alert("Failed to create plan: " + err.message);
  }
});

planModal.addEventListener("click", (e) => {
  if (e.target === planModal) planModal.style.display = "none";
});

// ── Task Modal ───────────────────────────────────────────
function openAddTaskModal() {
  const plan = plans[activePlanId];
  if (!plan) return;
  taskPromptInput.value = "";
  taskRoleInput.value = "worker";

  // Build dependency checklist
  taskDepsList.innerHTML = "";
  plan.tasks.forEach((t, i) => {
    const label = document.createElement("label");
    const truncated = t.prompt.length > 55 ? t.prompt.slice(0, 55) + "..." : t.prompt;
    label.innerHTML = `<input type="checkbox" value="${t.id}" /><span>#${i + 1}</span> <span class="task-dep-label">${esc(truncated)}</span>`;
    taskDepsList.appendChild(label);
  });

  taskModal.style.display = "flex";
  requestAnimationFrame(() => taskPromptInput.focus());
}

taskCancelBtn.addEventListener("click", () => {
  taskModal.style.display = "none";
});

taskCreateBtn.addEventListener("click", async () => {
  const prompt = taskPromptInput.value.trim();
  const role = taskRoleInput.value;
  if (!prompt || !activePlanId) return;

  const depends_on = [];
  taskDepsList.querySelectorAll("input:checked").forEach((cb) => depends_on.push(cb.value));

  try {
    const task = await api(`/api/plans/${activePlanId}/tasks`, {
      method: "POST",
      body: JSON.stringify({ prompt, role, depends_on }),
    });
    plans[activePlanId].tasks.push(task);
    taskModal.style.display = "none";
    renderPlanDetail();
  } catch (err) {
    alert("Failed to add task: " + err.message);
  }
});

taskModal.addEventListener("click", (e) => {
  if (e.target === taskModal) taskModal.style.display = "none";
});

// ── Snapshots ────────────────────────────────────────────
async function loadSnapshots() {
  try {
    const list = await api("/api/snapshots");
    snapshots = {};
    list.forEach((s) => (snapshots[s.id] = s));
  } catch {
    snapshots = {};
  }
  renderSnapshotSidebar();
}

function renderSnapshotSidebar() {
  snapshotListEl.innerHTML = "";
  const projectSnaps = Object.values(snapshots).filter(
    (s) => s.project_id === activeProjectId
  );
  projectSnaps.forEach((s) => {
    const div = document.createElement("div");
    div.className = "snapshot-sidebar-item" + (s.id === activeSnapshotId ? " active" : "");
    div.innerHTML = `
      <span class="snapshot-status-dot ${s.status}"></span>
      <span class="snapshot-label">${esc(s.name)}</span>
    `;
    div.addEventListener("click", () => {
      clearActiveView();
      activeSnapshotId = s.id;
      renderSnapshotSidebar();
      renderPlanSidebar();
      renderAgentSidebar();
      updateMainView();
    });
    div.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      contextMenuTarget = s.id;
      snapshotContextMenu.style.display = "block";
      snapshotContextMenu.style.left = e.clientX + "px";
      snapshotContextMenu.style.top = e.clientY + "px";
    });
    snapshotListEl.appendChild(div);
  });
}

function renderSnapshotDetail() {
  const snap = snapshots[activeSnapshotId];
  if (!snap) {
    snapshotDetail.style.display = "none";
    return;
  }
  snapshotDetail.style.display = "block";

  const project = projects.find((p) => p.id === snap.project_id);
  const projectName = project ? project.name : snap.project_id;
  const created = snap.created_at ? new Date(snap.created_at).toLocaleString() : "—";
  const updated = snap.updated_at ? new Date(snap.updated_at).toLocaleString() : "—";
  const contentLen = snap.content ? snap.content.length : 0;

  const statusLabels = {
    pending: "Not built yet",
    building: "Builder agent is exploring the codebase...",
    ready: `Ready (${contentLen.toLocaleString()} chars)`,
    error: "Build failed",
  };

  let contentHtml = "";
  if (snap.status === "ready" && snap.content) {
    contentHtml = `
      <div class="snapshot-content-section">
        <div class="snapshot-content-label">CONTENT</div>
        <pre class="snapshot-content-text">${esc(snap.content)}</pre>
      </div>`;
  } else if (snap.status === "building") {
    contentHtml = `<div class="snapshot-building">Building snapshot... Check the agents panel below for progress.</div>`;
  } else if (snap.status === "error") {
    contentHtml = `<div class="snapshot-error-msg">The builder agent failed. Try refreshing.</div>`;
  } else {
    contentHtml = `<div class="snapshot-empty-msg">Snapshot has not been built yet. Click "Build" to start.</div>`;
  }

  const canBuild = snap.status !== "building";
  const canRefresh = snap.status === "ready" || snap.status === "error";

  snapshotDetail.innerHTML = `
    <div class="snapshot-detail-header">
      <div class="snapshot-detail-info">
        <div class="snapshot-name-row">
          <input type="text" id="sd-name" class="snapshot-edit-name" value="${esc(snap.name)}" spellcheck="false" />
          <span class="agent-badge ${snap.status}">${snap.status}</span>
        </div>
        <div class="snapshot-meta">
          <span>Project: ${esc(projectName)}</span>
          <span>Created: ${created}</span>
          ${snap.updated_at ? `<span>Updated: ${updated}</span>` : ""}
          <span>${statusLabels[snap.status] || snap.status}</span>
        </div>
      </div>
      <div class="snapshot-detail-actions">
        ${snap.status === "pending" ? `<button id="sd-build" class="primary">Build</button>` : ""}
        ${canRefresh ? `<button id="sd-refresh">Refresh</button>` : ""}
        <button id="sd-delete" class="danger">Delete</button>
      </div>
    </div>
    <div class="snapshot-focus-section">
      <label class="snapshot-focus-label">Focus Area</label>
      <textarea id="sd-focus" class="snapshot-edit-focus" placeholder="What should this snapshot cover? e.g. Frontend only: all HTML, CSS, and JS files. Ignore the backend entirely." rows="3" spellcheck="false">${esc(snap.focus || "")}</textarea>
      <div id="sd-save-row" class="snapshot-save-row" style="display:none">
        <button id="sd-save" class="primary">Save &amp; Rebuild</button>
        <button id="sd-save-only">Save</button>
      </div>
    </div>
    ${contentHtml}
  `;

  // Track changes to name/focus and show save button
  const nameInput = snapshotDetail.querySelector("#sd-name");
  const focusInput = snapshotDetail.querySelector("#sd-focus");
  const saveRow = snapshotDetail.querySelector("#sd-save-row");
  const origName = snap.name || "";
  const origFocus = snap.focus || "";

  function checkDirty() {
    const dirty = nameInput.value.trim() !== origName || focusInput.value.trim() !== origFocus;
    saveRow.style.display = dirty ? "flex" : "none";
  }
  nameInput.addEventListener("input", checkDirty);
  focusInput.addEventListener("input", checkDirty);

  async function saveSnapshot(rebuild) {
    const newName = nameInput.value.trim();
    const newFocus = focusInput.value.trim();
    if (!newName) { alert("Name is required"); return; }
    try {
      const updated = await api(`/api/snapshots/${activeSnapshotId}`, {
        method: "PATCH",
        body: JSON.stringify({ name: newName, focus: newFocus }),
      });
      snapshots[activeSnapshotId] = updated;
      renderSnapshotSidebar();
      if (rebuild) {
        await api(`/api/snapshots/${activeSnapshotId}/refresh`, { method: "POST" });
        snapshots[activeSnapshotId].status = "building";
      }
      renderSnapshotDetail();
    } catch (err) {
      alert("Failed to save: " + err.message);
    }
  }

  const saveBtn = snapshotDetail.querySelector("#sd-save");
  if (saveBtn) saveBtn.addEventListener("click", () => saveSnapshot(true));
  const saveOnlyBtn = snapshotDetail.querySelector("#sd-save-only");
  if (saveOnlyBtn) saveOnlyBtn.addEventListener("click", () => saveSnapshot(false));

  // Wire up buttons
  const buildBtn = snapshotDetail.querySelector("#sd-build");
  if (buildBtn) {
    buildBtn.addEventListener("click", async () => {
      buildBtn.disabled = true;
      buildBtn.textContent = "Building...";
      try {
        await api(`/api/snapshots/${activeSnapshotId}/build`, { method: "POST" });
        snap.status = "building";
        renderSnapshotSidebar();
        renderSnapshotDetail();
      } catch (err) {
        alert("Failed to build: " + err.message);
        buildBtn.disabled = false;
        buildBtn.textContent = "Build";
      }
    });
  }

  const refreshBtn = snapshotDetail.querySelector("#sd-refresh");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "Refreshing...";
      try {
        await api(`/api/snapshots/${activeSnapshotId}/refresh`, { method: "POST" });
        snap.status = "building";
        renderSnapshotSidebar();
        renderSnapshotDetail();
      } catch (err) {
        alert("Failed to refresh: " + err.message);
        refreshBtn.disabled = false;
        refreshBtn.textContent = "Refresh";
      }
    });
  }

  const deleteBtn = snapshotDetail.querySelector("#sd-delete");
  if (deleteBtn) {
    deleteBtn.addEventListener("click", async () => {
      if (!confirm(`Delete snapshot "${snap.name}"?`)) return;
      try {
        await api(`/api/snapshots/${activeSnapshotId}`, { method: "DELETE" });
        delete snapshots[activeSnapshotId];
        activeSnapshotId = null;
        renderSnapshotSidebar();
        updateMainView();
      } catch (err) {
        alert("Failed to delete: " + err.message);
      }
    });
  }
}

// Context menu handlers
document.addEventListener("click", () => {
  snapshotContextMenu.style.display = "none";
  agentContextMenu.style.display = "none";
});

snapshotContextMenu.querySelectorAll(".context-menu-item").forEach((item) => {
  item.addEventListener("click", async () => {
    if (!contextMenuTarget) return;
    const action = item.dataset.action;
    if (action === "refresh") {
      try {
        await api(`/api/snapshots/${contextMenuTarget}/refresh`, { method: "POST" });
        const snap = snapshots[contextMenuTarget];
        if (snap) { snap.status = "building"; renderSnapshotSidebar(); }
      } catch (err) {
        alert("Failed to refresh snapshot: " + err.message);
      }
    } else if (action === "delete") {
      if (!confirm("Delete this snapshot?")) return;
      try {
        await api(`/api/snapshots/${contextMenuTarget}`, { method: "DELETE" });
        delete snapshots[contextMenuTarget];
        renderSnapshotSidebar();
        if (activePlanId) renderPlanDetail();
      } catch (err) {
        alert("Failed to delete snapshot: " + err.message);
      }
    }
    contextMenuTarget = null;
  });
});

agentContextMenu.querySelectorAll(".context-menu-item").forEach((item) => {
  item.addEventListener("click", async () => {
    const id = agentContextMenuTarget;
    if (!id) return;
    const action = item.dataset.action;
    const a = agents[id];

    // Helper: brief "Copied!" feedback on the menu item
    function flashCopied(label) {
      item.textContent = "Copied!";
      setTimeout(() => { item.textContent = label; }, 1500);
    }

    // Don't clear target for copy actions (menu stays open briefly for feedback)
    if (action === "copy-session-id") {
      try {
        const res = await api(`/api/agents/${id}/session-id`);
        await navigator.clipboard.writeText(res.session_id);
        flashCopied("Copy Session ID");
      } catch { alert("No session ID available for this agent"); }
      return;
    }

    if (action === "copy-prompt") {
      if (a && a.prompt) {
        await navigator.clipboard.writeText(a.prompt);
        flashCopied("Copy Prompt");
      }
      return;
    }

    if (action === "copy-result") {
      try {
        const detail = await api(`/api/agents/${id}`);
        const result = extractAgentResult(detail.output_buffer);
        if (result) {
          await navigator.clipboard.writeText(result);
          flashCopied("Copy Result");
        } else {
          alert("No result available");
        }
      } catch { alert("Failed to fetch agent result"); }
      return;
    }

    // All other actions close the menu
    agentContextMenuTarget = null;
    agentContextMenu.style.display = "none";

    if (action === "go-to-task") {
      if (!a || !a.task_id) return;
      const taskId = a.task_id;
      for (const [planId, plan] of Object.entries(plans)) {
        const task = (plan.tasks || []).find((t) => t.id === taskId);
        if (task) {
          clearActiveView();
          activePlanId = planId;
          renderPlanSidebar();
          renderPlanDetail();
          updateMainView();
          setTimeout(() => {
            const wrap = document.querySelector(`.plan-task-wrap[data-task-id="${taskId}"]`);
            if (wrap) {
              const row = wrap.querySelector(".plan-task");
              if (row) row.click();
              wrap.scrollIntoView({ behavior: "smooth", block: "center" });
            }
          }, 100);
          break;
        }
      }
    } else if (action === "open-folder") {
      if (a && a.project_path && window.electronAPI?.openPath) {
        window.electronAPI.openPath(a.project_path);
      }
    } else if (action === "continue") {
      continueAgentTarget = id;
      continuePromptInput.value = "";
      continueModal.style.display = "flex";
      requestAnimationFrame(() => continuePromptInput.focus());
    } else if (action === "retry") {
      await retryAgent(id);
    } else if (action === "rerun") {
      if (!a) return;
      const proj = projects.find((p) => p.path === a.project_path);
      if (!proj) { alert("Project not found for this agent"); return; }
      try {
        await api("/api/agents/spawn", {
          method: "POST",
          body: JSON.stringify({ project_id: proj.id, prompt: a.prompt }),
        });
      } catch (err) {
        alert("Failed to re-run: " + err.message);
      }
    } else if (action === "create-plan") {
      if (!a) return;
      const proj = projects.find((p) => p.path === a.project_path);
      if (!proj) { alert("Project not found"); return; }
      try {
        const detail = await api(`/api/agents/${id}`);
        const result = extractAgentResult(detail.output_buffer);
        if (!result) { alert("No result to create plan from"); return; }
        const promptLine = (a.prompt || "").split("\n").find((l) => l.trim()) || "Follow-up";
        const plan = await api("/api/plans", {
          method: "POST",
          body: JSON.stringify({
            name: promptLine.slice(0, 80),
            objective: result.slice(0, 3000),
            project_id: proj.id,
          }),
        });
        plans[plan.id] = plan;
        clearActiveView();
        activePlanId = plan.id;
        renderPlanSidebar();
        updateMainView();
        // Auto-generate tasks
        try {
          const res = await api(`/api/plans/${plan.id}/generate`, { method: "POST" });
          plans[plan.id].planner_agent_id = res.agent_id;
          renderPlanDetail();
        } catch {}
      } catch (err) {
        alert("Failed to create plan: " + err.message);
      }
    } else if (action === "kill") {
      await killAgent(id);
    } else if (action === "remove") {
      await removeAgent(id);
    }
  });
});

// Snapshot modal
addSnapshotBtn.addEventListener("click", () => {
  if (!activeProjectId) { alert("Select a project first"); return; }
  snapshotNameInput.value = "";
  snapshotFocusInput.value = "";
  snapshotModal.style.display = "flex";
  requestAnimationFrame(() => snapshotNameInput.focus());
});

snapshotCancelBtn.addEventListener("click", () => {
  snapshotModal.style.display = "none";
});

snapshotCreateBtn.addEventListener("click", async () => {
  const name = snapshotNameInput.value.trim();
  if (!name || !activeProjectId) return;
  const focus = snapshotFocusInput.value.trim();
  try {
    const snap = await api("/api/snapshots", {
      method: "POST",
      body: JSON.stringify({ project_id: activeProjectId, name, focus }),
    });
    snapshots[snap.id] = snap;
    snapshotModal.style.display = "none";
    renderSnapshotSidebar();
    // Immediately trigger build
    try {
      const res = await api(`/api/snapshots/${snap.id}/build`, { method: "POST" });
      snap.status = "building";
      snap.agent_id = res.agent_id;
      renderSnapshotSidebar();
    } catch (err) {
      alert("Snapshot created but build failed: " + err.message);
    }
  } catch (err) {
    alert("Failed to create snapshot: " + err.message);
  }
});

snapshotModal.addEventListener("click", (e) => {
  if (e.target === snapshotModal) snapshotModal.style.display = "none";
});

// ── Continue Agent Modal ─────────────────────────────────
continueCancelBtn.addEventListener("click", () => {
  continueModal.style.display = "none";
  continueAgentTarget = null;
});

continueModal.addEventListener("click", (e) => {
  if (e.target === continueModal) {
    continueModal.style.display = "none";
    continueAgentTarget = null;
  }
});

continueSendBtn.addEventListener("click", async () => {
  const prompt = continuePromptInput.value.trim();
  if (!prompt || !continueAgentTarget) return;
  const agentId = continueAgentTarget;
  continueSendBtn.disabled = true;
  continueSendBtn.textContent = "Sending...";
  try {
    await api(`/api/agents/${agentId}/continue`, {
      method: "POST",
      body: JSON.stringify({ prompt }),
    });
    continueModal.style.display = "none";
    continueAgentTarget = null;
  } catch (err) {
    alert("Failed to continue agent: " + err.message);
  }
  continueSendBtn.disabled = false;
  continueSendBtn.textContent = "Send";
});

// ── WebSocket ────────────────────────────────────────────
function connectWS() {
  ws = new WebSocket(WS_URL);

  ws.addEventListener("open", () => {
    reconnectDelay = 1000;
    wsDot.classList.add("connected");
    wsLabel.textContent = "Connected";
  });

  ws.addEventListener("close", () => {
    wsDot.classList.remove("connected");
    wsLabel.textContent = "Disconnected";
    setTimeout(connectWS, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 30000);
  });

  ws.addEventListener("error", () => ws.close());

  ws.addEventListener("message", (event) => {
    let msg;
    try { msg = JSON.parse(event.data); } catch { return; }
    handleWS(msg);
  });
}

function handleWS(msg) {
  const { type, agent_id, data } = msg;

  switch (type) {
    case "agent_spawned": {
      const a = ensureAgent(agent_id);
      a.prompt = data.prompt || "";
      a.project_path = data.project_path || "";
      a.task_id = data.task_id || null;
      a.snapshot_ids = data.snapshot_ids || [];
      a.project_id = data.project_id || null;
      a.status = "running";
      renderSidebarAgent(agent_id);
      renderAgentPanel(agent_id);
      updateMainView();
      break;
    }
    case "agent_output": {
      const a = ensureAgent(agent_id);
      a.lines.push(data.line);
      if (a.lines.length > 1000) a.lines.shift();
      // Capture session_id from init message
      if (data.line?.type === "system" && data.line?.subtype === "init" && data.line?.session_id) {
        a.session_id = data.line.session_id;
      }
      if (!a.panelEl) { renderSidebarAgent(agent_id); renderAgentPanel(agent_id); }
      const html = formatLine(data.line);
      if (html) appendOutput(agent_id, html);
      break;
    }
    case "agent_status": {
      const a = ensureAgent(agent_id);
      a.status = data.status || "done";
      renderSidebarAgent(agent_id);
      renderAgentPanel(agent_id);
      if (a.status === "done") {
        appendOutput(agent_id, '<div class="out-completion out-completion-done">Agent completed successfully</div>');
      } else if (a.status === "error") {
        appendOutput(agent_id, `<div class="out-completion out-completion-error">Agent failed (exit code: ${data.exit_code ?? "unknown"})</div>`);
      }
      updateMainView();
      break;
    }
    case "agent_killed": {
      const a = ensureAgent(agent_id);
      a.status = "error";
      renderSidebarAgent(agent_id);
      renderAgentPanel(agent_id);
      appendOutput(agent_id, '<span class="out-error">Agent killed</span>');
      updateMainView();
      break;
    }
    case "plan_update": {
      const planData = msg.data;
      if (planData && planData.id) {
        plans[planData.id] = planData;
        renderPlanSidebar();
        if (activePlanId === planData.id) renderPlanDetail();
      }
      break;
    }
    case "snapshot_update": {
      const snapData = msg.data;
      if (snapData && snapData.id) {
        snapshots[snapData.id] = snapData;
        renderSnapshotSidebar();
        if (activeSnapshotId === snapData.id) renderSnapshotDetail();
        if (activePlanId) renderPlanDetail();
      }
      break;
    }
    case "plan_error": {
      const planId = msg.plan_id;
      const errorMsg = msg.data?.message || "Unknown error";
      if (planId && plans[planId]) {
        plans[planId].planner_agent_id = null;
        renderPlanSidebar();
        if (activePlanId === planId) renderPlanDetail();
      }
      alert("Plan generation failed: " + errorMsg);
      break;
    }
    case "error": {
      if (agent_id) {
        appendOutput(agent_id, `<span class="out-error">Error: ${esc(data?.message || "")}</span>`);
      }
      break;
    }
  }
}

// ── Load existing agents on startup ──────────────────────
async function loadAgents() {
  try {
    const list = await api("/api/agents");
    for (const a of list) {
      const agent = ensureAgent(a.id);
      agent.status = a.status;
      agent.prompt = a.prompt;
      agent.project_path = a.project_path;
      agent.project_id = a.project_id || null;
      renderSidebarAgent(a.id);
      renderAgentPanel(a.id);

      // Fetch full output for completed agents
      if (a.status !== "running" && a.output_lines > 0) {
        try {
          const detail = await api(`/api/agents/${a.id}`);
          if (detail.output_buffer) {
            detail.output_buffer.forEach((line) => {
              agent.lines.push(line);
              const html = formatLine(line);
              if (html) appendOutput(a.id, html);
            });
          }
        } catch {}
      }
    }
  } catch {}
  updateMainView();
}

// ── Periodic status reconciliation ───────────────────────
// Poll the backend every 10s to catch any status changes that WebSocket missed
setInterval(async () => {
  let changed = false;

  // Reconcile agents
  const hasRunningAgents = Object.values(agents).some((a) => a.status === "running");
  if (hasRunningAgents) {
    try {
      const list = await api("/api/agents");
      for (const a of list) {
        const agent = agents[a.id];
        if (agent) {
          if (a.snapshot_ids) agent.snapshot_ids = a.snapshot_ids;
          if (a.project_id) agent.project_id = a.project_id;
          if (agent.status !== a.status) {
            agent.status = a.status;
            renderSidebarAgent(a.id);
            renderAgentPanel(a.id);
            changed = true;
          }
        }
      }
    } catch {}
  }

  // Reconcile plans (catches tasks stuck as "running" when agents are dead)
  const hasRunningTasks = Object.values(plans).some(
    (p) => p.status === "running" || (p.tasks || []).some((t) => t.status === "running")
  );
  if (hasRunningTasks) {
    try {
      const list = await api("/api/plans");
      for (const p of list) {
        const old = plans[p.id];
        if (old && JSON.stringify(old) !== JSON.stringify(p)) {
          plans[p.id] = p;
          changed = true;
        }
      }
      if (changed) {
        renderPlanSidebar();
        if (activePlanId) renderPlanDetail();
      }
    } catch {}
  }

  if (changed) updateMainView();
}, 10000);

// ── Sidebar section header clicks ────────────────────────
// Clicking "AGENTS" header shows all agents (deselects single agent/plan/snapshot)
document.querySelector("#sidebar .sidebar-section:last-child .sidebar-section-header").addEventListener("click", () => {
  clearActiveView();
  renderSnapshotSidebar();
  renderPlanSidebar();
  renderAgentSidebar();
  updateMainView();
});

// ── Sidebar resize drag ──────────────────────────────────
const sidebar = document.getElementById("sidebar");
const resizeHandle = document.getElementById("sidebar-resize-handle");

resizeHandle.addEventListener("mousedown", (e) => {
  e.preventDefault();
  document.body.classList.add("sidebar-resizing");
  resizeHandle.classList.add("dragging");

  const onMouseMove = (e) => {
    const newWidth = Math.max(160, Math.min(e.clientX, 500));
    sidebar.style.width = newWidth + "px";
    sidebar.style.minWidth = newWidth + "px";
  };

  const onMouseUp = () => {
    document.removeEventListener("mousemove", onMouseMove);
    document.removeEventListener("mouseup", onMouseUp);
    document.body.classList.remove("sidebar-resizing");
    resizeHandle.classList.remove("dragging");
  };

  document.addEventListener("mousemove", onMouseMove);
  document.addEventListener("mouseup", onMouseUp);
});

// ── Init ─────────────────────────────────────────────────
async function init() {
  let retries = 0;
  while (retries < 30) {
    try { await api("/api/health"); break; } catch { retries++; await new Promise((r) => setTimeout(r, 1000)); }
  }
  await loadProjects();
  await loadSnapshots();
  await loadPlans();
  await loadAgents();
  updateMainView();
  connectWS();
}

init();
