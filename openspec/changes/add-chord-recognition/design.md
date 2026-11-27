# Design

## Context

See proposal.md for motivation and the test results. What shapes the approach:

- **On-demand model work has a pattern.** Stem transcription (`app/pipeline/notes.py`, `notes_worker.py`, `app/api/transcription.py`) runs a worker process per run under `_pipeline_lock`, reports on stderr with `@@PROGRESS@@`, `@@DONE@@` and `@@ERROR@@{json}`, keeps a state and a reason code on the `Job`, reads a persisted "running" as "interrupted" after a restart, is stopped by `POST /api/jobs/{id}/cancel`, and makes the song busy (`Job.post_hoc_running`) while it runs.
- **Derived data is worked out on read.** The stored transcription is the notes as played; the quantised form is computed from them and the current beat grid on every request (`app/pipeline/quantize.py`). A corrected grid shows up with no model run.
- **User edits live beside computed files.** `stems/beats.json` is the detected grid and `stems/beats.user.json` holds the user's edits, merged by `app/core/beat_files.py`.
- **Timeline strips have a pattern.** The Sections, Markers and Lyrics ribbons put their items at percentages of an inner track that is as wide as the zoomed waveform, and `transport.js` `syncRulerScroll` slides that track with the waveform's scroll.
- **The song's audio.** A finished song has `stems/<name>.wav` or `.mp3` for each lane. When the user kept a subset of stems, the rest of the song is the `original` lane. `stems/mix.*` is the sum of the selected stems only, so it is not always the whole song.
- **lv-chordia.** `chord_recognition(audio_path, chord_dict_name)` returns `[{start_time, end_time, chord}]` with Harte labels (`C:maj`, `A:min7`, `F#:7(b9)/3`, `N`). It resolves a relative path against its own package folder, so it must be given an absolute path. Its wheel carries pickled weight tables.
- **Another open change wants chord symbols.** `add-jazz-harmony-bricks` plans a browser module `harmony/chords.js` that reads a chord symbol into root, chord type and bass and spells it in any key. Nothing of it is built yet.

## Goals / Non-Goals

**Goals:**
- The stored detection is the detector's raw output. Everything the user sees (beat alignment, spelling, symbols) is derived from it and can change without a model run.
- One chord-symbol module in the browser, written so the jazz change can use it unchanged.
- No new always-on cost: nothing is imported at startup and nothing runs during import.
- A failure costs nothing the song already had.

**Non-Goals:**
- A persistent chord worker. Detection is occasional work on a finished song.
- Harmonic analysis (keys per section, Roman numerals, ii-V detection). That is the jazz change.
- Fixing the model's weak spots with post-processing (the dropped ii of a ii-V, tonic chords heard as dominants). The correction tools are the answer in this change.
- Chord symbols anywhere but the strip.

## Decisions

### 1. `lv-chordia==1.1.0`, exact pin, in its own process

Added to `pyproject.toml` with no platform marker: it needs `torch>=2.0` and `numpy>=1.19`, which the Intel macOS pins also satisfy. The pin is exact because the project's GitHub head needs torch 2.13 and nothing newer will be published to PyPI.

The five checkpoints are data files of the wheel, installed to `<prefix>/share/lv-chordia/cache_data`, not inside the package folder. The release builds install from `pyproject.toml`, not from `uv.lock`, so the lock's wheel hash does not protect them. The worker therefore checks the SHA-256 of each checkpoint against `CHORDS_CHECKPOINT_SHA256` in `app/core/config.py` before the model loads, and stops with `dependency_missing` on a mismatch or a missing file. The pickled tables in the wheel are training-time loss weights that the inference path never opens.

The package is imported only inside the worker process. A test asserts that `import app.main` leaves `lv_chordia` out of `sys.modules`, as `tests/test_transcription_imports.py` does for the transcription models.

- *Alternative, calling it in the server process:* rejected. A model load would stay in the server's memory, and a crash in it would take the server down.
- *Alternative, vendoring the package now:* not needed while the PyPI release installs. It stays the fallback if the release is ever withdrawn.

### 2. The vocabulary is `full`

`chord_dict_name="full"`, held as `CHORDS_VOCABULARY` in `app/core/config.py` and overridable with `STEMDECK_CHORDS_VOCABULARY` (`full`, `submission`, `ismir2017`) for comparison runs. See proposal.md for why.

### 3. Input audio: the song summed from its lanes

