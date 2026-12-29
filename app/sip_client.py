"""pjsua2 wrapper: registers to the SIP account, places/answers calls and bridges call audio.

Everything pjsua2-related lives in this module so the rest of the agent can be unit-tested without
the native library. One dedicated worker thread owns the Endpoint; PJSIP callbacks run on PJSIP's
own threads and only ever hand work back to that worker through a command queue.

Audio never touches a sound card: the null audio device is selected and each call gets its own
AudioMediaPort wired to a thread-safe AudioBridge in both directions.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import queue
import threading
import time
import weakref
from typing import Any, Callable

import pjsua2 as pj

from .audio import FRAME_BYTES, AudioBridge

logger = logging.getLogger("jarvis.sip")

AGENT_USER_AGENT = "JARVIS-SIP-Agent/1.0"
REGISTER_TIMEOUT_SEC = 300
REGISTER_RETRY_SEC = 30
FIRST_RETRY_SEC = 5
MEDIA_RELEASE_DELAY_SEC = 0.2
PJSUA_BUSY_HERE = 486


class SipError(RuntimeError):
    """Raised for SIP problems that the caller (the HTTP API) should know about."""


class _BridgePort(pj.AudioMediaPort):
    """Audio port whose TX comes from the PlaybackBuffer and whose RX goes to the RxQueue."""

    def __init__(self, bridge: AudioBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def onFrameRequested(self, frame: Any) -> None:  # called from PJSIP's audio thread
        try:
            frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
            frame.buf.resize(FRAME_BYTES)
            frame.buf[0:FRAME_BYTES] = self._bridge.pull_tx(FRAME_BYTES)
        except Exception as exc:  # pragma: no cover - never let an exception cross into C++
            logger.debug("onFrameRequested failed: %s", exc)

    def onFrameReceived(self, frame: Any) -> None:  # called from PJSIP's audio thread
        try:
            size = int(frame.size)
            if size > 0:
                self._bridge.push_rx(bytes(frame.buf[0:size]))
        except Exception as exc:  # pragma: no cover - never let an exception cross into C++
            logger.debug("onFrameReceived failed: %s", exc)


class _Call(pj.Call):
    """One INVITE session (inbound or outbound) plus its audio port and conversation session."""

    def __init__(
        self,
        client: "SipClient",
        account: "_Account",
        call_id: int,
        direction: str,
        message: str = "",
        reminder: str = "",
        email_context: dict | None = None,
    ) -> None:
        super().__init__(account, call_id)
        self._client = client
        self._account = account  # keep the account wrapper alive as long as calls exist
        self.direction = direction
        self.message = message
        self.reminder = reminder  # original reminder text when this is a proactive reminder call
        # Triaged email record when this is an email-announcement call; None otherwise.
        self.email_context = dict(email_context) if isinstance(email_context, dict) else None
        self.bridge = AudioBridge()
        self.port: _BridgePort | None = None
        self.session: Any = None
        self.ended = False
        self.port_name = client._next_port_name()
        self.remote_uri = ""
        self.last_status = 0
        self.last_reason = ""
        logger.info("Created %s call (id=%s)", direction, call_id)

    # ------------------------------------------------------------------ pjsua2 callbacks
    def onCallState(self, prm: Any) -> None:
        try:
            info = self.getInfo()
        except pj.Error:
            info = None
        if info is None:
            if not self.ended:
                self.ended = True
                self._client._call_disconnected(self, self.last_status, self.last_reason)
            return
        state = info.state
        self.last_status = info.lastStatusCode
        self.last_reason = info.lastReason
        if info.remoteUri:
            self.remote_uri = info.remoteUri
        if state == pj.PJSIP_INV_STATE_CONFIRMED:
            logger.info("%s call connected: %s", self.direction, self.remote_uri or "?")
            self._client._call_confirmed(self)
        elif state == pj.PJSIP_INV_STATE_DISCONNECTED:
            if not self.ended:
                self.ended = True
                self._client._call_disconnected(self, self.last_status, self.last_reason)
        else:
            logger.debug("%s call state=%s (%s %s)", self.direction, info.stateText, self.last_status, self.last_reason)

    def onCallMediaState(self, prm: Any) -> None:
        if self.ended:
            return
        try:
            info = self.getInfo()
        except pj.Error:
            return
        for media in info.media:
            if media.type == pj.PJMEDIA_TYPE_AUDIO and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                self._connect_audio(int(media.index))
                break

    # ------------------------------------------------------------------ audio wiring
    def _connect_audio(self, media_index: int) -> None:
        if self.port is not None or self.ended:
            return
        try:
            call_audio = self.getAudioMedia(media_index)
            fmt = pj.MediaFormatAudio()
            fmt.type = pj.PJMEDIA_TYPE_AUDIO
            fmt.clockRate = 16000
            fmt.channelCount = 1
            fmt.bitsPerSample = 16
            fmt.frameTimeUsec = 20000
            port = _BridgePort(self.bridge)
            port.createPort(self.port_name, fmt)
            # port -> call (what JARVIS says), call -> port (what the caller says)
            port.startTransmit(call_audio)
            call_audio.startTransmit(port)
            self.port = port
            logger.info("Audio bridge connected for %s call (port id %s)", self.direction, port.getPortId())
        except pj.Error as exc:
            logger.error("Could not set up call audio: %s", exc)
            self.port = None

    def drop_port(self) -> None:
        """Release the AudioMediaPort (unregisters it from the conference bridge)."""
        port, self.port = self.port, None
        if port is not None:
            self.bridge.reset()
            del port
            gc.collect()


class _Account(pj.Account):
    def __init__(self, client: "SipClient") -> None:
        super().__init__()
        self._client = client

    def onRegState(self, prm: Any) -> None:
        self._client._registration_changed(int(prm.code), str(prm.reason), int(prm.expiration))

    def onIncomingCall(self, prm: Any) -> None:
        self._client._incoming_call(int(prm.callId))


class SipClient:
    """Owns the pjsua2 endpoint on a worker thread and runs CallSessions on the asyncio loop."""

    def __init__(
        self,
        settings: Any,
        *,
        session_factory: Callable[..., Any],
        loop: asyncio.AbstractEventLoop,
        on_event: Callable[[str, dict], None] | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._loop = loop
        self._on_event = on_event

        self._commands: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._registered = threading.Event()
        self._reg_info: dict[str, Any] = {"code": 0, "reason": "", "expiration": 0}
        self._startup_error: BaseException | None = None
        self._closing = False
        self._reserved = False  # an outbound call has been requested but not created yet
        self._port_seq = 0

        self._thread: threading.Thread | None = None
        self._ep: pj.Endpoint | None = None
        self._acc: _Account | None = None
        self._calls: list[_Call] = []
        self._current: _Call | None = None
        self._session: Any = None
        self._session_future: Any = None
        self._session_call: _Call | None = None

    # ------------------------------------------------------------------ public API (any thread)
    @property
    def registered(self) -> bool:
        return self._registered.is_set()

    @property
    def registration(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._reg_info)

    @property
    def call_active(self) -> bool:
        with self._lock:
            if self._reserved:
                return True
            call = self._current
            return call is not None and not call.ended

    @property
    def call_direction(self) -> str:
        with self._lock:
            call = self._current
            return call.direction if call is not None and not call.ended else ""

    def start(self) -> None:
        """Start the SIP worker thread. Registration begins automatically."""
        if self._thread is not None:
            return
        self._closing = False
        self._thread = threading.Thread(target=self._worker, name="jarvis-sip", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float = 20.0) -> bool:
        """Wait until the endpoint has been initialised (or failed to initialise)."""
        return self._ready.wait(timeout)

    def startup_error(self) -> BaseException | None:
        return self._startup_error

    def wait_registered(self, timeout: float = 0.0) -> bool:
        return self._registered.wait(timeout) if timeout > 0 else self.registered

    def place_call(
        self, uri: str, message: str = "", *, reminder: str = "", email_context: dict | None = None
    ) -> None:
        """Ask for an outbound call. Raises SipError when the agent cannot call right now.

        `message` is spoken as soon as the call connects. `reminder` is the original reminder text
        for a proactive reminder call, and `email_context` is the triaged email record for an
        email-announcement call, so the conversation can be told exactly why it called.
        """
        if self._closing or self._thread is None or not self._thread.is_alive():
            raise SipError("The SIP client is not running.")
        if not self.registered:
            raise SipError("The SIP account is not registered with the SIP provider yet.")
        with self._lock:
            current = self._current
            if self._reserved or (current is not None and not current.ended):
                raise SipError("Another call is already in progress.")
            self._reserved = True
        logger.info("Outbound call requested to %s", uri)
        self._commands.put(lambda: self._start_outbound(uri, message, reminder, email_context))

    def hangup(self) -> None:
        """Hang up the active call, if any."""
        with self._lock:
            call = self._current
        if call is not None and not call.ended:
            self._commands.put(lambda: self._hangup_call(call))

    def stop(self, timeout: float = 10.0) -> None:
        """Hang up, tear the endpoint down and join the worker thread."""
        if self._thread is None:
            return
        self._closing = True
        self._commands.put(lambda: None)  # wake the worker promptly
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():  # pragma: no cover - only on a wedged PJSIP thread
            logger.warning("SIP worker thread did not stop within %.1f s", timeout)
        self._thread = None

    # ------------------------------------------------------------------ worker thread
    def _next_port_name(self) -> str:
        with self._lock:
            self._port_seq += 1
            return f"jarvis-port-{self._port_seq}"

    def _emit(self, kind: str, **payload: Any) -> None:
        if self._on_event is not None:
            try:
                self._on_event(kind, payload)
            except Exception:  # pragma: no cover - observers must never break SIP handling
                logger.exception("on_event callback failed")

    def _worker(self) -> None:
        try:
            self._setup_endpoint()
        except BaseException as exc:  # noqa: BLE001 - report any init failure to waiting callers
            logger.exception("SIP endpoint failed to start")
            self._startup_error = exc
            self._ready.set()
            self._teardown_endpoint()
            return
        self._ready.set()
        while not self._closing:
            try:
                command = self._commands.get(timeout=0.2)
            except queue.Empty:
                continue
            if command is None:
                continue
            try:
                command()
            except Exception:  # pragma: no cover - keep the worker alive
                logger.exception("SIP worker command failed")
            command = None  # a queued lambda may hold the last Call wrapper; release it before shutdown
        self._shutdown()

    def _setup_endpoint(self) -> None:
        settings = self._settings
        ep = pj.Endpoint()
        cfg = pj.EpConfig()
        cfg.logConfig.level = 4
        cfg.logConfig.consoleLevel = 3
        cfg.logConfig.msgLogging = True
        cfg.uaConfig.userAgent = AGENT_USER_AGENT
        cfg.uaConfig.maxCalls = 4
        cfg.medConfig.noVad = True
        cfg.medConfig.clockRate = 16000
        cfg.medConfig.sndClockRate = 16000
        cfg.medConfig.channelCount = 1
        cfg.medConfig.audioFramePtime = 20
        cfg.medConfig.ecTailLen = 0
        ep.libCreate()
        self._ep = ep
        ep.libInit(cfg)
        ep.audDevManager().setNullDev()

        transport = pj.TransportConfig()
        transport.port = int(settings.sip_effective_port)
        if settings.sip_transport == "tls":
            transport.tlsConfig.verifyServer = bool(settings.sip_tls_verify)
            if settings.sip_tls_ca_file:
                transport.tlsConfig.CaListFile = settings.sip_tls_ca_file
        kind = {
            "tls": pj.PJSIP_TRANSPORT_TLS,
            "tcp": pj.PJSIP_TRANSPORT_TCP,
            "udp": pj.PJSIP_TRANSPORT_UDP,
        }[settings.sip_transport]
        transport_id = ep.transportCreate(kind, transport)
        logger.info(
            "SIP transport %s on port %s (transport id %s)",
            settings.sip_transport.upper(), transport.port, transport_id,
        )

        ep.libStart()

        account = _Account(self)
        acfg = pj.AccountConfig()
        acfg.idUri = settings.account_id_uri
        acfg.regConfig.registrarUri = settings.registrar_uri
        acfg.regConfig.registerOnAdd = True
        acfg.regConfig.timeoutSec = REGISTER_TIMEOUT_SEC
        acfg.regConfig.retryIntervalSec = REGISTER_RETRY_SEC
        acfg.regConfig.firstRetryIntervalSec = FIRST_RETRY_SEC
        acfg.sipConfig.transportId = transport_id
        acfg.sipConfig.authCreds.append(
            pj.AuthCredInfo("digest", "*", settings.sip_username, 0, settings.sip_password)
        )
        acfg.mediaConfig.srtpUse = pj.PJMEDIA_SRTP_DISABLED
        acfg.mediaConfig.srtpSecureSignaling = 0
        account.create(acfg)
        self._acc = account
        logger.info("SIP account created; registering %s via %s", settings.account_id_uri, settings.registrar_uri)

    # ------------------------------------------------------------------ registration
    def _registration_changed(self, code: int, reason: str, expiration: int) -> None:
        ok = 200 <= code < 300
        with self._lock:
            self._reg_info = {"code": code, "reason": reason, "expiration": expiration}
            if ok and expiration > 0:
                self._registered.set()
            else:
                self._registered.clear()
        if ok:
            logger.info("SIP registration active (%s %s, expires in %s s)", code, reason or "OK", expiration)
        else:
            logger.warning("SIP registration not active: %s %s", code, reason or "(no response)")
        self._emit("registration", code=code, reason=reason, expiration=expiration, registered=self.registered)

    # ------------------------------------------------------------------ call set-up
    def _incoming_call(self, call_id: int) -> None:
        with self._lock:
            current = self._current
            busy = self._closing or self._acc is None or (current is not None and not current.ended)
            call: _Call | None = None
            if not busy:
                call = _Call(self, self._acc, call_id, "inbound")  # type: ignore[arg-type]
                self._calls.append(call)
                self._current = call
        if busy or call is None:
            logger.info("Declining incoming call %s: busy or shutting down", call_id)
            self._decline_call(call_id)
            return
        logger.info("Incoming call (id=%s) from %s", call_id, "?")
        self._emit("call_ringing", direction="inbound", call_id=call_id)
        try:
            op = pj.CallOpParam()
            op.statusCode = 200
            op.reason = "OK"
            call.answer(op)
        except pj.Error as exc:
            logger.error("Could not answer incoming call: %s", exc)
            with self._lock:
                call.ended = True
                if self._current is call:
                    self._current = None
            self._schedule_media_release(call)

    def _decline_call(self, call_id: int) -> None:
        declined: _Call | None = None
        try:
            declined = _Call(self, self._acc, call_id, "declined")  # type: ignore[arg-type]
            op = pj.CallOpParam()
            op.statusCode = PJSUA_BUSY_HERE
            op.reason = "Busy Here"
            declined.hangup(op)
        except pj.Error as exc:
            logger.warning("Could not decline incoming call %s: %s", call_id, exc)
        if declined is not None:
            declined.ended = True
            with self._lock:
                self._calls.append(declined)
            self._schedule_media_release(declined)

    def _start_outbound(
        self, uri: str, message: str, reminder: str = "", email_context: dict | None = None
    ) -> None:
        with self._lock:
            self._reserved = False
            current = self._current
            if self._closing or self._acc is None or (current is not None and not current.ended):
                logger.warning("Ignoring outbound call request: agent is busy or shutting down")
                return
        call = _Call(
            self, self._acc, pj.PJSUA_INVALID_ID, "outbound", message=message, reminder=reminder,
            email_context=email_context,
        )
        with self._lock:
            self._calls.append(call)
            self._current = call
        op = pj.CallOpParam(True)
        op.opt.audioCount = 1
        op.opt.videoCount = 0
        try:
            call.makeCall(uri, op)
        except pj.Error as exc:
            logger.error("Could not call %s: %s", uri, exc)
            with self._lock:
                call.ended = True
                if self._current is call:
                    self._current = None
            self._schedule_media_release(call)
            return
        logger.info("Ringing %s", uri)
        self._emit("call_ringing", direction="outbound", uri=uri)

    # ------------------------------------------------------------------ call state (PJSIP threads)
    def _call_confirmed(self, call: _Call) -> None:
        self._emit("call_connected", direction=call.direction)
        self._commands.put(lambda: self._start_session(call))

    def _call_disconnected(self, call: _Call, code: int, reason: str) -> None:
        logger.info("%s call ended (status %s %s)", call.direction, code, reason or "")
        self._emit("call_ended", direction=call.direction, code=code, reason=reason)
        session = call.session
        if session is not None and self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(session.request_stop)
            except RuntimeError:
                pass
        self._schedule_media_release(call)
        self._commands.put(lambda: self._on_call_gone(call))

    def _on_call_gone(self, call: _Call) -> None:
        with self._lock:
            if self._current is call:
                self._current = None

    def _schedule_media_release(self, call: _Call) -> None:
        # Give PJSIP a moment to tear the call's media down before deleting our port.
        # Only a weak reference is captured: the _Call wrapper is owned by self._calls and must be
        # collectable before libDestroy(), or its C++ destructor aborts the interpreter at exit.
        call_ref = weakref.ref(call)
        timer = threading.Timer(
            MEDIA_RELEASE_DELAY_SEC, self._commands.put, args=(lambda: self._release_media(call_ref),)
        )
        timer.daemon = True
        timer.start()

    def _release_media(self, call_ref: "weakref.ref[_Call]") -> None:
        call = call_ref()
        if call is None:
            return
        try:
            call.drop_port()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Could not release the call's audio port")

    # ------------------------------------------------------------------ conversation sessions (worker thread)
    def _start_session(self, call: _Call) -> None:
        with self._lock:
            if call.ended or self._closing or self._current is not call:
                if not call.ended:
                    logger.warning("Not starting a conversation: the call is no longer current")
                    self._hangup_call(call)
                return
            if self._session is not None:
                logger.warning("Not starting a conversation: another session is still finishing")
                self._hangup_call(call)
                return
            try:
                session = self._session_factory(
                    bridge=call.bridge,
                    direction=call.direction,
                    initial_message=call.message,
                    reminder_message=call.reminder,
                    email_context=call.email_context,
                    on_hangup=self._hangup_callback(call),
                )
            except Exception:
                logger.exception("Could not create the conversation session")
                session = None
            self._session = session
            self._session_call = call
            call.session = session
            self._session_future = None
        if session is None:
            self._hangup_call(call)
            return
        logger.info("Starting the %s conversation", call.direction)
        try:
            self._session_future = asyncio.run_coroutine_threadsafe(self._run_session(session), self._loop)
        except RuntimeError:
            logger.warning("The event loop is closed; ending the call")
            with self._lock:
                self._session = None
                self._session_call = None
                call.session = None
            self._hangup_call(call)

    async def _run_session(self, session: Any) -> None:
        try:
            await session.run()
        finally:
            self._commands.put(lambda: self._session_finished(session))

    def _session_finished(self, session: Any) -> None:
        with self._lock:
            if self._session is session:
                self._session = None
                self._session_future = None
                self._session_call = None
        logger.info("Conversation finished")

    def _hangup_callback(self, call: _Call) -> Callable[[], None]:
        # Weak reference on purpose: the conversation session (and anything holding it) must never
        # keep the pjsua2 Call wrapper alive past libDestroy().
        call_ref = weakref.ref(call)

        def _request() -> None:
            target = call_ref()
            if target is None:
                return
            self._commands.put(lambda: self._hangup_call(target))

        return _request

    def _hangup_call(self, call: _Call) -> None:
        if call.ended:
            return
        try:
            op = pj.CallOpParam()
            op.statusCode = 0
            call.hangup(op)
        except pj.Error as exc:
            logger.warning("Hangup failed: %s", exc)

    # ------------------------------------------------------------------ shutdown (worker thread)
    def _shutdown(self) -> None:
        logger.info("Shutting down the SIP client")
        with self._lock:
            session = self._session
            current = self._current
        if session is not None and self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(session.request_stop)
            except RuntimeError:
                pass
        if current is not None and not current.ended:
            self._hangup_call(current)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not current.ended:
                time.sleep(0.05)
        future = self._session_future
        if future is not None:
            try:
                future.result(timeout=2.0)
            except Exception:
                pass
        # Drop every local reference to pjsua2 call wrappers: they must be garbage-collected
        # BEFORE libDestroy(), because a wrapper freed afterwards aborts the interpreter.
        session = None
        current = None
        future = None
        self._teardown_endpoint()

    def _teardown_endpoint(self) -> None:
        with self._lock:
            calls = list(self._calls)
            self._calls.clear()
            self._current = None
            self._session = None
            self._session_future = None
            self._session_call = None
        call = None
        for call in calls:
            try:
                call.drop_port()
            except Exception:  # pragma: no cover - defensive
                pass
            call.session = None
        # The loop variable and the local list must be released too, or the last wrapper survives
        # until this frame dies (after libDestroy) and its C++ destructor aborts the process.
        call = None
        calls.clear()
        calls = None
        self._acc = None
        # Drop queued commands (each lambda may pin a Call wrapper) before collecting.
        while True:
            try:
                self._commands.get_nowait()
            except queue.Empty:
                break
        gc.collect()
        gc.collect()
        time.sleep(0.3)
        ep, self._ep = self._ep, None
        if ep is not None:
            try:
                ep.libDestroy()
                logger.info("SIP endpoint destroyed cleanly")
            except Exception:  # pragma: no cover - only on a broken PJSIP state
                logger.exception("libDestroy failed")
