from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from app.agent import (
    STATE_ENDED,
    STATE_LISTENING,
    STATE_SPEAKING,
    STATE_THINKING,
    TURN_ERROR_TEXT,
    CallSession,
    farewell_reply,
    is_goodbye,
    outbound_call_context,
    outbound_email_context,
    outbound_reminder_context,
    resolve_local_timezone,
)
from app.audio import FRAME_BYTES, AudioBridge
from app.brain import FALLBACK_REPLY, BrainError
from app.tts import TTSError
from conftest import feed_audio, make_settings, silence_pcm, tone_pcm, wait_until

GREETING_TEXT = "JARVIS here, sir. How may I help?"
TAG_GREETING = 1
TAG_ACK = 2
TAG_FILLER = 3
TAG_REPLY = 4
TAG_APOLOGY = 5
TAG_REPLY_2 = 6
TAG_OTHER = 7

ACK_TEXT = "Yes, sir."
FILLER_TEXT = "One moment, sir."

FAST_VAD = {
    "VAD_SILENCE_MS": "100",
    "VAD_MIN_SPEECH_MS": "100",
    "VAD_MIN_THRESHOLD_DB": "-46",
}


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    """Keep every test away from the real data/memory.db (and isolated from each other)."""
    monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))


def clip(tag: int, seconds: float) -> bytes:
    return bytes([tag, 0]) * int(seconds * 16000)


class FakePhrases:
    def __init__(
        self, ack: bytes | None = None, filler: bytes | None = None, greeting: bytes | None = None
    ) -> None:
        self._clips = {}
        if greeting is not None:
            self._clips["greeting"] = greeting
        if ack is not None:
            self._clips["ack"] = ack
        if filler is not None:
            self._clips["filler"] = filler

    def get(self, name: str) -> bytes | None:
        return self._clips.get(name)


class FakeTTS:
    def __init__(self, seconds: float = 0.3, tags: dict | None = None, delay: float = 0.0, fail_texts=()) -> None:
        self.seconds = seconds
        self.tags = tags or {}
        self.delay = delay
        self.fail_texts = set(fail_texts)
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        if text in self.fail_texts:
            raise TTSError("Fish Audio returned HTTP 500")
        return clip(self.tags.get(text, TAG_OTHER), self.seconds)


class FakeBrain:
    def __init__(
        self,
        transcripts: list[str] | None = None,
        replies: list[str] | None = None,
        reply_delay: float = 0.0,
        reply_error: Exception | None = None,
        transcribe_error: Exception | None = None,
    ) -> None:
        self.transcripts = list(transcripts or [])
        self.replies = list(replies or [])
        self.reply_delay = reply_delay
        self.reply_error = reply_error
        self.transcribe_error = transcribe_error
        self.transcribe_calls: list[bytes] = []
        self.reply_calls: list[tuple[list[dict], str]] = []
        self.memory_contexts: list[str] = []

    async def transcribe(self, pcm: bytes) -> str:
        self.transcribe_calls.append(pcm)
        if self.transcribe_error is not None:
            raise self.transcribe_error
        return self.transcripts.pop(0) if self.transcripts else "hello"

    async def reply(self, history: list[dict], text: str, *, memory_context: str = "") -> str:
        self.reply_calls.append(([dict(item) for item in history], text))
        self.memory_contexts.append(memory_context)
        if self.reply_delay:
            await asyncio.sleep(self.reply_delay)
        if self.reply_error is not None:
            raise self.reply_error
        return self.replies.pop(0) if self.replies else "Reply, sir."


class Harness:
    """Runs a CallSession with a simulated caller (RX) and speaker (TX)."""

    FRAME_INTERVAL = 0.004

    def __init__(
        self, settings, brain, tts, phrases=None, *, direction="inbound", initial_message="",
        reminder_message="", email_context=None, clock=None, wall_clock=None,
    ) -> None:
        self.brain = brain
        self.tts = tts
        self.bridge = AudioBridge()
        self.runs: list[list[int]] = []
        self.hangups = 0
        self.session = CallSession(
            settings=settings,
            brain=brain,
            tts=tts,
            phrases=phrases if phrases is not None else FakePhrases(),
            bridge=self.bridge,
            direction=direction,
            initial_message=initial_message,
            reminder_message=reminder_message,
            email_context=email_context,
            on_hangup=self._on_hangup,
            frame_interval=self.FRAME_INTERVAL,
            clock=clock,
            now=wall_clock,
        )
        self.task: asyncio.Task | None = None
        self._speaker: asyncio.Task | None = None

    def _on_hangup(self) -> None:
        self.hangups += 1

    async def _speak_loop(self) -> None:
        while True:
            data = self.bridge.pull_tx(FRAME_BYTES)
            if any(data):
                tag = data[0]
                if self.runs and self.runs[-1][0] == tag:
                    self.runs[-1][1] += 1
                else:
                    self.runs.append([tag, 1])
            await asyncio.sleep(self.FRAME_INTERVAL)

    async def start(self) -> None:
        self.task = asyncio.create_task(self.session.run())
        self._speaker = asyncio.create_task(self._speak_loop())

    def tags(self) -> list[int]:
        return [run[0] for run in self.runs]

    def frames_played(self, tag: int) -> int:
        return sum(count for run_tag, count in self.runs if run_tag == tag)

    async def wait_listening(self, timeout: float = 4.0) -> bool:
        return await wait_until(lambda: self.session.state == STATE_LISTENING, timeout)

    async def say(self, text_pcm: bytes, silence_seconds: float = 0.16) -> None:
        await feed_audio(self.bridge, text_pcm + silence_pcm(silence_seconds), self.FRAME_INTERVAL)

    async def stop(self) -> None:
        self.session.request_stop()
        if self.task is not None:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self.task, 3.0)
        if self._speaker is not None:
            self._speaker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._speaker


