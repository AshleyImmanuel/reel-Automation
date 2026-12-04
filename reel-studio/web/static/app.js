"use strict";
// Reel Studio dashboard. Plain JS, no dependencies.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const STATE_LABEL = { done: "done", rendering: "rendering", queued: "queued", paused: "paused", failed: "needs fix", error: "error",
  invalid: "invalid draft", hold: "on hold", empty: "empty" };
const PROBLEM = new Set(["failed", "error", "invalid", "empty"]);

const ui = { view: "jobs", job: null, tab: "shots", jobs: [], detail: null, scriptDirty: false, videoSrc: null };

// ------------------------------------------------------------------ api + toast
async function get(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}
async function post(path, body = {}) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json();
}
let toastTimer;
function toast(msg, ok = true) {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast" + (ok ? "" : " bad"); t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), 5000);
}
const stateTag = (s) => `<span class="state s-${esc(s)}">${esc(STATE_LABEL[s] || s)}</span>`;
const when = (iso) => (iso ? iso.replace("T", " ").slice(5, 16) : "");

// ------------------------------------------------------------------ views
function show(view) {
  ui.view = view;
  $$(".top nav button").forEach((b) => b.setAttribute("aria-selected", b.dataset.view === view));
  $$(".view").forEach((v) => (v.hidden = v.id !== "view-" + view));
  if (view === "trends") loadTrends();
  if (view === "assets") loadAssets();
  if (view === "system") loadSystem();
}

// ------------------------------------------------------------------ jobs
const dur = (s) => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return h ? `${h}h ${m}m` : `${m}m`; };
async function loadJobs() {
  let data;
  try { data = await get("/api/jobs"); } catch (e) { return; }
  ui.jobs = data.jobs; ui.eta = data.eta;
  const e = data.eta;
  $("#queue-eta").innerHTML = e && e.queue_end ? `Render queue: ~${dur(e.queue_s)} left, done ~<strong>${esc(e.queue_end)}</strong>
    <span class="muted">(${e.spf}s/frame ${e.measured ? "measured" : "estimated"})</span>` : `<span class="muted">Render queue empty.</span>`;
  const f = $("#job-filter").value;
  const rows = ui.jobs.filter((j) => !f || (f === "active" && (j.state === "rendering" || j.state === "queued"))
    || (f === "problem" && PROBLEM.has(j.state)) || (f === "done" && j.state === "done") || (f === "active" && j.state === "paused"));
  $("#job-table tbody").innerHTML = rows.map((j) => {
    const live = j.live ? `<div class="muted">${esc(j.live.stage)}${j.live.stage === "render" ? ` ${j.live.done}/${j.live.total}` : ""}${j.live.work_s != null ? ` · ${dur(j.live.work_s)} of work left` : ""}${j.frame ? ` · frame ${j.frame.frame}/${j.frame.frames_total}` : ""}</div>
      <div class="progress"><i style="width:${progress(j.live)}%"></i></div>` : "";
    return `<tr class="click ${j.name === ui.job ? "sel" : ""}" data-job="${esc(j.name)}" tabindex="0">
      <td><div>${esc(j.title)}</div><div class="muted mono">${esc(j.name)}${j.auto ? " · Claude" : ""}</div></td>
      <td>${stateTag(j.state)}${j.queue_pos ? ` <span class="muted">#${j.queue_pos} in queue</span>` : ""}${j.priority ? ` <span class="muted">P${j.priority}</span>` : ""}${live}</td><td>${j.shots || ""}</td><td>${j.duration ? j.duration + "s" : ""}</td><td class="muted">${when(j.updated)}</td></tr>`;
  }).join("") || `<tr><td colspan="5" class="muted">No jobs.</td></tr>`;
  $$("#job-table tbody tr.click").forEach((tr) => {
    tr.onclick = () => selectJob(tr.dataset.job);
    tr.onkeydown = (e) => { if (e.key === "Enter") selectJob(tr.dataset.job); };
  });
  if (ui.job && !ui.jobs.some((j) => j.name === ui.job)) { ui.job = null; $("#detail").innerHTML = `<p class="muted">Select a job.</p>`; }
}
function progress(l) {
  if (l.stage === "voice") return 5;
  if (l.stage === "render") return 5 + Math.round((l.done / Math.max(1, l.total)) * 85);
  return 95;
}

