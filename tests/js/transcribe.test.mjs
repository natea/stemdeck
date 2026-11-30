// Transcribe to Notes (openspec change add-stem-transcription): the dialog's
// pure logic, and the strings, markup, Guide entry and code naming the same
// keys and ids in all ten languages.
//
// Run:  node tests/js/transcribe.test.mjs

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { TRANSLATIONS } from "../../static/js/i18n.js";
import {
  LOW_CONFIDENCE, REASONS, REMOTE_REASONS, ROUTES,
  transcribableStems, defaultChoice, downloadQuery, hasNotes, gridWarning,
  stemPhase, overallValue, runPlace, offerLocal, showsRanOn, ranOn, plainHttpRisk, runSummary, clockText,
} from "../../static/js/transcribeCore.js";

let pass = 0,
  fail = 0;
const check = (name, cond, detail = "") => {
  if (cond) {
    pass++;
    console.log(`PASS  ${name}`);
  } else {
    fail++;
    console.log(`FAIL  ${name}${detail ? "  -- " + detail : ""}`);
  }
};
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

const read = (p) => readFileSync(fileURLToPath(new URL(`../../${p}`, import.meta.url)), "utf8");
const html = read("static/index.html");
const help = read("static/js/helpMode.js");
const main = read("static/js/main.js");
const dialog = read("static/js/transcribe.js");
const css = read("static/css/daw.css");
const outcome = read("app/core/transcription_outcome.py");
const config = read("app/core/config.py");
const catalog = read("static/js/catalog.js");

// -- pure logic -------------------------------------------------------------

const routes = { vocals: "crepe", bass: "crepe", piano: "piano", drums: "mt3", guitar: "mt3" };
const state = {
  stems: [{ name: "original" }, { name: "vocals" }, { name: "drums" }, { name: "bass" }, { name: "piano" }, {}],
  stem_presence: { vocals: 80, drums: 60, bass: 40, piano: 0 },
};
const names = transcribableStems(state, routes);
check("only routed stems can be chosen, in the song's order", same(names, ["vocals", "drums", "bass", "piano"]), names.join(","));
check("no routes, no stems", same(transcribableStems(state, null), []));
check("no song, no stems", same(transcribableStems(null, routes), []));

check(
  "a silent stem starts unticked",
  same([...defaultChoice(names, state.stem_presence)], ["vocals", "drums", "bass"]),
);
check("a song with no presence data ticks every stem", defaultChoice(names, null).size === 4);
check("a stem missing from the presence data stays ticked", defaultChoice(["guitar"], { vocals: 0 }).has("guitar"));

const done = (n) => ({ status: "done", notes: n });
const stemsState = { vocals: done(12), bass: done(40), piano: { status: "skipped", notes: 0 }, drums: { status: "error", notes: 0 } };
check("there are notes once a stem is done", hasNotes(stemsState));
check("skipped and failed stems are not notes", !hasNotes({ piano: stemsState.piano, drums: stemsState.drums }));
check("an empty done stem is not notes", !hasNotes({ vocals: done(0) }));
check("no state, no notes", !hasNotes(undefined));

check(
  "a download asks for the ticked stems that have notes",
  downloadQuery(new Set(["vocals", "bass", "piano", "drums"]), stemsState) === "?stems=vocals%2Cbass",
  downloadQuery(new Set(["vocals", "bass", "piano", "drums"]), stemsState),
);
check(
  "with none of the ticked stems transcribed it asks for every stem",
  downloadQuery(new Set(["piano"]), stemsState) === "",
);
check(
  "a quantised download carries the resolution",
  downloadQuery(new Set(["bass"]), stemsState, { quantize: true, parts: 3 }) === "?stems=bass&quantize=1&parts=3",
);
check(
  "the score carries the resolution without the quantize flag",
  downloadQuery(new Set(["bass"]), stemsState, { parts: 4 }) === "?stems=bass&parts=4",
);

