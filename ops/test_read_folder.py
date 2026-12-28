# -*- coding: utf-8 -*-
"""ops/read_folder.py: one folder in, read-only, and out; and the old settings back when
the server does not come up green."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import autodeploy  # noqa: E402
import deploy_lock  # noqa: E402
import read_folder  # noqa: E402

SHA = "a" * 40
PRIVATE = "a private name $1"
CLIP = "clip_ABCDEF123456.mp4"


class Machine:
    """docker, and a container with the mount its last `up` was told of."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.files = [str(folder / "docker-compose.yml"), r"C:\old\ops\compose-limits.yml"]
        self.mounts: list[dict] = []
        self.writable = False
        self.ups: list[list[str]] = []
        self.up_codes: list[int] = []
        self.verify_codes: list[int] = []

    def inspect(self) -> dict:
        return {"Image": "sha256:x", "Mounts": self.mounts, "HostConfig": {"PortBindings": {
            "3002/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3002"}]}}, "Config": {
                "Image": "live", "Env": ["PORT=3002"], "Labels": {
                    "com.docker.compose.project": "live", "com.docker.compose.service": "svc",
                    "com.docker.compose.project.config_files": ",".join(self.files),
                    "com.docker.compose.project.working_dir": str(self.folder)}}}

    def run(self, args, cwd=None, timeout=None, env=None):
        args = [str(a) for a in args]
        done = lambda code=0, out="": subprocess.CompletedProcess(args, code, out, "")  # noqa: E731
        if args[:2] == ["docker", "inspect"]:
            return done(out=json.dumps([self.inspect()]))
        if args[:2] == ["docker", "compose"]:
            files = [args[i + 1] for i, a in enumerate(args) if a == "-f"]
            self.ups.append(files)
            code = self.up_codes.pop(0) if self.up_codes else 0
            if code == 0:
                self.files = files
                self.mounts = []
                for f in files:
                    if f.endswith(read_folder.COMPOSE_FILE):
                        assert "read_only: true" in Path(f).read_text(encoding="utf-8")
                        self.mounts = [{"Destination": "/readonly", "RW": self.writable}]
            return done(code)
        if "tailscale" in args[0]:
            return done(127)
        assert args[1].endswith("verify.py") and args[-1] == SHA
        code = self.verify_codes.pop(0) if self.verify_codes else 0
        return done(code, {0: "ok   healthz\n", 1: "FAIL healthz: no\n"}[code])


@pytest.fixture
def machine(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    m = Machine(project)
    monkeypatch.setattr(autodeploy, "_run", m.run)
    monkeypatch.setattr(autodeploy, "DEPLOY_LOCK", tmp_path / "deploy.lock")
    monkeypatch.setattr(autodeploy, "LIMITS_FILE", tmp_path / "compose-limits.yml")
    monkeypatch.setattr(autodeploy, "live_build", lambda svc: {"sha": SHA})
    return m


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "store"
    for name, files in ((PRIVATE, [CLIP, "a.jpg", "a.pdf"]), ("another", ["b.jpg", "x.pdf"])):
        (folder / name).mkdir(parents=True)
        for f in files:
            (folder / name / f).write_bytes(b"x")
    (folder / "keys.db").write_bytes(b"secret")
    return folder


def _add(store, holding="abcdef123456"):
    return read_folder.main(["add", "--under", str(store), "--holding", holding])


def _compose(m) -> Path:
    return m.folder / read_folder.COMPOSE_FILE


def test_the_folder_that_holds_the_file_is_mounted_read_only_and_never_named(machine, store, capsys):
    assert _add(store) == 0
    said = _compose(machine).read_text(encoding="utf-8")
    private = json.dumps(str(store / PRIVATE).replace("$", "$$"))
    assert "source: %s\n        target: \"/readonly\"\n        read_only: true" % private in said
    assert "READ_ROOTS: %s" % json.dumps(str(store / PRIVATE).replace("$", "$$") + "=/readonly") in said
    assert "another" not in said
    said = capsys.readouterr().out
    assert "one folder, 2 photos and videos, read-only" in said and "1/1" in said
    assert PRIVATE not in said


def test_the_next_deploy_keeps_it(machine, store):
    _add(store)
    autodeploy.compose_up(autodeploy.service_of())
    assert [Path(f).name for f in machine.ups[-1]] == [
        "docker-compose.yml", read_folder.COMPOSE_FILE, "compose-limits.yml"]


def test_it_is_taken_away(machine, store, capsys):
    _add(store)
    assert read_folder.main(["remove"]) == 0
    assert machine.mounts == [] and not _compose(machine).exists()
    assert [Path(f).name for f in machine.ups[-1]] == ["docker-compose.yml", "compose-limits.yml"]
    assert read_folder.main(["remove"]) == 1


def test_status_says_how_it_is_mounted(machine, store, capsys):
    read_folder.main(["status"])
    _add(store)
    capsys.readouterr()
    read_folder.main(["status"])
    assert capsys.readouterr().out == "a folder to upload from, mounted: read-only\n"


@pytest.mark.parametrize("holding", ["not-there-at-all", "x", "        ", "keys.db.keys.db"])
def test_no_single_folder_changes_nothing(machine, store, holding, capsys):
    assert _add(store, holding) == 1
    assert machine.ups == [] and PRIVATE not in capsys.readouterr().out


def test_two_folders_with_such_a_file_change_nothing(machine, store, capsys):
    (store / "another" / CLIP).write_bytes(b"x")
    assert _add(store) == 1
    assert "2 folders" in capsys.readouterr().out and machine.ups == []


@pytest.mark.parametrize("up, verify, writable, why", [
    ([1], [], False, "docker compose exited 1"),
    ([], [1], False, "verify: healthz: no"),
    ([], [], True, "not as asked"),
])
def test_what_does_not_come_up_green_is_put_back(machine, store, capsys, up, verify, writable, why):
    machine.up_codes, machine.verify_codes, machine.writable = up, verify, writable
    assert _add(store) == 1
    said = capsys.readouterr().out
    assert why in said and "The old settings are back and running" in said
    assert machine.mounts == [] and not _compose(machine).exists() and len(machine.ups) == 2


def test_a_red_second_folder_leaves_the_first(machine, store):
    _add(store)
    before = _compose(machine).read_bytes()
    machine.verify_codes = [1]
    (store / "another" / "other_ABCDEF99.mp4").write_bytes(b"x")
    assert _add(store, "ABCDEF99") == 1
    assert _compose(machine).read_bytes() == before and machine.mounts


def test_it_waits_for_no_deploy(machine, store, capsys):
    token = deploy_lock.try_take(autodeploy.DEPLOY_LOCK, "a deploy")
    try:
        assert _add(store) == 1
    finally:
        deploy_lock.release(autodeploy.DEPLOY_LOCK, token)
    assert "a deploy is running" in capsys.readouterr().out and machine.ups == []
