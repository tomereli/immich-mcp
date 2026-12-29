# -*- coding: utf-8 -*-
"""Who called /mcp: a refused call and a good one are both on the record, on
either listener, and nothing that was asked, answered or tried is."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from starlette.testclient import TestClient

from test_callers import CALLERS, _rpc

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _lines(module):
    return module.ACCESS.entries()


def test_a_wrong_token_and_a_good_call_are_both_on_the_record(load_server):
    module = load_server("read")
    with TestClient(module.app) as client:
        assert _rpc(client, "a-wrong-token").status_code == 401
        assert _rpc(client, None).status_code == 401
        assert _rpc(client, "test-bearer").status_code == 200

    wrong, none, good = _lines(module)
    assert (wrong["key"], wrong["why"], wrong["status"]) == (None, "wrong key", 401)
    assert (none["key"], none["why"], none["status"]) == (None, "no key", 401)
    assert (good["key"], good["method"], good["status"]) == (module.MAIN_PORT, "tools/list", 200)


def test_a_callers_line_carries_the_callers_name(load_server):
    module = load_server("full", callers=CALLERS)
    with TestClient(module.private_app) as client:
        assert _rpc(client, "agent-secret").status_code == 200
        assert _rpc(client, "test-bearer").status_code == 401
    assert [line["key"] for line in _lines(module)] == ["agent", None]


def test_the_tool_is_named_and_nothing_private_is_written(load_server, monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_ALLOW_QUERY_TOKEN", "1")
    module = load_server("read")
    with TestClient(module.app) as client:
        said = _rpc(client, "test-bearer", "tools/call",
                    {"name": "music_search", "arguments": {"query": "a-private-question"}})
        assert said.status_code == 200
        assert _rpc(client, None, path="/mcp?token=test-bearer").status_code == 200
        assert _rpc(client, None, path="/mcp?token=a-wrong-token").status_code == 401

    called, by_query, refused = _lines(module)
    assert (called["tool"], called["method"]) == ("music_search", "tools/call")
    assert by_query["key"] == module.MAIN_PORT and refused["why"] == "wrong key"
    written = "".join(f.read_text(encoding="utf-8") for f in (tmp_path / "access").iterdir())
    for private in ("a-private-question", "test-bearer", "a-wrong-token", "token="):
        assert private not in written


def test_only_the_mcp_endpoint_is_recorded(load_server):
    module = load_server("full", callers=CALLERS)
    with TestClient(module.app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/.well-known/oauth-protected-resource").status_code == 404
        assert client.get("/download/not-a-ticket").status_code == 404
    assert _lines(module) == []


def test_the_health_tool_says_who_called_and_a_caller_is_not_offered_it(load_server):
    module = load_server("read", build="abc", callers=CALLERS)
    with TestClient(module.app) as client:
        _rpc(client, "a-wrong-token")
        said = _rpc(client, "test-bearer", "tools/call", {"name": "immich_health", "arguments": {}})
    health = json.loads(said.json()["result"]["content"][0]["text"])
    assert (health["build"], health["mode"]) == ("abc", "read")
    assert health["access"]["ok"] is True
    assert health["access"]["refused_24h"]["why"] == {"wrong key": 1}
    names = {t.name for t in asyncio.run(module.caller_mcp.list_tools())}
    assert "immich_health" not in names


def test_a_record_that_cannot_be_written_refuses_nobody(load_server, monkeypatch, tmp_path):
    module = load_server("read")
    (tmp_path / "access").write_text("a file where the folder should be", encoding="utf-8")
    with TestClient(module.app) as client:
        assert _rpc(client, "test-bearer").status_code == 200
    assert module.ACCESS.block()["ok"] is False


def test_a_day_older_than_thirty_is_removed_and_a_younger_one_stays(load_server, tmp_path):
    folder = tmp_path / "access"
    folder.mkdir()
    old, young = (time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
                  for days in (32, 28))
    for day in (old, young):
        (folder / (day + ".jsonl")).write_text("", encoding="utf-8")
    module = load_server("read")
    with TestClient(module.app) as client:
        assert _rpc(client, "test-bearer").status_code == 200
    kept = {f.stem for f in folder.glob("*.jsonl")}
    assert old not in kept
    assert young in kept and len(kept) == 2


def test_the_image_carries_every_module_the_server_imports():
    copied = next(line for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
                  if line.startswith("COPY immich_mcp.py"))
    for module in DOCKERFILE.parent.glob("*.py"):
        assert module.name in copied.split(), module.name
