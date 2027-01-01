# -*- coding: utf-8 -*-
"""photos_find and photos_bring against a pretend photos door and a fake Immich."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import pytest
from PIL import Image

TOKEN = "door-secret"
ALBUM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
A, B, C = "AF1QipPhotoA", "AF1QipVideoB", "AF1QipPhotoC"
SIGN_IN = "Google Photos is not signed in on the PC"
SIGNED_OUT = {"error": SIGN_IN, "code": "sign-in", "signed_in": False}


def _picture() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "red").save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


HITS = [{"id": A, "taken_at": "2026-12-18T19:30:00+02:00", "type": "photo", "picture": _picture()},
        {"id": B, "taken_at": "2026-12-18T19:31:00+02:00", "type": "video", "picture": _picture()},
        {"id": C, "taken_at": "2026-12-18T19:32:00+02:00", "type": "photo", "picture": None}]


class FakeDoor:
    def __init__(self):
        self.asked: list[tuple[str, dict]] = []
        self.hits, self.more = HITS, False
        self.files = {A: ("IMG_A.HEIC", b"bytes of A"), B: ("IMG_B.MOV", b"bytes of B"),
                      C: ("IMG_C.JPG", b"bytes of C")}
        self.refuse = None
        self.hold = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401, {"error": "no token", "code": "token"})
                fake.asked.append((self.path, body))
                if fake.refuse:
                    return self._send(409, fake.refuse)
                if self.path == "/find":
                    return self._send(200, {"hits": fake.hits[body["skip"]:][:body["max"]], "more": fake.more})
                if fake.hold:
                    fake.hold.wait(10)
                if body["id"] not in fake.files:
                    return self._send(409, {"error": "Google did not start the download.",
                                            "code": "item"})
                name, data = fake.files[body["id"]]
                self.send_response(200)
                self.send_header("X-Name", quote(name))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send(self, code, said):
                raw = json.dumps(said).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def fetched(self):
        return [body["id"] for path, body in self.asked if path == "/fetch"]


@pytest.fixture
def door():
    fake = FakeDoor()
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()


@pytest.fixture
def server(immich, door, load_server, monkeypatch):
    monkeypatch.setenv("PHOTOS_DOOR_URL", door.url)
    monkeypatch.setenv("PHOTOS_DOOR_TOKEN", TOKEN)
    return load_server("full", immich.url)


def _library(immich, held_moments=(), held_bytes=()):
    """held_moments: (type, UTC time) pairs and held_bytes: files Immich already has."""
    state = {"uploads": [], "filed": [], "albums": []}

    def search(body):
        fits = [n for n, (kind, at) in enumerate(held_moments)
                if kind == body["type"] and body["takenAfter"] <= at <= body["takenBefore"]]
        return {"assets": {"items": [{"id": "held-%d" % n} for n in fits], "nextPage": None}}

    def check(body):
        sums = [hashlib.sha1(b).hexdigest() for b in held_bytes]
        return {"results": [
            {"id": a["id"], "action": "reject", "assetId": "same-%d" % sums.index(a["checksum"])}
            if a["checksum"] in sums else {"id": a["id"], "action": "accept"}
            for a in body["assets"]]}

    def upload(body):
        state["uploads"].append(body["multipart"])
        return {"id": "new-%d" % len(state["uploads"]), "status": "created"}

    def create(body):
        state["albums"].append({"id": ALBUM, "albumName": body["albumName"]})
        return state["albums"][-1]

    def into(body):
        state["filed"] += body["ids"]
        return [{"id": i, "success": True} for i in body["ids"]]

    immich.posts.update({"/api/search/metadata": search, "/api/assets": upload,
                         "/api/assets/bulk-upload-check": check, "/api/albums": create})
    immich.gets["/api/albums"] = lambda q: state["albums"]
    immich.puts["/api/albums/%s/assets" % ALBUM] = into
    return state


def _find(server, **args):
    return asyncio.run(server.photos_find(**{"source": server.PhotoSource.GOOGLE,
                                             "query": "masha", **args}))


def _bring(server, ids, find=True, **args):
    async def both():
        if find:
            await server.photos_find(source=server.PhotoSource.GOOGLE, query="masha")
        return await server.photos_bring(source=server.PhotoSource.GOOGLE, ids=ids, **args)

    said = asyncio.run(both())
    try:
        return json.loads(said)
    except ValueError:
        return said


# ------------------------------------------------------------------------- find

def test_find_lists_the_hits_and_shows_them_numbered(server, immich, door):
    _library(immich, held_moments=[("IMAGE", "2026-12-18T17:30:00.400000Z")])

    text, sheet = _find(server, date_from="2026-12-18", date_to="2026-12-18", max=3)

    said = json.loads(text.text)
    assert said["hits"] == [
        {"n": 1, "id": A, "taken_at": "2026-12-18T19:30:00+02:00", "type": "photo",
         "in_immich": "held-0"},
        {"n": 2, "id": B, "taken_at": "2026-12-18T19:31:00+02:00", "type": "video",
         "in_immich": None},
        {"n": 3, "id": C, "taken_at": "2026-12-18T19:32:00+02:00", "type": "photo",
         "in_immich": None}]
    assert door.asked == [("/find", {"source": "google", "query": "masha", "max": 3, "skip": 0,
                                     "date_from": "2026-12-18", "date_to": "2026-12-18"})]
    assert sheet.mimeType == "image/jpeg"
    img = Image.open(io.BytesIO(base64.b64decode(sheet.data)))
    assert img.getpixel((img.width // 4, img.height // 4))[0] > 200  # the first cell is its picture


def test_the_next_hits_are_asked_for_and_can_be_brought(server, immich, door):
    _library(immich)
    said = json.loads(_find(server, max=2, skip=2)[0].text)
    assert [(h["n"], h["id"]) for h in said["hits"]] == [(1, C)]
    assert door.asked[0][1]["skip"] == 2
    assert _bring(server, [C], find=False)["items"][0]["status"] == "uploaded"


def test_a_video_at_that_second_is_not_the_photo(server, immich):
    _library(immich, held_moments=[("VIDEO", "2026-12-18T17:30:00Z")])
    said = json.loads(_find(server)[0].text)
    assert said["hits"][0]["in_immich"] is None


def test_nothing_found_has_no_picture(server, immich, door):
    door.hits = []
    [text] = _find(server)
    assert json.loads(text.text)["hits"] == []


@pytest.mark.parametrize("source, args, says", [
    ("google", {"query": None}, "query or a date"),
    ("icloud", {"query": "masha", "date_from": "2026-12-18"}, "only by date"),
    ("icloud", {"query": None}, "date_from"),
    ("google", {"date_from": "18.12"}, "date_from"),
    ("google", {"date_from": "2026-12-19", "date_to": "2026-12-18"}, "after"),
])
def test_what_cannot_be_searched_is_refused_and_the_door_is_not_asked(server, door, source, args, says):
    [text] = _find(server, **{"source": server.PhotoSource(source), **args})
    assert says in text.text
    assert door.asked == []


def test_an_expired_session_is_one_sentence(server, immich, door):
    door.refuse = SIGNED_OUT
    [text] = _find(server)
    assert json.loads(text.text) == {"signed_in": False, "error": SIGN_IN}


def test_a_late_door_is_its_own_sentence_with_the_step(server, immich, door):
    late = "The photos door timed out on the PC at the step: search."
    door.refuse = {"error": late, "code": "browser"}
    [text] = _find(server)
    assert text.text == late


def test_no_door_says_so(load_server, monkeypatch):
    monkeypatch.delenv("PHOTOS_DOOR_URL", raising=False)
    [text] = _find(load_server("full"))
    assert "not set up" in text.text

    monkeypatch.setenv("PHOTOS_DOOR_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("PHOTOS_DOOR_TOKEN", TOKEN)
    [text] = _find(load_server("full"))
    assert "not running" in text.text and TOKEN not in text.text


# ------------------------------------------------------------------------ bring

def test_bring_uploads_the_new_and_names_what_was_there(server, immich, door):
    lib = _library(immich, held_moments=[("IMAGE", "2026-12-18T17:30:00Z")],
                   held_bytes=[b"bytes of C"])

    said = _bring(server, [A, B, C], album="Film")

    assert said["items"] == [
        {"id": A, "status": "already there", "asset_id": "held-0"},
        {"id": B, "status": "uploaded", "asset_id": "new-1"},
        {"id": C, "status": "already there", "asset_id": "same-0"}]
    assert said["album_id"] == ALBUM and said["album_name"] == "Film"
    assert door.fetched == [B, C]  # A is known by its moment, so it is not downloaded
    [upload] = lib["uploads"]
    assert b'filename="IMG_B.MOV"' in upload and b"bytes of B" in upload
    assert b"2026-12-18T19:31:00+02:00" in upload
    assert sorted(lib["filed"]) == ["held-0", "new-1", "same-0"]


def test_one_that_fails_does_not_lose_the_others(server, immich, door):
    lib = _library(immich)
    del door.files[A]
    said = _bring(server, [A, C])
    assert said["items"][0] == {"id": A, "status": "failed",
                                "error": "Google did not start the download."}
    assert said["items"][1]["status"] == "uploaded"
    assert len(lib["uploads"]) == 1 and lib["albums"] == []


def test_two_of_a_burst_are_both_brought(server, immich, door):
    """The second is within a second of the first, which this very call uploads."""
    door.hits = [HITS[0], {**HITS[2], "taken_at": HITS[0]["taken_at"]}]
    held = []
    lib = _library(immich, held_moments=held)
    upload = immich.posts["/api/assets"]

    def uploads(body):
        held.append(("IMAGE", "2026-12-18T17:30:00Z"))
        return upload(body)

    immich.posts["/api/assets"] = uploads
    said = _bring(server, [A, C])
    assert [i["status"] for i in said["items"]] == ["uploaded", "uploaded"]
    assert len(lib["uploads"]) == 2


def test_a_live_photo_arrives_as_a_photo_with_its_motion(server, immich, door):
    lib = _library(immich)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../IMG_A.HEIC", b"the still")
        z.writestr("IMG_A.MOV", b"the motion")
    door.files[A] = ("IMG_A.zip", buf.getvalue())

    said = _bring(server, [A])

    assert said["items"] == [{"id": A, "status": "uploaded", "asset_id": "new-2"}]
    motion, still = lib["uploads"]
    assert b"the motion" in motion and b"livePhotoVideoId" not in motion
    assert b"the still" in still and b'filename="IMG_A.HEIC"' in still
    assert b"livePhotoVideoId" in still and b"new-1" in still


def test_an_id_no_search_returned_is_refused(server, immich, door):
    _library(immich)
    said = _bring(server, [A], find=False)
    assert "photos_find" in said
    assert door.fetched == []


def test_a_session_that_expires_before_anything_came_is_one_sentence(server, immich, door):
    _library(immich)

    async def both():
        await server.photos_find(source=server.PhotoSource.GOOGLE, query="masha")
        door.refuse = SIGNED_OUT
        return await server.photos_bring(source=server.PhotoSource.GOOGLE, ids=[A, B])

    assert asyncio.run(both()) == SIGN_IN
    assert door.fetched == [A]  # the second is not even tried


def test_a_slow_download_goes_on_and_the_same_call_reads_it(server, immich, door, monkeypatch):
    lib = _library(immich)
    monkeypatch.setattr(server, "PHOTOS_WAIT_SECONDS", 0.2)
    door.hold = threading.Event()

    async def run():
        google = server.PhotoSource.GOOGLE
        await server.photos_find(source=google, query="masha")
        first = json.loads(await server.photos_bring(source=google, ids=[A]))
        door.hold.set()
        monkeypatch.setattr(server, "PHOTOS_WAIT_SECONDS", 10)
        return first, json.loads(await server.photos_bring(source=google, ids=[A]))

    first, second = asyncio.run(run())
    assert first["status"] == "running" and "same" in first["next"]
    assert second["items"][0]["status"] == "uploaded"
    assert door.fetched == [A] and len(lib["uploads"]) == 1


def test_nothing_brought_may_later_be_trashed_as_an_upload_of_ours(server, immich):
    _library(immich)
    _bring(server, [B])
    assert not server.UPLOAD_LEDGER.ours("immich", "new-1")


def test_the_icloud_side_uploads_with_the_files_own_time(server, immich, door):
    lib = _library(immich)
    at = datetime(2026, 12, 18, 17, 40, tzinfo=timezone.utc).isoformat()
    door.hits = [{"id": "IMG_9.HEIC", "taken_at": at, "type": "photo", "picture": None}]
    door.files["IMG_9.HEIC"] = ("IMG_9.HEIC", b"nine")

    async def both():
        icloud = server.PhotoSource.ICLOUD
        await server.photos_find(source=icloud, date_from="2026-12-18", date_to="2026-12-18")
        return json.loads(await server.photos_bring(source=icloud, ids=["IMG_9.HEIC"]))

    assert asyncio.run(both())["items"][0]["status"] == "uploaded"
    assert door.asked[-1] == ("/fetch", {"source": "icloud", "id": "IMG_9.HEIC"})
    assert at.encode() in lib["uploads"][0]
