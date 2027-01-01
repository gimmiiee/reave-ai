# JARVIS SIP Voice Agent

**A self-hosted AI voice assistant that answers and places real phone calls over SIP and acts safely on your behalf.**

## Features

- **Real SIP calls:** answers inbound calls and places outbound calls through a free `sip.linphone.org` account over TLS. Trigger calls from anything that can send an HTTP request (`POST /call`).
- **Natural conversation:** Groq Whisper for speech recognition, Groq chat models, and Fish Audio for speech, with optional Google Gemini chat fallback when every Groq chat model is rate-limited.
- **Useful tools:** weather, date/time, live web search, long-term memory, Google Calendar, reminders, IMAP email checking and confirmed SMTP sending, plus an optional Windows PC bridge.
- **Proactive reminders and email alerts:** calls you when a reminder is due and when important unread mail arrives. Reminders can be delivered as a SIP call or an Instagram DM.
- **Optional Instagram DMs:** the same brain answers direct messages, with an owner mode locked to your sender ID and an optional guest mode.
- **Private by default:** secrets live only in environment variables, the PC bridge requires a Bearer token, tools use strict allowlists instead of shell access, and memories, reminders, and seen email IDs stay in a local SQLite database inside a Docker volume.

## Quick Start (Official Image — No Clone Needed)

