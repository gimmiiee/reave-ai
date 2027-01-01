#!/data/data/com.termux/files/usr/bin/bash
# JARVIS phone music bridge for Termux (outbound polling only; no inbound ports).
#
# Setup and safety notes: termux/README.md. The script accepts only the fixed command types
# JARVIS sends (play a YouTube/Metrolist/Spotify link, media key, volume step); it never runs
# shell text from the server.
set -u

ENV_FILE="${JARVIS_ENV_FILE:-$HOME/.jarvis-device.env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
fi

JARVIS_URL="${JARVIS_URL:-}"
JARVIS_URL="${JARVIS_URL%/}"
DEVICE_TOKEN="${DEVICE_TOKEN:-}"
DEVICE_NAME="${DEVICE_NAME:-phone}"
POLL_WAIT="${POLL_WAIT:-25}"

if [ -z "$JARVIS_URL" ] || [ -z "$DEVICE_TOKEN" ]; then
  echo "JARVIS_URL and DEVICE_TOKEN must be set (in the environment or $ENV_FILE)." >&2
  exit 1
fi

for bin in curl jq; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "Missing '$bin'. Install it in Termux: pkg install curl jq" >&2
    exit 1
  fi
done

# Keep the CPU awake while this loop runs (optional; the notification shows it is active).
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock 2>/dev/null || true
  trap 'termux-wake-unlock 2>/dev/null || true' EXIT
fi

log() { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*"; }

auth_header="X-Device-Token: $DEVICE_TOKEN"

post_result() {
  # $1 = command id, $2 = ok (true/false), $3 = detail
  local id="$1" ok="$2" detail="${3:-}" body
  body="$(jq -nc --arg id "$id" --argjson ok "$ok" --arg detail "$detail" '{id:$id, ok:$ok, detail:$detail}')" || return 0
  curl -sS -m 15 -o /dev/null -X POST \
    -H "$auth_header" -H "Content-Type: application/json" \
    --data "$body" "$JARVIS_URL/device/result" >/dev/null 2>&1 || true
}

run_play() {
  # $1 = url, $2 = component (may be empty)
  local url="$1" component="$2" output
  if [ -z "$url" ]; then
    echo "no url"
    return 1
  fi
  # Only web links and spotify: URIs are ever accepted from the server.
  case "$url" in
    https://*|http://*|spotify:*) ;;
    *) echo "refused url scheme"; return 1 ;;
  esac
  if ! command -v am >/dev/null 2>&1; then
    echo "am command not found (pkg install termux-am)"
    return 1
  fi
  if [ -n "$component" ]; then
    output="$(am start -W -a android.intent.action.VIEW -d "$url" -n "$component" 2>&1)"
  else
    output="$(am start -W -a android.intent.action.VIEW -d "$url" 2>&1)"
  fi
  if printf '%s' "$output" | grep -q 'Status: ok'; then
    echo "opened"
    return 0
  fi
  # Most common cause: Android blocked a background app launch. Allow "Display over other apps"
  # for Termux (see termux/README.md).
  printf '%s' "$output" | tr '\n' ' ' | cut -c1-200
  return 1
}

run_media() {
  # $1 = keycode. Media keys need the optional Shizuku (rish) helper; plain Termux cannot inject them.
  local keycode="$1"
  case "$keycode" in
    126|127|87|88) ;;
    *) echo "unsupported keycode"; return 1 ;;
  esac
  if command -v rish >/dev/null 2>&1; then
    local output
    output="$(rish -c "input keyevent $keycode" 2>&1)"
    if [ -n "$output" ] && printf '%s' "$output" | grep -qiE 'error|exception|denied|not found'; then
      printf '%s' "$output" | tr '\n' ' ' | cut -c1-200
      return 1
    fi
    echo "key $keycode sent"
    return 0
  fi
  echo "media keys need the optional Shizuku helper (rish); play and volume work without it"
  return 1
}

run_volume() {
  # $1 = up/down. Uses Termux:API, no extra privileges.
  local direction="$1" info current max target
  if ! command -v termux-volume >/dev/null 2>&1; then
    echo "termux-volume not found (pkg install termux-api + install the Termux:API app)"
    return 1
  fi
  info="$(termux-volume 2>/dev/null)"
  current="$(printf '%s' "$info" | jq -r '.[] | select(.stream=="music") | .volume' 2>/dev/null)"
  max="$(printf '%s' "$info" | jq -r '.[] | select(.stream=="music") | .max_volume' 2>/dev/null)"
  case "$current" in ''|*[!0-9]*) echo "could not read the media volume"; return 1 ;; esac
  case "$max" in ''|*[!0-9]*) max=15 ;; esac
  if [ "$direction" = "up" ]; then
    target=$((current + 1))
  else
    target=$((current - 1))
  fi
  [ "$target" -gt "$max" ] && target="$max"
  [ "$target" -lt 0 ] && target=0
  if termux-volume music "$target" >/dev/null 2>&1; then
    echo "volume $target"
    return 0
  fi
  echo "termux-volume failed"
  return 1
}

handle_command() {
  local command_json="$1" id type url component keycode direction detail ok
  id="$(printf '%s' "$command_json" | jq -r '.id // empty')"
  type="$(printf '%s' "$command_json" | jq -r '.type // empty')"
  if [ -z "$id" ]; then
    return 0
  fi
  case "$type" in
    play)
      url="$(printf '%s' "$command_json" | jq -r '.url // empty')"
      component="$(printf '%s' "$command_json" | jq -r '.component // empty')"
      detail="$(run_play "$url" "$component")" && ok=true || ok=false
      ;;
    media)
      keycode="$(printf '%s' "$command_json" | jq -r '.keycode // empty')"
      detail="$(run_media "$keycode")" && ok=true || ok=false
      ;;
    volume)
      direction="$(printf '%s' "$command_json" | jq -r '.direction // empty')"
      case "$direction" in
        up|down) detail="$(run_volume "$direction")" && ok=true || ok=false ;;
        *) detail="unsupported direction"; ok=false ;;
      esac
      ;;
    *)
      detail="unknown command type"; ok=false
      ;;
  esac
  post_result "$id" "$ok" "$detail"
  log "$type $ok ${detail:0:80}"
}

log "JARVIS music bridge starting for $JARVIS_URL (device=$DEVICE_NAME)"
failures=0
while true; do
  response="$(curl -sS -m $((POLL_WAIT + 10)) -H "$auth_header" \
    "$JARVIS_URL/device/poll?device=$DEVICE_NAME&wait=$POLL_WAIT" 2>/dev/null)"
  if [ -z "$response" ]; then
    # Network down or server restarting: back off gently (3s up to 30s).
    failures=$((failures + 1))
    sleep_s=$((failures * 3))
    [ "$sleep_s" -gt 30 ] && sleep_s=30
    sleep "$sleep_s"
    continue
  fi
  failures=0
  if ! printf '%s' "$response" | jq -e '.ok == true' >/dev/null 2>&1; then
    # Wrong token (401) or bridge disabled (403): wait longer before retrying so we do not spam.
    log "poll rejected: $(printf '%s' "$response" | jq -r '.error // "unexpected response"' 2>/dev/null)"
    sleep 20
    continue
  fi
  command_json="$(printf '%s' "$response" | jq -c '.command // empty' 2>/dev/null)"
  if [ -n "$command_json" ] && [ "$command_json" != "null" ]; then
    handle_command "$command_json"
  fi
done
