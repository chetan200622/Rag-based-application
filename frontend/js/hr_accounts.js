// HR Accounts Management (HR Admin only): provision Department HR, assign departments, reset passwords, suspend/reactivate.
import { api } from "./api.js";
import { app } from "./state.js";
import { avatar, fmtDate, h, icon, openModal, roleBadge, showTempPasswordDialog, toast } from "./ui.js";

export async function mount(root) {
  const wrap = h("div", null);
  root.replaceChildren(wrap);
  wrap.replaceChildren(h("div", { class: "loading" }, h("div", { class: "spinner" })));

  let users = [];
  let departments = [];
  let search = "";

  function openCreateHrModal() {
    const unassignedDepts = departments.filter((d) => !d.hr_user_id);
    const selectedDepts = new Set();

    const name = h("input", { class: "input", required: true, placeholder: "Priya Nair" });
    const empId = h("input", { class: "input", required: true, placeholder: "HR-001" });
    const email = h("input", { class: "input", type: "email", required: true, placeholder: "priya.hr@company.com" });
    const joinDate = h("input", { class: "input", type: "date", required: true });
    const title = h("input", { class: "input", placeholder: "Department HR Partner", value: "Department HR Partner" });
    const office = h("input", { class: "input", placeholder: "e.g. Bengaluru" });
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;

    const deptPicker = unassignedDepts.length
      ? h("div", { class: "check-list" }, ...unassignedDepts.map((d) => {
          const cb = h("input", {
            type: "checkbox",
            onchange: () => { if (cb.checked) selectedDepts.add(d.id); else selectedDepts.delete(d.id); },
          });
          return h("label", { class: "check-item" }, cb, h("span", null, `${d.name} (${d.code})`));
        }))
      : h("p", { class: "muted", style: "font-size:12.5px" }, "No unassigned departments right now. You can assign departments later from the Departments page.");

    openModal("Create Department HR Account", (close) => {
      const saveBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          if (!name.value.trim() || !empId.value.trim() || !email.value.trim() || !joinDate.value) {
            err.textContent = "Full name, employee ID, work email, and joining date are required.";
            err.hidden = false;
            return;
          }
          busy = true;
          saveBtn.disabled = true;
          saveBtn.textContent = "Creating…";
          try {
            const payload = {
              role: "dept_hr",
              name: name.value.trim(),
              employee_id: empId.value.trim().toUpperCase(),
              email: email.value.trim().toLowerCase(),
              joining_date: joinDate.value,
              job_title: title.value.trim() || "Department HR Partner",
              office: office.value.trim(),
              employment_type: "permanent",
              employment_status: "confirmed",
              department_ids: [...selectedDepts],
            };
            const res = await api.addUser(payload);
            close();
            showTempPasswordDialog({
              title: "Department HR Created",
              userName: res.user?.name || payload.name,
              email: res.user?.email || payload.email,
              role: "dept_hr",
              temporaryPassword: res.temporary_password,
              onDone: () => load(),
            });
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            saveBtn.disabled = false;
            saveBtn.textContent = "Create Account";
          }
        },
      }, "Create Account");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("p", { class: "muted", style: "font-size:13px" },
            "Creates a Department HR account with a one-time generated temporary password (mandatory change on first login).",
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Full Name"), name),
            h("div", { class: "field" }, h("label", null, "Employee ID"), empId),
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Work Email"), email),
            h("div", { class: "field" }, h("label", null, "Joining Date"), joinDate),
          ),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Designation"), title),
            h("div", { class: "field" }, h("label", null, "Office Location"), office),
          ),
          h("div", { class: "field" }, h("label", null, "Assign Unassigned Departments (optional)"), deptPicker),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          saveBtn,
        ],
      };
    });
  }

  function openEditHrModal(u) {
    const name = h("input", { class: "input", value: u.name || "", required: true });
    const title = h("input", { class: "input", value: u.job_title || "" });
    const office = h("input", { class: "input", value: u.office || "" });
    const status = h("select", { class: "select" },
      h("option", { value: "confirmed", selected: (u.employment_status || "confirmed") === "confirmed" }, "Confirmed"),
      h("option", { value: "probation", selected: u.employment_status === "probation" }, "Probation"),
    );
    const err = h("div", { class: "form-error", hidden: true });
    let busy = false;

    openModal(`Edit Department HR · ${u.name}`, (close) => {
      const saveBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        onclick: async () => {
          if (busy) return;
          err.hidden = true;
          busy = true;
          saveBtn.disabled = true;
          saveBtn.textContent = "Saving…";
          try {
            await api.editUser(u.id, {
              name: name.value.trim(),
              job_title: title.value.trim() || null,
              office: office.value.trim() || null,
              employment_status: status.value,
            });
            toast("Account updated", `${name.value.trim()} saved.`, "ok");
            close();
            await load();
          } catch (ex) {
            err.textContent = ex.message;
            err.hidden = false;
          } finally {
            busy = false;
            saveBtn.disabled = false;
            saveBtn.textContent = "Save Changes";
          }
        },
      }, "Save Changes");

      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:12px" },
          h("p", { class: "muted", style: "font-size:12.5px" },
            `Fixed fields — Role: Department HR · Employee ID: ${u.employee_id || "—"} · Email: ${u.email}`,
          ),
          h("div", { class: "field" }, h("label", null, "Full Name"), name),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Designation"), title),
            h("div", { class: "field" }, h("label", null, "Office"), office),
          ),
          h("div", { class: "field" }, h("label", null, "Employment Status"), status),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          saveBtn,
        ],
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
              title: "Temporary Password Reset",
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
          h("p", null, `Issue a new one-time temporary password for ${u.name} (${u.email})? Existing active sessions for this user will be invalidated immediately.`),
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          btn,
        ],
      };
    });
  }

  function openDeactivateModal(u) {
    const reason = h("textarea", { class: "textarea", placeholder: "Reason for deactivation or suspension (recorded in Audit History)…" });
    const err = h("div", { class: "form-error", hidden: true });
    const depBox = h("div", { hidden: true });
    let canEmergency = false;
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
            res.blocked_workflows ? `${res.blocked_workflows} workflow(s) marked blocked.` : `${u.name} can no longer sign in.`,
            "ok",
          );
          close();
          await load();
        } catch (ex) {
          if (ex.status === 409 && ex.details) {
            canEmergency = true;
            const d = ex.details;
            depBox.hidden = false;
            depBox.replaceChildren(h("div", { class: "warn-box danger" },
              h("b", null, "Active organizational dependencies detected"),
              h("p", null, d.message || "Standard deactivation is blocked because active departments or approvals depend on this HR account."),
              h("div", { style: "font-size:12.5px;margin-top:4px" },
                `Assigned Departments: ${(d.assigned_departments || []).join(", ") || 0} · Pending Approvals: ${d.pending_approvals || 0}`,
              ),
              h("p", { style: "font-size:12px;margin-top:4px" },
                "Only use Emergency Suspend if immediate lockout is required. Dependent workflows will display a blocked alert until resolved.",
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
          h("p", null, `Deactivating ${u.name} (${u.email}) revokes access immediately and logs the action in Audit History.`),
          h("div", { class: "field" }, h("label", null, "Reason"), reason),
          depBox,
          err,
        ),
        foot: [
          h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"),
          stdBtn,
          emgBtn,
        ],
      };
    });
  }

  function render() {
    const q = search.trim().toLowerCase();
    const admins = users.filter((u) => u.role === "hr_admin");
    const hrs = users.filter((u) => u.role === "dept_hr" && (!q || `${u.name} ${u.email} ${u.employee_id || ""}`.toLowerCase().includes(q)));

    const toolbar = h("div", { class: "page-toolbar" },
      h("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap" },
        h("input", {
          class: "input",
          style: "width:250px",
          placeholder: "Search Department HR…",
          value: search,
          oninput: (e) => { search = e.target.value; render(); },
        }),
        h("span", { class: "muted", style: "font-size:13px" }, `${hrs.length} Department HR account${hrs.length === 1 ? "" : "s"}`),
      ),
      h("button", {
        class: "btn btn-primary",
        type: "button",
        html: `${icon("plus")} Create Department HR`,
        onclick: openCreateHrModal,
      }),
    );

    const adminCard = admins.length ? h("div", { class: "card", style: "margin-bottom:16px" },
      h("div", { class: "card-head" }, h("h2", null, "Protected Root HR Admin"), h("span", { class: "badge badge-approved" }, "Active · Protected")),
      h("div", { class: "card-body" }, ...admins.map((a) =>
        h("div", { style: "display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap" },
          h("div", { style: "display:flex;align-items:center;gap:10px" },
            avatar(a.name, 36),
            h("div", null, h("b", null, a.name), h("div", { class: "muted", style: "font-size:12.5px" }, `${a.email} · ${a.employee_id || "HR-ADMIN"}`)),
          ),
          h("div", { style: "display:flex;align-items:center;gap:8px" },
            roleBadge(a.role),
            a.id === app.user?.id ? h("span", { class: "stage-chip" }, "You") : null,
          ),
        ),
      )),
    ) : null;

    const tableCard = h("div", { class: "card" },
      hrs.length
        ? h("div", { class: "table-wrap" },
            h("table", { class: "tbl" },
              h("thead", null, h("tr", null,
                h("th", null, "Department HR"),
                h("th", null, "Assigned Departments"),
                h("th", { class: "hide-sm" }, "Joined"),
                h("th", null, "Account Status"),
                h("th", null, "Actions"),
              )),
              h("tbody", null, ...hrs.map((u) => {
                const depts = u.assigned_departments || [];
                const deptNames = depts.length ? depts.map((d) => d.name || d.code).join(", ") : "Unassigned";
                return h("tr", null,
                  h("td", null,
                    h("div", { style: "display:flex;align-items:center;gap:10px" },
                      avatar(u.name, 32),
                      h("div", null,
                        h("b", { style: "display:block" }, u.name),
                        h("small", { class: "muted" }, `${u.email}${u.employee_id ? ` · ${u.employee_id}` : ""}`),
                      ),
                    ),
                  ),
                  h("td", null, deptNames),
                  h("td", { class: "hide-sm" }, fmtDate(u.joining_date)),
                  h("td", null,
                    h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
                      u.is_active
                        ? h("span", { class: "badge badge-approved" }, "Active")
                        : h("span", { class: "badge badge-inactive" }, "Inactive"),
                      u.must_change_password ? h("span", { class: "badge badge-pending" }, "Temp Password Pending") : null,
                    ),
                  ),
                  h("td", null,
                    h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
                      u.is_active ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => openEditHrModal(u) }, "Edit") : null,
                      u.is_active ? h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => openResetModal(u) }, "Reset Password") : null,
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
                          }, "Reactivate"),
                    ),
                  ),
                );
              })),
            ),
          )
        : h("div", { class: "empty-state" },
            h("span", { html: icon("shield") }),
            h("p", { style: "color:var(--ink);font-weight:600;margin-bottom:4px" }, "No Department HR accounts yet"),
            h("p", null, "Create a Department HR account, then assign them to departments."),
          ),
    );

    wrap.replaceChildren(toolbar, adminCard, tableCard);
  }

  async function load() {
    try {
      const [uRes, dRes] = await Promise.all([api.users(), api.departments()]);
      users = Array.isArray(uRes) ? uRes : (uRes?.users || []);
      departments = dRes.departments || [];
      render();
    } catch (ex) {
      wrap.replaceChildren(h("div", { class: "card" }, h("div", { class: "card-body" }, h("div", { class: "form-error" }, ex.message))));
    }
  }

  await load();
}