def speech(seconds: float = 0.3) -> bytes:
    return tone_pcm(seconds, freq=300, amplitude=8000)


def fast_settings(**overrides):
    data = dict(FAST_VAD)
    data.setdefault("ACK_ENABLED", "false")
    data.update(overrides)
    return make_settings(**data)


# --------------------------------------------------------------------------- tests
async def test_greeting_then_one_exchange():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.3, tags={GREETING_TEXT: TAG_GREETING, "It is clear and cool, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["what is the weather"], replies=["It is clear and cool, sir."])
    h = Harness(settings, brain, tts)
    await h.start()

    assert await h.wait_listening()
    assert tts.calls == [GREETING_TEXT]
    assert h.tags() == [TAG_GREETING]

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()

    assert tts.calls == [GREETING_TEXT, "It is clear and cool, sir."]
    assert len(brain.transcribe_calls) == 1
    assert len(brain.transcribe_calls[0]) >= int(0.3 * 32000)
    assert brain.reply_calls == [([], "what is the weather")]
    assert h.session.history == [
        {"role": "user", "content": "what is the weather"},
        {"role": "assistant", "content": "It is clear and cool, sir."},
    ]
    assert h.session.transcript == [("what is the weather", "It is clear and cool, sir.")]
    assert h.tags() == [TAG_GREETING, TAG_REPLY]
    await h.stop()
    assert h.session.state == STATE_ENDED


async def test_inbound_greeting_plays_from_cache_without_tts():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, tags={"It is clear, sir.": TAG_REPLY})
    phrases = FakePhrases(greeting=clip(TAG_GREETING, 0.25))
    brain = FakeBrain(transcripts=["weather?"], replies=["It is clear, sir."])
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: TAG_GREETING in h.tags(), 2.0)
    assert tts.calls == []  # greeting came from the cache: no live Fish Audio request

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    assert tts.calls == ["It is clear, sir."]
    await h.stop()


class ExplodingGreetingTTS(FakeTTS):
    async def synthesize(self, text: str) -> bytes:
        if text == GREETING_TEXT:
            self.calls.append(text)
            raise RuntimeError("unexpected TTS failure")
        return await super().synthesize(text)


async def test_unexpected_greeting_tts_failure_falls_back_to_listening():
    settings = fast_settings()
    tts = ExplodingGreetingTTS(seconds=0.25, tags={"Here now, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["are you there"], replies=["Here now, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()  # greeting failed, call still reaches listening
    assert h.task is not None and not h.task.done()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()
    assert h.session.state == STATE_ENDED


async def test_second_turn_receives_history():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, tags={GREETING_TEXT: TAG_GREETING, "First answer.": TAG_REPLY, "Second answer.": TAG_REPLY_2})
    brain = FakeBrain(transcripts=["first question", "second question"], replies=["First answer.", "Second answer."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)

    assert len(brain.reply_calls) == 2
    history_for_second, text_for_second = brain.reply_calls[1]
    assert text_for_second == "second question"
    assert history_for_second == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "First answer."},
    ]
    assert h.tags() == [TAG_GREETING, TAG_REPLY, TAG_REPLY_2]
    await h.stop()


async def test_history_is_trimmed_to_max_messages():
    settings = fast_settings(MAX_HISTORY_MESSAGES="2")
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, "A1": TAG_REPLY, "A2": TAG_REPLY_2})
    brain = FakeBrain(transcripts=["Q1", "Q2"], replies=["A1", "A2"])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)
    assert await h.wait_listening()
    assert h.session.history == [{"role": "user", "content": "Q2"}, {"role": "assistant", "content": "A2"}]
    await h.stop()


async def test_slow_reply_plays_ack_then_filler_then_reply():
    settings = fast_settings(ACK_ENABLED="true", ACK_DELAY_MS="60", FILLER_DELAY_MS="200")
    phrases = FakePhrases(ack=clip(TAG_ACK, 0.3), filler=clip(TAG_FILLER, 0.3))
    tts = FakeTTS(seconds=0.3, tags={GREETING_TEXT: TAG_GREETING, "Slow but sure, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["think hard"], replies=["Slow but sure, sir."], reply_delay=0.45)
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    # Drain the greeting from the recording so only the turn's audio is inspected.
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 14, 3.0)
    h.runs.clear()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 5.0)
    assert h.tags() == [TAG_ACK, TAG_FILLER, TAG_REPLY]
    assert "Yes, sir." not in tts.calls and "One moment, sir." not in tts.calls  # fillers come from the cache
    assert tts.calls == [GREETING_TEXT, "Slow but sure, sir."]
    await h.stop()


