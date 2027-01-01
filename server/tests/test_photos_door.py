# -*- coding: utf-8 -*-
"""The photos door: the iCloud folder, who may ask, and Google Photos in a real Chrome.

The pages are made up, in the shape Google Photos sends: no account is signed in here and
nothing reaches the internet. The browser tests need Playwright and Chrome, which CI has.
"""
from __future__ import annotations

import base64
import datetime as dt
import http.client
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "door"))
import google_photos  # noqa: E402
import icloud_photos  # noqa: E402
import photos_door  # noqa: E402
from refused import Refused  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PAGE = (FIXTURES / "google_search_page.html").read_text(encoding="utf-8")
BATCH = (FIXTURES / "google_search_batch.txt").read_text(encoding="utf-8")
PHOTO, VIDEO, LATER = "AF1QipSearchPhoto", "AF1QipSearchVideo", "AF1QipSearchLater"
DAY = dt.date(2026, 12, 18)


# ------------------------------------------------------------------ where it may go

@pytest.mark.parametrize("url", [
    "https://photos.google.com/search/masha",
    "https://accounts.google.com/v3/signin",
    "https://video-downloads.googleusercontent.com/x",
    "https://photos.fife.usercontent.google.com/pw/x=d",
])
def test_the_doors_own_hosts_may_be_opened(url):
    assert google_photos.may_open(url)


@pytest.mark.parametrize("url", [
    "https://www.google.com/photos/about", "https://mail.google.com/", "https://example.com/",
    "http://photos.google.com/", "https://photos.google.com:8443/", "file:///C:/Windows/win.ini",
    "https://photos.google.com@evil.example/", "https://photos.google.com.evil.example/",
    "https://evilgoogleusercontent.com/", "https://www.gstatic.com/x.html", "about:blank", "",
])
def test_everything_else_may_not(url):
    assert not google_photos.may_open(url)


# --------------------------------------------------------------------- the words

@pytest.mark.parametrize("query, start, end, words", [
    (None, DAY, DAY, "18 December 2026"),
    (None, dt.date(2026, 12, 1), dt.date(2026, 12, 20), "December 2026"),
    (None, dt.date(2026, 3, 1), dt.date(2026, 12, 20), "2026"),
    ("masha", DAY, DAY, "masha 18 December 2026"),
    ("masha", None, None, "masha"),
    ("masha", dt.date(2025, 3, 1), None, "masha"),
])
def test_dates_become_words_google_searches_by(query, start, end, words):
    assert google_photos.search_words(query, start, end) == words


def test_dates_alone_over_several_years_are_refused():
    with pytest.raises(Refused, match="one year"):
        google_photos.search_words(None, dt.date(2025, 3, 1), DAY)


def test_items_are_read_by_their_shape_wherever_they_are():
    found = google_photos.items_of(google_photos.data_in(PAGE))
    assert list(found) == [PHOTO, VIDEO]
    assert found[PHOTO].taken_at == "2026-12-18T19:30:00+02:00" and not found[PHOTO].video
    assert found[VIDEO].video
    assert list(google_photos.items_of(google_photos.data_in(BATCH))) == [LATER]


def test_a_picture_address_off_google_is_no_item():
    assert not google_photos.items_of([[PHOTO, ["https://evil.example/x", 4, 3], 1787000000000, "k", 0]])


def test_nothing_with_an_address_is_logged_whole():
    said = photos_door.scrubbed("goto https://lh3.googleusercontent.com/pw/SECRET=d?authuser=0 failed")
    assert "SECRET" not in said and "authuser" not in said and "lh3.googleusercontent.com" in said


# ------------------------------------------------------------------ the iCloud folder

def _file(folder: Path, name: str, when: dt.datetime) -> Path:
    path = folder / name
    path.write_bytes(name.encode())
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


