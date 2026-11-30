// Transcribe to notes: turn a finished song's stems into notes, then take
// them out as MIDI or MusicXML (POST/GET /api/jobs/{id}/transcription...).
//
// Opened from the Export menu. The dialog owns no audio and no player state:
// it reads the song's job state, starts a run, polls while it runs, and
// builds download links. The server stores the notes as played and works the
// quantised files out from the beat grid on each request, so nothing here is
// cached either, and a corrected grid shows in the next download.

import { t } from "./i18n.js";
import { currentJobId } from "./state.js";
import {
  LOW_CONFIDENCE, REASONS, ROUTES,
  transcribableStems, defaultChoice, downloadQuery, hasNotes, gridWarning,
  stemPhase, overallValue, runPlace, offerLocal, showsRanOn, ranOn, runSummary, clockText,
} from "./transcribeCore.js";

const POLL_MS = 1500;

let config = null;
let els = null;
let jobId = null;
let jobState = null;
let gridInfo = { available: false, confidence: null, known: false };
let running = false;
let pollTimer = null;
// Which stems are ticked. Kept across re-renders while the dialog is open.
let chosen = null;
// Stems whose result arrived during the run being watched.
let runResults = new Set();
let ticker = null;
// Where the run being watched was sent, when this dialog started it with a
// choice of its own ("local" after a failed remote run). null follows the
// setting, which is what /api/config reports.
let runWhere = null;
// The last run this dialog saw end, for the line that says it is over:
// { jobId, total, done, ms }, counted when it ended, so the line stays a
// statement about that run. `ms` is how long it took when the dialog started
// it, and null for a run it picked up half-way, which has no start to count
// from.
let lastRun = null;

// The server says which stems of the run have their result.
function noteRunResults(state) {
  runResults = new Set(state?.transcription_progress?.finished || []);
}

function startTicker() {
  stopTicker();
  // The elapsed time beside the stem being transcribed moves once a second.
  ticker = setInterval(() => { if (running) renderStems(); }, 1000);
}
function stopTicker() {
  if (ticker) clearInterval(ticker);
  ticker = null;
}

// `fresh` asks again: where a run goes is a setting, and it can change while
// the page is open (Settings > General > Transcription server).
async function loadConfig(fresh = false) {
  if (config && !fresh) return config;
  try {
    const res = await fetch("/api/config", fresh ? { cache: "no-store" } : undefined);
    if (res.ok) config = await res.json();
    else if (!config) config = {};
  } catch (e) {
    console.warn("[transcribe] could not read /api/config:", e);
    if (!config) config = {};
  }
  return config;
}

export function transcriptionAvailable() {
  return Boolean(config?.transcription_available);
}

/** What /api/config says about transcription, read once. For the Notation
 * view (notation/notation.js), which is offered only where notes can be made. */
export function transcriptionConfig() {
  return loadConfig();
}

// A run ended: the song's notes may have changed. The Notation view redraws.
function announceChange(id) {
  document.dispatchEvent(new CustomEvent("stemdeck:transcription-changed", { detail: { id } }));
}

function stemLabel(name) {
  const key = `stem.${name}`;
  const label = t(key);
  return label === key ? name : label;
}

function reasonText(code, fallback) {
  if (code && REASONS.includes(code)) return t(`transcribe.reason.${code}`);
  return fallback || t("transcribe.reason.worker_failed");
}

// When the client first saw each (stem, phase): the elapsed time shown beside
// the stem being worked on. Client-side, so a browser on another machine with
// another clock still counts from when it started watching.
let phaseSeen = { key: null, at: 0 };

function elapsedText(key) {
  if (phaseSeen.key !== key) phaseSeen = { key, at: Date.now() };
  return clockText(Date.now() - phaseSeen.at);
}

// What a stem's row says while a run is in progress, or null when the run
// has nothing to say about it (not part of this run, or already finished).
function runningText(name, entry, progress) {
  if (!running || !progress || !progress.stems?.includes(name)) return null;
  const phase = stemPhase(name, entry, progress);
  if (phase === "done") return null;
  if (phase === "waiting") return t("transcribe.progress.waiting");
  if (phase === "downloading") {
    return progress.percent == null
      ? t("transcribe.progress.downloading")
      : t("transcribe.progress.downloadingPercent", { n: progress.percent });
  }
  if (phase === "loading") return t("transcribe.progress.loading");
  return t("transcribe.progress.transcribing", { time: elapsedText(`${name}:transcribing`) });
}

function statusText(entry) {
  if (!entry) return t("transcribe.status.none");
  if (entry.status === "done") return t("transcribe.status.done", { n: entry.notes ?? 0 });
  if (entry.status === "skipped") return t("transcribe.status.skipped");
  return reasonText(entry.code);
}

