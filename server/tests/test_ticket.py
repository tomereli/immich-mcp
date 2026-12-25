# -*- coding: utf-8 -*-
"""A file from another machine: a ticket for it, and the upload the ticket opens."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from test_callers import CALLERS, _rpc
from test_clip import _call
from test_files import ALBUM, CLOUD, HOST, icloud, library, videos  # noqa: F401  fixtures

FILM = b"film" * 5000


@pytest.fixture
def server(load_server, library, videos, icloud):  # noqa: F811
    return load_server("full", immich_url=library.url, callers=CALLERS,
                       file_roots="%s=%s" % (HOST, videos), icloud="%s=%s" % (CLOUD, icloud))


@pytest.fixture
def main(server):
    with TestClient(server.app) as client:
        yield client


@pytest.fixture
def private(server):
    with TestClient(server.private_app) as client:
        yield client


def _said(server, **args):
    text = _call(server, "immich_upload_ticket", {"filename": "Film.mp4", "size": len(FILM), **args})[0].text
    return json.loads(text) if text.startswith("{") else text


def _path(server, **args):
    url = _said(server, **args)["upload_url"]
    base, _, ticket = url.rpartition("/")
    assert base == "https://pc.example/hidden/upload" and len(ticket) >= 43
    return "/upload/" + ticket


def _uploads(videos):  # noqa: F811
    folder = videos / "Uploads"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


@pytest.mark.parametrize("method", ["PUT", "POST"])
@pytest.mark.parametrize("under", ["", "/mcp"])
def test_a_file_sent_with_a_ticket_goes_where_the_ticket_says(server, main, library, videos,
                                                             icloud, method, under):
    path = _path(server, destination="both", album_name="Trip films", project="trip", kind="draft")
    said = main.request(method, under + path, content=FILM)
    assert said.status_code == 200, said.text
    said = said.json()
    file = said["files"][0]
    assert said["album_id"] == ALBUM and file["status"] == "created" and file["link"]
    assert file["path"] == HOST + r"\Uploads\Film.mp4"
    assert file["icloud"] == {"path": CLOUD + r"\Film.mp4", "status": "created"}
    assert (videos / "Uploads" / "Film.mp4").read_bytes() == FILM == (icloud / "Film.mp4").read_bytes()
    assert _uploads(videos) == ["Film.mp4"]
    rows = server.UPLOAD_LEDGER.rows()
    assert [(r["destination"], r["project"], r["kind"]) for r in rows] == [
        ("immich", "trip", "draft"), ("icloud", "trip", "draft")]


def test_a_ticket_works_once(server, main, videos):
    path = _path(server)
    assert main.put(path, content=FILM).status_code == 200
    assert main.put(path, content=FILM).status_code == 404
    # Also when the first try did not succeed.
    path = _path(server, size=10)
    assert main.put(path, content=FILM).status_code == 413
    assert main.put(path, content=b"x").status_code == 404
    assert _uploads(videos) == ["Film.mp4"]


def test_an_expired_or_an_invented_ticket_opens_nothing(server, main, videos):
    path = _path(server)
    with sqlite3.connect(server.UPLOAD_LEDGER.path) as db:
        db.execute("UPDATE tickets SET expires_at = '2026-01-01T00:00:00+00:00'")
    assert main.put(path, content=FILM).status_code == 404
    assert main.put("/upload/" + "A" * 43, content=FILM).status_code == 404
    assert _uploads(videos) == []


def test_only_put_and_post_on_a_ticket_and_every_other_path_is_a_404(server, main, private):
    path = _path(server)
    for client in (main, private):
        for method in ("GET", "HEAD", "DELETE", "PATCH", "OPTIONS"):
            assert client.request(method, path).status_code == 404, method
        for other in ("/upload", "/upload/", "/upload/short", path + "/x", "/x" + path,
                      "/upload/..%2f..%2fhealthz-aaaaaaaaaaaa", "/.well-known" + path):
            assert client.put(other, content=FILM).status_code == 404, other
    assert main.put(path, content=FILM).status_code == 200  # none of that used it up


def test_only_the_hash_of_a_ticket_is_kept_with_who_asked(server, private):
    said = _rpc(private, "agent-secret", "tools/call", {"name": "immich_upload_ticket", "arguments": {
        "filename": "Film.mp4", "size": len(FILM)}}).json()["result"]["content"][0]["text"]
    base, _, ticket = json.loads(said)["upload_url"].rpartition("/")
    assert base == "https://pc.example:8453/immich/mcp/upload"
    with open(server.UPLOAD_LEDGER.path, "rb") as fh:
        assert ticket.encode() not in fh.read()
    with server.UPLOAD_LEDGER.open() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM tickets")]
    assert [(r["caller"], r["filename"], r["private"]) for r in rows] == [("agent", "Film.mp4", 1)]

    assert private.put("/mcp/upload/" + ticket, content=FILM).status_code == 200
    assert [r["caller"] for r in server.UPLOAD_LEDGER.rows()] == ["agent"]


def test_a_ticket_opens_only_the_listener_that_gave_it(server, main, private, videos):
    path = _path(server)
    assert private.put(path, content=FILM).status_code == 404
    assert _uploads(videos) == []
    assert main.put(path, content=FILM).status_code == 200


@pytest.mark.parametrize("args, why", [
    ({"filename": "run.exe"}, "only mp4"),
    ({"filename": "../Film.mp4"}, "not a path"),
    ({"filename": "a:b.mp4"}, "Windows does not allow"),
    ({"size": 0}, "at most 2 GB"),
    ({"size": 2 * 1024 ** 3 + 1}, "at most 2 GB"),
    ({"destination": "icloud", "album_name": "x"}, "only possible in Immich"),
    ({"taken_at": "yesterday"}, "ISO 8601"),
])
def test_what_cannot_work_gets_no_ticket(server, args, why):
    assert why in _said(server, **args)
    with server.UPLOAD_LEDGER.open() as db:
        assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 0


def test_a_listener_without_an_address_gives_no_ticket(load_server, videos):  # noqa: F811
    module = load_server("full", file_roots="%s=%s" % (HOST, videos), uploads=False)
    assert "UPLOAD_URL is empty" in _said(module)


def test_more_than_the_ticket_says_is_stopped_while_it_arrives(server, main, library, videos):
    def endless():  # no Content-Length
        for _ in range(1000):
            yield b"x" * 65536

    said = main.put(_path(server, size=100_000), content=endless())
    assert said.status_code == 413 and "larger than the ticket" in said.json()["error"]
    assert _uploads(videos) == [] and library.held == {}


def test_an_empty_file_and_a_form_are_refused(server, main, videos):
    assert main.put(_path(server), content=b"").status_code == 400
    path = _path(server)
    assert main.post(path, files={"file": ("Film.mp4", FILM)}).status_code == 415
    assert _uploads(videos) == []
    assert main.post(path, content=FILM).status_code == 200


def test_a_name_that_is_taken_is_not_overwritten(server, main, library, videos):
    (videos / "Uploads").mkdir()
    (videos / "Uploads" / "Film.mp4").write_bytes(b"the first")
    said = main.put(_path(server), content=FILM).json()["files"][0]
    assert said["path"] == HOST + r"\Uploads\Film (2).mp4"
    assert (videos / "Uploads" / "Film.mp4").read_bytes() == b"the first"
    assert [r["filename"] for r in server.UPLOAD_LEDGER.rows()] == ["Film.mp4"]


def test_what_a_killed_upload_left_goes_after_a_day_and_nothing_else(server, main, videos):
    folder = videos / "Uploads"
    folder.mkdir()
    names = ["upload-%s.part" % ("a" * 32), "upload-%s.part" % ("b" * 32), "his.part"]
    for name in names:
        (folder / name).write_bytes(b"x")
    for name in (names[0], names[2]):
        os.utime(folder / name, (time.time() - 90000,) * 2)
    main.put(_path(server), content=FILM)
    assert _uploads(videos) == ["Film.mp4", "his.part", names[1]]


def test_a_ticket_reaches_no_log_line(server):
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', (
        "1.2.3.4", "PUT", "/mcp/upload/the-secret-ticket?x=1"), None)
    server.RedactToken().filter(record)
    assert "the-secret-ticket" not in record.getMessage()
