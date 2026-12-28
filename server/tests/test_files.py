# -*- coding: utf-8 -*-
"""Files on this machine: uploaded to an album, moved and deleted, and never
outside the folders FILE_ROOTS names - and an asset to Immich's trash."""
from __future__ import annotations

import errno
import hashlib
import json
import os

import pytest
from starlette.testclient import TestClient

import folders
from test_callers import CALLERS, SECOND, _as_caller, _rpc
from test_clip import ASSET, _call

ALBUM = "44444444-2222-4333-8444-555555555555"
HOST = r"C:\Users\Me\Videos"
CLOUD = r"C:\Users\Me\Pictures\iCloud Photos\Photos"
ALBUM_ASSETS = "/api/albums/%s/assets" % ALBUM
CHECK = "/api/assets/bulk-upload-check"


@pytest.fixture
def videos(tmp_path):
    root = tmp_path / "videos"
    (root / "Trip").mkdir(parents=True)
    (root / "Trip" / "Trailer one.mp4").write_bytes(b"trailer" * 1000)
    (tmp_path / "secret.mp4").write_bytes(b"not his videos")
    return root


@pytest.fixture
def library(immich):
    """An Immich that keeps what is uploaded by its checksum."""
    immich.held = {}
    immich.albums = [{"id": ALBUM, "albumName": "Trip films"}]

    def check(body):
        said = []
        for asset in body["assets"]:
            held = immich.held.get(asset["checksum"])
            said.append({"id": asset["id"], "action": "reject", "reason": "duplicate",
                         "assetId": held["id"], "isTrashed": held.get("trashed", False)}
                        if held else {"id": asset["id"], "action": "accept"})
        return {"results": said}

    def upload(body):
        content = body["multipart"].split(b'name="assetData"')[1].split(b"\r\n\r\n", 1)[1]
        content = content.split(b"\r\n--")[0]
        new = "%08d-2222-3333-4444-555555555555" % (len(immich.held) + 1)
        immich.held[hashlib.sha1(content).hexdigest()] = {"id": new, "bytes": content}
        return {"id": new, "status": "created"}

    def make_album(body):
        immich.albums.append({"id": SECOND, "albumName": body["albumName"]})
        return immich.albums[-1]

    immich.posts.update({CHECK: check, "/api/assets": upload, "/api/albums": make_album})
    immich.gets["/api/albums"] = lambda query: immich.albums
    immich.gets["/api/server/config"] = lambda query: {"externalDomain": "https://photos.example/"}
    for album in (ALBUM, SECOND):
        immich.puts["/api/albums/%s/assets" % album] = lambda body: [
            {"id": i, "success": True} for i in body["ids"]]
    return immich


@pytest.fixture
def icloud(tmp_path):
    folder = tmp_path / "icloud"
    folder.mkdir()
    (folder / "IMG_1.mp4").write_bytes(b"he shot this")
    return folder


@pytest.fixture
def server(load_server, library, videos, icloud):
    return load_server("full", immich_url=library.url, callers=CALLERS,
                       file_roots="%s=%s" % (HOST, videos), icloud="%s=%s" % (CLOUD, icloud))


def _upload(module, **args):
    text = _call(module, "immich_upload_file", {"album_name": "trip films", **args})[0].text
    return json.loads(text) if text.startswith("{") else text


def _uploads(immich):
    return [body["multipart"] for path, body in immich.posted if path == "/api/assets"]


# ------------------------------------------------------------------ uploading

def test_a_file_is_uploaded_into_the_album_and_comes_back_with_a_link(server, library, videos):
    os.utime(videos / "Trip" / "Trailer one.mp4", (1767225600, 1767225600))
    said = _upload(server, path=HOST + r"\Trip\Trailer one.mp4")

    new = "00000001-2222-3333-4444-555555555555"
    assert said == {"album_id": ALBUM, "album_name": "Trip films", "files": [{
        "path": HOST + r"\Trip\Trailer one.mp4", "asset_id": new, "status": "created",
        "link": "https://photos.example/photos/" + new}]}
    assert [h["bytes"] for h in library.held.values()] == [b"trailer" * 1000]
    assert library.put == [(ALBUM_ASSETS, {"ids": [new]})]
    sent = _uploads(library)[0]
    assert b'filename="Trailer one.mp4"' in sent and b"video/mp4" in sent
    assert b"2026-01-01T00:00:00+00:00" in sent
    # The file on disk is as it was.
    assert (videos / "Trip" / "Trailer one.mp4").read_bytes() == b"trailer" * 1000


