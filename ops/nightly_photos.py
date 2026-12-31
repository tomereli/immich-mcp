# -*- coding: utf-8 -*-
"""Ask the running server the known search in Google Photos, every night.

    python ops/nightly_photos.py

door/photos_door.py install registers the task that runs this. The check is
ops/verify.py's `google photos`. When it is red, one issue is opened in this
repository, or the one already open gets a comment. This repository is public,
so only a sentence about the search is written there: no hit, id or result, and
no other error's text. A set-up that waits for a person is not red.

A door that is not signed in is not red either. It has an issue of its own, one for
good: opened the first night, commented on every night it lasts, closed by the first
green search, and opened again if it comes back.

Exit codes: 0 green, not signed in or not asked; 1 red and written down; 3 the check could not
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
SIGNED_OUT = (verify.SIGNED_OUT + ". No search was made. On the PC: "
              "python door/photos_door.py sign-in")
SIGNED_IN = "Google Photos is signed in: the known search found what it should."
# How a sentence about the search itself begins (door/google_photos.py, photos_find).
PUBLIC = ("Google Photos", "The photos door", "The photos browser", "Google did not")
NOTHING = "found nothing with a capture time"
UNSAID = ("The search failed, and why is not written here: run ops/verify.py on the PC.")
BUSY = 3


def sentence(why: str) -> str:
    """What of a red check may be written in a public issue."""
    return why if why.startswith(PUBLIC) or why.endswith(NOTHING) else UNSAID


def check(server: verify.Server) -> tuple[str, str]:
    """(why it is red, why it was not asked); both empty when green."""
    try:
        if str(server.healthz().get("mode")) != "full":
            return "", "the server only reads"
        return verify.ask_photos(server)
    except (OSError, ValueError, RuntimeError) as exc:
        return str(exc) or type(exc).__name__, ""


def _gh(*args: str) -> str:
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=120,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if out.returncode != 0:
        raise OSError("gh exited %d" % out.returncode)
    return out.stdout


def _signed_out_issue(gh) -> tuple[str, bool]:
    """(where the one issue about the sign-in is, or "", whether it is open)."""
    listed = json.loads(gh("repos/%s/issues?state=all&creator=%s&per_page=100"
                           % (REPO, REPO.partition("/")[0])))
    for issue in listed:
        if issue.get("title") == verify.SIGNED_OUT and "pull_request" not in issue:
            return "repos/%s/issues/%d" % (REPO, issue["number"]), issue.get("state") != "closed"
    return "", False


def tell_signed_out(gh=_gh) -> None:
    where, is_open = _signed_out_issue(gh)
    if not where:
        gh("repos/%s/issues" % REPO, "-f", "title=" + verify.SIGNED_OUT, "-f", "body=" + SIGNED_OUT)
        return
    if not is_open:
        gh(where, "-X", "PATCH", "-f", "state=open")
    gh(where + "/comments", "-f", "body=" + SIGNED_OUT)


def tell_signed_in(gh=_gh) -> None:
    where, is_open = _signed_out_issue(gh)
    if is_open:
        gh(where + "/comments", "-f", "body=" + SIGNED_IN)
        gh(where, "-X", "PATCH", "-f", "state=closed")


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
    why, not_asked = check(server)
    state = "red: " + sentence(why) if why else "not asked: " + not_asked if not_asked else "green"
    try:
        if why:
            tell(sentence(why), gh)
        elif not_asked == verify.SIGNED_OUT:
            tell_signed_out(gh)
        elif not not_asked:
            tell_signed_in(gh)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("%s; GitHub was not told: %s" % (state, type(exc).__name__))
        return BUSY
    print(state)
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main())
