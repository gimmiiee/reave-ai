# Security Policy

## Reporting a vulnerability

Please report security issues privately through GitHub's **Security** tab -> **Report a vulnerability** (private vulnerability reporting). Do not open a public issue for a suspected vulnerability. Include the affected component, reproduction steps, and potential impact.

## Secrets and private data

- Never commit `.env`, `data/`, or `PC_BRIDGE_TOKEN` (or any API key, SIP password, Instagram token, app secret, tunnel URL, or service-account key).
- `.env.example` contains placeholders only. Keep it that way.
- If you believe a credential was exposed, revoke and rotate it immediately, then review the repository history.
- Use long random values for `TRIGGER_SECRET`, `IG_VERIFY_TOKEN`, `IG_APP_SECRET`, and `PC_BRIDGE_TOKEN`. Generate one with `openssl rand -hex 32`.

## Deployment hardening

- Keep `PC_BRIDGE_URL` pointed at a bridge that listens only on `127.0.0.1`; expose it to a remote server through an HTTPS tunnel or reverse proxy and always require its Bearer token.
- Bind the HTTP API to `127.0.0.1` behind a reverse proxy, or restrict port `8080` with a firewall, and always protect `POST /call` with `TRIGGER_SECRET`.
- Set `IG_APP_SECRET` and `IG_ALLOWED_SENDER_ID` when the Instagram webhook is enabled.
- Run the container as the provided non-root user and keep the `jarvis-data` volume private.

Supported versions: the latest `main` branch. Security fixes are applied there first.
