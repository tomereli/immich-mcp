# -*- coding: utf-8 -*-
"""The folders of this machine whose media files the server may upload, move and delete.

FILE_ROOTS names them, "HOST=/container;HOST=/container": the folder as a person on
the host writes it, and where it is mounted here. A caller may use either spelling and
is answered with the host's. The caller never chooses a root: every path is resolved,
`..` and links included, and what lands outside the roots is refused. ICLOUD_DIR and
READ_ROOTS are written the same way; immich_mcp.py says what may be done in each.

Stdlib only.
"""
from __future__ import annotations

import errno
import hashlib
import fnmatch
import ntpath
import os
import posixpath
import re
import shutil
import uuid
from typing import List, NamedTuple, Optional

MEDIA = {".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/x-m4v",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".heic": "image/heic"}
ENDINGS = ", ".join(e[1:] for e in MEDIA)
_WINDOWS = re.compile(r"[A-Za-z]:[\\/]|\\\\")
_NOT_IN_A_WINDOWS_NAME = re.compile(r'[<>:"|?*\\]')


class Refused(Exception):
    """Nothing was done to the file, and this is why."""


class Root(NamedTuple):
    host: str    # as the host spells it
    inside: str  # where it is mounted

    @property
    def windows(self) -> bool:
        return bool(_WINDOWS.match(self.host))


class Found(NamedTuple):
    real: str    # the file, every link followed
    shown: str   # the same, as the host spells it
    link: bool   # what was named is itself a link
    root: Root