async def test_fast_reply_skips_fillers():
    settings = fast_settings(ACK_ENABLED="true", ACK_DELAY_MS="120", FILLER_DELAY_MS="300")
    phrases = FakePhrases(ack=clip(TAG_ACK, 0.3), filler=clip(TAG_FILLER, 0.3))
    tts = FakeTTS(seconds=0.3, tags={GREETING_TEXT: TAG_GREETING, "Quick as a flash, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["quick one"], replies=["Quick as a flash, sir."])
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 14, 3.0)
    h.runs.clear()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert h.tags() == [TAG_REPLY]
    await h.wait_listening()
    assert TAG_ACK not in h.tags() and TAG_FILLER not in h.tags()
    await h.stop()


async def test_ack_without_filler_when_reply_arrives_between_delays():
    settings = fast_settings(ACK_ENABLED="true", ACK_DELAY_MS="50", FILLER_DELAY_MS="900")
    phrases = FakePhrases(ack=clip(TAG_ACK, 0.25), filler=clip(TAG_FILLER, 0.3))
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, "There you are, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["hmm"], replies=["There you are, sir."], reply_delay=0.3)
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 9, 3.0)
    h.runs.clear()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert h.tags() == [TAG_ACK, TAG_REPLY]
    await h.stop()


async def test_ack_disabled_plays_no_fillers_even_for_slow_replies():
    settings = fast_settings(ACK_ENABLED="false", ACK_DELAY_MS="30", FILLER_DELAY_MS="120")
    phrases = FakePhrases(ack=clip(TAG_ACK, 0.3), filler=clip(TAG_FILLER, 0.3))
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, "Done, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["slow"], replies=["Done, sir."], reply_delay=0.35)
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 9, 3.0)
    h.runs.clear()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert h.tags() == [TAG_REPLY]
    await h.stop()


async def test_fillers_are_off_by_default_even_for_slow_replies():
    settings = make_settings(**FAST_VAD)  # no ACK_ENABLED override: must default to off
    assert settings.ack_enabled is False and "ack=off" in settings.describe()
    phrases = FakePhrases(ack=clip(TAG_ACK, 0.2), filler=clip(TAG_FILLER, 0.2))
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, "Slow answer, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["status"], replies=["Slow answer, sir."], reply_delay=0.4)
    h = Harness(settings, brain, tts, phrases)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: TAG_GREETING in h.tags(), 3.0)
    h.runs.clear()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert h.tags() == [TAG_REPLY]
    assert TAG_ACK not in h.tags() and TAG_FILLER not in h.tags()
    assert tts.calls == [GREETING_TEXT, "Slow answer, sir."]
    await h.stop()


async def test_brain_error_speaks_apology_and_keeps_call_alive():
    settings = fast_settings()
    apology = "My apologies, sir, I am having trouble reaching my services at the moment."
    tts = FakeTTS(seconds=0.25, tags={GREETING_TEXT: TAG_GREETING, apology: TAG_APOLOGY})
    brain = FakeBrain(
        transcripts=["what is the weather"],
        reply_error=BrainError("Groq is rate-limiting the conversation right now.", apology),
    )
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 11, 3.0)

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_APOLOGY in h.tags(), 4.0)
    assert await h.wait_listening()
    assert tts.calls == [GREETING_TEXT, apology]
    assert h.session.history == []
    assert h.session.transcript == []
    await h.stop()


async def test_transcribe_error_speaks_apology():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, tags={GREETING_TEXT: TAG_GREETING, "Sorry, sir, my ears failed me.": TAG_APOLOGY})
    brain = FakeBrain(transcribe_error=BrainError("Groq is unreachable.", "Sorry, sir, my ears failed me."))
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 11, 3.0)
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_APOLOGY in h.tags(), 4.0)
    assert await h.wait_listening()
    assert tts.calls == [GREETING_TEXT, "Sorry, sir, my ears failed me."]
    await h.stop()


