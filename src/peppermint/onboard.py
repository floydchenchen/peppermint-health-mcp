"""`peppermint init`: one guided setup for a new owner, from an empty machine to Claude
reading your Garmin data on your phone. Every step checks what is already done and
skips it, so running init again is safe and is also how you fix a half-finished setup.

Steps: timezone -> Garmin key -> history -> owner password -> public address ->
always-on service -> phone (Telegram) -> doctor.
"""

from __future__ import annotations

import datetime as dt
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import alerts, doctor
from .config import Settings

IS_MAC = sys.platform == "darwin"
PORT = 8765
SECS_PER_BACKFILL_DAY = 3 * 0.6 + 0.5   # ~3 polite requests per day plus Garmin's response time


class IO:
    """Terminal prompts. Tests swap in scripted answers."""

    def say(self, msg: str = "") -> None:
        print(msg)

    def ask(self, prompt: str, default: str = "") -> str:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
        return v or default

    def yes(self, prompt: str, default: bool = True) -> bool:
        v = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        return default if not v else v.startswith("y")

    def secret(self, prompt: str) -> str:
        return getpass.getpass(prompt)


# ---------------------------------------------------------------- shared steps (also used by the CLI)

def detect_timezone() -> str | None:
    if os.environ.get("TZ") and "/" in os.environ["TZ"]:
        return os.environ["TZ"]
    try:
        target = os.path.realpath("/etc/localtime")
        return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else None
    except OSError:
        return None


def save_garmin_key(s: Settings, key: str, expires: str | None = None, transport=None) -> None:
    """Test the key against Garmin, then store it. Raises GarminPersonalError if Garmin says no."""
    from .sources.garmin_personal import GarminPersonalClient

    c = GarminPersonalClient(key, is_cn=s.garmin_is_cn, transport=transport)
    c._exchange()
    s.update_secrets(garmin_personal_api_key=key.strip(), garmin_token={"token": c._token, "exp": c._exp})
    if expires:
        s.update_config(garmin_key_expires=dt.date.fromisoformat(expires).isoformat())


KEY_HOWTO = (
    "  Make a key in Garmin Connect (web or phone app): Profile & Account > Settings >\n"
    "  Personal API Key. Pick the longest expiry (1 year), then copy the key: Garmin shows it only once."
)


def parse_expiry(text: str, today: dt.date) -> dt.date | None:
    """The key's expiry from what Garmin showed: a date (YYYY-MM-DD), a number of days
    (30, 90, 180, 365) or '1y'. Empty means unknown. Raises ValueError for anything else."""
    t = (text or "").strip().lower()
    if not t:
        return None
    if t in {"1y", "1 year", "year"}:
        t = "365"
    if t.isdigit() and int(t) <= 3660:
        return today + dt.timedelta(days=int(t))
    return dt.date.fromisoformat(t)


def watchdog_setup(s: Settings, io: IO) -> bool:
    io.say("  A free outside check tells you when this machine stops answering (power cut, no network,")
    io.say("  asleep): the one problem Peppermint cannot report itself. At healthchecks.io, add a check")
    io.say("  with period 30 minutes and grace 1 hour, connect your email or Telegram under Integrations,")
    io.say("  and copy its ping URL (https://hc-ping.com/...). Any service that takes a GET ping works.")
    for _ in range(3):
        url = io.ask("  Ping URL (Enter to skip)", "").strip()
        if not url:
            return False
        if not url.startswith("https://"):
            io.say("  It must start with https://.")
            continue
        if alerts.heartbeat(s, url):
            s.update_config(watchdog_url=url)
            io.say("  ✓ the watchdog got a ping. Peppermint pings it after every sync (every 30 min).")
            return True
        io.say("  ✗ that URL did not answer. Check it and try again.")
    return False


def set_password(s: Settings, io: IO) -> bool:
    from .auth import hash_password

    for _ in range(3):
        pw = io.secret("New owner password (hidden, 10+ characters): ")
        if len(pw) < 10:
            io.say("  Too short: this password guards your health data on the internet.")
            continue
        if io.secret("Repeat: ") != pw:
            io.say("  The two don't match. Again.")
            continue
        s.update_secrets(password_hash=hash_password(pw))
        _restart(s, io)  # the server reads the password at start
        return True
    return False


