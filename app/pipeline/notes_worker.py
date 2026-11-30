"""On-demand stem transcription worker.

Run as its own process: `python -m app.pipeline.notes_worker <device>
<stems_dir> <stem,stem,...>`. Like vocal_split_worker.py it is **not**
persistent: transcribing is an occasional action on a finished song, so there
is no per-job model load worth keeping warm, and a process that exits gives
back every byte of three large models.

(The name is `notes_worker` because `transcribe_worker.py` is already the
Whisper lyrics worker.)

It groups the requested stems by the transcriber each is routed to
(app.core.config.TRANSCRIBE_ROUTES), loads each model once, and writes each
stem's notes to stems/transcription/<stem>.json the moment that stem is done.
So a run that dies half way keeps what it finished, and a model that cannot
load costs only the stems routed to it.

Protocol on stderr, matching vocal_split_worker.py so the parent's reader has
the same shape. Progress and log lines, and for each stem exactly one

  "@@STEM@@<json object>"   {"stem", "status": "done" | "skipped" | "error",
                             "notes": int, "code": reason code or null,
                             "transcriber": name}

then exactly one of:

  "@@DONE@@"                -- every requested stem was reported, failed or not
  "@@ERROR@@<json object>"  -- the run itself could not happen; exit(1).
                               {"message": str, "code": reason code}

Reason codes are app.core.transcription_outcome.CODES.

A second way to run it, for the transcription server
(app/transcribe_server.py): `python -m app.pipeline.notes_worker --serve
<device> <folder>`. `<folder>` is the server's working folder: the only place
this process will read audio from, since what a server is sent never enters a
library. That one **is** persistent, as demucs_worker.py is: a server exists
to transcribe, so its models stay loaded between stems and between runs. It
writes "@@READY@@" once, then reads one JSON request per line on stdin

  {"audio": "<path>", "stem": "<name>", "transcriber": "<name>" | null}

and answers each on stderr with the same progress lines as above and exactly
one

  "@@RESULT@@<json object>"  {"stem", "status": "done" | "skipped" | "error",
                              "code": reason code or null, "transcriber",
                              "model", "duration", "notes": [...],
                              "skipped": null | "silent"}

It writes no file: the notes travel in the result, because the machine it runs
on keeps no library. A failed request is a result, not an exit; EOF on stdin
ends the loop. The stem is decoded, checked for silence, routed, loaded and
transcribed by the same functions as the one-shot run, so the two cannot drift
apart.
"""

from __future__ import annotations

import gc
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from app.core.config import (
    TIMEOUT_TRANSCRIPTION,
    TRANSCRIBE_ROUTES,
    TRANSCRIBE_SILENCE_PEAK,
    TRANSCRIBERS,
)
from app.core.process import arm_parent_watchdog
from app.core.stem_files import stem_path
from app.core.transcription_files import write_notes
from app.core.transcription_outcome import MODEL_UNAVAILABLE, WORKER_FAILED


def _emit(line: str) -> None:
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def _stem_line(
    stem: str, status: str, *, notes: int = 0, code: str | None, transcriber: str
) -> None:
    _emit(
        "@@STEM@@"
        + json.dumps(
            {
                "stem": stem,
                "status": status,
                "notes": notes,
                "code": code,
                "transcriber": transcriber,
            }
        )
    )


def _progress_line(stem: str, phase: str, percent: int | None = None) -> None:
    """Tell the parent what is happening to ``stem`` right now."""
    _emit("@@PROGRESS@@" + json.dumps({"stem": stem, "phase": phase, "percent": percent}))


def _code(phase: str, exc: BaseException) -> str:
    """The reason code for a failure. A model that would not download is the
    model, whatever its words; the rest is judged the way the vocal split
    judges its own failures (the shared codes are the same strings)."""
    try:
        from app.pipeline.notes_adapters import ModelUnavailable

        if isinstance(exc, ModelUnavailable):
            return MODEL_UNAVAILABLE
        from app.pipeline.vocal_split_status import failure_code

        return failure_code(phase, exc)
    except Exception:
        # The classifier is a nicety. Failing to load it must not cost the
        # parent the error itself.
        return WORKER_FAILED