async function selectJob(name, keepTab = false) {
  if (ui.job !== name) { ui.scriptDirty = false; ui.videoSrc = null; if (!keepTab) ui.tab = "shots"; }
  ui.job = name;
  $$("#job-table tbody tr").forEach((tr) => tr.classList.toggle("sel", tr.dataset.job === name));
  await loadDetail();
}
async function loadDetail() {
  if (!ui.job) return;
  let d;
  try { d = await get("/api/job/" + encodeURIComponent(ui.job)); } catch (e) { return; }
  ui.detail = d;
  const el = $("#detail");
  const busy = d.state === "rendering";
  if (!$("#d-head", el) || el.dataset.job !== d.name) {
    el.dataset.job = d.name;
    el.innerHTML = `<div id="d-head"></div><div class="detail-body">
      <div><video id="d-video" controls playsinline preload="metadata"></video><div id="d-video-note" class="muted"></div></div>
      <div><div class="tabs" role="tablist">${["shots", "review", "script", "facts", "post", "claude", "status"].map((t) =>
        `<button role="tab" data-tab="${t}" aria-selected="${t === ui.tab}">${t[0].toUpperCase() + t.slice(1)}</button>`).join("")}</div>
      <div id="d-tab"></div></div></div>`;
    $$(".tabs button", el).forEach((b) => (b.onclick = () => { ui.tab = b.dataset.tab; $$(".tabs button", el).forEach((x) => x.setAttribute("aria-selected", x === b)); renderTab(); }));
  }
  $("#d-head").innerHTML = `<div class="detail-head"><h2>${esc(d.title)}</h2>${stateTag(d.state)}
      <span class="muted mono">${esc(d.name)}</span></div>
    ${d.live ? `<p class="muted">n8n: ${esc(d.live.stage)}${d.live.stage === "render" ? ` shot ${d.live.done}/${d.live.total}` : ""}</p>` : ""}
    <div class="row">
      ${busy ? `<button data-a="stop" class="danger" title="Keeps every rendered frame; Resume continues from the next one">Stop rendering</button>` : ""}
      ${d.state === "paused" ? `<button data-a="resume" class="primary">Resume</button>` : ""}
      ${["queued", "paused", "hold"].includes(d.state) ? `<button data-a="start" title="Make this the next Reel; starts now if nothing is rendering">Start next</button>` : ""}
      <button data-a="rerender" ${busy ? "disabled" : ""} title="Renders only shots whose scene, narration or kit changed">Re-render changed</button>
      <button data-a="rerender-all" ${busy ? "disabled" : ""}>Re-render all</button>
      <button data-a="hold">${d.hold ? "Release" : "Hold"}</button>
      <label class="muted">Priority <input id="d-prio" type="number" min="-9" max="9" value="${d.priority || 0}" style="width:4em"></label>
      <button data-a="archive" class="danger" ${busy ? "disabled" : ""}>Archive</button>
      ${d.final ? `<a href="${d.final}" download>Download final.mp4</a>` : ""}
    </div>`;
  $$("#d-head [data-a]").forEach((b) => (b.onclick = () => jobAction(b.dataset.a)));
  $("#d-prio").onchange = async (e) => { const r = await post("/api/priority", { job: d.name, value: Number(e.target.value) }); toast(r.message, r.ok); loadJobs(); };
  const v = $("#d-video");
  let live = $("#d-live");
  if (!live) { live = document.createElement("div"); live.id = "d-live"; v.parentNode.insertBefore(live, v); }
  if (busy && d.frame) {
    const f = d.frame;
    live.innerHTML = `<div class="muted"><strong>Live:</strong> shot ${f.shot} · frame ${f.frame}/${f.frames_total}
      · ${f.frames_done} done in this shot${f.age_s > 60 ? ` · last frame ${Math.round(f.age_s / 60)} min ago` : ""}</div>
      <img src="${f.url}" alt="Newest rendered frame" style="width:100%;border-radius:6px;background:#000">`;
    v.style.display = "none";
  } else {
    live.innerHTML = busy ? `<p class="muted">Live: preparing (voice / storyboard review), no frames yet.</p>` : "";
    v.style.display = busy ? "none" : "";
  }
  if (d.final && ui.videoSrc !== d.final) { ui.videoSrc = d.final; v.src = d.final; }
  if (!d.final) { v.removeAttribute("src"); ui.videoSrc = null; }
  $("#d-video-note").textContent = d.final ? (d.duration ? `${d.duration}s` : "") : "No final video yet.";
  if (!(ui.tab === "script" && ui.scriptDirty)) renderTab();
}

