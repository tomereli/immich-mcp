# -*- coding: utf-8 -*-
"""The page he signs in to Google on from his phone: who may open it, that its port is never
public, and a whole sign-in from a phone-sized page into a real Chrome.

Google is made up here: no account is used and nothing reaches the internet. The browser tests
need Playwright and Chrome, which CI has.
"""
from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "door"))
import apart  # noqa: E402
import his_chrome  # noqa: E402
import photos_door  # noqa: E402
import sign_in_page as sp  # noqa: E402

HOST, OWNER, PHONE = "pc.example.ts.net:8455", "him@example.com", "100.64.0.7"
HIS = {"Host": HOST, "Tailscale-User-Login": OWNER, "X-Forwarded-For": PHONE}
NODE = {"StableID": "nPhone"}


class Tailscale:
    """Its command line, with one PC, his phone, his laptop, another person's phone and a server."""

    def __init__(self, web=None, funnel=None):
        self.web, self.funnel, self.ran = dict(web or {}), dict(funnel or {}), []
        self.takes = True

    def __call__(self, args):
        words = args[1:]
        self.ran.append(words)
        said = {}
        if words == ["status", "--json"]:
            peers = [("nPhone", 7, "iOS", None), ("nLaptop", 7, "macOS", None), ("nHers", 8, "iOS", None),
                     ("nTagged", 7, "iOS", ["tag:x"])]
            said = {"Self": {"DNSName": "pc.example.ts.net.", "UserID": 7}, "User": {"7": {"LoginName": OWNER}},
                    "Peer": {i: {"ID": i, "UserID": u, "OS": o, "Tags": t} for i, u, o, t in peers}}
        elif words == ["serve", "status", "--json"]:
            said = {"Web": {"pc.example.ts.net:%d" % port: {"Handlers": {k: {"Proxy": v} for k, v in paths.items()}}
                            for port, paths in self.web.items()},
                    "AllowFunnel": {"pc.example.ts.net:%d" % port: on for port, on in self.funnel.items()}}
        elif words[0] == "whois":
            said = {"Node": NODE} if words[-1] == PHONE else {}
        elif words[0] == "serve" and words[-1] == "off":
            self.web.pop(sp.HTTPS, None)
        elif words[0] == "serve" and self.takes:
            self.web[sp.HTTPS] = {"/": words[-1]}
        return subprocess.CompletedProcess(args, 0, json.dumps(said), "")


# --------------------------------------------------------------------- its port

def test_only_his_own_phone_is_let_in_from_the_tailnet():
    assert sp.this_pc(Tailscale()) == ("pc.example.ts.net", OWNER, frozenset({"nPhone"}))


def test_the_port_goes_up_on_the_tailnet_and_comes_down():
    tail = Tailscale({8453: {"/immich/mcp": "http://127.0.0.1:3103/mcp"}})
    sp.put_up(tail)
    assert tail.web[sp.HTTPS] == {"/": sp.TARGET}
    assert not any("funnel" in words for words in tail.ran)
    assert sp.take_down(tail) is True and sp.take_down(tail) is False
    assert list(tail.web) == [8453]


@pytest.mark.parametrize("tail", [
    Tailscale({sp.HTTPS: {"/": "http://127.0.0.1:9000"}}),
    Tailscale({sp.HTTPS: {"/": sp.TARGET, "/more": "http://127.0.0.1:9000"}}),
    Tailscale({sp.HTTPS: {"/": sp.TARGET}}, {sp.HTTPS: True}),
])
def test_a_port_that_is_taken_or_public_is_refused(tail):
    before = json.dumps(tail.web)
    with pytest.raises(sp.Refused):
        sp.put_up(tail)
    assert json.dumps(tail.web) == before


def test_a_port_that_leads_elsewhere_is_left_alone():
    tail = Tailscale({sp.HTTPS: {"/": "http://127.0.0.1:9000"}})
    assert sp.take_down(tail) is False and tail.web


# --------------------------------------------------------------------- who may open it

class Nothing:
    """A window that only writes down what it is told."""

    def __init__(self):
        self.did, self.state, self.why, self.done = [], "closed", "", threading.Event()

    def look(self, width, height):
        return {"state": self.state, "why": self.why}

    def act(self, asked):
        self.did.append(asked)
        return asked.get("do") == "tap"

    def close(self):
        self.state = "closed"


