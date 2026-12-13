import asyncio
import datetime as dt
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from peppermint.importers import import_jsonl
from peppermint.server import build_server
from peppermint.sources.garmin_personal import map_weight

from .conftest import call
from .fake_personal_api import TODAY


def backfill(app, days=40):
    return app.runner.backfill(TODAY - dt.timedelta(days=days - 1), TODAY)


def test_token_exchange_cache_and_retry(app, fake):
    backfill(app, 2)
    assert fake.tokens_issued == 1  # one token reused for all calls
    assert app.settings.read_secrets()["garmin_token"]["token"]  # cached for the next process
    fake.revoke_next = True  # Garmin drops the token early -> one re-exchange, no error
    backfill(app, 1)
    assert fake.tokens_issued == 2


def test_bad_key_message(app, fake):
    app.settings.update_secrets(garmin_personal_api_key="wrong", garmin_token=None)
    res = app.runner.run_once()
    assert "rejected the Personal API key" in res["garmin"]
    assert "rejected" in app.store.get_state("garmin", "last_error")


def test_sync_fills_store(app):
    counts = backfill(app, 30)
    assert counts["daily"] == 30 and counts["sleep"] == 29  # 2026-11-20 had no sleep
    assert counts["workout"] == 13 and counts["body"] == 1
    cov = {(c["table"], c["source"]): c for c in app.service.coverage()["tables"]}
    assert cov[("daily", "garmin")]["rows"] == 30


def test_sync_recent_and_intraday(app):
    out = app.runner.run_once()
    assert out["garmin"]["daily"] == 3 and out["garmin"]["hr_samples"] == 3 * 720
    hr = app.service.intraday_heart_rate("2026-12-11", 60)
    assert len(hr["heart_rate"]) == 24


def test_sleep_fills_hrv_and_resting_hr_from_other_tables(app):
    backfill(app, 3)
    night = app.service.sleep("2026-12-12", "2026-12-12")["nights"][0]
    assert night["hrv_avg"] == 42 and night["resting_hr"] == 58  # from hrv + daily, not the sleep response
    row = app.store.merged_by_date("sleep", "2026-12-12", "2026-12-12")["2026-12-12"]
    assert row.get("hrv_avg") is None and row.get("resting_hr") is None and row["avg_sleep_stress"] == 18.0


def test_readiness_flags_bad_night(app):
    backfill(app, 40)
    mcp, _ = build_server(app)
    r = call(mcp, "get_readiness")
    assert r["score"] is not None and r["score"] < 60
    assert "HRV well below your norm" in r["flags"] and "resting HR well above your norm" in r["flags"]
    assert r["baseline_nights"] == 27


def test_readiness_without_data_is_none(app):
    mcp, _ = build_server(app)
    assert call(mcp, "get_readiness")["score"] is None


def test_overview_sleep_load_trend(app):
    backfill(app, 60)
    mcp, _ = build_server(app)
    o = call(mcp, "get_daily_overview")
    assert o["day"]["intensity_minutes"] == 50 and o["workouts"][0]["type"] == "tennis"
    assert o["last_night_sleep"]["bedtime"] == "2026-12-12 00:00"
    s = call(mcp, "get_sleep", start="2026-11-18", end="2026-11-22")
    assert s["nights"][2] == {"date": "2026-11-20", "no_data": True}
    t = call(mcp, "get_training_load")
    assert len(t["daily"]) == 28 and t["today"]["fitness_ctl"] > 0
    assert t["weekly_volume"][-1]["by_sport"]["tennis"]["count"] >= 1
    tr = call(mcp, "get_trend", metric="resting_hr", days=14)
    assert len(tr["points"]) == 14 and tr["avg_last_7d"] is not None
    c = call(mcp, "compare_periods", metric="steps", a_start="2026-11-01", a_end="2026-11-15",
             b_start="2026-11-16", b_end="2026-11-30")
    assert c["period_a"]["days_with_data"] == 15 and c["change_b_minus_a"] is not None
    b = call(mcp, "get_body_composition")
    assert b["measurements"][0]["weight_kg"] == 74.5


