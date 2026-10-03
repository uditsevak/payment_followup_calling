"""Aura Collections supervisor on the owner's Mac.

Installed once by install.sh and started at login by launchd (com.auracollections.app). It is
never updated automatically itself, so it can always roll a bad update back; re-running
install.sh refreshes it.

It runs the dashboard (app.py) from <home>/app/current and restarts it if it stops. Every
CHECK_EVERY seconds it asks the relay for the current version. A newer version is downloaded,
checked against its SHA-256, unpacked next to the running one, and switched to only when no
calls are queued or ringing. If the new version doesn't answer /health within START_TIMEOUT
seconds, or stops soon after, it switches back and never retries that version.

Standard library only (plus certifi, if present, for HTTPS certificates).
"""
from __future__ import annotations
import hashlib
import io
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get("AURA_HOME") or Path.home() / "Library" / "Application Support" / "Aura Collections")
APP_DIR = HOME / "app"
VERSIONS = APP_DIR / "versions"
CURRENT = APP_DIR / "current"
STATE = APP_DIR / "state.json"
LOGS = HOME / "logs"
PYTHON = HOME / "runtime" / "env" / "bin" / "python"

CHECK_EVERY = 15 * 60          # update check
BUSY_RETRY = 5 * 60            # calls running: try again this soon
START_TIMEOUT = 90             # a new version must answer /health within this
SETTLE = 10 * 60               # stopping within this long after an update counts as a failed update
MAX_LOG_BYTES = 5 * 1024 * 1024

try:
    import certifi
    _TLS = ssl.create_default_context(cafile=certifi.where())
except ImportError:                                       # pragma: no cover
    _TLS = ssl.create_default_context()


def log(msg: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / "launcher.log", "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def rotate(path: Path) -> None:
    if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
        path.replace(path.with_suffix(path.suffix + ".1"))


def settings() -> dict:
    """KEY=VALUE lines of <home>/.env."""
    out = {}
    env = HOME / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def port() -> int:
    return int(settings().get("PORT") or 8765)


# ------------------------------------------------------------------ versions
def load_state() -> dict:
    try:
        return {"current": None, "previous": None, "bad": [], **json.loads(STATE.read_text())}
    except (OSError, ValueError):
        return {"current": current_version(), "previous": None, "bad": []}


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE)


def current_version() -> str | None:
    return CURRENT.resolve().name if CURRENT.exists() else None


def unpack(data: bytes, sha: str) -> str:
    """Unpack a downloaded bundle into versions/<version>; returns the version."""
    version = sha[:16]
    dest, tmp = VERSIONS / version, VERSIONS / f".{version}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():                                 # never write outside the folder
            if name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"unsafe path in bundle: {name}")
        z.extractall(tmp)
    (tmp / "VERSION").write_text(version + "\n")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return version


def switch(version: str) -> None:
    """Point app/current at a version, atomically."""
    tmp = APP_DIR / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(Path("versions") / version, tmp)
    os.replace(tmp, CURRENT)


def requirements_changed(old: str | None, new: str) -> bool:
    def read(v):
        f = VERSIONS / v / "requirements.txt" if v else None
        return f.read_text() if f and f.exists() else None
    return read(old) != read(new)


def pip_install(version: str) -> bool:
    r = subprocess.run([str(PYTHON), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                        "-r", str(VERSIONS / version / "requirements.txt")],
                       capture_output=True, text=True, timeout=900)
    if r.returncode:
        log(f"pip install for {version} failed: {r.stderr.strip()[-500:]}")
    return r.returncode == 0


def prune(keep: set) -> None:
    for d in VERSIONS.iterdir():
        if d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------- relay