@contextlib.contextmanager
def up(window, whois=lambda address: NODE if address == PHONE else {}, wait=0.1):
    server = sp._Server(("127.0.0.1", 0), sp.handler(window, HOST, OWNER, frozenset({"nPhone"}), whois, wait=wait))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def ask(path, body=None, **headers):
        line = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
        sent = {k: v for k, v in {**HIS, **{k.replace("_", "-"): v for k, v in headers.items()}}.items() if v}
        line.request("GET" if body is None else "POST", path, body, sent)
        answer = line.getresponse()
        said = answer.status, dict(answer.getheaders()), answer.read().decode()
        line.close()
        return said

    try:
        yield ask
    finally:
        server.shutdown()
        server.server_close()


def token_of(page):
    return page.split('const token = "', 1)[1].split('"', 1)[0]


def test_his_phone_gets_the_page_and_may_use_it():
    window = Nothing()
    with up(window) as ask:
        status, headers, page = ask("/")
        assert status == 200 and "{{token}}" not in page and headers["Cache-Control"] == "no-store"
        token = token_of(page)
        assert "'nonce-%s'" % token in headers["Content-Security-Policy"]
        assert json.loads(ask("/look?w=390&h=700&after=", X_Token=token)[2])["state"] == "closed"
        act = dict(X_Token=token, Origin="https://" + HOST)
        assert ask("/act", '{"do": "tap"}', **act)[0] == 204
        assert ask("/act", '{"do": "nothing"}', **act)[0] == 400
        assert ask("/act", "no", **act)[0] == 400
        assert ask("/act", '{"do": "tap"}', **{**act, "Origin": "https://evil.example"})[0] == 403
        assert ask("/act", '{"do": "tap"}', **{**act, "X_Token": "old"})[0] == 409
        assert ask("/look", X_Token="old")[0] == 409
        assert ask("/elsewhere")[0] == 404
    assert len(window.did) == 2


@pytest.mark.parametrize("headers, word", [
    ({"Host": "127.0.0.1:3106"}, "host"),
    ({"Tailscale-User-Login": "her@example.com"}, "login"),
    ({"Tailscale-User-Login": None}, "login"),
    ({"X-Forwarded-For": None}, "address"),
    ({"X-Forwarded-For": "100.64.0.9"}, "unknown"),
    ({"X-Forwarded-For": "203.0.113.9"}, "unknown"),
    ({"Tailscale-Funnel-Request": "?1"}, "public"),
])
def test_anyone_else_is_turned_away(headers, word):
    window = Nothing()
    with up(window) as ask:
        token = token_of(ask("/")[2])
        with_it = {**headers, "X-Token": token, "Origin": "https://" + HOST}
        for said in (ask("/", **headers), ask("/look", **with_it), ask("/act", '{"do": "tap"}', **with_it)):
            assert said[0] == 403 and said[2] == "403 (%s)" % word
    assert window.did == []


@pytest.mark.parametrize("node", [{"StableID": "nLaptop"}, {"StableID": "nPhone", "Tags": ["tag:x"]}])
def test_another_machine_with_his_login_is_turned_away(node):
    with up(Nothing(), whois=lambda address: node) as ask:
        assert ask("/")[2] == "403 (device)"


# --------------------------------------------------------------------- up and down

def test_the_page_is_up_until_he_is_signed_in(caplog):
    tail, window = Tailscale(), Nothing()
    page = sp.SignInPage(lambda: window, run=tail, linger=0, port=0)
    assert page.status()["up"] is False
    assert page.start() == {"up": True, "port": sp.HTTPS, "window": "closed", "why": "", "turned_away": []}
    assert page.start()["up"] and sp.HTTPS in tail.web  # asked twice, one page
    window.done.set()
    page._thread.join(20)
    assert page.status()["up"] is False and sp.HTTPS not in tail.web


def test_a_page_that_tailscale_does_not_take_is_not_up():
    tail = Tailscale()
    tail.takes = False
    page = sp.SignInPage(Nothing, run=tail, port=0)
    with pytest.raises(sp.Refused):
        page.start()
    assert page.status()["up"] is False


def test_what_a_killed_door_left_is_taken_down():
    tail = Tailscale({sp.HTTPS: {"/": sp.TARGET}})
    sp.SignInPage(Nothing, run=tail).sweep()
    assert tail.web == {}