def test_the_same_file_again_is_a_duplicate_and_still_goes_into_the_album(server, library):
    path = HOST + r"\Trip\Trailer one.mp4"
    first = _upload(server, path=path)["files"][0]
    again = _upload(server, path=path, album_name="Another")
    assert again["files"][0] == {**first, "status": "duplicate"}
    assert again["album_id"] == SECOND and len(_uploads(library)) == 1
    assert library.put[-1] == ("/api/albums/%s/assets" % SECOND, {"ids": [first["asset_id"]]})


def test_a_duplicate_immich_has_in_its_trash_says_so(server, library):
    path = HOST + r"\Trip\Trailer one.mp4"
    _upload(server, path=path)
    next(iter(library.held.values()))["trashed"] = True
    said = _upload(server, path=path)["files"][0]
    assert said["status"] == "duplicate" and said["in_trash"] is True


def test_an_asset_already_in_the_album_is_no_error_and_another_refusal_is(server, library):
    path = HOST + r"\Trip\Trailer one.mp4"
    library.puts[ALBUM_ASSETS] = lambda body: [{"success": False, "error": "duplicate"}]
    assert "error" not in _upload(server, path=path)["files"][0]
    library.puts[ALBUM_ASSETS] = lambda body: [{"success": False, "error": "no_permission"}]
    said = _upload(server, path=path)["files"][0]
    assert "no_permission" in said["error"] and said["asset_id"]


def test_the_name_and_the_time_can_be_given(server, library):
    _upload(server, path=HOST + r"\Trip\Trailer one.mp4", filename="סרט.mp4",
            taken_at="2025-12-20T10:00:00")
    sent = _uploads(library)[0]
    assert "סרט.mp4".encode() in sent and b"2025-12-20T10:00:00+00:00" in sent


def test_a_list_has_one_result_per_file_and_a_bad_one_loses_no_other(server, library, videos):
    (videos / "b.JPG").write_bytes(b"photo")
    said = _upload(server, paths=[HOST + r"\b.JPG", HOST + r"\none.mp4", r"C:\Windows\x.mp4",
                                  "c:/users/me/videos/trip/../Trip/Trailer one.mp4"])
    assert [f.get("status") for f in said["files"]] == ["created", None, None, "created"]
    assert "There is no file" in said["files"][1]["error"]
    assert "not in a folder" in said["files"][2]["error"]
    assert said["files"][3]["path"] == HOST + r"\Trip\Trailer one.mp4"
    assert len(library.put) == 2


def test_a_folder_and_a_glob(server, library, videos):
    trip = videos / "Trip"
    for name in ("Story 02.mp4", "Story 01.mp4", "Story notes.txt", "cover.png"):
        (trip / name).write_bytes(name.encode())
    (trip / "Story deeper.mp4").mkdir()

    said = _upload(server, folder=HOST + r"\Trip", glob="story*")["files"]
    assert [f["path"].rpartition("\\")[2] for f in said] == [
        "Story 01.mp4", "Story 02.mp4", "Story notes.txt"]
    assert [f.get("status") for f in said] == ["created", "created", None]
    assert "only mp4" in said[2]["error"]

    said = _upload(server, folder=HOST + r"\Trip")["files"]
    assert [f["status"] for f in said] == ["duplicate", "duplicate", "created", "created"]


def test_files_the_call_has_no_time_for_are_named(server, library, videos, monkeypatch):
    monkeypatch.setattr(server, "UPLOAD_BUDGET_SECONDS", -1.0)
    said = _upload(server, folder=HOST + r"\Trip")["files"]
    assert "Call again" in said[0]["error"] and _uploads(library) == []


@pytest.mark.parametrize("args, why", [
    ({}, "exactly one"),
    ({"path": "x.mp4", "folder": HOST}, "exactly one"),
    ({"path": HOST + r"\a.mp4", "glob": "*"}, "glob goes with folder"),
    ({"folder": HOST, "glob": "../*"}, "not a path"),
    ({"folder": HOST, "glob": "*.nothing"}, "No file"),
    ({"folder": HOST + r"\..", }, "not in a folder"),
    ({"paths": [HOST + r"\a.mp4", HOST + r"\b.mp4"], "filename": "c.mp4"}, "single file"),
    ({"path": HOST + r"\a.mp4", "filename": "../c.mp4"}, "not a path"),
    ({"path": HOST + r"\a.mp4", "filename": "c.exe"}, "only mp4"),
    ({"path": HOST + r"\a.mp4", "taken_at": "yesterday"}, "ISO 8601"),
    ({"path": HOST + r"\a.mp4", "album_name": " "}, "album_name"),
    ({"path": HOST + r"\a.mp4", "destination": "icloud"}, "only possible in Immich"),
])
def test_a_call_that_cannot_work_asks_immich_nothing(server, library, args, why):
    assert why in _upload(server, **args)
    assert library.seen == []