function renderTab() {
  const d = ui.detail, el = $("#d-tab");
  if (!d || !el) return;
  const busy = d.state === "rendering";
  if (ui.tab === "shots") {
    const stale = d.shot_list.filter((s) => s.fresh === false).length;
    el.innerHTML = (d.errors.length ? msgs("Validator errors (fix the script)", d.errors, "bad") : "") +
      `<p class="muted">${d.shot_list.length} shots · ${stale ? `<span class="fresh-no">${stale} out of date</span>` : "all clips current"}.
      “Current” = rendered with this scene, narration length and kit.py.</p>
      <table class="grid"><thead><tr><th>#</th><th>Narration</th><th>Scene</th><th>Sec</th><th>Clip</th><th>Review</th><th></th></tr></thead><tbody>
      ${d.shot_list.map((s) => `<tr><td>${s.id}</td><td>${esc(s.narration)}</td>
        <td class="mono">${esc(s.template)}<br><span class="muted">${esc(s.camera || "")} · ${esc(s.lighting || "")}</span></td>
        <td>${s.seconds ? s.seconds.toFixed(1) : "–"}</td>
        <td class="${s.fresh === true ? "fresh-yes" : s.fresh === false ? "fresh-no" : "fresh-na"}">${s.fresh === true ? "current" : s.fresh === false ? (s.clip ? "stale" : "missing") : "not voiced"}</td>
        <td>${reviewCell(s.review)}</td>
        <td>${s.clip ? `<button data-play="${esc(s.clip)}">Play</button>` : ""}
            <button data-shot="${s.id}" ${busy ? "disabled" : ""}>Re-render</button></td></tr>`).join("")}</tbody></table>`;
    $$("[data-play]", el).forEach((b) => (b.onclick = () => { const v = $("#d-video"); v.src = b.dataset.play; ui.videoSrc = b.dataset.play; v.play(); }));
    $$("[data-shot]", el).forEach((b) => (b.onclick = () => jobAction("rerender-shot", Number(b.dataset.shot))));
  } else if (ui.tab === "review") {
    el.innerHTML = reviewDetail(d);
  } else if (ui.tab === "script") {
    if (d.has_json_only) { el.innerHTML = `<p class="muted">This job has only reel.json (no reel.txt), so edit it in the job folder.</p>`; return; }
    el.innerHTML = `${d.script_file === "draft.txt" ? `<p class="muted">Showing draft.txt (Claude's script that failed checks). Saving creates reel.txt and queues the render.</p>` : ""}
      ${busy ? `<p class="muted">Rendering: editing is locked until it finishes.</p>` : ""}
      <textarea id="d-script" rows="18" spellcheck="false" ${busy ? "disabled" : ""}>${esc(d.script)}</textarea>
      <div class="row"><button id="d-validate">Validate</button><button id="d-save" class="primary" ${busy ? "disabled" : ""}>Save and re-render</button>
      <button id="d-revert" class="ghost">Revert</button></div><div id="d-check"></div>`;
    $("#d-script").oninput = () => (ui.scriptDirty = true);
    $("#d-validate").onclick = async () => showCheck($("#d-check"), await post("/api/validate", { text: $("#d-script").value }));
    $("#d-revert").onclick = () => { ui.scriptDirty = false; renderTab(); };
    $("#d-save").onclick = async () => {
      const r = await post("/api/save", { job: d.name, text: $("#d-script").value });
      toast(r.message, r.ok); if (r.check) showCheck($("#d-check"), r.check);
      if (r.ok) { ui.scriptDirty = false; loadJobs(); loadDetail(); }
    };
  } else if (ui.tab === "facts") {
    const key = "facts:" + d.name;
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(key) || "{}"); } catch (e) { /* storage blocked */ }
    const done = d.facts.filter((_, i) => saved[i]).length;
    el.innerHTML = d.facts.length ? `<p class="muted">${done}/${d.facts.length} checked. Verify each claim before posting.</p>` +
      d.facts.map((f, i) => `<label class="row"><input type="checkbox" data-i="${i}" ${saved[i] ? "checked" : ""}> <span>${esc(f)}</span></label>`).join("")
      : `<p class="muted">No FACT lines in this script.</p>`;
    $$("input", el).forEach((c) => (c.onchange = () => { saved[c.dataset.i] = c.checked; try { localStorage.setItem(key, JSON.stringify(saved)); } catch (e) {} renderTab(); }));
  } else if (ui.tab === "post") {
    el.innerHTML = (d.sound ? `<p>Sound to pick in Instagram: <strong>${esc(d.sound)}</strong></p>` : "") +
      (d.post ? `<pre id="d-post">${esc(d.post)}</pre><button id="d-copy">Copy</button>` : `<p class="muted">post.txt is written when the video is assembled.</p>`);
    if (d.post) $("#d-copy").onclick = () => navigator.clipboard.writeText(d.post).then(() => toast("Copied."), () => toast("Copy blocked by the browser.", false));
  } else if (ui.tab === "claude") {
    const a = d.auto;
    el.innerHTML = a ? `<table class="grid kv"><tbody>
        <tr><td>Topic</td><td>${esc(a.topic)}</td></tr><tr><td>Angle</td><td>${esc(a.angle || "")}</td></tr>
        <tr><td>Reason</td><td>${esc(a.reason || "")}</td></tr>
        <tr><td>Scores</td><td class="mono">M ${a.scores?.M ?? "–"} · O ${a.scores?.O ?? "–"} · F ${a.scores?.F ?? "–"} · B ${a.scores?.B ?? "–"} → ${a.scores?.score ?? "–"}</td></tr>
        <tr><td>Models</td><td class="mono">pick ${esc(a.pick_model)} · write ${esc(a.write_model)}</td></tr>
        <tr><td>Fix rounds</td><td>${esc(a.fix_rounds)}</td></tr><tr><td>Written</td><td>${esc(a.at)}</td></tr></tbody></table>`
      : `<p class="muted">Not written by the automatic Claude step.</p>`;
  } else if (ui.tab === "status") {
    el.innerHTML = `<pre>${esc(JSON.stringify(d.status, null, 1) || "{}")}</pre>` +
      (d.errors.length ? msgs("errors.txt", d.errors, "bad") : "");
  }
}

async function jobAction(a, shot) {
  const d = ui.detail;
  if (!d) return;
  let r;
  if (a === "stop") { if (!confirm("Stop rendering this Reel? Rendered frames are kept and Resume continues exactly where it stopped.")) return; r = await post("/api/stop", { job: d.name }); }
  else if (a === "resume") r = await post("/api/resume", { job: d.name });
  else if (a === "start") r = await post("/api/start", { job: d.name });
  else if (a === "rerender") r = await post("/api/rerender", { job: d.name });
  else if (a === "rerender-all") { if (!confirm("Re-render every shot of this Reel?")) return; r = await post("/api/rerender", { job: d.name, all: true }); }
  else if (a === "rerender-shot") r = await post("/api/rerender", { job: d.name, shot });
  else if (a === "hold") r = await post("/api/hold", { job: d.name, on: !d.hold });
  else if (a === "archive") {
    if (!confirm(`Move ${d.name} to archive/? (Move it back into jobs/ to restore.)`)) return;
    r = await post("/api/archive", { job: d.name });
    if (r.ok) { ui.job = null; $("#detail").innerHTML = `<p class="muted">Select a job.</p>`; }
  }
  toast(r.message, r.ok);
  loadJobs(); if (ui.job) loadDetail();
}

const CRIT = ["subject", "story", "framing", "clarity", "look"];
function stageTag(v, name) {
  if (!v) return `<span class="fresh-na">${name} –</span>`;
  const sc = v.scores || {}, vals = CRIT.map((c) => sc[c]).filter((x) => x != null);
  const low = vals.length ? Math.min(...vals) : null;
  return `<span class="${v.ok ? "fresh-yes" : "fresh-no"}">${name} ${v.ok ? "pass" : "fail"}${low != null ? ` (min ${low})` : ""}</span>`;
}
function reviewCell(r) {
  r = r || {};
  return `${stageTag(r.storyboard, "storyboard")}<br>${stageTag(r.final_stills, "final stills")}<br>${stageTag(r.final, "final")}`;
}
function scoreChips(sc) {
  return CRIT.map((c) => `<span class="state ${sc && sc[c] >= 4 ? "s-done" : sc && sc[c] >= 3 ? "s-hold" : "s-error"}">${c} ${sc && sc[c] != null ? sc[c] : "–"}</span>`).join(" ");
}
function reviewDetail(d) {
  const meta = ["storyboard", "final_stills", "final"].map((st) => {
    const r = (d.review || {})[st];
    if (!r) return `<p class="muted">${st}: not run yet.</p>`;
    const cost = (r.usage || []).reduce((a, u) => a + (u.cost_estimate || 0), 0);
    return `<p class="muted">${st}: ${r.round} round(s)${cost ? ` · ~$${cost.toFixed(3)} of plan usage` : ""}${r.note ? ` · ${esc(r.note)}` : ""}</p>`;
  }).join("");
  return meta + d.shot_list.map((s) => {
    const r = s.review || {};
    const block = (st, label) => {
      const v = r[st];
      if (!v) return "";
      return `<div class="msgs ${v.ok ? "ok" : "bad"}"><strong>${label}: ${v.ok ? "PASS" : "FAIL"}</strong> ${scoreChips(v.scores)}
        ${v.frames && v.frames.length ? `<div class="row">${v.frames.map((u) => `<img src="${u}" alt="" style="width:88px;border-radius:4px">`).join("")}</div>` : ""}
        <div><span class="muted">Claude sees:</span> ${esc(v.seen || "–")}</div>
        ${v.problems && v.problems.length ? `<ul>${v.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
        ${v.fix ? `<div class="mono"><span class="muted">fix:</span> ${esc(v.fix)}</div>` : ""}
        ${v.history && v.history.length > 1 ? `<details><summary>${v.history.length} rounds</summary>${v.history.map((h) =>
          `<div class="action"><strong>round ${h.round}</strong> ${scoreChips(h.scores)}${h.applied ? " · fix applied" : ""}<br>
          <span class="muted">sees:</span> ${esc(h.seen || "")}${h.problems && h.problems.length ? `<br><span class="muted">problems:</span> ${esc(h.problems.join("; "))}` : ""}
          ${h.fix ? `<br><span class="mono">${esc(h.fix)}</span>` : ""}</div>`).join("")}</details>` : ""}</div>`;
    };
    return `<h2>Shot ${s.id} <span class="muted">${esc(s.template)}</span></h2><p>${esc(s.narration)}</p>
      <p class="muted">SHOW: ${esc(s.intent || "(not set; inferred from narration)")}</p>
      ${block("storyboard", "Storyboard (before render)") || ""}${block("final_stills", "Final-quality stills (before render)") || ""}${block("final", "Final render") || ""}
      ${!r.storyboard && !r.final_stills && !r.final ? `<p class="muted">Not reviewed yet.</p>` : ""}`;
  }).join("");
}
function reviewSummary(d) {
  const r = d.review || {};
  if (r.round == null) return `<p class="muted">Not reviewed yet (review runs after rendering, before assembly).</p>`;
  const u = r.usage || {};
  return `<p class="muted">Review round ${r.round}${r.applied ? ` · auto-fixed ${r.applied.length} shot line(s)` : ""}${u.error ? ` · Claude review failed: ${esc(u.error)}` : u.output_tokens ? ` · last Claude call ~${u.output_tokens} output tokens` : ""}${r.rejected ? " · a proposed fix was rejected (it would break the script)" : ""}</p>`;
}
function msgs(title, list, cls = "") {
  return `<div class="msgs ${cls}"><strong>${esc(title)}</strong><ul>${list.map((m) => `<li>${esc(m)}</li>`).join("")}</ul></div>`;
}
function showCheck(el, c) {
  if (!c) return;
  if (!Array.isArray(c.errors)) { el.innerHTML = msgs("Check failed", [c.message || "Unknown error"], "bad"); return; }
  el.innerHTML = (c.ok ? `<div class="msgs ok"><strong>Valid</strong>: ${esc(c.title || "")} · ${c.shots} shots · ${c.words} words</div>` : msgs("Fix these", c.errors, "bad")) +
    (c.fixes?.length ? `<details><summary>${c.fixes.length} small issue(s) auto-repaired on render</summary><ul>${c.fixes.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></details>` : "") +
    (c.notes?.length ? `<details><summary>${c.notes.length} note(s)</summary><ul>${c.notes.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></details>` : "") +
    (c.warnings?.length ? msgs("Review", c.warnings) : "");
}