def test_the_door_puts_it_up_only_for_its_key(monkeypatch, tmp_path, capsys):
    tail = Tailscale()
    page = sp.SignInPage(Nothing, run=tail, port=0)
    httpd = photos_door.server({}, "the-key", 0, page)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(photos_door, "PORT", httpd.server_address[1])
    monkeypatch.setattr(photos_door, "HOME_DIR", tmp_path)
    try:
        assert photos_door.main(["sign-in-page"]) == 1 and tail.ran == []
        (tmp_path / "token").write_text("the-key")
        assert photos_door.main(["sign-in-page"]) == 0
        assert photos_door.main(["status"]) == 0
        said = capsys.readouterr().out
        assert '"up": true' in said and "example" not in said
        page.stop()
        tail.web[sp.HTTPS] = {"/": "http://127.0.0.1:9000"}
        assert photos_door.main(["sign-in-page"]) == 1
        assert "port 8455 serves something else" in capsys.readouterr().out
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_searches_leave_the_profile_while_the_window_is_open(tmp_path):
    google = apart.Apart(lambda: None, tmp_path / "signed-in", unseen_seconds=0.2)
    google._start = lambda: None
    with google.aside():
        with pytest.raises(Exception, match="not signed in"):
            google.find("x")


# --------------------------------------------------------------------- the window, made up

class Chrome:
    """Goes through `places` one look of the watch at a time."""

    def __init__(self, places):
        self.places, self.went, self.closed = list(places), [], False
        self.looks, self.each = 0, lambda looks: None

    def tap(self, x, y):
        pass

    def fields(self):
        self.looks += 1
        self.each(self.looks)
        self.at, self.names = self.places.pop(0) if len(self.places) > 1 else self.places[0]
        if not self.at:
            raise his_chrome.Broken("Chrome did not answer")
        return {"at": self.at, "fields": []}

    def cookies(self, url):
        return set(self.names)

    def go(self, url):
        self.went.append(url)

    def close(self):
        self.closed = True


def watched(monkeypatch, tmp_path, places, ends=None, acts=None, **more):
    """The window after its watch: ended at look `ends`, and tapped by him at look `acts`."""
    chrome = Chrome(places)
    monkeypatch.setattr(sp, "HisChrome", lambda command: chrome)
    window = sp.Window(lambda address: [address], tmp_path / "profile", contextlib.nullcontext, **more)
    (tmp_path / "signed-in").touch()
    chrome.each = lambda looks: (looks == ends and window._stop.set(),
                                 looks == acts and window.act({"do": "tap", "x": 1, "y": 1}))
    window._stop.wait = lambda seconds=None: window._stop.is_set()
    window.open()
    window._thread.join(20)
    assert chrome.closed
    return window, chrome


@pytest.mark.parametrize("cookies", [["SID"], ["another"], []])
def test_signed_in_is_when_the_library_stays_open(monkeypatch, tmp_path, cookies):
    window, chrome = watched(monkeypatch, tmp_path, [
        ("https://accounts.google.com/v3/signin", []), ("https://photos.google.com/", cookies)])
    assert window.state == "done" and chrome.went == []


def test_a_library_that_leads_on_is_not_a_sign_in(monkeypatch, tmp_path):
    window, _ = watched(monkeypatch, tmp_path, [
        ("https://photos.google.com/", []), ("https://photos.google.com/", []),
        ("https://accounts.google.com/v3/signin", [])] * 3, ends=12)
    assert window.state == "closed"


@pytest.mark.parametrize("begun, open_still", [(True, True), (False, False)])
def test_once_he_has_begun_the_window_waits_longer(tmp_path, begun, open_still):
    window = sp.Window(lambda address: [address], tmp_path / "profile", contextlib.nullcontext, idle=5, away=60)
    window._looked, window._begun = sp.time.monotonic() - 30, begun
    chrome = Chrome([("https://accounts.google.com/v3/signin", [])])
    chrome.each = lambda looks: window._stop.set()
    window._stop.wait = lambda seconds=None: window._stop.is_set()
    assert window._watch(chrome) is False and bool(chrome.looks) is open_still


def test_signed_in_is_when_the_library_opens_with_googles_cookie(monkeypatch, tmp_path):
    window, chrome = watched(monkeypatch, tmp_path, [
        ("https://accounts.google.com/v3/signin", []), ("https://accounts.google.com/x", ["SID"]),
        ("https://photos.google.com/", ["SID"])])
    assert window.state == "done" and window.done.is_set() and chrome.went == []
    assert (tmp_path / "signed-in").exists()


