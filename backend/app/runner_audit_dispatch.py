"""At-least-once delivery of metadata-only runner audit events."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx

from .http_ssl import ssl_verify_context
from .runner_heartbeat import RunnerHeartbeatConfig, RunnerHeartbeatConfigurationError
from .store import RunAuditEvent

_MAX_BATCH = 100
_MAX_RESPONSE_BYTES = 64_000
_SAFE_EVENT_KEYS = tuple(RunAuditEvent.model_fields)


class AuditOutboxStore(Protocol):
    def claim_run_event_outbox(
        self,
        *,
        lease_owner: str,
        now: datetime,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[dict[str, object]]: ...

    def acknowledge_run_event_outbox(
        self, event_id: str, lease_token: str, now: datetime
    ) -> bool: ...

    def release_run_event_outbox(
        self,
        event_id: str,
        lease_token: str,
        *,
        now: datetime,
        available_at: datetime,
        error_code: str | None = None,
        pause_authorization: bool = False,
    ) -> bool: ...


def _safe_payload(event: dict[str, object]) -> dict[str, object]:
    """Validate and project only the public, metadata-only event schema."""
    candidate = {key: event[key] for key in _SAFE_EVENT_KEYS if key in event}
    return RunAuditEvent.model_validate(candidate).model_dump(
        mode="json", exclude_none=True
    )


def _retry_delay(attempts: object) -> int:
    try:
        count = max(1, min(int(attempts), 9))
    except (TypeError, ValueError):
        count = 1
    return min(300, 2**count)


def _release_claims(
    store: AuditOutboxStore,
    events: list[dict[str, object]],
    *,
    now: datetime,
    error_code: str,
    delay_seconds: int | None = None,
    pause_authorization: bool = False,
) -> int:
    released = 0
    for event in events:
        event_id = event.get("event_id")
        lease_token = event.get("lease_token")
        if not isinstance(event_id, str) or not isinstance(lease_token, str):
            continue
        available_at = now + timedelta(
            seconds=delay_seconds or _retry_delay(event.get("attempts"))
        )
        if store.release_run_event_outbox(
            event_id,
            lease_token,
            now=now,
            available_at=available_at,
            error_code=error_code,
            pause_authorization=pause_authorization,
        ):
            released += 1
    return released


async def dispatch_once(
    config: RunnerHeartbeatConfig,
    store: AuditOutboxStore,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, object]:
    """Send one bounded outbox batch; only server-accepted IDs are acked.

    Delivery is at-least-once. The control plane must accept duplicate event IDs
    idempotently because a network interruption can happen after persistence but
    before this runner receives the acknowledgement.
    """
    if not 1 <= limit <= _MAX_BATCH:
        raise ValueError(f"limit must be between 1 and {_MAX_BATCH}.")
    timestamp = (now or datetime.now(UTC)).astimezone(UTC)
    claimed = store.claim_run_event_outbox(
        lease_owner=config.runner_id,
        now=timestamp,
        limit=limit,
        lease_seconds=60,
    )
    if not claimed:
        return {"status": "idle", "claimed": 0, "delivered": 0, "released": 0}

    try:
        events = [_safe_payload(event) for event in claimed]
    except (TypeError, ValueError):
        released = _release_claims(
            store, claimed, now=timestamp, error_code="invalid_event"
        )
        return {
            "status": "invalid_event",
            "claimed": len(claimed),
            "delivered": 0,
            "released": released,
        }

    endpoint = (
        f"{config.api_url}/api/v1/runners/{config.runner_id}/events"
    )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=3.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl_verify_context(),
            transport=transport,
        ) as client:
            response = await client.post(
                endpoint,
                headers={
                    "X-Runner-Token": config.token,
                    "Content-Type": "application/json",
                },
                json={"events": events},
            )
    except httpx.HTTPError:
        released = _release_claims(
            store, claimed, now=timestamp, error_code="delivery_unreachable"
        )
        return {
            "status": "unreachable",
            "claimed": len(claimed),
            "delivered": 0,
            "released": released,
        }

    if response.status_code not in {200, 201, 207}:
        authorization_denied = response.status_code in {401, 403}
        code = "authorization_denied" if authorization_denied else "remote_rejected"
        released = _release_claims(
            store,
            claimed,
            now=timestamp,
            error_code=code,
            pause_authorization=authorization_denied,
        )
        return {
            "status": "authorization_paused" if authorization_denied else "rejected",
            "http_status": response.status_code,
            "claimed": len(claimed),
            "delivered": 0,
            "released": released,
            "paused": released if authorization_denied else 0,
        }

    if len(response.content) > _MAX_RESPONSE_BYTES:
        released = _release_claims(
            store, claimed, now=timestamp, error_code="invalid_response"
        )
        return {
            "status": "invalid_response",
            "claimed": len(claimed),
            "delivered": 0,
            "released": released,
        }
    try:
        body = response.json()
        accepted_ids = body.get("accepted_event_ids") if isinstance(body, dict) else None
        if (
            not isinstance(accepted_ids, list)
            or len(accepted_ids) > len(claimed)
            or any(not isinstance(value, str) for value in accepted_ids)
            or len(set(accepted_ids)) != len(accepted_ids)
        ):
            raise ValueError("Invalid accepted event ID list.")
        claimed_ids = {str(item.get("event_id")) for item in claimed}
        if not set(accepted_ids) <= claimed_ids:
            raise ValueError("Response acknowledged an unknown event ID.")
    except (ValueError, TypeError):
        released = _release_claims(
            store, claimed, now=timestamp, error_code="invalid_response"
        )
        return {
            "status": "invalid_response",
            "claimed": len(claimed),
            "delivered": 0,
            "released": released,
        }

    accepted = set(accepted_ids)
    delivered = 0
    released = 0
    ack_conflicts: list[dict[str, object]] = []
    by_id = {str(item.get("event_id")): item for item in claimed}
    for event_id in accepted:
        lease_token = by_id[event_id].get("lease_token")
        if isinstance(lease_token, str) and store.acknowledge_run_event_outbox(
            event_id, lease_token, timestamp
        ):
            delivered += 1
        else:
            ack_conflicts.append(by_id[event_id])
    remaining = [item for item in claimed if str(item.get("event_id")) not in accepted]
    if remaining:
        released = _release_claims(
            store, remaining, now=timestamp, error_code="not_accepted"
        )
    if ack_conflicts:
        return {
            "status": "ack_conflict",
            "claimed": len(claimed),
            "delivered": delivered,
            "released": released,
        }
    return {
        "status": "delivered" if not remaining else "partial",
        "claimed": len(claimed),
        "delivered": delivered,
        "released": released,
    }


async def dispatch_loop(
    store_getter: Callable[[], AuditOutboxStore | None],
    state: dict[str, object],
    *,
    refresh_configuration: Callable[[], None] | None = None,
) -> None:
    """Poll the local durable outbox only when runner delivery is configured."""
    while True:
        try:
            if refresh_configuration is not None:
                refresh_configuration()
            config = RunnerHeartbeatConfig.from_env()
            store = store_getter()
            if config is None or store is None:
                state.update(
                    enabled=False,
                    status="not_configured" if config is None else "storage_unavailable",
                    last_attempt_at=None,
                    last_success_at=None,
                    claimed=0,
                    delivered=0,
                    released=0,
                    last_error=None,
                )
                delay = 15
            else:
                state.update(enabled=True, status="checking", last_error=None)
                state["last_attempt_at"] = datetime.now(UTC).isoformat()
                result = await dispatch_once(config, store)
                state.update(result)
                state["enabled"] = True
                if result["status"] in {"idle", "delivered"}:
                    state["last_success_at"] = datetime.now(UTC).isoformat()
                    state["last_error"] = None
                else:
                    state["last_error"] = str(result["status"])
                delay = min(config.interval_seconds, 60)
        except RunnerHeartbeatConfigurationError:
            state.update(
                enabled=False,
                status="misconfigured",
                last_error="Control-plane runner settings are incomplete or invalid.",
            )
            delay = 15
        except Exception:  # noqa: BLE001 - keep transient driver failures from stopping the worker loop.
            state.update(enabled=True, status="unavailable", last_error="Outbox delivery is unavailable.")
            delay = 15
        await asyncio.sleep(delay)


def initial_dispatch_state() -> dict[str, object]:
    return {
        "enabled": False,
        "status": "not_configured",
        "last_attempt_at": None,
        "last_success_at": None,
        "claimed": 0,
        "delivered": 0,
        "released": 0,
        "paused": 0,
        "last_error": None,
    }