// ------------------------------------------------------------------ new reel
const TEMPLATE = `TITLE What happens if ...
VOICE am_michael 1.0
STYLE grad:F2E8DC accent:E4572E dark:29335C
SOUND curious ticking build-up
1 | Hook question in the first two seconds? | hook_closeup obj=apple
2 | First step of the story. | journey_path obj=gum shape=sphere color=pink path=esophagus
3 | Second step, escalating. | xray_body organ=stomach highlight=gum
4 | The surprising part. | compare_split a=earth b=moon label_a="Earth" label_b="Moon"
5 | The payoff. | orbit_reveal obj=moon
FACT A claim to verify before posting
`;
function wireNew() {
  $("#write-form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await post("/api/write", { topic: $("#write-topic").value.trim() });
    toast(r.message, r.ok); if (r.ok) $("#write-topic").value = "";
    loadActions();
  };
  $("#btn-new-template").onclick = () => { if (!$("#new-script").value.trim() || confirm("Replace the text with the template?")) $("#new-script").value = TEMPLATE; };
  $("#btn-new-validate").onclick = async () => showCheck($("#new-check"), await post("/api/validate", { text: $("#new-script").value }));
  $("#btn-new-create").onclick = async () => {
    const r = await post("/api/new", { text: $("#new-script").value });
    toast(r.message, r.ok); if (r.check) showCheck($("#new-check"), r.check);
    if (r.ok) { $("#new-script").value = ""; show("jobs"); await loadJobs(); selectJob(r.job); }
  };
}

