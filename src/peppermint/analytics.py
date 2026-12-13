"""Pure functions that turn raw Garmin JSON into small, model-friendly summaries.

Garmin's responses are large and their shapes drift over time, so every lookup
here is defensive: a missing field becomes None instead of an exception.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from typing import Any, Iterable


# ---------------------------------------------------------------- helpers
def g(d: Any, path: str, default: Any = None) -> Any:
    """Safe nested get: g(x, "a.b.0.c")."""
    cur = d
    for part in path.split("."):
        if cur is None:
            return default
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return default
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return default
    return default if cur is None else cur


def num(x: Any) -> float | None:
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, (int, float)):
        return None if math.isnan(x) else float(x)
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def rnd(x: Any, n: int = 1) -> float | None:
    v = num(x)
    return None if v is None else round(v, n)


def secs_to_h(s: Any) -> float | None:
    v = num(s)
    return None if v is None else round(v / 3600, 2)


def secs_to_min(s: Any) -> float | None:
    v = num(s)
    return None if v is None else round(v / 60, 1)


def local_ms_to_iso(ms: Any) -> str | None:
    """Garmin '*Local' timestamps are epoch-ms already shifted to local wall time."""
    v = num(ms)
    if v is None:
        return None
    return dt.datetime.fromtimestamp(v / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def date_range(start: str, end: str, max_days: int) -> list[str]:
    s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    if e < s:
        s, e = e, s
    n = (e - s).days + 1
    if n > max_days:
        raise ValueError(f"Range is {n} days; the limit for this tool is {max_days}. Narrow start/end.")
    return [(s + dt.timedelta(days=i)).isoformat() for i in range(n)]


def drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def mean(xs: Iterable[float | None]) -> float | None:
    v = [x for x in xs if x is not None]
    return round(statistics.fmean(v), 2) if v else None


def downsample(points: list, n: int) -> list:
    if n <= 0 or len(points) <= n:
        return points
    step = len(points) / n
    return [points[int(i * step)] for i in range(n)]


def bucket_series(pairs: list, minutes: int, value_index: int = 1, valid=lambda v: v is not None) -> list[dict]:
    """[[epoch_ms, value, ...], ...] -> [{time, avg, min, max}] per N-minute bucket (UTC times)."""
    buckets: dict[int, list[float]] = {}
    for p in pairs or []:
        if not isinstance(p, (list, tuple)) or len(p) <= value_index:
            continue
        ts, v = num(p[0]), num(p[value_index])
        if ts is None or v is None or not valid(v):
            continue
        b = int(ts // (minutes * 60_000))
        buckets.setdefault(b, []).append(v)
    out = []
    for b in sorted(buckets):
        vals = buckets[b]
        out.append(
            {
                "time_utc": dt.datetime.fromtimestamp(b * minutes * 60, tz=dt.timezone.utc).strftime("%H:%M"),
                "avg": round(statistics.fmean(vals), 1),
                "min": min(vals),
                "max": max(vals),
            }
        )
    return out


def linear_slope_per_week(values: list[tuple[int, float]]) -> float | None:
    """values: [(day_index, value)] -> slope in units/week (least squares)."""
    if len(values) < 5:
        return None
    xs, ys = [v[0] for v in values], [v[1] for v in values]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in values) / den * 7, 3)


# ---------------------------------------------------------------- daily
def summarize_day(raw: dict | None, date: str) -> dict:
    if not raw:
        return {"date": date, "no_data": True}
    return drop_none(
        {
            "date": date,
            "steps": raw.get("totalSteps"),
            "distance_km": rnd((num(raw.get("totalDistanceMeters")) or 0) / 1000, 2) if raw.get("totalDistanceMeters") else None,
            "calories_total": raw.get("totalKilocalories"),
            "calories_active": raw.get("activeKilocalories"),
            "resting_hr": raw.get("restingHeartRate"),
            "min_hr": raw.get("minHeartRate"),
            "max_hr": raw.get("maxHeartRate"),
            "avg_stress": raw.get("averageStressLevel"),
            "max_stress": raw.get("maxStressLevel"),
            "body_battery_high": raw.get("bodyBatteryHighestValue"),
            "body_battery_low": raw.get("bodyBatteryLowestValue"),
            "body_battery_now": raw.get("bodyBatteryMostRecentValue"),
            "body_battery_charged": raw.get("bodyBatteryChargedValue"),
            "body_battery_drained": raw.get("bodyBatteryDrainedValue"),
            "intensity_min_moderate": raw.get("moderateIntensityMinutes"),
            "intensity_min_vigorous": raw.get("vigorousIntensityMinutes"),
            "floors_up": rnd(raw.get("floorsAscended"), 0),
            "avg_spo2": raw.get("averageSpo2"),
            "lowest_spo2": raw.get("lowestSpo2"),
            "avg_waking_respiration": raw.get("avgWakingRespirationValue"),
            "sleep_hours": secs_to_h(raw.get("sleepingSeconds")),
        }
    )


# ---------------------------------------------------------------- sleep / HRV
def summarize_sleep(raw: dict | None, date: str) -> dict:
    dto = (raw or {}).get("dailySleepDTO") or {}
    if not num(dto.get("sleepTimeSeconds")):
        return {"date": date, "no_data": True}
    return drop_none(
        {
            "date": date,
            "sleep_hours": secs_to_h(dto.get("sleepTimeSeconds")),
            "deep_min": secs_to_min(dto.get("deepSleepSeconds")),
            "light_min": secs_to_min(dto.get("lightSleepSeconds")),
            "rem_min": secs_to_min(dto.get("remSleepSeconds")),
            "awake_min": secs_to_min(dto.get("awakeSleepSeconds")),
            "bedtime": local_ms_to_iso(dto.get("sleepStartTimestampLocal")),
            "wake_time": local_ms_to_iso(dto.get("sleepEndTimestampLocal")),
            "score": g(dto, "sleepScores.overall.value"),
            "quality": g(dto, "sleepScores.overall.qualifierKey"),
            "feedback": dto.get("sleepScoreFeedback"),
            "avg_overnight_hrv": raw.get("avgOvernightHrv"),
            "hrv_status": raw.get("hrvStatus"),
            "resting_hr": raw.get("restingHeartRate"),
            "avg_respiration": dto.get("averageRespirationValue"),
            "avg_spo2": dto.get("averageSpO2Value"),
            "avg_sleep_stress": dto.get("avgSleepStress"),
            "body_battery_change": raw.get("bodyBatteryChange"),
            "restless_moments": raw.get("restlessMomentsCount"),
        }
    )


def summarize_hrv(raw: dict | None, date: str) -> dict:
    s = (raw or {}).get("hrvSummary") or {}
    if not s:
        return {"date": date, "no_data": True}
    return drop_none(
        {
            "date": date,
            "last_night_avg": s.get("lastNightAvg"),
            "last_night_5min_high": s.get("lastNight5MinHigh"),
            "weekly_avg": s.get("weeklyAvg"),
            "status": s.get("status"),
            "baseline_low": g(s, "baseline.balancedLow"),
            "baseline_high": g(s, "baseline.balancedUpper"),
            "feedback": s.get("feedbackPhrase"),
        }
    )


# ---------------------------------------------------------------- activities
ACTIVITY_FIELDS = {
    "activityId": "id",
    "activityName": "name",
    "startTimeLocal": "start_local",
    "averageHR": "avg_hr",
    "maxHR": "max_hr",
    "calories": "calories",
    "activityTrainingLoad": "training_load",
    "aerobicTrainingEffect": "aerobic_te",
    "anaerobicTrainingEffect": "anaerobic_te",
    "trainingEffectLabel": "te_label",
    "elevationGain": "elevation_gain_m",
    "steps": "steps",
    "avgPower": "avg_power_w",
    "normPower": "norm_power_w",
    "averageRunningCadenceInStepsPerMinute": "avg_cadence_spm",
    "vO2MaxValue": "vo2max",
    "totalSets": "total_sets",
    "totalReps": "total_reps",
    "differenceBodyBattery": "body_battery_change",
    "moderateIntensityMinutes": "intensity_min_moderate",
    "vigorousIntensityMinutes": "intensity_min_vigorous",
}


LOAD_NOTE = ("Load is estimated as Banister TRIMP from average HR where Garmin gives none (always, for "
             "Garmin's Personal API and data export). Similar scale to Garmin's load, not the same number; "
             "it undercounts strength work. Tell the user it is an estimate.")


def sport(activity_type: Any) -> str | None:
    """Garmin's type key without version suffixes: 'tennis_v2' -> 'tennis'."""
    if not activity_type:
        return None
    t = str(activity_type).lower()
    while len(t) > 3 and t[-3:-1] == "_v" and t[-1].isdigit():
        t = t[:-3]
    return t


