# -*- coding: utf-8 -*-
"""The page he signs in to Google on, from his phone: the PC's own sign-in window at the
phone's size, with the phone's keyboard.

The door puts it up when asked (`photos_door.py sign-in-page`) for up to HOURS. It is on the
tailnet only, by `tailscale serve`, and it opens only on a phone or tablet of the PC's owner:
tailscale says whose the caller's address is, and no tag, no other person and no other machine
will do. Chrome opens when his phone looks and closes when he has signed in, or when nobody
has looked for IDLE seconds, AWAY once he has begun.

What he types goes from his phone to that Chrome. It is not logged, kept or returned, and
neither is a picture of the window; the log has only how things went, in fixed words.
"""
from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, ContextManager, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from google_photos import HOME, LIBRARY, SIGN_IN_HOSTS, SIGN_IN_PAGE, seen_file
from his_chrome import KEYS, NO_WINDOW, Broken, HisChrome, end_leftovers

log = logging.getLogger("photos_door")

TAILSCALE = r"C:\Program Files\Tailscale\tailscale.exe" if sys.platform == "win32" else "tailscale"
PORT = 3106    # on 127.0.0.1
HTTPS = 8455   # on the tailnet
TARGET = "http://127.0.0.1:%d" % PORT
HOURS = 12.0
IDLE = 300.0     # seconds with nobody looking before Chrome closes
AWAY = 1200.0    # and once he has done something in it: Google may send him to another app
SETTLED = 3      # looks at the library in a row that make it a sign-in
LINGER = 120.0   # seconds the page stays to say that he is signed in
KNOWN = 600.0    # seconds a phone is known before tailscale is asked again
WAIT = 8.0       # seconds a look waits for something new
LONGEST = 1000   # characters in one field
LEADS = 3        # times he is led to the library, before it is back to the sign-in
GOOGLES = {"SID", "__Secure-1PSID"}  # the cookies of a sign-in, as Google names them
HTML = Path(__file__).with_name("sign_in_page.html")


class Refused(Exception):
    """The page is not up, and this is why. Safe to show and to log."""


# ------------------------------------------------------------------- the tailnet

