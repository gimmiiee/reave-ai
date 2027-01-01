"""Per-call conversation engine: listen -> transcribe -> think -> speak, with cached fillers and barge-in.

This module has no dependency on pjsua2. The SIP layer only hands it an AudioBridge
(what the caller says comes out of AudioBridge.read_rx(), what JARVIS says goes into
AudioBridge.write_tx()) plus the async collaborators brain / tts / phrase cache.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Awaitable, Callable

from .audio import FRAME_BYTES, AudioBridge
from .brain import FALLBACK_REPLY, BrainError, clean_reply
from .config import DEFAULT_OWNER_NAME
from .memory import format_memories_for_prompt
from .tts import TTSError
from .vad import BurstDetector, Utterance, UtteranceDetector

logger = logging.getLogger("jarvis.agent")

RX_QUEUE_FRAMES = 250  # ~5 s of caller audio waiting to be inspected
BARGE_PREROLL_FRAMES = 20  # 400 ms kept before barge-in is confirmed
TURN_ERROR_TEXT = "My apologies, sir, something went wrong on my side. Could you say that again?"

STATE_IDLE = "idle"
STATE_GREETING = "greeting"
STATE_LISTENING = "listening"
STATE_THINKING = "thinking"
STATE_SPEAKING = "speaking"
STATE_ENDED = "ended"

DEFAULT_LOCAL_TIMEZONE = "Asia/Karachi"
# Asia/Karachi is a fixed UTC+5 with no daylight saving, so it works even without tzdata.
_PKT = timezone(timedelta(hours=5), "PKT")
_FIXED_TIMEZONES: dict[str, tzinfo] = {
    "asia/karachi": _PKT,
    "pkt": _PKT,
    "utc": timezone.utc,
    "etc/utc": timezone.utc,
    "gmt": timezone.utc,
}
_OFFSET_RE = re.compile(r"(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", re.I)

# Caller utterances that are just a goodbye/hang-up, optionally wrapped in politeness words.
_GOODBYE_RE = re.compile(
    r"\b(?:good\s*bye|bye(?:\s+bye)?|see\s+(?:you|ya)(?:\s+(?:later|soon|then))?"
    r"|talk\s+to\s+you(?:\s+(?:later|soon))?|hang\s+up(?:\s+now)?)\b",
    re.I,
)
_GOODBYE_FILLERS = {
    "ok", "okay", "alright", "right", "well", "so", "and", "yes", "yeah", "thanks", "thank",
    "you", "jarvis", "please", "now", "then", "later", "a", "good", "day", "night",
}


def resolve_local_timezone(name: str | None = None) -> tzinfo:
    """Resolve LOCAL_TIMEZONE to a tzinfo. Asia/Karachi (fixed UTC+5) never needs tzdata."""
    key = str(name or "").strip() or DEFAULT_LOCAL_TIMEZONE
    fixed = _FIXED_TIMEZONES.get(key.lower())
    if fixed is not None:
        return fixed
    offset = _OFFSET_RE.fullmatch(key)
    if offset is not None:
        sign = 1 if offset.group(1) == "+" else -1
        hours = int(offset.group(2))
        minutes = int(offset.group(3) or 0)
        if hours <= 23 and minutes <= 59:
            return timezone(sign * timedelta(hours=hours, minutes=minutes))
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(key)
    except Exception:
        logger.warning("Unknown LOCAL_TIMEZONE %r; using Asia/Karachi (UTC+5)", key)
        return _PKT


def farewell_reply(now: datetime | None = None, tz_name: str | None = None) -> str:
    """Time-aware goodbye line in the caller's local timezone (default Asia/Karachi, UTC+5)."""
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    hour = moment.astimezone(resolve_local_timezone(tz_name)).hour
    if 5 <= hour < 12:
        return "Goodbye, sir. Have a good morning."
    if 12 <= hour < 17:
        return "Goodbye, sir. Have a good afternoon."
    if 17 <= hour < 21:
        return "Goodbye, sir. Good evening."
    return "Goodbye, sir. Good night."


def is_goodbye(text: Any) -> bool:
    """True when the whole utterance is a goodbye/hang-up phrase, e.g. "bye" or "okay, see you"."""
    raw = " ".join(str(text or "").lower().split())
    if not raw:
        return False
    match = _GOODBYE_RE.search(raw)
    if match is None:
        return False
    rest = raw[: match.start()] + " " + raw[match.end():]
    rest = re.sub(r"[^a-z\s']+", " ", rest)
    words = [word for word in rest.split() if word]
    return all(word in _GOODBYE_FILLERS for word in words)


