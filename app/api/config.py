from __future__ import annotations

import importlib.util
import platform
import sys
from pathlib import Path

from fastapi import APIRouter

from app.core.config import (
    CHORDS_CHECKPOINT_DIR,
    EXTRA_STEM_NAMES,
    QUANTIZE_PARTS,
    QUANTIZE_PARTS_DEFAULT,
    STEM_NAMES,
    TRANSCRIBE_ROUTES,
)
from app.core.settings import get_transcribe_remote_enabled, transcribe_remote_host

router = APIRouter()


@router.get("/config")
def get_config() -> dict:
    # extra_stem_names (#275) are produced only when a job's on-demand
    # lead/backing vocal split has run -- kept separate from stem_names so
    # existing clients that assume "every job produces exactly these stems"
    # are unaffected; new clients merge it into their lane vocab (see
    # syncStemNamesFromAPI in static/js/constants.js).
    return {
        "stem_names": list(STEM_NAMES),
        "extra_stem_names": list(EXTRA_STEM_NAMES),
        # Stem transcription (POST /api/jobs/{id}/transcription). False where
        # its model runtimes are not installed (Intel macOS, pyproject.toml)
        # and no transcription server is set up: the client then shows no
        # Transcribe control at all.
        "transcription_available": transcription_available(),
        # Whether this computer can transcribe by itself, server or no
        # server: what decides if "run on this computer instead" is offered.
        "transcription_local_available": transcription_local_available(),
        # Where a run started now would happen: "remote" when a transcription
        # server is set up and switched on, else "local", else null where
        # there is nowhere. With "remote", the host stems are sent to, for
        # the app to show before anything is sent.
        "transcription_runs_on": transcription_runs_on(),
        "transcription_remote_host": transcribe_remote_host(),
        # Which kind of transcriber each stem goes to, so the client can say
        # what a stem will be transcribed with before anyone asks.
        "transcription_routes": dict(TRANSCRIBE_ROUTES),
        # The resolutions the quantised exports accept, and the default.
        "quantize_parts": list(QUANTIZE_PARTS),
        "quantize_parts_default": QUANTIZE_PARTS_DEFAULT,
        # Chord detection (POST /api/jobs/{id}/chords). False where the
        # detector or its model files are not installed: the client then
        # offers no control to detect with.
        "chords_available": chords_available(),
    }


def transcription_local_available() -> bool:
    """Whether this install can transcribe stems on this computer."""
    return not (sys.platform == "darwin" and platform.machine() == "x86_64")


def transcription_available() -> bool:
    """Whether a transcription can be started at all: here, or on a
    transcription server that is set up and switched on."""
    return transcription_local_available() or get_transcribe_remote_enabled()


def transcription_runs_on() -> str | None:
    """Where a run started now would happen, or None when nowhere."""
    if get_transcribe_remote_enabled():
        return "remote"
    return "local" if transcription_local_available() else None


def chords_available() -> bool:
    """Whether this install can detect chords: the lv-chordia package is
    there, and so is the folder its wheel installs the checkpoints to. Finds
    the package without importing it (app/pipeline/chords_worker.py is the
    only place that does)."""
    try:
        if importlib.util.find_spec("lv_chordia") is None:
            return False
    except (ImportError, ValueError):
        return False
    return Path(sys.prefix).joinpath(*CHORDS_CHECKPOINT_DIR).is_dir()