// ------------------------------------------------------------------ trends, assets, system, actions
async function loadTrends() {
  const t = await get("/api/trends");
  $("#trends-file").textContent = t.file || "none collected yet";
  $("#trend-table tbody").innerHTML = t.items.map((i, n) => `<tr><td>${n + 1}</td><td>${esc(i.title)}</td>
    <td class="mono">${esc(i.sources)}</td><td class="muted">${esc(i.meta)}</td><td><button data-topic="${esc(i.title)}">Write</button></td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">No trends yet. Collect now, or wait for 08:00.</td></tr>`;
  $$("[data-topic]").forEach((b) => (b.onclick = () => { $("#write-topic").value = b.dataset.topic.slice(0, 160); show("new"); $("#write-topic").focus(); }));
  $("#pick-table tbody").innerHTML = t.history.map((h) => `<tr><td>${esc(h.date)}</td><td>${esc(h.topic)}</td><td class="mono">${esc(h.job || "")}</td></tr>`).join("")
    || `<tr><td colspan="3" class="muted">No automatic picks yet.</td></tr>`;
}
let library = [];
async function loadAssets() {
  library = await get("/api/library");
  renderAssets();
}
function renderAssets() {
  const q = $("#asset-search").value.toLowerCase();
  const rows = library.filter((a) => !q || (a.name + " " + a.desc).toLowerCase().includes(q));
  $("#asset-count").textContent = `${rows.length} of ${library.length}`;
  $("#asset-table tbody").innerHTML = rows.map((a) => `<tr><td class="mono">${esc(a.name)}</td><td>${esc(a.desc)}</td><td>${a.size_m ?? ""}</td>
    <td class="mono muted">${esc(a.file)}${a.fallback ? " (fallback: built-in)" : ""}</td><td class="muted">${esc(a.license)}</td>
    <td class="${a.ok ? "fresh-yes" : "fresh-no"}">${a.ok ? "yes" : "missing"}</td></tr>`).join("");
}
async function loadSystem() {
  let s;
  try { s = await get("/api/system"); } catch (e) { $("#health").innerHTML = `<span><span class="dot bad"></span>dashboard server unreachable</span>`; return; }
  const c = s.claude || {};
  const exp = c.expires ? new Date(c.expires) : null;
  const daysLeft = exp ? Math.round((exp - Date.now()) / 864e5) : null;
  $("#health").innerHTML = `<span><span class="dot ${s.n8n ? "ok" : "bad"}"></span>n8n ${s.n8n ? "up" : "down"}</span>
    <span><span class="dot ${s.blender_running ? "warn" : "ok"}"></span>Blender ${s.blender_running ? "rendering" : "idle"}</span>
    <span><span class="dot ${c.logged_in ? (daysLeft !== null && daysLeft < 5 ? "warn" : "ok") : "bad"}"></span>Claude ${c.logged_in ? "logged in" : c.logged_in === false ? "logged out" : "?"}</span>
    <span>${s.disk.free_gb} GB free</span>`;
  if (ui.view !== "system") return;
  $("#sys-table tbody").innerHTML = [
    ["n8n (localhost:5690)", s.n8n ? "running" : "not running: n8n/start.sh"],
    ["Blender processes", s.blender_running],
    ["Claude login", c.logged_in ? `${c.method}, expires ${exp ? exp.toLocaleDateString() : "?"}${daysLeft !== null ? ` (${daysLeft} days)` : ""}` : "not logged in: run claude and log in"],
    ["jobs/ size", s.disk.jobs_mb + " MB"], ["Free disk", s.disk.free_gb + " GB"], ["Library assets", s.library], ["Checked", when(s.now)],
  ].map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("");
  $("#settings-table tbody").innerHTML = Object.entries(s.settings).map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td class="mono">${esc(v)}</td></tr>`).join("");
  $("#exec-table tbody").innerHTML = s.executions.map((x) => `<tr><td>${x.id}</td>
    <td class="${x.status === "success" ? "fresh-yes" : x.status === "running" ? "" : "fresh-no"}">${esc(x.status)}</td>
    <td>${esc(x.mode)}</td><td class="muted">${esc((x.started || "").slice(0, 19))}</td><td>${x.seconds != null ? Math.round(x.seconds / 60 * 10) / 10 + " min" : ""}</td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">No runs yet.</td></tr>`;
}
async function loadActions() {
  let list;
  try { list = await get("/api/actions"); } catch (e) { return; }
  const html = list.length ? list.map((a) => `<div class="action"><span class="state ${a.state === "ok" ? "s-done" : a.state === "running" ? "s-rendering" : "s-error"}">${esc(a.state)}</span>
    ${esc(a.label)} <span class="muted">${esc(a.started)}${a.finished ? "–" + esc(a.finished) : ""}</span>
    ${a.output ? `<details><summary>output</summary><pre>${esc(a.output)}</pre></details>` : ""}</div>`).join("")
    : `<p class="muted">No actions yet in this session.</p>`;
  ["#actions-new", "#actions-trends", "#actions-system"].forEach((s) => { const el = $(s); if (el && el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; } });
}

// ------------------------------------------------------------------ wiring + polling
function wire() {
  $$(".top nav button").forEach((b) => (b.onclick = () => show(b.dataset.view)));
  $("#job-filter").onchange = loadJobs;
  $("#asset-search").oninput = renderAssets;
  $("#btn-queue").onclick = async () => { const r = await post("/api/start_queue"); toast(r.message, r.ok); loadJobs(); };
  $("#btn-run").onclick = async () => {
    if (!confirm("Run the full pipeline now? Claude picks and writes a new Reel (uses your plan), then n8n renders it.")) return;
    const r = await post("/api/run"); toast(r.message, r.ok); loadActions();
  };
  $("#btn-trends").onclick = async () => { const r = await post("/api/trends"); toast(r.message, r.ok); loadActions(); };
  $("#btn-pick").onclick = async () => { const r = await post("/api/pick"); toast(r.message, r.ok); loadActions(); };
  wireNew();
}
let lastTrendsReload = 0;
async function tick() {
  await Promise.all([loadJobs(), loadSystem(), loadActions()]);
  const d = ui.detail;
  if (ui.job && d && (d.state === "rendering" || d.state === "queued")) loadDetail();
  if (ui.view === "trends" && Date.now() - lastTrendsReload > 15000) { lastTrendsReload = Date.now(); loadTrends(); }
}
wire();
tick();
setInterval(tick, 3000);