def telegram_setup(s: Settings, io: IO, wait_s: int = 120) -> bool:
    api = alerts.telegram_api
    io.say("  1. In Telegram, open @BotFather, send /newbot and follow the steps.")
    io.say("  2. BotFather gives you a token like 123456:ABC... Paste it below (it stays hidden).")
    token = (os.environ.get("PEPPERMINT_TELEGRAM_TOKEN") or io.secret("  Bot token: ")).strip()
    try:
        bot = api(token, "getMe")
    except Exception:  # noqa: BLE001 - never echo the token or a URL that holds it
        io.say("  Telegram did not accept that token. Copy it again from BotFather and retry.")
        return False
    name = bot.get("username")
    io.say(f"  3. Open https://t.me/{name} in Telegram and tap Start. Waiting up to {wait_s // 60} minutes...")
    chat, deadline, offset = None, time.time() + wait_s, None
    while time.time() < deadline and not chat:
        updates = api(token, "getUpdates", {"timeout": 20, **({"offset": offset} if offset else {})}, timeout=30)
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if (msg.get("chat") or {}).get("type") == "private":
                chat = str(msg["chat"]["id"])
    if not chat:
        io.say(f"  No message reached @{name}. Run `peppermint telegram setup` and message the bot while it waits.")
        return False
    alerts.telegram_send(token, chat, "Peppermint is connected",
                         "Morning briefs and data alerts will come here. No reply needed.")
    s.update_secrets(telegram_bot_token=token)
    s.update_config(telegram_chat_id=chat)
    io.say(f"  Connected to @{name}: a test message is in your chat. The token is in {s.secrets_file} (owner-only).")
    _restart(s, io)
    return True


def _restart(s: Settings, io: IO) -> None:
    from .launchd import restart_if_installed

    msg = restart_if_installed(s)
    if msg:
        io.say("  " + msg)


# ---------------------------------------------------------------- tailscale

def _tailscale() -> str | None:
    for p in (shutil.which("tailscale"), "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if p and Path(p).exists():
            return p
    return None


def tailscale_name() -> str | None:
    ts = _tailscale()
    if not ts:
        return None
    try:
        out = json.loads(subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=10).stdout)
        return (out.get("Self") or {}).get("DNSName", "").rstrip(".") or None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def funnel_on(name: str, port: int) -> bool:
    ts = _tailscale()
    try:
        out = json.loads(subprocess.run([ts, "funnel", "status", "--json"], capture_output=True, text=True, timeout=10).stdout)
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return False
    host = f"{name}:443"
    proxy = ((out.get("Web") or {}).get(host) or {}).get("Handlers", {}).get("/", {}).get("Proxy", "")
    return bool((out.get("AllowFunnel") or {}).get(host)) and proxy.endswith(f":{port}")


# ---------------------------------------------------------------- the wizard

def _clean_path(p: str) -> Path:
    """Terminal drag-and-drop gives 'a\\ b.zip' or a quoted path."""
    p = p.strip().strip("'\"").replace("\\ ", " ")
    return Path(p).expanduser()


def _daily_range(app) -> tuple[int, str | None]:
    rows = [r for r in app.store.coverage() if r["table"] == "daily"]
    return sum(r["rows"] for r in rows), max((r["last_date"] for r in rows if r["last_date"]), default=None)


