"""Authenticated metadata-only control-plane API with opaque encrypted review relay.

Run this ASGI app separately from the ticket runner. It accepts identity and
workspace metadata plus opaque, client-signed/device-encrypted review relay
envelopes. Plaintext ticket content stays in the support runner and is never
readable by the control plane.
"""

# FastAPI dependency calls in defaults are its standard injection syntax.
# ruff: noqa: B008

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
import os
import re
import secrets
import threading
import unicodedata
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..http_ssl import ssl_verify_context
from ..secret_sources import SecretSourceError, read_secret_from_env
from .auth import (
    CONTROL_PLANE_SESSION_COOKIE,
    AuthenticationError,
    AuthenticationUnavailable,
    OIDCConfig,
    Principal,
    current_principal,
    require_same_origin,
    verify_access_token,
    verify_id_token,
)
from .invitation_delivery import (
    InvitationDeliveryConfig,
    InvitationDeliveryConfigurationError,
    InvitationDeliveryError,
    manual_invitation_delivery_allowed,
    send_invitation,
)
from .runner_url import normalize_runner_application_url
from .session_tokens import (
    SessionSigningConfig,
    SessionTokenConfigurationError,
    SessionTokenInvalid,
    issue_workspace_session,
    public_jwks,
    verify_workspace_session_with_signing_config,
)
from .store import (
    InvitationInvalid,
    MembershipDenied,
    PostgresControlPlaneStore,
    RateLimitExceeded,
    RunnerCredentialInvalid,
    RunnerHandoffInvalid,
    RunnerSessionGrant,
    RunnerSessionHandoffGrant,
    WorkspaceConflict,
    WorkspaceNotFound,
)

Role = Literal["Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"]
_EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,58}[a-z0-9])$")
_AUDIT_RETENTION_SWEEP_INTERVAL_SECONDS = 3600
CONTROL_PLANE_REFRESH_COOKIE = "__Secure-support-workflow-refresh"
_MAX_BROWSER_REFRESH_AGE_SECONDS = 30 * 24 * 60 * 60


@asynccontextmanager
async def _control_plane_lifespan(app: FastAPI):
    async def retention_sweeper() -> None:
        while True:
            await asyncio.sleep(_AUDIT_RETENTION_SWEEP_INTERVAL_SECONDS)
            control_store = app.state.control_plane_store
            if not isinstance(control_store, PostgresControlPlaneStore):
                continue
            try:
                await asyncio.to_thread(control_store.purge_expired_audit_events)
            except Exception as exc:  # noqa: BLE001 - keep transient DB errors from stopping future sweeps.
                logging.getLogger(__name__).warning(
                    "Workspace audit-retention sweep failed (%s).",
                    type(exc).__name__,
                )
            try:
                await asyncio.to_thread(
                    control_store.purge_expired_runner_session_handoffs
                )
            except Exception as exc:  # noqa: BLE001 - retry transient cleanup errors next hour.
                logging.getLogger(__name__).warning(
                    "Expired runner-handoff cleanup failed (%s).",
                    type(exc).__name__,
                )
            try:
                await asyncio.to_thread(
                    control_store.purge_expired_review_relay_requests
                )
            except Exception as exc:  # noqa: BLE001 - retry transient cleanup errors next hour.
                logging.getLogger(__name__).warning(
                    "Expired review-relay cleanup failed (%s).",
                    type(exc).__name__,
                )

    task = asyncio.create_task(retention_sweeper())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


class WorkspaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    slug: str | None = Field(default=None, min_length=3, max_length=60)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Workspace name cannot be blank.")
        return value

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _SLUG_PATTERN.fullmatch(value):
            raise ValueError(
                "Slug must use lowercase letters, numbers, and internal hyphens."
            )
        return value


class InvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    role: Role
    expires_in_hours: int = Field(default=168, ge=1, le=168)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().casefold()
        if not _EMAIL_PATTERN.fullmatch(value):
            raise ValueError("A valid email address is required.")
        return value


class InvitationRedeem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=32, max_length=128)


class BrowserAuthorizationCode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=8, max_length=4096, repr=False)
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$", repr=False)
    nonce: str = Field(pattern=r"^[A-Za-z0-9_-]{32,128}$", repr=False)


def _browser_refresh_max_age(tokens: dict[str, object]) -> int | None:
    raw_age = tokens.get("refresh_expires_in")
    if raw_age is None:
        return None
    if isinstance(raw_age, bool) or not isinstance(raw_age, int) or raw_age <= 0:
        raise AuthenticationError("The refresh token lifetime is invalid.")
    return min(raw_age, _MAX_BROWSER_REFRESH_AGE_SECONDS)


def _set_browser_refresh_cookie(
    response: Response, token: str, *, max_age: int | None
) -> None:
    response.set_cookie(
        key=CONTROL_PLANE_REFRESH_COOKIE,
        value=token,
        max_age=max_age,
        path="/api/v1/auth",
        secure=True,
        httponly=True,
        samesite="strict",
    )


def _clear_browser_auth_cookies(response: Response) -> None:
    response.delete_cookie(
        key=CONTROL_PLANE_SESSION_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    response.delete_cookie(
        key=CONTROL_PLANE_REFRESH_COOKIE,
        path="/api/v1/auth",
        secure=True,
        httponly=True,
        samesite="strict",
    )


class MemberRoleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role


class RunnerEnrollmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    expires_in_days: int = Field(default=90, ge=1, le=90)
    app_url: str | None = Field(default=None, max_length=2048)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Runner name cannot be blank.")
        return value

    @field_validator("app_url")
    @classmethod
    def validate_app_url(cls, value: str | None) -> str | None:
        return normalize_runner_application_url(value)


class RunnerApplicationUrlUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_url: str | None = Field(..., max_length=2048)

    @field_validator("app_url")
    @classmethod
    def validate_app_url(cls, value: str | None) -> str | None:
        return normalize_runner_application_url(value)


class AuditRetentionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    retention_days: int = Field(ge=30, le=3650)


class RunnerActionAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "read_support_data",
        "edit_workflow",
        "operate_ticket",
        "approve_draft",
        "manage_connections",
        "manage_retention_policy",
        "publish_ticket_reply",
        "bootstrap_review_device",
        "approve_review_device",
    ]


