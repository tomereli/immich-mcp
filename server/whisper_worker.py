# -*- coding: utf-8 -*-
"""One transcript, in a process of its own.

immich_mcp.py starts this for every transcript and kills it when the call is
cancelled or runs out of time, so the model and every buffer CTranslate2 and
NumPy keep go back to the operating system when the job ends.

stdin:  one JSON line - model, device, compute_type, cpu_threads,
        download_root, language - then the audio as 16 kHz mono s16le PCM
        until end of file.
stdout: JSON lines, in this order:
        {"info": {"language": ..., "language_probability": ...}}
        {"segment": {"start": ..., "end": ..., "text": ...}}   one per segment
        {"done": true}
        or, instead, {"missing": "..."} when faster-whisper cannot be
        imported, or {"error": "..."} when anything else failed.
"""
from __future__ import annotations

import json
import sys


def _say(out, **message) -> None:
    out.write(json.dumps(message) + "\n")
    out.flush()


def _load(settings: dict):
    from faster_whisper import WhisperModel

    def model(device: str, compute: str):
        return WhisperModel(settings["model"], device=device, compute_type=compute,
                            cpu_threads=settings["cpu_threads"],
                            download_root=settings.get("download_root"))

    try:
        return model(settings["device"], settings["compute_type"])
    except Exception:  # noqa: BLE001 - a card that cannot be had falls back to the processor
        if settings["device"] == "cpu":
            raise
        print("transcription on %s failed; falling back to the processor" % settings["device"],
              file=sys.stderr, flush=True)
        return model("cpu", "int8")


def main() -> int:
    out = sys.stdout
    settings = json.loads(sys.stdin.buffer.readline())
    pcm = sys.stdin.buffer.read()
    try:
        model = _load(settings)
    except ImportError as exc:
        _say(out, missing=str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001 - the server turns it into an answer
        _say(out, error="%s: %s" % (type(exc).__name__, exc))
        return 1
    try:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        del pcm
        segments, info = model.transcribe(
            audio, language=settings.get("language"), beam_size=5, vad_filter=True,
            condition_on_previous_text=False,
        )
        _say(out, info={
            "language": getattr(info, "language", settings.get("language")),
            "language_probability": round(float(getattr(info, "language_probability", 0) or 0), 2),
        })
        for s in segments:                  # each step is where the decoding happens
            _say(out, segment={"start": round(float(s.start), 2), "end": round(float(s.end), 2),
                               "text": (s.text or "").strip()})
        _say(out, done=True)
        return 0
    except Exception as exc:  # noqa: BLE001 - the server turns it into an answer
        _say(out, error="%s: %s" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