@pytest.mark.parametrize("setting, config, base", [
    ("https://my.photos/", "https://photos.example", "https://my.photos"),
    ("", "https://photos.example", "https://photos.example"),
    ("", "", "https://my.immich.app"),
    ("", None, "https://my.immich.app"),
])
def test_where_the_link_goes(load_server, library, videos, monkeypatch, setting, config, base):
    monkeypatch.setenv("IMMICH_WEB_URL", setting)
    if config is None:
        del library.gets["/api/server/config"]
    else:
        library.gets["/api/server/config"] = lambda query: {"externalDomain": config}
    module = load_server("full", immich_url=library.url, file_roots="%s=%s" % (HOST, videos))
    said = _upload(module, path=HOST + r"\Trip\Trailer one.mp4")["files"][0]
    assert said["link"] == "%s/photos/%s" % (base, said["asset_id"])


# --------------------------------------------------------------- what is refused

def _outside(videos):
    """Every way out of the root, each a real media file or the way to one."""
    (videos / "link.mp4").symlink_to(videos.parent / "secret.mp4")
    (videos / "way out").symlink_to(videos.parent)
    (videos.parent / "videos2").mkdir()
    (videos.parent / "videos2" / "x.mp4").write_bytes(b"next door")
    return [HOST + r"\..\secret.mp4", HOST + r"\Trip\..\..\secret.mp4", HOST + "/../secret.mp4",
            HOST + r"\link.mp4", HOST + r"\way out\secret.mp4", HOST + r"2\x.mp4",
            str(videos.parent / "secret.mp4"), "%s/../secret.mp4" % videos,
            str(videos) + "2/x.mp4", "secret.mp4", "../secret.mp4", r"C:secret.mp4",
            r"\\?\C:\Users\Me\Videos\Trip\Trailer one.mp4", r"D:\Users\Me\Videos\a.mp4",
            HOST + "\\Trip\x00.mp4"]


def test_nothing_outside_the_roots_is_uploaded_moved_or_deleted(server, library, videos):
    before = sorted(str(p) for p in videos.parent.rglob("*") if p.suffix != ".sqlite")
    ways = _outside(videos)
    inside = HOST + r"\Trip\Trailer one.mp4"
    for way in ways:
        for text in (
                _upload(server, path=way)["files"][0]["error"],
                _call(server, "immich_delete_file", {"path": way})[0].text,
                _call(server, "immich_move_file", {"path": way, "to": HOST + r"\in.mp4"})[0].text,
                _call(server, "immich_move_file", {"path": inside, "to": way})[0].text):
            assert "not in a folder this server may use" in text, (way, text)
    assert library.seen == []
    assert (videos.parent / "secret.mp4").read_bytes() == b"not his videos"
    assert (videos / "Trip" / "Trailer one.mp4").exists() and not (videos / "in.mp4").exists()
    assert set(before) <= {str(p) for p in videos.parent.rglob("*")}


@pytest.mark.parametrize("name", ["notes.txt", "run.exe", "mp4", "film.mp4.lnk", "film.heif"])
def test_another_ending_is_refused(server, library, videos, name):
    (videos / name).write_bytes(b"x")
    path = HOST + "\\" + name
    film = HOST + r"\Trip\Trailer one.mp4"
    assert "only mp4" in _upload(server, path=path)["files"][0]["error"]
    assert "only mp4" in _call(server, "immich_delete_file", {"path": path})[0].text
    assert "only mp4" in _call(server, "immich_move_file", {"path": path, "to": HOST + r"\a.mp4"})[0].text
    assert "only mp4" in _call(server, "immich_move_file", {"path": film, "to": path + ".txt"})[0].text
    assert (videos / name).exists() and library.seen == []


