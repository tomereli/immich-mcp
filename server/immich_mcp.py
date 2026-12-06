#!/usr/bin/env python3
"""MCP server exposing a self-hosted Immich photo library.

Built for one job: letting a model actually look at the photographs instead of being
handed a URL it cannot fetch. Images come back as real MCP image content blocks,
resized and JPEG-encoded, never as links.

Capability is set by MCP_MODE on this server rather than by the Immich API key: the
key is local and never leaves the machine, while this endpoint is the exposed one.
MCP_MODE=read registers only read tools; MCP_MODE=full adds upload and album tools.
Neither mode registers anything that deletes.

Transport is streamable HTTP with stateless JSON responses, because the intended
client is a hosted assistant that only connects to remote URL-based MCP servers.
"""

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Annotated, Any, Dict, List, Optional

import httpx
from PIL import Image as PILImage
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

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
#   full  - adds upload, album creation, and adding assets to albums.
# Nothing in either mode can delete. That is deliberate and not configurable.
MCP_MODE = os.environ.get("MCP_MODE", "read").strip().lower()
if MCP_MODE not in ("read", "full"):
    raise SystemExit(f"MCP_MODE must be 'read' or 'full', got {MCP_MODE!r}")

# The commit this image was built from, passed by ops/autodeploy.py as the
# BUILD_SHA build argument. healthz reports it, and ops/verify.py refuses a
# deploy whose running server does not name the commit it was given. An image
# built by hand says "dev", which is no commit at all.
BUILD_SHA = os.environ.get("IMMICH_MCP_BUILD_SHA", "").strip() or "dev"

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

mcp = FastMCP(
    "immich_mcp",
    stateless_http=True,
    json_response=True,
    streamable_http_path=MCP_PATH,
    transport_security=_security,
)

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
        meta = await _get_json(f"/api/assets/{asset_id}")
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
    """Get one asset's date, dimensions, size and album membership without fetching pixels.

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
          "albums": [{"album_id": str, "name": str}]
        }
    """
    try:
        meta = await _get_json(f"/api/assets/{asset_id}")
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
        if (timestamps is None) == (count is None):
            return [TextContent(type="text", text=(
                "Pass exactly one of timestamps or count. Use count to sample a clip you "
                "have not seen yet; use timestamps once you know where to look."
            ))]

        meta = await _get_json(f"/api/assets/{asset_id}")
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
        meta = await _get_json(f"/api/assets/{asset_id}")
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

        n = int(max_height)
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


# --------------------------------------------------------------------------- transcripts
# A video's words, so a conversation can read what was said and then ask
# immich_get_video_frames for the moments that matter.
#
# ON THIS MACHINE. faster-whisper with ivrit.ai's Hebrew Whisper (large-v3
# turbo, CTranslate2) - the same model plants-hub and health-mcp use for voice
# messages. Nothing leaves the house and nothing is billed. The model is
# downloaded once into TRANSCRIBE_CACHE_DIR (a volume, so a rebuild keeps it),
# LOADED WHEN A VIDEO IS ASKED ABOUT and let go after TRANSCRIBE_IDLE_SECONDS:
# held, it is ~2 GB of a machine whose memory is tight.

TRANSCRIBE_MODEL = os.environ.get(
    "TRANSCRIBE_MODEL", "ivrit-ai/whisper-large-v3-turbo-ct2").strip()
TRANSCRIBE_DEVICE = os.environ.get("TRANSCRIBE_DEVICE", "").strip() or "cpu"
TRANSCRIBE_COMPUTE = (os.environ.get("TRANSCRIBE_COMPUTE", "").strip()
                      or ("float16" if TRANSCRIBE_DEVICE == "cuda" else "int8"))
TRANSCRIBE_CACHE_DIR = os.environ.get("TRANSCRIBE_CACHE_DIR", "/models").strip() or None
try:
    TRANSCRIBE_IDLE_SECONDS = max(0, int(os.environ.get("TRANSCRIBE_IDLE_SECONDS", "600")))
except ValueError:
    TRANSCRIBE_IDLE_SECONDS = 600
