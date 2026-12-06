"""Local durable state for the single-process support workflow prototype."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .schemas import (
    CasePage,
    CaseRecord,
    WorkflowResult,
    WorkflowRunPage,
    _trusted_utc_timestamp,
)
from .secret_sources import SecretSourceError, read_secret_from_env

RunEventType = Literal[
    "workflow.started",
    "draft.edited",
    "model.review_failed",
    "model.review_unknown",
    "decision.approved",
    "decision.rejected",
    "publish.attempted",
    "publish.succeeded",
    "publish.failed",
    "publish.unknown",
    "publish.simulated",
]
RunStatus = Literal["awaiting_human", "approved", "edited", "rejected", "failed"]
PublishOutcome = Literal["not_started", "published", "unknown", "failed", "simulated"]
AuditActorRole = Literal["Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"]
ConfigurationAuditScope = Literal[
    "jira", "servicenow", "knowledge", "model", "triage", "runner", "retention",
    "review.device.bootstrapped", "review.device.enrollment_requested",
    "review.device.approved", "review.device.revoked",
]


def _retention_terminal_at(
    run: WorkflowResult, existing: datetime | None = None
) -> datetime | None:
    """Return a durable deletion clock only for outcomes known to be terminal."""
    if run.ticket_comment_outcome in {"unknown", "failed"}:
        return None
    if run.ticket_comment_published and run.ticket_comment_outcome == "published":
        return existing or datetime.now(UTC)
    if run.status == "rejected" and run.ticket_comment_outcome == "not_started":
        return existing or datetime.now(UTC)
    if run.status == "failed" and run.ticket_comment_outcome == "not_started":
        return existing or datetime.now(UTC)
    return None


def _runner_audit_hash_key() -> bytes | None:
    try:
        raw_key = read_secret_from_env("SUPPORT_RUNNER_AUDIT_HASH_KEY")
    except SecretSourceError as exc:
        raise ValueError("SUPPORT_RUNNER_AUDIT_HASH_KEY source is invalid.") from exc
    if not raw_key:
        return None
    key = raw_key.encode("utf-8")
    if len(key) < 32:
        raise ValueError("SUPPORT_RUNNER_AUDIT_HASH_KEY must contain at least 32 UTF-8 bytes.")
    return key


def runner_case_reference(key: bytes, workspace_id: str, case_id: str) -> str:
    """Create a stable, workspace-scoped reference for runner audit metadata."""
    if len(key) < 32:
        raise ValueError("Runner audit hash key must contain at least 32 bytes.")
    digest = hmac.new(
        key,
        b"support-workflow-runner-case:v1:"
        + workspace_id.encode("ascii")
        + b":"
        + case_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"case:v1:{digest}"


def runner_run_reference(key: bytes, workspace_id: str, run_id: str) -> str:
    """Create a stable, workspace-scoped reference for run purge tombstones."""
    if len(key) < 32:
        raise ValueError("Runner audit hash key must contain at least 32 bytes.")
    digest = hmac.new(
        key,
        b"support-workflow-runner-run:v1:"
        + workspace_id.encode("ascii")
        + b":"
        + run_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"run:v1:{digest}"


def _content_purge_key_check(key: bytes, workspace_id: str) -> str:
    """Bind purge tombstones to the stable workspace key without storing the key."""
    return hmac.new(
        key,
        b"support-workflow-content-purge-key:v1:" + workspace_id.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


class ContentPurgeRestoreBlocked(RuntimeError):
    """A purged case must not be silently restored by a later source sync."""


def _insert_case_purge_tombstone(
    connection: Any,
    *,
    workspace_id: str,
    case_id: str,
    key: bytes,
    policy_version: int,
    purged_at: datetime,
    placeholder: str,
) -> str:
    """Persist a workspace-keyed, content-free case tombstone in the active transaction."""
    if policy_version < 1:
        raise ValueError("A content-purge tombstone requires a positive policy version.")
    if purged_at.tzinfo is None or purged_at.utcoffset() is None:
        raise ValueError("A content-purge timestamp must include a timezone.")
    case_ref = runner_case_reference(key, workspace_id, case_id)
    key_check = _content_purge_key_check(key, workspace_id)
    existing = connection.execute(
        "SELECT key_check FROM content_purge_tombstones "
        f"WHERE workspace_id={placeholder} LIMIT 1",
        (workspace_id,),
    ).fetchone()
    if existing is not None and not hmac.compare_digest(
        str(existing["key_check"]), key_check
    ):
        raise ContentPurgeRestoreBlocked(
            "The runner's audit key changed after content purge; a new tombstone cannot be recorded."
        )
    connection.execute(
        "INSERT INTO content_purge_tombstones "
        "(workspace_id,case_ref,key_check,policy_version,purged_at) "
        f"VALUES ({placeholder},{placeholder},{placeholder},{placeholder},{placeholder}) "
        "ON CONFLICT DO NOTHING",
        (
            workspace_id,
            case_ref,
            key_check,
            policy_version,
            purged_at.astimezone(UTC)
            if placeholder == "%s"
            else purged_at.astimezone(UTC).isoformat(),
        ),
    )
    return case_ref


def _ensure_case_not_purged(
    connection: Any, workspace_id: str, case_id: str, placeholder: str
) -> None:
    """Fail closed when an upsert would restore content covered by a tombstone."""
    query = (
        "SELECT key_check FROM content_purge_tombstones "
        f"WHERE workspace_id={placeholder} LIMIT 1"
    )
    key_row = connection.execute(query, (workspace_id,)).fetchone()
    if key_row is None:
        return
    key = _runner_audit_hash_key()
    if key is None:
        raise ContentPurgeRestoreBlocked(
            "The runner's stable audit key is required to preserve content-purge tombstones."
        )
    saved_check = str(key_row["key_check"])
    if not hmac.compare_digest(saved_check, _content_purge_key_check(key, workspace_id)):
        raise ContentPurgeRestoreBlocked(
            "The runner's audit key changed after content purge; case restoration is blocked."
        )
    case_ref = runner_case_reference(key, workspace_id, case_id)
    tombstone_query = (
        "SELECT 1 FROM content_purge_tombstones "
        f"WHERE workspace_id={placeholder} AND case_ref={placeholder}"
    )
    if connection.execute(tombstone_query, (workspace_id, case_ref)).fetchone() is not None:
        raise ContentPurgeRestoreBlocked(
            "This case's local content was purged and cannot be restored by synchronization."
        )


def _insert_run_purge_tombstone(
    connection: Any,
    *,
    workspace_id: str,
    run_id: str,
    key: bytes,
    policy_version: int,
    purged_at: datetime,
    placeholder: str,
) -> str:
    """Persist a workspace-keyed, content-free run tombstone in the active transaction."""
    if policy_version < 1:
        raise ValueError("A content-purge tombstone requires a positive policy version.")
    if purged_at.tzinfo is None or purged_at.utcoffset() is None:
        raise ValueError("A content-purge timestamp must include a timezone.")
    run_ref = runner_run_reference(key, workspace_id, run_id)
    key_check = _content_purge_key_check(key, workspace_id)
    for table in ("content_purge_tombstones", "content_purge_run_tombstones"):
        existing = connection.execute(
            f"SELECT key_check FROM {table} WHERE workspace_id={placeholder} LIMIT 1",
            (workspace_id,),
        ).fetchone()
        if existing is not None and not hmac.compare_digest(
            str(existing["key_check"]), key_check
        ):
            raise ContentPurgeRestoreBlocked(
                "The runner's audit key changed after content purge; a new tombstone cannot be recorded."
            )
    connection.execute(
        "INSERT INTO content_purge_run_tombstones "
        "(workspace_id,run_ref,key_check,policy_version,purged_at) "
        f"VALUES ({placeholder},{placeholder},{placeholder},{placeholder},{placeholder}) "
        "ON CONFLICT DO NOTHING",
        (
            workspace_id,
            run_ref,
            key_check,
            policy_version,
            purged_at.astimezone(UTC)
            if placeholder == "%s"
            else purged_at.astimezone(UTC).isoformat(),
        ),
    )
    return run_ref


def _ensure_run_not_purged(
    connection: Any, workspace_id: str, run_id: str, placeholder: str
) -> None:
    """Fail closed when a write would restore or mutate a purged run."""
    query = (
        "SELECT key_check FROM content_purge_run_tombstones "
        f"WHERE workspace_id={placeholder} LIMIT 1"
    )
    key_row = connection.execute(query, (workspace_id,)).fetchone()
    if key_row is None:
        return
    key = _runner_audit_hash_key()
    if key is None:
        raise ContentPurgeRestoreBlocked(
            "The runner's stable audit key is required to preserve content-purge tombstones."
        )
    saved_check = str(key_row["key_check"])
    if not hmac.compare_digest(saved_check, _content_purge_key_check(key, workspace_id)):
        raise ContentPurgeRestoreBlocked(
            "The runner's audit key changed after content purge; run restoration is blocked."
        )
    run_ref = runner_run_reference(key, workspace_id, run_id)
    tombstone_query = (
        "SELECT 1 FROM content_purge_run_tombstones "
        f"WHERE workspace_id={placeholder} AND run_ref={placeholder}"
    )
    if connection.execute(tombstone_query, (workspace_id, run_ref)).fetchone() is not None:
        raise ContentPurgeRestoreBlocked(
            "This run's local content was purged and cannot be restored."
        )


def _purged_case_ids_in_tx(
    connection: Any, workspace_id: str, case_ids: list[str], placeholder: str
) -> set[str]:
    """Return any IDs from ``case_ids`` covered by a content-purge tombstone."""
    unique_ids = list(dict.fromkeys(case_id for case_id in case_ids if case_id))
    if not unique_ids:
        return set()
    key_row = connection.execute(
        f"SELECT key_check FROM content_purge_tombstones WHERE workspace_id={placeholder} LIMIT 1",
        (workspace_id,),
    ).fetchone()
    if key_row is None:
        return set()
    key = _runner_audit_hash_key()
    if key is None:
        raise ContentPurgeRestoreBlocked(
            "The runner's stable audit key is required to preserve content-purge tombstones."
        )
    saved_check = str(key_row["key_check"])
    if not hmac.compare_digest(saved_check, _content_purge_key_check(key, workspace_id)):
        raise ContentPurgeRestoreBlocked(
            "The runner's audit key changed after content purge; case restoration is blocked."
        )
    ref_to_case_id = {
        runner_case_reference(key, workspace_id, case_id): case_id
        for case_id in unique_ids
    }
    if placeholder == "%s":
        rows = connection.execute(
            "SELECT case_ref FROM content_purge_tombstones WHERE workspace_id=%s AND case_ref=ANY(%s)",
            (workspace_id, list(ref_to_case_id)),
        ).fetchall()
    else:
        placeholders = ",".join("?" for _ in ref_to_case_id)
        rows = connection.execute(
            f"SELECT case_ref FROM content_purge_tombstones WHERE workspace_id=? AND case_ref IN ({placeholders})",
            (workspace_id, *ref_to_case_id),
        ).fetchall()
    return {ref_to_case_id[str(row["case_ref"])] for row in rows if str(row["case_ref"]) in ref_to_case_id}


@dataclass(frozen=True, slots=True)
class RetentionClassification:
    preview: dict[str, object]
    eligible_case_ids: frozenset[str]
    eligible_run_ids: frozenset[str]


def _retention_preview_from_metadata(
    *,
    cases: list[dict[str, object]],
    runs: list[dict[str, object]],
    protected_run_ids: set[str],
    active_case_ids: set[str],
    audited_case_ids: set[str],
    pseudonymous_audit_refs_without_key: bool = False,
    claim_protected_case_ids: set[str] | None = None,
    retention_days: int,
    now: datetime,
) -> RetentionClassification:
    if not 1 <= retention_days <= 3650:
        raise ValueError("Content retention must be from 1 to 3650 days.")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Retention preview time must include a timezone.")
    current = now.astimezone(UTC)
    cutoff = current - timedelta(days=retention_days)
    run_counts = {"eligible": 0, "protected": 0, "unclassifiable": 0}
    run_reasons: dict[str, int] = {}
    run_state: dict[str, str] = {}
    case_runs: dict[str, list[str]] = {}
    eligible_run_ids: set[str] = set()
    eligible_case_ids: set[str] = set()
    protected_cases = claim_protected_case_ids or set()

    def bump(counts: dict[str, int], reasons: dict[str, int], kind: str, reason: str) -> None:
        counts[kind] += 1
        reasons[reason] = reasons.get(reason, 0) + 1

    for row in runs:
        run_id = str(row.get("id") or "")
        case_id = str(row.get("case_id") or "")
        status = row.get("status")
        outcome = row.get("ticket_comment_outcome")
        published_value = row.get("ticket_comment_published")
        is_published = published_value is True or published_value == 1 or published_value == "true"
        terminal_at = _trusted_utc_timestamp(row.get("terminal_at"))
        if case_id:
            case_runs.setdefault(case_id, []).append(run_id)

        if not run_id:
            kind, reason = "unclassifiable", "run_state_missing_or_invalid"
        elif status in {"received", "running", "in_progress", "pending"}:
            kind, reason = "protected", "active_or_recoverable_run_state"
        elif status not in {"awaiting_human", "approved", "edited", "rejected", "failed"}:
            kind, reason = "unclassifiable", "run_state_missing_or_invalid"
        elif outcome == "unknown":
            kind, reason = "protected", "publication_outcome_unknown"
        elif outcome == "failed":
            kind, reason = "protected", "publication_failure_needs_reconciliation"
        elif is_published and outcome == "published":
            if terminal_at is None:
                kind, reason = "unclassifiable", "confirmed_publication_missing_terminal_time"
            elif terminal_at > cutoff:
                kind, reason = "protected", "retention_window_not_elapsed"
            elif run_id in protected_run_ids:
                kind, reason = "protected", "active_or_recoverable_run_state"
            elif case_id in active_case_ids:
                kind, reason = "protected", "auto_triage_active_or_retryable"
            elif pseudonymous_audit_refs_without_key:
                kind, reason = "protected", "audit_reference_key_unavailable"
            else:
                kind, reason = "eligible", "confirmed_publication_older_than_cutoff"
        elif status in {"rejected", "failed"} and outcome == "not_started":
            if terminal_at is None:
                kind, reason = "unclassifiable", "terminal_run_missing_terminal_time"
            elif terminal_at > cutoff:
                kind, reason = "protected", "retention_window_not_elapsed"
            elif run_id in protected_run_ids:
                kind, reason = "protected", "active_or_recoverable_run_state"
            elif case_id in active_case_ids:
                kind, reason = "protected", "auto_triage_active_or_retryable"
            elif pseudonymous_audit_refs_without_key:
                kind, reason = "protected", "audit_reference_key_unavailable"
            else:
                kind, reason = "eligible", "terminal_run_older_than_cutoff"
        elif (outcome == "published" and not is_published) or (
            outcome not in {"not_started", "published", None}
        ):
            kind, reason = "unclassifiable", "publication_state_invalid"
        else:
            kind, reason = "protected", "human_decision_or_publication_pending"
        run_state[run_id] = kind
        if kind == "eligible":
            eligible_run_ids.add(run_id)
        bump(run_counts, run_reasons, kind, reason)

    case_counts = {"eligible": 0, "protected": 0, "unclassifiable": 0}
    case_reasons: dict[str, int] = {}
    terminal_case_states = {"resolved", "closed", "done", "completed", "cancelled", "canceled"}
    active_case_states = {
        "new", "open", "in progress", "work in progress", "pending", "on hold",
        "waiting", "awaiting customer", "awaiting support", "assigned", "active", "reopened",
    }
    for row in cases:
        case_id = str(row.get("id") or "")
        source_status = str(row.get("status") or "").strip().casefold()
        closed_at = _trusted_utc_timestamp(row.get("closed_at"))
        if not case_id:
            kind, reason = "unclassifiable", "ticket_identity_missing"
        elif source_status in active_case_states:
            kind, reason = "protected", "source_ticket_not_closed"
        elif source_status not in terminal_case_states:
            kind, reason = "unclassifiable", "source_ticket_state_unrecognized"
        elif closed_at is None:
            kind, reason = "unclassifiable", "trusted_source_closure_time_missing"
        elif closed_at > cutoff:
            kind, reason = "protected", "retention_window_not_elapsed"
        elif case_id in active_case_ids:
            kind, reason = "protected", "auto_triage_active_or_retryable"
        elif case_id in protected_cases:
            kind, reason = "protected", "active_or_recoverable_run_state"
        elif pseudonymous_audit_refs_without_key:
            kind, reason = "protected", "audit_reference_key_unavailable"
        elif case_id in audited_case_ids:
            kind, reason = "protected", "audit_reference_needs_pseudonymization"
        else:
            linked_runs = case_runs.get(case_id, [])
            linked_state = [run_state.get(run_id, "unclassifiable") for run_id in linked_runs]
            if "unclassifiable" in linked_state:
                kind, reason = "unclassifiable", "linked_run_state_unclassifiable"
            elif any(state != "eligible" for state in linked_state):
                kind, reason = "protected", "linked_run_not_yet_eligible"
            else:
                kind, reason = "eligible", "closed_ticket_older_than_cutoff"
        if kind == "eligible":
            eligible_case_ids.add(case_id)
        bump(case_counts, case_reasons, kind, reason)

    return RetentionClassification(
        preview={
            "preview_only": True,
            "scope": "ticket_and_run_payloads",
            "retention_days": retention_days,
            "as_of": current.isoformat(),
            "cutoff_at": cutoff.isoformat(),
            "tickets": {**case_counts, "reasons": case_reasons},
            "runs": {**run_counts, "reasons": run_reasons},
        },
        eligible_case_ids=frozenset(eligible_case_ids),
        eligible_run_ids=frozenset(eligible_run_ids),
    )
_PRIVATE_CHECKPOINT_FIELDS = frozenset(
    {
        "schema_version",
        "stage_id",
        "binding_fingerprint",
        "source_snapshot_hash",
        "model_calls",
        "category",
        "urgency",
        "confidence",
        "support_level",
        "support_route_reason",
        "evidence",
        "work_lanes",
        "stages",
    }
)
_PRIVATE_DESIGN_CHECKPOINT_FIELDS = _PRIVATE_CHECKPOINT_FIELDS | frozenset(
    {
        "council_options",
        "council_judge_complete",
        "plan",
        "plan_reviews",
        "plan_revision_count",
        "plan_score",
        "rounds",
    }
)
_PRIVATE_REVIEW_CHECKPOINT_FIELDS = _PRIVATE_DESIGN_CHECKPOINT_FIELDS | frozenset(
    {
        "reviewer_findings",
        "draft",
        "verifier_findings",
        "score",
        "revision_count",
        "candidate_count",
        "elapsed_ms",
        "started_at",
    }
)
_PRIVATE_USAGE_CHECKPOINT_FIELDS = frozenset(
    {
        "model_input_tokens",
        "model_output_tokens",
        "model_usage_unreported_attempts",
    }
)


def _serialize_private_checkpoint(payload: dict[str, object] | None) -> str | None:
    if payload is None:
        return None
    schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
    expected_fields = (
        _PRIVATE_CHECKPOINT_FIELDS
        if isinstance(payload, dict) and payload.get("stage_id") == "investigation-lanes"
        else _PRIVATE_DESIGN_CHECKPOINT_FIELDS
        if isinstance(payload, dict) and payload.get("stage_id") == "design"
        else _PRIVATE_REVIEW_CHECKPOINT_FIELDS
    )
    if schema_version == 2:
        expected_fields = expected_fields | _PRIVATE_USAGE_CHECKPOINT_FIELDS
    if (
        not isinstance(payload, dict)
        or set(payload) != expected_fields
        or schema_version not in {1, 2}
        or payload.get("stage_id") not in {"investigation-lanes", "design", "human"}
        or not isinstance(payload.get("binding_fingerprint"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", str(payload["binding_fingerprint"]))
        or not isinstance(payload.get("source_snapshot_hash"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", str(payload["source_snapshot_hash"]))
        or schema_version == 2
        and any(
            not isinstance(payload.get(field), int)
            or isinstance(payload.get(field), bool)
            or not 0 <= int(payload[field]) <= limit
            for field, limit in (
                ("model_input_tokens", 100_000_000),
                ("model_output_tokens", 100_000_000),
                ("model_usage_unreported_attempts", 40),
            )
        )
    ):
        raise ValueError("Private workflow checkpoint is invalid.")
    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Private workflow checkpoint is not JSON serializable.") from exc
    if len(serialized.encode("utf-8")) > 512_000:
        raise ValueError("Private workflow checkpoint exceeds the size limit.")
    return serialized


class RunEventInput(BaseModel):
    """Strict, metadata-only input accepted by the local run audit log."""

    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())

    from_status: RunStatus | None = None
    to_status: RunStatus | None = None
    decision_version: int | None = Field(default=None, ge=0)
    score: float | None = Field(default=None, ge=0, le=10)
    outcome: PublishOutcome | None = None
    model_calls_delta: int | None = Field(default=None, ge=0, le=40)
    actor_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    actor_role: AuditActorRole | None = None


class RunAuditEvent(BaseModel):
    """JSON-safe view of one append-only local run event."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    sequence: int
    event_id: str
    run_id: str
    case_id: str
    event_type: RunEventType
    occurred_at: str
    from_status: RunStatus | None = None
    to_status: RunStatus | None = None
    decision_version: int | None = None
    score: float | None = None
    outcome: PublishOutcome | None = None
    model_calls_delta: int | None = None
    actor_id: str | None = None
    actor_role: AuditActorRole | None = None


