# -*- coding: utf-8 -*-
"""Google Photos in a process of its own, so that a question always ends.

A call into a browser that hangs cannot be interrupted from inside the process that made
it. The process here says which step it is on, and one that is late is ended with the
Chrome it started. The next question starts another.
"""
from __future__ import annotations

import logging
import multiprocessing
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from google_photos import SIGN_IN, START_CHROME
from refused import Refused

log = logging.getLogger("photos_door")

FIND_SECONDS = 170.0   # under the server's 180
FETCH_SECONDS = 880.0  # under the server's 900
# While no sign-in has been seen, a Chrome that has not started by now is taken to be waiting for
# one: its sign-in window may have the profile.
UNSEEN_SECONDS = 20.0


class _Tell(logging.Handler):
    """The log file has one writer, which is the door."""

    def __init__(self, line: Any):
        super().__init__()
        self.line = line

    def emit(self, record: logging.LogRecord) -> None:
        self.line.send(("log", record.levelno, record.getMessage()))


def _work(make: Callable[[], Any], line: Any) -> None:
    log.addHandler(_Tell(line))
    log.setLevel(logging.INFO)
    log.propagate = False
    shelf = make()
    shelf.step = lambda name: line.send(("step", name))
    while True:
        try:
            verb, question = line.recv()
        except (EOFError, OSError):
            return  # the door is gone
        try:
            said = ("answer", getattr(shelf, verb)(*question))
        except Refused as exc:
            said = ("refused", str(exc), exc.code)
        except Exception as exc:  # noqa: BLE001 - the next question must still be answered
            log.exception("%s failed: %s", verb, exc)
            said = ("failed", type(exc).__name__)
        line.send(said)


class Apart:
    """`make()` gives the GooglePhotos that answers. `seen` is the file that is there while
    the last thing known of the profile is that it is signed in."""

    def __init__(self, make: Callable[[], Any], seen: Path, find_seconds: float = FIND_SECONDS,
                 fetch_seconds: float = FETCH_SECONDS, unseen_seconds: float = UNSEEN_SECONDS):
        self.make, self.seen = make, Path(seen)
        self.seconds: Dict[str, float] = {"find": find_seconds, "fetch": fetch_seconds}
        self.unseen_seconds = unseen_seconds
        self.step = START_CHROME
        self._one = threading.Lock()  # a Chrome profile opens only once
        self._process: Optional[Any] = None
        self._line: Optional[Any] = None

    def find(self, *question: Any) -> Dict[str, Any]:
        return self._ask("find", question)

    def fetch(self, *question: Any) -> tuple:
        return self._ask("fetch", question)

    def ready(self) -> None:
        """Start the process ahead of a question: on a busy PC that alone takes seconds."""
        with self._one:
            self._start()

    def close(self) -> None:
        with self._one:
            self._end()

    @contextmanager
    def aside(self) -> Iterator[None]:
        """The profile is free meanwhile, for the sign-in window. A question waits for it, or is
        told that Google is not signed in."""
        with self._one:
            self._end()
            self.step = START_CHROME  # what a question that waits meanwhile is at
            try:
                yield
            finally:
                self._start()

    def _start(self) -> None:
        if self._process is not None and self._process.is_alive():
            return
        self._end()
        spawn = multiprocessing.get_context("spawn")
        self._line, theirs = spawn.Pipe()
        self._process = spawn.Process(target=_work, args=(self.make, theirs), daemon=True)
        self._process.start()
        theirs.close()

    def _end(self) -> None:
        process, line = self._process, self._line
        self._process = self._line = None
        if process is not None and process.is_alive():
            if os.name == "nt":  # with the Chrome it started, which holds the profile
                try:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                                   capture_output=True, timeout=5,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.SubprocessError) as exc:
                    log.warning("the browser's process was not ended whole: %s", type(exc).__name__)
            process.kill()
            process.join(2)
        if line is not None:
            line.close()

    def _waits_for_him(self) -> bool:
        return self.step == START_CHROME and not self.seen.exists()

    def _late(self, sentence: str) -> Refused:
        log.warning("late at the step: %s", self.step)
        if self._waits_for_him():
            return Refused(SIGN_IN, "sign-in")
        return Refused(sentence % self.step, "browser")

    def _ask(self, verb: str, question: tuple) -> Any:
        began = time.monotonic()

        def left() -> float:
            most = self.seconds[verb]
            if self._waits_for_him():
                most = min(most, self.unseen_seconds)
            return most - (time.monotonic() - began)

        if not self._one.acquire(timeout=max(left(), 0)):
            raise self._late("The photos door timed out on the PC: another question was still at "
                             "the step: %s.")
        try:
            self.step = START_CHROME
            try:
                self._start()
                self._line.send((verb, question))
                while True:
                    if not self._line.poll(max(min(left(), 0.5), 0)):
                        if left() <= 0:
                            self._end()
                            raise self._late("The photos door timed out on the PC at the step: %s.")
                        continue
                    kind, *said = self._line.recv()
                    if kind == "step":
                        self.step = said[0]
                    elif kind == "log":
                        log.log(said[0], "%s", said[1])
                    elif kind == "answer":
                        return said[0]
                    elif kind == "refused":
                        raise Refused(*said)
                    else:
                        raise Refused("The photos door failed on the PC (%s) at the step: %s. Its log "
                                      "there says why." % (said[0], self.step))
            except (EOFError, OSError):
                self._end()
                raise Refused("The photos door's browser broke off on the PC at the step: %s."
                              % self.step, "browser") from None
        finally:
            self._one.release()