# One call transcribes at most this much audio. On the processor the turbo model
# runs at a few times real time, so twenty minutes is a few minutes' wait; a
# longer video is read in windows with start_seconds/end_seconds.
MAX_TRANSCRIBE_SECONDS = float(os.environ.get("MAX_TRANSCRIBE_SECONDS", "1200"))

_whisper = None
_whisper_lock = asyncio.Lock()
_whisper_idle: Optional[asyncio.TimerHandle] = None
# (asset_id, start, end, language) -> transcript. A video does not change, so a
# second question about the same clip costs nothing.
_transcripts: Dict[Any, Dict[str, Any]] = {}


class WhisperMissing(Exception):
    """faster-whisper is not installed - the image was built without it."""


def _load_whisper():
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise WhisperMissing(str(exc)) from exc
    try:
        return WhisperModel(TRANSCRIBE_MODEL, device=TRANSCRIBE_DEVICE,
                            compute_type=TRANSCRIBE_COMPUTE,
                            download_root=TRANSCRIBE_CACHE_DIR)
    except Exception:  # noqa: BLE001 - a card that cannot be had falls back to the processor
        if TRANSCRIBE_DEVICE == "cpu":
            raise
        log.warning("transcription on %s failed; falling back to the processor", TRANSCRIBE_DEVICE)
        return WhisperModel(TRANSCRIBE_MODEL, device="cpu", compute_type="int8",
                            download_root=TRANSCRIBE_CACHE_DIR)


def _let_go_of_whisper() -> None:
    global _whisper, _whisper_idle
    _whisper = None
    _whisper_idle = None
    import gc
    gc.collect()


def _hold_whisper_for_a_while() -> None:
    global _whisper_idle
    if _whisper_idle is not None:
        _whisper_idle.cancel()
        _whisper_idle = None
    if TRANSCRIBE_IDLE_SECONDS:
        _whisper_idle = asyncio.get_running_loop().call_later(
            TRANSCRIBE_IDLE_SECONDS, _let_go_of_whisper)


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