async def test_tts_failure_falls_back_to_spoken_apology():
    settings = fast_settings()
    tts = FakeTTS(
        seconds=0.25,
        tags={GREETING_TEXT: TAG_GREETING, TURN_ERROR_TEXT: TAG_APOLOGY},
        fail_texts={"It is clear, sir."},
    )
    brain = FakeBrain(transcripts=["weather?"], replies=["It is clear, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 11, 3.0)
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_APOLOGY in h.tags(), 4.0)
    assert await h.wait_listening()
    assert tts.calls == [GREETING_TEXT, "It is clear, sir.", TURN_ERROR_TEXT]
    assert h.session.history == []
    await h.stop()


async def test_total_tts_outage_is_survived_silently():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, fail_texts={GREETING_TEXT, "It is clear, sir.", TURN_ERROR_TEXT})
    brain = FakeBrain(transcripts=["weather?"], replies=["It is clear, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()  # greeting failed, still goes to listening
    await h.say(speech(0.3))
    assert await wait_until(lambda: len(tts.calls) == 3, 4.0)
    assert await h.wait_listening()
    assert h.task is not None and not h.task.done()
    await h.stop()
    assert len(tts.calls) == 3


async def test_empty_transcript_is_ignored():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, tags={GREETING_TEXT: TAG_GREETING, "Here now, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["", "  ", "are you there"], replies=["Here now, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 11, 3.0)

    await h.say(speech(0.3))
    assert await wait_until(lambda: len(brain.transcribe_calls) == 1, 3.0)
    assert await h.wait_listening()
    assert tts.calls == [GREETING_TEXT]
    assert brain.reply_calls == []

    await h.say(speech(0.3))  # second empty transcript
    assert await wait_until(lambda: len(brain.transcribe_calls) == 2, 3.0)
    assert await h.wait_listening()

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert brain.reply_calls[0][1] == "are you there"
    assert len(brain.transcribe_calls) == 3
    await h.stop()


async def test_barge_in_stops_playback_and_captures_new_question():
    settings = fast_settings(ACK_ENABLED="false", BARGE_IN="true", BARGE_IN_MS="200")
    tts = FakeTTS(
        seconds=2.0,
        tags={GREETING_TEXT: TAG_GREETING, "First reply.": TAG_REPLY, "Second reply.": TAG_REPLY_2},
    )
    # The greeting should be short so listening starts quickly.
    original_tags = dict(tts.tags)

    class GreetingThenLongTTS(FakeTTS):
        async def synthesize(self, text: str) -> bytes:
            self.calls.append(text)
            if text == GREETING_TEXT:
                return clip(TAG_GREETING, 0.2)
            return clip(original_tags.get(text, TAG_OTHER), self.seconds)

    tts = GreetingThenLongTTS(seconds=2.0, tags=original_tags)
    brain = FakeBrain(transcripts=["first question", "actually never mind"], replies=["First reply.", "Second reply."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 9, 3.0)

    # First question: triggers a 2-second (100 frame) reply.
    await h.say(speech(0.3), silence_seconds=0.14)
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert h.session.state == STATE_SPEAKING

    # Caller interrupts after hearing only a fraction of it.
    await h.say(speech(0.4), silence_seconds=0.18)
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 5.0)
    assert await h.wait_listening()

    assert len(brain.transcribe_calls) == 2
    assert brain.reply_calls[1][1] == "actually never mind"
    assert brain.reply_calls[1][0] == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "First reply."},
    ]
    played_of_first = h.frames_played(TAG_REPLY)
    assert 1 <= played_of_first < 80, "playback should have been cut short by the barge-in"
    assert h.tags().index(TAG_REPLY_2) > h.tags().index(TAG_REPLY)
    assert h.session.history[-1] == {"role": "assistant", "content": "Second reply."}
    await h.stop()


async def test_barge_in_disabled_ignores_caller_speech_during_playback():
    settings = fast_settings(ACK_ENABLED="false", BARGE_IN="false")
    tags = {GREETING_TEXT: TAG_GREETING, "Long reply.": TAG_REPLY}

    class TTS(FakeTTS):
        async def synthesize(self, text: str) -> bytes:
            self.calls.append(text)
            if text == GREETING_TEXT:
                return clip(TAG_GREETING, 0.2)
            return clip(tags.get(text, TAG_OTHER), 1.2)

    tts = TTS(tags=tags)
    brain = FakeBrain(transcripts=["tell me a long story"], replies=["Long reply."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 9, 3.0)

    await h.say(speech(0.3), silence_seconds=0.14)
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    # Loud speech while JARVIS is talking must be ignored (and flushed) when barge-in is off.
    await h.say(speech(0.5), silence_seconds=0.16)
    assert await wait_until(lambda: h.session.state == STATE_LISTENING, 5.0)
    await asyncio.sleep(0.15)
    assert len(brain.transcribe_calls) == 1
    assert h.frames_played(TAG_REPLY) >= 55  # the whole 1.2 s clip (60 frames) was played
    await h.stop()


async def test_call_is_ended_after_max_duration():
    settings = fast_settings(MAX_CALL_MINUTES="1")
    clock = {"now": 500.0}
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING})
    brain = FakeBrain()
    h = Harness(settings, brain, tts, clock=lambda: clock["now"])
    await h.start()
    assert await h.wait_listening()
    clock["now"] = 561.0
    await asyncio.wait_for(h.task, 3.0)
    assert h.hangups == 1
    assert h.session.state == STATE_ENDED
    assert not h.session.active
    await h.stop()


async def test_outbound_call_speaks_initial_message_first():
    settings = fast_settings()
    message = "Sir, you have a new email from the bank."
    tts = FakeTTS(seconds=0.25, tags={message: TAG_GREETING, "Shall I read it, sir?": TAG_REPLY})
    brain = FakeBrain(transcripts=["yes please"], replies=["Shall I read it, sir?"])
    h = Harness(settings, brain, tts, direction="outbound", initial_message=message)
    await h.start()
    assert await h.wait_listening()
    assert tts.calls == [message]
    assert h.tags() == [TAG_GREETING]
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert brain.reply_calls[0][1] == "yes please"
    await h.stop()


