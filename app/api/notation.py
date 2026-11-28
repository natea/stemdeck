"""The Notation view: a song's MIDI as sheet music and tablature.

    GET   /api/jobs/{id}/notation.alphatex   the score the view draws
    POST  /api/jobs/{id}/notation.gp         hold a Guitar Pro file the view made
    GET   /api/jobs/{id}/notation.gp         download it
    GET   /api/jobs/{id}/notation/tab        tuning, capo, and staff or tab
    PATCH /api/jobs/{id}/notation/tab        change them

No notes are made here. The notes are the ones in the stems' .mid files
(POST /api/jobs/{id}/midi, app/api/midi.py), read back from the files
themselves like the piano roll's (GET .../midi/{stem}/notes). What this adds
is the step from notes in seconds to a page of music: each note is put on the
song's beat grid (app/pipeline/quantize.py), guitar and bass get a string and
fret (app/pipeline/fingering.py), and the result is written as alphaTex
(app/pipeline/notes_alphatex.py), the text score alphaTab draws in the page.

Nothing of that is stored. It is worked out on every request from the files,
the grid and the tab choices as they are now, so a corrected grid, a stem
transcribed again or a new tuning is simply what the next request returns.
The tab choices are the one thing kept (app/core/tab_files.py).

Every refusal is {"detail": <sentence>, "code": <code>}, as the MIDI routes'
are. docs/api.md has the contract.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.api.midi import _job
from app.api.stems import _title_slug
from app.core.config import (
    CACHE_DIR,
    JOBS_DIR,
    MIDI_STEMS,
    NOTATION_ONE_VOICE,
    NOTATION_ORDER,
    QUANTIZE_DEFAULT_BEATS_PER_BAR,
    QUANTIZE_PARTS,
    QUANTIZE_PARTS_DEFAULT,
    TAB_CUSTOM_PITCH_MAX,
    TAB_CUSTOM_PITCH_MIN,
    TAB_CUSTOM_STRINGS_MAX,
    TAB_CUSTOM_STRINGS_MIN,
    TAB_DISPLAYS,
    TAB_MAX_CAPO,
    TAB_STEMS,
    TAB_TUNINGS,
)
from app.core.models import Job
from app.core.tab_files import TabSettingsError, read_tab, update_tab
from app.pipeline import midi as midi_run
from app.pipeline import midi_file
from app.pipeline.quantize import NoBeatGrid, QNote, bars_of, grid_beats, quantize

logger = logging.getLogger("stemdeck.api.notation")

router = APIRouter()

_ALPHATEX_TYPE = "text/plain; charset=utf-8"
_GUITAR_PRO_TYPE = "application/octet-stream"
# Where a Guitar Pro file waits between being made in the page and being
# downloaded: one per song, replaced by the next, gone after a few minutes.
_GUITAR_PRO_DIR = CACHE_DIR / "guitar-pro"
_GUITAR_PRO_KEEP_SEC = 600
# A real song's file is about 100 KB. The same ceiling as a JSON body
# (app/main.py), which is what refuses a larger one before it is read.
_GUITAR_PRO_MAX_BYTES = 4 * 1024 * 1024
# What a Guitar Pro 7 file is: a zip that holds its score under this name.
_GUITAR_PRO_SCORE = "Content/score.gpif"
# Never cached: the score changes whenever the beat grid, a .mid or a tab
# choice does.
_NO_STORE = {"Cache-Control": "no-store"}

_REFUSALS: dict[str, tuple[int, str]] = {
    "job_not_found": (404, "job not found"),
    "bad_parts": (400, "parts must be one of: " + ", ".join(map(str, QUANTIZE_PARTS))),
    "stem_not_supported": (400, "a stem asked for cannot have MIDI"),
    "no_midi": (404, "a stem asked for has no MIDI file"),
    "no_notes": (404, "this song has no MIDI notes to draw"),
    "no_beat_grid": (409, "this song has no beat grid to put the notes into bars"),
    "bad_tab": (400, "that tablature choice cannot be saved"),
    "too_large": (413, "the Guitar Pro file is too large"),
    "not_guitar_pro": (400, "that is not a Guitar Pro (.gp) file"),
    "no_file": (404, "no Guitar Pro file is waiting: make it again from the Notation view"),
}


def _refusal(code: str, detail: str | None = None) -> JSONResponse:
    status, sentence = _REFUSALS[code]
    return JSONResponse(
        {"detail": detail or sentence, "code": code}, status_code=status, headers=_NO_STORE
    )


class _Refused(Exception):
    """A request the helpers below cannot serve, by its refusal code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# -- the notes


def _midi_stems(job_dir: Path) -> list[str]:
    """The stems with a .mid file, in score order."""
    root = JOBS_DIR.resolve()
    return [
        stem
        for stem in NOTATION_ORDER
        if (path := midi_run.midi_path(job_dir, stem).resolve()).is_file()
        and path.is_relative_to(root)
    ]


