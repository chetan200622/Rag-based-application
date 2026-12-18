// IntelliHR Login & Employee Self-Registration (employee role only).
import { api, session } from "./api.js";
import { logoMark } from "./art.js?v=taskora";
import { app } from "./state.js";
import { h, icon, toast } from "./ui.js";

export function mount(root, params) {
  let mode = params?.get("mode") === "register" && app.config.allow_signup ? "register" : "login";
  const next = params?.get("next") || "dashboard";

  const card = h("div", { class: "auth-card" });
  root.replaceChildren(h("section", { class: "auth-page" }, card));

  function render() {
    let showPass = false;
    const err = h("div", { class: "form-error", hidden: true, role: "alert" });
    const email = h("input", {
      class: "input", type: "email", name: "email", autocomplete: "email",
      placeholder: "name@asterbridge.example", required: true,
    });
    const pass = h("input", {
      class: "input", type: "password", name: "password",
      autocomplete: mode === "login" ? "current-password" : "new-password",
      placeholder: mode === "login" ? "Enter your password" : "Minimum 6 characters",
      required: true, minlength: 6,
    });
    const eyeBtn = h("button", {
      class: "pass-eye", type: "button", "aria-label": "Show password",
      html: icon("eye"),
      onclick: () => {
        showPass = !showPass;
        pass.type = showPass ? "text" : "password";
        eyeBtn.innerHTML = icon(showPass ? "eyeOff" : "eye");
        eyeBtn.setAttribute("aria-label", showPass ? "Hide password" : "Show password");
      },
    });
    const name = h("input", {
      class: "input", name: "name", autocomplete: "name",
      placeholder: "Full name", required: true, minlength: 2,
    });
    const dept = h("input", {
      class: "input", name: "department", placeholder: "e.g. Engineering", value: "General",
    });
    const submit = h("button", { class: "btn btn-primary", type: "submit" },
      mode === "login" ? "Sign in to IntelliHR" : "Create employee account");

    const form = h("form", {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        submit.disabled = true;
        submit.replaceChildren(h("span", { class: "spinner", style: "width:16px;height:16px;border-width:2px" }), mode === "login" ? " Signing in…" : " Creating account…");
        try {
          const res = mode === "login"
            ? await api.login(email.value.trim(), pass.value)
            : await api.register({
                name: name.value.trim(),
                email: email.value.trim(),
                password: pass.value,
                department: dept.value.trim() || "General",
              });
          session.set(res.token);
          const me = await api.me();
          app.user = me.user;
          session.departments = me.departments || [];
          app.refreshHeader();
          app.refreshNotifications();
          toast(`Welcome${mode === "login" ? " back" : ""}, ${me.user.name.split(" ")[0]}`, "", "ok", 2600);
          app.navigate(`#/${next}`);
        } catch (ex) {
          err.textContent = ex.message;
          err.hidden = false;
          submit.disabled = false;
          submit.textContent = mode === "login" ? "Sign in to IntelliHR" : "Create employee account";
        }
      },
    },
      mode === "register" ? h("div", { class: "field" }, h("label", null, "Full name"), name) : null,
      h("div", { class: "field" }, h("label", null, "Work email"), email),
      h("div", { class: "field" }, h("label", null, "Password"), h("div", { class: "pass-wrap" }, pass, eyeBtn)),
      mode === "register" ? h("div", { class: "field" }, h("label", null, "Department"), dept) : null,
      err,
      submit,
    );

    const tabs = h("div", { class: "tabs", role: "tablist" },
      h("button", { type: "button", role: "tab", class: mode === "login" ? "active" : "", onclick: () => { mode = "login"; render(); } }, "Sign in"),
      app.config.allow_signup
        ? h("button", { type: "button", role: "tab", class: mode === "register" ? "active" : "", onclick: () => { mode = "register"; render(); } }, "Register")
        : null,
    );

    card.replaceChildren(
      h("div", { style: "display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:4px" },
        h("div", { class: "auth-brand", style: "margin-bottom:0", html: `${logoMark("ab")}<span>Intelli<b>HR</b></span>` }),
        h("a", { href: "#/landing", style: "font-size:13px;font-weight:500;color:var(--accent)" }, "← Back to home"),
      ),
      h("h1", null, mode === "login" ? "Sign in" : "Employee registration"),
      h("p", { class: "sub" }, mode === "login"
        ? "Access HR policies, live leave records, eligibility checks, and workflows."
        : "Self-registration creates an employee account awaiting HR onboarding."),
      tabs,
      form,
      mode === "register"
        ? h("p", { class: "auth-note" }, "New employee accounts require HR onboarding to configure manager assignment, joining date, and leave balances.")
        : null,
    );
    (mode === "login" ? email : name).focus();
  }

  render();
  return () => {};
}
