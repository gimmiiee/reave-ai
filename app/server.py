"""HTTP trigger API for the JARVIS SIP voice agent."""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__

logger = logging.getLogger("jarvis.server")

MAX_MESSAGE_CHARS = 1500


class CallRequest(BaseModel):
    message: str = Field(default="", description="What JARVIS should say when the call is answered.")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": code, "message": message})


def create_app(*, settings: Any, client: Any) -> FastAPI:
    """Build the FastAPI app. `client` is a SipClient-like object (None is tolerated for /health)."""
    app = FastAPI(
        title="JARVIS SIP Voice Agent",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.client = client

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

    return app
