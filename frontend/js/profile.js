// Authenticated Employee Profile + Reporting Manager details (never shows tokens or hashes).
import { api } from "./api.js";
import { avatar, cap, fmtDate, h, icon } from "./ui.js";

export async function mount(root) {
  const wrap = h("div", { class: "stack" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(wrap);

  let data;
  try {
    data = await api.leaveProfile();
  } catch (ex) {
    wrap.replaceChildren(h("div", { class: "form-error" }, ex.message));
    return () => {};
  }

  const p = data.profile || {};
  const mgr = data.manager;
  const fields = [
    ["Employee ID", p.employee_id],
    ["Work Email", p.email],
    ["Role", p.role === "hr" ? "HR Administrator" : cap(p.role)],
    ["Department", p.department],
    ["Designation", p.designation || "Not assigned"],
    ["Office Location", p.office || "Not assigned"],
    ["Joining Date", p.joining_date ? fmtDate(p.joining_date) : "Not configured"],
    ["Employment Type", cap((p.employment_type || "").replace(/_/g, " "))],
    ["Employment Status", cap((p.employment_status || "").replace(/_/g, " "))],
    ["Probation Status", cap((p.probation_status || "").replace(/_/g, " "))],
    ["Remote-Compatible Role", p.remote_compatible ? "Yes" : "No (On-site role)"],
  ];

  const profileCard = h("div", { class: "card card-pad" },
    h("div", { style: "display:flex;align-items:center;gap:14px;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:16px" },
      avatar(p.name || "?", 52),
      h("div", null,
        h("h2", { style: "font-size:19px" }, p.name || "—"),
        h("p", { class: "muted" }, [p.designation, p.department, p.employee_id].filter(Boolean).join(" · ")),
      ),
    ),
    h("div", { class: "confirm-grid", style: "grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px 20px" },
      fields.map(([k, v]) => h("div", null, h("span", null, k), h("b", { style: "color:var(--ink)" }, v || "—"))),
    ),
  );

  const mgrCard = h("div", { class: "card card-pad" },
    h("h3", { style: "font-size:15.5px;margin-bottom:10px" }, "Reporting Manager"),
    mgr
      ? h("div", { class: "confirm-grid", style: "grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px" },
          h("div", null, h("span", null, "Name"), h("b", null, `${mgr.name} (${mgr.manager_id})`)),
          h("div", null, h("span", null, "Designation"), h("b", null, mgr.designation || "—")),
          h("div", null, h("span", null, "Department"), h("b", null, mgr.department || "—")),
          h("div", null, h("span", null, "Office"), h("b", null, mgr.office || "—")),
        )
      : h("p", { class: "muted" }, "No reporting manager assigned."),
  );

  wrap.replaceChildren(
    p.pending_onboarding
      ? h("div", { class: "banner-warn" },
          h("span", { html: icon("alert") }),
          h("div", null, h("b", null, "Pending HR Onboarding"), h("p", null, data.notice || "Ask HR to configure your joining date, manager, and leave allocations.")),
        )
      : null,
    profileCard,
    mgrCard,
  );
  return () => {};
}
