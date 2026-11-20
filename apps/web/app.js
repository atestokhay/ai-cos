// Shell: session, navigation, live updates and the emergency stop that is
// present on every screen (architecture §8, business-rules §9.4).
import { api, setCsrf, stepUp } from "./api.js";
import { badge, button, clear, errorText, h, sheet, toast } from "./ui.js";
import * as views from "./views.js";

const state = { auth: null, emergency: null, events: null, refreshTimer: null, fallbackTimer: null };

const NAV = [
  ["today", "Today"], ["inbox", "Inbox"], ["projects", "Projects"],
  ["company", "Company"], ["command", "Command"],
];
const MORE = [
  ["budget", "Budget & usage"], ["audit", "Audit"], ["memory", "Memory"],
  ["system", "System"], ["settings", "Settings"],
];

const ROUTES = {
  today: views.today, inbox: views.inbox, projects: views.projects, project: views.project,
  task: views.task, approval: views.approval, command: views.command, company: views.company,
  budget: views.budget, audit: views.audit, memory: views.memory, settings: views.settings,
  system: views.system, more: views.more,
};

export function navigate(path) {
  if (location.hash !== `#/${path}`) location.hash = `#/${path}`;
  else render();
}

function parseRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  return { name: parts[0] || "today", id: parts[1] || null, sub: parts[2] || null };
}

async function loadAuth() {
  state.auth = await api.get("/api/auth/state");
  setCsrf(state.auth.csrf_token);
  return state.auth;
}

export async function refreshEmergency() {
  try {
    state.emergency = await api.get("/api/emergency");
  } catch {
    state.emergency = null;
  }
  renderEmergency();
}

function renderEmergency() {
  const banner = document.getElementById("emergency-banner");
  clear(banner);
  const active = state.emergency && state.emergency.active;
  banner.hidden = !active;
  document.getElementById("stop-button").hidden = !!active || !state.auth || state.auth.scope !== "full";
  if (!active) return;
  banner.append(
    h("strong", {}, "Emergency stop active"),
    h("span", {}, ` ${String(state.emergency.level).replace(/_/g, " ")} · ${state.emergency.scope}`),
    button("Resume (passkey)", async () => {
      const assertion = await stepUp("/api/emergency/resume/step-up");
      state.emergency = await api.post("/api/emergency/resume", assertion);
      toast("Work resumed.", "ok");
      renderEmergency();
    }, "secondary"),
  );
}

function openStopSheet() {
  const reason = h("input", { type: "text", maxlength: 500, placeholder: "Reason (optional)" });
  // One confirmation step, no passkey: stopping must be fast (business-rules §9.4).
  sheet("Stop all work?", h("div", {},
    h("p", {}, "New leases stop, model and tool calls are refused, and the queue waits until you resume. Resuming needs your passkey."),
    reason), [{
    label: "Stop everything", tone: "danger",
    run: async () => {
      state.emergency = await api.post("/api/emergency/stop", { reason: reason.value });
      toast("Emergency stop is active.", "bad");
      renderEmergency();
    },
  }]);
}

function renderNav(active) {
  const nav = clear(document.getElementById("nav"));
  for (const [name, label] of NAV) {
    nav.appendChild(h("a", { href: `#/${name}`, class: active === name ? "active" : null,
      "aria-current": active === name ? "page" : null }, label));
  }
  const moreActive = MORE.some(([n]) => n === active) || active === "more";
  nav.appendChild(h("a", { href: "#/more", class: moreActive ? "active" : null }, "More"));
  const side = clear(document.getElementById("side-more"));
  for (const [name, label] of MORE) {
    side.appendChild(h("a", { href: `#/${name}`, class: active === name ? "active" : null }, label));
  }
}

