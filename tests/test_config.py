from __future__ import annotations

import pytest

from app.config import ACK_TEXT, FILLER_TEXT, GREETING_TEXT, ConfigError, Settings
from conftest import env, make_settings

REQUIRED = ("SIP_USERNAME", "SIP_PASSWORD", "USER_SIP_URI", "GROQ_API_KEY", "FISH_API_KEY", "TRIGGER_SECRET")


def test_settings_from_env_defaults():
    settings = make_settings()
    assert settings.account_id_uri == "sip:jarvis_test@sip.linphone.org"
    assert settings.registrar_uri == "sip:sip.linphone.org;transport=tls"
    assert settings.sip_transport == "tls"
    assert settings.sip_effective_port == 5061
    assert settings.user_sip_uri == "sip:owner@sip.linphone.org"
    assert settings.fish_voice_id == "88b183bfbdda44a09ad4474712b967f4"
    assert settings.fish_model == "s3-pro-free"
    assert settings.groq_chat_model == "openai/gpt-oss-20b"
    assert settings.groq_stt_model == "whisper-large-v3-turbo"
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


def test_reminder_target_uri_defaults_and_is_configurable():
    settings = make_settings()
    assert settings.target_sip_uri == "sip:ghilman@sip.linphone.org"
    assert "reminder_target=sip:ghilman@sip.linphone.org" in settings.describe()
    assert make_settings(TARGET_SIP_URI="owner").target_sip_uri == "sip:owner@sip.linphone.org"
    assert (
        make_settings(TARGET_SIP_URI="sip:friend@sip.linphone.org").target_sip_uri
        == "sip:friend@sip.linphone.org"
    )


def test_ack_can_be_enabled_explicitly():
    settings = make_settings(ACK_ENABLED="true")
    assert settings.ack_enabled is True
    assert "ack=on" in settings.describe()


def test_describe_and_repr_do_not_leak_secrets():
    settings = make_settings(PC_BRIDGE_URL="https://laptop.example/bridge", PC_BRIDGE_KEY="bridge-key-123")
    described = settings.describe()
    assert "secret-pass" not in described
    assert "gsk_test" not in described
    assert "fish_test" not in described
    assert "trigger-secret" not in described
    assert "bridge-key-123" not in described
    assert "jarvis_test@sip.linphone.org" in described
    text = repr(settings)
    for secret in ("secret-pass", "gsk_test", "fish_test", "trigger-secret", "bridge-key-123"):
        assert secret not in text