async def test_outbound_opener_is_kept_as_context_for_the_callers_reply():
    settings = fast_settings()
    opener = "Hey Owner, just a quick nudge to take your medicine."
    reply = "Done, sir. I'll remind you again in ten minutes."
    tts = FakeTTS(seconds=0.25, tags={opener: TAG_GREETING, reply: TAG_REPLY})
    brain = FakeBrain(transcripts=["snooze it 10 minutes"], replies=[reply])
    h = Harness(settings, brain, tts, direction="outbound", initial_message=opener)
    await h.start()
    assert await h.wait_listening()
    assert tts.calls == [opener]  # the LLM-written opener is spoken first via TTS
    note = outbound_call_context(opener)
    assert h.session.history == [
        {"role": "system", "content": note},
        {"role": "assistant", "content": opener},
    ]

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()

    history_for_reply, text_for_reply = brain.reply_calls[0]
    assert text_for_reply == "snooze it 10 minutes"
    assert history_for_reply == [
        {"role": "system", "content": note},
        {"role": "assistant", "content": opener},
    ]
    assert brain.memory_contexts == [""]  # the call context lives in history, not in memories
    assert h.session.history == [
        {"role": "system", "content": note},
        {"role": "assistant", "content": opener},
        {"role": "user", "content": "snooze it 10 minutes"},
        {"role": "assistant", "content": reply},
    ]
    assert h.session.transcript == [("snooze it 10 minutes", reply)]


async def test_outbound_reminder_call_starts_with_the_exact_reminder_note():
    settings = fast_settings()
    reminder = "take your medicine"
    opener = "Hey Owner, just a quick nudge to take your medicine."
    reply = "I called to remind you about your medicine, Owner, because you asked me to."
    tts = FakeTTS(seconds=0.25, tags={opener: TAG_GREETING, reply: TAG_REPLY})
    brain = FakeBrain(transcripts=["why did you call?"], replies=[reply])
    h = Harness(
        settings, brain, tts, direction="outbound", initial_message=opener, reminder_message=reminder
    )
    await h.start()
    assert await h.wait_listening()
    assert tts.calls == [opener]  # the opener is still the first and only line spoken

    expected_note = (
        "You placed this outbound call to remind Owner about: 'take your medicine'. "
        f"You already opened the call by saying: '{opener}'."
    )
    assert outbound_reminder_context(reminder, opener) == expected_note
    assert h.session.history == [
        {"role": "system", "content": expected_note},
        {"role": "assistant", "content": opener},
    ]

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()

    history_for_reply, text_for_reply = brain.reply_calls[0]
    assert text_for_reply == "why did you call?"
    # The model sees the reminder note and the opener before the caller's first question.
    assert history_for_reply == [
        {"role": "system", "content": expected_note},
        {"role": "assistant", "content": opener},
    ]
    assert h.session.history[0] == {"role": "system", "content": expected_note}
    assert h.session.history[-2:] == [
        {"role": "user", "content": "why did you call?"},
        {"role": "assistant", "content": reply},
    ]
    assert brain.memory_contexts == [""]


async def test_outbound_reminder_note_survives_history_trimming():
    settings = fast_settings(MAX_HISTORY_MESSAGES="2")
    reminder = "call Ali"
    opener = "Hey Owner, quick nudge to call Ali."
    tts = FakeTTS(seconds=0.2, tags={opener: TAG_GREETING, "A1": TAG_REPLY, "A2": TAG_REPLY_2})
    brain = FakeBrain(transcripts=["Q1", "Q2"], replies=["A1", "A2"])
    h = Harness(
        settings, brain, tts, direction="outbound", initial_message=opener, reminder_message=reminder
    )
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()

    note = outbound_reminder_context(reminder, opener)
    # Only the back-and-forth is trimmed; the reason for the call stays pinned at the front.
    assert h.session.history == [
        {"role": "system", "content": note},
        {"role": "user", "content": "Q2"},
        {"role": "assistant", "content": "A2"},
    ]
    assert brain.reply_calls[1][0][0] == {"role": "system", "content": note}


EMAIL_RECORD = {
    "message_id": "<abc123@example.com>",
    "mailbox": "Work",
    "sender": "Ali Khan <ali@example.com>",
    "subject": "Dinner tonight?",
    "date": "Tue, 29 Dec 2026 18:00:00 +0500",
    "important": True,
    "summary": "Ali asked if you are free for dinner tonight.",
}
EMAIL_OPENER = "Hey Owner, Ali emailed about dinner tonight."


