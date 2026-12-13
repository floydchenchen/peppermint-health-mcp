"""Run peppermint as an always-on macOS service (a per-user launchd agent).

    peppermint service install --public-url https://<host>   # start now and at every login
    peppermint service status
    peppermint service uninstall

The agent runs `serve --transport http` from this project's Python, restarts it if it
exits, and logs to <PEPPERMINT_HOME>/logs/server.log. It syncs on its own every
PEPPERMINT_SYNC_MINUTES, whether or not any Claude app is open.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .config import Settings

LABEL = "com.peppermint.health"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _domain() -> str:
    return f"gui/{os.getuid()}"


def build_plist(s: Settings, port: int) -> dict:
    logs = s.home / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "peppermint.cli", "serve", "--transport", "http",
                             "--host", "127.0.0.1", "--port", str(port)],
        "EnvironmentVariables": {"PEPPERMINT_HOME": str(s.home), "PYTHONUNBUFFERED": "1"},
        "WorkingDirectory": str(s.home),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(logs / "server.log"),
        "StandardErrorPath": str(logs / "server.log"),
    }


def installed_home() -> Path | None:
    """The data folder the installed service serves, or None if no service is installed."""
    try:
        with open(plist_path(), "rb") as f:
            env = plistlib.load(f).get("EnvironmentVariables") or {}
        return Path(env["PEPPERMINT_HOME"]).expanduser()
    except (OSError, KeyError, plistlib.InvalidFileException):
        return None


def _same_home(s: Settings) -> bool:
    home = installed_home()
    return home is not None and home.resolve() == s.home.resolve()


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def install(s: Settings, port: int, public_url: str | None, replace_other: bool = False) -> str:
    if sys.platform != "darwin":
        raise SystemExit("`peppermint service` is for macOS (launchd). On Linux, run `peppermint serve "
                         "--transport http` under systemd or your platform's process manager.")
    other = installed_home()
    if other is not None and not _same_home(s) and not replace_other:
        raise SystemExit(f"A service for another data folder ({other}) is already installed; there is one per "
                         "user. Run `peppermint service uninstall` first if you mean to replace it.")
    if public_url:
        s.update_config(public_url=public_url.rstrip("/"))
    url = public_url or s.read_config().get("public_url") or s.public_url
    if not url:
        raise SystemExit("Give the HTTPS address Claude will use: --public-url https://<host> "
                         "(for example your Tailscale Funnel name).")
    if not s.read_secrets().get("password_hash"):
        raise SystemExit("No owner password yet. Run first: peppermint set-password")
    if not s.read_secrets().get("garmin_personal_api_key"):
        print("Note: no Garmin key saved, so the service will serve stored data but not sync. "
              "Run: peppermint garmin set-key")
    (s.home / "logs").mkdir(parents=True, exist_ok=True)
    p = plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    _launchctl("bootout", f"{_domain()}/{LABEL}")  # replace a previous install; fine if none
    with open(p, "wb") as f:
        plistlib.dump(build_plist(s, port), f)
    for attempt in range(5):  # launchd may still be tearing down the old instance
        r = _launchctl("bootstrap", _domain(), str(p))
        if r.returncode == 0:
            break
        time.sleep(1 + attempt)
    if r.returncode != 0:
        raise SystemExit(f"launchctl bootstrap failed: {r.stderr.strip() or r.stdout.strip()}")
    return (f"Installed {p}\nRunning on http://127.0.0.1:{port} (public: {url}/mcp). "
            f"Logs: {s.home / 'logs' / 'server.log'}\nCheck with: peppermint service status")


def restart_if_installed(s: Settings) -> str | None:
    """Restart the running service so it picks up a new password or config. Only the
    service that serves this data folder: a test folder must not restart the real one."""
    if sys.platform != "darwin" or not _same_home(s):
        return None
    r = _launchctl("kickstart", "-k", f"{_domain()}/{LABEL}")
    return "Restarted the running service." if r.returncode == 0 else \
        f"Could not restart the service ({r.stderr.strip()}); run: peppermint service install"


def uninstall() -> str:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    p = plist_path()
    if p.exists():
        p.unlink()
        return f"Stopped and removed {p}"
    return "Not installed."


def status(s: Settings, port: int) -> dict:
    r = _launchctl("print", f"{_domain()}/{LABEL}")
    out: dict = {"installed": plist_path().exists(), "loaded": r.returncode == 0}
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith(("state =", "pid =", "last exit code =", "runs =")):
            k, _, v = line.partition(" = ")
            out[k.replace(" ", "_")] = v
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as h:
            out["healthz"] = json.loads(h.read())
    except OSError as e:
        out["healthz"] = f"unreachable ({e})"
    out["public_url"] = s.read_config().get("public_url") or s.public_url
    out["last_sync"] = None
    try:
        from .store import Store

        st = Store(s.db_path)
        out["last_sync"] = st.get_state("garmin", "last_sync")
        out["last_error"] = st.get_state("garmin", "last_error")
    except Exception:  # noqa: BLE001 - status must never crash
        pass
    return out
