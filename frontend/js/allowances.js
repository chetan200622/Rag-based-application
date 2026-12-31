// Allowances & Reimbursements view (Phase 3A: Learning Allowance + reusable receipt uploader).
import { api } from "./api.js";
import { app } from "./state.js";
import { h, icon, openModal, toast, cap } from "./ui.js";

function fmtInr(val) {
  const num = Number(val ?? 0);
  if (Number.isNaN(num)) return "₹0.00";
  return `₹${num.toLocaleString("en-IN", { minimumFractionDigits: 0, maximumFractionDigits: 2 })}`;
}

function statusPill(status, label) {
  const map = { approved: "badge-approved", fulfilled: "badge-fulfilled", pending: "badge-pending", rejected: "badge-rejected", cancelled: "badge-cancelled", expired: "badge-expired" };
  return h("span", { class: `badge ${map[status] || "badge-cancelled"}` }, label || cap(status || "pending"));
}

export async function mount(root) {
  const me = app.user;
  const isReviewer = ["manager", "dept_hr", "hr_admin"].includes(me.role);
  const isAdmin = me.role === "hr_admin";
  let activeTab = "mine";

  const kpiGrid = h("div", { class: "kpi-grid" });
  const eligCard = h("div", { class: "card", style: "padding:14px 18px" });
  const tabs = h("div", { class: "tabs", style: "width:fit-content;margin:0" });
  const content = h("div", { class: "stack" });

  root.replaceChildren(
    h("div", { class: "stack" },
      h("div", { class: "page-toolbar" },
        tabs,
        h("div", { style: "display:flex;gap:8px;flex-wrap:wrap" },
          h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: openCourseModal, html: icon("plus") + " Request Course Approval" }),
        ),
      ),
      kpiGrid,
      eligCard,
      content,
    ),
  );

  const tabList = [["mine", "My Learning Allowance"]];
  if (isReviewer) tabList.push(["approvals", "Pending Approvals"]);
  if (isAdmin) tabList.push(["all", "All Records"]);

  function renderTabs() {
    tabs.replaceChildren(...tabList.map(([k, lbl]) =>
      h("button", { type: "button", class: activeTab === k ? "active" : "", onclick: () => { activeTab = k; renderTabs(); load(); } }, lbl)
    ));
  }

  async function viewReceipt(attId) {
    try {
      const blob = await api.fetchReceiptBlob(attId);
      const url = URL.createObjectURL(blob);
      window.open(url, "_blank", "noopener");
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (ex) { toast("Cannot view receipt", ex.message, "error"); }
  }

  function renderKpis(b) {
    const tile = (label, val, sub) => h("div", { class: "kpi" },
      h("div", { class: "kpi-top" }, h("span", null, label)),
      h("div", { class: "kpi-val" }, val),
      sub ? h("div", { class: "muted", style: "font-size:12px;margin-top:2px" }, sub) : null,
    );
    kpiGrid.replaceChildren(
      tile(`Entitlement (${b.allowance_year})`, fmtInr(b.annual_entitlement), "Expires Dec 31"),
      tile("Reserved", fmtInr(b.reserved_amount), "Approved courses"),
      tile("Utilized", fmtInr(b.utilized_amount), "Reimbursement Approved"),
      tile("Available", fmtInr(b.available_amount), "Remaining this year"),
    );
    eligCard.replaceChildren(h("div", { style: "display:flex;align-items:center;gap:10px;flex-wrap:wrap" },
      h("span", { class: `badge ${b.eligible ? "badge-approved" : "badge-rejected"}` }, b.eligible ? "Eligible" : "Not eligible"),
      h("span", { style: "font-size:13.5px" }, b.eligible ? "Learning Allowance (HR-06 §6.4): prior approval required before purchase; final status is Reimbursement Approved (not Paid)." : (b.ineligible_reason || "Not eligible for annual learning allowance.")),
    ));
  }

  function lrnTable(rows, isQueue) {
    if (!rows.length) return h("div", { class: "muted", style: "padding:14px" }, isQueue ? "No course approvals awaiting your review." : "No course approval requests yet.");
    return h("div", { class: "table-wrap", style: "margin-top:10px" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null,
        h("th", null, "ID"), isQueue ? h("th", null, "Employee") : null,
        h("th", null, "Course"), h("th", null, "Provider"), h("th", null, "Year"),
        h("th", { class: "num" }, "Amount"), h("th", null, "Status"), h("th", null, "Actions"),
      )),
      h("tbody", null, ...rows.map((r) => {
        const acts = [];
        if (isQueue && r.status === "pending") {
          acts.push(h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: async () => {
            try { await api.approveLearning(r.request_id, {}); toast("Approved", `${r.request_id} reserved.`, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Approve"));
          acts.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
            const rsn = prompt(`Rejection reason for ${r.request_id}:`);
            if (!rsn?.trim()) return;
            try { await api.rejectLearning(r.request_id, { reason: rsn.trim() }); toast("Rejected", r.request_id, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Reject"));
        } else if (!isQueue && r.status === "approved") {
          acts.push(h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => openClaimModal(r) }, "Submit Receipt"));
          acts.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
            try { await api.cancelLearning(r.request_id, {}); toast("Cancelled", "Reservation released.", "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Cancel"));
        } else if (!isQueue && r.status === "pending") {
          acts.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
            try { await api.cancelLearning(r.request_id, {}); toast("Withdrawn", r.request_id, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Withdraw"));
        }
        return h("tr", null,
          h("td", null, h("b", null, r.request_id)),
          isQueue ? h("td", null, r.employee_name || r.employee_id) : null,
          h("td", null, r.course_name),
          h("td", null, r.provider || "—"),
          h("td", null, String(r.allowance_year)),
          h("td", { class: "num" }, fmtInr(r.approved_amount || r.estimated_amount)),
          h("td", null, statusPill(r.status)),
          h("td", { class: "actions" }, h("div", { class: "action-group" }, acts.length ? acts : "—")),
        );
      })),
    ));
  }

  function clmTable(rows, isQueue) {
    if (!rows.length) return h("div", { class: "muted", style: "padding:14px" }, isQueue ? "No reimbursement claims awaiting your review." : "No reimbursement claims submitted yet.");
    return h("div", { class: "table-wrap", style: "margin-top:10px" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null,
        h("th", null, "Claim"), isQueue ? h("th", null, "Employee") : null,
        h("th", null, "Course Ref"), h("th", { class: "num" }, "Claimed"), h("th", { class: "num" }, "Approved"),
        h("th", null, "Date"), h("th", null, "Receipt"), h("th", null, "Status"), h("th", null, "Actions"),
      )),
      h("tbody", null, ...rows.map((c) => {
        const acts = [];
        if (isQueue && isAdmin && c.status === "pending") {
          acts.push(h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: async () => {
            try { await api.approveReimbursement(c.claim_id, {}); toast("Reimbursement Approved", c.claim_id, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Approve"));
          acts.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
            const rsn = prompt(`Rejection reason for ${c.claim_id}:`);
            if (!rsn?.trim()) return;
            try { await api.rejectReimbursement(c.claim_id, { reason: rsn.trim() }); toast("Rejected", c.claim_id, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Reject"));
        } else if (!isQueue && c.status === "pending") {
          acts.push(h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
            try { await api.cancelReimbursement(c.claim_id, {}); toast("Withdrawn", c.claim_id, "ok"); await load(); }
            catch (ex) { toast("Failed", ex.message, "error"); }
          } }, "Withdraw"));
        }
        return h("tr", null,
          h("td", null, h("b", null, c.claim_id)),
          isQueue ? h("td", null, c.employee_name || c.employee_id) : null,
          h("td", null, c.learning_approval_id || "—"),
          h("td", { class: "num" }, fmtInr(c.claimed_amount)),
          h("td", { class: "num" }, c.approved_amount != null ? fmtInr(c.approved_amount) : "—"),
          h("td", null, c.expense_date),
          h("td", null, c.attachment_id ? h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => viewReceipt(c.attachment_id) }, "View Receipt") : "—"),
          h("td", null, statusPill(c.status, c.status_label)),
          h("td", { class: "actions" }, h("div", { class: "action-group" }, acts.length ? acts : "—")),
        );
      })),
    ));
  }

  function openCourseModal() {
    const name = h("input", { class: "input", placeholder: "e.g. AWS Solutions Architect Certification", required: true });
    const prov = h("input", { class: "input", placeholder: "e.g. Udemy / Coursera / AWS" });
    const amt = h("input", { class: "input", type: "number", min: "1", step: "0.01", placeholder: "4000" });
    const purp = h("textarea", { class: "textarea", placeholder: "How this supports your role" });
    const err = h("div", { class: "form-error", hidden: true });
    openModal("Request Prior Course Approval", (close) => {
      const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
        err.hidden = true; btn.disabled = true;
        try {
          const res = await api.requestLearningApproval({ course_name: name.value.trim(), provider: prov.value.trim(), estimated_amount: amt.value, purpose: purp.value.trim() });
          toast("Submitted", `${res.request.request_id} sent for review.`, "ok");
          close(); await load();
        } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
      } }, "Submit Request");
      return {
        body: [
          h("div", { class: "field" }, h("label", null, "Course / Certification Name"), name),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Provider"), prov),
            h("div", { class: "field" }, h("label", null, "Estimated Cost (INR)"), amt),
          ),
          h("div", { class: "field" }, h("label", null, "Professional Purpose"), purp),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
      };
    });
  }

  function openClaimModal(lrn) {
    const amt = h("input", { class: "input", type: "number", min: "1", step: "0.01", value: lrn.approved_amount || lrn.estimated_amount });
    const dt = h("input", { class: "input", type: "date", required: true });
    const inv = h("input", { class: "input", placeholder: "Receipt / Invoice number (optional)" });
    const fileIn = h("input", { class: "input", type: "file", accept: ".pdf,.png,.jpg,.jpeg" });
    const desc = h("textarea", { class: "textarea", placeholder: "Notes for reviewer" });
    const err = h("div", { class: "form-error", hidden: true });
    openModal(`Submit Reimbursement · ${lrn.request_id}`, (close) => {
      const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
        err.hidden = true;
        if (!fileIn.files?.[0]) { err.textContent = "Please attach a PDF, PNG, or JPG receipt (max 5 MB)."; err.hidden = false; return; }
        btn.disabled = true;
        try {
          const up = await api.uploadReceipt(fileIn.files[0]);
          const res = await api.submitReimbursement({
            category: "learning", learning_approval_id: lrn.request_id,
            claimed_amount: amt.value, expense_date: dt.value,
            attachment_id: up.attachment.attachment_id, receipt_number: inv.value.trim(), description: desc.value.trim(),
          });
          toast("Claim submitted", `${res.claim.claim_id} awaiting HR Admin review.`, "ok");
          close(); await load();
        } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
      } }, "Upload Receipt & Submit");
      return {
        body: [
          h("p", { class: "muted", style: "font-size:13px" }, `Approved course: ${lrn.course_name} (cap ₹${lrn.approved_amount || lrn.estimated_amount}).`),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Actual Amount (INR)"), amt),
            h("div", { class: "field" }, h("label", null, "Purchase Date"), dt),
          ),
          h("div", { class: "field" }, h("label", null, "Invoice / Receipt #"), inv),
          h("div", { class: "field" }, h("label", null, "Receipt File (PDF / PNG / JPG, max 5 MB)"), fileIn),
          h("div", { class: "field" }, h("label", null, "Description"), desc),
          err,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
      };
    });
  }

  async function load() {
    try {
      const [bal, reqs] = await Promise.all([
        api.allowanceBalance({ category: "learning" }),
        api.reimbursementRequests({ scope: activeTab }),
      ]);
      renderKpis(bal);
      const isQ = activeTab === "approvals";
      content.replaceChildren(
        h("div", { class: "card card-pad" },
          h("b", { style: "font-size:15px" }, isQ ? "Pending Course Approvals" : "Course Approval Requests"),
          lrnTable(reqs.learning_approvals || [], isQ),
        ),
        h("div", { class: "card card-pad" },
          h("b", { style: "font-size:15px" }, isQ ? "Pending Reimbursement Claims (HR Admin)" : "Reimbursement Claims"),
          clmTable(reqs.reimbursement_claims || [], isQ),
        ),
      );
    } catch (ex) { toast("Couldn’t load allowances", ex.message, "error"); }
  }

  renderTabs();
  await load();
}