// The line under the hint: where the stems chosen now would be transcribed.
// With a server set up it names the address they are sent to, before
// anything is sent.
function renderWhere() {
  const place = runPlace(config, running ? runWhere : null);
  els.where.hidden = !place;
  if (!place) return;
  els.where.dataset.place = place.place;
  els.where.textContent = place.place === "remote"
    ? t("transcribe.where.remote", { host: place.host })
    : t("transcribe.where.local");
}

function renderStems() {
  const names = transcribableStems(jobState, config?.transcription_routes);
  if (!chosen) chosen = defaultChoice(names, jobState?.stem_presence);
  const stemsState = jobState?.transcription_stems || {};
  const tagPlace = showsRanOn(stemsState, config);
  els.stems.replaceChildren();
  for (const name of names) {
    const row = document.createElement("label");
    row.className = "transcribe-stem";
    row.dataset.stem = name;
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = chosen.has(name);
    box.disabled = running;
    box.addEventListener("change", () => {
      if (box.checked) chosen.add(name);
      else chosen.delete(name);
      renderActions();
    });
    const label = document.createElement("span");
    label.className = "transcribe-stem-name";
    label.textContent = stemLabel(name);
    const route = document.createElement("span");
    route.className = "transcribe-stem-route";
    const kind = config?.transcription_routes?.[name];
    route.textContent = ROUTES.includes(kind) ? t(`transcribe.route.${kind}`) : "";
    const status = document.createElement("span");
    // A stem in this run shows the run's word on it until its result is in:
    // an older result from an earlier run is about to be replaced.
    const progress = jobState?.transcription_progress;
    const inRun = running && progress?.stems?.includes(name);
    const fresh = inRun ? runResults.has(name) : true;
    const entry = fresh ? stemsState[name] : null;
    const live = runningText(name, entry, progress);
    status.className = `transcribe-stem-status${!live && entry?.status === "error" ? " is-error" : ""}`;
    status.dataset.status = live ? stemPhase(name, entry, progress) : (entry?.status || "none");
    status.textContent = live ?? statusText(entry);
    row.append(box, label, route, status);
    // Where this stem's notes were made: here, or on the server.
    const madeOn = !live && tagPlace ? ranOn(entry) : null;
    if (madeOn) {
      const place = document.createElement("span");
      place.className = "transcribe-stem-place";
      place.dataset.ranOn = madeOn;
      place.textContent = t(`transcribe.ranOn.${madeOn}`);
      row.classList.add("has-place");
      row.append(place);
    }
    els.stems.append(row);
  }
}

function renderProgress() {
  const progress = running ? jobState?.transcription_progress : null;
  els.progress.hidden = !progress;
  if (!progress) return;
  const total = progress.total || progress.stems?.length || 0;
  const done = Math.min(total, runResults.size);
  els.progressText.textContent = t("transcribe.progress.overall", { done, total });
  els.progressBar.max = Math.max(1, total);
  els.progressBar.value = overallValue(done, total, progress);
}

function renderActions() {
  renderProgress();
  renderWhere();
  const stemsState = jobState?.transcription_stems || {};
  els.start.disabled = running || !chosen || chosen.size === 0;
  els.start.textContent = running ? t("transcribe.running") : t("transcribe.start");
  els.cancel.hidden = !running;

  // The run's own failure (a cancel, a stall, the app closing). A stem that
  // failed inside a finished run says so on its row instead.
  const failed = !running && jobState?.transcription === "error";
  els.error.hidden = !failed;
  if (failed) els.error.textContent = reasonText(jobState.transcription_reason, jobState.transcription_message);
  // A run that ended without a failure of its own says so in words. Without
  // this the only sign is the button going back to "Transcribe".
  const over = !running && !failed && lastRun?.jobId === jobId && lastRun.total > 0;
  els.finished.hidden = !over;
  if (over) {
    const { done, total } = lastRun;
    els.finished.textContent = lastRun.ms == null
      ? t("transcribe.finishedNoTime", { done, total })
      : t("transcribe.finished", { done, total, time: clockText(lastRun.ms) });
  }
  // Offered, never done by itself: the server could not be used, and this
  // computer can do the work. Where it cannot, there is nothing to offer.
  els.runLocal.hidden = !offerLocal(jobState, config, running);

  const ready = hasNotes(stemsState);
  els.downloads.hidden = !ready;
  if (!ready) {
    els.warning.hidden = true;
    return;
  }
  const parts = Number(els.parts.value) || config?.quantize_parts_default || 4;
  const base = `/api/jobs/${jobId}/transcription`;
  els.midiPlayed.href = `${base}.mid${downloadQuery(chosen, stemsState)}`;
  els.midiQuantised.href = `${base}.mid${downloadQuery(chosen, stemsState, { quantize: true, parts })}`;
  els.musicxml.href = `${base}.musicxml${downloadQuery(chosen, stemsState, { parts })}`;
  const noGrid = gridInfo.known && !gridInfo.available;
  for (const link of [els.midiQuantised, els.musicxml]) {
    link.classList.toggle("is-disabled", noGrid);
    link.setAttribute("aria-disabled", String(noGrid));
    if (noGrid) link.removeAttribute("href");
  }
  els.parts.disabled = noGrid;
  const warning = gridWarning(gridInfo);
  els.warning.hidden = !warning;
  els.warning.dataset.kind = warning || "";
  if (warning === "no-grid") els.warning.textContent = t("transcribe.noGrid");
  else if (warning === "low-confidence") {
    els.warning.textContent = t("transcribe.lowConfidence", { n: Math.round(gridInfo.confidence) });
  }
}

