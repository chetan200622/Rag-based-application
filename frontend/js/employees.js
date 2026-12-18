// HR-only Employee Management: filter/search, onboarding, manager assignment,
// leave initialization, role updates, and viewing per-employee leave balances & requests.
import { api } from "./api.js";
import { app } from "./state.js";
import { avatar, cap, fmtDate, h, icon, leaveStatusBadge, openModal, stageBadge, toast } from "./ui.js";

export async function mount(root) {
  const me = app.user;
  let users = [];
  let q = "";
  let roleFilter = "";
  let deptFilter = "";
  let statusFilter = "";

  const search = h("input", {
    class: "input", type: "search", style: "max-width:260px", placeholder: "Search name, ID, email…",
    "aria-label": "Search employees",
    oninput: (e) => { q = e.target.value.toLowerCase(); renderTable(); },
  });
  const roleSel = h("select", { class: "select", style: "width:auto", "aria-label": "Filter role", onchange: (e) => { roleFilter = e.target.value; renderTable(); } },
    h("option", { value: "" }, "All roles"),
    ["employee", "manager", "hr"].map((r) => h("option", { value: r }, r === "hr" ? "HR" : cap(r))),
  );
  const deptSel = h("select", { class: "select", style: "width:auto", "aria-label": "Filter department", onchange: (e) => { deptFilter = e.target.value; renderTable(); } });
  const statusSel = h("select", { class: "select", style: "width:auto", "aria-label": "Filter employment status", onchange: (e) => { statusFilter = e.target.value; renderTable(); } },
    h("option", { value: "" }, "All statuses"),
    ["pending_onboarding", "confirmed", "probation", "not_applicable", "inactive"].map((s) => h("option", { value: s }, cap(s.replace(/_/g, " ")))),
  );
  const addBtn = h("button", { class: "btn btn-primary", type: "button", onclick: openAddModal, html: icon("plus") + " Add Employee" });

  const pendingBanner = h("div");
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(
    pendingBanner,
    h("div", { class: "page-toolbar" },
      h("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center" }, search, deptSel, roleSel, statusSel),
      addBtn,
    ),
    card,
  );

  function renderDeptFilter() {
    const depts = [...new Set(users.map((u) => u.department).filter(Boolean))].sort();
    deptSel.replaceChildren(
      h("option", { value: "" }, "All departments"),
      ...depts.map((d) => h("option", { value: d, selected: d === deptFilter }, d)),
    );
  }

  function renderBanner() {
    const pendingCount = users.filter((u) => u.employment_status === "pending_onboarding").length;
    if (!pendingCount) { pendingBanner.replaceChildren(); return; }
    pendingBanner.replaceChildren(h("div", { class: "banner-warn" },
      h("span", { html: icon("alert") }),
      h("div", { style: "flex:1" },
        h("b", null, `${pendingCount} employee(s) awaiting onboarding`),
        h("p", null, "Configure joining date, reporting manager, employment status, and initial leave balances."),
      ),
      h("button", {
        class: "btn btn-ghost btn-sm", type: "button",
        onclick: () => { statusFilter = "pending_onboarding"; statusSel.value = "pending_onboarding"; renderTable(); },
      }, "Show pending"),
    ));
  }

  function renderTable() {
    const rows = users.filter((u) => {
      if (q && !(u.name.toLowerCase().includes(q) || (u.employee_id || "").toLowerCase().includes(q) || (u.email || "").toLowerCase().includes(q))) return false;
      if (roleFilter && u.role !== roleFilter) return false;
      if (deptFilter && u.department !== deptFilter) return false;
      if (statusFilter && u.employment_status !== statusFilter) return false;
      return true;
    });
    if (!rows.length) {
      card.replaceChildren(h("div", { class: "empty-state" }, h("span", { html: icon("users") }), h("p", null, "No employees match these filters.")));
      return;
    }
    const nameByEid = Object.fromEntries(users.map((u) => [u.employee_id, u.name]));
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Employee", "Role", "Department", "Manager", "Employment Status", "Joining Date", "Actions"].map((c) => h("th", null, c)))),
      h("tbody", null, rows.map((u) => h("tr", null,
        h("td", null, h("div", { style: "display:flex;align-items:center;gap:10px" },
          avatar(u.name, 34),
          h("div", null, h("b", null, u.id === me.id ? `${u.name} (you)` : u.name), h("div", { class: "muted", style: "font-size:12px" }, `${u.employee_id} · ${u.email}`)),
        )),
        h("td", null, h("span", { class: `badge badge-role ${u.role}` }, u.role === "hr" ? "HR" : cap(u.role))),
        h("td", null, u.department, u.office ? h("div", { class: "muted", style: "font-size:12px" }, u.office) : null),
        h("td", null, u.manager_id ? `${nameByEid[u.manager_id] || u.manager_id} (${u.manager_id})` : h("span", { class: "muted" }, "Unassigned")),
        h("td", null, h("span", { class: `badge ${u.employment_status === "pending_onboarding" ? "badge-pending" : "badge-approved"}` }, cap((u.employment_status || "").replace(/_/g, " ")))),
        h("td", null, fmtDate(u.joining_date)),
        h("td", null, h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
          u.employment_status === "pending_onboarding"
            ? h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => openOnboardModal(u) }, "Onboard")
            : h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => openLeaveRecordsModal(u) }, "Leaves"),
          h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openEditModal(u) }, "Edit"),
        )),
      ))),
    )));
  }

  function managerSelect(selectedEid, excludeEid) {
    const opts = users.filter((u) => u.is_active && u.employee_id !== excludeEid && (u.role === "manager" || u.role === "hr"));
    return h("select", { class: "select" },
      h("option", { value: "" }, "— No manager assigned —"),
      ...opts.map((m) => h("option", { value: m.employee_id, selected: m.employee_id === selectedEid }, `${m.name} (${m.employee_id} · ${cap(m.role)})`)),
    );
  }

  function openOnboardModal(u) {
    const jdate = h("input", { class: "input", type: "date", required: true, value: u.joining_date || new Date().toISOString().slice(0, 10) });
    const etype = h("select", { class: "select" }, ["permanent", "fixed_term", "intern"].map((t) => h("option", { value: t, selected: t === u.employment_type }, cap(t.replace("_", " ")))));
    const estatus = h("select", { class: "select" }, ["probation", "confirmed", "not_applicable"].map((s) => h("option", { value: s, selected: s === "probation" }, cap(s.replace("_", " ")))));
    const mgr = managerSelect(u.manager_id, u.employee_id);
    const dept = h("input", { class: "input", value: u.department || "General" });
    const title = h("input", { class: "input", value: u.job_title || "", placeholder: "e.g. Software Engineer" });
    const office = h("input", { class: "input", value: u.office || "Hyderabad", placeholder: "Hyderabad or Visakhapatnam" });
    const remote = h("input", { type: "checkbox", checked: Boolean(u.remote_compatible) });
    const yearEl = h("input", { class: "input", type: "number", value: "2027", min: "2020", max: "2100" });

    // Optional explicit starting balances for experienced transfers (blank = deterministic HR-01 policy math)
    const elInit = h("input", { class: "input", type: "number", step: "0.5", min: "0", placeholder: "Policy auto" });
    const slInit = h("input", { class: "input", type: "number", step: "0.5", min: "0", placeholder: "Policy auto" });
    const clInit = h("input", { class: "input", type: "number", step: "0.5", min: "0", placeholder: "Policy auto" });
    const err = h("div", { class: "form-error", hidden: true, role: "alert" });

    openModal(`Onboard ${u.name} (${u.employee_id})`, (close) => {
      const save = h("button", {
        class: "btn btn-primary", type: "button",
        onclick: async () => {
          err.hidden = true;
          if (!jdate.value) { err.textContent = "Joining date is required."; err.hidden = false; return; }
          save.disabled = true;
          try {
            const payload = {
              joining_date: jdate.value,
              employment_type: etype.value,
              employment_status: estatus.value,
              manager_id: mgr.value || null,
              department: dept.value.trim(),
              job_title: title.value.trim(),
              office: office.value.trim(),
              remote_compatible: remote.checked,
              leave_year: Number(yearEl.value) || 2027,
            };
            const hasOverride = elInit.value !== "" || slInit.value !== "" || clInit.value !== "";
            if (hasOverride) {
              payload.balances = {};
              if (elInit.value !== "") payload.balances.EL = { remaining_days: Number(elInit.value), reserved_days: 0, allocated_days: Number(elInit.value), used_days: 0 };
              if (slInit.value !== "") payload.balances.SL = { remaining_days: Number(slInit.value), reserved_days: 0, allocated_days: Number(slInit.value), used_days: 0 };
              if (clInit.value !== "") payload.balances.CL = { remaining_days: Number(clInit.value), reserved_days: 0, allocated_days: Number(clInit.value), used_days: 0 };
            }
            const out = await api.onboardUser(u.id, payload);
            toast("Onboarding completed", `${u.name} configured with ${(out.balances || []).length} leave balance(s).`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
            save.disabled = false;
          }
        },
      }, "Complete Onboarding");
      return {
        body: [
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Joining Date"), jdate), h("div", { class: "field" }, h("label", null, "Leave Year"), yearEl)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Employment Type"), etype), h("div", { class: "field" }, h("label", null, "Employment Status"), estatus)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Department"), dept), h("div", { class: "field" }, h("label", null, "Designation"), title)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Office"), office), h("div", { class: "field" }, h("label", null, "Reporting Manager"), mgr)),
          h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, remote, "Remote-compatible role (WFH eligible post-probation)"),
          h("div", { class: "confirm-card" },
            h("b", { style: "font-size:13px" }, "Initial Leave Balances (leave blank for HR-01 policy proration)"),
            h("div", { class: "row3" },
              h("div", { class: "field" }, h("label", null, "EL Days"), elInit),
              h("div", { class: "field" }, h("label", null, "SL Days"), slInit),
              h("div", { class: "field" }, h("label", null, "CL Days"), clInit),
            ),
          ),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), save],
      };
    });
  }

  function openEditModal(u) {
    const targetIsInitial = Boolean(u.is_initial_hr_admin);
    const targetIsHr = u.role === "hr";
    const isSelf = u.id === me.id;
    const canChangeRoleOrActive = !targetIsInitial && !isSelf && (!targetIsHr || Boolean(me.is_initial_hr_admin));
    const roleChoices = !canChangeRoleOrActive
      ? [u.role]
      : me.is_initial_hr_admin
      ? ["employee", "manager", "hr"]
      : ["employee", "manager"];

    const role = h(
      "select",
      { class: "select", disabled: !canChangeRoleOrActive },
      roleChoices.map((r) => h("option", { value: r, selected: r === u.role }, r === "hr" ? "HR" : cap(r))),
    );
    const dept = h("input", { class: "input", value: u.department || "" });
    const title = h("input", { class: "input", value: u.job_title || "" });
    const office = h("input", { class: "input", value: u.office || "" });
    const mgr = managerSelect(u.manager_id, u.employee_id);
    const statusChoices = canChangeRoleOrActive
      ? ["pending_onboarding", "probation", "confirmed", "not_applicable", "inactive"]
      : ["pending_onboarding", "probation", "confirmed", "not_applicable"];
    const remote = h("input", { type: "checkbox", checked: Boolean(u.remote_compatible) });
    const active = h("input", {
      type: "checkbox",
      checked: Boolean(u.is_active) && u.employment_status !== "inactive",
      disabled: !canChangeRoleOrActive || u.employment_status === "inactive",
    });
    const estatus = h(
      "select",
      {
        class: "select",
        onchange: () => {
          if (estatus.value === "inactive") {
            active.checked = false;
            active.disabled = true;
          } else {
            active.disabled = !canChangeRoleOrActive;
          }
        },
      },
      statusChoices.map((s) => h("option", { value: s, selected: s === u.employment_status }, cap(s.replace(/_/g, " ")))),
    );
    const err = h("div", { class: "form-error", hidden: true, role: "alert" });
    const guardNote = targetIsInitial
      ? "Initial HR Admin is protected and cannot be demoted or deactivated."
      : targetIsHr && !isSelf && !me.is_initial_hr_admin
      ? "Only the initial HR Admin can change another HR account's role or active status."
      : !me.is_initial_hr_admin
      ? "Only the initial HR Admin can promote employees to HR."
      : "";

    openModal(`Edit ${u.name} (${u.employee_id})`, (close) => {
      const save = h("button", {
        class: "btn btn-primary", type: "button",
        onclick: async () => {
          err.hidden = true;
          save.disabled = true;
          try {
            const payload = {
              department: dept.value.trim(),
              job_title: title.value.trim(),
              office: office.value.trim(),
              manager_id: mgr.value || null,
              employment_status: estatus.value,
              remote_compatible: remote.checked,
            };
            if (canChangeRoleOrActive) {
              payload.role = role.value;
              payload.is_active = estatus.value === "inactive" ? false : active.checked;
            }
            await api.editUser(u.id, payload);
            toast("Employee updated", `${u.name} saved.`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
            save.disabled = false;
          }
        },
      }, "Save Changes");
      return {
        body: [
          guardNote ? h("p", { class: "muted", style: "font-size:12.5px" }, guardNote) : null,
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Role"), role), h("div", { class: "field" }, h("label", null, "Employment Status"), estatus)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Department"), dept), h("div", { class: "field" }, h("label", null, "Designation"), title)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Office"), office), h("div", { class: "field" }, h("label", null, "Reporting Manager"), mgr)),
          h("div", { style: "display:flex;gap:18px;flex-wrap:wrap" },
            h("label", { style: "display:flex;align-items:center;gap:6px;font-size:13.5px" }, remote, "Remote-compatible"),
            h("label", { style: "display:flex;align-items:center;gap:6px;font-size:13.5px" }, active, "Account active"),
          ),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), save],
      };
    });
  }

  async function openLeaveRecordsModal(u) {
    try {
      const [balRes, reqRes] = await Promise.all([
        api.leaveBalances({ employee: u.employee_id }),
        api.leaveRequests({ employee: u.employee_id }),
      ]);
      const bals = balRes.balances || [];
      const reqs = reqRes.requests || [];
      openModal(`Leave Records — ${u.name} (${u.employee_id})`, (close) => ({
        body: [
          h("h4", { style: "font-size:14px" }, `Balances (${balRes.leave_year || "Current"})`),
          bals.length
            ? h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
                h("thead", null, h("tr", null, ["Type", "Remaining", "Reserved", "Available"].map((c) => h("th", null, c)))),
                h("tbody", null, bals.map((b) => h("tr", null, h("td", null, b.leave_type), h("td", null, String(b.remaining_days)), h("td", null, String(b.reserved_days)), h("td", null, h("b", null, String(b.available_days)))))),
              ))
            : h("p", { class: "muted" }, balRes.message || "No leave balances recorded."),
          h("h4", { style: "font-size:14px;margin-top:6px" }, `Leave Requests (${reqs.length})`),
          reqs.length
            ? h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
                h("thead", null, h("tr", null, ["ID", "Type", "Dates", "Days", "Status", "Stage"].map((c) => h("th", null, c)))),
                h("tbody", null, reqs.map((r) => h("tr", null,
                  h("td", null, h("b", null, r.request_id)),
                  h("td", null, r.leave_type),
                  h("td", null, `${r.start_date}..${r.end_date}`),
                  h("td", null, String(r.working_days)),
                  h("td", null, leaveStatusBadge(r.status, r.approval_stage)),
                  h("td", null, stageBadge(r.approval_stage)),
                ))),
              ))
            : h("p", { class: "muted" }, "No leave requests found."),
        ],
        foot: [h("button", { class: "btn btn-primary", type: "button", onclick: close }, "Close")],
      }));
    } catch (ex) {
      toast("Couldn’t load leave records", ex.message, "error");
    }
  }

  function openAddModal() {
    const roleChoices = me.is_initial_hr_admin ? ["employee", "manager", "hr"] : ["employee", "manager"];
    const f = {
      name: h("input", { class: "input", required: true, placeholder: "Full name" }),
      email: h("input", { class: "input", type: "email", required: true, placeholder: "name@asterbridge.example" }),
      password: h("input", { class: "input", type: "password", required: true, minlength: 6, placeholder: "Initial password (min 6 chars)" }),
      department: h("input", { class: "input", value: "Engineering" }),
      job_title: h("input", { class: "input", placeholder: "Software Engineer" }),
      office: h("input", { class: "input", value: "Hyderabad" }),
      role: h("select", { class: "select" }, roleChoices.map((r) => h("option", { value: r }, r === "hr" ? "HR" : cap(r)))),
    };
    const err = h("div", { class: "form-error", hidden: true, role: "alert" });
    openModal("Add Employee Account", (close) => {
      const save = h("button", {
        class: "btn btn-primary", type: "button",
        onclick: async () => {
          err.hidden = true;
          save.disabled = true;
          try {
            await api.addUser({
              name: f.name.value.trim(),
              email: f.email.value.trim(),
              password: f.password.value,
              department: f.department.value.trim() || "General",
              job_title: f.job_title.value.trim(),
              office: f.office.value.trim(),
              role: f.role.value,
            });
            toast("Employee added", "Created pending onboarding. Click Onboard to configure manager & leave balances.", "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
            save.disabled = false;
          }
        },
      }, "Create Account");
      return {
        body: [
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Full name"), f.name), h("div", { class: "field" }, h("label", null, "Work email"), f.email)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Department"), f.department), h("div", { class: "field" }, h("label", null, "Role"), f.role)),
          h("div", { class: "row2" }, h("div", { class: "field" }, h("label", null, "Designation"), f.job_title), h("div", { class: "field" }, h("label", null, "Office"), f.office)),
          h("div", { class: "field" }, h("label", null, "Initial Password"), f.password),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), save],
      };
    });
  }

  async function load() {
    try {
      users = await api.users();
      renderDeptFilter();
      renderBanner();
      renderTable();
    } catch (ex) {
      card.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  await load();
  return () => {};
}
