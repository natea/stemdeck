"""Shared by the remote transcription tests: a transcription server on a real
loopback port, and the stand-ins for its child process.

Not a test module. A real port is what lets a test close a connection half way
through an answer and see what the server does about it, which the in-process
test client cannot do.
"""

from __future__ import annotations

import contextlib
import json
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn

from app import transcribe_server

TOKEN = "sd-test-token-0123456789"

# A child that answers by stem name, with no model anywhere:
#   bass    two progress lines, then two notes
#   piano   skipped as silent
#   drums   an out-of-memory failure
#   guitar  one progress line, then nothing for a minute (a slow model)
# It appends a line to the file named by argv[1] when it starts, so a test can
# count how many children there were and find their process ids, and the name
# of every stem it is sent to that file with ".stems" after it.
STUB_CHILD = """
import json, os, sys, time
with open(sys.argv[1], "a") as f:
    f.write(str(os.getpid()) + "\\n")
def say(tag, obj):
    sys.stderr.write(tag + json.dumps(obj) + "\\n"); sys.stderr.flush()
sys.stderr.write("@@READY@@\\n"); sys.stderr.flush()
for line in sys.stdin:
    req = json.loads(line)
    stem = req["stem"]
    assert os.path.isfile(req["audio"]), req["audio"]
    with open(sys.argv[1] + ".stems", "a") as f:
        f.write(stem + "\\n")
    base = {"stem": stem, "status": "done", "code": None, "transcriber": req["transcriber"] or "crepe",
            "model": "stub", "duration": 2.0, "notes": [], "skipped": None}
    if stem == "piano":
        say("@@RESULT@@", {**base, "status": "skipped", "skipped": "silent"})
        continue
    if stem == "drums":
        say("@@RESULT@@", {**base, "status": "error", "code": "out_of_memory"})
        continue
    say("@@PROGRESS@@", {"stem": stem, "phase": "loading", "percent": None})
    if stem == "guitar":
        time.sleep(60)
    say("@@PROGRESS@@", {"stem": stem, "phase": "transcribing", "percent": None})
    sys.stderr.write("a line of chatter the caller never sees\\n")
    say("@@RESULT@@", {**base, "notes": [
        {"start": 0.0, "end": 0.5, "pitch": 40, "velocity": 80},
        {"start": 0.5, "end": 1.0, "pitch": 43, "velocity": 70}]})
"""

# The real serve loop with fake transcribers: every part of the worker but the
# models. A stem's audio is "silent" when its file is empty.
FAKE_MODELS_CHILD = """
import os, sys, time
import numpy as np
from app.pipeline import notes_worker as worker

with open(sys.argv[1], "a") as f:
    f.write(str(os.getpid()) + "\\n")

class Fake:
    sample_rate = 16000
    def __init__(self, name):
        self.name, self.model = name, "fake-" + name
    def load(self, device):
        sys.stderr.write("LOADED " + self.name + "\\n"); sys.stderr.flush()
    def transcribe(self, audio, stem):
        if stem == "guitar" and os.environ.get("STEMDECK_TEST_SLOW_GUITAR"):
            time.sleep(60)
        return [{"start": 0.25, "end": 0.75, "pitch": 40 + len(stem), "velocity": 80},
                {"start": 1.0, "end": 1.5, "pitch": 47 + len(stem), "velocity": 70}]

def decode(path, sample_rate):
    level = 0.0 if os.path.getsize(path) == 0 else 0.3
    return np.full(sample_rate * 2, level, np.float32)

factories = {name: (lambda name=name: Fake(name)) for name in ("crepe", "piano", "mt3")}
worker.serve(sys.argv[2], sys.stdin, transcribers=factories, decode=decode)
"""

# The same, but with the worker's own decoder: ffmpeg reading the file the
# server wrote, from the folder the server works in. Only the models are fake.
REAL_DECODE_CHILD = """
import os, sys
from pathlib import Path
from app.pipeline import notes_worker as worker

with open(sys.argv[1], "a") as f:
    f.write(str(os.getpid()) + "\\n")

class Fake:
    sample_rate = 16000
    def __init__(self, name):
        self.name, self.model = name, "fake-" + name
    def load(self, device):
        pass
    def transcribe(self, audio, stem):
        return [{"start": 0.1, "end": 0.4, "pitch": 45, "velocity": 80}]

factories = {name: (lambda name=name: Fake(name)) for name in ("crepe", "piano", "mt3")}
worker.serve(sys.argv[2], sys.stdin, transcribers=factories, root=Path(sys.argv[3]))
"""


