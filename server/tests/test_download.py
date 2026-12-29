# -*- coding: utf-8 -*-
"""A photo or video to another machine: a ticket for it, and the download the ticket opens."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from test_callers import CALLERS, SECOND, _rpc
from test_clip import ASSET, _call

FILM = os.urandom(300_000)
NAME = "Film 1.mov"


@pytest.fixture
def film(immich, tmp_path):
    path = tmp_path / "stored"
    path.write_bytes(FILM)
    immich.assets[ASSET] = {"id": ASSET, "type": "VIDEO", "originalFileName": NAME,
                            "originalMimeType": "video/quicktime"}
    immich.files[ASSET] = path
    return path


@pytest.fixture
def server(load_server, immich, film):
    return load_server("full", immich_url=immich.url, callers=CALLERS)


@pytest.fixture
def main(server):
    with TestClient(server.app) as client:
        yield client


@pytest.fixture
def private(server):
    with TestClient(server.private_app) as client:
        yield client


def _said(server, **args):
    text = _call(server, "immich_download_ticket", args or {"asset_id": ASSET})[0].text
    return json.loads(text) if text.startswith("{") else text


def _path(server):
    base, _, ticket = _said(server)["download_url"].rpartition("/")
    assert base == "https://pc.example/hidden/download" and len(ticket) >= 43
    return "/download/" + ticket


def _tickets(server):
    with server.UPLOAD_LEDGER.open() as db:
        return [dict(r) for r in db.execute("SELECT * FROM downloads")]


def test_the_tool_answers_with_an_address_and_no_bytes(server):
    said = _said(server)
    assert set(said) == {"download_url", "expires_at", "filename", "size", "type", "command"}
    assert (said["filename"], said["size"], said["type"]) == (NAME, len(FILM), "video/quicktime")
    assert said["command"] == 'curl -sS --fail -o "%s" "%s"' % (NAME, said["download_url"])


@pytest.mark.parametrize("under", ["", "/mcp"])
def test_a_video_over_the_answer_cap_arrives_byte_for_byte(server, main, film, under):
    data = os.urandom(21 * 1024 * 1024)
    film.write_bytes(data)
    got = main.get(under + _path(server))
    assert got.status_code == 200
    assert hashlib.sha1(got.content).digest() == hashlib.sha1(data).digest()
    assert got.headers["content-length"] == str(len(data))
    assert got.headers["content-disposition"] == "attachment; filename*=UTF-8''Film%201.mov"


def test_a_range_is_not_answered_with_a_piece(server, main):
    got = main.get(_path(server), headers={"Range": "bytes=5-9"})
    assert got.status_code == 200 and got.content == FILM


def test_used_expired_and_invented_get_one_answer(server, main):
    used, expired = _path(server), _path(server)
    assert main.get(used).status_code == 200
    with sqlite3.connect(server.UPLOAD_LEDGER.path) as db:
        db.execute("UPDATE downloads SET expires_at = '2026-01-01T00:00:00+00:00'"
                   " WHERE used_at IS NULL")
    answers = [main.get(p) for p in (used, expired, "/download/" + "A" * 43)]
    assert {a.status_code for a in answers} == {404}
    assert len({a.content for a in answers}) == 1


def test_only_get_on_a_ticket_and_every_other_path_is_a_404(server, main, private):
    path = _path(server)
    for client in (main, private):
        for method in ("HEAD", "PUT", "POST", "DELETE", "OPTIONS"):
            assert client.request(method, path).status_code == 404, method
        for other in ("/download", "/download/", "/download/short", path + "/x", "/x" + path):
            assert client.get(other).status_code == 404, other
    assert main.get(path).status_code == 200  # none of that used it up


def test_an_upload_ticket_opens_no_download_and_the_other_way_round(server, main):
    down = _path(server).rpartition("/")[2]
    up = server.UPLOAD_LEDGER.issue("a.mp4", 5, False, {}, "main port", 900)[0]
    assert main.get("/download/" + up).status_code == 404
    assert main.put("/upload/" + down, content=b"x").status_code == 404


def test_only_the_hash_of_a_ticket_is_kept_with_who_asked(server, main, private):
    said = _rpc(private, "agent-secret", "tools/call", {
        "name": "immich_download_ticket", "arguments": {"asset_id": ASSET}})
    said = said.json()["result"]["content"][0]["text"]
    base, _, ticket = json.loads(said)["download_url"].rpartition("/")
    assert base == "https://pc.example:8453/immich/mcp/download"
    with open(server.UPLOAD_LEDGER.path, "rb") as fh:
        assert ticket.encode() not in fh.read()
    row, = _tickets(server)
    assert set(row) == {"id", "hash", "asset_id", "private", "caller", "at", "expires_at", "used_at"}
    assert row["hash"] == hashlib.sha256(ticket.encode()).hexdigest()
    assert (row["asset_id"], row["caller"], row["private"]) == (ASSET, "agent", 1)
    # It opens only the listener that gave it.
    assert main.get("/download/" + ticket).status_code == 404
    assert private.get("/mcp/download/" + ticket).content == FILM


def test_a_file_is_found_by_its_name_and_never_guessed(server, immich):
    found = [immich.assets[ASSET]]
    immich.posts["/api/search/metadata"] = lambda body: {"assets": {"items": found}}
    assert _said(server, filename="film 1.MOV")["size"] == len(FILM)
    found.append({"id": SECOND, "type": "VIDEO", "originalFileName": NAME})
    said = _said(server, filename=NAME)
    assert ASSET in said and SECOND in said
    found.clear()
    assert "No asset in Immich is called" in _said(server, filename=NAME)
    assert len(_tickets(server)) == 1


@pytest.mark.parametrize("args, why", [
    ({"asset_id": SECOND}, "No such album or asset"),
    ({"asset_id": "../albums"}, "must be an id"),
    ({"asset_id": ASSET, "filename": NAME}, "exactly one"),
    ({"filename": " "}, "exactly one"),
])
def test_what_is_not_there_gets_no_ticket(server, args, why):
    assert why in _said(server, **args)
    assert _tickets(server) == []


def test_an_original_the_key_may_not_read_gets_no_ticket(server, immich):
    del immich.files[ASSET]
    assert "No such album or asset" in _said(server)
    assert _tickets(server) == []


def test_over_the_limit_is_refused_with_the_size(server, monkeypatch):
    assert server.UPLOAD_MAX_BYTES == 2 * 1024 ** 3
    monkeypatch.setattr(server, "UPLOAD_MAX_BYTES", len(FILM) - 1)
    assert "0.3 MB" in _said(server) and _tickets(server) == []


@pytest.mark.parametrize("address", ["", "https://pc.example/elsewhere"])
def test_a_listener_without_an_address_gives_no_ticket(server, monkeypatch, address):
    monkeypatch.setattr(server, "UPLOAD_URL", address)
    assert "UPLOAD_URL" in _said(server)
    assert _tickets(server) == []


@pytest.mark.parametrize("name, saved", [
    ("סרט.mp4", "סרט.mp4"),
    ('a";$(rm -rf ~)`x`%P%.mp4', "a_;_(rm -rf ~)_x__P_.mp4"),
    ("../../.bashrc", "_.._.bashrc"),
    ("-", ASSET),
    ("a\r\nSet-Cookie: x.mp4", "a__Set-Cookie_ x.mp4"),
])
def test_a_name_cannot_leave_the_command_or_the_header(server, main, immich, name, saved):
    immich.assets[ASSET]["originalFileName"] = name
    said = _said(server)
    assert said["filename"] == name
    assert ' -o "%s" "https://' % saved in said["command"]
    got = main.get("/download/" + said["download_url"].rpartition("/")[2])
    assert got.headers["content-disposition"] == "attachment; filename*=UTF-8''" + quote(saved, safe="")
    assert "set-cookie" not in got.headers


def test_immich_failing_at_the_download_is_said_and_uses_the_ticket(server, main, immich):
    path = _path(server)
    file = immich.files.pop(ASSET)
    said = main.get(path)
    assert said.status_code == 502 and "immich_download_ticket" in said.json()["error"]
    immich.files[ASSET] = file
    assert main.get(path).status_code == 404


def _fetch(app, path, send):
    """GET over bare ASGI: the test client hands a body over only once it is whole."""
    asked = False

    async def receive():
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
             "query_string": b"", "headers": [], "client": ("127.0.0.1", 1), "server": ("x", 80)}
    asyncio.run(asyncio.wait_for(app(scope, receive, send), 30))


def test_the_file_passes_through_while_immich_is_still_sending(server, immich):
    path = _path(server)
    immich.held[ASSET] = threading.Event()
    got = bytearray()

    async def send(message):
        got.extend(message.get("body", b""))
        if got:
            immich.held[ASSET].set()

    _fetch(server.app, path, send)
    assert bytes(got) == FILM


def test_a_client_that_goes_away_leaves_nothing_open(server, monkeypatch):
    path, opened = _path(server), []
    real = server._open_original

    async def noted(*args, **kwargs):
        opened.append(await real(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(server, "_open_original", noted)

    async def send(message):
        if message.get("body"):
            raise OSError("gone")

    with pytest.raises(BaseException):
        _fetch(server.app, path, send)
    (client, stored, _), = opened
    assert client.is_closed and stored.is_closed


def test_an_original_over_the_answer_cap_points_at_the_ticket(server, immich):
    immich.assets[ASSET]["exifInfo"] = {"fileSizeInByte": 50 * 1024 * 1024}
    said = _call(server, "immich_get_original", {"asset_id": ASSET})
    assert "50.0 MB" in said[0].text and "immich_download_ticket" in said[0].text


def test_a_ticket_reaches_no_log_line(server):
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', (
        "1.2.3.4", "GET", "/mcp/download/the-secret-ticket?x=1"), None)
    server.RedactToken().filter(record)
    assert "the-secret-ticket" not in record.getMessage()
