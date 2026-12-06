# -*- coding: utf-8 -*-
"""Is the `suite` check green on this commit, as GitHub has it?

A question that went unanswered (no gh, a failed call, a reply that does not
parse) is WAITING, never green. Stdlib only.
"""
from __future__ import annotations

import json
import shutil
import subprocess

REPO_SLUG = "tomereli/immich-mcp"
REQUIRED = ("suite",)          # the job in .github/workflows/tests.yml
TIMEOUT = 120.0
GREEN, WAITING, RED = "green", "waiting", "red"


def last_line(text: str) -> str:
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return lines[-1].strip() if lines else ""


def gh() -> str:
    for path in (r"C:\Program Files\GitHub CLI\gh.exe", "gh"):
        if shutil.which(path):
            return path
    return ""


def judge(runs: list[dict], sha: str) -> tuple[str, str]:
    """The newest run of each required check decides; only success is green."""
    newest: dict[str, dict] = {}
    for run in runs:
        name = run.get("name")
        if name in REQUIRED and (run.get("id") or 0) >= (newest.get(name, {}).get("id") or 0):
            newest[name] = run
    red, waiting = [], []
    for name in REQUIRED:
        run = newest.get(name)
        if run is None:
            waiting.append("%s has not reported" % name)
        elif run.get("status") != "completed":
            waiting.append("%s is %s" % (name, run.get("status") or "queued"))
        elif run.get("conclusion") != "success":
            red.append(("%s %s %s" % (name, run.get("conclusion"), run.get("html_url") or "")).strip())
    if red:
        return RED, "; ".join(red)
    if waiting:
        return WAITING, "%s on %s" % ("; ".join(waiting), sha[:7])
    return GREEN, "suite green on GitHub: %s" % (newest[REQUIRED[0]].get("html_url") or sha[:7])


def for_commit(sha: str) -> tuple[str, str]:
    if not sha:
        return WAITING, "no commit to ask about"
    found = gh()
    if not found:
        return WAITING, "gh is not on this machine"
    try:
        out = subprocess.run([found, "api", "repos/%s/commits/%s/check-runs?per_page=100" % (REPO_SLUG, sha)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return WAITING, "GitHub did not answer: %s" % exc
    if out.returncode != 0:
        return WAITING, "GitHub did not say: %s" % (last_line(out.stderr) or "gh exited %d" % out.returncode)
    try:
        runs = json.loads(out.stdout or "{}").get("check_runs") or []
    except (ValueError, AttributeError):
        return WAITING, "GitHub's answer did not read as JSON"
    return judge(runs, sha)
