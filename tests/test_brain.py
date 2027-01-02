from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import memory
from app.brain import (
    EMAIL_CALL_INSTRUCTION,
    GROQ_BASE_URL,
    ISLAMABAD_LAT,
    ISLAMABAD_LON,
    MAX_EMAIL_OPENER_CHARS,
    MAX_REMINDER_OPENER_CHARS,
    MAX_TOOL_ROUNDS,
    PC_ACTIONS,
    REMINDER_CALL_INSTRUCTION,
    SYSTEM_PROMPT,
    TOOL_SCHEMAS,
    WHISPER_PROMPT,
    JarvisBrain,
    build_model_chain,
    clean_reply,
    normalize_pc_command,
    reminder_fallback_opener,
    system_prompt_for,
    whisper_prompt_for,
)
from app.email_watcher import email_fallback_opener
from conftest import silence_pcm

WEATHER_URL = "https://weather.test/v1/forecast"
GEOCODE_URL = "https://geo.test/v1/search"
BRIDGE_URL = "https://laptop.test/bridge"


def chat_response(content=None, tool_calls=None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})


def tool_call(name: str, arguments: dict, call_id: str = "call_1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def make_brain(handler, **kwargs) -> JarvisBrain:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    options = dict(
        groq_api_key="gsk-test",
        chat_model="openai/gpt-oss-20b",
        stt_model="whisper-large-v3-turbo",
        stt_language="en",
        client=client,
        weather_url=WEATHER_URL,
        geocode_url=GEOCODE_URL,
        clock=lambda: datetime(2026, 12, 28, 9, 30),
    )
    options.update(kwargs)
    return JarvisBrain(**options)


def weather_payload(temp=24.4, code=1, humidity=48.0, wind=11.2) -> httpx.Response:
    return httpx.Response(200, json={
        "current": {
            "time": "2026-12-28T09:30",
            "temperature_2m": temp,
            "relative_humidity_2m": humidity,
            "weather_code": code,
            "wind_speed_10m": wind,
        }
    })


# --------------------------------------------------------------------------- helpers
def test_clean_reply_strips_quotes_markdown_and_whitespace():
    assert clean_reply('  "Good evening, sir."  ') == "Good evening, sir."
    assert clean_reply("**Sorted.**  It's done.") == "Sorted. It's done."
    assert clean_reply("- First point") == "First point"
    assert clean_reply(None) == ""
    assert clean_reply("   ") == ""


def test_normalize_pc_command():
    assert normalize_pc_command({"action": "OPEN_APP", "target": "Google Chrome"}) == (
        {"action": "open_app", "target": "chrome", "text": ""}, None,
    )
    assert normalize_pc_command({"action": "open_url", "target": "example.com"})[0]["target"] == "https://example.com"
    assert normalize_pc_command({"action": "open_url", "target": "javascript:alert(1)"})[0]["target"] == ""
    assert normalize_pc_command({"action": "open_url", "target": "ftp://x"})[1] is not None
    typed = normalize_pc_command({
        "action": "type_text", "text": "Hello world", "target": "  freecode  app ", "submit": "true",
    })
    assert typed == ({"action": "type_text", "target": "freecode app", "text": "Hello world", "submit": True}, None)
    assert normalize_pc_command({"action": "type_text", "text": "Hello world"}) == (
        {"action": "type_text", "target": "", "text": "Hello world", "submit": False}, None,
    )
    assert normalize_pc_command({"action": "type_text", "text": "  "})[1] is not None
    assert normalize_pc_command({"action": "press_keys", "target": "Control + Shift + T"})[0]["target"] == "ctrl+shift+t"
    assert normalize_pc_command({"action": "press_keys", "target": "Cmd + Space"})[0]["target"] == "win+space"
    assert normalize_pc_command({"action": "press_keys", "target": ""})[1] is not None
    # The Run dialog shortcut is deliberately not allowed: type_text must never be paired with it.
    assert normalize_pc_command({"action": "press_keys", "target": "win+r"})[1] is not None
    assert normalize_pc_command({"action": "press_keys", "target": "Windows + R"})[1] is not None
    assert normalize_pc_command({"action": "press_keys", "target": "ctrl+alt+delete"})[1] is not None
    assert normalize_pc_command({"action": "press_keys", "target": "win+l"})[0]["target"] == "win+l"
    assert normalize_pc_command({"action": "media", "target": "play"})[0]["target"] == "play_pause"
    assert normalize_pc_command({"action": "media", "target": "volume_up"})[0]["target"] == "volume_up"
    assert normalize_pc_command({"action": "media", "target": "nonsense"})[0]["target"] == "play_pause"
    assert normalize_pc_command({"action": "status"})[0]["action"] == "status"
    # system_status and lock take no arguments and drop any stray target/text.
    assert normalize_pc_command({"action": "system_status", "target": "x", "text": "y"}) == (
        {"action": "system_status", "target": "", "text": ""}, None,
    )
    assert normalize_pc_command({"action": "LOCK", "target": "ignored"}) == (
        {"action": "lock", "target": "", "text": ""}, None,
    )
    bad = normalize_pc_command({"action": "format_disk"})
    assert bad[1] is not None and bad[0]["target"] == ""
    assert normalize_pc_command({"action": "run_command", "target": "dir"})[1] is not None


def test_normalize_pc_command_open_url_requires_a_full_target():
    for bad in ("", "   ", None):
        command, problem = normalize_pc_command({"action": "open_url", "target": bad})
        assert command == {"action": "open_url", "target": "", "text": ""}
        assert problem is not None and "full URL" in problem and "https://" in problem


async def test_pc_command_open_url_without_target_returns_a_hint_without_contacting_the_bridge():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "open_url", "target": ""})
    assert result["ok"] is False and result["configuration_required"] is False
    assert "full URL" in result["error"] and "https://" in result["error"]
    assert calls == []  # nothing is sent to the laptop bridge


def test_brain_key_allowlist_matches_the_pc_bridge():
    from app.brain import PC_KEY_COMBOS
    from pc_bridge.server import ALLOWED_KEYS

    assert PC_KEY_COMBOS == ALLOWED_KEYS
    assert "win+r" not in PC_KEY_COMBOS


# --------------------------------------------------------------------------- speech to text
async def test_transcribe_uploads_wav_to_groq():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["content_type"] = request.headers.get("content-type", "")
        seen["body"] = request.content
        return httpx.Response(200, json={"text": "  what is the weather  "})

    brain = make_brain(handler)
    text = await brain.transcribe(silence_pcm(0.3))
    assert text == "what is the weather"
    assert seen["path"] == "/openai/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer gsk-test"
    assert seen["content_type"].startswith("multipart/form-data")
    assert b"whisper-large-v3-turbo" in seen["body"]
    assert b"RIFF" in seen["body"]
    # The name hint is sent as the multipart "prompt" field; OWNER_NAME customises it.
    assert b'name="prompt"' in seen["body"]
    assert b"Caller name is Owner. Assistant name is JARVIS." in seen["body"]
    assert WHISPER_PROMPT == "Caller name is Owner. Assistant name is JARVIS."
    assert whisper_prompt_for() == WHISPER_PROMPT


async def test_owner_name_customizes_whisper_hint_and_system_prompt():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/transcriptions"):
            seen["body"] = request.content
            return httpx.Response(200, json={"text": "hello"})
        seen["system"] = json.loads(request.content)["messages"][0]["content"]
        return chat_response("At your service, sir.")

    brain = make_brain(handler, owner_name="  Ada   Lovelace ")
    assert brain.owner_name == "Ada Lovelace"
    await brain.transcribe(silence_pcm(0.1))
    assert b"Caller name is Ada Lovelace. Assistant name is JARVIS." in seen["body"]

    await brain.reply([], "hello")
    assert seen["system"].startswith(system_prompt_for("Ada Lovelace"))
    assert "The caller's name is Ada Lovelace." in seen["system"]
    assert "Never say Ada Lovelace or any other version" in seen["system"]
    assert "The caller's name is Owner." not in seen["system"]

    # A blank OWNER_NAME falls back to the generic "Owner" persona.
    assert make_brain(handler, owner_name="   ").owner_name == "Owner"
    assert system_prompt_for("") == SYSTEM_PROMPT
    assert whisper_prompt_for("") == WHISPER_PROMPT


async def test_transcribe_error_maps_to_brain_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    brain = make_brain(handler)
    with pytest.raises(Exception) as info:
        await brain.transcribe(silence_pcm(0.3))
    assert "API key" in str(info.value)


# --------------------------------------------------------------------------- chat
async def test_reply_plain_and_payload_shape():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["payload"] = json.loads(request.content)
        return chat_response(' "Good evening, sir. All systems are nominal." ')

    brain = make_brain(handler)
    reply = await brain.reply([{"role": "user", "content": "status"}, {"role": "assistant", "content": "Nominal."}], "and now?")
    assert reply == "Good evening, sir. All systems are nominal."
    assert seen["path"] == "/openai/v1/chat/completions"
    payload = seen["payload"]
    assert payload["model"] == "openai/gpt-oss-20b"
    assert payload["temperature"] == 0.55
    # "and now?" is casual chat with no tool keyword: no function tools and no tool_choice are
    # sent. Groq's server-side browser_search is still appended for gpt-oss so the chat model can
    # look up live information, with citation clutter disabled.
    assert "tool_choice" not in payload
    assert [tool["function"]["name"] for tool in payload["tools"] if "function" in tool] == []
    assert payload["tools"] == [{"type": "browser_search"}]
    assert sum(1 for tool in payload["tools"] if tool.get("type") == "browser_search") == 1
    assert payload["citation_options"] == "disabled"
    roles = [message["role"] for message in payload["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert "Current date and time" in payload["messages"][0]["content"]


async def test_reply_runs_tool_and_feeds_result_back():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            payload = json.loads(request.content)
            requests.append(payload)
            if len(requests) == 1:
                return chat_response(None, [tool_call("get_weather", {"location": "Islamabad"})])
            return chat_response("It is twenty-four degrees and mainly clear in Islamabad, sir.")
        if str(request.url).startswith(WEATHER_URL):
            query = dict(request.url.params)
            assert float(query["latitude"]) == pytest.approx(ISLAMABAD_LAT, abs=0.01)
            assert float(query["longitude"]) == pytest.approx(ISLAMABAD_LON, abs=0.01)
            return weather_payload()
        raise AssertionError(f"unexpected request {request.url}")

    events = []

    async def on_tool(name: str, arguments: dict) -> None:
        events.append((name, arguments))

    brain = make_brain(handler)
    reply = await brain.reply([], "what's the weather like?", on_tool=on_tool)
    assert reply == "It is twenty-four degrees and mainly clear in Islamabad, sir."
    assert events == [("get_weather", {"location": "Islamabad"})]
    assert len(requests) == 2
    second = requests[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["id"] == "call_1"
    assert second[-1]["role"] == "tool" and second[-1]["name"] == "get_weather"
    result = json.loads(second[-1]["content"])
    assert result["ok"] is True
    assert result["temperature_c"] == 24.4
    assert result["condition"] == "mainly clear skies"
    assert result["humidity_percent"] == 48
    assert result["wind_kmh"] == 11.2


async def test_reply_pc_command_reaches_the_bridge():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            payload = json.loads(request.content)
            if payload["messages"][-1]["role"] == "user":
                return chat_response(None, [tool_call("pc_command", {"action": "open_app", "target": "Google Chrome", "text": ""})])
            tool_result = json.loads(payload["messages"][-1]["content"])
            assert tool_result["ok"] is True
            return chat_response("Chrome is opening on your laptop, sir.")
        if str(request.url).startswith(BRIDGE_URL):
            seen["authorization"] = request.headers.get("authorization")
            seen["api_key"] = request.headers.get("x-api-key")
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"message": "Opened chrome."})
        raise AssertionError(f"unexpected request {request.url}")

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="bridge-secret")
    reply = await brain.reply([], "open chrome on my laptop")
    assert reply == "Chrome is opening on your laptop, sir."
    assert seen["authorization"] == "Bearer bridge-secret"
    assert seen["api_key"] is None
    assert seen["body"] == {"action": "open_app", "target": "chrome", "text": ""}


