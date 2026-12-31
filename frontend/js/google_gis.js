// Minimal Google Identity Services (GIS) helper for IntelliHR.
// Lazy-loads the official GIS script only when GOOGLE_CLIENT_ID is configured.

let _gisPromise = null;

export function loadGoogleGis() {
  if (window.google?.accounts?.id) return Promise.resolve(true);
  if (_gisPromise) return _gisPromise;
  _gisPromise = new Promise((resolve) => {
    const existing = document.querySelector('script[src*="accounts.google.com/gsi/client"]');
    if (existing) {
      existing.addEventListener("load", () => resolve(Boolean(window.google?.accounts?.id)));
      existing.addEventListener("error", () => resolve(false));
      return;
    }
    const s = document.createElement("script");
    s.src = "https://accounts.google.com/gsi/client";
    s.async = true;
    s.defer = true;
    s.onload = () => resolve(Boolean(window.google?.accounts?.id));
    s.onerror = () => resolve(false);
    document.head.appendChild(s);
  });
  return _gisPromise;
}

/**
 * Render the official Google Sign-In button inside `container`.
 * Uses GIS callback mode (ID token verified server-side; no Client Secret or redirects).
 */
export async function renderGoogleButton(container, { clientId, text = "continue_with", loginHint = "", nonce = "", onCredential, onUnavailable }) {
  if (!clientId) return false;
  const ok = await loadGoogleGis();
  if (!ok || !window.google?.accounts?.id) {
    onUnavailable?.("Google Sign-In is temporarily unavailable. Please use your email and password.");
    return false;
  }
  try {
    window.google.accounts.id.initialize({
      client_id: clientId,
      callback: (response) => {
        if (response?.credential) {
          onCredential?.(response.credential);
        } else {
          onUnavailable?.("Google sign-in was cancelled or did not return a credential.");
        }
      },
      auto_select: false,
      cancel_on_tap_outside: true,
      ...(loginHint ? { login_hint: loginHint } : {}),
      ...(nonce ? { nonce } : {}),
    });
    container.replaceChildren();
    window.google.accounts.id.renderButton(container, {
      type: "standard",
      theme: "outline",
      size: "large",
      shape: "pill",
      text,
      width: Math.min(360, Math.max(240, container.clientWidth || 320)),
      logo_alignment: "left",
    });
    return true;
  } catch {
    onUnavailable?.("Google Sign-In could not be initialized. Please use your email and password.");
    return false;
  }
}
