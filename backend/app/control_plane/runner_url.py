"""Validation for user-configured support runner application URLs."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def normalize_runner_application_url(value: str | None) -> str | None:
    """Return a clean HTTPS URL; allow HTTP only on loopback for local use."""
    if value is None or not value.strip():
        return None
    candidate = value.strip()
    if len(candidate) > 2048:
        raise ValueError("Runner application URL cannot exceed 2048 characters.")
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError("Runner application URL must be a valid HTTPS origin.") from exc

    try:
        is_loopback = bool(host) and (
            ipaddress.ip_address(host).is_loopback
            if host.casefold() != "localhost"
            else True
        )
    except ValueError:
        is_loopback = False

    if (
        parsed.scheme.casefold() not in {"https", "http"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or parsed.query
        or parsed.fragment
        or (parsed.scheme.casefold() != "https" and not is_loopback)
        or any(character.isspace() for character in candidate)
    ):
        raise ValueError(
            "Runner application URL must be an HTTPS origin; HTTP is allowed only for loopback development."
        )

    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{netloc}{path}"
