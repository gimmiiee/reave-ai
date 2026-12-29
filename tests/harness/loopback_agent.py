"""End-to-end loopback check for the real SipClient + CallSession inside the container.

Usage: python tests/harness/loopback_agent.py inbound|outbound

inbound  - the peer script calls the agent; the agent answers, speaks its greeting, hears the
           peer's 300 Hz "utterance", transcribes it (fake brain), speaks the 880 Hz reply.
outbound - the agent calls the peer (place_call); the peer answers; the agent speaks the initial
           message and then handles the peer's utterance like above.

No Groq/Fish/Internet access is needed: the brain and TTS are replaced with deterministic fakes
so the check exercises the pjsua2 endpoint, registration-less loopback SIP/RTP, the audio port
bridge, the CallSession turn loop and the clean teardown (libDestroy) on process exit.
"""

from __future__ import annotations

import array
import asyncio
import math
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.agent import CallSession, outbound_call_context  # noqa: E402
from app.config import Settings  # noqa: E402
from app.sip_client import SipClient  # noqa: E402

PEER_SCRIPT = os.path.join(HERE, "loopback_peer.py")
PEER_URI = "sip:owner@127.0.0.1:5071"
AGENT_URI = "sip:jarvis@127.0.0.1:5070"
GREETING = "Harness online."
INITIAL = "Sir, you have a new email from the bank."
REPLY = "Pong, sir."
SR = 16000


def tone(seconds: float, freq: float, amplitude: float = 8000.0) -> bytes:
    count = int(seconds * SR)
    return array.array("h", [int(amplitude * math.sin(2 * math.pi * freq * i / SR)) for i in range(count)]).tobytes()


class FakeTTS:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        if text in (GREETING, INITIAL):
            return tone(0.8, 440.0)
        return tone(0.6, 880.0)


class FakeBrain:
    def __init__(self) -> None:
        self.transcribe_calls: list[int] = []
        self.reply_calls: list[str] = []

    async def transcribe(self, pcm: bytes) -> str:
        self.transcribe_calls.append(len(pcm))
        return "hello jarvis"

    async def reply(self, history: list[dict], text: str, *, memory_context: str = "") -> str:
        self.reply_calls.append(text)
        return REPLY


class FakePhrases:
    def get(self, name: str) -> bytes | None:
        return None


def make_settings() -> Settings:
    env = {
        "SIP_DOMAIN": "127.0.0.1:5071",
        "SIP_USERNAME": "jarvis",
        "SIP_PASSWORD": "loopback-only",
        "USER_SIP_URI": PEER_URI,
        "SIP_TRANSPORT": "udp",
        "SIP_PORT": "5070",
        "SIP_REGISTRAR_URI": "sip:127.0.0.1:5071;transport=udp",
        "GROQ_API_KEY": "harness",
        "FISH_API_KEY": "harness",
        "TRIGGER_SECRET": "harness",
        "GREETING": GREETING,
        "ACK_ENABLED": "false",
        "BARGE_IN": "true",
        "VAD_SILENCE_MS": "400",
        "VAD_MIN_SPEECH_MS": "250",
        "MAX_CALL_MINUTES": "5",
    }
    return Settings.from_env(env)


async def wait(predicate, timeout: float, label: str) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    print(f"AGENT TIMEOUT waiting for {label}", flush=True)
    return False


