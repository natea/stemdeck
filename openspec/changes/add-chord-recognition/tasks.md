# Tasks

## 1. Dependency and licence

- [x] 1.1 Add `lv-chordia==1.1.0` to `pyproject.toml` with a comment saying why the pin is exact, and lock it; verify `uv lock --check` passes, `uv sync --frozen --all-extras` succeeds, `uv run python -c "import lv_chordia"` exits 0, and `grep -i tensorflow uv.lock` is empty
- [x] 1.2 Add an lv-chordia entry to `docs/models.md` (licence of code and weights, paper, upstream URL, size, the pickled tables and the hash lock, the rejected alternatives); verify the entry names the licence, the URL and the version pinned in `pyproject.toml`
- [x] 1.3 Check that the runtime-pack and licence scripts need no change for a package whose weights are package data (`scripts/macos/make-runtime-pack.sh`, `scripts/linux/make-portable.sh`, `scripts/collect_licenses.py`), and change them if they prune or miss it; verify `uv run python scripts/collect_licenses.py <site-packages> <out>` lists `lv-chordia` with a licence (done: no script needed a change, every build ships its whole Python prefix, `share/lv-chordia` included; the inventory lists `lv-chordia 1.1.0  MIT License` and `h5py 3.16.0  BSD-3-Clause` with their license texts)

## 2. Reading chord labels

- [x] 2.1 Implement `app/pipeline/chord_labels.py` (Harte grammar, shorthand table, omissions, bass degree to pitch class, `N` and `X` and unreadable labels as "no chord"); verify unit tests in `tests/test_chord_labels.py` cover each scenario of "Every detected label becomes a chord or no chord" and "Detection names chords from a large vocabulary"
- [x] 2.2 Copy the package's `full_chord_list.txt` to `tests/fixtures/chords/` and add a test that parses every label of it on two roots (382 lines: 380 chords, `N` and `X`); verify every chord label gives a chord with a root and at least one degree, and that the test fails when a shorthand is removed from the table

## 3. Stored files and beat alignment

- [x] 3.1 Implement `app/core/chord_files.py` (atomic write and tolerant read of `stems/chords.json` and `stems/chords.user.json`, entry validation shared with the API); verify tests cover the round trip, a damaged file reading as absent, and that no temp file is left after a write
- [x] 3.2 Implement `app/pipeline/chord_snap.py` (`snap(chords, beats, min_beats)`: boundaries to the nearest beat, empty entries dropped, short entries merged, equal neighbours joined); verify unit tests cover every scenario of "Chord changes fall on beats", that the result always covers the same span with no gaps or overlaps, and that snapping a snapped timeline changes nothing

## 4. Configuration and job state

- [x] 4.1 Add `CHORDS_VOCABULARY`, `CHORDS_MIN_BEATS`, `TIMEOUT_CHORDS` and the watchdog poll constant to `app/core/config.py` and document `STEMDECK_CHORDS_VOCABULARY` and `STEMDECK_TIMEOUT_CHORDS` in `docs/configuration.md`; verify a test covers the default and one override of each
- [x] 4.2 Add `app/core/chord_outcome.py` with the reason codes and `message_for`; verify a test asserts every code has a sentence and an unknown code falls back to the general one
- [x] 4.3 Add `chords`, `chords_reason` and `chords_progress` to `Job` (serialised state, `post_hoc_running()`, running read as interrupted on load, progress never saved) and register the `chords` operation in the registry; verify tests for the round trip, the busy flag and the restart case pass

## 5. Worker and parent

