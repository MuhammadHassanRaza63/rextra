// ReXtra live scanner: camera viewfinder with quality hints, auto-capture, crop + enhance, multi-page.
(function () {
  const MAX_PAGES = 3;
  const S = { stream: null, track: null, timer: null, pages: [], onDone: null, auto: true, enhance: true,
              steady: 0, last: null, cooldownUntil: 0, torch: false };
  const el = (id) => document.getElementById(id);

  function supported() { return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia); }

  async function open(onDone) {
    S.onDone = onDone; S.pages = []; S.steady = 0; S.last = null;
    renderPages();
    el("scan").classList.remove("hidden");
    document.body.style.overflow = "hidden";
    setHint("Starting camera…", "");
    if (!supported()) return fallback("This browser can't open the camera here.");
    try {
      S.stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } },
      });
    } catch (e) {
      return fallback(e && e.name === "NotAllowedError"
        ? "Camera permission was blocked. Allow camera access in your browser, or take a photo instead."
        : "No camera was found. You can take or choose a photo instead.");
    }
    const v = el("scan-video");
    v.srcObject = S.stream;
    await v.play().catch(() => {});
    S.track = S.stream.getVideoTracks()[0];
    const caps = S.track.getCapabilities ? S.track.getCapabilities() : {};
    el("scan-torch").classList.toggle("hidden", !caps.torch);
    el("scan-fallback").classList.add("hidden");
    el("scan-stage").classList.remove("hidden");
    S.timer = setInterval(analyse, 280);
  }

  function close() {
    clearInterval(S.timer); S.timer = null;
    if (S.stream) S.stream.getTracks().forEach(t => t.stop());
    S.stream = null; S.track = null; S.torch = false;
    el("scan").classList.add("hidden");
    document.body.style.overflow = "";
  }

  function fallback(msg) {
    el("scan-stage").classList.add("hidden");
    el("scan-fallback").classList.remove("hidden");
    el("scan-fallback-msg").textContent = msg;
  }

  function setHint(text, kind) {
    const h = el("scan-hint");
    h.textContent = text; h.dataset.kind = kind || "";
    el("scan-frame").dataset.kind = kind || "";
  }

  // Where the guide frame sits in the video's own pixels (video is shown with object-fit: cover).
  function guideRect() {
    const v = el("scan-video"), box = el("scan-stage").getBoundingClientRect(), g = el("scan-frame").getBoundingClientRect();
    const vw = v.videoWidth, vh = v.videoHeight;
    const scale = Math.max(box.width / vw, box.height / vh);
    const ox = (box.width - vw * scale) / 2, oy = (box.height - vh * scale) / 2;
    let sx = (g.left - box.left - ox) / scale, sy = (g.top - box.top - oy) / scale;
    let sw = g.width / scale, sh = g.height / scale;
    sx = Math.max(0, sx); sy = Math.max(0, sy);
    sw = Math.min(vw - sx, sw); sh = Math.min(vh - sy, sh);
    return { sx, sy, sw, sh };
  }

  // Live checks on a small copy of the frame: brightness, sharpness, steadiness.
  const probe = document.createElement("canvas");
  function analyse() {
    const v = el("scan-video");
    if (!v.videoWidth || S.pages.length >= MAX_PAGES) return;
    const { sx, sy, sw, sh } = guideRect();
    const W = 160, H = Math.max(40, Math.round(W * sh / sw));
    probe.width = W; probe.height = H;
    const c = probe.getContext("2d", { willReadFrequently: true });
    c.drawImage(v, sx, sy, sw, sh, 0, 0, W, H);
    const d = c.getImageData(0, 0, W, H).data;
    const g = new Float32Array(W * H);
    let sum = 0;
    for (let i = 0, j = 0; i < d.length; i += 4, j++) { g[j] = d[i] * .299 + d[i + 1] * .587 + d[i + 2] * .114; sum += g[j]; }
    const mean = sum / g.length;
    let lap = 0, lapSq = 0, n = 0;
    for (let y = 1; y < H - 1; y++) for (let x = 1; x < W - 1; x++) {
      const k = y * W + x;
      const l = 4 * g[k] - g[k - 1] - g[k + 1] - g[k - W] - g[k + W];
      lap += l; lapSq += l * l; n++;
    }
    const sharp = lapSq / n - (lap / n) ** 2;
    let diff = 0;
    if (S.last && S.last.length === g.length) { for (let k = 0; k < g.length; k += 4) diff += Math.abs(g[k] - S.last[k]); diff /= g.length / 4; }
    S.last = g;

    if (mean < 55) { S.steady = 0; return setHint(S.track && el("scan-torch").offsetParent ? "Too dark. Turn on the light." : "Too dark. Move to a brighter spot.", "bad"); }
    if (mean > 235) { S.steady = 0; return setHint("Too bright. Avoid glare on the paper.", "bad"); }
    if (sharp < 90) { S.steady = 0; return setHint("Bring the document into the frame and hold steady.", "wait"); }
    if (diff > 6) { S.steady = 0; return setHint("Hold steady…", "wait"); }

    S.steady++;
    if (S.auto && Date.now() > S.cooldownUntil) {
      setHint(S.steady >= 3 ? "Capturing…" : "Looks good. Keep still…", "good");
      if (S.steady >= 4) capture();
    } else {
      setHint(S.auto ? "Next page: turn the page or move to the next sheet." : "Looks good. Tap the button to capture.", "good");
    }
  }

  function capture() {
    const v = el("scan-video");
    if (!v.videoWidth || S.pages.length >= MAX_PAGES) return;
    const { sx, sy, sw, sh } = guideRect();
    const scale = Math.min(1, 2000 / Math.max(sw, sh));
    const c = document.createElement("canvas");
    c.width = Math.round(sw * scale); c.height = Math.round(sh * scale);
    const ctx = c.getContext("2d");
    ctx.drawImage(v, sx, sy, sw, sh, 0, 0, c.width, c.height);
    if (S.enhance) enhance(ctx, c.width, c.height);
    c.toBlob(blob => {
      if (!blob) return;
      S.pages.push({ blob, url: URL.createObjectURL(blob) });
      renderPages();
      flash();
      S.steady = 0; S.cooldownUntil = Date.now() + 2500;
      if (S.pages.length >= MAX_PAGES) setHint(`That's ${MAX_PAGES} pages, the most per document. Tap Done.`, "good");
    }, "image/jpeg", 0.9);
  }

  // Auto-levels: stretch the darkest 1% to black and brightest 1% to white, per channel. Makes paper white, ink dark.
  function enhance(ctx, w, h) {
    const img = ctx.getImageData(0, 0, w, h), d = img.data;
    const hist = [new Uint32Array(256), new Uint32Array(256), new Uint32Array(256)];
    for (let i = 0; i < d.length; i += 4) { hist[0][d[i]]++; hist[1][d[i + 1]]++; hist[2][d[i + 2]]++; }
    const total = w * h, lo = [], hi = [];
    for (let ch = 0; ch < 3; ch++) {
      let acc = 0, a = 0, b = 255;
      for (let x = 0; x < 256; x++) { acc += hist[ch][x]; if (acc > total * .01) { a = x; break; } }
      acc = 0;
      for (let x = 255; x >= 0; x--) { acc += hist[ch][x]; if (acc > total * .04) { b = x; break; } }
      lo[ch] = a; hi[ch] = Math.max(a + 40, b);
    }
    const lut = [0, 1, 2].map(ch => { const t = new Uint8ClampedArray(256); for (let x = 0; x < 256; x++) t[x] = Math.pow(Math.min(1, Math.max(0, (x - lo[ch]) / (hi[ch] - lo[ch]))), 1.1) * 255; return t; });
    for (let i = 0; i < d.length; i += 4) { d[i] = lut[0][d[i]]; d[i + 1] = lut[1][d[i + 1]]; d[i + 2] = lut[2][d[i + 2]]; }
    ctx.putImageData(img, 0, 0);
  }

  function flash() {
    const f = el("scan-flash");
    f.classList.remove("on"); void f.offsetWidth; f.classList.add("on");
    if (navigator.vibrate) navigator.vibrate(40);
  }

  function renderPages() {
    const strip = el("scan-pages");
    strip.innerHTML = S.pages.map((p, i) => `
      <div class="scan-thumb"><img src="${p.url}" alt="Page ${i + 1}"><span>${i + 1}</span>
      <button type="button" data-del="${i}" aria-label="Remove page ${i + 1}">✕</button></div>`).join("");
    el("scan-done").disabled = S.pages.length === 0;
    el("scan-done").textContent = S.pages.length ? `Done (${S.pages.length} page${S.pages.length > 1 ? "s" : ""})` : "Done";
    el("scan-count").textContent = `${S.pages.length} / ${MAX_PAGES} pages`;
  }

  function finish() {
    const stamp = new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-");
    const files = S.pages.map((p, i) => new File([p.blob], `scan-${stamp}${S.pages.length > 1 ? `-p${i + 1}` : ""}.jpg`, { type: "image/jpeg" }));
    S.pages.forEach(p => URL.revokeObjectURL(p.url));
    const cb = S.onDone;
    close();
    if (files.length && cb) cb(files);
  }

  document.addEventListener("DOMContentLoaded", () => {
    el("scan-close").onclick = () => { S.pages.forEach(p => URL.revokeObjectURL(p.url)); close(); };
    el("scan-shutter").onclick = capture;
    el("scan-done").onclick = finish;
    el("scan-auto").onchange = (e) => { S.auto = e.target.checked; S.steady = 0; };
    el("scan-enhance").onchange = (e) => { S.enhance = e.target.checked; };
    el("scan-torch").onclick = async () => {
      if (!S.track) return;
      S.torch = !S.torch;
      try { await S.track.applyConstraints({ advanced: [{ torch: S.torch }] }); } catch (_) { S.torch = false; }
      el("scan-torch").classList.toggle("on", S.torch);
    };
    el("scan-pages").addEventListener("click", (e) => {
      const b = e.target.closest("[data-del]");
      if (!b) return;
      const [p] = S.pages.splice(Number(b.dataset.del), 1);
      URL.revokeObjectURL(p.url); renderPages();
    });
    el("scan-photo-input").addEventListener("change", (e) => {
      const files = [...e.target.files]; e.target.value = "";
      const cb = S.onDone; close();
      if (files.length && cb) cb(files);
    });
    document.addEventListener("keydown", (e) => {
      if (el("scan").classList.contains("hidden")) return;
      if (e.key === "Escape") el("scan-close").click();
      if (e.key === " " && document.activeElement?.tagName !== "INPUT") { e.preventDefault(); capture(); }
    });
  });

  window.ReXtraScanner = { open, close };
})();
