# JARVIS SIP Voice Agent

**A self-hosted AI voice assistant that answers real phone calls, holds a natural conversation, and acts safely on your behalf.**

JARVIS registers a SIP account, answers inbound calls or places outbound calls on request, and bridges the audio to speech recognition, a tool-using language model, and text-to-speech. It runs headless in Docker - no microphone, sound card, or desktop session is required on the server.

## Features

- **Real SIP calls:** answers inbound calls and places outbound calls through a free `sip.linphone.org` account over TLS. Trigger outbound calls from anything that can send an HTTP request (`POST /call`).
- **Natural conversation:** Groq Whisper for speech recognition, Groq chat models for replies, and Fish Audio for speech synthesis. Optional Google Gemini chat fallback takes over when every Groq chat model is rate-limited.
- **Useful tools:** current weather, date/time, live web search, long-term memory, Google Calendar, proactive reminders, IMAP email checking and confirmed SMTP sending, plus an optional Windows PC bridge for opening apps and URLs, typing or pasting text, media keys, closing a specific Chrome tab, and YouTube search.
- **Proactive reminders and email alerts:** JARVIS stores reminders, calls you when one is due, and reads out a natural opener. It can also poll unread mail, triage it with the model, and call you about important messages.
- **Instagram DMs (optional):** a webhook answers direct messages through the same brain, with owner mode (restricted by sender ID) and an optional guest mode for business inquiries.
- **Persistent state:** memories, reminders, and seen email IDs live in a small SQLite database under `data/` (a Docker volume). Startup phrases are cached on disk for instant playback.
- **Privacy-minded defaults:** secrets come from environment variables only, the PC bridge requires a Bearer token on every request, and tools use strict allowlists rather than shell access.

## How it works

1. A call arrives over SIP (PJSIP with a null sound device) and JARVIS greets the caller, or an outbound call speaks the supplied message.
2. Voice activity detection cuts the caller's utterance after about 750 ms of silence. The audio is transcribed with Groq Whisper.
3. The chat model can call tools for up to three rounds, then answers in 1-2 short spoken sentences. A final round without tools produces the reply if needed.
4. The reply is cleaned of markdown, links, and raw JSON, synthesised by Fish Audio, converted to 16 kHz PCM, and streamed back into the call.
5. Speaking over JARVIS triggers barge-in and is treated as the next turn. Calls end on hang-up or after `MAX_CALL_MINUTES`.

JARVIS always addresses the caller as "sir". `OWNER_NAME` is optional and only feeds the speech-recognition hint and the model's persona prompt; it is never read aloud by default.

## Quickstart

### 1. Prerequisites