@pytest.fixture
def cloud(tmp_path):
    folder = tmp_path / "cloud"
    folder.mkdir()
    _file(folder, "IMG_2.MOV", dt.datetime(2026, 12, 18, 23, 59))
    _file(folder, "IMG_1.HEIC", dt.datetime(2026, 12, 18, 0, 0, 5))
    _file(folder, "IMG_0.HEIC", dt.datetime(2026, 12, 17, 23, 59))
    _file(folder, "notes.txt", dt.datetime(2026, 12, 18, 12, 0))
    return icloud_photos.ICloudPhotos(folder)


def test_the_folder_is_listed_by_day_without_reading_a_file(cloud, monkeypatch):
    monkeypatch.setattr("builtins.open", lambda *a, **k: pytest.fail("a file was opened"))
    monkeypatch.setattr(icloud_photos, "picture", lambda path, stored: None)
    said = cloud.find(None, DAY, DAY, 10)
    assert [(h["id"], h["type"]) for h in said["hits"]] == [("IMG_1.HEIC", "photo"), ("IMG_2.MOV", "video")]
    assert dt.datetime.fromisoformat(said["hits"][0]["taken_at"]) == \
        dt.datetime(2026, 12, 18, 0, 0, 5).astimezone()
    assert said["more"] is False
    assert cloud.find(None, DAY, DAY, 1)["more"] is True
    said = cloud.find(None, DAY, DAY, 1, 1)
    assert [h["id"] for h in said["hits"]] == ["IMG_2.MOV"] and said["more"] is False


def test_a_placeholder_is_told_from_a_file_that_is_here():
    assert icloud_photos.is_placeholder(0x400000 | 0x20)
    assert not icloud_photos.is_placeholder(0x20)


def test_a_placeholders_picture_comes_from_the_cache_only(cloud, monkeypatch):
    asked = []
    monkeypatch.setattr(icloud_photos, "is_placeholder", lambda attributes: True)
    monkeypatch.setattr(icloud_photos, "picture", lambda path, stored: asked.append(stored))
    cloud.find(None, DAY, DAY, 10)
    assert asked == [False, False]


@pytest.mark.parametrize("name", ["../secret.jpg", "notes.txt", "gone.jpg", "C:/Windows/x.jpg", ""])
def test_only_a_photo_of_the_folder_is_opened(cloud, name, tmp_path):
    (tmp_path / "secret.jpg").write_bytes(b"no")
    with pytest.raises(Refused):
        cloud.fetch(name, tmp_path)


def test_a_file_is_read_and_left_as_it_was(cloud, tmp_path):
    path, name = cloud.fetch("IMG_1.HEIC", tmp_path)
    assert name == "IMG_1.HEIC" and Path(path).read_bytes() == b"IMG_1.HEIC"
    assert Path(path) == cloud.folder / "IMG_1.HEIC"


