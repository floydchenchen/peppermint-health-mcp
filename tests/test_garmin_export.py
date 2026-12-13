"""Garmin "Export Your Data" zip import. The fixture zip is built here with made-up values
in the export's real shapes and units (ms, cm, kJ, 0.1 m/s; GMT times + a UDS local window)."""

import json
import zipfile

import pytest

from peppermint.importers_garmin_export import import_garmin_export

from .conftest import call
from .test_core import backfill

W = "DI_CONNECT/DI-Connect-Wellness/"


def _uds(d, rhr):
    return {"calendarDate": d, "totalSteps": 9000, "totalDistanceMeters": 7000, "totalKilocalories": 2500.0,
            "activeKilocalories": 600.0, "restingHeartRate": 60, "currentDayRestingHeartRate": rhr,
            "minHeartRate": 47, "maxHeartRate": 150, "moderateIntensityMinutes": 10, "vigorousIntensityMinutes": 5,
            "floorsAscendedInMeters": 30.48,
            "wellnessStartTimeGmt": f"{d}T05:00:00.0", "wellnessStartTimeLocal": f"{d}T00:00:00.0",  # UTC-5
            "allDayStress": {"aggregatorList": [{"type": "TOTAL", "averageStressLevel": 30, "maxStressLevel": 95},
                                                {"type": "ASLEEP", "averageStressLevel": 12, "maxStressLevel": 40}]},
            "bodyBattery": {"bodyBatteryStatList": [{"bodyBatteryStatType": "HIGHEST", "statsValue": 90},
                                                    {"bodyBatteryStatType": "LOWEST", "statsValue": 15},
                                                    {"bodyBatteryStatType": "MOSTRECENT", "statsValue": 40}]},
            "respiration": {"avgWakingRespirationValue": 14.0}}


def make_export(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DI_CONNECT/DI-Connect-Aggregator/UDSFile_2024-04-01_2024-04-03.json", json.dumps(
            [_uds("2024-04-01", 51), _uds("2024-04-02", 52), {"calendarDate": "2024-04-03"}]))
        z.writestr(W + "2024-04-01_2024-04-03_1_sleepData.json", json.dumps([
            {"calendarDate": "2024-04-02", "sleepStartTimestampGMT": "2024-04-02T04:30:00.0",
             "sleepEndTimestampGMT": "2024-04-02T12:00:00.0", "deepSleepSeconds": 5400, "lightSleepSeconds": 16200,
             "awakeSleepSeconds": 600, "averageRespiration": 14.6, "avgSleepStress": 13.5,
             "sleepScores": {"overallScore": 81}},  # no REM key: the export drops zero stages
            {"napList": [], "retro": False}]))
        z.writestr(W + "2024-04-01_2024-04-03_1_healthStatusData.json", json.dumps([
            {"calendarDate": "2024-04-02", "metrics": [
                {"type": "HRV", "value": 61.0, "status": "IN_RANGE", "baselineLowerLimit": 40, "baselineUpperLimit": 70},
                {"type": "SPO2", "value": 95.0}]}]))
        z.writestr("DI_CONNECT/DI-Connect-Fitness/me_1_summarizedActivities.json", json.dumps([
            {"summarizedActivitiesExport": [
                {"activityId": 111, "name": "Evening run", "activityType": "running",
                 "startTimeLocal": 1712001600000.0,  # 2024-04-01 20:00 local, stored as if UTC
                 "duration": 1800000.0, "movingDuration": 1750000.0, "distance": 500000.0,
                 "avgHr": 150.0, "maxHr": 175.0, "calories": 1673.6, "elevationGain": 4200.0, "avgSpeed": 0.2778,
                 "hrTimeInZone_1": 60000.0, "hrTimeInZone_2": 300000.0, "hrTimeInZone_3": 900000.0,
                 "hrTimeInZone_4": 400000.0, "hrTimeInZone_5": 100000.0, "hrTimeInZone_6": 40000.0}]}]))
        z.writestr(W + "1_userBioMetrics.json", json.dumps([
            {"metaData": {"calendarDate": "2024-04-01T07:10:00.4"},
             "weight": {"weight": 74500.0, "timestampGMT": "2024-04-01T12:10:00.4"}},
            {"metaData": {"calendarDate": "2024-04-02T07:10:00.0"}, "height": 180}]))


