# -*- coding: utf-8 -*-
"""The catalog of what is in each photo, against a fake Immich."""
from __future__ import annotations

import asyncio
import base64
import io
import json

import pytest
from PIL import Image

ALBUM = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _id(n: int) -> str:
    return "00000000-0000-0000-0000-%012d" % n


def _asset(n: int, *, video: bool = False, day: int = 1, name: str | None = None,
           minute: int | None = None, size: int | None = None, **more) -> dict:
    """Asset n, taken on 2026-03-`day` at 12:`minute` local time, 15:`minute` UTC."""
    minute = n if minute is None else minute
    return {
        "id": _id(n), "originalFileName": name or "IMG_%04d.%s" % (n, "MOV" if video else "HEIC"),
        "type": "VIDEO" if video else "IMAGE", "duration": 20000 if video else None,
        "fileCreatedAt": "2026-03-%02dT15:%02d:00.500Z" % (day, minute),
        "localDateTime": "2026-03-%02dT12:%02d:00.500Z" % (day, minute),
        "exifInfo": {"city": "Springfield", "exifImageWidth": 4000, "exifImageHeight": 3000,
                     "orientation": "6", "fileSizeInByte": size or 1000 + n},
        "people": [], **more}


class Library:
    """Assets behind both of Immich's doors: by id, and by search."""

    def __init__(self, immich, load_server):
        self.immich = immich
        self.module = load_server("full", immich.url)
        self.assets: list[dict] = []
        immich.posts["/api/search/metadata"] = self._search
        self.probed: list[str] = []

        async def probe(asset_id):
            self.probed.append(asset_id)
            return {"duration_seconds": 20.0, "rotation": -90, "width": 3840, "height": 2160}

        self.module._probe_video = probe

    def add(self, *assets):
        for a in assets:
            self.assets.append(a)
            self.immich.assets[a["id"]] = a

    def remove(self, n: int):
        self.assets = [a for a in self.assets if a["id"] != _id(n)]
        del self.immich.assets[_id(n)]

    def _search(self, body):
        found = [a for a in self.assets
                 if (not body.get("isFavorite") or a.get("isFavorite"))
                 and body.get("originalFileName", "") in a["originalFileName"]
                 and body.get("takenAfter", "") <= a["fileCreatedAt"]
                 and a["fileCreatedAt"] <= body.get("takenBefore", "9")
                 and body.get("type") in (None, a["type"])]
        return {"assets": {"items": found, "nextPage": None}}

    def call(self, name, /, **kwargs):
        said = asyncio.run(self.module.mcp.call_tool(name, kwargs))
        blocks = said[0] if isinstance(said, tuple) else said
        try:
            said = json.loads(blocks[0].text)
        except (json.JSONDecodeError, AttributeError):
            said = getattr(blocks[0], "text", None)
        return (said, blocks[-1]) if name in ("immich_catalog_todo", "immich_contact_sheet") else said

    def write(self, *entries):
        return self.call("immich_catalog_write", entries=list(entries))

    def found(self, **kwargs) -> list[int]:
        """The numbers of the assets a find answers with, in its order."""
        return [int(i["asset_id"][-12:]) for i in
                self.call("immich_catalog_find", **kwargs).get("items", [])]


@pytest.fixture
def library(immich, load_server):
    return Library(immich, load_server)


def _seen(n: int, caption: str = "a hill", quality: int = 3, **more) -> dict:
    return {"asset_id": _id(n), "caption": caption, "quality": quality, **more}


# ------------------------------------------------------------------- find

def test_the_best_come_first_and_each_filter_narrows(library):
    library.add(_asset(1), _asset(2), _asset(3, video=True, day=2), _asset(4, day=3))
    said = library.write(
        _seen(1, "a glacier under cloud", 3, place="North Park", kinds=["glacier"]),
        _seen(2, "ice falls off the glacier", 5, place="North Park", kinds=["glacier", "landscape"]),
        _seen(3, "walking up to the pass", 4, place="North Park", spot="High Pass", activity="trek",
              moments=[{"start": 2, "end": 6.5, "what": "the lake appears"}]),
        _seen(4, "grilled fish on a plate", 4, place="Port Town", kinds=["food"]))
    assert said["added"] == 4 and said["refused"] == []

    assert library.found(place="north park") == [2, 3, 1]
    assert library.found(place="High Pass") == [3]
    assert library.found(kinds=["glacier"], min_quality=4) == [2]
    assert library.found(kinds=["glacier", "landscape"]) == [2]
    assert library.found(activity="trek", type="video") == [3]
    assert library.found(day_from="2026-03-02", day_to="2026-03-02") == [3]
    assert library.found(place="North Park", limit=2, order="time") == [2, 3]
    # A word of the caption or of a moment, in another form of it too.
    assert library.found(text="glaciers") == [2, 1]
    assert library.found(text="lake") == [3]
    assert library.found(text="falling ice glacier") == [2]


