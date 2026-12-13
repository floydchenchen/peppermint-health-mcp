"""peppermint — command line.

  peppermint init                         guided setup: start here (safe to re-run)
  peppermint doctor [--offline]           check the whole setup, say how to fix what is broken
  peppermint set-password                 owner password (approves Claude, logs into the dashboard)
  peppermint garmin set-key [--expires D]  store your Garmin Personal API key
  peppermint watchdog [URL]           get told when this machine goes offline
  peppermint sync                          pull recent data now
  peppermint backfill --days 365           pull older Garmin history
  peppermint import FILE.jsonl             import history from a portable JSONL file
  peppermint import-athletedata FOLDER     import saved athletedata responses (one-time migration)
  peppermint import-garmin-export ZIP      import history from a Garmin "Export Your Data" zip
  peppermint serve [--transport http --public-url URL]
  peppermint service install --public-url URL   always-on macOS service (launchd), syncs on its own
  peppermint service status | uninstall
  peppermint check                         call a few tools and print the result
  peppermint brief [--send]                today's morning brief (print, or send it now)
  peppermint telegram setup                send the brief and alerts to your own Telegram bot
  peppermint sync-token                    token for POST /internal/sync (external cron)
  peppermint revoke-all                    sign out every connected client
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import getpass
import json
import logging
import os
import secrets
import sys

from .config import Settings


def _app(s: Settings):
    from .server import App

    return App(s)


def cmd_set_password(a, s: Settings):
    from .onboard import IO, set_password

    if not set_password(s, IO()):
        sys.exit("Password not changed.")
    print(f"Saved (hashed) in {s.secrets_file}")


def cmd_garmin_set_key(a, s: Settings):
    from .onboard import save_garmin_key
    from .sources.garmin_personal import GarminPersonalError

    from .onboard import KEY_HOWTO, parse_expiry

    try:
        when = parse_expiry(a.expires or "", dt.date.today())
    except ValueError:
        sys.exit("--expires must be a number of days (30, 90, 180, 365) or YYYY-MM-DD")
    if not os.environ.get("GARMIN_PERSONAL_API_KEY"):
        print(KEY_HOWTO)
    key = os.environ.get("GARMIN_PERSONAL_API_KEY") or getpass.getpass("Garmin Personal API key (hidden): ")
    try:
        save_garmin_key(s, key, when.isoformat() if when else None)
    except GarminPersonalError as e:
        sys.exit(str(e))
    if not when:
        print("Tip: add --expires 365 (or the date Garmin shows) to get reminders before the key stops working.")
    print("Key works and is saved (owner-only file). Next: peppermint sync")


def cmd_watchdog(a, s: Settings):
    from . import alerts
    from .onboard import IO, watchdog_setup

    if a.off:
        s.update_config(watchdog_url=None)
        print("Watchdog off. Delete the check at your watchdog service too, or it will report this machine as down.")
    elif a.url:
        if not a.url.startswith("https://") or not alerts.heartbeat(s, a.url):
            sys.exit("That URL did not answer a ping (it must be https://).")
        s.update_config(watchdog_url=a.url)
        print("Saved. Peppermint pings it after every sync.")
    elif not watchdog_setup(s, IO()):
        sys.exit("No watchdog set.")


def cmd_sync(a, s: Settings):
    print(json.dumps(_app(s).runner.run_once(), indent=1))


def cmd_backfill(a, s: Settings):
    app = _app(s)
    end = dt.date.fromisoformat(a.end) if a.end else app.today()
    start = dt.date.fromisoformat(a.start) if a.start else end - dt.timedelta(days=a.days - 1)
    print(f"Backfilling Garmin {start}..{end} (about {3 * ((end - start).days + 1)} requests, polite pace)...")
    print(json.dumps(app.runner.backfill(start, end), indent=1))


def cmd_import(a, s: Settings):
    from .importers import import_jsonl

    print(json.dumps(import_jsonl(_app(s).store, a.file), indent=1))


def cmd_import_athletedata(a, s: Settings):
    from .importers_athletedata import import_folder

    print(json.dumps(import_folder(_app(s).store, a.folder), indent=1))


def cmd_import_garmin_export(a, s: Settings):
    from .importers_garmin_export import import_garmin_export

    try:
        print(json.dumps(import_garmin_export(_app(s).store, a.zip), indent=1))
    except (OSError, ValueError) as e:
        sys.exit(str(e))


def cmd_serve(a, s: Settings):
    from .server import build_server, http_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = _app(s)
    if not a.no_sync:
        app.runner.start()
    if a.transport == "stdio":
        mcp, _ = build_server(app)
        mcp.run("stdio")
        return
    public_url = a.public_url or s.public_url
    if not public_url and not a.no_auth:
        sys.exit("HTTP needs --public-url https://... (or PEPPERMINT_PUBLIC_URL). --no-auth is for localhost testing only.")
    if a.no_auth:
        if a.host not in ("127.0.0.1", "localhost", "::1"):
            sys.exit("--no-auth is only allowed on localhost.")
        public_url = None
    mcp, _ = build_server(app, public_url=public_url, password_hash=s.read_secrets().get("password_hash"))
    import uvicorn

    print(f"MCP at http://{a.host}:{a.port}/mcp" + (f"  (public: {public_url}/mcp)" if public_url else ""))
    uvicorn.run(http_app(mcp, a.host, public_url), host=a.host, port=a.port, log_level="info",
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")


def cmd_service(a, s: Settings):
    from . import launchd

    if a.scmd == "install":
        print(launchd.install(s, a.port, a.public_url, replace_other=a.replace))
    elif a.scmd == "uninstall":
        print(launchd.uninstall())
    else:
        print(json.dumps(launchd.status(s, a.port), indent=1, default=str))


def cmd_brief(a, s: Settings):
    from . import brief

    app = _app(s)
    b = brief.compose(app.service, None, brief.detail(s))
    print(b["title"] + "\n" + b["text"])
    if a.send:
        ok = brief.send(s, app.store, app.service)
        print("\nSent." if ok else "\nNot sent: no phone channel. Run: peppermint telegram setup")


def cmd_telegram_setup(a, s: Settings):
    from .onboard import IO, telegram_setup

    if not telegram_setup(s, IO()):
        sys.exit(1)


def cmd_init(a, s: Settings):
    from . import doctor, onboard

    checks = onboard.run(s, port=a.port)
    sys.exit(1 if any(c.status == doctor.FAIL for c in checks) else 0)


def cmd_doctor(a, s: Settings):
    from . import doctor

    checks = doctor.run(_app(s), online=not a.offline, port=a.port)
    print(doctor.to_json(checks) if a.json else doctor.render(checks))
    sys.exit(1 if any(c.status == doctor.FAIL for c in checks) else 0)


def cmd_check(a, s: Settings):
    from .server import build_server

    mcp, _ = build_server(_app(s))

    async def run():
        for name in ["get_data_coverage", "get_daily_overview", "get_readiness", "list_workouts"]:
            print(f"\n=== {name} ===")
            try:
                res = await mcp.call_tool(name, {})
                print(res.content[0].text[:3000])
            except Exception as e:  # noqa: BLE001
                print("ERROR:", e)

    asyncio.run(run())


def cmd_sync_token(a, s: Settings):
    tok = secrets.token_urlsafe(32)
    s.update_secrets(sync_token=tok)
    print(f"curl -X POST -H 'Authorization: Bearer {tok}' <PUBLIC_URL>/internal/sync")


def cmd_revoke_all(a, s: Settings):
    from .auth import OwnerOAuthProvider

    p = OwnerOAuthProvider(s.auth_state, "http://x", "http://x/mcp", "", s.allowed_redirect_prefixes)
    print(f"Revoked {p.revoke_all()} tokens.")
    s.update_secrets(web_epoch=int(s.read_secrets().get("web_epoch", 0)) + 1)  # ends dashboard sessions too
    print("Signed out every dashboard session.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="peppermint", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="guided setup, start here")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("doctor", help="check the whole setup and say how to fix what is broken")
    p.add_argument("--offline", action="store_true", help="local checks only")
    p.add_argument("--json", action="store_true")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    p.set_defaults(fn=cmd_doctor)
    sub.add_parser("set-password").set_defaults(fn=cmd_set_password)

    g = sub.add_parser("garmin").add_subparsers(dest="gcmd", required=True)
    p = g.add_parser("set-key")
    p.add_argument("--expires", help="days the key lasts (30, 90, 180, 365) or the date it expires, YYYY-MM-DD")
    p.set_defaults(fn=cmd_garmin_set_key)

    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    p = sub.add_parser("backfill")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--start")
    p.add_argument("--end")
    p.set_defaults(fn=cmd_backfill)
    p = sub.add_parser("import")
    p.add_argument("file")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("import-athletedata")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_import_athletedata)

    p = sub.add_parser("import-garmin-export")
    p.add_argument("zip")
    p.set_defaults(fn=cmd_import_garmin_export)

    p = sub.add_parser("serve")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    p.add_argument("--public-url")
    p.add_argument("--no-auth", action="store_true")
    p.add_argument("--no-sync", action="store_true", help="don't run the background sync loop")
    p.set_defaults(fn=cmd_serve)

    sv = sub.add_parser("service", help="always-on macOS service").add_subparsers(dest="scmd", required=True)
    for name in ("install", "status", "uninstall"):
        p = sv.add_parser(name)
        p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
        if name == "install":
            p.add_argument("--public-url", help="the HTTPS address Claude will use, e.g. https://mac.tailnet.ts.net")
            p.add_argument("--replace", action="store_true", help="replace a service installed for another data folder")
        p.set_defaults(fn=cmd_service)

    sub.add_parser("check").set_defaults(fn=cmd_check)
    tg = sub.add_parser("telegram").add_subparsers(dest="tcmd", required=True)
    tg.add_parser("setup").set_defaults(fn=cmd_telegram_setup)
    p = sub.add_parser("brief")
    p.add_argument("--send", action="store_true", help="send it now on the alert channel")
    p.set_defaults(fn=cmd_brief)
    p = sub.add_parser("watchdog", help="get told when this machine stops answering (outside ping check)")
    p.add_argument("url", nargs="?", help="the check's ping URL, e.g. https://hc-ping.com/<uuid>")
    p.add_argument("--off", action="store_true")
    p.set_defaults(fn=cmd_watchdog)
    sub.add_parser("sync-token").set_defaults(fn=cmd_sync_token)
    sub.add_parser("revoke-all").set_defaults(fn=cmd_revoke_all)

    a = ap.parse_args(argv)
    a.fn(a, Settings.load())


if __name__ == "__main__":
    main()
