# JARVIS SIP Voice Agent

**A self-hosted AI voice assistant that answers and places real phone calls over SIP and acts safely on your behalf.**

## Features

- **Real SIP calls:** answers inbound calls and places outbound calls through a free `sip.linphone.org` account over TLS. Trigger calls from anything that can send an HTTP request (`POST /call`).
- **Natural conversation:** Groq Whisper for speech recognition, Groq chat models, and Fish Audio for speech, with optional Google Gemini chat fallback when every Groq chat model is rate-limited.
- **Useful tools:** weather, date/time, live web search, long-term memory, Google Calendar, reminders, IMAP email checking and confirmed SMTP sending, optional music control on an Android phone (Metrolist / YouTube Music / YouTube / Spotify) and an optional Windows PC bridge.
- **Proactive reminders and email alerts:** calls you when a reminder is due and when important unread mail arrives. Reminders can be delivered as a SIP call or an Instagram DM.
- **Optional Instagram DMs:** the same brain answers direct messages, with an owner mode locked to your sender ID and an optional guest mode.
- **Private by default:** secrets live only in environment variables, the PC bridge requires a Bearer token, tools use strict allowlists instead of shell access, and memories, reminders, and seen email IDs stay in a local SQLite database inside a Docker volume.

## Quick Start (Official Image — No Clone Needed)

No coding needed. Follow these four steps and you will have JARVIS running in a few minutes. Everything runs inside Docker, a free app that keeps JARVIS in its own neat box on your computer so you never have to install Python or write any code.

### What you need first (accounts and free keys)

