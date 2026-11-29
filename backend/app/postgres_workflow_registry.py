"""Postgres-backed, immutable workflow-definition registry for the runner.

This registry shares the customer-runner database selected by
``SUPPORT_WORKFLOW_DATABASE_URL``. Every registry instance reads and writes only
its active workspace scope; the runner remains a constrained execution bridge,
not a hosted control plane.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .store import LOCAL_WORKSPACE_ID
from .workflow_definitions import (
    PublishedWorkflow,
    WorkflowDefinition,
    publish_workflow,
)

_SCHEMA_LOCK_KEY = 0x53575357464C4F57


class PostgresWorkflowRegistry:
    """Workspace-scoped workflow registry using the runner's Postgres database."""

    def __init__(self, dsn: str, *, legacy_sqlite_path: Path | None = None) -> None:
        if not dsn or not dsn.strip():
            raise ValueError("A Postgres connection URL is required.")
        self.dsn = dsn.strip()
        self.workspace_id = LOCAL_WORKSPACE_ID
        self._initialize_schema()
        if legacy_sqlite_path is not None:
            self._import_legacy_sqlite(legacy_sqlite_path)

    def _connect(self):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "Postgres workflow definitions require the optional 'postgres' extra."
            ) from exc
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def _initialize_schema(self) -> None:
        statements = (
            """CREATE TABLE IF NOT EXISTS workflow_registry_schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_drafts (
                workspace_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK(version > 0),
                revision INTEGER NOT NULL CHECK(revision > 0),
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (workspace_id, workflow_id)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_versions (
                workspace_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK(version > 0),
                content_hash TEXT NOT NULL,
                published_at TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (workspace_id, workflow_id, version)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_audit_events (
                workspace_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                version INTEGER NOT NULL CHECK(version > 0),
                revision INTEGER,
                occurred_at TEXT NOT NULL,
                content_hash TEXT,
                PRIMARY KEY (workspace_id, event_id)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_registry_identity (
                workspace_id TEXT NOT NULL,
                runner_id TEXT NOT NULL,
                PRIMARY KEY (workspace_id, runner_id)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_registry_imports (
                workspace_id TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_hash TEXT NOT NULL,
                imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (workspace_id, source_path)
            )""",
            """CREATE TABLE IF NOT EXISTS workflow_registry_scope_adoptions (
                source_workspace_id TEXT PRIMARY KEY,
                target_workspace_id TEXT NOT NULL,
                adopted_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""",
        )
        with self._connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            for statement in statements:
                connection.execute(statement)
            identity_columns = self._table_columns(connection, "workflow_registry_identity")
            legacy_identity = None
            if "singleton" in identity_columns:
                legacy_identity = connection.execute(
                    "SELECT workspace_id, runner_id FROM workflow_registry_identity WHERE singleton=1"
                ).fetchone()
            legacy_workspace = (
                str(legacy_identity["workspace_id"])
                if legacy_identity is not None
                else LOCAL_WORKSPACE_ID
            )
            self._ensure_workspace_column(connection, "workflow_drafts", legacy_workspace)
            self._ensure_workspace_column(connection, "workflow_versions", legacy_workspace)
            self._ensure_workspace_column(connection, "workflow_audit_events", legacy_workspace)
            self._ensure_workspace_column(connection, "workflow_registry_imports", legacy_workspace)
            self._ensure_primary_key(
                connection, "workflow_drafts", ("workspace_id", "workflow_id")
            )
            self._ensure_primary_key(
                connection, "workflow_versions", ("workspace_id", "workflow_id", "version")
            )
            self._ensure_primary_key(
                connection, "workflow_audit_events", ("workspace_id", "event_id")
            )
            self._ensure_primary_key(
                connection,
                "workflow_registry_imports",
                ("workspace_id", "source_path"),
            )
            self._ensure_primary_key(
                connection,
                "workflow_registry_identity",
                ("workspace_id", "runner_id"),
            )
            if "singleton" in identity_columns:
                connection.execute(
                    "ALTER TABLE workflow_registry_identity DROP COLUMN singleton"
                )
            connection.execute(
                "DROP INDEX IF EXISTS workflow_versions_latest"
            )
            connection.execute(
                "DROP INDEX IF EXISTS workflow_audit_by_id"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS workflow_versions_latest_by_workspace "
                "ON workflow_versions(workspace_id, workflow_id, version DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS workflow_audit_by_workspace "
                "ON workflow_audit_events(workspace_id, workflow_id, occurred_at, event_id)"
            )
            connection.execute(
                "INSERT INTO workflow_registry_schema_migrations(version) VALUES (1) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                "INSERT INTO workflow_registry_schema_migrations(version) VALUES (2) ON CONFLICT DO NOTHING"
            )
            connection.execute(
                "INSERT INTO workflow_registry_schema_migrations(version) VALUES (3) ON CONFLICT DO NOTHING"
            )
            if legacy_identity is not None:
                connection.execute(
                    """INSERT INTO workflow_registry_scope_adoptions(
                           source_workspace_id, target_workspace_id
                       ) VALUES (%s, %s) ON CONFLICT(source_workspace_id) DO NOTHING""",
                    (LOCAL_WORKSPACE_ID, legacy_workspace),
                )
            else:
                existing_binding = connection.execute(
                    "SELECT workspace_id FROM workflow_registry_identity "
                    "WHERE workspace_id<>%s ORDER BY workspace_id LIMIT 1",
                    (LOCAL_WORKSPACE_ID,),
                ).fetchone()
                if existing_binding is not None:
                    connection.execute(
                        """INSERT INTO workflow_registry_scope_adoptions(
                               source_workspace_id, target_workspace_id
                           ) VALUES (%s, %s) ON CONFLICT(source_workspace_id) DO NOTHING""",
                        (LOCAL_WORKSPACE_ID, str(existing_binding["workspace_id"])),
                    )

    @staticmethod
    def _table_columns(connection, table: str) -> set[str]:
        rows = connection.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=%s",
            (table,),
        ).fetchall()
        return {str(row["column_name"]) for row in rows}

    @classmethod
    def _ensure_workspace_column(
        cls, connection, table: str, legacy_workspace: str
    ) -> None:
        if "workspace_id" in cls._table_columns(connection, table):
            return
        connection.execute(f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT")
        connection.execute(
            f"UPDATE {table} SET workspace_id=%s WHERE workspace_id IS NULL",
            (legacy_workspace,),
        )
        connection.execute(f"ALTER TABLE {table} ALTER COLUMN workspace_id SET NOT NULL")

    @staticmethod
    def _ensure_primary_key(connection, table: str, expected_columns: tuple[str, ...]) -> None:
        current = connection.execute(
            """SELECT array_agg(a.attname ORDER BY key_columns.ordinality) AS columns
               FROM pg_constraint constraint_row
               CROSS JOIN LATERAL unnest(constraint_row.conkey)
                   WITH ORDINALITY AS key_columns(attnum, ordinality)
               JOIN pg_attribute a
                 ON a.attrelid=constraint_row.conrelid AND a.attnum=key_columns.attnum
               WHERE constraint_row.conrelid=%s::regclass AND constraint_row.contype='p'""",
            (table,),
        ).fetchone()
        existing_columns = tuple(current["columns"] or ())
        if existing_columns == expected_columns:
            return
        connection.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_pkey")
        columns_sql = ", ".join(expected_columns)
        connection.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_pkey PRIMARY KEY ({columns_sql})"
        )

    @staticmethod
    def _lock_workflow(connection, workspace_id: str, workflow_id: str) -> None:
        lock_material = f"workflow-registry:{workspace_id}:{workflow_id}"
        lock_key = int.from_bytes(
            hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
            "big",
            signed=True,
        )
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

    def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{32}", workspace_id) or not re.fullmatch(
            r"[a-f0-9]{32}", runner_id
        ):
            raise ValueError("Workspace and runner IDs must be control-plane resource IDs.")
        if workspace_id == LOCAL_WORKSPACE_ID:
            raise ValueError("The reserved local workspace scope cannot be bound to a runner.")
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY + 1,)
            )
            adoption = connection.execute(
                "SELECT target_workspace_id FROM workflow_registry_scope_adoptions "
                "WHERE source_workspace_id=%s",
                (LOCAL_WORKSPACE_ID,),
            ).fetchone()
            existing_binding = connection.execute(
                "SELECT workspace_id FROM workflow_registry_identity "
                "WHERE workspace_id<>%s ORDER BY workspace_id LIMIT 1",
                (LOCAL_WORKSPACE_ID,),
            ).fetchone()
            adopt_local = adoption is None and existing_binding is None
            conflicts = (
                connection.execute(
                    """SELECT 1 FROM workflow_drafts local
                       JOIN workflow_drafts target ON target.workflow_id=local.workflow_id
                       WHERE local.workspace_id=%s AND target.workspace_id=%s LIMIT 1""",
                    (LOCAL_WORKSPACE_ID, workspace_id),
                ).fetchone(),
                connection.execute(
                    """SELECT 1 FROM workflow_versions local
                       JOIN workflow_versions target
                         ON target.workflow_id=local.workflow_id AND target.version=local.version
                       WHERE local.workspace_id=%s AND target.workspace_id=%s LIMIT 1""",
                    (LOCAL_WORKSPACE_ID, workspace_id),
                ).fetchone(),
                connection.execute(
                    """SELECT 1 FROM workflow_audit_events local
                       JOIN workflow_audit_events target ON target.event_id=local.event_id
                       WHERE local.workspace_id=%s AND target.workspace_id=%s LIMIT 1""",
                    (LOCAL_WORKSPACE_ID, workspace_id),
                ).fetchone(),
                connection.execute(
                    """SELECT 1 FROM workflow_registry_imports local
                       JOIN workflow_registry_imports target ON target.source_path=local.source_path
                       WHERE local.workspace_id=%s AND target.workspace_id=%s LIMIT 1""",
                    (LOCAL_WORKSPACE_ID, workspace_id),
                ).fetchone(),
            )
            if adopt_local and any(conflicts):
                raise RuntimeError(
                    "Local workflow data conflicts with the target workspace; export or resolve it before binding."
                )
            connection.execute(
                "INSERT INTO workflow_registry_identity(workspace_id, runner_id) "
                "VALUES (%s, %s) ON CONFLICT(workspace_id, runner_id) DO NOTHING",
                (workspace_id, runner_id),
            )
            if adopt_local:
                for table in (
                    "workflow_drafts",
                    "workflow_versions",
                    "workflow_audit_events",
                    "workflow_registry_imports",
                ):
                    connection.execute(
                        f"UPDATE {table} SET workspace_id=%s WHERE workspace_id=%s",
                        (workspace_id, LOCAL_WORKSPACE_ID),
                    )
            connection.execute(
                """INSERT INTO workflow_registry_scope_adoptions(
                       source_workspace_id, target_workspace_id
                   ) VALUES (%s, %s) ON CONFLICT(source_workspace_id) DO NOTHING""",
                (
                    LOCAL_WORKSPACE_ID,
                    workspace_id
                    if adopt_local
                    else str(existing_binding["workspace_id"])
                    if existing_binding is not None
                    else workspace_id,
                ),
            )
        self.workspace_id = workspace_id

    def _import_legacy_sqlite(self, path: Path) -> None:
        """Copy each SQLite workspace scope once, preserving the source database."""
        source = path.expanduser().resolve(strict=False)
        if not source.is_file():
            return
        source_uri = source.as_uri() + "?mode=ro"
        registry_tables = (
            "workflow_drafts",
            "workflow_versions",
            "workflow_audit_events",
            "workflow_runner_identity",
        )
        with closing(sqlite3.connect(source_uri, uri=True, timeout=10)) as sqlite_db:
            sqlite_db.row_factory = sqlite3.Row
            sqlite_db.execute("BEGIN")
            existing = {
                row["name"]
                for row in sqlite_db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not existing.intersection(registry_tables):
                return
            raw_snapshot = {
                table: (
                    [dict(row) for row in sqlite_db.execute(f"SELECT * FROM {table}")]
                    if table in existing
                    else []
                )
                for table in registry_tables
            }
        legacy_identity = next(
            (
                row
                for row in raw_snapshot["workflow_runner_identity"]
                if "singleton" in row and row["singleton"] == 1
            ),
            None,
        )
        legacy_workspace = (
            str(legacy_identity["workspace_id"])
            if legacy_identity is not None
            else LOCAL_WORKSPACE_ID
        )
        for table in ("workflow_drafts", "workflow_versions", "workflow_audit_events"):
            for row in raw_snapshot[table]:
                row.setdefault("workspace_id", legacy_workspace)
        normalized_identities = []
        for row in raw_snapshot["workflow_runner_identity"]:
            normalized_identities.append({
                "workspace_id": str(row.get("workspace_id") or legacy_workspace),
                "runner_id": str(row["runner_id"]),
            })
        raw_snapshot["workflow_runner_identity"] = normalized_identities
        scope_ids = sorted({
            str(row["workspace_id"])
            for table in ("workflow_drafts", "workflow_versions", "workflow_audit_events", "workflow_runner_identity")
            for row in raw_snapshot[table]
        })
        if not scope_ids:
            return
        with self._connect() as connection:
            for workspace_id in scope_ids:
                snapshot = {
                    table: [
                        row for row in raw_snapshot[table]
                        if str(row["workspace_id"]) == workspace_id
                    ]
                    for table in registry_tables
                }
                for table_rows in snapshot.values():
                    table_rows.sort(
                        key=lambda row: tuple(str(row.get(key, "")) for key in sorted(row))
                    )
                serialized = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
                source_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
                lock_material = f"workflow-registry-sqlite-import:{workspace_id}:{source}"
                lock_key = int.from_bytes(
                    hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
                    "big",
                    signed=True,
                )
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                prior = connection.execute(
                    "SELECT source_hash FROM workflow_registry_imports "
                    "WHERE workspace_id=%s AND source_path=%s",
                    (workspace_id, str(source)),
                ).fetchone()
                if prior is not None:
                    if prior["source_hash"] != source_hash:
                        raise RuntimeError(
                            "The legacy SQLite workflow registry changed after its Postgres import; stop the old runner and resolve the two copies before starting."
                        )
                    continue
                occupied = connection.execute(
                    """SELECT
                        EXISTS(SELECT 1 FROM workflow_drafts WHERE workspace_id=%s) OR
                        EXISTS(SELECT 1 FROM workflow_versions WHERE workspace_id=%s) OR
                        EXISTS(SELECT 1 FROM workflow_audit_events WHERE workspace_id=%s) OR
                        EXISTS(SELECT 1 FROM workflow_registry_identity WHERE workspace_id=%s)
                        AS occupied""",
                    (workspace_id, workspace_id, workspace_id, workspace_id),
                ).fetchone()["occupied"]
                if occupied:
                    raise RuntimeError(
                        "Postgres already contains workflow registry data for an imported workspace; refusing to merge an unreviewed SQLite registry."
                    )
                for row in snapshot["workflow_drafts"]:
                    connection.execute(
                        "INSERT INTO workflow_drafts(workspace_id, workflow_id, version, revision, payload, updated_at) VALUES (%s, %s, %s, %s, %s, %s)",
                        (
                            workspace_id,
                            row["workflow_id"],
                            row["version"],
                            row["revision"],
                            row["payload"],
                            row["updated_at"],
                        ),
                    )
                for row in snapshot["workflow_versions"]:
                    connection.execute(
                        "INSERT INTO workflow_versions(workspace_id, workflow_id, version, content_hash, published_at, payload) VALUES (%s, %s, %s, %s, %s, %s)",
                        (
                            workspace_id,
                            row["workflow_id"],
                            row["version"],
                            row["content_hash"],
                            row["published_at"],
                            row["payload"],
                        ),
                    )
                for row in snapshot["workflow_audit_events"]:
                    connection.execute(
                        "INSERT INTO workflow_audit_events(workspace_id, event_id, workflow_id, event_type, version, revision, occurred_at, content_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            workspace_id,
                            row["event_id"],
                            row["workflow_id"],
                            row["event_type"],
                            row["version"],
                            row["revision"],
                            row["occurred_at"],
                            row["content_hash"],
                        ),
                    )
                for row in snapshot["workflow_runner_identity"]:
                    connection.execute(
                        "INSERT INTO workflow_registry_identity(workspace_id, runner_id) VALUES (%s, %s)",
                        (workspace_id, row["runner_id"]),
                    )
                connection.execute(
                    "INSERT INTO workflow_registry_imports(workspace_id, source_path, source_hash) VALUES (%s, %s, %s)",
                    (workspace_id, str(source), source_hash),
                )

    def list_workflows(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT ids.workflow_id,
                          COALESCE(d.payload, v.payload) AS payload,
                          d.version AS draft_version,
                          d.revision AS draft_revision,
                          d.updated_at AS draft_updated_at,
                          v.version AS published_version,
                          v.published_at AS published_at
                   FROM (
                       SELECT workflow_id FROM workflow_drafts WHERE workspace_id=%s
                       UNION
                       SELECT workflow_id FROM workflow_versions WHERE workspace_id=%s
                   ) AS ids
                   LEFT JOIN workflow_drafts d ON d.workspace_id=%s AND d.workflow_id = ids.workflow_id
                   LEFT JOIN workflow_versions v ON v.workspace_id=%s AND v.workflow_id = ids.workflow_id
                     AND v.version = (
                       SELECT MAX(v2.version) FROM workflow_versions v2
                       WHERE v2.workspace_id=%s AND v2.workflow_id = ids.workflow_id
                     )
                   ORDER BY ids.workflow_id""",
                (
                    self.workspace_id,
                    self.workspace_id,
                    self.workspace_id,
                    self.workspace_id,
                    self.workspace_id,
                ),
            ).fetchall()
        return [
            {
                "id": row["workflow_id"],
                "name": WorkflowDefinition.model_validate_json(row["payload"]).name,
                "draft_version": row["draft_version"],
                "draft_revision": row["draft_revision"],
                "draft_updated_at": row["draft_updated_at"],
                "published_version": row["published_version"],
                "published_at": row["published_at"],
            }
            for row in rows
        ]

    def get_bundle(self, workflow_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            draft = connection.execute(
                "SELECT version, revision, payload, updated_at FROM workflow_drafts WHERE workspace_id=%s AND workflow_id=%s",
                (self.workspace_id, workflow_id),
            ).fetchone()
            versions = connection.execute(
                "SELECT version, content_hash, published_at, payload FROM workflow_versions WHERE workspace_id=%s AND workflow_id=%s ORDER BY version DESC",
                (self.workspace_id, workflow_id),
            ).fetchall()
        if draft is None and not versions:
            return None
        return {
            "id": workflow_id,
            "draft": (
                {
                    "definition": WorkflowDefinition.model_validate_json(draft["payload"]),
                    "revision": draft["revision"],
                    "updated_at": draft["updated_at"],
                }
                if draft is not None
                else None
            ),
            "published": [
                {
                    "definition": WorkflowDefinition.model_validate_json(row["payload"]),
                    "content_hash": row["content_hash"],
                    "published_at": row["published_at"],
                }
                for row in versions
            ],
        }

    def get_published(self, workflow_id: str, version: int) -> PublishedWorkflow | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT content_hash, published_at, payload FROM workflow_versions WHERE workspace_id=%s AND workflow_id=%s AND version=%s",
                (self.workspace_id, workflow_id, version),
            ).fetchone()
        if row is None:
            return None
        digest = hashlib.sha256(row["payload"].encode("utf-8")).hexdigest()
        if digest != row["content_hash"]:
            raise ValueError("Published workflow snapshot failed its integrity check.")
        definition = WorkflowDefinition.model_validate_json(row["payload"])
        if (
            definition.id != workflow_id
            or definition.version != version
            or definition.status != "published"
        ):
            raise ValueError("Published workflow identity does not match its registry key.")
        return PublishedWorkflow(
            workflow_id=workflow_id,
            version=version,
            content_hash=digest,
            published_at=row["published_at"],
            _payload=row["payload"],
        )

    def list_audit_events(self, workflow_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT event_id, event_type, version, revision, occurred_at, content_hash
                   FROM workflow_audit_events WHERE workspace_id=%s AND workflow_id=%s
                   ORDER BY occurred_at, event_id""",
                (self.workspace_id, workflow_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def _append_audit(
        self,
        connection,
        *,
        workflow_id: str,
        event_type: str,
        version: int,
        revision: int | None,
        content_hash: str | None = None,
    ) -> None:
        connection.execute(
            """INSERT INTO workflow_audit_events(
                workspace_id, event_id, workflow_id, event_type, version, revision, occurred_at, content_hash
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                self.workspace_id,
                uuid4().hex,
                workflow_id,
                event_type,
                version,
                revision,
                datetime.now(UTC).isoformat(),
                content_hash,
            ),
        )

    def save_draft(
        self, definition: WorkflowDefinition, *, expected_revision: int | None
    ) -> int:
        if definition.status != "draft":
            raise ValueError("Only draft workflow definitions can be saved.")
        payload = definition.model_dump_json(exclude_none=False)
        timestamp = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            self._lock_workflow(connection, self.workspace_id, definition.id)
            latest = connection.execute(
                "SELECT MAX(version) AS version FROM workflow_versions WHERE workspace_id=%s AND workflow_id=%s",
                (self.workspace_id, definition.id),
            ).fetchone()["version"]
            required_version = (latest or 0) + 1
            if definition.version != required_version:
                raise ValueError(
                    f"Draft version must be the next version ({required_version})."
                )
            current = connection.execute(
                "SELECT revision FROM workflow_drafts WHERE workspace_id=%s AND workflow_id=%s",
                (self.workspace_id, definition.id),
            ).fetchone()
            if current is None:
                if expected_revision is not None:
                    raise ValueError("This draft no longer exists; reload the workflow.")
                revision = 1
                connection.execute(
                    "INSERT INTO workflow_drafts(workspace_id, workflow_id, version, revision, payload, updated_at) VALUES (%s, %s, %s, %s, %s, %s)",
                    (self.workspace_id, definition.id, definition.version, revision, payload, timestamp),
                )
                event_type = "draft.created"
            else:
                if expected_revision != current["revision"]:
                    raise ValueError("Draft revision changed; reload before saving.")
                revision = current["revision"] + 1
                connection.execute(
                    "UPDATE workflow_drafts SET version=%s, revision=%s, payload=%s, updated_at=%s WHERE workspace_id=%s AND workflow_id=%s",
                    (definition.version, revision, payload, timestamp, self.workspace_id, definition.id),
                )
                event_type = "draft.saved"
            self._append_audit(
                connection,
                workflow_id=definition.id,
                event_type=event_type,
                version=definition.version,
                revision=revision,
            )
        return revision

    def publish_draft(
        self, definition: WorkflowDefinition, *, expected_revision: int
    ) -> PublishedWorkflow:
        frozen = publish_workflow(definition)
        with self._connect() as connection:
            self._lock_workflow(connection, self.workspace_id, definition.id)
            current = connection.execute(
                "SELECT revision, payload FROM workflow_drafts WHERE workspace_id=%s AND workflow_id=%s",
                (self.workspace_id, definition.id),
            ).fetchone()
            if current is None or current["revision"] != expected_revision:
                raise ValueError("Draft revision changed; reload before publishing.")
            if current["payload"] != definition.model_dump_json(exclude_none=False):
                raise ValueError("Published content must match the saved draft exactly.")
            connection.execute(
                "INSERT INTO workflow_versions(workspace_id, workflow_id, version, content_hash, published_at, payload) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    self.workspace_id,
                    frozen.workflow_id,
                    frozen.version,
                    frozen.content_hash,
                    frozen.published_at,
                    frozen.definition().model_dump_json(exclude_none=False),
                ),
            )
            self._append_audit(
                connection,
                workflow_id=definition.id,
                event_type="version.published",
                version=frozen.version,
                revision=expected_revision,
                content_hash=frozen.content_hash,
            )
            connection.execute(
                "DELETE FROM workflow_drafts WHERE workspace_id=%s AND workflow_id=%s AND revision=%s",
                (self.workspace_id, definition.id, expected_revision),
            )
        return frozen

    def fork_latest(self, workflow_id: str) -> tuple[WorkflowDefinition, int, bool]:
        with self._connect() as connection:
            self._lock_workflow(connection, self.workspace_id, workflow_id)
            existing = connection.execute(
                "SELECT revision, payload FROM workflow_drafts WHERE workspace_id=%s AND workflow_id=%s",
                (self.workspace_id, workflow_id),
            ).fetchone()
            if existing is not None:
                return (
                    WorkflowDefinition.model_validate_json(existing["payload"]),
                    existing["revision"],
                    False,
                )
            latest = connection.execute(
                "SELECT payload FROM workflow_versions WHERE workspace_id=%s AND workflow_id=%s ORDER BY version DESC LIMIT 1",
                (self.workspace_id, workflow_id),
            ).fetchone()
            if latest is None:
                raise KeyError(workflow_id)
            published = WorkflowDefinition.model_validate_json(latest["payload"])
            draft = published.model_copy(
                update={"version": published.version + 1, "status": "draft"}
            )
            revision = 1
            connection.execute(
                "INSERT INTO workflow_drafts(workspace_id, workflow_id, version, revision, payload, updated_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    self.workspace_id,
                    workflow_id,
                    draft.version,
                    revision,
                    draft.model_dump_json(exclude_none=False),
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._append_audit(
                connection,
                workflow_id=workflow_id,
                event_type="draft.forked",
                version=draft.version,
                revision=revision,
            )
        return draft, revision, True
