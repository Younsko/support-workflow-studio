"""Postgres persistence for the customer-runner workflow runtime.

The driver is optional and imported only when this backend is selected. This
store contains run/ticket data and therefore belongs in the customer runner's
database, not in a hosted control-plane database.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from .schemas import (
    CasePage,
    CaseRecord,
    WorkflowResult,
    WorkflowRunPage,
    _trusted_utc_timestamp,
)
from .store import (
    _SAFE_CASE_ID,
    _SAFE_RUN_ID,
    DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    LOCAL_WORKSPACE_ID,
    MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE,
    CaseMetricsSnapshot,
    ConfigurationAuditEvent,
    ContentPurgeRestoreBlocked,
    LocalStore,
    ProductSignalCandidate,
    RetentionClassification,
    RetentionPolicyVersionConflict,
    ReviewEnvelopeRateLimitExceeded,
    RunAuditEvent,
    RunEventInput,
    RunMetricsSnapshot,
    WorkspaceModelCallQuotaExceeded,
    _case_matches_query,
    _content_purge_key_check,
    _ensure_case_not_purged,
    _ensure_run_not_purged,
    _insert_case_purge_tombstone,
    _insert_run_purge_tombstone,
    _manual_itsm_sync_task_id,
    _purged_case_ids_in_tx,
    _retention_preview_from_metadata,
    _retention_terminal_at,
    _runner_audit_hash_key,
    _serialize_private_checkpoint,
    _validate_workflow_node_event,
    encode_run_page_cursor,
    review_envelope_retry_after,
    runner_case_reference,
)

_SCHEMA_MIGRATION_LOCK_KEY = 0x53575352554E4E52


class PostgresStore:
    """Postgres-backed implementation of the workflow state-store contract.

    One connection is opened per operation. Row locks and ``SKIP LOCKED`` make
    run claims and outbox leases safe across independent runner processes. A
    production deployment should put this database in the customer-controlled
    runner boundary and provide managed connection pooling at the service edge.
    """

    def __init__(self, dsn: str) -> None:
        if not dsn or not dsn.strip():
            raise ValueError("A Postgres connection URL is required.")
        self.dsn = dsn.strip()
        self.workspace_id = LOCAL_WORKSPACE_ID
        self._initialize_schema()

    def _connect(self):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "Postgres storage requires the optional 'postgres' extra."
            ) from exc
        return psycopg.connect(self.dsn, row_factory=dict_row)

    @staticmethod
    def _jsonb(value: Any):
        from psycopg.types.json import Jsonb

        return Jsonb(value)

    @staticmethod
    def _reserve_workspace_model_calls_in_transaction(
        connection,
        *,
        workspace_id: str,
        count: int,
        limit: int,
        now: datetime,
    ) -> int:
        if not 1 <= count <= 40 or not 1 <= limit <= 10_000:
            raise ValueError("Workspace model-call quota values are invalid.")
        if count > limit:
            raise WorkspaceModelCallQuotaExceeded(
                "Workspace stopped at its configured daily model-call limit. The limit resets at 00:00 UTC."
            )
        usage_day = now.astimezone(UTC).date()
        connection.execute(
            "DELETE FROM workspace_model_usage WHERE workspace_id=%s AND usage_day<%s",
            (workspace_id, usage_day - timedelta(days=90)),
        )
        row = connection.execute(
            """INSERT INTO workspace_model_usage(workspace_id,usage_day,calls_reserved)
               VALUES (%s,%s,%s)
               ON CONFLICT(workspace_id,usage_day) DO UPDATE
               SET calls_reserved=workspace_model_usage.calls_reserved+EXCLUDED.calls_reserved
               WHERE workspace_model_usage.calls_reserved+EXCLUDED.calls_reserved<=%s
               RETURNING calls_reserved""",
            (workspace_id, usage_day, count, limit),
        ).fetchone()
        if row is None:
            raise WorkspaceModelCallQuotaExceeded(
                "Workspace stopped at its configured daily model-call limit. The limit resets at 00:00 UTC."
            )
        return int(row["calls_reserved"])

    def _initialize_schema(self) -> None:
        statements = (
            """CREATE TABLE IF NOT EXISTS support_schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""",
            """CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY,
                payload JSONB NOT NULL,
                source_created_at TIMESTAMPTZ,
                source_updated_at TIMESTAMPTZ,
                closed_at TIMESTAMPTZ
            )""",
            """CREATE TABLE IF NOT EXISTS runner_identity (
                singleton SMALLINT PRIMARY KEY CHECK(singleton = 1),
                workspace_id TEXT NOT NULL,
                runner_id TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                payload JSONB NOT NULL,
                started_at TIMESTAMPTZ,
                terminal_at TIMESTAMPTZ
            )""",
            """CREATE TABLE IF NOT EXISTS published_run_claims (
                idempotency_key TEXT PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                case_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                workflow_version INTEGER NOT NULL CHECK(workflow_version > 0),
                workflow_content_hash TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('running', 'completed', 'failed')),
                lease_owner TEXT,
                lease_until TIMESTAMPTZ,
                attempt INTEGER NOT NULL CHECK(attempt > 0),
                model_calls_reserved INTEGER NOT NULL DEFAULT 0 CHECK(model_calls_reserved >= 0),
                updated_at TIMESTAMPTZ NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS model_review_claims (
                run_id TEXT PRIMARY KEY REFERENCES runs(id),
                lease_owner TEXT NOT NULL,
                approval_version INTEGER NOT NULL,
                reserved_calls INTEGER NOT NULL CHECK(reserved_calls >= 0),
                lease_until TIMESTAMPTZ NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_execution_steps (
                run_id TEXT NOT NULL,
                attempt INTEGER NOT NULL CHECK(attempt > 0),
                ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
                stage_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('complete', 'review', 'warning', 'pending', 'failed')),
                elapsed_ms INTEGER NOT NULL CHECK(elapsed_ms >= 0),
                recorded_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(run_id, attempt, ordinal)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_node_events (
                workspace_id TEXT NOT NULL DEFAULT '00000000000000000000000000000000',
                run_id TEXT NOT NULL, attempt INTEGER NOT NULL CHECK(attempt > 0),
                sequence INTEGER NOT NULL CHECK(sequence >= 0), node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','running','completed','skipped','failed')),
                reason_code TEXT, output_size_bytes INTEGER CHECK(output_size_bytes IS NULL OR output_size_bytes >= 0),
                output_sha256 TEXT, recorded_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id, run_id, attempt, sequence)
            )""",
            """CREATE TABLE IF NOT EXISTS private_run_checkpoints (
                run_id TEXT PRIMARY KEY,
                stage_id TEXT NOT NULL,
                binding_fingerprint TEXT NOT NULL,
                source_snapshot_hash TEXT NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS run_events (
                sequence BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                run_id TEXT NOT NULL,
                case_id TEXT NOT NULL,
                case_ref_version SMALLINT NOT NULL DEFAULT 0 CHECK(case_ref_version IN (0,1)),
                event_type TEXT NOT NULL,
                occurred_at TIMESTAMPTZ NOT NULL,
                from_status TEXT,
                to_status TEXT,
                decision_version INTEGER,
                score DOUBLE PRECISION,
                outcome TEXT,
                model_calls_delta INTEGER,
                actor_id TEXT,
                actor_role TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS run_event_outbox (
                event_id TEXT PRIMARY KEY REFERENCES run_events(event_id),
                state TEXT NOT NULL CHECK(state IN ('pending', 'leased', 'delivered')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                available_at TIMESTAMPTZ NOT NULL,
                lease_owner TEXT,
                lease_token TEXT,
                lease_until TIMESTAMPTZ,
                delivered_at TIMESTAMPTZ,
                last_error_code TEXT,
                authorization_paused BOOLEAN NOT NULL DEFAULT FALSE
            )""",
            """CREATE INDEX IF NOT EXISTS run_event_outbox_pending
                ON run_event_outbox(state, available_at, lease_until)""",
            """CREATE INDEX IF NOT EXISTS run_events_by_run_sequence
                ON run_events(run_id, sequence)""",
            """CREATE TABLE IF NOT EXISTS monitor_state (
                id TEXT PRIMARY KEY,
                payload JSONB NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS setup_validation_checks (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                check_type TEXT NOT NULL CHECK(check_type IN ('jira','confluence','model','servicenow')),
                fingerprint TEXT NOT NULL,
                checked_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id, check_type)
            )""",
            f"""CREATE TABLE IF NOT EXISTS setup_model_validation_drafts (
                workspace_id TEXT PRIMARY KEY DEFAULT '{LOCAL_WORKSPACE_ID}',
                fingerprint TEXT NOT NULL,
                checked_at TIMESTAMPTZ NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS workspace_model_usage (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                usage_day DATE NOT NULL,
                calls_reserved INTEGER NOT NULL CHECK(calls_reserved>=0),
                PRIMARY KEY(workspace_id, usage_day)
            )""",
            f"""CREATE TABLE IF NOT EXISTS configuration_audit_events (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                event_id TEXT NOT NULL,
                occurred_at TIMESTAMPTZ NOT NULL,
                changed_scopes JSONB NOT NULL,
                actor_id TEXT,
                actor_role TEXT,
                PRIMARY KEY(workspace_id,event_id)
            )""",
            "CREATE INDEX IF NOT EXISTS configuration_audit_by_workspace_time ON configuration_audit_events(workspace_id,occurred_at DESC,event_id)",
            f"""CREATE TABLE IF NOT EXISTS review_devices (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                runner_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                ecdh_public_key TEXT NOT NULL,
                signing_public_key TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','revoked')),
                request_id TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                approved_by_device_id TEXT,
                approved_at TIMESTAMPTZ,
                revoked_at TIMESTAMPTZ,
                PRIMARY KEY(workspace_id,runner_id,device_id),
                UNIQUE(workspace_id,runner_id,request_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS review_device_bootstrap_tokens (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                runner_id TEXT NOT NULL,
                token_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                consumed_at TIMESTAMPTZ,
                PRIMARY KEY(workspace_id,runner_id,token_hash)
            )""",
            f"""CREATE TABLE IF NOT EXISTS review_envelope_requests (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                runner_id TEXT NOT NULL, device_id TEXT NOT NULL, run_id TEXT NOT NULL,
                request_id TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id,runner_id,device_id,request_id)
            )""",
            "CREATE INDEX IF NOT EXISTS review_envelope_requests_expiry ON review_envelope_requests(workspace_id,expires_at)",
            "CREATE INDEX IF NOT EXISTS review_envelope_requests_by_device_time ON review_envelope_requests(workspace_id,runner_id,device_id,created_at)",
            "CREATE INDEX IF NOT EXISTS review_devices_by_member_status ON review_devices(workspace_id,runner_id,member_id,status)",
            """CREATE TABLE IF NOT EXISTS ticket_reply_claims (
                run_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('attempting', 'published')),
                attempted_at TIMESTAMPTZ NOT NULL,
                comment_id TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS auto_triage_claims (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                case_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('running', 'pending', 'completed', 'exhausted')),
                attempts INTEGER NOT NULL CHECK(attempts >= 0),
                lease_owner TEXT,
                lease_until TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY(workspace_id, case_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS monitor_cycle_claims (
                workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}',
                id TEXT NOT NULL,
                lease_owner TEXT,
                lease_until TIMESTAMPTZ,
                next_poll_at TIMESTAMPTZ,
                PRIMARY KEY(workspace_id, id)
            )""",
        )
        with self._connect() as connection:
            # Multiple runner workers may start together after a deploy. Serialize
            # schema setup so concurrent constructors cannot deadlock on ALTER TABLE.
            connection.execute(
                "SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_MIGRATION_LOCK_KEY,)
            )
            if self._schema_is_ready(connection):
                self._backfill_legacy_run_event_refs(connection)
                return
            for statement in statements:
                connection.execute(statement)
            connection.execute(
                "ALTER TABLE run_event_outbox ADD COLUMN IF NOT EXISTS authorization_paused BOOLEAN NOT NULL DEFAULT FALSE"
            )
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS actor_id TEXT")
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS actor_role TEXT")
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS model_calls_delta INTEGER")
            connection.execute(
                "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS case_ref_version SMALLINT NOT NULL DEFAULT 0 CHECK(case_ref_version IN (0,1))"
            )
            call_budget_column = connection.execute(
                """SELECT 1 FROM information_schema.columns
                   WHERE table_schema=current_schema()
                     AND table_name='published_run_claims'
                     AND column_name='model_calls_reserved'"""
            ).fetchone()
            migrate_published_call_budget = call_budget_column is None
            connection.execute(
                "ALTER TABLE published_run_claims ADD COLUMN IF NOT EXISTS model_calls_reserved INTEGER NOT NULL DEFAULT 0 CHECK(model_calls_reserved >= 0)"
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (1) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (2) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (3) ON CONFLICT DO NOTHING"
            )
            self._migrate_workspace_scope(connection)
            # Legacy tables gain workspace_id in migration 4. These indexes
            # must follow that migration when an existing database is upgraded.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS run_events_case_reference_migration "
                "ON run_events(case_ref_version,workspace_id,case_id)"
            )
            # Legacy published_run_claims tables gain workspace_id in migration
            # 4, so create the workspace index only after that migration runs.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS published_run_claims_active_case "
                "ON published_run_claims(workspace_id,case_id,lease_until) "
                "WHERE state='running'"
            )
            connection.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS source_created_at TIMESTAMPTZ")
            connection.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ")
            connection.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ")
            connection.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ")
            connection.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS terminal_at TIMESTAMPTZ")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS cases_retention_closed ON cases(workspace_id, closed_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS cases_retention_created ON cases(workspace_id, source_created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS runs_retention_terminal ON runs(workspace_id, terminal_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS runs_workspace_started_id ON runs(workspace_id, started_at DESC NULLS LAST, id DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS runs_by_case_latest "
                "ON runs(workspace_id, (payload->>'case_id'), started_at DESC, id DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS runs_synthetic_workflow_readiness "
                "ON runs(workspace_id, (payload->>'workflow_id'), "
                "(payload->>'workflow_version'), (payload->>'workflow_content_hash'), "
                "(payload->>'execution_mode'), (payload->>'status'))"
            )
            if migrate_published_call_budget:
                # Legacy checkpoints are lower bounds, not proof of total
                # usage: a process may have made provider calls after its last
                # checkpoint. Completed rows can use their saved run count;
                # incomplete legacy runs fail closed at the supported ceiling.
                connection.execute(
                    """UPDATE published_run_claims AS claim
                       SET model_calls_reserved = CASE
                         WHEN claim.state <> 'completed' THEN 40
                         ELSE LEAST(40, GREATEST(
                           COALESCE((
                             SELECT CASE
                               WHEN checkpoint.payload->>'model_calls' ~ '^[0-9]+$'
                               THEN LEAST((checkpoint.payload->>'model_calls')::INTEGER, 40)
                               ELSE 0
                             END
                             FROM private_run_checkpoints AS checkpoint
                             WHERE checkpoint.workspace_id=claim.workspace_id
                               AND checkpoint.run_id=claim.run_id
                           ), 0),
                           COALESCE((
                             SELECT CASE
                               WHEN saved_run.payload->>'model_calls' ~ '^[0-9]+$'
                               THEN LEAST((saved_run.payload->>'model_calls')::INTEGER, 40)
                               ELSE 0
                             END
                             FROM runs AS saved_run
                             WHERE saved_run.workspace_id=claim.workspace_id
                               AND saved_run.id=claim.run_id
                           ), 0)
                         ))
                       END"""
                )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (5) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (6) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS content_retention_policies (
                    workspace_id TEXT PRIMARY KEY,
                    retention_days INTEGER CHECK(retention_days IS NULL OR retention_days BETWEEN 1 AND 3650),
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce')),
                    version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
                    updated_at TIMESTAMPTZ NOT NULL,
                    updated_by TEXT
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS content_retention_policy_events (
                    workspace_id TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version>=1),
                    retention_days INTEGER CHECK(retention_days IS NULL OR retention_days BETWEEN 1 AND 3650),
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce')),
                    occurred_at TIMESTAMPTZ NOT NULL,
                    actor_id TEXT,
                    PRIMARY KEY(workspace_id,version)
                )"""
            )
            connection.execute(
                "ALTER TABLE content_retention_policies ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT FALSE"
            )
            connection.execute(
                "ALTER TABLE content_retention_policies ADD COLUMN IF NOT EXISTS enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce'))"
            )
            connection.execute(
                "ALTER TABLE content_retention_policy_events ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT FALSE"
            )
            connection.execute(
                "ALTER TABLE content_retention_policy_events ADD COLUMN IF NOT EXISTS enforcement TEXT NOT NULL DEFAULT 'preview_only' CHECK(enforcement IN ('preview_only','enforce'))"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS content_purge_tombstones (
                    workspace_id TEXT NOT NULL,
                    case_ref TEXT NOT NULL,
                    key_check TEXT NOT NULL,
                    policy_version INTEGER NOT NULL CHECK(policy_version>=1),
                    purged_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY(workspace_id,case_ref)
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS content_purge_run_tombstones (
                    workspace_id TEXT NOT NULL,
                    run_ref TEXT NOT NULL,
                    key_check TEXT NOT NULL,
                    policy_version INTEGER NOT NULL CHECK(policy_version>=1),
                    purged_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY(workspace_id,run_ref)
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS content_purge_events (
                    workspace_id TEXT NOT NULL,
                    purge_id TEXT NOT NULL,
                    policy_version INTEGER NOT NULL CHECK(policy_version>=1),
                    retention_days INTEGER NOT NULL CHECK(retention_days BETWEEN 1 AND 3650),
                    purged_at TIMESTAMPTZ NOT NULL,
                    actor_id TEXT,
                    deleted_cases INTEGER NOT NULL CHECK(deleted_cases>=0),
                    deleted_runs INTEGER NOT NULL CHECK(deleted_runs>=0),
                    deleted_checkpoints INTEGER NOT NULL CHECK(deleted_checkpoints>=0),
                    deleted_claims INTEGER NOT NULL CHECK(deleted_claims>=0),
                    tombstones_written INTEGER NOT NULL CHECK(tombstones_written>=0),
                    PRIMARY KEY(workspace_id,purge_id)
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS content_purge_events_by_workspace_time "
                "ON content_purge_events(workspace_id, purged_at DESC, purge_id DESC)"
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (7) ON CONFLICT DO NOTHING"
            )
            migration_8 = connection.execute(
                "SELECT 1 FROM support_schema_migrations WHERE version=8"
            ).fetchone()
            if migration_8 is None:
                legacy_identity = connection.execute(
                    "SELECT workspace_id FROM runner_identity WHERE singleton=1"
                ).fetchone()
                if legacy_identity is not None:
                    for table in ("review_devices", "review_device_bootstrap_tokens", "review_envelope_requests"):
                        connection.execute(
                            f"UPDATE {table} SET workspace_id=%s WHERE workspace_id=%s",
                            (legacy_identity["workspace_id"], LOCAL_WORKSPACE_ID),
                        )
                connection.execute(
                    "INSERT INTO support_schema_migrations(version) VALUES (8) ON CONFLICT DO NOTHING"
                )
            migration_9 = connection.execute(
                "SELECT 1 FROM support_schema_migrations WHERE version=9"
            ).fetchone()
            if migration_9 is None:
                legacy_identity = connection.execute(
                    "SELECT workspace_id FROM runner_identity WHERE singleton=1"
                ).fetchone()
                if legacy_identity is not None:
                    connection.execute(
                        "UPDATE review_envelope_requests SET workspace_id=%s WHERE workspace_id=%s",
                        (legacy_identity["workspace_id"], LOCAL_WORKSPACE_ID),
                    )
                connection.execute(
                    "INSERT INTO support_schema_migrations(version) VALUES (9) ON CONFLICT DO NOTHING"
                )
            migration_10 = connection.execute(
                "SELECT 1 FROM support_schema_migrations WHERE version=10"
            ).fetchone()
            if migration_10 is None:
                connection.execute(
                    "ALTER TABLE model_review_claims DROP CONSTRAINT IF EXISTS model_review_workspace_run_fkey"
                )
                connection.execute(
                    "ALTER TABLE model_review_claims ADD CONSTRAINT model_review_workspace_run_fkey "
                    "FOREIGN KEY (workspace_id, run_id) REFERENCES runs(workspace_id, id) "
                    "ON UPDATE CASCADE ON DELETE CASCADE"
                )
                connection.execute(
                    "ALTER TABLE run_event_outbox DROP CONSTRAINT IF EXISTS run_event_outbox_workspace_event_fkey"
                )
                connection.execute(
                    "ALTER TABLE run_event_outbox ADD CONSTRAINT run_event_outbox_workspace_event_fkey "
                    "FOREIGN KEY (workspace_id, event_id) REFERENCES run_events(workspace_id, event_id) "
                    "ON UPDATE CASCADE ON DELETE CASCADE"
                )
                connection.execute(
                    "INSERT INTO support_schema_migrations(version) VALUES (10) ON CONFLICT DO NOTHING"
                )
            self._backfill_legacy_run_event_refs(connection)

    @staticmethod
    def _schema_is_ready(connection) -> bool:
        has_migrations = connection.execute(
            "SELECT to_regclass('support_schema_migrations') IS NOT NULL AS ok"
        ).fetchone()
        if not has_migrations or not has_migrations["ok"]:
            return False
        mig_count = connection.execute(
            "SELECT COUNT(DISTINCT version) AS cnt FROM support_schema_migrations WHERE version BETWEEN 1 AND 10"
        ).fetchone()
        if not mig_count or int(mig_count["cnt"]) < 10:
            return False
        for table_name in (
            "content_purge_tombstones",
            "content_purge_run_tombstones",
            "content_purge_events",
        ):
            row = connection.execute(
                "SELECT to_regclass(%s) IS NOT NULL AS ok", (table_name,)
            ).fetchone()
            if not row or not row["ok"]:
                return False
        required_columns = {
            ("run_event_outbox", "authorization_paused"),
            ("run_events", "actor_id"),
            ("run_events", "actor_role"),
            ("run_events", "model_calls_delta"),
            ("run_events", "case_ref_version"),
            ("published_run_claims", "model_calls_reserved"),
            ("cases", "source_created_at"),
            ("cases", "source_updated_at"),
            ("cases", "closed_at"),
            ("runs", "started_at"),
            ("runs", "terminal_at"),
            ("content_retention_policies", "enabled"),
            ("content_retention_policies", "enforcement"),
            ("content_retention_policy_events", "enabled"),
            ("content_retention_policy_events", "enforcement"),
        }
        present_rows = connection.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name = ANY(%s)",
            (sorted({tbl for tbl, _ in required_columns}),),
        ).fetchall()
        present_columns = {(row["table_name"], row["column_name"]) for row in present_rows}
        return required_columns.issubset(present_columns)

    @staticmethod
    def _backfill_legacy_run_event_refs(connection) -> None:
        audit_hash_key = _runner_audit_hash_key()
        if audit_hash_key is None:
            return
        legacy_refs = connection.execute(
            "SELECT DISTINCT workspace_id,case_id FROM run_events WHERE case_ref_version=0"
        ).fetchall()
        known_case_refs_by_workspace: dict[str, set[str]] = {}
        for legacy_ref in legacy_refs:
            workspace_id = str(legacy_ref["workspace_id"])
            source_case_id = str(legacy_ref["case_id"])
            if workspace_id not in known_case_refs_by_workspace:
                known_case_refs_by_workspace[workspace_id] = {
                    runner_case_reference(audit_hash_key, workspace_id, str(case["id"]))
                    for case in connection.execute(
                        "SELECT id FROM cases WHERE workspace_id=%s", (workspace_id,)
                    ).fetchall()
                }
            known_case_refs = known_case_refs_by_workspace[workspace_id]
            if source_case_id in known_case_refs:
                connection.execute(
                    "UPDATE run_events SET case_ref_version=1 WHERE workspace_id=%s AND case_id=%s AND case_ref_version=0",
                    (workspace_id, source_case_id),
                )
                continue
            pseudonymous_ref = runner_case_reference(
                audit_hash_key, workspace_id, source_case_id
            )
            connection.execute(
                "UPDATE run_events SET case_id=%s,case_ref_version=1 WHERE workspace_id=%s AND case_id=%s AND case_ref_version=0",
                (pseudonymous_ref, workspace_id, source_case_id),
            )

    def _migrate_workspace_scope(self, connection) -> None:
        migration = connection.execute(
            "SELECT 1 FROM support_schema_migrations WHERE version=4"
        ).fetchone()
        if migration is not None:
            return

        scoped_tables = (
            "cases",
            "runs",
            "published_run_claims",
            "model_review_claims",
            "workflow_execution_steps",
            "workflow_node_events",
            "private_run_checkpoints",
            "run_events",
            "run_event_outbox",
            "monitor_state",
            "ticket_reply_claims",
            "auto_triage_claims",
            "monitor_cycle_claims",
            "setup_validation_checks",
            "setup_model_validation_drafts",
            "workspace_model_usage",
            "configuration_audit_events",
            "review_devices",
            "review_device_bootstrap_tokens",
            "review_envelope_requests",
        )
        for table in scoped_tables:
            connection.execute(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT '{LOCAL_WORKSPACE_ID}'"
            )

        legacy = connection.execute(
            "SELECT workspace_id, runner_id FROM runner_identity WHERE singleton=1"
        ).fetchone()
        if legacy is not None:
            for table in scoped_tables:
                connection.execute(
                    f"UPDATE {table} SET workspace_id=%s WHERE workspace_id=%s",
                    (legacy["workspace_id"], LOCAL_WORKSPACE_ID),
                )

        connection.execute(
            """CREATE TABLE IF NOT EXISTS runner_bindings (
                workspace_id TEXT NOT NULL,
                runner_id TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY(workspace_id, runner_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS workspace_scope_adoptions (
                singleton SMALLINT PRIMARY KEY CHECK(singleton=1),
                workspace_id TEXT NOT NULL,
                adopted_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        if legacy is not None:
            connection.execute(
                """INSERT INTO runner_bindings(workspace_id, runner_id)
                   VALUES (%s, %s) ON CONFLICT DO NOTHING""",
                (legacy["workspace_id"], legacy["runner_id"]),
            )
            connection.execute(
                """INSERT INTO workspace_scope_adoptions(singleton, workspace_id)
                   VALUES (1, %s) ON CONFLICT(singleton) DO NOTHING""",
                (legacy["workspace_id"],),
            )

        constraints = (
            ("model_review_claims", "model_review_claims_run_id_fkey"),
            ("run_event_outbox", "run_event_outbox_event_id_fkey"),
            ("cases", "cases_pkey"),
            ("runs", "runs_pkey"),
            ("published_run_claims", "published_run_claims_pkey"),
            ("published_run_claims", "published_run_claims_run_id_key"),
            ("model_review_claims", "model_review_claims_pkey"),
            ("model_review_claims", "model_review_claims_run_id_fkey"),
            ("workflow_execution_steps", "workflow_execution_steps_pkey"),
            ("workflow_node_events", "workflow_node_events_pkey"),
            ("private_run_checkpoints", "private_run_checkpoints_pkey"),
            ("run_events", "run_events_event_id_key"),
            ("run_event_outbox", "run_event_outbox_pkey"),
            ("monitor_state", "monitor_state_pkey"),
            ("ticket_reply_claims", "ticket_reply_claims_pkey"),
            ("auto_triage_claims", "auto_triage_claims_pkey"),
            ("auto_triage_claims", "auto_triage_workspace_case_key"),
            ("monitor_cycle_claims", "monitor_cycle_claims_pkey"),
            ("monitor_cycle_claims", "monitor_cycle_workspace_id_key"),
        )
        for table, constraint in constraints:
            connection.execute(
                f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}"
            )

        for table, columns, name in (
            ("cases", "workspace_id, id", "cases_workspace_id_id_key"),
            ("runs", "workspace_id, id", "runs_workspace_id_id_key"),
            ("published_run_claims", "workspace_id, idempotency_key", "published_run_claims_workspace_key"),
            ("published_run_claims", "workspace_id, run_id", "published_run_claims_workspace_run_key"),
            ("workflow_execution_steps", "workspace_id, run_id, attempt, ordinal", "workflow_steps_workspace_key"),
            ("workflow_node_events", "workspace_id, run_id, attempt, sequence", "workflow_node_events_workspace_key"),
            ("private_run_checkpoints", "workspace_id, run_id", "private_checkpoints_workspace_key"),
            ("run_events", "workspace_id, event_id", "run_events_workspace_event_key"),
            ("run_event_outbox", "workspace_id, event_id", "run_event_outbox_workspace_event_key"),
            ("monitor_state", "workspace_id, id", "monitor_state_workspace_key"),
            ("ticket_reply_claims", "workspace_id, run_id", "ticket_reply_workspace_run_key"),
            ("auto_triage_claims", "workspace_id, case_id", "auto_triage_workspace_case_key"),
            ("monitor_cycle_claims", "workspace_id, id", "monitor_cycle_workspace_id_key"),
        ):
            connection.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {name} UNIQUE ({columns})"
            )

        connection.execute(
            "ALTER TABLE model_review_claims ADD CONSTRAINT model_review_workspace_run_fkey "
            "FOREIGN KEY (workspace_id, run_id) REFERENCES runs(workspace_id, id) "
            "ON UPDATE CASCADE ON DELETE CASCADE"
        )
        connection.execute(
            "ALTER TABLE run_event_outbox ADD CONSTRAINT run_event_outbox_workspace_event_fkey "
            "FOREIGN KEY (workspace_id, event_id) REFERENCES run_events(workspace_id, event_id) "
            "ON UPDATE CASCADE ON DELETE CASCADE"
        )
        connection.execute(
            "DROP INDEX IF EXISTS run_event_outbox_pending"
        )
        connection.execute(
            "CREATE INDEX run_event_outbox_pending ON run_event_outbox(workspace_id, state, available_at, lease_until)"
        )
        connection.execute(
            "DROP INDEX IF EXISTS run_events_by_run_sequence"
        )
        connection.execute(
            "CREATE INDEX run_events_by_run_sequence ON run_events(workspace_id, run_id, sequence)"
        )
        connection.execute(
            "INSERT INTO support_schema_migrations(version) VALUES (4) ON CONFLICT DO NOTHING"
        )

    @staticmethod
    def _iso(value: datetime | str) -> str:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value.astimezone(UTC).isoformat()
        return value

    @staticmethod
    def _validate_event_input(
        case_id: str, event_type: str, metadata: dict[str, object] | None
    ) -> RunEventInput:
        return LocalStore._validate_event_input(case_id, event_type, metadata)

    def check_ready(self) -> None:
        with self._connect() as connection:
            connection.execute("SELECT 1").fetchone()

    def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{32}", workspace_id) or not re.fullmatch(
            r"[a-f0-9]{32}", runner_id
        ) or workspace_id == LOCAL_WORKSPACE_ID:
            raise ValueError("Workspace and runner IDs must be control-plane resource IDs.")
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_MIGRATION_LOCK_KEY + 2,)
            )
            connection.execute(
                "INSERT INTO runner_bindings(workspace_id, runner_id) "
                "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (workspace_id, runner_id),
            )
            current = connection.execute(
                "SELECT workspace_id FROM workspace_scope_adoptions WHERE singleton=1 FOR UPDATE"
            ).fetchone()
            if current is None:
                scoped_tables = (
                    "cases", "runs", "published_run_claims", "model_review_claims",
                    "workflow_execution_steps", "workflow_node_events", "private_run_checkpoints", "run_events",
                    "run_event_outbox", "monitor_state", "ticket_reply_claims",
                    "auto_triage_claims", "monitor_cycle_claims", "setup_validation_checks", "setup_model_validation_drafts", "workspace_model_usage", "configuration_audit_events",
                    "review_devices", "review_device_bootstrap_tokens",
                    "review_envelope_requests", "content_retention_policies",
                    "content_retention_policy_events", "content_purge_tombstones",
                    "content_purge_run_tombstones", "content_purge_events",
                )
                for table in scoped_tables:
                    connection.execute(
                        f"UPDATE {table} SET workspace_id=%s WHERE workspace_id=%s",
                        (workspace_id, LOCAL_WORKSPACE_ID),
                    )
                connection.execute(
                    "INSERT INTO workspace_scope_adoptions(singleton, workspace_id) VALUES (1, %s)",
                    (workspace_id,),
                )
            self.workspace_id = workspace_id

    def load_cases(self) -> dict[str, CaseRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, payload FROM cases WHERE workspace_id=%s ORDER BY id",
                (self.workspace_id,),
            ).fetchall()
        return {row["id"]: CaseRecord.model_validate(row["payload"]) for row in rows}

    def load_cases_by_ids(self, case_ids: list[str]) -> dict[str, CaseRecord]:
        unique_ids = list(dict.fromkeys(case_ids))
        if not unique_ids:
            return {}
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,payload FROM cases WHERE workspace_id=%s AND id=ANY(%s)",
                (self.workspace_id, unique_ids),
            ).fetchall()
        return {row["id"]: CaseRecord.model_validate(row["payload"]) for row in rows}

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
        clauses = ["workspace_id=%s"]
        parameters: list[object] = [self.workspace_id]
        if after_id is not None:
            clauses.append("id<%s")
            parameters.append(after_id)
        if search:
            clauses.append(
                "position(lower(%s) IN lower(concat_ws("
                "' ',id,payload->>'title',payload->>'requester',payload->>'tags'))) > 0"
            )
            parameters.append(search)
        parameters.append(limit + len(fallback_candidates) + 1)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,payload FROM cases WHERE " + " AND ".join(clauses)
                + " ORDER BY id DESC LIMIT %s",
                parameters,
            ).fetchall()
        candidates = [
            CaseRecord.model_validate(row["payload"]) for row in rows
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
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS total_cases,
                    COUNT(*) FILTER (WHERE lower(trim(payload->>'status')) NOT IN ('closed','resolved','done')) AS open_cases
                    FROM cases WHERE workspace_id=%s""",
                (self.workspace_id,),
            ).fetchone()
            fallback_ids = list(dict.fromkeys(case.id for case in (fallback_cases or [])))
            if fallback_ids:
                existing = {
                    result["id"] for result in connection.execute(
                        "SELECT id FROM cases WHERE workspace_id=%s AND id=ANY(%s)",
                        (self.workspace_id, fallback_ids),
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
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, case_id),
            ).fetchone()
        return CaseRecord.model_validate(row["payload"]) if row is not None else None

    def load_runs(self) -> dict[str, WorkflowResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, payload FROM runs WHERE workspace_id=%s ORDER BY id",
                (self.workspace_id,),
            ).fetchall()
        return {row["id"]: WorkflowResult.model_validate(row["payload"]) for row in rows}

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
        clauses = ["workspace_id=%s"]
        parameters: list[object] = [self.workspace_id]
        if case_id is not None:
            clauses.append("payload->>'case_id'=%s")
            parameters.append(case_id)
        if after_id is not None:
            if after_started_at is None:
                clauses.append("started_at IS NULL AND id<%s")
                parameters.append(after_id)
            else:
                if len(after_started_at) > 64 or any(
                    ord(char) < 32 for char in after_started_at
                ):
                    raise ValueError("Run page cursor timestamp is invalid.")
                clauses.append(
                    "(started_at<%s::timestamptz OR "
                    "(started_at=%s::timestamptz AND id<%s) OR started_at IS NULL)"
                )
                parameters.extend((after_started_at, after_started_at, after_id))
        parameters.append(limit + 1)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,payload,started_at FROM runs WHERE "
                + " AND ".join(clauses)
                + " ORDER BY started_at DESC NULLS LAST,id DESC LIMIT %s",
                parameters,
            ).fetchall()
        selected = rows[:limit]
        items = [WorkflowResult.model_validate(row["payload"]) for row in selected]
        last_started_at = selected[-1]["started_at"] if selected else None
        if isinstance(last_started_at, datetime):
            last_started_at = last_started_at.astimezone(UTC).isoformat()
        next_cursor = (
            encode_run_page_cursor(last_started_at, selected[-1]["id"])
            if len(rows) > limit and selected
            else None
        )
        return WorkflowRunPage(items=items, next_cursor=next_cursor)

    def load_run_metrics_snapshot(self) -> RunMetricsSnapshot:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS workflow_runs,
                    COUNT(*) FILTER (WHERE payload->>'provider_mode'='live') AS live_model_runs,
                    COALESCE(SUM((payload->>'model_calls')::BIGINT) FILTER (WHERE payload->>'provider_mode'='live'),0) AS live_model_calls,
                    COALESCE(SUM((payload->>'model_input_tokens')::BIGINT) FILTER (WHERE payload->>'provider_mode'='live'),0) AS live_model_input_tokens,
                    COALESCE(SUM((payload->>'model_output_tokens')::BIGINT) FILTER (WHERE payload->>'provider_mode'='live'),0) AS live_model_output_tokens,
                    COALESCE(SUM(COALESCE((payload->>'model_usage_unreported_attempts')::BIGINT,LEAST(COALESCE((payload->>'model_calls')::BIGINT,0),40))) FILTER (WHERE payload->>'provider_mode'='live'),0) AS live_model_usage_unreported_attempts,
                    COUNT(*) FILTER (WHERE (payload->>'score')::DOUBLE PRECISION>=9) AS drafts_passing_gate,
                    COUNT(*) FILTER (WHERE payload->>'status'='approved') AS reviewer_approved_runs,
                    COUNT(*) FILTER (WHERE (payload->>'human_edited')::BOOLEAN) AS reviewer_edited_runs,
                    COUNT(*) FILTER (WHERE payload->>'status'='rejected') AS reviewer_rejected_runs,
                    COUNT(*) FILTER (WHERE (payload->>'ticket_comment_published')::BOOLEAN) AS public_replies_published,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY (payload->>'elapsed_ms')::DOUBLE PRECISION) AS median_triage_ms
                    FROM runs WHERE workspace_id=%s""",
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
                float(row["median_triage_ms"])
                if row["median_triage_ms"] is not None else None
            ),
        )

    def has_run_for_case(self, case_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM runs WHERE workspace_id=%s AND payload->>'case_id'=%s LIMIT 1",
                (self.workspace_id, case_id),
            ).fetchone()
        return row is not None

    def has_ready_synthetic_workflow_run(
        self, workflow_id: str, workflow_version: int, content_hash: str
    ) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM runs WHERE workspace_id=%s "
                "AND payload->>'execution_mode'='synthetic_test' "
                "AND payload->>'workflow_id'=%s AND payload->>'workflow_version'=%s "
                "AND payload->>'workflow_content_hash'=%s "
                "AND payload->>'status'='awaiting_human' LIMIT 1",
                (self.workspace_id, workflow_id, str(workflow_version), content_hash),
            ).fetchone()
        return row is not None

    def load_latest_product_signal_candidates(self) -> list[ProductSignalCandidate]:
        with self._connect() as connection:
            rows = connection.execute(
                """WITH ranked AS (
                    SELECT payload->>'case_id' AS case_id,
                        payload->>'category' AS category,
                        (payload->>'confidence')::DOUBLE PRECISION AS confidence,
                        ROW_NUMBER() OVER (
                            PARTITION BY payload->>'case_id'
                            ORDER BY started_at DESC NULLS LAST,id DESC
                        ) AS rank
                    FROM runs WHERE workspace_id=%s AND payload->>'status'<>'failed'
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
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, run_id),
            ).fetchone()
        return WorkflowResult.model_validate(row["payload"]) if row is not None else None

    def load_latest_run_for_case(self, case_id: str) -> WorkflowResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND payload->>'case_id'=%s "
                "ORDER BY started_at DESC NULLS LAST,id DESC LIMIT 1",
                (self.workspace_id, case_id),
            ).fetchone()
        return WorkflowResult.model_validate(row["payload"]) if row is not None else None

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
        with self._connect() as connection:
            case_row = connection.execute(
                "SELECT payload->>'case_id' AS case_id FROM runs WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, run_id),
            ).fetchone()
            if case_row is None:
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
                return False
            case_id = str(case_row["case_id"])
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            if row is None:
                return False
            run = WorkflowResult.model_validate(row["payload"])
            existing = connection.execute(
                "SELECT lease_owner FROM model_review_claims WHERE workspace_id=%s AND run_id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            if (
                existing is not None
                or run.status != "awaiting_human"
                or run.approval_version != expected_approval_version
                or run.model_calls + reserved_calls > max_calls
            ):
                return False
            if reserved_calls:
                self._reserve_workspace_model_calls_in_transaction(
                    connection,
                    workspace_id=self.workspace_id,
                    count=reserved_calls,
                    limit=max_daily_calls,
                    now=now,
                )
            connection.execute(
                "INSERT INTO model_review_claims(workspace_id, run_id, lease_owner, approval_version, reserved_calls, lease_until) "
                "VALUES (%s, %s, %s, %s, %s, clock_timestamp() + (%s * INTERVAL '1 second'))",
                (self.workspace_id, run_id, lease_owner, expected_approval_version, reserved_calls, lease_seconds),
            )
        return True

    def reconcile_model_review_claim(
        self, run_id: str, now: datetime
    ) -> tuple[str, WorkflowResult | None]:
        with self._connect() as connection:
            case_row = connection.execute(
                "SELECT payload->>'case_id' AS case_id FROM runs WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, run_id),
            ).fetchone()
            if case_row is None:
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
                return "none", None
            case_id = str(case_row["case_id"])
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            run_row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            if run_row is None:
                return "none", None
            run = WorkflowResult.model_validate(run_row["payload"])
            claim = connection.execute(
                "SELECT lease_owner, approval_version, reserved_calls, lease_until, "
                "lease_until > clock_timestamp() AS lease_active "
                "FROM model_review_claims WHERE workspace_id=%s AND run_id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            if claim is None:
                return "none", run
            if claim["lease_active"]:
                return "active", run
            delta = int(claim["reserved_calls"])
            run.model_calls += delta
            run.model_usage_unreported_attempts = min(
                40, run.model_usage_unreported_attempts + delta
            )
            connection.execute(
                "UPDATE runs SET payload=%s WHERE workspace_id=%s AND id=%s",
                (self._jsonb(run.model_dump(mode="json")), self.workspace_id, run_id),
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
                workspace_id=self.workspace_id,
                run_id=run_id,
                case_id=run.case_id,
                event_type="model.review_unknown",
                metadata=event_input,
            )
            connection.execute(
                "DELETE FROM model_review_claims WHERE workspace_id=%s AND run_id=%s AND lease_owner=%s",
                (self.workspace_id, run_id, claim["lease_owner"]),
            )
        return "expired", run

    def save_case(self, case: CaseRecord) -> None:
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case.id),
            )
            _ensure_case_not_purged(
                connection, self.workspace_id, case.id, "%s"
            )
            current = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, case.id),
            ).fetchone()
            if current is not None:
                persisted = CaseRecord.model_validate(current["payload"])
                retained_triage_tags = {
                    tag for tag in persisted.tags if tag.startswith("studio-triage-")
                }
                case = case.model_copy(
                    update={"tags": sorted(set(case.tags) | retained_triage_tags)}
                )
            connection.execute(
                "INSERT INTO cases(workspace_id, id, payload, source_created_at, source_updated_at, closed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT(workspace_id, id) DO UPDATE SET "
                "payload=EXCLUDED.payload, source_created_at=EXCLUDED.source_created_at, "
                "source_updated_at=EXCLUDED.source_updated_at, closed_at=EXCLUDED.closed_at",
                (
                    self.workspace_id,
                    case.id,
                    self._jsonb(case.model_dump(mode="json")),
                    case.source_created_at,
                    case.source_updated_at,
                    case.closed_at,
                ),
            )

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

        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            row = connection.execute(
                "SELECT payload FROM cases WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, case_id),
            ).fetchone()
            case = CaseRecord.model_validate(row["payload"]) if row is not None else fallback_case
            if case is None:
                return None

            tags = set(case.tags)
            if enabled:
                tags.add(tag)
            else:
                tags.discard(tag)
            updated = case.model_copy(update={"tags": sorted(tags)})
            connection.execute(
                "INSERT INTO cases(workspace_id,id,payload,source_created_at,source_updated_at,closed_at) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,id) DO UPDATE SET payload=EXCLUDED.payload",
                (
                    self.workspace_id,
                    case_id,
                    self._jsonb(updated.model_dump(mode="json")),
                    updated.source_created_at,
                    updated.source_updated_at,
                    updated.closed_at,
                ),
            )
            return updated

    @staticmethod
    def _retention_policy_view(row: dict[str, Any] | None) -> dict[str, object]:
        return {
            "enabled": bool(row["enabled"]) if row is not None else False,
            "retention_days": int(row["retention_days"]) if row is not None and row["retention_days"] is not None else None,
            "version": int(row["version"]) if row is not None else 0,
            "updated_at": row["updated_at"].astimezone(UTC).isoformat() if row is not None and row["updated_at"] is not None else None,
            "updated_by": str(row["updated_by"]) if row is not None and row["updated_by"] else None,
            "enforcement": str(row["enforcement"]) if row is not None and row["enforcement"] else "preview_only",
        }

    def load_content_retention_policy(self) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by "
                "FROM content_retention_policies WHERE workspace_id=%s",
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
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO content_retention_policies(workspace_id,retention_days,enabled,enforcement,version,updated_at,updated_by) "
                "VALUES (%s,NULL,FALSE,'preview_only',0,%s,NULL) ON CONFLICT(workspace_id) DO NOTHING",
                (self.workspace_id, updated_at.astimezone(UTC)),
            )
            row = connection.execute(
                "SELECT version FROM content_retention_policies WHERE workspace_id=%s FOR UPDATE",
                (self.workspace_id,),
            ).fetchone()
            current_version = int(row["version"]) if row is not None else 0
            if current_version != expected_version:
                raise RetentionPolicyVersionConflict("Retention policy changed; reload before saving.")
            next_version = current_version + 1
            connection.execute(
                "UPDATE content_retention_policies SET retention_days=%s,enabled=%s,enforcement=%s,version=%s,updated_at=%s,updated_by=%s WHERE workspace_id=%s",
                (retention_days, enabled, enforcement, next_version, updated_at.astimezone(UTC), updated_by, self.workspace_id),
            )
            connection.execute(
                "INSERT INTO content_retention_policy_events(workspace_id,version,retention_days,enabled,enforcement,occurred_at,actor_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (self.workspace_id, next_version, retention_days, enabled, enforcement, updated_at.astimezone(UTC), updated_by),
            )
            saved = connection.execute(
                "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by FROM content_retention_policies WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchone()
        return self._retention_policy_view(saved)

    def load_content_retention_policy_events(self, limit: int = 50) -> list[dict[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Retention audit limit must be from 1 to 100.")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT version,retention_days,enabled,enforcement,occurred_at,actor_id "
                "FROM content_retention_policy_events WHERE workspace_id=%s ORDER BY version DESC LIMIT %s",
                (self.workspace_id, limit),
            ).fetchall()
        return [
            {
                "version": int(row["version"]),
                "retention_days": int(row["retention_days"]) if row["retention_days"] is not None else None,
                "enabled": bool(row["enabled"]),
                "enforcement": str(row["enforcement"]),
                "occurred_at": row["occurred_at"].astimezone(UTC).isoformat(),
                "actor_id": str(row["actor_id"]) if row["actor_id"] else None,
            }
            for row in rows
        ]

    def retention_metadata_report(self) -> dict[str, object]:
        """Report timestamp-column coverage without reading payloads or IDs."""
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            ticket_row = connection.execute(
                """SELECT COUNT(*) AS total,
                          COUNT(source_created_at) AS source_created_at_present,
                          COUNT(source_updated_at) AS source_updated_at_present,
                          COUNT(closed_at) AS closed_at_present
                   FROM cases WHERE workspace_id=%s""",
                (self.workspace_id,),
            ).fetchone()
            run_row = connection.execute(
                """SELECT COUNT(*) AS total,
                          COUNT(started_at) AS started_at_present,
                          COUNT(terminal_at) AS terminal_at_present
                   FROM runs WHERE workspace_id=%s""",
                (self.workspace_id,),
            ).fetchone()

        def coverage(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, int]:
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
        connection,
        *,
        retention_days: int,
        now: datetime,
    ) -> tuple[RetentionClassification, dict[str, str]]:
        now_utc = now.astimezone(UTC)
        cases = [
            dict(row)
            for row in connection.execute(
                "SELECT id, payload->>'status' AS status, closed_at FROM cases WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchall()
        ]
        runs = [
            dict(row)
            for row in connection.execute(
                """SELECT id, payload->>'case_id' AS case_id,
                          payload->>'status' AS status,
                          payload->>'ticket_comment_outcome' AS ticket_comment_outcome,
                          payload->>'ticket_comment_published' AS ticket_comment_published,
                          terminal_at
                   FROM runs WHERE workspace_id=%s""",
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
            "SELECT run_id, case_id FROM published_run_claims WHERE workspace_id=%s AND state<>'completed'",
            (self.workspace_id,),
        ).fetchall():
            protected_run_ids.add(str(row["run_id"]))
            claim_protected_case_ids.add(str(row["case_id"]))
        for row in connection.execute(
            "SELECT run_id, case_id FROM ticket_reply_claims WHERE workspace_id=%s AND state='attempting'",
            (self.workspace_id,),
        ).fetchall():
            protected_run_ids.add(str(row["run_id"]))
            claim_protected_case_ids.add(str(row["case_id"]))
        for query, params in (
            ("SELECT run_id FROM model_review_claims WHERE workspace_id=%s", (self.workspace_id,)),
            ("SELECT run_id FROM private_run_checkpoints WHERE workspace_id=%s AND expires_at>%s", (self.workspace_id, now_utc)),
            ("SELECT run_id FROM review_envelope_requests WHERE workspace_id=%s AND expires_at>%s", (self.workspace_id, now_utc)),
        ):
            protected_run_ids.update(
                str(row["run_id"])
                for row in connection.execute(query, params).fetchall()
            )
        active_case_ids = {
            str(row["case_id"])
            for row in connection.execute(
                "SELECT case_id FROM auto_triage_claims WHERE workspace_id=%s AND state IN ('running','pending')",
                (self.workspace_id,),
            ).fetchall()
        }
        audited_case_ids = {
            str(row["case_id"])
            for row in connection.execute(
                "SELECT DISTINCT case_id FROM run_events WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchall()
        }
        pseudonymous_refs = {
            reference
            for reference in audited_case_ids
            if reference.startswith("case:v1:")
        }
        tombstone_rows = connection.execute(
            "SELECT case_ref, key_check FROM content_purge_tombstones WHERE workspace_id=%s",
            (self.workspace_id,),
        ).fetchall()
        run_tombstone_rows = connection.execute(
            "SELECT key_check FROM content_purge_run_tombstones WHERE workspace_id=%s",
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
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            classification, _ = self._classify_content_retention(
                connection, retention_days=retention_days, now=now
            )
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

        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, "__content_retention_purge__"),
            )
            policy_row = connection.execute(
                "SELECT retention_days,enabled,enforcement,version,updated_at,updated_by "
                "FROM content_retention_policies WHERE workspace_id=%s FOR UPDATE",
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
                    f"SELECT key_check FROM {table} WHERE workspace_id=%s LIMIT 1",
                    (self.workspace_id,),
                ).fetchone()
                if existing_key is not None and not hmac.compare_digest(
                    str(existing_key["key_check"]), expected_check
                ):
                    raise ContentPurgeRestoreBlocked(
                        "The runner's audit key changed after content purge; purge is blocked."
                    )

            expired_checkpoints = connection.execute(
                "DELETE FROM private_run_checkpoints WHERE workspace_id=%s AND expires_at<=%s",
                (self.workspace_id, current),
            ).rowcount
            connection.execute(
                "DELETE FROM review_envelope_requests WHERE workspace_id=%s AND expires_at<=%s",
                (self.workspace_id, current),
            )

            initial_classification, initial_run_cases = self._classify_content_retention(
                connection, retention_days=int(retention_days), now=current
            )
            candidate_case_ids = sorted(
                set(initial_classification.eligible_case_ids)
                | {
                    initial_run_cases[rid]
                    for rid in initial_classification.eligible_run_ids
                    if rid in initial_run_cases
                }
            )
            for case_id in candidate_case_ids:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                    (self.workspace_id, case_id),
                )

            classification, _ = self._classify_content_retention(
                connection, retention_days=int(retention_days), now=current
            )
            case_ids_list = sorted(classification.eligible_case_ids)
            run_ids_list = sorted(classification.eligible_run_ids)
            if run_ids_list:
                connection.execute(
                    "SELECT id FROM runs WHERE workspace_id=%s AND id=ANY(%s) FOR UPDATE",
                    (self.workspace_id, run_ids_list),
                )
            if case_ids_list:
                connection.execute(
                    "SELECT id FROM cases WHERE workspace_id=%s AND id=ANY(%s) FOR UPDATE",
                    (self.workspace_id, case_ids_list),
                )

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
                    placeholder="%s",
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
                    placeholder="%s",
                )
                tombstones_written += 1

            deleted_checkpoints = max(0, expired_checkpoints)
            deleted_claims = 0
            deleted_runs = 0
            deleted_cases = 0

            if run_ids_list:
                deleted_checkpoints += max(
                    0,
                    connection.execute(
                        "DELETE FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=ANY(%s)",
                        (self.workspace_id, run_ids_list),
                    ).rowcount,
                )
                connection.execute(
                    "DELETE FROM review_envelope_requests WHERE workspace_id=%s AND run_id=ANY(%s)",
                    (self.workspace_id, run_ids_list),
                )
                for claim_table in ("model_review_claims", "ticket_reply_claims", "published_run_claims"):
                    deleted_claims += max(
                        0,
                        connection.execute(
                            f"DELETE FROM {claim_table} WHERE workspace_id=%s AND run_id=ANY(%s)",
                            (self.workspace_id, run_ids_list),
                        ).rowcount,
                    )
                deleted_runs += max(
                    0,
                    connection.execute(
                        "DELETE FROM runs WHERE workspace_id=%s AND id=ANY(%s)",
                        (self.workspace_id, run_ids_list),
                    ).rowcount,
                )

            if case_ids_list:
                for claim_table in ("ticket_reply_claims", "published_run_claims", "auto_triage_claims"):
                    deleted_claims += max(
                        0,
                        connection.execute(
                            f"DELETE FROM {claim_table} WHERE workspace_id=%s AND case_id=ANY(%s)",
                            (self.workspace_id, case_ids_list),
                        ).rowcount,
                    )
                deleted_cases += max(
                    0,
                    connection.execute(
                        "DELETE FROM cases WHERE workspace_id=%s AND id=ANY(%s)",
                        (self.workspace_id, case_ids_list),
                    ).rowcount,
                )
                monitor_row = connection.execute(
                    "SELECT payload FROM monitor_state WHERE workspace_id=%s AND id='jira' FOR UPDATE",
                    (self.workspace_id,),
                ).fetchone()
                if monitor_row is not None:
                    monitor_payload = monitor_row["payload"]
                    if isinstance(monitor_payload, str):
                        try:
                            monitor_payload = json.loads(monitor_payload)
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
                            "UPDATE monitor_state SET payload=%s WHERE workspace_id=%s AND id='jira'",
                            (self._jsonb(monitor_payload), self.workspace_id),
                        )

            purge_id: str | None = None
            if deleted_cases or deleted_runs or deleted_checkpoints or deleted_claims or tombstones_written:
                purge_id = uuid4().hex
                connection.execute(
                    """INSERT INTO content_purge_events(
                           workspace_id,purge_id,policy_version,retention_days,purged_at,actor_id,
                           deleted_cases,deleted_runs,deleted_checkpoints,deleted_claims,tombstones_written
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        self.workspace_id,
                        purge_id,
                        policy_version,
                        int(retention_days),
                        current,
                        actor_id,
                        deleted_cases,
                        deleted_runs,
                        deleted_checkpoints,
                        deleted_claims,
                        tombstones_written,
                    ),
                )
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

    def load_content_purge_events(self, limit: int = 50) -> list[dict[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Content purge audit limit must be from 1 to 100.")
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT purge_id,policy_version,retention_days,purged_at,actor_id,
                          deleted_cases,deleted_runs,deleted_checkpoints,deleted_claims,tombstones_written
                   FROM content_purge_events WHERE workspace_id=%s
                   ORDER BY purged_at DESC, purge_id DESC LIMIT %s""",
                (self.workspace_id, limit),
            ).fetchall()
        return [
            {
                "purge_id": str(row["purge_id"]),
                "policy_version": int(row["policy_version"]),
                "retention_days": int(row["retention_days"]),
                "purged_at": self._iso(row["purged_at"]),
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
        with self._connect() as connection:
            return _purged_case_ids_in_tx(connection, self.workspace_id, case_ids, "%s")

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
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            inserted = connection.execute(
                """INSERT INTO auto_triage_claims(
                       workspace_id, case_id, state, attempts, lease_owner, lease_until, updated_at
                   ) VALUES (%s, %s, 'running', 1, %s,
                             clock_timestamp() + (%s * INTERVAL '1 second'), clock_timestamp())
                   ON CONFLICT(workspace_id, case_id) DO NOTHING
                   RETURNING attempts""",
                (self.workspace_id, case_id, lease_owner, lease_seconds),
            ).fetchone()
            if inserted is not None:
                return {"state": "acquired", "attempt": 1, "lease_owner": lease_owner}

            row = connection.execute(
                "SELECT state, attempts, lease_until, "
                "(lease_until > clock_timestamp()) AS lease_active FROM auto_triage_claims "
                "WHERE workspace_id=%s AND case_id=%s FOR UPDATE",
                (self.workspace_id, case_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Auto-triage claim disappeared during acquisition.")
            state = str(row["state"])
            attempts = int(row["attempts"])
            if state in {"completed", "exhausted"}:
                return {"state": state, "attempt": attempts}
            if state == "running" and row["lease_active"]:
                return {"state": "in_progress", "attempt": attempts}
            if attempts >= max_attempts:
                connection.execute(
                    "UPDATE auto_triage_claims SET state='exhausted', lease_owner=NULL, "
                    "lease_until=NULL, updated_at=clock_timestamp() WHERE workspace_id=%s AND case_id=%s",
                    (self.workspace_id, case_id),
                )
                return {"state": "exhausted", "attempt": attempts}
            attempt = attempts + 1
            connection.execute(
                "UPDATE auto_triage_claims SET state='running', attempts=%s, lease_owner=%s, "
                "lease_until=clock_timestamp() + (%s * INTERVAL '1 second'), "
                "updated_at=clock_timestamp() WHERE workspace_id=%s AND case_id=%s",
                (attempt, lease_owner, lease_seconds, self.workspace_id, case_id),
            )
            return {"state": "acquired", "attempt": attempt, "lease_owner": lease_owner}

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
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE auto_triage_claims SET state=CASE WHEN %s THEN 'pending' WHEN %s THEN 'completed' "
                "WHEN attempts>=%s THEN 'exhausted' ELSE 'pending' END, lease_owner=NULL, "
                "attempts=CASE WHEN %s THEN GREATEST(0,attempts-1) ELSE attempts END, "
                "lease_until=NULL, updated_at=clock_timestamp() WHERE workspace_id=%s AND case_id=%s "
                "AND state='running' AND lease_owner=%s AND lease_until>clock_timestamp()",
                (defer_for_quota, completed, max_attempts, defer_for_quota, self.workspace_id, case_id, lease_owner),
            )
            return cursor.rowcount == 1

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
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE auto_triage_claims SET lease_until=clock_timestamp() + (%s * INTERVAL '1 second'), "
                "updated_at=clock_timestamp() WHERE workspace_id=%s AND case_id=%s "
                "AND state='running' AND lease_owner=%s AND lease_until>clock_timestamp()",
                (lease_seconds, self.workspace_id, case_id, lease_owner),
            )
            return cursor.rowcount == 1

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
        with self._connect() as connection:
            inserted = connection.execute(
                """INSERT INTO monitor_cycle_claims(
                       workspace_id, id, lease_owner, lease_until, next_poll_at
                   ) VALUES (%s, 'jira-queue', %s,
                             clock_timestamp() + (%s * INTERVAL '1 second'), NULL)
                   ON CONFLICT(workspace_id, id) DO NOTHING RETURNING lease_until""",
                (self.workspace_id, lease_owner, lease_seconds),
            ).fetchone()
            if inserted is not None:
                return {
                    "state": "acquired",
                    "lease_owner": lease_owner,
                    "lease_until": inserted["lease_until"],
                }
            row = connection.execute(
                "SELECT lease_owner, lease_until, next_poll_at, "
                "(lease_until > clock_timestamp()) AS lease_active, "
                "(next_poll_at > clock_timestamp()) AS poll_not_due FROM monitor_cycle_claims "
                "WHERE workspace_id=%s AND id='jira-queue' FOR UPDATE",
                (self.workspace_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Jira monitor claim disappeared during acquisition.")
            if row["lease_until"] is not None and row["lease_active"]:
                return {"state": "busy", "lease_until": row["lease_until"]}
            if row["next_poll_at"] is not None and row["poll_not_due"]:
                return {"state": "not_due", "next_poll_at": row["next_poll_at"]}
            updated = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=%s, "
                "lease_until=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id='jira-queue' RETURNING lease_until",
                (lease_owner, lease_seconds, self.workspace_id),
            ).fetchone()
            return {
                "state": "acquired",
                "lease_owner": lease_owner,
                "lease_until": updated["lease_until"],
            }

    def renew_jira_monitor_cycle(
        self,
        *,
        lease_owner: str,
        now: datetime,
        lease_seconds: int = 120,
    ) -> bool:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_until=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id='jira-queue' AND lease_owner=%s "
                "AND lease_until>clock_timestamp()",
                (
                    lease_seconds,
                    self.workspace_id,
                    lease_owner,
                ),
            )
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
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL, "
                "next_poll_at=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id='jira-queue' AND lease_owner=%s",
                (
                    interval_seconds,
                    self.workspace_id,
                    lease_owner,
                ),
            )
            return cursor.rowcount == 1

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
        with self._connect() as connection:
            inserted = connection.execute(
                """INSERT INTO monitor_cycle_claims(
                       workspace_id, id, lease_owner, lease_until, next_poll_at
                   ) VALUES (%s, %s, %s,
                             clock_timestamp() + (%s * INTERVAL '1 second'), NULL)
                   ON CONFLICT(workspace_id, id) DO NOTHING RETURNING lease_until""",
                (self.workspace_id, task_id, lease_owner, lease_seconds),
            ).fetchone()
            if inserted is not None:
                return {
                    "state": "acquired",
                    "lease_owner": lease_owner,
                    "lease_until": inserted["lease_until"],
                }
            row = connection.execute(
                "SELECT lease_until, (lease_until > clock_timestamp()) AS lease_active "
                "FROM monitor_cycle_claims WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, task_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Manual ITSM sync claim disappeared during acquisition.")
            if row["lease_until"] is not None and row["lease_active"]:
                return {"state": "busy", "lease_until": row["lease_until"]}
            updated = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=%s, "
                "lease_until=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id=%s RETURNING lease_until",
                (lease_owner, lease_seconds, self.workspace_id, task_id),
            ).fetchone()
            return {
                "state": "acquired",
                "lease_owner": lease_owner,
                "lease_until": updated["lease_until"],
            }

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
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_until=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id=%s AND lease_owner=%s "
                "AND lease_until>clock_timestamp()",
                (lease_seconds, self.workspace_id, task_id, lease_owner),
            )
            return cursor.rowcount == 1

    def release_manual_itsm_sync(
        self, *, provider_id: str, lease_owner: str
    ) -> bool:
        task_id = _manual_itsm_sync_task_id(provider_id)
        if not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL "
                "WHERE workspace_id=%s AND id=%s AND lease_owner=%s",
                (self.workspace_id, task_id, lease_owner),
            )
            return cursor.rowcount == 1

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
        with self._connect() as connection:
            inserted = connection.execute(
                """INSERT INTO monitor_cycle_claims(
                       workspace_id, id, lease_owner, lease_until, next_poll_at
                   ) VALUES (%s, %s, %s,
                             clock_timestamp() + (%s * INTERVAL '1 second'),
                             clock_timestamp() + (%s * INTERVAL '1 second'))
                   ON CONFLICT(workspace_id, id) DO NOTHING RETURNING lease_until""",
                (self.workspace_id, task_id, lease_owner, lease_seconds, interval_seconds),
            ).fetchone()
            if inserted is not None:
                return {
                    "state": "acquired",
                    "lease_owner": lease_owner,
                    "lease_until": inserted["lease_until"],
                }
            row = connection.execute(
                "SELECT lease_until, next_poll_at, "
                "(lease_until > clock_timestamp()) AS lease_active, "
                "(next_poll_at > clock_timestamp()) AS poll_not_due FROM monitor_cycle_claims "
                "WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, task_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Periodic task claim disappeared during acquisition.")
            if row["lease_until"] is not None and row["lease_active"]:
                return {"state": "busy", "lease_until": row["lease_until"]}
            if row["next_poll_at"] is not None and row["poll_not_due"]:
                return {"state": "not_due", "next_poll_at": row["next_poll_at"]}
            updated = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=%s, "
                "lease_until=clock_timestamp() + (%s * INTERVAL '1 second'), "
                "next_poll_at=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id=%s RETURNING lease_until",
                (lease_owner, lease_seconds, interval_seconds, self.workspace_id, task_id),
            ).fetchone()
            return {
                "state": "acquired",
                "lease_owner": lease_owner,
                "lease_until": updated["lease_until"],
            }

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
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE monitor_cycle_claims SET lease_owner=NULL, lease_until=NULL, "
                "next_poll_at=clock_timestamp() + (%s * INTERVAL '1 second') "
                "WHERE workspace_id=%s AND id=%s AND lease_owner=%s",
                (interval_seconds, self.workspace_id, task_id, lease_owner),
            )
            return cursor.rowcount == 1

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
        for value, label in (
            (idempotency_key, "idempotency_key"),
            (proposed_run_id, "run_id"),
            (case_id, "case_id"),
            (workflow_id, "workflow_id"),
            (lease_owner, "lease_owner"),
        ):
            if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
                raise ValueError(f"{label} must be a short stable identifier.")
        if (
            workflow_version < 1
            or not re.fullmatch(r"[a-f0-9]{64}", workflow_content_hash)
            or not re.fullmatch(r"[a-f0-9]{64}", request_fingerprint)
        ):
            raise ValueError("Published workflow identity is invalid.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")

        # `now` is part of the shared runner-store interface, but a worker clock
        # must never decide when a distributed Postgres lease expires.
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            row = connection.execute(
                "SELECT *, lease_until > clock_timestamp() AS lease_active "
                "FROM published_run_claims WHERE workspace_id=%s AND idempotency_key=%s FOR UPDATE",
                (self.workspace_id, idempotency_key),
            ).fetchone()
            if row is not None:
                stored = (
                    row["case_id"], row["workflow_id"], row["workflow_version"],
                    row["workflow_content_hash"],
                )
                requested = (case_id, workflow_id, workflow_version, workflow_content_hash)
                if stored != requested or row["request_fingerprint"] != request_fingerprint:
                    raise ValueError(
                        "Idempotency key was already used for a different case, workflow, or request options."
                    )
                if row["state"] == "completed":
                    return {
                        "state": "completed", "run_id": row["run_id"],
                        "attempt": row["attempt"],
                        "model_calls_reserved": row["model_calls_reserved"],
                    }
                if row["state"] == "running" and row["lease_active"]:
                    return {
                        "state": "in_progress", "run_id": row["run_id"],
                        "attempt": row["attempt"],
                        "model_calls_reserved": row["model_calls_reserved"],
                    }
            competing = connection.execute(
                "SELECT 1 FROM published_run_claims WHERE workspace_id=%s AND case_id=%s "
                "AND idempotency_key<>%s AND state='running' "
                "AND lease_until>clock_timestamp() LIMIT 1",
                (self.workspace_id, case_id, idempotency_key),
            ).fetchone()
            if competing is not None:
                return {"state": "case_in_progress"}
            if row is not None:
                attempt = int(row["attempt"]) + 1
                connection.execute(
                    """UPDATE published_run_claims
                       SET state='running', lease_owner=%s,
                           lease_until=clock_timestamp() + (%s * INTERVAL '1 second'),
                           attempt=%s, updated_at=clock_timestamp()
                       WHERE workspace_id=%s AND idempotency_key=%s""",
                    (lease_owner, lease_seconds, attempt, self.workspace_id, idempotency_key),
                )
                return {
                    "state": "acquired", "run_id": row["run_id"],
                    "attempt": attempt, "lease_owner": lease_owner,
                    "model_calls_reserved": row["model_calls_reserved"],
                }
            inserted = connection.execute(
                """INSERT INTO published_run_claims(
                    workspace_id, idempotency_key, run_id, case_id, workflow_id, workflow_version,
                    workflow_content_hash, request_fingerprint, state, lease_owner,
                    lease_until, attempt, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'running', %s,
                          clock_timestamp() + (%s * INTERVAL '1 second'), 1, clock_timestamp())
                ON CONFLICT(workspace_id, idempotency_key) DO NOTHING
                RETURNING run_id""",
                (
                    self.workspace_id,
                    idempotency_key,
                    proposed_run_id,
                    case_id,
                    workflow_id,
                    workflow_version,
                    workflow_content_hash,
                    request_fingerprint,
                    lease_owner,
                    lease_seconds,
                ),
            ).fetchone()
            if inserted is not None:
                return {
                    "state": "acquired",
                    "run_id": inserted["run_id"],
                    "attempt": 1,
                    "lease_owner": lease_owner,
                    "model_calls_reserved": 0,
                }

            row = connection.execute(
                "SELECT *, lease_until > clock_timestamp() AS lease_active "
                "FROM published_run_claims WHERE workspace_id=%s AND idempotency_key=%s FOR UPDATE",
                (self.workspace_id, idempotency_key),
            ).fetchone()
            if row is None:
                raise RuntimeError("Idempotency claim disappeared during acquisition.")
            stored = (
                row["case_id"],
                row["workflow_id"],
                row["workflow_version"],
                row["workflow_content_hash"],
            )
            requested = (case_id, workflow_id, workflow_version, workflow_content_hash)
            if stored != requested or row["request_fingerprint"] != request_fingerprint:
                raise ValueError(
                    "Idempotency key was already used for a different case, workflow, or request options."
                )
            if row["state"] == "completed":
                return {
                    "state": "completed",
                    "run_id": row["run_id"],
                    "attempt": row["attempt"],
                    "model_calls_reserved": row["model_calls_reserved"],
                }
            if row["state"] == "running" and row["lease_active"]:
                return {
                    "state": "in_progress",
                    "run_id": row["run_id"],
                    "attempt": row["attempt"],
                    "model_calls_reserved": row["model_calls_reserved"],
                }
            attempt = int(row["attempt"]) + 1
            connection.execute(
                """UPDATE published_run_claims
                   SET state='running', lease_owner=%s,
                       lease_until=clock_timestamp() + (%s * INTERVAL '1 second'),
                       attempt=%s, updated_at=clock_timestamp()
                   WHERE workspace_id=%s AND idempotency_key=%s""",
                (lease_owner, lease_seconds, attempt, self.workspace_id, idempotency_key),
            )
            return {
                "state": "acquired",
                "run_id": row["run_id"],
                "attempt": attempt,
                "lease_owner": lease_owner,
                "model_calls_reserved": row["model_calls_reserved"],
            }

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
        with self._connect() as connection:
            row = connection.execute(
                """UPDATE published_run_claims
                   SET model_calls_reserved=model_calls_reserved + 1,
                       updated_at=clock_timestamp()
                   WHERE workspace_id=%s AND idempotency_key=%s AND lease_owner=%s
                     AND attempt=%s AND state='running'
                     AND lease_until>clock_timestamp() AND model_calls_reserved<%s
                   RETURNING model_calls_reserved""",
                (
                    self.workspace_id,
                    idempotency_key,
                    lease_owner,
                    attempt,
                    max_calls,
                ),
            ).fetchone()
            if row is not None:
                self._reserve_workspace_model_calls_in_transaction(
                    connection,
                    workspace_id=self.workspace_id,
                    count=1,
                    limit=max_daily_calls,
                    now=now,
                )
                return int(row["model_calls_reserved"])
            claim = connection.execute(
                """SELECT model_calls_reserved FROM published_run_claims
                   WHERE workspace_id=%s AND idempotency_key=%s AND lease_owner=%s
                     AND attempt=%s AND state='running' AND lease_until>clock_timestamp()""",
                (self.workspace_id, idempotency_key, lease_owner, attempt),
            ).fetchone()
            if claim is None:
                raise ValueError("Published run execution lease was lost before model-call reservation.")
            raise RuntimeError("Run stopped at the configured model-call limit.")

    def fail_published_run_claim(
        self, idempotency_key: str, lease_owner: str, now: datetime
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """UPDATE published_run_claims
                   SET state='failed', lease_owner=NULL, lease_until=NULL, updated_at=%s
                   WHERE workspace_id=%s AND idempotency_key=%s AND lease_owner=%s AND state='running'""",
                (now.astimezone(UTC), self.workspace_id, idempotency_key, lease_owner),
            )

    def renew_published_run_claim(
        self,
        idempotency_key: str,
        lease_owner: str,
        now: datetime,
        *,
        lease_seconds: int = 3600,
    ) -> bool:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE published_run_claims
                   SET lease_until=clock_timestamp() + (%s * INTERVAL '1 second'),
                       updated_at=clock_timestamp()
                   WHERE workspace_id=%s AND idempotency_key=%s AND lease_owner=%s AND state='running'
                     AND lease_until>clock_timestamp()""",
                (
                    lease_seconds,
                    self.workspace_id,
                    idempotency_key,
                    lease_owner,
                ),
            )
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
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        if not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", case_id):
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
        now_utc = now.astimezone(UTC)
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            inserted = connection.execute(
                """INSERT INTO ticket_reply_claims(
                       workspace_id, run_id, case_id, request_fingerprint, state, attempted_at
                   ) VALUES (%s, %s, %s, %s, 'attempting', %s)
                   ON CONFLICT(workspace_id, run_id) DO NOTHING RETURNING run_id""",
                (self.workspace_id, run_id, case_id, request_fingerprint, now_utc),
            ).fetchone()
            if inserted is not None:
                if run is not None and audit_event is not None and event_input is not None:
                    self._persist_ticket_reply_attempt(
                        connection,
                        run=run,
                        audit_event=audit_event,
                        event_input=event_input,
                    )
                return {"state": "acquired"}
            existing = connection.execute(
                """SELECT case_id, request_fingerprint, state, comment_id
                   FROM ticket_reply_claims WHERE workspace_id=%s AND run_id=%s FOR UPDATE""",
                (self.workspace_id, run_id),
            ).fetchone()
            if existing is None:
                raise RuntimeError("Jira reply claim disappeared during acquisition.")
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
            if existing["state"] == "published":
                return {"state": "published", "comment_id": existing["comment_id"]}
            return {"state": "unknown"}

    def _persist_ticket_reply_attempt(
        self,
        connection,
        *,
        run: WorkflowResult,
        audit_event: tuple[str, str, str, dict[str, object]],
        event_input: RunEventInput,
    ) -> None:
        stored = connection.execute(
            "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
            (self.workspace_id, run.id),
        ).fetchone()
        if stored is None:
            raise ValueError("The durable workflow run required for this Jira reply is missing.")
        current = WorkflowResult.model_validate(stored["payload"])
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
            "INSERT INTO runs(workspace_id, id, payload, started_at, terminal_at) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT(workspace_id, id) DO UPDATE SET "
            "payload=EXCLUDED.payload, started_at=EXCLUDED.started_at, terminal_at=EXCLUDED.terminal_at",
            (
                self.workspace_id,
                run.id,
                self._jsonb(current.model_dump(mode="json")),
                started_at,
                current.terminal_at,
            ),
        )
        exists = connection.execute(
            "SELECT 1 FROM run_events WHERE workspace_id=%s AND run_id=%s AND event_type='publish.attempted' LIMIT 1",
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
        if not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", case_id):
            raise ValueError("case_id must be a short stable identifier.")
        if not isinstance(request_fingerprint, str) or not re.fullmatch(
            r"[a-f0-9]{64}", request_fingerprint
        ):
            raise ValueError("request_fingerprint must be a SHA-256 digest.")
        with self._connect() as connection:
            row = connection.execute(
                """SELECT case_id, request_fingerprint, state, attempted_at, comment_id
                   FROM ticket_reply_claims WHERE workspace_id=%s AND run_id=%s""",
                (self.workspace_id, run_id),
            ).fetchone()
        if row is None:
            return None
        if row["case_id"] != case_id or row["request_fingerprint"] != request_fingerprint:
            raise ValueError("This run already has a different Jira reply claim.")
        return {
            "state": row["state"],
            "attempted_at": (
                row["attempted_at"].astimezone(UTC).isoformat()
                if isinstance(row["attempted_at"], datetime)
                else str(row["attempted_at"])
            ),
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
        with self._connect() as connection:
            resolved_case_id = run.case_id if run is not None else None
            if resolved_case_id is None:
                claim_case = connection.execute(
                    "SELECT case_id FROM ticket_reply_claims WHERE workspace_id=%s AND run_id=%s",
                    (self.workspace_id, run_id),
                ).fetchone()
                if claim_case is not None:
                    resolved_case_id = str(claim_case["case_id"])
            if resolved_case_id is not None:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                    (self.workspace_id, resolved_case_id),
                )
                _ensure_case_not_purged(
                    connection, self.workspace_id, resolved_case_id, "%s"
                )
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            cursor = connection.execute(
                """UPDATE ticket_reply_claims SET state='published', comment_id=%s
                   WHERE workspace_id=%s AND run_id=%s AND request_fingerprint=%s AND state='attempting'""",
                (comment_id, self.workspace_id, run_id, request_fingerprint),
            )
            transitioned = cursor.rowcount == 1
            if cursor.rowcount == 1:
                pass
            else:
                existing = connection.execute(
                    "SELECT state, comment_id FROM ticket_reply_claims WHERE workspace_id=%s AND run_id=%s AND request_fingerprint=%s FOR UPDATE",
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
                        "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                        (self.workspace_id, run_id),
                    ).fetchone()
                    current_run = (
                        WorkflowResult.model_validate(current["payload"])
                        if current is not None
                        else None
                    )
                    if current_run is None or not current_run.ticket_comment_published:
                        write_run = True
                    elif current_run.ticket_comment_id != comment_id:
                        raise ValueError("Stored Jira comment ID conflicts with the confirmed reply.")
                success_event = connection.execute(
                    "SELECT 1 FROM run_events WHERE workspace_id=%s AND run_id=%s AND event_type='publish.succeeded' LIMIT 1",
                    (self.workspace_id, run_id),
                ).fetchone()
                if write_run:
                    retention = connection.execute(
                        "SELECT terminal_at FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                        (self.workspace_id, run.id),
                    ).fetchone()
                    existing_terminal = (
                        _trusted_utc_timestamp(retention["terminal_at"])
                        if retention is not None
                        else None
                    )
                    run.terminal_at = _retention_terminal_at(run, existing_terminal)
                    started_at = _trusted_utc_timestamp(run.started_at)
                    connection.execute(
                        "INSERT INTO runs(workspace_id, id, payload, started_at, terminal_at) "
                        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT(workspace_id, id) DO UPDATE SET "
                        "payload=EXCLUDED.payload, started_at=EXCLUDED.started_at, terminal_at=EXCLUDED.terminal_at",
                        (
                            self.workspace_id,
                            run.id,
                            self._jsonb(run.model_dump(mode="json")),
                            started_at,
                            run.terminal_at,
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
        if not _SAFE_RUN_ID.fullmatch(run_id) or not _SAFE_RUN_ID.fullmatch(stage_id):
            raise ValueError("run_id and stage_id must be short stable identifiers.")
        if attempt < 1 or ordinal < 0 or elapsed_ms < 0:
            raise ValueError("Execution step counters cannot be negative.")
        if status not in {"complete", "review", "warning", "pending", "failed"}:
            raise ValueError("Execution step status is unsupported.")
        with self._connect() as connection:
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            connection.execute(
                """INSERT INTO workflow_execution_steps(
                    workspace_id, run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self.workspace_id,
                    run_id,
                    attempt,
                    ordinal,
                    stage_id,
                    status,
                    elapsed_ms,
                    (recorded_at or datetime.now(UTC)).astimezone(UTC),
                ),
            )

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
        recorded_at_utc = recorded_at.astimezone(UTC)
        with self._connect() as connection:
            claim = connection.execute(
                "SELECT case_id FROM published_run_claims "
                "WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s "
                "AND lease_owner=%s AND attempt=%s AND state='running' "
                "AND lease_until>clock_timestamp()",
                (self.workspace_id, idempotency_key, run_id, lease_owner, attempt),
            ).fetchone()
            if claim is None:
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
                return False
            case_id = str(claim["case_id"])
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            renewed = connection.execute(
                """UPDATE published_run_claims
                   SET lease_until=clock_timestamp() + (%s * INTERVAL '1 second'),
                       updated_at=clock_timestamp()
                   WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s AND lease_owner=%s
                     AND attempt=%s AND state='running' AND lease_until>clock_timestamp()""",
                (
                    lease_seconds,
                    self.workspace_id,
                    idempotency_key,
                    run_id,
                    lease_owner,
                    attempt,
                ),
            )
            if renewed.rowcount != 1:
                return False
            connection.execute(
                """INSERT INTO workflow_execution_steps(
                       workspace_id, run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self.workspace_id,
                    run_id,
                    attempt,
                    ordinal,
                    stage_id,
                    status,
                    elapsed_ms,
                    recorded_at_utc,
                ),
            )
            if checkpoint_json is not None and private_checkpoint is not None:
                connection.execute(
                    """INSERT INTO private_run_checkpoints(
                           workspace_id, run_id, stage_id, binding_fingerprint,
                           source_snapshot_hash, payload, updated_at, expires_at
                       ) VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp(),
                                 clock_timestamp() + (%s * INTERVAL '1 hour'))
                       ON CONFLICT(workspace_id, run_id) DO UPDATE SET
                           stage_id=EXCLUDED.stage_id,
                           binding_fingerprint=EXCLUDED.binding_fingerprint,
                           source_snapshot_hash=EXCLUDED.source_snapshot_hash,
                           payload=EXCLUDED.payload,
                           updated_at=EXCLUDED.updated_at,
                           expires_at=EXCLUDED.expires_at""",
                    (
                        self.workspace_id,
                        run_id,
                        stage_id,
                        private_checkpoint["binding_fingerprint"],
                        private_checkpoint["source_snapshot_hash"],
                        self._jsonb(json.loads(checkpoint_json)),
                        private_checkpoint_retention_hours,
                    ),
                )
            return True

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
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM private_run_checkpoints "
                "WHERE workspace_id=%s AND expires_at<=clock_timestamp()",
                (self.workspace_id,),
            )
            row = connection.execute(
                """SELECT payload FROM private_run_checkpoints
                   WHERE workspace_id=%s AND run_id=%s AND binding_fingerprint=%s
                     AND source_snapshot_hash=%s AND expires_at>clock_timestamp()""",
                (self.workspace_id, run_id, binding_fingerprint, source_snapshot_hash),
            ).fetchone()
        if row is None:
            return None
        payload = row["payload"]
        return payload if isinstance(payload, dict) else None

    def delete_expired_private_run_checkpoints(self, now: datetime) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM private_run_checkpoints "
                "WHERE workspace_id=%s AND expires_at<=clock_timestamp()",
                (self.workspace_id,),
            )
            return max(0, cursor.rowcount)

    def update_private_run_checkpoint_retention(self, retention_hours: int) -> int:
        """Apply a shorter retention window to existing workspace checkpoints."""
        if not 1 <= retention_hours <= 24:
            raise ValueError("Private checkpoint retention must be from 1 to 24 hours.")
        with self._connect() as connection:
            connection.execute(
                """UPDATE private_run_checkpoints
                   SET expires_at=LEAST(
                       expires_at, updated_at + (%s * INTERVAL '1 hour')
                   )
                   WHERE workspace_id=%s""",
                (retention_hours, self.workspace_id),
            )
            cursor = connection.execute(
                "DELETE FROM private_run_checkpoints "
                "WHERE workspace_id=%s AND expires_at<=clock_timestamp()",
                (self.workspace_id,),
            )
            return max(0, cursor.rowcount)

    def list_execution_steps(self, run_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id, attempt, ordinal, stage_id, status, elapsed_ms, recorded_at
                   FROM workflow_execution_steps WHERE workspace_id=%s AND run_id=%s ORDER BY attempt, ordinal""",
                (self.workspace_id, run_id),
            ).fetchall()
        return [
            {**row, "recorded_at": self._iso(row["recorded_at"])} for row in rows
        ]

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
        with self._connect() as connection:
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            connection.execute(
                """INSERT INTO workflow_node_events(
                       workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                       reason_code,output_size_bytes,output_sha256,recorded_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    self.workspace_id, run_id, attempt, sequence, node_id, node_type,
                    status, reason_code, output_size_bytes, output_sha256, occurred_at,
                ),
            )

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
        with self._connect() as connection:
            claim = connection.execute(
                "SELECT case_id FROM published_run_claims "
                "WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s "
                "AND lease_owner=%s AND attempt=%s AND state='running' AND lease_until>%s",
                (self.workspace_id, idempotency_key, run_id, lease_owner, attempt, occurred_at),
            ).fetchone()
            if claim is None:
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
                return False
            case_id = str(claim["case_id"])
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            renewed = connection.execute(
                """UPDATE published_run_claims
                   SET lease_until=%s, updated_at=%s
                   WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s
                     AND lease_owner=%s AND attempt=%s AND state='running' AND lease_until>%s""",
                (
                    occurred_at + timedelta(seconds=lease_seconds), occurred_at,
                    self.workspace_id, idempotency_key, run_id, lease_owner, attempt, occurred_at,
                ),
            )
            if renewed.rowcount != 1:
                return False
            connection.execute(
                """INSERT INTO workflow_node_events(
                       workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                       reason_code,output_size_bytes,output_sha256,recorded_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    self.workspace_id, run_id, attempt, sequence, node_id, node_type,
                    status, reason_code, output_size_bytes, output_sha256, occurred_at,
                ),
            )
            return True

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
                occurred_at,
            ))
        assert latest_time is not None
        first_event = events[0]
        if any(
            event["run_id"] != first_event["run_id"]
            or event["attempt"] != first_event["attempt"]
            for event in events
        ):
            return False
        with self._connect() as connection:
            target_run_id = str(first_event["run_id"])
            claim = connection.execute(
                "SELECT case_id FROM published_run_claims "
                "WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s "
                "AND lease_owner=%s AND attempt=%s AND state='running' AND lease_until>%s",
                (self.workspace_id, idempotency_key, target_run_id, lease_owner, first_event["attempt"], latest_time),
            ).fetchone()
            if claim is None:
                _ensure_run_not_purged(connection, self.workspace_id, target_run_id, "%s")
                return False
            case_id = str(claim["case_id"])
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, target_run_id, "%s")
            renewed = connection.execute(
                """UPDATE published_run_claims
                   SET lease_until=%s, updated_at=%s
                   WHERE workspace_id=%s AND idempotency_key=%s AND run_id=%s
                     AND lease_owner=%s AND attempt=%s AND state='running' AND lease_until>%s""",
                (
                    latest_time + timedelta(seconds=lease_seconds), latest_time,
                    self.workspace_id, idempotency_key, target_run_id, lease_owner,
                    first_event["attempt"], latest_time,
                ),
            )
            if renewed.rowcount != 1:
                return False
            with connection.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO workflow_node_events(
                           workspace_id,run_id,attempt,sequence,node_id,node_type,status,
                           reason_code,output_size_bytes,output_sha256,recorded_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    validated,
                )
            return True

    def list_workflow_node_events(self, run_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT run_id,attempt,sequence,node_id,node_type,status,reason_code,
                          output_size_bytes,output_sha256,recorded_at
                   FROM workflow_node_events WHERE workspace_id=%s AND run_id=%s
                   ORDER BY attempt,sequence""",
                (self.workspace_id, run_id),
            ).fetchall()
        return [
            {**row, "recorded_at": self._iso(row["recorded_at"])} for row in rows
        ]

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
        event_input: RunEventInput | None = None
        if audit_event is not None:
            event_run_id, case_id, event_type, metadata = audit_event
            if not isinstance(event_run_id, str) or not _SAFE_RUN_ID.fullmatch(event_run_id):
                raise ValueError("run_id must be a short stable identifier.")
            if event_run_id != run.id:
                raise ValueError("Audit event run_id must match the saved run.")
            event_input = self._validate_event_input(case_id, event_type, metadata)
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, run.case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, run.case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run.id, "%s")
            retention_row = connection.execute(
                "SELECT terminal_at FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, run.id),
            ).fetchone()
            previous_terminal_at = (
                _trusted_utc_timestamp(retention_row["terminal_at"])
                if retention_row is not None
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
                    "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                    (self.workspace_id, run.id),
                ).fetchone()
                if current is None:
                    return False
                current_run = WorkflowResult.model_validate(current["payload"])
                if model_review_claim is None:
                    active_review = connection.execute(
                        "SELECT 1 FROM model_review_claims WHERE workspace_id=%s AND run_id=%s FOR UPDATE",
                        (self.workspace_id, run.id),
                    ).fetchone()
                    if active_review is not None:
                        return False
                if model_review_claim is not None:
                    owner, used_calls = model_review_claim
                    claim = connection.execute(
                        "SELECT approval_version, reserved_calls, lease_owner FROM model_review_claims WHERE workspace_id=%s AND run_id=%s FOR UPDATE",
                        (self.workspace_id, run.id),
                    ).fetchone()
                    if (
                        claim is None
                        or claim["lease_owner"] != owner
                        or claim["approval_version"] != current_run.approval_version
                        or used_calls < 0
                        or used_calls > claim["reserved_calls"]
                    ):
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
                    return False
            if auto_triage_claim is not None:
                case_id, lease_owner = auto_triage_claim
                cursor = connection.execute(
                    "UPDATE auto_triage_claims SET state='completed', lease_owner=NULL, "
                    "lease_until=NULL, updated_at=clock_timestamp() "
                    "WHERE workspace_id=%s AND case_id=%s AND state='running' "
                    "AND lease_owner=%s AND lease_until>clock_timestamp()",
                    (self.workspace_id, case_id, lease_owner),
                )
                if cursor.rowcount != 1:
                    return False
            connection.execute(
                "INSERT INTO runs(workspace_id, id, payload, started_at, terminal_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT(workspace_id, id) DO UPDATE SET "
                "payload=EXCLUDED.payload, started_at=EXCLUDED.started_at, terminal_at=EXCLUDED.terminal_at",
                (
                    self.workspace_id,
                    run.id,
                    self._jsonb(run.model_dump(mode="json")),
                    started_at,
                    run.terminal_at,
                ),
            )
            if audit_event is not None and event_input is not None:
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
                    "DELETE FROM model_review_claims WHERE workspace_id=%s AND run_id=%s AND lease_owner=%s",
                    (self.workspace_id, run.id, owner),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Model review claim was lost before completion.")
            if execution_claim is not None:
                cursor = connection.execute(
                    """UPDATE published_run_claims
                       SET state='completed', lease_owner=NULL, lease_until=NULL
                       WHERE workspace_id=%s AND idempotency_key=%s AND lease_owner=%s AND run_id=%s
                         AND state='running'""",
                    (self.workspace_id, execution_claim[0], execution_claim[1], run.id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Published run lease was lost before completion.")
                connection.execute(
                    "DELETE FROM private_run_checkpoints WHERE workspace_id=%s AND run_id=%s",
                    (self.workspace_id, run.id),
                )
        return True

    def _insert_run_event(
        self,
        connection,
        *,
        workspace_id: str,
        run_id: str,
        case_id: str,
        event_type: str,
        metadata: RunEventInput,
    ) -> RunAuditEvent:
        event_id = uuid4().hex
        occurred_at = datetime.now(UTC)
        audit_hash_key = _runner_audit_hash_key()
        stored_case_id = (
            runner_case_reference(audit_hash_key, workspace_id, case_id)
            if audit_hash_key is not None
            else case_id
        )
        case_ref_version = 1 if audit_hash_key is not None else 0
        row = connection.execute(
            """INSERT INTO run_events(
                workspace_id, event_id, run_id, case_id, case_ref_version, event_type, occurred_at,
                from_status, to_status, decision_version, score, outcome,
                model_calls_delta, actor_id, actor_role
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING sequence""",
            (
                workspace_id,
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
        ).fetchone()
        connection.execute(
            """INSERT INTO run_event_outbox(workspace_id, event_id, state, attempts, available_at)
               VALUES (%s, %s, 'pending', 0, %s)""",
            (workspace_id, event_id, occurred_at),
        )
        return RunAuditEvent(
            sequence=row["sequence"],
            event_id=event_id,
            run_id=run_id,
            case_id=case_id,
            event_type=event_type,
            occurred_at=self._iso(occurred_at),
            **metadata.model_dump(),
        )

    def append_run_event(
        self,
        run_id: str,
        case_id: str,
        event_type: str,
        metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be a short stable identifier.")
        event_metadata = self._validate_event_input(case_id, event_type, metadata)
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            event = self._insert_run_event(
                connection,
                workspace_id=self.workspace_id,
                run_id=run_id,
                case_id=case_id,
                event_type=event_type,
                metadata=event_metadata,
            )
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
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (self.workspace_id, case_id),
            )
            _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
            _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            if row is None:
                raise ValueError("Workflow run not found for demo publication.")
            run = WorkflowResult.model_validate(row["payload"])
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
                   WHERE workspace_id=%s AND run_id=%s AND event_type='publish.simulated'
                   ORDER BY sequence LIMIT 1 FOR UPDATE""",
                (self.workspace_id, run_id),
            ).fetchone()
            if existing is not None:
                event = RunAuditEvent.model_validate(
                    {**existing, "occurred_at": self._iso(existing["occurred_at"])}
                )
                if (
                    event.case_id != case_id
                    or event.decision_version != decision_version
                    or event.outcome != "simulated"
                ):
                    raise ValueError("A conflicting demo publication event exists.")
                return event.model_dump(mode="json", exclude_none=True)
            event = self._insert_run_event(
                connection,
                workspace_id=self.workspace_id,
                run_id=run_id,
                case_id=case_id,
                event_type="publish.simulated",
                metadata=event_metadata,
            )
        return event.model_dump(mode="json", exclude_none=True)

    def list_run_events(self, run_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT sequence, event_id, run_id, case_id, event_type,
                          occurred_at, from_status, to_status, decision_version,
                          score, outcome, model_calls_delta, actor_id, actor_role
                   FROM run_events WHERE workspace_id=%s AND run_id=%s ORDER BY sequence""",
                (self.workspace_id, run_id),
            ).fetchall()
        return [
            RunAuditEvent.model_validate(
                {**row, "occurred_at": self._iso(row["occurred_at"])}
            ).model_dump(mode="json", exclude_none=True)
            for row in rows
        ]

    def claim_run_event_outbox(
        self,
        *,
        lease_owner: str,
        now: datetime,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[dict[str, object]]:
        if not isinstance(lease_owner, str) or not _SAFE_RUN_ID.fullmatch(lease_owner):
            raise ValueError("lease_owner must be a short stable identifier.")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600.")
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT event_id FROM run_event_outbox
                   WHERE workspace_id=%s AND available_at <= clock_timestamp()
                     AND authorization_paused=FALSE
                     AND (state='pending' OR (state='leased' AND lease_until <= clock_timestamp()))
                   ORDER BY available_at, event_id
                   LIMIT %s FOR UPDATE SKIP LOCKED""",
                (self.workspace_id, limit),
            ).fetchall()
            if not rows:
                return []
            lease_tokens = {row["event_id"]: uuid4().hex for row in rows}
            for event_id, lease_token in lease_tokens.items():
                connection.execute(
                    """UPDATE run_event_outbox
                       SET state='leased', lease_owner=%s, lease_token=%s,
                           lease_until=clock_timestamp() + (%s * INTERVAL '1 second'),
                           attempts=attempts+1
                       WHERE workspace_id=%s AND event_id=%s""",
                    (lease_owner, lease_token, lease_seconds, self.workspace_id, event_id),
                )
            event_ids = list(lease_tokens)
            event_rows = connection.execute(
                """SELECT e.sequence, e.event_id, e.run_id, e.case_id, e.event_type,
                          e.occurred_at, e.from_status, e.to_status, e.decision_version,
                          e.score, e.outcome, e.model_calls_delta, e.actor_id, e.actor_role, o.attempts
                   FROM run_events e JOIN run_event_outbox o USING(workspace_id, event_id)
                   WHERE e.workspace_id=%s AND e.event_id = ANY(%s) ORDER BY e.sequence""",
                (self.workspace_id, event_ids),
            ).fetchall()
            result = []
            for row in event_rows:
                event_payload = {
                    key: self._iso(row[key]) if key == "occurred_at" else row[key]
                    for key in RunAuditEvent.model_fields
                }
                value = RunAuditEvent.model_validate(event_payload).model_dump(
                    mode="json", exclude_none=True
                )
                value["attempts"] = row["attempts"]
                value["lease_token"] = lease_tokens[row["event_id"]]
                result.append(value)
            return result

    def acknowledge_run_event_outbox(
        self, event_id: str, lease_token: str, now: datetime
    ) -> bool:
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
            raise ValueError("event_id is invalid.")
        if not isinstance(lease_token, str) or not re.fullmatch(r"[a-f0-9]{32}", lease_token):
            raise ValueError("lease_token is invalid.")
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET state='delivered', delivered_at=clock_timestamp(), lease_owner=NULL,
                       lease_token=NULL, lease_until=NULL, last_error_code=NULL
                   WHERE workspace_id=%s AND event_id=%s AND state='leased' AND lease_token=%s
                     AND lease_until>clock_timestamp()""",
                (self.workspace_id, event_id, lease_token),
            )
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
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
            raise ValueError("event_id is invalid.")
        if not isinstance(lease_token, str) or not re.fullmatch(r"[a-f0-9]{32}", lease_token):
            raise ValueError("lease_token is invalid.")
        if not isinstance(pause_authorization, bool):
            raise TypeError("pause_authorization must be a boolean.")
        if error_code is not None and not re.fullmatch(r"[a-z0-9_.-]{1,64}", error_code):
            raise ValueError("error_code must be a short non-sensitive code.")
        retry_delay_seconds = max(
            0.0,
            (available_at.astimezone(UTC) - now.astimezone(UTC)).total_seconds(),
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET state='pending',
                       available_at=clock_timestamp() + (%s * INTERVAL '1 second'), lease_owner=NULL,
                       lease_token=NULL, lease_until=NULL, last_error_code=%s,
                       authorization_paused=%s
                   WHERE workspace_id=%s AND event_id=%s AND state='leased' AND lease_token=%s
                     AND lease_until>clock_timestamp()""",
                (retry_delay_seconds, error_code, pause_authorization, self.workspace_id, event_id, lease_token),
            )
            return cursor.rowcount == 1

    def resume_authorization_blocked_run_event_outbox(self, now: datetime) -> int:
        """Make auth-paused metadata events eligible after runner credentials are repaired."""
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE run_event_outbox
                   SET authorization_paused=FALSE, available_at=clock_timestamp(), last_error_code=NULL
                   WHERE workspace_id=%s AND authorization_paused=TRUE AND state='pending'""",
                (self.workspace_id,),
            )
            return cursor.rowcount

    def run_event_outbox_counts(self) -> dict[str, int]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT state, authorization_paused, COUNT(*) AS count
                   FROM run_event_outbox WHERE workspace_id=%s GROUP BY state, authorization_paused""",
                (self.workspace_id,),
            ).fetchall()
        counts = {"pending": 0, "leased": 0, "delivered": 0, "paused": 0}
        for row in rows:
            state = "paused" if row["authorization_paused"] else row["state"]
            counts[state] += int(row["count"])
        return counts

    def reserve_workspace_model_calls(self, *, count: int = 1, limit: int, now: datetime) -> int:
        with self._connect() as connection:
            return self._reserve_workspace_model_calls_in_transaction(
                connection, workspace_id=self.workspace_id, count=count, limit=limit, now=now
            )

    def workspace_model_calls_today(self, now: datetime) -> int:
        usage_day = now.astimezone(UTC).date()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT calls_reserved FROM workspace_model_usage WHERE workspace_id=%s AND usage_day=%s",
                (self.workspace_id, usage_day),
            ).fetchone()
        return int(row["calls_reserved"]) if row is not None else 0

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
        if retention_hours is not None and not 1 <= retention_hours <= 24:
            raise ValueError("Private checkpoint retention must be from 1 to 24 hours.")
        event = ConfigurationAuditEvent(
            event_id=uuid4().hex,
            occurred_at=current.astimezone(UTC).isoformat(),
            changed_scopes=sorted(set(changed_scopes)),
            **metadata,
        )
        with self._connect() as connection:
            if retention_hours is not None:
                connection.execute(
                    """UPDATE private_run_checkpoints
                       SET expires_at=LEAST(
                           expires_at, updated_at + (%s * INTERVAL '1 hour')
                       )
                       WHERE workspace_id=%s""",
                    (retention_hours, self.workspace_id),
                )
                connection.execute(
                    "DELETE FROM private_run_checkpoints "
                    "WHERE workspace_id=%s AND expires_at<=clock_timestamp()",
                    (self.workspace_id,),
                )
            connection.execute(
                "INSERT INTO configuration_audit_events(workspace_id,event_id,occurred_at,changed_scopes,actor_id,actor_role) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    self.workspace_id,
                    event.event_id,
                    current.astimezone(UTC),
                    self._jsonb(event.changed_scopes),
                    event.actor_id,
                    event.actor_role,
                ),
            )
        return event.model_dump(mode="json", exclude_none=True)

    def list_configuration_audit_events(self, limit: int = 20) -> list[dict[str, object]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("Configuration audit event limit must be from 1 to 100.")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event_id,occurred_at,changed_scopes,actor_id,actor_role "
                "FROM configuration_audit_events WHERE workspace_id=%s "
                "ORDER BY occurred_at DESC,event_id DESC LIMIT %s",
                (self.workspace_id, limit),
            ).fetchall()
        events: list[dict[str, object]] = []
        for row in rows:
            event = ConfigurationAuditEvent(
                event_id=str(row["event_id"]),
                occurred_at=self._iso(row["occurred_at"]),
                changed_scopes=list(row["changed_scopes"]),
                actor_id=row["actor_id"],
                actor_role=row["actor_role"],
            )
            events.append(event.model_dump(mode="json", exclude_none=True))
        return events

    def _require_review_runner(self, connection, runner_id: str, *, lock: bool = False) -> None:
        lock_clause = " FOR UPDATE" if lock else " FOR SHARE"
        row = connection.execute(
            "SELECT 1 FROM runner_bindings WHERE workspace_id=%s AND runner_id=%s" + lock_clause,
            (self.workspace_id, runner_id),
        ).fetchone()
        if row is None:
            raise ValueError("The review device runner binding does not match this runner.")

    def _append_review_device_audit(
        self, connection, *, scope: str, actor_id: str, actor_role: str,
        occurred_at: datetime,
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
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                self.workspace_id,
                event.event_id,
                occurred_at.astimezone(UTC),
                self._jsonb(event.changed_scopes),
                event.actor_id,
                event.actor_role,
            ),
        )

    def _review_device_record(self, row) -> dict[str, object]:
        result = dict(row)
        for field in ("created_at", "expires_at", "approved_at", "revoked_at"):
            if result.get(field) is not None:
                result[field] = self._iso(result[field])
        return result

    def create_review_device_bootstrap_token(
        self, *, runner_id: str, token: str, created_at: datetime, expires_at: datetime
    ) -> None:
        if (
            not isinstance(runner_id, str)
            or not re.fullmatch(r"[a-f0-9]{32}", runner_id)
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
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id, lock=True)
            active = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND status='approved' LIMIT 1""",
                (self.workspace_id, runner_id),
            ).fetchone()
            if active is not None:
                raise ValueError("A review device is already trusted for this runner.")
            connection.execute(
                "DELETE FROM review_device_bootstrap_tokens WHERE workspace_id=%s AND runner_id=%s",
                (self.workspace_id, runner_id),
            )
            connection.execute(
                """INSERT INTO review_device_bootstrap_tokens
                   (workspace_id,runner_id,token_hash,created_at,expires_at,consumed_at)
                   VALUES (%s,%s,%s,%s,%s,NULL)""",
                (
                    self.workspace_id, runner_id, token_hash,
                    created_at.astimezone(UTC), expires_at.astimezone(UTC),
                ),
            )

    def bootstrap_review_device(
        self, *, runner_id: str, token: str, member_id: str, device_id: str,
        request_id: str, ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]:
        if actor_role != "Owner":
            raise ValueError("Only the workspace Owner can bootstrap a review device.")
        fields = LocalStore._review_device_fields(
            runner_id=runner_id, member_id=member_id, device_id=device_id,
            request_id=request_id, ecdh_public_key=ecdh_public_key,
            signing_public_key=signing_public_key, created_at=created_at,
            expires_at=expires_at,
        )
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        current = created_at.astimezone(UTC)
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id, lock=True)
            bootstrap = connection.execute(
                """SELECT expires_at,consumed_at FROM review_device_bootstrap_tokens
                   WHERE workspace_id=%s AND runner_id=%s AND token_hash=%s FOR UPDATE""",
                (self.workspace_id, runner_id, token_hash),
            ).fetchone()
            if (
                bootstrap is None
                or bootstrap["consumed_at"] is not None
                or bootstrap["expires_at"] <= current
            ):
                raise ValueError("The review device bootstrap token is invalid or expired.")
            existing = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND status='approved' LIMIT 1 FOR UPDATE""",
                (self.workspace_id, runner_id),
            ).fetchone()
            if existing is not None:
                raise ValueError("A review device is already trusted for this runner.")
            connection.execute(
                """INSERT INTO review_devices
                   (workspace_id,runner_id,device_id,member_id,ecdh_public_key,signing_public_key,
                    status,request_id,expires_at,created_at,approved_by_device_id,approved_at,revoked_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'approved',%s,%s,%s,NULL,%s,NULL)""",
                (
                    self.workspace_id, fields[0], fields[2], fields[1], fields[4], fields[5],
                    fields[3], fields[7], fields[6], current,
                ),
            )
            connection.execute(
                """UPDATE review_device_bootstrap_tokens SET consumed_at=%s
                   WHERE workspace_id=%s AND runner_id=%s AND token_hash=%s AND consumed_at IS NULL""",
                (current, self.workspace_id, runner_id, token_hash),
            )
            self._append_review_device_audit(
                connection, scope="review.device.bootstrapped", actor_id=member_id,
                actor_role=actor_role, occurred_at=current,
            )
            row = connection.execute(
                """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s""",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
        return self._review_device_record(row)

    def enroll_review_device(
        self, *, runner_id: str, member_id: str, device_id: str, request_id: str,
        ecdh_public_key: str, signing_public_key: str,
        created_at: datetime, expires_at: datetime, actor_role: str,
    ) -> dict[str, object]:
        if actor_role not in {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}:
            raise ValueError("The review device actor role is invalid.")
        fields = LocalStore._review_device_fields(
            runner_id=runner_id, member_id=member_id, device_id=device_id,
            request_id=request_id, ecdh_public_key=ecdh_public_key,
            signing_public_key=signing_public_key, created_at=created_at,
            expires_at=expires_at,
        )
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id, lock=True)
            connection.execute(
                """INSERT INTO review_devices
                   (workspace_id,runner_id,device_id,member_id,ecdh_public_key,signing_public_key,
                    status,request_id,expires_at,created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s)""",
                (
                    self.workspace_id, fields[0], fields[2], fields[1], fields[4], fields[5],
                    fields[3], fields[7], fields[6],
                ),
            )
            self._append_review_device_audit(
                connection, scope="review.device.enrollment_requested", actor_id=member_id,
                actor_role=actor_role, occurred_at=created_at,
            )
            row = connection.execute(
                """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s""",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
        return self._review_device_record(row)

    def get_review_device(
        self, *, runner_id: str, device_id: str
    ) -> dict[str, object] | None:
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id, lock=True)
            row = connection.execute(
                """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s""",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
        return self._review_device_record(row) if row is not None else None

    def list_review_devices(
        self, *, runner_id: str, member_id: str | None = None
    ) -> list[dict[str, object]]:
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id, lock=True)
            if member_id is None:
                rows = connection.execute(
                    """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                       ORDER BY created_at,device_id""",
                    (self.workspace_id, runner_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                       AND member_id=%s ORDER BY created_at,device_id""",
                    (self.workspace_id, runner_id, member_id),
                ).fetchall()
        return [self._review_device_record(row) for row in rows]

    def approve_review_device(
        self, *, runner_id: str, device_id: str, request_id: str,
        approver_device_id: str, approver_member_id: str, approver_role: str, now: datetime,
    ) -> dict[str, object]:
        if approver_role not in {"Owner", "Admin"}:
            raise PermissionError("Only a workspace Owner or Admin can approve review devices.")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("The review device approval time must include a timezone.")
        current = now.astimezone(UTC)
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id)
            approver = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s AND member_id=%s AND status='approved' FOR SHARE""",
                (self.workspace_id, runner_id, approver_device_id, approver_member_id),
            ).fetchone()
            if approver is None:
                raise ValueError("The approving device is not trusted for the current Owner/Admin.")
            row = connection.execute(
                """UPDATE review_devices SET status='approved',approved_by_device_id=%s,approved_at=%s
                   WHERE workspace_id=%s AND runner_id=%s AND device_id=%s AND request_id=%s
                     AND status='pending' AND expires_at>%s RETURNING *""",
                (
                    approver_device_id, current, self.workspace_id, runner_id,
                    device_id, request_id, current,
                ),
            ).fetchone()
            if row is None:
                raise ValueError("The review device request is stale or no longer pending.")
            self._append_review_device_audit(
                connection, scope="review.device.approved", actor_id=approver_member_id,
                actor_role=approver_role, occurred_at=current,
            )
        return self._review_device_record(row)

    def revoke_review_device(
        self, *, runner_id: str, device_id: str, actor_member_id: str,
        actor_role: str, now: datetime,
    ) -> dict[str, object]:
        if actor_role not in {"Owner", "Admin", "Builder", "Operator", "Approver", "Viewer"}:
            raise ValueError("The review device actor role is invalid.")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("The review device revocation time must include a timezone.")
        current = now.astimezone(UTC)
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id)
            target = connection.execute(
                """SELECT member_id,status FROM review_devices WHERE workspace_id=%s
                   AND runner_id=%s AND device_id=%s FOR UPDATE""",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
            if target is None:
                raise ValueError("The review device was not found.")
            if actor_role not in {"Owner", "Admin"} and target["member_id"] != actor_member_id:
                raise PermissionError("The current role cannot revoke this review device.")
            if target["status"] != "revoked":
                connection.execute(
                    """UPDATE review_devices SET status='revoked',revoked_at=%s
                       WHERE workspace_id=%s AND runner_id=%s AND device_id=%s""",
                    (current, self.workspace_id, runner_id, device_id),
                )
                self._append_review_device_audit(
                    connection, scope="review.device.revoked", actor_id=actor_member_id,
                    actor_role=actor_role, occurred_at=current,
                )
            row = connection.execute(
                """SELECT * FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s""",
                (self.workspace_id, runner_id, device_id),
            ).fetchone()
        return self._review_device_record(row)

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
        expiry = expires_at.astimezone(UTC)
        with self._connect() as connection:
            self._require_review_runner(connection, runner_id)
            case_row = connection.execute(
                "SELECT payload->>'case_id' AS case_id FROM runs WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, run_id),
            ).fetchone()
            if case_row is None:
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            else:
                case_id = str(case_row["case_id"])
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                    (self.workspace_id, case_id),
                )
                _ensure_case_not_purged(connection, self.workspace_id, case_id, "%s")
                _ensure_run_not_purged(connection, self.workspace_id, run_id, "%s")
            run_row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s FOR UPDATE",
                (self.workspace_id, run_id),
            ).fetchone()
            run = WorkflowResult.model_validate(run_row["payload"]) if run_row else None
            if (
                run is None or run.status not in {"awaiting_human", "approved", "edited"}
                or run.approval_version != approval_version
                or run.source_snapshot_hash != source_snapshot_hash
            ):
                raise ValueError("The review approval or source snapshot changed.")
            trusted = connection.execute(
                """SELECT 1 FROM review_devices WHERE workspace_id=%s AND runner_id=%s
                   AND device_id=%s AND member_id=%s AND status='approved' AND expires_at>%s
                   FOR UPDATE""",
                (self.workspace_id, runner_id, device_id, member_id, current),
            ).fetchone()
            if trusted is None:
                raise PermissionError("The review device is not trusted for this member.")
            connection.execute(
                "DELETE FROM review_envelope_requests WHERE workspace_id=%s AND expires_at<=%s",
                (self.workspace_id, current),
            )
            prior_request = connection.execute(
                """SELECT 1 FROM review_envelope_requests
                   WHERE workspace_id=%s AND runner_id=%s AND device_id=%s AND request_id=%s""",
                (self.workspace_id, runner_id, device_id, request_id),
            ).fetchone()
            if prior_request is not None:
                return False
            rate = connection.execute(
                """SELECT COUNT(*) AS request_count, MIN(created_at) AS oldest_created_at
                   FROM review_envelope_requests
                   WHERE workspace_id=%s AND runner_id=%s AND device_id=%s AND created_at>=%s""",
                (self.workspace_id, runner_id, device_id, current - timedelta(minutes=1)),
            ).fetchone()
            if int(rate["request_count"]) >= MAX_REVIEW_ENVELOPE_REQUESTS_PER_MINUTE:
                raise ReviewEnvelopeRateLimitExceeded(
                    review_envelope_retry_after(rate["oldest_created_at"], current)
                )
            row = connection.execute(
                """INSERT INTO review_envelope_requests
                   (workspace_id,runner_id,device_id,run_id,request_id,created_at,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id""",
                (self.workspace_id, runner_id, device_id, run_id, request_id, current, expiry),
            ).fetchone()
        return row is not None

    def save_setup_validation(self, check_type: str, fingerprint: str, checked_at: datetime) -> None:
        if check_type not in {"jira", "confluence", "model", "servicenow"} or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("Setup validation proof is invalid.")
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO setup_validation_checks(workspace_id,check_type,fingerprint,checked_at)
                   VALUES (%s,%s,%s,%s) ON CONFLICT(workspace_id,check_type) DO UPDATE
                   SET fingerprint=EXCLUDED.fingerprint,checked_at=EXCLUDED.checked_at""",
                (self.workspace_id, check_type, fingerprint, checked_at.astimezone(UTC)),
            )

    def load_setup_validation(self, check_type: str) -> dict[str, object] | None:
        if check_type not in {"jira", "confluence", "model", "servicenow"}:
            raise ValueError("Setup validation type is invalid.")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT fingerprint,checked_at FROM setup_validation_checks WHERE workspace_id=%s AND check_type=%s",
                (self.workspace_id, check_type),
            ).fetchone()
        if row is None:
            return None
        return {"fingerprint": str(row["fingerprint"]), "checked_at": row["checked_at"]}

    def clear_setup_validation(self, check_type: str) -> None:
        if check_type not in {"jira", "confluence", "model", "servicenow"}:
            raise ValueError("Setup validation type is invalid.")
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM setup_validation_checks WHERE workspace_id=%s AND check_type=%s",
                (self.workspace_id, check_type),
            )

    def save_model_draft_validation(self, fingerprint: str, checked_at: datetime) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("Model validation proof is invalid.")
        if checked_at.tzinfo is None or checked_at.utcoffset() is None:
            raise ValueError("Model validation time must include a timezone.")
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO setup_model_validation_drafts(workspace_id,fingerprint,checked_at)
                   VALUES (%s,%s,%s) ON CONFLICT(workspace_id) DO UPDATE
                   SET fingerprint=EXCLUDED.fingerprint,checked_at=EXCLUDED.checked_at""",
                (self.workspace_id, fingerprint, checked_at.astimezone(UTC)),
            )

    def load_model_draft_validation(self) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT fingerprint,checked_at FROM setup_model_validation_drafts WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchone()
        if row is None:
            return None
        return {"fingerprint": str(row["fingerprint"]), "checked_at": row["checked_at"]}

    def clear_model_draft_validation(self) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM setup_model_validation_drafts WHERE workspace_id=%s",
                (self.workspace_id,),
            )

    def load_monitor_state(self) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=%s AND id='jira'",
                (self.workspace_id,),
            ).fetchone()
        if row is None:
            return {}
        value = row["payload"]
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return {}
        return value if isinstance(value, dict) else {}

    def save_monitor_state(self, state: dict[str, object]) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO monitor_state(workspace_id, id, payload) VALUES (%s, 'jira', %s)
                   ON CONFLICT(workspace_id, id) DO UPDATE SET payload=EXCLUDED.payload""",
                (self.workspace_id, self._jsonb(state)),
            )

    def save_monitor_status(self, status: dict[str, object]) -> None:
        """Atomically replace only the health projection in a shared checkpoint."""
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO monitor_state(workspace_id,id,payload)
                   VALUES (%s,'jira','{}'::jsonb)
                   ON CONFLICT(workspace_id,id) DO NOTHING""",
                (self.workspace_id,),
            )
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=%s AND id='jira' FOR UPDATE",
                (self.workspace_id,),
            ).fetchone()
            checkpoint = row["payload"] if row is not None else {}
            if isinstance(checkpoint, str):
                try:
                    checkpoint = json.loads(checkpoint)
                except (TypeError, ValueError):
                    checkpoint = {}
            if not isinstance(checkpoint, dict):
                checkpoint = {}
            checkpoint["monitor_status"] = status
            connection.execute(
                "UPDATE monitor_state SET payload=%s WHERE workspace_id=%s AND id='jira'",
                (self._jsonb(checkpoint), self.workspace_id),
            )

    def load_runner_status(self, status_id: str) -> dict[str, object]:
        if status_id not in {"heartbeat"}:
            raise ValueError("Unsupported runner status ID.")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM monitor_state WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, f"runner-{status_id}"),
            ).fetchone()
        if row is None:
            return {}
        value = row["payload"]
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return {}
        return value if isinstance(value, dict) else {}

    def save_runner_status(self, status_id: str, status: dict[str, object]) -> None:
        if status_id not in {"heartbeat"}:
            raise ValueError("Unsupported runner status ID.")
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO monitor_state(workspace_id,id,payload) VALUES (%s,%s,%s)
                   ON CONFLICT(workspace_id,id) DO UPDATE SET payload=EXCLUDED.payload""",
                (self.workspace_id, f"runner-{status_id}", self._jsonb(status)),
            )
