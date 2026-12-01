"""Outside development the gateway does not start on a secret published with the source code."""

from __future__ import annotations

import logging

import pytest

from faden_gateway.published_secrets import problems, refuse_published_secrets
from faden_gateway.settings import Settings

PUBLISHED = "dev-settings-master-key-change-me"
OWN = "a-key-of-this-install-0123456789-abcdefghij"


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "environment": "production",
        "settings_master_key": OWN,
        "encryption_key": "a-chat-key-of-this-install-0123456789",
        "mcp_enabled": False,
        "skills_enabled": False,
        "allow_published_keys": False,
    }
    return Settings(**{**base, **values})


def test_an_install_with_its_own_secrets_starts() -> None:
    assert problems(_settings()) == []


def test_the_published_master_key_is_refused_with_what_to_do() -> None:
    with pytest.raises(SystemExit) as stopped:
        refuse_published_secrets(_settings(settings_master_key=PUBLISHED))
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY" in str(stopped.value)
    assert "FADEN_ALLOW_PUBLISHED_KEYS=true" in str(stopped.value)


def test_it_may_be_kept_on_purpose_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        refuse_published_secrets(_settings(settings_master_key=PUBLISHED, allow_published_keys=True))
    assert "published development settings master key" in caplog.text


def test_published_tokens_are_refused_for_the_modules_in_use() -> None:
    assert problems(_settings(mcp_enabled=True, mcp_service_token="dev-mcp-service-token-change-me"))
    assert problems(_settings(skills_enabled=True, skills_service_token="dev-skills-service-token-change-me"))
    assert problems(_settings(skills_enabled=False, skills_service_token="dev-skills-service-token")) == []


def test_without_a_chat_key_the_gateway_does_not_start() -> None:
    """Chats would be stored readable. A lost key comes back from a backup: a new one would not open the chats."""
    with pytest.raises(SystemExit) as stopped:
        refuse_published_secrets(_settings(encryption_key=""))
    said = str(stopped.value)
    assert "FADEN_GATEWAY_ENCRYPTION_KEY is empty" in said
    assert said.index("from a backup") < said.index("a long random value")
    assert "faden upgrade" not in said  # it adds no key that seals stored data


def test_the_published_chat_key_is_refused_unless_kept_on_purpose() -> None:
    assert problems(_settings(encryption_key="dev-encryption-key-change-me"))
    assert problems(_settings(encryption_key="dev-encryption-key-change-me", allow_published_keys=True)) == []


def test_development_keeps_its_defaults() -> None:
    assert problems(_settings(environment="dev", settings_master_key=PUBLISHED)) == []


# ── a key kept in OpenBao, and keys that are missing ──────────────

PLACEHOLDER = "openbao:secret/faden/key"


@pytest.mark.parametrize("environment", ["dev", "production"])
@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("settings_master_key", "FADEN_GATEWAY_SETTINGS_MASTER_KEY"),
        ("encryption_key", "FADEN_GATEWAY_ENCRYPTION_KEY"),
        ("encryption_key_previous", "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS"),
    ],
)
def test_a_placeholder_for_a_key_kept_in_openbao_is_refused_in_every_environment(
    environment: str, field: str, name: str,
) -> None:
    with pytest.raises(SystemExit) as stopped:
        refuse_published_secrets(_settings(environment=environment, **{field: PLACEHOLDER}))
    message = str(stopped.value)
    assert f"{name} is a placeholder for a key kept in OpenBao" in message
    assert "faden secrets move-back" in message
    assert "secret/faden" not in message, "the value is never printed"


def test_an_empty_settings_master_key_is_refused_outside_development_only() -> None:
    found = problems(_settings(settings_master_key=""))
    assert any(p.startswith("FADEN_GATEWAY_SETTINGS_MASTER_KEY") and "is empty" in p for p in found)
    assert problems(_settings(environment="dev", settings_master_key="")) == []


def test_an_empty_chat_key_is_still_refused_outside_development() -> None:
    found = problems(_settings(encryption_key=""))
    assert len(found) == 1
    assert found[0].startswith("FADEN_GATEWAY_ENCRYPTION_KEY is empty")