def test_merge_priority_and_workout_dedupe(app):
    backfill(app, 7)
    st = app.store
    # Apple Health has the same tennis match (2 min later, slightly shorter) + a walk Garmin missed,
    # and steps on a day Garmin has none for a field.
    st.upsert("workout", [
        {"source": "apple_health", "source_id": "a1", "type": "tennis", "start_local": "2026-12-10 19:02:00",
         "date": "2026-12-10", "duration_s": 5300},
        {"source": "apple_health", "source_id": "a2", "type": "walking", "start_local": "2026-12-10 08:00:00",
         "date": "2026-12-10", "duration_s": 1800},
    ])
    st.upsert("daily", [{"source": "apple_health", "date": "2026-12-10", "steps": 1, "avg_spo2": 97}])
    mcp, _ = build_server(app)
    w = call(mcp, "list_workouts", start="2026-12-10", end="2026-12-10")
    assert w["summary"]["count"] == 2
    tennis = [x for x in w["workouts"] if x["type"] == "tennis"][0]
    assert tennis["source"] == "garmin" and tennis["also_from"] == ["apple_health"]
    d = call(mcp, "get_daily_metrics", start="2026-12-10", end="2026-12-10")["days"][0]
    assert d["steps"] > 1  # garmin wins
    assert d["avg_spo2"] == 97 and d["sources"] == ["garmin", "apple_health"]  # gap filled from apple
    only_apple = call(mcp, "list_workouts", start="2026-12-10", end="2026-12-10", source="apple_health")
    assert only_apple["summary"]["count"] == 2


def test_resync_is_idempotent(app):
    backfill(app, 5)
    backfill(app, 5)
    assert app.store._rows("SELECT COUNT(*) n FROM daily")[0]["n"] == 5


def test_import_jsonl(app, tmp_path):
    f = tmp_path / "h.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in [
        {"table": "daily", "row": {"source": "garmin", "date": "2023-01-01", "steps": 1234, "resting_hr": 50}},
        {"table": "sleep", "row": {"source": "garmin", "date": "2023-01-01", "sleep_s": 27000, "hrv_avg": 60}},
        {"table": "workout", "row": {"source": "garmin", "source_id": "9", "type": "running", "start_local": "2023-01-01 07:00:00", "duration_s": 1800, "training_load": 80}},
        {"table": "nope", "row": {}},
        "not json",
    ]))
    out = import_jsonl(app.store, f)
    assert out == {"daily": 1, "sleep": 1, "workout": 1, "skipped_lines": 2}
    assert app.service.sleep("2023-01-01", "2023-01-01")["nights"][0]["hrv_avg"] == 60
    assert app.service.workouts("2023-01-01", "2023-01-01")["workouts"][0]["training_load"] == 80


def test_errors_are_readable(app):
    mcp, _ = build_server(app)
    with pytest.raises(ToolError, match="limit here is 400"):
        asyncio.run(mcp.call_tool("get_sleep", {"start": "2020-01-01", "end": "2026-12-12"}))
    with pytest.raises(ToolError, match="Unknown metric"):
        asyncio.run(mcp.call_tool("get_trend", {"metric": "vibes"}))
    with pytest.raises(ToolError, match="absolute API path"):
        asyncio.run(mcp.call_tool("garmin_raw", {"path": "https://evil.example/x"}))


def test_garmin_raw(app):
    mcp, _ = build_server(app)
    out = call(mcp, "garmin_raw", path="/hrv-service/hrv/2026-12-10")
    assert "BALANCED" in out["json"]


def test_weight_shapes():
    flat = map_weight({"dateWeightList": [{"calendarDate": "2026-01-02", "date": 1, "weight": 80000.0}]})
    assert flat[0]["weight_kg"] == 80.0


