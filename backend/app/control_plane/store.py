"""Postgres metadata store for accounts, team workspaces, and invitations.

This store intentionally contains no tickets, drafts, evidence, connector keys,
model keys, or runner state. It must use a separate control-plane database URL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from .auth import Principal
from .runner_url import normalize_runner_application_url

WorkspaceRole = Literal["Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"]
WORKSPACE_ROLES = frozenset(
    {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}
)
_SAFE_WORKSPACE_ID = re.compile(r"^[a-f0-9]{32}$")
_SAFE_UUID = re.compile(r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
_HEX_64 = re.compile(r"^[a-f0-9]{64}$")
CURRENT_SCHEMA_VERSION = 19
_SCHEMA_MIGRATION_LOCK_KEY = 0x53575343504D4554
_AUDIT_RETENTION_SWEEP_LOCK_KEY = 0x5357534155444954
_RUNNER_HANDOFF_SWEEP_LOCK_KEY = 0x53575348414E4446
_REVIEW_RELAY_SWEEP_LOCK_KEY = 0x53575352454C4159
_REVIEW_RELAY_RATE_WINDOW = timedelta(seconds=60)
_REVIEW_RELAY_RATE_LIMIT = 30
_ALLOWED_RELAY_ERROR_STATUSES = frozenset({401, 403, 404, 409, 422, 429, 500, 503})
_ALLOWED_RELAY_ERROR_CODES = frozenset(
    {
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
    }
)
_ADMIN_RATE_WINDOW = timedelta(hours=1)
_INVITATION_RATE_LIMIT = 10
_RUNNER_ENROLLMENT_RATE_LIMIT = 5
_RUNNER_CREDENTIAL_ROTATION_RATE_LIMIT = 5
_RUNNER_CREDENTIAL_OVERLAP = timedelta(minutes=15)
_RUNNER_RENEWAL_WINDOW = timedelta(days=30)
_RUNNER_ENROLLMENT_DURATION = timedelta(days=90)
_WORKSPACE_CREATE_RATE_WINDOW = timedelta(days=1)
_WORKSPACE_CREATE_RATE_LIMIT = 5
_RUNNER_EVENT_RATE_WINDOW = timedelta(hours=1)
_RUNNER_EVENT_RATE_LIMIT = 1000
_OIDC_CALLBACK_RATE_WINDOW = timedelta(seconds=60)
_OIDC_CALLBACK_RATE_LIMIT = 20


def _oidc_rate_source_reference(
    audit_hash_key: bytes, source_address: str, purpose: Literal["callback", "refresh"]
) -> str:
    return hmac.new(
        audit_hash_key,
        b"support-workflow-control-plane-oidc-source:v1:"
        + purpose.encode("ascii")
        + b":"
        + source_address.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


_RUNNER_ACTION_ROLES = {
    "read_support_data": frozenset(WORKSPACE_ROLES),
    "edit_workflow": frozenset({"Owner", "Admin", "Builder"}),
    "operate_ticket": frozenset({"Owner", "Admin", "Builder", "Operator"}),
    "approve_draft": frozenset({"Owner", "Admin", "Approver"}),
    "manage_connections": frozenset({"Owner", "Admin"}),
    "manage_retention_policy": frozenset({"Owner", "Admin"}),
    "publish_ticket_reply": frozenset({"Owner", "Admin", "Approver"}),
    "bootstrap_review_device": frozenset({"Owner"}),
    "approve_review_device": frozenset({"Owner", "Admin"}),
}


def _runner_credential_matches(
    runner: Mapping[str, object], supplied_hash: str, *, now: datetime
) -> bool:
    """Accept the current credential, or its still-live rotation predecessor."""
    if runner.get("revoked_at") is not None:
        return False
    expires_at = runner.get("expires_at")
    if not isinstance(expires_at, datetime) or expires_at <= now:
        return False

    current_hash = runner.get("token_hash")
    if isinstance(current_hash, str) and hmac.compare_digest(
        current_hash, supplied_hash
    ):
        return True

    previous_hash = runner.get("previous_token_hash")
    previous_expires_at = runner.get("previous_token_expires_at")
    return (
        isinstance(previous_hash, str)
        and isinstance(previous_expires_at, datetime)
        and previous_expires_at > now
        and hmac.compare_digest(previous_hash, supplied_hash)
    )


class WorkspaceNotFound(LookupError):
    pass


class MembershipDenied(PermissionError):
    pass


class WorkspaceConflict(ValueError):
    pass


class InvitationInvalid(ValueError):
    pass


class RunnerCredentialInvalid(PermissionError):
    pass


class RunnerHandoffInvalid(PermissionError):
    pass


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after_seconds: int, message: str | None = None) -> None:
        self.retry_after_seconds = max(1, retry_after_seconds)
        super().__init__(message or "This workspace action is temporarily rate limited.")


@dataclass(frozen=True, slots=True)
class RunnerSessionGrant:
    role: WorkspaceRole
    membership_generation: str


@dataclass(frozen=True, slots=True)
class RunnerSessionHandoffGrant:
    workspace_id: str
    runner_id: str
    subject: str
    email: str
    role: WorkspaceRole
    membership_generation: str
    identity_expires_at: datetime


class PostgresControlPlaneStore:
    """Tenant-aware metadata store; never point this at the runner database."""

    def __init__(self, dsn: str, *, audit_hash_key: bytes) -> None:
        if not dsn or not dsn.strip():
            raise ValueError("A dedicated control-plane Postgres URL is required.")
        if len(audit_hash_key) < 32:
            raise ValueError("The control-plane audit hash key must contain at least 32 bytes.")
        self.dsn = dsn.strip()
        self.audit_hash_key = audit_hash_key
        self._initialize_schema()

    def audit_subject_reference(self, subject: str) -> str:
        """Return a stable, non-reversible reference for retained audit records."""
        digest = hmac.new(
            self.audit_hash_key,
            b"support-workflow-control-plane-subject:v1:" + subject.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"sub:v1:{digest}"

    def runner_case_reference(self, workspace_id: str, case_id: str) -> str:
        """Return a stable workspace-scoped reference without storing a ticket ID."""
        digest = hmac.new(
            self.audit_hash_key,
            b"support-workflow-control-plane-case:v1:"
            + workspace_id.encode("ascii")
            + b":"
            + case_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"case:v1:{digest}"

    def _runner_event_payload_hash(self, event: Mapping[str, object]) -> str:
        serialized = json.dumps(
            event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hmac.new(
            self.audit_hash_key,
            b"support-workflow-control-plane-runner-event:v1:" + serialized,
            hashlib.sha256,
        ).hexdigest()

    def _pseudonymize_legacy_runner_event_cases(self, connection) -> None:
        """Scrub ticket IDs and unkeyed event fingerprints from old runner audit rows."""
        rows = connection.execute(
            """SELECT workspace_id, runner_id, event_id, case_id, payload
               FROM cp_runner_events FOR UPDATE"""
        ).fetchall()
        for row in rows:
            payload = row["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                raise TypeError("A stored runner audit payload cannot be migrated safely.")
            case_reference = self.runner_case_reference(
                str(row["workspace_id"]), str(row["case_id"])
            )
            if (
                row["case_id"] == case_reference
                and payload.get("case_id") == case_reference
            ):
                continue
            payload_hash = self._runner_event_payload_hash(payload)
            sanitized = dict(payload)
            sanitized["case_id"] = case_reference
            connection.execute(
                """UPDATE cp_runner_events SET case_id=%s, payload=%s, payload_hash=%s
                   WHERE workspace_id=%s AND runner_id=%s AND event_id=%s""",
                (
                    case_reference,
                    self._jsonb(sanitized),
                    payload_hash,
                    row["workspace_id"],
                    row["runner_id"],
                    row["event_id"],
                ),
            )

    @staticmethod
    def database_target(dsn: str) -> tuple[str, str, str]:
        """Return the configured Postgres host, port, and database without credentials."""
        try:
            from psycopg.conninfo import conninfo_to_dict
        except ImportError as exc:
            raise RuntimeError(
                "Control-plane storage requires the optional 'postgres' package extra."
            ) from exc
        values = conninfo_to_dict(dsn)
        database = values.get("dbname") or values.get("user") or ""
        return (
            (values.get("host") or "").casefold(),
            values.get("port") or "5432",
            database.casefold(),
        )

    def _connect(self):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "Control-plane storage requires the optional 'postgres' package extra."
            ) from exc
        return psycopg.connect(self.dsn, row_factory=dict_row)

    @staticmethod
    def _jsonb(value):
        """Adapt JSON values without importing the optional driver at module load."""
        from psycopg.types.json import Jsonb

        return Jsonb(value)

    def _initialize_schema(self) -> None:
        migrations = {
            1: (
                """CREATE TABLE IF NOT EXISTS cp_workspaces (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 100),
                slug TEXT NOT NULL UNIQUE CHECK(length(slug) BETWEEN 3 AND 60),
                created_at TIMESTAMPTZ NOT NULL,
                created_by TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS cp_memberships (
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                subject TEXT NOT NULL,
                email TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('Owner','Admin','Builder','Operator','Approver','Viewer')),
                created_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id, subject),
                UNIQUE(workspace_id, email)
                )""",
                "CREATE INDEX IF NOT EXISTS cp_memberships_by_subject ON cp_memberships(subject, workspace_id)",
                """CREATE TABLE IF NOT EXISTS cp_invitations (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                email TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('Owner','Admin','Builder','Operator','Approver','Viewer')),
                token_hash TEXT NOT NULL UNIQUE,
                created_by TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                accepted_at TIMESTAMPTZ,
                revoked_at TIMESTAMPTZ
                )""",
                """CREATE INDEX IF NOT EXISTS cp_invitations_pending
                ON cp_invitations(workspace_id, expires_at)
                WHERE accepted_at IS NULL AND revoked_at IS NULL""",
                """CREATE TABLE IF NOT EXISTS cp_audit_events (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                actor_subject TEXT NOT NULL,
                event_type TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                occurred_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS cp_audit_by_workspace ON cp_audit_events(workspace_id, occurred_at, id)",
            ),
            2: (
                """CREATE TABLE IF NOT EXISTS cp_runners (
                id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 100),
                token_hash TEXT NOT NULL UNIQUE,
                created_by TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                last_heartbeat_at TIMESTAMPTZ,
                revoked_at TIMESTAMPTZ
                )""",
                "CREATE INDEX IF NOT EXISTS cp_runners_by_workspace ON cp_runners(workspace_id, created_at, id)",
            ),
            3: (
                "ALTER TABLE cp_runners ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
                "UPDATE cp_runners SET expires_at=created_at + interval '90 days' WHERE expires_at IS NULL",
                "ALTER TABLE cp_runners ALTER COLUMN expires_at SET NOT NULL",
            ),
            4: (
                """CREATE TABLE IF NOT EXISTS cp_admin_rate_limits (
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                actor_subject TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('invitation.create', 'runner.enrollment.create')),
                occurred_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS cp_admin_rate_limits_window ON cp_admin_rate_limits(workspace_id, actor_subject, action, occurred_at)",
            ),
            5: (
                """CREATE TABLE IF NOT EXISTS cp_runner_session_rate_limits (
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                runner_id TEXT NOT NULL REFERENCES cp_runners(id) ON DELETE CASCADE,
                actor_subject TEXT NOT NULL,
                occurred_at TIMESTAMPTZ NOT NULL,
                FOREIGN KEY(workspace_id, actor_subject)
                    REFERENCES cp_memberships(workspace_id, subject) ON DELETE CASCADE
                )""",
                "CREATE INDEX IF NOT EXISTS cp_runner_session_rate_limits_window ON cp_runner_session_rate_limits(workspace_id, runner_id, actor_subject, occurred_at)",
            ),
            6: (
                """CREATE TABLE IF NOT EXISTS cp_runner_events (
                workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                runner_id TEXT NOT NULL REFERENCES cp_runners(id) ON DELETE CASCADE,
                event_id TEXT NOT NULL CHECK(length(event_id)=32),
                sequence BIGINT NOT NULL CHECK(sequence > 0),
                run_id TEXT NOT NULL CHECK(length(run_id) BETWEEN 1 AND 128),
                case_id TEXT NOT NULL CHECK(length(case_id) BETWEEN 1 AND 128),
                event_type TEXT NOT NULL CHECK(event_type IN (
                    'workflow.started','draft.edited','model.review_failed',
                    'model.review_unknown','decision.approved','decision.rejected',
                    'publish.attempted','publish.succeeded','publish.failed','publish.unknown'
                )),
                occurred_at TIMESTAMPTZ NOT NULL,
                payload JSONB NOT NULL,
                payload_hash TEXT NOT NULL CHECK(length(payload_hash)=64),
                received_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id, runner_id, event_id),
                UNIQUE(workspace_id, runner_id, sequence)
                )""",
                "CREATE INDEX IF NOT EXISTS cp_runner_events_by_workspace ON cp_runner_events(workspace_id, occurred_at DESC, sequence DESC)",
            ),
            7: (
                "CREATE INDEX IF NOT EXISTS cp_runner_events_by_received_at ON cp_runner_events(workspace_id, runner_id, received_at DESC)",
            ),
            8: (
                "ALTER TABLE cp_runners ADD COLUMN IF NOT EXISTS app_url TEXT",
            ),
            9: (
                "CREATE INDEX IF NOT EXISTS cp_workspaces_by_creator_time ON cp_workspaces(created_by, created_at)",
            ),
            10: (
                "ALTER TABLE cp_memberships ADD COLUMN IF NOT EXISTS authz_generation TEXT",
                "UPDATE cp_memberships SET authz_generation=gen_random_uuid()::text WHERE authz_generation IS NULL",
                "ALTER TABLE cp_memberships ALTER COLUMN authz_generation SET DEFAULT gen_random_uuid()::text",
                "ALTER TABLE cp_memberships ALTER COLUMN authz_generation SET NOT NULL",
            ),
            11: (
                "ALTER TABLE cp_runner_events DROP CONSTRAINT IF EXISTS cp_runner_events_event_type_check",
                """ALTER TABLE cp_runner_events ADD CONSTRAINT cp_runner_events_event_type_check
                CHECK(event_type IN (
                    'workflow.started','draft.edited','model.review_failed',
                    'model.review_unknown','decision.approved','decision.rejected',
                    'publish.attempted','publish.succeeded','publish.failed',
                    'publish.unknown','publish.simulated'
                ))""",
            ),
            12: (
                "ALTER TABLE cp_runners ADD COLUMN IF NOT EXISTS previous_token_hash TEXT",
                "ALTER TABLE cp_runners ADD COLUMN IF NOT EXISTS previous_token_expires_at TIMESTAMPTZ",
                "ALTER TABLE cp_admin_rate_limits DROP CONSTRAINT IF EXISTS cp_admin_rate_limits_action_check",
                """ALTER TABLE cp_admin_rate_limits ADD CONSTRAINT cp_admin_rate_limits_action_check
                CHECK(action IN (
                    'invitation.create', 'runner.enrollment.create', 'runner.credential.rotate'
                ))""",
            ),
            13: (
                """CREATE TABLE IF NOT EXISTS cp_runner_session_handoffs (
                    id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                    runner_id TEXT NOT NULL REFERENCES cp_runners(id) ON DELETE CASCADE,
                    subject TEXT NOT NULL,
                    email TEXT NOT NULL,
                    membership_generation TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    identity_expires_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL,
                    redeemed_at TIMESTAMPTZ
                )""",
                "CREATE INDEX IF NOT EXISTS cp_runner_session_handoffs_by_expiry ON cp_runner_session_handoffs(expires_at)",
            ),
            14: (),
            15: (
                """CREATE TABLE IF NOT EXISTS cp_oidc_callback_rate_limits (
                    source_reference TEXT NOT NULL CHECK(length(source_reference)=64),
                    occurred_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS cp_oidc_callback_rate_limits_window ON cp_oidc_callback_rate_limits(source_reference, occurred_at)",
            ),
            16: (
                "ALTER TABLE cp_workspaces ADD COLUMN IF NOT EXISTS audit_retention_days INTEGER NOT NULL DEFAULT 365 CHECK(audit_retention_days BETWEEN 30 AND 3650)",
            ),
            17: (
                "ALTER TABLE cp_runners ADD COLUMN IF NOT EXISTS last_event_sequence BIGINT NOT NULL DEFAULT 0 CHECK(last_event_sequence>=0)",
                "UPDATE cp_runners r SET last_event_sequence=GREATEST(r.last_event_sequence,COALESCE((SELECT MAX(e.sequence) FROM cp_runner_events e WHERE e.workspace_id=r.workspace_id AND e.runner_id=r.id),0))",
            ),
            18: (),
            19: (
                """CREATE TABLE IF NOT EXISTS cp_review_relay_requests (
                    id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                    runner_id TEXT NOT NULL REFERENCES cp_runners(id) ON DELETE CASCADE,
                    request_id TEXT NOT NULL CHECK(length(request_id)=32),
                    requester_subject TEXT NOT NULL,
                    requester_role TEXT NOT NULL CHECK(requester_role IN ('Owner','Admin','Builder','Operator','Approver','Viewer')),
                    device_id TEXT NOT NULL,
                    run_id TEXT NOT NULL CHECK(length(run_id) BETWEEN 1 AND 128),
                    approval_version INTEGER NOT NULL CHECK(approval_version >= 0),
                    source_snapshot_hash TEXT NOT NULL CHECK(length(source_snapshot_hash)=64),
                    request_expires_at TIMESTAMPTZ NOT NULL,
                    signature TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','processing','completed','rejected')),
                    lease_owner TEXT,
                    lease_until TIMESTAMPTZ,
                    envelope_json JSONB,
                    error_status INTEGER,
                    error_code TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    completed_at TIMESTAMPTZ,
                    expires_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(workspace_id, runner_id, request_id)
                )""",
                "CREATE INDEX IF NOT EXISTS cp_review_relay_requests_poll ON cp_review_relay_requests(workspace_id, runner_id, status, expires_at)",
                "CREATE INDEX IF NOT EXISTS cp_review_relay_requests_by_expiry ON cp_review_relay_requests(expires_at)",
                """CREATE TABLE IF NOT EXISTS cp_review_relay_rate_limits (
                    workspace_id TEXT NOT NULL REFERENCES cp_workspaces(id) ON DELETE CASCADE,
                    runner_id TEXT NOT NULL REFERENCES cp_runners(id) ON DELETE CASCADE,
                    actor_subject TEXT NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS cp_review_relay_rate_limits_window ON cp_review_relay_rate_limits(workspace_id, runner_id, actor_subject, occurred_at)",
            ),
        }
        with self._connect() as connection:
            # Horizontal control-plane instances can initialize against the same
            # database at once. Keep DDL and migration-version updates serialized.
            connection.execute(
                "SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_MIGRATION_LOCK_KEY,)
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS control_plane_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )"""
            )
            rows = connection.execute(
                "SELECT version FROM control_plane_schema_migrations ORDER BY version"
            ).fetchall()
            applied = {row["version"] for row in rows}
            if any(version > CURRENT_SCHEMA_VERSION for version in applied):
                raise RuntimeError(
                    "Control-plane database schema is newer than this application."
                )
            for version in range(1, CURRENT_SCHEMA_VERSION + 1):
                if version in applied:
                    continue
                for statement in migrations[version]:
                    connection.execute(statement)
                if version == 14:
                    self._pseudonymize_legacy_audit_events(connection)
                if version == 18:
                    self._pseudonymize_legacy_runner_event_cases(connection)
                connection.execute(
                    "INSERT INTO control_plane_schema_migrations(version) VALUES (%s)",
                    (version,),
                )

    @staticmethod
    def _validate_workspace_id(workspace_id: str) -> None:
        if not _SAFE_WORKSPACE_ID.fullmatch(workspace_id):
            raise WorkspaceNotFound(workspace_id)

    def check_ready(self) -> None:
        with self._connect() as connection:
            connection.execute("SELECT 1").fetchone()

    def _audit(
        self,
        connection,
        *,
        workspace_id: str,
        actor_subject: str,
        event_type: str,
        target_type: str,
        target_id: str,
        now: datetime,
    ) -> None:
        connection.execute(
            """INSERT INTO cp_audit_events(
                id, workspace_id, actor_subject, event_type, target_type, target_id, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (
                uuid4().hex,
                workspace_id,
                self.audit_subject_reference(actor_subject),
                event_type,
                target_type,
                (
                    self.audit_subject_reference(target_id)
                    if target_type == "membership"
                    else target_id
                ),
                now,
            ),
        )

    def _pseudonymize_legacy_audit_events(self, connection) -> None:
        """Scrub raw OIDC subjects retained by pre-v14 audit rows transactionally."""
        rows = connection.execute(
            "SELECT id, actor_subject, target_type, target_id FROM cp_audit_events"
        ).fetchall()
        for row in rows:
            actor = self.audit_subject_reference(row["actor_subject"])
            target = (
                self.audit_subject_reference(row["target_id"])
                if row["target_type"] == "membership"
                else row["target_id"]
            )
            connection.execute(
                "UPDATE cp_audit_events SET actor_subject=%s, target_id=%s WHERE id=%s",
                (actor, target, row["id"]),
            )

    @staticmethod
    def _require_member(connection, workspace_id: str, subject: str) -> str:
        row = connection.execute(
            "SELECT role FROM cp_memberships WHERE workspace_id=%s AND subject=%s FOR SHARE",
            (workspace_id, subject),
        ).fetchone()
        if row is None:
            raise WorkspaceNotFound(workspace_id)
        return row["role"]

    @staticmethod
    def _lock_workspace(connection, workspace_id: str) -> None:
        row = connection.execute(
            "SELECT id FROM cp_workspaces WHERE id=%s FOR UPDATE", (workspace_id,)
        ).fetchone()
        if row is None:
            raise WorkspaceNotFound(workspace_id)

    def consume_oidc_auth_attempt(
        self,
        source_address: str,
        *,
        purpose: Literal["callback", "refresh"] = "callback",
        now: datetime | None = None,
    ) -> None:
        """Apply a cross-instance OIDC quota without retaining source IPs."""
        if purpose not in {"callback", "refresh"}:
            raise ValueError("Unsupported OIDC rate-limit purpose.")
        if not isinstance(source_address, str) or not source_address or len(source_address) > 64:
            source_address = "unknown"
        occurred_at = now or datetime.now(UTC)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        occurred_at = occurred_at.astimezone(UTC)
        source_reference = _oidc_rate_source_reference(
            self.audit_hash_key, source_address, purpose
        )
        lock_key = int.from_bytes(bytes.fromhex(source_reference[:16]), "big", signed=True)
        with self._connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            cutoff = occurred_at - _OIDC_CALLBACK_RATE_WINDOW
            recent = connection.execute(
                """SELECT occurred_at FROM cp_oidc_callback_rate_limits
                   WHERE source_reference=%s AND occurred_at>%s
                   ORDER BY occurred_at ASC LIMIT %s""",
                (source_reference, cutoff, _OIDC_CALLBACK_RATE_LIMIT),
            ).fetchall()
            if len(recent) >= _OIDC_CALLBACK_RATE_LIMIT:
                retry_after = math.ceil(
                    (recent[0]["occurred_at"] + _OIDC_CALLBACK_RATE_WINDOW - occurred_at).total_seconds()
                )
                raise RateLimitExceeded(retry_after, "Sign-in is temporarily rate limited.")
            connection.execute(
                "INSERT INTO cp_oidc_callback_rate_limits(source_reference, occurred_at) VALUES (%s, %s)",
                (source_reference, occurred_at),
            )
            connection.execute(
                "DELETE FROM cp_oidc_callback_rate_limits WHERE occurred_at<=%s",
                (occurred_at - timedelta(days=2),),
            )

    @staticmethod
    def _purge_expired_audit_events(
        connection, workspace_id: str, *, now: datetime
    ) -> tuple[int, int]:
        retention = connection.execute(
            "SELECT audit_retention_days FROM cp_workspaces WHERE id=%s",
            (workspace_id,),
        ).fetchone()
        if retention is None:
            raise WorkspaceNotFound(workspace_id)
        cutoff = now - timedelta(days=int(retention["audit_retention_days"]))
        control_events = connection.execute(
            "DELETE FROM cp_audit_events WHERE workspace_id=%s AND occurred_at<%s",
            (workspace_id, cutoff),
        )
        runner_events = connection.execute(
            "DELETE FROM cp_runner_events WHERE workspace_id=%s AND received_at<%s",
            (workspace_id, cutoff),
        )
        return control_events.rowcount, runner_events.rowcount

    def purge_expired_audit_events(self) -> tuple[int, int]:
        """Purge expired workspace and runner audit rows once across app workers."""
        now = datetime.now(UTC)
        control_count = 0
        runner_count = 0
        with self._connect() as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                (_AUDIT_RETENTION_SWEEP_LOCK_KEY,),
            ).fetchone()
            if not acquired["acquired"]:
                return 0, 0
            workspace_ids = connection.execute(
                "SELECT id FROM cp_workspaces ORDER BY id"
            ).fetchall()
            for row in workspace_ids:
                control_deleted, runner_deleted = self._purge_expired_audit_events(
                    connection, row["id"], now=now
                )
                control_count += control_deleted
                runner_count += runner_deleted
        return control_count, runner_count

    def purge_expired_runner_session_handoffs(self, *, batch_size: int = 500) -> int:
        """Remove expired one-time browser-to-runner grants in bounded batches."""
        if not 1 <= batch_size <= 5000:
            raise ValueError("Handoff purge batch size must be from 1 to 5000.")
        deleted_total = 0
        with self._connect() as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                (_RUNNER_HANDOFF_SWEEP_LOCK_KEY,),
            ).fetchone()
            if not acquired["acquired"]:
                return 0
            while True:
                deleted = connection.execute(
                    """WITH expired AS (
                           SELECT id FROM cp_runner_session_handoffs
                           WHERE expires_at<=clock_timestamp()
                           ORDER BY expires_at LIMIT %s
                       )
                       DELETE FROM cp_runner_session_handoffs AS handoff
                       USING expired WHERE handoff.id=expired.id""",
                    (batch_size,),
                ).rowcount
                deleted_total += deleted
                if deleted < batch_size:
                    break
        return deleted_total

    @staticmethod
    def _check_admin_rate_limit(
        connection,
        *,
        workspace_id: str,
        actor_subject: str,
        action: str,
        limit: int,
        now: datetime,
    ) -> None:
        """Check and record a bounded admin action while the workspace row is locked."""
        if action not in {
            "invitation.create",
            "runner.enrollment.create",
            "runner.credential.rotate",
        }:
            raise ValueError("Unsupported control-plane rate-limit action.")
        cutoff = now - _ADMIN_RATE_WINDOW
        recent = connection.execute(
            """SELECT occurred_at FROM cp_admin_rate_limits
               WHERE workspace_id=%s AND actor_subject=%s AND action=%s AND occurred_at>%s
               ORDER BY occurred_at ASC LIMIT %s""",
            (workspace_id, actor_subject, action, cutoff, limit),
        ).fetchall()
        if len(recent) >= limit:
            retry_after = math.ceil(
                (recent[0]["occurred_at"] + _ADMIN_RATE_WINDOW - now).total_seconds()
            )
            raise RateLimitExceeded(retry_after)
        connection.execute(
            """INSERT INTO cp_admin_rate_limits(workspace_id, actor_subject, action, occurred_at)
               VALUES (%s, %s, %s, %s)""",
            (workspace_id, actor_subject, action, now),
        )
        # Keep the table bounded for active workspaces without a separate cleanup job.
        connection.execute(
            "DELETE FROM cp_admin_rate_limits WHERE workspace_id=%s AND occurred_at<=%s",
            (workspace_id, now - timedelta(days=7)),
        )

    @staticmethod
    def _check_runner_session_rate_limit(
        connection,
        *,
        workspace_id: str,
        runner_id: str,
        actor_subject: str,
        now: datetime,
        limit: int = 30,
    ) -> None:
        """Serialize a single subject/runner quota across control-plane instances."""
        lock_material = f"runner-session:{workspace_id}:{runner_id}:{actor_subject}"
        lock_key = int.from_bytes(
            hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
            "big",
            signed=True,
        )
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
        cutoff = now - timedelta(seconds=60)
        recent = connection.execute(
            """SELECT occurred_at FROM cp_runner_session_rate_limits
               WHERE workspace_id=%s AND runner_id=%s AND actor_subject=%s AND occurred_at>%s
               ORDER BY occurred_at ASC LIMIT %s""",
            (workspace_id, runner_id, actor_subject, cutoff, limit),
        ).fetchall()
        if len(recent) >= limit:
            retry_after = math.ceil(
                (recent[0]["occurred_at"] + timedelta(seconds=60) - now).total_seconds()
            )
            raise RateLimitExceeded(retry_after)
        connection.execute(
            """INSERT INTO cp_runner_session_rate_limits(
                   workspace_id, runner_id, actor_subject, occurred_at
               ) VALUES (%s, %s, %s, %s)""",
            (workspace_id, runner_id, actor_subject, now),
        )
        connection.execute(
            "DELETE FROM cp_runner_session_rate_limits WHERE workspace_id=%s AND runner_id=%s AND occurred_at<=%s",
            (workspace_id, runner_id, now - timedelta(days=2)),
        )

    @staticmethod
    def _check_workspace_create_rate_limit(connection, *, subject: str, now: datetime) -> None:
        """Serialize and cap workspace creation across control-plane instances."""
        lock_material = f"workspace-create:{subject}"
        lock_key = int.from_bytes(
            hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
            "big",
            signed=True,
        )
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
        cutoff = now - _WORKSPACE_CREATE_RATE_WINDOW
        recent = connection.execute(
            """SELECT created_at FROM cp_workspaces
               WHERE created_by=%s AND created_at>%s
               ORDER BY created_at ASC LIMIT %s""",
            (subject, cutoff, _WORKSPACE_CREATE_RATE_LIMIT),
        ).fetchall()
        if len(recent) >= _WORKSPACE_CREATE_RATE_LIMIT:
            retry_after = math.ceil(
                (recent[0]["created_at"] + _WORKSPACE_CREATE_RATE_WINDOW - now).total_seconds()
            )
            raise RateLimitExceeded(retry_after)

    @staticmethod
    def _require_admin(
        role: str, *, allow_owner_invite: bool = False, target_role: str | None = None
    ) -> None:
        if role not in {"Owner", "Admin"}:
            raise MembershipDenied("Workspace owner or admin role is required.")
        if target_role in {"Owner", "Admin"} and not allow_owner_invite:
            raise MembershipDenied("Only an owner can grant the Owner or Admin role.")

    def create_workspace(
        self, principal: Principal, *, name: str, slug: str, now: datetime | None = None
    ) -> dict[str, object]:
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        workspace_id = uuid4().hex
        try:
            with self._connect() as connection:
                self._check_workspace_create_rate_limit(
                    connection, subject=principal.subject, now=timestamp
                )
                connection.execute(
                    "INSERT INTO cp_workspaces(id, name, slug, created_at, created_by) VALUES (%s, %s, %s, %s, %s)",
                    (workspace_id, name, slug, timestamp, principal.subject),
                )
                connection.execute(
                    "INSERT INTO cp_memberships(workspace_id, subject, email, role, created_at) VALUES (%s, %s, %s, 'Owner', %s)",
                    (workspace_id, principal.subject, principal.email, timestamp),
                )
                self._audit(
                    connection,
                    workspace_id=workspace_id,
                    actor_subject=principal.subject,
                    event_type="workspace.created",
                    target_type="workspace",
                    target_id=workspace_id,
                    now=timestamp,
                )
        except Exception as exc:
            try:
                import psycopg

                if isinstance(exc, psycopg.errors.UniqueViolation):
                    raise WorkspaceConflict(
                        "That workspace slug is already in use."
                    ) from exc
            except ImportError:
                pass
            raise
        return {
            "id": workspace_id,
            "name": name,
            "slug": slug,
            "role": "Owner",
            "created_at": timestamp.isoformat(),
        }

    def list_workspaces(self, subject: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT w.id, w.name, w.slug, m.role, w.created_at
                   FROM cp_workspaces w JOIN cp_memberships m ON m.workspace_id=w.id
                   WHERE m.subject=%s ORDER BY w.name, w.id""",
                (subject,),
            ).fetchall()
        return [
            {
                **row,
                "created_at": row["created_at"].isoformat(),
            }
            for row in rows
        ]

    def get_workspace(
        self, workspace_id: str, subject: str
    ) -> dict[str, object] | None:
        self._validate_workspace_id(workspace_id)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT w.id, w.name, w.slug, m.role, w.created_at
                   FROM cp_workspaces w JOIN cp_memberships m ON m.workspace_id=w.id
                   WHERE w.id=%s AND m.subject=%s""",
                (workspace_id, subject),
            ).fetchone()
        if row is None:
            return None
        return {**row, "created_at": row["created_at"].isoformat()}

    def list_members(self, workspace_id: str, subject: str) -> list[dict[str, object]]:
        self._validate_workspace_id(workspace_id)
        with self._connect() as connection:
            self._require_member(connection, workspace_id, subject)
            rows = connection.execute(
                """SELECT subject, email, role, created_at FROM cp_memberships
                   WHERE workspace_id=%s ORDER BY email, subject""",
                (workspace_id,),
            ).fetchall()
        return [
            {
                **row,
                "audit_subject_id": self.audit_subject_reference(row["subject"]),
                "created_at": row["created_at"].isoformat(),
            }
            for row in rows
        ]

    def create_invitation(
        self,
        workspace_id: str,
        principal: Principal,
        *,
        email: str,
        role: WorkspaceRole,
        token: str,
        expires_at: datetime,
        now: datetime | None = None,
    ) -> dict[str, object]:
        self._validate_workspace_id(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        expires_at = expires_at.astimezone(UTC)
        if (
            not token
            or len(token) < 32
            or expires_at <= timestamp
            or expires_at > timestamp + timedelta(days=7)
        ):
            raise ValueError("Invitation token and expiry are invalid.")
        invitation_id = uuid4().hex
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(
                actor_role, allow_owner_invite=actor_role == "Owner", target_role=role
            )
            self._check_admin_rate_limit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                action="invitation.create",
                limit=_INVITATION_RATE_LIMIT,
                now=timestamp,
            )
            existing = connection.execute(
                "SELECT 1 FROM cp_memberships WHERE workspace_id=%s AND email=%s",
                (workspace_id, email),
            ).fetchone()
            if existing:
                raise WorkspaceConflict(
                    "That email already belongs to a workspace member."
                )
            superseded = connection.execute(
                """UPDATE cp_invitations SET revoked_at=%s
                   WHERE workspace_id=%s AND email=%s AND accepted_at IS NULL AND revoked_at IS NULL
                   RETURNING id""",
                (timestamp, workspace_id, email),
            ).fetchall()
            for previous in superseded:
                self._audit(
                    connection,
                    workspace_id=workspace_id,
                    actor_subject=principal.subject,
                    event_type="invitation.superseded",
                    target_type="invitation",
                    target_id=previous["id"],
                    now=timestamp,
                )
            connection.execute(
                """INSERT INTO cp_invitations(
                    id, workspace_id, email, role, token_hash, created_by, created_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    invitation_id,
                    workspace_id,
                    email,
                    role,
                    token_hash,
                    principal.subject,
                    timestamp,
                    expires_at,
                ),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="invitation.created",
                target_type="invitation",
                target_id=invitation_id,
                now=timestamp,
            )
        return {
            "id": invitation_id,
            "workspace_id": workspace_id,
            "email": email,
            "role": role,
            "expires_at": expires_at.astimezone(UTC).isoformat(),
            "accepted_at": None,
            "revoked_at": None,
        }

    def list_invitations(
        self, workspace_id: str, subject: str
    ) -> list[dict[str, object]]:
        self._validate_workspace_id(workspace_id)
        with self._connect() as connection:
            role = self._require_member(connection, workspace_id, subject)
            self._require_admin(role)
            rows = connection.execute(
                """SELECT id, email, role, created_by, created_at, expires_at, accepted_at, revoked_at
                   FROM cp_invitations WHERE workspace_id=%s ORDER BY created_at DESC, id""",
                (workspace_id,),
            ).fetchall()
        return [
            {
                **row,
                **{
                    key: row[key].isoformat() if row[key] is not None else None
                    for key in ("created_at", "expires_at", "accepted_at", "revoked_at")
                },
            }
            for row in rows
        ]

    def revoke_invitation(
        self,
        workspace_id: str,
        invitation_id: str,
        principal: Principal,
        *,
        now: datetime | None = None,
    ) -> None:
        self._validate_workspace_id(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(actor_role)
            cursor = connection.execute(
                """UPDATE cp_invitations SET revoked_at=%s
                   WHERE id=%s AND workspace_id=%s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at>%s""",
                (timestamp, invitation_id, workspace_id, timestamp),
            )
            if cursor.rowcount != 1:
                raise InvitationInvalid(
                    "Invitation is missing, expired, accepted, or already revoked."
                )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="invitation.revoked",
                target_type="invitation",
                target_id=invitation_id,
                now=timestamp,
            )

    def redeem_invitation(
        self,
        invitation_id: str,
        token: str,
        principal: Principal,
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        if not _SAFE_WORKSPACE_ID.fullmatch(invitation_id):
            raise InvitationInvalid("Invitation is invalid or expired.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            lookup = connection.execute(
                "SELECT workspace_id FROM cp_invitations WHERE id=%s", (invitation_id,)
            ).fetchone()
            if lookup is None:
                raise InvitationInvalid("Invitation is invalid or expired.")
            self._lock_workspace(connection, lookup["workspace_id"])
            invitation = connection.execute(
                "SELECT * FROM cp_invitations WHERE id=%s FOR UPDATE", (invitation_id,)
            ).fetchone()
            if invitation is None:
                raise InvitationInvalid("Invitation is invalid or expired.")
            if (
                not hmac.compare_digest(invitation["token_hash"], supplied_hash)
                or invitation["accepted_at"] is not None
                or invitation["revoked_at"] is not None
                or invitation["expires_at"] <= timestamp
                or invitation["email"] != principal.email
            ):
                raise InvitationInvalid(
                    "Invitation is invalid, expired, or does not match this verified email."
                )
            already_member = connection.execute(
                "SELECT 1 FROM cp_memberships WHERE workspace_id=%s AND (subject=%s OR email=%s)",
                (invitation["workspace_id"], principal.subject, principal.email),
            ).fetchone()
            if already_member:
                raise InvitationInvalid(
                    "This identity is already a member of the workspace."
                )
            connection.execute(
                """INSERT INTO cp_memberships(workspace_id, subject, email, role, created_at)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    invitation["workspace_id"],
                    principal.subject,
                    principal.email,
                    invitation["role"],
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE cp_invitations SET accepted_at=%s WHERE id=%s",
                (timestamp, invitation_id),
            )
            self._audit(
                connection,
                workspace_id=invitation["workspace_id"],
                actor_subject=principal.subject,
                event_type="invitation.redeemed",
                target_type="invitation",
                target_id=invitation_id,
                now=timestamp,
            )
        return {
            "workspace_id": invitation["workspace_id"],
            "role": invitation["role"],
        }

    def change_member_role(
        self,
        workspace_id: str,
        target_subject: str,
        principal: Principal,
        *,
        role: WorkspaceRole,
        now: datetime | None = None,
    ) -> None:
        self._validate_workspace_id(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(
                actor_role,
                allow_owner_invite=actor_role == "Owner",
                target_role=role,
            )
            target = connection.execute(
                "SELECT role FROM cp_memberships WHERE workspace_id=%s AND subject=%s FOR UPDATE",
                (workspace_id, target_subject),
            ).fetchone()
            if target is None:
                raise WorkspaceNotFound(workspace_id)
            if target["role"] in {"Owner", "Admin"} and actor_role != "Owner":
                raise MembershipDenied(
                    "Only an owner can change an owner or admin role."
                )
            if target["role"] == "Owner" and role != "Owner":
                owners = connection.execute(
                    "SELECT COUNT(*) AS count FROM cp_memberships WHERE workspace_id=%s AND role='Owner'",
                    (workspace_id,),
                ).fetchone()["count"]
                if owners <= 1:
                    raise WorkspaceConflict(
                        "A workspace must retain at least one owner."
                    )
            connection.execute(
                "UPDATE cp_memberships SET role=%s, authz_generation=gen_random_uuid()::text WHERE workspace_id=%s AND subject=%s",
                (role, workspace_id, target_subject),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="membership.role_changed",
                target_type="membership",
                target_id=target_subject,
                now=timestamp,
            )

    def remove_member(
        self,
        workspace_id: str,
        target_subject: str,
        principal: Principal,
        *,
        now: datetime | None = None,
    ) -> None:
        self._validate_workspace_id(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(actor_role)
            target = connection.execute(
                "SELECT role FROM cp_memberships WHERE workspace_id=%s AND subject=%s FOR UPDATE",
                (workspace_id, target_subject),
            ).fetchone()
            if target is None:
                raise WorkspaceNotFound(workspace_id)
            if target["role"] in {"Owner", "Admin"} and actor_role != "Owner":
                raise MembershipDenied("Only an owner can remove an owner or admin.")
            if target["role"] == "Owner":
                owners = connection.execute(
                    "SELECT COUNT(*) AS count FROM cp_memberships WHERE workspace_id=%s AND role='Owner'",
                    (workspace_id,),
                ).fetchone()["count"]
                if owners <= 1:
                    raise WorkspaceConflict(
                        "Transfer ownership before removing the last owner."
                    )
            connection.execute(
                "DELETE FROM cp_memberships WHERE workspace_id=%s AND subject=%s",
                (workspace_id, target_subject),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="membership.removed",
                target_type="membership",
                target_id=target_subject,
                now=timestamp,
            )

    def list_audit_events(
        self, workspace_id: str, subject: str, *, limit: int = 100
    ) -> list[dict[str, object]]:
        self._validate_workspace_id(workspace_id)
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        with self._connect() as connection:
            role = self._require_member(connection, workspace_id, subject)
            self._require_admin(role)
            self._purge_expired_audit_events(
                connection, workspace_id, now=datetime.now(UTC)
            )
            rows = connection.execute(
                """SELECT id, actor_subject, event_type, target_type, target_id, occurred_at
                   FROM cp_audit_events WHERE workspace_id=%s
                   ORDER BY occurred_at DESC, id LIMIT %s""",
                (workspace_id, limit),
            ).fetchall()
            runner_rows = connection.execute(
                """SELECT runner_id, event_id, sequence, run_id, case_id,
                          event_type, occurred_at, payload
                   FROM cp_runner_events WHERE workspace_id=%s
                   ORDER BY occurred_at DESC, sequence DESC LIMIT %s""",
                (workspace_id, limit),
            ).fetchall()
        combined = [
            {**row, "source": "control_plane", "occurred_at": row["occurred_at"].isoformat()}
            for row in rows
        ]
        for row in runner_rows:
            payload = row["payload"]
            if isinstance(payload, str):
                import json

                payload = json.loads(payload)
            combined.append(
                {
                    "id": row["event_id"],
                    "event_id": row["event_id"],
                    "sequence": row["sequence"],
                    "actor_subject": payload.get("actor_id") or f"runner:{row['runner_id']}",
                    "actor_role": payload.get("actor_role"),
                    "event_type": row["event_type"],
                    "target_type": "support_run",
                    "target_id": row["run_id"],
                    "run_id": row["run_id"],
                    "case_id": row["case_id"],
                    "runner_id": row["runner_id"],
                    "from_status": payload.get("from_status"),
                    "to_status": payload.get("to_status"),
                    "decision_version": payload.get("decision_version"),
                    "score": payload.get("score"),
                    "outcome": payload.get("outcome"),
                    "model_calls_delta": payload.get("model_calls_delta"),
                    "source": "runner",
                    "occurred_at": row["occurred_at"].isoformat(),
                }
            )
        combined.sort(key=lambda event: (event["occurred_at"], event.get("sequence", 0)), reverse=True)
        return combined[:limit]

    def runner_event_storage_report(
        self, workspace_id: str, subject: str
    ) -> dict[str, object]:
        """Return workspace-scoped aggregate storage metadata without event payloads."""
        self._validate_workspace_id(workspace_id)
        with self._connect() as connection:
            role = self._require_member(connection, workspace_id, subject)
            self._require_admin(role)
            self._purge_expired_audit_events(
                connection, workspace_id, now=datetime.now(UTC)
            )
            retention = connection.execute(
                "SELECT audit_retention_days FROM cp_workspaces WHERE id=%s",
                (workspace_id,),
            ).fetchone()
            total = connection.execute(
                """SELECT COUNT(*) AS row_count, MIN(received_at) AS oldest_received_at,
                          MAX(received_at) AS newest_received_at
                   FROM cp_runner_events WHERE workspace_id=%s""",
                (workspace_id,),
            ).fetchone()
            groups = connection.execute(
                """SELECT event_type, COUNT(*) AS row_count,
                          MIN(received_at) AS oldest_received_at,
                          MAX(received_at) AS newest_received_at
                   FROM cp_runner_events WHERE workspace_id=%s
                   GROUP BY event_type ORDER BY event_type""",
                (workspace_id,),
            ).fetchall()
            control_total = connection.execute(
                """SELECT COUNT(*) AS row_count, MIN(occurred_at) AS oldest_occurred_at,
                          MAX(occurred_at) AS newest_occurred_at
                   FROM cp_audit_events WHERE workspace_id=%s""",
                (workspace_id,),
            ).fetchone()
            control_groups = connection.execute(
                """SELECT event_type, COUNT(*) AS row_count,
                          MIN(occurred_at) AS oldest_occurred_at,
                          MAX(occurred_at) AS newest_occurred_at
                   FROM cp_audit_events WHERE workspace_id=%s
                   GROUP BY event_type ORDER BY event_type""",
                (workspace_id,),
            ).fetchall()

        def iso(value: object) -> str | None:
            return value.isoformat() if isinstance(value, datetime) else None

        return {
            "scope": "workspace_audit_metadata",
            "payloads_included": False,
            "retention_policy": "workspace_days",
            "retention_days": int(retention["audit_retention_days"]),
            "row_count": int(total["row_count"]),
            "oldest_received_at": iso(total["oldest_received_at"]),
            "newest_received_at": iso(total["newest_received_at"]),
            "by_event_type": [
                {
                    "event_type": row["event_type"],
                    "row_count": int(row["row_count"]),
                    "oldest_received_at": iso(row["oldest_received_at"]),
                    "newest_received_at": iso(row["newest_received_at"]),
                }
                for row in groups
            ],
            "control_plane": {
                "row_count": int(control_total["row_count"]),
                "oldest_occurred_at": iso(control_total["oldest_occurred_at"]),
                "newest_occurred_at": iso(control_total["newest_occurred_at"]),
                "by_event_type": [
                    {
                        "event_type": row["event_type"],
                        "row_count": int(row["row_count"]),
                        "oldest_occurred_at": iso(row["oldest_occurred_at"]),
                        "newest_occurred_at": iso(row["newest_occurred_at"]),
                    }
                    for row in control_groups
                ],
            },
        }

    def set_audit_retention(
        self,
        workspace_id: str,
        subject: str,
        retention_days: int,
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        self._validate_workspace_id(workspace_id)
        if isinstance(retention_days, bool) or not 30 <= retention_days <= 3650:
            raise ValueError("Audit retention must be between 30 and 3650 days.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            role = self._require_member(connection, workspace_id, subject)
            self._require_admin(role)
            connection.execute(
                "UPDATE cp_workspaces SET audit_retention_days=%s WHERE id=%s",
                (retention_days, workspace_id),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=subject,
                event_type="audit.retention_changed",
                target_type="workspace",
                target_id=workspace_id,
                now=timestamp,
            )
            purged_control, purged_runner = self._purge_expired_audit_events(
                connection, workspace_id, now=timestamp
            )
        return {
            "retention_days": retention_days,
            "purged_control_events": purged_control,
            "purged_runner_events": purged_runner,
        }

    def record_runner_events(
        self,
        runner_id: str,
        token: str,
        events: list[dict[str, object]],
        *,
        now: datetime | None = None,
    ) -> list[str]:
        """Authenticate and idempotently persist a bounded metadata event batch."""
        if (
            not _SAFE_WORKSPACE_ID.fullmatch(runner_id)
            or len(token) < 32
            or not 1 <= len(events) <= 100
        ):
            raise RunnerCredentialInvalid("Runner event delivery is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        accepted: list[str] = []
        with self._connect() as connection:
            runner = connection.execute(
                """SELECT workspace_id, token_hash, previous_token_hash,
                          previous_token_expires_at, expires_at, revoked_at,
                          last_event_sequence
                   FROM cp_runners WHERE id=%s FOR UPDATE""",
                (runner_id,),
            ).fetchone()
            if (
                runner is None
                or not _runner_credential_matches(
                    runner, supplied_hash, now=timestamp
                )
            ):
                raise RunnerCredentialInvalid("Runner credential is invalid.")
            last_event_sequence = int(runner["last_event_sequence"])

            cutoff = timestamp - _RUNNER_EVENT_RATE_WINDOW
            recent = connection.execute(
                """SELECT COUNT(*) AS count, MIN(received_at) AS oldest
                   FROM cp_runner_events
                   WHERE workspace_id=%s AND runner_id=%s AND received_at>%s""",
                (runner["workspace_id"], runner_id, cutoff),
            ).fetchone()
            recent_count = int(recent["count"])
            new_event_count = 0

            for event in events:
                event_hash = self._runner_event_payload_hash(event)
                existing = connection.execute(
                    """SELECT payload_hash FROM cp_runner_events
                       WHERE workspace_id=%s AND runner_id=%s AND event_id=%s""",
                    (runner["workspace_id"], runner_id, event["event_id"]),
                ).fetchone()
                if existing is not None:
                    if not hmac.compare_digest(existing["payload_hash"], event_hash):
                        raise WorkspaceConflict("A runner event ID was reused with different metadata.")
                    accepted.append(str(event["event_id"]))
                    continue
                sequence_owner = connection.execute(
                    """SELECT event_id FROM cp_runner_events
                       WHERE workspace_id=%s AND runner_id=%s AND sequence=%s""",
                    (runner["workspace_id"], runner_id, event["sequence"]),
                ).fetchone()
                if sequence_owner is not None:
                    raise WorkspaceConflict("A runner event sequence was reused.")
                sequence = int(event["sequence"])
                if sequence <= last_event_sequence:
                    # The payload may already have expired under workspace
                    # retention. Acknowledge and discard it; never reinsert it
                    # as a new event after its original row has been purged.
                    accepted.append(str(event["event_id"]))
                    continue
                if recent_count + new_event_count >= _RUNNER_EVENT_RATE_LIMIT:
                    oldest = recent["oldest"] or timestamp
                    retry_after = math.ceil(
                        (oldest + _RUNNER_EVENT_RATE_WINDOW - timestamp).total_seconds()
                    )
                    raise RateLimitExceeded(retry_after)
                occurred_at = event["occurred_at"]
                if isinstance(occurred_at, str):
                    occurred_at = datetime.fromisoformat(occurred_at)
                case_reference = self.runner_case_reference(
                    str(runner["workspace_id"]), str(event["case_id"])
                )
                sanitized_event = {**event, "case_id": case_reference}
                connection.execute(
                    """INSERT INTO cp_runner_events(
                        workspace_id, runner_id, event_id, sequence, run_id, case_id,
                        event_type, occurred_at, payload, payload_hash, received_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        runner["workspace_id"], runner_id, event["event_id"],
                        event["sequence"], event["run_id"], case_reference,
                        event["event_type"], occurred_at, self._jsonb(sanitized_event),
                        event_hash, timestamp,
                    ),
                )
                accepted.append(str(event["event_id"]))
                new_event_count += 1
                last_event_sequence = sequence
            if new_event_count:
                connection.execute(
                    "UPDATE cp_runners SET last_event_sequence=%s WHERE id=%s",
                    (last_event_sequence, runner_id),
                )
                self._purge_expired_audit_events(
                    connection, runner["workspace_id"], now=timestamp
                )
        return accepted

    def create_runner_enrollment(
        self,
        workspace_id: str,
        principal: Principal,
        *,
        name: str,
        token: str,
        app_url: str | None = None,
        expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        self._validate_workspace_id(workspace_id)
        display_name = name.strip()
        if not display_name or len(display_name) > 100 or len(token) < 32:
            raise ValueError("Runner name or enrollment token is invalid.")
        normalized_app_url = normalize_runner_application_url(app_url)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        expiration = (expires_at or timestamp + timedelta(days=90)).astimezone(UTC)
        if expiration <= timestamp or expiration > timestamp + timedelta(days=90):
            raise ValueError("Runner credential expiry must be within 90 days.")
        runner_id = uuid4().hex
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(actor_role)
            self._check_admin_rate_limit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                action="runner.enrollment.create",
                limit=_RUNNER_ENROLLMENT_RATE_LIMIT,
                now=timestamp,
            )
            connection.execute(
                """INSERT INTO cp_runners(
                    id, workspace_id, name, token_hash, created_by, created_at, expires_at, app_url
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    runner_id,
                    workspace_id,
                    display_name,
                    token_hash,
                    principal.subject,
                    timestamp,
                    expiration,
                    normalized_app_url,
                ),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="runner.enrollment_created",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
        return {
            "id": runner_id,
            "workspace_id": workspace_id,
            "name": display_name,
            "created_by": principal.subject,
            "created_at": timestamp.isoformat(),
            "expires_at": expiration.isoformat(),
            "app_url": normalized_app_url,
            "last_heartbeat_at": None,
            "revoked_at": None,
        }

    def list_runners(
        self, workspace_id: str, subject: str
    ) -> list[dict[str, object]]:
        self._validate_workspace_id(workspace_id)
        with self._connect() as connection:
            self._require_member(connection, workspace_id, subject)
            rows = connection.execute(
                """SELECT id, name, created_by, created_at, expires_at,
                          last_heartbeat_at, revoked_at, app_url
                   FROM cp_runners WHERE workspace_id=%s ORDER BY created_at, id""",
                (workspace_id,),
            ).fetchall()
        return [
            {
                **row,
                **{
                    key: row[key].isoformat() if row[key] is not None else None
                    for key in (
                        "created_at",
                        "expires_at",
                        "last_heartbeat_at",
                        "revoked_at",
                    )
                },
            }
            for row in rows
        ]

    def rotate_runner_credential(
        self,
        workspace_id: str,
        runner_id: str,
        principal: Principal,
        *,
        token: str,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Rotate a runner secret and briefly accept the immediately previous token."""
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id) or len(token) < 32:
            raise WorkspaceNotFound(runner_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            self._require_admin(
                self._require_member(connection, workspace_id, principal.subject)
            )
            self._check_admin_rate_limit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                action="runner.credential.rotate",
                limit=_RUNNER_CREDENTIAL_ROTATION_RATE_LIMIT,
                now=timestamp,
            )
            runner = connection.execute(
                """SELECT id, name, token_hash, expires_at, revoked_at, app_url
                   FROM cp_runners WHERE id=%s AND workspace_id=%s FOR UPDATE""",
                (runner_id, workspace_id),
            ).fetchone()
            if (
                runner is None
                or runner["revoked_at"] is not None
                or runner["expires_at"] <= timestamp
            ):
                raise WorkspaceNotFound(runner_id)
            previous_expiry = min(
                timestamp + _RUNNER_CREDENTIAL_OVERLAP, runner["expires_at"]
            )
            connection.execute(
                """UPDATE cp_runners
                   SET previous_token_hash=token_hash,
                       previous_token_expires_at=%s,
                       token_hash=%s
                   WHERE id=%s AND workspace_id=%s""",
                (
                    previous_expiry,
                    hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    runner_id,
                    workspace_id,
                ),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="runner.credential_rotated",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
        return {
            "id": runner["id"],
            "workspace_id": workspace_id,
            "name": runner["name"],
            "expires_at": runner["expires_at"].isoformat(),
            "previous_credential_expires_at": previous_expiry.isoformat(),
            "app_url": runner["app_url"],
        }

    def authorize_runner_session(
        self,
        workspace_id: str,
        runner_id: str,
        subject: str,
        *,
        now: datetime | None = None,
    ) -> RunnerSessionGrant:
        """Read the role, membership generation, and runner before issuing a token."""
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT m.role, m.authz_generation, r.expires_at, r.revoked_at
                   FROM cp_memberships AS m
                   JOIN cp_runners AS r ON r.workspace_id=m.workspace_id
                   WHERE m.workspace_id=%s AND m.subject=%s AND r.id=%s
                   FOR SHARE OF m, r""",
                (workspace_id, subject, runner_id),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or row["expires_at"] <= timestamp
            ):
                raise WorkspaceNotFound(workspace_id)
            self._check_runner_session_rate_limit(
                connection,
                workspace_id=workspace_id,
                runner_id=runner_id,
                actor_subject=subject,
                now=timestamp,
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=subject,
                event_type="runner.session_issued",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
            return RunnerSessionGrant(
                role=row["role"],
                membership_generation=row["authz_generation"],
            )

    def create_runner_session_handoff(
        self,
        workspace_id: str,
        runner_id: str,
        principal: Principal,
        *,
        code: str,
        now: datetime | None = None,
        ttl: timedelta = timedelta(seconds=60),
    ) -> datetime:
        """Create a short-lived, hashed, single-use runner handoff code."""
        self._validate_workspace_id(workspace_id)
        if (
            not _SAFE_WORKSPACE_ID.fullmatch(runner_id)
            or not principal.subject
            or principal.expires_at is None
            or not 32 <= len(code) <= 128
            or ttl <= timedelta(0)
            or ttl > timedelta(minutes=2)
        ):
            raise RunnerHandoffInvalid("Runner handoff is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        identity_expiry = datetime.fromtimestamp(principal.expires_at, UTC)
        expires_at = min(timestamp + ttl, identity_expiry - timedelta(seconds=40))
        if expires_at <= timestamp + timedelta(seconds=30):
            raise RunnerHandoffInvalid("Runner handoff is invalid.")
        token_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT m.role, m.authz_generation, r.expires_at, r.revoked_at
                   FROM cp_memberships AS m
                   JOIN cp_runners AS r ON r.workspace_id=m.workspace_id
                   WHERE m.workspace_id=%s AND m.subject=%s AND r.id=%s
                   FOR SHARE OF m, r""",
                (workspace_id, principal.subject, runner_id),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or row["expires_at"] <= timestamp
            ):
                raise WorkspaceNotFound(workspace_id)
            self._check_runner_session_rate_limit(
                connection,
                workspace_id=workspace_id,
                runner_id=runner_id,
                actor_subject=principal.subject,
                now=timestamp,
            )
            connection.execute(
                """INSERT INTO cp_runner_session_handoffs(
                       id, workspace_id, runner_id, subject, email,
                       membership_generation, token_hash, identity_expires_at,
                       created_at, expires_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    uuid4().hex,
                    workspace_id,
                    runner_id,
                    principal.subject,
                    principal.email,
                    row["authz_generation"],
                    token_hash,
                    identity_expiry,
                    timestamp,
                    expires_at,
                ),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="runner.session_handoff_issued",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
            # Handoff codes are valid for at most a minute. Reclaim old codes in
            # bounded batches so abandoned popups cannot grow this table forever.
            connection.execute(
                """WITH expired AS (
                       SELECT id FROM cp_runner_session_handoffs
                       WHERE expires_at<=%s
                       ORDER BY expires_at LIMIT 500
                   )
                   DELETE FROM cp_runner_session_handoffs AS handoff
                   USING expired WHERE handoff.id=expired.id""",
                (timestamp,),
            )
            return expires_at

    def redeem_runner_session_handoff(
        self,
        code: str,
        *,
        workspace_id: str,
        runner_id: str,
        now: datetime | None = None,
    ) -> RunnerSessionHandoffGrant:
        """Atomically consume a handoff code and recheck its membership binding."""
        if (
            not _SAFE_WORKSPACE_ID.fullmatch(workspace_id)
            or not _SAFE_WORKSPACE_ID.fullmatch(runner_id)
            or not isinstance(code, str)
            or not 32 <= len(code) <= 128
        ):
            raise RunnerHandoffInvalid("Runner handoff is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        token_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            handoff = connection.execute(
                """SELECT id, workspace_id, runner_id, subject, email,
                          membership_generation, identity_expires_at, expires_at,
                          redeemed_at
                   FROM cp_runner_session_handoffs
                   WHERE token_hash=%s FOR UPDATE""",
                (token_hash,),
            ).fetchone()
            if (
                handoff is None
                or handoff["redeemed_at"] is not None
                or handoff["expires_at"] <= timestamp
                or handoff["identity_expires_at"] <= timestamp + timedelta(seconds=30)
                or handoff["workspace_id"] != workspace_id
                or handoff["runner_id"] != runner_id
            ):
                raise RunnerHandoffInvalid("Runner handoff is invalid or expired.")
            current = connection.execute(
                """SELECT m.role, m.authz_generation, r.expires_at, r.revoked_at
                   FROM cp_memberships AS m
                   JOIN cp_runners AS r ON r.workspace_id=m.workspace_id
                   WHERE m.workspace_id=%s AND m.subject=%s AND r.id=%s
                   FOR SHARE OF m, r""",
                (workspace_id, handoff["subject"], runner_id),
            ).fetchone()
            if (
                current is None
                or current["revoked_at"] is not None
                or current["expires_at"] <= timestamp
                or not hmac.compare_digest(
                    current["authz_generation"], handoff["membership_generation"]
                )
            ):
                raise RunnerHandoffInvalid("Runner handoff is invalid or expired.")
            connection.execute(
                """UPDATE cp_runner_session_handoffs SET redeemed_at=%s
                   WHERE id=%s AND redeemed_at IS NULL""",
                (timestamp, handoff["id"]),
            )
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=handoff["subject"],
                event_type="runner.session_handoff_redeemed",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
            return RunnerSessionHandoffGrant(
                workspace_id=workspace_id,
                runner_id=runner_id,
                subject=handoff["subject"],
                email=handoff["email"],
                role=current["role"],
                membership_generation=current["authz_generation"],
                identity_expires_at=handoff["identity_expires_at"],
            )

    def authorize_runner_action(
        self,
        workspace_id: str,
        runner_id: str,
        subject: str,
        action: str,
        *,
        membership_generation: str,
        now: datetime | None = None,
    ) -> str:
        """Recheck current membership and runner state for a protected action."""
        allowed_roles = _RUNNER_ACTION_ROLES.get(action)
        if allowed_roles is None:
            raise MembershipDenied("Workspace action is not permitted.")
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(workspace_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT m.role, m.authz_generation, r.expires_at, r.revoked_at
                   FROM cp_memberships AS m
                   JOIN cp_runners AS r ON r.workspace_id=m.workspace_id
                   WHERE m.workspace_id=%s AND m.subject=%s AND r.id=%s
                   FOR SHARE OF m, r""",
                (workspace_id, subject, runner_id),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or row["expires_at"] <= timestamp
                or not isinstance(membership_generation, str)
                or not hmac.compare_digest(
                    row["authz_generation"], membership_generation
                )
            ):
                raise WorkspaceNotFound(workspace_id)
            if row["role"] not in allowed_roles:
                raise MembershipDenied("Current workspace role cannot perform this action.")
            if action == "publish_ticket_reply":
                self._audit(
                    connection,
                    workspace_id=workspace_id,
                    actor_subject=subject,
                    event_type="runner.external_write_authorized",
                    target_type="runner",
                    target_id=runner_id,
                    now=timestamp,
                )
            return row["role"]

    def revoke_runner(
        self,
        workspace_id: str,
        runner_id: str,
        principal: Principal,
        *,
        now: datetime | None = None,
    ) -> None:
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(runner_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            actor_role = self._require_member(
                connection, workspace_id, principal.subject
            )
            self._require_admin(actor_role)
            cursor = connection.execute(
                """UPDATE cp_runners SET revoked_at=%s
                   WHERE id=%s AND workspace_id=%s AND revoked_at IS NULL""",
                (timestamp, runner_id, workspace_id),
            )
            if cursor.rowcount != 1:
                raise WorkspaceNotFound(runner_id)
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="runner.revoked",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )

    def set_runner_app_url(
        self,
        workspace_id: str,
        runner_id: str,
        principal: Principal,
        app_url: str | None,
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(runner_id)
        normalized_app_url = normalize_runner_application_url(app_url)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._lock_workspace(connection, workspace_id)
            self._require_admin(
                self._require_member(connection, workspace_id, principal.subject)
            )
            cursor = connection.execute(
                "UPDATE cp_runners SET app_url=%s WHERE id=%s AND workspace_id=%s",
                (normalized_app_url, runner_id, workspace_id),
            )
            if cursor.rowcount != 1:
                raise WorkspaceNotFound(runner_id)
            self._audit(
                connection,
                workspace_id=workspace_id,
                actor_subject=principal.subject,
                event_type="runner.application_url_changed",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
            row = connection.execute(
                "SELECT id, app_url FROM cp_runners WHERE id=%s AND workspace_id=%s",
                (runner_id, workspace_id),
            ).fetchone()
        return {"id": row["id"], "app_url": row["app_url"]}

    def record_runner_heartbeat(
        self,
        runner_id: str,
        token: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id) or len(token) < 32:
            raise RunnerCredentialInvalid("Runner credential is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT token_hash, previous_token_hash,
                          previous_token_expires_at, expires_at, revoked_at,
                          last_heartbeat_at
                   FROM cp_runners WHERE id=%s FOR UPDATE""",
                (runner_id,),
            ).fetchone()
            if (
                row is None
                or not _runner_credential_matches(
                    row, supplied_hash, now=timestamp
                )
            ):
                raise RunnerCredentialInvalid("Runner credential is invalid.")
            last_heartbeat = row.get("last_heartbeat_at")
            if last_heartbeat is not None:
                retry_after = math.ceil(
                    (last_heartbeat + timedelta(seconds=15) - timestamp).total_seconds()
                )
                if retry_after > 0:
                    raise RateLimitExceeded(retry_after)
            connection.execute(
                "UPDATE cp_runners SET last_heartbeat_at=%s WHERE id=%s",
                (timestamp, runner_id),
            )
        return {
            "runner_id": runner_id,
            "last_heartbeat_at": timestamp.isoformat(),
            "expires_at": row["expires_at"].isoformat(),
            "credential_renewal_due": row["expires_at"] <= timestamp + _RUNNER_RENEWAL_WINDOW,
        }

    def renew_runner_credential(
        self,
        runner_id: str,
        current_token: str,
        proposed_token: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Idempotently rotate a runner token and extend its enrollment by 90 days."""
        if (
            not _SAFE_WORKSPACE_ID.fullmatch(runner_id)
            or len(current_token) < 32
            or len(proposed_token) < 32
            or current_token == proposed_token
        ):
            raise RunnerCredentialInvalid("Runner credential renewal is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        current_hash = hashlib.sha256(current_token.encode("utf-8")).hexdigest()
        proposed_hash = hashlib.sha256(proposed_token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            row = connection.execute(
                """SELECT id, workspace_id, token_hash, previous_token_hash,
                          previous_token_expires_at, expires_at, revoked_at
                   FROM cp_runners WHERE id=%s FOR UPDATE""",
                (runner_id,),
            ).fetchone()
            if row is None or row["revoked_at"] is not None:
                raise RunnerCredentialInvalid("Runner credential is invalid.")

            # A timed-out response can be retried with the same pending token.
            # Confirm it only while the old credential is still in its overlap.
            if (
                row["token_hash"] == proposed_hash
                and row["previous_token_hash"] == current_hash
                and row["previous_token_expires_at"] is not None
                and row["previous_token_expires_at"] > timestamp
            ):
                return {
                    "runner_id": runner_id,
                    "expires_at": row["expires_at"].isoformat(),
                    "credential_renewed": True,
                }

            if row["token_hash"] != current_hash or row["expires_at"] <= timestamp:
                raise RunnerCredentialInvalid("Runner credential is invalid.")
            if row["expires_at"] > timestamp + _RUNNER_RENEWAL_WINDOW:
                return {
                    "runner_id": runner_id,
                    "expires_at": row["expires_at"].isoformat(),
                    "credential_renewed": False,
                }

            expiration = timestamp + _RUNNER_ENROLLMENT_DURATION
            previous_expiry = min(timestamp + _RUNNER_CREDENTIAL_OVERLAP, expiration)
            connection.execute(
                """UPDATE cp_runners
                   SET previous_token_hash=token_hash,
                       previous_token_expires_at=%s,
                       token_hash=%s,
                       expires_at=%s
                   WHERE id=%s""",
                (previous_expiry, proposed_hash, expiration, runner_id),
            )
            self._audit(
                connection,
                workspace_id=row["workspace_id"],
                actor_subject=f"runner:{runner_id}",
                event_type="runner.credential_auto_renewed",
                target_type="runner",
                target_id=runner_id,
                now=timestamp,
            )
        return {
            "runner_id": runner_id,
            "expires_at": expiration.isoformat(),
            "previous_credential_expires_at": previous_expiry.isoformat(),
            "credential_renewed": True,
        }

    @staticmethod
    def _format_relay_timestamp(value: datetime) -> str:
        return (
            value.astimezone(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    @staticmethod
    def _check_review_relay_rate_limit(
        connection,
        *,
        workspace_id: str,
        runner_id: str,
        actor_subject: str,
        now: datetime,
        limit: int = _REVIEW_RELAY_RATE_LIMIT,
    ) -> None:
        lock_material = f"review-relay:{workspace_id}:{runner_id}:{actor_subject}"
        lock_key = int.from_bytes(
            hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
            "big",
            signed=True,
        )
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
        cutoff = now - _REVIEW_RELAY_RATE_WINDOW
        recent = connection.execute(
            """SELECT occurred_at FROM cp_review_relay_rate_limits
               WHERE workspace_id=%s AND runner_id=%s AND actor_subject=%s AND occurred_at>%s
               ORDER BY occurred_at ASC LIMIT %s""",
            (workspace_id, runner_id, actor_subject, cutoff, limit),
        ).fetchall()
        if len(recent) >= limit:
            retry_after = math.ceil(
                (recent[0]["occurred_at"] + _REVIEW_RELAY_RATE_WINDOW - now).total_seconds()
            )
            raise RateLimitExceeded(retry_after)
        connection.execute(
            """INSERT INTO cp_review_relay_rate_limits(
                   workspace_id, runner_id, actor_subject, occurred_at
               ) VALUES (%s, %s, %s, %s)""",
            (workspace_id, runner_id, actor_subject, now),
        )
        connection.execute(
            "DELETE FROM cp_review_relay_rate_limits WHERE workspace_id=%s AND runner_id=%s AND occurred_at<=%s",
            (workspace_id, runner_id, now - timedelta(days=2)),
        )

    def create_review_relay_request(
        self,
        workspace_id: str,
        runner_id: str,
        principal: Principal,
        *,
        device_id: str,
        run_id: str,
        approval_version: int,
        source_snapshot_hash: str,
        request_id: str,
        request_expires_at: datetime,
        signature: str,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Queue an opaque, signed private-review request for runner pickup."""
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(runner_id)
        if (
            not _SAFE_UUID.fullmatch(device_id)
            or not isinstance(run_id, str)
            or not 1 <= len(run_id) <= 128
            or isinstance(approval_version, bool)
            or not isinstance(approval_version, int)
            or approval_version < 0
            or not _HEX_64.fullmatch(source_snapshot_hash)
            or not _SAFE_WORKSPACE_ID.fullmatch(request_id)
            or not isinstance(signature, str)
            or not 86 <= len(signature) <= 128
            or request_expires_at.tzinfo is None
            or request_expires_at.utcoffset() is None
        ):
            raise ValueError("The review relay request binding is invalid.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        req_exp = request_expires_at.astimezone(UTC)
        if req_exp <= timestamp or (req_exp - timestamp).total_seconds() > 120:
            raise ValueError("The review relay request expiry is invalid or expired.")
        relay_id = uuid4().hex
        try:
            with self._connect() as connection:
                role = self._require_member(connection, workspace_id, principal.subject)
                runner = connection.execute(
                    """SELECT id, expires_at, revoked_at FROM cp_runners
                       WHERE id=%s AND workspace_id=%s FOR SHARE""",
                    (runner_id, workspace_id),
                ).fetchone()
                if (
                    runner is None
                    or runner["revoked_at"] is not None
                    or runner["expires_at"] <= timestamp
                ):
                    raise WorkspaceNotFound(runner_id)
                self._check_review_relay_rate_limit(
                    connection,
                    workspace_id=workspace_id,
                    runner_id=runner_id,
                    actor_subject=principal.subject,
                    now=timestamp,
                )
                connection.execute(
                    """DELETE FROM cp_review_relay_requests
                       WHERE workspace_id=%s AND runner_id=%s AND expires_at<=%s""",
                    (workspace_id, runner_id, timestamp),
                )
                connection.execute(
                    """INSERT INTO cp_review_relay_requests(
                           id, workspace_id, runner_id, request_id,
                           requester_subject, requester_role, device_id,
                           run_id, approval_version, source_snapshot_hash,
                           request_expires_at, signature, status,
                           created_at, expires_at
                       ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)""",
                    (
                        relay_id,
                        workspace_id,
                        runner_id,
                        request_id,
                        principal.subject,
                        role,
                        device_id,
                        run_id,
                        approval_version,
                        source_snapshot_hash,
                        req_exp,
                        signature,
                        timestamp,
                        req_exp,
                    ),
                )
                self._audit(
                    connection,
                    workspace_id=workspace_id,
                    actor_subject=principal.subject,
                    event_type="review_relay.requested",
                    target_type="runner",
                    target_id=runner_id,
                    now=timestamp,
                )
        except Exception as exc:
            try:
                import psycopg

                if isinstance(exc, psycopg.errors.UniqueViolation):
                    raise WorkspaceConflict(
                        "This review relay request ID has already been used."
                    ) from exc
            except ImportError:
                pass
            raise
        return {
            "status": "pending",
            "request_id": request_id,
            "workspace_id": workspace_id,
            "runner_id": runner_id,
            "expires_at": self._format_relay_timestamp(req_exp),
        }

    def claim_pending_review_relay_requests(
        self,
        runner_id: str,
        token: str,
        *,
        lease_owner: str | None = None,
        limit: int = 10,
        lease_seconds: int = 10,
        now: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Authenticate the runner and atomically lease pending relay requests."""
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id) or len(token) < 32:
            raise RunnerCredentialInvalid("Runner credential is invalid.")
        if not 1 <= limit <= 50 or not 1 <= lease_seconds <= 30:
            raise ValueError("Relay claim parameters are out of range.")
        owner = lease_owner or uuid4().hex
        if not _SAFE_WORKSPACE_ID.fullmatch(owner):
            raise ValueError("Relay lease owner must be a 32-char hex identifier.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        lease_until = timestamp + timedelta(seconds=lease_seconds)
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            runner = connection.execute(
                """SELECT workspace_id, token_hash, previous_token_hash,
                          previous_token_expires_at, expires_at, revoked_at
                   FROM cp_runners WHERE id=%s FOR SHARE""",
                (runner_id,),
            ).fetchone()
            if (
                runner is None
                or not _runner_credential_matches(runner, supplied_hash, now=timestamp)
            ):
                raise RunnerCredentialInvalid("Runner credential is invalid.")
            rows = connection.execute(
                """WITH claimed AS (
                       SELECT req.id
                       FROM cp_review_relay_requests AS req
                       JOIN cp_memberships AS m
                         ON m.workspace_id=req.workspace_id
                        AND m.subject=req.requester_subject
                       WHERE req.workspace_id=%s
                         AND req.runner_id=%s
                         AND req.expires_at>%s
                         AND (
                             req.status='pending'
                             OR (req.status='processing' AND req.lease_until<=%s)
                         )
                       ORDER BY req.created_at ASC, req.id ASC
                       LIMIT %s
                       FOR UPDATE OF req SKIP LOCKED
                   )
                   UPDATE cp_review_relay_requests AS req
                   SET status='processing',
                       lease_owner=%s,
                       lease_until=%s
                   FROM claimed, cp_memberships AS m
                   WHERE req.id=claimed.id
                     AND m.workspace_id=req.workspace_id
                     AND m.subject=req.requester_subject
                   RETURNING req.request_id, req.workspace_id, req.runner_id,
                             req.requester_subject, m.role AS requester_role,
                             req.device_id, req.run_id, req.approval_version,
                             req.source_snapshot_hash, req.request_expires_at,
                             req.signature, req.lease_owner""",
                (
                    runner["workspace_id"],
                    runner_id,
                    timestamp,
                    timestamp,
                    limit,
                    owner,
                    lease_until,
                ),
            ).fetchall()
        return [
            {
                "request_id": str(row["request_id"]),
                "workspace_id": str(row["workspace_id"]),
                "runner_id": str(row["runner_id"]),
                "requester_subject": str(row["requester_subject"]),
                "requester_role": str(row["requester_role"]),
                "device_id": str(row["device_id"]),
                "run_id": str(row["run_id"]),
                "approval_version": int(row["approval_version"]),
                "source_snapshot_hash": str(row["source_snapshot_hash"]),
                "expires_at": self._format_relay_timestamp(row["request_expires_at"]),
                "signature": str(row["signature"]),
                "lease_owner": str(row["lease_owner"]),
            }
            for row in rows
        ]

    def complete_review_relay_request(
        self,
        runner_id: str,
        token: str,
        request_id: str,
        *,
        status: Literal["completed", "rejected"],
        lease_owner: str | None = None,
        envelope: dict[str, object] | None = None,
        error_status: int | None = None,
        error_code: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Store an opaque encrypted envelope or allowlisted rejection from the runner."""
        if not _SAFE_WORKSPACE_ID.fullmatch(runner_id) or len(token) < 32:
            raise RunnerCredentialInvalid("Runner credential is invalid.")
        if not _SAFE_WORKSPACE_ID.fullmatch(request_id):
            raise WorkspaceNotFound(request_id)
        if status not in {"completed", "rejected"}:
            raise ValueError("Unsupported relay completion status.")
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            runner = connection.execute(
                """SELECT workspace_id, token_hash, previous_token_hash,
                          previous_token_expires_at, expires_at, revoked_at
                   FROM cp_runners WHERE id=%s FOR SHARE""",
                (runner_id,),
            ).fetchone()
            if (
                runner is None
                or not _runner_credential_matches(runner, supplied_hash, now=timestamp)
            ):
                raise RunnerCredentialInvalid("Runner credential is invalid.")
            row = connection.execute(
                """SELECT id, workspace_id, runner_id, request_id, device_id,
                          run_id, approval_version, source_snapshot_hash,
                          request_expires_at, status, lease_owner, expires_at
                   FROM cp_review_relay_requests
                   WHERE workspace_id=%s AND runner_id=%s AND request_id=%s
                   FOR UPDATE""",
                (runner["workspace_id"], runner_id, request_id),
            ).fetchone()
            if row is None or row["expires_at"] <= timestamp:
                raise WorkspaceNotFound(request_id)
            if row["status"] != "processing":
                raise WorkspaceConflict("Review relay request is no longer processing.")
            if lease_owner is not None and row["lease_owner"] != lease_owner:
                raise WorkspaceConflict("Review relay lease mismatch.")
            if status == "completed":
                if (
                    not isinstance(envelope, dict)
                    or set(envelope)
                    != {
                        "protocol_version",
                        "binding",
                        "ephemeral_public_key",
                        "salt",
                        "iv",
                        "ciphertext",
                    }
                    or envelope.get("protocol_version") != "sws-review-v1"
                ):
                    raise ValueError("Completed relay response requires a valid envelope.")
                binding = envelope.get("binding")
                expected_expires = self._format_relay_timestamp(row["request_expires_at"])
                if (
                    not isinstance(binding, dict)
                    or binding.get("protocol_version") != "sws-review-v1"
                    or binding.get("workspace_id") != row["workspace_id"]
                    or binding.get("runner_id") != row["runner_id"]
                    or binding.get("device_id") != row["device_id"]
                    or binding.get("run_id") != row["run_id"]
                    or binding.get("approval_version") != int(row["approval_version"])
                    or isinstance(binding.get("approval_version"), bool)
                    or binding.get("source_snapshot_hash") != row["source_snapshot_hash"]
                    or binding.get("request_id") != row["request_id"]
                    or binding.get("expires_at") != expected_expires
                ):
                    raise WorkspaceConflict("Envelope binding does not match the relay request.")
                connection.execute(
                    """UPDATE cp_review_relay_requests
                       SET status='completed',
                           envelope_json=%s,
                           error_status=NULL,
                           error_code=NULL,
                           lease_owner=NULL,
                           lease_until=NULL,
                           completed_at=%s
                       WHERE id=%s""",
                    (self._jsonb(envelope), timestamp, row["id"]),
                )
            else:
                if (
                    isinstance(error_status, bool)
                    or error_status not in _ALLOWED_RELAY_ERROR_STATUSES
                    or not isinstance(error_code, str)
                    or error_code not in _ALLOWED_RELAY_ERROR_CODES
                ):
                    raise ValueError("Rejected relay response requires an allowlisted error code and status.")
                connection.execute(
                    """UPDATE cp_review_relay_requests
                       SET status='rejected',
                           envelope_json=NULL,
                           error_status=%s,
                           error_code=%s,
                           lease_owner=NULL,
                           lease_until=NULL,
                           completed_at=%s
                       WHERE id=%s""",
                    (error_status, error_code, timestamp, row["id"]),
                )
        return {"request_id": request_id, "status": status}

    def get_review_relay_request(
        self,
        workspace_id: str,
        subject: str,
        request_id: str,
        *,
        runner_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Return status and opaque envelope or error metadata for the requesting member."""
        self._validate_workspace_id(workspace_id)
        if not _SAFE_WORKSPACE_ID.fullmatch(request_id):
            raise WorkspaceNotFound(request_id)
        if runner_id is not None and not _SAFE_WORKSPACE_ID.fullmatch(runner_id):
            raise WorkspaceNotFound(runner_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self._connect() as connection:
            self._require_member(connection, workspace_id, subject)
            if runner_id is None:
                row = connection.execute(
                    """SELECT req.request_id, req.workspace_id, req.runner_id,
                              req.requester_subject, req.status, req.envelope_json,
                              req.error_status, req.error_code, req.expires_at,
                              r.revoked_at AS runner_revoked_at,
                              r.expires_at AS runner_expires_at
                       FROM cp_review_relay_requests AS req
                       JOIN cp_runners AS r
                         ON r.id=req.runner_id AND r.workspace_id=req.workspace_id
                       WHERE req.workspace_id=%s AND req.request_id=%s""",
                    (workspace_id, request_id),
                ).fetchone()
            else:
                row = connection.execute(
                    """SELECT req.request_id, req.workspace_id, req.runner_id,
                              req.requester_subject, req.status, req.envelope_json,
                              req.error_status, req.error_code, req.expires_at,
                              r.revoked_at AS runner_revoked_at,
                              r.expires_at AS runner_expires_at
                       FROM cp_review_relay_requests AS req
                       JOIN cp_runners AS r
                         ON r.id=req.runner_id AND r.workspace_id=req.workspace_id
                       WHERE req.workspace_id=%s AND req.runner_id=%s AND req.request_id=%s""",
                    (workspace_id, runner_id, request_id),
                ).fetchone()
        if (
            row is None
            or row["requester_subject"] != subject
            or row["expires_at"] <= timestamp
            or row["runner_revoked_at"] is not None
            or row["runner_expires_at"] <= timestamp
        ):
            raise WorkspaceNotFound(request_id)
        result: dict[str, object] = {
            "status": str(row["status"]),
            "request_id": str(row["request_id"]),
            "workspace_id": str(row["workspace_id"]),
            "runner_id": str(row["runner_id"]),
            "expires_at": self._format_relay_timestamp(row["expires_at"]),
        }
        if row["status"] == "completed":
            envelope = row["envelope_json"]
            if isinstance(envelope, str):
                envelope = json.loads(envelope)
            result["envelope"] = envelope
        elif row["status"] == "rejected":
            result["error_status"] = int(row["error_status"])
            result["error_code"] = str(row["error_code"])
        return result

    def purge_expired_review_relay_requests(self, *, batch_size: int = 500) -> int:
        """Remove expired relay requests in bounded batches across workers."""
        if not 1 <= batch_size <= 5000:
            raise ValueError("Relay purge batch size must be from 1 to 5000.")
        deleted_total = 0
        with self._connect() as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                (_REVIEW_RELAY_SWEEP_LOCK_KEY,),
            ).fetchone()
            if not acquired["acquired"]:
                return 0
            while True:
                deleted = connection.execute(
                    """WITH expired AS (
                           SELECT id FROM cp_review_relay_requests
                           WHERE expires_at<=clock_timestamp()
                           ORDER BY expires_at LIMIT %s
                       )
                       DELETE FROM cp_review_relay_requests AS req
                       USING expired WHERE req.id=expired.id""",
                    (batch_size,),
                ).rowcount
                deleted_total += deleted
                if deleted < batch_size:
                    break
            connection.execute(
                "DELETE FROM cp_review_relay_rate_limits WHERE occurred_at<=clock_timestamp() - interval '2 days'"
            )
        return deleted_total
