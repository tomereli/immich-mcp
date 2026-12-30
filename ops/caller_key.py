# -*- coding: utf-8 -*-
"""Give one caller a key to the running immich-mcp, or take it away.

    python ops/caller_key.py status
    python ops/caller_key.py add NAME --sha256 HEX
    python ops/caller_key.py revoke NAME
    python ops/caller_key.py duet-file FILE

`add` takes the SHA-256 of a token the caller made and keeps, so the token never
travels. `add` and `revoke` change MCP_CALLER_TOKENS in the .env of the running
compose project, recreate the one container and ask ops/verify.py. Whatever
fails there puts the old .env and the old container back.

The private port is published on 127.0.0.1:PRIVATE_PORT by an override file
(COMPOSE_FILE) beside that .env. Compose records it among the container's
files, so ops/autodeploy.py keeps it on every later deploy. While anyone has a
key there is one more, `verify`, made here and used by ops/verify.py alone; it
goes when the last caller goes.

`duet-file` is for Claude Duet, whose claude.ai connector is a URL with the key in
it. It writes that URL, on the public route to the main listener, to a new file
outside the repository. A key that is not in the .env yet is made and added there
as MCP_DUET_TOKEN; the next ops/autodeploy.py gives it to the container.

No token is printed, and neither is any other line of the .env.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import sys
import urllib.parse
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import autodeploy  # noqa: E402
import container as container_info  # noqa: E402
import deploy_lock  # noqa: E402

SETTING = "MCP_CALLER_TOKENS"
PRIVATE_PORT = 3103
COMPOSE_FILE = "compose-callers.yml"
VERIFIER = "verify"
_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LINE = re.compile(r"[ \t]*(?:export[ \t]+)?%s[ \t]*=(.*)" % SETTING)


class Refused(Exception):
    """Nothing was changed, and this is why."""


# ------------------------------------------------------------------ the .env

def read_callers(text: str) -> dict[str, str]:
    """{caller: token or sha256:HEX}, as the .env has them."""
    values = [m.group(1).strip() for m in map(_LINE.match, text.splitlines()) if m]
    if len(values) > 1:
        raise Refused("%s is in the .env more than once" % SETTING)
    value = values[0] if values else ""
    if value[:1] in ("'", '"'):
        if len(value) < 2 or value[-1] != value[0]:
            raise Refused("%s in the .env is quoted in a way this does not read" % SETTING)
        value = value[1:-1]
    callers = {}
    for entry in filter(None, (e.strip() for e in value.split(","))):
        name, _, token = entry.partition("=")
        name, token = name.strip(), token.strip()
        if not (name and token) or name in callers or re.search(r"[\s#$'\"\\]", token):
            raise Refused("%s in the .env has an entry this does not read" % SETTING)
        callers[name] = token
    return callers


def with_callers(text: str, callers: dict[str, str]) -> str:
    """The .env with its one line replaced, and every other line as it was."""
    end = "\r\n" if "\r\n" in text else "\n"
    kept = [line for line in text.splitlines(keepends=True) if not _LINE.match(line)]
    if kept and not kept[-1].endswith(("\n", "\r")):
        kept[-1] += end
    if callers:
        kept.append("%s=%s%s" % (SETTING, ",".join("%s=%s" % c for c in callers.items()), end))
    return "".join(kept)


def _write(path: Path, data: bytes) -> None:
    """All of it or none, and readable by whoever could read it before."""
    part = path.with_name(path.name + ".part")
    try:
        part.unlink(missing_ok=True)
        part.touch(mode=0o600)
        part.write_bytes(data)
        if path.exists():
            shutil.copymode(path, part)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


# ------------------------------------------------------------- the container

def override(service: str) -> str:
    return "\n".join([
        "# Written by ops/caller_key.py of immich-mcp. The private listener, on this",
        "# machine's loopback only. Never put it behind a public tunnel.",
        "services:", "  %s:" % json.dumps(service),
        "    environment:",
        '      MCP_PRIVATE_PORT: "%d"' % PRIVATE_PORT,
        "      %s: ${%s:-}" % (SETTING, SETTING),
        "    ports:",
        '      - "127.0.0.1:%d:%d"' % (PRIVATE_PORT, PRIVATE_PORT), ""])


def _inspect(container: str) -> dict:
    out = autodeploy._run(["docker", "inspect", container])
    if out.returncode != 0:
        raise Refused("docker does not know a container called %s" % container)
    return json.loads(out.stdout)[0]


def port_is_free(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        return False
    except OSError:
        pass
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _recreate(svc: dict, sha: str) -> str:
    """"" when the container came back as the same build, else why not."""
    up = autodeploy.compose_up(svc)
    if up.returncode != 0:
        return "docker compose exited %d" % up.returncode
    return "" if autodeploy.wait_for(svc, sha) else "the server did not answer after the restart"


def _apply(repo: Path, svc: dict, env_file: Path, old: bytes, callers: dict[str, str]) -> str:
    """Recreate the container with these callers. Returns what verify said."""
    sha = autodeploy.live_build(svc).get("sha", "")
    if not sha:
        raise Refused("the running server does not say what it was built from")
    compose = Path(svc["workdir"]) / COMPOSE_FILE
    others = [f for f in svc["files"] if PureWindowsPath(f).name != COMPOSE_FILE]
    new = with_callers(old.decode("utf-8"), callers).encode("utf-8")
    had_compose = compose.exists()

    def put_back() -> str:
        """The .env first, so that nothing later can start with the new one."""
        _write(env_file, old)
        back = _recreate(svc, sha)
        if not had_compose:
            compose.unlink(missing_ok=True)
        return back

    if callers:
        _write(compose, override(svc["service"]).encode("utf-8"))
    wanted = dict(svc, files=others + ([str(compose)] if callers else []),
                  private="127.0.0.1:%d" % PRIVATE_PORT if callers else "")
    try:
        _write(env_file, new)
        why = _recreate(wanted, sha)
        if not why:
            checked = autodeploy.verify(repo, svc, sha)
            why = "" if checked["ok"] else "verify: " + ("; ".join(checked["failed"])
                                                         or checked["said"])
    except BaseException:  # Ctrl+C too: the new container must not stay up
        put_back()
        raise
    if why:
        back = put_back()
        raise Refused("%s. The old settings are back%s" % (
            why, ", and the server did not come back: " + back if back else " and running"))
    return checked["said"]


# ------------------------------------------------------------------- the verbs

def status(svc: dict, env_file: Path, say=print) -> None:
    info = _inspect(svc["container"])
    running = read_callers("%s=%s" % (SETTING, container_info.env(info).get(SETTING, "")))
    written = read_callers(env_file.read_bytes().decode("utf-8"))
    say("callers in the .env: %s" % (", ".join(written) or "none"))
    say("callers of the running server: %s" % (", ".join(running) or "none"))
    say("private port: %s" % (container_info.private_address(info) or "not published"))
    if not container_info.private_address(info):
        say("port %d on this machine: %s" % (
            PRIVATE_PORT, "free" if port_is_free(PRIVATE_PORT) else "taken"))


def change(repo: Path, svc: dict, env_file: Path, verb: str, name: str, digest: str = "",
           say=print) -> None:
    if not _NAME.fullmatch(name) or name in (VERIFIER, "duet"):
        raise Refused("not a caller's name: small letters, digits and -, and not %r or 'duet'"
                      % VERIFIER)
    old = env_file.read_bytes()
    callers = read_callers(old.decode("utf-8"))
    if verb == "add":
        digest = digest.lower()  # Get-FileHash prints capitals
        if not _SHA256.fullmatch(digest):
            raise Refused("--sha256 takes the 64 hex digits of a SHA-256")
        if name in callers:
            raise Refused("%s already has a key; revoke it first" % name)
        if "sha256:" + digest in callers.values():
            raise Refused("another caller already has that key")
        info = _inspect(svc["container"])
        if container_info.env(info).get("PORT", container_info.DEFAULT_PORT) == str(PRIVATE_PORT):
            raise Refused("port %d is the main listener's" % PRIVATE_PORT)
        ours = container_info.private_address(info) == "127.0.0.1:%d" % PRIVATE_PORT
        if not ours and not port_is_free(PRIVATE_PORT):
            raise Refused("port %d on this machine is taken" % PRIVATE_PORT)
        callers.setdefault(VERIFIER, secrets.token_hex(32))
        callers[name] = "sha256:" + digest
    else:
        if name not in callers:
            raise Refused("%s has no key" % name)
        del callers[name]
        if set(callers) == {VERIFIER}:
            callers = {}
    said = _apply(repo, svc, env_file, old, callers)
    say("%s: %s. Callers now: %s. verify %s" % (
        verb, name, ", ".join(c for c in callers if c != VERIFIER) or "none", said))


def public_mcp_url(svc: dict) -> str:
    """The address of /mcp on the main listener as the internet reaches it, or ""."""
    port = autodeploy._port_of(svc["url"])
    for what in ("serve", "funnel"):
        for address, public, proxy in autodeploy._routes(autodeploy._tailscale(what)):
            leads = urllib.parse.urlsplit(proxy)
            path = leads.path.rstrip("/")
            if (public and leads.hostname in ("127.0.0.1", "localhost")
                    and autodeploy._port_of(proxy) == port and path in ("", "/mcp")):
                return address if path else address + "/mcp"
    return ""


def duet_file(svc: dict, env_file: Path, to: Path, say=print) -> None:
    if autodeploy.REPO_ROOT.resolve() in to.resolve().parents:
        raise Refused("not inside the repository: the file holds a key")
    if to.exists():
        raise Refused("that file is there already; name a new one")
    url = public_mcp_url(svc)
    if not url:
        raise Refused("Tailscale has no public route to the main listener")
    text = env_file.read_bytes().decode("utf-8")
    key = autodeploy.duet_key(text)
    if not key:
        key = secrets.token_urlsafe(32)
        end = "\r\n" if "\r\n" in text else "\n"
        kept = [line for line in text.splitlines(keepends=True)
                if not autodeploy.DUET_LINE.match(line)]
        if kept and not kept[-1].endswith(("\n", "\r")):
            kept[-1] += end
        kept.append("%s=%s%s" % (autodeploy.DUET_SETTING, key, end))
        _write(env_file, "".join(kept).encode("utf-8"))
    try:
        with to.open("x", encoding="utf-8") as fh:
            fh.write("%s?token=%s\n" % (url, urllib.parse.quote(key, safe="")))
    except OSError as exc:
        raise Refused("the file was not written: %s" % type(exc).__name__)
    say("the connector's URL is in %s. Next: python ops/autodeploy.py, then paste it into "
        "claude.ai and delete the file" % to)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("status")
    add = verbs.add_parser("add")
    add.add_argument("name")
    add.add_argument("--sha256", required=True, help="of the token the caller keeps")
    verbs.add_parser("revoke").add_argument("name")
    verbs.add_parser("duet-file").add_argument("file", type=Path)
    args = parser.parse_args(argv)

    lock = ""
    try:
        svc = autodeploy.service_of()
        env_file = Path(svc["workdir"]) / ".env"
        if not env_file.is_file():
            raise Refused("there is no .env in the compose project's folder")
        if args.verb == "status":
            status(svc, env_file)
            return 0
        lock = deploy_lock.try_take(autodeploy.DEPLOY_LOCK, "immich-mcp's caller key")
        if not lock:
            raise Refused("a deploy is running; try again when it is done")
        if args.verb == "duet-file":
            duet_file(svc, env_file, args.file)
            return 0
        change(autodeploy.REPO_ROOT, svc, env_file, args.verb, args.name,
               getattr(args, "sha256", ""))
        return 0
    except (Refused, autodeploy.NoContainer) as exc:
        print("refused: %s" % exc)
        return 1
    finally:
        if lock:
            deploy_lock.release(autodeploy.DEPLOY_LOCK, lock)


if __name__ == "__main__":
    sys.exit(main())