async def test_outbound_email_call_starts_with_the_exact_email_note():
    settings = fast_settings()
    opener = EMAIL_OPENER
    reply = "It was Ali Khan, asking if you are free for dinner tonight."
    tts = FakeTTS(seconds=0.25, tags={opener: TAG_GREETING, reply: TAG_REPLY})
    brain = FakeBrain(transcripts=["who sent it?"], replies=[reply])
    record = dict(EMAIL_RECORD)
    h = Harness(
        settings, brain, tts, direction="outbound", initial_message=opener, email_context=record
    )
    await h.start()
    assert await h.wait_listening()
    assert tts.calls == [opener]  # the LLM-written opener is spoken first via TTS

    expected_note = (
        "You placed this outbound call because an important email just arrived in Owner's Work mailbox. "
        "It is from Ali Khan <ali@example.com>, subject 'Dinner tonight?', message ID <abc123@example.com>. "
        "Summary: Ali asked if you are free for dinner tonight. "
        f"You already opened the call by saying: '{opener}'. "
        "If Owner asks who sent it, tell him the sender and the summary; if he asks you to reply, compose the "
        "email with send_email from the Work mailbox and pass in_reply_to as the message ID <abc123@example.com>."
    )
    assert outbound_email_context(record, opener) == expected_note
    assert h.session.history == [
        {"role": "system", "content": expected_note},
        {"role": "assistant", "content": opener},
    ]

    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()

    history_for_reply, text_for_reply = brain.reply_calls[0]
    assert text_for_reply == "who sent it?"
    # The model sees the email details, the Message-ID and the opener before the caller's question.
    assert history_for_reply == [
        {"role": "system", "content": expected_note},
        {"role": "assistant", "content": opener},
    ]
    assert h.session.history == [
        {"role": "system", "content": expected_note},
        {"role": "assistant", "content": opener},
        {"role": "user", "content": "who sent it?"},
        {"role": "assistant", "content": reply},
    ]
    assert h.session.transcript == [("who sent it?", reply)]
    assert brain.memory_contexts == [""]  # the email context lives in history, not in memories


async def test_outbound_email_note_survives_history_trimming_and_wins_over_reminder():
    settings = fast_settings(MAX_HISTORY_MESSAGES="2")
    opener = EMAIL_OPENER
    tts = FakeTTS(seconds=0.2, tags={opener: TAG_GREETING, "A1": TAG_REPLY, "A2": TAG_REPLY_2})
    brain = FakeBrain(transcripts=["Q1", "Q2"], replies=["A1", "A2"])
    h = Harness(
        settings, brain, tts, direction="outbound", initial_message=opener,
        reminder_message="take your medicine",  # must not override the email note
        email_context=dict(EMAIL_RECORD),
    )
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)
    assert await h.wait_listening()
    await h.stop()

    note = outbound_email_context(EMAIL_RECORD, opener)
    # Only the back-and-forth is trimmed; the email reason for the call stays pinned at the front.
    assert h.session.history == [
        {"role": "system", "content": note},
        {"role": "user", "content": "Q2"},
        {"role": "assistant", "content": "A2"},
    ]
    assert brain.reply_calls[1][0][0] == {"role": "system", "content": note}
    assert "Reminder" not in note and "message ID <abc123@example.com>" in note


async def test_outbound_email_context_cleans_whitespace_and_falls_back_on_missing_fields():
    record = {
        "mailbox": "  Work\n Mailbox ",
        "sender": "Ali   Khan",
        "subject": "Dinner\t tonight?",
        "message_id": " <id@example.com> ",
        "summary": "Ali asked   about dinner.",
    }
    note = outbound_email_context(record, "  Hey   Owner,   check your mail.\n")
    assert "in Owner's Work Mailbox mailbox." in note
    assert "It is from Ali Khan, subject 'Dinner tonight?', message ID <id@example.com>." in note
    assert "Summary: Ali asked about dinner." in note
    assert "You already opened the call by saying: 'Hey Owner, check your mail.'." in note
    assert "send_email from the Work Mailbox mailbox and pass in_reply_to as the message ID <id@example.com>" in note

    sparse = outbound_email_context({}, "")
    assert "in Owner's inbox mailbox." in sparse
    assert "It is from unknown sender, subject '(no subject)', message ID unknown." in sparse
    assert outbound_email_context("not a dict", None).startswith("You placed this outbound call")


async def test_outbound_context_uses_configured_owner_name():
    settings = fast_settings(OWNER_NAME="Ada Lovelace")
    reminder = "take your medicine"
    opener = "Hey Ada, just a quick nudge."
    tts = FakeTTS(seconds=0.2, tags={opener: TAG_GREETING})
    brain = FakeBrain()
    h = Harness(
        settings, brain, tts, direction="outbound", initial_message=opener, reminder_message=reminder
    )
    await h.start()
    assert await h.wait_listening()
    await h.stop()
    expected = (
        "You placed this outbound call to remind Ada Lovelace about: 'take your medicine'. "
        "You already opened the call by saying: 'Hey Ada, just a quick nudge.'."
    )
    assert h.session.history[0] == {"role": "system", "content": expected}
    assert outbound_reminder_context(reminder, opener, "  Ada   Lovelace ") == expected
    assert "Ada Lovelace's Work mailbox." in outbound_email_context(EMAIL_RECORD, opener, "Ada Lovelace")
    assert "If Ada Lovelace asks who sent it" in outbound_email_context(EMAIL_RECORD, opener, "Ada Lovelace")
    # Blank names fall back to the generic persona.
    assert outbound_reminder_context(reminder, opener, "   ") == outbound_reminder_context(reminder, opener)


