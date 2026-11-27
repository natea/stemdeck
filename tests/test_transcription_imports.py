"""Transcription adds several heavy libraries. None of them may load with the
app: they belong to a worker process that runs on demand, and to an export
that is built when someone asks for it.
"""

from __future__ import annotations

import subprocess
import sys

_HEAVY = (
    "music21",
    "mt3_infer",
    "torchcrepe",
    "piano_transcription_inference",
    "transformers",
)


def test_importing_the_app_loads_no_transcription_library():
    code = f"import sys, app.main\nprint(','.join(m for m in {_HEAVY!r} if m in sys.modules))\n"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == ""


def test_the_adapters_module_itself_imports_no_model_library():
    """The API never imports it, but if it ever does, it still costs nothing:
    the model libraries are imported inside the classes that use them."""
    code = (
        "import sys, app.pipeline.notes_adapters, app.pipeline.notes_worker\n"
        f"print(','.join(m for m in {_HEAVY!r} if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == ""


def test_transformers_is_a_version_yourmt3_runs_on():
    """mt3-infer's vendored YourMT3+ decoder breaks on transformers 4.46 and
    later (measured: 4.46.3 and 4.47.1 fail in the decoder, 5.x does not
    import). pyproject.toml caps it; this fails loudly if the cap is lifted."""
    from importlib.metadata import version

    major, minor = (int(p) for p in version("transformers").split(".")[:2])
    assert (major, minor) == (4, 45)


# Chord detection (openspec change add-chord-recognition) follows the same
# rule: lv-chordia and what it brings load in app/pipeline/chords_worker.py's
# process and nowhere else.
_CHORD_HEAVY = ("lv_chordia", "h5py", "pretty_midi", "pydub")


def test_importing_the_app_loads_no_chord_library():
    code = (
        f"import sys, app.main\nprint(','.join(m for m in {_CHORD_HEAVY!r} if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == ""


def test_the_chord_modules_themselves_import_no_model_library():
    """The worker imports lv-chordia inside the function that runs it, after
    its checkpoints are verified, so even importing the worker is free."""
    code = (
        "import sys, app.pipeline.chords, app.pipeline.chords_worker, "
        "app.pipeline.chord_labels, app.pipeline.chord_snap, app.core.chord_files\n"
        f"print(','.join(m for m in ({_CHORD_HEAVY!r} + ('torch', 'librosa')) if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == ""
