// Work From Home (WFH) view: personal weekly allowance, apply modal, history, and role-scoped approval queue.
import { api } from "./api.js";
import { app } from "./state.js";
import { h, icon, openModal, toast, cap } from "./ui.js";

function statusPill(status) {
  const map = { approved: "badge-approved", pending: "badge-pending", rejected: "badge-rejected", cancelled: "badge-cancelled" };
  return h("span", { class: `badge ${map[status] || "badge-cancelled"}` }, cap(status || "pending"));
}

function stageLabel(stage) {
  const map = {
    pending_manager: "Awaiting Manager",
    pending_dept_hr: "Awaiting Dept HR",
    pending_hr_admin: "Awaiting HR Admin",
    completed: "Completed",
    rejected: "Rejected",
    cancelled: "Cancelled",
  };
  return map[stage] || stage || "—";
}

function localTodayIso() {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

export async function mount(root) {
  const me = app.user;
  const isReviewer = me.role === "manager" || me.role === "dept_hr" || me.role === "hr_admin";
  let activeTab = "mine";

  const kpiGrid = h("div", { class: "kpi-grid" });
  const eligBanner = h("div", { class: "card", style: "padding:14px 18px" });
  const tabs = h("div", { class: "tabs", style: "width:fit-content;margin:0" });
  const tableWrap = h("div", { class: "card", style: "padding:0;overflow:auto" });

  const page = h("div", { class: "stack" },
    h("div", { class: "page-toolbar" },
      tabs,
      h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: openApplyModal, html: icon("plus") + (me.role === "hr_admin" ? " Record WFH" : " Apply for WFH") }),
    ),
    kpiGrid,
    eligBanner,
    tableWrap,
  );
  root.replaceChildren(page);

  const tabList = [["mine", "My WFH"]];
  if (isReviewer) {
    tabList.push(["approvals", "Pending Approvals"]);
    tabList.push(["team", me.role === "hr_admin" ? "All WFH Records" : "Team WFH"]);
  }

  function renderTabs() {
    tabs.replaceChildren(...tabList.map(([k, label]) =>
      h("button", { type: "button", class: activeTab === k ? "active" : "", onclick: () => { activeTab = k; renderTabs(); load(); } }, label)
    ));
  }

  function renderKpis(u) {
    const tile = (label, val, sub) => h("div", { class: "kpi" },
      h("div", { class: "kpi-top" }, h("span", null, label)),
      h("div", { class: "kpi-val" }, String(val)),
      sub ? h("div", { class: "muted", style: "font-size:12px;margin-top:2px" }, sub) : null,
    );
    kpiGrid.replaceChildren(
      tile("Weekly allowance", `${u.weekly_limit ?? 2}d`, `${u.week_start || ""} – ${u.week_end || ""}`),
      tile("Approved", `${u.approved_days ?? 0}d`, "This Mon–Sun week"),
      tile("Pending", `${u.pending_days ?? 0}d`, "Reserved capacity"),
      tile("Available", `${u.remaining_days ?? 2}d`, "Routine days left"),
    );
  }

  function renderEligibility(el) {
    const ok = el.eligible;
    const badge = h("span", { class: `badge ${ok ? "badge-approved" : "badge-rejected"}` }, ok ? "Eligible for WFH" : "Not eligible");
    const detail = ok
      ? `Up to 2 routine full-day WFH days per Monday–Sunday week (HR-02 §2.2). WFH is working time, not leave.`
      : (el.failed_reasons || []).join(" ") || "Eligibility requirements not met under HR-02 §2.1.";
    eligBanner.replaceChildren(
      h("div", { style: "display:flex;align-items:center;gap:10px;flex-wrap:wrap" },
        badge,
        h("span", { style: "font-size:13.5px;color:var(--ink)" }, detail),
      ),
    );
  }

  function renderTable(rows) {
    if (!rows.length) {
      tableWrap.replaceChildren(h("div", { class: "empty-state", style: "padding:28px" },
        activeTab === "approvals" ? "No WFH requests awaiting your approval." : "No WFH requests found."));
      return;
    }
    const showEmp = activeTab !== "mine";
    const thead = h("thead", null, h("tr", null,
      h("th", null, "ID"),
      showEmp ? h("th", null, "Employee") : null,
      h("th", null, "Date(s)"),
      h("th", null, "Days"),
      h("th", null, "Type"),
      h("th", null, "Reason"),
      h("th", null, "Status"),
      h("th", null, "Stage"),
      h("th", null, "Actions"),
    ));
    const tbody = h("tbody", null, ...rows.map((r) => {
      const actions = [];
      if (activeTab === "mine" && (r.status === "pending" || (r.status === "approved" && r.start_date >= localTodayIso()))) {
        actions.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => doCancel(r) }, r.status === "pending" ? "Withdraw" : "Cancel"));
      }
      if (activeTab === "approvals" && r.status === "pending") {
        actions.push(h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => doApprove(r) }, "Approve"));
        actions.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => doReject(r) }, "Reject"));
      }
      const dateStr = r.end_date && r.end_date !== r.start_date ? `${r.start_date} → ${r.end_date}` : r.start_date;
      return h("tr", null,
        h("td", null, h("b", null, r.request_id)),
        showEmp ? h("td", null, `${r.employee_name || r.employee_id}`, h("div", { class: "muted", style: "font-size:12px" }, r.department || "")) : null,
        h("td", null, dateStr),
        h("td", null, `${r.working_days}`),
        h("td", null, cap(r.request_type)),
        h("td", { style: "max-width:220px" }, r.reason || "—"),
        h("td", null, statusPill(r.status)),
        h("td", null, stageLabel(r.approval_stage)),
        h("td", { style: "white-space:nowrap;display:flex;gap:6px" }, actions.length ? actions : "—"),
      );
    }));
    tableWrap.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" }, thead, tbody)));
  }

  async function load() {
    try {
      const [u, el, list] = await Promise.all([
        api.wfhUsage(),
        api.wfhEligibility(),
        api.wfhRequests({ scope: activeTab }),
      ]);
      renderKpis(u);
      renderEligibility(el);
      renderTable(list.requests || []);
    } catch (ex) {
      toast("Couldn’t load WFH data", ex.message, "error");
    }
  }

  async function doApprove(r) {
    try {
      await api.approveWfh(r.request_id, { remarks: "Approved" });
      toast("WFH approved", `${r.request_id} updated.`, "ok");
      await load();
    } catch (ex) { toast("Couldn’t approve", ex.message, "error"); }
  }

  function doReject(r) {
    const reason = h("textarea", { class: "textarea", placeholder: "Required reason for rejection", required: true });
    const err = h("div", { class: "form-error", hidden: true });
    openModal(`Reject ${r.request_id}`, (close) => {
      const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
        if (!reason.value.trim()) { err.textContent = "A rejection reason is required."; err.hidden = false; return; }
        btn.disabled = true;
        try {
          await api.rejectWfh(r.request_id, { remarks: reason.value.trim() });
          toast("WFH rejected", `${r.request_id} rejected.`, "ok");
          close(); await load();
        } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
      } }, "Confirm Rejection");
      return { body: [h("div", { class: "field" }, h("label", null, "Rejection reason"), reason), err], foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn] };
    });
  }

  async function doCancel(r) {
    if (!confirm(`Cancel WFH request ${r.request_id} (${r.start_date})?`)) return;
    try {
      await api.cancelWfh(r.request_id, { reason: "Cancelled from WFH workspace" });
      toast("WFH cancelled", `${r.request_id} removed and weekly capacity released.`, "ok");
      await load();
    } catch (ex) { toast("Couldn’t cancel", ex.message, "error"); }
  }

  function openApplyModal() {
    const start = h("input", { class: "input", type: "date", min: localTodayIso(), required: true });
    const end = h("input", { class: "input", type: "date", min: localTodayIso() });
    const rtype = h("select", { class: "select" },
      h("option", { value: "routine" }, "Routine (≥1 working day notice)"),
      h("option", { value: "emergency" }, "Emergency (same-day before shift)"),
      h("option", { value: "extended" }, "Extended (>2 days/week exception)"),
    );
    const reason = h("textarea", { class: "textarea", placeholder: "Reason (written business justification required for Extended WFH)" });
    const err = h("div", { class: "form-error", hidden: true });
    openModal(me.role === "hr_admin" ? "Record WFH" : "Apply for Work From Home", (close) => {
      const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
        err.hidden = true;
        if (!start.value) { err.textContent = "Please choose a start date."; err.hidden = false; return; }
        btn.disabled = true;
        try {
          const res = await api.submitWfh({
            start_date: start.value,
            end_date: end.value || start.value,
            request_type: rtype.value,
            reason: reason.value.trim(),
          });
          toast("WFH submitted", `${res.request.request_id} (${res.request.status}).`, "ok");
          close(); activeTab = "mine"; renderTabs(); await load();
        } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
      } }, me.role === "hr_admin" ? "Record WFH" : "Submit Request");
      return {
        body: [
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Start date"), start),
            h("div", { class: "field" }, h("label", null, "End date (optional)"), end),
          ),
          h("div", { class: "field" }, h("label", null, "Category"), rtype),
          h("div", { class: "field" }, h("label", null, "Reason"), reason),
          h("small", { class: "muted" }, "Full-day WFH only. Does not deduct EL/SL/CL leave balances."),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
      };
    });
  }

  renderTabs();
  await load();
  const onNotif = () => load();
  document.addEventListener("kc:notifications", onNotif);
  return () => document.removeEventListener("kc:notifications", onNotif);
}
