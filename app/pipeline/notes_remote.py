"""The wire to a transcription server: one health check, one stem at a time.

The client half of app/transcribe_server.py's protocol, and nothing else. It
knows HTTP and the shape of an answer; what a run does with the answers is
app/pipeline/notes.py's.

Deliberately plain: the standard library's http.client, one connection per
request, closed afterwards. That is what keeps three promises cheap to hold.
It follows no redirect (http.client never does, and a 3xx is treated as a
failure), so a mistyped address cannot bounce a stem's audio somewhere else.
It sends no cookie and nothing about the song: the body is the stem's audio,
its name and the transcriber it is routed to, and the headers are the token
and the protocol version. And closing the socket is the cancel, which the
server notices as a caller that went away.

Every failure leaves as a LinkError carrying one of
app.core.transcription_outcome's codes. Its text is fixed words: nothing a
server sent is repeated in it, and the token is in no message and no log.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import socket
import ssl
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

from app.core.remote_protocol import (
    HEALTH_PATH,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    TRANSCRIPTIONS_PATH,
)
from app.core.transcription_outcome import (
    CODES,
    REMOTE_BUSY,
    REMOTE_CODES,
    REMOTE_INCOMPATIBLE,
    REMOTE_LOST,
    REMOTE_UNAUTHORIZED,
    REMOTE_UNREACHABLE,
    TIMEOUT,
    WORKER_FAILED,
)

# How long a connection may take to open, and a health check to answer.
CONNECT_TIMEOUT_SEC = 10
# The most that is read of a health answer, and of one line of a stream. A
# stem's notes are a few hundred kilobytes; anything near these is not a
# transcription server talking.
_HEALTH_MAX_BYTES = 64 * 1024
_LINE_MAX_BYTES = 32 * 1024 * 1024
_UPLOAD_CHUNK = 256 * 1024
# What is kept of a result. A dense stem has a few thousand notes.
_NOTES_MAX = 200_000
_TEXT_MAX = 128


class LinkError(Exception):
    """The link to the server failed, for the reason in ``code``.

    ``stem_level`` is true when the server answered and refused or failed this
    one stem (the run goes on to the next), false when the link itself is at
    fault (the run ends)."""

    def __init__(self, code: str, message: str, *, stem_level: bool = False) -> None:
        super().__init__(message)
        self.code = code if code in CODES else WORKER_FAILED
        self.stem_level = stem_level


def _context() -> ssl.SSLContext:
    """Certificates are verified, always. certifi where it is installed, as
    the other lookups do, because a packaged Python has no system store."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ModuleNotFoundError:
        return ssl.create_default_context()


