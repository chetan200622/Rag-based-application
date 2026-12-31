// Role-adaptive IntelliHR Dashboard backed strictly by live API data.
import { api } from "./api.js";
import { app } from "./state.js";
import { cap, fmtDate, h, icon, LEAVE_NAMES, leaveStatusBadge, roleLabel, stageBadge } from "./ui.js";

const QUICK_PROMPTS = [
  "How many leaves do I have?",
  "Am I eligible for work from home?",
  "Can I take three days of earned leave?",
  "Show my pending leave applications.",
];

export async function mount(root) {
  const me = app.user;
  const role = me.role;
  const container = h("div", { class: "stack" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(container);

  let profData = null;
  let balData = null;
  let reqData = null;
  let teamData = null;
  let teamReqData = null;
  let deptsData = null;
  let usersData = null;
  let errorMsg = null;

  try {
    const calls = {
      prof: api.leaveProfile(),
      bal: api.leaveBalances(),
      req: api.leaveRequests(),
    };
    if (role === "hr_admin" || role === "dept_hr") {
      calls.depts = api.departments();
      calls.users = api.users();
      calls.teamReq = api.teamLeaveRequests();
    } else if (role === "manager") {
      calls.team = api.teamMembers();
      calls.teamReq = api.teamLeaveRequests();
    }
    const keys = Object.keys(calls);
    const results = await Promise.all(Object.values(calls));
    const map = Object.fromEntries(keys.map((k, i) => [k, results[i]]));
    profData = map.prof;
    balData = map.bal;
    reqData = map.req;
    teamData = map.team || null;
    teamReqData = map.teamReq || null;
    deptsData = map.depts || null;
    usersData = map.users || null;
  } catch (ex) {
    errorMsg = ex.message;
  }

  if (errorMsg) {
    container.replaceChildren(h("div", { class: "form-error" }, `Unable to load dashboard data: ${errorMsg}`));
    return () => {};
  }

  const profile = profData?.profile || {};
  const manager = profData?.manager || null;
  const balances = balData?.balances || [];
  const requests = reqData?.requests || [];
  const depts = deptsData?.departments || [];
  const users = Array.isArray(usersData) ? usersData : (usersData?.users || []);
  const teamRequests = teamReqData?.requests || [];
  const qCounts = teamReqData?.queue_counts || {};
  const actionablePending = qCounts.actionable_pending ?? teamRequests.filter((r) => r.actionable_by_me).length;
  const blockedPending = qCounts.blocked_pending ?? teamRequests.filter((r) => r.is_blocked).length;

  const balCard = (lt) => {
    const row = balances.find((b) => b.leave_type === lt);
    if (!row) {
      return h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, LEAVE_NAMES[lt] || lt), h("span", { html: icon("calendar") })),
        h("div", { class: "kpi-val", style: "font-size:17px;color:var(--muted)" }, "Not configured"),
        h("div", { class: "kpi-sub" }, `No ${lt} record for ${balData?.leave_year || "current year"}`),
      );
    }
    return h("div", { class: "kpi" },
      h("div", { class: "kpi-top" }, h("span", null, `${LEAVE_NAMES[lt] || lt} (${row.leave_year})`), h("span", { html: icon("calendar") })),
      h("div", { class: "kpi-val" }, `${row.available_days}d`),
      h("div", { class: "kpi-sub" }, `Remaining ${row.remaining_days}d · Reserved ${row.reserved_days}d`),
    );
  };

  const parts = [];

  // Welcome summary banner
  const subParts = [
    profile.employee_id || me.employee_id,
    roleLabel(role),
    role === "hr_admin" ? "Organization Root" : (profile.department || me.department),
    profile.designation || null,
    `Status: ${cap((profile.employment_status || me.employment_status || "active").replace(/_/g, " "))}`,
  ].filter(Boolean);

  parts.push(h("div", { class: "card card-pad", style: "display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap" },
    h("div", null,
      h("h2", { style: "font-size:20px" }, `Welcome, ${profile.name || me.name}`),
      h("p", { class: "muted", style: "margin-top:4px" }, subParts.join(" · ")),
    ),
    h("div", { style: "display:flex;gap:8px;flex-wrap:wrap" },
      h("button", { class: "btn btn-primary", type: "button", onclick: () => app.navigate("#/chat"), html: `${icon("chat")} Open AI Assistant` }),
      role === "hr_admin"
        ? h("button", { class: "btn btn-secondary", type: "button", onclick: () => app.navigate("#/leaves"), html: `${icon("calendar")} Record My Leave` })
        : h("button", { class: "btn btn-secondary", type: "button", onclick: () => app.navigate("#/leaves"), html: `${icon("plus")} Apply for Leave` }),
    ),
  ));

  // Role-specific KPIs & workflow overview
  if (role === "hr_admin") {
    const deptHrs = users.filter((u) => u.role === "dept_hr" && u.is_active);
    const mgrs = users.filter((u) => u.role === "manager" && u.is_active);
    const emps = users.filter((u) => u.role === "employee" && u.is_active);
    const operationalDepts = depts.filter((d) => d.operational);

    parts.push(h("div", { class: "kpi-grid" },
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Departments"), h("span", { html: icon("building") })),
        h("div", { class: "kpi-val" }, String(depts.length)),
        h("div", { class: "kpi-sub" }, `${operationalDepts.length} operational`),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Department HR Users"), h("span", { html: icon("shield") })),
        h("div", { class: "kpi-val" }, String(deptHrs.length)),
        h("div", { class: "kpi-sub" }, "Primary HR contacts"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Managers"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val" }, String(mgrs.length)),
        h("div", { class: "kpi-sub" }, "Across active departments"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Employees"), h("span", { html: icon("briefcase") })),
        h("div", { class: "kpi-val" }, String(emps.length)),
        h("div", { class: "kpi-sub" }, "Active organization staff"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Pending Approvals"), h("span", { html: icon("clock") })),
        h("div", { class: "kpi-val" }, String(actionablePending)),
        h("div", { class: "kpi-sub" }, blockedPending ? `${blockedPending} blocked · HR Admin queue` : "Dept HR & extended manager leaves"),
      ),
    ));

    if (depts.length === 0 || deptHrs.length === 0) {
      const steps = [
        { num: "1", title: "Create Department HR accounts", sub: "Provision one or more Department HR administrators with temporary passwords.", done: deptHrs.length > 0, href: "#/hr-accounts", cta: "Open HR Accounts" },
        { num: "2", title: "Create Departments & Assign HR", sub: "Bind each department to one primary active Department HR so it becomes operational.", done: operationalDepts.length > 0, href: "#/departments", cta: "Open Departments" },
        { num: "3", title: "Department HR creates Managers", sub: "Each Department HR creates managers inside their operational departments.", done: mgrs.length > 0, href: "#/employees", cta: "Employee Management" },
        { num: "4", title: "Department HR onboards Employees", sub: "Employees are linked to same-department reporting managers and allocated initial leave.", done: emps.length > 0, href: "#/employees", cta: "Employee Management" },
      ];
      parts.push(h("div", { class: "card" },
        h("div", { class: "card-head" }, h("h2", null, "Organization Setup Checklist"), h("span", { class: "badge badge-pending" }, "Fresh Workspace")),
        h("div", { class: "card-body" },
          h("p", { class: "muted", style: "margin-bottom:12px" }, "Complete these steps to set up your department-scoped HR hierarchy:"),
          h("div", { class: "setup-list" }, ...steps.map((s) =>
            h("div", { class: `setup-step${s.done ? " done" : ""}` },
              h("div", { style: "display:flex;align-items:center;gap:10px;min-width:0" },
                h("span", { class: "setup-num" }, s.done ? "✓" : s.num),
                h("div", null, h("b", { style: "font-size:13.5px" }, s.title), h("div", { class: "muted", style: "font-size:12.5px" }, s.sub)),
              ),
              h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => app.navigate(s.href) }, s.cta),
            ),
          )),
        ),
      ));
    }
  } else if (role === "dept_hr") {
    const activeMgrs = users.filter((u) => u.role === "manager" && u.is_active);
    const activeEmps = users.filter((u) => u.role === "employee" && u.is_active);
    parts.push(h("div", { class: "kpi-grid" },
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Assigned Departments"), h("span", { html: icon("building") })),
        h("div", { class: "kpi-val" }, String(depts.length)),
        h("div", { class: "kpi-sub" }, depts.map((d) => d.code).join(", ") || "None assigned"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Department Managers"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val" }, String(activeMgrs.length)),
        h("div", { class: "kpi-sub" }, "Active in your departments"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Department Employees"), h("span", { html: icon("briefcase") })),
        h("div", { class: "kpi-val" }, String(activeEmps.length)),
        h("div", { class: "kpi-sub" }, "Reporting to dept managers"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Assigned Approvals"), h("span", { html: icon("clock") })),
        h("div", { class: "kpi-val" }, String(actionablePending)),
        h("div", { class: "kpi-sub" }, blockedPending ? `${blockedPending} blocked` : "Awaiting your HR review"),
      ),
      balCard("EL"),
    ));
  } else if (role === "manager") {
    const members = teamData?.team_members || [];
    parts.push(h("div", { class: "kpi-grid" },
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Direct Reports"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val" }, String(members.length)),
        h("div", { class: "kpi-sub" }, `${profile.department || me.department} department`),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Team Approvals Waiting"), h("span", { html: icon("clock") })),
        h("div", { class: "kpi-val" }, String(actionablePending)),
        h("div", { class: "kpi-sub" }, actionablePending ? "Review in Team Approvals" : "Queue clear"),
      ),
      balCard("EL"),
      balCard("CL"),
      balCard("SL"),
    ));
  } else {
    parts.push(h("div", { class: "kpi-grid" },
      balCard("EL"),
      balCard("CL"),
      balCard("SL"),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Reporting Manager"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val", style: "font-size:18px" }, manager ? manager.name : "Not assigned"),
        h("div", { class: "kpi-sub" }, manager ? `${manager.designation || "Manager"} · ${manager.department}` : "Contact Department HR"),
      ),
    ));
  }

  // Two-column operational cards
  const recentRows = (role === "hr_admin" || role === "dept_hr" || role === "manager") && teamRequests.length
    ? teamRequests.slice(0, 5).map((r) => {
        const stg = r.approval_stage || r.workflow_stage;
        return h("tr", null,
          h("td", null, h("b", null, r.request_id)),
          h("td", null, r.employee_name || r.employee_id),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, leaveStatusBadge(r.status, stg, r.is_blocked)),
          h("td", null, stageBadge(stg)),
        );
      })
    : requests.slice(0, 5).map((r) => {
        const stg = r.approval_stage || r.workflow_stage;
        return h("tr", null,
          h("td", null, h("b", null, r.request_id)),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, `${r.working_days}d`),
          h("td", null, leaveStatusBadge(r.status, stg, r.is_blocked)),
        );
      });

  const isQueueView = role === "hr_admin" || role === "dept_hr" || role === "manager";
  const leftCardTitle = isQueueView
    ? (role === "manager" ? "Recent Team Requests" : "Assigned Approvals Snapshot")
    : "My Recent Leave Requests";
  const leftCardLink = isQueueView ? "#/team-approvals" : "#/leaves";

  const leftCard = h("div", { class: "card" },
    h("div", { class: "card-head" },
      h("h2", null, leftCardTitle),
      h("a", { href: leftCardLink, style: "font-size:13px;font-weight:500" }, "View all →"),
    ),
    h("div", { class: "card-body", style: "padding:0" },
      recentRows.length
        ? h("div", { class: "table-wrap" },
            h("table", { class: "tbl" },
              h("thead", null, h("tr", null,
                (isQueueView
                  ? ["ID", "Applicant", "Type", "Dates", "Status", "Stage"]
                  : ["ID", "Type", "Dates", "Days", "Status"]).map((c) => h("th", null, c)),
              )),
              h("tbody", null, recentRows),
            ),
          )
        : h("div", { class: "empty-state" },
            h("span", { html: icon("calendar") }),
            h("p", null, isQueueView ? "No leave requests in your queue yet." : "No leave requests yet."),
          ),
    ),
  );

  const rightCard = h("div", { class: "card" },
    h("div", { class: "card-head" },
      h("h2", null, "Ask IntelliHR"),
      h("span", { class: "badge badge-role hr_admin" }, "RAG + MCP"),
    ),
    h("div", { class: "card-body" },
      h("p", { class: "muted", style: "font-size:13px;margin-bottom:12px" },
        "Query Asterbridge HR policies and your live database records in one step.",
      ),
      h("div", { class: "quick-prompts" }, QUICK_PROMPTS.map((q) =>
        h("button", {
          class: "qp-btn", type: "button",
          onclick: () => app.navigate(`#/chat?ask=${encodeURIComponent(q)}`),
        }, h("span", null, q), h("span", { html: icon("arrowR") })),
      )),
    ),
  );

  parts.push(h("div", { class: "grid-2" }, leftCard, rightCard));
  container.replaceChildren(...parts);
  return () => {};
}
