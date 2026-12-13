# peppermint-health-mcp

A self-hosted health data hub. Peppermint pulls your Garmin data (and, from M2 on, Apple Health) into one SQLite file on a machine you own. Claude reads it over MCP, on the web, your phone or the desktop app. You can see the same numbers in a web dashboard at `/app`.

> Status: **pre-release (M1)**. Garmin sync, history import, the Claude connector, the dashboard and the morning brief run every day on the author's own Mac mini, against a real Garmin account. Apple Health (M2) is not built yet. Expect rough edges; issues are welcome.

![The Today page of the dashboard: readiness 55 and what goes into it, last night's sleep, HRV and today's numbers](docs/dashboard-today.png)

*The dashboard's Today page (synthetic demo data).*

```
Garmin Personal API ─┐                                  ┌─ /mcp  → Claude (web, phone, desktop)
Apple Health (M2) ───┼─► adapters ─► SQLite ─► service ─┤
history import ──────┘   (one per source)  (one file)   └─ /app  → web dashboard
```

## Quick start (Mac mini or any always-on machine)

```bash
git clone https://github.com/floydchenchen/peppermint-health-mcp && cd peppermint-health-mcp && uv sync
uv run peppermint init      # guided setup, about 10 minutes
```

`init` walks through every step and skips the ones already done, so running it again is safe and also fixes a half-finished setup:

1. **Timezone**, detected from the machine.
2. **Garmin key**: create a Personal API Key in Garmin Connect and paste it (hidden). It is tested against Garmin before it is saved.
3. **History**: optionally drag in Garmin's "Export Your Data" zip for past years, then pull the last 90 days from Garmin (about 3 minutes).
4. **Owner password**, for Claude on the web and phone and for the dashboard.
5. **Public address**: finds Tailscale on the machine and turns on Funnel for port 8765 if you agree. Your own HTTPS tunnel works too.
6. **Always-on service** (macOS launchd).
7. **Phone**: a Telegram bot of your own for the morning brief and alerts.

It ends with `peppermint doctor` and prints the connector URL. Then in Claude, go to **Settings → Connectors → Add custom connector**, enter `https://<machine>.<tailnet>.ts.net/mcp`, and sign in with the owner password when the approval page opens. The connector then works on claude.ai, the phone apps and the desktop app.

`peppermint doctor` checks the whole chain at any time (key, sync, history, password, service, public address, phone) and prints the fix for each problem. `--offline` skips the network checks and `--json` is for scripts; the exit code is 1 when something is broken.

Each step is also its own command: `garmin set-key`, `backfill`, `import-garmin-export`, `set-password`, `service install --public-url ...`, `telegram setup`, `service status`.

`service install` runs Peppermint as a macOS launchd agent. It starts at login, restarts if it stops, and syncs every 30 minutes whether or not a Claude app is open. Logs go to `~/.peppermint/logs/server.log`. On Linux, run `peppermint serve --transport http --public-url ...` under systemd instead.

Why a public address: claude.ai connectors are called from Anthropic's servers, not from your device, so a tailnet-only address cannot work. Tailscale Funnel exposes only the port you name, and every request still needs an OAuth token that only the owner password can approve. Any HTTPS tunnel with a fixed address works (Cloudflare Tunnel with your own domain, ngrok static domain). Quick tunnels with a new address on every restart break the connector.

For local-only use with Claude Desktop or Claude Code, run `peppermint serve`. It uses stdio and needs no password.

## Dashboard

