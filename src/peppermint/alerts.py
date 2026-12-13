"""Tell the owner when syncing breaks or the Garmin key is about to expire, instead of
letting Claude answer from stale data without anyone noticing.

Channels (both optional, both carry status only, never health data):
- macOS notification on the server (on by default on macOS).
- A webhook: PEPPERMINT_ALERT_URL or config "alert_url". The message is POSTed as plain
  text with a Title header, which works as is with ntfy (https://ntfy.sh/<your-topic>, or a
  self-hosted ntfy) and with most "incoming webhook" endpoints that accept text.
Set PEPPERMINT_ALERTS=0 to turn alerts off (the test suite does).
"""

from __future__ import annotations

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


def _header(v: str) -> str:
    """Plain ASCII goes as is. Anything else (even latin-1 like '·', which ntfy would read as
    broken UTF-8) is sent RFC 2047-encoded, which ntfy decodes."""
    if v.isascii():
        return v
    import base64

    return "=?UTF-8?B?" + base64.b64encode(v.encode("utf-8")).decode() + "?="


def _applescript(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
