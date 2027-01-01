#!/usr/bin/env python3
"""MCP server exposing a self-hosted Immich photo library.

Built for one job: letting a model actually look at the photographs instead of being
handed a URL it cannot fetch. Images come back as real MCP image content blocks,
resized and JPEG-encoded, never as links.

Capability is set by MCP_MODE on this server rather than by the Immich API key: the
key is local and never leaves the machine, while this endpoint is the exposed one.
MCP_MODE=read registers only read tools; MCP_MODE=full adds upload, album, tag, catalog and file
tools. An Immich asset goes to Immich's trash at most. The one thing deleted for good is a media
file in a folder FILE_ROOTS names, or one an upload put in ICLOUD_DIR, by immich_delete_file.

MCP_CALLER_TOKENS gives other callers a key each, on a second listener of their own
(MCP_PRIVATE_PORT) with fewer tools and smaller renditions. MCP_DUET_TOKEN is the key of one
more caller, duet, served the same on the main listener, the public one.

Transport is streamable HTTP with stateless JSON responses, because the intended
client is a hosted assistant that only connects to remote URL-based MCP servers.
"""

import asyncio
import base64
import contextlib
import contextvars
import copy
import difflib
import hashlib
import hmac
import html
import io
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Annotated, Any, Dict, List, Optional
from urllib.parse import quote, unquote

import anyio
import httpx
from PIL import Image as PILImage, ImageDraw, ImageFont
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools import Tool
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

import access
import catalog
import folders
import ledger

# --------------------------------------------------------------------------- config

log = logging.getLogger("immich_mcp")

IMMICH_URL = os.environ.get("IMMICH_URL", "http://immich-server:2283").rstrip("/")
IMMICH_API_KEY = os.environ.get("IMMICH_API_KEY", "")
MCP_BEARER_TOKEN = os.environ.get("MCP_BEARER_TOKEN", "")
ALLOW_QUERY_TOKEN = os.environ.get("MCP_ALLOW_QUERY_TOKEN", "").lower() in ("1", "true", "yes")
HTTP_TIMEOUT = 30.0

# Capability lives HERE, on the remote-facing server, not in the Immich API key.
# The key is local and never leaves the machine; this endpoint is the exposed one,
# so this is where "what may it do" belongs.
#   read  - list/inspect/fetch only. Write tools are never registered.
#   full  - adds upload, album creation, adding assets to albums, tagging, and
#           writing to the catalog, and the files under FILE_ROOTS.
# Neither mode can erase an Immich asset. That is deliberate and not configurable.
MCP_MODE = os.environ.get("MCP_MODE", "read").strip().lower()
if MCP_MODE not in ("read", "full"):
    raise SystemExit(f"MCP_MODE must be 'read' or 'full', got {MCP_MODE!r}")

# The commit this image was built from, passed by ops/autodeploy.py as the
# BUILD_SHA build argument. healthz reports it, and ops/verify.py refuses a
# deploy whose running server does not name the commit it was given. An image
# built by hand says "dev", which is no commit at all.
BUILD_SHA = os.environ.get("IMMICH_MCP_BUILD_SHA", "").strip() or "dev"

# The folders immich_upload_file, immich_move_file and immich_delete_file work in, as
# "HOST=/container;HOST=/container". Set here and never by a caller. Empty: none.
# ICLOUD_DIR is written the same way: the one folder iCloud for Windows sends to iCloud
# Photos. Uploads are copied into it, and only what the ledger says was copied may leave.
def _folders(setting: str) -> folders.Folders:
    try:
        return folders.Folders(folders.parse(os.environ.get(setting, "")))
    except ValueError as exc:
        raise SystemExit(f"{setting}: {exc}. Write C:/Users/me/Videos=/videos, with ; between "
                         "two folders.")


# READ_ROOTS, written the same way: folders files are only uploaded from, mounted read-only.
FOLDERS, ICLOUD = _folders("FILE_ROOTS"), _folders("ICLOUD_DIR")
READ_ONLY = _folders("READ_ROOTS")
if len(ICLOUD.roots) > 1:
    raise SystemExit("ICLOUD_DIR names more than one folder.")
if any(folders.overlap(root, cloud) for root in FOLDERS.roots for cloud in ICLOUD.roots):
    raise SystemExit("FILE_ROOTS and ICLOUD_DIR overlap, so his own photos could be deleted.")
if any(folders.overlap(root, other) for root in READ_ONLY.roots
       for other in FOLDERS.roots + ICLOUD.roots):
    raise SystemExit("READ_ROOTS overlaps FILE_ROOTS or ICLOUD_DIR, so what is only to be read "
                     "could be moved or deleted.")
EVERY_FOLDER = folders.Folders(ICLOUD.roots + FOLDERS.roots)  # not READ_ONLY: it is never changed
UPLOAD_LEDGER = ledger.Ledger(os.environ.get("UPLOAD_LEDGER", "").strip() or "/models/uploads.sqlite")
# Who called /mcp on either listener, refused calls too: one line a request, 30 days.
ACCESS = access.Access(os.environ.get("ACCESS_DIR", "").strip() or "/models/access")

# Where a file is sent to with a ticket (immich_upload_ticket): the address that leads from
# outside to this server's /upload, per listener. ops/autodeploy.py reads both off
# Tailscale. A download (immich_download_ticket) has the same address with /download for
# /upload. Empty: that listener gives no tickets.
UPLOAD_URL = os.environ.get("UPLOAD_URL", "").strip().rstrip("/")
UPLOAD_PRIVATE_URL = os.environ.get("UPLOAD_PRIVATE_URL", "").strip().rstrip("/")

# The photos door (door/photos_door.py), which runs on the PC beside this container: where it
# answers and its key. ops/autodeploy.py sets both. Empty: photos_find and photos_bring say so.
PHOTOS_DOOR_URL = os.environ.get("PHOTOS_DOOR_URL", "").strip().rstrip("/")
PHOTOS_DOOR_TOKEN = os.environ.get("PHOTOS_DOOR_TOKEN", "").strip()

# Where a person opens Immich, for the links that are handed out. Empty: the external
# domain set in Immich, else my.immich.app, Immich's own redirect to a person's server.
IMMICH_WEB_URL = os.environ.get("IMMICH_WEB_URL", "").strip().rstrip("/")

# Names the host in the "Immich is unreachable" message. A self-hosted library is
# usually down because the machine under it is off, and an agent that can name that
# machine gives its user something to act on instead of a stack trace.
IMMICH_HOST_HINT = os.environ.get("IMMICH_HOST_HINT", "").strip()

# Immich's own "preview" rendition is already JPEG at roughly 1440px on the long edge.
# Serving from it means this server never has to decode HEIC at all — no libheif, no
# pillow-heif, no surprises when Immich changes its storage format.
PREVIEW_LONG_EDGE = 1440

if not IMMICH_API_KEY:
    raise SystemExit("IMMICH_API_KEY is not set. Refusing to start.")
if not MCP_BEARER_TOKEN:
    raise SystemExit("MCP_BEARER_TOKEN is not set. Refusing to start an unauthenticated tunnel.")

PORT = int(os.environ.get("PORT", "3000"))


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _digest(entry: str) -> str:
    """The SHA-256 of a caller's token, which the setting holds as it is or as
    sha256:HEX. With the second, this machine never has the token."""
    return entry[len("sha256:"):] if entry.startswith("sha256:") else _sha256(entry)


def _caller_tokens(setting: str) -> Dict[str, str]:
    """{caller: token} from "name=token,name=token".

    An entry that cannot be honoured stops the start, and is named by its
    position: anything that sits in this setting may be a secret."""
    callers: Dict[str, str] = {}
    entries = [e.strip() for e in setting.split(",") if e.strip()]
    for at, entry in enumerate(entries, start=1):
        name, _, token = entry.partition("=")
        name, token = name.strip(), token.strip()
        if not (name and token):
            raise SystemExit(f"MCP_CALLER_TOKENS: entry {at} is not name=token.")
        if name in callers:
            raise SystemExit(f"MCP_CALLER_TOKENS: entry {at} repeats a caller's name.")
        if not re.fullmatch(r"[!-~]+", token):
            raise SystemExit(f"MCP_CALLER_TOKENS: the token of entry {at} has a character that "
                             "cannot travel in a header. Use letters and digits.")
        if token.startswith("sha256:") and not re.fullmatch(r"sha256:[0-9a-f]{64}", token):
            raise SystemExit(f"MCP_CALLER_TOKENS: entry {at} starts with sha256: and is not "
                             "followed by 64 small hex digits.")
        if _digest(token) in map(_digest, callers.values()):
            raise SystemExit(f"MCP_CALLER_TOKENS: entry {at} has another caller's token, so "
                             "neither could be revoked alone.")
        if _digest(token) == _sha256(MCP_BEARER_TOKEN):
            raise SystemExit(f"MCP_CALLER_TOKENS: entry {at} is MCP_BEARER_TOKEN, which opens "
                             "the main port. Give the caller a token of its own.")
        callers[name] = token
    return callers


def _private_port(setting: str) -> int:
    if not (setting.isascii() and setting.isdigit() and 0 < int(setting) < 65536):
        raise SystemExit("MCP_CALLER_TOKENS is set, so MCP_PRIVATE_PORT must be a port number.")
    if int(setting) == PORT:
        raise SystemExit("MCP_PRIVATE_PORT must differ from PORT, the main listener's.")
    return int(setting)


CALLER_TOKENS = _caller_tokens(os.environ.get("MCP_CALLER_TOKENS", ""))
PRIVATE_PORT = (_private_port(os.environ.get("MCP_PRIVATE_PORT", "").strip())
                if CALLER_TOKENS else None)

# Claude Duet's key. A caller's, but it comes in through the public listener, and as ?token=:
# claude.ai's connector form has no field for a header.
DUET = "duet"


def _duet_token(token: str) -> str:
    if not token:
        return ""
    if not re.fullmatch(r"[!-~]+", token) or token.startswith("sha256:"):
        raise SystemExit("MCP_DUET_TOKEN must be the token itself, of letters and digits.")
    if token == MCP_BEARER_TOKEN:
        raise SystemExit("MCP_DUET_TOKEN is MCP_BEARER_TOKEN, which opens every tool. Give duet "
                         "a token of its own.")
    if _sha256(token) in map(_digest, CALLER_TOKENS.values()):
        raise SystemExit("MCP_DUET_TOKEN is another caller's token, so neither could be revoked "
                         "alone.")
    return token


if DUET in CALLER_TOKENS:
    raise SystemExit("MCP_CALLER_TOKENS names duet, whose key is MCP_DUET_TOKEN.")
DUET_TOKEN = _duet_token(os.environ.get("MCP_DUET_TOKEN", "").strip())

# Endpoint at /mcp to match the convention every other MCP server uses, so the same
# probe scripts and connector config work against either implementation.
#
# DNS-rebinding protection is disabled deliberately. It rejects any Host header not on
# an allowlist, which breaks every legitimate caller here: other containers reach this
# as `immich-mcp-ro:3001`, the Tailscale Funnel presents the public `.ts.net` name, and
# local probes use `localhost`. Nothing is lost by turning it off, because the bearer
# token below is what actually gates access - and unlike a Host header, an attacker
# cannot set it.
_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

# The one path that serves MCP. Everything else on this server is a 404 - see the
# note above BearerAuth for why that is load-bearing and not merely tidy.
MCP_PATH = "/mcp"

_TRANSPORT = {"stateless_http": True, "json_response": True,
              "streamable_http_path": MCP_PATH, "transport_security": _security}



class MainMCP(FastMCP):
    """The server behind the main listener. A call with duet's key is served by caller_mcp."""

    async def list_tools(self) -> Any:
        if _caller_name.get() == DUET:
            return await caller_mcp.list_tools()
        return await super().list_tools()

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        if _caller_name.get() == DUET:
            return await caller_mcp.call_tool(name, arguments)
        return await super().call_tool(name, arguments)


mcp = MainMCP("immich_mcp", **_TRANSPORT)

# The most a caller token gets: the long edge of an image, and the p of a clip.
# immich_get_original and immich_download_ticket are the ways past them.
CALLER_LONG_EDGE = 1600
CALLER_CLIP_P = 720
_for_a_caller: contextvars.ContextVar[bool] = contextvars.ContextVar("for_a_caller", default=False)
# Whose key the call came in with, for the ledger.
MAIN_PORT = "main port"
_caller_name: contextvars.ContextVar[str] = contextvars.ContextVar("caller_name", default=MAIN_PORT)


def _capped(asked: int, most: int) -> int:
    """`asked`, held to `most` when the call came in with a caller token."""
    return min(asked, most) if _for_a_caller.get() else asked


def _on_private() -> bool:
    """Whether a ticket is for the private listener: every caller but duet calls there."""
    return _for_a_caller.get() and _caller_name.get() != DUET

# --------------------------------------------------------------------------- helpers


class AssetOrder(str, Enum):
    NEWEST = "newest"
    OLDEST = "oldest"


class ImmichDown(Exception):
    """Immich did not answer at all — almost always a powered-off desktop."""


def _headers() -> Dict[str, str]:
    return {"x-api-key": IMMICH_API_KEY, "Accept": "application/json"}


async def _request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    url = f"{IMMICH_URL}{path}"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            resp = await client.request(method, url, headers=_headers(), **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
        raise ImmichDown(str(exc)) from exc
    resp.raise_for_status()
    return resp


async def _get_json(path: str, **kwargs: Any) -> Any:
    return (await _request("GET", path, **kwargs)).json()


async def _post_json(path: str, payload: Dict[str, Any]) -> Any:
    return (await _request("POST", path, json=payload)).json()


def _error(exc: Exception) -> str:
    """One place that turns exceptions into something an agent can act on."""
    if isinstance(exc, (SearchRefused, folders.Refused)):
        return str(exc)
    if isinstance(exc, ImmichDown):
        where = (
            f"Check that {IMMICH_HOST_HINT} is powered on and that Docker is running."
            if IMMICH_HOST_HINT
            else "Check that the machine hosting Immich is powered on and that Immich is running."
        )
        return (
            "Immich is not responding — the machine hosting it may be off. "
            "Nothing is wrong with this connector; the photo library itself is "
            f"unreachable. {where}"
        )
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 401:
            return "Immich rejected the API key. It may have been revoked or regenerated."
        if code == 403:
            return "The API key lacks permission for this operation."
        if code == 404:
            return "No such album or asset in Immich. The id may be stale — re-list to get current ids."
        return f"Immich returned HTTP {code}."
    return f"Unexpected {type(exc).__name__}: {exc}"


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_iso(utc_value: Optional[str], local_value: Optional[str]) -> Optional[str]:
    """Turn Immich's pair of timestamps into one honest local-time string.

    Immich stores two times per asset: fileCreatedAt, the real UTC instant, and
    localDateTime, the wall-clock time where the shutter actually fired. The second
    is the one a person means by "when was this taken" — a meal photographed at
    13:15 in Israel is 10:15Z, and an assistant that reports the UTC value logs
    lunch at breakfast.

    Immich serves localDateTime with a Z suffix, which is a lie: the value is wall
    clock, not UTC. Differencing the two recovers the true offset, so this returns
    a correct ISO 8601 string like 2026-08-23T13:15:29.276+03:00 rather than
    passing on a naive time or a mislabelled one.

    Deriving the offset per asset beats a configured server timezone, because it
    stays right for photographs taken in another country.
    """
    utc_dt = _parse_ts(utc_value)
    local_dt = _parse_ts(local_value)
    if utc_dt is None or local_dt is None:
        return None
    naive_local = local_dt.replace(tzinfo=None)
    naive_utc = utc_dt.replace(tzinfo=None)
    # Offsets are whole minutes; rounding absorbs sub-second noise between the two.
    minutes = round((naive_local - naive_utc).total_seconds() / 60)
    if abs(minutes) > 18 * 60:  # beyond any real UTC offset - do not invent one
        return None
    if minutes == 0:
        # Immich falls back to UTC when a file carries no timezone - true of
        # screenshots, forwarded images and many videos - and that is
        # indistinguishable from a photograph genuinely taken at UTC+0. Returning
        # None sends the caller to taken_at, which is explicitly marked UTC, rather
        # than handing over a local time that is confidently wrong by the offset.
        # Being unhelpful about 9% of a library beats being wrong about it.
        return None
    return naive_local.replace(tzinfo=timezone(timedelta(minutes=minutes))).isoformat()


def _days_ago(value: Optional[str]) -> Optional[int]:
    ts = _parse_ts(value)
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - ts).days)


async def _album_assets(album_id: str) -> List[Dict[str, Any]]:
    """Immich v3 dropped the assets array from GET /api/albums/<id>; search is the way."""
    data = await _post_json("/api/search/metadata", {"albumIds": [album_id], "size": 1000,
                                                       # the place comes from exif (#3)
                                                       "withExif": True})
    return (data.get("assets") or {}).get("items") or []


def _place(exif: Dict[str, Any]) -> Dict[str, Any]:
    """Where it was taken, as Immich read it: the GPS and its own reverse
    geocoding. All null when the file carries no position (a screenshot, an
    image forwarded on WhatsApp) - never guessed from anything else (#3)."""
    return {
        "city": exif.get("city"),
        "state": exif.get("state"),
        "country": exif.get("country"),
        "latitude": exif.get("latitude"),
        "longitude": exif.get("longitude"),
    }


def _summarise(asset: Dict[str, Any]) -> Dict[str, Any]:
    taken = asset.get("fileCreatedAt")
    return {
        "asset_id": asset.get("id"),
        "filename": asset.get("originalFileName"),
        "taken_at": taken,
        # The local wall-clock time is what a person means by "when". Both are
        # returned so the UTC instant stays available for ordering and arithmetic.
        "taken_at_local": _local_iso(taken, asset.get("localDateTime")),
        "days_ago": _days_ago(taken),
        "type": "video" if asset.get("type") == "VIDEO" else "image",
        "is_favorite": bool(asset.get("isFavorite")),
        **_place(asset.get("exifInfo") or {}),
    }


# ----------------------------------------------------------------------- video

# How many frames is right depends on the clip and on the question being asked, so
# the caller decides. What is actually scarce is not frame *count* but total area:
# 32 frames at 256px cost a third of 4 frames at 1440px. The limit is therefore a
# pixel budget, and the count ceiling below exists only to stop a runaway request,
# not to express a preference about how many frames are appropriate.
#
# Vision cost in tokens is roughly width * height / 750, so the default 24 MP
# budget is about 32k tokens: 64 frames at 768px, or 20 at 1440px.
MAX_VIDEO_FRAMES = 64
VIDEO_FRAME_BUDGET_MP = float(os.environ.get("MCP_VIDEO_FRAME_BUDGET_MP", "24"))

# Frames are decoded from the original file, commonly 4K, so the 1440px ceiling
# that applies to photographs - the size of Immich's own preview rendition - is
# not a real limit here.
VIDEO_MAX_LONG_EDGE = 1920

# Past this much drift between the requested and the delivered moment, the frame
# is labelled rather than silently mislabelled. Reasoning about *when* something
# happened from a frame stamped with a time it does not show is worse than having
# no frame at all.
SEEK_DRIFT_TOLERANCE = 0.2

# A clip comes back as one embedded resource, base64 inside the JSON answer, so
# its size is the size of the answer. The cap is on the encoded file, and the
# refusal names a height that would fit (immich-mcp#3).
VIDEO_CLIP_MAX_MB = float(os.environ.get("MCP_VIDEO_CLIP_MAX_MB", "20"))

# showinfo prints one of these per decoded frame, on stderr.
_PTS_RE = re.compile(r"pts_time:\s*([0-9]+\.?[0-9]*)")


class FFmpegMissing(Exception):
    """ffmpeg/ffprobe are absent - the image was built without them."""


def _video_url(asset_id: str, source: str) -> str:
    tail = "original" if source == "original" else "video/playback"
    return f"{IMMICH_URL}/api/assets/{asset_id}/{tail}"


def _ff_headers() -> str:
    """ffmpeg wants CRLF-terminated header lines."""
    return f"x-api-key: {IMMICH_API_KEY}\r\n"


async def _run(cmd: List[str], timeout: float = 180.0):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        raise FFmpegMissing(str(exc)) from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out, err


def _fraction(value: Optional[str]) -> Optional[float]:
    """ffprobe reports frame rates as '30000/1001'."""
    try:
        num, _, den = (value or "").partition("/")
        d = float(den or 1)
        return round(float(num) / d, 3) if d else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


async def _probe_video(asset_id: str) -> Dict[str, Any]:
    """Read duration, fps, rotation and audio presence straight from the container.

    Immich reports only a duration for videos and leaves exifInfo empty, so the
    fields needed to choose sensible timestamps have to come from the file.
    """
    code, out, err = await _run(
        [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams",
            "-headers", _ff_headers(),
            _video_url(asset_id, "original"),
        ],
        timeout=90.0,
    )
    if code != 0:
        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or "ffprobe failed")

    data = json.loads(out or b"{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})

    # Rotation lives in side data on modern files and in a tag on older ones.
    rotation = None
    for sd in video.get("side_data_list") or []:
        if sd.get("rotation") is not None:
            rotation = sd["rotation"]
    if rotation is None:
        try:
            rotation = int((video.get("tags") or {}).get("rotate"))
        except (TypeError, ValueError):
            rotation = None

    duration = (data.get("format") or {}).get("duration") or video.get("duration")
    return {
        "duration_seconds": round(float(duration), 3) if duration else None,
        "fps": _fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")),
        "rotation": int(rotation) if rotation is not None else 0,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "width": video.get("width"),
        "height": video.get("height"),
        "codec": video.get("codec_name"),
    }


async def _extract_frame(asset_id: str, at: float, max_dimension: int, source: str):
    """Decode one frame and return (jpeg_bytes, actual_pts, width, height).

    -ss before -i seeks by keyframe index, which is fast but can land seconds
    early on phone video; -accurate_seek makes ffmpeg decode forward from that
    keyframe to the requested moment, keeping the speed and losing the lie.
    -copyts then leaves timestamps on the source timeline so showinfo reports
    where the frame really came from, which is what gets reported back.
    Rotation is left to ffmpeg's default autorotate, which is on: phone video
    stores a rotation flag rather than rotated pixels, and an unrotated frame
    wastes the budget on letterboxing. It is not passed explicitly because
    -autorotate is a boolean flag, so "-autorotate 1" makes ffmpeg read the 1 as
    an output filename. The returned width and height are the proof it applied.
    """
    scale = (
        f"scale='min(iw,{max_dimension})':'min(ih,{max_dimension})'"
        ":force_original_aspect_ratio=decrease"
    )
    code, out, err = await _run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
            "-accurate_seek", "-ss", f"{at:.3f}", "-copyts",
            "-headers", _ff_headers(),
            "-i", _video_url(asset_id, source),
            "-frames:v", "1",
            "-vf", f"showinfo,{scale}",
            "-f", "image2", "-c:v", "png", "pipe:1",
        ]
    )
    if code != 0 or not out:
        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or "no frame decoded")

    stderr = (err or b"").decode(errors="replace")
    match = _PTS_RE.search(stderr)
    actual = round(float(match.group(1)), 3) if match else None

    # ffmpeg emits PNG so the single lossy encode happens here, at a known quality,
    # rather than compounding with an intermediate JPEG.
    img = PILImage.open(io.BytesIO(out))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue(), actual, img.width, img.height


# --------------------------------------------------------------------------- inputs


class ListAlbumsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListAssetsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    album_id: str = Field(..., description="Album id from immich_list_albums.", min_length=1)
    limit: int = Field(default=20, description="Maximum assets to return.", ge=1, le=200)
    offset: int = Field(default=0, description="Assets to skip, for pagination.", ge=0)
    order: AssetOrder = Field(
        default=AssetOrder.NEWEST,
        description="'newest' or 'oldest' by capture date. Use 'oldest' to walk a subject's history forwards.",
    )


class GetImageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    asset_id: str = Field(..., description="Asset id from immich_list_assets.", min_length=1)
    max_dimension: int = Field(
        default=1024,
        description=(
            "Longest edge in pixels. 1024 is ample for most visual judgements; larger "
            f"values are capped at {PREVIEW_LONG_EDGE}, the size of Immich's own preview."
        ),
        ge=128,
        le=PREVIEW_LONG_EDGE,
    )


class AssetMetadataInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    asset_id: str = Field(..., description="Asset id from immich_list_assets.", min_length=1)


# --------------------------------------------------------------------------- tools


