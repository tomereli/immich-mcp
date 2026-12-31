# -*- coding: utf-8 -*-
"""The photos door: what immich-mcp asks on the PC to find and fetch a photo that is in
Google Photos or in iCloud.

    python door/photos_door.py install    once: its Python, its key, its task at logon, and
                                          the nightly check of the search (ops/nightly_photos.py)
    python door/photos_door.py sign-in    a Chrome window to sign in to Google in
    python door/photos_door.py sign-in-page    the same window, on his phone (sign_in_page.py)
    python door/photos_door.py status     whether it answers, and the end of its log
    python door/photos_door.py serve      what the task runs

It listens on 127.0.0.1 only and answers whoever has its key, and it knows two questions:
which photos fit (/find), and the original of one of them (/fetch). It has no way to
delete, move or upload, and it returns no page, no address and no cookie. Asked with its key,
it also puts up the page he signs in to Google on, from his phone.

Everything it keeps - the Chrome profile with the Google session, the key, the log - is in
HOME_DIR, outside the repository.
"""
from __future__ import annotations

import argparse
import functools
import hmac
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from refused import Refused  # noqa: E402

# Not under AppData: what a packaged app writes there, no other process sees.
HOME_DIR = Path(os.environ.get("PHOTOS_DOOR_HOME", "").strip() or Path.home() / ".immich-photos-door")
ICLOUD_DIR = Path(os.environ.get("IMMICH_MCP_ICLOUD", "").strip()
                  or Path.home() / "Pictures" / "iCloud Photos" / "Photos")
PORT = 3105
TASK = "ImmichPhotosDoor"
NIGHTLY_TASK = "ImmichPhotosNightly"
NIGHTLY = Path(__file__).resolve().parents[1] / "ops" / "nightly_photos.py"
BODY_MAX = 16_384
BLOCK = 1 << 20

log = logging.getLogger("photos_door")


def scrubbed(text: str) -> str:
    """Every address in a text cut down to its host: a path or a query may open a photo."""
    return re.sub(r"(https?://[^/\s?#\"']+)[^\s\"')]*", r"\1/...", text)


