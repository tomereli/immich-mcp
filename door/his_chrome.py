# -*- coding: utf-8 -*-
"""A Chrome window on the PC, seen and touched from elsewhere: what it shows, and a person's
own taps and typing put into it.

It is an ordinary Chrome with an ordinary window. It is spoken to over DevTools, on a port of
127.0.0.1 that is open while the window is, and nothing about it is disguised: a site that
turns such a window away has the last word.

What is typed goes into Chrome and nowhere else: no line here writes it, and no error says it.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
START_SECONDS = 60.0
CALL_SECONDS = 20.0
PICTURE_SECONDS = 5.0  # Chrome drops a picture asked for just as the page gives way to another site's
KEYS = {"Enter": (13, "\r"), "Backspace": (8, ""), "Tab": (9, "")}

# The fields a person can type in now, and where. Never what is in them. Without a blinking
# caret a page that stands still is the same picture each time, and is not sent again.
FIELDS = """(() => {
  document.documentElement.style.caretColor = 'transparent';
  const kinds = ['text', 'email', 'password', 'tel', 'number', 'search', 'url', 'textarea'];
  const found = [];
  for (const e of document.querySelectorAll('input, textarea')) {
    const kind = (e.type || 'text').toLowerCase(), r = e.getBoundingClientRect();
    if (!kinds.includes(kind) || e.disabled || e.readOnly || e.tabIndex < 0) continue;
    if (r.width < 20 || r.height < 8 || r.bottom < 0 || r.top > innerHeight) continue;
    if (e.closest('[aria-hidden="true"]') || getComputedStyle(e).visibility != 'visible') continue;
    found.push({kind, mode: e.inputMode || '', x: r.x, y: r.y, w: r.width, h: r.height});
  }
  return {at: location.href, fields: found.slice(0, 12)};
})()"""


class Broken(Exception):
    """The window did not open, or is gone. The text is safe to show and to log."""


class _Wire:
    """One DevTools connection: a WebSocket to 127.0.0.1, one question at a time."""

    def __init__(self, address: str):
        parts = urlsplit(address)
        self._one = threading.Lock()
        self.gone = False
        self._last = 0
        self._left = b""
        self._socket = socket.create_connection((parts.hostname, parts.port), timeout=CALL_SECONDS)
        key = base64.b64encode(os.urandom(16)).decode()
        self._socket.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                              "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                              % (parts.path, parts.netloc, key)).encode("ascii"))
        while b"\r\n\r\n" not in self._left:
            self._more()
        head, self._left = self._left.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise Broken("Chrome did not take the connection")

    def _more(self) -> None:
        got = self._socket.recv(1 << 16)
        if not got:
            self.gone = True
            raise Broken("the Chrome window is gone")
        self._left += got

    def _take(self, size: int) -> bytes:
        while len(self._left) < size:
            self._more()
        taken, self._left = self._left[:size], self._left[size:]
        return taken

    def _send(self, kind: int, body: bytes) -> None:
        size = len(body)
        head = bytes([0x80 | kind])
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack(">H", size)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", size)
        mask = os.urandom(4)
        whole = (mask * (size // 4 + 1))[:size]
        hidden = (int.from_bytes(body, "big") ^ int.from_bytes(whole, "big")).to_bytes(size, "big")
        self._socket.sendall(head + mask + hidden)

    def _message(self) -> bytes:
        said = b""
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size > 125:
                size = struct.unpack(">H", self._take(2))[0] if size == 126 else struct.unpack(">Q", self._take(8))[0]
            body = self._take(size)
            kind = first & 0x0F
            if kind == 8:
                self.gone = True
                raise Broken("the Chrome window is gone")
            if kind == 9:
                self._send(10, body)
            elif kind < 3:
                said += body
                if first & 0x80:
                    return said

    def ask(self, method: str, seconds: float = CALL_SECONDS, **params: Any) -> Dict[str, Any]:
        with self._one:
            self._last += 1
            until = time.monotonic() + seconds
            try:
                self._socket.settimeout(seconds)
                self._send(1, json.dumps({"id": self._last, "method": method, "params": params}).encode())
                while time.monotonic() < until:
                    said = json.loads(self._message())
                    if said.get("id") == self._last:
                        if "error" in said:  # its text may repeat what was asked
                            raise Broken("Chrome refused %s" % method)
                        return said.get("result") or {}
            except (OSError, ValueError):
                pass
            except Broken:
                if self.gone:
                    self.close()
                raise
            self.close()  # it may have stopped in the middle of an answer
            raise Broken("Chrome did not answer %s" % method) from None

    def close(self) -> None:
        self.gone = True
        self._socket.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def end_leftovers(profile: Path) -> None:
    """End what an earlier door, killed in the middle, left open on this profile. A second
    Chrome on it would only hand its page to the first. No other Chrome is touched."""
    if sys.platform != "win32":
        return
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | Where-Object { "
                    "$_.CommandLine -and $_.CommandLine.Contains($env:PHOTOS_DOOR_PROFILE) } | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
                   env={**os.environ, "PHOTOS_DOOR_PROFILE": str(profile)}, timeout=60, check=False,
                   stdin=subprocess.DEVNULL, capture_output=True, creationflags=NO_WINDOW)


class HisChrome:
    """`args` is the whole command but for the switches that show the window elsewhere."""

    def __init__(self, args: List[str]):
        self._size: tuple = ()
        self._renew = threading.Lock()
        port = _free_port()
        self._url = "http://127.0.0.1:%d/json/" % port
        self._process = subprocess.Popen(
            args + ["--remote-debugging-port=%d" % port,
                    # The window is painted also while something covers it.
                    "--disable-features=CalculateNativeWinOcclusion",
                    "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                    "--hide-crash-restore-bubble", "--window-size=560,960"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self._connect(START_SECONDS)
        except BaseException:
            self.close()
            raise

    def _connect(self, seconds: float) -> None:
        self._page = _Wire(self._address(seconds))
        self._page.ask("Emulation.setFocusEmulationEnabled", enabled=True)
        if self._size:
            self._show_at(*self._size)

    def _ask(self, method: str, **params: Any) -> Dict[str, Any]:
        """Over a new connection to the same window, when the last one had no answer. What had
        none is not asked again here: a tap that did arrive would be made twice."""
        with self._renew:
            if self._page.gone:
                if self._process.poll() is not None:
                    raise Broken("the Chrome window is gone")
                self._connect(5)
        return self._page.ask(method, **params)

    def _show_at(self, width: int, height: int) -> None:
        self._page.ask("Emulation.setDeviceMetricsOverride", width=width, height=height,
                       deviceScaleFactor=2, mobile=False)

    def _json(self, name: str) -> Any:
        # Straight to this machine, whatever proxy it has.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(self._url + name, timeout=5) as said:
            return json.load(said)

    def _address(self, seconds: float) -> str:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            try:
                for target in self._json("list"):
                    if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                        return target["webSocketDebuggerUrl"]
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        raise Broken("Chrome did not open its window")

    # ------------------------------------------------------------------ what it shows

    def size(self, width: int, height: int) -> None:
        if (width, height) != self._size:
            self._ask("Page.getFrameTree")  # any question: a connection that is gone is renewed first
            self._show_at(width, height)
            self._size = (width, height)

    def fields(self) -> Dict[str, Any]:
        """{"at": its address, "fields": where one can type}, read apart from the page's own scripts."""
        frame = self._ask("Page.getFrameTree")["frameTree"]["frame"]["id"]
        world = self._ask("Page.createIsolatedWorld", frameId=frame, worldName="door")["executionContextId"]
        said = self._ask("Runtime.evaluate", expression=FIELDS, contextId=world, returnByValue=True)
        value = said.get("result", {}).get("value")
        return value if isinstance(value, dict) else {"at": "", "fields": []}

    def picture(self) -> str:
        return self._ask("Page.captureScreenshot", seconds=PICTURE_SECONDS, format="jpeg", quality=70)["data"]

    def cookies(self, url: str) -> set:
        """The names of the cookies that go to `url`, and nothing else of them."""
        return {c["name"] for c in self._ask("Network.getCookies", urls=[url])["cookies"]}

    # ------------------------------------------------------------------ what he does

    def go(self, url: str) -> None:
        self._ask("Page.navigate", url=url)

    def tap(self, x: float, y: float) -> None:
        for kind, held in (("mouseMoved", 0), ("mousePressed", 1), ("mouseReleased", 0)):
            self._ask("Input.dispatchMouseEvent", type=kind, x=x, y=y, buttons=held,
                           button="none" if kind == "mouseMoved" else "left",
                           clickCount=0 if kind == "mouseMoved" else 1)

    def scroll(self, x: float, y: float, down: float) -> None:
        self._ask("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0, deltaY=down)

    def key(self, name: str) -> None:
        code, text = KEYS[name]
        about = {"key": name, "code": name, "windowsVirtualKeyCode": code}
        self._ask("Input.dispatchKeyEvent", type="keyDown" if text else "rawKeyDown",
                       **about, **({"text": text} if text else {}))
        self._ask("Input.dispatchKeyEvent", type="keyUp", **about)

    def write(self, text: str) -> None:
        self._ask("Input.insertText", text=text)

    def fill(self, x: float, y: float, text: str) -> None:
        """`text` in place of what is in the field at that point."""
        self.tap(x, y)
        self._ask("Input.dispatchKeyEvent", type="rawKeyDown", key="a", code="KeyA",
                       windowsVirtualKeyCode=65, commands=["selectAll"])
        self._ask("Input.dispatchKeyEvent", type="keyUp", key="a", code="KeyA", windowsVirtualKeyCode=65)
        if text:
            self.write(text)
        else:
            self.key("Backspace")

    # ------------------------------------------------------------------ the end

    def close(self) -> None:
        """Asked to close, so that it writes its cookies down; ended if it does not."""
        page: Optional[_Wire] = getattr(self, "_page", None)
        try:
            browser = _Wire(self._json("version")["webSocketDebuggerUrl"])
            try:
                browser.ask("Browser.close")
            finally:
                browser.close()
        except (Broken, OSError, ValueError, KeyError):
            pass
        if page:
            page.close()
        try:
            self._process.wait(20)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self._process.pid)], capture_output=True,
                               timeout=20, check=False, creationflags=NO_WINDOW)
            self._process.kill()
            self._process.wait(10)
