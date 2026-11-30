"""Remote transcription from StemDeck's side: the setting, the runner that
sends stems to a transcription server, the endpoints that choose between here
and there, and both ends together.

No model runs and nothing leaves this machine. The servers are on loopback:
the real one over a stand-in child (tests/remote_transcription.py), or one
that answers exactly what a test scripted.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import mido
import pytest
from fastapi.testclient import TestClient

import app.api.config as config_api
import app.api.transcription as api
from app.core import registry
from app.core import settings as settings_mod
from app.core.models import Job
from app.core.process import process_exists
from app.core.registry import _jobs, _procs
from app.core.transcription_files import notes_path, read_notes, transcribed_stems, write_notes
from app.pipeline import notes as notes_mod
from app.pipeline import notes_remote
from tests.remote_transcription import (
    FAKE_MODELS_CHILD,
    TOKEN,
    Scripted,
    child_pids,
    child_stems,
    closed_port,
    health_body,
    make_app,
    raw,
    result_line,
    running,
    status,
    stream,
    wait_until,
)

JOB = "a1b2c3d4e5f6"
TITLE = "Blue in Green"
SOURCE = "https://www.youtube.com/watch?v=PoPL7BExSQU"


@pytest.fixture(autouse=True)
def _isolate():
    _jobs.clear()
    _procs.clear()
    yield
    _jobs.clear()
    _procs.clear()


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app)


@pytest.fixture
def jobs_dir():
    from app.core import config

    return config.JOBS_DIR


def _song(jobs_dir, stems=("vocals", "bass", "piano", "guitar", "drums"), **fields) -> Job:
    job = Job(id=JOB, status="done", title=TITLE, source_url=SOURCE, **fields)
    job.audio_tags = {"artist": "Miles Davis", "album": "Kind of Blue"}
    stems_dir = jobs_dir / JOB / "stems"
    stems_dir.mkdir(parents=True, exist_ok=True)
    for name in ("original", *stems):
        # Each stem's bytes name it, so a test can tell which one was sent.
        (stems_dir / f"{name}.mp3").write_bytes(f"AUDIO-OF-{name}".encode() * 8)
        job.stems.append({"name": name, "url": f"/api/jobs/{JOB}/stems/{name}.mp3"})
    grid = {
        "version": 1,
        "detector": "beat_this",
        "confidence": 91,
        "bpm": 120.0,
        "beats": [round(0.5 * i, 6) for i in range(33)],
        "bars": [{"beat": 0, "beats_per_bar": 4}],
    }
    (stems_dir / "beats.json").write_text(json.dumps(grid), encoding="utf-8")
    _jobs[job.id] = job
    return job


def _use(url: str, token: str | None = TOKEN) -> None:
    settings_mod.set_transcribe_remote_url(url)
    settings_mod.set_transcribe_remote_token(token)


def _run(job, jobs_dir, names):
    """A remote run of ``names``, registered the way the endpoint does."""
    with registry.operation("transcribe"):
        return notes_mod.transcribe_stems(job, jobs_dir / JOB / "stems", list(names), "remote")


# -- the setting --------------------------------------------------------------


def test_no_server_by_default(client):
    data = client.get("/api/settings").json()
    assert data["transcribe_remote_url"] is None
    assert data["transcribe_remote_enabled"] is False
    assert data["transcribe_remote_token_set"] is False
    assert data["transcribe_remote_token_masked"] is None
    assert "transcribe_remote_token" not in data
    assert settings_mod.transcribe_remote() is None
    assert notes_mod.runs_on() == "local"


def test_the_environment_seeds_the_server(client, monkeypatch):
    monkeypatch.setenv("STEMDECK_TRANSCRIBE_REMOTE_URL", "http://spark.tail1234.ts.net:8766/")
    monkeypatch.setenv("STEMDECK_TRANSCRIBE_REMOTE_TOKEN", TOKEN)
    data = client.get("/api/settings").json()
    assert data["transcribe_remote_url"] == "http://spark.tail1234.ts.net:8766"
    assert data["transcribe_remote_enabled"] is True
    assert data["transcribe_remote_token_set"] is True
    assert settings_mod.transcribe_remote() == ("http://spark.tail1234.ts.net:8766", TOKEN)
    # What is saved in Settings wins over the environment.
    settings_mod.set_transcribe_remote_url("http://10.0.0.5:9000")
    assert settings_mod.get_transcribe_remote_url() == "http://10.0.0.5:9000"


def test_an_environment_value_that_is_no_address_or_token_is_ignored(monkeypatch):
    monkeypatch.setenv("STEMDECK_TRANSCRIBE_REMOTE_URL", "ftp://spark/")
    monkeypatch.setenv("STEMDECK_TRANSCRIBE_REMOTE_TOKEN", "short")
    assert settings_mod.get_transcribe_remote_url() is None
    assert settings_mod.get_transcribe_remote_token() is None
    assert settings_mod.transcribe_remote() is None


def test_the_server_is_saved_and_read_back_after_a_restart(client):
    r = client.post(
        "/api/settings",
        json={"transcribe_remote_url": "spark:8766", "transcribe_remote_token": TOKEN},
    )
    assert r.status_code == 200, r.text
    assert r.json()["transcribe_remote_url"] == "http://spark:8766"
    assert r.json()["transcribe_remote_enabled"] is True
    settings_mod._state = None  # what a restart does
    assert settings_mod.transcribe_remote() == ("http://spark:8766", TOKEN)
    saved = json.loads(settings_mod._SETTINGS_PATH.read_text())
    assert saved["transcribe_remote_url"] == "http://spark:8766"


def test_the_token_is_never_read_back(client):
    r = client.post(
        "/api/settings",
        json={"transcribe_remote_url": "http://spark:8766", "transcribe_remote_token": TOKEN},
    )
    for body in (r.json(), client.get("/api/settings").json()):
        assert body["transcribe_remote_token_set"] is True
        assert body["transcribe_remote_token_masked"] == "sd-****" + TOKEN[-4:]
        assert TOKEN not in json.dumps(body)
    settings_mod.set_transcribe_remote_token("0123456789abcdefWXYZ")
    assert settings_mod.transcribe_remote_token_mask() == "****WXYZ"


def test_the_switch_turns_it_off_without_forgetting_the_address(client):
    _use("http://spark:8766")
    r = client.post("/api/settings", json={"transcribe_remote_enabled": False})
    assert r.json()["transcribe_remote_enabled"] is False
    assert r.json()["transcribe_remote_url"] == "http://spark:8766"
    assert r.json()["transcribe_remote_token_set"] is True
    assert settings_mod.transcribe_remote() is None and notes_mod.runs_on() == "local"
    r = client.post("/api/settings", json={"transcribe_remote_enabled": True})
    assert r.json()["transcribe_remote_enabled"] is True
    assert notes_mod.runs_on() == "remote"


def test_the_switch_cannot_be_on_without_an_address(client):
    r = client.post("/api/settings", json={"transcribe_remote_enabled": True})
    assert r.json()["transcribe_remote_enabled"] is False
    assert (
        client.post("/api/settings", json={"transcribe_remote_enabled": "yes"}).status_code == 422
    )


def test_clearing_the_address_turns_it_off(client):
    _use("http://spark:8766")
    r = client.post("/api/settings", json={"transcribe_remote_url": ""})
    assert r.json()["transcribe_remote_url"] is None
    assert r.json()["transcribe_remote_enabled"] is False


@pytest.mark.parametrize(
    "address",
    [
        "ftp://spark:8766",
        "http://",
        "http://user:hunter2@spark:8766",
        "http://spark:8766/?token=hunter2",
        "http://spark:8766/#frag",
        "http://spark:99999",
        "http://spark 8766",
        "x" * 3000,
        12,
    ],
)
def test_an_address_that_is_not_one_is_refused_without_repeating_it(client, address):
    r = client.post("/api/settings", json={"transcribe_remote_url": address})
    assert r.status_code == 422
    assert "hunter2" not in r.text and "99999" not in r.text
    assert client.get("/api/settings").json()["transcribe_remote_url"] is None


@pytest.mark.parametrize("token", ["short", "has a space in it, long enough", "é" * 20, 12])
def test_a_token_that_is_not_one_is_refused_without_repeating_it(client, token):
    r = client.post("/api/settings", json={"transcribe_remote_token": token})
    assert r.status_code == 422
    assert r.json()["detail"] == "invalid transcription server token"
    assert client.get("/api/settings").json()["transcribe_remote_token_set"] is False


def test_addresses_are_tidied(client):
    for typed, kept in (
        ("http://Spark.Local:8766/", "http://spark.local:8766"),
        ("https://gpu.example.com/stemdeck/", "https://gpu.example.com/stemdeck"),
        ("  100.101.102.103:8766 ", "http://100.101.102.103:8766"),
        ("http://[::1]:8766", "http://[::1]:8766"),
    ):
        assert settings_mod.check_transcribe_remote_url(typed) == kept
    assert settings_mod.remote_host("http://spark:8766/x") == "spark:8766"
    assert settings_mod.remote_host("https://gpu.example.com") == "gpu.example.com"


# -- the runner, against the real server over a stand-in child ---------------


def test_a_remote_run_stores_each_stems_notes_like_a_local_one(tmp_path, jobs_dir, monkeypatch):
    # Nothing local may start: no worker process, no model.
    monkeypatch.setattr(notes_mod, "_transcribe_local", lambda *a: pytest.fail("ran locally"))
    monkeypatch.setattr(notes_mod, "_spawn_cmd", lambda *a: pytest.fail("started a worker here"))
    job = _song(jobs_dir)
    app, work, marker = make_app(tmp_path)
    with running(app) as base:
        _use(base)
        outcomes = _run(job, jobs_dir, ["piano", "bass"])
    assert outcomes == {
        "bass": {
            "status": "done",
            "notes": 2,
            "code": None,
            "transcriber": "crepe",
            "ran_on": "remote",
        },
        "piano": {
            "status": "skipped",
            "notes": 0,
            "code": None,
            "transcriber": "piano",
            "ran_on": "remote",
        },
    }
    stems_dir = jobs_dir / JOB / "stems"
    assert transcribed_stems(stems_dir) == ["bass", "piano"]
    bass = read_notes(stems_dir, "bass")
    assert bass["ran_on"] == "remote" and bass["model"] == "stub" and bass["duration"] == 2.0
    assert [n["pitch"] for n in bass["notes"]] == [40, 43]
    piano = read_notes(stems_dir, "piano")
    assert piano["skipped"] == "silent" and piano["notes"] == []
    # The song's state carries each result, and nothing is left running.
    assert job.transcription_stems["bass"]["ran_on"] == "remote"
    assert job.transcription_progress is None
    assert registry.get_proc(JOB, "transcribe") is None
    # The server kept nothing.
    assert not work.exists() or list(work.rglob("*")) == []
    # Cheapest first, as a local run orders them: the pitch tracker's stem
    # before the piano model's, whatever order they were asked for in.
    assert child_stems(marker) == ["bass", "piano"]


def test_stems_are_sent_cheapest_first(tmp_path, jobs_dir):
    job = _song(jobs_dir)
    with Scripted() as server:
        _use(server.url)
        _run(job, jobs_dir, ["drums", "piano", "guitar", "vocals", "bass"])
        sent = [
            body.split(b'name="stem"\r\n\r\n')[1].split(b"\r\n")[0] for *_x, body in server.posted()
        ]
    assert sent == [b"vocals", b"bass", b"piano", b"drums", b"guitar"]


def test_one_stem_the_server_fails_on_does_not_cost_the_others(tmp_path, jobs_dir):
    job = _song(jobs_dir)
    app, _work, _marker = make_app(tmp_path)
    with running(app) as base:
        _use(base)
        outcomes = _run(job, jobs_dir, ["bass", "drums"])
    assert outcomes["bass"]["status"] == "done"
    # The server's own reason for the stem, as in a local run.
    assert outcomes["drums"] == {
        "status": "error",
        "notes": 0,
        "code": "out_of_memory",
        "transcriber": "mt3",
        "ran_on": "remote",
    }
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]


def test_a_server_that_is_off_is_unreachable_and_no_audio_is_read(jobs_dir, monkeypatch):
    job = _song(jobs_dir)
    _use(closed_port())
    monkeypatch.setattr(notes_remote.Link, "send", lambda *a: pytest.fail("sent audio"))
    with pytest.raises(notes_mod.TranscriptionError) as exc_info:
        _run(job, jobs_dir, ["bass"])
    assert exc_info.value.code == "remote_unreachable"
    assert exc_info.value.outcomes == {}
    assert job.transcription_progress is None


def test_a_wrong_token_is_unauthorized_and_no_audio_is_sent(tmp_path, jobs_dir):
    job = _song(jobs_dir)
    app, _work, marker = make_app(tmp_path)
    with running(app) as base:
        _use(base, "sd-not-the-right-token-0000")
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass"])
    assert exc_info.value.code == "remote_unauthorized"
    assert child_pids(marker) == []
    assert transcribed_stems(jobs_dir / JOB / "stems") == []


def test_a_busy_server_ends_the_run_before_any_audio(jobs_dir):
    job = _song(jobs_dir)
    with Scripted(health=status(200, health_body(busy=True))) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass"])
        assert server.posted() == []
    assert exc_info.value.code == "remote_busy"


def test_a_server_that_turns_busy_mid_run_keeps_what_finished(jobs_dir):
    job = _song(jobs_dir)
    busy = status(409, {"error": {"code": "busy", "message": "x"}})
    with Scripted(posts=[stream(result_line()), busy]) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar", "drums"])
        assert len(server.posted()) == 2  # the third stem was never sent
    assert exc_info.value.code == "remote_busy"
    assert exc_info.value.outcomes["bass"]["status"] == "done"
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]


@pytest.mark.parametrize("protocol", [2, 0])
def test_another_protocol_version_ends_the_run_and_no_audio_is_sent(jobs_dir, protocol):
    job = _song(jobs_dir)
    with Scripted(health=status(200, health_body(protocol=protocol))) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass"])
        assert server.posted() == []
    assert exc_info.value.code == "remote_incompatible"


def test_a_server_that_refuses_the_protocol_on_a_stem_is_incompatible(jobs_dir):
    job = _song(jobs_dir)
    refused = status(426, {"error": {"code": "incompatible", "message": "x"}})
    with Scripted(posts=[refused]) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass"])
    assert exc_info.value.code == "remote_incompatible"


@pytest.mark.parametrize(
    "answer",
    [
        raw(b"<html>It works!</html>"),
        raw(b"[1, 2, 3]", "application/json"),
        raw(b'{"protocol": "1"}', "application/json"),
        raw(b'{"protocol": true}', "application/json"),
        status(404),
        status(500),
    ],
)
def test_an_address_that_is_not_a_transcription_server_is_unreachable(jobs_dir, answer):
    job = _song(jobs_dir)
    with Scripted(health=answer) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass"])
        assert server.posted() == []
    assert exc_info.value.code == "remote_unreachable"


def test_a_redirect_is_never_followed(jobs_dir):
    """A mistyped address must not bounce a stem's audio somewhere else."""
    job = _song(jobs_dir)
    with Scripted() as elsewhere:
        bounce = {"Location": elsewhere.url + "/v1/health"}
        with Scripted(health=status(302, headers=bounce)) as server:
            _use(server.url)
            with pytest.raises(notes_mod.TranscriptionError) as exc_info:
                _run(job, jobs_dir, ["bass"])
            assert exc_info.value.code == "remote_unreachable"
        # And on the upload itself, with a health check that passes.
        bounce = {"Location": elsewhere.url + "/v1/transcriptions"}
        with Scripted(posts=[status(307, headers=bounce)]) as server:
            _use(server.url)
            with pytest.raises(notes_mod.TranscriptionError) as exc_info:
                _run(job, jobs_dir, ["bass"])
            assert exc_info.value.code == "remote_lost"
        assert elsewhere.requests == []


