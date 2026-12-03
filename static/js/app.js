// Dashboard logic: upload queue, document table, review drawer, Excel export.
const $ = (id) => document.getElementById(id);
const state = { docs: [], pending: [], selected: new Set(), current: null, cfg: null };
const STATUS_LABEL = { ready: "Ready", needs_review: "Needs review", reviewed: "Reviewed", processing: "Processing", error: "Failed" };

(async function init() {
  applyBranding();
  if (!(await getSession())) return location.replace("/login");
  state.cfg = await getConfig();
  $("maxmb").textContent = state.cfg.max_file_mb;

  const plan = new URLSearchParams(location.search).get("plan");
  if (plan && state.cfg.checkout?.[plan]) {
    $("banner").innerHTML = `<div class="alert alert-ok">Ready to upgrade? <a href="${esc(state.cfg.checkout[plan])}" target="_blank" rel="noopener"><b>Complete your ${esc(plan)} plan checkout →</b></a></div>`;
  }

  $("logout").onclick = async () => { await (await getSupabase()).auth.signOut(); location.replace("/"); };
  setupDropzone();
  setupTable();
  setupDrawer();
  await Promise.all([loadUsage(), loadDocs()]);
})();

// ---------------------------------------------------------------- usage
async function loadUsage() {
  try {
    const u = await (await api("/api/me")).json();
    state.usage = u;
    $("usage-text").textContent = `${u.used} / ${u.limit} docs · ${u.plan}`;
    $("usage-bar").style.width = Math.min(100, (u.used / u.limit) * 100) + "%";
    $("upgrade").classList.toggle("hidden", u.plan === "pro");
  } catch (e) { console.error(e); }
}

// ---------------------------------------------------------------- upload
function setupDropzone() {
  const dz = $("dropzone"), input = $("file");
  dz.onclick = () => input.click();
  input.onchange = () => { enqueue([...input.files]); input.value = ""; };
  ["dragenter", "dragover"].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add("drag"); }));
  ["dragleave", "drop"].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove("drag"); }));
  dz.addEventListener("drop", e => enqueue([...e.dataTransfer.files]));
}

let running = 0;
const CONCURRENCY = 2;

function enqueue(files) {
  for (const f of files) {
    const item = { tmpId: crypto.randomUUID(), filename: f.name, status: "processing", file: f };
    if (!f.type.startsWith("image/") && f.size > state.cfg.max_file_mb * 1024 * 1024) { item.status = "error"; item.error = `File is larger than ${state.cfg.max_file_mb} MB`; }
    state.pending.unshift(item);
  }
  render();
  pump();
}

function pump() {
  while (running < CONCURRENCY) {
    const next = state.pending.find(p => p.status === "processing" && !p.started);
    if (!next) return;
    next.started = true; running++;
    upload(next).finally(() => { running--; pump(); });
  }
}

