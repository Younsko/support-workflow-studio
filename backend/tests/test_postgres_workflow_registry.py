from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from app.postgres_workflow_registry import PostgresWorkflowRegistry
from app.workflow_api import WorkflowRegistry
from app.workflow_definitions import WorkflowDefinition, WorkflowNode


@pytest.fixture
def registry() -> PostgresWorkflowRegistry:
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Postgres integration tests require POSTGRES_TEST_URL.")
    value = PostgresWorkflowRegistry(dsn)
    with value._connect() as connection:
        connection.execute(
            "TRUNCATE workflow_drafts, workflow_versions, workflow_audit_events, "
            "workflow_registry_identity, workflow_registry_imports, "
            "workflow_registry_scope_adoptions"
        )
    return value


def draft(workflow_id: str | None = None) -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id or f"flow-{uuid4().hex}",
        name="Support intake",
        version=1,
        status="draft",
        trigger_node_id="ticket",
        nodes=[
            WorkflowNode(
                id="ticket",
                type="ticket.trigger",
                name="Ticket received",
                config={"connection_ref": "jsm-support"},
            )
        ],
    )


def test_postgres_registry_saves_publishes_forks_and_audits(registry) -> None:
    definition = draft()
    assert registry.save_draft(definition, expected_revision=None) == 1
    published = registry.publish_draft(definition, expected_revision=1)

    restored = registry.get_published(definition.id, 1)
    assert restored is not None
    assert restored.content_hash == published.content_hash
    assert restored.definition().status == "published"
    assert registry.get_bundle(definition.id)["draft"] is None
    assert [event["event_type"] for event in registry.list_audit_events(definition.id)] == [
        "draft.created",
        "version.published",
    ]

    forked, revision, created = registry.fork_latest(definition.id)
    assert (forked.version, forked.status, revision, created) == (2, "draft", 1, True)
    assert registry.fork_latest(definition.id) == (forked, 1, False)
    assert registry.list_workflows()[0]["id"] == definition.id


def test_postgres_registry_fences_stale_edits_and_binds_runner(registry) -> None:
    definition = draft()
    assert registry.save_draft(definition, expected_revision=None) == 1
    with pytest.raises(ValueError, match="revision changed"):
        registry.save_draft(definition, expected_revision=4)

    workspace_id, runner_id = "a" * 32, "b" * 32
    registry.bind_runner_identity(workspace_id, runner_id)
    same_workspace = PostgresWorkflowRegistry(registry.dsn)
    same_workspace.bind_runner_identity(workspace_id, "c" * 32)
    late_local = PostgresWorkflowRegistry(registry.dsn)
    late_definition = draft("late-local-flow")
    late_local.save_draft(late_definition, expected_revision=None)
    other_workspace = PostgresWorkflowRegistry(registry.dsn)
    other_workspace.bind_runner_identity("d" * 32, "e" * 32)
    assert same_workspace.get_bundle(definition.id) is not None
    assert other_workspace.get_bundle(definition.id) is None
    assert other_workspace.get_bundle(late_definition.id) is None
    assert late_local.get_bundle(late_definition.id) is not None


def test_postgres_registry_isolates_overlapping_workflows_in_shared_database(registry) -> None:
    first = registry
    second = PostgresWorkflowRegistry(registry.dsn)
    first.bind_runner_identity("1" * 32, "a" * 32)
    second.bind_runner_identity("2" * 32, "b" * 32)
    first_draft = draft("shared-flow-id")
    second_draft = draft("shared-flow-id").model_copy(
        update={"name": "Second workspace flow"}
    )

    first.save_draft(first_draft, expected_revision=None)
    first_published = first.publish_draft(first_draft, expected_revision=1)
    second.save_draft(second_draft, expected_revision=None)
    second_published = second.publish_draft(second_draft, expected_revision=1)

    assert first_published.version == second_published.version == 1
    assert first_published.content_hash != second_published.content_hash
    assert first.get_bundle(first_draft.id)["published"][0]["definition"].name == "Support intake"
    assert second.get_bundle(second_draft.id)["published"][0]["definition"].name == "Second workspace flow"
    assert first.get_published(first_draft.id, 1).content_hash == first_published.content_hash
    assert second.get_published(second_draft.id, 1).content_hash == second_published.content_hash
    assert [event["event_type"] for event in first.list_audit_events(first_draft.id)] == [
        "draft.created", "version.published"
    ]
    assert [event["event_type"] for event in second.list_audit_events(second_draft.id)] == [
        "draft.created", "version.published"
    ]
    assert [workflow["name"] for workflow in first.list_workflows()] == ["Support intake"]
    assert [workflow["name"] for workflow in second.list_workflows()] == [
        "Second workspace flow"
    ]


def test_postgres_registry_adopts_local_rows_once_even_if_identity_is_removed(registry) -> None:
    local = registry
    initial = draft("initial-local-flow")
    local.save_draft(initial, expected_revision=None)
    first_workspace = "3" * 32
    local.bind_runner_identity(first_workspace, "4" * 32)
    assert local.get_bundle(initial.id) is not None

    with local._connect() as connection:
        connection.execute(
            "DELETE FROM workflow_registry_identity WHERE workspace_id=%s",
            (first_workspace,),
        )
    late_local = PostgresWorkflowRegistry(local.dsn)
    late = draft("late-local-flow")
    late_local.save_draft(late, expected_revision=None)

    second_workspace = PostgresWorkflowRegistry(local.dsn)
    second_workspace.bind_runner_identity("5" * 32, "6" * 32)
    assert second_workspace.get_bundle(late.id) is None
    assert late_local.get_bundle(late.id) is not None