def _read(job_dir: Path, stem: str) -> list[dict] | None:
    """The notes of the stem's file as the quantiser takes them, or None for a
    file that cannot be read: the stem then has nothing to draw."""
    try:
        read = midi_file.read_notes(midi_run.midi_path(job_dir, stem))
    except (OSError, midi_file.MidiReadError):
        logger.warning("could not read the %s MIDI file in %s", stem, job_dir.name)
        return None
    return [
        {"start": start, "end": end, "pitch": pitch, "velocity": velocity}
        for start, end, pitch, velocity in read["notes"]
    ]


def _song_notes(job_dir: Path) -> dict[str, list[dict]]:
    """The notes of every stem that has a .mid file, in score order. A file
    with no note in it, or one that cannot be read, has an empty list.
    Refused when the song has no file at all."""
    read = {stem: _read(job_dir, stem) or [] for stem in _midi_stems(job_dir)}
    if not read:
        raise _Refused("no_notes")
    return read


def _wanted(have: dict[str, list[dict]], stems: str) -> list[str]:
    """The stems a request names, or every stem with a file. Refused when one
    named is no MIDI stem or has no file."""
    names = list(dict.fromkeys(s for s in (part.strip() for part in stems.split(",")) if s))
    if not names:
        return list(have)
    if any(name not in MIDI_STEMS for name in names):
        raise _Refused("stem_not_supported")
    if any(name not in have for name in names):
        raise _Refused("no_midi")
    return names


def _grid(job_dir: Path) -> dict | None:
    """The song's beat grid with the user's edits applied, as the MIDI files'
    own tempo reads it (midi_run.read_grid), marked ``edited`` when it has."""
    grid, edited = midi_run.read_grid(job_dir / "stems")
    if grid is None:
        return None
    return {**grid, "bars": grid.get("bars") or [], "edited": edited}


def _quantised(
    have: dict[str, list[dict]], names: list[str], grid: dict, parts: int
) -> dict[str, list[QNote]]:
    """Each named stem's notes on the grid, stems with none left out: a silent
    stem is no track and no staff. Refused when nothing is left."""
    out: dict[str, list[QNote]] = {}
    for name in names:
        if not have[name]:
            continue
        placed = quantize(have[name], grid, parts, monophonic=name in NOTATION_ONE_VOICE)
        if placed:
            out[name] = placed
    if not out:
        raise _Refused("no_notes")
    return out


def _fingered(job_dir: Path, notes: dict[str, list[QNote]], parts: int) -> tuple[dict, dict]:
    """The tab of each fretted stem in ``notes``, from the song's tuning and
    capo: what the writer draws (a TabStaff per stem) and what the view tells
    the user (how many notes found no place, why, and a tuning that would do
    better). Worked out on every request, never stored."""
    from app.pipeline.fingering import assign, reasons, suggest_tuning
    from app.pipeline.notes_alphatex import TabStaff

    choices = read_tab(job_dir)
    staves: dict = {}
    facts: dict[str, dict] = {}
    for stem in TAB_STEMS:
        if stem not in notes:
            continue
        choice = choices[stem]
        placed, unplaced = assign(
            notes[stem],
            choice["tuning"],
            choice["capo"],
            # A silence of a bar lets the hand move for free.
            reset_steps=parts * QUANTIZE_DEFAULT_BEATS_PER_BAR,
        )
        staves[stem] = TabStaff(choice["tuning"], choice["capo"], choice["display"], placed)
        facts[stem] = {
            **choice,
            "notes": len(notes[stem]),
            "unplaced": len(unplaced),
            "reasons": reasons(unplaced),
            "suggestion": suggest_tuning(notes[stem], stem, choice["tuning"], choice["capo"]),
        }
    return staves, facts


def _file_name(job: Job, ext: str) -> str:
    """Named after the song like its other downloads (app/api/stems.py)."""
    return f"{_title_slug(job.title) or 'notation'}.{ext}"


def _grid_summary(grid: dict) -> dict:
    return {
        "confidence": grid.get("confidence"),
        "detector": grid.get("detector"),
        "bpm": grid.get("bpm"),
        "edited": bool(grid.get("edited")),
    }