def run(s: Settings, io: IO | None = None, make_app=None, garmin_transport=None, port: int = PORT,
        get=doctor.http_get, mac: bool | None = None) -> list[doctor.Check]:
    io = io or IO()
    mac = IS_MAC if mac is None else mac
    from .server import App

    make_app = make_app or (lambda st: App(st))
    steps = 7
    n = iter(range(1, steps + 1))
    head = lambda t: io.say(f"\n[{next(n)}/{steps}] {t}")  # noqa: E731

    io.say("Peppermint setup. Every step can be re-run; finished steps are skipped.")
    io.say(f"Your data stays in {s.home} on this machine.")

    # 1. Timezone
    head("Timezone")
    cfg = s.read_config()
    if cfg.get("timezone"):
        io.say(f"  ✓ {cfg['timezone']}")
    else:
        tz = io.ask("  Your timezone (decides what 'today' and 'last night' mean)", detect_timezone() or "UTC")
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            io.say(f"  '{tz}' is not a timezone name (like America/New_York). Using UTC; re-run init to change.")
            tz = "UTC"
        s.update_config(timezone=tz)
        io.say(f"  ✓ {tz}")
    s.timezone = s.read_config().get("timezone") or s.timezone
    app = make_app(s)

    # 2. Garmin key
    head("Garmin key")
    from .sources.garmin_personal import GarminPersonalError
    from .sync import garmin_client

    ok = False
    if s.read_secrets().get("garmin_personal_api_key"):
        try:
            garmin_client(s, garmin_transport)._exchange()
            ok = True
            io.say("  ✓ saved, and Garmin accepts it")
        except Exception as e:  # noqa: BLE001
            io.say(f"  The saved key no longer works ({e}). Let's replace it.")
    if not ok:
        io.say(KEY_HOWTO)
        for _ in range(3):
            key = io.secret("  Paste the key (hidden): ").strip()
            if not key:
                break
            exp = io.ask("  Expiry you picked: 30, 90, 180 or 365 days, or the date Garmin shows (YYYY-MM-DD)", "365")
            try:
                when = parse_expiry(exp, app.today())
                save_garmin_key(s, key, when.isoformat() if when else None, garmin_transport)
                ok = True
                io.say("  ✓ Garmin accepts it. Saved in an owner-only file."
                       + (f" You get reminders before {when}." if when else ""))
                break
            except ValueError:
                io.say("  Type a number of days (like 365) or a date (YYYY-MM-DD). Try again.")
            except GarminPersonalError as e:
                io.say(f"  ✗ {e}")
            except Exception as e:  # noqa: BLE001
                io.say(f"  ✗ Could not reach Garmin ({type(e).__name__}). Check the network and try again.")
        if not ok:
            io.say("  Skipped. Run `peppermint init` again when you have the key.")

    # 3. History
    head("History")
    days, last = _daily_range(app)
    if days >= doctor.BASELINE_DAYS:
        io.say(f"  ✓ {days} days stored (newest {last})")
    else:
        io.say("  Readiness compares last night with your own norm, so it needs a few weeks of history.")
        io.say("  Fastest for years of it: Garmin's data export (garmin.com > Account > Data Management >")
        io.say("  Export Your Data). The email link gives a zip; drag it in here. Or press Enter to skip.")
        zp = io.ask("  Export zip", "")
        if zp:
            from .importers_garmin_export import import_garmin_export

            try:
                out = import_garmin_export(app.store, str(_clean_path(zp)))
                io.say(f"  ✓ imported: {', '.join(f'{v} {k}' for k, v in (out.get('counts') or out).items() if isinstance(v, int))}")
            except (OSError, ValueError) as e:
                io.say(f"  ✗ {e}")
    if ok:
        days, last = _daily_range(app)
        today = app.today()
        start = today - dt.timedelta(days=89)
        if last and dt.date.fromisoformat(last) >= start:
            start = dt.date.fromisoformat(last)  # only the gap since the newest stored day
        n_days = (today - start).days + 1
        if n_days > 3:
            mins = max(1, round(n_days * SECS_PER_BACKFILL_DAY / 60))
            if io.yes(f"  Pull the last {n_days} days from Garmin now (about {mins} min)?", True):
                io.say(f"  Pulling {start}..{today} ...")
                try:
                    app.runner.backfill(start, today)
                except Exception as e:  # noqa: BLE001
                    io.say(f"  ✗ {e}. You can run `peppermint backfill --days 90` later.")
        out = app.runner.run_once()
        g = out.get("garmin")
        io.say("  ✓ synced" if isinstance(g, dict) else f"  ✗ sync: {g}")
        days, last = _daily_range(app)
        io.say(f"  {days} days stored, newest {last}")

    # 4-6. Remote access
    url = (s.read_config().get("public_url") or "").rstrip("/")
    io.say("")
    remote = bool(url) or io.yes("Use Peppermint from Claude on the web and on your phone? This needs a public HTTPS "
                                 "address for this machine (Tailscale Funnel is the easy way).", True)
    head("Owner password")
    if s.read_secrets().get("password_hash"):
        io.say("  ✓ set")
    elif remote:
        io.say("  You type it when Claude asks to connect and when you open the dashboard. It is stored hashed.")
        io.say("  ✓ saved" if set_password(s, io) else "  Skipped. Run `peppermint set-password` later.")
    else:
        io.say("  - skipped (local use only)")

    head("Public address")
    if not remote:
        io.say("  - skipped. For Claude Desktop or Claude Code on this machine only, add a local MCP server")
        io.say(f"    that runs: {sys.executable} -m peppermint.cli serve")
    else:
        name = tailscale_name()
        if not url:
            if name:
                io.say(f"  Tailscale is on this machine: https://{name}")
            else:
                io.say("  No Tailscale here. Install it (tailscale.com/download), sign in, and re-run init;")
                io.say("  or type the HTTPS address of your own tunnel (Cloudflare Tunnel, ngrok static domain).")
            url = io.ask("  Public HTTPS address", f"https://{name}" if name else "").rstrip("/")
            if url and not url.startswith("https://"):
                io.say("  It must start with https:// (Claude only connects over HTTPS).")
                url = ""
            if url:
                s.update_config(public_url=url)
        if url and name and url == f"https://{name}":
            if funnel_on(name, port):
                io.say(f"  ✓ Tailscale Funnel sends {url} to port {port}")
            else:
                io.say(f"  Tailscale Funnel makes port {port} reachable from the internet. Every request still")
                io.say("  needs a token that only your owner password can approve.")
                if io.yes(f"  Turn on Funnel for port {port} now?", True):
                    r = subprocess.run([_tailscale(), "funnel", "--bg", str(port)], capture_output=True, text=True, timeout=60)
                    msg = (r.stdout + r.stderr).strip()
                    io.say(f"  {'✓ on' if r.returncode == 0 else '✗ ' + msg}")
                    if r.returncode and "admin" in msg.lower():
                        io.say("  Turn Funnel on for this machine at the link above, then re-run init.")
        elif url:
            io.say(f"  ✓ {url} (your own tunnel: point it at http://127.0.0.1:{port})")

    head("Always-on service")
    if not mac:
        io.say(f"  - not macOS: run `peppermint serve --transport http --public-url {url or '<url>'}` under systemd")
    elif not (remote and url and s.read_secrets().get("password_hash")):
        io.say("  - skipped (needs the public address and the owner password)")
    else:
        from . import launchd

        try:
            io.say("  " + launchd.install(s, port, url).replace("\n", "\n  "))
            for _ in range(20):  # the server takes a few seconds to start
                if get(f"http://127.0.0.1:{port}/healthz", 2) == 200:
                    break
                time.sleep(1)
        except SystemExit as e:
            io.say(f"  ✗ {e}")

    # 7. Phone
    head("Phone (morning brief and alerts)")
    if alerts.has_phone_channel(s):
        io.say("  ✓ set up")
    elif io.yes("  Get a morning brief and sync alerts on your phone through a Telegram bot of your own?", True):
        telegram_setup(s, io)
    else:
        io.say("  - skipped. Later: peppermint telegram setup")
    if remote and not alerts.watchdog_url(s):
        io.say("")
        if io.yes("  Also get told when this machine goes offline (free outside check)?", True):
            watchdog_setup(s, io)
        else:
            io.say("  - skipped. Later: peppermint watchdog")

    # Doctor
    io.say("\nChecking everything:")
    checks = doctor.run(app, online=True, port=port, get=get)
    io.say(doctor.render(checks))
    url = (s.read_config().get("public_url") or "").rstrip("/")
    ok_ = {c.name for c in checks if c.status == doctor.OK}
    if url and "Public address" in ok_ and ("Service" in ok_ or not mac):
        io.say("\nLast step, in Claude: Settings > Connectors > Add custom connector")
        io.say(f"  URL: {url}/mcp   (sign in with your owner password when asked)")
        io.say(f"Dashboard: {url}/app")
    return checks