The worker builds the audio it analyses with one ffmpeg command: every base stem on disk (`STEM_NAMES`) plus `original` when the song has it, summed with `amix normalize=0` to a mono 22.05 kHz WAV in a temporary folder inside the song's `stems/` folder, removed afterwards. Inside `stems/` so the startup sweep finds what a killed process left behind.

- *Why not `stems/mix.*`:* it holds only the stems the user selected, and it is missing when one stem was selected. The sum of the lanes is the whole song in every case.
- *Why not the source file:* it is deleted after import for most songs.
- `lead_vocals` and `backing_vocals` are left out: they are a second copy of `vocals`.
- *Why 22.05 kHz mono:* it is what the model resamples to. Handing it over in that form keeps the model's own loader from decoding MP3s, which it does less reliably than ffmpeg.

### 4. Worker and job state, as transcription does it

`app/pipeline/chords_worker.py`, run as `python -m app.pipeline.chords_worker <stems_dir>`:

1. `@@PROGRESS@@{"phase": "mixing"}`: build the audio (decision 3).
2. `@@PROGRESS@@{"phase": "loading"}`: import `lv_chordia`.
3. `@@PROGRESS@@{"phase": "detecting"}`: `chord_recognition(absolute path, vocabulary)`.
4. `@@PROGRESS@@{"phase": "finishing"}`: parse the labels (decision 6), write `stems/chords.json` (decision 5), then `@@DONE@@{"chords", "named"}`: how many entries were written and how many of them are a chord, which is how the API knows a song in which no chord was found.

Anything that stops the run is `@@ERROR@@{"message", "code"}` and exit 1. The recogniser is injectable, so tests run the worker with a fake one and no model.

`app/pipeline/chords.py` is the parent side: spawn, read stderr, a stall watchdog on `TIMEOUT_CHORDS` (default 900 s, `STEMDECK_TIMEOUT_CHORDS`), cancel through the registered process, and a `ChordsError` carrying a reason code.

`Job` gains `chords` (`none`, `running`, `done`, `error`), `chords_reason` and `chords_progress` (`{"phase", "percent"}`, never saved). They are added to `to_state`, `post_hoc_running()` and the "running becomes interrupted" step of `from_record`. Reason codes and their fixed English sentences are in `app/core/chord_outcome.py`: `dependency_missing`, `no_audio`, `out_of_memory`, `worker_failed`, `timeout`, `cancelled`, `interrupted`.

The run holds `_pipeline_lock` and registers as registry operation `chords`, so it never shares the machine with an import, and `POST /api/jobs/{id}/cancel` gets a branch that terminates it.

The device is always the CPU. The model is small (28 MB, five checkpoints) and a song takes 15 to 40 s on a laptop CPU. The package moves itself to CUDA when it sees a CUDA device, so the parent starts the worker with `CUDA_VISIBLE_DEVICES` empty: one code path on every machine, and no second process on a GPU that a later import will want. The package prints one line per ensemble member, which the parent turns into a percentage.

### 5. Stored format

`stems/chords.json`, written atomically (temp file, then replace):

```json
{"version": 1, "engine": "lv-chordia", "engine_version": "1.1.0", "vocabulary": "full",
 "duration": 343.2,
 "chords": [
   {"start": 0.0, "end": 2.6, "root": null, "degrees": [], "bass": null, "label": "N"},
   {"start": 2.6, "end": 5.1, "root": 0, "degrees": ["1", "3", "5", "b7"], "bass": 4, "label": "C:7/3"}
 ]}
```

- Times are the detector's own, in seconds from the start of the song. Not snapped.
- `root` and `bass` are pitch classes (0 is C). `root: null` is "no chord". No note names are stored: spelling depends on the key and the transposition, which are known only when the chord is shown.
- `degrees` are the chord tones as scale-degree names relative to the root (`1`, `b3`, `5`, `b7`, `9`, `#11`). Degree names, not semitones, because a sharp eleventh and a flat fifth are the same semitone and are written differently.
- `label` is the detector's label, kept so nothing is lost and a later reader can do better.

`stems/chords.user.json` holds the user's corrected timeline in the same entry shape, without `label`. `app/core/chord_files.py` reads and writes both.

- *Alternative, storing the finished symbol (`"C7/E"`):* rejected. It cannot follow transposition, cannot be respelled for the key, and the keyboard view needs the notes.
- *Alternative, storing the timeline already snapped:* rejected. A later correction of the beat grid would leave the chords on the old beats.

### 6. Reading Harte labels (Python)

`app/pipeline/chord_labels.py`, pure functions, no model:

