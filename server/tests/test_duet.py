# -*- coding: utf-8 -*-
"""Claude Duet's key on the public listener, and the photo tools for caller keys."""
from __future__ import annotations

import json
import logging

import pytest
from starlette.testclient import TestClient

import tree_tools
from conftest import SERVER  # noqa: F401 - conftest sets the import path
from test_callers import ADDED, CALLERS, MAIN_ONLY, _rpc
from test_clip import ASSET
from test_photos_tools import A, SIGN_IN, SIGNED_OUT, TOKEN, _library, door  # noqa: F401

DUET = "duet-secret"
URL = "/mcp?token=" + DUET


@pytest.fixture
def duet(monkeypatch):
    monkeypatch.setenv("MCP_DUET_TOKEN", DUET)


def _call(client, name, args, token=None, path=URL):
    said = _rpc(client, token, "tools/call", {"name": name, "arguments": args}, path)
    assert said.status_code == 200
    return said.json()["result"]


@pytest.mark.parametrize("mode", ["read", "full"])
def test_duet_has_a_callers_tools_on_the_public_listener(load_server, duet, mode):
    module = load_server(mode, callers=CALLERS)
    with TestClient(module.app) as client:
        by_url = _rpc(client, None, path=URL).json()["result"]["tools"]
        by_header = _rpc(client, DUET).json()["result"]["tools"]
        assert _rpc(client, "agent-secret").status_code == 401
        assert _rpc(client, None, path="/mcp?token=agent-secret").status_code == 401
        assert _rpc(client, None, path="/mcp?token=test-bearer").status_code == 401
        main = _rpc(client, "test-bearer").json()["result"]["tools"]
    with TestClient(module.private_app) as client:
        assert _rpc(client, DUET).status_code == 401
        assert _rpc(client, None, path=URL).status_code == 401
        r2d2 = _rpc(client, "agent-secret").json()["result"]["tools"]
    assert by_url == by_header == r2d2
    assert {t["name"] for t in by_url} == tree_tools.expected("read") - MAIN_ONLY | ADDED
    assert "immich_health" in {t["name"] for t in main}


def test_duet_cannot_call_the_main_ports_tools(load_server, immich, duet):
    module = load_server("full", immich_url=immich.url)
    with TestClient(module.app) as client:
        for name in ("immich_delete_album", "immich_health"):
            result = _call(client, name, {"album_id": ASSET})
            assert result["isError"] and "Unknown tool" in result["content"][0]["text"]
        tools = _rpc(client, None, path=URL).json()["result"]["tools"]
    clip = next(t for t in tools if t["name"] == "immich_get_video_clip")
    assert clip["inputSchema"]["properties"]["max_height"]["maximum"] == 720
    assert immich.seen == []


def test_duets_tickets_are_the_public_listeners(load_server, immich, duet, tmp_path, monkeypatch):
    path = tmp_path / "IMG_1.HEIC"
    path.write_bytes(b"the original")
    immich.assets[ASSET] = {"id": ASSET, "type": "IMAGE", "originalFileName": "IMG_1.HEIC"}
    immich.files[ASSET] = path
    module = load_server("full", immich_url=immich.url, callers=CALLERS, uploads=True)
    # Where an upload would go is not what is asked here, only whose ticket it is.
    monkeypatch.setattr(module, "_uploads_target", lambda filename: None)
    with TestClient(module.app) as client:
        down = json.loads(_call(client, "immich_download_ticket",
                                {"asset_id": ASSET})["content"][0]["text"])
        said = _call(client, "immich_upload_ticket",
                     {"filename": "new.jpg", "size": 3,
                      "destination": "immich", "album_name": "Film"})["content"][0]["text"]
        assert said.startswith("{"), said
        up = json.loads(said)
        assert down["download_url"].startswith("https://pc.example/hidden/download/")
        assert up["upload_url"].startswith("https://pc.example/hidden/upload/")
        got = client.get("/download/" + down["download_url"].rsplit("/", 1)[1])
        assert got.status_code == 200 and got.content == b"the original"
        sent = client.put("/upload/" + up["upload_url"].rsplit("/", 1)[1], content=b"abc")
        assert sent.status_code != 404  # the ticket was taken
        assert client.put("/upload/" + up["upload_url"].rsplit("/", 1)[1],
                          content=b"abc").status_code == 404


@pytest.mark.parametrize("token", ["test-bearer", "agent-secret", "other-secret", "sha256:" + "a" * 64,
                                   "two words"])
def test_a_duet_key_that_is_not_its_own_stops_the_start(load_server, monkeypatch, token):
    monkeypatch.setenv("MCP_DUET_TOKEN", token)
    with pytest.raises(SystemExit) as stopped:
        load_server("full", callers=CALLERS)
    assert "MCP_DUET_TOKEN" in str(stopped.value) and token not in str(stopped.value)


def test_duet_is_not_a_name_in_the_callers_setting(load_server):
    with pytest.raises(SystemExit):
        load_server("full", callers="duet=something-else")


def test_duets_key_reaches_no_log_line(load_server, duet):
    module = load_server("full")
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", (
        "POST " + URL + " x=" + DUET,), None)
    module.RedactToken().filter(record)
    assert DUET not in record.getMessage()


# ----------------------------------------------------------------- the photo tools

@pytest.fixture
def photos(immich, door, load_server, monkeypatch, duet):  # noqa: F811
    monkeypatch.setenv("PHOTOS_DOOR_URL", door.url)
    monkeypatch.setenv("PHOTOS_DOOR_TOKEN", TOKEN)
    return load_server("full", immich.url, callers=CALLERS)


def _ways(module):
    """(the caller's name, its listener, how it shows its key)."""
    return (("agent", module.private_app, {"token": "agent-secret", "path": "/mcp"}),
            ("duet", module.app, {}))


@pytest.mark.parametrize("which", [0, 1])
def test_a_caller_finds_and_brings_and_is_told_nothing_of_the_session(photos, immich, door,  # noqa: F811
                                                                      which):
    lib = _library(immich)
    name, listener, how = _ways(photos)[which]
    said = []
    with TestClient(listener) as client:
        def call(tool, args):
            result = _call(client, tool, args, **how)
            said.append(json.dumps(result))
            return result["content"]

        found = call("photos_find", {"source": "google", "query": "masha"})
        brought = call("photos_bring", {"source": "google", "ids": [A]})
        assert json.loads(found[0]["text"])["hits"] and found[1]["type"] == "image"
        assert json.loads(brought[0]["text"])["items"][0]["status"] == "uploaded"
        assert len(lib["uploads"]) == 1

        door.refuse = SIGNED_OUT
        assert json.loads(call("photos_find", {"source": "google", "query": "x"})[0]["text"]) == {
            "signed_in": False, "error": SIGN_IN}
        door.httpd.shutdown()
        door.httpd.server_close()
        assert "not running" in call("photos_find", {"source": "google", "query": "x"})[0]["text"]
        assert "not running" in call("photos_bring", {"source": "google", "ids": [A]})[0]["text"]

    for text in said:
        for secret in ("http://", "https://", "<html", "Cookie", TOKEN, door.url.split("//")[1]):
            assert secret not in text
    lines = [(e["key"], e["tool"]) for e in photos.ACCESS.entries() if e["method"] == "tools/call"]
    assert lines == [(name, t) for t in ("photos_find", "photos_bring", "photos_find",
                                         "photos_find", "photos_bring")]