async def test_reply_stops_offering_function_tools_on_the_final_round():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        # Keep asking for a function tool; once it is no longer offered the content field is used.
        return chat_response("Fine weather, sir.", [tool_call("get_weather", {})])

    def weather_or_chat(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return handler(request)
        return weather_payload()

    brain = make_brain(weather_or_chat)
    reply = await brain.reply([], "weather?")
    assert reply == "Fine weather, sir."
    assert MAX_TOOL_ROUNDS == 3
    assert len(requests) == MAX_TOOL_ROUNDS + 1  # 3 tool rounds, then one forced plain answer
    for payload in requests[:-1]:
        assert payload["tool_choice"] == "auto"
        assert any("function" in tool for tool in payload["tools"])
        assert {"type": "browser_search"} in payload["tools"]
        assert payload["citation_options"] == "disabled"
    # The forced final round offers no function tool and no tool_choice; only Groq's server-side
    # browser_search (which never comes back as a client-side tool_call) stays available.
    final = requests[-1]
    assert final["tools"] == [{"type": "browser_search"}]
    assert "tool_choice" not in final
    assert final["citation_options"] == "disabled"


async def test_reply_retries_once_on_server_error(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return chat_response("Back online, sir.")

    import app.brain as brain_module

    async def fast_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fast_sleep)
    brain = make_brain(handler)
    assert await brain.reply([], "hello") == "Back online, sir."
    assert len(calls) == 2
    assert sleeps == [brain_module.RETRY_DELAY_SECONDS] == [0.8]


async def test_reply_retries_rate_limit_with_two_second_then_three_and_a_half_second_waits(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) <= 2:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return chat_response("Back after the pause, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    assert brain_module.RATE_LIMIT_RETRY_DELAYS == (2.0, 3.5)
    brain = make_brain(handler)
    assert await brain.reply([], "hello") == "Back after the pause, sir."
    assert len(calls) == 3  # first attempt plus two retries
    assert sleeps == [2.0, 3.5]


async def test_reminder_opener_retries_once_on_rate_limit_then_uses_the_llm_line(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return chat_response("Hey Owner, time to take your medicine.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler)
    opener = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert opener == "Hey Owner, time to take your medicine."
    assert len(calls) == 2
    assert sleeps == [2.0]


async def test_reminder_opener_falls_back_after_three_rate_limits(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler)
    opener = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert opener == reminder_fallback_opener("take your medicine")
    assert len(calls) == 3  # one attempt plus exactly two retries
    assert sleeps == [2.0, 3.5]


async def test_transcription_also_waits_and_retries_once_on_rate_limit(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return httpx.Response(200, json={"text": " hello jarvis "})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler)
    assert await brain.transcribe(b"\x00\x00" * 160) == "hello jarvis"
    assert len(calls) == 2
    assert calls[0].url.path == calls[1].url.path == "/openai/v1/audio/transcriptions"
    assert sleeps == [2.0]


async def test_reply_rate_limit_three_times_raises_brain_error(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    import app.brain as brain_module

    async def fast_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        return None

    monkeypatch.setattr(brain_module.asyncio, "sleep", fast_sleep)
    brain = make_brain(handler)
    from app.brain import BrainError

    with pytest.raises(BrainError) as info:
        await brain.reply([], "hello")
    assert len(calls) == 3  # one attempt plus two retries, no more
    assert sleeps == [2.0, 3.5]
    assert "rate" in str(info.value).lower()
    assert info.value.spoken


# --------------------------------------------------------------------------- chat model fallback on 429
def test_build_model_chain_dedupes_and_excludes_the_primary():
    assert build_model_chain("openai/gpt-oss-20b") == ["openai/gpt-oss-20b"]
    assert build_model_chain("openai/gpt-oss-20b", []) == ["openai/gpt-oss-20b"]
    assert build_model_chain(
        "openai/gpt-oss-20b", [" openai/gpt-oss-120b ", "openai/gpt-oss-20b", "qwen/qwen3.8-27b", "", "openai/gpt-oss-120b", None],
    ) == ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    # The JarvisBrain constructor applies the same normalisation.
    brain = make_brain(lambda request: chat_response("x"), fallback_models=["openai/gpt-oss-20b", "m2", "m2", " "])
    assert brain.model_chain == ["openai/gpt-oss-20b", "m2"]
    assert brain.fallback_models == ["m2"]
    assert make_brain(lambda request: chat_response("x")).model_chain == ["openai/gpt-oss-20b"]


async def test_reply_rate_limit_switches_to_fallback_model_immediately_and_keeps_tool_calls(monkeypatch, caplog):
    seen: list[dict] = []
    sleeps: list[float] = []
    fallback_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fallback_calls
        if not request.url.path.endswith("/chat/completions"):
            assert str(request.url).startswith(WEATHER_URL)
            return weather_payload()
        payload = json.loads(request.content)
        seen.append(payload)
        if payload["model"] == "openai/gpt-oss-20b":
            return httpx.Response(429, json={"error": {"message": "Rate limit reached for model openai/gpt-oss-20b"}})
        fallback_calls += 1
        if fallback_calls == 1:
            return chat_response(None, [tool_call("get_weather", {"location": "Islamabad"})])
        return chat_response("It is twenty-four degrees and mainly clear in Islamabad, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    assert brain.model_chain == ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "Good evening, sir."}]
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply(history, "what is the weather in Islamabad?")

    assert reply == "It is twenty-four degrees and mainly clear in Islamabad, sir."
    assert sleeps == []  # the fallback model was tried immediately, with no multi-second wait
    assert [payload["model"] for payload in seen] == [
        "openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "openai/gpt-oss-120b",
    ]
    first_primary, first_fallback, second_primary, second_fallback = seen
    # Only the model changes on a fallback: tools, prompt, history and sampling settings are identical.
    assert {k: v for k, v in first_primary.items() if k != "model"} == {
        k: v for k, v in first_fallback.items() if k != "model"
    }
    assert first_fallback["tool_choice"] == "auto" and first_fallback["tools"]
    # Both gpt-oss models support browser_search, so the fallback keeps the live search tool too.
    assert first_fallback["tools"][-1] == {"type": "browser_search"}
    assert first_fallback["citation_options"] == "disabled"
    assert first_fallback["temperature"] == 0.55 and first_fallback["max_tokens"] == 450
    assert first_fallback["messages"][0]["role"] == "system"
    assert [m["content"] for m in first_fallback["messages"][1:]] == [
        "hello", "Good evening, sir.", "what is the weather in Islamabad?",
    ]
    # The tool call returned by the fallback model was executed, and the next round carries the result.
    assert second_primary["messages"][-2]["role"] == "assistant"
    assert second_primary["messages"][-2]["tool_calls"][0]["id"] == "call_1"
    assert second_primary["messages"][-2]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert second_primary["messages"][-1]["role"] == "tool" and second_primary["messages"][-1]["name"] == "get_weather"
    result = json.loads(second_primary["messages"][-1]["content"])
    assert result["ok"] is True and result["temperature_c"] == 24.4 and result["condition"] == "mainly clear skies"
    assert second_fallback["messages"] == second_primary["messages"]
    # Each switch is logged with the old and new model names.
    switch_logs = [record.getMessage() for record in caplog.records if "falling back" in record.getMessage()]
    assert len(switch_logs) == 2
    assert all(
        "Groq rate limit (429) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b" in line
        for line in switch_logs
    )


async def test_reply_rate_limit_walks_the_whole_chain_before_sleeping(monkeypatch, caplog):
    seen_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen_models.append(model)
        # First pass: every model is rate-limited. Second pass: the last fallback answers.
        if model == "qwen/qwen3.8-27b" and len(seen_models) > 3:
            return chat_response("Back on the fallback model, sir.")
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "hello")
    assert reply == "Back on the fallback model, sir."
    chain = ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    assert seen_models == chain + chain
    assert sleeps == [2.0]  # one wait after all three models were rate-limited, then the chain restarts
    messages = [record.getMessage() for record in caplog.records]
    assert "Groq rate limit (429) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b (the conversation)" in messages
    assert "Groq rate limit (429) on openai/gpt-oss-120b; falling back to qwen/qwen3.8-27b (the conversation)" in messages
    assert sum("retry 1 of 2 in 2.0 s" in message for message in messages) == 1


async def test_reply_falls_through_the_whole_chain_before_sleeping_and_gives_up_with_the_existing_error(monkeypatch, caplog):
    seen_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_models.append(json.loads(request.content)["model"])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    from app.brain import BrainError

    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        with pytest.raises(BrainError) as info:
            await brain.reply([], "hello")

    chain = ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    # Every pass tries all three models before any sleep: 3 models x 3 passes (initial + two retries).
    assert seen_models == chain * 3
    assert sleeps == [2.0, 3.5]
    assert "rate" in str(info.value).lower()
    assert info.value.spoken
    messages = [record.getMessage() for record in caplog.records]
    assert sum("retry 1 of 2 in 2.0 s" in message and "all 3 models" in message for message in messages) == 1
    assert sum("retry 2 of 2 in 3.5 s" in message and "all 3 models" in message for message in messages) == 1


GEMINI_TEST_URL = "https://gemini.test/v1beta/openai"
GEMINI_DEFAULT_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


async def test_groq_rate_limit_falls_back_to_gemini_immediately_without_retrying_groq(monkeypatch, caplog):
    groq_payloads: list[dict] = []
    gemini_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_requests.append(request)
            return chat_response("Gemini here, sir.")
        groq_payloads.append(json.loads(request.content))
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL + "/",
    )
    assert brain.gemini_fallback_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "what's the weather like?")

    assert reply == "Gemini here, sir."
    # Every Groq model is tried exactly once; the turn switches straight to Gemini with no sleep.
    assert [payload["model"] for payload in groq_payloads] == [
        "openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b",
    ]
    assert sleeps == []
    assert len(gemini_requests) == 1
    gemini_request = gemini_requests[0]
    assert str(gemini_request.url) == GEMINI_TEST_URL + "/chat/completions"
    assert gemini_request.headers["Authorization"] == "Bearer gemini-test-key"
    assert gemini_request.headers["Accept"] == "application/json"
    gemini_payload = json.loads(gemini_request.content)
    assert gemini_payload["model"] == "gemini-3.5-flash-lite"
    # The same conversation payload is sent: client tools stay, browser_search is never added.
    assert [tool["function"]["name"] for tool in gemini_payload["tools"]] == ["get_weather"]
    assert all(tool.get("type") != "browser_search" for tool in gemini_payload["tools"])
    assert "citation_options" not in gemini_payload
    assert gemini_payload["tool_choice"] == "auto"
    assert gemini_payload["messages"][-1] == {"role": "user", "content": "what's the weather like?"}
    assert gemini_payload["temperature"] == 0.55 and gemini_payload["max_tokens"] == 450
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Groq rate limit (429) on all 3 models (openai/gpt-oss-20b, openai/gpt-oss-120b, qwen/qwen3.8-27b) "
        "while handling the conversation; falling back to Gemini" in message
        for message in messages
    )


async def test_gemini_fallback_uses_the_default_endpoint_and_walks_its_two_models(monkeypatch, caplog):
    gemini_calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEMINI_DEFAULT_URL):
            gemini_calls.append(request)
            model = json.loads(request.content)["model"]
            if len(gemini_calls) == 1:
                assert model == "gemini-3.5-flash-lite"
                return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
            assert model == "gemini-3.1-flash-lite"
            return chat_response("Back from the second Gemini model, sir.")
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    # No gemini_base_url: the public OpenAI-compatible endpoint is used.
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b"], gemini_api_key="gemini-test-key")
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "hello")

    assert reply == "Back from the second Gemini model, sir."
    assert [str(call.url) for call in gemini_calls] == [GEMINI_DEFAULT_URL + "/chat/completions"] * 2
    assert [json.loads(call.content)["model"] for call in gemini_calls] == [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
    ]
    # Both Gemini models are tried back to back before any wait.
    assert sleeps == []
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Gemini rate limit (429) on gemini-3.5-flash-lite; falling back to gemini-3.1-flash-lite (the conversation)" in message
        for message in messages
    )


async def test_gemini_rate_limit_retries_only_gemini_and_gives_up_with_a_gemini_error(monkeypatch, caplog):
    groq_models: list[str] = []
    gemini_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_models.append(payload["model"])
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        groq_models.append(payload["model"])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL,
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        with pytest.raises(brain_module.BrainError) as info:
            await brain.reply([], "hello")

    assert info.value.rate_limited is True
    assert "Gemini is rate-limiting the conversation right now." in str(info.value)
    assert info.value.spoken == brain_module.UNREACHABLE_REPLY
    # Groq is contacted exactly once per Groq model; the retries only touch Gemini's chain.
    assert groq_models == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    gemini_chain = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert gemini_models == gemini_chain * 3
    assert sleeps == [2.0, 3.5]
    messages = [record.getMessage() for record in caplog.records]
    assert sum(
        "Gemini rate limit (429) on all 2 models (gemini-3.5-flash-lite, gemini-3.1-flash-lite) "
        "while handling the conversation; retry 1 of 2 in 2.0 s" in message
        for message in messages
    ) == 1
    assert sum(
        "Gemini rate limit (429) on all 2 models (gemini-3.5-flash-lite, gemini-3.1-flash-lite) "
        "while handling the conversation; retry 2 of 2 in 3.5 s" in message
        for message in messages
    ) == 1


