import json

import pytest

from peppermint.config import Settings
from peppermint.server import App

from .fake_personal_api import KEY, TODAY, FakePersonalAPI


@pytest.fixture
def fake():
    return FakePersonalAPI()


@pytest.fixture
def app(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("PEPPERMINT_HOME", str(tmp_path))
    monkeypatch.setenv("PEPPERMINT_SYNC_MINUTES", "0")
    monkeypatch.setenv("PEPPERMINT_TIMEZONE", "UTC")
    monkeypatch.setenv("PEPPERMINT_ALERTS", "0")  # no desktop notifications from the test suite
    from peppermint import launchd

    monkeypatch.setattr(launchd, "plist_path", lambda: tmp_path / "agent.plist")  # never the real service
    import peppermint.sources.garmin_personal as gp

    monkeypatch.setattr(gp, "MIN_INTERVAL_S", 0)
    monkeypatch.setattr(gp, "RETRY_SCALE", 0)
    s = Settings.load()
    s.update_secrets(garmin_personal_api_key=KEY)
    return App(s, today=lambda: TODAY, garmin_transport=fake.transport())


def call(mcp, name, **args):
    import asyncio

    res = asyncio.run(mcp.call_tool(name, args))
    assert not res.is_error, res
    return json.loads(res.content[0].text)
