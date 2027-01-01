# -*- coding: utf-8 -*-
"""Google Photos through its own web page, in a Chrome profile that can go nowhere else.

Google's API cannot search a library, so the page is asked: the address of a search is
opened, the results are read off the page and off the answers the page itself receives,
and a chosen original is downloaded with the page's own shortcut, Shift+D.

Two things keep the browser to Google Photos. Every navigation is checked before it
starts, and Chrome runs with a resolver that knows only Google's hosts, which also covers
what a redirect leads to. The browser is open only while a question is answered.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional
from urllib.parse import parse_qs, quote, urlsplit

from refused import Refused

log = logging.getLogger("photos_door")

LIBRARY = "photos.google.com"
HOME = "https://" + LIBRARY + "/"
SIGN_IN = "Google Photos is not signed in on the PC"
# What a question is at, as a report names it.
START_CHROME, OPEN_PAGE, SEARCH, READ, DOWNLOAD = (
    "start Chrome", "open the page", "search", "read the results", "download")
# Signed out, the library leads to a page about Google Photos on this host.
ABOUT_HOST = "www.google.com"
# So its sign-in window opens here, and Google leads on to the library.
SIGN_IN_PAGE = "https://accounts.google.com/ServiceLogin?continue=" + HOME
# What may be navigated to: the library, the sign-in, and where downloads come from.
SIGN_IN_HOSTS = ("accounts.google.com", "accounts.google.co.il", "accounts.youtube.com")
FILES = (".googleusercontent.com", ".usercontent.google.com", "lh3.google.com")
# What a page may load besides: Google's own scripts, styles and fonts.
PARTS = ("apis.google.com", "fonts.googleapis.com", ".gstatic.com")
# Besides those, for the sign-in window, where a person sits and no search runs: the check
# that Google's sign-in page loads, its waiting for a yes on a phone, and what it may ask last.
SIGN_IN_PARTS = ("www.google.com", "gds.google.com", "myaccount.google.com", ".clients6.google.com")

FIND_SECONDS = 60.0
FIRST_RESULT_SECONDS = 15.0
QUIET_ROUNDS = 5  # scrolls that bring nothing before the results are taken to be at their end
DOWNLOAD_START_MS = 20_000
PASSING_MS = 10_000  # for Google's sign-in to lead back by itself, as it does to renew a session
REMEMBERED = 2000

VIDEO_KEY = "76647426"  # in an item's trailing dict when the item is a video
_DATA = re.compile(r"AF_initDataCallback\(\{key: '[^']+',.*?data:(.*?), sideChannel: \{\}\}\);", re.S)
_ITEM_ADDRESS = re.compile(r"/photo/([\w-]+)")
_MONTHS = ("January February March April May June July August September October November "
           "December").split()


def _at(url: str, hosts: tuple) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
            and any(host.endswith(h) if h.startswith(".") else host == h for h in hosts))


def may_open(url: str) -> bool:
    return _at(url, (LIBRARY,) + SIGN_IN_HOSTS + FILES)


def resolver(more: tuple = ()) -> str:
    """Chrome's switch for a resolver that finds only these hosts, and `more`."""
    known = ["*" + h if h.startswith(".") else h
             for h in (LIBRARY,) + SIGN_IN_HOSTS + FILES + PARTS + more]
    return "--host-resolver-rules=" + ", ".join(["MAP * ~NOTFOUND"] + ["EXCLUDE " + h for h in known])


def same_chrome(profile: Path) -> List[str]:
    """The switches of the sign-in window and of the searches alike. Google ties a sign-in to
    the browser it was made in, so what searches is that same ordinary Chrome.

    Chrome's own setting "Allow Chrome sign-in" is off. With it on, Chrome wants an account that
    signs in on a page for itself too, asks for its token at a host that is not found here, and
    then signs the page's account out."""
    return ["--user-data-dir=" + str(profile), "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--allow-browser-signin=false"]


def session_cookies(names: Any) -> str:
    """For the log: which cookies of a Google session there are, by name, never what is in them."""
    names = set(names)
    return "%s, of %d cookies" % (" ".join(sorted(n for n in names if "SID" in n)) or "none", len(names))