async def run_scenario(mode: str) -> bool:
    loop = asyncio.get_running_loop()
    settings = make_settings()
    tts, brain, phrases = FakeTTS(), FakeBrain(), FakePhrases()
    box: dict = {}

    def session_factory(*, bridge, direction, initial_message, reminder_message="", email_context=None, on_hangup):
        session = CallSession(
            settings=settings, brain=brain, tts=tts, phrases=phrases, bridge=bridge,
            direction=direction, initial_message=initial_message, reminder_message=reminder_message,
            email_context=email_context, on_hangup=on_hangup,
        )
        box["session"] = session
        return session

    sip = SipClient(settings, session_factory=session_factory, loop=loop)
    sip.start()
    ok = True
    log_path = os.path.join("/tmp", f"peer-{mode}.log")
    log_file = open(log_path, "w", encoding="utf-8")
    peer = None
    try:
        if not sip.wait_ready(20.0):
            print("AGENT endpoint did not become ready", flush=True)
            return False
        if sip.startup_error() is not None:
            print(f"AGENT endpoint startup error: {sip.startup_error()!r}", flush=True)
            return False
        print("AGENT READY", flush=True)

        if mode == "inbound":
            peer = subprocess.Popen(
                [sys.executable, PEER_SCRIPT, "call", AGENT_URI],
                stdout=log_file, stderr=subprocess.STDOUT,
            )
            ok &= await wait(lambda: sip.call_active, 15.0, "incoming call")
            ok &= await wait(lambda: sip.call_direction == "inbound", 5.0, "inbound call direction")
        else:
            peer = subprocess.Popen(
                [sys.executable, PEER_SCRIPT, "answer"],
                stdout=log_file, stderr=subprocess.STDOUT,
            )
            await asyncio.sleep(1.5)  # let the peer open its transport
            # Harness only: there is no registrar on loopback, so pretend registration succeeded.
            sip._registered.set()
            sip.place_call(PEER_URI, INITIAL)
            ok &= await wait(lambda: sip.call_active, 5.0, "outbound call to start")

        ok &= await wait(lambda: len(tts.calls) >= 1, 15.0, "first line to be synthesised")
        print(f"AGENT FIRST_LINE={tts.calls[0] if tts.calls else None!r}", flush=True)
        ok &= await wait(lambda: REPLY in tts.calls, 25.0, "reply after the peer's utterance")
        print(f"AGENT TRANSCRIBE_CALLS={brain.transcribe_calls} REPLY_CALLS={brain.reply_calls}", flush=True)

        await asyncio.sleep(1.2)  # let the reply play out; the peer hangs up once it hears it
        ok &= await wait(lambda: not sip.call_active, 12.0, "call to end")
        ok &= await wait(lambda: sip._session is None, 5.0, "conversation cleanup")

        session = box.get("session")
        if session is None:
            print("AGENT no session was created", flush=True)
            ok = False
        else:
            expected_first = GREETING if mode == "inbound" else INITIAL
            expected_history = [
                {"role": "user", "content": "hello jarvis"},
                {"role": "assistant", "content": REPLY},
            ]
            if mode == "outbound":
                # Outbound calls start their history with the note about why we called and the opener.
                expected_history = [
                    {"role": "system", "content": outbound_call_context(INITIAL)},
                    {"role": "assistant", "content": INITIAL},
                    *expected_history,
                ]
            checks = {
                "first line": len(tts.calls) >= 2 and tts.calls[0] == expected_first and tts.calls[1] == REPLY,
                "direction": session.direction == mode,
                "transcript": brain.reply_calls == ["hello jarvis"],
                "history": session.history == expected_history,
                "session ended": session.state == "ended" and not session.active,
            }
            for name, passed in checks.items():
                print(f"AGENT CHECK {name}: {'ok' if passed else 'FAILED'}", flush=True)
                ok &= passed
    finally:
        if peer is not None:
            try:
                code = peer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                peer.terminate()
                code = peer.wait(timeout=5)
            print(f"AGENT PEER_EXIT={code}", flush=True)
            ok &= code == 0
        log_file.close()
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.startswith("PEER"):
                        print("  " + line.rstrip(), flush=True)
        except OSError:
            pass
        sip.stop(20.0)
        print("AGENT STOPPED", flush=True)
    return ok


def main() -> int:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    mode = sys.argv[1] if len(sys.argv) > 1 else "inbound"
    print(f"AGENT SCENARIO {mode}", flush=True)
    ok = asyncio.run(run_scenario(mode))
    print(f"AGENT RESULT mode={mode} ok={ok}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
