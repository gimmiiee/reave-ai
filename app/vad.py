"""Energy-based voice activity detection tuned for telephone speech.

The detector is fed 20 ms frames of 16 kHz mono PCM. It emits an utterance once the caller has
spoken and then stayed silent for `silence_ms` (400 ms by default). An adaptive noise floor keeps
it usable on mobile calls, where the background hiss of the line can be quite loud.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .audio import BYTES_PER_SECOND, FRAME_BYTES, FRAME_MS, pcm_dbfs


@dataclass(frozen=True)
class Utterance:
    """A complete stretch of caller speech."""

    pcm: bytes
    duration_s: float
    speech_s: float

    @property
    def too_short(self) -> bool:
        return len(self.pcm) < FRAME_BYTES


class UtteranceDetector:
    """Turns a stream of PCM frames into utterances: speech start -> trailing silence -> emit."""

    def __init__(
        self,
        *,
        silence_ms: int = 400,
        min_speech_ms: int = 250,
        max_utterance_ms: int = 25000,
        min_threshold_db: float = -46.0,
        noise_margin_db: float = 7.0,
        pre_roll_ms: int = 240,
        start_ms: int = 60,
        noise_ema_alpha: float = 0.05,
        initial_floor_db: float = -60.0,
    ) -> None:
        self.frame_ms = FRAME_MS
        self.silence_frames = max(1, math.ceil(silence_ms / FRAME_MS))
        self.min_speech_ms = min_speech_ms
        self.max_frames = max(1, math.ceil(max_utterance_ms / FRAME_MS))
        self.min_threshold_db = min_threshold_db
        self.noise_margin_db = noise_margin_db
        self.pre_roll_frames = max(0, math.ceil(pre_roll_ms / FRAME_MS))
        self.start_frames = max(1, math.ceil(start_ms / FRAME_MS))
        self.noise_ema_alpha = noise_ema_alpha
        self._floor_db = initial_floor_db
        self._pre: deque[bytes] = deque(maxlen=max(1, self.pre_roll_frames))
        self._reset_speech()

    # ------------------------------------------------------------------ state
    def _reset_speech(self) -> None:
        self._in_speech = False
        self._onset: list[bytes] = []
        self._frames: list[bytes] = []
        self._silent_run = 0
        self._speech_frames = 0

    def _adapt_floor(self, level: float) -> None:
        self._floor_db += self.noise_ema_alpha * (level - self._floor_db)
        self._floor_db = min(max(self._floor_db, -90.0), -20.0)

    @property
    def threshold_db(self) -> float:
        return max(self.min_threshold_db, self._floor_db + self.noise_margin_db)

    @property
    def noise_floor_db(self) -> float:
        return self._floor_db

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    # ------------------------------------------------------------------ feeding
    def push(self, frame: bytes) -> Utterance | None:
        """Feed one 20 ms frame. Returns an Utterance when a complete one has just ended."""
        if len(frame) != FRAME_BYTES:
            raise ValueError(f"expected a {FRAME_BYTES}-byte frame, got {len(frame)}")
        level = pcm_dbfs(frame)
        voiced = level >= self.threshold_db

        if not self._in_speech:
            if voiced:
                self._onset.append(frame)
                if len(self._onset) >= self.start_frames:
                    self._in_speech = True
                    self._frames = list(self._pre) + self._onset
                    self._speech_frames = len(self._onset)
                    self._silent_run = 0
                    self._onset = []
                    self._pre.clear()
            else:
                # Adapt the noise floor while nobody is talking.
                self._adapt_floor(level)
                self._onset = []
                self._pre.append(frame)
            return None

        # Inside an utterance.
        self._frames.append(frame)
        if voiced:
            self._speech_frames += 1
            self._silent_run = 0
        else:
            self._silent_run += 1

        if self._silent_run >= self.silence_frames or len(self._frames) >= self.max_frames:
            return self._finish()
        return None

    def _finish(self) -> Utterance | None:
        frames = self._frames
        speech_ms = self._speech_frames * FRAME_MS
        self._reset_speech()
        pcm = b"".join(frames)
        if speech_ms < self.min_speech_ms or not pcm:
            return None
        return Utterance(pcm=pcm, duration_s=len(pcm) / BYTES_PER_SECOND, speech_s=speech_ms / 1000.0)

    def flush(self) -> Utterance | None:
        """Force the current utterance to end (used when the call is ending)."""
        if self._in_speech:
            return self._finish()
        self._reset_speech()
        return None

    def cancel(self) -> None:
        """Forget any partially captured speech but keep the learned noise floor."""
        self._reset_speech()
        self._pre.clear()


class BurstDetector:
    """A simple sustained-speech detector used for barge-in while JARVIS is speaking."""

    def __init__(self, min_ms: int = 600, frame_ms: int = FRAME_MS) -> None:
        self.min_frames = max(1, math.ceil(min_ms / frame_ms))
        self._run = 0

    def push(self, frame: bytes, threshold_db: float) -> bool:
        if pcm_dbfs(frame) >= threshold_db:
            self._run += 1
        else:
            self._run = 0
        return self._run >= self.min_frames

    def reset(self) -> None:
        self._run = 0