@router.get("/jobs/{job_id}/notation.alphatex", response_model=None)
def get_alphatex(
    job_id: str,
    stems: str = Query(default="", max_length=256, description="Comma-separated stem names"),
    parts: int = Query(default=QUANTIZE_PARTS_DEFAULT, description="Parts per beat"),
    format: str = Query(default="text", pattern="^(text|json)$", description="text or json"),
    unplaced: str = Query(
        default="staff",
        pattern="^(staff|omit)$",
        description="Notes with no string and fret: on a staff of their own, or left out",
    ),
) -> Response:
    """The song's MIDI notes as alphaTex, the text score alphaTab reads: what
    the Notation view draws.

    A track per stem that has a .mid file with notes in it. ``guitar`` and
    ``bass`` are staff notation, tablature or both, as the song's tab choices
    say, with a string and fret for every note the tuning reaches. Bars and
    time signatures come from the beat grid, and a sync point per bar pins
    each bar to its time in the song, so a cursor can follow the audio.

    With ``format=json`` the text comes inside an object that also says what
    it shows: the stems drawn, the stems that could be, the grid's confidence,
    and for each fretted stem its tuning, how many notes found no place on the
    instrument and why, and a tuning that would reach more of them.

    A fretted stem shown as staff and tab is one staff, unless some of its
    notes have no place on the instrument: then the staff with every note and
    the tab are two staves, so nothing is hidden. ``unplaced=omit`` leaves
    those notes out instead and keeps every stem to one staff, which is the
    form a tab editor reads: the view makes its Guitar Pro file from that."""
    from app.pipeline.notes_alphatex import alphatex_score

    job, job_dir = _job(job_id)
    if job is None or job_dir is None:
        return _refusal("job_not_found")
    if parts not in QUANTIZE_PARTS:
        return _refusal("bad_parts")
    grid = _grid(job_dir)
    try:
        have = _song_notes(job_dir)
        names = _wanted(have, stems)
        if grid is None:
            raise NoBeatGrid("the song has no beat grid")
        beats = grid_beats(grid)
        notes = _quantised(have, names, grid, parts)
    except NoBeatGrid:
        return _refusal("no_beat_grid")
    except _Refused as refused:
        return _refusal(refused.code)
    bars = bars_of(grid, len(beats))
    staves, facts = _fingered(job_dir, notes, parts)
    text = alphatex_score(
        notes,
        bars,
        beats,
        parts,
        title=job.title or "",
        bpm=grid.get("bpm") or job.bpm,
        key_name=job.key,
        scale=job.scale,
        tabs=staves,
        split_unplaced=unplaced == "staff",
    )
    if format == "text":
        return Response(content=text, media_type=_ALPHATEX_TYPE, headers=_NO_STORE)
    return JSONResponse(
        {
            "job_id": job_id,
            "parts": parts,
            "parts_choices": list(QUANTIZE_PARTS),
            "stems": list(notes),
            # Every stem with notes, shown or not: what the view can offer.
            "available": [name for name, found in have.items() if found],
            # Stems drawn as one voice whose held notes may be shortened. Not
            # the drums (a hit has no length to lose) and not the stems that
            # are one line already.
            "polyphonic": [
                name for name in notes if name != "drums" and name not in NOTATION_ONE_VOICE
            ],
            "bars": len(bars),
            "grid": _grid_summary(grid),
            "tab": facts,
            # The Guitar Pro file is made from this text by alphaTab, in the
            # page: its name comes from here, the song's like every download.
            "file_names": {"guitar_pro": _file_name(job, "gp")},
            "alphatex": text,
        },
        headers=_NO_STORE,
    )


# -- the Guitar Pro file


def _guitar_pro_path(job_id: str) -> Path:
    return _GUITAR_PRO_DIR / f"{job_id}.gp"


