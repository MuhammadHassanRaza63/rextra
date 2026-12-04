// ReXtra front end: upload queue, results kept in this browser, review drawer, Excel export.
const $ = (id) => document.getElementById(id);
// Session only: results live in sessionStorage, which the browser deletes when the tab closes.
const STORE_KEY = "rextra.session.v1";
const STATUS = { ready: "Ready", needs_review: "Check yellow", reviewed: "Reviewed", working: "Reading…", error: "Failed" };
const state = { docs: [], pending: [], selected: new Set(), current: null, dirty: false, cfg: { max_file_mb: 4, daily_limit: 25 } };

// ---------------------------------------------------------------- helpers
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (n) => n === null || n === undefined || n === "" ? "" :
  Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function toast(msg) {
  document.querySelector(".toast")?.remove();
  const el = Object.assign(document.createElement("div"), { className: "toast", textContent: msg });
  el.setAttribute("role", "status");
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function save() {
  try { sessionStorage.setItem(STORE_KEY, JSON.stringify(state.docs)); } catch (_) { /* memory only */ }
}
function load() {
  try {
    localStorage.removeItem("rextra.docs.v1");          // older versions kept history: wipe it
    state.docs = JSON.parse(sessionStorage.getItem(STORE_KEY) || "[]");
  } catch (_) { state.docs = []; }
}
function endSession() {
  state.docs = []; state.selected.clear(); state.pending = state.pending.filter(p => p.status === "working" && p.started);
  state.dirty = false;
  try { sessionStorage.removeItem(STORE_KEY); } catch (_) {}
}

function notice(html, kind = "warn") { $("notice").innerHTML = html ? `<div class="notice ${kind}">${html}</div>` : ""; }

async function post(path, body, asBlob = false) {
  const isForm = body instanceof FormData;
  const res = await fetch(path, {
    method: "POST", body: isForm ? body : JSON.stringify(body),
    headers: isForm ? {} : { "Content-Type": "application/json" },
  });
  if (!res.ok) {
    let msg = `Something went wrong (${res.status}). Try again.`;
    try { msg = (await res.json()).detail || msg; } catch (_) {
      if (res.status === 413) msg = `This file is too large. The limit is ${state.cfg.max_file_mb} MB.`;
    }
    const err = new Error(typeof msg === "string" ? msg : "Request failed."); err.status = res.status;
    err.retryAfter = Number(res.headers.get("Retry-After")) || 0; throw err;
  }
  return asBlob ? res.blob() : res.json();
}

// ---------------------------------------------------------------- init
(async function init() {
  load();
  $("yr").textContent = new Date().getFullYear();
  try {
    state.cfg = await (await fetch("/api/config")).json();
    document.querySelectorAll("[data-max-mb]").forEach(el => el.textContent = state.cfg.max_file_mb);
    document.querySelectorAll("[data-daily]").forEach(el => el.textContent = state.cfg.daily_limit);
    document.querySelectorAll("[data-support-email]").forEach(el => { el.href = `mailto:${state.cfg.support_email}`; });
  } catch (_) {}

  const bar = $("nav-bar");
  const onScroll = () => bar.classList.toggle("scrolled", scrollY > 10);
  addEventListener("scroll", onScroll, { passive: true }); onScroll();

  // Warn before leaving when there is work that hasn't been downloaded.
  addEventListener("beforeunload", e => {
    if (state.dirty && state.docs.length) { e.preventDefault(); e.returnValue = ""; }
  });

  setupUpload();
  setupLedger();
  setupDrawer();
  render();
})();

// ---------------------------------------------------------------- upload
function setupUpload() {
  const input = $("file"), drop = $("drop");
  input.addEventListener("change", () => { enqueue([...input.files]); input.value = ""; });

  // Allow dropping files anywhere on the page, highlight the hero drop area.
  let depth = 0;
  window.addEventListener("dragenter", e => { if ([...e.dataTransfer.types].includes("Files")) { depth++; drop.classList.add("drag"); } });
  window.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; drop.classList.remove("drag"); } });
  window.addEventListener("dragover", e => e.preventDefault());
  window.addEventListener("drop", e => {
    e.preventDefault(); depth = 0; drop.classList.remove("drag");
    if (e.dataTransfer.files.length) enqueue([...e.dataTransfer.files]);
  });
  $("closing-cta").addEventListener("click", e => { e.preventDefault(); input.click(); });
  document.querySelectorAll(".js-scan").forEach(b => b.addEventListener("click", () => {
    window.ReXtraScanner.open(files => enqueue(files, files.length > 1 && files.every(f => f.name.startsWith("scan-"))));
  }));
}

