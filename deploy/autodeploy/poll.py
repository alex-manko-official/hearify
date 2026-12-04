#!/usr/bin/env python3
"""Trigger a Coolify deployment when main moves.

Runs from a systemd timer every minute. Coolify itself cannot poll a repository
and the laptop has no public URL for a GitHub webhook, so something has to
notice the push. That is this script.

Design rules, each one learned the hard way:

* **Bounded retries.** An earlier version of this watcher updated its state only
  after a *successful* deploy. When one commit failed to build, it retried every
  minute for two hours — 20+ failed deployments. State is recorded right after
  queueing now, and at most ``MAX_ATTEMPTS`` tries are allowed per commit.
* **Idempotent.** Running the timer by hand never queues a duplicate deploy.
* **One deploy at a time.** If Coolify is already building, exit and let the
  next tick decide.
* **Reports the outcome.** The script waits for the build, so ``journalctl``
  tells whether the push actually shipped instead of only saying "queued".
* **No secrets on the command line.** The API token comes from a mode-600 file.
* **Reads the commit over git, not the REST API.** At one run a minute the
  anonymous GitHub API limit (60/hour) is hit exactly, and the watcher went
  silent for the rest of the hour. ``git ls-remote`` has no such quota.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = "alex-manko-official/hearify"
BRANCH = "main"
APP_UUID = "aewz9kx7ubtjpolwqeffzqaz"

STATE_DIR = Path("/opt/hearify-autodeploy")
STATE_FILE = STATE_DIR / "state.json"
TOKEN_FILE = STATE_DIR / "token"
COOLIFY_IP_FILE = STATE_DIR / "coolify-ip"
DEFAULT_COOLIFY_URL = "http://172.18.0.2:8080"

GIT_URL = f"https://github.com/{REPO}.git"
TIMEOUT = 20
# git pays for a TCP+TLS handshake and a ref advertisement, and this box reaches
# GitHub through a flaky path: a 20 s budget timed out twice in one evening while
# a hand-run ls-remote took 0.5 s. A missed tick costs a minute, so be patient.
GIT_TIMEOUT = 45
GIT_ATTEMPTS = 2
MAX_ATTEMPTS = 3
# A railpack build of this app takes about 55 s; give it a little more.
BUILD_WAIT_SECONDS = 110
POLL_EVERY = 5

OK = "ok"
FAILED = "failed"


def log(msg: str) -> None:
    print(msg, flush=True)


def token() -> str:
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def coolify_url() -> str:
    try:
        ip = COOLIFY_IP_FILE.read_text(encoding="utf-8").strip()
        if ip:
            return f"http://{ip}:8080"
    except OSError:
        pass
    return DEFAULT_COOLIFY_URL


def api(path: str, *, data: dict | None = None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f"{coolify_url()}/api/v1{path}", data=body)
    req.add_header("Authorization", f"Bearer {token()}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read().decode() or "{}"
        return resp.status, json.loads(raw) if raw.strip() else {}


def remote_sha() -> str:
    """SHA of the branch tip, read over the git protocol.

    Not the REST API: the timer runs once a minute, which is 60 calls an hour —
    exactly GitHub's anonymous limit, so the watcher rate-limited itself into
    silence after the first hour. ``git ls-remote`` is the same transport the
    push used, needs no token and has no such quota.

    Retried once: a single TLS handshake to GitHub from this box does fail now
    and then, and the next timer tick is a full minute away.
    """
    last: Exception | None = None
    for attempt in range(1, GIT_ATTEMPTS + 1):
        try:
            proc = subprocess.run(
                ["git", "ls-remote", GIT_URL, f"refs/heads/{BRANCH}"],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            last = RuntimeError(f"git ls-remote timed out after {GIT_TIMEOUT}s")
            log(f"ls-remote attempt {attempt}/{GIT_ATTEMPTS}: {last}")
            continue
        if proc.returncode != 0:
            last = RuntimeError(proc.stderr.strip() or f"git ls-remote exited {proc.returncode}")
            log(f"ls-remote attempt {attempt}/{GIT_ATTEMPTS}: {last}")
            continue
        line = proc.stdout.strip()
        if not line:
            raise RuntimeError(f"branch {BRANCH} not found on remote")
        return line.split()[0]

    assert last is not None
    raise last


def read_state() -> dict:
    """Return {sha, attempts, status}. Tolerates the old bare-sha file format."""
    try:
        raw = STATE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return {"sha": raw, "attempts": 1, "status": OK}


def write_state(sha: str, attempts: int, status: str) -> None:
    STATE_FILE.write_text(
        json.dumps({"sha": sha, "attempts": attempts, "status": status}) + "\n",
        encoding="utf-8",
    )


def already_building() -> bool:
    """Coolify's /deployments lists only the caller's team's active deployments."""
    try:
        _, body = api("/deployments")
    except Exception as exc:
        log(f"could not check running deployments ({exc}); assuming none")
        return False
    if not isinstance(body, list):
        return False
    return any(d.get("status") in ("queued", "in_progress") for d in body)


def queue_deploy() -> str | None:
    status, body = api("/deploy", data={"uuid": APP_UUID})
    if status >= 300:
        log(f"deploy request returned {status}: {body}")
        return None
    for item in body.get("deployments", []):
        if item.get("deployment_uuid"):
            return item["deployment_uuid"]
        log(f"coolify answered: {item.get('message')}")
    return None


def wait_for(uuid: str) -> str:
    """Poll until the deployment settles. Returns finished/failed/unknown."""
    deadline = time.monotonic() + BUILD_WAIT_SECONDS
    last = "queued"
    while time.monotonic() < deadline:
        time.sleep(POLL_EVERY)
        try:
            _, dep = api(f"/deployments/{uuid}")
        except Exception as exc:
            log(f"could not read deployment status ({exc})")
            continue
        last = str(dep.get("status", last))
        if last in ("finished", "failed", "cancelled-by-user"):
            return last
    return last


def main() -> int:
    try:
        remote = remote_sha()
    except Exception as exc:
        log(f"cannot read github: {exc}")
        return 1

    state = read_state()
    same = state.get("sha") == remote
    attempts = int(state.get("attempts", 0)) if same else 0
    status = state.get("status") if same else None

    if same and status == OK:
        return 0  # already deployed
    if same and status == FAILED and attempts >= MAX_ATTEMPTS:
        log(f"{remote[:7]} failed {attempts} times; giving up. Push a fix or deploy it by hand.")
        return 1

    if already_building():
        log(f"new commit {remote[:7]}, but a deployment is already running; waiting")
        return 0

    uuid = queue_deploy()
    if uuid is None:
        log(f"could not queue a deployment for {remote[:7]}")
        return 1

    attempts += 1
    # Record the attempt immediately: a crash between queueing and finishing must
    # not cause an immediate duplicate on the next tick.
    write_state(remote, attempts, "queued")
    log(f"queued {uuid} for {remote[:7]} (attempt {attempts}/{MAX_ATTEMPTS})")

    outcome = wait_for(uuid)
    if outcome == "finished":
        write_state(remote, attempts, OK)
        log(f"{uuid} -> finished; {remote[:7]} is deployed")
        return 0

    write_state(remote, attempts, FAILED)
    log(f"{uuid} -> {outcome}; will retry on next tick ({attempts}/{MAX_ATTEMPTS})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