def sport_matches(activity_type: Any, query: str) -> bool:
    """'tennis' matches tennis/tennis_v2 but not table_tennis; 'strength' matches strength_training."""
    t, q = sport(activity_type) or "", sport(query.strip().replace(" ", "_")) or ""
    return bool(q) and (t == q or t.startswith(q + "_"))


def is_very_short(w: dict) -> bool:
    """Under 2 minutes: a workout started by mistake, not training."""
    d = num(w.get("duration_s"))
    return d is not None and d < 120


def month_is_partial(month: str, start: str, end: str) -> bool:
    first = dt.date.fromisoformat(month + "-01")
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return start > first.isoformat() or end < last.isoformat()


def workout_flags(w: dict) -> list[str]:
    """Sessions that are probably not real training, so counts and load can be read with care."""
    flags = []
    d, hr = num(w.get("duration_s")), num(w.get("avg_hr"))
    if is_very_short(w):
        flags.append("very short (<2 min): probably started by mistake; left out of summary counts")
    if d is not None and d > 3 * 3600 and hr is not None and hr < 110 and not is_distance_sport(w.get("type")):
        flags.append("long with low HR: the watch was probably left running; duration and load are inflated")
    return flags


DISTANCE_SPORTS = ("run", "walk", "hik", "cycl", "bik", "rid", "swim", "row", "ski", "paddl")
PACE_SPORTS = ("run", "walk", "hik")