def child(code: str, marker: Path):
    """A ``spawn_cmd`` that starts ``code`` as the server's child."""

    def spawn(device: str, work_dir: Path) -> list[str]:
        return [sys.executable, "-c", code, str(marker), device, str(work_dir)]

    return spawn


def child_pids(marker: Path) -> list[int]:
    if not marker.is_file():
        return []
    return [int(line) for line in marker.read_text().split()]


def child_stems(marker: Path) -> list[str]:
    """The stems the stand-in child was sent, in order."""
    log = Path(str(marker) + ".stems")
    return log.read_text().split() if log.is_file() else []


@contextlib.contextmanager
def running(app) -> Iterator[str]:
    """Serve ``app`` on a free loopback port for the length of the block, and
    give its address."""
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the test transcription server did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def make_app(tmp_path: Path, code: str = STUB_CHILD, **kwargs):
    """A server app over a stand-in child, working in ``tmp_path``. Returns
    the app, its work folder and the file its children sign in to."""
    work = tmp_path / "transcribe-server"
    marker = tmp_path / "children.txt"
    kwargs.setdefault("token", TOKEN)
    app = transcribe_server.create_app(work_dir=work, spawn_cmd=child(code, marker), **kwargs)
    return app, work, marker


def wait_until(check, timeout: float = 10.0, what: str = "the condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError(f"{what} did not happen within {timeout}s")


# -- a server that does exactly what a test tells it -------------------------


def health_body(**fields) -> dict:
    """What a transcription server says about itself, with any field changed."""
    return {
        "protocol": 1,
        "version": "9.9.9",
        "device": "cuda",
        "transcribers": ["crepe", "piano", "mt3"],
        "routes": {},
        "busy": False,
        **fields,
    }


def result_line(pitches=(40, 43), **fields) -> dict:
    return {
        "result": {
            "transcriber": "crepe",
            "model": "scripted",
            "duration": 2.0,
            "notes": [
                {"start": 0.5 * i, "end": 0.5 * i + 0.4, "pitch": p, "velocity": 80}
                for i, p in enumerate(pitches)
            ],
            "skipped": None,
            **fields,
        }
    }


def stream(*lines: dict, then: str = "end") -> Callable:
    """A POST answer: 200, these lines, then the connection closes. With
    ``then="hang"`` it stays open and silent instead."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson")
        handler.send_header("Connection", "close")
        handler.end_headers()
        for line in lines:
            handler.wfile.write((json.dumps(line) + "\n").encode())
            handler.wfile.flush()
        if then == "hang":
            time.sleep(60)
        handler.close_connection = True

    return answer


def status(code: int, body: dict | None = None, headers: dict | None = None) -> Callable:
    """A POST or GET answer that is one status and a small JSON body."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        payload = json.dumps(body if body is not None else {}).encode()
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(payload)

    return answer


def raw(payload: bytes, content_type: str = "text/html") -> Callable:
    """A 200 that is not what a transcription server says."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    return answer


class Scripted:
    """An HTTP server whose every answer a test chose, and which keeps every
    request it was sent. ``health`` answers GET; ``posts`` answers the POSTs
    in turn, the last one again for any further."""

    def __init__(self, health: Callable | None = None, posts: list[Callable] | None = None):
        self.health = health or status(200, health_body())
        self.posts = posts if posts is not None else [stream(result_line())]
        # (method, path, headers as a lower-case dict, body)
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        script = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def _keep(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                script.requests.append((self.command, self.path, headers, body))

            def do_GET(self) -> None:
                self._keep()
                script.health(self)

            def do_POST(self) -> None:
                self._keep()
                sent = sum(1 for r in script.requests if r[0] == "POST")
                script.posts[min(sent, len(script.posts)) - 1](self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def posted(self) -> list[tuple[str, str, dict[str, str], bytes]]:
        return [r for r in self.requests if r[0] == "POST"]

    def __enter__(self) -> Scripted:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


def closed_port() -> str:
    """An address nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"
