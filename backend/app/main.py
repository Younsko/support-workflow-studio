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
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from dotenv import load_dotenv, set_key, unset_key
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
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
)
from .providers import (
    ProviderConfig,
    ProviderError,
    check_provider_connection,
    model_destination_scope,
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
from .schemas import (
    CaseRecord,
    DecisionRequest,
    IntakeRequest,
    PublishedWorkflowRunRequest,
    PublishReconciliationRequest,
    RunRequest,
    StageRecord,
    WorkflowResult,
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
    RetentionPolicyVersionConflict,
    WorkflowStateStore,
    WorkspaceModelCallQuotaExceeded,
    configured_store,
)
from .ticket_snapshot import jira_ticket_fingerprint
from .workflow import content_fingerprint, review_edited_draft, run_workflow
from .workflow_api import configured_workflow_registry
from .workflow_api import router as workflow_definitions_router
from .workflow_definitions import PublishedWorkflow

_LOGGER = logging.getLogger(__name__)


def _configured_env_path() -> Path:
    default_path = Path(__file__).resolve().parents[2] / ".env"
    return Path(os.getenv("SUPPORT_WORKFLOW_ENV_PATH", str(default_path))).expanduser()


load_dotenv(_configured_env_path())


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
    model_api_key: str = Field(default="", max_length=2000, repr=False)
    clear_model_api_key: bool = False
    external_model_disclosure_accepted: bool | None = None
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
    retention_days: int | None = Field(ge=1, le=3650, strict=True)
    expected_version: int = Field(ge=0, strict=True)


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
MODEL_CHECK_MAX_AGE = timedelta(minutes=30)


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
    servicenow_client_secret: str = "",
    remove_servicenow_client_secret: bool = False,
) -> None:
    """Atomically update ignored local configuration, then apply it in-process."""
    env_path = _configured_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".env.", suffix=".tmp", dir=env_path.parent, delete=False
    ) as handle:
        staged_path = Path(handle.name)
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
        if os.name != "nt":
            staged_path.chmod(0o600)
        os.replace(staged_path, env_path)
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
    if servicenow_client_secret:
        os.environ["SERVICENOW_CLIENT_SECRET"] = servicenow_client_secret
    elif remove_servicenow_client_secret:
        os.environ.pop("SERVICENOW_CLIENT_SECRET", None)
        os.environ.pop("SERVICENOW_CLIENT_SECRET_SCOPE", None)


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
    """Keep billed model-call attempts visible when an edit review fails."""
    if model_call_counter[0] <= result.model_calls and claim_owner is None:
        return
    used_calls = max(0, model_call_counter[0] - result.model_calls)
    result.model_calls += used_calls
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
        RUNS[result.id] = result
    elif STATE_STORE is not None:
        latest = STATE_STORE.load_run(result.id)
        if latest is not None:
            RUNS[result.id] = latest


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
        checkpoint = store.load_monitor_state()
        checkpoint["monitor_status"] = _validated_monitor_status(JIRA_MONITOR_STATE)
        store.save_monitor_state(checkpoint)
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
            "PRIVATE_LOCAL_MODE requires MODEL_PROVIDER=ollama-local, a loopback endpoint, and a model name."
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
    tags = JIRA_LOCAL_TAGS.setdefault(case_id, set())
    if enabled:
        tags.add(tag)
    else:
        tags.discard(tag)
    if not tags:
        JIRA_LOCAL_TAGS.pop(case_id, None)
    case = _load_active_case(case_id)
    if case is not None:
        preserved = [item for item in case.tags if item.startswith("studio-triage-")]
        case_tags = set(case.tags) - set(preserved)
        case_tags.update(JIRA_LOCAL_TAGS.get(case_id, set()))
        CASES[case_id] = case.model_copy(update={"tags": sorted(case_tags)})
        _save_case(CASES[case_id])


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
        new_cases = [case for case in remote_cases if case.id not in JIRA_SEEN_KEYS]
        for case in remote_cases:
            CASES[case.id] = case.model_copy(
                update={
                    "tags": sorted(set(case.tags) | JIRA_LOCAL_TAGS.get(case.id, set()))
                }
            )
            _save_case(CASES[case.id])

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

            if any(run.case_id == case.id for run in _run_snapshot().values()):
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
                    CASES[case.id] = case.model_copy(
                        update={
                            "title": details["summary"],
                            "body": details["description"],
                            "status": str(details.get("status") or case.status),
                            "priority": str(details.get("priority") or case.priority),
                            "category": str(details.get("category") or case.category),
                            "requester": str(details.get("requester") or case.requester),
                        }
                    )
                    _save_case(CASES[case.id])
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
                CASES[case.id] = case
                _save_case(case)
                result = await run_workflow(
                    case,
                    provider,
                    source_snapshot_hash=_source_snapshot_hash(details, case),
                    reserve_model_call=(
                        lambda store=store, provider=provider: (store or configured_store()).reserve_workspace_model_calls(
                            count=1,
                            limit=provider.max_calls_per_day,
                            now=datetime.now(UTC),
                        )
                    )
                    if provider.live
                    else None,
                )
                saved = _save_run(
                    result,
                    auto_triage_claim=(case.id, triage_owner)
                    if triage_claimed and store is not None
                    else None,
                )
                if not saved:
                    lease_lost.set()
                    raise AutoTriageLeaseLost("Auto-triage ownership expired.")
                if triage_claimed:
                    # The run and completed claim were committed atomically.
                    triage_claimed = False
                RUNS[result.id] = result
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


