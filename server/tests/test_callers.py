# -*- coding: utf-8 -*-
"""A key per caller on the private listener: who gets in, what they are
offered, what size it comes back - and the tag and original tools."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from PIL import Image
from starlette.testclient import TestClient

import tree_tools
import verify
from conftest import SERVER
from test_clip import ASSET, _call, _ffmpeg, _probe

CALLERS = "agent=agent-secret,other=other-secret"
ADDED = {"immich_create_album", "immich_add_to_album", "immich_tag_assets",
         "immich_picker_page", "immich_catalog_pick", "immich_upload_file",
         "immich_move_file", "immich_delete_file", "immich_trash_assets",
         "cleanup_media", "immich_upload_ticket", "immich_download_ticket"}
REFUSED = {"immich_upload_image", "immich_restore_assets",
           "immich_update_album", "immich_delete_album", "immich_remove_from_album",
           "immich_sync_google_album", "immich_sync_status", "immich_catalog_write",
           "photos_find", "photos_bring"}  # they reach a signed-in Google session
MAIN_ONLY = {"immich_health"}  # reads, and says who calls: not a caller's to know
SECOND = "22222222-2222-3333-4444-555555555555"
TAG = "33333333-2222-4333-8444-555555555555"


def _rpc(client, token, method="tools/list", params=None, path="/mcp"):
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    return client.post(path, headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


# ------------------------------------------------------------------ who gets in

def test_a_caller_token_works_on_the_private_listener_only(load_server):
    module = load_server("full", callers=CALLERS)
    with TestClient(module.private_app) as client:
        assert _rpc(client, "agent-secret").status_code == 200
        assert _rpc(client, "other-secret").status_code == 200
        for wrong in ("test-bearer", "agent", "agent=agent-secret", "", None):
            assert _rpc(client, wrong).status_code == 401
    with TestClient(module.app) as client:
        assert _rpc(client, "agent-secret").status_code == 401
        assert _rpc(client, "test-bearer").status_code == 200


def test_the_private_listener_takes_no_token_from_the_url(load_server, monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_QUERY_TOKEN", "1")
    module = load_server("full", callers=CALLERS)
    with TestClient(module.private_app) as client:
        assert _rpc(client, None, path="/mcp?token=agent-secret").status_code == 401
    with TestClient(module.app) as client:
        assert _rpc(client, None, path="/mcp?token=agent-secret").status_code == 401
        assert _rpc(client, None, path="/mcp?token=test-bearer").status_code == 200


def test_removing_one_token_leaves_the_others_working(load_server):
    module = load_server("full", callers="other=other-secret")
    with TestClient(module.private_app) as client:
        assert _rpc(client, "agent-secret").status_code == 401
        assert _rpc(client, "other-secret").status_code == 200
    with TestClient(module.app) as client:
        assert _rpc(client, "test-bearer").status_code == 200


def _hashed(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def test_a_caller_known_by_its_hash_gets_in_with_the_token_and_not_with_the_hash(load_server):
    hashed = _hashed("agent-secret")
    module = load_server("full", callers=f"agent={hashed},other=other-secret")
    with TestClient(module.private_app) as client:
        assert _rpc(client, "agent-secret").status_code == 200
        assert _rpc(client, "other-secret").status_code == 200
        for wrong in (hashed, hashed[len("sha256:"):], "test-bearer"):
            assert _rpc(client, wrong).status_code == 401
    with TestClient(module.app) as client:
        for wrong in ("agent-secret", hashed):
            assert _rpc(client, wrong).status_code == 401


@pytest.mark.parametrize("callers", ["", " ", " , "])
def test_no_caller_token_means_no_second_listener(load_server, callers):
    module = load_server("full", callers=callers)
    assert module.private_app is None


@pytest.mark.parametrize("callers, port", [
    ("agent-secret", "3009"),                       # no name
    ("agent=", "3009"),                             # no token
    ("=agent-secret", "3009"),
    ("agent=agent-secret,agent=second-secret", "3009"),
    ("agent=agent-secret,other=agent-secret", "3009"),
    ("agent=test-bearer", "3009"),                  # would open the main port
    ("agent=agent secret", "3009"),
    ("agent=sha256:agent-secret", "3009"),          # not a hash
    ("agent=" + _hashed("test-bearer"), "3009"),    # would open the main port too
    ("agent=agent-secret,other=" + _hashed("agent-secret"), "3009"),
    ("agent=agent-secret", ""),
    ("agent=agent-secret", "no"),
    ("agent=agent-secret", "3000"),                 # the main port
])
def test_a_setting_that_cannot_be_honoured_stops_the_start(load_server, monkeypatch, callers, port):
    monkeypatch.delenv("PORT", raising=False)
    with pytest.raises(SystemExit) as stopped:
        load_server("full", callers=callers, private_port=port)
    said = str(stopped.value)
    assert "MCP_" in said
    for secret in ("agent-secret", "second-secret", "test-bearer", "agent secret"):
        assert secret not in said


def test_no_token_reaches_a_log_line(load_server):
    module = load_server("full", callers=CALLERS)
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', (
        "1.2.3.4", "POST", "/mcp?token=revoked&%74oken=agent-secret&x=test-bearer"), None)
    module.RedactToken().filter(record)
    said = record.getMessage()
    for secret in ("revoked", "agent-secret", "test-bearer"):
        assert secret not in said


# ------------------------------------------------------------ what they may call

@pytest.mark.parametrize("mode", ["read", "full"])
def test_a_caller_is_offered_the_read_tools_and_its_own(load_server, mode):
    module = load_server(mode, callers=CALLERS)
    with TestClient(module.private_app) as client:
        tools = _rpc(client, "agent-secret").json()["result"]["tools"]
    listed = {t["name"] for t in tools}
    assert listed == tree_tools.expected("read") - MAIN_ONLY | ADDED
    assert not listed & REFUSED


def test_a_caller_cannot_call_what_it_is_not_offered(load_server, immich):
    module = load_server("full", immich_url=immich.url, callers=CALLERS)
    assert tree_tools.expected("full") - tree_tools.expected("read") - ADDED == REFUSED
    with TestClient(module.private_app) as client:
        for name in sorted(REFUSED):
            said = _rpc(client, "agent-secret", "tools/call",
                        {"name": name, "arguments": {"asset_ids": [ASSET], "album_id": ASSET}})
            result = said.json()["result"]
            assert result["isError"] and "Unknown tool" in result["content"][0]["text"], name
    assert immich.seen == []


def test_read_mode_keeps_the_main_port_read_only(load_server):
    module = load_server("read", callers=CALLERS)
    with TestClient(module.app) as client:
        tools = _rpc(client, "test-bearer").json()["result"]["tools"]
    assert {t["name"] for t in tools} == tree_tools.expected("read")


# ------------------------------------------------------------------ what size

@pytest.fixture
def big_video(tmp_path):
    path = tmp_path / "big.mp4"
    made = _ffmpeg("-f", "lavfi", "-i", "testsrc=size=1920x1080:rate=5:duration=1",
                   "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path))
    assert made.returncode == 0, made.stderr
    return path


def _as_caller(module, name, args):
    with TestClient(module.private_app) as client:
        return _rpc(client, "agent-secret", "tools/call",
                    {"name": name, "arguments": args}).json()["result"]["content"]


@pytest.mark.parametrize("asked", [{}, {"max_height": 1080}, {"max_height": "1080"}])
def test_a_callers_clip_is_720p_at_most(load_server, immich, big_video, tmp_path, asked):
    immich.assets[ASSET] = {"id": ASSET, "type": "VIDEO", "originalFileName": "big.mp4"}
    immich.files[ASSET] = big_video
    module = load_server("full", immich_url=immich.url, callers=CALLERS)

    said = _as_caller(module, "immich_get_video_clip", {"asset_id": ASSET, **asked})

    clip = tmp_path / "clip.mp4"
    clip.write_bytes(base64.b64decode(said[1]["resource"]["blob"]))
    video = _probe(clip)["streams"][0]
    assert (video["width"], video["height"]) == (1280, 720)


def test_a_callers_frame_is_1600_px_at_most_and_the_main_ports_is_not(load_server, immich, big_video):
    immich.assets[ASSET] = {"id": ASSET, "type": "VIDEO", "originalFileName": "big.mp4"}
    immich.files[ASSET] = big_video
    module = load_server("full", immich_url=immich.url, callers=CALLERS)
    args = {"asset_id": ASSET, "timestamps": [0.2], "max_dimension": 1920}

    said = _as_caller(module, "immich_get_video_frames", args)
    assert Image.open(io.BytesIO(base64.b64decode(said[1]["data"]))).size == (1600, 900)

    said = _call(module, "immich_get_video_frames", args)
    assert Image.open(io.BytesIO(base64.b64decode(said[1].data))).size == (1920, 1080)


def test_the_caps_are_in_the_schema_a_caller_reads(load_server):
    module = load_server("full", callers=CALLERS)

    def schema(server, tool, arg):
        return next(t for t in asyncio.run(server.list_tools())
                    if t.name == tool).inputSchema["properties"][arg]

    clip = schema(module.caller_mcp, "immich_get_video_clip", "max_height")
    assert (clip["maximum"], clip["default"]) == (720, 720)
    assert schema(module.caller_mcp, "immich_get_video_frames", "max_dimension")["maximum"] == 1600
    assert schema(module.caller_mcp, "immich_get_image", "max_dimension")["maximum"] <= 1600
    assert schema(module.mcp, "immich_get_video_clip", "max_height")["maximum"] == 2160


# ------------------------------------------------------------------ tagging

def test_tagging_uses_the_tag_api_and_nothing_else(load_server, immich):
    immich.puts["/api/tags"] = lambda body: [{"id": TAG, "name": "Trip", "value": "Trip"}]
    immich.puts["/api/tags/%s/assets" % TAG] = lambda body: [
        {"id": ASSET, "success": True}, {"id": SECOND, "success": False, "error": "duplicate"}]
    module = load_server("read", immich_url=immich.url, callers=CALLERS)

    said = json.loads(_as_caller(module, "immich_tag_assets",
                                 {"tag": " Trip ", "asset_ids": [ASSET, SECOND]})[0]["text"])

    assert said["tag_id"] == TAG and said["tag"] == "Trip"
    assert [r["success"] for r in said["assets"]] == [True, False]
    assert immich.put == [("/api/tags", {"tags": ["Trip"]}),
                          ("/api/tags/%s/assets" % TAG, {"ids": [ASSET, SECOND]})]
    assert immich.posted == [] and len(immich.seen) == 2


@pytest.mark.parametrize("args", [
    {"tag": " / ", "asset_ids": [ASSET]},
    {"tag": "Trip", "asset_ids": []},
    {"tag": "Trip", "asset_ids": [ASSET, "../albums"]},
])
def test_a_tag_call_that_cannot_work_creates_no_tag(load_server, immich, args):
    module = load_server("full", immich_url=immich.url)
    said = _call(module, "immich_tag_assets", args)
    assert said[0].text.startswith("Nothing was tagged")
    assert immich.seen == []


# ------------------------------------------------------------ ids that are paths

NOT_IDS = ["../../memories/x", "../../assets", "../albums", ASSET + "/../x", ASSET + "\n", ""]


@pytest.mark.parametrize("bad", NOT_IDS)
@pytest.mark.parametrize("which", ["album_id", "asset_ids"])
def test_adding_to_an_album_takes_ids_only(load_server, immich, which, bad):
    module = load_server("full", immich_url=immich.url, callers=CALLERS)
    args = {"album_id": SECOND, "asset_ids": [ASSET]}
    args[which] = bad if which == "album_id" else [ASSET, bad]

    said = _as_caller(module, "immich_add_to_album", args)

    assert immich.seen == []
    assert "is not an %s id" % which.split("_")[0] in said[0]["text"]


def test_adding_to_an_album_sends_the_ids_it_was_given(load_server, immich):
    path = "/api/albums/%s/assets" % SECOND
    immich.puts[path] = lambda body: [{"id": ASSET, "success": True}]
    module = load_server("read", immich_url=immich.url, callers=CALLERS)

    said = _as_caller(module, "immich_add_to_album", {"album_id": SECOND, "asset_ids": [ASSET]})

    assert json.loads(said[0]["text"]) == [{"id": ASSET, "success": True}]
    assert immich.put == [(path, {"ids": [ASSET]})]


@pytest.mark.parametrize("bad", NOT_IDS)
@pytest.mark.parametrize("tool, more", [
    ("immich_get_image", {}),
    ("immich_get_asset_metadata", {}),
    ("immich_get_video_frames", {"count": 1}),
    ("immich_get_video_clip", {}),
    ("immich_get_video_transcript", {}),
])
def test_a_tool_that_reads_one_asset_takes_an_id_only(load_server, immich, tool, more, bad):
    module = load_server("read", immich_url=immich.url, callers=CALLERS)
    said = _as_caller(module, tool, {"asset_id": bad, **more})
    assert immich.seen == []
    assert "is not an asset id" in said[0]["text"]


@pytest.mark.parametrize("bad", NOT_IDS[:-1])
@pytest.mark.parametrize("tool, more", [
    ("immich_upload_image", {"image_base64": "eA==", "filename": "x.jpg"}),
    ("immich_update_album", {"name": "x"}),
    ("immich_remove_from_album", {"asset_ids": [ASSET]}),
    ("immich_delete_album", {}),
])
def test_the_main_ports_album_tools_take_an_id_only(load_server, immich, tool, more, bad):
    module = load_server("full", immich_url=immich.url)
    said = _call(module, tool, {"album_id": bad, **more})
    assert immich.seen == []
    assert "is not an album id" in said[0].text


# ------------------------------------------------------------------ originals

def _photo(tmp_path, size=3000):
    path = tmp_path / "IMG_1.HEIC"
    path.write_bytes(os.urandom(size))
    return path


@pytest.mark.parametrize("kind, mime", [("IMAGE", "image/heic"), ("VIDEO", "video/quicktime")])
def test_the_original_comes_back_byte_for_byte(load_server, immich, tmp_path, kind, mime):
    path = _photo(tmp_path)
    immich.assets[ASSET] = {"id": ASSET, "type": kind, "originalFileName": "תמונה 1.HEIC",
                            "originalMimeType": mime}
    immich.files[ASSET] = path
    module = load_server("read", immich_url=immich.url, callers=CALLERS)

    said = _as_caller(module, "immich_get_original", {"asset_id": ASSET})

    assert "תמונה 1.HEIC" in said[0]["text"]
    assert said[1]["resource"]["mimeType"] == mime
    assert base64.b64decode(said[1]["resource"]["blob"]) == path.read_bytes()


def test_an_original_is_found_by_its_file_name(load_server, immich, tmp_path):
    asset = {"id": ASSET, "type": "IMAGE", "originalFileName": "IMG_1.HEIC"}
    immich.assets[ASSET] = asset
    immich.files[ASSET] = _photo(tmp_path)
    found = [asset, {"id": SECOND, "type": "IMAGE", "originalFileName": "XIMG_1.HEIC"}]
    immich.posts["/api/search/metadata"] = lambda body: {"assets": {"items": found}}
    module = load_server("read", immich_url=immich.url)

    said = _call(module, "immich_get_original", {"filename": "img_1.heic"})
    assert base64.b64decode(said[1].resource.blob) == immich.files[ASSET].read_bytes()

    found[1]["originalFileName"] = "IMG_1.HEIC"
    said = _call(module, "immich_get_original", {"filename": "IMG_1.HEIC"})
    assert len(said) == 1 and ASSET in said[0].text and SECOND in said[0].text

    found.clear()
    said = _call(module, "immich_get_original", {"filename": "IMG_1.HEIC"})
    assert len(said) == 1 and "IMG_1.HEIC" in said[0].text


@pytest.mark.parametrize("known", [True, False])
def test_an_original_over_the_cap_is_refused_with_its_size(load_server, immich, tmp_path,
                                                           monkeypatch, known):
    monkeypatch.setenv("MCP_VIDEO_CLIP_MAX_MB", "1")
    size = 3 * 1024 * 1024
    immich.assets[ASSET] = {"id": ASSET, "type": "IMAGE", "originalFileName": "IMG_1.HEIC",
                            "exifInfo": {"fileSizeInByte": size} if known else {}}
    immich.files[ASSET] = _photo(tmp_path, size)
    module = load_server("read", immich_url=immich.url)

    said = _call(module, "immich_get_original", {"asset_id": ASSET})

    assert len(said) == 1 and "3.0 MB" in said[0].text and "1 MB" in said[0].text
    if known:
        assert not any(p.endswith("/original") for p in immich.seen)


@pytest.mark.parametrize("args", [
    {}, {"asset_id": ASSET, "filename": "IMG_1.HEIC"}, {"asset_id": "../api-keys?x="},
    {"asset_id": "../../memories/x"}, {"asset_id": "../../assets"}])
def test_an_original_needs_one_real_name(load_server, immich, args):
    module = load_server("read", immich_url=immich.url)
    said = _call(module, "immich_get_original", args)
    assert len(said) == 1 and said[0].type == "text"
    assert immich.seen == []


# ------------------------------------------------------------ the real process

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("callers", [CALLERS, ""])
def test_the_process_opens_the_second_port_only_for_callers(tmp_path, callers):
    main, private = _free_port(), _free_port()
    env = dict(os.environ, IMMICH_API_KEY="k", MCP_BEARER_TOKEN="test-bearer", MCP_MODE="full",
               IMMICH_URL="http://127.0.0.1:9", PORT=str(main), MCP_PRIVATE_PORT=str(private),
               MCP_CALLER_TOKENS=callers, MCP_ALLOW_QUERY_TOKEN="1")
    log = tmp_path / "server.log"

    def ask(port, token):
        return httpx.post(
            "http://127.0.0.1:%d/mcp?token=revoked-secret" % port, timeout=10,
            headers={"Authorization": "Bearer " + token,
                     "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).status_code

    with open(log, "wb") as out:
        proc = subprocess.Popen([sys.executable, str(SERVER)], env=env, stdout=out, stderr=out)
        try:
            deadline = time.monotonic() + 60
            for port in (main, private) if callers else (main,):
                while True:
                    try:
                        ask(port, "x")
                        break
                    except httpx.ConnectError:
                        assert proc.poll() is None and time.monotonic() < deadline, log.read_text()
                        time.sleep(0.2)
            assert ask(main, "test-bearer") == 200
            assert ask(main, "agent-secret") == 401
            if callers:
                assert ask(private, "agent-secret") == 200
                assert ask(private, "test-bearer") == 401
                listener = "http://127.0.0.1:%d" % private
                keys = {"agent": "agent-secret", "other": "other-secret"}
                door = verify.Server(listener, "test-bearer")
                assert verify.check_answers(door, keys, 200) == ""
                assert verify.check_answers(door, {"the main token": "test-bearer"}, 401) == ""
                assert verify.check_not_offered(listener, keys, door.http) == ""
            else:
                with pytest.raises(httpx.ConnectError):
                    ask(private, "agent-secret")
        finally:
            # One SIGTERM stops both listeners, well before docker would kill it.
            proc.terminate()
            try:
                proc.wait(timeout=9)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
    said = log.read_text(errors="replace")
    assert "POST /mcp" in said
    for secret in ("agent-secret", "other-secret", "test-bearer", "revoked-secret"):
        assert secret not in said
