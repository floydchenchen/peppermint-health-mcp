"""Import history from a Garmin "Export Your Data" zip (Garmin Connect → Account → Data
Management → Export Your Data). The zip is read in place; nothing is extracted.

    peppermint import-garmin-export ~/Downloads/<uuid>_1.zip

What is read (everything else in the zip is ignored):

    DI-Connect-Aggregator/UDSFile_*.json              -> daily
    DI-Connect-Wellness/*_sleepData.json              -> sleep
    DI-Connect-Wellness/*_healthStatusData.json       -> hrv, plus overnight SpO2 on sleep
    DI-Connect-Fitness/*_summarizedActivities.json    -> workout
    DI-Connect-Wellness/*_userBioMetrics.json         -> body (weight)

Units differ from the Personal API, checked against the same activities pulled live:
durations and HR zones in ms, distance in cm, calories in kJ, speed in 0.1 m/s.
The export's HR zone 6 is folded into zone 5, as the API reports it. Resting HR is
currentDayRestingHeartRate (the export's restingHeartRate is a different number).
HRV: only the nightly average is taken. The export's status (IN_RANGE/BELOW/ABOVE, one
night against a typical range) and its range limits do not mean the same as the API's
weekly BALANCED/UNBALANCED status and baseline, so they are left out.
The export has no training load or training-effect numbers, as with the Personal API.

Rows are tagged source="garmin". Rows already in the store (from the live API) are kept
as they are: the import only fills days and activities that are missing.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
import zipfile
from pathlib import Path
from typing import Any, Iterator

from .analytics import num
from .store import KEYS, Store

SOURCE = "garmin"


# ---------------------------------------------------------------- helpers
def _records(z: zipfile.ZipFile, pattern: str) -> Iterator[dict]:
    for name in sorted(n for n in z.namelist() if fnmatch.fnmatch(n, pattern)):
        data = json.loads(z.read(name))
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict):
                yield item


def _iso(s: str | None) -> dt.datetime | None:
    """'2026-08-29T04:00:00.0' -> naive datetime."""
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s))
    except ValueError:
        try:
            return dt.datetime.fromisoformat(str(s).split(".")[0])
        except ValueError:
            return None


def _ms_naive(ms: Any) -> dt.datetime | None:
    v = num(ms)
    return dt.datetime.fromtimestamp(v / 1000, tz=dt.timezone.utc).replace(tzinfo=None) if v is not None else None


def _div(v: Any, by: float, digits: int = 1) -> float | None:
    n = num(v)
    return round(n / by, digits) if n is not None else None


def _pos(v: Any) -> float | None:
    n = num(v)
    return None if n is None or n < 0 else n  # Garmin uses -1/-2 for "no data"


# ---------------------------------------------------------------- mappers
def map_uds(u: dict) -> dict | None:
    d = u.get("calendarDate")
    if not d:
        return None
    stress = {a.get("type"): a for a in (u.get("allDayStress") or {}).get("aggregatorList") or []}
    bb = {s.get("bodyBatteryStatType"): s.get("statsValue")
          for s in (u.get("bodyBattery") or {}).get("bodyBatteryStatList") or []}
    row = {
        "source": SOURCE, "date": d,
        "steps": u.get("totalSteps"), "distance_m": u.get("totalDistanceMeters"),
        "calories_total": u.get("totalKilocalories"), "calories_active": u.get("activeKilocalories"),
        "resting_hr": u.get("currentDayRestingHeartRate") or u.get("restingHeartRate"), "min_hr": u.get("minHeartRate"), "max_hr": u.get("maxHeartRate"),
        "avg_stress": _pos(stress.get("TOTAL", {}).get("averageStressLevel")),
        "max_stress": _pos(stress.get("TOTAL", {}).get("maxStressLevel")),
        "body_battery_high": bb.get("HIGHEST"), "body_battery_low": bb.get("LOWEST"),
        "body_battery_now": bb.get("MOSTRECENT"),
        "intensity_min_moderate": u.get("moderateIntensityMinutes"),
        "intensity_min_vigorous": u.get("vigorousIntensityMinutes"),
        "floors_up": _div(u.get("floorsAscendedInMeters"), 3.048, 2),  # Garmin counts 10 ft per floor
        "avg_respiration": (u.get("respiration") or {}).get("avgWakingRespirationValue"),
    }
    return row if any(v is not None for k, v in row.items() if k not in ("source", "date")) else None


def utc_offsets(uds: list[dict]) -> dict[str, dt.timedelta]:
    """Local-minus-UTC offset for each day, from the daily summary's wellness window."""
    out = {}
    for u in uds:
        loc, gmt = _iso(u.get("wellnessStartTimeLocal")), _iso(u.get("wellnessStartTimeGmt"))
        if u.get("calendarDate") and loc and gmt:
            out[u["calendarDate"]] = loc - gmt
    return out


