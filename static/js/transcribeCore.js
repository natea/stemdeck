// The parts of the Transcribe dialog (transcribe.js) that are plain data in,
// plain data out: which stems can be chosen, what a download link asks for,
// and when the beat grid deserves a warning. No DOM and no imports, so they
// run under node (tests/js/transcribe.test.mjs).

// Below this, the beat grid is too unsure to quantise against without a word.
export const LOW_CONFIDENCE = 60;
export const ROUTES = ["crepe", "piano", "mt3"];
// app/core/transcription_outcome.py CODES. Each has a transcribe.reason.* string.
export const REASONS = [
  "dependency_missing", "model_unavailable", "out_of_memory", "worker_failed",
  "timeout", "cancelled", "interrupted", "unsupported_platform", "no_beat_grid",
  "remote_unreachable", "remote_unauthorized", "remote_busy", "remote_incompatible", "remote_lost",
];
// The reasons that are about the link to a transcription server, not about
// the transcription: app/core/transcription_outcome.py REMOTE_CODES.
export const REMOTE_REASONS = [
  "remote_unreachable", "remote_unauthorized", "remote_busy", "remote_incompatible", "remote_lost",
];

// The stems the server can transcribe for this song, in the song's order.
export function transcribableStems(state, routes) {
  const names = (state?.stems || []).map((s) => s?.name).filter(Boolean);
  return names.filter((n) => routes && Object.prototype.hasOwnProperty.call(routes, n));
}

// Ticked by default: every stem that is not silent. A song without presence
// data ticks everything; the worker skips a silent stem either way.
export function defaultChoice(names, presence) {
  return new Set(names.filter((n) => !presence || presence[n] == null || presence[n] > 0));
}

// The query string for a download: the ticked stems that have notes, or
// every transcribed stem when none of the ticked ones do.
export function downloadQuery(chosenNames, stemsState, { quantize = false, parts = null } = {}) {
  const withNotes = [...chosenNames].filter(
    (n) => stemsState?.[n]?.status === "done" && stemsState[n].notes > 0,
  );
  const params = new URLSearchParams();
  if (withNotes.length) params.set("stems", withNotes.join(","));
  if (quantize) params.set("quantize", "1");
  if (parts != null) params.set("parts", String(parts));
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

export function hasNotes(stemsState) {
  return Object.values(stemsState || {}).some((s) => s?.status === "done" && s.notes > 0);
}

// What to warn about before someone trusts a quantised file: "no-grid" when
// the song cannot be quantised at all, "low-confidence" when its grid is
// unsure, null otherwise (including before the answer is known).
export function gridWarning(info) {
  if (!info?.known) return null;
  if (!info.available) return "no-grid";
  if (info.confidence != null && info.confidence < LOW_CONFIDENCE) return "low-confidence";
  return null;
}

// Where one stem of a running transcription stands: "done" once its result is
// in, the run's own phase when it is the stem being worked on, else "waiting".
// A run that is between stems ("starting", "finishing") has no current stem.
export function stemPhase(name, entry, progress) {
  if (entry) return "done";
  if (progress?.stem === name) {
    return ["downloading", "loading", "transcribing"].includes(progress.phase) ? progress.phase : "transcribing";
  }
  return "waiting";
}

// The overall bar: finished stems, plus half a stem for the one in progress,
// so the bar moves when a long stem starts and never reaches the end early.
export function overallValue(done, total, progress) {
  if (!total) return 0;
  const working = progress?.stem && done < total ? 0.5 : 0;
  return Math.min(total, done + working);
}

// How a run that has ended came out, for the line that says it is over: of
// the stems it was asked for, how many have notes to show for it. A silent
// stem that was skipped and a stem that failed are not among them; their own
// rows say which.
export function runSummary(names, stemsState) {
  const asked = [...(names || [])];
  return {
    total: asked.length,
    done: asked.filter((n) => stemsState?.[n]?.status === "done").length,
  };
}

// A length of time as minutes and seconds: 103000 ms is "1:43".
export function clockText(ms) {
  const secs = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
}

// -- a transcription server (openspec change add-remote-transcription) --------

// Where a run started now would happen, from /api/config: { place: "remote",
// host } when stems go to a server, { place: "local" } when they stay here,
// null where nothing can transcribe. `where` is a choice made for one run
// ("local" after a failed remote run) and wins over the setting.
export function runPlace(config, where = null) {
  const local = Boolean(config?.transcription_local_available);
  if (where === "local") return local ? { place: "local" } : null;
  if (config?.transcription_runs_on === "remote") {
    return { place: "remote", host: config.transcription_remote_host || "" };
  }
  if (config?.transcription_runs_on === "local" || (config?.transcription_runs_on == null && local)) {
    return { place: "local" };
  }
  return null;
}

// Whether to offer "Run on this computer instead": the last run was sent to
// the server and the link failed, and this computer can transcribe by
// itself. Never offered while a run is going, and never taken without a click.
export function offerLocal(state, config, running = false) {
  if (running || state?.transcription !== "error") return false;
  if (!REMOTE_REASONS.includes(state.transcription_reason)) return false;
  return Boolean(config?.transcription_local_available);
}

// Whether a stem's row says where it was transcribed. Only when there is
// something to tell apart: a server is set up, or some stem was made on one.
// With neither, every stem was made here and saying so on each row is noise.
export function showsRanOn(stemsState, config) {
  if (config?.transcription_runs_on === "remote") return true;
  return Object.values(stemsState || {}).some((s) => s?.ran_on === "remote");
}

// "remote" or "local" for a stem with a result, else null. A result from
// before stems could be sent anywhere has no such field and was made here.
export function ranOn(entry) {
  if (!entry || (entry.status !== "done" && entry.status !== "skipped")) return null;
  return entry.ran_on === "remote" ? "remote" : "local";
}

// Whether an address typed for a transcription server would carry the access
// token and the audio across a network in the clear: plain http to a host
// that is not this machine, not on a private or tailnet range, and not a
// .ts.net name. An address that cannot be read is not warned about here: the
// server refuses it when it is saved.
export function plainHttpRisk(address) {
  let text = String(address ?? "").trim();
  if (!text) return false;
  if (!text.includes("://")) text = `http://${text}`;
  let url;
  try {
    url = new URL(text);
  } catch {
    return false;
  }
  if (url.protocol !== "http:") return false;
  const host = url.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  if (!host) return false;
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".ts.net")) return false;
  const v4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const a = Number(v4[1]);
    const b = Number(v4[2]);
    if (a === 127 || a === 10) return false;
    if (a === 172 && b >= 16 && b <= 31) return false;
    if (a === 192 && b === 168) return false;
    if (a === 169 && b === 254) return false;
    // 100.64.0.0/10 is where a tailnet's own addresses are.
    if (a === 100 && b >= 64 && b <= 127) return false;
    return true;
  }
  if (host.includes(":")) {
    // Loopback, unique local (fc00::/7) and link-local (fe80::/10).
    return !(host === "::1" || /^f[cd]/.test(host) || /^fe[89ab]/.test(host));
  }
  // A name with no dot only resolves on the network this machine is on.
  if (!host.includes(".") || /\.(local|lan|internal|home\.arpa)$/.test(host)) return false;
  return true;
}