def _run(args: List[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=60, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(args, 1, "", "")


def _said(args: List[str], run: Callable) -> Dict[str, Any]:
    done = run([TAILSCALE] + args)
    try:
        said = json.loads(done.stdout or "{}") if done.returncode == 0 else None
    except ValueError:
        said = None
    if not isinstance(said, dict):
        raise Refused("tailscale does not answer")
    return said


def this_pc(run: Callable = _run) -> tuple:
    """(its name on the tailnet, its owner's login, the ids of the owner's phones and tablets)."""
    said = _said(["status", "--json"], run)
    try:
        me = said["Self"]
        name, owner = me["DNSName"].rstrip("."), said["User"][str(me["UserID"])]["LoginName"]
        phones = frozenset(n["ID"] for n in (said.get("Peer") or {}).values()
                           if n["UserID"] == me["UserID"] and n.get("OS") in ("iOS", "android")
                           and not n.get("Tags") and not n.get("Expired"))
    except (KeyError, TypeError, AttributeError):
        raise Refused("tailscale does not say which machine this is") from None
    if not name or "@" not in owner or me.get("Tags"):
        raise Refused("this machine belongs to no person on the tailnet")
    if not phones:
        raise Refused("its owner has no phone on the tailnet, so nobody could open the page")
    return name, owner, phones


def whois(address: str, run: Callable = _run) -> Dict[str, Any]:
    try:
        return _said(["whois", "--json", address], run).get("Node") or {}
    except Refused:
        return {}


def _served(run: Callable) -> tuple:
    """What HTTPS leads to now, {path: target}, and whether it is public."""
    status = _said(["serve", "status", "--json"], run)
    end = ":%d" % HTTPS
    mounts = {path: (handler or {}).get("Proxy") or "?"
              for host, web in (status.get("Web") or {}).items() if host.endswith(end)
              for path, handler in ((web or {}).get("Handlers") or {}).items()}
    if not mounts and str(HTTPS) in (status.get("TCP") or {}):
        mounts = {"": "?"}
    return mounts, any(on and host.endswith(end) for host, on in (status.get("AllowFunnel") or {}).items())


def _only_ours(mounts: Dict[str, str]) -> bool:
    return [(path, target.rstrip("/")) for path, target in mounts.items()] == [("/", TARGET)]


def put_up(run: Callable = _run) -> None:
    mounts, public = _served(run)
    if public or (mounts and not _only_ours(mounts)):
        raise Refused("port %d serves something else" % HTTPS)
    if not mounts:
        run([TAILSCALE, "serve", "--bg", "--yes", "--https=%d" % HTTPS, TARGET])
        mounts, public = _served(run)
        if public or not _only_ours(mounts):
            raise Refused("tailscale did not take the page")


def take_down(run: Callable = _run) -> bool:
    """Close the page's port, and leave it alone when it leads anywhere else."""
    if not _only_ours(_served(run)[0]):
        return False
    run([TAILSCALE, "serve", "--yes", "--https=%d" % HTTPS, "off"])
    if _served(run)[0]:
        raise Refused("port %d is still up on the tailnet" % HTTPS)
    return True


# ------------------------------------------------------------------- the window

class Window:
    """Chrome on the sign-in, from the first look at it until he is signed in.

    state: closed, opening, open, saving, done or failed. `aside()` holds the profile, which
    opens in one Chrome only, so that no search takes it meanwhile."""

    def __init__(self, command: Callable[[str], List[str]], profile: Path,
                 aside: Callable[[], ContextManager], address: str = SIGN_IN_PAGE, home: str = HOME,
                 idle: float = IDLE, away: float = AWAY):
        self.command, self.profile, self.aside = command, Path(profile), aside
        self.address, self.home, self.idle, self.away = address, home, idle, away
        self.state, self.why = "closed", ""
        self.done = threading.Event()
        self._stop = threading.Event()
        self._turn = threading.Lock()
        self._chrome: Optional[HisChrome] = None
        self._thread: Optional[threading.Thread] = None
        self._looked = 0.0
        self._acted = False  # he did something since the page was last taken elsewhere
        self._begun = False  # he did something in this window

    def open(self) -> None:
        with self._turn:
            self._looked = time.monotonic()
            if self.state == "closed" and not self._stop.is_set():
                self.state = "opening"
                self._thread = threading.Thread(target=self._stay, daemon=True)
                self._thread.start()

    def again(self) -> None:
        """From the start: a new window after a failure, else the sign-in's first page."""
        with self._turn:
            if self.state == "failed":
                self.state = "closed"
        if self._chrome:
            self._chrome.go(self.address)

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(120)

    def _stay(self) -> None:
        try:
            with self.aside():
                seen_file(self.profile).unlink(missing_ok=True)  # until this, or a search, sees one
                end_leftovers(self.profile)
                chrome = HisChrome(self.command(self.address))
                log.info("sign-in page: its window is open")
                self._begun = False
                self._chrome, self.state = chrome, "open"
                try:
                    signed_in = self._watch(chrome)
                    self.state = "saving" if signed_in else "opening"
                finally:
                    self._chrome = None
                    chrome.close()
                if signed_in:
                    seen_file(self.profile).touch()
            self.state = "done" if signed_in else "closed"
            log.info("sign-in page: %s", "signed in" if signed_in else "its window closed, nobody looked")
            if signed_in:
                self.done.set()
        except Exception as exc:  # noqa: BLE001 - told by its kind: its words may hold an address
            self.why = str(exc) if isinstance(exc, (Broken, Refused)) else type(exc).__name__
            self.state = "failed"
            log.warning("sign-in page: failed: %s", self.why)

    def _watch(self, chrome: HisChrome) -> bool:
        led, told, missed, there = 0, False, 0, 0
        library = urlsplit(self.home).hostname
        while not self._stop.wait(1):
            if time.monotonic() - self._looked > (self.away if self._begun else self.idle):
                return False
            try:
                at, has = urlsplit(chrome.fields()["at"]), chrome.cookies(self.home)
                missed = 0
            except Broken:  # between two pages Chrome may leave a question without an answer
                missed += 1
                if missed > 4:
                    raise
                continue
            if "/signin/rejected" in at.path and not told:
                told = True
                log.warning("sign-in page: Google refused this window")
            if at.scheme in ("", "about"):  # not opened yet
                continue
            if at.hostname == library and not at.path.startswith("/about"):
                # Google keeps whoever is signed out away from here, so the page tells. A cookie's
                # name does not: with his library open, the two known ones were not there.
                there += 1
                if there < SETTLED:
                    continue
                if not has & GOOGLES:
                    log.info("sign-in page: the library is open without the known cookies, of %d", len(has))
                return True
            there = 0
            if at.hostname in SIGN_IN_HOSTS or not has & GOOGLES:
                continue
            # Not the sign-in and not the library: a last page that this Chrome does not find, or
            # a cookie that Google no longer takes. Only the library tells which.
            if led > LEADS:
                if not self._acted:
                    continue
                led = 0
            led += 1
            self._acted = False
            chrome.go(self.home if led <= LEADS else self.address)
            self._stop.wait(3)
        return False

    # ------------------------------------------------------------------ for the phone

    def look(self, width: int, height: int) -> Dict[str, Any]:
        self.open()
        chrome = self._chrome
        if self.state != "open" or not chrome:
            return {"state": self.state, "why": self.why}
        try:
            chrome.size(width, height)
            said = chrome.fields()
            return {"state": "open", "host": urlsplit(said["at"]).hostname or "",
                    "fields": said["fields"], "picture": chrome.picture()}
        except Broken:
            if self._chrome is chrome:
                raise
            return {"state": self.state, "why": self.why}  # it closed meanwhile

    def act(self, asked: Dict[str, Any]) -> bool:
        """What he did on the phone. False when it is nothing a phone sends."""
        verb = asked.get("do")
        if verb == "again":
            self.again()
            return True
        chrome = self._chrome
        if not chrome:
            return True  # closed under his finger: the next look says so
        x, y, down = (float(asked.get(k) or 0) for k in ("x", "y", "down"))
        text, key = asked.get("text"), asked.get("key")
        if not all(abs(n) < 10_000 for n in (x, y, down)) or (key and key not in KEYS):
            return False
        if verb == "tap":
            chrome.tap(x, y)
        elif verb == "scroll":
            chrome.scroll(x, y, down)
        elif verb in ("fill", "write") and isinstance(text, str) and len(text) <= LONGEST:
            chrome.fill(x, y, text) if verb == "fill" else chrome.write(text)
        elif verb != "key":
            return False
        if key:
            chrome.key(key)
        self._acted = self._begun = True
        return True


# ------------------------------------------------------------------- the page

def handler(window: Window, host: str, owner: str, phones: frozenset, whois: Callable = whois,
            refused: Optional[list] = None, wait: float = WAIT) -> type:
    token = secrets.token_urlsafe(24)
    known: Dict[str, float] = {}
    refused = [] if refused is None else refused

    class Page(BaseHTTPRequestHandler):
        timeout = 60
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # nothing of a request is ever written
            pass

        def answer(self, status: int, said: Any = "", kind: str = "text/plain") -> None:
            body = (said if isinstance(said, str) else json.dumps(said)).encode("utf-8")
            self.send_response(status)
            for name, value in {
                    "Content-Type": kind + "; charset=utf-8", "Content-Length": str(len(body)),
                    "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
                    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                    "Content-Security-Policy":
                        "default-src 'none'; img-src data:; connect-src 'self'; style-src 'unsafe-inline'; "
                        "script-src 'nonce-%s'; form-action 'none'; base-uri 'none'; "
                        "frame-ancestors 'none'" % token}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def stranger(self) -> str:
            """"" for a phone of his, else one word on what was wrong."""
            if self.headers.get("Host") != host:
                return "host"
            if self.headers.get("Tailscale-Funnel-Request"):
                return "public"
            if self.headers.get("Tailscale-User-Login", "").lower() != owner.lower():
                return "login"
            try:
                caller = str(ipaddress.ip_address(self.headers.get("X-Forwarded-For", "")))
            except ValueError:
                return "address"
            if known.get(caller, 0) > time.monotonic():
                return ""
            node: Dict[str, Any] = {}
            for _ in range(3):  # a busy PC does not always answer in time
                node = node or whois(caller)
            if not node:
                return "unknown"
            if node.get("StableID") not in phones or node.get("Tags"):
                return "device"
            known[caller] = time.monotonic() + KNOWN
            return ""

        def turned_away(self, why: str) -> None:
            if len(refused) < 50:
                refused.append(why)
                log.warning("sign-in page: turned away: %s", why)
            self.answer(403, "403 (%s)" % why)

        def his(self) -> str:
            """The same for what the page's own script asks."""
            mine = secrets.compare_digest(self.headers.get("X-Token", "").encode(), token.encode())
            return self.stranger() or ("" if mine else "stale")

        def do_GET(self) -> None:
            at = urlsplit(self.path)
            if at.path == "/up" and self.headers.get("Host") == host:
                return self.answer(204)  # that the port leads here, and nothing else
            if at.path == "/look":
                why = self.his()
                if why == "stale":  # a tab of a page that is gone
                    return self.answer(409, "409")
                return self.turned_away(why) if why else self.look(parse_qs(at.query))
            why = self.stranger()
            if why:
                return self.turned_away(why)
            if at.path != "/":
                return self.answer(404, "404")
            return self.answer(200, HTML.read_text(encoding="utf-8").replace("{{token}}", token), "text/html")

        def look(self, asked: Dict[str, List[str]]) -> None:
            def number(name: str, least: int, most: int) -> int:
                given = asked.get(name, [""])[0]
                return min(max(int(given) if given.isascii() and given.isdigit() else 0, least), most)

            width, height = number("w", 320, 1100), number("h", 320, 1400)
            until = time.monotonic() + wait
            while True:
                try:
                    said = window.look(width, height)
                except Broken as exc:
                    log.warning("sign-in page: %s", exc)
                    return self.answer(503, "503")
                mark = hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()[:24]
                if mark != asked.get("after", [""])[0] or time.monotonic() > until:
                    return self.answer(200, {**said, "mark": mark}, "application/json")
                time.sleep(0.3)

        def do_POST(self) -> None:
            size = self.headers.get("Content-Length", "")
            size = int(size) if size.isascii() and size.isdigit() else 0
            body = self.rfile.read(min(size, 65536))  # before any answer: Windows resets on what is unread
            self.close_connection = size > 65536
            why = self.his() or ("" if self.headers.get("Origin") == "https://" + host else "origin")
            if why == "stale":
                return self.answer(409, "409")
            if why:
                return self.turned_away(why)
            try:
                asked = json.loads(body)
                fine = self.path == "/act" and isinstance(asked, dict) and window.act(asked)
            except Broken as exc:
                log.warning("sign-in page: %s", exc)
                return self.answer(503, "503")
            except (ValueError, TypeError):
                fine = False
            return self.answer(204 if fine else 400)

        def handle_one_request(self) -> None:
            try:
                super().handle_one_request()
            except (ConnectionError, TimeoutError):  # the phone went away
                self.close_connection = True

    return Page


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"  # there it would let two servers hold one port

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[0]
        log.warning("sign-in page: a request failed: %s", exc.__name__ if exc else "?")


class SignInPage:
    """What the door holds: puts the page up, and says how it went."""

    def __init__(self, make: Callable[[], Window], run: Callable = _run, hours: float = HOURS,
                 linger: float = LINGER, port: int = PORT):
        self.make, self.run, self.hours, self.linger, self.port = make, run, hours, linger, port
        self._turn = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.window: Optional[Window] = None
        self.refused: List[str] = []

    def start(self) -> Dict[str, Any]:
        with self._turn:
            if not (self._thread and self._thread.is_alive()):
                name, owner, phones = this_pc(self.run)
                window = self.make()
                self.refused = []
                server = _Server(("127.0.0.1", self.port), handler(
                    window, "%s:%d" % (name, HTTPS), owner, phones,
                    lambda address: whois(address, self.run), self.refused))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    put_up(self.run)
                except BaseException:
                    server.shutdown()
                    server.server_close()
                    raise
                self.window = window
                self._stop.clear()
                self._thread = threading.Thread(target=self._stay, args=(window, server), daemon=True)
                self._thread.start()
                log.info("sign-in page: up, for %d device(s)", len(phones))
        return self.status()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(150)

    def status(self) -> Dict[str, Any]:
        """In fixed words: no name, no address, nothing he typed."""
        up = bool(self._thread and self._thread.is_alive())
        window = self.window
        return {"up": up, "port": HTTPS if up else None, "window": window.state if window else "closed",
                "why": window.why if window else "", "turned_away": sorted(set(self.refused))}

    def sweep(self) -> None:
        """At the door's start: a page that a killed door left on the tailnet leads nowhere."""
        with contextlib.suppress(Refused):
            if take_down(self.run):
                log.info("sign-in page: an old one was still up, and is down now")

    def _stay(self, window: Window, server: _Server) -> None:
        until = time.monotonic() + self.hours * 3600
        while time.monotonic() < until and not self._stop.wait(1):
            if window.done.is_set():
                self._stop.wait(self.linger)  # so that his phone gets to say so
                break
        window.close()
        try:
            take_down(self.run)
            log.info("sign-in page: down")
        except Refused as exc:
            log.error("sign-in page: %s", exc)
        server.shutdown()
        server.server_close()
