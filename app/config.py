"""Environment-driven configuration for the JARVIS SIP voice agent."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from dotenv import load_dotenv

TRUTHY = {"1", "true", "yes", "on"}
FALSY = {"0", "false", "no", "off"}
TRANSPORTS = ("tls", "tcp", "udp")

# Startup phrases rendered once and kept in memory for instant reactions.
GREETING_TEXT = "JARVIS here, sir. How may I help?"
ACK_TEXT = "Yes, sir."
FILLER_TEXT = "One moment, sir."

# Fallback for proactive reminder calls when TARGET_SIP_URI is not set. Empty by design:
# Settings.from_env falls back to USER_SIP_URI, so no personal SIP address is hardcoded.
DEFAULT_TARGET_SIP_URI = ""

# Name used when the owner's name is not configured through OWNER_NAME.
DEFAULT_OWNER_NAME = "Owner"

# Default Fish Audio voice used when FISH_VOICE_ID is not set.
DEFAULT_FISH_VOICE_ID = "2a035e6978154969b6a90e88f599e982"

# Chat models tried in order when the primary GROQ_CHAT_MODEL is rate-limited (HTTP 429).
DEFAULT_GROQ_FALLBACK_MODELS = "openai/gpt-oss-120b,qwen/qwen3.8-27b"

# Google Gemini's OpenAI-compatible endpoint, used as a chat fallback when every Groq model is
# rate-limited. GEMINI_API_KEY enables it; GEMINI_BASE_URL overrides the endpoint.
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# Caller's local timezone for time-aware farewells (Asia/Karachi is a fixed UTC+5).
DEFAULT_LOCAL_TIMEZONE = "Asia/Karachi"


class ConfigError(RuntimeError):
    """Raised when required environment variables are missing or invalid."""


def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    if value is None:
        return default
    return value.strip()


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _env(env, name)
    if raw == "":
        return default
    low = raw.lower()
    if low in TRUTHY:
        return True
    if low in FALSY:
        return False
    raise ConfigError(f"{name} must be true or false.")


def _number(env, name, default, cast, lo, hi):
    raw = _env(env, name)
    if raw == "":
        return default
    try:
        value = cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number.") from None
    if not (lo <= value <= hi):
        raise ConfigError(f"{name} must be between {lo} and {hi}.")
    return value


def _model_chain(raw: str, primary: str) -> list[str]:
    """Parse a comma-separated model list, dropping blanks, duplicates and the primary model."""
    models: list[str] = []
    for item in str(raw or "").split(","):
        model = item.strip()
        if model and model != primary and model not in models:
            models.append(model)
    return models


def _normalize_sip_uri(value: str, domain: str) -> str:
    uri = value.strip()
    if not uri:
        return uri
    if not uri.lower().startswith(("sip:", "sips:")):
        uri = "sip:" + uri
    if "@" not in uri:
        uri = uri + "@" + domain
    return uri


@dataclass(frozen=True)
class Settings:
    # --- SIP account (sip.linphone.org) ---
    sip_domain: str
    sip_username: str
    sip_password: str = field(repr=False)
    user_sip_uri: str
    target_sip_uri: str = DEFAULT_TARGET_SIP_URI
    sip_transport: str = "tls"
    sip_port: int = 0
    sip_tls_ca_file: str = "/etc/ssl/certs/ca-certificates.crt"
    sip_tls_verify: bool = True
    sip_registrar_uri: str = ""

    # --- Caller / persona ---
    # Optional display name for the caller used in the speech-recognition hint and system prompt.
    owner_name: str = DEFAULT_OWNER_NAME

    # --- Groq (speech-to-text + chat) ---
    groq_api_key: str = field(default="", repr=False)
    groq_chat_model: str = "openai/gpt-oss-20b"
    # Live conversation fallbacks tried in order on HTTP 429 (never includes groq_chat_model).
    groq_fallback_models: list[str] = field(default_factory=list)
    groq_stt_model: str = "whisper-large-v3-turbo"
    groq_email_api_key: str = field(default="", repr=False)
    groq_email_model: str = "openai/gpt-oss-20b"
    stt_language: str = "en"

    # --- Optional: Google Gemini (OpenAI-compatible) chat fallback when Groq is rate-limited ---
    gemini_api_key: str = field(default="", repr=False)
    gemini_base_url: str = DEFAULT_GEMINI_BASE_URL

    # --- Fish Audio (text-to-speech) ---
    fish_api_key: str = field(default="", repr=False)
    fish_voice_id: str = DEFAULT_FISH_VOICE_ID
    fish_model: str = "s3-pro-free"
    fish_format: str = "wav"

    # --- Optional: Local PC Bridge on the user's Windows laptop ---
    pc_bridge_url: str = ""
    pc_bridge_token: str = field(default="", repr=False)

    # --- Optional: Phone device bridge (outbound-polling Termux script) ---
    # Shared secret the phone sends when polling /device/poll and posting /device/result.
    device_token: str = field(default="", repr=False)

    # --- Optional: Instagram DM webhook (Meta Messenger Platform / Graph API) ---
    # Permanent system-user token used to send DM replies. Never logged or returned by the API.
    ig_access_token: str = field(default="", repr=False)
    # Secret string Meta echoes back during GET /webhook/instagram verification.
    ig_verify_token: str = field(default="", repr=False)
    # Optional: when set, every POST must carry a valid X-Hub-Signature-256 HMAC of the raw body.
    ig_app_secret: str = field(default="", repr=False)
    # Optional: the only Instagram-scoped sender ID allowed to trigger JARVIS (and pc_bridge).
    ig_allowed_sender_id: str = ""
    # Optional company name used in the Instagram guest persona and lead alerts.
    company_name: str = ""

    # --- HTTP trigger API ---
    trigger_secret: str = field(default="", repr=False)
    http_host: str = "0.0.0.0"
    http_port: int = 8080

    # --- Voice behaviour ---
    greeting: str = GREETING_TEXT
    ack_enabled: bool = False
    ack_delay_s: float = 0.25
    filler_delay_s: float = 1.1
    barge_in: bool = True
    barge_in_ms: int = 600
    vad_silence_ms: int = 750
    vad_min_speech_ms: int = 250
    vad_max_utterance_s: float = 25.0
    vad_min_threshold_db: float = -46.0
    vad_noise_margin_db: float = 7.0
    max_call_minutes: float = 30.0
    max_history_messages: int = 12
    # IANA zone name (or UTC+5 style offset) used for time-aware goodbye replies.
    local_timezone: str = DEFAULT_LOCAL_TIMEZONE

    # --- Misc ---
    data_dir: Path = Path("./data")
    # Small JSON file where the email watcher keeps seen Message-IDs across restarts.
    email_state_path: Path = Path("./data/email_watcher_state.json")
    ffmpeg_bin: str = "ffmpeg"

    # ------------------------------------------------------------------ derived
    @property
    def pc_bridge_key(self) -> str:
        """Backward-compatible alias for pc_bridge_token (the older PC_BRIDGE_KEY name)."""
        return self.pc_bridge_token

    @property
    def device_enabled(self) -> bool:
        """Phone device bridge is active only when DEVICE_TOKEN is set."""
        return bool(self.device_token)

    @property
    def ig_enabled(self) -> bool:
        """Instagram DM webhook is active only when both the send token and verify token are set."""
        return bool(self.ig_access_token and self.ig_verify_token)

    @property
    def account_id_uri(self) -> str:
        return f"sip:{self.sip_username}@{self.sip_domain}"

    @property
    def registrar_uri(self) -> str:
        if self.sip_registrar_uri:
            return self.sip_registrar_uri
        return f"sip:{self.sip_domain};transport={self.sip_transport}"

    @property
    def sip_effective_port(self) -> int:
        if self.sip_port:
            return self.sip_port
        return 5061 if self.sip_transport == "tls" else 5060

    def describe(self) -> str:
        """A secret-free summary suitable for logs."""
        bridge = "configured" if (self.pc_bridge_url and self.pc_bridge_token) else "not configured"
        device = "configured" if self.device_enabled else "not configured"
        instagram = "configured" if self.ig_enabled else "not configured"
        gemini = "configured" if self.gemini_api_key else "not configured"
        return (
            f"account={self.account_id_uri} transport={self.sip_transport}:{self.sip_effective_port} "
            f"registrar={self.registrar_uri} target={self.user_sip_uri} reminder_target={self.target_sip_uri} "
            f"chat_model={self.groq_chat_model} "
            f"fallback_models={','.join(self.groq_fallback_models) or 'none'} stt_model={self.groq_stt_model} "
            f"fish_model={self.fish_model} fish_format={self.fish_format} pc_bridge={bridge} "
            f"http={self.http_host}:{self.http_port} vad_silence_ms={self.vad_silence_ms} "
            f"ack={'on' if self.ack_enabled else 'off'} barge_in={'on' if self.barge_in else 'off'} "
            f"local_timezone={self.local_timezone} email_state={self.email_state_path} "
            f"device_bridge={device} instagram={instagram} gemini={gemini}"
        )

    # ------------------------------------------------------------------ loading
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        transport = _env(env, "SIP_TRANSPORT", "tls").lower() or "tls"
        if transport not in TRANSPORTS:
            raise ConfigError("SIP_TRANSPORT must be one of: tls, tcp, udp.")

        domain = _env(env, "SIP_DOMAIN", "sip.linphone.org") or "sip.linphone.org"
        trigger_secret = _env(env, "TRIGGER_SECRET")

        groq_api_key = _env(env, "GROQ_API_KEY")
        groq_chat_model = _env(env, "GROQ_CHAT_MODEL", "openai/gpt-oss-20b") or "openai/gpt-oss-20b"
        # Fallback chat models for live replies on a 429. Unset uses the defaults; an explicitly
        # blank value (GROQ_FALLBACK_MODELS=) disables model fallback. The primary model is always
        # removed so the chain never tries the same model twice.
        fallback_raw = env.get("GROQ_FALLBACK_MODELS")
        if fallback_raw is None:
            fallback_raw = DEFAULT_GROQ_FALLBACK_MODELS
        groq_fallback_models = _model_chain(fallback_raw, groq_chat_model)
        # Optional separate Groq credentials for background email triage; they keep email checks
        # from competing with live SIP calls for the same rate limit and fall back to the main ones.
        groq_email_api_key = _env(env, "GROQ_EMAIL_API_KEY") or groq_api_key
        groq_email_model = _env(env, "GROQ_EMAIL_MODEL") or groq_chat_model
        user_sip_uri = _normalize_sip_uri(_env(env, "USER_SIP_URI"), domain)
        # Proactive calls ring TARGET_SIP_URI when set; otherwise they ring the owner's own
        # USER_SIP_URI, which keeps reminders working without a hardcoded personal default.
        target_sip_uri = (
            _normalize_sip_uri(_env(env, "TARGET_SIP_URI"), domain)
            or user_sip_uri
            or DEFAULT_TARGET_SIP_URI
        )
        data_dir = Path(_env(env, "DATA_DIR", "./data") or "./data")
        # The watcher state defaults next to memory.db; EMAIL_STATE_PATH overrides the exact file.
        email_state_path = (
            Path(_env(env, "EMAIL_STATE_PATH"))
            if _env(env, "EMAIL_STATE_PATH")
            else data_dir / "email_watcher_state.json"
        )

        settings = cls(
            sip_domain=domain,
            sip_username=_env(env, "SIP_USERNAME"),
            sip_password=env.get("SIP_PASSWORD", ""),
            user_sip_uri=user_sip_uri,
            target_sip_uri=target_sip_uri,
            owner_name=" ".join(_env(env, "OWNER_NAME").split()) or DEFAULT_OWNER_NAME,
            sip_transport=transport,
            sip_port=_number(env, "SIP_PORT", 0, int, 0, 65535),
            sip_tls_ca_file=_env(env, "SIP_TLS_CA_FILE", "/etc/ssl/certs/ca-certificates.crt"),
            sip_tls_verify=_bool(env, "SIP_TLS_VERIFY", True),
            sip_registrar_uri=_env(env, "SIP_REGISTRAR_URI"),
            groq_api_key=groq_api_key,
            groq_chat_model=groq_chat_model,
            groq_fallback_models=groq_fallback_models,
            groq_stt_model=_env(env, "GROQ_STT_MODEL", "whisper-large-v3-turbo") or "whisper-large-v3-turbo",
            groq_email_api_key=groq_email_api_key,
            groq_email_model=groq_email_model,
            stt_language=_env(env, "STT_LANGUAGE", "en"),
            gemini_api_key=_env(env, "GEMINI_API_KEY"),
            # Unset or blank falls back to Gemini's public OpenAI-compatible endpoint.
            gemini_base_url=_env(env, "GEMINI_BASE_URL", DEFAULT_GEMINI_BASE_URL) or DEFAULT_GEMINI_BASE_URL,
            fish_api_key=_env(env, "FISH_API_KEY"),
            fish_voice_id=_env(env, "FISH_VOICE_ID", DEFAULT_FISH_VOICE_ID) or DEFAULT_FISH_VOICE_ID,
            fish_model=_env(env, "FISH_MODEL", "s3-pro-free") or "s3-pro-free",
            fish_format=(_env(env, "FISH_FORMAT", "wav") or "wav").lower(),
            pc_bridge_url=_env(env, "PC_BRIDGE_URL").rstrip("/"),
            # PC_BRIDGE_TOKEN is preferred; PC_BRIDGE_KEY is accepted as an older alias.
            pc_bridge_token=_env(env, "PC_BRIDGE_TOKEN") or _env(env, "PC_BRIDGE_KEY"),
            device_token=_env(env, "DEVICE_TOKEN"),
            ig_access_token=_env(env, "IG_ACCESS_TOKEN"),
            ig_verify_token=_env(env, "IG_VERIFY_TOKEN"),
            ig_app_secret=_env(env, "IG_APP_SECRET"),
            ig_allowed_sender_id=_env(env, "IG_ALLOWED_SENDER_ID"),
            company_name=" ".join(_env(env, "COMPANY_NAME").split()),
            trigger_secret=trigger_secret,
            http_host=_env(env, "HTTP_HOST", "0.0.0.0") or "0.0.0.0",
            http_port=_number(env, "HTTP_PORT", 8080, int, 1, 65535),
            greeting=_env(env, "GREETING", GREETING_TEXT) or GREETING_TEXT,
            ack_enabled=_bool(env, "ACK_ENABLED", False),
            ack_delay_s=_number(env, "ACK_DELAY_MS", 250, int, 0, 5000) / 1000.0,
            filler_delay_s=_number(env, "FILLER_DELAY_MS", 1100, int, 100, 15000) / 1000.0,
            barge_in=_bool(env, "BARGE_IN", True),
            barge_in_ms=_number(env, "BARGE_IN_MS", 600, int, 200, 3000),
            vad_silence_ms=_number(env, "VAD_SILENCE_MS", 750, int, 100, 3000),
            vad_min_speech_ms=_number(env, "VAD_MIN_SPEECH_MS", 250, int, 40, 3000),
            vad_max_utterance_s=_number(env, "VAD_MAX_UTTERANCE_S", 25.0, float, 3.0, 120.0),
            vad_min_threshold_db=_number(env, "VAD_MIN_THRESHOLD_DB", -46.0, float, -80.0, -10.0),
            vad_noise_margin_db=_number(env, "VAD_NOISE_MARGIN_DB", 7.0, float, 2.0, 30.0),
            max_call_minutes=_number(env, "MAX_CALL_MINUTES", 30.0, float, 1.0, 480.0),
            max_history_messages=_number(env, "MAX_HISTORY_MESSAGES", 12, int, 2, 100),
            local_timezone=_env(env, "LOCAL_TIMEZONE", DEFAULT_LOCAL_TIMEZONE) or DEFAULT_LOCAL_TIMEZONE,
            data_dir=data_dir,
            email_state_path=email_state_path,
            ffmpeg_bin=_env(env, "FFMPEG_BIN", "ffmpeg") or "ffmpeg",
        )

        missing = [
            name
            for name, value in (
                ("SIP_USERNAME", settings.sip_username),
                ("SIP_PASSWORD", settings.sip_password),
                ("USER_SIP_URI", settings.user_sip_uri),
                ("GROQ_API_KEY", settings.groq_api_key),
                ("FISH_API_KEY", settings.fish_api_key),
                ("TRIGGER_SECRET", settings.trigger_secret),
            )
            if not value
        ]
        if missing:
            raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))

        if settings.pc_bridge_url and not settings.pc_bridge_url.lower().startswith(("http://", "https://")):
            raise ConfigError("PC_BRIDGE_URL must start with http:// or https:// (or be left empty).")
        if not settings.gemini_base_url.lower().startswith(("http://", "https://")):
            raise ConfigError("GEMINI_BASE_URL must start with http:// or https:// (or be left empty).")

        return settings


def load_settings(env_file: str | os.PathLike[str] | None = None) -> Settings:
    """Load a local .env file (if present) and build Settings from the environment."""
    if env_file is None:
        env_file = os.environ.get("ENV_FILE", ".env")
    path = Path(env_file)
    if path.is_file():
        load_dotenv(path, override=False)
    return Settings.from_env()