def test_athletedata_import(app, tmp_path):
    from peppermint.importers_athletedata import import_folder

    (tmp_path / "ad").mkdir()
    (tmp_path / "ad" / "sleep.json").write_text(json.dumps({"nights": [
        {"date": "2026-12-11", "bedtime": "02:11", "wake_time": "09:00", "asleep_min": 408, "deep_min": 67,
         "light_min": 293, "rem_min": 48, "awake_min": 1, "score": 74, "score_factors": {"overall": "fair"},
         "respiratory_rate": 14.8, "hrv_ms": 45, "resting_hr": 59},
        {"date": "2026-12-10", "bedtime": "23:45", "wake_time": "07:31", "asleep_min": 398}]}))
    (tmp_path / "ad" / "acts.json").write_text(json.dumps({"activities": [
        {"activityId": 25367921357, "activityName": "Strength", "activityType": "STRENGTH_TRAINING",
         "durationInSeconds": 3600, "activeKilocalories": 418, "startTimeInSeconds": 1797036024,
         "startTimeOffsetInSeconds": -18000, "maxHeartRateInBeatsPerMinute": 166,
         "averageHeartRateInBeatsPerMinute": 123, "local_date": "2026-12-11"}]}))
    assert import_folder(app.store, tmp_path / "ad") == {"sleep": 2, "workout": 1, "files": 2}
    n = app.service.sleep("2026-12-10", "2026-12-11")["nights"]
    assert n[0]["bedtime"] == "2026-12-09 23:45" and n[1]["bedtime"] == "2026-12-11 02:11"
    assert n[1]["hrv_avg"] == 45 and n[1]["sleep_hours"] == 6.8
    w = app.service.workouts("2026-12-11", "2026-12-11")["workouts"][0]
    assert w["type"] == "strength_training" and w["start_local"].startswith("2026-12-11")


def test_workout_view_hides_noise_for_non_distance_sports(app):
    app.store.upsert("workout", [
        {"source": "garmin", "source_id": "t", "type": "tennis_v2", "start_local": "2026-12-08 21:00:00", "date": "2026-12-08",
         "duration_s": 3520, "moving_s": 204, "distance_m": 190, "avg_speed_mps": 0.055},
        {"source": "garmin", "source_id": "r", "type": "running", "start_local": "2026-12-09 07:00:00", "date": "2026-12-09",
         "duration_s": 1800, "moving_s": 1780, "distance_m": 6000, "avg_speed_mps": 3.333},
    ])
    w = {x["type"]: x for x in app.service.workouts("2026-12-08", "2026-12-09")["workouts"]}
    assert not {"distance_km", "avg_pace_min_km", "moving_min"} & w["tennis"].keys()
    assert w["running"]["distance_km"] == 6 and w["running"]["avg_pace_min_km"] == "5:00" and w["running"]["moving_min"]


def test_backfill_records_sync_state_and_key_expiry(app):
    app.settings.update_config(garmin_key_expires="2027-12-12")
    backfill(app, 2)
    g = app.service.coverage()["garmin"]
    assert g["last_sync"] and g["key_expires"] == "2027-12-12" and g["last_counts"]["daily"] == 2


def test_body_view_is_clean(app):
    app.store.upsert("body", [{"source": "garmin", "ts": "1796488854004", "date": "2026-12-05",
                               "weight_kg": 70.03, "bmi": 22.103899943830086}])
    m = app.service.body("2026-12-01", "2026-12-12")["measurements"][0]
    assert m == {"source": "garmin", "date": "2026-12-05", "weight_kg": 70.03, "bmi": 22.1}


def _w(sid, type_, date, mins, hr=130):
    return {"source": "garmin", "source_id": sid, "type": type_, "start_local": f"{date} 18:00:00", "date": date,
            "duration_s": mins * 60, "avg_hr": hr}


def test_list_workouts_sport_match_summary_and_flags(app):
    app.store.upsert("workout", [
        _w("t1", "tennis_v2", "2025-01-10", 90), _w("t2", "tennis_v2", "2026-06-10", 80),
        _w("tt", "table_tennis", "2026-03-08", 45), _w("s", "strength_training", "2026-06-11", 60),
        _w("oops", "tennis_v2", "2026-07-17", 0.1),                 # started by mistake
        _w("left", "tennis_v2", "2026-07-18", 336, hr=104),         # watch left running
    ])
    r = app.service.workouts("2024-12-13", "2026-12-12", "tennis", limit=2)  # ~2 years in one call
    s = r["summary"]
    assert s["count"] == 3 and s["left_out_very_short"] == 1  # the misclick is out of every count
    assert s["sports_in_range"]["tennis"] == 3 and s["sports_in_range"]["table_tennis"] == 1
    assert [f["id"] for f in s["flagged"]] == ["garmin:left"] and s["without_flagged"]["count"] == 2
    assert s["by_month"]["2026-06"]["count"] == 1 and "partial_month" not in s["by_month"]["2026-06"]
    assert s["by_month"]["2026-07"]["count"] == 1
    assert [w["id"] for w in r["workouts"]] == ["garmin:left", "garmin:t2"]  # newest first
    assert "most recent 2 of 3" in r["workouts_note"] and "left running" in r["workouts"][0]["flags"][0]
    assert app.service.workouts("2024-12-13", "2026-12-12", "strength")["summary"]["count"] == 1
    assert app.service.workouts("2024-12-13", "2026-12-12", "tennis", limit=0)["workouts"] == []
    assert app.service.workouts("2025-01-05", "2025-01-31", "tennis")["summary"]["by_month"]["2025-01"]["partial_month"]