let running = 0;
const CONCURRENCY = 1;   // the free AI tier allows little parallel work; one at a time is faster overall

// Each file is its own document, unless asPages: then all files are pages of ONE document (live scan).
function enqueue(files, asPages = false) {
  if (!files.length) return;
  notice("");
  const groups = asPages ? [files] : files.map(f => [f]);
  for (const g of groups) {
    const item = { tmp: crypto.randomUUID(), filename: g[0].name + (g.length > 1 ? ` (+${g.length - 1} pages)` : ""), status: "working", files: g };
    const pdf = g.find(f => !f.type.startsWith("image/") && f.size > state.cfg.max_file_mb * 1024 * 1024);
    if (pdf) { item.status = "error"; item.error = `Larger than ${state.cfg.max_file_mb} MB`; }
    state.pending.unshift(item);
  }
  render();
  $("workspace").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  pump();
}

function pump() {
  while (running < CONCURRENCY) {
    const next = state.pending.find(p => p.status === "working" && !p.started);
    if (!next) return;
    next.started = true; running++;
    upload(next).finally(() => { running--; pump(); });
  }
}

// Phone photos are often 5-12 MB: shrink them in the browser first.
async function shrinkImage(file) {
  if (!file.type.startsWith("image/") || file.type === "image/gif" || file.size < 1.5 * 1024 * 1024) return file;
  try {
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, 2000 / Math.max(bmp.width, bmp.height));
    const c = Object.assign(document.createElement("canvas"), { width: Math.round(bmp.width * scale), height: Math.round(bmp.height * scale) });
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise(r => c.toBlob(r, "image/jpeg", 0.85));
    if (!blob || blob.size >= file.size) return file;
    return new File([blob], file.name.replace(/\.\w+$/, "") + ".jpg", { type: "image/jpeg" });
  } catch (_) { return file; }
}

async function upload(item) {
  try {
    const fd = new FormData();
    let size = 0;
    for (const f of item.files) {
      const file = await shrinkImage(f);
      size += file.size;
      fd.append("file", file, file.name);
    }
    if (size > state.cfg.max_file_mb * 1024 * 1024) throw new Error(`Larger than ${state.cfg.max_file_mb} MB`);
    const doc = await post("/api/extract", fd);
    doc.filename = item.filename;
    state.pending = state.pending.filter(p => p !== item);
    state.docs.unshift(doc); state.dirty = true; save();
  } catch (e) {
    if (e.status === 503 && (item.retries || 0) < 5) {      // AI rate limit: wait and retry automatically
      item.retries = (item.retries || 0) + 1;
      const wait = Math.min(60, e.retryAfter || 15);
      item.note = `The AI is busy. Retrying in ${wait}s…`;
      render();
      await new Promise(r => setTimeout(r, wait * 1000));
      item.note = "";
      return upload(item);
    }
    item.status = "error"; item.error = e.message;
    if (e.status === 429) {
      notice(esc(e.message), "warn");
      state.pending.filter(p => p.status === "working" && !p.started).forEach(p => { p.status = "error"; p.error = "Daily limit reached"; });
    }
  }
  render();
}

