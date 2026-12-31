# JARVIS SIP Voice Agent

A small, Docker-ready Python service that turns JARVIS into a real phone caller.

- It registers a free [sip.linphone.org](https://sip.linphone.org) SIP account over TLS.
- When something triggers `POST /call` (an n8n workflow, a cron job, a script), it rings **your own Linphone account**, reads the message aloud when you answer, and then stays on the line for a normal back-and-forth conversation.
- You can also call the JARVIS account from Linphone and it answers and greets you.
- Speech-to-text and the conversation use **Groq** (Whisper `whisper-large-v3-turbo` + `openai/gpt-oss-20b`); the voice is **Fish Audio** (`s3-pro-free`). Both APIs are called over plain HTTPS, so the container needs no microphone, sound card or PulseAudio.
- Tools the model can use in real time: `get_weather` (Open-Meteo, Islamabad), `pc_command` (forwards an allowlisted command to your Windows laptop's PC Bridge - see `pc_bridge/`), `get_current_time` (date and time in Pakistan, PKT), `web_search` (live web results via `ddgs`), `remember_fact` and `forget_fact`, `list_calendar_events` and `create_calendar_event` for Google Calendar (service account), `set_reminder`, `list_reminders` and `cancel_reminder` for proactive reminder calls, and `check_emails` and `send_email` for your configured mailboxes.
- **Proactive reminders:** ask JARVIS to remind you of something ("remind me to take my medicine at 9:30 tonight"). A background check every 30 seconds rings `TARGET_SIP_URI` when the time comes, opens the call with a casual line written by Groq (not a robotic "Reminder:" message), and stays on the line so you can say "snooze it 10 minutes" or "got it, thanks".
- **Email monitoring and sending:** connect one or more IMAP/SMTP mailboxes with `EMAIL_ACCOUNTS_JSON`. Every 5 minutes JARVIS checks unread mail from the last 24 hours and asks Groq to triage each new message, ignoring promos, newsletters and automated noise. When an important email arrives (and no call is active), he rings `TARGET_SIP_URI` with a casual one-sentence opener naming the mailbox, sender and gist, and stays on the line so you can ask "who sent it?" or say "reply to that and tell him yes". During any call, "any important emails?" uses `check_emails`, and `send_email` sends a new mail or reply only after repeating back the mailbox, recipient, subject and summary for you to confirm.
- **Persistent memory:** facts the caller asks JARVIS to remember are stored in a small SQLite database at `data/memory.db` (the `jarvis-data` volume in Docker). They are injected into the system prompt at the start of every call. On startup any old memory mentioning the "Rilman" mishearing is replaced with "The user's name is spelled Ghilman and pronounced Ghilmaan."

Everything runs headless: SIP/RTP goes through PJSIP (pjsua2) with a null sound device, and audio is bridged directly as 16 kHz mono PCM.

---

## 1. Create the SIP accounts (one-time)

You need **two** free accounts on `sip.linphone.org`:

1. **JARVIS account** - the identity the agent registers with (for example `jarvis-abc123`). Create it from the Linphone app (Account Assistant -> "Create a free SIP account") or at the account manager, then note the username and password.
2. **Your personal account** - the phone you answer on, already signed in on the Linphone app on your phone/desktop. Note its SIP address, for example `sip:yourname@sip.linphone.org`.

> Use a separate account for JARVIS. If two devices register the same account, calls ring on whichever registered last.

The agent talks SIP over **TLS on port 5061** (`SIP_REGISTRAR_URI=sip:sip.linphone.org;transport=tls`), which is the transport that works from typical cloud servers.

## 2. Get the API keys

| Service | Where | Variable |
| --- | --- | --- |
| Groq (STT + chat) | https://console.groq.com/keys | `GROQ_API_KEY` |
| Groq (optional, email triage) | https://console.groq.com/keys | `GROQ_EMAIL_API_KEY` |
| Fish Audio (TTS) | https://fish.audio/go-api | `FISH_API_KEY` |

`FISH_VOICE_ID=88b183bfbdda44a09ad4474712b967f4` and `FISH_MODEL=s3-pro-free` are pre-filled in `.env.example`.

## 3. Configure

```bash
cd sip-agent
cp .env.example .env
nano .env        # or any editor
```

Minimum values to change in `.env`:

```dotenv
SIP_DOMAIN=sip.linphone.org
SIP_USERNAME=your_jarvis_sip_username
SIP_PASSWORD=your_jarvis_sip_password
USER_SIP_URI=sip:your_personal_username@sip.linphone.org
GROQ_API_KEY=gsk_...
FISH_API_KEY=...
TRIGGER_SECRET=some-long-random-string
```

Optional:

```dotenv
# Forward laptop commands to the PC bridge in pc_bridge/ (or an HTTPS tunnel in front of it).
# Leave unset to disable pc_command. PC_BRIDGE_KEY is still read as a legacy alias.
PC_BRIDGE_URL=http://127.0.0.1:8765/action
PC_BRIDGE_TOKEN=your_bridge_token

# Who proactive reminder calls ring. Defaults to sip:ghilman@sip.linphone.org.
TARGET_SIP_URI=sip:your_personal_username@sip.linphone.org

# Google Calendar via a service account. Leave unset to disable the calendar tools.
GOOGLE_CALENDAR_ID=your-calendar-id@group.calendar.google.com
GOOGLE_CALENDAR_CREDENTIALS_JSON=/path/inside/container/to/service-account.json

# Email monitoring, triage and sending. Leave unset to disable the email tools and calls.
EMAIL_ACCOUNTS_JSON=[{"name":"Work","imap_host":"imap.example.com","smtp_host":"smtp.example.com","user":"you@example.com","pass":"app-password"}]

# Separate Groq key/model for email triage only. Both fall back to GROQ_API_KEY / GROQ_CHAT_MODEL.
GROQ_EMAIL_API_KEY=gsk_...
GROQ_EMAIL_MODEL=openai/gpt-oss-20b

# Chat models tried in order when GROQ_CHAT_MODEL hits a 429 rate limit (blank disables fallback).
GROQ_FALLBACK_MODELS=openai/gpt-oss-120b,qwen/qwen3.8-27b

# Google Gemini (OpenAI-compatible endpoint) chat fallback used only when every Groq chat model
# is rate-limited. Leave GEMINI_API_KEY unset to disable it; GEMINI_BASE_URL overrides the endpoint.
GEMINI_API_KEY=...
# GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
```

### Google Calendar (optional)

1. In [Google Cloud Console](https://console.cloud.google.com/), enable the **Google Calendar API** and create a **service account**.
2. Create a JSON key for that service account and download it (mount it into the container, e.g. `./secrets/google-calendar.json:/run/secrets/google-calendar.json:ro`).
3. In Google Calendar, share the calendar you want JARVIS to use with the service account's `client_email` and give it **Make changes to events**. Use that calendar's ID (or the service account email for its own calendar) as `GOOGLE_CALENDAR_ID`.
4. Set `GOOGLE_CALENDAR_CREDENTIALS_JSON` to the path of the key file or to the one-line JSON itself.

All calendar times use Pakistan time (`Asia/Karachi`, PKT). If the variables are missing, JARVIS simply says the calendar is not connected yet.

Generate a trigger secret with `openssl rand -hex 32`. Never commit `.env`.

## 4. Run it (Linux server with Docker)

```bash
# from the sip-agent folder that contains docker-compose.yml and .env
docker compose up -d --build
docker compose logs -f jarvis
```

On startup you should see the phrase cache warm up, the SIP worker start, and a registration line. Check it:

```bash
curl -s http://127.0.0.1:8080/health
```

```json
{"ok":true,"status":"ok","version":"1.0.0","sip_registered":true,"registration":{"code":200,"reason":"OK","expiration":300},"call_active":false,"call_direction":""}
```

`"status":"waiting_for_registration"` means the process is up but the SIP REGISTER has not succeeded yet - the logs show the SIP response code (a wrong password returns 403/401 from `sip.linphone.org`).

Plain commands without Compose:

```bash
docker build -t jarvis-sip-agent:latest .
docker run -d --name jarvis-sip-agent --restart unless-stopped \
  --env-file .env -p 127.0.0.1:8080:8080 \
  -v jarvis-data:/app/data \
  jarvis-sip-agent:latest
```

> Binding `127.0.0.1:8080` keeps `/call` private to the server. If your automation (n8n, etc.) runs on another machine, put the endpoint behind a reverse proxy with HTTPS, or open the port in the firewall and rely on `TRIGGER_SECRET`.

### Published image (GitHub Container Registry)

Every push to `main` (or a manual run via **Actions -> Publish Docker image to GHCR -> Run workflow**) builds this folder's `Dockerfile` and publishes:

```
ghcr.io/gimmiiee/reave-ai:latest
```

The workflow lives in `.github/workflows/docker-publish.yml` and logs in with the built-in `GITHUB_TOKEN`. If your host (for example Altare.gg Docker Apps) cannot pull a private package, either make the package public under GitHub -> your profile -> Packages -> `reave-ai` -> Package settings -> Change visibility, or add GitHub Container Registry credentials to the host.

To run the published image instead of building locally:

```bash
docker pull ghcr.io/gimmiiee/reave-ai:latest
docker run -d --name jarvis-sip-agent --restart unless-stopped \
  --env-file .env -p 127.0.0.1:8080:8080 \
  -v jarvis-data:/app/data \
  ghcr.io/gimmiiee/reave-ai:latest
```

For Altare.gg Docker Apps, use the same image with container port `8080` (health check `/health`), the environment variables from section 3, and optionally a volume mounted at `/app/data` to keep the phrase cache. On a cloud host that needs a public endpoint, bind `0.0.0.0:8080` (the image default) and keep `/call` protected by `TRIGGER_SECRET`.

## 5. Trigger a call

`POST /call` rings `USER_SIP_URI`. When you answer, JARVIS reads `message` aloud and then keeps listening so you can talk back.

```bash
curl -s -X POST http://127.0.0.1:8080/call \
  -H "Content-Type: application/json" \
  -H "X-Trigger-Secret: $TRIGGER_SECRET" \
  -d '{"message": "Sir, you have a new email from the bank. Shall I read it to you?"}'
```

```json
{"ok":true,"status":"ringing","calling":"sip:your_personal_username@sip.linphone.org"}
```

### Responses

| Status | `error` | Meaning |
| --- | --- | --- |
| 200 | - | Call is ringing |
| 400 | `empty_message` / `message_too_long` | `message` is blank or longer than 1500 characters |
| 401 | `unauthorized` | Missing or wrong `X-Trigger-Secret` |
| 409 | `busy` | Another call is already in progress |
| 503 | `not_registered` / `unavailable` | SIP account not registered yet, or agent is starting |

### n8n

Add an **HTTP Request** node:

- Method: `POST`
- URL: `http://<server>:8080/call` (or your HTTPS proxy URL)
- Send Headers: `X-Trigger-Secret` = your secret
- Send Body: JSON, e.g. `{"message": "Sir, you have a new email from {{ $json.from }} about {{ $json.subject }}."}`

## 6. What happens on a call

1. **Inbound (you call JARVIS):** the call is answered immediately, JARVIS speaks `GREETING` (`JARVIS here, sir. How may I help?`) from the startup phrase cache, so answering never waits for a live Fish Audio request. A second simultaneous call gets "486 Busy Here".
2. **Outbound (`POST /call`):** JARVIS speaks `message` as soon as you answer. Proactive reminder calls and important-email announcement calls work the same way, except the first line is written by Groq for that reminder or email (see sections 7 and 8).
3. **Listening:** voice activity detection cuts an utterance after about `VAD_SILENCE_MS` (750 ms) of silence, so mid-sentence pauses are not treated as the end of a turn. The PCM is sent to Groq Whisper with a `prompt` name hint (`Caller name is Ghilman (pronounced Ghilmaan). Assistant name is JARVIS.`) so "Ghilman" is not misheard.
   - In speech JARVIS always addresses the caller as "sir", never by name, and only spells out "G-H-I-L-M-A-N" when asked (the name is used only in stored facts). When a remembered fact changes, he calls `forget_fact` on the old value and `remember_fact` with the new one, then confirms in one short sentence.
4. **Thinking:** the LLM may call tools in real time - `get_weather`, `pc_command`, `get_current_time`, `web_search`, `remember_fact`, `forget_fact`, `list_calendar_events`, `create_calendar_event`, `set_reminder`, `list_reminders`, `cancel_reminder`, `check_emails` or `send_email` - for up to 3 tool rounds per turn, then answers in plain prose. JARVIS waits quietly and goes straight into the actual reply. Optionally set `ACK_ENABLED=true` and, if thinking takes longer than `ACK_DELAY_MS` / `FILLER_DELAY_MS`, he plays two pre-rendered phrases ("Yes, sir." then "One moment, sir.") from the cache in `/app/data` so the line never goes quiet.
5. **Speaking:** the reply (1-2 short sentences) is cleaned so no markdown, URLs or raw JSON can be spoken, then synthesised by Fish Audio, converted to 16 kHz PCM by ffmpeg and streamed into the call.
6. **Barge-in:** if you start talking while JARVIS is speaking (600 ms of speech), playback stops and what you said is treated as the next question.
7. **Errors:** a tool/API failure is spoken as a short apology and is not remembered in the conversation history. The call stays up. The call ends automatically after `MAX_CALL_MINUTES` (30) or when either side hangs up.

History keeps the last `MAX_HISTORY_MESSAGES` (12) messages per call. The only things that carry over between calls are the facts stored in `data/memory.db` (table `memories`, written by `remember_fact` and removed by `forget_fact`) pending reminders (table `reminders`) and already-triaged email Message-IDs (table `seen_emails` + `data/email_watcher_state.json`); delete those files or the `jarvis-data` volume to wipe them.

When the caller says goodbye ("bye", "goodbye", "good bye", "see you", "hang up", optionally with politeness like "okay, bye" or "thanks, goodbye"), the session answers with a fixed time-aware farewell in the caller's local timezone (`LOCAL_TIMEZONE`, default `Asia/Karachi`, UTC+5) **without spending a Groq chat request**: "Goodbye, sir. Have a good morning." from 05:00 to 11:59, "Goodbye, sir. Have a good afternoon." from 12:00 to 16:59, "Goodbye, sir. Good evening." from 17:00 to 20:59, and "Goodbye, sir. Good night." from 21:00 to 04:59. The same rule is in the prompt as a backup.

### Groq rate limits

Every Groq request (speech recognition, chat and the reminder or email opener) goes through one wrapper. For chat completions the wrapper walks the model chain `[GROQ_CHAT_MODEL, *GROQ_FALLBACK_MODELS]` (the fallbacks default to `openai/gpt-oss-120b,qwen/qwen3.8-27b`; duplicates and the primary model are skipped): a 429 rate limit immediately tries the next model with no multi-second pause and logs the switch, for example `Groq rate limit (429) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b`. Only when **every** model in the chain is rate-limited does the wrapper move on. If `GEMINI_API_KEY` is set, chat turns switch immediately to Gemini's OpenAI-compatible endpoint (`GEMINI_BASE_URL`, default `https://generativelanguage.googleapis.com/v1beta/openai/`), trying `gemini-3.5-flash-lite` and then `gemini-3.1-flash-lite`; only Gemini's own chain is retried (2.0 seconds then 3.5 seconds) when both Gemini models are rate-limited, and Groq is not tried again for that request. Without a Gemini key it waits and retries the Groq chain, up to twice, waiting 2.0 seconds and then 3.5 seconds so Groq's per-minute window can clear (speech recognition has no model chain, never uses Gemini, and simply retries the same way; server errors and network blips get a single shorter 0.8 second pause). If the request is still rate-limited after the second retry (or after Gemini's retries when Gemini is configured), it gives up politely: a chat turn speaks the short apology, unless a tool already returned ok=True earlier in that turn, in which case JARVIS gives a brief confirmation such as "Done, sir." instead of the apology; a reminder or email call falls back to its plain opener. To stay under Groq's free-tier tokens-per-minute limit, the prompt also keeps recent history lean: only the last `MAX_HISTORY_MESSAGES` (12, down from 16) messages of the call are sent on each turn. Email triage (the background watcher and `check_emails`) authenticates with `GROQ_EMAIL_API_KEY` and `GROQ_EMAIL_MODEL` when set, falling back to `GROQ_API_KEY` and `GROQ_CHAT_MODEL`; giving triage its own key keeps background email checks on a separate Groq quota from live calls. Background email triage calls Groq directly without the retry. If that request fails or the answer is unreadable (for example a 429), nothing is recorded for that email: it stays unseen, the watcher skips the rest of that poll and retries on its next 5-minute pass, so an important email is never lost to a transient rate limit. During a live call, `check_emails` also limits itself to at most 3 new emails triaged with a 0.8 second pause between requests, leaving the rest unseen for the background watcher, so it does not compete with the voice conversation for the same per-minute quota.

## 7. Proactive reminders

Ask JARVIS during a call to remind you about something - "remind me to take my medicine at 9:30 tonight", "remind me in 5 minutes to check the oven", "snooze it 10 minutes". The system prompt carries the current date and time in Pakistan (PKT) on every turn under `CURRENT DATE AND TIME`, so the model works out relative or vague times ("in 5 minutes", "in an hour", "tonight at 10", "tomorrow at 8") directly and calls `set_reminder` with an ISO 8601 timestamp in PKT - no extra `get_current_time` round, which keeps Groq request counts (and 429 rate limits) down. `get_current_time` stays available for when the caller explicitly asks for the clock. "Tonight at 10" means 10 PM PKT today, or tomorrow if it is already past 10 PM. JARVIS replies with a short confirmation such as "Reminder set for 9:30 PM."

Reminders are stored in the `reminders` table of the same `data/memory.db` (`id`, `message`, `trigger_at_iso`, `done`, `created_at`) and are listed soonest first.

Every 30 seconds the scheduler checks for due reminders:

- If a call is already active, or the SIP account is not registered yet, it leaves the reminder pending and tries again on the next tick.
- Otherwise it marks the reminder done **first** (so a reminder can never ring twice), asks Groq for a casual, varied one-sentence opener that addresses the caller as "sir" - for example "Just a quick nudge, sir: take your medicine." - and dials `TARGET_SIP_URI`.
- When you answer, JARVIS speaks that opener through Fish Audio TTS, then stays on the line and treats the call like any other: saying "snooze it 10 minutes" sets a fresh reminder for now plus that delay with the same message, and "got it, thanks" just ends the call.
- The call's conversation history starts with a system note: "You placed this outbound call to remind Ghilmaan about: '<reminder message>'. You already opened the call by saying: '<opener>'." (followed by the opener as an assistant turn). That note stays pinned even when old turns are trimmed, so "why did you call?" or "did I tell you something?" is answered from the call itself instead of re-reading `list_reminders`.
- If Groq is unreachable the opener falls back to "Just a quick nudge, sir: <message>."
- One reminder is dispatched per tick, the soonest due one first.

During any call, `list_reminders` reads out the pending reminders ("number 1, Call Ali, tomorrow at 10:00 AM") and `cancel_reminder` removes one by its number.

| Variable | Default | Notes |
| --- | --- | --- |
| `TARGET_SIP_URI` | `sip:ghilman@sip.linphone.org` | Who reminder and email announcement calls ring. Shorthand `name` becomes `sip:name@sip.linphone.org`. Optional |

Reminder calls rely on the same SIP account and API keys as everything else; set `TARGET_SIP_URI` if your Linphone username is not `ghilman`.

### PC Bridge protocol

`pc_command` sends this JSON to `PC_BRIDGE_URL` with header `Authorization: Bearer <PC_BRIDGE_TOKEN>`:

```json
{"action": "open_app", "target": "notepad", "text": ""}
```

`action` is one of `open_app` (chrome, thunderbird, notepad, calculator, explorer, terminal, vscode), `open_url` (http/https only), `type_text` (`text` up to 3000 chars pasted via the clipboard; optional `target` = keyword from the window title to focus first, optional `submit` = true to press Enter afterwards), `youtube_search` (`text` = query; opens YouTube results directly in Chrome), `press_keys` (an allowlisted combo such as `ctrl+l`, `alt+tab`, `ctrl+shift+t`; `win+r` and other shell-opening shortcuts are rejected), `media` (play_pause, next, previous, volume_up, volume_down, mute), `close_tab` (a case-insensitive keyword from a Google Chrome tab title; closes exactly that tab via Windows UI Automation and never presses `ctrl+w` when no tab matches), `status`, `system_status` (battery, CPU, RAM, local time), `lock`, `hibernate` (`shutdown /h`) or `sleep`. JARVIS only uses `press_keys` `ctrl+w` when asked to close the current/active tab; named tabs always go through `close_tab`.

The standalone bridge lives in [`pc_bridge/`](pc_bridge/README.md). It is a Python server that listens on `127.0.0.1:8765` (standard library only, apart from the optional `uiautomation` package used by `close_tab` and by `type_text`'s optional window focus), requires `Authorization: Bearer <PC_BRIDGE_TOKEN>` on every request (including `GET /health`), and never runs shell commands: apps, URLs and key combinations are strict allowlists. For a SIP agent running on a remote server, expose it through an HTTPS tunnel; `POST /`, `/action`, `/run` and `/command` are all accepted. The older PWA in the repository root still sends `X-API-Key`, which this bridge deliberately rejects. Startup, tunnel and Task Scheduler steps are in [`pc_bridge/README.md`](pc_bridge/README.md).

---

## 8. Email (IMAP monitoring, triage and sending)

Set `EMAIL_ACCOUNTS_JSON` to a JSON list of the mailboxes JARVIS should watch and send from:

```dotenv
EMAIL_ACCOUNTS_JSON=[{"name":"Work","imap_host":"imap.example.com","imap_port":993,"smtp_host":"smtp.example.com","smtp_port":465,"user":"you@example.com","pass":"app-password"}]
```

- `name` is what you and the model call the mailbox ("Work", "Personal"). `user` / `pass` are the mailbox login - use an app password from your provider, never your main account password.
- `imap_port` defaults to 993 and `smtp_port` to 465; both use SSL. If `smtp_host` is omitted it falls back to `imap_host`.
- Leave the variable unset to turn email off. Bad entries are skipped with a log warning; if none are valid, JARVIS says email is not set up yet.
- Only Python's built-in `imaplib` and `smtplib` over SSL are used. Every IMAP/SMTP call runs on a worker thread, so a slow mail server can never block a live phone call.

### Background watcher

Every 5 minutes the watcher checks each configured mailbox and triages new mail with Groq (`GROQ_EMAIL_MODEL`, falling back to `GROQ_CHAT_MODEL`; default `openai/gpt-oss-20b`), using `GROQ_EMAIL_API_KEY` if set or else `GROQ_API_KEY`:

- Only **unread** (`UNSEEN`) messages from the last 24 hours are considered, newest first, fetched read-only with `BODY.PEEK[]` so checking mail never marks it read in your mail app. Up to 25 messages per mailbox are inspected and each body is trimmed to about 400 characters of plain text.
- **Startup baseline:** on the first poll for a mailbox with no saved state (fresh container, wiped data volume, missing or corrupt state file), every unread email currently in that mailbox is recorded as seen **without** triaging it or placing any call, so a restart or redeploy never rings about old mail. Only mail that arrives after the baseline is announced. If the mail server cannot be read during the baseline, that mailbox stays unannounced and the baseline is retried on the next tick.
- **Persistent seen state:** the watcher keeps each mailbox's seen Message-IDs and last-alerted time in a small JSON file at `EMAIL_STATE_PATH` (default `<DATA_DIR>/email_watcher_state.json`, inside the `jarvis-data` volume in Docker), written atomically. On restart it loads that file first; even if `memory.db` is lost, already-seen mail is not triaged or announced again. Every Message-ID is also written to the `seen_emails` table in `data/memory.db` (first write wins). Mail without a Message-ID header gets a stable synthetic one.
- **Filtered noise:** routine automated Google "You shared some Google Account data with ..." / "shared your account data with" / "shared account data with" notifications from `noreply-accounts@google.com` are ignored by a deterministic pre-filter (no Groq request) and recorded as not important; the triage prompt says the same. Real Google security alerts (suspicious sign-ins, password changes, 2FA disabled, new unrecognized devices) are not matched and alert normally.
- Groq decides whether each email is `important` and writes a one-sentence spoken summary. Promotions, newsletters and automated noise are marked not important. If the Groq triage request fails (a 429, a network error, an unreadable answer), that email is not recorded at all; the watcher stops that poll and tries again on the next 5-minute pass.
- When an important email arrives, no call is active, SIP is registered and at least 10 minutes have passed since the last announcement call, Groq writes a casual one-sentence opener addressing the caller as "sir" and naming the mailbox, sender and gist, and JARVIS rings `TARGET_SIP_URI`. If Groq fails: "Quick heads-up, sir, from your Work mailbox: Ali asked if you are free for dinner tonight."
- One call is placed per tick; if several important emails arrive together, the rest wait out the 10-minute cooldown.

### What the announcement call knows

The call's conversation history starts with a system note (followed by the opener as an assistant turn):

> You placed this outbound call because an important email just arrived in Ghilmaan's Work mailbox. It is from Ali Khan <ali@example.com>, subject 'Dinner tonight?', message ID <abc123@example.com>. Summary: Ali asked if you are free for dinner tonight. You already opened the call by saying: '<opener>'. If Ghilmaan asks who sent it, tell him the sender and the summary; if he asks you to reply, compose the email with send_email from the Work mailbox and pass in_reply_to as the message ID <abc123@example.com>.

Like the reminder note, it stays pinned when old turns are trimmed (and takes precedence over a reminder note), so "who sent it?" and "reply to that and tell him eight works" are handled from the call itself.

### What JARVIS knows about your mailboxes

The system prompt ends with a `CONFIGURED MAILBOXES` section built from `EMAIL_ACCOUNTS_JSON`: one `- Name: address` line per mailbox (for example `- Gmail: you@gmail.com`, `- Support: help@yourdomain.com`). **Only names and addresses are included - never passwords or server settings.** This lets you say "check my Gmail" or "email my Support mail" and have JARVIS map it to the right mailbox without asking you to spell out your own address. If no mailboxes are configured, the section says so plainly.

### Checking and sending during a call

- `check_emails(mailbox_name?)` answers "any important emails?" or "check my work mail": it looks at unread mail from the last 24 hours in one mailbox or all of them, reuses the stored triage for anything already seen (no Groq request for those), and reports only the important messages with sender and gist. A mailbox that cannot be reached is reported plainly.
- To keep a live call from colliding with the voice conversation's Groq quota, `check_emails` triages at most **3 new emails** per call and pauses **0.8 seconds** between triage requests. Any further new emails are left unseen and the answer says how many "have not been checked yet; they will be checked again shortly" - the background watcher picks them up on its full pass. If a triage request fails (for example a 429), `check_emails` stops asking Groq for the rest of that call and leaves those emails unseen to be retried, instead of recording them as not important.
- `send_email(mailbox_name, to_address, subject, body, in_reply_to?)` sends a new email or a reply from a configured mailbox. **Confirmation comes first:** the system prompt forbids calling `send_email` on the turn you ask to send; JARVIS first reads back the sender mailbox, recipient address, subject and body or a one-sentence summary and ends his turn. The tool is only called after you give an explicit "yes" or clear confirmation on a later turn (and never on a correction alone). When replying to an announced email, the same mailbox and the email's Message-ID are passed as `in_reply_to` (the `In-Reply-To` / `References` headers are set). Invalid recipients, an empty body and SMTP failures are spoken as short plain errors without leaking server details; a malformed reply id falls back to sending a plain new email.

| Variable | Default | Notes |
| --- | --- | --- |
| `EMAIL_ACCOUNTS_JSON` | unset | JSON list of mailboxes (`name`, `imap_host`, `imap_port`, `smtp_host`, `smtp_port`, `user`, `pass`). Optional; unset disables email tools and calls |

Email triage (both the background watcher and `check_emails`) uses `GROQ_EMAIL_API_KEY` and `GROQ_EMAIL_MODEL` when set, falling back to `GROQ_API_KEY` and `GROQ_CHAT_MODEL`; the email opener still uses `GROQ_API_KEY` / `GROQ_CHAT_MODEL`. A separate email key keeps background triage from competing with live SIP calls for the same Groq rate limit. Announcement calls ring the same `TARGET_SIP_URI` as reminders.

---

## 9. Instagram DMs (optional webhook)

JARVIS can answer Instagram direct messages from the same HTTP server (port 8080) through the **same brain as phone calls**: the same `pc_bridge` laptop tools, the same Groq fallback models on a 429 and the same "sir" persona. Replies are plain text (Instagram has no voice), cut to Instagram's 1000-character limit and sent as `{"recipient": {"id": sender_id}, "message": {"text": reply}}` to `POST https://graph.facebook.com/v25.0/me/messages`.

One-time setup:

1. Create a free Meta app at developers.facebook.com with the **Instagram** product and link your Instagram professional (Business/Creator) account. Use a **system-user access token** with messaging permissions as `IG_ACCESS_TOKEN` (short-lived user tokens expire; the system-user token does not).
2. Pick any long random string for `IG_VERIFY_TOKEN` in `.env` and paste the same value into the Meta app's webhook **Verify token** field.
3. Expose port 8080 over HTTPS (the same tunnel or reverse proxy you use for `POST /call`) and set the webhook callback URL to `https://<your-host>/webhook/instagram`, subscribed to the `messages` field.
4. Recommended: set `IG_APP_SECRET` (Meta app dashboard -> App settings -> Basic -> App secret) so every POST must carry a valid `X-Hub-Signature-256`, and set `IG_ALLOWED_SENDER_ID` to your own Instagram-scoped ID so only you can trigger JARVIS (and with it `pc_command` on your laptop).

`GET /webhook/instagram` is Meta's verification handshake: when `hub.mode=subscribe` and `hub.verify_token` equals `IG_VERIFY_TOKEN`, it returns `hub.challenge` as plain text with HTTP 200; anything else gets 403.

`POST /webhook/instagram` handles incoming DMs:

- If `IG_APP_SECRET` is set, the raw body must match the `X-Hub-Signature-256` header (hex HMAC-SHA256 with a `sha256=` prefix) or the request is rejected with 403 before anything else happens.
- Echoes of the bot's own messages (`is_echo: true`), read and reaction receipts, attachment-only events, empty or non-text events and duplicate message IDs are acknowledged with 200 and ignored. DMs from anyone other than `IG_ALLOWED_SENDER_ID` (when set) are ignored the same way - no brain call, so no access to `pc_bridge`.
- The route answers `200 {"ok": true, "status": "accepted", "messages": N}` straight away; JARVIS thinks and sends the reply in a background task, so Meta never times out or retries.
- Each sender has their own short history: the last **6 exchanges** (12 messages) are sent along with the next DM. A turn whose reply could not be sent is not remembered.
- If the brain fails (for example every Groq model is rate-limited after its retries) or the Graph API rejects the send, the failure is logged and nothing is sent; the webhook has already returned 200.

```bash
# What Meta calls to verify the webhook (should print your challenge with HTTP 200)
curl -s "http://127.0.0.1:8080/webhook/instagram?hub.mode=subscribe&hub.verify_token=$IG_VERIFY_TOKEN&hub.challenge=hello"
```

| Variable | Default | Notes |
| --- | --- | --- |
| `IG_ACCESS_TOKEN` | unset | Permanent system-user token used for `POST /v25.0/me/messages`. Required (together with `IG_VERIFY_TOKEN`) to enable Instagram |
| `IG_VERIFY_TOKEN` | unset | Secret string Meta echoes during `GET /webhook/instagram` verification. Required to enable Instagram |
| `IG_APP_SECRET` | unset | Optional; when set, every POST must carry a valid `X-Hub-Signature-256` |
| `IG_ALLOWED_SENDER_ID` | unset | Optional; only this Instagram-scoped sender ID may trigger JARVIS. Recommended whenever `pc_bridge` is configured |

If either `IG_ACCESS_TOKEN` or `IG_VERIFY_TOKEN` is unset (or blank), the integration is disabled cleanly: both Instagram routes return 403 `instagram_disabled`, startup logs say the webhook is off, and SIP calls, `/health` and `/call` are untouched.

---

## Configuration reference

| Variable | Default | Notes |
| --- | --- | --- |
| `SIP_DOMAIN` | `sip.linphone.org` | Required |
| `SIP_USERNAME` / `SIP_PASSWORD` | - | Required; JARVIS account |
| `USER_SIP_URI` | - | Required; who `POST /call` rings. Shorthand `name` becomes `sip:name@sip.linphone.org` |
| `TARGET_SIP_URI` | `sip:ghilman@sip.linphone.org` | Optional; who proactive reminder and email announcement calls ring. Shorthand `name` becomes `sip:name@sip.linphone.org` |
| `SIP_TRANSPORT` | `tls` | `tls` (5061), `tcp` or `udp` (5060) |
| `SIP_PORT` / `SIP_REGISTRAR_URI` | 0 / auto | Only override if your provider is different |
| `SIP_TLS_VERIFY` | `true` | Keep on unless debugging |
| `GROQ_API_KEY` | - | Required |
| `GROQ_CHAT_MODEL` | `openai/gpt-oss-20b` | Primary model for live replies, reminder/email openers |
| `GROQ_FALLBACK_MODELS` | `openai/gpt-oss-120b,qwen/qwen3.8-27b` | Comma-separated chat models tried in order on a 429 (live conversation brain only). Duplicates and the primary model are dropped; blank disables model fallback |
| `GROQ_STT_MODEL` | `whisper-large-v3-turbo` | |
| `GROQ_EMAIL_API_KEY` | unset (falls back to `GROQ_API_KEY`) | Optional; separate Groq key for email triage only |
| `GROQ_EMAIL_MODEL` | unset (falls back to `GROQ_CHAT_MODEL`) | Optional; Groq model for email triage only |
| `STT_LANGUAGE` | `en` | |
| `GEMINI_API_KEY` | unset | Optional; Google Gemini API key. When set, chat turns fall back to Gemini after every Groq chat model returns a 429 |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai/` | Optional; Gemini OpenAI-compatible endpoint base URL (blank uses the default) |
| `FISH_API_KEY` | - | Required |
| `FISH_VOICE_ID` | `88b183bfbdda44a09ad4474712b967f4` | |
| `FISH_MODEL` | `s3-pro-free` | Sent as the `model` header |
| `FISH_FORMAT` | `wav` | `wav` or `mp3` (both converted via ffmpeg) |
| `TRIGGER_SECRET` | - | Required; checked against `X-Trigger-Secret` |
| `HTTP_HOST` / `HTTP_PORT` | `0.0.0.0` / `8080` | |
| `PC_BRIDGE_URL` / `PC_BRIDGE_TOKEN` | unset | Optional laptop bridge; token is sent as `Authorization: Bearer`. `PC_BRIDGE_KEY` is a legacy fallback alias for the token |
| `GOOGLE_CALENDAR_CREDENTIALS_JSON` | unset | Service-account key JSON (one line) or path to the key file; optional |
| `GOOGLE_CALENDAR_ID` | unset | Calendar to read and add events to (share it with the service account email); optional |
| `EMAIL_ACCOUNTS_JSON` | unset | JSON list of IMAP/SMTP mailboxes (`name`, `imap_host`, `imap_port`, `smtp_host`, `smtp_port`, `user`, `pass`); optional, unset disables email |
| `IG_ACCESS_TOKEN` | unset | Optional; Instagram system-user token for sending DM replies. Required (with `IG_VERIFY_TOKEN`) to enable the Instagram webhook |
| `IG_VERIFY_TOKEN` | unset | Optional; secret Meta echoes during `GET /webhook/instagram` verification. Required to enable the Instagram webhook |
| `IG_APP_SECRET` | unset | Optional; when set, `POST /webhook/instagram` requires a valid `X-Hub-Signature-256` |
| `IG_ALLOWED_SENDER_ID` | unset | Optional; only this Instagram-scoped sender ID may trigger JARVIS (and `pc_bridge`). Unset accepts any sender |
| `GREETING` | `JARVIS here, sir. How may I help?` | First line on inbound calls |
| `ACK_ENABLED` | `false` | Set `true` to play the pre-cached "Yes, sir." / "One moment, sir." while thinking |
| `ACK_DELAY_MS` / `FILLER_DELAY_MS` | `250` / `1100` | When the cached phrases start |
| `BARGE_IN` / `BARGE_IN_MS` | `true` / `600` | Interrupting JARVIS by speaking |
| `VAD_SILENCE_MS` | `750` | End-of-utterance silence |
| `VAD_MIN_SPEECH_MS` | `250` | Shorter sounds are ignored |
| `VAD_MAX_UTTERANCE_S` | `25` | Hard cut-off for one utterance |
| `VAD_MIN_THRESHOLD_DB` / `VAD_NOISE_MARGIN_DB` | `-46` / `7` | VAD sensitivity; the noise floor adapts during a call |
| `MAX_CALL_MINUTES` | `30` | Automatic hang-up |
| `MAX_HISTORY_MESSAGES` | `12` | Per-call conversation memory (lower = fewer tokens per Groq request) |
| `LOCAL_TIMEZONE` | `Asia/Karachi` | Timezone for time-aware goodbye replies (IANA name or `UTC+5` style offset; Asia/Karachi works without tzdata) |
| `DATA_DIR` | `/app/data` in Docker, `./data` locally | Phrase cache, `memory.db` and the email watcher state; backed by the `jarvis-data` volume |
| `MEMORY_DB_PATH` | `<DATA_DIR>/memory.db` | Optional override for the long-term memory database file |
| `EMAIL_STATE_PATH` | `<DATA_DIR>/email_watcher_state.json` | Optional override for the email watcher's JSON seen-state file (delete it to re-baseline on the next start) |
| `FFMPEG_BIN` | `ffmpeg` | |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` for SIP events |

## Operating

```bash
docker compose logs -f jarvis        # follow logs (stdout, JSON file driver capped at 3 x 10 MB)
docker compose restart jarvis        # restart
docker compose down                  # stop (the jarvis-data volume is kept)
docker compose up -d --build         # rebuild after code or dependency changes
```

The container has a `HEALTHCHECK` on `GET /health`; `docker ps` shows `healthy` once the HTTP API is up (`/health` returns 200 even while waiting for SIP registration - read the JSON `status` field for the real state).

The phrase cache ("Yes, sir.", "One moment, sir.") lives in the `jarvis-data` named volume. It is rendered on first start (needs a working Fish Audio key) and reused afterwards; delete the volume to force a re-render:

```bash
docker compose down && docker volume rm sip-agent_jarvis-data && docker compose up -d
```

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `status: waiting_for_registration`, log shows 401/403 | Wrong `SIP_USERNAME` / `SIP_PASSWORD`, or the account does not exist yet |
| Container starts, logs show `Configuration error: ...` then exits | A required variable is missing in `.env` (the message names it) |
| `POST /call` returns `not_registered` | Wait for `/health` to report `"sip_registered":true` |
| `POST /call` returns 200 but your phone never rings | Check `USER_SIP_URI`; make sure your Linphone is registered and reachable from the internet (not only LAN) |
| JARVIS does not hear you | Mic permission on the Linphone device, or VAD threshold: try `VAD_MIN_THRESHOLD_DB=-50` |
| `Only 0 of 3 startup phrases are cached` warning | Fish Audio key/quota problem; calls still work, but without the instant greeting and "Yes, sir." / "One moment, sir." fillers |
| Calls drop after ~30 minutes | `MAX_CALL_MINUTES` limit (by design) |
| A reminder call did not arrive | Reminders are only dialled while SIP is registered and no other call is active (it stays pending and retries every 30 s). Check the logs for "reminder" warnings and confirm `TARGET_SIP_URI` |
| An email announcement call did not arrive, or `check_emails` says email is not set up | Confirm `EMAIL_ACCOUNTS_JSON` is valid JSON with complete mailbox entries (the startup log lists the active mailboxes, and bad entries are skipped with a warning). Calls are only placed while SIP is registered, no other call is active and 10 minutes have passed since the last announcement; only unread mail from the last 24 hours is triaged. If calls work but email triage fails, check `GROQ_EMAIL_API_KEY` (or `GROQ_API_KEY`) and its Groq rate limit. Check the logs for "Email watcher" / "Email check failed" lines |
| `pc_command` says the bridge rejected the token, or the laptop bridge never answers | Check that the bridge is running on the laptop and `PC_BRIDGE_TOKEN` matches the bridge's `PC_BRIDGE_TOKEN` exactly. A remote server needs an HTTPS tunnel URL (loopback `127.0.0.1` is only reachable from the laptop itself). See [`pc_bridge/README.md`](pc_bridge/README.md) |
| Inbound call from Linphone does not arrive | Registration is over TLS with connection reuse, so it normally works behind NAT; if your server's network blocks it, place the call from JARVIS side via `POST /call` or set `SIP_TRANSPORT=tcp` |

## Development and self-checks

The pjsua2 Python wheel is Linux x86_64 only, so the supported way to run the real SIP stack is the Docker image.

```bash
# unit tests (no pjsua2 needed) - run locally with Python 3.12 + requirements-dev.txt
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest

# or inside the image
docker run --rm --user root -v "$PWD/tests:/app/tests:ro" -v "$PWD/pytest.ini:/app/pytest.ini:ro" \
  jarvis-sip-agent:latest bash -c "pip install -q --root-user-action=ignore pytest pytest-asyncio && python -m pytest -p no:cacheprovider"

# end-to-end loopback check with the real pjsua2 endpoint (fake brain/TTS, no network or SIP account needed)
docker run --rm -v "$PWD/tests/harness:/app/tests/harness:ro" jarvis-sip-agent:latest \
  bash -c "python tests/harness/loopback_agent.py inbound && python tests/harness/loopback_agent.py outbound"
```

The loopback harness starts a second PJSIP endpoint in the same container acting as your phone, places/receives a real SIP call over UDP on `127.0.0.1`, sends a test "utterance" as an audio tone, checks that the agent's reply tone comes back, hangs up and verifies the clean teardown.

## Project layout

```text
sip-agent/
  app/
    main.py        entry point: phrase cache -> SIP client -> reminder scheduler -> email watcher -> HTTP server -> graceful shutdown
    config.py      .env parsing and validation
    sip_client.py  pjsua2 wrapper (the only module that imports pjsua2)
    agent.py       CallSession: greeting, VAD listen, reply, barge-in, hang-up rules
    brain.py       Groq Whisper + chat + the tool-calling loop (weather, laptop, local tools, reminder and email openers)
    tools.py       OpenAI tool schemas + executors: get_current_time, web_search, remember_fact, forget_fact, calendar, reminders, email
    memory.py      SQLite long-term memory at data/memory.db (facts, reminders, seen_emails)
    reminders.py   background 30 s check that places outbound reminder calls with an LLM-written opener
    instagram.py   optional Instagram DM webhook: signature check, event parsing, per-sender history, Graph API replies
    email_watcher.py  IMAP unread-mail check, Groq triage, SMTP sending and the 5 min email announcement watcher
    calendar_tool.py  Google Calendar via service account: list_calendar_events, create_calendar_event (Asia/Karachi)
    tts.py         Fish Audio client and on-disk phrase cache
    audio.py       16 kHz frame buffer bridging the SIP audio port and the call session
    vad.py         energy VAD with adaptive noise floor
    server.py      FastAPI: GET /health, POST /call, GET/POST /webhook/instagram
  pc_bridge/       secure Windows PC bridge (server.py, README.md, requirements.txt)
  tests/           pytest suite + tests/harness loopback scripts
  Dockerfile, docker-compose.yml, .env.example, requirements*.txt
```