def fetch(path: str, timeout: int = 120) -> tuple[bytes, dict]:
    s = settings()
    req = urllib.request.Request(s["RELAY_URL"].rstrip("/") + path,
                                 headers={"Authorization": f"Bearer {s['RELAY_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=timeout, context=_TLS) as r:
        return r.read(), dict(r.headers)


def health(timeout: float = 3) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port()}/health", timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


# ----------------------------------------------------------------------- app
class App:
    """The dashboard process (app.py from app/current)."""

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.started = 0.0

    def start(self) -> None:
        LOGS.mkdir(parents=True, exist_ok=True)
        rotate(LOGS / "app.log")
        logfile = open(LOGS / "app.log", "a")
        env = {**os.environ, "AURA_DATA_DIR": str(HOME), "PORT": str(port())}
        self.proc = subprocess.Popen([str(PYTHON), "-B", str(CURRENT / "app.py")], cwd=str(CURRENT.resolve()),
                                     env=env, stdout=logfile, stderr=subprocess.STDOUT)
        logfile.close()
        self.started = time.monotonic()
        log(f"started version {current_version()} (pid {self.proc.pid})")

    def wait_healthy(self, timeout: float = START_TIMEOUT) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc and self.proc.poll() is not None:
                return False
            if (h := health()) and h.get("ok"):
                return True
            time.sleep(1)
        return False

    def running(self) -> bool:
        return bool(self.proc) and self.proc.poll() is None

    def stop(self) -> None:
        if self.running():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None


def roll_back(app: App, state: dict, reason: str) -> bool:
    """Back to the previous version; the failed one is never tried again."""
    bad, previous = state["current"], state.get("previous")
    if not previous or not (VERSIONS / previous).exists():
        log(f"{reason}; no previous version to go back to")
        return False
    log(f"{reason}; going back from {bad} to {previous}")
    app.stop()
    switch(previous)
    state.update(current=previous, previous=None, bad=sorted(set(state.get("bad", [])) | {bad}))
    save_state(state)
    app.start()
    return app.wait_healthy()


def maybe_update(app: App, state: dict) -> float:
    """Check the relay and update if there's a newer version. Returns seconds until the next check."""
    s = settings()
    if not (s.get("RELAY_URL") and s.get("RELAY_TOKEN")):
        return CHECK_EVERY
    try:
        info = json.loads(fetch("/v1/app/version", timeout=90)[0])
    except Exception as e:
        log(f"update check failed: {e}")
        return CHECK_EVERY
    version = info["version"]
    if version == state["current"] or version in state.get("bad", []):
        return CHECK_EVERY
    if (h := health()) is None or h.get("busy"):
        log(f"version {version} available; waiting until no calls are running")
        return BUSY_RETRY

    try:
        data, headers = fetch("/v1/app/bundle", timeout=300)
    except Exception as e:
        log(f"download of {version} failed: {e}")
        return BUSY_RETRY
    sha = hashlib.sha256(data).hexdigest()
    sent = {k.lower(): v for k, v in headers.items()}.get("x-bundle-sha256")
    if sha != info["sha256"] or sha != sent:
        log(f"download of {version} failed its checksum; discarded")
        return BUSY_RETRY
    old = state["current"]
    new = unpack(data, sha)
    if requirements_changed(old, new) and not pip_install(new):
        return CHECK_EVERY
    if (h := health()) is None or h.get("busy"):                  # a round may have started meanwhile
        return BUSY_RETRY

    log(f"updating {old} -> {new}")
    app.stop()
    switch(new)
    state.update(current=new, previous=old, updated=time.time())
    save_state(state)
    app.start()
    if app.wait_healthy():
        log(f"now running {new}")
        prune({new, old} - {None})
    else:
        roll_back(app, state, f"version {new} did not start")
    return CHECK_EVERY


# ---------------------------------------------------------------------- main
def main() -> int:
    if not CURRENT.exists():
        log("no app installed; run install.sh")
        return 1
    app = App()

    def stop(*_):
        log("stopping")
        app.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    rotate(LOGS / "launcher.log")
    state = load_state()
    state["current"] = current_version()
    save_state(state)
    log(f"launcher up; version {state['current']}")

    app.start()
    if not app.wait_healthy() and state.get("previous"):
        roll_back(app, state, f"version {state['current']} did not start")
    next_check = time.monotonic() + 60
    restarts = 0
    while True:
        time.sleep(5)
        if not app.running():
            recently_updated = time.time() - state.get("updated", 0) < SETTLE
            if recently_updated and state.get("previous") and roll_back(app, state, "app stopped right after an update"):
                continue
            restarts += 1
            delay = min(300, 5 * 2 ** min(restarts, 6))
            log(f"app stopped; restarting in {delay}s")
            time.sleep(delay)
            app.start()
            if app.wait_healthy():
                restarts = 0
            continue
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + maybe_update(app, state)


if __name__ == "__main__":
    sys.exit(main())