- [x] 5.1 Implement `app/pipeline/chords_worker.py` (sum the lanes with ffmpeg to a mono 22.05 kHz WAV in a temp folder under `stems/`, call the recogniser with an absolute path, parse, write `chords.json`, emit `@@PROGRESS@@`, `@@DONE@@`, `@@ERROR@@`, clean up); verify tests run it with a fake recogniser and check the file written, the progress lines, the clean-up after success and after failure, the `no_audio` code for a song with no stems, and that `original` is part of the sum when present
- [x] 5.2 Implement `app/pipeline/chords.py`, the parent side (spawn, read stderr, stall watchdog, cancel, `ChordsError` with a reason code); verify tests for success, timeout, cancel and a worker error using a stub worker, following `tests/test_pipeline_vocal_split.py`
- [x] 5.3 Add a real-model test that runs only with `STEMDECK_TEST_REAL_MODELS=1`, on a short synthesised progression (C, F, G, C as sine triads); verify it reports the four roots in order
- [x] 5.4 Verify `import app.main` does not import `lv_chordia`, `h5py` or `pretty_midi` (assert on `sys.modules` in the existing import test)

## 6. API

- [x] 6.1 Add `app/api/chords.py` with `POST /api/jobs/{id}/chords` (refusals: not finished, already running, busy, detector not installed; run under `_pipeline_lock`; state persisted before the run) and mount it; verify endpoint tests for each refusal and the happy path with the worker stubbed
- [x] 6.2 Add `GET /api/jobs/{id}/chords` (corrections first, `?source=detected`, snapped to the merged beat grid, `aligned` false without a grid, never cached); verify tests for a detected timeline, a corrected one, the no-chords 404, the grid-edit case with no model run, and the no-grid case
- [x] 6.3 Add `PATCH` and `DELETE /api/jobs/{id}/chords` with the validation in design.md decision 8; verify tests for a saved correction, each kind of invalid body answering 422 without echoing the input, and reset going back to the detected timeline
- [x] 6.4 Wire cancellation into `POST /api/jobs/{id}/cancel`, make transcription, vocal split, stem fill and delete refuse while chords run, and keep the earlier timeline on cancel and on failure; verify tests for cancel mid-run, a failed run after a successful one, and each busy refusal in both directions
- [x] 6.5 Add `chords_available` to `GET /api/config`; verify a test covers the package being present and absent
- [x] 6.6 Document the four routes and the new state fields in `docs/api.md`; verify each documented path, parameter and field matches the code

## 7. Chord symbols in the browser

- [x] 7.1 Implement `static/js/harmony/chords.js` (`noteName`, `chordSymbol`, `parseSymbol`, `chordNotes`, `sameChord`) as in design.md decision 9; verify `tests/js/chords.test.mjs` covers every scenario of "Chords are written the way a musician writes them", "Chords are spelled for the key being heard" and "The bass note is kept and shown on request"
- [x] 7.2 Generate `tests/js/fixtures/chord-symbols.json` from the 380 chord labels (label, stored chord, symbol on C), read it through and fix the writer where a symbol is not what a musician would write; verify the test renders every entry to its reviewed symbol and that no symbol is empty or contains `undefined`
- [x] 7.3 Add a round-trip test: every symbol the writer produces for the vocabulary's chord types without omissions parses back to the same root, degrees and bass; verify it passes and list in the test the idioms that are deliberately one-way

## 8. The chord strip