function render() {
  renderStems();
  renderActions();
}

async function fetchJob() {
  const res = await fetch(`/api/jobs/${jobId}`);
  if (!res.ok) throw new Error(`job state ${res.status}`);
  return res.json();
}

// Whether the song can be quantised, and how sure its grid is. Asked only
// once there are notes: the endpoint answers 404 before that.
async function fetchGridInfo() {
  gridInfo = { available: false, confidence: null, known: false };
  if (!hasNotes(jobState?.transcription_stems)) return;
  try {
    const res = await fetch(`/api/jobs/${jobId}/transcription`);
    if (!res.ok) return;
    const body = await res.json();
    gridInfo = {
      available: Boolean(body.quantize_available),
      confidence: typeof body.grid?.confidence === "number" ? body.grid.confidence : null,
      known: true,
    };
  } catch (e) {
    console.warn("[transcribe] could not read the transcription:", e);
  }
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

function startPolling() {
  stopPolling();
  const forJob = jobId;
  pollTimer = setInterval(async () => {
    if (jobId !== forJob) return stopPolling();
    try {
      const state = await fetchJob();
      if (jobId !== forJob || !running) return;
      // The first polls can land before the server has marked the run: keep
      // the list of stems we asked for until it reports its own.
      const progress = state.transcription_progress || jobState.transcription_progress;
      jobState = { ...state, transcription: "running", transcription_progress: progress };
      noteRunResults(jobState);
      render();
    } catch (e) {
      console.warn("[transcribe] poll failed:", e);
    }
  }, POLL_MS);
}

// `where` is "local" for "Run on this computer instead"; null follows the
// setting.
async function start(where = null) {
  if (running || !chosen?.size) return;
  const forJob = jobId;
  runWhere = where === "local" ? "local" : null;
  const names = transcribableStems(jobState, config?.transcription_routes).filter((n) => chosen.has(n));
  running = true;
  runResults = new Set();
  lastRun = null;
  const startedAt = Date.now();
  jobState = {
    ...jobState,
    transcription: "running",
    transcription_reason: null,
    transcription_progress: { stems: names, stem: null, phase: "starting", percent: null, done: 0, total: names.length, finished: [] },
  };
  render();
  startPolling();
  startTicker();
  let body = null;
  try {
    const res = await fetch(`/api/jobs/${forJob}/transcription`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(runWhere ? { stems: names, where: runWhere } : { stems: names }),
    });
    body = await res.json().catch(() => null);
    if (!res.ok && !(body && "transcription" in body)) {
      // Refused before it started (busy, already running, not available here).
      body = {
        ...jobState,
        transcription: "error",
        transcription_reason: body?.transcription_reason || (res.status === 409 ? "worker_failed" : null),
        transcription_message: body?.transcription_message || (typeof body?.detail === "string" ? body.detail : null),
      };
    }
  } catch (e) {
    console.warn("[transcribe] request failed:", e);
    body = { ...jobState, transcription: "error", transcription_reason: "worker_failed" };
  }
  stopPolling();
  stopTicker();
  announceChange(forJob);
  if (jobId !== forJob) return;
  running = false;
  jobState = body;
  lastRun = { jobId: forJob, ms: Date.now() - startedAt, ...runSummary(names, body?.transcription_stems) };
  await fetchGridInfo();
  if (jobId === forJob) render();
}

async function cancel() {
  if (!running) return;
  els.cancel.disabled = true;
  try {
    await fetch(`/api/jobs/${jobId}/cancel`, { method: "POST" });
  } catch (e) {
    console.warn("[transcribe] cancel failed:", e);
  } finally {
    els.cancel.disabled = false;
  }
}

function hide() {
  stopTicker();
  els.dialog.classList.add("hidden");
  // A run keeps going on the server; only the watching stops.
  stopPolling();
}

