from __future__ import annotations

import pytest

from app.config import (
    ACK_TEXT,
    DEFAULT_OWNER_NAME,
    DEFAULT_TARGET_SIP_URI,
    FILLER_TEXT,
    GREETING_TEXT,
    ConfigError,
    Settings,
)
from conftest import env, make_settings

REQUIRED = ("SIP_USERNAME", "SIP_PASSWORD", "USER_SIP_URI", "GROQ_API_KEY", "FISH_API_KEY", "TRIGGER_SECRET")


def test_settings_from_env_defaults():
    settings = make_settings()
    assert settings.account_id_uri == "sip:jarvis_test@sip.linphone.org"
    assert settings.registrar_uri == "sip:sip.linphone.org;transport=tls"
    assert settings.sip_transport == "tls"
    assert settings.sip_effective_port == 5061
    assert settings.user_sip_uri == "sip:owner@sip.linphone.org"
    assert settings.owner_name == DEFAULT_OWNER_NAME == "Owner"
    assert settings.company_name == ""
    assert settings.fish_voice_id == "2a035e6978154969b6a90e88f599e982"
    assert settings.fish_model == "s3-pro-free"
    assert settings.groq_chat_model == "openai/gpt-oss-20b"
    assert settings.groq_stt_model == "whisper-large-v3-turbo"
    # Without separate email credentials, triage falls back to the main Groq key and model.
    assert settings.groq_email_api_key == "gsk_test"
    assert settings.groq_email_model == "openai/gpt-oss-20b"
    assert settings.http_port == 8080
    assert settings.vad_silence_ms == 750
    assert settings.barge_in is True
    assert "barge_in=on" in settings.describe()
    assert settings.ack_enabled is False
    assert "ack=off" in settings.describe()
    assert settings.ack_delay_s == pytest.approx(0.25)
    assert settings.filler_delay_s == pytest.approx(1.1)
    assert settings.greeting == GREETING_TEXT == "JARVIS here, sir. How may I help?"
    assert (ACK_TEXT, FILLER_TEXT) == ("Yes, sir.", "One moment, sir.")


@pytest.mark.parametrize("name", REQUIRED)
def test_missing_required_variable_is_reported(name):
    data = env()
    data.pop(name)
    with pytest.raises(ConfigError) as info:
        Settings.from_env(data)
    assert name in str(info.value)


def test_email_triage_groq_credentials_can_be_separate_or_fall_back():
    # Unset or blank email variables fall back to the main Groq credentials.
    for blank in ({}, {"GROQ_EMAIL_API_KEY": "", "GROQ_EMAIL_MODEL": ""}):
        fallback = make_settings(**blank)
        assert fallback.groq_email_api_key == fallback.groq_api_key == "gsk_test"
        assert fallback.groq_email_model == fallback.groq_chat_model == "openai/gpt-oss-20b"

    # A custom main chat model is inherited by triage when no email model is given.
    custom_chat = make_settings(GROQ_CHAT_MODEL="openai/gpt-oss-120b")
    assert custom_chat.groq_email_model == "openai/gpt-oss-120b"

    # Setting only the email key keeps the main model as the triage fallback.
    key_only = make_settings(GROQ_EMAIL_API_KEY="gsk_email")
    assert key_only.groq_api_key == "gsk_test"
    assert key_only.groq_email_api_key == "gsk_email"
    assert key_only.groq_email_model == "openai/gpt-oss-20b"

    # Separate credentials leave the main Groq settings untouched and stay out of logs/repr.
    separate = make_settings(GROQ_EMAIL_API_KEY="gsk_email", GROQ_EMAIL_MODEL="openai/gpt-oss-120b")
    assert separate.groq_api_key == "gsk_test"
    assert separate.groq_chat_model == "openai/gpt-oss-20b"
    assert separate.groq_email_api_key == "gsk_email"
    assert separate.groq_email_model == "openai/gpt-oss-120b"
    assert "gsk_email" not in separate.describe()
    assert "gsk_email" not in repr(separate)


