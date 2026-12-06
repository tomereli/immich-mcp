# -*- coding: utf-8 -*-
"""music_search and music_get_track, over a small library made here by ffmpeg.

Every track is a generated sine tone with ID3 tags written by ffmpeg, so no
recorded music is in the repository. The library is laid out the way a
Music folder is - artist, then album, then numbered files - with one file
that has no tags at all, and one folder that is a link to a place outside
the root.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TRACKS = [
    # relative path, tags, seconds
    ("John Williams/Philosopher's Stone/01 - Prologue.mp3",
     {"title": "Prologue", "artist": "John Williams",
      "album": "Harry Potter and the Philosopher's Stone", "track": "1/2", "date": "2001"}, 8),
    ("John Williams/Philosopher's Stone/02 - Hedwig's Theme.mp3",
     {"title": "Hedwig's Theme", "artist": "John Williams",
      "album": "Harry Potter and the Philosopher's Stone", "track": "2/2", "date": "2001"}, 8),
    ("Patrick Doyle/Goblet of Fire/01 - The Story Continues.mp3",
     {"title": "The Story Continues", "artist": "Patrick Doyle",
      "album": "Harry Potter and the Goblet of Fire", "track": "1", "date": "2005"}, 6),
    ("Loose/03 untagged.mp3", {}, 4),
]


def _ffmpeg(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, timeout=120)


def _tone(path: Path, tags: dict, seconds: int, bitrate: str = "192k") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta: list[str] = []
    for key, value in tags.items():
        meta += ["-metadata", f"{key}={value}"]
    made = _ffmpeg("-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                   "-c:a", "libmp3lame", "-b:a", bitrate, "-id3v2_version", "3",
                   *meta, str(path))
    assert made.returncode == 0, made.stderr


def _link_dir(link: Path, target: Path) -> None:
    """A directory link: a symlink, or on Windows without the privilege for one,
    a junction - which the server must refuse just the same."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                          "-show_format", "-show_streams", str(path)],
                         capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout or "{}")


def _mean_volume(path: Path, start: float, length: float) -> float:
    # At ffmpeg's default log level: volumedetect reports on stderr at info.
    out = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-ss", str(start), "-t", str(length),
                          "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=60)
    found = re.search(r"mean_volume:\s*(-?[0-9.]+|-inf) dB", out.stderr)
    assert found, out.stderr[-500:]
    return float("-inf") if found.group(1) == "-inf" else float(found.group(1))


@pytest.fixture(scope="module")
def library(tmp_path_factory) -> Path:
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), \
        "ffmpeg and ffprobe must be on the PATH: the music tools cut with them"
    base = tmp_path_factory.mktemp("music")
    root = base / "Music"
    for rel, tags, seconds in TRACKS:
        _tone(root / rel, tags, seconds)
    outside = base / "elsewhere"
    _tone(outside / "outside.mp3", {"title": "Outside The Root", "artist": "Nobody"}, 2)
    _link_dir(root / "escape", outside)
    return root


@pytest.fixture
def music(load_server, monkeypatch, library):
    def load(**env: str):
        monkeypatch.setenv("MUSIC_DIR", str(library))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return load_server("read")
    return load


def _call(module, name: str, args: dict):
    said = asyncio.run(module.mcp.call_tool(name, args))
    return said[0] if isinstance(said, tuple) else said


def _search(module, query: str, **more) -> dict:
    said = _call(module, "music_search", {"query": query, **more})
    return json.loads(said[0].text)


def _one(module, query: str) -> dict:
    found = _search(module, query)
    assert found["count"] == 1, found
    return found["tracks"][0]


def _snapshot(root: Path) -> dict:
    seen = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = Path(dirpath) / name
            seen[str(p.relative_to(root))] = (p.stat().st_size, p.stat().st_mtime_ns,
                                              hashlib.sha256(p.read_bytes()).hexdigest())
    return seen


# --------------------------------------------------------------------------- search

def test_search_by_title_reads_the_tags(music):
    track = _one(music(), "hedwig")
    assert track["title"] == "Hedwig's Theme"
    assert track["artist"] == "John Williams"
    assert track["album"] == "Harry Potter and the Philosopher's Stone"
    assert track["track_no"] == 2
    assert track["year"] == 2001
    assert 7.7 <= track["duration_seconds"] <= 8.3
    assert 180 <= track["bitrate_kbps"] <= 200
    assert set(track) == {"track_id", "title", "artist", "album", "track_no", "year",
                          "duration_seconds", "bitrate_kbps"}


def test_search_by_artist(music):
    track = _one(music(), "doyle")
    assert track["title"] == "The Story Continues"


def test_search_by_album_in_track_order_and_any_case(music):
    found = _search(music(), "PHILOSOPHER")
    assert [t["title"] for t in found["tracks"]] == ["Prologue", "Hedwig's Theme"]


def test_search_matches_every_word(music):
    found = _search(music(), "williams prologue")
    assert [t["title"] for t in found["tracks"]] == ["Prologue"]


def test_search_limit(music):
    found = _search(music(), "harry", limit=1)
    assert found["count"] == 1 and len(found["tracks"]) == 1


def test_an_untagged_file_falls_back_to_its_name_and_folder(music):
    track = _one(music(), "untagged")
    assert track["title"] == "untagged"
    assert track["album"] == "Loose"
    assert track["track_no"] == 3


def test_an_empty_query_lists_the_albums(music):
    said = _call(music(), "music_search", {"query": ""})
    albums = json.loads(said[0].text)["albums"]
    by_name = {a["album"]: a for a in albums}
    assert by_name["Harry Potter and the Philosopher's Stone"] == {
        "album": "Harry Potter and the Philosopher's Stone", "artist": "John Williams",
        "year": 2001, "tracks": 2}
    assert by_name["Harry Potter and the Goblet of Fire"]["tracks"] == 1
    assert by_name["Loose"]["tracks"] == 1