RelayErrorCode = Literal[
    "invalid_request",
    "invalid_signature",
    "device_untrusted",
    "device_revoked",
    "replay_detected",
    "rate_limited",
    "run_not_eligible",
    "case_unavailable",
    "stale_ticket_snapshot",
    "concurrent_modification",
    "crypto_unavailable",
    "runner_auth_unavailable",
    "runner_storage_unavailable",
    "upstream_error",
]
RelayErrorStatus = Literal[401, 403, 404, 409, 422, 429, 500, 503]

_RELAY_ERROR_MESSAGES: dict[str, str] = {
    "invalid_request": "The private review request is malformed or expired.",
    "invalid_signature": "The private review request proof is invalid.",
    "device_untrusted": "An approved review device for this member is required.",
    "device_revoked": "The review device was revoked or is no longer trusted.",
    "replay_detected": "This private review request has already been used.",
    "rate_limited": "Private review is temporarily rate limited.",
    "run_not_eligible": "The review is stale or not eligible for human review.",
    "case_unavailable": "The ticket for this review is no longer available.",
    "stale_ticket_snapshot": "The source ticket changed after this review was generated.",
    "concurrent_modification": "The ticket or review changed while preparing the private packet.",
    "crypto_unavailable": "Private review encryption is unavailable.",
    "runner_auth_unavailable": "Runner identity is unavailable.",
    "runner_storage_unavailable": "Runner review storage is unavailable.",
    "upstream_error": "The runner could not prepare the private review packet.",
}


def _parse_relay_expiry(value: str) -> datetime:
    if not isinstance(value, str) or len(value) != 24 or not value.endswith("Z"):
        raise ValueError("The review envelope expiry must be canonical UTC time.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("The review envelope expiry is invalid.") from exc
    if (
        parsed.tzinfo is None
        or parsed.utcoffset() is None
        or parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        != value
    ):
        raise ValueError("The review envelope expiry must be canonical UTC time.")
    return parsed.astimezone(UTC)


def _decode_relay_fixed_bytes(
    value: str, expected_length: int, *, allow_hex: bool = False
) -> bytes:
    if not isinstance(value, str):
        raise TypeError("Binary relay field must be a string.")
    if allow_hex and re.fullmatch(r"[0-9a-fA-F]+", value) and len(value) == expected_length * 2:
        return bytes.fromhex(value)
    if re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        padded = value + "=" * (-len(value) % 4)
        try:
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Binary relay field is invalid base64url.") from exc
    elif re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value):
        padded = value + "=" * (-len(value) % 4)
        try:
            decoded = base64.b64decode(padded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Binary relay field is invalid base64.") from exc
    else:
        raise ValueError("Binary relay field encoding is invalid.")
    if len(decoded) != expected_length:
        raise ValueError("Binary relay field has an unexpected byte length.")
    return decoded


def _decode_relay_ciphertext(value: str) -> bytes:
    if not isinstance(value, str) or len(value) > 1_400_000:
        raise ValueError("Relay ciphertext encoding is invalid.")
    if re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        padded = value + "=" * (-len(value) % 4)
        try:
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Relay ciphertext is invalid base64url.") from exc
    elif re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value):
        padded = value + "=" * (-len(value) % 4)
        try:
            decoded = base64.b64decode(padded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Relay ciphertext is invalid base64.") from exc
    else:
        raise ValueError("Relay ciphertext encoding is invalid.")
    if not 16 <= len(decoded) <= 1_000_016:
        raise ValueError("Relay ciphertext size is out of bounds.")
    return decoded


class ReviewRelayRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    device_id: str = Field(
        pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"
    )
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    approval_version: int = Field(ge=0)
    source_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expires_at: str = Field(min_length=24, max_length=24)
    signature: str = Field(min_length=86, max_length=128)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: str) -> str:
        _parse_relay_expiry(value)
        return value

    @field_validator("signature")
    @classmethod
    def validate_signature(cls, value: str) -> str:
        _decode_relay_fixed_bytes(value, 64, allow_hex=True)
        return value


class ReviewRelayEnvelopeBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    protocol_version: Literal["sws-review-v1"]
    workspace_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    runner_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    member_id: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9._:-]+$")
    device_id: str = Field(
        pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"
    )
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    approval_version: int = Field(ge=0)
    source_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expires_at: str = Field(min_length=24, max_length=24)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: str) -> str:
        _parse_relay_expiry(value)
        return value


class ReviewRelayEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    protocol_version: Literal["sws-review-v1"]
    binding: ReviewRelayEnvelopeBinding
    ephemeral_public_key: str = Field(min_length=87, max_length=130)
    salt: str = Field(min_length=43, max_length=64)
    iv: str = Field(min_length=16, max_length=24)
    ciphertext: str = Field(min_length=22, max_length=1_400_000)

    @field_validator("ephemeral_public_key")
    @classmethod
    def validate_ephemeral_public_key(cls, value: str) -> str:
        decoded = _decode_relay_fixed_bytes(value, 65)
        if decoded[0] != 0x04:
            raise ValueError("Ephemeral public key must be an uncompressed P-256 point.")
        return value

    @field_validator("salt")
    @classmethod
    def validate_salt(cls, value: str) -> str:
        _decode_relay_fixed_bytes(value, 32)
        return value

    @field_validator("iv")
    @classmethod
    def validate_iv(cls, value: str) -> str:
        _decode_relay_fixed_bytes(value, 12)
        return value

    @field_validator("ciphertext")
    @classmethod
    def validate_ciphertext(cls, value: str) -> str:
        _decode_relay_ciphertext(value)
        return value


class ReviewRelayResponseSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Literal["completed", "rejected"]
    lease_owner: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    envelope: ReviewRelayEnvelope | None = None
    error_status: RelayErrorStatus | None = None
    error_code: RelayErrorCode | None = None

    @model_validator(mode="after")
    def validate_payload_shape(self) -> ReviewRelayResponseSubmit:
        if self.status == "completed":
            if (
                self.envelope is None
                or self.error_status is not None
                or self.error_code is not None
            ):
                raise ValueError("Completed relay response must include only envelope.")
        else:
            if (
                self.envelope is not None
                or self.error_status is None
                or self.error_code is None
            ):
                raise ValueError(
                    "Rejected relay response must include error_status and error_code."
                )
        return self


