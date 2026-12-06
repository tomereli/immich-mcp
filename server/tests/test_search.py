# -*- coding: utf-8 -*-
"""immich_search against a fake Immich: what it asks for, and what it hands back."""
from __future__ import annotations

import asyncio
import json

import pytest

MASHA = "11111111-2222-3333-4444-555555555555"
MASHA_K = "66666666-7777-8888-9999-000000000000"
ALBUM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _asset(n: int, *, video: bool = False, taken: str = "2007-04-10T10:00:00.000Z",
           city: str | None = "Antigua Guatemala", country: str | None = "Guatemala") -> dict:
    return {
        "id": "asset-%d" % n,
        "originalFileName": "IMG_%04d.%s" % (n, "MOV" if video else "JPG"),
        "type": "VIDEO" if video else "IMAGE",
        "fileCreatedAt": taken,
        "localDateTime": taken.replace("10:00", "04:00"),
        "exifInfo": {"city": city, "state": None, "country": country,
                     "latitude": 14.5, "longitude": -90.7},
    }


def _page(items: list, next_page: str | None = None) -> dict:
    return {"albums": {"items": [], "count": 0},
            "assets": {"items": items, "count": len(items), "nextPage": next_page,
                       "total": len(items), "facets": []}}


@pytest.fixture
def search(immich, load_server):
    module = load_server("read", immich.url)

    def run(**kwargs):
        said = asyncio.run(module.immich_search(**kwargs))
        try:
            return json.loads(said)
        except json.JSONDecodeError:
            return said

    run.module = module
    return run


def _only_post(immich) -> tuple[str, dict]:
    assert len(immich.posted) == 1, immich.posted
    return immich.posted[0]


def test_query_alone_is_a_clip_search_in_clip_order(immich, search):
    # CLIP rank, not date: the newest is in the middle and must stay there.
    ranked = [_asset(1, taken="2007-04-01T10:00:00.000Z"),
              _asset(2, taken="2024-01-01T10:00:00.000Z"),
              _asset(3, taken="2010-01-01T10:00:00.000Z")]
    immich.posts["/api/search/smart"] = lambda body: _page(ranked)

    said = search(query="volcano")

    path, body = _only_post(immich)
    assert path == "/api/search/smart"
    assert body == {"query": "volcano", "withExif": True, "page": 1, "size": 50}
    assert said["ranked_by"] == "query"
    assert [a["asset_id"] for a in said["assets"]] == ["asset-1", "asset-2", "asset-3"]


def test_query_with_country_and_dates_still_ranks_by_clip(immich, search):
    immich.posts["/api/search/smart"] = lambda body: _page([_asset(2), _asset(1)])

    said = search(query="volcano", country="Guatemala",
                  taken_after="2007-04-01", taken_before="2007-04-30")

    path, body = _only_post(immich)
    assert path == "/api/search/smart"
    assert body["query"] == "volcano" and body["country"] == "Guatemala"
    assert body["takenAfter"] == "2007-04-01T00:00:00Z"
    # A bare date in taken_before includes that whole day.
    assert body["takenBefore"] == "2007-04-30T23:59:59.999000Z"
    assert "order" not in body
    assert [a["asset_id"] for a in said["assets"]] == ["asset-2", "asset-1"]


