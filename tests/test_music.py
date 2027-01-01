from __future__ import annotations

import asyncio
import json
import sys
import types

import httpx
import pytest

from app import music
from app.brain import TOOL_SCHEMAS
from app.devices import DeviceHub, normalize_device_name
from test_brain import BRIDGE_URL, chat_response, make_brain

TRACK = {
    "id": "dQw4w9WgXcQ",
    "title": "Rick Astley - Never Gonna Give You Up",
    "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "ytmusic_url": "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
}


# --------------------------------------------------------------------------- music helpers
def test_normalize_music_args_defaults_to_phone_and_metrolist():
    command, problem = music.normalize_music_args({"action": "play", "query": "  Shape of You  "})
    assert problem is None
    assert command == {"action": "play", "device": "phone", "service": "metrolist", "query": "Shape of You"}

    command, problem = music.normalize_music_args({"action": "skip", "device": "laptop"})
    assert problem is None
    assert command == {"action": "next", "device": "laptop", "service": "youtube", "query": ""}


def test_normalize_music_args_aliases_and_errors():
    assert music.normalize_music_args({"action": "play_music", "query": "lofi"})[0]["action"] == "play"
    command, problem = music.normalize_music_args({"action": "play", "query": "lofi", "service": "YouTube Music", "device": "PC"})
    assert problem is None and command["service"] == "ytmusic" and command["device"] == "laptop"
    assert music.normalize_music_args({"action": "stop"})[0]["action"] == "pause"
    assert music.normalize_music_args({"action": "louder"})[0]["action"] == "volume_up"
    assert music.normalize_music_args({"action": "format_disk"})[1] is not None
    assert music.normalize_music_args({"action": "pause", "device": "toaster"})[1] is not None
    assert music.normalize_music_args({"action": "pause", "service": "tidal"})[1] is not None
    # Play needs a query.
    assert music.normalize_music_args({"action": "play", "query": "   "})[1] is not None


def test_normalize_music_args_caps_query_length():
    command, problem = music.normalize_music_args({"action": "play", "query": "x" * 500})
    assert problem is None and len(command["query"]) == music.MAX_QUERY_CHARS


def test_build_phone_commands_play_metrolist():
    command, description = music.build_phone_commands("phone", "metrolist", "play", "never gonna", TRACK)
    assert command == {
        "type": "play",
        "url": "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "component": "com.metrolist.music/.MainActivity",
        "app": "Metrolist",
        "label": TRACK["title"],
    }
    assert "Metrolist" in description and TRACK["title"] in description


def test_build_phone_commands_play_other_services():
    ytmusic, _ = music.build_phone_commands("phone", "ytmusic", "play", "q", TRACK)
    assert ytmusic["url"] == TRACK["ytmusic_url"] and ytmusic["component"] == "" and ytmusic["app"] == "YouTube Music"
    youtube, _ = music.build_phone_commands("phone", "youtube", "play", "q", TRACK)
    assert youtube["url"] == TRACK["youtube_url"] and youtube["component"] == "" and youtube["app"] == "YouTube"
    spotify, _ = music.build_phone_commands("phone", "spotify", "play", "Shape of You", None)
    assert spotify["type"] == "play" and spotify["url"] == "spotify:search:Shape+of+You" and spotify["component"] == ""
    with pytest.raises(ValueError):
        music.build_phone_commands("phone", "metrolist", "play", "q", None)


def test_build_phone_commands_media_and_volume():
    pause, _ = music.build_phone_commands("phone", "metrolist", "pause", "", None)
    assert pause == {"type": "media", "keycode": 127, "label": "pause"}
    resume, _ = music.build_phone_commands("phone", "metrolist", "resume", "", None)
    assert resume["keycode"] == 126
    nxt, _ = music.build_phone_commands("phone", "metrolist", "next", "", None)
    assert nxt["keycode"] == 87
    prev, _ = music.build_phone_commands("phone", "metrolist", "previous", "", None)
    assert prev["keycode"] == 88
    up, _ = music.build_phone_commands("phone", "metrolist", "volume_up", "", None)
    assert up == {"type": "volume", "direction": "up", "label": "volume_up"}
    down, _ = music.build_phone_commands("phone", "metrolist", "volume_down", "", None)
    assert down["direction"] == "down"


def test_spotify_urls_and_laptop_media_map():
    assert music.spotify_urls("Shape of You")["phone"] == "spotify:search:Shape+of+You"
    assert music.LAPTOP_MEDIA_ACTIONS == {
        "pause": "play_pause",
        "resume": "play_pause",
        "next": "next",
        "previous": "previous",
        "volume_up": "volume_up",
        "volume_down": "volume_down",
    }


def test_search_youtube_uses_yt_dlp_and_validates_ids(monkeypatch):
    calls = []

    class FakeYDL:
        def __init__(self, options):
            calls.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, target, download=False):
            calls.append((target, download))
            return {"entries": [{"id": "abc123_-X", "title": "  A   Song  "}]}

    fake = types.SimpleNamespace(YoutubeDL=FakeYDL)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    result = music.search_youtube("  a song ")
    assert result == {
        "id": "abc123_-X",
        "title": "A Song",
        "youtube_url": "https://www.youtube.com/watch?v=abc123_-X",
        "ytmusic_url": "https://music.youtube.com/watch?v=abc123_-X",
    }
    assert ("ytsearch1:a song", False) in calls
    assert calls[0]["extract_flat"] is True and calls[0]["skip_download"] is True and calls[0]["quiet"] is True