**You need:** Docker, two free SIP accounts on `sip.linphone.org` (one for JARVIS, one for you), a [Groq API key](https://console.groq.com/keys), and a [Fish Audio API key](https://fish.audio/go-api).

### 1. Download `.env` and fill in the required keys

```bash
curl -fsSL https://raw.githubusercontent.com/gimmiiee/reave-ai/main/.env.example -o .env
```

Open `.env` and set:

| Variable | Value |
| --- | --- |
| `SIP_USERNAME` | JARVIS's SIP account username |
| `SIP_PASSWORD` | JARVIS's SIP account password |
| `USER_SIP_URI` | Your own SIP URI; `POST /call` rings this address |
| `GROQ_API_KEY` | Your Groq key (speech recognition and chat) |
| `FISH_API_KEY` | Your Fish Audio key (text-to-speech) |
| `TRIGGER_SECRET` | A long random string; generate one with `openssl rand -hex 32` |

`USER_SIP_URI` accepts shorthand: `yourname` becomes `sip:yourname@sip.linphone.org`. Never commit `.env`.

### 2. Pull and run

```bash
docker pull ghcr.io/gimmiiee/reave-ai:latest
docker run -d --name jarvis --env-file .env -p 8080:8080 -v jarvis-data:/app/data --restart unless-stopped ghcr.io/gimmiiee/reave-ai:latest
```

### 3. Watch the logs

```bash
docker logs -f jarvis
```

Wait for SIP registration. You can also check `curl -s http://127.0.0.1:8080/health`: it should report `"ok": true` and `"sip_registered": true`. `"status": "waiting_for_registration"` means the process is up but SIP registration has not finished yet; a 401/403 in the logs points to your SIP credentials.

## Try It

Trigger a call to yourself:

```bash
curl -s -X POST http://127.0.0.1:8080/call \
  -H "Content-Type: application/json" \
  -H "X-Trigger-Secret: $TRIGGER_SECRET" \
  -d '{"message": "Sir, you have a new email from the bank. Shall I read it to you?"}'
```

A successful response looks like `{"ok":true,"status":"ringing",...}`.

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `empty_message` / `message_too_long` | `message` is blank or longer than 1500 characters |
| 401 | `unauthorized` | Missing or wrong `X-Trigger-Secret` |
| 409 | `busy` | Another call is already in progress |
| 503 | `not_registered` / `unavailable` | SIP is not registered yet, or the agent is still starting |

Then call JARVIS's SIP account from Linphone and talk normally: "what is the weather?", "remind me in 10 minutes to take my medicine", "any important emails?", "open Chrome on my laptop". JARVIS always addresses you as "sir". Before sending any email it reads back the mailbox, recipient, subject, and gist and waits for your explicit confirmation. Speaking over JARVIS interrupts it, and calls end on hang-up or after 30 minutes.

For n8n or another automation tool, use an HTTP Request node with method `POST`, your `/call` URL, the `X-Trigger-Secret` header, and a JSON body containing `message`.

<details>
<summary><strong>Optional settings</strong> (SIP overrides, models, calendar, email, Instagram, PC bridge, tuning)</summary>

A full commented list with defaults is in [`.env.example`](.env.example).

**SIP overrides**

| Variable | Default | Description |
| --- | --- | --- |
| `SIP_DOMAIN` | `sip.linphone.org` | SIP domain used to expand shorthand URIs |
| `TARGET_SIP_URI` | `USER_SIP_URI` when blank | Who reminder and email announcement calls ring |
| `OWNER_NAME` | `Owner` | Name used in prompts and the speech-recognition hint; never read aloud by default |
| `SIP_TRANSPORT` | `tls` | `tls`, `tcp`, or `udp` |
| `SIP_PORT` | `0` (auto) | Override only for a non-default provider |
| `SIP_REGISTRAR_URI` | auto | Override the registrar URI |
| `SIP_TLS_CA_FILE` | `/etc/ssl/certs/ca-certificates.crt` | CA bundle for TLS |
| `SIP_TLS_VERIFY` | `true` | Keep enabled unless debugging |

**Models and voice**

| Variable | Default | Description |
| --- | --- | --- |
| `GROQ_CHAT_MODEL` | `openai/gpt-oss-20b` | Primary chat model |
| `GROQ_FALLBACK_MODELS` | `openai/gpt-oss-120b,qwen/qwen3.8-27b` | Groq chat fallbacks on HTTP 429; blank disables model fallback |
| `GROQ_STT_MODEL` | `whisper-large-v3-turbo` | Speech-recognition model |
| `STT_LANGUAGE` | `en` | Whisper language hint |
| `GROQ_EMAIL_API_KEY` | `GROQ_API_KEY` | Optional separate Groq key for background email triage |
| `GROQ_EMAIL_MODEL` | `GROQ_CHAT_MODEL` | Optional separate model for email triage |
| `GEMINI_API_KEY` | unset | Enables Gemini chat fallback when every Groq chat model is rate-limited |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai/` | Gemini OpenAI-compatible endpoint |
| `FISH_VOICE_ID` | `2a035e6978154969b6a90e88f599e982` | Fish Audio voice |
| `FISH_MODEL` | `s3-pro-free` | Fish Audio model |
| `FISH_FORMAT` | `wav` | `wav` or `mp3` (both converted with ffmpeg) |

Gemini fallback applies to chat only: speech recognition stays on Groq, and browser search is not added for Gemini.

**Google Calendar**

Enable the Google Calendar API, create a service account, download its JSON key, share the target calendar with the service account's `client_email` ("Make changes to events"), then set `GOOGLE_CALENDAR_ID` and `GOOGLE_CALENDAR_CREDENTIALS_JSON` (a file path or the one-line JSON). Calendar times use `Asia/Karachi` (PKT).

**Email (IMAP + SMTP)**

Set `EMAIL_ACCOUNTS_JSON` to a JSON list of mailboxes; use app passwords, never your main account password. Leave it unset to disable email tools and announcement calls.

```dotenv
EMAIL_ACCOUNTS_JSON=[{"name":"Work","imap_host":"imap.example.com","imap_port":993,"smtp_host":"smtp.example.com","smtp_port":465,"user":"you@example.com","pass":"app-password"}]
```

The watcher checks unread mail from the last 24 hours every 5 minutes, triages it with Groq, and calls you about important messages. On first run for a mailbox it records existing unread mail as a baseline without calling. During a call, `check_emails` reports important messages and `send_email` sends only after confirmation.

**Instagram DMs**

Set `IG_ACCESS_TOKEN` and `IG_VERIFY_TOKEN` to enable the webhook at `GET/POST /webhook/instagram`. Point a Meta app's Instagram webhook at `https://<your-host>/webhook/instagram`, subscribe to `messages`, and use the same verify token in the Meta dashboard. Recommended: also set `IG_APP_SECRET` for `X-Hub-Signature-256` verification and `IG_ALLOWED_SENDER_ID` so only your own DMs reach the owner brain. Replies go to `https://graph.facebook.com/v27.0/me/messages`, or to `https://graph.facebook.com/v27.0/<IG_ACCOUNT_ID>/messages` when `IG_ACCOUNT_ID` is set (use this if your token is scoped to an account-specific URL).

| Variable | Default | Description |
| --- | --- | --- |
| `IG_ACCESS_TOKEN` | unset | Instagram system-user token for sending DMs |
| `IG_ACCOUNT_ID` | unset (blank uses `me`) | Account ID used in the Graph send URL |
| `IG_VERIFY_TOKEN` | unset | Secret echoed during webhook verification |
| `IG_APP_SECRET` | unset | Optional Meta app secret for `X-Hub-Signature-256` verification |
| `IG_ALLOWED_SENDER_ID` | unset | Optional comma-separated sender IDs allowed to use owner mode |
| `IG_GUEST_API_KEY` | unset | Optional separate Groq key enabling guest-mode DM replies |
| `IG_GUEST_MODELS` | `openai/gpt-oss-120b,openai/gpt-oss-20b` | Models for guest DMs |
| `IG_GUEST_RATE_LIMIT` | `30` | Guest DMs allowed per sender per hour |
| `COMPANY_NAME` | unset | Company name in the guest persona and lead alerts; blank uses neutral wording |

Guest mode is optional: setting `IG_GUEST_API_KEY` lets JARVIS answer DMs from senders outside `IG_ALLOWED_SENDER_ID` with that separate Groq key.

**PC bridge (Windows laptop)**

The standalone bridge in [`pc_bridge/`](pc_bridge/README.md) listens on `127.0.0.1:8765`, requires `Authorization: Bearer <PC_BRIDGE_TOKEN>` on every request (including `GET /health`), and accepts only allowlisted actions. Set `PC_BRIDGE_URL` (for example `http://127.0.0.1:8765/action`) and `PC_BRIDGE_TOKEN` to enable `pc_command`. For a remote SIP server, expose the bridge through an HTTPS tunnel and use that URL. `PC_BRIDGE_KEY` is accepted as a legacy alias when `PC_BRIDGE_TOKEN` is blank.

**Server and tuning**

| Variable | Default | Description |
| --- | --- | --- |
| `HTTP_HOST` | `0.0.0.0` | HTTP bind address |
| `HTTP_PORT` | `8080` | HTTP port |
| `GREETING` | `JARVIS here, sir. How may I help?` | First line on inbound calls |
| `ACK_ENABLED` | `false` | Play cached "Yes, sir." / "One moment, sir." while thinking |
| `ACK_DELAY_MS` | `250` | Delay before the acknowledgement phrase |
| `FILLER_DELAY_MS` | `1100` | Delay before the filler phrase |
| `BARGE_IN` | `true` | Allow the caller to interrupt JARVIS |
| `BARGE_IN_MS` | `600` | Speech duration needed to interrupt |
| `VAD_SILENCE_MS` | `750` | End-of-utterance silence |
| `VAD_MIN_SPEECH_MS` | `250` | Ignore shorter sounds |
| `VAD_MAX_UTTERANCE_S` | `25` | Hard cut-off for one utterance |
| `VAD_MIN_THRESHOLD_DB` | `-46` | VAD sensitivity threshold |
| `VAD_NOISE_MARGIN_DB` | `7` | Adaptive margin above the noise floor |
| `MAX_CALL_MINUTES` | `30` | Automatic hang-up |
| `MAX_HISTORY_MESSAGES` | `12` | Per-call conversation history sent to the model |
| `LOCAL_TIMEZONE` | `Asia/Karachi` | Timezone for time-aware goodbye replies |
| `DATA_DIR` | `./data` (`/app/data` in Docker) | Phrase cache, memory database, and email state |
| `MEMORY_DB_PATH` | `<DATA_DIR>/memory.db` | Override the SQLite database path |
| `EMAIL_STATE_PATH` | `<DATA_DIR>/email_watcher_state.json` | Override the email watcher state file |
| `FFMPEG_BIN` | `ffmpeg` | ffmpeg executable |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` for verbose logs |

</details>

<details>
<summary><strong>Build from source</strong> (Docker Compose)</summary>

The official image already contains everything, so this is only needed if you want to modify the code. Clone the repository, prepare `.env` from the included example, and build:

```bash
git clone <your-fork-or-repo-url> sip-agent
cd sip-agent
cp .env.example .env
docker compose up -d --build
docker compose logs -f jarvis
```

This builds the local image `jarvis-sip-agent:latest`. The GitHub Actions workflow publishes the official image to `ghcr.io/gimmiiee/reave-ai:latest` on every push to `main`.

</details>

<details>
<summary><strong>Running tests</strong></summary>

The unit and integration tests do not need `pjsua2`, a SIP account, or network access; HTTP calls are mocked and per-test data lives in temporary directories. They use only placeholder values and never read your `.env`.

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

To run the optional end-to-end loopback harness with the real PJSIP endpoint inside the Docker image:

```bash
docker build -t jarvis-sip-agent:latest .
docker run --rm -v "$PWD/tests/harness:/app/tests/harness:ro" jarvis-sip-agent:latest \
  bash -c "python tests/harness/loopback_agent.py inbound && python tests/harness/loopback_agent.py outbound"
```

</details>

<details>
<summary><strong>Self-hosting, security, and PC bridge notes</strong></summary>

- **Never commit secrets.** `.env`, `data/`, and `PC_BRIDGE_TOKEN` must stay out of git; `.gitignore` and `.dockerignore` already exclude `.env*` (except `.env.example`), `data/`, and local databases. Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
- **Protect the HTTP API.** `POST /call` is protected by `TRIGGER_SECRET`, but `docker-compose.yml` publishes port 8080 on all interfaces. For internet-facing hosts, bind `127.0.0.1:8080:8080` (or firewall the port) and put a TLS-terminating reverse proxy in front of it if other machines need access.
- **Protect the PC bridge.** It binds to `127.0.0.1` only, requires a non-empty token on every route, compares tokens in constant time, uses allowlists instead of shell commands, and never logs the token. See [pc_bridge/README.md](pc_bridge/README.md). Expose it only through an HTTPS tunnel or reverse proxy when JARVIS runs on another host.
- **Lock down Instagram.** Set `IG_APP_SECRET` and `IG_ALLOWED_SENDER_ID` when using the webhook. Keep `IG_GUEST_API_KEY` unset if you do not want guest DMs answered.
- **Rotate credentials.** Use long random values for `TRIGGER_SECRET`, `IG_VERIFY_TOKEN`, `IG_APP_SECRET`, and `PC_BRIDGE_TOKEN`; rotate any key you suspect was exposed.
- **Self-hosting:** any Docker host works (the `pjsua2` wheel is Linux x86_64). The container runs as a non-root user, keeps state in the `jarvis-data` volume at `/app/data`, and reads configuration only from environment variables or `--env-file .env`. Delete the volume to reset memories, reminders, seen email state, and the phrase cache.
- **Contributing:** see [CONTRIBUTING.md](CONTRIBUTING.md).

</details>

## License

MIT - see [LICENSE](LICENSE).
