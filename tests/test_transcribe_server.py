"""The transcription server (app/transcribe_server.py) and the worker loop it
drives (app/pipeline/notes_worker.py --serve). No model runs: the worker is
given fake transcribers, and the server a stand-in child.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import transcribe_server as server
from app.core.process import process_exists
from app.core.remote_protocol import PROTOCOL_HEADER, PROTOCOL_VERSION, TOKEN_MIN_CHARS
from app.pipeline import notes_worker as worker
from tests.ffmpeg_probe import skip_without_ffmpeg
from tests.remote_transcription import (
    FAKE_MODELS_CHILD,
    REAL_DECODE_CHILD,
    TOKEN,
    child_pids,
    make_app,
    running,
    wait_until,
)

AUTH = {"Authorization": f"Bearer {TOKEN}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
ROOT = Path(__file__).resolve().parent.parent


# -- the worker's serve loop -------------------------------------------------


class _Fake:
    sample_rate = 16000
    loaded: list[tuple[str, str]] = []

    def __init__(self, name, *, fail_stems=()):
        self.name = name
        self.model = f"fake-{name}"
        self._fail_stems = fail_stems

    def load(self, device):
        _Fake.loaded.append((self.name, device))

    def transcribe(self, audio, stem):
        if stem in self._fail_stems:
            raise RuntimeError("decoder blew up")
        return [{"start": 0.0, "end": 0.5, "pitch": 60 + len(stem), "velocity": 80}]


def _factories(**overrides):
    def make(name):
        return lambda: overrides.get(name) or _Fake(name)

    return {name: make(name) for name in ("crepe", "piano", "mt3")}


def _decode_loud(path, sample_rate):
    return np.full(sample_rate, 0.3, np.float32)


def _serve(requests, capfd, **kwargs) -> list[dict]:
    """Run the serve loop over ``requests`` in this process; its results."""
    _Fake.loaded = []
    kwargs.setdefault("transcribers", _factories())
    kwargs.setdefault("decode", _decode_loud)
    worker.serve("cpu", [json.dumps(r) for r in requests], **kwargs)
    err = capfd.readouterr().err
    return [
        json.loads(line[len("@@RESULT@@") :])
        for line in err.splitlines()
        if line.startswith("@@RESULT@@")
    ]


def test_two_requests_share_one_model_load(capfd):
    results = _serve(
        [{"audio": "/x/guitar.wav", "stem": "guitar"}, {"audio": "/x/drums.wav", "stem": "drums"}],
        capfd,
    )
    assert [r["status"] for r in results] == ["done", "done"]
    assert [r["transcriber"] for r in results] == ["mt3", "mt3"]
    assert results[0]["model"] == "fake-mt3" and results[0]["duration"] == 1.0
    assert results[0]["notes"] == [{"start": 0.0, "end": 0.5, "pitch": 66, "velocity": 80}]
    # The point of serving: the second stem of a kind costs no load.
    assert _Fake.loaded == [("mt3", "cpu")]


def test_the_serve_loop_keeps_each_kind_of_model_between_requests(capfd):
    stems = ["bass", "guitar", "bass", "piano", "guitar"]
    results = _serve([{"audio": f"/x/{s}.wav", "stem": s} for s in stems], capfd)
    assert [r["status"] for r in results] == ["done"] * 5
    assert _Fake.loaded == [("crepe", "cpu"), ("mt3", "cpu"), ("piano", "cpu")]


def test_the_serve_loop_writes_no_file(tmp_path, capfd, monkeypatch):
    # A folder of its own: conftest keeps the tests' library in tmp_path.
    folder = tmp_path / "server"
    folder.mkdir()
    monkeypatch.chdir(folder)
    audio = folder / "bass.wav"
    audio.write_bytes(b"RIFF")
    results = _serve([{"audio": str(audio), "stem": "bass"}], capfd)
    assert results[0]["status"] == "done"
    assert sorted(p.name for p in folder.rglob("*")) == ["bass.wav"]


def test_a_silent_stem_is_answered_without_loading_a_model(capfd):
    results = _serve(
        [{"audio": "/x/piano.wav", "stem": "piano"}],
        capfd,
        decode=lambda path, sample_rate: np.zeros(sample_rate, np.float32),
    )
    assert results == [
        {
            "stem": "piano",
            "status": "skipped",
            "code": None,
            "transcriber": "piano",
            "model": "fake-piano",
            "duration": 1.0,
            "notes": [],
            "skipped": "silent",
        }
    ]
    assert _Fake.loaded == []


def test_the_callers_transcriber_overrides_the_route(capfd):
    results = _serve([{"audio": "/x/piano.wav", "stem": "piano", "transcriber": "mt3"}], capfd)
    assert results[0]["transcriber"] == "mt3"
    assert _Fake.loaded == [("mt3", "cpu")]


def test_a_stem_with_no_transcriber_and_a_line_that_is_not_json_are_errors(capfd):
    _Fake.loaded = []
    worker.serve(
        "cpu",
        ["{not json", json.dumps({"audio": "/x/kazoo.wav", "stem": "kazoo"}), "[]", ""],
        transcribers=_factories(),
        decode=_decode_loud,
    )
    err = capfd.readouterr().err
    results = [
        json.loads(ln[len("@@RESULT@@") :])
        for ln in err.splitlines()
        if ln.startswith("@@RESULT@@")
    ]
    # One answer per request, the bad ones included, and the loop went on.
    assert [r["status"] for r in results] == ["error", "error", "error"]
    assert all(r["code"] == "worker_failed" and r["notes"] == [] for r in results)
    assert _Fake.loaded == []


def test_a_failed_stem_is_a_result_and_the_next_one_gets_a_fresh_model(capfd):
    made: list[_Fake] = []

    def mt3():
        made.append(_Fake("mt3", fail_stems=("guitar",)))
        return made[-1]

    results = _serve(
        [{"audio": "/x/guitar.wav", "stem": "guitar"}, {"audio": "/x/drums.wav", "stem": "drums"}],
        capfd,
        transcribers={**_factories(), "mt3": mt3},
    )
    assert results[0]["status"] == "error" and results[0]["code"] == "worker_failed"
    assert results[1]["status"] == "done"
    # The model that failed was not handed to the next stem.
    assert len(made) == 2 and _Fake.loaded == [("mt3", "cpu"), ("mt3", "cpu")]


def test_an_unreadable_stem_is_an_error_result(capfd):
    results = _serve(
        [{"audio": "/x/bass.wav", "stem": "bass"}], capfd, decode=lambda path, sample_rate: None
    )
    assert results[0]["status"] == "error" and results[0]["notes"] == []
    assert _Fake.loaded == []


def test_two_requests_through_one_real_process(tmp_path):
    """The loop over a real pipe: one process, two answers, one model load."""
    marker = tmp_path / "children.txt"
    audio = tmp_path / "stem.wav"
    audio.write_bytes(b"RIFF")
    proc = subprocess.Popen(
        [sys.executable, "-c", FAKE_MODELS_CHILD, str(marker), "cpu", str(tmp_path)],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=ROOT,
    )
    try:
        seen: list[str] = []

        def answer(stem: str) -> dict:
            proc.stdin.write(json.dumps({"audio": str(audio), "stem": stem}) + "\n")
            proc.stdin.flush()
            for line in proc.stderr:
                seen.append(line.strip())
                if line.startswith("@@RESULT@@"):
                    return json.loads(line[len("@@RESULT@@") :])
            raise AssertionError("the worker ended: " + "\n".join(seen[-10:]))

        first, second = answer("guitar"), answer("drums")
        assert proc.poll() is None  # still serving after two requests
        assert first["status"] == second["status"] == "done"
        assert first["transcriber"] == second["transcriber"] == "mt3"
        assert len(first["notes"]) == 2
        assert seen.count("LOADED mt3") == 1
        assert "@@READY@@" in seen
        # Closing stdin is how the loop is told to end.
        proc.stdin.close()
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stderr.close()
    assert len(child_pids(marker)) == 1


# -- the worker's own decoder, on audio that is in no library -----------------


def _wav(path: Path, seconds: float = 1.0, level: float = 0.3, rate: int = 16000) -> Path:
    """A real WAV file: a 220 Hz tone, or silence with ``level=0``."""
    import wave

    t = np.arange(int(seconds * rate)) / rate
    samples = (np.sin(2 * np.pi * 220 * t) * level * 32767).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return path


def test_the_serve_loop_decodes_audio_from_the_folder_it_was_started_for(tmp_path, capfd):
    """The audio a server is sent never enters a library, so the worker's
    decoder is told which folder to read from instead. Found on the first real
    run: every stem came back unreadable, because the decoder only read files
    under the library folder."""
    skip_without_ffmpeg()
    work = tmp_path / "transcribe-server"
    loud = _wav(work / "abc" / "stem.wav", seconds=1.5)
    quiet = _wav(work / "def" / "stem.wav", level=0.0)
    _Fake.loaded = []
    worker.serve(
        "cpu",
        [
            json.dumps({"audio": str(loud), "stem": "bass"}),
            json.dumps({"audio": str(quiet), "stem": "bass"}),
        ],
        transcribers=_factories(),
        root=work,
    )
    err = capfd.readouterr().err
    results = [
        json.loads(ln[len("@@RESULT@@") :])
        for ln in err.splitlines()
        if ln.startswith("@@RESULT@@")
    ]
    assert results[0]["status"] == "done" and results[0]["duration"] == 1.5
    assert results[1]["status"] == "skipped" and results[1]["skipped"] == "silent"


def test_the_serve_loop_reads_nothing_outside_its_folder(tmp_path, capfd):
    skip_without_ffmpeg()
    work = tmp_path / "transcribe-server"
    work.mkdir()
    elsewhere = _wav(tmp_path / "private" / "stem.wav")
    link = work / "link.wav"
    link.symlink_to(elsewhere)
    _Fake.loaded = []
    worker.serve(
        "cpu",
        [
            json.dumps({"audio": str(elsewhere), "stem": "bass"}),
            json.dumps({"audio": str(work / ".." / "private" / "stem.wav"), "stem": "bass"}),
            json.dumps({"audio": str(link), "stem": "bass"}),
        ],
        transcribers=_factories(),
        root=work,
    )
    err = capfd.readouterr().err
    results = [
        json.loads(ln[len("@@RESULT@@") :])
        for ln in err.splitlines()
        if ln.startswith("@@RESULT@@")
    ]
    assert [r["status"] for r in results] == ["error", "error", "error"]
    assert _Fake.loaded == []


def test_the_shared_decoder_still_reads_only_the_library_unless_told(tmp_path):
    skip_without_ffmpeg()
    from app.core import config
    from app.pipeline import analyze

    outside = _wav(tmp_path / "elsewhere" / "stem.wav")
    inside = _wav(config.JOBS_DIR / "a1b2c3d4e5f6" / "stems" / "bass.wav")
    assert analyze._load_audio_ffmpeg(outside, sr=16000, duration=None) is None
    assert analyze._load_audio_ffmpeg(inside, sr=16000, duration=None) is not None
    samples, rate = analyze._load_audio_ffmpeg(
        outside, sr=16000, duration=None, root=tmp_path / "elsewhere"
    )
    assert rate == 16000 and len(samples) == 16000
    # A root is a wall on that side too: the library is not inside it.
    assert (
        analyze._load_audio_ffmpeg(inside, sr=16000, duration=None, root=tmp_path / "elsewhere")
        is None
    )


def test_the_serving_worker_is_started_for_the_servers_folder(tmp_path):
    cmd = server._spawn_cmd("cuda", tmp_path / "work")
    assert cmd[1:] == ["-m", "app.pipeline.notes_worker", "--serve", "cuda", str(tmp_path / "work")]
    out = subprocess.run(
        [sys.executable, "-m", "app.pipeline.notes_worker", "--serve", "cpu"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert out.returncode == 1
    line = next(ln for ln in out.stderr.splitlines() if ln.startswith("@@ERROR@@"))
    assert "folder" in json.loads(line[len("@@ERROR@@") :])["message"]


def test_a_real_file_through_the_server_and_the_workers_own_decoder(tmp_path):
    """Everything real but the models: the upload is written to the server's
    folder, and ffmpeg in the child reads it from there."""
    skip_without_ffmpeg()
    app, work, _marker = make_app(tmp_path, code=REAL_DECODE_CHILD)
    tone = _wav(tmp_path / "upload" / "bass.wav", seconds=2.0).read_bytes()
    hush = _wav(tmp_path / "upload" / "piano.wav", level=0.0).read_bytes()
    with TestClient(app) as client:
        result = _lines(_post(client, "bass", audio=tone))[-1]["result"]
        assert result["duration"] == 2.0 and result["model"] == "fake-crepe"
        assert result["notes"] == [{"start": 0.1, "end": 0.4, "pitch": 45, "velocity": 80}]
        assert _lines(_post(client, "piano", audio=hush))[-1]["result"]["skipped"] == "silent"
        # Not audio at all: the stem fails, the server does not.
        assert "error" in _lines(_post(client, "bass", audio=b"not audio"))[-1]
        assert "result" in _lines(_post(client, "bass", audio=tone))[-1]
    assert _left_behind(work) == []


# -- the server, over a stand-in child ---------------------------------------


def _post(client, stem="bass", headers=AUTH, audio=b"RIFFdata", **data):
    return client.post(
        "/v1/transcriptions",
        headers=headers,
        data={"stem": stem, **data},
        files={"audio": (f"{stem}.mp3", audio, "audio/mpeg")},
    )


def _lines(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line]


def _left_behind(work: Path) -> list[str]:
    return sorted(str(p.relative_to(work)) for p in work.rglob("*")) if work.exists() else []


def test_health_says_what_the_server_is(tmp_path):
    app, _work, marker = make_app(tmp_path, device="cuda")
    with TestClient(app) as client:
        body = client.get("/v1/health", headers=AUTH).json()
    assert body["protocol"] == PROTOCOL_VERSION
    assert body["version"] == server.app_version()
    assert body["device"] == "cuda"
    assert body["transcribers"] == ["crepe", "piano", "mt3"]
    assert body["routes"]["bass"] == "crepe" and body["routes"]["guitar"] == "mt3"
    assert body["busy"] is False
    # Asking about the server starts nothing.
    assert child_pids(marker) == []


def test_a_stem_comes_back_as_progress_then_one_result(tmp_path):
    app, work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "bass")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/x-ndjson")
        lines = _lines(r)
        assert lines[:-1] == [
            {"progress": {"phase": "loading", "percent": None}},
            {"progress": {"phase": "transcribing", "percent": None}},
        ]
        result = lines[-1]["result"]
        assert result["transcriber"] == "crepe" and result["model"] == "stub"
        assert result["duration"] == 2.0 and result["skipped"] is None
        assert [n["pitch"] for n in result["notes"]] == [40, 43]
        # Nothing of the request is left once it has been answered.
        assert _left_behind(work) == []


def test_the_child_is_kept_between_requests(tmp_path):
    app, _work, marker = make_app(tmp_path)
    with TestClient(app) as client:
        assert "result" in _lines(_post(client, "bass"))[-1]
        assert "result" in _lines(_post(client, "bass"))[-1]
        assert len(child_pids(marker)) == 1
        assert process_exists(child_pids(marker)[0])
    # Stopping the server stops its child.
    wait_until(lambda: not process_exists(child_pids(marker)[0]), what="the child stopping")


def test_no_keep_loaded_stops_the_child_after_every_stem(tmp_path):
    app, _work, marker = make_app(tmp_path, keep_loaded=False)
    with TestClient(app) as client:
        assert "result" in _lines(_post(client, "bass"))[-1]
        first = child_pids(marker)
        wait_until(lambda: not process_exists(first[0]), what="the child stopping")
        assert "result" in _lines(_post(client, "bass"))[-1]
        assert len(child_pids(marker)) == 2


def test_a_silent_stem_is_reported_as_skipped(tmp_path):
    app, work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        lines = _lines(_post(client, "piano"))
    assert lines == [
        {
            "result": {
                "transcriber": "crepe",
                "model": "stub",
                "duration": 2.0,
                "notes": [],
                "skipped": "silent",
            }
        }
    ]
    assert _left_behind(work) == []


def test_a_stem_that_fails_is_an_error_line_with_the_workers_code(tmp_path):
    app, work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "drums")
        assert r.status_code == 200
        assert _lines(r) == [
            {"error": {"code": "out_of_memory", "message": "this stem could not be transcribed"}}
        ]
        # A failed stem does not cost the next one.
        assert "result" in _lines(_post(client, "bass"))[-1]
    assert _left_behind(work) == []


def test_an_unknown_stem_name_is_refused(tmp_path):
    app, work, marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "kazoo")
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "unknown_stem"
        assert "not one this server transcribes" in r.json()["error"]["message"]
        r = _post(client, "bass", transcriber="basic-pitch")
        assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_transcriber"
        # The slot was given back: a good request still runs.
        assert "result" in _lines(_post(client, "bass"))[-1]
    assert _left_behind(work) == []
    assert len(child_pids(marker)) == 1


def test_the_callers_transcriber_reaches_the_child(tmp_path):
    app, _work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        assert (
            _lines(_post(client, "bass", transcriber="mt3"))[-1]["result"]["transcriber"] == "mt3"
        )


@pytest.mark.parametrize(
    "headers",
    [
        {PROTOCOL_HEADER: "1"},
        {PROTOCOL_HEADER: "1", "Authorization": "Bearer sd-test-token-012345678X"},
        {PROTOCOL_HEADER: "1", "Authorization": f"Basic {TOKEN}"},
        {PROTOCOL_HEADER: "1", "Authorization": TOKEN},
    ],
)
def test_a_missing_or_wrong_token_is_refused_and_nothing_runs(tmp_path, headers):
    app, work, marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "bass", headers=headers)
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"
        assert client.get("/v1/health", headers=headers).status_code == 401
        assert client.get("/v1/health", headers=AUTH).json()["busy"] is False
    assert child_pids(marker) == []
    assert not work.exists() or _left_behind(work) == []


def test_the_token_never_appears_in_a_refusal(tmp_path):
    app, _work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "bass", headers={PROTOCOL_HEADER: "1", "Authorization": "Bearer nope"})
    assert TOKEN not in r.text and "nope" not in r.text


@pytest.mark.parametrize("sent", [None, "2", "0", "one"])
def test_another_protocol_version_is_refused_before_any_audio(tmp_path, sent):
    app, _work, marker = make_app(tmp_path)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if sent is not None:
        headers[PROTOCOL_HEADER] = sent
    with TestClient(app) as client:
        r = _post(client, "bass", headers=headers)
    assert r.status_code == 426
    assert r.json()["error"]["code"] == "incompatible"
    assert "same version" in r.json()["error"]["message"]
    assert child_pids(marker) == []


def test_an_upload_larger_than_the_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "MAX_AUDIO_BYTES", 64)
    app, _work, marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = _post(client, "bass", audio=b"x" * 4096)
        assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"
    assert child_pids(marker) == []


def test_a_request_that_is_not_a_form_is_refused(tmp_path):
    app, _work, _marker = make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post("/v1/transcriptions", headers=AUTH, json={"stem": "bass"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
        r = client.post("/v1/transcriptions", headers=AUTH, data={"stem": "bass"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
        # A form with a stem and no audio.
        r = client.post(
            "/v1/transcriptions",
            headers=AUTH,
            data={"stem": "bass"},
            files={"other": ("x.txt", b"x", "text/plain")},
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
        assert client.get("/v1/health", headers=AUTH).json()["busy"] is False


def test_without_a_token_it_answers_this_machine_but_no_web_page(tmp_path):
    app, _work, _marker = make_app(tmp_path, token="")
    plain = {PROTOCOL_HEADER: "1"}
    with TestClient(app) as client:
        assert client.get("/v1/health").status_code == 200
        assert "result" in _lines(_post(client, "bass", headers=plain))[-1]
        from_a_page = {**plain, "Origin": "https://evil.example"}
        assert _post(client, "bass", headers=from_a_page).status_code == 403
        assert client.get("/v1/health", headers=from_a_page).status_code == 403


def test_a_child_that_dies_is_an_error_and_the_next_request_starts_another(tmp_path):
    dies = "import sys\nsys.stdin.readline()\nsys.stderr.write('Killed\\n')\nsys.exit(137)\n"
    app, work, _marker = make_app(tmp_path, code=dies)
    with TestClient(app) as client:
        lines = _lines(_post(client, "bass"))
        assert lines[-1]["error"]["code"] == "worker_failed"
        # Its words stay on the server.
        assert "Killed" not in json.dumps(lines)
        assert _lines(_post(client, "bass"))[-1]["error"]["code"] == "worker_failed"
    assert _left_behind(work) == []


def test_a_child_that_cannot_start_is_an_error_not_a_crash(tmp_path):
    app = server.create_app(
        token=TOKEN,
        work_dir=tmp_path / "work",
        spawn_cmd=lambda device, work_dir: [str(tmp_path / "no-such-python")],
    )
    with TestClient(app) as client:
        assert _lines(_post(client, "bass"))[-1]["error"]["code"] == "worker_failed"
        assert client.get("/v1/health", headers=AUTH).json()["busy"] is False


def test_the_models_are_unloaded_after_the_idle_period(tmp_path):
    app, _work, marker = make_app(tmp_path, idle_minutes=0.005, idle_check_sec=0.1)
    with TestClient(app) as client:
        assert "result" in _lines(_post(client, "bass"))[-1]
        pid = child_pids(marker)[0]
        wait_until(lambda: not process_exists(pid), what="the idle unload")
        # The next stem loads again the ordinary way.
        assert "result" in _lines(_post(client, "bass"))[-1]
        assert len(child_pids(marker)) == 2


def test_leftovers_of_a_crash_are_removed_at_the_next_start(tmp_path):
    app, work, _marker = make_app(tmp_path)
    (work / "deadbeef").mkdir(parents=True)
    (work / "deadbeef" / "stem.wav").write_bytes(b"RIFF")
    with TestClient(app):
        assert _left_behind(work) == []


# -- on a real port: a second caller, and a caller that goes away ------------


def _stream_guitar(base: str):
    """Start a stem the stand-in child never finishes, and return the open
    response once its first progress line has arrived."""
    client = httpx.Client(timeout=30)
    request = client.build_request(
        "POST",
        base + "/v1/transcriptions",
        headers=AUTH,
        data={"stem": "guitar"},
        files={"audio": ("guitar.mp3", b"RIFFdata", "audio/mpeg")},
    )
    response = client.send(request, stream=True)
    assert response.status_code == 200
    # The iterator is handed back with the response: letting it be collected
    # closes the connection, which is the very thing these tests do on purpose.
    lines = response.iter_lines()
    assert json.loads(next(lines)) == {"progress": {"phase": "loading", "percent": None}}
    return client, response, lines


def test_a_second_caller_is_told_the_server_is_busy(tmp_path):
    app, work, marker = make_app(tmp_path)
    with running(app) as base:
        client, response, _lines_left = _stream_guitar(base)
        try:
            assert httpx.get(base + "/v1/health", headers=AUTH).json()["busy"] is True
            second = httpx.post(
                base + "/v1/transcriptions",
                headers=AUTH,
                data={"stem": "bass"},
                files={"audio": ("bass.mp3", b"RIFFdata", "audio/mpeg")},
            )
            assert second.status_code == 409
            assert second.json()["error"]["code"] == "busy"
            # Answered as busy, not queued and not run alongside.
            assert len(child_pids(marker)) == 1
        finally:
            response.close()
            client.close()
        wait_until(
            lambda: httpx.get(base + "/v1/health", headers=AUTH).json()["busy"] is False,
            what="the slot being given back",
        )
    assert _left_behind(work) == []


def test_a_caller_that_goes_away_stops_the_work_and_leaves_no_file(tmp_path):
    app, work, marker = make_app(tmp_path)
    with running(app) as base:
        client, response, _lines_left = _stream_guitar(base)
        pid = child_pids(marker)[0]
        # While it runs, the request's audio is on the server.
        assert len(_left_behind(work)) == 2
        assert process_exists(pid)
        response.close()
        client.close()
        # The connection closing is the cancel: the child is stopped, the
        # folder is gone and the server is free again.
        wait_until(lambda: not process_exists(pid), what="the child being stopped")
        wait_until(lambda: _left_behind(work) == [], what="the request's folder being removed")
        wait_until(
            lambda: httpx.get(base + "/v1/health", headers=AUTH).json()["busy"] is False,
            what="the slot being given back",
        )
        # And the next caller gets a fresh child that works.
        r = httpx.post(
            base + "/v1/transcriptions",
            headers=AUTH,
            data={"stem": "bass"},
            files={"audio": ("bass.mp3", b"RIFFdata", "audio/mpeg")},
        )
        assert "result" in json.loads(r.text.splitlines()[-1])
        assert len(child_pids(marker)) == 2
    assert _left_behind(work) == []


# -- starting it --------------------------------------------------------------


def test_what_the_server_refuses_to_start_with():
    assert server.start_refusal("127.0.0.1", "") is None
    assert server.start_refusal("localhost", "") is None
    assert server.start_refusal("::1", "") is None
    for host in ("0.0.0.0", "::", "192.168.1.20", "100.101.102.103", "spark.tail1234.ts.net"):
        refusal = server.start_refusal(host, "")
        assert refusal is not None and "token is required" in refusal
        assert server.TOKEN_ENV in refusal
        assert server.start_refusal(host, TOKEN) is None
    # Too short to be a token is refused everywhere, loopback included.
    short = "x" * (TOKEN_MIN_CHARS - 1)
    assert str(TOKEN_MIN_CHARS) in server.start_refusal("0.0.0.0", short)
    assert server.start_refusal("127.0.0.1", short) is not None
    assert server.start_refusal("0.0.0.0", "has a space in it, long enough") is not None
    # The refusal offers a token that would itself be accepted.
    offered = server.start_refusal("0.0.0.0", "").rsplit("=", 1)[1].strip()
    assert server.start_refusal("0.0.0.0", offered) is None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(host: str, token: str | None, tmp_path: Path) -> subprocess.Popen:
    env = {k: v for k, v in os.environ.items() if k != server.TOKEN_ENV}
    env["STEMDECK_DATA_DIR"] = str(tmp_path / "data")
    if token is not None:
        env[server.TOKEN_ENV] = token
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app.transcribe_server",
            "--host",
            host,
            "--port",
            str(_free_port()),
            "--device",
            "cpu",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        cwd=ROOT,
        env=env,
    )


def test_it_does_not_start_on_a_network_address_without_a_token(tmp_path):
    proc = _start("0.0.0.0", None, tmp_path)
    try:
        _out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 2
    assert "token is required" in err and server.TOKEN_ENV in err
    assert "Uvicorn running" not in err


def test_it_does_not_start_with_a_token_that_is_too_short(tmp_path):
    proc = _start("0.0.0.0", "hunter2", tmp_path)
    try:
        _out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 2
    assert f"{TOKEN_MIN_CHARS} or more" in err
    assert "hunter2" not in err


def test_it_starts_on_a_network_address_with_a_token(tmp_path):
    proc = _start("0.0.0.0", TOKEN, tmp_path)
    try:
        seen: list[str] = []
        deadline = time.monotonic() + 60
        for line in proc.stderr:
            seen.append(line)
            if "Uvicorn running" in line or time.monotonic() > deadline:
                break
        assert any("Uvicorn running" in line for line in seen), "".join(seen[-20:])
        # The token it was started with is not printed.
        assert TOKEN not in "".join(seen)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        proc.stderr.close()
