# -*- coding: utf-8 -*-
"""immich_get_video_transcript keeps Whisper inside the call that asked for it.

A pretend Whisper decodes one segment every SEGMENT seconds, in the worker
thread, the way faster-whisper's generator does. Nothing here loads a model,
reaches Immich or runs ffmpeg.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import types

import pytest

SEGMENT = 0.5
ASSET = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


class Seg:
    def __init__(self, n: int):
        self.start, self.end, self.text = n * 2.0, n * 2.0 + 1.5, "segment %d" % n


class SlowWhisper:
    """`count` segments, each SEGMENT seconds of work in whichever thread
    pulls it. `pulled` is when each one finished decoding."""

    def __init__(self, count: int = 200):
        self.count = count
        self.pulled: list[float] = []
        self.threads: list[threading.Thread] = []

    def transcribe(self, audio, **kwargs):
        self.threads.append(threading.current_thread())

        def segments():
            for n in range(self.count):
                time.sleep(SEGMENT)
                self.pulled.append(time.monotonic())
                yield Seg(n)

        return segments(), types.SimpleNamespace(language="he", language_probability=0.99)


@pytest.fixture
def server(load_server, monkeypatch):
    module = load_server("read")
    whisper = SlowWhisper()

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
    monkeypatch.setattr(module, "_load_whisper", lambda: whisper)
    module.whisper = whisper
    return module


def _quiet(module, within: float) -> bool:
    """True once the worker thread has let go of Whisper, waiting up to `within` s."""
    end = time.monotonic() + within
    while module._whisper_busy.locked() and time.monotonic() < end:
        time.sleep(0.02)
    return not module._whisper_busy.locked()


def test_a_cancelled_call_stops_whisper_within_one_segment(server):
    server.whisper.count = 40

    async def scenario():
        call = asyncio.create_task(server.immich_get_video_transcript(ASSET, language="he"))
        await asyncio.sleep(5)
        assert server.whisper.pulled, "the transcription never started"
        call.cancel()
        cancelled_at = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await call
        # asyncio.run waits for the thread on its way out; watch it while the loop is up
        await asyncio.sleep(SEGMENT * 1.5)
        settled = len(server.whisper.pulled)
        await asyncio.sleep(SEGMENT * 3)
        return cancelled_at, settled

    cancelled_at, settled = asyncio.run(scenario())
    assert len(server.whisper.pulled) == settled, "the worker went on decoding after the cancel"
    after = [t for t in server.whisper.pulled if t > cancelled_at]
    assert len(after) <= 1, "%d segments were decoded after the cancel" % len(after)
    assert len(server.whisper.pulled) < server.whisper.count


def test_a_call_that_runs_out_of_time_returns_what_it_has_and_where_to_go_on(server):
    server.TRANSCRIBE_BUDGET_SECONDS = 2.0

    started = time.monotonic()
    said = asyncio.run(server.immich_get_video_transcript(ASSET, start_seconds=100, language="he"))
    took = time.monotonic() - started

    assert took < 2.0 + SEGMENT * 2, "the call ran %.1f s past a 2 s budget" % took
    assert "segment 0" in said
    pulled = len(server.whisper.pulled)
    assert 0 < pulled < server.whisper.count
    last = Seg(pulled - 1)
    go_on = int(100 + last.end)
    assert "start_seconds=%d" % go_on in said and "language='he'" in said
    assert "Partial" in said
    assert not server._transcripts, "a partial transcript must not be kept as the whole window"
    assert _quiet(server, within=SEGMENT * 2)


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
    assert len(server.whisper.threads) == 1, "the refused call transcribed anyway"
    assert _quiet(server, within=SEGMENT * 2)


def test_a_finished_call_lets_the_next_one_in(server):
    server.whisper.count = 2
    first = asyncio.run(server.immich_get_video_transcript(ASSET, language="he"))
    second = asyncio.run(server.immich_get_video_transcript(ASSET, start_seconds=5, language="he"))
    assert "segment 1" in first and "Partial" not in first
    assert "segment 1" in second
    assert len(server._transcripts) == 2


@pytest.mark.parametrize("env, threads", [(None, 4), ("2", 2)])
def test_the_model_loads_with_transcribe_threads(load_server, monkeypatch, env, threads):
    if env is None:
        monkeypatch.delenv("TRANSCRIBE_THREADS", raising=False)
    else:
        monkeypatch.setenv("TRANSCRIBE_THREADS", env)
    made = []
    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = lambda *a, **k: made.append(k) or object()
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)

    module = load_server("read")
    module._load_whisper()

    assert made and made[0]["cpu_threads"] == threads