async def test_blank_gemini_key_keeps_the_groq_only_retries(monkeypatch):
    seen_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert "generativelanguage" not in request.url.host
        seen_models.append(json.loads(request.content)["model"])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b"], gemini_api_key="   ")
    with pytest.raises(brain_module.BrainError) as info:
        await brain.reply([], "hello")

    assert info.value.rate_limited is True
    assert "Groq is rate-limiting the conversation right now." in str(info.value)
    chain = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    assert seen_models == chain * 3
    assert sleeps == [2.0, 3.5]


async def test_transcription_never_uses_gemini(monkeypatch):
    gemini_calls = 0
    groq_calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gemini_calls, groq_calls
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_calls += 1
            return chat_response("should not be used")
        groq_calls += 1
        if groq_calls == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return httpx.Response(200, json={"text": "hello jarvis"})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL,
    )
    assert await brain.transcribe(b"\x00\x00" * 160) == "hello jarvis"
    # Speech recognition stays on Groq: no fallback model, no Gemini, just the plain 429 retry.
    assert gemini_calls == 0
    assert groq_calls == 2
    assert sleeps == [2.0]


async def test_reminder_opener_falls_back_to_gemini_when_groq_is_rate_limited(monkeypatch):
    gemini_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_models.append(payload["model"])
            return chat_response("Just a quick nudge, sir: take your medicine.")
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL,
    )
    opener = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert opener == "Just a quick nudge, sir: take your medicine."
    assert gemini_models == ["gemini-3.5-flash-lite"]
    assert sleeps == []


async def test_gemini_fallback_continues_after_a_tool_round_succeeds(monkeypatch):
    bridge_calls: list[dict] = []
    gemini_payloads: list[dict] = []
    groq_calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal groq_calls
        if str(request.url).startswith(BRIDGE_URL):
            bridge_calls.append(json.loads(request.content))
            return httpx.Response(200, json={
                "ok": True, "action": "open_url", "message": "Opened https://example.com.",
            })
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_payloads.append(json.loads(request.content))
            return chat_response("Opened example dot com for you, sir.")
        groq_calls += 1
        if groq_calls == 1:
            return chat_response(None, [tool_call("pc_command", {"action": "open_url", "target": "https://example.com"})])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        pc_bridge_url=BRIDGE_URL,
        pc_bridge_token="k",
        fallback_models=["openai/gpt-oss-120b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL,
    )
    reply = await brain.reply([], "open example dot com")
    assert reply == "Opened example dot com for you, sir."
    assert bridge_calls == [{"action": "open_url", "target": "https://example.com", "text": ""}]
    assert sleeps == []
    assert len(gemini_payloads) == 1 and gemini_payloads[0]["model"] == "gemini-3.5-flash-lite"
    # Gemini's OpenAI-compatible endpoint rejects replayed tool_calls without its own
    # thought_signature, so the tool round is folded into plain assistant text instead.
    gemini_messages = gemini_payloads[0]["messages"]
    assert all(message.get("role") != "tool" for message in gemini_messages)
    assert all("tool_calls" not in message for message in gemini_messages)
    folded = gemini_messages[-1]
    assert folded["role"] == "assistant"
    assert "I called the pc_command tool with" in folded["content"]
    assert "https://example.com" in folded["content"]
    assert '"ok": true' in folded["content"]
    assert "Opened https://example.com." in folded["content"]


async def test_reply_rate_limit_after_a_successful_tool_confirms_it_instead_of_apologising(monkeypatch, caplog):
    chat_models: list[str] = []
    bridge_calls: list[dict] = []
    sleeps: list[float] = []
    tool_round_served = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_round_served
        if str(request.url).startswith(BRIDGE_URL):
            bridge_calls.append(json.loads(request.content))
            return httpx.Response(200, json={
                "ok": True, "action": "open_url", "message": "Opened https://example.com.",
            })
        payload = json.loads(request.content)
        chat_models.append(payload["model"])
        if not tool_round_served:
            tool_round_served = True
            return chat_response(None, [tool_call("pc_command", {"action": "open_url", "target": "https://example.com"})])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        pc_bridge_url=BRIDGE_URL,
        pc_bridge_token="k",
        fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "open example dot com")

    # The action already ran, so the caller hears confirmation instead of the services apology.
    assert reply == "Done, sir."
    assert reply != brain_module.UNREACHABLE_REPLY
    assert bridge_calls == [{"action": "open_url", "target": "https://example.com", "text": ""}]
    chain = ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    # Round one (tool call) used the primary; the follow-up reply then tried every model on each pass.
    assert chat_models == ["openai/gpt-oss-20b", *(chain * 3)]
    assert sleeps == [2.0, 3.5]  # normal Rate limit policy still runs before giving up
    assert any("after pc_command succeeded" in record.getMessage() for record in caplog.records)


async def test_reply_rate_limit_after_a_failed_tool_still_raises_the_apology(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if str(request.url).startswith(BRIDGE_URL):
            return httpx.Response(500, json={"message": "kaboom"})
        calls += 1
        if calls == 1:
            return chat_response(None, [tool_call("pc_command", {"action": "open_url", "target": "https://example.com"})])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    with pytest.raises(brain_module.BrainError) as info:
        await brain.reply([], "open example dot com")
    assert info.value.rate_limited is True
    assert info.value.spoken == brain_module.UNREACHABLE_REPLY
    assert sleeps == [2.0, 3.5]


async def test_non_rate_limit_errors_never_switch_models(monkeypatch):
    seen_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_models.append(json.loads(request.content)["model"])
        if len(seen_models) == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return chat_response("Back online, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    assert await brain.reply([], "hello") == "Back online, sir."
    assert seen_models == ["openai/gpt-oss-20b", "openai/gpt-oss-20b"]  # short retry stays on the primary
    assert sleeps == [0.8]

    # A non-retryable client error fails immediately and never touches a fallback.
    seen_models.clear()
    sleeps.clear()

    def unauthorized(request: httpx.Request) -> httpx.Response:
        seen_models.append(json.loads(request.content)["model"])
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    brain = make_brain(unauthorized, fallback_models=["openai/gpt-oss-120b"])
    with pytest.raises(brain_module.BrainError):
        await brain.reply([], "hello")
    assert seen_models == ["openai/gpt-oss-20b"]
    assert sleeps == []


async def test_reminder_opener_uses_fallback_model_on_rate_limit_without_waiting(monkeypatch, caplog):
    seen_models: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen_models.append(model)
        if model == "openai/gpt-oss-20b":
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return chat_response("Just a quick nudge, sir: take your medicine.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b"])
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        opener = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert opener == "Just a quick nudge, sir: take your medicine."
    assert seen_models == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    assert sleeps == []
    assert any(
        "Groq rate limit (429) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b" in record.getMessage()
        for record in caplog.records
    )


async def test_transcription_has_no_model_fallback_chain(monkeypatch, caplog):
    calls = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return httpx.Response(200, json={"text": "hello jarvis"})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        assert await brain.transcribe(b"\x00\x00" * 160) == "hello jarvis"
    # Speech recognition has no fallback model: it waits and retries the same request, and never logs a switch.
    assert len(calls) == 2
    assert sleeps == [2.0]
    assert not any("falling back" in record.getMessage() for record in caplog.records)


async def test_reply_empty_answer_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return chat_response("   ")

    from app.brain import BrainError

    brain = make_brain(handler)
    with pytest.raises(BrainError):
        await brain.reply([], "hello")


# --------------------------------------------------------------------------- live browser search
def test_browser_search_helper_appends_to_existing_tools_and_gates_by_model():
    from app.brain import BROWSER_SEARCH_TOOL, supports_browser_search, with_browser_search

    assert supports_browser_search("openai/gpt-oss-20b")
    assert supports_browser_search("openai/gpt-oss-120b")
    assert supports_browser_search(" OpenAI/GPT-OSS-120B ")
    assert not supports_browser_search("qwen/qwen3.8-27b")
    assert not supports_browser_search("")
    assert not supports_browser_search(None)

    function_tools = [{"type": "function", "function": {"name": "pc_command"}}]
    base = {"model": "openai/gpt-oss-120b", "messages": [], "tools": function_tools, "tool_choice": "auto"}
    payload = with_browser_search(base, "openai/gpt-oss-120b")
    assert payload["tools"] == [*function_tools, BROWSER_SEARCH_TOOL]
    assert payload["tool_choice"] == "auto" and payload["model"] == "openai/gpt-oss-120b"
    assert payload["citation_options"] == "disabled"
    # The caller's payload is never mutated, and applying the helper twice does not duplicate the tool.
    assert base["tools"] == function_tools and "citation_options" not in base
    again = with_browser_search(payload, "openai/gpt-oss-120b")
    assert again["tools"] == [*function_tools, BROWSER_SEARCH_TOOL]

    # Without function tools browser_search is the only tool; non-gpt-oss models get nothing.
    plain = {"model": "openai/gpt-oss-20b", "messages": []}
    assert with_browser_search(plain, "openai/gpt-oss-20b")["tools"] == [{"type": "browser_search"}]
    assert with_browser_search(plain, "openai/gpt-oss-20b")["citation_options"] == "disabled"
    for model in ("qwen/qwen3.8-27b", "", None):
        untouched = with_browser_search(plain, model)
        assert untouched is plain
        assert "tools" not in untouched and "citation_options" not in untouched


async def test_reply_uses_browser_search_with_gpt_oss_120b_primary_and_no_client_tool_calls():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        # Groq executes browser_search server-side and returns the answer plus executed_tools.
        return httpx.Response(200, json={"choices": [{"index": 0, "message": {
            "role": "assistant",
            "content": "The match ended two to one, sir.",
            "executed_tools": [{"type": "browser_search", "search_results": {"results": []}}],
        }, "finish_reason": "stop"}]})

    brain = make_brain(handler, chat_model="openai/gpt-oss-120b")
    reply = await brain.reply([], "who won the match?")
    assert reply == "The match ended two to one, sir."
    assert len(seen) == 1  # the server-side search needs no extra round-trip from the brain
    payload = seen[0]
    assert payload["model"] == "openai/gpt-oss-120b"
    assert payload["tools"][-1] == {"type": "browser_search"}
    assert payload["citation_options"] == "disabled"


async def test_reply_drops_browser_search_when_falling_back_to_qwen(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if payload["model"] == "openai/gpt-oss-20b":
            return httpx.Response(429, json={"error": {"message": "Rate limit reached for model openai/gpt-oss-20b"}})
        return chat_response("The latest headline is out, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        raise AssertionError("a fallback was available; nothing should sleep")

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["qwen/qwen3.8-27b"])
    assert brain.model_chain == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    reply = await brain.reply([], "what is the latest news?")
    assert reply == "The latest headline is out, sir."
    primary, fallback = seen
    # "what is the latest news?" routes to the search group only: web_search on both models,
    # with browser_search appended after it on the primary gpt-oss call.
    assert primary["model"] == "openai/gpt-oss-20b"
    assert [tool["function"]["name"] for tool in primary["tools"] if "function" in tool] == ["web_search"]
    assert primary["tools"][-1] == {"type": "browser_search"}
    assert primary["citation_options"] == "disabled"
    assert primary["tool_choice"] == "auto"
    # qwen keeps the routed function tool (web_search) but never gets browser_search.
    assert fallback["model"] == "qwen/qwen3.8-27b"
    assert [tool["function"]["name"] for tool in fallback["tools"]] == ["web_search"]
    assert len(fallback["tools"]) == 1
    assert "citation_options" not in fallback
    assert fallback["tool_choice"] == "auto"


# --------------------------------------------------------------------------- tools
async def test_weather_defaults_to_islamabad():
    brain = make_brain(lambda request: weather_payload(temp=31.0, code=0))
    result = await brain.run_tool("get_weather", {})
    assert result["ok"] is True
    assert result["location"] == "Islamabad, Pakistan"
    assert result["temperature_c"] == 31
    assert result["condition"] == "clear skies"


async def test_weather_geocodes_other_cities():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url).startswith(GEOCODE_URL):
            return httpx.Response(200, json={"results": [{"name": "London", "latitude": 51.5085, "longitude": -0.1257, "country_code": "GB", "admin1": "England"}]})
        query = dict(request.url.params)
        assert float(query["latitude"]) == pytest.approx(51.5085)
        assert float(query["longitude"]) == pytest.approx(-0.1257)
        return weather_payload(temp=9.6, code=61)

    brain = make_brain(handler)
    result = await brain.run_tool("get_weather", {"location": "London, UK"})
    assert result["ok"] is True
    assert result["location"] == "London, England, GB"
    assert result["temperature_c"] == 9.6
    assert result["condition"] == "slight rain"


async def test_weather_unknown_city_and_service_failures():
    def no_results(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEOCODE_URL):
            return httpx.Response(200, json={"results": []})
        raise AssertionError("weather endpoint should not be called")

    brain = make_brain(no_results)
    result = await brain.run_tool("get_weather", {"location": "Atlantis"})
    assert result["ok"] is False and "Atlantis" in result["error"]

    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return chat_response("ok")
        return httpx.Response(500)

    brain = make_brain(broken)
    result = await brain.run_tool("get_weather", {})
    assert result["ok"] is False

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    brain = make_brain(offline)
    result = await brain.run_tool("get_weather", {})
    assert result["ok"] is False


async def test_pc_command_requires_bridge_configuration():
    brain = make_brain(lambda request: chat_response("x"), pc_bridge_url="", pc_bridge_token="")
    result = await brain.run_tool("pc_command", {"action": "status"})
    assert result["ok"] is False
    assert result["configuration_required"] is True
    assert "bridge" in result["error"].lower()

    # A URL without a token is just as unconfigured.
    brain = make_brain(lambda request: chat_response("x"), pc_bridge_url=BRIDGE_URL, pc_bridge_token="")
    result = await brain.run_tool("pc_command", {"action": "status"})
    assert result["ok"] is False and result["configuration_required"] is True


async def test_pc_command_bridge_failures():
    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "bad key"})

    brain = make_brain(unauthorized, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "status"})
    assert result["ok"] is False and result["configuration_required"] is True and "token" in result["error"]
    assert "PC_BRIDGE_TOKEN" in result["error"]

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    brain = make_brain(timeout, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "open_app", "target": "notepad"})
    # The bridge URL and token are configured, so a timeout must NOT claim they are missing.
    assert result["ok"] is False and result["configuration_required"] is False
    assert "in time" in result["error"] and "timed out" in result["error"]
    assert "isn't linked" not in result["error"] and "Add its URL and token" not in result["error"]

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    brain = make_brain(offline, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "open_url", "target": "https://chat.openai.com"})
    assert result["ok"] is False and result["configuration_required"] is False
    assert "ConnectError" in result["error"] and "isn't linked" not in result["error"]

    def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "kaboom"})

    brain = make_brain(server_error, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "media", "target": "mute"})
    assert result["ok"] is False
    assert result.get("configuration_required") is not True
    assert result["bridge_status"] == 500
    assert "kaboom" in result["error"]


