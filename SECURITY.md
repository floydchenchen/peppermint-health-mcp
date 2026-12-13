# Security policy

Peppermint holds personal health data and is usually reachable from the internet, so security reports are welcome and are taken seriously.

## Reporting a vulnerability

Do not open a public issue. Use GitHub's private reporting instead: on this repository, open **Security → Report a vulnerability**. Include what an attacker can do, the steps to reproduce, and the version or commit.

You get a first answer within 7 days. A fix for a confirmed issue that exposes health data or credentials comes before any other work.

## What is in scope

- Getting health data, an OAuth token or a dashboard session without the owner password.
- Getting around the password lockout, the redirect-URI allow-list or the `Host` header check.
- Script injection in the dashboard or on the approval page.
- Secrets that leak into logs, error messages or files other users can read.

## Known trade-off: the lockout is global

After 5 wrong passwords in 15 minutes, sign-in is locked for everyone, the owner included. Behind Tailscale Funnel every request reaches Peppermint from 127.0.0.1, so there is no client address to lock out per attacker. This means someone who knows your address can keep you locked out, but cannot guess the password. To end a lockout at once, restart the service: `peppermint service install`.

## What to check in your own setup

- Run `peppermint doctor`. It reports a data folder or secrets file that other users can read.
- Expose only the Peppermint port (`tailscale funnel --bg 8765`), never the whole machine.
- Use a long owner password. It is the only thing between the internet and your data.
- Run `peppermint revoke-all` if you think a connected client or a dashboard session is compromised.