def _offset_for(d: str, offsets: dict[str, dt.timedelta]) -> dt.timedelta:
    if d in offsets:
        return offsets[d]
    earlier = [k for k in offsets if k <= d]
    return offsets[max(earlier)] if earlier else (offsets[min(offsets)] if offsets else dt.timedelta(0))


def map_sleep(s: dict, offsets: dict[str, dt.timedelta]) -> dict | None:
    d = s.get("calendarDate")
    stages = [num(s.get(k)) for k in ("deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds")]
    if not d or not any(stages):
        return None
    stages = [x or 0 for x in stages]  # the export leaves out a stage with no time in it
    off = _offset_for(d, offsets)
    local = lambda k: (t + off).strftime("%Y-%m-%d %H:%M") if (t := _iso(s.get(k))) else None
    return {
        "source": SOURCE, "date": d,
        "bedtime": local("sleepStartTimestampGMT"), "wake_time": local("sleepEndTimestampGMT"),
        "sleep_s": sum(stages),
        "deep_s": stages[0], "light_s": stages[1], "rem_s": stages[2], "awake_s": s.get("awakeSleepSeconds"),
        "score": (s.get("sleepScores") or {}).get("overallScore"),
        "avg_respiration": s.get("averageRespiration"), "avg_sleep_stress": s.get("avgSleepStress"),
    }


def map_health_status(h: dict) -> tuple[dict | None, dict | None]:
    """-> (hrv row, partial sleep row with overnight SpO2)."""
    d = h.get("calendarDate")
    m = {x.get("type"): x for x in h.get("metrics") or [] if isinstance(x, dict)}
    hrv = m.get("HRV") or {}
    hrv_row = None
    if d and hrv.get("value") is not None:
        hrv_row = {"source": SOURCE, "date": d, "last_night_avg": hrv.get("value")}
    spo2 = (m.get("SPO2") or {}).get("value")
    return hrv_row, ({"source": SOURCE, "date": d, "avg_spo2": spo2} if d and spo2 is not None else None)


def map_activity(a: dict) -> dict | None:
    aid = a.get("activityId")
    start = _ms_naive(a.get("startTimeLocal"))  # local wall time stored as if it were UTC
    if aid is None or start is None:
        return None
    zones = [_div(a.get(f"hrTimeInZone_{i}"), 1000) for i in range(1, 6)]
    if num(a.get("hrTimeInZone_6")):
        zones[4] = round((zones[4] or 0) + num(a["hrTimeInZone_6"]) / 1000, 1)
    extra = {k: a.get(k) for k in ("vO2MaxValue", "avgPower", "normPower", "totalSets", "totalReps",
                                    "differenceBodyBattery", "trainingEffectLabel", "moderateIntensityMinutes",
                                    "vigorousIntensityMinutes", "steps") if a.get(k) is not None}
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    speed = num(a.get("avgSpeed"))
    return {
        "source": SOURCE, "source_id": str(aid), "type": a.get("activityType"), "name": a.get("name"),
        "start_local": s, "date": s[:10],
        "duration_s": _div(a.get("duration"), 1000), "moving_s": _div(a.get("movingDuration"), 1000),
        "distance_m": _div(a.get("distance"), 100),
        "avg_hr": a.get("avgHr"), "max_hr": a.get("maxHr"), "calories": _div(a.get("calories"), 4.184, 0),
        "elevation_gain_m": _div(a.get("elevationGain"), 100),
        "avg_speed_mps": round(speed * 10, 3) if speed is not None else None,
        "hr_zones_s": zones if any(z is not None for z in zones) else None,
        "extra": extra or None,
    }


