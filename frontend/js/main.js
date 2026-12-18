// IntelliHR application shell: auth/workspace toggle, role-based sidebar, topbar, notifications.
import { api, session, setUnauthorizedHandler } from "./api.js";
import { logoMark } from "./art.js?v=taskora";
import { app } from "./state.js";
import { $, $$, avatar, cap, h, icon, timeAgo, toast } from "./ui.js";

const VIEWS = {
  landing: { loader: () => import("./landing.js"), title: "IntelliHR", sub: "" },
  login: { loader: () => import("./auth.js"), title: "Sign in", sub: "" },
  dashboard: { loader: () => import("./dashboard.js"), title: "Dashboard", sub: "Overview of your leave, approvals, and quick AI actions" },
  chat: { loader: () => import("./chat.js"), title: "AI Assistant", sub: "Policy RAG, live employee MCP records, eligibility & leave workflows" },
  leaves: { loader: () => import("./leaves.js"), title: "My Leaves", sub: "Balances, eligibility-checked applications, and history" },
  "team-approvals": { loader: () => import("./team_approvals.js"), title: "Team & Approvals", sub: "Direct reports and leave requests awaiting decision", roles: ["manager", "hr"] },
  employees: { loader: () => import("./employees.js"), title: "Employee Management", sub: "Onboarding, reporting managers, leave records & roles", roles: ["hr"] },
  knowledge: { loader: () => import("./knowledge.js"), title: "Knowledge Base", sub: "Published Asterbridge HR policy documents", roles: ["hr", "manager", "employee"] },
  notifications: { loader: () => import("./notifications.js"), title: "Notifications", sub: "Leave submissions, approvals, and reminders" },
  profile: { loader: () => import("./profile.js"), title: "My Profile", sub: "Employment details and reporting structure" },
  tasks: { loader: () => import("./tasks.js"), title: "Tasks", sub: "Secondary workplace task board" },
};

const roleLabel = (r) => (r === "hr" ? "HR Admin" : cap(r || "employee"));

function navItemsForRole(role) {
  const core = [
    { route: "dashboard", label: "Dashboard", ic: "dashboard" },
    { route: "chat", label: "AI Assistant", ic: "chat" },
    { route: "leaves", label: "My Leaves", ic: "calendar" },
  ];
  const ops = [];
  if (role === "manager" || role === "hr") {
    ops.push({ route: "team-approvals", label: "Team & Approvals", ic: "users" });
  }
  if (role === "hr") {
    ops.push({ route: "employees", label: "Employee Management", ic: "briefcase" });
    ops.push({ route: "knowledge", label: "Knowledge Base", ic: "book" });
  }
  const personal = [
    { route: "notifications", label: "Notifications", ic: "bell", badge: () => unread },
    { route: "profile", label: "My Profile", ic: "user" },
    { route: "tasks", label: "Tasks", ic: "list", section: "Secondary" },
  ];
  return { core, ops, personal };
}

let cleanup = null;
let pollTimer = null;
let seenNotifIds = null;
let unread = 0;
let notifItems = [];
let headerDirty = false;

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  return { name: path || "", params: new URLSearchParams(query) };
}

function setViewMode(mode) {
  $("#landingRoot").hidden = mode !== "landing";
  $("#authRoot").hidden = mode !== "auth";
  $("#workspaceShell").hidden = mode !== "app";
}

function openMobileSb() {
  $("#sidebar").classList.add("open");
  $("#sbScrim").hidden = false;
  $("#burgerBtn").setAttribute("aria-expanded", "true");
}
function closeMobileSb() {
  $("#sidebar").classList.remove("open");
  $("#sbScrim").hidden = true;
  $("#burgerBtn").setAttribute("aria-expanded", "false");
}

