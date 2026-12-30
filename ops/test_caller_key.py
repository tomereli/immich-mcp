# -*- coding: utf-8 -*-
"""ops/caller_key.py: one caller's key in, one out, and everything back when
the server does not come up green."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import autodeploy  # noqa: E402
import caller_key  # noqa: E402
import deploy_lock  # noqa: E402

SHA = "a" * 40
HEX = hashlib.sha256(b"a token only the caller has").hexdigest()
OTHER = "b" * 64
ENV = b"IMMICH_API_KEY=api-secret\r\n# a note\r\nMCP_BEARER_TOKEN=main-secret\r\n"


class Machine:
    """docker, and a server that runs whatever the .env said at the last `up`."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.files = [str(folder / "docker-compose.yml"), r"C:\old\ops\compose-limits.yml"]
        self.env = {"PORT": "3002"}
        self.ports = {"3002/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3002"}]}
        self.ups: list[list[str]] = []
        self.up_codes: list[int] = []
        self.verify_codes: list[int] = []

    def inspect(self) -> dict:
        return {"Image": "sha256:x", "HostConfig": {"PortBindings": self.ports}, "Config": {
            "Image": "live", "Env": ["%s=%s" % e for e in self.env.items()], "Labels": {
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
                self.env.pop("MCP_CALLER_TOKENS", None)
                self.ports.pop("3103/tcp", None)
                if any(f.endswith(caller_key.COMPOSE_FILE) for f in files):
                    said = (self.folder / ".env").read_text(encoding="utf-8")
                    self.env["MCP_PRIVATE_PORT"] = "3103"
                    self.env["MCP_CALLER_TOKENS"] = re.search(
                        r"^MCP_CALLER_TOKENS=(.*)$", said, re.M).group(1).strip()
                    self.ports["3103/tcp"] = [{"HostIp": "127.0.0.1", "HostPort": "3103"}]
            return done(code)
        if "tailscale" in args[0]:
            return done(127)
        assert args[1].endswith("verify.py") and args[-1] == SHA
        code = self.verify_codes.pop(0) if self.verify_codes else 0
        return done(code, {0: "ok   healthz\n", 1: "FAIL private port: x got HTTP 401, not 200\n",
                           3: "did not run: the private port is not published here\n"}[code])


@pytest.fixture
def machine(monkeypatch, tmp_path):
    m = Machine(tmp_path)
    (tmp_path / ".env").write_bytes(ENV)
    monkeypatch.setattr(autodeploy, "_run", m.run)
    monkeypatch.setattr(autodeploy, "DEPLOY_LOCK", tmp_path / "deploy.lock")
    monkeypatch.setattr(autodeploy, "LIMITS_FILE", tmp_path / "compose-limits.yml")
    monkeypatch.setattr(autodeploy, "live_build", lambda svc: {"sha": SHA})
    monkeypatch.setattr(caller_key, "port_is_free", lambda port: True)
    return m


def _env(m) -> bytes:
    return (m.folder / ".env").read_bytes()


def _callers(m) -> dict:
    return caller_key.read_callers(_env(m).decode())


def test_a_key_goes_in_as_its_hash_and_the_server_comes_back_with_it(machine, capsys):
    assert caller_key.main(["add", "agent", "--sha256", HEX]) == 0

    assert _env(machine).startswith(ENV)
    callers = _callers(machine)
    assert callers["agent"] == "sha256:" + HEX
    assert set(callers) == {"agent", "verify"} and len(callers["verify"]) == 64
    assert machine.env["MCP_CALLER_TOKENS"].count("=") == 2
    files = [Path(f).name for f in machine.ups[0]]
    assert files == ["docker-compose.yml", "compose-callers.yml", "compose-limits.yml"]
    said = capsys.readouterr().out
    assert "Callers now: agent." in said and "1/1" in said
    for secret in ("api-secret", "main-secret", callers["verify"]):
        assert secret not in said


def test_the_private_port_is_published_on_loopback_only(machine):
    caller_key.main(["add", "agent", "--sha256", HEX])
    said = (machine.folder / caller_key.COMPOSE_FILE).read_text(encoding="utf-8")
    assert '- "127.0.0.1:3103:3103"' in said
    assert "MCP_CALLER_TOKENS: ${MCP_CALLER_TOKENS:-}" in said
    assert HEX not in said


def test_the_next_deploy_keeps_the_private_port(machine):
    caller_key.main(["add", "agent", "--sha256", HEX])
    autodeploy.compose_up(autodeploy.service_of())
    assert [Path(f).name for f in machine.ups[-1]] == [
        "docker-compose.yml", "compose-callers.yml", "compose-limits.yml"]


def test_a_second_caller_and_then_one_gone_leaves_the_other(machine):
    caller_key.main(["add", "agent", "--sha256", HEX])
    kept = _callers(machine)["verify"]
    assert caller_key.main(["add", "other", "--sha256", OTHER]) == 0
    assert caller_key.main(["revoke", "agent"]) == 0
    assert _callers(machine) == {"verify": kept, "other": "sha256:" + OTHER}


def test_the_last_one_gone_closes_the_private_port(machine):
    caller_key.main(["add", "agent", "--sha256", HEX])
    assert caller_key.main(["revoke", "agent"]) == 0
    assert _env(machine) == ENV
    assert "3103/tcp" not in machine.ports and "MCP_CALLER_TOKENS" not in machine.env
    assert [Path(f).name for f in machine.ups[-1]] == ["docker-compose.yml", "compose-limits.yml"]


@pytest.mark.parametrize("up, verify, why", [
    ([1], [], "docker compose exited 1"),
    ([], [1], "verify: private port: x got HTTP 401, not 200"),
    ([], [3], "verify: did not run"),
])
def test_what_does_not_come_up_green_is_put_back(machine, capsys, up, verify, why):
    machine.up_codes, machine.verify_codes = up, verify
    assert caller_key.main(["add", "agent", "--sha256", HEX]) == 1
    said = capsys.readouterr().out
    assert why in said and "The old settings are back and running" in said
    assert _env(machine) == ENV
    assert "3103/tcp" not in machine.ports
    assert len(machine.ups) == 2
    assert not (machine.folder / caller_key.COMPOSE_FILE).exists()


@pytest.mark.parametrize("breaks", ["verify", "wait_for"])
@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("x", 1), KeyboardInterrupt()])
def test_an_interrupted_change_brings_the_old_container_back(machine, monkeypatch, breaks, error):
    real, calls = getattr(autodeploy, breaks), []

    def once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(autodeploy, breaks, once)
    with pytest.raises(type(error)):
        caller_key.main(["add", "agent", "--sha256", HEX])
    assert _env(machine) == ENV
    assert len(machine.ups) == 2
    assert "3103/tcp" not in machine.ports and "MCP_CALLER_TOKENS" not in machine.env


def test_a_hash_in_capitals_is_the_same_key(machine):
    assert caller_key.main(["add", "agent", "--sha256", HEX.upper()]) == 0
    assert _callers(machine)["agent"] == "sha256:" + HEX


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_env_stays_as_private_as_it_was(machine):
    (machine.folder / ".env").chmod(0o600)
    caller_key.main(["add", "agent", "--sha256", HEX])
    assert (machine.folder / ".env").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("args", [
    ["add", "agent", "--sha256", HEX[:-1]],
    ["add", "Agent", "--sha256", HEX],
    ["add", "a=b,c", "--sha256", HEX],
    ["add", "verify", "--sha256", HEX],
    ["revoke", "agent"],
    ["revoke", "verify"],
])
def test_what_it_refuses_changes_nothing(machine, args):
    assert caller_key.main(args) == 1
    assert _env(machine) == ENV and machine.ups == []


def test_a_name_or_a_key_that_is_there_is_not_replaced(machine):
    caller_key.main(["add", "agent", "--sha256", HEX])
    before = _env(machine)
    assert caller_key.main(["add", "agent", "--sha256", OTHER]) == 1
    assert caller_key.main(["add", "other", "--sha256", HEX]) == 1
    assert _env(machine) == before and len(machine.ups) == 1


def test_a_port_someone_else_has_is_left_alone(machine, monkeypatch, capsys):
    monkeypatch.setattr(caller_key, "port_is_free", lambda port: False)
    assert caller_key.main(["add", "agent", "--sha256", HEX]) == 1
    assert "taken" in capsys.readouterr().out and machine.ups == []


def test_it_waits_for_no_deploy(machine, capsys):
    token = deploy_lock.try_take(autodeploy.DEPLOY_LOCK, "a deploy")
    try:
        assert caller_key.main(["add", "agent", "--sha256", HEX]) == 1
    finally:
        deploy_lock.release(autodeploy.DEPLOY_LOCK, token)
    assert "a deploy is running" in capsys.readouterr().out and machine.ups == []


def test_status_names_callers_and_prints_no_token(machine, capsys):
    caller_key.main(["add", "agent", "--sha256", HEX])
    capsys.readouterr()
    assert caller_key.main(["status"]) == 0
    said = capsys.readouterr().out
    assert "running server: verify, agent" in said and "127.0.0.1:3103" in said
    for secret in (HEX, "main-secret", _callers(machine)["verify"]):
        assert secret not in said


@pytest.mark.parametrize("text", [
    "MCP_CALLER_TOKENS=a=1\nMCP_CALLER_TOKENS=b=2\n", "MCP_CALLER_TOKENS=nameless\n",
    "MCP_CALLER_TOKENS='a=1\n", "MCP_CALLER_TOKENS=a=1 # note\n", "MCP_CALLER_TOKENS=a=${X}\n"])
def test_a_setting_it_cannot_read_whole_is_refused(text):
    with pytest.raises(caller_key.Refused):
        caller_key.read_callers(text)


def test_the_line_is_replaced_and_the_rest_is_as_it_was():
    text = "A=1\nMCP_CALLER_TOKENS=\"x=1\"\nMCP_CALLER_TOKENS_NOTE=2\nB=3"
    assert caller_key.read_callers(text) == {"x": "1"}
    assert caller_key.with_callers(text, {"y": "2"}) == (
        "A=1\nMCP_CALLER_TOKENS_NOTE=2\nB=3\nMCP_CALLER_TOKENS=y=2\n")


def test_the_serve_line_leads_to_the_private_port_and_is_never_a_funnel():
    line = json.loads((Path(__file__).parent / "publish.json").read_text(encoding="utf-8"))
    assert set(line) == {"serve"}
    assert line["serve"]["target"] == "http://127.0.0.1:%d/mcp" % caller_key.PRIVATE_PORT


# ------------------------------------------------------------------ duet's file

def _funnel(monkeypatch, public=True, proxy="http://127.0.0.1:3002"):
    said = {"TCP": {"443": {"HTTPS": True}}, "AllowFunnel": {"pc.example:443": public},
            "Web": {"pc.example:443": {"Handlers": {"/immichmcp": {"Proxy": proxy}}}}}
    monkeypatch.setattr(autodeploy, "_tailscale", lambda what: said if what == "serve" else {})


@pytest.mark.parametrize("proxy, url", [
    ("http://127.0.0.1:3002", "https://pc.example/immichmcp/mcp"),
    ("http://127.0.0.1:3002/mcp", "https://pc.example/immichmcp"),
])
def test_duets_url_goes_to_a_new_file_and_its_key_to_the_env(machine, tmp_path, monkeypatch,
                                                            capsys, proxy, url):
    _funnel(monkeypatch, proxy=proxy)
    monkeypatch.setattr(autodeploy, "REPO_ROOT", tmp_path / "repo")
    assert caller_key.main(["duet-file", str(tmp_path / "duet.txt")]) == 0

    key = autodeploy.duet_key(_env(machine).decode())
    assert len(key) >= 32 and _env(machine).startswith(ENV)
    assert (tmp_path / "duet.txt").read_text(encoding="utf-8") == "%s?token=%s\n" % (url, key)
    assert key not in capsys.readouterr().out and machine.ups == []

    assert caller_key.main(["duet-file", str(tmp_path / "again.txt")]) == 0
    assert autodeploy.duet_key(_env(machine).decode()) == key


@pytest.mark.parametrize("why", ["inside the repository", "exists", "not public"])
def test_a_duet_file_that_cannot_be_written_changes_nothing(machine, tmp_path, monkeypatch, why):
    _funnel(monkeypatch, public=why != "not public")
    monkeypatch.setattr(autodeploy, "REPO_ROOT", tmp_path / "repo")
    to = tmp_path / ("repo/duet.txt" if why == "inside the repository" else "duet.txt")
    if why == "exists":
        to.write_text("mine", encoding="utf-8")
    assert caller_key.main(["duet-file", str(to)]) == 1
    assert _env(machine) == ENV


def test_duet_is_not_a_caller_to_add(machine):
    assert caller_key.main(["add", "duet", "--sha256", HEX]) == 1
    assert _env(machine) == ENV