- [ ] **Two free Linphone SIP accounts** — create them at [sip.linphone.org](https://www.linphone.org) (these are the phone numbers JARVIS uses). One account is for **JARVIS**, the other is **yours**. Also install the free **Linphone app** on your phone or computer so you can call JARVIS.
- [ ] **A free Groq API key** — create one at [console.groq.com/keys](https://console.groq.com/keys). This is how JARVIS hears your voice and thinks.
- [ ] **A Fish Audio API key** — create one at [fish.audio/go-api](https://fish.audio/go-api). This gives JARVIS his voice.
- [ ] **A secret password of your own (`TRIGGER_SECRET`)** — invent any long random password (20+ letters and numbers is plenty). If you prefer, run `openssl rand -hex 32` in a terminal and copy the result.

### Step 1: Install Docker Desktop (one-time setup)

Docker is a free app that runs JARVIS in a neat box on your computer so you don't have to install Python or code.

1. Download **Docker Desktop** from [docker.com/products/docker-desktop](https://www.docker.com/products/docker-desktop/) for **Windows**, **Mac**, or **Linux**.
2. Install it. On **Windows**, just follow the installer prompts and restart your computer if it asks (Docker sets up WSL 2 automatically — no extra steps).
3. Open **Docker Desktop** and leave it **open and running in the background** whenever you want to use JARVIS.

Now open a terminal (the black window where you type commands):

- **Windows:** Press the Windows key, type `PowerShell`, press Enter.
- **Mac:** Press `Cmd + Space`, type `Terminal`, press Enter.
- **Linux:** Open your Terminal app.

Check that Docker is ready by typing this and pressing Enter:

```bash
docker version
```

If you see a version number, you're all set. If you see an error, make sure Docker Desktop is open and has finished loading, then try again.

### Step 2: Create a folder and your `.env` settings file

1. Create a new, empty folder on your **Desktop** and name it `jarvis`.
2. In the terminal, move into that folder:

```bash
cd Desktop/jarvis
```

3. Download the settings template into this folder, using **either** way below:

   - **Browser way (easiest):** open [https://raw.githubusercontent.com/gimmiiee/reave-ai/main/.env.example](https://raw.githubusercontent.com/gimmiiee/reave-ai/main/.env.example), save the page into your `jarvis` folder (right-click → Save As), then rename the file from `.env.example` to `.env`. On Windows, make sure it is not saved as `.env.txt`.
   - **Terminal way:** paste this and press Enter:

```bash
curl -fsSL https://raw.githubusercontent.com/gimmiiee/reave-ai/main/.env.example -o .env
```

4. Open the `.env` file in a text editor — **Notepad** on Windows (right-click the file → Open with → Notepad) or **TextEdit** on Mac.
5. Fill in these six lines using the accounts and keys from your checklist:

```dotenv
SIP_USERNAME=your_jarvis_sip_username
SIP_PASSWORD=your_jarvis_sip_password
USER_SIP_URI=sip:your_personal_username@sip.linphone.org
GROQ_API_KEY=your_groq_api_key
FISH_API_KEY=your_fish_audio_api_key
TRIGGER_SECRET=replace_with_a_long_random_string
```

What each one means:

- `SIP_USERNAME` and `SIP_PASSWORD`: the username and password of the SIP account you created **for JARVIS**.
- `USER_SIP_URI`: **your own** SIP address (the account for your phone). Shorthand like `yourname` becomes `sip:yourname@sip.linphone.org`. This is who JARVIS calls when triggered.
- `GROQ_API_KEY`: the Groq key you copied.
- `FISH_API_KEY`: the Fish Audio key you copied.
- `TRIGGER_SECRET`: the long random password you invented. Keep it handy — you will use it to make JARVIS call you.

6. Save the file. Never share or commit `.env` — it holds your passwords and keys.

### Step 3: Download and start JARVIS

Make sure your terminal is still inside the `jarvis` folder (if you opened a new terminal, run `cd Desktop/jarvis` first). These commands **must be run from the folder where `.env` is saved**. Paste them one at a time:

```bash
docker pull ghcr.io/gimmiiee/reave-ai:latest
```

```bash
docker run -d --name jarvis --env-file .env -p 8080:8080 -v jarvis-data:/app/data --restart unless-stopped ghcr.io/gimmiiee/reave-ai:latest
```

The first command downloads JARVIS (it may take a minute). The second starts him in the background. If you see an error saying `.env` was not found, you are in the wrong folder — run `cd Desktop/jarvis` and try the second command again.

### Step 4: Confirm it's working, and basic controls

Watch JARVIS start up:

```bash
docker logs -f jarvis
```

Wait for SIP registration to finish. Press `Ctrl + C` to stop watching the logs — JARVIS keeps running in the background. To check his health, open [http://127.0.0.1:8080/health](http://127.0.0.1:8080/health) in your browser: it should show `"ok": true` and `"sip_registered": true`. If it shows `"status": "waiting_for_registration"`, JARVIS is still starting or your SIP details need a check — a 401/403 in the logs points to the SIP username or password.

**How to stop, restart, or update later** (run these in the terminal):

```bash
docker stop jarvis
```

```bash
docker start jarvis
```

```bash
docker pull ghcr.io/gimmiiee/reave-ai:latest && docker rm -f jarvis
```

After that update command, start JARVIS again with the `docker run` command from Step 3. Your settings, memories, and reminders are kept in the `jarvis-data` volume, so updating does not erase them.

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

**Phone music bridge (Android, optional)**

Ask JARVIS to "play <song> on my phone" and it plays through Metrolist, YouTube Music, YouTube or Spotify (free Spotify opens its search page). The phone keeps an outbound long-poll connection to JARVIS, so no ports or VPN are needed and the phone stays unrooted. Set `DEVICE_TOKEN` in `.env`, restart JARVIS, then follow [`termux/README.md`](termux/README.md) to run `termux/jarvis-device.sh` in Termux. Play and volume work with plain Termux; pause, resume and skip are an optional Shizuku helper. Laptop music (`device: "laptop"`) reuses the PC bridge and needs no phone setup. Everyone cloning the repo can use this optional feature; skip it and nothing else changes.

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