async def test_pc_command_timeout_or_command_error_is_reported_with_the_real_reason():
    # A tunnel/bridge that answers 400 with a reason (for example close_tab found no such tab)
    # must surface that reason as ok=False, never as missing bridge configuration.
    def tab_missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "ok": False,
                "error": 'No open Chrome tab matches "xyz", so I did not press Ctrl+W. Visible tabs: Inbox, Calendar.',
                "message": 'No open Chrome tab matches "xyz", so I did not press Ctrl+W. Visible tabs: Inbox, Calendar.',
            },
        )

    brain = make_brain(tab_missing, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "close_tab", "target": "xyz"})
    assert result["ok"] is False
    assert result.get("configuration_required") is not True
    assert result["bridge_status"] == 400
    assert "did not press Ctrl+W" in result["error"]
    assert "Inbox, Calendar" in result["error"]
    assert "isn't linked" not in result["error"]

    # A 200 response whose JSON says ok=false is also treated as a failure with its reason.
    def ok_false(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "Chrome is not running, so no tab was closed."})

    brain = make_brain(ok_false, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "close_tab", "target": "chatgpt"})
    assert result["ok"] is False and result.get("configuration_required") is not True
    assert result["error"] == "Chrome is not running, so no tab was closed."
    assert result["command"]["action"] == "close_tab"

    # The only message that may tell the caller the bridge is not linked is the unconfigured case.
    unconfigured = make_brain(lambda request: chat_response("x"), pc_bridge_url="", pc_bridge_token="")
    result = await unconfigured.run_tool("pc_command", {"action": "open_url", "target": "https://chat.openai.com"})
    assert result["ok"] is False and result["configuration_required"] is True
    assert "isn't linked yet" in result["error"]


async def test_pc_command_close_tab_success_keeps_the_exact_closed_title():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "ok": True, "action": "close_tab",
            "message": 'Closed the tab "ChatGPT - Google Chrome".',
            "tab": "ChatGPT - Google Chrome", "method": "close_button",
        })

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "close_tab", "target": "  chatgpt "})
    assert seen["body"] == {"action": "close_tab", "target": "chatgpt", "text": ""}
    assert result["ok"] is True
    assert result["message"] == 'Closed the tab "ChatGPT - Google Chrome".'
    assert result["closed_tab"] == "ChatGPT - Google Chrome"


def test_pc_command_normalizes_close_tab_hibernate_and_sleep():
    assert normalize_pc_command({"action": "close_tab", "target": "  ChatGPT  tab ", "text": "x"}) == (
        {"action": "close_tab", "target": "ChatGPT tab", "text": ""}, None,
    )
    for bad in ("", "   ", "a" * 201, "tab\x00name"):
        command, problem = normalize_pc_command({"action": "close_tab", "target": bad})
        assert problem is not None and command["target"] == "", bad
    # hibernate and sleep take no arguments, like lock and system_status.
    for action in ("hibernate", "sleep"):
        assert normalize_pc_command({"action": action}) == ({"action": action, "target": "", "text": ""}, None)
        assert normalize_pc_command({"action": action.upper(), "target": "stray", "text": "stray"}) == (
            {"action": action, "target": "", "text": ""}, None,
        )
    assert {"close_tab", "hibernate", "sleep"} <= set(PC_ACTIONS)


def test_pc_command_schema_and_prompt_document_close_tab_hibernate_sleep_and_forbid_blind_ctrl_w():
    schema = next(tool["function"] for tool in TOOL_SCHEMAS if tool["function"]["name"] == "pc_command")
    actions = schema["parameters"]["properties"]["action"]["enum"]
    assert {"close_tab", "hibernate", "sleep"} <= set(actions)
    assert "close_tab" in schema["description"] and "hibernate" in schema["description"]
    assert "ctrl+w" in schema["description"]
    target = schema["parameters"]["properties"]["target"]["description"].lower()
    assert "close_tab" in target and "tab title" in target and "must never be used for a named tab" in target

    prompt = SYSTEM_PROMPT
    pc_section = prompt[prompt.index("2. pc_command"):prompt.index("3. get_current_time")]
    assert '"close_tab"' in pc_section and '"hibernate"' in pc_section and '"sleep"' in pc_section
    # Never ctrl+w for a named tab; only the current/active tab.
    assert "NEVER use" in pc_section and '"ctrl+w"' in pc_section
    assert "current or active tab" in pc_section
    assert "no tab matched" in pc_section and "visible tabs" in pc_section.lower()
    assert "cannot close a different tab by name" in pc_section
    # The "isn't linked yet" example is limited to an actually unconfigured bridge.
    assert "Only say the bridge is not linked when" in pc_section
    assert "never claim the bridge isn't linked or isn't configured" in pc_section
    assert "timeout" in pc_section and "rejected token" in pc_section


def test_close_tab_guidance_never_treats_jarvis_as_a_tab_title():
    schema = next(tool["function"] for tool in TOOL_SCHEMAS if tool["function"]["name"] == "pc_command")
    description = schema["description"]
    assert '"close the tab, JARVIS"' in description
    assert "addressing the assistant by name" in description
    assert "never close_tab with target JARVIS" in description
    assert "Never call open_url with an empty target" in description
    target = schema["parameters"]["properties"]["target"]["description"]
    assert "JARVIS" in target and "wake word" in target and "close_tab target" in target
    assert '"ctrl+w"' in target and "active tab" in target
    assert "never leave it empty" in target

    prompt = " ".join(SYSTEM_PROMPT.split())
    assert '"close the tab, JARVIS"' in prompt and '"close this tab"' in prompt
    assert "addressing you by name, not naming a tab" in prompt
    assert 'NEVER pass "JARVIS"' in prompt
    assert "never call open_url with an empty target" in prompt
    assert "ask the caller for the full address once" in prompt
    assert "OPENING WEBSITES" in prompt


def test_pc_command_normalizes_type_text_target_submit_and_youtube_search():
    assert normalize_pc_command({
        "action": "type_text", "text": "Build me a landing page\nwith dark mode", "target": "  freecode   app ", "submit": True,
    }) == ({
        "action": "type_text", "target": "freecode app", "text": "Build me a landing page\nwith dark mode", "submit": True,
    }, None)
    for truthy in (True, "true", "YES", 1, " Enter "):
        assert normalize_pc_command({"action": "type_text", "text": "x", "submit": truthy})[0]["submit"] is True
    for falsy in (False, "false", "no", 0, None, "", "maybe", "submit soon"):
        assert normalize_pc_command({"action": "type_text", "text": "x", "submit": falsy})[0]["submit"] is False
    # An over-long or corrupted window keyword is refused instead of being sent to the laptop.
    assert normalize_pc_command({"action": "type_text", "text": "x", "target": "w" * 81})[1] is not None
    assert normalize_pc_command({"action": "type_text", "text": "x", "target": "bad\x07window"})[1] is not None
    assert normalize_pc_command({"action": "type_text", "text": "x", "target": "w" * 80})[0]["target"] == "w" * 80

    assert normalize_pc_command({"action": "youtube_search", "text": "  lofi   beats & jazz "}) == (
        {"action": "youtube_search", "target": "", "text": "lofi beats & jazz"}, None,
    )
    assert normalize_pc_command({"action": "YOUTUBE_SEARCH", "target": "ignored", "text": "cooking"})[0]["target"] == ""
    for bad in ("", "   ", "x" * 201, None, "bad\x07query"):
        command, problem = normalize_pc_command({"action": "youtube_search", "text": bad})
        assert problem is not None and command["text"] == "", bad
    assert {"youtube_search"} <= set(PC_ACTIONS)


def test_pc_command_schema_and_prompt_document_type_text_target_submit_and_youtube_search():
    schema = next(tool["function"] for tool in TOOL_SCHEMAS if tool["function"]["name"] == "pc_command")
    assert "youtube_search" in schema["parameters"]["properties"]["action"]["enum"]
    assert "youtube_search" in schema["description"] and "type_text" in schema["description"]
    props = schema["parameters"]["properties"]
    assert props["submit"]["type"] == "boolean"
    assert "type_text" in props["target"]["description"] and "window" in props["target"]["description"].lower()
    assert "freecode" in props["target"]["description"]
    text_help = props["text"]["description"].lower()
    assert "type_text" in text_help and "youtube_search" in text_help and "query" in text_help

    prompt = SYSTEM_PROMPT
    pc_section = prompt[prompt.index("2. pc_command"):prompt.index("3. get_current_time")]
    assert '"submit"' in pc_section and '"youtube_search"' in pc_section
    typing = pc_section[pc_section.index("TYPING AND PASTING"):pc_section.index("YOUTUBE:")]
    assert '"type_text"' in typing and "window" in typing.lower() and "submit" in typing
    youtube = pc_section[pc_section.index("YOUTUBE:"):pc_section.index("CLOSING TABS")]
    assert '"youtube_search"' in youtube and "ALWAYS use" in youtube
    assert 'Do not use "open_url" or "type_text" for YouTube searches' in youtube


async def test_pc_command_type_text_and_youtube_search_send_the_right_payloads():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if body["action"] == "type_text":
            return httpx.Response(200, json={
                "ok": True, "action": "type_text", "message": 'Typed 11 characters into "freecode".',
                "characters": 11, "window": "freecode", "submitted": True,
            })
        return httpx.Response(200, json={
            "ok": True, "action": "youtube_search", "message": 'Searched YouTube for "lofi beats".',
            "query": "lofi beats", "url": "https://www.youtube.com/results?search_query=lofi+beats",
        })

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    typed = await brain.run_tool("pc_command", {
        "action": "type_text", "target": " freecode ", "text": "hello world", "submit": "true",
    })
    assert typed["ok"] is True
    assert typed["message"] == 'Typed 11 characters into "freecode".'
    assert typed["result"]["window"] == "freecode" and typed["result"]["characters"] == 11
    searched = await brain.run_tool("pc_command", {"action": "youtube_search", "text": "  lofi   beats "})
    assert searched["ok"] is True and searched["result"]["query"] == "lofi beats"
    assert seen == [
        {"action": "type_text", "target": "freecode", "text": "hello world", "submit": True},
        {"action": "youtube_search", "target": "", "text": "lofi beats"},
    ]


async def test_pc_command_reads_text_plain_responses():
    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Bridge is online and ready.", headers={"content-type": "text/plain"})

    brain = make_brain(plain, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "status"})
    assert result["ok"] is True
    assert result["message"] == "Bridge is online and ready."


