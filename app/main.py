"""Entry point: python -m app.main"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import sys

import httpx
import uvicorn

from . import __version__, memory
from .agent import CallSession
from .brain import JarvisBrain
from .config import ConfigError, Settings, load_settings
from .devices import DeviceHub
from .email_watcher import EmailWatcher, parse_email_accounts
from .reminders import ReminderScheduler
from .server import create_app
from .sip_client import SipClient
from .tts import STARTUP_PHRASES, FishTTS, PhraseCache

logger = logging.getLogger("jarvis")


def _configure_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run(settings: Settings) -> None:
    loop = asyncio.get_running_loop()
    data_dir = settings.data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Data directory %s is not writable (%s); phrase cache will stay in memory.", data_dir, exc)

    # One-time repair: replace any memory saved with the old "Rilman" mishearing of the caller's name.
    try:
        replaced = memory.replace_legacy_name_memories(owner_name=settings.owner_name)
    except Exception:
        logger.exception("Long-term memory startup cleanup failed; continuing without it")
    else:
        if replaced:
            logger.info("Replaced %d legacy memory fact(s) mentioning 'Rilman' with the canonical name fact", replaced)

    http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
    # Outbound-polling phone bridge: the phone (termux/jarvis-device.sh) polls /device/poll.
    device_hub = DeviceHub(token=settings.device_token)
    brain = JarvisBrain(
        groq_api_key=settings.groq_api_key,
        chat_model=settings.groq_chat_model,
        fallback_models=settings.groq_fallback_models,
        stt_model=settings.groq_stt_model,
        stt_language=settings.stt_language,
        owner_name=settings.owner_name,
        gemini_api_key=settings.gemini_api_key,
        gemini_base_url=settings.gemini_base_url,
        pc_bridge_url=settings.pc_bridge_url,
        pc_bridge_token=settings.pc_bridge_token,
        device_hub=device_hub,
        client=http,
    )
    tts = FishTTS(
        api_key=settings.fish_api_key,
        voice_id=settings.fish_voice_id,
        model=settings.fish_model,
        audio_format=settings.fish_format,
        ffmpeg_bin=settings.ffmpeg_bin,
        client=http,
    )
    # The greeting follows GREETING (default matches STARTUP_PHRASES["greeting"]); fillers are fixed.
    phrases = PhraseCache(tts, data_dir, {**STARTUP_PHRASES, "greeting": settings.greeting})
    try:
        ready = await phrases.warm()
    except Exception:  # pragma: no cover - warm() never raises, this is belt and braces
        logger.exception("Phrase pre-caching failed unexpectedly")
        ready = []
    if len(ready) < len(STARTUP_PHRASES):
        logger.warning(
            "Only %d of %d startup phrases are cached; replies still work, but the instant "
            "greeting and 'Yes, sir.' / 'One moment, sir.' reactions may be missing.",
            len(ready), len(STARTUP_PHRASES),
        )

    def session_factory(
        *,
        bridge,
        direction: str,
        initial_message: str,
        reminder_message: str = "",
        email_context: dict | None = None,
        on_hangup,
    ) -> CallSession:
        return CallSession(
            settings=settings,
            brain=brain,
            tts=tts,
            phrases=phrases,
            bridge=bridge,
            direction=direction,
            initial_message=initial_message,
            reminder_message=reminder_message,
            email_context=email_context,
            on_hangup=on_hangup,
        )

    def on_event(kind: str, payload: dict) -> None:
        logger.debug("SIP event %s %s", kind, payload)

    sip = SipClient(settings, session_factory=session_factory, loop=loop, on_event=on_event)
    app = create_app(settings=settings, client=sip, brain=brain, http_client=http, device_hub=device_hub)
    config = uvicorn.Config(
        app,
        host=settings.http_host,
        port=settings.http_port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=8,
    )
    server = uvicorn.Server(config)

    sip.start()
    # DM reminders go to the first configured owner ID, matching InstagramWebhook._capture_guest_lead.
    owner_dm_id = next(
        (part.strip() for part in str(settings.ig_allowed_sender_id or "").split(",") if part.strip()), ""
    )
    instagram = getattr(app.state, "instagram", None)
    send_dm = None
    if instagram is not None and owner_dm_id:
        send_dm = functools.partial(instagram.send_message, owner_dm_id)
    reminders = ReminderScheduler(settings=settings, sip=sip, brain=brain, send_dm=send_dm)
    reminders.start()
    email_accounts = parse_email_accounts()
    email_watcher = EmailWatcher(settings=settings, sip=sip, brain=brain, accounts=email_accounts)
    email_watcher.start()
    if email_accounts:
        logger.info(
            "Email monitoring active for %d mailbox(es): %s (checking every %g s)",
            len(email_accounts), ", ".join(account.name for account in email_accounts), email_watcher.interval,
        )
    else:
        logger.info("Email monitoring is off: set EMAIL_ACCOUNTS_JSON to enable it")
    logger.info(
        "HTTP trigger listening on http://%s:%s (reminder and email calls will ring %s)",
        settings.http_host, settings.http_port, settings.target_sip_uri,
    )
    if settings.ig_enabled:
        logger.info(
            "Instagram DM webhook enabled at /webhook/instagram%s",
            " (restricted to one sender)" if settings.ig_allowed_sender_id else "",
        )
    else:
        logger.info("Instagram DM webhook is off: set IG_ACCESS_TOKEN and IG_VERIFY_TOKEN to enable it")
    if settings.device_enabled:
        logger.info("Phone device bridge enabled at /device/poll (Termux music control)")
    else:
        logger.info("Phone device bridge is off: set DEVICE_TOKEN to enable the Termux music script")
    try:
        await server.serve()
    finally:
        logger.info("Shutting down...")
        try:
            await email_watcher.stop()
        except Exception:
            logger.exception("Error while stopping the email watcher")
        try:
            await reminders.stop()
        except Exception:
            logger.exception("Error while stopping the reminder scheduler")
        try:
            await asyncio.to_thread(sip.stop, 10.0)
        except Exception:
            logger.exception("Error while stopping the SIP client")
        await http.aclose()
        logger.info("Goodbye.")


def main() -> int:
    _configure_logging()
    logger.info("JARVIS SIP voice agent %s", __version__)
    try:
        settings = load_settings()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        logger.error("Copy .env.example to .env and fill in the required values (see README.md).")
        return 2
    logger.info("Config: %s", settings.describe())
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