def test_an_answer_says_once_what_all_of_it_shares(library):
    library.add(_asset(1), _asset(2, video=True))
    library.write(_seen(1, place="North Park"),
                  _seen(2, "a wave", 4, place="North Park",
                        moments=[{"start": 1, "end": 3, "what": "it breaks", "quality": 5}]))

    said = library.call("immich_catalog_find", place="North Park")

    assert said["matched"] == 2
    assert said["all"] == {"shape": "portrait", "place": "North Park"}
    assert library.probed == [_id(2)]  # filmed 3840x2160 and turned: only the file says so
    assert said["items"][0] == {
        "asset_id": _id(2), "when": "2026-03-01 12:02", "type": "video", "seconds": 20.0,
        "quality": 4, "caption": "a wave",
        "moments": [{"start": 1.0, "end": 3.0, "what": "it breaks", "quality": 5}]}


def test_with_no_filter_it_is_the_overview(library):
    library.add(_asset(1), _asset(2, day=4))
    library.write(_seen(1, place="North Park", kinds=["glacier"]),
                  _seen(2, place="Port Town", kinds=["food"]))

    said = library.call("immich_catalog_find")

    assert said["items"] == 2 and said["days"] == ["2026-03-01", "2026-03-04"]
    assert said["places"] == {"North Park": 1, "Port Town": 1}
    # And what a filter that fits nothing answers with, so the next one does.
    nothing = library.call("immich_catalog_find", place="Nort Park")
    assert nothing["matched"] == 0 and nothing["overview"] == said


def test_one_of_near_identical_shots_stands_for_them(library):
    library.add(_asset(1), _asset(2), _asset(3))
    library.write(_seen(1, similar_to=_id(2)), _seen(2, quality=4), _seen(3, similar_to=_id(1)))

    # 3 named 1, which stands behind 2.
    said = library.call("immich_catalog_find", text="hill")
    assert [i["asset_id"] for i in said["items"]] == [_id(2)] and said["items"][0]["similar"] == 2
    assert sorted(library.found(text="hill", include_similar=True)) == [1, 2, 3]

    # On a second look 1 is the better one: it takes the whole group over.
    library.write({"asset_id": _id(2), "similar_to": _id(1)})
    said = library.call("immich_catalog_find", text="hill")
    assert [i["asset_id"] for i in said["items"]] == [_id(1)] and said["items"][0]["similar"] == 2

    library.write({"asset_id": _id(3), "similar_to": None})
    assert library.found(text="hill") == [1, 3]


def test_what_he_picked_and_his_favourites_come_first(library):
    library.add(_asset(1), _asset(2, isFavorite=True), _asset(3))
    library.write(_seen(1, quality=5), _seen(2, quality=2), _seen(3, quality=1))
    said = library.call("immich_catalog_pick", asset_ids=[_id(3), _id(9)])
    assert said == {"marked": [_id(3)], "not_in_catalog": [_id(9)]}

    assert library.found(text="hill") == [3, 2, 1]
    assert library.found(loved=True) == [3, 2]
    library.call("immich_catalog_pick", asset_ids=[_id(3)], loved=False)
    assert library.found(loved=True) == [2]


# --------------------------------------------- the same file under a new asset id

def test_a_mounted_copy_is_not_asked_about_again_and_takes_over_the_row(library):
    library.add(_asset(1, name="IMG_7.HEIC"))
    library.write(_seen(1, "the summit", 5))
    # The same file, mounted: another id, the same name and capture time.
    library.add(_asset(50, name="IMG_7.HEIC", minute=1, size=7))
    # The same name on another day is another photograph.
    library.add(_asset(51, name="IMG_7.HEIC", day=9))

    todo, _ = library.call("immich_catalog_todo", taken_after="2026-03-01")
    assert [i["asset_id"] for i in todo["items"]] == [_id(51)]

    library.remove(1)
    assert library.found(text="summit") == [50]
    library.remove(50)
    said = library.call("immich_catalog_find", text="summit")
    assert said["matched"] == 0 and "items" not in said


def test_writing_about_the_mounted_copy_updates_the_one_row(library):
    library.add(_asset(1, name="IMG_7.HEIC"))
    library.write(_seen(1, "the summit", 5, place="North Park"))
    library.add(_asset(50, name="IMG_7.HEIC", minute=1))

    said = library.write({"asset_id": _id(50), "quality": 4})

    assert said["updated"] == 1 and said["added"] == 0
    item = library.call("immich_catalog_find", place="North Park")["items"][0]
    assert item["asset_id"] == _id(50) and item["quality"] == 4 and item["caption"] == "the summit"


# ------------------------------------------------------------------ write