@pytest.mark.skipif(os.name != "nt", reason="asks the Windows shell for the picture")
def test_windows_gives_the_picture_of_a_file_that_is_here(tmp_path):
    Image.new("RGB", (900, 600), (200, 30, 30)).save(tmp_path / "red.jpg")
    img = icloud_photos.picture(tmp_path / "red.jpg", True)
    assert img is not None and img.width > img.height
    red, green, _ = img.getpixel((img.width // 2, img.height // 2))
    assert red > 150 and green < 90


# ----------------------------------------------------------------------- who may ask

class Shelf:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.fail = None

    def find(self, query, start, end, most, skip):
        if self.fail:
            raise self.fail
        return {"hits": [{"id": "x", "query": query, "from": str(start), "most": most,
                          "skip": skip}], "more": False}

    def fetch(self, given, folder):
        path = Path(folder) / "download"
        path.write_bytes(b"whole file")
        self.left = path
        return str(path), "תמונה.jpg"


@pytest.fixture
def asked(tmp_path):
    shelf = Shelf(tmp_path)
    httpd = photos_door.server({"google": shelf}, "right", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def ask(path, body, token="right"):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request("POST", path, json.dumps(body), {"Authorization": "Bearer " + token})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    ask.shelf, ask.httpd = shelf, httpd
    yield ask
    httpd.shutdown()
    httpd.server_close()


FIND = {"source": "google", "query": "masha", "date_from": "2026-12-18", "date_to": None, "max": 5}


def test_the_door_answers_on_loopback_and_to_its_token_only(asked):
    assert asked.httpd.server_address[0] == "127.0.0.1"
    assert asked("/find", FIND, token="wrong")[0] == 401
    assert asked("/find", FIND, token="")[0] == 401
    status, _, raw = asked("/find", FIND)
    assert status == 200
    assert json.loads(raw)["hits"] == [{"id": "x", "query": "masha", "from": "2026-12-18", "most": 5,
                                        "skip": 0}]
    assert json.loads(asked("/find", {**FIND, "skip": 40})[2])["hits"][0]["skip"] == 40


def test_a_file_is_sent_whole_and_the_doors_copy_is_removed(asked):
    status, headers, raw = asked("/fetch", {"source": "google", "id": "x"})
    assert (status, raw) == (200, b"whole file")
    assert headers["X-Name"] == "%D7%AA%D7%9E%D7%95%D7%A0%D7%94.jpg"
    until = time.monotonic() + 10  # it goes after the last byte is sent
    while asked.shelf.left.exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert not asked.shelf.left.exists()


def test_a_refusal_is_its_sentence_and_a_crash_says_no_address(asked):
    asked.shelf.fail = Refused("The page is gone", "browser")
    status, _, raw = asked("/find", FIND)
    assert status == 409 and json.loads(raw) == {"error": "The page is gone", "code": "browser"}
    asked.shelf.fail = Refused(google_photos.SIGN_IN, "sign-in")
    status, _, raw = asked("/find", FIND)
    assert status == 409 and json.loads(raw) == {
        "error": "Google Photos is not signed in on the PC", "code": "sign-in", "signed_in": False}
    asked.shelf.fail = RuntimeError("at https://photos.google.com/x?token=SECRET")
    status, _, raw = asked("/find", FIND)
    assert status == 500 and b"SECRET" not in raw and b"RuntimeError" in raw


# -------------------------------------------------------------------- in a real Chrome

if os.environ.get("CI"):
    import playwright  # noqa: F401 - CI installs it; there these tests must run


TO_SIGN_IN = "<script>location.href='https://accounts.google.com/v3/signin'</script>"


class Google:
    """Answers for Google inside the browser, behind the door's own guard."""

    def __init__(self):
        self.signed_in = True
        self.missing = ""
        self.passes = False  # the library leads to the sign-in once, and is led back to
        self.asked: list[str] = []
        self.page = PAGE

    def tap(self, context):
        context.route("**/*", self.answer)

    def answer(self, route):
        url = route.request.url
        self.asked.append(url)
        if not self.signed_in and "photos.google.com" in url:
            return route.fulfill(content_type="text/html", body=TO_SIGN_IN)
        if self.passes and "/search/" in url:
            return route.fulfill(content_type="text/html",
                                 body="<script>location.href='https://accounts.google.com/pass'</script>")
        if url == "https://accounts.google.com/pass":
            self.passes = False
            return route.fulfill(content_type="text/html", body="<script>setTimeout(() => "
                                 "location.href = 'https://photos.google.com/back', 500)</script>")
        if url == "https://photos.google.com/back":
            return route.fulfill(content_type="text/html", body="<body>Photos")
        if "/search/" in url and "/photo/" not in url:
            return route.fulfill(content_type="text/html", body=self.page)
        if "batchexecute" in url:
            return route.fulfill(content_type="application/json", body=BATCH)
        if "/photo/" in url:
            return route.fulfill(content_type="text/html", body="""<body><script>
                addEventListener('keydown', e => { if (e.shiftKey && e.code == 'KeyD')
                  location.href = 'https://video-downloads.googleusercontent.com/SECRET'; });
                </script></body>""")
        if "video-downloads" in url:
            return route.fulfill(body=b"the original", headers={
                "content-type": "image/heic",
                "content-disposition": 'attachment; filename="IMG_7.HEIC"'})
        if "lh3.googleusercontent.com" in url:
            buf = Path(self.tmp / "thumb.jpg")
            Image.new("RGB", (40, 30), "blue").save(buf)
            return route.fulfill(content_type="image/jpeg", body=buf.read_bytes())
        if self.missing and self.missing in url:
            return route.abort("namenotresolved")
        if url.startswith("https://accounts.google.com/"):
            return route.fulfill(content_type="text/html", body="Sign in")
        return route.abort()


@pytest.fixture
def google(tmp_path):
    pytest.importorskip("playwright")
    fake = Google()
    fake.tmp = tmp_path
    fake.door = google_photos.GooglePhotos(tmp_path / "profile", tap=fake.tap)
    return fake


def test_a_search_reads_the_results_and_scrolls_for_more(google):
    steps = []
    google.door.step = steps.append
    said = google.door.find("masha", DAY, DAY, 10)
    assert steps == ["start Chrome", "open the page", "search", "read the results"]
    assert google.door.seen.exists()
    assert [(h["id"], h["taken_at"], h["type"]) for h in said["hits"]] == [
        (PHOTO, "2026-12-18T19:30:00+02:00", "photo"),
        (VIDEO, "2026-12-18T19:31:00+02:00", "video"),
        (LATER, "2026-12-18T20:00:00+02:00", "photo")]
    assert all(h["picture"] for h in said["hits"]) and said["more"] is False
    assert "googleusercontent" not in json.dumps(said)
    assert any("/search/masha%2018%20December%202026" in u for u in google.asked)


def test_the_log_tells_what_a_search_read_and_nothing_of_the_photos(google, caplog):
    caplog.set_level("INFO")
    google.door.find("masha", DAY, DAY, 10)
    line = next(m for m in caplog.messages if m.startswith("results: "))
    assert line.startswith("results: 3 on the page, 3 of them read, 3 in the dates, in ")
    assert "answers: page 1k 2/2 2 items; EzkLib 0k 1/1 1 items" in line
    for private in ("masha", "AF1Qip", "http", "googleusercontent", "dedup", "Dec 18"):
        assert private not in caplog.text


def test_the_log_tells_a_search_that_could_not_be_read(google, caplog):
    caplog.set_level("INFO")
    google.page = '<a href="./search/Q2dZ/photo/AF1QipUnknown">x</a>'
    with pytest.raises(Refused, match="page has changed"):
        google.door.find("masha", None, None, 5)
    line = next(m for m in caplog.messages if m.startswith("results: "))
    assert line.startswith("results: 1 on the page, 0 of them read") and "answers: page 0k 0/0 0 items" in line
    assert "AF1Qip" not in caplog.text and "masha" not in caplog.text


@pytest.mark.parametrize("said, why", [
    ("Protocol error (Network.getResponseBody): Request content was evicted from inspector cache "
     "https://photos.google.com/search/secret", "evicted"),
    ("No resource with given identifier found", "No resource"),
    ("something about https://photos.google.com/search/secret", "ValueError"),
])
def test_an_answer_that_was_lost_is_told_by_its_kind_alone(said, why):
    assert google_photos._why_lost(ValueError(said)) == why


def test_an_answer_that_chrome_does_not_keep_is_read_all_the_same(google, monkeypatch, caplog):
    """As the PC's log told it: the page itself held no item, and Chrome, asked for the answer
    after the page had read it, had no data. It was so for one day's search and not the next's."""
    from playwright.sync_api import Error, Response

    text = Response.text

    def forgetful(response):
        if "batchexecute" in response.url:
            raise Error("Protocol error (Network.getResponseBody): No data found for resource "
                        "with given identifier")
        return text(response)

    monkeypatch.setattr(Response, "text", forgetful)
    caplog.set_level("INFO")
    google.page = """<body style="height: 9000px"><script>
        fetch('https://photos.google.com/_/PhotosUi/data/batchexecute?rpcids=EzkLib', {method: 'POST'})
          .then(r => r.text()).then(t => { document.body.insertAdjacentHTML('beforeend',
            '<a href="./search/Q2dZ/photo/%s">1</a><p>' + t.length + '</p>'); });
        </script></body>""" % LATER
    said = google.door.find("masha", DAY, DAY, 10)
    assert [h["id"] for h in said["hits"]] == [LATER] and said["more"] is False
    line = next(m for m in caplog.messages if m.startswith("results: "))
    assert "EzkLib 0k 1/1 1 items" in line and "lost" not in line


def test_results_that_were_not_read_are_said_to_be_missing(google):
    google.page = PAGE.replace("</div>", '<a href="./search/Q2dZ/photo/AF1QipUnknown">?</a></div>', 1)
    said = google.door.find("masha", DAY, DAY, 10)
    assert len(said["hits"]) == 3 and said["more"] is True
    assert google.door.find("masha", DAY, DAY, 10, 3) == {"hits": [], "more": False}


def test_the_next_results_are_those_after_the_ones_passed_over(google):
    pages = [google.door.find("masha", DAY, DAY, 1, skip) for skip in range(4)]
    assert [[h["id"] for h in said["hits"]] for said in pages] == [[PHOTO], [VIDEO], [LATER], []]
    assert [said["more"] for said in pages] == [True, True, False, False]


def test_results_too_far_to_be_read_in_time_are_an_error_and_not_the_end(google, monkeypatch):
    monkeypatch.setattr(google_photos, "FIND_SECONDS", 0)
    with pytest.raises(Refused, match="narrow the dates"):
        google.door.find("masha", DAY, DAY, 10, 40)


def test_a_hit_outside_the_dates_is_left_out(google):
    said = google.door.find("masha", dt.date(2026, 12, 19), dt.date(2026, 12, 19), 10)
    assert said["hits"] == []


def test_only_the_asked_original_is_downloaded(google, tmp_path):
    google.door.find("masha", None, None, 1)
    path, name = google.door.fetch(PHOTO, tmp_path)
    assert name == "IMG_7.HEIC" and Path(path).read_bytes() == b"the original"
    assert [u for u in google.asked if "/photo/" in u] == [
        "https://photos.google.com/search/Q2dZ/photo/" + PHOTO]
    with pytest.raises(Refused, match="photos_find"):
        google.door.fetch("AF1QipNeverFound", tmp_path)


def test_the_sign_in_window_opens_where_its_resolver_lets_it(monkeypatch, tmp_path):
    """Signed out, the library itself leads to www.google.com, which that Chrome cannot find."""
    ran = []
    monkeypatch.setattr(photos_door, "HOME_DIR", tmp_path)
    monkeypatch.setattr(photos_door, "_chrome", lambda: "chrome")
    monkeypatch.setattr(photos_door.subprocess, "run", lambda args, **_: ran.append(args))
    assert photos_door.sign_in() == 0
    opened = ran[0][-1].removeprefix("--app=")
    assert opened.startswith("https://accounts.google.com/") and opened.endswith(google_photos.HOME)
    assert google_photos.may_open(opened)
    assert google_photos.resolver(google_photos.SIGN_IN_PARTS) in ran[0]


def test_only_the_sign_in_window_finds_what_the_sign_in_needs_besides():
    search, window = google_photos.resolver(), google_photos.resolver(google_photos.SIGN_IN_PARTS)
    assert "EXCLUDE www.google.com" in window and "www.google.com" not in search
    assert window.startswith(search) and "MAP * ~NOTFOUND" in window


def test_signed_out_is_when_the_library_leads_to_the_sign_in(google, caplog):
    caplog.set_level("INFO")
    google.signed_in = False
    google.door.seen.touch()
    with pytest.raises(Refused, match="^Google Photos is not signed in on the PC$"):
        google.door.find("masha", None, None, 5)
    assert not google.door.seen.exists()
    assert "the library led to accounts.google.com" in caplog.text


def test_a_sign_in_that_leads_back_by_itself_is_no_sign_out(google, caplog):
    """So Google renews a session. It may lead back to another page than the one asked for."""
    caplog.set_level("INFO")
    google.passes = True
    assert google.door.find("masha", DAY, DAY, 10)["hits"]
    assert google.door.seen.exists() and "led back to the library by itself" in caplog.text
    assert "https://photos.google.com/back" in google.asked


def test_the_log_names_the_session_cookies_and_not_what_is_in_them(google, caplog):
    caplog.set_level("INFO")
    google.signed_in = False
    tap = google.door.tap

    def with_cookies(context):
        tap(context)
        context.add_cookies([
            {"name": "__Secure-1PSIDTS", "value": "SECRET", "url": google_photos.HOME,
             "expires": time.time() + 9999},
            {"name": "SID", "value": "SECRET", "url": google_photos.HOME},
            {"name": "OTHER", "value": "SECRET", "url": google_photos.HOME}])

    google.door.tap = with_cookies
    with pytest.raises(Refused):
        google.door.find("masha", None, None, 5)
    for when in ("opens", "closes"):
        assert ("Chrome %s with session cookies: SID __Secure-1PSIDTS, of 3 cookies; that outlast "
                "Chrome: __Secure-1PSIDTS, of 1 cookies" % when) in caplog.text
    assert "SECRET" not in caplog.text and "OTHER" not in caplog.text


def test_the_searches_run_in_the_chrome_of_the_sign_in(google, monkeypatch, tmp_path):
    """Google ties a sign-in to its browser: the same switches. That it is driven stays said."""
    monkeypatch.setattr(photos_door, "HOME_DIR", tmp_path)
    monkeypatch.setattr(photos_door, "_chrome", lambda: "chrome")
    from playwright.sync_api import BrowserType

    given, launch = {}, BrowserType.launch_persistent_context

    def launched(self, *args, **options):
        given.update(options)
        return launch(self, *args, **options)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", launched)
    with google.door.browser() as context:
        page = context.new_page()
        agent, driven = page.evaluate("[navigator.userAgent, navigator.webdriver]")
    assert driven is True and "--enable-automation" in given["args"]
    assert given["ignore_default_args"] is True and given["headless"] is False
    window = set(photos_door._sign_in_command("x")[2:-2])
    assert window == set(google_photos.same_chrome(tmp_path)[1:]) and window <= set(given["args"])
    assert "Headless" not in agent or "--headless=new" in given["args"]


class WebAccount(http.server.BaseHTTPRequestHandler):
    """What Chrome itself asks Google about the account that is signed in on a page."""

    # ListAccountsResponse, one account: its address (3), a valid session (9), its id (10)
    ACCOUNTS = base64.b64encode(b"\x0a\x12" b"\x1a\x09me@x.test" b"\x48\x01" b"\x52\x03123").decode()

    def do_GET(self):
        self.server.asked.append(self.path.split("?")[0])
        self.send_response(200)
        if self.path == "/signed-in":
            for name in ("SID", "SAPISID"):
                self.send_header("Set-Cookie", name + "=made-up; Path=/; Max-Age=9999")
        body = self.ACCOUNTS if self.path.startswith("/ListAccounts") else "Google"
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.do_GET()

    def log_message(self, *_):
        pass


def _signs_out(profile: Path, switches: list[str], wait: float) -> tuple[bool, list[str]]:
    """Whether this Chrome signs a page's account out by itself, and all it asked."""
    from playwright.sync_api import sync_playwright

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), WebAccount) as server:
        server.asked = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        at = "http://127.0.0.1:%d/" % server.server_port
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                str(profile), channel="chrome", headless=False, ignore_default_args=True,
                args=switches + [google_photos.resolver(("127.0.0.1",)), "--gaia-url=" + at,
                                 "--enable-automation", "--remote-debugging-pipe",
                                 *google_photos._without_a_screen(), "about:blank"])
            try:
                context.new_page().goto(at + "signed-in")
                until = time.monotonic() + wait
                while time.monotonic() < until and "/Logout" not in server.asked:
                    time.sleep(0.2)
            finally:
                context.close()
        server.shutdown()
        return "/Logout" in server.asked, server.asked