def _transcribe_pcm(model, pcm: bytes, language: Optional[str]) -> Dict[str, Any]:
    import numpy as np

    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    segments, info = model.transcribe(
        audio, language=language, beam_size=5, vad_filter=True,
        condition_on_previous_text=False,
    )
    return {
        "language": getattr(info, "language", language),
        "language_probability": round(float(getattr(info, "language_probability", 0) or 0), 2),
        "segments": [
            {"start": round(float(s.start), 2), "end": round(float(s.end), 2),
             "text": (s.text or "").strip()}
            for s in segments if (s.text or "").strip()
        ],
    }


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
    English), so nothing leaves the house. The first call after a quiet spell
    loads the model, which takes a little longer. A result is kept, so asking
    about the same clip again is instant.

    One call covers at most 20 minutes of audio; for a longer video pass
    start_seconds/end_seconds and read it in windows.

    Returns:
        str: a header (file, duration, language), then one line per stretch of
        speech as "[m:ss–m:ss] words", then a hint for fetching frames. A clip
        with no audio track, or with no speech in it, says so plainly.
    """
    try:
        meta = await _get_json(f"/api/assets/{asset_id}")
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
            pcm = await _extract_audio(asset_id, lo or None, end_seconds if end_seconds is not None else None)
            if len(pcm) < 16000 * 2 // 2:            # under half a second of sound
                return "The audio track is empty, so there is nothing to transcribe."
            global _whisper
            async with _whisper_lock:
                if _whisper is None:
                    _whisper = await asyncio.to_thread(_load_whisper)
                model = _whisper
                result = await asyncio.to_thread(_transcribe_pcm, model, pcm, key[3])
                _hold_whisper_for_a_while()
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
        segments = result.get("segments") or []
        if not segments:
            return head + "\n\nNo speech was heard in this stretch."
        lines = [f"[{_clock(lo + s['start'])}–{_clock(lo + s['end'])}] {s['text']}"
                 for s in segments]
        tail = ("\n\nTimes are seconds into the video. To see a moment, call "
                "immich_get_video_frames with timestamps at those seconds.")
        return head + "\n\n" + "\n".join(lines) + tail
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
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SearchRefused(Exception):
    """An argument this tool can answer only with a sentence, not a search."""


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


async def _excluded_asset_ids(album_ids: List[str]) -> set:
    """Every asset id in the named albums, or SearchRefused for one that is not there."""
    for album in album_ids:
        if not _UUID_RE.match(album):
            raise SearchRefused(
                f"{album!r} is not an album id. Album ids come from immich_list_albums."
            )
    excluded: set = set()
    for album in album_ids:
        try:
            await _get_json(f"/api/albums/{album}", params={"withoutAssets": "true"})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 404):
                raise SearchRefused(
                    f"Immich has no album with id {album!r}. Album ids come from "
                    "immich_list_albums."
                ) from exc
            raise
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


@mcp.tool(
    name="immich_search",
    annotations={
        "title": "Search the Immich library by text, place, person and date",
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
    person: Annotated[Optional[str], Field(
        description="A person's name as named in Immich's People page, or a person id."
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

    country and city must match Immich's own strings. When a country Immich does
    not know returns nothing, the answer carries a note listing the ones it does.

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
        if city and city.strip():
            body["city"] = city.strip()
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
        if person and person.strip():
            body["personIds"] = [await _person_id(person.strip())]

        left_out = [a.strip() for a in exclude_album_ids or [] if a and a.strip()]
        if left_out:
            excluded = await _excluded_asset_ids(list(dict.fromkeys(left_out)))
            if not text:
                body["order"] = "desc"
            page, next_offset = await _search_excluding(
                "/api/search/smart" if text else "/api/search/metadata",
                body, excluded, offset, limit)
        else:
            # Immich pages by page number. An offset on a page boundary is that page;
            # any other offset reads from the start and drops what comes before it.
            if offset % limit == 0:
                body["page"], body["size"], skip = offset // limit + 1, limit, 0
            elif offset + limit <= IMMICH_SEARCH_PAGE_MAX:
                body["page"], body["size"], skip = 1, offset + limit, offset
            else:
                raise SearchRefused(
                    f"offset {offset} is not a multiple of limit {limit}, and past "
                    f"{IMMICH_SEARCH_PAGE_MAX} it has to be. Use the next_offset a previous "
                    "answer gave."
                )

            if text:
                data = await _post_json("/api/search/smart", body)
            else:
                body["order"] = "desc"
                data = await _post_json("/api/search/metadata", body)
            result = data.get("assets") or {}
            page = (result.get("items") or [])[skip:skip + limit]
            has_more = bool(result.get("nextPage")) and len(page) == limit
            next_offset = offset + len(page) if has_more else None
        answer: Dict[str, Any] = {
            "ranked_by": "query" if text else "newest",
            "count": len(page),
            "offset": offset,
            "has_more": next_offset is not None,
            "next_offset": next_offset,
            "assets": [_summarise(a) for a in page],
        }

        if not page and offset == 0 and body.get("country"):
            try:
                known = await _get_json("/api/search/suggestions",
                                        params={"type": "country", "includeNull": "false"})
            except Exception:  # noqa: BLE001 - the hint is a nicety, the answer stands
                known = None
            if isinstance(known, list) and body["country"] not in known:
                answer["note"] = (
                    f"Immich has no country called {body['country']!r}. "
                    f"The countries it knows: {', '.join(sorted(str(c) for c in known if c))}."
                )
        return json.dumps(answer, ensure_ascii=False, indent=1)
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


# --------------------------------------------------------------------------- writes
# Registered only when MCP_MODE=full. In read mode these tools do not exist at all -
# they are absent from tools/list, so there is nothing for a client to talk itself into.
#
# One rule holds across everything below: NOTHING HERE DESTROYS A PHOTOGRAPH.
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

if MCP_MODE == "full":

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

    @mcp.tool(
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
            r = (await _request("PUT", f"/api/albums/{album_id}/assets",
                                json={"ids": asset_ids})).json()
            return json.dumps(r, ensure_ascii=False, indent=1)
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
            # Report how many assets survive, so the caller can see nothing was lost.
            kept = len(await _album_assets(album_id))
            await _request("DELETE", f"/api/albums/{album_id}")
            return json.dumps({"deleted_album_id": album_id, "assets_kept": kept},
                              ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @mcp.tool(
        name="immich_trash_assets",
        annotations={"title": "Move photos to the Immich trash", "readOnlyHint": False,
                     "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    )
    async def immich_trash_assets(
        asset_ids: Annotated[List[str], Field(description="Asset ids to move to the trash.")],
    ) -> str:
        """Move photographs to Immich's trash, where they are recoverable.

        This is the strongest delete available here, and it is reversible:
        immich_restore_assets brings them back, and Immich keeps trashed items for
        the retention period set on the server (30 days by default). Permanently
        erasing them is only possible from Immich's own interface.

        Returns:
            str: JSON {"trashed": int, "asset_ids": [str], "recoverable": true,
                       "restore_with": "immich_restore_assets"}
                 or a plain-language error string.
        """
        try:
            # force is never sent. Immich defaults to the trash; that is the point.
            await _request("DELETE", "/api/assets", json={"ids": asset_ids})
            return json.dumps(
                {"trashed": len(asset_ids), "asset_ids": asset_ids, "recoverable": True,
                 "restore_with": "immich_restore_assets"},
                ensure_ascii=False, indent=1,
            )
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


# --------------------------------------------------------------------------- transport


# This server has exactly two routes. Everything else is answered 404, and that
# matters more than it looks.
#
# A client registering this server first probes for an OAuth authorization server
# at /.well-known/oauth-protected-resource and friends. Under the MCP auth spec a
# 401 means "authenticate, here is where to start" — so answering a discovery
# probe with 401 sends the client hunting for an OAuth server that does not
# exist. It then fails to register a client and reports that *this server's*
# sign-in service is broken, which points the blame at the wrong component
# entirely. A 404 says plainly: no OAuth here, use the credential you were given.
#
# Whitelisting the two real routes, rather than blacklisting /.well-known/,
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


class BearerAuth(BaseHTTPMiddleware):
    """The tunnel URL is guessable in principle; this makes knowing it insufficient."""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path in OPEN_PATHS:
            return await call_next(request)

        # Not the MCP endpoint => nothing lives here. Say so, and say it before
        # the auth check, so a discovery probe never sees a 401.
        if path.rstrip("/") != MCP_PATH:
            return JSONResponse({"error": "not_found"}, status_code=404)

        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and header[7:] == MCP_BEARER_TOKEN:
            return await call_next(request)

        # Fallback for clients that cannot attach a custom header. Off by default:
        # tokens in query strings leak into proxy and server logs, so only enable
        # this if the connector UI leaves no other option.
        if ALLOW_QUERY_TOKEN and request.query_params.get("token") == MCP_BEARER_TOKEN:
            return await call_next(request)

        return JSONResponse({"error": "unauthorized"}, status_code=401)


async def _healthz(_request):
    return JSONResponse({"ok": True, "immich_url": IMMICH_URL,
                         "build": BUILD_SHA, "mode": MCP_MODE})


app = mcp.streamable_http_app()
app.router.routes.append(Route("/healthz", _healthz))
app.add_middleware(BearerAuth)


class RedactToken(logging.Filter):
    """Keep the bearer token out of the access log.

    Uvicorn logs the full request line, so ?token=... would otherwise sit in
    `docker logs` in plaintext indefinitely. TLS protects the token in flight;
    nothing protects it once it has been written to disk. This is the gap that
    makes query-string auth genuinely worse than a header, so close it.
    """

    _pat = re.compile(r"(token=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._pat.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                for a in record.args
            )
        if isinstance(record.msg, str):
            record.msg = self._pat.sub(r"\1[REDACTED]", record.msg)
        return True


if __name__ == "__main__":
    import uvicorn

    for _name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(_name).addFilter(RedactToken())

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "3000")))
