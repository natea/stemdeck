"""On-demand stem transcription: the parent side.

A post-hoc action on an already-"done" job (POST /api/jobs/{id}/transcription
in app/api/transcription.py), not part of the import pipeline. A run happens
in one of two places, and transcribe_stems picks which:

- **Here.** Starts app/pipeline/notes_worker.py as a fresh process per run,
  the way the lead and backing vocal split does (app/pipeline/vocal_split.py),
  reads its progress, and returns what happened to each stem.
- **On a transcription server** the user runs on another machine
  (app/transcribe_server.py), when one is set up in Settings. Each stem's
  audio is sent there, one request per stem, and what comes back is written
  with the same write_notes the worker uses. Nothing downstream can tell the
  two apart except by the ``ran_on`` each result carries.

The place is the setting's, or the caller's ``where``. It is never changed on
the way: a run sent to a server that cannot be reached ends with that reason,
and no model is started here in its stead. Offering to run here is the
caller's to do, as a new run.

Nothing here touches the stems themselves. Each stem's notes are written
under stems/transcription/ as it finishes, so whatever ends the run early (a
cancel, a stall, a crash, a lost link) leaves the stems that were done with
their results: the error this raises carries those outcomes with it.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.core.config import (
    TIMEOUT_TRANSCRIPTION,
    TRANSCRIBE_ROUTES,
    TRANSCRIBERS,
    TRANSCRIPTION_WATCHDOG_POLL_SEC,
)
from app.core.models import Job, _set
from app.core.registry import set_proc
from app.core.settings import get_demucs_device, transcribe_remote
from app.core.stem_files import stem_path
from app.core.transcription_files import write_notes
from app.core.transcription_outcome import (
    CANCELLED,
    CODES,
    REMOTE_BUSY,
    REMOTE_UNREACHABLE,
    TIMEOUT,
    WORKER_FAILED,
)
from app.pipeline import notes_remote
from app.pipeline.errors import SeparationError
from app.pipeline.vocal_split_status import failure_code

logger = logging.getLogger("stemdeck.pipeline")

_PHASES = frozenset(("starting", "downloading", "loading", "transcribing", "finishing"))

# What one stem's outcome looks like: {"status": "done" | "skipped" | "error",
# "notes": int, "code": reason code or None, "transcriber": name,
# "ran_on": "local" | "remote"}. ``ran_on`` is where the run that produced the
# outcome happened, a failed one included.
Outcome = dict

LOCAL = "local"
REMOTE = "remote"


class TranscriptionError(SeparationError):
    """A run that ended before it reported every stem, with the reason as one
    of app.core.transcription_outcome.CODES. ``outcomes`` holds the stems it
    did report, whose results are on disk and are kept."""

    def __init__(
        self, message: str, *, code: str, outcomes: dict[str, Outcome] | None = None, **kwargs
    ) -> None:
        super().__init__(message, **kwargs)
        self.code = code if code in CODES else WORKER_FAILED
        self.outcomes: dict[str, Outcome] = outcomes or {}


def _spawn_cmd(device: str, stems_dir: Path, names: list[str]) -> list[str]:
    return [
        sys.executable,
        "-m",
        "app.pipeline.notes_worker",
        device,
        str(stems_dir),
        ",".join(names),
    ]


def _outcome(raw: object) -> tuple[str, Outcome] | None:
    """A worker's @@STEM@@ object as (stem, outcome), or None if malformed."""
    if not isinstance(raw, dict) or not isinstance(raw.get("stem"), str):
        return None
    status = raw.get("status")
    if status not in ("done", "skipped", "error"):
        return None
    code = raw.get("code")
    # Only a failed stem has a reason, and only a known one leaves this function.
    code = (code if code in CODES else WORKER_FAILED) if status == "error" else None
    notes = raw.get("notes")
    return raw["stem"], {
        "status": status,
        "notes": notes if isinstance(notes, int) and notes >= 0 else 0,
        "code": code,
        "transcriber": raw.get("transcriber") if isinstance(raw.get("transcriber"), str) else None,
        "ran_on": LOCAL,
    }