def test_a_media_name_that_links_to_another_kind_of_file_is_refused(server, library, videos):
    (videos / "notes.txt").write_bytes(b"x")
    (videos / "film.mp4").symlink_to(videos / "notes.txt")
    assert "only mp4" in _upload(server, path=HOST + r"\film.mp4")["files"][0]["error"]


@pytest.mark.parametrize("ending", ["mp4", "mov", "m4v", "jpg", "jpeg", "png", "heic", "MP4"])
def test_every_ending_on_the_list_is_taken(server, videos, ending):
    (videos / ("a." + ending)).write_bytes(b"x")
    assert _upload(server, path=HOST + r"\a." + ending)["files"][0]["status"] == "created"


def test_with_no_root_every_file_is_refused(load_server, library, videos):
    module = load_server("full", immich_url=library.url)
    said = _upload(module, path=str(videos / "Trip" / "Trailer one.mp4"))["files"][0]
    assert "FILE_ROOTS is not set" in said["error"] and library.seen == []


@pytest.mark.parametrize("setting", ["C:/Videos", "C:/Videos=videos", "C:/Videos=/", "Videos=/videos"])
def test_a_root_that_cannot_be_honoured_stops_the_start(load_server, setting):
    with pytest.raises(SystemExit, match="FILE_ROOTS"):
        load_server("full", file_roots=setting)


# ------------------------------------------------------------ a folder only to read

CAMERA = r"C:\Users\Me\Camera"


@pytest.fixture
def camera(tmp_path):
    folder = tmp_path / "camera"
    folder.mkdir()
    (folder / "clip.mp4").write_bytes(b"from the camera")
    return folder


@pytest.fixture
def with_camera(load_server, library, videos, icloud, camera):
    return load_server("full", immich_url=library.url, callers=CALLERS,
                       file_roots="%s=%s" % (HOST, videos), icloud="%s=%s" % (CLOUD, icloud),
                       read_roots="%s=%s" % (CAMERA, camera))


def test_a_read_only_folder_is_uploaded_from(with_camera, camera):
    assert _upload(with_camera, path=CAMERA + r"\clip.mp4")["files"][0]["status"] == "created"
    assert _upload(with_camera, folder=CAMERA)["files"][0]["status"] == "duplicate"
    assert (camera / "clip.mp4").read_bytes() == b"from the camera"


def test_nothing_in_a_read_only_folder_is_moved_deleted_or_written(with_camera, camera, videos):
    clip = CAMERA + r"\clip.mp4"
    _upload(with_camera, path=clip)  # having uploaded it gives no right to it
    for path in (clip, str(camera / "clip.mp4")):
        assert "refused" in _delete(with_camera, path)
        assert "refused" in _call(with_camera, "immich_move_file",
                                  {"path": path, "to": HOST + r"\x.mp4"})[0].text
    assert "refused" in _call(with_camera, "immich_move_file",
                              {"path": FILM, "to": CAMERA + r"\x.mp4"})[0].text
    assert [p.name for p in camera.iterdir()] == ["clip.mp4"]
    assert (videos / "Trip" / "Trailer one.mp4").exists()


def test_an_outside_agent_has_no_read_only_folder_and_is_not_told_of_it(with_camera, library):
    said = _as_caller(with_camera, "immich_upload_file", {"path": CAMERA + r"\clip.mp4"})[0]["text"]
    assert "not in a folder" in said and "Camera" not in said.split("Those are:")[1]
    assert library.seen == [] and _uploads(library) == []


@pytest.mark.parametrize("read", [HOST + r"\Trip=/readonly", CLOUD + "=/readonly",
                                  CAMERA + "=/videos/camera"])
def test_a_read_only_folder_that_another_reaches_stops_the_start(load_server, read):
    with pytest.raises(SystemExit, match="READ_ROOTS"):
        load_server("full", file_roots=HOST + "=/videos", icloud=CLOUD + "=/icloud", read_roots=read)


# ------------------------------------------------------------ moving and deleting

def test_a_file_is_moved_and_its_new_path_returned(server, videos):
    old, new = HOST + r"\Trip\Trailer one.mp4", HOST + r"\Done\2025\Trailer.mp4"
    said = json.loads(_call(server, "immich_move_file", {"path": old, "to": new})[0].text)
    assert said == {"moved": old, "path": new}
    assert (videos / "Done/2025/Trailer.mp4").read_bytes() == b"trailer" * 1000
    assert not (videos / "Trip" / "Trailer one.mp4").exists()


