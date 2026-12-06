# -*- coding: utf-8 -*-
"""immich_whats_new against a fake Immich: upload time, not capture time, grouped per album."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

MASHA = "11111111-1111-1111-1111-111111111111"
TRIP = "22222222-2222-2222-2222-222222222222"
EMPTY = "33333333-3333-3333-3333-333333333333"


def _asset(n: int, taken: str, added: str = "2026-12-06T18:00:00.000Z") -> dict:
    return {"id": "asset-%d" % n, "originalFileName": "IMG_%04d.JPG" % n, "type": "IMAGE",
            "fileCreatedAt": taken, "localDateTime": taken, "createdAt": added,
            "exifInfo": {"city": None, "state": None, "country": None,
                         "latitude": None, "longitude": None}}


@pytest.fixture
def library(immich):
    """13 photographs from 2013 uploaded into Masha's album yesterday; one of
    them is also in a trip album; one more upload is in no album at all."""
    masha = [_asset(n, "2013-06-%02dT10:00:00.000Z" % (n + 1)) for n in range(13)]
    loose = _asset(99, "2026-12-06T09:00:00.000Z", added="2026-12-06T20:00:00.000Z")
    added = masha + [loose]
    albums = {MASHA: [a["id"] for a in masha], TRIP: ["asset-0"], EMPTY: []}

    def search(body):
        assert "takenAfter" not in body
        items = added
        if body.get("albumIds"):
            held = albums[body["albumIds"][0]]
            items = [a for a in added if a["id"] in held]
        return {"assets": {"items": items, "nextPage": None}}

    immich.posts["/api/search/metadata"] = search
    immich.gets["/api/albums"] = lambda q: [
        {"id": MASHA, "albumName": "Masha 40 · from friends", "assetCount": 40},
        {"id": TRIP, "albumName": "Prague", "assetCount": 5},
        {"id": EMPTY, "albumName": "Empty", "assetCount": 0},
    ]
    return immich


def _whats_new(module, **kwargs):
    said = asyncio.run(module.immich_whats_new(**kwargs))
    try:
        return json.loads(said)
    except json.JSONDecodeError:
        return said


def test_it_asks_by_upload_time_and_groups_per_album(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06")

    first = library.posted[0][1]
    assert first["createdAfter"] == "2026-12-06T00:00:00Z"
    assert said["since"] == "2026-12-06T00:00:00Z"
    assert said["total"] == 14
    masha, prague = said["albums"]
    assert masha["album_name"] == "Masha 40 · from friends"
    assert masha["count"] == 13
    assert masha["taken_from"].startswith("2013-06-01")
    assert masha["taken_to"].startswith("2013-06-13")
    assert prague == {**prague, "album_name": "Prague", "count": 1}
    shared = next(a for a in masha["assets"] if a["asset_id"] == "asset-0")
    assert sorted(shared["albums"]) == ["Masha 40 · from friends", "Prague"]
    assert shared["added_at"] == "2026-12-06T18:00:00.000Z"
    assert shared["filename"] == "IMG_0000.JPG" and shared["type"] == "image"
    assert said["not_in_any_album"]["count"] == 1
    assert said["not_in_any_album"]["assets"][0]["albums"] == []


def test_the_default_is_the_last_seven_days(library, load_server):
    module = load_server("read", library.url)

    _whats_new(module)

    sent = datetime.fromisoformat(library.posted[0][1]["createdAfter"].replace("Z", "+00:00"))
    assert abs(datetime.now(timezone.utc) - timedelta(days=7) - sent) < timedelta(minutes=1)


def test_limit_per_album_keeps_the_full_count(library, load_server):
    module = load_server("read", library.url)

    said = _whats_new(module, since="2026-12-06", limit_per_album=2)

    assert said["albums"][0]["count"] == 13
    assert len(said["albums"][0]["assets"]) == 2


def test_a_since_that_is_not_a_date_is_said_plainly(library, load_server):
    module = load_server("read", library.url)
    said = _whats_new(module, since="yesterday")
    assert "not an ISO date" in said
    assert library.posted == []