check("no warning before the grid is known", gridWarning({ known: false, available: false }) === null);
check("no grid is a warning", gridWarning({ known: true, available: false, confidence: null }) === "no-grid");
check("an unsure grid is a warning", gridWarning({ known: true, available: true, confidence: LOW_CONFIDENCE - 1 }) === "low-confidence");
check("a sure grid is not", gridWarning({ known: true, available: true, confidence: LOW_CONFIDENCE }) === null);
check("a grid with no confidence is not", gridWarning({ known: true, available: true, confidence: null }) === null);

// -- progress of a running transcription ---------------------------------------

const run = { stems: ["vocals", "bass", "guitar"], stem: "bass", phase: "transcribing", percent: null, done: 1, total: 3, finished: ["vocals"] };
check("a stem with its result is done", stemPhase("vocals", done(12), run) === "done");
check("the stem being worked on has the run's phase", stemPhase("bass", null, run) === "transcribing");
check("a stem not reached yet is waiting", stemPhase("guitar", null, run) === "waiting");
check("a download is shown as one", stemPhase("bass", null, { ...run, phase: "downloading", percent: 40 }) === "downloading");
check("loading a model is shown as that", stemPhase("bass", null, { ...run, phase: "loading" }) === "loading");
check("between stems nothing is current", stemPhase("bass", null, { ...run, stem: null, phase: "starting" }) === "waiting");
check("an unknown phase reads as transcribing", stemPhase("bass", null, { ...run, phase: "?" }) === "transcribing");
check("the bar counts finished stems plus half the current one", overallValue(1, 3, run) === 1.5);
check("the bar is empty before the first stem starts", overallValue(0, 3, { ...run, stem: null }) === 0);
check("the bar is full only when every stem is done", overallValue(3, 3, run) === 3 && overallValue(2, 3, run) < 3);
check("no stems, no bar", overallValue(0, 0, run) === 0);

// The line that says a run is over.
const ended = { vocals: done(12), bass: done(0), piano: { status: "skipped", notes: 0 }, drums: { status: "error", code: "out_of_memory" } };
check("a finished run counts the stems that were transcribed", same(runSummary(["vocals", "bass"], ended), { total: 2, done: 2 }));
check("a skipped and a failed stem are asked for but not transcribed", same(runSummary(["vocals", "piano", "drums"], ended), { total: 3, done: 1 }));
check("stems outside the run are not counted", same(runSummary(["vocals"], ended), { total: 1, done: 1 }));
check("a stem with no result yet is not transcribed", same(runSummary(["guitar"], ended), { total: 1, done: 0 }));
check("no run, nothing to count", same(runSummary(null, ended), { total: 0, done: 0 }) && same(runSummary(["vocals"], null), { total: 1, done: 0 }));
check("a run's length reads as minutes and seconds", clockText(103_400) === "1:43" && clockText(9_000) === "0:09" && clockText(1_293_700) === "21:33");
check("a length that makes no sense reads as none", clockText(-5) === "0:00" && clockText(undefined) === "0:00");

// -- a transcription server: where a run goes, and what the dialog offers -----

const here = { transcription_local_available: true, transcription_runs_on: "local", transcription_remote_host: null };
const there = { transcription_local_available: true, transcription_runs_on: "remote", transcription_remote_host: "spark:8766" };
const intel = { transcription_local_available: false, transcription_runs_on: "remote", transcription_remote_host: "spark:8766" };
const nowhere = { transcription_local_available: false, transcription_runs_on: null, transcription_remote_host: null };
check("with no server a run happens here", same(runPlace(here), { place: "local" }));
check("with a server it names the host stems go to", same(runPlace(there), { place: "remote", host: "spark:8766" }));
check("a run asked to stay here stays here, server or not", same(runPlace(there, "local"), { place: "local" }));
check("a machine that cannot transcribe has nowhere without a server", runPlace(nowhere) === null);
check("and cannot be asked to run here", runPlace(intel, "local") === null);
check("an older server's config still reads as here", same(runPlace({ transcription_local_available: true }), { place: "local" }));
check("no config, nowhere", runPlace(null) === null);

