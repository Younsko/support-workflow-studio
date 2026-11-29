from __future__ import annotations

import pytest
from app.confluence import ConfluenceConfig, configured_confluence
from app.itsm import JiraConfig
from app.providers import ProviderConfig, model_destination_scope
from app.secret_sources import (
    MAX_SECRET_BYTES,
    SecretSourceError,
    read_secret_from_env,
    secret_source_kind,
)
from app.servicenow import ServiceNowConfig


def test_secret_source_reads_direct_environment_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPPORT_TEST_SECRET", "  synthetic-token  ")
    monkeypatch.delenv("SUPPORT_TEST_SECRET_FILE", raising=False)

    assert read_secret_from_env("SUPPORT_TEST_SECRET") == "synthetic-token"


def test_secret_source_reads_bounded_utf8_file_and_strips_newline(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    secret_path = tmp_path / "mounted-secret"
    secret_path.write_bytes("  réservé-token\r\n".encode())
    monkeypatch.delenv("SUPPORT_TEST_SECRET", raising=False)
    monkeypatch.setenv("SUPPORT_TEST_SECRET_FILE", str(secret_path))

    assert read_secret_from_env("SUPPORT_TEST_SECRET") == "réservé-token"


def test_secret_source_returns_empty_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPPORT_TEST_SECRET", raising=False)
    monkeypatch.delenv("SUPPORT_TEST_SECRET_FILE", raising=False)

    assert read_secret_from_env("SUPPORT_TEST_SECRET") == ""


def test_secret_source_rejects_conflicting_direct_and_file_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    secret_path = tmp_path / "private-secret-path"
    secret_path.write_text("file-secret", encoding="utf-8")
    monkeypatch.setenv("SUPPORT_TEST_SECRET", "environment-secret")
    monkeypatch.setenv("SUPPORT_TEST_SECRET_FILE", str(secret_path))

    with pytest.raises(SecretSourceError) as error:
        read_secret_from_env("SUPPORT_TEST_SECRET")

    assert "environment-secret" not in str(error.value)
    assert str(secret_path) not in str(error.value)


@pytest.mark.parametrize("file_contents", [None, b"\xff", b"x" * (MAX_SECRET_BYTES + 1)])
def test_secret_source_rejects_missing_invalid_utf8_and_oversized_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    file_contents: bytes | None,
) -> None:
    secret_path = tmp_path / "do-not-disclose-this-path"
    if file_contents is not None:
        secret_path.write_bytes(file_contents)
    monkeypatch.delenv("SUPPORT_TEST_SECRET", raising=False)
    monkeypatch.setenv("SUPPORT_TEST_SECRET_FILE", str(secret_path))

    with pytest.raises(SecretSourceError) as error:
        read_secret_from_env("SUPPORT_TEST_SECRET")

    assert str(secret_path) not in str(error.value)
    assert "x" * min(MAX_SECRET_BYTES, 256) not in str(error.value)


def test_secret_source_rejects_directory_as_secret_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.delenv("SUPPORT_TEST_SECRET", raising=False)
    monkeypatch.setenv("SUPPORT_TEST_SECRET_FILE", str(tmp_path))

    with pytest.raises(SecretSourceError) as error:
        read_secret_from_env("SUPPORT_TEST_SECRET")

    assert str(tmp_path) not in str(error.value)


def test_secret_source_rejects_invalid_names_without_echoing_them() -> None:
    name = "PRIVATE SECRET NAME"

    with pytest.raises(SecretSourceError) as error:
        read_secret_from_env(name)

    assert name not in str(error.value)


@pytest.mark.parametrize(
    ("name", "config_factory", "secret_attribute"),
    [
        ("JSM_API_TOKEN", JiraConfig.from_env, "api_token"),
        ("SERVICENOW_CLIENT_SECRET", ServiceNowConfig.from_env, "client_secret"),
    ],
)
def test_itsm_configs_load_mounted_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    name: str,
    config_factory,
    secret_attribute: str,
) -> None:
    secret_path = tmp_path / "mounted-secret"
    secret_path.write_text("synthetic-integration-secret\n", encoding="utf-8")
    monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(f"{name}_FILE", str(secret_path))

    assert getattr(config_factory(), secret_attribute) == "synthetic-integration-secret"