def search_words(query: Optional[str], start: Optional[date], end: Optional[date]) -> str:
    """The query with its dates as Google's search takes them: a day, a month or a year."""
    words = [query.strip()] if query and query.strip() else []
    if start and end and start.year == end.year:
        when = [str(start.year)]
        if start.month == end.month:
            when.insert(0, _MONTHS[start.month - 1])
            if start.day == end.day:
                when.insert(0, str(start.day))
        words += when
    if not words:
        raise Refused("With dates and no query, date_from and date_to must be in one year.")
    return " ".join(words)


class Item(NamedTuple):
    taken: datetime
    video: bool
    picture: str  # an address: it never leaves this module

    @property
    def taken_at(self) -> str:
        return self.taken.isoformat()


def _item(raw: List[Any]) -> Optional[tuple]:
    """(id, Item) for a list with the shape of a photo or a video, else None."""
    try:
        given, picture, taken = raw[0], raw[1][0], raw[2]
        shift = raw[4] if len(raw) > 4 and isinstance(raw[4], int) else 0
        if not (isinstance(given, str) and isinstance(picture, str) and isinstance(taken, int)
                and _at(picture, FILES)):
            return None
        at = datetime.fromtimestamp(taken / 1000, timezone(timedelta(milliseconds=shift)))
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return given, Item(at, isinstance(raw[-1], dict) and VIDEO_KEY in raw[-1], picture)


def items_of(data: Any) -> Dict[str, Item]:
    """Every photo and video anywhere in Google's data, known by its shape: where the list
    stands in an answer differs from one call to the next, the shape of an item does not."""
    found: Dict[str, Item] = {}
    waiting = [data]
    while waiting:
        here = waiting.pop()
        if isinstance(here, dict):
            waiting += reversed(list(here.values()))
        elif isinstance(here, list):
            item = _item(here)
            if item:
                found.setdefault(*item)
            else:
                waiting += reversed(here)
    return found


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def data_in(text: str) -> List[Any]:
    """The data a page carries inside it, or a batchexecute answer, whole or in chunks."""
    found = [_json(raw) for raw in _DATA.findall(text)]
    if text.startswith(")]}'"):
        for chunk in map(_json, [text[4:], *text.splitlines()[1:]]):
            for entry in chunk if isinstance(chunk, list) else []:
                if (isinstance(entry, list) and len(entry) > 2 and entry[0] == "wrb.fr"
                        and isinstance(entry[2], str)):
                    found.append(_json(entry[2]))
    return found


def told(url: str) -> str:
    """For the log: which call of Google's an answer is, by its code name, never its address."""
    parts = urlsplit(url)
    if not parts.path.endswith("/batchexecute"):
        return "page"
    return re.sub(r"[^\w,]", "", ",".join(parse_qs(parts.query).get("rpcids", [])))[:40] or "batch"


def _why_lost(exc: Exception) -> str:
    """The kind of a failed read. Only the words known here: an error's own may hold an address."""
    said = str(exc)
    return next((word for word in ("evicted", "No resource", "No data", "redirect", "closed")
                 if word in said), type(exc).__name__)


def _without_a_screen() -> List[str]:
    """The PC has one. Where the tests run there may be none."""
    return [] if os.name == "nt" or os.environ.get("DISPLAY") else ["--headless=new"]


def seen_file(profile: Path) -> Path:
    """There while the last thing known of this profile is that it is signed in."""
    return Path(profile).parent / "signed-in"


class _LedBack(Exception):
    """Google's sign-in took the page and gave the library back. It is to be opened again."""


class Answer(NamedTuple):
    """One of Google's answers, held here from the moment it came."""
    name: str
    text: str
    lost: str  # why it could not be read, in one word