def test_a_bad_entry_is_named_and_the_rest_go_in(library):
    library.add(_asset(1), _asset(2), _asset(3, video=True))
    said = library.write(
        _seen(1), {"asset_id": _id(2), "place": "North Park"}, _seen(8), _seen(9, similar_to=_id(9)),
        _seen(3, moments=[{"start": 5, "end": 40, "what": "past the end"}]),
        {**_seen(2), "asset_id": "../albums"})

    assert said["added"] == 1
    why = [r["why"] for r in said["refused"]]
    assert "needs a caption" in why[0] and "No such" in why[1] and "No such" in why[2]
    assert "20.0 seconds" in why[3] and "not an asset id" in why[4]


def test_new_words_are_named_and_people_come_from_immich(library):
    library.add(_asset(1, people=[{"id": "p", "name": "Dana"}, {"id": "q", "name": ""}]), _asset(2))
    assert library.write(_seen(1, place="North Park"))["new_words"] == {"place": ["North Park"]}
    assert library.write(_seen(2, place="Nort Park"))["new_words"] == {"place": ["Nort Park"]}
    assert library.found(people=["dana"]) == [1]


# --------------------------------------------------------------- todo, sheet

def _thumb(library, *ns):
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), "white").save(buf, "JPEG")

    class Resp:
        content = buf.getvalue()

    real, asked = library.module._request, []

    async def request(method, path, **kwargs):
        if path.endswith("/thumbnail"):
            asked.append(path.split("/")[3])
            return Resp()
        return await real(method, path, **kwargs)

    library.module._request = request
    return asked


def test_todo_shows_the_oldest_left_with_one_picture_of_them(library):
    library.add(*(_asset(n) for n in range(1, 31)))
    library.write(_seen(1))
    asked = _thumb(library)

    said, picture = library.call("immich_catalog_todo", taken_after="2026-03-01")

    assert said["left"] == 29 and len(said["items"]) == 24
    assert said["items"][0] == {"n": 1, "asset_id": _id(2), "when": "2026-03-01 12:02",
                                "city": "Springfield"}
    assert sorted(asked) == [_id(n) for n in range(2, 26)]
    assert Image.open(io.BytesIO(base64.b64decode(picture.data))).size == (1536, 1024)


def test_todo_wants_a_stretch_of_the_library(library):
    said, _ = library.call("immich_catalog_todo")
    assert "taken_after" in said and library.immich.posted == []


@pytest.mark.parametrize("count, size", [(1, (768, 768)), (2, (1536, 768)), (4, (1536, 1536)),
                                         (5, (1536, 1024)), (16, (1536, 1536)), (18, (1536, 768))])
def test_fewer_pictures_are_bigger(library, count, size):
    library.add(*(_asset(n) for n in range(1, count + 1)))
    _thumb(library)
    _, picture = library.call("immich_contact_sheet", asset_ids=[_id(n) for n in range(1, count + 1)])
    assert Image.open(io.BytesIO(base64.b64decode(picture.data))).size == size


def test_a_picker_page_holds_its_pictures_and_its_numbers_come_back(library):
    library.add(_asset(1), _asset(2, video=True), _asset(3))
    library.write(*(_seen(n) for n in (1, 2, 3)))
    _thumb(library)

    said = asyncio.run(library.module.immich_picker_page(
        [_id(3), _id(2), _id(1)], "</script><b>Best & more", "en"))
    code = json.loads(said[0].text)["page"]
    page = base64.b64decode(said[1].resource.blob).decode()

    assert said[1].resource.mimeType == "text/html"
    assert "{{" not in page and "<b>Best" not in page and "&lt;b&gt;Best &amp; more" in page
    data = json.loads(page.split('type="application/json">')[1].split("</script>")[0])
    assert data["code"] == code and len(data["items"]) == 3
    assert data["items"][0]["label"] == "01.03, 12:03" and "video" not in data["items"][0]
    assert data["items"][1]["video"] == "0:20"
    assert data["items"][0]["src"].startswith("data:image/jpeg;base64,")

    pick = library.call("immich_catalog_pick", page=code.upper(), numbers=[1])
    assert pick == {"marked": [_id(3)], "not_in_catalog": []}
    assert library.found(loved=True) == [3]
    assert "1 to 3" in library.call("immich_catalog_pick", page=code, numbers=[1, 4])
    assert "no picker page" in library.call("immich_catalog_pick", page="none", numbers=[1])


def test_immich_itself_is_only_ever_read(library):
    library.add(_asset(1))
    library.write(_seen(1))
    library.call("immich_catalog_pick", asset_ids=[_id(1)])
    library.call("immich_catalog_find", text="hill")
    assert library.immich.put == []
    assert {path for path, _ in library.immich.posted} == {"/api/search/metadata"}
