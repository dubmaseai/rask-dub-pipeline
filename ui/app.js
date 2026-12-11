/* Review Studio front-end: plain JS, no build step, no external deps. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

let STATE = null;
let currentChunk = "all";
let activeSeg = null;          // segment id of the last interacted card
let nowPlaying = null;         // {kind:'seg'|'chunk', key, title}
const peaksCache = new Map();  // url -> {peaks, duration}

const audio = new Audio();
audio.preload = "auto";
audio.crossOrigin = "anonymous";
let audioCtx = null;
const getCtx = () => (audioCtx ||= new (window.AudioContext || window.webkitAudioContext)());

/* ------------------------------------------------------------------ utils */
const fmt = (s) => {
  s = Math.max(0, s || 0);
  const m = Math.floor(s / 60);
  const sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, "0")}`;
};
const tc = (s) => {
  s = Math.max(0, s || 0);
  const m = Math.floor(s / 60);
  const sec = (s % 60).toFixed(2).padStart(5, "0");
  return `${String(m).padStart(2, "0")}:${sec}`;
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { const j = await res.json(); msg = j.detail || JSON.stringify(j); } catch (e) {}
    throw new Error(msg);
  }
  return res.status === 204 ? null : res.json();
}

function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

/* ------------------------------------------------------------------ peaks */
/* Free tunnels (ngrok / trycloudflare) choke on many parallel requests, so
   peak loading is queued two at a time and retried once. */
const peakQueue = [];
let peakRunning = 0;
function queued(fn) {
  return new Promise((resolve, reject) => {
    peakQueue.push({ fn, resolve, reject });
    pump();
  });
}
function pump() {
  while (peakRunning < 2 && peakQueue.length) {
    const job = peakQueue.shift();
    peakRunning++;
    job.fn().then(job.resolve, job.reject).finally(() => {
      peakRunning--;
      setTimeout(pump, 120);
    });
  }
}

async function fetchBuf(url) {
  for (let attempt = 0; ; attempt++) {
    try {
      const res = await fetch(url, { cache: "force-cache" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      return await res.arrayBuffer();
    } catch (e) {
      if (attempt >= 2) throw e;
      await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
    }
  }
}

async function getPeaks(url) {
  if (peaksCache.has(url)) return peaksCache.get(url);
  const buf = await queued(() => fetchBuf(url));
  const decoded = await getCtx().decodeAudioData(buf);
  const ch = decoded.getChannelData(0);
  const buckets = 90;
  const step = Math.floor(ch.length / buckets) || 1;
  const peaks = new Array(buckets).fill(0);
  for (let b = 0; b < buckets; b++) {
    let max = 0;
    const start = b * step;
    for (let i = 0; i < step; i += 8) max = Math.max(max, Math.abs(ch[start + i] || 0));
    peaks[b] = max;
  }
  const norm = Math.max(...peaks) || 1;
  const data = { peaks: peaks.map((p) => p / norm), duration: decoded.duration };
  peaksCache.set(url, data);
  return data;
}

function paint(canvas, peaks, progress = 0, color = "#7c5cff", dim = "rgba(255,255,255,.16)") {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = canvas.clientHeight || 40;
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  const c = canvas.getContext("2d");
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, w, h);
  const n = peaks.length;
  const bw = w / n;
  for (let i = 0; i < n; i++) {
    const bh = Math.max(2, peaks[i] * (h - 3));
    const x = i * bw;
    c.fillStyle = i / n <= progress ? color : dim;
    const r = Math.min(bw * 0.34, 2);
    c.beginPath();
    c.roundRect(x + bw * 0.16, (h - bh) / 2, Math.max(1, bw * 0.68), bh, r);
    c.fill();
  }
}

/* ------------------------------------------------------------------- play */
async function loadPeaksInto(canvas, url, markupProgressGetter) {
  try {
    const { peaks } = await getPeaks(url);
    const draw = () => paint(canvas, peaks, markupProgressGetter ? markupProgressGetter() : 0);
    canvas._draw = draw;
    draw();
  } catch (e) { /* keep silent */ }
}

function stopPlayback() {
  audio.pause();
  nowPlaying = null;
  $("#dock-play").textContent = "▶";
  $$(".seg.playing").forEach((el) => el.classList.remove("playing"));
  const dock = $("#dock-wave");
  if (dock._draw) { const p = peaksCache.get(dock._src); if (p) paint(dock, p.peaks, 0, "#22d3ee"); }
  $("#dock-title").textContent = "چیزی انتخاب نشده";
}

async function playUrl(url, title, key, kind = "seg") {
  if (nowPlaying && nowPlaying.key === key && !audio.paused) { stopPlayback(); return; }
  $("#dock-title").textContent = title;
  audio.src = url;
  audio.playbackRate = currentRate;
  try { await audio.play(); } catch (e) { toast("پخش ممکن نشد: " + e.message, "err"); return; }
  $("#dock-play").textContent = "❚❚";
  nowPlaying = { kind, key, title };
  $$(".seg.playing").forEach((el) => el.classList.remove("playing"));
  if (kind === "seg") {
    const card = $(`.seg[data-id="${key}"]`);
    if (card) card.classList.add("playing");
  }
  const dock = $("#dock-wave");
  dock._src = url;
  const info = peaksCache.get(url);
  if (info) paint(dock, info.peaks, 0, "#22d3ee");
  else {
    const got = await getPeaks(url);
    if (dock._src === url) paint(dock, got.peaks, 0, "#22d3ee");
  }
}

audio.addEventListener("ended", stopPlayback);

/* A flaky tunnel may drop the first media request; retry once. */
const audioRetries = new Map();
audio.addEventListener("error", () => {
  if (!nowPlaying) return;
  const key = nowPlaying.key;
  const n = audioRetries.get(key) || 0;
  if (n >= 2) { toast("پخش صدا از تونل ناموفق بود — دوباره تلاش کن", "err"); return; }
  audioRetries.set(key, n + 1);
  const url = audio.src.split("&r=")[0];
  setTimeout(() => {
    audio.src = url + "&r=" + (n + 1);
    audio.playbackRate = currentRate;
    audio.play().catch(() => {});
  }, 350 * (n + 1));
});
audio.addEventListener("timeupdate", () => {
  $("#dock-time").textContent = fmt(audio.currentTime);
  $("#dock-dur").textContent = fmt(audio.duration || 0);
  const info = peaksCache.get($("#dock-wave")._src);
  if (info) paint($("#dock-wave"), info.peaks, audio.currentTime / (audio.duration || info.duration || 1), "#22d3ee");
});

let currentRate = 1;
$$(".dock-speed button").forEach((b) =>
  b.addEventListener("click", () => {
    currentRate = parseFloat(b.dataset.speed);
    audio.playbackRate = currentRate;
    $$(".dock-speed button").forEach((x) => x.classList.remove("on"));
    b.classList.add("on");
  })
);

$("#dock-play").addEventListener("click", () => {
  if (!nowPlaying) return;
  if (audio.paused) { audio.play(); $("#dock-play").textContent = "❚❚"; }
  else { audio.pause(); $("#dock-play").textContent = "▶"; }
});

/* --------------------------------------------------------------- rendering */
function bgLabel(mode) {
  return { auto: "تفکیک‌شده از اصل (بهترین موتور)", dbs: "DBS-TIGER (دیالوگ/موسیقی/افکت)", roformer: "BS-RoFormer", demucs: "Demucs", source: "صدای اصلی (بدون تفکیک)", none: "بدون پس‌زمینه" }[mode] || mode || "—";
}

function renderStats() {
  let total = 0, approved = 0;
  STATE.chunks.forEach((c) => c.segments.forEach((s) => { total++; if (s.approved) approved++; }));
  $("#approved-count").textContent = approved;
  $("#total-count").textContent = total;
  $("#progress-fill").style.width = total ? (approved / total) * 100 + "%" : "0%";
  $("#merge-btn").disabled = approved !== total || total === 0;
  $("#subtitle").textContent =
    `${STATE.chunks.length} چانک · ${total} سگمنت · مقصد ${STATE.dst_lang || "-"} · پس‌زمینه: ${bgLabel(STATE.background_mode)}`;
}

function renderChunks() {
  const list = $("#chunk-list");
  const allBox = $("#all-item");
  list.innerHTML = "";
  allBox.innerHTML = "";

  let total = 0, approved = 0;
  STATE.chunks.forEach((c) => c.segments.forEach((s) => { total++; if (s.approved) approved++; }));
  const accounts = new Set(STATE.chunks.map((c) => c.account)).size;

  const allEl = document.createElement("div");
  if (STATE.chunks.length > 1) {
  allEl.className = "chunk-item all-item" + (currentChunk === "all" ? " active" : "");
  allEl.innerHTML = `
    <div class="row1">
      <span class="name">📚 همه‌ی چانک‌ها</span>
      <span class="chip ${approved === total ? "ok" : ""}">${approved}/${total}</span>
    </div>
    <div class="meta"><span>${STATE.chunks.length} چانک · ${accounts} اکانت</span><span>یک صفحه</span></div>`;
  allEl.addEventListener("click", () => {
    currentChunk = "all";
    renderChunks();
    renderSegments();
  });
  allBox.appendChild(allEl);
  }

  STATE.chunks.forEach((c) => {
    const done = c.segments.filter((s) => s.approved).length;
    const pct = c.segments.length ? (done / c.segments.length) * 100 : 0;
    const el = document.createElement("div");
    el.className = "chunk-item" + (c.index === currentChunk ? " active" : "");
    el.innerHTML = `
      <div class="row1">
        <span class="name">چانک ${c.index + 1}</span>
        <span class="chip ${done === c.segments.length ? "ok" : ""}">${done}/${c.segments.length}</span>
      </div>
      <div class="acc">${c.account || "—"}</div>
      <div class="mini-bar"><i style="width:${pct}%"></i></div>
      <div class="meta"><span>${tc(c.start)} → ${tc(c.end)}</span><span>${(c.duration || 0).toFixed(1)}s</span></div>
      <button class="preview-btn">▶ پیش‌نمایش چانک (با پس‌زمینه)</button>`;
    el.addEventListener("click", (e) => {
      if (e.target.closest(".preview-btn")) return;
      currentChunk = c.index;
      renderChunks();
      renderSegments();
    });
    el.querySelector(".preview-btn").addEventListener("click", async (e) => {
      e.stopPropagation();
      const btn = e.target;
      btn.disabled = true;
      btn.textContent = "⏳ در حال ساخت میکس…";
      try {
        await playUrl(`/api/preview/${c.index}`, `پیش‌نمایش چانک ${c.index + 1}`, `chunk:${c.index}`, "chunk");
      } finally {
        btn.disabled = false;
        btn.textContent = "▶ پیش‌نمایش چانک (با پس‌زمینه)";
      }
    });
    list.appendChild(el);
  });
}

function chipFor(seg) {
  if (seg.approved) return `<span class="chip ok">تأیید شده</span>`;
  if (seg.dirty) return `<span class="chip warn">متن تغییر کرده</span>`;
  if (seg.regen > 0) return `<span class="chip">بازتولید شده</span>`;
  return `<span class="chip">در انتظار</span>`;
}

/* Waveforms are heavy with 20 chunks x 7 segments, so they are decoded only
   when the card approaches the viewport. */
const waveObserver = new IntersectionObserver((entries) => {
  for (const e of entries) {
    if (!e.isIntersecting) continue;
    waveObserver.unobserve(e.target);
    const url = e.target.dataset.audio;
    if (url) loadPeaksInto(e.target, url, null);
  }
}, { rootMargin: "400px" });

function makeCard(chunk, seg, i) {
  const card = document.createElement("article");
  card.className = "seg" + (seg.approved ? " approved" : "") + (seg.dirty ? " dirty" : "");
  card.dataset.id = seg.id;
  card.innerHTML = `
    <div class="seg-head">
      <span class="idx">${i + 1}</span>
      <span class="tc">${tc(chunk.start + seg.start)} → ${tc(chunk.start + seg.end)}</span>
      ${chipFor(seg)}
    </div>
    <div class="src">${escapeHtml(seg.src_text || "")}</div>
    <textarea rows="2" spellcheck="false">${escapeHtml(seg.dst_text)}</textarea>
    <canvas class="wave-mini" height="34"></canvas>
    <div class="seg-actions">
      <button class="play" data-act="play">▶ پخش</button>
      <button class="regen" data-act="regen">⟳ بازتولید</button>
      <button class="approve ${seg.approved ? "on" : ""}" data-act="approve">${seg.approved ? "✓ تأیید شد" : "✓ تأیید"}</button>
      <span class="save-state"></span>
    </div>`;

  const ta = card.querySelector("textarea");
  const stateEl = card.querySelector(".save-state");
  const canvas = card.querySelector(".wave-mini");

  canvas.dataset.audio = seg.audio_url;
  waveObserver.observe(canvas);

  let saveTimer = null;
  ta.addEventListener("input", () => {
    activeSeg = seg.id;
    card.classList.add("dirty");
    stateEl.textContent = "ذخیره‌نشده…";
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => saveText(seg, ta.value, card, stateEl), 700);
  });
  ta.addEventListener("focus", () => (activeSeg = seg.id));
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      regen(seg, ta.value, card);
    }
  });

  card.querySelector('[data-act="play"]').addEventListener("click", () => {
    activeSeg = seg.id;
    playUrl(seg.audio_url, `چانک ${chunk.index + 1} · سگمنت ${i + 1}`, seg.id, "seg");
  });
  card.querySelector('[data-act="regen"]').addEventListener("click", () => {
    activeSeg = seg.id;
    regen(seg, ta.value, card);
  });
  card.querySelector('[data-act="approve"]').addEventListener("click", async (e) => {
    activeSeg = seg.id;
    const btn = e.currentTarget;
    const next = !seg.approved;
    btn.disabled = true;
    try {
      await api(`/api/segment/${seg.id}/approve`, { method: "POST", body: { approved: next } });
      seg.approved = next;
      if (next) seg.dirty = false;
      card.classList.toggle("approved", next);
      btn.classList.toggle("on", next);
      btn.textContent = next ? "✓ تأیید شد" : "✓ تأیید";
      card.querySelector(".chip").outerHTML = chipFor(seg);
      renderStats();
      renderChunks();
    } catch (err) {
      toast("خطا در تأیید: " + err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  return card;
}

async function approveChunk(index) {
  try {
    await api("/api/approve-all?chunk=" + index, { method: "POST", body: { approved: true } });
    const chunk = STATE.chunks.find((c) => c.index === index);
    if (chunk) chunk.segments.forEach((s) => { s.approved = true; s.dirty = false; });
    renderStats();
    renderChunks();
    renderSegmentsKeepingScroll();
    toast("همه‌ی سگمنت‌های چانک " + (index + 1) + " تأیید شدند", "ok");
  } catch (e) { toast("خطا: " + e.message, "err"); }
}

function renderSegmentsKeepingScroll() {
  const y = window.scrollY;
  renderSegments();
  window.scrollTo(0, y);
}

function renderSegments() {
  const wrap = $("#segments");
  wrap.innerHTML = "";
  const all = currentChunk === "all" && STATE.chunks.length > 1;
  const chunks = all ? STATE.chunks
    : STATE.chunks.filter((c) => currentChunk === "all" || c.index === currentChunk);
  if (!chunks.length) return;

  const segCount = chunks.reduce((n, c) => n + c.segments.length, 0);
  if (all) {
    $("#chunk-header").innerHTML = `
      <div>
        <h2>همه‌ی چانک‌ها و اکانت‌ها</h2>
        <div class="sub">${STATE.chunks.length} چانک · ${segCount} سگمنت · همه در یک صفحه (${new Set(STATE.chunks.map((c) => c.account)).size} اکانت)</div>
      </div>`;
  } else {
    const chunk = chunks[0];
    $("#chunk-header").innerHTML = `
      <div>
        <h2>چانک ${chunk.index + 1} <span class="badge">${chunk.account || ""}</span></h2>
        <div class="sub">بازه‌ی <bdi dir="ltr">${tc(chunk.start)}</bdi> تا <bdi dir="ltr">${tc(chunk.end)}</bdi> · ${chunk.segments.length} سگمنت · پروژه ${String(chunk.project_id || "").slice(0, 8)}</div>
      </div>`;
  }

  for (const chunk of chunks) {
    if (all) {
      const sec = document.createElement("div");
      sec.className = "chunk-sec";
      sec.innerHTML = `
        <div>
          <h3>چانک ${chunk.index + 1} <span class="badge">${chunk.account || ""}</span></h3>
          <div class="sub"><bdi dir="ltr">${tc(chunk.start)} → ${tc(chunk.end)}</bdi> · ${chunk.segments.length} سگمنت</div>
        </div>
        <button class="ghost small sec-approve">✓ تأیید این چانک</button>`;
      sec.querySelector(".sec-approve").addEventListener("click", () => approveChunk(chunk.index));
      wrap.appendChild(sec);
    }
    chunk.segments.forEach((seg, i) => wrap.appendChild(makeCard(chunk, seg, i)));
  }
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function saveText(seg, text, card, stateEl) {
  stateEl.textContent = "در حال ذخیره…";
  try {
    const res = await api(`/api/segment/${seg.id}/text`, { method: "POST", body: { text } });
    seg.dst_text = text;
    seg.dirty = !!res.dirty;
    card.classList.toggle("dirty", seg.dirty);
    card.querySelector(".chip").outerHTML = chipFor(seg);
    stateEl.textContent = "ذخیره شد";
    setTimeout(() => (stateEl.textContent = ""), 1600);
  } catch (e) {
    stateEl.textContent = "خطا";
    toast("ذخیره متن ناموفق: " + e.message, "err");
  }
}

async function regen(seg, text, card) {
  const btn = card.querySelector('[data-act="regen"]');
  const approveBtn = card.querySelector('[data-act="approve"]');
  btn.disabled = true;
  approveBtn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span> بازتولید…`;
  try {
    const res = await api(`/api/segment/${seg.id}/regen`, { method: "POST", body: { text } });
    seg.audio_url = res.audio_url;
    seg.version = res.version;
    seg.regen = (seg.regen || 0) + 1;
    seg.dst_text = text;
    seg.dirty = false;
    seg.approved = false;
    peaksCache.delete(res.audio_url);
    card.classList.remove("approved", "dirty");
    card.querySelector(".chip").outerHTML = chipFor(seg);
    approveBtn.classList.remove("on");
    approveBtn.textContent = "✓ تأیید";
    const canvas = card.querySelector(".wave-mini");
    const got = await getPeaks(res.audio_url);
    paint(canvas, got.peaks, 0);
    playUrl(res.audio_url, `سگمنت بازتولیدشده`, seg.id, "seg");
    toast("صدای جدید ساخته شد — گوش کن و تأیید کن", "ok");
  } catch (e) {
    toast("بازتولید ناموفق: " + e.message, "err");
  } finally {
    btn.disabled = false;
    approveBtn.disabled = false;
    btn.innerHTML = "⟳ بازتولید";
  }
}