class _Scrub(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return scrubbed(super().format(record))


# ------------------------------------------------------------------- the listener

def _day(value: Any) -> Optional[date]:
    return date.fromisoformat(value) if value else None


def server(shelves: Dict[str, Any], token: str, port: int = PORT, page: Any = None) -> ThreadingHTTPServer:
    """A thread for each request: one that waits for Google keeps no other from its answer."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 60

        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, status: int, said: Dict[str, Any]) -> None:
            raw = json.dumps(said, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length") or ""
            # Read even for a wrong key: closing on what was sent resets the connection.
            raw = self.rfile.read(min(int(length), BODY_MAX)) if length.isdecimal() else b""
            given = self.headers.get("Authorization", "").encode("utf-8", "replace")
            if not hmac.compare_digest(given, ("Bearer " + token).encode()):
                return self._send(401, {"error": "The photos door refused the key.", "code": "browser"})
            if page and self.path in ("/sign-in-page", "/sign-in-page/status"):
                return self._page()
            try:
                asked = json.loads(raw)
                shelf = shelves[asked["source"]]
                if self.path == "/find":
                    question = (asked.get("query"), _day(asked.get("date_from")),
                                _day(asked.get("date_to")), int(asked["max"]))
                elif self.path == "/fetch":
                    question = (str(asked["id"]),)
                else:
                    raise KeyError(self.path)
            except (KeyError, TypeError, ValueError):
                return self._send(400, {"error": "The photos door did not understand the question.",
                                        "code": "browser"})
            try:
                if self.path == "/find":
                    return self._send(200, shelf.find(*question))
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                    return self._file(*shelf.fetch(*question, folder))
            except Refused as exc:
                said = {"error": str(exc), "code": exc.code}
                if exc.code == "sign-in":
                    said["signed_in"] = False
                return self._send(409, said)
            except ConnectionError:
                log.warning("whoever asked went away")
            except Exception as exc:  # noqa: BLE001 - the next question must still be answered
                log.exception("%s failed", self.path)
                return self._send(500, {"error": "The photos door failed (%s); its log on the PC "
                                                 "says why." % type(exc).__name__, "code": "item"})

        def _page(self) -> None:
            try:
                return self._send(200, page.start() if self.path == "/sign-in-page" else page.status())
            except Exception as exc:  # noqa: BLE001 - told by its kind
                why = str(exc) if type(exc).__name__ == "Refused" else type(exc).__name__
                log.warning("sign-in page: not up: %s", why)
                return self._send(409, {"error": "The sign-in page is not up: %s." % why, "code": "page"})

        def _file(self, path: str, name: str) -> None:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                block = fh.read(BLOCK)  # before the answer begins: here iCloud says it cannot
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("X-Name", quote(name))
                self.end_headers()
                try:
                    while block:
                        self.wfile.write(block)
                        block = fh.read(BLOCK)
                except OSError as exc:
                    # Too late for a sentence. The answer ends short, which its reader sees.
                    log.warning("a file broke off: %s", type(exc).__name__)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


# ------------------------------------------------------------------- on the command line

def _token() -> str:
    path = HOME_DIR / "token"
    return path.read_text(encoding="ascii").strip() if path.is_file() else ""


def _profile() -> Path:
    return HOME_DIR / "chrome-profile"


def serve() -> int:
    from apart import Apart
    from google_photos import GooglePhotos, seen_file
    from icloud_photos import ICloudPhotos
    from sign_in_page import SignInPage, Window

    if not _token():
        print("not installed: run  python door/photos_door.py install")
        return 1
    handler = logging.handlers.RotatingFileHandler(HOME_DIR / "door.log", maxBytes=1_000_000,
                                                   backupCount=3, encoding="utf-8")
    handler.setFormatter(_Scrub("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    google = Apart(functools.partial(GooglePhotos, _profile()), seen_file(_profile()))
    google.ready()
    page = SignInPage(lambda: Window(_sign_in_command, _profile(), google.aside))
    page.sweep()
    httpd = server({"google": google, "icloud": ICloudPhotos(ICLOUD_DIR)}, _token(), page=page)
    log.info("listening on 127.0.0.1:%d", PORT)
    httpd.serve_forever()
    return 0


def _chrome() -> str:
    for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        path = Path(os.environ.get(root) or "-") / "Google" / "Chrome" / "Application" / "chrome.exe"
        if path.is_file():
            return str(path)
    found = shutil.which("google-chrome")
    if not found:
        raise SystemExit("Chrome is not installed on this PC.")
    return found


def _sign_in_command(address: str) -> List[str]:
    """The profile the searches use, in an ordinary Chrome window that nothing drives."""
    from google_photos import SIGN_IN_PARTS, resolver

    return [_chrome(), "--user-data-dir=" + str(_profile()), "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", resolver(SIGN_IN_PARTS),
            "--app=" + address]


def sign_in() -> int:
    from google_photos import SIGN_IN_PAGE, seen_file

    seen_file(_profile()).unlink(missing_ok=True)  # until a search sees the sign-in
    print("A Chrome window opens. Sign in to Google there; when your photos show, close it.")
    subprocess.run(_sign_in_command(SIGN_IN_PAGE), check=False)
    return 0


def _asked(path: str) -> Dict[str, Any]:
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), b"{}",
                                     {"Authorization": "Bearer " + _token()})
    try:
        with urllib.request.urlopen(request, timeout=300) as said:
            return json.load(said)
    except urllib.error.HTTPError as exc:
        try:
            return {"error": json.load(exc)["error"]}
        except (ValueError, KeyError, TypeError):
            return {"error": "The door answered HTTP %d." % exc.code}
    except OSError:
        return {"error": "The photos door does not answer."}


def sign_in_page() -> int:
    """Has the running door put the page up. The page's address names this PC, so it is not
    printed: https, this PC's name on the tailnet, and the port."""
    said = _asked("/sign-in-page")
    print(json.dumps(said))
    return 0 if said.get("up") else 1


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def nightly_script(python: Path) -> str:
    """PowerShell that registers the nightly check, as him: `gh` is signed in for his account.
    A night the PC sleeps through is made up when it wakes."""
    return "; ".join([
        "$ErrorActionPreference = 'Stop'",
        "$who = [Security.Principal.WindowsIdentity]::GetCurrent().Name",
        "$a = New-ScheduledTaskAction -Execute %s -Argument %s" % (
            _literal(str(python)), _literal('"%s"' % NIGHTLY)),
        "$t = New-ScheduledTaskTrigger -Daily -At '03:30'",
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit "
        "(New-TimeSpan -Minutes 15) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries",
        "Register-ScheduledTask -TaskName %s -Action $a -Trigger $t -Settings $s -User $who "
        "-Force | Out-Null" % _literal(NIGHTLY_TASK)])


def task_script(python: Path) -> str:
    """PowerShell that registers the task and starts it: at his logon and as him, because
    Chrome's cookies open only for the account they belong to."""
    return "; ".join([
        "$ErrorActionPreference = 'Stop'",
        "$who = [Security.Principal.WindowsIdentity]::GetCurrent().Name",
        "$a = New-ScheduledTaskAction -Execute %s -Argument %s" % (
            _literal(str(python)), _literal('"%s" serve' % Path(__file__).resolve())),
        "$t = New-ScheduledTaskTrigger -AtLogOn -User $who",
        "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 "
        "-RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries",
        "Register-ScheduledTask -TaskName %s -Action $a -Trigger $t -Settings $s -User $who "
        "-Force | Out-Null" % _literal(TASK),
        "Stop-ScheduledTask -TaskName %s" % _literal(TASK),
        "Start-ScheduledTask -TaskName %s" % _literal(TASK)])


def install() -> int:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    venv = HOME_DIR / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    subprocess.run([str(venv / "Scripts" / "python.exe"), "-m", "pip", "install", "-q", "-r",
                    str(Path(__file__).with_name("requirements.txt"))], check=True)
    if not _token():
        (HOME_DIR / "token").write_text(secrets.token_urlsafe(32), encoding="ascii")
    for script in (task_script, nightly_script):
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        script(venv / "Scripts" / "pythonw.exe")], check=True)
    print("Installed in %s. Next: sign-in, and a deploy, which gives the server the key." % HOME_DIR)
    return 0


