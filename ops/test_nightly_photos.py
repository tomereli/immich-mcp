# -*- coding: utf-8 -*-
"""ops/nightly_photos.py and the task that runs it."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "door"))

import nightly_photos  # noqa: E402
import photos_door  # noqa: E402
import verify  # noqa: E402
from test_verify import TOKEN, FakeServer  # noqa: E402

CHANGED = "Google Photos' page has changed: there are results, and this server can no longer read them."


FOUND = json.dumps({"hits": [{"id": "AF1QipSecret", "taken_at": "2026-12-18T19:30:00+02:00"}]})
SIGNED_OUT = json.dumps({"signed_in": False, "error": verify.SIGNED_OUT})
LATE = "The photos door timed out on the PC at the step: start Chrome."


class GitHub:
    def __init__(self):
        self.issues: list[dict] = []
        self.comments: list[tuple[str, str]] = []

    def __call__(self, path, *args):
        fields = dict(a.split("=", 1) for a in args if "=" in a)
        if not fields:
            return json.dumps([i for i in self.issues
                               if "state=all" in path or i.get("state") != "closed"])
        if "state" in fields:
            [issue] = [i for i in self.issues if path.endswith("/%d" % i["number"])]
            issue["state"] = fields["state"]
        elif path.endswith("/comments"):
            self.comments.append((path, fields["body"]))
        else:
            self.issues.append({"number": 7 + len(self.issues), **fields})
        return "{}"


def _night(monkeypatch, github, said, mode="full"):
    fake = FakeServer(mode=mode, photos=said)
    monkeypatch.setattr(verify, "where_and_how", lambda: ("http://127.0.0.1:3002", TOKEN))
    real = verify.Server
    monkeypatch.setattr(verify, "Server", lambda base, token: real(base, token, http=fake))
    try:
        return nightly_photos.main(github)
    finally:
        monkeypatch.setattr(verify, "Server", real)


def test_red_nights_share_one_open_issue(monkeypatch):
    github = GitHub()
    github.issues = [{"number": 3, "title": "something else"},
                     {"number": 4, "title": nightly_photos.TITLE, "pull_request": {}}]
    for _ in range(3):
        assert _night(monkeypatch, github, CHANGED) == 1

    [opened] = github.issues[2:]
    assert opened["title"] == nightly_photos.TITLE and opened["body"] == CHANGED
    assert github.comments == [("repos/%s/issues/%d/comments" % (nightly_photos.REPO,
                                                                 opened["number"]), CHANGED)] * 2


@pytest.mark.parametrize("said", [
    FOUND,
    "The photos door is not set up on the PC: see the README.",
])
def test_a_green_night_and_a_door_not_set_up_write_nothing(monkeypatch, said):
    github = GitHub()
    assert _night(monkeypatch, github, said) == 0
    assert github.issues == [] and github.comments == []


@pytest.mark.parametrize("said", [
    json.dumps({"hits": [{"id": "AF1QipSecret", "taken_at": None}]}),
    "Immich is not responding. Check that the-house-pc is powered on.",
    "Unexpected KeyError: 'AF1QipSecret'",
])
def test_the_issue_holds_no_id_and_no_other_errors_text(monkeypatch, said):
    github = GitHub()
    assert _night(monkeypatch, github, said) == 1
    [issue] = github.issues
    assert "AF1QipSecret" not in issue["body"] and "the-house-pc" not in issue["body"]


def test_nights_without_a_sign_in_share_one_issue_that_is_not_the_red_one(monkeypatch):
    github = GitHub()
    for _ in range(3):
        assert _night(monkeypatch, github, SIGNED_OUT) == 0
    [issue] = github.issues
    assert issue["title"] == verify.SIGNED_OUT != nightly_photos.TITLE
    assert [body for _, body in github.comments] == [nightly_photos.SIGNED_OUT] * 2

    issue["state"] = "closed"  # by hand, and still nobody signed in
    assert _night(monkeypatch, github, SIGNED_OUT) == 0
    assert len(github.issues) == 1 and issue["state"] == "open"


def test_the_first_green_night_closes_it_and_a_red_one_does_not(monkeypatch):
    github = GitHub()
    _night(monkeypatch, github, SIGNED_OUT)
    assert _night(monkeypatch, github, LATE) == 1
    signed_out, red = github.issues
    assert signed_out.get("state") != "closed"
    assert red["title"] == nightly_photos.TITLE and red["body"] == LATE
    assert _night(monkeypatch, github, FOUND) == 0
    assert signed_out["state"] == "closed" and red.get("state") != "closed"
    said = len(github.comments)
    assert _night(monkeypatch, github, FOUND) == 0 and len(github.comments) == said


def test_a_server_that_only_reads_is_not_asked(monkeypatch):
    assert _night(monkeypatch, GitHub(), "broken", mode="read") == 0


def test_github_that_cannot_be_told_is_said(monkeypatch):
    def down(*args):
        raise OSError("gh exited 1")

    assert _night(monkeypatch, down, CHANGED) == nightly_photos.BUSY


def test_the_task_runs_the_check_every_night():
    script = photos_door.nightly_script(Path("C:/Users/o'brien/venv/pythonw.exe"))
    assert "o''brien" in script
    assert "nightly_photos.py" in script and photos_door.NIGHTLY.is_file()
    assert "-Daily -At '03:30'" in script and "-StartWhenAvailable" in script
    assert "Register-ScheduledTask -TaskName 'ImmichPhotosNightly'" in script
