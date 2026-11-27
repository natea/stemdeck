# Spec Delta

## Purpose

Lets a musician see the chords of a song in their library: StemDeck detects them from the audio on request, keeps them with the song as a timeline, and shows them along the timeline during playback, where they can be corrected.

## ADDED Requirements

### Requirement: Chords are detected on request
The system SHALL detect the chords of a finished song when the user asks for it, and SHALL NOT detect them during import. Detection SHALL be offered for any finished song and SHALL be refused, with a reason, for a song that is not finished or does not exist.

#### Scenario: A finished song
- **WHEN** a user starts chord detection on a finished song
- **THEN** the song reports that detection is running
- **AND** when it ends the song has a chord timeline

#### Scenario: Import does not detect chords
- **WHEN** a song is imported
- **THEN** it has no chord timeline until the user asks for one

#### Scenario: A song that is not finished
- **WHEN** a user starts chord detection on a song that is still being imported
- **THEN** the system refuses and no detection starts

### Requirement: Detection listens to the whole song
Detection SHALL analyse the song as a whole, with every instrument, whichever stems the song shows as lanes. It SHALL NOT need the song to have been transcribed.

#### Scenario: A song kept as a subset of stems
- **WHEN** a user starts detection on a song imported with only vocals and bass as lanes and the rest in the Original lane
- **THEN** the chords are detected from the full song, the Original lane included

#### Scenario: A song with no transcription
- **WHEN** a user starts detection on a song whose stems were never transcribed to notes
- **THEN** detection runs and produces a timeline

### Requirement: Detection names chords from a large vocabulary
Detection SHALL be able to report, besides triads and seventh chords, sixth chords, ninths, elevenths and thirteenths, suspended chords, minor-major sevenths, half-diminished and diminished sevenths, and dominant chords with an altered ninth, eleventh or thirteenth.

#### Scenario: An altered dominant
- **WHEN** the detector labels a stretch of a song as a dominant seventh with a flat ninth
- **THEN** the timeline holds that chord as a dominant seventh with a flat ninth, not as a plain seventh

#### Scenario: A sixth chord
- **WHEN** the detector labels a stretch as a major sixth chord
- **THEN** the timeline holds a major sixth chord

### Requirement: Every detected label becomes a chord or no chord
Each stretch the detector reports SHALL be stored either as a chord with a root and a set of chord tones, or as "no chord". A label the system cannot read as a chord, and the detector's "unknown" label, SHALL be stored as "no chord". The detector's own label SHALL be kept beside each entry.

#### Scenario: A label given as a list of intervals
- **WHEN** the detector reports a root with only a fifth above it
- **THEN** the timeline holds a chord with that root and a fifth, shown as a power chord

#### Scenario: A bare root
- **WHEN** the detector reports only a root note
- **THEN** the timeline holds a chord with that root and no other tones

#### Scenario: The unknown label
- **WHEN** the detector reports that it does not know the chord
- **THEN** the timeline holds "no chord" for that stretch
- **AND** the entry still carries the detector's label

### Requirement: The chord timeline is kept with the song
The result of a detection SHALL be stored with the song as a timeline of entries, each with a start, an end, and either a chord (root, chord tones, optional bass note) or "no chord". The timeline SHALL cover the song without overlaps, SHALL survive a restart of StemDeck, and SHALL be removed when the song is deleted.

#### Scenario: Stored result
- **WHEN** detection ends on a song
- **THEN** the song's folder holds its chord timeline
- **AND** the timeline is still there after StemDeck restarts

#### Scenario: Silence at the start
- **WHEN** the detector finds no chord in the first seconds of a song
- **THEN** the timeline starts with a "no chord" entry for those seconds

#### Scenario: The song is deleted
- **WHEN** a user deletes a song that has a chord timeline
- **THEN** the timeline is deleted with it

### Requirement: Chord changes fall on beats
When the song has a beat grid, the timeline served to the app SHALL place every chord change on a beat of that grid, SHALL merge a chord shorter than one beat into a neighbour, and SHALL join neighbours that are the same chord. It SHALL be worked out from the stored detection and the song's current beat grid each time it is read.

#### Scenario: A change between two beats
- **WHEN** the detector places a chord change 80 ms before a beat
- **THEN** the served timeline places that change on the beat

#### Scenario: A chord shorter than a beat
- **WHEN** the detector reports a chord that lasts a third of a beat between two longer chords
- **THEN** the served timeline does not contain it, and one of its neighbours covers its time

#### Scenario: The beat grid is corrected afterwards
- **WHEN** a user moves the song's beats after detection and reads the timeline again
- **THEN** the chord changes fall on the corrected beats
- **AND** no detection ran