def test_a_link_lost_after_one_stem_keeps_that_stem(jobs_dir):
    job = _song(jobs_dir)
    drops = stream({"progress": {"phase": "loading", "percent": None}})  # and no result
    with Scripted(posts=[stream(result_line()), drops]) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar", "drums"])
        assert len(server.posted()) == 2
    assert exc_info.value.code == "remote_lost"
    assert exc_info.value.outcomes == {
        "bass": {
            "status": "done",
            "notes": 2,
            "code": None,
            "transcriber": "crepe",
            "ran_on": "remote",
        }
    }
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]


def test_a_server_stopped_between_stems_is_a_lost_link(jobs_dir, monkeypatch):
    job = _song(jobs_dir)
    server = Scripted()
    server.__enter__()
    stopped = []
    real_send = notes_remote.Link.send

    def send(self, stem, transcriber, audio):
        if stem != "bass" and not stopped:
            # The server goes away after the first stem's answer.
            server.__exit__(None, None, None)
            stopped.append(stem)
        return real_send(self, stem, transcriber, audio)

    monkeypatch.setattr(notes_remote.Link, "send", send)
    try:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar", "drums"])
    finally:
        if not stopped:
            server.__exit__(None, None, None)
    assert stopped == ["guitar"]
    # Not "unreachable": it was reached, and then it was gone.
    assert exc_info.value.code == "remote_lost"
    assert exc_info.value.outcomes["bass"]["status"] == "done"
    assert list(exc_info.value.outcomes) == ["bass"]
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]