def runs_on(where: str | None = None) -> str:
    """Where a run asked for with ``where`` happens: the caller's choice, or
    the server when one is set up and switched on, or here."""
    if where in (LOCAL, REMOTE):
        return where
    return REMOTE if transcribe_remote() is not None else LOCAL


def transcribe_stems(
    job: Job, stems_dir: Path, names: list[str], where: str | None = None
) -> dict[str, Outcome]:
    """Transcribe ``names`` and return each stem's outcome.

    ``where`` is "local" or "remote"; None follows the setting. A stem that
    failed is an outcome, not an exception: the run goes on to the others.
    Raises TranscriptionError only when the run itself ended early (cancelled,
    stalled, crashed, never started, the link to the server failed), carrying
    the outcomes so far. A run that could not happen where it was sent is
    never tried in the other place.
    """
    if runs_on(where) == REMOTE:
        return _transcribe_remote(job, stems_dir, names)
    return _transcribe_local(job, stems_dir, names)


def _show(
    job: Job,
    names: list[str],
    outcomes: dict[str, Outcome],
    stem: str | None,
    phase: str,
    percent: int | None = None,
) -> None:
    """Say where a run is, for the dialog that watches it."""
    job.transcription_progress = {
        "stems": list(names),
        "stem": stem,
        "phase": phase,
        "percent": percent,
        "done": len(outcomes),
        # Which stems of this run already have their result.
        "finished": list(outcomes),
        "total": len(names),
    }
    _set(job)


def _record(job: Job, names: list[str], outcomes: dict[str, Outcome], stem: str) -> None:
    """Put a stem's outcome in the song's state as it happens, so the state
    carries each result while the rest are still being transcribed."""
    job.transcription_stems = {**(job.transcription_stems or {}), stem: outcomes[stem]}
    left = len(names) - len(outcomes)
    stage = (
        f"Transcribing stems ({len(outcomes)} of {len(names)})..."
        if left > 0
        else "Transcribing stems..."
    )
    _set(job, stage=stage)
    # The stem that just finished is no longer the current one.
    _show(job, names, outcomes, None, "starting" if left > 0 else "finishing")


def _cheapest_first(names: list[str]) -> list[str]:
    """``names`` in the order a local run takes them: by transcriber, the
    quick ones first, so their notes are stored before the slow model is
    asked for anything."""

    def cost(name: str) -> int:
        route = TRANSCRIBE_ROUTES.get(name)
        return TRANSCRIBERS.index(route) if route in TRANSCRIBERS else len(TRANSCRIBERS)

    return sorted(names, key=cost)