async def test_inbound_greeting_is_not_treated_as_an_outbound_opener():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, "Hello, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["hello"], replies=["Hello, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert h.session.history == []
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    await h.stop()
    assert brain.reply_calls[0][0] == []
    assert brain.memory_contexts == [""]


async def test_stop_during_thinking_does_not_speak():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.25, tags={GREETING_TEXT: TAG_GREETING, "Too late, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["hello"], replies=["Too late, sir."], reply_delay=0.5)
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    assert await wait_until(lambda: h.frames_played(TAG_GREETING) >= 11, 3.0)
    await h.say(speech(0.3))
    assert await wait_until(lambda: h.session.state == STATE_THINKING, 3.0)
    h.session.request_stop()
    await asyncio.wait_for(h.task, 3.0)
    assert h.session.state == STATE_ENDED
    assert TAG_REPLY not in h.tags()
    assert h.session.history == []
    await h.stop()


async def test_timed_out_limit_on_unit_clock():
    settings = fast_settings(MAX_CALL_MINUTES="30")
    clock = {"now": 0.0}
    h = Harness(settings, FakeBrain(), FakeTTS(tags={GREETING_TEXT: TAG_GREETING}), clock=lambda: clock["now"])
    assert h.session.elapsed == 0.0
    clock["now"] = 10.0
    # elapsed stays 0 until the session has started
    assert h.session.elapsed == 0.0


# --------------------------------------------------------------------------- memory + TTS safety
async def test_memories_are_loaded_at_call_start_and_passed_to_brain():
    from app import memory as memory_module

    memory_module.save_memory("The caller's favourite tea is cardamom chai.")
    settings = fast_settings()
    tts = FakeTTS(
        seconds=0.2,
        tags={GREETING_TEXT: TAG_GREETING, "First answer.": TAG_REPLY, "Second answer.": TAG_REPLY_2},
    )
    brain = FakeBrain(transcripts=["first question", "second question"], replies=["First answer.", "Second answer."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()

    # Saved mid-call: it belongs to the next call, because memories are read once at call start.
    memory_module.save_memory("The caller works night shifts.")
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)
    await h.stop()

    assert len(brain.memory_contexts) == 2
    first, second = brain.memory_contexts
    assert first == second
    assert "THINGS YOU REMEMBER ABOUT THE CALLER FROM PREVIOUS CALLS" in first
    assert "- The caller's favourite tea is cardamom chai." in first
    assert "night shifts" not in first


async def test_call_without_memories_passes_an_empty_context():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.2, tags={"Hello, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["hello"], replies=["Hello, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    await h.stop()
    assert brain.memory_contexts == [""]


async def test_broken_memory_store_never_blocks_a_call(monkeypatch):
    import app.agent as agent_module

    def broken(*args, **kwargs):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(agent_module, "format_memories_for_prompt", broken)
    settings = fast_settings()
    tts = FakeTTS(seconds=0.2, tags={"Still here, sir.": TAG_REPLY})
    brain = FakeBrain(transcripts=["hello"], replies=["Still here, sir."])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    await h.stop()
    assert brain.memory_contexts == [""]
    assert h.session.state == STATE_ENDED


async def test_reply_is_sanitised_before_tts():
    settings = fast_settings()
    raw = "**Noted, sir.** [The details](https://example.com/x) are on your screen."
    cleaned = "Noted, sir. The details are on your screen."
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, cleaned: TAG_REPLY})
    brain = FakeBrain(transcripts=["open it"], replies=[raw])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    await h.stop()
    assert tts.calls == [GREETING_TEXT, cleaned]
    assert h.session.history[-1] == {"role": "assistant", "content": cleaned}


async def test_raw_json_reply_is_never_spoken():
    settings = fast_settings()
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, FALLBACK_REPLY: TAG_APOLOGY})
    brain = FakeBrain(transcripts=["status"], replies=['{"answer": "all good", "ok": true}'])
    h = Harness(settings, brain, tts)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_APOLOGY in h.tags(), 4.0)
    await h.stop()
    assert tts.calls == [GREETING_TEXT, FALLBACK_REPLY]
    assert all("{" not in line and "}" not in line for line in tts.calls)


# --------------------------------------------------------------------------- time-aware goodbyes
PKT = timezone(timedelta(hours=5))


def pkt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 29, hour, minute, tzinfo=PKT)


def test_farewell_reply_is_time_aware_in_asia_karachi():
    cases = [
        (pkt(5, 0), "Goodbye, sir. Have a good morning."),
        (pkt(8, 30), "Goodbye, sir. Have a good morning."),
        (pkt(11, 59), "Goodbye, sir. Have a good morning."),
        (pkt(12, 0), "Goodbye, sir. Have a good afternoon."),
        (pkt(16, 59), "Goodbye, sir. Have a good afternoon."),
        (pkt(17, 0), "Goodbye, sir. Good evening."),
        (pkt(20, 59), "Goodbye, sir. Good evening."),
        (pkt(21, 0), "Goodbye, sir. Good night."),
        (pkt(23, 59), "Goodbye, sir. Good night."),
        (pkt(0, 0), "Goodbye, sir. Good night."),
        (pkt(4, 59), "Goodbye, sir. Good night."),
    ]
    for moment, expected in cases:
        # Explicit Asia/Karachi.
        assert farewell_reply(moment, "Asia/Karachi") == expected
        # Default timezone is Asia/Karachi.
        assert farewell_reply(moment) == expected
        # The same instant expressed in UTC gives the same local answer.
        assert farewell_reply(moment.astimezone(timezone.utc), "Asia/Karachi") == expected