def test_a_server_that_goes_silent_is_stopped_as_a_timeout(jobs_dir, monkeypatch):
    monkeypatch.setattr(notes_mod, "TIMEOUT_TRANSCRIPTION", 0.5)
    job = _song(jobs_dir)
    silent = stream({"progress": {"phase": "loading", "percent": None}}, then="hang")
    with Scripted(posts=[stream(result_line()), silent]) as server:
        _use(server.url)
        started = time.monotonic()
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar"])
        assert time.monotonic() - started < 15
    assert exc_info.value.code == "timeout"
    assert exc_info.value.outcomes["bass"]["status"] == "done"
    # StemDeck is free to start another.
    assert job.transcription_progress is None
    assert registry.get_proc(JOB, "transcribe") is None


def test_progress_lines_keep_a_slow_stem_alive_and_show_where_it_is(jobs_dir, monkeypatch):
    """Each line starts the wait again: a stem that takes longer than the
    limit but keeps reporting is not a stall."""
    monkeypatch.setattr(notes_mod, "TIMEOUT_TRANSCRIPTION", 0.6)
    job = _song(jobs_dir)
    seen: list[tuple] = []

    def slow_but_talking(handler):
        handler.send_response(200)
        handler.send_header("Connection", "close")
        handler.end_headers()
        steps = [("downloading", 40), ("loading", None), ("made-up", 900), ("transcribing", None)]
        for phase, percent in steps:
            line = {"progress": {"phase": phase, "percent": percent}}
            handler.wfile.write((json.dumps(line) + "\n").encode())
            handler.wfile.flush()
            time.sleep(0.35)
            seen.append((job.transcription_progress or {}).get("phase"))
            seen.append((job.transcription_progress or {}).get("percent"))
        handler.wfile.write((json.dumps(result_line()) + "\n").encode())
        handler.close_connection = True

    with Scripted(posts=[slow_but_talking]) as server:
        _use(server.url)
        outcomes = _run(job, jobs_dir, ["bass"])
    assert outcomes["bass"]["status"] == "done"  # 1.4 s of work under a 0.6 s limit
    # An unknown phase reads as transcribing, and an impossible percent as none.
    assert seen == ["downloading", 40, "loading", None, "transcribing", None, "transcribing", None]


