"""Full remote flow, the way claude.ai does it: discovery -> DCR -> authorize -> owner
password page -> token -> MCP over streamable HTTP with the bearer token -> refresh."""

import base64
import hashlib
import json
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import httpx2
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from peppermint.auth import hash_password
from peppermint.server import build_server, http_app

from .fake_personal_api import TODAY

PASSWORD = "correct horse battery"
REDIRECT = "http://localhost:9999/callback"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def server(app, tmp_path):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    app.runner.backfill(TODAY - __import__("datetime").timedelta(days=35), TODAY)
    app.settings.update_secrets(sync_token="s3cret-sync-token")
    mcp, provider = build_server(app, public_url=base, password_hash=hash_password(PASSWORD))
    app = http_app(mcp, "127.0.0.1", base)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield base, provider, tmp_path
    srv.should_exit = True
    t.join(timeout=5)


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def oauth_login(base: str, password: str = PASSWORD):
    h = httpx.Client(base_url=base, follow_redirects=False, timeout=10)
    # 1. unauthenticated call is refused and points at the resource metadata
    r = h.post("/mcp", json={})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    # 2. discovery
    prm = h.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{base}/mcp"
    asm = h.get("/.well-known/oauth-authorization-server").json()
    assert asm["registration_endpoint"].endswith("/register")
    # 3. dynamic client registration
    reg = h.post(
        "/register",
        json={"redirect_uris": [REDIRECT], "client_name": "Claude", "token_endpoint_auth_method": "none",
              "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]},
    )
    assert reg.status_code == 201, reg.text
    cid = reg.json()["client_id"]
    # 4. authorize -> our login page
    verifier, challenge = pkce()
    r = h.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256",
                                    "state": "xyz", "resource": f"{base}/mcp"})
    assert r.status_code == 302, r.text
    login_url = urlparse(r.headers["location"])
    assert login_url.path == "/login"
    req = parse_qs(login_url.query)["req"][0]
    page = h.get(f"/login?req={req}")
    assert "Claude" in page.text and "Allow access" in page.text
    # 5. owner password
    r = h.post("/login", data={"req": req, "password": password, "action": "allow"})
    if r.status_code != 302:
        return h, cid, None, r
    cb = urlparse(r.headers["location"])
    q = parse_qs(cb.query)
    assert f"{cb.scheme}://{cb.netloc}{cb.path}" == REDIRECT and q["state"] == ["xyz"]
    # 6. token
    tok = h.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
                                 "client_id": cid, "code_verifier": verifier, "resource": f"{base}/mcp"})
    assert tok.status_code == 200, tok.text
    return h, cid, tok.json(), r


async def mcp_calls(base: str, access_token: str):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {access_token}"}, timeout=30) as hc:
        async with streamable_http_client(f"{base}/mcp", http_client=hc) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                res = await session.call_tool("get_readiness", {})
                return [t.name for t in tools.tools], json.loads(res.content[0].text)


def test_full_remote_flow(server):
    base, provider, home = server
    h, cid, tok, _ = oauth_login(base)
    assert tok["token_type"] == "Bearer" and tok["refresh_token"]

    names, readiness = anyio.run(mcp_calls, base, tok["access_token"])
    assert "get_daily_overview" in names and len(names) == 15
    assert readiness["date"] == "2026-12-12" and readiness["score"] is not None

    # tokens are stored hashed, never in plain text
    state = (home / "oauth_state.json").read_text()
    assert tok["access_token"] not in state and tok["refresh_token"] not in state
    assert oct((home / "oauth_state.json").stat().st_mode)[-3:] == "600"

    # refresh rotates: new pair works, old refresh token is dead
    r = h.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    assert r.status_code == 200, r.text
    new = r.json()
    r2 = h.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    assert r2.status_code == 400
    names, _ = anyio.run(mcp_calls, base, new["access_token"])
    assert names

    # garbage token refused
    assert httpx.post(f"{base}/mcp", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_wrong_password_and_lockout(server):
    base, *_ = server
    for i in range(5):
        _, _, tok, r = oauth_login(base, password="wrong")
        assert tok is None and r.status_code == 401 and "Wrong password" in r.text
    _, _, tok, r = oauth_login(base, password=PASSWORD)  # even the right one is locked out now
    assert tok is None and r.status_code == 429


def test_deny_redirects_with_error(server):
    base, *_ = server
    h = httpx.Client(base_url=base, follow_redirects=False)
    cid = h.post("/register", json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none"}).json()["client_id"]
    _, ch = pkce()
    r = h.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                    "code_challenge": ch, "code_challenge_method": "S256", "state": "s"})
    req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
    r = h.post("/login", data={"req": req, "action": "deny"})
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]


def test_foreign_redirect_and_host_rejected(server):
    base, *_ = server
    r = httpx.post(f"{base}/register", json={"redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"})
    assert r.status_code == 400 and "not allowed" in r.text
    # DNS-rebinding guard: even a valid token is refused on a foreign Host header
    _, _, tok, _ = oauth_login(base)
    r = httpx.post(f"{base}/mcp", json={}, headers={"Host": "evil.example", "Authorization": f"Bearer {tok['access_token']}"})
    assert r.status_code in (400, 403, 421), r.status_code


def test_internal_sync_needs_token(server):
    base, *_ = server
    assert httpx.post(f"{base}/internal/sync").status_code == 401
    assert httpx.post(f"{base}/internal/sync", headers={"Authorization": "Bearer nope"}).status_code == 401
    r = httpx.post(f"{base}/internal/sync", headers={"Authorization": "Bearer s3cret-sync-token"}, timeout=30)
    assert r.status_code == 200 and "garmin" in r.json()


def test_revoke_all_from_another_process_reaches_the_running_server(tmp_path):
    """`peppermint revoke-all` runs in its own process while the server keeps state in memory.
    The server must stop honouring the tokens at once, and must not write them back later."""
    import asyncio
    import json as _json

    from mcp.shared.auth import OAuthClientInformationFull

    from peppermint.auth import OwnerOAuthProvider, hash_password

    state = tmp_path / "oauth_state.json"
    mk = lambda: OwnerOAuthProvider(state, "https://x.example", "https://x.example/mcp", hash_password("correct horse 1"),
                                    ["https://claude.ai/"])
    server = mk()
    info = OAuthClientInformationFull(client_id="c1", redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
                                      token_endpoint_auth_method="none")
    asyncio.run(server.register_client(info))
    with server._lock:
        tok = server._issue("c1", ["health.read"])
    assert asyncio.run(server.load_access_token(tok.access_token)) is not None

    assert mk().revoke_all() == 2  # the CLI's own provider instance
    assert asyncio.run(server.load_access_token(tok.access_token)) is None
    client = asyncio.run(server.get_client("c1"))
    assert asyncio.run(server.load_refresh_token(client, tok.refresh_token)) is None
    asyncio.run(server.register_client(info.model_copy(update={"client_id": "c2"})))  # server saves again
    saved = _json.loads(state.read_text())
    assert saved["access"] == {} and saved["refresh"] == {} and set(saved["clients"]) == {"c1", "c2"}
