// With AUTH_SSO_AUTO_LOGIN on, the login page would send someone who just signed
// out straight back through the identity provider, which still has a session and
// signs them in again. Remember the sign-out for this tab until the next sign-in.
// sessionStorage carries it across reloads; the in-memory copy keeps it for this
// page load when storage is unavailable (some privacy modes).
const SUPPRESS_KEY = "reclaimerr-sso-auto-login-suppressed";

let suppressed = false;

export const setSsoAutoLoginSuppressed = (value: boolean): void => {
  suppressed = value;
  try {
    if (value) sessionStorage.setItem(SUPPRESS_KEY, "1");
    else sessionStorage.removeItem(SUPPRESS_KEY);
  } catch {
    // storage unavailable: the in-memory copy still covers this page load
  }
};

export const isSsoAutoLoginSuppressed = (): boolean => {
  if (suppressed) return true;
  try {
    return sessionStorage.getItem(SUPPRESS_KEY) === "1";
  } catch {
    return false;
  }
};