def _owner_label(owner_name: str | None) -> str:
    return " ".join(str(owner_name or "").split()) or DEFAULT_OWNER_NAME


def outbound_reminder_context(
    reminder_message: str, opener_text: str, owner_name: str = DEFAULT_OWNER_NAME
) -> str:
    """The note an outbound reminder call starts its history with.

    It states plainly why the call was placed and what JARVIS already said, so questions like
    "why did you call?" or "did I tell you something?" are answered from the conversation itself
    instead of the model checking the reminder list and claiming it does not recall.
    """
    reminder = " ".join(str(reminder_message or "").split())
    opener = " ".join(str(opener_text or "").split())
    owner = _owner_label(owner_name)
    return (
        f"You placed this outbound call to remind {owner} about: '{reminder}'. "
        f"You already opened the call by saying: '{opener}'."
    )


def outbound_email_context(
    email_record: dict, opener_text: str, owner_name: str = DEFAULT_OWNER_NAME
) -> str:
    """The note an outbound email-announcement call starts its history with.

    It pins the mailbox, sender, subject, Message-ID and summary so "who sent it?" and "reply to
    that" are answered from the call itself: the reply can go straight to send_email with the
    same mailbox and in_reply_to set to the Message-ID.
    """
    record = email_record if isinstance(email_record, dict) else {}

    def clean(value: object, limit: int) -> str:
        text = " ".join(str(value or "").split())
        return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."

    mailbox = clean(record.get("mailbox"), 60) or "inbox"
    sender = clean(record.get("sender"), 120) or "unknown sender"
    subject = clean(record.get("subject"), 140) or "(no subject)"
    summary = clean(record.get("summary"), 240).rstrip(" .")
    message_id = clean(record.get("message_id"), 250) or "unknown"
    opener = " ".join(str(opener_text or "").split())
    owner = _owner_label(owner_name)
    summary_line = f"Summary: {summary}. " if summary else ""
    return (
        f"You placed this outbound call because an important email just arrived in {owner}'s {mailbox} mailbox. "
        f"It is from {sender}, subject '{subject}', message ID {message_id}. "
        f"{summary_line}"
        f"You already opened the call by saying: '{opener}'. "
        f"If {owner} asks who sent it, tell him the sender and the summary; if he asks you to reply, compose the "
        f"email with send_email from the {mailbox} mailbox and pass in_reply_to as the message ID {message_id}."
    )


def outbound_call_context(opener_text: str) -> str:
    """The note any other outbound call (POST /call and similar) starts its history with."""
    opener = " ".join(str(opener_text or "").split())
    return (
        f"You placed this outbound call yourself and opened it by saying: '{opener}'. "
        "The caller is answering you now, so carry on the conversation naturally."
    )


class _Turn:
    """Cancellation flag shared with the filler task."""

    def __init__(self) -> None:
        self.reply_ready = asyncio.Event()


