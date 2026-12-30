# -*- coding: utf-8 -*-
"""Ask the running server the known search in Google Photos, every night.

    python ops/nightly_photos.py

door/photos_door.py install registers the task that runs this. The check is
ops/verify.py's `google photos`. When it is red, one issue is opened in this
repository, or the one already open gets a comment. This repository is public,
so only a sentence about the search is written there: no hit, id or result, and
no other error's text. A sign-in or a set-up that waits for a person is not red.

Exit codes: 0 green or not asked; 1 red and written down; 3 the check could not
run, or GitHub could not be told.

Stdlib only.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify  # noqa: E402

REPO = "tomereli/immich-mcp"
TITLE = "The nightly Google Photos search is red"
# How a sentence about the search itself begins (door/google_photos.py, photos_find).
PUBLIC = ("Google Photos", "The photos door", "The photos browser", "Google did not")
NOTHING = "found nothing with a capture time"
UNSAID = ("The search failed, and why is not written here: run ops/verify.py on the PC.")
BUSY = 3


def sentence(why: str) -> str:
    """What of a red check may be written in a public issue."""
    return why if why.startswith(PUBLIC) or why.endswith(NOTHING) else UNSAID


def check(server: verify.Server) -> str:
    """"" when green or not asked, else why it is red."""
    try:
        if str(server.healthz().get("mode")) != "full":
            return ""
        return verify.ask_photos(server)[0]
    except (OSError, ValueError, RuntimeError) as exc:
        return str(exc) or type(exc).__name__


def _gh(*args: str) -> str:
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=120,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if out.returncode != 0:
        raise OSError("gh exited %d" % out.returncode)
    return out.stdout


def tell(why: str, gh=_gh) -> None:
    """A comment on the open issue, else a new one."""
    listed = json.loads(gh("repos/%s/issues?state=open&creator=%s&per_page=100"
                           % (REPO, REPO.partition("/")[0])))
    number = next((i["number"] for i in listed
                   if i.get("title") == TITLE and "pull_request" not in i), None)
    if number is None:
        gh("repos/%s/issues" % REPO, "-f", "title=" + TITLE, "-f", "body=" + why)
    else:
        gh("repos/%s/issues/%d/comments" % (REPO, number), "-f", "body=" + why)


def main(gh=_gh) -> int:
    try:
        server = verify.Server(*verify.where_and_how())
    except verify.CannotRun as exc:
        print("did not run: %s" % exc)
        return BUSY
    why = check(server)
    if not why:
        print("green")
        return 0
    try:
        tell(sentence(why), gh)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("red, and GitHub was not told: %s" % type(exc).__name__)
        return BUSY
    print("red: %s" % sentence(why))
    return 1


if __name__ == "__main__":
    sys.exit(main())