def test_postgres_registry_serializes_first_draft_creation(registry) -> None:
    definition = draft()

    def save() -> str:
        try:
            registry.save_draft(definition, expected_revision=None)
            return "saved"
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: save(), range(2)))
    assert sorted(outcomes) == ["conflict", "saved"]
    assert registry.get_bundle(definition.id)["draft"]["revision"] == 1
    assert len(registry.list_audit_events(definition.id)) == 1


def test_postgres_registry_imports_legacy_sqlite_without_deleting_source(
    registry, tmp_path: Path
) -> None:
    legacy_path = tmp_path / "legacy.sqlite3"
    legacy = WorkflowRegistry(legacy_path)
    definition = draft()
    legacy.save_draft(definition, expected_revision=None)
    legacy.publish_draft(definition, expected_revision=1)
    legacy.bind_runner_identity("a" * 32, "b" * 32)

    imported = PostgresWorkflowRegistry(registry.dsn, legacy_sqlite_path=legacy_path)
    imported.bind_runner_identity("a" * 32, "b" * 32)
    assert imported.get_published(definition.id, 1) is not None
    assert imported.list_audit_events(definition.id) == legacy.list_audit_events(
        definition.id
    )
    assert imported.get_bundle(definition.id)["draft"] is None
    assert legacy_path.is_file()

    reopened = PostgresWorkflowRegistry(registry.dsn, legacy_sqlite_path=legacy_path)
    reopened.bind_runner_identity("a" * 32, "b" * 32)
    assert len(reopened.get_bundle(definition.id)["published"]) == 1

    next_draft, revision, created = legacy.fork_latest(definition.id)
    assert created is True
    legacy.save_draft(
        next_draft.model_copy(update={"name": "Edited after import"}),
        expected_revision=revision,
    )
    with pytest.raises(RuntimeError, match="changed after its Postgres import"):
        PostgresWorkflowRegistry(registry.dsn, legacy_sqlite_path=legacy_path)


def test_postgres_registry_migrates_legacy_singleton_data_into_its_workspace(registry) -> None:
    definition = draft("legacy-workflow")
    old_workspace, old_runner = "7" * 32, "8" * 32
    with registry._connect() as connection:
        connection.execute(
            "DROP TABLE workflow_drafts, workflow_versions, workflow_audit_events, "
            "workflow_registry_identity, workflow_registry_imports, "
            "workflow_registry_scope_adoptions CASCADE"
        )
        connection.execute(
            """CREATE TABLE workflow_drafts (
                workflow_id TEXT PRIMARY KEY, version INTEGER NOT NULL,
                revision INTEGER NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE workflow_versions (
                workflow_id TEXT NOT NULL, version INTEGER NOT NULL,
                content_hash TEXT NOT NULL, published_at TEXT NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY(workflow_id, version)
            )"""
        )
        connection.execute(
            """CREATE TABLE workflow_audit_events (
                event_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL,
                event_type TEXT NOT NULL, version INTEGER NOT NULL,
                revision INTEGER, occurred_at TEXT NOT NULL, content_hash TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE workflow_registry_identity (
                singleton SMALLINT PRIMARY KEY CHECK(singleton=1),
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE workflow_registry_imports (
                source_path TEXT PRIMARY KEY, source_hash TEXT NOT NULL,
                imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )
        connection.execute(
            "INSERT INTO workflow_drafts VALUES (%s, %s, %s, %s, %s)",
            (definition.id, definition.version, 1, definition.model_dump_json(), "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO workflow_audit_events VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("legacy-event", definition.id, "draft.created", 1, 1, "2026-01-01T00:00:00+00:00", None),
        )
        connection.execute(
            "INSERT INTO workflow_registry_identity VALUES (1, %s, %s)",
            (old_workspace, old_runner),
        )
        connection.execute(
            "INSERT INTO workflow_registry_imports(source_path, source_hash) VALUES (%s, %s)",
            ("/old/sqlite.db", "f" * 64),
        )

    migrated = PostgresWorkflowRegistry(registry.dsn)
    migrated.bind_runner_identity(old_workspace, old_runner)
    other = PostgresWorkflowRegistry(registry.dsn)
    other.bind_runner_identity("9" * 32, "a" * 32)

    assert migrated.get_bundle(definition.id)["draft"]["definition"] == definition
    assert migrated.list_audit_events(definition.id)[0]["event_id"] == "legacy-event"
    assert other.get_bundle(definition.id) is None
    with migrated._connect() as connection:
        old_import = connection.execute(
            "SELECT source_hash FROM workflow_registry_imports WHERE workspace_id=%s AND source_path=%s",
            (old_workspace, "/old/sqlite.db"),
        ).fetchone()
        assert old_import["source_hash"] == "f" * 64


def test_postgres_registry_refuses_implicit_merge_with_existing_data(
    registry, tmp_path: Path
) -> None:
    existing = draft()
    registry.save_draft(existing, expected_revision=None)
    legacy_path = tmp_path / "legacy.sqlite3"
    WorkflowRegistry(legacy_path).save_draft(draft(), expected_revision=None)

    with pytest.raises(RuntimeError, match="refusing to merge"):
        PostgresWorkflowRegistry(registry.dsn, legacy_sqlite_path=legacy_path)
