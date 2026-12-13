"""The morning brief: sent once a day, as soon as last night's sleep has synced (minutes
after the watch syncs on waking), not at a fixed hour that may come before the data.

    peppermint brief            print today's brief
    peppermint brief --send     send it now (to test the channel)

It goes out on the alert channels (see alerts.py). Config (config.json or env):
    morning_brief   true/false  (PEPPERMINT_BRIEF). Default: on when an alert_url is set.
    brief_detail    "full" | "minimal" (PEPPERMINT_BRIEF_DETAIL). Default "full".
                    minimal = no health numbers in the push, only a link to the dashboard,
                    for when the push service (e.g. ntfy.sh) should not see them.
If no night is recorded by noon, the brief goes out anyway and says so.
Every number comes from HealthService, the same as Claude and the dashboard.
"""

from __future__ import annotations

import datetime as dt
import logging
import os

from . import alerts
from . import analytics as A

log = logging.getLogger(__name__)

EARLIEST_HOUR = 5    # never before 05:00 local
FALLBACK_HOUR = 12   # no sleep by noon: send anyway

ADVICE = {
    "ready to push": "Good day for a hard session.",
    "normal training": "Fine for a normal session.",
    "keep it easy": "Keep it easy to moderate today.",
    "rest / recover": "Rest or light activity today.",
}


def _setting(settings, key: str, env: str):
    v = os.environ.get(env)
    return v if v is not None else settings.read_config().get(key)


def enabled(settings) -> bool:
    v = _setting(settings, "morning_brief", "PEPPERMINT_BRIEF")
    if v is None:  # default: on when there is a channel that reaches the owner's phone
        return bool(os.environ.get("PEPPERMINT_ALERT_URL") or settings.read_config().get("alert_url"))
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def detail(settings) -> str:
    return "minimal" if str(_setting(settings, "brief_detail", "PEPPERMINT_BRIEF_DETAIL") or "").lower() == "minimal" else "full"


def _hhmm(ts) -> str:
    return str(ts or "")[11:16]


def compose(svc, date: str | None = None, level: str = "full") -> dict:
    d = svc.day(date)
    title = "Peppermint · " + dt.date.fromisoformat(d).strftime("%a %b %-d")
    if level == "minimal":
        return {"date": d, "title": title, "text": "Your morning brief is ready. Tap to open the dashboard.",
                "has_sleep": not svc.sleep_nights(d, d)[0].get("no_data")}
    r = svc.readiness(d)
    night = svc.sleep_nights(d, d)[0]
    form = svc.pmc(d, d)[-1]
    comps = r.get("components") or {}
    lines = []
    if r.get("score") is None:
        lines.append("Readiness: not enough data yet.")
    else:
        lines.append(f"Readiness {r['score']} · {r['label']}")
        lines.append("→ " + ADVICE.get(r["label"], ""))
    for f in r.get("flags") or []:
        lines.append(f"! {f}")
    if night.get("no_data"):
        lines.append("No sleep recorded last night (watch off or not synced yet).")
    else:
        bed = _hhmm(night.get("bedtime"))
        lines.append(f"Sleep {A.rnd(night.get('sleep_hours'), 1)} h"
                     + (f" · score {night['score']:.0f}" if night.get("score") is not None else "")
                     + (f" · bed {bed}" if bed else ""))
    hrv, rhr = comps.get("hrv") or {}, comps.get("resting_hr") or {}
    parts = []
    norm = lambda c: f" (norm {c['baseline_mean']:.0f})" if c.get("baseline_mean") is not None else ""
    if hrv.get("last_night") is not None:
        parts.append(f"HRV {hrv['last_night']:.0f} ms{norm(hrv)}")
    if rhr.get("last_night") is not None:
        parts.append(f"RHR {rhr['last_night']:.0f}{norm(rhr)}")
    if parts:
        lines.append(" · ".join(parts))
    if form.get("form_tsb") is not None:
        lines.append(f"Form {form['form_tsb']:.0f}" + (f" · ACWR {form['acwr']:.2f}" if form.get("acwr") else ""))
    bed = _hhmm(night.get("bedtime")) if not night.get("no_data") else ""
    if bed and "01:00" <= bed < "12:00":  # in bed after 1 am
        lines.append("Tip: an earlier night (before 01:00) is the easiest win for tomorrow's score.")
    warn = svc.freshness().get("warning")
    if warn:
        lines.append("⚠ " + warn)
    return {"date": d, "title": title, "text": "\n".join(lines), "has_sleep": not night.get("no_data")}


def maybe_send(settings, store, svc, now: dt.datetime) -> bool:
    """Called after every sync. Sends at most once per day: when today's night is in, or at
    noon without it. Returns True if it sent."""
    if not enabled(settings) or now.hour < EARLIEST_HOUR:
        return False
    today = now.date().isoformat()
    if store.get_state("brief", "sent") == today:
        return False
    has_sleep = not svc.sleep_nights(today, today)[0].get("no_data")
    if not has_sleep and now.hour < FALLBACK_HOUR:
        return False
    return send(settings, store, svc, today)


def send(settings, store, svc, date: str | None = None) -> bool:
    b = compose(svc, date, detail(settings))
    url = (settings.read_config().get("public_url") or settings.public_url or "").rstrip("/")
    sent = alerts.notify(settings, b["title"], b["text"], click=f"{url}/app" if url else None,
                         tags="sunrise", desktop=False)
    store.set_state("brief", "sent", b["date"])  # once a day, even if no channel took it
    log.info("morning brief for %s sent via %s", b["date"], ", ".join(sent) or "nothing (no channel)")
    return bool(sent)
