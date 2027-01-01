# Phone music bridge (Termux)

Lets JARVIS play and control music on your Android phone while it stays **unrooted**. The phone
polls JARVIS over an ordinary outbound HTTPS connection, so there are no open ports, no VPN, and
nothing listening on the phone. Termux is a normal app in its own sandbox: your banking apps keep
working exactly as before (no root, no bootloader unlock, no device admin).

## What works

| Ask JARVIS | How the phone does it | Extra app needed |
| --- | --- | --- |
| "play <song> on Metrolist" (default) | Opens `https://music.youtube.com/watch?v=...` in Metrolist, which starts playback | Metrolist |
| "play <song> on YouTube Music" / "on YouTube" | Opens the matching link in that app | YouTube Music / YouTube |
| "play <song> on Spotify" | Opens Spotify's search page (free accounts cannot auto-play) | Spotify |
| "turn it up" / "turn it down" | Steps the media volume with Termux:API | Termux:API app |
| "pause" / "resume" / "next" / "previous" | Media key via Shizuku (**optional**, off by default) | Shizuku |

Play and volume work with plain Termux. Pause/skip need the optional Shizuku helper described
below; without it JARVIS plainly says so instead of pretending.

## Setup (about 10 minutes, once)

1. **Server side:** add a long random `DEVICE_TOKEN` to your `.env` (for example
   `openssl rand -hex 24`) and restart JARVIS. The log line `Phone device bridge enabled` confirms it.
   `GET /device/poll` and `POST /device/result` refuse every request without that token.
2. **On the phone:** install **Termux** and **Termux:API** from [F-Droid](https://f-droid.org/packages/com.termux/)
   (not the stale Play Store build), plus **Metrolist** (GitHub releases / F-Droid).
3. Open Termux once and run:

   ```bash
   pkg update && pkg install curl jq termux-api termux-am
   termux-setup-storage
   ```

4. Disable battery optimization for Termux (Settings > Apps > Termux > Battery > Unrestricted)
   so Android does not stop the polling loop. This is the same setting every always-on helper
   needs and does not weaken your phone's security.
5. Copy `termux/jarvis-device.sh` to the phone (for example into Download, then in Termux
   `cp ~/storage/downloads/jarvis-device.sh ~/jarvis-device.sh && chmod +x ~/jarvis-device.sh`).
6. Create the settings file so the token is not left in shell history:

   ```bash
   nano ~/.jarvis-device.env
   ```

   Put these two lines in the file (no leading `#`), then save and lock it down:

   ```
   JARVIS_URL=https://jarvis.example.com
   DEVICE_TOKEN=the-same-long-token-as-in-your-.env
   ```

   ```bash
   chmod 600 ~/.jarvis-device.env
   ```

7. Start it:

   ```bash
   ~/jarvis-device.sh
   ```

   Ask JARVIS "play <song> on my phone" and the log should show `play true`.

**If "play" reports `Status: timeout` or activity errors:** Android blocks background apps from
opening screens on some versions. Allow **Settings > Apps > Termux > Display over other apps**
(rootless; nothing is drawn over other apps, it only lets the bridge bring Metrolist to the front).

**Optional: keep it running without retyping.** Install **Termux:Boot** (F-Droid) and put a
one-line `~/.termux/boot/jarvis-device` script containing `~/jarvis-device.sh &` that does not need
root.

## Optional: pause, resume and skip (Shizuku)

Plain Termux cannot inject media keys into another app; Android only allows that with root or
ADB-level privileges. **Shizuku** provides ADB-level privileges without root: it starts through
wireless debugging when you choose and stops on reboot; it does not unlock the bootloader or
touch banking apps.

1. Install **Shizuku** from the Play Store and start it via pairing (wireless debugging).
2. Download `rish` and `rish_shizuku.dex` from the Shizuku releases page and place them in
   `$PREFIX/bin` (Termux) as described there.
3. Check `rish -c "input keyevent 127"` pauses your music. The bridge uses `rish` automatically
   when it is on `PATH`; media commands report a clear message when it is absent.

Pause/skip on the laptop needs none of this: the [PC bridge](../pc_bridge/README.md) already
handles media keys there.

## Safety

- The script runs only three fixed command shapes from JARVIS (open a link, media keycode, volume
  step) and only accepts `http(s)` and `spotify:` links.
- The token lives only in `~/.jarvis-device.env` (mode 600) and in your server `.env`; it is never
  printed or logged.
- Battery and CPU: one idle `curl` long-poll connection and a tiny bash loop; no Python, no
  decoder, no background playback.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| JARVIS says the phone bridge isn't linked | `DEVICE_TOKEN` is missing from the server `.env`; add it and restart JARVIS |
| JARVIS says the phone is offline | Start `~/jarvis-device.sh` in Termux and check the phone has internet |
| Poll log says `poll rejected: unauthorized` | The token in `~/.jarvis-device.env` differs from the server `.env` |
| Play reports an error or times out | Allow "Display over other apps" for Termux (see above); confirm Metrolist is installed and the URL points at your JARVIS server |
| Volume command fails | Install the Termux:API app, not just the `termux-api` package |
| `media` fails | Expected without Shizuku; see the optional section |
