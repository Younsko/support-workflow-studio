"""Postgres persistence for the customer-runner workflow runtime.

The driver is optional and imported only when this backend is selected. This
store contains run/ticket data and therefore belongs in the customer runner's
database, not in a hosted control-plane database.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from .schemas import CaseRecord, WorkflowResult, _trusted_utc_timestamp
from .store import (
    _SAFE_CASE_ID,
    _SAFE_RUN_ID,
    DEFAULT_WORKSPACE_DAILY_MODEL_CALL_LIMIT,
    LOCAL_WORKSPACE_ID,
    LocalStore,
    RetentionPolicyVersionConflict,
    RunAuditEvent,
    RunEventInput,
    WorkspaceModelCallQuotaExceeded,
    _retention_preview_from_metadata,
    _retention_terminal_at,
    _serialize_private_checkpoint,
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
            for statement in statements:
                connection.execute(statement)
            connection.execute(
                "ALTER TABLE run_event_outbox ADD COLUMN IF NOT EXISTS authorization_paused BOOLEAN NOT NULL DEFAULT FALSE"
            )
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS actor_id TEXT")
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS actor_role TEXT")
            connection.execute("ALTER TABLE run_events ADD COLUMN IF NOT EXISTS model_calls_delta INTEGER")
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
                    occurred_at TIMESTAMPTZ NOT NULL,
                    actor_id TEXT,
                    PRIMARY KEY(workspace_id,version)
                )"""
            )
            connection.execute(
                "INSERT INTO support_schema_migrations(version) VALUES (7) ON CONFLICT DO NOTHING"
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
            "FOREIGN KEY (workspace_id, run_id) REFERENCES runs(workspace_id, id) ON DELETE CASCADE"
        )
        connection.execute(
            "ALTER TABLE run_event_outbox ADD CONSTRAINT run_event_outbox_workspace_event_fkey "
            "FOREIGN KEY (workspace_id, event_id) REFERENCES run_events(workspace_id, event_id) ON DELETE CASCADE"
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
                    "workflow_execution_steps", "private_run_checkpoints", "run_events",
                    "run_event_outbox", "monitor_state", "ticket_reply_claims",
                    "auto_triage_claims", "monitor_cycle_claims", "setup_validation_checks", "setup_model_validation_drafts", "workspace_model_usage",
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

    def load_run(self, run_id: str) -> WorkflowResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM runs WHERE workspace_id=%s AND id=%s",
                (self.workspace_id, run_id),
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

    @staticmethod
    def _retention_policy_view(row: dict[str, Any] | None) -> dict[str, object]:
        return {
            "enabled": False,
            "retention_days": int(row["retention_days"]) if row is not None and row["retention_days"] is not None else None,
            "version": int(row["version"]) if row is not None else 0,
            "updated_at": row["updated_at"].astimezone(UTC).isoformat() if row is not None and row["updated_at"] is not None else None,
            "updated_by": str(row["updated_by"]) if row is not None and row["updated_by"] else None,
            "enforcement": "preview_only",
        }

    def load_content_retention_policy(self) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT retention_days,version,updated_at,updated_by FROM content_retention_policies WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchone()
        return self._retention_policy_view(row)

    def save_content_retention_policy(
        self, *, retention_days: int | None, expected_version: int,
        updated_at: datetime, updated_by: str | None,
    ) -> dict[str, object]:
        if retention_days is not None and (
            isinstance(retention_days, bool) or not 1 <= retention_days <= 3650
        ):
            raise ValueError("Content retention must be from 1 to 3650 days or unset.")
        if isinstance(expected_version, bool) or expected_version < 0:
            raise ValueError("Retention policy version is invalid.")
        if updated_at.tzinfo is None or updated_at.utcoffset() is None:
            raise ValueError("Retention policy time must include a timezone.")
        if updated_by is not None and not re.fullmatch(r"[a-f0-9]{64}", updated_by):
            raise ValueError("Retention policy actor must be a pseudonymous identifier.")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO content_retention_policies(workspace_id,retention_days,version,updated_at,updated_by) "
                "VALUES (%s,NULL,0,%s,NULL) ON CONFLICT(workspace_id) DO NOTHING",
                (self.workspace_id, updated_at.astimezone(UTC)),
            )
            row = connection.execute(
                "SELECT version FROM content_retention_policies WHERE workspace_id=%s FOR UPDATE",
                (self.workspace_id,),
            ).fetchone()
            current_version = int(row["version"]) if row is not None else 0
            if current_version != expected_version:
                raise RetentionPolicyVersionConflict("Retention policy changed; reload before saving.")
            connection.execute(
                "UPDATE content_retention_policies SET retention_days=%s,version=%s,updated_at=%s,updated_by=%s WHERE workspace_id=%s",
                (retention_days, current_version + 1, updated_at.astimezone(UTC), updated_by, self.workspace_id),
            )
            connection.execute(
                "INSERT INTO content_retention_policy_events(workspace_id,version,retention_days,occurred_at,actor_id) VALUES (%s,%s,%s,%s,%s)",
                (self.workspace_id, current_version + 1, retention_days, updated_at.astimezone(UTC), updated_by),
            )
            saved = connection.execute(
                "SELECT retention_days,version,updated_at,updated_by FROM content_retention_policies WHERE workspace_id=%s",
                (self.workspace_id,),
            ).fetchone()
        return self._retention_policy_view(saved)

    def load_content_retention_policy_events(self, limit: int = 50) -> list[dict[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Retention audit limit must be from 1 to 100.")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT version,retention_days,occurred_at,actor_id FROM content_retention_policy_events WHERE workspace_id=%s ORDER BY version DESC LIMIT %s",
                (self.workspace_id, limit),
            ).fetchall()
        return [
            {
                "version": int(row["version"]),
                "retention_days": int(row["retention_days"]) if row["retention_days"] is not None else None,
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

    def preview_content_retention(
        self, retention_days: int, now: datetime
    ) -> dict[str, object]:
        """Count safe content-purge candidates without returning ticket/run content."""
        if not 1 <= retention_days <= 3650:
            raise ValueError("Content retention must be from 1 to 3650 days.")
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cases = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, closed_at FROM cases WHERE workspace_id=%s",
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
            protected_run_ids: set[str] = set()
            for query in (
                "SELECT run_id FROM published_run_claims WHERE workspace_id=%s AND state<>'completed'",
                "SELECT run_id FROM model_review_claims WHERE workspace_id=%s",
                "SELECT run_id FROM private_run_checkpoints WHERE workspace_id=%s",
                "SELECT run_id FROM ticket_reply_claims WHERE workspace_id=%s AND state='attempting'",
            ):
                protected_run_ids.update(
                    str(row["run_id"])
                    for row in connection.execute(query, (self.workspace_id,)).fetchall()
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
        return _retention_preview_from_metadata(
            cases=cases,
            runs=runs,
            protected_run_ids=protected_run_ids,
            active_case_ids=active_case_ids,
            audited_case_ids=audited_case_ids,
            retention_days=retention_days,
            now=now,
        )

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
        current = (
            WorkflowResult.model_validate(stored["payload"])
            if stored is not None
            else run.model_copy(deep=True)
        )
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
        row = connection.execute(
            """INSERT INTO run_events(
                workspace_id, event_id, run_id, case_id, event_type, occurred_at,
                from_status, to_status, decision_version, score, outcome,
                model_calls_delta, actor_id, actor_role
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING sequence""",
            (
                workspace_id,
                event_id,
                run_id,
                case_id,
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
