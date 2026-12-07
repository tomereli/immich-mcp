# -*- coding: utf-8 -*-
"""immich_get_video_transcript does the Whisper work in a child process that
ends with the job.

tests/fake_whisper/faster_whisper.py stands in for the real library on the
child's PYTHONPATH: it holds real memory, leaks more on every transcribe the
way CTranslate2 does, decodes one segment every SEGMENT seconds and logs
each load and segment with its pid. Nothing here loads a model, reaches
Immich or runs ffmpeg.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

SEGMENT = 0.5
ASSET = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
FAKE = Path(__file__).resolve().parent / "fake_whisper"


def _rss() -> int:
    """This process's resident memory in bytes."""
    try:
        import psutil
        return psutil.Process().memory_info().rss
    except ImportError:
        with open("/proc/self/statm") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def _alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except ImportError:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    except psutil.NoSuchProcess:
        return False


def _gone(pid: int, within: float) -> bool:
    end = time.monotonic() + within
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.02)
    return not _alive(pid)


def _with_fake_whisper(monkeypatch, folder: Path = FAKE) -> None:
    """The fake library is what the child imports, and what this process
    would import if the work ever came back into it."""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        p for p in (str(folder), os.environ.get("PYTHONPATH", "")) if p))
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.delitem(sys.modules, "faster_whisper", raising=False)


@pytest.fixture
def server(load_server, monkeypatch, tmp_path):
    module = load_server("read")
    log = tmp_path / "whisper.log"
    _with_fake_whisper(monkeypatch)
    monkeypatch.setenv("FAKE_WHISPER_LOG", str(log))
    monkeypatch.setenv("FAKE_WHISPER_SEGMENTS", "200")
    monkeypatch.setenv("FAKE_WHISPER_SEGMENT_SECONDS", str(SEGMENT))

    async def meta(path, *a, **k):
        return {"id": ASSET, "type": "VIDEO", "originalFileName": "clip.mp4",
                "fileCreatedAt": "2026-12-07T14:00:00.000Z",
                "localDateTime": "2026-12-07T16:00:00.000Z"}

    async def probe(asset_id):
        return {"has_audio": True, "duration_seconds": 600.0}

    async def audio(asset_id, start, end):
        return b"\x00\x00" * 16000 * 10

    monkeypatch.setattr(module, "_get_json", meta)
    monkeypatch.setattr(module, "_probe_video", probe)
    monkeypatch.setattr(module, "_extract_audio", audio)

    def events(kind: str) -> list:
        if not log.exists():
            return []
        lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return [e for e in lines if e["event"] == kind]

    module.events = events
    return module


def _quiet(module, within: float) -> bool:
    """True once the call has let go of Whisper, waiting up to `within` s."""
    end = time.monotonic() + within
    while module._whisper_busy.locked() and time.monotonic() < end:
        time.sleep(0.02)
    return not module._whisper_busy.locked()


def test_the_model_lives_and_dies_in_a_child_process(server, monkeypatch):
    monkeypatch.setenv("FAKE_WHISPER_SEGMENTS", "2")
    said = asyncio.run(server.immich_get_video_transcript(ASSET, language="he"))

    assert "segment 0" in said and "segment 1" in said and "Partial" not in said
    loads = server.events("load")
    assert len(loads) == 1
    child = loads[0]["pid"]
    assert child != os.getpid(), "the model was loaded in the server process"
    assert _gone(child, within=2), "the child outlived its job"
    assert "faster_whisper" not in sys.modules, "the server process imported the model"
    assert _quiet(server, within=0)


def test_a_cancelled_call_terminates_the_child(server):
    async def scenario():
        call = asyncio.create_task(server.immich_get_video_transcript(ASSET, language="he"))
        end = time.monotonic() + 20
        while not server.events("segment") and time.monotonic() < end:
            await asyncio.sleep(0.05)
        assert server.events("segment"), "the transcription never started"
        call.cancel()
        cancelled_at = time.time()
        with pytest.raises(asyncio.CancelledError):
            await call
        return cancelled_at

    cancelled_at = asyncio.run(scenario())
    child = server.events("load")[0]["pid"]
    assert _gone(child, within=1), "the child went on after the cancel"
    time.sleep(SEGMENT * 3)
    late = [e for e in server.events("segment") if e["at"] > cancelled_at + 0.2]
    assert not late, "%d segments were decoded after the cancel" % len(late)
    assert _quiet(server, within=0)