def is_distance_sport(activity_type: Any) -> bool:
    """Distance, pace and moving time mean something for these; for tennis, lifting or
    climbing they are GPS/accelerometer noise (e.g. tennis: 0.2 km, 'moving' 3 of 60 min)."""
    t = str(activity_type or "").lower()
    return any(k in t for k in DISTANCE_SPORTS)


def pace_min_per_km(speed_mps: Any) -> str | None:
    v = num(speed_mps)
    if not v or v <= 0:
        return None
    sec = 1000 / v
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def compact_activity(a: dict) -> dict:
    out: dict[str, Any] = {}
    for k, nk in ACTIVITY_FIELDS.items():
        if a.get(k) is not None:
            out[nk] = rnd(a[k], 1) if isinstance(a[k], float) else a[k]
    out["type"] = g(a, "activityType.typeKey")
    out["duration_min"] = secs_to_min(a.get("duration"))
    if a.get("movingDuration"):
        out["moving_min"] = secs_to_min(a.get("movingDuration"))
    if num(a.get("distance")):
        out["distance_km"] = round(num(a["distance"]) / 1000, 2)
        out["avg_pace_min_km"] = pace_min_per_km(a.get("averageSpeed"))
    zones = [a.get(f"hrTimeInZone_{i}") for i in range(1, 6)]
    if any(z is not None for z in zones):
        out["hr_zone_min"] = [secs_to_min(z) or 0 for z in zones]
    return drop_none(out)


def summarize_stream(details: dict | None, metrics: list[str] | None, points: int) -> dict:
    """get_activity_details -> {available_metrics, columns, rows} downsampled."""
    if not details:
        return {"no_data": True}
    desc = details.get("metricDescriptors") or []
    idx = {d.get("key"): d.get("metricsIndex") for d in desc if d.get("key") is not None}
    available = sorted(idx)
    wanted = metrics or [
        m
        for m in ["sumElapsedDuration", "directHeartRate", "directSpeed", "directElevation", "directPower", "directRunCadence"]
        if m in idx
    ]
    cols = [m for m in wanted if m in idx]
    rows = []
    for item in details.get("activityDetailMetrics") or []:
        vals = item.get("metrics") or []
        row = []
        for m in cols:
            i = idx[m]
            v = vals[i] if isinstance(i, int) and i < len(vals) else None
            row.append(rnd(v, 2))
        rows.append(row)
    total = len(rows)
    rows = downsample(rows, points)
    return {
        "available_metrics": available,
        "columns": cols,
        "rows": rows,
        "total_samples": total,
        "returned_samples": len(rows),
        "note": "directSpeed is m/s; sumElapsedDuration is seconds since start.",
    }


# ---------------------------------------------------------------- training load
TRIMP_K = 1.92  # Banister's weighting (1.67 is the usual value for women)