def test_groq_fallback_models_default_parsing_and_dedupe():
    # Unset uses the built-in fallback list.
    assert make_settings().groq_fallback_models == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    assert "fallback_models=openai/gpt-oss-120b,qwen/qwen3.8-27b" in make_settings().describe()

    # Custom list: whitespace and blank entries are dropped, duplicates collapse (first wins),
    # and the primary chat model is excluded wherever it appears.
    custom = make_settings(
        GROQ_CHAT_MODEL="openai/gpt-oss-20b",
        GROQ_FALLBACK_MODELS=" openai/gpt-oss-120b , openai/gpt-oss-20b,  qwen/qwen3.8-27b ,, openai/gpt-oss-120b ",
    )
    assert custom.groq_chat_model == "openai/gpt-oss-20b"
    assert custom.groq_fallback_models == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]

    # A custom primary is excluded from the default fallbacks too.
    custom_primary = make_settings(GROQ_CHAT_MODEL="openai/gpt-oss-120b")
    assert custom_primary.groq_fallback_models == ["qwen/qwen3.8-27b"]

    # A list made only of the primary model (and blanks) yields no fallbacks.
    only_primary = make_settings(GROQ_CHAT_MODEL="qwen/qwen3.8-27b", GROQ_FALLBACK_MODELS="qwen/qwen3.8-27b, ,")
    assert only_primary.groq_fallback_models == []

    # An explicitly blank value disables model fallback; unset still uses the defaults.
    for blank in ("", "   "):
        disabled = make_settings(GROQ_FALLBACK_MODELS=blank)
        assert disabled.groq_fallback_models == []
        assert "fallback_models=none" in disabled.describe()

    # The fallback list belongs to the live brain only: email triage keeps its own model settings.
    separate = make_settings(GROQ_FALLBACK_MODELS="openai/gpt-oss-120b", GROQ_EMAIL_MODEL="qwen/qwen3.8-27b")
    assert separate.groq_chat_model == "openai/gpt-oss-20b"
    assert separate.groq_fallback_models == ["openai/gpt-oss-120b"]
    assert separate.groq_email_model == "qwen/qwen3.8-27b"
    assert make_settings(GROQ_FALLBACK_MODELS="openai/gpt-oss-120b").groq_email_model == "openai/gpt-oss-20b"


def test_gemini_fallback_settings_defaults_custom_values_and_key_is_private():
    default = make_settings()
    assert default.gemini_api_key == ""
    assert default.gemini_base_url == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert "gemini=not configured" in default.describe()

    # A blank or whitespace base URL uses the built-in default endpoint.
    for blank in ("", "   "):
        assert make_settings(GEMINI_BASE_URL=blank).gemini_base_url == default.gemini_base_url

    configured = make_settings(GEMINI_API_KEY="gemini-test-key")
    assert configured.gemini_api_key == "gemini-test-key"
    assert "gemini=configured" in configured.describe()
    assert "gemini-test-key" not in configured.describe()
    assert "gemini-test-key" not in repr(configured)

    custom = make_settings(GEMINI_API_KEY="gemini-test-key", GEMINI_BASE_URL="https://gemini.test/v1beta/openai/")
    assert custom.gemini_base_url == "https://gemini.test/v1beta/openai/"
    # The Gemini fallback is optional and never replaces or leaks into the Groq credentials.
    assert custom.groq_api_key == "gsk_test"
    assert custom.groq_email_api_key == "gsk_test"


def test_gemini_base_url_must_be_http_or_https():
    with pytest.raises(ConfigError) as info:
        make_settings(GEMINI_BASE_URL="generativelanguage.googleapis.com")
    assert "GEMINI_BASE_URL" in str(info.value)


def test_email_triage_key_is_optional_but_does_not_replace_the_main_groq_key():
    data = env(GROQ_EMAIL_API_KEY="gsk_email")
    data.pop("GROQ_API_KEY")
    with pytest.raises(ConfigError) as info:
        Settings.from_env(data)
    message = str(info.value)
    assert "GROQ_API_KEY" in message
    assert "GROQ_EMAIL_API_KEY" not in message


def test_user_uri_shorthand_gets_domain():
    settings = make_settings(USER_SIP_URI="owner")
    assert settings.user_sip_uri == "sip:owner@sip.linphone.org"


def test_vad_silence_is_configurable_from_env():
    assert make_settings(VAD_SILENCE_MS="1200").vad_silence_ms == 1200
    assert make_settings(VAD_SILENCE_MS="400").vad_silence_ms == 400


def test_tcp_and_udp_ports():
    assert make_settings(SIP_TRANSPORT="tcp").sip_effective_port == 5060
    assert make_settings(SIP_TRANSPORT="udp", SIP_PORT="5070").sip_effective_port == 5070
    assert make_settings(SIP_TRANSPORT="tcp").registrar_uri == "sip:sip.linphone.org;transport=tcp"


def test_invalid_values_raise():
    with pytest.raises(ConfigError):
        make_settings(SIP_TRANSPORT="carrier-pigeon")
    with pytest.raises(ConfigError):
        make_settings(HTTP_PORT="not-a-number")
    with pytest.raises(ConfigError):
        make_settings(VAD_SILENCE_MS="5")
    with pytest.raises(ConfigError):
        make_settings(PC_BRIDGE_URL="ftp://laptop/bridge")
    with pytest.raises(ConfigError):
        make_settings(BARGE_IN="maybe")