async def test_pc_command_legacy_keyword_alias_still_sends_bearer_auth():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True, "message": "Bridge is online and ready."})

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_key="legacy-k")
    result = await brain.run_tool("pc_command", {"action": "status"})
    assert result["ok"] is True
    assert seen["authorization"] == "Bearer legacy-k"


async def test_pc_command_sends_system_status_and_lock_without_arguments():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if seen[-1]["action"] == "system_status":
            return httpx.Response(200, json={
                "ok": True, "action": "system_status",
                "message": "Battery 82% (plugged in); CPU 7%; RAM 60% used; local time 9:30 PM.",
                "system": {"battery": {"percent": 82, "plugged_in": True}, "cpu_percent": 7, "memory": {"percent_used": 60}},
            })
        return httpx.Response(200, json={"ok": True, "action": "lock", "message": "Locked the laptop."})

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    status = await brain.run_tool("pc_command", {"action": "system_status", "target": "stray", "text": "stray"})
    assert status["ok"] is True
    assert status["message"].startswith("Battery 82%")
    assert status["result"]["system"]["cpu_percent"] == 7
    locked = await brain.run_tool("pc_command", {"action": "lock"})
    assert locked["ok"] is True and locked["message"] == "Locked the laptop."
    assert seen == [
        {"action": "system_status", "target": "", "text": ""},
        {"action": "lock", "target": "", "text": ""},
    ]


async def test_pc_command_rejects_disallowed_keys_before_contacting_the_bridge():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    brain = make_brain(handler, pc_bridge_url=BRIDGE_URL, pc_bridge_token="k")
    result = await brain.run_tool("pc_command", {"action": "press_keys", "target": "win+r"})
    assert result["ok"] is False and "not allowed" in result["error"]
    assert result["configuration_required"] is False
    assert calls == []


def test_system_prompt_is_tuned_for_short_spoken_phone_replies():
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "Respond in 1 to 2 short, crisp, natural sentences" in prompt
    for required in (
        "Never output markdown",
        "asterisks",
        "bullet points",
        "emojis",
        "calm, dry, loyal JARVIS tone",
        "filler phrases",
    ):
        assert required in prompt


async def test_unknown_tool_returns_error():
    brain = make_brain(lambda request: chat_response("x"))
    result = await brain.run_tool("launch_missiles", {})
    assert result["ok"] is False
    assert "Unknown tool" in result["error"]


# --------------------------------------------------------------------------- memory + local tools
async def test_memory_context_is_injected_into_the_system_prompt():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("You prefer tea, sir.")

    brain = make_brain(handler)
    context = "THINGS YOU REMEMBER ABOUT THE CALLER FROM PREVIOUS CALLS\n- The caller prefers tea over coffee."
    assert await brain.reply([], "what do you remember?", memory_context=context) == "You prefer tea, sir."
    system = seen[0]["messages"][0]["content"]
    assert system.startswith(SYSTEM_PROMPT)
    assert context in system
    section = "\n\nCURRENT DATE AND TIME\n"
    assert section in system
    assert "Current date and time in Pakistan is Monday, 28 December 2026, 2:30 PM PKT." in system
    assert system.index(context) < system.index(section)
    roles = [message["role"] for message in seen[0]["messages"]]
    assert roles == ["system", "user"]

    seen.clear()
    await brain.reply([], "hello")
    system = seen[0]["messages"][0]["content"]
    assert "THINGS YOU REMEMBER" not in system
    assert system.startswith(SYSTEM_PROMPT)


async def test_reply_runs_local_tools_and_saves_plain_text_results(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return chat_response(None, [
                tool_call("remember_fact", {"fact": "The caller's dog is called Max."}, "call_1"),
                tool_call("forget_fact", {"keyword": "nothing-matches"}, "call_2"),
            ])
        return chat_response("Noted, sir. Max is a fine name.")

    events = []

    async def on_tool(name: str, arguments: dict) -> None:
        events.append((name, arguments))

    brain = make_brain(handler)
    reply = await brain.reply([], "remember that my dog is called Max", on_tool=on_tool)
    assert reply == "Noted, sir. Max is a fine name."
    assert events == [
        ("remember_fact", {"fact": "The caller's dog is called Max."}),
        ("forget_fact", {"keyword": "nothing-matches"}),
    ]
    tool_messages = [message for message in requests[1]["messages"] if message["role"] == "tool"]
    assert [message["name"] for message in tool_messages] == ["remember_fact", "forget_fact"]
    assert [message["tool_call_id"] for message in tool_messages] == ["call_1", "call_2"]
    # Local tools feed back compact plain text, never a JSON blob.
    assert tool_messages[0]["content"].startswith("Saved to memory (number 1):")
    assert not tool_messages[0]["content"].lstrip().startswith("{")
    assert tool_messages[1]["content"].startswith("No stored memory matched")
    assert [row["fact"] for row in memory.list_memories()] == ["The caller's dog is called Max."]


async def test_reply_handles_web_search_failure_without_crashing(monkeypatch):
    import ddgs

    class FailingDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def text(self, query, **kwargs):
            raise ConnectionError("search backend unavailable")

    monkeypatch.setattr(ddgs, "DDGS", FailingDDGS)
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return chat_response(None, [tool_call("web_search", {"query": "latest news"})])
        return chat_response("I could not look that up just now, sir.")

    brain = make_brain(handler)
    reply = await brain.reply([], "what is the latest news?")
    assert reply == "I could not look that up just now, sir."
    tool_message = requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["content"].startswith("Web search failed (ConnectionError)")


def test_clean_reply_removes_urls_markdown_and_raw_json():
    assert clean_reply("**Sorted.**  It's done.") == "Sorted. It's done."
    assert clean_reply("[The docs](https://example.com/guide) are online, sir.") == "The docs are online, sir."
    assert clean_reply("More at https://example.com/page now, sir.") == "More at now, sir."
    assert clean_reply("Visit www.example.com for details.") == "Visit for details."
    assert clean_reply('{"answer": "Hello, sir."}') == ""
    assert clean_reply('[{"tool": "web_search"}]') == ""
    assert clean_reply("```json\n{\"ok\": true}\n```") == ""
    assert clean_reply("## Heading") == "Heading"
    assert clean_reply("- bullet point") == "bullet point"
    assert clean_reply("Sunny \u2600\ufe0f today, sir.") == "Sunny today, sir."
    assert clean_reply("2026. A fine year, sir.") == "2026. A fine year, sir."


def test_system_prompt_describes_all_fourteen_tools():
    prompt = " ".join(SYSTEM_PROMPT.split())
    for name in (
        "get_weather", "pc_command", "music", "get_current_time", "web_search", "remember_fact", "forget_fact",
        "list_calendar_events", "create_calendar_event",
        "set_reminder", "list_reminders", "cancel_reminder",
        "check_emails", "send_email",
    ):
        assert name in prompt
    assert "never speak URLs, JSON, result keys, code or markdown" in prompt
    assert "never guess what is on their calendar" in prompt
    assert "titles and start times only" in prompt
    assert "duration_minutes when the caller mentions one" in prompt


def test_system_prompt_uses_injected_pkt_time_for_relative_reminder_times():
    prompt = " ".join(SYSTEM_PROMPT.split())
    # The current PKT time is injected on every turn, so relative times must not cost a tool round.
    assert "ALWAYS call get_current_time first" not in prompt
    assert "CURRENT DATE AND TIME section at the end of these instructions" in prompt
    assert "do not call get_current_time first" in prompt
    assert "The current date and time in Pakistan is already given at the end of these instructions" in prompt
    for phrase in ('"in 5 minutes"', '"in an hour"', '"tonight at 10"', '"tomorrow at 8"', '"snooze it 10 minutes"'):
        assert phrase in prompt
    assert "ISO 8601 timestamp in Pakistan time" in prompt
    assert '"Tonight at 10" means 10 PM PKT today, or tomorrow if it is already past 10 PM' in prompt
    assert "set a new reminder for now plus that delay with the same reminder message" in prompt
    assert "do NOT call set_reminder again" in prompt
    assert '"ok", "oki", "got it", "thanks", "cool" or "done"' in prompt
    assert "I'll call you at 9:30 PM." in prompt
    assert "I'll DM you at 9:30 PM." in prompt
    assert 'channel="dm"' in prompt


async def test_system_prompt_carries_current_pkt_time_on_every_turn():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very well, sir.")

    clock = {"now": datetime(2026, 12, 28, 9, 30, tzinfo=timezone.utc)}  # 2:30 PM PKT
    brain = make_brain(handler, clock=lambda: clock["now"])
    await brain.reply([], "remind me in 5 minutes to take my medicine")
    clock["now"] = datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc)  # 9:30 PM PKT
    await brain.reply([], "and one more in an hour")

    first_system = seen[0]["messages"][0]["content"]
    second_system = seen[1]["messages"][0]["content"]
    for system in (first_system, second_system):
        assert system.startswith(SYSTEM_PROMPT)
        assert "CURRENT DATE AND TIME" in system
        assert "never call get_current_time just to read the clock" in system
    # The clock is read fresh for every model call, never frozen at startup.
    assert "Current date and time in Pakistan is Monday, 28 December 2026, 2:30 PM PKT." in first_system
    assert "Current date and time in Pakistan is Monday, 28 December 2026, 9:30 PM PKT." in second_system


async def test_system_notes_in_call_history_are_merged_into_the_system_prompt():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("I called to remind you about your medicine, Owner.")

    brain = make_brain(handler)
    note = (
        "You placed this outbound call to remind Owner about: 'take your medicine'. "
        "You already opened the call by saying: 'Hey Owner, just a quick nudge.'"
    )
    history = [
        {"role": "system", "content": note},
        {"role": "assistant", "content": "Hey Owner, just a quick nudge."},
    ]
    reply = await brain.reply(history, "why did you call?")
    assert reply == "I called to remind you about your medicine, Owner."
    payload = seen[0]
    # The note is sent as part of the single leading system prompt, never as a mid-chat system turn.
    assert [message["role"] for message in payload["messages"]] == ["system", "assistant", "user"]
    system = payload["messages"][0]["content"]
    assert system.startswith(SYSTEM_PROMPT)
    assert note in system
    assert system.index(note) < system.index("\n\nCURRENT DATE AND TIME\n")
    assert payload["messages"][1] == {"role": "assistant", "content": "Hey Owner, just a quick nudge."}
    assert payload["messages"][2] == {"role": "user", "content": "why did you call?"}
    # The caller's history is left untouched by the brain.
    assert history[0] == {"role": "system", "content": note}


# --------------------------------------------------------------------------- reminder call opener
PKT = timezone(timedelta(hours=5))
REMINDER_NOW = datetime(2026, 12, 29, 16, 30, tzinfo=timezone.utc)  # 9:30 PM PKT, Tuesday
SUN = chr(0x2600) + chr(0xFE0F)


async def test_compose_reminder_opener_sends_message_and_pkt_time_to_groq():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return chat_response('  "Hey Owner, just a quick nudge to take your medicine."  ')

    brain = make_brain(handler)
    opener = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert opener == "Hey Owner, just a quick nudge to take your medicine."
    path, payload = seen[0]
    assert path == "/openai/v1/chat/completions"
    assert payload["model"] == "openai/gpt-oss-20b"
    # gpt-oss gets browser_search, but the tiny opener call never offers function tools or tool_choice.
    assert payload["tools"] == [{"type": "browser_search"}] and "tool_choice" not in payload
    assert payload["citation_options"] == "disabled"
    assert payload["temperature"] == 0.95
    assert payload["max_tokens"] == 90
    roles = [message["role"] for message in payload["messages"]]
    assert roles == ["system", "user"]
    assert payload["messages"][0]["content"] == REMINDER_CALL_INSTRUCTION
    user = payload["messages"][1]["content"]
    assert 'The reminder message is: "take your medicine"' in user
    assert "The current date and time in Pakistan is Tuesday, 29 December 2026, 9:30 PM PKT." in user


def test_reminder_call_instruction_matches_the_brief():
    assert REMINDER_CALL_INSTRUCTION == (
        "You are calling the user to remind him about something he asked you to nudge him on. Always address him as "
        "'sir', never by name. Open the call casually and naturally like a real assistant or friend in 1 short "
        "spoken sentence that includes 'sir', for example 'Just a quick nudge, sir: take your medicine' (no robotic "
        "'Reminder:' prefix, vary your wording naturally each time, and no markdown or symbols)."
    )
    assert "Owner" not in REMINDER_CALL_INSTRUCTION
    assert "'sir'" in REMINDER_CALL_INSTRUCTION and "Just a quick nudge, sir" in REMINDER_CALL_INSTRUCTION


