// Role-adaptive IntelliHR Dashboard backed strictly by live API data.
import { api } from "./api.js";
import { app } from "./state.js";
import { cap, fmtDate, h, icon, LEAVE_NAMES, leaveStatusBadge, stageBadge } from "./ui.js";

const QUICK_PROMPTS = [
  "How many leaves do I have?",
  "Am I eligible for work from home?",
  "Can I take three days of earned leave?",
  "Show my pending leave applications.",
];

export async function mount(root) {
  const me = app.user;
  const container = h("div", { class: "stack" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(container);

  let profData = null;
  let balData = null;
  let reqData = null;
  let teamData = null;
  let teamReqData = null;
  let allUsers = null;
  let errorMsg = null;

  try {
    const calls = [
      api.leaveProfile(),
      api.leaveBalances(),
      api.leaveRequests(),
    ];
    if (me.role === "manager" || me.role === "hr") {
      calls.push(api.teamMembers());
      calls.push(api.teamLeaveRequests());
    }
    if (me.role === "hr") {
      calls.push(api.users());
    }
    const res = await Promise.all(calls);
    [profData, balData, reqData] = res;
    if (me.role === "manager" || me.role === "hr") {
      teamData = res[3];
      teamReqData = res[4];
    }
    if (me.role === "hr") {
      allUsers = res[5];
    }
  } catch (ex) {
    errorMsg = ex.message;
  }

  if (errorMsg) {
    container.replaceChildren(h("div", { class: "form-error" }, `Unable to load dashboard data: ${errorMsg}`));
    return () => {};
  }

  const profile = profData?.profile || {};
  const manager = profData?.manager || null;
  const pendingOnboarding = Boolean(profData?.pending_onboarding || balData?.pending_onboarding);
  const balances = balData?.balances || [];
  const requests = reqData?.requests || [];
  const pendingCount = requests.filter((r) => r.status === "pending").length;

  const balCard = (lt) => {
    const row = balances.find((b) => b.leave_type === lt);
    if (pendingOnboarding) {
      return h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, LEAVE_NAMES[lt] || lt), h("span", { html: icon("calendar") })),
        h("div", { class: "kpi-val", style: "font-size:17px;color:var(--warn)" }, "Pending onboarding"),
        h("div", { class: "kpi-sub" }, "Awaiting HR leave initialization"),
      );
    }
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

  // Welcome summary header card
  parts.push(h("div", { class: "card card-pad", style: "display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap" },
    h("div", null,
      h("h2", { style: "font-size:20px" }, `Welcome, ${profile.name || me.name}`),
      h("p", { class: "muted", style: "margin-top:4px" },
        `${profile.employee_id || me.employee_id} · ${profile.department || me.department}`
        + (profile.designation ? ` · ${profile.designation}` : "")
        + ` · Employment: ${cap((profile.employment_status || me.employment_status || "active").replace(/_/g, " "))}`,
      ),
    ),
    h("div", { style: "display:flex;gap:8px;flex-wrap:wrap" },
      h("button", { class: "btn btn-primary", type: "button", onclick: () => app.navigate("#/chat"), html: icon("chat") + " Open AI Assistant" }),
      h("button", { class: "btn btn-ghost", type: "button", onclick: () => app.navigate("#/leaves"), html: icon("calendar") + " My Leaves" }),
    ),
  ));

  if (pendingOnboarding) {
    parts.push(h("div", { class: "banner-warn", role: "status" },
      h("span", { html: icon("alert") }),
      h("div", null,
        h("b", null, "HR onboarding pending"),
        h("p", null, "Your employment profile, reporting manager, and leave allocations must be configured by HR before leave balances become available."),
      ),
    ));
  }

  // Employee KPIs
  parts.push(h("div", { class: "kpi-grid" },
    balCard("EL"),
    balCard("CL"),
    balCard("SL"),
    h("div", { class: "kpi" },
      h("div", { class: "kpi-top" }, h("span", null, "My Pending Requests"), h("span", { html: icon("clock") })),
      h("div", { class: "kpi-val" }, String(pendingCount)),
      h("div", { class: "kpi-sub" }, `${requests.length} total leave request(s)`),
    ),
  ));

  // Role-specific operational KPIs (Manager & HR)
  if (me.role === "manager" && teamData && teamReqData) {
    const teamReqs = teamReqData.requests || [];
    const awaitingMgr = teamReqs.filter((r) =>
      (r.status === "pending" && r.approval_stage === "pending_manager")
      || (r.status === "approved" && r.approval_stage === "cancellation_pending_manager"),
    ).length;
    parts.push(h("div", { class: "kpi-grid" },
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Direct Reports"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val" }, String(teamData.count ?? (teamData.team_members || []).length)),
        h("div", { class: "kpi-sub" }, "Assigned via reporting hierarchy"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Awaiting Manager Decision"), h("span", { html: icon("clock") })),
        h("div", { class: "kpi-val" }, String(awaitingMgr)),
        h("div", { class: "kpi-sub" }, h("a", { style: "color:var(--accent);font-weight:500", href: "#/team-approvals" }, "Review team approvals →")),
      ),
    ));
  }

  if (me.role === "hr" && allUsers && teamReqData) {
    const awaitingOnboard = allUsers.filter((u) => u.employment_status === "pending_onboarding").length;
    const hrQueue = (teamReqData.requests || []).filter((r) => r.status === "pending" && r.approval_stage === "pending_hr").length;
    parts.push(h("div", { class: "kpi-grid" },
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Total Employees"), h("span", { html: icon("users") })),
        h("div", { class: "kpi-val" }, String(allUsers.length)),
        h("div", { class: "kpi-sub" }, h("a", { style: "color:var(--accent);font-weight:500", href: "#/employees" }, "Open Employee Management →")),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Awaiting Onboarding"), h("span", { html: icon("user") })),
        h("div", { class: "kpi-val" }, String(awaitingOnboard)),
        h("div", { class: "kpi-sub" }, awaitingOnboard ? "Configure in Employee Management" : "All employees configured"),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Requests Awaiting HR Stage"), h("span", { html: icon("shield") })),
        h("div", { class: "kpi-val" }, String(hrQueue)),
        h("div", { class: "kpi-sub" }, h("a", { style: "color:var(--accent);font-weight:500", href: "#/team-approvals" }, "Open HR approvals →")),
      ),
      h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, "Policy Knowledge Base"), h("span", { html: icon("book") })),
        h("div", { class: "kpi-val", style: "font-size:17px" }, "HR Policies"),
        h("div", { class: "kpi-sub" }, h("a", { style: "color:var(--accent);font-weight:500", href: "#/knowledge" }, "Manage policy PDFs →")),
      ),
    ));
  }

  // Main 2-column section: recent leave requests + reporting manager & AI quick prompts
  const recentRows = requests.slice(0, 5);
  const recentCard = h("div", { class: "card" },
    h("div", { class: "card-head" },
      h("h3", null, "My Recent Leave Requests"),
      h("a", { class: "btn btn-ghost btn-sm", href: "#/leaves" }, "Manage leaves"),
    ),
    recentRows.length
      ? h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
          h("thead", null, h("tr", null, ["Request ID", "Type", "Dates", "Days", "Status", "Stage"].map((t) => h("th", null, t)))),
          h("tbody", null, recentRows.map((r) => h("tr", null,
            h("td", null, h("b", null, r.request_id)),
            h("td", null, r.leave_type),
            h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
            h("td", null, `${r.working_days}`),
            h("td", null, leaveStatusBadge(r.status, r.approval_stage)),
            h("td", null, stageBadge(r.approval_stage)),
          ))),
        ))
      : h("div", { class: "empty-state" }, h("span", { html: icon("calendar") }), h("p", null, "No leave applications submitted yet.")),
  );

  // Team activity card for Manager/HR when available
  const teamReqsAll = (teamReqData?.requests || []).slice(0, 5);
  const teamActivityCard = (me.role === "manager" || me.role === "hr")
    ? h("div", { class: "card" },
        h("div", { class: "card-head" },
          h("h3", null, me.role === "hr" ? "Recent Company Leave Activity" : "Recent Team Leave Activity"),
          h("a", { class: "btn btn-ghost btn-sm", href: "#/team-approvals" }, "Open Approvals"),
        ),
        teamReqsAll.length
          ? h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
              h("thead", null, h("tr", null, ["Request", "Employee", "Dates", "Days", "Status"].map((t) => h("th", null, t)))),
              h("tbody", null, teamReqsAll.map((r) => h("tr", null,
                h("td", null, h("b", null, r.request_id)),
                h("td", null, r.employee_name || r.employee_id),
                h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
                h("td", null, `${r.working_days}`),
                h("td", null, leaveStatusBadge(r.status, r.approval_stage)),
              ))),
            ))
          : h("div", { class: "empty-state" }, h("p", null, "No team leave requests recorded yet.")),
      )
    : null;

  const mgrCard = h("div", { class: "card card-pad" },
    h("h3", { style: "font-size:15.5px;margin-bottom:10px" }, "Reporting Manager"),
    manager
      ? h("div", { style: "display:flex;flex-direction:column;gap:4px" },
          h("b", { style: "color:var(--ink)" }, `${manager.name} (${manager.manager_id})`),
          h("span", { class: "muted" }, [manager.designation, manager.department, manager.office].filter(Boolean).join(" · ")),
          h("small", { class: "muted", style: "margin-top:4px" }, profData?.approval_note || ""),
        )
      : h("p", { class: "muted" }, "No reporting manager is currently assigned."),
  );

  const aiQuickCard = h("div", { class: "card card-pad" },
    h("h3", { style: "font-size:15.5px;margin-bottom:6px" }, "Ask IntelliHR Assistant"),
    h("p", { class: "muted", style: "font-size:13px;margin-bottom:12px" }, "Try a question grounded in Asterbridge policies and your live records:"),
    h("div", { class: "quick-prompts" }, QUICK_PROMPTS.map((q) =>
      h("button", {
        class: "qp-btn", type: "button",
        onclick: () => app.navigate(`#/chat?ask=${encodeURIComponent(q)}`),
      }, h("span", null, q), h("span", { html: icon("arrowR") })),
    )),
  );

  parts.push(h("div", { class: "grid-2" },
    h("div", { class: "stack" }, recentCard, teamActivityCard),
    h("div", { class: "stack" }, mgrCard, aiQuickCard),
  ));

  container.replaceChildren(...parts);
  return () => {};
}