def test_search_youtube_rejects_bad_ids_and_handles_errors(monkeypatch):
    class BadIdYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, target, download=False):
            return {"entries": [{"id": "bad id/../x", "title": "t"}, {"id": "goodid", "title": "ok"}]}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=BadIdYDL))
    assert music.search_youtube("q")["id"] == "goodid"

    class BoomYDL(BadIdYDL):
        def extract_info(self, target, download=False):
            raise RuntimeError("network down")

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=BoomYDL))
    assert music.search_youtube("q") is None
    assert music.search_youtube("   ") is None

    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    assert music.search_youtube("q") is None


def test_music_schema_is_registered_in_brain_tools():
    names = [schema["function"]["name"] for schema in TOOL_SCHEMAS]
    assert names == ["get_weather", "pc_command", "music"]
    schema = TOOL_SCHEMAS[2]["function"]
    props = schema["parameters"]["properties"]
    assert props["action"]["enum"] == list(music.MUSIC_ACTIONS)
    assert props["service"]["enum"] == list(music.MUSIC_SERVICES)
    assert props["device"]["enum"] == list(music.MUSIC_DEVICES)
    assert schema["parameters"]["required"] == ["action"]
    assert schema["parameters"]["additionalProperties"] is False


# --------------------------------------------------------------------------- device hub
def test_device_hub_disabled_without_token():
    hub = DeviceHub(token="")
    assert hub.enabled is False
    assert hub.token == ""
    assert hub.is_online("phone") is False
    assert normalize_device_name("  My Phone! ") == "myphone"
    assert normalize_device_name("") == "phone"


async def test_device_hub_offline_submit_returns_offline_without_queueing():
    hub = DeviceHub(token="tok")
    result = await hub.submit("phone", {"type": "play", "url": "https://x"})
    assert result["ok"] is False and result["offline"] is True
    assert hub._queue("phone").empty()


async def test_device_hub_poll_submit_report_round_trip():
    hub = DeviceHub(token="tok")
    poller = asyncio.create_task(hub.poll("phone", wait_s=5))
    await asyncio.sleep(0.01)
    assert hub.is_online("phone") is True

    submitter = asyncio.create_task(hub.submit("phone", {"type": "volume", "direction": "up"}))
    command = await asyncio.wait_for(poller, timeout=2)
    assert command["type"] == "volume" and command["direction"] == "up"
    assert command["id"] and len(command["id"]) == 12
    await asyncio.sleep(0.01)
    assert hub.report(command["id"], True, "volume 8") is True
    result = await asyncio.wait_for(submitter, timeout=2)
    assert result == {"ok": True, "detail": "volume 8"}
    # A second report for the same id is ignored.
    assert hub.report(command["id"], False, "late") is False


async def test_device_hub_poll_timeout_and_submit_timeout():
    hub = DeviceHub(token="tok")
    assert await hub.poll("phone", wait_s=0.02) is None

    await hub.poll("phone", wait_s=0.01)  # marks the device online
    result = await hub.submit("phone", {"type": "media", "keycode": 127}, timeout_s=0.05)
    assert result["ok"] is False and result["timeout"] is True
    assert hub._waiters == {}


async def test_device_hub_online_window_expires():
    hub = DeviceHub(token="tok", online_window_s=0.02)
    await hub.poll("phone", wait_s=0.01)
    assert hub.is_online("phone") is True
    await asyncio.sleep(0.04)
    assert hub.is_online("phone") is False
    assert hub.online_devices() == []


# --------------------------------------------------------------------------- brain tool_music
class FakeHub:
    def __init__(self, outcome=None, enabled=True):
        self.enabled = enabled
        self.outcome = outcome if outcome is not None else {"ok": True, "detail": "opened"}
        self.submitted: list[tuple] = []

    async def submit(self, device, command, *, timeout_s=10.0, require_online=True):
        self.submitted.append((device, command, timeout_s))
        return self.outcome


async def test_music_phone_unconfigured_without_hub():
    brain = make_brain(lambda request: chat_response("x"))
    result = await brain.run_tool("music", {"action": "play", "query": "lofi"})
    assert result["ok"] is False and result["configuration_required"] is True
    assert "DEVICE_TOKEN" in result["error"]

    brain = make_brain(lambda request: chat_response("x"), device_hub=FakeHub(enabled=False))
    result = await brain.run_tool("music", {"action": "pause"})
    assert result["ok"] is False and result["configuration_required"] is True


