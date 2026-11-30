"""The transcription server: one stem's audio in, its notes out.

Started on a second machine the user runs, so a faster GPU can do the slow
part of stem transcription while the library, the player and the files stay
where the user sits:

    python -m app.transcribe_server --host 127.0.0.1 --port 8766

Two routes, both under a bearer token (docs/transcription-server.md):

    GET  /v1/health           what this server is and can do
    POST /v1/transcriptions   multipart: stem, audio, optional transcriber

The second answers with newline-delimited JSON: ``{"progress": {...}}`` lines
while it works, then exactly one ``{"result": {...}}`` or ``{"error": {...}}``.
Closing the connection is the cancel.

What it is not: a StemDeck. It imports none of the library, the registry or
the jobs API, keeps no song and no audio, and writes nothing that outlives a
request. Each request's audio lives in a folder of its own under
``<data>/transcribe-server/`` that is removed when the request ends, however
it ends.

The transcribing itself is app/pipeline/notes_worker.py's serve loop in a
child process, the same decode, silence check, routing and models a local run
uses. The child stays up between requests so its models stay loaded; it is
stopped when a caller goes away mid-stem (the next request starts a fresh
one), after the idle period StemDeck already uses, and after every request
under ``--no-keep-loaded``. The parent never loads a model, so it stays free
to answer a health check while one computes.

It is for a machine and a network the user controls (a LAN, a tailnet): one
token, one transcription at a time, no accounts. It refuses to listen on
anything but this machine without a token.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import importlib.util
import ipaddress
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.core.config import (
    DATA_DIR,
    IDLE_UNLOAD_CHECK_SEC,
    IDLE_UNLOAD_MINUTES,
    TRANSCRIBE_ROUTES,
    TRANSCRIBERS,
)
from app.core.remote_protocol import (
    DEFAULT_PORT,
    HEALTH_PATH,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    TOKEN_MIN_CHARS,
    TRANSCRIPTIONS_PATH,
    token_ok,
)
from app.core.transcription_outcome import CODES, WORKER_FAILED

logger = logging.getLogger("stemdeck.transcribe_server")

TOKEN_ENV = "STEMDECK_TRANSCRIBE_SERVER_TOKEN"
WORK_DIR = DATA_DIR / "transcribe-server"
# The largest upload taken. An hour of stereo 16-bit WAV at 44.1 kHz is about
# 635 MB, and an hour is the longest song StemDeck accepts.
MAX_AUDIO_BYTES = 1024 * 1024 * 1024
# How the audio is kept for the worker. ffmpeg reads the content, not the
# name, so this is only what the temp file is called.
_AUDIO_EXTS = frozenset((".wav", ".mp3"))
_COPY_CHUNK = 1024 * 1024
# How often a streaming response looks for a caller that went away while
# nothing was being sent. A stop lands at most this late.
_DISCONNECT_POLL_SEC = 1.0
# The package each transcriber needs, for the health check's "can run" list.
_PACKAGES = {
    "crepe": "torchcrepe",
    "piano": "piano_transcription_inference",
    "mt3": "mt3_infer",
}

# Refusals that are not a transcription's own reason code. The client turns
# the HTTP status into its own words (app/pipeline/notes.py).
UNAUTHORIZED = "unauthorized"
INCOMPATIBLE = "incompatible"
BUSY = "busy"
UNKNOWN_STEM = "unknown_stem"
UNKNOWN_TRANSCRIBER = "unknown_transcriber"
BAD_REQUEST = "bad_request"
TOO_LARGE = "too_large"


def _spawn_cmd(device: str, work_dir: Path) -> list[str]:
    # The child is started for the server's working folder and reads audio
    # from nowhere else.
    return [sys.executable, "-m", "app.pipeline.notes_worker", "--serve", device, str(work_dir)]


def app_version() -> str:
    try:
        from app._version import __version__

        return str(__version__)
    except Exception:
        return "unknown"


def is_loopback(host: str) -> bool:
    """Whether ``host`` is only this machine. A name other than localhost is
    not looked up: it is taken as a network address."""
    name = host.strip().strip("[]").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def start_refusal(host: str, token: str) -> str | None:
    """Why the server must not start with this host and token, or None.

    Open to the network without a token it would transcribe for anyone who
    found the port, so that is refused outright. A token too short to be one
    is refused everywhere: it reads as protection and is not."""
    suggestion = "sd-" + secrets.token_urlsafe(24)
    if token and not token_ok(token):
        return (
            f"{TOKEN_ENV} must be {TOKEN_MIN_CHARS} or more printable characters with no "
            f"spaces. One you could use:\n  export {TOKEN_ENV}={suggestion}"
        )
    if not token and not is_loopback(host):
        return (
            f"An access token is required to listen on {host}: anyone who can reach this "
            f"port could otherwise send it audio. Set one and start again:\n"
            f"  export {TOKEN_ENV}={suggestion}"
        )
    return None


def available_transcribers() -> list[str]:
    """The transcribers whose package is installed here, found without
    importing any of them."""
    found = []
    for name in TRANSCRIBERS:
        try:
            if importlib.util.find_spec(_PACKAGES.get(name, name)) is not None:
                found.append(name)
        except (ImportError, ValueError):
            continue
    return found


def _refusal(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


class Worker:
    """The persistent child that transcribes, and the one slot it serves.

    Everything here is called from one request at a time, the holder of
    ``slot``, except ``stop`` (also the idle timer and shutdown) and
    ``alive``. ``_lock`` covers the handle itself for those."""

    def __init__(
        self,
        device: str,
        work_dir: Path,
        *,
        keep_loaded: bool = True,
        spawn_cmd: Callable[[str, Path], list[str]] = _spawn_cmd,
    ) -> None:
        self.device = device
        self.work_dir = work_dir
        self.keep_loaded = keep_loaded
        self._spawn_cmd = spawn_cmd
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        # Held for the whole of one transcription. A second caller finds it
        # taken and is told so at once.
        self.slot = threading.Lock()
        self.last_used = time.monotonic()

    def alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _ensure(self) -> subprocess.Popen:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            env = os.environ.copy()
            # The child exits when this process disappears, so a killed
            # server never leaves a model on the GPU (app/core/process.py).
            env["STEMDECK_PARENT_PID"] = str(os.getpid())
            env["PYTHONIOENCODING"] = "utf-8:replace"
            # Progress bars drawn with carriage returns would arrive as one
            # endless line.
            env.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
            env.setdefault("TQDM_DISABLE", "1")
            try:
                import certifi

                env.setdefault("SSL_CERT_FILE", certifi.where())
                env.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
            except ModuleNotFoundError:
                pass
            self._proc = subprocess.Popen(
                self._spawn_cmd(self.device, self.work_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            return self._proc

    def stop(self, only: subprocess.Popen | None = None) -> None:
        """End the child now, with whatever it was doing. Safe when there is
        none. Killed, not asked: it is in the middle of a model call that will
        not look at a signal handler for a long time.

        With ``only``, end that process and forget it only if it is still the
        current one. A request whose child was already stopped under it must
        not take down the child the next request has since started."""
        with self._lock:
            if only is None:
                proc, self._proc = self._proc, None
            else:
                proc = only
                if self._proc is only:
                    self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # The pipes are left to the reader: closing one under a thread that is
        # still reading it is an error there, and it ends at EOF by itself.

    def transcribe(
        self,
        audio: Path,
        stem: str,
        transcriber: str | None,
        emit: Callable[[dict], None],
    ) -> None:
        """Send one request to the child and pass on what it says, ending
        with exactly one result or error. Blocking: run in a thread."""
        tail: list[str] = []
        proc: subprocess.Popen | None = None
        try:
            proc = self._ensure()
            assert proc.stdin is not None and proc.stderr is not None
            proc.stdin.write(
                json.dumps({"audio": str(audio), "stem": stem, "transcriber": transcriber}) + "\n"
            )
            proc.stdin.flush()
            for raw in proc.stderr:
                line = raw.strip()
                if not line or line == "@@READY@@":
                    continue
                if line.startswith("@@PROGRESS@@"):
                    try:
                        step = json.loads(line[len("@@PROGRESS@@") :])
                    except json.JSONDecodeError:
                        continue
                    if isinstance(step, dict):
                        emit(
                            {
                                "progress": {
                                    "phase": step.get("phase"),
                                    "percent": step.get("percent"),
                                }
                            }
                        )
                    continue
                if line.startswith("@@RESULT@@"):
                    emit(_final(line[len("@@RESULT@@") :]))
                    return
                # What the worker says about its work: which model it loads,
                # why a stem could not be read. For whoever runs the server,
                # in its own log. None of it is sent to the caller.
                logger.info("worker: %s", line)
                tail.append(line)
                if len(tail) > 40:
                    tail.pop(0)
        except (OSError, ValueError) as exc:
            # The child could not start, or its pipe closed under the write.
            tail.append(str(exc))
        # The child ended without a result: it crashed, or it was stopped
        # because the caller went away (then nobody reads this).
        logger.warning("the transcription worker ended without a result: %s", " | ".join(tail[-5:]))
        if proc is not None:
            self.stop(only=proc)
        emit(_error(WORKER_FAILED, "the transcription worker stopped before it finished"))


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _final(payload: str) -> dict:
    """The child's result line as the response's last line. Only fixed words
    leave: nothing the child wrote about a failure is passed on."""
    try:
        result = json.loads(payload)
    except json.JSONDecodeError:
        result = None
    if not isinstance(result, dict):
        return _error(WORKER_FAILED, "the transcription worker gave no usable result")
    if result.get("status") == "error":
        code = result.get("code")
        code = code if code in CODES else WORKER_FAILED
        return _error(code, "this stem could not be transcribed")
    return {
        "result": {
            "transcriber": result.get("transcriber"),
            "model": result.get("model"),
            "duration": result.get("duration"),
            "notes": result.get("notes") if isinstance(result.get("notes"), list) else [],
            "skipped": "silent" if result.get("skipped") else None,
        }
    }


class _Stream(StreamingResponse):
    """A streamed answer that runs ``on_close`` once the response is over,
    however it ended: sent whole, cancelled because the caller left, or never
    started at all. A ``finally`` inside the body's generator is not enough
    for the last of those, since a generator that was never started has no
    ``finally`` to run."""

    def __init__(self, *args, on_close: Callable[[], None], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()


def create_app(
    *,
    token: str = "",
    device: str = "cpu",
    keep_loaded: bool = True,
    work_dir: Path | None = None,
    spawn_cmd: Callable[[str, Path], list[str]] = _spawn_cmd,
    idle_minutes: float | None = None,
    idle_check_sec: float = IDLE_UNLOAD_CHECK_SEC,
) -> FastAPI:
    """The server as an ASGI app. Everything a test wants to stand in for (the
    child, the folder, the idle period) is an argument."""
    work = WORK_DIR if work_dir is None else work_dir
    worker = Worker(device, work, keep_loaded=keep_loaded, spawn_cmd=spawn_cmd)
    idle_after = IDLE_UNLOAD_MINUTES if idle_minutes is None else idle_minutes

    def clear_work_dir() -> None:
        # Nothing of a request may outlive it. What a crash left behind goes
        # here, at the next start and at shutdown.
        shutil.rmtree(work, ignore_errors=True)

    async def idle_unload() -> None:
        while True:
            await asyncio.sleep(idle_check_sec)
            if idle_after <= 0 or not worker.alive():
                continue
            if time.monotonic() - worker.last_used < idle_after * 60:
                continue
            # Only with nobody in the slot: an unload under a request would
            # cost that caller its stem.
            if worker.slot.acquire(blocking=False):
                try:
                    logger.info("idle for %d min: unloading the transcription models", idle_after)
                    await asyncio.to_thread(worker.stop)
                finally:
                    worker.slot.release()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        clear_work_dir()
        timer = asyncio.create_task(idle_unload())
        try:
            yield
        finally:
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer
            await asyncio.to_thread(worker.stop)
            clear_work_dir()

    app = FastAPI(
        title="StemDeck transcription server",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.worker = worker
    app.state.work_dir = work

    def refuse_caller(request: Request) -> JSONResponse | None:
        """The refusal for a caller that may not use this server, or None."""
        if not token:
            # Loopback only, by start_refusal. A web page is the one caller
            # that can reach loopback uninvited, and it always says where it
            # came from; nothing that is meant to call this does.
            if request.headers.get("origin") is not None:
                return _refusal(403, UNAUTHORIZED, "this server does not answer web pages")
            return None
        sent = request.headers.get("authorization", "")
        scheme, _, given = sent.partition(" ")
        # Compared in constant time, and never echoed or logged.
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode("utf-8", "replace"), token.encode("utf-8")
        ):
            return _refusal(401, UNAUTHORIZED, "the access token is missing or wrong")
        return None

    @app.get(HEALTH_PATH)
    def health(request: Request) -> Response:
        refused = refuse_caller(request)
        if refused is not None:
            return refused
        return JSONResponse(
            {
                "protocol": PROTOCOL_VERSION,
                "version": app_version(),
                "device": worker.device,
                "transcribers": available_transcribers(),
                "routes": dict(TRANSCRIBE_ROUTES),
                "busy": worker.slot.locked(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post(TRANSCRIPTIONS_PATH)
    async def transcribe(request: Request) -> Response:
        # Everything that can refuse a caller is checked before a byte of the
        # upload is read: a caller without the token costs this server nothing.
        refused = refuse_caller(request)
        if refused is not None:
            return refused
        if request.headers.get(PROTOCOL_HEADER.lower(), "").strip() != str(PROTOCOL_VERSION):
            return _refusal(
                426,
                INCOMPATIBLE,
                f"this server speaks protocol {PROTOCOL_VERSION}; "
                "StemDeck and its transcription server need to be the same version",
            )
        if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
            return _refusal(400, BAD_REQUEST, "the request must be a form holding the audio")
        try:
            length = int(request.headers.get("content-length", ""))
        except ValueError:
            return _refusal(411, BAD_REQUEST, "the request must say how long it is")
        if length > MAX_AUDIO_BYTES:
            return _refusal(413, TOO_LARGE, "the audio is larger than this server takes")
        if not worker.slot.acquire(blocking=False):
            return _refusal(409, BUSY, "this server is transcribing something else")

        folder = work / uuid.uuid4().hex
        # What the clean-up needs to know, set as the request goes.
        state = {"streaming": False, "finished": False, "cleaned": False}

        def clean_up() -> None:
            """Give back the slot and remove the request's folder. Once, and
            without awaiting: it also runs under a cancelled response."""
            if state["cleaned"]:
                return
            state["cleaned"] = True
            # A caller that left mid-stem is the cancel: the child is stopped
            # with its model, and the next request starts a fresh one.
            if (state["streaming"] and not state["finished"]) or not worker.keep_loaded:
                worker.stop()
            shutil.rmtree(folder, ignore_errors=True)
            worker.last_used = time.monotonic()
            worker.slot.release()

        try:
            try:
                form = await request.form(max_files=1, max_fields=4)
            except Exception:
                # Not multipart, cut short, or the caller left during the upload.
                return _refusal(400, BAD_REQUEST, "the request could not be read")
            try:
                stem = form.get("stem")
                asked = form.get("transcriber") or None
                upload = form.get("audio")
                if not isinstance(stem, str) or stem not in TRANSCRIBE_ROUTES:
                    return _refusal(
                        422, UNKNOWN_STEM, "that stem name is not one this server transcribes"
                    )
                if asked is not None and (not isinstance(asked, str) or asked not in TRANSCRIBERS):
                    return _refusal(
                        422, UNKNOWN_TRANSCRIBER, "that transcriber is not one this server has"
                    )
                if upload is None or isinstance(upload, str):
                    return _refusal(400, BAD_REQUEST, "the request holds no audio")
                ext = Path(upload.filename or "").suffix.lower()
                audio = folder / f"stem{ext if ext in _AUDIO_EXTS else '.wav'}"
                folder.mkdir(parents=True, exist_ok=True)
                with audio.open("wb") as out:
                    while chunk := await upload.read(_COPY_CHUNK):
                        out.write(chunk)
            finally:
                await form.close()

            loop = asyncio.get_running_loop()
            lines: asyncio.Queue[dict | None] = asyncio.Queue()

            def emit(item: dict | None) -> None:
                with contextlib.suppress(RuntimeError):  # the loop closed under us
                    loop.call_soon_threadsafe(lines.put_nowait, item)

            def work_it() -> None:
                try:
                    worker.transcribe(audio, stem, asked, emit)
                except Exception:
                    logger.exception("transcription request failed")
                    emit(_error(WORKER_FAILED, "this stem could not be transcribed"))
                finally:
                    # The child's work on this request is over, whether or not
                    # the caller is still there to read the answer. Marked
                    # here, not when the last line is sent: a caller that
                    # hangs up the moment it has its result must not cost the
                    # next stem a model that is loaded and idle.
                    state["finished"] = True
                    emit(None)

            async def stream() -> AsyncIterator[bytes]:
                threading.Thread(target=work_it, name="transcribe", daemon=True).start()
                while True:
                    try:
                        item = await asyncio.wait_for(lines.get(), _DISCONNECT_POLL_SEC)
                    except TimeoutError:
                        # Nothing to send, so nothing would notice a caller
                        # that left. Ask.
                        if await request.is_disconnected():
                            return
                        continue
                    if item is None:
                        return
                    yield (json.dumps(item) + "\n").encode("utf-8")

            state["streaming"] = True
            return _Stream(
                stream(),
                media_type="application/x-ndjson",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                on_close=clean_up,
            )
        finally:
            if not state["streaming"]:
                clean_up()

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.transcribe_server",
        description="Transcribe stems for a StemDeck on another machine.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port to listen on")
    parser.add_argument(
        "--device",
        choices=("auto", "cuda", "mps", "cpu"),
        default="auto",
        help="what to compute on (default: the best this machine has)",
    )
    parser.add_argument(
        "--no-keep-loaded",
        action="store_true",
        help="give the models' memory back after every stem, at the cost of a reload",
    )
    args = parser.parse_args(argv)

    token = os.environ.get(TOKEN_ENV, "").strip()
    refusal = start_refusal(args.host, token)
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 2

    device = args.device
    if device == "auto":
        from app.core.config import detect_torch_device

        device = detect_torch_device()

    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not token:
        print(
            f"No {TOKEN_ENV} set: answering this machine only, without a token.",
            file=sys.stderr,
        )
    print(
        f"StemDeck transcription server {app_version()} on http://{args.host}:{args.port} "
        f"({device})",
        file=sys.stderr,
    )
    uvicorn.run(
        create_app(token=token, device=device, keep_loaded=not args.no_keep_loaded),
        host=args.host,
        port=args.port,
        log_level="info",
        # Bounded, so Ctrl-C does not wait on a caller that holds a stream open.
        timeout_graceful_shutdown=2,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
