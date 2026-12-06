# -*- coding: utf-8 -*-
"""immich_whats_new against a fake Immich: upload time, not capture time; a
summary per album by default, and one album's assets paged on request."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

MASHA = "11111111-1111-1111-1111-111111111111"
TRIP = "22222222-2222-2222-2222-222222222222"
EMPTY = "33333333-3333-3333-3333-333333333333"
NOWHERE = "44444444-4444-4444-4444-444444444444"


def _asset(n: int, taken: str, added: str = "2026-12-06T18:00:00.000Z") -> dict:
    return {"id": "asset-%d" % n, "originalFileName": "IMG_%04d.JPG" % n, "type": "IMAGE",
            "fileCreatedAt": taken, "localDateTime": taken, "createdAt": added,
            "exifInfo": {"city": None, "state": None, "country": None,
                         "latitude": None, "longitude": None}}


def _serve(immich, added: list, albums: dict, names: dict) -> None:
    """A fake /api/search/metadata over `added` (newest upload first) that
    honours albumIds, isNotInAlbum, page and size; /api/albums and
    /api/albums/<id> for the albums in `names`."""

    def search(body):
        assert "takenAfter" not in body
        items = added
        if body.get("albumIds"):
            held = set(albums[body["albumIds"][0]])
            items = [a for a in items if a["id"] in held]
        if body.get("isNotInAlbum"):
            filed = {i for ids in albums.values() for i in ids}
            items = [a for a in items if a["id"] not in filed]
        size = body.get("size") or 250
        page = body.get("page") or 1
        chunk = items[(page - 1) * size:page * size]
        more = page * size < len(items)
        return {"assets": {"items": chunk, "nextPage": str(page + 1) if more else None}}

    immich.posts["/api/search/metadata"] = search
    immich.gets["/api/albums"] = lambda q: [
        {"id": i, "albumName": n, "assetCount": len(albums[i]) or 0} for i, n in names.items()
    ]
    for album_id, name in names.items():
        immich.gets["/api/albums/" + album_id] = (
            lambda q, i=album_id, n=name: {"id": i, "albumName": n, "assetCount": len(albums[i])})


@pytest.fixture
def library(immich):
    """13 photographs from 2013 uploaded into Masha's album yesterday; one of
    them is also in a trip album; one more upload is in no album at all."""
    masha = [_asset(n, "2013-06-%02dT10:00:00.000Z" % (n + 1),
                    added="2026-12-06T18:%02d:00.000Z" % (59 - n)) for n in range(13)]
    loose = _asset(99, "2026-12-06T09:00:00.000Z", added="2026-12-06T20:00:00.000Z")
    added = [loose] + masha
    albums = {MASHA: [a["id"] for a in masha], TRIP: ["asset-0"], EMPTY: []}
    _serve(immich, added, albums,
           {MASHA: "Masha 40 · from friends", TRIP: "Prague", EMPTY: "Empty"})
    return immich


def _whats_new(module, **kwargs):
    said = asyncio.run(module.immich_whats_new(**kwargs))
    try:
        return json.loads(said)
    except json.JSONDecodeError:
        return said


def test_the_default_answer_is_a_summary_per_album(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06")

    first = library.posted[0][1]
    assert first["createdAfter"] == "2026-12-06T00:00:00Z"
    assert said["since"] == "2026-12-06T00:00:00Z"
    assert said["total"] == 14
    masha, prague = said["albums"]
    assert set(masha) == {"album_id", "album_name", "count", "taken_from", "taken_to",
                          "sample_asset_ids"}
    assert masha["album_id"] == MASHA
    assert masha["album_name"] == "Masha 40 · from friends"
    assert masha["count"] == 13
    assert masha["taken_from"].startswith("2013-06-01")
    assert masha["taken_to"].startswith("2013-06-13")
    assert masha["sample_asset_ids"] == ["asset-0", "asset-1", "asset-2"]
    assert prague == {"album_id": TRIP, "album_name": "Prague", "count": 1,
                      "taken_from": "2013-06-01T10:00:00.000Z",
                      "taken_to": "2013-06-01T10:00:00.000Z",
                      "sample_asset_ids": ["asset-0"]}
    loose = said["not_in_any_album"]
    assert set(loose) == {"count", "taken_from", "taken_to", "sample_asset_ids"}
    assert loose["count"] == 1 and loose["sample_asset_ids"] == ["asset-99"]


def test_the_default_is_the_last_seven_days(library, load_server):
    module = load_server("read", library.url)

    _whats_new(module)

    sent = datetime.fromisoformat(library.posted[0][1]["createdAfter"].replace("Z", "+00:00"))
    assert abs(datetime.now(timezone.utc) - timedelta(days=7) - sent) < timedelta(minutes=1)


def test_one_album_is_paged_in_the_search_shape(library, load_server):
    module = load_server("read", library.url)

    first = _whats_new(module, since="2026-12-06", album_id=MASHA, limit=5)
    asked = library.posted[-1][1]
    last = _whats_new(module, since="2026-12-06", album_id=MASHA, limit=5, offset=10)

    assert asked["albumIds"] == [MASHA] and asked["createdAfter"] == "2026-12-06T00:00:00Z"
    assert first["album_id"] == MASHA and first["album_name"] == "Masha 40 · from friends"
    assert first["count"] == 5 and first["offset"] == 0
    assert first["has_more"] is True and first["next_offset"] == 5
    assert [a["asset_id"] for a in first["assets"]] == ["asset-%d" % n for n in range(5)]
    entry = first["assets"][0]
    assert entry["filename"] == "IMG_0000.JPG" and entry["type"] == "image"
    assert entry["added_at"] == "2026-12-06T18:59:00.000Z"
    assert [a["asset_id"] for a in last["assets"]] == ["asset-10", "asset-11", "asset-12"]
    assert last["has_more"] is False and last["next_offset"] is None


def test_the_default_page_is_fifty(immich, load_server):
    added = [_asset(n, "2020-01-01T00:00:00.000Z") for n in range(120)]
    _serve(immich, added, {MASHA: [a["id"] for a in added]}, {MASHA: "Big"})
    module = load_server("read", immich.url)

    said = _whats_new(module, since="2026-12-06", album_id=MASHA)

    assert said["count"] == 50 and said["next_offset"] == 50


def test_album_id_none_pages_what_is_in_no_album(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06", album_id="none")

    assert library.posted[-1][1]["isNotInAlbum"] is True
    assert said["album_id"] is None
    assert [a["asset_id"] for a in said["assets"]] == ["asset-99"]
    assert said["has_more"] is False


def test_excluded_albums_and_their_assets_leave_the_summary(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06", exclude_album_ids=[TRIP])

    assert [g["album_name"] for g in said["albums"]] == ["Masha 40 · from friends"]
    assert said["albums"][0]["count"] == 12
    assert "asset-0" not in said["albums"][0]["sample_asset_ids"]
    assert said["total"] == 13
    assert said["not_in_any_album"]["count"] == 1


def test_excluded_albums_leave_one_albums_pages_too(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06", album_id=MASHA, exclude_album_ids=[TRIP])

    assert "asset-0" not in [a["asset_id"] for a in said["assets"]]
    assert said["count"] == 12


def test_an_album_that_is_not_there_is_said_plainly(library, load_server):
    module = load_server("read", library.url)

    assert "no album" in _whats_new(module, album_id=NOWHERE)
    assert "not an album id" in _whats_new(module, album_id="Prague")
    assert "no album" in _whats_new(module, exclude_album_ids=[NOWHERE])


def test_a_since_that_is_not_a_date_is_said_plainly(library, load_server):
    module = load_server("read", library.url)
    said = _whats_new(module, since="yesterday")
    assert "not an ISO date" in said
    assert library.posted == []


def test_forty_albums_of_five_hundred_stay_under_20_kb(immich, load_server):
    albums, names, added = {}, {}, []
    for a in range(40):
        album_id = "%08x-0000-4000-8000-000000000000" % a
        assets = []
        for n in range(500):
            asset = _asset(n, "2019-%02d-01T00:00:00.000Z" % (n % 12 + 1))
            asset["id"] = "%08x-0000-4000-8000-%012x" % (a, n)
            assets.append(asset)
        added += assets
        albums[album_id] = [x["id"] for x in assets]
        names[album_id] = "An album with a long enough name, number %d" % a
    _serve(immich, added, albums, names)
    module = load_server("read", immich.url)

    said = asyncio.run(module.immich_whats_new(since="2026-12-06"))

    assert len(said.encode("utf-8")) < 20_000, len(said.encode("utf-8"))
    parsed = json.loads(said)
    assert parsed["total"] == 20_000 and len(parsed["albums"]) == 40