class RunnerSessionHandoffRedeem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(min_length=32, max_length=128)
    workspace_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    runner_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class RunnerRunEvent(BaseModel):
    """Strict metadata-only support-run event accepted from an enrolled runner."""

    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())

    sequence: int = Field(gt=0)
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    case_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    event_type: Literal[
        "workflow.started", "draft.edited", "model.review_failed", "model.review_unknown",
        "decision.approved", "decision.rejected", "publish.attempted", "publish.succeeded",
        "publish.failed", "publish.unknown", "publish.simulated",
    ]
    occurred_at: str = Field(min_length=20, max_length=40)
    from_status: Literal["awaiting_human", "approved", "edited", "rejected", "failed"] | None = None
    to_status: Literal["awaiting_human", "approved", "edited", "rejected", "failed"] | None = None
    decision_version: int | None = Field(default=None, ge=0)
    score: float | None = Field(default=None, ge=0, le=10)
    outcome: Literal["not_started", "published", "unknown", "failed", "simulated"] | None = None
    model_calls_delta: int | None = Field(default=None, ge=0, le=40)
    actor_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    actor_role: Role | None = None

    @field_validator("occurred_at")
    @classmethod
    def require_timezone(cls, value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("Runner event timestamps must be valid ISO 8601.") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Runner event timestamps must include a timezone.")
        return parsed.astimezone(UTC).isoformat()


class RunnerRunEventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    events: list[RunnerRunEvent] = Field(min_length=1, max_length=100)


def _configured_browser_origins() -> list[str]:
    origins: set[str] = set()
    raw_origins = os.getenv("CONTROL_PLANE_ALLOWED_ORIGINS", "")
    for raw in raw_origins.split(","):
        value = raw.strip()
        if not value:
            continue
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError(
                "CONTROL_PLANE_ALLOWED_ORIGINS must contain clean exact HTTPS origins, or HTTP loopback origins for local development."
            ) from exc
        try:
            loopback = bool(parsed.hostname) and (
                ipaddress.ip_address(parsed.hostname).is_loopback
                if parsed.hostname != "localhost"
                else True
            )
        except ValueError:
            loopback = False
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or (port is not None and not 1 <= port <= 65535)
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        ):
            raise RuntimeError(
                "CONTROL_PLANE_ALLOWED_ORIGINS must contain exact HTTPS origins, or HTTP loopback origins for local development."
            )
        origins.add(f"{parsed.scheme.lower()}://{parsed.netloc.lower()}")
    return sorted(origins)


def _canonical_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.casefold()
    hostname = parsed.hostname
    try:
        loopback = bool(hostname) and (
            ipaddress.ip_address(hostname).is_loopback if hostname != "localhost" else True
        )
    except ValueError:
        loopback = False
    if (
        scheme not in {"http", "https"}
        or not hostname
        or (scheme != "https" and not (scheme == "http" and loopback))
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or parsed.query
        or parsed.fragment
    ):
        return None
    host = hostname.casefold()
    if ":" in host:
        host = f"[{host}]"
    default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    return f"{scheme}://{host}" if port is None or default_port else f"{scheme}://{host}:{port}"


def _configured_oidc_browser_client() -> tuple[str, str] | None:
    client_id = os.getenv("CONTROL_PLANE_OIDC_CLIENT_ID", "").strip()
    redirect_uri = os.getenv("CONTROL_PLANE_OIDC_REDIRECT_URI", "").strip()
    if not client_id or len(client_id) > 256 or not redirect_uri or len(redirect_uri) > 2048:
        return None
    try:
        parsed = urlsplit(redirect_uri)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("The control-plane OIDC redirect URI is invalid.") from exc
    origin = _canonical_origin(redirect_uri)
    configured_origins = {
        canonical
        for value in _configured_browser_origins()
        if (canonical := _canonical_origin(value)) is not None
    }
    if (
        origin is None
        or origin not in configured_origins
        or not parsed.path.startswith("/")
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise RuntimeError(
            "CONTROL_PLANE_OIDC_REDIRECT_URI must be a clean callback URL on an allowed browser origin."
        )
    return client_id, redirect_uri


def _configured_oidc_audience_parameter() -> str:
    parameter = os.getenv("CONTROL_PLANE_OIDC_AUDIENCE_PARAMETER", "audience")
    parameter = parameter.strip().casefold()
    if parameter not in {"audience", "resource", "none"}:
        raise RuntimeError(
            "CONTROL_PLANE_OIDC_AUDIENCE_PARAMETER must be audience, resource, or none."
        )
    return parameter


def _oidc_token_audience_parameter(audience: str) -> dict[str, str]:
    parameter = _configured_oidc_audience_parameter()
    return {} if parameter == "none" else {parameter: audience}


def _oidc_discovery_url(issuer: str) -> str:
    parsed = urlsplit(issuer)
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}/.well-known/openid-configuration"


def _clean_oidc_endpoint(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or parsed.query
        or parsed.fragment
    ):
        return None
    return value


def _slug_from_name(name: str) -> str:
    normalized = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")[:60].strip("-")
    if len(slug) < 3:
        raise HTTPException(
            status_code=422,
            detail="Provide a workspace slug with at least three characters.",
        )
    return slug


def get_control_plane_store(request: Request) -> PostgresControlPlaneStore:
    store = request.app.state.control_plane_store
    if store is not None:
        return store
    try:
        dsn = read_secret_from_env("SUPPORT_CONTROL_PLANE_DATABASE_URL")
    except SecretSourceError as exc:
        raise HTTPException(
            status_code=503, detail="Control-plane storage is not configured."
        ) from exc
    if not dsn:
        raise HTTPException(
            status_code=503, detail="Control-plane storage is not configured."
        )
    try:
        audit_hash_secret = read_secret_from_env("CONTROL_PLANE_AUDIT_HASH_KEY")
    except SecretSourceError as exc:
        raise HTTPException(
            status_code=503,
            detail="Control-plane audit pseudonymization is not configured.",
        ) from exc
    if len(audit_hash_secret.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=503,
            detail="Control-plane audit pseudonymization is not configured.",
        )
    try:
        runner_dsn = read_secret_from_env("SUPPORT_WORKFLOW_DATABASE_URL")
    except SecretSourceError as exc:
        raise HTTPException(
            status_code=503, detail="Database separation could not be verified."
        ) from exc
    if runner_dsn:
        try:
            same_database = PostgresControlPlaneStore.database_target(dsn) == (
                PostgresControlPlaneStore.database_target(runner_dsn)
            )
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(
                status_code=503, detail="Database separation could not be verified."
            ) from exc
        if same_database:
            raise HTTPException(
                status_code=503,
                detail="Control-plane storage must use a database separate from runner ticket data.",
            )
    with request.app.state.store_lock:
        store = request.app.state.control_plane_store
        if store is None:
            try:
                store = PostgresControlPlaneStore(
                    dsn, audit_hash_key=audit_hash_secret.encode("utf-8")
                )
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(
                    status_code=503, detail="Control-plane storage is unavailable."
                ) from exc
            request.app.state.control_plane_store = store
    return store


