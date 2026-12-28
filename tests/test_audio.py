from __future__ import annotations

import io
import wave

import pytest

from app.audio import (
    BYTES_PER_SECOND,
    FRAME_BYTES,
    AudioBridge,
    AudioError,
    PlaybackBuffer,
    RxQueue,
    decode_to_pcm,
    pcm_dbfs,
    pcm_rms,
    pcm_seconds,
    pcm_to_wav,
)
from conftest import silence_pcm, tone_pcm


def test_frame_constants():
    assert FRAME_BYTES == 640
    assert BYTES_PER_SECOND == 32000
    assert pcm_seconds(silence_pcm(1.0)) == pytest.approx(1.0)


def test_levels():
    assert pcm_dbfs(silence_pcm(0.02)) < -80
    loud = pcm_dbfs(tone_pcm(0.02, amplitude=8000))
    assert -17 < loud < -13
    assert pcm_rms(silence_pcm(0.02)) == 0.0
    assert pcm_rms(b"") == 0.0


def test_playback_buffer_pads_and_tracks():
    buffer = PlaybackBuffer()
    assert buffer.idle
    buffer.write(tone_pcm(0.03))  # 960 bytes = 1.5 frames
    assert buffer.buffered == 960
    first = buffer.read(FRAME_BYTES)
    assert len(first) == FRAME_BYTES
    assert buffer.buffered == 320
    second = buffer.read(FRAME_BYTES)
    assert len(second) == FRAME_BYTES
    assert second[320:] == bytes(320)  # padded with silence
    assert buffer.idle
    third = buffer.read(FRAME_BYTES)
    assert third == bytes(FRAME_BYTES)


def test_playback_buffer_clear_drops_everything():
    buffer = PlaybackBuffer()
    buffer.write(tone_pcm(0.5))
    buffer.clear()
    assert buffer.idle
    assert buffer.read(FRAME_BYTES) == bytes(FRAME_BYTES)


def test_rx_queue_drops_oldest_when_full():
    queue = RxQueue(max_bytes=1280)
    for index in range(4):
        queue.push(bytes([index]) * FRAME_BYTES)
    assert queue.size == 1280
    data = queue.drain()
    assert len(data) == 1280
    assert data[:FRAME_BYTES] == bytes([2]) * FRAME_BYTES
    assert data[FRAME_BYTES:] == bytes([3]) * FRAME_BYTES
    assert queue.drain() == b""
    assert queue.size == 0


def test_audio_bridge_round_trip():
    bridge = AudioBridge()
    bridge.write_tx(tone_pcm(0.04))
    assert bridge.tx_buffered == 1280
    pulled = bridge.pull_tx(FRAME_BYTES)
    assert len(pulled) == FRAME_BYTES
    assert bridge.tx_buffered == 640
    bridge.stop_playback()
    assert bridge.tx_buffered == 0
    bridge.push_rx(tone_pcm(0.02))
    assert len(bridge.read_rx()) == FRAME_BYTES
    bridge.push_rx(tone_pcm(0.02))
    bridge.flush_input()
    assert bridge.read_rx() == b""
    bridge.write_tx(tone_pcm(0.02))
    bridge.push_rx(tone_pcm(0.02))
    bridge.reset()
    assert bridge.tx_buffered == 0 and bridge.read_rx() == b""


def test_pcm_to_wav_header():
    pcm = tone_pcm(0.05)
    wav = pcm_to_wav(pcm)
    with wave.open(io.BytesIO(wav), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 16000
        assert reader.readframes(reader.getnframes()) == pcm


def test_decode_to_pcm_with_real_ffmpeg():
    pytest.importorskip("shutil")
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed on this machine")
    wav = pcm_to_wav(tone_pcm(0.5, freq=440))
    pcm = decode_to_pcm(wav, ffmpeg_bin="ffmpeg")
    assert abs(len(pcm) - len(wav) + 44) <= 64
    assert len(pcm) % 2 == 0


def test_decode_to_pcm_errors():
    with pytest.raises(AudioError):
        decode_to_pcm(b"")
    with pytest.raises(AudioError):
        decode_to_pcm(b"this is definitely not audio data" * 20, ffmpeg_bin="ffmpeg")
    with pytest.raises(AudioError):
        decode_to_pcm(b"x" * 100, ffmpeg_bin="ffmpeg-that-does-not-exist")