async def test_compose_reminder_opener_cleans_markup_and_defaults_to_now():
    def handler(request: httpx.Request) -> httpx.Response:
        return chat_response("**Hey Owner!** Time to [take a break](https://example.com/x) " + SUN)

    brain = make_brain(handler)
    opener = await brain.compose_reminder_opener("take a break today")
    assert opener == "Hey Owner! Time to take a break"
    assert "**" not in opener and "http" not in opener and SUN not in opener


async def test_compose_reminder_opener_uses_casual_fallback_on_failure_or_empty_reply():
    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    brain = make_brain(unauthorized)
    fallback = await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW)
    assert fallback == reminder_fallback_opener("take your medicine")
    assert fallback == "Just a quick nudge, sir: take your medicine."
    assert "Reminder:" not in fallback and "Owner" not in fallback

    for content in ("   ", '{"opener": "hi"}', '{"opener": "hi"} trailing'):
        brain = make_brain(lambda request, content=content: chat_response(content))
        assert await brain.compose_reminder_opener("take your medicine", now=REMINDER_NOW) == fallback

    assert reminder_fallback_opener("  ") == "Just a quick nudge, sir, as you asked."


async def test_compose_reminder_opener_keeps_the_line_short():
    long_line = "Hey Owner, this is a very long opener. " * 12

    def handler(request: httpx.Request) -> httpx.Response:
        return chat_response(long_line)

    brain = make_brain(handler)
    opener = await brain.compose_reminder_opener("something", now=REMINDER_NOW)
    assert 0 < len(opener) <= MAX_REMINDER_OPENER_CHARS
    assert MAX_REMINDER_OPENER_CHARS == 240


def test_system_prompt_has_caller_name_and_memory_update_rules():
    prompt = " ".join(SYSTEM_PROMPT.split())
    # OWNER_NAME is optional; the default persona is generic and speech always uses "sir".
    assert "The caller's name is Owner." in prompt
    assert "Speech recognition may garble it" in prompt
    assert "spell it letter by letter, one letter at a time" in prompt
    assert "Never spell it letter by letter otherwise" in prompt
    assert 'Always address the caller as "sir", never by his name' in prompt
    assert 'Always address the caller as "sir". Never say Owner or any other version of his name out loud' in prompt
    assert "stick to \"sir\"" in prompt
    assert "never as a way of addressing him" in prompt
    assert 'for example "Noted, sir; I shall remember that."' in prompt
    # A custom OWNER_NAME is rendered in both name lines.
    custom = " ".join(system_prompt_for("Ada Lovelace").split())
    assert "The caller's name is Ada Lovelace." in custom
    assert "Never say Ada Lovelace or any other version of his name out loud" in custom
    # Correcting a remembered fact: forget the old value, remember the new one, then confirm briefly.
    assert (
        "ALWAYS call forget_fact on the old value and remember_fact with the new value before you reply"
        in prompt
    )
    assert "confirm briefly in one short sentence" in prompt


# --------------------------------------------------------------------------- email tools and call opener
def test_system_prompt_has_email_rules_and_send_confirmation():
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "12. check_emails" in prompt and "13. send_email" in prompt
    # Checking mail: examples and the single-mailbox hint, with a plain answer when unconfigured.
    assert '"any important emails?"' in prompt and '"did anyone email me?"' in prompt
    assert "Pass mailbox_name only when the caller names a specific mailbox" in prompt
    assert "never read out raw tool output, email addresses or long subjects" in prompt
    assert "If the tool says email is not set up or that some new emails have not been checked yet, say so plainly." in prompt
    # Mailbox names and addresses come from CONFIGURED MAILBOXES, so the model resolves "my Gmail" itself.
    assert 'map phrases like "my Gmail" or "my Support mail" straight to the matching mailbox name' in prompt
    assert "without asking the caller for their address" in prompt
    assert "The configured mailboxes and their addresses are listed under CONFIGURED MAILBOXES" in prompt
    assert "use those names and addresses instead of asking the caller for them" in prompt
    # Sending mail: never on the first asking turn; verbal confirmation of every detail first.
    assert "CONFIRM FIRST" in prompt
    assert "NEVER call send_email on the first turn the caller asks to send an email" in prompt
    assert "On that turn, without calling any tool, read back to the caller the sender mailbox" in prompt
    assert "the recipient's email address, the subject and the body or a one-sentence summary of the message" in prompt
    assert "ask the caller to confirm, and end your turn" in prompt
    assert 'Call send_email only after the caller gives an explicit "yes" or clear confirmation on the next turn.' in prompt
    assert "If they correct any detail, read the corrected details back and ask for confirmation again" in prompt
    assert "a correction is never permission to send" in prompt
    assert "If the caller does not clearly confirm, do not send." in prompt
    assert "same mailbox and pass that email's Message-ID as in_reply_to" in prompt
    assert "both are given in the call context" in prompt
    assert 'for example "Sent, sir."' in prompt
    assert "if it fails, say plainly that it could not be sent" in prompt.lower()


def test_email_call_instruction_matches_the_brief():
    assert EMAIL_CALL_INSTRUCTION == (
        "You are calling the user because an important email just arrived in one of his mailboxes. Always address "
        "him as 'sir', never by name. Open the call casually and naturally like a real assistant or friend in 1 "
        "short spoken sentence that includes 'sir' and mentions the mailbox, who sent the email and the gist of "
        "what they want, for example 'Quick heads-up, sir: Ali emailed your Work inbox about dinner tonight' "
        "(no robotic prefix, vary your wording naturally each time, and no markdown, symbols or email addresses)."
    )
    assert "Owner" not in EMAIL_CALL_INSTRUCTION
    assert "Quick heads-up, sir" in EMAIL_CALL_INSTRUCTION


async def test_compose_email_opener_sends_details_and_pkt_time_to_groq():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return chat_response('  "Hey Owner, Ali just emailed your Work inbox about dinner tonight."  ')

    brain = make_brain(handler)
    opener = await brain.compose_email_opener(
        "Ali asked if you are free for dinner tonight.",
        mailbox="Work", sender="Ali Khan <ali@example.com>", subject="Dinner tonight?", now=REMINDER_NOW,
    )
    assert opener == "Hey Owner, Ali just emailed your Work inbox about dinner tonight."
    path, payload = seen[0]
    assert path == "/openai/v1/chat/completions"
    assert payload["model"] == "openai/gpt-oss-20b"
    # gpt-oss gets browser_search, but the tiny opener call never offers function tools or tool_choice.
    assert payload["tools"] == [{"type": "browser_search"}] and "tool_choice" not in payload
    assert payload["citation_options"] == "disabled"
    assert payload["temperature"] == 0.95
    assert payload["max_tokens"] == 90
    roles = [message["role"] for message in payload["messages"]]
    assert roles == ["system", "user"]
    assert payload["messages"][0]["content"] == EMAIL_CALL_INSTRUCTION
    user = payload["messages"][1]["content"]
    assert 'Mailbox: "Work"' in user
    assert 'Sender: "Ali Khan <ali@example.com>"' in user
    assert 'Email subject: "Dinner tonight?"' in user
    assert 'Email summary: "Ali asked if you are free for dinner tonight."' in user
    assert "The current date and time in Pakistan is Tuesday, 29 December 2026, 9:30 PM PKT." in user


async def test_compose_email_opener_cleans_markup_and_defaults_blank_details():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("**Hey Owner!** Check your [Work inbox](https://mail.example.com/x) " + SUN)

    brain = make_brain(handler)
    opener = await brain.compose_email_opener("  Ali   asked about dinner.  ", mailbox=" Work\nMailbox ")
    assert opener == "Hey Owner! Check your Work inbox"
    assert "**" not in opener and "http" not in opener and SUN not in opener
    user = seen[0]["messages"][1]["content"]
    assert 'Mailbox: "Work Mailbox"' in user
    assert 'Sender: "someone"' in user  # missing details are never sent as blanks
    assert 'Email subject: ""' in user
    assert 'Email summary: "Ali asked about dinner."' in user


async def test_compose_email_opener_uses_casual_fallback_on_failure_or_empty_reply():
    summary = "Ali asked if you are free for dinner tonight."
    sender = "Ali Khan <ali@example.com>"
    fallback = email_fallback_opener("Work", sender, summary)
    assert fallback == "Quick heads-up, sir, from your Work mailbox: Ali asked if you are free for dinner tonight."
    assert fallback.startswith("Quick heads-up, sir") and len(fallback) <= MAX_EMAIL_OPENER_CHARS
    assert "Owner" not in fallback

    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    brain = make_brain(unauthorized)
    assert await brain.compose_email_opener(summary, mailbox="Work", sender=sender, now=REMINDER_NOW) == fallback

    for content in ("   ", '{"opener": "hi"}', '{"opener": "hi"} trailing'):
        brain = make_brain(lambda request, content=content: chat_response(content))
        assert await brain.compose_email_opener(summary, mailbox="Work", sender=sender, now=REMINDER_NOW) == fallback

    # No summary: a plain heads-up naming the mailbox, or a generic one when even that is missing.
    assert email_fallback_opener("Work", sender, "  ") == (
        "Quick heads-up, sir: you have an important email from Ali Khan <ali@example.com> in your Work mailbox."
    )
    assert email_fallback_opener("", "", "") == (
        "Quick heads-up, sir: you have an important email from someone in your inbox mailbox."
    )


