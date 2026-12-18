// My Leaves: real leave balances, status-filtered requests, eligibility-checked Apply modal,
// and policy-aware Withdraw / Cancel flow. No business rules duplicated in JS.
import { api } from "./api.js";
import { app } from "./state.js";
import { fmtDate, h, icon, LEAVE_NAMES, leaveStatusBadge, openModal, STAGE_LABELS, stageBadge, toast } from "./ui.js";

const FILTERS = [
  ["all", "All"],
  ["pending", "Pending"],
  ["approved", "Approved"],
  ["rejected", "Rejected"],
  ["cancelled", "Cancelled"],
];

export async function mount(root) {
  let balances = [];
  let leaveYear = null;
  let pendingOnboarding = false;
  let requests = [];
  let statusFilter = "all";

  const balGrid = h("div", { class: "kpi-grid" });
  const tabs = h("div", { class: "tabs" });
  const tableCard = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  const applyBtn = h("button", {
    class: "btn btn-primary", type: "button",
    onclick: openApplyModal,
    html: icon("plus") + " Apply for Leave",
  });

  const bannerHolder = h("div");
  root.replaceChildren(
    bannerHolder,
    balGrid,
    h("div", { class: "page-toolbar" }, tabs, applyBtn),
    tableCard,
  );

  async function load() {
    try {
      const [balRes, reqRes] = await Promise.all([api.leaveBalances(), api.leaveRequests()]);
      pendingOnboarding = Boolean(balRes.pending_onboarding);
      leaveYear = balRes.leave_year || null;
      balances = balRes.balances || [];
      requests = reqRes.requests || [];
      renderBalances();
      renderTabs();
      renderTable();
    } catch (ex) {
      tableCard.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  function renderBalances() {
    if (pendingOnboarding) {
      bannerHolder.replaceChildren(h("div", { class: "banner-warn" },
        h("span", { html: icon("alert") }),
        h("div", null, h("b", null, "HR onboarding pending"), h("p", null, "Leave balances are unavailable until HR completes your onboarding.")),
      ));
      applyBtn.disabled = true;
    } else {
      bannerHolder.replaceChildren();
      applyBtn.disabled = false;
    }

    const types = ["EL", "CL", "SL"];
    balGrid.replaceChildren(...types.map((lt) => {
      const b = balances.find((x) => x.leave_type === lt);
      if (!b) {
        return h("div", { class: "kpi" },
          h("div", { class: "kpi-top" }, h("span", null, LEAVE_NAMES[lt]), h("span", { html: icon("calendar") })),
          h("div", { class: "kpi-val", style: "font-size:17px;color:var(--muted)" }, pendingOnboarding ? "Pending onboarding" : "Not configured"),
          h("div", { class: "kpi-sub" }, pendingOnboarding ? "Awaiting HR setup" : `No ${lt} balance record`),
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
    if (r.status === "approved" && r.approval_stage !== "cancellation_pending_manager") return true;
    return false;
  }

  function renderTable() {
    const shown = statusFilter === "all" ? requests : requests.filter((r) => r.status === statusFilter);
    if (!shown.length) {
      tableCard.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("calendar") }),
        h("p", null, requests.length ? "No leave requests match this status filter." : "No leave requests submitted yet."),
      ));
      return;
    }

    tableCard.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Request ID", "Leave Type", "Dates", "Working Days", "Status", "Approval Stage", "Remarks", "Actions"].map((c) => h("th", null, c)))),
      h("tbody", null, shown.map((r) => {
        const remark = [
          r.manager_remarks ? `Mgr: ${r.manager_remarks}` : "",
          r.hr_remarks ? `HR: ${r.hr_remarks}` : "",
        ].filter(Boolean).join(" | ") || (r.reason ? `Reason: ${r.reason}` : "—");
        return h("tr", null,
          h("td", null, h("b", null, r.request_id)),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, `${r.working_days}`),
          h("td", null, leaveStatusBadge(r.status, r.approval_stage)),
          h("td", null, stageBadge(r.approval_stage)),
          h("td", { style: "max-width:240px" }, remark),
          h("td", null, canCancel(r)
            ? h("button", {
                class: "btn btn-ghost btn-sm", type: "button",
                onclick: () => openCancelModal(r),
              }, r.status === "pending" ? "Withdraw" : "Request Cancel")
            : h("span", { class: "muted" }, "—")),
        );
      })),
    )));
  }

  function openApplyModal() {
    let confirmationId = null;
    let previewData = null;

    const ltype = h("select", { class: "select" }, [
      ["EL", "Earned Leave (EL)"],
      ["CL", "Casual Leave (CL)"],
      ["SL", "Sick Leave (SL)"],
      ["LWP", "Leave Without Pay (LWP)"],
    ].map(([v, t]) => h("option", { value: v }, t)));
    const start = h("input", { class: "input", type: "date", required: true });
    const end = h("input", { class: "input", type: "date", required: true });
    const halfDay = h("input", { type: "checkbox" });
    const halfRow = h("label", { style: "display:flex;align-items:center;gap:8px;font-size:13.5px" }, halfDay, "Half day (0.5 working day — single day only)");
    const reason = h("textarea", { class: "textarea", placeholder: "Brief reason (required for urgent same-day CL)" });
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const previewBox = h("div", { class: "confirm-card", hidden: true });

    const syncHalf = () => {
      const same = Boolean(start.value && (!end.value || end.value === start.value));
      halfDay.disabled = !same;
      if (!same) halfDay.checked = false;
      confirmationId = null; previewData = null; previewBox.hidden = true;
      confirmBtn.hidden = true; previewBtn.hidden = false;
    };
    [ltype, reason].forEach((el) => el.addEventListener("input", syncHalf));
    [start, end, halfDay].forEach((el) => el.addEventListener("change", syncHalf));

    let previewBtn; let confirmBtn;
    openModal("Apply for Leave", (close) => {
      previewBtn = h("button", {
        class: "btn btn-secondary", type: "button",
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
                h("div", null, h("span", null, "Required Approvers"), h("b", null, (p.required_approvers || []).join(" + ").toUpperCase())),
                p.available_balance_before != null
                  ? h("div", null, h("span", null, "Balance Before"), h("b", null, `${p.available_balance_before} days`))
                  : null,
                p.projected_available_balance != null
                  ? h("div", null, h("span", null, "Projected After Reserve"), h("b", null, `${p.projected_available_balance} days`))
                  : null,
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
        class: "btn btn-primary", type: "button", hidden: true,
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
          class: "btn btn-danger", type: "button",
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
                out.cancelled ? `${req.request_id} withdrawn and reservation released.` : `${req.request_id} awaiting manager approval before balance restoration.`,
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

  const onNotif = () => load();
  document.addEventListener("ihr:notifications", onNotif);
  await load();
  return () => document.removeEventListener("ihr:notifications", onNotif);
}
