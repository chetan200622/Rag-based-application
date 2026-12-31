// Thin API client bound to IntelliHR backend routes.
const BASE = "/api/v1";
const KEY = "ihr_token";

export const session = {
  token: (() => {
    try { return localStorage.getItem(KEY) || localStorage.getItem("kc_token"); } catch { return null; }
  })(),
  departments: [],
  set(token) {
    this.token = token;
    try {
      if (token) { localStorage.setItem(KEY, token); localStorage.removeItem("kc_token"); }
      else { localStorage.removeItem(KEY); localStorage.removeItem("kc_token"); }
    } catch {}
  },
};

let onUnauthorized = () => {};
let onPasswordChangeRequired = () => {};
export const setUnauthorizedHandler = (fn) => { onUnauthorized = fn; };
export const setPasswordChangeHandler = (fn) => { onPasswordChangeRequired = fn; };

async function request(path, { method = "GET", json, form, auth = true } = {}) {
  const headers = {};
  if (auth && session.token) headers.Authorization = `Bearer ${session.token}`;
  let body;
  if (json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(json); }
  if (form) body = form;
  const res = await fetch(BASE + path, { method, headers, body });
  if (res.status === 401 && auth) { onUnauthorized(); throw new Error("Session expired. Please sign in again."); }
  let data = null;
  try { data = await res.json(); } catch {}
  if (res.status === 403 && auth && res.headers.get("X-Password-Change-Required") === "true") {
    onPasswordChangeRequired();
  }
  if (!res.ok) {
    const detail = data?.detail;
    const msg = typeof detail === "string"
      ? detail
      : Array.isArray(detail)
      ? detail.map((d) => d.msg).join("; ")
      : detail && typeof detail === "object" && detail.message
      ? detail.message
      : `Request failed (${res.status})`;
    const err = new Error(msg);
    err.status = res.status;
    if (detail && typeof detail === "object" && !Array.isArray(detail)) err.details = detail;
    throw err;
  }
  return data;
}

const qs = (params = {}) => {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v != null && String(v).trim() !== "") sp.set(k, String(v));
  }
  const str = sp.toString();
  return str ? `?${str}` : "";
};