def create_control_plane_app(
    store: PostgresControlPlaneStore | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Support Workflow Studio Control Plane",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_control_plane_lifespan,
    )
    app.state.control_plane_store = store
    app.state.store_lock = threading.Lock()
    browser_origins = _configured_browser_origins()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=browser_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Runner-Token"],
        expose_headers=["Retry-After"],
    )

    @app.exception_handler(RequestValidationError)
    async def safe_validation_error(
        _: Request, __: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default payload echoes rejected ``input`` values. Control-plane
        # bodies and headers can contain invitation or runner credentials.
        return JSONResponse(
            status_code=422,
            content={"detail": "Request validation failed."},
        )

    @app.exception_handler(WorkspaceNotFound)
    async def workspace_missing(_: Request, __: WorkspaceNotFound) -> Response:
        return Response(status_code=404)

    @app.exception_handler(MembershipDenied)
    async def access_denied(_: Request, exc: MembershipDenied) -> Response:
        return Response(content=str(exc), status_code=403, media_type="text/plain")

    @app.exception_handler(WorkspaceConflict)
    async def workspace_conflict(_: Request, exc: WorkspaceConflict) -> Response:
        return Response(content=str(exc), status_code=409, media_type="text/plain")

    @app.exception_handler(RateLimitExceeded)
    async def rate_limited(_: Request, exc: RateLimitExceeded) -> Response:
        return Response(
            content=str(exc),
            status_code=429,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            media_type="text/plain",
        )

    @app.exception_handler(InvitationInvalid)
    async def invitation_invalid(_: Request, exc: InvitationInvalid) -> Response:
        return Response(content=str(exc), status_code=400, media_type="text/plain")

    @app.exception_handler(RunnerCredentialInvalid)
    async def runner_credential_invalid(
        _: Request, exc: RunnerCredentialInvalid
    ) -> Response:
        return Response(content=str(exc), status_code=401, media_type="text/plain")

    @app.exception_handler(SessionTokenConfigurationError)
    async def session_signing_unavailable(_: Request, __: SessionTokenConfigurationError) -> Response:
        return Response(
            content="Workspace session issuance is not configured.",
            status_code=503,
            media_type="text/plain",
        )

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health/ready")
    def ready(
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        try:
            control_store.check_ready()
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Control-plane database readiness failed (%s).", type(exc).__name__
            )
            raise HTTPException(
                status_code=503, detail="Control-plane storage is unavailable."
            ) from exc
        try:
            OIDCConfig.from_env()
            if _configured_oidc_browser_client() is None:
                raise RuntimeError("The browser OIDC client is not configured.")
            SessionSigningConfig.from_env()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=503,
                detail="Control-plane identity and session signing are not ready.",
            ) from exc
        return {"status": "ready"}

    @app.get("/api/v1/auth/config")
    def public_auth_config() -> dict[str, object]:
        try:
            oidc = OIDCConfig.from_env()
            browser_client = _configured_oidc_browser_client()
            audience_parameter = _configured_oidc_audience_parameter()
        except RuntimeError:
            return {
                "configured": False,
                "issuer": None,
                "audience": None,
                "audience_parameter": None,
                "client_id": None,
                "redirect_uri": None,
            }
        if browser_client is None:
            return {
                "configured": False,
                "issuer": oidc.issuer,
                "audience": oidc.audience,
                "audience_parameter": audience_parameter,
                "client_id": None,
                "redirect_uri": None,
            }
        client_id, redirect_uri = browser_client
        return {
            "configured": True,
            "issuer": oidc.issuer,
            "audience": oidc.audience,
            "audience_parameter": audience_parameter,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
        }

    @app.get("/api/v1/auth/session")
    def browser_session(
        response: Response,
        principal: Principal = Depends(current_principal),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"authenticated": True, "subject": principal.subject, "email": principal.email}

    @app.post("/api/v1/auth/callback")
    async def complete_browser_login(
        body: BrowserAuthorizationCode,
        request: Request,
        response: Response,
    ) -> dict[str, bool]:
        require_same_origin(request)
        peer = request.client.host if request.client is not None else "unknown"
        try:
            source_address = str(ipaddress.ip_address(peer))
        except ValueError:
            source_address = "unknown"
        get_control_plane_store(request).consume_oidc_auth_attempt(source_address)
        try:
            oidc = OIDCConfig.from_env()
            browser_client = _configured_oidc_browser_client()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Identity login is not configured.") from exc
        if browser_client is None:
            raise HTTPException(status_code=503, detail="Identity login is not configured.")
        client_id, redirect_uri = browser_client
        request_origin = _canonical_origin(request.headers.get("origin", ""))
        redirect_origin = _canonical_origin(redirect_uri)
        if request_origin is None or request_origin != redirect_origin:
            raise HTTPException(status_code=403, detail="The callback origin is not allowed.")
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=3.0),
                follow_redirects=False,
                trust_env=False,
                verify=ssl_verify_context(),
            ) as client:
                discovery_response = await client.get(_oidc_discovery_url(oidc.issuer))
                if not discovery_response.is_success:
                    raise AuthenticationUnavailable(
                        "The identity provider configuration is unavailable."
                    )
                discovery = discovery_response.json()
                if (
                    not isinstance(discovery, dict)
                    or discovery.get("issuer") != oidc.issuer
                    or discovery.get("jwks_uri") != oidc.jwks_uri
                ):
                    raise AuthenticationUnavailable(
                        "The identity provider configuration is invalid."
                    )
                token_endpoint = _clean_oidc_endpoint(discovery.get("token_endpoint"))
                if token_endpoint is None:
                    raise AuthenticationUnavailable(
                        "The identity provider token endpoint is invalid."
                    )
                form = {
                    "grant_type": "authorization_code",
                    "code": body.code,
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_verifier": body.code_verifier,
                }
                form.update(_oidc_token_audience_parameter(oidc.audience))
                token_response = await client.post(
                    token_endpoint,
                    data=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if not token_response.is_success:
                    raise AuthenticationError("The authorization code was rejected.")
                tokens = token_response.json()
                if not isinstance(tokens, dict):
                    raise AuthenticationError("The token response is invalid.")
                access_token = tokens.get("access_token")
                id_token = tokens.get("id_token")
                refresh_token = tokens.get("refresh_token")
                if (
                    not isinstance(access_token, str)
                    or not isinstance(id_token, str)
                    or len(access_token) > 16_384
                    or len(id_token) > 16_384
                    or (
                        refresh_token is not None
                        and (
                            not isinstance(refresh_token, str)
                            or not refresh_token
                            or len(refresh_token) > 4096
                        )
                    )
                ):
                    raise AuthenticationError("The token response is invalid.")
                refresh_max_age = _browser_refresh_max_age(tokens)
            principal = verify_access_token(access_token, oidc)
            id_subject, id_expires_at = verify_id_token(
                id_token,
                oidc,
                client_id=client_id,
                expected_nonce=body.nonce,
            )
            if id_subject != principal.subject:
                raise AuthenticationError("The ID and access tokens identify different users.")
        except AuthenticationUnavailable as exc:
            raise HTTPException(status_code=503, detail="The identity provider is temporarily unavailable.") from exc
        except AuthenticationError as exc:
            raise HTTPException(status_code=401, detail="The authorization response is invalid.") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail="The identity provider is temporarily unavailable.") from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=503, detail="The identity provider response is invalid.") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Identity validation is not configured.") from exc
        max_age = min(principal.expires_at or 0, id_expires_at) - int(datetime.now(UTC).timestamp())
        if max_age <= 30:
            raise HTTPException(status_code=401, detail="The identity session is expired.")
        response.set_cookie(
            key=CONTROL_PLANE_SESSION_COOKIE,
            value=access_token,
            max_age=max_age,
            path="/",
            secure=True,
            httponly=True,
            samesite="strict",
        )
        if isinstance(refresh_token, str):
            _set_browser_refresh_cookie(
                response, refresh_token, max_age=refresh_max_age
            )
        else:
            response.delete_cookie(
                key=CONTROL_PLANE_REFRESH_COOKIE,
                path="/api/v1/auth",
                secure=True,
                httponly=True,
                samesite="strict",
            )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"authenticated": True}

    @app.post("/api/v1/auth/refresh")
    async def refresh_browser_session(request: Request, response: Response):
        require_same_origin(request)
        refresh_token = request.cookies.get(CONTROL_PLANE_REFRESH_COOKIE, "")
        if not refresh_token or len(refresh_token) > 4096:
            rejected = JSONResponse(
                status_code=401,
                content={"detail": "Browser session refresh is unavailable."},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
            _clear_browser_auth_cookies(rejected)
            return rejected
        peer = request.client.host if request.client is not None else "unknown"
        try:
            source_address = str(ipaddress.ip_address(peer))
        except ValueError:
            source_address = "unknown"
        try:
            get_control_plane_store(request).consume_oidc_auth_attempt(
                source_address, purpose="refresh"
            )
        except RateLimitExceeded as exc:
            raise HTTPException(
                status_code=429,
                detail="Sign-in is temporarily rate limited.",
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from exc
        try:
            oidc = OIDCConfig.from_env()
            browser_client = _configured_oidc_browser_client()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Identity login is not configured.") from exc
        if browser_client is None:
            raise HTTPException(status_code=503, detail="Identity login is not configured.")
        client_id, _redirect_uri = browser_client
        new_refresh_token: str | None = None
        refresh_max_age: int | None = None
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=3.0),
                follow_redirects=False,
                trust_env=False,
                verify=ssl_verify_context(),
            ) as client:
                discovery_response = await client.get(_oidc_discovery_url(oidc.issuer))
                if not discovery_response.is_success:
                    raise AuthenticationUnavailable(
                        "The identity provider configuration is unavailable."
                    )
                discovery = discovery_response.json()
                if (
                    not isinstance(discovery, dict)
                    or discovery.get("issuer") != oidc.issuer
                    or discovery.get("jwks_uri") != oidc.jwks_uri
                ):
                    raise AuthenticationUnavailable(
                        "The identity provider configuration is invalid."
                    )
                token_endpoint = _clean_oidc_endpoint(discovery.get("token_endpoint"))
                if token_endpoint is None:
                    raise AuthenticationUnavailable(
                        "The identity provider token endpoint is invalid."
                    )
                form = {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                }
                form.update(_oidc_token_audience_parameter(oidc.audience))
                token_response = await client.post(
                    token_endpoint,
                    data=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if token_response.status_code in {400, 401, 403}:
                    rejected = JSONResponse(
                        status_code=401,
                        content={"detail": "Browser session refresh was rejected."},
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
                    )
                    _clear_browser_auth_cookies(rejected)
                    return rejected
                if not token_response.is_success:
                    raise AuthenticationUnavailable(
                        "The identity provider is temporarily unavailable."
                    )
                tokens = token_response.json()
                if not isinstance(tokens, dict):
                    raise AuthenticationError("The refresh response is invalid.")
                access_token = tokens.get("access_token")
                new_refresh_token = tokens.get("refresh_token")
                if (
                    not isinstance(access_token, str)
                    or not access_token
                    or len(access_token) > 16_384
                    or (
                        new_refresh_token is not None
                        and (
                            not isinstance(new_refresh_token, str)
                            or not new_refresh_token
                            or len(new_refresh_token) > 4096
                        )
                    )
                ):
                    raise AuthenticationError("The refresh response is invalid.")
                if isinstance(new_refresh_token, str):
                    refresh_max_age = _browser_refresh_max_age(tokens)
            principal = verify_access_token(access_token, oidc)
        except AuthenticationUnavailable as exc:
            raise HTTPException(status_code=503, detail="The identity provider is temporarily unavailable.") from exc
        except AuthenticationError:
            rejected = JSONResponse(
                status_code=401,
                content={"detail": "Browser session refresh was rejected."},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
            _clear_browser_auth_cookies(rejected)
            return rejected
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail="The identity provider is temporarily unavailable.") from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=503, detail="The identity provider response is invalid.") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Identity validation is not configured.") from exc
        max_age = (principal.expires_at or 0) - int(datetime.now(UTC).timestamp())
        if max_age <= 30:
            rejected = JSONResponse(
                status_code=401,
                content={"detail": "The refreshed identity session is expired."},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
            _clear_browser_auth_cookies(rejected)
            return rejected
        response.set_cookie(
            key=CONTROL_PLANE_SESSION_COOKIE,
            value=access_token,
            max_age=max_age,
            path="/",
            secure=True,
            httponly=True,
            samesite="strict",
        )
        if isinstance(new_refresh_token, str):
            _set_browser_refresh_cookie(
                response, new_refresh_token, max_age=refresh_max_age
            )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"refreshed": True}

    @app.post("/api/v1/auth/logout")
    def clear_browser_session(request: Request, response: Response) -> Response:
        require_same_origin(request)
        _clear_browser_auth_cookies(response)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.status_code = 204
        return response

    @app.get("/.well-known/runner-session-jwks.json")
    def runner_session_jwks(response: Response) -> dict[str, object]:
        try:
            keys = public_jwks()
        except SessionTokenConfigurationError as exc:
            raise HTTPException(
                status_code=503,
                detail="Workspace session signing keys are not configured.",
            ) from exc
        response.headers["Cache-Control"] = "public, max-age=60"
        return keys

    @app.get("/.well-known/runner-session-config.json")
    def runner_session_configuration(response: Response) -> dict[str, str]:
        """Publish only the non-secret values needed to configure a runner verifier."""
        try:
            signing = SessionSigningConfig.from_env()
        except SessionTokenConfigurationError as exc:
            raise HTTPException(
                status_code=503,
                detail="Workspace session signing keys are not configured.",
            ) from exc
        response.headers["Cache-Control"] = "public, max-age=60"
        return {
            "issuer": signing.issuer,
            "jwks_path": "/.well-known/runner-session-jwks.json",
        }

    @app.get("/api/v1/me")
    def me(
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        return {
            "subject": principal.subject,
            "email": principal.email,
            "workspaces": control_store.list_workspaces(principal.subject),
        }

    @app.get("/api/v1/workspaces")
    def list_workspaces(
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> list[dict[str, object]]:
        return control_store.list_workspaces(principal.subject)

    @app.post("/api/v1/workspaces", status_code=201)
    def create_workspace(
        body: WorkspaceCreate,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        slug = body.slug or _slug_from_name(body.name)
        return control_store.create_workspace(principal, name=body.name, slug=slug)

    @app.get("/api/v1/workspaces/{workspace_id}")
    def get_workspace(
        workspace_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        value = control_store.get_workspace(workspace_id, principal.subject)
        if value is None:
            raise WorkspaceNotFound(workspace_id)
        return value

    @app.get("/api/v1/workspaces/{workspace_id}/members")
    def list_members(
        workspace_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> list[dict[str, object]]:
        return control_store.list_members(workspace_id, principal.subject)

    @app.patch("/api/v1/workspaces/{workspace_id}/members/{subject}", status_code=204)
    def change_member_role(
        workspace_id: str,
        subject: str,
        body: MemberRoleChange,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        control_store.change_member_role(
            workspace_id, subject, principal, role=body.role
        )
        return Response(status_code=204)

    @app.delete("/api/v1/workspaces/{workspace_id}/members/{subject}", status_code=204)
    def remove_member(
        workspace_id: str,
        subject: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        control_store.remove_member(workspace_id, subject, principal)
        return Response(status_code=204)

    @app.post("/api/v1/workspaces/{workspace_id}/invitations", status_code=201)
    def invite_member(
        workspace_id: str,
        body: InvitationCreate,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        now = datetime.now(UTC)
        token = secrets.token_urlsafe(32)
        try:
            delivery_config = InvitationDeliveryConfig.from_env()
        except InvitationDeliveryConfigurationError as exc:
            raise HTTPException(
                status_code=503,
                detail="Invitation email is partially configured; contact the service administrator.",
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            ) from exc
        if delivery_config is None and not manual_invitation_delivery_allowed():
            raise HTTPException(
                status_code=503,
                detail="Invitation email delivery is not configured. Manual token delivery is disabled outside explicitly configured development mode.",
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        invitation = control_store.create_invitation(
            workspace_id,
            principal,
            email=body.email,
            role=body.role,
            token=token,
            expires_at=now + timedelta(hours=body.expires_in_hours),
            now=now,
        )
        if delivery_config is None:
            return {**invitation, "delivery_status": "manual", "token": token}
        workspace = control_store.get_workspace(workspace_id, principal.subject)
        try:
            send_invitation(
                delivery_config,
                recipient=body.email,
                workspace_name=str((workspace or {}).get("name", "your support workspace")),
                invitation_id=str(invitation["id"]),
                token=token,
                expires_at=str(invitation["expires_at"]),
            )
        except InvitationDeliveryError as exc:
            raise HTTPException(
                status_code=502,
                detail=(
                    "The invitation record was created, but email delivery was not confirmed. "
                    "Revoke it or create a replacement before trying again."
                ),
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            ) from exc
        return {**invitation, "delivery_status": "sent"}

    @app.get("/api/v1/workspaces/{workspace_id}/invitations")
    def list_invitations(
        workspace_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> list[dict[str, object]]:
        return control_store.list_invitations(workspace_id, principal.subject)

    @app.delete(
        "/api/v1/workspaces/{workspace_id}/invitations/{invitation_id}", status_code=204
    )
    def revoke_invitation(
        workspace_id: str,
        invitation_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        control_store.revoke_invitation(workspace_id, invitation_id, principal)
        return Response(status_code=204)

    @app.post("/api/v1/invitations/{invitation_id}/redeem")
    def redeem_invitation(
        invitation_id: str,
        body: InvitationRedeem,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        return control_store.redeem_invitation(invitation_id, body.token, principal)

    @app.get("/api/v1/workspaces/{workspace_id}/audit")
    def list_audit_events(
        workspace_id: str,
        limit: int = Query(default=100, ge=1, le=500),
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> list[dict[str, object]]:
        return control_store.list_audit_events(
            workspace_id, principal.subject, limit=limit
        )

    @app.patch("/api/v1/workspaces/{workspace_id}/audit/retention")
    def update_audit_retention(
        workspace_id: str,
        body: AuditRetentionUpdate,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, int]:
        return control_store.set_audit_retention(
            workspace_id, principal.subject, body.retention_days
        )

    @app.get("/api/v1/workspaces/{workspace_id}/audit/storage")
    def runner_event_storage_report(
        workspace_id: str,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        return control_store.runner_event_storage_report(
            workspace_id, principal.subject
        )

    @app.post("/api/v1/workspaces/{workspace_id}/runners", status_code=201)
    def create_runner_enrollment(
        workspace_id: str,
        body: RunnerEnrollmentCreate,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        token = secrets.token_urlsafe(32)
        runner = control_store.create_runner_enrollment(
            workspace_id,
            principal,
            name=body.name,
            token=token,
            expires_at=datetime.now(UTC) + timedelta(days=body.expires_in_days),
            app_url=body.app_url,
        )
        return {**runner, "token": token}

    @app.post(
        "/api/v1/workspaces/{workspace_id}/runners/{runner_id}/credential/rotate"
    )
    def rotate_runner_credential(
        workspace_id: str,
        runner_id: str,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        token = secrets.token_urlsafe(32)
        runner = control_store.rotate_runner_credential(
            workspace_id, runner_id, principal, token=token
        )
        return {**runner, "token": token}

    @app.post("/api/v1/workspaces/{workspace_id}/runners/{runner_id}/session")
    def create_runner_session(
        workspace_id: str,
        runner_id: str,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        grant: RunnerSessionGrant = control_store.authorize_runner_session(
            workspace_id, runner_id, principal.subject
        )
        try:
            config = SessionSigningConfig.from_env()
            token, expires_at = issue_workspace_session(
                principal,
                workspace_id=workspace_id,
                runner_id=runner_id,
                role=grant.role,
                membership_generation=grant.membership_generation,
                config=config,
            )
        except SessionTokenInvalid as exc:
            raise HTTPException(status_code=401, detail="The identity session is invalid.") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_at": expires_at,
            "workspace_id": workspace_id,
            "runner_id": runner_id,
        }

    @app.post("/api/v1/workspaces/{workspace_id}/runners/{runner_id}/handoff")
    def create_runner_session_handoff(
        workspace_id: str,
        runner_id: str,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        try:
            SessionSigningConfig.from_env()
        except SessionTokenConfigurationError as exc:
            raise HTTPException(status_code=503, detail="Workspace session issuance is unavailable.") from exc
        code = secrets.token_urlsafe(32)
        try:
            expires_at = control_store.create_runner_session_handoff(
                workspace_id,
                runner_id,
                principal,
                code=code,
                ttl=timedelta(seconds=60),
            )
        except RunnerHandoffInvalid as exc:
            raise HTTPException(status_code=401, detail="The identity session is invalid.") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {
            "handoff_code": code,
            "expires_at": int(expires_at.timestamp()),
            "workspace_id": workspace_id,
            "runner_id": runner_id,
        }

    @app.post("/api/v1/runner/session/redeem")
    def redeem_runner_session_handoff(
        body: RunnerSessionHandoffRedeem,
        response: Response,
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        try:
            config = SessionSigningConfig.from_env()
            grant: RunnerSessionHandoffGrant = control_store.redeem_runner_session_handoff(
                body.code,
                workspace_id=body.workspace_id,
                runner_id=body.runner_id,
            )
            principal = Principal(
                subject=grant.subject,
                email=grant.email,
                expires_at=int(grant.identity_expires_at.timestamp()),
            )
            token, expires_at = issue_workspace_session(
                principal,
                workspace_id=grant.workspace_id,
                runner_id=grant.runner_id,
                role=grant.role,
                membership_generation=grant.membership_generation,
                config=config,
            )
        except RunnerHandoffInvalid as exc:
            raise HTTPException(status_code=401, detail="The runner handoff is invalid or expired.") from exc
        except SessionTokenInvalid as exc:
            raise HTTPException(status_code=401, detail="The runner handoff is invalid or expired.") from exc
        except SessionTokenConfigurationError as exc:
            raise HTTPException(status_code=503, detail="Workspace session issuance is unavailable.") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_at": expires_at,
            "workspace_id": grant.workspace_id,
            "runner_id": grant.runner_id,
        }

    @app.post("/api/v1/runner/session/authorize-action")
    def authorize_runner_action(
        body: RunnerActionAuthorization,
        response: Response,
        authorization: str | None = Header(default=None),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        scheme, separator, token = (authorization or "").partition(" ")
        if scheme.casefold() != "bearer" or not separator or not token.strip():
            raise HTTPException(status_code=401, detail="A workspace runner session is required.")
        try:
            signing = SessionSigningConfig.from_env()
            claims = verify_workspace_session_with_signing_config(
                token.strip(),
                config=signing,
            )
        except SessionTokenInvalid as exc:
            raise HTTPException(status_code=401, detail="The workspace runner session is invalid.") from exc
        except SessionTokenConfigurationError as exc:
            raise HTTPException(status_code=503, detail="Workspace session validation is unavailable.") from exc
        try:
            role = control_store.authorize_runner_action(
                claims["workspace_id"],
                claims["runner_id"],
                claims["sub"],
                body.action,
                membership_generation=claims["membership_generation"],
            )
        except MembershipDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except WorkspaceNotFound as exc:
            raise HTTPException(status_code=403, detail="Current workspace membership or runner access is inactive.") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"authorized": True, "role": role}

    @app.get("/api/v1/workspaces/{workspace_id}/runners")
    def list_runners(
        workspace_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> list[dict[str, object]]:
        return control_store.list_runners(workspace_id, principal.subject)

    @app.patch("/api/v1/workspaces/{workspace_id}/runners/{runner_id}/app-url")
    def update_runner_application_url(
        workspace_id: str,
        runner_id: str,
        body: RunnerApplicationUrlUpdate,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        runner = control_store.set_runner_app_url(
            workspace_id, runner_id, principal, body.app_url
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return runner

    @app.delete(
        "/api/v1/workspaces/{workspace_id}/runners/{runner_id}", status_code=204
    )
    def revoke_runner(
        workspace_id: str,
        runner_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        control_store.revoke_runner(workspace_id, runner_id, principal)
        return Response(status_code=204)

    @app.post("/api/v1/runners/{runner_id}/heartbeat")
    def runner_heartbeat(
        runner_id: str,
        response: Response,
        runner_token: str = Header(
            alias="X-Runner-Token", min_length=32, max_length=128
        ),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        return control_store.record_runner_heartbeat(runner_id, runner_token)

    @app.post("/api/v1/runners/{runner_id}/credential/renew")
    def renew_runner_credential(
        runner_id: str,
        response: Response,
        runner_token: str = Header(
            alias="X-Runner-Token", min_length=32, max_length=128
        ),
        proposed_token: str = Header(
            alias="X-Runner-Pending-Token",
            min_length=32,
            max_length=128,
            pattern=r"^[A-Za-z0-9_-]{32,128}$",
        ),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return control_store.renew_runner_credential(
            runner_id, runner_token, proposed_token
        )

    @app.post("/api/v1/runners/{runner_id}/events")
    def ingest_runner_events(
        runner_id: str,
        body: RunnerRunEventBatch,
        response: Response,
        runner_token: str = Header(
            alias="X-Runner-Token", min_length=32, max_length=128
        ),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, list[str]]:
        response.headers["Cache-Control"] = "no-store"
        accepted_ids = control_store.record_runner_events(
            runner_id,
            runner_token,
            [event.model_dump(mode="json", exclude_none=True) for event in body.events],
        )
        return {"accepted_event_ids": accepted_ids}

    @app.post(
        "/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests",
        status_code=202,
    )
    def create_review_relay_request(
        workspace_id: str,
        runner_id: str,
        body: ReviewRelayRequestCreate,
        response: Response,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        try:
            request_expires_at = _parse_relay_expiry(body.expires_at)
            return control_store.create_review_relay_request(
                workspace_id,
                runner_id,
                principal,
                device_id=body.device_id,
                run_id=body.run_id,
                approval_version=body.approval_version,
                source_snapshot_hash=body.source_snapshot_hash,
                request_id=body.request_id,
                request_expires_at=request_expires_at,
                signature=body.signature,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="The review relay request is invalid or expired.",
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            ) from exc

    def _relay_poll_response(result: dict[str, object]) -> Response:
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        status = result["status"]
        if status == "completed":
            return JSONResponse(status_code=200, content=result, headers=headers)
        if status == "rejected":
            error_code = str(result.get("error_code", "upstream_error"))
            error_status = int(result.get("error_status", 500))
            return JSONResponse(
                status_code=error_status,
                content={
                    "status": "rejected",
                    "request_id": result["request_id"],
                    "workspace_id": result["workspace_id"],
                    "runner_id": result["runner_id"],
                    "error_code": error_code,
                    "detail": _RELAY_ERROR_MESSAGES.get(
                        error_code,
                        "The runner could not prepare the private review packet.",
                    ),
                },
                headers=headers,
            )
        return JSONResponse(status_code=202, content=result, headers=headers)

    @app.get("/api/v1/workspaces/{workspace_id}/review-relay/requests/{request_id}")
    def get_review_relay_request(
        workspace_id: str,
        request_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        result = control_store.get_review_relay_request(
            workspace_id, principal.subject, request_id
        )
        return _relay_poll_response(result)

    @app.get(
        "/api/v1/workspaces/{workspace_id}/runners/{runner_id}/review-relay/requests/{request_id}"
    )
    def get_runner_scoped_review_relay_request(
        workspace_id: str,
        runner_id: str,
        request_id: str,
        principal: Principal = Depends(current_principal),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> Response:
        result = control_store.get_review_relay_request(
            workspace_id, principal.subject, request_id, runner_id=runner_id
        )
        return _relay_poll_response(result)

    @app.get("/api/v1/runners/{runner_id}/review-relay/requests")
    def poll_pending_review_relay_requests(
        runner_id: str,
        response: Response,
        limit: int = Query(default=10, ge=1, le=50),
        runner_token: str = Header(
            alias="X-Runner-Token", min_length=32, max_length=128
        ),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, list[dict[str, object]]]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        requests = control_store.claim_pending_review_relay_requests(
            runner_id,
            runner_token,
            lease_owner=uuid4().hex,
            limit=limit,
            lease_seconds=10,
        )
        return {"requests": requests}

    @app.post("/api/v1/runners/{runner_id}/review-relay/responses")
    def submit_review_relay_response(
        runner_id: str,
        body: ReviewRelayResponseSubmit,
        response: Response,
        runner_token: str = Header(
            alias="X-Runner-Token", min_length=32, max_length=128
        ),
        control_store: PostgresControlPlaneStore = Depends(get_control_plane_store),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        try:
            return control_store.complete_review_relay_request(
                runner_id,
                runner_token,
                body.request_id,
                status=body.status,
                lease_owner=body.lease_owner,
                envelope=(
                    body.envelope.model_dump(mode="json")
                    if body.envelope is not None
                    else None
                ),
                error_status=body.error_status,
                error_code=body.error_code,
            )
        except ValueError as exc:
            if isinstance(exc, WorkspaceConflict):
                raise
            raise HTTPException(
                status_code=422,
                detail="The review relay response is invalid.",
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            ) from exc

    static_dir = Path(__file__).resolve().parents[1] / "static"

    @app.get("/", include_in_schema=False)
    def control_plane_home() -> Response:
        page = static_dir / "control-plane.html"
        if not page.is_file():
            raise HTTPException(
                status_code=503,
                detail="Control-plane UI is not built. Run the frontend production build.",
            )
        return FileResponse(page, headers={"Cache-Control": "no-store"})

    app.mount(
        "/assets",
        StaticFiles(directory=static_dir / "assets", check_dir=False),
        name="control-plane-assets",
    )

    @app.middleware("http")
    async def secure_browser_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self' https:; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self' https:",
        )
        return response

    return app


app = create_control_plane_app()
