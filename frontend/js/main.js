// IntelliHR application shell: auth/workspace toggle, 4-role sidebar, mandatory password-change guard, notifications.
import { api, session, setPasswordChangeHandler, setUnauthorizedHandler } from "./api.js";
import { logoMark } from "./art.js?v=taskora";
import { app } from "./state.js";
import { $, $$, avatar, h, icon, notifDestination, roleLabel, timeAgo, toast } from "./ui.js";

const VIEWS = {
  landing: { loader: () => import("./landing.js"), title: "IntelliHR", sub: "" },
  login: { loader: () => import("./auth.js"), title: "Sign in", sub: "" },
  "change-password": { loader: () => import("./change_password.js"), title: "Change Password", sub: "" },
  dashboard: { loader: () => import("./dashboard.js"), title: "Dashboard", sub: "Overview of your workspace, leave, and approvals" },
  chat: { loader: () => import("./chat.js?v=p4c"), title: "AI Assistant", sub: "Policy RAG, live employee MCP records, eligibility & leave workflows" },
  departments: { loader: () => import("./departments.js"), title: "Departments", sub: "Departments and primary Department HR ownership", roles: ["hr_admin", "dept_hr"] },
  "hr-accounts": { loader: () => import("./hr_accounts.js"), title: "HR Accounts", sub: "Provision and manage Department HR administrators", roles: ["hr_admin"] },
  employees: { loader: () => import("./employees.js"), title: "Employee Management", sub: "Department managers, employee onboarding, and reporting hierarchy", roles: ["hr_admin", "dept_hr"] },
  "team-approvals": { loader: () => import("./team_approvals.js"), title: "Team & Approvals", sub: "Team roster and leave requests awaiting decision", roles: ["manager", "dept_hr", "hr_admin"] },
  leaves: { loader: () => import("./leaves.js?v=p4c"), title: "My Leaves", sub: "Balances, Comp-off claims, eligibility-checked applications, and history" },
  wfh: { loader: () => import("./wfh.js?v=p4c"), title: "Work From Home", sub: "Hybrid work eligibility, weekly limit, and approvals" },
  allowances: { loader: () => import("./allowances.js?v=p4c"), title: "Allowances & Reimbursements", sub: "Learning allowance approvals, receipts, and claim status" },
  knowledge: { loader: () => import("./knowledge.js?v=p1"), title: "Knowledge Base", sub: "Published Asterbridge HR policy documents", roles: ["hr_admin", "dept_hr", "manager", "employee"] },
  "audit-logs": { loader: () => import("./audit_logs.js"), title: "Audit History", sub: "Administrative changes, approvals, and workflow audit trail", roles: ["hr_admin"] },
  notifications: { loader: () => import("./notifications.js"), title: "Notifications", sub: "Leave submissions, stage transitions, and reminders" },
  profile: { loader: () => import("./profile.js"), title: "My Profile", sub: "Employment details, reporting structure, and password" },
  tasks: { loader: () => import("./tasks.js?v=p4c"), title: "Tasks", sub: "Secondary workplace task board" },
};

