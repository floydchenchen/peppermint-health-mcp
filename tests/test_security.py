"""Fixes from the pre-release security review."""

import threading
import time

import pytest

from peppermint import web
from peppermint.auth import _html, hash_password, redirect_allowed
from peppermint.config import DEFAULT_REDIRECT_PREFIXES


@pytest.mark.parametrize("uri,ok", [
    ("https://claude.ai/api/mcp/auth_callback", True),
    ("https://claude.com/api/mcp/auth_callback", True),
    ("http://localhost:6274/oauth/callback", True),
    ("http://127.0.0.1:33418/callback", True),
    ("http://localhost.evil.com/cb", False),
    ("http://localhost@evil.com/cb", False),
    ("http://127.0.0.1.nip.io/cb", False),
    ("https://claude.ai.evil.com/cb", False),
    ("https://claude.ai@evil.com/cb", False),
    ("https://claude.ai:8443/cb", False),
    ("http://claude.ai/cb", False),
    ("https://evil.example/cb", False),
    ("javascript:alert(1)", False),
])
def test_redirect_allow_list_matches_hosts_not_prefixes(uri, ok):
    assert redirect_allowed(uri, DEFAULT_REDIRECT_PREFIXES) is ok


def test_parallel_guesses_cannot_pass_the_lockout(tmp_path, monkeypatch):
    from peppermint.config import Settings

    monkeypatch.setenv("PEPPERMINT_HOME", str(tmp_path))
    s = Settings.load()
    s.update_secrets(password_hash=hash_password("the-right-password"))
    auth = web.WebAuth(s)
    real = web.verify_password
    monkeypatch.setattr(web, "verify_password", lambda pw, h: (time.sleep(0.2), real(pw, h))[1])  # slow hash
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(auth.try_password(f"guess-{i}"))) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is False for r in results) == web.MAX_FAILS  # only 5 guesses were checked at all
    assert sum(r is None for r in results) == 40 - web.MAX_FAILS
    assert auth.try_password("the-right-password") is None  # still locked, even for the right one


def test_right_password_clears_the_count(tmp_path, monkeypatch):
    from peppermint.config import Settings

    monkeypatch.setenv("PEPPERMINT_HOME", str(tmp_path))
    s = Settings.load()
    s.update_secrets(password_hash=hash_password("the-right-password"))
    auth = web.WebAuth(s)
    for _ in range(web.MAX_FAILS - 1):
        assert auth.try_password("wrong") is False
    assert auth.try_password("the-right-password") is True
    assert auth.try_password("wrong") is False  # count started over


def test_approval_page_cannot_be_framed():
    r = _html("<p>x</p>")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "form-action" not in r.headers["content-security-policy"]  # would block the redirect back to Claude
    assert r.headers["x-frame-options"] == "DENY"


def test_tooltip_never_uses_innerhtml():
    assert "innerHTML" not in web.JS