def banister_trimp(duration_s: Any, avg_hr: Any, rest_hr: Any, max_hr: Any, k: float = TRIMP_K) -> float | None:
    """Banister TRIMP: minutes x HRR x 0.64 x e^(k x HRR), HRR = (avg - rest) / (max - rest).
    Needs only avg HR and duration, so it works for every workout with HR (Garmin's own
    training load is not available through the Personal API or the data export).
    On a similar scale to Garmin's load: 90 min at 60% HRR is about 110."""
    d, a, r, m = num(duration_s), num(avg_hr), num(rest_hr), num(max_hr)
    if None in (d, a, r, m) or d <= 0 or m <= r:
        return None
    hrr = min(1.0, max(0.0, (a - r) / (m - r)))
    return d / 60 * hrr * 0.64 * math.exp(k * hrr)


def estimate_max_hr(max_hrs: Iterable[Any]) -> float | None:
    """Max HR from workout peaks: the 98th percentile, so a few sensor spikes don't set it.
    The age-based value a watch starts with is often far too low for trained people."""
    v = sorted((n for n in (num(x) for x in max_hrs) if n is not None and 120 <= n <= 230), reverse=True)
    if not v:
        return None
    return v[min(len(v) - 1, int(len(v) * 0.02))]


def daily_loads(activities: list[dict]) -> tuple[dict[str, float], int]:
    loads: dict[str, float] = {}
    missing = 0
    for a in activities or []:
        day = str(a.get("startTimeLocal") or "")[:10]
        if not day:
            continue
        load = num(a.get("activityTrainingLoad"))
        if load is None:
            missing += 1
            continue
        loads[day] = loads.get(day, 0.0) + load
    return loads, missing


def pmc(loads: dict[str, float], start: str, end: str) -> list[dict]:
    """Fitness (CTL, 42d EWMA), fatigue (ATL, 7d EWMA), form (TSB = CTL - ATL, from yesterday)."""
    s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    ctl = atl = 0.0
    out = []
    d = s
    while d <= e:
        key = d.isoformat()
        form = ctl - atl  # form going *into* the day
        load = loads.get(key, 0.0)
        ctl += (load - ctl) / 42
        atl += (load - atl) / 7
        out.append(
            {
                "date": key,
                "load": round(load, 1),
                "fitness_ctl": round(ctl, 1),
                "fatigue_atl": round(atl, 1),
                "form_tsb": round(form, 1),
                "acwr": round(atl / ctl, 2) if ctl > 1 else None,
            }
        )
        d += dt.timedelta(days=1)
    return out


def weekly_volume(activities: list[dict]) -> list[dict]:
    weeks: dict[str, dict[str, dict]] = {}
    for a in activities or []:
        day = str(a.get("startTimeLocal") or "")[:10]
        if not day:
            continue
        d = dt.date.fromisoformat(day)
        wk = (d - dt.timedelta(days=d.weekday())).isoformat()
        sport = g(a, "activityType.typeKey", "other")
        w = weeks.setdefault(wk, {}).setdefault(sport, {"count": 0, "hours": 0.0, "km": 0.0, "load": 0.0})
        w["count"] += 1
        w["hours"] += (num(a.get("duration")) or 0) / 3600
        w["km"] += (num(a.get("distance")) or 0) / 1000
        w["load"] += num(a.get("activityTrainingLoad")) or 0
    out = []
    for wk in sorted(weeks):
        sports = {
            s: {k: (round(v, 1) if isinstance(v, float) else v) for k, v in vals.items() if v}
            for s, vals in weeks[wk].items()
        }
        out.append(
            {
                "week_of": wk,
                "total_hours": round(sum(v["hours"] for v in weeks[wk].values()), 1),
                "total_load": round(sum(v["load"] for v in weeks[wk].values()), 0),
                "by_sport": sports,
            }
        )
    return out


# ---------------------------------------------------------------- readiness
FLOORS = {"hrv": 3.0, "rhr": 1.5, "sleep_hours": 0.4}


def _z(x: float | None, series: list[float], floor: float) -> float | None:
    if x is None or len(series) < 7:
        return None
    sd = max(statistics.pstdev(series), floor)
    return (x - statistics.fmean(series)) / sd


def _to_score(z: float | None) -> float | None:
    return None if z is None else max(0.0, min(100.0, 60 + 20 * z))