/* ------------------------------------------------------------------ merge */
let mergeTimer = null;
$("#merge-btn").addEventListener("click", async () => {
  const quality = $("#quality").value;
  $("#modal").classList.remove("hidden");
  $("#modal-title").textContent = "در حال تولید خروجی نهایی…";
  $("#modal-actions").classList.add("hidden");
  $("#merge-log").textContent = "";
  $("#modal-body").querySelector(".spinner").classList.remove("hidden");
  try {
    await api("/api/merge", { method: "POST", body: { quality } });
    mergeTimer = setInterval(pollMerge, 1500);
  } catch (e) {
    toast("شروع مرج ناموفق: " + e.message, "err");
  }
});

function stopPolling() { if (mergeTimer) clearInterval(mergeTimer); mergeTimer = null; }

async function pollMerge() {
  let m;
  try { m = await api("/api/merge"); } catch (e) { return; }
  $("#merge-log").textContent = (m.log || []).join("\n");
  $("#merge-log").scrollTop = 1e9;
  if (m.status === "done") {
    stopPolling();
    $("#modal-body").querySelector(".spinner").classList.add("hidden");
    $("#modal-title").textContent = "خروجی نهایی آماده است 🎉";
    const r = m.result || {};
    $("#modal-actions").classList.remove("hidden");
    let html = `<a href="/api/final" download>⬇ دانلود فایل نهایی (${(r.size / 1e6 || 0).toFixed(1)} MB)</a>`;
    if (r.release_url) html += `<a class="alt" href="${r.release_url}" target="_blank">↗ صفحه‌ی ریلیز</a>`;
    $("#modal-actions").innerHTML = html;
    $("#modal-close").classList.remove("hidden");
  } else if (m.status === "error") {
    stopPolling();
    $("#modal-body").querySelector(".spinner").classList.add("hidden");
    $("#modal-title").textContent = "خطا در تولید";
    $("#modal-close").classList.remove("hidden");
  }
}

