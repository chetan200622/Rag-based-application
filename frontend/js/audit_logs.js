// Audit History viewer (HR Admin only): sanitized administrative & workflow event log.
import { api } from "./api.js";
import { h, icon, roleBadge, timeAgo } from "./ui.js";

const ACTION_LABELS = {
  user_created: "User Created",
  user_updated: "Profile Updated",
  password_changed: "Password Changed",
  password_reset: "Password Reset",
  user_deactivated: "Account Deactivated",
  user_emergency_suspended: "Emergency Suspended",
  user_activated: "Account Reactivated",
  department_created: "Department Created",
  department_hr_assigned: "Dept HR Assigned",
  leave_admin_recorded: "Admin Leave Recorded",
  leave_approved: "Leave Approved",
  leave_rejected: "Leave Rejected",
  leave_cancelled: "Leave Cancelled",
};

function formatChanges(changes) {
  if (!changes || typeof changes !== "object") return "—";
  const entries = Object.entries(changes).filter(([k]) => !k.toLowerCase().includes("password") && !k.toLowerCase().includes("hash"));
  if (!entries.length) return "—";
  return entries.slice(0, 5).map(([k, v]) => {
    const val = typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
    return `${k}: ${val}`;
  }).join(" · ");
}

export async function mount(root) {
  const wrap = h("div", null);
  root.replaceChildren(wrap);
  wrap.replaceChildren(h("div", { class: "loading" }, h("div", { class: "spinner" })));

  let logs = [];
  let filter = "";
  let actionFilter = "all";

  function render() {
    const actions = [...new Set(logs.map((l) => l.action).filter(Boolean))];
    const q = filter.trim().toLowerCase();
    const shown = logs.filter((l) => {
      if (actionFilter !== "all" && l.action !== actionFilter) return false;
      if (!q) return true;
      const hay = `${l.action} ${l.actor?.name || ""} ${l.actor?.email || ""} ${l.target_user?.name || ""} ${l.target_user?.email || ""} ${l.target_department?.name || ""} ${JSON.stringify(l.changes || {})}`.toLowerCase();
      return hay.includes(q);
    });

    const toolbar = h("div", { class: "page-toolbar" },
      h("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap" },
        h("input", {
          class: "input",
          style: "width:240px",
          placeholder: "Search actor, target, or detail…",
          value: filter,
          oninput: (e) => { filter = e.target.value; render(); },
        }),
        h("select", {
          class: "select",
          style: "width:210px",
          onchange: (e) => { actionFilter = e.target.value; render(); },
        },
          h("option", { value: "all", selected: actionFilter === "all" }, `All actions (${logs.length})`),
          ...actions.map((a) => h("option", { value: a, selected: actionFilter === a }, ACTION_LABELS[a] || a)),
        ),
      ),
      h("span", { class: "muted", style: "font-size:13px" }, `Showing ${shown.length} entries (passwords never logged)`),
    );

    const card = h("div", { class: "card" },
      shown.length
        ? h("div", { class: "table-wrap" },
            h("table", { class: "tbl" },
              h("thead", null, h("tr", null,
                h("th", null, "When"),
                h("th", null, "Actor"),
                h("th", null, "Action"),
                h("th", null, "Target"),
                h("th", null, "Details"),
              )),
              h("tbody", null, ...shown.map((l) => {
                const targetText = l.target_user
                  ? `${l.target_user.name} (${l.target_user.employee_id || l.target_user.email})`
                  : l.target_department
                  ? `${l.target_department.name} (${l.target_department.code})`
                  : `${l.entity_type || "record"} #${l.entity_id || "—"}`;
                return h("tr", null,
                  h("td", { title: l.created_at || "" }, timeAgo(l.created_at)),
                  h("td", null,
                    l.actor
                      ? h("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap" },
                          h("b", { style: "font-size:13px" }, l.actor.name),
                          roleBadge(l.actor.role),
                        )
                      : h("span", { class: "muted" }, "System"),
                  ),
                  h("td", null, h("span", { class: "stage-chip" }, ACTION_LABELS[l.action] || l.action)),
                  h("td", null, targetText),
                  h("td", { style: "font-size:12.5px;max-width:340px;color:var(--text)" }, formatChanges(l.changes)),
                );
              })),
            ),
          )
        : h("div", { class: "empty-state" },
            h("span", { html: icon("history") }),
            h("p", null, "No matching audit records."),
          ),
    );

    wrap.replaceChildren(toolbar, card);
  }

  try {
    const res = await api.auditLogs({ limit: 150 });
    logs = res.audit_logs || [];
    render();
  } catch (ex) {
    wrap.replaceChildren(h("div", { class: "card" }, h("div", { class: "card-body" }, h("div", { class: "form-error" }, ex.message))));
  }
}
