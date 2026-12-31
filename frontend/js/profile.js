// Authenticated User Profile, Reporting Structure, Sign-in Methods & Voluntary Password Change (never exposes secrets).
import { api, session } from "./api.js";
import { renderGoogleButton } from "./google_gis.js";
import { app } from "./state.js";
import { avatar, cap, fmtDate, h, icon, roleBadge, roleLabel, toast } from "./ui.js";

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
  const assignedDepts = app.user?.assigned_departments || p.assigned_departments || [];
  const deptDisplay = p.role === "dept_hr" && assignedDepts.length
    ? assignedDepts.map((d) => `${d.name} (${d.code})`).join(", ")
    : p.department || "—";

  const fields = [
    ["Employee ID", p.employee_id || "—"],
    ["Work Email", p.email || "—"],
    ["Role", roleLabel(p.role)],
    [p.role === "dept_hr" ? "Assigned Departments" : "Department", deptDisplay],
    ["Designation", p.designation || "Not assigned"],
    ["Office Location", p.office || "Not assigned"],
    ["Joining Date", p.joining_date ? fmtDate(p.joining_date) : "Not configured"],
    ["Employment Type", cap((p.employment_type || "").replace(/_/g, " ")) || "—"],
    ["Employment Status", cap((p.employment_status || "").replace(/_/g, " ")) || "—"],
    ["Probation Status", cap((p.probation_status || "").replace(/_/g, " ")) || "—"],
    ["Remote-Compatible Role", p.remote_compatible ? "Yes" : "No (On-site role)"],
  ];

  const profileCard = h("div", { class: "card card-pad" },
    h("div", { style: "display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:16px" },
      h("div", { style: "display:flex;align-items:center;gap:14px" },
        avatar(p.name || "?", 52),
        h("div", null,
          h("h2", { style: "font-size:19px" }, p.name || "—"),
          h("p", { class: "muted" }, [p.designation, deptDisplay, p.employee_id].filter(Boolean).join(" · ")),
        ),
      ),
      roleBadge(p.role),
    ),
    h("div", { class: "confirm-grid", style: "grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px 20px" },
      fields.map(([k, v]) => h("div", null, h("span", null, k), h("b", { style: "color:var(--ink)" }, v || "—"))),
    ),
  );

  let reportingContent;
  if (p.role === "hr_admin") {
    reportingContent = h("p", { class: "muted" }, "HR Admin is the top organizational authority. Your own leaves are entered directly via Record My Leave.");
  } else if (p.role === "dept_hr") {
    reportingContent = h("p", { class: "muted" }, "Department HR requests and extended manager leaves escalate directly to HR Admin.");
  } else if (p.role === "manager") {
    reportingContent = h("p", { class: "muted" }, "Manager leave requests are reviewed by your department's assigned Department HR (extended leaves also escalate to HR Admin).");
  } else {
    reportingContent = mgr
      ? h("div", { class: "confirm-grid", style: "grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px" },
          h("div", null, h("span", null, "Name"), h("b", null, `${mgr.name} (${mgr.manager_id})`)),
          h("div", null, h("span", null, "Designation"), h("b", null, mgr.designation || "—")),
          h("div", null, h("span", null, "Department"), h("b", null, mgr.department || "—")),
          h("div", null, h("span", null, "Office"), h("b", null, mgr.office || "—")),
        )
      : h("p", { class: "muted" }, "No reporting manager assigned.");
  }

  const mgrCard = h("div", { class: "card card-pad" },
    h("h3", { style: "font-size:15.5px;margin-bottom:10px" }, p.role === "employee" ? "Reporting Manager" : "Approval Authority"),
    reportingContent,
  );

  // Sign-in methods section (Google linking for existing activated users)
  const signInCard = h("div", { class: "card card-pad" });
  const clientId = (app.config?.google_client_id || "").trim();

  function renderSignInMethods() {
    const u = app.user || {};
    const passwordEnabled = u.password_enabled !== false;
    const googleLinked = Boolean(u.google_linked);
    const linkedAt = u.google_linked_at ? fmtDate(u.google_linked_at) : null;

    const rows = h("div", { class: "confirm-grid", style: "grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px 20px;margin:12px 0" },
      h("div", null,
        h("span", null, "Email and password"),
        h("b", { style: "color:var(--ink)" }, passwordEnabled ? "Enabled" : "Disabled (Google-only account)"),
      ),
      h("div", null,
        h("span", null, "Google account"),
        h("b", { style: googleLinked ? "color:#15803d" : "color:var(--ink)" },
          googleLinked ? `Linked${linkedAt ? ` · ${linkedAt}` : ""}` : "Not linked",
        ),
        googleLinked ? h("small", { class: "muted", style: "display:block;margin-top:2px" }, p.email || u.email || "") : null,
      ),
    );

    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const statusBox = h("div", { class: "muted", hidden: true, style: "font-size:12.5px;margin-top:6px" });
    const actionArea = h("div", { style: "margin-top:8px;max-width:440px" });

    if (googleLinked) {
      actionArea.append(
        h("p", { class: "muted", style: "font-size:13px" },
          passwordEnabled
            ? "You can sign in using either Continue with Google or your email and permanent password."
            : "Your account signs in using Google. If you ever lose access to your Google account, contact your HR administrator for recovery.",
        ),
      );
    } else if (!clientId) {
      actionArea.append(
        h("p", { class: "muted", style: "font-size:13px" }, "Google Sign-In is not configured on this server."),
      );
    } else if (!passwordEnabled) {
      actionArea.append(
        h("p", { class: "muted", style: "font-size:13px" }, "Contact your HR administrator to recover or configure sign-in methods."),
      );
    } else {
      const startBtn = h("button", { class: "btn btn-soft", type: "button" }, "Link Google Account");
      actionArea.append(
        h("p", { class: "muted", style: "font-size:13px;margin-bottom:10px" }, "Link your registered Google account for faster sign-in. Your existing permanent password will remain enabled."),
        startBtn,
      );

      startBtn.onclick = () => {
        errBox.hidden = true;
        statusBox.hidden = true;
        const verifyPw = h("input", {
          class: "input",
          type: "password",
          autocomplete: "current-password",
          placeholder: "Verify your current IntelliHR password",
          required: true,
        });
        const verifyBtn = h("button", { class: "btn btn-primary btn-sm", type: "submit" }, "Verify & Continue");
        const cancelBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: renderSignInMethods }, "Cancel");

        const verifyForm = h("form", {
          style: "display:flex;flex-direction:column;gap:10px;margin-top:8px",
          onsubmit: async (e) => {
            e.preventDefault();
            errBox.hidden = true;
            verifyBtn.disabled = true;
            verifyBtn.textContent = "Verifying…";
            try {
              const prep = await api.googleLinkPrepare(verifyPw.value);
              verifyPw.value = "";
              const gWrap = h("div", { class: "gsi-btn-wrap", style: "justify-content:flex-start" });
              actionArea.replaceChildren(
                h("p", { class: "muted", style: "font-size:13px;margin-bottom:6px" },
                  `Password verified. Select your Google account matching ${p.email || u.email} to finish linking:`,
                ),
                gWrap,
                h("div", { style: "margin-top:6px" },
                  h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: renderSignInMethods }, "Cancel"),
                ),
              );
              renderGoogleButton(gWrap, {
                clientId,
                text: "continue_with",
                loginHint: p.email || u.email || "",
                nonce: prep.nonce || "",
                onCredential: async (credential) => {
                  errBox.hidden = true;
                  statusBox.textContent = "Linking your Google account…";
                  statusBox.hidden = false;
                  try {
                    const res = await api.googleLink(credential, prep.link_token);
                    app.user = res.user;
                    toast("Google account linked", "You can now sign in with Google or your password.", "ok");
                    renderSignInMethods();
                  } catch (ex) {
                    statusBox.hidden = true;
                    errBox.textContent = ex.message || "Could not link Google account.";
                    errBox.hidden = false;
                    // Re-render starting button if the single-use linking token was consumed/expired.
                    actionArea.replaceChildren(
                      h("button", { class: "btn btn-soft btn-sm", type: "button", onclick: renderSignInMethods }, "Try again"),
                    );
                  }
                },
                onUnavailable: (msg) => {
                  statusBox.textContent = msg;
                  statusBox.hidden = false;
                },
              });
            } catch (ex) {
              errBox.textContent = ex.message || "Current password is incorrect.";
              errBox.hidden = false;
              verifyBtn.disabled = false;
              verifyBtn.textContent = "Verify & Continue";
            }
          },
        },
          h("div", { class: "field" }, h("label", null, "Confirm Current Password"), verifyPw),
          h("div", { style: "display:flex;gap:8px;align-items:center" }, verifyBtn, cancelBtn),
        );

        actionArea.replaceChildren(verifyForm);
        verifyPw.focus();
      };
    }

    signInCard.replaceChildren(
      h("h3", { style: "font-size:15.5px;margin-bottom:4px" }, "Sign-in methods"),
      rows,
      actionArea,
      statusBox,
      errBox,
    );
  }
  renderSignInMethods();

  // Change own password section (hidden for Google-only accounts)
  const passwordEnabledInit = (app.user?.password_enabled !== false);
  const curPw = h("input", { class: "input", type: "password", autocomplete: "current-password", placeholder: "Current password", required: true });
  const newPw = h("input", { class: "input", type: "password", autocomplete: "new-password", placeholder: "Minimum 8 characters (letters + numbers)", required: true });
  const confPw = h("input", { class: "input", type: "password", autocomplete: "new-password", placeholder: "Confirm new password", required: true });
  const pwErr = h("div", { class: "form-error", hidden: true });
  const pwBtn = h("button", { class: "btn btn-soft", type: "submit" }, "Update Password");

  const pwCard = passwordEnabledInit ? h("div", { class: "card card-pad" },
    h("h3", { style: "font-size:15.5px;margin-bottom:4px" }, "Account Security"),
    h("p", { class: "muted", style: "font-size:13px;margin-bottom:12px" }, "Update your password. Changing your password refreshes your active session token."),
    h("form", {
      style: "display:flex;flex-direction:column;gap:12px;max-width:520px",
      onsubmit: async (e) => {
        e.preventDefault();
        pwErr.hidden = true;
        const c = curPw.value;
        const n = newPw.value;
        const k = confPw.value;
        if (n.length < 8 || !/[A-Za-z]/.test(n) || !/\d/.test(n)) {
          pwErr.textContent = "New password must be at least 8 characters and include at least one letter and one number.";
          pwErr.hidden = false;
          return;
        }
        if (n !== k) {
          pwErr.textContent = "New password and confirmation do not match.";
          pwErr.hidden = false;
          return;
        }
        pwBtn.disabled = true;
        pwBtn.textContent = "Updating…";
        try {
          const res = await api.changePassword(c, n);
          session.set(res.token);
          curPw.value = "";
          newPw.value = "";
          confPw.value = "";
          toast("Password updated", "Your session remains active with the new credentials.", "ok");
        } catch (ex) {
          pwErr.textContent = ex.message;
          pwErr.hidden = false;
        } finally {
          pwBtn.disabled = false;
          pwBtn.textContent = "Update Password";
        }
      },
    },
      h("div", { class: "field" }, h("label", null, "Current Password"), curPw),
      h("div", { class: "row2" },
        h("div", { class: "field" }, h("label", null, "New Password"), newPw),
        h("div", { class: "field" }, h("label", null, "Confirm New Password"), confPw),
      ),
      pwErr,
      h("div", null, pwBtn),
    ),
  ) : null;

  wrap.replaceChildren(
    p.pending_onboarding
      ? h("div", { class: "banner-warn" },
          h("span", { html: icon("alert") }),
          h("div", null, h("b", null, "Pending HR Onboarding"), h("p", null, data.notice || "Ask HR to configure your joining date, manager, and leave allocations.")),
        )
      : null,
    profileCard,
    mgrCard,
    signInCard,
    pwCard,
  );
  return () => {};
}