def test_a_cancel_during_the_second_stem_stops_the_server_and_keeps_the_first(tmp_path, jobs_dir):
    job = _song(jobs_dir)
    app, work, marker = make_app(tmp_path)
    with running(app) as base:
        _use(base)

        def cancel_when_the_second_stem_is_running():
            wait_until(lambda: child_stems(marker) == ["bass", "guitar"], what="the second stem")
            wait_until(
                lambda: (job.transcription_progress or {}).get("phase") == "loading",
                what="the server working on it",
            )
            # What POST /api/jobs/{id}/cancel does.
            job.cancel_requested = True
            link = registry.get_proc(JOB, "transcribe")
            if link is not None and link.poll() is None:
                link.terminate()

        canceller = threading.Thread(target=cancel_when_the_second_stem_is_running, daemon=True)
        canceller.start()
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar", "drums"])
        canceller.join(timeout=10)
        assert exc_info.value.code == "cancelled"
        assert exc_info.value.outcomes["bass"]["status"] == "done"
        # The server stopped that transcription, and the third was never sent.
        pid = child_pids(marker)[0]
        wait_until(lambda: not process_exists(pid), what="the server's worker stopping")
        wait_until(lambda: not work.exists() or list(work.rglob("*")) == [], what="the folder")
        assert child_stems(marker) == ["bass", "guitar"]
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]
    assert registry.get_proc(JOB, "transcribe") is None


def test_a_cancel_before_a_stem_is_sent_sends_nothing_more(jobs_dir):
    job = _song(jobs_dir)

    def result_then_cancel(handler):
        stream(result_line())(handler)
        job.cancel_requested = True

    with Scripted(posts=[result_then_cancel]) as server:
        _use(server.url)
        with pytest.raises(notes_mod.TranscriptionError) as exc_info:
            _run(job, jobs_dir, ["bass", "guitar"])
        assert len(server.posted()) == 1
    assert exc_info.value.code == "cancelled"
    assert exc_info.value.outcomes["bass"]["status"] == "done"


@pytest.mark.parametrize(
    "answer",
    [
        stream({"result": "not an object"}),
        stream({"result": {"transcriber": "crepe", "model": "m", "notes": []}}),  # no duration
        stream({"error": {"code": "made-up", "message": "x"}}),
        stream({"error": {"code": "remote_lost", "message": "x"}}),
        status(422, {"error": {"code": "unknown_stem", "message": "x"}}),
        status(413, {"error": {"code": "too_large", "message": "x"}}),
    ],
)
def test_an_answer_that_is_no_result_fails_that_stem_only(jobs_dir, answer):
    job = _song(jobs_dir)
    with Scripted(posts=[answer, stream(result_line())]) as server:
        _use(server.url)
        outcomes = _run(job, jobs_dir, ["bass", "guitar"])
    # A reason this app does not know, or one only the link may give, never
    # leaves as it came.
    assert outcomes["bass"]["status"] == "error" and outcomes["bass"]["code"] == "worker_failed"
    assert outcomes["guitar"]["status"] == "done"
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["guitar"]


