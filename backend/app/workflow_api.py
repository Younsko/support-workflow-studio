"""API and durable registry for editable workflow definitions.

Workflow definitions use local SQLite by default or the opt-in customer-runner
Postgres registry. Registry records are scoped to the active workspace, but the
API remains a constrained starter execution bridge rather than a hosted control
plane or complete multi-tenant SaaS boundary.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from .execution_plan import validate_execution_topology
from .secret_sources import SecretSourceError, read_secret_from_env
from .store import LOCAL_WORKSPACE_ID, configured_store_path
from .workflow_definitions import (
    PublishedWorkflow,
    WorkflowDefinition,
    publish_workflow,
    validate_workflow,
)


class DraftWrite(BaseModel):
    definition: WorkflowDefinition
    expected_revision: int | None = Field(default=None, ge=1)


class WorkflowRegistry:
    """Workspace-scoped SQLite registry with immutable published snapshots."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.workspace_id = LOCAL_WORKSPACE_ID
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._migrate_workspace_scope(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }

    @classmethod
    def _migrate_workspace_scope(cls, connection: sqlite3.Connection) -> None:
        """Scope old workflow rows and preserve any existing runner binding."""
        identity_columns = cls._table_columns(connection, "workflow_runner_identity")
        legacy_identity = None
        if identity_columns and "singleton" in identity_columns:
            legacy_identity = connection.execute(
                "SELECT workspace_id, runner_id FROM workflow_runner_identity WHERE singleton=1"
            ).fetchone()
        legacy_workspace = (
            str(legacy_identity["workspace_id"])
            if legacy_identity is not None
            else LOCAL_WORKSPACE_ID
        )

        schemas = {
            "workflow_drafts": """CREATE TABLE {name} (
                workspace_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (workspace_id, workflow_id)
            )""",
            "workflow_versions": """CREATE TABLE {name} (
                workspace_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                published_at TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (workspace_id, workflow_id, version)
            )""",
            "workflow_audit_events": """CREATE TABLE {name} (
                workspace_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                version INTEGER NOT NULL,
                revision INTEGER,
                occurred_at TEXT NOT NULL,
                content_hash TEXT,
                PRIMARY KEY (workspace_id, event_id)
            )""",
        }
        legacy_columns = {
            "workflow_drafts": ("workflow_id", "version", "revision", "payload", "updated_at"),
            "workflow_versions": ("workflow_id", "version", "content_hash", "published_at", "payload"),
            "workflow_audit_events": ("event_id", "workflow_id", "event_type", "version", "revision", "occurred_at", "content_hash"),
        }
        for table, schema in schemas.items():
            columns = cls._table_columns(connection, table)
            if not columns:
                connection.execute(schema.format(name=table))
                continue
            if "workspace_id" in columns:
                continue
            temporary = f"{table}_workspace_migration"
            connection.execute(f"DROP TABLE IF EXISTS {temporary}")
            connection.execute(schema.format(name=temporary))
            select_columns = ", ".join(legacy_columns[table])
            connection.execute(
                f"INSERT INTO {temporary}(workspace_id, {select_columns}) "
                f"SELECT ?, {select_columns} FROM {table}",
                (legacy_workspace,),
            )
            connection.execute(f"DROP TABLE {table}")
            connection.execute(f"ALTER TABLE {temporary} RENAME TO {table}")

        if identity_columns and "singleton" in identity_columns:
            connection.execute("DROP TABLE workflow_runner_identity")
            connection.execute(
                """CREATE TABLE workflow_runner_identity (
                    workspace_id TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    PRIMARY KEY (workspace_id, runner_id)
                )"""
            )
            if legacy_identity is not None:
                connection.execute(
                    "INSERT INTO workflow_runner_identity(workspace_id, runner_id) VALUES (?, ?)",
                    (legacy_identity["workspace_id"], legacy_identity["runner_id"]),
                )
        elif not identity_columns:
            connection.execute(
                """CREATE TABLE workflow_runner_identity (
                    workspace_id TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    PRIMARY KEY (workspace_id, runner_id)
                )"""
            )
        else:
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS workflow_runner_identity_pair "
                "ON workflow_runner_identity(workspace_id, runner_id)"
            )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS workflow_registry_scope_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                local_adopted INTEGER NOT NULL CHECK(local_adopted IN (0, 1))
            )"""
        )
        has_bound_identity = connection.execute(
            "SELECT 1 FROM workflow_runner_identity WHERE workspace_id<>? LIMIT 1",
            (LOCAL_WORKSPACE_ID,),
        ).fetchone() is not None
        connection.execute(
            "INSERT OR IGNORE INTO workflow_registry_scope_state(singleton, local_adopted) VALUES (1, ?)",
            (int(legacy_identity is not None or has_bound_identity),),
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS workflow_drafts_by_workspace "
            "ON workflow_drafts(workspace_id, workflow_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS workflow_versions_by_workspace "
            "ON workflow_versions(workspace_id, workflow_id, version DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS workflow_audit_by_workspace "
            "ON workflow_audit_events(workspace_id, workflow_id, occurred_at, event_id)"
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def bind_runner_identity(self, workspace_id: str, runner_id: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{32}", workspace_id) or not re.fullmatch(
            r"[a-f0-9]{32}", runner_id
        ):
            raise ValueError("Workspace and runner IDs must be control-plane resource IDs.")
        if workspace_id == LOCAL_WORKSPACE_ID:
            raise ValueError("The reserved local workspace scope cannot be bound to a runner.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            adoption = connection.execute(
                "SELECT local_adopted FROM workflow_registry_scope_state WHERE singleton=1"
            ).fetchone()
            adopt_local = adoption is not None and not adoption["local_adopted"]
            if adopt_local:
                for table in ("workflow_drafts", "workflow_versions", "workflow_audit_events"):
                    if table == "workflow_drafts":
                        conflict = connection.execute(
                            """SELECT 1 FROM workflow_drafts local
                               JOIN workflow_drafts target ON target.workflow_id=local.workflow_id
                               WHERE local.workspace_id=? AND target.workspace_id=? LIMIT 1""",
                            (LOCAL_WORKSPACE_ID, workspace_id),
                        ).fetchone()
                    elif table == "workflow_versions":
                        conflict = connection.execute(
                            """SELECT 1 FROM workflow_versions local
                               JOIN workflow_versions target
                                 ON target.workflow_id=local.workflow_id AND target.version=local.version
                               WHERE local.workspace_id=? AND target.workspace_id=? LIMIT 1""",
                            (LOCAL_WORKSPACE_ID, workspace_id),
                        ).fetchone()
                    else:
                        conflict = connection.execute(
                            """SELECT 1 FROM workflow_audit_events local
                               JOIN workflow_audit_events target ON target.event_id=local.event_id
                               WHERE local.workspace_id=? AND target.workspace_id=? LIMIT 1""",
                            (LOCAL_WORKSPACE_ID, workspace_id),
                        ).fetchone()
                    if conflict is not None:
                        raise RuntimeError(
                            "Local workflow data conflicts with the target workspace; export or resolve it before binding."
                        )
            connection.execute(
                "INSERT OR IGNORE INTO workflow_runner_identity(workspace_id, runner_id) VALUES (?, ?)",
                (workspace_id, runner_id),
            )
            if adopt_local:
                for table in ("workflow_drafts", "workflow_versions", "workflow_audit_events"):
                    connection.execute(
                        f"UPDATE {table} SET workspace_id=? WHERE workspace_id=?",
                        (workspace_id, LOCAL_WORKSPACE_ID),
                    )
                connection.execute(
                    "UPDATE workflow_registry_scope_state SET local_adopted=1 WHERE singleton=1"
                )
            connection.commit()
            self.workspace_id = workspace_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_workflows(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT ids.workflow_id,
                          COALESCE(d.payload, v.payload) AS payload,
                          d.version AS draft_version,
                          d.revision AS draft_revision,
                          d.updated_at AS draft_updated_at,
                          v.version AS published_version,
                          v.published_at AS published_at
                   FROM (
                       SELECT workflow_id FROM workflow_drafts WHERE workspace_id = ?
                       UNION
                       SELECT workflow_id FROM workflow_versions WHERE workspace_id = ?
                   ) AS ids
                   LEFT JOIN workflow_drafts d ON d.workspace_id = ? AND d.workflow_id = ids.workflow_id
                   LEFT JOIN workflow_versions v ON v.workspace_id = ? AND v.workflow_id = ids.workflow_id
                     AND v.version = (
                       SELECT MAX(v2.version) FROM workflow_versions v2
                       WHERE v2.workspace_id = ? AND v2.workflow_id = ids.workflow_id
                     )
                   ORDER BY ids.workflow_id""",
                (self.workspace_id, self.workspace_id, self.workspace_id, self.workspace_id, self.workspace_id),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            definition = WorkflowDefinition.model_validate_json(row["payload"])
            results.append(
                {
                    "id": row["workflow_id"],
                    "name": definition.name,
                    "draft_version": row["draft_version"],
                    "draft_revision": row["draft_revision"],
                    "draft_updated_at": row["draft_updated_at"],
                    "published_version": row["published_version"],
                    "published_at": row["published_at"],
                }
            )
        return results

    def get_bundle(self, workflow_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            draft = connection.execute(
                "SELECT version, revision, payload, updated_at FROM workflow_drafts WHERE workspace_id = ? AND workflow_id = ?",
                (self.workspace_id, workflow_id),
            ).fetchone()
            versions = connection.execute(
                "SELECT version, content_hash, published_at, payload FROM workflow_versions WHERE workspace_id = ? AND workflow_id = ? ORDER BY version DESC",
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
        """Load one frozen published snapshot and verify its stored digest."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT content_hash, published_at, payload FROM workflow_versions WHERE workspace_id = ? AND workflow_id = ? AND version = ?",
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
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT event_id, event_type, version, revision, occurred_at, content_hash
                   FROM workflow_audit_events WHERE workspace_id = ? AND workflow_id = ?
                   ORDER BY occurred_at, event_id""",
                (self.workspace_id, workflow_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def _append_audit(
        self,
        connection: sqlite3.Connection,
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
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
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
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                "SELECT MAX(version) AS version FROM workflow_versions WHERE workspace_id = ? AND workflow_id = ?",
                (self.workspace_id, definition.id),
            ).fetchone()["version"]
            required_version = (latest or 0) + 1
            if definition.version != required_version:
                raise ValueError(
                    f"Draft version must be the next version ({required_version})."
                )
            current = connection.execute(
                "SELECT revision FROM workflow_drafts WHERE workspace_id = ? AND workflow_id = ?",
                (self.workspace_id, definition.id),
            ).fetchone()
            if current is None:
                if expected_revision is not None:
                    raise ValueError("This draft no longer exists; reload the workflow.")
                revision = 1
                connection.execute(
                    "INSERT INTO workflow_drafts(workspace_id, workflow_id, version, revision, payload, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (self.workspace_id, definition.id, definition.version, revision, payload, timestamp),
                )
                event_type = "draft.created"
            else:
                if expected_revision != current["revision"]:
                    raise ValueError("Draft revision changed; reload before saving.")
                revision = current["revision"] + 1
                connection.execute(
                    "UPDATE workflow_drafts SET version = ?, revision = ?, payload = ?, updated_at = ? WHERE workspace_id = ? AND workflow_id = ?",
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
            connection.commit()
            return revision
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def publish_draft(
        self, definition: WorkflowDefinition, *, expected_revision: int
    ) -> PublishedWorkflow:
        frozen = publish_workflow(definition)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT revision, payload FROM workflow_drafts WHERE workspace_id = ? AND workflow_id = ?",
                (self.workspace_id, definition.id),
            ).fetchone()
            if current is None or current["revision"] != expected_revision:
                raise ValueError("Draft revision changed; reload before publishing.")
            if current["payload"] != definition.model_dump_json(exclude_none=False):
                raise ValueError("Published content must match the saved draft exactly.")
            connection.execute(
                "INSERT INTO workflow_versions(workspace_id, workflow_id, version, content_hash, published_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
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
                "DELETE FROM workflow_drafts WHERE workspace_id = ? AND workflow_id = ? AND revision = ?",
                (self.workspace_id, definition.id, expected_revision),
            )
            connection.commit()
            return frozen
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def fork_latest(self, workflow_id: str) -> tuple[WorkflowDefinition, int, bool]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT revision, payload FROM workflow_drafts WHERE workspace_id = ? AND workflow_id = ?",
                (self.workspace_id, workflow_id),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return (
                    WorkflowDefinition.model_validate_json(existing["payload"]),
                    existing["revision"],
                    False,
                )
            latest = connection.execute(
                "SELECT payload FROM workflow_versions WHERE workspace_id = ? AND workflow_id = ? ORDER BY version DESC LIMIT 1",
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
                "INSERT INTO workflow_drafts(workspace_id, workflow_id, version, revision, payload, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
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
            connection.commit()
            return draft, revision, True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


@lru_cache(maxsize=4)
def _workflow_registry_for_path(path: str) -> WorkflowRegistry:
    return WorkflowRegistry(Path(path))


@lru_cache(maxsize=4)
def _postgres_workflow_registry_for_dsn(dsn: str, legacy_path: str):
    from .postgres_workflow_registry import PostgresWorkflowRegistry

    return PostgresWorkflowRegistry(dsn, legacy_sqlite_path=Path(legacy_path))


def configured_workflow_registry() -> Any:
    try:
        postgres_url = read_secret_from_env("SUPPORT_WORKFLOW_DATABASE_URL")
    except SecretSourceError as exc:
        raise RuntimeError("PostgreSQL database configuration is invalid.") from exc
    if postgres_url:
        if os.getenv("PRIVATE_LOCAL_MODE", "").strip().lower() in {"1", "true", "yes"}:
            raise RuntimeError(
                "PRIVATE_LOCAL_MODE refuses Postgres storage because the database host cannot be verified as local."
            )
        return _postgres_workflow_registry_for_dsn(
            postgres_url, str(configured_store_path())
        )
    return _workflow_registry_for_path(str(configured_store_path()))


router = APIRouter(prefix="/api/v1/workflows", tags=["workflow definitions"])


@router.get("")
def list_workflows() -> list[dict[str, Any]]:
    return configured_workflow_registry().list_workflows()


@router.post("", status_code=201)
def create_workflow_draft(write: DraftWrite, response: Response) -> dict[str, Any]:
    definition = write.definition
    if definition.version != 1:
        raise HTTPException(status_code=409, detail="A new workflow must start at version 1.")
    try:
        revision = configured_workflow_registry().save_draft(
            definition, expected_revision=write.expected_revision
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    response.headers["ETag"] = f'"{revision}"'
    return {"definition": definition, "revision": revision, "saved": True}


@router.get("/{workflow_id}")
def get_workflow_bundle(workflow_id: str) -> dict[str, Any]:
    bundle = configured_workflow_registry().get_bundle(workflow_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return bundle


@router.get("/{workflow_id}/audit")
def list_workflow_audit_events(workflow_id: str) -> list[dict[str, Any]]:
    if configured_workflow_registry().get_bundle(workflow_id) is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return configured_workflow_registry().list_audit_events(workflow_id)


@router.put("/{workflow_id}/draft")
def update_workflow_draft(workflow_id: str, write: DraftWrite, response: Response) -> dict[str, Any]:
    if write.definition.id != workflow_id:
        raise HTTPException(status_code=422, detail="Workflow ID does not match the route.")
    if write.expected_revision is None:
        raise HTTPException(status_code=428, detail="expected_revision is required to update a draft.")
    try:
        revision = configured_workflow_registry().save_draft(
            write.definition, expected_revision=write.expected_revision
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    response.headers["ETag"] = f'"{revision}"'
    return {"definition": write.definition, "revision": revision, "saved": True}


@router.post("/{workflow_id}/validate")
def validate_workflow_draft(workflow_id: str, definition: WorkflowDefinition) -> dict[str, Any]:
    if definition.id != workflow_id:
        raise HTTPException(status_code=422, detail="Workflow ID does not match the route.")
    issues = [asdict(issue) for issue in validate_workflow(definition)]
    topology_issue = validate_execution_topology(definition)
    topology_issues = (
        [
            {
                "code": "runtime_topology_unsupported",
                "message": topology_issue,
                "node_id": None,
                "connection_id": None,
            }
        ]
        if topology_issue
        else []
    )
    schema_valid = not issues
    topology_supported = not topology_issues
    return {
        "valid": schema_valid and topology_supported,
        "schema_valid": schema_valid,
        "topology_supported": topology_supported,
        "issues": issues + topology_issues,
    }


@router.post("/{workflow_id}/publish")
def publish_workflow_draft(workflow_id: str, write: DraftWrite) -> dict[str, Any]:
    if write.definition.id != workflow_id:
        raise HTTPException(status_code=422, detail="Workflow ID does not match the route.")
    if write.expected_revision is None:
        raise HTTPException(status_code=428, detail="expected_revision is required to publish.")
    topology_issue = validate_execution_topology(write.definition)
    if topology_issue:
        raise HTTPException(
            status_code=409,
            detail=f"Workflow cannot be published for execution: {topology_issue}",
        )
    try:
        frozen = configured_workflow_registry().publish_draft(
            write.definition, expected_revision=write.expected_revision
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "definition": frozen.definition(),
        "content_hash": frozen.content_hash,
        "published_at": frozen.published_at,
        "execution": "requires_runtime_compile",
    }


@router.post("/{workflow_id}/fork")
def fork_published_workflow(workflow_id: str) -> dict[str, Any]:
    try:
        definition, revision, created = configured_workflow_registry().fork_latest(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow has no published version.") from exc
    if not created:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "draft_already_exists",
                "message": "A draft already exists for this workflow.",
                "revision": revision,
            },
        )
    return {"definition": definition, "revision": revision, "saved": True, "created": True}
