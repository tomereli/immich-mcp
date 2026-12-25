# -*- coding: utf-8 -*-
"""What agents uploaded through immich_upload_file: where to, which file, who and when.

It is also what they may take back: an iCloud file, or for an outside agent an asset in
Immich, goes only when a row here says that it was put there by an upload. An upload
that found the file already there is written down as "duplicate" and gives no such
right: the one that was there may be the owner's own.

One SQLite file. Stdlib only.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
  id INTEGER PRIMARY KEY,
  destination TEXT NOT NULL,   -- immich | icloud
  item TEXT NOT NULL,          -- the asset id, or the file's path on the host
  filename TEXT NOT NULL, sha1 TEXT NOT NULL,
  status TEXT NOT NULL,        -- created | duplicate
  project TEXT, kind TEXT NOT NULL, caller TEXT NOT NULL,
  at TEXT NOT NULL,
  removed_at TEXT              -- taken back; what is there after that is not ours
);
CREATE INDEX IF NOT EXISTS uploads_item ON uploads(item);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: str):
        self.path = path

    def open(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA)
        return closing(db)

    def rows(self) -> List[Dict[str, Any]]:
        with self.open() as db:
            return [dict(r) for r in db.execute("SELECT * FROM uploads ORDER BY id")]

    def add(self, destination: str, item: str, filename: str, sha1: str, status: str,
            project: Optional[str], kind: str, caller: str) -> None:
        with self.open() as db, db:
            db.execute("INSERT INTO uploads (destination, item, filename, sha1, status, project,"
                       " kind, caller, at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (destination, item, filename, sha1, status, project, kind, caller, _now()))

    def ours(self, destination: str, item: str, sha1: Optional[str] = None) -> bool:
        """Whether an upload put this there and nothing took it back. With `sha1`, also
        that it is still the same bytes. Windows does not tell cases apart."""
        return any(r["destination"] == destination and r["status"] == "created"
                   and not r["removed_at"] and r["item"].casefold() == item.casefold()
                   and sha1 in (None, r["sha1"]) for r in self.rows())

    def removed(self, destination: str, item: str) -> None:
        ids = [(_now(), r["id"]) for r in self.rows() if r["destination"] == destination
               and not r["removed_at"] and r["item"].casefold() == item.casefold()]
        with self.open() as db, db:
            db.executemany("UPDATE uploads SET removed_at = ? WHERE id = ?", ids)