@mcp.tool(
    name="immich_list_albums",
    annotations={
        "title": "List Immich albums",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_list_albums() -> str:
    """List every album in the Immich library.

    Start here. Album ids from this call feed immich_list_assets.

    Returns:
        str: JSON with schema
        {
          "count": int,
          "albums": [
            {"album_id": str, "name": str, "asset_count": int,
             "most_recent_asset_at": str|null, "most_recent_asset_at_local": str|null,
             "most_recent_days_ago": int|null}
          most_recent_asset_at is the newest asset's real capture time, not the
          album's date-only endDate, so albums added to on the same day still sort
          correctly against each other. The _local variant carries the wall-clock
          time and may be null when the timezone is unknown.
          ]
        }
        On failure, a plain-language sentence beginning "Immich is not responding"
        or "Immich returned HTTP ...".
    """
    try:
        albums = await _get_json("/api/albums")

        # An album's endDate is date-only - 2026-08-23T00:00:00.000Z - so using it
        # throws away the time and makes everything added today look equally recent.
        # The newest asset's real timestamp needs a search per album, so they run
        # concurrently, bounded so a large library does not open a hundred sockets.
        gate = asyncio.Semaphore(8)

        async def newest(album: Dict[str, Any]) -> Dict[str, Any]:
            if not album.get("assetCount"):
                return {}
            async with gate:
                try:
                    data = await _post_json(
                        "/api/search/metadata",
                        {"albumIds": [album.get("id")], "size": 1, "order": "desc"},
                    )
                except Exception:  # noqa: BLE001 - one album must not lose the list
                    return {}
            items = (data.get("assets") or {}).get("items") or []
            return items[0] if items else {}

        latest = await asyncio.gather(*(newest(a) for a in albums))

        rows = []
        for album, item in zip(albums, latest):
            # Fall back to the date-only endDate rather than reporting nothing.
            at = item.get("fileCreatedAt") or album.get("endDate")
            rows.append({
                "album_id": album.get("id"),
                "name": album.get("albumName"),
                "asset_count": album.get("assetCount", 0),
                "most_recent_asset_at": at,
                "most_recent_asset_at_local": _local_iso(at, item.get("localDateTime")),
                "most_recent_days_ago": _days_ago(at),
            })
        rows.sort(key=lambda r: r["name"] or "")
        return json.dumps({"count": len(rows), "albums": rows}, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001 - surfaced as an agent-readable string
        return _error(exc)


@mcp.tool(
    name="immich_list_assets",
    annotations={
        "title": "List assets in an Immich album",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_list_assets(
    album_id: Annotated[str, Field(description="Album id from immich_list_albums.")],
    limit: Annotated[int, Field(description="Max assets to return (1-200).", ge=1, le=200)] = 20,
    offset: Annotated[int, Field(description="Assets to skip, for pagination.", ge=0)] = 0,
    order: Annotated[AssetOrder, Field(description="newest or oldest by capture date.")] = AssetOrder.NEWEST,
) -> str:
    """List the photographs in one album, newest or oldest first.

    Each entry carries days_ago so comparisons across dates need no arithmetic.
    Videos appear here with type "video"; immich_get_image cannot render them.

    Returns:
        str: JSON with schema
        {
          "album_id": str, "total": int, "count": int, "offset": int,
          "has_more": bool, "next_offset": int|null,
          "assets": [
            {"asset_id": str, "filename": str, "taken_at": str,
             "taken_at_local": str|null, "days_ago": int, "type": "image"|"video",
             "city", "state", "country": str|null, "latitude", "longitude": float|null}
          The place is null when the file has no position (screenshots, forwards).
          taken_at is UTC. taken_at_local is the wall-clock time where the photograph
          was taken, with its real offset - prefer it when reporting *when* something
          happened. It is null when Immich has no timezone for the asset (common for
          screenshots and some videos); in that case use taken_at and say it is UTC.
          ]
        }
    """
    try:
        items = await _album_assets(album_id)
        items.sort(
            key=lambda a: _parse_ts(a.get("fileCreatedAt")) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=(order == AssetOrder.NEWEST),
        )
        total = len(items)
        page = items[offset : offset + limit]
        consumed = offset + len(page)
        return json.dumps(
            {
                "album_id": album_id,
                "total": total,
                "count": len(page),
                "offset": offset,
                "has_more": consumed < total,
                "next_offset": consumed if consumed < total else None,
                "assets": [_summarise(a) for a in page],
            },
            ensure_ascii=False,
            indent=1,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="immich_get_image",
    annotations={
        "title": "Fetch an Immich photo as an image",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_image(
    asset_id: Annotated[str, Field(description="Asset id from immich_list_assets.")],
    max_dimension: Annotated[int, Field(description="Longest edge in px (128-1440).", ge=128, le=1440)] = 1024,
) -> list:
    """Fetch one photograph as an actual image, resized and JPEG-encoded.

    This is the tool that lets Claude see rather than be told. The capture date
    travels in the accompanying text so the picture is never undated.

    Sourced from Immich's preview rendition, which is already JPEG — the original
    HEIC is never touched.

    Returns:
        list: [TextContent describing the asset and its capture date, ImageContent]
        On failure, a single TextContent explaining what went wrong.
    """
    try:
        meta = await _asset(asset_id)
        if meta.get("type") == "VIDEO":
            return [
                TextContent(
                    type="text",
                    text=(
                        f"{meta.get('originalFileName')} is a video, and this tool returns "
                        "still images only — extracting a frame is not supported. Use "
                        "immich_list_assets to find a photograph in the same album instead."
                    ),
                )
            ]

        resp = await _request(
            "GET", f"/api/assets/{asset_id}/thumbnail", params={"size": "preview"}
        )
        img = PILImage.open(io.BytesIO(resp.content))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail((max_dimension, max_dimension), PILImage.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        payload = buf.getvalue()

        taken = meta.get("fileCreatedAt")
        local = _local_iso(taken, meta.get("localDateTime"))
        ago = _days_ago(taken)

        return [
            TextContent(
                type="text",
                text=(
                    f"{meta.get('originalFileName')} — taken {local or taken}"
                    + (f" (local time; {taken} UTC)" if local else "")
                    + (f", {ago} days ago" if ago is not None else "")
                    + f", shown at {img.width}x{img.height}."
                ),
            ),
            ImageContent(
                type="image",
                data=base64.b64encode(payload).decode("ascii"),
                mimeType="image/jpeg",
            ),
        ]
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


@mcp.tool(
    name="immich_get_asset_metadata",
    annotations={
        "title": "Get Immich asset metadata",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_asset_metadata(
    asset_id: Annotated[str, Field(description="Asset id from immich_list_assets.")],
) -> str:
    """Get one asset's date, dimensions, size, people and albums without fetching pixels.

    Use when the date or size is all that is needed — it costs a fraction of
    immich_get_image.

    Returns:
        str: JSON with schema
        {
          "asset_id": str, "filename": str, "type": "image"|"video",
          "taken_at": str, "taken_at_local": str|null, "timezone": str|null,
          "days_ago": int, "mime_type": str,
          "width": int|null, "height": int|null, "file_size_bytes": int|null,
          "camera": str|null, "city", "state", "country": str|null,
          "latitude", "longitude": float|null,
          "is_favorite": bool,
          "people": [{"person_id": str, "name": str|null}],
          "albums": [{"album_id": str, "name": str}]
        }
    """
    try:
        meta = await _asset(asset_id)
        exif = meta.get("exifInfo") or {}
        try:
            albums = await _get_json("/api/albums", params={"assetId": asset_id})
        except Exception:  # noqa: BLE001 - album membership is a nicety, not the point
            albums = []
        taken = meta.get("fileCreatedAt")
        is_video = meta.get("type") == "VIDEO"
        payload: Dict[str, Any] = {
            "asset_id": meta.get("id"),
            "filename": meta.get("originalFileName"),
            "type": "video" if is_video else "image",
            "taken_at": taken,
            "taken_at_local": _local_iso(taken, meta.get("localDateTime")),
            # Immich's own reading of the capture timezone. "UTC" here usually means
            # it found none rather than that the shutter fired at Greenwich.
            "timezone": exif.get("timeZone"),
            "days_ago": _days_ago(taken),
            "mime_type": meta.get("originalMimeType"),
            "width": exif.get("exifImageWidth"),
            "height": exif.get("exifImageHeight"),
            "file_size_bytes": exif.get("fileSizeInByte"),
            "camera": exif.get("model"),
            **_place(exif),
            "is_favorite": bool(meta.get("isFavorite")),
            # A face Immich grouped and nobody named has an empty name.
            "people": [{"person_id": p.get("id"), "name": p.get("name") or None}
                       for p in meta.get("people") or []],
            "albums": [{"album_id": a.get("id"), "name": a.get("albumName")} for a in albums],
        }

        # Immich reports a duration for videos and leaves exifInfo empty, so fps,
        # rotation and audio have to be read out of the container itself. Without
        # duration here, immich_get_video_frames would have to burn a call just to
        # discover how long the clip is before it could choose timestamps.
        if is_video:
            try:
                probe = await _probe_video(asset_id)
                payload["video"] = probe
                payload["width"] = payload["width"] or probe.get("width")
                payload["height"] = payload["height"] or probe.get("height")
                payload["next"] = (
                    "Use immich_get_video_transcript for what is said (when has_audio), and "
                    "immich_get_video_frames with count=6 for an overview of what is shown, "
                    "then explicit timestamps to narrow in."
                )
            except FFmpegMissing:
                payload["video"] = {
                    "error": "ffmpeg is not installed in this container; rebuild the image.",
                    "duration_seconds": round(meta["duration"] / 1000, 3)
                    if isinstance(meta.get("duration"), (int, float)) else None,
                }
            except Exception as exc:  # noqa: BLE001 - metadata is still worth returning
                payload["video"] = {"error": f"could not probe the file: {exc}"}

        return json.dumps(payload, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="immich_list_unfiled_assets",
    annotations={
        "title": "List Immich photos not in any album",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_list_unfiled_assets(
    limit: Annotated[int, Field(description="Max assets to return (1-200).", ge=1, le=200)] = 20,
    offset: Annotated[int, Field(description="Assets to skip, for pagination.", ge=0)] = 0,
    order: Annotated[AssetOrder, Field(description="newest or oldest by capture date.")] = AssetOrder.NEWEST,
) -> str:
    """List photographs in the library that are not in any album yet - the inbox.

    This is where a phone's automatic backup leaves things, so it answers "what is
    new and unsorted?" - a question the album-based tools cannot ask.

    The intended loop: read this list, call immich_get_image on each entry to see
    what it actually is, then immich_add_to_album to file it. Pass a small
    max_dimension to immich_get_image while sorting; recognising a subject needs a
    fraction of the detail a full-size fetch returns.

    Returns:
        str: JSON with schema
        {
          "total": int, "count": int, "offset": int,
          "has_more": bool, "next_offset": int|null,
          "assets": [
            {"asset_id": str, "filename": str, "taken_at": str,
             "taken_at_local": str|null, "days_ago": int, "type": "image"|"video"}
          taken_at is UTC. taken_at_local is the wall-clock time where the photograph
          was taken, with its real offset - prefer it when reporting *when* something
          happened. It is null when Immich has no timezone for the asset (common for
          screenshots and some videos); in that case use taken_at and say it is UTC.
          ]
        }
        An empty list means everything in the library has been filed.
    """
    try:
        # isNotInAlbum is Immich's own filter, so the "is it filed?" question is
        # answered by the database rather than by listing every album and
        # subtracting - which would be O(albums) requests and race with uploads.
        data = await _post_json("/api/search/metadata", {"isNotInAlbum": True, "size": 1000})
        items = (data.get("assets") or {}).get("items") or []
        items.sort(
            key=lambda a: _parse_ts(a.get("fileCreatedAt")) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=(order == AssetOrder.NEWEST),
        )
        total = len(items)
        page = items[offset : offset + limit]
        consumed = offset + len(page)
        return json.dumps(
            {
                "total": total,
                "count": len(page),
                "offset": offset,
                "has_more": consumed < total,
                "next_offset": consumed if consumed < total else None,
                "assets": [_summarise(a) for a in page],
            },
            ensure_ascii=False,
            indent=1,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="immich_get_video_frames",
    annotations={
        "title": "Extract still frames from an Immich video",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_video_frames(
    asset_id: Annotated[str, Field(description="Video asset id from immich_list_assets.")],
    timestamps: Annotated[Optional[List[float]], Field(
        description="Explicit moments in seconds. Use when you know where to look. "
                    "Mutually exclusive with count."
    )] = None,
    count: Annotated[Optional[int], Field(
        description="Sample N frames evenly instead of naming moments. Combine with "
                    "start_seconds/end_seconds to sample a window rather than the whole clip.",
        ge=1, le=MAX_VIDEO_FRAMES,
    )] = None,
    start_seconds: Annotated[Optional[float], Field(
        description="With count: sample from here instead of the start of the clip.", ge=0
    )] = None,
    end_seconds: Annotated[Optional[float], Field(
        description="With count: sample up to here instead of the end of the clip.", ge=0
    )] = None,
    max_dimension: Annotated[int, Field(
        description="Longest edge in px. Lower is dramatically cheaper — cost scales with "
                    "area, so 384px costs a quarter of 768px.",
        ge=64, le=VIDEO_MAX_LONG_EDGE,
    )] = 768,
) -> list:
    """Decode still frames from a video at moments you choose, returned as images.

    Video cannot be played through this interface, but stills answer most questions
    about a clip: what happens in it and when, what changed, in what order, how
    something moved, what a scene contained at a given moment.

    Choose the parameters to fit the question — they are knobs, not ceremony:

    - Unknown clip, no idea what is in it: count=8 for an overview, then narrow.
    - Something happens near a known moment: timestamps=[9.5, 10, 10.5, 11].
    - A long video where one stretch matters: count=20, start_seconds=120,
      end_seconds=150 samples that window densely and ignores the rest.
    - Scanning for when something appears: many small frames beat few large ones.
      count=48 at max_dimension=320 costs less than count=8 at max_dimension=768.
    - Reading fine detail — texture, text, a small object: fewer frames, larger.
      timestamps=[12.4], max_dimension=1440.

    Cost scales with total area, not with frame count, and is bounded by a pixel
    budget rather than an arbitrary frame limit. If a request exceeds the budget the
    error says what would fit, so trade resolution against frame count freely.

    Iterative narrowing is the intended pattern: sample coarsely, see roughly where
    something changes, then re-request that interval closely. It works because the
    timestamp reported for each frame is the one actually decoded, not the one asked
    for; drift beyond 0.2s is stated explicitly on the frame.

    For still photographs use immich_get_image. Call immich_get_asset_metadata first
    if you need the duration before choosing where to look.

    Returns:
        list: per frame in ascending time order, a TextContent giving the frame index
        and its true timestamp, then an ImageContent (JPEG); finally a TextContent
        with the duration, fps, capture date and the rendition decoded.
        On failure, a single TextContent explaining why.
    """
    try:
        max_dimension = _capped(max_dimension, CALLER_LONG_EDGE)
        if (timestamps is None) == (count is None):
            return [TextContent(type="text", text=(
                "Pass exactly one of timestamps or count. Use count to sample a clip you "
                "have not seen yet; use timestamps once you know where to look."
            ))]

        meta = await _asset(asset_id)
        if meta.get("type") != "VIDEO":
            return [TextContent(type="text", text=(
                f"{meta.get('originalFileName')} is an image, not a video. "
                "Use immich_get_image for still photographs; this tool decodes video only."
            ))]

        probe = await _probe_video(asset_id)
        duration = probe.get("duration_seconds")

        if timestamps is not None:
            if not timestamps:
                return [TextContent(type="text", text="timestamps was empty — pass at least one.")]
            if len(timestamps) > MAX_VIDEO_FRAMES:
                return [TextContent(type="text", text=(
                    f"{len(timestamps)} timestamps requested; {MAX_VIDEO_FRAMES} is the ceiling "
                    "per call. Split the range across two calls."
                ))]
            wanted = sorted(float(t) for t in timestamps)
            if wanted[0] < 0:
                return [TextContent(type="text", text="Timestamps must be zero or greater.")]
            if duration and wanted[-1] > duration:
                return [TextContent(type="text", text=(
                    f"Timestamp {wanted[-1]:.2f}s is past the end of this {duration:.2f}s clip."
                ))]
        else:
            if not duration and (start_seconds is None or end_seconds is None):
                return [TextContent(type="text", text=(
                    "The duration of this clip could not be read, so evenly spaced frames "
                    "cannot be placed. Pass explicit timestamps, or a start_seconds and "
                    "end_seconds window."
                ))]
            lo = float(start_seconds) if start_seconds is not None else 0.0
            # Stop fractionally short of the end: the final frame is where a decode is
            # most likely to fall off the end of the file.
            hi = float(end_seconds) if end_seconds is not None else (duration or 0.0) * 0.98
            if duration:
                hi = min(hi, duration * 0.999)
            if hi <= lo:
                return [TextContent(type="text", text=(
                    f"The window is empty: start {lo:.2f}s is not before end {hi:.2f}s."
                ))]
            wanted = ([round(lo, 3)] if count == 1
                      else [round(lo + (hi - lo) * i / (count - 1), 3) for i in range(count)])

        # Budget by area. The frame returned is the source scaled to fit inside a
        # max_dimension box, and rotation metadata swaps the axes before that.
        src_w, src_h = probe.get("width") or 0, probe.get("height") or 0
        if abs(int(probe.get("rotation") or 0)) in (90, 270):
            src_w, src_h = src_h, src_w
        if src_w and src_h:
            fit = min(1.0, max_dimension / max(src_w, src_h))
            per_frame = (src_w * fit) * (src_h * fit)
            total_mp = per_frame * len(wanted) / 1_000_000
            if total_mp > VIDEO_FRAME_BUDGET_MP:
                affordable = max(1, int(VIDEO_FRAME_BUDGET_MP * 1_000_000 // per_frame))
                fits_dim = int(max_dimension * (VIDEO_FRAME_BUDGET_MP / total_mp) ** 0.5)
                return [TextContent(type="text", text=(
                    f"{len(wanted)} frames at {max_dimension}px is about {total_mp:.1f} "
                    f"megapixels (~{total_mp * 1_000_000 / 750 / 1000:.0f}k vision tokens), over "
                    f"the {VIDEO_FRAME_BUDGET_MP:.0f} MP budget for one call. Either "
                    f"{affordable} frames at {max_dimension}px, or all {len(wanted)} at "
                    f"max_dimension={fits_dim}. Cost scales with area, so halving the "
                    "dimension buys four times the frames."
                ))]

        out: List[Any] = []
        drifted = 0
        for index, at in enumerate(wanted, start=1):
            try:
                jpeg, actual, width, height = await _extract_frame(
                    asset_id, at, max_dimension, "original"
                )
            except FFmpegMissing:
                return [TextContent(type="text", text=(
                    "ffmpeg is not installed in this container, so video frames cannot be "
                    "decoded. Rebuild the image — the Dockerfile installs it."
                ))]
            except Exception as exc:  # noqa: BLE001 - one bad frame must not lose the rest
                out.append(TextContent(type="text", text=(
                    f"Frame {index} of {len(wanted)} at {at:.2f}s could not be decoded: {exc}"
                )))
                continue

            shown = actual if actual is not None else at
            note = ""
            if actual is not None and abs(actual - at) > SEEK_DRIFT_TOLERANCE:
                drifted += 1
                note = (f" — NOTE: asked for {at:.2f}s, this frame is {actual:.2f}s "
                        f"({actual - at:+.2f}s); read the time on the frame, not the request")
            out.append(TextContent(type="text", text=(
                f"Frame {index} of {len(wanted)} — t={shown:.2f}s, {width}x{height}{note}"
            )))
            out.append(ImageContent(
                type="image", data=base64.b64encode(jpeg).decode("ascii"), mimeType="image/jpeg"
            ))

        taken = meta.get("fileCreatedAt")
        ago = _days_ago(taken)
        tail = f"{meta.get('originalFileName')}"
        tail += f" — {duration:.2f}s" if duration else ""
        tail += f", {probe.get('fps')} fps" if probe.get("fps") else ""
        filmed = _local_iso(taken, meta.get("localDateTime")) or taken
        tail += f", filmed {filmed}" + (f" ({ago} days ago)" if ago is not None else "")
        tail += ". Decoded from the original file, not a transcode."
        if probe.get("rotation"):
            tail += f" Rotation metadata of {probe['rotation']} degrees was applied."
        if drifted:
            tail += (f" {drifted} of {len(wanted)} frames landed more than "
                     f"{SEEK_DRIFT_TOLERANCE}s from the requested moment — see the notes above.")
        out.append(TextContent(type="text", text=tail))
        return out
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


@mcp.tool(
    name="immich_get_video_clip",
    annotations={
        "title": "Cut a playable clip, with its sound, out of an Immich video",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_video_clip(
    asset_id: Annotated[str, Field(description="Video asset id from immich_list_assets.")],
    start_seconds: Annotated[Optional[float], Field(
        description="Where the clip starts. Omit, with end_seconds, for the whole video.", ge=0
    )] = None,
    end_seconds: Annotated[Optional[float], Field(
        description="Where the clip ends. Omit for the end of the video.", ge=0
    )] = None,
    max_height: Annotated[int, Field(
        description="The p in 1080p: the SHORT edge, whichever way the video stands, so a "
                    "vertical phone video at 1080 comes back 1080 wide. Never upscaled.",
        ge=144, le=2160,
    )] = 1080,
    audio: Annotated[bool, Field(description="Keep the sound (AAC). False drops it.")] = True,
) -> list:
    """Return a window of a video as an mp4 FILE - H.264 and AAC, upright, with sound.

    This is for editing, not for looking: the clip arrives as an embedded resource
    (video/mp4), which a client can save to disk and hand to ffmpeg. To SEE what is
    in a video use immich_get_video_frames; to read what is said, the transcript.

    The rotation a phone stores as a flag is applied to the pixels, the same way
    the frames tool applies it, so a vertical greeting comes back standing up.

    The FILE is capped at MCP_VIDEO_CLIP_MAX_MB (20 by default); the answer that
    carries it, as base64, is about a third larger. Over the cap it
    refuses and says how big the clip was and what height would fit; a shorter
    window or a lower max_height is the way through.

    Returns:
        list: a TextContent describing the clip (window, size, dimensions, audio),
        then an EmbeddedResource whose blob is the mp4. On failure, a single
        TextContent explaining why.
    """
    import tempfile

    try:
        meta = await _asset(asset_id)
        if meta.get("type") != "VIDEO":
            return [TextContent(type="text", text=(
                f"{meta.get('originalFileName')} is an image, not a video. "
                "This tool cuts video only."
            ))]
        probe = await _probe_video(asset_id)
        duration = probe.get("duration_seconds")
        lo = float(start_seconds) if start_seconds is not None else 0.0
        hi = float(end_seconds) if end_seconds is not None else duration
        if hi is None:
            return [TextContent(type="text", text=(
                "The duration of this video could not be read, so pass end_seconds."
            ))]
        if duration:
            if lo >= duration:
                return [TextContent(type="text", text=(
                    f"start_seconds {lo:.2f} is past the end of this {duration:.2f}s video."
                ))]
            hi = min(hi, duration)
        if hi <= lo:
            return [TextContent(type="text", text=(
                f"The window is empty: start {lo:.2f}s is not before end {hi:.2f}s."
            ))]

        n = _capped(int(max_height), CALLER_CLIP_P)
        # The short edge is capped, after autorotate has stood the frame up. -2
        # keeps the other edge even, which H.264 in yuv420p requires.
        scale = (f"scale='if(lt(iw,ih),min(iw,{n}),-2)':'if(lt(iw,ih),-2,min(ih,{n}))'")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-accurate_seek", "-ss", f"{lo:.3f}",
                "-headers", _ff_headers(),
                "-i", _video_url(asset_id, "original"),
                "-t", f"{hi - lo:.3f}",
                "-vf", scale,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p",
            ]
            cmd += (["-c:a", "aac", "-b:a", "160k"] if audio and probe.get("has_audio")
                    else ["-an"])
            cmd += ["-movflags", "+faststart", "-y", path]
            try:
                code, _, err = await _run(cmd, timeout=600.0)
            except FFmpegMissing:
                return [TextContent(type="text", text=(
                    "ffmpeg is not installed in this container. Rebuild the image - the "
                    "Dockerfile installs it."
                ))]
            except asyncio.TimeoutError:
                return [TextContent(type="text", text=(
                    f"Cutting {hi - lo:.0f}s at {n}p took longer than ten minutes and was "
                    "stopped. Ask for a shorter window or a lower max_height."
                ))]
            if code != 0 or not os.path.exists(path):
                raise RuntimeError((err or b"").decode(errors="replace")[-300:]
                                   or "ffmpeg made no clip")
            size = os.path.getsize(path)
            code_p, out_p, _ = await _run([
                "ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", path
            ], timeout=60.0)
            streams = json.loads(out_p or b"{}").get("streams") or []
            v = next((s for s in streams if s.get("codec_type") == "video"), {})
            short = min(v.get("width") or n, v.get("height") or n)
            cap = VIDEO_CLIP_MAX_MB * 1024 * 1024
            if size > cap:
                # From the clip's real short edge, not the one asked for: a 720p
                # source asked at 1080 came out 720, and a suggestion above that
                # would make the same clip again.
                fits = max(144, int(short * (cap / size) ** 0.5 * 0.9) // 2 * 2)
                return [TextContent(type="text", text=(
                    f"This window ({hi - lo:.1f}s) is {size / 1048576:.1f} MB at {short}p, over "
                    f"the {VIDEO_CLIP_MAX_MB:g} MB cap. Try max_height={fits}, which should "
                    "come in under it but is not promised, or a shorter window and join "
                    "the pieces."
                ))]
            with open(path, "rb") as fh:
                data = fh.read()

        has_sound = any(s.get("codec_type") == "audio" for s in streams)
        name = os.path.splitext(meta.get("originalFileName") or asset_id)[0]
        uri = f"immich://asset/{asset_id}/clip-{lo:.2f}-{hi:.2f}.mp4"
        said = (f"{meta.get('originalFileName')}: {lo:.2f}s to {hi:.2f}s "
                f"({hi - lo:.2f}s), {v.get('width')}x{v.get('height')}, "
                f"{size / 1048576:.1f} MB, H.264"
                + (", AAC sound" if has_sound else
                   (", no sound (audio=false)" if not audio else ", no sound in the original"))
                + ".")
        if probe.get("rotation"):
            said += f" Rotation metadata of {probe['rotation']} degrees was applied."
        said += f" Suggested file name: {name}-{lo:.0f}-{hi:.0f}.mp4."
        return [
            TextContent(type="text", text=said),
            EmbeddedResource(type="resource", resource=BlobResourceContents(
                uri=uri, mimeType="video/mp4",
                blob=base64.b64encode(data).decode("ascii"),
            )),
        ]
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


# --------------------------------------------------------------------------- originals


async def _fetch_original(asset_id: str, cap: float) -> tuple:
    """(bytes, size, content type) of the stored file. Over `cap` the bytes are
    None, and the size is what Immich announced, or None."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            async with client.stream("GET", f"{IMMICH_URL}/api/assets/{asset_id}/original",
                                     headers=_headers()) as resp:
                resp.raise_for_status()
                kind = resp.headers.get("content-type", "").split(";")[0].strip()
                announced = resp.headers.get("content-length", "")
                if announced.isdigit() and int(announced) > cap:
                    return None, int(announced), kind
                data = bytearray()
                async for chunk in resp.aiter_bytes():
                    data += chunk
                    if len(data) > cap:
                        return None, None, kind
                return bytes(data), len(data), kind
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
        raise ImmichDown(str(exc)) from exc


async def _open_original(asset_id: str, **headers: str) -> tuple:
    """(client, response, size) of the stored file, its body not read yet. Whoever calls
    closes both, the response first."""
    # No timeout applies while the one downloading is slow, only while Immich is.
    client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
    try:
        resp = await client.send(client.build_request(
            "GET", f"{IMMICH_URL}/api/assets/{asset_id}/original",
            headers={**_headers(), "Accept": "*/*", "Accept-Encoding": "identity", **headers}),
            stream=True)
        resp.raise_for_status()
        size = (resp.headers.get("content-range", "").rpartition("/")[2]
                if resp.status_code == 206 else resp.headers.get("content-length", ""))
        if not size.isdigit():
            raise SearchRefused("Immich did not say how large the file is.")
        return client, resp, int(size)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
        await client.aclose()
        raise ImmichDown(str(exc)) from exc
    except BaseException:
        await client.aclose()
        raise


async def _asset_named(asset_id: Optional[str], filename: Optional[str]) -> Dict[str, Any]:
    """The one asset with this id, or with this file name. SearchRefused when there is not
    exactly one."""
    asset_id, filename = (asset_id or "").strip(), (filename or "").strip()
    if bool(asset_id) == bool(filename):
        raise SearchRefused("Pass exactly one of asset_id or filename.")
    if filename:
        # Immich matches part of a name; only the whole of it counts here.
        named = [a for a in await _search_all({"originalFileName": filename})
                 if (a.get("originalFileName") or "").casefold() == filename.casefold()]
        if not named:
            raise SearchRefused(f"No asset in Immich is called {filename}. immich_search finds "
                                "assets by date, place, person or content.")
        if len(named) > 1:
            listed = "; ".join(f"{a.get('id')} taken {a.get('fileCreatedAt')}"
                               for a in named[:20])
            raise SearchRefused(f"{len(named)} assets are called {filename}. Call again with the "
                                f"asset_id of one: {listed}"
                                + ("; and more." if len(named) > 20 else "."))
        asset_id = named[0].get("id") or ""
    if not _UUID_RE.match(asset_id):
        raise SearchRefused("asset_id must be an id from a listing or a search. To ask by file "
                            "name, pass filename.")
    return {**await _asset(asset_id), "id": asset_id}


@mcp.tool(
    name="immich_get_original",
    annotations={
        "title": "Get the original file of a photo or video",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_original(
    asset_id: Annotated[Optional[str], Field(
        description="Asset id from any listing or search. Pass this or filename.")] = None,
    filename: Annotated[Optional[str], Field(
        description="The file's name in Immich, e.g. IMG_1234.HEIC, in any case. If several "
                    "assets carry it, they are listed and none is returned.")] = None,
) -> list:
    """Return the ORIGINAL file of one photo or video, byte for byte.

    For when the file itself is wanted: full resolution, the camera's own format
    (often HEIC or MOV), all its metadata. To look at a picture use
    immich_get_image, and for a piece of a video immich_get_video_clip; both are
    far smaller.

    The file is capped at MCP_VIDEO_CLIP_MAX_MB (20 by default), as clips are.
    Over it, the call is refused with the file's size. immich_download_ticket, where
    it is offered, has no such cap and keeps the file out of the conversation.

    Returns:
        list: a TextContent line (file name, asset id, size, type), then an
        EmbeddedResource with the file. On failure, a single TextContent saying why.
    """
    def say(text: str) -> list:
        return [TextContent(type="text", text=text)]

    try:
        meta = await _asset_named(asset_id, filename)
        asset_id = meta["id"]
        name = meta.get("originalFileName") or asset_id
        cap = VIDEO_CLIP_MAX_MB * 1024 * 1024

        def over(size: Optional[int]) -> list:
            big = f"{size / 1048576:.1f} MB" if size else f"more than {VIDEO_CLIP_MAX_MB:g} MB"
            return say(f"{name} is {big}, over the {VIDEO_CLIP_MAX_MB:g} MB cap for one answer. "
                       + ("immich_download_ticket gives an address to download it whole from. "
                          if _for_a_caller.get() or MCP_MODE == "full" else "")
                       + ("immich_get_video_clip cuts a window of it."
                          if meta.get("type") == "VIDEO" else
                          "immich_get_image returns it smaller."))

        known = (meta.get("exifInfo") or {}).get("fileSizeInByte")
        if known and int(known) > cap:
            return over(int(known))
        data, size, kind = await _fetch_original(asset_id, cap)
        if data is None:
            return over(size)
        mime = meta.get("originalMimeType") or kind or "application/octet-stream"
        return [
            TextContent(type="text", text=(
                f"{name} ({asset_id}): the original file, {size / 1048576:.1f} MB, {mime}.")),
            EmbeddedResource(type="resource", resource=BlobResourceContents(
                uri=f"immich://asset/{asset_id}/original/{quote(name, safe='')}", mimeType=mime,
                blob=base64.b64encode(data).decode("ascii"))),
        ]
    except Exception as exc:  # noqa: BLE001
        return say(_error(exc))


# --------------------------------------------------------------------------- transcripts
# A video's words, so a conversation can read what was said and then ask
# immich_get_video_frames for the moments that matter.
#
# ON THIS MACHINE. faster-whisper with ivrit.ai's Hebrew Whisper (large-v3
# turbo, CTranslate2) - the same model plants-hub and health-mcp use for voice
# messages. Nothing leaves the house and nothing is billed. The model is
# downloaded once into TRANSCRIBE_CACHE_DIR (a volume, so a rebuild keeps it)
# and LOADED IN A CHILD PROCESS FOR EACH TRANSCRIPT (whisper_worker.py), which
# exits when the job ends: the model is ~2 GB, and CTranslate2 and NumPy never
# hand their buffers back to a process that lives on. Loading it costs a few
# seconds per call; that is the price of the server staying its own size.

TRANSCRIBE_MODEL = os.environ.get(
    "TRANSCRIBE_MODEL", "ivrit-ai/whisper-large-v3-turbo-ct2").strip()
TRANSCRIBE_DEVICE = os.environ.get("TRANSCRIBE_DEVICE", "").strip() or "cpu"
TRANSCRIBE_COMPUTE = (os.environ.get("TRANSCRIBE_COMPUTE", "").strip()
                      or ("float16" if TRANSCRIBE_DEVICE == "cuda" else "int8"))
TRANSCRIBE_CACHE_DIR = os.environ.get("TRANSCRIBE_CACHE_DIR", "/models").strip() or None
# One call transcribes at most this much audio. On the processor the turbo model
# runs at a few times real time, so twenty minutes is a few minutes' wait; a
# longer video is read in windows with start_seconds/end_seconds.
MAX_TRANSCRIBE_SECONDS = float(os.environ.get("MAX_TRANSCRIBE_SECONDS", "1200"))
# Cores the model may use. CTranslate2 takes every core it can see unless told,
# and Immich's own transcoding and ML share this machine.
try:
    TRANSCRIBE_THREADS = max(1, int(os.environ.get("TRANSCRIBE_THREADS", "4")))
except ValueError:
    TRANSCRIBE_THREADS = 4
# Wall-clock budget of one call, counted from its arrival. The client gives up
# at 230 s; at this point the call answers with what it has and where to go on.
try:
    TRANSCRIBE_BUDGET_SECONDS = max(1.0, float(os.environ.get("TRANSCRIBE_BUDGET_SECONDS", "200")))
except ValueError:
    TRANSCRIBE_BUDGET_SECONDS = 200.0
TRANSCRIBE_BUSY = ("One transcript at a time, and another one is being made right now. "
                   "Try again in a minute.")
WHISPER_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whisper_worker.py")

# Held from the moment a call claims Whisper until its child process has
# exited - not until the call returns - so a cancelled call keeps the next one
# out until its memory is back. Taken without waiting: a second call is
# refused, never queued.
_whisper_busy = threading.Lock()
# (asset_id, start, end, language) -> transcript. A video does not change, so a
# second question about the same clip costs nothing.
_transcripts: Dict[Any, Dict[str, Any]] = {}


class WhisperMissing(Exception):
    """faster-whisper is not installed - the image was built without it."""


async def _extract_audio(asset_id: str, start: Optional[float], end: Optional[float]) -> bytes:
    """The clip's sound as 16 kHz mono 16-bit PCM, which is what Whisper hears."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-headers", _ff_headers(), "-i", _video_url(asset_id, "original")]
    if end is not None:
        cmd += ["-t", f"{max(0.0, end - (start or 0.0)):.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]
    code, out, err = await _run(cmd, timeout=900.0)
    if code != 0:
        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or "no audio decoded")
    return out or b""


async def _whisper_in_a_child(pcm: bytes, language: Optional[str],
                              deadline: float) -> Dict[str, Any]:
    """The segments Whisper hears in `pcm`, from a whisper_worker.py process
    that is gone by the time this returns or raises.

    The child reports each segment as it is decoded. When the monotonic
    `deadline` passes, or the call is cancelled, the child is killed where it
    stands: on the deadline "stopped" is "deadline" and the segments so far
    are the answer; a cancellation goes on up. "reached" is how many seconds
    into the audio it got."""
    settings = {"model": TRANSCRIBE_MODEL, "device": TRANSCRIBE_DEVICE,
                "compute_type": TRANSCRIBE_COMPUTE, "cpu_threads": TRANSCRIBE_THREADS,
                "download_root": TRANSCRIBE_CACHE_DIR, "language": language}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, WHISPER_WORKER,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    info: Dict[str, Any] = {}
    done: List[Dict[str, Any]] = []
    reached = 0.0
    stopped: Optional[str] = None
    try:
        proc.stdin.write(json.dumps(settings).encode() + b"\n")
        proc.stdin.write(pcm)
        await proc.stdin.drain()
        proc.stdin.close()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                stopped = "deadline"
                break
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=left)
            except asyncio.TimeoutError:
                stopped = "deadline"
                break
            if not line:
                raise RuntimeError("the transcription process ended without an answer "
                                   f"(exit {await proc.wait()})")
            said = json.loads(line)
            if "segment" in said:
                s = said["segment"]
                reached = max(reached, float(s["end"]))
                if s["text"]:
                    done.append(s)
            elif "info" in said:
                info = said["info"]
            elif "done" in said:
                break
            elif "missing" in said:
                raise WhisperMissing(said["missing"])
            else:
                raise RuntimeError(said.get("error") or "the transcription process failed")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
    result: Dict[str, Any] = {"language": info.get("language", language), "segments": done,
                              "stopped": stopped, "reached": round(reached, 2)}
    if "language_probability" in info:
        result["language_probability"] = info["language_probability"]
    return result


async def _transcribe_window(asset_id: str, lo: float, end: Optional[float],
                             language: Optional[str], deadline: float) -> Optional[Dict[str, Any]]:
    """One window's transcript, or None when Whisper is already busy."""
    if not _whisper_busy.acquire(blocking=False):
        return None
    try:
        pcm = await _extract_audio(asset_id, lo or None, end)
        if len(pcm) < 16000 * 2 // 2:            # under half a second of sound
            return {"empty": True}
        return await _whisper_in_a_child(pcm, language, deadline)
    finally:
        _whisper_busy.release()


def _clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@mcp.tool(
    name="immich_get_video_transcript",
    annotations={
        "title": "Transcribe what is said in an Immich video",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_get_video_transcript(
    asset_id: Annotated[str, Field(description="Video asset id, from immich_list_recent_videos, "
                                               "immich_list_unfiled_assets or immich_list_assets.")],
    start_seconds: Annotated[Optional[float], Field(
        description="Transcribe from here instead of the start. Use for a long video, "
                    "or to re-read one stretch.", ge=0)] = None,
    end_seconds: Annotated[Optional[float], Field(
        description="Transcribe up to here instead of the end.", ge=0)] = None,
    language: Annotated[Optional[str], Field(
        description="Language code, e.g. 'he' or 'en'. Leave empty to let the model detect it; "
                    "pass it when you know, since detection on a short or noisy clip can guess wrong.")] = None,
) -> str:
    """Transcribe the speech in a video, with a timestamp on every line.

    Video cannot be played through this interface, so this is how to know what
    was SAID in a clip; immich_get_video_frames is how to see what was SHOWN.
    Use them together: read the transcript first, then ask for frames at the
    moments the words point to - "here you can see the leak" at 1:42 means
    timestamps=[101, 102, 103].

    Runs on Tomer's machine with ivrit.ai's Hebrew Whisper (it also handles
    English), so nothing leaves the house. Every call loads the model afresh,
    which takes a few seconds. A result is kept, so asking about the same clip
    again is instant.

    One call covers at most 20 minutes of audio; for a longer video pass
    start_seconds/end_seconds and read it in windows. A call answers within
    about 200 seconds: if the window takes longer, it returns what it has and
    names the start_seconds to call again with. One transcript is made at a
    time; a call that arrives while another runs is told to try again shortly.

    Returns:
        str: a header (file, duration, language), then one line per stretch of
        speech as "[m:ss–m:ss] words", then a hint for fetching frames. A clip
        with no audio track, or with no speech in it, says so plainly.
    """
    deadline = time.monotonic() + TRANSCRIBE_BUDGET_SECONDS
    try:
        meta = await _asset(asset_id)
        if meta.get("type") != "VIDEO":
            return (f"{meta.get('originalFileName')} is an image, not a video. "
                    "Use immich_get_image for photographs.")
        probe = await _probe_video(asset_id)
        if not probe.get("has_audio"):
            return (f"{meta.get('originalFileName')} has no audio track, so there is nothing "
                    "to transcribe. Use immich_get_video_frames to see it.")
        duration = probe.get("duration_seconds")
        lo = float(start_seconds or 0.0)
        hi = float(end_seconds) if end_seconds is not None else duration
        if duration and lo >= duration:
            return f"start_seconds {lo:.1f} is past the end of this {duration:.1f}s video."
        if hi is not None and duration:
            hi = min(hi, duration)
        if hi is not None and hi <= lo:
            return f"The window is empty: start {lo:.1f}s is not before end {hi:.1f}s."
        span = (hi - lo) if hi is not None else None
        if span is not None and span > MAX_TRANSCRIBE_SECONDS:
            return (f"That is {_clock(span)} of audio; one call transcribes at most "
                    f"{_clock(MAX_TRANSCRIBE_SECONDS)}. Read it in windows, e.g. "
                    f"start_seconds={lo:.0f}, end_seconds={lo + MAX_TRANSCRIBE_SECONDS:.0f}.")

        key = (asset_id, round(lo, 1), round(hi, 1) if hi is not None else None,
               (language or "").strip().lower() or None)
        result = _transcripts.get(key)
        if result is None:
            result = await _transcribe_window(asset_id, lo, end_seconds, key[3], deadline)
            if result is None:
                return TRANSCRIBE_BUSY
            if result.get("empty"):
                return "The audio track is empty, so there is nothing to transcribe."
            if not result.get("stopped"):
                _transcripts[key] = result

        name = meta.get("originalFileName")
        head = f"{name}"
        head += f" — {_clock(duration)}" if duration else ""
        if lo or end_seconds is not None:
            head += f", transcribed {_clock(lo)}–{_clock(hi) if hi is not None else 'end'}"
        filmed = _local_iso(meta.get("fileCreatedAt"), meta.get("localDateTime"))
        head += f", filmed {filmed}" if filmed else ""
        lang = result.get("language")
        head += f". Language: {lang}" if lang else "."
        if not language and result.get("language_probability", 1) < 0.6:
            head += (f" (detected with {result.get('language_probability')} confidence - "
                     "pass language= if it is wrong)")
        more = ""
        if result.get("stopped"):
            go_on = math.floor(lo + float(result.get("reached") or 0.0))
            more = (f"\n\nPartial: this call stopped at {_clock(go_on)} to answer within "
                    f"{TRANSCRIBE_BUDGET_SECONDS:.0f} s. To go on, call again with "
                    f"start_seconds={go_on}")
            if end_seconds is not None:
                more += f", end_seconds={end_seconds:g}"
            if key[3]:
                more += f", language='{key[3]}'"
            more += "."
        segments = result.get("segments") or []
        if not segments and more:
            return head + "\n\nNo speech was heard before the call ran out of time." + more
        if not segments:
            return head + "\n\nNo speech was heard in this stretch."
        lines = [f"[{_clock(lo + s['start'])}–{_clock(lo + s['end'])}] {s['text']}"
                 for s in segments]
        tail = ("\n\nTimes are seconds into the video. To see a moment, call "
                "immich_get_video_frames with timestamps at those seconds.")
        return head + "\n\n" + "\n".join(lines) + more + tail
    except WhisperMissing:
        return ("faster-whisper is not installed in this container, so the video cannot be "
                "transcribed. Rebuild the image - requirements.txt installs it.")
    except FFmpegMissing:
        return "ffmpeg is not installed in this container; rebuild the image."
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="immich_list_recent_videos",
    annotations={
        "title": "List the newest videos in Immich",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_list_recent_videos(
    limit: Annotated[int, Field(description="How many, newest first (1-50).", ge=1, le=50)] = 10,
) -> str:
    """List the newest videos in the library, filed or not.

    This answers "the video I just uploaded": a phone's backup or an upload in
    Immich's own app lands here within a minute. Each entry's asset_id feeds
    immich_get_video_transcript (what was said) and immich_get_video_frames
    (what was shown).

    Returns:
        str: JSON {"count": int, "videos": [{"asset_id", "filename", "taken_at",
        "taken_at_local", "days_ago", "duration_seconds", "uploaded_at"}]}.
    """
    try:
        data = await _post_json("/api/search/metadata",
                                {"type": "VIDEO", "order": "desc", "size": limit})
        items = (data.get("assets") or {}).get("items") or []
        videos = []
        for a in items[:limit]:
            entry = _summarise(a)
            dur = a.get("duration")
            if isinstance(dur, str) and dur.count(":") == 2:
                try:
                    h, m, s = dur.split(":")
                    entry["duration_seconds"] = round(int(h) * 3600 + int(m) * 60 + float(s), 1)
                except ValueError:
                    pass
            entry["uploaded_at"] = a.get("createdAt")
            videos.append(entry)
        return json.dumps({"count": len(videos), "videos": videos}, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# --------------------------------------------------------------------------- search

class AssetKind(str, Enum):
    IMAGE = "image"
    VIDEO = "video"


# Immich's search endpoints take at most this many results in one page.
IMMICH_SEARCH_PAGE_MAX = 1000
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.I)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SearchRefused(Exception):
    """An argument a tool can answer only with a sentence, not a request to Immich."""


def _search_time(value: Optional[str], name: str, end_of_day: bool) -> Optional[str]:
    """An ISO date or datetime as the UTC instant Immich compares against.

    A bare date in taken_before means "up to and including that day", so it
    becomes the last millisecond of the day rather than its first.
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    if _DATE_ONLY_RE.match(text):
        text += "T23:59:59.999" if end_of_day else "T00:00:00"
    parsed = _parse_ts(text)
    if parsed is None:
        raise SearchRefused(
            f"{name}={value!r} is not an ISO date. Use 2007-04-01 or 2007-04-01T18:30:00Z."
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def _person_id(person: str) -> str:
    """A person id, or the id of the one person Immich has by that name."""
    if _UUID_RE.match(person):
        return person
    found = await _get_json("/api/search/person", params={"name": person, "withHidden": "true"})
    named = [p for p in found or [] if p.get("id") and p.get("name")]
    exact = [p for p in named if p["name"].strip().casefold() == person.casefold()]
    candidates = exact or named
    if len(candidates) == 1:
        return candidates[0]["id"]
    if not candidates:
        raise SearchRefused(
            f"Immich has no person named {person!r}. People are named in Immich's own "
            "People page; pass the name exactly as it appears there, or a person id."
        )
    names = ", ".join(sorted({p["name"] for p in candidates}))
    raise SearchRefused(
        f"{person!r} matches more than one person in Immich: {names}. "
        "Pass the full name or the person id."
    )


# Pages read while leaving excluded albums out: larger than any limit, so a page
# with nothing excluded on it answers in one request.
EXCLUDE_SCAN_PAGE = 250


# httpx resolves ../ in a URL, so an id that goes into a path is checked first:
# anything but a UUID could name another Immich endpoint.
def _check_album_id(album: str) -> None:
    if not _UUID_RE.match(album):
        raise SearchRefused(
            f"{album!r} is not an album id. Album ids come from immich_list_albums."
        )


def _check_asset_id(asset: str) -> None:
    if not _UUID_RE.match(asset):
        raise SearchRefused(
            f"{asset!r} is not an asset id. Asset ids come from a listing or a search."
        )


async def _asset(asset_id: str) -> Dict[str, Any]:
    """What Immich knows about one asset, or SearchRefused when that is not an id."""
    _check_asset_id(asset_id)
    return await _get_json(f"/api/assets/{asset_id}")


def _no_such_album(album: str) -> SearchRefused:
    return SearchRefused(
        f"Immich has no album with id {album!r}. Album ids come from immich_list_albums."
    )


async def _album(album: str) -> Dict[str, Any]:
    """The album, without its assets, or SearchRefused when there is no such album."""
    _check_album_id(album)
    try:
        return await _get_json(f"/api/albums/{album}", params={"withoutAssets": "true"})
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 404):
            raise _no_such_album(album) from exc
        raise


async def _excluded_asset_ids(album_ids: List[str]) -> set:
    """Every asset id in the named albums, or SearchRefused for one that is not there."""
    for album in album_ids:
        _check_album_id(album)
    excluded: set = set()
    for album in album_ids:
        await _album(album)
        page: Optional[int] = 1
        while page:
            data = await _post_json("/api/search/metadata", {
                "albumIds": [album], "page": page, "size": IMMICH_SEARCH_PAGE_MAX})
            result = data.get("assets") or {}
            excluded.update(a["id"] for a in result.get("items") or [] if a.get("id"))
            page = page + 1 if result.get("nextPage") else None
    return excluded


async def _search_excluding(path: str, body: Dict[str, Any], excluded: set,
                            offset: int, limit: int) -> tuple:
    """Up to `limit` assets from Immich's `offset`-th result on, none of them in
    `excluded`, reading as many pages as that takes.

    The offset counts Immich's own results, excluded ones included, so the
    returned next_offset is where the next kept asset is and paging needs no
    rescan from the start. One kept asset past the limit is looked for, so
    has_more is true only when there is something more to return.
    """
    kept: List[Dict[str, Any]] = []
    position = offset
    page, skip = offset // EXCLUDE_SCAN_PAGE + 1, offset % EXCLUDE_SCAN_PAGE
    while True:
        data = await _post_json(path, {**body, "page": page, "size": EXCLUDE_SCAN_PAGE})
        result = data.get("assets") or {}
        items = result.get("items") or []
        for asset in items[skip:]:
            if asset.get("id") not in excluded:
                if len(kept) == limit:
                    return kept, position
                kept.append(asset)
            position += 1
        if not result.get("nextPage") or not items:
            return kept, None
        page, skip = page + 1, 0


def _album_ids(given: Optional[List[str]]) -> List[str]:
    """The album ids in `given`, stripped and each once, in order."""
    return list(dict.fromkeys(a.strip() for a in given or [] if a and a.strip()))


async def _search_page(path: str, body: Dict[str, Any], excluded: set,
                       offset: int, limit: int) -> tuple:
    """(assets, next_offset) for the page of `body` at offset/limit, leaving out
    the asset ids in `excluded`. next_offset is None when there is no more."""
    if excluded:
        return await _search_excluding(path, body, excluded, offset, limit)
    # Immich pages by page number. An offset on a page boundary is that page;
    # any other offset reads from the start and drops what comes before it.
    if offset % limit == 0:
        sent, skip = {**body, "page": offset // limit + 1, "size": limit}, 0
    elif offset + limit <= IMMICH_SEARCH_PAGE_MAX:
        sent, skip = {**body, "page": 1, "size": offset + limit}, offset
    else:
        raise SearchRefused(
            f"offset {offset} is not a multiple of limit {limit}, and past "
            f"{IMMICH_SEARCH_PAGE_MAX} it has to be. Use the next_offset a previous "
            "answer gave."
        )
    result = (await _post_json(path, sent)).get("assets") or {}
    page = (result.get("items") or [])[skip:skip + limit]
    has_more = bool(result.get("nextPage")) and len(page) == limit
    return page, (offset + len(page) if has_more else None)


# Most place names a note lists; past it, the ones spelled most like what was asked.
PLACES_LISTED = 60


async def _unknown_place(body: Dict[str, Any]) -> Optional[str]:
    """What Immich calls its countries, states or cities, when `body` names one it
    does not have; None when it knows them all."""
    for kind, plural in (("country", "countries"), ("state", "states"), ("city", "cities")):
        asked = body.get(kind)
        if not asked:
            continue
        params = {"type": kind, "includeNull": "false"}
        if kind != "country" and body.get("country"):
            params["country"] = body["country"]
        try:
            known = await _get_json("/api/search/suggestions", params=params)
        except Exception:  # noqa: BLE001 - the hint is a nicety, the answer stands
            return None
        if not isinstance(known, list):
            return None
        if asked in known:
            continue
        names = sorted(str(k) for k in known if k)
        inside = f" in {body['country']}" if "country" in params else ""
        said = f"Immich has no {kind} called {asked!r}{inside}. "
        if len(names) <= PLACES_LISTED:
            return said + f"The {plural} it knows{inside}: {', '.join(names) or 'none'}."
        folded = {n.casefold(): n for n in names}
        near = [n for n in names if asked.casefold() in n.casefold()][:PLACES_LISTED] or [
            folded[f] for f in difflib.get_close_matches(asked.casefold(), folded, n=10)]
        return said + f"It knows {len(names)} {plural}{inside}" + (
            f"; the closest: {', '.join(near)}." if near else ", none spelled like it.")
    return None


@mcp.tool(
    name="immich_list_people",
    annotations={
        "title": "The people named in Immich",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_list_people() -> str:
    """Every person with a name in Immich, for the person and people arguments of
    immich_search.

    Immich groups faces by itself; a person has a name once somebody typed one in
    its People page. `unnamed` counts the groups still without one: when somebody
    is missing here, that is where they are.

    Returns:
        str: JSON with schema
        {"count": int, "unnamed": int,
         "people": [{"person_id": str, "name": str, "is_hidden": bool}]}
    """
    try:
        found: List[Dict[str, Any]] = []
        page = 1
        while True:
            data = await _get_json("/api/people", params={
                "withHidden": "true", "page": page, "size": IMMICH_SEARCH_PAGE_MAX})
            people = data.get("people") or []
            found.extend(people)
            if not data.get("hasNextPage") or not people:
                break
            page += 1
        named = sorted((p for p in found if (p.get("name") or "").strip()),
                       key=lambda p: p["name"].casefold())
        return json.dumps({
            "count": len(named),
            "unnamed": len(found) - len(named),
            "people": [{"person_id": p.get("id"), "name": p["name"],
                        "is_hidden": bool(p.get("isHidden"))} for p in named],
        }, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="immich_search",
    annotations={
        "title": "Search the Immich library by text, place, person, favourite and date",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_search(
    query: Annotated[Optional[str], Field(
        description="Free text describing what is IN the picture - 'a volcano', 'a birthday "
                    "cake', 'snow on a car'. Matched by Immich's CLIP model, in any "
                    "language it handles. Results are ranked by how well they match."
    )] = None,
    country: Annotated[Optional[str], Field(
        description="Country exactly as Immich stores it from reverse geocoding, e.g. "
                    "'Guatemala', 'Czechia'."
    )] = None,
    city: Annotated[Optional[str], Field(
        description="City exactly as Immich stores it, e.g. 'Prague'."
    )] = None,
    state: Annotated[Optional[str], Field(
        description="State, province or region exactly as Immich stores it, e.g. "
                    "'Bavaria'. Covers a wide area whose photos carry many city names."
    )] = None,
    person: Annotated[Optional[str], Field(
        description="A person's name as named in Immich's People page, or a person id."
    )] = None,
    people: Annotated[Optional[List[str]], Field(
        description="Several names or person ids from immich_list_people; only assets with "
                    "ALL of them in the same picture."
    )] = None,
    favorite: Annotated[Optional[bool], Field(
        description="true for favourites only, false for everything that is not one."
    )] = None,
    taken_after: Annotated[Optional[str], Field(
        description="ISO date or datetime; only assets taken at or after it."
    )] = None,
    taken_before: Annotated[Optional[str], Field(
        description="ISO date or datetime; only assets taken before it. A bare date "
                    "includes that whole day."
    )] = None,
    album_id: Annotated[Optional[str], Field(
        description="Album id from immich_list_albums; only assets in that album."
    )] = None,
    type: Annotated[Optional[AssetKind], Field(  # noqa: A002 - the argument the issue names
        description="'image' or 'video'."
    )] = None,
    exclude_album_ids: Annotated[Optional[List[str]], Field(
        description="Album ids from immich_list_albums whose assets are left out of the "
                    "answer - e.g. an album of generated contact sheets that would "
                    "otherwise come first in a person search."
    )] = None,
    limit: Annotated[int, Field(description="Max assets to return (1-200).", ge=1, le=200)] = 50,
    offset: Annotated[int, Field(description="Assets to skip, for pagination.", ge=0)] = 0,
) -> str:
    """Find photographs and videos anywhere in the library, filed or not.

    Every argument is optional and they combine: "the volcano in Guatemala" is
    query="volcano", country="Guatemala"; "Masha in Prague" is person="Masha",
    city="Prague"; "everything from April 2007" is taken_after="2007-04-01",
    taken_before="2007-04-30".

    With a query, results are ranked by how well they match it (CLIP), inside
    whatever the other arguments allow. Without one, they come newest first.

    "All my favourite videos of the two of them" is favorite=true, type="video",
    people=["Masha", "Dana"].

    country, state and city must match Immich's own strings. When one Immich does
    not know returns nothing, the answer carries a note with the ones it does.

    Each entry's asset_id feeds immich_get_image (photos) or
    immich_get_video_frames (videos).

    exclude_album_ids leaves out every asset in those albums, reading further
    pages until there are `limit` results or Immich has no more. With it, offset
    counts Immich's results including the left-out ones: page by passing back
    next_offset.

    Returns:
        str: JSON with schema
        {
          "ranked_by": "query"|"newest", "count": int, "offset": int,
          "has_more": bool, "next_offset": int|null,
          "assets": [
            {"asset_id": str, "filename": str, "taken_at": str,
             "taken_at_local": str|null, "days_ago": int, "type": "image"|"video",
             "is_favorite": bool,
             "city", "state", "country": str|null, "latitude", "longitude": float|null}
          ]
        }
        A plain sentence instead when a person name matches no one or several
        people, a date is not ISO, or an excluded album does not exist.
    """
    try:
        body: Dict[str, Any] = {"withExif": True}
        text = (query or "").strip()
        if text:
            body["query"] = text
        if country and country.strip():
            body["country"] = country.strip()
        if state and state.strip():
            body["state"] = state.strip()
        if city and city.strip():
            body["city"] = city.strip()
        if favorite is not None:
            body["isFavorite"] = favorite
        after = _search_time(taken_after, "taken_after", end_of_day=False)
        before = _search_time(taken_before, "taken_before", end_of_day=True)
        if after:
            body["takenAfter"] = after
        if before:
            body["takenBefore"] = before
        if album_id and album_id.strip():
            body["albumIds"] = [album_id.strip()]
        if type is not None:
            body["type"] = "VIDEO" if type == AssetKind.VIDEO else "IMAGE"
        who = [p.strip() for p in [person, *(people or [])] if p and p.strip()]
        if who:
            # Each once: Immich counts distinct people against the ids it was sent.
            body["personIds"] = list(dict.fromkeys([await _person_id(p) for p in who]))

        if not text:
            body["order"] = "desc"
        left_out = _album_ids(exclude_album_ids)
        excluded = await _excluded_asset_ids(left_out) if left_out else set()
        page, next_offset = await _search_page(
            "/api/search/smart" if text else "/api/search/metadata",
            body, excluded, offset, limit)
        answer: Dict[str, Any] = {
            "ranked_by": "query" if text else "newest",
            "count": len(page),
            "offset": offset,
            "has_more": next_offset is not None,
            "next_offset": next_offset,
            "assets": [_summarise(a) for a in page],
        }

        if not page and offset == 0:
            note = await _unknown_place(body)
            if note:
                answer["note"] = note
        return json.dumps(answer, ensure_ascii=False, indent=1)
    except SearchRefused as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# --------------------------------------------------------------------------- what's new
# What reached the library lately, by upload time - so a session that was not
# there when an album was pulled can find out what came in, and where it went.

WHATS_NEW_DEFAULT_DAYS = 7
WHATS_NEW_SAMPLES = 3
NOT_IN_ANY_ALBUM = "none"


async def _search_all(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every asset /api/search/metadata has for `body`, across all its pages."""
    found: List[Dict[str, Any]] = []
    page: Optional[int] = 1
    while page:
        data = await _post_json("/api/search/metadata",
                                {**body, "page": page, "size": IMMICH_SEARCH_PAGE_MAX})
        result = data.get("assets") or {}
        found.extend(result.get("items") or [])
        page = page + 1 if result.get("nextPage") and result.get("items") else None
    return found


def _new_summary(assets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """count, the capture-date range and the newest uploads' ids for a group."""
    taken = sorted(a.get("fileCreatedAt") for a in assets if a.get("fileCreatedAt"))
    newest = sorted(assets, key=lambda a: a.get("createdAt") or "", reverse=True)
    return {"count": len(assets),
            "taken_from": taken[0] if taken else None,
            "taken_to": taken[-1] if taken else None,
            "sample_asset_ids": [a.get("id") for a in newest[:WHATS_NEW_SAMPLES]]}


async def _whats_new_summary(after: str, left_out: List[str]) -> Dict[str, Any]:
    added = await _search_all({"createdAfter": after, "order": "desc"})
    albums = await _get_json("/api/albums")
    known = {a.get("id") for a in albums}
    for album in left_out:
        _check_album_id(album)
        if album not in known:
            raise _no_such_album(album)
    gate = asyncio.Semaphore(8)

    async def members(album: Dict[str, Any]) -> set:
        if not album.get("assetCount") or not added:
            return set()
        async with gate:
            found = await _search_all({"albumIds": [album.get("id")], "createdAfter": after})
        return {a.get("id") for a in found}

    held = dict(zip((a.get("id") for a in albums),
                    await asyncio.gather(*(members(a) for a in albums))))
    excluded = set().union(*(held[a] for a in left_out))
    filed = set().union(*held.values())
    kept = [a for a in added if a.get("id") not in excluded]

    groups = []
    for album in albums:
        if album.get("id") in left_out:
            continue
        ids = held[album.get("id")]
        assets = [a for a in kept if a.get("id") in ids]
        if assets:
            groups.append({"album_id": album.get("id"), "album_name": album.get("albumName"),
                           **_new_summary(assets)})
    groups.sort(key=lambda g: (-g["count"], g["album_name"] or ""))
    return {
        "since": after,
        "total": len(kept),
        "albums": groups,
        "not_in_any_album": _new_summary([a for a in kept if a.get("id") not in filed]),
    }


@mcp.tool(
    name="immich_whats_new",
    annotations={
        "title": "What was added to Immich lately, per album",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_whats_new(
    since: Annotated[Optional[str], Field(
        description="ISO date or datetime. Assets UPLOADED to Immich after it are counted, "
                    "whenever they were taken. Defaults to 7 days ago."
    )] = None,
    album_id: Annotated[Optional[str], Field(
        description="Leave out for the summary. An album id from the summary lists that "
                    "album's new assets, paged; 'none' lists the new assets in no album."
    )] = None,
    exclude_album_ids: Annotated[Optional[List[str]], Field(
        description="Album ids whose assets are left out - of the summary and its counts, "
                    "or of an album's pages."
    )] = None,
    limit: Annotated[int, Field(
        description="With album_id: max assets to return (1-200).", ge=1, le=200)] = 50,
    offset: Annotated[int, Field(
        description="With album_id: assets to skip; pass back next_offset.", ge=0)] = 0,
) -> str:
    """What was added to the library since a moment, grouped by the album it went into.

    Call this first in a session that needs to know what changed - for example
    after someone pulled a Google Photos album into Immich. It answers by upload
    time, not by capture date: "13 photographs from 2013 were added to 'Masha 40 ·
    from friends' yesterday" is one album with count 13 and a taken range in 2013.

    Without album_id the answer is a summary: per album a count, the capture-date
    range and up to 3 sample asset ids (the newest uploads), largest album first,
    and the same for what is in no album. An asset in two albums counts in both;
    total counts it once. Then call again with album_id (or album_id="none") to
    list that group's assets, paged like immich_search.

    Returns:
        str: JSON. Without album_id:
        {
          "since": str, "total": int,
          "albums": [{"album_id": str, "album_name": str, "count": int,
                      "taken_from": str|null, "taken_to": str|null,
                      "sample_asset_ids": [str]}],
          "not_in_any_album": {"count", "taken_from", "taken_to", "sample_asset_ids"}
        }
        With album_id: immich_search's answer plus "since", "album_id" (null for
        "none") and "album_name", each asset carrying "added_at" (the upload time).
        A plain sentence instead when since is not an ISO date or an album is not
        there.
    """
    try:
        if since and since.strip():
            after = _search_time(since, "since", end_of_day=False)
        else:
            after = (datetime.now(timezone.utc) - timedelta(days=WHATS_NEW_DEFAULT_DAYS)
                     ).isoformat().replace("+00:00", "Z")
        left_out = _album_ids(exclude_album_ids)
        chosen = (album_id or "").strip()
        if not chosen:
            # Compact: the summary is sized to fit one tool result for a whole library.
            return json.dumps(await _whats_new_summary(after, left_out),
                              ensure_ascii=False, separators=(",", ":"))

        body: Dict[str, Any] = {"createdAfter": after, "withExif": True, "order": "desc"}
        if chosen.lower() == NOT_IN_ANY_ALBUM:
            album: Dict[str, Any] = {}
            body["isNotInAlbum"] = True
        else:
            album = await _album(chosen)
            body["albumIds"] = [chosen]
        excluded = await _excluded_asset_ids(left_out) if left_out else set()
        page, next_offset = await _search_page("/api/search/metadata", body, excluded,
                                               offset, limit)
        return json.dumps({
            "since": after,
            "album_id": album.get("id", chosen) if album else None,
            "album_name": album.get("albumName"),
            "ranked_by": "newest",
            "count": len(page),
            "offset": offset,
            "has_more": next_offset is not None,
            "next_offset": next_offset,
            "assets": [{**_summarise(a), "added_at": a.get("createdAt")} for a in page],
        }, ensure_ascii=False, indent=1)
    except SearchRefused as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# --------------------------------------------------------------------------- music
# The soundtrack for a trailer whose pictures come from Immich. The music is not
# in Immich: it is a folder of audio files mounted read-only at MUSIC_DIR.
#
# The caller never names a file. music_search hands out a track_id - a hash of
# the path relative to the root - and music_get_track accepts only an id that
# the current scan of the root produced, so no string a caller sends is ever
# joined onto a path. A file is indexed and served only if its real path, with
# every link followed, is inside the root's real path. ffmpeg writes its cuts to
# a temporary directory; nothing writes under the root.

MUSIC_EXTENSIONS = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".flac": "audio/flac",
                    ".ogg": "audio/ogg", ".opus": "audio/ogg", ".wav": "audio/wav"}
MUSIC_FORMATS = {"mp3": "audio/mpeg", "wav": "audio/wav"}
MAX_MP3_KBPS = 320
_TRACK_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_LEADING_NUMBER_RE = re.compile(r"^\s*(\d{1,3})(?:\s*[-._)]\s*|\s+)(.+)$")

# (root, relative path) -> (mtime_ns, size, entry). A file is probed again only
# when it changes, so a search after the first costs one walk of the tree.
_music_cache: Dict[tuple, tuple] = {}


class MusicUnavailable(Exception):
    """MUSIC_DIR is not a folder this server can read."""


def _music_root() -> str:
    configured = os.environ.get("MUSIC_DIR", "").strip()
    root = configured or "/music"
    if not os.path.isdir(root):
        where = (f"MUSIC_DIR is {root}" if configured
                 else "MUSIC_DIR is not set, and the default /music")
        raise MusicUnavailable(
            f"No music folder: {where} is not a folder in this container. Mount the "
            "Music folder read-only (a volume such as <Music folder>:/music:ro) and "
            "set MUSIC_DIR to where it is mounted.")
    return os.path.realpath(root)


def _music_track_id(rel: str) -> str:
    return hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]


def _inside(real_root: str, path: str) -> bool:
    real = os.path.realpath(path)
    try:
        return os.path.commonpath([real_root, real]) == real_root
    except ValueError:  # a different drive on Windows
        return False


def _music_files(real_root: str) -> List[str]:
    """Every audio file under the root whose real path is under the root, as a
    POSIX path relative to it. Links that leave the root are dropped here."""
    found: List[str] = []
    for dirpath, dirs, files in os.walk(real_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if _inside(real_root, os.path.join(dirpath, d)))
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() not in MUSIC_EXTENSIONS:
                continue
            path = os.path.join(dirpath, name)
            if _inside(real_root, path) and os.path.isfile(path):
                found.append(os.path.relpath(path, real_root).replace(os.sep, "/"))
    return found


def _int_prefix(value: Any) -> Optional[int]:
    m = re.match(r"\s*(\d+)", str(value or ""))
    return int(m.group(1)) if m else None


async def _probe_music(real_root: str, rel: str) -> Dict[str, Any]:
    path = os.path.join(real_root, *rel.split("/"))
    code, out, _ = await _run(["ffprobe", "-v", "quiet", "-print_format", "json",
                               "-show_format", "-show_streams", path], timeout=60.0)
    data = json.loads(out or b"{}") if code == 0 else {}
    fmt = data.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    audio = next((s for s in data.get("streams") or [] if s.get("codec_type") == "audio"), {})

    parts = rel.split("/")
    stem = os.path.splitext(parts[-1])[0]
    m = _LEADING_NUMBER_RE.match(stem)
    file_no, file_title = (int(m.group(1)), m.group(2).strip()) if m else (None, stem)
    album_dir = parts[-2] if len(parts) >= 2 else None
    artist_dir = parts[-3] if len(parts) >= 3 else None

    try:
        duration = round(float(fmt.get("duration")), 2)
    except (TypeError, ValueError):
        duration = None
    bit_rate = audio.get("bit_rate") or fmt.get("bit_rate")
    try:
        kbps = int(round(int(bit_rate) / 1000))
    except (TypeError, ValueError):
        kbps = None
    return {
        "track_id": _music_track_id(rel),
        "title": (tags.get("title") or "").strip() or file_title,
        "artist": ((tags.get("artist") or tags.get("album_artist") or "").strip()
                   or artist_dir),
        "album": (tags.get("album") or "").strip() or album_dir,
        "track_no": _int_prefix(tags.get("track")) or file_no,
        "year": _int_prefix(tags.get("date") or tags.get("year")),
        "duration_seconds": duration,
        "bitrate_kbps": kbps,
        "_rel": rel,
        "_codec": audio.get("codec_name"),
    }


async def _music_index() -> tuple:
    """(real root, [entry]) for every track under MUSIC_DIR, in library order."""
    real_root = _music_root()
    rels = await asyncio.to_thread(_music_files, real_root)
    gate = asyncio.Semaphore(8)

    async def entry(rel: str) -> Dict[str, Any]:
        st = os.stat(os.path.join(real_root, *rel.split("/")))
        key = (real_root, rel)
        held = _music_cache.get(key)
        if held and held[0] == st.st_mtime_ns and held[1] == st.st_size:
            return held[2]
        async with gate:
            found = await _probe_music(real_root, rel)
        _music_cache[key] = (st.st_mtime_ns, st.st_size, found)
        return found

    tracks = list(await asyncio.gather(*(entry(r) for r in rels)))
    tracks.sort(key=lambda t: ((t["artist"] or "").lower(), (t["album"] or "").lower(),
                               t["track_no"] if t["track_no"] is not None else 10 ** 6,
                               (t["title"] or "").lower()))
    return real_root, tracks


def _public(track: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in track.items() if not k.startswith("_")}


def _mmss(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    m, s = divmod(float(seconds), 60)
    return f"{int(m)}:{s:05.2f}"


def _safe_name(value: str) -> str:
    return re.sub(r"[^\w\- ]+", "", value, flags=re.UNICODE).strip().replace(" ", "-") or "track"


# A value outside these is refused by name rather than clamped, so the caller
# learns that what it asked for is not what it would have got.
GAIN_DB_RANGE = (-20.0, 10.0)
NORMALIZE_LUFS_RANGE = (-40.0, -5.0)
TEMPO_RANGE = (0.5, 2.0)
CROSSFADE_RANGE = (0.0, 10.0)
MAX_SEGMENTS = 12
# ebur128's absolute gate. Digital silence reads -120.7 LUFS; below the gate
# every value means the same thing, so the curve is floored here.
LOUDNESS_FLOOR = -70.0
SILENCE_DB, SILENCE_MIN_SECONDS = -40, 0.5
POINT_SPACING_SECONDS = 5.0
MAX_QUIET_POINTS, MAX_PEAKS = 12, 8
TRUE_PEAK_CEILING_DB = -1.5
OUT_RATE = 44100

# (path, mtime_ns, size) -> music_analyze's answer for that file.
_analysis_cache: Dict[tuple, Dict[str, Any]] = {}

_R128_FRAME_RE = re.compile(r"pts_time:\s*([0-9.]+)")
_R128_S_RE = re.compile(r"lavfi\.r128\.S=(\S+)")
_R128_I_RE = re.compile(r"^\s*I:\s*(\S+) LUFS", re.M)
_R128_PEAK_RE = re.compile(r"^\s*Peak:\s*(\S+) dBFS", re.M)
_SILENCE_START_RE = re.compile(r"silence_start:\s*(\S+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([^\s|]+)")
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)


class MusicRefused(Exception):
    """A caller's input that is refused. The message names the parameter."""


def _in_range(name: str, value: Optional[float], bounds: tuple, unit: str = "") -> None:
    if value is None:
        return
    lo, hi = bounds
    if not lo <= float(value) <= hi:
        raise MusicRefused(f"{name} must be from {lo:g} to {hi:g}{unit}, not {float(value):g}.")


def _find_track(real_root: str, tracks: List[Dict[str, Any]], track_id: str,
                where: str = "") -> tuple:
    """(track, path) for a track_id the current scan produced; MusicRefused otherwise.
    `where` prefixes the message when the id sits inside a larger argument."""
    if not _TRACK_ID_RE.match(track_id or ""):
        raise MusicRefused(f"{where}That is not a track_id. Take one from music_search; a "
                           "file path is never accepted.")
    track = next((t for t in tracks if t["track_id"] == track_id), None)
    if track is None:
        raise MusicRefused(f"{where}No track has the track_id {track_id} in the Music folder "
                           "now. Search again with music_search.")
    path = os.path.join(real_root, *track["_rel"].split("/"))
    if not _inside(real_root, path):
        raise MusicRefused(f"{where}That track_id points outside the Music folder and is "
                           "refused.")
    return track, path


def _finite(text: str) -> Optional[float]:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _extrema(values: List[float], lowest: bool) -> List[tuple]:
    """(at_seconds, value) for each local minimum (or maximum) of a per-second
    curve. A flat run counts once, at its middle; a run at either end of the
    track counts if its one neighbour is higher (lower)."""
    runs = []
    i = 0
    while i < len(values):
        j = i
        while j + 1 < len(values) and values[j + 1] == values[i]:
            j += 1
        runs.append((i, j, values[i]))
        i = j + 1
    found = []
    for n, (i, j, v) in enumerate(runs):
        sides = [runs[n - 1][2] if n > 0 else None,
                 runs[n + 1][2] if n + 1 < len(runs) else None]
        if sides == [None, None]:
            continue
        if all(s is None or (s > v if lowest else s < v) for s in sides):
            found.append(((i + j) / 2 + 0.5, v))
    return found


def _spaced(points: List[tuple], lowest: bool, limit: int) -> List[Dict[str, float]]:
    """The most extreme points that sit at least POINT_SPACING_SECONDS apart, in time order."""
    chosen: List[tuple] = []
    for at, v in sorted(points, key=lambda p: (p[1] if lowest else -p[1], p[0])):
        if all(abs(at - c[0]) >= POINT_SPACING_SECONDS for c in chosen):
            chosen.append((at, v))
            if len(chosen) == limit:
                break
    return [{"at_seconds": round(at, 1), "lufs": v} for at, v in sorted(chosen)]


async def _analyze_path(path: str, duration: Optional[float]) -> Dict[str, Any]:
    """The loudness shape of one file, from a single ffmpeg pass of ebur128 and
    silencedetect. Cached until the file changes."""
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _analysis_cache:
        return _analysis_cache[key]
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0",
           "-af", ("ebur128=peak=true:metadata=1,ametadata=mode=print:key=lavfi.r128.S,"
                   f"silencedetect=n={SILENCE_DB}dB:d={SILENCE_MIN_SECONDS}"),
           "-f", "null", "-"]
    code, _, err = await _run(cmd, timeout=300.0)
    text = (err or b"").decode(errors="replace")
    if code != 0:
        raise RuntimeError(text[-300:] or "ffmpeg could not measure this track")

    # ebur128 reports every 100 ms; each S value is the 3 s window ending there.
    short_term: List[float] = []
    silences: List[Dict[str, float]] = []
    opened: Optional[float] = None
    for line in text.splitlines():
        s = _R128_S_RE.search(line)
        if s:
            value = _finite(s.group(1))
            short_term.append(LOUDNESS_FLOOR if value is None else max(value, LOUDNESS_FLOOR))
            continue
        start = _SILENCE_START_RE.search(line)
        if start:
            opened = max(_finite(start.group(1)) or 0.0, 0.0)
            continue
        end = _SILENCE_END_RE.search(line)
        if end and opened is not None:
            silences.append({"start": round(opened, 2),
                             "end": round(_finite(end.group(1)) or opened, 2)})
            opened = None
    length = duration or len(short_term) / 10
    if opened is not None:
        silences.append({"start": round(opened, 2), "end": round(length, 2)})

    # One value per second: the 3 s window centred on that second, which is the
    # one ending 2 s after the second starts. ebur128 has no short-term value
    # until 3 s have played, so the first second takes the first full window,
    # and the last seconds take the last window.
    loudness: List[float] = []
    if short_term:
        for k in range(int(math.ceil(length - 1e-6))):
            ends = min(max(k + 2, 3), length)
            frame = min(max(int(round(ends * 10)) - 1, 0), len(short_term) - 1)
            loudness.append(round(short_term[frame], 1))

    integrated = _R128_I_RE.findall(text)
    peak = _R128_PEAK_RE.findall(text)
    shape = {
        "duration_seconds": round(length, 2),
        "integrated_lufs": _finite(integrated[-1]) if integrated else None,
        "true_peak_db": _finite(peak[-1]) if peak else None,
        "loudness": loudness,
        "silences": silences,
        "quiet_points": _spaced(_extrema(loudness, True), True, MAX_QUIET_POINTS),
        "peaks": _spaced(_extrema(loudness, False), False, MAX_PEAKS),
    }
    _analysis_cache[key] = shape
    return shape


def _codec_for(fmt: str, kbps: Optional[int]) -> tuple:
    """(ffmpeg codec arguments, how the text names it)."""
    if fmt == "mp3":
        kbps = min(kbps or MAX_MP3_KBPS, MAX_MP3_KBPS)
        return ["-c:a", "libmp3lame", "-b:a", f"{kbps}k"], f"MP3 {kbps} kbps"
    return ["-c:a", "pcm_s16le"], "WAV 16-bit PCM"


def _over_cap(what: str, seconds: float, size: int, fmt: str) -> str:
    fits = int(seconds * VIDEO_CLIP_MAX_MB * 1024 * 1024 / size * 0.9)
    return (f"{what} ({seconds:.1f}s) is {size / 1048576:.1f} MB as {fmt}, over the "
            f"{VIDEO_CLIP_MAX_MB:g} MB cap. Ask for about {max(fits, 1)}s at a time"
            + (", or mp3 instead of wav." if fmt == "wav" else "."))


async def _render(inputs: List[str], graph: str, post: List[str],
                  normalize_lufs: Optional[float], out_path: str, codec_args: List[str]) -> None:
    """Run ffmpeg over `graph`, a filter graph whose result is labelled [mix],
    then the filters in `post`. With normalize_lufs a first pass measures [mix]
    and the second applies loudnorm with those measurements, which makes the
    change one linear gain wherever the true-peak ceiling allows it."""
    head = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats"]
    tail = list(post)
    if normalize_lufs is not None:
        target = f"I={normalize_lufs:g}:TP={TRUE_PEAK_CEILING_DB:g}:LRA=20"
        code, _, err = await _run(
            head + inputs + ["-filter_complex",
                             f"{graph};[mix]loudnorm={target}:print_format=json[out]",
                             "-map", "[out]", "-f", "null", "-"], timeout=300.0)
        text = (err or b"").decode(errors="replace")
        found = _LOUDNORM_JSON_RE.findall(text)
        if code != 0 or not found:
            raise RuntimeError(text[-300:] or "loudnorm measured nothing")
        m = json.loads(found[-1])
        if _finite(m["input_i"]) is not None:  # silence has no loudness to move
            tail = [f"loudnorm={target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
                    f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
                    f":offset={m['target_offset']}:linear=true",
                    f"aresample={OUT_RATE}"] + tail
    cmd = (head + ["-loglevel", "error"] + inputs
           + ["-filter_complex", f"{graph};[mix]{','.join(tail) or 'anull'}[out]",
              "-map", "[out]"] + codec_args + ["-y", out_path])
    code, _, err = await _run(cmd, timeout=300.0)
    if code != 0 or not os.path.exists(out_path):
        raise RuntimeError((err or b"").decode(errors="replace")[-300:] or "ffmpeg made no file")


@mcp.tool(
    name="music_search",
    annotations={
        "title": "Search the Music folder",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def music_search(
    query: Annotated[str, Field(
        description="Words from a title, artist, album or folder name; every word must "
                    "match, in any case. Empty lists the albums instead.")] = "",
    limit: Annotated[int, Field(description="Most tracks to return (1-200).", ge=1, le=200)] = 20,
) -> str:
    """Find music for a soundtrack in the PC's Music folder (not in Immich).

    Tags are read from the files (ID3 and the like); a file without them is
    named from its file name and folders - artist/album/NN - title.mp3. Each
    track's track_id feeds music_get_track.

    Returns:
        str: JSON {"count", "tracks": [{"track_id", "title", "artist", "album",
        "track_no", "year", "duration_seconds", "bitrate_kbps"}]}, or with an
        empty query {"count", "albums": [{"album", "artist", "year", "tracks"}]}.
    """
    try:
        _, tracks = await _music_index()
        words = (query or "").lower().split()
        if not words:
            albums: Dict[tuple, Dict[str, Any]] = {}
            for t in tracks:
                key = (t["album"], t["artist"])
                held = albums.setdefault(key, {"album": t["album"], "artist": t["artist"],
                                               "year": t["year"], "tracks": 0})
                held["tracks"] += 1
                if held["year"] is None:
                    held["year"] = t["year"]
            listed = list(albums.values())
            return json.dumps({"count": len(listed), "albums": listed},
                              ensure_ascii=False, indent=1)
        hits = []
        for t in tracks:
            hay = " ".join(str(t[k] or "") for k in ("title", "artist", "album", "_rel")).lower()
            if all(w in hay for w in words):
                hits.append(_public(t))
        hits = hits[:limit]
        return json.dumps({"count": len(hits), "tracks": hits}, ensure_ascii=False, indent=1)
    except MusicUnavailable as exc:
        return str(exc)
    except FFmpegMissing:
        return "ffprobe is not installed in this container; rebuild the image."
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool(
    name="music_get_track",
    annotations={
        "title": "Get a track, or a cut of it, from the Music folder as a file",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def music_get_track(
    track_id: Annotated[str, Field(description="A track_id from music_search.")],
    start_seconds: Annotated[Optional[float], Field(
        description="Where the cut starts. Omit, with end_seconds and the fades, for the "
                    "original file untouched.", ge=0)] = None,
    end_seconds: Annotated[Optional[float], Field(
        description="Where the cut ends. Omit for the end of the track.", ge=0)] = None,
    fade_in_seconds: Annotated[float, Field(description="Fade in from silence.", ge=0)] = 0,
    fade_out_seconds: Annotated[float, Field(description="Fade out to silence.", ge=0)] = 0,
    format: Annotated[str, Field(description="mp3 or wav, for a cut.")] = "mp3",
    gain_db: Annotated[Optional[float], Field(
        description="Raise or lower the level, -20 to +10 dB. Not with normalize_lufs.")] = None,
    normalize_lufs: Annotated[Optional[float], Field(
        description="Set the integrated loudness, -40 to -5 LUFS (-14 suits streaming), by "
                    "a two-pass loudnorm. Not with gain_db.")] = None,
    tempo: Annotated[Optional[float], Field(
        description="Play faster or slower, 0.5 to 2.0, keeping the pitch. 1.25 turns 20s "
                    "of the track into 16s.")] = None,
    fit_seconds: Annotated[Optional[float], Field(
        description="Return exactly this many seconds, starting at start_seconds (or 0). "
                    "The music fades out from the quiet point (see music_analyze) nearest "
                    "the end, or over the last seconds if none is near. Not with "
                    "end_seconds.")] = None,
) -> list:
    """Return a track as an audio FILE, whole or a window of it with fades.

    For editing: the audio arrives as an embedded resource a client saves to disk,
    the same way immich_get_video_clip delivers video. With no window, fade or
    other option it is the original file byte for byte. A cut is mp3 at the
    source's bitrate (at most 320k), or wav. gain_db, normalize_lufs, tempo and
    fit_seconds shape the cut; music_analyze says where its quiet points are.

    The file is capped at MCP_VIDEO_CLIP_MAX_MB, as video clips are; a whole track
    over it is refused with its size, and a window is the way through.

    Returns:
        list: a TextContent line (title, artist, window, duration, size, codec,
        suggested file name), then an EmbeddedResource with the audio. On
        failure, a single TextContent saying why.
    """
    import tempfile

    def say(text: str) -> list:
        return [TextContent(type="text", text=text)]

    try:
        fmt = (format or "mp3").strip().lower()
        if fmt not in MUSIC_FORMATS:
            return say(f"format must be mp3 or wav, not {format!r}.")
        if gain_db is not None and normalize_lufs is not None:
            return say("gain_db and normalize_lufs cannot be combined: normalize_lufs sets "
                       "the level itself. Pass one of them.")
        _in_range("gain_db", gain_db, GAIN_DB_RANGE, " dB")
        _in_range("normalize_lufs", normalize_lufs, NORMALIZE_LUFS_RANGE, " LUFS")
        _in_range("tempo", tempo, TEMPO_RANGE)
        if fit_seconds is not None:
            if fit_seconds <= 0:
                return say(f"fit_seconds must be more than 0, not {fit_seconds:g}.")
            if end_seconds is not None:
                return say("fit_seconds sets where the cut ends, so it cannot be combined "
                           "with end_seconds. Pass start_seconds and fit_seconds.")
        if not _TRACK_ID_RE.match(track_id or ""):
            _music_root()  # a missing folder is the more useful thing to say
        real_root, tracks = await _music_index()
        track, path = _find_track(real_root, tracks, track_id)

        title = track["title"] or "track"
        artist = track["artist"] or "unknown artist"
        duration = track["duration_seconds"]
        source_ext = os.path.splitext(path)[1].lower()
        cap = VIDEO_CLIP_MAX_MB * 1024 * 1024
        base_name = _safe_name(f"{artist} - {title}")
        uri_base = f"music://track/{track_id}"

        speed = float(tempo) if tempo is not None else 1.0
        cutting = (start_seconds is not None or end_seconds is not None
                   or fade_in_seconds or fade_out_seconds
                   or gain_db is not None or normalize_lufs is not None
                   or speed != 1.0 or fit_seconds is not None
                   or MUSIC_EXTENSIONS.get(source_ext) != MUSIC_FORMATS[fmt])
        if not cutting:
            size = os.path.getsize(path)
            if size > cap:
                fits = int((duration or 0) * cap / size * 0.9)
                return say(
                    f"{title} by {artist} is {size / 1048576:.1f} MB, over the "
                    f"{VIDEO_CLIP_MAX_MB:g} MB cap for one answer. Ask for a window: "
                    f"start_seconds=0, end_seconds={max(fits, 1)} should fit, and the "
                    "pieces can be joined.")
            with open(path, "rb") as fh:
                data = fh.read()
            codec = (track["_codec"] or source_ext.lstrip(".")).upper()
            name = f"{base_name}{source_ext}"
            said = (f"{title} by {artist}: the whole track, {_mmss(duration)}, "
                    f"{size / 1048576:.1f} MB, {codec}"
                    + (f" {track['bitrate_kbps']} kbps" if track["bitrate_kbps"] else "")
                    + f", the original file. Suggested file name: {name}.")
            return [TextContent(type="text", text=said),
                    EmbeddedResource(type="resource", resource=BlobResourceContents(
                        uri=f"{uri_base}/{name}", mimeType=MUSIC_EXTENSIONS[source_ext],
                        blob=base64.b64encode(data).decode("ascii")))]

        lo = float(start_seconds) if start_seconds is not None else 0.0
        if duration and lo >= duration:
            return say(f"start_seconds {lo:.2f} is past the end of this "
                       f"{duration:.2f}s track.")
        fin, fout = float(fade_in_seconds or 0), float(fade_out_seconds or 0)
        fit_said = ""
        if fit_seconds is not None:
            # Work out the source window that fills fit_seconds at this tempo,
            # then where in it the music should start to fade.
            fit = float(fit_seconds)
            target = lo + fit * speed
            hi = min(target, duration) if duration else target
            shape = await _analyze_path(path, duration)
            # A quiet point in the first half would fade out most of the cut.
            near = [q["at_seconds"] for q in shape["quiet_points"]
                    if lo + fit * speed / 2 <= q["at_seconds"] < hi]
            heard = (hi - lo) / speed
            least = min(2.0, fit / 3)
            if near:
                quiet = max(near)
                fout = min(max(fout, (hi - quiet) / speed, least), heard)
                fit_said = (f", fitted to {fit:g}s: the music fades out from the quiet point "
                            f"at {_mmss(quiet)}")
            else:
                fout = min(max(fout, min(3.0, fit / 3)), heard)
                fit_said = (f", fitted to {fit:g}s: no quiet point near the end, so it fades "
                            f"out over the last {fout:.1f}s")
            if heard < fit - 0.01:
                fit_said += f", then {fit - heard:.1f}s of silence where the track runs out"
            span = fit
        else:
            hi = float(end_seconds) if end_seconds is not None else duration
            if hi is None:
                return say("The length of this track could not be read, so pass end_seconds.")
            if duration:
                hi = min(hi, duration)
            if hi <= lo:
                return say(f"The window is empty: start {lo:.2f}s is not before end "
                           f"{hi:.2f}s.")
            heard = span = (hi - lo) / speed
        if fin + fout > heard:
            return say(f"The fades ({fin:g}s in, {fout:g}s out) are longer than the "
                       f"{heard:.2f}s window.")

        filters = []
        if speed != 1.0:
            filters.append(f"atempo={speed:g}")
        if gain_db:
            filters.append(f"volume={float(gain_db):g}dB")
        if fin:
            filters.append(f"afade=t=in:st=0:d={fin:.3f}")
        if fout:
            filters.append(f"afade=t=out:st={heard - fout:.3f}:d={fout:.3f}")
        post = ([f"apad=whole_dur={span:.3f}", f"atrim=duration={span:.3f}"]
                if fit_seconds is not None else [])
        codec_args, codec_said = _codec_for(fmt, track["bitrate_kbps"])

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, f"cut.{fmt}")
            inputs = ["-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}", "-i", path]
            graph = f"[0:a:0]{','.join(filters) or 'anull'}[mix]"
            try:
                await _render(inputs, graph, post, normalize_lufs, out_path, codec_args)
            except asyncio.TimeoutError:
                return say(f"Cutting {span:.0f}s took longer than five minutes and was "
                           "stopped. Ask for a shorter window.")
            size = os.path.getsize(out_path)
            if size > cap:
                return say(_over_cap("This window", span, size, fmt))
            with open(out_path, "rb") as fh:
                data = fh.read()

        name = f"{base_name}-{lo:.0f}-{hi:.0f}.{fmt}"
        shaped = []
        if fin:
            shaped.append(f"{fin:g}s fade in")
        if fout and fit_seconds is None:
            shaped.append(f"{fout:g}s fade out")
        if speed != 1.0:
            shaped.append(f"tempo {speed:g}x")
        if gain_db:
            shaped.append(f"gain {float(gain_db):+g} dB")
        if normalize_lufs is not None:
            shaped.append(f"normalized to {float(normalize_lufs):g} LUFS")
        said = (f"{title} by {artist}: {_mmss(lo)} to {_mmss(hi)} of {_mmss(duration)}, "
                f"{span:.2f}s long, {size / 1048576:.1f} MB, {codec_said}"
                + (f", {', '.join(shaped)}" if shaped else "") + fit_said
                + f". Suggested file name: {name}.")
        return [TextContent(type="text", text=said),
                EmbeddedResource(type="resource", resource=BlobResourceContents(
                    uri=f"{uri_base}/{name}", mimeType=MUSIC_FORMATS[fmt],
                    blob=base64.b64encode(data).decode("ascii")))]
    except MusicRefused as exc:
        return say(str(exc))
    except MusicUnavailable as exc:
        return say(str(exc))
    except FFmpegMissing:
        return say("ffmpeg is not installed in this container; rebuild the image.")
    except Exception as exc:  # noqa: BLE001
        return say(_error(exc))


@mcp.tool(
    name="music_analyze",
    annotations={
        "title": "See the shape of a track: loudness, silences, quiet points, peaks",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def music_analyze(
    track_id: Annotated[str, Field(description="A track_id from music_search.")],
) -> str:
    """The loudness shape of a track, for choosing where to cut without listening.

    quiet_points are the dips of the loudness curve, at least 5s apart: natural
    places to start or end a cut (music_get_track's fit_seconds ends on one).
    peaks are the loudest moments, at least 5s apart: the climaxes. Measured by
    ffmpeg's ebur128 and silencedetect.

    Returns:
        str: JSON {"track_id", "title", "artist", "duration_seconds",
        "integrated_lufs", "true_peak_db", "loudness": [short-term LUFS for each
        second, floored at -70], "silences": [{"start", "end"}] (below -40 dB for
        0.5s or more), "quiet_points": [{"at_seconds", "lufs"}] (up to 12),
        "peaks": [{"at_seconds", "lufs"}] (up to 8)}. On failure, why.
    """
    try:
        if not _TRACK_ID_RE.match(track_id or ""):
            _music_root()
        real_root, tracks = await _music_index()
        track, path = _find_track(real_root, tracks, track_id)
        try:
            shape = await _analyze_path(path, track["duration_seconds"])
        except asyncio.TimeoutError:
            return "Measuring this track took longer than five minutes and was stopped."
        return json.dumps({"track_id": track_id, "title": track["title"],
                           "artist": track["artist"], **shape}, ensure_ascii=False)
    except (MusicRefused, MusicUnavailable) as exc:
        return str(exc)
    except FFmpegMissing:
        return "ffmpeg is not installed in this container; rebuild the image."
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


class MusicSegment(BaseModel):
    """One cut of a soundtrack."""
    model_config = ConfigDict(extra="forbid")

    track_id: str = Field(description="A track_id from music_search.")
    start_seconds: float = Field(description="Where the cut starts in its track.")
    end_seconds: float = Field(description="Where the cut ends in its track.")
    gain_db: Optional[float] = Field(default=None,
                                     description="This cut's level, -20 to +10 dB.")


@mcp.tool(
    name="music_compose",
    annotations={
        "title": "Join cuts of tracks into one soundtrack file",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def music_compose(
    segments: Annotated[List[MusicSegment], Field(
        description="1 to 12 cuts in playing order, from any tracks.")],
    crossfade_seconds: Annotated[float, Field(
        description="Overlap between neighbouring cuts, 0 to 10s. 0 butts them together.")] = 2,
    fade_in_seconds: Annotated[float, Field(description="Fade in at the start.")] = 0,
    fade_out_seconds: Annotated[float, Field(description="Fade out at the end.")] = 3,
    normalize_lufs: Annotated[Optional[float], Field(
        description="Set the whole result's loudness, -40 to -5 LUFS, by a two-pass "
                    "loudnorm.")] = None,
    format: Annotated[str, Field(description="mp3 or wav.")] = "mp3",
) -> list:
    """Return one soundtrack FILE made of several cuts joined with crossfades.

    Each cut is a window of a track from music_search, with its own gain if
    asked; music_analyze shows where a track's quiet points and peaks are.
    Neighbours overlap by crossfade_seconds, so the result is the sum of the
    cuts less one crossfade per join. It arrives as music_get_track's does, an
    embedded resource under the same MCP_VIDEO_CLIP_MAX_MB cap.

    Returns:
        list: a TextContent line (total length, each segment and where it begins
        in the result, size, codec, suggested file name), then an
        EmbeddedResource with the audio. On failure, a single TextContent saying why.
    """
    import tempfile

    def say(text: str) -> list:
        return [TextContent(type="text", text=text)]

    try:
        fmt = (format or "mp3").strip().lower()
        if fmt not in MUSIC_FORMATS:
            return say(f"format must be mp3 or wav, not {format!r}.")
        count = len(segments or [])
        if not 1 <= count <= MAX_SEGMENTS:
            return say(f"segments must hold 1 to {MAX_SEGMENTS} cuts, not {count}.")
        _in_range("crossfade_seconds", crossfade_seconds, CROSSFADE_RANGE, "s")
        _in_range("normalize_lufs", normalize_lufs, NORMALIZE_LUFS_RANGE, " LUFS")
        fin, fout = float(fade_in_seconds or 0), float(fade_out_seconds or 0)
        if fin < 0 or fout < 0:
            return say("fade_in_seconds and fade_out_seconds cannot be negative.")

        real_root, tracks = await _music_index()
        cuts = []
        for i, seg in enumerate(segments):
            where = f"segments[{i}]"
            track, path = _find_track(real_root, tracks, seg.track_id, f"{where}.track_id: ")
            _in_range(f"{where}.gain_db", seg.gain_db, GAIN_DB_RANGE, " dB")
            lo, hi = float(seg.start_seconds), float(seg.end_seconds)
            duration = track["duration_seconds"]
            if lo < 0:
                return say(f"{where}.start_seconds cannot be negative.")
            if duration and lo >= duration:
                return say(f"{where}.start_seconds {lo:g} is past the end of this "
                           f"{duration:.2f}s track.")
            if duration:
                hi = min(hi, duration)
            if hi <= lo:
                return say(f"{where}.end_seconds {seg.end_seconds:g} is not after "
                           f"start_seconds {lo:g}.")
            cuts.append({"track": track, "path": path, "lo": lo, "hi": hi, "span": hi - lo,
                         "gain": float(seg.gain_db or 0)})

        fade = float(crossfade_seconds) if count > 1 else 0.0
        for i, cut in enumerate(cuts):
            joins = (i > 0) + (i < count - 1)
            if fade * joins > cut["span"] + 1e-6:
                return say(f"crossfade_seconds {fade:g} is too long for segments[{i}], which "
                           f"is {cut['span']:.2f}s: it overlaps {joins} neighbour"
                           f"{'s' if joins > 1 else ''}, so it needs at least "
                           f"{fade * joins:g}s.")
        begins, at = [], 0.0
        for cut in cuts:
            begins.append(at)
            at += cut["span"] - fade
        total = at + fade
        if fin + fout > total:
            return say(f"The fades ({fin:g}s in, {fout:g}s out) are longer than the "
                       f"{total:.2f}s result.")

        inputs: List[str] = []
        parts: List[str] = []
        for i, cut in enumerate(cuts):
            inputs += ["-ss", f"{cut['lo']:.3f}", "-t", f"{cut['span']:.3f}", "-i", cut["path"]]
            level = f",volume={cut['gain']:g}dB" if cut["gain"] else ""
            parts.append(f"[{i}:a:0]aresample={OUT_RATE},"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo{level}[s{i}]")
        if count == 1:
            parts.append("[s0]anull[joined]")
        elif fade > 0:
            prev = "s0"
            for i in range(1, count):
                label = "joined" if i == count - 1 else f"x{i}"
                parts.append(f"[{prev}][s{i}]acrossfade=d={fade:.3f}:c1=tri:c2=tri[{label}]")
                prev = label
        else:
            parts.append("".join(f"[s{i}]" for i in range(count))
                         + f"concat=n={count}:v=0:a=1[joined]")
        fades = []
        if fin:
            fades.append(f"afade=t=in:st=0:d={fin:.3f}")
        if fout:
            fades.append(f"afade=t=out:st={total - fout:.3f}:d={fout:.3f}")
        parts.append(f"[joined]{','.join(fades) or 'anull'}[mix]")
        codec_args, codec_said = _codec_for(
            fmt, max((c["track"]["bitrate_kbps"] or MAX_MP3_KBPS) for c in cuts))

        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, f"soundtrack.{fmt}")
            try:
                await _render(inputs, ";".join(parts), [], normalize_lufs, out_path,
                              codec_args)
            except asyncio.TimeoutError:
                return say(f"Making {total:.0f}s took longer than five minutes and was "
                           "stopped. Ask for fewer or shorter segments.")
            size = os.path.getsize(out_path)
            if size > VIDEO_CLIP_MAX_MB * 1024 * 1024:
                return say(_over_cap("This soundtrack", total, size, fmt))
            with open(out_path, "rb") as fh:
                data = fh.read()

        listed = "; ".join(
            f"{i + 1}) {c['track']['title'] or 'track'} by "
            f"{c['track']['artist'] or 'unknown artist'} {_mmss(c['lo'])}-{_mmss(c['hi'])}"
            + (f" at {c['gain']:+g} dB" if c["gain"] else "")
            + f", begins at {_mmss(b)}"
            for i, (c, b) in enumerate(zip(cuts, begins)))
        shaped = [f"{fade:g}s crossfades" if count > 1 and fade else
                  ("butt joins" if count > 1 else "")]
        if fin:
            shaped.append(f"{fin:g}s fade in")
        if fout:
            shaped.append(f"{fout:g}s fade out")
        if normalize_lufs is not None:
            shaped.append(f"normalized to {float(normalize_lufs):g} LUFS")
        shaped = [s for s in shaped if s]
        name = f"soundtrack-{total:.0f}s.{fmt}"
        digest = hashlib.sha256(json.dumps(
            [[c["track"]["track_id"], c["lo"], c["hi"], c["gain"]] for c in cuts]
            + [fade, fin, fout, normalize_lufs, fmt]).encode()).hexdigest()[:16]
        said = (f"Soundtrack of {count} segment{'s' if count > 1 else ''}, {_mmss(total)} "
                f"({total:.2f}s), {size / 1048576:.1f} MB, {codec_said}"
                + (f", {', '.join(shaped)}" if shaped else "")
                + f". Segments: {listed}. Suggested file name: {name}.")
        return [TextContent(type="text", text=said),
                EmbeddedResource(type="resource", resource=BlobResourceContents(
                    uri=f"music://compose/{digest}/{name}", mimeType=MUSIC_FORMATS[fmt],
                    blob=base64.b64encode(data).decode("ascii")))]
    except (MusicRefused, MusicUnavailable) as exc:
        return say(str(exc))
    except FFmpegMissing:
        return say("ffmpeg is not installed in this container; rebuild the image.")
    except Exception as exc:  # noqa: BLE001
        return say(_error(exc))


# --------------------------------------------------------------------------- catalog
# What a model saw when it looked, kept (catalog.py) so the next question costs a
# lookup and not another look: CLIP ranks everything and rejects nothing, and says
# neither which of ten shots is the good one nor where in a clip the moment is.

CATALOG_DB = os.environ.get("CATALOG_DB", "").strip() or "/models/catalog.sqlite"
CATALOG = catalog.Catalog(CATALOG_DB)
SHEET_MAX = 24
SHEET_LONG_EDGE = 1536
_DAY = r"^\d{4}-\d{2}-\d{2}$"


def _compact(answer: Any) -> str:
    return json.dumps(answer, ensure_ascii=False, separators=(",", ":"))


def _seconds(value: Any) -> Optional[float]:
    """Immich's duration - milliseconds, or 0:00:07.750 - in seconds."""
    if isinstance(value, (int, float)):
        return round(value / 1000, 1) or None
    try:
        h, m, s = str(value).split(":")
        return round(int(h) * 3600 + int(m) * 60 + float(s), 1) or None
    except ValueError:
        return None


def _shape(width: Any, height: Any, turned: bool) -> Optional[str]:
    if not width or not height:
        return None
    if turned:
        width, height = height, width
    return "square" if width == height else "landscape" if width > height else "portrait"


def _file_facts(asset: Dict[str, Any]) -> Dict[str, Any]:
    """What the catalog keeps of the file itself, from what Immich says of it."""
    exif = asset.get("exifInfo") or {}
    taken = asset.get("fileCreatedAt")
    is_video = asset.get("type") == "VIDEO"
    return {
        "asset_id": asset.get("id"),
        "filename": asset.get("originalFileName"),
        "stamp": catalog.stamp(taken),
        "size": exif.get("fileSizeInByte"),
        "type": "video" if is_video else "image",
        "taken": _local_iso(taken, asset.get("localDateTime")) or taken,
        "seconds": _seconds(asset.get("duration")) if is_video else None,
        # Of a photo. A video's rotation is only in the file: immich_catalog_write probes it.
        "shape": None if is_video else _shape(
            exif.get("exifImageWidth"), exif.get("exifImageHeight"),
            str(exif.get("orientation")) in ("5", "6", "7", "8")),
    }


class CatalogMoment(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    start: float = Field(..., ge=0, description="Seconds into the video.")
    end: float = Field(..., ge=0, description="Seconds into the video.")
    what: str = Field(..., min_length=1, description="What happens, in a few words.")
    quality: Optional[int] = Field(default=None, ge=1, le=5)


class CatalogEntry(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    asset_id: str = Field(..., min_length=1)
    caption: str = Field(default="", min_length=1, description="What is seen, one short sentence in English.")
    quality: Optional[int] = Field(default=None, ge=1, le=5, description=(
        "How much it deserves to be shown: 1 unusable, 3 ordinary, 4 good, 5 among the best."))
    place: Optional[str] = Field(default=None, description="The city, park or highlight.")
    spot: Optional[str] = Field(default=None, description="The exact spot in it, when known.")
    activity: Optional[str] = Field(default=None, description="What was being done: 'trek'.")
    kinds: List[str] = Field(default=[], description=(
        "What it is a picture of, one word each: landscape, glacier, food, people, animal, hotel."))
    people: List[str] = Field(default=[], description=(
        "Who is in it. Leave out to keep the ones Immich recognises."))
    moments: List[CatalogMoment] = Field(default=[], description=(
        "A video's stretches worth using, by what the frames showed."))
    similar_to: Optional[str] = Field(default=None, description=(
        "The asset id of the best of the near-identical shots this one belongs to; null when "
        "it stands alone."))
    day: Optional[str] = Field(default=None, pattern=_DAY, description=(
        "The local day it belongs to, when not the one the file says."))


async def _living(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The row with an asset id that answers now, or None when the file is gone.

    An uploaded copy that was removed after its original was mounted leaves the
    row pointing at nothing; the mounted file has the same name and capture time.
    """
    try:
        asset = await _get_json(f"/api/assets/{row['asset_id']}")
        if not asset.get("isTrashed"):
            return row
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (400, 404):
            raise
    named = await _search_all({"originalFileName": row["filename"], "withExif": True})
    for asset in named:
        facts = _file_facts(asset)
        if (facts["asset_id"] != row["asset_id"] and not asset.get("isTrashed")
                and catalog.same_file(row, facts["filename"], facts["stamp"], facts["size"])
                and CATALOG.move(row["id"], facts["asset_id"])):
            return {**row, "asset_id": facts["asset_id"]}
    return None


async def _hearts(rows: List[Dict[str, Any]]) -> set:
    """The ids of the rows whose file is a favourite in Immich, on this copy or another."""
    stamps = [r["stamp"] for r in rows if r["stamp"]]
    if not stamps:
        return set()
    end = _parse_ts(max(stamps)) + timedelta(seconds=1)
    found = await _search_all({"isFavorite": True, "takenAfter": min(stamps),
                               "takenBefore": end.isoformat().replace("+00:00", "Z")})
    ids = {a.get("id") for a in found}
    files = {((a.get("originalFileName") or "").casefold(), catalog.stamp(a.get("fileCreatedAt")))
             for a in found}
    return {r["id"] for r in rows if r["asset_id"] in ids
            or ((r["filename"] or "").casefold(), r["stamp"]) in files}


def _entry(row: Dict[str, Any], favorite: bool, others: int) -> Dict[str, Any]:
    """One found item, without the fields that say nothing."""
    said = {
        "asset_id": row["asset_id"],
        "when": (row["taken"] or "")[:16].replace("T", " "),
        "type": row["type"], "seconds": row["seconds"], "shape": row["shape"],
        "place": row["place"], "spot": row["spot"], "activity": row["activity"],
        "quality": row["quality"], "loved": bool(row["loved"]), "favorite": favorite,
        "kinds": row["kinds"], "people": row["people"], "caption": row["caption"],
        "moments": row["moments"], "similar": others,
    }
    return {k: v for k, v in said.items() if v}


def _overview(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    days = sorted(r["day"] for r in rows if r["day"])
    return {"items": len(rows), "videos": sum(r["type"] == "video" for r in rows),
            "loved": sum(bool(r["loved"]) for r in rows),
            "days": [days[0], days[-1]] if days else [],
            **{plural: catalog.tally(rows, name) for plural, name in (
                ("places", "place"), ("spots", "spot"), ("activities", "activity"),
                ("kinds", "kinds"), ("people", "people"))}}


@mcp.tool(
    name="immich_catalog_find",
    annotations={
        "title": "Find the best photos and video moments",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_catalog_find(
    place: Annotated[Optional[str], Field(
        description="A place or a spot in it, as the overview spells it.")] = None,
    activity: Annotated[Optional[str], Field(
        description="An activity as the overview spells it, e.g. 'trek'.")] = None,
    kinds: Annotated[Optional[List[str]], Field(
        description="Only items with ALL of these kinds, e.g. ['food'].")] = None,
    people: Annotated[Optional[List[str]], Field(
        description="Only items with ALL of these people in them.")] = None,
    text: Annotated[Optional[str], Field(
        description="A few words of what is seen, in English: 'ice falling'. At least half of "
                    "them must be in the item's words; more of them ranks higher.")] = None,
    day_from: Annotated[Optional[str], Field(
        description="First local day, 2026-01-31.", pattern=_DAY)] = None,
    day_to: Annotated[Optional[str], Field(
        description="Last local day, itself included.", pattern=_DAY)] = None,
    type: Annotated[Optional[AssetKind], Field(  # noqa: A002 - as immich_search has it
        description="'image' or 'video'.")] = None,
    shape: Annotated[Optional[str], Field(
        description="'portrait', 'landscape' or 'square'.",
        pattern="^(portrait|landscape|square)$")] = None,
    min_quality: Annotated[Optional[int], Field(
        description="1-5; 4 is good, 5 is among the best.", ge=1, le=5)] = None,
    loved: Annotated[Optional[bool], Field(
        description="true: only what its owner picked, or marked a favourite in Immich.")] = None,
    include_similar: Annotated[bool, Field(
        description="Also the near-identical shots a better one stands for.")] = False,
    order: Annotated[str, Field(
        description="'best' first, or by 'time' - still the best `limit` of them.",
        pattern="^(best|time)$")] = "best",
    limit: Annotated[int, Field(description="Max items (1-100).", ge=1, le=100)] = 20,
) -> str:
    """The photos and videos to use, from the catalog of what is in each of them.

    Try this before immich_search: every item in the catalog was looked at, so the
    answer names the good ones, one of each run of near-identical shots, and for a
    video the seconds worth cutting. immich_search covers what is not catalogued.

    Called with no arguments it answers with the overview: every place, spot,
    activity, kind and person there is, with counts. Read it once, then filter by
    those exact words rather than by `text`.

    Returns:
        str: JSON. The overview, or
        {
          "matched": int,            (how many there are; `limit` of them are here)
          "all": {...},              (what every item below has in common)
          "items": [{"asset_id", "when": local time, "type", "seconds": length of a video,
                     "shape", "place", "spot", "activity", "quality": 1-5, "loved", "favorite",
                     "kinds", "people", "caption",
                     "moments": [{"start", "end": seconds, "what", "quality"?}],
                     "similar": how many near-identical shots it stands for}]
        }
        A field that says nothing is left out. asset_id feeds immich_get_image,
        immich_get_video_clip, immich_contact_sheet and immich_add_to_album.
    """
    try:
        everything = CATALOG.rows()
        asked = catalog.words(text or "")
        if not (place or activity or kinds or people or asked or day_from or day_to or type
                or shape or min_quality or loved):
            return _compact(_overview(everything))
        others: Dict[int, int] = {}
        for row in everything:
            if row["similar_to"]:
                others[row["similar_to"]] = others.get(row["similar_to"], 0) + 1

        def has(values: List[str], wanted: Optional[List[str]]) -> bool:
            return all(any(catalog.same(v, w) for v in values) for w in wanted or [])

        rows = [r for r in everything
                if (include_similar or not r["similar_to"])
                and (not place or catalog.same(r["place"], place) or catalog.same(r["spot"], place))
                and (not activity or catalog.same(r["activity"], activity))
                and has(r["kinds"], kinds) and has(r["people"], people)
                and (not day_from or (r["day"] or "") >= day_from)
                and (not day_to or (r["day"] or "9") <= day_to)
                and (type is None or r["type"] == type.value)
                and (not shape or r["shape"] == shape)
                and (not min_quality or (r["quality"] or 0) >= min_quality)
                and catalog.hits(r, asked) * 2 >= len(asked)]
        hearts = await _hearts(rows)
        if loved:
            rows = [r for r in rows if r["loved"] or r["id"] in hearts]
        rows.sort(key=lambda r: (-catalog.hits(r, asked), -r["loved"], r["id"] not in hearts,
                                 -(r["quality"] or 0), r["stamp"] or ""))
        kept: List[Dict[str, Any]] = []
        gone = 0
        while len(kept) < limit and len(kept) + gone < len(rows):
            at = len(kept) + gone
            alive = await asyncio.gather(*(_living(r) for r in rows[at:at + min(limit - len(kept), 10)]))
            kept.extend(r for r in alive if r)
            gone += sum(r is None for r in alive)
        if order == "time":
            kept.sort(key=lambda r: r["stamp"] or "")
        items = [_entry(r, r["id"] in hearts, 0 if include_similar else others.get(r["id"], 0))
                 for r in kept]
        answer: Dict[str, Any] = {"matched": len(rows) - gone}
        if items:
            alike = catalog.shared(items, ("type", "shape", "place", "spot", "activity"))
            if alike:
                answer["all"] = alike
            answer["items"] = items
        else:
            answer["note"] = "Nothing in the catalog fits all of that. What it holds:"
            answer["overview"] = _overview(everything)
        return _compact(answer)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


async def _sheet(assets: List[Dict[str, Any]]) -> ImageContent:
    """The assets as one numbered picture, in reading order."""
    gate = asyncio.Semaphore(8)

    async def picture(asset: Dict[str, Any]) -> Optional[bytes]:
        async with gate:
            try:
                resp = await _request("GET", f"/api/assets/{asset['id']}/thumbnail",
                                      params={"size": "preview"})
            except httpx.HTTPStatusError:
                return None  # no rendition yet: its number stays, on an empty cell
        return resp.content

    pictures = await asyncio.gather(*(picture(a) for a in assets))
    return _numbered(pictures, [a.get("type") == "VIDEO" for a in assets])


def _numbered(pictures: List[Optional[bytes]], videos: List[bool]) -> ImageContent:
    """Pictures as one, each with its number; None leaves its cell empty."""
    columns = next(c for c in (1, 2, 3, 4, 6) if c * (c if c < 6 else 4) >= len(pictures) or c == 6)
    cell = min(SHEET_LONG_EDGE // columns, 768)
    sheet = PILImage.new("RGB", (cell * columns, cell * math.ceil(len(pictures) / columns)), "black")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=24)
    for n, (picture, video) in enumerate(zip(pictures, videos)):
        x, y = cell * (n % columns), cell * (n // columns)
        if picture is not None:
            img = PILImage.open(io.BytesIO(picture)).convert("RGB")
            img.thumbnail((cell - 4, cell - 4), PILImage.LANCZOS)
            sheet.paste(img, (x + (cell - img.width) // 2, y + (cell - img.height) // 2))
        label = str(n + 1)
        if video:
            label += " video"
        box = draw.textbbox((x + 8, y + 6), label, font=font)
        draw.rectangle((box[0] - 6, box[1] - 4, box[2] + 6, box[3] + 4), fill="black")
        draw.text((x + 8, y + 6), label, font=font, fill="yellow")
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=85, optimize=True)
    return ImageContent(type="image", data=base64.b64encode(buf.getvalue()).decode("ascii"),
                        mimeType="image/jpeg")


@mcp.tool(
    name="immich_contact_sheet",
    annotations={
        "title": "See up to 24 photos in one image",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_contact_sheet(
    asset_ids: Annotated[List[str], Field(
        description="Up to 24 asset ids, in the order to number them.",
        min_length=1, max_length=SHEET_MAX)],
) -> list:
    """Look at many photos at once: one image with a number on each.

    Costs about what one full photo does. Fewer ids make bigger pictures: 24 are
    enough to say what each shows, 4 to choose between near-identical shots. A video
    shows its poster frame; immich_get_video_frames looks inside it.

    Returns:
        list: [ImageContent], numbered from 1 in the order of asset_ids, or a
        single TextContent saying what went wrong.
    """
    try:
        return [await _sheet(list(await asyncio.gather(*(_asset(i) for i in asset_ids))))]
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


@mcp.tool(
    name="immich_catalog_todo",
    annotations={
        "title": "What the catalog does not hold yet",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def immich_catalog_todo(
    taken_after: Annotated[Optional[str], Field(
        description="ISO date or datetime, with an offset for local time.")] = None,
    taken_before: Annotated[Optional[str], Field(
        description="ISO date or datetime; a bare date includes that whole day.")] = None,
    album_id: Annotated[Optional[str], Field(
        description="Only assets in this album.")] = None,
    type: Annotated[Optional[AssetKind], Field(  # noqa: A002
        description="'image' or 'video'.")] = None,
    limit: Annotated[int, Field(
        description="How many to show (1-24).", ge=1, le=SHEET_MAX)] = SHEET_MAX,
) -> list:
    """The next items nobody has looked at, oldest first, with one picture of them all.

    Give at least a date or an album. Look, write what you see with
    immich_catalog_write, and call again until `left` is 0. A file Immich lists
    twice - uploaded, and in a mounted folder - is asked about once.

    Returns:
        list: a TextContent with JSON {"left": int, "items": [{"n": int, "asset_id",
        "when": local time, "seconds": length of a video, "city"}]}, then an
        ImageContent with the same numbers on it. Look into a video with
        immich_get_video_frames before writing its moments.
    """
    try:
        body: Dict[str, Any] = {"withExif": True, "order": "asc"}
        after = _search_time(taken_after, "taken_after", end_of_day=False)
        before = _search_time(taken_before, "taken_before", end_of_day=True)
        if not (after or before or (album_id or "").strip()):
            raise SearchRefused("Give taken_after, taken_before or album_id: this asks what is "
                                "missing in a stretch of the library, not in all of it.")
        if after:
            body["takenAfter"] = after
        if before:
            body["takenBefore"] = before
        if album_id and album_id.strip():
            _check_album_id(album_id.strip())
            body["albumIds"] = [album_id.strip()]
        if type is not None:
            body["type"] = "VIDEO" if type == AssetKind.VIDEO else "IMAGE"
        found = sorted(await _search_all(body), key=lambda a: a.get("fileCreatedAt") or "")
        # Rows and then assets, by name: the ones already seen that may be the same file.
        seen: Dict[str, List[Dict[str, Any]]] = {}
        ids = set()
        for row in CATALOG.rows():
            ids.add(row["asset_id"])
            seen.setdefault((row["filename"] or "").casefold(), []).append(row)
        left = []
        for asset in found:
            facts = _file_facts(asset)
            alike = seen.setdefault((facts["filename"] or "").casefold(), [])
            if facts["asset_id"] in ids or any(
                    catalog.same_file(r, facts["filename"], facts["stamp"], facts["size"])
                    for r in alike):
                continue
            alike.append(facts)
            left.append((asset, facts))
        page = left[:limit]
        items = [{k: v for k, v in (
            ("n", n), ("asset_id", facts["asset_id"]),
            ("when", (facts["taken"] or "")[:16].replace("T", " ")), ("seconds", facts["seconds"]),
            ("city", (asset.get("exifInfo") or {}).get("city"))) if v}
            for n, (asset, facts) in enumerate(page, 1)]
        said = [TextContent(type="text", text=_compact({"left": len(left), "items": items}))]
        return said + ([await _sheet([asset for asset, _ in page])] if page else [])
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


# --------------------------------------------------------------------------- writes
# On the main port, registered only when MCP_MODE=full. In read mode these tools do not
# exist there at all - they are absent from tools/list, so there is nothing for a client
# to talk itself into.
#
# One rule holds across everything below: NOTHING HERE DESTROYS AN ASSET IN IMMICH.
# immich_delete_file does delete a file for good, only in a folder FILE_ROOTS names.
#
#   immich_delete_album      removes the album, never its contents (Immich's own
#                            behaviour - assets outlive the albums that held them)
#   immich_remove_from_album takes assets out of an album, leaving them in the library
#   immich_trash_assets      moves to Immich's trash, which keeps them for the retention
#                            period configured on the server (30 days by default)
#   immich_restore_assets    brings them back
#
# The Immich API takes a `force` flag on asset deletion that bypasses the trash and
# erases immediately. It is never sent. Deliberately there is no tool, and no argument,
# that can reach it: an agent acting on a misheard "clean that up" should cost a click
# to undo, not a photograph. Emptying the trash is done in Immich's own UI, by a human.

# What a caller token (MCP_CALLER_TOKENS, and duet's) reaches, whatever
# MCP_MODE says: every read tool registered above, held to the caller's caps, and what is
# registered on `caller_mcp` below: the tools that add, the page to pick photos on and the
# pick itself, the files under FILE_ROOTS, and the move to Immich's trash. A tool
# registered on `mcp` below this line is not a caller's.

# The argument that sets the size, per tool, and the most a caller may ask of it.
CALLER_CAPS = {"immich_get_image": ("max_dimension", CALLER_LONG_EDGE),
               "immich_get_video_frames": ("max_dimension", CALLER_LONG_EDGE),
               "immich_get_video_clip": ("max_height", CALLER_CLIP_P)}


class CallerMCP(FastMCP):
    """The server behind the private listener: every call is marked as a caller's."""

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        mark = _for_a_caller.set(True)
        try:
            return await super().call_tool(name, arguments)
        finally:
            _for_a_caller.reset(mark)


def _caller_tool(tool: Tool) -> Tool:
    """The tool as a caller reads it: its cap is in the schema too."""
    if tool.name not in CALLER_CAPS:
        return tool
    arg, most = CALLER_CAPS[tool.name]
    parameters = copy.deepcopy(tool.parameters)
    schema = parameters["properties"][arg]
    schema["maximum"] = min(schema["maximum"], most)
    schema["default"] = min(schema["default"], most)
    return tool.model_copy(update={"parameters": parameters})


caller_mcp = CallerMCP("immich_mcp", **_TRANSPORT,
                       tools=[_caller_tool(t) for t in mcp._tool_manager.list_tools()])


@caller_mcp.tool(
    name="immich_create_album",
    annotations={"title": "Create an Immich album", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def immich_create_album(
    name: Annotated[str, Field(description="Album name.")],
    description: Annotated[Optional[str], Field(description="Optional description.")] = None,
) -> str:
    """Create a new, empty album.

    Returns:
        str: JSON {"album_id": str, "name": str} or an error string.
    """
    try:
        payload: Dict[str, Any] = {"albumName": name}
        if description:
            payload["description"] = description
        a = (await _request("POST", "/api/albums", json=payload)).json()
        return json.dumps({"album_id": a.get("id"), "name": a.get("albumName")},
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@caller_mcp.tool(
    name="immich_add_to_album",
    annotations={"title": "Add existing assets to an album", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def immich_add_to_album(
    album_id: Annotated[str, Field(description="Target album id.")],
    asset_ids: Annotated[List[str], Field(description="Asset ids to add.")],
) -> str:
    """Add assets that already exist in Immich to an album. Never removes any.

    Returns:
        str: JSON list of {"id": str, "success": bool, "error": str|null}
             or an error string.
    """
    try:
        _check_album_id(album_id)
        for asset in asset_ids:
            _check_asset_id(asset)
        r = (await _request("PUT", f"/api/albums/{album_id}/assets",
                            json={"ids": asset_ids})).json()
        return json.dumps(r, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@caller_mcp.tool(
    name="immich_tag_assets",
    annotations={"title": "Tag assets by tag name", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def immich_tag_assets(
    tag: Annotated[str, Field(description="Tag name, created if absent. A slash nests: "
                                          "Trips/Rome is the tag Rome under Trips.")],
    asset_ids: Annotated[List[str], Field(description="Asset ids to tag.")],
) -> str:
    """Put a tag on assets that already exist in Immich. Never removes one.

    Returns:
        str: JSON {"tag_id": str, "tag": str,
                   "assets": [{"id": str, "success": bool, "error": str|null}]}
             where error "duplicate" means the asset already had the tag,
             or an error string.
    """
    try:
        # Checked before the tag is made, so a refused call leaves no empty tag.
        name = "/".join(part.strip() for part in tag.split("/") if part.strip())
        ids = list(dict.fromkeys(i.strip() for i in asset_ids))
        if not name:
            return "Nothing was tagged: the tag has no name."
        if not ids:
            return "Nothing was tagged: asset_ids is empty."
        if not all(_UUID_RE.match(i) for i in ids):
            return "Nothing was tagged: asset_ids must be ids from a listing or a search."
        made = (await _request("PUT", "/api/tags", json={"tags": [name]})).json()[0]
        done = (await _request("PUT", f"/api/tags/{made['id']}/assets", json={"ids": ids})).json()
        return json.dumps({"tag_id": made["id"], "tag": made.get("value") or name, "assets": done},
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# The page's words, by language: he reads it on his phone, whoever made it.
PICKER_WORDS = {
    "he": {"dir": "rtl", "hint": "נגיעה בתמונה מגדילה אותה, והלב מסמן את מה שאהבת.",
           "copy": "העתקה", "send": "שליחה לקלוד", "close": "סגירה",
           "love": "אהבתי את", "photo": "תמונה", "count": "בחרת #", "mine": "אהבתי בדף",
           "copied": "הועתק. נשאר להדביק בצ'אט.", "sent": "כדאי לבדוק בצ'אט.",
           "failed": "ייתכן שזה לא נשלח. אפשר להעתיק:"},
    "en": {"dir": "ltr", "hint": "Tap a photo to see it large; the heart marks the ones you love.",
           "copy": "Copy", "send": "Send to Claude", "close": "Close",
           "love": "Love", "photo": "Photo", "count": "# chosen", "mine": "I love, on page",
           "copied": "Copied. Paste it in the chat.", "sent": "Check the chat.",
           "failed": "This may not have been sent. Copy it:"},
}
PICKER_MAX = 60
PICKER_LONG_EDGE = 900
PICKER_MAX_BYTES = 15 * 1024 * 1024  # an artifact page may hold 16 MiB


@caller_mcp.tool(
    name="immich_picker_page",
    annotations={"title": "A page to choose the photos one loves", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def immich_picker_page(
    asset_ids: Annotated[List[str], Field(
        description="What to show, in this order, e.g. from immich_catalog_find.",
        min_length=1, max_length=PICKER_MAX)],
    title: Annotated[str, Field(
        description="The page's heading, in the reader's language.", min_length=1, max_length=80)],
    language: Annotated[str, Field(
        description="Of the page's own words.", pattern="^(he|en)$")] = "he",
) -> list:
    """A finished web page of these photos where a person marks the ones they love.

    Save the file and show it as it is - in Claude, publish it as an artifact. It is one
    HTML file with the pictures inside, so it needs nothing from this server. The person
    taps hearts and sends or copies back one line with the page's code and the numbers;
    give both to immich_catalog_pick. A video shows its poster and its length.

    Returns:
        list: [TextContent with the page's code, EmbeddedResource (text/html)] or a
        single TextContent saying what went wrong.
    """
    try:
        assets = await asyncio.gather(*(_asset(i) for i in asset_ids))
        gate = asyncio.Semaphore(8)

        async def shown(asset: Dict[str, Any]) -> Dict[str, Any]:
            async with gate:
                resp = await _request("GET", f"/api/assets/{asset['id']}/thumbnail",
                                      params={"size": "preview"})
            img = PILImage.open(io.BytesIO(resp.content)).convert("RGB")
            img.thumbnail((PICKER_LONG_EDGE, PICKER_LONG_EDGE), PILImage.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=78, optimize=True)
            facts = _file_facts(asset)
            at = (facts["taken"] or "")[:16]
            return {"src": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"),
                    "label": f"{at[8:10]}.{at[5:7]}, {at[11:]}" if at else "",
                    **({"video": _mmss(facts["seconds"] or 0).split(".")[0]} if facts["type"] == "video" else {})}

        items = await asyncio.gather(*(shown(a) for a in assets))
        code = CATALOG.keep_page([a["id"] for a in assets])
        say = PICKER_WORDS[language]
        # < is escaped, so nothing in the data can end the script element it sits in.
        data = json.dumps({"code": code, "say": say, "items": items},
                          ensure_ascii=False).replace("<", "\\u003c")
        fill = {"lang": language, "title": html.escape(title), "data": data,
                **{k: html.escape(say[k]) for k in ("dir", "hint", "copy", "send", "close")}}
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "picker.html"),
                  encoding="utf-8") as fh:
            page = re.sub(r"\{\{(\w+)\}\}", lambda m: fill[m.group(1)], fh.read()).encode("utf-8")
        if len(page) > PICKER_MAX_BYTES:
            return [TextContent(type="text", text=(
                f"The page would be {len(page) / 1048576:.1f} MB. Show fewer photos at once."))]
        return [TextContent(type="text", text=_compact(
                    {"page": code, "photos": len(items), "megabytes": round(len(page) / 1048576, 1)})),
                EmbeddedResource(type="resource", resource=BlobResourceContents(
                    uri=f"immich://picker/{code}/index.html", mimeType="text/html",
                    blob=base64.b64encode(page).decode("ascii")))]
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


@caller_mcp.tool(
    name="immich_catalog_pick",
    annotations={"title": "Mark the photos their owner loves", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def immich_catalog_pick(
    asset_ids: Annotated[Optional[List[str]], Field(
        description="The items they chose.", max_length=200)] = None,
    page: Annotated[Optional[str], Field(
        description="Or the code of an immich_picker_page...")] = None,
    numbers: Annotated[Optional[List[int]], Field(
        description="...and the numbers they chose on it.", max_length=PICKER_MAX)] = None,
    loved: Annotated[bool, Field(description="false takes the mark off again.")] = True,
) -> str:
    """Keep which photos and videos their owner chose, in the catalog only.

    For what the person picked themselves, never for a guess at their taste:
    immich_catalog_find puts these before everything else. Nothing changes in Immich.

    Returns:
        str: JSON {"marked": [asset_id], "not_in_catalog": [asset_id]} or an error string.
        Write the ones not in the catalog with immich_catalog_write, then pick them again.
    """
    try:
        chosen = list(asset_ids or [])
        if page:
            held = CATALOG.page(page)
            if held is None:
                raise SearchRefused(f"There is no picker page {page!r}. Nothing was marked.")
            wrong = [n for n in numbers or [] if not 1 <= n <= len(held)]
            if wrong:
                raise SearchRefused(f"Page {page} has numbers 1 to {len(held)}, not "
                                    f"{', '.join(map(str, wrong))}. Nothing was marked.")
            chosen += [held[n - 1] for n in numbers or []]
        if not chosen:
            raise SearchRefused("Give asset_ids, or a page and the numbers chosen on it.")
        for asset in chosen:
            _check_asset_id(asset)
        rows = {}
        for asset in dict.fromkeys(chosen):
            # By id first; a page may name a copy whose row moved to the mounted file.
            row = CATALOG.find(asset)
            if row is None:
                try:
                    facts = _file_facts(await _asset(asset))
                    row = CATALOG.find(asset, facts["filename"], facts["stamp"], facts["size"])
                except httpx.HTTPStatusError:
                    pass
            rows[asset] = row
        CATALOG.love([row["id"] for row in rows.values() if row], loved)
        return _compact({"marked": [asset for asset, row in rows.items() if row],
                         "not_in_catalog": [asset for asset, row in rows.items() if not row]})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# --------------------------------------------------------------------- files on this machine
# A finished video is already on the PC. These read it from there, so its bytes never pass
# through a model. folders.py holds every path to the folders FILE_ROOTS names.

UPLOAD_BUDGET_SECONDS = 200.0  # under the client's 230 s timeout
UPLOAD_MAX_FILES = 100
ICLOUD_SAYS = ("Copied into the iCloud Photos folder on the PC. An album cannot be set there. "
               "Only the copy is confirmed, not that it reached the phone.")


class UploadTo(str, Enum):
    IMMICH = "immich"
    ICLOUD = "icloud"
    BOTH = "both"


class UploadKind(str, Enum):
    DRAFT = "draft"
    FINAL = "final"


async def _web_base() -> str:
    if IMMICH_WEB_URL:
        return IMMICH_WEB_URL
    try:
        domain = (await _get_json("/api/server/config")).get("externalDomain") or ""
    except (ImmichDown, httpx.HTTPError, ValueError):
        domain = ""
    return domain.strip().rstrip("/") or "https://my.immich.app"


async def _store_file(real: str, name: str, sha1: str, taken_at: Optional[str]) -> Dict[str, Any]:
    """Upload one file, unless Immich already holds its bytes."""
    check = await _post_json("/api/assets/bulk-upload-check", {"assets": [
        {"id": name, "checksum": sha1}]})
    held = (check.get("results") or [{}])[0]
    if held.get("action") == "reject" and held.get("assetId"):
        return {"asset_id": held["assetId"], "status": "duplicate",
                **({"in_trash": True} if held.get("isTrashed") else {})}
    stat = os.stat(real)
    changed = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
    made = await _immich_post_file(real, name, folders.MEDIA[folders.ending(name)], {
        "deviceId": "claude-mcp",
        "deviceAssetId": f"claude-mcp-{name}-{stat.st_size}-{stat.st_mtime_ns}",
        "fileCreatedAt": taken_at or changed, "fileModifiedAt": taken_at or changed})
    return {"asset_id": made.get("id"), "status": made.get("status")}


def _upload_from() -> folders.Folders:
    """The folders this caller may upload from. READ_ROOTS is for the main port alone: an
    outside agent is not even told what is in it."""
    if _caller_name.get() != MAIN_PORT:
        return FOLDERS
    return folders.Folders(FOLDERS.roots + READ_ONLY.roots)


def _check_name(filename: str) -> None:
    if re.search(r"[\\/\x00-\x1f]", filename):
        raise folders.Refused("filename is a name, not a path.")
    folders.check_ending(filename)


def _check_destination(destination: UploadTo, album_name: Optional[str]) -> None:
    if album_name is not None and not album_name.strip():
        raise folders.Refused("album_name is empty.")
    if album_name and destination == UploadTo.ICLOUD:
        raise folders.Refused("An album is only possible in Immich. Leave out album_name, or "
                              "use destination both.")
    if destination != UploadTo.IMMICH and not (
            ICLOUD.roots and os.path.isdir(ICLOUD.roots[0].inside)):
        raise folders.Refused("This server has no iCloud Photos folder: ICLOUD_DIR is not set, "
                              "or is not a folder. Nothing was uploaded.")


def _taken(taken_at: Optional[str]) -> Optional[str]:
    if not (taken_at and taken_at.strip()):
        return None
    at = _parse_ts(taken_at.strip())
    if at is None:
        raise folders.Refused(f"taken_at {taken_at!r} is not an ISO 8601 time.")
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat()


def _copy_to_icloud(real: str, name: str, sha1: str) -> Dict[str, Any]:
    """Copy one file into the iCloud folder, unless the same bytes are there by that name."""
    target = ICLOUD.target(folders.beside(ICLOUD.roots[0], name))
    if os.path.isfile(target.real):
        if (os.path.getsize(target.real) != os.path.getsize(real)
                or folders.sha1_of(target.real) != sha1):
            raise folders.Refused(f"{target.shown} is another file by that name, and it was left "
                                  "alone. Give filename to use another one.")
        return {"path": target.shown, "status": "duplicate"}
    folders.copy(real, target)
    return {"path": target.shown, "status": "created"}


async def _file_into_album(album_id: str, asset_id: str) -> None:
    said = (await _request("PUT", f"/api/albums/{album_id}/assets",
                           json={"ids": [asset_id]})).json()
    for entry in said if isinstance(said, list) else []:
        # "duplicate" is an asset that is in the album already.
        if not entry.get("success") and entry.get("error") != "duplicate":
            raise SearchRefused(f"Immich has the file but did not put it in the album: "
                                f"{entry.get('error')}.")


@caller_mcp.tool(
    name="immich_upload_file",
    annotations={"title": "Upload files from this machine to an Immich album",
                 "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True},
)
async def immich_upload_file(
    path: Annotated[Optional[str], Field(
        description="One file, by its full path on the machine that runs Immich, e.g. "
                    "C:\\Users\\me\\Videos\\Trip\\Trailer.mp4")] = None,
    paths: Annotated[Optional[List[str]], Field(
        description="Or several files, by their full paths.", max_length=UPLOAD_MAX_FILES)] = None,
    folder: Annotated[Optional[str], Field(
        description="Or the files directly in this folder, by its full path.")] = None,
    glob: Annotated[Optional[str], Field(
        description="With folder: which file names, e.g. '*Story*.mp4'. Omit for every "
                    "photo and video in it.")] = None,
    destination: Annotated[UploadTo, Field(
        description="immich; icloud, for the Photos app on the person's iPhone; or both.")]
        = UploadTo.IMMICH,
    album_name: Annotated[Optional[str], Field(
        description="The Immich album to file them under. Matched case-insensitively; created "
                    "if absent. Omit for no album.")] = None,
    filename: Annotated[Optional[str], Field(
        description="Name to store it under, for a single file. Defaults to its own.")] = None,
    taken_at: Annotated[Optional[str], Field(
        description="For Immich: ISO 8601 capture time, UTC unless it has an offset. Defaults to "
                    "the time the file was last changed. A time inside the file wins.")] = None,
    project: Annotated[Optional[str], Field(
        description="What it was made for, e.g. masha-40. The same word every time.",
        max_length=80)] = None,
    kind: Annotated[UploadKind, Field(
        description="draft for a version that a later one will replace, final for one to keep.")]
        = UploadKind.FINAL,
) -> str:
    """Put photos and videos that are on this machine's disk where a person can open them.

    The server reads the file itself, so nothing passes through the conversation and a
    large video is fine. Give exactly one of path, paths or folder. Only files in the
    folders this server is set up with, and only mp4, mov, m4v, jpg, jpeg, png and heic.
    A file that is on another machine goes through immich_upload_ticket.
    The file on disk is left as it is. A file that is already there comes back as
    "duplicate"; in Immich it is put in the album too. Every upload is written down with
    its project, its kind and who made it.

    Immich: give the person the link, which opens the photo or video there.
    iCloud: the file is copied into the PC's iCloud Photos folder. There is no album, and
    the answer confirms the copy, not that the phone has it: say so.

    Returns:
        str: JSON {"files": [one per file: {"path": str,
                     "asset_id": str, "status": "created"|"duplicate", "link": str,
                     "in_trash": true only when Immich has it in its trash,
                     "error": str when it failed,
                     "icloud": {"path": str, "status": "created"|"duplicate"} or
                               {"error": str}}],
                   "album_id": str, "album_name": str, "icloud_note": str}
             with only what the destination has, or an error string when nothing was tried.
    """
    try:
        if sum(1 for given in (path, paths, folder) if given) != 1:
            raise folders.Refused("Give exactly one of path, paths or folder.")
        if glob and not folder:
            raise folders.Refused("glob goes with folder.")
        to_immich, to_icloud = destination != UploadTo.ICLOUD, destination != UploadTo.IMMICH
        _check_destination(destination, album_name)
        when = _taken(taken_at)
        here = _upload_from()
        named = ([path] if path else list(dict.fromkeys(paths)) if paths
                 else here.listing(folder, glob))
        if not named:
            raise folders.Refused("No file in that folder fits.")
        if len(named) > UPLOAD_MAX_FILES:
            raise folders.Refused(f"That is {len(named)} files; {UPLOAD_MAX_FILES} at most in one "
                                  "call. Narrow it with glob.")
        if filename is not None:
            if len(named) > 1:
                raise folders.Refused("filename is for a single file.")
            _check_name(filename)

        results: List[Dict[str, Any]] = []
        ready = []
        for one in named:
            result: Dict[str, Any] = {"path": one}
            results.append(result)
            try:
                found = here.file(one)
                result["path"] = found.shown
                ready.append((result, found.real))
            except (folders.Refused, OSError) as exc:
                result["error"] = _error(exc)
        answer: Dict[str, Any] = {"files": results}
        if to_icloud:
            answer["icloud_note"] = ICLOUD_SAYS
        base = ""
        if ready:
            with UPLOAD_LEDGER.open():
                pass  # nothing is uploaded that could not be written down
            if to_immich:
                base = await _web_base()
                if album_name:  # not made for files that were all refused
                    answer["album_id"], answer["album_name"] = await _immich_album(
                        album_name.strip(), None, None)

        async def into_immich(result: Dict[str, Any], real: str, name: str, sha1: str) -> None:
            result.update(await _store_file(real, name, sha1, when))
            asset_id = result["asset_id"]
            result["link"] = f"{base}/photos/{asset_id}"
            UPLOAD_LEDGER.add("immich", asset_id, name, sha1, result["status"], project,
                              kind.value, _caller_name.get())
            if album_name:
                await _file_into_album(answer["album_id"], asset_id)

        async def into_icloud(result: Dict[str, Any], real: str, name: str, sha1: str) -> None:
            result.update(await asyncio.to_thread(_copy_to_icloud, real, name, sha1))
            UPLOAD_LEDGER.add("icloud", result["path"], name, sha1, result["status"], project,
                              kind.value, _caller_name.get())

        deadline = time.monotonic() + UPLOAD_BUDGET_SECONDS
        for result, real in ready:
            if time.monotonic() > deadline:
                result["error"] = "Not started: this call ran out of time. Call again for it."
                continue
            try:
                name = filename or os.path.basename(real)
                sha1 = await asyncio.to_thread(folders.sha1_of, real)
            except OSError as exc:
                result["error"] = _error(exc)
                continue
            # One file, or one destination, must not lose the others.
            if to_immich:
                try:
                    await into_immich(result, real, name, sha1)
                except Exception as exc:  # noqa: BLE001
                    result["error"] = _error(exc)
            if to_icloud:
                copied = result["icloud"] = {}
                try:
                    await into_icloud(copied, real, name, sha1)
                except Exception as exc:  # noqa: BLE001
                    copied["error"] = _error(exc)
        return json.dumps(answer, ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# A file that is not on this machine. MCP has no way for a client to send one: a tool's
# arguments pass through the model. So a tool gives a ticket, and the file comes over plain
# HTTP to /upload/<ticket>, streamed to the disk under a temporary name.

TICKET_SECONDS = 15 * 60
UPLOAD_MAX_BYTES = 2 * 1024 ** 3
UPLOAD_IDLE_SECONDS = 120.0
UPLOADS = "Uploads"  # the folder for them, in the first of FILE_ROOTS
_PART = re.compile(r"upload-[0-9a-f]{32}\.part")
# A tunnel's mount leads to /mcp, so what is under the mount arrives under /mcp.
_UPLOAD_PATH = re.compile(r"(?:/mcp)?/upload/([A-Za-z0-9_-]{22,128})")


def _uploads_target(filename: str) -> folders.Found:
    if not FOLDERS.roots:
        raise folders.Refused("This server has no folder to put a file in: FILE_ROOTS is not set.")
    root = FOLDERS.roots[0]
    return FOLDERS.target(folders.beside(root._replace(host=folders.beside(root, UPLOADS)), filename))


@caller_mcp.tool(
    name="immich_upload_ticket",
    annotations={"title": "Send a file from another machine", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def immich_upload_ticket(
    filename: Annotated[str, Field(
        description="The file's name, e.g. Trailer.mp4: mp4, mov, m4v, jpg, jpeg, png or heic.")],
    size: Annotated[int, Field(description="Its size in bytes. 2 GB at most.")],
    destination: Annotated[UploadTo, Field(
        description="immich; icloud, for the Photos app on the person's iPhone; or both.")]
        = UploadTo.IMMICH,
    album_name: Annotated[Optional[str], Field(
        description="The Immich album to file it under, created if absent. Omit for none.")] = None,
    taken_at: Annotated[Optional[str], Field(
        description="For Immich: ISO 8601 capture time, UTC unless it has an offset. Defaults to "
                    "now. A time inside the file wins.")] = None,
    project: Annotated[Optional[str], Field(
        description="What it was made for, e.g. masha-40. The same word every time.",
        max_length=80)] = None,
    kind: Annotated[UploadKind, Field(
        description="draft for a version that a later one will replace, final for one to keep.")]
        = UploadKind.FINAL,
) -> str:
    """Send a photo or video that is NOT on the machine that runs Immich.

    This returns an address for this one file. Then send the file there yourself, from the
    shell where it is, with the command in the answer. Its bytes never pass through the
    conversation. The address works once, for 15 minutes; if the upload breaks, ask for a
    new one. It is a secret: use it, and do not show or store it.

    The answer to the upload itself is what immich_upload_file returns: the link in Immich,
    and what happened in iCloud. The file is also kept on that machine, in Videos\\Uploads.
    For a file already on that machine, use immich_upload_file.

    Returns:
        str: JSON {"upload_url": str, "expires_at": str, "command": str} or an error string.
    """
    try:
        private = _on_private()
        base = UPLOAD_PRIVATE_URL if private else UPLOAD_URL
        if not base:
            raise folders.Refused(
                "This server cannot take a file from another machine: it does not know the "
                f"address that leads to it ({'UPLOAD_PRIVATE_URL' if private else 'UPLOAD_URL'} is "
                "empty). The deploy sets it when Tailscale has a route to this listener.")
        _check_name(filename)
        if not 0 < size <= UPLOAD_MAX_BYTES:
            raise folders.Refused(f"size is {size} bytes; it must be more than 0 and at most 2 GB.")
        _check_destination(destination, album_name)
        _taken(taken_at)
        _uploads_target(filename)
        ticket, expires = UPLOAD_LEDGER.issue(
            filename, size, private, {"destination": destination.value, "album_name": album_name,
                                      "taken_at": taken_at, "project": project, "kind": kind.value},
            _caller_name.get(), TICKET_SECONDS)
        url = f"{base}/{ticket}"
        return json.dumps({"upload_url": url, "expires_at": expires,
                           "command": f"curl -sS --fail-with-body -T <path of the file> '{url}'"},
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


class _UploadStopped(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status = status


async def _receive(request: Any, target: folders.Found, most: int) -> folders.Found:
    """Stream a request's body to the disk; it has a media name only once it is whole."""
    folder = os.path.dirname(target.real)
    os.makedirs(folder, exist_ok=True)
    for entry in os.scandir(folder):
        # What a server that was killed in the middle of an upload left here.
        if _PART.fullmatch(entry.name) and entry.stat().st_mtime < time.time() - 86400:
            os.remove(entry.path)
    part, got = os.path.join(folder, f"upload-{uuid.uuid4().hex}.part"), 0
    chunks = request.stream().__aiter__()
    try:
        with open(part, "xb") as fh:
            while True:
                try:
                    chunk = await asyncio.wait_for(chunks.__anext__(), UPLOAD_IDLE_SECONDS)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise _UploadStopped(408, "Nothing arrived for two minutes.") from None
                got += len(chunk)
                if got > most:
                    raise _UploadStopped(413, "The file is larger than the ticket says.")
                fh.write(chunk)
        if not got:
            raise _UploadStopped(400, "The file is empty.")
        return folders.keep(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)


def _upload_route(private: bool) -> Any:
    async def take(request: Any) -> JSONResponse:
        if request.headers.get("content-type", "").startswith("multipart/"):
            return JSONResponse({"error": "Send the file as the body itself, not as a form."}, 415)
        ticket = UPLOAD_LEDGER.take(request.path_params["ticket"], private)
        if ticket is None:
            return JSONResponse({"error": "No such ticket: it is unknown, used or expired. Ask "
                                          "immich_upload_ticket for a new one."}, 404)
        again = "Ask immich_upload_ticket for a new address to try again."
        try:
            said = request.headers.get("content-length", "")
            if said.isdigit() and int(said) > ticket["size"]:
                raise _UploadStopped(413, "The file is larger than the ticket says.")
            _check_name(ticket["filename"])
            kept = await _receive(request, _uploads_target(ticket["filename"]),
                                  min(ticket["size"], UPLOAD_MAX_BYTES))
        except _UploadStopped as exc:
            return JSONResponse({"error": f"{exc} Nothing was kept. {again}"}, exc.status)
        except ClientDisconnect:
            return JSONResponse({"error": "The upload broke off."}, 400)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": f"{_error(exc)} Nothing was kept. {again}"}, 500)
        _caller_name.set(ticket["caller"])
        wants = ticket["wants"]
        answer = await immich_upload_file(
            path=kept.shown, filename=ticket["filename"], destination=UploadTo(wants["destination"]),
            album_name=wants["album_name"], taken_at=wants["taken_at"], project=wants["project"],
            kind=UploadKind(wants["kind"]))
        try:
            return JSONResponse(json.loads(answer))
        except ValueError:
            return JSONResponse({"error": answer, "kept_at": kept.shown}, 502)

    return take


# The other way: a ticket for an asset, and its original from /download/<ticket>, passed on
# from Immich as it arrives.

_DOWNLOAD_PATH = re.compile(r"(?:/mcp)?/download/([A-Za-z0-9_-]{22,128})")
# What a file name may not hold on some system, or would not stay inside double quotes in
# some shell. PowerShell takes the curly quotes for quotes too.
_NOT_IN_A_NAME = re.compile(r"""[\\/:*?"<>|$`%!“”„]""")


def _name_to_save(meta: Dict[str, Any]) -> str:
    """The asset's file name, safe in a command and a header. It came from whoever made the
    file."""
    name = _NOT_IN_A_NAME.sub("_", meta.get("originalFileName") or "")
    name = "".join(c if c.isprintable() else "_" for c in name)
    return name.lstrip(" .-").rstrip(" .") or meta["id"]


def _download_base(private: bool) -> str:
    """The address of /download on a listener: beside its /upload, under the same mount."""
    base = UPLOAD_PRIVATE_URL if private else UPLOAD_URL
    if not base.endswith("/upload"):
        raise folders.Refused(
            "This server cannot give a file to another machine: it does not know the address "
            f"that leads to it ({'UPLOAD_PRIVATE_URL' if private else 'UPLOAD_URL'} is "
            f"{'not one that ends in /upload' if base else 'empty'}). The deploy sets it when "
            "Tailscale has a route to this listener.")
    return base.removesuffix("/upload") + "/download"


@caller_mcp.tool(
    name="immich_download_ticket",
    annotations={"title": "Download a photo or video to another machine", "readOnlyHint": True,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def immich_download_ticket(
    asset_id: Annotated[Optional[str], Field(
        description="Asset id from any listing or search. Pass this or filename.")] = None,
    filename: Annotated[Optional[str], Field(
        description="The file's name in Immich, e.g. IMG_1234.MOV, in any case. If several "
                    "assets carry it, they are listed and there is no ticket.")] = None,
) -> str:
    """Download the ORIGINAL file of one photo or video, of up to 2 GB, to where you are.

    This returns an address for this one file. Then fetch it yourself, from the shell where
    the file is wanted, with the command in the answer: it saves the file in the current
    folder. Its bytes never pass through the conversation. The address works once, for 15
    minutes; if the download breaks, ask for a new one. It is a secret: use it, and do not
    show or store it.

    To look at a picture use immich_get_image; for a piece of a video,
    immich_get_video_clip.

    Returns:
        str: JSON {"download_url": str, "expires_at": str, "filename": str, "size": bytes,
             "type": str, "command": str} or an error string.
    """
    try:
        private = _on_private()
        base = _download_base(private)
        meta = await _asset_named(asset_id, filename)
        # One byte: proof that the key may read the file, and its size.
        client, stored, size = await _open_original(meta["id"], Range="bytes=0-0")
        await stored.aclose()
        await client.aclose()
        name = meta.get("originalFileName") or meta["id"]
        if size > UPLOAD_MAX_BYTES:
            raise folders.Refused(f"{name} is {size / 1048576:.1f} MB, over the "
                                  f"{UPLOAD_MAX_BYTES / 1024 ** 3:.3g} GB a ticket is given for.")
        ticket, expires = UPLOAD_LEDGER.issue_download(
            meta["id"], private, _caller_name.get(), TICKET_SECONDS)
        url = f"{base}/{ticket}"
        return json.dumps(
            {"download_url": url, "expires_at": expires, "filename": name, "size": size,
             "type": (meta.get("originalMimeType") or stored.headers.get("content-type")
                      or "application/octet-stream"),
             "command": f'curl -sS --fail -o "{_name_to_save(meta)}" "{url}"'},
            ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


class _PassedOn(StreamingResponse):
    """Immich's answer, chunk by chunk; its connection closes however this ends."""

    def __init__(self, client: httpx.AsyncClient, stored: httpx.Response, headers: Dict[str, str]):
        super().__init__(stored.aiter_raw(), headers=headers)
        self.client, self.stored = client, stored

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.stored.aclose()
                await self.client.aclose()


def _download_route(private: bool) -> Any:
    async def give(request: Any) -> Any:
        ticket = UPLOAD_LEDGER.take_download(request.path_params["ticket"], private)
        if ticket is None:
            return JSONResponse({"error": "No such ticket: it is unknown, used or expired. Ask "
                                          "immich_download_ticket for a new one."}, 404)
        try:
            meta = {**await _asset(ticket["asset_id"]), "id": ticket["asset_id"]}
            client, stored, size = await _open_original(ticket["asset_id"])
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": f"{_error(exc)} Ask immich_download_ticket for a new "
                                          "address to try again."}, 502)
        return _PassedOn(client, stored, {
            "Content-Length": str(size),
            "Content-Type": stored.headers.get("content-type") or "application/octet-stream",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(_name_to_save(meta), safe='')}",
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    return give


def _own_file(path: str) -> folders.Found:
    """A file that may be moved or deleted: any under FILE_ROOTS, and in the iCloud folder
    only one an upload put there, with the bytes it had. The rest there is the owner's."""
    found = EVERY_FOLDER.own_file(path)
    if found.root in ICLOUD.roots and not UPLOAD_LEDGER.ours(
            "icloud", found.shown, folders.sha1_of(found.real)):
        raise folders.Refused(f"{found.shown} was left alone: it is in the iCloud Photos folder "
                              "and was not uploaded by this server, or has changed since.")
    return found


def _move_file(path: str, to: str) -> Dict[str, str]:
    source, target = _own_file(path), FOLDERS.target(to)
    folders.move(source, target)
    if source.root in ICLOUD.roots:
        UPLOAD_LEDGER.removed("icloud", source.shown)
    return {"moved": source.shown, "path": target.shown}


def _delete_file(path: str) -> Dict[str, str]:
    found = _own_file(path)
    os.remove(found.real)
    said = {"deleted": found.shown}
    if found.root in ICLOUD.roots:
        UPLOAD_LEDGER.removed("icloud", found.shown)
        said["note"] = ("Deleted from the PC's iCloud Photos folder. Whether it left the phone "
                        "is not confirmed.")
    return said


@caller_mcp.tool(
    name="immich_move_file",
    annotations={"title": "Move or rename a file on this machine", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
async def immich_move_file(
    path: Annotated[str, Field(description="The file, by its full path.")],
    to: Annotated[str, Field(
        description="Its new full path, file name included. Missing folders are made.")],
) -> str:
    """Move or rename a photo or video file on this machine's disk.

    Both paths must be in the folders this server is set up with. Refused when something
    is already at the new path. Immich is not touched. A file in the iCloud Photos folder
    can be moved out only if immich_upload_file put it there; into it, use that tool.

    Returns:
        str: JSON {"moved": str, "path": the new path} or an error string.
    """
    try:
        return json.dumps(await asyncio.to_thread(_move_file, path, to),
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@caller_mcp.tool(
    name="immich_delete_file",
    annotations={"title": "Delete a file from this machine", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
async def immich_delete_file(
    path: Annotated[str, Field(description="The file, by its full path.")],
) -> str:
    """Delete one photo or video file from this machine's disk, for good.

    There is no recycle bin behind this: use it when the person said they no longer need
    that file. A copy already uploaded to Immich stays there; immich_trash_assets is for
    that one. In the iCloud Photos folder, only a file immich_upload_file put there.

    Returns:
        str: JSON {"deleted": str, "note": str for an iCloud file} or an error string.
    """
    try:
        return json.dumps(await asyncio.to_thread(_delete_file, path),
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


async def _to_trash(asset_ids: List[str]) -> None:
    # force is never sent. Immich defaults to the trash; that is the point.
    await _request("DELETE", "/api/assets", json={"ids": asset_ids})
    for asset in asset_ids:
        # If a person restores it, they chose to keep it.
        UPLOAD_LEDGER.removed("immich", asset)


@caller_mcp.tool(
    name="immich_trash_assets",
    annotations={"title": "Move photos to the Immich trash", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def immich_trash_assets(
    asset_ids: Annotated[List[str], Field(description="Asset ids to move to the trash.")],
) -> str:
    """Move photographs and videos to Immich's trash, where they are recoverable.

    This is the strongest delete of an asset available here, and it is reversible:
    Immich keeps trashed items for the retention period set on the server (30 days by
    default), and they can be restored until then. Permanently erasing them is only
    possible from Immich's own interface.

    An outside agent's key can trash only what immich_upload_file created in Immich.

    Returns:
        str: JSON {"trashed": int, "asset_ids": [str], "recoverable": true,
                   "restore_with": str}
             or a plain-language error string.
    """
    try:
        if not asset_ids:
            return "Nothing was trashed: asset_ids is empty."
        for asset in asset_ids:
            _check_asset_id(asset)
        if _for_a_caller.get():
            others = [a for a in asset_ids if not UPLOAD_LEDGER.ours("immich", a)]
            if others:
                return ("Nothing was trashed: these were not created by immich_upload_file, so "
                        f"they are not an agent's to remove: {', '.join(others)}.")
        await _to_trash(asset_ids)
        return json.dumps(
            {"trashed": len(asset_ids), "asset_ids": asset_ids, "recoverable": True,
             # A caller has no immich_restore_assets.
             "restore_with": ("the trash page in Immich" if _for_a_caller.get()
                              else "immich_restore_assets")},
            ensure_ascii=False, indent=1,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


async def _still_there(draft: Dict[str, Any]) -> bool:
    """Whether a draft is where it was put, and nobody chose to keep it."""
    if draft["destination"] == "icloud":
        try:
            return os.path.isfile(ICLOUD.resolve(draft["item"]).real)
        except folders.Refused:  # the folder is set elsewhere now
            return False
    try:
        asset = await _asset(draft["item"])
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 404):  # Immich's answers for one that is gone
            return False
        raise
    return not asset.get("isTrashed") and not asset.get("isFavorite")


@caller_mcp.tool(
    name="cleanup_media",
    annotations={"title": "Remove drafts that are no longer needed", "readOnlyHint": False,
                 "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
)
async def cleanup_media(
    project: Annotated[str, Field(
        description="The project the drafts were uploaded for, as given to immich_upload_file.",
        min_length=1, max_length=80)],
    dry_run: Annotated[bool, Field(
        description="true lists what would go and changes nothing.")] = True,
    confirm: Annotated[Optional[str], Field(
        description="With dry_run=false: the `confirm` of the list the person said yes to.")] = None,
) -> str:
    """List a project's old drafts, and remove them after the person said yes.

    First call it as it is. Show the person the whole list, in words they can read, and ask.
    ONLY their own yes to that list runs it: then call again with dry_run=false and the
    list's `confirm`. Never answer for them, and never go on without an answer. When the
    list has changed since, nothing is removed and there is a new list to show.

    On the list: drafts that a newer upload of the same name replaced ("Trailer v46.mp4"
    and "Trailer v47.mp4" are one name), and drafts older than 14 days. Never a final,
    never a favourite in Immich, and never anything immich_upload_file did not put there.

    In Immich they go to the trash and can be restored. From the PC's iCloud Photos folder
    the file is deleted; what that does on the phone is not confirmed.

    Returns:
        str: JSON {"project": str, "would_remove": [{"destination", "item", "filename",
                   "uploaded", "reason"}], "confirm": str when the list is not empty},
             or, with dry_run=false, {"project": str, "removed": [the same],
                   "failed": [the same with "error"]}, or an error string.
    """
    try:
        if not project.strip():
            raise folders.Refused("project is empty.")
        if not dry_run and not confirm:
            raise folders.Refused("Nothing was removed: confirm is missing. Call with dry_run=true, "
                                  "show the person the list, and use its confirm after their yes.")
        drafts = UPLOAD_LEDGER.old_drafts(project)
        gate = asyncio.Semaphore(8)

        async def there(draft: Dict[str, Any]) -> bool:
            async with gate:
                return await _still_there(draft)

        kept = await asyncio.gather(*(there(d) for d in drafts))
        drafts = [d for d, is_there in zip(drafts, kept) if is_there]
        token = ledger.list_token(project, drafts)
        listed: Dict[str, Any] = {"project": project, "would_remove": drafts,
                                  **({"confirm": token} if drafts else {})}
        if dry_run:
            return json.dumps(listed, ensure_ascii=False, indent=1)
        if confirm.strip() != token:
            return json.dumps({"error": "Nothing was removed: this is not the list that was "
                                        "confirmed. Show the person this one.", **listed},
                              ensure_ascii=False, indent=1)
        removed, failed = [], []
        for draft in drafts:
            try:
                if draft["destination"] == "immich":
                    await _to_trash([draft["item"]])
                else:
                    await asyncio.to_thread(_delete_file, draft["item"])
                removed.append(draft)
            except Exception as exc:  # noqa: BLE001 - one must not stop the others
                failed.append({**draft, "error": _error(exc)})
        return json.dumps({"project": project, "removed": removed, "failed": failed},
                          ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


if MCP_MODE == "full":

    # The main port has the same twelve.
    _notes = {t.name: t.annotations for t in caller_mcp._tool_manager.list_tools()}
    mcp.tool(name="immich_create_album",
             annotations=_notes["immich_create_album"])(immich_create_album)
    mcp.tool(name="immich_add_to_album",
             annotations=_notes["immich_add_to_album"])(immich_add_to_album)
    mcp.tool(name="immich_tag_assets",
             annotations=_notes["immich_tag_assets"])(immich_tag_assets)
    mcp.tool(name="immich_picker_page",
             annotations=_notes["immich_picker_page"])(immich_picker_page)
    mcp.tool(name="immich_catalog_pick",
             annotations=_notes["immich_catalog_pick"])(immich_catalog_pick)
    mcp.tool(name="immich_upload_file",
             annotations=_notes["immich_upload_file"])(immich_upload_file)
    mcp.tool(name="immich_upload_ticket",
             annotations=_notes["immich_upload_ticket"])(immich_upload_ticket)
    mcp.tool(name="immich_download_ticket",
             annotations=_notes["immich_download_ticket"])(immich_download_ticket)
    mcp.tool(name="immich_move_file",
             annotations=_notes["immich_move_file"])(immich_move_file)
    mcp.tool(name="immich_delete_file",
             annotations=_notes["immich_delete_file"])(immich_delete_file)
    mcp.tool(name="immich_trash_assets",
             annotations=_notes["immich_trash_assets"])(immich_trash_assets)
    mcp.tool(name="cleanup_media",
             annotations=_notes["cleanup_media"])(cleanup_media)

    @mcp.tool(
        name="immich_catalog_write",
        annotations={"title": "Write what is in photos and videos into the catalog",
                     "readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_catalog_write(
        entries: Annotated[List[CatalogEntry], Field(
            description="One per item that was looked at.", min_length=1, max_length=100)],
    ) -> str:
        """Record what was seen in photos and videos, for immich_catalog_find.

        Write only what you looked at. A new item needs a caption and a quality; on
        one already there, only the fields given change. The file's own facts - time,
        length, shape, and the people Immich recognises - are read from Immich.
        Nothing is written to Immich or to the photograph.

        Reuse the words the overview of immich_catalog_find lists: new_words in the
        answer names the ones that were not there before, so a second spelling of a
        place shows up at once.

        Returns:
            str: JSON {"added": int, "updated": int,
                       "refused": [{"asset_id", "why"}],
                       "new_words": {"place"|"spot"|"activity"|"kinds": [str]}}
        """
        try:
            before = CATALOG.rows()
            gate = asyncio.Semaphore(8)

            async def facts_of(entry: CatalogEntry) -> Any:
                async with gate:
                    try:
                        asset = await _asset(entry.asset_id)
                        facts = _file_facts(asset)
                        if facts["type"] == "video":
                            # Immich gives the size as filmed and no rotation: a phone's
                            # portrait clip would read as landscape.
                            probe = await _probe_video(entry.asset_id)
                            facts["seconds"] = facts["seconds"] or probe["duration_seconds"]
                            facts["shape"] = _shape(probe["width"], probe["height"],
                                                    probe["rotation"] % 180 != 0)
                        people = [p["name"] for p in asset.get("people") or [] if p.get("name")]
                        return facts, people
                    except ImmichDown:
                        raise
                    except FFmpegMissing:
                        return "ffmpeg is not installed in this container; rebuild the image."
                    except Exception as exc:  # noqa: BLE001 - one bad id must not lose the rest
                        return _error(exc)

            looked = await asyncio.gather(*(facts_of(e) for e in entries))
            added = updated = 0
            refused: List[Dict[str, str]] = []
            written: List[tuple] = []
            for entry, found in zip(entries, looked):
                why = found if isinstance(found, str) else None
                if why is None:
                    facts, people = found
                    row = CATALOG.find(entry.asset_id, facts["filename"], facts["stamp"], facts["size"])
                    seen = entry.model_dump(exclude_unset=True, exclude={"asset_id", "similar_to"})
                    if row is None:
                        seen = {"day": (facts["taken"] or "")[:10] or None, "people": people, **seen}
                        if not seen.get("caption") or not seen.get("quality"):
                            why = "a new item needs a caption and a quality"
                    moments = [{k: v for k, v in m.items() if v is not None}
                               for m in seen.get("moments") or []]
                    if moments:
                        seen["moments"] = moments
                        length = facts["seconds"]
                        if facts["type"] != "video":
                            why = "moments are for a video"
                        elif any(m["end"] <= m["start"] or (length and m["end"] > length + 0.5)
                                 for m in moments):
                            why = f"a moment ends before it starts or after the video's {length} seconds"
                if why:
                    refused.append({"asset_id": entry.asset_id, "why": why})
                    continue
                row_id = CATALOG.put(facts, seen, row and row["id"])
                added, updated = added + (row is None), updated + (row is not None)
                written.append((entry, row_id))
            # After every row is in, so a shot can name a better one from the same call.
            for entry, row_id in written:
                if "similar_to" not in entry.model_fields_set:
                    continue
                best = CATALOG.find(entry.similar_to) if entry.similar_to else None
                if entry.similar_to and (best is None or best["id"] == row_id):
                    refused.append({"asset_id": entry.asset_id,
                                    "why": "written, but similar_to is not another item in the catalog"})
                    continue
                CATALOG.group(row_id, best and best["id"])
            after = CATALOG.rows()
            fresh = {name: [w for w in catalog.tally(after, name)
                            if w not in catalog.tally(before, name)]
                     for name in ("place", "spot", "activity", "kinds")}
            return _compact({"added": added, "updated": updated, "refused": refused,
                             "new_words": {k: v for k, v in fresh.items() if v}})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    async def _find_album_by_name(name: str) -> Optional[Dict[str, Any]]:
        """Case-insensitive exact match, so 'hoya' finds the album called 'Hoya'."""
        albums = await _get_json("/api/albums")
        target = name.strip().casefold()
        for a in albums:
            if (a.get("albumName") or "").strip().casefold() == target:
                return a
        return None

    @mcp.tool(
        name="immich_upload_image",
        annotations={"title": "Upload an image to Immich", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    )
    async def immich_upload_image(
        image_base64: Annotated[str, Field(description="Base64-encoded image bytes (JPEG or PNG).")],
        filename: Annotated[str, Field(description="Filename to store, e.g. hoya-2026-08-17.jpg")],
        album_id: Annotated[Optional[str], Field(description="Album id to file it under.")] = None,
        album_name: Annotated[Optional[str], Field(
            description="Album name to file it under. Matched case-insensitively; created if absent. "
                        "Use this instead of album_id when working from a name the user said out loud."
        )] = None,
        taken_at: Annotated[Optional[str], Field(
            description="ISO 8601 capture time, e.g. 2026-08-17T09:30:00Z. Defaults to now. "
                        "Set it when the photograph was taken earlier than the upload."
        )] = None,
    ) -> str:
        """Upload a new image into Immich and file it under an album in one step.

        This is the tool that removes the manual round trip: photograph in, correct
        album, done. Give it album_name and the album is found or created as needed -
        no need to list albums first.

        Additive only. It never replaces or removes an existing asset. If Immich
        recognises the bytes as one it already holds it returns status "duplicate"
        and files the existing asset instead of storing a second copy.

        Returns:
            str: JSON {"asset_id": str, "status": "created"|"duplicate",
                       "album_id": str|null, "album_name": str|null,
                       "album_created": bool, "added_to_album": bool}
                 or a plain-language error string.
        """
        try:
            if album_id:
                _check_album_id(album_id)
            raw = base64.b64decode(image_base64, validate=False)
            now = datetime.now(timezone.utc).isoformat()
            when = (taken_at or "").strip() or now

            # Resolve the album before uploading, so a bad album name fails before
            # anything is stored rather than leaving an orphaned asset behind.
            album_created = False
            resolved_name = None
            if album_name and not album_id:
                existing = await _find_album_by_name(album_name)
                if existing:
                    album_id = existing.get("id")
                    resolved_name = existing.get("albumName")
                else:
                    made = (await _request("POST", "/api/albums",
                                           json={"albumName": album_name.strip()})).json()
                    album_id = made.get("id")
                    resolved_name = made.get("albumName")
                    album_created = True

            files = {"assetData": (filename, raw, "application/octet-stream")}
            data = {
                "deviceAssetId": f"claude-mcp-{filename}-{now}",
                "deviceId": "claude-mcp",
                "fileCreatedAt": when,
                "fileModifiedAt": when,
            }
            created = (await _request("POST", "/api/assets", files=files, data=data)).json()
            asset_id = created.get("id")

            added = False
            if album_id and asset_id:
                await _request("PUT", f"/api/albums/{album_id}/assets", json={"ids": [asset_id]})
                added = True

            return json.dumps(
                {
                    "asset_id": asset_id,
                    "status": created.get("status"),
                    "album_id": album_id,
                    "album_name": resolved_name,
                    "album_created": album_created,
                    "added_to_album": added,
                },
                ensure_ascii=False, indent=1,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_update_album",
        annotations={"title": "Rename or describe an Immich album", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_update_album(
        album_id: Annotated[str, Field(description="Album id from immich_list_albums.")],
        name: Annotated[Optional[str], Field(description="New album name. Omit to leave unchanged.")] = None,
        description: Annotated[Optional[str], Field(description="New description. Omit to leave unchanged.")] = None,
    ) -> str:
        """Rename an album or change its description. Contents are untouched.

        Returns:
            str: JSON {"album_id": str, "name": str, "description": str}
                 or a plain-language error string.
        """
        try:
            _check_album_id(album_id)
            payload: Dict[str, Any] = {}
            if name is not None:
                payload["albumName"] = name
            if description is not None:
                payload["description"] = description
            if not payload:
                return "Nothing to change — pass name, description, or both."
            a = (await _request("PATCH", f"/api/albums/{album_id}", json=payload)).json()
            return json.dumps(
                {"album_id": a.get("id"), "name": a.get("albumName"),
                 "description": a.get("description")},
                ensure_ascii=False, indent=1,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_remove_from_album",
        annotations={"title": "Remove assets from an album", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_remove_from_album(
        album_id: Annotated[str, Field(description="Album id to remove them from.")],
        asset_ids: Annotated[List[str], Field(description="Asset ids to remove from this album.")],
    ) -> str:
        """Take assets out of an album. The photographs stay in the library.

        This is filing, not deletion — use it to move a photo to the right plant.
        To put a photo in the trash instead, use immich_trash_assets.

        Returns:
            str: JSON list of {"id": str, "success": bool, "error": str|null}
                 or a plain-language error string.
        """
        try:
            _check_album_id(album_id)
            r = (await _request("DELETE", f"/api/albums/{album_id}/assets",
                                json={"ids": asset_ids})).json()
            return json.dumps(r, ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_delete_album",
        annotations={"title": "Delete an Immich album", "readOnlyHint": False,
                     "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_delete_album(
        album_id: Annotated[str, Field(description="Album id from immich_list_albums.")],
    ) -> str:
        """Delete an album. The photographs it held stay in the library.

        Immich albums are labels, not folders — removing one never removes its
        contents. The assets remain and can be gathered into a new album.

        Returns:
            str: JSON {"deleted_album_id": str, "assets_kept": int} or an error string.
        """
        try:
            _check_album_id(album_id)
            # Report how many assets survive, so the caller can see nothing was lost.
            kept = len(await _album_assets(album_id))
            await _request("DELETE", f"/api/albums/{album_id}")
            return json.dumps({"deleted_album_id": album_id, "assets_kept": kept},
                              ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_restore_assets",
        annotations={"title": "Restore photos from the Immich trash", "readOnlyHint": False,
                     "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_restore_assets(
        asset_ids: Annotated[List[str], Field(description="Asset ids to bring back out of the trash.")],
    ) -> str:
        """Bring photographs back out of the trash.

        Returns:
            str: JSON {"restored": int, "asset_ids": [str]} or an error string.
        """
        try:
            await _request("POST", "/api/trash/restore/assets", json={"ids": asset_ids})
            return json.dumps({"restored": len(asset_ids), "asset_ids": asset_ids},
                              ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)


# --------------------------------------------------------------------------- google photos
# Pulling a SHARED Google Photos album into Immich, on the Immich host's line.
#
# The server is internet-facing, so the URL a caller sends must never turn it
# into a fetch-anything proxy. Every request this section makes - the share
# link, each redirect hop, the paging call, each media download and each of
# ITS hops - is checked against a fixed list of hosts before it is sent.
# Redirects are followed here, one hop at a time, never by httpx.

GOOGLE_SHARE_HOSTS = frozenset({"photos.app.goo.gl", "photos.google.com"})
GOOGLE_ALBUM_HOST = "photos.google.com"
GOOGLE_MEDIA_DOMAIN = "googleusercontent.com"
GOOGLE_BATCH_URL = "https://photos.google.com/_/PhotosUi/data/batchexecute"
GOOGLE_MAX_HOPS = 10
GOOGLE_MAX_PAGES = 2000
GOOGLE_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GOOGLE_DEVICE_ID = "google-photos-shared-albums"
# The key Google puts in an item's trailing dict when the item is a video.
GOOGLE_VIDEO_KEY = "76647426"

# Every synced album, so a call without a url re-syncs them all. /models is the
# volume the container already keeps across rebuilds.
GOOGLE_SYNC_STATE = os.environ.get("GOOGLE_SYNC_STATE", "").strip() or "/models/google-albums.json"
# How long one call waits for its sync before handing back a job id instead.
GOOGLE_SYNC_WAIT_SECONDS = float(os.environ.get("GOOGLE_SYNC_WAIT_SECONDS", "45"))
GOOGLE_SYNC_PARALLEL = 4
UPLOAD_TIMEOUT = httpx.Timeout(900.0, connect=30.0)

# Tests put an httpx.MockTransport here; nothing else does.
_google_transport: Optional[httpx.AsyncBaseTransport] = None

_DS1_RE = re.compile(r"AF_initDataCallback\(\{key: 'ds:1',.*?data:(.*?), sideChannel: \{\}\}\);",
                     re.S)
_SHARE_PATH_RE = re.compile(r"^/share/([A-Za-z0-9_-]+)")
_DISPOSITION_RE = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", re.I)


class GoogleRefused(Exception):
    """A URL this server will not fetch, or a page it could not read."""


def _wiz(html: str, key: str) -> Optional[str]:
    m = re.search(r'"%s":"((?:[^"\\]|\\.)*)"' % re.escape(key), html)
    return json.loads('"%s"' % m.group(1)) if m else None


def _host_allowed(url: httpx.URL, kind: str) -> bool:
    """kind: "share" (the link and its hops), "album" (photos.google.com only),
    "media" (any *.googleusercontent.com). https on the default port, no
    credentials in the URL."""
    if url.scheme != "https" or url.userinfo or url.port not in (None, 443):
        return False
    host = (url.host or "").lower().rstrip(".")
    if kind == "share":
        return host in GOOGLE_SHARE_HOSTS
    if kind == "album":
        return host == GOOGLE_ALBUM_HOST
    return host.endswith("." + GOOGLE_MEDIA_DOMAIN)


def _guard_share_url(url: str) -> httpx.URL:
    """The url a caller sent, or GoogleRefused before anything is fetched."""
    try:
        parsed = httpx.URL((url or "").strip())
    except Exception:  # noqa: BLE001 - any unparseable string is refused the same way
        parsed = None
    if parsed is None or not _host_allowed(parsed, "share"):
        raise GoogleRefused(
            f"Refused: {url!r} is not a Google Photos share link. This tool fetches only "
            "https://photos.app.goo.gl/... or https://photos.google.com/share/... links."
        )
    return parsed


def _google_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(120.0, connect=30.0), follow_redirects=False,
        transport=_google_transport,
        headers={"User-Agent": GOOGLE_USER_AGENT, "Accept-Language": "en"},
    )


async def _google_send(client: httpx.AsyncClient, method: str, url: Any, kind: str,
                       final_kind: Optional[str] = None, **kwargs: Any) -> httpx.Response:
    """One request, its redirects followed by hand with every hop's host checked
    BEFORE it is requested. The response is streamed: the caller reads and closes it."""
    target = httpx.URL(url) if not isinstance(url, httpx.URL) else url
    for _ in range(GOOGLE_MAX_HOPS):
        if not _host_allowed(target, kind):
            raise GoogleRefused(
                f"Refused: the request led to {target.host or str(target)!r}, which is not a "
                "Google Photos address. Nothing was fetched from it."
            )
        resp = await client.send(client.build_request(method, target, **kwargs), stream=True)
        if resp.has_redirect_location:
            await resp.aclose()
            target = target.join(resp.headers["location"])
            if resp.status_code == 303 or (resp.status_code in (301, 302) and method == "POST"):
                method = "GET"
                kwargs = {k: v for k, v in kwargs.items() if k not in ("data", "content", "files")}
            continue
        if final_kind and not _host_allowed(target, final_kind):
            await resp.aclose()
            raise GoogleRefused(
                f"Refused: the link ended at {target.host!r}, not at a shared album on "
                f"{GOOGLE_ALBUM_HOST}."
            )
        if resp.status_code >= 400:
            await resp.aclose()
            raise GoogleRefused(f"Google answered HTTP {resp.status_code} for {target.host}.")
        return resp
    raise GoogleRefused(f"Refused: more than {GOOGLE_MAX_HOPS} redirects.")


async def _google_text(client: httpx.AsyncClient, method: str, url: Any, kind: str,
                       final_kind: Optional[str] = None, **kwargs: Any) -> tuple:
    resp = await _google_send(client, method, url, kind, final_kind, **kwargs)
    try:
        await resp.aread()
        return resp.text, resp.url
    finally:
        await resp.aclose()


def _parse_google_item(raw: Any) -> Optional[Dict[str, Any]]:
    """One entry of an album listing, or None for one without the fields a sync needs."""
    try:
        gid, base = str(raw[0]), str(raw[1][0])
        taken = int(raw[2])
        tz = int(raw[4] or 0) if len(raw) > 4 else 0
        width, height = raw[1][1], raw[1][2]
    except (IndexError, TypeError, ValueError):
        return None
    if not gid or not base:
        return None
    tail = raw[-1]
    return {"google_id": gid, "base_url": base, "width": width, "height": height,
            "taken_ms": taken, "tz_offset_ms": tz,
            "video": isinstance(tail, dict) and GOOGLE_VIDEO_KEY in tail}


def _parse_share_page(html: str) -> Dict[str, Any]:
    """The first page of a shared album, out of its HTML: items, the next-page
    token, the title, and the two session values the paging call needs."""
    m = _DS1_RE.search(html)
    if not m:
        raise GoogleRefused("The share page carried no album data. The link may be private, "
                            "expired, or not an album.")
    data = json.loads(m.group(1))
    meta = data[3] if len(data) > 3 and isinstance(data[3], list) else []
    return {
        "items": [i for i in (_parse_google_item(r) for r in data[1] or []) if i],
        "token": data[2] if len(data) > 2 else None,
        "title": meta[1] if len(meta) > 1 and isinstance(meta[1], str) else None,
        "f_sid": _wiz(html, "FdrFJe"),
        "bl": _wiz(html, "cfb2h"),
    }


def _parse_batchexecute(text: str) -> tuple:
    """(items, next token) out of a snAcKc answer, plain or length-chunked."""
    body = text[4:] if text.startswith(")]}'") else text
    chunks: List[Any] = []
    try:
        chunks.append(json.loads(body))
    except ValueError:
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("["):
                try:
                    chunks.append(json.loads(line))
                except ValueError:
                    continue
    for chunk in chunks:
        for entry in chunk if isinstance(chunk, list) else []:
            if (isinstance(entry, list) and len(entry) > 2 and entry[0] == "wrb.fr"
                    and entry[1] == "snAcKc" and isinstance(entry[2], str)):
                payload = json.loads(entry[2])
                items = [i for i in (_parse_google_item(r) for r in payload[1] or []) if i]
                return items, payload[2] if len(payload) > 2 else None
    raise GoogleRefused("Google's next-page answer carried no album data.")


async def _google_list(client: httpx.AsyncClient, url: str) -> Dict[str, Any]:
    """Every item of a shared album: {google_album_id, key, title, share_url, items}."""
    html, final = await _google_text(client, "GET", _guard_share_url(url), "share", "album")
    m = _SHARE_PATH_RE.match(final.path)
    key = final.params.get("key")
    if not m or not key:
        raise GoogleRefused("The link did not lead to a shared album (/share/<id>?key=...).")
    album = m.group(1)
    page = _parse_share_page(html)
    seen: Dict[str, Dict[str, Any]] = {i["google_id"]: i for i in page["items"]}
    token, pages = page["token"], 1
    while token and pages < GOOGLE_MAX_PAGES:
        params = {"rpcids": "snAcKc", "source-path": f"/share/{album}", "hl": "en"}
        if page["f_sid"]:
            params["f.sid"] = page["f_sid"]
        if page["bl"]:
            params["bl"] = page["bl"]
        f_req = json.dumps([[["snAcKc", json.dumps([album, token, None, key]), None, "generic"]]])
        text, _ = await _google_text(client, "POST", GOOGLE_BATCH_URL, "album", params=params,
                                     data={"f.req": f_req})
        items, next_token = _parse_batchexecute(text)
        for item in items:
            seen.setdefault(item["google_id"], item)
        token = next_token if next_token != token else None
        pages += 1
    return {"google_album_id": album, "key": key, "title": page["title"],
            "share_url": str(final), "items": list(seen.values())}


def _google_when(item: Dict[str, Any]) -> str:
    """The capture instant, written in the offset Google recorded with it."""
    try:
        tz = timezone(timedelta(milliseconds=item["tz_offset_ms"]))
    except (ValueError, OverflowError):
        tz = timezone.utc
    return datetime.fromtimestamp(item["taken_ms"] / 1000, tz).isoformat()


def _utc_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def _immich_same_moment(item: Dict[str, Any]) -> Optional[str]:
    """An asset of the same type taken within a second of the item, if Immich has one."""
    at = datetime.fromtimestamp(item["taken_ms"] / 1000, timezone.utc)
    data = await _post_json("/api/search/metadata", {
        "takenAfter": _utc_z(at - timedelta(seconds=1)),
        "takenBefore": _utc_z(at + timedelta(seconds=1)),
        "type": "VIDEO" if item["video"] else "IMAGE",
        "size": 1,
    })
    items = (data.get("assets") or {}).get("items") or []
    return items[0].get("id") if items else None


def _download_name(resp: httpx.Response, item: Dict[str, Any]) -> tuple:
    mime = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        mime = "video/mp4" if item["video"] else "image/jpeg"
    m = _DISPOSITION_RE.search(resp.headers.get("content-disposition") or "")
    name = os.path.basename(m.group(1).strip()) if m else ""
    name = re.sub(r"[^\w.\- ]", "_", name).strip(" .")
    if not name:
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/heic": ".heic",
               "image/gif": ".gif", "image/webp": ".webp", "video/mp4": ".mp4",
               "video/quicktime": ".mov"}.get(mime, ".mp4" if item["video"] else ".jpg")
        name = f"gphotos-{item['google_id'][:24]}{ext}"
    return name, mime


async def _google_download(client: httpx.AsyncClient, item: Dict[str, Any], path: str) -> tuple:
    """Stream one item's original to `path`: (sha1 hex, filename, mime)."""
    url = item["base_url"] + ("=dv" if item["video"] else "=d")
    resp = await _google_send(client, "GET", url, "media")
    sha = hashlib.sha1()
    try:
        with open(path, "wb") as fh:
            async for chunk in resp.aiter_bytes():
                sha.update(chunk)
                fh.write(chunk)
        name, mime = _download_name(resp, item)
    finally:
        await resp.aclose()
    return sha.hexdigest(), name, mime


async def _immich_post_file(path: str, name: str, mime: str, fields: Dict[str, str]) -> Dict[str, Any]:
    """POST a file from the disk to Immich, streamed: {"id", "status"}."""
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT) as client:
            with open(path, "rb") as fh:
                resp = await client.post(f"{IMMICH_URL}/api/assets", headers=_headers(),
                                         files={"assetData": (name, fh, mime)}, data=fields)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise ImmichDown(str(exc)) from exc
    resp.raise_for_status()
    return resp.json()


async def _upload_google_file(path: str, name: str, mime: str, item: Dict[str, Any]) -> Dict[str, Any]:
    when = _google_when(item)
    return await _immich_post_file(path, name, mime, {
        "deviceId": GOOGLE_DEVICE_ID, "deviceAssetId": f"gphotos-{item['google_id'][:24]}",
        "fileCreatedAt": when, "fileModifiedAt": when})


def _sync_state_load() -> Dict[str, Any]:
    try:
        with open(GOOGLE_SYNC_STATE, encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return {"albums": {}}
    state.setdefault("albums", {})
    return state


def _sync_state_save(state: Dict[str, Any]) -> None:
    folder = os.path.dirname(GOOGLE_SYNC_STATE) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = GOOGLE_SYNC_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, GOOGLE_SYNC_STATE)


async def _immich_album(name: Optional[str], remembered_id: Optional[str],
                        google_title: Optional[str]) -> tuple:
    """(album id, album name): the one named, else the one this album synced into
    before, else one called after the Google album - found, or created."""
    if not name and remembered_id:
        try:
            got = await _get_json(f"/api/albums/{remembered_id}", params={"withoutAssets": "true"})
            return got.get("id"), got.get("albumName")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 404):
                raise
    wanted = (name or google_title or "").strip()
    if not wanted:
        raise GoogleRefused("The Google album has no title; pass album_name.")
    for album in await _get_json("/api/albums"):
        if (album.get("albumName") or "").strip().casefold() == wanted.casefold():
            return album.get("id"), album.get("albumName")
    made = await _post_json("/api/albums", {"albumName": wanted})
    return made.get("id"), made.get("albumName")


async def _sync_google_album(url: str, album_name: Optional[str],
                             progress: Dict[str, Any]) -> Dict[str, Any]:
    """Pull one shared album into Immich and mirror it into an album. Additive:
    nothing in Immich is removed. An item matched or uploaded once is remembered
    by its Google id and never looked at again."""
    state = _sync_state_load()
    progress.update({"stage": "listing", "url": url})
    async with _google_client() as google:
        listing = await _google_list(google, url)
        entry = state["albums"].get(listing["google_album_id"]) or {}
        known: Dict[str, str] = dict(entry.get("items") or {})
        album_id, resolved = await _immich_album(album_name, entry.get("album_id"),
                                                 listing["title"])

        items = listing["items"]
        already, uploaded, new_ids, failed = 0, 0, [], []
        progress.update({"stage": "syncing", "album_name": resolved,
                         "google_items": len(items), "done": 0})
        gate = asyncio.Semaphore(GOOGLE_SYNC_PARALLEL)

        async def one(item: Dict[str, Any]) -> None:
            nonlocal already, uploaded
            gid = item["google_id"]
            if gid in known:
                already += 1
                return
            async with gate:
                found = await _immich_same_moment(item)
                if found:
                    known[gid] = found
                    already += 1
                    return
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, "item")
                    sha, name, mime = await _google_download(google, item, path)
                    check = await _post_json("/api/assets/bulk-upload-check",
                                             {"assets": [{"id": gid, "checksum": sha}]})
                    verdict = (check.get("results") or [{}])[0]
                    if verdict.get("action") == "reject" and verdict.get("assetId"):
                        known[gid] = verdict["assetId"]
                        already += 1
                        return
                    created = await _upload_google_file(path, name, mime, item)
                known[gid] = created.get("id")
                if created.get("status") == "duplicate":
                    already += 1
                else:
                    uploaded += 1
                    new_ids.append(created.get("id"))

        async def guarded(item: Dict[str, Any]) -> None:
            try:
                await one(item)
            except ImmichDown:
                raise
            except Exception as exc:  # noqa: BLE001 - one item must not lose the album
                failed.append({"google_id": item["google_id"],
                               "error": str(exc) if isinstance(exc, GoogleRefused) else _error(exc)})
            finally:
                progress["done"] = progress.get("done", 0) + 1

        try:
            await asyncio.gather(*(guarded(i) for i in items))
        finally:
            state["albums"][listing["google_album_id"]] = {
                "url": url, "share_url": listing["share_url"], "google_title": listing["title"],
                "album_id": album_id, "album_name": resolved,
                "last_synced_at": datetime.now(timezone.utc).isoformat(), "items": known,
            }
            _sync_state_save(state)

    progress["stage"] = "filing"
    ids = [known[i["google_id"]] for i in items if known.get(i["google_id"])]
    for start in range(0, len(ids), 500):
        await _request("PUT", f"/api/albums/{album_id}/assets", json={"ids": ids[start:start + 500]})
    album = await _get_json(f"/api/albums/{album_id}", params={"withoutAssets": "true"})
    result = {
        "album_id": album_id, "album_name": resolved,
        "google_items": len(items), "already_in_immich": already, "uploaded": uploaded,
        "album_count": album.get("assetCount"), "new_asset_ids": new_ids,
    }
    if failed:
        result["failed"] = failed
    return result


_sync_jobs: Dict[str, Dict[str, Any]] = {}
_sync_lock = asyncio.Lock()
SYNC_JOBS_KEPT = 20


def _job_view(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if k != "task"}


def _start_sync_job(urls: List[str], album_name: Optional[str],
                    remembered: bool = False) -> Dict[str, Any]:
    """A sync running on the server's own loop, one at a time, outliving the call.
    A re-sync of the remembered albums answers {"albums": [...]}, however many."""
    job: Dict[str, Any] = {"job_id": uuid.uuid4().hex[:12], "status": "queued",
                           "urls": urls, "started_at": datetime.now(timezone.utc).isoformat(),
                           "progress": {}, "result": None, "error": None}

    async def run() -> None:
        async with _sync_lock:
            job["status"] = "running"
            try:
                results = []
                for url in urls:
                    results.append(await _sync_google_album(url, album_name, job["progress"]))
                job["result"] = {"albums": results} if remembered else results[0]
                job["status"] = "done"
            except GoogleRefused as exc:
                job["status"], job["error"] = "failed", str(exc)
            except Exception as exc:  # noqa: BLE001 - reported through the status tool
                job["status"], job["error"] = "failed", _error(exc)
            finally:
                job["finished_at"] = datetime.now(timezone.utc).isoformat()

    job["task"] = asyncio.get_running_loop().create_task(run())
    _sync_jobs[job["job_id"]] = job
    for stale in list(_sync_jobs)[:-SYNC_JOBS_KEPT]:
        if _sync_jobs[stale]["status"] in ("done", "failed"):
            del _sync_jobs[stale]
    return job


if MCP_MODE == "full":

    @mcp.tool(
        name="immich_sync_google_album",
        annotations={"title": "Pull a shared Google Photos album into Immich",
                     "readOnlyHint": False, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_sync_google_album(
        url: Annotated[Optional[str], Field(
            description="A shared album link: https://photos.app.goo.gl/... or "
                        "https://photos.google.com/share/...?key=... Omit to re-sync every "
                        "album synced before."
        )] = None,
        album_name: Annotated[Optional[str], Field(
            description="The Immich album to mirror it into, found by name or created. "
                        "Defaults to the album it synced into before, else the Google title."
        )] = None,
    ) -> str:
        """Pull a SHARED Google Photos album into Immich and mirror it into an album.

        Additive: what was deleted on the Google side stays in Immich, and nothing
        is ever removed. An item counts as already in Immich when an asset of the
        same type was taken within a second of it (nothing is downloaded), or when
        the downloaded file's checksum is one Immich holds; otherwise it is
        uploaded with its Google capture time. A second sync of an unchanged album
        downloads and uploads nothing.

        Only Google Photos addresses are fetched, every redirect included; any
        other URL is refused before a request goes out.

        A large album takes minutes. If the sync is not done within
        GOOGLE_SYNC_WAIT_SECONDS the call returns a job_id; read it with
        immich_sync_status.

        Returns:
            str: JSON {"album_id": str, "album_name": str, "google_items": int,
                       "already_in_immich": int, "uploaded": int, "album_count": int,
                       "new_asset_ids": [str], "failed": [{"google_id", "error"}] (only
                       when some item failed), "job_id": str}
                 or, without url, {"albums": [that, per remembered album], "job_id": str};
                 or, still running, {"job_id": str, "status": "queued"|"running",
                 "progress": {...}}; or a plain sentence of refusal.
        """
        try:
            resync = not (url and url.strip())
            if not resync:
                _guard_share_url(url)
                urls = [url.strip()]
            else:
                known = _sync_state_load()["albums"].values()
                urls = [a["url"] for a in known if a.get("url")]
                if not urls:
                    return ("No Google album has been synced yet, so there is nothing to "
                            "re-sync. Pass a shared album url.")
                album_name = None
            job = _start_sync_job(urls, album_name, remembered=resync)
            await asyncio.wait({job["task"]}, timeout=GOOGLE_SYNC_WAIT_SECONDS)
            if job["status"] == "done":
                return json.dumps({**job["result"], "job_id": job["job_id"]},
                                  ensure_ascii=False, indent=1)
            if job["status"] == "failed":
                return job["error"]
            return json.dumps({"job_id": job["job_id"], "status": job["status"],
                               "progress": job["progress"],
                               "next": "Call immich_sync_status with this job_id."},
                              ensure_ascii=False, indent=1)
        except GoogleRefused as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_sync_status",
        annotations={"title": "Status of Google Photos album syncs",
                     "readOnlyHint": True, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": False},
    )
    async def immich_sync_status(
        job_id: Annotated[Optional[str], Field(
            description="A job_id from immich_sync_google_album. Omit for every recent job "
                        "and every remembered album."
        )] = None,
    ) -> str:
        """Read a Google album sync: queued, running (with progress), done (with the
        same result immich_sync_google_album returns) or failed (with why).

        Without job_id: every job since the server started, and every album that
        a url-less immich_sync_google_album would re-sync.
        """
        if job_id:
            job = _sync_jobs.get(job_id.strip())
            if not job:
                return (f"No sync job {job_id!r}. Jobs live in memory and are gone after a "
                        "server restart; call immich_sync_status without job_id to list them.")
            return json.dumps(_job_view(job), ensure_ascii=False, indent=1)
        albums = [{k: v for k, v in a.items() if k != "items"} | {"items_known": len(a.get("items") or {})}
                  for a in _sync_state_load()["albums"].values()]
        return json.dumps({"jobs": [_job_view(j) for j in _sync_jobs.values()],
                           "remembered_albums": albums}, ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- photos elsewhere
# A photo that is not in Immich yet: found where it is, and only the chosen ones brought.
# The searching and the downloading are done on the PC by the photos door, which holds a
# signed-in Google session and the iCloud folder. Every caller gets these two tools and
# nothing else of that session: no address, page or cookie passes through them.

PHOTOS_MAX = 40
PHOTOS_WAIT_SECONDS = 200.0  # under the client's 230 s timeout
PHOTOS_REMEMBERED = 2000
LIVE_PHOTO_MAX_BYTES = 1024 ** 3
_DOOR_FIND = httpx.Timeout(180.0, connect=10.0)
_DOOR_FETCH = httpx.Timeout(900.0, connect=10.0)

_photos_found: Dict[tuple, Dict[str, Any]] = {}  # (source, id): what photos_find said of it
_photos_jobs: Dict[tuple, Dict[str, Any]] = {}   # what photos_bring is still at


class PhotoSource(str, Enum):
    GOOGLE = "google"
    ICLOUD = "icloud"


class PhotosRefused(Exception):
    """A sentence for the caller. `whole`: no other item would fare better. `signed_out`: the
    door's browser is not signed in to Google."""

    def __init__(self, sentence: str, whole: bool = False, signed_out: bool = False):
        super().__init__(sentence)
        self.whole = whole
        self.signed_out = signed_out


@contextlib.asynccontextmanager
async def _ask_door(path: str, question: Dict[str, Any], timeout: httpx.Timeout) -> Any:
    """The door's answer, as a response whose body has not been read."""
    if not (PHOTOS_DOOR_URL and PHOTOS_DOOR_TOKEN):
        raise PhotosRefused("The photos door is not set up on the PC: see 'Photos that are not in "
                            "Immich yet' in the README.", whole=True)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream("POST", PHOTOS_DOOR_URL + path, json=question, headers={
                    "Authorization": f"Bearer {PHOTOS_DOOR_TOKEN}"}) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    try:
                        said = resp.json()
                    except ValueError:
                        said = {}
                    raise PhotosRefused(said.get("error") or f"The photos door on the PC answered "
                                        f"HTTP {resp.status_code}.", said.get("code") != "item",
                                        said.get("signed_in") is False)
                yield resp
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise PhotosRefused("The photos door is not running on the PC. It starts when the person "
                            "logs on there.", whole=True) from None
    except httpx.TimeoutException:
        raise PhotosRefused("The photos door on the PC did not answer in time.") from None
    except httpx.TransportError:
        raise PhotosRefused("The photos door on the PC broke off its answer.") from None


def _photo_day(value: Optional[str], name: str) -> Optional[str]:
    if not (value and value.strip()):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise PhotosRefused(f"{name} must be a day, as 2026-12-18.") from None


def _photo_moment(hit: Dict[str, Any]) -> Dict[str, Any]:
    """A hit as _immich_same_moment takes it."""
    return {"taken_ms": round(datetime.fromisoformat(hit["taken_at"]).timestamp() * 1000),
            "video": hit["type"] == "video"}


async def _same_moments(hits: List[Dict[str, Any]]) -> List[Optional[str]]:
    gate = asyncio.Semaphore(8)

    async def one(hit: Dict[str, Any]) -> Optional[str]:
        async with gate:
            return await _immich_same_moment(_photo_moment(hit))

    return list(await asyncio.gather(*(one(h) for h in hits)))


async def _fetch_photo(source: str, given: str, path: str) -> str:
    """Stream one original from the door to `path`; its file name."""
    async with _ask_door("/fetch", {"source": source, "id": given}, _DOOR_FETCH) as resp:
        with open(path, "wb") as fh:
            async for chunk in resp.aiter_bytes():
                fh.write(chunk)
        name = os.path.basename(unquote(resp.headers.get("x-name", "")).replace("\\", "/"))
    return re.sub(r'[\x00-\x1f"]', "_", name).strip(" .") or "photo"


def _live_photo(path: str, folder: str) -> tuple:
    """((path, name) of the photo, the same of its motion or None), out of the zip that
    Google gives for a live photo."""
    parts: Dict[str, tuple] = {}
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            name = os.path.basename(info.filename.replace("\\", "/"))
            kind = folders.MEDIA.get(folders.ending(name), "").partition("/")[0]
            if not kind or kind in parts:
                continue
            if info.file_size > LIVE_PHOTO_MAX_BYTES:
                raise PhotosRefused(f"{name} in the download is too large.")
            out = os.path.join(folder, kind)
            with z.open(info) as packed, open(out, "wb") as fh:
                shutil.copyfileobj(packed, fh)
            parts[kind] = (out, name)
    if not parts:
        raise PhotosRefused("The download is a zip without a photo or a video in it.")
    still, motion = parts.get("image"), parts.get("video")
    return (still, motion) if still else (motion, None)


async def _bring_photo(source: str, given: str, hit: Dict[str, Any]) -> Dict[str, str]:
    """Download one original and put it in Immich, unless Immich holds its bytes."""
    async def upload(path: str, name: str, which: str, **more: str) -> Dict[str, Any]:
        mime = (folders.MEDIA.get(folders.ending(name)) or mimetypes.guess_type(name)[0]
                or "application/octet-stream")
        return await _immich_post_file(path, name, mime, {
            "deviceId": f"photos-{source}", "deviceAssetId": f"{source}-{given}{which}",
            "fileCreatedAt": hit["taken_at"], "fileModifiedAt": hit["taken_at"], **more})

    with tempfile.TemporaryDirectory() as tmp:
        path, motion = os.path.join(tmp, "original"), None
        name = await _fetch_photo(source, given, path)
        if folders.ending(name) == ".zip":
            (path, name), motion = await asyncio.to_thread(_live_photo, path, tmp)
        sha1 = await asyncio.to_thread(folders.sha1_of, path)
        check = await _post_json("/api/assets/bulk-upload-check",
                                 {"assets": [{"id": given, "checksum": sha1}]})
        held = (check.get("results") or [{}])[0]
        if held.get("action") == "reject" and held.get("assetId"):
            return {"status": "already there", "asset_id": held["assetId"]}
        more = {}
        if motion:
            more["livePhotoVideoId"] = (await upload(*motion, "-motion"))["id"]
        made = await upload(path, name, "", **more)
    return {"status": "already there" if made.get("status") == "duplicate" else "uploaded",
            "asset_id": made["id"]}


async def _bring_photos(source: str, ids: List[str], album: Optional[str],
                        job: Dict[str, Any]) -> Dict[str, Any]:
    hits = [_photos_found[source, i] for i in ids]
    # All of them before the first upload, or one of a burst would hide the next.
    there = await _same_moments(hits)
    items: List[Dict[str, Any]] = []
    stopped: Optional[PhotosRefused] = None
    for given, hit, held in zip(ids, hits, there):
        try:
            if held:
                said = {"status": "already there", "asset_id": held}
            elif stopped:
                raise stopped
            else:
                said = await _bring_photo(source, given, hit)
        except ImmichDown:
            raise
        except Exception as exc:  # noqa: BLE001 - one item must not lose the others
            if isinstance(exc, PhotosRefused) and exc.whole:
                stopped = exc
            said = {"status": "failed",
                    "error": str(exc) if isinstance(exc, PhotosRefused) else _error(exc)}
        items.append({"id": given, **said})
        job["done"] = len(items)
    done = [i["asset_id"] for i in items if i.get("asset_id")]
    if stopped and not done:
        raise stopped
    answer: Dict[str, Any] = {"items": items}
    if album and done:
        try:
            answer["album_id"], answer["album_name"] = await _immich_album(album, None, None)
            for asset_id in dict.fromkeys(done):
                await _file_into_album(answer["album_id"], asset_id)
        except Exception as exc:  # noqa: BLE001 - what was uploaded must still be told
            answer["album_error"] = _error(exc)
    return answer


async def photos_find(
    source: Annotated[PhotoSource, Field(
        description="google: his Google Photos, with what a partner shares with him. icloud: the "
                    "iCloud Photos folder on the PC.")],
    query: Annotated[Optional[str], Field(
        description="google only: what Google Photos' own search takes - a person, a place, a "
                    "thing.", max_length=200)] = None,
    date_from: Annotated[Optional[str], Field(
        description="The first day, as 2026-12-18. For one day give the same as date_to.")] = None,
    date_to: Annotated[Optional[str], Field(description="The last day, included.")] = None,
    max: Annotated[int, Field(  # noqa: A002
        description="How many to return (1-40).", ge=1, le=PHOTOS_MAX)] = 24,
    skip: Annotated[int, Field(
        description="How many results to pass over: for the next ones, as many as were already "
                    "returned for the same question.", ge=0, le=PHOTOS_REMEMBERED)] = 0,
) -> list:
    """Look for photos and videos that may not be in Immich yet, where they are.

    Nothing is downloaded or changed. Look at the numbered picture, choose, and pass the
    ids of the chosen ones to photos_bring. Give a query, dates, or both; icloud takes
    dates only. in_immich is the asset Immich has of that type within a second of it, so
    that one need not be brought.

    In icloud the time is the file's, which can differ from the capture time, and a file
    that is not on the PC may have no picture: its cell is empty.

    Returns:
        list: a TextContent with JSON {"hits": [{"n": int, "id": str, "taken_at": str,
        "type": "photo"|"video", "in_immich": asset id or null}], "more": true when there
        may be others - ask again with skip}, then an ImageContent with the same numbers. Or
        one TextContent: JSON {"signed_in": false, "error": str} when a person has to sign
        in to Google on the PC, else a sentence saying what is wrong.
    """
    try:
        words = (query or "").strip() or None
        first, last = _photo_day(date_from, "date_from"), _photo_day(date_to, "date_to")
        if first and last and first > last:
            raise PhotosRefused("date_from is after date_to.")
        if source == PhotoSource.ICLOUD:
            if words:
                raise PhotosRefused("The iCloud folder can be searched only by date: leave out query, "
                                    "give date_from and date_to, and choose from the picture.")
            if not (first or last):
                raise PhotosRefused("Give date_from, date_to or both: the iCloud folder is searched "
                                    "by date.")
        elif not (words or first or last):
            raise PhotosRefused("Give a query or a date to search for.")
        async with _ask_door("/find", {"source": source.value, "query": words, "date_from": first,
                                       "date_to": last, "max": max, "skip": skip}, _DOOR_FIND) as resp:
            await resp.aread()
            said = resp.json()
        hits = said["hits"]
        there = await _same_moments(hits)
        for hit in hits:
            _photos_found.pop((source.value, hit["id"]), None)
            _photos_found[source.value, hit["id"]] = {"taken_at": hit["taken_at"], "type": hit["type"]}
        for old in list(_photos_found)[:-PHOTOS_REMEMBERED]:
            del _photos_found[old]
        answer = [TextContent(type="text", text=_compact({
            "hits": [{"n": n, "id": hit["id"], "taken_at": hit["taken_at"], "type": hit["type"],
                      "in_immich": held} for n, (hit, held) in enumerate(zip(hits, there), 1)],
            "more": bool(said.get("more"))}))]
        if hits:
            answer.append(_numbered(
                [base64.b64decode(h["picture"]) if h.get("picture") else None for h in hits],
                [h["type"] == "video" for h in hits]))
        return answer
    except PhotosRefused as exc:
        if exc.signed_out:
            return [TextContent(type="text", text=_compact({"signed_in": False, "error": str(exc)}))]
        return [TextContent(type="text", text=str(exc))]
    except Exception as exc:  # noqa: BLE001
        return [TextContent(type="text", text=_error(exc))]


async def photos_bring(
    source: Annotated[PhotoSource, Field(description="The source photos_find was given.")],
    ids: Annotated[List[str], Field(
        description="The ids of the chosen ones, from photos_find.", min_length=1,
        max_length=PHOTOS_MAX)],
    album: Annotated[Optional[str], Field(
        description="The Immich album to file them under. Matched case-insensitively; created if "
                    "absent. Omit for none.")] = None,
) -> str:
    """Bring chosen photos and videos into Immich, at original quality, with their time.

    Only these are downloaded. One that Immich has already - of that type within a second
    of it, or the same bytes - is not uploaded again, and is put in the album too. Nothing
    is changed or deleted in Google Photos or iCloud.

    Large videos take minutes. If the answer says "running", call again with the same
    arguments for the result; nothing is downloaded twice.

    Returns:
        str: JSON {"items": [{"id": str, "status": "uploaded"|"already there"|"failed",
                   "asset_id": str, or "error": str when failed}],
                   "album_id": str, "album_name": str, "album_error": str}
             or {"status": "running", "done": int, "of": int, "next": str},
             or a sentence saying what is wrong.
    """
    try:
        if album is not None and not album.strip():
            raise PhotosRefused("album is empty.")
        wanted = list(dict.fromkeys(ids))
        key = (source.value, tuple(wanted), (album or "").strip())
        job = _photos_jobs.get(key)
        if job is None:
            if any((source.value, i) not in _photos_found for i in wanted):
                raise PhotosRefused("Not every id is from a recent photos_find with this source. "
                                    "Call photos_find again and use the ids it returns.")
            job = _photos_jobs[key] = {"done": 0}
            job["task"] = asyncio.get_running_loop().create_task(
                _bring_photos(source.value, wanted, key[2] or None, job))
        await asyncio.wait({job["task"]}, timeout=PHOTOS_WAIT_SECONDS)
        if not job["task"].done():
            return _compact({"status": "running", "done": job["done"], "of": len(wanted),
                             "next": "Call photos_bring again with the same arguments."})
        _photos_jobs.pop(key, None)
        return json.dumps(job["task"].result(), ensure_ascii=False, indent=1)
    except PhotosRefused as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


_FIND_NOTES = {"title": "Find photos in Google Photos or iCloud", "readOnlyHint": True,
               "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
_BRING_NOTES = {"title": "Bring chosen photos into Immich", "readOnlyHint": False,
                "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
caller_mcp.tool(name="photos_find", annotations=_FIND_NOTES)(photos_find)
caller_mcp.tool(name="photos_bring", annotations=_BRING_NOTES)(photos_bring)
if MCP_MODE == "full":
    mcp.tool(name="photos_find", annotations=_FIND_NOTES)(photos_find)
    mcp.tool(name="photos_bring", annotations=_BRING_NOTES)(photos_bring)


# --------------------------------------------------------------------------- health


# On `mcp` and below caller_mcp, so a caller with a key of its own is not told who else calls.
@mcp.tool(
    name="immich_health",
    annotations={"title": "What this server runs and who has been calling it",
                 "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False},
)
async def immich_health() -> str:
    """The build and mode of this server, and who has been calling its MCP endpoint.

    `access` is counts, times, addresses and tool names, never what was asked or
    answered: calls in the last day beside the usual, refused calls with why and
    from where, callers from an address not seen before (unknown_24h), and callers
    first seen this week (new_callers_7d). Until `learning_until` a new address says
    nothing yet.

    Returns:
        str: JSON {"build": str, "mode": "read"|"full", "access": {...}}
    """
    return json.dumps({"build": BUILD_SHA, "mode": MCP_MODE,
                       "access": await asyncio.to_thread(ACCESS.block)},
                      ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- transport


# This server has /healthz, /mcp, /upload/<ticket> for PUT and POST, and /download/<ticket>
# for GET. Everything else is answered 404, and that matters more than it looks.
#
# A client registering this server first probes for an OAuth authorization server
# at /.well-known/oauth-protected-resource and friends. Under the MCP auth spec a
# 401 means "authenticate, here is where to start" — so answering a discovery
# probe with 401 sends the client hunting for an OAuth server that does not
# exist. It then fails to register a client and reports that *this server's*
# sign-in service is broken, which points the blame at the wrong component
# entirely. A 404 says plainly: no OAuth here, use the credential you were given.
#
# Whitelisting the real routes, rather than blacklisting /.well-known/,
# survives a reverse proxy that strips a path prefix before forwarding — in which
# case the probe arrives as /oauth-protected-resource with no /.well-known/ on it
# and a prefix test would miss.
#
# The same trap exists outside this process and cannot be fixed from in here: a
# SPA like Immich answers any unknown path with its index page and HTTP 200, so
# if it holds the root of the hostname it will answer these probes with HTML that
# the client tries to parse as OAuth metadata. Route the discovery paths to this
# server, or give it its own hostname.
OPEN_PATHS = frozenset({"/healthz"})


def _whose(given: str, digests: Dict[str, str]) -> Optional[str]:
    """The name whose digest is this token's. Every one is compared, whichever fits."""
    return next(iter([name for name, digest in digests.items()
                      if hmac.compare_digest(_sha256(given), digest)]), None)


class BearerAuth(BaseHTTPMiddleware):
    """The tunnel URL is guessable in principle; this makes knowing it insufficient.

    Each listener takes its own tokens, {name: SHA-256}, and no other's. `in_url` names
    those of them that are also good as ?token=."""

    def __init__(self, app, digests: Dict[str, str], in_url: tuple = ()):
        super().__init__(app)
        self.digests = digests
        self.in_url = {name: digests[name] for name in in_url}

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path in OPEN_PATHS:
            return await call_next(request)

        # The ticket in the path is the credential here, and the route checks it.
        if request.method in ("PUT", "POST") and _UPLOAD_PATH.fullmatch(path):
            return await call_next(request)
        if request.method == "GET" and _DOWNLOAD_PATH.fullmatch(path):
            return await call_next(request)

        # Not the MCP endpoint => nothing lives here. Say so, and say it before
        # the auth check, so a discovery probe never sees a 401.
        if path.rstrip("/") != MCP_PATH:
            return JSONResponse({"error": "not_found"}, status_code=404)

        header = request.headers.get("authorization", "")
        whose = _whose(header[7:], self.digests) if header.startswith("Bearer ") else None

        # For clients that cannot attach a custom header. Tokens in query strings leak
        # into proxy and server logs, so only the keys named in `in_url` open this way.
        if whose is None and self.in_url:
            whose = _whose(request.query_params.get("token", ""), self.in_url)

        if whose is not None:
            _caller_name.set(whose)  # this request's own context
            access.opened(request.scope, whose)
            return await call_next(request)

        return JSONResponse({"error": "unauthorized"}, status_code=401)


async def _healthz(_request):
    return JSONResponse({"ok": True, "immich_url": IMMICH_URL,
                         "build": BUILD_SHA, "mode": MCP_MODE})


def _with_tickets(served: Any, private: bool) -> Any:
    for under in ("", MCP_PATH):
        served.router.routes += [
            Route(under + "/upload/{ticket}", _upload_route(private), methods=["PUT", "POST"]),
            Route(under + "/download/{ticket}", _download_route(private), methods=["GET"])]
    return served


app = _with_tickets(mcp.streamable_http_app(), private=False)
app.router.routes.append(Route("/healthz", _healthz))
app.add_middleware(
    BearerAuth,
    digests={MAIN_PORT: _sha256(MCP_BEARER_TOKEN),
             **({DUET: _sha256(DUET_TOKEN)} if DUET_TOKEN else {})},
    in_url=((MAIN_PORT,) if ALLOW_QUERY_TOKEN else ()) + ((DUET,) if DUET_TOKEN else ()))
app.add_middleware(access.AccessRecord, access=ACCESS)  # last, so it is outside the gate

# The private listener: /mcp and what its own tickets open, a token in the header and never in the URL.
private_app = None
if CALLER_TOKENS:
    private_app = _with_tickets(caller_mcp.streamable_http_app(), private=True)
    private_app.add_middleware(BearerAuth, digests={name: _digest(t) for name, t in CALLER_TOKENS.items()})
    private_app.add_middleware(access.AccessRecord, access=ACCESS)


class RedactToken(logging.Filter):
    """Keep every token out of the access log.

    Uvicorn logs the full request line, so ?token=... would otherwise sit in
    `docker logs` in plaintext indefinitely. TLS protects the token in flight;
    nothing protects it once it has been written to disk. This is the gap that
    makes query-string auth genuinely worse than a header, so close it.
    """

    _pat = re.compile(r"(token=)[^&\s\"']+")
    _ticket = re.compile(r"(/(?:up|down)load/)[^/?\s\"']+")
    # Longest first, so a token that begins with another leaves no tail behind.
    _known = sorted(filter(None, [MCP_BEARER_TOKEN, DUET_TOKEN, *CALLER_TOKENS.values()]),
                    key=len, reverse=True)

    def _clean(self, text: str) -> str:
        text = self._ticket.sub(r"\1[REDACTED]", self._pat.sub(r"\1[REDACTED]", text))
        for token in self._known:
            text = text.replace(token, "[REDACTED]")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._clean(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = self._clean(record.msg)
        return True


async def _serve_both() -> None:
    """The main and the private listener in one process; when one stops, both do."""
    import uvicorn

    servers = [uvicorn.Server(uvicorn.Config(served, host="0.0.0.0", port=port))
               for served, port in ((app, PORT), (private_app, PRIVATE_PORT))]
    running = [asyncio.ensure_future(server.serve()) for server in servers]
    await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
    for server in servers:
        server.should_exit = True
    await asyncio.gather(*running)


if __name__ == "__main__":
    import uvicorn

    for _name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(_name).addFilter(RedactToken())

    if private_app is None:
        uvicorn.run(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(_serve_both())