function navItemsForRole(role) {
  const core = [
    { route: "dashboard", label: "Dashboard", ic: "dashboard" },
    { route: "chat", label: "AI Assistant", ic: "chat" },
  ];
  const ops = [];
  if (role === "hr_admin") {
    ops.push({ route: "departments", label: "Departments", ic: "building" });
    ops.push({ route: "hr-accounts", label: "HR Accounts", ic: "shield" });
    ops.push({ route: "employees", label: "Employee Management", ic: "briefcase" });
    ops.push({ route: "team-approvals", label: "Assigned Approvals", ic: "check" });
    ops.push({ route: "knowledge", label: "Knowledge Base", ic: "book" });
    ops.push({ route: "audit-logs", label: "Audit History", ic: "history" });
  } else if (role === "dept_hr") {
    ops.push({ route: "departments", label: "Assigned Departments", ic: "building" });
    ops.push({ route: "employees", label: "Employees & Managers", ic: "briefcase" });
    ops.push({ route: "team-approvals", label: "Assigned Approvals", ic: "check" });
  } else if (role === "manager") {
    ops.push({ route: "team-approvals", label: "My Team & Approvals", ic: "users" });
  }

  const personal = [
    { route: "leaves", label: role === "hr_admin" ? "My Leaves / Record" : "My Leaves", ic: "calendar" },
    { route: "wfh", label: "Work From Home", ic: "home" },
    { route: "allowances", label: "Allowances", ic: "briefcase" },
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
  const role = app.user?.role;
  const { core, ops, personal } = navItemsForRole(role);

  const addLink = (it) => {
    const bVal = typeof it.badge === "function" ? it.badge() : 0;
    nav.append(h("a", {
      class: `sb-link${activeRoute === it.route ? " active" : ""}`,
      href: `#/${it.route}`,
      onclick: () => closeMobileSb(),
    },
      h("span", { html: icon(it.ic) }),
      h("span", null, it.label),
      bVal > 0 ? h("span", { class: "sb-badge" }, bVal > 9 ? "9+" : String(bVal)) : null,
    ));
  };

  core.forEach(addLink);
  if (ops.length) {
    const secLabel = role === "hr_admin" ? "HR Admin Controls" : role === "dept_hr" ? "Department Operations" : "Manager Operations";
    nav.append(h("div", { class: "sb-section" }, secLabel));
    ops.forEach(addLink);
  }
  nav.append(h("div", { class: "sb-section" }, "Personal"));
  personal.filter((p) => !p.section).forEach(addLink);
  nav.append(h("div", { class: "sb-section" }, "Tools"));
  personal.filter((p) => p.section === "Secondary").forEach(addLink);

  const u = app.user;
  $("#sbFoot").replaceChildren(
    h("div", { class: "sb-user" },
      avatar(u.name, 34),
      h("div", { class: "sb-user-meta" },
        h("b", null, u.name),
        h("small", null, `${u.employee_id || "—"} · ${roleLabel(u.role)}`),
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
  if (!app.user || app.user.must_change_password) return;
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
  const scopeText = u.role === "hr_admin"
    ? "Organization Root"
    : u.role === "dept_hr" && (u.assigned_departments || []).length
    ? u.assigned_departments.map((d) => d.code || d.name).join(", ")
    : u.department || "Unassigned";
  const userPill = h("a", { class: "user-pill hide-sm", href: "#/profile", title: "View profile" },
    avatar(u.name, 30),
    h("span", { class: "who" }, h("b", null, u.name), h("small", null, `${roleLabel(u.role)} · ${scopeText}`)),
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
  if (!app.user || app.user.must_change_password) return;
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
  if (app.user && !app.user.must_change_password) {
    pollNotifications(true);
    pollTimer = setInterval(() => !document.hidden && pollNotifications(), 10000);
  }
};

function logout() {
  closePopovers();
  closeMobileSb();
  $("#view").replaceChildren();
  session.set(null);
  app.user = null;
  app.profile = null;
  app.manager = null;
  app.departments = [];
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

setPasswordChangeHandler(() => {
  if (app.user) {
    app.user.must_change_password = true;
    clearInterval(pollTimer);
    if (parseHash().name !== "change-password") app.navigate("#/change-password");
  }
});

async function mountChangePasswordScreen() {
  setViewMode("auth");
  if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
  const mod = await VIEWS["change-password"].loader();
  cleanup = (await mod.mount($("#authRoot"), {
    user: app.user,
    onComplete: async () => {
      const me = await api.me();
      app.user = me.user;
      app.departments = me.departments || [];
      session.departments = me.departments || [];
      app.refreshNotifications();
      app.navigate("#/dashboard");
    },
    onLogout: logout,
  })) || null;
}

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
    location.hash = `#/login${name && name !== "change-password" ? `?next=${encodeURIComponent(name)}` : ""}`;
    return;
  }

  // Strictly block workspace routes, history navigation, and sidebar while must_change_password is true.
  if (app.user.must_change_password) {
    if (name === "login") {
      setViewMode("auth");
      if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
      const mod = await VIEWS.login.loader();
      cleanup = (await mod.mount($("#authRoot"), params)) || null;
      return;
    }
    if (name !== "change-password") {
      location.hash = "#/change-password";
      return;
    }
    await mountChangePasswordScreen();
    return;
  }

  if (name === "change-password") {
    app.navigate("#/dashboard");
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

  let pageTitle = cfg.title;
  let pageSub = cfg.sub;
  if (view === "departments" && app.user.role === "dept_hr") {
    pageTitle = "Assigned Departments";
    pageSub = "Operational departments assigned to your HR scope";
  } else if (view === "team-approvals" && (app.user.role === "hr_admin" || app.user.role === "dept_hr")) {
    pageTitle = "Assigned Approvals";
    pageSub = app.user.role === "hr_admin"
      ? "Department HR leave requests and extended manager leaves"
      : "Department leave requests and extended employee leaves awaiting your HR review";
  }

  app.setPageHeading(pageTitle, pageSub);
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
      app.departments = me.departments || [];
      session.departments = me.departments || [];
    } catch {
      session.set(null);
    }
  }
  app.refreshNotifications();
  await route();
})();
