# -*- coding: utf-8 -*-
"""Let the running immich-mcp upload from one more folder of this machine, read-only.

    python ops/read_folder.py status
    python ops/read_folder.py add --under FOLDER --holding TEXT
    python ops/read_folder.py remove

`add` takes the one folder directly under FOLDER that holds a photo or a video with
TEXT in its name. So nobody has to write the folder's own name down: it can be private,
and it is not printed here either.

The folder goes into an override file (COMPOSE_FILE) in the compose project's own
folder: READ_ROOTS, and a read-only mount. The server uploads from it and refuses to
move, delete or write there. Compose records the file among the container's files, so
ops/autodeploy.py keeps it on every later deploy. `add` again replaces the folder.

The one container is recreated and ops/verify.py asked; whatever fails there puts the
old settings back.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path, PureWindowsPath

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "server")]

import autodeploy  # noqa: E402
import deploy_lock  # noqa: E402
from caller_key import Refused, _inspect, _recreate, _write  # noqa: E402
from folders import MEDIA, ending  # noqa: E402

SETTING = "READ_ROOTS"
INSIDE = "/readonly"
COMPOSE_FILE = "compose-read-only.yml"


def _media(folder: Path) -> list[str]:
    return [f.name for f in folder.iterdir() if ending(f.name) in MEDIA and f.is_file()]


def find(under: Path, holding: str) -> Path:
    """The one folder directly under `under` with such a file in it."""
    if len(holding.strip()) < 8:
        raise Refused("--holding is too short to tell one folder from another")
    if not under.is_dir():
        raise Refused("--under is not a folder on this machine")
    fits = [d for d in under.iterdir() if d.is_dir() and not d.is_symlink()
            and any(holding.casefold() in name.casefold() for name in _media(d))]
    if len(fits) != 1:
        raise Refused("%d folders there hold such a file, not one" % len(fits))
    if ";" in str(fits[0]):
        raise Refused("the folder's name has a ; in it, which %s cannot say" % SETTING)
    return fits[0]


def override(service: str, folder: Path) -> str:
    def literal(value: str) -> str:
        return json.dumps(value.replace("$", "$$"))  # compose fills in a bare $

    return "\n".join([
        "# Written by ops/read_folder.py of immich-mcp: a folder to upload from, read-only.",
        "services:", "  %s:" % json.dumps(service),
        "    environment:",
        "      %s: %s" % (SETTING, literal("%s=%s" % (folder, INSIDE))),
        "    volumes:",
        "      - type: bind",
        "        source: %s" % literal(str(folder)),
        "        target: %s" % json.dumps(INSIDE),
        "        read_only: true",
        # Should the folder go one day, a deploy must still start the container.
        "        bind:", "          create_host_path: true", ""])


def mounted(svc: dict) -> str:
    """"no", "read-only" or "read and write", as docker has it."""
    for mount in _inspect(svc["container"]).get("Mounts") or []:
        if mount.get("Destination") == INSIDE:
            return "read and write" if mount.get("RW", True) else "read-only"
    return "no"


def change(repo: Path, svc: dict, folder: Path | None) -> str:
    """Recreate the container with this folder, or with none. Returns what verify said."""
    sha = autodeploy.live_build(svc).get("sha", "")
    if not sha:
        raise Refused("the running server does not say what it was built from")
    compose = Path(svc["workdir"]) / COMPOSE_FILE
    old = compose.read_bytes() if compose.exists() else None
    others = [f for f in svc["files"] if PureWindowsPath(f).name != COMPOSE_FILE]

    def put_back() -> str:
        if old is not None:
            _write(compose, old)
        back = _recreate(svc, sha)
        if old is None:
            compose.unlink(missing_ok=True)
        return back

    try:
        if folder:
            _write(compose, override(svc["service"], folder).encode("utf-8"))
        why = _recreate(dict(svc, files=others + ([str(compose)] if folder else [])), sha)
        if not why and mounted(svc) != ("read-only" if folder else "no"):
            why = "the folder's mount is not as asked"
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
    if not folder:
        compose.unlink(missing_ok=True)
    return checked["said"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("status")
    add = verbs.add_parser("add")
    add.add_argument("--under", type=Path, required=True)
    add.add_argument("--holding", required=True, help="part of the name of a file in it")
    verbs.add_parser("remove")
    args = parser.parse_args(argv)

    lock = ""
    try:
        if args.verb == "status":
            print("a folder to upload from, mounted: %s" % mounted(autodeploy.service_of()))
            return 0
        folder = find(args.under, args.holding) if args.verb == "add" else None
        lock = deploy_lock.try_take(autodeploy.DEPLOY_LOCK, "immich-mcp's read-only folder")
        if not lock:
            raise Refused("a deploy is running; try again when it is done")
        svc = autodeploy.service_of()
        if not folder and mounted(svc) == "no":
            raise Refused("there is no such folder to take away")
        said = change(autodeploy.REPO_ROOT, svc, folder)
        print("%s. verify %s" % ("one folder, %d photos and videos, read-only" % len(_media(folder))
                                 if folder else "the folder is no longer mounted", said))
        return 0
    except (Refused, autodeploy.NoContainer) as exc:
        print("refused: %s" % exc)
        return 1
    finally:
        if lock:
            deploy_lock.release(autodeploy.DEPLOY_LOCK, lock)


if __name__ == "__main__":
    sys.exit(main())