def compute_readiness(today: dict, history: list[dict], form_tsb: float | None) -> dict:
    """Transparent heuristic readiness, 0-100.

    today/history are summarize_sleep() outputs. Components compare last night
    with your own previous 28 nights (z-scores), plus training form (TSB).
    """
    hist = [h for h in history if not h.get("no_data")]
    hrv_s = [h["avg_overnight_hrv"] for h in hist if num(h.get("avg_overnight_hrv"))]
    rhr_s = [h["resting_hr"] for h in hist if num(h.get("resting_hr"))]
    slp_s = [h["sleep_hours"] for h in hist if num(h.get("sleep_hours"))]

    z_hrv = _z(num(today.get("avg_overnight_hrv")), hrv_s, FLOORS["hrv"])
    z_rhr = _z(num(today.get("resting_hr")), rhr_s, FLOORS["rhr"])
    z_slp = _z(num(today.get("sleep_hours")), slp_s, FLOORS["sleep_hours"])

    comps: dict[str, dict] = {}
    comps["hrv"] = {
        "weight": 0.35,
        "score": _to_score(z_hrv),
        "last_night": today.get("avg_overnight_hrv"),
        "baseline_mean": mean(hrv_s),
        "z": rnd(z_hrv, 2),
        "why": "Higher overnight HRV than your norm = better recovered. baseline_mean is the mean of your "
               "previous 28 nights here, not Garmin's balanced range (get_hrv baseline_low/high).",
    }
    comps["resting_hr"] = {
        "weight": 0.20,
        "score": _to_score(-z_rhr if z_rhr is not None else None),
        "last_night": today.get("resting_hr"),
        "baseline_mean": mean(rhr_s),
        "z": rnd(z_rhr, 2),
        "why": "Resting HR above your norm often means fatigue, illness, alcohol or stress.",
    }
    sleep_score = num(today.get("score"))
    slp = _to_score(z_slp)
    if sleep_score is not None:
        slp = sleep_score if slp is None else 0.5 * slp + 0.5 * sleep_score
    comps["sleep"] = {
        "weight": 0.30,
        "score": slp,
        "hours": today.get("sleep_hours"),
        "garmin_sleep_score": today.get("score"),
        "baseline_hours": mean(slp_s),
        "z_hours": rnd(z_slp, 2),
        "why": "Blend of Garmin sleep score and duration vs your norm.",
    }
    comps["training_form"] = {
        "weight": 0.15,
        "score": None if form_tsb is None else max(0.0, min(100.0, 60 + 2 * form_tsb)),
        "form_tsb": form_tsb,
        "why": "Form = fitness - fatigue. Very negative = carrying a lot of recent load.",
        "load_note": LOAD_NOTE,
    }

    used = {k: c for k, c in comps.items() if c["score"] is not None}
    if not used.keys() & {"hrv", "resting_hr", "sleep"}:  # training form alone says nothing about recovery
        return {"score": None, "note": "Not enough data (need last night's sleep + ~7 prior nights).", "components": comps}
    total_w = sum(c["weight"] for c in used.values())
    score = round(sum(c["score"] * c["weight"] for c in used.values()) / total_w)
    for c in comps.values():
        if c["score"] is not None:
            c["score"] = round(c["score"])
    label = (
        "ready to push" if score >= 75 else "normal training" if score >= 55 else "keep it easy" if score >= 40 else "rest / recover"
    )
    flags = []
    if z_hrv is not None and z_hrv <= -1.5:
        flags.append("HRV well below your norm")
    if z_rhr is not None and z_rhr >= 1.5:
        flags.append("resting HR well above your norm")
    if num(today.get("sleep_hours")) is not None and num(today["sleep_hours"]) < 6:
        flags.append("short sleep (<6h)")
    if form_tsb is not None and form_tsb < -25:
        flags.append("high accumulated training fatigue")
    return {
        "score": score,
        "label": label,
        "flags": flags,
        "components": comps,
        "baseline_nights": len(hist),
        "method": "Heuristic, not medical advice: weighted z-scores vs your own last 28 nights.",
    }


# ---------------------------------------------------------------- trends
def trend(series: list[tuple[str, float | None]]) -> dict:
    pts = [(d, num(v)) for d, v in series]
    valid = [(i, v) for i, (_, v) in enumerate(pts) if v is not None]
    vals = [v for _, v in valid]
    last7 = [v for _, v in pts[-7:] if v is not None]
    last28 = [v for _, v in pts[-28:] if v is not None]
    return {
        "points": [{"date": d, "value": rnd(v, 2)} for d, v in pts],
        "n_days_with_data": len(vals),
        "mean": mean(vals),
        "min": min(vals) if vals else None,
        "max": max(vals) if vals else None,
        "avg_last_7d": mean(last7),
        "avg_last_28d": mean(last28),
        "slope_per_week": linear_slope_per_week(valid),
    }