def _decode(path: Path, sample_rate: int, root: Path | None = None):
    """The whole stem as mono float32 at ``sample_rate``, or None. ``root``
    is the folder the file must be inside: the library unless given."""
    from app.pipeline.analyze import _load_audio_ffmpeg

    loaded = _load_audio_ffmpeg(
        path, sr=sample_rate, duration=None, timeout=TIMEOUT_TRANSCRIPTION, root=root
    )
    return None if loaded is None else loaded[0]


def _default_transcribers() -> Mapping[str, Callable[[], object]]:
    from app.pipeline.notes_adapters import TRANSCRIBER_CLASSES

    return TRANSCRIBER_CLASSES


def _load(transcriber, name: str, device: str) -> str:
    """Load a transcriber and return the device it ended up on.

    A model that will not load on the GPU is tried once on the CPU: Apple's
    MPS backend still lacks operators some of these models use, and a slower
    transcription beats none.

    Deliberately not app.core.model_cache.load_or_heal. That helper deletes
    the cached file when a load fails, which is right for loaders that trust a
    file's existence. These checkpoints are checked against their published
    hash before every load (notes_adapters.ensure_*), so a damaged one is
    already refetched there, and a load that fails afterwards failed for some
    other reason. Healing here once threw away a good 536 MB checkpoint
    because the GPU lacked an operator."""
    from app.pipeline.notes_adapters import ModelUnavailable

    try:
        transcriber.load(device)
        return device
    except (ImportError, ModelUnavailable):
        raise
    except Exception as exc:
        if device == "cpu":
            raise
        _emit(f"{name}: could not load on {device} ({exc}); trying the CPU")
        transcriber.load("cpu")
        return "cpu"


def _hook_progress(stem: str) -> None:
    """Route the adapters' download and load progress to the parent, as
    progress on ``stem``. A no-op with fake transcribers that never import
    the adapters' models."""
    try:
        from app.pipeline import notes_adapters
    except Exception:
        return

    def hook(phase: str, percent: int | None) -> None:
        _progress_line(stem, phase, percent)
        if phase == "downloading" and percent == 100:
            _progress_line(stem, "loading")

    notes_adapters.progress_hook = hook


def _is_silent(audio) -> bool:
    """Whether a decoded stem holds nothing worth loading a model for."""
    import numpy as np

    return audio.size == 0 or float(np.max(np.abs(audio))) < TRANSCRIBE_SILENCE_PEAK


def _transcribe(transcriber, on: str, name: str, audio, stem: str, factories):
    """``stem``'s notes, and the transcriber and device that made them.

    A transcription that fails on the GPU is tried once on the CPU with a
    fresh transcriber, which the caller then keeps: the GPU that failed once
    is not asked again for the stems that follow."""
    try:
        return transcriber.transcribe(audio, stem), transcriber, on
    except Exception as exc:
        if on == "cpu" or isinstance(exc, MemoryError):
            raise
        _emit(f"{name}: failed on {on} ({exc}); trying the CPU")
        transcriber = factories[name]()
        on = _load(transcriber, name, "cpu")
        return transcriber.transcribe(audio, stem), transcriber, on


