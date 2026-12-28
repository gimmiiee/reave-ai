"""Loopback SIP peer used only for container self-tests (see loopback_agent.py).

It behaves like a minimal Linphone phone: either it calls the agent ("call" mode) or it
waits for the agent's call and answers ("answer" mode). Then it listens for the agent's
greeting tone (440 Hz), sends a loud 300 Hz "utterance" and waits for the reply tone (880 Hz).
"""

from __future__ import annotations

import array
import gc
import math
import sys
import threading
import time

import pjsua2 as pj

SR = 16000
FRAME = 640
PEER_PORT = 5071
MAX_RX = 3_000_000


def tone(seconds: float, freq: float, amplitude: float = 8000.0) -> bytes:
    count = int(seconds * SR)
    return array.array("h", [int(amplitude * math.sin(2 * math.pi * freq * i / SR)) for i in range(count)]).tobytes()


def tone_energy(pcm: bytes, freq: float) -> float:
    """Approximate RMS amplitude of the given frequency component (Goertzel)."""
    if len(pcm) < 4:
        return 0.0
    if len(pcm) % 2:
        pcm = pcm[:-1]
    samples = array.array("h")
    samples.frombytes(pcm)
    count = len(samples)
    k = int(0.5 + count * freq / SR)
    w = 2 * math.pi * k / count
    coeff = 2 * math.cos(w)
    s1 = s2 = 0.0
    for value in samples:
        s0 = value + coeff * s1 - s2
        s2 = s1
        s1 = s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return math.sqrt(max(power, 0.0)) * 2.0 / count


class LoopBridge:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tx = bytearray()
        self.tx_off = 0
        self.rx = bytearray()

    def pull(self, n: int) -> bytes:
        with self.lock:
            out = bytes(n)
            if self.tx_off < len(self.tx):
                chunk = bytes(self.tx[self.tx_off:self.tx_off + n])
                out = chunk + bytes(n - len(chunk))
                self.tx_off += len(chunk)
            return out

    def push(self, frame: bytes) -> None:
        with self.lock:
            self.rx += frame
            if len(self.rx) > MAX_RX:
                del self.rx[:len(self.rx) - MAX_RX]

    def snapshot(self) -> bytes:
        with self.lock:
            return bytes(self.rx)

    def play(self, pcm: bytes) -> None:
        with self.lock:
            self.tx = bytearray(pcm)
            self.tx_off = 0


