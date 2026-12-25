# -*- coding: utf-8 -*-
"""Every tool in the tree imports and registers, in the mode it belongs to."""
from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient

import tree_tools


def _listed(module) -> set[str]:
    return {tool.name for tool in asyncio.run(module.mcp.list_tools())}


@pytest.mark.parametrize("mode", ["read", "full"])
def test_every_tool_in_the_tree_registers(load_server, mode):
    module = load_server(mode)
    assert _listed(module) == tree_tools.expected(mode)


def test_read_mode_registers_no_write_tool(load_server):
    listed = _listed(load_server("read"))
    assert not listed & (tree_tools.expected("full") - tree_tools.expected("read"))


def test_the_tree_has_the_tools_it_is_known_for():
    read = tree_tools.expected("read")
    assert {"immich_list_albums", "immich_get_image", "immich_get_video_clip",
            "immich_get_video_frames", "immich_get_video_transcript", "immich_search",
            "immich_list_people", "music_search", "music_get_track"} <= read
    assert "immich_upload_image" in tree_tools.expected("full") - read


def test_healthz_names_the_build_and_the_mode(load_server):
    module = load_server("read", build="a" * 40)
    with TestClient(module.app) as client:
        said = client.get("/healthz").json()
    assert said == {"ok": True, "immich_url": "http://127.0.0.1:9",
                    "build": "a" * 40, "mode": "read"}


def test_a_build_with_no_sha_says_dev(load_server):
    module = load_server("full")
    with TestClient(module.app) as client:
        said = client.get("/healthz").json()
    assert said["build"] == "dev" and said["mode"] == "full"


def test_mcp_refuses_a_wrong_token(load_server):
    module = load_server("read")
    with TestClient(module.app) as client:
        assert client.post("/mcp", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.post("/mcp", json={}).status_code == 401