- Docker and Docker Compose on the host (the `pjsua2` Python wheel used by the real SIP stack is Linux x86_64).
- Two free SIP accounts on `sip.linphone.org`: one for **JARVIS** and one for **you** to answer on.
- A [Groq API key](https://console.groq.com/keys) for speech recognition and chat.
- A [Fish Audio API key](https://fish.audio/go-api) for text-to-speech.

Optional: a Gemini API key for chat fallback, a Google service account for Calendar, IMAP/SMTP mailboxes for email, Meta app credentials for Instagram DMs, and the PC bridge on a Windows laptop.

### 2. Configure

If you are using the published image directly (see [Run](#3-run)), skip the clone and just download the example env file into an empty folder:

```bash
curl -fsSL https://raw.githubusercontent.com/gimmiiee/reave-ai/main/.env.example -o .env
```

To build from source instead, clone the repository:

```bash
git clone <your-fork-or-repo-url> sip-agent
cd sip-agent
cp .env.example .env
```

Edit `.env` and set at least the required values. Use the `.env.example` comments for optional integrations and tuning.

```dotenv
SIP_USERNAME=your_jarvis_sip_username
SIP_PASSWORD=your_jarvis_sip_password
USER_SIP_URI=sip:your_personal_username@sip.linphone.org
GROQ_API_KEY=your_groq_api_key
FISH_API_KEY=your_fish_audio_api_key
TRIGGER_SECRET=replace_with_a_long_random_string
```

Generate a trigger secret with `openssl rand -hex 32`. Never commit `.env`.

Notes:

- `SIP_DOMAIN` defaults to `sip.linphone.org`, and SIP transport defaults to TLS on port 5061.
- `USER_SIP_URI` is who `POST /call` rings. Shorthand such as `yourname` expands to `sip:yourname@sip.linphone.org`.
- `TARGET_SIP_URI` is who proactive reminder and email announcement calls ring. When it is unset or blank, JARVIS uses `USER_SIP_URI`.
- To use a different SIP provider, see `SIP_REGISTRAR_URI`, `SIP_TRANSPORT`, `SIP_PORT`, and `SIP_TLS_CA_FILE` in `.env.example`.

### 3. Run

#### Option A: official image (no clone or fork needed)

Pull and run the official image directly:

```bash
docker pull ghcr.io/gimmiiee/reave-ai:latest
docker run -d --name jarvis --env-file .env -p 8080:8080 -v jarvis-data:/app/data --restart unless-stopped ghcr.io/gimmiiee/reave-ai:latest
docker logs -f jarvis
```

#### Option B: build from source with Docker Compose

```bash
docker compose up -d --build
docker compose logs -f jarvis
```

Check health:

```bash
curl -s http://127.0.0.1:8080/health
```

You should see JSON with `"ok": true` and `"sip_registered": true`. `"status": "waiting_for_registration"` means the process is up but SIP registration has not completed yet; check the logs for a 401/403 from your SIP provider.

### 4. Trigger a call

```bash
curl -s -X POST http://127.0.0.1:8080/call \
  -H "Content-Type: application/json" \
  -H "X-Trigger-Secret: $TRIGGER_SECRET" \
  -d '{"message": "Sir, you have a new email from the bank. Shall I read it to you?"}'
```

Successful responses return `{"ok":true,"status":"ringing",...}`. Other responses:

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `empty_message` / `message_too_long` | `message` is blank or longer than 1500 characters |
| 401 | `unauthorized` | Missing or wrong `X-Trigger-Secret` |
| 409 | `busy` | Another call is already in progress |
| 503 | `not_registered` / `unavailable` | SIP is not registered yet, or the agent is still starting |

For n8n or another automation tool, use an HTTP Request node with method `POST`, the URL of your `/call` endpoint, the `X-Trigger-Secret` header, and a JSON body containing `message`.

### 5. Talk to JARVIS

Call the JARVIS SIP account from Linphone and ask for things like "any important emails?", "what is the weather?", "remind me in 10 minutes to take my medicine", "open Chrome on my laptop", or "send Ali an email saying I will be late". For email sending, JARVIS reads back the mailbox, recipient, subject, and gist and waits for your explicit confirmation before calling `send_email`.

## Optional integrations

### PC bridge (Windows laptop)

The standalone bridge in [`pc_bridge/`](pc_bridge/README.md) listens on `127.0.0.1:8765`, requires `Authorization: Bearer <PC_BRIDGE_TOKEN>` on every request (including `GET /health`), and accepts only allowlisted actions. Set `PC_BRIDGE_URL` and `PC_BRIDGE_TOKEN` in `.env` to enable `pc_command`. For a remote SIP server, expose the bridge through an HTTPS tunnel and use that URL.

### Google Calendar

Enable the Google Calendar API, create a service account, download its JSON key, share the target calendar with the service account's `client_email` with "Make changes to events", and set `GOOGLE_CALENDAR_ID` plus `GOOGLE_CALENDAR_CREDENTIALS_JSON` (a file path or the one-line JSON). Calendar times use `Asia/Karachi` (PKT).

### Email

Set `EMAIL_ACCOUNTS_JSON` to a JSON list of mailboxes. Use app passwords, not your main account password.

```dotenv
EMAIL_ACCOUNTS_JSON=[{"name":"Work","imap_host":"imap.example.com","imap_port":993,"smtp_host":"smtp.example.com","smtp_port":465,"user":"you@example.com","pass":"app-password"}]
```

The background watcher checks unread mail from the last 24 hours every 5 minutes, uses Groq to triage it, and calls you about important messages. On first run for a mailbox it records existing unread mail as a baseline without calling. During a call, `check_emails` reports important messages and `send_email` sends only after confirmation.

### Instagram DMs

Set `IG_ACCESS_TOKEN` and `IG_VERIFY_TOKEN` to enable the webhook at `GET/POST /webhook/instagram`. Point a Meta app's Instagram webhook at `https://<your-host>/webhook/instagram`, subscribe to `messages`, and use the same verify token in the Meta dashboard. Recommended: set `IG_APP_SECRET` for `X-Hub-Signature-256` verification and `IG_ALLOWED_SENDER_ID` so only your own DMs reach the owner brain.

Replies are sent to `https://graph.facebook.com/v27.0/me/messages`, or to `https://graph.facebook.com/v27.0/<IG_ACCOUNT_ID>/messages` when `IG_ACCOUNT_ID` is set. Set `IG_ACCOUNT_ID` if your access token is scoped to an account-specific URL.

Guest mode is optional: setting `IG_GUEST_API_KEY` lets JARVIS answer DMs from senders outside `IG_ALLOWED_SENDER_ID` with a separate Groq key. `IG_GUEST_MODELS` and `IG_GUEST_RATE_LIMIT` tune the guest models and per-sender hourly limit. Set `COMPANY_NAME` to name the company in the guest persona and lead alerts; when it is blank, neutral wording is used.

### Gemini chat fallback

Set `GEMINI_API_KEY` to let chat turns switch to Gemini's OpenAI-compatible endpoint when every Groq chat model returns HTTP 429. `GEMINI_BASE_URL` overrides the endpoint (default `https://generativelanguage.googleapis.com/v1beta/openai/`). Speech recognition stays on Groq, and browser search is not added for Gemini.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `SIP_DOMAIN` | `sip.linphone.org` | SIP domain used to expand shorthand URIs |
| `SIP_USERNAME` | required | JARVIS SIP account username |
| `SIP_PASSWORD` | required | JARVIS SIP account password |
| `USER_SIP_URI` | required | The owner's SIP URI; `POST /call` rings this address |
| `TARGET_SIP_URI` | `USER_SIP_URI` when blank | Who reminder and email announcement calls ring |
| `OWNER_NAME` | `Owner` | Optional caller name used in prompts, outbound call context, and memory repair; not read aloud by default |
| `SIP_TRANSPORT` | `tls` | `tls`, `tcp`, or `udp` |
| `SIP_PORT` | `0` (auto) | Override only for a non-default provider |
| `SIP_REGISTRAR_URI` | auto | Override the registrar URI |
| `SIP_TLS_CA_FILE` | `/etc/ssl/certs/ca-certificates.crt` | CA bundle for TLS |
| `SIP_TLS_VERIFY` | `true` | Keep enabled unless debugging |
| `GROQ_API_KEY` | required | Groq key for speech recognition and chat |
| `GROQ_CHAT_MODEL` | `openai/gpt-oss-20b` | Primary chat model |
| `GROQ_FALLBACK_MODELS` | `openai/gpt-oss-120b,qwen/qwen3.8-27b` | Comma-separated Groq chat fallbacks on HTTP 429; blank disables model fallback |
| `GROQ_STT_MODEL` | `whisper-large-v3-turbo` | Speech-recognition model |
| `STT_LANGUAGE` | `en` | Whisper language hint |
| `GROQ_EMAIL_API_KEY` | `GROQ_API_KEY` | Optional separate Groq key for email triage |
| `GROQ_EMAIL_MODEL` | `GROQ_CHAT_MODEL` | Optional separate model for email triage |
| `GEMINI_API_KEY` | unset | Optional Gemini key enabling chat fallback when all Groq chat models are rate-limited |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai/` | Gemini OpenAI-compatible endpoint |
| `FISH_API_KEY` | required | Fish Audio key for text-to-speech |
| `FISH_VOICE_ID` | `2a035e6978154969b6a90e88f599e982` | Fish Audio voice |
| `FISH_MODEL` | `s3-pro-free` | Fish Audio model |
| `FISH_FORMAT` | `wav` | `wav` or `mp3` (both converted with ffmpeg) |
| `PC_BRIDGE_URL` | unset | Optional bridge action endpoint, e.g. `https://laptop.example/action` |
| `PC_BRIDGE_TOKEN` | unset | Required with `PC_BRIDGE_URL`; sent as `Authorization: Bearer` |
| `PC_BRIDGE_KEY` | unset | Legacy alias accepted when `PC_BRIDGE_TOKEN` is blank |
| `GOOGLE_CALENDAR_ID` | unset | Calendar ID to read and add events to |
| `GOOGLE_CALENDAR_CREDENTIALS_JSON` | unset | Service-account key file path or one-line JSON |
| `EMAIL_ACCOUNTS_JSON` | unset | JSON list of IMAP/SMTP mailboxes; unset disables email |
| `IG_ACCESS_TOKEN` | unset | Instagram system-user token for sending DMs |
| `IG_ACCOUNT_ID` | unset (blank uses `me`) | Account ID used in the Graph send URL |
| `IG_VERIFY_TOKEN` | unset | Secret echoed during webhook verification |
| `IG_APP_SECRET` | unset | Optional Meta app secret for `X-Hub-Signature-256` verification |
| `IG_ALLOWED_SENDER_ID` | unset | Optional comma-separated sender IDs allowed to use owner mode |
| `IG_GUEST_API_KEY` | unset | Optional separate Groq key enabling guest-mode DM replies |
| `IG_GUEST_MODELS` | guest default chain | Optional comma-separated models for guest DMs |
| `IG_GUEST_RATE_LIMIT` | `30` | Guest DMs allowed per sender per hour |
| `COMPANY_NAME` | unset | Optional company name in the Instagram guest persona and lead alerts |
| `TRIGGER_SECRET` | required | Checked against `X-Trigger-Secret` on `POST /call` |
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

## Running Tests

The unit and integration tests do not need `pjsua2`, a SIP account, or network access; HTTP calls are mocked and per-test data lives in temporary directories.

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

Tests use only placeholder values and never read your `.env`. To run the optional end-to-end loopback harness with the real PJSIP endpoint inside the Docker image:

```bash
docker build -t jarvis-sip-agent:latest .
docker run --rm -v "$PWD/tests/harness:/app/tests/harness:ro" jarvis-sip-agent:latest \
  bash -c "python tests/harness/loopback_agent.py inbound && python tests/harness/loopback_agent.py outbound"
```

## Security and Self-Hosting

- **Never commit secrets.** `.env`, `data/`, and `PC_BRIDGE_TOKEN` must stay out of git; `.gitignore` and `.dockerignore` already exclude `.env*` (except `.env.example`), `data/`, and local databases. See [SECURITY.md](SECURITY.md) for reporting vulnerabilities.
- **Protect the HTTP API.** `POST /call` is protected by `TRIGGER_SECRET`, but `docker-compose.yml` publishes port 8080 on all interfaces. For internet-facing hosts, bind `127.0.0.1:8080:8080` (or firewall the port) and put a TLS-terminating reverse proxy in front of it if other machines need access.
- **Protect the PC bridge.** It binds to `127.0.0.1` only, requires a non-empty token on every route, compares tokens in constant time, uses allowlists instead of shell commands, and never logs the token. Expose it through an HTTPS tunnel or reverse proxy when JARVIS runs on another host.
- **Lock down Instagram.** Set `IG_APP_SECRET` and `IG_ALLOWED_SENDER_ID` when using the webhook. Keep `IG_GUEST_API_KEY` unset if you do not want guest DMs answered.
- **Rotate credentials.** Use long random values for `TRIGGER_SECRET`, `IG_VERIFY_TOKEN`, `IG_APP_SECRET`, and `PC_BRIDGE_TOKEN`; rotate any key you suspect was exposed.
- **Self-hosting:** any Docker host works. The container runs as a non-root user, keeps state in the `jarvis-data` volume at `/app/data`, and reads configuration only from environment variables or `--env-file .env`. Delete the volume to reset memories, reminders, seen email state, and the phrase cache. The GitHub Actions workflow publishes the official image to `ghcr.io/gimmiiee/reave-ai:latest`; you can also build locally with `docker build`.

## Project Layout

```text
sip-agent/
  app/
    main.py            entry point: phrase cache -> SIP client -> reminder scheduler -> email watcher -> HTTP server
    config.py          environment parsing and validation
    sip_client.py      pjsua2 wrapper
    agent.py           CallSession: greeting, listening, barge-in, hang-up rules
    brain.py           Groq Whisper + chat + tool-calling loop + reminder/email openers
    tools.py           tool schemas and executors
    memory.py          SQLite storage for facts, reminders, and seen email IDs
    reminders.py       background reminder scheduler and outbound opener calls
    email_watcher.py   IMAP polling, triage, SMTP sending, and alert calls
    calendar_tool.py   Google Calendar integration
    instagram.py       optional Instagram DM webhook
    server.py          FastAPI: /health, /call, /webhook/instagram
    tts.py             Fish Audio client and phrase cache
    audio.py           audio bridge
    vad.py             energy-based voice activity detection
  pc_bridge/           Windows PC bridge server and documentation
  tests/               pytest suite and loopback harness
  Dockerfile, docker-compose.yml, .env.example, LICENSE, CONTRIBUTING.md, SECURITY.md
```

## License

MIT - see [LICENSE](LICENSE).