- Grammar: `root[:shorthand][(degree, ...)][/bass]`. A degree is accidentals and a number from 1 to 13. `*degree` omits a tone the shorthand brought.
- A table gives each shorthand its degrees (`maj`, `min`, `dim`, `aug`, `maj7`, `min7`, `7`, `dim7`, `hdim7`, `minmaj7`, `maj6`, `min6`, `9`, `maj9`, `min9`, `11`, `min11`, `13`, `maj13`, `min13`, `sus2`, `sus4`, `1`, `5`). A label with no shorthand and no list is a major triad; with only a list, the list is the chord and `1` is implied.
- The result is the degrees in a fixed order (by number, then accidental), the root as a pitch class, and the bass degree turned into a pitch class.
- An altered fifth in the list takes the place of the fifth: `min7(b5)` is the half-diminished chord, as every chart reads it, not a minor seventh with both fifths, which is what the grammar read to the letter would give.
- `N`, `X` and anything that does not parse give "no chord". A parse failure is logged once per label, never raised: one odd label must not cost the run.

A test parses every label in the package's `full_chord_list.txt` (382 lines: 380 chords on C, `N` and `X`; copied into `tests/fixtures/chords/`) and asserts that each chord label gives a chord.

### 7. Beat alignment on read

`app/pipeline/chord_snap.py`, a pure function `snap(chords, beats, min_beats)`:

1. Each boundary between two entries moves to the nearest beat. The first start and the last end stay where they are.
2. An entry left with no length is dropped.
3. An entry shorter than `min_beats` beats is merged into a neighbour: into the previous one when its start moved less than its end, else into the next. "No chord" entries are merged the same way.
4. Neighbours with the same root, degrees and bass are joined.