// ---------------------------------------------------------------- ledger
function setupLedger() {
  $("check-all").addEventListener("change", e => {
    state.selected = e.target.checked ? new Set(state.docs.map(d => d.id)) : new Set(); render();
  });
  $("rows").addEventListener("click", e => {
    const tr = e.target.closest("tr[data-id]");
    if (tr && e.target.matches("input[type=checkbox]")) {
      e.target.checked ? state.selected.add(tr.dataset.id) : state.selected.delete(tr.dataset.id);
      return renderFoot();
    }
    const dismiss = e.target.closest("[data-dismiss]");
    if (dismiss) { state.pending = state.pending.filter(p => p.tmp !== dismiss.dataset.dismiss); return render(); }
    if (tr) openDoc(tr.dataset.id);
  });
  $("rows").addEventListener("keydown", e => {
    const tr = e.target.closest("tr[data-id]");
    if (tr && e.key === "Enter" && e.target === tr) openDoc(tr.dataset.id);
  });
  $("export").addEventListener("click", () => {
    const docs = state.selected.size ? state.docs.filter(d => state.selected.has(d.id)) : state.docs;
    download(docs);
  });
  $("clear-all").addEventListener("click", () => {
    if (state.dirty && !confirm("End this session? All documents are deleted now. Download your Excel first if you need it.")) return;
    endSession(); render();
    toast("Session ended. Everything was deleted.");
  });
}

function render() {
  const rows = [];
  for (const p of state.pending) {
    rows.push(`<tr>
      <td></td>
      <td colspan="4" style="color:var(--ink-2)">${p.status === "error" ? esc(p.error) : esc(p.note || (p.started ? "Reading the document…" : "Waiting in line…"))}</td>
      <td><span class="status ${p.status}">${STATUS[p.status]}</span>${p.status === "error" ? ` <button class="x" data-dismiss="${p.tmp}" aria-label="Dismiss">✕</button>` : ""}</td>
      <td class="file">${esc(p.filename)}</td></tr>`);
  }
  for (const d of state.docs) {
    const t = (d.tables || []).reduce((a, b) => (b.rows.length > (a?.rows.length || 0) ? b : a), null);
    const name = d.vendor_name || t?.title || (d.document_type === "table" ? "Table" : "");
    const size = d.document_type === "table" && t ? `${t.rows.length} rows, ${t.columns.length} columns` : (d.invoice_number || (t ? `${t.rows.length} rows` : ""));
    rows.push(`<tr class="doc" data-id="${d.id}" tabindex="0">
      <td><input type="checkbox" aria-label="Select ${esc(name || d.filename)}" ${state.selected.has(d.id) ? "checked" : ""}></td>
      <td class="vendor">${esc(name) || '<span style="color:var(--ink-3)">Unknown vendor</span>'}</td>
      <td>${esc(size)}</td>
      <td class="num">${esc(d.invoice_date)}</td>
      <td class="amt">${d.total_amount != null ? `<span style="color:var(--ink-3);font-weight:500">${esc(d.currency || "")}</span> ${money(d.total_amount)}` : ""}</td>
      <td><span class="status ${d.status}">${STATUS[d.status] || d.status}</span></td>
      <td class="file">${esc(d.filename)}</td></tr>`);
  }
  $("rows").innerHTML = rows.length ? rows.join("") :
    `<tr><td colspan="7"><div class="empty"><strong>Nothing here yet</strong>Drop an invoice, receipt or table anywhere on this page, or scan one with your camera.</div></td></tr>`;
  $("check-all").checked = state.docs.length > 0 && state.selected.size === state.docs.length;
  $("clear-all").disabled = state.docs.length === 0;
  const n = state.docs.length;
  $("nav-count").textContent = n ? String(n) : "";
  renderFoot();
}

function renderFoot() {
  const n = state.docs.length, sel = state.selected.size;
  const flagged = state.docs.filter(d => d.status === "needs_review").length;
  $("export").disabled = n === 0;
  $("export").textContent = sel ? `Download ${sel} selected` : "Download Excel";
  $("ledger-foot").classList.toggle("hidden", n === 0);
  $("foot-left").textContent = `${n} document${n === 1 ? "" : "s"}` + (flagged ? `, ${flagged} to check` : "");
  const totals = {};
  for (const d of state.docs) if (d.total_amount != null) totals[d.currency || "?"] = (totals[d.currency || "?"] || 0) + Number(d.total_amount);
  $("foot-right").textContent = Object.entries(totals).map(([c, v]) => `${c} ${money(v)}`).join("   ");
  $("foot-right").className = "num";
}

