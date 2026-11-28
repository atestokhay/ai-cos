// Screens. Each view loads its data from the API and returns a DOM node.
import { api, ApiError, stepUp } from "./api.js";
import { navigate, refreshEmergency, render, signOut } from "./app.js";
import {
  badge, button, clear, empty, errorText, fmtRelative, fmtTime, h, kv, markdown, meter,
  money, section, sheet, shortId, toast,
} from "./ui.js";
import { createCredential, getAssertion, supported } from "./webauthn.js";

const DEPARTMENTS = {
  engineering: "Engineering", cybersecurity: "Cybersecurity", creative_design: "Creative & Design",
  business: "Business", marketing: "Marketing", orchestrator: "Orchestrator",
};
const dept = (key) => DEPARTMENTS[key] || key;
const ACTIVE_PROJECT_KEY = "aicos.activeProject";
const DRAFT_KEY = "aicos.draft.";

function store(key, value) {
  // Per-device conveniences only (drafts, active Workspace); never a token.
  try {
    if (value === undefined) return localStorage.getItem(key);
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch { /* storage may be unavailable */ }
  return null;
}

async function control(target_type, target_id, action, text = "") {
  await api.post("/api/control", { target_type, target_id, action, text });
  toast("Sent to the Orchestrator.", "ok");
  setTimeout(render, 1500);
}

function title(text, ...extra) {
  return h("header", { class: "view-head" }, h("h1", {}, text), ...extra);
}

function taskRow(task) {
  return h("a", { class: "row", href: `#/task/${task.id}` },
    h("div", { class: "row-main" },
      h("span", { class: "row-title" }, task.title || `Task ${shortId(task.id)}`),
      h("span", { class: "row-sub" }, `${dept(task.department)}${task.project_name ? " · " + task.project_name : ""}`)),
    h("div", { class: "row-side" }, badge(task.state), task.cost && Number(task.cost) > 0 ? h("span", { class: "muted" }, money(task.cost)) : null));
}

function eventRow(event) {
  const p = event.payload || {};
  const detail = p.title || p.name || (p.to ? `${p.from} → ${p.to}` : "") || p.status || "";
  return h("li", { class: "event" },
    h("span", { class: "event-type" }, event.type.replace(/[._]/g, " ")),
    h("span", { class: "event-detail" }, String(detail)),
    h("time", { datetime: event.created_at }, fmtRelative(event.created_at)));
}

// -- sign-in -------------------------------------------------------------------
export function login(auth, { onSignedIn, onRecovery }) {
  const root = h("div", { class: "login" }, h("h1", {}, "AI-COS"));
  if (!supported()) {
    root.appendChild(h("div", { class: "card error" }, "This browser does not support passkeys."));
    return root;
  }
  const status = h("p", { class: "muted", role: "status" });
  const fail = (err) => { status.textContent = errorText(err); };

  async function register() {
    const label = prompt("Name this passkey (e.g. ‘phone’)", "phone") || "passkey";
    const { challenge_id, options } = await api.post("/api/auth/register/options", {});
    const credential = await createCredential(options);
    await api.post("/api/auth/register/finish", { challenge_id, credential, label });
    toast("Passkey registered.", "ok");
    await onSignedIn();
  }

  if (auth && auth.authenticated && auth.scope === "recovery") {
    root.append(section("Register a passkey",
      h("p", {}, "This setup session can only register a passkey. Use your phone first; add a second device or security key afterwards."),
      button("Create passkey", () => register().catch(fail), "primary"), status));
    return root;
  }

  async function signIn() {
    const { challenge_id, options } = await api.post("/api/auth/login/options", {});
    const credential = await getAssertion(options);
    await api.post("/api/auth/login/finish", { challenge_id, credential });
    await onSignedIn();
  }

  const code = h("input", { type: "text", autocomplete: "one-time-code", placeholder: "Setup or recovery code",
    "aria-label": "Setup or recovery code" });
  async function redeem() {
    const value = code.value.trim();
    if (!value) return;
    const path = /^[A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4}$/i.test(value) ? "/api/auth/recovery" : "/api/auth/setup";
    await api.post(path, { code: value });
    await onRecovery();
  }

  if (auth && auth.enrolled) {
    root.appendChild(section("Sign in", button("Sign in with passkey", () => signIn().catch(fail), "primary"), status));
  } else {
    root.appendChild(section("Set up", h("p", {}, "Run this on the server console, then enter the code:"),
      h("pre", {}, "docker compose exec api python -m apps.api.admin setup-code \"Your Name\"")));
  }
  root.appendChild(section(auth && auth.enrolled ? "Lost your passkeys?" : "Enter setup code",
    h("p", { class: "muted" }, "A recovery code or a console setup code opens a short session that can only register a passkey."),
    h("div", { class: "inline-form" }, code, button("Continue", () => redeem().catch(fail)))));
  return root;
}

// -- Today -----------------------------------------------------------------------
export async function today({ auth }) {
  const [overview, inbox, system] = await Promise.all([
    api.get("/api/overview"), api.get("/api/inbox"), api.get("/api/system"),
  ]);
  let approvals = [];
  try { approvals = await api.get("/api/approvals?status=pending"); } catch { approvals = []; }
  const states = overview.task_states || {};
  const warnings = [];
  if (auth.passkeys < auth.min_passkeys) warnings.push(["Register a second passkey (phone plus another device or key).", "#/settings"]);
  if (!auth.recovery_codes_left) warnings.push(["Generate offline recovery codes and store them safely.", "#/settings"]);
  if (!system.gateway_reachable) warnings.push(["The gateway is not reachable: approvals and agent runs are unavailable.", "#/system"]);
  if (!system.workers.length) warnings.push(["No worker is running: commands and tasks will wait.", "#/system"]);

  const attention = approvals.length + inbox.clarifications.length + inbox.reviews.length
    + inbox.blocked.length + inbox.failed.length;
  return h("div", {},
    title("Today"),
    warnings.length ? h("div", { class: "card warn" }, h("ul", {}, warnings.map(([text, href]) =>
      h("li", {}, h("a", { href }, text))))) : null,
    h("div", { class: "stats" },
      stat("Needs you", attention, "#/inbox", attention ? "warn" : "ok"),
      stat("Running", states.running || 0, null),
      stat("In review", states.in_review || 0, null),
      stat("Spent today", money(overview.spend.today), "#/budget"),
      stat("This month", money(overview.spend.month), "#/budget")),
    section("Running now", overview.running.length ? h("div", { class: "rows" }, overview.running.map(taskRow)) : empty("Nothing is running.")),
    section("Active projects", overview.projects.length
      ? h("div", { class: "rows" }, overview.projects.map((p) => h("a", { class: "row", href: `#/project/${p.id}` },
        h("span", { class: "row-title" }, p.name), badge(p.status))))
      : h("div", {}, empty("No active projects."), h("a", { class: "btn primary", href: "#/command" }, "Describe a goal"))),
    section("Recent activity", overview.recent_events.length
      ? h("ul", { class: "events" }, overview.recent_events.map(eventRow)) : empty("No activity yet.")));
}

function stat(label, value, href, tone = "") {
  const body = [h("span", { class: "stat-value" }, String(value)), h("span", { class: "stat-label" }, label)];
  return href ? h("a", { class: `stat ${tone}`, href }, body) : h("div", { class: `stat ${tone}` }, body);
}

// -- Inbox -----------------------------------------------------------------------
export async function inbox() {
  const [items, approvals] = await Promise.all([
    api.get("/api/inbox"),
    api.get("/api/approvals?status=pending").catch((err) => { toast(errorText(err), "bad"); return []; }),
  ]);
  const answerForm = (c) => {
    const input = h("textarea", { rows: 3, maxlength: 10000, placeholder: "Your answer", "aria-label": "Answer" });
    return h("div", { class: "item" },
      h("p", {}, c.blocking ? badge("blocking") : null, " ", c.question),
      h("p", { class: "muted" }, c.project_name),
      input,
      button("Answer", async () => {
        if (!input.value.trim()) return;
        const result = await api.post(`/api/clarifications/${c.id}/answer`, { answer: input.value });
        toast(`Recorded as specification v${result.spec_version.number}.`, "ok");
        render();
      }, "primary"));
  };
  return h("div", {},
    title("Inbox"),
    section("Approvals", approvals.length ? h("div", { class: "rows" }, approvals.map((a) =>
      h("a", { class: "row", href: `#/approval/${a.id}` },
        h("div", { class: "row-main" },
          h("span", { class: "row-title" }, a.tool === "approve_plan" ? `Approve plan${a.plan ? ": " + a.plan.project_name : ""}` : a.tool),
          h("span", { class: "row-sub" }, `expires ${fmtRelative(a.expiry)}`)),
        badge(a.status)))) : empty("No approvals waiting.")),
    section("Questions from the Orchestrator", items.clarifications.length
      ? h("div", {}, items.clarifications.map(answerForm)) : empty("No open questions.")),
    section("Answers to review", items.reviews.length ? h("div", { class: "rows" }, items.reviews.map(taskRow)) : empty("Nothing to review.")),
    section("Reviews that did not complete", items.stalled_reviews.length
      ? h("div", { class: "rows" }, items.stalled_reviews.map((t) => taskRow({ ...t, state: "in_review" })))
      : empty("None.")),
    section("Blocked", items.blocked.length ? h("div", { class: "rows" }, items.blocked.map(taskRow)) : empty("Nothing is blocked.")),
    section("Failed", items.failed.length ? h("div", { class: "rows" }, items.failed.map(taskRow)) : empty("Nothing failed.")));
}

// -- Approval detail ---------------------------------------------------------------
export async function approval({ id }) {
  const a = await api.get(`/api/approvals/${id}`);
  const payload = a.payload || {};
  const plan = a.plan;
  const reason = h("textarea", { rows: 3, maxlength: 4000, placeholder: "Why (sent to the Orchestrator as your note)",
    "aria-label": "Reason" });
  const decided = a.status !== "pending";
  return h("div", {},
    title(a.tool === "approve_plan" ? "Approve plan" : `Approve ${a.tool}`, badge(a.status)),
    section("What you are approving",
      h("p", { class: "summary" }, a.risk_summary),
      kv([
        ["Target", payload.project_name ? `Project ${payload.project_name}` : (a.requested_by || "—")],
        ["Reversible", a.reversible ? "Yes — tasks can be cancelled" : "No"],
        ["Spending cap", payload.budget_envelope ? money(payload.budget_envelope) + " (becomes the project cap)" : "not set"],
        ["Tasks", payload.tasks ? String(payload.tasks.length) : "—"],
        ["Assumptions", payload.requirements ? String(payload.requirements.filter((r) => r.kind === "assumption").length) : "—"],
        ["Expires", `${fmtTime(a.expiry)} (${fmtRelative(a.expiry)})`],
        ["Payload hash", h("code", { class: "hash" }, a.payload_hash)],
        ["Specification", payload.spec_hash ? h("code", { class: "hash" }, payload.spec_hash) : "—"],
      ])),
    payload.requirements ? section("Requirements",
      h("ul", { class: "reqs" }, payload.requirements.map((r) => h("li", {},
        r.kind === "assumption" ? badge("assumption") : badge("quoted"), " ", r.text,
        r.quote ? h("blockquote", {}, r.quote) : null)))) : null,
    payload.tasks ? section("Tasks",
      h("ol", { class: "plan-tasks" }, payload.tasks.map((t) => h("li", {},
        h("strong", {}, t.title), ` · ${dept(t.department)}`,
        t.depends_on && t.depends_on.length ? h("span", { class: "muted" }, ` (after ${t.depends_on.join(", ")})`) : null,
        h("p", { class: "muted" }, t.acceptance_criteria))))) : null,
    plan && plan.rendered ? section("Agent explanation (unverified)",
      h("p", { class: "muted" }, "Written by the Orchestrator. The fields above, not this text, are what the approval binds."),
      markdown(plan.rendered)) : null,
    decided ? section(null, h("p", {}, `This approval is ${a.status}.`)) : h("div", { class: "actions sticky" },
      button("Approve with passkey", async () => {
        if (!navigator.onLine) throw new ApiError(0, { detail: "Approvals need a connection." });
        const assertion = await stepUp(`/api/approvals/${id}/step-up`);
        await api.post(`/api/approvals/${id}/approve`, assertion);
        toast("Approved. The Orchestrator will assign the work.", "ok");
        navigate("inbox");
      }, "primary"),
      button("Reject", () => {
        sheet("Reject this plan?", h("div", {}, h("p", {}, "The Orchestrator revises the plan using your reason."), reason), [{
          label: "Reject", tone: "danger",
          run: async () => {
            await api.post(`/api/approvals/${id}/reject`, { reason: reason.value });
            toast("Rejected.", "ok");
            navigate("inbox");
          },
        }]);
      }, "danger")));
}

// -- Projects --------------------------------------------------------------------
export async function projects() {
  const list = await api.get("/api/projects");
  const active = store(ACTIVE_PROJECT_KEY);
  return h("div", {},
    title("Projects", h("a", { class: "btn primary", href: "#/command" }, "New")),
    list.length ? h("div", { class: "rows" }, list.map((p) => h("a", { class: "row", href: `#/project/${p.id}` },
      h("div", { class: "row-main" },
        h("span", { class: "row-title" }, p.name, p.id === active ? h("span", { class: "pill" }, "active") : null),
        h("span", { class: "row-sub" }, `${p.accepted}/${p.tasks} tasks accepted · spec v${p.spec_version || 1} · ${money(p.spent)}`)),
      badge(p.status)))) : empty("No projects yet. Describe a goal in Command."));
}

const NEXT_GATE = {
  analysis: "The Orchestrator is analysing the specification.",
  clarification: "Answer the Orchestrator's questions in the Inbox.",
  awaiting_approval: "Approve or reject the plan in the Inbox.",
  in_progress: "Departments are working; reviews run as tasks finish.",
  paused: "Paused by you.", completed: "Complete.", cancelled: "Cancelled.",
};

export async function project({ id, sub }) {
  const p = await api.get(`/api/projects/${id}`);
  const tab = sub || "overview";
  const tabs = [["overview", "Overview"], ["spec", "Spec"], ["requirements", "Requirements"],
    ["tasks", "Tasks"], ["evidence", "Evidence"], ["cost", "Cost"], ["timeline", "Timeline"]];
  const isActive = store(ACTIVE_PROJECT_KEY) === p.id;
  const head = title(p.name, badge(p.status));
  const tabBar = h("nav", { class: "tabs" }, tabs.map(([key, label]) =>
    h("a", { href: `#/project/${id}/${key}`, class: key === tab ? "active" : null }, label)));
  const body = ({
    overview: () => projectOverview(p, isActive),
    spec: () => projectSpec(p),
    requirements: () => projectRequirements(p),
    tasks: () => section("Tasks", p.tasks.length ? h("div", { class: "rows" }, p.tasks.map(taskRow)) : empty("No tasks yet.")),
    evidence: () => section("Evidence", p.evidence.length ? h("table", { class: "table" },
      h("thead", {}, h("tr", {}, ["Task", "Kind", "Source", "Hash", "When"].map((c) => h("th", {}, c)))),
      h("tbody", {}, p.evidence.map((e) => h("tr", {}, h("td", {}, h("a", { href: `#/task/${e.task_id}` }, e.title)),
        h("td", {}, e.kind), h("td", {}, e.source), h("td", {}, h("code", {}, shortId(e.hash))), h("td", {}, fmtRelative(e.created_at))))))
      : empty("No evidence yet.")),
    cost: () => h("div", {},
      section("By department", costTable(p.cost.by_department, "department", dept)),
      section("By tier", costTable(p.cost.by_tier, "tier", (t) => t || "unknown"))),
    timeline: () => section("Timeline", p.timeline.length ? h("ul", { class: "events" }, p.timeline.map(eventRow)) : empty("No events.")),
  }[tab] || (() => empty("Unknown tab.")))();
  return h("div", {}, head, tabBar, body);
}

function costTable(rows, key, label) {
  if (!rows.length) return empty("No spend recorded.");
  return h("table", { class: "table" }, h("tbody", {}, rows.map((r) => h("tr", {},
    h("td", {}, label(r[key])), h("td", { class: "num" }, money(r.cost))))));
}

function projectOverview(p, isActive) {
  const current = p.plans.find((x) => ["applied", "awaiting_approval", "proposed"].includes(x.status));
  const work = p.tasks.filter((t) => t.kind === "work");
  return h("div", {},
    section("Status",
      kv([
        ["Next gate", NEXT_GATE[p.status] || p.status],
        ["Specification", p.specs.length ? `v${p.specs[0].number}` : "—"],
        ["Tasks", `${work.filter((t) => t.state === "accepted").length}/${work.length} accepted`],
        ["Spending cap", p.spending_cap ? money(p.spending_cap) : "not set"],
        ["Business line", p.business_line || "—"],
      ]),
      h("div", { class: "actions" },
        button(isActive ? "Active Workspace" : "Make active Workspace", () => {
          store(ACTIVE_PROJECT_KEY, p.id); toast("Workspace selected.", "ok"); render();
        }, isActive ? "ghost" : "secondary", { disabled: isActive }),
        p.status === "paused"
          ? button("Resume", () => control("project", p.id, "resume"))
          : !["completed", "cancelled"].includes(p.status) ? button("Pause", () => control("project", p.id, "pause")) : null,
        !["completed", "cancelled"].includes(p.status) ? button("Cancel project", () => {
          sheet("Cancel this project?", h("p", {}, "Tasks that are not running are cancelled. This cannot be undone."),
            [{ label: "Cancel project", tone: "danger", run: () => control("project", p.id, "cancel") }]);
        }, "danger") : null)),
    current ? section(`Plan · ${current.status.replace(/_/g, " ")}`,
      current.approval_id && current.status === "awaiting_approval"
        ? h("a", { class: "btn primary", href: `#/approval/${current.approval_id}` }, "Review and approve") : null,
      current.rendered ? markdown(current.rendered) : empty("No plan text.")) : null,
    p.clarifications.length ? section("Clarifications", h("ul", { class: "reqs" }, p.clarifications.map((c) =>
      h("li", {}, c.blocking ? badge("blocking") : null, " ", c.question,
        h("p", { class: c.answer ? "" : "muted" }, c.answer ? `Answer: ${c.answer}` : "Unanswered — see Inbox"))))) : null);
}

function projectSpec(p) {
  const viewer = h("div", {}, empty("Select a version."));
  const show = async (number) => {
    const spec = await api.get(`/api/projects/${p.id}/specs/${number}`);
    clear(viewer).append(
      kv([["Version", `v${spec.number}`], ["Hash", h("code", { class: "hash" }, spec.hash)], ["Saved", fmtTime(spec.created_at)]]),
      h("pre", { class: "spec" }, spec.text),
      spec.diff ? h("details", {}, h("summary", {}, `Changes from v${spec.number - 1}`), h("pre", { class: "diff" },
        spec.diff.split("\n").map((line) => h("span", { class: line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : null }, line + "\n")))) : null);
  };
  if (p.specs.length) show(p.specs[0].number).catch((e) => toast(errorText(e), "bad"));
  const amend = h("textarea", { rows: 8, maxlength: 100000, placeholder: "The full amended specification (stored verbatim as a new version)",
    "aria-label": "Amended specification" });
  return h("div", {},
    section("Versions", h("div", { class: "chips" }, p.specs.map((s) => button(`v${s.number}`, () => show(s.number), "ghost"))), viewer),
    section("Amend", amend, button("Save as new version", async () => {
      if (!amend.value.trim()) return;
      const result = await api.post(`/api/projects/${p.id}/amendments`, { specification: amend.value });
      toast(`Saved as v${result.spec_version.number}; the Orchestrator re-plans.`, "ok");
      render();
    }, "primary")));
}

function projectRequirements(p) {
  if (!p.requirements.length) return section("Requirements", empty("No requirements yet."));
  return section("Requirement ledger", h("table", { class: "table" },
    h("thead", {}, h("tr", {}, ["Requirement", "Kind", "Tasks", "Evidence"].map((c) => h("th", {}, c)))),
    h("tbody", {}, p.requirements.map((r) => h("tr", {},
      h("td", {}, r.text, r.quote ? h("blockquote", {}, r.quote) : null),
      h("td", {}, badge(r.kind)),
      h("td", {}, (r.tasks || []).map((t) => h("div", {}, h("a", { href: `#/task/${t.task_id}` }, t.title), " ", badge(t.state)))),
      h("td", {}, r.has_evidence ? badge("accepted") : h("span", { class: "muted" }, "none")))))));
}

// -- Task ------------------------------------------------------------------------------
export async function task({ id }) {
  const t = await api.get(`/api/tasks/${id}`);
  const note = h("textarea", { rows: 2, maxlength: 4000, placeholder: "Add a note to this task", "aria-label": "Note" });
  const actions = [];
  if (["proposed", "ready", "blocked", "revision"].includes(t.state)) actions.push(button("Cancel", () => control("task", id, "cancel"), "danger"));
  if (["blocked", "failed"].includes(t.state)) actions.push(button("Retry", () => control("task", id, "retry")));
  if (t.state === "in_review" && t.kind !== "analysis") {
    actions.push(button("Accept", () => control("task", id, "accept"), "primary"));
    actions.push(button("Request changes", () => {
      const why = h("textarea", { rows: 3, maxlength: 4000, "aria-label": "Changes" });
      sheet("Request changes", why, [{ label: "Send", run: () => control("task", id, "request_changes", why.value) }]);
    }));
  }
  return h("div", {},
    title(t.title || `Task ${shortId(t.id)}`, badge(t.state)),
    section("Assignment", kv([
      ["Project", t.project_id ? h("a", { href: `#/project/${t.project_id}` }, t.project_name) : "—"],
      ["Department", dept(t.department)],
      ["Owner", `${t.owner_role || "agent"} ${shortId(t.owner_agent_id)}`],
      ["Kind", t.kind],
      ["Revision round", `${t.revision_round} of 2`],
      ["Cost", money(t.cost)],
    ]), h("h3", {}, "Acceptance criteria"), h("p", { class: "pre" }, t.acceptance_criteria || "—"),
    t.requirements.length ? [h("h3", {}, "Requirements"), h("ul", {}, t.requirements.map((r) => h("li", {}, badge(r.kind), " ", r.text)))] : null,
    t.dependencies.length ? [h("h3", {}, "Depends on"), h("ul", {}, t.dependencies.map((d) => h("li", {}, h("a", { href: `#/task/${d.id}` }, d.title), " ", badge(d.state))))] : null,
    actions.length ? h("div", { class: "actions" }, actions) : null),
    section("Records", t.records.length ? h("div", { class: "records" }, t.records.map(recordView)) : empty("No records yet.")),
    section("Evidence", t.evidence.length ? h("ul", {}, t.evidence.map((e) => h("li", {},
      `${e.kind} · ${e.source} · ${e.reference} · `, h("code", {}, shortId(e.hash))))) : empty("No evidence yet.")),
    section("Runs", t.jobs.length ? h("div", {}, t.jobs.map((j) => h("details", { class: "job" },
      h("summary", {}, `${j.type.replace(/_/g, " ")} · `, badge(j.state), ` · attempt ${j.attempt_count}/${j.max_attempts}`),
      j.runs.map((r) => h("div", { class: "run" },
        h("p", {}, badge(r.state), ` ${fmtTime(r.started_at)} · ${r.steps_used} steps · ${money(r.cost)}`),
        h("ol", { class: "steps" }, (r.steps || []).map((s) => h("li", {},
          `${s.kind.replace("_", " ")}`, s.usage ? h("span", { class: "muted" },
            ` · ${s.usage.input_tokens ?? "?"} in / ${s.usage.output_tokens ?? "?"} out`) : null)))))))) : empty("No runs yet.")),
    section("Note", note, button("Add note", async () => {
      if (!note.value.trim()) return;
      await control("task", id, "note", note.value);
    })));
}

function recordView(r) {
  const p = r.payload || {};
  const body = [];
  if (p.summary) body.push(h("p", {}, p.summary));
  if (p.reason) body.push(h("p", {}, p.reason));
  if (p.text) body.push(h("p", {}, p.text));
  if (p.decision) body.push(h("p", {}, badge(p.decision === "approved" ? "approved" : "revision"), " ", p.comments || ""));
  if (p.assignee) body.push(h("p", { class: "muted" }, `Assigned to ${shortId(p.assignee)} · ${p.requirement_ids.length} requirement(s)`));
  if (p.deliverable) body.push(h("details", {}, h("summary", {}, "Deliverable (agent output, unverified)"), markdown(p.deliverable)));
  return h("article", { class: `record kind-${r.kind}` },
    h("header", {}, h("strong", {}, r.kind.replace(/_/g, " ")), " ",
      h("span", { class: "muted" }, `from ${r.sender === "founder" ? "you" : shortId(r.sender)} · ${fmtRelative(r.created_at)}`),
      r.status === "rejected" ? badge("rejected") : null),
    body);
}

// -- Command --------------------------------------------------------------------------
export async function command() {
  const projectsList = await api.get("/api/projects");
  const active = store(ACTIVE_PROJECT_KEY);
  const draftKey = DRAFT_KEY + "new";
  const name = h("input", { type: "text", maxlength: 120, placeholder: "Project name", "aria-label": "Project name" });
  const line = h("input", { type: "text", maxlength: 120, placeholder: "Business line (optional)", "aria-label": "Business line" });
  const spec = h("textarea", { rows: 12, maxlength: 100000, placeholder: "Describe the goal. This text is stored exactly as written.",
    "aria-label": "Specification", value: store(draftKey) || "" });
  spec.addEventListener("input", () => store(draftKey, spec.value));  // draft autosave
  const file = h("input", { type: "file", accept: ".md,.markdown,.txt,text/markdown,text/plain", "aria-label": "Import Markdown" });
  file.addEventListener("change", async () => {
    const f = file.files[0];
    if (!f) return;
    if (f.size > 100000) { toast("That file is larger than 100 KB.", "bad"); return; }
    spec.value = await f.text();
    store(draftKey, spec.value);
  });

  const question = h("textarea", { rows: 3, maxlength: 4000, placeholder: "Ask the Orchestrator", "aria-label": "Question" });
  const questionProject = h("select", { "aria-label": "Workspace" },
    h("option", { value: "" }, "No project"),
    projectsList.map((p) => h("option", { value: p.id, selected: p.id === active }, p.name)));

  const history = await api.get("/api/commands?limit=20");
  return h("div", {},
    title("Command"),
    section("New project",
      name, line, spec,
      h("label", { class: "file" }, "Import Markdown ", file),
      button("Submit specification", async () => {
        if (!name.value.trim() || !spec.value.trim()) { toast("A name and a specification are needed.", "bad"); return; }
        const result = await api.post("/api/projects", { name: name.value, business_line: line.value, specification: spec.value });
        store(draftKey, null);
        store(ACTIVE_PROJECT_KEY, result.project_id);
        toast(`Saved as v${result.spec_version.number} · ${result.spec_version.hash.slice(0, 12)}…`, "ok");
        navigate(`project/${result.project_id}`);
      }, "primary")),
    section("Question", questionProject, question, button("Ask", async () => {
      if (!question.value.trim()) return;
      await api.post("/api/questions", { text: question.value, project_id: questionProject.value || null });
      toast("Asked. The answer arrives in your Inbox.", "ok");
      question.value = "";
      render();
    })),
    section("Recent commands", history.length ? h("table", { class: "table" }, h("tbody", {}, history.map((c) => h("tr", {},
      h("td", {}, c.type.replace(/_/g, " ")), h("td", {}, badge(c.status)),
      h("td", { class: "muted" }, c.result && c.result.error ? c.result.error : ""),
      h("td", {}, fmtRelative(c.created_at)))))) : empty("No commands yet.")));
}

// -- Company ------------------------------------------------------------------------------
export async function company() {
  const data = await api.get("/api/company");
  return h("div", {},
    title("Company"),
    h("div", { class: "cards" }, data.departments.map((d) => h("section", { class: "card" },
      h("h2", {}, d.name, " ", d.paused ? badge("paused") : null),
      kv([["Open tasks", String(d.open_tasks)], ["Accepted", String(d.accepted)],
        ["First-pass acceptance", d.first_pass_rate === null ? "insufficient data" : `${Math.round(d.first_pass_rate * 100)}%`],
        ["Spend", money(d.cost)]]),
      d.goals ? h("p", {}, d.goals) : null,
      button(d.paused ? "Resume department" : "Pause department",
        () => control("department", d.key, d.paused ? "resume" : "pause"))))),
    section("Agents (read-only definitions)", h("div", {}, data.agents.map((a) => h("details", { class: "agent" },
      h("summary", {}, `${dept(a.department)} · ${a.role}`, " ", badge(a.version_status || "none"), a.tier ? h("span", { class: "muted" }, ` ${a.tier}`) : null),
      kv([["Agent", shortId(a.id)], ["Version", shortId(a.version_id)],
        ["Requested tools", (a.requested_tools || []).join(", ") || "none"]]),
      h("p", { class: "pre" }, a.instructions || ""))))));
}

// -- Budget & usage ---------------------------------------------------------------------------
export async function budget() {
  const [usage, budgets, providers] = await Promise.all([
    api.get("/api/usage"),
    api.get("/api/budgets").catch((err) => { toast(errorText(err), "bad"); return []; }),
    api.get("/api/providers"),
  ]);
  const month = usage.month;
  const scope = h("select", { "aria-label": "Scope" }, ["month", "day", "project", "department", "task", "run"].map((s) => h("option", { value: s }, s)));
  const scopeId = h("input", { type: "text", maxlength: 200, value: "global", "aria-label": "Scope id",
    placeholder: "global, a project id or a department key" });
  const cap = h("input", { type: "number", min: 0, step: "0.01", placeholder: "Cap in USD", "aria-label": "Cap" });
  scope.addEventListener("change", () => { scopeId.value = ["month", "day"].includes(scope.value) ? "global" : ""; });
  return h("div", {},
    title("Budget & usage"),
    section("Caps", budgets.length ? h("div", { class: "rows" }, budgets.map((b) => h("div", { class: "row" },
      h("div", { class: "row-main" }, h("span", { class: "row-title" }, `${b.scope} · ${b.scope === "department" ? dept(b.scope_id) : b.scope_id}`),
        h("span", { class: "row-sub" }, `${money(b.spent)} of ${money(b.cap)}${b.percent === null ? "" : ` · ${b.percent.toFixed(1)}%`}`)),
      meter(b.percent)))) : empty("No caps set. Without a cap, only the provider's prepaid balance limits spend."),
    h("h3", {}, "Set a cap (passkey required)"),
    h("div", { class: "inline-form" }, scope, scopeId, cap,
      button("Set cap", async () => {
        const change = { scope: scope.value, scope_id: scopeId.value.trim(), cap: cap.value };
        if (!change.scope_id || cap.value === "") { toast("Scope id and cap are required.", "bad"); return; }
        const assertion = await stepUp("/api/budgets/step-up", change);
        await api.put("/api/budgets", { ...change, ...assertion });
        toast("Cap saved.", "ok");
        render();
      }, "primary"))),
    section("This month", kv([
      ["Spend", money(month.month_cost)],
      ["Projected month-end (estimate)", money(month.projected_month_cost_estimate)],
      ["Model calls", String(month.calls)], ["Errors", String(month.errors)],
      ["Cache hit ratio", month.cache_hit_ratio === null ? "—" : `${(month.cache_hit_ratio * 100).toFixed(1)}%`],
      ["Output tokens", String(month.output_tokens)],
    ]), h("p", { class: "muted" }, "The provider's prepaid balance is not read by AI-COS; check it with the provider.")),
    section("By tier", h("table", { class: "table" }, h("tbody", {}, usage.by_tier.map((r) => h("tr", {},
      h("td", {}, r.tier || "unknown"), h("td", { class: "num" }, `${r.input_tokens} in / ${r.output_tokens} out`), h("td", { class: "num" }, money(r.cost))))))),
    section("By department", costTable(usage.by_department, "department", dept)),
    section("By project", costTable(usage.by_project, "name", (n) => n)),
    section("Daily spend (30 days)", usage.by_day.length ? h("div", { class: "bars" }, (() => {
      const max = Math.max(...usage.by_day.map((d) => Number(d.cost)), 0.0001);
      return usage.by_day.map((d) => {
        const bar = h("div", { class: "bar", title: `${fmtTime(d.day)}: ${money(d.cost)}` });
        bar.style.height = `${Math.max(2, (Number(d.cost) / max) * 100)}%`;
        return bar;
      });
    })()) : empty("No spend yet.")),
    section("Providers and models",
      providers.providers && providers.providers.length ? h("ul", {}, providers.providers.map((p) => h("li", {}, `${p.provider}: credential configured · circuit ${p.circuit}`)))
        : h("p", { class: "warn-text" }, "No provider credential is configured in the gateway: model calls fail until DEEPSEEK_API_KEY is set."),
      h("table", { class: "table" }, h("thead", {}, h("tr", {}, ["Model", "Tier", "Capabilities", "In/Out $/M", "Enabled"].map((c) => h("th", {}, c)))),
        h("tbody", {}, providers.models.map((m) => h("tr", {}, h("td", {}, m.model_id), h("td", {}, m.tier),
          h("td", {}, (m.capabilities || []).join(", ")), h("td", { class: "num" }, `${Number(m.input_price_per_mtok)}/${Number(m.output_price_per_mtok)}`),
          h("td", {}, m.enabled ? "yes" : "no"))))),
      h("p", { class: "muted" }, "Models are configured in the model registry and provider keys in the gateway's environment; neither is editable from the browser.")));
}

// -- Audit -------------------------------------------------------------------------------------
export async function audit() {
  const query = h("input", { type: "search", maxlength: 200, placeholder: "Search events, actors, subjects", "aria-label": "Search" });
  const results = h("div", {});
  const load = async () => {
    const q = (query.value || "").trim();
    const entries = await api.get(`/api/audit${q ? `?q=${encodeURIComponent(q)}` : ""}`);
    clear(results).appendChild(entries.length ? h("table", { class: "table" },
      h("thead", {}, h("tr", {}, ["Event", "Actor", "Subject", "When"].map((c) => h("th", {}, c)))),
      h("tbody", {}, entries.map((e) => h("tr", {}, h("td", {}, e.event), h("td", {}, e.actor),
        h("td", { class: "wrap" }, e.subject), h("td", {}, fmtTime(e.recorded_at)))))) : empty("No entries."));
  };
  query.addEventListener("keydown", (e) => { if (e.key === "Enter") load().catch((err) => toast(errorText(err), "bad")); });
  const [chain, verdicts, policy] = await Promise.all([api.get("/api/audit/verify"), api.get("/api/verdicts?limit=50"), api.get("/api/policy")]);
  await load();
  return h("div", {},
    title("Audit"),
    section("Audit chain", h("p", {}, chain.intact ? badge("accepted") : badge("failed"), " ",
      chain.intact ? `Intact across ${chain.rows} entries.` : `Broken at ${chain.broken_at}.`)),
    section("Audit log (read-only)", h("div", { class: "inline-form" }, query, button("Search", load)), results),
    section("Governance verdicts", h("table", { class: "table" }, h("tbody", {}, verdicts.map((v) => h("tr", {},
      h("td", {}, v.tool), h("td", {}, v.permission_level.toUpperCase()), h("td", {}, badge(v.decision === "allow" ? "approved" : "rejected")),
      h("td", { class: "wrap muted" }, v.reason), h("td", {}, fmtRelative(v.issued_at))))))),
    section("Policy and permitted tools",
      kv([["Policy version", shortId(policy.policy_version_id)], ["Git commit", policy.git_commit], ["Active since", fmtTime(policy.activated_at)]]),
      h("table", { class: "table" }, h("tbody", {}, Object.entries(policy.tools).map(([tool, level]) => h("tr", {},
        h("td", {}, tool), h("td", {}, level.toUpperCase()))))),
      h("p", { class: "muted" }, "Anything not listed is denied (L4). Policy changes are made by you in Git and reviewed; they cannot be made from here."),
      h("h3", {}, "Tools each agent requests"),
      h("ul", {}, policy.agents.filter((a) => (a.requested_tools || []).length).map((a) =>
        h("li", {}, `${dept(a.department)} ${a.role}: ${a.requested_tools.join(", ")}`)))));
}

// -- Memory --------------------------------------------------------------------------------------
export async function memory({ sub }) {
  const status = sub || "proposed";
  const entries = await api.get(`/api/memory?status=${encodeURIComponent(status)}`);
  const kind = h("select", { "aria-label": "Kind" }, h("option", { value: "department_knowledge" }, "Department knowledge"),
    h("option", { value: "lesson" }, "Lesson (cite evidence:, record: or task:)"));
  const scope = h("select", { "aria-label": "Scope" }, h("option", { value: "department" }, "Department"), h("option", { value: "project" }, "Project"));
  const scopeId = h("input", { type: "text", maxlength: 100, placeholder: "Department key or project id", "aria-label": "Scope id" });
  const source = h("input", { type: "text", maxlength: 500, placeholder: "Source (URL, document, evidence:<id>)", "aria-label": "Source" });
  const content = h("textarea", { rows: 4, maxlength: 10000, placeholder: "What should agents know?", "aria-label": "Content" });
  return h("div", {},
    title("Memory"),
    h("nav", { class: "tabs" }, ["proposed", "approved", "unreviewed", "rejected", "superseded"].map((s) =>
      h("a", { href: `#/memory/${s}`, class: s === status ? "active" : null }, s))),
    section(null, entries.length ? h("div", {}, entries.map((e) => h("article", { class: "record" },
      h("header", {}, h("strong", {}, e.kind.replace(/_/g, " ")), " ", badge(e.status),
        h("span", { class: "muted" }, ` ${e.scope}${e.scope_id ? ":" + (e.scope === "department" ? dept(e.scope_id) : shortId(e.scope_id)) : ""} · ${e.source} · by ${e.author === "founder" ? "you" : shortId(e.author)}`)),
      h("p", { class: "pre" }, e.content),
      ["proposed", "unreviewed"].includes(e.status) ? h("div", { class: "actions" },
        button("Approve", async () => { await api.post(`/api/memory/${e.id}/review`, { decision: "approved" }); render(); }, "primary"),
        button("Reject", async () => { await api.post(`/api/memory/${e.id}/review`, { decision: "rejected" }); render(); }, "danger")) : null)))
      : empty(`No ${status} entries.`)),
    section("Add knowledge", kind, scope, scopeId, source, content, button("Save (approved)", async () => {
      await api.post("/api/memory", { kind: kind.value, scope: scope.value, scope_id: scopeId.value.trim(),
        source: source.value.trim(), content: content.value });
      toast("Saved.", "ok");
      navigate("memory/approved");
    }, "primary")));
}

// -- System ----------------------------------------------------------------------------------------
export async function system() {
  const [s, accounts] = await Promise.all([
    api.get("/api/system"),
    api.get("/api/credentials").catch(() => []),
  ]);
  return h("div", {},
    title("System"),
    section("Health", kv([
      ["Database", s.database], ["Gateway", s.gateway_reachable ? "reachable" : "unreachable"],
      ["Workers", String(s.workers.length)], ["Last event", String(s.last_event_id)],
    ])),
    section("Workers", s.workers.length ? h("ul", {}, s.workers.map((w) => h("li", {},
      `${w.hostname} · ${w.state} · heartbeat ${fmtRelative(w.last_heartbeat)}`))) : empty("No live worker.")),
    section("Job queue", kv(Object.entries(s.jobs).map(([k, v]) => [k, String(v)]))),
    section("Connected accounts", accounts.length ? h("div", { class: "rows" }, accounts.map((a) =>
      h("div", { class: "row" }, h("div", { class: "row-main" },
        h("span", { class: "row-title" }, `${a.kind.replace(/_/g, " ")} · ${a.account}`),
        h("span", { class: "row-sub" }, `${a.owner}${a.product ? " " + a.product : ""} · ${a.scopes.join(", ")}`)))))
      : empty("No company or product account is connected. Credentials are configured on the server only.")));
}

// -- Settings -------------------------------------------------------------------------------------
export async function settings({ auth }) {
  const [passkeys, sessions] = await Promise.all([api.get("/api/auth/passkeys"), api.get("/api/auth/sessions")]);
  const codesBox = h("div", {});
  return h("div", {},
    title("Settings"),
    section("Passkeys",
      passkeys.length < auth.min_passkeys ? h("p", { class: "warn-text" }, `Register at least ${auth.min_passkeys} passkeys: your phone and a second device or security key.`) : null,
      h("div", { class: "rows" }, passkeys.map((p) => h("div", { class: "row" },
        h("div", { class: "row-main" }, h("span", { class: "row-title" }, p.label),
          h("span", { class: "row-sub" }, `added ${fmtRelative(p.created_at)} · last used ${fmtRelative(p.last_used_at)}`)),
        passkeys.length > 1 ? button("Revoke", async () => {
          const step_up = await stepUp("/api/auth/step-up/options", { action: "passkey_revoke", target_id: p.id });
          await api.post(`/api/auth/passkeys/${p.id}/revoke`, { step_up });
          toast("Passkey revoked.", "ok");
          render();
        }, "danger") : null))),
      button("Add a passkey", async () => {
        const label = prompt("Name this passkey", "security key") || "passkey";
        const step_up = await stepUp("/api/auth/step-up/options", { action: "passkey_add" });
        const { challenge_id, options } = await api.post("/api/auth/register/options", { step_up });
        const credential = await createCredential(options);
        await api.post("/api/auth/register/finish", { challenge_id, credential, label });
        toast("Passkey added.", "ok");
        render();
      }, "primary")),
    section("Recovery codes",
      h("p", {}, `${auth.recovery_codes_left || 0} unused codes. Each opens one short session that can only register a passkey.`),
      button("Generate new codes", async () => {
        const step_up = await stepUp("/api/auth/step-up/options", { action: "recovery_codes" });
        const { codes } = await api.post("/api/auth/recovery-codes", { step_up });
        clear(codesBox).append(h("p", { class: "warn-text" }, "Write these down and store them offline. They are shown once; older codes no longer work."),
          h("pre", { class: "codes" }, codes.join("\n")));
      }), codesBox),
    section("Sessions", h("div", { class: "rows" }, sessions.map((s) => h("div", { class: "row" },
      h("div", { class: "row-main" }, h("span", { class: "row-title" }, s.current ? "This session" : `Session ${shortId(s.id)}`),
        h("span", { class: "row-sub" }, `started ${fmtRelative(s.created_at)} · expires ${fmtRelative(s.expires_at)}`)),
      s.current ? null : button("Sign out", async () => { await api.post(`/api/auth/sessions/${s.id}/revoke`); render(); }, "ghost")))),
    button("Sign out of this device", signOut, "secondary")),
    await notificationsSection());
}

const CATEGORY_LABELS = {
  approval: "Approvals", blocked: "Blocked escalations", budget: "Budget thresholds",
  health: "Health alerts", completion: "Completions",
};

function isIos() {
  return /iPad|iPhone|iPod/.test(navigator.userAgent || "")
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
}

function isStandalone() {
  return navigator.standalone === true
    || (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
}

function keyBytes(b64url) {
  const pad = "=".repeat((4 - (b64url.length % 4)) % 4);
  const raw = atob((b64url + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

async function notificationsSection() {
  const [config, subs] = await Promise.all([api.get("/api/push/config"), api.get("/api/push/subscriptions")]);
  const supportedHere = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const notes = [];
  if (!window.isSecureContext || location.protocol !== "https:") {
    notes.push("Push needs the HTTPS address (for example your Tailscale *.ts.net address); it does not work on http.");
  }
  if (isIos() && !isStandalone()) {
    notes.push("On iPhone and iPad, add AI-COS to the Home Screen first (Share → Add to Home Screen), then open it from there and enable notifications. iOS 16.4 or later is needed.");
  }
  if (!config.public_key) notes.push("Push is not configured on the server yet (VAPID key missing).");
  if (!supportedHere) notes.push("This browser does not support Web Push.");
  const chosen = new Set(config.categories);
  const toggles = config.categories.map((c) => {
    const box = h("input", { type: "checkbox", checked: true, "aria-label": CATEGORY_LABELS[c] || c });
    box.addEventListener("change", () => { if (box.checked) chosen.add(c); else chosen.delete(c); });
    return h("label", { class: "check" }, box, " ", CATEGORY_LABELS[c] || c);
  });
  const canEnable = supportedHere && config.public_key && window.isSecureContext && !(isIos() && !isStandalone());
  return section("Notifications",
    notes.length ? h("ul", { class: "warn-text" }, notes.map((n) => h("li", {}, n))) : null,
    h("p", { class: "muted" }, "Pushes carry a short message and a link; details stay in the app."),
    h("div", { class: "checks" }, toggles),
    h("div", { class: "actions" },
      // Permission is asked only from this button (a user gesture, required on iOS).
      button("Enable on this device", async () => {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") { toast("Notifications were not allowed.", "bad"); return; }
        const registration = await navigator.serviceWorker.ready;
        const subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true, applicationServerKey: keyBytes(config.public_key),
        });
        const json = subscription.toJSON();
        await api.post("/api/push/subscriptions", {
          endpoint: json.endpoint, keys: json.keys, label: navigator.userAgent.slice(0, 80),
          categories: [...chosen],
        });
        toast("Notifications enabled on this device.", "ok");
        render();
      }, "primary", { disabled: !canEnable }),
      button("Send a test", async () => {
        const result = await api.post("/api/push/test");
        toast(result.configured ? `Sent to ${result.delivered} device(s).` : "Push is not configured on the server.",
          result.delivered ? "ok" : "bad");
      })),
    subs.length ? h("div", { class: "rows" }, subs.map((s) => h("div", { class: "row" },
      h("div", { class: "row-main" }, h("span", { class: "row-title" }, s.label || s.service),
        h("span", { class: "row-sub" }, `${s.categories.map((c) => CATEGORY_LABELS[c] || c).join(", ")} · last delivered ${fmtRelative(s.last_success_at)}`)),
      button("Remove", async () => { await api.post(`/api/push/subscriptions/${s.id}/revoke`); render(); }, "ghost"))))
      : empty("No device receives notifications yet."));
}

export async function more() {
  return h("div", {}, title("More"), h("div", { class: "rows" },
    [["budget", "Budget & usage"], ["audit", "Audit"], ["memory", "Memory"], ["system", "System"], ["settings", "Settings"]]
      .map(([k, label]) => h("a", { class: "row", href: `#/${k}` }, h("span", { class: "row-title" }, label)))));
}

export { refreshEmergency };