def test_chrome_does_not_sign_the_page_out_by_itself(tmp_path):
    """Chrome wants a page's account for itself too. When it cannot have it, as here, where its
    token's host is not found, it signs the page out. The switch ends that."""
    pytest.importorskip("playwright")
    switches = google_photos.same_chrome(tmp_path / "with")
    without = [s for s in google_photos.same_chrome(tmp_path / "without") if "browser-signin" not in s]
    assert len(without) == len(switches) - 1
    gone, asked = _signs_out(tmp_path / "without", without, 40)
    if not gone:
        pytest.skip("this Chrome does not do it without the switch either: %s" % asked)
    gone, asked = _signs_out(tmp_path / "with", switches, 20)
    assert not gone, asked


def test_a_host_that_a_page_misses_is_logged_once_and_by_its_name(google, caplog):
    caplog.set_level("INFO")
    google.page = PAGE + "".join('<img src="https://pictures.example/%d?SECRET">' % n for n in (1, 2))
    google.missing = "pictures.example"
    assert google.door.find("masha", DAY, DAY, 10)["hits"]
    assert caplog.text.count("not found here: pictures.example") == 1 and "SECRET" not in caplog.text


def test_the_end_of_the_log_is_told_in_whole_lines(monkeypatch, tmp_path):
    monkeypatch.setattr(photos_door, "HOME_DIR", tmp_path)
    assert photos_door._last_lines() == []
    (tmp_path / "door.log").write_text("".join(
        "2026-12-31 13:00:%02d,000 INFO line %d\n  its trace\n" % (n, n) for n in range(20)))
    assert photos_door._last_lines(2) == ["2026-12-31 13:00:%d,000 INFO line %d" % (n, n) for n in (18, 19)]