const failedOn = (reason) => ({ transcription: "error", transcription_reason: reason });
for (const reason of REMOTE_REASONS) {
  check(`running here is offered after ${reason}`, offerLocal(failedOn(reason), there));
  check(`but not where this computer cannot transcribe (${reason})`, !offerLocal(failedOn(reason), intel));
}
check("not offered for a failure that is not the link's", !offerLocal(failedOn("out_of_memory"), there));
check("not offered after a cancel", !offerLocal(failedOn("cancelled"), there));
check("not offered while a run is going", !offerLocal(failedOn("remote_lost"), there, true));
check("not offered when the last run was fine", !offerLocal({ transcription: "done" }, there));
check("every link reason is a reason", REMOTE_REASONS.every((r) => REASONS.includes(r)));

const madeHere = { status: "done", notes: 3, ran_on: "local" };
const madeThere = { status: "done", notes: 3, ran_on: "remote" };
check("a result says where it was made", ranOn(madeThere) === "remote" && ranOn(madeHere) === "local");
check("a result from before this reads as made here", ranOn({ status: "done", notes: 3 }) === "local");
check("a skipped stem was looked at somewhere too", ranOn({ status: "skipped", notes: 0, ran_on: "remote" }) === "remote");
check("a failed stem has no place", ranOn({ status: "error", ran_on: "remote" }) === null && ranOn(null) === null);
check("with no server and all made here, rows say nothing about place", !showsRanOn({ bass: madeHere }, here));
check("with a server set up, rows say where", showsRanOn({ bass: madeHere }, there));
check("a stem made on a server says so after the server is gone", showsRanOn({ bass: madeThere }, here));

for (const safe of [
  "", "   ", "https://gpu.example.com", "http://localhost:8766", "http://127.0.0.1:8766", "127.0.0.1:8766",
  "http://[::1]:8766", "http://192.168.1.20:8766", "http://10.0.0.5:8766", "http://172.16.4.4:8766",
  "http://172.31.255.1:8766", "http://100.101.102.103:8766", "http://spark.tail1234.ts.net:8766", "spark:8766",
  "http://spark.local:8766", "http://[fd7a:115c:a1e0::1]:8766", "http://169.254.10.1", "not a url at all",
]) {
  check(`no warning for ${JSON.stringify(safe)}`, plainHttpRisk(safe) === false);
}
for (const risky of [
  "http://gpu.example.com:8766", "gpu.example.com:8766", "http://8.8.8.8:8766", "http://172.32.0.1:8766",
  "http://100.63.0.1:8766", "http://100.128.0.1", "http://[2001:db8::1]:8766", "HTTP://Example.COM",
  "http://ts.net.evil.example",
]) {
  check(`a warning for ${JSON.stringify(risky)}`, plainHttpRisk(risky) === true);
}

// -- the client's tables match the server's ----------------------------------

const serverCodes = [...outcome.matchAll(/^([A-Z_]+) = "([a-z_]+)"$/gm)].map((m) => m[2]).sort();
check("every server reason code has a client entry", same([...REASONS].sort(), serverCodes), serverCodes.join(","));
const serverRoutes = config.match(/TRANSCRIBERS: tuple\[str, \.\.\.\] = \(([^)]*)\)/)[1].match(/[a-z0-9]+/g);
check("every transcriber has a client entry", same([...ROUTES].sort(), [...serverRoutes].sort()), serverRoutes.join(","));

// -- strings ----------------------------------------------------------------