def test_a_move_onto_something_that_exists_is_refused(server, videos):
    (videos / "there.mp4").write_bytes(b"there")
    (videos / "folder.mp4").mkdir()
    path = HOST + r"\Trip\Trailer one.mp4"
    for to in (HOST + r"\there.mp4", HOST + r"\folder.mp4", path):
        said = _call(server, "immich_move_file", {"path": path, "to": to})[0].text
        assert "already exists" in said
    assert (videos / "there.mp4").read_bytes() == b"there"
    assert (videos / "Trip" / "Trailer one.mp4").read_bytes() == b"trailer" * 1000


def test_a_name_windows_does_not_allow_is_refused(server, videos):
    said = _call(server, "immich_move_file", {
        "path": HOST + r"\Trip\Trailer one.mp4", "to": HOST + r"\a.exe:b.mp4"})[0].text
    assert "Windows does not allow" in said and (videos / "Trip" / "Trailer one.mp4").exists()


@pytest.mark.parametrize("copy_works", [True, False])
def test_a_move_between_two_roots_copies_and_loses_nothing(tmp_path, monkeypatch, copy_works):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    (tmp_path / "one" / "a.mp4").write_bytes(b"film")
    both = folders.Folders(folders.parse(
        "/host/one=%s; /host/two=%s" % (tmp_path / "one", tmp_path / "two")))
    source, target = both.own_file("/host/one/a.mp4"), both.target("/host/two/b.mp4")
    rename = os.rename

    def another_device(a, b):
        if os.path.dirname(a) != os.path.dirname(b):
            raise OSError(errno.EXDEV, "cross-device")
        rename(a, b)

    monkeypatch.setattr(folders.os, "rename", another_device)
    if copy_works:
        folders.move(source, target)
        assert (tmp_path / "two" / "b.mp4").read_bytes() == b"film"
        assert not (tmp_path / "one" / "a.mp4").exists()
    else:
        def full(*_):
            raise OSError(errno.ENOSPC, "disk full")

        monkeypatch.setattr(folders.shutil, "copyfile", full)
        with pytest.raises(OSError):
            folders.move(source, target)
        assert (tmp_path / "one" / "a.mp4").read_bytes() == b"film"
        assert list((tmp_path / "two").iterdir()) == []


def test_a_file_is_deleted_and_the_answer_says_so(server, library, videos):
    path = HOST + r"\Trip\Trailer one.mp4"
    said = json.loads(_call(server, "immich_delete_file", {"path": path})[0].text)
    assert said == {"deleted": path}
    assert not (videos / "Trip" / "Trailer one.mp4").exists() and library.seen == []
    assert "There is no file" in _call(server, "immich_delete_file", {"path": path})[0].text


def test_a_folder_and_a_link_are_not_deleted(server, videos):
    (videos / "dir.mp4").mkdir()
    (videos / "link.mp4").symlink_to(videos / "Trip" / "Trailer one.mp4")
    assert "There is no file" in _call(server, "immich_delete_file", {"path": HOST + r"\dir.mp4"})[0].text
    assert "is a link" in _call(server, "immich_delete_file", {"path": HOST + r"\link.mp4"})[0].text
    assert (videos / "link.mp4").exists()


# ------------------------------------------------------------------ the trash

def test_an_asset_goes_to_the_trash_and_the_trash_is_never_emptied(server, library):
    library.deletes["/api/assets"] = lambda body: {}
    said = json.loads(_call(server, "immich_trash_assets", {"asset_ids": [ASSET]})[0].text)
    assert said["trashed"] == 1 and said["restore_with"] == "immich_restore_assets"
    server.UPLOAD_LEDGER.add("immich", ASSET, "a.mp4", "0", "created", None, "final", "agent")
    said = json.loads(_as_caller(server, "immich_trash_assets", {"asset_ids": [ASSET]})[0]["text"])
    assert said["recoverable"] is True and said["restore_with"] == "the trash page in Immich"
    # No `force`, which would erase, and nothing sent to /api/trash.
    assert library.deleted == [("/api/assets", {"ids": [ASSET]})] * 2
    assert library.seen == ["/api/assets"] * 2


@pytest.mark.parametrize("ids", [[], ["../albums"], [ASSET, "x"]])
def test_a_trash_call_takes_asset_ids_only(server, library, ids):
    said = _call(server, "immich_trash_assets", {"asset_ids": ids})[0].text
    assert "asset" in said and library.seen == []