def test_results_that_cannot_be_read_are_an_error_and_not_an_empty_answer(google):
    google.page = '<a href="./search/Q2dZ/photo/AF1QipUnknown">x</a>'
    with pytest.raises(Refused, match="page has changed"):
        google.door.find("masha", None, None, 5)


def test_another_address_is_refused_and_logged(google, caplog):
    with google.door.browser() as context:
        page = context.new_page()
        with pytest.raises(Exception, match="ERR_BLOCKED_BY_CLIENT"):
            page.goto("https://mail.google.com/mail/?secret=1")
    assert google.asked == []
    assert "refused" in caplog.text and "mail.google.com" in caplog.text and "secret" not in caplog.text


def test_chrome_itself_finds_no_other_host(google, monkeypatch):
    """What a redirect leads to passes no route handler: Chrome's own resolver stops it."""
    class Local(http.server.BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self):
            Local.hits += 1
            self.send_response(200)
            self.end_headers()

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Local)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(google_photos, "may_open", lambda url: True)
    google.door.tap = lambda context: None
    try:
        with google.door.browser() as context:
            with pytest.raises(Exception, match="ERR_NAME_NOT_RESOLVED"):
                context.new_page().goto("http://127.0.0.1:%d/" % httpd.server_address[1])
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert Local.hits == 0