def test_a_last_page_that_this_chrome_does_not_find_leads_on_to_the_library(monkeypatch, tmp_path):
    window, chrome = watched(monkeypatch, tmp_path, [
        ("chrome-error://chromewebdata/", ["SID"]), ("https://photos.google.com/", ["SID"])])
    assert window.state == "done" and chrome.went == [sp.HOME]


ABOUT = ("https://www.google.com/photos/about/", ["SID"])


def test_a_page_that_has_not_opened_yet_is_waited_for(monkeypatch, tmp_path):
    window, chrome = watched(monkeypatch, tmp_path, [
        ("about:blank", ["SID"])] * 5 + [("https://accounts.google.com/v3/signin", ["SID"])], ends=12)
    assert chrome.went == [] and window.state == "closed"


def test_a_cookie_that_google_no_longer_takes_is_not_a_sign_in(monkeypatch, tmp_path):
    window, chrome = watched(monkeypatch, tmp_path, [ABOUT], ends=30)
    assert window.state == "closed" and not window.done.is_set() and not (tmp_path / "signed-in").exists()
    assert chrome.went == [sp.HOME] * 3 + [sp.SIGN_IN_PAGE]  # and then the page is his


def test_after_such_a_cookie_he_can_still_sign_in(monkeypatch, tmp_path):
    window, chrome = watched(monkeypatch, tmp_path, [ABOUT] * 4 + [
        ("https://accounts.google.com/v3/signin", ["SID"])] * 3 + [
        ("chrome-error://chromewebdata/", ["SID"]), ("https://photos.google.com/", ["SID"])], acts=6)
    assert window.state == "done" and chrome.went == [sp.HOME] * 3 + [sp.SIGN_IN_PAGE, sp.HOME]


def test_a_question_without_an_answer_does_not_end_the_window(monkeypatch, tmp_path):
    window, _ = watched(monkeypatch, tmp_path, [("", [])] * 4 + [("https://photos.google.com/", ["SID"])])
    assert window.state == "done"
    window, _ = watched(monkeypatch, tmp_path, [("", [])])
    assert window.state == "failed" and window.why == "Chrome did not answer"


def test_a_window_nobody_looks_at_closes_and_opens_again(monkeypatch, tmp_path):
    window, _ = watched(monkeypatch, tmp_path, [("https://accounts.google.com/", [])], idle=-1)
    first = window._thread
    assert window.state == "closed" and not window.done.is_set() and not (tmp_path / "signed-in").exists()
    window.open()
    assert window._thread is not first
    window.close()


def test_a_failure_is_told_by_its_kind_alone(monkeypatch, tmp_path, caplog):
    def fails(command):
        raise ValueError("SECRET")
    monkeypatch.setattr(sp, "HisChrome", fails)
    window = sp.Window(lambda address: [address], tmp_path / "profile", contextlib.nullcontext)
    assert window.look(390, 700)["state"] in ("opening", "failed")
    window._thread.join(20)
    assert window.look(390, 700) == {"state": "failed", "why": "ValueError"} and "SECRET" not in caplog.text


# --------------------------------------------------------------------- in a real Chrome

if os.environ.get("CI"):
    import playwright  # noqa: F401 - CI installs it; there these tests must run

EMAIL, PASSWORD = "someone@example.com", 'p"\\a s&s<w>ö1'
FORM = """<!doctype html><style>input {box-sizing: border-box}</style><body style="margin:0;height:3000px"><form action="%s" method="post">
<input name="hidden" type="password" tabindex="-1" aria-hidden="true" style="position:absolute;top:0">
<input name="x" type="%s" value="old" style="position:absolute;left:20px;top:120px;width:300px;height:44px">
<button style="position:absolute;left:220px;top:200px;width:100px;height:44px">Next</button></form>"""


class FakeGoogle(http.server.BaseHTTPRequestHandler):
    given: list = []

    def log_message(self, *args):
        pass

    def answer(self, body, status=200, **headers):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path == "/signed-in":  # on the library's host
            return self.answer("", 302, Set_Cookie="SID=x; Path=/", Location="/")
        self.answer(FORM % ("/email", "email") if self.path == "/start" else "<body>Your photos")

    def do_POST(self):
        said = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True)
        self.given.append(said["x"][0])
        if self.path == "/email":
            return self.answer(FORM % ("/password", "password"))
        self.answer("", 302, Location="http://localhost:%d/signed-in" % self.server.server_address[1])


@pytest.fixture
def fake_google():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogle)
    FakeGoogle.given = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def headless():
    """A window where there is a screen, as on the PC."""
    return [] if os.name == "nt" or os.environ.get("DISPLAY") else ["--headless=new"]