def test_the_track_id_is_stable_and_carries_no_path(music):
    first = _one(music(), "prologue")["track_id"]
    again = _one(music(), "prologue")["track_id"]
    fresh = _one(music(), "prologue")["track_id"]
    assert first == again == fresh
    assert "/" not in first and "\\" not in first and "Prologue" not in first


# --------------------------------------------------------------------------- get

def test_a_whole_track_comes_back_byte_for_byte(music, library):
    module = music()
    track = _one(module, "hedwig")
    said = _call(module, "music_get_track", {"track_id": track["track_id"]})
    assert len(said) == 2, said[0].text
    assert said[1].resource.mimeType == "audio/mpeg"
    original = (library / "John Williams/Philosopher's Stone/02 - Hedwig's Theme.mp3").read_bytes()
    assert base64.b64decode(said[1].resource.blob) == original
    text = said[0].text
    assert "\n" not in text
    assert "Hedwig's Theme" in text and "John Williams" in text and ".mp3" in text


def test_a_window_with_fades_is_about_that_long_and_fades(music, tmp_path):
    module = music()
    track = _one(module, "prologue")
    said = _call(module, "music_get_track", {
        "track_id": track["track_id"], "start_seconds": 0, "end_seconds": 5,
        "fade_in_seconds": 1, "fade_out_seconds": 1})
    assert len(said) == 2, said[0].text
    assert said[1].resource.mimeType == "audio/mpeg"
    cut = tmp_path / "cut.mp3"
    cut.write_bytes(base64.b64decode(said[1].resource.blob))
    probe = _probe(cut)
    assert probe["streams"][0]["codec_name"] == "mp3"
    assert abs(float(probe["format"]["duration"]) - 5.0) <= 0.3
    middle = _mean_volume(cut, 2.0, 1.0)
    assert _mean_volume(cut, 0.0, 0.2) < middle - 6
    assert _mean_volume(cut, 4.8, 0.2) < middle - 6


def test_a_window_can_come_back_as_wav(music, tmp_path):
    module = music()
    track = _one(module, "doyle")
    said = _call(module, "music_get_track", {
        "track_id": track["track_id"], "start_seconds": 2, "end_seconds": 4, "format": "wav"})
    assert len(said) == 2, said[0].text
    assert said[1].resource.mimeType == "audio/wav"
    cut = tmp_path / "cut.wav"
    cut.write_bytes(base64.b64decode(said[1].resource.blob))
    probe = _probe(cut)
    assert probe["streams"][0]["codec_name"].startswith("pcm_")
    assert abs(float(probe["format"]["duration"]) - 2.0) <= 0.3
    assert ".wav" in said[0].text


def test_a_whole_track_over_the_cap_is_refused_with_its_size(music):
    module = music(MCP_VIDEO_CLIP_MAX_MB="0.05")
    track = _one(module, "hedwig")
    said = _call(module, "music_get_track", {"track_id": track["track_id"]})
    assert len(said) == 1
    text = said[0].text
    assert "MB" in text and "0.05 MB" in text and "start_seconds" in text, text


# --------------------------------------------------------------------------- the root

@pytest.mark.parametrize("track_id", [
    "../../../etc/passwd",
    "/etc/passwd",
    "C:\\Windows\\win.ini",
    "John Williams/Philosopher's Stone/02 - Hedwig's Theme.mp3",
    "..",
    "",
])
def test_a_path_is_never_taken_for_a_track_id(music, track_id):
    said = _call(music(), "music_get_track", {"track_id": track_id})
    assert len(said) == 1
    assert "track_id" in said[0].text


def test_a_link_out_of_the_root_is_neither_listed_nor_served(music):
    module = music()
    assert _search(module, "outside")["count"] == 0
    assert all(a["album"] != "escape" for a in
               json.loads(_call(module, "music_search", {"query": ""})[0].text)["albums"])
    smuggled = module._music_track_id("escape/outside.mp3")
    said = _call(module, "music_get_track", {"track_id": smuggled})
    assert len(said) == 1 and "track_id" in said[0].text


def test_nothing_is_written_under_the_root(music, library):
    before = _snapshot(library)
    module = music()
    for query in ("", "harry", "untagged"):
        _call(module, "music_search", {"query": query})
    track = _one(module, "prologue")
    _call(module, "music_get_track", {"track_id": track["track_id"]})
    _call(module, "music_get_track", {"track_id": track["track_id"], "start_seconds": 1,
                                      "end_seconds": 3, "fade_out_seconds": 1})
    _call(module, "music_get_track", {"track_id": track["track_id"], "end_seconds": 2,
                                      "format": "wav"})
    assert _snapshot(library) == before


@pytest.mark.parametrize("where", ["missing", "unset"])
def test_a_missing_root_is_said_in_words(load_server, monkeypatch, tmp_path, where):
    if where == "missing":
        monkeypatch.setenv("MUSIC_DIR", str(tmp_path / "no-such-folder"))
        named = str(tmp_path / "no-such-folder")
    else:
        monkeypatch.delenv("MUSIC_DIR", raising=False)
        named = "/music"
    module = load_server("read")
    for name, args in (("music_search", {"query": "harry"}),
                       ("music_search", {"query": ""}),
                       ("music_get_track", {"track_id": "0123456789abcdef"})):
        said = _call(module, name, args)
        assert len(said) == 1
        text = said[0].text
        assert "MUSIC_DIR" in text and named in text, text
