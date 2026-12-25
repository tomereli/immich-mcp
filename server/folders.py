# -*- coding: utf-8 -*-
"""The folders of this machine whose media files the server may upload, move and delete.

FILE_ROOTS names them, "HOST=/container;HOST=/container": the folder as a person on
the host writes it, and where it is mounted here. A caller may use either spelling and
is answered with the host's. The caller never chooses a root: every path is resolved,
`..` and links included, and what lands outside the roots is refused.

Stdlib only.
"""
from __future__ import annotations

import errno
import fnmatch
import ntpath
import os
import posixpath
import re
import shutil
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
            return Found(real, shown, os.path.islink(candidate.rstrip("/")))
        raise self._outside(path)

    def file(self, path: str) -> Found:
        """An existing media file under a root."""
        found = self.resolve(path)
        check_ending(os.path.basename(found.real))
        if not os.path.isfile(found.real):
            raise Refused(f"There is no file {found.shown}.")
        return found

    def _own_file(self, path: str) -> Found:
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

    def move(self, path: str, to: str) -> tuple:
        """Move a file; (old path, new path). Never onto something that exists."""
        source, target = self._own_file(path), self.resolve(to)
        check_ending(os.path.basename(target.real))
        os.makedirs(os.path.dirname(target.real), exist_ok=True)
        try:
            # Taken first and exclusively: a rename alone would replace what is there.
            os.close(os.open(target.real, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            raise Refused(f"{target.shown} already exists. Nothing was moved.") from None
        try:
            try:
                os.rename(source.real, target.real)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # Two roots are two mounts.
                shutil.copyfile(source.real, target.real)
                try:
                    shutil.copystat(source.real, target.real)
                except OSError:
                    pass
                os.remove(source.real)
        except BaseException:
            if os.path.exists(source.real):
                os.remove(target.real)
            raise
        return source.shown, target.shown

    def delete(self, path: str) -> str:
        found = self._own_file(path)
        os.remove(found.real)
        return found.shown
