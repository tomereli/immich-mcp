# -*- coding: utf-8 -*-
"""The iCloud Photos folder of this PC: listed without downloading, fetched one file at a time.

iCloud for Windows keeps a placeholder for a photo that is only in iCloud: a directory
entry with the times and the size, and no bytes. Listing reads the entry alone. Reading a
file is what makes Windows fetch it, so only a file that was asked for is opened. Nothing
here writes to the folder.
"""
from __future__ import annotations

import base64
import io
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from PIL import Image

from refused import Refused

sys.path.append(str(Path(__file__).resolve().parents[1] / "server"))
from folders import MEDIA, ending  # noqa: E402

# FILE_ATTRIBUTE_OFFLINE, _RECALL_ON_OPEN and _RECALL_ON_DATA_ACCESS
_NOT_HERE = 0x1000 | 0x40000 | 0x400000
PICTURE_EDGE = 512


def is_placeholder(attributes: int) -> bool:
    return bool(attributes & _NOT_HERE)


def picture(path: Path, stored: bool) -> Optional[Image.Image]:
    """Windows' own thumbnail. For a file that is only in iCloud (`stored` false), one that
    Windows has already or none: making one would download the file."""
    if os.name != "nt":
        return None
    import shell_picture

    return shell_picture.get(str(path), PICTURE_EDGE, cached_only=not stored)


class ICloudPhotos:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def _entries(self) -> Iterator[os.DirEntry]:
        try:
            with os.scandir(self.folder) as entries:
                for entry in entries:
                    if ending(entry.name) in MEDIA and entry.is_file(follow_symlinks=False):
                        yield entry
        except OSError:
            raise Refused("The iCloud Photos folder could not be read on the PC.", "browser") from None

    def find(self, query: Optional[str], start: Optional[date], end: Optional[date],
             most: int, skip: int = 0) -> Dict[str, Any]:
        found = []
        for entry in self._entries():
            stat = entry.stat(follow_symlinks=False)
            # A copy is made later than the photo, and so is an edit: the earlier time is nearer.
            taken = datetime.fromtimestamp(
                min(getattr(stat, "st_birthtime", stat.st_mtime), stat.st_mtime)).astimezone()
            if (not start or taken.date() >= start) and (not end or taken.date() <= end):
                found.append((taken, entry.name, is_placeholder(getattr(stat, "st_file_attributes", 0))))
        found.sort()
        hits = []
        for taken, name, away in found[skip:skip + most]:
            img, shown = picture(self.folder / name, not away), None
            if img is not None:
                buf = io.BytesIO()
                img.convert("RGB").save(buf, "JPEG", quality=85)
                shown = base64.b64encode(buf.getvalue()).decode("ascii")
            hits.append({"id": name, "taken_at": taken.isoformat(), "picture": shown,
                         "type": "video" if MEDIA[ending(name)].startswith("video/") else "photo"})
        return {"hits": hits, "more": len(found) > skip + most}

    def fetch(self, given: str, folder: Path) -> tuple:
        """The file itself, which Windows brings from iCloud when it is read."""
        for entry in self._entries():
            if entry.name == given:
                return str(self.folder / entry.name), entry.name
        raise Refused("There is no such photo or video in the iCloud Photos folder.")
