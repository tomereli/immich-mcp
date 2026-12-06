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


# --------------------------------------------------------------------------- trailer
# A second library of tones whose loudness is known: a mono sine of amplitude A
# reads 20*log10(A/sqrt(2)) LUFS, so 0.1414 is -20 LUFS and 0.4472 is -10 LUFS.

QUIET, LOUD = "0.1414", "0.4472"


def _sine(amplitude: str, seconds: float) -> list[str]:
    return ["-f", "lavfi", "-i",
            f"aevalsrc={amplitude}*sin(2*PI*1000*t):s=44100:d={seconds}"]


def _shaped(path: Path, tags: dict, parts: list) -> None:
    """parts: [(amplitude or None for silence, seconds)], joined in order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    inputs: list[str] = []
    for amplitude, seconds in parts:
        inputs += (_sine(amplitude, seconds) if amplitude else
                   ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={seconds}"])
    joined = "".join(f"[{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1"
    meta: list[str] = []
    for key, value in tags.items():
        meta += ["-metadata", f"{key}={value}"]
    made = _ffmpeg(*inputs, "-filter_complex", joined, "-c:a", "libmp3lame", "-b:a", "192k",
                   "-id3v2_version", "3", *meta, str(path))
    assert made.returncode == 0, made.stderr


@pytest.fixture(scope="module")
def trailer_library(tmp_path_factory) -> Path:
    assert shutil.which("ffmpeg") and shutil.which("ffprobe")
    root = tmp_path_factory.mktemp("trailer") / "Music"
    _shaped(root / "Tones/Shape/01 - Shape.mp3", {"title": "Shape", "artist": "Tones"},
            [(QUIET, 10), (None, 3), (LOUD, 10)])
    _shaped(root / "Tones/Long/01 - Sixty.mp3", {"title": "Sixty", "artist": "Tones"},
            [(QUIET, 60)])
    return root


@pytest.fixture
def trailer(load_server, monkeypatch, trailer_library):
    monkeypatch.setenv("MUSIC_DIR", str(trailer_library))
    return load_server("read")


def _integrated(path: Path) -> float:
    out = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(path),
                          "-af", "ebur128", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=60)
    found = re.findall(r"I:\s*(-?[0-9.]+) LUFS", out.stderr)
    assert found, out.stderr[-500:]
    return float(found[-1])


def _audio(said, tmp_path: Path, name: str = "out.mp3") -> Path:
    assert len(said) == 2, said[0].text
    out = tmp_path / name
    out.write_bytes(base64.b64decode(said[1].resource.blob))
    return out


def _duration(path: Path) -> float:
    return float(_probe(path)["format"]["duration"])


def _analyze(module, track_id: str) -> dict:
    said = _call(module, "music_analyze", {"track_id": track_id})
    assert len(said) == 1
    return json.loads(said[0].text)


def test_analyze_finds_the_silence_a_quiet_point_in_it_and_a_peak_after(trailer):
    shape = _analyze(trailer, _one(trailer, "shape")["track_id"])
    assert 22.7 <= shape["duration_seconds"] <= 23.3
    assert -14.5 <= shape["integrated_lufs"] <= -11.5
    assert -9 <= shape["true_peak_db"] <= -5
    assert 22 <= len(shape["loudness"]) <= 24
    assert all(isinstance(v, (int, float)) for v in shape["loudness"])
    # the first seconds are the steady -20 tone, not ebur128's empty first window
    assert all(-21 <= v <= -19 for v in shape["loudness"][:8]), shape["loudness"]
    assert all(q["at_seconds"] >= 9 for q in shape["quiet_points"]), shape["quiet_points"]
    assert len(shape["silences"]) == 1
    silence = shape["silences"][0]
    assert 9.8 <= silence["start"] and silence["end"] <= 13.3, silence
    assert any(10 <= q["at_seconds"] <= 13 for q in shape["quiet_points"]), shape["quiet_points"]
    assert any(q["at_seconds"] >= 13 for q in shape["peaks"]), shape["peaks"]
    loudest = max(shape["peaks"], key=lambda p: p["lufs"])
    assert loudest["at_seconds"] >= 13 and -11.5 <= loudest["lufs"] <= -9
    assert len(shape["quiet_points"]) <= 12 and len(shape["peaks"]) <= 8
    for points in (shape["quiet_points"], shape["peaks"]):
        times = [p["at_seconds"] for p in points]
        assert all(b - a >= 5 for a, b in zip(times, times[1:])), times


def test_analyze_takes_no_path(trailer, trailer_library):
    said = _call(trailer, "music_analyze",
                 {"track_id": str(trailer_library / "Tones/Shape/01 - Shape.mp3")})
    assert len(said) == 1 and "track_id" in said[0].text


def test_fit_seconds_is_exact_and_fades_at_the_end(trailer, tmp_path):
    track = _one(trailer, "sixty")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"], "fit_seconds": 30})
    cut = _audio(said, tmp_path)
    assert abs(_duration(cut) - 30.0) <= 0.1
    assert _mean_volume(cut, 29.0, 1.0) < _mean_volume(cut, 28.0, 1.0)
    assert "\n" not in said[0].text and "30" in said[0].text


def test_fit_seconds_ends_at_the_quiet_point_before_the_target(trailer, tmp_path):
    track = _one(trailer, "shape")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"],
                                              "start_seconds": 0, "fit_seconds": 15,
                                              "format": "wav"})
    cut = _audio(said, tmp_path, "fit.wav")
    assert abs(_duration(cut) - 15.0) <= 0.1
    # the target end, 15 s, is in the loud half; the quiet point is in the silence
    assert re.search(r"quiet point at 0:1[0-2]\.", said[0].text), said[0].text
    assert _mean_volume(cut, 14.0, 1.0) < -20  # unfaded, the loud half is at -10


def test_fit_seconds_starts_at_start_seconds(trailer, tmp_path):
    track = _one(trailer, "shape")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"],
                                              "start_seconds": 13, "fit_seconds": 5})
    cut = _audio(said, tmp_path)
    assert abs(_duration(cut) - 5.0) <= 0.1
    assert _mean_volume(cut, 1.0, 1.0) > -16  # the loud half, not the quiet one


def test_fit_seconds_longer_than_the_track_is_padded_to_the_exact_length(trailer, tmp_path):
    track = _one(trailer, "shape")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"],
                                              "start_seconds": 15, "fit_seconds": 12})
    cut = _audio(said, tmp_path)
    assert abs(_duration(cut) - 12.0) <= 0.1


def test_normalize_lufs_reaches_the_target(trailer, tmp_path):
    track = _one(trailer, "sixty")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"], "start_seconds": 0,
                                              "end_seconds": 20, "normalize_lufs": -14})
    cut = _audio(said, tmp_path)
    assert abs(_integrated(cut) - (-14)) <= 1.0
    assert abs(_duration(cut) - 20.0) <= 0.2
    assert "-14" in said[0].text


def test_gain_db_raises_the_level(trailer, tmp_path):
    track = _one(trailer, "sixty")
    plain = _audio(_call(trailer, "music_get_track", {
        "track_id": track["track_id"], "start_seconds": 0, "end_seconds": 5}), tmp_path, "a.mp3")
    louder = _audio(_call(trailer, "music_get_track", {
        "track_id": track["track_id"], "start_seconds": 0, "end_seconds": 5, "gain_db": 6}),
        tmp_path, "b.mp3")
    assert abs((_mean_volume(louder, 1, 3) - _mean_volume(plain, 1, 3)) - 6) <= 0.5


def test_tempo_shortens_the_window(trailer, tmp_path):
    track = _one(trailer, "sixty")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"], "start_seconds": 10,
                                              "end_seconds": 30, "tempo": 1.25})
    cut = _audio(said, tmp_path)
    assert abs(_duration(cut) - 16.0) <= 0.2
    assert "1.25" in said[0].text


@pytest.mark.parametrize("args,named", [
    ({"gain_db": 3, "normalize_lufs": -14}, "gain_db"),
    ({"gain_db": 3, "normalize_lufs": -14}, "normalize_lufs"),
    ({"gain_db": 11}, "gain_db"),
    ({"gain_db": -21}, "gain_db"),
    ({"tempo": 0.4}, "tempo"),
    ({"tempo": 2.5}, "tempo"),
    ({"normalize_lufs": -80}, "normalize_lufs"),
    ({"normalize_lufs": 0}, "normalize_lufs"),
    ({"fit_seconds": 0}, "fit_seconds"),
    ({"fit_seconds": 10, "end_seconds": 20}, "fit_seconds"),
])
def test_a_wrong_option_is_refused_by_name(trailer, args, named):
    track = _one(trailer, "sixty")
    said = _call(trailer, "music_get_track", {"track_id": track["track_id"], **args})
    assert len(said) == 1
    assert named in said[0].text, said[0].text


def _segments(module) -> list:
    sixty = _one(module, "sixty")["track_id"]
    shape = _one(module, "shape")["track_id"]
    return [{"track_id": sixty, "start_seconds": 0, "end_seconds": 10},
            {"track_id": shape, "start_seconds": 13, "end_seconds": 23, "gain_db": -3},
            {"track_id": sixty, "start_seconds": 30, "end_seconds": 40}]


def test_compose_joins_three_cuts_with_crossfades(trailer, tmp_path):
    said = _call(trailer, "music_compose", {"segments": _segments(trailer),
                                            "crossfade_seconds": 2})
    out = _audio(said, tmp_path)
    assert said[1].resource.mimeType == "audio/mpeg"
    assert abs(_duration(out) - 26.0) <= 0.2
    text = said[0].text
    assert "\n" not in text
    assert "0:00.00" in text and "0:08.00" in text and "0:16.00" in text, text
    assert "Sixty" in text and "Shape" in text and "26" in text
    # the middle cut is the loud half of Shape, 3 dB down
    assert _mean_volume(out, 11, 3) > _mean_volume(out, 3, 3) + 3


def test_compose_fades_out_at_the_end_and_can_be_wav(trailer, tmp_path):
    said = _call(trailer, "music_compose", {"segments": _segments(trailer)[:1],
                                            "fade_out_seconds": 3, "format": "wav"})
    out = _audio(said, tmp_path, "one.wav")
    assert said[1].resource.mimeType == "audio/wav"
    assert abs(_duration(out) - 10.0) <= 0.2
    assert _mean_volume(out, 9.5, 0.5) < _mean_volume(out, 5, 1) - 6


def test_compose_normalizes(trailer, tmp_path):
    said = _call(trailer, "music_compose", {"segments": _segments(trailer),
                                            "normalize_lufs": -14, "fade_out_seconds": 0})
    out = _audio(said, tmp_path)
    assert abs(_integrated(out) - (-14)) <= 1.0


@pytest.mark.parametrize("change,named", [
    (lambda s: {"segments": []}, "segments"),
    (lambda s: {"segments": s * 5}, "segments"),
    (lambda s: {"segments": s, "crossfade_seconds": 6}, "crossfade_seconds"),
    (lambda s: {"segments": s, "crossfade_seconds": -1}, "crossfade_seconds"),
    (lambda s: {"segments": [{**s[0], "gain_db": 20}]}, "gain_db"),
    (lambda s: {"segments": [{**s[0], "end_seconds": 0}]}, "end_seconds"),
    (lambda s: {"segments": [{**s[0], "start_seconds": 99}]}, "start_seconds"),
    (lambda s: {"segments": s, "normalize_lufs": 3}, "normalize_lufs"),
    (lambda s: {"segments": s, "format": "flac"}, "format"),
    (lambda s: {"segments": s[:1], "fade_in_seconds": 6, "fade_out_seconds": 6}, "fade"),
])
def test_compose_refuses_a_wrong_input_by_name(trailer, change, named):
    said = _call(trailer, "music_compose", change(_segments(trailer)))
    assert len(said) == 1
    assert named in said[0].text, said[0].text


@pytest.mark.parametrize("track_id", ["../../../etc/passwd", "Tones/Long/01 - Sixty.mp3", ""])
def test_compose_takes_no_path(trailer, track_id):
    said = _call(trailer, "music_compose", {"segments": [
        {"track_id": track_id, "start_seconds": 0, "end_seconds": 5}]})
    assert len(said) == 1 and "track_id" in said[0].text


def test_compose_over_the_cap_is_refused_with_its_size(load_server, monkeypatch, trailer_library):
    monkeypatch.setenv("MUSIC_DIR", str(trailer_library))
    monkeypatch.setenv("MCP_VIDEO_CLIP_MAX_MB", "0.05")
    module = load_server("read")
    said = _call(module, "music_compose", {"segments": _segments(module)})
    assert len(said) == 1
    text = said[0].text
    assert "0.05 MB" in text and "cap" in text, text


def test_nothing_is_written_under_the_root_by_the_trailer_tools(trailer, trailer_library):
    before = _snapshot(trailer_library)
    track = _one(trailer, "sixty")["track_id"]
    _call(trailer, "music_analyze", {"track_id": track})
    _call(trailer, "music_get_track", {"track_id": track, "fit_seconds": 8, "tempo": 1.5,
                                       "normalize_lufs": -16})
    _call(trailer, "music_compose", {"segments": _segments(trailer), "normalize_lufs": -14})
    assert _snapshot(trailer_library) == before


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