def _is_guitar_pro(data: bytes) -> bool:
    """Whether ``data`` is a Guitar Pro 7 file: a zip with a score in it."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _GUITAR_PRO_SCORE in archive.namelist()
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


def _drop_stale_guitar_pro(now: float) -> None:
    """Remove held files nobody came back for."""
    if not _GUITAR_PRO_DIR.is_dir():
        return
    for path in _GUITAR_PRO_DIR.iterdir():
        try:
            if now - path.stat().st_mtime > _GUITAR_PRO_KEEP_SEC:
                path.unlink(missing_ok=True)
        except OSError:
            continue


@router.post("/jobs/{job_id}/notation.gp", response_model=None)
async def hold_guitar_pro(job_id: str, request: Request) -> JSONResponse:
    """Hold a Guitar Pro file for download.

    The Notation view makes the song's Guitar Pro file itself, with alphaTab,
    from the same score it draws. A file made in a page can be saved by a
    browser, but not by the desktop app, whose shell only saves what it
    fetches from this server. So the view sends the file's bytes here, and
    then downloads them from the GET below like any other export.

    The body is the file. It is kept for a few minutes, one per song, and
    answers with where to download it and what it is called."""
    job, job_dir = _job(job_id)
    if job is None or job_dir is None:
        return _refusal("job_not_found")
    # app/main.py has already refused a body that declares more than 4 MB, or
    # no length at all.
    held = await request.body()
    if len(held) > _GUITAR_PRO_MAX_BYTES:
        return _refusal("too_large")
    if not _is_guitar_pro(held):
        return _refusal("not_guitar_pro")

    def write() -> None:
        _GUITAR_PRO_DIR.mkdir(parents=True, exist_ok=True)
        _drop_stale_guitar_pro(time.time())
        final = _guitar_pro_path(job_id)
        tmp = final.with_name(f".{final.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(held)
            os.replace(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)

    await asyncio.to_thread(write)
    return JSONResponse(
        {
            "job_id": job_id,
            "url": f"/api/jobs/{job_id}/notation.gp",
            "file_name": _file_name(job, "gp"),
            "bytes": len(held),
        },
        headers=_NO_STORE,
    )


@router.get("/jobs/{job_id}/notation.gp", response_model=None)
def get_guitar_pro(job_id: str) -> Response:
    """The Guitar Pro file the Notation view last made for this song, named
    after the song. 404 no_file when none is waiting: it is made on demand by
    the view (POST above) and kept only for a few minutes."""
    job, job_dir = _job(job_id)
    if job is None or job_dir is None:
        return _refusal("job_not_found")
    path = _guitar_pro_path(job_id)
    try:
        fresh = time.time() - path.stat().st_mtime <= _GUITAR_PRO_KEEP_SEC
        data = path.read_bytes() if fresh else b""
    except OSError:
        fresh, data = False, b""
    if not fresh:
        path.unlink(missing_ok=True)
        return _refusal("no_file")
    return Response(
        content=data,
        media_type=_GUITAR_PRO_TYPE,
        headers={
            **_NO_STORE,
            "Content-Disposition": f'attachment; filename="{_file_name(job, "gp")}"',
        },
    )


# -- the tab choices


def _tab_payload(job_id: str, choices: dict[str, dict]) -> dict:
    return {
        "job_id": job_id,
        "stems": choices,
        "presets": {
            stem: {name: list(strings) for name, strings in presets.items()}
            for stem, presets in TAB_TUNINGS.items()
        },
        "displays": list(TAB_DISPLAYS),
        "max_capo": TAB_MAX_CAPO,
        "custom": {
            "min_strings": TAB_CUSTOM_STRINGS_MIN,
            "max_strings": TAB_CUSTOM_STRINGS_MAX,
            "min_pitch": TAB_CUSTOM_PITCH_MIN,
            "max_pitch": TAB_CUSTOM_PITCH_MAX,
        },
    }


class TabChoice(BaseModel):
    """One stem's choices. Only what is sent is changed. The values are
    checked in app/core/tab_files.py, which says what is wrong with them."""

    model_config = ConfigDict(extra="forbid")

    preset: str | None = Field(default=None, max_length=32)
    tuning: list[StrictInt] | None = Field(default=None, max_length=16)
    capo: StrictInt | None = None
    display: str | None = Field(default=None, max_length=16)


class TabBody(BaseModel):
    # A field per stem that can be tab (app.core.config.TAB_STEMS).
    model_config = ConfigDict(extra="forbid")

    guitar: TabChoice | None = None
    bass: TabChoice | None = None


@router.get("/jobs/{job_id}/notation/tab", response_model=None)
def get_tab(job_id: str) -> JSONResponse:
    """The song's tablature choices for each fretted stem: the tuning (a named
    preset or custom strings, as open-string MIDI pitches, lowest first), the
    capo, and whether the stem is drawn as staff, tab or both. A song that has
    never been given any has standard tuning, no capo and both. The tunings on
    offer ride along."""
    job, job_dir = _job(job_id)
    if job is None or job_dir is None:
        return _refusal("job_not_found")
    return JSONResponse(_tab_payload(job_id, read_tab(job_dir)), headers=_NO_STORE)


@router.patch("/jobs/{job_id}/notation/tab", response_model=None)
def patch_tab(job_id: str, body: TabBody) -> JSONResponse:
    """Change tablature choices: ``{"guitar": {"preset": "drop_d", "capo": 2,
    "display": "tab"}}``. A stem takes ``preset`` (one of the tunings on
    offer) or ``tuning`` (four to eight open-string pitches), and may set
    ``capo`` and ``display``; what is left out stays as it was. Nothing is
    saved when any part is refused. No MIDI run: the next score is fingered
    for the new choices."""
    job, job_dir = _job(job_id)
    if job is None or job_dir is None:
        return _refusal("job_not_found")
    changes = {
        stem: choice.model_dump(exclude_unset=True)
        for stem in TAB_STEMS
        if (choice := getattr(body, stem)) is not None
    }
    try:
        choices = update_tab(job_dir, changes)
    except TabSettingsError as e:
        return _refusal("bad_tab", str(e))
    except OSError:
        logger.exception("[%s] could not save the tab choices", job_id)
        return _refusal("bad_tab")
    return JSONResponse(_tab_payload(job_id, choices), headers=_NO_STORE)
