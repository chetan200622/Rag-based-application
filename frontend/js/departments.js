// Department Management view: HR Admin creates & assigns HR; Dept HR views assigned departments.
import { api, session } from "./api.js";
import { app } from "./state.js";
import { h, icon, openModal, toast } from "./ui.js";

export async function mount(root) {
  const isAdmin = app.isHrAdmin();
  const wrap = h("div", null);
  root.replaceChildren(wrap);
  wrap.replaceChildren(h("div", { class: "loading" }, h("div", { class: "spinner" })));

  let departments = [];
  let deptHrUsers = [];
  let statsByDept = {};

  function openCreateModal() {
    const unassignedHrs = deptHrUsers.filter((u) => u.is_active);
    const codeInp = h("input", { class: "input", required: true, placeholder: "e.g. ENG", maxlength: 24 });
    const nameInp = h("input", { class: "input", required: true, placeholder: "e.g. Engineering", maxlength: 100 });
    const hrSel = h("select", { class: "select" },
      h("option", { value: "" }, "Leave unassigned for now"),
      ...unassignedHrs.map((u) =>
        h("option", { value: u.id }, `${u.name} (${u.employee_id || u.email})`),
      ),
    );
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;

    openModal("Create Department", (close) => {
      const saveBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          const code = codeInp.value.trim().toUpperCase();
          const name = nameInp.value.trim();
          if (!code || !name) {
            err.textContent = "Department code and name are required.";
            err.hidden = false;
            return;
          }
          busy = true;
          saveBtn.disabled = true;
          saveBtn.textContent = "Creating…";
          try {
            const payload = { code, name };
            if (hrSel.value) payload.hr_user_id = hrSel.value;
            await api.createDepartment(payload);
            toast("Department created", `${name} (${code}) added.`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            saveBtn.disabled = false;
            saveBtn.textContent = "Create Department";
          }
        },
      }, "Create Department");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("p", { class: "muted", style: "font-size:13px" },
            "Departments remain non-operational for manager/employee onboarding until an active Department HR is assigned.",
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Department Code"), codeInp),
            h("div", { class: "field" }, h("label", null, "Department Name"), nameInp),
          ),
          h("div", { class: "field" },
            h("label", null, "Primary Department HR (optional)"),
            hrSel,
            h("small", { class: "muted" }, "Assignment becomes fixed once saved."),
          ),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          saveBtn,
        ],
      };
    });
  }

  function openAssignHrModal(dept) {
    const activeHrs = deptHrUsers.filter((u) => u.is_active);
    if (!activeHrs.length) {
      toast("No active Department HR accounts", "Create a Department HR account first in HR Accounts.", "info", 5500);
      app.navigate("#/hr-accounts");
      return;
    }
    const sel = h("select", { class: "select" },
      h("option", { value: "" }, "Select Department HR…"),
      ...activeHrs.map((u) => {
        const count = (u.assigned_departments || []).length;
        return h("option", { value: u.id }, `${u.name} (${u.employee_id || u.email}) · ${count} dept${count === 1 ? "" : "s"}`);
      }),
    );
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;

    openModal(`Assign Department HR · ${dept.name}`, (close) => {
      const saveBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          if (!sel.value) {
            err.textContent = "Please select an active Department HR user.";
            err.hidden = false;
            return;
          }
          busy = true;
          saveBtn.disabled = true;
          saveBtn.textContent = "Assigning…";
          try {
            await api.assignDepartmentHr(dept.id, sel.value);
            toast("Department HR assigned", `${dept.name} is now operational.`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            saveBtn.disabled = false;
            saveBtn.textContent = "Assign HR";
          }
        },
      }, "Assign HR");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("div", { class: "warn-box" },
            h("b", null, "Permanent assignment"),
            h("p", null, `Assigning a primary Department HR to ${dept.name} (${dept.code}) finalizes ownership under the fixed organizational hierarchy.`),
          ),
          h("div", { class: "field" }, h("label", null, "Department HR"), sel),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          saveBtn,
        ],
      };
    });
  }

  function render() {
    const toolbar = h("div", { class: "page-toolbar" },
      h("div", null,
        h("b", { style: "font-size:15px" }, isAdmin ? `${departments.length} Organization Department${departments.length === 1 ? "" : "s"}` : `${departments.length} Assigned Department${departments.length === 1 ? "" : "s"}`),
        h("p", { class: "muted", style: "font-size:12.5px" },
          isAdmin
            ? "Create operational departments and bind each one to a primary Department HR partner."
            : "Departments under your HR scope. Manage their managers and employees from Employee Management.",
        ),
      ),
      isAdmin ? h("button", {
        class: "btn btn-primary",
        type: "button",
        html: `${icon("plus")} Create Department`,
        onclick: openCreateModal,
      }) : null,
    );

    if (!departments.length) {
      wrap.replaceChildren(
        toolbar,
        h("div", { class: "card" },
          h("div", { class: "empty-state" },
            h("span", { html: icon("building") }),
            h("p", { style: "color:var(--ink);font-weight:600;margin-bottom:4px" }, isAdmin ? "No departments created yet" : "No assigned departments"),
            h("p", null, isAdmin
              ? "Create your first department, then assign an active Department HR user to begin onboarding managers and employees."
              : "You have not been assigned to manage any departments yet. Contact HR Admin."),
            isAdmin ? h("div", { style: "margin-top:14px" },
              h("button", { class: "btn btn-primary", type: "button", onclick: openCreateModal }, "Create First Department"),
            ) : null,
          ),
        ),
      );
      return;
    }

    const cards = h("div", { class: "grid-2" }, ...departments.map((d) => {
      const st = statsByDept[d.id] || {};
      const pendingLeaves = st.pending_leave_requests ?? "—";
      const hrLabel = d.hr_user
        ? `${d.hr_user.name}${d.hr_user.employee_id ? ` (${d.hr_user.employee_id})` : ""}${d.hr_user.is_active === false ? " · Suspended" : ""}`
        : "Unassigned";

      return h("div", { class: "card" },
        h("div", { class: "card-head" },
          h("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap" },
            h("h2", null, d.name),
            h("span", { class: "stage-chip" }, d.code),
          ),
          d.operational
            ? h("span", { class: "badge badge-approved" }, "Operational")
            : h("span", { class: "badge badge-pending" }, d.hr_user_id ? "HR Inactive / Blocked" : "Awaiting HR"),
        ),
        h("div", { class: "card-body" },
          h("div", { class: "kv-grid" },
            h("div", null, h("span", { class: "muted" }, "Assigned Department HR"), h("b", null, hrLabel)),
            h("div", null, h("span", { class: "muted" }, "Managers"), h("b", null, String(d.manager_count ?? 0))),
            h("div", null, h("span", { class: "muted" }, "Employees"), h("b", null, String(d.employee_count ?? 0))),
            !isAdmin ? h("div", null, h("span", { class: "muted" }, "Pending Approvals"), h("b", null, String(pendingLeaves))) : null,
          ),
          h("div", { style: "display:flex;gap:8px;flex-wrap:wrap;margin-top:14px" },
            isAdmin && !d.hr_user_id ? h("button", {
              class: "btn btn-primary btn-sm",
              type: "button",
              onclick: () => openAssignHrModal(d),
            }, "Assign Department HR") : null,
            d.operational ? h("button", {
              class: "btn btn-soft btn-sm",
              type: "button",
              onclick: () => app.navigate(`#/employees?dept=${encodeURIComponent(d.id)}`),
            }, "View Managers & Employees") : null,
          ),
        ),
      );
    }));

    wrap.replaceChildren(toolbar, cards);
  }

  async function load() {
    try {
      const [dRes, uRes] = await Promise.all([
        api.departments(),
        isAdmin ? api.users().catch(() => ({ users: [] })) : Promise.resolve({ users: [] }),
      ]);
      departments = dRes.departments || [];
      app.departments = departments.map((d) => d.name);
      session.departments = app.departments;
      const rawUsers = Array.isArray(uRes) ? uRes : (uRes?.users || []);
      deptHrUsers = rawUsers.filter((u) => u.role === "dept_hr");

      if (!isAdmin && departments.length) {
        const statsArr = await Promise.all(
          departments.map((d) => api.departmentStats(d.id).catch(() => null)),
        );
        statsByDept = {};
        statsArr.forEach((s) => { if (s?.id) statsByDept[s.id] = s; });
      }
      render();
    } catch (ex) {
      wrap.replaceChildren(h("div", { class: "card" }, h("div", { class: "card-body" }, h("div", { class: "form-error" }, ex.message))));
    }
  }

  await load();
}
