"""`peppermint doctor`: check every part a working setup needs, in the order data flows
(key -> sync -> history -> server -> public address -> phone), and say how to fix each
one that is broken. Exit code 1 if anything failed, so scripts can use it.

    peppermint doctor            all checks (makes a few network calls)
    peppermint doctor --offline  local checks only
"""

from __future__ import annotations

import datetime as dt
import json
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}
BASELINE_DAYS = 28   # readiness compares last night with your own norm: it needs weeks of data
KEY_WARN_DAYS = 14


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str | None = None


def http_get(url: str, timeout: float = 8) -> int:
    """Status code of a GET (0 when unreachable). Never raises."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "peppermint-doctor"}),
                                    timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001
        return 0


def _out(*cmd: str) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return r.stdout + r.stderr
    except Exception:  # noqa: BLE001
        return ""


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def mac_power() -> dict:
    """What decides whether this Mac stays reachable: sleep, restart after a power cut, and
    whether it can get past the login screen on its own afterwards."""
    pm = _out("pmset", "-g")
    num = lambda k: int(m.group(1)) if (m := re.search(rf"^\s*{k}\s+(\d+)", pm, re.M)) else None  # noqa: E731
    return {
        "sleep": num("sleep"),
        "autorestart": num("autorestart"),
        "laptop": "InternalBattery" in _out("pmset", "-g", "batt"),
        "filevault": "FileVault is On" in _out("fdesetup", "status"),
        "autologin": _ok("defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"),
    }


def power_checks(p: dict, watchdog: bool, brief_on: bool = False) -> list[Check]:
    out = []
    if p.get("laptop"):
        out.append(Check("Sleep", WARN, "this is a laptop: closing the lid puts it to sleep, and then Claude, sync "
                         "and the brief stop", "keep the lid open and on power, or use a Mac that stays on (Mac mini)"))
    elif p.get("sleep"):
        out.append(Check("Sleep", WARN, f"the Mac sleeps after {p['sleep']} min idle, and then Claude, sync and the brief stop",
                         "sudo pmset -a sleep 0 (or System Settings > Energy > Prevent automatic sleeping)"))
    elif p.get("sleep") == 0:
        out.append(Check("Sleep", OK, "never sleeps"))
    if p.get("laptop"):
        return out
    if p.get("autorestart") == 0:
        out.append(Check("Power cut", WARN, "after a power cut the Mac stays off until someone presses the button",
                         "sudo pmset -a autorestart 1"))
    elif p.get("filevault") and not p.get("autologin"):
        detail = "turns itself back on, then FileVault waits for your login, so Peppermint is down until you log in"
        if watchdog:
            out.append(Check("Power cut", OK, detail + "; the watchdog tells you"))
        elif brief_on:
            out.append(Check("Power cut", OK, detail + "; a missing morning brief is your sign"))
        else:
            out.append(Check("Power cut", WARN, detail + ", and nothing tells you",
                             "peppermint telegram setup (a missing morning brief then tells you)"))
    elif p.get("autorestart") == 1:
        out.append(Check("Power cut", OK, "turns itself back on and logs in, then the service starts"))
    return out


def run(app, online: bool = True, port: int = 8765, get=http_get, power=None) -> list[Check]:
    s = app.settings
    checks: list[Check] = []
    add = lambda *a, **k: checks.append(Check(*a, **k))  # noqa: E731
    cfg, sec = s.read_config(), s.read_secrets()

    # 1. Data folder: it holds the API key and health data, so owner-only.
    loose = [p.name or str(p) for p in (s.home, s.secrets_file) if p.exists() and stat.S_IMODE(p.stat().st_mode) & 0o077]
    if loose:
        add("Data folder", FAIL, f"{', '.join(loose)} can be read by other users of this machine",
            f"chmod 700 {s.home} && chmod 600 {s.secrets_file}")
    else:
        add("Data folder", OK, str(s.home))

    # 2. Timezone: "today" and bedtimes depend on it.
    if s.timezone:
        add("Timezone", OK, s.timezone)
    else:
        add("Timezone", WARN, "not set, so the server's clock decides what 'today' is", "peppermint init")

    # 3. Garmin key.
    key = sec.get("garmin_personal_api_key")
    if not key:
        add("Garmin key", FAIL, "no Garmin Personal API key saved", "peppermint garmin set-key")
    elif online:
        from .sync import garmin_client

        try:
            garmin_client(s, app.runner.transport)._exchange()
            add("Garmin key", OK, "Garmin accepts it")
        except Exception as e:  # noqa: BLE001
            add("Garmin key", FAIL, str(e), "peppermint garmin set-key")
    else:
        add("Garmin key", SKIP, "saved (not tested offline)")

    exp = cfg.get("garmin_key_expires")
    if key and not exp:
        add("Key expiry", WARN, "expiry date unknown, so no reminder before it stops working",
            "peppermint garmin set-key --expires YYYY-MM-DD")
    elif exp:
        left = (dt.date.fromisoformat(exp) - app.today()).days
        if left < 0:
            add("Key expiry", FAIL, f"expired on {exp}", "make a new key in Garmin Connect, then: peppermint garmin set-key")
        elif left <= KEY_WARN_DAYS:
            add("Key expiry", WARN, f"expires in {left} days ({exp})", "make a new key soon: peppermint garmin set-key")
        else:
            add("Key expiry", OK, f"{exp} ({left} days left; you get reminders from 14 days before)")

    # 4. Sync.
    f = app.service.freshness()
    if not f["last_sync"]:
        add("Sync", FAIL, "never synced", "peppermint sync")
    elif f["warning"]:
        add("Sync", WARN, f["warning"].removeprefix("Data may be out of date: "),
            f"see {s.home / 'logs' / 'server.log'}, then: peppermint sync")
    else:
        h = f["hours_since_sync"] or 0
        add("Sync", OK, f"last sync {int(h * 60)} min ago" if h < 1 else f"last sync {h:.1f} h ago")

    # 5. History: readiness needs a baseline.
    daily = [r for r in app.store.coverage() if r["table"] == "daily"]
    days = sum(r["rows"] for r in daily)
    first = min((r["first_date"] for r in daily if r["first_date"]), default=None)
    if days >= BASELINE_DAYS:
        add("History", OK, f"{days} days since {first}")
    else:
        add("History", WARN, f"{days} days; readiness needs about {BASELINE_DAYS} to learn your norm",
            "peppermint backfill --days 90 (or import-garmin-export <zip> for older years)")

    # 6. Remote access: password, service, public address.
    if not sec.get("password_hash"):
        add("Owner password", WARN, "not set; needed for Claude on the web or phone and for the dashboard",
            "peppermint set-password")
    else:
        add("Owner password", OK, "set")

    if sys.platform == "darwin":
        from . import launchd

        home = launchd.installed_home()
        if home is None:
            add("Service", WARN, "not installed, so nothing syncs unless you run peppermint yourself",
                "peppermint service install")
        elif home != s.home:
            add("Service", WARN, f"installed, but for another data folder ({home})",
                "peppermint service install --replace (one service per user: it then serves this folder)")
        else:
            code = get(f"http://127.0.0.1:{port}/healthz", 3)
            if code == 200:
                add("Service", OK, f"running on 127.0.0.1:{port}, starts at login")
            else:
                add("Service", FAIL, f"installed but not answering on port {port}",
                    f"see {s.home / 'logs' / 'server.log'}, then: peppermint service install")
        if home is not None:  # only matters for a machine that is meant to stay on
            from . import alerts, brief

            checks.extend(power_checks(mac_power() if power is None else power, bool(alerts.watchdog_url(s)),
                                       brief.enabled(s) and alerts.has_phone_channel(s)))

    url = (cfg.get("public_url") or s.public_url or "").rstrip("/")
    if not url:
        add("Public address", WARN, "not set; Claude on the web and phone cannot reach this server", "peppermint init")
    elif not online:
        add("Public address", SKIP, f"{url} (not tested offline)")
    else:
        h, meta = get(f"{url}/healthz"), get(f"{url}/.well-known/oauth-authorization-server")
        if h == 200 and meta == 200:
            add("Public address", OK, f"{url} answers, sign-in is on. Connector URL: {url}/mcp")
        elif h == 200:
            add("Public address", FAIL, f"{url} answers but sign-in is off, so Claude cannot connect",
                "peppermint service install (it starts the server with sign-in)")
        else:
            add("Public address", FAIL, f"{url} is not reachable from the internet",
                f"tailscale funnel --bg {port} (or start your tunnel)")

    # 7. Phone.
    from . import alerts, brief

    tok, chat = alerts.telegram_config(s)
    if tok and chat:
        if online:
            try:
                alerts.telegram_api(tok, "getMe")
                add("Phone", OK, "Telegram bot works" + ("; morning brief on" if brief.enabled(s) else "; morning brief off"))
            except Exception as e:  # noqa: BLE001 - never print the token
                add("Phone", FAIL, f"Telegram refused the bot ({type(e).__name__})", "peppermint telegram setup")
        else:
            add("Phone", SKIP, "Telegram set up (not tested offline)")
    elif alerts.has_phone_channel(s):
        add("Phone", OK, "webhook set (alert_url)")
    else:
        add("Phone", WARN, "no phone channel: no morning brief, and broken syncs only show on this Mac",
            "peppermint telegram setup")

    # 8. Watchdog (optional, shown only when set): the server cannot report its own death.
    w = alerts.watchdog_url(s)
    if w:
        if online and alerts.enabled():
            if alerts.heartbeat(s, w):
                add("Watchdog", OK, "pinged after every sync; it tells you when the pings stop")
            else:
                add("Watchdog", FAIL, "the ping URL does not answer", "peppermint watchdog")
        else:
            add("Watchdog", SKIP, "set (not tested offline)")
    return checks


def render(checks: list[Check]) -> str:
    w = max(len(c.name) for c in checks)
    lines = []
    for c in checks:
        lines.append(f" {MARK[c.status]} {c.name.ljust(w)}  {c.detail}")
        if c.fix and c.status in (WARN, FAIL):
            lines.append(f"   {' ' * w}  fix: {c.fix}")
    bad = sum(c.status == FAIL for c in checks)
    warn = sum(c.status == WARN for c in checks)
    lines.append("")
    lines.append("All good." if not bad and not warn else
                 f"{bad} problem(s), {warn} warning(s)." + (" Fix the problems first." if bad else ""))
    return "\n".join(lines)


def to_json(checks: list[Check]) -> str:
    return json.dumps([asdict(c) for c in checks], indent=1)
