# -*- coding: utf-8 -*-
"""What a model saw in each photograph and video, kept so nobody has to look twice.

One row per item in one SQLite file: where it was, what is in it, how good it is,
which of a run of near-identical shots is the best, and in a video the seconds
worth using. Immich is never written to: a tag or a description there lands in a
sidecar next to the original, and an external library is mounted read-only.

An item is known by its asset id, and also by its file name with its capture
second or its size. The same file mounted as an external library is a new asset
with a new id - and a checksum of its path, not of its bytes - so the id alone
would lose the row the day the uploaded copy goes.

Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

LISTS = ("kinds", "people", "moments")
# What a caller of immich_catalog_write may set; the rest is read from Immich.
SEEN = ("day", "place", "spot", "activity", "kinds", "people", "caption", "quality", "moments")
FILE = ("asset_id", "filename", "stamp", "size", "type", "taken", "seconds", "shape")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  asset_id TEXT NOT NULL UNIQUE,
  filename TEXT, stamp TEXT, size INTEGER, type TEXT, taken TEXT, seconds REAL, shape TEXT,
  day TEXT, place TEXT, spot TEXT, activity TEXT, kinds TEXT, people TEXT,
  caption TEXT, quality INTEGER, moments TEXT,
  similar_to INTEGER, loved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pages (code TEXT PRIMARY KEY, assets TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS items_day ON items(day);
CREATE INDEX IF NOT EXISTS items_filename ON items(filename);
"""


def stamp(taken: Optional[str]) -> Optional[str]:
    """The capture instant in UTC, to the second."""
    try:
        at = datetime.fromisoformat((taken or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def same_file(row: Dict[str, Any], filename: Optional[str], at: Optional[str],
              size: Optional[int]) -> bool:
    """Whether two assets are one file: the name, and the capture second or the size."""
    return bool(filename) and (row["filename"] or "").casefold() == filename.casefold() and (
        (at is not None and row["stamp"] == at) or (bool(size) and row["size"] == size))


def words(text: str) -> List[str]:
    return re.findall(r"\w+", text.casefold())


def _is_in(word: str, seen: Iterable[str]) -> bool:
    """`word` or a longer form of it: glacier finds glaciers, and glaciers glacier."""
    return any(s == word or (len(word) > 3 and len(s) > 3
                             and (s.startswith(word) or word.startswith(s))) for s in seen)


def hits(row: Dict[str, Any], asked: List[str]) -> int:
    """How many of the asked words are in what the row says."""
    said = set(words(" ".join(str(x) for x in (
        row["caption"], row["place"], row["spot"], row["activity"],
        *row["kinds"], *row["people"], *(m["what"] for m in row["moments"])) if x)))
    return sum(_is_in(w, said) for w in asked)


def same(a: Optional[str], b: Optional[str]) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


class Catalog:
    def __init__(self, path: str):
        self.path = path

    def _open(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA)
        return closing(db)

    @staticmethod
    def _row(raw: sqlite3.Row) -> Dict[str, Any]:
        row = dict(raw)
        for name in LISTS:
            row[name] = json.loads(row[name] or "[]")
        return row

    def rows(self, day_from: Optional[str] = None, day_to: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._open() as db:
            return [self._row(r) for r in db.execute(
                "SELECT * FROM items WHERE (? IS NULL OR day >= ?) AND (? IS NULL OR day <= ?)"
                " ORDER BY stamp, id", (day_from, day_from, day_to, day_to))]

    def find(self, asset_id: str, filename: Optional[str] = None, at: Optional[str] = None,
             size: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """The row of this asset, or of another asset that is the same file."""
        with self._open() as db:
            raw = db.execute("SELECT * FROM items WHERE asset_id = ?", (asset_id,)).fetchone()
            if raw is not None:
                return self._row(raw)
            for raw in db.execute("SELECT * FROM items WHERE filename = ? COLLATE NOCASE",
                                  (filename,)):
                row = self._row(raw)
                if same_file(row, filename, at, size):
                    return row
        return None

    def put(self, file: Dict[str, Any], seen: Dict[str, Any], row_id: Optional[int]) -> int:
        """Write one item: `file` whole, and of `seen` only what is in it."""
        said = {**{k: file.get(k) for k in FILE}, **{k: seen[k] for k in SEEN if k in seen}}
        for name in LISTS:
            if name in said:
                said[name] = json.dumps(said[name] or [], ensure_ascii=False)
        names = list(said)
        with self._open() as db, db:
            if row_id is None:
                return db.execute("INSERT INTO items (%s) VALUES (%s)" % (
                    ", ".join(names), ", ".join("?" * len(names))),
                    [said[n] for n in names]).lastrowid
            db.execute("UPDATE items SET %s WHERE id = ?" % ", ".join(n + " = ?" for n in names),
                       [*(said[n] for n in names), row_id])
            return row_id

    def group(self, row_id: int, best_id: Optional[int]) -> None:
        """`row_id` is one more shot of what `best_id` shows better; None: it stands alone."""
        with self._open() as db, db:
            if best_id is not None:
                # Naming one that stands behind a better shot means that better shot.
                # Naming one behind this very row swaps the two: a new best.
                (behind,) = db.execute("SELECT similar_to FROM items WHERE id = ?",
                                       (best_id,)).fetchone()
                if behind and behind != row_id:
                    best_id = behind
                db.execute("UPDATE items SET similar_to = NULL WHERE id = ?", (best_id,))
                db.execute("UPDATE items SET similar_to = ? WHERE similar_to = ?", (best_id, row_id))
            db.execute("UPDATE items SET similar_to = ? WHERE id = ?", (best_id, row_id))

    def move(self, row_id: int, asset_id: str) -> bool:
        """The same file under another asset id. False when that asset has its own row."""
        try:
            with self._open() as db, db:
                db.execute("UPDATE items SET asset_id = ? WHERE id = ?", (asset_id, row_id))
            return True
        except sqlite3.IntegrityError:
            return False

    def love(self, row_ids: List[int], loved: bool) -> None:
        with self._open() as db, db:
            db.executemany("UPDATE items SET loved = ? WHERE id = ?",
                           [(int(loved), i) for i in row_ids])

    def keep_page(self, assets: List[str]) -> str:
        """Remember which asset each number on a page stands for; the page's code."""
        with self._open() as db, db:
            while True:
                code = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(4))
                if db.execute("INSERT OR IGNORE INTO pages VALUES (?, ?)",
                              (code, json.dumps(assets))).rowcount:
                    return code

    def page(self, code: str) -> Optional[List[str]]:
        with self._open() as db:
            raw = db.execute("SELECT assets FROM pages WHERE code = ?",
                             (code.strip().lower(),)).fetchone()
        return json.loads(raw[0]) if raw else None


def tally(rows: List[Dict[str, Any]], name: str) -> Dict[str, int]:
    """{value: how many rows have it}, the most common first."""
    count: Dict[str, int] = {}
    for row in rows:
        for value in (row[name] if isinstance(row[name], list) else [row[name]]):
            if value:
                count[value] = count.get(value, 0) + 1
    return dict(sorted(count.items(), key=lambda kv: (-kv[1], kv[0])))


def shared(entries: List[Dict[str, Any]], names: Tuple[str, ...]) -> Dict[str, Any]:
    """What every entry says alike, taken out of each: said once instead of on every line."""
    alike = {n: entries[0][n] for n in names
             if len(entries) > 1 and n in entries[0]
             and all(e.get(n) == entries[0][n] for e in entries)}
    for entry in entries:
        for name in alike:
            del entry[name]
    return alike