def test_what_a_server_sends_is_cleaned_before_it_is_stored(jobs_dir):
    job = _song(jobs_dir)
    notes = [
        {"start": 1.0, "end": 1.5, "pitch": 64, "velocity": 300},
        {"start": 0.0, "end": 0.5, "pitch": 60},
        {"start": 0.5, "end": 0.2, "pitch": 60, "velocity": 80},  # ends before it starts
        {"start": 0.0, "end": 0.5, "pitch": 400, "velocity": 80},  # no such key
        {"start": "soon", "end": 0.5, "pitch": 60},
        {"start": float("nan"), "end": 0.5, "pitch": 60},
        {"start": 1.8, "end": 9.0, "pitch": 67, "velocity": 0},  # past the stem's end
        "a note",
    ]
    line = {
        "result": {
            "transcriber": "crepe\x00\n" + "x" * 500,
            "model": 7,
            "duration": 2.0,
            "notes": notes,
            "skipped": None,
        }
    }
    with Scripted(posts=[stream(line)]) as server:
        _use(server.url)
        outcomes = _run(job, jobs_dir, ["bass"])
    assert outcomes["bass"]["notes"] == 3
    record = read_notes(jobs_dir / JOB / "stems", "bass")
    assert record["notes"] == [
        {"start": 0.0, "end": 0.5, "pitch": 60, "velocity": 80},
        {"start": 1.0, "end": 1.5, "pitch": 64, "velocity": 127},
        {"start": 1.8, "end": 2.0, "pitch": 67, "velocity": 1},
    ]
    assert record["model"] == "unknown"
    assert len(record["transcriber"]) <= 128 and "\x00" not in record["transcriber"]


# -- what leaves this computer -------------------------------------------------


def test_a_request_holds_the_audio_the_stem_name_and_the_transcriber_and_nothing_else(jobs_dir):
    job = _song(jobs_dir)
    job.tags = ["jazz", "modal"]
    with Scripted() as server:
        _use(server.url)
        _run(job, jobs_dir, ["bass"])
        requests = list(server.requests)
    assert [(method, path) for method, path, *_x in requests] == [
        ("GET", "/v1/health"),
        ("POST", "/v1/transcriptions"),
    ]
    for _method, _path, headers, _body in requests:
        assert headers["authorization"] == f"Bearer {TOKEN}"
        assert headers["x-stemdeck-protocol"] == "1"
        assert "cookie" not in headers and "referer" not in headers and "origin" not in headers
        # Nothing but the fixed headers: no room for anything about the song.
        assert set(headers) <= {
            "host",
            "accept",
            "accept-encoding",
            "user-agent",
            "authorization",
            "x-stemdeck-protocol",
            "content-type",
            "content-length",
        }
        assert headers["user-agent"] == "StemDeck"
    _method, _path, headers, body = requests[1]
    boundary = headers["content-type"].split("boundary=")[1].encode()
    parts = [p for p in body.split(b"--" + boundary) if p.strip() not in (b"", b"--")]
    named = {}
    for part in parts:
        head, _, content = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        named[name] = (head, content.removesuffix(b"\r\n"))
    # Exactly these three fields.
    assert sorted(named) == ["audio", "stem", "transcriber"]
    assert named["stem"][1] == b"bass"
    assert named["transcriber"][1] == b"crepe"
    assert named["audio"][1] == (jobs_dir / JOB / "stems" / "bass.mp3").read_bytes()
    # The file goes under a fixed name, not the library's.
    assert b'filename="stem.mp3"' in named["audio"][0]
    everything = body + json.dumps(headers).encode()
    for secret in (TITLE, SOURCE, "PoPL7BExSQU", JOB, "Miles Davis", "Kind of Blue", "jazz"):
        assert secret.encode() not in everything
    # No other stem's audio, and nothing of the library's layout.
    for other in ("vocals", "piano", "guitar", "drums", "original"):
        assert f"AUDIO-OF-{other}".encode() not in body
    assert str(jobs_dir).encode() not in everything


def test_no_token_is_sent_to_a_server_that_asks_for_none(jobs_dir):
    job = _song(jobs_dir)
    with Scripted() as server:
        _use(server.url, None)
        _run(job, jobs_dir, ["bass"])
        assert all("authorization" not in headers for _m, _p, headers, _b in server.requests)


def test_a_full_run_logs_no_token(tmp_path, jobs_dir, client, caplog):
    _song(jobs_dir)
    app, _work, _marker = make_app(tmp_path)
    caplog.set_level(logging.DEBUG)
    with running(app) as base:
        client.post(
            "/api/settings",
            json={"transcribe_remote_url": base, "transcribe_remote_token": TOKEN},
        )
        r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass", "drums"]})
        assert r.status_code == 200, r.text
        # And a run that fails, which logs the most.
        client.post("/api/settings", json={"transcribe_remote_token": "sd-wrong-token-000000000"})
        r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"]})
        assert r.json()["transcription_reason"] == "remote_unauthorized"
    logged = caplog.text
    assert "transcription" in logged  # the run was logged at all
    assert TOKEN not in logged and "sd-wrong-token" not in logged
    assert TOKEN not in r.text


# -- the endpoints: here or there ---------------------------------------------


def _fake_run():
    places: list[str | None] = []

    def run(job, stems_dir, names, where=None):
        places.append(where)
        outcomes = {}
        for name in names:
            write_notes(stems_dir, name, transcriber="crepe", model="m", duration=4, notes=[])
            outcomes[name] = {
                "status": "done",
                "notes": 0,
                "code": None,
                "transcriber": "crepe",
                "ran_on": where,
            }
        return outcomes

    run.places = places
    return run


