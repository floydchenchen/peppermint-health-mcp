#!/usr/bin/env python3
"""Probe the Garmin Connect *Personal* API with your own key and report what it returns.

No dependencies (stdlib only). Your key is read from GARMIN_PERSONAL_API_KEY or typed
at a hidden prompt; it is never printed or saved. Raw responses go to ./probe-output/
on THIS machine only (they contain your health data; don't commit or share them).

    python3 probe_personal_api.py                 # probes yesterday
    python3 probe_personal_api.py --date 2026-12-10
    python3 probe_personal_api.py --cn            # Garmin China accounts

Then send back ONLY the printed summary table (status codes + field names, no values).
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


def endpoints(d: str, d7: str) -> list[tuple[str, str, str, dict]]:
    """(group, label, path, query). 'known' = used by existing Personal-API clients;
    'candidate' = Garmin Connect paths we hope the personal key also allows."""
    return [
        ("known", "daily summary", "/usersummary-service/usersummary/daily", {"calendarDate": d}),
        ("known", "daily summaries (range)", "/usersummary-service/v2/dailysummaries", {"startDate": d7, "endDate": d}),
        ("known", "sleep (one night)", "/sleep-service/sleep/dailySleep", {"date": d}),
        ("known", "sleep summaries (range)", "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": d7, "endDate": d}),
        ("known", "HRV (one night)", f"/hrv-service/hrv/{d}", {}),
        ("known", "HRV (range)", f"/hrv-service/hrv/daily/{d7}/{d}", {}),
        ("known", "heart rate (intraday)", "/wellness-service/wellness/dailyHeartRate", {"date": d}),
        ("known", "stress (range)", f"/usersummary-service/stats/stress/daily/{d7}/{d}", {}),
        ("known", "body battery (range)", "/wellness-service/wellness/bodyBattery/reports/daily", {"startDate": d7, "endDate": d}),
        ("known", "weight (range)", f"/weight-service/weight/range/{d7}/{d}", {"includeAll": "true"}),
        ("known", "VO2max (range)", f"/metrics-service/metrics/maxmet/daily/{d7}/{d}", {}),
        ("known", "fitness age", f"/fitnessage-service/fitnessage/v2/{d}", {}),
        ("known", "activities (last 5)", "/activitylist-service/activities/search/activities", {"start": "0", "limit": "5"}),
        ("candidate", "training readiness", f"/metrics-service/metrics/trainingreadiness/{d}", {}),
        ("candidate", "training status", f"/metrics-service/metrics/trainingstatus/aggregated/{d}", {}),
        ("candidate", "endurance score", "/metrics-service/metrics/endurancescore", {"calendarDate": d}),
        ("candidate", "hill score", "/metrics-service/metrics/hillscore", {"calendarDate": d}),
        ("candidate", "daily stress (intraday)", f"/wellness-service/wellness/dailyStress/{d}", {}),
        ("candidate", "respiration", f"/wellness-service/wellness/daily/respiration/{d}", {}),
        ("candidate", "SpO2", f"/wellness-service/wellness/daily/spo2/{d}", {}),
        ("candidate", "personal records", "/personalrecord-service/personalrecord/prs", {}),
    ]


def request(base: str, path: str, query: dict, headers: dict, method: str = "GET") -> tuple[int, bytes]:
    url = base + path + ("?" + urllib.parse.urlencode(query) if query else "")
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        return 0, str(e.reason).encode()


def shape(obj, depth: int = 0) -> str:
    """Field names only, never values."""
    if isinstance(obj, dict):
        keys = list(obj)[:14]
        more = f", +{len(obj) - 14}" if len(obj) > 14 else ""
        return "{" + ", ".join(keys) + more + "}"
    if isinstance(obj, list):
        return f"[{len(obj)} items] " + (shape(obj[0], depth + 1) if obj else "")
    return type(obj).__name__


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(dt.date.today() - dt.timedelta(days=1)).isoformat())
    ap.add_argument("--cn", action="store_true")
    ap.add_argument("--history", action="store_true", help="also test how far back daily summaries go")
    args = ap.parse_args()
    base = "https://personal.connectapi.garmin." + ("cn" if args.cn else "com")

    key = os.environ.get("GARMIN_PERSONAL_API_KEY") or getpass.getpass("Garmin Personal API key (hidden): ")
    status, body = request(base, TOKEN_PATH, {}, {"Authorization": f"ApiKey {key.strip()}"}, method="POST")
    if status != 200:
        sys.exit(f"Token exchange failed: HTTP {status} {body[:200]!r}")
    token = body.decode().strip().strip('"')
    if token.startswith("{"):
        j = json.loads(token)
        token = j.get("access_token") or j.get("token") or ""
    print(f"Token OK (length {len(token)}).\n")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    out_dir = Path("probe-output")
    out_dir.mkdir(exist_ok=True)
    os.chmod(out_dir, 0o700)
    d = args.date
    d7 = (dt.date.fromisoformat(d) - dt.timedelta(days=6)).isoformat()

    rows = []
    first_activity = None
    for group, label, path, query in endpoints(d, d7):
        st, body = request(base, path, query, headers)
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        if st == 200 and data is not None:
            (out_dir / (label.replace(" ", "_").replace("(", "").replace(")", "") + ".json")).write_text(json.dumps(data, indent=1))
            if label.startswith("activities") and isinstance(data, list) and data:
                first_activity = data[0].get("activityId")
        empty = data in (None, [], {}) or (isinstance(data, dict) and all(v in (None, [], {}) for v in data.values()))
        rows.append((group, label, st, "empty" if st == 200 and empty else "", shape(data) if st == 200 else ""))
        time.sleep(1)

    if first_activity:
        for label, path in [("activity detail", f"/activity-service/activity/{first_activity}"),
                            ("activity FIT file", f"/download-service/files/activity/{first_activity}")]:
            st, body = request(base, path, {}, headers)
            if label.endswith("FIT file"):
                info = f"{len(body)} bytes" if st == 200 else ""
            else:
                try:
                    info = shape(json.loads(body)) if st == 200 else ""
                except ValueError:
                    info = "non-JSON"
            rows.append(("known", label, st, "", info))
            time.sleep(1)

    if args.history:
        for years in (1, 3, 6):
            old = (dt.date.fromisoformat(d) - dt.timedelta(days=365 * years)).isoformat()
            st, body = request(base, "/usersummary-service/usersummary/daily", {"calendarDate": old}, headers)
            has = st == 200 and body and b"totalSteps" in body
            rows.append(("history", f"daily summary {years}y ago ({old})", st, "has data" if has else "no data", ""))
            time.sleep(1)

    print(f"{'group':10} {'endpoint':32} {'HTTP':5} {'note':9} fields")
    print("-" * 110)
    for group, label, st, note, info in rows:
        print(f"{group:10} {label:32} {st:<5} {note:9} {info[:120]}")
    print(f"\nRaw responses saved in {out_dir.resolve()} (your data; keep private).")
    print("Send back the table above only.")


if __name__ == "__main__":
    main()