class ConfigurationAuditEvent(BaseModel):
    """Secret-free record of a saved runner-configuration change."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    occurred_at: str
    changed_scopes: list[ConfigurationAuditScope] = Field(min_length=1, max_length=7)
    actor_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    actor_role: AuditActorRole | None = None


_SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _manual_itsm_sync_task_id(provider_id: str) -> str:
    task_ids = {
        "jira-service-management": "jira-queue",
        "servicenow": "servicenow-queue",
    }
    try:
        return task_ids[provider_id]
    except KeyError as exc:
        raise ValueError("provider_id is not supported for manual queue synchronization.") from exc
_SAFE_NODE_EVENT_REASON = re.compile(r"^[a-z_]{1,60}$")
_WORKFLOW_NODE_EVENT_STATUSES = frozenset(
    {"pending", "running", "completed", "skipped", "failed"}
)
_SAFE_CONTROL_PLANE_ID = re.compile(r"^[a-f0-9]{32}$")


def encode_run_page_cursor(started_at: str | None, run_id: str) -> str:
    if started_at is not None and (
        not isinstance(started_at, str)
        or not started_at
        or len(started_at) > 64
        or any(ord(char) < 32 for char in started_at)
        or _trusted_utc_timestamp(started_at) is None
    ):
        raise ValueError("Run page timestamp is invalid.")
    if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
        raise ValueError("Run page identifier is invalid.")
    payload = json.dumps(
        {"v": 1, "started_at": started_at, "run_id": run_id},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_run_page_cursor(cursor: str) -> tuple[str | None, str]:
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 256:
        raise ValueError("Run page cursor is invalid.")
    try:
        encoded = cursor.encode("ascii")
        padding = b"=" * ((4 - len(encoded) % 4) % 4)
        payload = base64.b64decode(encoded + padding, altchars=b"-_", validate=True)
        value = json.loads(payload)
    except (
        UnicodeEncodeError,
        UnicodeDecodeError,
        binascii.Error,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError("Run page cursor is invalid.") from exc
    if not isinstance(value, dict) or set(value) != {"v", "started_at", "run_id"}:
        raise ValueError("Run page cursor is invalid.")
    if type(value["v"]) is not int or value["v"] != 1:
        raise ValueError("Run page cursor version is unsupported.")
    started_at = value["started_at"]
    run_id = value["run_id"]
    if started_at is not None and (
        not isinstance(started_at, str)
        or not started_at
        or len(started_at) > 64
        or any(ord(char) < 32 for char in started_at)
        or _trusted_utc_timestamp(started_at) is None
    ):
        raise ValueError("Run page cursor is invalid.")
    if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
        raise ValueError("Run page cursor is invalid.")
    if encode_run_page_cursor(started_at, run_id) != cursor:
        raise ValueError("Run page cursor is not canonical.")
    return started_at, run_id
LOCAL_WORKSPACE_ID = "0" * 32
DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT = 500
MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE = 30


def _validate_workflow_node_event(
    *,
    run_id: str,
    attempt: int,
    sequence: int,
    node_id: str,
    node_type: str,
    status: str,
    reason_code: str | None,
    output_size_bytes: int | None,
    output_sha256: str | None,
    recorded_at: datetime,
) -> datetime:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be a short stable identifier.")
    if not isinstance(node_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", node_id):
        raise ValueError("node_id must be a short stable identifier.")
    if not isinstance(node_type, str) or node_type not in {
        "ticket.trigger", "ticket.normalize", "support.triage", "knowledge.search",
        "ai.agent", "review.verify", "review.human_approval", "itsm.publish",
    }:
        raise ValueError("node_type is unsupported.")
    if attempt < 1 or sequence < 0 or status not in _WORKFLOW_NODE_EVENT_STATUSES:
        raise ValueError("Workflow node event counters or status are invalid.")
    if reason_code is not None and not _SAFE_NODE_EVENT_REASON.fullmatch(reason_code):
        raise ValueError("Workflow node event reason code is invalid.")
    if output_size_bytes is not None and (
        type(output_size_bytes) is not int or output_size_bytes < 0
    ):
        raise ValueError("Workflow node output size is invalid.")
    if output_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", output_sha256):
        raise ValueError("Workflow node output fingerprint is invalid.")
    if (output_size_bytes is None) != (output_sha256 is None):
        raise ValueError("Workflow node output size and fingerprint must be supplied together.")
    if not isinstance(recorded_at, datetime) or recorded_at.tzinfo is None:
        raise ValueError("Workflow node event time must include a timezone.")
    return recorded_at.astimezone(UTC)


@dataclass(frozen=True)
class RunMetricsSnapshot:
    """Aggregate run counters read without materializing ticket or draft payloads."""

    workflow_runs: int
    live_model_runs: int
    live_model_calls: int
    live_model_input_tokens: int
    live_model_output_tokens: int
    live_model_usage_unreported_attempts: int
    drafts_passing_gate: int
    reviewer_approved_runs: int
    reviewer_edited_runs: int
    reviewer_rejected_runs: int
    public_replies_published: int
    median_triage_ms: float | None


@dataclass(frozen=True)
class ProductSignalCandidate:
    """Small, content-free projection for product trend summaries."""

    case_id: str
    category: str
    confidence: float


@dataclass(frozen=True)
class CaseMetricsSnapshot:
    total_cases: int
    open_cases: int


def _case_matches_query(case: CaseRecord, query: str | None) -> bool:
    normalized = (query or "").strip().lower()
    if not normalized:
        return True
    haystack = " ".join((case.id, case.title, case.requester, *case.tags)).lower()
    return normalized in haystack


class WorkspaceModelCallQuotaExceeded(RuntimeError):
    """Raised before a model request when the workspace's UTC-day budget is spent."""


