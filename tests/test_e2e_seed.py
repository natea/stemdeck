"""The browser tests' fixture songs are songs of the current loudness method
(#923). tests/e2e/seed.py writes the number rather than importing it, so a
change of LOUDNESS_VERSION has to change the seed too: an older one makes the
first open measure the fixture again, and every later spec in the run then
shows the "measured again" note under the cards."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from app.core.models import LOUDNESS_VERSION, clean_midi
from app.pipeline import midi as midi_run
from app.pipeline import midi_file

SEED = Path(__file__).parent / "e2e" / "seed.py"


def test_the_fixture_songs_use_the_current_loudness_method(tmp_path):
    spec = importlib.util.spec_from_file_location("e2e_seed", SEED)
    assert spec is not None and spec.loader is not None
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)

    record = seed._build_job(tmp_path, seed.JOB_ID, seed.TITLE, 1)
    assert record["loudness_version"] == LOUDNESS_VERSION


def test_the_fixture_midi_is_what_a_midi_run_leaves(tmp_path):
    """The Notation view's browser tests read the seed's .mid files through
    the real endpoints. The seed writes them itself rather than importing the
    app's writer, so this holds the two together: each file is where a run
    puts it, the app's own reader gets back the notes the seed wrote, and the
    state recorded for the song is one the page is given unchanged."""
    spec = importlib.util.spec_from_file_location("e2e_seed", SEED)
    assert spec is not None and spec.loader is not None
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)

    fields = seed._add_midi(tmp_path, seed.MP3_JOB_ID)
    assert clean_midi(fields["midi"]) == fields["midi"]
    for stem, notes in seed._midi_notes().items():
        read = midi_file.read_notes(midi_run.midi_path(tmp_path / seed.MP3_JOB_ID, stem))
        assert read["bpm"] == 120.0
        assert fields["midi"][stem]["notes"] == len(read["notes"]) == len(notes)
        for (start, end, pitch, velocity), got in zip(sorted(notes), read["notes"], strict=True):
            assert got[2:] == [pitch, velocity]
            assert abs(got[0] - start) < 0.001 and abs(got[1] - end) < 0.001
