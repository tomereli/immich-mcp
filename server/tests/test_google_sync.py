# -*- coding: utf-8 -*-
"""immich_sync_google_album: the listing parser on recorded page shapes, the host
guard on every hop, and a sync against a fake Google and a fake Immich.

Google is an httpx.MockTransport here and Immich the loopback fake from
conftest; nothing in this file reaches the internet.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PAGE = (FIXTURES / "google_share_page.html").read_text(encoding="utf-8")
BATCH = (FIXTURES / "google_batchexecute.txt").read_text(encoding="utf-8")
BATCH_CHUNKED = (FIXTURES / "google_batchexecute_chunked.txt").read_text(encoding="utf-8")

SHORT = "https://photos.app.goo.gl/AbCdEf123"
SHARE = "https://photos.google.com/share/AF1QipAlbum123?key=SECRETKEY"
ALBUM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TITLE = "Masha 40 · from friends"

PHOTO_A = "AF1QipNphotoAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
VIDEO_B = "AF1QipNvideoBbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
PHOTO_C = "AF1QipNphotoCccccccccccccccccccccccccccccccc"
BYTES = {"AP1GczPhotoA=d": b"photo A bytes", "AP1GczVideoB=dv": b"video B bytes",
         "AP1GczPhotoC=d": b"photo C bytes"}


class FakeGoogle:
    """A share link that redirects to the album, the album page, its one further
    page, and the three files. `routes` can be overridden per test."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.routes = {
            ("GET", SHORT): lambda r: httpx.Response(302, headers={"location": SHARE}),
            ("GET", SHARE): lambda r: httpx.Response(200, text=PAGE),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if (request.method, url) in self.routes:
            return self.routes[(request.method, url)](request)
        if request.method == "POST" and url.startswith(
                "https://photos.google.com/_/PhotosUi/data/batchexecute"):
            return httpx.Response(200, text=BATCH)
        tail = url.rsplit("/", 1)[-1]
        if request.url.host == "lh3.googleusercontent.com" and tail in BYTES:
            kind = "video/mp4" if tail.endswith("=dv") else "image/jpeg"
            name = "VID_B.mp4" if kind == "video/mp4" else "IMG_%s.jpg" % tail[11]
            return httpx.Response(200, content=BYTES[tail], headers={
                "content-type": kind,
                "content-disposition": 'attachment; filename="%s"' % name})
        return httpx.Response(404)

    @property
    def media(self) -> list[str]:
        return [str(r.url) for r in self.requests if "googleusercontent" in r.url.host]


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def server(immich, load_server, monkeypatch, tmp_path, google):
    monkeypatch.setenv("GOOGLE_SYNC_STATE", str(tmp_path / "google-albums.json"))
    module = load_server("full", immich.url)
    module._google_transport = httpx.MockTransport(google.handler)
    return module


def _call(coro):
    said = asyncio.run(coro)
    try:
        return json.loads(said)
    except (json.JSONDecodeError, TypeError):
        return said


def _library(immich):
    """Immich holds photo A from a phone backup (same moment, no download needed)
    and photo C's exact bytes (found by checksum). Video B is new."""
    albums: list[dict] = []
    filed: set = set()
    uploads: list[bytes] = []
    photo_a_at = "2013-06-15T10:00:00Z"

    def search(body):
        hit = (body.get("type") == "IMAGE"
               and body["takenAfter"] <= photo_a_at <= body["takenBefore"])
        items = [{"id": "imm-A", "type": "IMAGE"}] if hit else []
        return {"assets": {"items": items, "nextPage": None}}

    def check(body):
        out = []
        for a in body["assets"]:
            if a["checksum"] == hashlib.sha1(BYTES["AP1GczPhotoC=d"]).hexdigest():
                out.append({"id": a["id"], "action": "reject", "reason": "duplicate",
                            "assetId": "imm-C"})
            else:
                out.append({"id": a["id"], "action": "accept"})
        return {"results": out}

    def upload(body):
        uploads.append(body["multipart"])
        return {"id": "imm-B", "status": "created"}

    def create(body):
        albums.append({"id": ALBUM, "albumName": body["albumName"], "assetCount": 0})
        return albums[-1]

    def file_into(body):
        filed.update(body["ids"])
        return [{"id": i, "success": True} for i in body["ids"]]

    immich.posts["/api/search/metadata"] = search
    immich.posts["/api/assets/bulk-upload-check"] = check
    immich.posts["/api/assets"] = upload
    immich.posts["/api/albums"] = create
    immich.gets["/api/albums"] = lambda q: albums
    immich.gets["/api/albums/%s" % ALBUM] = lambda q: {**albums[0], "assetCount": len(filed)}
    immich.puts["/api/albums/%s/assets" % ALBUM] = file_into
    return {"uploads": uploads, "filed": filed, "albums": albums}


# ------------------------------------------------------------------- the parser