def test_a_run_goes_to_the_server_when_one_is_set_up(client, jobs_dir, monkeypatch):
    _song(jobs_dir)
    run = _fake_run()
    monkeypatch.setattr(api, "transcribe_stems", run)
    assert (
        client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"]}).status_code == 200
    )
    _use("http://spark:8766")
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"]})
    assert r.json()["transcription_stems"]["bass"]["ran_on"] == "remote"
    assert run.places == ["local", "remote"]


def test_where_local_overrides_the_setting(client, jobs_dir, monkeypatch):
    _song(jobs_dir)
    _use("http://spark:8766")
    run = _fake_run()
    monkeypatch.setattr(api, "transcribe_stems", run)
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"], "where": "local"})
    assert r.status_code == 200, r.text
    assert run.places == ["local"]
    assert r.json()["transcription_stems"]["bass"]["ran_on"] == "local"


def test_where_remote_without_a_server_is_refused(client, jobs_dir, monkeypatch):
    _song(jobs_dir)
    monkeypatch.setattr(api, "transcribe_stems", lambda *a: pytest.fail("started"))
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"where": "remote"})
    assert r.status_code == 422
    assert r.json()["transcription_reason"] == "remote_unreachable"
    assert client.post(f"/api/jobs/{JOB}/transcription", json={"where": "moon"}).status_code == 422


def test_a_remote_failure_keeps_the_notes_and_the_song_and_starts_nothing_here(
    client, jobs_dir, monkeypatch
):
    job = _song(jobs_dir)
    stems_dir = jobs_dir / JOB / "stems"
    write_notes(stems_dir, "bass", transcriber="crepe", model="m", duration=4, notes=[])
    job.transcription = "done"
    job.transcription_stems = {
        "bass": {"status": "done", "notes": 0, "code": None, "transcriber": "crepe"}
    }
    before = notes_path(stems_dir, "bass").read_bytes()
    # No worker process and no local run, whatever the reason the link failed.
    monkeypatch.setattr(notes_mod, "_transcribe_local", lambda *a: pytest.fail("ran locally"))
    monkeypatch.setattr(notes_mod, "_spawn_cmd", lambda *a: pytest.fail("started a worker here"))
    _use(closed_port())
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass", "guitar"]})
    assert r.status_code == 500
    body = r.json()
    assert body["transcription_reason"] == "remote_unreachable"
    assert "could not be reached" in body["transcription_message"]
    # The song stays finished with what it had.
    assert body["status"] == "done" and job.status == "done" and job.stage_message == "Done"
    assert body["transcription"] == "error"
    assert body["transcription_stems"]["bass"]["status"] == "done"
    assert notes_path(stems_dir, "bass").read_bytes() == before
    assert transcribed_stems(stems_dir) == ["bass"]
    assert job.post_hoc_running() is False


@pytest.mark.parametrize(
    ("code", "words"),
    [
        ("remote_unreachable", "could not be reached"),
        ("remote_unauthorized", "refused the access token"),
        ("remote_busy", "busy"),
        ("remote_incompatible", "same version"),
        ("remote_lost", "connection to the transcription server was lost"),
    ],
)
def test_each_way_the_link_fails_has_its_own_sentence(client, jobs_dir, monkeypatch, code, words):
    _song(jobs_dir)
    _use("http://spark:8766")

    def run(job, stems_dir, names, where=None):
        raise notes_mod.TranscriptionError("x", code=code)

    monkeypatch.setattr(api, "transcribe_stems", run)
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"]})
    assert r.status_code == 500
    assert r.json()["transcription_reason"] == code
    assert words in r.json()["transcription_message"]


# -- a machine that cannot transcribe by itself --------------------------------


def _intel_mac(monkeypatch):
    monkeypatch.setattr(config_api.sys, "platform", "darwin")
    monkeypatch.setattr(config_api.platform, "machine", lambda: "x86_64")


def test_config_says_where_a_run_would_happen(client):
    body = client.get("/api/config").json()
    assert body["transcription_available"] is True
    assert body["transcription_local_available"] is True
    assert body["transcription_runs_on"] == "local"
    assert body["transcription_remote_host"] is None
    _use("http://spark.tail1234.ts.net:8766/some/path")
    body = client.get("/api/config").json()
    assert body["transcription_runs_on"] == "remote"
    # The host, for display. Never the path, and never the token.
    assert body["transcription_remote_host"] == "spark.tail1234.ts.net:8766"
    assert TOKEN not in json.dumps(body)
    settings_mod.set_transcribe_remote_enabled(False)
    body = client.get("/api/config").json()
    assert body["transcription_runs_on"] == "local" and body["transcription_remote_host"] is None


def test_an_intel_mac_without_a_server_offers_no_transcription(client, jobs_dir, monkeypatch):
    _song(jobs_dir)
    _intel_mac(monkeypatch)
    monkeypatch.setattr(api, "transcribe_stems", lambda *a: pytest.fail("started"))
    body = client.get("/api/config").json()
    assert body["transcription_available"] is False
    assert body["transcription_local_available"] is False
    assert body["transcription_runs_on"] is None
    r = client.post(f"/api/jobs/{JOB}/transcription")
    assert r.status_code == 501 and r.json()["transcription_reason"] == "unsupported_platform"


def test_an_intel_mac_with_a_server_transcribes_there(client, jobs_dir, monkeypatch):
    _song(jobs_dir)
    _intel_mac(monkeypatch)
    _use("http://spark:8766")
    run = _fake_run()
    monkeypatch.setattr(api, "transcribe_stems", run)
    body = client.get("/api/config").json()
    assert body["transcription_available"] is True
    assert body["transcription_local_available"] is False
    assert body["transcription_runs_on"] == "remote"
    assert (
        client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"]}).status_code == 200
    )
    assert run.places == ["remote"]
    # Running here is not something it can be asked for.
    r = client.post(f"/api/jobs/{JOB}/transcription", json={"stems": ["bass"], "where": "local"})
    assert r.status_code == 501 and r.json()["transcription_reason"] == "unsupported_platform"
    assert run.places == ["remote"]
    # With the server switched off it is back to no transcription at all.
    settings_mod.set_transcribe_remote_enabled(False)
    assert client.get("/api/config").json()["transcription_available"] is False