def test_confluence_config_loads_mounted_credential(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    secret_path = tmp_path / "confluence-secret"
    secret_path.write_text("synthetic-confluence-token", encoding="utf-8")
    monkeypatch.delenv("CONFLUENCE_API_TOKEN", raising=False)
    monkeypatch.setenv("CONFLUENCE_API_TOKEN_FILE", str(secret_path))
    monkeypatch.setenv("CONFLUENCE_BASE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("CONFLUENCE_USER_EMAIL", "support@example.invalid")
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "HELP")
    monkeypatch.setenv(
        "CONFLUENCE_API_TOKEN_SCOPE",
        ConfluenceConfig(
            base_url="https://example.atlassian.net",
            email="support@example.invalid",
            api_token="synthetic-confluence-token",
            space_keys=("HELP",),
        ).credential_scope,
    )

    config = configured_confluence()

    assert config is not None
    assert config.api_token == "synthetic-confluence-token"


def test_model_config_loads_scoped_mounted_credential(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    secret_path = tmp_path / "model-secret"
    secret_path.write_text("synthetic-model-token", encoding="utf-8")
    provider = "openai-compatible"
    base_url = "https://models.example.invalid/v1"
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.setenv("MODEL_API_KEY_FILE", str(secret_path))
    monkeypatch.setenv("MODEL_PROVIDER", provider)
    monkeypatch.setenv("MODEL_BASE_URL", base_url)
    monkeypatch.setenv("MODEL_API_KEY_SCOPE", model_destination_scope(provider, base_url))

    assert ProviderConfig.from_env().api_key == "synthetic-model-token"


@pytest.mark.parametrize("prefix", ["COUNCIL", "JUDGE"])
def test_secondary_model_profiles_load_scoped_mounted_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path, prefix: str
) -> None:
    secret_path = tmp_path / f"{prefix.lower()}-secret"
    secret_path.write_text(f"synthetic-{prefix.lower()}-token", encoding="utf-8")
    provider = "openai-compatible"
    endpoint = "https://models.example.invalid/v1"
    scope = model_destination_scope(provider, endpoint)
    monkeypatch.delenv(f"{prefix}_API_KEY", raising=False)
    monkeypatch.setenv(f"{prefix}_API_KEY_FILE", str(secret_path))
    monkeypatch.setenv(f"{prefix}_PROVIDER", provider)
    monkeypatch.setenv(f"{prefix}_MODEL", "synthetic-review-model")
    monkeypatch.setenv(f"{prefix}_BASE_URL", endpoint)
    monkeypatch.setenv(f"{prefix}_API_KEY_SCOPE", scope)
    monkeypatch.setenv(f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv(f"{prefix}_CONSENT_SCOPE", scope)
    profile_factory = (
        ProviderConfig.council_profile if prefix == "COUNCIL" else ProviderConfig.judge_profile
    )

    profile = profile_factory()

    assert profile is not None
    assert profile.api_key == f"synthetic-{prefix.lower()}-token"
    assert profile.external_ticket_inference_allowed is True


def test_secret_source_kind_does_not_disclose_file_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    secret_path = tmp_path / "private-mount-path"
    secret_path.write_text("synthetic-secret", encoding="utf-8")
    monkeypatch.delenv("SUPPORT_TEST_SECRET", raising=False)
    monkeypatch.setenv("SUPPORT_TEST_SECRET_FILE", str(secret_path))

    assert secret_source_kind("SUPPORT_TEST_SECRET") == "file"
    assert str(secret_path) not in secret_source_kind("SUPPORT_TEST_SECRET")
