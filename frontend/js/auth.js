// IntelliHR Workspace Sign-In (public self-signup disabled; accounts are provisioned by HR).
import { api, session } from "./api.js";
import { logoMark } from "./art.js?v=taskora";
import { renderGoogleButton } from "./google_gis.js";
import { app } from "./state.js";
import { h, icon, toast } from "./ui.js";

export function mount(root, params) {
  const next = params?.get("next") || "dashboard";
  const card = h("div", { class: "auth-card" });
  root.replaceChildren(h("section", { class: "auth-page" }, card));

  let showPass = false;
  let busy = false;
  const err = h("div", { class: "form-error", hidden: true, role: "alert" });
  const googleSection = h("div", { hidden: true });
  const googleWrap = h("div", { class: "gsi-btn-wrap" });
  const googleStatus = h("div", { class: "muted", hidden: true, style: "font-size:12.5px;text-align:center;margin-top:4px" });

  const email = h("input", {
    class: "input",
    type: "email",
    name: "email",
    autocomplete: "email",
    placeholder: "name@company.com",
    required: true,
  });
  const pass = h("input", {
    class: "input",
    type: "password",
    name: "password",
    autocomplete: "current-password",
    placeholder: "Enter your password",
    required: true,
  });
  const eyeBtn = h("button", {
    class: "pass-eye",
    type: "button",
    "aria-label": "Show password",
    html: icon("eye"),
    onclick: () => {
      showPass = !showPass;
      pass.type = showPass ? "text" : "password";
      eyeBtn.innerHTML = icon(showPass ? "eyeOff" : "eye");
      eyeBtn.setAttribute("aria-label", showPass ? "Hide password" : "Show password");
    },
  });
  const submit = h("button", { class: "btn btn-primary", type: "submit" }, "Sign in to IntelliHR");

  async function finishLogin(res) {
    session.set(res.token);
    const me = await api.me();
    app.user = me.user;
    app.departments = me.departments || [];
    session.departments = me.departments || [];
    if (res.must_change_password || me.user?.must_change_password) {
      app.navigate("#/change-password");
      return;
    }
    app.refreshHeader();
    app.refreshNotifications();
    toast(`Welcome back, ${(me.user.name || "").split(" ")[0] || "User"}`, "", "ok", 2600);
    app.navigate(`#/${next === "change-password" ? "dashboard" : next}`);
  }

  async function handleGoogleCredential(credential) {
    if (busy) return;
    busy = true;
    err.hidden = true;
    googleStatus.textContent = "Verifying Google account…";
    googleStatus.hidden = false;
    submit.disabled = true;
    try {
      const res = await api.googleLogin(credential);
      await finishLogin(res);
    } catch (ex) {
      err.textContent = ex.message || "Google sign-in failed. Please try again or use your email and password.";
      err.hidden = false;
      googleStatus.hidden = true;
      submit.disabled = false;
      busy = false;
    }
  }

  const form = h("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      err.hidden = true;
      submit.disabled = true;
      submit.replaceChildren(
        h("span", { class: "spinner", style: "width:16px;height:16px;border-width:2px" }),
        " Signing in…",
      );
      try {
        const res = await api.login(email.value.trim(), pass.value);
        await finishLogin(res);
      } catch (ex) {
        err.textContent = ex.message || "Invalid email or password.";
        err.hidden = false;
        submit.disabled = false;
        submit.textContent = "Sign in to IntelliHR";
        busy = false;
      }
    },
  },
    h("div", { class: "field" }, h("label", null, "Work email"), email),
    h("div", { class: "field" }, h("label", null, "Password"), h("div", { class: "pass-wrap" }, pass, eyeBtn)),
    err,
    submit,
  );

  googleSection.append(
    googleWrap,
    googleStatus,
    h("div", { class: "auth-divider" }, "OR"),
  );

  card.replaceChildren(
    h("div", { style: "display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:4px" },
      h("div", { class: "auth-brand", style: "margin-bottom:0", html: `${logoMark("ab")}<span>Intelli<b>HR</b></span>` }),
      h("a", { href: "#/landing", style: "font-size:13px;font-weight:500;color:var(--accent)" }, "← Back to home"),
    ),
    h("h1", null, "Sign in"),
    h("p", { class: "sub" }, "Access company policies, live leave records, eligibility checks, and department workflows."),
    googleSection,
    form,
    h("p", { class: "auth-note" }, "Account provisioning is handled by HR. First-time user? Sign in with your registered email and temporary password to activate your account."),
  );

  const clientId = (app.config?.google_client_id || "").trim();
  if (clientId) {
    googleSection.hidden = false;
    renderGoogleButton(googleWrap, {
      clientId,
      text: "continue_with",
      onCredential: handleGoogleCredential,
      onUnavailable: (msg) => {
        googleStatus.textContent = msg;
        googleStatus.hidden = false;
      },
    });
  }
}
