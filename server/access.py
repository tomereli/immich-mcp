"""Who called this app's MCP door, and from where (aisdlc#395).

One line on the disk for every request to an MCP door, the refused ones too,
so that "is somebody else using my key" has something to be read from. Kept 30
days, one file a day, in a folder of its own: never in an app's database, so
never in its backups.

WHAT A LINE HOLDS: when, the JSON-RPC method and the tool's name, the status,
the address and how it is known, the user agent, and the NAME of the key that
opened the door (None: refused). WHAT IT NEVER HOLDS: arguments, results, a
token that was tried, or the path - in some apps the path is the token.

WHOSE ADDRESS IT IS. The apps listen behind `tailscale serve`/`funnel`, so the
socket's other end is the PC itself (in a container: Docker's gateway).
tailscaled writes the caller's address in X-Forwarded-For over whatever the
caller sent, and `Tailscale-Funnel-Request: ?1` on what came from the internet.
So a forwarded address is believed only when the socket's other end is that
door - the loopback or this container's own gateway. Another container, or a
machine on the LAN, is written down by its own address whatever it claims.

WHO IS KNOWN. Anthropic's published ranges, what ACCESS_KNOWN adds
("name=cidr,name=cidr"), the tailnet and the PC. Any other network is
`unknown` until a week after it first opened the door with a key: long enough
to be reported every day of that week, and then his own cloud machines stop
being news. `learning_until` says when the first week ends; before that, new
is not strange.

What it can and cannot tell is in aisdlc's docs/TOKENS.md.

Standard library only, and no app is named here: the file is the same bytes in
every app (ops/house_sync.py).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path
from statistics import median

log = logging.getLogger("house.access")

DAY = 86400.0
KEEP_DAYS = 30
LEARN_DAYS = 7
# A flood of refused calls must not fill the disk: past this many lines in a
# day they are counted, and written as one line a minute with `n`.
REFUSED_LINES_A_DAY = 2000
# What is read of a body to find the tool's name. The app has its own limit.
MAX_BODY = 4 * 1024 * 1024
SCOPE_KEY = "house_access"

# platform.claude.com/docs/en/api/ip-addresses, read 2026-12-29.
KNOWN = (("anthropic", "160.79.104.0/21"),
         ("anthropic", "153.61.216.0/21"),
         ("anthropic-files", "153.61.208.0/21"))
TAILNET = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48"))
NAME = re.compile(r"[A-Za-z0-9_.:/-]{1,80}")


# ------------------------------------------------------------ whose address

def gateways(route: str = "/proc/net/route") -> frozenset[str]:
    """This container's own gateways: the default one, and the first address
    of each network it is on, which is the one Docker gives the host."""
    found = set()
    try:
        rows = Path(route).read_text(encoding="ascii").splitlines()[1:]
    except (OSError, UnicodeDecodeError):
        return frozenset()
    for row in rows:
        cells = row.split()
        try:
            dest, gate = (int.from_bytes(bytes.fromhex(cells[i]), "little") for i in (1, 2))
        except (IndexError, ValueError):
            continue
        if gate:
            found.add(str(ipaddress.ip_address(gate)))
        elif dest:
            found.add(str(ipaddress.ip_address(dest + 1)))
    return frozenset(found)


_GATEWAYS = gateways()


def _ip(text):
    try:
        ip = ipaddress.ip_address(str(text or "").strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def where(peer, headers, doors=None) -> tuple[str, str]:
    """(via, address). `headers` is a list of (name, value) strings.

    via: funnel    the internet, through Tailscale Funnel
         tailnet   one of his own devices
         pc        a program on the PC, straight to the port
         direct    a socket that is not the door: the LAN, another container
         unclear   came through the door, with headers tailscaled does not write
    """
    doors = _GATEWAYS if doors is None else doors
    ip = _ip(peer)
    if ip is None or not (ip.is_loopback or str(ip) in doors):
        return "direct", str(ip) if ip else "none"
    named = [v for k, v in headers if k.lower() == "x-forwarded-for"]
    marks = [v.strip() for k, v in headers if k.lower() == "tailscale-funnel-request"]
    if not named and not marks:
        return "pc", "pc"
    said = _ip(named[0]) if len(named) == 1 else None
    if said is None:
        return "unclear", "none"
    if marks == ["?1"] and said.is_global:
        return "funnel", str(said)
    if not marks and any(said.version == n.version and said in n for n in TAILNET):
        return "tailnet", str(said)
    return "unclear", str(said)


def extra_known(text: str | None = None) -> tuple:
    text = os.environ.get("ACCESS_KNOWN", "") if text is None else text
    out = []
    for part in text.split(","):
        name, eq, cidr = part.strip().partition("=")
        if not eq:
            continue
        try:
            ipaddress.ip_network(cidr.strip(), strict=False)
        except ValueError:
            log.warning("ACCESS_KNOWN: %r is not a network, skipped", name)
            continue
        out.append((name.strip(), cidr.strip()))
    return tuple(out)


def _network(address: str) -> str:
    """The neighbourhood an address is learned by: a cloud machine comes back
    from the next address over."""
    ip = _ip(address)
    if ip is None:
        return address
    return str(ipaddress.ip_network("%s/%d" % (ip, 24 if ip.version == 4 else 64), strict=False))


# ------------------------------------------------------------------ the disk

class Access:
    """The record of one app's door."""

    def __init__(self, folder, known=None, clock=time.time) -> None:
        self.folder = Path(folder)
        self.clock = clock
        self.known = tuple((name, ipaddress.ip_network(cidr, strict=False))
                           for name, cidr in (KNOWN + extra_known() if known is None else known))
        self._lock = threading.Lock()
        self._day = None
        self._refused_today = 0
        self._held: Counter = Counter()
        self._held_at = 0.0
        self.trouble: str | None = None

    def add(self, *, via, address, status, key=None, why=None, method=None, tool=None,
            user_agent=None) -> None:
        """Never raises: a record that cannot be written is said in the block,
        and is no reason to refuse a call."""
        try:
            now = self.clock()
            line = {"at": round(now, 3), "via": via, "address": address, "status": status,
                    "key": key, "why": None if key else (why or "no key"),
                    "method": _name(method), "tool": _name(tool),
                    "user_agent": re.sub(r"[^\x20-\x7e]", "?", user_agent or "")[:160] or None}
            with self._lock:
                self._write(line, now)
            self.trouble = None
        except Exception as exc:                        # noqa: BLE001 - see the docstring
            if self.trouble is None:
                log.warning("the access record was not written: %s", type(exc).__name__)
            self.trouble = type(exc).__name__

    def _write(self, line: dict, now: float) -> None:
        day = _day(now)
        if day != self._day:
            self._flush()
            self._prune(now)
            self._day = day
            self._refused_today = sum(1 for e in self._read(day) if not e.get("key"))
        if not line["key"]:
            self._refused_today += 1
            if self._refused_today > REFUSED_LINES_A_DAY:
                if not self._held:
                    self._held_at = now
                self._held[(line["via"], line["address"], line["status"], line["why"])] += 1
                if now - self._held_at >= 60 or len(self._held) > 200:
                    self._flush()
                return
        self._append(day, [line])

    def _flush(self) -> None:
        if not self._held:
            return
        lines = [{"at": round(self._held_at, 3), "via": via, "address": address, "status": status,
                  "key": None, "why": why, "method": None, "tool": None, "user_agent": None, "n": n}
                 for (via, address, status, why), n in self._held.items()]
        # One line stands for the tail of a flood that comes from everywhere.
        if len(lines) > 20:
            lines.sort(key=lambda e: -e["n"])
            rest = sum(e["n"] for e in lines[20:])
            lines = lines[:20] + [dict(lines[20], address="many", via="many", n=rest)]
        self._append(_day(self._held_at), lines)
        self._held.clear()

    def _append(self, day: str, lines: list) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / (day + ".jsonl"), "a", encoding="utf-8", newline="\n") as out:
            out.write("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in lines))

    def _prune(self, now: float) -> None:
        oldest = _day(now - KEEP_DAYS * DAY)
        for file in self.folder.glob("????-??-??.jsonl"):
            if file.stem < oldest:
                file.unlink(missing_ok=True)

    def _read(self, day: str):
        try:
            text = (self.folder / (day + ".jsonl")).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for row in text.splitlines():
            try:
                entry = json.loads(row)
            except ValueError:                          # a line cut by a power loss
                continue
            if isinstance(entry, dict) and isinstance(entry.get("at"), (int, float)):
                yield entry

    def entries(self) -> list[dict]:
        with self._lock:
            self._flush() if self.folder.is_dir() else None
        now = self.clock()
        out = [e for back in range(KEEP_DAYS, -1, -1) for e in self._read(_day(now - back * DAY))
               if e["at"] > now - KEEP_DAYS * DAY]
        return sorted(out, key=lambda e: e["at"])

    # -------------------------------------------------------------- the block

    def who(self, entry: dict) -> str:
        """A name for where a call came from, or "unknown"."""
        if entry.get("via") in ("tailnet", "pc", "direct"):
            return entry["via"]
        ip = _ip(entry.get("address"))
        if ip is not None and entry.get("via") == "funnel":
            for name, network in self.known:
                if ip.version == network.version and ip in network:
                    return name
        return "unknown"

    def block(self) -> dict:
        """What an app's health tool answers under `access`. Counts, times,
        addresses and tool names; nothing that was asked or answered."""
        try:
            return self._block()
        except Exception as exc:                        # noqa: BLE001 - health answers anyway
            log.warning("the access record was not read: %s", type(exc).__name__)
            return {"ok": False, "trouble": type(exc).__name__}

    def _block(self) -> dict:
        now, every = self.clock(), self.entries()
        since = every[0]["at"] if every else None
        # The first week is counted from the record's own beginning. Once the
        # oldest line is dropped at 30 days it is long over.
        learning = since is None or now - since < LEARN_DAYS * DAY
        opened = [e for e in every if e.get("key")]
        refused = [e for e in every if not e.get("key") and e["at"] > now - DAY]
        calls = [e for e in opened if e.get("method") == "tools/call"]

        first: dict = {}
        for e in opened:
            first.setdefault((self.who(e), _network(e["address"])), e["at"])

        def new(e):
            return now - first[(self.who(e), _network(e["address"]))] < LEARN_DAYS * DAY

        def whence(e):
            who = self.who(e)
            return "learned" if who == "unknown" and not new(e) else who

        strangers: dict = {}
        for e in opened:
            if e["at"] > now - DAY and whence(e) == "unknown":
                s = strangers.setdefault(e["address"], {
                    "address": e["address"], "via": e["via"], "requests": 0,
                    "first": _iso(e["at"]), "tools": Counter()})
                s["requests"] += 1
                s["last"], s["key"], s["user_agent"] = _iso(e["at"]), e["key"], e["user_agent"]
                if e.get("tool"):
                    s["tools"][e["tool"]] += 1

        callers: dict = {}
        for e in opened:
            c = callers.setdefault((self.who(e), _network(e["address"]), _agent(e), e["key"]), {
                "from": self.who(e), "network": _network(e["address"]), "agent": _agent(e),
                "key": e["key"], "first": e["at"], "requests": 0})
            c["requests"] += 1
        fresh = sorted((c for c in callers.values() if now - c["first"] < LEARN_DAYS * DAY),
                       key=lambda c: -c["first"])

        def between(a, b):
            return sum(1 for e in calls if a < e["at"] <= b)

        days = int((now - since) // DAY) if since else 0
        usual = [between(now - (n + 1) * DAY, now - n * DAY) for n in range(1, days)]
        hour = [between(now - n * DAY - 3600, now - n * DAY) for n in range(1, days + 1)]
        return {
            "ok": self.trouble is None,
            **({"trouble": self.trouble} if self.trouble else {}),
            "since": _iso(since),
            "learning_until": _iso((since or now) + LEARN_DAYS * DAY) if learning else None,
            "calls_24h": between(now - DAY, now),
            "usual_24h": median(usual) if usual else None,
            "calls_last_hour": between(now - 3600, now),
            "usual_this_hour": median(hour) if hour else None,
            "from_24h": dict(Counter(whence(e) for e in calls if e["at"] > now - DAY)),
            "refused_24h": _refused(refused),
            "unknown_24h": [dict(s, tools=dict(s["tools"].most_common(8))) for s in
                            sorted(strangers.values(), key=lambda s: -s["requests"])[:10]],
            "new_callers_7d": [dict(c, first=_iso(c["first"])) for c in fresh[:12]],
        }


def _refused(entries: list) -> dict:
    by, why = Counter(), Counter()
    for e in entries:
        by[e["address"]] += e.get("n", 1)
        why[e.get("why") or "no key"] += e.get("n", 1)
    return {"count": sum(why.values()), "last": _iso(entries[-1]["at"]) if entries else None,
            "why": dict(why), "from": dict(by.most_common(5))}


def _day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))


