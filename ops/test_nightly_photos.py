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


class GitHub:
    def __init__(self):
        self.issues: list[dict] = []
        self.comments: list[tuple[str, str]] = []

    def __call__(self, path, *args):
        fields = dict(a.split("=", 1) for a in args if a != "-f")
        if not fields:
            return json.dumps(self.issues)
        if path.endswith("/comments"):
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
    json.dumps({"hits": [{"id": "AF1QipSecret", "taken_at": "2026-12-18T19:30:00+02:00"}]}),
    "Google sign-in is needed in the photos browser on the PC",
    "The photos door is not set up on the PC: see the README.",
])
def test_a_green_night_and_a_sign_in_write_nothing(monkeypatch, said):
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
