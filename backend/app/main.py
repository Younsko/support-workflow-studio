from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from statistics import median
from typing import Any, Literal, ParamSpec, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from dotenv import dotenv_values, load_dotenv, set_key, unset_key
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from .confluence import (
    ConfluenceAdapter,
    ConfluenceConfig,
    ConfluenceConfigurationError,
    ConfluenceRequestError,
)
from .control_plane.session_tokens import SessionTokenInvalid, verify_workspace_session
from .execution_plan import (
    ExecutionPlan,
    ExecutionPlanError,
    compile_published_workflow,
)
from .fixtures import demo_cases
from .http_ssl import ssl_verify_context
from .itsm import (
    ITSMConfigurationError,
    ITSMOutcomeUnknown,
    ITSMRequestError,
    JiraConfig,
    JiraConfigurationError,
    JiraRequestError,
    create_itsm_adapter,
)
from .knowledge import (
    KnowledgeConfigurationError,
    KnowledgeRequestError,
    knowledge_status,
    retrieve_configured,
    retrieve_synthetic,
)
from .providers import (
    ProviderConfig,
    ProviderError,
    check_provider_connection,
    configured_model_input_limit_bytes,
    configured_output_token_limit,
    is_ollama_local_endpoint,
    model_destination_scope,
    ollama_compose_endpoint_enabled,
)
from .review_crypto import (
    ReviewCryptoUnavailable,
    ReviewEnvelopeBinding,
    ReviewEnvelopeInvalid,
    create_review_envelope,
    decode_review_device_bytes,
    validate_review_device_public_key,
    verify_device_statement_signature,
    verify_review_request_signature,
)
from .runner_audit_dispatch import dispatch_loop, initial_dispatch_state
from .runner_auth import (
    RUNNER_SESSION_COOKIE,
    RunnerAuthConfig,
    RunnerAuthConfigurationError,
    allowed_roles_for_action,
    authenticate_bearer,
    required_action,
    required_roles,
)
from .runner_heartbeat import (
    RunnerHeartbeatConfig,
    RunnerHeartbeatConfigurationError,
    heartbeat_loop,
    heartbeat_once,
    initial_heartbeat_state,
)
from .runner_identity import RunnerIdentity
from .runner_review_relay import relay_loop
from .schemas import (
    CasePage,
    CaseRecord,
    DecisionRequest,
    IntakeRequest,
    PublishedWorkflowRunRequest,
    PublishReconciliationRequest,
    RunRequest,
    StageRecord,
    WorkflowResult,
    WorkflowRunPage,
    WorkspaceMetrics,
)
from .secret_sources import SecretSourceError, read_secret_from_env, secret_source_kind
from .servicenow import (
    ServiceNowAdapter,
    ServiceNowConfig,
    ServiceNowConfigurationError,
    ServiceNowRequestError,
)
from .store import (
    _SAFE_CASE_ID,
    ContentPurgeRestoreBlocked,
    RetentionPolicyVersionConflict,
    ReviewEnvelopeRateLimitExceeded,
    WorkflowStateStore,
    WorkspaceModelCallQuotaExceeded,
    configured_store,
    decode_run_page_cursor,
)
from .ticket_snapshot import jira_ticket_fingerprint
from .workflow import (
    _support_level,
    content_fingerprint,
    format_ticket_prompt,
    review_edited_draft,
    run_workflow,
)
from .workflow_api import configured_workflow_registry
from .workflow_api import router as workflow_definitions_router
from .workflow_definitions import PublishedWorkflow
from .workflow_graph_runtime import (
    NodeLifecycleEvent,
    WorkflowGraphError,
    WorkflowNodeExecutionError,
    WorkflowNodeHandlerRegistry,
    execute_workflow_graph,
)

_LOGGER = logging.getLogger(__name__)
_SETUP_FILE_ARGS = ParamSpec("_SETUP_FILE_ARGS")
_SETUP_FILE_RESULT = TypeVar("_SETUP_FILE_RESULT")
_PROCESS_ENVIRONMENT_KEYS_AT_STARTUP = frozenset(os.environ)


def _configured_env_path() -> Path:
    default_path = Path(__file__).resolve().parents[2] / ".env"
    return Path(os.getenv("SUPPORT_WORKFLOW_ENV_PATH", str(default_path))).expanduser()


load_dotenv(_configured_env_path())


@contextmanager
def _local_setup_file_lock(env_path: Path) -> Iterator[None]:
    """Serialize setup-file read/modify/replace across runner processes."""
    lock_path = env_path.with_name(f"{env_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        # Windows can lock the first byte range even when the file is empty.
        # Avoid writing a sentinel: concurrent processes writing that byte
        # before locking can race on Windows with a sharing violation.
        with lock_path.open("a+b") as lock_file:
            deadline = time.monotonic() + 30
            while True:
                lock_file.seek(0)
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Timed out acquiring the local setup file lock."
                        ) from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        return

    if os.name != "nt":
        lock_path.touch(mode=0o600, exist_ok=True)
        lock_path.chmod(0o600)
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        import fcntl

        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _serialize_local_setup_file(
    function: Callable[_SETUP_FILE_ARGS, _SETUP_FILE_RESULT],
) -> Callable[_SETUP_FILE_ARGS, _SETUP_FILE_RESULT]:
    @wraps(function)
    def wrapped(
        *args: _SETUP_FILE_ARGS.args, **kwargs: _SETUP_FILE_ARGS.kwargs
    ) -> _SETUP_FILE_RESULT:
        with _local_setup_file_lock(_configured_env_path()):
            return function(*args, **kwargs)

    return wrapped


class SecondaryModelProfileRequest(BaseModel):
    model_config = {"extra": "forbid", "protected_namespaces": ()}

    id: Literal["council", "judge"]
    provider: str = Field(default="", max_length=40)
    model: str = Field(default="", max_length=160)
    base_url: str = Field(default="", max_length=255)
    api_key: str = Field(default="", max_length=2000, repr=False)
    clear_api_key: bool = False
    external_ticket_disclosure_accepted: bool = False


class SecondaryModelProfileCheckRequest(BaseModel):
    model_config = {"extra": "forbid", "protected_namespaces": ()}

    id: Literal["council", "judge"]
    provider: str = Field(max_length=40)
    model: str = Field(max_length=160)
    base_url: str = Field(default="", max_length=255)
    api_key: str = Field(default="", max_length=2000, repr=False)


class SetupRequest(BaseModel):
    model_config = {"protected_namespaces": ()}

    jira_base_url: str = Field(default="", max_length=255)
    jira_email: str = Field(default="", max_length=255)
    jira_api_token: str = Field(default="", max_length=2000, repr=False)
    jira_service_desk_id: str = Field(default="", max_length=40)
    jira_queue_id: str = Field(default="", max_length=40)
    servicenow_base_url: str = Field(default="", max_length=255)
    servicenow_client_id: str = Field(default="", max_length=255)
    servicenow_client_secret: str = Field(default="", max_length=2000, repr=False)
    servicenow_assignment_group_sys_id: str = Field(default="", max_length=40)
    servicenow_oauth_scope: str = Field(default="", max_length=500)
    servicenow_incident_table: str = Field(default="incident", max_length=64)
    knowledge_dir: str = Field(default="", max_length=2048)
    knowledge_provider: str = Field(default="local", max_length=20)
    confluence_base_url: str = Field(default="", max_length=255)
    confluence_email: str = Field(default="", max_length=255)
    confluence_api_token: str = Field(default="", max_length=2000, repr=False)
    confluence_space_keys: str = Field(default="", max_length=640)
    confluence_ticket_search_allowed: bool = False
    auto_triage_new_tickets: bool = False
    auto_triage_workflow_id: str = Field(default="", max_length=100)
    poll_interval_seconds: int = Field(default=60, ge=15, le=900)
    max_auto_triage_per_poll: int = Field(default=5, ge=1, le=10)
    n1_keywords: str = Field(default="", max_length=2000)
    n3_plus_keywords: str = Field(default="", max_length=2000)
    n3_keywords: str = Field(default="", max_length=2000)
    model_provider: str | None = Field(default=None, max_length=40)
    model_name: str | None = Field(default=None, max_length=160)
    model_base_url: str | None = Field(default=None, max_length=255)
    max_model_calls_per_run: int | None = Field(default=None, ge=1, le=40)
    max_model_calls_per_day: int | None = Field(default=None, ge=1, le=10_000)
    max_model_input_bytes: int | None = Field(default=None, ge=4096, le=524_288)
    max_model_output_tokens: int | None = Field(default=None, ge=128, le=2048)
    model_api_key: str = Field(default="", max_length=2000, repr=False)
    clear_model_api_key: bool = False
    external_model_disclosure_accepted: bool | None = None
    secondary_model_profiles: list[SecondaryModelProfileRequest] | None = Field(default=None, max_length=2)
    runner_heartbeat_token: str = Field(default="", max_length=128, repr=False)
    clear_runner_heartbeat_token: bool = False
    runner_heartbeat_interval_seconds: int = Field(default=60, ge=30, le=3600)
    private_run_checkpoint_retention_hours: int = Field(default=24, ge=1, le=24)


class ModelCheckRequest(BaseModel):
    model_config = {"extra": "forbid", "protected_namespaces": ()}

    model_provider: str = Field(max_length=40)
    model_name: str = Field(default="", max_length=160)
    model_base_url: str = Field(default="", max_length=255)
    model_api_key: str = Field(default="", max_length=2000, repr=False)


class RunnerHandoffRedeemRequest(BaseModel):
    model_config = {"extra": "forbid", "protected_namespaces": ()}

    handoff_code: str = Field(min_length=32, max_length=128, repr=False)


class ContentRetentionPolicyWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retention_days: int | None = Field(default=None, ge=1, le=3650, strict=True)
    expected_version: int = Field(ge=0, strict=True)
    enabled: bool = Field(default=False, strict=True)
    enforcement: Literal["preview_only", "enforce"] = "preview_only"


class ContentRetentionPurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool | None = Field(default=None, strict=True)
    expected_policy_version: int | None = Field(default=None, ge=0, strict=True)


