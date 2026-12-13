"""Assemble the app: store + service + sync + MCP (+ OAuth when public)."""

from __future__ import annotations

import datetime as dt
import hmac
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .auth import SCOPE, OwnerOAuthProvider
from .config import Settings
from .service import HealthService
from .store import Store
from .sync import SyncRunner
from .tools import register_tools

INSTRUCTIONS = """\
Read-only access to ONE person's own health data (the server owner), merged from their
connected sources (Garmin, Apple Health, ...) into one store.
Dates are YYYY-MM-DD in the owner's local time; sleep is dated by the morning of waking.
Start with get_daily_overview ("how am I today"), get_readiness ("should I train hard"),
get_trend / compare_periods ("is X going up"), list_workouts -> get_workout.
If a result has data_warning, tell the user first that the data may be out of date, and why.
If numbers look stale, check get_data_coverage and call sync_now. Not medical advice.
"""


def make_today(tz: str | None):
    if not tz:
        return dt.date.today
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(tz)
    return lambda: dt.datetime.now(zone).date()


class App:
    def __init__(self, settings: Settings, today=None, garmin_transport=None):
        self.settings = settings
        self.today = today or make_today(settings.timezone)
        self.store = Store(settings.db_path, settings.source_priority)
        self.service = HealthService(self.store, self.today, settings.timezone, max_hr=settings.max_hr)
        self.runner = SyncRunner(settings, self.store, self.today, transport=garmin_transport)
        self.runner.service = self.service  # the morning brief uses the same numbers


def build_server(app: App, public_url: str | None = None, password_hash: str | None = None):
    s = app.settings
    provider = auth = None
    if public_url:
        public_url = public_url.rstrip("/")
        if not password_hash:
            raise SystemExit("No owner password set. Run: peppermint set-password")
        resource = f"{public_url}/mcp"
        provider = OwnerOAuthProvider(s.auth_state, public_url, resource, password_hash, s.allowed_redirect_prefixes)
        auth = AuthSettings(
            issuer_url=public_url, resource_server_url=resource, validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        )

    mcp = MCPServer(name="peppermint-health", title="Peppermint Health", version=__version__,
                    instructions=INSTRUCTIONS, auth_server_provider=provider, auth=auth)
    register_tools(mcp, app.service, app.runner)

    from .web import register_web

    register_web(mcp, app)  # /app dashboard (owner-password sign-in, separate from OAuth)

    if provider:
        @mcp.custom_route("/login", methods=["GET", "POST"], include_in_schema=False)
        async def login(request: Request):
            return await provider.login_page(request)

    @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(request: Request):
        return JSONResponse({"ok": True, "version": __version__})

    @mcp.custom_route("/internal/sync", methods=["POST"], include_in_schema=False)
    async def internal_sync(request: Request):
        """For hosts that sleep idle apps: an external cron can POST here with the sync token."""
        import anyio

        want = s.read_secrets().get("sync_token")
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not want or not hmac.compare_digest(want.encode(), got.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(await anyio.to_thread.run_sync(app.runner.run_once))

    return mcp, provider


def http_app(mcp: MCPServer, host: str, public_url: str | None):
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "https://claude.ai", "https://claude.com"]
    if public_url:
        u = urlparse(public_url)
        hosts += [u.netloc, f"{u.hostname}:*"]
        origins.append(f"{u.scheme}://{u.netloc}")
    return mcp.streamable_http_app(
        host=host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins),
    )