#### Scenario: No beat grid
- **WHEN** the song has no beat grid
- **THEN** the served timeline keeps the detector's own times
- **AND** says that it is not aligned to beats

### Requirement: The timeline is served to the app
The system SHALL serve a song's chord timeline on request, saying whether it holds the user's corrections, whether it is aligned to beats, and which detector and vocabulary produced it. It SHALL answer that there are no chords for a song that has none.

#### Scenario: Detected timeline
- **WHEN** the app reads the chords of a song after a detection
- **THEN** it receives the timeline, marked as detected and not corrected

#### Scenario: No chords yet
- **WHEN** the app reads the chords of a song that never had a detection
- **THEN** the system answers that the song has no chords

### Requirement: Detection reports progress and can be cancelled
While detection runs, the song's state SHALL say so and SHALL say which step it is in. The user SHALL be able to cancel it. A cancelled detection SHALL leave the song and any earlier chord timeline as they were. Only one detection SHALL run on a song at a time.

#### Scenario: Progress
- **WHEN** detection is running on a song
- **THEN** the song's state reports it as running, with the current step

#### Scenario: Cancel
- **WHEN** a user cancels a running detection on a song that already had chords
- **THEN** the detection stops
- **AND** the song still has the chords it had before

#### Scenario: Started twice
- **WHEN** a user starts detection on a song where one is already running
- **THEN** the system refuses the second one

### Requirement: A failed detection never harms the song
A detection that fails SHALL leave the song finished, with its stems and any earlier chord timeline untouched. The song's state SHALL carry a reason, and the app SHALL tell the user in plain words what happened. A detection that was running when StemDeck closed SHALL be reported as interrupted after the restart, not as still running.

#### Scenario: The detector stops with an error
- **WHEN** detection fails on a song
- **THEN** the song is still finished and playable
- **AND** its state says that detection failed and why

#### Scenario: StemDeck closes during detection
- **WHEN** StemDeck is closed while detection runs and is opened again
- **THEN** the song reports the detection as interrupted
- **AND** a new detection can be started

#### Scenario: No usable result
- **WHEN** detection ends and found no chord anywhere in the song
- **THEN** the app says that no chords were found, instead of showing an empty strip with no explanation

### Requirement: Detection does not overlap other work on the song
Detection SHALL be refused while the song's stems are being filled in, split or transcribed, and those actions SHALL be refused while detection runs. Deleting the song SHALL be refused while detection runs.

#### Scenario: A transcription is running
- **WHEN** a user starts chord detection on a song whose stems are being transcribed
- **THEN** the system refuses and says the song is busy

#### Scenario: Delete during detection
- **WHEN** a user deletes a song while its chords are being detected
- **THEN** the system refuses and says the song is busy

### Requirement: Detection runs on this computer
Chord detection SHALL run locally, SHALL NOT send audio or any other data over the network, and SHALL work with no internet connection. Where this install cannot detect chords at all, the app SHALL NOT offer to detect them, and SHALL still show and let the user correct the chords a song already has.

#### Scenario: Offline
- **WHEN** a user starts detection with no internet connection
- **THEN** detection runs and produces a timeline

#### Scenario: Not available on this install
- **WHEN** a song with no chords is opened on an install that has no chord detector
- **THEN** the app shows no control for chords

#### Scenario: A song that brought chords to such an install
- **WHEN** a song that already has a chord timeline is opened on an install that has no chord detector
- **THEN** its chords can be shown and corrected
- **AND** no control to detect is offered

### Requirement: Chords are written the way a musician writes them
The app SHALL show each chord as a chord symbol made from its root, its chord tones and, when shown, its bass note: a major triad as the root alone, a minor triad with `m`, sevenths, sixths and extensions with their usual figures, and added or altered tones in brackets. Chords with an established idiom SHALL use it.

#### Scenario: Common chords
- **WHEN** the timeline holds C major, A minor seventh and G dominant seventh
- **THEN** the strip shows `C`, `Am7` and `G7`

#### Scenario: Idioms
- **WHEN** the timeline holds a half-diminished seventh on B, a major chord with a sixth and a ninth on C, and a suspended fourth with a flat seventh on G
- **THEN** the strip shows `Bm7b5`, `C6/9` and `G7sus4`

#### Scenario: Altered dominant
- **WHEN** the timeline holds a dominant seventh with a flat ninth on A
- **THEN** the strip shows `A7(b9)`

#### Scenario: No chord
- **WHEN** the timeline holds "no chord" for a stretch
- **THEN** the strip shows that stretch as empty, with no symbol