def test_share_page_gives_items_token_title_and_session(load_server):
    module = load_server("read")
    page = module._parse_share_page(PAGE)
    assert [i["google_id"] for i in page["items"]] == [PHOTO_A, VIDEO_B]
    assert page["token"] == "CAEaJjAxMjM0NTY3ODk"
    assert page["title"] == TITLE
    assert page["f_sid"] == "-4242424242424242424"
    assert page["bl"] == "boq_photosuiserver_20261201.06_p0"
    photo, video = page["items"]
    assert photo == {"google_id": PHOTO_A,
                     "base_url": "https://lh3.googleusercontent.com/pw/AP1GczPhotoA",
                     "width": 4032, "height": 3024, "taken_ms": 1371290400000,
                     "tz_offset_ms": 10800000, "video": False}
    assert video["video"] is True


@pytest.mark.parametrize("text", [BATCH, BATCH_CHUNKED], ids=["plain", "chunked"])
def test_next_page_answer_gives_items_and_the_end(load_server, text):
    module = load_server("read")
    items, token = module._parse_batchexecute(text)
    assert [i["google_id"] for i in items] == [PHOTO_C]
    assert token is None


def test_a_page_without_album_data_is_said_plainly(load_server):
    module = load_server("read")
    with pytest.raises(module.GoogleRefused, match="no album data"):
        module._parse_share_page("<html>Sign in to continue</html>")


def test_capture_time_carries_googles_offset(load_server):
    module = load_server("read")
    item = {"taken_ms": 1371299400000, "tz_offset_ms": 10800000}
    assert module._google_when(item) == "2013-06-15T15:30:00+03:00"


# -------------------------------------------------------------------- the guard


@pytest.mark.parametrize("url", [
    "https://example.com/share/x?key=y",
    "http://photos.google.com/share/x?key=y",
    "https://photos.google.com.evil.example/share/x?key=y",
    "https://evil.example@photos.google.com/share/x?key=y",
    "https://photos.google.com:8443/share/x?key=y",
    "https://lh3.googleusercontent.com/pw/abc",
    "https://goo.gl/abc",
    "file:///etc/passwd",
    "not a url",
])
def test_a_non_google_url_is_refused_before_any_request(server, google, immich, url):
    said = _call(server.immich_sync_google_album(url=url))
    assert isinstance(said, str) and said.startswith("Refused")
    assert google.requests == []
    assert immich.seen == []


def test_a_redirect_off_google_is_not_followed(server, google, immich):
    google.routes[("GET", SHORT)] = lambda r: httpx.Response(
        302, headers={"location": "https://collector.example/share/x?key=y"})

    said = _call(server.immich_sync_google_album(url=SHORT))

    assert said.startswith("Refused") and "collector.example" in said
    assert [str(r.url) for r in google.requests] == [SHORT]
    assert immich.seen == []


def test_a_middle_hop_off_google_stops_even_when_it_would_come_back(server, google, immich):
    hop2 = "https://photos.app.goo.gl/second"
    google.routes[("GET", SHORT)] = lambda r: httpx.Response(302, headers={"location": hop2})
    google.routes[("GET", hop2)] = lambda r: httpx.Response(
        301, headers={"location": "https://bounce.example/?to=" + SHARE})

    said = _call(server.immich_sync_google_album(url=SHORT))

    assert said.startswith("Refused") and "bounce.example" in said
    assert [str(r.url) for r in google.requests] == [SHORT, hop2]


def test_a_share_link_that_ends_off_the_album_host_is_refused(server, google):
    google.routes[("GET", SHORT)] = lambda r: httpx.Response(200, text=PAGE)

    said = _call(server.immich_sync_google_album(url=SHORT))

    assert said.startswith("Refused") and "photos.google.com" in said


def test_a_media_redirect_off_google_is_not_fetched(server, google, immich):
    _library(immich)
    target = "https://lh3.googleusercontent.com/pw/AP1GczVideoB=dv"
    google.routes[("GET", target)] = lambda r: httpx.Response(
        302, headers={"location": "https://cdn.example/video.mp4"})

    said = _call(server.immich_sync_google_album(url=SHORT))

    assert said["uploaded"] == 0
    assert said["failed"][0]["google_id"] == VIDEO_B
    assert "cdn.example" in said["failed"][0]["error"]
    assert not any("cdn.example" in str(r.url) for r in google.requests)


# ---------------------------------------------------------------------- the sync


