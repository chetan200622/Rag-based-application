// Shared DOM helpers, SVG icons, badges, markdown sanitizer, modal & toast utilities.
// All untrusted text is assigned through textContent / h() or sanitized via DOMPurify.

const ICONS = {
  dashboard: "M3 13h8V3H3zM13 21h8v-6h-8zM13 3v8h8V3zM3 21h8v-4H3z",
  calendar: "M8 2v4M16 2v4M3 10h18M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z",
  user: "M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z",
  users: "M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75",
  plus: "M12 5v14M5 12h14",
  chat: "M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z",
  check: "M5 12.5l4.5 4.5L19 7.5",
  x: "M6 6l12 12M18 6L6 18",
  bell: "M18 16v-5a6 6 0 1 0-12 0v5l-2 2h16zM10 21h4",
  send: "M22 2L11 13M22 2l-7 20-4-9-9-4z",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM21 21l-4.5-4.5",
  menu: "M4 6h16M4 12h16M4 18h16",
  logout: "M9 4H5v16h4M16 8l4 4-4 4M20 12H9",
  copy: "M9 9h11v11H9zM5 15V4h11",
  wrench: "M14.7 6.3a4 4 0 0 0-5 5L3 18l3 3 6.7-6.7a4 4 0 0 0 5-5l-2.5 2.5-2.7-.7-.7-2.7z",
  clock: "M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  book: "M4 5a2 2 0 0 1 2-2h13v16H6a2 2 0 0 0-2 2zM4 19V5M8 7h7",
  file: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5",
  arrowR: "M5 12h14M13 6l6 6-6 6",
  alert: "M12 8v5M12 17h.01M10.3 3.9L2.4 18a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  upload: "M12 16V4M7 9l5-5 5 5M4 20h16",
  shield: "M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z",
  list: "M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01",
  edit: "M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4",
  eye: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
  eyeOff: "M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-10-8-10-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 10 8 10 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24M1 1l22 22",
  briefcase: "M20 7H4a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2zM16 7V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v2",
};

export function icon(name, extra = "") {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ${extra}><path d="${ICONS[name] || ""}"/></svg>`;
}

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") el.className = v;
    else if (k === "html") el.innerHTML = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    el.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return el;
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const PALETTE = ["#e85d2a", "#c2410c", "#b45309", "#44403c", "#2563eb", "#9a3412", "#57534e"];
export function avatar(name = "?", size = 36) {
  const initials = name.split(/\s+/).filter(Boolean).slice(0, 2).map((p) => p[0]).join("").toUpperCase() || "?";
  let hash = 0;
  for (const ch of name) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return h("span", { class: "avatar", style: `--size:${size}px;background:${PALETTE[hash % PALETTE.length]}`, "aria-hidden": "true" }, initials);
}

export function renderMarkdown(text) {
  const raw = window.marked ? window.marked.parse(text || "", { breaks: true, gfm: true }) : (text || "");
  return window.DOMPurify ? window.DOMPurify.sanitize(raw, { ADD_ATTR: ["target"] }) : "";
}

export function toast(title, body = "", kind = "info", ms = 5000) {
  const root = $("#toasts");
  if (!root) return;
  const el = h("div", { class: `toast ${kind}`, role: "status" }, h("div", null, h("b", null, title), body ? h("p", null, body) : null));
  root.append(el);
  setTimeout(() => {
    el.style.transition = "opacity .25s, transform .25s";
    el.style.opacity = "0";
    el.style.transform = "translateX(20px)";
    setTimeout(() => el.remove(), 260);
  }, ms);
}

export function openModal(title, build) {
  const root = $("#modalRoot");
  const prevFocus = document.activeElement;
  const close = () => { backdrop.remove(); document.removeEventListener("keydown", onKey); prevFocus?.focus?.(); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  const { body, foot } = build(close);
  const modal = h("div", { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
    h("div", { class: "modal-head" }, h("h3", null, title), h("button", { class: "x-btn", type: "button", "aria-label": "Close", onclick: close, html: icon("x") })),
    h("div", { class: "modal-body" }, body),
    foot ? h("div", { class: "modal-foot" }, foot) : null,
  );
  const backdrop = h("div", { class: "modal-backdrop", onmousedown: (e) => { if (e.target === backdrop) close(); } }, modal);
  root.append(backdrop);
  document.addEventListener("keydown", onKey);
  (modal.querySelector("input,textarea,select,button.btn") || modal).focus();
  return close;
}

export function timeAgo(iso) {
  if (!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  if (s < 172800) return "yesterday";
  return new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

export function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso.slice(0, 10) + "T00:00:00");
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

export function fmtDue(iso) {
  if (!iso) return "No due date";
  const d = new Date(iso + "T00:00:00");
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((d - today) / 86400000);
  if (diff === 0) return "Due today";
  if (diff === 1) return "Due tomorrow";
  if (diff === -1) return "Due yesterday";
  return "Due " + d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
}

export const STAGE_LABELS = {
  pending_manager: "Awaiting Manager",
  pending_hr: "Awaiting HR",
  completed: "Finalized",
  rejected: "Rejected",
  cancelled: "Cancelled",
  cancellation_pending_manager: "Cancellation Review",
};

export const LEAVE_NAMES = {
  EL: "Earned Leave (EL)",
  SL: "Sick Leave (SL)",
  CL: "Casual Leave (CL)",
  LWP: "Leave Without Pay (LWP)",
};

export function leaveStatusBadge(status, stage) {
  const st = (status || "pending").toLowerCase();
  let label = cap(st);
  let cls = `badge badge-${st}`;
  if (st === "pending" && stage === "pending_hr") {
    label = "Pending HR";
    cls = "badge badge-pending-hr";
  } else if (st === "pending" && stage === "pending_manager") {
    label = "Pending Manager";
  } else if (st === "approved" && stage === "cancellation_pending_manager") {
    label = "Cancel Requested";
    cls = "badge badge-pending-hr";
  }
  return h("span", { class: cls }, label);
}

export function stageBadge(stage) {
  if (!stage) return h("span", { class: "muted" }, "—");
  return h("span", { class: "stage-chip" }, STAGE_LABELS[stage] || stage);
}

export const statusLabel = { todo: "To do", in_progress: "In progress", done: "Done" };
export const cap = (s = "") => s ? s.charAt(0).toUpperCase() + s.slice(1) : "";
export const firstName = (n = "") => (n || "").split(" ")[0] || "";