let renderSeq = 0;
export async function render() {
  const seq = ++renderSeq;
  const main = document.getElementById("main");
  const route = parseRoute();
  if (!state.auth || !state.auth.authenticated || state.auth.scope !== "full") {
    document.body.classList.add("signed-out");
    clear(main).appendChild(views.login(state.auth, { onSignedIn, onRecovery: async () => { await loadAuth(); render(); } }));
    return;
  }
  document.body.classList.remove("signed-out");
  const navName = { project: "projects", task: "projects", approval: "inbox" }[route.name] || route.name;
  renderNav(navName);
  const view = ROUTES[route.name] || views.today;
  const container = h("div", { class: "view" }, h("p", { class: "loading" }, "Loading…"));
  clear(main).appendChild(container);
  try {
    const content = await view({ id: route.id, sub: route.sub, auth: state.auth, navigate, render });
    if (seq !== renderSeq) return;  // a newer navigation won
    clear(container).appendChild(content);
  } catch (err) {
    if (err.status === 401) { await onSignedOut(); return; }
    clear(container).appendChild(h("div", { class: "card error" }, h("h2", {}, "Could not load this screen"),
      h("p", {}, errorText(err)), button("Try again", render)));
  }
}

function scheduleRefresh() {
  // Coalesce bursts of events into one refresh of the open screen.
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => {
    if (!document.querySelector(".sheet-backdrop") && !document.activeElement?.matches("textarea, input")) {
      render();
    }
  }, 800);
}

const NOTIFY = {
  "approval.requested": ["A plan is waiting for your approval.", "warn"],
  "clarification.requested": ["The Orchestrator has questions for you.", "warn"],
  "project.completed": ["A project is complete.", "ok"],
  "command.rejected": ["A command was rejected; see Command history.", "bad"],
};

function connectEvents() {
  if (state.events || !window.EventSource) { startFallback(); return; }
  const source = new EventSource("/api/events/stream");
  state.events = source;
  let failures = 0;
  source.onmessage = (message) => {
    failures = 0;
    let event;
    try { event = JSON.parse(message.data); } catch { return; }
    if (event.type === "session.expired") { onSignedOut(); return; }
    const notice = NOTIFY[event.type];
    if (notice) toast(notice[0], notice[1]);
    if (event.type && event.type.startsWith("emergency")) refreshEmergency();
    scheduleRefresh();
  };
  source.onerror = () => {
    failures += 1;
    if (failures >= 3) {  // SSE fallback: slow refresh (api-spec §4)
      source.close();
      state.events = null;
      startFallback();
    }
  };
}

function startFallback() {
  if (state.fallbackTimer) return;
  state.fallbackTimer = setInterval(() => { scheduleRefresh(); refreshEmergency(); }, 30000);
}

function stopLive() {
  if (state.events) { state.events.close(); state.events = null; }
  clearInterval(state.fallbackTimer);
  state.fallbackTimer = null;
}

async function onSignedIn() {
  await loadAuth();
  connectEvents();
  await refreshEmergency();
  if (!location.hash || location.hash === "#/login") location.hash = "#/today";
  render();
}

async function onSignedOut() {
  stopLive();
  try { await loadAuth(); } catch { state.auth = null; }
  renderEmergency();
  render();
}

export async function signOut() {
  try { await api.post("/api/auth/logout"); } catch { /* the session may already be gone */ }
  await onSignedOut();
}

function offlineBanner() {
  const el = document.getElementById("offline-banner");
  el.hidden = navigator.onLine;
}

async function boot() {
  document.getElementById("stop-button").addEventListener("click", openStopSheet);
  window.addEventListener("hashchange", render);
  window.addEventListener("online", offlineBanner);
  window.addEventListener("offline", offlineBanner);
  offlineBanner();
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  try {
    await loadAuth();
  } catch (err) {
    clear(document.getElementById("main")).appendChild(
      h("div", { class: "card error" }, h("h2", {}, "AI-COS is not reachable"), h("p", {}, errorText(err))));
    return;
  }
  if (state.auth.authenticated && state.auth.scope === "full") {
    connectEvents();
    refreshEmergency();
  }
  render();
}

export { badge };
boot();
