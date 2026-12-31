# -*- coding: utf-8 -*-
"""Ask the RUNNING immich-mcp whether it is the build it was meant to be.

    python ops/verify.py --expect-sha <sha>

ops/autodeploy.py runs this after every deploy and rolls back on red. A
person can run it the same way, on the PC.

Every check prints one line, `ok   <name>` or `FAIL <name>: <why>`:

  healthz         the server answers
  build           it reports the commit it was expected to be built from
  tools/list      with its bearer token, it lists every tool the tree
                  registers in the mode it reports (ops/tree_tools.py)
  read            one read call - immich_list_albums - answers from the real
                  library: no error, JSON with a list of albums
  google photos   in full mode, a known search (photos_find) returns a hit with a
                  capture time, so a change of Google's page is seen the same
                  night. A sign-in or a set-up that waits for a person is said
                  and is not red. IMMICH_MCP_ASK_PHOTOS=0 leaves the check out:
                  a deploy does, because an older build would read Google's
                  page no better
  wrong token     cross-fire: a wrong token, and no token, are refused (401)
  caller token    every token in MCP_CALLER_TOKENS is refused here too (401):
                  it belongs to the private listener
  duet            when MCP_DUET_TOKEN is set: it is admitted as ?token=, the form
                  its connector uses on the public listener, which this port is
  duet album      with that key immich_delete_album is an unknown tool

and on the private listener, when MCP_CALLER_TOKENS is set:

  private port        every caller token is accepted (200)
  private main token  the main token is refused (401)
  private album       immich_delete_album, called by name with no album, is
                      an unknown tool: a caller has what is its own and no more
  private digest      a sha256: entry is not itself a token (401)

A caller whose token is there only as sha256:HEX is not asked with: this
machine does not have its token.

It only reads. Nothing here uploads, edits or removes anything in the
library, and no token is ever printed.

Where it asks: IMMICH_MCP_URL (e.g. http://127.0.0.1:3002), else the main
port the container IMMICH_MCP_CONTAINER (immich_mcp_live) publishes. The
token: IMMICH_MCP_BEARER_TOKEN, else that container's own MCP_BEARER_TOKEN.
The caller tokens: IMMICH_MCP_CALLER_TOKENS, else its MCP_CALLER_TOKENS.
The private listener: IMMICH_MCP_PRIVATE_URL, else where that container
publishes MCP_PRIVATE_PORT. Duet's key: IMMICH_MCP_DUET_TOKEN, else the
container's MCP_DUET_TOKEN.

Exit codes: 0 every check green; 1 a check is red; 3 checks could not run (no
token to ask with, docker cannot say where the server is, the private port is
not published on this machine) and none that ran is red.

Stdlib only: this runs outside the server's virtualenv.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import container as container_info  # noqa: E402
import tree_tools  # noqa: E402

CONTAINER = os.environ.get("IMMICH_MCP_CONTAINER", "immich_mcp_live")
TIMEOUT = 60.0
# The library call goes to Immich and back; a cold Immich is slow.
READ_TIMEOUT = 120.0
# A search in Google Photos opens a browser and may scroll.
PHOTOS_TIMEOUT = 200.0
# A search that has results for as long as his library does.
PHOTOS_QUERY = os.environ.get("IMMICH_MCP_PHOTOS_QUERY", "").strip() or "December 2025"
# How the tool's answer begins when what is missing is for a person to do.
FOR_A_PERSON = "The photos door is not set up"
SIGNED_OUT = "Google Photos is not signed in on the PC"
BUSY = 3
PROTOCOL = "2025-06-18"
WRONG_TOKEN = "verify-wrong-token-0000"


class CannotRun(Exception):
    """Nothing to ask with, or nowhere to ask: the gate did not run."""


def _docker_inspect(container: str) -> dict:
    try:
        out = subprocess.run(["docker", "inspect", container], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotRun("docker could not be asked about %s: %s" % (container, exc))
    if out.returncode != 0:
        raise CannotRun("docker does not know a container called %s" % container)
    try:
        return json.loads(out.stdout)[0]
    except (ValueError, IndexError) as exc:
        raise CannotRun("docker's answer about %s did not parse: %s" % (container, exc))


def container_url(info: dict) -> str:
    """The host port of the container's main listener, on loopback."""
    port = container_info.main_port(info)
    if not port:
        raise CannotRun("the container does not publish its main port")
    return "http://127.0.0.1:%s" % port


