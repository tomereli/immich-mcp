# -*- coding: utf-8 -*-
"""One immich-mcp deploy at a time.

Two deploys at once would tag each other's way back as `:previous`. The lock
is a file created with O_EXCL; it names who holds it, the pid and when. A
holder whose process is gone, or that has held it longer than MAX_AGE, holds
nothing and is taken over.

The machine-wide lock (one suite or build on the PC at a time) is not this
file's: sdlcd takes that one before it runs `ops/autodeploy.py`.

Stdlib only.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import time
from pathlib import Path

MAX_AGE = 2 * 3600.0


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def holder(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stale(held: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return not alive(int(held.get("pid") or 0)) or now - float(held.get("since") or 0) > MAX_AGE


def try_take(path: Path, who: str) -> str | None:
    """A token when the lock is now ours, None when someone live holds it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    body = json.dumps({"who": who, "pid": os.getpid(), "since": time.time(), "token": token})
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            held = holder(path)
            if held and not stale(held):
                return None
            try:
                path.unlink()
            except OSError:
                return None
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        return token
    return None


def release(path: Path, token: str) -> None:
    """Let go, only if it is still ours."""
    if holder(path).get("token") == token:
        try:
            Path(path).unlink()
        except OSError:
            pass


def describe(held: dict) -> str:
    if not held:
        return "nobody"
    return "%s (pid %s, for %d s)" % (held.get("who") or "?", held.get("pid") or "?",
                                     int(time.time() - float(held.get("since") or 0)))
