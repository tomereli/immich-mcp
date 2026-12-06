# -*- coding: utf-8 -*-
"""ops/verify.py against a pretend running server."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tree_tools  # noqa: E402
import verify  # noqa: E402

SHA = "c" * 40
TOKEN = "right-token"


class FakeServer:
    def __init__(self, build=SHA, mode="read", tools=None, read_text=None, read_error=False,
                 accept_any_token=False, sse=False):
        self.build, self.mode, self.sse = build, mode, sse
        self.tools = tree_tools.expected(mode) if tools is None else tools
        self.read_text = read_text if read_text is not None else json.dumps(
            {"count": 1, "albums": [{"name": "Birthday"}]})
        self.read_error = read_error
        self.accept_any_token = accept_any_token
        self.calls: list[str] = []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        if url.endswith("/healthz"):
            return 200, json.dumps({"ok": True, "build": self.build, "mode": self.mode}).encode(), \
                "application/json"
        auth = (headers or {}).get("Authorization", "")
        if auth != "Bearer " + TOKEN and not (self.accept_any_token and auth):
            return 401, b'{"error":"unauthorized"}', "application/json"
        message = json.loads(body)
        self.calls.append(message["method"])
        if message["method"] == "initialize":
            result = {"protocolVersion": verify.PROTOCOL}
        elif message["method"] == "tools/list":
            result = {"tools": [{"name": n} for n in sorted(self.tools)]}
        elif message["method"] == "tools/call":
            assert message["params"]["name"] == "immich_list_albums"
            result = {"content": [{"type": "text", "text": self.read_text}],
                      "isError": self.read_error}
        else:
            raise AssertionError(message)
        answer = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if self.sse:
            return 200, ("event: message\ndata: %s\n\n" % answer).encode(), "text/event-stream"
        return 200, answer.encode(), "application/json"


def _run(fake):
    lines = []
    code = verify.run(verify.Server("http://127.0.0.1:3002", TOKEN, http=fake), SHA, lines.append)
    return code, lines


def test_the_expected_build_is_green():
    fake = FakeServer()
    code, lines = _run(fake)
    assert code == 0, lines
    assert [l.split()[1] for l in lines if l.startswith("ok ")] == \
        ["healthz", "build", "tools/list", "read", "wrong"]
    assert fake.calls == ["initialize", "tools/list", "tools/call"]


def test_full_mode_needs_every_write_tool_too():
    code, lines = _run(FakeServer(mode="full", tools=tree_tools.expected("read")))
    assert code == 1
    assert any(l.startswith("FAIL tools/list") and "immich_upload_image" in l for l in lines)


def test_another_build_is_red():
    code, lines = _run(FakeServer(build="d" * 40))
    assert code == 1 and any(l.startswith("FAIL build: running dddddddddddd") for l in lines)


def test_a_build_that_names_no_sha_is_red():
    code, lines = _run(FakeServer(build=""))
    assert code == 1 and "FAIL build: healthz names no build" in lines


def test_a_missing_tool_is_red():
    tools = tree_tools.expected("read") - {"immich_get_video_clip"}
    code, lines = _run(FakeServer(tools=tools))
    assert code == 1
    assert any(l.startswith("FAIL tools/list") and "immich_get_video_clip" in l for l in lines)


def test_a_library_that_does_not_answer_is_red():
    code, lines = _run(FakeServer(read_text="Immich is not responding", read_error=False))
    assert code == 1 and any(l.startswith("FAIL read") for l in lines)
    code, lines = _run(FakeServer(read_error=True))
    assert code == 1 and any(l.startswith("FAIL read: the call came back as an error") for l in lines)


def test_a_server_that_takes_any_token_is_red():
    code, lines = _run(FakeServer(accept_any_token=True))
    assert code == 1
    assert any(l.startswith("FAIL wrong token") and "a wrong token got HTTP 200" in l for l in lines)


def test_an_answer_as_an_event_stream_reads_the_same():
    code, lines = _run(FakeServer(sse=True))
    assert code == 0, lines


def test_the_token_is_never_printed():
    _, lines = _run(FakeServer(accept_any_token=True))
    assert TOKEN not in "\n".join(lines)


def test_where_and_how_reads_the_container():
    info = {"Config": {"Env": ["PORT=3002", "MCP_BEARER_TOKEN=from-container"]},
            "HostConfig": {"PortBindings": {"3002/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3002"}]}}}
    assert verify.where_and_how({}, inspect=lambda c: info) == \
        ("http://127.0.0.1:3002", "from-container")
    assert verify.where_and_how({"IMMICH_MCP_URL": "http://h:1/", "IMMICH_MCP_BEARER_TOKEN": "t"},
                                inspect=lambda c: pytest.fail("asked docker")) == ("http://h:1", "t")


def test_no_token_means_the_gate_did_not_run(monkeypatch, capsys):
    def nothing(container):
        raise verify.CannotRun("docker does not know a container called %s" % container)

    monkeypatch.setattr(verify, "_docker_inspect", nothing)
    monkeypatch.delenv("IMMICH_MCP_URL", raising=False)
    monkeypatch.delenv("IMMICH_MCP_BEARER_TOKEN", raising=False)
    assert verify.main(["--expect-sha", SHA]) == verify.BUSY
    assert capsys.readouterr().out.startswith("did not run: docker does not know")


def test_a_container_with_no_token_means_the_gate_did_not_run():
    info = {"Config": {"Env": []},
            "HostConfig": {"PortBindings": {"3002/tcp": [{"HostPort": "3002"}]}}}
    with pytest.raises(verify.CannotRun):
        verify.where_and_how({}, inspect=lambda c: info)
