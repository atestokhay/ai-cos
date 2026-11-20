// The PWA's only connection to the backend. The session lives in an HttpOnly
// cookie the page cannot read; the CSRF token is kept in memory only.
import { getAssertion } from "./webauthn.js";

let csrf = "";
export function setCsrf(token) { csrf = token || ""; }

export class ApiError extends Error {
  constructor(status, body) {
    super((body && body.detail) || `HTTP ${status}`);
    this.status = status;
    this.code = (body && body.error) || "error";
    this.requestId = body && body.request_id;
  }
}

async function call(method, path, body) {
  if (method !== "GET" && !navigator.onLine) {
    // Actions, approvals included, are never queued offline (api-spec §4).
    throw new ApiError(0, { error: "offline", detail: "You are offline. Nothing was sent." });
  }
  const init = { method, credentials: "same-origin", headers: {} };
  if (method !== "GET") {
    init.headers["Content-Type"] = "application/json";
    init.headers["X-CSRF-Token"] = csrf;
    init.body = JSON.stringify(body || {});
  }
  const response = await fetch(path, init);
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) throw new ApiError(response.status, data);
  return data;
}

export const api = {
  get: (path) => call("GET", path),
  post: (path, body) => call("POST", path, body),
  put: (path, body) => call("PUT", path, body),
};

// Ask the server for a challenge bound to one action, sign it with a passkey
// and return the assertion to send with that action.
export async function stepUp(optionsPath, body) {
  const { challenge_id, options } = await api.post(optionsPath, body);
  const credential = await getAssertion(options);
  return { challenge_id, credential };
}
