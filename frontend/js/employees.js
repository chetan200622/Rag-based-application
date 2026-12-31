// Department-scoped Employee & Manager Management (HR Admin & Department HR).
// Enforces fixed organizational hierarchy: same-department managers only, copy-once temp passwords, scoped actions.
import { api } from "./api.js";
import { app } from "./state.js";
import {
  avatar,
  cap,
  fmtDate,
  h,
  icon,
  leaveStatusBadge,
  openModal,
  roleBadge,
  roleLabel,
  showTempPasswordDialog,
  stageBadge,
  toast,
} from "./ui.js";

export async function mount(root, params) {
  const me = app.user;
  const isAdmin = me.role === "hr_admin";
  let activeTab = params?.get("tab") === "managers" ? "managers" : "employees";
  let deptFilter = params?.get("dept") || "";
  let statusFilter = "";
  let q = "";
  let users = [];
  let departments = [];

  const tabs = h("div", { class: "tabs" });
  const search = h("input", {
    class: "input",
    type: "search",
    style: "max-width:250px",
    placeholder: "Search name, ID, email…",
    oninput: (e) => { q = e.target.value.toLowerCase(); renderTable(); },
  });
  const deptSel = h("select", {
    class: "select",
    style: "width:auto",
    onchange: (e) => { deptFilter = e.target.value; renderTable(); },
  });
  const statusSel = h("select", {
    class: "select",
    style: "width:auto",
    onchange: (e) => { statusFilter = e.target.value; renderTable(); },
  },
    h("option", { value: "" }, "All statuses"),
    h("option", { value: "confirmed" }, "Confirmed"),
    h("option", { value: "probation" }, "Probation"),
    h("option", { value: "pending_onboarding" }, "Pending Onboarding"),
    h("option", { value: "inactive" }, "Inactive"),
  );

  const addMgrBtn = h("button", {
    class: "btn btn-soft",
    type: "button",
    disabled: true,
    html: `${icon("plus")} Create Manager`,
    onclick: () => openCreateUserModal("manager"),
  });
  const addEmpBtn = h("button", {
    class: "btn btn-primary",
    type: "button",
    disabled: true,
    html: `${icon("plus")} Create Employee`,
    onclick: () => openCreateUserModal("employee"),
  });

  const banner = h("div");
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));

  root.replaceChildren(
    banner,
    h("div", { class: "page-toolbar" },
      tabs,
      h("div", { style: "display:flex;gap:8px;flex-wrap:wrap" }, addMgrBtn, addEmpBtn),
    ),
    h("div", { class: "page-toolbar" },
      h("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center" }, search, deptSel, statusSel),
    ),
    card,
  );

  function renderTabs() {
    const empCount = users.filter((u) => u.role === "employee").length;
    const mgrCount = users.filter((u) => u.role === "manager").length;
    tabs.replaceChildren(
      h("button", {
        type: "button",
        class: activeTab === "employees" ? "active" : "",
        onclick: () => { activeTab = "employees"; renderTabs(); renderTable(); },
      }, `Employees (${empCount})`),
      h("button", {
        type: "button",
        class: activeTab === "managers" ? "active" : "",
        onclick: () => { activeTab = "managers"; renderTabs(); renderTable(); },
      }, `Managers (${mgrCount})`),
    );
  }

  function renderDeptFilter() {
    deptSel.replaceChildren(
      h("option", { value: "" }, "All departments"),
      ...departments.map((d) => h("option", { value: String(d.id), selected: String(d.id) === String(deptFilter) }, `${d.name} (${d.code})`)),
    );
  }

  function renderBanner() {
    const operational = departments.filter((d) => d.operational);
    if (!operational.length) {
      banner.replaceChildren(h("div", { class: "banner-warn" },
        h("span", { html: icon("alert") }),
        h("div", { style: "flex:1" },
          h("b", null, "No operational departments available yet"),
          h("p", null, isAdmin
            ? "Create a department and assign an active Department HR before creating managers or onboarding employees."
            : "You need an operational assigned department to create managers and onboard employees."),
        ),
        isAdmin ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => app.navigate("#/departments") }, "Open Departments") : null,
      ));
      addMgrBtn.disabled = true;
      addEmpBtn.disabled = true;
      return;
    }
    banner.replaceChildren();
    addMgrBtn.disabled = false;
    addEmpBtn.disabled = false;
  }

  function renderTable() {
    const targetRole = activeTab === "managers" ? "manager" : "employee";
    const rows = users.filter((u) => {
      if (u.role !== targetRole) return false;
      if (deptFilter && String(u.department_id) !== String(deptFilter)) return false;
      if (statusFilter) {
        if (statusFilter === "inactive" && u.is_active) return false;
        if (statusFilter !== "inactive" && (u.employment_status !== statusFilter || !u.is_active)) return false;
      }
      if (q && !`${u.name} ${u.employee_id || ""} ${u.email || ""} ${u.department || ""}`.toLowerCase().includes(q)) return false;
      return true;
    });

    if (!rows.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("users") }),
        h("p", null, `No ${activeTab} match your current filters.`),
      ));
      return;
    }

    const nameByEid = Object.fromEntries(users.map((u) => [u.employee_id, u.name]));
    const headers = activeTab === "managers"
      ? ["Manager", "Department", "Employment", "Joined", "Account", "Actions"]
      : ["Employee", "Department", "Reporting Manager", "Employment", "Joined", "Actions"];

    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, headers.map((c) => h("th", null, c)))),
      h("tbody", null, rows.map((u) => h("tr", null,
        h("td", null, h("div", { style: "display:flex;align-items:center;gap:10px" },
          avatar(u.name, 34),
          h("div", null,
            h("b", null, u.id === me.id ? `${u.name} (you)` : u.name),
            h("div", { class: "muted", style: "font-size:12px" }, `${u.employee_id || "—"} · ${u.email}`),
          ),
        )),
        h("td", null, u.department || "—", u.office ? h("div", { class: "muted", style: "font-size:12px" }, u.office) : null),
        activeTab === "employees"
          ? h("td", null, u.manager_id ? `${nameByEid[u.manager_id] || u.manager_id} (${u.manager_id})` : h("span", { class: "muted" }, "Unassigned"))
          : null,
        h("td", null,
          h("span", { class: `badge ${u.is_active ? "badge-approved" : "badge-inactive"}` },
            u.is_active ? cap((u.employment_status || "active").replace(/_/g, " ")) : "Inactive",
          ),
          u.probation_status === "on_probation" ? h("div", { class: "muted", style: "font-size:11.5px;margin-top:2px" }, "On probation") : null,
        ),
        h("td", null, fmtDate(u.joining_date)),
        activeTab === "managers"
          ? h("td", null,
              h("div", { style: "display:flex;gap:5px;flex-wrap:wrap" },
                u.is_active ? h("span", { class: "badge badge-approved" }, "Active") : h("span", { class: "badge badge-inactive" }, "Inactive"),
                u.must_change_password ? h("span", { class: "badge badge-pending" }, "Temp Pw") : null,
              ),
            )
          : null,
        h("td", null, h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
          h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => openLeaveRecordsModal(u) }, "Leaves"),
          u.is_active ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openEditModal(u) }, "Edit") : null,
          u.is_active ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openResetModal(u) }, "Reset Password") : null,
          isAdmin ? (
            u.is_active
              ? h("button", { class: "btn btn-danger btn-sm", type: "button", onclick: () => openDeactivateModal(u) }, "Deactivate")
              : h("button", {
                  class: "btn btn-soft btn-sm",
                  type: "button",
                  onclick: async () => {
                    try {
                      await api.activateUser(u.id, { employment_status: "confirmed" });
                      toast("Account reactivated", `${u.name} restored.`, "ok");
                      await load();
                    } catch (ex) { toast("Action failed", ex.message, "error"); }
                  },
                }, "Reactivate")
          ) : null,
        )),
      ))),
    )));
  }

  function openCreateUserModal(targetRole) {
    const operational = departments.filter((d) => d.operational);
    if (!operational.length) {
      toast("No operational department", "Assign an active Department HR to a department first.", "error");
      return;
    }

    const isEmp = targetRole === "employee";
    const defaultDept = operational.find((d) => String(d.id) === String(deptFilter)) || operational[0];

    const deptSelM = h("select", { class: "select" },
      ...operational.map((d) => h("option", { value: String(d.id), selected: d.id === defaultDept.id }, `${d.name} (${d.code})`)),
    );
    const mgrSel = h("select", { class: "select" });
    const deptHrInfo = h("div", { class: "muted", style: "font-size:12.5px" });
    const mgrWarn = h("div", { class: "form-error", hidden: true });

    const name = h("input", { class: "input", required: true, placeholder: isEmp ? "Rohan Verma" : "Ananya Menon" });
    const empId = h("input", { class: "input", required: true, placeholder: isEmp ? "EMP-101" : "MGR-101" });
    const email = h("input", { class: "input", type: "email", required: true, placeholder: "user@company.com" });
    const joinDate = h("input", { class: "input", type: "date", required: true });
    const jobTitle = h("input", { class: "input", placeholder: isEmp ? "Software Engineer" : "Engineering Manager" });
    const office = h("input", { class: "input", placeholder: "e.g. Bengaluru" });
    const empType = h("select", { class: "select" },
      h("option", { value: "permanent" }, "Permanent"),
      h("option", { value: "fixed_term" }, "Fixed Term"),
      h("option", { value: "intern" }, "Intern"),
    );
    const empStatus = h("select", { class: "select" },
      h("option", { value: "confirmed" }, "Confirmed"),
      h("option", { value: "probation" }, "On Probation"),
    );
    const remote = h("input", { type: "checkbox" });
    const err = h("div", { class: "form-error", hidden: true });
    let managersLoaded = !isEmp;
    let availableMgrs = [];
    let busy = false;
    let saveBtn = null;

    async function refreshDeptManagers() {
      const deptId = deptSelM.value;
      const deptObj = operational.find((d) => String(d.id) === String(deptId));
      deptHrInfo.textContent = deptObj?.hr_user
        ? `Assigned Department HR: ${deptObj.hr_user.name} (${deptObj.hr_user.employee_id || deptObj.hr_user.email})`
        : "Assigned Department HR: —";
      if (!isEmp) return;

      managersLoaded = false;
      mgrWarn.hidden = true;
      mgrSel.replaceChildren(h("option", { value: "" }, "Loading managers…"));
      if (saveBtn) saveBtn.disabled = true;
      try {
        const res = await api.departmentManagers(deptId);
        availableMgrs = res.managers || [];
        managersLoaded = true;
        if (!availableMgrs.length) {
          mgrSel.replaceChildren(h("option", { value: "" }, "No active managers in this department"));
          mgrWarn.textContent = `Department "${deptObj?.name || deptId}" has no active Managers yet. Create a Manager for this department before onboarding an Employee.`;
          mgrWarn.hidden = false;
          if (saveBtn) saveBtn.disabled = true;
        } else {
          mgrSel.replaceChildren(
            ...availableMgrs.map((m) => h("option", { value: m.employee_id }, `${m.name} (${m.employee_id}${m.job_title ? ` · ${m.job_title}` : ""})`)),
          );
          if (saveBtn) saveBtn.disabled = false;
        }
      } catch (ex) {
        mgrWarn.textContent = ex.message;
        mgrWarn.hidden = false;
      }
    }

    deptSelM.addEventListener("change", refreshDeptManagers);

    openModal(isEmp ? "Create & Onboard Employee" : "Create Department Manager", (close) => {
      saveBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          if (!name.value.trim() || !empId.value.trim() || !email.value.trim() || !joinDate.value) {
            err.textContent = "Full name, Employee ID, Work Email, and Joining Date are required.";
            err.hidden = false;
            return;
          }
          if (isEmp && (!managersLoaded || !mgrSel.value)) {
            err.textContent = "Select an active reporting manager from the same department.";
            err.hidden = false;
            return;
          }
          busy = true;
          saveBtn.disabled = true;
          saveBtn.textContent = "Creating…";
          try {
            const payload = {
              role: targetRole,
              department_id: deptSelM.value,
              name: name.value.trim(),
              employee_id: empId.value.trim().toUpperCase(),
              email: email.value.trim().toLowerCase(),
              joining_date: joinDate.value,
              job_title: jobTitle.value.trim() || (isEmp ? "Team Member" : "Department Manager"),
              office: office.value.trim(),
              employment_type: empType.value,
              employment_status: empStatus.value,
              probation_status: empStatus.value === "probation" ? "on_probation" : "completed",
              remote_compatible: remote.checked,
            };
            if (isEmp) payload.manager_id = mgrSel.value;

            const res = await api.addUser(payload);
            close();
            showTempPasswordDialog({
              title: isEmp ? "Employee Onboarded" : "Manager Account Created",
              userName: res.user?.name || payload.name,
              email: res.user?.email || payload.email,
              role: targetRole,
              temporaryPassword: res.temporary_password,
              onDone: () => { activeTab = isEmp ? "employees" : "managers"; load(); },
            });
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            saveBtn.disabled = isEmp && !availableMgrs.length;
            saveBtn.textContent = isEmp ? "Onboard Employee" : "Create Manager";
          }
        },
      }, isEmp ? "Onboard Employee" : "Create Manager");

      refreshDeptManagers();

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("p", { class: "muted", style: "font-size:12.5px" },
            isEmp
              ? "Creates an Employee bound to this department & reporting manager with policy leave allocations and a one-time temporary password."
              : "Creates an active Manager in this department with no separate reporting manager required. Leave approvals route to the Department HR.",
          ),
          h("div", { class: "field" }, h("label", null, "Department"), deptSelM, deptHrInfo),
          isEmp ? h("div", { class: "field" }, h("label", null, "Reporting Manager (same department only)"), mgrSel, mgrWarn) : null,
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Full Name"), name),
            h("div", { class: "field" }, h("label", null, "Employee ID"), empId),
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Work Email"), email),
            h("div", { class: "field" }, h("label", null, "Joining Date"), joinDate),
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Designation"), jobTitle),
            h("div", { class: "field" }, h("label", null, "Office"), office),
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Employment Type"), empType),
            h("div", { class: "field" }, h("label", null, "Employment Status"), empStatus),
          ),
          h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, remote, "Remote-compatible role (allows WFH eligibility)"),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          saveBtn,
        ],
      };
    });
  }

  function openEditModal(u) {
    const name = h("input", { class: "input", value: u.name || "", required: true });
    const title = h("input", { class: "input", value: u.job_title || "" });
    const office = h("input", { class: "input", value: u.office || "" });
    const empType = h("select", { class: "select" },
      ["permanent", "fixed_term", "intern"].map((t) =>
        h("option", { value: t, selected: u.employment_type === t }, cap(t.replace(/_/g, " "))),
      ),
    );
    const estatus = h("select", { class: "select" },
      ["confirmed", "probation", "not_applicable"].map((s) =>
        h("option", { value: s, selected: u.employment_status === s }, cap(s.replace(/_/g, " "))),
      ),
    );
    const probation = h("select", { class: "select" },
      ["completed", "on_probation", "pending", "not_applicable"].map((s) =>
        h("option", { value: s, selected: u.probation_status === s }, cap(s.replace(/_/g, " "))),
      ),
    );
    const remote = h("input", { type: "checkbox", checked: Boolean(u.remote_compatible) });
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;

    openModal(`Edit Profile · ${u.name}`, (close) => {
      const save = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          busy = true;
          save.disabled = true;
          save.textContent = "Saving…";
          try {
            await api.editUser(u.id, {
              name: name.value.trim(),
              job_title: title.value.trim() || null,
              office: office.value.trim() || null,
              employment_type: empType.value,
              employment_status: estatus.value,
              probation_status: probation.value,
              remote_compatible: remote.checked,
            });
            toast("Profile updated", `${name.value.trim()} saved.`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            save.disabled = false;
            save.textContent = "Save Changes";
          }
        },
      }, "Save Changes");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("div", { class: "kv-grid", style: "padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:#faf8f5" },
            h("div", null, h("span", { class: "muted" }, "Fixed Role"), h("b", null, roleLabel(u.role))),
            h("div", null, h("span", { class: "muted" }, "Department"), h("b", null, u.department || "—")),
            h("div", null, h("span", { class: "muted" }, "Employee ID"), h("b", null, u.employee_id || "—")),
            u.manager_id ? h("div", null, h("span", { class: "muted" }, "Reporting Manager"), h("b", null, u.manager_id)) : null,
          ),
          h("p", { class: "muted", style: "font-size:12px" },
            "Organizational fields (role, department, reporting manager) are fixed after creation. Use Deactivate if an account must be closed.",
          ),
          h("div", { class: "field" }, h("label", null, "Full Name"), name),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Designation"), title),
            h("div", { class: "field" }, h("label", null, "Office"), office),
          ),
          h("div", { class: "row3" },
            h("div", { class: "field" }, h("label", null, "Employment Type"), empType),
            h("div", { class: "field" }, h("label", null, "Employment Status"), estatus),
            h("div", { class: "field" }, h("label", null, "Probation Status"), probation),
          ),
          h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, remote, "Remote-compatible role"),
          err,
        ),
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), save],
      };
    });
  }

  function openResetModal(u) {
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;
    openModal(`Reset Password · ${u.name}`, (close) => {
      const btn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          busy = true;
          btn.disabled = true;
          btn.textContent = "Generating…";
          try {
            const res = await api.resetPassword(u.id);
            close();
            showTempPasswordDialog({
              title: "Temporary Password Issued",
              userName: res.user?.name || u.name,
              email: res.user?.email || u.email,
              role: u.role,
              temporaryPassword: res.temporary_password,
              onDone: () => load(),
            });
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
            busy = false;
            btn.disabled = false;
            btn.textContent = "Generate Temporary Password";
          }
        },
      }, "Generate Temporary Password");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:10px" },
          h("p", null, `Issue a new temporary password for ${u.name} (${u.email})? Previous sessions will be invalidated immediately.`),
          err,
        ),
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
      };
    });
  }

  function openDeactivateModal(u) {
    const reason = h("textarea", { class: "textarea", placeholder: "Reason for deactivation or suspension (logged in Audit History)…" });
    const err = h("div", { class: "form-error", hidden: true });
    const depBox = h("div", { hidden: true });
    let busy = false;

    openModal(`Deactivate Account · ${u.name}`, (close) => {
      const submitDeactivate = async (emergencySuspend) => {
        if (busy) return;
        err.hidden = true;
        busy = true;
        try {
          const res = await api.deactivateUser(u.id, {
            emergency_suspend: emergencySuspend,
            reason: reason.value.trim() || (emergencySuspend ? "Emergency suspension by HR Admin" : "Deactivated by HR Admin"),
          });
          toast(
            emergencySuspend ? "Account suspended" : "Account deactivated",
            res.blocked_workflows ? `${res.blocked_workflows} workflow(s) marked blocked.` : `${u.name} deactivated.`,
            "ok",
          );
          close();
          await load();
        } catch (ex) {
          if (ex.status === 409 && ex.details) {
            const d = ex.details;
            depBox.hidden = false;
            depBox.replaceChildren(h("div", { class: "warn-box danger" },
              h("b", null, "Organizational dependencies found"),
              h("p", null, d.message || "Standard deactivation is blocked while active direct reports or pending approvals depend on this account."),
              h("div", { style: "font-size:12.5px;margin-top:4px" },
                `Active Direct Reports: ${d.active_direct_reports || 0} · Pending Approvals: ${d.pending_approvals || 0}`,
              ),
              h("p", { style: "font-size:12px;margin-top:4px" },
                "Confirming Emergency Suspend locks the account immediately and marks pending dependent workflows as blocked.",
              ),
            ));
            emgBtn.hidden = false;
          } else {
            err.textContent = ex.message;
            err.hidden = false;
          }
        } finally {
          busy = false;
        }
      };

      const stdBtn = h("button", { class: "btn btn-danger", type: "button", onclick: () => submitDeactivate(false) }, "Deactivate");
      const emgBtn = h("button", { class: "btn btn-danger", type: "button", hidden: true, onclick: () => submitDeactivate(true) }, "Confirm Emergency Suspend");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("p", null, `Deactivating ${u.name} (${roleLabel(u.role)}) immediately blocks sign-in and invalidates existing sessions.`),
          h("div", { class: "field" }, h("label", null, "Reason"), reason),
          depBox,
          err,
        ),
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), stdBtn, emgBtn],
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
                h("tbody", null, bals.map((b) => h("tr", null,
                  h("td", null, b.leave_type),
                  h("td", null, String(b.remaining_days)),
                  h("td", null, String(b.reserved_days)),
                  h("td", null, h("b", null, String(b.available_days))),
                ))),
              ))
            : h("p", { class: "muted" }, balRes.message || "No leave balances recorded."),
          h("h4", { style: "font-size:14px;margin-top:6px" }, `Leave Requests (${reqs.length})`),
          reqs.length
            ? h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
                h("thead", null, h("tr", null, ["ID", "Type", "Dates", "Days", "Status", "Stage"].map((c) => h("th", null, c)))),
                h("tbody", null, reqs.map((r) => h("tr", null,
                  h("td", null, h("b", null, r.request_id)),
                  h("td", null, r.leave_type),
                  h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
                  h("td", null, String(r.working_days)),
                  h("td", null, leaveStatusBadge(r.status, r.approval_stage, r.is_blocked)),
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

  async function load() {
    try {
      const [uRes, dRes] = await Promise.all([api.users(), api.departments()]);
      users = Array.isArray(uRes) ? uRes : (uRes?.users || []);
      departments = dRes.departments || [];
      renderTabs();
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