def _transcribe_remote(job: Job, stems_dir: Path, names: list[str]) -> dict[str, Outcome]:
    """Have a transcription server transcribe ``names``, one request each.

    Only a stem's audio, its name and the transcriber it is routed to leave
    this computer (notes_remote.Link.send). The server is asked what it is
    before any audio is sent, so a wrong token, a busy server or another
    protocol version costs no upload."""
    remote = transcribe_remote()
    outcomes: dict[str, Outcome] = {}
    if remote is None:
        raise TranscriptionError(
            "no transcription server is set up", code=REMOTE_UNREACHABLE, device=REMOTE
        )
    url, token = remote

    def ended(code: str, message: str) -> TranscriptionError:
        # A cancel closes the connection, which reads as a lost link. The
        # flag says which it was.
        if job.cancel_requested:
            code, message = CANCELLED, "transcription cancelled"
        return TranscriptionError(
            f"transcription failed: {message}", code=code, outcomes=outcomes, device=REMOTE
        )

    _show(job, names, outcomes, None, "starting")
    try:
        try:
            info = notes_remote.health(url, token)
        except notes_remote.LinkError as exc:
            raise ended(exc.code, str(exc)) from None
        if info["busy"]:
            raise ended(REMOTE_BUSY, "the server is transcribing something else")
        logger.info(
            "[%s] transcribing on a server (version %s, %s)",
            job.id,
            info["version"],
            info["device"],
        )

        for stem in _cheapest_first(names):
            if job.cancel_requested:
                raise ended(CANCELLED, "transcription cancelled")
            route = TRANSCRIBE_ROUTES.get(stem)
            failed: str | None = None
            result: dict | None = None
            link = notes_remote.Link(url, token, timeout=TIMEOUT_TRANSCRIPTION)
            # Registered where a worker process would be, so POST /cancel
            # closes the connection and the server stops.
            set_proc(job.id, link)
            try:
                _show(job, names, outcomes, stem, "starting")
                link.send(stem, route, stem_path(stems_dir, stem))
                for message in link.messages():
                    if "result" in message:
                        result = notes_remote.clean_result(message["result"], route)
                        if result is None:
                            failed = WORKER_FAILED
                    elif "error" in message:
                        failed = notes_remote.stem_error_code(message["error"])
                    else:
                        step = message.get("progress")
                        if isinstance(step, dict):
                            percent = step.get("percent")
                            _show(
                                job,
                                names,
                                outcomes,
                                stem,
                                step.get("phase")
                                if step.get("phase") in _PHASES
                                else "transcribing",
                                percent
                                if isinstance(percent, int) and 0 <= percent <= 100
                                else None,
                            )
            except notes_remote.LinkError as exc:
                if not exc.stem_level or job.cancel_requested:
                    raise ended(exc.code, str(exc)) from None
                failed = exc.code
            except TranscriptionError:
                raise
            except Exception as exc:
                # Anything unforeseen still ends the run the ordinary way,
                # with the stems that finished: an exception of another kind
                # would leave here without them.
                logger.warning("[%s] the remote run failed", job.id, exc_info=True)
                raise ended(WORKER_FAILED, type(exc).__name__) from None
            finally:
                set_proc(job.id, None)
                link.close()

            if result is not None and failed is None:
                # The same file a local run writes, as each stem arrives: a
                # run that dies on the next stem keeps this one.
                write_notes(stems_dir, stem, ran_on=REMOTE, **result)
                outcomes[stem] = {
                    "status": "skipped" if result["skipped"] else "done",
                    "notes": len(result["notes"]),
                    "code": None,
                    "transcriber": result["transcriber"],
                    "ran_on": REMOTE,
                }
            else:
                logger.warning("[%s] the server could not transcribe %s: %s", job.id, stem, failed)
                outcomes[stem] = {
                    "status": "error",
                    "notes": 0,
                    "code": failed or WORKER_FAILED,
                    "transcriber": route,
                    "ran_on": REMOTE,
                }
            _record(job, names, outcomes, stem)
    finally:
        job.transcription_progress = None
    return outcomes