const KEYS = [
  "export.transcribe",
  "export.transcribeDesc",
  "help.exportTranscribe",
  "transcribe.title",
  "transcribe.hint",
  "transcribe.closeAria",
  "transcribe.start",
  "transcribe.running",
  "transcribe.cancel",
  "transcribe.status.none",
  "transcribe.status.done",
  "transcribe.status.skipped",
  "transcribe.resolution",
  "transcribe.midiPlayed",
  "transcribe.midiQuantised",
  "transcribe.musicxml",
  "transcribe.noGrid",
  "transcribe.lowConfidence",
  "transcribe.progress.waiting",
  "transcribe.progress.downloading",
  "transcribe.progress.downloadingPercent",
  "transcribe.progress.loading",
  "transcribe.progress.transcribing",
  "transcribe.progress.overall",
  "transcribe.finished",
  "transcribe.finishedNoTime",
  "transcribe.where.local",
  "transcribe.where.remote",
  "transcribe.ranOn.local",
  "transcribe.ranOn.remote",
  "transcribe.runLocal",
  // Settings > General > Transcription server.
  "settings.group.transcription",
  "settings.remote.title",
  "settings.remote.desc",
  "settings.remote.privacy",
  "settings.remote.enable",
  "settings.remote.address",
  "settings.remote.token",
  "settings.remote.test",
  "settings.remote.save",
  "settings.remote.clear",
  "settings.remote.none",
  "settings.remote.saved",
  "settings.remote.savedNoToken",
  "settings.remote.invalidAddress",
  "settings.remote.invalidToken",
  "settings.remote.failed",
  "settings.remote.testing",
  "settings.remote.testOk",
  "settings.remote.testBusy",
  "settings.remote.insecure",
  "help.set.remote",
  ...ROUTES.map((r) => `transcribe.route.${r}`),
  ...REASONS.map((r) => `transcribe.reason.${r}`),
  ...[1, 2, 3, 4, 6, 8].map((n) => `transcribe.parts.${n}`),
];

// pt-PT is a regional variant that resolves through pt, so it needs no copy.
const full = Object.keys(TRANSLATIONS).filter((l) => l !== "pt-PT");
check("the tables are the ten full languages", full.length === 10, full.join(","));

for (const lang of full) {
  const table = TRANSLATIONS[lang];
  const missing = KEYS.filter((k) => typeof table[k] !== "string" || !table[k].trim());
  check(`${lang} has every transcription key`, missing.length === 0, missing.join(", "));
  check(`${lang} keeps the note count placeholder`, table["transcribe.status.done"]?.includes("{n}"));
  check(`${lang} keeps the confidence placeholder`, table["transcribe.lowConfidence"]?.includes("{n}"));
  check(`${lang} keeps the progress placeholders`,
    table["transcribe.progress.overall"]?.includes("{done}") && table["transcribe.progress.overall"]?.includes("{total}")
    && table["transcribe.progress.transcribing"]?.includes("{time}") && table["transcribe.progress.downloadingPercent"]?.includes("{n}"));
  check(`${lang} names the host stems are sent to`, table["transcribe.where.remote"]?.includes("{host}"));
  check(`${lang} keeps the server's placeholders`,
    table["settings.remote.saved"]?.includes("{mask}")
    && ["{version}", "{device}", "{transcribers}"].every((p) => table["settings.remote.testOk"]?.includes(p)));
  // The one sentence that says audio leaves the computer must say so in
  // every language: it is checked for being there, and for not being English.
  check(`${lang} says where the audio goes`, table["settings.remote.privacy"]?.length > 20
    && (lang === "en" || table["settings.remote.privacy"] !== TRANSLATIONS.en["settings.remote.privacy"]));
}

// An English sentence copied into another table is the silent failure the
// fallback hides.
const en = TRANSLATIONS.en;
const SENTENCES = KEYS.filter((k) => en[k].split(" ").length >= 4);
for (const lang of full.filter((l) => l !== "en")) {
  const copied = SENTENCES.filter((k) => TRANSLATIONS[lang][k] === en[k]);
  check(`${lang} translates every sentence`, copied.length === 0, copied.join(", "));
}

// -- markup, Guide and code name the same things ------------------------------

