# -*- coding: utf-8 -*-
"""cleanup_media: which drafts are on the list, and that only a confirmed list goes."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import ledger
from test_callers import CALLERS, _as_caller
from test_clip import _call
from test_files import CLOUD, HOST

IDS = ["%08d-2222-3333-4444-555555555555" % n for n in range(1, 10)]


@pytest.fixture
def server(load_server, immich, tmp_path):
    for name in ("videos", "icloud"):
        (tmp_path / name).mkdir()
    for asset in IDS:
        immich.assets[asset] = {"id": asset, "type": "VIDEO"}
    immich.deletes["/api/assets"] = lambda body: {}
    return load_server("full", immich_url=immich.url, callers=CALLERS,
                       file_roots="%s=%s" % (HOST, tmp_path / "videos"),
                       icloud="%s=%s" % (CLOUD, tmp_path / "icloud"))


def _add(server, n, filename, kind="draft", project="masha-40", status="created", days=0, sha1=None):
    server.UPLOAD_LEDGER.add("immich", IDS[n], filename, sha1 or "sha-%d" % n, status, project, kind, "agent")
    if days:
        at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with sqlite3.connect(server.UPLOAD_LEDGER.path) as db:
            db.execute("UPDATE uploads SET at = ? WHERE id = (SELECT max(id) FROM uploads)", (at,))


def _cleanup(server, **args):
    text = _call(server, "cleanup_media", {"project": "masha-40", **args})[0].text
    return json.loads(text) if text.startswith("{") else text


def _listed(server, **args):
    return [d["item"] for d in _cleanup(server, **args)["would_remove"]]


def test_replaced_and_old_drafts_are_listed_with_why_and_nothing_changes(server, immich):
    _add(server, 0, "Trailer v45.mp4")
    _add(server, 1, "Trailer v46.mp4")
    _add(server, 2, "Trailer v47.mp4")
    _add(server, 3, "Story 01 of 12.mp4", days=15)
    _add(server, 4, "Story 02 of 12.mp4", days=13)
    said = _cleanup(server)
    assert [d["item"] for d in said["would_remove"]] == [IDS[0], IDS[1], IDS[3]]
    assert "replaced by Trailer v47.mp4" in said["would_remove"][0]["reason"]
    assert said["would_remove"][2]["reason"] == "a draft older than 14 days"
    assert said["confirm"]
    assert immich.deleted == [] and not any(r["removed_at"] for r in server.UPLOAD_LEDGER.rows())


def test_a_final_is_never_listed(server):
    _add(server, 0, "Trailer v1.mp4", kind="final", days=99)
    _add(server, 1, "Trailer v2.mp4", days=50)
    _add(server, 2, "Trailer v3.mp4")
    assert _listed(server) == [IDS[1]]
    # The draft was sent again as the final one, or its bytes are final somewhere else.
    _add(server, 1, "Trailer v2.mp4", kind="final", status="duplicate", sha1="sha-1")
    # That is now the newest upload of the name, so the draft v3 is what it replaced.
    assert _listed(server) == [IDS[2]]
    server.UPLOAD_LEDGER.removed("immich", IDS[2])
    assert "confirm" not in _cleanup(server)
    _add(server, 3, "Teaser.mp4", days=50, sha1="same")
    assert _listed(server) == [IDS[3]]
    _add(server, 4, "Teaser.mp4", kind="final", project="other", sha1="same")
    assert _listed(server) == []


def test_what_is_not_ours_or_of_another_project_is_not_listed(server):
    _add(server, 0, "his.mp4", status="duplicate", days=99)
    _add(server, 1, "Trailer v1.mp4", project="patagonia", days=99)
    _add(server, 2, "Trailer v2.mp4", project=None, days=99)
    _add(server, 3, "both.mp4", days=99)
    _add(server, 3, "both.mp4", project="patagonia", status="duplicate", days=99)
    _add(server, 4, "gone.mp4", days=99)
    server.UPLOAD_LEDGER.removed("immich", IDS[4])
    assert _listed(server) == []
    assert _listed(server, project=" Patagonia ") == [IDS[1]]


def test_what_he_deleted_trashed_or_loves_is_not_listed(server, immich):
    for n in range(4):
        _add(server, n, "film %d.mp4" % n, days=20)
    immich.assets[IDS[0]]["isFavorite"] = True
    immich.assets[IDS[1]]["isTrashed"] = True
    del immich.assets[IDS[2]]
    assert _listed(server) == [IDS[3]]


def test_an_old_draft_uploaded_again_is_the_newest(server):
    _add(server, 0, "Trailer v1.mp4", days=30)
    _add(server, 1, "Trailer v2.mp4", days=20)
    _add(server, 0, "Trailer v1.mp4", status="duplicate", sha1="sha-0")
    assert _listed(server) == [IDS[1]]


@pytest.mark.parametrize("a, b, one", [
    ("Trailer v46.mp4", "trailer_v47.mp4", True),
    ("Masha40 v3 vertical.mp4", "Masha40 vertical.mp4", True),
    ("Story 01 of 12.mp4", "Story 02 of 12.mp4", False),
    ("Trailer v1.mp4", "Trailer v1.png", False),
    ("סרט v1.mp4", "סרט v2.mp4", True),
    ("dev1.mp4", "dev2.mp4", False),
])
def test_what_one_name_is(a, b, one):
    assert (ledger.name_of(a) == ledger.name_of(b)) is one


def test_a_confirmed_list_goes_to_the_trash_and_nothing_else(server, immich):
    _add(server, 0, "Trailer v1.mp4")
    _add(server, 1, "Trailer v2.mp4")
    token = _cleanup(server)["confirm"]
    said = _cleanup(server, dry_run=False, confirm=token)
    assert [d["item"] for d in said["removed"]] == [IDS[0]] and said["failed"] == []
    assert immich.deleted == [("/api/assets", {"ids": [IDS[0]]})]  # and no `force`
    assert _listed(server) == []


def test_without_the_token_of_this_very_list_nothing_goes(server, immich):
    _add(server, 0, "Trailer v1.mp4")
    _add(server, 1, "Trailer v2.mp4")
    token = _cleanup(server)["confirm"]
    assert "confirm is missing" in _cleanup(server, dry_run=False)
    _add(server, 2, "Trailer v3.mp4")
    for wrong in ("yes", token):
        said = _cleanup(server, dry_run=False, confirm=wrong)
        assert "Nothing was removed" in said["error"]
        assert [d["item"] for d in said["would_remove"]] == [IDS[0], IDS[1]]
    assert said["confirm"] != token and immich.deleted == []
    # A token with dry_run left on still only lists.
    assert "would_remove" in _cleanup(server, confirm=said["confirm"])
    assert immich.deleted == []


def test_an_icloud_draft_is_deleted_only_with_the_bytes_it_had(server, tmp_path):
    cloud, videos = tmp_path / "icloud", tmp_path / "videos"
    for n in (1, 2, 3):
        (videos / ("Film v%d.mp4" % n)).write_bytes(b"cut %d" % n)
        _call(server, "immich_upload_file", {"path": HOST + r"\Film v%d.mp4" % n, "kind": "draft",
                                             "destination": "icloud", "project": "masha-40"})
    (cloud / "IMG_1.mp4").write_bytes(b"he shot this")
    assert _listed(server) == [CLOUD + r"\Film v1.mp4", CLOUD + r"\Film v2.mp4"]
    (cloud / "Film v2.mp4").write_bytes(b"he edited it")

    said = _cleanup(server, dry_run=False, confirm=_cleanup(server)["confirm"])
    assert [d["filename"] for d in said["removed"]] == ["Film v1.mp4"]
    assert "left alone" in said["failed"][0]["error"]
    assert sorted(p.name for p in cloud.iterdir()) == ["Film v2.mp4", "Film v3.mp4", "IMG_1.mp4"]


def test_the_description_leaves_the_yes_to_the_person(server):
    tool = next(t for t in server.caller_mcp._tool_manager.list_tools() if t.name == "cleanup_media")
    assert "Show the person the whole list" in tool.description
    assert "ONLY their own yes" in tool.description


def test_an_outside_agent_can_list(server):
    _add(server, 0, "old.mp4", days=20)
    said = json.loads(_as_caller(server, "cleanup_media", {"project": "masha-40"})[0]["text"])
    assert [d["item"] for d in said["would_remove"]] == [IDS[0]]