# -- the Test button ------------------------------------------------------------


def _test(client, **body):
    return client.post("/api/settings/transcription-server/test", json=body)


def test_test_reports_what_the_server_is(tmp_path, client):
    app, _work, marker = make_app(tmp_path, device="cuda")
    with running(app) as base:
        r = _test(client, url=base, token=TOKEN)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["host"] == base.removeprefix("http://")
    assert body["device"] == "cuda" and body["busy"] is False
    assert body["transcribers"] == ["crepe", "piano", "mt3"]
    assert body["version"]
    assert TOKEN not in r.text
    # Testing saves nothing and sends no audio.
    assert client.get("/api/settings").json()["transcribe_remote_url"] is None
    assert child_pids(marker) == []


def test_test_uses_the_saved_address_and_token_when_none_is_typed(tmp_path, client):
    app, _work, _marker = make_app(tmp_path)
    with running(app) as base:
        _use(base)
        assert _test(client).json()["ok"] is True
        # A typed token is the one tried, not the saved one.
        assert _test(client, token="sd-not-the-right-token-0000").json() == {
            "ok": False,
            "reason": "remote_unauthorized",
            "message": "The transcription server refused the access token. "
            "Check the token in Settings.",
        }


def test_test_says_why_it_could_not_connect(tmp_path, client):
    assert _test(client, url=closed_port(), token=TOKEN).json()["reason"] == "remote_unreachable"
    app, _work, _marker = make_app(tmp_path)
    with running(app) as base:
        assert _test(client, url=base).json()["reason"] == "remote_unauthorized"
    with Scripted(health=status(200, health_body(protocol=7))) as server:
        r = _test(client, url=server.url, token=TOKEN)
        assert r.json()["reason"] == "remote_incompatible"
        assert "same version" in r.json()["message"]
    with Scripted(health=raw(b"<html>router login</html>")) as server:
        assert _test(client, url=server.url, token=TOKEN).json()["reason"] == "remote_unreachable"
    with Scripted(health=status(200, health_body(busy=True))) as server:
        # Busy is not a failure to connect: it is something the server said.
        body = _test(client, url=server.url, token=TOKEN).json()
        assert body["ok"] is True and body["busy"] is True


def test_test_refuses_what_is_not_an_address_or_a_token(client):
    assert _test(client).status_code == 422  # nothing typed, nothing saved
    assert _test(client, url="ftp://spark").status_code == 422
    assert _test(client, url="http://spark:8766", token="short").status_code == 422
    r = _test(client, url="http://u:hunter2@spark:8766")
    assert r.status_code == 422 and "hunter2" not in r.text


def test_what_a_server_says_about_itself_is_bounded(client):
    loud = health_body(version="9" * 5000, device="cuda\x1b[31m", transcribers=["x"] * 500)
    with Scripted(health=status(200, loud)) as server:
        body = _test(client, url=server.url, token=TOKEN).json()
    assert len(body["version"]) <= 128
    assert body["device"] == "cuda[31m"
    assert len(body["transcribers"]) <= 16


# -- both ends together ---------------------------------------------------------