class CallSession:
    """Drives one phone call from first greeting to the caller hanging up."""

    def __init__(
        self,
        *,
        settings: Any,
        brain: Any,
        tts: Any,
        phrases: Any,
        bridge: AudioBridge,
        direction: str = "inbound",
        initial_message: str = "",
        reminder_message: str = "",
        email_context: dict | None = None,
        on_hangup: Callable[[], Awaitable[None] | None] | None = None,
        frame_interval: float = 0.02,
        clock: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._brain = brain
        self._tts = tts
        self._phrases = phrases
        self._bridge = bridge
        self.direction = direction
        self.initial_message = (initial_message or "").strip()
        # Original reminder text for proactive reminder calls; empty for every other call.
        self.reminder_message = " ".join(str(reminder_message or "").split())
        # Triaged email record for email-announcement calls (mailbox, sender, subject, summary, message_id).
        self.email_context = dict(email_context) if isinstance(email_context, dict) else None
        self._on_hangup = on_hangup
        self._frame_interval = frame_interval
        self._clock = clock or time.monotonic
        # Wall clock used for time-aware farewells (tests inject a fixed time here).
        self._now = now or (lambda: datetime.now(timezone.utc))

        self.detector = UtteranceDetector(
            silence_ms=settings.vad_silence_ms,
            min_speech_ms=settings.vad_min_speech_ms,
            max_utterance_ms=int(settings.vad_max_utterance_s * 1000),
            min_threshold_db=settings.vad_min_threshold_db,
            noise_margin_db=settings.vad_noise_margin_db,
        )
        self.history: list[dict] = []
        self.state = STATE_IDLE
        self.transcript: list[tuple[str, str]] = []
        self.last_user_text = ""
        self._stop = asyncio.Event()
        self._frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=RX_QUEUE_FRAMES)
        self._carry = bytearray()
        self._pump_task: asyncio.Task | None = None
        self._started_at = 0.0
        self._finished = asyncio.Event()
        # Long-term memories are read once at call start and injected into the system prompt.
        self._memory_context = ""

    # ------------------------------------------------------------------ public API
    @property
    def active(self) -> bool:
        return not self._finished.is_set()

    @property
    def elapsed(self) -> float:
        return max(0.0, self._clock() - self._started_at) if self._started_at else 0.0

    def request_stop(self) -> None:
        """Ask the session to wind down (the call was hung up or the agent is shutting down)."""
        self._stop.set()

    async def run(self) -> None:
        """Run the whole call. Returns when the call ends or request_stop() is called."""
        self._started_at = self._clock()
        self._pump_task = asyncio.create_task(self._rx_pump(), name="jarvis-rx-pump")
        try:
            await self._converse()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive; keep the SIP side alive
            logger.exception("Conversation ended with an unexpected error")
        finally:
            self.state = STATE_ENDED
            if self._pump_task is not None:
                self._pump_task.cancel()
                try:
                    await self._pump_task
                except (asyncio.CancelledError, Exception):
                    pass
                self._pump_task = None
            self._bridge.reset()
            self.detector.cancel()
            self._finished.set()

    # ------------------------------------------------------------------ state helpers
    def _set_state(self, state: str) -> None:
        if self.state != state:
            logger.debug("state %s -> %s", self.state, state)
            self.state = state

    def _timed_out(self) -> bool:
        limit = float(self._settings.max_call_minutes) * 60.0
        return limit > 0 and self.elapsed >= limit

    async def _hangup(self, reason: str) -> None:
        logger.info("Ending call after %.1f s (%s)", self.elapsed, reason)
        if self._on_hangup is not None:
            try:
                result = self._on_hangup()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.exception("on_hangup callback failed")
        self._stop.set()

    # ------------------------------------------------------------------ audio plumbing
    async def _rx_pump(self) -> None:
        carry = self._carry
        queue = self._frames
        while True:
            data = self._bridge.read_rx()
            if data:
                carry += data
                while len(carry) >= FRAME_BYTES:
                    frame = bytes(carry[:FRAME_BYTES])
                    del carry[:FRAME_BYTES]
                    if queue.full():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:  # pragma: no cover - defensive
                            pass
                    queue.put_nowait(frame)
            await asyncio.sleep(self._frame_interval)

    async def _next_frame(self) -> bytes | None:
        """Return the next 20 ms caller frame, or None after a short idle wait."""
        queue = self._frames
        if queue.empty():
            await asyncio.sleep(self._frame_interval)
            if queue.empty():
                return None
        try:
            return queue.get_nowait()
        except asyncio.QueueEmpty:  # pragma: no cover - defensive
            return None

    def _flush_input(self) -> None:
        """Forget caller audio captured so far (used between turns so JARVIS does not hear itself)."""
        self._bridge.flush_input()
        self._carry.clear()
        while True:
            try:
                self._frames.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.detector.cancel()

    # ------------------------------------------------------------------ main loop
    def _load_memory_context(self) -> str:
        """Read stored memories once at call start; a broken database must never block a call."""
        try:
            return format_memories_for_prompt()
        except Exception as exc:
            logger.warning("Could not load long-term memories: %s", exc)
            return ""

    async def _converse(self) -> None:
        self._memory_context = self._load_memory_context()
        if self._memory_context:
            facts = sum(1 for line in self._memory_context.splitlines() if line.startswith("- "))
            logger.info("Loaded %d remembered fact(s) for this call", facts)
        greeting = self.initial_message if self.direction == "outbound" else self._settings.greeting
        if not greeting:
            greeting = self._settings.greeting
        self._set_state(STATE_GREETING)
        self._flush_input()
        if greeting:
            # Inbound calls use the pre-rendered greeting clip, so answering never waits on Fish Audio.
            cache_key = "greeting" if greeting == self._settings.greeting else None
            await self._speak(greeting, allow_barge=True, cache_key=cache_key)
            if self.direction == "outbound" and self.initial_message and not self._stop.is_set():
                self._inject_outbound_context(greeting)

        while not self._stop.is_set():
            if self._timed_out():
                await self._hangup("maximum call duration reached")
                break
            utterance = await self._listen()
            if utterance is None:
                break
            try:
                await self._turn(utterance)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - defensive; keep the call alive
                logger.exception("Turn failed unexpectedly")
                self._flush_input()

    def _inject_outbound_context(self, greeting: str) -> None:
        """Seed an outbound call's history with why it was placed and the opening line already spoken.

        An email-announcement call gets a system note with the mailbox, sender, subject, Message-ID
        and summary; a reminder call gets a note naming the exact reminder message; any other
        outbound call gets a generic note about the opener. The opener is also kept as an assistant
        turn, so replies like "who sent it?", "reply to that" or "snooze it 10 minutes" have full
        context from the very first thing the caller says.
        """
        owner_name = getattr(self._settings, "owner_name", DEFAULT_OWNER_NAME)
        if self.email_context is not None:
            note = outbound_email_context(self.email_context, greeting, owner_name)
        elif self.reminder_message:
            note = outbound_reminder_context(self.reminder_message, greeting, owner_name)
        else:
            note = outbound_call_context(greeting)
        self.history.append({"role": "system", "content": note})
        self.history.append({"role": "assistant", "content": greeting})

    async def _listen(self) -> Utterance | None:
        self._set_state(STATE_LISTENING)
        while not self._stop.is_set():
            if self._timed_out():
                await self._hangup("maximum call duration reached")
                return None
            frame = await self._next_frame()
            if frame is None:
                continue
            utterance = self.detector.push(frame)
            if utterance is not None:
                logger.info(
                    "Heard %.1f s of audio (%.1f s speech)", utterance.duration_s, utterance.speech_s
                )
                return utterance
        return None

    # ------------------------------------------------------------------ one turn
    async def _turn(self, utterance: Utterance) -> None:
        self._set_state(STATE_THINKING)
        turn = _Turn()
        filler_task = asyncio.create_task(self._run_fillers(turn), name="jarvis-fillers")
        spoken_reply: str | None = None
        pcm: bytes | None = None
        problem_text: str | None = None
        try:
            text = await self._brain.transcribe(utterance.pcm)
            text = " ".join(str(text or "").split())
            if not text:
                logger.info("Empty transcript; listening again")
                return
            self.last_user_text = text
            logger.info("Caller said: %s", text[:200])
            if is_goodbye(text):
                # Deterministic time-aware farewell: no Groq request is spent just to say goodbye.
                logger.info("Caller said goodbye; answering with the time-aware farewell")
                reply = farewell_reply(
                    self._now(), getattr(self._settings, "local_timezone", DEFAULT_LOCAL_TIMEZONE)
                )
            else:
                # Memories gathered at call start ride along in the system prompt; the brain runs
                # any tool calls (up to three rounds) and returns the final spoken line.
                reply = await self._brain.reply(
                    [dict(item) for item in self.history], text, memory_context=self._memory_context
                )
            # Last line of defence before TTS: strip markdown, URLs and raw JSON from whatever
            # comes back, so only plain speakable prose is ever voiced.
            reply = clean_reply(str(reply or "")) or FALLBACK_REPLY
            if self._stop.is_set():
                return
            pcm = await self._tts.synthesize(reply)
            spoken_reply = reply
        except BrainError as exc:
            logger.warning("Brain error: %s", exc)
            problem_text = exc.spoken
        except TTSError as exc:
            logger.warning("TTS error: %s", exc)
            problem_text = TURN_ERROR_TEXT
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error while handling the turn")
            problem_text = TURN_ERROR_TEXT
        finally:
            turn.reply_ready.set()
            try:
                await filler_task
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - defensive
                logger.exception("Filler task failed")

        if self._stop.is_set():
            return

        if pcm is None and problem_text:
            # The apology goes through TTS like any other line; if that fails too, stay quiet.
            problem_text = clean_reply(problem_text) or TURN_ERROR_TEXT
            try:
                pcm = await self._tts.synthesize(problem_text)
            except TTSError as exc:
                logger.warning("Could not speak the apology: %s", exc)
                pcm = None
            spoken_reply = problem_text if pcm is not None else None

        if pcm:
            if problem_text is None and spoken_reply is not None:
                # Only genuine answers join the conversation history; apologies are not remembered.
                self._remember(self.last_user_text, spoken_reply)
            self._set_state(STATE_SPEAKING)
            logger.info("JARVIS: %s", (spoken_reply or "")[:200])
            self._bridge.write_tx(pcm)
            barged = await self._await_playback(allow_barge=True)
            if not barged:
                self._flush_input()
        else:
            self._flush_input()

    def _remember(self, user_text: str, reply: str) -> None:
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        limit = max(2, int(self._settings.max_history_messages))
        # Call-level system notes (why this outbound call was placed) stay pinned at the front;
        # only the back-and-forth is trimmed to MAX_HISTORY_MESSAGES, so JARVIS never forgets the
        # reason for the call on a long conversation.
        notes = [item for item in self.history if item.get("role") == "system"]
        turns = [item for item in self.history if item.get("role") != "system"]
        self.history = notes + turns[-limit:]
        self.transcript.append((user_text, reply))

    async def _run_fillers(self, turn: _Turn) -> None:
        """Play 'Yes, sir.' / 'One moment, sir.' only when ACK_ENABLED=true (off by default)."""
        if not getattr(self._settings, "ack_enabled", False):
            return
        ack_delay = max(0.0, float(self._settings.ack_delay_s))
        filler_delay = max(ack_delay + 0.05, float(self._settings.filler_delay_s))
        if not await self._wait_or_ready(turn, ack_delay):
            return
        ack = self._phrases.get("ack")
        if ack and not self._stop.is_set():
            self._set_state(STATE_SPEAKING)
            self._bridge.write_tx(ack)
        if not await self._wait_or_ready(turn, filler_delay - ack_delay):
            return
        filler = self._phrases.get("filler")
        if filler and not self._stop.is_set():
            self._set_state(STATE_SPEAKING)
            self._bridge.write_tx(filler)

    @staticmethod
    async def _wait_or_ready(turn: _Turn, timeout: float) -> bool:
        """Wait up to timeout seconds. Returns True if the reply is still not ready."""
        if turn.reply_ready.is_set():
            return False
        try:
            await asyncio.wait_for(turn.reply_ready.wait(), timeout=max(0.0, timeout))
            return False
        except asyncio.TimeoutError:
            return not turn.reply_ready.is_set()

    # ------------------------------------------------------------------ speaking
    async def _speak(self, text: str, *, allow_barge: bool, cache_key: str | None = None) -> bool:
        """Play one line, preferring a cached phrase. Returns True if the caller barged in."""
        pcm: bytes | None = None
        if cache_key:
            pcm = self._phrases.get(cache_key)
        if not pcm:
            try:
                pcm = await self._tts.synthesize(text)
            except TTSError as exc:
                logger.warning("Greeting/notice could not be synthesised: %s", exc)
                return False
            except asyncio.CancelledError:
                raise
            except Exception:
                # Any unexpected TTS failure (not just TTSError) must not stall the call:
                # skip the line and carry straight on to listening.
                logger.exception("Unexpected error while synthesising greeting/notice; continuing without it")
                return False
        if self._stop.is_set() or not pcm:
            return False
        self._set_state(STATE_SPEAKING)
        logger.info("JARVIS: %s", text[:200])
        self._bridge.write_tx(pcm)
        barged = await self._await_playback(allow_barge=allow_barge)
        if not barged:
            self._flush_input()
        return barged

    async def _await_playback(self, *, allow_barge: bool) -> bool:
        """Wait until the queued speech has been played. Returns True if the caller barged in.

        While waiting we keep consuming caller frames: with barge-in enabled, sustained speech
        stops the playback and seeds the utterance detector with the speech that interrupted.
        """
        bridge = self._bridge
        barge = bool(allow_barge and getattr(self._settings, "barge_in", True))
        if not barge:
            while bridge.tx_buffered > 0 and not self._stop.is_set():
                await self._next_frame()
            return False

        burst = BurstDetector(min_ms=int(self._settings.barge_in_ms))
        recent: deque[bytes] = deque(maxlen=200)
        while bridge.tx_buffered > 0 and not self._stop.is_set():
            frame = await self._next_frame()
            if frame is None:
                continue
            recent.append(frame)
            if burst.push(frame, self.detector.threshold_db):
                logger.info("Barge-in detected after %.1f s of the call", self.elapsed)
                bridge.stop_playback()
                self.detector.cancel()
                for buffered in recent:
                    self.detector.push(buffered)
                return True
        return False