def test_reminder_target_uri_defaults_to_user_uri_and_is_configurable():
    # No personal SIP address is baked in: the constant is blank and an unset TARGET_SIP_URI
    # falls back to the owner's own USER_SIP_URI so reminder calls keep working.
    assert DEFAULT_TARGET_SIP_URI == ""
    settings = make_settings()
    assert settings.target_sip_uri == "sip:owner@sip.linphone.org"
    assert "reminder_target=sip:owner@sip.linphone.org" in settings.describe()
    assert make_settings(TARGET_SIP_URI="").target_sip_uri == "sip:owner@sip.linphone.org"
    assert make_settings(TARGET_SIP_URI="   ").target_sip_uri == "sip:owner@sip.linphone.org"
    assert make_settings(TARGET_SIP_URI="owner").target_sip_uri == "sip:owner@sip.linphone.org"
    assert (
        make_settings(TARGET_SIP_URI="sip:friend@sip.linphone.org").target_sip_uri
        == "sip:friend@sip.linphone.org"
    )


def test_owner_name_defaults_and_is_configurable():
    assert make_settings().owner_name == "Owner"
    assert make_settings(OWNER_NAME="").owner_name == "Owner"
    assert make_settings(OWNER_NAME="   ").owner_name == "Owner"
    assert make_settings(OWNER_NAME="  Ada   Lovelace ").owner_name == "Ada Lovelace"


def test_company_name_defaults_blank_and_is_configurable():
    assert make_settings().company_name == ""
    assert make_settings(COMPANY_NAME="   ").company_name == ""
    assert make_settings(COMPANY_NAME="  Acme   Co ").company_name == "Acme Co"


def test_ack_can_be_enabled_explicitly():
    settings = make_settings(ACK_ENABLED="true")
    assert settings.ack_enabled is True
    assert "ack=on" in settings.describe()


def test_pc_bridge_token_is_preferred_with_legacy_key_fallback():
    # PC_BRIDGE_TOKEN is the documented name.
    settings = make_settings(PC_BRIDGE_URL="https://laptop.example/action", PC_BRIDGE_TOKEN="bridge-token-123")
    assert settings.pc_bridge_token == "bridge-token-123"
    assert settings.pc_bridge_key == "bridge-token-123"  # legacy alias property
    assert settings.pc_bridge_url == "https://laptop.example/action"
    assert "pc_bridge=configured" in settings.describe()

    # PC_BRIDGE_KEY is still accepted as an older name for the same token.
    legacy = make_settings(PC_BRIDGE_URL="https://laptop.example/action", PC_BRIDGE_KEY="legacy-key-456")
    assert legacy.pc_bridge_token == "legacy-key-456"
    assert legacy.pc_bridge_key == "legacy-key-456"

    # When both are set, PC_BRIDGE_TOKEN wins.
    both = make_settings(PC_BRIDGE_TOKEN="new-token", PC_BRIDGE_KEY="old-key")
    assert both.pc_bridge_token == "new-token"

    # A blank or whitespace-only PC_BRIDGE_TOKEN falls back to PC_BRIDGE_KEY.
    for blank in ("", "   "):
        fallback = make_settings(PC_BRIDGE_TOKEN=blank, PC_BRIDGE_KEY="legacy-key-456")
        assert fallback.pc_bridge_token == "legacy-key-456"

    # Unset or blank token means the bridge is reported as not configured.
    for blank in ({}, {"PC_BRIDGE_TOKEN": "  ", "PC_BRIDGE_KEY": ""}):
        unset = make_settings(PC_BRIDGE_URL="https://laptop.example/action", **blank)
        assert unset.pc_bridge_token == ""
        assert unset.pc_bridge_key == ""
        assert "pc_bridge=not configured" in unset.describe()


def test_local_timezone_and_email_state_path_defaults_and_overrides():
    from pathlib import Path

    default = make_settings()
    assert default.local_timezone == "Asia/Karachi"
    assert default.email_state_path == Path("./data/email_watcher_state.json")
    assert "local_timezone=Asia/Karachi" in default.describe()

    custom = make_settings(LOCAL_TIMEZONE="UTC", DATA_DIR="/app/data")
    assert custom.local_timezone == "UTC"
    assert custom.email_state_path == Path("/app/data/email_watcher_state.json")

    explicit = make_settings(DATA_DIR="/app/data", EMAIL_STATE_PATH="/state/mail.json")
    assert explicit.email_state_path == Path("/state/mail.json")

    blank = make_settings(LOCAL_TIMEZONE="", EMAIL_STATE_PATH="")
    assert blank.local_timezone == "Asia/Karachi"
    assert blank.email_state_path == Path("./data/email_watcher_state.json")


def test_describe_and_repr_do_not_leak_secrets():
    settings = make_settings(
        PC_BRIDGE_URL="https://laptop.example/action", PC_BRIDGE_TOKEN="bridge-token-123", PC_BRIDGE_KEY="bridge-key-456",
    )
    described = settings.describe()
    assert "secret-pass" not in described
    assert "gsk_test" not in described
    assert "fish_test" not in described
    assert "trigger-secret" not in described
    assert "bridge-token-123" not in described
    assert "bridge-key-456" not in described
    assert "jarvis_test@sip.linphone.org" in described
    text = repr(settings)
    for secret in ("secret-pass", "gsk_test", "fish_test", "trigger-secret", "bridge-token-123", "bridge-key-456"):
        assert secret not in text
