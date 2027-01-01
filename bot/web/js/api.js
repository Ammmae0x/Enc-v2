import { refresh } from "./router.js";
import { DASHBOARD_PRIVACY, dashboardPrivacyProjection, dashboardPrivacyText } from "./store.js";
import { $, toast } from "./ui.js";

// HTTP Client
const SAFE_ERROR_CODES = new Set([
 "authorization_required","unauthorized_source","invalid_profile","session_expired",
 "session_revoked","session_limit_reached","session_not_found","job_mismatch",
 "origin_mismatch","replay_unavailable","forbidden","invalid_request","auth_blocked",
 "unsupported","live","height","disk","failed"
]);
async function req(path, body, signal) {
 const opts = body instanceof FormData ? { method: "POST", headers: { "X-Enc-Dashboard": "1" }, body } : body ? { method: "POST", headers: { "Content-Type": "application/json", "X-Enc-Dashboard": "1" }, body: JSON.stringify(body) } : {};
 if (signal) opts.signal = signal;
 const res = await fetch(path, opts);
 if (res.status === 401) { location.replace("/login"); throw new Error("Session expired"); }
 let data = null;
 try { data = await res.json(); } catch (_) {}
 if (!res.ok) {
  const fallback = res.status === 409 ? "The dashboard state changed." : `Request failed (${res.status})`;
  const detail = data?.error;
  const isSafeEnum = typeof detail === "string" && SAFE_ERROR_CODES.has(detail);
  const message = DASHBOARD_PRIVACY.dashboard_hide_filenames && detail && !isSafeEnum
   ? fallback + " (details hidden)"
   : dashboardPrivacyText(detail, false, DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges) || fallback;
  throw Object.assign(new Error(message), { status: res.status, code: isSafeEnum ? detail : undefined });
 }
 return dashboardPrivacyProjection(path, data);
}
async function reqSnapshot(path, signal) {
 // Background dashboard reads must not lose their polling cadence to a
 // stalled mobile/network request. Keep mutation and other action requests unchanged.
 const aborted = () => Object.assign(new Error("Snapshot interrupted"), { name: "AbortError" });
 if (signal?.aborted) throw aborted();
 const local = new AbortController();
 let timedOut = false, onAbort;
 const stopped = new Promise((_, reject) => {
  onAbort = () => reject(aborted());
  local.signal.addEventListener("abort", onAbort, { once: true });
 });
 const relayAbort = () => local.abort();
 signal?.addEventListener("abort", relayAbort, { once: true });
 const deadline = setTimeout(() => { timedOut = true; local.abort(); }, 20000);
 try {
  return await Promise.race([req(path, undefined, local.signal), stopped]);
 } catch (error) {
  if (timedOut) throw new Error("Dashboard update timed out");
  throw error;
 } finally {
  clearTimeout(deadline);
  local.signal.removeEventListener("abort", onAbort);
  signal?.removeEventListener("abort", relayAbort);
 }
}
async function mutate(path, body = {}, msg = null) {
 let res;
 try {
  res = await req(path, body);
 } catch (error) {
  if (error.status !== 409) throw error;
  await refresh(false, true);
  throw Object.assign(new Error("The dashboard refreshed. Review the updated state and try again."), {status: 409});
 }
 if (msg) toast(msg, "ok");
 await refresh(false, true);
 return res;
}
// Chrome & Nav

function getApiKey() {
 try { return sessionStorage.getItem("enc_api_key") || ""; } catch (_) { return ""; }
}

function setApiKey(key) {
 try {
  const clean = String(key || "").trim();
  if (clean) sessionStorage.setItem("enc_api_key", clean);
  else sessionStorage.removeItem("enc_api_key");
 } catch (_) {}
}

function authHeaders(base = {}) {
 const headers = { ...base };
 const key = getApiKey();
 if (key) headers.Authorization = "Bearer " + key;
 return headers;
}

async function exchangeTelegramInitData(initData) {
 if (!initData) return false;
 const res = await fetch("/api/auth/telegram", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-Enc-Dashboard": "1" },
  body: JSON.stringify({ init_data: initData, remember: true }),
 });
 return res.ok;
}

export { req, reqSnapshot, mutate, getApiKey, setApiKey, authHeaders, exchangeTelegramInitData };