class ReviewEnvelopeRateLimitExceeded(RuntimeError):
    """Raised before connector reads when a trusted device exceeds its review limit."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("The private review request rate limit was reached.")
        self.retry_after_seconds = max(1, retry_after_seconds)


def review_envelope_retry_after(oldest_created_at: datetime | str, now: datetime) -> int:
    oldest = (
        datetime.fromisoformat(oldest_created_at)
        if isinstance(oldest_created_at, str)
        else oldest_created_at
    ).astimezone(UTC)
    retry_at = oldest + timedelta(minutes=1)
    return max(1, int((retry_at - now.astimezone(UTC)).total_seconds()) + 1)


class RetentionPolicyVersionConflict(RuntimeError):
    """Raised when an owner edits a policy version that has since changed."""


@runtime_checkable
class WorkflowStateStore(Protocol):
    """Persistence contract consumed by the local workflow runtime.

    Implementations must make each method's documented state transition
    durable before returning. LocalStore is the default; PostgresStore is an
    opt-in customer-runner backend selected with SUPPORT_WORKFLOW_DATABASE_URL.
    """

    def check_ready(self) -> None: ...
    def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None: ...
    def load_cases(self) -> dict[str, CaseRecord]: ...
    def load_cases_by_ids(self, case_ids: list[str]) -> dict[str, CaseRecord]: ...
    def load_cases_page(
        self, *, limit: int, after_id: str | None = None, query: str | None = None,
        fallback_cases: list[CaseRecord] | None = None,
    ) -> CasePage: ...
    def load_case_metrics_snapshot(
        self, fallback_cases: list[CaseRecord] | None = None
    ) -> CaseMetricsSnapshot: ...
    def load_case(self, case_id: str) -> CaseRecord | None: ...
    def load_runs(self) -> dict[str, WorkflowResult]: ...
    def load_runs_page(
        self, *, limit: int, after_started_at: str | None = None,
        after_id: str | None = None, case_id: str | None = None,
    ) -> WorkflowRunPage: ...
    def load_run_metrics_snapshot(self) -> RunMetricsSnapshot: ...
    def has_run_for_case(self, case_id: str) -> bool: ...
    def has_ready_synthetic_workflow_run(
        self, workflow_id: str, workflow_version: int, content_hash: str
    ) -> bool: ...
    def load_latest_product_signal_candidates(self) -> list[ProductSignalCandidate]: ...
    def load_run(self, run_id: str) -> WorkflowResult | None: ...
    def load_latest_run_for_case(self, case_id: str) -> WorkflowResult | None: ...
    def save_case(self, case: CaseRecord) -> None: ...
    def update_jira_triage_tag(
        self, case_id: str, tag: str, enabled: bool, *, fallback_case: CaseRecord | None = None
    ) -> CaseRecord | None: ...
    def preview_content_retention(
        self, retention_days: int, now: datetime
    ) -> dict[str, object]: ...
    def retention_metadata_report(self) -> dict[str, object]: ...
    def load_content_retention_policy(self) -> dict[str, object]: ...
    def save_content_retention_policy(
        self, *, retention_days: int | None, expected_version: int,
        updated_at: datetime, updated_by: str | None,
        enabled: bool = False,
        enforcement: Literal["preview_only", "enforce"] = "preview_only",
    ) -> dict[str, object]: ...
    def load_content_retention_policy_events(self, limit: int = 50) -> list[dict[str, object]]: ...
    def purge_expired_content(
        self,
        *,
        now: datetime,
        expected_policy_version: int | None = None,
        actor_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]: ...
    def load_content_purge_events(self, limit: int = 50) -> list[dict[str, object]]: ...
    def is_case_purged(self, case_id: str) -> bool: ...
    def purged_case_ids(self, case_ids: list[str]) -> set[str]: ...
    def claim_auto_triage(
        self, *, case_id: str, lease_owner: str, now: datetime,
        max_attempts: int = 3, lease_seconds: int = 900,
    ) -> dict[str, object]: ...
    def renew_auto_triage(
        self, *, case_id: str, lease_owner: str, now: datetime,
        lease_seconds: int = 900,
    ) -> bool: ...
    def release_auto_triage(
        self, *, case_id: str, lease_owner: str, now: datetime,
        completed: bool, max_attempts: int = 3, defer_for_quota: bool = False,
    ) -> bool: ...
    def claim_jira_monitor_cycle(
        self, *, lease_owner: str, now: datetime, interval_seconds: int,
        lease_seconds: int = 120,
    ) -> dict[str, object]: ...
    def claim_manual_itsm_sync(
        self, *, provider_id: str, lease_owner: str, now: datetime,
        lease_seconds: int = 120,
    ) -> dict[str, object]: ...
    def renew_manual_itsm_sync(
        self, *, provider_id: str, lease_owner: str, now: datetime,
        lease_seconds: int = 120,
    ) -> bool: ...
    def release_manual_itsm_sync(
        self, *, provider_id: str, lease_owner: str,
    ) -> bool: ...
    def claim_periodic_task(
        self, *, task_id: str, lease_owner: str, now: datetime,
        interval_seconds: int, lease_seconds: int = 30,
    ) -> dict[str, object]: ...
    def renew_jira_monitor_cycle(
        self, *, lease_owner: str, now: datetime, lease_seconds: int = 120,
    ) -> bool: ...
    def finish_jira_monitor_cycle(
        self, *, lease_owner: str, now: datetime, interval_seconds: int,
    ) -> bool: ...
    def finish_periodic_task(
        self, *, task_id: str, lease_owner: str, now: datetime,
        interval_seconds: int,
    ) -> bool: ...
    def save_run(
        self,
        run: WorkflowResult,
        *,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
        execution_claim: tuple[str, str] | None = None,
        expected_status: str | None = None,
        expected_approval_version: int | None = None,
        expected_ticket_comment_outcome: str | None = None,
        model_review_claim: tuple[str, int] | None = None,
        auto_triage_claim: tuple[str, str] | None = None,
    ) -> bool: ...
    def claim_model_review(
        self,
        *, run_id: str, expected_approval_version: int, reserved_calls: int,
        max_calls: int, lease_owner: str, now: datetime, lease_seconds: int = 900,
        max_daily_calls: int = DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    ) -> bool: ...
    def reconcile_model_review_claim(
        self, run_id: str, now: datetime
    ) -> tuple[str, WorkflowResult | None]: ...
    def claim_published_run(
        self,
        *,
        idempotency_key: str,
        proposed_run_id: str,
        case_id: str,
        workflow_id: str,
        workflow_version: int,
        workflow_content_hash: str,
        request_fingerprint: str,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 300,
    ) -> dict[str, object]: ...
    def reserve_published_run_model_call(
        self, *, idempotency_key: str, lease_owner: str, attempt: int,
        max_calls: int, now: datetime,
        max_daily_calls: int = DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    ) -> int: ...
    def fail_published_run_claim(
        self, idempotency_key: str, lease_owner: str, now: datetime
    ) -> None: ...
    def renew_published_run_claim(
        self, idempotency_key: str, lease_owner: str, now: datetime,
        *, lease_seconds: int = 3600,
    ) -> bool: ...
    def checkpoint_published_run_step(
        self,
        *,
        idempotency_key: str,
        lease_owner: str,
        run_id: str,
        attempt: int,
        ordinal: int,
        stage_id: str,
        status: str,
        elapsed_ms: int,
        recorded_at: datetime,
        lease_seconds: int = 3600,
        private_checkpoint: dict[str, object] | None = None,
        private_checkpoint_retention_hours: int = 24,
    ) -> bool: ...
    def load_published_run_checkpoint(
        self,
        run_id: str,
        *,
        binding_fingerprint: str,
        source_snapshot_hash: str,
        now: datetime,
    ) -> dict[str, object] | None: ...
    def delete_expired_private_run_checkpoints(self, now: datetime) -> int: ...
    def update_private_run_checkpoint_retention(self, retention_hours: int) -> int: ...
    def claim_ticket_reply(
        self,
        *,
        run_id: str,
        case_id: str,
        request_fingerprint: str,
        now: datetime,
        run: WorkflowResult | None = None,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
    ) -> dict[str, object]: ...
    def get_ticket_reply_claim(
        self, *, run_id: str, case_id: str, request_fingerprint: str
    ) -> dict[str, object] | None: ...
    def complete_ticket_reply(
        self,
        *,
        run_id: str,
        request_fingerprint: str,
        comment_id: str,
        run: WorkflowResult | None = None,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
    ) -> None: ...
    def record_execution_step(
        self,
        *,
        run_id: str,
        attempt: int,
        ordinal: int,
        stage_id: str,
        status: str,
        elapsed_ms: int,
        recorded_at: datetime | None = None,
    ) -> None: ...
    def list_execution_steps(self, run_id: str) -> list[dict[str, object]]: ...
    def record_workflow_node_event(
        self, *, run_id: str, attempt: int, sequence: int, node_id: str,
        node_type: str, status: str, reason_code: str | None,
        output_size_bytes: int | None, output_sha256: str | None,
        recorded_at: datetime,
    ) -> None: ...
    def checkpoint_published_run_node_event(
        self, *, idempotency_key: str, lease_owner: str, run_id: str,
        attempt: int, sequence: int, node_id: str, node_type: str,
        status: str, reason_code: str | None, output_size_bytes: int | None,
        output_sha256: str | None, recorded_at: datetime,
        lease_seconds: int = 3600,
    ) -> bool: ...
    def checkpoint_published_run_node_events(
        self, *, idempotency_key: str, lease_owner: str,
        events: list[dict[str, object]], lease_seconds: int = 3600,
    ) -> bool: ...
    def list_workflow_node_events(self, run_id: str) -> list[dict[str, object]]: ...
    def append_run_event(
        self, run_id: str, case_id: str, event_type: str,
        metadata: dict[str, object] | None = None,
    ) -> dict[str, object]: ...
    def record_synthetic_publication(
        self, run_id: str, case_id: str, decision_version: int,
        actor_metadata: dict[str, object] | None = None,
    ) -> dict[str, object]: ...
    def list_run_events(self, run_id: str) -> list[dict[str, object]]: ...
    def load_monitor_state(self) -> dict[str, object]: ...
    def save_monitor_state(self, state: dict[str, object]) -> None: ...
    def save_monitor_status(self, status: dict[str, object]) -> None: ...
    def load_runner_status(self, status_id: str) -> dict[str, object]: ...
    def save_runner_status(self, status_id: str, status: dict[str, object]) -> None: ...
    def claim_run_event_outbox(
        self, *, lease_owner: str, now: datetime, limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[dict[str, object]]: ...
    def acknowledge_run_event_outbox(
        self, event_id: str, lease_token: str, now: datetime
    ) -> bool: ...
    def release_run_event_outbox(
        self, event_id: str, lease_token: str, *, now: datetime,
        available_at: datetime, error_code: str | None = None,
        pause_authorization: bool = False,
    ) -> bool: ...
    def resume_authorization_blocked_run_event_outbox(self, now: datetime) -> int: ...
    def run_event_outbox_counts(self) -> dict[str, int]: ...
    def reserve_workspace_model_calls(self, *, count: int, limit: int, now: datetime) -> int: ...
    def workspace_model_calls_today(self, now: datetime) -> int: ...
    def save_setup_validation(self, check_type: str, fingerprint: str, checked_at: datetime) -> None: ...
    def append_configuration_audit_event(
        self, changed_scopes: list[str], actor_metadata: dict[str, object] | None = None,
        occurred_at: datetime | None = None, retention_hours: int | None = None,
    ) -> dict[str, object]: ...
    def list_configuration_audit_events(self, limit: int = 20) -> list[dict[str, object]]: ...
    def create_review_device_bootstrap_token(
        self, *, runner_id: str, token: str, created_at: datetime, expires_at: datetime
    ) -> None: ...
    def bootstrap_review_device(
        self, *, runner_id: str, token: str, member_id: str, device_id: str,
        request_id: str, ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]: ...
    def enroll_review_device(
        self, *, runner_id: str, member_id: str, device_id: str, request_id: str,
        ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]: ...
    def get_review_device(
        self, *, runner_id: str, device_id: str
    ) -> dict[str, object] | None: ...
    def list_review_devices(
        self, *, runner_id: str, member_id: str | None = None
    ) -> list[dict[str, object]]: ...
    def approve_review_device(
        self, *, runner_id: str, device_id: str, request_id: str,
        approver_device_id: str, approver_member_id: str, approver_role: str, now: datetime,
    ) -> dict[str, object]: ...
    def revoke_review_device(
        self, *, runner_id: str, device_id: str, actor_member_id: str,
        actor_role: str, now: datetime,
    ) -> dict[str, object]: ...
    def claim_review_envelope_request(
        self, *, runner_id: str, member_id: str, device_id: str, run_id: str, request_id: str,
        approval_version: int, source_snapshot_hash: str, expires_at: datetime, now: datetime,
    ) -> bool: ...
    def load_setup_validation(self, check_type: str) -> dict[str, object] | None: ...
    def clear_setup_validation(self, check_type: str) -> None: ...
    def save_model_draft_validation(self, fingerprint: str, checked_at: datetime) -> None: ...
    def load_model_draft_validation(self) -> dict[str, object] | None: ...
    def clear_model_draft_validation(self) -> None: ...


class LocalStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.workspace_id = LOCAL_WORKSPACE_ID
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._migrate_and_create_schema(connection)
            connection.execute(
                "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND expires_at<=?",
                (self.workspace_id, datetime.now(UTC).isoformat()),
            )
            connection.commit()

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')}

    @staticmethod
    def _reserve_workspace_model_calls_in_transaction(
        connection: sqlite3.Connection,
        *,
        workspace_id: str,
        count: int,
        limit: int,
        now: datetime,
    ) -> int:
        if not 1 <= count <= 40 or not 1 <= limit <= 10_000:
            raise ValueError("Workspace model-call quota values are invalid.")
        usage_day = now.astimezone(UTC).date().isoformat()
        retention_cutoff = (now.astimezone(UTC).date() - timedelta(days=90)).isoformat()
        connection.execute(
            "DELETE FROM workspace_model_usage WHERE workspace_id=? AND usage_day<?",
            (workspace_id, retention_cutoff),
        )
        row = connection.execute(
            "SELECT calls_reserved FROM workspace_model_usage WHERE workspace_id=? AND usage_day=?",
            (workspace_id, usage_day),
        ).fetchone()
        reserved = int(row[0]) if row is not None else 0
        if reserved + count > limit:
            raise WorkspaceModelCallQuotaExceeded(
                "Workspace stopped at its configured daily model-call limit. The limit resets at 00:00 UTC."
            )
        connection.execute(
            "INSERT INTO workspace_model_usage(workspace_id,usage_day,calls_reserved) VALUES (?,?,?) "
            "ON CONFLICT(workspace_id,usage_day) DO UPDATE SET calls_reserved=excluded.calls_reserved",
            (workspace_id, usage_day, reserved + count),
        )
        return reserved + count

    @classmethod
    def _migrate_and_create_schema(cls, connection: sqlite3.Connection) -> None:
        tables = (
            "cases", "runner_identity", "runs", "published_run_claims", "auto_triage_claims", "monitor_cycle_claims",
            "model_review_claims", "workflow_execution_steps", "workflow_node_events", "private_run_checkpoints",
            "run_events", "run_event_outbox", "monitor_state", "ticket_reply_claims", "setup_validation_checks", "setup_model_validation_drafts", "workspace_model_usage", "content_retention_policies", "content_retention_policy_events", "content_purge_tombstones", "content_purge_run_tombstones", "content_purge_events", "configuration_audit_events",
            "review_devices", "review_device_bootstrap_tokens", "review_envelope_requests",
        )
        legacy: set[str] = set()
        legacy_workspace_id: str | None = None
        migrate_published_call_budget = False
        if cls._table_exists(connection, "runner_identity"):
            identity_columns = cls._table_columns(connection, "runner_identity")
            if "singleton" in identity_columns:
                old_identity = connection.execute(
                    "SELECT workspace_id FROM runner_identity WHERE singleton=1"
                ).fetchone()
                if old_identity is not None and _SAFE_CONTROL_PLANE_ID.fullmatch(
                    str(old_identity[0])
                ):
                    legacy_workspace_id = str(old_identity[0])
                legacy.add("runner_identity")

        for table in tables:
            if not cls._table_exists(connection, table):
                continue
            columns = cls._table_columns(connection, table)
            if table == "published_run_claims" and "model_calls_reserved" not in columns:
                migrate_published_call_budget = True
            if table != "runner_identity" and "workspace_id" not in columns:
                legacy.add(table)

        for table in legacy:
            indexes = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                (table,),
            ).fetchall()
            for index in indexes:
                connection.execute(f'DROP INDEX IF EXISTS "{index[0]}"')
            connection.execute(f'ALTER TABLE "{table}" RENAME TO "legacy_{table}"')

        statements = (
            "CREATE TABLE IF NOT EXISTS cases (workspace_id TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, source_created_at TEXT, source_updated_at TEXT, closed_at TEXT, PRIMARY KEY(workspace_id,id))",
            "CREATE TABLE IF NOT EXISTS runner_identity (workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL, PRIMARY KEY(workspace_id,runner_id))",
            "CREATE TABLE IF NOT EXISTS runs (workspace_id TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, started_at TEXT, terminal_at TEXT, PRIMARY KEY(workspace_id,id))",
            """CREATE TABLE IF NOT EXISTS published_run_claims (
                workspace_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, run_id TEXT NOT NULL,
                case_id TEXT NOT NULL, workflow_id TEXT NOT NULL, workflow_version INTEGER NOT NULL,
                workflow_content_hash TEXT NOT NULL, request_fingerprint TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL CHECK(state IN ('running','completed','failed')),
                lease_owner TEXT, lease_until TEXT, attempt INTEGER NOT NULL,
                model_calls_reserved INTEGER NOT NULL DEFAULT 0 CHECK(model_calls_reserved>=0),
                updated_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,idempotency_key), UNIQUE(workspace_id,run_id))""",
            """CREATE TABLE IF NOT EXISTS model_review_claims (
                workspace_id TEXT NOT NULL, run_id TEXT NOT NULL, lease_owner TEXT NOT NULL,
                approval_version INTEGER NOT NULL, reserved_calls INTEGER NOT NULL CHECK(reserved_calls>=0),
                lease_until TEXT NOT NULL, PRIMARY KEY(workspace_id,run_id))""",
            """CREATE TABLE IF NOT EXISTS workflow_execution_steps (
                workspace_id TEXT NOT NULL, run_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                ordinal INTEGER NOT NULL, stage_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('complete','review','warning','pending','failed')),
                elapsed_ms INTEGER NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,run_id,attempt,ordinal))""",
            """CREATE TABLE IF NOT EXISTS workflow_node_events (
                workspace_id TEXT NOT NULL, run_id TEXT NOT NULL, attempt INTEGER NOT NULL CHECK(attempt>0),
                sequence INTEGER NOT NULL CHECK(sequence>=0), node_id TEXT NOT NULL, node_type TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','running','completed','skipped','failed')),
                reason_code TEXT, output_size_bytes INTEGER CHECK(output_size_bytes IS NULL OR output_size_bytes>=0),
                output_sha256 TEXT, recorded_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,run_id,attempt,sequence))""",
            """CREATE TABLE IF NOT EXISTS private_run_checkpoints (
                workspace_id TEXT NOT NULL, run_id TEXT NOT NULL, stage_id TEXT NOT NULL,
                binding_fingerprint TEXT NOT NULL, source_snapshot_hash TEXT NOT NULL,
                payload TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,run_id))""",
            """CREATE TABLE IF NOT EXISTS run_events (
                workspace_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL,
                run_id TEXT NOT NULL, case_id TEXT NOT NULL,
                case_ref_version INTEGER NOT NULL DEFAULT 0 CHECK(case_ref_version IN (0,1)), event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL, from_status TEXT, to_status TEXT,
                decision_version INTEGER, score REAL, outcome TEXT, model_calls_delta INTEGER,
                actor_id TEXT, actor_role TEXT, PRIMARY KEY(workspace_id,sequence),
                UNIQUE(workspace_id,event_id))""",
            """CREATE TABLE IF NOT EXISTS run_event_outbox (
                workspace_id TEXT NOT NULL, event_id TEXT NOT NULL, state TEXT NOT NULL
                CHECK(state IN ('pending','leased','delivered')), attempts INTEGER NOT NULL DEFAULT 0
                CHECK(attempts>=0), available_at TEXT NOT NULL, lease_owner TEXT, lease_token TEXT,
                lease_until TEXT, delivered_at TEXT, last_error_code TEXT,
                authorization_paused INTEGER NOT NULL DEFAULT 0 CHECK(authorization_paused IN (0,1)),
                PRIMARY KEY(workspace_id,event_id))""",
            "CREATE TABLE IF NOT EXISTS monitor_state (workspace_id TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(workspace_id,id))",
            "CREATE TABLE IF NOT EXISTS setup_validation_checks (workspace_id TEXT NOT NULL, check_type TEXT NOT NULL CHECK(check_type IN ('jira','confluence','model','servicenow')), fingerprint TEXT NOT NULL, checked_at TEXT NOT NULL, PRIMARY KEY(workspace_id,check_type))",
            "CREATE TABLE IF NOT EXISTS setup_model_validation_drafts (workspace_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, checked_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS workspace_model_usage (workspace_id TEXT NOT NULL, usage_day TEXT NOT NULL, calls_reserved INTEGER NOT NULL CHECK(calls_reserved>=0), PRIMARY KEY(workspace_id,usage_day))",
            "CREATE TABLE IF NOT EXISTS content_retention_policies (workspace_id TEXT PRIMARY KEY, retention_days INTEGER CHECK(retention_days IS NULL OR retention_days BETWEEN 1 AND 3650), enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)), enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce')), version INTEGER NOT NULL CHECK(version>=1), updated_at TEXT NOT NULL, updated_by TEXT)",
            "CREATE TABLE IF NOT EXISTS content_retention_policy_events (workspace_id TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>=1), retention_days INTEGER CHECK(retention_days IS NULL OR retention_days BETWEEN 1 AND 3650), enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)), enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce')), occurred_at TEXT NOT NULL, actor_id TEXT, PRIMARY KEY(workspace_id,version))",
            "CREATE TABLE IF NOT EXISTS content_purge_tombstones (workspace_id TEXT NOT NULL, case_ref TEXT NOT NULL, key_check TEXT NOT NULL, policy_version INTEGER NOT NULL CHECK(policy_version>=1), purged_at TEXT NOT NULL, PRIMARY KEY(workspace_id,case_ref))",
            "CREATE TABLE IF NOT EXISTS content_purge_run_tombstones (workspace_id TEXT NOT NULL, run_ref TEXT NOT NULL, key_check TEXT NOT NULL, policy_version INTEGER NOT NULL CHECK(policy_version>=1), purged_at TEXT NOT NULL, PRIMARY KEY(workspace_id,run_ref))",
            "CREATE TABLE IF NOT EXISTS content_purge_events (workspace_id TEXT NOT NULL, purge_id TEXT NOT NULL, policy_version INTEGER NOT NULL CHECK(policy_version>=1), retention_days INTEGER NOT NULL CHECK(retention_days BETWEEN 1 AND 3650), purged_at TEXT NOT NULL, actor_id TEXT, deleted_cases INTEGER NOT NULL CHECK(deleted_cases>=0), deleted_runs INTEGER NOT NULL CHECK(deleted_runs>=0), deleted_checkpoints INTEGER NOT NULL CHECK(deleted_checkpoints>=0), deleted_claims INTEGER NOT NULL CHECK(deleted_claims>=0), tombstones_written INTEGER NOT NULL CHECK(tombstones_written>=0), PRIMARY KEY(workspace_id,purge_id))",
            "CREATE INDEX IF NOT EXISTS content_purge_events_by_workspace_time ON content_purge_events(workspace_id,purged_at DESC,purge_id DESC)",
            "CREATE TABLE IF NOT EXISTS configuration_audit_events (workspace_id TEXT NOT NULL, event_id TEXT NOT NULL, occurred_at TEXT NOT NULL, changed_scopes TEXT NOT NULL, actor_id TEXT, actor_role TEXT, PRIMARY KEY(workspace_id,event_id))",
            "CREATE INDEX IF NOT EXISTS configuration_audit_by_workspace_time ON configuration_audit_events(workspace_id,occurred_at,event_id)",
            """CREATE TABLE IF NOT EXISTS review_devices (
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL, device_id TEXT NOT NULL,
                member_id TEXT NOT NULL, ecdh_public_key TEXT NOT NULL, signing_public_key TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','revoked')),
                request_id TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
                approved_by_device_id TEXT, approved_at TEXT, revoked_at TEXT,
                PRIMARY KEY(workspace_id,runner_id,device_id),
                UNIQUE(workspace_id,runner_id,request_id))""",
            """CREATE TABLE IF NOT EXISTS review_device_bootstrap_tokens (
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL, token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL, consumed_at TEXT,
                PRIMARY KEY(workspace_id,runner_id,token_hash))""",
            """CREATE TABLE IF NOT EXISTS review_envelope_requests (
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL, device_id TEXT NOT NULL,
                run_id TEXT NOT NULL, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,runner_id,device_id,request_id))""",
            "CREATE INDEX IF NOT EXISTS review_envelope_requests_expiry ON review_envelope_requests(workspace_id,expires_at)",
            "CREATE INDEX IF NOT EXISTS review_envelope_requests_by_device_time ON review_envelope_requests(workspace_id,runner_id,device_id,created_at)",
            "CREATE INDEX IF NOT EXISTS review_devices_by_member_status ON review_devices(workspace_id,runner_id,member_id,status)",
            """CREATE TABLE IF NOT EXISTS ticket_reply_claims (
                workspace_id TEXT NOT NULL, run_id TEXT NOT NULL, case_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('attempting','published')),
                attempted_at TEXT NOT NULL, comment_id TEXT, PRIMARY KEY(workspace_id,run_id))""",
            """CREATE TABLE IF NOT EXISTS auto_triage_claims (
                workspace_id TEXT NOT NULL, case_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('running','pending','completed','exhausted')),
                attempts INTEGER NOT NULL CHECK(attempts >= 0), lease_owner TEXT,
                lease_until TEXT, updated_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id,case_id))""",
            """CREATE TABLE IF NOT EXISTS monitor_cycle_claims (
                workspace_id TEXT NOT NULL, id TEXT NOT NULL,
                lease_owner TEXT, lease_until TEXT, next_poll_at TEXT,
                PRIMARY KEY(workspace_id,id))""",
            """CREATE TABLE IF NOT EXISTS workspace_scope_adoptions (
                source_workspace_id TEXT PRIMARY KEY, target_workspace_id TEXT NOT NULL,
                adopted_at TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS run_events_by_workspace_run_sequence ON run_events(workspace_id,run_id,sequence)",
            "CREATE INDEX IF NOT EXISTS run_event_outbox_pending ON run_event_outbox(workspace_id,state,available_at,lease_until)",
            "CREATE TABLE IF NOT EXISTS runtime_schema_meta (version INTEGER NOT NULL)",
        )
        for statement in statements:
            connection.execute(statement)
        for table, columns in {
            "cases": ("source_created_at", "source_updated_at", "closed_at"),
            "runs": ("started_at", "terminal_at"),
        }.items():
            existing_columns = cls._table_columns(connection, table)
            for column in columns:
                if column not in existing_columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS cases_retention_closed ON cases(workspace_id,closed_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS cases_retention_created ON cases(workspace_id,source_created_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS published_run_claims_active_case ON published_run_claims(workspace_id,case_id,lease_until) WHERE state='running'"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_retention_terminal ON runs(workspace_id,terminal_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_workspace_started_id ON runs(workspace_id,started_at DESC,id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_by_case_latest "
            "ON runs(workspace_id,json_extract(payload,'$.case_id'),started_at DESC,id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_synthetic_workflow_readiness "
            "ON runs(workspace_id,json_extract(payload,'$.workflow_id'),"
            "json_extract(payload,'$.workflow_version'),"
            "json_extract(payload,'$.workflow_content_hash'),"
            "json_extract(payload,'$.execution_mode'),json_extract(payload,'$.status'))"
        )
        if "model_calls_reserved" not in cls._table_columns(connection, "published_run_claims"):
            connection.execute(
                "ALTER TABLE published_run_claims ADD COLUMN model_calls_reserved INTEGER NOT NULL DEFAULT 0 CHECK(model_calls_reserved>=0)"
            )
        if "authorization_paused" not in cls._table_columns(connection, "run_event_outbox"):
            connection.execute(
                "ALTER TABLE run_event_outbox ADD COLUMN authorization_paused INTEGER NOT NULL DEFAULT 0"
            )
        if "case_ref_version" not in cls._table_columns(connection, "run_events"):
            connection.execute(
                "ALTER TABLE run_events ADD COLUMN case_ref_version INTEGER NOT NULL DEFAULT 0 CHECK(case_ref_version IN (0,1))"
            )
        for policy_table in ("content_retention_policies", "content_retention_policy_events"):
            policy_columns = cls._table_columns(connection, policy_table)
            if "enabled" not in policy_columns:
                connection.execute(
                    f"ALTER TABLE {policy_table} ADD COLUMN enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1))"
                )
            if "enforcement" not in policy_columns:
                connection.execute(
                    f"ALTER TABLE {policy_table} ADD COLUMN enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce'))"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS run_events_case_reference_migration ON run_events(case_ref_version,workspace_id,case_id)"
        )

        audit_hash_key = _runner_audit_hash_key()
        if audit_hash_key is not None:
            legacy_refs = connection.execute(
                "SELECT DISTINCT workspace_id,case_id FROM run_events WHERE case_ref_version=0"
            ).fetchall()
            known_case_refs_by_workspace: dict[str, set[str]] = {}
            for legacy_ref in legacy_refs:
                workspace_id = str(legacy_ref["workspace_id"])
                source_case_id = str(legacy_ref["case_id"])
                if workspace_id not in known_case_refs_by_workspace:
                    known_case_refs_by_workspace[workspace_id] = {
                        runner_case_reference(audit_hash_key, workspace_id, str(case[0]))
                        for case in connection.execute(
                            "SELECT id FROM cases WHERE workspace_id=?", (workspace_id,)
                        ).fetchall()
                    }
                known_case_refs = known_case_refs_by_workspace[workspace_id]
                if source_case_id in known_case_refs:
                    connection.execute(
                        "UPDATE run_events SET case_ref_version=1 WHERE workspace_id=? AND case_id=? AND case_ref_version=0",
                        (workspace_id, source_case_id),
                    )
                    continue
                pseudonymous_ref = runner_case_reference(
                    audit_hash_key, workspace_id, source_case_id
                )
                connection.execute(
                    "UPDATE run_events SET case_id=?,case_ref_version=1 WHERE workspace_id=? AND case_id=? AND case_ref_version=0",
                    (pseudonymous_ref, workspace_id, source_case_id),
                )

        if "runner_identity" in legacy:
            connection.execute(
                "INSERT OR IGNORE INTO runner_identity(workspace_id,runner_id) SELECT workspace_id,runner_id FROM legacy_runner_identity WHERE singleton=1"
            )
            if legacy_workspace_id is not None:
                connection.execute(
                    "INSERT OR IGNORE INTO workspace_scope_adoptions(source_workspace_id,target_workspace_id,adopted_at) VALUES (?,?,?)",
                    (LOCAL_WORKSPACE_ID, legacy_workspace_id, datetime.now(UTC).isoformat()),
                )

        scope = legacy_workspace_id or LOCAL_WORKSPACE_ID
        copy_columns = {
            "cases": ("id", "payload"),
            "runs": ("id", "payload"),
            "published_run_claims": (
                "idempotency_key", "run_id", "case_id", "workflow_id", "workflow_version",
                "workflow_content_hash", "request_fingerprint", "state", "lease_owner",
                "lease_until", "attempt", "model_calls_reserved", "updated_at",
            ),
            "model_review_claims": (
                "run_id", "lease_owner", "approval_version", "reserved_calls", "lease_until",
            ),
            "workflow_execution_steps": (
                "run_id", "attempt", "ordinal", "stage_id", "status", "elapsed_ms", "recorded_at",
            ),
            "private_run_checkpoints": (
                "run_id", "stage_id", "binding_fingerprint", "source_snapshot_hash", "payload",
                "updated_at", "expires_at",
            ),
            "run_events": (
                "sequence", "event_id", "run_id", "case_id", "event_type", "occurred_at",
                "from_status", "to_status", "decision_version", "score", "outcome",
                "model_calls_delta", "actor_id", "actor_role",
            ),
            "run_event_outbox": (
                "event_id", "state", "attempts", "available_at", "lease_owner", "lease_token",
                "lease_until", "delivered_at", "last_error_code", "authorization_paused",
            ),
            "monitor_state": ("id", "payload"),
            "ticket_reply_claims": (
                "run_id", "case_id", "request_fingerprint", "state", "attempted_at", "comment_id",
            ),
            "auto_triage_claims": (
                "case_id", "state", "attempts", "lease_owner", "lease_until", "updated_at",
            ),
            "monitor_cycle_claims": (
                "id", "lease_owner", "lease_until", "next_poll_at",
            ),
        }
        for table, columns in copy_columns.items():
            legacy_name = f"legacy_{table}"
            if table not in legacy:
                continue
            old_columns = cls._table_columns(connection, legacy_name)
            selected = [column for column in columns if column in old_columns]
            rows = connection.execute(f'SELECT {", ".join(selected)} FROM "{legacy_name}"').fetchall()
            for row in rows:
                values = dict(row)
                if table == "published_run_claims":
                    values.setdefault("request_fingerprint", "")
                    values.setdefault("model_calls_reserved", 0)
                if table == "run_event_outbox":
                    values.setdefault("lease_token", None)
                    values.setdefault("authorization_paused", 0)
                target_columns = ("workspace_id", *columns)
                sql = (
                    f'INSERT OR IGNORE INTO "{table}" '
                    f'({", ".join(target_columns)}) VALUES ({", ".join("?" for _ in target_columns)})'
                )
                connection.execute(
                    sql, (scope, *(values.get(column) for column in columns))
                )

        if migrate_published_call_budget:
            # A completed legacy run can recover its reported usage. An
            # incomplete legacy claim cannot prove total usage: work may have
            # happened after its last checkpoint. Saturate its budget so a
            # retry fails closed instead of replaying model calls for free.
            claims = connection.execute(
                "SELECT workspace_id, idempotency_key, run_id, state "
                "FROM published_run_claims"
            ).fetchall()
            for claim in claims:
                recovered_calls: list[int] = []
                checkpoint = connection.execute(
                    "SELECT payload FROM private_run_checkpoints "
                    "WHERE workspace_id=? AND run_id=?",
                    (claim["workspace_id"], claim["run_id"]),
                ).fetchone()
                if checkpoint is not None:
                    try:
                        payload = json.loads(checkpoint["payload"])
                    except (TypeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict):
                        calls = payload.get("model_calls")
                        if isinstance(calls, int) and not isinstance(calls, bool) and calls >= 0:
                            recovered_calls.append(calls)
                saved_run = connection.execute(
                    "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                    (claim["workspace_id"], claim["run_id"]),
                ).fetchone()
                if saved_run is not None:
                    try:
                        payload = json.loads(saved_run["payload"])
                    except (TypeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict):
                        calls = payload.get("model_calls")
                        if isinstance(calls, int) and not isinstance(calls, bool) and calls >= 0:
                            recovered_calls.append(calls)
                if claim["state"] != "completed":
                    calls_reserved = 40
                elif recovered_calls:
                    calls_reserved = min(40, max(recovered_calls))
                else:
                    calls_reserved = 0
                connection.execute(
                    "UPDATE published_run_claims SET model_calls_reserved=? "
                    "WHERE workspace_id=? AND idempotency_key=?",
                    (calls_reserved, claim["workspace_id"], claim["idempotency_key"]),
                )

        for table in legacy:
            connection.execute(f'DROP TABLE "legacy_{table}"')
        connection.execute("DELETE FROM runtime_schema_meta")
        connection.execute("INSERT INTO runtime_schema_meta(version) VALUES (4)")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def check_ready(self) -> None:
        """Confirm the local state database can accept a lightweight read."""
        with closing(self._connect()) as connection:
            connection.execute("SELECT 1").fetchone()

    def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None:
        """Select one workspace scope in this database for this store instance."""
        if (
            not _SAFE_CONTROL_PLANE_ID.fullmatch(workspace_id)
            or workspace_id == LOCAL_WORKSPACE_ID
            or not _SAFE_CONTROL_PLANE_ID.fullmatch(runner_id)
        ):
            raise ValueError("Workspace and runner IDs must be control-plane resource IDs.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            adoption = connection.execute(
                "SELECT target_workspace_id FROM workspace_scope_adoptions WHERE source_workspace_id=?",
                (LOCAL_WORKSPACE_ID,),
            ).fetchone()
            prior_authenticated_binding = connection.execute(
                "SELECT workspace_id FROM runner_identity WHERE workspace_id<>? ORDER BY rowid LIMIT 1",
                (LOCAL_WORKSPACE_ID,),
            ).fetchone()
            connection.execute(
                "INSERT OR IGNORE INTO runner_identity(workspace_id,runner_id) VALUES (?,?)",
                (workspace_id, runner_id),
            )
            if adoption is None:
                if prior_authenticated_binding is None:
                    for table in (
                        "cases", "runs", "published_run_claims", "model_review_claims",
                        "workflow_execution_steps", "workflow_node_events", "private_run_checkpoints", "run_events",
                        "run_event_outbox", "monitor_state", "ticket_reply_claims", "auto_triage_claims", "monitor_cycle_claims", "setup_validation_checks", "setup_model_validation_drafts", "workspace_model_usage", "configuration_audit_events",
                        "content_retention_policies", "content_retention_policy_events", "content_purge_tombstones", "content_purge_run_tombstones", "content_purge_events",
                        "review_devices", "review_device_bootstrap_tokens", "review_envelope_requests",
                    ):
                        connection.execute(
                            f'UPDATE "{table}" SET workspace_id=? WHERE workspace_id=?',
                            (workspace_id, LOCAL_WORKSPACE_ID),
                        )
                    adopted_workspace_id = workspace_id
                else:
                    adopted_workspace_id = str(prior_authenticated_binding[0])
                connection.execute(
                    "INSERT INTO workspace_scope_adoptions(source_workspace_id,target_workspace_id,adopted_at) VALUES (?,?,?)",
                    (LOCAL_WORKSPACE_ID, adopted_workspace_id, datetime.now(UTC).isoformat()),
                )
            connection.commit()
            self.workspace_id = workspace_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_periodic_task(
        self,
        *,
        task_id: str,
        lease_owner: str,
        now: datetime,
        interval_seconds: int,
        lease_seconds: int = 30,
    ) -> dict[str, object]:
        if not _SAFE_RUN_ID.fullmatch(task_id) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("task_id and lease_owner must be short stable identifiers.")
        if not 1 <= interval_seconds <= 3600 or not 1 <= lease_seconds <= 3600:
            raise ValueError("Task interval and lease limits are invalid.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        scheduled_next_poll = (now_utc + timedelta(seconds=interval_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT lease_until, next_poll_at FROM monitor_cycle_claims "
                "WHERE workspace_id=? AND id=?",
                (self.workspace_id, task_id),
            ).fetchone()
            if row is not None:
                active_until = row["lease_until"]
                if active_until is not None and active_until > now_value:
                    connection.commit()
                    return {"state": "busy", "lease_until": active_until}
                next_poll_at = row["next_poll_at"]
                if next_poll_at is not None and next_poll_at > now_value:
                    connection.commit()
                    return {"state": "not_due", "next_poll_at": next_poll_at}
                connection.execute(
                    "UPDATE monitor_cycle_claims SET lease_owner=?, lease_until=?, next_poll_at=? "
                    "WHERE workspace_id=? AND id=?",
                    (lease_owner, lease_until, scheduled_next_poll, self.workspace_id, task_id),
                )
            else:
                connection.execute(
                    "INSERT INTO monitor_cycle_claims(workspace_id,id,lease_owner,lease_until,next_poll_at) "
                    "VALUES (?,?,?,?,?)",
                    (self.workspace_id, task_id, lease_owner, lease_until, scheduled_next_poll),
                )
            connection.commit()
            return {"state": "acquired", "lease_owner": lease_owner, "lease_until": lease_until}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def finish_periodic_task(
        self,
        *,
        task_id: str,
        lease_owner: str,
        now: datetime,
        interval_seconds: int,
    ) -> bool:
        if not _SAFE_RUN_ID.fullmatch(task_id) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("task_id and lease_owner must be short stable identifiers.")
        if not 1 <= interval_seconds <= 3600:
            raise ValueError("interval_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL, next_poll_at=? "
                "WHERE workspace_id=? AND id=? AND lease_owner=?",
                (
                    (now_utc + timedelta(seconds=interval_seconds)).isoformat(),
                    self.workspace_id,
                    task_id,
                    lease_owner,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def load_cases(self) -> dict[str, CaseRecord]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, payload FROM cases WHERE workspace_id=? ORDER BY rowid",
                (self.workspace_id,),
            ).fetchall()
        return {row[0]: CaseRecord.model_validate_json(row[1]) for row in rows}

    def load_cases_by_ids(self, case_ids: list[str]) -> dict[str, CaseRecord]:
        if not case_ids:
            return {}
        unique_ids = list(dict.fromkeys(case_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"SELECT id,payload FROM cases WHERE workspace_id=? AND id IN ({placeholders})",
                (self.workspace_id, *unique_ids),
            ).fetchall()
        return {row["id"]: CaseRecord.model_validate_json(row["payload"]) for row in rows}

    def load_cases_page(
        self, *, limit: int, after_id: str | None = None, query: str | None = None,
        fallback_cases: list[CaseRecord] | None = None,
    ) -> CasePage:
        if not 1 <= limit <= 100:
            raise ValueError("Case page size must be from 1 to 100.")
        search = (query or "").strip()
        fallback_candidates = [
            case for case in (fallback_cases or [])
            if (after_id is None or case.id < after_id) and _case_matches_query(case, search)
        ]
        persisted_fallbacks = self.load_cases_by_ids(
            [case.id for case in (fallback_cases or [])]
        )
        fallback_candidates = [
            case for case in fallback_candidates if case.id not in persisted_fallbacks
        ]
        after_clause = " AND id<?" if after_id else ""
        search_clause = (
            " AND instr(lower(id || ' ' || coalesce(json_extract(payload,'$.title'),'') || ' ' "
            "|| coalesce(json_extract(payload,'$.requester'),'') || ' ' "
            "|| coalesce(json_extract(payload,'$.tags'),'')),lower(?))>0"
            if search else ""
        )
        parameters: list[object] = [self.workspace_id]
        if after_id:
            parameters.append(after_id)
        if search:
            parameters.append(search)
        parameters.append(limit + len(fallback_candidates) + 1)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id,payload FROM cases WHERE workspace_id=?"
                f"{after_clause}{search_clause} ORDER BY id DESC LIMIT ?",
                parameters,
            ).fetchall()
        candidates = [
            CaseRecord.model_validate_json(row["payload"]) for row in rows
        ] + fallback_candidates
        candidates.sort(key=lambda case: case.id, reverse=True)
        items = candidates[:limit]
        return CasePage(
            items=items,
            next_cursor=items[-1].id if len(candidates) > limit and items else None,
        )

    def load_case_metrics_snapshot(
        self, fallback_cases: list[CaseRecord] | None = None
    ) -> CaseMetricsSnapshot:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS total_cases,
                    COALESCE(SUM(CASE WHEN lower(trim(json_extract(payload,'$.status'))) NOT IN ('closed','resolved','done') THEN 1 ELSE 0 END),0) AS open_cases
                    FROM cases WHERE workspace_id=?""",
                (self.workspace_id,),
            ).fetchone()
            fallback_ids = list(dict.fromkeys(case.id for case in (fallback_cases or [])))
            if fallback_ids:
                placeholders = ",".join("?" for _ in fallback_ids)
                existing = {
                    row["id"] for row in connection.execute(
                        f"SELECT id FROM cases WHERE workspace_id=? AND id IN ({placeholders})",
                        (self.workspace_id, *fallback_ids),
                    ).fetchall()
                }
            else:
                existing = set()
        missing_fallbacks = [
            case for case in (fallback_cases or []) if case.id not in existing
        ]
        return CaseMetricsSnapshot(
            total_cases=int(row["total_cases"]) + len(missing_fallbacks),
            open_cases=int(row["open_cases"]) + sum(
                case.status.strip().lower() not in {"closed", "resolved", "done"}
                for case in missing_fallbacks
            ),
        )

    def load_case(self, case_id: str) -> CaseRecord | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=? AND id=?",
                (self.workspace_id, case_id),
            ).fetchone()
        return CaseRecord.model_validate_json(row[0]) if row is not None else None

    def load_runs(self) -> dict[str, WorkflowResult]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, payload FROM runs WHERE workspace_id=? ORDER BY rowid",
                (self.workspace_id,),
            ).fetchall()
        return {row[0]: WorkflowResult.model_validate_json(row[1]) for row in rows}

    def load_runs_page(
        self, *, limit: int, after_started_at: str | None = None,
        after_id: str | None = None, case_id: str | None = None,
    ) -> WorkflowRunPage:
        if not 1 <= limit <= 100:
            raise ValueError("Run page size must be from 1 to 100.")
        if case_id is not None and not _SAFE_CASE_ID.fullmatch(case_id):
            raise ValueError("Run page case identifier is invalid.")
        if after_id is None and after_started_at is not None:
            raise ValueError("Run page cursor is incomplete.")
        if after_id is not None and not _SAFE_RUN_ID.fullmatch(after_id):
            raise ValueError("Run page cursor identifier is invalid.")
        clauses = ["workspace_id=?"]
        parameters: list[object] = [self.workspace_id]
        if case_id is not None:
            clauses.append("json_extract(payload,'$.case_id')=?")
            parameters.append(case_id)
        if after_id is not None:
            if after_started_at is None:
                clauses.append("started_at IS NULL AND id<?")
                parameters.append(after_id)
            else:
                if len(after_started_at) > 64 or any(
                    ord(char) < 32 for char in after_started_at
                ):
                    raise ValueError("Run page cursor timestamp is invalid.")
                clauses.append(
                    "(started_at<? OR (started_at=? AND id<?) OR started_at IS NULL)"
                )
                parameters.extend((after_started_at, after_started_at, after_id))
        parameters.append(limit + 1)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id,payload,started_at FROM runs WHERE "
                + " AND ".join(clauses)
                + " ORDER BY started_at DESC,id DESC LIMIT ?",
                parameters,
            ).fetchall()
        selected = rows[:limit]
        items = [WorkflowResult.model_validate_json(row["payload"]) for row in selected]
        next_cursor = (
            encode_run_page_cursor(selected[-1]["started_at"], selected[-1]["id"])
            if len(rows) > limit and selected
            else None
        )
        return WorkflowRunPage(items=items, next_cursor=next_cursor)

    def load_run_metrics_snapshot(self) -> RunMetricsSnapshot:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS workflow_runs,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.provider_mode')='live' THEN 1 ELSE 0 END),0) AS live_model_runs,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.provider_mode')='live' THEN json_extract(payload,'$.model_calls') ELSE 0 END),0) AS live_model_calls,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.provider_mode')='live' THEN json_extract(payload,'$.model_input_tokens') ELSE 0 END),0) AS live_model_input_tokens,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.provider_mode')='live' THEN json_extract(payload,'$.model_output_tokens') ELSE 0 END),0) AS live_model_output_tokens,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.provider_mode')='live' THEN COALESCE(json_extract(payload,'$.model_usage_unreported_attempts'),MIN(COALESCE(json_extract(payload,'$.model_calls'),0),40)) ELSE 0 END),0) AS live_model_usage_unreported_attempts,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.score')>=9 THEN 1 ELSE 0 END),0) AS drafts_passing_gate,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.status')='approved' THEN 1 ELSE 0 END),0) AS reviewer_approved_runs,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.human_edited')=1 THEN 1 ELSE 0 END),0) AS reviewer_edited_runs,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.status')='rejected' THEN 1 ELSE 0 END),0) AS reviewer_rejected_runs,
                    COALESCE(SUM(CASE WHEN json_extract(payload,'$.ticket_comment_published')=1 THEN 1 ELSE 0 END),0) AS public_replies_published
                    FROM runs WHERE workspace_id=?""",
                (self.workspace_id,),
            ).fetchone()
            median_row = connection.execute(
                """WITH ordered AS (
                    SELECT CAST(json_extract(payload,'$.elapsed_ms') AS REAL) AS elapsed_ms,
                        ROW_NUMBER() OVER (ORDER BY CAST(json_extract(payload,'$.elapsed_ms') AS REAL)) AS position,
                        COUNT(*) OVER () AS total
                    FROM runs WHERE workspace_id=?
                )
                SELECT AVG(elapsed_ms) AS median_ms FROM ordered
                WHERE position IN ((total+1)/2, (total+2)/2)""",
                (self.workspace_id,),
            ).fetchone()
        metric_names = (
            "workflow_runs", "live_model_runs", "live_model_calls",
            "live_model_input_tokens", "live_model_output_tokens",
            "live_model_usage_unreported_attempts", "drafts_passing_gate",
            "reviewer_approved_runs", "reviewer_edited_runs",
            "reviewer_rejected_runs", "public_replies_published",
        )
        return RunMetricsSnapshot(
            **{name: int(row[name] or 0) for name in metric_names},
            median_triage_ms=(
                float(median_row["median_ms"])
                if median_row["median_ms"] is not None else None
            ),
        )

    def has_run_for_case(self, case_id: str) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM runs WHERE workspace_id=? "
                "AND json_extract(payload,'$.case_id')=? LIMIT 1",
                (self.workspace_id, case_id),
            ).fetchone()
        return row is not None

    def has_ready_synthetic_workflow_run(
        self, workflow_id: str, workflow_version: int, content_hash: str
    ) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM runs WHERE workspace_id=? "
                "AND json_extract(payload,'$.execution_mode')='synthetic_test' "
                "AND json_extract(payload,'$.workflow_id')=? "
                "AND json_extract(payload,'$.workflow_version')=? "
                "AND json_extract(payload,'$.workflow_content_hash')=? "
                "AND json_extract(payload,'$.status')='awaiting_human' LIMIT 1",
                (self.workspace_id, workflow_id, workflow_version, content_hash),
            ).fetchone()
        return row is not None

    def load_latest_product_signal_candidates(self) -> list[ProductSignalCandidate]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """WITH ranked AS (
                    SELECT json_extract(payload,'$.case_id') AS case_id,
                        json_extract(payload,'$.category') AS category,
                        json_extract(payload,'$.confidence') AS confidence,
                        ROW_NUMBER() OVER (
                            PARTITION BY json_extract(payload,'$.case_id')
                            ORDER BY started_at DESC NULLS LAST,id DESC
                        ) AS rank
                    FROM runs WHERE workspace_id=?
                        AND json_extract(payload,'$.status')<>'failed'
                ) SELECT case_id,category,confidence FROM ranked WHERE rank=1""",
                (self.workspace_id,),
            ).fetchall()
        return [
            ProductSignalCandidate(
                case_id=str(row["case_id"]),
                category=str(row["category"] or ""),
                confidence=float(row["confidence"] or 0),
            )
            for row in rows
        ]

    def load_run(self, run_id: str) -> WorkflowResult | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run_id),
            ).fetchone()
        return WorkflowResult.model_validate_json(row[0]) if row is not None else None

    def load_latest_run_for_case(self, case_id: str) -> WorkflowResult | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? "
                "AND json_extract(payload,'$.case_id')=? "
                "ORDER BY started_at DESC NULLS LAST,id DESC LIMIT 1",
                (self.workspace_id, case_id),
            ).fetchone()
        return WorkflowResult.model_validate_json(row[0]) if row is not None else None

    def claim_model_review(
        self,
        *,
        run_id: str,
        expected_approval_version: int,
        reserved_calls: int,
        max_calls: int,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 900,
        max_daily_calls: int = DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    ) -> bool:
        if (
            not _SAFE_RUN_ID.fullmatch(run_id)
            or not _SAFE_RUN_ID.fullmatch(lease_owner)
            or not 0 <= reserved_calls <= 4
            or not 1 <= max_calls <= 40
            or not 1 <= lease_seconds <= 3600
        ):
            raise ValueError("Model review claim values are invalid.")
        now_utc = now.astimezone(UTC)
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            run = WorkflowResult.model_validate_json(row[0])
            _ensure_case_not_purged(connection, self.workspace_id, run.case_id, "?")
            claim = connection.execute(
                "SELECT lease_owner FROM model_review_claims WHERE workspace_id=? AND run_id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            if (
                claim is not None
                or run.status != "awaiting_human"
                or run.approval_version != expected_approval_version
                or run.model_calls + reserved_calls > max_calls
            ):
                connection.rollback()
                return False
            if reserved_calls:
                self._reserve_workspace_model_calls_in_transaction(
                    connection,
                    workspace_id=self.workspace_id,
                    count=reserved_calls,
                    limit=max_daily_calls,
                    now=now_utc,
                )
            connection.execute(
                "INSERT INTO model_review_claims(workspace_id, run_id, lease_owner, approval_version, reserved_calls, lease_until) VALUES (?, ?, ?, ?, ?, ?)",
                (self.workspace_id, run_id, lease_owner, expected_approval_version, reserved_calls, lease_until),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def reconcile_model_review_claim(
        self, run_id: str, now: datetime
    ) -> tuple[str, WorkflowResult | None]:
        now_value = now.astimezone(UTC).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            run_row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            if run_row is None:
                connection.rollback()
                return "none", None
            run = WorkflowResult.model_validate_json(run_row[0])
            _ensure_case_not_purged(connection, self.workspace_id, run.case_id, "?")
            claim = connection.execute(
                "SELECT lease_owner, approval_version, reserved_calls, lease_until FROM model_review_claims WHERE workspace_id=? AND run_id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            if claim is None:
                connection.commit()
                return "none", run
            if claim["lease_until"] > now_value:
                connection.commit()
                return "active", run
            delta = int(claim["reserved_calls"])
            run.model_calls += delta
            run.model_usage_unreported_attempts = min(
                40, run.model_usage_unreported_attempts + delta
            )
            connection.execute(
                "UPDATE runs SET payload=? WHERE workspace_id=? AND id=?",
                (run.model_dump_json(), self.workspace_id, run_id),
            )
            event_input = self._validate_event_input(
                run.case_id,
                "model.review_unknown",
                {
                    "from_status": run.status,
                    "to_status": run.status,
                    "decision_version": run.approval_version,
                    "model_calls_delta": delta,
                },
            )
            self._insert_run_event(
                connection,
                run_id=run_id,
                workspace_id=self.workspace_id,
                case_id=run.case_id,
                event_type="model.review_unknown",
                metadata=event_input,
            )
            connection.execute(
                "DELETE FROM model_review_claims WHERE workspace_id=? AND run_id=? AND lease_owner=?",
                (self.workspace_id, run_id, claim["lease_owner"]),
            )
            connection.commit()
            return "expired", run
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_published_run(
        self,
        *,
        idempotency_key: str,
        proposed_run_id: str,
        case_id: str,
        workflow_id: str,
        workflow_version: int,
        workflow_content_hash: str,
        request_fingerprint: str,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 300,
    ) -> dict[str, object]:
        """Reserve one published run per case; expired workers are fenced by owner."""
        for value, label in (
            (idempotency_key, "idempotency_key"),
            (proposed_run_id, "run_id"),
            (case_id, "case_id"),
            (workflow_id, "workflow_id"),
            (lease_owner, "lease_owner"),
        ):
            if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
                raise ValueError(f"{label} must be a short stable identifier.")
        if workflow_version < 1 or not re.fullmatch(r"[a-f0-9]{64}", workflow_content_hash) or not re.fullmatch(r"[a-f0-9]{64}", request_fingerprint):
            raise ValueError("Published workflow identity is invalid.")
        if lease_seconds < 1 or lease_seconds > 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
            row = connection.execute(
                "SELECT * FROM published_run_claims WHERE workspace_id=? AND idempotency_key = ?",
                (self.workspace_id, idempotency_key),
            ).fetchone()
            binding = (case_id, workflow_id, workflow_version, workflow_content_hash)
            if row is not None:
                stored = (row["case_id"], row["workflow_id"], row["workflow_version"], row["workflow_content_hash"])
                if stored != binding or row["request_fingerprint"] != request_fingerprint:
                    raise ValueError("Idempotency key was already used for a different case, workflow, or request options.")
                if row["state"] == "completed":
                    connection.commit()
                    return {"state": "completed", "run_id": row["run_id"], "attempt": row["attempt"], "model_calls_reserved": row["model_calls_reserved"]}
                if row["state"] == "running" and row["lease_until"] and row["lease_until"] > now_value:
                    connection.commit()
                    return {"state": "in_progress", "run_id": row["run_id"], "attempt": row["attempt"], "model_calls_reserved": row["model_calls_reserved"]}
                attempt = int(row["attempt"]) + 1
                run_id = row["run_id"]
                model_calls_reserved = int(row["model_calls_reserved"])
            competing = connection.execute(
                "SELECT 1 FROM published_run_claims WHERE workspace_id=? AND case_id=? "
                "AND idempotency_key<>? AND state='running' AND lease_until>? LIMIT 1",
                (self.workspace_id, case_id, idempotency_key, now_value),
            ).fetchone()
            if competing is not None:
                connection.commit()
                return {"state": "case_in_progress"}
            if row is not None and row["state"] != "completed" and not (
                row["state"] == "running" and row["lease_until"] and row["lease_until"] > now_value
            ):
                connection.execute(
                    """UPDATE published_run_claims
                       SET state='running', lease_owner=?, lease_until=?, attempt=?, updated_at=?
                       WHERE workspace_id=? AND idempotency_key=?""",
                    (lease_owner, lease_until, attempt, now_value, self.workspace_id, idempotency_key),
                )
            elif row is None:
                attempt = 1
                run_id = proposed_run_id
                model_calls_reserved = 0
                connection.execute(
                    """INSERT INTO published_run_claims(
                        workspace_id, idempotency_key, run_id, case_id, workflow_id, workflow_version,
                        workflow_content_hash, request_fingerprint, state, lease_owner, lease_until,
                        attempt, model_calls_reserved, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)""",
                    (self.workspace_id, idempotency_key, run_id, case_id, workflow_id, workflow_version,
                     workflow_content_hash, request_fingerprint, lease_owner, lease_until, attempt,
                     model_calls_reserved, now_value),
                )
            connection.commit()
            return {"state": "acquired", "run_id": run_id, "attempt": attempt, "lease_owner": lease_owner,
                    "model_calls_reserved": model_calls_reserved}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def reserve_published_run_model_call(
        self,
        *,
        idempotency_key: str,
        lease_owner: str,
        attempt: int,
        max_calls: int,
        now: datetime,
        max_daily_calls: int = DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    ) -> int:
        """Durably reserve one logical model call before sending it to a provider."""
        if not 1 <= max_calls <= 40 or attempt < 1:
            raise ValueError("Model-call reservation limits are invalid.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT model_calls_reserved, lease_until FROM published_run_claims
                   WHERE workspace_id=? AND idempotency_key=? AND lease_owner=?
                     AND attempt=? AND state='running'""",
                (self.workspace_id, idempotency_key, lease_owner, attempt),
            ).fetchone()
            now_value = now.astimezone(UTC).isoformat()
            if row is None or not row["lease_until"] or row["lease_until"] <= now_value:
                raise ValueError("Published run execution lease was lost before model-call reservation.")
            reserved = int(row["model_calls_reserved"])
            if reserved >= max_calls:
                raise RuntimeError("Run stopped at the configured model-call limit.")
            self._reserve_workspace_model_calls_in_transaction(
                connection,
                workspace_id=self.workspace_id,
                count=1,
                limit=max_daily_calls,
                now=now,
            )
            reserved += 1
            connection.execute(
                """UPDATE published_run_claims SET model_calls_reserved=?, updated_at=?
                   WHERE workspace_id=? AND idempotency_key=? AND lease_owner=? AND attempt=? AND state='running'""",
                (reserved, now_value, self.workspace_id, idempotency_key, lease_owner, attempt),
            )
            connection.commit()
            return reserved
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def fail_published_run_claim(self, idempotency_key: str, lease_owner: str, now: datetime) -> None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE published_run_claims SET state='failed', lease_owner=NULL, lease_until=NULL, updated_at=? WHERE workspace_id=? AND idempotency_key=? AND lease_owner=? AND state='running'",
                (now.astimezone(UTC).isoformat(), self.workspace_id, idempotency_key, lease_owner),
            )
            connection.commit()

    def renew_published_run_claim(
        self, idempotency_key: str, lease_owner: str, now: datetime, *, lease_seconds: int = 3600
    ) -> bool:
        if lease_seconds < 1 or lease_seconds > 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE published_run_claims SET lease_until=?, updated_at=? WHERE workspace_id=? AND idempotency_key=? AND lease_owner=? AND state='running' AND lease_until>?",
                ((now_utc + timedelta(seconds=lease_seconds)).isoformat(), now_utc.isoformat(),
                 self.workspace_id, idempotency_key, lease_owner, now_utc.isoformat()),
            )
            connection.commit()
        return cursor.rowcount == 1

    def claim_ticket_reply(
        self,
        *,
        run_id: str,
        case_id: str,
        request_fingerprint: str,
        now: datetime,
        run: WorkflowResult | None = None,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
    ) -> dict[str, object]:
        """Atomically permit one external reply attempt for the approved draft."""
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        if not isinstance(case_id, str) or not _SAFE_CASE_ID.fullmatch(case_id):
            raise ValueError("case_id must be a short stable identifier.")
        if not isinstance(request_fingerprint, str) or not re.fullmatch(
            r"[a-f0-9]{64}", request_fingerprint
        ):
            raise ValueError("request_fingerprint must be a SHA-256 digest.")
        if (run is None) != (audit_event is None):
            raise ValueError("Publish-attempt run state and audit event must be saved together.")
        event_input: RunEventInput | None = None
        if run is not None and audit_event is not None:
            event_run_id, event_case_id, event_type, metadata = audit_event
            if (
                run.id != run_id
                or run.case_id != case_id
                or run.ticket_comment_published
                or run.ticket_comment_outcome != "unknown"
                or event_run_id != run_id
                or event_case_id != case_id
                or event_type != "publish.attempted"
            ):
                raise ValueError("Publish-attempt run state and audit event do not match the Jira reply.")
            event_input = self._validate_event_input(case_id, event_type, metadata)
        attempted_at = now.astimezone(UTC).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
                existing = connection.execute(
                    "SELECT case_id, request_fingerprint, state, comment_id FROM ticket_reply_claims WHERE workspace_id=? AND run_id=?",
                    (self.workspace_id, run_id),
                ).fetchone()
                if existing is None:
                    if run is not None and audit_event is not None and event_input is not None:
                        self._persist_ticket_reply_attempt(
                            connection,
                            run=run,
                            audit_event=audit_event,
                            event_input=event_input,
                        )
                    connection.execute(
                        """INSERT INTO ticket_reply_claims(
                               workspace_id, run_id, case_id, request_fingerprint, state, attempted_at
                           ) VALUES (?, ?, ?, ?, 'attempting', ?)""",
                        (self.workspace_id, run_id, case_id, request_fingerprint, attempted_at),
                    )
                    connection.commit()
                    return {"state": "acquired"}
                if (
                    existing["case_id"] != case_id
                    or existing["request_fingerprint"] != request_fingerprint
                ):
                    raise ValueError("This run already has a different Jira reply claim.")
                if (
                    existing["state"] != "published"
                    and run is not None
                    and audit_event is not None
                    and event_input is not None
                ):
                    self._persist_ticket_reply_attempt(
                        connection,
                        run=run,
                        audit_event=audit_event,
                        event_input=event_input,
                    )
                connection.commit()
                if existing["state"] == "published":
                    return {"state": "published", "comment_id": existing["comment_id"]}
                return {"state": "unknown"}
            except Exception:
                connection.rollback()
                raise

    def _persist_ticket_reply_attempt(
        self,
        connection: sqlite3.Connection,
        *,
        run: WorkflowResult,
        audit_event: tuple[str, str, str, dict[str, object]],
        event_input: RunEventInput,
    ) -> None:
        stored = connection.execute(
            "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
            (self.workspace_id, run.id),
        ).fetchone()
        if stored is None:
            raise ValueError("The durable workflow run required for this Jira reply is missing.")
        current = WorkflowResult.model_validate_json(stored[0])
        if (
            current.status not in {"approved", "edited"}
            or current.approval_version != run.approval_version
            or current.case_id != run.case_id
            or current.draft != run.draft
            or current.ticket_comment_published
            or current.ticket_comment_outcome not in {None, "not_started", "unknown"}
        ):
            raise ValueError("The approved Jira draft changed before its reply attempt was recorded.")
        current.ticket_comment_outcome = "unknown"
        current.terminal_at = _retention_terminal_at(current)
        started_at = _trusted_utc_timestamp(current.started_at)
        connection.execute(
            "INSERT INTO runs(workspace_id,id,payload,started_at,terminal_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload, "
            "started_at=excluded.started_at, terminal_at=excluded.terminal_at",
            (
                self.workspace_id,
                run.id,
                current.model_dump_json(),
                started_at.isoformat() if started_at else None,
                current.terminal_at.isoformat() if current.terminal_at else None,
            ),
        )
        exists = connection.execute(
            "SELECT 1 FROM run_events WHERE workspace_id=? AND run_id=? AND event_type='publish.attempted' LIMIT 1",
            (self.workspace_id, run.id),
        ).fetchone()
        if exists is None:
            self._insert_run_event(
                connection,
                workspace_id=self.workspace_id,
                run_id=run.id,
                case_id=audit_event[1],
                event_type=audit_event[2],
                metadata=event_input,
            )

    def get_ticket_reply_claim(
        self, *, run_id: str, case_id: str, request_fingerprint: str
    ) -> dict[str, object] | None:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        if not isinstance(case_id, str) or not _SAFE_CASE_ID.fullmatch(case_id):
            raise ValueError("case_id must be a short stable identifier.")
        if not isinstance(request_fingerprint, str) or not re.fullmatch(
            r"[a-f0-9]{64}", request_fingerprint
        ):
            raise ValueError("request_fingerprint must be a SHA-256 digest.")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT case_id, request_fingerprint, state, attempted_at, comment_id FROM ticket_reply_claims WHERE workspace_id=? AND run_id=?",
                (self.workspace_id, run_id),
            ).fetchone()
        if row is None:
            return None
        if row["case_id"] != case_id or row["request_fingerprint"] != request_fingerprint:
            raise ValueError("This run already has a different Jira reply claim.")
        return {
            "state": row["state"],
            "attempted_at": row["attempted_at"],
            "comment_id": row["comment_id"],
        }

    def complete_ticket_reply(
        self,
        *,
        run_id: str,
        request_fingerprint: str,
        comment_id: str,
        run: WorkflowResult | None = None,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
    ) -> None:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        if not isinstance(request_fingerprint, str) or not re.fullmatch(
            r"[a-f0-9]{64}", request_fingerprint
        ):
            raise ValueError("request_fingerprint must be a SHA-256 digest.")
        if not isinstance(comment_id, str) or not _SAFE_RUN_ID.fullmatch(comment_id):
            raise ValueError("comment_id must be a non-empty identifier of at most 128 characters.")
        if (run is None) != (audit_event is None):
            raise ValueError("Published run state and audit event must be saved together.")
        event_input: RunEventInput | None = None
        if run is not None and audit_event is not None:
            event_run_id, case_id, event_type, metadata = audit_event
            if (
                run.id != run_id
                or not run.ticket_comment_published
                or run.ticket_comment_id != comment_id
                or run.ticket_comment_outcome != "published"
                or event_run_id != run_id
                or case_id != run.case_id
                or event_type != "publish.succeeded"
            ):
                raise ValueError("Published run state and audit event do not match the Jira reply.")
            event_input = self._validate_event_input(case_id, event_type, metadata)
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
                resolved_case_id = run.case_id if run is not None else None
                if resolved_case_id is None:
                    claim_case = connection.execute(
                        "SELECT case_id FROM ticket_reply_claims WHERE workspace_id=? AND run_id=?",
                        (self.workspace_id, run_id),
                    ).fetchone()
                    if claim_case is not None:
                        resolved_case_id = str(claim_case["case_id"])
                if resolved_case_id is not None:
                    _ensure_case_not_purged(
                        connection, self.workspace_id, resolved_case_id, "?"
                    )
                cursor = connection.execute(
                    """UPDATE ticket_reply_claims SET state='published', comment_id=?
                       WHERE workspace_id=? AND run_id=? AND request_fingerprint=? AND state='attempting'""",
                    (comment_id, self.workspace_id, run_id, request_fingerprint),
                )
                transitioned = cursor.rowcount == 1
                if cursor.rowcount != 1:
                    existing = connection.execute(
                        "SELECT state, comment_id FROM ticket_reply_claims WHERE workspace_id=? AND run_id=? AND request_fingerprint=?",
                        (self.workspace_id, run_id, request_fingerprint),
                    ).fetchone()
                    if (
                        existing is None
                        or existing["state"] != "published"
                        or existing["comment_id"] != comment_id
                    ):
                        raise ValueError("Jira reply claim is missing or no longer writable.")
                if run is not None and audit_event is not None and event_input is not None:
                    write_run = transitioned
                    if not transitioned:
                        current = connection.execute(
                            "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                            (self.workspace_id, run_id),
                        ).fetchone()
                        current_run = (
                            WorkflowResult.model_validate_json(current["payload"])
                            if current is not None
                            else None
                        )
                        if current_run is None or not current_run.ticket_comment_published:
                            write_run = True
                        elif current_run.ticket_comment_id != comment_id:
                            raise ValueError("Stored Jira comment ID conflicts with the confirmed reply.")
                    success_event = connection.execute(
                        "SELECT 1 FROM run_events WHERE workspace_id=? AND run_id=? AND event_type='publish.succeeded' LIMIT 1",
                        (self.workspace_id, run_id),
                    ).fetchone()
                    if write_run:
                        prior_metadata = connection.execute(
                            "SELECT terminal_at FROM runs WHERE workspace_id=? AND id=?",
                            (self.workspace_id, run.id),
                        ).fetchone()
                        prior_terminal_at = (
                            _trusted_utc_timestamp(prior_metadata["terminal_at"])
                            if prior_metadata is not None
                            else None
                        )
                        run.terminal_at = _retention_terminal_at(run, prior_terminal_at)
                        started_at = _trusted_utc_timestamp(run.started_at)
                        connection.execute(
                            "INSERT INTO runs(workspace_id,id,payload,started_at,terminal_at) "
                            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(workspace_id,id) DO UPDATE SET "
                            "payload=excluded.payload, started_at=excluded.started_at, "
                            "terminal_at=excluded.terminal_at",
                            (
                                self.workspace_id,
                                run.id,
                                run.model_dump_json(),
                                started_at.isoformat() if started_at else None,
                                run.terminal_at.isoformat() if run.terminal_at else None,
                            ),
                        )
                    if success_event is None:
                        self._insert_run_event(
                            connection,
                            workspace_id=self.workspace_id,
                            run_id=run_id,
                            case_id=audit_event[1],
                            event_type=audit_event[2],
                            metadata=event_input,
                        )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def record_execution_step(
        self,
        *,
        run_id: str,
        attempt: int,
        ordinal: int,
        stage_id: str,
        status: str,
        elapsed_ms: int,
        recorded_at: datetime | None = None,
    ) -> None:
        """Persist content-free progress so interrupted runs have a durable checkpoint trail."""
        if not _SAFE_RUN_ID.fullmatch(run_id) or not _SAFE_RUN_ID.fullmatch(stage_id):
            raise ValueError("run_id and stage_id must be short stable identifiers.")
        if attempt < 1 or ordinal < 0 or elapsed_ms < 0:
            raise ValueError("Execution step counters cannot be negative.")
        if status not in {"complete", "review", "warning", "pending", "failed"}:
            raise ValueError("Execution step status is unsupported.")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            connection.execute(
                "INSERT INTO workflow_execution_steps(workspace_id, run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.workspace_id, run_id, attempt, ordinal, stage_id, status, elapsed_ms,
                 (recorded_at or datetime.now(UTC)).astimezone(UTC).isoformat()),
            )
            connection.commit()

    def checkpoint_published_run_step(
        self,
        *,
        idempotency_key: str,
        lease_owner: str,
        run_id: str,
        attempt: int,
        ordinal: int,
        stage_id: str,
        status: str,
        elapsed_ms: int,
        recorded_at: datetime,
        lease_seconds: int = 3600,
        private_checkpoint: dict[str, object] | None = None,
        private_checkpoint_retention_hours: int = 24,
    ) -> bool:
        """Renew an active owner lease and append its stage checkpoint atomically."""
        if not 1 <= private_checkpoint_retention_hours <= 24:
            raise ValueError("Private checkpoint retention must be from 1 to 24 hours.")
        checkpoint_json = _serialize_private_checkpoint(private_checkpoint)
        if (
            checkpoint_json is not None
            and private_checkpoint is not None
            and private_checkpoint["stage_id"] != stage_id
        ):
            raise ValueError("Private checkpoint must match its execution stage.")
        for value, label in (
            (idempotency_key, "idempotency_key"),
            (lease_owner, "lease_owner"),
            (run_id, "run_id"),
        ):
            if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
                raise ValueError(f"{label} must be a short stable identifier.")
        if not _SAFE_RUN_ID.fullmatch(stage_id):
            raise ValueError("stage_id must be a short stable identifier.")
        if attempt < 1 or ordinal < 0 or elapsed_ms < 0:
            raise ValueError("Execution step counters cannot be negative.")
        if status not in {"complete", "review", "warning", "pending", "failed"}:
            raise ValueError("Execution step status is unsupported.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now = recorded_at.astimezone(UTC)
        now_value = now.isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                claim = connection.execute(
                    "SELECT case_id FROM published_run_claims "
                    "WHERE workspace_id=? AND idempotency_key=? AND run_id=? "
                    "AND lease_owner=? AND attempt=? AND state='running' AND lease_until>?",
                    (self.workspace_id, idempotency_key, run_id, lease_owner, attempt, now_value),
                ).fetchone()
                if claim is None:
                    _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
                    connection.rollback()
                    return False
                _ensure_case_not_purged(
                    connection, self.workspace_id, str(claim["case_id"]), "?"
                )
                _ensure_run_not_purged(
                    connection, self.workspace_id, run_id, "?"
                )
                cursor = connection.execute(
                    """UPDATE published_run_claims
                       SET lease_until=?, updated_at=?
                       WHERE workspace_id=? AND idempotency_key=? AND run_id=? AND lease_owner=?
                         AND attempt=? AND state='running' AND lease_until>?""",
                    (
                        lease_until,
                        now_value,
                        self.workspace_id,
                        idempotency_key,
                        run_id,
                        lease_owner,
                        attempt,
                        now_value,
                    ),
                )
                if cursor.rowcount != 1:
                    connection.rollback()
                    return False
                connection.execute(
                    """INSERT INTO workflow_execution_steps(
                           workspace_id, run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        self.workspace_id,
                        run_id,
                        attempt,
                        ordinal,
                        stage_id,
                        status,
                        elapsed_ms,
                        now_value,
                    ),
                )
                if checkpoint_json is not None and private_checkpoint is not None:
                    now_text = now.isoformat()
                    expires_text = (
                        now + timedelta(hours=private_checkpoint_retention_hours)
                    ).isoformat()
                    connection.execute(
                        """INSERT INTO private_run_checkpoints(
                               workspace_id, run_id, stage_id, binding_fingerprint,
                               source_snapshot_hash, payload, updated_at, expires_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(workspace_id,run_id) DO UPDATE SET
                               stage_id=excluded.stage_id,
                               binding_fingerprint=excluded.binding_fingerprint,
                               source_snapshot_hash=excluded.source_snapshot_hash,
                               payload=excluded.payload,
                               updated_at=excluded.updated_at,
                               expires_at=excluded.expires_at""",
                        (
                            self.workspace_id,
                            run_id,
                            stage_id,
                            private_checkpoint["binding_fingerprint"],
                            private_checkpoint["source_snapshot_hash"],
                            checkpoint_json,
                            now_text,
                            expires_text,
                        ),
                    )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def load_published_run_checkpoint(
        self,
        run_id: str,
        *,
        binding_fingerprint: str,
        source_snapshot_hash: str,
        now: datetime,
    ) -> dict[str, object] | None:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        for value, label in (
            (binding_fingerprint, "binding_fingerprint"),
            (source_snapshot_hash, "source_snapshot_hash"),
        ):
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                raise ValueError(f"{label} must be a SHA-256 digest.")
        now_text = now.astimezone(UTC).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND expires_at<=?",
                    (self.workspace_id, now_text),
                )
                row = connection.execute(
                    """SELECT payload FROM private_run_checkpoints
                       WHERE workspace_id=? AND run_id=? AND binding_fingerprint=?
                         AND source_snapshot_hash=? AND expires_at>?""",
                    (self.workspace_id, run_id, binding_fingerprint, source_snapshot_hash, now_text),
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        if row is None:
            return None
        payload = json.loads(row["payload"])
        return payload if isinstance(payload, dict) else None

    def delete_expired_private_run_checkpoints(self, now: datetime) -> int:
        now_text = now.astimezone(UTC).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND expires_at<=?",
                    (self.workspace_id, now_text),
                )
                deleted = cursor.rowcount
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return max(0, deleted)

    @staticmethod
    def _apply_private_run_checkpoint_retention(
        connection: sqlite3.Connection,
        workspace_id: str,
        retention_hours: int,
        now: datetime,
    ) -> int:
        if not 1 <= retention_hours <= 24:
            raise ValueError("Private checkpoint retention must be from 1 to 24 hours.")
        rows = connection.execute(
            "SELECT run_id, updated_at, expires_at FROM private_run_checkpoints WHERE workspace_id=?",
            (workspace_id,),
        ).fetchall()
        for row in rows:
            updated_at = datetime.fromisoformat(str(row["updated_at"]))
            candidate_expiry = (
                updated_at + timedelta(hours=retention_hours)
            ).astimezone(UTC).isoformat()
            existing_expiry = datetime.fromisoformat(str(row["expires_at"]))
            expires_at = min(
                existing_expiry.astimezone(UTC),
                datetime.fromisoformat(candidate_expiry),
            ).isoformat()
            connection.execute(
                "UPDATE private_run_checkpoints SET expires_at=? WHERE workspace_id=? AND run_id=?",
                (expires_at, workspace_id, row["run_id"]),
            )
        cursor = connection.execute(
            "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND expires_at<=?",
            (workspace_id, now.astimezone(UTC).isoformat()),
        )
        return max(0, cursor.rowcount)

    def update_private_run_checkpoint_retention(self, retention_hours: int) -> int:
        """Apply a shorter retention window to existing workspace checkpoints."""
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                deleted = self._apply_private_run_checkpoint_retention(
                    connection, self.workspace_id, retention_hours, datetime.now(UTC)
                )
                connection.commit()
                return deleted
            except Exception:
                connection.rollback()
                raise

    def list_execution_steps(self, run_id: str) -> list[dict[str, object]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at FROM workflow_execution_steps WHERE workspace_id=? AND run_id=? ORDER BY attempt, ordinal",
                (self.workspace_id, run_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_workflow_node_event(
        self,
        *,
        run_id: str,
        attempt: int,
        sequence: int,
        node_id: str,
        node_type: str,
        status: str,
        reason_code: str | None,
        output_size_bytes: int | None,
        output_sha256: str | None,
        recorded_at: datetime,
    ) -> None:
        occurred_at = _validate_workflow_node_event(
            run_id=run_id,
            attempt=attempt,
            sequence=sequence,
            node_id=node_id,
            node_type=node_type,
            status=status,
            reason_code=reason_code,
            output_size_bytes=output_size_bytes,
            output_sha256=output_sha256,
            recorded_at=recorded_at,
        )
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            connection.execute(
                """INSERT INTO workflow_node_events(
                       workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                       reason_code,output_size_bytes,output_sha256,recorded_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.workspace_id, run_id, attempt, sequence, node_id, node_type,
                    status, reason_code, output_size_bytes, output_sha256, occurred_at.isoformat(),
                ),
            )
            connection.commit()

    def checkpoint_published_run_node_event(
        self,
        *,
        idempotency_key: str,
        lease_owner: str,
        run_id: str,
        attempt: int,
        sequence: int,
        node_id: str,
        node_type: str,
        status: str,
        reason_code: str | None,
        output_size_bytes: int | None,
        output_sha256: str | None,
        recorded_at: datetime,
        lease_seconds: int = 3600,
    ) -> bool:
        occurred_at = _validate_workflow_node_event(
            run_id=run_id,
            attempt=attempt,
            sequence=sequence,
            node_id=node_id,
            node_type=node_type,
            status=status,
            reason_code=reason_code,
            output_size_bytes=output_size_bytes,
            output_sha256=output_sha256,
            recorded_at=recorded_at,
        )
        for value, label in ((idempotency_key, "idempotency_key"), (lease_owner, "lease_owner")):
            if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
                raise ValueError(f"{label} must be a short stable identifier.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        lease_until = (occurred_at + timedelta(seconds=lease_seconds)).isoformat()
        now_text = occurred_at.isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
                claim = connection.execute(
                    "SELECT case_id FROM published_run_claims "
                    "WHERE workspace_id=? AND idempotency_key=? AND run_id=? "
                    "AND lease_owner=? AND attempt=? AND state='running' AND lease_until>?",
                    (self.workspace_id, idempotency_key, run_id, lease_owner, attempt, now_text),
                ).fetchone()
                if claim is None:
                    connection.rollback()
                    return False
                _ensure_case_not_purged(
                    connection, self.workspace_id, str(claim["case_id"]), "?"
                )
                cursor = connection.execute(
                    """UPDATE published_run_claims SET lease_until=?,updated_at=?
                       WHERE workspace_id=? AND idempotency_key=? AND run_id=? AND lease_owner=?
                         AND attempt=? AND state='running' AND lease_until>?""",
                    (
                        lease_until, now_text, self.workspace_id, idempotency_key, run_id,
                        lease_owner, attempt, now_text,
                    ),
                )
                if cursor.rowcount != 1:
                    connection.rollback()
                    return False
                connection.execute(
                    """INSERT INTO workflow_node_events(
                           workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                           reason_code,output_size_bytes,output_sha256,recorded_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        self.workspace_id, run_id, attempt, sequence, node_id, node_type,
                        status, reason_code, output_size_bytes, output_sha256, now_text,
                    ),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def checkpoint_published_run_node_events(
        self,
        *,
        idempotency_key: str,
        lease_owner: str,
        events: list[dict[str, object]],
        lease_seconds: int = 3600,
    ) -> bool:
        if not events:
            return True
        for value, label in ((idempotency_key, "idempotency_key"), (lease_owner, "lease_owner")):
            if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
                raise ValueError(f"{label} must be a short stable identifier.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        validated: list[tuple[object, ...]] = []
        latest_time: datetime | None = None
        for event in events:
            occurred_at = _validate_workflow_node_event(**event)
            if event.get("run_id") is None or event.get("attempt") is None:
                raise ValueError("Node event run_id and attempt are required.")
            if latest_time is None or occurred_at > latest_time:
                latest_time = occurred_at
            validated.append((
                self.workspace_id, event["run_id"], event["attempt"], event["sequence"],
                event["node_id"], event["node_type"], event["status"],
                event["reason_code"], event["output_size_bytes"], event["output_sha256"],
                occurred_at.isoformat(),
            ))
        assert latest_time is not None
        now_text = latest_time.isoformat()
        lease_until = (latest_time + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                target_run_id = str(events[0]["run_id"])
                _ensure_run_not_purged(connection, self.workspace_id, target_run_id, "?")
                claim = connection.execute(
                    "SELECT case_id FROM published_run_claims "
                    "WHERE workspace_id=? AND idempotency_key=? AND run_id=? "
                    "AND lease_owner=? AND attempt=? AND state='running' AND lease_until>?",
                    (self.workspace_id, idempotency_key, target_run_id, lease_owner, events[0]["attempt"], now_text),
                ).fetchone()
                if claim is None:
                    connection.rollback()
                    return False
                _ensure_case_not_purged(
                    connection, self.workspace_id, str(claim["case_id"]), "?"
                )
                cursor = connection.execute(
                    """UPDATE published_run_claims SET lease_until=?,updated_at=?
                       WHERE workspace_id=? AND idempotency_key=? AND run_id=? AND lease_owner=?
                         AND attempt=? AND state='running' AND lease_until>?""",
                    (lease_until, now_text, self.workspace_id, idempotency_key, target_run_id,
                     lease_owner, events[0]["attempt"], now_text),
                )
                if cursor.rowcount != 1 or any(
                    event["run_id"] != events[0]["run_id"]
                    or event["attempt"] != events[0]["attempt"] for event in events
                ):
                    connection.rollback()
                    return False
                connection.executemany(
                    """INSERT INTO workflow_node_events(
                           workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                           reason_code,output_size_bytes,output_sha256,recorded_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    validated,
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def list_workflow_node_events(self, run_id: str) -> list[dict[str, object]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT run_id,attempt,sequence,node_id,node_type,status,reason_code,
                          output_size_bytes,output_sha256,recorded_at
                   FROM workflow_node_events WHERE workspace_id=? AND run_id=?
                   ORDER BY attempt,sequence""",
                (self.workspace_id, run_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_case(self, case: CaseRecord) -> None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(
                connection, self.workspace_id, case.id, "?"
            )
            current = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=? AND id=?",
                (self.workspace_id, case.id),
            ).fetchone()
            if current is not None:
                try:
                    persisted = CaseRecord.model_validate_json(current["payload"])
                except ValidationError:
                    persisted = None
                if persisted is not None:
                    retained_triage_tags = {
                        tag for tag in persisted.tags if tag.startswith("studio-triage-")
                    }
                    case = case.model_copy(
                        update={"tags": sorted(set(case.tags) | retained_triage_tags)}
                    )
            connection.execute(
                "INSERT INTO cases(workspace_id,id,payload,source_created_at,source_updated_at,closed_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(workspace_id,id) DO UPDATE SET "
                "payload=excluded.payload, source_created_at=excluded.source_created_at, "
                "source_updated_at=excluded.source_updated_at, closed_at=excluded.closed_at",
                (
                    self.workspace_id,
                    case.id,
                    case.model_dump_json(),
                    case.source_created_at.isoformat() if case.source_created_at else None,
                    case.source_updated_at.isoformat() if case.source_updated_at else None,
                    case.closed_at.isoformat() if case.closed_at else None,
                ),
            )
            connection.commit()

    def update_jira_triage_tag(
        self,
        case_id: str,
        tag: str,
        enabled: bool,
        *,
        fallback_case: CaseRecord | None = None,
    ) -> CaseRecord | None:
        if not _SAFE_CASE_ID.fullmatch(case_id):
            raise ValueError("case_id must be a short stable identifier.")
        if not re.fullmatch(r"studio-triage-[a-z0-9-]{1,60}", tag):
            raise ValueError("Jira triage tags must use the approved prefix and format.")
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean.")
        if fallback_case is not None and fallback_case.id != case_id:
            raise ValueError("fallback_case must match case_id.")

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
            row = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=? AND id=?",
                (self.workspace_id, case_id),
            ).fetchone()
            if row is not None:
                case = CaseRecord.model_validate_json(row["payload"])
            else:
                case = fallback_case
            if case is None:
                connection.commit()
                return None

            tags = set(case.tags)
            if enabled:
                tags.add(tag)
            else:
                tags.discard(tag)
            updated = case.model_copy(update={"tags": sorted(tags)})
            connection.execute(
                "INSERT INTO cases(workspace_id,id,payload,source_created_at,source_updated_at,closed_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload",
                (
                    self.workspace_id,
                    case_id,
                    updated.model_dump_json(),
                    updated.source_created_at.isoformat() if updated.source_created_at else None,
                    updated.source_updated_at.isoformat() if updated.source_updated_at else None,
                    updated.closed_at.isoformat() if updated.closed_at else None,
                ),
            )
            connection.commit()
            return updated

    @staticmethod
    def _retention_policy_view(row: sqlite3.Row | None) -> dict[str, object]:
        return {
            "enabled": bool(row["enabled"]) if row is not None else False,
            "retention_days": int(row["retention_days"]) if row is not None and row["retention_days"] is not None else None,
            "version": int(row["version"]) if row is not None else 0,
            "updated_at": str(row["updated_at"]) if row is not None else None,
            "updated_by": str(row["updated_by"]) if row is not None and row["updated_by"] else None,
            "enforcement": str(row["enforcement"]) if row is not None and row["enforcement"] else "preview_only",
        }

    def load_content_retention_policy(self) -> dict[str, object]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by "
                "FROM content_retention_policies WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchone()
        return self._retention_policy_view(row)

    def save_content_retention_policy(
        self, *, retention_days: int | None, expected_version: int,
        updated_at: datetime, updated_by: str | None,
        enabled: bool = False,
        enforcement: Literal["preview_only", "enforce"] = "preview_only",
    ) -> dict[str, object]:
        if type(enabled) is not bool:
            raise ValueError("Retention policy enabled flag must be a boolean.")
        if enforcement not in {"preview_only", "enforce"}:
            raise ValueError("Retention policy enforcement must be 'preview_only' or 'enforce'.")
        if retention_days is not None and (
            isinstance(retention_days, bool) or not 1 <= retention_days <= 3650
        ):
            raise ValueError("Content retention must be from 1 to 3650 days or unset.")
        if (enabled or enforcement == "enforce") and retention_days is None:
            raise ValueError("Retention days must be configured (1..3650) before enabling or enforcing purge.")
        if isinstance(expected_version, bool) or expected_version < 0:
            raise ValueError("Retention policy version is invalid.")
        if updated_at.tzinfo is None or updated_at.utcoffset() is None:
            raise ValueError("Retention policy time must include a timezone.")
        if updated_by is not None and not re.fullmatch(r"[a-f0-9]{64}", updated_by):
            raise ValueError("Retention policy actor must be a pseudonymous identifier.")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT version FROM content_retention_policies WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchone()
            current_version = int(row[0]) if row is not None else 0
            if current_version != expected_version:
                raise RetentionPolicyVersionConflict("Retention policy changed; reload before saving.")
            next_version = current_version + 1
            occurred_text = updated_at.astimezone(UTC).isoformat()
            connection.execute(
                "INSERT INTO content_retention_policies(workspace_id,retention_days,enabled,enforcement,version,updated_at,updated_by) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET retention_days=excluded.retention_days,enabled=excluded.enabled,enforcement=excluded.enforcement,version=excluded.version,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                (self.workspace_id, retention_days, int(enabled), enforcement, next_version, occurred_text, updated_by),
            )
            connection.execute(
                "INSERT INTO content_retention_policy_events(workspace_id,version,retention_days,enabled,enforcement,occurred_at,actor_id) VALUES (?,?,?,?,?,?,?)",
                (self.workspace_id, next_version, retention_days, int(enabled), enforcement, occurred_text, updated_by),
            )
            saved = connection.execute(
                "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by FROM content_retention_policies WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchone()
            connection.commit()
        return self._retention_policy_view(saved)

    def load_content_retention_policy_events(self, limit: int = 50) -> list[dict[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Retention audit limit must be from 1 to 100.")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT version,retention_days,enabled,enforcement,occurred_at,actor_id "
                "FROM content_retention_policy_events WHERE workspace_id=? ORDER BY version DESC LIMIT ?",
                (self.workspace_id, limit),
            ).fetchall()
        return [
            {
                "version": int(row["version"]),
                "retention_days": int(row["retention_days"]) if row["retention_days"] is not None else None,
                "enabled": bool(row["enabled"]),
                "enforcement": str(row["enforcement"]),
                "occurred_at": str(row["occurred_at"]),
                "actor_id": str(row["actor_id"]) if row["actor_id"] else None,
            }
            for row in rows
        ]

    def retention_metadata_report(self) -> dict[str, object]:
        """Report timestamp-column coverage without reading payloads or IDs."""
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            ticket_row = connection.execute(
                """SELECT COUNT(*) AS total,
                          COUNT(source_created_at) AS source_created_at_present,
                          COUNT(source_updated_at) AS source_updated_at_present,
                          COUNT(closed_at) AS closed_at_present
                   FROM cases WHERE workspace_id=?""",
                (self.workspace_id,),
            ).fetchone()
            run_row = connection.execute(
                """SELECT COUNT(*) AS total,
                          COUNT(started_at) AS started_at_present,
                          COUNT(terminal_at) AS terminal_at_present
                   FROM runs WHERE workspace_id=?""",
                (self.workspace_id,),
            ).fetchone()
            connection.commit()

        def coverage(row: sqlite3.Row, fields: tuple[str, ...]) -> dict[str, int]:
            total = int(row["total"] or 0)
            result = {"total": total}
            for field in fields:
                present = int(row[f"{field}_present"] or 0)
                result[f"{field}_present"] = present
                result[f"{field}_missing"] = max(0, total - present)
            return result

        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "scope": "active_workspace",
            "tickets": coverage(
                ticket_row,
                ("source_created_at", "source_updated_at", "closed_at"),
            ),
            "runs": coverage(run_row, ("started_at", "terminal_at")),
        }

    def _classify_content_retention(
        self,
        connection: sqlite3.Connection,
        *,
        retention_days: int,
        now: datetime,
    ) -> tuple[RetentionClassification, dict[str, str]]:
        now_text = now.astimezone(UTC).isoformat()
        cases = [
            dict(row)
            for row in connection.execute(
                "SELECT id, json_extract(payload,'$.status') AS status, closed_at FROM cases WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchall()
        ]
        runs = [
            dict(row)
            for row in connection.execute(
                """SELECT id, json_extract(payload,'$.case_id') AS case_id,
                          json_extract(payload,'$.status') AS status,
                          json_extract(payload,'$.ticket_comment_outcome') AS ticket_comment_outcome,
                          json_extract(payload,'$.ticket_comment_published') AS ticket_comment_published,
                          terminal_at
                   FROM runs WHERE workspace_id=?""",
                (self.workspace_id,),
            ).fetchall()
        ]
        run_case_map = {
            str(row["id"]): str(row["case_id"])
            for row in runs
            if row.get("id") and row.get("case_id")
        }
        protected_run_ids: set[str] = set()
        claim_protected_case_ids: set[str] = set()
        for row in connection.execute(
            "SELECT run_id, case_id FROM published_run_claims WHERE workspace_id=? AND state<>'completed'",
            (self.workspace_id,),
        ).fetchall():
            protected_run_ids.add(str(row["run_id"]))
            claim_protected_case_ids.add(str(row["case_id"]))
        for row in connection.execute(
            "SELECT run_id, case_id FROM ticket_reply_claims WHERE workspace_id=? AND state='attempting'",
            (self.workspace_id,),
        ).fetchall():
            protected_run_ids.add(str(row["run_id"]))
            claim_protected_case_ids.add(str(row["case_id"]))
        for query, params in (
            ("SELECT run_id FROM model_review_claims WHERE workspace_id=?", (self.workspace_id,)),
            ("SELECT run_id FROM private_run_checkpoints WHERE workspace_id=? AND expires_at>?", (self.workspace_id, now_text)),
            ("SELECT run_id FROM review_envelope_requests WHERE workspace_id=? AND expires_at>?", (self.workspace_id, now_text)),
        ):
            protected_run_ids.update(
                str(row[0]) for row in connection.execute(query, params).fetchall()
            )
        active_case_ids = {
            str(row[0])
            for row in connection.execute(
                "SELECT case_id FROM auto_triage_claims WHERE workspace_id=? AND state IN ('running','pending')",
                (self.workspace_id,),
            ).fetchall()
        }
        audited_case_ids = {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT case_id FROM run_events WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchall()
        }
        pseudonymous_refs = {
            reference
            for reference in audited_case_ids
            if reference.startswith("case:v1:")
        }
        tombstone_rows = connection.execute(
            "SELECT case_ref, key_check FROM content_purge_tombstones WHERE workspace_id=?",
            (self.workspace_id,),
        ).fetchall()
        run_tombstone_rows = connection.execute(
            "SELECT key_check FROM content_purge_run_tombstones WHERE workspace_id=?",
            (self.workspace_id,),
        ).fetchall()
        audit_hash_key = _runner_audit_hash_key()
        expected_key_check = (
            _content_purge_key_check(audit_hash_key, self.workspace_id)
            if audit_hash_key is not None
            else None
        )
        tombstone_key_mismatch = bool(tombstone_rows or run_tombstone_rows) and (
            expected_key_check is None
            or any(
                not hmac.compare_digest(str(row["key_check"]), expected_key_check)
                for row in (*tombstone_rows, *run_tombstone_rows)
            )
        )
        expected_refs = (
            {
                runner_case_reference(audit_hash_key, self.workspace_id, str(case["id"]))
                for case in cases
                if case.get("id")
            }
            | {
                runner_case_reference(audit_hash_key, self.workspace_id, str(row["case_id"]))
                for row in runs
                if row.get("case_id")
            }
            | {str(row["case_ref"]) for row in tombstone_rows}
            if audit_hash_key is not None
            else set()
        )
        audit_key_unavailable = tombstone_key_mismatch or bool(
            pseudonymous_refs
            and (
                audit_hash_key is None
                or not pseudonymous_refs.issubset(expected_refs)
            )
        )
        classification = _retention_preview_from_metadata(
            cases=cases,
            runs=runs,
            protected_run_ids=protected_run_ids,
            active_case_ids=active_case_ids,
            audited_case_ids=audited_case_ids,
            pseudonymous_audit_refs_without_key=audit_key_unavailable,
            claim_protected_case_ids=claim_protected_case_ids,
            retention_days=retention_days,
            now=now,
        )
        return classification, run_case_map

    def preview_content_retention(
        self, retention_days: int, now: datetime
    ) -> dict[str, object]:
        """Count safe content-purge candidates without returning ticket/run content."""
        if not 1 <= retention_days <= 3650:
            raise ValueError("Content retention must be from 1 to 3650 days.")
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            classification, _ = self._classify_content_retention(
                connection, retention_days=retention_days, now=now
            )
            connection.commit()
        return classification.preview

    def purge_expired_content(
        self,
        *,
        now: datetime,
        expected_policy_version: int | None = None,
        actor_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Transactionally purge eligible expired cases, runs, checkpoints, and claims."""
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Purge time must include a timezone.")
        if expected_policy_version is not None and (
            isinstance(expected_policy_version, bool) or expected_policy_version < 0
        ):
            raise ValueError("Retention policy version is invalid.")
        if actor_id is not None and not re.fullmatch(r"[a-f0-9]{64}", actor_id):
            raise ValueError("Purge actor must be a pseudonymous identifier.")
        current = now.astimezone(UTC)
        current_iso = current.isoformat()

        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                policy_row = connection.execute(
                    "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by "
                    "FROM content_retention_policies WHERE workspace_id=?",
                    (self.workspace_id,),
                ).fetchone()
                policy = self._retention_policy_view(policy_row)
                if (
                    expected_policy_version is not None
                    and int(policy["version"]) != expected_policy_version
                ):
                    raise RetentionPolicyVersionConflict(
                        "Retention policy changed; reload before purging."
                    )
                retention_days = policy["retention_days"]
                if retention_days is None:
                    raise ValueError(
                        "Configure retention_days (1..3650) before previewing or purging expired content."
                    )
                effective_dry_run = bool(
                    dry_run
                    or not policy["enabled"]
                    or policy["enforcement"] != "enforce"
                )
                if effective_dry_run:
                    classification, _ = self._classify_content_retention(
                        connection, retention_days=int(retention_days), now=current
                    )
                    connection.commit()
                    return {
                        "executed": False,
                        "dry_run": True,
                        "policy_version": int(policy["version"]),
                        "retention_days": int(retention_days),
                        "enabled": bool(policy["enabled"]),
                        "enforcement": str(policy["enforcement"]),
                        "as_of": current_iso,
                        "cutoff_at": classification.preview["cutoff_at"],
                        "preview": classification.preview,
                        "deleted_cases": 0,
                        "deleted_runs": 0,
                        "deleted_checkpoints": 0,
                        "deleted_claims": 0,
                        "tombstones_written": 0,
                        "purged_case_ids": (),
                        "purged_run_ids": (),
                    }

                audit_hash_key = _runner_audit_hash_key()
                if audit_hash_key is None:
                    raise ContentPurgeRestoreBlocked(
                        "SUPPORT_RUNNER_AUDIT_HASH_KEY is required to record content-purge tombstones."
                    )
                expected_check = _content_purge_key_check(audit_hash_key, self.workspace_id)
                for table in ("content_purge_tombstones", "content_purge_run_tombstones"):
                    existing_key = connection.execute(
                        f"SELECT key_check FROM {table} WHERE workspace_id=? LIMIT 1",
                        (self.workspace_id,),
                    ).fetchone()
                    if existing_key is not None and not hmac.compare_digest(
                        str(existing_key["key_check"]), expected_check
                    ):
                        raise ContentPurgeRestoreBlocked(
                            "The runner's audit key changed after content purge; purge is blocked."
                        )

                expired_checkpoints = connection.execute(
                    "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND expires_at<=?",
                    (self.workspace_id, current_iso),
                ).rowcount
                connection.execute(
                    "DELETE FROM review_envelope_requests WHERE workspace_id=? AND expires_at<=?",
                    (self.workspace_id, current_iso),
                )

                classification, _ = self._classify_content_retention(
                    connection, retention_days=int(retention_days), now=current
                )
                case_ids_list = sorted(classification.eligible_case_ids)
                run_ids_list = sorted(classification.eligible_run_ids)
                policy_version = int(policy["version"])

                tombstones_written = 0
                for case_id in case_ids_list:
                    _insert_case_purge_tombstone(
                        connection,
                        workspace_id=self.workspace_id,
                        case_id=case_id,
                        key=audit_hash_key,
                        policy_version=policy_version,
                        purged_at=current,
                        placeholder="?",
                    )
                    tombstones_written += 1
                for run_id in run_ids_list:
                    _insert_run_purge_tombstone(
                        connection,
                        workspace_id=self.workspace_id,
                        run_id=run_id,
                        key=audit_hash_key,
                        policy_version=policy_version,
                        purged_at=current,
                        placeholder="?",
                    )
                    tombstones_written += 1

                deleted_checkpoints = max(0, expired_checkpoints)
                deleted_claims = 0
                deleted_runs = 0
                deleted_cases = 0

                if run_ids_list:
                    run_placeholders = ",".join("?" for _ in run_ids_list)
                    deleted_checkpoints += max(
                        0,
                        connection.execute(
                            f"DELETE FROM private_run_checkpoints WHERE workspace_id=? AND run_id IN ({run_placeholders})",
                            (self.workspace_id, *run_ids_list),
                        ).rowcount,
                    )
                    connection.execute(
                        f"DELETE FROM review_envelope_requests WHERE workspace_id=? AND run_id IN ({run_placeholders})",
                        (self.workspace_id, *run_ids_list),
                    )
                    for claim_table in ("model_review_claims", "ticket_reply_claims", "published_run_claims"):
                        deleted_claims += max(
                            0,
                            connection.execute(
                                f"DELETE FROM {claim_table} WHERE workspace_id=? AND run_id IN ({run_placeholders})",
                                (self.workspace_id, *run_ids_list),
                            ).rowcount,
                        )
                    deleted_runs += max(
                        0,
                        connection.execute(
                            f"DELETE FROM runs WHERE workspace_id=? AND id IN ({run_placeholders})",
                            (self.workspace_id, *run_ids_list),
                        ).rowcount,
                    )

                if case_ids_list:
                    case_placeholders = ",".join("?" for _ in case_ids_list)
                    for claim_table in ("ticket_reply_claims", "published_run_claims", "auto_triage_claims"):
                        deleted_claims += max(
                            0,
                            connection.execute(
                                f"DELETE FROM {claim_table} WHERE workspace_id=? AND case_id IN ({case_placeholders})",
                                (self.workspace_id, *case_ids_list),
                            ).rowcount,
                        )
                    deleted_cases += max(
                        0,
                        connection.execute(
                            f"DELETE FROM cases WHERE workspace_id=? AND id IN ({case_placeholders})",
                            (self.workspace_id, *case_ids_list),
                        ).rowcount,
                    )
                    monitor_row = connection.execute(
                        "SELECT payload FROM monitor_state WHERE workspace_id=? AND id='jira'",
                        (self.workspace_id,),
                    ).fetchone()
                    if monitor_row is not None:
                        try:
                            monitor_payload = json.loads(monitor_row["payload"])
                        except (TypeError, ValueError):
                            monitor_payload = None
                        if isinstance(monitor_payload, dict):
                            case_id_set = set(case_ids_list)
                            if isinstance(monitor_payload.get("seen_keys"), list):
                                monitor_payload["seen_keys"] = [
                                    key for key in monitor_payload["seen_keys"] if key not in case_id_set
                                ]
                            if isinstance(monitor_payload.get("pending_attempts"), dict):
                                for cid in case_ids_list:
                                    monitor_payload["pending_attempts"].pop(cid, None)
                                if isinstance(monitor_payload.get("monitor_status"), dict):
                                    monitor_payload["monitor_status"]["retry_pending_count"] = len(
                                        monitor_payload["pending_attempts"]
                                    )
                            if isinstance(monitor_payload.get("local_tags"), dict):
                                for cid in case_ids_list:
                                    monitor_payload["local_tags"].pop(cid, None)
                            connection.execute(
                                "UPDATE monitor_state SET payload=? WHERE workspace_id=? AND id='jira'",
                                (
                                    json.dumps(monitor_payload, separators=(",", ":"), sort_keys=True),
                                    self.workspace_id,
                                ),
                            )

                purge_id: str | None = None
                if deleted_cases or deleted_runs or deleted_checkpoints or deleted_claims or tombstones_written:
                    purge_id = uuid4().hex
                    connection.execute(
                        """INSERT INTO content_purge_events(
                               workspace_id,purge_id,policy_version,retention_days,purged_at,actor_id,
                               deleted_cases,deleted_runs,deleted_checkpoints,deleted_claims,tombstones_written
                           ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            self.workspace_id,
                            purge_id,
                            policy_version,
                            int(retention_days),
                            current_iso,
                            actor_id,
                            deleted_cases,
                            deleted_runs,
                            deleted_checkpoints,
                            deleted_claims,
                            tombstones_written,
                        ),
                    )
                connection.commit()
                return {
                    "executed": True,
                    "dry_run": False,
                    "purge_id": purge_id,
                    "policy_version": policy_version,
                    "retention_days": int(retention_days),
                    "enabled": bool(policy["enabled"]),
                    "enforcement": str(policy["enforcement"]),
                    "as_of": current_iso,
                    "cutoff_at": classification.preview["cutoff_at"],
                    "preview": classification.preview,
                    "deleted_cases": deleted_cases,
                    "deleted_runs": deleted_runs,
                    "deleted_checkpoints": deleted_checkpoints,
                    "deleted_claims": deleted_claims,
                    "tombstones_written": tombstones_written,
                    "purged_case_ids": tuple(case_ids_list),
                    "purged_run_ids": tuple(run_ids_list),
                }
            except Exception:
                connection.rollback()
                raise

    def load_content_purge_events(self, limit: int = 50) -> list[dict[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Content purge audit limit must be from 1 to 100.")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT purge_id,policy_version,retention_days,purged_at,actor_id,
                          deleted_cases,deleted_runs,deleted_checkpoints,deleted_claims,tombstones_written
                   FROM content_purge_events WHERE workspace_id=?
                   ORDER BY purged_at DESC, purge_id DESC LIMIT ?""",
                (self.workspace_id, limit),
            ).fetchall()
        return [
            {
                "purge_id": str(row["purge_id"]),
                "policy_version": int(row["policy_version"]),
                "retention_days": int(row["retention_days"]),
                "purged_at": str(row["purged_at"]),
                "actor_id": str(row["actor_id"]) if row["actor_id"] else None,
                "deleted_cases": int(row["deleted_cases"]),
                "deleted_runs": int(row["deleted_runs"]),
                "deleted_checkpoints": int(row["deleted_checkpoints"]),
                "deleted_claims": int(row["deleted_claims"]),
                "tombstones_written": int(row["tombstones_written"]),
            }
            for row in rows
        ]

    def is_case_purged(self, case_id: str) -> bool:
        return case_id in self.purged_case_ids([case_id])

    def purged_case_ids(self, case_ids: list[str]) -> set[str]:
        with closing(self._connect()) as connection:
            return _purged_case_ids_in_tx(connection, self.workspace_id, case_ids, "?")

    def claim_auto_triage(
        self,
        *,
        case_id: str,
        lease_owner: str,
        now: datetime,
        max_attempts: int = 3,
        lease_seconds: int = 900,
    ) -> dict[str, object]:
        if not _SAFE_CASE_ID.fullmatch(case_id) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("case_id and lease_owner must be short stable identifiers.")
        if not 1 <= max_attempts <= 10 or not 1 <= lease_seconds <= 3600:
            raise ValueError("Auto-triage attempt and lease limits are invalid.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
            row = connection.execute(
                "SELECT state, attempts, lease_until FROM auto_triage_claims "
                "WHERE workspace_id=? AND case_id=?",
                (self.workspace_id, case_id),
            ).fetchone()
            if row is not None:
                state = str(row["state"])
                attempts = int(row["attempts"])
                if state in {"completed", "exhausted"}:
                    connection.commit()
                    return {"state": state, "attempt": attempts}
                if state == "running" and row["lease_until"] and row["lease_until"] > now_value:
                    connection.commit()
                    return {"state": "in_progress", "attempt": attempts}
                if attempts >= max_attempts:
                    connection.execute(
                        "UPDATE auto_triage_claims SET state='exhausted', lease_owner=NULL, "
                        "lease_until=NULL, updated_at=? WHERE workspace_id=? AND case_id=?",
                        (now_value, self.workspace_id, case_id),
                    )
                    connection.commit()
                    return {"state": "exhausted", "attempt": attempts}
                attempt = attempts + 1
                connection.execute(
                    "UPDATE auto_triage_claims SET state='running', attempts=?, lease_owner=?, "
                    "lease_until=?, updated_at=? WHERE workspace_id=? AND case_id=?",
                    (attempt, lease_owner, lease_until, now_value, self.workspace_id, case_id),
                )
            else:
                attempt = 1
                connection.execute(
                    "INSERT INTO auto_triage_claims(workspace_id,case_id,state,attempts,lease_owner,lease_until,updated_at) "
                    "VALUES (?,?,'running',?,?,?,?)",
                    (self.workspace_id, case_id, attempt, lease_owner, lease_until, now_value),
                )
            connection.commit()
            return {"state": "acquired", "attempt": attempt, "lease_owner": lease_owner}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def renew_auto_triage(
        self,
        *,
        case_id: str,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 900,
    ) -> bool:
        if not _SAFE_CASE_ID.fullmatch(case_id) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("case_id and lease_owner must be short stable identifiers.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE auto_triage_claims SET lease_until=?, updated_at=? "
                "WHERE workspace_id=? AND case_id=? AND state='running' "
                "AND lease_owner=? AND lease_until>?",
                (lease_until, now_value, self.workspace_id, case_id, lease_owner, now_value),
            )
            connection.commit()
        return cursor.rowcount == 1

    def release_auto_triage(
        self,
        *,
        case_id: str,
        lease_owner: str,
        now: datetime,
        completed: bool,
        max_attempts: int = 3,
        defer_for_quota: bool = False,
    ) -> bool:
        if not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10.")
        now_value = now.astimezone(UTC).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE auto_triage_claims SET state=CASE WHEN ? THEN 'pending' WHEN ? THEN 'completed' "
                "WHEN attempts>=? THEN 'exhausted' ELSE 'pending' END, lease_owner=NULL, "
                "attempts=CASE WHEN ? THEN MAX(0,attempts-1) ELSE attempts END, "
                "lease_until=NULL, updated_at=? WHERE workspace_id=? AND case_id=? "
                "AND state='running' AND lease_owner=? AND lease_until>?",
                (int(defer_for_quota), int(completed), max_attempts, int(defer_for_quota), now_value,
                 self.workspace_id, case_id, lease_owner, now_value),
            )
            connection.commit()
            return cursor.rowcount == 1
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_jira_monitor_cycle(
        self,
        *,
        lease_owner: str,
        now: datetime,
        interval_seconds: int,
        lease_seconds: int = 120,
    ) -> dict[str, object]:
        if not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        if not 1 <= interval_seconds <= 3600 or not 1 <= lease_seconds <= 3600:
            raise ValueError("Monitor interval and lease limits are invalid.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT lease_owner, lease_until, next_poll_at FROM monitor_cycle_claims "
                "WHERE workspace_id=? AND id='jira-queue'",
                (self.workspace_id,),
            ).fetchone()
            if row is not None:
                active_until = row["lease_until"]
                if active_until is not None and active_until > now_value:
                    connection.commit()
                    return {"state": "busy", "lease_until": active_until}
                next_poll_at = row["next_poll_at"]
                if next_poll_at is not None and next_poll_at > now_value:
                    connection.commit()
                    return {"state": "not_due", "next_poll_at": next_poll_at}
                connection.execute(
                    "UPDATE monitor_cycle_claims SET lease_owner=?, lease_until=? "
                    "WHERE workspace_id=? AND id='jira-queue'",
                    (lease_owner, lease_until, self.workspace_id),
                )
            else:
                connection.execute(
                    "INSERT INTO monitor_cycle_claims(workspace_id,id,lease_owner,lease_until,next_poll_at) "
                    "VALUES (?, 'jira-queue', ?, ?, NULL)",
                    (self.workspace_id, lease_owner, lease_until),
                )
            connection.commit()
            return {"state": "acquired", "lease_owner": lease_owner, "lease_until": lease_until}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def renew_jira_monitor_cycle(
        self,
        *,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 120,
    ) -> bool:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_until=? WHERE workspace_id=? "
                "AND id='jira-queue' AND lease_owner=? AND lease_until>?",
                (
                    (now_utc + timedelta(seconds=lease_seconds)).isoformat(),
                    self.workspace_id,
                    lease_owner,
                    now_value,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def finish_jira_monitor_cycle(
        self,
        *,
        lease_owner: str,
        now: datetime,
        interval_seconds: int,
    ) -> bool:
        if not 1 <= interval_seconds <= 3600:
            raise ValueError("interval_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL, next_poll_at=? "
                "WHERE workspace_id=? AND id='jira-queue' AND lease_owner=?",
                (
                    (now_utc + timedelta(seconds=interval_seconds)).isoformat(),
                    self.workspace_id,
                    lease_owner,
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def save_run(
        self,
        run: WorkflowResult,
        *,
        audit_event: tuple[str, str, str, dict[str, object]] | None = None,
        execution_claim: tuple[str, str] | None = None,
        expected_status: str | None = None,
        expected_approval_version: int | None = None,
        expected_ticket_comment_outcome: str | None = None,
        model_review_claim: tuple[str, int] | None = None,
        auto_triage_claim: tuple[str, str] | None = None,
    ) -> bool:
        """Save a run and event atomically, optionally comparing the current state."""
        event_input: RunEventInput | None = None
        if audit_event is not None:
            event_run_id, case_id, event_type, metadata = audit_event
            if not isinstance(event_run_id, str) or not _SAFE_RUN_ID.fullmatch(event_run_id):
                raise ValueError("run_id must be a short stable identifier.")
            if event_run_id != run.id:
                raise ValueError("Audit event run_id must match the saved run.")
            event_input = self._validate_event_input(case_id, event_type, metadata)

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, run.case_id, "?")
            _ensure_run_not_purged(connection, self.workspace_id, run.id, "?")
            current_metadata = connection.execute(
                "SELECT terminal_at FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run.id),
            ).fetchone()
            previous_terminal_at = (
                _trusted_utc_timestamp(current_metadata["terminal_at"])
                if current_metadata is not None
                else None
            )
            run.terminal_at = _retention_terminal_at(run, previous_terminal_at)
            started_at = _trusted_utc_timestamp(run.started_at)
            if (
                expected_status is not None
                or expected_approval_version is not None
                or expected_ticket_comment_outcome is not None
                or model_review_claim is not None
            ):
                current = connection.execute(
                    "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                    (self.workspace_id, run.id),
                ).fetchone()
                if current is None:
                    connection.rollback()
                    return False
                current_run = WorkflowResult.model_validate_json(current[0])
                if model_review_claim is None:
                    active_review = connection.execute(
                        "SELECT 1 FROM model_review_claims WHERE workspace_id=? AND run_id=?",
                        (self.workspace_id, run.id),
                    ).fetchone()
                    if active_review is not None:
                        connection.rollback()
                        return False
                if model_review_claim is not None:
                    owner, used_calls = model_review_claim
                    claim = connection.execute(
                        "SELECT approval_version, reserved_calls, lease_owner FROM model_review_claims WHERE workspace_id=? AND run_id=?",
                        (self.workspace_id, run.id),
                    ).fetchone()
                    if (
                        claim is None
                        or claim["lease_owner"] != owner
                        or claim["approval_version"] != current_run.approval_version
                        or used_calls < 0
                        or used_calls > claim["reserved_calls"]
                    ):
                        connection.rollback()
                        return False
                    run.model_calls = current_run.model_calls + used_calls
                if (
                    (expected_status is not None and current_run.status != expected_status)
                    or (
                        expected_approval_version is not None
                        and current_run.approval_version != expected_approval_version
                    )
                    or (
                        expected_ticket_comment_outcome is not None
                        and current_run.ticket_comment_outcome
                        != expected_ticket_comment_outcome
                    )
                ):
                    connection.rollback()
                    return False
            if auto_triage_claim is not None:
                case_id, lease_owner = auto_triage_claim
                now_value = datetime.now(UTC).isoformat()
                cursor = connection.execute(
                    "UPDATE auto_triage_claims SET state='completed', lease_owner=NULL, "
                    "lease_until=NULL, updated_at=? WHERE workspace_id=? AND case_id=? "
                    "AND state='running' AND lease_owner=? AND lease_until>?",
                    (now_value, self.workspace_id, case_id, lease_owner, now_value),
                )
                if cursor.rowcount != 1:
                    connection.rollback()
                    return False
            connection.execute(
                "INSERT INTO runs(workspace_id,id,payload,started_at,terminal_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload, "
                "started_at=excluded.started_at, terminal_at=excluded.terminal_at",
                (
                    self.workspace_id,
                    run.id,
                    run.model_dump_json(),
                    started_at.isoformat() if started_at else None,
                    run.terminal_at.isoformat() if run.terminal_at else None,
                ),
            )
            if event_input is not None and audit_event is not None:
                # Both writes share the transaction so state and its event
                # cannot diverge if either write fails.
                self._insert_run_event(
                    connection,
                    workspace_id=self.workspace_id,
                    run_id=run.id,
                    case_id=audit_event[1],
                    event_type=audit_event[2],
                    metadata=event_input,
                )
            if model_review_claim is not None:
                owner, _ = model_review_claim
                cursor = connection.execute(
                    "DELETE FROM model_review_claims WHERE workspace_id=? AND run_id=? AND lease_owner=?",
                    (self.workspace_id, run.id, owner),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Model review claim was lost before completion.")
            if execution_claim is not None:
                cursor = connection.execute(
                    "UPDATE published_run_claims SET state='completed', lease_owner=NULL, lease_until=NULL WHERE workspace_id=? AND idempotency_key=? AND lease_owner=? AND run_id=? AND state='running'",
                    (self.workspace_id, execution_claim[0], execution_claim[1], run.id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Published run lease was lost before completion.")
                connection.execute(
                    "DELETE FROM private_run_checkpoints WHERE workspace_id=? AND run_id=?",
                    (self.workspace_id, run.id),
                )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_manual_itsm_sync(
        self,
        *,
        provider_id: str,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 120,
    ) -> dict[str, object]:
        task_id = _manual_itsm_sync_task_id(provider_id)
        if not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        now_value = now_utc.isoformat()
        lease_until = (now_utc + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT lease_until FROM monitor_cycle_claims "
                "WHERE workspace_id=? AND id=?",
                (self.workspace_id, task_id),
            ).fetchone()
            if row is not None and row["lease_until"] is not None and row["lease_until"] > now_value:
                connection.commit()
                return {"state": "busy", "lease_until": row["lease_until"]}
            if row is None:
                connection.execute(
                    "INSERT INTO monitor_cycle_claims(workspace_id,id,lease_owner,lease_until,next_poll_at) "
                    "VALUES (?,?,?,?,NULL)",
                    (self.workspace_id, task_id, lease_owner, lease_until),
                )
            else:
                connection.execute(
                    "UPDATE monitor_cycle_claims SET lease_owner=?, lease_until=? "
                    "WHERE workspace_id=? AND id=?",
                    (lease_owner, lease_until, self.workspace_id, task_id),
                )
            connection.commit()
            return {"state": "acquired", "lease_owner": lease_owner, "lease_until": lease_until}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def renew_manual_itsm_sync(
        self,
        *,
        provider_id: str,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 120,
    ) -> bool:
        task_id = _manual_itsm_sync_task_id(provider_id)
        if not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_utc = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_until=? WHERE workspace_id=? "
                "AND id=? AND lease_owner=? AND lease_until>?",
                (
                    (now_utc + timedelta(seconds=lease_seconds)).isoformat(),
                    self.workspace_id,
                    task_id,
                    lease_owner,
                    now_utc.isoformat(),
                ),
            )
            connection.commit()
        return cursor.rowcount == 1

    def release_manual_itsm_sync(
        self, *, provider_id: str, lease_owner: str
    ) -> bool:
        task_id = _manual_itsm_sync_task_id(provider_id)
        if not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL "
                "WHERE workspace_id=? AND id=? AND lease_owner=?",
                (self.workspace_id, task_id, lease_owner),
            )
            connection.commit()
        return cursor.rowcount == 1

    @staticmethod
    def _validate_event_input(
        case_id: str, event_type: str, metadata: dict[str, object] | None
    ) -> RunEventInput:
        if not isinstance(case_id, str) or not _SAFE_CASE_ID.fullmatch(case_id):
            raise ValueError("case_id must be a short stable identifier.")
        try:
            RunEventInput.model_validate(metadata or {})
            # Event type validation is deliberately separate from metadata so
            # only a fixed vocabulary can ever be persisted.
            RunAuditEvent.model_validate(
                {
                    "sequence": 1,
                    "event_id": "validation-only",
                    "run_id": "validation-only",
                    "case_id": case_id,
                    "event_type": event_type,
                    "occurred_at": datetime.now(UTC).isoformat(),
                    **(metadata or {}),
                }
            )
        except ValidationError as exc:
            raise ValueError("Run audit event contains invalid or disallowed fields.") from exc
        return RunEventInput.model_validate(metadata or {})

    @staticmethod
    def _insert_run_event(
        connection: sqlite3.Connection,
        *,
        workspace_id: str,
        run_id: str,
        case_id: str,
        event_type: str,
        metadata: RunEventInput,
    ) -> RunAuditEvent:
        event_id = uuid4().hex
        occurred_at = datetime.now(UTC).isoformat()
        audit_hash_key = _runner_audit_hash_key()
        stored_case_id = (
            runner_case_reference(audit_hash_key, workspace_id, case_id)
            if audit_hash_key is not None
            else case_id
        )
        case_ref_version = 1 if audit_hash_key is not None else 0
        sequence = int(connection.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM run_events WHERE workspace_id=?",
            (workspace_id,),
        ).fetchone()[0])
        connection.execute(
            """INSERT INTO run_events(
                workspace_id, sequence, event_id, run_id, case_id, case_ref_version, event_type, occurred_at,
                from_status, to_status, decision_version, score, outcome,
                model_calls_delta, actor_id, actor_role
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                workspace_id,
                sequence,
                event_id,
                run_id,
                stored_case_id,
                case_ref_version,
                event_type,
                occurred_at,
                metadata.from_status,
                metadata.to_status,
                metadata.decision_version,
                metadata.score,
                metadata.outcome,
                metadata.model_calls_delta,
                metadata.actor_id,
                metadata.actor_role,
            ),
        )
        connection.execute(
            "INSERT INTO run_event_outbox(workspace_id,event_id,state,attempts,available_at) "
            "VALUES (?, ?, 'pending', 0, ?)",
            (workspace_id, event_id, occurred_at),
        )
        return RunAuditEvent(
            sequence=sequence,
            event_id=event_id,
            run_id=run_id,
            case_id=case_id,
            event_type=event_type,
            occurred_at=occurred_at,
            **metadata.model_dump(),
        )

    def claim_run_event_outbox(
        self,
        *,
        lease_owner: str,
        now: datetime,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[dict[str, object]]:
        """Lease metadata-only audit events for an external dispatcher.

        Claiming is atomic on this single SQLite host. This is a local outbox
        seam, not a distributed Postgres queue or a hosted delivery service.
        """
        if not isinstance(lease_owner, str) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        now_value = now.astimezone(UTC).isoformat()
        lease_until = (now.astimezone(UTC) + timedelta(seconds=lease_seconds)).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT event_id FROM run_event_outbox
                   WHERE workspace_id=? AND available_at <= ?
                     AND authorization_paused=0
                     AND (state = 'pending' OR (state = 'leased' AND lease_until <= ?))
                   ORDER BY available_at, event_id LIMIT ?""",
                (self.workspace_id, now_value, now_value, limit),
            ).fetchall()
            event_ids = [row[0] for row in rows]
            if not event_ids:
                connection.commit()
                return []
            placeholders = ",".join("?" for _ in event_ids)
            lease_tokens = {event_id: uuid4().hex for event_id in event_ids}
            connection.execute(
                f"""UPDATE run_event_outbox
                    SET state='leased', lease_owner=?, lease_until=?, attempts=attempts + 1
                    WHERE workspace_id=? AND event_id IN ({placeholders})""",
                (lease_owner, lease_until, self.workspace_id, *event_ids),
            )
            for event_id, lease_token in lease_tokens.items():
                connection.execute(
                    "UPDATE run_event_outbox SET lease_token=? WHERE workspace_id=? AND event_id=?",
                    (lease_token, self.workspace_id, event_id),
                )
            event_rows = connection.execute(
                f"""SELECT e.sequence, e.event_id, e.run_id, e.case_id, e.event_type,
                          e.occurred_at, e.from_status, e.to_status, e.decision_version,
                          e.score, e.outcome, e.model_calls_delta, e.actor_id, e.actor_role, o.attempts
                   FROM run_events e JOIN run_event_outbox o
                     ON e.workspace_id=o.workspace_id AND e.event_id=o.event_id
                   WHERE e.workspace_id=? AND o.workspace_id=?
                     AND e.event_id IN ({placeholders}) ORDER BY e.sequence""",
                (self.workspace_id, self.workspace_id, *event_ids),
            ).fetchall()
            result: list[dict[str, object]] = []
            for row in event_rows:
                value = RunAuditEvent.model_validate(
                    {key: row[key] for key in RunAuditEvent.model_fields}
                ).model_dump(
                    mode="json", exclude_none=True
                )
                value["attempts"] = row["attempts"]
                value["lease_token"] = lease_tokens[row["event_id"]]
                result.append(value)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def acknowledge_run_event_outbox(self, event_id: str, lease_token: str, now: datetime) -> bool:
        """Mark a leased event delivered using the token for that exact claim."""
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
            raise ValueError("event_id is invalid.")
        if not isinstance(lease_token, str) or not re.fullmatch(r"[a-f0-9]{32}", lease_token):
            raise ValueError("lease_token is invalid.")
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET state='delivered', delivered_at=?, lease_owner=NULL,
                       lease_token=NULL, lease_until=NULL, last_error_code=NULL
                   WHERE workspace_id=? AND event_id=? AND state='leased' AND lease_token=? AND lease_until>?""",
                (now.astimezone(UTC).isoformat(), self.workspace_id, event_id, lease_token,
                 now.astimezone(UTC).isoformat()),
            )
            connection.commit()
        return cursor.rowcount == 1

    def release_run_event_outbox(
        self,
        event_id: str,
        lease_token: str,
        *,
        now: datetime,
        available_at: datetime,
        error_code: str | None = None,
        pause_authorization: bool = False,
    ) -> bool:
        """Return an event to pending with a bounded, non-sensitive error code."""
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
            raise ValueError("event_id is invalid.")
        if not isinstance(lease_token, str) or not re.fullmatch(r"[a-f0-9]{32}", lease_token):
            raise ValueError("lease_token is invalid.")
        if not isinstance(pause_authorization, bool):
            raise TypeError("pause_authorization must be a boolean.")
        if error_code is not None and not re.fullmatch(r"[a-z0-9_.-]{1,64}", error_code):
            raise ValueError("error_code must be a short non-sensitive code.")
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET state='pending', available_at=?, lease_owner=NULL, lease_until=NULL,
                       lease_token=NULL, last_error_code=?, authorization_paused=?
                   WHERE workspace_id=? AND event_id=? AND state='leased' AND lease_token=? AND lease_until>?""",
                (available_at.astimezone(UTC).isoformat(), error_code, int(pause_authorization), self.workspace_id, event_id, lease_token,
                 now.astimezone(UTC).isoformat()),
            )
            connection.commit()
        return cursor.rowcount == 1

    def resume_authorization_blocked_run_event_outbox(self, now: datetime) -> int:
        """Make auth-paused metadata events eligible after runner credentials are repaired."""
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET authorization_paused=0, available_at=?, last_error_code=NULL
                   WHERE workspace_id=? AND authorization_paused=1 AND state='pending'""",
                (now.astimezone(UTC).isoformat(), self.workspace_id),
            )
            connection.commit()
        return cursor.rowcount

    def run_event_outbox_counts(self) -> dict[str, int]:
        """Return bounded operational counts without exposing event contents."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT state, authorization_paused, COUNT(*) AS count
                   FROM run_event_outbox WHERE workspace_id=? GROUP BY state, authorization_paused""",
                (self.workspace_id,),
            ).fetchall()
        counts = {"pending": 0, "leased": 0, "delivered": 0, "paused": 0}
        for row in rows:
            state = "paused" if row["authorization_paused"] else row["state"]
            counts[state] += int(row["count"])
        return counts

    def reserve_workspace_model_calls(self, *, count: int = 1, limit: int, now: datetime) -> int:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            reserved = self._reserve_workspace_model_calls_in_transaction(
                connection, workspace_id=self.workspace_id, count=count, limit=limit, now=now
            )
            connection.commit()
            return reserved
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def workspace_model_calls_today(self, now: datetime) -> int:
        usage_day = now.astimezone(UTC).date().isoformat()
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT calls_reserved FROM workspace_model_usage WHERE workspace_id=? AND usage_day=?",
                (self.workspace_id, usage_day),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def save_setup_validation(self, check_type: str, fingerprint: str, checked_at: datetime) -> None:
        if check_type not in {"jira", "confluence", "model", "servicenow"} or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("Setup validation proof is invalid.")
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO setup_validation_checks(workspace_id,check_type,fingerprint,checked_at) VALUES (?,?,?,?) "
                "ON CONFLICT(workspace_id,check_type) DO UPDATE SET fingerprint=excluded.fingerprint, checked_at=excluded.checked_at",
                (self.workspace_id, check_type, fingerprint, checked_at.astimezone(UTC).isoformat()),
            )
            connection.commit()
            connection.commit()

    def load_setup_validation(self, check_type: str) -> dict[str, object] | None:
        if check_type not in {"jira", "confluence", "model", "servicenow"}:
            raise ValueError("Setup validation type is invalid.")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT fingerprint,checked_at FROM setup_validation_checks WHERE workspace_id=? AND check_type=?",
                (self.workspace_id, check_type),
            ).fetchone()
        if row is None:
            return None
        return {"fingerprint": str(row["fingerprint"]), "checked_at": datetime.fromisoformat(str(row["checked_at"]))}

    def clear_setup_validation(self, check_type: str) -> None:
        if check_type not in {"jira", "confluence", "model", "servicenow"}:
            raise ValueError("Setup validation type is invalid.")
        with closing(self._connect()) as connection:
            connection.execute(
                "DELETE FROM setup_validation_checks WHERE workspace_id=? AND check_type=?",
                (self.workspace_id, check_type),
            )
            connection.commit()

    def append_configuration_audit_event(
        self,
        changed_scopes: list[str],
        actor_metadata: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
        retention_hours: int | None = None,
    ) -> dict[str, object]:
        if not isinstance(changed_scopes, list):
            raise TypeError("Configuration audit scopes must be a list.")
        metadata = actor_metadata or {}
        if not isinstance(metadata, dict) or set(metadata) - {"actor_id", "actor_role"}:
            raise ValueError("Configuration audit metadata contains unsupported fields.")
        current = occurred_at or datetime.now(UTC)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Configuration audit time must include a timezone.")
        event = ConfigurationAuditEvent(
            event_id=uuid4().hex,
            occurred_at=current.astimezone(UTC).isoformat(),
            changed_scopes=sorted(set(changed_scopes)),
            **metadata,
        )
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if retention_hours is not None:
                    self._apply_private_run_checkpoint_retention(
                        connection, self.workspace_id, retention_hours, current
                    )
                connection.execute(
                    "INSERT INTO configuration_audit_events(workspace_id,event_id,occurred_at,changed_scopes,actor_id,actor_role) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        self.workspace_id,
                        event.event_id,
                        event.occurred_at,
                        json.dumps(event.changed_scopes, separators=(",", ":")),
                        event.actor_id,
                        event.actor_role,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return event.model_dump(mode="json", exclude_none=True)

    def list_configuration_audit_events(self, limit: int = 20) -> list[dict[str, object]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("Configuration audit event limit must be from 1 to 100.")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT event_id,occurred_at,changed_scopes,actor_id,actor_role "
                "FROM configuration_audit_events WHERE workspace_id=? "
                "ORDER BY occurred_at DESC,event_id DESC LIMIT ?",
                (self.workspace_id, limit),
            ).fetchall()
        events: list[dict[str, object]] = []
        for row in rows:
            event = ConfigurationAuditEvent(
                event_id=str(row["event_id"]),
                occurred_at=str(row["occurred_at"]),
                changed_scopes=json.loads(row["changed_scopes"]),
                actor_id=row["actor_id"],
                actor_role=row["actor_role"],
            )
            events.append(event.model_dump(mode="json", exclude_none=True))
        return events

    def _review_device_audit(
        self, connection: sqlite3.Connection, *, scope: str, actor_id: str,
        actor_role: str, occurred_at: datetime,
    ) -> None:
        event = ConfigurationAuditEvent(
            event_id=uuid4().hex,
            occurred_at=occurred_at.astimezone(UTC).isoformat(),
            changed_scopes=[scope],
            actor_id=actor_id,
            actor_role=actor_role,
        )
        connection.execute(
            """INSERT INTO configuration_audit_events
               (workspace_id,event_id,occurred_at,changed_scopes,actor_id,actor_role)
               VALUES (?,?,?,?,?,?)""",
            (
                self.workspace_id,
                event.event_id,
                event.occurred_at,
                json.dumps(event.changed_scopes, separators=(",", ":")),
                event.actor_id,
                event.actor_role,
            ),
        )

    def _require_review_runner(
        self, connection: sqlite3.Connection, runner_id: str
    ) -> None:
        row = connection.execute(
            "SELECT runner_id FROM runner_identity WHERE workspace_id=?",
            (self.workspace_id,),
        ).fetchone()
        if row is None or row["runner_id"] != runner_id:
            raise ValueError("The review device runner binding does not match this runner.")

    @staticmethod
    def _review_device_fields(
        *, runner_id: str, member_id: str, device_id: str, request_id: str,
        ecdh_public_key: str, signing_public_key: str, created_at: datetime,
        expires_at: datetime,
    ) -> tuple[str, ...]:
        if not _SAFE_CONTROL_PLANE_ID.fullmatch(runner_id):
            raise ValueError("The review device runner binding is invalid.")
        if not re.fullmatch(r"[a-f0-9]{64}", member_id):
            raise ValueError("The review device member reference is invalid.")
        if not re.fullmatch(r"[a-f0-9-]{32,36}", device_id):
            raise ValueError("The review device identifier is invalid.")
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("The review device request identifier is invalid.")
        for public_key in (ecdh_public_key, signing_public_key):
            if not re.fullmatch(r"[A-Za-z0-9_-]{87}", public_key):
                raise ValueError("The review device public key is malformed.")
        if (
            created_at.tzinfo is None
            or created_at.utcoffset() is None
            or expires_at.tzinfo is None
            or expires_at.utcoffset() is None
        ):
            raise ValueError("The review device timestamps must include a timezone.")
        created = created_at.astimezone(UTC)
        expires = expires_at.astimezone(UTC)
        if expires <= created or (expires - created).total_seconds() > 86_400:
            raise ValueError("The review device enrollment window is invalid.")
        return (
            runner_id,
            member_id,
            device_id,
            request_id,
            ecdh_public_key,
            signing_public_key,
            created.isoformat(),
            expires.isoformat(),
        )

    def create_review_device_bootstrap_token(
        self, *, runner_id: str, token: str, created_at: datetime, expires_at: datetime
    ) -> None:
        if (
            not _SAFE_CONTROL_PLANE_ID.fullmatch(runner_id)
            or not isinstance(token, str)
            or len(token) < 32
            or created_at.tzinfo is None
            or created_at.utcoffset() is None
            or expires_at.tzinfo is None
            or expires_at.utcoffset() is None
            or expires_at <= created_at
            or (expires_at - created_at).total_seconds() > 900
        ):
            raise ValueError("The review device bootstrap token settings are invalid.")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            active = connection.execute(
                "SELECT 1 FROM review_devices WHERE workspace_id=? AND runner_id=? AND status='approved' LIMIT 1",
                (self.workspace_id, runner_id),
            ).fetchone()
            if active is not None:
                raise ValueError("A review device is already trusted for this runner.")
            connection.execute(
                "DELETE FROM review_device_bootstrap_tokens WHERE workspace_id=? AND runner_id=?",
                (self.workspace_id, runner_id),
            )
            connection.execute(
                """INSERT INTO review_device_bootstrap_tokens
                   (workspace_id,runner_id,token_hash,created_at,expires_at,consumed_at)
                   VALUES (?,?,?,?,?,NULL)""",
                (
                    self.workspace_id,
                    runner_id,
                    token_hash,
                    created_at.astimezone(UTC).isoformat(),
                    expires_at.astimezone(UTC).isoformat(),
                ),
            )
            connection.commit()

    def bootstrap_review_device(
        self, *, runner_id: str, token: str, member_id: str, device_id: str,
        request_id: str, ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]:
        if actor_role != "Owner":
            raise ValueError("Only the workspace Owner can bootstrap a review device.")
        fields = self._review_device_fields(
            runner_id=runner_id, member_id=member_id, device_id=device_id,
            request_id=request_id, ecdh_public_key=ecdh_public_key,
            signing_public_key=signing_public_key, created_at=created_at,
            expires_at=expires_at,
        )
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        current = created_at.astimezone(UTC)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            bootstrap = connection.execute(
                """SELECT expires_at,consumed_at FROM review_device_bootstrap_tokens
                   WHERE workspace_id=? AND runner_id=? AND token_hash=?""",
                (self.workspace_id, runner_id, token_hash),
            ).fetchone()
            if (
                bootstrap is None
                or bootstrap["consumed_at"] is not None
                or datetime.fromisoformat(str(bootstrap["expires_at"])) <= current
            ):
                raise ValueError("The review device bootstrap token is invalid or expired.")
            existing = connection.execute(
                "SELECT 1 FROM review_devices WHERE workspace_id=? AND runner_id=? AND status='approved' LIMIT 1",
                (self.workspace_id, runner_id),
            ).fetchone()
            if existing is not None:
                raise ValueError("A review device is already trusted for this runner.")
            connection.execute(
                """INSERT INTO review_devices
                   (workspace_id,runner_id,device_id,member_id,ecdh_public_key,signing_public_key,
                    status,request_id,expires_at,created_at,approved_by_device_id,approved_at,revoked_at)
                   VALUES (?,?,?,?,?,?,'approved',?,?,?,NULL,?,NULL)""",
                (
                    self.workspace_id,
                    fields[0], fields[2], fields[1], fields[4], fields[5],
                    fields[3], fields[7], fields[6], current.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE review_device_bootstrap_tokens SET consumed_at=? WHERE workspace_id=? AND runner_id=? AND token_hash=? AND consumed_at IS NULL",
                (current.isoformat(), self.workspace_id, runner_id, token_hash),
            )
            self._review_device_audit(
                connection, scope="review.device.bootstrapped", actor_id=member_id,
                actor_role=actor_role, occurred_at=current,
            )
            row = connection.execute(
                "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            connection.commit()
        return dict(row)

    def enroll_review_device(
        self, *, runner_id: str, member_id: str, device_id: str, request_id: str,
        ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]:
        if actor_role not in {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}:
            raise ValueError("The review device actor role is invalid.")
        fields = self._review_device_fields(
            runner_id=runner_id, member_id=member_id, device_id=device_id,
            request_id=request_id, ecdh_public_key=ecdh_public_key,
            signing_public_key=signing_public_key, created_at=created_at,
            expires_at=expires_at,
        )
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            connection.execute(
                """INSERT INTO review_devices
                   (workspace_id,runner_id,device_id,member_id,ecdh_public_key,signing_public_key,
                    status,request_id,expires_at,created_at)
                   VALUES (?,?,?,?,?,?,'pending',?,?,?)""",
                (
                    self.workspace_id,
                    fields[0], fields[2], fields[1], fields[4], fields[5],
                    fields[3], fields[7], fields[6],
                ),
            )
            self._review_device_audit(
                connection, scope="review.device.enrollment_requested", actor_id=member_id,
                actor_role=actor_role, occurred_at=created_at,
            )
            row = connection.execute(
                "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            connection.commit()
        return dict(row)

    def get_review_device(
        self, *, runner_id: str, device_id: str
    ) -> dict[str, object] | None:
        with closing(self._connect()) as connection:
            self._require_review_runner(connection, runner_id)
            row = connection.execute(
                "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_review_devices(
        self, *, runner_id: str, member_id: str | None = None
    ) -> list[dict[str, object]]:
        with closing(self._connect()) as connection:
            self._require_review_runner(connection, runner_id)
            if member_id is None:
                rows = connection.execute(
                    "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? ORDER BY created_at,device_id",
                    (self.workspace_id, runner_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND member_id=? ORDER BY created_at,device_id",
                    (self.workspace_id, runner_id, member_id),
                ).fetchall()
        return [dict(row) for row in rows]

    def approve_review_device(
        self, *, runner_id: str, device_id: str, request_id: str,
        approver_device_id: str, approver_member_id: str, approver_role: str, now: datetime,
    ) -> dict[str, object]:
        if approver_role not in {"Owner", "Admin"}:
            raise PermissionError("Only a workspace Owner or Admin can approve review devices.")
        current = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            approver = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=? AND runner_id=?
                   AND device_id=? AND member_id=? AND status='approved'""",
                (self.workspace_id, runner_id, approver_device_id, approver_member_id),
            ).fetchone()
            if approver is None:
                raise ValueError("The approving device is not trusted for the current Owner/Admin.")
            updated = connection.execute(
                """UPDATE review_devices SET status='approved',approved_by_device_id=?,approved_at=?
                   WHERE workspace_id=? AND runner_id=? AND device_id=? AND request_id=?
                     AND status='pending' AND expires_at>?""",
                (
                    approver_device_id,
                    current.isoformat(),
                    self.workspace_id,
                    runner_id,
                    device_id,
                    request_id,
                    current.isoformat(),
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("The review device request is stale or no longer pending.")
            self._review_device_audit(
                connection, scope="review.device.approved", actor_id=approver_member_id,
                actor_role=approver_role, occurred_at=current,
            )
            row = connection.execute(
                "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            connection.commit()
        return dict(row)

    def revoke_review_device(
        self, *, runner_id: str, device_id: str, actor_member_id: str,
        actor_role: str, now: datetime,
    ) -> dict[str, object]:
        if actor_role not in {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}:
            raise ValueError("The review device actor role is invalid.")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("The review device revocation time must include a timezone.")
        current = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            target = connection.execute(
                "SELECT member_id,status FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            if target is None:
                raise ValueError("The review device was not found.")
            if actor_role not in {"Owner", "Admin"} and target["member_id"] != actor_member_id:
                raise PermissionError("The current role cannot revoke this review device.")
            if target["status"] != "revoked":
                connection.execute(
                    """UPDATE review_devices SET status='revoked',revoked_at=?
                       WHERE workspace_id=? AND runner_id=? AND device_id=?""",
                    (current.isoformat(), self.workspace_id, runner_id, device_id),
                )
                self._review_device_audit(
                    connection, scope="review.device.revoked", actor_id=actor_member_id,
                    actor_role=actor_role, occurred_at=current,
                )
            row = connection.execute(
                "SELECT * FROM review_devices WHERE workspace_id=? AND runner_id=? AND device_id=?",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            connection.commit()
        return dict(row)

    def claim_review_envelope_request(
        self, *, runner_id: str, member_id: str, device_id: str, run_id: str, request_id: str,
        approval_version: int, source_snapshot_hash: str, expires_at: datetime, now: datetime,
    ) -> bool:
        if (
            not re.fullmatch(r"[a-f0-9]{32}", runner_id)
            or not re.fullmatch(r"[a-f0-9-]{36}", device_id)
            or not run_id or len(run_id) > 128
            or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or isinstance(approval_version, bool)
            or not isinstance(approval_version, int)
            or approval_version < 0
            or not re.fullmatch(r"[a-f0-9]{64}", source_snapshot_hash)
            or expires_at.tzinfo is None or expires_at.utcoffset() is None
            or now.tzinfo is None or now.utcoffset() is None
            or expires_at <= now
            or (expires_at - now).total_seconds() > 120
        ):
            raise ValueError("The private review request binding is invalid.")
        current = now.astimezone(UTC)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_review_runner(connection, runner_id)
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            run_row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            run = WorkflowResult.model_validate(json.loads(run_row["payload"])) if run_row else None
            if run is not None:
                _ensure_case_not_purged(connection, self.workspace_id, run.case_id, "?")
            if (
                run is None or run.status not in {"awaiting_human", "approved", "edited"}
                or run.approval_version != approval_version
                or run.source_snapshot_hash != source_snapshot_hash
            ):
                raise ValueError("The review approval or source snapshot changed.")
            trusted = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=? AND runner_id=?
                   AND device_id=? AND member_id=? AND status='approved' AND expires_at>?""",
                (self.workspace_id, runner_id, device_id, member_id, current.isoformat()),
            ).fetchone()
            if trusted is None:
                raise PermissionError("The review device is not trusted for this member.")
            connection.execute(
                "DELETE FROM review_envelope_requests WHERE workspace_id=? AND expires_at<=?",
                (self.workspace_id, current.isoformat()),
            )
            prior_request = connection.execute(
                """SELECT 1 FROM review_envelope_requests
                   WHERE workspace_id=? AND runner_id=? AND device_id=? AND request_id=?""",
                (self.workspace_id, runner_id, device_id, request_id),
            ).fetchone()
            if prior_request is not None:
                connection.rollback()
                return False
            window_start = (current - timedelta(minutes=1)).isoformat()
            rate = connection.execute(
                """SELECT COUNT(*) AS request_count, MIN(created_at) AS oldest_created_at
                   FROM review_envelope_requests
                   WHERE workspace_id=? AND runner_id=? AND device_id=? AND created_at>=?""",
                (self.workspace_id, runner_id, device_id, window_start),
            ).fetchone()
            if int(rate["request_count"]) >= MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE:
                connection.rollback()
                raise ReviewEnvelopeRateLimitExceeded(
                    review_envelope_retry_after(str(rate["oldest_created_at"]), current)
                )
            try:
                connection.execute(
                    """INSERT INTO review_envelope_requests
                       (workspace_id,runner_id,device_id,run_id,request_id,created_at,expires_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        self.workspace_id, runner_id, device_id, run_id, request_id,
                        current.isoformat(), expires_at.astimezone(UTC).isoformat(),
                    ),
                )
            except sqlite3.IntegrityError:
                connection.rollback()
                return False
            connection.commit()
        return True

    def save_model_draft_validation(self, fingerprint: str, checked_at: datetime) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("Model validation proof is invalid.")
        if checked_at.tzinfo is None or checked_at.utcoffset() is None:
            raise ValueError("Model validation time must include a timezone.")
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO setup_model_validation_drafts(workspace_id,fingerprint,checked_at) VALUES (?,?,?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET fingerprint=excluded.fingerprint,checked_at=excluded.checked_at",
                (self.workspace_id, fingerprint, checked_at.astimezone(UTC).isoformat()),
            )
            connection.commit()

    def load_model_draft_validation(self) -> dict[str, object] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT fingerprint,checked_at FROM setup_model_validation_drafts WHERE workspace_id=?",
                (self.workspace_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "fingerprint": str(row["fingerprint"]),
            "checked_at": datetime.fromisoformat(str(row["checked_at"])),
        }

    def clear_model_draft_validation(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                "DELETE FROM setup_model_validation_drafts WHERE workspace_id=?",
                (self.workspace_id,),
            )
            connection.commit()

    def append_run_event(
        self,
        run_id: str,
        case_id: str,
        event_type: str,
        metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        metadata_input = self._validate_event_input(case_id, event_type, metadata)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            event = self._insert_run_event(
                connection,
                workspace_id=self.workspace_id,
                run_id=run_id,
                case_id=case_id,
                event_type=event_type,
                metadata=metadata_input,
            )
            connection.commit()
        return event.model_dump(mode="json", exclude_none=True)

    def record_synthetic_publication(
        self,
        run_id: str,
        case_id: str,
        decision_version: int,
        actor_metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Atomically record one demo publication event for an approved run."""
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        if not isinstance(decision_version, int) or decision_version < 0:
            raise ValueError("decision_version is invalid.")
        metadata = {
            "from_status": "approved",
            "to_status": "approved",
            "decision_version": decision_version,
            "outcome": "simulated",
            **(actor_metadata or {}),
        }
        event_metadata = self._validate_event_input(
            case_id, "publish.simulated", metadata
        )
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "?")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "?")
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=? AND id=?",
                (self.workspace_id, run_id),
            ).fetchone()
            if row is None:
                raise ValueError("Workflow run not found for demo publication.")
            run = WorkflowResult.model_validate_json(row["payload"])
            if (
                run.case_id != case_id
                or run.status != "approved"
                or run.approval_version != decision_version
                or run.score < 9
                or not run.draft.strip()
                or run.execution_mode != "synthetic_test"
                or run.provider_mode != "demo"
                or not run.workflow_id
                or run.workflow_version is None
                or not run.workflow_content_hash
            ):
                raise ValueError("Workflow run is not eligible for demo publication.")
            existing = connection.execute(
                """SELECT sequence, event_id, run_id, case_id, event_type,
                          occurred_at, from_status, to_status, decision_version,
                          score, outcome, model_calls_delta, actor_id, actor_role
                   FROM run_events
                   WHERE workspace_id=? AND run_id=? AND event_type='publish.simulated'
                   ORDER BY sequence LIMIT 1""",
                (self.workspace_id, run_id),
            ).fetchone()
            if existing is not None:
                event = RunAuditEvent.model_validate(dict(existing))
                if (
                    event.case_id != case_id
                    or event.decision_version != decision_version
                    or event.outcome != "simulated"
                ):
                    raise ValueError("A conflicting demo publication event exists.")
                connection.commit()
                return event.model_dump(mode="json", exclude_none=True)
            event = self._insert_run_event(
                connection,
                workspace_id=self.workspace_id,
                run_id=run_id,
                case_id=case_id,
                event_type="publish.simulated",
                metadata=event_metadata,
            )
            connection.commit()
            return event.model_dump(mode="json", exclude_none=True)

    def list_run_events(self, run_id: str) -> list[dict[str, object]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT sequence, event_id, run_id, case_id, event_type,
                          occurred_at, from_status, to_status,
                          decision_version, score, outcome, model_calls_delta, actor_id, actor_role
                   FROM run_events WHERE workspace_id=? AND run_id = ? ORDER BY sequence""",
                (self.workspace_id, run_id),
            ).fetchall()
        return [
            RunAuditEvent.model_validate(dict(row)).model_dump(
                mode="json", exclude_none=True
            )
            for row in rows
        ]

    def load_monitor_state(self) -> dict[str, object]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=? AND id = 'jira'",
                (self.workspace_id,),
            ).fetchone()
        if row is None:
            return {}
        try:
            value = json.loads(row[0])
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def save_monitor_state(self, state: dict[str, object]) -> None:
        payload = json.dumps(state, separators=(",", ":"), sort_keys=True)
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO monitor_state(workspace_id,id,payload) VALUES (?, 'jira', ?) "
                "ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload",
                (self.workspace_id, payload),
            )
            connection.commit()

    def save_monitor_status(self, status: dict[str, object]) -> None:
        """Atomically replace only the health projection in a shared checkpoint."""
        encoded_status = json.dumps(status, separators=(",", ":"), sort_keys=True)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=? AND id='jira'",
                (self.workspace_id,),
            ).fetchone()
            checkpoint: dict[str, object] = {}
            if row is not None:
                try:
                    value = json.loads(row[0])
                except (TypeError, ValueError):
                    value = None
                if isinstance(value, dict):
                    checkpoint = value
            checkpoint["monitor_status"] = json.loads(encoded_status)
            encoded_checkpoint = json.dumps(
                checkpoint, separators=(",", ":"), sort_keys=True
            )
            connection.execute(
                "INSERT INTO monitor_state(workspace_id,id,payload) VALUES (?, 'jira', ?) "
                "ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload",
                (self.workspace_id, encoded_checkpoint),
            )
            connection.commit()

    def load_runner_status(self, status_id: str) -> dict[str, object]:
        if status_id not in {"heartbeat"}:
            raise ValueError("Unsupported runner status ID.")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=? AND id=?",
                (self.workspace_id, f"runner-{status_id}"),
            ).fetchone()
        if row is None:
            return {}
        try:
            value = json.loads(row[0])
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def save_runner_status(self, status_id: str, status: dict[str, object]) -> None:
        if status_id not in {"heartbeat"}:
            raise ValueError("Unsupported runner status ID.")
        payload = json.dumps(status, separators=(",", ":"), sort_keys=True)
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO monitor_state(workspace_id,id,payload) VALUES (?,?,?) "
                "ON CONFLICT(workspace_id,id) DO UPDATE SET payload=excluded.payload",
                (self.workspace_id, f"runner-{status_id}", payload),
            )
            connection.commit()


_SQLITE_RUNTIME_TABLES_NOT_IMPORTED_TO_POSTGRES = (
    "cases",
    "runner_identity",
    "runs",
    "published_run_claims",
    "model_review_claims",
    "workflow_execution_steps",
    "workflow_node_events",
    "private_run_checkpoints",
    "run_events",
    "run_event_outbox",
    "monitor_state",
    "setup_validation_checks",
    "setup_model_validation_drafts",
    "workspace_model_usage",
    "content_retention_policies",
    "content_retention_policy_events",
    "content_purge_tombstones",
    "content_purge_run_tombstones",
    "content_purge_events",
    "configuration_audit_events",
    "review_devices",
    "review_device_bootstrap_tokens",
    "review_envelope_requests",
    "ticket_reply_claims",
    "auto_triage_claims",
    "monitor_cycle_claims",
    "workspace_scope_adoptions",
)


def _sqlite_runtime_tables_with_records(path: Path) -> tuple[str, ...]:
    """Read-only preflight for runtime state that the Postgres store will not import."""
    if not path.is_file():
        return ()
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("BEGIN")
            existing_tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            return tuple(
                table
                for table in _SQLITE_RUNTIME_TABLES_NOT_IMPORTED_TO_POSTGRES
                if table in existing_tables
                and connection.execute(
                    f'SELECT 1 FROM "{table}" LIMIT 1'
                ).fetchone()
                is not None
            )
    except (OSError, sqlite3.Error, ValueError):
        raise RuntimeError(
            "Could not inspect the existing SQLite runtime database; refusing to switch to PostgreSQL."
        ) from None


def configured_store_path() -> Path:
    default_name = "private-state.sqlite3" if os.getenv("PRIVATE_LOCAL_MODE", "").lower() in {"1", "true", "yes"} else "state.sqlite3"
    default_path = Path(__file__).resolve().parents[2] / ".local" / default_name
    return Path(os.getenv("SUPPORT_WORKFLOW_DB_PATH", str(default_path))).expanduser()


def configured_store() -> WorkflowStateStore:
    try:
        postgres_url = read_secret_from_env("SUPPORT_WORKFLOW_DATABASE_URL")
    except SecretSourceError as exc:
        raise RuntimeError("PostgreSQL database configuration is invalid.") from exc
    if postgres_url:
        if os.getenv("PRIVATE_LOCAL_MODE", "").strip().lower() in {"1", "true", "yes"}:
            raise RuntimeError(
                "PRIVATE_LOCAL_MODE refuses Postgres storage because the database host cannot be verified as local."
            )
        sqlite_path = configured_store_path()
        populated_tables = _sqlite_runtime_tables_with_records(sqlite_path)
        if populated_tables:
            tables = ", ".join(populated_tables)
            raise RuntimeError(
                "PostgreSQL runner startup refused because the existing SQLite database "
                f"contains runtime records in: {tables}. Ticket/run state, claims, and runner "
                "bindings are not imported automatically. Keep the SQLite store active or "
                "complete a reviewed migration before switching stores."
            )
        from .postgres_store import PostgresStore

        return PostgresStore(postgres_url)
    return LocalStore(configured_store_path())