function renderSidebar(activeRoute) {
  $("#sbBrand").innerHTML = `${logoMark("sb")}<span>Intelli<b>HR</b></span>`;
  $("#sbClose").innerHTML = icon("x");
  const nav = $("#sbNav");
  nav.replaceChildren();
  const { core, ops, personal } = navItemsForRole(app.user?.role);

  const addLink = (it) => {
    const bVal = typeof it.badge === "function" ? it.badge() : 0;
    const link = h("a", {
      class: `sb-link${activeRoute === it.route ? " active" : ""}`,
      href: `#/${it.route}`,
      onclick: () => closeMobileSb(),
    },
      h("span", { html: icon(it.ic) }),
      h("span", null, it.label),
      bVal > 0 ? h("span", { class: "sb-badge" }, bVal > 9 ? "9+" : String(bVal)) : null,
    );
    nav.append(link);
  };

  core.forEach(addLink);
  if (ops.length) {
    nav.append(h("div", { class: "sb-section" }, app.user?.role === "hr" ? "HR & Operations" : "Manager Operations"));
    ops.forEach(addLink);
  }
  nav.append(h("div", { class: "sb-section" }, "Account"));
  personal.filter((p) => !p.section).forEach(addLink);
  nav.append(h("div", { class: "sb-section" }, "Tools"));
  personal.filter((p) => p.section === "Secondary").forEach(addLink);

  const u = app.user;
  $("#sbFoot").replaceChildren(
    h("div", { class: "sb-user" },
      avatar(u.name, 34),
      h("div", { class: "sb-user-meta" },
        h("b", null, u.name),
        h("small", null, `${u.employee_id} · ${roleLabel(u.role)}`),
      ),
    ),
    h("button", {
      class: "btn btn-ghost btn-sm",
      style: "background:#2b2825;color:#efeaeb;border-color:#3d3934;width:100%",
      type: "button",
      onclick: logout,
      html: icon("logout") + " Sign out",
    }),
  );
}

function notifDestination(n) {
  const k = (n.kind || "").toLowerCase();
  if (k.includes("task") || n.task_id) return "#/tasks" + (n.task_id ? `?focus=${n.task_id}` : "");
  if (k === "leave_submitted" || k === "leave_stage_hr" || k === "leave_cancel_requested") return "#/team-approvals";
  if (k.startsWith("leave_")) return "#/leaves";
  return "#/notifications";
}

function notifPopover() {
  const list = h("div", { class: "popover-list" });
  if (!notifItems.length) {
    list.append(h("div", { class: "empty-state", style: "padding:24px" }, "No notifications yet."));
  } else {
    for (const n of notifItems.slice(0, 12)) {
      list.append(h("button", {
        class: `notif-row${n.is_read ? "" : " unread"}`,
        type: "button",
        onclick: async () => {
          closePopovers();
          if (!n.is_read) api.readOne(n.id).catch(() => {});
          app.navigate(notifDestination(n));
          pollNotifications(true);
        },
      },
        h("span", { class: "ico", html: icon(n.kind?.startsWith("leave_") ? "calendar" : "bell") }),
        h("span", { style: "min-width:0;flex:1" },
          h("b", { style: "display:block;font-size:13px;color:var(--ink)" }, n.title),
          n.body ? h("p", { style: "font-size:12.5px;color:var(--muted);margin-top:2px" }, n.body) : null,
          h("small", { class: "muted" }, timeAgo(n.created_at)),
        ),
      ));
    }
  }
  return h("div", { class: "popover" },
    h("div", { class: "popover-head" },
      h("b", null, "Notifications"),
      unread ? h("button", { type: "button", onclick: async () => { await api.readAll(); pollNotifications(true); closePopovers(); } }, "Mark all read") : null,
    ),
    list,
    h("div", { style: "padding:8px 14px;border-top:1px solid var(--line);text-align:center" },
      h("button", { type: "button", class: "btn btn-ghost btn-sm", style: "width:100%", onclick: () => { closePopovers(); app.navigate("#/notifications"); } }, "View all notifications"),
    ),
  );
}

function closePopovers() {
  $$(".popover").forEach((p) => p.remove());
  if (headerDirty && app.user) { headerDirty = false; renderHeader(); }
}
document.addEventListener("click", (e) => { if (!e.target.closest(".popover")) closePopovers(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closePopovers(); });

function renderHeader(activeRoute = parseHash().name || "dashboard") {
  if (!app.user) return;
  $("#burgerBtn").innerHTML = icon("menu");
  renderSidebar(activeRoute);

  const actions = $("#topbarActions");
  actions.replaceChildren();

  const bellBtn = h("button", {
    class: "icon-btn", type: "button", "aria-label": "Notifications", "aria-haspopup": "true",
    html: icon("bell"),
  });
  if (unread > 0) bellBtn.append(h("span", { class: "dot" }, unread > 9 ? "9+" : String(unread)));
  const bellWrap = h("div", { style: "position:relative" }, bellBtn);
  bellBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const had = bellWrap.querySelector(".popover");
    closePopovers();
    if (!had) bellWrap.append(notifPopover());
  });

  const u = app.user;
  const userPill = h("a", { class: "user-pill hide-sm", href: "#/profile", title: "View profile" },
    avatar(u.name, 30),
    h("span", { class: "who" }, h("b", null, u.name), h("small", null, `${roleLabel(u.role)} · ${u.department}`)),
  );
  const aiBtn = h("button", {
    class: "btn btn-primary btn-sm hide-sm", type: "button",
    onclick: () => app.navigate("#/chat"),
    html: icon("chat") + " AI Assistant",
  });
  actions.append(aiBtn, bellWrap, userPill);
}