Open `https://<your-public-host>/app` and sign in with the owner password. It has four pages: **Today** (readiness and what goes into it, last night's sleep stages, HRV, Body Battery, training form), **Trends** (HRV, resting HR, sleep and steps over 30 days to a year, each with a 7-day average), **Training** (fitness, fatigue and form, and weekly load by sport) and **Workouts** (filter by sport, monthly counts, every session with flags for probable junk).

Every number comes from the same service the MCP tools use, so the dashboard and Claude always agree. Charts are SVG drawn on the server; the page loads nothing from third parties. Hover or tap a chart for exact values, and open "Show data" for the table. Sessions last 30 days. `set-password` and `revoke-all` end all of them.

## When data goes stale

Stale numbers look just like fresh ones, so Peppermint says so:

- Every tool result gets a `data_warning` when the last good sync is over 2 hours old, when sync has failed twice in a row, or when the Garmin key is rejected or expires within 14 days. The server tells Claude to mention it first. The dashboard shows the same warning as a banner.
- An alert goes out after 3 failed syncs in a row (about 1.5 hours), again when sync works again, and 14, 7, 3, 1 and 0 days before the key expires. On macOS it is a desktop notification. To get it on your phone, connect a Telegram bot of your own (see below). A webhook also works: set `PEPPERMINT_ALERT_URL` (or `alert_url` in config.json) to any endpoint that accepts plain text, such as an [ntfy](https://ntfy.sh) topic. In our test, ntfy on iOS showed messages in the app but did not push them. Alerts carry status only, never health data. `PEPPERMINT_ALERTS=0` turns them off.
- Network timeouts are retried like server errors. One failed sync while the data is still fresh is not a warning, because the next sync usually fixes it.

Workouts you delete or merge in Garmin Connect, for example after a wrong auto-detection, are removed on the next sync too. That covers changes made within about 3 days, the window each sync re-reads. For older edits, run `peppermint backfill --start <date> --end <date>`.

## Morning brief

Once a day, a few minutes after your watch syncs last night's sleep, Peppermint pushes a short brief to your phone: readiness and what to do with it, sleep, HRV and resting HR against your norm, and training form. It comes when the data is in, not at a fixed hour that may come before it. If no night is recorded by noon, it goes out anyway and says so. Tapping it opens the dashboard. It uses the same numbers as Claude and the dashboard.

To get it on your phone, connect a Telegram bot of your own:

1. In Telegram, open @BotFather, send `/newbot` and follow the steps. It gives you a bot token.
2. Run `uv run peppermint telegram setup` and paste the token. It is not shown and is stored only in `~/.peppermint/secrets.json`.
3. Open the `t.me/...` link it prints and tap **Start**. Setup finds your chat, sends a test message and restarts the service.

The brief is on by default once a phone channel (Telegram or a webhook) exists; `"morning_brief": false` turns it off. `"brief_detail": "minimal"` in config.json keeps health numbers out of the push: you get only a nudge, and the numbers stay on your own server. Use it when the push service should not see them. `peppermint brief` prints today's brief and `peppermint brief --send` sends it now.

## Tools (15, all read-only except `sync_now`)

`get_daily_overview` · `get_readiness` · `get_sleep` · `get_hrv` · `get_daily_metrics` · `get_intraday_heart_rate` · `list_workouts` · `get_workout` · `get_training_load` · `get_body_composition` · `get_trend` · `compare_periods` · `get_data_coverage` · `sync_now` · `garmin_raw`

## Design rules (so it runs on any host)

1. **One process.** MCP, API and background sync all run in a single process. There is no Redis, Celery or Postgres.
2. **One data directory** (`PEPPERMINT_HOME`, default `~/.peppermint`). To move hosts, copy that folder.
3. **Configuration through environment variables**, for example `PEPPERMINT_PUBLIC_URL`, `PEPPERMINT_TIMEZONE`, `PEPPERMINT_SYNC_MINUTES`, `PEPPERMINT_MAX_HR` and `PORT`.
4. **No HTTPS in the app.** The server speaks plain HTTP on localhost. TLS comes from whatever sits in front: Tailscale Funnel, Cloudflare Tunnel, Caddy or a platform proxy.
5. **Sync can be triggered from outside.** `POST /internal/sync` with the token from `peppermint sync-token` runs a sync, so hosts that put idle apps to sleep can use an external cron.

## Data model

There are five tables: `daily`, `sleep` (keyed by wake date), `hrv`, `workout` and `body`. A `sample` table holds intraday series, and a `raw` table keeps every response exactly as Garmin returned it.

**Training load.** Garmin's own training load and training-effect numbers are not available through the Personal API or the data export. So Peppermint computes load as Banister TRIMP from each workout's average HR, duration and that day's resting HR. The scale is similar to Garmin's: about 110 for 90 minutes at 60% of heart-rate reserve. Fitness (CTL), fatigue (ATL) and form (TSB) are computed from this load. Max HR is estimated as the 98th percentile of your workout peaks. The age-based value a watch starts with is often too low. If the estimate is wrong, set `PEPPERMINT_MAX_HR`.

Every row is tagged with its `source`. When sources are merged, each field comes from the highest-priority source that has a value (`PEPPERMINT_SOURCE_PRIORITY`, default `garmin,apple_health`). If two sources record the same workout (start times within 5 minutes and durations within 10%), it is shown once.

## Security

- Remote access uses OAuth 2.1 with dynamic client registration. Every new client must be approved on the owner-password page.
- After 5 wrong passwords, the page locks for 15 minutes.
- OAuth tokens and the password are stored only as hashes. Redirect URIs must match an allow-list.
- The server rejects unknown `Host` headers (DNS-rebinding protection).
- Secrets and the database are readable only by the file owner.
- To report a vulnerability, see [SECURITY.md](SECURITY.md).
- Garmin's developer terms forbid using its data to train AI models. Peppermint only lets *your* assistant read *your* data, but check the terms yourself.

## Development

```bash
uv sync --extra dev && uv run pytest -q
```

The tests use a fake Garmin Personal API. The end-to-end test covers the whole claude.ai flow over real HTTP: discovery, registration, the password page, token exchange, MCP tool calls, refresh-token rotation and the external sync trigger.

MIT License.