async function download(docs) {
  if (!docs.length) return;
  try {
    const blob = await post("/api/export", { documents: docs }, true);
    const url = URL.createObjectURL(blob);
    const a = Object.assign(document.createElement("a"), { href: url, download: `ReXtra-${new Date().toISOString().slice(0, 10)}.xlsx` });
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    if (docs.length === state.docs.length) state.dirty = false;
    toast(`Downloaded ${docs.length} document${docs.length === 1 ? "" : "s"}`);
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- drawer
const FIELDS = ["vendor_name", "document_type", "vendor_tax_id", "invoice_number", "invoice_date", "due_date", "customer_name",
  "currency", "subtotal", "tax_amount", "discount", "total_amount", "payment_method", "vendor_address", "notes"];
const NUMERIC = new Set(["subtotal", "tax_amount", "discount", "total_amount"]);
let lastFocus = null;

function setupDrawer() {
  $("d-close").onclick = closeDrawer; $("scrim").onclick = closeDrawer;
  document.addEventListener("keydown", e => { if (e.key === "Escape" && state.current) closeDrawer(); });
  $("d-add").onclick = () => addItem({});
  $("d-items").addEventListener("click", e => { if (e.target.closest("[data-remove]")) e.target.closest("tr").remove(); });
  $("d-tables").addEventListener("click", e => {
    const add = e.target.closest("[data-add-row]");
    if (add) {
      const tb = add.closest(".grid-wrap").querySelector("tbody");
      const n = add.closest(".grid-wrap").querySelectorAll("thead input").length;
      const widths = add.closest(".grid-wrap").dataset.widths.split(",").map(Number);
      tb.insertAdjacentHTML("beforeend", gridRow(new Array(n).fill(""), tb.children.length, widths));
      tb.lastElementChild.querySelector("input")?.focus();
    }
    const del = e.target.closest("[data-del-row]");
    if (del) del.closest("tr").remove();
  });

  $("d-save").onclick = async () => {
    const btn = $("d-save"); btn.disabled = true;
    try {
      const checked = await post("/api/check", { ...state.current, ...readForm() });
      const i = state.docs.findIndex(d => d.id === checked.id);
      if (i >= 0) state.docs[i] = { ...state.docs[i], ...checked };
      state.dirty = true; save(); fill(state.docs[i]); render();
      toast(checked.warnings?.length ? "Saved. Some numbers still don't add up." : "Changes saved");
    } catch (e) { toast(e.message); }
    btn.disabled = false;
  };
  $("d-delete").onclick = () => {
    if (!confirm("Delete this document?")) return;
    state.docs = state.docs.filter(d => d.id !== state.current.id);
    state.selected.delete(state.current.id);
    save(); closeDrawer(); render(); toast("Document deleted");
  };
  $("d-export").onclick = () => download([{ ...state.current, ...readForm() }]);
}

function openDoc(id) {
  const doc = state.docs.find(d => d.id === id);
  if (!doc) return;
  lastFocus = document.activeElement;
  fill(doc);
  $("drawer").classList.remove("hidden"); $("scrim").classList.remove("hidden");
  document.body.style.overflow = "hidden";
  $("f-vendor_name").focus();
}

function closeDrawer() {
  $("drawer").classList.add("hidden"); $("scrim").classList.add("hidden");
  document.body.style.overflow = ""; state.current = null;
  lastFocus?.focus?.();
}

function fill(doc) {
  state.current = doc;
  const mainTable = (doc.tables || [])[0];
  $("d-title").textContent = doc.vendor_name || mainTable?.title || doc.filename;
  const conf = doc.confidence != null && doc.status !== "reviewed" ? `, ${Math.round(doc.confidence * 100)}% confident` : "";
  $("d-sub").textContent = `${doc.filename}${conf}`;
  const w = doc.warnings || [];
  $("d-warnings").innerHTML = w.length
    ? `<div class="notice warn"><b>Check the highlighted fields</b><ul style="margin:6px 0 0;padding-left:18px">${w.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>` : "";
  const flagged = new Set();
  const wt = w.join(" ").toLowerCase();
  if (wt.includes("subtotal")) flagged.add("subtotal");
  if (wt.includes("total")) flagged.add("total_amount");
  if (wt.includes("date not found")) flagged.add("invoice_date");
  for (const f of FIELDS) {
    const el = $("d-form").elements[f];
    el.value = doc[f] ?? "";
    el.classList.toggle("flag", flagged.has(f));
  }
  $("d-items").innerHTML = "";
  (doc.line_items || []).forEach(addItem);
  renderTables(doc.tables || []);
  $("d-invoice").open = doc.document_type !== "table";
  $("d-invoice").classList.toggle("hidden", doc.document_type === "table" && !doc.vendor_name && !doc.total_amount);
}

// Editable grid for each table: header cells and body cells are inputs.
function gridRow(cells, idx, widths = []) {
  return `<tr><td class="rn">${idx + 1}</td>${cells.map((c, i) => `<td><input value="${esc(c)}" aria-label="Cell" style="width:${widths[i] || 12}ch"></td>`).join("")}
    <td class="rn"><button type="button" class="x" data-del-row aria-label="Delete row">✕</button></td></tr>`;
}
function colWidths(t) {
  return t.columns.map((c, i) => Math.min(48, Math.max(8, String(c).length + 2, ...t.rows.map(r => String(r[i] ?? "").length + 2))));
}
function renderTables(tables) {
  $("d-tables").innerHTML = tables.map((t, ti) => { const w = colWidths(t); return `
    <div class="grid-wrap" data-ti="${ti}" data-widths="${w.join(",")}">
      <div class="grid-head">
        <input class="grid-title" value="${esc(t.title || "")}" placeholder="Table ${ti + 1}" aria-label="Table title">
        <span>${t.rows.length} rows, ${t.columns.length} columns</span>
      </div>
      <div class="grid-scroll"><table class="grid">
        <thead><tr><th class="rn">#</th>${t.columns.map((c, i) => `<th><input value="${esc(c)}" aria-label="Column name" style="width:${w[i]}ch"></th>`).join("")}<th class="rn"></th></tr></thead>
        <tbody>${t.rows.map((r, i) => gridRow(r, i, w)).join("")}</tbody>
      </table></div>
      <button type="button" class="btn btn-quiet btn-sm" data-add-row>+ Add a row</button>
    </div>`; }).join("");
}
function readTables() {
  return [...$("d-tables").querySelectorAll(".grid-wrap")].map(w => ({
    title: w.querySelector(".grid-title").value.trim() || null,
    columns: [...w.querySelectorAll("thead input")].map(i => i.value.trim()),
    rows: [...w.querySelectorAll("tbody tr")].map(tr => [...tr.querySelectorAll("td input")].map(i => i.value.trim())),
  }));
}

function addItem(it) {
  const tr = document.createElement("tr");
  tr.innerHTML = `
    <td><input data-k="description" value="${esc(it.description)}" aria-label="Description"></td>
    <td class="n"><input data-k="quantity" type="number" step="any" value="${it.quantity ?? ""}" aria-label="Quantity"></td>
    <td class="p"><input data-k="unit_price" type="number" step="any" value="${it.unit_price ?? ""}" aria-label="Unit price"></td>
    <td class="p"><input data-k="amount" type="number" step="any" value="${it.amount ?? ""}" aria-label="Amount"></td>
    <td><button type="button" class="x" data-remove aria-label="Remove line">✕</button></td>`;
  $("d-items").appendChild(tr);
}

function readForm() {
  const form = $("d-form"), out = {};
  for (const f of FIELDS) {
    const v = form.elements[f].value.trim();
    out[f] = v === "" ? null : NUMERIC.has(f) ? Number(v) : v;
  }
  out.line_items = [...$("d-items").querySelectorAll("tr")].map(tr => {
    const o = {};
    tr.querySelectorAll("input[data-k]").forEach(i => {
      const v = i.value.trim();
      o[i.dataset.k] = v === "" ? null : i.dataset.k === "description" ? v : Number(v);
    });
    return o;
  }).filter(o => o.description || o.amount != null);
  out.tables = readTables();
  return out;
}