def _open(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    """A connection to ``url``'s host and the path its routes hang under."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LinkError(REMOTE_UNREACHABLE, "the server's address is not an http address")
    if parts.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            parts.hostname, parts.port, timeout=timeout, context=_context()
        )
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    return conn, parts.path.rstrip("/")


def _headers(token: str) -> dict[str, str]:
    headers = {
        PROTOCOL_HEADER: str(PROTOCOL_VERSION),
        "Accept": "application/json",
        "User-Agent": "StemDeck",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _refusal(status: int) -> LinkError | None:
    """What a status other than 200 means, or None for 200."""
    if status == 200:
        return None
    if status in (401, 403):
        return LinkError(REMOTE_UNAUTHORIZED, "the server refused the access token")
    if status == 409:
        return LinkError(REMOTE_BUSY, "the server is transcribing something else")
    if status == 426:
        return LinkError(REMOTE_INCOMPATIBLE, "the server speaks another protocol version")
    if status in (400, 411, 413, 422):
        # It read the request and will not take this stem. The next may be fine.
        return LinkError(WORKER_FAILED, "the server would not take this stem", stem_level=True)
    # A redirect, a proxy's error page, a server that is something else.
    return LinkError(REMOTE_UNREACHABLE, f"the server answered {status}")


def _short_text(value: object) -> str | None:
    """A short printable string from a server's answer, or None. What a
    server says about itself is shown to the user, so it is bounded here."""
    if not isinstance(value, str):
        return None
    text = "".join(c for c in value if c.isprintable())[:_TEXT_MAX].strip()
    return text or None


def health(url: str, token: str, timeout: float = CONNECT_TIMEOUT_SEC) -> dict:
    """Ask the server what it is: ``{protocol, version, device, transcribers,
    busy}``. Raises LinkError when it cannot be reached, refuses the token,
    is not a transcription server, or speaks another protocol version."""
    try:
        conn, base = _open(url, timeout)
        try:
            conn.request("GET", base + HEALTH_PATH, headers=_headers(token))
            response = conn.getresponse()
            refusal = _refusal(response.status)
            if refusal is not None:
                # A health check is never about one stem.
                refusal.stem_level = False
                if refusal.code == WORKER_FAILED:
                    refusal.code = REMOTE_UNREACHABLE
                raise refusal
            raw = response.read(_HEALTH_MAX_BYTES + 1)
        finally:
            conn.close()
    except LinkError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise LinkError(REMOTE_UNREACHABLE, f"no answer: {type(exc).__name__}") from None
    try:
        body = json.loads(raw) if len(raw) <= _HEALTH_MAX_BYTES else None
    except ValueError:
        body = None
    if not isinstance(body, dict) or isinstance(body.get("protocol"), bool):
        # Something answered, and it is not a transcription server.
        raise LinkError(REMOTE_UNREACHABLE, "the address is not a transcription server")
    if not isinstance(body.get("protocol"), int):
        raise LinkError(REMOTE_UNREACHABLE, "the address is not a transcription server")
    if body["protocol"] != PROTOCOL_VERSION:
        raise LinkError(REMOTE_INCOMPATIBLE, "the server speaks another protocol version")
    transcribers = body.get("transcribers")
    return {
        "protocol": body["protocol"],
        "version": _short_text(body.get("version")),
        "device": _short_text(body.get("device")),
        "transcribers": [t for t in (_short_text(x) for x in transcribers[:16]) if t is not None]
        if isinstance(transcribers, list)
        else [],
        "busy": body.get("busy") is True,
    }


def clean_notes(notes: object, duration: float | None) -> list[dict]:
    """A server's notes as StemDeck stores them: the rules of
    notes_adapters._clean, applied to something that came over a network.
    Whatever is not a note is dropped, never raised on."""
    out: list[dict] = []
    if not isinstance(notes, list):
        return out
    for note in notes[:_NOTES_MAX]:
        if not isinstance(note, dict):
            continue
        try:
            start, end = float(note["start"]), float(note["end"])
            pitch = int(note["pitch"])
            velocity = int(note.get("velocity", 80))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        if duration is not None:
            start, end = min(start, duration), min(end, duration)
        if end <= start or start < 0 or not 0 <= pitch <= 127:
            continue
        out.append(
            {
                "start": round(start, 4),
                "end": round(end, 4),
                "pitch": pitch,
                "velocity": max(1, min(127, velocity)),
            }
        )
    out.sort(key=lambda n: (n["start"], n["pitch"]))
    return out


def clean_result(result: object, route: str | None) -> dict | None:
    """A server's result line as what write_notes takes, or None when it is
    not a result. ``route`` is the transcriber this stem was sent for, used
    when the server does not name one."""
    if not isinstance(result, dict):
        return None
    duration = result.get("duration")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return None
    duration = float(duration)
    if not math.isfinite(duration) or duration < 0:
        return None
    skipped = "silent" if result.get("skipped") else None
    return {
        "transcriber": _short_text(result.get("transcriber")) or route or "unknown",
        "model": _short_text(result.get("model")) or "unknown",
        "duration": duration,
        "notes": [] if skipped else clean_notes(result.get("notes"), duration),
        "skipped": skipped,
    }


class Link:
    """One stem's request: open it, read what comes back, close it.

    ``timeout`` is how long the server may send nothing before the link is
    given up as stalled. Every line that arrives starts the wait again, which
    is what a progress line is for.

    Shaped so the registry can hold it where it holds a worker process: a
    cancel calls ``poll()`` and ``terminate()`` on whatever a run registered,
    and for this run that closes the connection, which is how the server is
    told to stop."""

    def __init__(self, url: str, token: str, *, timeout: float) -> None:
        self._url = url
        self._token = token
        self._timeout = timeout
        self._conn: http.client.HTTPConnection | None = None
        self._response: http.client.HTTPResponse | None = None
        self._closed = False

    # -- what a cancel calls ------------------------------------------------

    def poll(self) -> int | None:
        return 0 if self._closed else None

    def terminate(self) -> None:
        """End the connection from any thread. A read or a send blocked on it
        ends at once, and the server sees its caller gone.

        Only the socket is shut here. The connection object belongs to the
        thread that is reading it: closing it from another one pulls the
        response out from under that read, which then fails in http.client
        with an error that says nothing. ``close`` does the rest."""
        self._closed = True
        conn = self._conn
        sock = conn.sock if conn is not None else None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    kill = terminate

    def close(self) -> None:
        """Finish with the connection. For the thread that used it."""
        self.terminate()
        conn, self._conn, self._response = self._conn, None, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    # -- the request --------------------------------------------------------

    def send(self, stem: str, transcriber: str | None, audio: Path) -> None:
        """Send one stem and read the answer's status. Returns when the
        server has started answering; raises LinkError when it refuses."""
        boundary = uuid.uuid4().hex
        fields = [("stem", stem)]
        if transcriber:
            fields.append(("transcriber", transcriber))
        head = b"".join(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode()
            for name, value in fields
        )
        # The file's own name stays here: a song's stems are all called
        # "bass.mp3", but nothing of the library goes in a request.
        ext = audio.suffix.lower() if audio.suffix.lower() in (".wav", ".mp3") else ".wav"
        head += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="audio"; filename="stem{ext}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        try:
            size = audio.stat().st_size
            source = audio.open("rb")
        except OSError as exc:
            raise LinkError(
                WORKER_FAILED, f"the stem could not be read: {type(exc).__name__}", stem_level=True
            ) from None
        try:
            with source:
                self._conn, base = _open(self._url, CONNECT_TIMEOUT_SEC)
                self._conn.connect()
                if self._closed:  # cancelled while it connected
                    raise OSError("closed")
                # From here on the only clock is the stall limit.
                self._conn.sock.settimeout(self._timeout)
                self._conn.putrequest("POST", base + TRANSCRIPTIONS_PATH)
                for name, value in _headers(self._token).items():
                    self._conn.putheader(name, value)
                self._conn.putheader("Accept", "application/x-ndjson")
                self._conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                self._conn.putheader("Content-Length", str(len(head) + size + len(tail)))
                self._conn.endheaders()
                self._conn.send(head)
                while chunk := source.read(_UPLOAD_CHUNK):
                    self._conn.send(chunk)
                self._conn.send(tail)
                self._response = self._conn.getresponse()
        except LinkError:
            raise
        except TimeoutError:
            raise LinkError(TIMEOUT, "the server stopped answering") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise LinkError(REMOTE_LOST, f"the link failed: {type(exc).__name__}") from None
        refusal = _refusal(self._response.status)
        if refusal is not None:
            if refusal.code == REMOTE_UNREACHABLE:
                # The health check was answered a moment ago, so this is the
                # link going wrong during the run.
                refusal.code = REMOTE_LOST
            raise refusal

    def messages(self) -> Iterator[dict]:
        """The answer's lines as they arrive, each a JSON object. Ends after
        the one that holds ``result`` or ``error``; raises LinkError when the
        stream ends without one, stalls, or stops making sense."""
        response = self._response
        if response is None:
            raise LinkError(REMOTE_LOST, "nothing was sent")
        while True:
            try:
                raw = response.readline(_LINE_MAX_BYTES + 1)
            except TimeoutError:
                raise LinkError(TIMEOUT, "the server stopped answering") from None
            except (OSError, http.client.HTTPException, ValueError, AttributeError) as exc:
                # A socket shut under a chunked read does not always surface
                # as an OSError: http.client reads an empty chunk size as a
                # ValueError. Whatever its name, the link is gone.
                raise LinkError(REMOTE_LOST, f"the link failed: {type(exc).__name__}") from None
            if not raw:
                raise LinkError(REMOTE_LOST, "the answer ended before its result")
            if len(raw) > _LINE_MAX_BYTES:
                raise LinkError(REMOTE_LOST, "the answer was not a transcription")
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                raise LinkError(REMOTE_LOST, "the answer was not a transcription") from None
            if not isinstance(message, dict):
                continue
            yield message
            if "result" in message or "error" in message:
                return


def stem_error_code(error: object) -> str:
    """The reason a server gave for failing one stem, as a code this app
    knows. A link code never comes from a server, and an unknown one never
    leaves."""
    code = error.get("code") if isinstance(error, dict) else None
    return code if code in CODES and code not in REMOTE_CODES else WORKER_FAILED