def test_a_real_transcription_against_the_real_server(tmp_path, client, jobs_dir, monkeypatch):
    """StemDeck's API, the remote runner, the server and the worker's serve
    loop, with only the models stood in for."""
    monkeypatch.setattr(notes_mod, "_spawn_cmd", lambda *a: pytest.fail("started a worker here"))
    job = _song(jobs_dir)
    stems_dir = jobs_dir / JOB / "stems"
    (stems_dir / "piano.mp3").write_bytes(b"")  # what the stand-in decoder reads as silence
    app, work, marker = make_app(tmp_path, code=FAKE_MODELS_CHILD)
    with running(app) as base:
        client.post(
            "/api/settings",
            json={"transcribe_remote_url": base, "transcribe_remote_token": TOKEN},
        )
        assert client.get("/api/config").json()["transcription_runs_on"] == "remote"
        r = client.post(
            f"/api/jobs/{JOB}/transcription", json={"stems": ["guitar", "bass", "piano", "drums"]}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["transcription"] == "done" and body["status"] == "done"
        assert {s: o["status"] for s, o in body["transcription_stems"].items()} == {
            "bass": "done",
            "piano": "skipped",
            "guitar": "done",
            "drums": "done",
        }
        assert all(o["ran_on"] == "remote" for o in body["transcription_stems"].values())
        assert body["transcription_stems"]["guitar"]["transcriber"] == "mt3"
        # One server-side worker did all four, and kept nothing.
        assert len(child_pids(marker)) == 1
        assert not work.exists() or list(work.rglob("*")) == []

    # The notes are in the song's folder, in the form a local run leaves.
    assert transcribed_stems(stems_dir) == ["bass", "drums", "guitar", "piano"]
    record = read_notes(stems_dir, "guitar")
    assert record["ran_on"] == "remote" and record["model"] == "fake-mt3"
    assert record["notes"] == [
        {"start": 0.25, "end": 0.75, "pitch": 46, "velocity": 80},
        {"start": 1.0, "end": 1.5, "pitch": 53, "velocity": 70},
    ]
    assert read_notes(stems_dir, "piano")["skipped"] == "silent"

    # Everything downstream reads only those files, with the server gone.
    notes = client.get(f"/api/jobs/{JOB}/transcription?quantize=1").json()
    assert notes["quantized"] is True
    assert [n["pitch"] for n in notes["stems"]["bass"]["notes"]] == [44, 51]
    assert notes["stems"]["bass"]["notes"][0]["bar"] == 1
    midi = client.get(f"/api/jobs/{JOB}/transcription.mid?quantize=1")
    assert midi.status_code == 200
    import io

    names = [t.name for t in mido.MidiFile(file=io.BytesIO(midi.content)).tracks]
    assert {"guitar", "bass", "drums"} <= set(names) and "piano" not in names
    xml = client.get(f"/api/jobs/{JOB}/transcription.musicxml")
    assert xml.status_code == 200
    assert b"<score-partwise" in xml.content and b"<part-name>bass</part-name>" in xml.content
    assert job.transcription == "done"


def test_cancelling_in_stemdeck_stops_the_work_on_the_server(
    tmp_path, client, jobs_dir, monkeypatch
):
    monkeypatch.setenv("STEMDECK_TEST_SLOW_GUITAR", "1")
    job = _song(jobs_dir)
    app, work, marker = make_app(tmp_path, code=FAKE_MODELS_CHILD)
    with running(app) as base:
        client.post(
            "/api/settings",
            json={"transcribe_remote_url": base, "transcribe_remote_token": TOKEN},
        )
        answer: dict = {}

        def transcribe():
            answer["r"] = client.post(
                f"/api/jobs/{JOB}/transcription", json={"stems": ["bass", "guitar", "drums"]}
            )

        run = threading.Thread(target=transcribe, daemon=True)
        run.start()
        wait_until(
            lambda: (
                (job.transcription_progress or {}).get("stem") == "guitar"
                and (job.transcription_progress or {}).get("phase") == "transcribing"
            ),
            timeout=30,
            what="the guitar stem being transcribed on the server",
        )
        pid = child_pids(marker)[0]
        assert process_exists(pid)
        assert client.post(f"/api/jobs/{JOB}/cancel").status_code == 200
        run.join(timeout=30)
        assert not run.is_alive()
        r = answer["r"]
        assert r.status_code == 500
        assert r.json()["transcription_reason"] == "cancelled"
        # The first stem kept its notes; the third was never transcribed.
        assert r.json()["transcription_stems"]["bass"]["status"] == "done"
        assert "drums" not in r.json()["transcription_stems"]
        # The server's worker, mid-model, was stopped, and its folder removed.
        wait_until(lambda: not process_exists(pid), what="the server's worker stopping")
        wait_until(lambda: not work.exists() or list(work.rglob("*")) == [], what="the folder")
        # The server is free, and the song is finished and can be transcribed again.
        import httpx

        auth = {"Authorization": f"Bearer {TOKEN}"}
        wait_until(lambda: httpx.get(base + "/v1/health", headers=auth).json()["busy"] is False)
    assert transcribed_stems(jobs_dir / JOB / "stems") == ["bass"]
    assert job.status == "done" and job.transcription == "error"
    assert job.post_hoc_running() is False


# -- old files and the rebuilt library ------------------------------------------


def test_notes_written_before_this_change_read_as_local(jobs_dir):
    _song(jobs_dir)
    stems_dir = jobs_dir / JOB / "stems"
    old = {
        "version": 1,
        "stem": "bass",
        "transcriber": "crepe",
        "model": "torchcrepe-full",
        "duration": 4.0,
        "notes": [{"start": 0.0, "end": 0.5, "pitch": 40, "velocity": 80}],
    }
    notes_path(stems_dir, "bass").parent.mkdir(parents=True)
    notes_path(stems_dir, "bass").write_text(json.dumps(old), encoding="utf-8")
    assert read_notes(stems_dir, "bass")["ran_on"] == "local"
    # A value that is neither reads as local too.
    notes_path(stems_dir, "bass").write_text(json.dumps({**old, "ran_on": "mars"}), "utf-8")
    assert read_notes(stems_dir, "bass")["ran_on"] == "local"
    # And a local run says so in the file it writes.
    write_notes(stems_dir, "bass", transcriber="crepe", model="m", duration=4, notes=[])
    assert json.loads(notes_path(stems_dir, "bass").read_text())["ran_on"] == "local"


def test_a_remote_result_survives_a_rebuild_of_the_library(jobs_dir):
    from app.core.registry import _rebuild_from_folder

    _song(jobs_dir)
    stems_dir = jobs_dir / JOB / "stems"
    for name in ("vocals", "bass", "piano", "guitar", "drums", "original"):
        (stems_dir / f"{name}.mp3").rename(stems_dir / f"{name}.wav")
    note = {"start": 0.5, "end": 1.0, "pitch": 40, "velocity": 80}
    write_notes(
        stems_dir, "bass", transcriber="crepe", model="m", duration=4, notes=[note], ran_on="remote"
    )
    write_notes(stems_dir, "guitar", transcriber="mt3", model="m", duration=4, notes=[note])
    (jobs_dir / JOB / "metadata.json").write_text(
        json.dumps({"title": TITLE, "created_at": 1.0}), encoding="utf-8"
    )
    rebuilt = _rebuild_from_folder(jobs_dir / JOB)
    assert rebuilt is not None
    job, _ = rebuilt
    assert job.transcription_stems["bass"] == {
        "status": "done",
        "notes": 1,
        "code": None,
        "transcriber": "crepe",
        "ran_on": "remote",
    }
    assert job.transcription_stems["guitar"]["ran_on"] == "local"
    # And through the saved record, which is what a restart reads.
    back = Job.from_record(job.to_record())
    assert back.transcription_stems["bass"]["ran_on"] == "remote"
    assert back.to_state()["transcription_stems"]["bass"]["ran_on"] == "remote"
