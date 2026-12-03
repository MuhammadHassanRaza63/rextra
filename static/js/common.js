// Shared helpers: config, Supabase client, authenticated API calls.
let _cfg = null;
let _sb = null;

async function getConfig() {
  if (!_cfg) _cfg = await (await fetch("/api/config")).json();
  return _cfg;
}

async function getSupabase() {
  if (_sb) return _sb;
  const cfg = await getConfig();
  _sb = window.supabase.createClient(cfg.supabase_url, cfg.supabase_anon_key, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true },
  });
  return _sb;
}

async function getSession() {
  const sb = await getSupabase();
  const { data } = await sb.auth.getSession();
  return data.session;
}

async function api(path, opts = {}) {
  const session = await getSession();
  if (!session) { location.href = "/login"; throw new Error("Not logged in"); }
  const headers = { Authorization: `Bearer ${session.access_token}`, ...(opts.headers || {}) };
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.json);
  }
  const res = await fetch(path, { ...opts, headers });
  if (res.status === 401) { location.href = "/login"; throw new Error("Session expired"); }
  if (!res.ok) {
    let msg = `Error ${res.status}`;
    try { msg = (await res.json()).detail || msg; } catch (_) {}
    const err = new Error(msg); err.status = res.status; throw err;
  }
  return res;
}

function toast(msg, ms = 3200) {
  const el = document.createElement("div");
  el.className = "toast"; el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function money(n, cur) {
  if (n === null || n === undefined || n === "") return "";
  const v = Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return cur ? `${cur} ${v}` : v;
}

async function applyBranding() {
  const cfg = await getConfig();
  document.querySelectorAll("[data-app-name]").forEach(el => (el.textContent = cfg.app_name));
  document.querySelectorAll("[data-support-email]").forEach(el => {
    el.textContent = cfg.support_email; if (el.tagName === "A") el.href = `mailto:${cfg.support_email}`;
  });
  if (document.title.includes("{app}")) document.title = document.title.replace("{app}", cfg.app_name);
}