def _last_lines(most: int = 15) -> List[str]:
    """The end of the log, which holds no address, only hosts. One line for each thing told."""
    try:
        told = (HOME_DIR / "door.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line[:200] for line in told if re.match(r"\d{4}-\d\d-\d\d ", line)][-most:]


def status() -> int:
    """Asks what the door does not know, so no browser opens."""
    request = urllib.request.Request("http://127.0.0.1:%d/status" % PORT, b"{}",
                                     {"Authorization": "Bearer " + _token()})
    try:
        urllib.request.urlopen(request, timeout=10).close()
        said = "something else answers"
    except urllib.error.HTTPError as exc:
        said = "it answers" if exc.code == 400 else "HTTP %d, so not this door or not its key" % exc.code
    except OSError:
        said = "nothing answers"
    print("127.0.0.1:%d: %s" % (PORT, said))
    if said == "it answers":
        print("sign-in page: %s" % json.dumps(_asked("/sign-in-page/status")))
    print("\n".join(["the log's last lines:"] + _last_lines()))
    return 0 if said == "it answers" else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=["install", "sign-in", "sign-in-page", "status", "serve"])
    verb = parser.parse_args(argv).verb
    return {"install": install, "sign-in": sign_in, "sign-in-page": sign_in_page,
            "status": status, "serve": serve}[verb]()


if __name__ == "__main__":
    sys.exit(main())
