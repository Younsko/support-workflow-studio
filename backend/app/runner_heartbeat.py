"""Opt-in, metadata-only runner heartbeat to the workspace control plane."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from .http_ssl import ssl_verify_context
from .secret_sources import SecretSourceError, read_secret_from_env

_RUNNER_ID = re.compile(r"^[a-f0-9]{32}$")
_RUNNER_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_LOGGER = logging.getLogger(__name__)


class RunnerHeartbeatConfigurationError(RuntimeError):
    """The optional runner heartbeat settings are incomplete or unsafe."""


@dataclass(frozen=True, slots=True)
class RunnerHeartbeatConfig:
    api_url: str
    runner_id: str
    token: str
    interval_seconds: int

    @classmethod
    def from_env(cls) -> RunnerHeartbeatConfig | None:
        try:
            token = read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN")
        except SecretSourceError as exc:
            raise RunnerHeartbeatConfigurationError("The runner credential source is invalid.") from exc
        if not token:
            return None
        return cls.from_values(
            os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
            os.getenv("SUPPORT_RUNNER_ID", ""),
            token,
            os.getenv("SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS", "60"),
        )

    @classmethod
    def from_values(
        cls, api_url: str, runner_id: str, token: str, interval_seconds: str | int
    ) -> RunnerHeartbeatConfig:
        token = token.strip()
        if not _RUNNER_TOKEN.fullmatch(token):
            raise RunnerHeartbeatConfigurationError(
                "The control-plane runner credential must be a 32 to 128 character URL-safe token."
            )

        api_url = api_url.strip()
        try:
            parsed = urlsplit(api_url)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise RunnerHeartbeatConfigurationError(
                "The control-plane API URL is invalid."
            ) from exc
        try:
            loopback = bool(hostname) and (
                ipaddress.ip_address(hostname).is_loopback
                if hostname != "localhost"
                else True
            )
        except ValueError:
            loopback = False
        if (
            not hostname
            or (port is not None and not 1 <= port <= 65535)
            or any(character.isspace() or ord(character) < 32 for character in api_url)
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        ):
            raise RunnerHeartbeatConfigurationError(
                "The control-plane API URL must use HTTPS, or HTTP on loopback, without a path or credentials."
            )

        runner_id = runner_id.strip()
        if not _RUNNER_ID.fullmatch(runner_id):
            raise RunnerHeartbeatConfigurationError(
                "A valid enrolled runner ID is required for control-plane heartbeats."
            )
        try:
            interval = int(interval_seconds)
        except ValueError as exc:
            raise RunnerHeartbeatConfigurationError(
                "The runner heartbeat interval must be an integer from 30 to 3600 seconds."
            ) from exc
        if not 30 <= interval <= 3600:
            raise RunnerHeartbeatConfigurationError(
                "The runner heartbeat interval must be between 30 and 3600 seconds."
            )
        return cls(api_url.rstrip("/"), runner_id, token, interval)


def initial_heartbeat_state() -> dict[str, object]:
    return {
        "enabled": False,
        "status": "not_configured",
        "last_attempt_at": None,
        "last_success_at": None,
        "interval_seconds": None,
        "last_error": None,
    }


async def heartbeat_once(
    config: RunnerHeartbeatConfig,
    state: dict[str, object],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    persist_pending_credential: Callable[[str], None] | None = None,
    promote_pending_credential: Callable[[str], None] | None = None,
    discard_pending_credential: Callable[[], None] | None = None,
) -> None:
    """Send one credential-redacted heartbeat and update non-secret status."""
    state.update(
        enabled=True,
        status="checking",
        last_attempt_at=datetime.now(UTC).isoformat(),
        interval_seconds=config.interval_seconds,
        last_error=None,
        credential_renewed=False,
    )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl_verify_context(),
            transport=transport,
        ) as client:
            response = await client.post(
                f"{config.api_url}/api/v1/runners/{config.runner_id}/heartbeat",
                headers={"X-Runner-Token": config.token},
            )
    except httpx.HTTPError:
        state.update(status="unreachable", last_error="Control plane is unreachable.")
        return

    if response.status_code in {401, 403}:
        state.update(
            status="credential_rejected",
            last_error="The runner credential was rejected; reconnect this runner.",
        )
        return
    if response.status_code != 200:
        state.update(
            status="unavailable",
            last_error=f"Control plane returned HTTP {response.status_code}.",
        )
        return
    try:
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError
        heartbeat_at = payload.get("last_heartbeat_at")
        if payload.get("runner_id") != config.runner_id:
            raise ValueError
        if not isinstance(heartbeat_at, str):
            raise TypeError
        parsed_heartbeat_at = datetime.fromisoformat(heartbeat_at)
        if parsed_heartbeat_at.tzinfo is None:
            raise ValueError
        age_seconds = (
            parsed_heartbeat_at.astimezone(UTC) - datetime.now(UTC)
        ).total_seconds()
        if abs(age_seconds) > 5 * 60:
            raise ValueError
    except (TypeError, ValueError):
        state.update(
            status="unavailable",
            last_error="Control plane returned an invalid heartbeat response.",
        )
        return
    state.update(
        status="healthy",
        last_success_at=datetime.now(UTC).isoformat(),
        last_error=None,
    )
    try:
        pending = read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING")
    except SecretSourceError:
        state.update(status="renewal_required", last_error="Runner credential renewal secret is unavailable.")
        return
    renewal_due = payload.get("credential_renewal_due") is True
    if renewal_due or pending:
        if not pending:
            pending = secrets.token_urlsafe(32)
            if persist_pending_credential is None:
                state.update(
                    status="renewal_required",
                    last_error="Runner credential renewal needs local secret persistence.",
                )
                return
            try:
                persist_pending_credential(pending)
            except Exception:  # noqa: BLE001 - keep the current credential active on disk errors.
                state.update(
                    status="renewal_required",
                    last_error="Runner credential renewal could not be saved locally.",
                )
                return
        if not _RUNNER_TOKEN.fullmatch(pending) or pending == config.token:
            state.update(
                status="renewal_required",
                last_error="The saved pending runner credential is invalid.",
            )
            return
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(5.0, connect=2.0),
                follow_redirects=False,
                trust_env=False,
                verify=ssl_verify_context(),
                transport=transport,
            ) as client:
                renewed = await client.post(
                    f"{config.api_url}/api/v1/runners/{config.runner_id}/credential/renew",
                    headers={
                        "X-Runner-Token": config.token,
                        "X-Runner-Pending-Token": pending,
                    },
                )
        except httpx.HTTPError:
            state.update(
                status="renewal_pending",
                last_error="Credential renewal is pending; it will retry safely.",
            )
            return
        if renewed.status_code in {401, 403}:
            state.update(
                status="credential_rejected",
                last_error="The runner credential was rejected; reconnect this runner.",
            )
            return
        if renewed.status_code != 200:
            state.update(
                status="renewal_pending",
                last_error="Credential renewal is pending; it will retry safely.",
            )
            return
        try:
            renewed_payload = renewed.json()
            renewed_expiry = renewed_payload.get("expires_at")
            credential_renewed = renewed_payload.get("credential_renewed")
            if (
                renewed_payload.get("runner_id") != config.runner_id
                or not isinstance(credential_renewed, bool)
                or not isinstance(renewed_expiry, str)
                or datetime.fromisoformat(renewed_expiry).tzinfo is None
            ):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            state.update(
                status="renewal_pending",
                last_error="Credential renewal was not confirmed; it will retry safely.",
            )
            return
        if not credential_renewed:
            if discard_pending_credential is not None:
                try:
                    discard_pending_credential()
                except Exception:  # noqa: BLE001 - preserve the old credential if local cleanup fails.
                    state.update(
                        status="renewal_pending",
                        last_error="The unused pending credential could not be cleared locally.",
                    )
                    return
            state.update(status="healthy", last_error=None)
            return
        if promote_pending_credential is None:
            state.update(
                status="renewal_pending",
                last_error="The renewed credential could not be activated locally.",
            )
            return
        try:
            promote_pending_credential(pending)
        except Exception:  # noqa: BLE001 - retry uses the same durable pending token.
            state.update(
                status="renewal_pending",
                last_error="The renewed credential could not be activated locally.",
            )
            return
        state.update(
            status="healthy",
            credential_renewed=True,
            last_error=None,
        )


async def heartbeat_loop(
    state: dict[str, object],
    *,
    refresh_configuration: Callable[[], None] | None = None,
    claim_periodic_task: Callable[[int], Awaitable[bool]] | None = None,
    finish_periodic_task: Callable[[int], Awaitable[None]] | None = None,
    persist_pending_credential: Callable[[str], None] | None = None,
    promote_pending_credential: Callable[[str], None] | None = None,
    discard_pending_credential: Callable[[], None] | None = None,
    persist_status: Callable[[dict[str, object]], Awaitable[None]] | None = None,
) -> None:
    """Keep running across transient control-plane failures and config changes."""
    while True:
        persist_status_this_cycle = False
        owns_heartbeat_cycle = False
        try:
            if refresh_configuration is not None:
                refresh_configuration()
            config = RunnerHeartbeatConfig.from_env()
            if config is None:
                state.update(initial_heartbeat_state())
                persist_status_this_cycle = True
                delay = 15
            else:
                claimed = (
                    await claim_periodic_task(config.interval_seconds)
                    if claim_periodic_task is not None
                    else True
                )
                if not claimed:
                    if state.get("last_success_at") is None:
                        state.update(
                            enabled=True,
                            status="coordinated",
                            interval_seconds=config.interval_seconds,
                            last_error=None,
                        )
                    delay = min(config.interval_seconds, 15)
                else:
                    owns_heartbeat_cycle = True
                    persist_status_this_cycle = True
                    try:
                        renewal_callbacks = {}
                        if persist_pending_credential is not None:
                            renewal_callbacks["persist_pending_credential"] = (
                                persist_pending_credential
                            )
                        if promote_pending_credential is not None:
                            renewal_callbacks["promote_pending_credential"] = (
                                promote_pending_credential
                            )
                        if discard_pending_credential is not None:
                            renewal_callbacks["discard_pending_credential"] = (
                                discard_pending_credential
                            )
                        await heartbeat_once(config, state, **renewal_callbacks)
                    finally:
                        if finish_periodic_task is not None:
                            await finish_periodic_task(config.interval_seconds)
                    delay = config.interval_seconds
        except RunnerHeartbeatConfigurationError:
            state.update(
                enabled=False,
                status="misconfigured",
                interval_seconds=None,
                last_error="Control-plane runner settings are incomplete or invalid.",
            )
            persist_status_this_cycle = True
            delay = 15
        except Exception:  # noqa: BLE001 - keep the heartbeat alive if refresh or transport setup fails.
            state.update(
                enabled=True,
                status="unavailable",
                last_error="Runner heartbeat configuration is temporarily unavailable.",
            )
            persist_status_this_cycle = owns_heartbeat_cycle
            delay = 15
        if persist_status is not None and persist_status_this_cycle:
            try:
                await persist_status(dict(state))
            except Exception as exc:  # noqa: BLE001 - durable status must not stop heartbeat retries.
                _LOGGER.warning("Unable to persist runner heartbeat status (%s)", type(exc).__name__)
        await asyncio.sleep(delay)