def _iso(at) -> str | None:
    return None if at is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _name(text) -> str | None:
    """A method or a tool, only when it reads like one: the caller writes it."""
    if not isinstance(text, str) or not text:
        return None
    return text if NAME.fullmatch(text) else "?"


def _agent(entry: dict) -> str:
    """The user agent without its version, so an update is not a new caller."""
    return re.split(r"[/ (]", entry.get("user_agent") or "none", maxsplit=1)[0][:40] or "none"


# ------------------------------------------------------------------ the door

def opened(scope, key: str) -> None:
    """An app's gate says which key opened the door - its name, never itself."""
    seen = scope.get(SCOPE_KEY)
    if seen is not None:
        seen["key"] = key


def plain_door(path: str) -> str | None:
    """/mcp, and the key in a header."""
    return "header" if path.rstrip("/") == "/mcp" else None


def key_in_path_door(path: str) -> str | None:
    """/mcp or /<key>/mcp."""
    if re.fullmatch(r"/[^/]+/mcp/?", path):
        return "path"
    return plain_door(path)


class AccessRecord:
    """Outermost ASGI middleware. It changes nothing on the way in or out.

    `door(path)` says whether a path is an MCP door, and whether the path
    itself held a key. A request that reaches one and is never `opened` was
    refused, whatever its status: a door that answers 404 to a wrong key is
    refusing too.
    """

    def __init__(self, app, access: Access, door=plain_door) -> None:
        self.app, self.access, self.door = app, access, door

    async def __call__(self, scope, receive, send):
        kind = self.door(scope.get("path", "")) if scope["type"] == "http" else None
        if kind is None:
            return await self.app(scope, receive, send)
        headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope.get("headers") or []]
        seen: dict = {}
        scope = dict(scope, **{SCOPE_KEY: seen})
        body, size, whole, wrote = [], 0, False, False

        async def tap():
            nonlocal size, whole
            message = await receive()
            if message.get("type") == "http.request" and not whole:
                whole = not message.get("more_body")
                size += len(message.get("body") or b"")
                if size <= MAX_BODY:
                    body.append(message.get("body") or b"")
                else:
                    body.clear()
            return message

        def write(status):
            nonlocal wrote
            if wrote:
                return
            wrote = True
            method, tool = _rpc(b"".join(body)) if seen.get("key") else (None, None)
            via, address = where((scope.get("client") or [None])[0], headers)
            tried = (kind == "path" or any(k.lower() == "authorization" for k, _ in headers)
                     or re.search(rb"(?:^|&)token=.", scope.get("query_string") or b""))
            self.access.add(via=via, address=address, status=status, key=seen.get("key"),
                            why="wrong key" if tried else "no key", method=method, tool=tool,
                            user_agent=next((v for k, v in headers if k.lower() == "user-agent"), None))

        async def answer(message):
            if message.get("type") == "http.response.start":
                write(message.get("status"))
            await send(message)

        try:
            await self.app(scope, tap, answer)
        finally:
            write(500)                                  # it never answered


def _rpc(body: bytes) -> tuple:
    """(method, tool) - nothing else is read out of a body."""
    try:
        said = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, None
    if isinstance(said, list) and len(said) == 1:
        said = said[0]
    if not isinstance(said, dict):
        return None, None
    params = said.get("params")
    tool = params.get("name") if said.get("method") == "tools/call" and isinstance(params, dict) else None
    return said.get("method"), tool