const used = new Set([...dialog.matchAll(/\bt\(\s*["'`]([a-zA-Z0-9_.]+)["'`]/g)].map((m) => m[1]));
const unknown = [...used].filter((k) => !(k in en));
check("every literal key the dialog asks for exists", unknown.length === 0, unknown.join(", "));
const inMarkup = [...html.matchAll(/data-i18n(?:-aria-label|-title)?="(transcribe\.[a-zA-Z0-9_.]+|export\.transcribe[a-zA-Z]*)"/g)].map((m) => m[1]);
const badMarkup = inMarkup.filter((k) => !(k in en));
check("every key in the markup exists", inMarkup.length >= 15 && badMarkup.length === 0, badMarkup.join(", "));

const IDS = [
  "t-export-transcribe", "transcribeDialog", "transcribeClose", "transcribeStems", "transcribeStart",
  "transcribeCancel", "transcribeError", "transcribeDownloads", "transcribeParts", "transcribeWarning",
  "transcribeMidiPlayed", "transcribeMidiQuantised", "transcribeMusicxml",
  "transcribeWhere", "transcribeRunLocal",
];
for (const id of IDS) {
  check(`#${id} is in the markup once`, html.split(`id="${id}"`).length === 2);
  check(`#${id} is used by the code`, dialog.includes(`"${id}"`) || main.includes(`"${id}"`));
}
check("the progress row is built by the dialog", ["transcribeProgress", "transcribeProgressText", "transcribeProgressBar"].every((id) => dialog.includes(`"${id}"`)));
check("the row starts hidden, shown only where transcription can run", /id="t-export-transcribe"[^>]*\shidden>/.test(html));
check("the dialog starts hidden", /class="about-backdrop hidden" id="transcribeDialog"/.test(html));
check("the row is hidden with the other audio rows in MP4 mode", css.includes("#t-export-panel.fmt-mp4 #t-export-transcribe"));
check("the Guide explains the row", help.includes('["#t-export-transcribe", "help.exportTranscribe"]'));
check("the where line and the run-here button start hidden",
  /id="transcribeWhere"[^>]*\shidden>/.test(html) && /id="transcribeRunLocal"[^>]*\shidden>/.test(html));
check("the dialog asks the server where a run goes each time it opens", dialog.includes("await loadConfig(true)"));
check("running here is asked for by name, never assumed", dialog.includes('start("local")') && dialog.includes("where: runWhere"));

// -- the Settings section ------------------------------------------------------

const settingsKeys = [...catalog.matchAll(/data-i18n(?:-aria-label|-placeholder)?="(settings\.(?:remote|group\.transcription)[a-zA-Z0-9_.]*)"/g)].map((m) => m[1]);
check("the Settings section's keys exist", settingsKeys.length >= 9 && settingsKeys.every((k) => k in en), settingsKeys.filter((k) => !(k in en)).join(", "));
const asked = [...catalog.matchAll(/i18nT\(\s*["'`](settings\.remote\.[a-zA-Z0-9_.]+)["'`]/g)].map((m) => m[1]);
check("every key the Settings section asks for exists", asked.length >= 8 && asked.every((k) => k in en), asked.filter((k) => !(k in en)).join(", "));
for (const cls of ["set-remote-url", "set-remote-token", "set-remote-enabled", "set-remote-test", "set-remote-save", "set-remote-clear", "remote-server-warn", "remote-server-msg"]) {
  check(`.${cls} is in the Settings markup and wired`, catalog.split(`${cls}`).length >= 3);
}
check("the token field hides what is typed", /type="password" class="settings-text-input set-remote-token"/.test(catalog));
check("the sentence about where audio goes is in the row itself", catalog.includes('data-i18n="settings.remote.privacy"'));
check("the plain-http warning follows the address as typed", catalog.includes("plainHttpRisk(urlInput.value)"));
check("the Guide lists the setting", help.includes('["settings.remote.title", "help.set.remote"]'));
check("the menu knows the row", main.includes("itemTranscribe") && main.includes("openTranscribeDialog"));
const options = [...html.matchAll(/<option value="(\d)" data-i18n="transcribe\.parts\.(\d)"/g)];
check(
  "the resolution choices are the server's",
  same(options.map((m) => m[1]), ["1", "2", "3", "4", "6", "8"]) && options.every((m) => m[1] === m[2]),
);
check("the server offers the same resolutions", /QUANTIZE_PARTS: tuple\[int, \.\.\.\] = \(1, 2, 3, 4, 6, 8\)/.test(config));

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
