"""Fish Audio text-to-speech plus the pre-rendered startup phrase cache."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

import httpx

from .audio import AudioError, BYTES_PER_SECOND, decode_to_pcm_async, pcm_seconds
from .config import ACK_TEXT, FILLER_TEXT, GREETING_TEXT

logger = logging.getLogger("jarvis.tts")

FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FALLBACK_FORMAT = "mp3"

# Fish Audio request limits: fail fast so a slow TTS call never stalls a live phone call.
TTS_READ_TIMEOUT_S = 12.0
TTS_CONNECT_TIMEOUT_S = 5.0

# Startup phrases rendered once and cached so routine lines play without a live Fish Audio request.
STARTUP_PHRASES: dict[str, str] = {
    "greeting": GREETING_TEXT,
    "ack": ACK_TEXT,
    "filler": FILLER_TEXT,
}


class TTSError(RuntimeError):
    """Raised when speech cannot be synthesised."""


def _short_error(body: bytes, limit: int = 180) -> str:
    """Pull a short human-readable message out of an error document."""
    text = body.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    message = ""
    if isinstance(data, dict):
        for key in ("message", "error", "detail"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                message = value.strip()
                break
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                message = value["message"].strip()
                break
    if not message:
        message = " ".join(text.split())
    message = " ".join(message.split())
    return (message[:limit] + "...") if len(message) > limit else message


class FishTTS:
    """Minimal async Fish Audio client that always returns 16 kHz mono s16le PCM."""

    def __init__(
        self,
        *,
        api_key: str,
        voice_id: str,
        model: str,
        audio_format: str = "wav",
        ffmpeg_bin: str = "ffmpeg",
        base_url: str = FISH_TTS_URL,
        client: httpx.AsyncClient | None = None,
        timeout: float = TTS_READ_TIMEOUT_S,
        connect_timeout: float = TTS_CONNECT_TIMEOUT_S,
    ) -> None:
        self.api_key = api_key
        self.voice_id = voice_id
        self.model = model
        self.audio_format = (audio_format or "wav").lower()
        self._ffmpeg_bin = ffmpeg_bin
        self._base_url = base_url
        self._own_client = client is None
        # Applied per request as well, so a shared client (e.g. Groq's 60 s client) cannot
        # stretch Fish Audio calls past these limits.
        self._timeout = httpx.Timeout(timeout, connect=connect_timeout)
        self._client = client or httpx.AsyncClient(timeout=self._timeout)

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def synthesize(self, text: str) -> bytes:
        """Synthesise `text` and return raw PCM (16 kHz, mono, s16le)."""
        text = " ".join(str(text).split())
        if not text:
            raise TTSError("There is no text to speak.")
        try:
            raw = await self._fetch(text, self.audio_format)
        except TTSError:
            if self.audio_format == FALLBACK_FORMAT:
                raise
            # Some voices only accept mp3; retry once in that case.
            logger.warning("Fish Audio refused format %r, retrying with %s", self.audio_format, FALLBACK_FORMAT)
            raw = await self._fetch(text, FALLBACK_FORMAT)
        try:
            pcm = await decode_to_pcm_async(raw, ffmpeg_bin=self._ffmpeg_bin)
        except AudioError as exc:
            raise TTSError(str(exc)) from None
        if pcm_seconds(pcm) < 0.1:
            raise TTSError("Fish Audio returned an empty clip.")
        return pcm

    async def _fetch(self, text: str, audio_format: str) -> bytes:
        payload = {"text": text, "reference_id": self.voice_id, "format": audio_format}
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "audio/*, application/json",
            "model": self.model,
        }
        try:
            response = await self._client.post(
                self._base_url, json=payload, headers=headers, timeout=self._timeout
            )
        except httpx.TimeoutException as exc:
            raise TTSError(f"Fish Audio timed out ({exc.__class__.__name__}).") from None
        except httpx.HTTPError as exc:
            raise TTSError(f"Fish Audio is unreachable ({exc.__class__.__name__}).") from None
        body = response.content
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code != 200:
            detail = _short_error(body)
            raise TTSError(f"Fish Audio returned HTTP {response.status_code}" + (f": {detail}" if detail else "."))
        if body[:1] in (b"{", b"<") or "json" in content_type or "html" in content_type:
            raise TTSError("Fish Audio returned an error document instead of audio: " + _short_error(body))
        if len(body) < 100:
            raise TTSError("Fish Audio returned an empty clip.")
        return body


class PhraseCache:
    """Short phrases rendered once at boot and kept in memory (and on disk) for instant reactions."""

    def __init__(self, tts: FishTTS, data_dir: Path, phrases: dict[str, str]) -> None:
        self._tts = tts
        self._dir = Path(data_dir)
        self._phrases = dict(phrases)
        self._clips: dict[str, bytes] = {}

    def _path(self, name: str, text: str) -> Path:
        key = hashlib.sha1(f"{self._tts.voice_id}|{self._tts.model}|{text}".encode("utf-8")).hexdigest()[:10]
        return self._dir / f"{name}-{key}.pcm"

    def get(self, name: str) -> bytes | None:
        """Return the cached PCM for a phrase, or None if it could not be prepared."""
        return self._clips.get(name)

    @property
    def ready(self) -> list[str]:
        return sorted(self._clips)

    async def warm(self) -> list[str]:
        """Load phrases from disk, synthesising any that are missing. Never raises."""
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Phrase cache directory %s is unavailable (%s); phrases stay in memory only.", self._dir, exc)
        for name, text in self._phrases.items():
            path = self._path(name, text)
            clip = self._load(path)
            if clip is None:
                try:
                    clip = await self._tts.synthesize(text)
                except TTSError as exc:
                    logger.warning("Could not pre-cache %r: %s", text, exc)
                    continue
                except Exception:
                    logger.exception("Unexpected error while pre-caching %r", text)
                    continue
                self._save(path, clip)
            self._clips[name] = clip
            logger.info("Phrase ready: %r (%.2f s)", text, pcm_seconds(clip))
        return self.ready

    @staticmethod
    def _load(path: Path) -> bytes | None:
        try:
            if path.stat().st_size < int(BYTES_PER_SECOND * 0.15):
                return None
            pcm = path.read_bytes()
        except OSError:
            return None
        if len(pcm) % 2:
            pcm = pcm[:-1]
        return pcm or None

    @staticmethod
    def _save(path: Path, pcm: bytes) -> None:
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(pcm)
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("Could not write phrase cache %s (%s).", path.name, exc)