@pytest.fixture
def export_zip(tmp_path):
    p = tmp_path / "export.zip"
    make_export(p)
    return p


def test_import_maps_units_and_fields(app, export_zip):
    out = import_garmin_export(app.store, export_zip)
    assert out == {"daily": 2, "sleep": 1, "hrv": 1, "workout": 1, "body": 1, "range": "2024-04-01..2024-04-02"}

    day = app.store.merged_by_date("daily", "2024-04-01", "2024-04-01")["2024-04-01"]
    assert day["resting_hr"] == 51  # currentDayRestingHeartRate, not restingHeartRate
    assert day["avg_stress"] == 30 and day["body_battery_high"] == 90 and day["floors_up"] == 10

    night = app.service.sleep("2024-04-02", "2024-04-02")["nights"][0]
    assert night["bedtime"] == "2024-04-01 23:30" and night["wake_time"] == "2024-04-02 07:00"  # GMT -> local
    assert night["sleep_hours"] == 6.0 and night["rem_min"] == 0 and night["score"] == 81
    assert night["hrv_avg"] == 61 and night["resting_hr"] == 52 and night["avg_spo2"] == 95

    hrv = app.store.merged_by_date("hrv", "2024-04-02", "2024-04-02")["2024-04-02"]
    assert hrv["last_night_avg"] == 61 and hrv.get("status") is None  # export status means something else

    w = app.service.workouts("2024-04-01", "2024-04-01")["workouts"][0]
    assert w["start_local"] == "2024-04-01 20:00:00" and w["type"] == "running"
    row = app.store.workouts("2024-04-01", "2024-04-01")[0]
    assert row["duration_s"] == 1800 and row["distance_m"] == 5000 and row["calories"] == 400
    assert row["elevation_gain_m"] == 42 and abs(row["avg_speed_mps"] - 2.778) < 0.001
    assert row["hr_zones_s"] == [60, 300, 900, 400, 140]  # zone 6 folded into 5

    body = app.store.body("2024-04-01", "2024-04-01")[0]
    assert body["weight_kg"] == 74.5 and body["ts"] == "1711973400004"  # ".4" = 4 ms, as the API keys it


def test_import_keeps_live_rows_and_is_repeatable(app, export_zip, tmp_path):
    backfill(app, 3)  # live API rows for 2026-12-10..12
    live_day = app.store.merged_by_date("daily", "2026-12-12", "2026-12-12")["2026-12-12"]
    p = tmp_path / "overlap.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("DI_CONNECT/DI-Connect-Aggregator/UDSFile_x.json",
                   json.dumps([_uds("2026-12-12", 99), _uds("2026-12-01", 50)]))
    assert import_garmin_export(app.store, p) == {"daily": 1, "daily_already_there": 1,
                                                  "sleep": 0, "hrv": 0, "workout": 0, "body": 0,
                                                  "range": "2026-12-01..2026-12-12"}
    assert app.store.merged_by_date("daily", "2026-12-12", "2026-12-12")["2026-12-12"]["resting_hr"] == live_day["resting_hr"]
    assert import_garmin_export(app.store, export_zip)["daily"] == 2
    assert import_garmin_export(app.store, export_zip)["daily"] == 0  # second run adds nothing


def test_import_feeds_the_tools(app, export_zip):
    from peppermint.server import build_server

    import_garmin_export(app.store, export_zip)
    mcp, _ = build_server(app)
    w = call(mcp, "list_workouts", start="2024-04-01", end="2024-04-02")
    assert w["summary"]["count"] == 1 and w["workouts"][0]["type"] == "running"


def test_not_an_export(app, tmp_path):
    p = tmp_path / "other.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("hello.txt", "hi")
    with pytest.raises(ValueError, match="Garmin data export"):
        import_garmin_export(app.store, p)