def test_without_a_query_it_is_a_metadata_search_newest_first(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([_asset(1)])

    said = search(country="Czechia", city="Prague")

    path, body = _only_post(immich)
    assert path == "/api/search/metadata"
    assert body["country"] == "Czechia" and body["city"] == "Prague"
    assert body["order"] == "desc" and "query" not in body
    assert said["ranked_by"] == "newest"


def test_entries_have_the_list_assets_shape_and_the_place(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([_asset(7)])

    entry = search(country="Guatemala")["assets"][0]

    assert entry["asset_id"] == "asset-7" and entry["filename"] == "IMG_0007.JPG"
    assert entry["taken_at"] == "2007-04-10T10:00:00.000Z"
    assert entry["taken_at_local"] == "2007-04-10T04:00:00-06:00"
    assert isinstance(entry["days_ago"], int) and entry["type"] == "image"
    assert entry["city"] == "Antigua Guatemala" and entry["country"] == "Guatemala"


def test_a_datetime_with_an_offset_is_sent_as_utc(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([])

    search(taken_after="2007-04-01T08:00:00+02:00")

    assert _only_post(immich)[1]["takenAfter"] == "2007-04-01T06:00:00Z"


def test_a_date_that_is_not_iso_is_a_sentence(immich, search):
    said = search(taken_after="April 2007")

    assert isinstance(said, str) and "not an ISO date" in said
    assert immich.posted == []


def test_person_by_name_is_resolved_to_an_id(immich, search):
    asked = []
    immich.gets["/api/search/person"] = lambda q: asked.append(q) or [
        {"id": MASHA, "name": "Masha"}, {"id": MASHA_K, "name": "Masha K"}]
    immich.posts["/api/search/metadata"] = lambda body: _page([_asset(1)])

    said = search(person="masha", city="Prague")

    assert asked[0]["name"] == "masha"
    body = _only_post(immich)[1]
    assert body["personIds"] == [MASHA] and body["city"] == "Prague"
    assert said["count"] == 1


def test_person_by_id_needs_no_lookup(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([])

    search(person=MASHA)

    assert _only_post(immich)[1]["personIds"] == [MASHA]
    assert not any(p.startswith("/api/search/person") for p in immich.seen)


def test_an_unknown_person_is_a_sentence_not_an_empty_list(immich, search):
    immich.gets["/api/search/person"] = lambda q: []

    said = search(person="Nobody", query="beach")

    assert isinstance(said, str) and "no person named 'Nobody'" in said
    assert immich.posted == []


def test_an_ambiguous_person_names_the_candidates(immich, search):
    immich.gets["/api/search/person"] = lambda q: [
        {"id": MASHA, "name": "Masha A"}, {"id": MASHA_K, "name": "Masha K"}]

    said = search(person="Masha")

    assert isinstance(said, str) and "Masha A, Masha K" in said
    assert immich.posted == []


def test_album_restricts_the_search(immich, search):
    immich.posts["/api/search/smart"] = lambda body: _page([])

    search(query="cake", album_id=ALBUM)

    assert _only_post(immich)[1]["albumIds"] == [ALBUM]


def test_videos_are_asked_for_and_marked_video(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([_asset(4, video=True)])

    said = search(type="video")

    assert _only_post(immich)[1]["type"] == "VIDEO"
    assert said["assets"][0]["type"] == "video"


def test_images_are_asked_for_as_image(immich, search):
    immich.posts["/api/search/smart"] = lambda body: _page([])

    search(query="snow", type="image")

    assert _only_post(immich)[1]["type"] == "IMAGE"


def test_limit_and_offset_on_a_page_boundary_are_a_page(immich, search):
    immich.posts["/api/search/smart"] = lambda body: _page(
        [_asset(i) for i in range(10)], next_page="4")

    said = search(query="volcano", limit=10, offset=20)

    body = _only_post(immich)[1]
    assert body["page"] == 3 and body["size"] == 10
    assert said["has_more"] is True and said["next_offset"] == 30


def test_an_offset_off_the_boundary_reads_from_the_start_and_skips(immich, search):
    immich.posts["/api/search/smart"] = lambda body: _page(
        [_asset(i) for i in range(body["size"])])

    said = search(query="volcano", limit=10, offset=5)

    body = _only_post(immich)[1]
    assert body["page"] == 1 and body["size"] == 15
    assert [a["asset_id"] for a in said["assets"]] == ["asset-%d" % i for i in range(5, 15)]
    assert said["has_more"] is False and said["next_offset"] is None


def test_the_last_page_says_there_is_no_more(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([_asset(1)], next_page=None)

    said = search()

    assert _only_post(immich)[1] == {"withExif": True, "page": 1, "size": 50, "order": "desc"}
    assert said["has_more"] is False and said["next_offset"] is None


def test_an_unknown_country_lists_the_known_ones(immich, search):
    immich.posts["/api/search/metadata"] = lambda body: _page([])
    immich.gets["/api/search/suggestions"] = lambda q: (
        ["Guatemala", "Czechia", "Israel"] if q.get("type") == "country" else [])

    said = search(country="Czech Republic")

    assert said["count"] == 0
    assert "Czechia, Guatemala, Israel" in said["note"]


def test_limit_is_bounded_like_the_other_list_tools(search):
    tool = asyncio.run(search.module.mcp.list_tools())
    schema = next(t for t in tool if t.name == "immich_search").inputSchema["properties"]
    assert schema["limit"]["default"] == 50 and schema["limit"]["maximum"] == 200
