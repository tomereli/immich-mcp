# -*- coding: utf-8 -*-
"""ops/autodeploy.py against a pretend docker, git and GitHub.

Nothing here runs docker. `_run` is replaced by a machine that remembers
which image is tagged what and which one the container runs, so a test can
ask the only questions that matter: what was built, what was recreated,
in what order, and what is running at the end.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autodeploy  # noqa: E402
import github_checks  # noqa: E402

OLD = "a" * 40
NEW = "b" * 40
IMAGE = "immich-mcp-live-immich-mcp-live"


def _inspect(labels=True, port="3002"):
    lab = {"com.docker.compose.project": "immich-mcp-live",
           "com.docker.compose.service": "immich-mcp-live",
           "com.docker.compose.project.config_files": r"C:\live\docker-compose.yml",
           "com.docker.compose.project.working_dir": r"C:\live"} if labels else {}
    return [{"Image": "sha256:running", "Config": {"Image": IMAGE, "Labels": lab},
             "HostConfig": {"PortBindings": {"3002/tcp": [{"HostIp": "127.0.0.1",
                                                            "HostPort": port}]}}}]


class Machine:
    def __init__(self, verify_codes=(0,), dirty="", build_ok=True, up_answers=True):
        self.images = {IMAGE + ":latest": OLD, "sha256:running": OLD}
        self.running = OLD
        self.calls: list[list[str]] = []
        self.verify_codes = list(verify_codes)
        self.dirty = dirty
        self.build_ok = build_ok
        self.up_answers = up_answers
        self.inspect = _inspect()

    def done(self, args, code=0, out="", err=""):
        return subprocess.CompletedProcess(args, code, out, err)

    def run(self, args, cwd=None, timeout=None, env=None):
        args = [str(a) for a in args]
        self.calls.append(args)
        if args[0] == "git":
            what = args[3:]
            if what[:1] == ["status"]:
                return self.done(args, out=self.dirty)
            if what[:1] == ["rev-parse"]:
                return self.done(args, out=NEW + "\n")
            if what[:1] == ["tag"]:
                return self.done(args, out="v0.1.0\n" if "-l" in what else "")
            if what[:1] == ["diff"]:
                return self.done(args, out=" 3 files changed, 10 insertions(+)\n")
            if what[:1] == ["archive"]:
                return self.done(args, code=1, err="no such path")
            return self.done(args)
        if args[:2] == ["docker", "inspect"]:
            return self.done(args, out=json.dumps(self.inspect))
        if args[:2] == ["docker", "tag"]:
            self.images[args[3]] = self.images.get(args[2], "?")
            return self.done(args)
        if args[:2] == ["docker", "build"]:
            if not self.build_ok:
                return self.done(args, code=1, err="pip failed")
            sha = next(a.split("=", 1)[1] for a in args if a.startswith("BUILD_SHA="))
            self.images[args[args.index("-t") + 1]] = sha
            return self.done(args)
        if args[:2] == ["docker", "compose"]:
            self.running = self.images[IMAGE + ":latest"] if self.up_answers or \
                self.images[IMAGE + ":latest"] == OLD else "never"
            return self.done(args)
        if "tailscale" in args[0]:
            return self.done(args, code=127, err="not found")
        if args[0] == "schtasks":
            return self.done(args)
        if args[1].endswith("verify.py"):
            # A change of Google's page must not put the old build back.
            assert env["IMMICH_MCP_ASK_PHOTOS"] == "0"
            code = self.verify_codes.pop(0) if self.verify_codes else 0
            out = {0: "ok   healthz\nok   build\n", 1: "ok   healthz\nFAIL build: running x\n",
                   3: "did not run: no bearer token\n"}[code]
            return self.done(args, code=code, out=out)
        raise AssertionError("unexpected command %s" % args)


@pytest.fixture
def machine(monkeypatch, tmp_path):
    m = Machine()
    monkeypatch.setattr(autodeploy, "_run", m.run)
    monkeypatch.setattr(autodeploy, "DEPLOY_LOCK", tmp_path / "deploy.lock")
    monkeypatch.setattr(autodeploy, "LIMITS_FILE", tmp_path / "compose-limits.yml")
    monkeypatch.setattr(autodeploy, "DOOR_HOME", tmp_path / "door")
    monkeypatch.setattr(autodeploy, "live_build",
                        lambda svc: {} if m.running == "never" else {"sha": m.running})
    monkeypatch.setattr(autodeploy.time, "sleep", lambda s: None)
    monkeypatch.setattr(autodeploy, "READY_TIMEOUT", 0.05)
    monkeypatch.setattr(github_checks, "for_commit",
                        lambda sha: (github_checks.GREEN, "suite green on GitHub: run/1"))
    return m


def _deploy(tmp_path):
    (tmp_path / "ops").mkdir(exist_ok=True)
    return autodeploy.deploy(tmp_path, "test", log=lambda s: None)


def _index(calls, test):
    return next(i for i, c in enumerate(calls) if test(c))


def test_a_green_deploy_goes_in_order_and_touches_one_service(machine, tmp_path):
    code, out = _deploy(tmp_path)

    assert code == 0, out
    assert out["shipped"] and out["verified"] and out["live"] == NEW and out["gate"] == "green"
    assert machine.running == NEW
    calls = machine.calls
    tag = _index(calls, lambda c: c[:2] == ["docker", "tag"])
    build = _index(calls, lambda c: c[:2] == ["docker", "build"])
    up = _index(calls, lambda c: c[:2] == ["docker", "compose"])
    check = _index(calls, lambda c: c[1].endswith("verify.py"))
    assert tag < build < up < check
    assert calls[tag][2:] == ["sha256:running", IMAGE + ":previous"]
    assert "BUILD_SHA=" + NEW in calls[build] and IMAGE + ":latest" in calls[build]
    compose = calls[up]
    assert compose[-1] == "immich-mcp-live"
    assert {"up", "-d", "--no-deps", "--no-build"} <= set(compose)
    assert compose[compose.index("-p") + 1] == "immich-mcp-live"
    assert calls[check][-2:] == ["--expect-sha", NEW]
    everything = " ".join(" ".join(c) for c in calls)
    for never in ("immich-server", "immich_server", "postgres", " down", " rm "):
        assert never not in everything
    assert out["version"] == "v0.1.1"
    assert out["previous"]["sha"] == OLD
    assert "no phone" in out["opened"]


def test_the_main_port_is_the_address_when_two_are_published(machine):
    machine.inspect[0]["Config"]["Env"] = ["PORT=3002", "MCP_PRIVATE_PORT=3009"]
    machine.inspect[0]["HostConfig"]["PortBindings"] = {
        "3009/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4009"}],
        "3002/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4002"}]}
    assert autodeploy.service_of()["url"] == "http://127.0.0.1:4002"


def test_the_suite_is_read_before_anything_is_built(machine, tmp_path, monkeypatch):
    asked = []

    def checks(sha):
        asked.append((sha, len(machine.calls)))
        return github_checks.RED, "suite failure https://github.com/x/runs/9"

    monkeypatch.setattr(github_checks, "for_commit", checks)
    code, out = _deploy(tmp_path)

    assert code == 1 and not out["shipped"]
    assert asked and asked[0][0] == NEW
    assert not [c for c in machine.calls if c[:2] in (["docker", "build"], ["docker", "compose"])]
    assert "red" in out["summary"]


def test_a_suite_still_running_is_tried_again(machine, tmp_path, monkeypatch):
    monkeypatch.setattr(github_checks, "for_commit",
                        lambda sha: (github_checks.WAITING, "suite is in_progress"))
    code, out = _deploy(tmp_path)

    assert code == autodeploy.BUSY
    assert not [c for c in machine.calls if c[:2] == ["docker", "build"]]


def test_a_red_verify_rolls_back_to_previous(machine, tmp_path):
    machine.verify_codes = [1]
    code, out = _deploy(tmp_path)

    assert code == 1 and not out.get("shipped")
    assert out["summary"] == "verify failed" and out["failed"] == ["build: running x"]
    assert machine.running == OLD and out["live"] == OLD
    assert out["rolled_back_to"]["sha"] == OLD and out["rolled_back_to"]["ok"]
    back = [c for c in machine.calls if c[:2] == ["docker", "tag"]][-1]
    assert back[2:] == [IMAGE + ":previous", IMAGE + ":latest"]
    assert len([c for c in machine.calls if c[:2] == ["docker", "compose"]]) == 2


def test_a_build_that_never_answers_as_itself_rolls_back(machine, tmp_path):
    machine.up_answers = False
    code, out = _deploy(tmp_path)

    assert code == 1
    assert "never answered" in out["summary"]
    assert machine.running == OLD and out["rolled_back_to"]["ok"]


def test_a_build_that_fails_puts_the_old_name_back_and_recreates_nothing(machine, tmp_path):
    machine.build_ok = False
    code, out = _deploy(tmp_path)

    assert code == 1 and out["summary"] == "the image did not build"
    assert machine.images[IMAGE + ":latest"] == OLD
    assert not [c for c in machine.calls if c[:2] == ["docker", "compose"]]


def test_a_gate_that_could_not_run_leaves_it_live_and_unverified(machine, tmp_path):
    machine.verify_codes = [3]
    code, out = _deploy(tmp_path)

    assert code == autodeploy.BUSY
    assert out["shipped"] and out["live"] == NEW and out["verified"] is False
    assert out["gate"] == "busy" and "rolled_back_to" not in out
    assert machine.running == NEW
    # The next cycle finds it live and unverified, and verifies it then.
    machine.verify_codes = [0]
    code, out = _deploy(tmp_path)
    assert code == 0 and out["verified"] and out["summary"] == "live and verified"
    assert not [c for c in machine.calls[-10:] if c[:2] == ["docker", "build"]]


def test_already_live_and_verified_builds_nothing(machine, tmp_path):
    machine.running = NEW
    code, out = _deploy(tmp_path)

    assert code == 0 and out["summary"] == "already live"
    assert not [c for c in machine.calls if c[0] == "docker" and c[1] != "inspect"]


def test_a_held_deploy_lock_is_tried_again(machine, tmp_path):
    token = autodeploy.deploy_lock.try_take(autodeploy.DEPLOY_LOCK, "another deploy")
    assert token
    try:
        code, out = _deploy(tmp_path)
    finally:
        autodeploy.deploy_lock.release(autodeploy.DEPLOY_LOCK, token)

    assert code == autodeploy.BUSY and out["summary"] == "the deploy lock is held"
    assert machine.calls == []


def test_a_dirty_checkout_ships_nothing(machine, tmp_path):
    machine.dirty = " M server/immich_mcp.py\n"
    code, out = _deploy(tmp_path)

    assert code == 1 and "uncommitted" in out["summary"]
    assert not [c for c in machine.calls if c[0] == "docker"]


def test_a_container_compose_did_not_start_is_not_replaced(machine, tmp_path):
    machine.inspect = _inspect(labels=False)
    code, out = _deploy(tmp_path)

    assert code == 1 and "not started by docker compose" in out["summary"]
    assert not [c for c in machine.calls if c[:2] in (["docker", "build"], ["docker", "tag"])]


def test_the_service_is_read_off_the_container(machine):
    svc = autodeploy.service_of("immich_mcp_live")
    assert svc == {"container": "immich_mcp_live", "project": "immich-mcp-live",
                   "service": "immich-mcp-live", "files": [r"C:\live\docker-compose.yml"],
                   "workdir": r"C:\live", "image": IMAGE, "image_id": "sha256:running",
                   "url": "http://127.0.0.1:3002", "private": "", "door": "", "duet": ""}


def _compose_files(call: list[str]) -> list[str]:
    return [call[i + 1] for i, a in enumerate(call) if a == "-f"]


def test_the_service_is_recreated_under_cpu_and_memory_limits(machine, tmp_path):
    code, out = _deploy(tmp_path)

    assert code == 0, out
    up = next(c for c in machine.calls if c[:2] == ["docker", "compose"])
    files = _compose_files(up)
    assert files[0] == r"C:\live\docker-compose.yml"
    limits = Path(files[-1])
    assert limits == autodeploy.LIMITS_FILE
    said = limits.read_text(encoding="utf-8")
    assert '"immich-mcp-live":' in said
    assert 'cpus: "4"' in said and 'mem_limit: "4g"' in said and 'memswap_limit: "4g"' in said


def test_the_limits_file_compose_remembered_is_not_given_twice(machine, tmp_path):
    machine.inspect[0]["Config"]["Labels"]["com.docker.compose.project.config_files"] = (
        r"C:\live\docker-compose.yml,C:\old-checkout\ops\compose-limits.yml")
    code, out = _deploy(tmp_path)

    assert code == 0, out
    up = next(c for c in machine.calls if c[:2] == ["docker", "compose"])
    assert _compose_files(up) == [r"C:\live\docker-compose.yml", str(autodeploy.LIMITS_FILE)]


def test_a_roll_back_is_recreated_under_the_same_limits(machine, tmp_path):
    machine.verify_codes = [1]
    _deploy(tmp_path)

    ups = [c for c in machine.calls if c[:2] == ["docker", "compose"]]
    assert len(ups) == 2
    assert all(_compose_files(c)[-1] == str(autodeploy.LIMITS_FILE) for c in ups)


def test_the_last_line_is_one_json_object(machine, tmp_path, capsys, monkeypatch):
    (tmp_path / "ops").mkdir(exist_ok=True)
    code = autodeploy.main(["--repo", str(tmp_path), "--who", "sdlcd", "--skip-suite"])
    last = capsys.readouterr().out.strip().splitlines()[-1]
    said = json.loads(last)
    assert code == 0 and said["live"] == NEW and said["verify"] == "2/2"
    assert json.loads((tmp_path / "ops" / "deployed.json").read_text(encoding="utf-8"))["deploy"]["live"] == NEW


def test_a_dead_holders_lock_is_taken_over(tmp_path):
    lock = tmp_path / "deploy.lock"
    lock.write_text(json.dumps({"who": "gone", "pid": 2 ** 22 + 7, "since": 0, "token": "t"}),
                    encoding="utf-8")
    token = autodeploy.deploy_lock.try_take(lock, "me")
    assert token and autodeploy.deploy_lock.holder(lock)["who"] == "me"
    autodeploy.deploy_lock.release(lock, "not mine")
    assert lock.exists()
    autodeploy.deploy_lock.release(lock, token)
    assert not lock.exists()


def test_no_aisdlc_code_is_vendored_here():
    """This repository is public; aisdlc is not."""
    ops = Path(__file__).resolve().parent
    assert not list(ops.glob("aisdlc_*.py"))
    for f in ops.glob("*.py"):
        if f.name != Path(__file__).name:
            assert "AISDLC_SUITE_LOCK" not in f.read_text(encoding="utf-8"), f.name


# --------------------------------------------------------- the folders it is given

@pytest.fixture
def pc(tmp_path, monkeypatch):
    videos, icloud = tmp_path / "Vid$eos", tmp_path / "iCloud Photos"
    videos.mkdir()
    monkeypatch.setattr(autodeploy, "MOUNTS", {"FILE_ROOTS": (str(videos), "/videos"),
                                               "ICLOUD_DIR": (str(icloud), "/icloud")})
    return videos, icloud


def test_the_folders_are_mounted_read_and_write(machine, tmp_path, pc):
    videos, icloud = pc
    icloud.mkdir()
    code, out = autodeploy.deploy(tmp_path, "test", log=lambda s: None)
    assert code == 0, out
    said = autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    for setting, source, inside in (("FILE_ROOTS", str(videos).replace("$", "$$"), "/videos"),
                                    ("ICLOUD_DIR", str(icloud), "/icloud")):
        assert "%s: %s" % (setting, json.dumps(source + "=" + inside)) in said
        assert "source: %s\n        target: %s" % (json.dumps(source), json.dumps(inside)) in said
    assert "read_only" not in said
    assert out["folders"] == {str(videos): "mounted", str(icloud): "mounted"}


def test_a_folder_that_is_not_here_is_not_mounted_and_the_deploy_says_so(machine, tmp_path, pc):
    videos, icloud = pc
    code, out = autodeploy.deploy(tmp_path, "test", log=lambda s: None)
    assert code == 0, out
    assert "ICLOUD_DIR" not in autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    assert "not mounted" in out["folders"][str(icloud)]
    videos.rmdir()
    autodeploy.write_limits("x")
    assert "volumes" not in autodeploy.LIMITS_FILE.read_text(encoding="utf-8")


def test_a_mount_docker_refuses_does_not_stop_the_way_back(machine, tmp_path, monkeypatch, pc):
    run = machine.run

    def refuses_the_mount(args, **kw):
        if [str(a) for a in args[:2]] == ["docker", "compose"] \
                and "volumes" in autodeploy.LIMITS_FILE.read_text(encoding="utf-8"):
            machine.calls.append([str(a) for a in args])
            return machine.done(args, code=1, err="mount denied")
        return run(args, **kw)

    monkeypatch.setattr(autodeploy, "_run", refuses_the_mount)
    code, out = autodeploy.deploy(tmp_path, "test", log=lambda s: None)
    assert code == 1 and "did not start" in out["summary"]
    assert machine.running == OLD and out["live"] == OLD


# --------------------------------------------------------------- the photos door

def test_the_photos_door_is_restarted_and_its_key_reaches_the_container_only(machine, tmp_path):
    (tmp_path / "door").mkdir()
    (tmp_path / "door" / "token").write_text("door-secret\n", encoding="ascii")
    code, out = _deploy(tmp_path)
    assert code == 0, out
    said = autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    assert 'PHOTOS_DOOR_TOKEN: "door-secret"' in said
    assert 'PHOTOS_DOOR_URL: "http://host.docker.internal:3105"' in said
    assert "door-secret" not in json.dumps(out)
    assert out["photos_door"] == "restarted"
    assert [c[1] for c in machine.calls if c[0] == "schtasks"] == ["/End", "/Run"]


def test_a_door_installed_after_the_deploy_reaches_the_build_that_is_live(machine, tmp_path):
    machine.running = machine.images[IMAGE + ":latest"] = NEW
    (tmp_path / "door").mkdir()
    (tmp_path / "door" / "token").write_text("door-secret", encoding="ascii")

    code, out = _deploy(tmp_path)

    assert code == 0 and out["live"] == NEW and out["verified"], out
    assert 'PHOTOS_DOOR_TOKEN: "door-secret"' in autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    assert not [c for c in machine.calls if c[:2] == ["docker", "build"]]

    machine.inspect[0]["Config"]["Env"] = ["PHOTOS_DOOR_TOKEN=door-secret"]
    machine.calls.clear()
    code, out = _deploy(tmp_path)
    assert code == 0 and out["summary"] == "already live"
    assert not [c for c in machine.calls if c[:2] == ["docker", "compose"]]


def test_without_a_photos_door_the_deploy_goes_on(machine, tmp_path):
    code, out = _deploy(tmp_path)
    assert code == 0 and out["photos_door"] == "not installed"
    assert "PHOTOS_DOOR" not in autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    assert not [c for c in machine.calls if c[0] == "schtasks"]


# ------------------------------------------------------------ the upload addresses

def _served(*mounts):
    """`tailscale serve status --json` with (host:port, mount, proxy, funnel)."""
    said = {"TCP": {}, "Web": {}, "AllowFunnel": {}}
    for host, mount, proxy, funnel in mounts:
        said["TCP"][host.rpartition(":")[2]] = {"HTTPS": True}
        said["Web"].setdefault(host, {"Handlers": {}})["Handlers"][mount] = {"Proxy": proxy}
        if funnel:
            said["AllowFunnel"][host] = True
    return said


MAIN_MOUNT = ("pc.ts.net:443", "/secret-path", "http://127.0.0.1:3002", True)
PRIVATE_MOUNT = ("pc.ts.net:8453", "/immich/mcp", "http://127.0.0.1:3103/mcp", False)
SVC = {"url": "http://127.0.0.1:3002", "private": "127.0.0.1:3103"}


def _with_tailscale(machine, monkeypatch, status):
    run = machine.run

    def answer(args, **kw):
        if str(args[0]).endswith(("tailscale", "tailscale.exe")):
            machine.calls.append([str(a) for a in args])
            if status is None:
                return machine.done(args, code=127, err="not found")
            return machine.done(args, out=json.dumps(status))
        return run(args, **kw)

    monkeypatch.setattr(autodeploy, "_run", answer)


@pytest.mark.parametrize("mounts, want", [
    ([MAIN_MOUNT, PRIVATE_MOUNT], {"UPLOAD_URL": "https://pc.ts.net/secret-path/upload",
                                   "UPLOAD_PRIVATE_URL": "https://pc.ts.net:8453/immich/mcp/upload"}),
    ([("pc.ts.net:443", "/", "http://localhost:3002/mcp", True)],
     {"UPLOAD_URL": "https://pc.ts.net/upload"}),
    # the public route wins, whichever comes first
    ([("pc.ts.net:8443", "/tailnet", "http://127.0.0.1:3002", False), MAIN_MOUNT],
     {"UPLOAD_URL": "https://pc.ts.net/secret-path/upload"}),
    # the private listener on a public route is not handed out
    ([PRIVATE_MOUNT[:3] + (True,)], {}),
    ([("pc.ts.net:443", "/other", "http://127.0.0.1:9999", True),
      ("pc.ts.net:443", "/deep", "http://127.0.0.1:3002/healthz", True)], {}),
    ([], {}),
])
def test_the_addresses_are_read_off_tailscale(machine, monkeypatch, mounts, want):
    _with_tailscale(machine, monkeypatch, _served(*mounts))
    assert autodeploy.upload_urls(SVC) == want


def test_a_foreground_funnel_counts_and_no_tailscale_is_no_address(machine, monkeypatch):
    _with_tailscale(machine, monkeypatch, {"Foreground": {"1": _served(MAIN_MOUNT)}})
    assert autodeploy.upload_urls(SVC) == {"UPLOAD_URL": "https://pc.ts.net/secret-path/upload"}
    _with_tailscale(machine, monkeypatch, None)
    assert autodeploy.upload_urls(SVC) == {}
    assert autodeploy.upload_urls({"url": "", "private": ""}) == {}


def test_the_deploy_sets_the_address_and_never_says_it(machine, tmp_path, monkeypatch):
    _with_tailscale(machine, monkeypatch, _served(MAIN_MOUNT))
    logged = []
    code, out = autodeploy.deploy(tmp_path, "test", log=logged.append)
    assert code == 0, out
    assert ('UPLOAD_URL: "https://pc.ts.net/secret-path/upload"'
            in autodeploy.LIMITS_FILE.read_text(encoding="utf-8"))
    assert out["upload"]["UPLOAD_URL"] == "found"
    assert "no Tailscale route" in out["upload"]["UPLOAD_PRIVATE_URL"]
    assert "secret-path" not in json.dumps(out) + "".join(logged)
    record = tmp_path / "ops" / "deployed.json"
    assert not record.exists() or "secret-path" not in record.read_text(encoding="utf-8")


def test_duets_key_is_passed_by_name_and_reaches_a_build_that_is_live(machine, tmp_path):
    machine.running = machine.images[IMAGE + ":latest"] = NEW
    (tmp_path / ".env").write_text("MCP_DUET_TOKEN=duet-secret\n", encoding="utf-8")
    labels = machine.inspect[0]["Config"]["Labels"]
    labels["com.docker.compose.project.working_dir"] = str(tmp_path)

    code, out = _deploy(tmp_path)

    assert code == 0 and out["verified"], out
    said = autodeploy.LIMITS_FILE.read_text(encoding="utf-8")
    assert 'MCP_DUET_TOKEN: "${MCP_DUET_TOKEN:-}"' in said
    assert "duet-secret" not in said + json.dumps(out)

    machine.inspect[0]["Config"]["Env"] = ["MCP_DUET_TOKEN=duet-secret"]
    machine.calls.clear()
    code, out = _deploy(tmp_path)
    assert code == 0 and out["summary"] == "already live"