def test_farewell_reply_ignores_the_container_timezone_and_honours_local_timezone():
    # 14:00 UTC is 19:00 in Karachi (evening) but 14:00 in UTC (afternoon).
    instant = datetime(2026, 12, 29, 14, 0, tzinfo=timezone.utc)
    assert farewell_reply(instant) == "Goodbye, sir. Good evening."
    assert farewell_reply(instant, "UTC") == "Goodbye, sir. Have a good afternoon."
    assert farewell_reply(instant, "UTC+5") == "Goodbye, sir. Good evening."
    # A naive datetime is treated as UTC.
    assert farewell_reply(datetime(2026, 12, 29, 14, 0), "UTC+5") == "Goodbye, sir. Good evening."
    # Unknown zones fall back to Asia/Karachi (UTC+5) instead of crashing.
    assert farewell_reply(instant, "Not/A_Zone") == "Goodbye, sir. Good evening."
    assert resolve_local_timezone("Asia/Karachi").utcoffset(instant) == timedelta(hours=5)
    assert resolve_local_timezone("UTC+2").utcoffset(instant) == timedelta(hours=2)
    assert resolve_local_timezone("UTC-3:30").utcoffset(instant) == timedelta(hours=-3, minutes=-30)


def test_is_goodbye_matches_farewell_utterances_only():
    for text in (
        "bye",
        "Bye.",
        "goodbye",
        "Good bye!",
        "goodbye jarvis",
        "okay, bye",
        "see you",
        "See you later, JARVIS.",
        "hang up",
        "please hang up now",
        "bye bye",
        "thanks, goodbye",
    ):
        assert is_goodbye(text) is True, text
    for text in (
        "",
        "hello",
        "good morning",
        "don't hang up",
        "do not hang up",
        "why did you hang up",
        "what time is it",
        "can you say goodbye to Ali for me",
        "remind me to call Ali later",
    ):
        assert is_goodbye(text) is False, text


async def test_goodbye_gets_a_time_aware_farewell_without_calling_groq():
    settings = fast_settings()
    expected = "Goodbye, sir. Good evening."  # 19:00 PKT
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, expected: TAG_REPLY})
    brain = FakeBrain(transcripts=["okay, goodbye"], replies=["This reply must never be used."])
    h = Harness(settings, brain, tts, wall_clock=lambda: pkt(19, 15).astimezone(timezone.utc))
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    assert await h.wait_listening()
    assert brain.transcribe_calls  # the caller was still transcribed
    assert brain.reply_calls == []  # no Groq chat call was spent on the goodbye
    assert tts.calls == [GREETING_TEXT, expected]
    assert h.session.history[-2:] == [
        {"role": "user", "content": "okay, goodbye"},
        {"role": "assistant", "content": expected},
    ]

    # A follow-up question still goes to the brain as usual (the unused goodbye reply was never
    # requested, so the brain's reply queue still starts with it).
    assert brain.replies == ["This reply must never be used."]
    brain.replies = ["It is 7:15 PM, sir."]
    tts.tags["It is 7:15 PM, sir."] = TAG_REPLY_2
    brain.transcripts.append("what time is it?")
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY_2 in h.tags(), 4.0)
    await h.stop()
    assert len(brain.reply_calls) == 1 and brain.reply_calls[0][1] == "what time is it?"


@pytest.mark.parametrize(
    ("local_timezone", "moment", "expected"),
    [
        ("Asia/Karachi", pkt(8, 0), "Goodbye, sir. Have a good morning."),
        ("Asia/Karachi", pkt(13, 0), "Goodbye, sir. Have a good afternoon."),
        ("Asia/Karachi", pkt(18, 0), "Goodbye, sir. Good evening."),
        ("Asia/Karachi", pkt(23, 0), "Goodbye, sir. Good night."),
        ("UTC", datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc), "Goodbye, sir. Have a good morning."),
    ],
)
async def test_goodbye_uses_local_timezone_setting(local_timezone, moment, expected):
    settings = fast_settings(LOCAL_TIMEZONE=local_timezone)
    tts = FakeTTS(seconds=0.2, tags={GREETING_TEXT: TAG_GREETING, expected: TAG_REPLY})
    brain = FakeBrain(transcripts=["bye"], replies=["unused"])
    h = Harness(settings, brain, tts, wall_clock=lambda: moment)
    await h.start()
    assert await h.wait_listening()
    await h.say(speech(0.3))
    assert await wait_until(lambda: TAG_REPLY in h.tags(), 4.0)
    await h.stop()
    assert brain.reply_calls == []
    assert tts.calls == [GREETING_TEXT, expected]