def where_and_how(environ=None, inspect=None) -> tuple[str, str]:
    """(base url, bearer token)."""
    environ = os.environ if environ is None else environ
    inspect = inspect or _docker_inspect
    url = (environ.get("IMMICH_MCP_URL") or "").rstrip("/")
    token = environ.get("IMMICH_MCP_BEARER_TOKEN") or ""
    if url and token:
        return url, token
    info = inspect(CONTAINER)
    url = url or container_url(info)
    token = token or container_info.env(info).get("MCP_BEARER_TOKEN", "")
    if not token:
        raise CannotRun("no bearer token: neither IMMICH_MCP_BEARER_TOKEN nor the container's own")
    return url, token


def caller_tokens(environ=None, inspect=None) -> dict[str, str]:
    """{caller: token}, as the server reads MCP_CALLER_TOKENS."""
    environ = os.environ if environ is None else environ
    setting = environ.get("IMMICH_MCP_CALLER_TOKENS")
    if setting is None:
        info = (inspect or _docker_inspect)(CONTAINER)
        setting = container_info.env(info).get("MCP_CALLER_TOKENS", "")
    pairs = (entry.partition("=") for entry in setting.split(","))
    return {name.strip(): token.strip() for name, _, token in pairs if token.strip()}


def duet_token(environ=None, inspect=None) -> str:
    environ = os.environ if environ is None else environ
    token = environ.get("IMMICH_MCP_DUET_TOKEN")
    if token is None:
        token = container_info.env((inspect or _docker_inspect)(CONTAINER)).get("MCP_DUET_TOKEN", "")
    return token.strip()


def tokens_and_digests(callers: dict[str, str]) -> tuple[dict, dict]:
    """The callers whose token is here, and those with only its SHA-256."""
    digests = {name: t for name, t in callers.items() if t.startswith("sha256:")}
    return {name: t for name, t in callers.items() if name not in digests}, digests


def private_url(environ=None, inspect=None) -> str:
    """Base url of the private listener, or "" when it is not published here."""
    environ = os.environ if environ is None else environ
    url = (environ.get("IMMICH_MCP_PRIVATE_URL") or "").rstrip("/")
    if url:
        return url
    address = container_info.private_address((inspect or _docker_inspect)(CONTAINER))
    return "http://" + address if address else ""


# ------------------------------------------------------------------ asking

def _http(method: str, url: str, body: bytes | None = None, headers: dict | None = None,
          timeout: float = TIMEOUT) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b"", exc.headers.get("Content-Type", "") if exc.headers else ""


def _rpc_body(raw: bytes, kind: str) -> dict:
    """A JSON-RPC answer, whether it came as JSON or as one SSE event."""
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in kind:
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = data[-1] if data else "{}"
    return json.loads(text or "{}")


class Server:
    def __init__(self, base: str, token: str | None, http=_http, query: str = ""):
        self.base = base.rstrip("/")
        self.token = token
        self.query = query
        self.http = http
        self._id = 0

    def healthz(self) -> dict:
        code, raw, _ = self.http("GET", self.base + "/healthz")
        if code != 200:
            raise RuntimeError("healthz answered HTTP %d" % code)
        return json.loads(raw or b"{}")

    def post(self, message: dict, token: str | None = None, timeout: float = TIMEOUT):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        return self.http("POST", self.base + "/mcp" + self.query,
                         json.dumps(message).encode("utf-8"), headers, timeout)

    def rpc(self, method: str, params: dict | None = None, timeout: float = TIMEOUT) -> dict:
        self._id += 1
        code, raw, kind = self.post({"jsonrpc": "2.0", "id": self._id, "method": method,
                                     "params": params or {}}, self.token, timeout)
        if code != 200:
            raise RuntimeError("%s answered HTTP %d" % (method, code))
        said = _rpc_body(raw, kind)
        if "error" in said:
            raise RuntimeError("%s: %s" % (method, said["error"].get("message") or said["error"]))
        return said.get("result") or {}

    def initialize(self) -> dict:
        return self.rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                       "clientInfo": {"name": "immich-mcp-verify",
                                                      "version": "1"}})


