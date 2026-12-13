"""Tell the owner when syncing breaks or the Garmin key is about to expire, instead of
letting Claude answer from stale data without anyone noticing.

Channels (all optional):
- Telegram: a bot of your own (`peppermint telegram setup`). Token in secrets.json, chat id
  in config.json. Reliable push on iPhone and Android.
- A webhook: PEPPERMINT_ALERT_URL or config "alert_url". The message is POSTed as plain
  text with a Title header, which works as is with ntfy (https://ntfy.sh/<your-topic>, or a
  self-hosted ntfy) and with most "incoming webhook" endpoints that accept text.
- macOS notification on the server (on by default on macOS; alerts only, not the brief).
Alerts carry status only; the morning brief may carry health numbers (see brief.py).
Set PEPPERMINT_ALERTS=0 to turn alerts off (the test suite does).
"""

from __future__ import annotations

import html
import json
import logging
import os
import subprocess
import sys
import urllib.request

log = logging.getLogger(__name__)

FAIL_STREAK_ALERT = 3          # 3 failed syncs in a row (~1.5 h at the default interval)
KEY_ALERT_DAYS = (14, 7, 3, 1, 0)


def enabled() -> bool:
    return os.environ.get("PEPPERMINT_ALERTS", "1").strip().lower() not in {"0", "false", "no", "off"}


def notify(settings, title: str, message: str, click: str | None = None, tags: str = "warning",
           desktop: bool = True) -> list[str]:
    """Send on every configured channel. Returns the channels used; never raises.
    click: a URL the phone opens on tap (ntfy). desktop=False skips the macOS notification."""
    if not enabled():
        return []
    sent = []
    tg_token, tg_chat = telegram_config(settings)
    if tg_token and tg_chat:
        try:
            telegram_send(tg_token, tg_chat, title, message, click)
            sent.append("telegram")
        except Exception as e:  # noqa: BLE001
            log.warning("telegram alert failed: %s", type(e).__name__)  # never log the URL: it holds the token
    url = os.environ.get("PEPPERMINT_ALERT_URL") or settings.read_config().get("alert_url")
    if url:
        try:
            headers = {"Title": title, "Tags": tags, "Content-Type": "text/plain; charset=utf-8"}
            if click:
                headers["Click"] = click
            req = urllib.request.Request(url, data=message.encode("utf-8"), method="POST",
                                         headers={k: _header(v) for k, v in headers.items()})
            urllib.request.urlopen(req, timeout=10).close()
            sent.append("webhook")
        except Exception as e:  # noqa: BLE001 - an alert must never break the sync loop
            log.warning("alert webhook failed: %s", e)
    if desktop and sys.platform == "darwin":
        script = f"display notification {_applescript(message)} with title {_applescript(title)}"
        try:
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
            sent.append("macos")
        except Exception as e:  # noqa: BLE001
            log.warning("macOS notification failed: %s", e)
    log.log(logging.WARNING if tags == "warning" else logging.INFO, "notify %r via %s", title, ", ".join(sent) or "no channel")
    return sent


def watchdog_url(settings) -> str | None:
    return os.environ.get("PEPPERMINT_WATCHDOG_URL") or settings.read_config().get("watchdog_url")


def heartbeat(settings, url: str | None = None, timeout: float = 10) -> bool:
    """Tell an outside watchdog (e.g. a free healthchecks.io check) that this server is alive.
    Called after every sync run. When the pings stop (the Mac is off, asleep, offline or
    waiting at the FileVault login screen), the watchdog tells you: the one failure this
    server cannot report itself. Never raises."""
    url = url or watchdog_url(settings)
    if not url or not enabled():
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "peppermint"})
        urllib.request.urlopen(req, timeout=timeout).close()
        return True
    except Exception as e:  # noqa: BLE001 - a watchdog problem must never break syncing
        log.warning("watchdog ping failed: %s", type(e).__name__)
        return False


def has_phone_channel(settings) -> bool:
    tok, chat = telegram_config(settings)
    return bool((tok and chat) or os.environ.get("PEPPERMINT_ALERT_URL") or settings.read_config().get("alert_url"))


def telegram_config(settings) -> tuple[str | None, str | None]:
    tok = os.environ.get("PEPPERMINT_TELEGRAM_TOKEN") or settings.read_secrets().get("telegram_bot_token")
    chat = os.environ.get("PEPPERMINT_TELEGRAM_CHAT") or settings.read_config().get("telegram_chat_id")
    return tok, (str(chat) if chat else None)


def telegram_api(token: str, method: str, payload: dict | None = None, timeout: int = 15) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(payload or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read())
    if not out.get("ok"):
        raise RuntimeError(out.get("description") or "Telegram said not ok")
    return out["result"]


def telegram_send(token: str, chat_id: str, title: str, message: str, click: str | None = None) -> None:
    payload = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": True,
               "text": f"<b>{html.escape(title)}</b>\n{html.escape(message)}"}
    if click and click.startswith("https://"):
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "Open dashboard", "url": click}]]}
    telegram_api(token, "sendMessage", payload)


def _header(v: str) -> str:
    """Plain ASCII goes as is. Anything else (even latin-1 like '·', which ntfy would read as
    broken UTF-8) is sent RFC 2047-encoded, which ntfy decodes."""
    if v.isascii():
        return v
    import base64

    return "=?UTF-8?B?" + base64.b64encode(v.encode("utf-8")).decode() + "?="


def _applescript(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