def ending(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def check_ending(name: str) -> None:
    if ending(name) not in MEDIA:
        raise Refused(f"{name!r} was refused: only {ENDINGS} files are allowed.")


def parse(setting: str) -> List[Root]:
    """The roots in FILE_ROOTS. ValueError when an entry cannot be honoured."""
    roots = []
    for entry in filter(None, (e.strip() for e in setting.split(";"))):
        host, _, inside = (part.strip() for part in entry.rpartition("="))
        if not inside.startswith("/") or posixpath.normpath(inside).strip("/") == "":
            raise ValueError(f"{entry!r} is not HOST=/container")
        host = host or inside
        flavour = ntpath if _WINDOWS.match(host) else posixpath
        if not flavour.isabs(host):
            raise ValueError(f"{entry!r} does not name a full path on the host")
        roots.append(Root(flavour.normpath(host), posixpath.normpath(inside)))
    return roots


def sha1_of(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha1").hexdigest()


def beside(root: Root, name: str) -> str:
    """The path of `name` directly in a root, as the host spells it."""
    if root.windows and _NOT_IN_A_WINDOWS_NAME.search(name):
        # Before the join: ntpath reads "a:b.mp4" as another drive and drops the root.
        raise Refused(f"{name!r} was refused: Windows does not allow such a name.")
    return (ntpath if root.windows else posixpath).join(root.host, name)


def overlap(a: Root, b: Root) -> bool:
    """Whether one folder is in the other, on the host or in the container."""
    def within(x: str, y: str) -> bool:
        x, y = (re.sub(r"[\\/]+", "/", v).rstrip("/").casefold() + "/" for v in (x, y))
        return x.startswith(y) or y.startswith(x)
    return within(a.host, b.host) or within(a.inside, b.inside)


def _claim(target: Found) -> None:
    """Take a name that is free, exclusively: a rename alone would replace what is there."""
    try:
        os.close(os.open(target.real, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except FileExistsError:
        raise Refused(f"{target.shown} already exists. Nothing was changed.") from None


def _onto(source: str, target: Found) -> None:
    """Rename a file to a free name in the same mount."""
    _claim(target)
    try:
        os.rename(source, target.real)
    except BaseException:
        if os.path.exists(source):
            os.remove(target.real)
        raise


def keep(part: str, target: Found) -> Found:
    """Give a whole file its name: `target`, or "name (2).mp4" when another file has it."""
    stem, end = os.path.splitext(target.real)
    shown, shown_end = os.path.splitext(target.shown)
    for n in range(1, 1000):
        more = "" if n == 1 else f" ({n})"
        named = target._replace(real=stem + more + end, shown=shown + more + shown_end)
        try:
            _onto(part, named)
            return named
        except Refused:
            continue
    raise Refused(f"{target.shown} and a thousand names like it are taken.")


def copy(source: str, target: Found) -> None:
    """Copy a file to a free name, which it gets only when it is whole."""
    if os.path.lexists(target.real):
        _claim(target)  # refuses before any byte is copied
    part = f"{target.real}.{uuid.uuid4().hex[:8]}.part"
    try:
        shutil.copyfile(source, part)
        try:
            shutil.copystat(source, part)
        except OSError:
            pass
        _onto(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)


def move(source: Found, target: Found) -> None:
    """Move a file, never onto something that exists."""
    os.makedirs(os.path.dirname(target.real), exist_ok=True)
    try:
        _onto(source.real, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        copy(source.real, target)  # two roots are two mounts
        os.remove(source.real)


class Folders:
    def __init__(self, roots: List[Root]):
        self.roots = roots

    def _outside(self, path: str) -> Refused:
        if not self.roots:
            return Refused("This server has no folder to take files from: FILE_ROOTS is not set.")
        return Refused(f"{path!r} was refused: it is not in a folder this server may use. "
                       f"Those are: {', '.join(r.host for r in self.roots)}. Give a full path.")

    def _inside(self, path: str) -> Optional[str]:
        """A path in the host's spelling, as this container has it."""
        for root in self.roots:
            flavour = ntpath if root.windows else posixpath
            given, base = flavour.normpath(path), root.host.rstrip("\\/")
            same = (lambda s: s.casefold()) if root.windows else (lambda s: s)
            if same(given + flavour.sep).startswith(same(base + flavour.sep)):
                rest = given[len(base):].replace(flavour.sep, "/").strip("/")
                return posixpath.join(root.inside, rest)
        return None

    def resolve(self, path: str) -> Found:
        """Where a path really is. Refused when that is outside every root."""
        if not path or re.search(r"[\x00-\x1f]", path):
            raise self._outside(path)
        candidate = self._inside(path) or path
        if not candidate.startswith("/"):
            raise self._outside(path)
        real = os.path.realpath(candidate)
        for root in self.roots:
            base = os.path.realpath(root.inside)
            if os.path.commonpath([base, real]) != base:
                continue
            rest = os.path.relpath(real, base)
            if root.windows and _NOT_IN_A_WINDOWS_NAME.search(rest):
                raise Refused(f"{path!r} was refused: Windows does not allow such a name.")
            shown = root.host if rest == "." else (
                ntpath.join(root.host, rest.replace("/", "\\")) if root.windows
                else posixpath.join(root.host, rest))
            return Found(real, shown, os.path.islink(candidate.rstrip("/")), root)
        raise self._outside(path)

    def file(self, path: str) -> Found:
        """An existing media file under a root."""
        found = self.resolve(path)
        check_ending(os.path.basename(found.real))
        if not os.path.isfile(found.real):
            raise Refused(f"There is no file {found.shown}.")
        return found

    def own_file(self, path: str) -> Found:
        """The file to move or delete: named itself, not through a link to it."""
        found = self.file(path)
        if found.link:
            raise Refused(f"{path!r} is a link to {found.shown}. Name that file itself.")
        return found

    def listing(self, folder: str, glob: Optional[str]) -> List[str]:
        """The files directly in a folder whose name fits `glob`; without one, the media."""
        found = self.resolve(folder)
        if not os.path.isdir(found.real):
            raise Refused(f"There is no folder {found.shown}.")
        if glob and re.search(r"[\\/]", glob):
            raise Refused("glob is a file name pattern, such as '*.mp4', and not a path.")
        names = sorted(e.name for e in os.scandir(found.real) if not e.is_dir())
        if glob:
            names = [n for n in names if fnmatch.fnmatchcase(n.casefold(), glob.casefold())]
        else:
            names = [n for n in names if ending(n) in MEDIA]
        # `shown` is in the spelling of the root it is under, which resolve() reads back.
        join = ntpath.join if _WINDOWS.match(found.shown) else posixpath.join
        return [join(found.shown, n) for n in names]

    def target(self, path: str) -> Found:
        """Where a media file is to go, under a root."""
        found = self.resolve(path)
        check_ending(os.path.basename(found.real))
        return found