# ------------------------------------------------------------------ checks

def check_build(health: dict, sha: str) -> str:
    """"" when the server is the expected build, else why not."""
    build = str(health.get("build") or "")
    if not build:
        return "healthz names no build"
    if build != sha:
        return "running %s, expected %s" % (build[:12], sha[:12])
    return ""


def check_tools(listed: set[str], mode: str, source: str | None = None) -> str:
    if mode not in tree_tools.MODES:
        return "healthz reports mode %r" % mode
    missing = sorted(tree_tools.expected(mode, source) - listed)
    if missing:
        return "missing from tools/list in %s mode: %s" % (mode, ", ".join(missing))
    return ""


def check_read(result: dict) -> str:
    if result.get("isError"):
        return "the call came back as an error: %s" % _first_text(result)[:200]
    text = _first_text(result)
    try:
        albums = json.loads(text)
    except ValueError:
        return "the answer is not JSON: %s" % text[:200]
    if not (isinstance(albums, dict) and isinstance(albums.get("albums"), list)):
        return "the answer has no list of albums: %s" % text[:200]
    return ""


def _first_text(result: dict) -> str:
    for block in result.get("content") or []:
        if block.get("type") == "text":
            return block.get("text") or ""
    return ""


def check_answers(server: Server, tokens: dict, want: int) -> str:
    """"" when tools/list answers every one of {label: token} with HTTP `want`."""
    said = []
    for label, token in tokens.items():
        try:
            code, _, _ = server.post({"jsonrpc": "2.0", "id": 0, "method": "tools/list",
                                      "params": {}}, token)
        except (OSError, ValueError) as exc:
            # The type alone: http.client quotes a header it will not send.
            said.append("%s was not answered: %s" % (label, type(exc).__name__))
            continue
        if code != want:
            said.append("%s got HTTP %d, not %d" % (label, code, want))
    return "; ".join(said)


def _delete_album_unknown(server: Server) -> str:
    """"" when this key finds no immich_delete_album. Called with no album, so a server
    that has the tool deletes nothing."""
    try:
        result = server.rpc("tools/call", {"name": "immich_delete_album",
                                           "arguments": {"album_id": ""}})
        text = _first_text(result) if result.get("isError") else "the call went through"
    except RuntimeError as exc:
        text = str(exc)
    except (OSError, ValueError) as exc:
        text = "not answered: %s" % type(exc).__name__  # an error's text may hold the URL
    return "" if "unknown tool" in text.lower() else text[:200]


def as_duet(server: Server, token: str) -> Server:
    """The same listener, asked as duet's connector asks: the key in the URL."""
    return Server(server.base, None, http=server.http,
                  query="?token=" + urllib.parse.quote(token, safe=""))


def check_admitted(server: Server) -> str:
    try:
        server.rpc("tools/list")
    except RuntimeError as exc:
        return str(exc)[:200]
    except (OSError, ValueError) as exc:
        return "not answered: %s" % type(exc).__name__
    return ""


def check_not_offered(base: str, callers: dict[str, str], http) -> str:
    """"" when no caller finds immich_delete_album, a tool of the main port only.
    Called with no album, so a server that has the tool deletes nothing."""
    said = []
    for label, token in callers.items():
        why = _delete_album_unknown(Server(base, token, http=http))
        if why:
            said.append("%s: %s" % (label, why))
    return "; ".join(said)


