from __future__ import annotations

import pytest

from app.audio import FRAME_BYTES
from app.vad import BurstDetector, UtteranceDetector
from conftest import silence_pcm, tone_pcm


def frames(pcm: bytes) -> list[bytes]:
    return [pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


def feed(detector: UtteranceDetector, pcm: bytes):
    found = []
    for frame in frames(pcm):
        utterance = detector.push(frame)
        if utterance is not None:
            found.append(utterance)
    return found


def test_silence_alone_never_emits():
    detector = UtteranceDetector()
    assert feed(detector, silence_pcm(1.0)) == []
    assert not detector.in_speech


def test_speech_then_400ms_silence_emits_utterance():
    detector = UtteranceDetector()
    speech = tone_pcm(0.5)
    assert feed(detector, speech) == []
    assert detector.in_speech
    # 300 ms of trailing silence: not yet
    assert feed(detector, silence_pcm(0.30)) == []
    # 120 ms more pushes it over the 400 ms threshold
    emitted = feed(detector, silence_pcm(0.12))
    assert len(emitted) == 1
    utterance = emitted[0]
    assert utterance.speech_s == pytest.approx(0.5, abs=0.06)
    assert utterance.duration_s >= 0.5
    assert not utterance.too_short


def test_short_blip_is_ignored():
    detector = UtteranceDetector(min_speech_ms=250, start_ms=60)
    # 100 ms blip: enough to arm the start debounce but below min speech
    assert feed(detector, tone_pcm(0.10) + silence_pcm(0.6)) == []
    assert not detector.in_speech


def test_click_shorter_than_start_debounce_is_ignored():
    detector = UtteranceDetector(min_speech_ms=100, start_ms=60)
    assert feed(detector, tone_pcm(0.02) + silence_pcm(0.6)) == []
    assert not detector.in_speech


def test_max_utterance_forces_emission():
    detector = UtteranceDetector(max_utterance_ms=600, min_speech_ms=200)
    emitted = feed(detector, tone_pcm(0.6))
    assert len(emitted) == 1
    assert emitted[0].duration_s == pytest.approx(0.6, abs=0.03)
    assert not detector.in_speech
    # A second forced emission after another 600 ms of speech
    emitted = feed(detector, silence_pcm(0.5) + tone_pcm(0.6))
    assert len(emitted) == 1


def test_noise_floor_adapts_to_background_hiss():
    detector = UtteranceDetector(min_threshold_db=-46.0, noise_margin_db=7.0)
    initial = detector.threshold_db
    assert initial == pytest.approx(-46.0)
    # Steady line hiss at about -50 dBFS RMS: quiet enough not to be speech, but it should raise
    # the adaptive floor so the detector demands a louder signal before treating it as speech.
    hiss = tone_pcm(4.0, freq=220, amplitude=147)
    assert feed(detector, hiss) == []
    assert not detector.in_speech
    assert detector.noise_floor_db > -52
    assert detector.threshold_db > -46.0
    # Real speech is still detected afterwards.
    loud = feed(detector, tone_pcm(0.5, amplitude=8000) + silence_pcm(0.5))
    assert len(loud) == 1


def test_pre_roll_keeps_audio_before_onset():
    detector = UtteranceDetector(pre_roll_ms=200, start_ms=60)
    assert feed(detector, silence_pcm(0.3)) == []
    emitted = feed(detector, tone_pcm(0.3) + silence_pcm(0.5))
    assert len(emitted) == 1
    # includes pre-roll (silence) before the speech frames
    assert emitted[0].duration_s > emitted[0].speech_s


def test_flush_and_cancel():
    detector = UtteranceDetector()
    feed(detector, tone_pcm(0.3))
    assert detector.in_speech
    detector.cancel()
    assert not detector.in_speech
    feed(detector, tone_pcm(0.3))
    flushed = detector.flush()
    assert flushed is not None and flushed.speech_s >= 0.25
    assert not detector.in_speech
    assert detector.flush() is None


def test_rejects_wrong_frame_size():
    detector = UtteranceDetector()
    with pytest.raises(ValueError):
        detector.push(b"short")


def test_burst_detector():
    burst = BurstDetector(min_ms=200)
    loud = frames(tone_pcm(0.02))
    quiet = frames(silence_pcm(0.02))
    loud_frame, quiet_frame = loud[0], quiet[0]
    for _ in range(9):
        assert burst.push(loud_frame, -46.0) is False
    assert burst.push(quiet_frame, -46.0) is False  # run resets
    for _ in range(9):
        assert burst.push(loud_frame, -46.0) is False
    assert burst.push(loud_frame, -46.0) is True
    burst.reset()
    assert burst.push(loud_frame, -46.0) is False