- [x] 8.1 Implement `static/js/chords/chordStripCore.js` (current entry at a time, layout percentages, joining entries when bass notes are hidden, change, move start by a beat, delete, the validity checks the server repeats); verify `tests/js/chord-strip.test.mjs` covers every scenario of "The user can correct the chords" and the joining scenario
- [x] 8.2 Add the ribbon markup to `static/index.html`, its styles in a stylesheet of its own, the `Chords` button with a Labs badge in the sidebar rail (the Collapse row is full, see design.md decision 10), and the track's slide in `syncRulerScroll`; verify `node --check` passes on changed files, the Visualizer's removal test still passes (`tests/js/viz-disposal.test.mjs`: nothing of the strip may depend on it) and the panel toggle specs pass
- [x] 8.3 Implement `static/js/chords/chordStrip.js` (load on song open, draw, follow playback, click to seek, Detect and Cancel with progress, bass toggle remembered, redraw on key or transposition change, the no-chords and failure messages, hidden where unavailable) and wire it in `main.js`, `job.js`, `catalog.js` and `player.js`; verify a Playwright spec `tests/e2e/chords.spec.mjs` drives detect, progress, playback highlight, click to seek, the bass toggle and transposition against a stubbed API
- [x] 8.4 Add the editor popover (symbol field, No chord, Start earlier, Start later, Delete, Reset, the notice after detecting again with corrections); verify the Playwright spec covers each edit, the unreadable-symbol refusal, reset, and the notice
- [x] 8.5 Add the strings to every language in `static/js/i18n.js`, the Guide entries in `static/js/helpMode.js`, and the spec to `tests/e2e/spec-map.json`; verify `npm run test:js` passes (the i18n and Guide orphan tests included) and the help-mode e2e spec passes
- [x] 8.6 Add a chords section to the docs (`docs/chords.md`: what it does, how good it is, how to correct, how it is stored) and the feature to the README list; verify the wording matches what the strip offers

## 9. Integration checks

- [x] 9.1 Run a real song end to end: start the app on a scratch library with a copy of a real song, detect its chords through the API, read the timeline, save a correction, detect again, reset; verify by program that every chord change is on a beat, the timeline covers the song with no gaps, the correction survived the second run, and the server log shows one model run per detection (done on two songs from a real library, copied to a scratch one: a 285 s soul recording stored as WAV and a 207 s song stored as MP3. Detection took 12 to 19 s and 11 s on an Apple Silicon laptop. 139 and 100 entries, every change on a beat, no gap, the correction kept through the second run, the same result from both runs, the chord changes followed a moved beat grid and came back when it was reset, and 4 runs in the log for 4 detections)
- [ ] 9.2 Run `uv run ruff check app/ tests/`, `uv run ruff format --check app/ tests/`, `uv run pytest tests/ -q` and `npm run test:js`; verify all four pass (open. Both ruff commands are clean and the 94 Node test files pass. pytest: 4,778 passed, 14 skipped, 12 failed. The 12 are not from this change: the same 12 fail on the commit it was built on, `b11705e`, run in a clean copy of it. They are 8 tests in `tests/test_pipeline_notes_musicxml_tab.py`, 3 Demucs worker tests in `tests/test_pipeline_workers.py`, and `tests/test_transcription_api.py::test_musicxml_download`. This box stays unticked until they pass or the owner of that work says otherwise)
- [x] 9.3 Run the e2e specs the change touches with the parallel runner on a port other than 8123 (`chords`, `help-mode`, `footer-fit`, and the specs `tests/e2e/spec-map.json` maps to the changed files); verify they pass (done. A change to `spec-map.json` itself selects the whole suite, so all 145 spec files ran: `node scripts/test-e2e-parallel.mjs --shards 3 --base-port 8660`, 1,198 tests in 18 min 48 s, 1,183 passed, 7 skipped, 8 failed in 8 files, none of them `chords`. Those 8 files re-run one at a time on port 8655: 80 of 81 passed, and the last, `device-why.spec.mjs:51`, passed 3 of 3 on its own; it fails when its own route handler outlives the test)
- [x] 9.4 Write the note for `add-jazz-harmony-bricks` that `harmony/chords.js` and chord detection now exist (in this change's design.md, "Hand-off to add-jazz-harmony-bricks": that change's files are on another branch, and the copy in this working tree is an untracked duplicate that a note would not travel from), and run `openspec validate add-chord-recognition --strict`; verify it reports no errors

## Workflow follow-up

- Listen through the Dizzy Gillespie recording with the strip on and compare it against the chart from the proposal's test.
- Build a runtime pack on each release platform and confirm chord detection works in the packaged app with the network off.
- Archive the change after the project's review requirements are satisfied.
