"""A broken sync must never be silent: Claude, the dashboard and the owner all hear about it."""

import datetime as dt

from peppermint import alerts
from peppermint.server import build_server

from .conftest import call
from .test_core import backfill


def test_fresh_data_has_no_warning(app):
    backfill(app, 3)
    assert app.service.freshness()["warning"] is None
    mcp, _ = build_server(app)
    assert "data_warning" not in call(mcp, "get_daily_overview")


def test_stale_sync_warns_in_every_tool_and_coverage(app):
    backfill(app, 3)
    old = (dt.datetime.now() - dt.timedelta(hours=7)).isoformat(timespec="seconds")
    app.store.set_state("garmin", "last_sync", old)
    mcp, _ = build_server(app)
    for name, args in [("get_daily_overview", {}), ("get_readiness", {}), ("list_workouts", {})]:
        w = call(mcp, name, **args)["data_warning"]
        assert w.startswith("Data may be out of date") and "7 hours ago" in w
    assert app.service.coverage()["freshness"]["hours_since_sync"] >= 7


def test_key_expiry_and_sync_errors_are_in_the_warning(app):
    backfill(app, 3)
    app.store.set_state("garmin", "key_expires", "2026-12-20")  # 8 days after the fake's today
    app.store.set_state("garmin", "last_error", "2026-12-12 09:00 Garmin rejected the Personal API key")
    w = app.service.freshness()["warning"]
    assert "expires in 8 days" in w and "rejected the Personal API key" in w


def test_alert_after_three_failures_once_then_on_recovery(app, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "notify", lambda s, title, msg: sent.append(title) or ["test"])
    good = app.settings.read_secrets()["garmin_personal_api_key"]
    app.settings.update_secrets(garmin_personal_api_key="wrong", garmin_token=None)
    for _ in range(5):
        app.runner.run_once()
    assert sent == ["Peppermint: Garmin sync is failing"]  # once, not every 30 minutes
    app.settings.update_secrets(garmin_personal_api_key=good, garmin_token=None)
    app.runner.run_once()
    assert sent[-1] == "Peppermint: Garmin sync works again"
    assert app.store.get_state("garmin", "fail_streak") == 0


def test_key_expiry_alert_fires_once_per_mark(app, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "notify", lambda s, title, msg: sent.append(msg) or ["test"])
    app.settings.update_config(garmin_key_expires="2026-12-19")  # 7 days left
    app.runner.run_once()
    app.runner.run_once()
    assert len(sent) == 1 and "expires in 7 days" in sent[0]


def test_dashboard_shows_the_banner(app):
    from starlette.testclient import TestClient

    from peppermint.auth import hash_password
    from peppermint.server import http_app

    app.settings.update_secrets(password_hash=hash_password("pw for the banner test"))
    mcp, _ = build_server(app)  # never synced -> warning
    with TestClient(http_app(mcp, "127.0.0.1", None), base_url="http://127.0.0.1") as c:
        c.post("/app/login", data={"password": "pw for the banner test", "next": "/app"})
        page = c.get("/app").text
        assert 'class="banner" role="alert"' in page and "never synced" in page


def test_alerts_respect_the_off_switch(app, monkeypatch):
    monkeypatch.setenv("PEPPERMINT_ALERTS", "0")
    assert alerts.notify(app.settings, "t", "m") == []


def test_one_failed_sync_with_fresh_data_is_not_a_warning(app):
    backfill(app, 3)
    app.store.set_state("garmin", "last_error", "2026-12-12 20:14 The read operation timed out")
    app.store.set_state("garmin", "fail_streak", 1)
    assert app.service.freshness()["warning"] is None
    app.store.set_state("garmin", "fail_streak", 2)
    assert "timed out" in app.service.freshness()["warning"]


def test_timeouts_are_retried(app, fake):
    import httpx

    real = fake.handle
    state = {"n": 0}

    def flaky(req):
        if req.url.path == "/usersummary-service/usersummary/daily" and state["n"] < 2:
            state["n"] += 1
            raise httpx.ReadTimeout("The read operation timed out", request=req)
        return real(req)

    app.runner.transport = httpx.MockTransport(flaky)  # the client is built from this on every run
    out = app.runner.run_once()
    assert isinstance(out["garmin"], dict) and out["garmin"]["errors"] == 0 and state["n"] == 2