def test_a_call_that_runs_out_of_time_returns_what_it_has_and_where_to_go_on(server):
    server.TRANSCRIBE_BUDGET_SECONDS = 4.0

    started = time.monotonic()
    said = asyncio.run(server.immich_get_video_transcript(ASSET, start_seconds=100, language="he"))
    took = time.monotonic() - started

    assert took < 4.0 + 1.0, "the call ran %.1f s past a 4 s budget" % took
    assert "segment 0" in said
    pulled = len(server.events("segment"))
    assert 0 < pulled < 200
    child = server.events("load")[0]["pid"]
    assert _gone(child, within=1), "the child went on past the budget"
    assert "Partial" in said and "language='he'" in said
    last_said = max(int(line.split("segment ")[1]) for line in said.splitlines()
                    if "] segment " in line)
    assert "start_seconds=%d" % int(100 + last_said * 2.0 + 1.5) in said
    assert not server._transcripts, "a partial transcript must not be kept as the whole window"
    assert _quiet(server, within=0)


def test_a_second_call_is_refused_at_once_not_queued(server):
    async def scenario():
        first = asyncio.create_task(server.immich_get_video_transcript(ASSET, language="he"))
        await asyncio.sleep(1)
        started = time.monotonic()
        second = await server.immich_get_video_transcript(ASSET, start_seconds=30, language="he")
        took = time.monotonic() - started
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return second, took

    second, took = asyncio.run(scenario())
    assert second == server.TRANSCRIBE_BUSY
    assert "one transcript at a time" in second.lower()
    assert took < 0.5
    assert len(server.events("load")) == 1, "the refused call transcribed anyway"
    assert _quiet(server, within=0)


def test_a_finished_call_lets_the_next_one_in(server, monkeypatch):
    monkeypatch.setenv("FAKE_WHISPER_SEGMENTS", "2")
    first = asyncio.run(server.immich_get_video_transcript(ASSET, language="he"))
    second = asyncio.run(server.immich_get_video_transcript(ASSET, start_seconds=5, language="he"))
    assert "segment 1" in first and "Partial" not in first
    assert "segment 1" in second
    assert len(server._transcripts) == 2
    pids = {e["pid"] for e in server.events("load")}
    assert len(pids) == 2, "each transcript gets a child of its own"


def test_twenty_transcripts_leave_the_server_process_the_size_it_was(server, monkeypatch):
    monkeypatch.setenv("FAKE_WHISPER_SEGMENTS", "2")
    monkeypatch.setenv("FAKE_WHISPER_SEGMENT_SECONDS", "0")
    monkeypatch.setenv("FAKE_WHISPER_MODEL_MB", "100")
    monkeypatch.setenv("FAKE_WHISPER_LEAK_MB", "20")

    async def twenty():
        sizes = []
        for n in range(20):
            said = await server.immich_get_video_transcript(ASSET, start_seconds=n, language="he")
            assert "segment 1" in said, said
            sizes.append(_rss())
        return sizes

    sizes = asyncio.run(twenty())
    grew = (max(sizes) - sizes[0]) / (1024 * 1024)
    assert grew < 200, "the server process grew %.0f MB over twenty transcripts" % grew
    assert len({e["pid"] for e in server.events("load")}) == 20


@pytest.mark.parametrize("env, threads", [(None, 4), ("2", 2)])
def test_the_model_loads_with_transcribe_threads(load_server, monkeypatch, tmp_path, env, threads):
    if env is None:
        monkeypatch.delenv("TRANSCRIBE_THREADS", raising=False)
    else:
        monkeypatch.setenv("TRANSCRIBE_THREADS", env)
    monkeypatch.setenv("TRANSCRIBE_MODEL", "some/model")
    _with_fake_whisper(monkeypatch)
    log = tmp_path / "whisper.log"
    monkeypatch.setenv("FAKE_WHISPER_LOG", str(log))
    module = load_server("read")

    result = asyncio.run(module._whisper_in_a_child(b"\x00\x00" * 16000, "he",
                                                    time.monotonic() + 30))

    assert [s["text"] for s in result["segments"]] == ["segment 0", "segment 1"]
    load = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert load["model"] == "some/model"
    assert load["cpu_threads"] == threads
    assert load["device"] == "cpu" and load["compute_type"] == "int8"


def test_a_missing_library_says_so(server, monkeypatch, tmp_path):
    missing = tmp_path / "missing"
    missing.mkdir()
    (missing / "faster_whisper.py").write_text("raise ImportError('No module named ctranslate2')\n")
    _with_fake_whisper(monkeypatch, missing)

    said = asyncio.run(server.immich_get_video_transcript(ASSET, language="he"))

    assert "faster-whisper is not installed" in said
    assert _quiet(server, within=0)


def test_a_child_that_fails_answers_with_its_error_and_lets_go(server, monkeypatch, tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "faster_whisper.py").write_text(
        "class WhisperModel:\n"
        "    def __init__(self, *a, **k):\n"
        "        raise RuntimeError('model file is corrupt')\n")
    _with_fake_whisper(monkeypatch, broken)

    said = asyncio.run(server.immich_get_video_transcript(ASSET, language="he"))

    assert "model file is corrupt" in said
    assert _quiet(server, within=0)