export const api = {
  config: () => request("/auth/config", { auth: false }),
  login: (email, password) => request("/auth/login", { method: "POST", json: { email, password }, auth: false }),
  googleLogin: (credential) => request("/auth/google/login", { method: "POST", json: { credential }, auth: false }),
  googleActivate: (credential) => request("/auth/google/activate", { method: "POST", json: { credential } }),
  googleLinkPrepare: (current_password) => request("/auth/google/link/prepare", { method: "POST", json: { current_password } }),
  googleLink: (credential, link_token) => request("/auth/google/link", { method: "POST", json: { credential, link_token } }),
  changePassword: (current_password, new_password) =>
    request("/auth/change-password", { method: "POST", json: { current_password, new_password } }),
  me: () => request("/auth/me"),

  departments: () => request("/departments"),
  createDepartment: (p) => request("/departments", { method: "POST", json: p }),
  assignDepartmentHr: (id, hr_user_id) => request(`/departments/${encodeURIComponent(id)}/assign-hr`, { method: "POST", json: { hr_user_id } }),
  departmentStats: (id) => request(`/departments/${encodeURIComponent(id)}/stats`),
  departmentManagers: (id) => request(`/departments/${encodeURIComponent(id)}/managers`),
  departmentEmployees: (id, includeInactive = false) => request(`/departments/${encodeURIComponent(id)}/employees?include_inactive=${includeInactive ? "true" : "false"}`),

  users: () => request("/users"),
  addUser: (p) => request("/users", { method: "POST", json: p }),
  editUser: (id, p) => request(`/users/${encodeURIComponent(id)}`, { method: "PATCH", json: p }),
  resetPassword: (id) => request(`/users/${encodeURIComponent(id)}/reset-password`, { method: "POST" }),
  deactivateUser: (id, p) => request(`/users/${encodeURIComponent(id)}/deactivate`, { method: "POST", json: p }),
  activateUser: (id, p = {}) => request(`/users/${encodeURIComponent(id)}/activate`, { method: "POST", json: p }),
  auditLogs: (p = { limit: 100 }) => request(`/users/audit-logs${qs(p)}`),

  leaveProfile: () => request("/leaves/profile"),
  leaveBalances: (p) => request(`/leaves/balances${qs(p)}`),
  leaveRequests: (p) => request(`/leaves/requests${qs(p)}`),
  teamMembers: (p) => request(`/leaves/team${qs(p)}`),
  teamLeaveRequests: (p) => request(`/leaves/team-requests${qs(p)}`),
  submitLeave: (p) => request("/leaves/requests", { method: "POST", json: p }),
  adminRecordLeave: (p) => request("/leaves/admin-record", { method: "POST", json: p }),
  previewDecision: (p) => request("/leaves/preview/decision", { method: "POST", json: p }),
  previewCancel: (p) => request("/leaves/preview/cancel", { method: "POST", json: p }),
  approveLeave: (id, p) => request(`/leaves/requests/${encodeURIComponent(id)}/approve`, { method: "POST", json: p }),
  rejectLeave: (id, p) => request(`/leaves/requests/${encodeURIComponent(id)}/reject`, { method: "POST", json: p }),
  cancelLeave: (id, p) => request(`/leaves/requests/${encodeURIComponent(id)}/cancel`, { method: "POST", json: p }),
  pendingConfirmation: (threadId) => request(`/leaves/confirmations/pending${qs({ thread_id: threadId })}`),

  wfhEligibility: (p = {}) => request(`/wfh/eligibility${qs(p)}`),
  wfhUsage: (p = {}) => request(`/wfh/usage${qs(p)}`),
  wfhRequests: (p = {}) => request(`/wfh/requests${qs(p)}`),
  submitWfh: (p) => request("/wfh/requests", { method: "POST", json: p }),
  approveWfh: (id, p = {}) => request(`/wfh/requests/${encodeURIComponent(id)}/approve`, { method: "POST", json: p }),
  rejectWfh: (id, p) => request(`/wfh/requests/${encodeURIComponent(id)}/reject`, { method: "POST", json: p }),
  cancelWfh: (id, p = {}) => request(`/wfh/requests/${encodeURIComponent(id)}/cancel`, { method: "POST", json: p }),

  compOffBalance: (p = {}) => request(`/comp-off/balance${qs(p)}`),
  compOffAuthorizations: (scope = "mine") => request(`/comp-off/authorizations?scope=${encodeURIComponent(scope)}`),
  authorizeHolidayWork: (p) => request("/comp-off/authorizations", { method: "POST", json: p }),
  compOffClaims: (p = {}) => request(`/comp-off/claims${qs(p)}`),
  submitCompOffClaim: (p) => request("/comp-off/claims", { method: "POST", json: p }),
  approveCompOffClaim: (id, p = {}) => request(`/comp-off/claims/${encodeURIComponent(id)}/approve`, { method: "POST", json: p }),
  rejectCompOffClaim: (id, p) => request(`/comp-off/claims/${encodeURIComponent(id)}/reject`, { method: "POST", json: p }),
  cancelCompOffClaim: (id, p = {}) => request(`/comp-off/claims/${encodeURIComponent(id)}/cancel`, { method: "POST", json: p }),

  allowanceBalance: (p = {}) => request(`/reimbursements/balance${qs(p)}`),
  reimbursementRequests: (p = {}) => request(`/reimbursements/requests${qs(p)}`),
  requestLearningApproval: (p) => request("/reimbursements/learning-approvals", { method: "POST", json: p }),
  approveLearning: (id, p = {}) => request(`/reimbursements/learning-approvals/${encodeURIComponent(id)}/approve`, { method: "POST", json: p }),
  rejectLearning: (id, p) => request(`/reimbursements/learning-approvals/${encodeURIComponent(id)}/reject`, { method: "POST", json: p }),
  cancelLearning: (id, p = {}) => request(`/reimbursements/learning-approvals/${encodeURIComponent(id)}/cancel`, { method: "POST", json: p }),
  uploadReceipt(file) {
    const f = new FormData();
    f.append("file", file);
    return request("/reimbursements/attachments", { method: "POST", form: f });
  },
  async fetchReceiptBlob(attachmentId) {
    const headers = {};
    if (session.token) headers.Authorization = `Bearer ${session.token}`;
    const res = await fetch(`${BASE}/reimbursements/attachments/${encodeURIComponent(attachmentId)}/file`, { headers });
    if (res.status === 401) { onUnauthorized(); throw new Error("Session expired. Please sign in again."); }
    if (!res.ok) {
      let msg = `Could not open receipt (${res.status})`;
      try { const d = await res.json(); if (d?.detail) msg = d.detail; } catch {}
      throw new Error(msg);
    }
    return await res.blob();
  },
  submitReimbursement: (p) => request("/reimbursements/claims", { method: "POST", json: p }),
  approveReimbursement: (id, p = {}) => request(`/reimbursements/claims/${encodeURIComponent(id)}/approve`, { method: "POST", json: p }),
  rejectReimbursement: (id, p) => request(`/reimbursements/claims/${encodeURIComponent(id)}/reject`, { method: "POST", json: p }),
  cancelReimbursement: (id, p = {}) => request(`/reimbursements/claims/${encodeURIComponent(id)}/cancel`, { method: "POST", json: p }),

  tasks: (scope = "mine") => request(`/tasks?scope=${scope}`),
  taskStats: () => request("/tasks/stats"),
  createTask: (p) => request("/tasks", { method: "POST", json: p }),
  patchTask: (id, p) => request(`/tasks/${id}`, { method: "PATCH", json: p }),
  deleteTask: (id) => request(`/tasks/${id}`, { method: "DELETE" }),

  notifications: (unreadOnly = false) => request(`/notifications${unreadOnly ? "?unread_only=true" : ""}`),
  readAll: () => request("/notifications/read-all", { method: "POST" }),
  readOne: (id) => request(`/notifications/${id}/read`, { method: "POST" }),

  threads: () => request("/threads"),
  messages: (id) => request(`/threads/${id}/messages`),
  deleteThread: (id) => request(`/threads/${id}`, { method: "DELETE" }),
  renameThread: (id, title) => request(`/threads/${id}`, { method: "PATCH", json: { title } }),

  documents: () => request("/documents"),
  deleteDocument: (source) => request(`/documents?source=${encodeURIComponent(source)}`, { method: "DELETE" }),
  async fetchDocumentBlob(source) {
    const headers = {};
    if (session.token) headers.Authorization = `Bearer ${session.token}`;
    const res = await fetch(`${BASE}/documents/${encodeURIComponent(source)}/file`, { headers });
    if (res.status === 401) { onUnauthorized(); throw new Error("Session expired. Please sign in again."); }
    if (!res.ok) {
      let msg = `Could not open document (${res.status})`;
      try { const d = await res.json(); if (d?.detail) msg = d.detail; } catch {}
      throw new Error(msg);
    }
    return await res.blob();
  },
  ingest: (files) => {
    const f = new FormData();
    files.forEach((file) => f.append("files", file));
    return request("/ingest", { method: "POST", form: f });
  },
};

export async function* streamChat(question, threadId, signal) {
  const res = await fetch(BASE + "/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${session.token}` },
    body: JSON.stringify({ question, thread_id: threadId || null }),
    signal,
  });
  if (res.status === 401) { onUnauthorized(); throw new Error("Please sign in again."); }
  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    try { const j = await res.json(); if (typeof j.detail === "string") msg = j.detail; } catch {}
    throw new Error(msg);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      let event = "message";
      const data = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trim());
      }
      let payload = {};
      try { payload = data.length ? JSON.parse(data.join("\n")) : {}; } catch {}
      yield { event, data: payload };
    }
  }
}