// Phone photos are often 5-12 MB. Shrink them in the browser before upload:
// faster uploads and they stay under the server's request size limit.
async function shrinkImage(file) {
  if (!file.type.startsWith("image/") || file.type === "image/gif" || file.size < 1.5 * 1024 * 1024) return file;
  try {
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, 2000 / Math.max(bmp.width, bmp.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bmp.width * scale); canvas.height = Math.round(bmp.height * scale);
    canvas.getContext("2d").drawImage(bmp, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(r => canvas.toBlob(r, "image/jpeg", 0.85));
    if (!blob || blob.size >= file.size) return file;
    return new File([blob], file.name.replace(/\.\w+$/, "") + ".jpg", { type: "image/jpeg" });
  } catch (_) { return file; }
}

async function upload(item) {
  const fd = new FormData();
  const file = await shrinkImage(item.file);
  if (file.size > state.cfg.max_file_mb * 1024 * 1024) {
    item.status = "error"; item.error = `File is larger than ${state.cfg.max_file_mb} MB`; render(); return;
  }
  fd.append("file", file, file.name);
  try {
    const doc = await (await api("/api/extract", { method: "POST", body: fd })).json();
    state.pending = state.pending.filter(p => p !== item);
    state.docs.unshift(doc);
    loadUsage();
  } catch (e) {
    item.status = "error"; item.error = e.message;
    if (e.status === 402) {
      $("banner").innerHTML = `<div class="alert alert-warn">${esc(e.message)} <a href="/#pricing"><b>See plans →</b></a></div>`;
      state.pending.filter(p => p.status === "processing" && !p.started).forEach(p => { p.status = "error"; p.error = "Monthly limit reached"; });
    }
  }
  render();
}

// ---------------------------------------------------------------- table
async function loadDocs() {
  state.docs = await (await api("/api/documents")).json();
  render();
}

function setupTable() {
  $("check-all").onchange = (e) => {
    state.selected = e.target.checked ? new Set(state.docs.map(d => d.id)) : new Set();
    render();
  };
  $("rows").addEventListener("click", (e) => {
    const cb = e.target.closest("input[type=checkbox]");
    const tr = e.target.closest("tr[data-id]");
    if (!tr) return;
    if (cb) {
      cb.checked ? state.selected.add(tr.dataset.id) : state.selected.delete(tr.dataset.id);
      $("export-selected").disabled = state.selected.size === 0;
      return;
    }
    openDoc(tr.dataset.id);
  });
  $("export-all").onclick = () => download("/api/export.xlsx");
  $("export-selected").onclick = () => download(`/api/export.xlsx?ids=${[...state.selected].join(",")}`);
}

function render() {
  const rows = [];
  for (const p of state.pending) {
    rows.push(`<tr><td></td><td>${esc(p.filename)}</td>
      <td colspan="4" class="muted small">${p.status === "error" ? esc(p.error) : '<span class="spinner"></span> Reading document…'}</td>
      <td><span class="pill pill-${p.status}">${STATUS_LABEL[p.status]}</span></td></tr>`);
  }
  for (const d of state.docs) {
    rows.push(`<tr class="clickable" data-id="${d.id}">
      <td><input type="checkbox" style="width:auto" ${state.selected.has(d.id) ? "checked" : ""}></td>
      <td>${esc(d.filename)}</td>
      <td>${esc(d.vendor_name) || '<span class="muted">-</span>'}</td>
      <td>${esc(d.invoice_number)}</td>
      <td>${esc(d.invoice_date)}</td>
      <td class="num">${esc(money(d.total_amount, d.currency))}</td>
      <td><span class="pill pill-${d.status}">${STATUS_LABEL[d.status] || d.status}</span></td></tr>`);
  }
  $("rows").innerHTML = rows.length ? rows.join("")
    : `<tr><td colspan="7" class="empty">No documents yet. Drop your first invoice above. It takes about 10 seconds.</td></tr>`;
  $("export-all").disabled = state.docs.length === 0;
  $("export-selected").disabled = state.selected.size === 0;
}

async function download(path) {
  try {
    const blob = await (await api(path)).blob();
    const url = URL.createObjectURL(blob);
    const a = Object.assign(document.createElement("a"), { href: url, download: `${state.cfg.app_name}-${new Date().toISOString().slice(0, 10)}.xlsx` });
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- drawer
const FIELDS = ["document_type", "currency", "vendor_name", "vendor_tax_id", "customer_name", "invoice_number",
  "invoice_date", "due_date", "subtotal", "tax_amount", "discount", "total_amount", "payment_method", "vendor_address", "notes"];
const NUMERIC = new Set(["subtotal", "tax_amount", "discount", "total_amount"]);

function setupDrawer() {
  const close = () => { $("drawer").classList.add("hidden"); $("overlay").classList.add("hidden"); state.current = null; };
  $("d-close").onclick = close; $("overlay").onclick = close;
  document.addEventListener("keydown", e => { if (e.key === "Escape") close(); });
  $("d-add-item").onclick = () => addItemRow({});
  $("d-items").addEventListener("click", e => { if (e.target.dataset.remove !== undefined) e.target.closest("tr").remove(); });

  $("d-save").onclick = async () => {
    const btn = $("d-save"); btn.disabled = true;
    try {
      const updated = await (await api(`/api/documents/${state.current.id}`, { method: "PATCH", json: readForm() })).json();
      const i = state.docs.findIndex(d => d.id === updated.id);
      if (i >= 0) state.docs[i] = updated;
      fillDrawer(updated); render(); toast("Saved ✓");
    } catch (e) { toast(e.message); }
    btn.disabled = false;
  };
  $("d-delete").onclick = async () => {
    if (!confirm("Delete this document's data? This cannot be undone.")) return;
    try {
      await api(`/api/documents/${state.current.id}`, { method: "DELETE" });
      state.docs = state.docs.filter(d => d.id !== state.current.id);
      state.selected.delete(state.current.id);
      close(); render(); toast("Deleted");
    } catch (e) { toast(e.message); }
  };
  $("d-export").onclick = () => download(`/api/export.xlsx?ids=${state.current.id}`);
}

async function openDoc(id) {
  try {
    const doc = await (await api(`/api/documents/${id}`)).json();
    fillDrawer(doc);
    $("drawer").classList.remove("hidden"); $("overlay").classList.remove("hidden");
  } catch (e) { toast(e.message); }
}

function fillDrawer(doc) {
  state.current = doc;
  $("d-title").textContent = doc.vendor_name || doc.filename;
  $("d-sub").textContent = `${doc.filename} · ${STATUS_LABEL[doc.status] || doc.status}` +
    (doc.confidence != null && doc.status !== "reviewed" ? ` · ${Math.round(doc.confidence * 100)}% confidence` : "");
  const w = doc.warnings || [];
  $("d-warnings").innerHTML = w.length ? `<div class="alert alert-warn"><b>Please check:</b><ul style="margin:6px 0 0;padding-left:18px">${w.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>` : "";
  const form = $("d-form");
  for (const f of FIELDS) form.elements[f].value = doc[f] ?? "";
  $("d-items").innerHTML = "";
  (doc.line_items || []).forEach(addItemRow);
}

function addItemRow(it) {
  const tr = document.createElement("tr");
  tr.innerHTML = `
    <td><input data-k="description" value="${esc(it.description)}" style="min-width:220px"></td>
    <td><input data-k="quantity" type="number" step="any" value="${it.quantity ?? ""}" style="width:70px"></td>
    <td><input data-k="unit_price" type="number" step="any" value="${it.unit_price ?? ""}" style="width:100px"></td>
    <td><input data-k="amount" type="number" step="any" value="${it.amount ?? ""}" style="width:110px"></td>
    <td><button type="button" class="btn btn-ghost btn-sm" data-remove>✕</button></td>`;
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
  return out;
}
