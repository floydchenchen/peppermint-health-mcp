"""peppermint — command line.

  peppermint set-password                 owner password (approves Claude, logs into the dashboard)
  peppermint garmin set-key [--expires D]  store your Garmin Personal API key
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
    from .auth import hash_password

    pw = getpass.getpass("New owner password: ")
    if len(pw) < 10:
        sys.exit("Use at least 10 characters: this password guards your health data on the internet.")
    if getpass.getpass("Repeat: ") != pw:
        sys.exit("Passwords don't match.")
    s.update_secrets(password_hash=hash_password(pw))
    print(f"Saved (hashed) in {s.secrets_file}")
    from .launchd import restart_if_installed

    msg = restart_if_installed()  # the server reads the password at start
    if msg:
        print(msg)


def cmd_garmin_set_key(a, s: Settings):
    from .sources.garmin_personal import GarminPersonalClient, GarminPersonalError

    key = os.environ.get("GARMIN_PERSONAL_API_KEY") or getpass.getpass("Garmin Personal API key (hidden): ")
    c = GarminPersonalClient(key, is_cn=s.garmin_is_cn)
    try:
        c._exchange()
    except GarminPersonalError as e:
        sys.exit(str(e))
    s.update_secrets(garmin_personal_api_key=key.strip(), garmin_token={"token": c._token, "exp": c._exp})
    if a.expires:
        dt.date.fromisoformat(a.expires)
        s.update_config(garmin_key_expires=a.expires)
    print("Key works and is saved (owner-only file). Next: peppermint sync")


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
        print(launchd.install(s, a.port, a.public_url))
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
        print("\nSent." if ok else "\nNot sent: no channel set. Add alert_url to config.json (see README).")


def cmd_telegram_setup(a, s: Settings):
    import time

    from . import alerts

    print("1. In Telegram, open @BotFather, send /newbot, and follow the steps.")
    print("2. BotFather gives you a token like 123456:ABC... Paste it below (it stays hidden).")
    token = (os.environ.get("PEPPERMINT_TELEGRAM_TOKEN") or getpass.getpass("Bot token: ")).strip()
    try:
        bot = alerts.telegram_api(token, "getMe")
    except Exception:  # noqa: BLE001 - never echo the token or a URL that holds it
        sys.exit("Telegram did not accept that token. Copy it again from BotFather and retry.")
    name = bot.get("username")
    print(f"\n3. Now open https://t.me/{name} in Telegram, tap Start (or send any message). Waiting up to 2 minutes...")
    chat, deadline, offset = None, time.time() + 120, None
    while time.time() < deadline and not chat:
        updates = alerts.telegram_api(token, "getUpdates", {"timeout": 20, **({"offset": offset} if offset else {})}, timeout=30)
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if (msg.get("chat") or {}).get("type") == "private":
                chat = str(msg["chat"]["id"])
    if not chat:
        sys.exit(f"No message reached @{name} in 2 minutes. Run this again and message the bot while it waits.")
    alerts.telegram_send(token, chat, "Peppermint is connected",
                         "Morning briefs and data alerts will come here. Reply is not needed.")
    s.update_secrets(telegram_bot_token=token)
    s.update_config(telegram_chat_id=chat)
    print(f"Connected to @{name}. A test message is in your chat. The token is saved in {s.secrets_file} (owner-only).")
    from .launchd import restart_if_installed

    msg = restart_if_installed()
    if msg:
        print(msg)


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
    sub.add_parser("set-password").set_defaults(fn=cmd_set_password)

    g = sub.add_parser("garmin").add_subparsers(dest="gcmd", required=True)
    p = g.add_parser("set-key")
    p.add_argument("--expires", help="YYYY-MM-DD the key expires (for reminders)")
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
        p.set_defaults(fn=cmd_service)

    sub.add_parser("check").set_defaults(fn=cmd_check)
    tg = sub.add_parser("telegram").add_subparsers(dest="tcmd", required=True)
    tg.add_parser("setup").set_defaults(fn=cmd_telegram_setup)
    p = sub.add_parser("brief")
    p.add_argument("--send", action="store_true", help="send it now on the alert channel")
    p.set_defaults(fn=cmd_brief)
    sub.add_parser("sync-token").set_defaults(fn=cmd_sync_token)
    sub.add_parser("revoke-all").set_defaults(fn=cmd_revoke_all)

    a = ap.parse_args(argv)
    a.fn(a, Settings.load())


if __name__ == "__main__":
    main()
