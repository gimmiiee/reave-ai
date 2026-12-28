from __future__ import annotations

import json
import shutil

import httpx
import pytest

from app.audio import BYTES_PER_SECOND, pcm_to_wav
from app.tts import (
    STARTUP_PHRASES,
    TTS_CONNECT_TIMEOUT_S,
    TTS_READ_TIMEOUT_S,
    FishTTS,
    PhraseCache,
    TTSError,
)
from conftest import silence_pcm, tone_pcm

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def wav_clip(seconds: float = 0.5) -> bytes:
    return pcm_to_wav(tone_pcm(seconds, freq=440))


def make_tts(handler, **kwargs) -> FishTTS:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return FishTTS(
        api_key="fish-key",
        voice_id="voice-123",
        model="s3-pro-free",
        audio_format=kwargs.pop("audio_format", "wav"),
        client=client,
        **kwargs,
    )


@needs_ffmpeg
async def test_synthesize_sends_expected_request_and_decodes():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["model"] = request.headers.get("model")
        seen["content_type"] = request.headers.get("content-type")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=wav_clip(0.5), headers={"content-type": "audio/wav"})

    tts = make_tts(handler)
    pcm = await tts.synthesize("  Hello   there,\n sir. ")
    assert seen["url"] == "https://api.fish.audio/v1/tts"
    assert seen["auth"] == "Bearer fish-key"
    assert seen["model"] == "s3-pro-free"
    assert seen["content_type"].startswith("application/json")
    assert seen["body"] == {"text": "Hello there, sir.", "reference_id": "voice-123", "format": "wav"}
    assert abs(len(pcm) - BYTES_PER_SECOND * 0.5) < 400


@needs_ffmpeg
async def test_synthesize_retries_with_mp3_when_wav_is_refused():
    formats = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        formats.append(body["format"])
        if body["format"] == "wav":
            return httpx.Response(400, json={"message": "format wav is not supported for this model"})
        return httpx.Response(200, content=wav_clip(0.4), headers={"content-type": "audio/mpeg"})

    tts = make_tts(handler)
    pcm = await tts.synthesize("One moment, sir.")
    assert formats == ["wav", "mp3"]
    assert len(pcm) > BYTES_PER_SECOND * 0.3


async def test_error_document_with_http_200_is_rejected():
    formats = []

    def handler(request: httpx.Request) -> httpx.Response:
        formats.append(json.loads(request.content)["format"])
        return httpx.Response(200, json={"error": "quota exceeded"}, headers={"content-type": "application/json"})

    tts = make_tts(handler, audio_format="mp3")
    with pytest.raises(TTSError):
        await tts.synthesize("Hello")
    assert formats == ["mp3"]  # no pointless fallback when mp3 itself was refused


async def test_http_error_includes_status_and_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "invalid api key"})

    tts = make_tts(handler, audio_format="mp3")
    with pytest.raises(TTSError) as info:
        await tts.synthesize("Hello")
    assert "401" in str(info.value)


async def test_small_or_empty_audio_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"tiny")

    tts = make_tts(handler)
    with pytest.raises(TTSError):
        await tts.synthesize("Hello")


async def test_network_error_becomes_tts_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    tts = make_tts(handler)
    with pytest.raises(TTSError) as info:
        await tts.synthesize("Hello")
    assert "unreachable" in str(info.value).lower()


async def test_tts_requests_override_shared_client_timeouts():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["timeout"] = request.extensions.get("timeout") or {}
        return httpx.Response(200, content=b"x" * 600, headers={"content-type": "audio/wav"})

    shared = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=10.0), transport=httpx.MockTransport(handler)
    )
    try:
        tts = FishTTS(api_key="fish-key", voice_id="voice-123", model="s3-pro-free", client=shared)
        assert await tts._fetch("Hello", "wav") == b"x" * 600
    finally:
        await shared.aclose()
    assert seen["timeout"]["read"] == TTS_READ_TIMEOUT_S == 12.0
    assert seen["timeout"]["connect"] == TTS_CONNECT_TIMEOUT_S == 5.0