def test_he_signs_in_from_a_phone_sized_page(fake_google, tmp_path, caplog):
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    caplog.set_level(logging.DEBUG)
    window = sp.Window(lambda address: [photos_door._chrome(), "--user-data-dir=%s" % (tmp_path / "profile"),
                                        "--no-first-run", "--no-default-browser-check", *headless(),
                                        "--app=" + address],
                       tmp_path / "profile", contextlib.nullcontext,
                       address="http://127.0.0.1:%d/start" % fake_google, home="http://localhost:%d/" % fake_google)
    with up(window, wait=2) as ask, sync_playwright() as p:
        def tailscaled(route):
            """What `tailscale serve` does: his request, on 127.0.0.1, with who he is on it."""
            asked, at = route.request, urlsplit(route.request.url)
            sent = {k: v for k, v in asked.headers.items() if k in ("x-token", "origin", "content-type")}
            if asked.method == "POST":
                sent.setdefault("origin", "https://" + HOST)
            try:
                status, headers, body = ask(at.path + ("?" + at.query if at.query else ""),
                                            asked.post_data_buffer if asked.method == "POST" else None, **sent)
                route.fulfill(status=status, headers=headers, body=body)
            except Exception:  # noqa: BLE001 - the page is closing
                pass

        browser = p.chromium.launch(channel="chrome", chromium_sandbox=False)
        try:
            phone = browser.new_context(viewport={"width": 390, "height": 740}, has_touch=True, is_mobile=True)
            page = phone.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", tailscaled)
            page.goto("https://%s/" % HOST)

            field = page.locator("#window input")
            field.wait_for(timeout=90_000)
            assert field.count() == 1 and field.get_attribute("type") == "email"  # the hidden one is not there
            box, view = field.bounding_box(), page.locator("#window").bounding_box()
            assert [round(box[k]) for k in ("x", "y", "width", "height")] == [20, 120, 300, 44]
            assert view["width"] == 390
            field.tap()
            field.press_sequentially(EMAIL)
            page.touchscreen.tap(270, 222)  # Next, in the picture

            page.locator('#window input[type="password"]').wait_for(timeout=30_000)
            assert FakeGoogle.given == [EMAIL]
            field.tap()
            field.press_sequentially(PASSWORD)
            field.press("Enter")
            page.get_by_text("נכנסת ל-Google.").wait_for(timeout=60_000)
            assert FakeGoogle.given == [EMAIL, PASSWORD] and errors == []
        finally:
            browser.close()
    assert window.state == "done" and (tmp_path / "signed-in").exists()
    assert PASSWORD not in caplog.text and EMAIL not in caplog.text


def test_what_he_does_reaches_the_window(fake_google, tmp_path):
    pytest.importorskip("playwright")
    chrome = his_chrome.HisChrome([photos_door._chrome(), "--user-data-dir=%s" % (tmp_path / "profile"),
                                   "--no-first-run", *headless(), "--app=http://127.0.0.1:%d/start" % fake_google])
    try:
        chrome.size(390, 700)
        until = time.monotonic() + 30
        while not chrome.fields()["fields"] and time.monotonic() < until:
            time.sleep(0.2)
        assert chrome.fields()["fields"][0]["y"] == 120
        first = chrome.picture()
        assert first == chrome.picture() and first.startswith("/9j/")
        chrome.scroll(100, 300, 50)
        until = time.monotonic() + 10
        while chrome.fields()["fields"][0]["y"] == 120 and time.monotonic() < until:
            time.sleep(0.1)
        assert chrome.fields()["fields"][0]["y"] == 70
        chrome.fill(170, 92, "")
        chrome.write("a@bc")
        chrome.key("Backspace")
        chrome.key("Enter")
        until = time.monotonic() + 10
        while not FakeGoogle.given and time.monotonic() < until:
            time.sleep(0.1)
        assert FakeGoogle.given == ["a@b"]
        chrome._page.close()  # as after a question without an answer
        assert chrome.fields()["fields"][0]["w"] == 300 and len(chrome.picture()) > 1000
        shown = chrome._ask("Runtime.evaluate", expression="innerWidth", returnByValue=True)
        assert shown["result"]["value"] == 390
        with pytest.raises(his_chrome.Broken) as said:
            chrome._page.ask("Input.nothing", text="SECRET")
        assert "SECRET" not in str(said.value)
    finally:
        chrome.close()
    assert chrome._process.poll() is not None