export async function openTranscribeDialog(forJobId = currentJobId) {
  if (!els || !forJobId) return;
  // Asked each time it opens: the dialog says where the stems will go, and
  // that must be what the server would do now.
  await loadConfig(true);
  if (!transcriptionAvailable()) return;
  if (jobId !== forJobId) {
    chosen = null;
    running = false;
    lastRun = null;
  }
  jobId = forJobId;
  try {
    jobState = await fetchJob();
  } catch (e) {
    console.warn("[transcribe] could not read the song:", e);
    return;
  }
  running = jobState.transcription === "running";
  await fetchGridInfo();
  render();
  els.dialog.classList.remove("hidden");
  els.close.focus();
  if (running) {
    noteRunResults(jobState);
    startTicker();
    // Opened on a run started elsewhere (another window, before a reload):
    // watch it until the song stops saying it is running.
    stopPolling();
    const watched = jobId;
    // The song stops listing the run's stems once the run is over.
    let watchedNames = jobState.transcription_progress?.stems || [];
    pollTimer = setInterval(async () => {
      try {
        const state = await fetchJob();
        if (jobId !== watched) return stopPolling();
        jobState = state;
        noteRunResults(state);
        if (state.transcription === "running") {
          watchedNames = state.transcription_progress?.stems || watchedNames;
        } else if (running) {
          lastRun = { jobId: watched, ms: null, ...runSummary(watchedNames, state.transcription_stems) };
        }
        if (state.transcription !== "running") {
          running = false;
          stopPolling();
          stopTicker();
          announceChange(watched);
          await fetchGridInfo();
        }
        render();
      } catch (e) {
        console.warn("[transcribe] poll failed:", e);
      }
    }, POLL_MS);
  }
}

// Wire the dialog and its Export-menu row. Returns the row, hidden where
// transcription cannot run (Intel Macs), so the menu can skip it.
export async function initTranscribe() {
  const dialog = document.getElementById("transcribeDialog");
  const item = document.getElementById("t-export-transcribe");
  if (!dialog || !item) return null;
  els = {
    dialog,
    close: document.getElementById("transcribeClose"),
    stems: document.getElementById("transcribeStems"),
    where: document.getElementById("transcribeWhere"),
    runLocal: document.getElementById("transcribeRunLocal"),
    start: document.getElementById("transcribeStart"),
    cancel: document.getElementById("transcribeCancel"),
    error: document.getElementById("transcribeError"),
    finished: document.getElementById("transcribeFinished"),
    downloads: document.getElementById("transcribeDownloads"),
    parts: document.getElementById("transcribeParts"),
    warning: document.getElementById("transcribeWarning"),
    midiPlayed: document.getElementById("transcribeMidiPlayed"),
    midiQuantised: document.getElementById("transcribeMidiQuantised"),
    musicxml: document.getElementById("transcribeMusicxml"),
  };
  // Built here, not in index.html: one row under the buttons, shown only
  // while a run is in progress.
  const row = document.createElement("div");
  row.className = "transcribe-progress";
  row.id = "transcribeProgress";
  row.hidden = true;
  const text = document.createElement("span");
  text.id = "transcribeProgressText";
  const bar = document.createElement("progress");
  bar.id = "transcribeProgressBar";
  bar.max = 1;
  bar.value = 0;
  row.setAttribute("role", "status");
  row.append(text, bar);
  els.start.parentElement.after(row);
  els.progress = row;
  els.progressText = text;
  els.progressBar = bar;
  els.close.addEventListener("click", hide);
  dialog.addEventListener("click", (e) => { if (e.target === dialog) hide(); });
  dialog.addEventListener("keydown", (e) => { if (e.code === "Escape") hide(); });
  els.start.addEventListener("click", () => start());
  els.runLocal.addEventListener("click", () => start("local"));
  els.cancel.addEventListener("click", cancel);
  els.parts.addEventListener("change", renderActions);
  for (const link of [els.midiQuantised, els.musicxml]) {
    link.addEventListener("click", (e) => {
      if (link.getAttribute("aria-disabled") === "true") e.preventDefault();
    });
  }
  await loadConfig();
  item.hidden = !transcriptionAvailable();
  // A server set up or switched off in Settings changes whether there is
  // anything to offer (a Mac that cannot transcribe by itself) and where a
  // run would go.
  document.addEventListener("stemdeck:transcription-server-changed", async () => {
    await loadConfig(true);
    item.hidden = !transcriptionAvailable();
    if (!els.dialog.classList.contains("hidden")) render();
  });
  const def = String(config?.quantize_parts_default || 4);
  if ([...els.parts.options].some((o) => o.value === def)) els.parts.value = def;
  return item;
}
