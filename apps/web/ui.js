// DOM helpers. Text is always set with textContent: nothing from the server or
// from an agent is ever parsed as HTML.

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on") && typeof value === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "class") {
      el.className = value;
    } else if (key === "value") {
      el.value = value;
    } else if (value === true) {
      el.setAttribute(key, "");
    } else {
      el.setAttribute(key, String(value));
    }
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function fmtTime(value) {
  if (!value) return "—";
  const d = new Date(value);
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function fmtRelative(value) {
  if (!value) return "—";
  const seconds = Math.round((Date.now() - new Date(value).getTime()) / 1000);
  const abs = Math.abs(seconds);
  const units = [[86400, "d"], [3600, "h"], [60, "m"]];
  for (const [size, unit] of units) {
    if (abs >= size) return seconds >= 0 ? `${Math.floor(abs / size)}${unit} ago` : `in ${Math.floor(abs / size)}${unit}`;
  }
  return seconds >= 0 ? "just now" : "soon";
}

export function money(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (Number.isNaN(n)) return String(value);
  return n < 1 && n > 0 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

export function shortId(id) {
  return id ? String(id).slice(0, 8) : "—";
}

const STATE_TONES = {
  accepted: "ok", completed: "ok", applied: "ok", approved: "ok", processed: "ok", succeeded: "ok",
  running: "info", in_progress: "info", in_review: "info", leased: "info", ready: "info",
  awaiting_approval: "warn", pending: "warn", clarification: "warn", blocked: "warn",
  revision: "warn", proposed: "muted", queued: "muted", analysis: "info", paused: "warn",
  failed: "bad", dead: "bad", rejected: "bad", cancelled: "muted", expired: "muted",
  consumed: "ok", superseded: "muted", unreviewed: "muted",
};

export function badge(state) {
  const label = String(state || "—").replace(/_/g, " ");
  return h("span", { class: `badge tone-${STATE_TONES[state] || "muted"}` }, label);
}

// A small Markdown subset rendered as DOM: headings, lists, quotes, bold,
// code spans and paragraphs. Everything else stays plain text.
export function markdown(source) {
  const root = h("div", { class: "md" });
  let list = null;
  for (const raw of String(source || "").split("\n")) {
    const line = raw.replace(/\s+$/, "");
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    const bullet = line.match(/^(\s*)[-*]\s+(.*)$/);
    const quote = line.match(/^\s*>\s?(.*)$/);
    if (!bullet) list = null;
    if (heading) {
      root.appendChild(h(`h${Math.min(heading[1].length + 2, 6)}`, {}, inline(heading[2])));
    } else if (bullet) {
      if (!list) { list = h("ul"); root.appendChild(list); }
      list.appendChild(h("li", { class: bullet[1].length ? "nested" : null }, inline(bullet[2])));
    } else if (quote) {
      root.appendChild(h("blockquote", {}, inline(quote[1])));
    } else if (line.trim()) {
      root.appendChild(h("p", {}, inline(line)));
    }
  }
  return root;
}

function inline(text) {
  const parts = [];
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`|_[^_]+_)/g;
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    const token = match[0];
    if (token.startsWith("**")) parts.push(h("strong", {}, token.slice(2, -2)));
    else if (token.startsWith("`")) parts.push(h("code", {}, token.slice(1, -1)));
    else parts.push(h("em", {}, token.slice(1, -1)));
    last = match.index + token.length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

// -- toasts and sheets --------------------------------------------------------
export function toast(message, tone = "info") {
  const host = document.getElementById("toasts");
  const el = h("div", { class: `toast tone-${tone}`, role: "status" }, message);
  host.appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

export function errorText(err) {
  if (!err) return "Something went wrong.";
  if (err.name === "NotAllowedError") return "The passkey prompt was cancelled or timed out.";
  const id = err.requestId ? ` (ref ${err.requestId.slice(0, 8)})` : "";
  return `${err.message || err}${id}`;
}

export function sheet(title, body, actions) {
  const backdrop = h("div", { class: "sheet-backdrop" });
  const close = () => backdrop.remove();
  const panel = h("div", { class: "sheet", role: "dialog", "aria-modal": "true", "aria-label": title },
    h("h2", {}, title), body,
    h("div", { class: "sheet-actions" },
      h("button", { class: "btn ghost", onClick: close }, "Cancel"),
      ...actions.map((a) => h("button", {
        class: `btn ${a.tone || "primary"}`,
        onClick: async (event) => {
          event.target.disabled = true;
          try { if ((await a.run()) !== false) close(); }
          catch (err) { toast(errorText(err), "bad"); }
          finally { event.target.disabled = false; }
        },
      }, a.label))));
  backdrop.addEventListener("click", (e) => { if (e.target === backdrop) close(); });
  backdrop.appendChild(panel);
  document.body.appendChild(backdrop);
  const first = panel.querySelector("textarea, input, select");
  if (first) first.focus();
  return close;
}

export function section(title, ...children) {
  return h("section", { class: "card" }, title ? h("h2", {}, title) : null, ...children);
}

export function empty(text) {
  return h("p", { class: "empty" }, text);
}

export function kv(pairs) {
  return h("dl", { class: "kv" }, ...pairs.filter(Boolean).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
}

export function button(label, onClick, tone = "secondary", extra = {}) {
  return h("button", {
    class: `btn ${tone}`, ...extra,
    onClick: async (event) => {
      const el = event.currentTarget;
      el.disabled = true;
      try { await onClick(event); }
      catch (err) { toast(errorText(err), "bad"); }
      finally { el.disabled = false; }
    },
  }, label);
}

export function meter(percent) {
  const value = percent === null || percent === undefined ? 0 : Math.min(Number(percent), 100);
  const tone = value >= 100 ? "bad" : value >= 80 ? "warn" : "ok";
  return h("meter", { class: `meter tone-${tone}`, min: 0, max: 100, low: 50, high: 80, optimum: 0,
    value: value.toFixed(1) });
}