class PeerPort(pj.AudioMediaPort):
    def __init__(self, bridge: LoopBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def onFrameRequested(self, frame) -> None:
        data = self._bridge.pull(FRAME)
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf.resize(FRAME)
        frame.buf[0:FRAME] = data

    def onFrameReceived(self, frame) -> None:
        size = int(frame.size)
        if size > 0:
            self._bridge.push(bytes(frame.buf[0:size]))


class PeerCall(pj.Call):
    def __init__(self, acc, call_id: int) -> None:
        super().__init__(acc, call_id)
        self._acc = acc
        self.bridge = LoopBridge()
        self.port = None
        self.state = None
        self.ended = False
        self.status = 0

    def onCallState(self, prm) -> None:
        try:
            info = self.getInfo()
        except pj.Error:
            return
        self.state = info.state
        self.status = info.lastStatusCode
        if info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            self.ended = True
            print(f"PEER call disconnected ({info.lastStatusCode} {info.lastReason})", flush=True)

    def onCallMediaState(self, prm) -> None:
        info = self.getInfo()
        for media in info.media:
            if media.type == pj.PJMEDIA_TYPE_AUDIO and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE and self.port is None:
                call_audio = self.getAudioMedia(media.index)
                fmt = pj.MediaFormatAudio()
                fmt.type = pj.PJMEDIA_TYPE_AUDIO
                fmt.clockRate = 16000
                fmt.channelCount = 1
                fmt.bitsPerSample = 16
                fmt.frameTimeUsec = 20000
                port = PeerPort(self.bridge)
                port.createPort("peer-port", fmt)
                port.startTransmit(call_audio)
                call_audio.startTransmit(port)
                self.port = port


class PeerAccount(pj.Account):
    def __init__(self) -> None:
        super().__init__()
        self.incoming = None
        self.auto_answer = False

    def onIncomingCall(self, prm) -> None:
        call = PeerCall(self, prm.callId)
        self.incoming = call
        print("PEER incoming call", flush=True)
        if self.auto_answer:
            op = pj.CallOpParam()
            op.statusCode = 200
            op.reason = "OK"
            call.answer(op)


def wait_for(predicate, timeout: float, label: str) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    print(f"PEER TIMEOUT waiting for {label}", flush=True)
    return False


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "call"
    target = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else "sip:jarvis@127.0.0.1:5070"
    ok = True

    ep = pj.Endpoint()
    cfg = pj.EpConfig()
    cfg.logConfig.level = 2
    cfg.logConfig.consoleLevel = 1
    cfg.uaConfig.userAgent = "JarvisLoopPeer/1.0"
    cfg.uaConfig.maxCalls = 2
    cfg.medConfig.noVad = True
    cfg.medConfig.clockRate = 16000
    cfg.medConfig.sndClockRate = 16000
    cfg.medConfig.channelCount = 1
    ep.libCreate()
    ep.libInit(cfg)
    ep.audDevManager().setNullDev()
    tp = pj.TransportConfig()
    tp.port = PEER_PORT
    tp.boundAddress = "127.0.0.1"
    ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, tp)
    ep.libStart()

    acc = PeerAccount()
    acfg = pj.AccountConfig()
    acfg.idUri = f"sip:owner@127.0.0.1:{PEER_PORT}"
    acfg.regConfig.registerOnAdd = False
    acc.create(acfg)

    call = None
    if mode == "call":
        call = PeerCall(acc, pj.PJSUA_INVALID_ID)
        op = pj.CallOpParam(True)
        op.opt.audioCount = 1
        op.opt.videoCount = 0
        call.makeCall(target, op)
        print(f"PEER calling {target}", flush=True)
    else:
        acc.auto_answer = True
        print("PEER waiting for the agent's call", flush=True)
    print("PEER READY", flush=True)

    # 1. wait for the call and its audio port
    def connected() -> bool:
        if mode == "call":
            return call is not None and call.port is not None
        return acc.incoming is not None and acc.incoming.port is not None

    ok &= wait_for(connected, 20.0, "connected call")
    if not ok:
        print("PEER RESULT ok=False", flush=True)
        return 1
    call = call if mode == "call" else acc.incoming
    print("PEER CONNECTED", flush=True)

    # 2. listen for the agent's first tone (440 Hz)
    def heard_greeting() -> bool:
        rx = call.bridge.snapshot()
        recent = rx[-SR * 2:]  # last two seconds of samples
        return len(rx) > SR and tone_energy(recent, 440.0) > 1500.0

    ok &= wait_for(heard_greeting, 12.0, "agent greeting audio")
    rx = call.bridge.snapshot()
    print(f"PEER GREETING_AUDIO bytes={len(rx)} hz440={tone_energy(rx[-SR * 2:], 440.0):.0f} hz880={tone_energy(rx[-SR * 2:], 880.0):.0f}", flush=True)
    if not ok:
        print("PEER RESULT ok=False", flush=True)
        return 1

    # 3. send one "utterance": 1 s of 300 Hz followed by 0.6 s of silence
    call.bridge.play(tone(1.0, 300.0) + bytes(FRAME) * 30)
    print("PEER SENT_UTTERANCE", flush=True)

    # 4. wait for the reply tone (880 Hz)
    def heard_reply() -> bool:
        rx_now = call.bridge.snapshot()
        return tone_energy(rx_now[-SR:], 880.0) > 1500.0

    heard = wait_for(heard_reply, 15.0, "agent reply audio")
    ok &= heard
    rx = call.bridge.snapshot()
    print(f"PEER REPLY_AUDIO bytes={len(rx)} hz880={tone_energy(rx[-SR:], 880.0):.0f} heard={heard}", flush=True)

    # 5. hang up
    try:
        op = pj.CallOpParam()
        op.statusCode = 0
        call.hangup(op)
    except pj.Error as exc:
        print("PEER hangup error", exc, flush=True)
    ended = wait_for(lambda: call.ended, 5.0, "disconnect after hangup")
    ok &= ended
    print(f"PEER HANGUP ended={ended}", flush=True)

    # 6. clean teardown: the pjsua2 Call wrapper must be gone before libDestroy(),
    # otherwise its C++ destructor touches an already-recycled call id at interpreter exit.
    port = call.port
    call.port = None
    acc.incoming = None
    print(f"PEER RESULT ok={ok}", flush=True)
    del port
    del call
    del acc
    gc.collect()
    time.sleep(0.4)
    ep.libDestroy()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
