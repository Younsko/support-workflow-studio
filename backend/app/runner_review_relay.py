"""Outbound encrypted review relay worker for remote runners."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import HTTPException

from .http_ssl import ssl_verify_context
from .runner_auth import _ALL_ROLES, RunnerAuthConfig, RunnerAuthConfigurationError
from .runner_heartbeat import RunnerHeartbeatConfig, RunnerHeartbeatConfigurationError

_LOGGER = logging.getLogger(__name__)
_MAX_POLL_REQUESTS = 10


def _normalize_relay_signature(signature: str) -> str:
    """Convert base64url, base64, or hex 64-byte P1363 signatures to unpadded base64url."""
    if re.fullmatch(r"[A-Za-z0-9_-]{86}", signature):
        return signature
    raw: bytes | None = None
    if re.fullmatch(r"[0-9a-fA-F]{128}", signature):
        raw = bytes.fromhex(signature)
    elif re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", signature):
        try:
            raw = base64.b64decode(signature + "=" * (-len(signature) % 4), altchars=b"-_", validate=True)
        except (ValueError, binascii.Error):
            raw = None
    elif re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", signature):
        try:
            raw = base64.b64decode(signature + "=" * (-len(signature) % 4), validate=True)
        except (ValueError, binascii.Error):
            raw = None
    if raw is None or len(raw) != 64:
        return ""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _map_http_exception_to_relay_error(exc: HTTPException) -> tuple[int, str]:
    detail = str(exc.detail or "").casefold()
    status = int(exc.status_code)
    if status == 401:
        return 401, "invalid_signature"
    if status == 403:
        if "revoked" in detail:
            return 403, "device_revoked"
        return 403, "device_untrusted"
    if status == 404:
        return 404, "case_unavailable"
    if status == 409:
        if "already been used" in detail:
            return 409, "replay_detected"
        if "changed while preparing" in detail:
            return 409, "concurrent_modification"
        if "snapshot" in detail or "external ticket changed" in detail:
            return 409, "stale_ticket_snapshot"
        return 409, "run_not_eligible"
    if status == 422:
        return 422, "invalid_request"
    if status == 429:
        return 429, "rate_limited"
    if status == 503:
        if "encryption" in detail:
            return 503, "crypto_unavailable"
        if "storage" in detail:
            return 503, "runner_storage_unavailable"
        return 503, "runner_auth_unavailable"
    if status == 502:
        return 503, "upstream_error"
    return 500, "upstream_error"


async def poll_and_process_relay_once(
    config: RunnerHeartbeatConfig,
    auth_config: RunnerAuthConfig,
    *,
    envelope_builder: Callable[..., Awaitable[dict[str, object]]],
    transport: httpx.AsyncBaseTransport | None = None,
    limit: int = _MAX_POLL_REQUESTS,
) -> dict[str, object]:
    """Claim pending opaque review requests from the control plane and submit encrypted envelopes."""
    if not 1 <= limit <= 50:
        raise ValueError("Relay poll limit must be between 1 and 50.")
    poll_url = f"{config.api_url}/api/v1/runners/{config.runner_id}/review-relay/requests"
    respond_url = f"{config.api_url}/api/v1/runners/{config.runner_id}/review-relay/responses"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=3.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl_verify_context(),
            transport=transport,
        ) as client:
            poll_response = await client.get(
                poll_url,
                params={"limit": limit},
                headers={"X-Runner-Token": config.token},
            )
            if poll_response.status_code in {401, 403}:
                return {"status": "credential_rejected", "processed": 0}
            if poll_response.status_code != 200:
                return {"status": "unavailable", "processed": 0}
            try:
                body = poll_response.json()
                requests = body.get("requests") if isinstance(body, dict) else None
                if not isinstance(requests, list) or len(requests) > limit:
                    return {"status": "invalid_response", "processed": 0}
            except (ValueError, TypeError):
                return {"status": "invalid_response", "processed": 0}
            if not requests:
                return {"status": "idle", "processed": 0}

            processed = 0
            for item in requests:
                if not isinstance(item, dict):
                    continue
                request_id = item.get("request_id")
                lease_owner = item.get("lease_owner")
                if not isinstance(request_id, str) or not request_id:
                    continue
                response_payload: dict[str, Any]
                try:
                    workspace_id = item.get("workspace_id")
                    runner_id = item.get("runner_id")
                    requester_subject = item.get("requester_subject")
                    requester_role = item.get("requester_role")
                    device_id = item.get("device_id")
                    run_id = item.get("run_id")
                    approval_version = item.get("approval_version")
                    source_snapshot_hash = item.get("source_snapshot_hash")
                    expires_at = item.get("expires_at")
                    raw_signature = item.get("signature")
                    if (
                        workspace_id != auth_config.identity.workspace_id
                        or runner_id != auth_config.identity.runner_id
                        or not isinstance(requester_subject, str)
                        or not requester_subject
                        or requester_role not in _ALL_ROLES
                        or not isinstance(device_id, str)
                        or not isinstance(run_id, str)
                        or isinstance(approval_version, bool)
                        or not isinstance(approval_version, int)
                        or approval_version < 0
                        or not isinstance(source_snapshot_hash, str)
                        or not isinstance(expires_at, str)
                        or not isinstance(raw_signature, str)
                    ):
                        raise HTTPException(status_code=422, detail="Invalid relay request.")
                    normalized_sig = _normalize_relay_signature(raw_signature)
                    if not normalized_sig:
                        raise HTTPException(status_code=422, detail="Invalid relay signature.")
                    member_id = auth_config.actor_id(requester_subject)
                    actor = {
                        "workspace_id": workspace_id,
                        "runner_id": runner_id,
                        "actor_id": member_id,
                        "role": requester_role,
                    }
                    envelope = await envelope_builder(
                        actor,
                        device_id=device_id,
                        run_id=run_id,
                        approval_version=approval_version,
                        source_snapshot_hash=source_snapshot_hash,
                        request_id=request_id,
                        expires_at=expires_at,
                        signature=normalized_sig,
                    )
                    response_payload = {
                        "request_id": request_id,
                        "status": "completed",
                        "envelope": envelope,
                    }
                except HTTPException as exc:
                    error_status, error_code = _map_http_exception_to_relay_error(exc)
                    response_payload = {
                        "request_id": request_id,
                        "status": "rejected",
                        "error_status": error_status,
                        "error_code": error_code,
                    }
                except Exception as exc:  # noqa: BLE001 - never forward raw runner exceptions to CP.
                    _LOGGER.warning("Private review relay envelope generation failed (%s).", type(exc).__name__)
                    response_payload = {
                        "request_id": request_id,
                        "status": "rejected",
                        "error_status": 500,
                        "error_code": "upstream_error",
                    }
                if isinstance(lease_owner, str) and lease_owner:
                    response_payload["lease_owner"] = lease_owner
                await client.post(
                    respond_url,
                    headers={
                        "X-Runner-Token": config.token,
                        "Content-Type": "application/json",
                    },
                    json=response_payload,
                )
                processed += 1
    except httpx.HTTPError:
        return {"status": "unreachable", "processed": 0}
    return {"status": "processed", "processed": processed}


async def relay_loop(
    *,
    envelope_builder: Callable[..., Awaitable[dict[str, object]]],
    store_getter: Callable[[], object | None] | None = None,
    refresh_configuration: Callable[[], None] | None = None,
    idle_interval_seconds: float = 0.3,
    unconfigured_interval_seconds: float = 5.0,
) -> None:
    """Continuously poll the control-plane relay when remote runner auth & heartbeat are enabled."""
    while True:
        delay = idle_interval_seconds
        try:
            if refresh_configuration is not None:
                refresh_configuration()
            config = RunnerHeartbeatConfig.from_env()
            auth_config = RunnerAuthConfig.from_env()
            store = store_getter() if store_getter is not None else True
            if config is None or auth_config is None or store is None:
                delay = unconfigured_interval_seconds
            else:
                result = await poll_and_process_relay_once(
                    config,
                    auth_config,
                    envelope_builder=envelope_builder,
                )
                processed = result.get("processed")
                if isinstance(processed, int) and processed > 0:
                    delay = 0.0
                elif result.get("status") in {"unreachable", "unavailable", "credential_rejected"}:
                    delay = unconfigured_interval_seconds
        except (RunnerHeartbeatConfigurationError, RunnerAuthConfigurationError):
            delay = unconfigured_interval_seconds
        except Exception as exc:  # noqa: BLE001 - keep worker resilient across transient errors.
            _LOGGER.warning("Private review relay worker cycle failed (%s).", type(exc).__name__)
            delay = unconfigured_interval_seconds
        await asyncio.sleep(delay)
