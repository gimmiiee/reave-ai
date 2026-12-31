# JARVIS Local PC Bridge (Windows)

A small bridge that lets JARVIS control allowlisted things on your Windows laptop:
open apps and web pages, type text, press allowlisted key combinations, control media playback,
close a specific Chrome tab by title, report battery/CPU/RAM/local time, lock, hibernate or sleep
the workstation. It listens on **http://127.0.0.1:8765**
only and requires `Authorization: Bearer <PC_BRIDGE_TOKEN>` on every request.

## Requirements

- Windows 10 or 11 with Python 3.10+ (from [python.org](https://www.python.org/downloads/windows/), with "Add python.exe to PATH" ticked).
- One optional package for `close_tab` (Chrome tab lookup through Windows UI Automation):

  ```powershell
  pip install -r pc_bridge/requirements.txt
  ```

  Everything else uses only the standard library and the bridge still starts without it; `close_tab` replies with a clear install hint until `uiautomation` is installed.

## 1. Create a token

In PowerShell:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the output. Keep it secret; it is the only thing protecting the bridge.

## 2. Start the bridge

From the repository root (`sip-agent`):

```powershell
cd pc_bridge
$env:PC_BRIDGE_TOKEN = "paste-your-token-here"
python server.py
```

You should see `JARVIS PC bridge 1.0.0 listening on http://127.0.0.1:8765`. Leave that window open.
If `PC_BRIDGE_TOKEN` is missing, the bridge refuses to start (exit code 2) rather than running
unauthenticated. `PC_BRIDGE_PORT` can override the port (default 8765); the bind address is always
`127.0.0.1`.

## 3. Test it

In a second PowerShell window:

```powershell
$headers = @{ Authorization = "Bearer $env:PC_BRIDGE_TOKEN" }
Invoke-RestMethod http://127.0.0.1:8765/health -Headers $headers
Invoke-RestMethod http://127.0.0.1:8765/action -Method Post -Headers $headers `
  -ContentType "application/json" -Body '{"action":"status"}'
Invoke-RestMethod http://127.0.0.1:8765/action -Method Post -Headers $headers `
  -ContentType "application/json" -Body '{"action":"system_status"}'
```

Without the header, or with the wrong token, every endpoint answers **401 Unauthorized** (including
`/health` and unknown paths).

## 4. Connect JARVIS

- **SIP agent on the same PC:** set `PC_BRIDGE_URL=http://127.0.0.1:8765/action` and `PC_BRIDGE_TOKEN=<same token>` in `.env`.
- **SIP agent on a server (for example Hostinger):** the server cannot reach your laptop's loopback address, so expose the bridge through an HTTPS tunnel and use that URL:

  ```powershell
  cloudflared tunnel --url http://127.0.0.1:8765
  ```

  (Tailscale Funnel or ngrok work too.) Then set:

  ```dotenv
  PC_BRIDGE_URL=https://your-tunnel-host.example.com/action
  PC_BRIDGE_TOKEN=<same token>
  ```

  `PC_BRIDGE_KEY` is still read as a fallback name for `PC_BRIDGE_TOKEN`. The SIP agent sends
  `Authorization: Bearer <token>`. The older PWA `X-API-Key` header is **not** accepted by this bridge.

## 5. Endpoints and actions

| Method & path | Purpose |
| --- | --- |
| `GET /health` (or `/status`) | Returns `{ "ok": true, "message": "Bridge is online and ready." }` |
| `POST /`, `POST /action`, `POST /run`, `POST /command` | Runs one JSON action: `{ "action": "...", "target": "...", "text": "..." }` |

All requests need `Authorization: Bearer <PC_BRIDGE_TOKEN>`.

| `action` | `target` | `text` | What it does |
| --- | --- | --- | --- |
| `open_app` | `chrome`, `thunderbird`, `notepad`, `calculator`, `explorer`, `terminal`, `vscode` | `""` | Launches the allowlisted app |
| `open_url` | full `http://` or `https://` URL | `""` | Opens it in the default browser |
| `type_text` | `""` | exact text (max 3000 chars) | Types Unicode text into the focused window |
| `press_keys` | an allowlisted combo such as `ctrl+l`, `alt+tab`, `ctrl+shift+t`, `enter`, `win+d`, `alt+f4` | `""` | Presses the keys |
| `media` | `play_pause`, `next`, `previous`, `volume_up`, `volume_down`, `mute` | `""` | Sends the media/volume key |
| `close_tab` | a word or phrase from a Google Chrome tab title, e.g. `chatgpt` (case-insensitive substring, max 200 chars) | `""` | Closes exactly that Chrome tab: invokes the tab's own Close button, or selects and verifies it before sending `ctrl+w`. If no tab matches, `ctrl+w` is **not** pressed and the response lists the visible tab titles |
| `status` | `""` | `""` | Checks whether the bridge is online |
| `system_status` | `""` | `""` | Returns battery, CPU %, RAM % used and local time |
| `lock` | `""` | `""` | Locks the Windows workstation |
| `hibernate` | `""` | `""` | Hibernates the laptop with `shutdown /h` |
| `sleep` | `""` | `""` | Puts the laptop to sleep (suspend) through the Windows power API |

Unknown actions, apps, URLs, media commands and key combinations are rejected with **400**. Extra
fields are ignored. Responses are JSON and always include `ok` and (on success) `message`, which JARVIS
reads back as the spoken confirmation.

Example `system_status` response:

```json
{
  "ok": true,
  "action": "system_status",
  "message": "Battery 82% (plugged in); CPU 7%; RAM 61% used; local time 9:30 PM.",
  "system": {
    "platform": "win32",
    "local_time": "2026-12-30T21:30:00+05:00",
    "timezone": "PKT",
    "battery": {"percent": 82, "plugged_in": true, "charging": false},
    "cpu_percent": 7,
    "memory": {"percent_used": 61, "total_mb": 16384, "available_mb": 6390}
  }
}
```

## Security notes

- **Loopback only.** The server binds `127.0.0.1:8765`; never port-forward it directly. Use an HTTPS tunnel for remote access.
- **Bearer token on everything.** Missing, malformed or wrong tokens get 401 before routing. The token is compared in constant time and never logged.
- **No shell action.** There is no endpoint to run a command. Apps come from a fixed table, URLs must be `http`/`https`, key combinations are a fixed allowlist (the Run-dialog shortcut `win+r` is deliberately excluded), and no request text is ever passed to a shell. `hibernate` runs `shutdown.exe /h` with that fixed argument only. `close_tab` uses the requested keyword only to match a Chrome tab title through UI Automation; if nothing matches, nothing is clicked or pressed and `ctrl+w` is never sent.
- **Typing goes to the focused window.** `type_text` uses the Windows `SendInput` API (Unicode keystrokes, no clipboard). If the focused window runs as administrator, Windows may block simulated input; run the bridge at the same privilege level as the apps you want to control (normally a standard, non-elevated user).
- **Interactive session required.** Run the bridge from your logged-in desktop session, not as a Windows Service, so apps, typing and locking work. Inputs are capped at 32 KB per request, 3000 characters of text and 800 characters per URL.

## Start automatically at logon (optional)

```powershell
setx PC_BRIDGE_TOKEN "paste-your-token-here"
```

Open **Task Scheduler → Create Task**: trigger **At log on**, action **Start a program** with
`python.exe` (find it with `where.exe python`), arguments `server.py`, and **Start in**
`D:\JARVIS\sip-agent\pc_bridge`. Tick "Run only when user is logged on". `setx` stores the token in
your user environment; open a new terminal (or sign out and back in) before testing.
