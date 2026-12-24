# -*- coding: utf-8 -*-
"""Every tool server/immich_mcp.py registers, read from the source.

The suite asserts the server registers exactly these, and ops/verify.py
asserts the RUNNING server lists every one of them: a tool that is in the
tree and missing from tools/list is a deploy that did not take.

A tool is a function decorated with `@mcp.tool(...)`, named by the
decorator's `name=` or else by the function, or one handed to it as
`mcp.tool(name=...)(function)`. One registered at the top of the module is
there in every mode; one registered inside `if MCP_MODE == "full":` only
when the server runs in full mode. The private listener's own tools
(`caller_mcp`) are not the main port's and are not counted.

Stdlib only: verify runs outside the server's virtualenv.
"""
from __future__ import annotations

import ast
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "server" / "immich_mcp.py"
MODES = ("read", "full")


def _tool_name(fn: ast.AST) -> str | None:
    decorators = getattr(fn, "decorator_list", [])
    if isinstance(fn, ast.Expr) and isinstance(fn.value, ast.Call):
        decorators = [fn.value.func]
    for deco in decorators:
        call = deco if isinstance(deco, ast.Call) else None
        target = call.func if call else deco
        if not (isinstance(target, ast.Attribute) and target.attr == "tool"
                and isinstance(target.value, ast.Name) and target.value.id == "mcp"):
            continue
        for kw in (call.keywords if call else []):
            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
        return getattr(fn, "name", None)
    return None


def _full_only(test: ast.AST) -> bool:
    """`MCP_MODE == "full"`, the one gate the server puts write tools behind."""
    return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
            and test.left.id == "MCP_MODE" and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "full")


def tools_by_mode(source: str | None = None) -> dict[str, set[str]]:
    """{"read": {...}, "full": {...}}: what each mode registers."""
    tree = ast.parse(source if source is not None else SERVER.read_text(encoding="utf-8"))
    always: set[str] = set()
    full: set[str] = set()
    for node in tree.body:
        name = _tool_name(node)
        if name:
            always.add(name)
        elif isinstance(node, ast.If) and _full_only(node.test):
            for inner in ast.walk(node):
                found = _tool_name(inner)
                if found:
                    full.add(found)
    return {"read": always, "full": always | full}


def expected(mode: str, source: str | None = None) -> set[str]:
    if mode not in MODES:
        raise ValueError("mode must be one of %s, not %r" % (MODES, mode))
    return tools_by_mode(source)[mode]