async def test_compose_email_opener_keeps_the_line_short_and_retries_once_on_rate_limit(monkeypatch):
    long_line = "Hey Owner, an important email just arrived from Ali. " * 12

    def long_handler(request: httpx.Request) -> httpx.Response:
        return chat_response(long_line)

    brain = make_brain(long_handler)
    opener = await brain.compose_email_opener("something", mailbox="Work", sender="Ali", now=REMINDER_NOW)
    assert 0 < len(opener) <= MAX_EMAIL_OPENER_CHARS == 240

    calls = []
    sleeps: list[float] = []

    def rate_limited_handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return chat_response("Hey Owner, Ali emailed your inbox about dinner tonight.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(rate_limited_handler)
    opener = await brain.compose_email_opener("Ali asked about dinner.", mailbox="Work", now=REMINDER_NOW)
    assert opener == "Hey Owner, Ali emailed your inbox about dinner tonight."
    assert len(calls) == 2 and sleeps == [2.0]


async def test_brain_routes_email_tools_through_the_local_tool_runner(monkeypatch):
    from app import tools

    checked: list = []
    sent: list = []

    def fake_check(mailbox_name=None):
        checked.append(mailbox_name)
        return "No important unread emails in the Work mailbox in the last 24 hours, sir."

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."

    monkeypatch.setattr(tools, "check_emails", fake_check)
    monkeypatch.setattr(tools, "send_email", fake_send)
    brain = make_brain(lambda request: httpx.Response(500))

    assert await brain.run_tool("check_emails", {"mailbox_name": "Work"}) == (
        "No important unread emails in the Work mailbox in the last 24 hours, sir."
    )
    assert await brain.run_tool("send_email", {
        "mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Re: Dinner tonight?",
        "body": "Yes, eight works.", "in_reply_to": "<abc123@example.com>",
    }) == "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."
    assert checked == ["Work"]
    assert sent == [("Work", "ali@example.com", "Re: Dinner tonight?", "Yes, eight works.", "<abc123@example.com>")]


async def test_reply_can_call_send_email_and_speaks_the_tool_result(monkeypatch):
    from app import tools

    sent: list = []

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."

    monkeypatch.setattr(tools, "send_email", fake_send)
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return chat_response(tool_calls=[tool_call("send_email", {
                "mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Re: Dinner tonight?",
                "body": "Yes, eight works.", "in_reply_to": "<abc123@example.com>",
            })])
        return chat_response("Sent, sir.")

    brain = make_brain(handler)
    note = (
        "You placed this outbound call because an important email just arrived in Owner's Work mailbox. "
        "It is from Ali Khan <ali@example.com>, subject 'Dinner tonight?', message ID <abc123@example.com>. "
        "Summary: Ali asked if you are free for dinner tonight. You already opened the call by saying: "
        "'Hey Owner, Ali emailed about dinner.'"
    )
    history = [
        {"role": "system", "content": note},
        {"role": "assistant", "content": "Hey Owner, Ali emailed about dinner."},
    ]
    reply = await brain.reply(history, "yes reply and tell him eight works")
    assert reply == "Sent, sir."
    assert sent == [("Work", "ali@example.com", "Re: Dinner tonight?", "Yes, eight works.", "<abc123@example.com>")]
    assert len(requests) == 2
    # The email context note travels in the system prompt so the model can reuse the message id.
    assert note in requests[0]["messages"][0]["content"]
    tool_messages = [m for m in requests[1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["content"] == "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."


# --------------------------------------------------------------------------- configured mailboxes in the system prompt
async def test_system_prompt_lists_configured_mailboxes_without_passwords(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very well, sir.")

    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", json.dumps([
        {"name": "Gmail", "imap_host": "imap.gmail.com", "user": "owner@example.com", "pass": "gmail-app-password"},
        {"name": "Support", "imap_host": "imap.support.example", "user": "support@example.com", "pass": "support-app-password"},
        {"name": "Owner (Acme)", "imap_host": "imap.acme.example", "user": "owner@example.com", "pass": "acme-app-password"},
    ]))
    brain = make_brain(handler)
    await brain.reply([{"role": "system", "content": "CALL NOTE"}], "check my gmail")

    system = seen[0]["messages"][0]["content"]
    assert system.startswith(SYSTEM_PROMPT)
    # The prompt text itself mentions these section names, so anchor on the real section headers
    # (prompt parts are joined with a blank line).
    block = system.index("\n\nCONFIGURED MAILBOXES\n")
    # The mailbox list comes after any call note and before the current date and time.
    assert system.index("\n\nCALL NOTE") < block < system.index("\n\nCURRENT DATE AND TIME\n")
    for line in (
        "- Gmail: owner@example.com",
        "- Support: support@example.com",
        "- Owner (Acme): owner@example.com",
    ):
        assert line in system[block:]
    assert "never ask the caller to spell out their own address" in system[block:]
    # Passwords and server details never reach the model.
    for secret in ("gmail-app-password", "support-app-password", "acme-app-password", "app-password", "imap.gmail.com"):
        assert secret not in system
    assert "app-password" not in json.dumps(seen[0])


async def test_system_prompt_says_when_no_mailboxes_are_configured(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very well, sir.")

    monkeypatch.delenv("EMAIL_ACCOUNTS_JSON", raising=False)
    brain = make_brain(handler)
    await brain.reply([], "check my email")

    system = seen[0]["messages"][0]["content"]
    assert (
        "\n\nCONFIGURED MAILBOXES\n"
        "No email mailboxes are configured yet, so email is not set up. "
        "If the caller asks about email, say so plainly.\n\n"
    ) in system


# --------------------------------------------------------------------------- 413 token limit + history trim
async def test_groq_413_request_too_large_walks_fallbacks_and_uses_gemini(monkeypatch, caplog):
    groq_payloads: list[dict] = []
    gemini_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_requests.append(request)
            return chat_response("Gemini here, sir.")
        groq_payloads.append(json.loads(request.content))
        return httpx.Response(
            413,
            json={
                "error": {
                    "message": "Request too large for model qwen/qwen3.8-27b on tokens per minute (TPM): "
                    "Limit 7000, Used 7000, Requested 7900.",
                    "type": "tokens",
                    "code": "rate_limit_exceeded",
                }
            },
        )

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL + "/",
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "hello")

    assert reply == "Gemini here, sir."
    # A 413 token limit must not abort the turn: primary, both fallbacks, then Gemini.
    assert [payload["model"] for payload in groq_payloads] == [
        "openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b",
    ]
    assert sleeps == []
    assert len(gemini_requests) == 1
    assert json.loads(gemini_requests[0].content)["model"] == "gemini-3.5-flash-lite"
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Groq token limit (413) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b" in message
        for message in messages
    )
    assert any(
        "Groq token limit (413) on all 3 models (openai/gpt-oss-20b, openai/gpt-oss-120b, "
        "qwen/qwen3.8-27b) while handling the conversation; falling back to Gemini" in message
        for message in messages
    )


async def test_groq_413_moves_to_next_fallback_model_and_succeeds(monkeypatch, caplog):
    models_tried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        models_tried.append(model)
        if model == "openai/gpt-oss-20b":
            return httpx.Response(413, json={"error": {"message": "Request too large for model openai/gpt-oss-20b"}})
        return chat_response("Back on the fallback model, sir.")

    brain = make_brain(handler, fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "hello")

    assert reply == "Back on the fallback model, sir."
    assert models_tried == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    assert any(
        "Groq token limit (413) on openai/gpt-oss-20b; falling back to openai/gpt-oss-120b" in record.getMessage()
        for record in caplog.records
    )


async def test_reply_trims_long_history_to_the_most_recent_turns():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very well, sir.")

    history = []
    for index in range(8):
        history.append({"role": "user", "content": f"user message {index}"})
        history.append({"role": "assistant", "content": f"reply {index}"})
    history[10] = {"role": "assistant", "content": "x" * 900}  # reply 5: overlong, inside the last 8
    brain = make_brain(handler)
    await brain.reply(history, "and now?")

    payload_messages = seen[0]["messages"]
    assert payload_messages[0]["role"] == "system"
    sent_history = payload_messages[1:-1]
    # Only the most recent 8 history entries are sent, starting on a user message.
    assert len(sent_history) <= 8
    assert sent_history[0]["role"] == "user"
    assert sent_history[0]["content"] == "user message 4"
    assert sent_history[-1] == {"role": "assistant", "content": "reply 7"}
    assert payload_messages[-1] == {"role": "user", "content": "and now?"}
    # The overlong history message was capped, and the caller's list was not mutated.
    capped = next(message for message in sent_history if message["role"] == "assistant" and message["content"].startswith("xxx"))
    assert len(capped["content"]) == 501 and capped["content"].endswith("…")
    assert history[10]["content"] == "x" * 900


async def test_reply_keeps_short_history_untouched():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very well, sir.")

    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Good evening, sir."},
    ]
    brain = make_brain(handler)
    await brain.reply(history, "how are you?")
    assert seen[0]["messages"][1:] == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Good evening, sir."},
        {"role": "user", "content": "how are you?"},
    ]


# --------------------------------------------------------------------------- tool router + memory gating
def test_every_tool_schema_belongs_to_exactly_one_router_group():
    import app.brain as brain_module

    grouped = [name for names in brain_module.TOOL_GROUPS.values() for name in names]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) == {schema["function"]["name"] for schema in brain_module.ALL_TOOL_SCHEMAS}
    # Every group has keywords, and selecting "remind me ..." yields exactly the reminder tools.
    assert set(brain_module.TOOL_GROUP_KEYWORDS) == set(brain_module.TOOL_GROUPS)
    assert [
        schema["function"]["name"]
        for schema in brain_module.select_tool_schemas("remind me in 5 minutes to take my medicine")
    ] == ["set_reminder", "list_reminders", "cancel_reminder"]


def test_tool_router_gives_short_acks_no_groups_even_mid_reminder():
    import app.brain as brain_module

    assistant_asked = [{"role": "assistant", "content": "Shall I set a reminder for 9 PM?"}]
    for text in ("oki", "ok", "okay thanks", "got it", "thank you", "cool", "done", "yes", "no"):
        assert brain_module.select_tool_groups(text) == []
        # An ack never pulls reminders back in, even right after JARVIS mentioned a reminder.
        assert brain_module.select_tool_groups(text, assistant_asked) == []
        assert brain_module.select_tool_schemas(text, assistant_asked) == []


def test_tool_router_gives_casual_chat_no_groups():
    import app.brain as brain_module

    for text in ("hello", "how are you?", "tell me a joke", "and now?", "good evening", ""):
        assert brain_module.select_tool_groups(text) == []
        assert brain_module.select_tool_schemas(text) == []


def test_tool_router_matches_each_group_by_keyword():
    import app.brain as brain_module

    examples = {
        "weather": "what's the weather like in Islamabad?",
        "pc": "open chrome on my laptop",
        "music": "play a song on spotify",
        "time": "what time is it?",
        "search": "who won the match?",
        "memory": "remember that my dog is called Max",
        "calendar": "what's on my calendar today?",
        "reminders": "remind me in 5 minutes to take my medicine",
        "email": "check my gmail",
    }
    for group, text in examples.items():
        assert group in brain_module.select_tool_groups(text)
        wanted = set(brain_module.TOOL_GROUPS[group])
        picked = {schema["function"]["name"] for schema in brain_module.select_tool_schemas(text)}
        assert wanted <= picked


def test_tool_router_keeps_reminders_attached_after_a_reminder_message():
    import app.brain as brain_module

    history = [
        {"role": "user", "content": "remind me to call Ali"},
        {"role": "assistant", "content": "What time should I set the reminder for?"},
    ]
    assert brain_module.select_tool_groups("at nine", history) == ["reminders"]
    assert brain_module.select_tool_groups("nine thirty", history) == ["reminders"]
    # A message that also matches another group gets both.
    groups = brain_module.select_tool_groups("at nine, check my gmail too", history)
    assert "reminders" in groups and "email" in groups
    # A reminder call note also keeps reminders attached on an outbound reminder call.
    note = "You placed this outbound call to remind Owner about: 'take your medicine'."
    assert brain_module.select_tool_groups("why did you call?", [], [note]) == ["reminders"]
    # Without a reminder in the previous message the group is not attached.
    assert brain_module.select_tool_groups(
        "at nine", [{"role": "assistant", "content": "Sure, anything else?"}]
    ) == []


async def test_reply_sends_no_function_tools_for_short_ack():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("Very good, sir.")

    brain = make_brain(handler)
    history = [
        {"role": "user", "content": "remind me in 5 minutes to take my medicine"},
        {"role": "assistant", "content": "Shall I set a reminder for that?"},
    ]
    reply = await brain.reply(history, "oki")
    assert reply == "Very good, sir."
    payload = seen[0]
    # Zero function tools and no tool_choice; only Groq's server-side browser_search remains.
    assert [tool for tool in payload["tools"] if tool.get("type") == "function"] == []
    assert payload["tools"] == [{"type": "browser_search"}]
    assert "tool_choice" not in payload


async def test_reply_sends_only_reminder_tools_for_remind_me():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("I'll remind you, sir.")

    brain = make_brain(handler)
    await brain.reply([], "remind me in 5 minutes to take my medicine")
    payload = seen[0]
    assert [tool["function"]["name"] for tool in payload["tools"] if "function" in tool] == [
        "set_reminder", "list_reminders", "cancel_reminder",
    ]
    assert payload["tool_choice"] == "auto"
    assert payload["tools"][-1] == {"type": "browser_search"}