class ReviewDeviceRegistration(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    device_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expires_at: str = Field(min_length=20, max_length=24)
    ecdh_public_key: str = Field(pattern=r"^[A-Za-z0-9_-]{87}$")
    signing_public_key: str = Field(pattern=r"^[A-Za-z0-9_-]{87}$")
    signature: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$")


class ReviewDeviceBootstrap(ReviewDeviceRegistration):
    token: str = Field(min_length=32, max_length=128, repr=False)


class ReviewDeviceApproval(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    approver_device_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expires_at: str = Field(min_length=20, max_length=24)
    signature: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$")


class ReviewEnvelopeRequest(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    device_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    run_id: str = Field(min_length=1, max_length=128)
    approval_version: int = Field(ge=0, strict=True)
    source_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    expires_at: str = Field(min_length=24, max_length=24)
    signature: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$")


class JiraDiscoveryRequest(BaseModel):
    jira_base_url: str = Field(max_length=255)
    jira_email: str = Field(max_length=255)
    jira_api_token: str = Field(default="", max_length=2000, repr=False)
    service_desk_id: str = Field(default="", max_length=40)


class ServiceNowDiscoveryRequest(BaseModel):
    servicenow_base_url: str = Field(max_length=255)
    servicenow_client_id: str = Field(max_length=255)
    servicenow_client_secret: str = Field(default="", max_length=2000, repr=False)
    servicenow_assignment_group_sys_id: str = Field(default="", max_length=40)
    servicenow_oauth_scope: str = Field(default="", max_length=500)
    servicenow_incident_table: str = Field(default="incident", max_length=64)


class ConfluenceCheckRequest(BaseModel):
    confluence_base_url: str = Field(max_length=255)
    confluence_email: str = Field(max_length=255)
    confluence_api_token: str = Field(default="", max_length=2000, repr=False)
    confluence_space_keys: str = Field(max_length=640)


class LocalKnowledgeCheckRequest(BaseModel):
    knowledge_dir: str = Field(min_length=1, max_length=2048)


JIRA_MONITOR_STATE: dict[str, object] = {
    "enabled": False,
    "last_poll_at": None,
    "last_error": None,
    "new_cases_seen": 0,
    "auto_triaged_count": 0,
    "auto_triage_deferred": 0,
    "retry_pending_count": 0,
    "page_cap_reached": False,
    "auto_triage_enabled": False,
}
RUNNER_HEARTBEAT_STATE = initial_heartbeat_state()
RUNNER_AUDIT_DISPATCH_STATE = initial_dispatch_state()
JIRA_SEEN_KEYS: set[str] = set()
JIRA_PENDING_TRIAGE_ATTEMPTS: dict[str, int] = {}
JIRA_LOCAL_TAGS: dict[str, set[str]] = {}
JIRA_MONITOR_LOCK = asyncio.Lock()
JIRA_MONITOR_BASELINED = False
JIRA_MONITOR_BASELINE_AT: datetime | None = None
JIRA_AUTO_TRIAGE_BASELINE_AT: datetime | None = None
JIRA_AUTO_TRIAGE_WAS_ENABLED = False
WORKFLOW_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
STATE_STORE: WorkflowStateStore | None = None
SETUP_WRITE_LOCK = asyncio.Lock()
# The process cache is a fallback for unit tests and startup before the runner
# store is ready. Normal operation stores only configuration fingerprints and
# timestamps in the workspace-scoped runner database.
SETUP_VALIDATION_STATE: dict[str, dict[str, object]] = {}
MANUAL_SYNC_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
MODEL_CHECK_MAX_AGE = timedelta(minutes=30)


@asynccontextmanager
async def _manual_itsm_sync_guard(provider_id: str) -> AsyncIterator[asyncio.Event]:
    """Coordinate manual queue reads with other runners and the Jira poller."""
    store = STATE_STORE
    if store is None:
        lock = (
            JIRA_MONITOR_LOCK
            if provider_id == "jira-service-management"
            else MANUAL_SYNC_LOCKS.setdefault(provider_id, asyncio.Lock())
        )
        await lock.acquire()
        try:
            yield asyncio.Event()
        finally:
            lock.release()
        return

    lease_owner = uuid4().hex
    try:
        claim = store.claim_manual_itsm_sync(
            provider_id=provider_id,
            lease_owner=lease_owner,
            now=datetime.now(UTC),
            lease_seconds=120,
        )
    except Exception as exc:
        _LOGGER.warning("Manual ITSM sync claim failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Ticket synchronization coordination is unavailable. Retry shortly.",
        ) from exc
    if claim.get("state") != "acquired":
        raise HTTPException(
            status_code=409,
            detail="A queue synchronization is already running for this connection. Retry shortly.",
        )

    lease_lost = asyncio.Event()

    async def renew_lease() -> None:
        while True:
            await asyncio.sleep(30)
            try:
                renewed = store.renew_manual_itsm_sync(
                    provider_id=provider_id,
                    lease_owner=lease_owner,
                    now=datetime.now(UTC),
                    lease_seconds=120,
                )
            except Exception as exc:  # noqa: BLE001 - a lost lease must fence stale results.
                _LOGGER.warning("Manual ITSM sync lease renewal failed (%s)", type(exc).__name__)
                lease_lost.set()
                return
            if not renewed:
                lease_lost.set()
                return

    renewal_task = asyncio.create_task(renew_lease())
    try:
        yield lease_lost
    finally:
        renewal_task.cancel()
        await asyncio.gather(renewal_task, return_exceptions=True)
        try:
            released = store.release_manual_itsm_sync(
                provider_id=provider_id,
                lease_owner=lease_owner,
            )
            if not released:
                lease_lost.set()
        except Exception as exc:  # noqa: BLE001 - lease expiry remains the recovery path.
            lease_lost.set()
            _LOGGER.warning("Manual ITSM sync lease release failed (%s)", type(exc).__name__)


def _load_setup_validation(check_type: str) -> dict[str, object] | None:
    store = STATE_STORE
    if store is None:
        return SETUP_VALIDATION_STATE.get(check_type)
    try:
        return store.load_setup_validation(check_type)
    except Exception as exc:  # noqa: BLE001 - readiness must fail closed on storage errors.
        _LOGGER.warning("Unable to load setup validation proof (%s): %s", check_type, type(exc).__name__)
        return None


def _save_setup_validation(check_type: str, fingerprint: str) -> None:
    checked_at = datetime.now(UTC)
    store = STATE_STORE
    if store is None:
        SETUP_VALIDATION_STATE[check_type] = {"fingerprint": fingerprint, "checked_at": checked_at}
        return
    try:
        store.save_setup_validation(check_type, fingerprint, checked_at)
    except Exception as exc:
        _LOGGER.warning("Unable to persist setup validation proof (%s): %s", check_type, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Setup validation could not be saved. Check runner storage and retry.") from exc


def _clear_setup_validation(check_type: str) -> None:
    SETUP_VALIDATION_STATE.pop(check_type, None)
    store = STATE_STORE
    if store is not None:
        try:
            store.clear_setup_validation(check_type)
        except Exception as exc:
            _LOGGER.warning("Unable to clear setup validation proof (%s): %s", check_type, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Setup validation could not be cleared. Check runner storage and retry.") from exc


def _load_model_draft_validation() -> dict[str, object] | None:
    store = STATE_STORE
    if store is None:
        return SETUP_VALIDATION_STATE.get("model_draft")
    try:
        return store.load_model_draft_validation()
    except Exception as exc:  # noqa: BLE001 - activation must fail closed on storage errors.
        _LOGGER.warning("Unable to load draft model validation proof: %s", type(exc).__name__)
        return None


def _save_model_draft_validation(fingerprint: str) -> None:
    checked_at = datetime.now(UTC)
    store = STATE_STORE
    if store is None:
        SETUP_VALIDATION_STATE["model_draft"] = {"fingerprint": fingerprint, "checked_at": checked_at}
        return
    try:
        store.save_model_draft_validation(fingerprint, checked_at)
    except Exception as exc:
        _LOGGER.warning("Unable to persist draft model validation proof: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Model validation could not be saved. Check runner storage and retry.") from exc


def _clear_model_draft_validation() -> None:
    SETUP_VALIDATION_STATE.pop("model_draft", None)
    store = STATE_STORE
    if store is not None:
        try:
            store.clear_model_draft_validation()
        except Exception as exc:
            _LOGGER.warning("Unable to clear draft model validation proof: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Model validation could not be cleared. Check runner storage and retry.") from exc


def _model_configuration_is_verified(config: ProviderConfig) -> bool:
    fingerprint = _model_validation_fingerprint(config)
    return any(
        _validation_proof_matches(proof, fingerprint)
        for proof in (_load_setup_validation("model"), _load_model_draft_validation())
    )


def _validation_proof_matches(proof: dict[str, object] | None, fingerprint: str, *, now: datetime | None = None) -> bool:
    checked_at = proof.get("checked_at") if proof else None
    current = now or datetime.now(UTC)
    return bool(
        proof
        and proof.get("fingerprint") == fingerprint
        and isinstance(checked_at, datetime)
        and timedelta(0) <= current - checked_at <= MODEL_CHECK_MAX_AGE
    )


def _model_validation_fingerprint(config: ProviderConfig) -> str:
    payload = {
        "provider": config.provider,
        "model": config.model,
        "endpoint": config.base_url.rstrip("/"),
        "key_digest": hashlib.sha256(config.api_key.encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _runner_audit_outbox_counts() -> dict[str, int | bool]:
    try:
        store = STATE_STORE or configured_store()
        return {**store.run_event_outbox_counts(), "available": True}
    except Exception:  # noqa: BLE001 - setup can still be viewed while storage is recovering.
        return {
            "pending": 0,
            "leased": 0,
            "delivered": 0,
            "paused": 0,
            "available": False,
        }


def _workspace_model_usage_status(limit: int) -> dict[str, int | str | bool]:
    now = datetime.now(UTC)
    try:
        store = STATE_STORE or configured_store()
        reserved = store.workspace_model_calls_today(now)
    except Exception:  # noqa: BLE001 - setup remains readable if the runner store is recovering.
        return {
            "available": False,
            "utc_day": now.date().isoformat(),
            "reserved": 0,
            "limit": limit,
            "remaining": 0,
        }
    return {
        "available": True,
        "utc_day": now.date().isoformat(),
        "reserved": reserved,
        "limit": limit,
        "remaining": max(0, limit - reserved),
    }


def _validated_runner_heartbeat_status(value: object) -> dict[str, object]:
    source = value if isinstance(value, dict) else {}
    initial = initial_heartbeat_state()
    statuses = {
        "not_configured", "checking", "coordinated", "healthy", "unreachable",
        "credential_rejected", "unavailable", "renewal_required", "renewal_pending",
        "misconfigured",
    }
    status = source.get("status")
    result: dict[str, object] = {
        "enabled": source.get("enabled") is True,
        "status": status if isinstance(status, str) and status in statuses else initial["status"],
        "last_attempt_at": None,
        "last_success_at": None,
        "interval_seconds": None,
        "last_error": None,
    }
    credential_renewed = source.get("credential_renewed")
    if isinstance(credential_renewed, bool):
        result["credential_renewed"] = credential_renewed
    for key in ("last_attempt_at", "last_success_at"):
        timestamp = source.get(key)
        if isinstance(timestamp, str) and len(timestamp) <= 64:
            result[key] = timestamp
    interval = source.get("interval_seconds")
    if isinstance(interval, int) and not isinstance(interval, bool) and 30 <= interval <= 3600:
        result["interval_seconds"] = interval
    error = source.get("last_error")
    if isinstance(error, str) and len(error) <= 512 and not any(ord(char) < 32 for char in error):
        result["last_error"] = error
    return result


def _runner_heartbeat_status() -> dict[str, object]:
    store = STATE_STORE
    if store is not None:
        try:
            saved = store.load_runner_status("heartbeat")
            if saved:
                return _validated_runner_heartbeat_status(saved)
        except Exception as exc:  # noqa: BLE001 - keep Setup readable during store recovery.
            _LOGGER.warning("Unable to load durable runner heartbeat status (%s)", type(exc).__name__)
    return _validated_runner_heartbeat_status(RUNNER_HEARTBEAT_STATE)


async def _persist_runner_heartbeat_status(value: dict[str, object]) -> None:
    store = STATE_STORE
    if store is None:
        return
    try:
        await asyncio.to_thread(
            store.save_runner_status,
            "heartbeat",
            _validated_runner_heartbeat_status(value),
        )
    except Exception as exc:  # noqa: BLE001 - heartbeat delivery must keep retrying.
        _LOGGER.warning("Unable to save durable runner heartbeat status (%s)", type(exc).__name__)


def _jira_validation_fingerprint(config: JiraConfig) -> str:
    payload = {
        "base_url": config.base_url,
        "email": config.email,
        "service_desk_id": config.service_desk_id,
        "queue_id": config.queue_id,
        "token_digest": hashlib.sha256(config.api_token.encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _confluence_validation_fingerprint(config: ConfluenceConfig) -> str:
    payload = {
        "scope": config.credential_scope,
        "token_digest": hashlib.sha256(config.api_token.encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _servicenow_validation_fingerprint(config: ServiceNowConfig) -> str:
    payload = {
        "scope": config.credential_scope,
        "assignment_group_sys_id": config.assignment_group_sys_id,
        "incident_table": config.incident_table,
        "oauth_scope": config.oauth_scope,
        "secret_digest": hashlib.sha256(config.client_secret.encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@_serialize_local_setup_file
def _persist_local_setup(
    values: dict[str, str],
    api_token: str,
    remove_api_token: bool,
    model_api_key: str = "",
    remove_model_api_key: bool = False,
    confluence_api_token: str = "",
    remove_confluence_api_token: bool = False,
    runner_heartbeat_token: str = "",
    remove_runner_heartbeat_token: bool = False,
    runner_heartbeat_pending_token: str = "",
    remove_runner_heartbeat_pending_token: bool = False,
    servicenow_client_secret: str = "",
    remove_servicenow_client_secret: bool = False,
    profile_api_keys: dict[str, str] | None = None,
    remove_profile_api_keys: tuple[str, ...] = (),
    audit_callback: Callable[[], None] | None = None,
) -> None:
    """Update local config under the cross-process lock and audit before commit."""
    env_path = _configured_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".env.", suffix=".tmp", dir=env_path.parent, delete=False
    ) as handle:
        staged_path = Path(handle.name)
    prior_env_content = env_path.read_bytes() if env_path.is_file() else None
    prior_env_mode = env_path.stat().st_mode if prior_env_content is not None else None
    try:
        if env_path.is_file():
            shutil.copy2(env_path, staged_path)
        for name, value in values.items():
            set_key(str(staged_path), name, value, quote_mode="always")
        if api_token:
            set_key(str(staged_path), "JSM_API_TOKEN", api_token, quote_mode="always")
        elif remove_api_token:
            unset_key(str(staged_path), "JSM_API_TOKEN")
        if model_api_key:
            set_key(str(staged_path), "MODEL_API_KEY", model_api_key, quote_mode="always")
        elif remove_model_api_key:
            unset_key(str(staged_path), "MODEL_API_KEY")
            unset_key(str(staged_path), "MODEL_API_KEY_SCOPE")
        if confluence_api_token:
            set_key(str(staged_path), "CONFLUENCE_API_TOKEN", confluence_api_token, quote_mode="always")
        elif remove_confluence_api_token:
            unset_key(str(staged_path), "CONFLUENCE_API_TOKEN")
        if runner_heartbeat_token:
            set_key(
                str(staged_path),
                "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN",
                runner_heartbeat_token,
                quote_mode="always",
            )
        elif remove_runner_heartbeat_token:
            unset_key(str(staged_path), "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN")
        if runner_heartbeat_pending_token:
            set_key(
                str(staged_path),
                "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING",
                runner_heartbeat_pending_token,
                quote_mode="always",
            )
        elif remove_runner_heartbeat_pending_token:
            unset_key(str(staged_path), "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING")
        if servicenow_client_secret:
            set_key(
                str(staged_path),
                "SERVICENOW_CLIENT_SECRET",
                servicenow_client_secret,
                quote_mode="always",
            )
        elif remove_servicenow_client_secret:
            unset_key(str(staged_path), "SERVICENOW_CLIENT_SECRET")
            unset_key(str(staged_path), "SERVICENOW_CLIENT_SECRET_SCOPE")
        for profile_id, secret in (profile_api_keys or {}).items():
            if profile_id not in {"COUNCIL", "JUDGE"}:
                raise ValueError("Unknown runner model profile.")
            if secret:
                set_key(str(staged_path), f"{profile_id}_API_KEY", secret, quote_mode="always")
        for profile_id in remove_profile_api_keys:
            if profile_id not in {"COUNCIL", "JUDGE"}:
                raise ValueError("Unknown runner model profile.")
            unset_key(str(staged_path), f"{profile_id}_API_KEY")
            unset_key(str(staged_path), f"{profile_id}_API_KEY_SCOPE")
            unset_key(str(staged_path), f"{profile_id}_CONSENT_SCOPE")
            unset_key(str(staged_path), f"ALLOW_{profile_id}_EXTERNAL_TICKET_INFERENCE")
        if os.name != "nt":
            staged_path.chmod(0o600)
        os.replace(staged_path, env_path)
        if audit_callback is not None:
            try:
                audit_callback()
            except Exception:
                if prior_env_content is None:
                    env_path.unlink(missing_ok=True)
                else:
                    restore_path: Path | None = None
                    with tempfile.NamedTemporaryFile(
                        prefix=".env.restore.", suffix=".tmp", dir=env_path.parent, delete=False
                    ) as restore_handle:
                        restore_path = Path(restore_handle.name)
                        restore_handle.write(prior_env_content)
                    try:
                        if prior_env_mode is not None:
                            restore_path.chmod(prior_env_mode)
                        os.replace(restore_path, env_path)
                    finally:
                        if restore_path is not None:
                            restore_path.unlink(missing_ok=True)
                raise
    except Exception:
        staged_path.unlink(missing_ok=True)
        raise

    os.environ.update(values)
    if api_token:
        os.environ["JSM_API_TOKEN"] = api_token
    elif remove_api_token:
        os.environ.pop("JSM_API_TOKEN", None)
    if model_api_key:
        os.environ["MODEL_API_KEY"] = model_api_key
    elif remove_model_api_key:
        os.environ.pop("MODEL_API_KEY", None)
        os.environ.pop("MODEL_API_KEY_SCOPE", None)
    if confluence_api_token:
        os.environ["CONFLUENCE_API_TOKEN"] = confluence_api_token
    elif remove_confluence_api_token:
        os.environ.pop("CONFLUENCE_API_TOKEN", None)
    if runner_heartbeat_token:
        os.environ["SUPPORT_CONTROL_PLANE_RUNNER_TOKEN"] = runner_heartbeat_token
    elif remove_runner_heartbeat_token:
        os.environ.pop("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", None)
    if runner_heartbeat_pending_token:
        os.environ["SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING"] = (
            runner_heartbeat_pending_token
        )
    elif remove_runner_heartbeat_pending_token:
        os.environ.pop("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING", None)
    if servicenow_client_secret:
        os.environ["SERVICENOW_CLIENT_SECRET"] = servicenow_client_secret
    elif remove_servicenow_client_secret:
        os.environ.pop("SERVICENOW_CLIENT_SECRET", None)
        os.environ.pop("SERVICENOW_CLIENT_SECRET_SCOPE", None)
    for profile_id, secret in (profile_api_keys or {}).items():
        if secret:
            os.environ[f"{profile_id}_API_KEY"] = secret
    for profile_id in remove_profile_api_keys:
        for name in (
            f"{profile_id}_API_KEY", f"{profile_id}_API_KEY_SCOPE",
            f"{profile_id}_CONSENT_SCOPE", f"ALLOW_{profile_id}_EXTERNAL_TICKET_INFERENCE",
        ):
            os.environ.pop(name, None)


_SETUP_AUDIT_FIELDS: dict[str, tuple[str, ...]] = {
    "jira": ("JSM_BASE_URL", "JSM_USER_EMAIL", "JSM_SERVICE_DESK_ID", "JSM_QUEUE_ID"),
    "servicenow": (
        "SERVICENOW_BASE_URL", "SERVICENOW_CLIENT_ID",
        "SERVICENOW_ASSIGNMENT_GROUP_SYS_ID", "SERVICENOW_OAUTH_SCOPE",
        "SERVICENOW_INCIDENT_TABLE", "SERVICENOW_CLIENT_SECRET_SCOPE",
    ),
    "knowledge": (
        "KNOWLEDGE_DIR", "KNOWLEDGE_PROVIDER", "CONFLUENCE_BASE_URL",
        "CONFLUENCE_USER_EMAIL", "CONFLUENCE_SPACE_KEYS",
        "CONFLUENCE_API_TOKEN_SCOPE", "CONFLUENCE_TICKET_SEARCH_ALLOWED",
        "CONFLUENCE_SEARCH_CONSENT_SCOPE",
    ),
    "model": (
        "MODEL_PROVIDER", "MODEL_NAME", "MODEL_BASE_URL", "MODEL_API_KEY_SCOPE",
        "MAX_MODEL_CALLS_PER_RUN", "MAX_MODEL_CALLS_PER_DAY",
        "MODEL_MAX_INPUT_BYTES", "MODEL_MAX_OUTPUT_TOKENS", "ALLOW_EXTERNAL_TICKET_INFERENCE",
        "COUNCIL_PROVIDER", "COUNCIL_MODEL", "COUNCIL_BASE_URL", "COUNCIL_API_KEY_SCOPE",
        "COUNCIL_CONSENT_SCOPE", "ALLOW_COUNCIL_EXTERNAL_TICKET_INFERENCE",
        "JUDGE_PROVIDER", "JUDGE_MODEL", "JUDGE_BASE_URL", "JUDGE_API_KEY_SCOPE",
        "JUDGE_CONSENT_SCOPE", "ALLOW_JUDGE_EXTERNAL_TICKET_INFERENCE",
    ),
    "triage": (
        "JSM_AUTO_TRIAGE_NEW_TICKETS", "JSM_POLL_INTERVAL_SECONDS",
        "JSM_AUTO_TRIAGE_MAX_PER_POLL", "JSM_AUTO_TRIAGE_WORKFLOW_ID",
        "SUPPORT_N1_KEYWORDS",
        "SUPPORT_N3_PLUS_KEYWORDS", "SUPPORT_N3_KEYWORDS",
    ),
    "runner": ("SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS",),
    "retention": ("PRIVATE_RUN_CHECKPOINT_RETENTION_HOURS",),
}

_SETUP_SECRET_ENV_NAMES = frozenset(
    {
        "JSM_API_TOKEN",
        "SERVICENOW_CLIENT_SECRET",
        "CONFLUENCE_API_TOKEN",
        "MODEL_API_KEY",
        "COUNCIL_API_KEY",
        "JUDGE_API_KEY",
        "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN",
        "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING",
    }
)
_SETUP_SYNC_ENV_NAMES = frozenset(
    name for group in _SETUP_AUDIT_FIELDS.values() for name in group
) | _SETUP_SECRET_ENV_NAMES | {"MODEL_CONSENT_SCOPE"}
_SETUP_ENV_RELOAD_LOCK = threading.RLock()


def _setup_env_file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        metadata = path.stat()
    except FileNotFoundError:
        return None
    return (str(path.resolve()), metadata.st_mtime_ns, metadata.st_size, metadata.st_ino)


def _initial_setup_env_state() -> tuple[set[str], tuple[str, int, int, int] | None]:
    path = _configured_env_path()
    try:
        keys = set(dotenv_values(path)) & _SETUP_SYNC_ENV_NAMES
        return keys, _setup_env_file_signature(path)
    except (OSError, UnicodeError, ValueError):
        return set(), None


_SETUP_FILE_ENV_KEYS, _SETUP_FILE_SIGNATURE = _initial_setup_env_state()


def _refresh_setup_environment_from_file() -> None:
    """Apply changed runner settings from the shared env file in each worker."""
    global _SETUP_FILE_ENV_KEYS, _SETUP_FILE_SIGNATURE
    path = _configured_env_path()
    signature = _setup_env_file_signature(path)
    if signature == _SETUP_FILE_SIGNATURE:
        return

    with _SETUP_ENV_RELOAD_LOCK:
        signature = _setup_env_file_signature(path)
        if signature == _SETUP_FILE_SIGNATURE:
            return
        with _local_setup_file_lock(path):
            signature = _setup_env_file_signature(path)
            if signature == _SETUP_FILE_SIGNATURE:
                return
            values = dotenv_values(path, encoding="utf-8") if signature is not None else {}
            file_keys = set(values) & _SETUP_SYNC_ENV_NAMES
            for name in _SETUP_SYNC_ENV_NAMES:
                if name in values:
                    if (
                        name in _SETUP_SECRET_ENV_NAMES
                        and name in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                    ):
                        continue
                    value = values[name]
                    os.environ[name] = "" if value is None else value
                elif (
                    name in _SETUP_FILE_ENV_KEYS
                    and name not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ):
                    os.environ.pop(name, None)
            _SETUP_FILE_ENV_KEYS = file_keys
            _SETUP_FILE_SIGNATURE = signature


def _setup_changed_scopes(
    values: dict[str, str],
    *,
    secret_changes: set[str],
) -> list[str]:
    changed = set(secret_changes)
    for scope, names in _SETUP_AUDIT_FIELDS.items():
        if any(os.getenv(name, "") != values.get(name, os.getenv(name, "")) for name in names):
            changed.add(scope)
    return sorted(changed)


def _save_case(case: CaseRecord) -> None:
    if STATE_STORE is not None:
        STATE_STORE.save_case(case)


def _save_run(
    run: WorkflowResult,
    *,
    audit_event: tuple[str, str, str, dict[str, object]] | None = None,
    execution_claim: tuple[str, str] | None = None,
    expected_status: str | None = None,
    expected_approval_version: int | None = None,
    model_review_claim: tuple[str, int] | None = None,
    auto_triage_claim: tuple[str, str] | None = None,
) -> bool:
    if STATE_STORE is not None:
        return STATE_STORE.save_run(
            run,
            audit_event=audit_event,
            execution_claim=execution_claim,
            expected_status=expected_status,
            expected_approval_version=expected_approval_version,
            model_review_claim=model_review_claim,
            auto_triage_claim=auto_triage_claim,
        )
    return True


def _persist_failed_edit_review_usage(
    result: WorkflowResult,
    *,
    model_call_counter: list[int],
    expected_version: int,
    actor_metadata: dict[str, object] | None,
    claim_owner: str | None = None,
) -> None:
    """Keep provider-call attempts and observed usage visible after review failure."""
    while len(model_call_counter) < 4:
        model_call_counter.append(0)
    if model_call_counter[0] <= result.model_calls and claim_owner is None:
        return
    used_calls = max(0, model_call_counter[0] - result.model_calls)
    result.model_calls = model_call_counter[0]
    result.model_input_tokens = model_call_counter[1]
    result.model_output_tokens = model_call_counter[2]
    result.model_usage_unreported_attempts = model_call_counter[3]
    saved = _save_run(
        result,
        expected_status="awaiting_human" if STATE_STORE is not None else None,
        expected_approval_version=(expected_version if STATE_STORE is not None else None),
        audit_event=(
            result.id,
            result.case_id,
            "model.review_failed",
            {
                "from_status": "awaiting_human",
                "to_status": "awaiting_human",
                "decision_version": expected_version,
                "model_calls_delta": used_calls,
                **(actor_metadata or {}),
            },
        ),
        model_review_claim=(claim_owner, used_calls) if claim_owner is not None else None,
    )
    if saved:
        _cache_run(result)
    elif STATE_STORE is not None:
        latest = STATE_STORE.load_run(result.id)
        if latest is not None:
            _cache_run(latest)


def _record_published_execution_stage(
    store: WorkflowStateStore,
    idempotency_key: str,
    lease_owner: str,
    run_id: str,
    attempt: int,
    stage: StageRecord,
    ordinal: int,
    private_checkpoint: dict[str, object] | None = None,
) -> None:
    now = datetime.now(UTC)
    if not store.checkpoint_published_run_step(
        idempotency_key=idempotency_key,
        lease_owner=lease_owner,
        run_id=run_id,
        attempt=attempt,
        ordinal=ordinal,
        stage_id=stage.id,
        status=stage.status,
        elapsed_ms=stage.elapsed_ms,
        recorded_at=now,
        private_checkpoint=private_checkpoint,
        private_checkpoint_retention_hours=_private_run_checkpoint_retention_hours(),
    ):
        raise RuntimeError("Published workflow execution lease expired or was transferred.")


def _enabled_env(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes"}


def _monitor_checkpoint() -> dict[str, object]:
    return {
        "seen_keys": sorted(JIRA_SEEN_KEYS),
        "pending_attempts": dict(JIRA_PENDING_TRIAGE_ATTEMPTS),
        "local_tags": {case_id: sorted(tags) for case_id, tags in JIRA_LOCAL_TAGS.items()},
        "monitor_baselined": JIRA_MONITOR_BASELINED,
        "monitor_baseline_at": JIRA_MONITOR_BASELINE_AT.isoformat() if JIRA_MONITOR_BASELINE_AT else None,
        "auto_triage_baseline_at": JIRA_AUTO_TRIAGE_BASELINE_AT.isoformat() if JIRA_AUTO_TRIAGE_BASELINE_AT else None,
        "auto_triage_was_enabled": JIRA_AUTO_TRIAGE_WAS_ENABLED,
        "monitor_status": _validated_monitor_status(JIRA_MONITOR_STATE),
    }


def _save_monitor_checkpoint() -> None:
    if STATE_STORE is not None:
        STATE_STORE.save_monitor_state(_monitor_checkpoint())


def _save_monitor_status() -> None:
    """Persist health without overwriting checkpoint data from another worker."""
    store = STATE_STORE
    if store is None:
        return
    try:
        store.save_monitor_status(_validated_monitor_status(JIRA_MONITOR_STATE))
    except Exception as exc:  # noqa: BLE001 - status persistence must not stop intake.
        _LOGGER.warning("Unable to save durable Jira monitor status (%s)", type(exc).__name__)


def _validated_monitor_status(value: object) -> dict[str, object]:
    """Keep only bounded, content-free health fields in the shared checkpoint."""
    source = value if isinstance(value, dict) else {}
    result: dict[str, object] = {
        "enabled": source.get("enabled") is True,
        "last_poll_at": None,
        "last_error": None,
        "new_cases_seen": 0,
        "auto_triaged_count": 0,
        "auto_triage_deferred": 0,
        "retry_pending_count": 0,
        "page_cap_reached": source.get("page_cap_reached") is True,
        "auto_triage_enabled": source.get("auto_triage_enabled") is True,
    }
    last_poll_at = source.get("last_poll_at")
    if isinstance(last_poll_at, str) and len(last_poll_at) <= 64:
        result["last_poll_at"] = last_poll_at
    last_error = source.get("last_error")
    if isinstance(last_error, str) and len(last_error) <= 512:
        result["last_error"] = last_error
    for key in (
        "new_cases_seen",
        "auto_triaged_count",
        "auto_triage_deferred",
        "retry_pending_count",
    ):
        count = source.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            result[key] = count
    return result


def _load_jira_monitor_status() -> dict[str, object]:
    """Read the shared monitor-health projection without mutating worker caches."""
    store = STATE_STORE
    if store is None:
        return _validated_monitor_status(JIRA_MONITOR_STATE)
    try:
        checkpoint = store.load_monitor_state()
    except Exception as exc:  # noqa: BLE001 - keep the status route available during recovery.
        _LOGGER.warning("Unable to load durable Jira monitor status (%s)", type(exc).__name__)
        return _validated_monitor_status(JIRA_MONITOR_STATE)
    status = checkpoint.get("monitor_status")
    if not isinstance(status, dict):
        return _validated_monitor_status(JIRA_MONITOR_STATE)
    return _validated_monitor_status(status)


def _restore_monitor_checkpoint(state: dict[str, object]) -> None:
    global JIRA_MONITOR_BASELINED, JIRA_MONITOR_BASELINE_AT
    global JIRA_AUTO_TRIAGE_BASELINE_AT, JIRA_AUTO_TRIAGE_WAS_ENABLED
    monitor_status = state.get("monitor_status")
    if isinstance(monitor_status, dict):
        JIRA_MONITOR_STATE.update(_validated_monitor_status(monitor_status))
    JIRA_SEEN_KEYS.clear()
    JIRA_PENDING_TRIAGE_ATTEMPTS.clear()
    JIRA_LOCAL_TAGS.clear()
    seen = state.get("seen_keys")
    if isinstance(seen, list):
        JIRA_SEEN_KEYS.update(value for value in seen if isinstance(value, str))
    attempts = state.get("pending_attempts")
    if isinstance(attempts, dict):
        for case_id, count in attempts.items():
            if isinstance(case_id, str) and isinstance(count, int) and 0 <= count <= 3:
                JIRA_PENDING_TRIAGE_ATTEMPTS[case_id] = count
    tags = state.get("local_tags")
    if isinstance(tags, dict):
        for case_id, values in tags.items():
            if isinstance(case_id, str) and isinstance(values, list):
                JIRA_LOCAL_TAGS[case_id] = {
                    tag for tag in values if isinstance(tag, str) and tag.startswith("studio-triage-")
                }
    for case_id, case in CASES.items():
        JIRA_LOCAL_TAGS.setdefault(
            case_id, {tag for tag in case.tags if tag.startswith("studio-triage-")}
        )
    JIRA_MONITOR_BASELINED = state.get("monitor_baselined") is True
    for name, global_name in (
        ("monitor_baseline_at", "monitor"),
        ("auto_triage_baseline_at", "auto"),
    ):
        raw = state.get(name)
        try:
            value = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            value = None
        if global_name == "monitor":
            JIRA_MONITOR_BASELINE_AT = value
        else:
            JIRA_AUTO_TRIAGE_BASELINE_AT = value
    JIRA_AUTO_TRIAGE_WAS_ENABLED = state.get("auto_triage_was_enabled") is True


def _refresh_jira_monitor_snapshot(store: WorkflowStateStore) -> None:
    """Replace process-local monitor snapshots with the current durable workspace state."""
    CASES.clear()
    CASES.update(store.load_cases())
    _restore_monitor_checkpoint(store.load_monitor_state())


def _private_local_mode_enabled() -> bool:
    return _enabled_env("PRIVATE_LOCAL_MODE")


def _validate_private_local_mode() -> None:
    if not _private_local_mode_enabled():
        return
    provider = ProviderConfig.from_env()
    if provider.provider != "ollama-local" or not provider.live:
        raise RuntimeError(
            "PRIVATE_LOCAL_MODE requires MODEL_PROVIDER=ollama-local, a loopback endpoint or the enabled private Compose service at ollama:11434, and a model name."
        )
    if any(
        os.getenv(name, "").strip()
        for name in (
            "JSM_BASE_URL",
            "JSM_USER_EMAIL",
            "JSM_API_TOKEN",
            "JSM_SERVICE_DESK_ID",
            "JSM_QUEUE_ID",
        )
    ):
        raise RuntimeError(
            "PRIVATE_LOCAL_MODE refuses Jira connector configuration; remove all JSM settings."
        )
    if (
        _enabled_env("ALLOW_EXTERNAL_TICKET_INFERENCE")
        or _enabled_env("JSM_AUTO_TRIAGE_NEW_TICKETS")
        or any(
            os.getenv(name, "").strip()
            for name in (
                "COUNCIL_PROVIDER",
                "COUNCIL_MODEL",
                "COUNCIL_API_KEY",
                "COUNCIL_BASE_URL",
                "JUDGE_PROVIDER",
                "JUDGE_MODEL",
                "JUDGE_API_KEY",
                "JUDGE_BASE_URL",
            )
        )
    ):
        raise RuntimeError(
            "PRIVATE_LOCAL_MODE refuses external inference consent and council/judge profiles."
        )


def _workflow_lock(case_id: str) -> asyncio.Lock:
    return WORKFLOW_LOCKS.setdefault(case_id, asyncio.Lock())


AUTO_TRIAGE_LEASE_SECONDS = 120
AUTO_TRIAGE_RENEW_SECONDS = 30


class AutoTriageLeaseLost(RuntimeError):
    """An auto-triage worker no longer owns its durable case claim."""


async def _renew_auto_triage_claim(
    store,
    *,
    case_id: str,
    lease_owner: str,
    lost: asyncio.Event,
    worker_task: asyncio.Task,
) -> None:
    while True:
        await asyncio.sleep(AUTO_TRIAGE_RENEW_SECONDS)
        try:
            renewed = await asyncio.to_thread(
                store.renew_auto_triage,
                case_id=case_id,
                lease_owner=lease_owner,
                now=datetime.now(UTC),
                lease_seconds=AUTO_TRIAGE_LEASE_SECONDS,
            )
        except Exception:  # noqa: BLE001 - failure to prove ownership must fail closed
            renewed = False
        if not renewed:
            lost.set()
            worker_task.cancel()
            return


def _tag_local_case(case_id: str, tag: str, enabled: bool) -> None:
    store = STATE_STORE
    case = _load_active_case(case_id)
    if store is not None:
        if case is None:
            return
        updated = store.update_jira_triage_tag(
            case_id, tag, enabled, fallback_case=case
        )
        if updated is not None:
            tags = {
                value for value in updated.tags if value.startswith("studio-triage-")
            }
            if tags:
                JIRA_LOCAL_TAGS[case_id] = tags
            else:
                JIRA_LOCAL_TAGS.pop(case_id, None)
            CASES[case_id] = updated
        return

    tags = JIRA_LOCAL_TAGS.setdefault(case_id, set())
    if enabled:
        tags.add(tag)
    else:
        tags.discard(tag)
    if not tags:
        JIRA_LOCAL_TAGS.pop(case_id, None)
    if case is not None:
        preserved = [item for item in case.tags if item.startswith("studio-triage-")]
        case_tags = set(case.tags) - set(preserved)
        case_tags.update(JIRA_LOCAL_TAGS.get(case_id, set()))
        updated_case = case.model_copy(update={"tags": sorted(case_tags)})
        _save_case(updated_case)
        CASES[case_id] = updated_case


def _durable_jira_local_tags(
    case_id: str, checkpoint: dict[str, object] | None = None
) -> set[str]:
    """Merge this worker's tag cache with tags persisted by other workers."""
    tags = set(JIRA_LOCAL_TAGS.get(case_id, set()))
    store = STATE_STORE
    persisted = (
        store.load_case(case_id) if store is not None else CASES.get(case_id)
    )
    if persisted is not None:
        tags.update(
            value for value in persisted.tags if value.startswith("studio-triage-")
        )
    if checkpoint is not None:
        local_tags = checkpoint.get("local_tags")
        checkpoint_tags = local_tags.get(case_id) if isinstance(local_tags, dict) else None
        if isinstance(checkpoint_tags, list):
            tags.update(
                value
                for value in checkpoint_tags
                if isinstance(value, str) and value.startswith("studio-triage-")
            )
    return tags


def _monitor_interval_seconds() -> int:
    try:
        configured = int(os.getenv("JSM_POLL_INTERVAL_SECONDS", "60"))
    except ValueError:
        configured = 60
    return max(15, min(900, configured))


def _auto_triage_limit() -> int:
    try:
        configured = int(os.getenv("JSM_AUTO_TRIAGE_MAX_PER_POLL", "5"))
    except ValueError:
        configured = 5
    return max(1, min(10, configured))


def _created_after_baseline(created_at: str, baseline: datetime | None) -> bool:
    if baseline is None:
        return False
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    return created.astimezone(UTC) > baseline


async def _poll_jira_once() -> None:
    global JIRA_MONITOR_BASELINED, JIRA_MONITOR_BASELINE_AT
    global JIRA_AUTO_TRIAGE_BASELINE_AT, JIRA_AUTO_TRIAGE_WAS_ENABLED
    if _private_local_mode_enabled():
        JIRA_MONITOR_STATE.update(enabled=False, last_error=None)
        _save_monitor_status()
        return
    config = JiraConfig.from_env()
    if not config.configured:
        JIRA_MONITOR_STATE.update(enabled=False, last_error=None)
        _save_monitor_status()
        return
    adapter = create_itsm_adapter("jira-service-management", config)

    auto_triage_requested = _enabled_env("JSM_AUTO_TRIAGE_NEW_TICKETS")
    readiness_pause = False
    if auto_triage_requested:
        readiness_pause = _setup_readiness().get("can_activate_auto_intake") is not True
    auto_triage = auto_triage_requested and not readiness_pause
    async with JIRA_MONITOR_LOCK:
        poll_started_at = datetime.now(UTC)
        if auto_triage and not JIRA_AUTO_TRIAGE_WAS_ENABLED:
            JIRA_AUTO_TRIAGE_BASELINE_AT = poll_started_at
        elif not auto_triage:
            JIRA_AUTO_TRIAGE_BASELINE_AT = None
        JIRA_AUTO_TRIAGE_WAS_ENABLED = auto_triage
        remote_cases: list[CaseRecord] = []
        page_size = 50
        maximum = 200
        page_cap_reached = False
        for start in range(0, maximum + page_size, page_size):
            page = await adapter.list_queue_cases(limit=page_size, start=start)
            if start == maximum:
                page_cap_reached = bool(page)
                break
            remote_cases.extend(page)
            if len(page) < page_size:
                break
        unique_cases = {case.id: case for case in remote_cases}
        remote_cases = list(unique_cases.values())
        now = datetime.now(UTC).isoformat(timespec="seconds")
        saved_remote_cases: list[CaseRecord] = []
        for case in remote_cases:
            synced_case = case.model_copy(
                update={
                    "tags": sorted(set(case.tags) | JIRA_LOCAL_TAGS.get(case.id, set()))
                }
            )
            try:
                _save_case(synced_case)
            except ContentPurgeRestoreBlocked:
                CASES.pop(case.id, None)
                JIRA_SEEN_KEYS.discard(case.id)
                JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                JIRA_LOCAL_TAGS.pop(case.id, None)
                continue
            CASES[case.id] = synced_case
            saved_remote_cases.append(synced_case)

        remote_cases = saved_remote_cases
        new_cases = [case for case in remote_cases if case.id not in JIRA_SEEN_KEYS]
        JIRA_SEEN_KEYS.update(case.id for case in remote_cases)
        # The first successful poll establishes a creation-time baseline. The
        # auto-triage baseline also resets when its opt-in setting is enabled.
        if not JIRA_MONITOR_BASELINED:
            JIRA_MONITOR_BASELINED = True
            JIRA_MONITOR_BASELINE_AT = poll_started_at
        new_cases_after_monitor_baseline = [
            case
            for case in new_cases
            if _created_after_baseline(case.created_at, JIRA_MONITOR_BASELINE_AT)
        ]
        new_cases_seen = len(new_cases_after_monitor_baseline)
        new_cases = [
            case
            for case in new_cases_after_monitor_baseline
            if auto_triage
            and _created_after_baseline(case.created_at, JIRA_AUTO_TRIAGE_BASELINE_AT)
        ]

        current_ids = {case.id for case in remote_cases}
        for case_id in list(JIRA_PENDING_TRIAGE_ATTEMPTS):
            if case_id not in current_ids and not page_cap_reached:
                JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case_id, None)
                _tag_local_case(case_id, "studio-triage-retry-pending", False)
        if auto_triage:
            for case in new_cases:
                JIRA_PENDING_TRIAGE_ATTEMPTS.setdefault(case.id, 0)
        pending_cases = [
            case
            for case in remote_cases
            if case.id in JIRA_PENDING_TRIAGE_ATTEMPTS
        ]
        JIRA_MONITOR_STATE.update(
            enabled=True,
            last_poll_at=now,
            last_error=None,
            new_cases_seen=new_cases_seen,
            auto_triaged_count=0,
            auto_triage_deferred=0,
            retry_pending_count=len(JIRA_PENDING_TRIAGE_ATTEMPTS),
            page_cap_reached=page_cap_reached,
            auto_triage_enabled=auto_triage,
        )
        _save_monitor_checkpoint()

    if readiness_pause:
        JIRA_MONITOR_STATE["last_error"] = (
            "Auto-triage paused: setup readiness checks are missing or expired."
        )
        _save_monitor_checkpoint()

    if not auto_triage or not pending_cases:
        return

    auto_published: PublishedWorkflow | None = None
    auto_execution_plan: ExecutionPlan | None = None
    try:
        auto_workflow = _auto_intake_workflow()
        if auto_workflow is None:
            raise ExecutionPlanError("The selected workflow needs a current synthetic test.")
        auto_published, auto_execution_plan = auto_workflow
    except (ExecutionPlanError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        JIRA_MONITOR_STATE["last_error"] = f"Auto-triage paused: the selected workflow is not ready ({type(exc).__name__})."
        for case in pending_cases:
            _tag_local_case(case.id, "studio-triage-retry-pending", True)
        _save_monitor_checkpoint()
        return

    knowledge = knowledge_status()
    provider = ProviderConfig.from_env()
    if (
        knowledge["mode"] != "local"
        or not knowledge["configured"]
        or not knowledge["available"]
    ):
        JIRA_MONITOR_STATE["last_error"] = (
            "Auto-triage paused: operator knowledge is not configured."
        )
        for case in pending_cases:
            _tag_local_case(case.id, "studio-triage-paused-knowledge", True)
        _save_monitor_checkpoint()
        return
    if (
        provider.requires_external_ticket_consent
        and not provider.external_ticket_inference_allowed
    ):
        JIRA_MONITOR_STATE["last_error"] = (
            "Auto-triage paused: external ticket inference is disabled."
        )
        for case in pending_cases:
            _tag_local_case(case.id, "studio-triage-paused-consent", True)
        _save_monitor_checkpoint()
        return
    if provider.requires_external_ticket_consent and not provider.live:
        JIRA_MONITOR_STATE["last_error"] = (
            "Auto-triage paused: selected external model credentials are not configured "
            "for the current provider destination."
        )
        for case in pending_cases:
            _tag_local_case(case.id, "studio-triage-paused-model-setup", True)
        _save_monitor_checkpoint()
        return

    if auto_triage and provider.live:
        try:
            quota_store = STATE_STORE or configured_store()
            used_today = quota_store.workspace_model_calls_today(datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - fail closed if durable usage is unavailable.
            JIRA_MONITOR_STATE["last_error"] = (
                f"Auto-triage paused: workspace model-usage storage is unavailable ({type(exc).__name__})."
            )
            _save_monitor_checkpoint()
            return
        if used_today >= provider.max_calls_per_day:
            JIRA_MONITOR_STATE["last_error"] = (
                "Auto-triage paused: workspace daily model-call limit reached; it resets at 00:00 UTC."
            )
            JIRA_MONITOR_STATE["retry_pending_count"] = len(JIRA_PENDING_TRIAGE_ATTEMPTS)
            for pending_case in pending_cases:
                _tag_local_case(pending_case.id, "studio-triage-retry-pending", True)
            _save_monitor_checkpoint()
            return

    ordered_pending_cases = sorted(
        pending_cases, key=lambda item: item.created_at, reverse=True
    )
    limit = _auto_triage_limit()
    selected_for_auto_triage = ordered_pending_cases[:limit]
    JIRA_MONITOR_STATE["auto_triage_deferred"] = max(
        0, len(ordered_pending_cases) - len(selected_for_auto_triage)
    )
    for case in selected_for_auto_triage:
        async with _workflow_lock(case.id):
            triage_owner = uuid4().hex
            store = STATE_STORE
            triage_claimed = False
            if store is not None:
                triage_claim = store.claim_auto_triage(
                    case_id=case.id,
                    lease_owner=triage_owner,
                    now=datetime.now(UTC),
                    max_attempts=3,
                    lease_seconds=AUTO_TRIAGE_LEASE_SECONDS,
                )
                claim_state = str(triage_claim["state"])
                if claim_state == "in_progress":
                    continue
                if claim_state == "completed":
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    _tag_local_case(case.id, "studio-triage-retry-pending", False)
                    _save_monitor_checkpoint()
                    continue
                if claim_state == "exhausted":
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    JIRA_MONITOR_STATE["last_error"] = (
                        "Auto-triage stopped after three interrupted or failed attempts."
                    )
                    _tag_local_case(case.id, "studio-triage-retry-pending", False)
                    _tag_local_case(case.id, "studio-triage-failed", True)
                    _save_monitor_checkpoint()
                    continue
                triage_claimed = True
                attempts = int(triage_claim["attempt"])
            else:
                attempts = JIRA_PENDING_TRIAGE_ATTEMPTS.get(case.id, 0)
                if attempts >= 3:
                    JIRA_MONITOR_STATE["last_error"] = (
                        "Auto-triage stopped after three interrupted or failed attempts."
                    )
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    _tag_local_case(case.id, "studio-triage-retry-pending", False)
                    _tag_local_case(case.id, "studio-triage-failed", True)
                    _save_monitor_checkpoint()
                    continue
                attempts += 1

            has_existing_run = (
                store.has_run_for_case(case.id)
                if store is not None
                else any(run.case_id == case.id for run in _run_snapshot().values())
            )
            if has_existing_run:
                if triage_claimed and store is not None:
                    store.release_auto_triage(
                        case_id=case.id,
                        lease_owner=triage_owner,
                        now=datetime.now(UTC),
                        completed=True,
                    )
                JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                _tag_local_case(case.id, "studio-triage-retry-pending", False)
                _save_monitor_checkpoint()
                continue
            # Reserve the attempt before any provider work. A process restart during
            # generation therefore cannot silently grant an unbounded retry.
            JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = attempts
            _save_monitor_checkpoint()
            lease_lost = asyncio.Event()
            renewal_task = None
            worker_task = asyncio.current_task()
            if triage_claimed and store is not None and worker_task is not None:
                renewal_task = asyncio.create_task(
                    _renew_auto_triage_claim(
                        store,
                        case_id=case.id,
                        lease_owner=triage_owner,
                        lost=lease_lost,
                        worker_task=worker_task,
                    )
                )
            try:
                details = await adapter.get_request_details(case.external_key or case.id)
                if triage_claimed and store is not None and not store.renew_auto_triage(
                    case_id=case.id,
                    lease_owner=triage_owner,
                    now=datetime.now(UTC),
                    lease_seconds=AUTO_TRIAGE_LEASE_SECONDS,
                ):
                    lease_lost.set()
                    raise AutoTriageLeaseLost("Auto-triage ownership expired.")
                if str(details.get("status_category", "")).upper() == "DONE":
                    done_case = case.model_copy(
                        update={
                            "title": details["summary"],
                            "body": details["description"],
                            "status": str(details.get("status") or case.status),
                            "priority": str(details.get("priority") or case.priority),
                            "category": str(details.get("category") or case.category),
                            "requester": str(details.get("requester") or case.requester),
                        }
                    )
                    _save_case(done_case)
                    CASES[case.id] = done_case
                    if triage_claimed and store is not None:
                        released = store.release_auto_triage(
                            case_id=case.id,
                            lease_owner=triage_owner,
                            now=datetime.now(UTC),
                            completed=True,
                        )
                        if not released:
                            lease_lost.set()
                            raise AutoTriageLeaseLost("Auto-triage ownership expired.")
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    for tag in (
                        "studio-triage-paused-knowledge",
                        "studio-triage-paused-consent",
                        "studio-triage-failed",
                        "studio-triage-retry-pending",
                    ):
                        _tag_local_case(case.id, tag, False)
                    _save_monitor_checkpoint()
                    continue
                case = case.model_copy(
                    update={
                        "title": details["summary"],
                        "body": details["description"],
                        "status": str(details.get("status") or case.status),
                        "priority": str(details.get("priority") or case.priority),
                        "category": str(details.get("category") or case.category),
                        "requester": str(details.get("requester") or case.requester),
                    }
                )
                _save_case(case)
                CASES[case.id] = case
                result: WorkflowResult | None = None
                execution_claim: tuple[str, str] | None = None
                execution_run_id: str | None = None
                execution_attempt = 1
                execution_model_calls = 0
                execution_binding_fingerprint: str | None = None
                stage_callback = None
                if triage_claimed and store is not None:
                    auto_key_material = "\0".join(
                        (
                            store.workspace_id,
                            case.id,
                            auto_execution_plan.workflow_id,
                            str(auto_execution_plan.version),
                            auto_execution_plan.content_hash,
                        )
                    )
                    auto_idempotency_key = "auto-" + hashlib.sha256(
                        auto_key_material.encode("utf-8")
                    ).hexdigest()[:48]
                    request_fingerprint = hashlib.sha256(
                        json.dumps(
                            {
                                "candidate_count": 2,
                                "include_model_council": False,
                                "execution_mode": "live",
                                "council_profiles": {},
                                "bindings_fingerprint": auto_execution_plan.bindings_fingerprint,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                    execution_owner = uuid4().hex
                    execution = store.claim_published_run(
                        idempotency_key=auto_idempotency_key,
                        proposed_run_id=f"RUN-{uuid4().hex[:8].upper()}",
                        case_id=case.id,
                        workflow_id=auto_execution_plan.workflow_id,
                        workflow_version=auto_execution_plan.version,
                        workflow_content_hash=auto_execution_plan.content_hash,
                        request_fingerprint=request_fingerprint,
                        lease_owner=execution_owner,
                        now=datetime.now(UTC),
                        lease_seconds=3600,
                    )
                    if execution["state"] == "completed":
                        result = store.load_run(str(execution["run_id"]))
                        if result is None:
                            raise RuntimeError("Completed automatic workflow run is missing from durable storage.")
                        if not store.release_auto_triage(
                            case_id=case.id,
                            lease_owner=triage_owner,
                            now=datetime.now(UTC),
                            completed=True,
                        ):
                            lease_lost.set()
                            raise AutoTriageLeaseLost("Auto-triage ownership expired.")
                        triage_claimed = False
                    elif execution["state"] in {"in_progress", "case_in_progress"}:
                        store.release_auto_triage(
                            case_id=case.id,
                            lease_owner=triage_owner,
                            now=datetime.now(UTC),
                            completed=False,
                        )
                        triage_claimed = False
                        JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = max(0, attempts - 1)
                        _tag_local_case(case.id, "studio-triage-retry-pending", True)
                        _save_monitor_checkpoint()
                        continue
                    else:
                        execution_claim = (auto_idempotency_key, execution_owner)
                        execution_run_id = str(execution["run_id"])
                        execution_attempt = int(execution["attempt"])
                        execution_model_calls = int(execution["model_calls_reserved"])
                        execution_binding_fingerprint = request_fingerprint

                        def stage_callback(
                            stage: StageRecord,
                            ordinal: int,
                            private_checkpoint: dict[str, object] | None,
                            *,
                            _store: WorkflowStateStore = store,
                            _idempotency_key: str = auto_idempotency_key,
                            _lease_owner: str = execution_owner,
                            _run_id: str = execution_run_id,
                            _attempt: int = execution_attempt,
                        ) -> None:
                            _record_published_execution_stage(
                                _store,
                                _idempotency_key,
                                _lease_owner,
                                _run_id,
                                _attempt,
                                stage,
                                ordinal,
                                private_checkpoint,
                            )
                if result is None:
                    try:
                        result = await _start_workflow_locked(
                            RunRequest(case_id=case.id),
                            execution_plan=auto_execution_plan,
                            published_snapshot=auto_published,
                            execution_claim=execution_claim,
                            execution_run_id=execution_run_id,
                            execution_attempt=execution_attempt,
                            execution_model_calls=execution_model_calls,
                            execution_binding_fingerprint=execution_binding_fingerprint,
                            stage_callback=stage_callback,
                            auto_triage_claim=(case.id, triage_owner)
                            if triage_claimed and store is not None
                            else None,
                        )
                    except Exception:
                        if execution_claim is not None and store is not None:
                            store.fail_published_run_claim(
                                execution_claim[0], execution_claim[1], datetime.now(UTC)
                            )
                        raise
                if triage_claimed:
                    # _start_workflow_locked commits the run and lease atomically.
                    triage_claimed = False
                _cache_run(result)
            except asyncio.CancelledError:
                if not lease_lost.is_set():
                    raise
                JIRA_MONITOR_STATE["last_error"] = (
                    "Auto-triage stopped because this worker lost the ticket claim."
                )
                JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = attempts
                _tag_local_case(case.id, "studio-triage-retry-pending", True)
                _save_monitor_checkpoint()
                continue
            except AutoTriageLeaseLost:
                JIRA_MONITOR_STATE["last_error"] = (
                    "Auto-triage stopped because this worker lost the ticket claim."
                )
                JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = attempts
                _tag_local_case(case.id, "studio-triage-retry-pending", True)
                _save_monitor_checkpoint()
                continue
            except ContentPurgeRestoreBlocked:
                CASES.pop(case.id, None)
                JIRA_SEEN_KEYS.discard(case.id)
                JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                JIRA_LOCAL_TAGS.pop(case.id, None)
                _save_monitor_checkpoint()
                continue
            except HTTPException as exc:
                is_quota_pause = exc.status_code == 429 and "limit" in str(exc.detail).lower()
                if triage_claimed and store is not None:
                    store.release_auto_triage(
                        case_id=case.id,
                        lease_owner=triage_owner,
                        now=datetime.now(UTC),
                        completed=False,
                        max_attempts=3,
                        defer_for_quota=is_quota_pause,
                    )
                JIRA_MONITOR_STATE["last_error"] = (
                    "Auto-triage paused: workspace model-call limit reached."
                    if is_quota_pause
                    else f"Auto-triage attempt {attempts}/3 failed (HTTP {exc.status_code})."
                )
                if attempts >= 3 and not is_quota_pause:
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    _tag_local_case(case.id, "studio-triage-retry-pending", False)
                    _tag_local_case(case.id, "studio-triage-failed", True)
                else:
                    JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = max(0, attempts - 1) if is_quota_pause else attempts
                    _tag_local_case(case.id, "studio-triage-retry-pending", True)
                    _tag_local_case(case.id, "studio-triage-failed", False)
                _save_monitor_checkpoint()
                if is_quota_pause:
                    break
                continue
            except WorkspaceModelCallQuotaExceeded:
                if triage_claimed and store is not None:
                    store.release_auto_triage(
                        case_id=case.id,
                        lease_owner=triage_owner,
                        now=datetime.now(UTC),
                        completed=False,
                        defer_for_quota=True,
                    )
                JIRA_MONITOR_STATE["last_error"] = (
                    "Auto-triage paused: workspace daily model-call limit reached; it resets at 00:00 UTC."
                )
                JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = max(0, attempts - 1)
                _tag_local_case(case.id, "studio-triage-retry-pending", True)
                _save_monitor_checkpoint()
                break
            except (
                ITSMConfigurationError,
                ITSMRequestError,
                ProviderError,
                RuntimeError,
            ) as exc:
                if triage_claimed and store is not None:
                    store.release_auto_triage(
                        case_id=case.id,
                        lease_owner=triage_owner,
                        now=datetime.now(UTC),
                        completed=False,
                        max_attempts=3,
                    )
                JIRA_MONITOR_STATE["last_error"] = (
                    f"Auto-triage attempt {attempts}/3 failed ({type(exc).__name__})."
                )
                if attempts >= 3:
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    _tag_local_case(case.id, "studio-triage-retry-pending", False)
                    _tag_local_case(case.id, "studio-triage-failed", True)
                else:
                    JIRA_PENDING_TRIAGE_ATTEMPTS[case.id] = attempts
                    _tag_local_case(case.id, "studio-triage-failed", False)
                    _tag_local_case(case.id, "studio-triage-retry-pending", True)
                _save_monitor_checkpoint()
                continue
            finally:
                if renewal_task is not None:
                    renewal_task.cancel()
                    await asyncio.gather(renewal_task, return_exceptions=True)
            JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
            for tag in (
                "studio-triage-paused-knowledge",
                "studio-triage-paused-consent",
                "studio-triage-failed",
                "studio-triage-retry-pending",
            ):
                _tag_local_case(case.id, tag, False)
            _save_monitor_checkpoint()
            JIRA_MONITOR_STATE["auto_triaged_count"] = (
                int(JIRA_MONITOR_STATE["auto_triaged_count"]) + 1
            )
    JIRA_MONITOR_STATE["retry_pending_count"] = len(
        JIRA_PENDING_TRIAGE_ATTEMPTS
    )
    _save_monitor_checkpoint()


async def _jira_monitor_loop() -> None:
    while True:
        try:
            _refresh_setup_environment_from_file()
        except (OSError, UnicodeError, ValueError) as exc:
            JIRA_MONITOR_STATE["last_error"] = (
                f"Jira monitor settings refresh failed ({type(exc).__name__})."
            )
            _save_monitor_status()
            await asyncio.sleep(15)
            continue
        store = STATE_STORE
        interval_seconds = _monitor_interval_seconds()
        if store is None:
            try:
                await _poll_jira_once()
            except Exception as exc:  # noqa: BLE001 - keep the monitor alive per cycle
                JIRA_MONITOR_STATE.update(
                    enabled=JiraConfig.from_env().configured,
                    last_error=f"Jira monitor cycle failed ({type(exc).__name__}).",
                )
                _save_monitor_status()
            await asyncio.sleep(interval_seconds)
            continue

        lease_owner = uuid4().hex
        try:
            claim = store.claim_jira_monitor_cycle(
                lease_owner=lease_owner,
                now=datetime.now(UTC),
                interval_seconds=interval_seconds,
                lease_seconds=120,
            )
        except Exception as exc:  # noqa: BLE001 - keep the monitor alive per cycle
            JIRA_MONITOR_STATE.update(
                enabled=JiraConfig.from_env().configured,
                last_error=f"Jira monitor lease failed ({type(exc).__name__}).",
            )
            _save_monitor_status()
            await asyncio.sleep(min(5, interval_seconds))
            continue

        if claim["state"] != "acquired":
            await asyncio.sleep(min(5, interval_seconds))
            continue

        try:
            _refresh_jira_monitor_snapshot(store)
        except Exception as exc:  # noqa: BLE001 - never poll from a stale monitor snapshot
            JIRA_MONITOR_STATE.update(
                enabled=JiraConfig.from_env().configured,
                last_error=f"Jira monitor snapshot refresh failed ({type(exc).__name__}).",
            )
            try:
                store.finish_jira_monitor_cycle(
                    lease_owner=lease_owner,
                    now=datetime.now(UTC),
                    interval_seconds=interval_seconds,
                )
            except Exception as release_exc:  # noqa: BLE001 - lease expiry remains the recovery path
                JIRA_MONITOR_STATE["last_error"] = (
                    "Jira monitor lease release failed "
                    f"({type(release_exc).__name__})."
                )
            _save_monitor_status()
            await asyncio.sleep(min(5, interval_seconds))
            continue

        poll_task = asyncio.create_task(_poll_jira_once())
        try:
            while not poll_task.done():
                done, _ = await asyncio.wait({poll_task}, timeout=30)
                if done:
                    break
                if not store.renew_jira_monitor_cycle(
                    lease_owner=lease_owner,
                    now=datetime.now(UTC),
                    lease_seconds=120,
                ):
                    poll_task.cancel()
                    await asyncio.gather(poll_task, return_exceptions=True)
                    raise RuntimeError("Jira monitor lease expired before renewal.")
            await poll_task
        except asyncio.CancelledError:
            poll_task.cancel()
            await asyncio.gather(poll_task, return_exceptions=True)
            raise
        except Exception as exc:  # noqa: BLE001 - keep the monitor alive per cycle
            JIRA_MONITOR_STATE.update(
                enabled=JiraConfig.from_env().configured,
                last_error=f"Jira monitor cycle failed ({type(exc).__name__}).",
            )
            _save_monitor_status()
        finally:
            try:
                store.finish_jira_monitor_cycle(
                    lease_owner=lease_owner,
                    now=datetime.now(UTC),
                    interval_seconds=interval_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - lease expiry recovers a failed store write
                JIRA_MONITOR_STATE.update(
                    enabled=JiraConfig.from_env().configured,
                    last_error=f"Jira monitor lease release failed ({type(exc).__name__}).",
                )
                _save_monitor_status()


async def _private_checkpoint_purge_loop() -> None:
    while True:
        await asyncio.sleep(60 * 60)
        store = STATE_STORE
        if store is None:
            continue
        try:
            deleted = await asyncio.to_thread(
                store.delete_expired_private_run_checkpoints, datetime.now(UTC)
            )
            if deleted:
                _LOGGER.info("Purged %s expired private run checkpoints.", deleted)
        except Exception:
            _LOGGER.exception("Private run checkpoint expiry cleanup failed.")


async def _content_retention_purge_loop() -> None:
    lease_owner = uuid4().hex
    interval_seconds = 3600
    while True:
        await asyncio.sleep(interval_seconds)
        store = STATE_STORE
        if store is None:
            continue
        try:
            policy = await asyncio.to_thread(store.load_content_retention_policy)
            if (
                policy.get("enabled") is not True
                or policy.get("enforcement") != "enforce"
                or not isinstance(policy.get("retention_days"), int)
            ):
                continue
            claim = await asyncio.to_thread(
                store.claim_periodic_task,
                task_id="content-retention-purge",
                lease_owner=lease_owner,
                now=datetime.now(UTC),
                interval_seconds=interval_seconds,
                lease_seconds=120,
            )
            if claim.get("state") != "acquired":
                continue
            try:
                result = await asyncio.to_thread(
                    store.purge_expired_content,
                    now=datetime.now(UTC),
                )
                purged_case_ids = tuple(result.get("purged_case_ids", ()))
                purged_run_ids = tuple(result.get("purged_run_ids", ()))
                if purged_case_ids or purged_run_ids:
                    _evict_purged_process_caches(purged_case_ids, purged_run_ids)
                if result.get("deleted_cases") or result.get("deleted_runs"):
                    _LOGGER.info(
                        "Content retention purge removed %s case(s) and %s run(s).",
                        result.get("deleted_cases", 0),
                        result.get("deleted_runs", 0),
                    )
            finally:
                await asyncio.to_thread(
                    store.finish_periodic_task,
                    task_id="content-retention-purge",
                    lease_owner=lease_owner,
                    now=datetime.now(UTC),
                    interval_seconds=interval_seconds,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Scheduled content retention purge failed.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global STATE_STORE
    _validate_private_local_mode()
    RunnerAuthConfig.from_env()
    monitor: asyncio.Task[None] | None = None
    runner_heartbeat: asyncio.Task[None] | None = None
    runner_audit_dispatch: asyncio.Task[None] | None = None
    runner_review_relay: asyncio.Task[None] | None = None
    private_checkpoint_purge: asyncio.Task[None] | None = None
    content_retention_purge: asyncio.Task[None] | None = None
    try:
        STATE_STORE = configured_store()
        runner_identity = RunnerIdentity.from_env()
        if runner_identity is not None:
            STATE_STORE.bind_runner_identity(
                runner_identity.workspace_id, runner_identity.runner_id
            )
            configured_workflow_registry().bind_runner_identity(
                runner_identity.workspace_id, runner_identity.runner_id
            )
        _refresh_jira_monitor_snapshot(STATE_STORE)
        try:
            persisted_heartbeat_status = STATE_STORE.load_runner_status("heartbeat")
            if persisted_heartbeat_status:
                RUNNER_HEARTBEAT_STATE.update(
                    _validated_runner_heartbeat_status(persisted_heartbeat_status)
                )
        except Exception as exc:  # noqa: BLE001 - startup can recover on the next heartbeat cycle.
            _LOGGER.warning("Unable to load durable runner heartbeat status (%s)", type(exc).__name__)
        try:
            deleted = await asyncio.to_thread(
                STATE_STORE.delete_expired_private_run_checkpoints,
                datetime.now(UTC),
            )
            if deleted:
                _LOGGER.info("Purged %s expired private run checkpoints at startup.", deleted)
        except Exception:
            _LOGGER.exception("Startup private run checkpoint cleanup failed.")
        monitor = asyncio.create_task(_jira_monitor_loop())
        heartbeat_lease_owner = uuid4().hex

        async def claim_runner_heartbeat(interval_seconds: int) -> bool:
            store = STATE_STORE
            if store is None:
                raise RuntimeError("Runner storage is unavailable for heartbeat coordination.")
            claim = await asyncio.to_thread(
                store.claim_periodic_task,
                task_id="runner-heartbeat",
                lease_owner=heartbeat_lease_owner,
                now=datetime.now(UTC),
                interval_seconds=interval_seconds,
                lease_seconds=15,
            )
            return claim.get("state") == "acquired"

        async def finish_runner_heartbeat(interval_seconds: int) -> None:
            store = STATE_STORE
            if store is not None:
                await asyncio.to_thread(
                    store.finish_periodic_task,
                    task_id="runner-heartbeat",
                    lease_owner=heartbeat_lease_owner,
                    now=datetime.now(UTC),
                    interval_seconds=interval_seconds,
                )

        def persist_pending_runner_credential(token: str) -> None:
            if "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN" in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP:
                raise RuntimeError("Runner credential is managed by deployment configuration.")
            _persist_local_setup(
                {},
                "",
                False,
                runner_heartbeat_pending_token=token,
            )

        def promote_pending_runner_credential(token: str) -> None:
            if "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN" in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP:
                raise RuntimeError("Runner credential is managed by deployment configuration.")
            _persist_local_setup(
                {},
                "",
                False,
                runner_heartbeat_token=token,
                remove_runner_heartbeat_pending_token=True,
            )

        def discard_pending_runner_credential() -> None:
            if "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN" in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP:
                raise RuntimeError("Runner credential is managed by deployment configuration.")
            _persist_local_setup(
                {},
                "",
                False,
                remove_runner_heartbeat_pending_token=True,
            )

        runner_heartbeat = asyncio.create_task(
            heartbeat_loop(
                RUNNER_HEARTBEAT_STATE,
                refresh_configuration=_refresh_setup_environment_from_file,
                claim_periodic_task=claim_runner_heartbeat,
                finish_periodic_task=finish_runner_heartbeat,
                persist_pending_credential=persist_pending_runner_credential,
                promote_pending_credential=promote_pending_runner_credential,
                discard_pending_credential=discard_pending_runner_credential,
                persist_status=_persist_runner_heartbeat_status,
            )
        )
        runner_audit_dispatch = asyncio.create_task(
            dispatch_loop(
                lambda: STATE_STORE,
                RUNNER_AUDIT_DISPATCH_STATE,
                refresh_configuration=_refresh_setup_environment_from_file,
            )
        )
        runner_review_relay = asyncio.create_task(
            relay_loop(
                envelope_builder=_generate_review_envelope_for_actor,
                store_getter=lambda: STATE_STORE,
                refresh_configuration=_refresh_setup_environment_from_file,
            )
        )
        private_checkpoint_purge = asyncio.create_task(
            _private_checkpoint_purge_loop()
        )
        content_retention_purge = asyncio.create_task(
            _content_retention_purge_loop()
        )
        yield
    finally:
        for task in (
            monitor,
            runner_heartbeat,
            runner_audit_dispatch,
            runner_review_relay,
            private_checkpoint_purge,
            content_retention_purge,
        ):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        STATE_STORE = None


app = FastAPI(title="Support Workflow Studio", version="0.1.0", lifespan=lifespan)
app.include_router(workflow_definitions_router)
_runner_browser_origins = [
    origin.strip()
    for origin in os.getenv("SUPPORT_RUNNER_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        *_runner_browser_origins,
    ],
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)


@app.exception_handler(RequestValidationError)
async def safe_validation_error(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    """Describe invalid fields without echoing submitted values such as tokens."""
    messages: list[str] = []
    reasons = {
        "missing": "is required",
        "string_too_long": "is too long",
        "string_too_short": "is too short",
        "int_parsing": "must be an integer",
        "greater_than_equal": "is below its minimum",
        "less_than_equal": "is above its maximum",
    }
    for error in exc.errors():
        location = [str(part) for part in error.get("loc", ()) if part != "body"]
        field = ".".join(location) or "request"
        reason = reasons.get(str(error.get("type", "")), "is invalid")
        messages.append(f"{field} {reason}")
    detail = "; ".join(messages) or "Request validation failed."
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(SecretSourceError)
async def safe_secret_source_error(_: Request, __: SecretSourceError) -> JSONResponse:
    """Never echo secret values, file paths, or underlying OS errors."""
    return JSONResponse(
        status_code=503,
        content={"detail": "A configured credential source is unavailable or invalid."},
    )


@app.middleware("http")
async def require_local_client(request: Request, call_next) -> Response:
    """Keep loopback-only defaults; require workspace sessions for remote mode."""
    try:
        _refresh_setup_environment_from_file()
    except (OSError, UnicodeError, ValueError) as exc:
        _LOGGER.warning("Runner setup refresh failed (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={"detail": "Runner settings could not be refreshed. Retry after storage is available."},
        )
    host = request.client.host if request.client else ""
    allowed_hostnames = {"localhost", "127.0.0.1", "::1"}
    try:
        auth_config = RunnerAuthConfig.from_env()
    except RunnerAuthConfigurationError:
        return JSONResponse(
            status_code=503,
            content={"detail": "Runner session verification is unavailable."},
        )
    if auth_config is not None:
        hostname = (request.url.hostname or "").casefold()
        if hostname not in allowed_hostnames | auth_config.allowed_hosts:
            return JSONResponse(
                status_code=403,
                content={"detail": "The request hostname is not configured for this runner."},
            )
        origin = request.headers.get("origin")
        if origin:
            parsed_origin = urlsplit(origin)
            normalized_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}".casefold()
            same_origin = normalized_origin == (
                f"{request.url.scheme}://{request.url.netloc}"
            ).casefold()
            valid_origin = (
                bool(parsed_origin.hostname)
                and parsed_origin.scheme in {"http", "https"}
                and not parsed_origin.username
                and not parsed_origin.password
                and parsed_origin.path in {"", "/"}
                and not parsed_origin.query
                and not parsed_origin.fragment
            )
            if not valid_origin or (
                not same_origin and normalized_origin not in auth_config.allowed_origins
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "The browser origin is not configured for this runner."},
                )
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        remote_client = host != "testclient" and (
            address is None or not address.is_loopback
        )
        if (
            remote_client
            and request.url.scheme != "https"
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": "Remote runner requests require HTTPS."},
            )
        if request.method == "GET" and request.url.path == "/api/auth/config":
            return await call_next(request)
        if (
            request.url.path in {
                "/api/auth/session",
                "/api/auth/runner-handoff/redeem",
                "/api/auth/logout",
            }
        ):
            return await call_next(request)
        if request.method == "OPTIONS":
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            authorization = request.headers.get("authorization")
            cookie_token = request.cookies.get(RUNNER_SESSION_COOKIE)
            if (
                not authorization
                and cookie_token
                and request.method not in {"GET", "HEAD", "OPTIONS"}
                and not origin
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "A same-origin request is required for cookie-authenticated changes."},
                )
            session_authorization = authorization or (
                f"Bearer {cookie_token}" if cookie_token else None
            )
            try:
                claims = authenticate_bearer(
                    session_authorization, config=auth_config
                )
            except SessionTokenInvalid:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "A valid workspace runner session is required."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            except (RunnerAuthConfigurationError, RuntimeError):
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Runner session verification is unavailable."},
                )
            allowed_roles = required_roles(request.method, request.url.path)
            if allowed_roles is None or claims["role"] not in allowed_roles:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "The workspace role cannot perform this action."},
                )
            action = required_action(request.method, request.url.path)
            current_role = claims["role"]
            if action is not None:
                try:
                    current_role = await _recheck_current_workspace_authorization(
                        auth_config,
                        session_authorization.partition(" ")[2].strip()
                        if session_authorization
                        else None,
                        action,
                    )
                except HTTPException as exc:
                    return JSONResponse(
                        status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=exc.headers,
                    )
                if current_role not in allowed_roles:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Current workspace role cannot perform this action."},
                    )
            request.state.support_actor = {
                "workspace_id": auth_config.identity.workspace_id,
                "runner_id": auth_config.identity.runner_id,
                "actor_id": auth_config.actor_id(claims["sub"]),
                "role": current_role,
            }
        return await call_next(request)

    if host == "testclient":
        return await call_next(request)
    if request.url.hostname not in allowed_hostnames:
        return JSONResponse(
            status_code=403,
            content={"detail": "This prototype only accepts loopback hostnames."},
        )
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
        parsed_origin = urlsplit(origin)
        normalized_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}".casefold()
        same_origin = normalized_origin == (
            f"{request.url.scheme}://{request.url.netloc}"
        ).casefold()
        vite_dev_origin = normalized_origin in {
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        }
        valid_origin = (
            parsed_origin.scheme == "http"
            and parsed_origin.hostname in allowed_hostnames
            and not parsed_origin.username
            and not parsed_origin.password
            and parsed_origin.path in {"", "/"}
            and not parsed_origin.query
            and not parsed_origin.fragment
        )
        if not valid_origin or not (same_origin or vite_dev_origin):
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-origin local actions are not allowed."},
            )
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    trusted_local_client = None
    configured_trusted_client = os.getenv("SUPPORT_TRUSTED_LOCAL_CLIENT_IP", "").strip()
    if configured_trusted_client:
        try:
            trusted_local_client = ipaddress.ip_address(configured_trusted_client)
        except ValueError:
            trusted_local_client = None
    if address is None or (not address.is_loopback and address != trusted_local_client):
        return JSONResponse(
            status_code=403,
            content={"detail": "This prototype only accepts local connections."},
        )
    return await call_next(request)


@app.middleware("http")
async def secure_browser_response(request: Request, call_next) -> Response:
    """Protect browser responses and prevent support API data from being cached."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self' https:; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; "
        "connect-src 'self' https: http://localhost:* http://127.0.0.1:* http://[::1]:*",
    )
    if request.url.path in {"/", "/index.html"} or request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


CASES: dict[str, CaseRecord] = {case.id: case for case in demo_cases()}
RUNS: dict[str, WorkflowResult] = {}
RUN_CACHE_LIMIT = 128
PUBLISH_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
DECISION_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _cache_run(result: WorkflowResult) -> None:
    """Keep a small recent-run cache; durable storage remains authoritative."""
    RUNS.pop(result.id, None)
    RUNS[result.id] = result
    if STATE_STORE is not None:
        while len(RUNS) > RUN_CACHE_LIMIT:
            RUNS.pop(next(iter(RUNS)))


def _evict_purged_process_caches(
    purged_case_ids: Iterable[str], purged_run_ids: Iterable[str]
) -> None:
    case_id_list = tuple(purged_case_ids)
    run_id_set = set(purged_run_ids)
    case_id_set = set(case_id_list)
    for case_id in case_id_list:
        CASES.pop(case_id, None)
        JIRA_SEEN_KEYS.discard(case_id)
        JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case_id, None)
        JIRA_LOCAL_TAGS.pop(case_id, None)
    for run_id in list(RUNS):
        if run_id in run_id_set or RUNS[run_id].case_id in case_id_set:
            RUNS.pop(run_id, None)
    JIRA_MONITOR_STATE["retry_pending_count"] = len(JIRA_PENDING_TRIAGE_ATTEMPTS)


def _visible_demo_cases(store: WorkflowStateStore) -> list[CaseRecord]:
    fixtures = demo_cases()
    try:
        purged = store.purged_case_ids([case.id for case in fixtures])
    except ContentPurgeRestoreBlocked:
        return []
    return [case for case in fixtures if case.id not in purged]


def _case_snapshot() -> dict[str, CaseRecord]:
    """Load the active workspace's current cases, retaining only bundled demo fixtures."""
    if STATE_STORE is None:
        return dict(CASES)
    cases = {case.id: case for case in _visible_demo_cases(STATE_STORE)}
    cases.update(STATE_STORE.load_cases())
    return cases


def _run_snapshot() -> dict[str, WorkflowResult]:
    """Prefer durable state so reads do not depend on this process's stale cache."""
    if STATE_STORE is None:
        return dict(RUNS)
    return STATE_STORE.load_runs()


def _load_active_case(case_id: str) -> CaseRecord | None:
    """Never fall back to a stale cross-workspace cache while a scoped store is active."""
    if STATE_STORE is not None:
        case = STATE_STORE.load_case(case_id)
        if case is not None:
            return case
        return next(
            (fixture for fixture in _visible_demo_cases(STATE_STORE) if fixture.id == case_id),
            None,
        )
    return CASES.get(case_id)


def _private_browser_request(request: Request | None) -> bool:
    """Whether this response will cross the authenticated remote runner boundary."""
    return isinstance(getattr(getattr(request, "state", None), "support_actor", None), dict)


def _case_for_browser(case: CaseRecord, *, private: bool) -> CaseRecord:
    """Keep ticket-derived fields inside the signed encrypted review packet."""
    if not private:
        return case
    return case.model_copy(update={
        "title": "",
        "requester": "",
        "category": "",
        "body": "",
        "impact": "",
        "tags": [],
        "external_key": None,
    })


def _run_for_browser(run: WorkflowResult, *, private: bool) -> WorkflowResult:
    if not private:
        return run
    return run.model_copy(update={
        "score": 0,
        "category": "",
        "urgency": "",
        "support_level": None,
        "support_route_reason": "",
        "confidence": 0,
        "evidence": [],
        "plan": [],
        "plan_reviews": [],
        "draft": "",
        "verifier_findings": [],
        "reviewer_findings": [],
        "work_lanes": [],
        "council_options": [],
        "stages": [],
        "human_decision": None,
    })


@app.get("/api/auth/config")
async def support_auth_config() -> dict[str, object]:
    try:
        auth_config = RunnerAuthConfig.from_env()
    except RunnerAuthConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Runner authentication is not configured safely."
        ) from exc
    if auth_config is None:
        return {"enabled": False}
    return {
        "enabled": True,
        "workspace_id": auth_config.identity.workspace_id,
        "runner_id": auth_config.identity.runner_id,
        "control_plane_api_url": auth_config.control_plane_api_url,
    }


@app.post("/api/auth/runner-handoff/redeem")
async def redeem_runner_handoff(
    body: RunnerHandoffRedeemRequest,
    server_response: Response,
) -> dict[str, object]:
    """Redeem a control-plane handoff code over the runner's server channel."""
    try:
        auth_config = RunnerAuthConfig.from_env()
    except RunnerAuthConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Runner authentication is not configured safely."
        ) from exc
    if auth_config is None:
        raise HTTPException(status_code=404, detail="Runner authentication is disabled.")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl_verify_context(),
        ) as client:
            upstream_response = await client.post(
                f"{auth_config.control_plane_api_url}/api/v1/runner/session/redeem",
                json={
                    "code": body.handoff_code,
                    "workspace_id": auth_config.identity.workspace_id,
                    "runner_id": auth_config.identity.runner_id,
                },
                headers={"Cache-Control": "no-store"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail="The workspace control plane could not redeem the runner handoff.",
        ) from exc
    if upstream_response.status_code in {400, 401, 403, 404, 409}:
        raise HTTPException(status_code=401, detail="The runner handoff is invalid or expired.")
    if upstream_response.status_code == 429:
        raise HTTPException(
            status_code=429,
            detail="The workspace control plane is temporarily rate limiting session requests.",
            headers={"Retry-After": upstream_response.headers.get("Retry-After", "60")},
        )
    if not upstream_response.is_success:
        raise HTTPException(
            status_code=503,
            detail="The workspace control plane could not redeem the runner handoff.",
        )
    try:
        payload = upstream_response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=503, detail="The workspace control plane returned an invalid session."
        ) from exc
    token = payload.get("access_token") if isinstance(payload, dict) else None
    expires_at = payload.get("expires_at") if isinstance(payload, dict) else None
    now = datetime.now(UTC).timestamp()
    if (
        not isinstance(token, str)
        or not token
        or len(token) > 16_384
        or payload.get("token_type") != "Bearer"
        or payload.get("workspace_id") != auth_config.identity.workspace_id
        or payload.get("runner_id") != auth_config.identity.runner_id
        or not isinstance(expires_at, int)
        or isinstance(expires_at, bool)
        or expires_at <= now + 30
        or expires_at > now + 190
    ):
        raise HTTPException(
            status_code=503, detail="The workspace control plane returned an invalid session."
        )
    try:
        claims = verify_workspace_session(
            token,
            issuer=auth_config.issuer,
            jwks_uri=auth_config.jwks_uri,
            audience=auth_config.identity.runner_id,
            workspace_id=auth_config.identity.workspace_id,
            runner_id=auth_config.identity.runner_id,
        )
    except SessionTokenInvalid as exc:
        raise HTTPException(
            status_code=503, detail="The workspace control plane returned an invalid session."
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503, detail="Workspace session verification is unavailable."
        ) from exc
    server_response.set_cookie(
        key=RUNNER_SESSION_COOKIE,
        value=token,
        max_age=max(1, expires_at - int(now)),
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    server_response.headers["Cache-Control"] = "no-store"
    server_response.headers["Pragma"] = "no-cache"
    return {
        "authenticated": True,
        "expires_at": expires_at,
        "workspace_id": auth_config.identity.workspace_id,
        "runner_id": auth_config.identity.runner_id,
        "email": claims.get("email") if isinstance(claims.get("email"), str) else "",
        "role": claims["role"],
    }


@app.get("/api/auth/session")
async def get_runner_browser_session(request: Request, response: Response) -> dict[str, object]:
    """Expose safe identity metadata for the HttpOnly runner session cookie."""
    try:
        auth_config = RunnerAuthConfig.from_env()
    except RunnerAuthConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Runner authentication is not configured safely."
        ) from exc
    token = request.cookies.get(RUNNER_SESSION_COOKIE)
    if auth_config is None or not token:
        raise HTTPException(status_code=401, detail="A workspace runner session is required.")
    try:
        claims = verify_workspace_session(
            token,
            issuer=auth_config.issuer,
            jwks_uri=auth_config.jwks_uri,
            audience=auth_config.identity.runner_id,
            workspace_id=auth_config.identity.workspace_id,
            runner_id=auth_config.identity.runner_id,
        )
    except SessionTokenInvalid as exc:
        raise HTTPException(status_code=401, detail="The workspace runner session is invalid or expired.") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Runner session verification is unavailable.") from exc
    response.headers["Cache-Control"] = "no-store"
    return {
        "authenticated": True,
        "email": claims.get("email") if isinstance(claims.get("email"), str) else "",
        "role": claims["role"],
        "expires_at": claims["exp"],
        "workspace_id": auth_config.identity.workspace_id,
        "runner_id": auth_config.identity.runner_id,
        "member_id": auth_config.actor_id(str(claims["sub"])),
    }


@app.post("/api/auth/logout", status_code=204)
async def logout_runner_browser_session(request: Request, response: Response) -> Response:
    """Clear a browser runner session after an exact-origin sign-out action."""
    try:
        auth_config = RunnerAuthConfig.from_env()
    except RunnerAuthConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Runner authentication is not configured safely."
        ) from exc
    origin = request.headers.get("origin")
    expected_origin = f"{request.url.scheme}://{request.url.netloc}".casefold()
    if (
        auth_config is None
        or not origin
        or (origin.casefold() != expected_origin and origin.casefold() not in auth_config.allowed_origins)
    ):
        raise HTTPException(status_code=403, detail="A same-origin request is required.")
    response.delete_cookie(
        key=RUNNER_SESSION_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    response.status_code = 204
    response.headers["Cache-Control"] = "no-store"
    return response


def _review_device_actor(request: Request) -> dict[str, str]:
    actor = getattr(request.state, "support_actor", None)
    if not isinstance(actor, dict):
        raise HTTPException(status_code=401, detail="A workspace runner session is required.")
    try:
        identity = RunnerIdentity.from_env()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Runner identity is unavailable.") from exc
    if (
        identity is None
        or actor.get("workspace_id") != identity.workspace_id
        or actor.get("runner_id") != identity.runner_id
        or not isinstance(actor.get("actor_id"), str)
        or not isinstance(actor.get("role"), str)
    ):
        raise HTTPException(status_code=401, detail="A valid workspace runner session is required.")
    if STATE_STORE is None:
        raise HTTPException(status_code=503, detail="Runner review storage is unavailable.")
    return actor


def _review_device_expiry(value: str) -> datetime:
    try:
        expiry = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The review device expiry is invalid.") from exc
    if (
        not value.endswith("Z")
        or expiry.tzinfo is None
        or expiry.utcoffset() is None
        or expiry.microsecond != 0
        or expiry.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") != value
    ):
        raise HTTPException(status_code=422, detail="The review device expiry must be canonical UTC time.")
    return expiry.astimezone(UTC)


def _review_envelope_expiry(value: str) -> datetime:
    try:
        expiry = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The review envelope expiry is invalid.") from exc
    if (
        not value.endswith("Z")
        or expiry.tzinfo is None
        or expiry.utcoffset() is None
        or expiry.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") != value
    ):
        raise HTTPException(status_code=422, detail="The review envelope expiry must be canonical UTC time.")
    return expiry.astimezone(UTC)


def _review_device_statement(
    *, operation: str, actor: dict[str, str], device_id: str, request_id: str,
    expires_at: str, ecdh_public_key: str, signing_public_key: str,
    target_device_id: str = "", target_ecdh_public_key: str = "",
    target_signing_public_key: str = "",
) -> dict[str, object]:
    try:
        ecdh_key = decode_review_device_bytes(ecdh_public_key, 65)
        signing_key = decode_review_device_bytes(signing_public_key, 65)
        validate_review_device_public_key(ecdh_key)
        validate_review_device_public_key(signing_key)
    except ReviewCryptoUnavailable as exc:
        raise HTTPException(status_code=503, detail="Private device verification is unavailable.") from exc
    except ReviewEnvelopeInvalid as exc:
        raise HTTPException(status_code=422, detail="The review device public key is malformed.") from exc
    target_ecdh_fingerprint = ""
    target_signing_fingerprint = ""
    if operation == "approve":
        if not target_device_id or not target_ecdh_public_key or not target_signing_public_key:
            raise HTTPException(status_code=409, detail="The approval target is incomplete.")
        try:
            target_ecdh = decode_review_device_bytes(target_ecdh_public_key, 65)
            target_signing = decode_review_device_bytes(target_signing_public_key, 65)
        except ReviewEnvelopeInvalid as exc:
            raise HTTPException(status_code=409, detail="The approval target keys are invalid.") from exc
        target_ecdh_fingerprint = hashlib.sha256(target_ecdh).hexdigest()
        target_signing_fingerprint = hashlib.sha256(target_signing).hexdigest()
    return {
        "protocol_version": "sws-review-device-v1",
        "operation": operation,
        "workspace_id": actor["workspace_id"],
        "runner_id": actor["runner_id"],
        "member_id": actor["actor_id"],
        "device_id": device_id,
        "request_id": request_id,
        "expires_at": expires_at,
        "ecdh_key_fingerprint": hashlib.sha256(ecdh_key).hexdigest(),
        "signing_key_fingerprint": hashlib.sha256(signing_key).hexdigest(),
        "target_device_id": target_device_id,
        "target_ecdh_key_fingerprint": target_ecdh_fingerprint,
        "target_signing_key_fingerprint": target_signing_fingerprint,
    }


def _verify_review_device_signature(
    *, statement: dict[str, object], public_key: str, signature: str
) -> None:
    try:
        public_key_bytes = decode_review_device_bytes(public_key, 65)
        signature_bytes = decode_review_device_bytes(signature, 64)
        valid = verify_device_statement_signature(
            public_key=public_key_bytes,
            signature=signature_bytes,
            statement=statement,
        )
    except ReviewCryptoUnavailable as exc:
        raise HTTPException(status_code=503, detail="Private device verification is unavailable.") from exc
    except ReviewEnvelopeInvalid as exc:
        raise HTTPException(status_code=422, detail="The review device proof is invalid.") from exc
    if not valid:
        raise HTTPException(status_code=401, detail="The review device proof is invalid or expired.")


@app.get("/api/review/devices")
async def list_review_devices(request: Request, response: Response) -> dict[str, object]:
    actor = _review_device_actor(request)
    response.headers["Cache-Control"] = "no-store"
    member_id = None if actor["role"] in {"Owner", "Admin"} else actor["actor_id"]
    try:
        devices = STATE_STORE.list_review_devices(
            runner_id=actor["runner_id"], member_id=member_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Runner review-device binding is unavailable.") from exc
    return {"devices": devices}


@app.post("/api/review/devices", status_code=202)
async def enroll_review_device(
    body: ReviewDeviceRegistration, request: Request, response: Response
) -> dict[str, object]:
    actor = _review_device_actor(request)
    expiry = _review_device_expiry(body.expires_at)
    if expiry <= datetime.now(UTC):
        raise HTTPException(status_code=422, detail="The review device request has expired.")
    statement = _review_device_statement(
        operation="enroll", actor=actor, device_id=body.device_id,
        request_id=body.request_id, expires_at=body.expires_at,
        ecdh_public_key=body.ecdh_public_key, signing_public_key=body.signing_public_key,
    )
    _verify_review_device_signature(
        statement=statement, public_key=body.signing_public_key, signature=body.signature
    )
    response.headers["Cache-Control"] = "no-store"
    try:
        device = STATE_STORE.enroll_review_device(
            runner_id=actor["runner_id"], member_id=actor["actor_id"],
            device_id=body.device_id, request_id=body.request_id,
            ecdh_public_key=body.ecdh_public_key, signing_public_key=body.signing_public_key,
            created_at=datetime.now(UTC), expires_at=expiry, actor_role=actor["role"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="The review device request conflicts with current runner state.") from exc
    return {"device": device}


@app.post("/api/review/devices/bootstrap", status_code=201)
async def bootstrap_review_device(
    body: ReviewDeviceBootstrap, request: Request, response: Response
) -> dict[str, object]:
    actor = _review_device_actor(request)
    expiry = _review_device_expiry(body.expires_at)
    if expiry <= datetime.now(UTC):
        raise HTTPException(status_code=422, detail="The review device request has expired.")
    statement = _review_device_statement(
        operation="enroll", actor=actor, device_id=body.device_id,
        request_id=body.request_id, expires_at=body.expires_at,
        ecdh_public_key=body.ecdh_public_key, signing_public_key=body.signing_public_key,
    )
    _verify_review_device_signature(
        statement=statement, public_key=body.signing_public_key, signature=body.signature
    )
    response.headers["Cache-Control"] = "no-store"
    try:
        device = STATE_STORE.bootstrap_review_device(
            runner_id=actor["runner_id"], token=body.token,
            member_id=actor["actor_id"], device_id=body.device_id,
            request_id=body.request_id, ecdh_public_key=body.ecdh_public_key,
            signing_public_key=body.signing_public_key,
            created_at=datetime.now(UTC), expires_at=expiry, actor_role=actor["role"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="The review device bootstrap request is invalid or already used.") from exc
    return {"device": device}


@app.post("/api/review/devices/{device_id}/approve")
async def approve_review_device(
    device_id: str, body: ReviewDeviceApproval, request: Request, response: Response
) -> dict[str, object]:
    actor = _review_device_actor(request)
    expiry = _review_device_expiry(body.expires_at)
    if expiry <= datetime.now(UTC):
        raise HTTPException(status_code=422, detail="The review device approval has expired.")
    target = STATE_STORE.get_review_device(runner_id=actor["runner_id"], device_id=device_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Review device request was not found.")
    if target["status"] != "pending" or target["request_id"] != body.request_id:
        raise HTTPException(status_code=409, detail="Review device request is stale or no longer pending.")
    approver = STATE_STORE.get_review_device(
        runner_id=actor["runner_id"], device_id=body.approver_device_id
    )
    if (
        approver is None
        or approver["status"] != "approved"
        or approver["member_id"] != actor["actor_id"]
    ):
        raise HTTPException(status_code=403, detail="A trusted device for this workspace member is required.")
    statement = _review_device_statement(
        operation="approve", actor=actor, device_id=body.approver_device_id,
        request_id=body.request_id, expires_at=body.expires_at,
        ecdh_public_key=str(approver["ecdh_public_key"]),
        signing_public_key=str(approver["signing_public_key"]),
        target_device_id=device_id,
        target_ecdh_public_key=str(target["ecdh_public_key"]),
        target_signing_public_key=str(target["signing_public_key"]),
    )
    _verify_review_device_signature(
        statement=statement, public_key=str(approver["signing_public_key"]),
        signature=body.signature,
    )
    response.headers["Cache-Control"] = "no-store"
    try:
        device = STATE_STORE.approve_review_device(
            runner_id=actor["runner_id"], device_id=device_id,
            request_id=body.request_id, approver_device_id=body.approver_device_id,
            approver_member_id=actor["actor_id"], approver_role=actor["role"], now=datetime.now(UTC),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="The current role cannot approve review devices.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Review device request is stale or no longer pending.") from exc
    return {"device": device}


@app.post("/api/review/devices/{device_id}/revoke")
async def revoke_review_device(
    device_id: str, request: Request, response: Response
) -> dict[str, object]:
    actor = _review_device_actor(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        device = STATE_STORE.revoke_review_device(
            runner_id=actor["runner_id"], device_id=device_id,
            actor_member_id=actor["actor_id"], actor_role=actor["role"], now=datetime.now(UTC),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="The current role cannot revoke this review device.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Review device was not found.") from exc
    return {"device": device}


async def _generate_review_envelope_for_actor(
    actor: dict[str, str],
    *,
    device_id: str,
    run_id: str,
    approval_version: int,
    source_snapshot_hash: str,
    request_id: str,
    expires_at: str,
    signature: str,
) -> dict[str, object]:
    expiry = _review_envelope_expiry(expires_at)
    now = datetime.now(UTC)
    if expiry <= now or (expiry - now).total_seconds() > 120:
        raise HTTPException(
            status_code=422,
            detail="The review envelope expiry is invalid or too distant.",
        )
    if STATE_STORE is None:
        raise HTTPException(status_code=503, detail="Runner review storage is unavailable.")

    device = STATE_STORE.get_review_device(
        runner_id=actor["runner_id"], device_id=device_id
    )
    if (
        device is None
        or device["status"] != "approved"
        or device["member_id"] != actor["actor_id"]
    ):
        raise HTTPException(
            status_code=403,
            detail="An approved review device for this member is required.",
        )
    try:
        binding = ReviewEnvelopeBinding(
            workspace_id=actor["workspace_id"],
            runner_id=actor["runner_id"],
            member_id=actor["actor_id"],
            device_id=device_id,
            run_id=run_id,
            approval_version=approval_version,
            source_snapshot_hash=source_snapshot_hash,
            request_id=request_id,
            expires_at=expiry,
        )
        signature_bytes = decode_review_device_bytes(signature, 64)
        signing_key = decode_review_device_bytes(str(device["signing_public_key"]), 65)
        if not verify_review_request_signature(
            public_key=signing_key, signature=signature_bytes, binding=binding
        ):
            raise HTTPException(
                status_code=401, detail="The private review request proof is invalid."
            )
    except ReviewCryptoUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Private review encryption is unavailable."
        ) from exc
    except ReviewEnvelopeInvalid as exc:
        raise HTTPException(
            status_code=422, detail="The private review request is malformed."
        ) from exc

    # Atomically consume the signed one-use request before ticket freshness
    # checks or encryption. A replay must not trigger another external read.
    try:
        claimed = STATE_STORE.claim_review_envelope_request(
            runner_id=actor["runner_id"],
            member_id=actor["actor_id"],
            device_id=device_id,
            run_id=run_id,
            request_id=request_id,
            approval_version=approval_version,
            source_snapshot_hash=source_snapshot_hash,
            expires_at=expiry,
            now=now,
        )
    except ReviewEnvelopeRateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail="Private review is temporarily rate limited.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail="The review device was revoked or is no longer trusted.",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="The private review request binding is no longer valid.",
        ) from exc
    if not claimed:
        raise HTTPException(
            status_code=409, detail="This private review request has already been used."
        )

    result = STATE_STORE.load_run(run_id)
    if (
        result is None
        or result.status not in {"awaiting_human", "approved", "edited"}
        or not result.draft.strip()
        or result.approval_version != approval_version
        or result.source_snapshot_hash != source_snapshot_hash
    ):
        raise HTTPException(
            status_code=409,
            detail="The review is stale or not eligible for human review.",
        )
    case = _load_active_case(result.case_id)
    if case is None:
        raise HTTPException(
            status_code=404, detail="The ticket for this review is no longer available."
        )
    await _require_current_ticket_snapshot(result, case)

    # Re-read after the external freshness check so concurrent edits invalidate the signed binding.
    latest = STATE_STORE.load_run(run_id)
    latest_case = _load_active_case(result.case_id)
    if (
        latest is None
        or latest_case is None
        or latest.status not in {"awaiting_human", "approved", "edited"}
        or latest.approval_version != approval_version
        or latest.source_snapshot_hash != source_snapshot_hash
        or latest_case.title != case.title
        or latest_case.body != case.body
        or latest_case.status != case.status
    ):
        raise HTTPException(
            status_code=409,
            detail="The ticket or review changed while preparing the private packet.",
        )

    payload = {
        "ticket": {
            "id": latest_case.id,
            "title": latest_case.title,
            "requester": latest_case.requester,
            "channel": latest_case.channel,
            "created_at": latest_case.created_at,
            "priority": latest_case.priority,
            "category": latest_case.category,
            "status": latest_case.status,
            "body": latest_case.body,
            "impact": latest_case.impact,
            "tags": latest_case.tags,
            "source": latest_case.source,
            "external_key": latest_case.external_key,
        },
        "review": latest.model_dump(
            mode="json",
            include={
                "id",
                "status",
                "approval_version",
                "score",
                "support_level",
                "support_route_reason",
                "confidence",
                "evidence",
                "plan",
                "plan_reviews",
                "draft",
                "verifier_findings",
                "reviewer_findings",
                "work_lanes",
                "council_options",
                "human_decision",
            },
        ),
    }
    try:
        return create_review_envelope(
            browser_public_key=decode_review_device_bytes(
                str(device["ecdh_public_key"]), 65
            ),
            binding=binding,
            payload=payload,
        )
    except ReviewCryptoUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Private review encryption is unavailable."
        ) from exc
    except ReviewEnvelopeInvalid as exc:
        raise HTTPException(
            status_code=422, detail="The private review packet is invalid."
        ) from exc


@app.post("/api/review/envelopes")
async def create_review_envelope_for_browser(
    body: ReviewEnvelopeRequest, request: Request, response: Response
) -> dict[str, object]:
    actor = _review_device_actor(request)
    envelope = await _generate_review_envelope_for_actor(
        actor,
        device_id=body.device_id,
        run_id=body.run_id,
        approval_version=body.approval_version,
        source_snapshot_hash=body.source_snapshot_hash,
        request_id=body.request_id,
        expires_at=body.expires_at,
        signature=body.signature,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {"envelope": envelope}


@app.get("/api/health")
async def health() -> dict[str, object]:
    config = ProviderConfig.from_env()
    return {
        "status": "ok",
        "provider_mode": "live" if config.live else "demo",
        "provider": config.provider,
        "model": config.model,
        "credentials_configured": config.live,
        "external_ticket_inference_required": config.requires_external_ticket_consent,
        "private_local_mode": _private_local_mode_enabled(),
        "max_model_calls_per_run": config.max_calls,
        "max_model_calls_per_day": config.max_calls_per_day,
        "workspace_model_usage": _workspace_model_usage_status(config.max_calls_per_day),
    }


@app.get("/health/live")
async def liveness() -> dict[str, str]:
    """Process liveness probe; it deliberately does not depend on connectors."""
    return {"status": "alive"}


@app.get("/health/ready")
async def readiness() -> dict[str, str]:
    """Readiness probe for local execution; never reports provider credentials."""
    store = STATE_STORE
    if store is None:
        raise HTTPException(status_code=503, detail="Local state storage is not ready.")
    try:
        store.check_ready()
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local state storage is not ready.") from exc
    return {"status": "ready", "storage": "available"}


def _secondary_model_profile_status(profile_id: str) -> dict[str, object]:
    prefix = profile_id.upper()
    provider = os.getenv(f"{prefix}_PROVIDER", "").strip().lower()
    model = os.getenv(f"{prefix}_MODEL", "").strip()
    base_url = os.getenv(f"{prefix}_BASE_URL", "").strip().rstrip("/")
    scope = model_destination_scope(provider, base_url) if provider else ""
    key_configured = bool(
        scope
        and read_secret_from_env(f"{prefix}_API_KEY")
        and os.getenv(f"{prefix}_API_KEY_SCOPE", "").strip() == scope
    )
    consent = bool(
        scope
        and key_configured
        and os.getenv(f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE", "false").strip().lower()
        in {"1", "true", "yes"}
        and os.getenv(f"{prefix}_CONSENT_SCOPE", "").strip() == scope
    )
    return {
        "id": profile_id,
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key_configured": key_configured,
        "api_key_managed_by_file": secret_source_kind(f"{prefix}_API_KEY") == "file",
        "external_ticket_disclosure_accepted": consent,
    }


@app.get("/api/setup")
async def get_setup() -> dict[str, object]:
    """Return editable setup state without ever returning the stored API token."""
    configuration_audit_events: list[dict[str, object]] = []
    configuration_audit_available = STATE_STORE is not None
    if STATE_STORE is not None:
        try:
            configuration_audit_events = STATE_STORE.list_configuration_audit_events(20)
        except Exception as exc:  # noqa: BLE001 - setup can still be inspected while audit storage recovers.
            configuration_audit_available = False
            _LOGGER.warning("Unable to load setup audit events (%s)", type(exc).__name__)
    jira = JiraConfig.from_env()
    servicenow = ServiceNowConfig.from_env()
    servicenow_secret_configured = bool(servicenow.client_secret) and (
        os.getenv("SERVICENOW_CLIENT_SECRET_SCOPE", "").strip()
        == servicenow.credential_scope
    )
    model = ProviderConfig.from_env()
    confluence_base_url = os.getenv("CONFLUENCE_BASE_URL", "")
    confluence_email = os.getenv("CONFLUENCE_USER_EMAIL", "")
    confluence_spaces = os.getenv("CONFLUENCE_SPACE_KEYS", "")
    confluence_token = read_secret_from_env("CONFLUENCE_API_TOKEN")
    confluence_token_configured = False
    try:
        confluence_setup = ConfluenceConfig(
            base_url=confluence_base_url,
            email=confluence_email,
            api_token=confluence_token or "configured-placeholder",
            space_keys=tuple(value.strip() for value in confluence_spaces.split(",") if value.strip()),
        )
        confluence_setup.validate()
        confluence_scope = confluence_setup.credential_scope
        confluence_consent_scope = confluence_setup.consent_scope
        confluence_token_configured = bool(confluence_token) and (
            os.getenv("CONFLUENCE_API_TOKEN_SCOPE", "").strip() == confluence_scope
        )
    except ConfluenceConfigurationError:
        confluence_scope = ""
        confluence_consent_scope = ""
    return {
        "jira_base_url": jira.base_url,
        "jira_email": jira.email,
        "jira_service_desk_id": jira.service_desk_id,
        "jira_queue_id": jira.queue_id,
        "jira_token_configured": bool(jira.api_token),
        "jira_token_managed_by_file": secret_source_kind("JSM_API_TOKEN") == "file",
        "servicenow_base_url": servicenow.base_url,
        "servicenow_client_id": servicenow.client_id,
        "servicenow_assignment_group_sys_id": servicenow.assignment_group_sys_id,
        "servicenow_oauth_scope": servicenow.oauth_scope,
        "servicenow_incident_table": servicenow.incident_table,
        "servicenow_client_secret_configured": servicenow_secret_configured,
        "servicenow_client_secret_managed_by_file": secret_source_kind("SERVICENOW_CLIENT_SECRET") == "file",
        "knowledge_dir": os.getenv("KNOWLEDGE_DIR", ""),
        "knowledge_provider": os.getenv("KNOWLEDGE_PROVIDER", "local"),
        "confluence_base_url": confluence_base_url,
        "confluence_email": confluence_email,
        "confluence_space_keys": confluence_spaces,
        "confluence_api_token_configured": confluence_token_configured,
        "confluence_api_token_managed_by_file": secret_source_kind("CONFLUENCE_API_TOKEN") == "file",
        "confluence_ticket_search_allowed": (
            _enabled_env("CONFLUENCE_TICKET_SEARCH_ALLOWED")
            and bool(confluence_consent_scope)
            and os.getenv("CONFLUENCE_SEARCH_CONSENT_SCOPE", "").strip() == confluence_consent_scope
        ),
        "auto_triage_new_tickets": _enabled_env("JSM_AUTO_TRIAGE_NEW_TICKETS"),
        "auto_triage_workflow_id": os.getenv("JSM_AUTO_TRIAGE_WORKFLOW_ID", "").strip(),
        "poll_interval_seconds": _monitor_interval_seconds(),
        "max_auto_triage_per_poll": _auto_triage_limit(),
        "n1_keywords": os.getenv("SUPPORT_N1_KEYWORDS", ""),
        "n3_plus_keywords": os.getenv("SUPPORT_N3_PLUS_KEYWORDS", ""),
        "n3_keywords": os.getenv("SUPPORT_N3_KEYWORDS", ""),
        "model_provider": model.provider,
        "model_name": model.model,
        "model_base_url": model.base_url,
        "ollama_compose_endpoint_enabled": ollama_compose_endpoint_enabled(),
        "max_model_calls_per_run": model.max_calls,
        "max_model_calls_per_day": model.max_calls_per_day,
        "max_model_input_bytes": configured_model_input_limit_bytes(),
        "max_model_output_tokens": configured_output_token_limit(),
        "workspace_model_usage": _workspace_model_usage_status(model.max_calls_per_day),
        "model_api_key_configured": bool(model.api_key),
        "model_api_key_managed_by_file": secret_source_kind("MODEL_API_KEY") == "file",
        "external_model_disclosure_accepted": model.external_ticket_inference_allowed,
        "secondary_model_profiles": [
            _secondary_model_profile_status(profile_id)
            for profile_id in ("council", "judge")
        ],
        "private_local_mode": _private_local_mode_enabled(),
        "control_plane_api_url": os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
        "runner_id": os.getenv("SUPPORT_RUNNER_ID", ""),
        "runner_heartbeat_token_configured": bool(
            read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN")
        ),
        "runner_heartbeat_interval_seconds": _runner_heartbeat_interval_seconds(),
        "private_run_checkpoint_retention_hours": _private_run_checkpoint_retention_hours(),
        "runner_heartbeat": _runner_heartbeat_status(),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
        "runner_audit_outbox": _runner_audit_outbox_counts(),
        "configuration_audit_available": configuration_audit_available,
        "configuration_audit_events": configuration_audit_events,
        "readiness": _setup_readiness(),
    }


@app.post("/api/setup/model/check")
async def check_model_connection(settings: ModelCheckRequest | None = None) -> dict[str, object]:
    """Check a saved or unsaved provider configuration without inference data."""
    current = ProviderConfig.from_env()
    if settings is None:
        config = current
    else:
        if any(
            ord(character) < 32 or ord(character) == 127
            for value in (
                settings.model_provider,
                settings.model_name,
                settings.model_base_url,
                settings.model_api_key,
            )
            for character in value
        ):
            raise HTTPException(status_code=422, detail="Model setup fields contain unsupported control characters.")
        provider = settings.model_provider.strip().lower()
        if provider not in {"demo", "openai-compatible", "anthropic", "ollama-local"}:
            raise HTTPException(status_code=422, detail="Choose demo, OpenAI-compatible, Anthropic, or local Ollama.")
        model = settings.model_name.strip()
        if not model and provider == "demo":
            model = "Synthetic workflow model"
        if not model:
            raise HTTPException(status_code=422, detail="A model name is required for the selected provider.")
        base_url = settings.model_base_url.strip().rstrip("/")
        api_key = settings.model_api_key.strip()
        if api_key and secret_source_kind("MODEL_API_KEY") in {"file", "conflict"}:
            raise HTTPException(
                status_code=409,
                detail="This credential is managed by deployment configuration; update it there and restart the runner.",
            )
        target_scope = model_destination_scope(provider, base_url)
        current_scope = model_destination_scope(current.provider, current.base_url)
        if not api_key and target_scope == current_scope:
            api_key = current.api_key

        if provider == "openai-compatible":
            try:
                parsed = urlsplit(base_url)
                host = (parsed.hostname or "").casefold()
                port = parsed.port
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Model endpoint URL is invalid.") from exc
            try:
                address = ipaddress.ip_address(host) if host else None
            except ValueError:
                address = None
            loopback = (address is not None and address.is_loopback) or host == "localhost"
            if (
                not parsed.netloc
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
                or (parsed.scheme == "https" and port not in (None, 443))
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Model endpoint must use HTTPS, or HTTP on a local loopback host, without credentials, query, or fragment.",
                )
        elif provider == "ollama-local" and not is_ollama_local_endpoint(
            base_url,
            allow_compose_service=ollama_compose_endpoint_enabled(),
        ):
            raise HTTPException(
                status_code=422,
                detail="Local Ollama must use HTTP on loopback or the enabled private Compose service at ollama:11434, without a path or credentials.",
            )

        config = ProviderConfig(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=current.timeout,
            max_calls=current.max_calls,
            max_calls_per_day=current.max_calls_per_day,
        )
    if _private_local_mode_enabled() and config.provider not in {"demo", "ollama-local"}:
        raise HTTPException(
            status_code=403,
            detail="External model connections are disabled while PRIVATE_LOCAL_MODE is active.",
        )
    result = await check_provider_connection(config)
    fingerprint = _model_validation_fingerprint(config)
    current_fingerprint = _model_validation_fingerprint(current)
    if result.get("status") == "ready":
        if fingerprint == current_fingerprint:
            _save_setup_validation("model", fingerprint)
            if _load_model_draft_validation() and _load_model_draft_validation().get("fingerprint") == fingerprint:
                _clear_model_draft_validation()
        else:
            _save_model_draft_validation(fingerprint)
    else:
        saved_proof = _load_setup_validation("model")
        if saved_proof and saved_proof.get("fingerprint") == fingerprint:
            _clear_setup_validation("model")
        draft_proof = _load_model_draft_validation()
        if draft_proof and draft_proof.get("fingerprint") == fingerprint:
            _clear_model_draft_validation()
    return result


@app.post("/api/setup/model-profile/check")
async def check_secondary_model_profile(
    settings: SecondaryModelProfileCheckRequest,
) -> dict[str, object]:
    """Check a saved or unsaved review-model profile without sending ticket data."""
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="External review-model connections are disabled while PRIVATE_LOCAL_MODE is active.",
        )
    if any(
        ord(character) < 32 or ord(character) == 127
        for value in (settings.provider, settings.model, settings.base_url, settings.api_key)
        for character in value
    ):
        raise HTTPException(status_code=422, detail="Model profile fields contain unsupported control characters.")

    provider = settings.provider.strip().lower()
    if provider not in {"openai-compatible", "anthropic"}:
        raise HTTPException(status_code=422, detail="Review profiles require an OpenAI-compatible or Anthropic provider.")
    model = settings.model.strip()
    if not model:
        raise HTTPException(status_code=422, detail="A model name is required for the selected review profile.")
    base_url = settings.base_url.strip().rstrip("/")
    if provider == "anthropic" and base_url:
        raise HTTPException(status_code=422, detail="Anthropic uses its fixed API destination; do not enter a custom endpoint.")
    if provider == "openai-compatible":
        parsed = urlsplit(base_url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Secondary model endpoint URL is invalid.") from exc
        if (
            not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.scheme != "https" or port not in (None, 443)
        ):
            raise HTTPException(
                status_code=422,
                detail="Secondary model endpoints must use HTTPS without embedded credentials, query, or fragment.",
            )

    prefix = settings.id.upper()
    source_name = f"{prefix}_API_KEY"
    submitted_key = settings.api_key.strip()
    if submitted_key and secret_source_kind(source_name) in {"file", "conflict"}:
        raise HTTPException(status_code=409, detail="This review-model key is managed by deployment configuration.")
    scope = model_destination_scope(provider, base_url)
    saved_key_scope = os.getenv(f"{prefix}_API_KEY_SCOPE", "").strip()
    api_key = submitted_key or (
        read_secret_from_env(source_name) if saved_key_scope == scope else ""
    )
    if not api_key:
        raise HTTPException(status_code=422, detail="Enter a model API key for this review profile and destination.")

    current = ProviderConfig.from_env()
    config = ProviderConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        timeout=current.timeout,
        max_calls=1,
        max_calls_per_day=current.max_calls_per_day,
        external_ticket_consent=False,
    )
    return await check_provider_connection(config)


@app.post("/api/setup/runner-audit/resume")
async def resume_runner_audit_delivery() -> dict[str, object]:
    """Resume preserved audit events after an Owner/Admin repairs runner credentials."""
    try:
        store = STATE_STORE or configured_store()
        resumed = store.resume_authorization_blocked_run_event_outbox(datetime.now(UTC))
        outbox_counts = store.run_event_outbox_counts()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Audit event storage is unavailable; no events were resumed.",
        ) from exc
    RUNNER_AUDIT_DISPATCH_STATE.update(
        status="resuming" if resumed else RUNNER_AUDIT_DISPATCH_STATE.get("status", "idle"),
        last_error=None if resumed else RUNNER_AUDIT_DISPATCH_STATE.get("last_error"),
    )
    return {
        "resumed": resumed,
        "runner_audit_outbox": {**outbox_counts, "available": True},
    }


def _auto_intake_workflow(
    workflow_id_override: str | None = None,
) -> tuple[PublishedWorkflow, ExecutionPlan] | None:
    workflow_id = (
        workflow_id_override
        if workflow_id_override is not None
        else os.getenv("JSM_AUTO_TRIAGE_WORKFLOW_ID", "")
    ).strip()
    if not workflow_id:
        return None
    registry = configured_workflow_registry()
    item = next(
        (entry for entry in registry.list_workflows() if str(entry.get("id") or "") == workflow_id),
        None,
    )
    version = item.get("published_version") if item else None
    if not isinstance(version, int):
        return None
    published = registry.get_published(workflow_id, version)
    if published is None:
        return None
    plan = compile_published_workflow(
        published,
        expected_version=version,
        expected_content_hash=published.content_hash,
        provider=ProviderConfig.from_env(),
    )
    has_test = (
        STATE_STORE.has_ready_synthetic_workflow_run(
            workflow_id, version, published.content_hash
        )
        if STATE_STORE is not None
        else any(
            run.execution_mode == "synthetic_test"
            and run.workflow_id == workflow_id
            and run.workflow_version == version
            and run.workflow_content_hash == published.content_hash
            and run.status == "awaiting_human"
            for run in _run_snapshot().values()
        )
    )
    return (published, plan) if has_test else None


def _setup_readiness(auto_workflow_id_override: str | None = None) -> dict[str, object]:
    """Build authoritative readiness from saved settings and current checks."""
    checks: list[dict[str, object]] = []

    jira = JiraConfig.from_env()
    jira_check = _load_setup_validation("jira")
    jira_ready = bool(jira.configured and _validation_proof_matches(jira_check, _jira_validation_fingerprint(jira)))
    checks.append({
        "id": "jira_queue",
        "label_key": "Jira queue connection",
        "ready": jira_ready,
        "detail_key": "Jira queue was verified recently for the saved site, desk, and queue." if jira_ready else "Save Setup to verify the selected Jira service desk queue.",
    })

    knowledge = knowledge_status()
    knowledge_provider = os.getenv("KNOWLEDGE_PROVIDER", "local").strip().lower()
    if knowledge_provider == "local":
        knowledge_ready = bool(
            knowledge.get("mode") == "local"
            and knowledge.get("configured") is True
            and knowledge.get("available") is True
        )
    elif knowledge_provider == "confluence":
        try:
            config = _confluence_setup_config(
                os.getenv("CONFLUENCE_BASE_URL", ""),
                os.getenv("CONFLUENCE_USER_EMAIL", ""),
                read_secret_from_env("CONFLUENCE_API_TOKEN"),
                os.getenv("CONFLUENCE_SPACE_KEYS", ""),
            )
            confluence_check = _load_setup_validation("confluence")
            knowledge_ready = bool(
                knowledge.get("available")
                and _enabled_env("CONFLUENCE_TICKET_SEARCH_ALLOWED")
                and os.getenv("CONFLUENCE_SEARCH_CONSENT_SCOPE", "").strip() == config.consent_scope
                and _validation_proof_matches(confluence_check, _confluence_validation_fingerprint(config))
            )
        except (ConfluenceConfigurationError, HTTPException):
            knowledge_ready = False
    else:
        knowledge_ready = False
    checks.append({
        "id": "approved_knowledge",
        "label_key": "Approved knowledge source",
        "ready": knowledge_ready,
        "detail_key": "The selected approved knowledge source is available." if knowledge_ready else "Configure an approved local knowledge folder or verify the selected Confluence site and spaces.",
    })

    provider = ProviderConfig.from_env()
    if provider.provider == "demo":
        model_ready = True
    else:
        model_ready = _model_configuration_is_verified(provider)
    checks.append({
        "id": "model_provider",
        "label_key": "Model provider",
        "ready": model_ready,
        "detail_key": "Demo is ready, or the selected model was checked recently." if model_ready else "Run the model connection check for the current provider, model, and endpoint.",
    })

    workflow_ready = False
    try:
        workflow_ready = _auto_intake_workflow(auto_workflow_id_override) is not None
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        workflow_ready = False
    checks.append({
        "id": "published_workflow_test",
        "label_key": "Published workflow test",
        "ready": workflow_ready,
        "detail_key": "The selected intake workflow is published, supported, and passed a synthetic test for this exact version." if workflow_ready else "Choose a published Jira workflow and run a synthetic test for its current version.",
    })

    can_activate = all(bool(check["ready"]) for check in checks)
    return {
        "checks": checks,
        "can_activate_auto_intake": can_activate,
        "auto_intake_enabled": _enabled_env("JSM_AUTO_TRIAGE_NEW_TICKETS"),
    }


@app.get("/api/setup/readiness")
async def get_setup_readiness() -> dict[str, object]:
    return _setup_readiness()


@app.get("/api/retention/preview")
async def preview_content_retention(
    retention_days: int | None = Query(default=None, ge=1, le=3650),
) -> dict[str, object]:
    """Return aggregate-only preview counts for a proposed content policy."""
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Local state storage is not ready.")
    resolved_days = retention_days
    if resolved_days is None:
        try:
            policy = store.load_content_retention_policy()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="Retention preview is unavailable because runner storage could not be read.",
            ) from exc
        configured_days = policy.get("retention_days")
        if not isinstance(configured_days, int):
            raise HTTPException(
                status_code=422,
                detail="Provide retention_days (1..3650) or configure a retention policy first.",
            )
        resolved_days = configured_days
    try:
        return store.preview_content_retention(resolved_days, datetime.now(UTC))
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Retention preview is unavailable because runner storage could not be read.",
        ) from exc


@app.get("/api/retention/migration-report")
async def get_retention_metadata_report() -> dict[str, object]:
    """Return workspace-scoped timestamp coverage without private payloads."""
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Runner storage is not ready.")
    try:
        return store.retention_metadata_report()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Retention metadata report is unavailable.",
        ) from exc


@app.get("/api/retention/policy")
async def get_content_retention_policy() -> dict[str, object]:
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Runner storage is not ready.")
    try:
        return store.load_content_retention_policy()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Retention policy is unavailable.") from exc


@app.put("/api/retention/policy")
async def save_content_retention_policy(
    body: ContentRetentionPolicyWrite, request: Request
) -> dict[str, object]:
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Runner storage is not ready.")
    actor = _audit_actor_metadata(request).get("actor_id")
    try:
        return store.save_content_retention_policy(
            retention_days=body.retention_days,
            expected_version=body.expected_version,
            updated_at=datetime.now(UTC),
            updated_by=actor if isinstance(actor, str) else None,
            enabled=body.enabled,
            enforcement=body.enforcement,
        )
    except RetentionPolicyVersionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Retention policy could not be saved.") from exc


@app.post("/api/retention/purge")
async def purge_expired_content(
    request: Request,
    body: ContentRetentionPurgeRequest | None = None,
) -> dict[str, object]:
    """Execute or dry-run transactional content retention purge for the active workspace."""
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Runner storage is not ready.")
    actor = _audit_actor_metadata(request).get("actor_id")
    try:
        result = store.purge_expired_content(
            now=datetime.now(UTC),
            expected_policy_version=body.expected_policy_version if body is not None else None,
            actor_id=actor if isinstance(actor, str) else None,
            dry_run=bool(body.dry_run) if body is not None and body.dry_run is not None else False,
        )
    except (RetentionPolicyVersionConflict, ContentPurgeRestoreBlocked) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Content retention purge could not complete.") from exc
    purged_case_ids = tuple(result.pop("purged_case_ids", ()))
    purged_run_ids = tuple(result.pop("purged_run_ids", ()))
    if purged_case_ids or purged_run_ids:
        _evict_purged_process_caches(purged_case_ids, purged_run_ids)
    return result


@app.get("/api/retention/policy/events")
async def get_content_retention_policy_events(
    limit: int = Query(default=50, ge=1, le=100),
) -> list[dict[str, object]]:
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Runner storage is not ready.")
    try:
        return store.load_content_retention_policy_events(limit)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Retention policy history is unavailable.") from exc


def _runner_heartbeat_interval_seconds() -> int:
    try:
        interval = int(os.getenv("SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS", "60"))
    except ValueError:
        return 60
    return interval if 30 <= interval <= 3600 else 60


def _private_run_checkpoint_retention_hours() -> int:
    try:
        retention = int(os.getenv("PRIVATE_RUN_CHECKPOINT_RETENTION_HOURS", "24"))
    except ValueError:
        return 24
    return retention if 1 <= retention <= 24 else 24


def _validated_model_setup(settings: SetupRequest) -> tuple[dict[str, str], str, bool]:
    """Validate local model settings without sending a prompt or probing a provider."""
    current = ProviderConfig.from_env()
    provider = (settings.model_provider or current.provider).strip().lower()
    model_name = (settings.model_name if settings.model_name is not None else current.model).strip()
    base_url = (
        settings.model_base_url
        if settings.model_base_url is not None
        else current.base_url
    ).strip().rstrip("/")
    api_key = settings.model_api_key.strip()
    target_scope = model_destination_scope(provider, base_url)
    current_scope = model_destination_scope(current.provider, current.base_url)
    saved_key = read_secret_from_env("MODEL_API_KEY")
    saved_key_scope = os.getenv("MODEL_API_KEY_SCOPE", "").strip()
    saved_consent_scope = os.getenv("MODEL_CONSENT_SCOPE", "").strip()
    previously_consented_here = (
        current.external_ticket_inference_allowed
        and saved_consent_scope == target_scope
    )
    consent = (
        settings.external_model_disclosure_accepted
        if settings.external_model_disclosure_accepted is not None
        else previously_consented_here
    )
    model_fields_submitted = any(
        value is not None
        for value in (
            settings.model_provider,
            settings.model_name,
            settings.model_base_url,
            settings.max_model_calls_per_run,
            settings.max_model_input_bytes,
            settings.max_model_output_tokens,
            settings.external_model_disclosure_accepted,
        )
    )
    if not model_fields_submitted and not api_key and not settings.clear_model_api_key:
        return {}, "", False

    supported = {"demo", "openai-compatible", "anthropic", "ollama-local"}
    if provider not in supported:
        raise HTTPException(status_code=422, detail="Choose demo, OpenAI-compatible, Anthropic, or local Ollama.")
    if provider != "demo" and not model_name:
        raise HTTPException(status_code=422, detail="A model name is required for the selected provider.")
    if settings.clear_model_api_key and api_key:
        raise HTTPException(status_code=422, detail="Choose either a replacement model key or remove the saved key.")

    if settings.clear_model_api_key:
        effective_key = ""
    elif api_key:
        effective_key = api_key
    elif saved_key and target_scope == saved_key_scope:
        effective_key = saved_key
    elif not saved_key and target_scope == current_scope and current.api_key:
        # Supports an operator-provided GROQ_API_KEY at its matching endpoint only.
        effective_key = current.api_key
    else:
        effective_key = ""
    if provider in {"openai-compatible", "anthropic"}:
        if not effective_key:
            raise HTTPException(status_code=422, detail="Enter a model API key before selecting this provider.")
        if not consent:
            raise HTTPException(
                status_code=422,
                detail="Confirm that the selected external model provider will receive ticket content before saving.",
            )
    if _private_local_mode_enabled() and provider != "ollama-local":
        raise HTTPException(status_code=403, detail="Private local mode only allows local Ollama models.")

    if provider == "openai-compatible":
        parsed = urlsplit(base_url)
        host = (parsed.hostname or "").casefold()
        try:
            try:
                address = ipaddress.ip_address(host) if host else None
            except ValueError:
                address = None
            port = parsed.port
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Model endpoint URL is invalid.") from exc
        loopback = (address is not None and address.is_loopback) or host == "localhost"
        if (
            not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or (parsed.scheme == "https" and port not in (None, 443))
        ):
            raise HTTPException(
                status_code=422,
                detail="Model endpoint must use HTTPS, or HTTP on a local loopback host, without credentials, query, or fragment.",
            )
    elif provider == "ollama-local" and not is_ollama_local_endpoint(
        base_url,
        allow_compose_service=ollama_compose_endpoint_enabled(),
    ):
        raise HTTPException(
            status_code=422,
            detail="Local Ollama must use HTTP on loopback or the enabled private Compose service at ollama:11434, without a path or credentials.",
        )

    values = {
        "MODEL_PROVIDER": provider,
        "MODEL_NAME": model_name or "Synthetic workflow model",
        "MODEL_BASE_URL": base_url,
        "MAX_MODEL_CALLS_PER_RUN": str(
            settings.max_model_calls_per_run or current.max_calls
        ),
        "MAX_MODEL_CALLS_PER_DAY": str(
            settings.max_model_calls_per_day or current.max_calls_per_day
        ),
        "MODEL_MAX_INPUT_BYTES": str(
            settings.max_model_input_bytes or configured_model_input_limit_bytes()
        ),
        "MODEL_MAX_OUTPUT_TOKENS": str(
            settings.max_model_output_tokens or configured_output_token_limit()
        ),
        "ALLOW_EXTERNAL_TICKET_INFERENCE": str(bool(consent)).lower(),
        "MODEL_CONSENT_SCOPE": target_scope,
    }
    if api_key or (saved_key and target_scope == saved_key_scope and not settings.clear_model_api_key):
        values["MODEL_API_KEY_SCOPE"] = target_scope
    return values, api_key, settings.clear_model_api_key


def _validated_secondary_model_profiles(
    profiles: list[SecondaryModelProfileRequest] | None,
) -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """Validate profile-bound BYOK keys before they enter local runner config."""
    if profiles is None:
        return {}, {}, ()
    if len({profile.id for profile in profiles}) != len(profiles):
        raise HTTPException(status_code=422, detail="Each secondary model profile may be configured only once.")

    values: dict[str, str] = {}
    secrets: dict[str, str] = {}
    removals: list[str] = []
    for item in profiles:
        prefix = item.id.upper()
        provider = item.provider.strip().lower()
        model = item.model.strip()
        base_url = item.base_url.strip().rstrip("/")
        submitted_key = item.api_key.strip()
        source_name = f"{prefix}_API_KEY"
        source_kind = secret_source_kind(source_name)
        if submitted_key and (
            source_kind in {"file", "conflict"}
            or source_name in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
        ):
            raise HTTPException(status_code=409, detail=f"The {item.id} model key is managed by deployment configuration.")
        if item.clear_api_key and (
            source_kind in {"file", "conflict"}
            or source_name in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
        ):
            raise HTTPException(status_code=409, detail=f"The {item.id} model key is managed by deployment configuration.")

        if not provider and not model and not base_url:
            if submitted_key or item.external_ticket_disclosure_accepted:
                raise HTTPException(status_code=422, detail="An empty model profile cannot include a key or consent.")
            values.update({
                f"{prefix}_PROVIDER": "", f"{prefix}_MODEL": "", f"{prefix}_BASE_URL": "",
                f"{prefix}_API_KEY_SCOPE": "", f"{prefix}_CONSENT_SCOPE": "",
                f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE": "false",
            })
            removals.append(prefix)
            continue

        if provider not in {"openai-compatible", "anthropic"} or not model:
            raise HTTPException(status_code=422, detail="Secondary profiles require a supported API provider and model name.")
        if provider == "anthropic" and base_url:
            raise HTTPException(status_code=422, detail="Anthropic uses its fixed API destination; do not enter a custom endpoint.")
        if provider == "openai-compatible":
            parsed = urlsplit(base_url)
            try:
                port = parsed.port
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Secondary model endpoint URL is invalid.") from exc
            if (not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.scheme != "https" or port not in (None, 443)):
                raise HTTPException(status_code=422, detail="Secondary model endpoints must use HTTPS without embedded credentials, query, or fragment.")

        scope = model_destination_scope(provider, base_url)
        saved_scope = os.getenv(f"{prefix}_API_KEY_SCOPE", "").strip()
        saved_key = read_secret_from_env(source_name)
        effective_key = "" if item.clear_api_key else submitted_key or (saved_key if saved_scope == scope else "")
        if not effective_key:
            raise HTTPException(status_code=422, detail=f"Enter a {item.id} model API key for the selected destination.")
        previously_consented = (
            os.getenv(f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE", "false").strip().lower() in {"1", "true", "yes"}
            and os.getenv(f"{prefix}_CONSENT_SCOPE", "").strip() == scope
            and saved_scope == scope
        )
        consent = item.external_ticket_disclosure_accepted or previously_consented
        if not consent:
            raise HTTPException(status_code=422, detail=f"Confirm that the {item.id} provider will receive the ticket content before saving.")
        values.update({
            f"{prefix}_PROVIDER": provider,
            f"{prefix}_MODEL": model,
            f"{prefix}_BASE_URL": base_url,
            f"{prefix}_API_KEY_SCOPE": scope,
            f"{prefix}_CONSENT_SCOPE": scope,
            f"ALLOW_{prefix}_EXTERNAL_TICKET_INFERENCE": "true",
        })
        secrets[prefix] = submitted_key
        removals = [candidate for candidate in removals if candidate != prefix]
    if _private_local_mode_enabled() and any(values.get(f"{prefix}_PROVIDER") for prefix in ("COUNCIL", "JUDGE")):
        raise HTTPException(status_code=403, detail="Secondary external model profiles are disabled in private local mode.")
    return values, secrets, tuple(removals)


def _jira_discovery_config(settings: JiraDiscoveryRequest) -> JiraConfig:
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="Jira discovery is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    if any(
        ord(character) < 32 or ord(character) == 127
        for value in (settings.jira_base_url, settings.jira_email, settings.jira_api_token, settings.service_desk_id)
        for character in value
    ):
        raise HTTPException(status_code=422, detail="Jira setup fields contain unsupported control characters.")
    api_token = settings.jira_api_token.strip() or read_secret_from_env("JSM_API_TOKEN")
    config = JiraConfig(
        settings.jira_base_url.strip().rstrip("/"),
        settings.jira_email.strip(),
        api_token,
        settings.service_desk_id.strip(),
        "",
    )
    try:
        config.validate(require_queue_ids=False)
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return config


def _confluence_setup_config(
    base_url: str, email: str, api_token: str, space_keys: str
) -> ConfluenceConfig:
    spaces = tuple(value.strip().upper() for value in space_keys.split(",") if value.strip())
    candidate = ConfluenceConfig(
        base_url=base_url.strip().rstrip("/"),
        email=email.strip(),
        api_token=api_token.strip() or "configured-placeholder",
        space_keys=spaces,
    )
    candidate.validate()
    if not api_token.strip():
        saved_token = read_secret_from_env("CONFLUENCE_API_TOKEN")
        saved_scope = os.getenv("CONFLUENCE_API_TOKEN_SCOPE", "").strip()
        if not saved_token or saved_scope != candidate.credential_scope:
            raise HTTPException(
                status_code=422,
                detail="Enter a Confluence API token for this site, account, and space selection.",
            )
        candidate = ConfluenceConfig(
            base_url=candidate.base_url,
            email=candidate.email,
            api_token=saved_token,
            space_keys=candidate.space_keys,
        )
    return candidate


@app.post("/api/setup/confluence/check")
async def check_confluence_connection(settings: ConfluenceCheckRequest) -> dict[str, object]:
    """Check Confluence reachability only after the operator clicks the check button."""
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="Confluence connections are disabled while PRIVATE_LOCAL_MODE is active.",
        )
    if any(
        ord(character) < 32 or ord(character) == 127
        for value in (settings.confluence_base_url, settings.confluence_email,
                      settings.confluence_api_token, settings.confluence_space_keys)
        for character in value
    ):
        raise HTTPException(status_code=422, detail="Confluence setup fields contain unsupported control characters.")
    try:
        config = _confluence_setup_config(
            settings.confluence_base_url,
            settings.confluence_email,
            settings.confluence_api_token,
            settings.confluence_space_keys,
        )
        result = await ConfluenceAdapter(config).check_connection()
        if result.get("site_reachable") is True:
            _save_setup_validation("confluence", _confluence_validation_fingerprint(config))
        else:
            _clear_setup_validation("confluence")
        return result
    except ConfluenceConfigurationError as exc:
        _clear_setup_validation("confluence")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConfluenceRequestError as exc:
        _clear_setup_validation("confluence")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/setup/knowledge/check")
async def check_local_knowledge(settings: LocalKnowledgeCheckRequest) -> dict[str, object]:
    """Validate an operator-selected local source without saving its path."""
    directory = settings.knowledge_dir.strip()
    if not directory:
        raise HTTPException(status_code=422, detail="Enter a local knowledge directory.")
    if any(ord(character) < 32 or ord(character) == 127 for character in directory):
        raise HTTPException(status_code=422, detail="Knowledge directory contains unsupported control characters.")
    candidate = Path(directory).expanduser()
    if not candidate.is_dir():
        return {"status": "directory_missing", "source_count": 0}
    knowledge = knowledge_status(str(candidate.resolve()), provider_id="local")
    if knowledge.get("available") is True and knowledge.get("mode") == "local":
        return {"status": "ready", "source_count": int(knowledge.get("source_count") or 0)}
    return {"status": "manifest_invalid", "source_count": 0}


@app.post("/api/setup/jira/workspaces")
async def discover_jira_workspaces(settings: JiraDiscoveryRequest) -> list[dict[str, str]]:
    """Discover accessible service desks without persisting submitted credentials."""
    config = _jira_discovery_config(settings)
    try:
        return await create_itsm_adapter("jira-service-management", config).list_workspaces()
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        raise HTTPException(status_code=502, detail=f"Jira service desk lookup failed: {exc}") from exc


@app.post("/api/setup/jira/queues")
async def discover_jira_queues(settings: JiraDiscoveryRequest) -> list[dict[str, str]]:
    """Discover queues from one selected service desk without saving settings."""
    config = _jira_discovery_config(settings)
    try:
        return await create_itsm_adapter("jira-service-management", config).list_queues(settings.service_desk_id)
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        raise HTTPException(status_code=502, detail=f"Jira queue lookup failed: {exc}") from exc


def _servicenow_setup_config(
    settings: ServiceNowDiscoveryRequest, *, require_assignment_group: bool
) -> ServiceNowConfig:
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="ServiceNow connections are disabled while PRIVATE_LOCAL_MODE is active.",
        )
    values = (
        settings.servicenow_base_url,
        settings.servicenow_client_id,
        settings.servicenow_client_secret,
        settings.servicenow_assignment_group_sys_id,
        settings.servicenow_oauth_scope,
        settings.servicenow_incident_table,
    )
    if any(ord(character) < 32 or ord(character) == 127 for value in values for character in value):
        raise HTTPException(
            status_code=422,
            detail="ServiceNow setup fields contain unsupported control characters.",
        )
    candidate = ServiceNowConfig(
        base_url=settings.servicenow_base_url.strip().rstrip("/"),
        client_id=settings.servicenow_client_id.strip(),
        client_secret=settings.servicenow_client_secret.strip() or "configured-placeholder",
        assignment_group_sys_id=settings.servicenow_assignment_group_sys_id.strip(),
        oauth_scope=settings.servicenow_oauth_scope.strip(),
        incident_table=settings.servicenow_incident_table.strip() or "incident",
    )
    try:
        candidate.validate(require_assignment_group=require_assignment_group)
    except ServiceNowConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not settings.servicenow_client_secret.strip():
        saved_secret = read_secret_from_env("SERVICENOW_CLIENT_SECRET")
        saved_scope = os.getenv("SERVICENOW_CLIENT_SECRET_SCOPE", "").strip()
        if not saved_secret or saved_scope != candidate.credential_scope:
            raise HTTPException(
                status_code=422,
                detail="Enter the ServiceNow OAuth client secret for this instance and client ID.",
            )
        candidate = ServiceNowConfig(
            base_url=candidate.base_url,
            client_id=candidate.client_id,
            client_secret=saved_secret,
            assignment_group_sys_id=candidate.assignment_group_sys_id,
            oauth_scope=candidate.oauth_scope,
            incident_table=candidate.incident_table,
        )
    return candidate


@app.post("/api/setup/servicenow/groups")
async def discover_servicenow_groups(
    settings: ServiceNowDiscoveryRequest,
) -> list[dict[str, str]]:
    """List assignment groups visible to this OAuth client without saving its secret."""
    config = _servicenow_setup_config(settings, require_assignment_group=False)
    try:
        adapter = ServiceNowAdapter(config)
        workspaces = await adapter.list_workspaces()
        if not workspaces:
            return []
        return await adapter.list_queues(workspaces[0]["id"])
    except ServiceNowConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ServiceNowRequestError as exc:
        raise HTTPException(status_code=502, detail=f"ServiceNow group lookup failed: {exc}") from exc


@app.post("/api/setup/servicenow/check")
async def check_servicenow_connection(
    settings: ServiceNowDiscoveryRequest,
) -> dict[str, object]:
    """Verify the selected group using one bounded incident read."""
    _clear_setup_validation("servicenow")
    config = _servicenow_setup_config(settings, require_assignment_group=True)
    try:
        sample_count = await ServiceNowAdapter(config).validate_connection()
    except ServiceNowConfigurationError as exc:
        _clear_setup_validation("servicenow")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ServiceNowRequestError as exc:
        _clear_setup_validation("servicenow")
        raise HTTPException(status_code=502, detail=f"ServiceNow connection check failed: {exc}") from exc
    _save_setup_validation("servicenow", _servicenow_validation_fingerprint(config))
    return {"connected": True, "sample_count": sample_count, "writes_enabled": False}


@app.put("/api/setup")
async def save_setup(settings: SetupRequest, request: Request) -> dict[str, object]:
    """Verify an optional Jira connection, then save local operator settings."""
    for env_name, submitted in (
        ("JSM_API_TOKEN", settings.jira_api_token),
        ("SERVICENOW_CLIENT_SECRET", settings.servicenow_client_secret),
        ("CONFLUENCE_API_TOKEN", settings.confluence_api_token),
        ("MODEL_API_KEY", settings.model_api_key),
    ):
        if submitted.strip() and (
            secret_source_kind(env_name) in {"file", "conflict"}
            or env_name in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
        ):
            raise HTTPException(
                status_code=409,
                detail="This credential is managed by deployment configuration; update it there and restart the runner.",
            )
    if settings.clear_model_api_key and (
        secret_source_kind("MODEL_API_KEY") in {"file", "conflict"}
        or "MODEL_API_KEY" in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
    ):
        raise HTTPException(
            status_code=409,
            detail="This credential is managed by deployment configuration; update it there and restart the runner.",
        )
    if (
        settings.clear_runner_heartbeat_token
        and "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN" in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
    ):
        raise HTTPException(
            status_code=409,
            detail="This credential is managed by deployment configuration; update it there and restart the runner.",
        )
    retention_changed = (
        settings.private_run_checkpoint_retention_hours
        != _private_run_checkpoint_retention_hours()
    )
    model_env_values, model_api_key, remove_model_api_key = _validated_model_setup(settings)
    profile_env_values, profile_api_keys, remove_profile_api_keys = _validated_secondary_model_profiles(
        settings.secondary_model_profiles
    )
    knowledge_provider = settings.knowledge_provider.strip().lower()
    if knowledge_provider not in {"local", "confluence"}:
        raise HTTPException(status_code=422, detail="Choose local files or Confluence Cloud as the knowledge source.")
    connection_values = (
        settings.jira_base_url,
        settings.jira_email,
        settings.jira_api_token,
        settings.jira_service_desk_id,
        settings.jira_queue_id,
        settings.servicenow_base_url,
        settings.servicenow_client_id,
        settings.servicenow_client_secret,
        settings.servicenow_assignment_group_sys_id,
        settings.servicenow_oauth_scope,
        settings.servicenow_incident_table,
        settings.knowledge_dir,
        settings.confluence_base_url,
        settings.confluence_email,
        settings.confluence_api_token,
        settings.confluence_space_keys,
        settings.model_provider or "",
        settings.model_name or "",
        settings.model_base_url or "",
        settings.model_api_key,
        *(
            value
            for profile in (settings.secondary_model_profiles or [])
            for value in (profile.provider, profile.model, profile.base_url, profile.api_key)
        ),
        settings.runner_heartbeat_token,
    )
    if any(
        ord(character) < 32 or ord(character) == 127
        for value in connection_values
        for character in value
    ) or any(
        (ord(character) < 32 and character != "\n") or ord(character) == 127
        for value in (settings.n1_keywords, settings.n3_plus_keywords, settings.n3_keywords)
        for character in value
    ):
        raise HTTPException(status_code=422, detail="Setup fields contain unsupported control characters.")
    if _private_local_mode_enabled() and (
        any((settings.jira_base_url, settings.jira_email, settings.jira_api_token))
        or any((settings.servicenow_base_url, settings.servicenow_client_id, settings.servicenow_client_secret))
        or knowledge_provider == "confluence"
    ):
        raise HTTPException(status_code=403, detail="External connections are disabled while PRIVATE_LOCAL_MODE is active.")

    if settings.clear_runner_heartbeat_token and settings.runner_heartbeat_token.strip():
        raise HTTPException(
            status_code=422,
            detail="Choose either a new runner credential or disconnect the current runner.",
        )
    heartbeat_config: RunnerHeartbeatConfig | None = None
    if settings.runner_heartbeat_token.strip():
        try:
            heartbeat_config = RunnerHeartbeatConfig.from_values(
                os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
                os.getenv("SUPPORT_RUNNER_ID", ""),
                settings.runner_heartbeat_token,
                settings.runner_heartbeat_interval_seconds,
            )
        except RunnerHeartbeatConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif (
        settings.runner_heartbeat_interval_seconds != _runner_heartbeat_interval_seconds()
        and read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN")
    ):
        try:
            heartbeat_config = RunnerHeartbeatConfig.from_values(
                os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
                os.getenv("SUPPORT_RUNNER_ID", ""),
                read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN"),
                settings.runner_heartbeat_interval_seconds,
            )
        except RunnerHeartbeatConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    url = settings.jira_base_url.strip().rstrip("/")
    email = settings.jira_email.strip()
    desk = settings.jira_service_desk_id.strip()
    queue = settings.jira_queue_id.strip()
    token = settings.jira_api_token.strip() or read_secret_from_env("JSM_API_TOKEN")
    jira_fields = (url, email, desk, queue)
    queue_sample_count = 0
    if any(jira_fields) or settings.jira_api_token.strip():
        if not all(jira_fields) or not token:
            raise HTTPException(status_code=422, detail="Enter the Jira site, account email, service desk ID, queue ID, and API token (or keep the saved token).")
        candidate = JiraConfig(url, email, token, desk, queue)
        _clear_setup_validation("jira")
        try:
            queue_sample_count = await create_itsm_adapter("jira-service-management", candidate).validate_connection()
            _save_setup_validation("jira", _jira_validation_fingerprint(candidate))
        except ITSMConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ITSMRequestError as exc:
            raise HTTPException(status_code=502, detail=f"Jira connection check failed: {exc}") from exc

    servicenow_present = any(
        (
            settings.servicenow_base_url.strip(),
            settings.servicenow_client_id.strip(),
            settings.servicenow_assignment_group_sys_id.strip(),
        )
    )
    servicenow_config: ServiceNowConfig | None = None
    servicenow_secret = settings.servicenow_client_secret.strip()
    if servicenow_present:
        discovery = ServiceNowDiscoveryRequest(
            servicenow_base_url=settings.servicenow_base_url,
            servicenow_client_id=settings.servicenow_client_id,
            servicenow_client_secret=settings.servicenow_client_secret,
            servicenow_assignment_group_sys_id=settings.servicenow_assignment_group_sys_id,
            servicenow_oauth_scope=settings.servicenow_oauth_scope,
            servicenow_incident_table=settings.servicenow_incident_table,
        )
        servicenow_config = _servicenow_setup_config(
            discovery, require_assignment_group=True
        )
        checked = _load_setup_validation("servicenow")
        if not _validation_proof_matches(checked, _servicenow_validation_fingerprint(servicenow_config)):
            raise HTTPException(
                status_code=409,
                detail="Check the ServiceNow connection for this instance, client, assignment group, and table before saving.",
            )

    knowledge_dir = settings.knowledge_dir.strip() if knowledge_provider == "local" else ""
    knowledge_candidate_ready = False
    if knowledge_provider == "local" and knowledge_dir:
        candidate_path = Path(knowledge_dir).expanduser()
        if not candidate_path.is_dir():
            raise HTTPException(status_code=422, detail="Knowledge directory does not exist on this machine.")
        knowledge_check = knowledge_status(
            str(candidate_path.resolve()), provider_id="local"
        )
        if not knowledge_check.get("available"):
            raise HTTPException(status_code=422, detail=str(knowledge_check.get("message") or "Knowledge source allowlist could not be verified."))
        knowledge_candidate_ready = True

    confluence_config: ConfluenceConfig | None = None
    confluence_token = ""
    confluence_consent = False
    if knowledge_provider == "confluence":
        try:
            confluence_config = _confluence_setup_config(
                settings.confluence_base_url,
                settings.confluence_email,
                settings.confluence_api_token or read_secret_from_env("CONFLUENCE_API_TOKEN"),
                settings.confluence_space_keys,
            )
        except ConfluenceConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        new_scope = confluence_config.consent_scope
        prior_consent = (
            _enabled_env("CONFLUENCE_TICKET_SEARCH_ALLOWED")
            and os.getenv("CONFLUENCE_SEARCH_CONSENT_SCOPE", "").strip() == new_scope
        )
        confluence_consent = settings.confluence_ticket_search_allowed or prior_consent
        if not confluence_consent:
            raise HTTPException(
                status_code=422,
                detail="Confirm that minimized ticket search terms will be sent to the selected Confluence site and spaces before saving.",
            )
        confluence_token = settings.confluence_api_token.strip()
        confluence_check = _load_setup_validation("confluence")
        knowledge_candidate_ready = _validation_proof_matches(
            confluence_check, _confluence_validation_fingerprint(confluence_config)
        )

    if settings.auto_triage_new_tickets:
        missing: list[str] = []
        if not (queue_sample_count >= 0 and all(jira_fields) and token):
            missing.append("jira_queue")
        if not knowledge_candidate_ready:
            missing.append("approved_knowledge")
        current_model = ProviderConfig.from_env()
        candidate_provider = model_env_values.get("MODEL_PROVIDER", current_model.provider)
        candidate_model = model_env_values.get("MODEL_NAME", current_model.model)
        candidate_endpoint = model_env_values.get("MODEL_BASE_URL", current_model.base_url)
        candidate_key = "" if remove_model_api_key else (model_api_key or current_model.api_key)
        candidate_config = ProviderConfig(
            provider=candidate_provider,
            model=candidate_model,
            api_key=candidate_key,
            base_url=candidate_endpoint,
            timeout=current_model.timeout,
            max_calls=int(model_env_values.get("MAX_MODEL_CALLS_PER_RUN", current_model.max_calls)),
            external_ticket_consent=current_model.external_ticket_consent,
        )
        model_ready = candidate_config.provider == "demo" or _model_configuration_is_verified(candidate_config)
        if not model_ready:
            missing.append("model_provider")
        workflow_check = next(
            (check for check in _setup_readiness(settings.auto_triage_workflow_id.strip())["checks"] if check["id"] == "published_workflow_test"),
            None,
        )
        if not workflow_check or not workflow_check["ready"]:
            missing.append("published_workflow_test")
        if missing:
            raise HTTPException(
                status_code=409,
                detail={"key": "auto_intake_prerequisites_missing", "missing": missing},
            )

    env_values = {
        "JSM_BASE_URL": url,
        "JSM_USER_EMAIL": email,
        "JSM_SERVICE_DESK_ID": desk,
        "JSM_QUEUE_ID": queue,
        "SERVICENOW_BASE_URL": servicenow_config.base_url if servicenow_config else "",
        "SERVICENOW_CLIENT_ID": servicenow_config.client_id if servicenow_config else "",
        "SERVICENOW_ASSIGNMENT_GROUP_SYS_ID": servicenow_config.assignment_group_sys_id if servicenow_config else "",
        "SERVICENOW_OAUTH_SCOPE": servicenow_config.oauth_scope if servicenow_config else "",
        "SERVICENOW_INCIDENT_TABLE": servicenow_config.incident_table if servicenow_config else "incident",
        "SERVICENOW_CLIENT_SECRET_SCOPE": servicenow_config.credential_scope if servicenow_config else "",
        "KNOWLEDGE_DIR": str(Path(knowledge_dir).expanduser().resolve()) if knowledge_dir else "",
        "KNOWLEDGE_PROVIDER": knowledge_provider,
        "CONFLUENCE_BASE_URL": confluence_config.normalized_base_url if confluence_config else "",
        "CONFLUENCE_USER_EMAIL": confluence_config.email if confluence_config else "",
        "CONFLUENCE_SPACE_KEYS": ",".join(confluence_config.normalized_space_keys) if confluence_config else "",
        "CONFLUENCE_API_TOKEN_SCOPE": confluence_config.credential_scope if confluence_config else "",
        "CONFLUENCE_TICKET_SEARCH_ALLOWED": str(confluence_consent).lower(),
        "CONFLUENCE_SEARCH_CONSENT_SCOPE": confluence_config.consent_scope if confluence_config and confluence_consent else "",
        "JSM_AUTO_TRIAGE_NEW_TICKETS": str(settings.auto_triage_new_tickets).lower(),
        "JSM_AUTO_TRIAGE_WORKFLOW_ID": settings.auto_triage_workflow_id.strip(),
        "JSM_POLL_INTERVAL_SECONDS": str(settings.poll_interval_seconds),
        "JSM_AUTO_TRIAGE_MAX_PER_POLL": str(settings.max_auto_triage_per_poll),
        "SUPPORT_N1_KEYWORDS": settings.n1_keywords.strip(),
        "SUPPORT_N3_PLUS_KEYWORDS": settings.n3_plus_keywords.strip(),
        "SUPPORT_N3_KEYWORDS": settings.n3_keywords.strip(),
        "SUPPORT_RUNNER_HEARTBEAT_INTERVAL_SECONDS": str(
            settings.runner_heartbeat_interval_seconds
        ),
        "PRIVATE_RUN_CHECKPOINT_RETENTION_HOURS": str(
            settings.private_run_checkpoint_retention_hours
        ),
    }
    env_values.update(model_env_values)
    env_values.update(profile_env_values)
    prior_model_key = read_secret_from_env("MODEL_API_KEY")
    prior_jira_key = read_secret_from_env("JSM_API_TOKEN")
    prior_confluence_key = read_secret_from_env("CONFLUENCE_API_TOKEN")
    prior_servicenow_secret = read_secret_from_env("SERVICENOW_CLIENT_SECRET")
    prior_runner_token = read_secret_from_env("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN")
    target_model_key_present = bool(model_api_key) or (
        bool(prior_model_key) and not remove_model_api_key
    )
    target_jira_key_present = bool(token) and bool(any(jira_fields))
    target_servicenow_secret_present = bool(servicenow_config and servicenow_secret)
    target_confluence_key_present = bool(confluence_config and confluence_config.api_token)
    target_runner_token_present = bool(settings.runner_heartbeat_token.strip()) or (
        bool(prior_runner_token) and not settings.clear_runner_heartbeat_token
    )
    changed_secret_scopes = {
        scope
        for scope, changed in (
            (
                "model",
                bool(settings.model_api_key.strip())
                or any(profile.api_key.strip() or profile.clear_api_key for profile in (settings.secondary_model_profiles or []))
                or bool(prior_model_key) != target_model_key_present,
            ),
            (
                "jira",
                bool(settings.jira_api_token.strip())
                or bool(prior_jira_key) != target_jira_key_present,
            ),
            (
                "knowledge",
                bool(settings.confluence_api_token.strip())
                or bool(prior_confluence_key) != target_confluence_key_present,
            ),
            (
                "servicenow",
                bool(settings.servicenow_client_secret.strip())
                or bool(prior_servicenow_secret) != target_servicenow_secret_present,
            ),
            (
                "runner",
                bool(settings.runner_heartbeat_token.strip())
                or bool(prior_runner_token) != target_runner_token_present,
            ),
        )
        if changed
    }
    changed_configuration_scopes = _setup_changed_scopes(
        env_values, secret_changes=changed_secret_scopes
    )
    configuration_audit_event: dict[str, object] | None = None
    configuration_audit_available = STATE_STORE is not None
    configuration_audit_recorded = not changed_configuration_scopes

    def record_configuration_audit() -> None:
        nonlocal configuration_audit_event, configuration_audit_recorded
        try:
            store = STATE_STORE or configured_store()
        except Exception as storage_exc:
            raise HTTPException(
                status_code=503,
                detail="Settings were not saved because configuration audit storage is unavailable.",
            ) from storage_exc
        try:
            configuration_audit_event = store.append_configuration_audit_event(
                changed_configuration_scopes,
                _audit_actor_metadata(request),
                retention_hours=(
                    settings.private_run_checkpoint_retention_hours
                    if retention_changed
                    else None
                ),
            )
            configuration_audit_recorded = True
        except Exception as audit_exc:
            _LOGGER.warning(
                "Runner settings were not saved because their audit event failed (%s)",
                type(audit_exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail="Settings were not saved because the configuration audit could not be written.",
            ) from audit_exc

    try:
        async with SETUP_WRITE_LOCK:
            _persist_local_setup(
                env_values,
                settings.jira_api_token.strip(),
                remove_api_token=(
                    not any(jira_fields)
                    and secret_source_kind("JSM_API_TOKEN") != "file"
                    and "JSM_API_TOKEN" not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                model_api_key=model_api_key,
                remove_model_api_key=remove_model_api_key,
                profile_api_keys=profile_api_keys,
                remove_profile_api_keys=tuple(
                    profile_id
                    for profile_id in remove_profile_api_keys
                    if f"{profile_id}_API_KEY" not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                confluence_api_token=confluence_token,
                remove_confluence_api_token=(
                    knowledge_provider != "confluence"
                    and secret_source_kind("CONFLUENCE_API_TOKEN") != "file"
                    and "CONFLUENCE_API_TOKEN" not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                runner_heartbeat_token=settings.runner_heartbeat_token.strip(),
                remove_runner_heartbeat_token=(
                    settings.clear_runner_heartbeat_token
                    and "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN" not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                remove_runner_heartbeat_pending_token=(
                    (
                        settings.clear_runner_heartbeat_token
                        or bool(settings.runner_heartbeat_token.strip())
                    )
                    and "SUPPORT_CONTROL_PLANE_RUNNER_TOKEN_PENDING"
                    not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                servicenow_client_secret=servicenow_secret,
                remove_servicenow_client_secret=(
                    not bool(servicenow_config)
                    and secret_source_kind("SERVICENOW_CLIENT_SECRET") != "file"
                    and "SERVICENOW_CLIENT_SECRET" not in _PROCESS_ENVIRONMENT_KEYS_AT_STARTUP
                ),
                audit_callback=(record_configuration_audit if changed_configuration_scopes else None),
            )
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Local setup could not be saved. Check that the project folder is writable.") from exc

    if settings.clear_runner_heartbeat_token:
        RUNNER_HEARTBEAT_STATE.update(initial_heartbeat_state())
        await _persist_runner_heartbeat_status(RUNNER_HEARTBEAT_STATE)
    elif settings.runner_heartbeat_token.strip() and heartbeat_config is not None:
        await heartbeat_once(heartbeat_config, RUNNER_HEARTBEAT_STATE)
        await _persist_runner_heartbeat_status(RUNNER_HEARTBEAT_STATE)

    return {
        "saved": True,
        "jira_connected": bool(any(jira_fields) and token),
        "jira_queue_sample_count": queue_sample_count,
        "servicenow_connected": bool(servicenow_config),
        "knowledge": knowledge_status(),
        "confluence_connection": "configured_not_checked" if knowledge_provider == "confluence" else "not_selected",
        "model_provider": model_env_values.get("MODEL_PROVIDER", ProviderConfig.from_env().provider),
        "model_name": model_env_values.get("MODEL_NAME", ProviderConfig.from_env().model),
        "secondary_model_profiles": [
            _secondary_model_profile_status(profile_id)
            for profile_id in ("council", "judge")
        ],
        "max_model_calls_per_day": ProviderConfig.from_env().max_calls_per_day,
        "max_model_input_bytes": configured_model_input_limit_bytes(),
        "max_model_output_tokens": configured_output_token_limit(),
        "private_run_checkpoint_retention_hours": _private_run_checkpoint_retention_hours(),
        "workspace_model_usage": _workspace_model_usage_status(ProviderConfig.from_env().max_calls_per_day),
        "runner_heartbeat": _runner_heartbeat_status(),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
        "runner_audit_outbox": _runner_audit_outbox_counts(),
        "configuration_audit_recorded": configuration_audit_recorded,
        "configuration_audit_event": configuration_audit_event,
        "configuration_audit_available": configuration_audit_available,
        "readiness": _setup_readiness(),
        "external_model_disclosure_accepted": model_env_values.get(
            "ALLOW_EXTERNAL_TICKET_INFERENCE",
            str(ProviderConfig.from_env().external_ticket_inference_allowed).lower(),
        ) == "true",
        "message": "Settings saved on this machine. Setup does not send a model request, and saved API keys are never returned to the browser.",
    }


@app.get("/api/integrations/status")
async def integrations_status() -> dict[str, object]:
    jira = JiraConfig.from_env()
    servicenow = ServiceNowConfig.from_env()
    private_mode = _private_local_mode_enabled()
    adapter = (
        create_itsm_adapter("jira-service-management", jira)
        if jira.configured and not private_mode
        else None
    )
    try:
        servicenow.validate()
        servicenow_configured = (
            not private_mode
            and os.getenv("SERVICENOW_CLIENT_SECRET_SCOPE", "").strip()
            == servicenow.credential_scope
        )
    except ServiceNowConfigurationError:
        servicenow_configured = False
    capabilities = sorted(adapter.capabilities) if adapter else []
    return {
        "private_local_mode": private_mode,
        "itsm_provider": (
            "demo" if private_mode else "multiple"
            if jira.configured and servicenow_configured else
            "jira-service-management" if jira.configured else
            "servicenow" if servicenow_configured else "demo"
        ),
        "jira_configured": jira.configured and not private_mode,
        "servicenow_configured": servicenow_configured,
        "servicenow_public_reply_enabled": False,
        "itsm_capabilities": capabilities,
        "jira_write_action": (
            "public-comment-after-two-human-confirmations"
            if "public_reply" in capabilities
            else "not_configured"
        ),
        "github_configured": False,
        "github_write_action": "not_implemented",
        "external_ticket_inference_allowed": (
            False
            if private_mode
            else ProviderConfig.from_env().external_ticket_inference_allowed
        ),
        "model_profiles": (
            [
                profile for profile in ProviderConfig.public_agent_profiles()
                if not private_mode or profile["provider"] in {"demo", "ollama-local"}
            ]
        ),
        "knowledge": knowledge_status(),
        "jira_monitor": {
            **_load_jira_monitor_status(),
            "interval_seconds": _monitor_interval_seconds(),
        },
        "runner_heartbeat": _runner_heartbeat_status(),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
    }


@app.post("/api/itsm/sync", response_model=list[CaseRecord])
async def sync_itsm_queue(request: Request = None) -> list[CaseRecord]:  # type: ignore[assignment]
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="Jira sync is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    config = JiraConfig.from_env()
    try:
        async with _manual_itsm_sync_guard("jira-service-management") as lease_lost:
            remote_cases = await create_itsm_adapter("jira-service-management", config).list_queue_cases()
            if lease_lost.is_set():
                raise HTTPException(
                    status_code=409,
                    detail="Ticket synchronization ownership expired; the fetched results were discarded. Retry the sync.",
                )
            checkpoint = STATE_STORE.load_monitor_state() if STATE_STORE is not None else None
            synced_cases: list[CaseRecord] = []
            for case in remote_cases:
                if lease_lost.is_set():
                    raise HTTPException(
                        status_code=409,
                        detail="Ticket synchronization ownership expired; the remaining results were discarded. Retry the sync.",
                    )
                local_tags = _durable_jira_local_tags(case.id, checkpoint)
                synced_case = case.model_copy(
                    update={
                        "tags": sorted(set(case.tags) | local_tags),
                    }
                )
                try:
                    _save_case(synced_case)
                except ContentPurgeRestoreBlocked:
                    CASES.pop(case.id, None)
                    JIRA_SEEN_KEYS.discard(case.id)
                    JIRA_PENDING_TRIAGE_ATTEMPTS.pop(case.id, None)
                    JIRA_LOCAL_TAGS.pop(case.id, None)
                    continue
                CASES[case.id] = synced_case
                synced_cases.append(synced_case)
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if lease_lost.is_set():
        raise HTTPException(
            status_code=409,
            detail="Ticket synchronization ownership expired; the fetched results were discarded. Retry the sync.",
        )
    if _private_browser_request(request):
        return [_case_for_browser(case, private=True) for case in synced_cases]
    return synced_cases


@app.post("/api/servicenow/sync", response_model=list[CaseRecord])
async def sync_servicenow_queue(request: Request = None) -> list[CaseRecord]:  # type: ignore[assignment]
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="ServiceNow sync is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    config = ServiceNowConfig.from_env()
    try:
        async with _manual_itsm_sync_guard("servicenow") as lease_lost:
            remote_cases = await ServiceNowAdapter(config).list_queue_cases()
            if lease_lost.is_set():
                raise HTTPException(
                    status_code=409,
                    detail="Ticket synchronization ownership expired; the fetched results were discarded. Retry the sync.",
                )
            synced_cases: list[CaseRecord] = []
            for case in remote_cases:
                if lease_lost.is_set():
                    raise HTTPException(
                        status_code=409,
                        detail="Ticket synchronization ownership expired; the remaining results were discarded. Retry the sync.",
                    )
                try:
                    _save_case(case)
                except ContentPurgeRestoreBlocked:
                    CASES.pop(case.id, None)
                    continue
                CASES[case.id] = case
                synced_cases.append(case)
    except ServiceNowConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ServiceNowRequestError as exc:
        raise HTTPException(status_code=502, detail=f"ServiceNow queue read failed: {exc}") from exc
    if lease_lost.is_set():
        raise HTTPException(
            status_code=409,
            detail="Ticket synchronization ownership expired; the fetched results were discarded. Retry the sync.",
        )
    if _private_browser_request(request):
        return [_case_for_browser(case, private=True) for case in synced_cases]
    return synced_cases


@app.get("/api/cases", response_model=list[CaseRecord])
async def list_cases(request: Request = None) -> list[CaseRecord]:  # type: ignore[assignment]
    cases = list(_case_snapshot().values())
    if _private_browser_request(request):
        return [_case_for_browser(case, private=True) for case in cases]
    return cases


@app.get("/api/cases/page", response_model=CasePage)
async def list_cases_page(
    request: Request = None,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=1, max_length=128),
    q: str | None = Query(default=None, max_length=120),
) -> CasePage:
    """Return a bounded page so large workspaces do not materialize every ticket."""
    store = STATE_STORE or configured_store()
    page = store.load_cases_page(
        limit=limit, after_id=cursor, query=q, fallback_cases=_visible_demo_cases(store)
    )
    if _private_browser_request(request):
        return page.model_copy(update={
            "items": [_case_for_browser(case, private=True) for case in page.items]
        })
    return page


@app.get("/api/cases/{case_id}", response_model=CaseRecord)
async def get_case(
    case_id: str, request: Request = None  # type: ignore[assignment]
) -> CaseRecord:
    store = STATE_STORE or configured_store()
    case = store.load_case(case_id)
    if case is None:
        case = next((fixture for fixture in _visible_demo_cases(store) if fixture.id == case_id), None)
    if case is None:
        raise HTTPException(status_code=404, detail="Support request not found")
    return _case_for_browser(case, private=_private_browser_request(request))


@app.get("/api/metrics", response_model=WorkspaceMetrics)
async def workspace_metrics() -> WorkspaceMetrics:
    case_counts = (
        STATE_STORE.load_case_metrics_snapshot(_visible_demo_cases(STATE_STORE))
        if STATE_STORE is not None
        else None
    )
    legacy_cases = _case_snapshot() if case_counts is None else None
    runs = (
        STATE_STORE.load_run_metrics_snapshot()
        if STATE_STORE is not None
        else None
    )
    if runs is None:
        legacy_runs = list(_run_snapshot().values())
        elapsed_seconds = [run.elapsed_ms / 1000 for run in legacy_runs]
        run_metrics = {
            "workflow_runs": len(legacy_runs),
            "live_model_runs": sum(run.provider_mode == "live" for run in legacy_runs),
            "live_model_calls": sum(run.model_calls for run in legacy_runs if run.provider_mode == "live"),
            "live_model_input_tokens": sum(run.model_input_tokens for run in legacy_runs if run.provider_mode == "live"),
            "live_model_output_tokens": sum(run.model_output_tokens for run in legacy_runs if run.provider_mode == "live"),
            "live_model_usage_unreported_attempts": sum(run.model_usage_unreported_attempts for run in legacy_runs if run.provider_mode == "live"),
            "drafts_passing_gate": sum(run.score >= 9 for run in legacy_runs),
            "reviewer_approved_runs": sum(run.status == "approved" for run in legacy_runs),
            "reviewer_edited_runs": sum(run.human_edited for run in legacy_runs),
            "reviewer_rejected_runs": sum(run.status == "rejected" for run in legacy_runs),
            "public_replies_published": sum(run.ticket_comment_published for run in legacy_runs),
            "median_triage_seconds": round(float(median(elapsed_seconds)), 1) if elapsed_seconds else None,
        }
    else:
        run_metrics = {
            "workflow_runs": runs.workflow_runs,
            "live_model_runs": runs.live_model_runs,
            "live_model_calls": runs.live_model_calls,
            "live_model_input_tokens": runs.live_model_input_tokens,
            "live_model_output_tokens": runs.live_model_output_tokens,
            "live_model_usage_unreported_attempts": runs.live_model_usage_unreported_attempts,
            "drafts_passing_gate": runs.drafts_passing_gate,
            "reviewer_approved_runs": runs.reviewer_approved_runs,
            "reviewer_edited_runs": runs.reviewer_edited_runs,
            "reviewer_rejected_runs": runs.reviewer_rejected_runs,
            "public_replies_published": runs.public_replies_published,
            "median_triage_seconds": round(runs.median_triage_ms / 1000, 1) if runs.median_triage_ms is not None else None,
        }
    return WorkspaceMetrics(
        open_cases=(
            case_counts.open_cases
            if case_counts is not None
            else sum(
                case.status.strip().lower() not in {"closed", "resolved", "done"}
                for case in (legacy_cases or {}).values()
            )
        ),
        total_cases=(
            case_counts.total_cases
            if case_counts is not None
            else len(legacy_cases or {})
        ),
        **run_metrics,
    )


@app.get("/api/product-signals")
async def product_signals(request: Request = None) -> list[dict[str, object]]:  # type: ignore[assignment]
    """Group repeated model-inferred triage categories for human product review."""
    if _private_browser_request(request):
        return []
    if STATE_STORE is not None:
        latest_candidates = STATE_STORE.load_latest_product_signal_candidates()
        candidate_case_ids = [candidate.case_id for candidate in latest_candidates]
        candidate_case_id_set = set(candidate_case_ids)
        cases = {
            case.id: case
            for case in _visible_demo_cases(STATE_STORE)
            if case.id in candidate_case_id_set
        }
        cases.update(STATE_STORE.load_cases_by_ids(candidate_case_ids))
    else:
        cases = _case_snapshot()
        latest_runs: dict[str, WorkflowResult] = {}
        for run in _run_snapshot().values():
            if run.status != "failed":
                latest_runs[run.case_id] = run
        latest_candidates = [
            (case_id, run.category, run.confidence)
            for case_id, run in latest_runs.items()
        ]

    grouped: dict[str, list[dict[str, object]]] = {}
    for candidate in latest_candidates:
        if isinstance(candidate, tuple):
            case_id, raw_category, confidence = candidate
        else:
            case_id, raw_category, confidence = (
                candidate.case_id, candidate.category, candidate.confidence
            )
        category = raw_category.strip()
        if category.lower() in {
            "",
            "needs triage",
            "unknown",
        }:
            continue
        case = cases.get(case_id)
        if case is None:
            continue
        grouped.setdefault(category, []).append(
            {
                "id": case.id,
                "title": case.title,
                "source": case.source,
                "confidence": confidence,
            }
        )

    return [
        {
            "category": category,
            "cases": sorted(items, key=lambda item: str(item["id"])),
        }
        for category, items in sorted(
            grouped.items(), key=lambda entry: (-len(entry[1]), entry[0].lower())
        )
        if len(items) >= 2
    ]


@app.post("/api/cases", response_model=CaseRecord, status_code=201)
async def create_case(
    request: IntakeRequest, http_request: Request = None  # type: ignore[assignment]
) -> CaseRecord:
    case_id = f"LAB-{uuid4().hex[:10].upper()}"
    case = CaseRecord(
        id=case_id,
        title=request.title.strip(),
        requester=request.requester.strip(),
        channel="Local lab",
        created_at=datetime.now(UTC).isoformat(timespec="minutes"),
        priority="Untriaged",
        category="Needs triage",
        status="New",
        body=request.body.strip(),
        impact=request.impact.strip(),
        tags=["synthetic-lab"],
    )
    _save_case(case)
    CASES[case_id] = case
    if _private_browser_request(http_request):
        return _case_for_browser(case, private=True)
    return case


@app.post("/api/workflows", response_model=WorkflowResult, status_code=201)
async def start_workflow(
    request: RunRequest, http_request: Request = None  # type: ignore[assignment]
) -> WorkflowResult:
    if (
        RunnerAuthConfig.from_env() is not None
        or read_secret_from_env("SUPPORT_WORKFLOW_DATABASE_URL")
    ):
        raise HTTPException(
            status_code=410,
            detail=(
                "This legacy run endpoint is disabled for authenticated or PostgreSQL runners. "
                "Use a published workflow with its durable idempotency key."
            ),
        )
    async with _workflow_lock(request.case_id):
        try:
            result = await _start_workflow_locked(request)
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _run_for_browser(result, private=_private_browser_request(http_request))


@app.post(
    "/api/v1/workflows/{workflow_id}/runs",
    response_model=WorkflowResult,
    status_code=201,
)
async def start_published_workflow(
    workflow_id: str, request: PublishedWorkflowRunRequest,
    http_request: Request = None,  # type: ignore[assignment]
) -> WorkflowResult:
    if request.execution_mode == "synthetic_test" and request.include_model_council:
        raise HTTPException(
            status_code=422,
            detail="Synthetic workflow tests use only the configured primary provider and cannot call model-council providers.",
        )
    if request.execution_mode == "synthetic_test" and request.candidate_count != 1:
        raise HTTPException(
            status_code=422,
            detail="Synthetic workflow tests are limited to one candidate to bound model usage.",
        )
    if request.include_model_council and _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="Model council is disabled in PRIVATE_LOCAL_MODE.",
        )
    registry = configured_workflow_registry()
    try:
        published = registry.get_published(workflow_id, request.workflow_version)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if published is None:
        raise HTTPException(status_code=404, detail="Published workflow version not found.")
    if published.content_hash != request.workflow_content_hash:
        raise HTTPException(status_code=409, detail="Published workflow hash changed; reload before running.")
    try:
        plan = compile_published_workflow(
            published,
            expected_version=request.workflow_version,
            expected_content_hash=request.workflow_content_hash,
            provider=ProviderConfig.from_env(),
            synthetic_test=request.execution_mode == "synthetic_test",
        )
    except ExecutionPlanError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    run_request = RunRequest(
        case_id=request.case_id,
        candidate_count=request.candidate_count,
        include_model_council=request.include_model_council,
    )
    async with _workflow_lock(request.case_id):
        # Setup could have changed while waiting for another run on this case.
        try:
            current = compile_published_workflow(
                published,
                expected_version=request.workflow_version,
                expected_content_hash=request.workflow_content_hash,
                provider=ProviderConfig.from_env(),
                synthetic_test=request.execution_mode == "synthetic_test",
            )
        except ExecutionPlanError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if current != plan:
            raise HTTPException(status_code=409, detail="Workflow execution bindings changed; reload and validate again.")
        store = STATE_STORE or configured_store()
        lease_owner = uuid4().hex
        council_profiles = (
            {
                "proposal": ProviderConfig.council_profile(),
                "judge": ProviderConfig.judge_profile(),
            }
            if request.include_model_council
            else {}
        )
        council_binding = {
            name: (
                {
                    "provider": profile.provider,
                    "model": profile.model,
                    "destination_scope": model_destination_scope(profile.provider, profile.base_url),
                }
                if profile is not None
                else None
            )
            for name, profile in council_profiles.items()
        }
        request_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "candidate_count": request.candidate_count,
                    "include_model_council": request.include_model_council,
                    "execution_mode": request.execution_mode,
                    "council_profiles": council_binding,
                    "bindings_fingerprint": plan.bindings_fingerprint,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        try:
            claim = store.claim_published_run(
                idempotency_key=request.idempotency_key,
                proposed_run_id=f"RUN-{uuid4().hex[:8].upper()}",
                case_id=request.case_id,
                workflow_id=workflow_id,
                workflow_version=request.workflow_version,
                workflow_content_hash=request.workflow_content_hash,
                request_fingerprint=request_fingerprint,
                lease_owner=lease_owner,
                now=datetime.now(UTC),
                lease_seconds=3600,
            )
        except (ValueError, ContentPurgeRestoreBlocked) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if claim["state"] == "completed":
            # A different API process may have completed a decision or publication
            # after this process populated RUNS. The durable row is authoritative.
            cached = store.load_run(str(claim["run_id"]))
            if cached is None:
                raise HTTPException(status_code=409, detail="The completed idempotent run is missing from local storage.")
            _cache_run(cached)
            return _run_for_browser(cached, private=_private_browser_request(http_request))
        if claim["state"] == "in_progress":
            raise HTTPException(status_code=409, detail="This idempotency key already has a run in progress.")
        if claim["state"] == "case_in_progress":
            raise HTTPException(status_code=409, detail="Another workflow run is already processing this ticket.")
        try:
            result = await _start_workflow_locked(
                run_request,
                execution_plan=plan,
                published_snapshot=published,
                execution_claim=(request.idempotency_key, lease_owner),
                execution_run_id=str(claim["run_id"]),
                execution_attempt=int(claim["attempt"]),
                execution_model_calls=int(claim["model_calls_reserved"]),
                execution_binding_fingerprint=request_fingerprint,
                stage_callback=lambda stage, ordinal, private_checkpoint: _record_published_execution_stage(
                    store, request.idempotency_key, lease_owner, str(claim["run_id"]),
                    int(claim["attempt"]), stage, ordinal, private_checkpoint,
                ),
            )
            return _run_for_browser(result, private=_private_browser_request(http_request))
        except ContentPurgeRestoreBlocked as exc:
            store.fail_published_run_claim(request.idempotency_key, lease_owner, datetime.now(UTC))
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception:
            store.fail_published_run_claim(request.idempotency_key, lease_owner, datetime.now(UTC))
            raise


async def _start_workflow_locked(
    request: RunRequest,
    *,
    execution_plan: ExecutionPlan | None = None,
    published_snapshot: PublishedWorkflow | None = None,
    execution_claim: tuple[str, str] | None = None,
    execution_run_id: str | None = None,
    execution_attempt: int = 1,
    execution_model_calls: int = 0,
    execution_binding_fingerprint: str | None = None,
    stage_callback: Callable[[StageRecord, int, dict[str, object] | None], None] | None = None,
    auto_triage_claim: tuple[str, str] | None = None,
) -> WorkflowResult:
    case = _load_active_case(request.case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if execution_plan is not None and execution_plan.synthetic_test:
        if case.source != "demo":
            raise HTTPException(
                status_code=422,
                detail="Sample workflow runs can only use local synthetic tickets.",
            )
    elif execution_plan is not None and (
        case.source != execution_plan.itsm_provider or not case.external_key
    ):
        raise HTTPException(
            status_code=409,
            detail="The selected ticket must belong to the ITSM connection bound to this published workflow.",
        )
    if _private_local_mode_enabled() and request.include_model_council:
        raise HTTPException(
            status_code=403,
            detail="Model council and judge profiles are disabled in PRIVATE_LOCAL_MODE.",
        )
    if case.source in {"jira-service-management", "servicenow"} and not (
        execution_plan is not None and execution_plan.synthetic_test
    ):
        knowledge = knowledge_status()
        if (
            knowledge["mode"] not in {"local", "confluence"}
            or not knowledge["configured"]
            or not knowledge["available"]
        ):
            raise HTTPException(
                status_code=409,
                detail="Live ITSM triage requires an available local or approved Confluence knowledge source. Configure and authorize a knowledge source before processing tickets.",
            )
    config = ProviderConfig.from_env()
    if execution_plan is not None and f"{config.provider}:{config.model}" != execution_plan.model_ref:
        raise HTTPException(status_code=409, detail="Active model changed before execution could start.")
    if (
        config.requires_external_ticket_consent
        and not config.external_ticket_inference_allowed
    ):
        raise HTTPException(
            status_code=403,
            detail="External ticket inference is off. Review provider terms and confirm the selected provider and endpoint in Setup before sending ticket text to a model.",
        )
    if (
        config.requires_external_ticket_consent
        and not config.live
    ):
        raise HTTPException(
            status_code=409,
            detail="The selected external model credentials are not configured for this provider destination. Re-enter the API key in Setup before processing Jira tickets.",
        )
    if execution_plan is not None:
        if published_snapshot is None:
            raise HTTPException(status_code=409, detail="The published workflow snapshot is unavailable.")
        try:
            current_plan = compile_published_workflow(
                published_snapshot,
                expected_version=execution_plan.version,
                expected_content_hash=execution_plan.content_hash,
                provider=config,
                synthetic_test=execution_plan.synthetic_test,
            )
        except ExecutionPlanError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if current_plan != execution_plan:
            raise HTTPException(
                status_code=409,
                detail="Connector, knowledge, or model bindings changed before execution. Reload and validate the workflow again.",
            )
    source_snapshot_hash: str | None = None
    if execution_plan is not None and execution_plan.synthetic_test:
        source_snapshot_hash = content_fingerprint(case.title, case.body, case.status)
    if case.source in {"jira-service-management", "servicenow"}:
        provider_id = case.source
        try:
            if not case.external_key:
                raise HTTPException(status_code=409, detail="The external case has no verified source identifier.")
            details = await create_itsm_adapter(provider_id).get_request_details(case.external_key)
            case = case.model_copy(
                update={
                    "title": details["summary"],
                    "body": details["description"],
                    "status": str(details.get("status") or case.status),
                    "priority": str(details.get("priority") or case.priority),
                    "category": str(details.get("category") or case.category),
                    "requester": str(details.get("requester") or case.requester),
                }
            )
            source_snapshot_hash = _source_snapshot_hash(details, case)
            try:
                _save_case(case)
            except ContentPurgeRestoreBlocked as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            CASES[case.id] = case
        except (ITSMConfigurationError, ServiceNowConfigurationError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ITSMRequestError, ServiceNowRequestError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    elif STATE_STORE is not None and STATE_STORE.load_case(case.id) is None:
        try:
            _save_case(case)
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        CASES[case.id] = case
    resume_checkpoint: dict[str, object] | None = None
    if (
        execution_plan is not None
        and execution_run_id is not None
        and execution_binding_fingerprint is not None
        and source_snapshot_hash is not None
    ):
        checkpoint_store = STATE_STORE or configured_store()
        resume_checkpoint = checkpoint_store.load_published_run_checkpoint(
            execution_run_id,
            binding_fingerprint=execution_binding_fingerprint,
            source_snapshot_hash=source_snapshot_hash,
            now=datetime.now(UTC),
        )
    reserve_model_call = None
    if config.live:
        quota_store = STATE_STORE or configured_store()
        if execution_claim is not None:
            idempotency_key, lease_owner = execution_claim
            checkpoint_store = quota_store

            def reserve_published_model_call() -> int:
                try:
                    return checkpoint_store.reserve_published_run_model_call(
                        idempotency_key=idempotency_key,
                        lease_owner=lease_owner,
                        attempt=execution_attempt,
                        max_calls=config.max_calls,
                        max_daily_calls=config.max_calls_per_day,
                        now=datetime.now(UTC),
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail="The published workflow execution lease was lost before its next model call.",
                    ) from exc

            reserve_model_call = reserve_published_model_call
        else:
            def reserve_unpublished_model_call() -> int:
                return quota_store.reserve_workspace_model_calls(
                    count=1,
                    limit=config.max_calls_per_day,
                    now=datetime.now(UTC),
                )

            reserve_model_call = reserve_unpublished_model_call
    graph_node_ids: list[str] | None = None
    graph_node_statuses: dict[str, str] | None = None
    agent_routes = (
        {
            route.support_level: (route.role, route.instructions, route.model_profile_ref)
            for route in execution_plan.agent_routes
        }
        if execution_plan and execution_plan.agent_routes
        else None
    )
    workflow_arguments = {
        "source_snapshot_hash": source_snapshot_hash,
        "agent_role": execution_plan.agent_role if execution_plan else None,
        "agent_instructions": execution_plan.agent_instructions if execution_plan else None,
        "agent_profile_ref": execution_plan.agent_profile_ref if execution_plan else "primary",
        "agent_model_profiles": (
            dict(execution_plan.agent_model_profiles) if execution_plan else {"primary": config}
        ),
        "agent_routes": agent_routes,
        "run_id": execution_run_id,
        "stage_callback": stage_callback,
        "resume_checkpoint": resume_checkpoint,
        "resume_binding_fingerprint": execution_binding_fingerprint,
        "synthetic_test": bool(execution_plan and execution_plan.synthetic_test),
        "normalize_ticket": bool(execution_plan and execution_plan.normalize_ticket),
        "initial_model_calls": execution_model_calls,
        "reserve_model_call": reserve_model_call,
    }
    try:
        if execution_plan is None or published_snapshot is None:
            result = await run_workflow(
                case,
                config,
                request.candidate_count,
                request.include_model_council,
                **workflow_arguments,
            )
        else:
            definition = published_snapshot.definition()
            prepared_ticket_text = format_ticket_prompt(
                case, normalize=execution_plan.normalize_ticket
            )
            graph_evidence: list[dict[str, str]] | None = None
            graph_workflow_result: WorkflowResult | None = None

            def trigger_handler(
                _node: object, _context: Mapping[str, Any]
            ) -> dict[str, object]:
                return {"case_id": case.id, "source": case.source}

            def normalize_handler(
                _node: object, context: Mapping[str, Any]
            ) -> dict[str, object]:
                parents = context["outputs"]
                trigger_id = next(
                    node.id for node in definition.nodes if node.type == "ticket.trigger"
                )
                if parents[trigger_id]["case_id"] != case.id:
                    raise RuntimeError("The trigger output is not bound to the active ticket.")
                return {"prepared_ticket_text": prepared_ticket_text}

            def triage_handler(
                _node: object, context: Mapping[str, Any]
            ) -> dict[str, object]:
                outputs = context["outputs"]
                normalize_node_id = next(
                    (node.id for node in definition.nodes if node.type == "ticket.normalize"),
                    None,
                )
                ticket_text = (
                    outputs[normalize_node_id]["prepared_ticket_text"]
                    if normalize_node_id is not None
                    else prepared_ticket_text
                )
                level, reason = _support_level(ticket_text)
                return {"support_level": level, "route_reason": reason}

            async def knowledge_handler(
                _node: object, _context: Mapping[str, Any]
            ) -> dict[str, object]:
                nonlocal graph_evidence
                if execution_plan.synthetic_test:
                    graph_evidence = retrieve_synthetic(prepared_ticket_text)
                else:
                    graph_evidence = await retrieve_configured(prepared_ticket_text)
                return {
                    "source_count": len(graph_evidence),
                    "source_ids": [item.get("id", "") for item in graph_evidence],
                }

            async def agent_handler(
                _node: object, context: Mapping[str, Any]
            ) -> dict[str, object]:
                nonlocal graph_workflow_result
                triage_output = context["outputs"]
                triage_node_id = next(
                    node.id for node in definition.nodes if node.type == "support.triage"
                )
                triage = triage_output[triage_node_id]
                route = (triage["support_level"], triage["route_reason"])
                graph_workflow_result = await run_workflow(
                    case,
                    config,
                    request.candidate_count,
                    request.include_model_council,
                    prepared_ticket_text=prepared_ticket_text,
                    deterministic_support_route=route,
                    preloaded_evidence=graph_evidence,
                    **workflow_arguments,
                )
                return {
                    "run_id": graph_workflow_result.id,
                    "status": graph_workflow_result.status,
                    "review_findings": len(graph_workflow_result.verifier_findings),
                }

            def verify_handler(
                _node: object, _context: Mapping[str, Any]
            ) -> dict[str, object]:
                if graph_workflow_result is None:
                    raise RuntimeError("The support agent did not produce a review packet.")
                return {
                    "review_packet_ready": graph_workflow_result.status == "awaiting_human",
                    "score": graph_workflow_result.score,
                    "finding_count": len(graph_workflow_result.verifier_findings),
                }

            registry = WorkflowNodeHandlerRegistry(
                {
                    "ticket.trigger": trigger_handler,
                    "ticket.normalize": normalize_handler,
                    "support.triage": triage_handler,
                    "knowledge.search": knowledge_handler,
                    "ai.agent": agent_handler,
                    "review.verify": verify_handler,
                }
            )
            node_statuses: dict[str, str] = {}
            node_event_sequence = 0
            pending_running_node_events: dict[str, dict[str, object]] = {}
            node_event_run_id = execution_run_id
            node_event_store = (
                STATE_STORE
                if STATE_STORE is not None
                else configured_store()
                if execution_claim is not None
                else None
            )

            def record_node_lifecycle(event: NodeLifecycleEvent) -> None:
                nonlocal node_event_sequence
                node_statuses[event.node_id] = event.status.value
                if node_event_store is None or node_event_run_id is None:
                    return
                # The graph executor announces every node as pending before it
                # starts. Persist only pending states with an explicit reason
                # (the human approval gate); the other initial states are
                # redundant with the final run projection and add one database
                # transaction per node without improving post-run visibility.
                if event.status.value == "pending" and event.reason_code is None:
                    return
                output_size_bytes = event.output.size_bytes if event.output else None
                output_sha256 = event.output.sha256 if event.output else None
                event_fields: dict[str, object] = {
                    "run_id": node_event_run_id,
                    "attempt": execution_attempt,
                    "node_id": event.node_id,
                    "node_type": event.node_type,
                    "status": event.status.value,
                    "reason_code": event.reason_code,
                    "output_size_bytes": output_size_bytes,
                    "output_sha256": output_sha256,
                    "recorded_at": datetime.now(UTC),
                }
                if event.status.value == "running":
                    pending_running_node_events[event.node_id] = event_fields
                    return
                batched_events: list[dict[str, object]] = []
                running_event = pending_running_node_events.pop(event.node_id, None)
                if running_event is not None:
                    node_event_sequence += 1
                    running_event["sequence"] = node_event_sequence
                    batched_events.append(running_event)
                node_event_sequence += 1
                event_fields["sequence"] = node_event_sequence
                batched_events.append(event_fields)
                if execution_claim is not None:
                    idempotency_key, lease_owner = execution_claim
                    if not node_event_store.checkpoint_published_run_node_events(
                        idempotency_key=idempotency_key,
                        lease_owner=lease_owner,
                        events=batched_events,
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail="The published workflow execution lease expired or was transferred.",
                        )
                else:
                    for persisted_event in batched_events:
                        node_event_store.record_workflow_node_event(**persisted_event)

            graph_result = await execute_workflow_graph(
                definition,
                handlers=registry,
                inputs={"case_id": case.id},
                on_lifecycle=record_node_lifecycle,
            )
            if not graph_result.awaiting_human_action or graph_workflow_result is None:
                raise WorkflowGraphError(
                    "The published graph did not stop at the required human approval boundary."
                )
            result = graph_workflow_result
            graph_node_ids = [
                *graph_result.executed_node_ids,
                *graph_result.pending_node_ids,
            ]
            graph_node_statuses = node_statuses
    except KnowledgeConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KnowledgeRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except WorkspaceModelCallQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except WorkflowGraphError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkflowNodeExecutionError as exc:
        cause = exc.__cause__
        if isinstance(cause, KnowledgeConfigurationError):
            raise HTTPException(status_code=409, detail=str(cause)) from exc
        if isinstance(cause, KnowledgeRequestError):
            raise HTTPException(status_code=502, detail=str(cause)) from exc
        if isinstance(cause, WorkspaceModelCallQuotaExceeded):
            raise HTTPException(status_code=429, detail=str(cause)) from exc
        if isinstance(cause, ProviderError):
            raise HTTPException(status_code=502, detail=str(cause)) from exc
        if isinstance(cause, Exception):
            raise cause from exc
        raise HTTPException(
            status_code=502,
            detail="A published workflow node failed. Check the redacted runner execution details.",
        ) from exc
    except ContentPurgeRestoreBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    _cache_run(result)
    if execution_plan is not None:
        result.workflow_id = execution_plan.workflow_id
        result.workflow_version = execution_plan.version
        result.workflow_content_hash = execution_plan.content_hash
        result.approval_required_role = execution_plan.approval_role
    if graph_node_statuses is not None:
        result.workflow_node_statuses = graph_node_statuses
        workflow_node_ids = tuple(graph_node_ids or execution_plan.node_ids)
        if execution_plan.agent_routes and graph_node_ids is None:
            selected_route = next(
                (
                    route
                    for route in execution_plan.agent_routes
                    if route.support_level == result.support_level
                ),
                None,
            )
            if selected_route is None:
                raise HTTPException(
                    status_code=409,
                    detail="The workflow has no agent for the ticket's deterministic support route.",
                )
            alternative_agent_ids = {
                route.node_id for route in execution_plan.agent_routes
            } - {selected_route.node_id}
            workflow_node_ids = tuple(
                node_id
                for node_id in workflow_node_ids
                if node_id not in alternative_agent_ids
            )
        result.workflow_node_ids = list(workflow_node_ids)
        result.execution_mode = (
            "synthetic_test" if execution_plan.synthetic_test else "standard"
        )
    try:
        saved = _save_run(
            result,
            audit_event=(
                result.id,
                result.case_id,
                "workflow.started",
                {
                    "to_status": result.status,
                    "score": result.score,
                    "model_calls_delta": max(0, min(40, result.model_calls)),
                },
            ),
            execution_claim=execution_claim,
            auto_triage_claim=auto_triage_claim,
        )
    except ContentPurgeRestoreBlocked as exc:
        RUNS.pop(result.id, None)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if auto_triage_claim is not None and not saved:
        raise AutoTriageLeaseLost("Auto-triage ownership expired before the workflow result was committed.")
    if case.source == "jira-service-management":
        for tag in (
            "studio-triage-paused-knowledge",
            "studio-triage-paused-consent",
            "studio-triage-failed",
            "studio-triage-retry-pending",
        ):
            _tag_local_case(case.id, tag, False)
    return result


@app.post("/api/workflows/{run_id}/publish-ticket-reply")
@app.post("/api/v1/runs/{run_id}/publish")
async def publish_ticket_reply(run_id: str, request: Request) -> dict[str, object]:
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="External ticket writes are disabled while PRIVATE_LOCAL_MODE is active.",
        )
    lock = PUBLISH_LOCKS.setdefault(run_id, asyncio.Lock())
    async with lock:
        auth_config = RunnerAuthConfig.from_env()
        return await _publish_ticket_reply_locked(
            run_id,
            actor_metadata=_audit_actor_metadata(request),
            runner_auth_config=auth_config,
            runner_session_token=(
                request.headers.get("authorization", "").partition(" ")[2].strip()
                if auth_config is not None
                else None
            ),
        )


@app.post("/api/workflows/{run_id}/simulate-publication")
async def simulate_workflow_publication(
    run_id: str, request: Request
) -> dict[str, object]:
    """Record the final step of a synthetic demo without contacting an ITSM."""
    lock = PUBLISH_LOCKS.setdefault(run_id, asyncio.Lock())
    async with lock:
        result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        _enforce_run_approval_role(result, _audit_actor_metadata(request))
        case = _load_active_case(result.case_id)
        if (
            result.execution_mode != "synthetic_test"
            or result.provider_mode != "demo"
            or not result.workflow_id
            or result.workflow_version is None
            or not result.workflow_content_hash
            or case is None
            or case.source != "demo"
        ):
            raise HTTPException(
                status_code=409,
                detail="Only a published workflow run on a synthetic demo ticket can simulate publication.",
            )
        if result.status != "approved" or result.score < 9 or not result.draft.strip():
            raise HTTPException(
                status_code=409,
                detail="A human must approve the 9/10+ draft before simulating publication.",
            )
        if STATE_STORE is None:
            raise HTTPException(
                status_code=503,
                detail="Durable run storage is required to record the demo publication.",
            )

        try:
            event = STATE_STORE.record_synthetic_publication(
                result.id,
                result.case_id,
                result.approval_version,
                _audit_actor_metadata(request),
            )
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail="The demo publication is no longer eligible for this approval version.",
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="The demo publication could not be recorded. No external write was made.",
            ) from exc
        return {
            "simulated": True,
            "external_write": False,
            "event_id": event["event_id"],
        }


@app.post("/api/workflows/{run_id}/reconcile-ticket-reply")
@app.post("/api/v1/runs/{run_id}/reconcile-publication")
async def reconcile_ticket_reply(
    run_id: str,
    body: PublishReconciliationRequest,
    request: Request,
) -> dict[str, object]:
    """Record an approver's manual confirmation without sending another reply."""
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="External ticket reconciliation is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    lock = PUBLISH_LOCKS.setdefault(run_id, asyncio.Lock())
    async with lock:
        auth_config = RunnerAuthConfig.from_env()
        runner_session_token = (
            request.headers.get("authorization", "").partition(" ")[2].strip()
            if auth_config is not None
            else None
        )
        actor_metadata = _audit_actor_metadata(request)
        if auth_config is not None:
            current_role = await _recheck_external_write_authorization(
                auth_config, runner_session_token
            )
            actor_metadata = {**actor_metadata, "actor_role": current_role}

        result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        _enforce_run_approval_role(result, actor_metadata)
        if result.ticket_comment_published:
            if result.ticket_comment_id == body.comment_id:
                return {
                    "published": True,
                    "comment_id": result.ticket_comment_id,
                    "public": True,
                    "reconciled": True,
                }
            raise HTTPException(
                status_code=409,
                detail="This run is already recorded as published with a different comment ID.",
            )
        if (
            result.status not in {"approved", "edited"}
            or result.score < 9
            or not result.draft.strip()
        ):
            raise HTTPException(
                status_code=409,
                detail="Only an approved draft with an unresolved Jira publish attempt can be reconciled.",
            )
        case = _load_active_case(result.case_id)
        if (
            case is None
            or case.source != "jira-service-management"
            or not case.external_key
        ):
            raise HTTPException(
                status_code=409,
                detail="This case is not linked to a Jira Service Management request.",
            )
        store = STATE_STORE or configured_store()
        request_fingerprint = _ticket_reply_request_fingerprint(result, case)
        try:
            reply_claim = store.get_ticket_reply_claim(
                run_id=result.id,
                case_id=result.case_id,
                request_fingerprint=request_fingerprint,
            )
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail="This run has a different Jira reply attempt and cannot be reconciled here.",
            ) from exc
        if reply_claim is None:
            raise HTTPException(
                status_code=409,
                detail="No unresolved Jira reply attempt exists for this approved draft.",
            )
        if (
            result.ticket_comment_outcome != "unknown"
            or reply_claim["state"] != "attempting"
        ):
            raise HTTPException(
                status_code=409,
                detail="Only an unresolved Jira publish attempt can be reconciled.",
            )
        # Verify the external effect against Jira's source of truth. An
        # in-flight POST on another worker may still resolve after this request;
        # requiring the exact public comment prevents a forged confirmation from
        # winning that race or converting a definite rejection into success.
        adapter = create_itsm_adapter("jira-service-management")
        verify_comment = getattr(adapter, "get_request_comment", None)
        if not callable(verify_comment):
            raise HTTPException(
                status_code=503,
                detail="This Jira connector cannot verify a comment for reconciliation.",
            )
        try:
            external_comment = await verify_comment(case.external_key, body.comment_id)
        except (JiraConfigurationError, JiraRequestError) as exc:
            raise HTTPException(
                status_code=502,
                detail="Jira could not verify the comment. The run remains unresolved; inspect Jira before retrying.",
            ) from exc
        if (
            external_comment is None
            or external_comment.get("id") != body.comment_id
            or external_comment.get("public") is not True
            or external_comment.get("body") != result.draft
        ):
            raise HTTPException(
                status_code=409,
                detail="The supplied comment ID does not match this exact public draft in Jira.",
            )
        try:
            attempted_at = datetime.fromisoformat(
                str(reply_claim["attempted_at"])
            )
            created_at = datetime.fromisoformat(
                str(external_comment["created_at"])
            )
            if attempted_at.tzinfo is None or created_at.tzinfo is None:
                raise ValueError("Missing timezone information.")
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=409,
                detail="Jira did not provide a verifiable creation time for this comment.",
            ) from exc
        if created_at.astimezone(UTC) < attempted_at.astimezone(UTC):
            raise HTTPException(
                status_code=409,
                detail="The Jira comment predates this publish attempt and cannot reconcile it.",
            )
        reconciled_result = result.model_copy(deep=True)
        reconciled_result.ticket_comment_published = True
        reconciled_result.ticket_comment_id = body.comment_id
        reconciled_result.ticket_comment_outcome = "published"
        try:
            store.complete_ticket_reply(
                run_id=result.id,
                request_fingerprint=request_fingerprint,
                comment_id=body.comment_id,
                run=reconciled_result,
                audit_event=(
                    result.id,
                    result.case_id,
                    "publish.succeeded",
                    {"outcome": "published", **actor_metadata},
                ),
            )
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail="No matching unresolved Jira publish attempt exists, or its comment ID conflicts.",
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="The manual reconciliation could not be saved. Verify the run and audit timeline before retrying.",
            ) from exc
        _cache_run(reconciled_result)
        return {
            "published": True,
            "comment_id": body.comment_id,
            "public": True,
            "reconciled": True,
        }


def _audit_actor_metadata(request: Request) -> dict[str, object]:
    actor = getattr(request.state, "support_actor", None)
    if not isinstance(actor, dict):
        return {}
    return {"actor_id": actor["actor_id"], "actor_role": actor["role"]}


def _enforce_run_approval_role(
    result: WorkflowResult, actor_metadata: dict[str, object] | None
) -> None:
    """Apply the role selected in the immutable workflow to review actions."""
    role = (actor_metadata or {}).get("actor_role")
    if not isinstance(role, str):
        return  # Local single-operator mode has no workspace role claim.
    eligible_roles = {
        "Approver": {"Owner", "Admin", "Approver"},
        "Admin": {"Owner", "Admin"},
        "Owner": {"Owner"},
    }.get(result.approval_required_role)
    if eligible_roles is None or role not in eligible_roles:
        raise HTTPException(
            status_code=403,
            detail="The workflow requires a higher workspace role for this review action.",
        )


def _ticket_reply_request_fingerprint(
    result: WorkflowResult, case: CaseRecord
) -> str:
    draft_fingerprint = hashlib.sha256(result.draft.encode("utf-8")).hexdigest()
    return hashlib.sha256(
        json.dumps(
            {
                "run_id": result.id,
                "case_id": result.case_id,
                "external_key": case.external_key,
                "approval_version": result.approval_version,
                "draft_fingerprint": draft_fingerprint,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


async def _publish_ticket_reply_locked(
    run_id: str,
    *,
    actor_metadata: dict[str, object] | None = None,
    runner_auth_config: RunnerAuthConfig | None = None,
    runner_session_token: str | None = None,
) -> dict[str, object]:
    result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    _enforce_run_approval_role(result, actor_metadata)
    if (
        result.status not in {"approved", "edited"}
        or result.score < 9
        or not result.draft.strip()
    ):
        raise HTTPException(
            status_code=409,
            detail="A human must approve the 9/10+ draft before publishing",
        )
    if result.ticket_comment_published:
        if runner_auth_config is not None:
            current_role = await _recheck_external_write_authorization(
                runner_auth_config, runner_session_token
            )
            _enforce_run_approval_role(
                result, {**(actor_metadata or {}), "actor_role": current_role}
            )
        _cache_run(result)
        return {
            "published": True,
            "comment_id": result.ticket_comment_id,
            "public": True,
        }
    case = _load_active_case(result.case_id)
    if (
        case is None
        or case.source != "jira-service-management"
        or not case.external_key
    ):
        raise HTTPException(
            status_code=409,
            detail="This case is not linked to a Jira Service Management request",
        )
    adapter = create_itsm_adapter("jira-service-management")
    try:
        latest_details = await adapter.get_request_details(case.external_key)
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not _matches_reviewed_ticket(result, case, latest_details):
        raise HTTPException(
            status_code=409,
            detail="The Jira request changed after this workflow reviewed it. Sync and rerun triage, then approve the new draft before publishing.",
        )
    if runner_auth_config is not None:
        current_role = await _recheck_external_write_authorization(
            runner_auth_config, runner_session_token
        )
        actor_metadata = {**(actor_metadata or {}), "actor_role": current_role}
        _enforce_run_approval_role(result, actor_metadata)
    store = STATE_STORE or configured_store()
    request_fingerprint = _ticket_reply_request_fingerprint(result, case)
    attempt_result = result.model_copy(deep=True)
    attempt_result.ticket_comment_outcome = "unknown"
    attempt_event = (
        result.id,
        result.case_id,
        "publish.attempted",
        {
            "from_status": result.status,
            "to_status": result.status,
            "decision_version": result.approval_version,
            "outcome": "unknown",
            **(actor_metadata or {}),
        },
    )
    try:
        reply_claim = store.claim_ticket_reply(
            run_id=result.id,
            case_id=result.case_id,
            request_fingerprint=request_fingerprint,
            now=datetime.now(UTC),
            run=attempt_result,
            audit_event=attempt_event,
        )
    except (ValueError, ContentPurgeRestoreBlocked) as exc:
        raise HTTPException(
            status_code=409,
            detail="The durable run or its Jira reply reservation changed before publication.",
        ) from exc
    if reply_claim["state"] == "published":
        persisted_result = store.load_run(run_id)
        if (
            persisted_result is None
            or not persisted_result.ticket_comment_published
            or persisted_result.ticket_comment_id != reply_claim.get("comment_id")
        ):
            raise HTTPException(
                status_code=409,
                detail="The published reply is recorded, but its durable run is no longer available.",
            )
        result = persisted_result
        _cache_run(result)
        return {
            "published": True,
            "comment_id": result.ticket_comment_id,
            "public": True,
        }
    if reply_claim["state"] != "acquired" or result.ticket_comment_outcome == "unknown":
        result.ticket_comment_outcome = "unknown"
        _cache_run(store.load_run(run_id) or result)
        raise HTTPException(
            status_code=409,
            detail="A Jira reply attempt already exists for this run. Check the ticket manually before taking further action.",
        )
    # The claim, unresolved run projection, and publish.attempted event were
    # committed together before the external request. A crash after this point
    # is recoverable through the manual reconciliation path without retrying Jira.
    result = attempt_result
    _cache_run(result)

    def persist_unconfirmed_publish_outcome(
        event_type: str, outcome: str
    ) -> dict[str, object] | None:
        result.ticket_comment_outcome = outcome
        try:
            recorded = store.save_run(
                result,
                audit_event=(
                    result.id,
                    result.case_id,
                    event_type,
                    {"outcome": outcome, **(actor_metadata or {})},
                ),
                expected_ticket_comment_outcome="unknown",
            )
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if recorded:
            _cache_run(result)
            return None
        current = store.load_run(run_id)
        if current is not None and current.ticket_comment_published:
            _cache_run(current)
            return {
                "published": True,
                "comment_id": current.ticket_comment_id,
                "public": True,
            }
        if current is not None:
            _cache_run(current)
        raise HTTPException(
            status_code=409,
            detail="Another worker updated this Jira publish outcome. Refresh the run before continuing.",
        )

    if runner_auth_config is not None:
        try:
            current_role = await _recheck_external_write_authorization(
                runner_auth_config, runner_session_token
            )
            _enforce_run_approval_role(
                result, {**(actor_metadata or {}), "actor_role": current_role}
            )
        except HTTPException:
            # The durable claim is already taken, but the Jira request has not
            # started. Record a definite authorization failure so the run
            # cannot be mistaken for a network write with unknown outcome.
            persist_unconfirmed_publish_outcome("publish.failed", "failed")
            raise
        actor_metadata = {**(actor_metadata or {}), "actor_role": current_role}

    try:
        posted = await adapter.publish_public_reply(case.external_key, result.draft)
    except ITSMConfigurationError as exc:
        reconciled = persist_unconfirmed_publish_outcome("publish.unknown", "unknown")
        if reconciled is not None:
            return reconciled
        raise HTTPException(status_code=502, detail="Jira reply outcome could not be confirmed; inspect the ticket before retrying.") from exc
    except ITSMOutcomeUnknown as exc:
        reconciled = persist_unconfirmed_publish_outcome("publish.unknown", "unknown")
        if reconciled is not None:
            return reconciled
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except JiraRequestError as exc:
        # Jira 4xx responses are explicit rejections; unlike timeouts or 5xx
        # responses they do not mean a public comment may have been accepted.
        reconciled = persist_unconfirmed_publish_outcome("publish.failed", "failed")
        if reconciled is not None:
            return reconciled
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        reconciled = persist_unconfirmed_publish_outcome("publish.unknown", "unknown")
        if reconciled is not None:
            return reconciled
        raise HTTPException(status_code=502, detail="Jira reply outcome could not be confirmed; inspect the ticket before retrying.") from exc
    raw_comment_id = posted.get("id")
    comment_id = str(raw_comment_id).strip() if isinstance(raw_comment_id, (str, int)) else ""
    if not comment_id:
        reconciled = persist_unconfirmed_publish_outcome("publish.unknown", "unknown")
        if reconciled is not None:
            return reconciled
        raise HTTPException(status_code=502, detail="Jira may have accepted the reply but returned no comment ID; inspect the ticket manually.")
    published_result = result.model_copy(deep=True)
    published_result.ticket_comment_published = True
    published_result.ticket_comment_id = comment_id
    published_result.ticket_comment_outcome = "published"
    try:
        store.complete_ticket_reply(
            run_id=result.id,
            request_fingerprint=request_fingerprint,
            comment_id=comment_id,
            run=published_result,
            audit_event=(
                result.id,
                result.case_id,
                "publish.succeeded",
                {"outcome": "published", **(actor_metadata or {})},
            ),
        )
    except ContentPurgeRestoreBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "Jira confirmed the reply, but the runner could not persist that confirmation. "
                "Inspect the ticket manually; automatic retry is blocked."
            ),
        ) from exc
    _cache_run(published_result)
    return {"published": True, "comment_id": published_result.ticket_comment_id, "public": True}


async def _recheck_current_workspace_authorization(
    config: RunnerAuthConfig, token: str | None, action: str
) -> str:
    """Fail closed when the control plane cannot confirm current access."""
    if not token:
        raise HTTPException(status_code=401, detail="A workspace runner session is required.")
    allowed_roles = allowed_roles_for_action(action)
    if allowed_roles is None:
        raise HTTPException(status_code=403, detail="The workspace action is not permitted.")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.0),
            follow_redirects=False,
            trust_env=False,
            verify=ssl_verify_context(),
        ) as client:
            response = await client.post(
                f"{config.control_plane_api_url}/api/v1/runner/session/authorize-action",
                headers={"Authorization": f"Bearer {token}"},
                json={"action": action},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail="Current workspace authorization could not be verified; no action was performed.",
        ) from exc
    if response.status_code in {401, 403, 404}:
        raise HTTPException(
            status_code=403,
            detail="Current workspace membership or role does not authorize this action.",
        )
    if response.status_code != 200:
        raise HTTPException(
            status_code=503,
            detail="Current workspace authorization could not be verified; no action was performed.",
        )
    try:
        payload = response.json()
        if payload.get("authorized") is not True:
            raise HTTPException(
                status_code=403,
                detail="Current workspace role does not authorize this action.",
            )
        role = payload.get("role")
    except (ValueError, AttributeError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Current workspace authorization returned an invalid response; no action was performed.",
        ) from exc
    if role not in allowed_roles:
        raise HTTPException(
            status_code=403,
            detail="Current workspace role does not authorize this action.",
        )
    return str(role)


async def _recheck_external_write_authorization(
    config: RunnerAuthConfig, token: str | None
) -> str:
    """Recheck approval rights immediately before publishing to Jira."""
    return await _recheck_current_workspace_authorization(
        config, token, "publish_ticket_reply"
    )


def _matches_reviewed_ticket(
    result: WorkflowResult,
    case: CaseRecord,
    latest_details: dict[str, object],
) -> bool:
    summary = latest_details.get("summary")
    description = latest_details.get("description")
    status = latest_details.get("status")
    refreshed_hash = latest_details.get("source_snapshot_hash")
    if (
        not isinstance(refreshed_hash, str)
        or len(refreshed_hash) != 64
        or any(character not in "0123456789abcdef" for character in refreshed_hash.lower())
    ):
        refreshed_hash = _source_snapshot_hash(latest_details, case)
    return (
        isinstance(summary, str)
        and isinstance(description, str)
        and isinstance(status, str)
        and summary == case.title
        and description == case.body
        and status == case.status
        and (
            not isinstance(latest_details.get("priority"), str)
            or latest_details["priority"] == case.priority
        )
        and (
            not isinstance(latest_details.get("category"), str)
            or latest_details["category"] == case.category
        )
        and (
            not isinstance(latest_details.get("requester"), str)
            or latest_details["requester"] == case.requester
        )
        and bool(result.source_snapshot_hash)
        and refreshed_hash == result.source_snapshot_hash
    )


def _source_snapshot_hash(
    details: dict[str, object], case: CaseRecord
) -> str:
    candidate = details.get("source_snapshot_hash")
    if (
        isinstance(candidate, str)
        and len(candidate) == 64
        and all(character in "0123456789abcdef" for character in candidate.lower())
    ):
        return candidate.lower()
    summary = str(details.get("summary", case.title))
    description = str(details.get("description", case.body))
    status = str(details.get("status", case.status))
    if case.source == "jira-service-management":
        return jira_ticket_fingerprint(
            summary,
            description,
            status,
            str(details.get("priority", case.priority)),
            str(details.get("category", case.category)),
            str(details.get("requester", case.requester)),
        )
    return content_fingerprint(summary, description, status)


async def _require_current_ticket_snapshot(
    result: WorkflowResult,
    case: CaseRecord,
) -> None:
    """Fail closed when an external ticket differs from the reviewed snapshot."""
    if case.source not in {"jira-service-management", "servicenow"}:
        return
    if not case.external_key or not result.source_snapshot_hash:
        raise HTTPException(
            status_code=409,
            detail="This run has no verified external source snapshot. Sync and rerun triage before approval.",
        )
    try:
        latest_details = await create_itsm_adapter(case.source).get_request_details(case.external_key)
    except (ITSMConfigurationError, ServiceNowConfigurationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ITSMRequestError, ServiceNowRequestError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not _matches_reviewed_ticket(result, case, latest_details):
        raise HTTPException(
            status_code=409,
            detail="The external ticket changed after this workflow reviewed it. Sync and rerun triage before reviewing the draft.",
        )


@app.get("/api/workflows/latest/{case_id}", response_model=WorkflowResult)
async def latest_workflow(
    case_id: str, request: Request = None  # type: ignore[assignment]
) -> WorkflowResult:
    if STATE_STORE is not None:
        result = STATE_STORE.load_latest_run_for_case(case_id)
    else:
        runs = _run_snapshot()
        result = next(
            (item for item in reversed(list(runs.values())) if item.case_id == case_id),
            None,
        )
    if result is None:
        raise HTTPException(status_code=404, detail="No workflow run for this case")
    return _run_for_browser(result, private=_private_browser_request(request))


@app.get("/api/runs/page", response_model=WorkflowRunPage)
@app.get("/api/v1/runs/page", response_model=WorkflowRunPage)
async def list_workflow_runs_page(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=1, max_length=256),
    case_id: str | None = Query(default=None, min_length=1, max_length=128),
) -> WorkflowRunPage:
    """Return a bounded, workspace-scoped run history page."""
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Run storage is not ready.")
    if case_id is not None and not _SAFE_CASE_ID.fullmatch(case_id):
        raise HTTPException(status_code=422, detail="Run page case identifier is invalid.")
    after_started_at: str | None = None
    after_id: str | None = None
    if cursor is not None:
        try:
            after_started_at, after_id = decode_run_page_cursor(cursor)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Run page cursor is invalid.") from exc
    page = store.load_runs_page(
        limit=limit,
        after_started_at=after_started_at,
        after_id=after_id,
        case_id=case_id,
    )
    if _private_browser_request(request):
        return page.model_copy(update={
            "items": [_run_for_browser(item, private=True) for item in page.items]
        })
    return page


@app.get("/api/v1/runs/{run_id}", response_model=WorkflowResult)
async def get_workflow_run(
    run_id: str, request: Request = None  # type: ignore[assignment]
) -> WorkflowResult:
    """Fetch one durable workflow run by its public run identifier."""
    result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return _run_for_browser(result, private=_private_browser_request(request))


@app.get("/api/workflows/{run_id}/events")
@app.get("/api/v1/runs/{run_id}/events")
async def workflow_run_events(run_id: str) -> list[dict[str, object]]:
    """Read metadata-only local audit events; no ticket or draft text is returned."""
    if STATE_STORE is None:
        if RUNS.get(run_id) is None:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        return []
    events = STATE_STORE.list_run_events(run_id)
    if not events and STATE_STORE.load_run(run_id) is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return events


@app.get("/api/workflows/{run_id}/execution-steps")
@app.get("/api/v1/runs/{run_id}/execution-steps")
async def workflow_execution_steps(run_id: str) -> list[dict[str, object]]:
    """Return content-free per-attempt stage checkpoints for local recovery inspection."""
    if STATE_STORE is None:
        if RUNS.get(run_id) is None:
            raise HTTPException(status_code=404, detail="Workflow run not found")
        raise HTTPException(status_code=503, detail="Local run storage is not ready.")
    steps = STATE_STORE.list_execution_steps(run_id)
    if not steps and STATE_STORE.load_run(run_id) is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return steps


@app.get("/api/workflows/{run_id}/node-events")
@app.get("/api/v1/runs/{run_id}/node-events")
async def workflow_node_events(run_id: str) -> list[dict[str, object]]:
    """Return content-free lifecycle events for configured workflow nodes."""
    if STATE_STORE is None:
        raise HTTPException(status_code=503, detail="Local run storage is not ready.")
    return STATE_STORE.list_workflow_node_events(run_id)


@app.post("/api/workflows/{run_id}/decision", response_model=WorkflowResult)
@app.post("/api/v1/runs/{run_id}/decision", response_model=WorkflowResult)
async def decide(
    run_id: str, request: DecisionRequest,
    http_request: Request = None,  # type: ignore[assignment]
) -> WorkflowResult:
    lock = DECISION_LOCKS.setdefault(run_id, asyncio.Lock())
    async with lock:
        result = await _decide_locked(
            run_id, request, actor_metadata=_audit_actor_metadata(http_request)
        )
        return _run_for_browser(result, private=_private_browser_request(http_request))


async def _decide_locked(
    run_id: str,
    request: DecisionRequest,
    *,
    actor_metadata: dict[str, object] | None = None,
) -> WorkflowResult:
    result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    _enforce_run_approval_role(result, actor_metadata)
    review_claim_owner: str | None = None
    if STATE_STORE is not None:
        try:
            claim_state, reconciled_run = STATE_STORE.reconcile_model_review_claim(
                run_id, datetime.now(UTC)
            )
        except ContentPurgeRestoreBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if reconciled_run is not None:
            result = reconciled_run
        if claim_state == "active":
            _cache_run(result)
            raise HTTPException(
                status_code=409,
                detail="A human edit review is already running for this workflow. Reload the run when it finishes.",
            )
        _cache_run(result)
    if result.status != "awaiting_human":
        raise HTTPException(
            status_code=409, detail="This run already has a human decision"
        )
    if request.expected_version != result.approval_version:
        raise HTTPException(
            status_code=409,
            detail="The draft changed after this action was prepared. Review the latest draft and submit your decision again.",
        )
    case = _load_active_case(result.case_id)
    if request.decision in {"approve", "edit"}:
        if case is None:
            raise HTTPException(status_code=404, detail="Workflow case not found")
        await _require_current_ticket_snapshot(result, case)
    if request.decision == "approve" and (result.score < 9 or not result.draft.strip()):
        raise HTTPException(
            status_code=409,
            detail="The 9/10 quality gate must pass before approving a draft",
        )
    if request.decision == "edit":
        if not request.edited_draft or not request.edited_draft.strip():
            raise HTTPException(status_code=422, detail="Edited draft cannot be empty")
        if result.revision_count >= 3:
            raise HTTPException(
                status_code=409,
                detail="The bounded revision limit is reached. Start a new workflow before further edits.",
            )
        assert case is not None
        config = ProviderConfig.from_env()
        if (
            config.requires_external_ticket_consent
            and not config.external_ticket_inference_allowed
        ):
            raise HTTPException(
                status_code=403,
                detail="External ticket inference is off. Review provider terms and confirm the selected provider and endpoint in Setup before asking a model to review an edited reply.",
            )
        if (
            config.requires_external_ticket_consent
            and not config.live
        ):
            raise HTTPException(
                status_code=409,
                detail="The selected external model credentials are not configured for this provider destination. Re-enter the API key in Setup before reviewing an edited reply.",
            )
        # A live edit review always invokes one verifier plus three bounded
        # specialist lanes. Reserve that whole bundle before sending any part
        # of it so the configured run cap cannot be exceeded halfway through.
        required_review_calls = 4 if config.live else 0
        if result.model_calls + required_review_calls > config.max_calls:
            raise HTTPException(
                status_code=429,
                detail="This edit review would exceed the configured model-call limit for the workflow run. Raise the limit in Setup or start a new run.",
            )
        if STATE_STORE is not None:
            review_claim_owner = uuid4().hex
            try:
                claimed = STATE_STORE.claim_model_review(
                    run_id=run_id,
                    expected_approval_version=request.expected_version,
                    reserved_calls=required_review_calls,
                    max_calls=config.max_calls,
                    max_daily_calls=config.max_calls_per_day,
                    lease_owner=review_claim_owner,
                    now=datetime.now(UTC),
                )
            except ContentPurgeRestoreBlocked as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except WorkspaceModelCallQuotaExceeded as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            if not claimed:
                latest = STATE_STORE.load_run(run_id)
                if latest is not None:
                    _cache_run(latest)
                    if latest.model_calls + required_review_calls > config.max_calls:
                        raise HTTPException(
                            status_code=429,
                            detail="This edit review would exceed the configured model-call limit for the workflow run.",
                        )
                raise HTTPException(
                    status_code=409,
                    detail="Another human edit review claimed this workflow first. Reload the latest run before editing.",
                )
        elif required_review_calls:
            try:
                (STATE_STORE or configured_store()).reserve_workspace_model_calls(
                    count=required_review_calls,
                    limit=config.max_calls_per_day,
                    now=datetime.now(UTC),
                )
            except ContentPurgeRestoreBlocked as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except WorkspaceModelCallQuotaExceeded as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
        starting_model_calls = result.model_calls
        review_call_counter = [
            starting_model_calls,
            result.model_input_tokens,
            result.model_output_tokens,
            result.model_usage_unreported_attempts,
        ]
        try:
            score, verifier_findings, reviewer_findings = await review_edited_draft(
                case,
                request.edited_draft.strip(),
                result.evidence,
                config,
                model_call_counter=review_call_counter,
            )
        except ProviderError as exc:
            _persist_failed_edit_review_usage(
                result,
                model_call_counter=review_call_counter,
                expected_version=request.expected_version,
                actor_metadata=actor_metadata,
                claim_owner=review_claim_owner,
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except RuntimeError as exc:
            _persist_failed_edit_review_usage(
                result,
                model_call_counter=review_call_counter,
                expected_version=request.expected_version,
                actor_metadata=actor_metadata,
                claim_owner=review_claim_owner,
            )
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        result.model_calls = review_call_counter[0]
        result.model_input_tokens = review_call_counter[1]
        result.model_output_tokens = review_call_counter[2]
        result.model_usage_unreported_attempts = review_call_counter[3]
        result.approval_version += 1
        result.draft = request.edited_draft.strip()
        result.score = score
        result.verifier_findings = verifier_findings
        result.reviewer_findings = reviewer_findings
        result.revision_count += 1
        result.human_edited = True
        result.human_decision = "Edited by reviewer; re-reviewed, approval still required"
        prior_decision_stage = next(
            (stage for stage in reversed(result.stages) if stage.id.startswith("human")),
            None,
        )
        if prior_decision_stage is not None:
            prior_decision_stage.id = f"human-edit-submitted-{result.revision_count}"
            prior_decision_stage.label = "Human edit submitted"
            prior_decision_stage.status = "complete"
            prior_decision_stage.detail = "Reviewer edited the draft; re-review and a new approval are required."
        result.stages.extend(
            [
                StageRecord(
                    id=f"human-edit-verify-{result.revision_count}",
                    label="Independent verifier · human edit",
                    status="complete",
                    detail=(
                        "Demo mode used deterministic checks; no model call."
                        if not config.live
                        else f"Fresh-context verifier returned {len(verifier_findings)} finding(s)."
                    ),
                    actor="Verifier · read-only",
                    elapsed_ms=0,
                ),
                StageRecord(
                    id=f"human-edit-review-{result.revision_count}",
                    label="Specialist review · human edit",
                    status="complete",
                    detail="Three review lanes re-scored the edited draft.",
                    actor="Correctness · security · clarity",
                    elapsed_ms=0,
                ),
                StageRecord(
                    id=f"human-edit-gate-{result.revision_count}",
                    label="Quality gate · human edit",
                    status="review" if score >= 9 else "warning",
                    detail=(
                        f"{score:.1f}/10 after human edit · explicit approval required"
                        if score >= 9
                        else f"{score:.1f}/10 after human edit · revise again or start a new run"
                    ),
                    actor="Deterministic rubric + specialist findings",
                    elapsed_ms=0,
                ),
                StageRecord(
                    id=f"human-approval-{result.approval_version}",
                    label="Human decision · edited draft",
                    status="pending",
                    detail="Inspect the re-reviewed draft and explicitly approve, edit, or reject it.",
                    actor="Support reviewer",
                    elapsed_ms=0,
                ),
            ]
        )
    elif request.decision == "approve":
        result.status = "approved"
        result.human_decision = "Approved by reviewer; not sent"
    else:
        result.status = "rejected"
        result.human_decision = "Rejected by reviewer"
    if request.decision != "edit":
        decision_stage = next(
            (stage for stage in reversed(result.stages) if stage.id.startswith("human")),
            None,
        )
        if decision_stage is not None:
            decision_stage.status = "complete" if request.decision == "approve" else "warning"
            decision_stage.detail = f"{result.human_decision}. No external action was taken."
    event_type = {
        "approve": "decision.approved",
        "reject": "decision.rejected",
        "edit": "draft.edited",
    }[request.decision]
    decision_audit_metadata: dict[str, object] = {
        "from_status": "awaiting_human",
        "to_status": result.status,
        "decision_version": result.approval_version,
        "score": result.score,
        **(actor_metadata or {}),
    }
    if request.decision == "edit":
        decision_audit_metadata["model_calls_delta"] = (
            review_call_counter[0] - starting_model_calls
        )
    try:
        saved = _save_run(
            result,
            expected_status="awaiting_human" if STATE_STORE is not None else None,
            expected_approval_version=request.expected_version if STATE_STORE is not None else None,
            audit_event=(
                result.id,
                result.case_id,
                event_type,
                decision_audit_metadata,
            ),
            model_review_claim=(
                (review_claim_owner, review_call_counter[0] - starting_model_calls)
                if review_claim_owner is not None
                else None
            ),
        )
    except ContentPurgeRestoreBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not saved:
        latest = STATE_STORE.load_run(run_id) if STATE_STORE is not None else None
        if latest is not None:
            _cache_run(latest)
        raise HTTPException(
            status_code=409,
            detail="Another reviewer changed this run first. Reload the latest run before deciding.",
        )
    _cache_run(result)
    return result


FRONTEND_BUILD_DIR = Path(__file__).resolve().parent / "static"
if FRONTEND_BUILD_DIR.is_dir() and (FRONTEND_BUILD_DIR / "index.html").is_file():
    app.mount(
        "/",
        StaticFiles(directory=FRONTEND_BUILD_DIR, html=True),
        name="frontend",
    )