def test_sync_dedups_uploads_the_new_and_files_the_album(server, google, immich):
    lib = _library(immich)

    said = _call(server.immich_sync_google_album(url=SHORT))

    assert {k: said[k] for k in ("album_id", "album_name", "google_items",
                                 "already_in_immich", "uploaded", "album_count",
                                 "new_asset_ids")} == {
        "album_id": ALBUM, "album_name": TITLE, "google_items": 3,
        "already_in_immich": 2, "uploaded": 1, "album_count": 3,
        "new_asset_ids": ["imm-B"]}
    # Photo A matched by its moment, so its file was never downloaded.
    assert sorted(google.media) == [
        "https://lh3.googleusercontent.com/pw/AP1GczPhotoC=d",
        "https://lh3.googleusercontent.com/pw/AP1GczVideoB=dv"]
    assert lib["filed"] == {"imm-A", "imm-B", "imm-C"}
    # The paging call carries the session values and the album's key.
    batch = next(r for r in google.requests if r.method == "POST")
    assert batch.url.params["rpcids"] == "snAcKc"
    assert batch.url.params["source-path"] == "/share/AF1QipAlbum123"
    assert batch.url.params["f.sid"] == "-4242424242424242424"
    assert batch.url.params["bl"] == "boq_photosuiserver_20261201.06_p0"
    form = httpx.QueryParams(batch.content.decode())
    rpc = json.loads(form["f.req"])[0][0]
    assert rpc[0] == "snAcKc"
    assert json.loads(rpc[1]) == ["AF1QipAlbum123", "CAEaJjAxMjM0NTY3ODk", None, "SECRETKEY"]


def test_a_video_comes_in_as_a_video_with_its_date(server, google, immich):
    lib = _library(immich)

    _call(server.immich_sync_google_album(url=SHORT))

    [body] = lib["uploads"]
    assert b'filename="VID_B.mp4"' in body and b"Content-Type: video/mp4" in body
    assert b"2013-06-15T15:30:00+03:00" in body
    assert b"google-photos-shared-albums" in body
    assert b"gphotos-" + VIDEO_B[:24].encode() in body
    searched = [b for p, b in immich.posted if p == "/api/search/metadata"]
    assert {"VIDEO", "IMAGE"} == {b["type"] for b in searched}


def test_syncing_twice_downloads_and_uploads_nothing_the_second_time(server, google, immich):
    lib = _library(immich)

    async def twice():
        first = json.loads(await server.immich_sync_google_album(url=SHORT))
        fetched = len(google.media)
        searched = len([p for p, _ in immich.posted if p == "/api/search/metadata"])
        second = json.loads(await server.immich_sync_google_album(url=SHORT))
        return first, fetched, searched, second

    first, fetched, searched, second = asyncio.run(twice())

    assert first["uploaded"] == 1
    assert second["uploaded"] == 0 and second["new_asset_ids"] == []
    assert second["already_in_immich"] == 3 and second["album_count"] == 3
    assert len(google.media) == fetched
    assert len(lib["uploads"]) == 1
    # Known items are not even looked up again.
    assert len([p for p, _ in immich.posted if p == "/api/search/metadata"]) == searched


def test_without_a_url_every_remembered_album_is_synced_again(server, google, immich, tmp_path):
    _library(immich)
    _call(server.immich_sync_google_album(url=SHORT, album_name=TITLE))
    remembered = json.loads((tmp_path / "google-albums.json").read_text(encoding="utf-8"))
    assert remembered["albums"]["AF1QipAlbum123"]["url"] == SHORT
    google.requests.clear()

    said = _call(server.immich_sync_google_album())

    assert [a["album_name"] for a in said["albums"]] == [TITLE]
    assert said["albums"][0]["uploaded"] == 0
    assert str(google.requests[0].url) == SHORT


def test_without_a_url_and_nothing_remembered_it_says_so(server, google):
    said = _call(server.immich_sync_google_album())
    assert "nothing to re-sync" in said
    assert google.requests == []


def test_a_slow_sync_hands_back_a_job_the_status_tool_reads(server, google, immich, monkeypatch):
    _library(immich)
    monkeypatch.setattr(server, "GOOGLE_SYNC_WAIT_SECONDS", 0)

    async def run():
        started = json.loads(await server.immich_sync_google_album(url=SHORT))
        await server._sync_jobs[started["job_id"]]["task"]
        status = json.loads(await server.immich_sync_status(job_id=started["job_id"]))
        listing = json.loads(await server.immich_sync_status())
        return started, status, listing

    started, status, listing = asyncio.run(run())

    assert started["status"] in ("queued", "running")
    assert status["status"] == "done"
    assert status["result"]["uploaded"] == 1
    assert [j["job_id"] for j in listing["jobs"]] == [started["job_id"]]
    assert listing["remembered_albums"][0]["items_known"] == 3


def test_an_unknown_job_is_said_plainly(server):
    said = asyncio.run(server.immich_sync_status(job_id="nope"))
    assert "No sync job" in said


# ----------------------------------------------------------------- registration


def _listed(module) -> set:
    return {tool.name for tool in asyncio.run(module.mcp.list_tools())}


def test_read_mode_has_whats_new_and_no_sync(load_server):
    listed = _listed(load_server("read"))
    assert "immich_whats_new" in listed
    assert "immich_sync_google_album" not in listed
    assert "immich_sync_status" not in listed


def test_full_mode_has_both(load_server):
    listed = _listed(load_server("full"))
    assert {"immich_whats_new", "immich_sync_google_album", "immich_sync_status"} <= listed
