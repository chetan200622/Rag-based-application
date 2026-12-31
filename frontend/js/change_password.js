// First-login account activation screen:
// - Option A: Continue with Google (links matching registered email, invalidates temp password)
// - Option B: Create a permanent password (existing mandatory password-change flow)
import { api, session } from "./api.js";
import { logoMark } from "./art.js?v=taskora";
import { renderGoogleButton } from "./google_gis.js";
import { app } from "./state.js";
import { h, icon, roleBadge, toast } from "./ui.js";

function pwField(labelText, name, placeholder, autocomplete) {
  const input = h("input", {
    class: "input",
    type: "password",
    name,
    required: true,
    autocomplete,
    placeholder,
  });
  let shown = false;
  const eye = h("button", {
    type: "button",
    class: "pass-eye",
    "aria-label": `Toggle ${labelText.toLowerCase()} visibility`,
    html: icon("eye"),
    onclick: () => {
      shown = !shown;
      input.type = shown ? "text" : "password";
      eye.innerHTML = icon(shown ? "eyeOff" : "eye");
    },
  });
  const wrap = h("div", { class: "field" },
    h("label", null, labelText),
    h("div", { class: "pass-wrap" }, input, eye),
  );
  return { wrap, input };
}

export function mount(root, { user, onComplete, onLogout }) {
  const clientId = (app.config?.google_client_id || "").trim();
  const card = h("div", { class: "auth-card" });
  root.replaceChildren(h("div", { class: "auth-page" }, card));

  const userChip = user ? h("div", {
    style: "display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;border-radius:10px;background:#faf8f5;border:1px solid var(--line);margin:8px 0 12px",
  },
    h("div", { style: "min-width:0" },
      h("b", { style: "display:block;font-size:13.5px;color:var(--ink)" }, user.name || user.email),
      h("small", { class: "muted" }, user.email || ""),
    ),
    roleBadge(user.role),
  ) : null;

  const footerRow = h("div", { style: "display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:14px" },
    h("span", { class: "muted", style: "font-size:12.5px" }, "Session will refresh automatically."),
    h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => onLogout?.() }, "Sign out"),
  );

  function showPasswordMode() {
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const curF = pwField("Current temporary password", "current_password", "Enter temporary password", "current-password");
    const newF = pwField("New password", "new_password", "At least 8 characters with letters & numbers", "new-password");
    const confF = pwField("Confirm new password", "confirm_password", "Re-enter new password", "new-password");

    const rLen = h("li", null, "At least 8 characters");
    const rLetter = h("li", null, "Contains at least one letter (A–Z)");
    const rDigit = h("li", null, "Contains at least one number (0–9)");
    const rDiff = h("li", null, "Different from current temporary password");
    const rMatch = h("li", null, "Matches confirmation field");
    const reqList = h("ul", { class: "req-list" }, rLen, rLetter, rDigit, rDiff, rMatch);

    function refreshRules() {
      const c = curF.input.value;
      const n = newF.input.value;
      const k = confF.input.value;
      rLen.classList.toggle("ok", n.length >= 8);
      rLetter.classList.toggle("ok", /[A-Za-z]/.test(n));
      rDigit.classList.toggle("ok", /\d/.test(n));
      rDiff.classList.toggle("ok", n.length > 0 && n !== c);
      rMatch.classList.toggle("ok", k.length > 0 && n === k);
    }
    [curF.input, newF.input, confF.input].forEach((el) => el.addEventListener("input", refreshRules));

    const submitBtn = h("button", { class: "btn btn-primary", type: "submit" }, "Change Password");

    const form = h("form", {
      onsubmit: async (e) => {
        e.preventDefault();
        errBox.hidden = true;
        const cur = curF.input.value;
        const npw = newF.input.value;
        const cpw = confF.input.value;
        if (!cur || !npw || !cpw) {
          errBox.textContent = "All password fields are required.";
          errBox.hidden = false;
          return;
        }
        if (npw.length < 8 || !/[A-Za-z]/.test(npw) || !/\d/.test(npw)) {
          errBox.textContent = "New password must be at least 8 characters and include at least one letter and one number.";
          errBox.hidden = false;
          return;
        }
        if (npw === cur) {
          errBox.textContent = "New password must be different from your current temporary password.";
          errBox.hidden = false;
          return;
        }
        if (npw !== cpw) {
          errBox.textContent = "New password and confirmation do not match.";
          errBox.hidden = false;
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = "Updating password…";
        try {
          const res = await api.changePassword(cur, npw);
          session.set(res.token);
          curF.input.value = "";
          newF.input.value = "";
          confF.input.value = "";
          toast("Account activated", "Password updated. Welcome to IntelliHR.", "ok");
          await onComplete(res);
        } catch (ex) {
          errBox.textContent = ex.message || "Could not update password.";
          errBox.hidden = false;
        } finally {
          submitBtn.disabled = false;
          submitBtn.textContent = "Change Password";
        }
      },
    },
      errBox,
      curF.wrap,
      newF.wrap,
      reqList,
      confF.wrap,
      submitBtn,
    );

    card.replaceChildren(
      h("div", { class: "auth-brand", html: `${logoMark("cp")}<span>Intelli<b>HR</b></span>` }),
      h("h1", null, "Password change required"),
      h("p", { class: "sub" }, "Set a personal password before accessing your workspace."),
      userChip,
      form,
      clientId ? h("button", {
        class: "btn btn-ghost btn-sm",
        type: "button",
        style: "width:100%;margin-top:10px",
        onclick: showActivationOptions,
      }, "← Back to activation options") : null,
      footerRow,
    );
  }

  function showActivationOptions() {
    let busy = false;
    const errBox = h("div", { class: "form-error", hidden: true, role: "alert" });
    const gWrap = h("div", { class: "gsi-btn-wrap" });
    const gStatus = h("div", { class: "muted", hidden: true, style: "font-size:12.5px;text-align:center;margin-top:4px" });
    const pwOptBtn = h("button", {
      class: "btn btn-ghost",
      type: "button",
      style: "width:100%",
      onclick: () => { if (!busy) showPasswordMode(); },
    }, "Create a password instead");

    async function handleGoogleActivate(credential) {
      if (busy) return;
      busy = true;
      errBox.hidden = true;
      pwOptBtn.disabled = true;
      gStatus.textContent = "Verifying and linking your Google account…";
      gStatus.hidden = false;
      try {
        const res = await api.googleActivate(credential);
        session.set(res.token);
        toast("Account activated", "Your Google account is now linked. Welcome to IntelliHR.", "ok");
        await onComplete(res);
      } catch (ex) {
        errBox.textContent = ex.message || "Could not link your Google account. You can try again or create a password instead.";
        errBox.hidden = false;
        gStatus.hidden = true;
        pwOptBtn.disabled = false;
        busy = false;
      }
    }

    const firstName = ((user?.name || "").trim().split(/\s+/)[0]) || "there";
    card.replaceChildren(
      h("div", { class: "auth-brand", html: `${logoMark("cp")}<span>Intelli<b>HR</b></span>` }),
      h("h1", null, "Activate your account"),
      h("p", { class: "sub" }, `Welcome, ${firstName}! Choose how you would like to activate your IntelliHR workspace.`),
      userChip,
      h("p", { class: "muted", style: "font-size:12.5px;margin-bottom:8px;line-height:1.45" },
        `Only the Google account matching your registered email (${user?.email || "your work email"}) can be linked. Once linked, your temporary password is disabled.`,
      ),
      gWrap,
      gStatus,
      errBox,
      h("div", { class: "auth-divider" }, "OR"),
      pwOptBtn,
      footerRow,
    );

    renderGoogleButton(gWrap, {
      clientId,
      text: "continue_with",
      loginHint: user?.email || "",
      onCredential: handleGoogleActivate,
      onUnavailable: (msg) => {
        gStatus.textContent = msg;
        gStatus.hidden = false;
      },
    });
  }

  if (clientId) {
    showActivationOptions();
  } else {
    showPasswordMode();
  }
}