@asynccontextmanager
async def lifespan(_: FastAPI):
    global STATE_STORE
    _validate_private_local_mode()
    RunnerAuthConfig.from_env()
    monitor: asyncio.Task[None] | None = None
    runner_heartbeat: asyncio.Task[None] | None = None
    runner_audit_dispatch: asyncio.Task[None] | None = None
    private_checkpoint_purge: asyncio.Task[None] | None = None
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
        RUNS.update(STATE_STORE.load_runs())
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
        runner_heartbeat = asyncio.create_task(
            heartbeat_loop(RUNNER_HEARTBEAT_STATE)
        )
        runner_audit_dispatch = asyncio.create_task(
            dispatch_loop(lambda: STATE_STORE, RUNNER_AUDIT_DISPATCH_STATE)
        )
        private_checkpoint_purge = asyncio.create_task(
            _private_checkpoint_purge_loop()
        )
        yield
    finally:
        for task in (
            monitor,
            runner_heartbeat,
            runner_audit_dispatch,
            private_checkpoint_purge,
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
PUBLISH_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
DECISION_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _case_snapshot() -> dict[str, CaseRecord]:
    """Load the active workspace's current cases, retaining only bundled demo fixtures."""
    if STATE_STORE is None:
        return dict(CASES)
    cases = {case.id: case for case in demo_cases()}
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
        return next((fixture for fixture in demo_cases() if fixture.id == case_id), None)
    return CASES.get(case_id)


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


@app.get("/api/health")
async def health() -> dict[str, str | bool]:
    config = ProviderConfig.from_env()
    return {
        "status": "ok",
        "provider_mode": "live" if config.live else "demo",
        "provider": config.provider,
        "model": config.model,
        "credentials_configured": config.live,
        "external_ticket_inference_required": config.requires_external_ticket_consent,
        "private_local_mode": _private_local_mode_enabled(),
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


@app.get("/api/setup")
async def get_setup() -> dict[str, object]:
    """Return editable setup state without ever returning the stored API token."""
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
        "poll_interval_seconds": _monitor_interval_seconds(),
        "max_auto_triage_per_poll": _auto_triage_limit(),
        "n1_keywords": os.getenv("SUPPORT_N1_KEYWORDS", ""),
        "n3_plus_keywords": os.getenv("SUPPORT_N3_PLUS_KEYWORDS", ""),
        "n3_keywords": os.getenv("SUPPORT_N3_KEYWORDS", ""),
        "model_provider": model.provider,
        "model_name": model.model,
        "model_base_url": model.base_url,
        "max_model_calls_per_run": model.max_calls,
        "max_model_calls_per_day": model.max_calls_per_day,
        "workspace_model_usage": _workspace_model_usage_status(model.max_calls_per_day),
        "model_api_key_configured": bool(model.api_key),
        "model_api_key_managed_by_file": secret_source_kind("MODEL_API_KEY") == "file",
        "external_model_disclosure_accepted": model.external_ticket_inference_allowed,
        "private_local_mode": _private_local_mode_enabled(),
        "control_plane_api_url": os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
        "runner_id": os.getenv("SUPPORT_RUNNER_ID", ""),
        "runner_heartbeat_token_configured": bool(
            os.getenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", "").strip()
        ),
        "runner_heartbeat_interval_seconds": _runner_heartbeat_interval_seconds(),
        "private_run_checkpoint_retention_hours": _private_run_checkpoint_retention_hours(),
        "runner_heartbeat": dict(RUNNER_HEARTBEAT_STATE),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
        "runner_audit_outbox": _runner_audit_outbox_counts(),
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
        elif provider == "ollama-local":
            try:
                parsed = urlsplit(base_url)
                host = (parsed.hostname or "").casefold()
                port = parsed.port
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Local Ollama endpoint URL is invalid.") from exc
            try:
                address = ipaddress.ip_address(host) if host else None
            except ValueError:
                address = None
            loopback = (address is not None and address.is_loopback) or host == "localhost"
            if (
                parsed.scheme != "http"
                or not loopback
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in {"", "/"}
                or port not in (None, 80, 11434)
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Local Ollama must use an HTTP loopback URL on port 80 or 11434 without a path or credentials.",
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


def _setup_readiness() -> dict[str, object]:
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
        registry = configured_workflow_registry()
        for item in registry.list_workflows():
            workflow_id = str(item.get("id") or "")
            version = item.get("published_version")
            if not workflow_id or not isinstance(version, int):
                continue
            published = registry.get_published(workflow_id, version)
            if published is None:
                continue
            runs = _run_snapshot()
            if any(
                run.execution_mode == "synthetic_test"
                and run.workflow_id == workflow_id
                and run.workflow_version == version
                and run.workflow_content_hash == published.content_hash
                and run.status == "awaiting_human"
                for run in runs.values()
            ):
                workflow_ready = True
                break
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        workflow_ready = False
    checks.append({
        "id": "published_workflow_test",
        "label_key": "Published workflow test",
        "ready": workflow_ready,
        "detail_key": "A synthetic run passed for the current published workflow version." if workflow_ready else "Run a synthetic test for the current published workflow version.",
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
    retention_days: int = Query(ge=1, le=3650),
) -> dict[str, object]:
    """Return aggregate-only preview counts for a proposed content policy."""
    store = STATE_STORE or configured_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Local state storage is not ready.")
    try:
        return store.preview_content_retention(retention_days, datetime.now(UTC))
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
        )
    except RetentionPolicyVersionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Retention policy could not be saved.") from exc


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
    elif provider == "ollama-local":
        parsed = urlsplit(base_url)
        host = (parsed.hostname or "").casefold()
        try:
            try:
                address = ipaddress.ip_address(host) if host else None
            except ValueError:
                address = None
            port = parsed.port
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Local Ollama endpoint URL is invalid.") from exc
        loopback = (address is not None and address.is_loopback) or host == "localhost"
        if (
            parsed.scheme != "http"
            or not loopback
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or port not in (None, 80, 11434)
        ):
            raise HTTPException(
                status_code=422,
                detail="Local Ollama must use an HTTP loopback URL on port 80 or 11434 without a path or credentials.",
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
        "ALLOW_EXTERNAL_TICKET_INFERENCE": str(bool(consent)).lower(),
        "MODEL_CONSENT_SCOPE": target_scope,
    }
    if api_key or (saved_key and target_scope == saved_key_scope and not settings.clear_model_api_key):
        values["MODEL_API_KEY_SCOPE"] = target_scope
    return values, api_key, settings.clear_model_api_key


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
async def save_setup(settings: SetupRequest) -> dict[str, object]:
    """Verify an optional Jira connection, then save local operator settings."""
    for env_name, submitted in (
        ("JSM_API_TOKEN", settings.jira_api_token),
        ("SERVICENOW_CLIENT_SECRET", settings.servicenow_client_secret),
        ("CONFLUENCE_API_TOKEN", settings.confluence_api_token),
        ("MODEL_API_KEY", settings.model_api_key),
    ):
        if submitted.strip() and secret_source_kind(env_name) in {"file", "conflict"}:
            raise HTTPException(
                status_code=409,
                detail="This credential is managed by deployment configuration; update it there and restart the runner.",
            )
    if settings.clear_model_api_key and secret_source_kind("MODEL_API_KEY") in {
        "file",
        "conflict",
    }:
        raise HTTPException(
            status_code=409,
            detail="This credential is managed by deployment configuration; update it there and restart the runner.",
        )
    retention_changed = (
        settings.private_run_checkpoint_retention_hours
        != _private_run_checkpoint_retention_hours()
    )
    model_env_values, model_api_key, remove_model_api_key = _validated_model_setup(settings)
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
        and os.getenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", "").strip()
    ):
        try:
            heartbeat_config = RunnerHeartbeatConfig.from_values(
                os.getenv("SUPPORT_CONTROL_PLANE_API_URL", ""),
                os.getenv("SUPPORT_RUNNER_ID", ""),
                os.getenv("SUPPORT_CONTROL_PLANE_RUNNER_TOKEN", ""),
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
            (check for check in _setup_readiness()["checks"] if check["id"] == "published_workflow_test"),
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
    try:
        async with SETUP_WRITE_LOCK:
            if retention_changed:
                try:
                    store = STATE_STORE or configured_store()
                    store.update_private_run_checkpoint_retention(
                        settings.private_run_checkpoint_retention_hours
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=503,
                        detail=(
                            "Settings were not saved because private checkpoint retention "
                            "could not be updated. Retry after storage is available."
                        ),
                    ) from exc
            _persist_local_setup(
                env_values,
                settings.jira_api_token.strip(),
                remove_api_token=(
                    not any(jira_fields)
                    and secret_source_kind("JSM_API_TOKEN") != "file"
                ),
                model_api_key=model_api_key,
                remove_model_api_key=remove_model_api_key,
                confluence_api_token=confluence_token,
                remove_confluence_api_token=(
                    knowledge_provider != "confluence"
                    and secret_source_kind("CONFLUENCE_API_TOKEN") != "file"
                ),
                runner_heartbeat_token=settings.runner_heartbeat_token.strip(),
                remove_runner_heartbeat_token=settings.clear_runner_heartbeat_token,
                servicenow_client_secret=servicenow_secret,
                remove_servicenow_client_secret=(
                    not bool(servicenow_config)
                    and secret_source_kind("SERVICENOW_CLIENT_SECRET") != "file"
                ),
            )
    except (OSError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Local setup could not be saved. Check that the project folder is writable.") from exc

    if settings.clear_runner_heartbeat_token:
        RUNNER_HEARTBEAT_STATE.update(initial_heartbeat_state())
    elif settings.runner_heartbeat_token.strip() and heartbeat_config is not None:
        await heartbeat_once(heartbeat_config, RUNNER_HEARTBEAT_STATE)

    return {
        "saved": True,
        "jira_connected": bool(any(jira_fields) and token),
        "jira_queue_sample_count": queue_sample_count,
        "servicenow_connected": bool(servicenow_config),
        "knowledge": knowledge_status(),
        "confluence_connection": "configured_not_checked" if knowledge_provider == "confluence" else "not_selected",
        "model_provider": model_env_values.get("MODEL_PROVIDER", ProviderConfig.from_env().provider),
        "model_name": model_env_values.get("MODEL_NAME", ProviderConfig.from_env().model),
        "max_model_calls_per_day": ProviderConfig.from_env().max_calls_per_day,
        "private_run_checkpoint_retention_hours": _private_run_checkpoint_retention_hours(),
        "workspace_model_usage": _workspace_model_usage_status(ProviderConfig.from_env().max_calls_per_day),
        "runner_heartbeat": dict(RUNNER_HEARTBEAT_STATE),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
        "runner_audit_outbox": _runner_audit_outbox_counts(),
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
        "knowledge": knowledge_status(),
        "jira_monitor": {
            **_load_jira_monitor_status(),
            "interval_seconds": _monitor_interval_seconds(),
        },
        "runner_heartbeat": dict(RUNNER_HEARTBEAT_STATE),
        "runner_audit_dispatch": dict(RUNNER_AUDIT_DISPATCH_STATE),
    }


@app.post("/api/itsm/sync", response_model=list[CaseRecord])
async def sync_itsm_queue() -> list[CaseRecord]:
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="Jira sync is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    config = JiraConfig.from_env()
    try:
        async with JIRA_MONITOR_LOCK:
            remote_cases = await create_itsm_adapter("jira-service-management", config).list_queue_cases()
    except ITSMConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ITSMRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    for case in remote_cases:
        CASES[case.id] = case.model_copy(
            update={
                "tags": sorted(set(case.tags) | JIRA_LOCAL_TAGS.get(case.id, set()))
            }
        )
        _save_case(CASES[case.id])
    return remote_cases


@app.post("/api/servicenow/sync", response_model=list[CaseRecord])
async def sync_servicenow_queue() -> list[CaseRecord]:
    if _private_local_mode_enabled():
        raise HTTPException(
            status_code=403,
            detail="ServiceNow sync is disabled while PRIVATE_LOCAL_MODE is active.",
        )
    config = ServiceNowConfig.from_env()
    try:
        remote_cases = await ServiceNowAdapter(config).list_queue_cases()
    except ServiceNowConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ServiceNowRequestError as exc:
        raise HTTPException(status_code=502, detail=f"ServiceNow queue read failed: {exc}") from exc
    for case in remote_cases:
        CASES[case.id] = case
        _save_case(case)
    return remote_cases


@app.get("/api/cases", response_model=list[CaseRecord])
async def list_cases() -> list[CaseRecord]:
    return list(_case_snapshot().values())


@app.get("/api/metrics", response_model=WorkspaceMetrics)
async def workspace_metrics() -> WorkspaceMetrics:
    cases = _case_snapshot()
    runs = list(_run_snapshot().values())
    elapsed_seconds = [run.elapsed_ms / 1000 for run in runs]
    return WorkspaceMetrics(
        open_cases=sum(
            case.status.strip().lower() not in {"closed", "resolved", "done"}
            for case in cases.values()
        ),
        total_cases=len(cases),
        workflow_runs=len(runs),
        live_model_runs=sum(run.provider_mode == "live" for run in runs),
        live_model_calls=sum(
            run.model_calls for run in runs if run.provider_mode == "live"
        ),
        drafts_passing_gate=sum(run.score >= 9 for run in runs),
        reviewer_approved_runs=sum(run.status == "approved" for run in runs),
        reviewer_edited_runs=sum(run.human_edited for run in runs),
        reviewer_rejected_runs=sum(run.status == "rejected" for run in runs),
        public_replies_published=sum(run.ticket_comment_published for run in runs),
        median_triage_seconds=(
            round(float(median(elapsed_seconds)), 1) if elapsed_seconds else None
        ),
    )


@app.get("/api/product-signals")
async def product_signals() -> list[dict[str, object]]:
    """Group repeated model-inferred triage categories for human product review."""
    latest_runs: dict[str, WorkflowResult] = {}
    cases = _case_snapshot()
    for run in _run_snapshot().values():
        if run.status != "failed":
            latest_runs[run.case_id] = run

    grouped: dict[str, list[dict[str, object]]] = {}
    for case_id, run in latest_runs.items():
        category = run.category.strip()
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
                "confidence": run.confidence,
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
async def create_case(request: IntakeRequest) -> CaseRecord:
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
    CASES[case_id] = case
    _save_case(case)
    return case


@app.post("/api/workflows", response_model=WorkflowResult, status_code=201)
async def start_workflow(request: RunRequest) -> WorkflowResult:
    async with _workflow_lock(request.case_id):
        return await _start_workflow_locked(request)


@app.post(
    "/api/v1/workflows/{workflow_id}/runs",
    response_model=WorkflowResult,
    status_code=201,
)
async def start_published_workflow(
    workflow_id: str, request: PublishedWorkflowRunRequest
) -> WorkflowResult:
    if request.execution_mode == "synthetic_test" and request.include_model_council:
        raise HTTPException(
            status_code=422,
            detail="Synthetic workflow tests use only the deterministic demo provider and cannot call model-council providers.",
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
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if claim["state"] == "completed":
            cached = RUNS.get(str(claim["run_id"])) or store.load_runs().get(str(claim["run_id"]))
            if cached is None:
                raise HTTPException(status_code=409, detail="The completed idempotent run is missing from local storage.")
            RUNS[cached.id] = cached
            return cached
        if claim["state"] == "in_progress":
            raise HTTPException(status_code=409, detail="This idempotency key already has a run in progress.")
        try:
            return await _start_workflow_locked(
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
) -> WorkflowResult:
    case = _load_active_case(request.case_id)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if execution_plan is not None and execution_plan.synthetic_test:
        if case.source != "demo":
            raise HTTPException(
                status_code=422,
                detail="Synthetic workflow tests can only use local synthetic tickets.",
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
            CASES[case.id] = case
            _save_case(case)
        except (ITSMConfigurationError, ServiceNowConfigurationError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ITSMRequestError, ServiceNowRequestError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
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
    try:
        result = await run_workflow(
            case,
            config,
            request.candidate_count,
            request.include_model_council,
            source_snapshot_hash=source_snapshot_hash,
            agent_role=execution_plan.agent_role if execution_plan else None,
            agent_instructions=execution_plan.agent_instructions if execution_plan else None,
            agent_routes=(
                {
                    route.support_level: (route.role, route.instructions)
                    for route in execution_plan.agent_routes
                }
                if execution_plan and execution_plan.agent_routes
                else None
            ),
            run_id=execution_run_id,
            stage_callback=stage_callback,
            resume_checkpoint=resume_checkpoint,
            resume_binding_fingerprint=execution_binding_fingerprint,
            synthetic_test=bool(execution_plan and execution_plan.synthetic_test),
            normalize_ticket=bool(execution_plan and execution_plan.normalize_ticket),
            initial_model_calls=execution_model_calls,
            reserve_model_call=reserve_model_call,
        )
    except KnowledgeConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KnowledgeRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except WorkspaceModelCallQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    RUNS[result.id] = result
    if execution_plan is not None:
        result.workflow_id = execution_plan.workflow_id
        result.workflow_version = execution_plan.version
        result.workflow_content_hash = execution_plan.content_hash
        workflow_node_ids = execution_plan.node_ids
        if execution_plan.agent_routes:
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
    _save_run(
        result,
        audit_event=(
            result.id,
            result.case_id,
            "workflow.started",
            {
                "to_status": result.status,
                "score": result.score,
            },
        ),
        execution_claim=execution_claim,
    )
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
        RUNS[run_id] = reconciled_result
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
            await _recheck_external_write_authorization(
                runner_auth_config, runner_session_token
            )
        RUNS[run_id] = result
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
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="This run already has a different Jira reply attempt.") from exc
    if reply_claim["state"] == "published":
        result.ticket_comment_published = True
        result.ticket_comment_id = str(reply_claim.get("comment_id") or "") or None
        result.ticket_comment_outcome = "published"
        store.save_run(result)
        RUNS[run_id] = result
        return {
            "published": True,
            "comment_id": result.ticket_comment_id,
            "public": True,
        }
    if reply_claim["state"] != "acquired" or result.ticket_comment_outcome == "unknown":
        result.ticket_comment_outcome = "unknown"
        RUNS[run_id] = store.load_run(run_id) or result
        raise HTTPException(
            status_code=409,
            detail="A Jira reply attempt already exists for this run. Check the ticket manually before taking further action.",
        )
    # The claim, unresolved run projection, and publish.attempted event were
    # committed together before the external request. A crash after this point
    # is recoverable through the manual reconciliation path without retrying Jira.
    result = attempt_result
    RUNS[run_id] = result

    def persist_unconfirmed_publish_outcome(
        event_type: str, outcome: str
    ) -> dict[str, object] | None:
        result.ticket_comment_outcome = outcome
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
        if recorded:
            RUNS[run_id] = result
            return None
        current = store.load_run(run_id)
        if current is not None and current.ticket_comment_published:
            RUNS[run_id] = current
            return {
                "published": True,
                "comment_id": current.ticket_comment_id,
                "public": True,
            }
        if current is not None:
            RUNS[run_id] = current
        raise HTTPException(
            status_code=409,
            detail="Another worker updated this Jira publish outcome. Refresh the run before continuing.",
        )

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
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "Jira confirmed the reply, but the runner could not persist that confirmation. "
                "Inspect the ticket manually; automatic retry is blocked."
            ),
        ) from exc
    RUNS[run_id] = published_result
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
async def latest_workflow(case_id: str) -> WorkflowResult:
    runs = _run_snapshot()
    result = next(
        (item for item in reversed(list(runs.values())) if item.case_id == case_id),
        None,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="No workflow run for this case")
    return result


@app.get("/api/workflows/{run_id}/events")
async def workflow_run_events(run_id: str) -> list[dict[str, object]]:
    """Read metadata-only local audit events; no ticket or draft text is returned."""
    if run_id not in _run_snapshot():
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if STATE_STORE is None:
        return []
    return STATE_STORE.list_run_events(run_id)


@app.get("/api/workflows/{run_id}/execution-steps")
async def workflow_execution_steps(run_id: str) -> list[dict[str, object]]:
    """Return content-free per-attempt stage checkpoints for local recovery inspection."""
    if STATE_STORE is None:
        raise HTTPException(status_code=503, detail="Local run storage is not ready.")
    return STATE_STORE.list_execution_steps(run_id)


@app.post("/api/workflows/{run_id}/decision", response_model=WorkflowResult)
async def decide(
    run_id: str, request: DecisionRequest, http_request: Request
) -> WorkflowResult:
    lock = DECISION_LOCKS.setdefault(run_id, asyncio.Lock())
    async with lock:
        return await _decide_locked(
            run_id, request, actor_metadata=_audit_actor_metadata(http_request)
        )


async def _decide_locked(
    run_id: str,
    request: DecisionRequest,
    *,
    actor_metadata: dict[str, object] | None = None,
) -> WorkflowResult:
    result = STATE_STORE.load_run(run_id) if STATE_STORE is not None else RUNS.get(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    review_claim_owner: str | None = None
    if STATE_STORE is not None:
        claim_state, reconciled_run = STATE_STORE.reconcile_model_review_claim(
            run_id, datetime.now(UTC)
        )
        if reconciled_run is not None:
            result = reconciled_run
        if claim_state == "active":
            RUNS[run_id] = result
            raise HTTPException(
                status_code=409,
                detail="A human edit review is already running for this workflow. Reload the run when it finishes.",
            )
    RUNS[run_id] = result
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
            except WorkspaceModelCallQuotaExceeded as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            if not claimed:
                latest = STATE_STORE.load_run(run_id)
                if latest is not None:
                    RUNS[run_id] = latest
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
            except WorkspaceModelCallQuotaExceeded as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
        starting_model_calls = result.model_calls
        review_call_counter = [starting_model_calls]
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
    if not saved:
        latest = STATE_STORE.load_run(run_id) if STATE_STORE is not None else None
        if latest is not None:
            RUNS[run_id] = latest
        raise HTTPException(
            status_code=409,
            detail="Another reviewer changed this run first. Reload the latest run before deciding.",
        )
    RUNS[run_id] = result
    return result


FRONTEND_BUILD_DIR = Path(__file__).resolve().parent / "static"
if FRONTEND_BUILD_DIR.is_dir() and (FRONTEND_BUILD_DIR / "index.html").is_file():
    app.mount(
        "/",
        StaticFiles(directory=FRONTEND_BUILD_DIR, html=True),
        name="frontend",
    )
