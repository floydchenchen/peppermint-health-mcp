"""Convert athletedata MCP responses into Peppermint store rows (one-time migration).

athletedata is only reachable through its MCP tools, so the migration is driven from a
Claude session: call `get_sleep` / `garmin_get_activities` page by page, save each JSON
response to a folder, then run:

    peppermint import-athletedata FOLDER

Rows are tagged source="garmin" (that is where athletedata got them), so they merge
with, and are overwritten by, the same days synced live from Garmin later.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .store import Store

SOURCE = "garmin"


def _hhmm_to_local(date: str, hhmm: str | None, is_bedtime: bool) -> str | None:
    """athletedata gives clock times only; the night belongs to the evening before `date`."""
    if not hhmm:
        return None
    h, m = (int(x) for x in hhmm.split(":"))
    d = dt.date.fromisoformat(date)
    if is_bedtime and h >= 12:  # fell asleep before midnight -> previous calendar day
        d -= dt.timedelta(days=1)
    return f"{d.isoformat()} {h:02d}:{m:02d}"


def sleep_rows(resp: dict) -> list[dict]:
    out = []
    for n in resp.get("nights") or []:
        d = n.get("date")
        if not d or not n.get("asleep_min"):
            continue
        mins = lambda k: n[k] * 60 if n.get(k) is not None else None
        out.append({
            "source": SOURCE, "date": d,
            "bedtime": _hhmm_to_local(d, n.get("bedtime"), True), "wake_time": _hhmm_to_local(d, n.get("wake_time"), False),
            "sleep_s": mins("asleep_min"), "deep_s": mins("deep_min"), "light_s": mins("light_min"),
            "rem_s": mins("rem_min"), "awake_s": mins("awake_min"),
            "score": n.get("score"), "quality": (n.get("score_factors") or {}).get("overall"),
            "hrv_avg": n.get("sleep_hrv_ms") or n.get("hrv_ms"), "resting_hr": n.get("resting_hr"),
            "avg_respiration": n.get("respiratory_rate"), "avg_spo2": n.get("spo2_avg"),
        })
    return out


TYPE_MAP = {"STRENGTH_TRAINING": "strength_training", "INDOOR_CLIMBING": "indoor_climbing", "RUNNING": "running",
            "TENNIS": "tennis", "CYCLING": "cycling", "WALKING": "walking", "HIKING": "hiking"}


def activity_rows(resp: dict | list) -> list[dict]:
    acts = resp.get("activities", []) if isinstance(resp, dict) else resp
    out = []
    for a in acts or []:
        aid = a.get("activityId") or a.get("summaryId")
        st, off = a.get("startTimeInSeconds"), a.get("startTimeOffsetInSeconds") or 0
        if aid is None or st is None:
            continue
        local = dt.datetime.fromtimestamp(st + off, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        typ = str(a.get("activityType") or "")
        out.append({
            "source": SOURCE, "source_id": str(aid), "type": TYPE_MAP.get(typ, typ.lower() or None),
            "name": a.get("activityName"), "start_local": local, "date": a.get("local_date") or local[:10],
            "duration_s": a.get("durationInSeconds"), "distance_m": a.get("distanceInMeters"),
            "avg_hr": a.get("averageHeartRateInBeatsPerMinute"), "max_hr": a.get("maxHeartRateInBeatsPerMinute"),
            "calories": a.get("activeKilocalories"), "elevation_gain_m": a.get("totalElevationGainInMeters"),
            "avg_speed_mps": a.get("averageSpeedInMetersPerSecond"),
            "extra": {"device": a.get("deviceName"), "steps": a.get("steps"), "imported_from": "athletedata"},
        })
    return out


def import_folder(store: Store, folder: Path | str) -> dict[str, int]:
    counts = {"sleep": 0, "workout": 0, "files": 0}
    for f in sorted(Path(folder).glob("*.json")):
        data = json.loads(f.read_text())
        counts["files"] += 1
        if isinstance(data, dict) and "nights" in data:
            counts["sleep"] += store.upsert("sleep", sleep_rows(data))
        else:
            counts["workout"] += store.upsert("workout", activity_rows(data))
    return counts