app.setPageHeading = (title, sub = "") => {
  $("#pageTitle").textContent = title;
  $("#pageSub").textContent = sub;
};
app.refreshHeader = () => renderHeader();

async function pollNotifications(silent = false) {
  if (!app.user) return;
  try {
    const data = await api.notifications();
    const fresh = seenNotifIds ? data.items.filter((n) => !seenNotifIds.has(n.id) && !n.is_read) : [];
    seenNotifIds = new Set(data.items.map((n) => n.id));
    if (!silent) fresh.slice(0, 3).forEach((n) => toast(n.title, (n.body || "").split("\n")[0], "info"));
    if (fresh.length) document.dispatchEvent(new CustomEvent("ihr:notifications", { detail: fresh }));
    const changed = data.unread !== unread || data.items.length !== notifItems.length || fresh.length > 0;
    unread = data.unread;
    notifItems = data.items;
    if (changed) {
      if ($(".popover")) headerDirty = true;
      else renderHeader();
    }
  } catch {}
}

app.refreshNotifications = () => {
  seenNotifIds = null;
  unread = 0;
  notifItems = [];
  clearInterval(pollTimer);
  if (app.user) {
    pollNotifications(true);
    pollTimer = setInterval(() => !document.hidden && pollNotifications(), 10000);
  }
};

function logout() {
  closePopovers();
  closeMobileSb();
  session.set(null);
  app.user = null;
  app.profile = null;
  app.manager = null;
  unread = 0;
  notifItems = [];
  seenNotifIds = null;
  clearInterval(pollTimer);
  app.navigate("#/login");
}

setUnauthorizedHandler(() => {
  if (app.user) {
    logout();
    toast("Session expired", "Please sign in again.", "error");
  }
});

async function route() {
  const { name, params } = parseHash();
  if (!app.user) {
    if (name === "login") {
      setViewMode("auth");
      if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
      const mod = await VIEWS.login.loader();
      cleanup = (await mod.mount($("#authRoot"), params)) || null;
      return;
    }
    if (!name || name === "landing" || name === "home" || name === "welcome") {
      setViewMode("landing");
      if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
      const mod = await VIEWS.landing.loader();
      cleanup = (await mod.mount($("#landingRoot"), params)) || null;
      window.scrollTo({ top: 0 });
      return;
    }
    location.hash = `#/login?next=${encodeURIComponent(name)}`;
    return;
  }

  if (name === "login") {
    setViewMode("auth");
    if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
    const mod = await VIEWS.login.loader();
    cleanup = (await mod.mount($("#authRoot"), params)) || null;
    return;
  }

  if (name === "landing") {
    setViewMode("landing");
    if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
    const mod = await VIEWS.landing.loader();
    cleanup = (await mod.mount($("#landingRoot"), params)) || null;
    window.scrollTo({ top: 0 });
    return;
  }

  setViewMode("app");
  let view = VIEWS[name] && name !== "login" ? name : "dashboard";
  if (view === "team") view = "team-approvals";
  const cfg = VIEWS[view];
  if (cfg.roles && !cfg.roles.includes(app.user.role)) {
    toast("Access restricted", "You do not have permission to open that section.", "error");
    app.navigate("#/dashboard");
    return;
  }

  app.setPageHeading(cfg.title, cfg.sub);
  renderHeader(view);
  closeMobileSb();

  if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
  const root = $("#view");
  root.replaceChildren(h("div", { class: "loading" }, h("div", { class: "spinner" })));
  const mod = await cfg.loader();
  root.replaceChildren();
  cleanup = (await mod.mount(root, params)) || null;
  window.scrollTo({ top: 0 });
}

$("#burgerBtn").addEventListener("click", openMobileSb);
$("#sbClose").addEventListener("click", closeMobileSb);
$("#sbScrim").addEventListener("click", closeMobileSb);
addEventListener("hashchange", route);

(async function boot() {
  try { app.config = await api.config(); } catch {}
  if (session.token) {
    try {
      const me = await api.me();
      app.user = me.user;
      session.departments = me.departments || [];
    } catch {
      session.set(null);
    }
  }
  app.refreshNotifications();
  await route();
})();