async def test_owned_client_uses_short_default_timeouts():
    tts = FishTTS(api_key="fish-key", voice_id="voice-123", model="s3-pro-free")
    try:
        assert tts._client.timeout.read == TTS_READ_TIMEOUT_S == 12.0
        assert tts._client.timeout.connect == TTS_CONNECT_TIMEOUT_S == 5.0
    finally:
        await tts.aclose()


async def test_read_timeout_becomes_tts_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    tts = make_tts(handler, audio_format="mp3")
    with pytest.raises(TTSError) as info:
        await tts.synthesize("Hello")
    assert "timed out" in str(info.value).lower()
    assert "ReadTimeout" in str(info.value)


async def test_empty_text_is_rejected_without_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        calls.append(request)
        return httpx.Response(200, content=wav_clip())

    tts = make_tts(handler)
    with pytest.raises(TTSError):
        await tts.synthesize("   ")
    assert calls == []


class FakeTTS:
    def __init__(self, voice_id: str = "voice-123", fail: bool = False) -> None:
        self.voice_id = voice_id
        self.model = "s3-pro-free"
        self.fail = fail
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        if self.fail:
            raise TTSError("Fish Audio is unreachable.")
        return tone_pcm(0.3, amplitude=3000)


async def test_phrase_cache_synthesises_once_then_loads_from_disk(tmp_path):
    first_tts = FakeTTS()
    cache = PhraseCache(first_tts, tmp_path, {"ack": "Yes, sir.", "filler": "One moment, sir."})
    ready = await cache.warm()
    assert ready == ["ack", "filler"]
    assert first_tts.calls == ["Yes, sir.", "One moment, sir."]
    assert cache.get("ack") == tone_pcm(0.3, amplitude=3000)
    assert cache.get("missing") is None
    files = sorted(path.name for path in tmp_path.iterdir())
    assert len(files) == 2 and all(name.endswith(".pcm") for name in files)

    second_tts = FakeTTS()
    cache2 = PhraseCache(second_tts, tmp_path, {"ack": "Yes, sir.", "filler": "One moment, sir."})
    assert await cache2.warm() == ["ack", "filler"]
    assert second_tts.calls == []
    assert cache2.get("filler") == cache.get("filler")


async def test_startup_phrases_include_cached_greeting(tmp_path):
    tts = FakeTTS()
    cache = PhraseCache(tts, tmp_path, STARTUP_PHRASES)
    assert await cache.warm() == ["ack", "filler", "greeting"]
    assert tts.calls == ["JARVIS here, sir. How may I help?", "Yes, sir.", "One moment, sir."]
    assert cache.get("greeting") == tone_pcm(0.3, amplitude=3000)
    assert len(list(tmp_path.glob("*.pcm"))) == 3


async def test_phrase_cache_redoes_phrases_when_voice_changes(tmp_path):
    cache = PhraseCache(FakeTTS("voice-a"), tmp_path, {"ack": "Yes, sir."})
    await cache.warm()
    other = FakeTTS("voice-b")
    cache2 = PhraseCache(other, tmp_path, {"ack": "Yes, sir."})
    await cache2.warm()
    assert other.calls == ["Yes, sir."]
    assert len(list(tmp_path.glob("*.pcm"))) == 2


async def test_phrase_cache_tolerates_failures(tmp_path):
    cache = PhraseCache(FakeTTS(fail=True), tmp_path, {"ack": "Yes, sir.", "filler": "One moment, sir."})
    assert await cache.warm() == []
    assert cache.get("ack") is None


async def test_phrase_cache_survives_unwritable_directory(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    cache = PhraseCache(FakeTTS(), blocker, {"ack": "Yes, sir."})
    assert await cache.warm() == ["ack"]
    assert cache.get("ack") is not None


async def test_phrase_cache_ignores_truncated_files(tmp_path):
    tts = FakeTTS()
    cache = PhraseCache(tts, tmp_path, {"ack": "Yes, sir."})
    await cache.warm()
    for path in tmp_path.iterdir():
        path.write_bytes(silence_pcm(0.01))
    again = FakeTTS()
    cache2 = PhraseCache(again, tmp_path, {"ack": "Yes, sir."})
    await cache2.warm()
    assert again.calls == ["Yes, sir."]
