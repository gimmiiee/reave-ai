"""Music helpers: resolve song names to YouTube tracks and build play commands.

Shared by the phone device bridge (Termux) and the laptop PC bridge. The resolver uses yt-dlp
(pure Python, no API key) and is imported lazily so JARVIS still runs when yt-dlp is missing.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

logger = logging.getLogger("jarvis.music")

MUSIC_ACTIONS = ("play", "pause", "resume", "next", "previous", "volume_up", "volume_down")
MUSIC_SERVICES = ("metrolist", "ytmusic", "youtube", "spotify")
MUSIC_DEVICES = ("phone", "laptop")

DEFAULT_PHONE_SERVICE = "metrolist"
DEFAULT_LAPTOP_SERVICE = "youtube"

MAX_QUERY_CHARS = 200

# Activity component for Metrolist (it parses https://music.youtube.com/watch?v=... itself).
METROLIST_COMPONENT = "com.metrolist.music/.MainActivity"

SERVICE_LABELS = {
    "metrolist": "Metrolist",
    "ytmusic": "YouTube Music",
    "youtube": "YouTube",
    "spotify": "Spotify",
}

ACTION_ALIASES = {
    "play_music": "play",
    "play": "play",
    "pause": "pause",
    "stop": "pause",
    "hold": "pause",
    "resume": "resume",
    "continue": "resume",
    "unpause": "resume",
    "next": "next",
    "skip": "next",
    "next_track": "next",
    "skip_track": "next",
    "previous": "previous",
    "prev": "previous",
    "previous_track": "previous",
    "back": "previous",
    "volume_up": "volume_up",
    "louder": "volume_up",
    "volume_down": "volume_down",
    "quieter": "volume_down",
}

# Android media keycodes used by the phone bridge (media actions need the optional Shizuku shell).
PHONE_MEDIA_KEYCODES = {
    "pause": 127,   # KEYCODE_MEDIA_PAUSE
    "resume": 126,  # KEYCODE_MEDIA_PLAY
    "next": 87,     # KEYCODE_MEDIA_NEXT
    "previous": 88, # KEYCODE_MEDIA_PREVIOUS
}

# Media commands understood by the laptop PC bridge (pc_bridge/server.py ALLOWED_MEDIA).
LAPTOP_MEDIA_ACTIONS = {
    "pause": "play_pause",
    "resume": "play_pause",
    "next": "next",
    "previous": "previous",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
}


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def normalize_music_args(args: dict) -> tuple[dict, str | None]:
    """Validate and normalise music tool arguments. Returns (command, error_message)."""
    action = _clean(args.get("action")).lower().replace(" ", "_").replace("-", "_")
    action = ACTION_ALIASES.get(action, action)
    if action not in MUSIC_ACTIONS:
        return {"action": ""}, 'Unsupported music action. Use "play", "pause", "resume", "next", "previous", "volume_up" or "volume_down".'

    device = _clean(args.get("device")).lower()
    if device in ("", "auto", "phone", "android", "mobile"):
        device = "phone"
    elif device in ("laptop", "pc", "computer", "windows"):
        device = "laptop"
    else:
        return {"action": action}, 'Unsupported device. Use "phone" or "laptop".'

    service = _clean(args.get("service")).lower()
    service_aliases = {
        "": "",
        "yt music": "ytmusic",
        "ytmusic": "ytmusic",
        "youtube_music": "ytmusic",
        "youtube music": "ytmusic",
        "yt": "youtube",
        "youtube": "youtube",
        "metrolist": "metrolist",
        "spotify": "spotify",
    }
    if service not in service_aliases:
        return {"action": action, "device": device}, (
            'Unsupported music service. Use "metrolist", "ytmusic", "youtube" or "spotify".'
        )
    service = service_aliases[service] or (DEFAULT_PHONE_SERVICE if device == "phone" else DEFAULT_LAPTOP_SERVICE)

    query = _clean(args.get("query"))
    if action == "play" and not query:
        return {"action": action, "device": device, "service": service}, (
            "I need to know what to play, sir. Tell me the song, artist or playlist name."
        )
    if len(query) > MAX_QUERY_CHARS:
        query = query[:MAX_QUERY_CHARS].rstrip()

    return {"action": action, "device": device, "service": service, "query": query}, None


def search_youtube(query: str) -> dict | None:
    """Resolve a free-text query to the first YouTube result. Returns None when unavailable."""
    text = _clean(query)
    if not text:
        return None
    try:
        import yt_dlp

        options = {"quiet": True, "no_warnings": True, "noplaylist": True, "extract_flat": True, "skip_download": True}
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"ytsearch1:{text}", download=False)
    except Exception as exc:  # missing yt-dlp, network error, parser changes: never crash a call
        logger.warning("Music search failed (%s): %s", exc.__class__.__name__, exc)
        return None
    entries = (info or {}).get("entries") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video_id = _clean(entry.get("id"))
        if not video_id or not all(ch.isalnum() or ch in "-_" for ch in video_id):
            continue
        title = _clean(entry.get("title")) or text
        return {
            "id": video_id,
            "title": title[:120],
            "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
            "ytmusic_url": f"https://music.youtube.com/watch?v={video_id}",
        }
    logger.warning("Music search returned no playable results")
    return None


def spotify_urls(query: str) -> dict[str, str]:
    """Spotify has no free playback API, so we open its search on the chosen device."""
    quoted = quote_plus(_clean(query))
    return {
        "phone": f"spotify:search:{quoted}",
        "name": "Spotify",
    }


def build_phone_commands(device: str, service: str, action: str, query: str, track: dict | None) -> tuple[dict, str]:
    """Return (device command, spoken-friendly description) for the phone bridge.

    Raises ValueError when the action cannot be built (currently never; tracks are validated
    before this is called).
    """
    label = SERVICE_LABELS.get(service, service)
    if action == "play":
        if service == "spotify":
            url = spotify_urls(query)["phone"]
            return {
                "type": "play",
                "url": url,
                "component": "",
                "app": "Spotify",
                "label": query,
            }, f"Opening Spotify search for {query}"
        if not track:
            raise ValueError("no track")
        title = track.get("title") or query
        if service == "metrolist":
            return {
                "type": "play",
                "url": track["ytmusic_url"],
                "component": METROLIST_COMPONENT,
                "app": "Metrolist",
                "label": title,
            }, f'Playing "{title}" on Metrolist'
        if service == "ytmusic":
            return {
                "type": "play",
                "url": track["ytmusic_url"],
                "component": "",
                "app": "YouTube Music",
                "label": title,
            }, f'Playing "{title}" on YouTube Music'
        return {
            "type": "play",
            "url": track["youtube_url"],
            "component": "",
            "app": "YouTube",
            "label": title,
        }, f'Playing "{title}" on YouTube'
    if action in PHONE_MEDIA_KEYCODES:
        return {
            "type": "media",
            "keycode": PHONE_MEDIA_KEYCODES[action],
            "label": action,
        }, f"Music {action} sent to the phone"
    if action in ("volume_up", "volume_down"):
        return {
            "type": "volume",
            "direction": "up" if action == "volume_up" else "down",
            "label": action,
        }, f"Volume {action.split('_')[1]} sent to the phone"
    raise ValueError("unsupported action")
