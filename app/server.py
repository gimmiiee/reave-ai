"""HTTP trigger API for the JARVIS SIP voice agent."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import __version__
from .devices import DeviceHub
from .instagram import InstagramWebhook, parse_direct_messages, verify_signature

logger = logging.getLogger("jarvis.server")

MAX_MESSAGE_CHARS = 1500


class CallRequest(BaseModel):
    message: str = Field(default="", description="What JARVIS should say when the call is answered.")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": code, "message": message})


def create_app(
    *, settings: Any, client: Any, brain: Any = None, http_client: Any = None, device_hub: Any = None
) -> FastAPI:
    """Build the FastAPI app.

    `client` is a SipClient-like object (None is tolerated for /health). `brain` and `http_client`
    are used by the optional Instagram DM webhook: the brain is the same JarvisBrain as SIP calls
    (so pc_bridge tools and the Groq fallback chain are shared) and the HTTP client is the shared
    httpx.AsyncClient used to call the Graph API. Both may be None; Instagram is inert then.
    `device_hub` is the shared DeviceHub for the outbound-polling phone bridge; when omitted a
    fresh hub is built from DEVICE_TOKEN (disabled when the token is blank).
    """
    app = FastAPI(
        title="JARVIS SIP Voice Agent",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.client = client
    app.state.brain = brain
    app.state.http_client = http_client
    app.state.instagram = InstagramWebhook(settings=settings, brain=brain, http_client=http_client)
    app.state.device_hub = device_hub if device_hub is not None else DeviceHub(token=getattr(settings, "device_token", ""))

    @app.get("/health")
    async def health() -> JSONResponse:
        sip = app.state.client
        if sip is None:
            return JSONResponse(status_code=503, content={"ok": False, "status": "starting", "version": __version__})
        registered = bool(sip.registered)
        payload = {
            "ok": True,
            "status": "ok" if registered else "waiting_for_registration",
            "version": __version__,
            "sip_registered": registered,
            "registration": sip.registration if hasattr(sip, "registration") else {},
            "call_active": bool(getattr(sip, "call_active", False)),
            "call_direction": getattr(sip, "call_direction", ""),
        }
        return JSONResponse(status_code=200, content=payload)

    @app.post("/call")
    async def call(request: Request, payload: CallRequest, x_trigger_secret: str = Header(default="")) -> JSONResponse:
        expected = str(app.state.settings.trigger_secret or "")
        if not expected or not x_trigger_secret or not hmac.compare_digest(x_trigger_secret.encode("utf-8"), expected.encode("utf-8")):
            logger.warning("Rejected /call request with a missing or wrong trigger secret")
            return _error(401, "unauthorized", "Missing or invalid X-Trigger-Secret header.")

        sip = app.state.client
        if sip is None:
            return _error(503, "unavailable", "The voice agent is still starting up.")
        if not sip.registered:
            return _error(503, "not_registered", "The SIP account is not registered with the SIP provider yet.")

        message = " ".join(str(payload.message or "").split())
        if not message:
            return _error(400, "empty_message", "The message field must not be empty.")
        if len(message) > MAX_MESSAGE_CHARS:
            return _error(400, "message_too_long", f"The message field must be at most {MAX_MESSAGE_CHARS} characters.")

        target = app.state.settings.user_sip_uri
        try:
            sip.place_call(target, message)
        except Exception as exc:
            name = type(exc).__name__
            if name == "SipError":
                low = str(exc).lower()
                if "progress" in low:
                    return _error(409, "busy", "Another call is already in progress.")
                return _error(503, "unavailable", str(exc))
            logger.exception("Unexpected error while placing a call")
            return _error(500, "internal_error", "The call could not be placed.")

        logger.info("Outbound call requested by /call (%d characters)", len(message))
        return JSONResponse(status_code=200, content={"ok": True, "status": "ringing", "calling": target})

    # ------------------------------------------------------------------ Instagram DM webhook
    @app.get("/webhook/instagram")
    async def instagram_verify(request: Request) -> Any:
        ig: InstagramWebhook = app.state.instagram
        if not ig.enabled:
            logger.warning("Instagram webhook verification refused: IG_ACCESS_TOKEN / IG_VERIFY_TOKEN are not set")
            return _error(403, "instagram_disabled", "Instagram integration is not configured.")
        params = request.query_params
        mode = params.get("hub.mode", "")
        token = params.get("hub.verify_token", "")
        challenge = params.get("hub.challenge", "")
        if not ig.verify(mode, token):
            logger.warning("Rejected Instagram webhook verification (bad hub.mode or verify token)")
            return _error(403, "verification_failed", "Instagram webhook verification failed.")
        logger.info("Instagram webhook verified")
        return PlainTextResponse(challenge, status_code=200)

    @app.post("/webhook/instagram")
    async def instagram_webhook(request: Request, background_tasks: BackgroundTasks) -> JSONResponse:
        ig: InstagramWebhook = app.state.instagram
        if not ig.enabled:
            logger.warning("Instagram webhook POST refused: IG_ACCESS_TOKEN / IG_VERIFY_TOKEN are not set")
            return _error(403, "instagram_disabled", "Instagram integration is not configured.")

        raw_body = await request.body()
        if ig.app_secret:
            signature = request.headers.get("X-Hub-Signature-256", "")
            if not verify_signature(ig.app_secret, raw_body, signature):
                logger.warning("Rejected Instagram webhook POST with a missing or invalid X-Hub-Signature-256")
                return _error(403, "invalid_signature", "Missing or invalid X-Hub-Signature-256 header.")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            logger.warning("Rejected Instagram webhook POST with an empty or invalid JSON body")
            return _error(400, "invalid_payload", "The request body must be JSON.")

        messages = parse_direct_messages(payload, allowed_sender_id=ig.allowed_sender_id)
        if not messages:
            # Echoes, reads, reactions, attachment-only events and other senders are acknowledged
            # with 200 so Meta does not keep retrying them.
            return JSONResponse(status_code=200, content={"ok": True, "status": "ignored"})
        if app.state.brain is None:
            logger.warning("Instagram DM received but the brain is not attached; ignoring it")
            return JSONResponse(status_code=200, content={"ok": True, "status": "ignored"})

        # Answer Meta immediately; the brain call (which may use pc_bridge) and the Graph API
        # reply happen after the response has been sent.
        background_tasks.add_task(ig.process, payload)
        logger.info("Instagram DM webhook accepted: %d message(s) queued", len(messages))
        return JSONResponse(status_code=200, content={"ok": True, "status": "accepted", "messages": len(messages)})

    # ------------------------------------------------------------------ phone device bridge (Termux)
    def _device_authorized(request: Request, header_token: str) -> bool:
        hub: DeviceHub = app.state.device_hub
        expected = str(getattr(hub, "token", "") or "")
        supplied = (header_token or "").strip()
        if not supplied:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        return bool(expected) and bool(supplied) and hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

    @app.get("/device/poll")
    async def device_poll(
        request: Request, device: str = "phone", wait: float = 25.0, x_device_token: str = Header(default="")
    ) -> JSONResponse:
        hub: DeviceHub = app.state.device_hub
        if not hub.enabled:
            return _error(403, "device_disabled", "The phone device bridge is not configured.")
        if not _device_authorized(request, x_device_token):
            logger.warning("Rejected /device/poll request with a missing or wrong device token")
            return _error(401, "unauthorized", "Missing or invalid device token.")
        command = await hub.poll(device, wait)
        return JSONResponse(status_code=200, content={"ok": True, "command": command})

    @app.post("/device/result")
    async def device_result(request: Request, x_device_token: str = Header(default="")) -> JSONResponse:
        hub: DeviceHub = app.state.device_hub
        if not hub.enabled:
            return _error(403, "device_disabled", "The phone device bridge is not configured.")
        if not _device_authorized(request, x_device_token):
            logger.warning("Rejected /device/result request with a missing or wrong device token")
            return _error(401, "unauthorized", "Missing or invalid device token.")
        try:
            payload = json.loads((await request.body()).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return _error(400, "invalid_payload", "The request body must be JSON.")
        if not isinstance(payload, dict):
            return _error(400, "invalid_payload", "The request body must be a JSON object.")
        accepted = hub.report(str(payload.get("id") or ""), bool(payload.get("ok")), str(payload.get("detail") or ""))
        return JSONResponse(status_code=200, content={"ok": True, "accepted": accepted})

    return app
