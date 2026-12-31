// Role-scoped Approvals & Team Roster (Manager, Department HR, HR Admin).
// Strictly relies on server-computed `actionable_by_me`, `is_blocked`, and `queue_counts`.
import { api } from "./api.js";
import { app } from "./state.js";
import {
  avatar,
  cap,
  fmtDate,
  h,
  icon,
  LEAVE_NAMES,
  leaveStatusBadge,
  openModal,
  renderApprovalProgress,
  roleBadge,
  STAGE_LABELS,
  stageBadge,
  toast,
} from "./ui.js";

export async function mount(root, params) {
  const me = app.user;
  const role = me.role;
  let focusReqId = params?.get("request") || null;
  let tab = "pending";
  let members = [];
  let requests = [];
  let queueCounts = {};

  const tabs = h("div", { class: "tabs" });
  const alertHolder = h("div");
  const card = h("div", { class: "card" }, h("div", { class: "loading" }, h("div", { class: "spinner" })));
  root.replaceChildren(h("div", { class: "page-toolbar" }, tabs), alertHolder, card);

  function actionable(r) {
    return Boolean(r.actionable_by_me) && !r.is_blocked;
  }

  function renderTabs() {
    const actionCount = queueCounts.actionable_pending ?? requests.filter(actionable).length;
    const rosterLabel = role === "manager"
      ? `My Team (${members.length})`
      : role === "dept_hr"
      ? `Department Staff (${members.length})`
      : `Organization Directory (${members.length})`;
    tabs.replaceChildren(
      h("button", { type: "button", class: tab === "pending" ? "active" : "", onclick: () => { tab = "pending"; renderTabs(); renderBody(); } }, `Needs Review (${actionCount})`),
      h("button", { type: "button", class: tab === "all" ? "active" : "", onclick: () => { tab = "all"; renderTabs(); renderBody(); } }, `All Requests (${requests.length})`),
      h("button", { type: "button", class: tab === "team" ? "active" : "", onclick: () => { tab = "team"; renderTabs(); renderBody(); } }, rosterLabel),
    );
  }

  function renderAlertBanner() {
    const blocked = requests.filter((r) => r.is_blocked);
    if (!blocked.length) {
      alertHolder.replaceChildren();
      return;
    }
    alertHolder.replaceChildren(h("div", { class: "banner-warn", role: "alert", style: "margin-bottom:14px" },
      h("span", { html: icon("alert") }),
      h("div", null,
        h("b", null, `${blocked.length} workflow(s) currently blocked: `),
        blocked[0].blocked_reason || "An assigned manager or Department HR account is inactive. Actions remain blocked until HR Admin intervenes.",
      ),
    ));
  }

  function openDetailsModal(r) {
    openModal(`Request Details · ${r.request_id}`, (close) => {
      const canAct = actionable(r);
      const foot = [h("button", { class: "btn btn-ghost", type: "button", onclick: close }, "Close")];
      if (canAct) {
        foot.push(
          h("button", { class: "btn btn-danger", type: "button", onclick: () => { close(); openDecisionModal(r, "reject_leave"); } }, "Reject"),
          h("button", { class: "btn btn-primary", type: "button", onclick: () => { close(); openDecisionModal(r, "approve_leave"); } }, "Approve"),
        );
      }
      return {
        body: h("div", { style: "display:flex;flex-direction:column;gap:14px" },
          r.is_blocked ? h("div", { class: "warn-box danger" },
            h("b", null, "Approval Workflow Blocked"),
            h("p", null, r.blocked_reason || "Assigned reviewer is suspended or inactive."),
          ) : null,
          h("div", { class: "kv-grid" },
            h("div", null, h("span", { class: "muted" }, "Applicant"), h("b", null, `${r.employee_name || r.employee_id} (${r.employee_id})`)),
            h("div", null, h("span", { class: "muted" }, "Department"), h("b", null, r.department_name || "—")),
            h("div", null, h("span", { class: "muted" }, "Leave Type"), h("b", null, LEAVE_NAMES[r.leave_type] || r.leave_type)),
            h("div", null, h("span", { class: "muted" }, "Dates"), h("b", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)} (${r.working_days}d)`)),
            h("div", null, h("span", { class: "muted" }, "Status"), leaveStatusBadge(r.status, r.approval_stage, r.is_blocked)),
            h("div", null, h("span", { class: "muted" }, "Reason"), h("b", null, r.reason || "—")),
          ),
          h("div", null,
            h("h4", { style: "font-size:13.5px;margin-bottom:8px" }, "Approval Progress"),
            renderApprovalProgress(r),
          ),
        ),
        foot,
      };
    });
  }

  function statusSummary(r) {
    if (r.is_blocked) return r.blocked_reason || "Blocked (reviewer inactive)";
    if (r.current_reviewer_name) return `With ${r.current_reviewer_name}`;
    return STAGE_LABELS[r.approval_stage] || "—";
  }

  function renderRequestsTable(list) {
    if (!list.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("calendar") }),
        h("p", null, tab === "pending" ? "No leave requests currently require your review." : "No leave requests found in your scope."),
      ));
      return;
    }
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Request ID", "Applicant", "Department", "Leave", "Dates", "Days", "Status", "Stage", "Decision"].map((c) => h("th", null, c)))),
      h("tbody", null, list.map((r) => {
        const canAct = actionable(r);
        const isHi = focusReqId && r.request_id === focusReqId;
        return h("tr", { class: isHi ? "row-highlight" : "", id: `approv-${r.request_id}` },
          h("td", null, h("button", {
            class: "btn btn-ghost btn-sm",
            type: "button",
            style: "padding:2px 6px;font-weight:700",
            onclick: () => openDetailsModal(r),
          }, r.request_id)),
          h("td", null,
            h("b", null, r.employee_name || r.employee_id),
            h("div", { style: "display:flex;align-items:center;gap:6px;margin-top:2px" },
              h("span", { class: "muted", style: "font-size:12px" }, r.employee_id),
              r.applicant_role ? roleBadge(r.applicant_role) : null,
            ),
          ),
          h("td", null, r.department_name || "—"),
          h("td", null, r.leave_type),
          h("td", null, `${fmtDate(r.start_date)} – ${fmtDate(r.end_date)}`),
          h("td", null, String(r.working_days)),
          h("td", null, leaveStatusBadge(r.status, r.approval_stage, r.is_blocked)),
          h("td", null, stageBadge(r.approval_stage), h("div", { class: "muted", style: "font-size:11.5px;margin-top:2px" }, statusSummary(r))),
          h("td", null, canAct
            ? h("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
                h("button", { class: "btn btn-primary btn-sm", type: "button", onclick: () => openDecisionModal(r, "approve_leave") }, "Approve"),
                h("button", { class: "btn btn-danger btn-sm", type: "button", onclick: () => openDecisionModal(r, "reject_leave") }, "Reject"),
              )
            : h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: () => openDetailsModal(r) }, "View")),
        );
      })),
    )));

    if (focusReqId) {
      const target = requests.find((r) => r.request_id === focusReqId);
      const idToShow = focusReqId;
      focusReqId = null;
      if (target) {
        document.getElementById(`approv-${idToShow}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
        openDetailsModal(target);
      } else {
        toast("Request not found", `${idToShow} is no longer in your queue.`, "info");
      }
    }
  }

  function renderTeamTable() {
    if (!members.length) {
      card.replaceChildren(h("div", { class: "empty-state" },
        h("span", { html: icon("users") }),
        h("p", null, role === "manager" ? "No direct reports assigned to you." : "No team members in your scope yet."),
      ));
      return;
    }
    card.replaceChildren(h("div", { class: "table-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Member", "Role", "Department", "Designation", "Office", "Status", "Probation"].map((c) => h("th", null, c)))),
      h("tbody", null, members.map((m) => h("tr", null,
        h("td", null, h("div", { style: "display:flex;align-items:center;gap:10px" },
          avatar(m.name, 34),
          h("div", null, h("b", null, m.name), h("div", { class: "muted", style: "font-size:12px" }, m.employee_id)),
        )),
        h("td", null, roleBadge(m.role || "employee")),
        h("td", null, m.department || "—"),
        h("td", null, m.designation || "—"),
        h("td", null, m.office || "—"),
        h("td", null, cap((m.employment_status || "").replace(/_/g, " "))),
        h("td", null, cap((m.probation_status || "").replace(/_/g, " "))),
      ))),
    )));
  }

  function renderBody() {
    renderAlertBanner();
    if (tab === "team") renderTeamTable();
    else if (tab === "pending") renderRequestsTable(requests.filter(actionable));
    else renderRequestsTable(requests);
  }

  async function openDecisionModal(req, action) {
    const isApprove = action === "approve_leave";
    const reasonInput = h("textarea", {
      class: "textarea",
      placeholder: isApprove ? "Optional approval note" : "Required rejection reason",
      required: !isApprove,
    });
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const previewBox = h("div", { class: "confirm-card" });

    if (isApprove) {
      try {
        const prep = await api.previewDecision({ request_id: req.request_id, action: "approve_leave", remarks: "" });
        previewBox.innerHTML = `<div class="md">${window.DOMPurify.sanitize(window.marked.parse(prep.preview_text || ""))}</div>`;
        openModal(`Approve ${req.request_id}`, (close) => {
          const okBtn = h("button", {
            class: "btn btn-primary",
            type: "button",
            onclick: async () => {
              errBox.hidden = true;
              okBtn.disabled = true;
              try {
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
                  out.finalized ? "Request finalized" : "Stage approved",
                  out.finalized
                    ? `${req.request_id} approved (${STAGE_LABELS[st] || st}).`
                    : `${req.request_id} advanced to ${STAGE_LABELS[st] || st}.`,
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

    openModal(`Reject ${req.request_id}`, (close) => {
      const rejBtn = h("button", {
        class: "btn btn-danger",
        type: "button",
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
              h("div", null, h("span", null, "Applicant"), h("b", null, req.employee_name || req.employee_id)),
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
      queueCounts = rRes.queue_counts || {};
      if (focusReqId) {
        const match = requests.find((r) => r.request_id === focusReqId);
        if (match && !actionable(match)) tab = "all";
      }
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
