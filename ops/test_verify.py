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
                 accept_any_token=False, sse=False, photos=""):
        self.build, self.mode, self.sse, self.photos = build, mode, sse, photos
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
        elif message["method"] == "tools/call" and message["params"]["name"] == "photos_find":
            assert message["params"]["arguments"] == {"source": "google", "max": 1,
                                                      "query": verify.PHOTOS_QUERY}
            result = {"content": [{"type": "text", "text": self.photos}]}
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


HIT = {"n": 1, "id": "x", "taken_at": "2026-12-18T19:30:00+02:00", "type": "photo"}


def test_a_known_search_in_google_photos_must_find_something_with_a_time():
    code, lines = _run(FakeServer(mode="full", photos=json.dumps({"hits": [HIT], "more": True})))
    assert code == 0 and "ok   google photos" in lines, lines
    for broken in (json.dumps({"hits": [], "more": False}), json.dumps({"hits": [{**HIT, "taken_at": None}]}),
                   "Google Photos' page has changed: there are results, and this server can no longer "
                   "read them.", "The photos door is not running on the PC."):
        code, lines = _run(FakeServer(mode="full", photos=broken))
        assert code == 1 and any(l.startswith("FAIL google photos: ") for l in lines), broken


NOT_SET_UP = "The photos door is not set up on the PC: see the README."


@pytest.mark.parametrize("said, line", [
    (json.dumps({"signed_in": False, "error": verify.SIGNED_OUT}), verify.SIGNED_OUT),
    (NOT_SET_UP, NOT_SET_UP)])
def test_what_only_a_person_can_do_is_said_and_is_not_red(said, line):
    code, lines = _run(FakeServer(mode="full", photos=said))
    assert code == 0
    assert "google photos not asked: " + line in lines


def test_a_deploy_does_not_ask_google(monkeypatch):
    """Google's page changing is no reason to put the build before this one back."""
    monkeypatch.setenv("IMMICH_MCP_ASK_PHOTOS", "0")
    code, lines = _run(FakeServer(mode="full", photos="broken"))
    assert code == 0 and not any("google photos" in l and l.startswith("FAIL") for l in lines)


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


CALLER = "caller-secret-token"
MAIN, PRIVATE = "http://127.0.0.1:3002", "http://127.0.0.1:3009"


class FakePrivate:
    """The private listener: caller tokens in, no album delete."""

    def __init__(self, takes=("Bearer " + CALLER,), delete=None):
        self.takes = takes
        self.delete = delete or {"isError": True, "content": [
            {"type": "text", "text": "Unknown tool: immich_delete_album"}]}
        self.called: list[dict] = []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        assert url == PRIVATE + "/mcp"
        if (headers or {}).get("Authorization") not in self.takes:
            return 401, b'{"error":"unauthorized"}', "application/json"
        message = json.loads(body)
        result = {"tools": []}
        if message["method"] == "tools/call":
            self.called.append(message["params"])
            result = self.delete
        return 200, json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                "result": result}).encode(), "application/json"


def _run_with_caller(main=None, private=None, private_url=PRIVATE, callers=None):
    main, private = main or FakeServer(), private or FakePrivate()

    def http(method, url, *rest):
        return (private if url.startswith(PRIVATE) else main)(method, url, *rest)

    lines = []
    code = verify.run(verify.Server(MAIN, TOKEN, http=http), SHA,
                      lines.append, callers=callers or {"agent": CALLER}, private_url=private_url)
    assert CALLER not in "\n".join(lines) and TOKEN not in "\n".join(lines)
    return code, lines


def test_a_caller_token_that_opens_the_private_port_only_is_green():
    private = FakePrivate()
    code, lines = _run_with_caller(private=private)
    assert code == 0, lines
    for name in ("caller token", "private port", "private main token", "private album"):
        assert "ok   " + name in lines
    # Even a server that has the tool is asked to delete nothing.
    assert private.called == [{"name": "immich_delete_album", "arguments": {"album_id": ""}}]


DIGEST = "sha256:" + "c" * 64


def test_a_caller_known_by_its_hash_is_not_asked_with_and_the_hash_opens_nothing():
    code, lines = _run_with_caller(callers={"agent": CALLER, "far": DIGEST})
    assert code == 0, lines
    assert "ok   private port" in lines and "ok   private digest" in lines
    code, lines = _run_with_caller(callers={"far": DIGEST})
    assert code == 0, lines
    assert "ok   private main token" in lines and "ok   private port" not in lines


def test_a_hash_that_opens_the_private_port_is_red():
    code, lines = _run_with_caller(
        private=FakePrivate(takes=("Bearer " + CALLER, "Bearer " + DIGEST)),
        callers={"agent": CALLER, "far": DIGEST})
    assert code == 1
    assert "FAIL private digest: far got HTTP 200, not 401" in lines


def test_a_private_port_that_refuses_a_caller_token_is_red():
    code, lines = _run_with_caller(private=FakePrivate(takes=()))
    assert code == 1
    assert "FAIL private port: agent got HTTP 401, not 200" in lines


def test_a_private_port_that_takes_the_main_token_is_red():
    code, lines = _run_with_caller(
        private=FakePrivate(takes=("Bearer " + CALLER, "Bearer " + TOKEN)))
    assert code == 1
    assert "FAIL private main token: the main token got HTTP 200, not 401" in lines


