"""PCM audio plumbing shared by the SIP port and the conversation engine.

Everything inside the agent uses one format: 16 kHz, mono, signed 16-bit little-endian PCM,
moved in 20 ms frames (320 samples = 640 bytes). PJSIP's conference bridge resamples between
this format and whatever the phone call negotiated (PCMU, PCMA, G.722, Opus...).
"""

from __future__ import annotations

import array
import asyncio
import io
import math
import subprocess
import sys
import threading
import wave
from collections import deque

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
CHANNELS = 1
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320 samples per 20 ms frame
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH  # 640 bytes per 20 ms frame
BYTES_PER_SECOND = SAMPLE_RATE * SAMPLE_WIDTH  # 32000 bytes per second of audio
SILENCE_FRAME = bytes(FRAME_BYTES)
MAX_RX_BACKLOG_BYTES = BYTES_PER_SECOND * 30


class AudioError(RuntimeError):
    """Raised when audio cannot be converted or decoded."""


# --------------------------------------------------------------------------- levels
def pcm_rms(frame: bytes) -> float:
    """Root-mean-square amplitude of s16le samples (0..32768)."""
    if len(frame) < 2:
        return 0.0
    if len(frame) % 2:
        frame = frame[:-1]
    samples = array.array("h")
    samples.frombytes(bytes(frame))
    if sys.byteorder == "big":  # pragma: no cover - the agent runs on little-endian hosts
        samples.byteswap()
    total = 0
    for sample in samples:
        total += sample * sample
    return math.sqrt(total / len(samples))


def pcm_dbfs(frame: bytes) -> float:
    """Level of a frame in dBFS (digital silence is about -90 dB)."""
    rms = pcm_rms(frame)
    return 20.0 * math.log10(max(rms, 1.0) / 32768.0)


def pcm_seconds(pcm: bytes) -> float:
    return len(pcm) / BYTES_PER_SECOND


# --------------------------------------------------------------------------- buffers
class PlaybackBuffer:
    """Thread-safe FIFO of PCM to play into the call.

    The audio thread pulls fixed-size frames via :meth:`read`; the conversation engine appends
    whole clips via :meth:`write`. Underruns are padded with silence so the frame size is exact.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._chunks: deque[list] = deque()  # [pcm_bytes, offset]
        self._buffered = 0

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        if len(pcm) % 2:
            pcm = pcm[:-1]
        with self._lock:
            self._chunks.append([bytes(pcm), 0])
            self._buffered += len(pcm)

    def read(self, nbytes: int) -> bytes:
        out = bytearray()
        with self._lock:
            while len(out) < nbytes and self._chunks:
                chunk, offset = self._chunks[0]
                take = min(nbytes - len(out), len(chunk) - offset)
                out += chunk[offset:offset + take]
                offset += take
                if offset >= len(chunk):
                    self._chunks.popleft()
                else:
                    self._chunks[0][1] = offset
                self._buffered -= take
        if len(out) < nbytes:
            out += bytes(nbytes - len(out))
        return bytes(out)

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._buffered = 0

    @property
    def buffered(self) -> int:
        with self._lock:
            return self._buffered

    @property
    def idle(self) -> bool:
        return self.buffered == 0


class RxQueue:
    """Thread-safe FIFO of PCM received from the caller (bounded, oldest audio is dropped first)."""

    def __init__(self, max_bytes: int = MAX_RX_BACKLOG_BYTES) -> None:
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self._max_bytes = max_bytes

    def push(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            self._chunks.append(bytes(pcm))
            self._size += len(pcm)
            while self._size > self._max_bytes and self._chunks:
                dropped = self._chunks.popleft()
                self._size -= len(dropped)

    def drain(self) -> bytes:
        with self._lock:
            if not self._chunks:
                return b""
            data = b"".join(self._chunks)
            self._chunks.clear()
            self._size = 0
            return data

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._size = 0

    @property
    def size(self) -> int:
        with self._lock:
            return self._size


class AudioBridge:
    """One call's audio hand-off between the PJSIP audio port and the conversation engine.

    * The port calls :meth:`pull_tx` (what JARVIS says) and :meth:`push_rx` (what the caller says)
      from PJSIP's audio thread. Those two calls are kept tiny and lock-light on purpose.
    * The conversation engine calls :meth:`write_tx` and :meth:`read_rx`.
    """

    def __init__(self) -> None:
        self.playback = PlaybackBuffer()
        self.incoming = RxQueue()

    # --- audio thread side ---
    def pull_tx(self, nbytes: int) -> bytes:
        return self.playback.read(nbytes)

    def push_rx(self, frame: bytes) -> None:
        self.incoming.push(frame)

    # --- conversation engine side ---
    def write_tx(self, pcm: bytes) -> None:
        self.playback.write(pcm)

    def read_rx(self) -> bytes:
        return self.incoming.drain()

    def stop_playback(self) -> None:
        self.playback.clear()

    def flush_input(self) -> None:
        self.incoming.clear()

    def reset(self) -> None:
        self.playback.clear()
        self.incoming.clear()

    @property
    def tx_buffered(self) -> int:
        return self.playback.buffered


# --------------------------------------------------------------------------- conversion
def pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw s16le mono PCM in a WAV container (used for Groq Whisper uploads)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(CHANNELS)
        writer.setsampwidth(SAMPLE_WIDTH)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


def decode_to_pcm(data: bytes, *, ffmpeg_bin: str = "ffmpeg", timeout: float = 40.0) -> bytes:
    """Convert any audio Fish Audio returns (wav, mp3, ogg...) to raw s16le 16 kHz mono PCM."""
    if not data:
        raise AudioError("No audio data to convert.")
    command = [
        ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", "pipe:0", "-vn", "-sn", "-dn",
        "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE), "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1",
    ]
    try:
        proc = subprocess.run(
            command, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
    except FileNotFoundError:
        raise AudioError("ffmpeg was not found. Install ffmpeg or set FFMPEG_BIN.") from None
    except subprocess.TimeoutExpired:
        raise AudioError("ffmpeg timed out while converting audio.") from None
    if proc.returncode != 0 or not proc.stdout:
        lines = [line.strip() for line in proc.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
        detail = f": {lines[-1][:200]}" if lines else "."
        raise AudioError("ffmpeg could not decode the audio" + detail)
    out = proc.stdout
    if len(out) % 2:
        out = out[:-1]
    return out


async def decode_to_pcm_async(data: bytes, *, ffmpeg_bin: str = "ffmpeg", timeout: float = 40.0) -> bytes:
    """Run :func:`decode_to_pcm` in a worker thread so the event loop stays responsive."""
    return await asyncio.to_thread(decode_to_pcm, data, ffmpeg_bin=ffmpeg_bin, timeout=timeout)
