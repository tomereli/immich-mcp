# -*- coding: utf-8 -*-
"""A stand-in for faster_whisper that costs real memory and real time.

Put on PYTHONPATH it is what `from faster_whisper import WhisperModel`
finds. Like CTranslate2 it keeps memory it never gives back: the model
holds FAKE_WHISPER_MODEL_MB and every transcribe() adds FAKE_WHISPER_LEAK_MB
to a module-level heap. It decodes FAKE_WHISPER_SEGMENTS segments, each
FAKE_WHISPER_SEGMENT_SECONDS of work. FAKE_WHISPER_LOG, when set, gets one
JSON line per event: the model's arguments and pid, and each segment as it
is decoded.
"""
from __future__ import annotations

import json
import os
import time
import types

_kept: list = []


def _mb(name: str) -> int:
    return int(float(os.environ.get(name, "0")) * 1024 * 1024)


def _note(**event) -> None:
    path = os.environ.get("FAKE_WHISPER_LOG")
    if path:
        event.update(pid=os.getpid(), at=time.time())
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")


class _Segment:
    def __init__(self, n: int):
        self.start, self.end, self.text = n * 2.0, n * 2.0 + 1.5, "segment %d" % n


class WhisperModel:
    def __init__(self, model, **kwargs):
        self.weights = b"\x01" * _mb("FAKE_WHISPER_MODEL_MB")    # written, so resident
        _note(event="load", model=model, **kwargs)

    def transcribe(self, audio, **kwargs):
        _kept.append(b"\x01" * _mb("FAKE_WHISPER_LEAK_MB"))
        count = int(os.environ.get("FAKE_WHISPER_SEGMENTS", "2"))
        pause = float(os.environ.get("FAKE_WHISPER_SEGMENT_SECONDS", "0"))

        def segments():
            for n in range(count):
                time.sleep(pause)
                _note(event="segment", n=n)
                yield _Segment(n)

        info = types.SimpleNamespace(language=kwargs.get("language") or "he",
                                     language_probability=0.99)
        return segments(), info
