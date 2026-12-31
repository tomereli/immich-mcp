# -*- coding: utf-8 -*-
"""A question to Google Photos always ends, and says where it was. No browser is needed:
what hangs here is a stand-in, in a real process of its own."""
from __future__ import annotations

import functools
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "door"))
import apart  # noqa: E402
import google_photos  # noqa: E402
from refused import Refused  # noqa: E402

LONG = 600
NOT_SIGNED_IN = "^Google Photos is not signed in on the PC$"


class Stuck:
    """Answers "ok", and hangs at the step it is asked for, with a child as Chrome is one."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.step = lambda name: None

    def find(self, what):
        self.step("start Chrome")
        if what == "sees a sign-in":
            (self.folder / "signed-in").touch()
        elif what == "ok":
            return {"hits": []}
        elif what == "refused":
            raise Refused("No such thing.", "item")
        elif what == "dies":
            sys.exit(3)
        elif what == "breaks":
            raise RuntimeError("at https://photos.google.com/x?token=SECRET")
        elif what != "start Chrome":
            self.step(what)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(%d)" % LONG])
        (self.folder / "child").write_text(str(child.pid))
        time.sleep(LONG)


@pytest.fixture
def door(tmp_path):
    made = []

    def make(find_seconds=LONG, unseen_seconds=LONG):
        google = apart.Apart(functools.partial(Stuck, tmp_path), tmp_path / "signed-in")
        made.append(google)
        google.unseen_seconds = LONG
        google.ready()
        assert google.find("ok") == {"hits": []}  # its process is up, however busy the machine
        google.seconds["find"], google.unseen_seconds = find_seconds, unseen_seconds
        return google

    make.seen = tmp_path / "signed-in"
    make.child = tmp_path / "child"
    yield make
    for each in made:
        each.close()


def test_the_limits_answer_before_whoever_asked_gives_up():
    assert apart.UNSEEN_SECONDS + 7 < 30  # ending the browser takes 7 at most
    assert apart.FIND_SECONDS + 7 < 180 and apart.FETCH_SECONDS + 7 < 900


def test_a_browser_that_hangs_before_any_sign_in_was_seen_is_not_signed_in(door):
    google = door(unseen_seconds=2)
    began = time.monotonic()
    with pytest.raises(Refused, match=NOT_SIGNED_IN) as said:
        google.find("start Chrome")
    assert said.value.code == "sign-in" and time.monotonic() - began < 15


def test_a_browser_that_hangs_later_says_its_step_also_before_a_sign_in_was_seen(door):
    with pytest.raises(Refused, match="timed out on the PC at the step: search"):
        door(find_seconds=5, unseen_seconds=2).find("search")


@pytest.mark.parametrize("step", ["start Chrome", "open the page", "search", "read the results"])
def test_a_late_question_says_its_step_and_the_next_is_answered(door, step):
    door.seen.touch()
    google = door(find_seconds=2)
    with pytest.raises(Refused, match="^The photos door timed out on the PC at the step: %s.$" % step):
        google.find(step)
    google.seconds["find"] = LONG
    assert google.find("ok") == {"hits": []}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows leaves a process's children behind")
def test_a_late_browser_is_ended_with_its_chrome(door):
    door.seen.touch()
    with pytest.raises(Refused, match="timed out"):
        door(find_seconds=3).find("search")
    listed = subprocess.run(["tasklist", "/FI", "PID eq " + door.child.read_text()],
                            capture_output=True, text=True).stdout
    assert "python" not in listed.lower()


def test_a_sign_in_that_is_seen_gives_the_search_its_full_time(door):
    with pytest.raises(Refused, match="timed out"):
        door(find_seconds=4, unseen_seconds=3).find("sees a sign-in")


def test_a_question_behind_a_late_one_ends_too(door):
    google = door(unseen_seconds=3)
    first = threading.Thread(target=lambda: pytest.raises(Refused, google.find, "start Chrome"))
    first.start()
    began = time.monotonic()
    with pytest.raises(Refused, match=NOT_SIGNED_IN):
        google.find("start Chrome")
    assert time.monotonic() - began < 15
    first.join()


def test_a_refusal_a_crash_and_an_ended_browser_are_told(door):
    google = door()
    with pytest.raises(Refused, match="No such thing"):
        google.find("refused")
    with pytest.raises(Refused, match="RuntimeError") as said:
        google.find("breaks")
    assert "SECRET" not in str(said.value)
    with pytest.raises(Refused, match="broke off on the PC at the step: start Chrome"):
        google.find("dies")
    assert google.find("ok") == {"hits": []}


def test_a_chrome_that_does_not_start_is_a_sign_in_until_one_was_seen(tmp_path, monkeypatch):
    sync_api = pytest.importorskip("playwright.sync_api")
    google = google_photos.GooglePhotos(tmp_path / "profile")

    def fails(self, *args, **kwargs):
        raise sync_api.Error("the profile is in use")

    monkeypatch.setattr(sync_api.BrowserType, "launch_persistent_context", fails)
    with pytest.raises(Refused, match=NOT_SIGNED_IN):
        google.find("masha", None, None, 1)
    google.seen.touch()
    with pytest.raises(Refused, match="did not start"):
        google.find("masha", None, None, 1)
