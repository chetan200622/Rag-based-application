// Notifications Inbox page (reuses /api/v1/notifications).
import { api } from "./api.js";
import { app } from "./state.js";
import { h, icon, timeAgo, toast } from "./ui.js";

export async function mount(root) {
  let filter = "all";
  let items = [];
  let unread = 0;

  const tabs = h("div", { class: "tabs" });
  const markAllBtn = h("button", {
    class: "btn btn-ghost btn-sm", type: "button",
    onclick: async () => {
      try {
        await api.readAll();
        app.refreshNotifications();
        await load();
      } catch (ex) { toast("Action failed", ex.message, "error"); }
    },
    html: icon("check") + " Mark all read",
  });
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(h("div", { class: "page-toolbar" }, tabs, markAllBtn), card);

  function dest(n) {
    const k = (n.kind || "").toLowerCase();
    if (k.includes("task") || n.task_id) return "#/tasks" + (n.task_id ? `?focus=${n.task_id}` : "");
    if (k === "leave_submitted" || k === "leave_stage_hr" || k === "leave_cancel_requested") return "#/team-approvals";
    if (k.startsWith("leave_")) return "#/leaves";
    return null;
  }

  function renderTabs() {
    tabs.replaceChildren(
      h("button", { type: "button", class: filter === "all" ? "active" : "", onclick: () => { filter = "all"; renderTabs(); renderList(); } }, `All (${items.length})`),
      h("button", { type: "button", class: filter === "unread" ? "active" : "", onclick: () => { filter = "unread"; renderTabs(); renderList(); } }, `Unread (${unread})`),
    );
    markAllBtn.disabled = unread === 0;
  }

  function renderList() {
    const shown = filter === "unread" ? items.filter((i) => !i.is_read) : items;
    if (!shown.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("bell") }),
        h("p", null, filter === "unread" ? "No unread notifications." : "Your notification inbox is empty."),
      ));
      return;
    }
    card.replaceChildren(...shown.map((n) => {
      const go = dest(n);
      return h("div", { class: `notif-row${n.is_read ? "" : " unread"}`, style: "align-items:center" },
        h("span", { class: "ico", html: icon(n.kind?.startsWith("leave_") ? "calendar" : "bell") }),
        h("div", { style: "flex:1;min-width:0" },
          h("b", { style: "display:block;color:var(--ink)" }, n.title),
          n.body ? h("p", { style: "font-size:13px;color:var(--text);margin-top:2px" }, n.body) : null,
          h("small", { class: "muted" }, timeAgo(n.created_at)),
        ),
        h("div", { style: "display:flex;gap:6px;flex:none" },
          !n.is_read ? h("button", {
            class: "btn btn-ghost btn-sm", type: "button",
            onclick: async () => { await api.readOne(n.id); app.refreshNotifications(); await load(); },
          }, "Mark read") : null,
          go ? h("button", {
            class: "btn btn-soft btn-sm", type: "button",
            onclick: async () => {
              if (!n.is_read) await api.readOne(n.id).catch(() => {});
              app.refreshNotifications();
              app.navigate(go);
            },
          }, "Open") : null,
        ),
      );
    }));
  }

  async function load() {
    try {
      const data = await api.notifications();
      items = data.items || [];
      unread = data.unread || 0;
      renderTabs();
      renderList();
    } catch (ex) {
      card.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  const onNotif = () => load();
  document.addEventListener("ihr:notifications", onNotif);
  await load();
  return () => document.removeEventListener("ihr:notifications", onNotif);
}
