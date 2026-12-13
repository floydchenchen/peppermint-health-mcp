"""The /app dashboard: sign-in, sessions, security headers, and that every page shows the
same numbers the MCP tools give."""

import re

import pytest
from starlette.testclient import TestClient

from peppermint.auth import hash_password
from peppermint.charts import nice_ticks, xy_chart
from peppermint.server import build_server, http_app

from .test_core import backfill

PW = "correct horse battery"


@pytest.fixture
def client(app):
    app.settings.update_secrets(password_hash=hash_password(PW))
    backfill(app, 60)
    mcp, _ = build_server(app)
    with TestClient(http_app(mcp, "127.0.0.1", None), base_url="http://127.0.0.1") as c:
        yield c


def login(c, pw=PW, nxt="/app"):
    return c.post("/app/login", data={"password": pw, "next": nxt}, follow_redirects=False)


def test_pages_need_sign_in_and_root_goes_to_app(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    for path in ("/app", "/app/trends", "/app/training", "/app/workouts?sport=tennis"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/app/login?next=")


def test_sign_in_sets_a_locked_down_cookie_and_page_matches_the_service(client, app):
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    cookie = r.headers["set-cookie"]
    assert "pm_session=" in cookie and "HttpOnly" in cookie and "Path=/app" in cookie and "samesite=lax" in cookie.lower()
    page = client.get("/app")
    assert page.status_code == 200
    score = app.service.readiness(None)["score"]
    assert f'<div class="big">{score}</div>' in page.text
    csp = page.headers["content-security-policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    assert f'<script nonce="{nonce}">' in page.text and "frame-ancestors 'none'" in csp
    assert page.headers["cache-control"] == "no-store" and page.headers["x-frame-options"] == "DENY"


def test_wrong_passwords_lock_sign_in(client):
    for _ in range(5):
        assert login(client, "nope").status_code == 401
    assert login(client).status_code == 429  # even the right password, until the lock ends


def test_next_cannot_leave_the_dashboard(client):
    assert login(client, nxt="//evil.example/x").headers["location"] == "/app"
    assert login(client, nxt="https://evil.example").headers["location"] == "/app"
    assert login(client, nxt="/app/training?days=90").headers["location"] == "/app/training?days=90"


def test_new_password_or_revoke_all_ends_sessions(client, app):
    login(client)
    assert client.get("/app", follow_redirects=False).status_code == 200
    app.settings.update_secrets(password_hash=hash_password("a brand new password"))
    assert client.get("/app", follow_redirects=False).status_code == 303
    login(client, "a brand new password")
    assert client.get("/app", follow_redirects=False).status_code == 200
    app.settings.update_secrets(web_epoch=1)  # what `peppermint revoke-all` does
    assert client.get("/app", follow_redirects=False).status_code == 303


def test_sign_out(client):
    login(client)
    r = client.post("/app/logout", follow_redirects=False)
    assert r.status_code == 303 and 'pm_session=""' in r.headers["set-cookie"]


def test_every_page_renders_charts_and_matching_numbers(client, app):
    login(client)
    t = client.get("/app/trends?days=30")
    assert t.status_code == 200 and t.text.count('<svg class="chart"') == 4 and "Show data" in t.text
    tr = client.get("/app/training?days=90")
    ctl = app.service.pmc("2026-12-12", "2026-12-12")[-1]["fitness_ctl"]
    assert tr.status_code == 200 and f"{ctl:,.1f}" in tr.text and "Tennis" in tr.text
    assert "Tell the user" not in tr.text  # the note written for Claude stays out of the page
    w = client.get("/app/workouts?days=90&sport=tennis")
    n = app.service.workouts("2026-09-14", "2026-12-12", "tennis", limit=0)["summary"]["count"]
    assert w.status_code == 200 and f'<div class="v">{n}</div><div class="k">workouts</div>' in w.text
    assert client.get("/app/trends?days=12345").status_code == 200  # bad input falls back to the default


def test_chart_helpers():
    assert nice_ticks(17, 66, 5) == [10, 20, 30, 40, 50, 60, 70]
    assert "No data" in xy_chart("x", [])
    svg = xy_chart("x", ["2026-12-01", "2026-12-02"], lines=[{"name": "a", "values": [1, None], "color": "--s1"}])
    assert svg.startswith('<div class="cw"><svg class="chart"') and "data-chart=" in svg


def test_cookie_is_secure_over_https(app):
    app.settings.update_secrets(password_hash=hash_password(PW))
    mcp, _ = build_server(app)
    with TestClient(http_app(mcp, "127.0.0.1", None), base_url="https://127.0.0.1") as c:
        r = login(c)
        assert "Secure" in r.headers["set-cookie"]
        assert "Partial months at the edges of the range" in c.get("/app/workouts?days=730").text