async def test_music_phone_play_resolves_track_and_submits(monkeypatch):
    monkeypatch.setattr(music, "search_youtube", lambda query: TRACK)
    hub = FakeHub()
    brain = make_brain(lambda request: chat_response("x"), device_hub=hub)
    result = await brain.run_tool("music", {"action": "play", "query": "never gonna"})
    assert result["ok"] is True
    assert result["device"] == "phone" and result["service"] == "metrolist"
    assert result["title"] == TRACK["title"]
    assert "Metrolist" in result["message"] and "http" not in result["message"]
    assert len(hub.submitted) == 1
    device, command, timeout_s = hub.submitted[0]
    assert device == "phone" and timeout_s == 10.0
    assert command == {
        "type": "play",
        "url": TRACK["ytmusic_url"],
        "component": "com.metrolist.music/.MainActivity",
        "app": "Metrolist",
        "label": TRACK["title"],
    }


async def test_music_phone_play_not_found_and_spotify_skips_search(monkeypatch):
    calls = []
    monkeypatch.setattr(music, "search_youtube", lambda query: calls.append(query) or None)
    hub = FakeHub()
    brain = make_brain(lambda request: chat_response("x"), device_hub=hub)
    result = await brain.run_tool("music", {"action": "play", "query": "asdfghjkl"})
    assert result["ok"] is False and "could not find" in result["error"].lower()
    assert hub.submitted == [] and calls == ["asdfghjkl"]

    result = await brain.run_tool("music", {"action": "play", "query": "Shape of You", "service": "spotify"})
    assert result["ok"] is True and result["service"] == "spotify"
    assert calls == ["asdfghjkl"]  # Spotify opens search and never runs the YouTube lookup
    assert hub.submitted[0][1]["url"] == "spotify:search:Shape+of+You"


async def test_music_phone_controls_and_failures():
    hub = FakeHub()
    brain = make_brain(lambda request: chat_response("x"), device_hub=hub)
    result = await brain.run_tool("music", {"action": "next"})
    assert result["ok"] is True and hub.submitted[-1][1] == {"type": "media", "keycode": 87, "label": "next"}
    result = await brain.run_tool("music", {"action": "volume_down"})
    assert result["ok"] is True and hub.submitted[-1][1]["direction"] == "down"

    offline = make_brain(lambda request: chat_response("x"), device_hub=FakeHub({"ok": False, "offline": True}))
    result = await offline.run_tool("music", {"action": "pause"})
    assert result["ok"] is False and result["phone_offline"] is True
    assert "Termux" in result["error"] and "isn't connected" in result["error"]

    timeout = make_brain(lambda request: chat_response("x"), device_hub=FakeHub({"ok": False, "timeout": True}))
    result = await timeout.run_tool("music", {"action": "pause"})
    assert result["ok"] is False and result["timeout"] is True and "not confirmed" in result["error"]

    failed = make_brain(
        lambda request: chat_response("x"),
        device_hub=FakeHub({"ok": False, "detail": "activity blocked"}),
    )
    result = await failed.run_tool("music", {"action": "pause"})
    assert result["ok"] is False and "activity blocked" in result["error"]


async def test_music_laptop_play_and_media_use_pc_bridge(monkeypatch):
    monkeypatch.setattr(music, "search_youtube", lambda query: TRACK)
    bridge_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(BRIDGE_URL):
            bridge_calls.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "message": "Opened in Chrome"})
        return chat_response("x")

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("music", {"action": "play", "query": "never gonna", "device": "laptop"})
    assert result["ok"] is True and result["device"] == "laptop" and result["service"] == "youtube"
    # The PC bridge payload always carries the shared fields; only action and target matter here.
    assert bridge_calls[-1]["action"] == "open_url"
    assert bridge_calls[-1]["target"] == TRACK["youtube_url"]
    assert result["summary"] == "The laptop accepted the command: Opened in Chrome"

    result = await brain.run_tool("music", {"action": "play", "query": "never gonna", "device": "laptop", "service": "ytmusic"})
    assert result["ok"] is True and bridge_calls[-1]["target"] == TRACK["ytmusic_url"]

    result = await brain.run_tool("music", {"action": "pause", "device": "laptop"})
    assert result["ok"] is True and bridge_calls[-1]["action"] == "media" and bridge_calls[-1]["target"] == "play_pause"
    result = await brain.run_tool("music", {"action": "next", "device": "laptop"})
    assert result["ok"] is True and bridge_calls[-1]["target"] == "next"
    result = await brain.run_tool("music", {"action": "volume_up", "device": "laptop"})
    assert result["ok"] is True and bridge_calls[-1]["target"] == "volume_up"

    result = await brain.run_tool("music", {"action": "play", "query": "Shape of You", "device": "laptop", "service": "spotify"})
    assert result["ok"] is True and bridge_calls[-1]["target"] == "https://open.spotify.com/search/Shape+of+You"


async def test_music_laptop_reports_unconfigured_bridge_and_bad_args(monkeypatch):
    monkeypatch.setattr(music, "search_youtube", lambda query: TRACK)
    brain = make_brain(lambda request: chat_response("x"), pc_bridge_url="", pc_bridge_token="")
    result = await brain.run_tool("music", {"action": "play", "query": "lofi", "device": "laptop"})
    assert result["ok"] is False and result["configuration_required"] is True

    result = await brain.run_tool("music", {"action": "explode"})
    assert result["ok"] is False and "Unsupported music action" in result["error"]