def ask_photos(server: Server) -> tuple[str, str]:
    """(why it is red, why it was not asked) of one known search in Google Photos."""
    text = _first_text(server.rpc("tools/call", {"name": "photos_find", "arguments": {
        "source": "google", "query": PHOTOS_QUERY, "max": 1}}, timeout=PHOTOS_TIMEOUT))
    if text.startswith(FOR_A_PERSON):
        return "", text[:200]
    try:
        said = json.loads(text)
        if said.get("signed_in") is False:
            return "", SIGNED_OUT
        hits = said["hits"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return text[:200] or "no answer", ""
    if not any(hit.get("taken_at") for hit in hits):
        return "%r found nothing with a capture time" % PHOTOS_QUERY, ""
    return "", ""


def run(server: Server, sha: str, say=print, callers: dict[str, str] | None = None,
        private_url: str = "", duet: str = "") -> int:
    failed = 0
    keyed = bool(callers)
    callers, digests = tokens_and_digests(callers or {})

    def report(name: str, why: str) -> None:
        nonlocal failed
        if why:
            failed += 1
            say("FAIL %s: %s" % (name, why))
        else:
            say("ok   %s" % name)

    try:
        health = server.healthz()
        report("healthz", "" if health.get("ok") else "healthz did not say ok")
    except (OSError, ValueError, RuntimeError) as exc:
        report("healthz", "the server did not answer: %s" % exc)
        return 1
    report("build", check_build(health, sha))
    mode = str(health.get("mode") or "")

    try:
        server.initialize()
        listed = {t.get("name") for t in server.rpc("tools/list").get("tools") or []}
        report("tools/list", check_tools(listed, mode))
    except (OSError, ValueError, RuntimeError) as exc:
        report("tools/list", str(exc)[:300])

    try:
        result = server.rpc("tools/call", {"name": "immich_list_albums", "arguments": {}},
                            timeout=READ_TIMEOUT)
        report("read", check_read(result))
    except (OSError, ValueError, RuntimeError) as exc:
        report("read", str(exc)[:300])

    if mode == "full" and os.environ.get("IMMICH_MCP_ASK_PHOTOS", "1") != "0":
        try:
            why, not_asked = ask_photos(server)
        except (OSError, ValueError, RuntimeError) as exc:
            why, not_asked = str(exc)[:300], ""
        if not_asked:
            say("google photos not asked: %s" % not_asked)
        else:
            report("google photos", why)

    report("wrong token",
           check_answers(server, {"a wrong token": WRONG_TOKEN, "no token": None}, 401))
    if callers:
        report("caller token", check_answers(server, callers, 401))
    if duet:
        report("duet", check_admitted(as_duet(server, duet)))
        report("duet album", _delete_album_unknown(as_duet(server, duet)))
    if keyed and private_url:
        private = Server(private_url, server.token, http=server.http)
        if callers:
            report("private port", check_answers(private, callers, 200))
        report("private main token",
               check_answers(private, {"the main token": server.token}, 401))
        if callers:
            report("private album", check_not_offered(private_url, callers, server.http))
        if digests:
            report("private digest", check_answers(private, digests, 401))
    elif keyed and not failed:
        say("did not run: the private port is not published here, so its checks were not asked")
        return BUSY

    say("%s: %d check(s) failed" % ("red" if failed else "green", failed) if failed
        else "green: the running server is %s" % sha[:12])
    return 1 if failed else 0


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--expect-sha", required=True, help="the commit the server must report")
    args = parser.parse_args(argv)
    try:
        base, token = where_and_how()
    except CannotRun as exc:
        print("did not run: %s" % exc)
        return BUSY
    try:
        callers = caller_tokens()
    except CannotRun as exc:
        print("caller token not asked: %s" % exc)
        callers = {}
    private = ""
    if callers:
        try:
            private = private_url()
        except CannotRun as exc:
            print("private port not found: %s" % exc)
    try:
        duet = duet_token()
    except CannotRun as exc:
        print("duet not asked: %s" % exc)
        duet = ""
    return run(Server(base, token), args.expect_sha, callers=callers, private_url=private,
               duet=duet)


if __name__ == "__main__":
    sys.exit(main())
