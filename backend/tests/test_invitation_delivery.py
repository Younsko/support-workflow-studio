from __future__ import annotations

import smtplib

import pytest
from app.control_plane import invitation_delivery


def test_mail_is_disabled_when_no_delivery_settings_are_present(monkeypatch) -> None:
    for name in (
        "CONTROL_PLANE_PUBLIC_URL",
        "CONTROL_PLANE_MAIL_FROM",
        "CONTROL_PLANE_SMTP_HOST",
        "CONTROL_PLANE_SMTP_PORT",
        "CONTROL_PLANE_SMTP_SECURITY",
        "CONTROL_PLANE_SMTP_USERNAME",
        "CONTROL_PLANE_SMTP_PASSWORD",
        "CONTROL_PLANE_SMTP_PASSWORD_FILE",
    ):
        monkeypatch.delenv(name, raising=False)

    assert invitation_delivery.InvitationDeliveryConfig.from_env() is None


def test_mail_configuration_requires_tls_and_a_complete_sender(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://support.example")
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")
    config = invitation_delivery.InvitationDeliveryConfig.from_env()
    assert config is not None
    assert config.security == "starttls"
    assert config.smtp_port == 587

    monkeypatch.setenv("CONTROL_PLANE_SMTP_SECURITY", "ssl")
    assert invitation_delivery.InvitationDeliveryConfig.from_env().smtp_port == 465

    monkeypatch.setenv("CONTROL_PLANE_SMTP_SECURITY", "plain")
    with pytest.raises(invitation_delivery.InvitationDeliveryConfigurationError):
        invitation_delivery.InvitationDeliveryConfig.from_env()

    monkeypatch.setenv("CONTROL_PLANE_SMTP_SECURITY", "starttls")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_USERNAME", "mailer")
    with pytest.raises(invitation_delivery.InvitationDeliveryConfigurationError):
        invitation_delivery.InvitationDeliveryConfig.from_env()


def test_mail_password_can_be_loaded_from_a_mounted_secret_file(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://support.example")
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_USERNAME", "mailer")
    secret_file = tmp_path / "smtp-password"
    secret_file.write_text("smtp-password-from-file\n", encoding="utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_PASSWORD_FILE", str(secret_file))
    monkeypatch.delenv("CONTROL_PLANE_SMTP_PASSWORD", raising=False)

    config = invitation_delivery.InvitationDeliveryConfig.from_env()

    assert config is not None
    assert config.password == "smtp-password-from-file"


def test_mail_password_rejects_simultaneous_value_and_file_sources(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://support.example")
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")
    secret_file = tmp_path / "smtp-password"
    secret_file.write_text("smtp-password-from-file", encoding="utf-8")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_PASSWORD_FILE", str(secret_file))
    monkeypatch.setenv("CONTROL_PLANE_SMTP_PASSWORD", "smtp-password-from-env")

    with pytest.raises(
        invitation_delivery.InvitationDeliveryConfigurationError,
        match="password source is unavailable or invalid",
    ):
        invitation_delivery.InvitationDeliveryConfig.from_env()


def test_mail_configuration_rejects_insecure_public_origins(monkeypatch) -> None:
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "http://support.example")
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")

    with pytest.raises(invitation_delivery.InvitationDeliveryConfigurationError):
        invitation_delivery.InvitationDeliveryConfig.from_env()


@pytest.mark.parametrize(
    "public_url",
    [
        "https://@support.example",
        "https://support.example:99999",
        "https://support.example:invalid",
    ],
)
def test_mail_configuration_rejects_malformed_public_origins(
    monkeypatch, public_url: str
) -> None:
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", public_url)
    monkeypatch.setenv("CONTROL_PLANE_MAIL_FROM", "support@example.test")
    monkeypatch.setenv("CONTROL_PLANE_SMTP_HOST", "mail.example.test")

    with pytest.raises(invitation_delivery.InvitationDeliveryConfigurationError):
        invitation_delivery.InvitationDeliveryConfig.from_env()


def test_invitation_email_uses_tls_and_keeps_token_in_url_fragment(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeSMTP:
        def __init__(self, host, port, *, timeout):
            captured.update(host=host, port=port, timeout=timeout)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def ehlo(self):
            captured["ehlo"] = True

        def starttls(self, *, context):
            captured["tls_context"] = context

        def login(self, username, password):
            captured["username"] = username
            captured["password"] = password

        def send_message(self, message):
            captured["message"] = message
            return {}

    monkeypatch.setattr(invitation_delivery.smtplib, "SMTP", FakeSMTP)
    config = invitation_delivery.InvitationDeliveryConfig(
        public_url="https://support.example/control-plane",
        sender="support@example.test",
        smtp_host="mail.example.test",
        smtp_port=587,
        security="starttls",
        username="mailer",
        password="smtp-secret-never-returned",
    )

    invitation_delivery.send_invitation(
        config,
        recipient="builder@example.test",
        workspace_name="Support <Team>",
        invitation_id="a" * 32,
        token="t" * 43,
        expires_at="2026-01-01T01:00:00+00:00",
    )

    message = captured["message"]
    assert captured["host"] == "mail.example.test"
    assert captured["port"] == 587
    assert captured["timeout"] == 10
    assert captured["tls_context"] is not None
    assert captured["username"] == "mailer"
    assert captured["password"] == "smtp-secret-never-returned"
    assert message["To"] == "builder@example.test"
    assert message["Subject"] == "You have been invited to join a workspace"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert f"https://support.example/control-plane/#invitation={'a' * 32}&token={'t' * 43}" in body
    assert "smtp-secret-never-returned" not in body
    assert "Support <Team>" in body


def test_invitation_delivery_failure_does_not_disclose_raw_token(monkeypatch) -> None:
    class FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def ehlo(self):
            pass

        def starttls(self, *, context):
            pass

        def login(self, *_args):
            raise smtplib.SMTPAuthenticationError(535, b"invalid credentials")

    monkeypatch.setattr(invitation_delivery.smtplib, "SMTP", FakeSMTP)
    config = invitation_delivery.InvitationDeliveryConfig(
        public_url="https://support.example",
        sender="support@example.test",
        smtp_host="mail.example.test",
        smtp_port=587,
        security="starttls",
        username="mailer",
        password="secret",
    )

    with pytest.raises(invitation_delivery.InvitationDeliveryError) as failure:
        invitation_delivery.send_invitation(
            config,
            recipient="builder@example.test",
            workspace_name="Support Team",
            invitation_id="a" * 32,
            token="private-invitation-token",
            expires_at="2026-01-01T01:00:00+00:00",
        )
    assert "private-invitation-token" not in str(failure.value)
