# -*- coding: utf-8 -*-
"""The house's web files are the house's (aisdlc#139). Written by aisdlc's
ops/house_sync.py; do not edit here.

`access.py` come from aisdlc's house/web, one copy for every app. A fix to
one of them is made there and copied in with ops/house_sync.py, so it
reaches every app; a change made only here would be a quiet fork, and this
fails instead.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
STATIC = CHECKOUT / 'ops'


def test_house_files_are_the_house_files():
    pin = json.loads((STATIC / 'house.pin.json').read_text(encoding="utf-8"))
    paths = pin.get("paths") or {}
    for name, sha in pin["files"].items():
        where = CHECKOUT / paths[name] if name in paths else STATIC / name
        got = hashlib.sha256(where.read_bytes()).hexdigest()
        assert got == sha, (
            "%s is not house version %s's: change it in aisdlc's house/web and "
            "copy it with ops/house_sync.py" % (name, pin["version"]))