$("#modal-close").addEventListener("click", () => $("#modal").classList.add("hidden"));

/* ------------------------------------------------------------- shortcuts */
document.addEventListener("keydown", (e) => {
  const inField = ["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName);
  if (e.code === "Space" && !inField) {
    e.preventDefault();
    if (!nowPlaying) return;
    if (audio.paused) { audio.play(); $("#dock-play").textContent = "❚❚"; }
    else { audio.pause(); $("#dock-play").textContent = "▶"; }
    return;
  }
  if (inField || !activeSeg) return;
  const card = $(`.seg[data-id="${activeSeg}"]`);
  if (!card) return;
  const seg = STATE.chunks.flatMap((c) => c.segments).find((s) => s.id === activeSeg);
  if (!seg) return;
  if (e.key === "0") card.querySelector('[data-act="play"]').click();
  if (e.key === "1") card.querySelector('[data-act="regen"]').click();
  if (e.key === "2") card.querySelector('[data-act="approve"]').click();
});

$("#approve-chunk-all").addEventListener("click", async () => {
  if (currentChunk === "all") { toast("یک چانک را انتخاب کن یا از دکمه‌ی هر بخش استفاده کن", "err"); return; }
  await approveChunk(currentChunk);
});

/* -------------------------------------------------------------- bootstrap */
async function loadState() {
  STATE = await api("/api/state");
  if (currentChunk !== "all" && !STATE.chunks.find((c) => c.index === currentChunk))
    currentChunk = STATE.chunks.length > 1 ? "all" : (STATE.chunks[0]?.index ?? 0);
  if (STATE.quality) $("#quality").value = STATE.quality;
  renderStats();
  renderChunks();
  renderSegments();
}

window.addEventListener("resize", () => {
  if (nowPlaying) {
    $$(".wave-mini").forEach((c) => c._draw && c._draw());
  }
});

loadState().catch((e) => {
  document.body.innerHTML = `<div class="empty">خطا در بارگذاری: ${escapeHtml(e.message)}</div>`;
});