# --------------------------------------------------------------------- iCloud

FILM = HOST + r"\Trip\Trailer one.mp4"


def _icloud(module, **args):
    return _upload(module, **{"path": FILM, "destination": "icloud", "album_name": None, **args})


def _delete(module, path):
    return _call(module, "immich_delete_file", {"path": path})[0].text


def test_icloud_gets_a_copy_and_the_answer_claims_no_more(server, library, videos, icloud):
    said = _icloud(server)
    assert said["files"] == [{"path": FILM, "icloud": {
        "path": CLOUD + r"\Trailer one.mp4", "status": "created"}}]
    assert "album cannot" in said["icloud_note"] and "not that it reached the phone" in said["icloud_note"]
    assert (icloud / "Trailer one.mp4").read_bytes() == b"trailer" * 1000
    assert (videos / "Trip" / "Trailer one.mp4").exists()
    assert sorted(p.name for p in icloud.iterdir()) == ["IMG_1.mp4", "Trailer one.mp4"]
    assert library.seen == []


def test_both_destinations_in_one_call_and_one_failing_leaves_the_other(server, library, icloud):
    said = _upload(server, path=FILM, destination="both", filename="IMG_1.mp4")
    file = said["files"][0]
    assert file["status"] == "created" and said["album_id"] == ALBUM
    assert "another file by that name" in file["icloud"]["error"]
    assert (icloud / "IMG_1.mp4").read_bytes() == b"he shot this"

    library.posts.pop(CHECK)
    file = _upload(server, path=FILM, destination="both")["files"][0]
    assert file["error"] and file["icloud"]["status"] == "created"


def test_the_same_file_in_icloud_again_is_a_duplicate(server, icloud):
    assert _icloud(server)["files"][0]["icloud"]["status"] == "created"
    assert _icloud(server)["files"][0]["icloud"]["status"] == "duplicate"
    assert len(list(icloud.iterdir())) == 2


def test_a_copy_that_breaks_leaves_nothing_behind(server, icloud, monkeypatch):
    def full(source, part):
        open(part, "wb").write(b"half")
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(folders.shutil, "copyfile", full)
    assert "disk full" in _icloud(server)["files"][0]["icloud"]["error"]
    assert [p.name for p in icloud.iterdir()] == ["IMG_1.mp4"]


def test_without_an_icloud_folder_nothing_is_uploaded(load_server, library, videos):
    module = load_server("full", immich_url=library.url, file_roots="%s=%s" % (HOST, videos))
    assert "ICLOUD_DIR" in _upload(module, path=FILM, destination="both")
    assert library.seen == []


@pytest.mark.parametrize("roots, icloud", [
    (r"C:\Users\Me=/me", CLOUD + "=/icloud"),
    (CLOUD + r"\Sub=/videos", "c:/users/me/pictures/icloud photos/photos=/icloud"),
    (HOST + "=/data", CLOUD + "=/data/icloud"),
    (HOST + "=/videos", CLOUD + "=/icloud;D:/x=/x"),
])
def test_an_icloud_folder_that_file_roots_reaches_stops_the_start(load_server, roots, icloud):
    with pytest.raises(SystemExit, match="ICLOUD_DIR"):
        load_server("full", file_roots=roots, icloud=icloud)


def test_only_what_was_uploaded_leaves_the_icloud_folder(server, icloud):
    mine = CLOUD + r"\Trailer one.mp4"
    for his in (CLOUD + r"\IMG_1.mp4", str(icloud / "IMG_1.mp4")):
        assert "left alone" in _delete(server, his)
        assert "left alone" in _call(server, "immich_move_file",
                                     {"path": his, "to": HOST + r"\x.mp4"})[0].text
    assert (icloud / "IMG_1.mp4").read_bytes() == b"he shot this"

    _icloud(server)
    said = json.loads(_delete(server, mine.upper().replace(".MP4", ".mp4").replace(
        "TRAILER ONE", "Trailer one")))
    assert said["deleted"] == mine and "not confirmed" in said["note"]
    assert not (icloud / "Trailer one.mp4").exists()

    # The same bytes under that name again, put there by him: no longer ours.
    (icloud / "Trailer one.mp4").write_bytes(b"trailer" * 1000)
    assert "left alone" in _delete(server, mine)


