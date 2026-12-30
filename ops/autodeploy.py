# -*- coding: utf-8 -*-
"""Put what is on main into the immich-mcp container, or put the old one back.

sdlcd runs this when main moves (`deploy_on_merge` in aisdlc.yml), in the
primary checkout, after fast-forwarding it to the merged commit:

    python ops/autodeploy.py --who sdlcd

The order is the design:

    the deploy lock -> clean tree -> fast-forward -> `suite` green on GitHub
    on this very commit -> tag the running image :previous -> build -> recreate ONLY the immich-mcp service -> answering
    as this commit -> verify -> done, or roll back to :previous and say so

**What it touches is read off the running container**, IMMICH_MCP_CONTAINER
(immich_mcp_live): its compose project, working directory, files, service,
image and main published port, from the labels compose put on it. The image is
built from this checkout's server/ with BUILD_SHA set, under the name that
service runs, and the service is recreated with `up -d --no-deps --no-build
<service>`: one container, never immich-server, its database or anything
else in a project. Nothing is ever taken `down`. Every `up` adds an override,
ops/compose-limits.yml, that holds the service to LIMITS (4 cores, 4 GB, no
swap) and gives it two folders of this machine to read and write (MOUNTS): Videos
and iCloud Photos, whatever the compose file it came from says. It also gives it
the addresses Tailscale leads to its two listeners (UPLOAD_ROUTES), for files sent
from other machines, and where the photos door of this machine answers, with its
key (door/photos_door.py, restarted on every deploy where it is installed). An
address and that key are secrets: they are in that override and in no output,
record or log. MCP_DUET_TOKEN reaches the container from the project's .env; the
override only names it.

**The suite ran on GitHub's hosted runner** (this repository is public, so
nobody's pull request runs on the PC). This reads the `suite` check on the
commit it is about to put up: green, or nothing is built. Still running or
not reported is exit 3, try again; red is exit 1.

**The machine's lock is sdlcd's**: it takes it before it runs this script,
so a build never runs beside another app's suite. This script's own lock
(ops/deploy_lock.py) keeps two immich-mcp deploys apart.

**The way back is tagged before the way forward is built**: the image the
container is running NOW, by id, becomes `<image>:previous`.

**There is no second try.** A red verify rolls back once, checks that the
old build answers as itself, and stops. "Live" and "verified" are never the
same word: a verify that could not run (exit 3) leaves the build up, says
`live, not verified`, and exits 3 so the next cycle verifies it.

THE LAST LINE IS ONE JSON OBJECT, which is what sdlcd reads; its merge
watcher turns it into the release and the four facts on `plan_issue`.

Exit codes: 0 live and verified (or already live and verified), 1 not
shipped, 3 a lock is held, the checks on GitHub have not finished, or the
build is live and its gate could not run - try again later.

Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import container as container_info  # noqa: E402
import deploy_lock  # noqa: E402
import github_checks  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTAINER = os.environ.get("IMMICH_MCP_CONTAINER", "immich_mcp_live")
# Two deploys at once would tag each other's way back: a live holder is exit 3.
DEPLOY_LOCK = Path(os.environ.get("IMMICH_MCP_DEPLOY_LOCK", str(REPO_ROOT / "ops" / "deploy.lock")))
CHECKS_DIR = ".rollback-checks"
# The box the container runs in. Without it a runaway transcription takes the
# whole WSL VM, which then swaps onto C:. Swap equal to memory: no swap at all,
# so a runaway is killed inside the container.
LIMITS = {"cpus": "4", "mem_limit": "4g", "memswap_limit": "4g"}
# The folders immich_upload_file and its siblings work in: {setting: (here, inside)}.
# One that is not on this machine is not mounted, and the deploy says so.
MOUNTS = {
    "FILE_ROOTS": (os.environ.get("IMMICH_MCP_VIDEOS", "").strip()
                   or "C:/Users/Tomer/Videos", "/videos"),
    "ICLOUD_DIR": (os.environ.get("IMMICH_MCP_ICLOUD", "").strip()
                   or "C:/Users/Tomer/Pictures/iCloud Photos/Photos", "/icloud"),
}
# Where the server reads the address of each listener, and which svc key has its port.
UPLOAD_ROUTES = {"UPLOAD_URL": "url", "UPLOAD_PRIVATE_URL": "private"}
# The photos door (door/photos_door.py) of this machine, as a container reaches it.
DOOR_HOME = Path(os.environ.get("PHOTOS_DOOR_HOME", "").strip() or Path.home() / ".immich-photos-door")
DOOR_URL = "http://host.docker.internal:3105"
DOOR_TASK = "ImmichPhotosDoor"
LIMITS_FILE = REPO_ROOT / "ops" / "compose-limits.yml"
# Claude Duet's key, which is in the compose project's .env and nowhere else.
DUET_SETTING = "MCP_DUET_TOKEN"
DUET_LINE = re.compile(r"[ \t]*(?:export[ \t]+)?%s[ \t]*=(.*)" % DUET_SETTING)

BUILD_TIMEOUT = 1800.0
VERIFY_TIMEOUT = 600.0
STEP_TIMEOUT = 300.0
READY_TIMEOUT = 120.0

BUSY = 3
KILLED = 124
BUSY_GATE, RED_GATE, GREEN_GATE = "busy", "red", "green"
_SHA = re.compile(r"[0-9a-f]{40}")
_SEMVER = re.compile(r"v(\d+)\.(\d+)\.(\d+)$")

OPENED = ("verify.py asked the running server with its token: tools/list, one album"
          " listing from the real library, its build sha, and a wrong token refused;"
          " no claude.ai connector, no phone")


def _said(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else value.decode("utf-8", "replace")


def _run(args, cwd=None, timeout=STEP_TIMEOUT, env=None) -> subprocess.CompletedProcess:
    merged = dict(os.environ)
    merged.update(env or {})
    try:
        return subprocess.run(args, cwd=str(cwd) if cwd else None, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env=merged)
    except subprocess.TimeoutExpired as late:
        # A step that ran out of time is an answer, not a crash: the record
        # and the last JSON line still have to be written.
        return subprocess.CompletedProcess(
            args, KILLED, _said(late.stdout),
            (_said(late.stderr) + "\nkilled after %d s" % timeout).strip())
    except OSError as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def _git(repo: Path, *args) -> str:
    out = _run(["git", "-C", str(repo), *args])
    return out.stdout.strip() if out.returncode == 0 else ""


# ------------------------------------------------------------- the container

class NoContainer(Exception):
    pass


def service_of(container: str = CONTAINER) -> dict:
    """Where the running immich-mcp came from, as compose labelled it."""
    out = _run(["docker", "inspect", container])
    if out.returncode != 0:
        raise NoContainer("docker does not know a container called %s" % container)
    try:
        info = json.loads(out.stdout)[0]
    except (ValueError, IndexError) as exc:
        raise NoContainer("docker's answer about %s did not parse: %s" % (container, exc))
    labels = (info.get("Config") or {}).get("Labels") or {}
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    files = [f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f]
    workdir = labels.get("com.docker.compose.project.working_dir", "")
    if not (project and service and files and workdir):
        raise NoContainer("%s was not started by docker compose: no project to recreate it in"
                          % container)
    image = (info.get("Config") or {}).get("Image") or ""
    port = container_info.main_port(info)
    if not port:
        raise NoContainer("%s does not publish its main port, so nothing can ask it what it runs" % container)
    return {"container": container, "project": project, "service": service, "files": files,
            "workdir": workdir, "image": image.rsplit(":", 1)[0] if ":" in image.split("/")[-1] else image,
            "image_id": info.get("Image") or "", "url": "http://127.0.0.1:%s" % port,
            "private": container_info.private_address(info),
            "door": container_info.env(info).get("PHOTOS_DOOR_TOKEN", ""),
            "duet": container_info.env(info).get(DUET_SETTING, "")}


def _tailscale(what: str) -> dict:
    for exe in ("tailscale", r"C:\Program Files\Tailscale\tailscale.exe"):
        out = _run([exe, what, "status", "--json"], timeout=30)
        if out.returncode == 0:
            try:
                said = json.loads(out.stdout or "{}")
            except ValueError:
                return {}
            return said if isinstance(said, dict) else {}
    return {}


def _port_of(address: str) -> int | None:
    try:
        return urllib.parse.urlsplit(address if "//" in address else "//" + address).port
    except ValueError:
        return None


def _routes(status: dict):
    """(address, public, what it leads to) of every https mount Tailscale serves."""
    for config in [status, *(status.get("Foreground") or {}).values()]:
        for host, web in (config.get("Web") or {}).items():
            name, _, port = host.rpartition(":")
            if not ((config.get("TCP") or {}).get(port) or {}).get("HTTPS"):
                continue
            public = bool((config.get("AllowFunnel") or {}).get(host))
            for mount, handler in (web.get("Handlers") or {}).items():
                yield ("https://%s%s%s" % (name, "" if port == "443" else ":" + port,
                                           mount.rstrip("/")), public, handler.get("Proxy") or "")


def upload_urls(svc: dict) -> dict:
    """{setting: address}: the mount that leads to each listener, with /upload after it.

    The private listener is never given a public route: that would be a mistake to
    fix, not an address to hand out. Of two routes to the main one, the public wins."""
    routes = [r for what in ("serve", "funnel") for r in _routes(_tailscale(what))]
    found = {}
    for setting, key in UPLOAD_ROUTES.items():
        port = _port_of(svc.get(key) or "")
        fits = []
        for address, public, proxy in routes:
            leads = urllib.parse.urlsplit(proxy)
            if (port and leads.hostname in ("127.0.0.1", "localhost") and _port_of(proxy) == port
                    and leads.path.rstrip("/") in ("", "/mcp")):
                fits.append((public, address + "/upload"))
        if key == "private" and any(public for public, _ in fits):
            continue
        if fits:
            found[setting] = max(fits, key=lambda f: f[0])[1]
    return found


def door_settings() -> dict:
    """Where the container finds the photos door of this machine, and its key; {} when
    door/photos_door.py was never installed here."""
    try:
        token = (DOOR_HOME / "token").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return {}
    return {"PHOTOS_DOOR_URL": DOOR_URL, "PHOTOS_DOOR_TOKEN": token} if token else {}


def restart_door() -> str:
    """Have the photos door run the code of this checkout. Never a reason to fail a deploy."""
    if not door_settings():
        return "not installed"
    _run(["schtasks", "/End", "/TN", DOOR_TASK], timeout=60)
    started = _run(["schtasks", "/Run", "/TN", DOOR_TASK], timeout=60)
    return "restarted" if started.returncode == 0 else "its task did not start"


def duet_key(text: str) -> str:
    """The value of MCP_DUET_TOKEN in the text of a .env, or ""."""
    values = [m.group(1).strip() for m in map(DUET_LINE.match, text.splitlines()) if m]
    value = values[-1] if values else ""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"" else value


def duet_waits(svc: dict) -> bool:
    """Whether the .env has a key for duet that the container was not given, or the reverse."""
    try:
        text = (Path(svc["workdir"]) / ".env").read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return False
    return duet_key(text) != svc.get("duet", "")


def mounts_here() -> dict:
    return {k: v for k, v in MOUNTS.items() if Path(v[0]).is_dir()}


def write_limits(service: str, path: Path | None = None, mounts: bool = True,
                 urls: dict | None = None) -> Path:
    """The compose override that boxes the service in: LIMITS, under its name,
    the folders of this machine it may change files in, and its upload addresses."""
    path = path or LIMITS_FILE
    lines = ["# Written by ops/autodeploy.py on every deploy; edit LIMITS there.",
             "services:", "  %s:" % json.dumps(service)]
    lines += ["    %s: %s" % (k, json.dumps(v)) for k, v in LIMITS.items()]
    def literal(value: str) -> str:
        return json.dumps(value.replace("$", "$$"))  # compose fills in a bare $

    here = mounts_here() if mounts else {}
    settings = {**{k: "%s=%s" % v for k, v in here.items()}, **(urls or {})}
    lines += ["    environment:"]
    lines += ["      %s: %s" % (k, literal(v)) for k, v in settings.items()]
    # Compose fills this one in from the .env, so the key is in no second file.
    lines += ['      %s: "${%s:-}"' % (DUET_SETTING, DUET_SETTING)]
    if here:
        lines += ["    volumes:"]
        for source, inside in here.values():
            lines += ["      - type: bind", "        source: %s" % literal(source),
                      "        target: %s" % json.dumps(inside)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def compose_up(svc: dict, mounts: bool = True) -> subprocess.CompletedProcess:
    """Recreate the one service from the image already tagged for it, under
    LIMITS. Compose records the override among the container's config files,
    so it is dropped from what the labels say and written afresh."""
    args = ["docker", "compose", "-p", svc["project"], "--project-directory", svc["workdir"]]
    # Windows paths in the labels, whatever this runs on: split on \ and / both
    files = [f for f in svc["files"] if PureWindowsPath(f).name != LIMITS_FILE.name]
    urls = svc["upload"] if "upload" in svc else upload_urls(svc)
    files.append(str(write_limits(svc["service"], mounts=mounts, urls={**urls, **door_settings()})))
    for f in files:
        args += ["-f", f]
    args += ["up", "-d", "--no-deps", "--no-build", "--force-recreate", svc["service"]]
    return _run(args, cwd=svc["workdir"], timeout=BUILD_TIMEOUT)


def build_image(repo: Path, svc: dict, sha: str) -> subprocess.CompletedProcess:
    return _run(["docker", "build", "--build-arg", "BUILD_SHA=" + sha,
                 "-t", svc["image"] + ":latest", str(repo / "server")],
                timeout=BUILD_TIMEOUT)


def live_build(svc: dict) -> dict:
    """What the server says it was built from; {} when it does not answer."""
    try:
        with urllib.request.urlopen(svc["url"] + "/healthz", timeout=5) as response:
            body = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    if not body.get("ok"):
        return {}
    return {"sha": str(body.get("build") or "").strip()}


def wait_for(svc: dict, sha: str, timeout: float | None = None) -> bool:
    """`up -d` returns before uvicorn listens; wait until THIS build answers.
    With no sha to wait for (a way back to a build that named none), anything
    answering is the answer."""
    deadline = time.time() + (READY_TIMEOUT if timeout is None else timeout)
    while time.time() < deadline:
        live = live_build(svc)
        if live and (not sha or live.get("sha") == sha):
            return True
        time.sleep(2)
    return False


# ------------------------------------------------------------------- verify

def verify(repo: Path, svc: dict, sha: str, checks: Path | None = None) -> dict:
    out = _run([sys.executable, str((checks or repo) / "ops" / "verify.py"), "--expect-sha", sha],
               cwd=checks or repo, timeout=VERIFY_TIMEOUT,
               env={"IMMICH_MCP_URL": svc["url"], "IMMICH_MCP_CONTAINER": svc["container"],
                    "IMMICH_MCP_ASK_PHOTOS": "0"})
    lines = (out.stdout or "").splitlines()
    passed = sum(1 for line in lines if line.startswith("ok "))
    failed = [line[len("FAIL"):].strip() for line in lines if line.startswith("FAIL ")]
    said = "%d/%d" % (passed, passed + len(failed))
    how, why = "", ""
    if out.returncode == BUSY:
        how, why = "did not run", github_checks.last_line(out.stdout)
    elif out.returncode == KILLED:
        how, why = "did not finish", "killed after %d s" % VERIFY_TIMEOUT
    elif out.returncode != 0 and not failed:
        failed = [github_checks.last_line(out.stderr) or "verify.py exited %d" % out.returncode]
    if how:
        said = "%s: %s" % (how, why)
    return {"ok": out.returncode == 0, "busy": bool(how), "how": how, "why": why,
            "passed": passed, "failed": failed, "said": said}


def checks_of(repo: Path, sha: str) -> Path | None:
    """verify.py as `sha` has it, with the server source its tool list is
    read from, in a folder of its own - or None when that commit has none."""
    folder = repo / CHECKS_DIR / sha[:12]
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    tar = folder / "checks.tar"
    made = _run(["git", "-C", str(repo), "archive", "--format=tar", "-o", str(tar), sha,
                 "ops", "server/immich_mcp.py"])
    try:
        if made.returncode != 0:
            raise OSError((made.stderr or "git archive failed").strip()[:200])
        with tarfile.open(tar) as archive:
            archive.extractall(folder, filter="data")
        tar.unlink()
    except (OSError, tarfile.TarError):
        shutil.rmtree(folder, ignore_errors=True)
        return None
    return folder if (folder / "ops" / "verify.py").exists() else None


def not_verified(sha: str, checked: dict) -> dict:
    how = checked.get("how") or "did not run"
    return {"shipped": True, "live": sha, "verified": False, "gate": BUSY_GATE,
            "verify": checked["said"],
            "summary": "live, not verified: the gate %s (%s)"
                       % (how, checked.get("why") or checked["said"]),
            "opened": "nothing opened it: the gate %s" % how}


# ------------------------------------------------------------------- record

def version_for(repo: Path, sha: str) -> str:
    """The tag already on `sha`, else the next patch after the highest tag,
    else v0.1.0. sdlcd makes the release, and with it the tag."""
    _git(repo, "fetch", "--quiet", "--tags", "origin")
    on = [t for t in _git(repo, "tag", "--points-at", sha).splitlines() if _SEMVER.match(t)]
    if on:
        return sorted(on, key=lambda t: tuple(int(x) for x in _SEMVER.match(t).groups()))[-1]
    tags = [tuple(int(x) for x in m.groups())
            for m in (_SEMVER.match(t) for t in _git(repo, "tag", "-l", "v*").splitlines()) if m]
    if not tags:
        return "v0.1.0"
    major, minor, patch = max(tags)
    return "v%d.%d.%d" % (major, minor, patch + 1)


def version_of(repo: Path, sha: str) -> str:
    on = [t for t in _git(repo, "tag", "--points-at", sha).splitlines() if _SEMVER.match(t)] \
        if _SHA.fullmatch(sha or "") else []
    return on[-1] if on else ""


def the_diff(repo: Path, base: str, sha: str) -> str:
    if not base:
        return "no previous build to compare with"
    stat = _git(repo, "diff", "--stat", base + ".." + sha)
    tail = stat.splitlines()[-1].strip() if stat else "no file changes"
    return "%s..%s · %s" % (base[:7], sha[:7], tail)


def write_record(repo: Path, out: dict) -> None:
    path = repo / "ops" / "deployed.json"
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rec = {}
    rec["deploy"] = dict(out, at=datetime.now(timezone.utc).astimezone()
                         .isoformat(timespec="seconds"))
    try:
        path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def last_deploy(repo: Path) -> dict:
    try:
        rec = json.loads((repo / "ops" / "deployed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec.get("deploy") or {}


def waits_to_be_verified(repo: Path, sha: str) -> bool:
    said = last_deploy(repo)
    return said.get("live") == sha and said.get("verified") is False


# ---------------------------------------------------------------- the deploy

def deploy(repo: Path, who: str, log=print) -> tuple[int, dict]:
    token = deploy_lock.try_take(DEPLOY_LOCK, "immich-mcp's deploy, %s" % who)
    if not token:
        return BUSY, {"shipped": False, "summary": "the deploy lock is held",
                      "detail": deploy_lock.describe(deploy_lock.holder(DEPLOY_LOCK))[:300]}
    try:
        code, out = _holding_the_lock(repo, log)
    finally:
        deploy_lock.release(DEPLOY_LOCK, token)
    if code != BUSY or out.get("shipped"):
        write_record(repo, out)
    return code, out


def _holding_the_lock(repo: Path, log) -> tuple[int, dict]:
    out: dict = {"shipped": False}
    dirty = [l for l in _run(["git", "-C", str(repo), "status", "--porcelain",
                              "--untracked-files=no"]).stdout.splitlines() if l.strip()]
    if dirty:
        out["summary"] = "the checkout has uncommitted changes: " + "; ".join(dirty[:5])
        return 1, out
    try:
        svc = service_of()
    except NoContainer as exc:
        out["summary"] = "nothing to deploy into: %s" % exc
        return 1, out

    before = live_build(svc)
    _git(repo, "fetch", "--quiet", "origin")
    if _run(["git", "-C", str(repo), "merge", "--ff-only", "origin/main"]).returncode:
        out["summary"] = "main and the deploy checkout have diverged"
        return 1, out
    sha = _git(repo, "rev-parse", "HEAD")
    base = before.get("sha", "") if _SHA.fullmatch(before.get("sha", "")) else ""
    out["sha"] = sha
    out["previous"] = {"sha": before.get("sha", ""), "version": version_of(repo, base)}
    if before.get("sha") == sha:
        return _already_live(repo, svc, sha, out)

    verdict, said = github_checks.for_commit(sha)
    out["suite"] = said
    if verdict == github_checks.WAITING:
        out["summary"] = "the checks on GitHub are not green yet: " + said
        return BUSY, out
    if verdict == github_checks.RED:
        out["summary"] = "the checks on GitHub are red, so nothing was built: " + said
        return 1, out

    out["version"] = version_for(repo, sha)
    out["diff"] = the_diff(repo, base, sha)
    return _with_the_build(repo, svc, sha, before, out, log)


def _already_live(repo: Path, svc: dict, sha: str, out: dict) -> tuple[int, dict]:
    door = door_settings()
    new_door = bool(door) and door["PHOTOS_DOOR_TOKEN"] != svc["door"]
    if new_door or duet_waits(svc):
        # A key that is newer than this container: the same image, given it.
        if new_door:
            out["photos_door"] = restart_door()
        up = compose_up(svc)
        if up.returncode != 0 or not wait_for(svc, sha):
            out.update(summary="the container did not come back with its new key",
                       detail=(up.stderr or "").strip()[-600:], gate=RED_GATE)
            return 1, out
    elif not waits_to_be_verified(repo, sha):
        out.update(shipped=True, summary="already live", live=sha)
        return 0, out
    checked = verify(repo, svc, sha)
    out["verify"] = checked["said"]
    if checked["busy"]:
        out.update(not_verified(sha, checked))
        return BUSY, out
    if not checked["ok"]:
        out.update(shipped=True, live=sha, verified=False, gate=RED_GATE,
                   summary="live and the gate is red", failed=checked["failed"])
        return 1, out
    out.update(shipped=True, summary="live and verified", live=sha, verified=True,
               gate=GREEN_GATE, version=version_for(repo, sha), opened=OPENED)
    return 0, out


def _with_the_build(repo: Path, svc: dict, sha: str, before: dict, out: dict,
                    log) -> tuple[int, dict]:
    previous = svc["image"] + ":previous"
    if _run(["docker", "tag", svc["image_id"] or svc["image"], previous]).returncode != 0:
        out["summary"] = "the running image could not be tagged %s, so there is no way back" % previous
        return 1, out

    log("building %s as %s" % (sha[:7], out.get("version")))
    built = build_image(repo, svc, sha)
    if built.returncode != 0:
        _run(["docker", "tag", previous, svc["image"] + ":latest"])
        out["summary"] = "the image did not build"
        out["detail"] = (built.stderr or "").strip()[-600:]
        return 1, out

    here = mounts_here()
    out["folders"] = {source: "mounted" if k in here else "not a folder here, so not mounted"
                      for k, (source, _) in MOUNTS.items()}
    log("folders: %s" % json.dumps(out["folders"], ensure_ascii=False))
    svc = dict(svc, upload=upload_urls(svc))
    # Never the address itself: the main one's path is a secret.
    out["upload"] = {setting: "found" if setting in svc["upload"]
                     else "no Tailscale route to this listener, so it takes no upload from outside"
                     for setting in UPLOAD_ROUTES}
    log("upload addresses: %s" % json.dumps(out["upload"]))
    out["photos_door"] = restart_door()
    log("photos door: %s" % out["photos_door"])
    up = compose_up(svc)
    if up.returncode != 0 or not wait_for(svc, sha):
        out["summary"] = ("the new container did not start" if up.returncode
                          else "the new build never answered as %s" % sha[:7])
        out["detail"] = (up.stderr or "").strip()[-600:]
        out["gate"] = RED_GATE
        return 1, _roll_back(repo, svc, before, out, log)

    checked = verify(repo, svc, sha)
    out["verify"] = checked["said"]
    if checked["busy"]:
        out.update(not_verified(sha, checked))
        return BUSY, out
    if not checked["ok"]:
        out.update(summary="verify failed", failed=checked["failed"], gate=RED_GATE)
        return 1, _roll_back(repo, svc, before, out, log)

    out.update(shipped=True, summary="live and verified", live=sha, verified=True,
               gate=GREEN_GATE, opened=OPENED)
    return 0, out


def _roll_back(repo: Path, svc: dict, before: dict, out: dict, log) -> dict:
    """The image that was running, back under its name, and asked whether it
    answers as itself - with ITS checks, when that commit has any."""
    log("rolling back")
    sha = before.get("sha", "")
    real = sha if _SHA.fullmatch(sha) else ""
    restored = _run(["docker", "tag", svc["image"] + ":previous",
                     svc["image"] + ":latest"]).returncode == 0
    # A mount itself may be what stopped the new container: the old one comes back without.
    back = restored and (compose_up(svc).returncode == 0
                         or compose_up(svc, mounts=False).returncode == 0)
    answering = back and wait_for(svc, real)
    own = checks_of(repo, real) if answering and real else None
    try:
        if not answering:
            checked = {"ok": False, "said": "not run: the old build is not answering"}
        elif not own:
            checked = {"ok": True, "said": "answering; its commit (%s) has no verify.py to ask"
                                           % (sha[:12] or "none named")}
        else:
            checked = verify(repo, svc, real, checks=own)
    finally:
        if own:
            shutil.rmtree(own, ignore_errors=True)
    out["live"] = live_build(svc).get("sha", "")
    out["rolled_back_to"] = {"sha": sha, "ok": checked["ok"], "verify": checked["said"]}
    return out


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT,
                        help="the primary checkout")
    parser.add_argument("--who", default="by hand")
    # sdlcd's older ship() path passes this; the suite is never skipped here.
    parser.add_argument("--skip-suite", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    code, out = deploy(args.repo, args.who, log=lambda s: print(s, flush=True))
    print(json.dumps(out, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
