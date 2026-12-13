"""The morning brief: right after last night's sleep syncs, once a day, same numbers as Claude."""

import datetime as dt

import pytest

from peppermint import alerts, brief
from peppermint.alerts import _header

from .fake_personal_api import TODAY
from .test_core import backfill


@pytest.fixture
def sent(app, monkeypatch):
    app.settings.update_config(alert_url="https://ntfy.example/topic", public_url="https://pm.example")
    out = []
    monkeypatch.setattr(alerts, "notify", lambda s, title, msg, **kw: out.append((title, msg, kw)) or ["webhook"])
    return out


def at(hour):
    return dt.datetime.combine(TODAY, dt.time(hour, 5))


def test_compose_uses_the_shared_numbers(app):
    backfill(app, 40)
    b = brief.compose(app.service)
    r = app.service.readiness(None)
    assert b["title"] == "Peppermint · Sat Dec 12"
    assert f"Readiness {r['score']} · {r['label']}" in b["text"]
    assert "HRV 42 ms" in b["text"] and "HRV well below your norm" in b["text"]  # the fake's bad night


def test_minimal_brief_has_no_health_numbers(app):
    backfill(app, 40)
    b = brief.compose(app.service, level="minimal")
    assert not any(ch.isdigit() for ch in b["text"])


def test_sent_once_right_after_sleep_syncs(app, sent):
    backfill(app, 40)
    assert brief.maybe_send(app.settings, app.store, app.service, at(4)) is False  # never before 05:00
    assert brief.maybe_send(app.settings, app.store, app.service, at(9)) is True
    assert brief.maybe_send(app.settings, app.store, app.service, at(10)) is False  # once a day
    title, msg, kw = sent[0]
    assert kw["click"] == "https://pm.example/app" and kw["desktop"] is False and "Readiness" in msg


def test_no_sleep_waits_until_noon_then_says_so(app, sent):
    backfill(app, 40)
    app.store._conn.execute("DELETE FROM sleep WHERE date=?", (TODAY.isoformat(),))
    assert brief.maybe_send(app.settings, app.store, app.service, at(9)) is False
    assert brief.maybe_send(app.settings, app.store, app.service, at(12)) is True
    assert "No sleep recorded last night" in sent[0][1]


def test_runs_from_the_sync_loop(app, sent, monkeypatch):
    monkeypatch.setattr(type(app.runner), "now", lambda self: at(8))
    app.runner.run_once()
    assert len(sent) == 1 and sent[0][0].startswith("Peppermint · ")


def test_off_without_a_phone_channel(app, monkeypatch):
    calls = []
    monkeypatch.setattr(alerts, "notify", lambda *a, **k: calls.append(1) or [])
    backfill(app, 3)
    assert brief.enabled(app.settings) is False
    assert brief.maybe_send(app.settings, app.store, app.service, at(9)) is False and not calls
    app.settings.update_config(morning_brief=True)
    assert brief.enabled(app.settings) is True


def test_non_latin1_headers_are_encoded():
    assert _header("Peppermint · Sat") == "=?UTF-8?B?UGVwcGVybWludCDCtyBTYXQ=?="
    assert _header("plain") == "plain"


def test_telegram_channel_sends_html_with_a_dashboard_button(app, monkeypatch):
    import json as _json

    from peppermint import alerts as al

    calls = []

    class Resp:
        def __init__(self, body): self.body = body
        def read(self): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def close(self): pass

    def fake_urlopen(req, timeout=0):
        calls.append((req.full_url, _json.loads(req.data)))
        return Resp(b'{"ok": true, "result": {}}')

    monkeypatch.setenv("PEPPERMINT_ALERTS", "1")
    monkeypatch.setattr(al.sys, "platform", "linux")  # no desktop notification in tests
    monkeypatch.setattr(al.urllib.request, "urlopen", fake_urlopen)
    app.settings.update_secrets(telegram_bot_token="123:abc")
    app.settings.update_config(telegram_chat_id="42")
    assert al.has_phone_channel(app.settings) and brief.enabled(app.settings)
    sent = al.notify(app.settings, "Peppermint · Sat", "Sleep <6h & more", click="https://pm.example/app")
    assert sent == ["telegram"]
    url, body = calls[0]
    assert url == "https://api.telegram.org/bot123:abc/sendMessage" and body["chat_id"] == "42"
    assert body["text"] == "<b>Peppermint · Sat</b>\nSleep &lt;6h &amp; more" and body["parse_mode"] == "HTML"
    assert body["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://pm.example/app"


def test_telegram_failure_never_logs_the_token(app, monkeypatch, caplog):
    from peppermint import alerts as al

    def boom(req, timeout=0):
        raise OSError(f"cannot reach {req.full_url}")

    monkeypatch.setenv("PEPPERMINT_ALERTS", "1")
    monkeypatch.setattr(al.sys, "platform", "linux")
    monkeypatch.setattr(al.urllib.request, "urlopen", boom)
    app.settings.update_secrets(telegram_bot_token="999:secret-token")
    app.settings.update_config(telegram_chat_id="42")
    assert al.notify(app.settings, "t", "m") == []
    assert "secret-token" not in caplog.text
