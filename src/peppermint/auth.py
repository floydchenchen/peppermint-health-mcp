"""Single-owner OAuth 2.1 authorization server for remote MCP clients (claude.ai, phone).

Flow:  client registers (DCR) -> /authorize -> our /login page asks the OWNER password
       -> we redirect back with a code -> client exchanges it for access + refresh tokens.

Only one human can ever approve access: whoever knows the owner password set with
`garmin-health-mcp set-password`. Tokens are stored only as SHA-256 hashes.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import read_json, write_json_private

SCOPE = "health.read"  # all sources, read-only
ACCESS_TTL = 24 * 3600
REFRESH_TTL = 180 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
MAX_CLIENTS = 50
MAX_FAILS = 5
LOCKOUT_S = 15 * 60


# ------------------------------------------------------------------ password
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt$16384$8$1${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------ provider
class OwnerOAuthProvider:
    def __init__(
        self,
        state_path: Path,
        issuer_url: str,
        resource_url: str,
        password_hash: str,
        allowed_redirect_prefixes: list[str],
    ):
        self.state_path = state_path
        self.issuer_url = issuer_url.rstrip("/")
        self.resource_url = resource_url
        self.password_hash = password_hash
        self.allowed_redirect_prefixes = allowed_redirect_prefixes
        self._lock = threading.Lock()
        self._codes: dict[str, AuthorizationCode] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._fails: list[float] = []
        self._mtime: int | None = None
        self._load()
        self._prune()

    # -------- persistence
    def _file_mtime(self) -> int | None:
        try:
            return self.state_path.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self) -> None:
        st = read_json(self.state_path)
        self._clients: dict[str, dict] = st.get("clients", {})
        self._access: dict[str, dict] = st.get("access", {})
        self._refresh: dict[str, dict] = st.get("refresh", {})
        self._mtime = self._file_mtime()

    def _reload_if_changed(self) -> None:
        """Pick up changes another process made, e.g. `peppermint revoke-all` while the server
        runs. Without this the server kept honouring revoked tokens and wrote them back on its
        next save. Call with self._lock held."""
        if self._file_mtime() != self._mtime:
            self._load()

    def _save(self) -> None:
        write_json_private(
            self.state_path, {"clients": self._clients, "access": self._access, "refresh": self._refresh}
        )
        self._mtime = self._file_mtime()

    def _prune(self) -> None:
        now = time.time()
        self._access = {k: v for k, v in self._access.items() if v["expires_at"] > now}
        self._refresh = {k: v for k, v in self._refresh.items() if v["expires_at"] > now}
        self._codes = {k: v for k, v in self._codes.items() if v.expires_at > now}
        self._pending = {k: v for k, v in self._pending.items() if v["expires_at"] > now}

    def _redirect_ok(self, uri: str) -> bool:
        return redirect_allowed(uri, self.allowed_redirect_prefixes)

    # -------- clients (dynamic registration)
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            self._reload_if_changed()
            c = self._clients.get(client_id)
        return OAuthClientInformationFull.model_validate(c["info"]) if c else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not self._redirect_ok(str(uri)):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"redirect_uri {uri} is not allowed by this server",
                )
        with self._lock:
            self._reload_if_changed()
            if len(self._clients) >= MAX_CLIENTS:  # drop the oldest client that holds no live tokens
                live = {v["client_id"] for v in [*self._access.values(), *self._refresh.values()]}
                for cid in sorted(self._clients, key=lambda c: self._clients[c]["created"]):
                    if cid not in live:
                        del self._clients[cid]
                        break
                else:
                    raise RegistrationError(error="invalid_client_metadata", error_description="Too many clients")
            self._clients[client_info.client_id] = {
                "info": client_info.model_dump(mode="json"),
                "created": time.time(),
            }
            self._save()

    # -------- authorize -> owner login page
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._redirect_ok(str(params.redirect_uri)):
            raise AuthorizeError(error="invalid_request", error_description="redirect_uri not allowed")
        req = secrets.token_urlsafe(24)
        with self._lock:
            self._prune()
            self._pending[req] = {
                "client_id": client.client_id,
                "client_name": client.client_name or client.client_id,
                "params": params,
                "expires_at": time.time() + PENDING_TTL,
            }
        return f"{self.issuer_url}/login?req={req}"

    def _locked_out(self) -> bool:
        now = time.time()
        self._fails = [t for t in self._fails if now - t < LOCKOUT_S]
        return len(self._fails) >= MAX_FAILS

    async def login_page(self, request: Request) -> Response:
        if request.method == "GET":
            req = request.query_params.get("req", "")
            p = self._pending.get(req)
            if not p or p["expires_at"] < time.time():
                return _html(_page("This sign-in link expired. Go back and try connecting again."), 400)
            return _html(_login_form(req, p["client_name"], p["params"].redirect_uri))

        form = await request.form()
        req = str(form.get("req", ""))
        with self._lock:
            p = self._pending.get(req)
            if not p or p["expires_at"] < time.time():
                return _html(_page("This sign-in link expired. Go back and try connecting again."), 400)
            params: AuthorizationParams = p["params"]
            if form.get("action") == "deny":
                self._pending.pop(req, None)
                return RedirectResponse(
                    construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state), 302
                )
            if self._locked_out():
                return _html(_page("Too many wrong passwords. Try again in 15 minutes."), 429)
            if not verify_password(str(form.get("password", "")), self.password_hash):
                self._fails.append(time.time())
                return _html(_login_form(req, p["client_name"], params.redirect_uri, error=True), 401)
            self._fails.clear()
            self._pending.pop(req, None)
            code = secrets.token_urlsafe(32)
            self._codes[code] = AuthorizationCode(
                code=code,
                scopes=params.scopes or [SCOPE],
                expires_at=time.time() + CODE_TTL,
                client_id=p["client_id"],
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource_url,
                subject="owner",
            )
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    # -------- codes & tokens
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        c = self._codes.get(authorization_code)
        if not c or c.client_id != client.client_id or c.expires_at < time.time():
            return None
        return c

    def _issue(self, client_id: str, scopes: list[str]) -> OAuthToken:
        self._reload_if_changed()  # caller holds the lock; don't overwrite another process's change
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        self._access[_h(access)] = {"client_id": client_id, "scopes": scopes, "expires_at": int(now + ACCESS_TTL)}
        self._refresh[_h(refresh)] = {"client_id": client_id, "scopes": scopes, "expires_at": int(now + REFRESH_TTL)}
        self._prune()
        self._save()
        return OAuthToken(
            access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes)
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code) -> OAuthToken:
        with self._lock:
            if self._codes.pop(authorization_code.code, None) is None:
                raise TokenError(error="invalid_grant", error_description="code already used")
            return self._issue(client.client_id, authorization_code.scopes)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        with self._lock:
            self._reload_if_changed()
            r = self._refresh.get(_h(refresh_token))
        if not r or r["client_id"] != client.client_id or r["expires_at"] < time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=r["client_id"],
            scopes=r["scopes"],
            expires_at=r["expires_at"],
            resource=self.resource_url,
            subject="owner",
        )

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with self._lock:
            self._reload_if_changed()
            if self._refresh.pop(_h(refresh_token.token), None) is None:  # rotate: old one dies
                raise TokenError(error="invalid_grant", error_description="refresh token already used")
            return self._issue(client.client_id, scopes or refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._lock:
            self._reload_if_changed()
            a = self._access.get(_h(token))
        if not a or a["expires_at"] < time.time():
            return None
        return AccessToken(
            token=token,
            client_id=a["client_id"],
            scopes=a["scopes"],
            expires_at=a["expires_at"],
            resource=self.resource_url,
            subject="owner",
        )

    async def revoke_token(self, token) -> None:
        with self._lock:
            self._reload_if_changed()
            self._access.pop(_h(token.token), None)
            self._refresh.pop(_h(token.token), None)
            self._save()

    def revoke_all(self) -> int:
        with self._lock:
            self._reload_if_changed()
            n = len(self._access) + len(self._refresh)
            self._access.clear()
            self._refresh.clear()
            self._save()
            return n


# ------------------------------------------------------------------ html
_CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e1da;--accent:#0f766e;--err:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1f1f1d;--ink:#f0efe9;--muted:#a3a29b;--line:#34342f;--accent:#2dd4bf;--err:#f97066}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;padding:16px}
.card{width:100%;max-width:380px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px}
h1{font-size:20px;margin:0 0 6px}p{margin:0 0 18px;color:var(--muted);font-size:14px}code{font-size:12px;word-break:break-all}
input{width:100%;padding:12px;border-radius:10px;border:1px solid var(--line);background:transparent;color:var(--ink);font-size:16px}
.row{display:flex;gap:10px;margin-top:16px}button{flex:1;padding:12px;border-radius:10px;border:1px solid var(--line);
font-size:15px;cursor:pointer;background:transparent;color:var(--ink)}button.go{background:var(--accent);border-color:var(--accent);color:#fff}
.err{color:var(--err);font-size:14px;margin:10px 0 0}
"""


LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def redirect_allowed(uri: str, allowed: list[str]) -> bool:
    """Compare parsed URLs, never string prefixes: 'http://localhost.evil.com' and
    'http://localhost@evil.com' both start with 'http://localhost'. Scheme and host must
    match exactly; a loopback entry allows any port; userinfo is never allowed; the path
    must sit under the allowed entry's path."""
    try:
        u = urlsplit(uri)
        port = u.port
    except ValueError:
        return False
    if u.username or u.password or "@" in u.netloc or not u.hostname:
        return False
    for a in allowed:
        p = urlsplit(a)
        if p.scheme != u.scheme or (p.hostname or "") != u.hostname:
            continue
        if p.port is not None and p.hostname not in LOOPBACK and p.port != port:
            continue
        if p.hostname not in LOOPBACK and p.port is None and port not in (None, 443 if u.scheme == "https" else 80):
            continue
        if u.path.startswith(p.path or "/") or not p.path:
            return True
    return False


def _html(body: str, status: int = 200) -> HTMLResponse:
    """The approval page cannot be framed (clickjacking) and runs no script. No form-action:
    after the password, the browser is redirected to Claude, which form-action would block."""
    r = HTMLResponse(body, status)
    r.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Cache-Control"] = "no-store"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


def _page(msg: str) -> str:
    return f"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'><title>Peppermint Health</title><style>{_CSS}</style><div class=card><h1>Peppermint Health</h1><p>{html.escape(msg)}</p></div>"


def _login_form(req: str, client_name: str, redirect_uri: Any, error: bool = False) -> str:
    err = "<p class=err>Wrong password.</p>" if error else ""
    return f"""<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>
<title>Allow access · Peppermint Health</title><style>{_CSS}</style>
<form class=card method=post action=login>
<h1>Allow access to your health data?</h1>
<p><b>{html.escape(client_name)}</b> wants read-only access.<br>It will return to <code>{html.escape(str(redirect_uri))}</code></p>
<input type=hidden name=req value="{html.escape(req)}">
<input type=password name=password placeholder="Owner password" autocomplete=current-password autofocus>
{err}
<div class=row><button name=action value=deny type=submit formnovalidate>Deny</button>
<button class=go name=action value=allow type=submit>Allow</button></div>
</form>"""
