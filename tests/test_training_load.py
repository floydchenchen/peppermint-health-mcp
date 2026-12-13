"""Training load when Garmin gives none (the Personal API and the data export never do)."""

import pytest

from peppermint.analytics import banister_trimp, estimate_max_hr
from peppermint.server import App, build_server

from .conftest import call
from .fake_personal_api import TODAY


def test_banister_trimp_values():
    # 90 min at 60% heart-rate reserve: 90 * 0.6 * 0.64 * e^(1.92*0.6) ~= 109
    assert banister_trimp(5400, 134, 50, 190) == pytest.approx(109.3, abs=0.1)
    assert banister_trimp(5400, 40, 50, 190) == 0  # below resting HR -> no load, not negative
    assert banister_trimp(5400, 250, 50, 190) == pytest.approx(90 * 0.64 * 6.821, rel=1e-3)  # capped at HRR 1
    assert banister_trimp(None, 134, 50, 190) is None
    assert banister_trimp(5400, 134, 50, None) is None


def test_estimate_max_hr_ignores_spikes():
    peaks = [180 + i % 20 for i in range(200)] + [219, 219, 240, 90]  # two sensor spikes, two impossible values
    assert estimate_max_hr(peaks) == 199
    assert estimate_max_hr([175, 181]) == 181
    assert estimate_max_hr([]) is None


def _add(app, sid, date, avg_hr, load=None):
    app.store.upsert("workout", [{"source": "garmin", "source_id": sid, "type": "tennis_v2", "date": date,
                                  "start_local": f"{date} 18:00:00", "duration_s": 5400, "avg_hr": avg_hr,
                                  "max_hr": 190, "training_load": load}])
    app.store.upsert("daily", [{"source": "garmin", "date": date, "resting_hr": 50}])


def test_loads_estimated_when_garmin_has_none(app):
    for i in range(1, 29):
        _add(app, str(i), f"2026-11-{i:02d}", 134)
    _add(app, "g", "2026-12-12", 134, load=150)
    mcp, _ = build_server(app)
    t = call(mcp, "get_training_load")
    m = t["load_method"]
    assert m["hr_trimp"] == 14 and m["garmin"] == 1 and t["workouts_without_load"] == 0
    assert m["max_hr_used"] == 190 and "estimated" in m["max_hr_from"]
    assert t["today"]["fitness_ctl"] > 20  # no longer zero without Garmin loads
    w = {x["id"]: x for x in call(mcp, "list_workouts", start="2026-11-28", end="2026-12-12")["workouts"]}
    assert w["garmin:28"]["training_load"] == 109 and w["garmin:28"]["training_load_source"] == "hr_trimp"
    assert w["garmin:g"]["training_load"] == 150 and w["garmin:g"]["training_load_source"] == "garmin"
    r = call(mcp, "get_readiness")
    assert r["components"]["training_form"]["form_tsb"] != 0


def test_max_hr_setting_overrides_estimate(app, monkeypatch):
    _add(app, "1", "2026-12-11", 134)
    monkeypatch.setenv("PEPPERMINT_MAX_HR", "206")
    app.settings = type(app.settings).load()
    app2 = App(app.settings, today=lambda: TODAY)
    basis = app2.service.load_basis()
    assert basis["max_hr"] == 206 and "set by you" in basis["max_hr_from"]
    w = app2.service.workouts("2026-12-11", "2026-12-11")["workouts"][0]
    assert w["training_load"] == round(banister_trimp(5400, 134, 50, 206))


def test_form_is_the_same_whatever_range_is_asked(app):
    for i in range(0, 300, 2):  # long history, so a short warm-up would visibly change CTL
        d = TODAY.toordinal() - i
        import datetime as dt
        _add(app, f"h{i}", dt.date.fromordinal(d).isoformat(), 140)
    s = app.service
    today = TODAY.isoformat()
    a = s.training_load(None, None)["today"]
    b = s.training_load("2026-06-01", today)["today"]
    c = s.pmc(today, today)[-1]
    assert a == b == c
    assert s.readiness(None)["components"]["training_form"]["form_tsb"] == c["form_tsb"]
