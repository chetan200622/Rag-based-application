// My Leaves (Employee / Manager / Dept HR) + Record My Leave (HR Admin).
import { api } from "./api.js";
import { app } from "./state.js";
import {
  fmtDate,
  h,
  icon,
  LEAVE_NAMES,
  leaveStatusBadge,
  openModal,
  renderApprovalProgress,
  STAGE_LABELS,
  stageBadge,
  toast,
} from "./ui.js";

const FILTERS = [
  ["all", "All"],
  ["pending", "Pending"],
  ["approved", "Approved"],
  ["rejected", "Rejected"],
  ["cancelled", "Cancelled"],
];

export async function mount(root, params) {
  const isAdmin = app.isHrAdmin();
  let focusReqId = params?.get("request") || null;
  let balances = [];
  let requests = [];
  let statusFilter = "all";

  const balGrid = h("div", { class: "kpi-grid" });
  const tabs = h("div", { class: "tabs" });
  const tableCard = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  const applyBtn = h("button", {
    class: "btn btn-primary",
    type: "button",
    onclick: () => (isAdmin ? openAdminRecordModal() : openApplyModal()),
    html: `${icon("plus")} ${isAdmin ? "Record My Leave" : "Apply for Leave"}`,
  });

  const bannerHolder = h("div");
  const compOffCard = h("div", { class: "card card-pad", style: "margin-top:18px" });
  root.replaceChildren(
    bannerHolder,
    balGrid,
    h("div", { class: "page-toolbar" }, tabs, applyBtn),
    tableCard,
    compOffCard,
  );

  function renderBalances() {
    const blockedReqs = requests.filter((r) => r.is_blocked);
    if (blockedReqs.length) {
      bannerHolder.replaceChildren(h("div", { class: "banner-warn", role: "alert" },
        h("span", { html: icon("alert") }),
        h("div", null,
          h("b", null, "Approval workflow blocked on pending request"),
          h("p", null, blockedReqs[0].blocked_reason || "Assigned reviewer is currently inactive. Contact HR Admin."),
        ),
      ));
    } else if (isAdmin) {
      bannerHolder.replaceChildren(h("div", { class: "card card-pad", style: "margin-bottom:14px;background:#faf8f5" },
        h("b", { style: "font-size:14px" }, "HR Admin Direct Leave Recording"),
        h("p", { class: "muted", style: "font-size:13px;margin-top:2px" },
          "As the highest authority, your own leaves are recorded directly with policy and balance validation rather than creating a self-approval request.",
        ),
      ));
    } else {
      bannerHolder.replaceChildren();
    }

    const types = ["EL", "CL", "SL"];
    balGrid.replaceChildren(...types.map((lt) => {
      const b = balances.find((x) => x.leave_type === lt);
      if (!b) {
        return h("div", { class: "kpi" },
          h("div", { class: "kpi-top" }, h("span", null, LEAVE_NAMES[lt]), h("span", { html: icon("calendar") })),
          h("div", { class: "kpi-val", style: "font-size:17px;color:var(--muted)" }, "Not configured"),
          h("div", { class: "kpi-sub" }, `No ${lt} balance record`),
        );
      }
      return h("div", { class: "kpi" },
        h("div", { class: "kpi-top" }, h("span", null, `${LEAVE_NAMES[lt]} (${b.leave_year})`), h("span", { html: icon("calendar") })),
        h("div", { class: "kpi-val" }, `${b.available_days}d`),
        h("div", { class: "kpi-sub" }, `Remaining ${b.remaining_days}d · Reserved ${b.reserved_days}d`
          + (b.used_days != null ? ` · Used ${b.used_days}d` : "")),
      );
    }));
  }

  function renderTabs() {
    tabs.replaceChildren(...FILTERS.map(([k, lbl]) => {
      const count = k === "all" ? requests.length : requests.filter((r) => r.status === k).length;
      return h("button", {
        type: "button",
        class: statusFilter === k ? "active" : "",
        onclick: () => { statusFilter = k; renderTabs(); renderTable(); },
      }, `${lbl} (${count})`);
    }));
  }

  function canCancel(r) {
    if (r.status === "pending") return true;
    if (r.status === "approved" && !(r.approval_stage || "").startsWith("cancellation_pending")) return true;
    return false;
  }

  function openDetailsModal(r) {
    openModal(`Leave Request · ${r.request_id}`, (close) => ({
      body: h("div", { style: "display:flex;flex-direction:column;gap:14px" },
        r.is_blocked ? h("div", { class: "warn-box danger" },
          h("b", null, "Approval Workflow Blocked"),
          h("p", null, r.blocked_reason || "Assigned reviewer is suspended or inactive."),
        ) : null,
        h("div", { class: "kv-grid" },
          h("div", null, h("span", { class: "muted" }, "Leave Type"), h("b", null, LEAVE_NAMES[r.leave_type] || r.leave_type)),
          h("div", null, h("span", { class: "muted" }, "Dates"), h("b", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`)),
          h("div", null, h("span", { class: "muted" }, "Working Days"), h("b", null, String(r.working_days))),
          h("div", null, h("span", { class: "muted" }, "Status"), leaveStatusBadge(r.status, r.approval_stage, r.is_blocked)),
          h("div", null, h("span", { class: "muted" }, "Current Reviewer"), h("b", null, r.current_reviewer_name || "Completed")),
          h("div", null, h("span", { class: "muted" }, "Reason"), h("b", null, r.reason || "—")),
        ),
        h("div", null,
          h("h4", { style: "font-size:13.5px;margin-bottom:8px" }, "Approval Stage Progress"),
          renderApprovalProgress(r),
        ),
      ),
      foot: [h("button", { class: "btn btn-primary", type: "button", onclick: close }, "Close")],
    }));
  }

  function renderTable() {
    const shown = statusFilter === "all" ? requests : requests.filter((r) => r.status === statusFilter);
    if (!shown.length) {
      tableCard.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("calendar") }),
        h("p", null, requests.length ? "No leave requests match this status filter." : "No leave records yet."),
      ));
      return;
    }

    tableCard.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Request ID", "Leave Type", "Dates", "Days", "Status", "Stage", "Reviewer / Notes", "Actions"].map((c) => h("th", null, c)))),
      h("tbody", null, shown.map((r) => {
        const remark = [
          r.manager_remarks ? `Mgr: ${r.manager_remarks}` : "",
          r.hr_remarks ? `Dept HR: ${r.hr_remarks}` : "",
          r.admin_remarks ? `Admin: ${r.admin_remarks}` : "",
        ].filter(Boolean).join(" | ") || (r.current_reviewer_name ? `With: ${r.current_reviewer_name}` : (r.reason || "—"));
        const isHi = focusReqId && r.request_id === focusReqId;
        return h("tr", { class: isHi ? "row-highlight" : "", id: `req-${r.request_id}` },
          h("td", null, h("button", {
            class: "btn btn-ghost btn-sm",
            type: "button",
            style: "padding:2px 6px;font-weight:700",
            onclick: () => openDetailsModal(r),
          }, r.request_id)),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, String(r.working_days)),
          h("td", null, leaveStatusBadge(r.status, r.approval_stage, r.is_blocked)),
          h("td", null, stageBadge(r.approval_stage)),
          h("td", { style: "max-width:240px;font-size:13px" }, r.is_blocked ? (r.blocked_reason || "Blocked") : remark),
          h("td", null, h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
            h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => openDetailsModal(r) }, "Details"),
            canCancel(r)
              ? h("button", {
                  class: "btn btn-ghost btn-sm",
                  type: "button",
                  onclick: () => openCancelModal(r),
                }, r.status === "pending" ? "Withdraw" : (isAdmin ? "Cancel Leave" : "Request Cancel"))
              : null,
          )),
        );
      })),
    )));

    if (focusReqId) {
      const target = requests.find((r) => r.request_id === focusReqId);
      const idToShow = focusReqId;
      focusReqId = null;
      if (target) {
        document.getElementById(`req-${idToShow}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
        openDetailsModal(target);
      } else {
        toast("Request not found", `${idToShow} is unavailable or out of scope.`, "info");
      }
    }
  }

  function openAdminRecordModal() {
    let confirmationId = null;
    let previewData = null;

    const ltype = h("select", { class: "select" }, [
      ["EL", "Earned Leave (EL)"],
      ["CL", "Casual Leave (CL)"],
      ["SL", "Sick Leave (SL)"],
      ["CO", "Compensatory Off (CO)"],
      ["LWP", "Leave Without Pay (LWP)"],
    ].map(([v, t]) => h("option", { value: v }, t)));
    const start = h("input", { class: "input", type: "date", required: true });
    const end = h("input", { class: "input", type: "date", required: true });
    const halfDay = h("input", { type: "checkbox" });
    const halfRow = h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, halfDay, "Half day (0.5 working day — single day only)");
    const reason = h("textarea", { class: "textarea", placeholder: "Reason or note for leave record" });
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const previewBox = h("div", { class: "confirm-card", hidden: true });

    let previewBtn; let confirmBtn;
    const syncHalf = () => {
      const same = Boolean(start.value && (!end.value || end.value === start.value));
      halfDay.disabled = !same;
      if (!same) halfDay.checked = false;
      confirmationId = null; previewData = null; previewBox.hidden = true;
      if (confirmBtn && previewBtn) { confirmBtn.hidden = true; previewBtn.hidden = false; }
    };
    [ltype, reason].forEach((el) => el.addEventListener("input", syncHalf));
    [start, end, halfDay].forEach((el) => el.addEventListener("change", syncHalf));

    openModal("Record My Leave (HR Admin)", (close) => {
      previewBtn = h("button", {
        class: "btn btn-secondary",
        type: "button",
        onclick: async () => {
          errBox.hidden = true;
          if (!start.value) { errBox.textContent = "Please select a start date."; errBox.hidden = false; return; }
          const endVal = end.value || start.value;
          previewBtn.disabled = true;
          try {
            const payload = {
              leave_type: ltype.value,
              start_date: start.value,
              end_date: endVal,
              reason: reason.value.trim(),
              confirmed: false,
            };
            if (halfDay.checked && start.value === endVal) payload.working_days = 0.5;
            const res = await api.adminRecordLeave(payload);
            confirmationId = res.confirmation_id;
            previewData = res.preview;
            const p = res.preview;
            previewBox.replaceChildren(
              h("div", { class: "confirm-card-head" }, h("b", null, "Validation Passed — Ready to Record")),
              h("div", { class: "confirm-grid" },
                h("div", null, h("span", null, "Leave Type"), h("b", null, p.leave_type)),
                h("div", null, h("span", null, "Dates"), h("b", null, `${p.start_date} to ${p.end_date}`)),
                h("div", null, h("span", null, "Working Days"), h("b", null, String(p.working_days))),
                h("div", null, h("span", null, "Mode"), h("b", null, "Direct Record (No Self-Approval)")),
                p.available_balance_before != null ? h("div", null, h("span", null, "Balance Before"), h("b", null, `${p.available_balance_before} days`)) : null,
                p.projected_available_balance != null ? h("div", null, h("span", null, "Balance After"), h("b", null, `${p.projected_available_balance} days`)) : null,
              ),
            );
            previewBox.hidden = false;
            previewBtn.hidden = true;
            confirmBtn.hidden = false;
          } catch (ex) {
            errBox.textContent = ex.message;
            errBox.hidden = false;
          } finally {
            previewBtn.disabled = false;
          }
        },
      }, "Validate & Preview");

      confirmBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        hidden: true,
        onclick: async () => {
          if (!confirmationId || !previewData) return;
          errBox.hidden = true;
          confirmBtn.disabled = true;
          try {
            const sub = await api.adminRecordLeave({
              leave_type: previewData.leave_type,
              start_date: previewData.start_date,
              end_date: previewData.end_date,
              working_days: previewData.working_days,
              reason: previewData.reason || "",
              confirmed: true,
              confirmation_id: confirmationId,
            });
            toast("Leave recorded", `Recorded ${sub.request.request_id} directly.`, "ok");
            close();
            await load();
          } catch (ex) {
            errBox.textContent = ex.message;
            errBox.hidden = false;
            confirmBtn.disabled = false;
          }
        },
      }, "Confirm & Record Leave");

      return {
        body: [
          h("div", { class: "field" }, h("label", null, "Leave type"), ltype),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Start date"), start),
            h("div", { class: "field" }, h("label", null, "End date"), end),
          ),
          halfRow,
          h("div", { class: "field" }, h("label", null, "Reason"), reason),
          previewBox,
          errBox,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), previewBtn, confirmBtn],
      };
    });
  }

  function openApplyModal() {
    let confirmationId = null;
    let previewData = null;

    const ltype = h("select", { class: "select" }, [
      ["EL", "Earned Leave (EL)"],
      ["CL", "Casual Leave (CL)"],
      ["SL", "Sick Leave (SL)"],
      ["CO", "Compensatory Off (CO)"],
      ["LWP", "Leave Without Pay (LWP)"],
    ].map(([v, t]) => h("option", { value: v }, t)));
    const start = h("input", { class: "input", type: "date", required: true });
    const end = h("input", { class: "input", type: "date", required: true });
    const halfDay = h("input", { type: "checkbox" });
    const halfRow = h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, halfDay, "Half day (0.5 working day — single day only)");
    const reason = h("textarea", { class: "textarea", placeholder: "Brief reason (required for urgent same-day CL)" });
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const previewBox = h("div", { class: "confirm-card", hidden: true });

    let previewBtn; let confirmBtn;
    const syncHalf = () => {
      const same = Boolean(start.value && (!end.value || end.value === start.value));
      halfDay.disabled = !same;
      if (!same) halfDay.checked = false;
      confirmationId = null; previewData = null; previewBox.hidden = true;
      if (confirmBtn && previewBtn) { confirmBtn.hidden = true; previewBtn.hidden = false; }
    };
    [ltype, reason].forEach((el) => el.addEventListener("input", syncHalf));
    [start, end, halfDay].forEach((el) => el.addEventListener("change", syncHalf));

    openModal("Apply for Leave", (close) => {
      previewBtn = h("button", {
        class: "btn btn-secondary",
        type: "button",
        onclick: async () => {
          errBox.hidden = true;
          if (!start.value) { errBox.textContent = "Please select a start date."; errBox.hidden = false; return; }
          const endVal = end.value || start.value;
          previewBtn.disabled = true;
          try {
            const payload = {
              leave_type: ltype.value,
              start_date: start.value,
              end_date: endVal,
              reason: reason.value.trim(),
              confirmed: false,
            };
            if (halfDay.checked && start.value === endVal) payload.working_days = 0.5;
            const res = await api.submitLeave(payload);
            confirmationId = res.confirmation_id;
            previewData = res.preview;
            const p = res.preview;
            previewBox.replaceChildren(
              h("div", { class: "confirm-card-head" }, h("b", null, "Eligibility Passed — Review Before Confirming")),
              h("div", { class: "confirm-grid" },
                h("div", null, h("span", null, "Leave Type"), h("b", null, p.leave_type)),
                h("div", null, h("span", null, "Dates"), h("b", null, `${p.start_date} to ${p.end_date}`)),
                h("div", null, h("span", null, "Calculated Working Days"), h("b", null, String(p.working_days))),
                h("div", null, h("span", null, "Approval Route"), h("b", null, (p.required_approvers || []).map((a) => a.replace(/_/g, " ").toUpperCase()).join(" → ") || "Assigned Reviewer")),
                p.available_balance_before != null ? h("div", null, h("span", null, "Balance Before"), h("b", null, `${p.available_balance_before} days`)) : null,
                p.projected_available_balance != null ? h("div", null, h("span", null, "Projected After Reserve"), h("b", null, `${p.projected_available_balance} days`)) : null,
              ),
            );
            previewBox.hidden = false;
            previewBtn.hidden = true;
            confirmBtn.hidden = false;
          } catch (ex) {
            errBox.textContent = ex.message;
            errBox.hidden = false;
          } finally {
            previewBtn.disabled = false;
          }
        },
      }, "Check Eligibility & Preview");

      confirmBtn = h("button", {
        class: "btn btn-primary",
        type: "button",
        hidden: true,
        onclick: async () => {
          if (!confirmationId || !previewData) return;
          errBox.hidden = true;
          confirmBtn.disabled = true;
          try {
            const sub = await api.submitLeave({
              leave_type: previewData.leave_type,
              start_date: previewData.start_date,
              end_date: previewData.end_date,
              working_days: previewData.working_days,
              reason: previewData.reason || "",
              confirmed: true,
              confirmation_id: confirmationId,
            });
            toast("Leave submitted", `Created request ${sub.request.request_id} (${STAGE_LABELS[sub.request.approval_stage] || sub.request.status}).`, "ok");
            close();
            app.refreshNotifications();
            await load();
          } catch (ex) {
            errBox.textContent = ex.message;
            errBox.hidden = false;
            confirmBtn.disabled = false;
          }
        },
      }, "Confirm & Submit");

      return {
        body: [
          h("div", { class: "field" }, h("label", null, "Leave type"), ltype),
          h("div", { class: "row2" },
            h("div", { class: "field" }, h("label", null, "Start date"), start),
            h("div", { class: "field" }, h("label", null, "End date"), end),
          ),
          halfRow,
          h("div", { class: "field" }, h("label", null, "Reason"), reason),
          previewBox,
          errBox,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), previewBtn, confirmBtn],
      };
    });
  }

  async function openCancelModal(req) {
    try {
      const prep = await api.previewCancel({ request_id: req.request_id, reason: "" });
      const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
      openModal(`Cancel ${req.request_id}`, (close) => {
        const confirmBtn = h("button", {
          class: "btn btn-danger",
          type: "button",
          onclick: async () => {
            errBox.hidden = true;
            confirmBtn.disabled = true;
            try {
              const out = await api.cancelLeave(req.request_id, {
                confirmed: true,
                confirmation_id: prep.confirmation_id,
                expected_mode: prep.preview.expected_mode,
                reason: "",
              });
              toast(
                out.cancelled ? "Leave cancelled" : "Cancellation requested",
                out.cancelled ? `${req.request_id} cancelled and balance restored.` : `${req.request_id} awaiting reviewer approval.`,
                "ok",
              );
              close();
              app.refreshNotifications();
              await load();
            } catch (ex) {
              errBox.textContent = ex.message;
              errBox.hidden = false;
              confirmBtn.disabled = false;
            }
          },
        }, "Confirm Cancellation");
        return {
          body: [
            h("div", { class: "confirm-card" },
              h("div", { class: "md", html: window.DOMPurify.sanitize(window.marked.parse(prep.preview_text || "")) }),
            ),
            errBox,
          ],
          foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Keep Request"), confirmBtn],
        };
      });
    } catch (ex) {
      toast("Cannot cancel request", ex.message, "error");
    }
  }

  async function renderCompOff() {
    const isReviewer = ["manager", "dept_hr", "hr_admin"].includes(app.user?.role);
    try {
      const [coBal, myClaims, apprClaims] = await Promise.all([
        api.compOffBalance(),
        api.compOffClaims({ scope: "mine" }),
        isReviewer ? api.compOffClaims({ scope: "approvals" }) : Promise.resolve({ claims: [] }),
      ]);
      const credits = (coBal.credits || []).filter((c) => !c.expired && c.available_days > 0);
      const expText = credits.length
        ? credits.map((c) => `${c.available_days}d until ${c.expires_at}`).join(" · ")
        : "No active Comp-off credits";

      const openClaimModal = () => {
        const wd = h("input", { class: "input", type: "date", required: true });
        const hrs = h("input", { class: "input", type: "number", min: "0.5", max: "24", step: "0.5", value: "8" });
        const aref = h("input", { class: "input", placeholder: "e.g. HWA-27001" });
        const rsn = h("textarea", { class: "textarea", placeholder: "Holiday/weekend work description" });
        const err = h("div", { class: "form-error", hidden: true });
        openModal("Submit Comp-Off Claim", (close) => {
          const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
            err.hidden = true; btn.disabled = true;
            try {
              const res = await api.submitCompOffClaim({
                work_date: wd.value, hours_worked: Number(hrs.value),
                authorization_ref: aref.value.trim(), reason: rsn.value.trim(),
              });
              toast("Comp-off claim submitted", `${res.claim.claim_id} (${res.claim.calculated_entitlement}d).`, "ok");
              close(); await renderCompOff();
            } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
          } }, "Submit Claim");
          return {
            body: [
              h("div", { class: "row2" },
                h("div", { class: "field" }, h("label", null, "Holiday/weekend date"), wd),
                h("div", { class: "field" }, h("label", null, "Hours worked (4h=0.5d, 8h=1d)"), hrs),
              ),
              h("div", { class: "field" }, h("label", null, "Prior Authorization Ref"), aref),
              h("div", { class: "field" }, h("label", null, "Work description / proof"), rsn),
              err,
            ],
            foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
          };
        });
      };

      const openAuthModal = () => {
        const empRef = h("input", { class: "input", placeholder: "Employee ID, email, or name" });
        const wd = h("input", { class: "input", type: "date", required: true });
        const rsn = h("textarea", { class: "textarea", placeholder: "Reason for weekend/holiday work" });
        const err = h("div", { class: "form-error", hidden: true });
        openModal("Authorize Holiday / Weekend Work", (close) => {
          const btn = h("button", { class: "btn btn-primary", type: "button", onclick: async () => {
            err.hidden = true; btn.disabled = true;
            try {
              const res = await api.authorizeHolidayWork({
                employee: empRef.value.trim(), work_date: wd.value, reason: rsn.value.trim(),
              });
              toast("Authorized", `Ref ${res.authorization.auth_id} created.`, "ok");
              close(); await renderCompOff();
            } catch (ex) { err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
          } }, "Authorize Work");
          return {
            body: [
              h("div", { class: "field" }, h("label", null, "Employee"), empRef),
              h("div", { class: "field" }, h("label", null, "Holiday/weekend date"), wd),
              h("div", { class: "field" }, h("label", null, "Reason"), rsn),
              err,
            ],
            foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), btn],
          };
        });
      };

      const coBadge = (st) => {
        const cls = { approved: "badge-approved", pending: "badge-pending", rejected: "badge-rejected", cancelled: "badge-cancelled", expired: "badge-expired" }[st] || "badge-cancelled";
        const lbl = st ? st.charAt(0).toUpperCase() + st.slice(1) : "Pending";
        return h("span", { class: `badge ${cls}` }, lbl);
      };

      const coKpis = h("div", { class: "kpi-grid", style: "margin-top:12px" },
        h("div", { class: "kpi" }, h("div", { class: "kpi-top" }, h("span", null, "Available")), h("div", { class: "kpi-val" }, `${coBal.available_days}d`), h("div", { class: "kpi-sub" }, credits.length ? `Next expiry ${credits[0].expires_at}` : "No active credits")),
        h("div", { class: "kpi" }, h("div", { class: "kpi-top" }, h("span", null, "Reserved")), h("div", { class: "kpi-val" }, `${coBal.reserved_days}d`), h("div", { class: "kpi-sub" }, "Pending CO leaves")),
        h("div", { class: "kpi" }, h("div", { class: "kpi-top" }, h("span", null, "Utilized")), h("div", { class: "kpi-val" }, `${coBal.used_days}d`), h("div", { class: "kpi-sub" }, "Approved CO leaves")),
        h("div", { class: "kpi" }, h("div", { class: "kpi-top" }, h("span", null, "Expired")), h("div", { class: "kpi-val" }, `${coBal.expired_days}d`), h("div", { class: "kpi-sub" }, "60-day validity")),
      );

      const claimRows = (list, isQueue) => list.length
        ? h("div", { class: "table-wrap", style: "margin-top:10px" }, h("table", { class: "tbl" },
            h("thead", null, h("tr", null,
              h("th", null, "Claim ID"), isQueue ? h("th", null, "Employee") : null,
              h("th", null, "Work Date"), h("th", null, "Auth Ref"), h("th", { class: "num" }, "Hours"),
              h("th", { class: "num" }, "Days"), h("th", null, "Status"), h("th", null, "Actions"),
            )),
            h("tbody", null, ...list.map((c) => h("tr", null,
              h("td", null, h("b", null, c.claim_id)),
              isQueue ? h("td", null, c.employee_name || c.employee_id) : null,
              h("td", null, c.work_date), h("td", null, c.authorization_ref),
              h("td", { class: "num" }, `${c.hours_worked}h`), h("td", { class: "num" }, `${c.calculated_entitlement}d`),
              h("td", null, coBadge(c.status)),
              h("td", { class: "actions" }, h("div", { class: "action-group" },
                isQueue && c.status === "pending"
                  ? [
                      h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: async () => {
                        try { await api.approveCompOffClaim(c.claim_id, {}); toast("Approved", `${c.claim_id} credited.`, "ok"); await renderCompOff(); }
                        catch (ex) { toast("Failed", ex.message, "error"); }
                      } }, "Approve"),
                      h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
                        const rsn = prompt(`Reason for rejecting ${c.claim_id}:`);
                        if (!rsn?.trim()) return;
                        try { await api.rejectCompOffClaim(c.claim_id, { reason: rsn.trim() }); toast("Rejected", c.claim_id, "ok"); await renderCompOff(); }
                        catch (ex) { toast("Failed", ex.message, "error"); }
                      } }, "Reject"),
                    ]
                  : (!isQueue && c.status === "pending"
                      ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: async () => {
                          try { await api.cancelCompOffClaim(c.claim_id, {}); toast("Withdrawn", c.claim_id, "ok"); await renderCompOff(); }
                          catch (ex) { toast("Failed", ex.message, "error"); }
                        } }, "Withdraw")
                      : "—"),
              )),
            )))))
        : h("p", { class: "muted", style: "font-size:13px;margin-top:8px" }, isQueue ? "No Comp-off claims awaiting your approval." : "No Comp-off claims submitted yet.");

      const creditTable = (coBal.credits || []).length
        ? h("div", { style: "margin-top:16px" },
            h("b", { style: "font-size:14px" }, "Earned Comp-Off Credits"),
            h("div", { class: "table-wrap", style: "margin-top:8px" }, h("table", { class: "tbl" },
              h("thead", null, h("tr", null,
                h("th", null, "Source Claim"), h("th", { class: "num" }, "Credited"),
                h("th", { class: "num" }, "Available"), h("th", { class: "num" }, "Reserved"),
                h("th", null, "Expires On"), h("th", null, "Status"),
              )),
              h("tbody", null, ...(coBal.credits || []).map((cr) => h("tr", null,
                h("td", null, h("b", null, cr.source_claim_id)),
                h("td", { class: "num" }, `${cr.credited_days}d`),
                h("td", { class: "num" }, `${cr.available_days}d`),
                h("td", { class: "num" }, `${cr.reserved_days}d`),
                h("td", null, cr.expires_at),
                h("td", null, coBadge(cr.expired ? "expired" : (cr.available_days > 0 ? "approved" : "cancelled"))),
              ))),
            )),
          )
        : null;

      compOffCard.replaceChildren(
        h("div", { style: "display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap" },
          h("div", null,
            h("b", { style: "font-size:15px" }, "Compensatory Off (HR-03 §3.6)"),
            h("div", { class: "muted", style: "font-size:12.5px;margin-top:2px" }, expText),
          ),
          h("div", { style: "display:flex;gap:8px;flex-wrap:wrap" },
            isReviewer ? h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: openAuthModal }, "Authorize Holiday Work") : null,
            h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: openClaimModal }, "Submit Comp-Off Claim"),
          ),
        ),
        coKpis,
        h("div", { style: "margin-top:16px" }, h("b", { style: "font-size:14px" }, "My Comp-Off Claims"), claimRows(myClaims.claims || [], false)),
        creditTable,
        isReviewer && (apprClaims.claims || []).length
          ? h("div", { style: "margin-top:16px" },
              h("b", { style: "font-size:14px" }, "Pending Comp-Off Approvals"),
              claimRows(apprClaims.claims, true),
            )
          : null,
      );
    } catch (ex) {
      compOffCard.replaceChildren(h("div", { class: "muted", style: "font-size:13px" }, `Comp-off unavailable: ${ex.message}`));
    }
  }

  async function load() {
    try {
      const [balRes, reqRes] = await Promise.all([api.leaveBalances(), api.leaveRequests()]);
      balances = balRes.balances || [];
      requests = reqRes.requests || [];
      if (focusReqId) {
        const match = requests.find((r) => r.request_id === focusReqId);
        if (match && statusFilter !== "all" && match.status !== statusFilter) statusFilter = "all";
      }
      renderBalances();
      renderTabs();
      renderTable();
      await renderCompOff();
    } catch (ex) {
      tableCard.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  const onNotif = () => load();
  document.addEventListener("ihr:notifications", onNotif);
  await load();
  return () => document.removeEventListener("ihr:notifications", onNotif);
}