async def test_reply_sends_no_tools_key_to_qwen_when_no_function_tools_route(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if payload["model"] == "openai/gpt-oss-20b":
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
        return chat_response("Very good, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        raise AssertionError("a fallback was available; nothing should sleep")

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=["qwen/qwen3.8-27b"])
    assert await brain.reply([], "oki") == "Very good, sir."
    primary, fallback = seen
    assert "tool_choice" not in primary and "tool_choice" not in fallback
    # gpt-oss still gets its server-side browser_search; qwen gets no tools key at all.
    assert primary["tools"] == [{"type": "browser_search"}]
    assert "tools" not in fallback and "citation_options" not in fallback


async def test_memory_context_is_skipped_when_not_relevant():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return chat_response("At your service, sir.")

    brain = make_brain(handler)
    context = "THINGS YOU REMEMBER ABOUT THE CALLER FROM PREVIOUS CALLS\n- The caller prefers tea over coffee."
    await brain.reply([], "hello", memory_context=context)
    assert "THINGS YOU REMEMBER" not in seen[0]["messages"][0]["content"]
    # A shared meaningful word ("tea") makes the stored facts relevant.
    await brain.reply([], "do you think I would like tea?", memory_context=context)
    assert context in seen[1]["messages"][0]["content"]
    # Asking about memory always injects them.
    await brain.reply([], "what do you remember?", memory_context=context)
    assert context in seen[2]["messages"][0]["content"]
    # An unrelated question stays lean.
    await brain.reply([], "what's the weather like?", memory_context=context)
    assert "THINGS YOU REMEMBER" not in seen[3]["messages"][0]["content"]


def test_tool_router_keeps_email_attached_for_bare_send_confirmations():
    import app.brain as brain_module

    pending = [
        {"role": "user", "content": "reply to Ali"},
        {"role": "assistant", "content": "Shall I send the email to Ali? Please confirm the recipient and subject."},
    ]
    for text in ("yes", "go ahead", "sure", "do it", "yes please", "ok", "oki", "yes go ahead"):
        assert brain_module.select_tool_groups(text, pending) == ["email"]
        assert [
            schema["function"]["name"] for schema in brain_module.select_tool_schemas(text, pending)
        ] == ["check_emails", "send_email"]
    # "should I" / "read back" / "confirm" phrasings also count as a pending email confirmation.
    for assistant in (
        "Let me read back the email: to Ali, subject Dinner tonight. Send it?",
        "Should I send this email?",
        "Confirm send for the email to ali@example.com?",
    ):
        history = [{"role": "assistant", "content": assistant}]
        assert brain_module.select_tool_groups("yes", history) == ["email"]
    # Neutral or negative acks still route nothing, and without a pending email "ok"/"yes" get no tools.
    for text in ("no", "thanks", "cool", "got it", "done"):
        assert brain_module.select_tool_groups(text, pending) == []
    assert brain_module.select_tool_groups("ok", []) == []
    assert brain_module.select_tool_groups("yes", []) == []
    # A message that mentions an email without a send/confirm cue is not a pending confirmation.
    assert brain_module.select_tool_groups(
        "yes", [{"role": "assistant", "content": "Ali's email arrived this morning."}]
    ) == []
    # Reminder ack exclusions are unchanged: bare "ok"/"oki" after a reminder prompt sends no tools.
    reminder = [{"role": "assistant", "content": "Shall I set a reminder for 9 PM?"}]
    assert brain_module.select_tool_groups("ok", reminder) == []
    assert brain_module.select_tool_groups("oki", reminder) == []
    # A pending email confirmation does not drag in reminder tools or any other group.
    assert brain_module.select_tool_groups("yes", pending) == ["email"]


async def test_reply_runs_send_email_when_a_bare_yes_confirms_a_pending_send(monkeypatch):
    from app import tools

    sent: list = []

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."

    monkeypatch.setattr(tools, "send_email", fake_send)
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return chat_response(tool_calls=[tool_call("send_email", {
                "mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Re: Dinner tonight?",
                "body": "Yes, eight works.", "in_reply_to": "<abc123@example.com>",
            })])
        return chat_response("Sent, sir.")

    brain = make_brain(handler)
    history = [
        {"role": "user", "content": "reply to Ali and tell him eight works"},
        {"role": "assistant", "content": "Shall I send the email to Ali now? Please confirm."},
    ]
    assert await brain.reply(history, "yes") == "Sent, sir."
    # Bare "yes" carries the email group over: only the email tools are offered, with tool_choice.
    assert [tool["function"]["name"] for tool in requests[0]["tools"] if "function" in tool] == [
        "check_emails", "send_email",
    ]
    assert requests[0]["tool_choice"] == "auto"
    assert sent == [("Work", "ali@example.com", "Re: Dinner tonight?", "Yes, eight works.", "<abc123@example.com>")]
    assert [message["role"] for message in requests[1]["messages"][-2:]] == ["assistant", "tool"]


def test_tool_router_matches_natural_call_reminder_phrasing():
    import app.brain as brain_module

    phrase = "Call me in a minute and say that today is off from scienta academy"
    # The spoken phrase selects the reminders group and nothing else.
    assert brain_module.select_tool_groups(phrase) == ["reminders"]
    assert [
        schema["function"]["name"] for schema in brain_module.select_tool_schemas(phrase)
    ] == ["set_reminder", "list_reminders", "cancel_reminder"]
    # Natural call-reminder and relative-time phrasings all attach the reminders group.
    for text in (
        "Call me in a minute and say that today is off from scienta academy",
        "ring me in 10 minutes",
        "phone me in 1 minute",
        "wake me in 2 hours",
        "call me in a few minutes",
        "call me in 1 minute",
        "call me in 5 mins",
        "call me in 2 hrs",
        "call me in 30 sec",
        "call me in 1 hour",
        "call me in 10 seconds",
    ):
        assert "reminders" in brain_module.select_tool_groups(text), text
    # Bare acks still send zero tools.
    for text in ("ok", "oki", "thanks"):
        assert brain_module.select_tool_groups(text) == []
        assert brain_module.select_tool_schemas(text) == []


# --------------------------------------------------------------------------- hallucinated tool calls
HALLUCINATED_TOOL_ERROR = {
    "error": {
        "message": "Tool call validation failed: attempted to call tool 'repo_browser.run_code' "
        "which was not in request.tools",
        "type": "invalid_request_error",
        "code": "tool_use_failed",
    }
}


async def test_groq_hallucinated_tool_call_falls_back_to_next_model(caplog):
    models_tried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        models_tried.append(model)
        if model == "openai/gpt-oss-120b":
            return httpx.Response(400, json=HALLUCINATED_TOOL_ERROR)
        return chat_response("All good on the fallback, sir.")

    brain = make_brain(
        handler, chat_model="openai/gpt-oss-120b", fallback_models=["qwen/qwen3.8-27b"]
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "what's the latest news?")

    assert reply == "All good on the fallback, sir."
    # gpt-oss-120b invented a repo_browser.run_code call; the wrapper moved straight to the next model.
    assert models_tried == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Groq rejected a hallucinated tool call on openai/gpt-oss-120b; falling back to qwen/qwen3.8-27b"
        in message
        for message in messages
    )


async def test_groq_hallucinated_tool_call_uses_gemini_when_every_groq_model_fails(caplog):
    groq_payloads: list[dict] = []
    gemini_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEMINI_TEST_URL):
            gemini_requests.append(request)
            return chat_response("Gemini recovered, sir.")
        groq_payloads.append(json.loads(request.content))
        return httpx.Response(400, json=HALLUCINATED_TOOL_ERROR)

    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL + "/",
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "open youtube on my laptop")

    assert reply == "Gemini recovered, sir."
    assert [payload["model"] for payload in groq_payloads] == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    assert len(gemini_requests) == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Groq rejected a hallucinated tool call on all 2 models (openai/gpt-oss-20b, openai/gpt-oss-120b) "
        "while handling the conversation; falling back to Gemini" in message
        for message in messages
    )


async def test_groq_hallucinated_tool_call_retries_once_without_failing_the_turn(monkeypatch, caplog):
    attempts: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content)["model"])
        if len(attempts) == 1:
            return httpx.Response(400, json=HALLUCINATED_TOOL_ERROR)
        return chat_response("Safe on the retry, sir.")

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(handler, fallback_models=[])
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "what's the latest news?")

    assert reply == "Safe on the retry, sir."
    assert attempts == ["openai/gpt-oss-20b", "openai/gpt-oss-20b"]
    assert sleeps == [0.8]
    assert any(
        "Groq rejected a hallucinated tool call on openai/gpt-oss-20b while handling the conversation; retrying once"
        in record.getMessage()
        for record in caplog.records
    )


def test_invalid_tool_call_error_detection_is_limited_to_http_400_tool_messages():
    from app.brain import _is_invalid_tool_call_error

    assert _is_invalid_tool_call_error(
        400, "Tool call validation failed: attempted to call tool 'repo_browser.run_code' which was not in request.tools"
    )
    assert _is_invalid_tool_call_error(400, "tool_use_failed")
    assert not _is_invalid_tool_call_error(400, "Invalid API Key")
    assert not _is_invalid_tool_call_error(401, "attempted to call tool 'repo_browser.run_code' which was not in request.tools")
    assert not _is_invalid_tool_call_error(500, "tool call validation failed")


async def test_reply_does_not_run_a_succeeded_tool_twice_when_a_model_repeats_it(monkeypatch):
    from app import tools

    sent: list = []
    send_arguments = {
        "mailbox_name": "Work", "to_address": "ali@example.com", "subject": "Re: Dinner tonight?",
        "body": "Yes, eight works.", "in_reply_to": "<abc123@example.com>",
    }

    def fake_send(mailbox_name, to_address, subject, body, in_reply_to=None):
        sent.append((mailbox_name, to_address, subject, body, in_reply_to))
        return "Sent the reply to ali@example.com from the Work mailbox: Re: Dinner tonight?."

    monkeypatch.setattr(tools, "send_email", fake_send)
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return chat_response(tool_calls=[tool_call("send_email", send_arguments, "call_1")])
        if len(requests) == 2:
            # The model repeats the identical call that already succeeded in this turn.
            return chat_response(tool_calls=[tool_call("send_email", send_arguments, "call_2")])
        return chat_response("Sent once, sir.")

    brain = make_brain(handler)
    reply = await brain.reply([], "reply to Ali and tell him eight works")

    assert reply == "Sent once, sir."
    assert len(sent) == 1
    # The duplicate call received the earlier result as its tool message instead of running again.
    tool_messages = [message for message in requests[2]["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == ["call_1", "call_2"]
    assert all("Sent the reply" in message["content"] for message in tool_messages)


# --------------------------------------------------------------------------- Gemini tool history
def test_gemini_plain_tool_history_folds_tool_calls_and_results_without_mutating_input():
    from app.brain import _gemini_plain_tool_history

    messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "who won the match?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                tool_call("web_search", {"query": "pakistan cricket score"}, "call_1"),
                tool_call("get_weather", {"location": "Lahore"}, "call_2"),
            ],
        },
        {"role": "tool", "tool_call_id": "call_2", "name": "get_weather", "content": '{"ok": true, "temperature_c": 24}'},
        {"role": "tool", "tool_call_id": "call_1", "name": "web_search", "content": "Pakistan won by five wickets."},
    ]
    folded = _gemini_plain_tool_history(messages)

    assert [message["role"] for message in folded] == ["system", "user", "assistant"]
    assert folded[0] == {"role": "system", "content": "SYSTEM"}
    assert folded[1] == {"role": "user", "content": "who won the match?"}
    text = folded[2]["content"]
    assert "tool_calls" not in folded[2] and "tool_call_id" not in folded[2]
    # Each tool call is matched to its result by id, even when results arrive out of order.
    assert "I called the web_search tool with" in text and "pakistan cricket score" in text
    assert "It returned: Pakistan won by five wickets." in text
    assert "I called the get_weather tool with" in text
    assert 'It returned: {"ok": true, "temperature_c": 24}' in text
    # The caller's messages are untouched, so normal Groq payloads stay exactly as they were.
    assert "tool_calls" in messages[2] and messages[3]["role"] == "tool" and messages[4]["role"] == "tool"


async def test_gemini_fallback_mid_turn_after_groq_tool_call_folds_tool_history(monkeypatch, caplog):
    from app import tools

    monkeypatch.setattr(tools, "web_search", lambda query: "Pakistan won by five wickets.")
    groq_calls: list[dict] = []
    gemini_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GEMINI_TEST_URL):
            payload = json.loads(request.content)
            gemini_payloads.append(payload)
            # Mimic Gemini's OpenAI-compatible endpoint: replayed tool_calls or tool messages
            # without a Gemini thought_signature are rejected with HTTP 400.
            for message in payload["messages"]:
                if (message.get("role") == "assistant" and message.get("tool_calls")) or message.get("role") == "tool":
                    return httpx.Response(400, json={"error": {
                        "message": "Function call is missing a thought_signature in functionCall parts.",
                        "type": "invalid_request_error",
                    }})
            return chat_response("Pakistan won by five wickets, sir.")
        payload = json.loads(request.content)
        groq_calls.append(payload)
        if payload["model"] == "openai/gpt-oss-20b" and len(groq_calls) == 1:
            return chat_response(tool_calls=[tool_call("web_search", {"query": "pakistan cricket score"})])
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

    import app.brain as brain_module

    async def fake_sleep(seconds: float) -> None:
        raise AssertionError("Gemini was configured; nothing should sleep")

    monkeypatch.setattr(brain_module.asyncio, "sleep", fake_sleep)
    brain = make_brain(
        handler,
        fallback_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        gemini_api_key="gemini-test-key",
        gemini_base_url=GEMINI_TEST_URL + "/",
    )
    with caplog.at_level(logging.WARNING, logger="jarvis.brain"):
        reply = await brain.reply([], "who won the cricket match?")

    assert reply == "Pakistan won by five wickets, sir."
    # Groq executed web_search on the first round; every Groq model was rate-limited on the
    # follow-up round, so that follow-up was handed to Gemini.
    assert [payload["model"] for payload in groq_calls] == [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b",
    ]
    assert len(gemini_payloads) == 1
    gemini = gemini_payloads[0]
    # Gemini never receives raw tool_calls / tool_call_id fields (so no thought_signature 400).
    assert all("tool_calls" not in message for message in gemini["messages"])
    assert all(message.get("role") != "tool" for message in gemini["messages"])
    assert all("tool_call_id" not in message for message in gemini["messages"])
    # The tool call and its result are folded into one concise assistant text block.
    folded = gemini["messages"][-1]
    assert folded["role"] == "assistant" and "tool_calls" not in folded
    assert "I called the web_search tool with" in folded["content"]
    assert "pakistan cricket score" in folded["content"]
    assert "It returned: Pakistan won by five wickets." in folded["content"]
    assert gemini["messages"][-2] == {"role": "user", "content": "who won the cricket match?"}
    # The Groq follow-up payload still had the real tool protocol untouched.
    groq_followup = groq_calls[1]
    assert any("tool_calls" in message for message in groq_followup["messages"])
    assert any(message.get("role") == "tool" for message in groq_followup["messages"])
    assert any(
        "falling back to Gemini" in record.getMessage() for record in caplog.records
    )






