# Proposal

## Why

StemDeck knows a song's key, beats, bars, sections and, after transcription, its notes. It does not know its chords. Three things now wait on that: the keyboard view for people who do not read music (show which keys to press for the chord that is sounding, and step through the song one chord at a time), chord symbols in the notation view, and the chord chart that `add-jazz-harmony-bricks` asks the user to type by hand. That change names chord recognition as its follow-up and defines the chart format it would fill.

A learned model that fits StemDeck exists. `lv-chordia` is an inference-only package of the ISMIR 2019 large-vocabulary chord model from Music X Lab, kept by openmirlab (the group behind `all-in-one-infer`, which StemDeck already ships). Code and weights are MIT, the weights are 28 MB inside the wheel, and the PyPI release 1.1.0 installs on the torch and numpy that StemDeck pins on every platform, Intel Macs included.

It was tried on three songs from real StemDeck libraries before this proposal was written:

- **Stevie Wonder, "Don't You Worry 'Bout a Thing"**: a steady E flat minor vamp and a chorus that reads F#, F#/A#, B, Ab, C#, F#, Bb7. A chroma template matcher on the same song changed chord on almost every beat.
- **Lil Nas X, "Old Town Road"**: three of the four chords of the loop, in a stable loop.
- **Dizzy Gillespie, "On the Sunny Side of the Street"** (343 s, 5 choruses of 32 bars): the AABA form is readable in the output. Measured against the standard changes at half-bar resolution, the root agrees 60% of the time and root plus chord type 36%. Dominant sevenths and minor sevenths are reported. The model tends to drop the ii chord of a ii-V (the bridge's Gm7 is reported as C7) and to call the tonic C and the F chord dominant sevenths.

Two findings from that test shape the scope:

- **The full mix is the right input.** Piano and bass stems alone were labelled "no chord" for 222 of 343 seconds, and making them louder did not help. All pitched stems summed scored the same as the mix (60%).
- **The "full" vocabulary is the one to use.** The default vocabulary has 25 chord types and no sixths, altered dominants or minor-major sevenths. The full one has 172 types (380 chord labels with bass notes), among them maj6, min6, 7(b9), 7(#9), 7(#11), 7(b13), min11, maj7(#11) and minmaj7, which jazz charts need. On the Dizzy Gillespie recording it scored the same as the default (root 61%, root plus type 36%) and reported none of those types; the visible difference was bass notes that follow the walking bass (`C7/3`, `F7/6`). So the choice costs nothing measured and is made for the harmony it can name, not for a gain seen in this test.

Detection takes 15 to 40 seconds per song on a laptop CPU.

## What Changes

- Add **chord recognition for a song**, run on request the way stem transcription is, using `lv-chordia` 1.1.0 on the song's full mix with its **full vocabulary**.
- Store the result as a **chord timeline** with the song: a list of chords, each with a start, an end, a root, a chord type and an optional bass note. "No chord" stretches are kept as such.
- **Give every label the model can produce a readable chord symbol.** The full vocabulary includes labels written as interval lists (`C:(1,5)`, `C:maj(*3)`) and an "unknown" label; each maps to a symbol a musician would write, or to "no chord".
- **Keep the bass note, show it on request.** The bass note the model reports is stored. The chord strip leaves it off by default, because over a walking bass it changes on almost every bar without the chord changing.
- **Snap chord changes to the song's beat grid** and merge chords shorter than a beat into a neighbour, so a change always falls on a beat. Without a beat grid the model's own times are kept.
- **Spell chords for the song's key** (G sharp minor, not A flat minor, in a sharp key). The model's own spelling is arbitrary.
- Serve the timeline to the app and show it as a **chord strip along the timeline**, marked Labs, that follows playback.
- Let the user **correct a chord** (change it, move its start to another beat, delete it) and **run detection again**. Corrections are kept apart from the detected result, the way beat grid edits are, so a new run does not silently discard them.
- Report progress, cancellation and failure the same way transcription does, and say plainly when a song had no usable result.
- Record the model's licence in `docs/models.md` and credit the authors.

Not in this change:

- The on-screen piano keyboard, stepping through a song with a pedal, and MIDI input. They are the next change and read this timeline.
- Filling the chord chart of `add-jazz-harmony-bricks` from the timeline. Folding five choruses into one chart is its own problem, and the jazz test above shows the result would be a draft to correct, not a chart to trust.
- Chord symbols in the notation view and its exports.
- Training or fine-tuning any model, a second recognition engine, and running recognition on a remote server.
- Recognition from stems. The test showed no gain and one clear loss.

## Capabilities

### New Capabilities

- `chord-recognition`: detecting a song's chords from its audio on request, the stored chord timeline and its alignment to the beat grid, key-aware spelling, the user's corrections, re-running, and the chord strip that shows the timeline during playback.

### Modified Capabilities

None. The project has no archived specs yet. This change reads the beat grid, the key and the mix as they are and does not alter the requirements of the capabilities in the other open changes.

## Impact

- **Dependencies** (`pyproject.toml`, `uv.lock`): `lv-chordia==1.1.0` from PyPI. It needs `torch>=2.0` and `numpy>=1.19`, which every StemDeck platform already satisfies. It adds `h5py` to the lock; its other requirements (`joblib`, `pydub`, `pretty_midi`) were already there. The project's GitHub head requires torch 2.13 and is not usable while StemDeck pins 2.6; openmirlab no longer publishes to PyPI, so the pin is frozen and vendoring is the fallback.
- **Models**: five checkpoints, 28 MB in total, shipped as data files of the wheel. No download at run time. Each checkpoint is checked against a recorded SHA-256 before it is loaded, because the release builds do not install from the lock. The wheel also carries pickled tables; they are training leftovers that inference never opens.
- **Backend** (`app/pipeline`, `app/api`, `app/core`): a recognition worker, the label reader and the snapping step, a per-song chord file and a corrections file beside it, and endpoints to start, cancel, read and correct. Chords are stored as a root and chord tones, not as text.
- **Frontend** (`static/js`, `static/css`, `static/index.html`): a chord symbol module (`harmony/chords.js`, the one `add-jazz-harmony-bricks` plans, built here first) that writes and reads symbols and spells them for the key and the transposition, a chord strip, the control that starts detection, the correction popover, a Guide entry, and strings in every language.
- **Packaging**: the wheel and its data files go into the desktop runtime pack and the licence inventory.
- **Offline and privacy**: everything runs locally. No network request is added.
- **Tests and docs**: Python tests for the worker, the label reader, snapping and endpoints, Node tests for the symbol module and the strip's view model, Playwright specs with entries in `tests/e2e/spec-map.json`, a chord section in the docs, and new endpoints in `docs/api.md`.
- **Other open changes**: `add-jazz-harmony-bricks` says "StemDeck does not detect chords". That stays true of its own scope; once both land, its design note on the follow-up can point here.