def map_weight(b: dict) -> dict | None:
    w = b.get("weight")
    if not isinstance(w, dict) or num(w.get("weight")) is None:
        return None
    raw_ts = str(w.get("timestampGMT") or "")
    whole, _, frac = raw_ts.partition(".")
    gmt = _iso(whole)
    local = _iso((b.get("metaData") or {}).get("calendarDate"))
    if gmt is None:
        return None
    # The fraction is milliseconds without zero padding ("54.4" = 54 s 4 ms). Matching the
    # live API's timestampGMT exactly keeps one row per weigh-in.
    ms = int(frac) if frac.isdigit() else 0
    ts = int(gmt.replace(tzinfo=dt.timezone.utc).timestamp()) * 1000 + ms
    return {"source": SOURCE, "ts": str(ts), "date": (local or gmt).date().isoformat(),
            "weight_kg": round(num(w["weight"]) / 1000, 2)}


# ---------------------------------------------------------------- import
def _missing(store: Store, table: str, rows: list[dict]) -> list[dict]:
    """Keep only rows whose key is not already stored for this source."""
    keys = KEYS[table]
    have = {tuple(str(r[k]) for k in keys)
            for r in store._rows(f"SELECT {','.join(keys)} FROM {table} WHERE source=?", (SOURCE,))}
    out, seen = [], set()
    for r in rows:
        k = tuple(str(r[c]) for c in keys)
        if k not in have and k not in seen:
            seen.add(k)
            out.append(r)
    return out


def import_garmin_export(store: Store, path: Path | str) -> dict[str, Any]:
    with zipfile.ZipFile(Path(path).expanduser()) as z:
        uds = list(_records(z, "DI_CONNECT/DI-Connect-Aggregator/UDSFile_*.json"))
        sleeps = list(_records(z, "DI_CONNECT/DI-Connect-Wellness/*_sleepData.json"))
        health = list(_records(z, "DI_CONNECT/DI-Connect-Wellness/*_healthStatusData.json"))
        acts = [a for blk in _records(z, "DI_CONNECT/DI-Connect-Fitness/*_summarizedActivities.json")
                for a in blk.get("summarizedActivitiesExport") or [] if isinstance(a, dict)]
        bio = list(_records(z, "DI_CONNECT/DI-Connect-Wellness/*_userBioMetrics.json"))
    if not (uds or sleeps or acts):
        raise ValueError(f"{path} does not look like a Garmin data export (no DI_CONNECT files found).")

    offsets = utc_offsets(uds)
    sleep_rows = {r["date"]: r for r in (map_sleep(s, offsets) for s in sleeps) if r}
    hrv_rows = []
    for h in health:
        hrv_row, spo2 = map_health_status(h)
        if hrv_row:
            hrv_rows.append(hrv_row)
        if spo2 and spo2["date"] in sleep_rows:
            sleep_rows[spo2["date"]]["avg_spo2"] = spo2["avg_spo2"]

    tables = {
        "daily": [r for r in map(map_uds, uds) if r],
        "sleep": list(sleep_rows.values()),
        "hrv": hrv_rows,
        "workout": [r for r in map(map_activity, acts) if r],
        "body": [r for r in map(map_weight, bio) if r],
    }
    counts: dict[str, Any] = {}
    for table, rows in tables.items():
        new = _missing(store, table, rows)
        store.upsert(table, new)
        counts[table] = len(new)
        if len(new) < len(rows):
            counts[f"{table}_already_there"] = len(rows) - len(new)
    for a in acts:
        if a.get("activityId") is not None:
            store.put_raw(SOURCE, "export_activity", str(a["activityId"]), a)
    dates = [r["date"] for r in tables["daily"]] or [r["date"] for r in tables["sleep"]]
    if dates:
        counts["range"] = f"{min(dates)}..{max(dates)}"
    return counts
