from __future__ import annotations

import array
import asyncio
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.audio import FRAME_BYTES, SAMPLE_RATE  # noqa: E402
from app.config import Settings  # noqa: E402

REQUIRED_ENV = {
    "SIP_DOMAIN": "sip.linphone.org",
    "SIP_USERNAME": "jarvis_test",
    "SIP_PASSWORD": "secret-pass",
    "USER_SIP_URI": "sip:owner@sip.linphone.org",
    "GROQ_API_KEY": "gsk_test",
    "FISH_API_KEY": "fish_test",
    "FISH_VOICE_ID": "88b183bfbdda44a09ad4474712b967f4",
    "FISH_MODEL": "s3-pro-free",
    "TRIGGER_SECRET": "trigger-secret",
}


def env(**overrides: object) -> dict:
    data = dict(REQUIRED_ENV)
    data.update({key: str(value) for key, value in overrides.items()})
    return data


def make_settings(**overrides: object) -> Settings:
    return Settings.from_env(env(**overrides))


def tone_pcm(seconds: float, freq: float = 300.0, amplitude: float = 8000.0, sample_rate: int = SAMPLE_RATE) -> bytes:
    count = max(1, int(seconds * sample_rate))
    samples = array.array("h", [int(amplitude * math.sin(2 * math.pi * freq * i / sample_rate)) for i in range(count)])
    return samples.tobytes()


def silence_pcm(seconds: float) -> bytes:
    return bytes(int(seconds * SAMPLE_RATE) * 2)


async def feed_audio(bridge, pcm: bytes, interval: float = 0.005) -> None:
    """Push PCM into the bridge as 20 ms frames, paced like an RTP stream (just faster)."""
    for offset in range(0, len(pcm), FRAME_BYTES):
        frame = pcm[offset:offset + FRAME_BYTES]
        if len(frame) < FRAME_BYTES:
            frame = frame + bytes(FRAME_BYTES - len(frame))
        bridge.push_rx(frame)
        await asyncio.sleep(interval)


async def wait_until(predicate, timeout: float = 5.0, interval: float = 0.01) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())