class GooglePhotos:
    def __init__(self, profile: Path, tap: Optional[Callable] = None):
        self.profile = Path(profile)
        self.tap = tap  # the tests answer for Google here
        self.step: Callable[[str], None] = lambda name: None  # told each step as it begins
        self.seen = seen_file(profile)
        self._found: Dict[str, str] = {}  # {id: its address} for what searches returned
        self._refused: set = set()  # hosts this browser was kept from
        self._missing: set = set()  # hosts that a page asked for and this browser does not find
        self._way: List[str] = []  # hosts that pages were led through, in order

    # ------------------------------------------------------------- the browser

    def _guard(self, context: Any) -> None:
        def refuse(url: str) -> None:
            host = urlsplit(url).hostname or urlsplit(url).scheme or "nowhere"
            self._refused.add(host)
            log.warning("refused a navigation to %s", host)

        def on_route(route: Any) -> None:
            request = route.request
            if request.is_navigation_request() and not may_open(request.url):
                refuse(request.url)
                return route.abort("blockedbyclient")
            return route.fallback()

        def on_request(request: Any) -> None:
            if request.is_navigation_request():
                host = urlsplit(request.url).hostname or ""
                if self._way[-1:] != [host]:
                    self._way.append(host)
            # A redirect passes no route. The resolver stops it, and this writes it down.
            if request.redirected_from and request.is_navigation_request() and not may_open(request.url):
                refuse(request.url)

        def on_failed(request: Any) -> None:
            host = urlsplit(request.url).hostname
            if host and host not in self._missing and "NAME_NOT_RESOLVED" in (request.failure or ""):
                self._missing.add(host)
                log.info("a page asked for a host that is not found here: %s", host)

        context.route("**/*", on_route)
        context.on("request", on_request)
        context.on("requestfailed", on_failed)

    @contextmanager
    def browser(self) -> Iterator[Any]:
        from playwright.sync_api import Error, sync_playwright

        self.profile.mkdir(parents=True, exist_ok=True)
        self._refused.clear()
        self._missing.clear()
        self._way.clear()
        self.step(START_CHROME)
        with sync_playwright() as p:
            try:
                # Without Playwright's own switches, which make another browser of it: headless,
                # and with parts of Chrome turned off that keep a session alive. One of them is
                # given back: a site is told that this Chrome is driven, and may turn it away.
                context = p.chromium.launch_persistent_context(
                    str(self.profile), channel="chrome", headless=False, accept_downloads=True,
                    service_workers="block", locale="en-US",
                    viewport={"width": 1600, "height": 2400}, ignore_default_args=True,
                    args=same_chrome(self.profile) + [
                        resolver(), "--enable-automation", "--remote-debugging-pipe",
                        # The page is drawn, and scrolls, also while something covers the window.
                        "--disable-features=CalculateNativeWinOcclusion",
                        "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                        "--hide-crash-restore-bubble", *_without_a_screen(), "about:blank"],
                    timeout=60_000)
            except Error as exc:
                log.warning("Chrome did not start: %s", exc)
                if not self.seen.exists():  # its sign-in window may be open and waiting
                    raise Refused(SIGN_IN, "sign-in") from None
                raise Refused("The photos browser did not start on the PC. If its sign-in window is "
                              "open there, close it and try again.", "browser") from None
            try:
                if self.tap:
                    self.tap(context)
                self._guard(context)  # last, so it is asked first
                self._log_session(context, "opens")
                yield context
            finally:
                self._log_session(context, "closes")
                context.close()

    @staticmethod
    def _log_session(context: Any, when: str) -> None:
        """What a session holds before a search and after it tells what became of a lost one."""
        from playwright.sync_api import Error

        try:
            there = context.cookies([HOME, SIGN_IN_PAGE])
        except Error:
            return
        log.info("Chrome %s with session cookies: %s; that outlast Chrome: %s", when,
                 session_cookies(c["name"] for c in there),
                 session_cookies(c["name"] for c in there if c["expires"] > 0))

    def _signed_out(self, led_to: str) -> Refused:
        self.seen.unlink(missing_ok=True)
        log.info("signed out: the library led to %s, by %s", led_to, " > ".join(self._way))
        return Refused(SIGN_IN, "sign-in")

    def _still_there(self, page: Any) -> None:
        from playwright.sync_api import Error

        parts = urlsplit(page.url)
        if parts.hostname in SIGN_IN_HOSTS:
            try:
                page.wait_for_url(lambda at: urlsplit(at).hostname == LIBRARY, wait_until="commit",
                                  timeout=PASSING_MS)
            except Error:
                pass
            else:
                raise _LedBack()
        if (parts.hostname in SIGN_IN_HOSTS or parts.path.startswith("/about")
                or (parts.scheme == "chrome-error" and ABOUT_HOST in self._refused)):
            raise self._signed_out(parts.hostname if parts.scheme == "https" else ABOUT_HOST)

    def _twice(self, page: Any, do: Callable[[], Any]) -> Any:
        """`do`, and once more when Google's sign-in led back by itself in the middle of it:
        what it led to may be another page than the one asked for."""
        for _ in range(2):
            try:
                return do()
            except _LedBack:
                log.info("Google's sign-in led back to the library by itself")
        raise self._signed_out(SIGN_IN_HOSTS[0])

    def _open(self, page: Any, url: str) -> Any:
        from playwright.sync_api import Error

        self.step(OPEN_PAGE)
        try:
            response = page.goto(url, wait_until="commit", timeout=45_000)
            self._still_there(page)
            page.wait_for_load_state("domcontentloaded", timeout=45_000)
        except Error as exc:
            log.warning("a page did not open: %s", exc)
            response = None
        self._still_there(page)
        if response is None:
            raise Refused("Google Photos could not be opened from the PC.", "browser")
        # Google keeps whoever is signed out away from the library. So the page tells, and not
        # the names of its cookies, which were once not there though the library was open.
        self.seen.touch()
        return response

    # ---------------------------------------------------------------- the search

    def find(self, query: Optional[str], start: Optional[date], end: Optional[date],
             most: int, skip: int = 0) -> Dict[str, Any]:
        words = search_words(query, start, end)
        with self.browser() as context:
            page = context.new_page()
            answers: List[Answer] = []
            others: List[str] = []  # for the log: what else the page fetched from the library

            def on_response(response: Any) -> None:
                parts = urlsplit(response.url)
                if "/batchexecute" not in response.url and parts.hostname == LIBRARY \
                        and response.request.resource_type in ("xhr", "fetch"):
                    name = parts.path.rsplit("/", 1)[-1]
                    others.append(name if re.fullmatch(r"[A-Za-z]{1,24}", name) else "other")

            page.on("response", on_response)
            self._keep_answers(context, page, answers)

            def search() -> tuple:
                answers.clear()
                opened = self._open(page, HOME + "search/" + quote(words, safe="") + "?hl=en")
                answers.insert(0, self._answer(opened.url, opened.text))
                self.step(SEARCH)
                try:
                    return self._results(page, answers, start, end, most, skip)
                finally:
                    if others:
                        log.info("the page also fetched: %s", " ".join(sorted(set(others))[:12]))

            hits, more = self._twice(page, search)
            shown = context.new_page()
            said = [{"id": given, "taken_at": item.taken_at, "type": "video" if item.video else "photo",
                     "picture": self._picture(shown, item)} for given, item in hits]
        return {"hits": said, "more": more}

    @staticmethod
    def _answer(url: str, read: Callable[[], str]) -> Answer:
        from playwright.sync_api import Error

        try:
            return Answer(told(url), read(), "")
        except Error as exc:
            return Answer(told(url), "", _why_lost(exc))

    def _keep_answers(self, context: Any, page: Any, answers: List[Answer]) -> None:
        """Reads each answer on its way to the page, which waits for it that long.

        Chrome does not keep every answer that a page has read. Asked afterwards for one, it
        may say that it has no data, and the results in it were lost, a different one each time."""
        from playwright.sync_api import Error

        chrome = context.new_cdp_session(page)

        def on_paused(paused: Any) -> None:
            given = {"requestId": paused["requestId"]}

            def read() -> str:
                got = chrome.send("Fetch.getResponseBody", given)
                body = got["body"]
                return base64.b64decode(body).decode("utf-8", "replace") if got["base64Encoded"] else body

            if "responseStatusCode" in paused:
                answers.append(self._answer(paused["request"]["url"], read))
            try:
                chrome.send("Fetch.continueRequest", given)
            except Error:  # the page has gone
                pass

        chrome.on("Fetch.requestPaused", on_paused)
        chrome.send("Fetch.enable", {"patterns": [
            {"urlPattern": HOME + "*/batchexecute*", "requestStage": "Response"}]})

    def _results(self, page: Any, answers: List[Answer], start: Optional[date], end: Optional[date],
                 most: int, skip: int) -> tuple:
        """`most` results in the page's order, after the first `skip`, and whether there may be more.

        The page says which items are results, and its data says when each was taken."""
        from playwright.sync_api import Error

        known: Dict[str, Item] = {}
        order: Dict[str, str] = {}
        read: List[str] = []  # for the log: each answer, by its size and what was found in it
        began, quiet, rounds = time.monotonic(), 0, 0
        while True:
            rounds += 1
            while answers:
                answer = answers.pop(0)
                if answer.lost:
                    read.append("%s lost %s" % (answer.name, answer.lost))
                    continue
                data = data_in(answer.text)
                items = items_of(data)
                read.append("%s %dk %d/%d %d items" % (
                    answer.name, len(answer.text) // 1024, sum(d is not None for d in data), len(data), len(items)))
                for given, item in items.items():
                    known.setdefault(given, item)
            before = len(order)
            try:
                addresses = page.eval_on_selector_all(
                    'a[href*="/photo/"]', "all => all.map(a => a.href)")
            except Error:  # the page is on its way elsewhere
                addresses = []
            for address in addresses:
                item = _ITEM_ADDRESS.search(address)
                if item:
                    order.setdefault(item.group(1), address)
            if order and not before:
                self.step(READ)
            hits = [(given, known[given]) for given in order if given in known
                    and (not start or known[given].taken.date() >= start)
                    and (not end or known[given].taken.date() <= end)]
            spent = time.monotonic() - began
            quiet = 0 if len(order) > before else quiet + 1
            out_of_time = spent > FIND_SECONDS
            unread = any(given not in known for given in order)
            at_the_end = quiet >= QUIET_ROUNDS and (
                (order and not unread) or spent > FIRST_RESULT_SECONDS)
            if len(hits) > skip + most or out_of_time or at_the_end:
                break
            self._still_there(page)
            page.mouse.move(800, 1200)
            page.mouse.wheel(0, 2000)
            page.wait_for_timeout(800)
        log.info("results: %d on the page, %d of them read, %d in the dates, in %d rounds of %.1f s; "
                 "answers: %s", len(order), sum(given in known for given in order), len(hits), rounds,
                 spent, "; ".join(read[:12]) + ("; and %d more" % (len(read) - 12) if read[12:] else ""))
        self._still_there(page)
        if order and not any(given in known for given in order):
            raise Refused("Google Photos' page has changed: there are results, and this server can "
                          "no longer read them.", "browser")
        if out_of_time and 0 < len(hits) <= skip:
            raise Refused("There are more results than can be read in one search: narrow the dates.")
        wanted = hits[skip:skip + most]
        for given, _ in wanted:
            if _at(order[given], (LIBRARY,)):
                self._found.pop(given, None)
                self._found[given] = order[given]
        for old in list(self._found)[:-REMEMBERED]:
            del self._found[old]
        # What could not be read is said to be missing, but not again past the last result:
        # whoever asks for the next ones until there are no more would never be done.
        return wanted, len(hits) > skip + most or out_of_time or (unread and bool(wanted or not skip))

    @staticmethod
    def _picture(page: Any, item: Item) -> Optional[str]:
        from playwright.sync_api import Error

        try:
            response = page.goto(item.picture + "=w512-h512-no", wait_until="commit", timeout=15_000)
            if response and response.ok and response.headers.get("content-type", "").startswith("image/"):
                return base64.b64encode(response.body()).decode("ascii")
        except Error:
            pass
        return None

    # -------------------------------------------------------------- the original

    def fetch(self, given: str, folder: Path) -> tuple:
        """Download one item that a search returned into `folder`: (path, file name)."""
        from playwright.sync_api import Error, TimeoutError as Late

        address = self._found.get(given)
        if not address:
            raise Refused("That id is not from a recent search. Call photos_find again and use the "
                          "id it returns.")
        with self.browser() as context:
            page = context.new_page()

            def start() -> Any:
                self._open(page, address)
                if given not in page.url:
                    self._still_there(page)
                    raise Refused("Google Photos did not open that item; it may be gone.")
                try:
                    page.wait_for_load_state("load", timeout=20_000)
                except Late:
                    pass
                self.step(DOWNLOAD)
                for _ in range(3):  # the shortcut does nothing until the viewer is ready
                    self._still_there(page)
                    try:
                        with page.expect_download(timeout=DOWNLOAD_START_MS) as started:
                            page.keyboard.press("Shift+KeyD")
                        return started.value
                    except Late:
                        continue
                raise Refused("Google did not start the download.")

            download = self._twice(page, start)
            source = download.url.removeprefix("blob:")
            if not may_open(source):
                download.cancel()
                log.warning("refused a download from %s", urlsplit(source).hostname)
                raise Refused("The download led away from Google and was refused.")
            path = Path(folder) / "download"
            try:
                download.save_as(str(path))
            except Error:
                raise Refused("The download from Google broke off.") from None
            return str(path), os.path.basename(download.suggested_filename.replace("\\", "/"))
