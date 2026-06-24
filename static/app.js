const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

let PROJECTS = [];
const selected = new Set();
let busy = false;

const fmtDur = (s) => (s == null ? "—" : `${s.toFixed(1)}s`);
const fmtSize = (b) => (b == null ? "" : b > 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.round(b / 1e3)} KB`);

function settings() {
  return {
    width: +$("#w").value,
    height: +$("#h").value,
    fps: +$("#fps").value,
    ken_burns: $("#kb").checked,
    kb_zoom: +$("#kbzoom").value,
    jobs: +$("#jobs").value,
    crf: +$("#crf").value,
    preset: $("#preset").value,
    force: $("#force").checked,
  };
}

/* ---------- projects ---------- */
async function loadProjects() {
  const r = await fetch("/api/projects");
  const data = await r.json();
  PROJECTS = data.projects;
  $("#in-dir").textContent = data.defaults.input_dir + "/";
  $("#out-dir").textContent = data.defaults.output_dir + "/";
  // sync defaults into the form once
  if (!loadProjects._init) {
    $("#fps").value = data.defaults.fps;
    $("#jobs").value = data.defaults.jobs;
    $("#crf").value = data.defaults.crf;
    $("#kbzoom").value = data.defaults.kb_zoom;
    $("#preset").value = data.defaults.preset;
    $("#kb").checked = data.defaults.ken_burns;
    syncReadouts();
    loadProjects._init = true;
  }
  renderGrid();
}

function statusBadge(p) {
  if (p.status === "invalid") return `<span class="badge invalid">invalid</span>`;
  if (p.status === "rendered") return `<span class="badge rendered">rendered</span>`;
  return `<span class="badge ready">ready</span>`;
}

function metaLine(p) {
  const bits = [];
  bits.push(`<span><i class="ti ti-photo"></i>${p.num_images} img</span>`);
  if (p.audio_duration != null) bits.push(`<span><i class="ti ti-volume"></i>${fmtDur(p.audio_duration)}</span>`);
  if (p.timeline_end != null && p.audio_duration != null) {
    const drift = Math.abs(p.timeline_end - p.audio_duration);
    if (drift > 0.1) bits.push(`<span class="drift" title="timeline ends at ${p.timeline_end}s; locked to audio"><i class="ti ti-alert-triangle"></i>${drift.toFixed(1)}s drift</span>`);
  }
  if (p.output_size) bits.push(`<span><i class="ti ti-file"></i>${fmtSize(p.output_size)}</span>`);
  return bits.join("");
}

function renderGrid() {
  const grid = $("#grid");
  $("#empty").style.display = PROJECTS.length ? "none" : "block";
  grid.innerHTML = PROJECTS.map((p) => {
    const sel = selected.has(p.name);
    const cls = ["card"];
    if (sel) cls.push("sel");
    if (p.status === "invalid") cls.push("invalid");
    if (p.status === "rendered") cls.push("rendered");
    const thumb = p.thumb
      ? `<img src="${p.thumb}" alt="" loading="lazy" />`
      : `<span class="noimg"><i class="ti ti-photo-off"></i></span>`;
    const play = p.output_exists ? `<div class="play" data-play="${p.name}"><i class="ti ti-player-play"></i></div>` : "";
    const note = p.error
      ? `<div class="note err"><i class="ti ti-alert-circle"></i> ${p.error}</div>`
      : (p.warnings && p.warnings.length ? `<div class="note warn"><i class="ti ti-alert-triangle"></i> ${p.warnings.join("; ")}</div>` : "");
    return `<div class="card ${cls.join(" ")}" data-name="${p.name}">
      <div class="thumb">
        ${thumb}${play}
        <div class="check" data-check="${p.name}"><i class="ti ti-check"></i></div>
        ${statusBadge(p)}
      </div>
      <div class="card-body">
        <div class="card-name">${p.name}</div>
        <div class="meta">${metaLine(p)}</div>
        ${note}
        ${p.status !== "invalid" ? `<button class="card-time" data-retime="${p.name}"><i class="ti ti-clock-edit"></i> Edit timing</button>` : ""}
      </div>
    </div>`;
  }).join("");
  updateCount();
}

function toggleSel(name) {
  if (selected.has(name)) selected.delete(name);
  else selected.add(name);
  renderGrid();
}

function updateCount() {
  $("#sel-count").textContent = `${selected.size} selected`;
  $("#render-sel").disabled = busy || selected.size === 0;
  $("#render-all").disabled = busy;
}

/* ---------- rendering + SSE ---------- */
async function startRender(names) {
  if (busy) return;
  const valid = names.filter((n) => {
    const p = PROJECTS.find((x) => x.name === n);
    return p && p.status !== "invalid";
  });
  if (!valid.length) { logLine("nothing renderable selected", "fail"); return; }

  busy = true; updateCount();
  $("#dock").classList.remove("hidden");
  $("#log").innerHTML = "";
  $("#bar").style.width = "0%";
  valid.forEach(markRendering);

  const body = { projects: valid, ...settings() };
  const res = await fetch("/api/render", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const { job_id, error } = await res.json();
  if (error) { logLine(error, "fail"); finishRender(); return; }

  let done = 0, total = valid.length;
  $("#dock-title").textContent = "Rendering…";
  const es = new EventSource(`/api/render/${job_id}/events`);
  es.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.event === "start") {
      total = m.total;
      $("#dock-stat").textContent = `0 / ${total}`;
    } else if (m.event === "project_start") {
      logLine(`▶ ${m.name}`, "");
    } else if (m.event === "project_done") {
      done = m.index;
      $("#bar").style.width = `${Math.round((done / total) * 100)}%`;
      $("#dock-stat").textContent = `${done} / ${total}`;
      const tag = m.status === "ok" ? "ok" : m.status === "skipped" ? "skip" : "fail";
      const sym = m.status === "ok" ? "✓" : m.status === "skipped" ? "—" : "✗";
      const extra = m.seconds ? ` (${m.seconds}s)` : "";
      logLine(`${sym} ${m.name}: ${m.detail || m.status}${extra}`, tag);
      (m.warnings || []).forEach((w) => logLine(`    ! ${w}`, "warnln"));
    } else if (m.event === "summary") {
      $("#dock-title").textContent = "Done";
      logLine(`summary: ${m.ok || 0} ok · ${m.skipped || 0} skipped · ${m.failed || 0} failed`, "");
    }
  };
  es.addEventListener("end", () => { es.close(); finishRender(); });
  es.onerror = () => { es.close(); finishRender(); };
}

function markRendering(name) {
  const card = $(`.card[data-name="${name}"]`);
  if (!card) return;
  const b = card.querySelector(".badge");
  if (b) { b.className = "badge rendering"; b.textContent = "rendering"; }
}

async function finishRender() {
  busy = false;
  await loadProjects();   // refresh statuses, sizes, thumbnails
  updateCount();
}

function logLine(text, cls) {
  const div = document.createElement("div");
  div.className = `line ${cls || ""}`;
  div.textContent = text;
  const log = $("#log");
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

/* ---------- preview modal ---------- */
function openPreview(name) {
  const src = `/api/output/${name}.mp4`;
  $("#modal-name").textContent = name;
  $("#modal-video").src = src;
  $("#modal-dl").href = src + "?download=1";
  $("#modal-bg").classList.add("show");
  $("#modal-video").play().catch(() => {});
}
function closePreview() {
  $("#modal-bg").classList.remove("show");
  const v = $("#modal-video"); v.pause(); v.src = "";
}

/* ---------- new project ---------- */
const nf = { audio: null, images: [], overwrite: false };

function nfStatus(msg, cls) {
  const el = $("#nf-status");
  el.textContent = msg || "";
  el.className = "new-status " + (cls || "");
}
function setTiming(mode) {
  $$("#nf-timing button").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  $("#nf-fixed-row").style.display = mode === "fixed" ? "flex" : "none";
  $("#nf-list-row").style.display = mode === "list" ? "block" : "none";
}
function updImagesLabel() {
  const n = nf.images.length;
  $("#nf-images-label").textContent = n
    ? `${n} image${n > 1 ? "s" : ""} selected`
    : "Choose images, or drop them here";
  $("#nf-drop").classList.toggle("has-files", n > 0);
}
function addImages(files) {
  for (const f of files) if (f.type.startsWith("image/")) nf.images.push(f);
  updImagesLabel();
}
function openNew() {
  nf.audio = null; nf.images = []; nf.overwrite = false;
  $("#nf-name").value = "";
  $("#nf-audio").value = ""; $("#nf-images").value = "";
  $("#nf-audio-label").textContent = "Choose audio file…";
  updImagesLabel();
  setTiming("even");
  nfStatus("");
  $("#nf-create").disabled = false;
  $("#new-bg").classList.add("show");
  $("#nf-name").focus();
}
function closeNew() { $("#new-bg").classList.remove("show"); }

async function createProject() {
  const name = $("#nf-name").value.trim();
  if (!name) return nfStatus("Enter a project name.", "err");
  if (!nf.audio) return nfStatus("Choose an audio file.", "err");
  if (!nf.images.length) return nfStatus("Add at least one image.", "err");

  const mode = $("#nf-timing button.active").dataset.mode;
  if (mode === "list" && !$("#nf-timestamps").value.trim())
    return nfStatus("Paste your timestamp list, or pick a different timing mode.", "err");

  const fd = new FormData();
  fd.append("name", name);
  fd.append("audio", nf.audio);
  nf.images.forEach((f) => fd.append("images", f));
  if (mode === "fixed") fd.append("seconds_per_image", $("#nf-seconds").value);
  if (mode === "list") fd.append("timestamps", $("#nf-timestamps").value);
  if (nf.overwrite) fd.append("overwrite", "1");

  nfStatus("Creating project…", "busy");
  $("#nf-create").disabled = true;
  try {
    const r = await fetch("/api/projects/create", { method: "POST", body: fd });
    const data = await r.json();
    if (r.status === 409) {
      nf.overwrite = true;
      $("#nf-create").disabled = false;
      return nfStatus(`"${name}" already exists — press Create again to overwrite.`, "err");
    }
    if (!r.ok) {
      $("#nf-create").disabled = false;
      return nfStatus(data.error || "Failed to create project.", "err");
    }
    const dur = data.duration ? `, ${data.duration.toFixed(1)}s` : "";
    const warn = (data.warnings && data.warnings.length) ? "  ⚠ " + data.warnings.join("; ") : "";
    nfStatus(`Created "${data.name}" — ${data.images} images${dur}.${warn}`, warn ? "" : "ok");
    await loadProjects();
    setTimeout(closeNew, warn ? 1800 : 800);
  } catch (e) {
    $("#nf-create").disabled = false;
    nfStatus("Upload failed: " + e.message, "err");
  }
}

function wireNew() {
  $("#new-proj").onclick = openNew;
  $("#new-close").onclick = closeNew;
  $("#new-cancel").onclick = closeNew;
  $("#new-bg").addEventListener("click", (e) => { if (e.target === $("#new-bg")) closeNew(); });
  $("#nf-audio").onchange = (e) => {
    const f = e.target.files[0];
    if (f) { nf.audio = f; $("#nf-audio-label").textContent = f.name; }
  };
  $("#nf-images").onchange = (e) => addImages(e.target.files);
  $$("#nf-timing button").forEach((b) => b.onclick = () => setTiming(b.dataset.mode));
  $("#nf-ts-file").onchange = (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = () => { $("#nf-timestamps").value = r.result; };
    r.readAsText(f);
  };
  $("#nf-create").onclick = createProject;

  const dz = $("#nf-drop");
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.remove("drag");
  }));
  dz.addEventListener("drop", (e) => {
    if (e.dataTransfer && e.dataTransfer.files) addImages(e.dataTransfer.files);
  });
}

/* ---------- edit timing (existing project) ---------- */
const et = { name: null };

function clock(t) {
  t = Math.round(t * 1000) / 1000;
  const m = Math.floor(t / 60);
  const s = t - m * 60;
  let ss = String(Math.round(s * 1000) / 1000);
  if (m > 0) {
    const [i, f] = ss.split(".");
    return `${m}:${i.padStart(2, "0")}${f ? "." + f : ""}`;
  }
  return ss;
}
function etStatus(msg, cls) {
  const el = $("#et-status");
  el.textContent = msg || "";
  el.className = "new-status " + (cls || "");
}
function etSetTiming(mode) {
  $$("#et-timing button").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  $("#et-fixed-row").style.display = mode === "fixed" ? "flex" : "none";
  $("#et-list-row").style.display = mode === "list" ? "block" : "none";
}
async function openEdit(name) {
  et.name = name;
  $("#et-name").textContent = name;
  etSetTiming("list");
  etStatus("Loading…", "busy");
  $("#et-save").disabled = false;
  $("#et-bg").classList.add("show");
  try {
    const r = await fetch(`/api/projects/${encodeURIComponent(name)}/timeline`);
    const d = await r.json();
    const lines = d.rows.length
      ? d.rows.map((x) => `${x.image}  ${clock(x.start)}`)
      : d.images.map((im) => `${im}  `);
    $("#et-timestamps").value = lines.join("\n");
    etStatus(d.duration ? `audio ${d.duration.toFixed(1)}s · ${d.images.length} images` : `${d.images.length} images`, "");
  } catch (e) {
    etStatus("Couldn't load current timing: " + e.message, "err");
  }
}
function closeEdit() { $("#et-bg").classList.remove("show"); }

async function saveTiming() {
  const mode = $("#et-timing button.active").dataset.mode;
  const fd = new FormData();
  if (mode === "fixed") fd.append("seconds_per_image", $("#et-seconds").value);
  if (mode === "list") {
    const v = $("#et-timestamps").value.trim();
    if (!v) return etStatus("Paste a timestamp list, or pick a different mode.", "err");
    fd.append("timestamps", v);
  }
  etStatus("Saving timing…", "busy");
  $("#et-save").disabled = true;
  try {
    const r = await fetch(`/api/projects/${encodeURIComponent(et.name)}/retime`, { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) { $("#et-save").disabled = false; return etStatus(d.error || "Failed.", "err"); }
    const warn = (d.warnings && d.warnings.length) ? "  ⚠ " + d.warnings.join("; ") : "";
    etStatus(`Saved — ${d.timeline.length} segments.${warn}`, warn ? "" : "ok");
    await loadProjects();
    setTimeout(closeEdit, warn ? 1600 : 700);
  } catch (e) {
    $("#et-save").disabled = false;
    etStatus("Save failed: " + e.message, "err");
  }
}

function wireEdit() {
  $("#et-close").onclick = closeEdit;
  $("#et-cancel").onclick = closeEdit;
  $("#et-bg").addEventListener("click", (e) => { if (e.target === $("#et-bg")) closeEdit(); });
  $$("#et-timing button").forEach((b) => b.onclick = () => etSetTiming(b.dataset.mode));
  $("#et-ts-file").onchange = (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = () => { $("#et-timestamps").value = r.result; };
    r.readAsText(f);
  };
  $("#et-save").onclick = saveTiming;
}

/* ---------- settings readouts ---------- */
function syncReadouts() {
  $("#kbzoom-val").textContent = `${Math.round(+$("#kbzoom").value * 100)}%`;
  $("#jobs-val").textContent = $("#jobs").value;
  $("#crf-val").textContent = $("#crf").value;
  $("#kb-state").textContent = $("#kb").checked ? "on" : "off";
  $("#kb-zoom-row").style.opacity = $("#kb").checked ? "1" : ".4";
  $("#kbzoom").disabled = !$("#kb").checked;
}

/* ---------- wiring ---------- */
function wire() {
  $("#grid").addEventListener("click", (e) => {
    const play = e.target.closest("[data-play]");
    if (play) { openPreview(play.dataset.play); return; }
    const check = e.target.closest("[data-check]");
    if (check) { toggleSel(check.dataset.check); return; }
    const retime = e.target.closest("[data-retime]");
    if (retime) { openEdit(retime.dataset.retime); return; }
    const card = e.target.closest(".card");
    if (card) toggleSel(card.dataset.name);
  });

  $("#sel-all").onclick = () => { PROJECTS.forEach((p) => p.status !== "invalid" && selected.add(p.name)); renderGrid(); };
  $("#sel-none").onclick = () => { selected.clear(); renderGrid(); };
  $("#render-sel").onclick = () => startRender([...selected]);
  $("#render-all").onclick = () => startRender(PROJECTS.map((p) => p.name));
  $("#refresh").onclick = () => loadProjects();

  $$("#aspect button").forEach((b) => b.onclick = () => {
    $$("#aspect button").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    $("#w").value = b.dataset.w; $("#h").value = b.dataset.h;
  });

  ["kbzoom", "jobs", "crf"].forEach((id) => $(`#${id}`).addEventListener("input", syncReadouts));
  $("#kb").addEventListener("change", syncReadouts);

  $("#modal-close").onclick = closePreview;
  $("#modal-bg").addEventListener("click", (e) => { if (e.target === $("#modal-bg")) closePreview(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closePreview(); closeNew(); closeEdit(); } });
  wireNew();
  wireEdit();
}

/* ---------- desktop (pywebview) integration ---------- */
function initDesktop() {
  if (!window.pywebview || !window.pywebview.api) return;
  $("#folder-tools").style.display = "flex";
  $("#pick-in").onclick = async () => {
    const p = await window.pywebview.api.choose_input();
    if (p) await loadProjects();
  };
  $("#pick-out").onclick = async () => {
    const p = await window.pywebview.api.choose_output();
    if (p) await loadProjects();
  };
  $("#reveal-out").onclick = () => window.pywebview.api.reveal_output();
}
window.addEventListener("pywebviewready", initDesktop);

wire();
loadProjects();
initDesktop();