def run(
    device: str,
    stems_dir: Path,
    stems: list[str],
    *,
    transcribers: Mapping[str, Callable[[], object]] | None = None,
    decode: Callable[[Path, int], object] = _decode,
    routes: Mapping[str, str] | None = None,
) -> dict[str, dict]:
    """Transcribe ``stems``, reporting each on stderr. Returns the outcomes,
    keyed by stem, for a caller in the same process (the tests)."""
    import numpy as np

    routes = TRANSCRIBE_ROUTES if routes is None else routes
    factories = _default_transcribers() if transcribers is None else transcribers
    outcomes: dict[str, dict] = {}

    def report(stem: str, status: str, name: str, *, notes: int = 0, code: str | None = None):
        outcomes[stem] = {"status": status, "notes": notes, "code": code, "transcriber": name}
        _stem_line(stem, status, notes=notes, code=code, transcriber=name)

    by_transcriber: dict[str, list[str]] = {}
    for stem in stems:
        name = routes.get(stem)
        if name not in factories:
            report(stem, "error", str(name), code=WORKER_FAILED)
            continue
        by_transcriber.setdefault(name, []).append(stem)

    # Cheapest first, so the quick stems are on disk before the slow model loads.
    for name in sorted(
        by_transcriber, key=lambda n: TRANSCRIBERS.index(n) if n in TRANSCRIBERS else 99
    ):
        group = by_transcriber[name]
        transcriber = factories[name]()
        rate = transcriber.sample_rate

        # Read every stem of the group first. A silent one is recorded as
        # skipped without a model: there is no reason to download and load
        # 500 MB to learn that an empty piano stem has no notes.
        audio_of: dict[str, object] = {}
        for stem in group:
            try:
                audio = decode(stem_path(stems_dir, stem), rate)
                if audio is None:
                    raise RuntimeError(f"could not read the {stem} stem")
                audio = np.asarray(audio, dtype=np.float32)
                if _is_silent(audio):
                    write_notes(
                        stems_dir,
                        stem,
                        transcriber=name,
                        model=transcriber.model,
                        duration=len(audio) / rate,
                        notes=[],
                        skipped="silent",
                    )
                    report(stem, "skipped", name)
                    continue
                audio_of[stem] = audio
            except Exception as exc:
                _emit(f"{stem}: could not be read: {exc}")
                report(stem, "error", name, code=_code("separate", exc))
        if not audio_of:
            continue

        _emit(f"loading the {name} transcriber for {', '.join(audio_of)}")
        first = next(iter(audio_of))
        _progress_line(first, "loading")
        _hook_progress(first)
        try:
            on = _load(transcriber, name, device)
        except Exception as exc:
            code = _code("import" if isinstance(exc, ImportError) else "load", exc)
            _emit(f"{name}: could not load: {exc}")
            for stem in audio_of:
                report(stem, "error", name, code=code)
            continue

        for stem, audio in audio_of.items():
            _emit(f"transcribing {stem} with {name}")
            _progress_line(stem, "transcribing")
            try:
                notes, transcriber, on = _transcribe(transcriber, on, name, audio, stem, factories)
                write_notes(
                    stems_dir,
                    stem,
                    transcriber=name,
                    model=transcriber.model,
                    duration=len(audio) / rate,
                    notes=notes,
                )
                report(stem, "done", name, notes=len(notes))
            except Exception as exc:
                _emit(f"{stem}: transcription failed: {exc}")
                report(stem, "error", name, code=_code("separate", exc))
        # Give the model's memory back before the next one loads.
        del transcriber, audio_of
        gc.collect()
    return outcomes


def serve_one(
    request: Mapping,
    loaded: dict[str, tuple[object, str]],
    device: str,
    *,
    factories: Mapping[str, Callable[[], object]],
    decode: Callable[[Path, int], object] = _decode,
    routes: Mapping[str, str] | None = None,
) -> dict:
    """One request of the serve loop: the stem's result, notes included.

    ``loaded`` holds the transcribers already loaded, by name, with the device
    each ended up on. It is what makes the second stem of a kind cost no load,
    and it is changed here: a transcriber joins it once loaded and leaves it
    when it fails, so the next request starts from a fresh one."""
    import numpy as np

    routes = TRANSCRIBE_ROUTES if routes is None else routes
    stem = request.get("stem")
    stem = stem if isinstance(stem, str) else ""
    asked = request.get("transcriber")
    name = asked if isinstance(asked, str) and asked else routes.get(stem)
    result: dict = {
        "stem": stem,
        "status": "error",
        "code": WORKER_FAILED,
        "transcriber": name if isinstance(name, str) else None,
        "model": None,
        "duration": 0.0,
        "notes": [],
        "skipped": None,
    }
    audio_path = request.get("audio")
    if name not in factories or not isinstance(audio_path, str) or not audio_path:
        return result

    kept = loaded.get(name)
    transcriber = kept[0] if kept is not None else factories[name]()
    rate = transcriber.sample_rate
    result["model"] = transcriber.model
    try:
        audio = decode(Path(audio_path), rate)
        if audio is None:
            raise RuntimeError(f"could not read the {stem} stem")
        audio = np.asarray(audio, dtype=np.float32)
    except Exception as exc:
        _emit(f"{stem}: could not be read: {exc}")
        result["code"] = _code("separate", exc)
        return result
    result["duration"] = round(len(audio) / rate, 3)
    # Before any model: a silent stem costs a decode and nothing else.
    if _is_silent(audio):
        return {**result, "status": "skipped", "code": None, "skipped": "silent"}

    if kept is None:
        _emit(f"loading the {name} transcriber for {stem}")
        _progress_line(stem, "loading")
        _hook_progress(stem)
        try:
            on = _load(transcriber, name, device)
        except Exception as exc:
            _emit(f"{name}: could not load: {exc}")
            result["code"] = _code("import" if isinstance(exc, ImportError) else "load", exc)
            return result
        loaded[name] = (transcriber, on)
    else:
        on = kept[1]

    _emit(f"transcribing {stem} with {name}")
    _progress_line(stem, "transcribing")
    try:
        notes, transcriber, on = _transcribe(transcriber, on, name, audio, stem, factories)
    except Exception as exc:
        _emit(f"{stem}: transcription failed: {exc}")
        # Whatever state the failure left the model in is not handed to the
        # next stem.
        loaded.pop(name, None)
        gc.collect()
        result["code"] = _code("separate", exc)
        return result
    loaded[name] = (transcriber, on)
    return {**result, "status": "done", "code": None, "notes": notes}


