"""Outside development the backend does not start on a secret published with the source code.

The compose file fell back to ``dev-settings-master-key-change-me`` and to fixed MCP and skills tokens; the
repository is public, so an install started by hand without them was open to anyone who read it.
"""

from __future__ import annotations

import logging

import pytest

from faden_backend.published_secrets import problems, refuse_published_secrets
from faden_backend.settings import Settings

PUBLISHED = "dev-settings-master-key-change-me"
OWN = "a-key-of-this-install-0123456789-abcdefghij"


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "environment": "production",
        "settings_master_key": OWN,
        "credential_pepper": "a-pepper-of-this-install-0123456789",
        "mcp_enabled": False,
        "skills_enabled": False,
        "allow_published_keys": False,
    }
    return Settings(**{**base, **values})


def test_an_install_with_its_own_secrets_starts() -> None:
    assert problems(_settings()) == []
    refuse_published_secrets(_settings())


def test_the_published_master_key_is_refused_with_what_to_do() -> None:
    with pytest.raises(SystemExit) as stopped:
        refuse_published_secrets(_settings(settings_master_key=PUBLISHED))
    message = str(stopped.value)
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY" in message
    assert "openssl rand" in message, "what a new install sets"
    assert "FADEN_ALLOW_PUBLISHED_KEYS=true" in message, "how an install that ran on it keeps its data"


def test_an_install_that_ran_on_it_may_keep_it_and_is_warned(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        refuse_published_secrets(_settings(settings_master_key=PUBLISHED, allow_published_keys=True))
    assert "published development settings master key" in caplog.text


def test_published_tokens_are_refused_for_the_modules_in_use() -> None:
    assert problems(_settings(mcp_enabled=True, mcp_service_token="dev-mcp-service-token-change-me"))
    assert problems(_settings(skills_enabled=True, skills_service_token="dev-skills-service-token"))
    # Not in use: nothing is called with it.
    assert problems(_settings(mcp_enabled=False, mcp_service_token="dev-mcp-service-token")) == []
    # The allowance is for the key that seals stored data, not for tokens.
    assert problems(_settings(allow_published_keys=True, mcp_enabled=True, mcp_service_token="dev-mcp-service-token"))


def test_development_keeps_its_defaults() -> None:
    assert problems(_settings(environment="dev", settings_master_key=PUBLISHED)) == []


# ── a key kept in OpenBao, and keys that are missing ──────────────

PLACEHOLDER = "openbao:secret/faden/settings-master-key"


@pytest.mark.parametrize("environment", ["dev", "production"])
def test_a_placeholder_for_a_key_kept_in_openbao_is_refused_in_every_environment(environment: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        refuse_published_secrets(_settings(environment=environment, settings_master_key=PLACEHOLDER))
    message = str(stopped.value)
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY is a placeholder for a key kept in OpenBao" in message
    assert "faden secrets move-back" in message
    assert "settings-master-key" not in message, "the value is never printed"


def test_any_text_setting_is_scanned_for_a_placeholder() -> None:
    found = problems(_settings(mcp_service_token=PLACEHOLDER, credential_pepper=PLACEHOLDER))
    assert any(p.startswith("FADEN_BACKEND_MCP_SERVICE_TOKEN is a placeholder") for p in found)
    assert any(p.startswith("FADEN_BACKEND_CREDENTIAL_PEPPER is a placeholder") for p in found)


def test_an_empty_master_key_is_refused_outside_development_only() -> None:
    found = problems(_settings(settings_master_key=""))
    assert any(p.startswith("FADEN_BACKEND_SETTINGS_MASTER_KEY is empty") for p in found)
    assert problems(_settings(environment="dev", settings_master_key="")) == []


def test_an_empty_credential_pepper_is_refused_outside_development_only() -> None:
    # Settings.machine_pepper falls back to the master key, but this release wants the pepper in .env.
    found = problems(_settings(credential_pepper=""))
    assert any(p.startswith("FADEN_BACKEND_CREDENTIAL_PEPPER is empty") for p in found)
    assert problems(_settings(environment="dev", credential_pepper="")) == []