`GET /api/jobs/{id}/chords` calls it with the grid from `read_grid` (the user's beat edits included). The detected timeline uses `min_beats=1` (`CHORDS_MIN_BEATS`). The user's corrected timeline uses `min_beats=0`: its boundaries follow a corrected grid, but nothing the user placed is merged away. With no grid the entries are served as stored and the response says `aligned: false`.

### 8. API

`app/api/chords.py`, mounted under `/api/jobs`:

| Route | What it does |
|---|---|
| `POST /{id}/chords` | Start a detection. Answers when it ends with the job's state, as transcription does. 404 for a song that is not finished, 409 when one is running, `JobBusy` when the song is busy, 501 with a reason when the detector is not installed. |
| `GET /{id}/chords` | The timeline: `chords`, `source`, `edited`, `has_detected`, `aligned`, `beats` (the beat times a start can be moved to), `named`, `engine`, `engine_version`, `vocabulary`, `duration`. 404 when the song has neither a detection nor corrections. `?source=detected` serves the detected timeline even when corrections exist. Never cached. |
| `PATCH /{id}/chords` | Save a corrected timeline (the whole list). Validated: sorted, no overlaps, roots and basses 0 to 11 or null, degrees from the known set, at most 5,000 entries, a body of at most 2 MB. A refusal never repeats what was sent. |
| `DELETE /{id}/chords` | Discard the corrections. The detection stays. |

`GET /api/config` gains `chords_available`: true when `lv_chordia` can be found (`importlib.util.find_spec`, which does not import it) and its checkpoint folder exists.

Corrections are the whole timeline, as beat edits are the whole grid. The client edits the list it was served and sends it back.

- *Alternative, a patch per chord:* rejected. It needs stable ids on entries that are re-derived on every read, and the list is a few hundred small objects.

### 9. Chord symbols in the browser: `static/js/harmony/chords.js`

One pure module, no DOM, used by the strip now and by the jazz change and the keyboard view later. It is the `harmony/chords.js` the jazz change's design names, built here first because this change lands first; that change's task for it becomes "extend", not "create".

- `chordSymbol(chord, {key, transpose, bass, style})`: the symbol for a stored chord.
- `noteName(pitchClass, {key})`: sharp or flat spelling from the key. Sharp keys (G, D, A, E, B, F# major and their relative minors) spell with sharps, the rest with flats. A song with no key spells the five black keys as C#, Eb, F#, Ab, Bb, the most common names in chord charts.
- `parseSymbol(text)`: a typed symbol to `{root, degrees, bass}`, or null. Accepts the forms the writer produces and the common variants (`Cm7`, `C-7`, `Cmin7`, `CM7`, `Cmaj7`, `CΔ`, `Cø`, `C°7`, `C7b9`, `C7(b9)`, `C6/9`, `Csus`, `C/E`).
- `chordNotes(chord)`: pitch classes of the chord tones, for the keyboard view.
- `sameChord(a, b, {bass})`: equality with or without the bass note, for joining entries when bass notes are hidden.

How a symbol is written from the degrees:

1. **Quality** from the third and fifth: major (nothing), minor (`m`), diminished (`dim`), augmented (`+`), `sus2`, `sus4`, or `5` when there is no third and no second or fourth.
2. **Seventh or sixth:** `b7` gives `7`, `7` gives `maj7`, `bb7` on a diminished triad gives `dim7`, `6` with no seventh gives `6`.
3. **Extensions:** with a seventh and a ninth present, the highest unaltered extension replaces the `7` (`C9`, `Cm11`, `Cmaj13`). A thirteenth does not need the eleventh, and `C13` typed by the user is read without one over a major third, because that is how it is played.
4. **Alterations and additions** in brackets, in order: `C7(b9)`, `C7(#9,b13)`, `C(add9)`.
5. **Omissions** are not written (`C:maj(*5)` is `C`), except a missing third that nothing stands in for: `C7(no3)`. A root with no other tone is `C(bass)`.
6. **Idioms:** `m7b5` for a half-diminished seventh, `6/9`, `7sus4`, `9sus4`, `m(maj7)`, `5`, `+`. A tone is written under the name a chart gives it: a flat second as `b9`, a sharp fourth as `#11`, a sixth under a seventh as `13`.
7. **Bass:** `/E` when asked for and the bass is not the root.

The tests render every chord type of the full vocabulary and check the result against a reviewed table (`tests/js/fixtures/chord-symbols.json`, generated once from the 380 chord labels and read by hand). A second test reads every symbol back: of the 161 chord types that leave no tone out, 118 go both ways, and the 43 that do not are listed in the test with the reason (a thirteenth written over an eleventh, a bare list with no fifth, a tone written under its other name).

`style` has one value now, `standard` (`Cm7`, `Cmaj7`). The jazz style (`C-7`, `CΔ7`) is a second small table that the jazz change adds; the parser already reads it.

- *Alternative, rendering on the server:* rejected, see decision 5.
- *Alternative, a library (Tonal):* it would be a new vendored dependency for one function, and its symbol output does not cover Harte's omissions and interval lists.

### 10. The strip

A fourth ribbon under Markers, `#chordStrip`, built like the lyrics lane.

- **Turning it on.** A `Chords` button with a Labs badge in the sidebar rail (`#t-chords-btn`), beside the Visualizer's, which is where a Labs feature already lives. It is off until the user turns it on, and the choice is kept in `localStorage`. It is hidden when `chords_available` is false and the open song has no stored chords. Nothing is fetched for a song while the strip is off.
  - *Alternative, a fourth switch in the Collapse row:* that was the first plan. The row's own stylesheet comment rules it out: the column holds three items and is full, which is why the Markers bar was made a second row of Sections instead of getting a switch.
- **Header:** the title with the Labs badge, then `C/E` (bass notes on or off), a pencil (Edit), an arrow (Reset, only while corrections exist), and `Detect`, which becomes `Cancel` while a run is on. Signs, not words, except Detect: the column is 300 px and the words would not fit in German. Reset arms on the first click and acts on the second, as Clear does on the Sections bar.
- **The line under the track** is where the strip speaks: no chords yet, the step a run is in, why one failed, that no chord was found, that corrections are still being shown.
- **Track:** one block per chord at `left` and `width` percentages of the song's length, the symbol inside. "No chord" is a gap. The track slides with the waveform through `syncRulerScroll`.
- **Symbols that do not fit.** At full zoom-out a chord's block is often a few pixels wide. A symbol clipped to its block reads as another chord (`F` for `F#`), so a label is never clipped: it may run on over the blocks after it, and `fitLabels` (in `chordStripCore.js`) decides which are drawn, whole. Every label there is room for is drawn: one that fits inside its own block always, and any label may run on over the blocks after it, up to a few pixels short of the next label that is sure to be drawn. A label is squeezed sideways, to no less than three quarters of its width, before it is hidden. The chord that is sounding, the one under the pointer and the one being corrected always show theirs, on a plate that lies over the neighbours. Text is measured with a canvas, and the choice is made again when the track changes width, so zooming in names more chords.
- **Playback:** the transport's time callback calls `setChordStripTime(seconds)`, which finds the current entry by binary search and moves one class. Nothing is redrawn per frame.
- **Click** seeks to the chord's start. With `Edit` on, a click opens the editor instead.
- **Editor:** a small popover on the chord: a text field for the symbol, `No chord`, `Start earlier` and `Start later` (one beat each), `Delete`. Without a beat grid the two move buttons step half a second.
- **State while running:** the header shows the step ("Mixing the song", "Loading the model", "Detecting chords") and the track shows the previous chords, dimmed.

Split as the other features are: `static/js/chords/chordStripCore.js` holds the pure logic (current entry at a time, the three edits, joining entries when bass notes are hidden, layout percentages, the validity checks the server repeats) and is covered by Node tests; `static/js/chords/chordStrip.js` holds the DOM and the fetches.

The strip reads the key from the open song's state and the transposition from `transport.js` `getPitch()`, and redraws its labels when either changes.

### 11. Packaging and licence

lv-chordia's weights are data files of the wheel under `<prefix>/share/lv-chordia`. Every release build installs into a whole Python prefix that is shipped as it is (the macOS and Linux runtime packs, the Windows venv, the Docker image's `/opt/venv`), so the runtime gets them with the dependency and nothing is downloaded on first use. `chords_available` checks for the checkpoint folder as well as the package, so an install that lost it offers no control instead of a failing one. The licence inventory (`scripts/collect_licenses.py`) is generated from the packaged interpreter, so the package and its four new dependencies appear in it by being installed. `docs/models.md` gets an entry: MIT for code and weights, the paper, the upstream URL, the training data note, and the BTC and ChordMini alternatives that were rejected and why.

## Risks / Trade-offs

- [The model is wrong often enough to matter: 36% root-and-type agreement on a jazz recording] → The strip is marked Labs, the chords are editable, and corrections survive a re-run. The Guide entry says the result is a draft.
- [openmirlab stopped publishing to PyPI; 1.1.0 may be the last release] → Exact pin, hash in the lock. If the release is withdrawn, vendor the package: it is MIT and small.
- [The wheel carries pickles, and on torch 2.2 (Intel macOS) a checkpoint is loaded with full unpickling] → The inference path never opens the pickles, the five checkpoints are checked against recorded SHA-256 values before every load, and the package only runs inside the worker process.
- [lv-chordia adds `h5py` to the lock (`joblib`, `pydub` and `pretty_midi` were already there)] → Accepted. The server never imports it. Measured in this checkout on Apple Silicon: `h5py` 9.6 MB, the `lv_chordia` package 2.9 MB and its checkpoints 28 MB, about 40 MB added to a runtime pack.
- [Summing the stems takes a few seconds and scratch space] → One ffmpeg pass to a 22.05 kHz mono float file, about 32 MB for a six-minute song, removed afterwards. Float, so a sum that passes full scale is not clipped; the two channels are averaged by an explicit `pan`, because ffmpeg's own stereo-to-mono is not normalised for float output.
- [Snapping on read can hide a real off-beat chord change (an anticipation)] → It moves to the nearest beat, which is how a chart writes it. The stored detection keeps the true time.
- [`harmony/chords.js` built here may not match what the jazz change wanted] → Its surface follows that change's one-line description (read a symbol into root, type, bass; spell it in any key). The note for that change is in "Hand-off to add-jazz-harmony-bricks" below.
- [One more button in the sidebar rail] → The rail scrolls nothing and has room for it at the smallest supported height; the help-mode and footer-fit specs are run with the button present.

## Hand-off to add-jazz-harmony-bricks

That change's design lists `harmony/chords.js` as a module it creates, and says StemDeck does not detect chords. Both are now out of date. Its files live on the `feat/jazz-harmony-bricks` branch; the copy of them in this working tree is an untracked duplicate, so the note is not written there, where it would never reach that branch. To be added to that change's `design.md` on its own branch:

> `static/js/harmony/chords.js` exists (built by `add-chord-recognition`): `chordSymbol`, `parseSymbol`, `noteName`, `keySpelling`, `chordNotes`, `sameChord`. A chord is `{root, degrees, bass}`: pitch classes and scale-degree names, not a symbol. This change extends that module (the jazz spelling `C-7`, `CΔ7` as a second style table; the parser already reads it) instead of creating it. A song may also have a detected chord timeline (`GET /api/jobs/{id}/chords`), which can seed a chart as a draft.

## Migration Plan

Additive. Songs without `chords.json` behave as today. Rolling back removes the endpoints, the strip and the dependency; the two chord files left in song folders are ignored by older builds and can be deleted by hand.

## Open Questions

- Whether detection should also be offered as an import setting ("detect chords on import"). Deferred until people use it; it changes nothing built here.
- Whether the bass-note default should differ by genre. One default now.