def serve(
    device: str,
    lines,
    *,
    transcribers: Mapping[str, Callable[[], object]] | None = None,
    decode: Callable[[Path, int], object] | None = None,
    routes: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> None:
    """Answer one request per line of ``lines`` until they end, keeping every
    transcriber loaded in between. See the module docstring for the protocol.

    ``root`` is the folder requests' audio must be inside. A request naming a
    file anywhere else is answered as unreadable, whoever sent it."""
    factories = _default_transcribers() if transcribers is None else transcribers
    if decode is None:

        def decode(path: Path, sample_rate: int):
            return _decode(path, sample_rate, root)

    loaded: dict[str, tuple[object, str]] = {}
    _emit("@@READY@@")
    for line in lines:
        line = line.strip()
        if not line:
            continue
        stem = ""
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("a request is a JSON object")
            if isinstance(request.get("stem"), str):
                stem = request["stem"]
            result = serve_one(
                request, loaded, device, factories=factories, decode=decode, routes=routes
            )
        except Exception as exc:
            # One bad request, or one failure nothing below caught, costs that
            # request and leaves the loop serving.
            _emit(f"request failed: {exc}")
            result = {
                "stem": stem,
                "status": "error",
                "code": _code("unknown", exc),
                "transcriber": None,
                "model": None,
                "duration": 0.0,
                "notes": [],
                "skipped": None,
            }
        _emit("@@RESULT@@" + json.dumps(result))


def main() -> None:
    # A Force-Quit of the app otherwise orphans this process holding the GPU
    # and several GB of model (#519).
    arm_parent_watchdog()
    if len(sys.argv) >= 2 and sys.argv[1] == "--serve":
        if len(sys.argv) < 4:
            _emit(
                "@@ERROR@@"
                + json.dumps(
                    {
                        "message": "usage: notes_worker --serve <device> <folder>",
                        "code": WORKER_FAILED,
                    }
                )
            )
            sys.exit(1)
        serve(sys.argv[2], sys.stdin, root=Path(sys.argv[3]))
        return
    if len(sys.argv) < 4:
        _emit(
            "@@ERROR@@"
            + json.dumps(
                {
                    "message": "usage: notes_worker <device> <stems_dir> <stem,stem,...>",
                    "code": WORKER_FAILED,
                }
            )
        )
        sys.exit(1)
    device, stems_dir = sys.argv[1], Path(sys.argv[2])
    stems = [s for s in sys.argv[3].split(",") if s]
    try:
        run(device, stems_dir, stems)
    except Exception as exc:
        _emit("@@ERROR@@" + json.dumps({"message": str(exc), "code": _code("unknown", exc)}))
        sys.exit(1)
    _emit("@@DONE@@")


if __name__ == "__main__":
    main()
