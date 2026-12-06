# -*- coding: utf-8 -*-
"""immich_get_video_clip cuts a rotated phone video, with its sound, upright.

The video is made here by ffmpeg - a test pattern on its side, with a tone -
and served by a fake Immich, so the clip goes through the same ffprobe and
ffmpeg calls, over HTTP with the API key, that it makes against the library.
"""
from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ASSET = "11111111-2222-3333-4444-555555555555"


def _ffmpeg(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, timeout=120)


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                          "-show_format", "-show_streams", str(path)],
                         capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout or "{}")


def _rotation(probe: dict) -> int:
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    for side in video.get("side_data_list") or []:
        if side.get("rotation") is not None:
            return int(side["rotation"])
    return int((video.get("tags") or {}).get("rotate") or 0)


@pytest.fixture
def rotated_video(tmp_path) -> Path:
    """Four seconds of 320x240 with a 440 Hz tone, stored on its side."""
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), \
        "ffmpeg and ffprobe must be on the PATH: the clip tool is nothing without them"
    flat = tmp_path / "flat.mp4"
    made = _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=4",
                   "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                   str(flat))
    assert made.returncode == 0, made.stderr
    side = tmp_path / "greeting.mp4"
    # ffmpeg 6.1 and later write a display matrix; older ones the rotate tag.
    made = _ffmpeg("-display_rotation:v:0", "90", "-i", str(flat), "-c", "copy", str(side))
    if made.returncode != 0:
        made = _ffmpeg("-i", str(flat), "-c", "copy", "-metadata:s:v:0", "rotate=90", str(side))
    assert made.returncode == 0, made.stderr
    assert abs(_rotation(_probe(side))) == 90, "the source video is not stored on its side"
    return side


def _call(module, name: str, args: dict):
    said = asyncio.run(module.mcp.call_tool(name, args))
    # mcp returns (content, structured) for a tool with an output schema.
    return said[0] if isinstance(said, tuple) else said


def test_the_clip_comes_back_upright_with_its_sound(load_server, immich, rotated_video, tmp_path):
    immich.assets[ASSET] = {"id": ASSET, "type": "VIDEO", "originalFileName": "greeting.mp4"}
    immich.files[ASSET] = rotated_video
    module = load_server("read", immich_url=immich.url)

    said = _call(module, "immich_get_video_clip",
                 {"asset_id": ASSET, "start_seconds": 1.0, "end_seconds": 3.0, "max_height": 240})

    text = said[0].text
    assert len(said) == 2, text
    assert "AAC sound" in text and "Rotation metadata" in text, text
    resource = said[1].resource
    assert resource.mimeType == "video/mp4"
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(base64.b64decode(resource.blob))

    probe = _probe(clip)
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    audio = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    assert video["codec_name"] == "h264"
    # Stored 320x240 on its side: upright it stands 240 wide and 320 tall,
    # with the rotation in the pixels and none left in the flag.
    assert (video["width"], video["height"]) == (240, 320)
    assert _rotation(probe) == 0
    assert audio and audio[0]["codec_name"] == "aac"
    assert 1.8 <= float(probe["format"]["duration"]) <= 2.3
    assert any(p.endswith("/original") for p in immich.seen), "the clip never read the video"


def test_without_audio_the_clip_is_silent(load_server, immich, rotated_video, tmp_path):
    immich.assets[ASSET] = {"id": ASSET, "type": "VIDEO", "originalFileName": "greeting.mp4"}
    immich.files[ASSET] = rotated_video
    module = load_server("read", immich_url=immich.url)

    said = _call(module, "immich_get_video_clip",
                 {"asset_id": ASSET, "start_seconds": 0.0, "end_seconds": 1.0,
                  "max_height": 240, "audio": False})

    assert len(said) == 2, said[0].text
    clip = tmp_path / "silent.mp4"
    clip.write_bytes(base64.b64decode(said[1].resource.blob))
    assert not [s for s in _probe(clip)["streams"] if s["codec_type"] == "audio"]


def test_an_image_is_not_cut(load_server, immich):
    immich.assets[ASSET] = {"id": ASSET, "type": "IMAGE", "originalFileName": "cake.jpg"}
    module = load_server("read", immich_url=immich.url)

    said = _call(module, "immich_get_video_clip", {"asset_id": ASSET})

    assert len(said) == 1 and "is an image, not a video" in said[0].text
