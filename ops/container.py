# -*- coding: utf-8 -*-
"""What `docker inspect` says about the immich-mcp container: its settings, and
which of its published ports is the main one.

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


def main_port(info: dict) -> str:
    """The host port of the main listener, or "" when it is not published.

    That is the binding of PORT; else the first one that is not
    MCP_PRIVATE_PORT, whose listener refuses the main token."""
    settings = env(info)
    published = {}
    for inside, bindings in ((info.get("HostConfig") or {}).get("PortBindings") or {}).items():
        for binding in bindings or []:
            if binding.get("HostPort"):
                published.setdefault(inside.partition("/")[0], binding["HostPort"])
    private = settings.get("MCP_PRIVATE_PORT", "").strip()
    others = [host for inside, host in published.items() if inside != private]
    return published.get(settings.get("PORT") or DEFAULT_PORT) or (others[0] if others else "")