def test_training_load_weeks_show_gaps_and_partial_weeks(app):
    app.store.upsert("workout", [_w("a", "tennis_v2", "2026-11-03", 60), _w("b", "tennis_v2", "2026-11-25", 60)])
    t = app.service.training_load("2026-11-04", "2026-11-30")
    weeks = {w["week_of"]: w for w in t["weekly_volume"]}
    assert list(weeks) == ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30"]
    assert weeks["2026-11-09"]["total_load"] == 0 and weeks["2026-11-02"]["partial_week"] == "5 of 7 days in range"
    assert "partial_week" not in weeks["2026-11-23"] and "undercounts strength" in t["load_method"]["about"]
    long = app.service.training_load("2026-06-01", "2026-11-30")
    assert "daily" not in long and len(long["weekly_form"]) <= 27 and long["form_note"]


def test_readiness_notes_training_already_done_today(app):
    backfill(app, 30)
    app.store.upsert("workout", [_w("today", "strength_training", "2026-12-12", 70)])
    r = app.service.readiness(None)
    t = r["already_trained_today"]
    assert any(x.startswith("strength_training 70") for x in t["workouts"]) and t["load"] > 0
    assert "load_note" in r["components"]["training_form"]
    assert "load_note" in app.service.daily_overview(None)["training_form"]
    assert "estimated" in app.service.compare_periods("training_load", "2026-11-01", "2026-11-15",
                                                      "2026-11-16", "2026-11-30")["note"]


def test_launchd_plist_runs_http_serve_from_this_python(app):
    import sys

    from peppermint.launchd import LABEL, build_plist

    p = build_plist(app.settings, 8765)
    assert p["Label"] == LABEL and p["KeepAlive"] and p["RunAtLoad"]
    assert p["ProgramArguments"][:3] == [sys.executable, "-m", "peppermint.cli"]
    assert p["ProgramArguments"][3:] == ["serve", "--transport", "http", "--host", "127.0.0.1", "--port", "8765"]
    assert p["EnvironmentVariables"]["PEPPERMINT_HOME"] == str(app.settings.home)
    assert p["StandardOutPath"].endswith("logs/server.log")


def test_service_install_refuses_without_password(app, monkeypatch):
    import sys

    from peppermint import launchd

    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="set-password"):
        launchd.install(app.settings, 8765, "https://example.ts.net")


def test_workouts_deleted_in_garmin_are_removed_on_resync(app, fake):
    backfill(app, 7)
    ids = {w["source_id"] for w in app.store.workouts("2026-12-06", "2026-12-12")}
    assert len(ids) == 3  # Tue/Thu/Sat tennis in the fake
    gone = min(ids)
    fake.deleted.add(int(gone))  # the owner deletes a wrongly detected session in Garmin Connect
    out = backfill(app, 7)
    assert out["workout_removed"] == 1
    assert gone not in {w["source_id"] for w in app.store.workouts("2026-12-06", "2026-12-12")}
    assert not app.store._rows("SELECT 1 FROM raw WHERE kind='activity' AND key=?", (gone,))


def test_an_empty_activity_list_does_not_wipe_workouts(app, fake):
    backfill(app, 7)
    fake.no_activities = True  # Garmin hiccup: 200 with []
    assert backfill(app, 7)["workout_removed"] == 0
    assert len(app.store.workouts("2026-12-06", "2026-12-12")) == 3
