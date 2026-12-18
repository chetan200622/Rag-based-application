// Manager & HR Team & Approvals page: direct reports + authorized leave approvals/rejections.
import { api } from "./api.js";
import { app } from "./state.js";
import { avatar, cap, fmtDate, h, icon, leaveStatusBadge, openModal, STAGE_LABELS, stageBadge, toast } from "./ui.js";

export async function mount(root) {
  const me = app.user;
  const isHr = me.role === "hr";
  let tab = "pending";
  let members = [];
  let requests = [];

  const tabs = h("div", { class: "tabs" });
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(h("div", { class: "page-toolbar" }, tabs), card);

  function actionable(r) {
    if (r.employee_id === me.employee_id) return false;
    if (r.status === "pending" && r.approval_stage === "pending_manager") {
      return me.role === "manager" || (isHr && !r.manager_id);
    }
    if (r.status === "pending" && r.approval_stage === "pending_hr") {
      return isHr;
    }
    if (r.status === "approved" && r.approval_stage === "cancellation_pending_manager") {
      return me.role === "manager" || isHr;
    }
    return false;
  }

  function renderTabs() {
    const actionCount = requests.filter(actionable).length;
    tabs.replaceChildren(
      h("button", { type: "button", class: tab === "pending" ? "active" : "", onclick: () => { tab = "pending"; renderTabs(); renderBody(); } }, `Needs Review (${actionCount})`),
      h("button", { type: "button", class: tab === "all" ? "active" : "", onclick: () => { tab = "all"; renderTabs(); renderBody(); } }, `All Leave Requests (${requests.length})`),
      h("button", { type: "button", class: tab === "team" ? "active" : "", onclick: () => { tab = "team"; renderTabs(); renderBody(); } }, `${isHr ? "Active Directory" : "Direct Reports"} (${members.length})`),
    );
  }

  function renderRequestsTable(list) {
    if (!list.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("calendar") }),
        h("p", null, tab === "pending" ? "No leave requests currently require your review." : "No leave requests found."),
      ));
      return;
    }
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Request ID", "Employee", "Leave Type", "Dates", "Working Days", "Reason", "Status", "Stage", "Decision"].map((c) => h("th", null, c)))),
      h("tbody", null, list.map((r) => {
        const canAct = actionable(r);
        return h("tr", null,
          h("td", null, h("b", null, r.request_id)),
          h("td", null, h("b", null, r.employee_name || r.employee_id), h("div", { class: "muted", style: "font-size:12px" }, r.employee_id)),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, `${r.working_days}`),
          h("td", { style: "max-width:200px" }, r.reason || "—"),
          h("td", null, leaveStatusBadge(r.status, r.approval_stage)),
          h("td", null, stageBadge(r.approval_stage)),
          h("td", null, canAct
            ? h("div", { style: "display:flex;gap:6px" },
                h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => openDecisionModal(r, "approve_leave") }, "Approve"),
                h("button", { class: "btn btn-danger btn-sm", type: "button", onclick: () => openDecisionModal(r, "reject_leave") }, "Reject"),
              )
            : h("span", { class: "muted" }, r.status === "pending" && r.approval_stage === "pending_hr" ? "Awaiting HR" : "—")),
        );
      })),
    )));
  }

  function renderTeamTable() {
    if (!members.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("users") }),
        h("p", null, "No direct reports assigned to you."),
      ));
      return;
    }
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Employee", "Department", "Designation", "Office", "Status", "Probation"].map((c) => h("th", null, c)))),
      h("tbody", null, members.map((m) => h("tr", null,
        h("td", null, h("div", { style: "display:flex;align-items:center;gap:10px" },
          avatar(m.name, 34),
          h("div", null, h("b", null, m.name), h("div", { class: "muted", style: "font-size:12px" }, m.employee_id)),
        )),
        h("td", null, m.department),
        h("td", null, m.designation || "—"),
        h("td", null, m.office || "—"),
        h("td", null, cap((m.employment_status || "").replace(/_/g, " "))),
        h("td", null, cap((m.probation_status || "").replace(/_/g, " "))),
      ))),
    )));
  }

  function renderBody() {
    if (tab === "team") renderTeamTable();
    else if (tab === "pending") renderRequestsTable(requests.filter(actionable));
    else renderRequestsTable(requests);
  }

  async function openDecisionModal(req, action) {
    const isApprove = action === "approve_leave";
    const reasonInput = h("textarea", {
      class: "textarea",
      placeholder: isApprove ? "Optional approval note" : "Required reason (e.g. team coverage unavailable)",
      required: !isApprove,
    });
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const previewBox = h("div", { class: "confirm-card" });

    // For approve, fetch preview immediately; for reject, collect reason first or refresh preview
    if (isApprove) {
      try {
        const prep = await api.previewDecision({ request_id: req.request_id, action: "approve_leave", remarks: "" });
        previewBox.innerHTML = `<div class="md">${window.DOMPurify.sanitize(window.marked.parse(prep.preview_text || ""))}</div>`;
        openModal(`Approve ${req.request_id}`, (close) => {
          const okBtn = h("button", {
            class: "btn btn-primary", type: "button",
            onclick: async () => {
              errBox.hidden = true;
              okBtn.disabled = true;
              try {
                // Re-prepare with remarks if user entered a note, otherwise reuse existing confirmation_id
                let cid = prep.confirmation_id;
                let stage = prep.preview.expected_stage;
                const note = reasonInput.value.trim();
                if (note) {
                  const p2 = await api.previewDecision({ request_id: req.request_id, action: "approve_leave", remarks: note });
                  cid = p2.confirmation_id;
                  stage = p2.preview.expected_stage;
                }
                const out = await api.approveLeave(req.request_id, {
                  confirmed: true,
                  confirmation_id: cid,
                  expected_stage: stage,
                  remarks: note,
                });
                const st = out.request?.approval_stage;
                toast(
                  out.finalized ? "Request approved" : "Stage 1 approved",
                  out.finalized
                    ? `${req.request_id} approved (${STAGE_LABELS[st] || st}).`
                    : `${req.request_id} moved to ${STAGE_LABELS[st] || st}. Balance remains reserved.`,
                  "ok",
                );
                close();
                app.refreshNotifications();
                await load();
              } catch (ex) {
                errBox.textContent = ex.message;
                errBox.hidden = false;
                okBtn.disabled = false;
              }
            },
          }, "Confirm Approval");
          return {
            body: [previewBox, h("div", { class: "field" }, h("label", null, "Remarks (optional)"), reasonInput), errBox],
            foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), okBtn],
          };
        });
      } catch (ex) {
        toast("Cannot approve", ex.message, "error");
      }
      return;
    }

    // Rejection modal: requires non-empty reason, validates via previewDecision before executing
    openModal(`Reject ${req.request_id}`, (close) => {
      const rejBtn = h("button", {
        class: "btn btn-danger", type: "button",
        onclick: async () => {
          errBox.hidden = true;
          const rsn = reasonInput.value.trim();
          if (!rsn) {
            errBox.textContent = "A rejection reason is required (HR-11 §11.5).";
            errBox.hidden = false;
            return;
          }
          rejBtn.disabled = true;
          try {
            const prep = await api.previewDecision({ request_id: req.request_id, action: "reject_leave", remarks: rsn });
            await api.rejectLeave(req.request_id, {
              confirmed: true,
              confirmation_id: prep.confirmation_id,
              expected_stage: prep.preview.expected_stage,
              reason: rsn,
            });
            toast("Request rejected", `${req.request_id} rejected and reserved days released.`, "ok");
            close();
            app.refreshNotifications();
            await load();
          } catch (ex) {
            errBox.textContent = ex.message;
            errBox.hidden = false;
            rejBtn.disabled = false;
          }
        },
      }, "Confirm Rejection");
      return {
        body: [
          h("div", { class: "confirm-card" },
            h("div", { class: "confirm-grid" },
              h("div", null, h("span", null, "Employee"), h("b", null, `${req.employee_name || req.employee_id}`)),
              h("div", null, h("span", null, "Leave"), h("b", null, `${req.leave_type} · ${req.working_days}d`)),
              h("div", null, h("span", null, "Dates"), h("b", null, `${req.start_date} to ${req.end_date}`)),
              h("div", null, h("span", null, "Stage"), h("b", null, STAGE_LABELS[req.approval_stage] || req.approval_stage)),
            ),
          ),
          h("div", { class: "field" }, h("label", null, "Rejection reason (required)"), reasonInput),
          errBox,
        ],
        foot: [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Cancel"), rejBtn],
      };
    });
  }

  async function load() {
    try {
      const [mRes, rRes] = await Promise.all([api.teamMembers(), api.teamLeaveRequests()]);
      members = mRes.team_members || [];
      requests = rRes.requests || [];
      renderTabs();
      renderBody();
    } catch (ex) {
      card.replaceChildren(h("div", { class: "empty-state" }, h("div", { class: "form-error" }, ex.message)));
    }
  }

  const onNotif = () => load();
  document.addEventListener("ihr:notifications", onNotif);
  await load();
  return () => document.removeEventListener("ihr:notifications", onNotif);
}