def test_an_upload_that_was_changed_or_was_already_there_is_his(server, icloud):
    _icloud(server)
    (icloud / "Trailer one.mp4").write_bytes(b"he edited it")
    assert "left alone" in _delete(server, CLOUD + r"\Trailer one.mp4")

    (icloud / "his.mp4").write_bytes(b"trailer" * 1000)
    assert _icloud(server, filename="his.mp4")["files"][0]["icloud"]["status"] == "duplicate"
    assert "left alone" in _delete(server, CLOUD + r"\his.mp4")


def test_an_upload_can_be_moved_out_of_icloud_and_nothing_moved_in(server, videos, icloud):
    _icloud(server)
    said = _call(server, "immich_move_file", {"path": FILM, "to": CLOUD + r"\in.mp4"})[0].text
    assert "not in a folder" in said
    said = json.loads(_call(server, "immich_move_file", {
        "path": CLOUD + r"\Trailer one.mp4", "to": HOST + r"\back.mp4"})[0].text)
    assert said["path"] == HOST + r"\back.mp4" and (videos / "back.mp4").exists()
    assert not (icloud / "Trailer one.mp4").exists()


def test_his_icloud_photos_are_not_a_source(server, library):
    said = _upload(server, path=CLOUD + r"\IMG_1.mp4")["files"][0]
    assert "not in a folder" in said["error"] and library.seen == []


# ------------------------------------------------------------------ the ledger

def test_every_upload_is_written_down(server, icloud):
    _upload(server, path=FILM, destination="both", project="masha-40", kind="draft")
    _upload(server, path=FILM)
    rows = server.UPLOAD_LEDGER.rows()
    said = [(r["destination"], r["item"], r["status"], r["project"], r["kind"]) for r in rows]
    new = "00000001-2222-3333-4444-555555555555"
    assert said == [("immich", new, "created", "masha-40", "draft"),
                    ("icloud", CLOUD + r"\Trailer one.mp4", "created", "masha-40", "draft"),
                    ("immich", new, "duplicate", None, "final")]
    assert {r["filename"] for r in rows} == {"Trailer one.mp4"}
    assert all(r["at"] and r["caller"] == "main port" for r in rows)


def test_nothing_is_uploaded_when_the_ledger_cannot_be_written(server, library, icloud, tmp_path):
    server.UPLOAD_LEDGER.path = str(tmp_path)  # a folder
    assert "Unexpected" in _upload(server, path=FILM, destination="both")
    assert _uploads(library) == [] and len(list(icloud.iterdir())) == 1


# ------------------------------------------------------------ an outside agent

@pytest.mark.parametrize("mode", ["read", "full"])
def test_an_outside_agent_sees_the_tools_and_they_work_for_it(load_server, library, videos, mode):
    module = load_server(mode, immich_url=library.url, callers=CALLERS,
                         file_roots="%s=%s" % (HOST, videos))
    library.deletes["/api/assets"] = lambda body: {}
    film = videos / "Trip" / "Trailer one.mp4"
    old, new = HOST + r"\Trip\Trailer one.mp4", HOST + r"\Trip\two.mp4"
    with TestClient(module.private_app) as client:

        def ask(name, **args):
            said = _rpc(client, "agent-secret", "tools/call", {"name": name, "arguments": args})
            return said.json()["result"]["content"][0]["text"]

        listed = {t["name"] for t in _rpc(client, "agent-secret").json()["result"]["tools"]}
        assert {"immich_upload_file", "immich_move_file", "immich_delete_file",
                "immich_trash_assets"} <= listed
        said = json.loads(ask("immich_upload_file", path=old, album_name="Trip films"))
        assert said["files"][0]["status"] == "created"
        assert "not in a folder" in ask("immich_delete_file", path=HOST + r"\..\secret.mp4")
        ask("immich_move_file", path=old, to=new)
        assert film.with_name("two.mp4").exists() and not film.exists()
        ask("immich_delete_file", path=new)
        assert not film.with_name("two.mp4").exists()

        # In Immich, it may take back what an upload created, once, and nothing else.
        asset = said["files"][0]["asset_id"]
        assert "Nothing was trashed" in ask("immich_trash_assets", asset_ids=[asset, ASSET])
        assert library.deleted == []
        assert json.loads(ask("immich_trash_assets", asset_ids=[asset]))["trashed"] == 1
        assert "Nothing was trashed" in ask("immich_trash_assets", asset_ids=[asset])
    assert [r["caller"] for r in module.UPLOAD_LEDGER.rows()] == ["agent"]