def _transcribe_local(job: Job, stems_dir: Path, names: list[str]) -> dict[str, Outcome]:
    """Transcribe ``names`` in a worker process on this computer."""
    device = get_demucs_device()
    env = os.environ.copy()
    # The worker arms a watchdog on this and hard-exits when we disappear, so a
    # kill that runs no cleanup cannot leave it holding the GPU (#519).
    env["STEMDECK_PARENT_PID"] = str(os.getpid())
    # Pin the child's stdio encoding to what the parent decodes with (see
    # vocal_split.py): diagnostic text is never a reason to fail a run.
    env["PYTHONIOENCODING"] = "utf-8:replace"
    # mt3-infer and huggingface-hub draw progress bars with carriage returns,
    # which would arrive as one endless line.
    env.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    env.setdefault("TQDM_DISABLE", "1")
    try:
        import certifi

        env.setdefault("SSL_CERT_FILE", certifi.where())
        env.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
    except ModuleNotFoundError:
        pass

    try:
        proc = subprocess.Popen(
            _spawn_cmd(device, stems_dir, names),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
    except OSError as exc:
        raise TranscriptionError(
            f"transcription could not start: {exc}", code=WORKER_FAILED, device=device
        ) from exc
    set_proc(job.id, proc)

    tail: list[str] = []
    outcomes: dict[str, Outcome] = {}

    def show(stem: str | None, phase: str, percent: int | None = None) -> None:
        _show(job, names, outcomes, stem, phase, percent)

    show(None, "starting")
    last_output = [time.monotonic()]
    done_evt = threading.Event()
    stalled = threading.Event()
    worker_code: list[str | None] = [None]

    def _watchdog() -> None:
        while not done_evt.wait(timeout=TRANSCRIPTION_WATCHDOG_POLL_SEC):
            if proc.poll() is not None:
                return
            if time.monotonic() - last_output[0] > TIMEOUT_TRANSCRIPTION:
                logger.warning(
                    "transcription stalled for %ss with no output, terminating job %s",
                    TIMEOUT_TRANSCRIPTION,
                    job.id,
                )
                stalled.set()
                proc.terminate()
                return

    wt = threading.Thread(target=_watchdog, daemon=True)
    wt.start()
    job_ok = False
    try:
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            last_output[0] = time.monotonic()
            line = raw_line.strip()
            if not line:
                continue
            if line == "@@DONE@@":
                job_ok = True
                break
            if line.startswith("@@STEM@@"):
                try:
                    parsed = _outcome(json.loads(line[len("@@STEM@@") :]))
                except json.JSONDecodeError:
                    parsed = None
                if parsed is not None:
                    outcomes[parsed[0]] = parsed[1]
                    _record(job, names, outcomes, parsed[0])
                continue
            if line.startswith("@@PROGRESS@@"):
                try:
                    step = json.loads(line[len("@@PROGRESS@@") :])
                except json.JSONDecodeError:
                    continue
                if isinstance(step, dict) and step.get("stem") in names:
                    percent = step.get("percent")
                    show(
                        step["stem"],
                        step.get("phase") if step.get("phase") in _PHASES else "transcribing",
                        percent if isinstance(percent, int) and 0 <= percent <= 100 else None,
                    )
                continue
            if line.startswith("@@ERROR@@"):
                msg: object = line[len("@@ERROR@@") :]
                try:
                    msg = json.loads(str(msg))
                except json.JSONDecodeError:
                    pass
                if isinstance(msg, dict):
                    code = msg.get("code")
                    worker_code[0] = code if isinstance(code, str) else None
                    msg = msg.get("message", "")
                tail.append(str(msg))
                break
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)
    finally:
        done_evt.set()
        job.transcription_progress = None
        set_proc(job.id, None)
        wt.join(timeout=2)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()

    if not job_ok:
        detail = "\n".join(tail[-15:]) if tail else "(no stderr captured)"
        logger.warning("[%s] transcription failed: %s", job.id, detail)
        last = tail[-1] if tail else "transcription failed"
        # A cancel and the watchdog both end the worker from outside, so what
        # it last wrote says nothing about why it stopped.
        if job.cancel_requested:
            code = CANCELLED
        elif stalled.is_set():
            code = TIMEOUT
        elif worker_code[0] is not None:
            code = worker_code[0]
        else:
            code = failure_code("unknown", text="\n".join(tail))
        raise TranscriptionError(
            f"transcription failed: {last}",
            code=code,
            outcomes=outcomes,
            tail=tail[-40:],
            device=device,
        )

    # A stem the worker never mentioned did not get transcribed.
    for name in names:
        outcomes.setdefault(
            name,
            {
                "status": "error",
                "notes": 0,
                "code": WORKER_FAILED,
                "transcriber": None,
                "ran_on": LOCAL,
            },
        )
    return outcomes
