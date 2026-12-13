"""Garmin Connect *Personal* API (official, for your own data; launched Oct 2026).

Auth:  your Personal API key (made in Garmin Connect settings, valid up to 1 year)
       -> POST token endpoint -> a 24 h JWT (plain text, no refresh token).
Data:  pull only. Paths mirror Garmin Connect's own API (see docs/garmin-personal-api.md).

Response shapes are parsed defensively and every raw response is also kept in the
`raw` table, so mappings can be fixed later and re-run without calling Garmin again.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import threading
import time
from typing import Any, Callable

import httpx

from ..analytics import g, num

log = logging.getLogger(__name__)

SOURCE = "garmin"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
MIN_INTERVAL_S = 0.6  # be polite: at most ~100 requests/min
RETRY_SCALE = 1.0     # back-off multiplier (tests set 0)


class GarminPersonalError(RuntimeError):
    pass


def _jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError, TypeError):
        return None


class GarminPersonalClient:
    def __init__(
        self,
        api_key: str,
        is_cn: bool = False,
        token_cache: Callable[[], dict] | None = None,
        save_token: Callable[[dict], None] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.api_key = api_key.strip()
        self.base = "https://personal.connectapi.garmin." + ("cn" if is_cn else "com")
        self._load_cache = token_cache or (lambda: {})
        self._save_cache = save_token or (lambda d: None)
        self._http = httpx.Client(base_url=self.base, timeout=30, transport=transport)
        self._lock = threading.Lock()
        self._last = 0.0
        c = self._load_cache() or {}
        self._token: str | None = c.get("token")
        self._exp: float = c.get("exp") or 0

    # ---------------- token
    def _exchange(self) -> None:
        r = self._http.post(TOKEN_PATH, headers={"Authorization": f"ApiKey {self.api_key}"})
        if r.status_code in (401, 403):
            raise GarminPersonalError(
                "Garmin rejected the Personal API key (expired or revoked?). Make a new key in Garmin Connect "
                "settings and run: peppermint garmin set-key"
            )
        r.raise_for_status()
        token = r.text.strip().strip('"')
        if token.startswith("{"):
            j = json.loads(token)
            token = j.get("access_token") or j.get("token") or ""
        self._token = token
        self._exp = _jwt_exp(token) or time.time() + 23 * 3600
        self._save_cache({"token": token, "exp": self._exp})

    def _ensure_token(self) -> str:
        if not self._token or time.time() > self._exp - 3600:  # refresh with an hour to spare
            self._exchange()
        return self._token  # type: ignore[return-value]

    # ---------------- requests
    def get(self, path: str, params: dict | None = None) -> Any:
        """GET a Personal API path. Returns parsed JSON, or None for 404/204/empty."""
        with self._lock:
            for attempt in range(4):
                wait = MIN_INTERVAL_S - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
                try:
                    r = self._http.get(path, params={k: v for k, v in (params or {}).items() if v is not None},
                                       headers={"Authorization": f"Bearer {self._ensure_token()}", "Accept": "application/json"})
                except httpx.TransportError as e:  # timeouts, dropped connections: transient, like a 5xx
                    log.warning("Garmin %s: %s (attempt %d)", path, type(e).__name__, attempt + 1)
                    time.sleep(min(60, 5 * 2**attempt) * RETRY_SCALE)
                    continue
                if r.status_code == 401 and attempt == 0:
                    self._token = None  # token revoked early: exchange once more
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(min(60, 5 * 2**attempt) * RETRY_SCALE)
                    continue
                if r.status_code in (204, 404):
                    return None
                if r.status_code == 400:
                    raise GarminPersonalError(f"Garmin said 400 for {path} (range too long?)")
                if r.status_code in (401, 403):
                    raise GarminPersonalError(f"Garmin refused {path} (HTTP {r.status_code}).")
                r.raise_for_status()
                if not r.content:
                    return None
                ctype = r.headers.get("content-type", "")
                return r.json() if "json" in ctype or r.content[:1] in (b"{", b"[") else r.content
            raise GarminPersonalError(f"Garmin kept failing for {path}; try again later.")

    # ---------------- endpoints
    def daily_summary(self, d: str):
        return self.get("/usersummary-service/usersummary/daily", {"calendarDate": d})

    def sleep(self, d: str):
        return self.get("/sleep-service/sleep/dailySleep", {"date": d})

    def hrv(self, d: str):
        return self.get(f"/hrv-service/hrv/{d}")

    def heart_rate(self, d: str):
        return self.get("/wellness-service/wellness/dailyHeartRate", {"date": d})

    def activities(self, start: str, end: str, page: int = 100) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            batch = self.get("/activitylist-service/activities/search/activities",
                             {"startDate": start, "endDate": end, "start": offset, "limit": page}) or []
            if isinstance(batch, dict):
                batch = batch.get("activityList") or batch.get("activities") or []
            out.extend(batch)
            if len(batch) < page:
                return out
            offset += page

    def weight(self, start: str, end: str):
        return self.get(f"/weight-service/weight/range/{start}/{end}", {"includeAll": "true"})

    def vo2max(self, start: str, end: str):
        return self.get(f"/metrics-service/metrics/maxmet/daily/{start}/{end}")


# =================================================================== mapping
def _ms_to_local(ms: Any) -> str | None:
    v = num(ms)
    if v is None:
        return None
    return dt.datetime.fromtimestamp(v / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def map_daily(raw: dict | None, d: str) -> dict | None:
    if not isinstance(raw, dict) or not raw:
        return None
    row = {
        "source": SOURCE, "date": d,
        "steps": raw.get("totalSteps"), "distance_m": raw.get("totalDistanceMeters"),
        "calories_total": raw.get("totalKilocalories"), "calories_active": raw.get("activeKilocalories"),
        "resting_hr": raw.get("restingHeartRate"), "min_hr": raw.get("minHeartRate"), "max_hr": raw.get("maxHeartRate"),
        "avg_stress": _pos(raw.get("averageStressLevel")), "max_stress": _pos(raw.get("maxStressLevel")),
        "body_battery_high": raw.get("bodyBatteryHighestValue"), "body_battery_low": raw.get("bodyBatteryLowestValue"),
        "body_battery_now": raw.get("bodyBatteryMostRecentValue"),
        "intensity_min_moderate": raw.get("moderateIntensityMinutes"),
        "intensity_min_vigorous": raw.get("vigorousIntensityMinutes"),
        "floors_up": raw.get("floorsAscended"), "avg_spo2": raw.get("averageSpo2"), "lowest_spo2": raw.get("lowestSpo2"),
        "avg_respiration": raw.get("avgWakingRespirationValue"),
    }
    return row if any(v is not None for k, v in row.items() if k not in ("source", "date")) else None


def _pos(v):
    n = num(v)
    return None if n is None or n < 0 else n  # Garmin uses -1/-2 for "no data"


def map_sleep(raw: dict | None, d: str) -> dict | None:
    """The Personal API returns the flat shape (verified Dec 2026). It has no overnight HRV,
    resting HR, SpO2 or body-battery change: the service fills HRV and resting HR from the
    hrv and daily tables. The wrapped Connect shape {dailySleepDTO, avgOvernightHrv, ...}
    is still accepted for imports."""
    if not isinstance(raw, dict):
        return None
    dto = raw.get("dailySleepDTO") or raw
    if not num(dto.get("sleepTimeSeconds")):
        return None
    return {
        "source": SOURCE, "date": d,
        "bedtime": _ms_to_local(dto.get("sleepStartTimestampLocal")),
        "wake_time": _ms_to_local(dto.get("sleepEndTimestampLocal")),
        "sleep_s": dto.get("sleepTimeSeconds"), "deep_s": dto.get("deepSleepSeconds"),
        "light_s": dto.get("lightSleepSeconds"), "rem_s": dto.get("remSleepSeconds"), "awake_s": dto.get("awakeSleepSeconds"),
        "score": g(dto, "sleepScores.overall.value"), "quality": g(dto, "sleepScores.overall.qualifierKey"),
        "hrv_avg": raw.get("avgOvernightHrv") or dto.get("avgOvernightHrv"),
        "resting_hr": raw.get("restingHeartRate") or dto.get("restingHeartRate"),
        "avg_respiration": dto.get("averageRespirationValue"), "avg_spo2": dto.get("averageSpO2Value"),
        "avg_sleep_stress": dto.get("avgSleepStress"),
        "body_battery_change": raw.get("bodyBatteryChange") or dto.get("bodyBatteryChange"),
    }


def map_hrv(raw: dict | None, d: str) -> dict | None:
    s = (raw or {}).get("hrvSummary") if isinstance(raw, dict) else None
    if not s:
        return None
    return {
        "source": SOURCE, "date": d,
        "last_night_avg": s.get("lastNightAvg"), "last_night_5min_high": s.get("lastNight5MinHigh"),
        "weekly_avg": s.get("weeklyAvg"), "status": s.get("status"),
        "baseline_low": g(s, "baseline.balancedLow"), "baseline_high": g(s, "baseline.balancedUpper"),
    }


def map_activity(a: dict) -> dict | None:
    aid = a.get("activityId")
    start = a.get("startTimeLocal")
    if aid is None or not start:
        return None
    start = str(start).replace("T", " ")[:19]
    zones = [num(a.get(f"hrTimeInZone_{i}")) for i in range(1, 6)]
    extra = {k: a.get(k) for k in ("vO2MaxValue", "avgPower", "normPower", "averageRunningCadenceInStepsPerMinute",
                                    "totalSets", "totalReps", "differenceBodyBattery", "trainingEffectLabel",
                                    "moderateIntensityMinutes", "vigorousIntensityMinutes", "steps") if a.get(k) is not None}
    return {
        "source": SOURCE, "source_id": str(aid),
        "type": g(a, "activityType.typeKey") or g(a, "activityTypeDTO.typeKey"),
        "name": a.get("activityName"), "start_local": start, "date": start[:10],
        "duration_s": a.get("duration"), "moving_s": a.get("movingDuration"), "distance_m": a.get("distance"),
        "avg_hr": a.get("averageHR"), "max_hr": a.get("maxHR"), "calories": a.get("calories"),
        "training_load": a.get("activityTrainingLoad"),
        "aerobic_te": a.get("aerobicTrainingEffect"), "anaerobic_te": a.get("anaerobicTrainingEffect"),
        "elevation_gain_m": a.get("elevationGain"), "avg_speed_mps": a.get("averageSpeed"),
        "hr_zones_s": zones if any(z is not None for z in zones) else None,
        "extra": extra or None,
    }


def map_weight(raw: Any) -> list[dict]:
    """Handles both {dailyWeightSummaries:[{allWeightMetrics:[...]}]} and {dateWeightList:[...]}."""
    items: list[dict] = []
    if isinstance(raw, dict):
        for day in raw.get("dailyWeightSummaries") or []:
            items.extend(day.get("allWeightMetrics") or ([day["latestWeight"]] if day.get("latestWeight") else []))
        items.extend(raw.get("dateWeightList") or [])
    elif isinstance(raw, list):
        items = raw
    rows = []
    for w in items:
        grams = num(w.get("weight"))
        ts = w.get("timestampGMT") or w.get("date") or w.get("samplePk") or w.get("calendarDate")
        date = w.get("calendarDate") or (str(_ms_to_local(ts))[:10] if num(ts) else None)
        if grams is None or not date:
            continue
        rows.append({
            "source": SOURCE, "ts": str(ts), "date": date,
            "weight_kg": round(grams / 1000, 2),
            "body_fat_pct": w.get("bodyFat"), "bmi": w.get("bmi"),
            "muscle_mass_kg": round(num(w["muscleMass"]) / 1000, 2) if num(w.get("muscleMass")) else None,
            "bone_mass_kg": round(num(w["boneMass"]) / 1000, 2) if num(w.get("boneMass")) else None,
            "body_water_pct": w.get("bodyWater"),
        })
    return rows


def map_heart_rate(raw: Any) -> list[tuple[int, float]]:
    vals = (raw or {}).get("heartRateValues") if isinstance(raw, dict) else None
    return [(int(p[0]), float(p[1])) for p in vals or [] if isinstance(p, list) and len(p) >= 2 and p[1] is not None]


# =================================================================== sync
def date_list(start: dt.date, end: dt.date) -> list[str]:
    return [(start + dt.timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


class GarminPersonalSync:
    """Pulls Garmin into the store. Recent days are always re-pulled (they keep changing
    as the watch syncs); older days are pulled once."""

    RECENT_DAYS = 3

    def __init__(self, client: GarminPersonalClient, store, today: Callable[[], dt.date]):
        self.c = client
        self.store = store
        self.today = today

    def sync_days(self, start: dt.date, end: dt.date, intraday: bool = False) -> dict:
        counts = {"daily": 0, "sleep": 0, "hrv": 0, "workout": 0, "workout_removed": 0, "body": 0,
                  "hr_samples": 0, "errors": 0}
        for d in date_list(start, end):
            for kind, fetch, mapper, table in (
                ("daily", self.c.daily_summary, map_daily, "daily"),
                ("sleep", self.c.sleep, map_sleep, "sleep"),
                ("hrv", self.c.hrv, map_hrv, "hrv"),
            ):
                try:
                    raw = fetch(d)
                except GarminPersonalError as e:
                    if "key" in str(e):
                        raise
                    log.warning("%s %s: %s", kind, d, e)
                    counts["errors"] += 1
                    continue
                if raw is not None:
                    self.store.put_raw(SOURCE, kind, d, raw)
                row = mapper(raw, d)
                if row:
                    counts[table] += self.store.upsert(table, [row])
            if intraday:
                try:
                    pts = map_heart_rate(self.c.heart_rate(d))
                    counts["hr_samples"] += self.store.put_samples(SOURCE, "heart_rate", pts)
                except GarminPersonalError as e:
                    log.warning("heart rate %s: %s", d, e)
        # range endpoints, 30-day windows
        s = start
        while s <= end:
            e = min(end, s + dt.timedelta(days=29))
            try:
                acts = self.c.activities(s.isoformat(), e.isoformat())
                for a in acts:
                    self.store.put_raw(SOURCE, "activity", str(a.get("activityId")), a)
                counts["workout"] += self.store.upsert("workout", [r for r in map(map_activity, acts) if r])
                counts["workout_removed"] += self._drop_deleted(s.isoformat(), e.isoformat(), acts)
                w = self.c.weight(s.isoformat(), e.isoformat())
                counts["body"] += self.store.upsert("body", map_weight(w))
            except GarminPersonalError as err:
                if "key" in str(err):
                    raise
                log.warning("range %s..%s: %s", s, e, err)
                counts["errors"] += 1
            s = e + dt.timedelta(days=1)
        return counts

    def _drop_deleted(self, start: str, end: str, acts: list[dict]) -> int:
        """Workouts the owner deleted or merged in Garmin Connect (often after a wrong
        auto-detection) must go here too, or counts and load stay too high. Guard: an empty
        list while we hold workouts for those days looks like a Garmin hiccup, not a purge."""
        keep = {str(a.get("activityId")) for a in acts if a.get("activityId") is not None}
        if not keep and self.store.workouts(start, end, SOURCE, include_duplicates=True):
            log.warning("Garmin returned no activities for %s..%s but we have some; not removing any", start, end)
            return 0
        gone = self.store.remove_workouts_not_in(SOURCE, start, end, keep)
        if gone:
            log.info("removed %d workout(s) no longer in Garmin: %s", len(gone), ", ".join(gone))
        return len(gone)

    def sync_recent(self) -> dict:
        """The routine job: last few days + any gap since the previous successful sync."""
        today = self.today()
        last_ok = self.store.get_state(SOURCE, "last_full_day")
        start = today - dt.timedelta(days=self.RECENT_DAYS - 1)
        if last_ok:
            start = min(start, dt.date.fromisoformat(last_ok))
        start = max(start, today - dt.timedelta(days=30))  # a long outage is a backfill job, not this
        counts = self.sync_days(start, today, intraday=True)
        self.store.set_state(SOURCE, "last_full_day", (today - dt.timedelta(days=self.RECENT_DAYS)).isoformat())
        self.store.set_state(SOURCE, "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
        self.store.set_state(SOURCE, "last_counts", counts)
        return counts
