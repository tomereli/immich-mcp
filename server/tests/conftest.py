# -*- coding: utf-8 -*-
"""The server as a module, without Immich.

immich_mcp.py reads its settings when it is imported and refuses to start
without a key and a token, so every test loads its own copy with the
environment it needs. A fake Immich on a loopback port answers what a test
puts in it - the real library is never reached.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

SERVER = Path(__file__).resolve().parents[1] / "immich_mcp.py"
OPS = Path(__file__).resolve().parents[2] / "ops"
sys.path.insert(0, str(OPS))
sys.path.insert(0, str(SERVER.parent))


class FakeImmich:
    """GET /api/assets/<id> is the JSON put in `assets`; GET
    /api/assets/<id>/original is the file put in `files`, with Range, the
    way Immich serves it; with an event in `held`, the second half waits for
    it. Any other GET is answered by `gets[path](query)`, a
    POST by `posts[path](body)`, a PUT by `puts[path](body)` and a DELETE by
    `deletes[path](body)`, each called with what the request carried; `posted`,
    `put` and `deleted` record them as (path, body). A multipart body is {"multipart": <raw bytes>}. Every request must
    carry the API key."""

    def __init__(self, key: str):
        self.key = key
        self.assets: dict[str, dict] = {}
        self.files: dict[str, Path] = {}
        self.held: dict[str, threading.Event] = {}
        self.gets: dict = {}
        self.posts: dict = {}
        self.posted: list[tuple[str, dict]] = []
        self.puts: dict = {}
        self.put: list[tuple[str, dict]] = []
        self.deletes: dict = {}
        self.deleted: list[tuple[str, dict]] = []
        self.seen: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _body(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                if (self.headers.get("Content-Type") or "").startswith("multipart/"):
                    return {"multipart": raw}
                return json.loads(raw or b"{}")

            def _answer(self, routes: dict, log: list):
                fake.seen.append(self.path)
                body = self._body()
                if self.headers.get("x-api-key") != fake.key:
                    return self._send(401, b'{"message":"no key"}', "application/json")
                path = self.path.split("?")[0]
                log.append((path, body))
                if path in routes:
                    return self._send(200, json.dumps(routes[path](body)).encode(),
                                      "application/json")
                return self._send(404, b"{}", "application/json")

            def do_POST(self):
                return self._answer(fake.posts, fake.posted)

            def do_PUT(self):
                return self._answer(fake.puts, fake.put)

            def do_DELETE(self):
                return self._answer(fake.deletes, fake.deleted)

            def do_GET(self):
                fake.seen.append(self.path)
                if self.headers.get("x-api-key") != fake.key:
                    return self._send(401, b'{"message":"no key"}', "application/json")
                path, _, raw = self.path.partition("?")
                if path in fake.gets:
                    query = {k: v[0] for k, v in parse_qs(raw).items()}
                    return self._send(200, json.dumps(fake.gets[path](query)).encode(),
                                      "application/json")
                parts = path.strip("/").split("/")
                if parts[:2] == ["api", "assets"] and len(parts) == 3 and parts[2] in fake.assets:
                    return self._send(200, json.dumps(fake.assets[parts[2]]).encode(),
                                      "application/json")
                if (parts[:2] == ["api", "assets"] and len(parts) == 4
                        and parts[3] == "original" and parts[2] in fake.files):
                    return self._file(fake.files[parts[2]].read_bytes(), fake.held.get(parts[2]))
                return self._send(404, b"{}", "application/json")

            def _file(self, data: bytes, held=None):
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes="):
                    lo, _, hi = rng[6:].partition("-")
                    lo = int(lo or 0)
                    hi = min(int(hi) if hi else len(data) - 1, len(data) - 1)
                    if lo >= len(data):
                        return self._send(416, b"", "video/mp4")
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (lo, hi, len(data)))
                    body = data[lo:hi + 1]
                else:
                    self.send_response(200)
                    body = data
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                half = len(body) // 2 if held else len(body)
                self.wfile.write(body[:half])
                if held and held.wait(10):
                    self.wfile.write(body[half:])

            def _send(self, code: int, body: bytes, kind: str):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def immich():
    fake = FakeImmich(key="test-immich-key")
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def load_server(monkeypatch, tmp_path):
    """load_server(mode, immich_url) -> a fresh copy of the module."""

    def load(mode: str = "read", immich_url: str = "http://127.0.0.1:9", build: str = "",
             callers: str = "", private_port: str = "3009", file_roots: str = "",
             icloud: str = "", read_roots: str = "", uploads: bool = True):
        monkeypatch.setenv("MCP_CALLER_TOKENS", callers)
        monkeypatch.setenv("FILE_ROOTS", file_roots)
        monkeypatch.setenv("ICLOUD_DIR", icloud)
        monkeypatch.setenv("READ_ROOTS", read_roots)
        monkeypatch.setenv("UPLOAD_URL", "https://pc.example/hidden/upload" if uploads else "")
        monkeypatch.setenv("UPLOAD_PRIVATE_URL",
                           "https://pc.example:8453/immich/mcp/upload" if uploads else "")
        monkeypatch.setenv("UPLOAD_LEDGER", str(tmp_path / "uploads.sqlite"))
        monkeypatch.setenv("ACCESS_DIR", str(tmp_path / "access"))
        monkeypatch.setenv("MCP_PRIVATE_PORT", private_port)
        monkeypatch.setenv("CATALOG_DB", str(tmp_path / "catalog.sqlite"))
        monkeypatch.setenv("IMMICH_API_KEY", "test-immich-key")
        monkeypatch.setenv("MCP_BEARER_TOKEN", "test-bearer")
        monkeypatch.setenv("MCP_MODE", mode)
        monkeypatch.setenv("IMMICH_URL", immich_url)
        if build:
            monkeypatch.setenv("IMMICH_MCP_BUILD_SHA", build)
        else:
            monkeypatch.delenv("IMMICH_MCP_BUILD_SHA", raising=False)
        name = "immich_mcp_test_%s" % uuid.uuid4().hex[:8]
        spec = importlib.util.spec_from_file_location(name, SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return load
