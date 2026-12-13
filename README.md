<div align="center">

# 🌿 Peppermint

**Your Garmin data, on your own machine, for Claude to read.**

Ask Claude how you slept, whether to train hard today or how your fitness changed this year,
and get answers from *your* numbers. They are stored on a computer you own, not in someone else's cloud.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE) ![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg) ![Status: pre-release](https://img.shields.io/badge/status-pre--release-orange.svg)

[Get started](#get-started-in-10-minutes) · [What you get](#what-you-get) · [How it works](#how-it-works) · [Daily use](#daily-use) · [FAQ](#faq)

<img src="docs/dashboard-today.png" alt="The Today page of the dashboard: a readiness score of 55 and what goes into it, last night's sleep, HRV and today's numbers" width="820">

<sub>The dashboard's Today page (synthetic demo data).</sub>

</div>

---

## What you get

| Feature | What it does |
|---|---|
| 💬 **Ask Claude** | A Claude connector that works on claude.ai, the phone apps and the desktop app. Claude answers from your sleep, HRV, resting heart rate, workouts and training load. |
| 📊 **A dashboard** | Four pages at `/app`: Today, Trends, Training and Workouts. It shows the same numbers Claude sees. |
| ☀️ **A morning brief** | A message on your phone minutes after your watch syncs last night's sleep: readiness, what to do with it, sleep, HRV and training form. |
| 🔔 **Sync alerts** | When sync breaks or your Garmin key is about to expire, you get told. Claude says so too, instead of answering from old data. |
| 🗂️ **Your history** | Years of data from Garmin's "Export Your Data" zip, plus everything new, in one SQLite file. |

Things to ask Claude once it is connected:

- *"How did I sleep this week compared with last month?"*
- *"Am I ready for a hard session today?"*
- *"Is my training load going up too fast?"*
- *"What happened to my HRV after my trip?"*

A morning brief looks like this (demo numbers):

```text
Peppermint · Sun Dec 13
Readiness 78 · ready to push
→ Good day for a hard session.
Sleep 7.6 h · score 84 · bed 23:10
HRV 58 ms (norm 52) · RHR 51 (norm 53)
Form 6 · ACWR 1.04
                                   [ Open dashboard ]
```

---

## Get started in 10 minutes

### What you need

| You need | Why | Cost |
|---|---|---|
| A Mac that stays on (a Mac mini is ideal) | Peppermint runs there, all the time | — |
| A Garmin watch and a **Personal API Key** from Garmin Connect | So Peppermint can read your data | free |
| [uv](https://docs.astral.sh/uv/) | Installs Python and the dependencies | free |
| [Tailscale](https://tailscale.com/download) | Gives your Mac a fixed HTTPS address that Claude can reach | free |
| Telegram *(optional)* | Morning brief and alerts on your phone | free |

No uv yet? Install it with `curl -LsSf https://astral.sh/uv/install.sh | sh`.

### 1. Install and run the setup

```bash
git clone https://github.com/floydchenchen/peppermint-health-mcp
cd peppermint-health-mcp && uv sync
uv run peppermint init
```

`init` asks a few questions and does the rest. Each step that is already done is skipped, so you can run it again at any time, for example after you stopped halfway.

| Step | What happens |
|---|---|
| 1. Timezone | Detected from your Mac. You confirm it. |
| 2. Garmin key | In Garmin Connect: **Profile & Account → Settings → Personal API Key**. Pick 1 year and copy it (Garmin shows it only once). You paste it (it is not shown) and Peppermint tests it with Garmin before it saves it. |
| 3. History | You can drag in Garmin's export zip for past years. Then it pulls the last 90 days (about 3 minutes). |
| 4. Owner password | You use it to approve Claude and to open the dashboard. Only a hash is stored. |
| 5. Public address | It finds Tailscale and, if you agree, turns on Funnel for this one port. |
| 6. Always-on service | It starts at login, restarts itself and syncs every 30 minutes. |
| 7. Phone | It connects a Telegram bot of your own and sends you a test message. |

At the end it checks everything and prints your connector URL.

### 2. Connect Claude

In Claude, open **Settings → Connectors → Add custom connector** and paste the URL that `init` printed:

```text
https://<your-mac>.<your-tailnet>.ts.net/mcp
```

Claude opens an approval page. Type your owner password, and you are done. The connector works on the web, on your phone and in the desktop app.

Custom connectors work on every Claude plan, but the Free plan allows only one.

> **Something not working?** Run `uv run peppermint doctor`. It checks every part, from your Garmin key to your phone, and tells you the command that fixes each problem.

---

## How it works

```mermaid
flowchart LR
    G[Garmin Personal API] -->|every 30 min| S
    Z[Garmin export zip] -->|once| S
    S[(SQLite<br/>on your Mac)] --> H[Health service]
    H --> M["/mcp → Claude<br/>web · phone · desktop"]
    H --> D["/app → dashboard"]
    H --> T[Telegram → morning brief<br/>and alerts]
```

- **One process, one folder.** The server, the sync and the dashboard all run in a single process. All your data is in `~/.peppermint`. To move to another machine, copy that folder.
- **One set of numbers.** Claude, the dashboard and the morning brief all read from the same service, so they always agree.
- **Your data stays home.** It leaves your Mac only when you ask Claude about it, and in the morning brief on Telegram. To keep numbers out of the brief, set `"brief_detail": "minimal"`.

---

## Daily use

You do not have to do anything: Peppermint syncs on its own. These commands are there when you need them.

| Command | What it does |
|---|---|
| `peppermint doctor` | Checks the whole setup and prints the fix for each problem |
| `peppermint service status` | Shows whether the service runs, the last sync and the last error |
| `peppermint sync` | Pulls new data now |
| `peppermint brief --send` | Sends today's brief now |
| `peppermint backfill --days 365` | Pulls older history from Garmin |
| `peppermint import-garmin-export FILE.zip` | Imports Garmin's "Export Your Data" zip |
| `peppermint garmin set-key --expires 365` | Saves a new Garmin key (days it lasts, or the date Garmin shows) |
| `peppermint set-password` | Changes the owner password and signs out the dashboard |
| `peppermint telegram setup` | Connects or replaces the Telegram bot |
| `peppermint watchdog` | Optional: a faster alert when the Mac goes offline (see FAQ) |
| `peppermint revoke-all` | Signs out every Claude client and every dashboard session |

Run them with `uv run` from the project folder, for example `uv run peppermint doctor`.

### Update

```bash
git pull && uv sync && uv run peppermint service install
```

`service install` restarts the service with the new code. Your data and settings in `~/.peppermint` stay as they are.

---

## FAQ

<details>
<summary><b>Why does it need a public address? Can't it stay on my network?</b></summary>

Claude connectors are called from Anthropic's servers, not from your phone or laptop, so an address that only works inside your home network or tailnet cannot work. Tailscale Funnel opens only the one port you name. Every request still needs a token that only your owner password can approve.

Any HTTPS tunnel with a fixed address works too, for example Cloudflare Tunnel with your own domain or an ngrok static domain. Tunnels that get a new address on every restart break the connector.

If you only use Claude Desktop or Claude Code on the same Mac, you need no public address: add a local MCP server that runs `uv run peppermint serve`.
</details>

<details>
<summary><b>What happens when sync breaks?</b></summary>

Old numbers look just like new ones, so Peppermint tells you:

- Every answer to Claude carries a `data_warning` when the last good sync is more than 2 hours old, when sync failed twice in a row, or when the Garmin key is rejected or expires within 14 days. Claude is told to mention it first. The dashboard shows the same warning.
- You get an alert after 3 failed syncs in a row (about 1.5 hours), again when sync works again, and 14, 7, 3, 1 and 0 days before the key expires. Alerts carry status only, never health data.
- One failed sync while the data is still fresh is not a warning, because the next sync usually fixes it.

Workouts you delete or merge in Garmin Connect are removed on the next sync too, for changes made within about 3 days. For older edits, run `peppermint backfill --start <date> --end <date>`.
</details>

<details>
<summary><b>What if the Mac itself goes down?</b></summary>

The morning brief comes every day, by noon at the latest. If it does not come, the Mac, its network or the service is down. You need to set up nothing for this.

`peppermint doctor` checks what keeps a Mac reachable:

- **Sleep.** A sleeping Mac answers nothing. Set *Prevent automatic sleeping* in System Settings → Energy, or run `sudo pmset -a sleep 0`. A MacBook also sleeps when you close the lid.
- **Power cuts.** `sudo pmset -a autorestart 1` turns the Mac back on when power returns. With FileVault on, it then waits at the login screen, and Peppermint starts only after you log in. That is how FileVault protects your disk. Turning FileVault off to avoid this is not worth it.

Do you want to know within an hour, not by the next morning? Run `peppermint watchdog`. It connects a free outside check, for example from [healthchecks.io](https://healthchecks.io), and Peppermint pings it after every sync. When the pings stop, that service tells you by email or Telegram.
</details>

<details>
<summary><b>When does the morning brief come, and can I change it?</b></summary>

It comes a few minutes after your watch syncs last night's sleep, not at a fixed time that may be too early. It never comes before 05:00. If no sleep is recorded by noon, it comes anyway and says so.

In `~/.peppermint/config.json`:
- `"morning_brief": false` turns it off.
- `"brief_detail": "minimal"` keeps health numbers out of the message: you get only a nudge and a button to the dashboard.

Instead of Telegram you can use any webhook that accepts plain text: set `"alert_url"`. In our test, ntfy on iOS showed messages in its app but did not push them, which is why Telegram is the default.
</details>

<details>
<summary><b>Where does the training load come from?</b></summary>

Garmin does not share its own training load or training effect through the Personal API or the data export. So Peppermint computes load from each workout's heart rate (Banister TRIMP), on a scale close to Garmin's: about 110 for 90 minutes at 60% of heart-rate reserve. Fitness, fatigue and form (CTL, ATL, TSB) come from that load.

Max heart rate is estimated from your hardest workouts, because the age-based value a watch starts with is often too low. If the estimate is wrong, set `PEPPERMINT_MAX_HR`. Strength sessions get a low load from heart rate alone.
</details>

<details>
<summary><b>Is it safe to put my health data on the internet?</b></summary>

The data stays on your Mac. What is on the internet is a door with a lock:

- Claude connects with OAuth 2.1. Every new client must be approved with your owner password.
- After 5 wrong passwords, sign-in is locked for 15 minutes.
- Tokens and the password are stored only as hashes. Redirect addresses must match an allow-list exactly.
- The server rejects unknown `Host` headers (DNS-rebinding protection).
- Secrets and the database can be read only by your user account. `peppermint doctor` checks this.

The code was reviewed for security before it was published. To report a problem, see [SECURITY.md](SECURITY.md).

Garmin's developer terms forbid using its data to train AI models. Peppermint only lets *your* assistant read *your* data, but check the terms yourself.
</details>

<details>
<summary><b>Can I run it on Linux or a server instead of a Mac?</b></summary>

Yes, but there is no service installer for it yet. Run `peppermint serve --transport http --public-url https://...` under systemd or your platform's process manager, with any HTTPS tunnel or reverse proxy in front. Settings come from environment variables such as `PEPPERMINT_HOME`, `PEPPERMINT_PUBLIC_URL`, `PEPPERMINT_TIMEZONE` and `PORT`. Hosts that put idle apps to sleep can trigger a sync with `POST /internal/sync` and the token from `peppermint sync-token`.
</details>

<details>
<summary><b>What can Claude call?</b></summary>

15 tools, all read-only except `sync_now`:

`get_daily_overview` · `get_readiness` · `get_sleep` · `get_hrv` · `get_daily_metrics` · `get_intraday_heart_rate` · `list_workouts` · `get_workout` · `get_training_load` · `get_body_composition` · `get_trend` · `compare_periods` · `get_data_coverage` · `sync_now` · `garmin_raw`
</details>

---

## Roadmap

- [x] Garmin sync, history import, Claude connector, dashboard, morning brief, alerts
- [x] Guided setup (`init`) and health check (`doctor`)
- [ ] Apple Health
- [ ] Strength training load from a lifting log (sets × reps × weight)
- [ ] A service installer for Linux

## Development

```bash
uv sync --extra dev && uv run pytest -q
```

The tests use a fake Garmin Personal API. The end-to-end test runs the whole claude.ai flow over real HTTP: discovery, registration, the password page, token exchange, MCP tool calls, refresh-token rotation and the external sync trigger.

The store has five tables (`daily`, `sleep`, `hrv`, `workout`, `body`), plus `sample` for intraday series and `raw`, which keeps every Garmin response as it came. Every row carries its `source`. When sources overlap, each field comes from the highest-priority source that has a value (`PEPPERMINT_SOURCE_PRIORITY`).

## License

[MIT](LICENSE)