### Requirement: Chords are spelled for the key being heard
The app SHALL choose between sharp and flat note names from the song's key, and SHALL move the chords with the player's transposition, so that the symbols name what is being heard. A song with no known key SHALL use a fixed default spelling.

#### Scenario: A sharp key
- **WHEN** a song in E major has a chord on the note between G and A
- **THEN** the strip shows it as G sharp, not A flat

#### Scenario: A flat key
- **WHEN** a song in F minor has that same chord
- **THEN** the strip shows it as A flat

#### Scenario: Transposed playback
- **WHEN** a user transposes a song in C major up two semitones while the strip shows `C`, `F` and `G7`
- **THEN** the strip shows `D`, `G` and `A7`

### Requirement: The bass note is kept and shown on request
The bass note the detector reports SHALL be stored with each chord. The strip SHALL leave it out by default and SHALL show it as a slash chord when the user turns bass notes on. The choice SHALL be remembered.

#### Scenario: Default
- **WHEN** the timeline holds C dominant seventh over E and bass notes are off
- **THEN** the strip shows `C7`

#### Scenario: Bass notes on
- **WHEN** the user turns bass notes on
- **THEN** the same chord is shown as `C7/E`

#### Scenario: Same chord, moving bass
- **WHEN** bass notes are off and two neighbouring entries are the same chord over different bass notes
- **THEN** the strip shows them as one chord

### Requirement: A chord strip follows playback
The app SHALL show a song's chord timeline as a strip along the song's timeline, marked as a Labs feature. The strip SHALL stay aligned with the waveform when it is zoomed or scrolled, SHALL light the chord that is sounding during playback, and SHALL move playback to a chord's start when the chord is clicked. The strip SHALL be hidden until the user turns it on.

#### Scenario: Playback
- **WHEN** a song with chords plays and the strip is shown
- **THEN** the chord under the playhead is lit, and the next one is lit when the playhead reaches it

#### Scenario: Zoom
- **WHEN** the user zooms the waveform
- **THEN** each chord in the strip stays above the audio it belongs to

#### Scenario: Click
- **WHEN** the user clicks a chord in the strip
- **THEN** playback moves to the start of that chord

#### Scenario: More chords than there is room to name
- **WHEN** the song is zoomed out so far that a chord's block is narrower than its symbol
- **THEN** that symbol is shown whole, running on past its block, or not shown at all
- **AND** no symbol is shown cut off, and no two symbols overlap

#### Scenario: A symbol with room for itself
- **WHEN** there is room to draw a chord's symbol without touching another
- **THEN** it is drawn, wherever the playhead is

#### Scenario: The sounding chord is always named
- **WHEN** playback is on a chord whose symbol is not shown for lack of room
- **THEN** its symbol is shown while it sounds

#### Scenario: Off by default
- **WHEN** a user who never turned the strip on opens a song
- **THEN** no chord strip is shown

#### Scenario: A song with no chords yet
- **WHEN** the strip is shown for a song that has no chords
- **THEN** the strip offers to detect them

### Requirement: The user can correct the chords
The user SHALL be able to change a chord by typing a chord symbol, set a stretch to "no chord", move a chord's start to another beat, and delete a chord so that the one before it covers its time. Corrections SHALL be saved with the song as they are made. A symbol the app cannot read SHALL be refused without changing the chord.

#### Scenario: Change a chord
- **WHEN** the user edits a chord shown as `C7` and types `Cmaj7`
- **THEN** the strip shows `Cmaj7` there
- **AND** it is still there after the song is closed and opened again

#### Scenario: Move a chord's start
- **WHEN** the user moves the start of a chord one beat earlier
- **THEN** that chord starts on the earlier beat and the chord before it ends there

#### Scenario: Delete a chord
- **WHEN** the user deletes a chord
- **THEN** the chord before it lasts until the start of the chord after it

#### Scenario: A symbol that cannot be read
- **WHEN** the user types `Hx9` as a chord
- **THEN** the app says it cannot read that symbol
- **AND** the chord is unchanged

### Requirement: Corrections are kept apart from the detected result
The user's corrections SHALL be stored separately from what the detector found. Running detection again SHALL replace the detected result and SHALL NOT discard the corrections: the corrected timeline SHALL stay the one shown, and the app SHALL say so. The user SHALL be able to discard the corrections and go back to the detected result.

#### Scenario: Detect again after correcting
- **WHEN** a user corrects a chord and then runs detection again
- **THEN** the strip still shows the corrected timeline
- **AND** the app says that corrections are being shown and offers to go back to the detected chords

#### Scenario: Discard corrections
- **WHEN** the user discards the corrections
- **THEN** the strip shows what the detector last found
