# -*- coding: utf-8 -*-
"""What `docker inspect` says about the immich-mcp container: its settings, and
which of its published ports is the main one and which the private one.

Stdlib only: ops/ runs outside the server's virtualenv.
"""
from __future__ import annotations

# What the server listens on when PORT is not set.
DEFAULT_PORT = "3000"


def env(info: dict) -> dict:
    found = {}
    for item in (info.get("Config") or {}).get("Env") or []:
        key, _, value = item.partition("=")
        found[key] = value
    return found


def _published(info: dict) -> dict[str, dict]:
    """{port inside: its first binding that has a host port}."""
    found = {}
    for inside, bindings in ((info.get("HostConfig") or {}).get("PortBindings") or {}).items():
        for binding in bindings or []:
            if binding.get("HostPort"):
                found.setdefault(inside.partition("/")[0], binding)
    return found


def _private(info: dict) -> str:
    return env(info).get("MCP_PRIVATE_PORT", "").strip()


def main_port(info: dict) -> str:
    """The host port of the main listener, or "" when it is not published.

    That is the binding of PORT; else the first one that is not
    MCP_PRIVATE_PORT, whose listener refuses the main token."""
    published = {inside: binding["HostPort"] for inside, binding in _published(info).items()}
    private = _private(info)
    others = [host for inside, host in published.items() if inside != private]
    return published.get(env(info).get("PORT") or DEFAULT_PORT) or (others[0] if others else "")


def private_address(info: dict) -> str:
    """host:port of the private listener as this machine reaches it, or ""
    when it is not published. It may be bound to one private address only."""
    binding = _published(info).get(_private(info))
    if not binding:
        return ""
    host = binding.get("HostIp") or ""
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return "%s:%s" % ("[%s]" % host if ":" in host else host, binding["HostPort"])
