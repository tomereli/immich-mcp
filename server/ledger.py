# -*- coding: utf-8 -*-
"""What agents uploaded through immich_upload_file: where to, which file, who and when.

It is also what they may take back: an iCloud file, or for an outside agent an asset in
Immich, goes only when a row here says that it was put there by an upload. An upload
that found the file already there is written down as "duplicate" and gives no such
right: the one that was there may be the owner's own.

One SQLite file. Stdlib only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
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
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY,
  hash TEXT NOT NULL,          -- SHA-256 of the ticket; the ticket itself is not kept
  filename TEXT NOT NULL, size INTEGER NOT NULL,
  private INTEGER NOT NULL,    -- which listener gave it, and takes it
  wants TEXT NOT NULL,         -- JSON: where the file goes once it is here
  caller TEXT NOT NULL,
  at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT
);
CREATE TABLE IF NOT EXISTS downloads (  -- tickets too, for the way out
  id INTEGER PRIMARY KEY,
  hash TEXT NOT NULL,
  asset_id TEXT NOT NULL,
  private INTEGER NOT NULL,
  caller TEXT NOT NULL,
  at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT
);
"""


DRAFT_DAYS = 14
_VERSION = re.compile(r"(?<![^\W_])v\d+(?![^\W_])")


def name_of(filename: str) -> str:
    """What a file is called across its versions: "Trailer v46.mp4" and "trailer_v47.mp4"
    are one name. The iCloud folder holds one file per name, so drafts there differ by it."""
    stem, ending = os.path.splitext(filename.casefold())
    return " ".join(re.split(r"[\W_]+", _VERSION.sub(" ", stem))).strip() + ending


def _same(a: Optional[str], b: Optional[str]) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def list_token(project: str, items: List[Dict[str, Any]]) -> str:
    """Stands for exactly this list: another item, or one less, is another token."""
    said = [project.strip().casefold()] + sorted(f"{i['destination']}\n{i['item']}" for i in items)
    return hashlib.sha256("\n".join(said).encode()).hexdigest()[:12]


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

    def issue(self, filename: str, size: int, private: bool, wants: Dict[str, Any], caller: str,
              seconds: int) -> tuple:
        """(ticket, when it expires): good for one upload of this file."""
        return self._issue("tickets", seconds, filename=filename, size=size, private=int(private),
                           wants=json.dumps(wants), caller=caller)

    def issue_download(self, asset_id: str, private: bool, caller: str, seconds: int) -> tuple:
        """(ticket, when it expires): good for one download of this asset."""
        return self._issue("downloads", seconds, asset_id=asset_id, private=int(private),
                           caller=caller)

    def take(self, ticket: str, private: bool) -> Optional[Dict[str, Any]]:
        """What an upload's ticket is for, and from now on it is used. None when it is no good."""
        taken = self._take("tickets", ticket, private)
        return taken and {**taken, "wants": json.loads(taken["wants"])}

    def take_download(self, ticket: str, private: bool) -> Optional[Dict[str, Any]]:
        return self._take("downloads", ticket, private)

    def _issue(self, table: str, seconds: int, **what: Any) -> tuple:
        ticket = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        row = {**what, "hash": hashlib.sha256(ticket.encode()).hexdigest(), "at": _now(),
               "expires_at": expires}
        with self.open() as db, db:
            db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       tuple(row.values()))
        return ticket, expires

    def _take(self, table: str, ticket: str, private: bool) -> Optional[Dict[str, Any]]:
        given, now = hashlib.sha256(ticket.encode()).hexdigest(), datetime.now(timezone.utc)
        with self.open() as db, db:
            fits = [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE used_at IS NULL")
                    if hmac.compare_digest(r["hash"], given)]
            for t in fits:
                if bool(t["private"]) != private or datetime.fromisoformat(t["expires_at"]) <= now:
                    return None
                # Of two requests at once, one changes the row.
                if db.execute(f"UPDATE {table} SET used_at = ? WHERE id = ? AND used_at IS NULL",
                              (_now(), t["id"])).rowcount == 1:
                    return t
        return None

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

    def old_drafts(self, project: str, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """The drafts of a project that may go, each with `reason`: one that a newer upload
        of the same name in the same place replaced, or one older than DRAFT_DAYS.

        Never the bytes of anything uploaded as final, in any project or place, and never
        what another project uses too."""
        rows = self.rows()
        final = {r["sha1"] for r in rows if r["kind"] == "final"}
        live: Dict[tuple, List[Dict[str, Any]]] = {}
        for r in rows:
            if not r["removed_at"]:
                live.setdefault((r["destination"], r["item"].casefold()), []).append(r)
        # The last upload of each item says how new it is: an old draft sent again is new.
        items = {key: of for key, of in live.items() if all(_same(r["project"], project) for r in of)}
        since = (now or datetime.now(timezone.utc)) - timedelta(days=DRAFT_DAYS)
        found = []
        for (destination, _), of in items.items():
            last = of[-1]
            if last["sha1"] in final or not any(r["status"] == "created" for r in of):
                continue
            newer = [other[-1] for (there, _), other in items.items()
                     if there == destination and other[-1]["id"] > last["id"]
                     and name_of(other[-1]["filename"]) == name_of(last["filename"])]
            why = []
            if newer:
                why.append(f"replaced by {newer[-1]['filename']}, uploaded {newer[-1]['at']}")
            if datetime.fromisoformat(last["at"]) < since:
                why.append(f"a draft older than {DRAFT_DAYS} days")
            if why:
                found.append({"destination": destination, "item": last["item"],
                              "filename": last["filename"], "uploaded": last["at"],
                              "reason": "; ".join(why)})
        return found
