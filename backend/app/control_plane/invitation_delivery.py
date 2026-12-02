"""Optional SMTP delivery for one-time workspace invitations."""

from __future__ import annotations

import html
import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import urlencode, urlsplit

from ..secret_sources import SecretSourceError, read_secret_from_env


class InvitationDeliveryConfigurationError(RuntimeError):
    """Invitation email is partially configured or unsafe."""


class InvitationDeliveryError(RuntimeError):
    """The configured mail service did not accept the invitation."""


@dataclass(frozen=True, slots=True)
class InvitationDeliveryConfig:
    public_url: str
    sender: str
    smtp_host: str
    smtp_port: int
    security: str
    username: str | None
    password: str | None

    @classmethod
    def from_env(cls) -> InvitationDeliveryConfig | None:
        names = (
            "CONTROL_PLANE_PUBLIC_URL",
            "CONTROL_PLANE_MAIL_FROM",
            "CONTROL_PLANE_SMTP_HOST",
            "CONTROL_PLANE_SMTP_USERNAME",
            "CONTROL_PLANE_SMTP_PASSWORD",
        )
        values = {name: os.getenv(name, "").strip() for name in names[:-1]}
        try:
            values[names[-1]] = read_secret_from_env(names[-1])
        except SecretSourceError as exc:
            raise InvitationDeliveryConfigurationError(
                "Invitation email password source is unavailable or invalid."
            ) from exc
        if not any(values.values()):
            return None
        if not all(values[name] for name in names[:3]):
            raise InvitationDeliveryConfigurationError(
                "Invitation email requires a public URL, sender address, and SMTP host."
            )
        if bool(values["CONTROL_PLANE_SMTP_USERNAME"]) != bool(
            values["CONTROL_PLANE_SMTP_PASSWORD"]
        ):
            raise InvitationDeliveryConfigurationError(
                "SMTP username and password must be configured together."
            )

        public_url = values["CONTROL_PLANE_PUBLIC_URL"].rstrip("/")
        security = os.getenv("CONTROL_PLANE_SMTP_SECURITY", "starttls").strip().lower()
        security = security or "starttls"
        default_smtp_port = "465" if security == "ssl" else "587"
        try:
            parsed = urlsplit(public_url)
            parsed_port = parsed.port
            port = int(os.getenv("CONTROL_PLANE_SMTP_PORT", default_smtp_port))
        except (TypeError, ValueError) as exc:
            raise InvitationDeliveryConfigurationError(
                "Invitation email URL or SMTP port is invalid."
            ) from exc
        loopback = bool(parsed.hostname) and parsed.hostname.casefold() in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        if (
            not parsed.hostname
            or (parsed_port is not None and not 1 <= parsed_port <= 65535)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(character.isspace() or ord(character) < 32 for character in public_url)
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        ):
            raise InvitationDeliveryConfigurationError(
                "The public control-plane URL must use HTTPS, or HTTP on loopback, without credentials or query parameters."
            )
        sender = values["CONTROL_PLANE_MAIL_FROM"]
        if not re.fullmatch(r"[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+", sender):
            raise InvitationDeliveryConfigurationError(
                "The control-plane invitation sender address is invalid."
            )
        smtp_host = values["CONTROL_PLANE_SMTP_HOST"]
        if (
            len(smtp_host) > 253
            or any(character.isspace() or ord(character) < 33 for character in smtp_host)
            or any(character in smtp_host for character in "/\\@")
        ):
            raise InvitationDeliveryConfigurationError("The SMTP host is invalid.")
        if not 1 <= port <= 65535:
            raise InvitationDeliveryConfigurationError("The SMTP port is invalid.")
        if security not in {"starttls", "ssl"}:
            raise InvitationDeliveryConfigurationError(
                "SMTP must use STARTTLS or implicit TLS."
            )
        return cls(
            public_url=public_url,
            sender=sender,
            smtp_host=smtp_host,
            smtp_port=port,
            security=security,
            username=values["CONTROL_PLANE_SMTP_USERNAME"] or None,
            password=values["CONTROL_PLANE_SMTP_PASSWORD"] or None,
        )


def manual_invitation_delivery_allowed() -> bool:
    """Allow raw invite-token delivery only in explicitly configured development."""
    environment = os.getenv("CONTROL_PLANE_ENVIRONMENT", "production").strip().lower()
    allow_manual = os.getenv("CONTROL_PLANE_ALLOW_MANUAL_INVITES", "false").strip().lower()
    return environment == "development" and allow_manual in {"1", "true", "yes"}


def send_invitation(
    config: InvitationDeliveryConfig,
    *,
    recipient: str,
    workspace_name: str,
    invitation_id: str,
    token: str,
    expires_at: str,
) -> None:
    """Deliver a single-use invitation without persisting its raw token."""
    query = urlencode({"invitation": invitation_id, "token": token})
    link = f"{config.public_url}/#{query}"
    plain_name = re.sub(r"[\r\n\x00-\x1f]+", " ", workspace_name).strip()
    safe_name = html.escape(plain_name)
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = recipient
    message["Subject"] = "You have been invited to join a workspace"
    message.set_content(
        f"You have been invited to join {plain_name}.\n\n"
        f"Accept the invitation before {expires_at}:\n{link}\n\n"
        "If you were not expecting this invitation, you can ignore this email."
    )
    message.add_alternative(
        "<html><body>"
        f"<p>You have been invited to join <strong>{safe_name}</strong>.</p>"
        f'<p><a href="{html.escape(link, quote=True)}">Accept invitation</a></p>'
        f"<p>This invitation expires at {html.escape(expires_at)}.</p>"
        "<p>If you were not expecting this invitation, you can ignore this email.</p>"
        "</body></html>",
        subtype="html",
    )
    try:
        context = ssl.create_default_context()
        if config.security == "ssl":
            with smtplib.SMTP_SSL(
                config.smtp_host,
                config.smtp_port,
                timeout=10,
                context=context,
            ) as client:
                _send_message(client, config, message)
        else:
            with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=10) as client:
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
                _send_message(client, config, message)
    except (OSError, smtplib.SMTPException) as exc:
        raise InvitationDeliveryError(
            "The invitation email could not be accepted by the configured mail service."
        ) from exc


def _send_message(
    client: smtplib.SMTP,
    config: InvitationDeliveryConfig,
    message: EmailMessage,
) -> None:
    if config.username is not None and config.password is not None:
        client.login(config.username, config.password)
    refused = client.send_message(message)
    if refused:
        raise InvitationDeliveryError(
            "The configured mail service rejected the invitation recipient."
        )
