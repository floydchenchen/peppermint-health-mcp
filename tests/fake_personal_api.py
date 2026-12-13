"""A fake Garmin Personal API (httpx MockTransport). Response shapes follow what the real
Personal API returned in the Dec 2026 probe (scripts/probe_personal_api.py)."""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
import time
from urllib.parse import parse_qs, urlparse

import httpx

TODAY = dt.date(2026, 12, 12)
KEY = "test-personal-key"


def make_jwt(exp: float) -> str:
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b({'alg': 'none'})}.{b({'exp': exp})}.sig"


def _seed(d: str) -> int:
    return dt.date.fromisoformat(d).toordinal()


class FakePersonalAPI:
    def __init__(self):
        self.calls: list[str] = []
        self.tokens_issued = 0
        self.valid_tokens: set[str] = set()
        self.revoke_next = False
        self.deleted: set[int] = set()  # activity ids the owner deleted in Garmin Connect
        self.no_activities = False      # simulate Garmin answering [] by mistake

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        u = urlparse(str(req.url))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path
        self.calls.append(path)
        if path.endswith("/personal-api-key/token"):
            if req.headers.get("authorization") != f"ApiKey {KEY}":
                return httpx.Response(401)
            self.tokens_issued += 1
            tok = make_jwt(time.time() + 86400) + str(self.tokens_issued)
            self.valid_tokens.add(tok)
            return httpx.Response(200, text=tok, headers={"content-type": "text/plain"})
        tok = req.headers.get("authorization", "").removeprefix("Bearer ")
        if self.revoke_next:
            self.revoke_next = False
            self.valid_tokens.clear()
        if tok not in self.valid_tokens:
            return httpx.Response(401)
        if path == "/usersummary-service/usersummary/daily":
            d = q["calendarDate"]
            s = _seed(d)
            bad = d == TODAY.isoformat()
            return httpx.Response(200, json={
                "calendarDate": d, "totalSteps": 8000 + (s % 7) * 500, "totalDistanceMeters": 6400.0,
                "totalKilocalories": 2600.0, "activeKilocalories": 700.0, "restingHeartRate": 58 if bad else 52 + s % 3,
                "minHeartRate": 48, "maxHeartRate": 165, "averageStressLevel": 28, "maxStressLevel": 90,
                "bodyBatteryHighestValue": 85, "bodyBatteryLowestValue": 20, "bodyBatteryMostRecentValue": 45,
                "moderateIntensityMinutes": 20, "vigorousIntensityMinutes": 15, "floorsAscended": 8.2})
        if path == "/sleep-service/sleep/dailySleep":
            d = q["date"]
            if d == "2026-11-20":
                return httpx.Response(200, json={"calendarDate": d, "sleepTimeSeconds": None})
            end_ms = int(dt.datetime.combine(dt.date.fromisoformat(d), dt.time(7), tzinfo=dt.timezone.utc).timestamp() * 1000)
            s = _seed(d)
            # Flat, like the real Personal API: no avgOvernightHrv / restingHeartRate / bodyBatteryChange.
            return httpx.Response(200, json={
                "calendarDate": d, "sleepTimeSeconds": 25200 + (s % 5) * 600, "deepSleepSeconds": 5400,
                "lightSleepSeconds": 14400, "remSleepSeconds": 5400, "awakeSleepSeconds": 900,
                "sleepStartTimestampLocal": end_ms - 7 * 3600_000, "sleepEndTimestampLocal": end_ms,
                "sleepScores": {"overall": {"value": 78, "qualifierKey": "FAIR"}},
                "averageRespirationValue": 14.2, "avgSleepStress": 18.0, "avgHeartRate": 55.0})
        if path.startswith("/hrv-service/hrv/"):
            d = path.rsplit("/", 1)[-1]
            bad = d == TODAY.isoformat()
            return httpx.Response(200, json={"hrvSummary": {
                "calendarDate": d, "lastNightAvg": 42 if bad else round(55 + 6 * math.sin(_seed(d))),
                "weeklyAvg": 54, "status": "BALANCED", "baseline": {"balancedLow": 48, "balancedUpper": 62}}})
        if path == "/wellness-service/wellness/dailyHeartRate":
            base = int(dt.datetime.combine(dt.date.fromisoformat(q["date"]), dt.time(0), tzinfo=dt.timezone.utc).timestamp() * 1000)
            return httpx.Response(200, json={"heartRateValues": [[base + i * 120_000, 60 + i % 30] for i in range(720)]})
        if path == "/activitylist-service/activities/search/activities":
            s, e = dt.date.fromisoformat(q["startDate"]), dt.date.fromisoformat(q["endDate"])
            acts, d = [], s
            while d <= e:
                if d.weekday() in (1, 3, 5):
                    acts.append({"activityId": int(d.strftime("%Y%m%d")), "activityName": "Tennis",
                                 "activityType": {"typeKey": "tennis"}, "startTimeLocal": f"{d} 19:00:00",
                                 "duration": 5400.0, "averageHR": 138.0, "maxHR": 176.0, "calories": 780.0,
                                 "activityTrainingLoad": 110.4, "aerobicTrainingEffect": 3.1,
                                 "hrTimeInZone_1": 600.0, "hrTimeInZone_2": 1500.0, "hrTimeInZone_3": 2100.0,
                                 "hrTimeInZone_4": 1000.0, "hrTimeInZone_5": 200.0})
                d += dt.timedelta(days=1)
            acts = [] if self.no_activities else [x for x in acts if x["activityId"] not in self.deleted]
            start, limit = int(q.get("start", 0)), int(q.get("limit", 100))
            return httpx.Response(200, json=acts[start:start + limit])
        if path.startswith("/weight-service/weight/range/"):
            return httpx.Response(200, json={"dailyWeightSummaries": [
                {"summaryDate": "2026-12-01", "allWeightMetrics": [
                    {"calendarDate": "2026-12-01", "timestampGMT": 1764576000000, "weight": 74500.0, "bodyFat": 16.2}]}]})
        return httpx.Response(404)