@pytest.mark.parametrize("delete", [
    {"isError": False, "content": [{"type": "text", "text": '{"deleted_album_id": ""}'}]},
    {"isError": True, "content": [{"type": "text", "text": "'' is not an album id."}]},
])
def test_a_private_port_that_has_a_main_port_tool_is_red(delete):
    code, lines = _run_with_caller(private=FakePrivate(delete=delete))
    assert code == 1
    assert any(l.startswith("FAIL private album: agent") for l in lines)


def test_a_private_port_not_published_here_is_not_verified():
    code, lines = _run_with_caller(private_url="")
    assert code == verify.BUSY
    assert lines[-1].startswith("did not run: ") and "private port" in lines[-1]
    code, _ = _run_with_caller(FakeServer(build="d" * 40), private_url="")
    assert code == 1


def test_the_private_port_is_read_off_the_container():
    info = _two_ports("PORT=3002", "MCP_PRIVATE_PORT=3009")
    assert verify.private_url({}, inspect=lambda c: info) == "http://127.0.0.1:4009"
    assert verify.private_url({}, inspect=lambda c: _two_ports("PORT=3002")) == ""
    binding = info["HostConfig"]["PortBindings"]["3009/tcp"][0]
    for host, reached in (("0.0.0.0", "127.0.0.1"), ("", "127.0.0.1"), ("100.64.0.7", "100.64.0.7")):
        binding["HostIp"] = host
        assert verify.private_url({}, inspect=lambda c: info) == "http://%s:4009" % reached
    del info["HostConfig"]["PortBindings"]["3009/tcp"]
    assert verify.private_url({}, inspect=lambda c: info) == ""
    assert verify.private_url({"IMMICH_MCP_PRIVATE_URL": "http://h:2/"},
                              inspect=lambda c: pytest.fail("asked docker")) == "http://h:2"


def test_a_main_port_that_takes_a_caller_token_is_red():
    code, lines = _run_with_caller(FakeServer(accept_any_token=True))
    assert code == 1
    assert any(l.startswith("FAIL caller token: agent got HTTP 200") for l in lines)


def test_a_caller_token_that_cannot_be_sent_is_red_and_not_printed():
    fake = FakeServer()

    def http(method, url, body=None, headers=None, timeout=None):
        if (headers or {}).get("Authorization") == "Bearer " + CALLER:
            raise ValueError("Invalid header value 'Bearer %s'" % CALLER)
        return fake(method, url, body, headers, timeout)

    code, lines = _run_with_caller(http, http)
    assert code == 1
    for name in ("caller token", "private port", "private album"):
        assert any(l.startswith("FAIL %s: agent" % name) for l in lines)


def _two_ports(*env):
    return {"Config": {"Env": list(env)}, "HostConfig": {"PortBindings": {
        "3009/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4009"}],
        "3002/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4002"}]}}}


@pytest.mark.parametrize("env", [
    ["PORT=3002", "MCP_PRIVATE_PORT=3009"],
    ["PORT=3002"],
    ["MCP_PRIVATE_PORT=3009"],
])
def test_the_main_port_is_asked_when_two_are_published(env):
    assert verify.container_url(_two_ports(*env)) == "http://127.0.0.1:4002"


def test_a_container_that_publishes_only_the_private_port_cannot_be_asked():
    info = _two_ports("PORT=3002", "MCP_PRIVATE_PORT=3009")
    del info["HostConfig"]["PortBindings"]["3002/tcp"]
    with pytest.raises(verify.CannotRun):
        verify.container_url(info)


def test_caller_tokens_are_read_off_the_container():
    info = {"Config": {"Env": ["MCP_CALLER_TOKENS=agent=abc=, other=def,"]}}
    assert verify.caller_tokens({}, inspect=lambda c: info) == {"agent": "abc=", "other": "def"}
    assert verify.caller_tokens({}, inspect=lambda c: {"Config": {"Env": []}}) == {}
    assert verify.caller_tokens({"IMMICH_MCP_CALLER_TOKENS": "a=b"},
                                inspect=lambda c: pytest.fail("asked docker")) == {"a": "b"}


def test_a_container_with_no_token_means_the_gate_did_not_run():
    info = {"Config": {"Env": []},
            "HostConfig": {"PortBindings": {"3002/tcp": [{"HostPort": "3002"}]}}}
    with pytest.raises(verify.CannotRun):
        verify.where_and_how({}, inspect=lambda c: info)


class FakePublic(FakeServer):
    """The main listener with duet's key: in the URL, and a caller's tools."""

    def __init__(self, admits=True, delete=None):
        super().__init__()
        self.admits = admits
        self.delete = delete or {"isError": True, "content": [
            {"type": "text", "text": "Unknown tool: immich_delete_album"}]}

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        if not url.endswith("?token=duet-key"):
            return super().__call__(method, url, body, headers, timeout)
        assert "Authorization" not in headers
        if not self.admits:
            return 401, b"{}", "application/json"
        message = json.loads(body)
        result = self.delete if message["method"] == "tools/call" else {"tools": []}
        return 200, json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                "result": result}).encode(), "application/json"


@pytest.mark.parametrize("fake, red", [
    (FakePublic(), None),
    (FakePublic(admits=False), "duet"),
    (FakePublic(delete={"isError": False, "content": []}), "duet album"),
])
def test_duet_is_admitted_and_is_offered_no_album_delete(fake, red):
    lines = []
    code = verify.run(verify.Server(MAIN, TOKEN, http=fake), SHA, lines.append, duet="duet-key")
    assert "duet-key" not in "\n".join(lines)
    if red:
        assert code == 1 and any(l.startswith("FAIL %s: " % red) for l in lines), lines
    else:
        assert code == 0 and "ok   duet" in lines and "ok   duet album" in lines, lines
