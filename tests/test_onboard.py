"""peppermint init and doctor: a new owner gets from an empty folder to working data, and
doctor names what is broken and how to fix it."""

import os
import plistlib

import pytest

from peppermint import alerts, doctor, launchd, onboard
from peppermint.config import Settings
from peppermint.server import App

from .fake_personal_api import KEY, TODAY, FakePersonalAPI


class Scripted(onboard.IO):
    """Answers prompts from a list, in order, and fails on any prompt it did not expect."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.out: list[str] = []
        self.prompts: list[str] = []

    def _next(self, prompt):
        self.prompts.append(prompt)
        assert self.answers, f"unexpected prompt: {prompt}"
        return self.answers.pop(0)

    def say(self, msg=""):
        self.out.append(msg)

    def ask(self, prompt, default=""):
        v = self._next(prompt)
        return v if v is not None else default

    def yes(self, prompt, default=True):
        v = self._next(prompt)
        return default if v is None else v

    def secret(self, prompt):
        return self._next(prompt)

    @property
    def text(self):
        return "\n".join(self.out)


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPPERMINT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PEPPERMINT_SYNC_MINUTES", "0")
    monkeypatch.setenv("PEPPERMINT_ALERTS", "0")
    monkeypatch.delenv("PEPPERMINT_TIMEZONE", raising=False)
    monkeypatch.delenv("PEPPERMINT_PUBLIC_URL", raising=False)
    monkeypatch.setattr(launchd, "plist_path", lambda: tmp_path / "agent.plist")  # never the real service
    import peppermint.sources.garmin_personal as gp

    monkeypatch.setattr(gp, "MIN_INTERVAL_S", 0)
    monkeypatch.setattr(gp, "RETRY_SCALE", 0)
    return Settings.load()


def no_net(url, timeout=8):
    return 0


def test_init_from_empty_folder_local_only(fresh):
    api = FakePersonalAPI()
    io = Scripted([
        "Europe/London",          # timezone
        KEY, "2027-12-12",        # Garmin key + expiry
        "",                       # no export zip
        True,                     # pull 90 days
        False,                    # no remote access
        False,                    # no Telegram
    ])
    checks = onboard.run(fresh, io, make_app=lambda s: App(s, today=lambda: TODAY, garmin_transport=api.transport()),
                         garmin_transport=api.transport(), get=no_net, mac=False)
    assert fresh.read_config()["timezone"] == "Europe/London"
    assert fresh.read_config()["garmin_key_expires"] == "2027-12-12"
    assert fresh.read_secrets()["garmin_personal_api_key"] == KEY
    assert not io.answers, "every scripted answer was used"
    by = {c.name: c for c in checks}
    assert by["Garmin key"].status == doctor.OK
    assert by["History"].status == doctor.OK and "90 days" in by["History"].detail
    assert by["Sync"].status == doctor.OK
    assert by["Public address"].status == doctor.WARN
    assert "Pull the last 90 days" in " ".join(io.prompts)
    assert "Connectors" not in io.text  # no connector instructions without a working public address


def test_init_again_skips_finished_steps(fresh):
    api = FakePersonalAPI()
    mk = lambda s: App(s, today=lambda: TODAY, garmin_transport=api.transport())  # noqa: E731
    onboard.run(fresh, Scripted(["UTC", KEY, "", "", True, False, False]), make_app=mk,
                garmin_transport=api.transport(), get=no_net, mac=False)
    io = Scripted([False, False])  # only: remote? phone?
    onboard.run(fresh, io, make_app=mk, garmin_transport=api.transport(), get=no_net, mac=False)
    assert "✓ saved, and Garmin accepts it" in io.text
    assert not any("key" in p.lower() for p in io.prompts)
    assert not any("Pull the last" in p for p in io.prompts)  # history is already there


def test_bad_key_is_not_saved_and_init_moves_on(fresh):
    api = FakePersonalAPI()
    io = Scripted(["UTC", "wrong-key", "", "", "", False, False])  # bad key, then Enter = skip
    checks = onboard.run(fresh, io, make_app=lambda s: App(s, today=lambda: TODAY, garmin_transport=api.transport()),
                         garmin_transport=api.transport(), get=no_net, mac=False)
    assert "rejected" in io.text
    assert "garmin_personal_api_key" not in fresh.read_secrets()
    by = {c.name: c for c in checks}
    assert by["Garmin key"].status == doctor.FAIL and by["Garmin key"].fix == "peppermint garmin set-key"


def test_password_retries_and_is_stored_hashed(fresh):
    io = Scripted(["short", "long-enough-pw", "different-pw!", "long-enough-pw", "long-enough-pw"])
    assert onboard.set_password(fresh, io)
    h = fresh.read_secrets()["password_hash"]
    assert "long-enough-pw" not in h
    assert "Too short" in io.text and "don't match" in io.text


def test_telegram_setup_finds_the_chat_and_never_prints_the_token(fresh, monkeypatch):
    calls = []

    def api(token, method, payload=None, timeout=15):
        calls.append(method)
        if method == "getMe":
            return {"username": "my_pm_bot"}
        if method == "getUpdates":
            return [{"update_id": 7, "message": {"chat": {"id": 4242, "type": "private"}, "text": "/start"}}]
        return {}

    monkeypatch.setattr(alerts, "telegram_api", api)
    io = Scripted(["123:SECRET-TOKEN"])
    assert onboard.telegram_setup(fresh, io)
    assert fresh.read_config()["telegram_chat_id"] == "4242"
    assert fresh.read_secrets()["telegram_bot_token"] == "123:SECRET-TOKEN"
    assert "sendMessage" in calls
    assert "SECRET" not in io.text and "t.me/my_pm_bot" in io.text


def test_doctor_names_each_problem_with_a_fix(fresh):
    app = App(fresh, today=lambda: TODAY, garmin_transport=FakePersonalAPI().transport())
    os.chmod(fresh.home, 0o755)
    by = {c.name: c for c in doctor.run(app, online=True, get=no_net)}
    assert by["Data folder"].status == doctor.FAIL and "chmod 700" in by["Data folder"].fix
    assert by["Garmin key"].status == doctor.FAIL
    assert by["Sync"].status == doctor.FAIL and by["Sync"].fix == "peppermint sync"
    assert by["Phone"].status == doctor.WARN and by["Phone"].fix == "peppermint telegram setup"
    out = doctor.render(list(by.values()))
    assert "fix: peppermint garmin set-key" in out and "problem(s)" in out


def test_doctor_public_address_needs_sign_in_too(fresh):
    fresh.update_config(public_url="https://box.example.ts.net")
    app = App(fresh, today=lambda: TODAY)
    only_health = lambda url, timeout=8: 200 if url.endswith("/healthz") else 404  # noqa: E731
    by = {c.name: c for c in doctor.run(app, online=True, get=only_health)}
    assert by["Public address"].status == doctor.FAIL and "sign-in is off" in by["Public address"].detail
    by = {c.name: c for c in doctor.run(app, online=True, get=lambda url, timeout=8: 200)}
    assert by["Public address"].status == doctor.OK and "https://box.example.ts.net/mcp" in by["Public address"].detail


def test_doctor_key_expiry(fresh):
    fresh.update_secrets(garmin_personal_api_key=KEY)
    app = App(fresh, today=lambda: TODAY)
    for exp, status in (("2026-12-01", doctor.FAIL), ("2026-12-20", doctor.WARN), ("2027-12-12", doctor.OK)):
        fresh.update_config(garmin_key_expires=exp)
        by = {c.name: c for c in doctor.run(app, online=False, get=no_net)}
        assert by["Key expiry"].status == status, exp


def test_service_install_refuses_to_take_over_another_folder(fresh, tmp_path):
    with open(launchd.plist_path(), "wb") as f:
        plistlib.dump({"EnvironmentVariables": {"PEPPERMINT_HOME": str(tmp_path / "other")}}, f)
    fresh.update_secrets(password_hash="x")
    with pytest.raises(SystemExit, match="another data folder"):
        launchd.install(fresh, 8765, "https://x.example")
    assert launchd.restart_if_installed(fresh) is None  # a test folder never restarts the real service


def test_clean_path_handles_drag_and_drop():
    assert str(onboard._clean_path("'/a b/c.zip' ")) == "/a b/c.zip"
    assert str(onboard._clean_path("/a\\ b/c.zip")) == "/a b/c.zip"


def test_key_expiry_from_days_or_date():
    today = TODAY
    assert onboard.parse_expiry("365", today) == today + __import__("datetime").timedelta(days=365)
    assert onboard.parse_expiry("1y", today) == onboard.parse_expiry("365", today)
    assert onboard.parse_expiry("2027-06-01", today).isoformat() == "2027-06-01"
    assert onboard.parse_expiry("", today) is None
    with pytest.raises(ValueError):
        onboard.parse_expiry("next year", today)


def test_init_takes_expiry_as_days(fresh):
    api = FakePersonalAPI()
    io = Scripted(["UTC", KEY, "90", "", False, False, False])
    onboard.run(fresh, io, make_app=lambda s: App(s, today=lambda: TODAY, garmin_transport=api.transport()),
                garmin_transport=api.transport(), get=no_net, mac=False)
    import datetime as dt

    assert fresh.read_config()["garmin_key_expires"] == (TODAY + dt.timedelta(days=90)).isoformat()
    assert "Personal API Key" in io.text and "only once" in io.text


def test_power_checks_explain_what_keeps_the_mac_reachable():
    by = lambda checks: {c.name: c for c in checks}  # noqa: E731
    good = by(doctor.power_checks({"sleep": 0, "autorestart": 1, "laptop": False, "filevault": False, "autologin": True}, False))
    assert good["Sleep"].status == doctor.OK and good["Power cut"].status == doctor.OK
    sleepy = by(doctor.power_checks({"sleep": 10, "autorestart": 0, "laptop": False}, False))
    assert sleepy["Sleep"].status == doctor.WARN and "pmset -a sleep 0" in sleepy["Sleep"].fix
    assert "autorestart 1" in sleepy["Power cut"].fix
    fv = {"sleep": 0, "autorestart": 1, "laptop": False, "filevault": True, "autologin": False}
    assert by(doctor.power_checks(fv, False))["Power cut"].status == doctor.WARN
    assert by(doctor.power_checks(fv, True))["Power cut"].status == doctor.OK  # the watchdog covers it
    assert by(doctor.power_checks(fv, False, brief_on=True))["Power cut"].status == doctor.OK  # so does the brief
    assert "telegram setup" in by(doctor.power_checks(fv, False))["Power cut"].fix
    lap = by(doctor.power_checks({"sleep": 0, "laptop": True}, False))
    assert lap["Sleep"].status == doctor.WARN and "Power cut" not in lap


@pytest.fixture
def pings(monkeypatch):
    monkeypatch.setenv("PEPPERMINT_ALERTS", "1")
    monkeypatch.setattr(alerts.sys, "platform", "linux")  # no macOS notifications from tests
    got = []

    class R:
        def close(self):
            pass

    def urlopen(req, timeout=10):
        got.append(req.full_url)
        if "dead" in req.full_url:
            raise OSError("no")
        return R()

    monkeypatch.setattr(alerts.urllib.request, "urlopen", urlopen)
    return got


def test_every_sync_pings_the_watchdog_even_when_garmin_fails(fresh, pings):
    fresh.update_config(watchdog_url="https://hc-ping.example/abc")
    app = App(fresh, today=lambda: TODAY, garmin_transport=FakePersonalAPI().transport())
    app.runner.run_once()  # no Garmin key: sync fails, but the server is alive
    assert pings == ["https://hc-ping.example/abc"]


def test_watchdog_setup_checks_the_url_and_doctor_checks_it(fresh, pings):
    io = Scripted(["http://insecure", "https://hc-ping.example/ok"])
    assert onboard.watchdog_setup(fresh, io)
    assert fresh.read_config()["watchdog_url"] == "https://hc-ping.example/ok"
    assert "must start with https" in io.text
    by = {c.name: c for c in doctor.run(App(fresh, today=lambda: TODAY), online=True, get=no_net)}
    assert by["Watchdog"].status == doctor.OK
    fresh.update_config(watchdog_url="https://dead.example/x")
    by = {c.name: c for c in doctor.run(App(fresh, today=lambda: TODAY), online=True, get=no_net)}
    assert by["Watchdog"].status == doctor.FAIL


def test_watchdog_is_optional_so_doctor_does_not_nag(fresh, monkeypatch):
    monkeypatch.setattr(onboard, "tailscale_name", lambda: None)
    io = Scripted(["UTC", "", "", True, "long-enough-pw", "long-enough-pw", "https://x.example", False])
    checks = onboard.run(fresh, io, make_app=lambda s: App(s, today=lambda: TODAY), get=no_net, mac=False)
    assert not io.answers and "Watchdog" not in {c.name for c in checks}
