from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.workflow_api import WorkflowRegistry
from app.workflow_definitions import (
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
    validate_workflow,
)


def draft() -> WorkflowDefinition:
    return WorkflowDefinition(
        id="flow-support-intake",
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


def executable_draft() -> WorkflowDefinition:
    types = [
        "ticket.trigger",
        "support.triage",
        "knowledge.search",
        "ai.agent",
        "review.verify",
        "review.human_approval",
        "itsm.publish",
    ]
    configs = [
        {"connection_ref": "jira-service-management"},
        {},
        {"source_ref": "local-approved-knowledge"},
        {
            "role": "Support analyst",
            "instructions": "Draft from approved support sources.",
            "provider": "demo",
            "model_ref": "demo:Synthetic workflow model",
            "allowed_tools": ["knowledge.search"],
        },
        {},
        {"required_role": "Approver"},
        {"connection_ref": "jira-service-management", "operation": "public_reply"},
    ]
    nodes = [
        WorkflowNode(id=f"node-{index}", type=node_type, name=node_type, config=configs[index])
        for index, node_type in enumerate(types)
    ]
    return WorkflowDefinition(
        id="flow-support-intake",
        name="Support intake",
        version=1,
        status="draft",
        trigger_node_id=nodes[0].id,
        nodes=nodes,
        connections=[
            WorkflowConnection(id=f"edge-{index}", source=nodes[index].id, target=nodes[index + 1].id)
            for index in range(len(nodes) - 1)
        ],
    )


def routed_executable_draft() -> WorkflowDefinition:
    definition = executable_draft()
    nodes = list(definition.nodes)
    agent = nodes.pop(3)
    routed_agents = [
        WorkflowNode(
            id=f"agent-{level.lower().replace('+', 'plus')}",
            type="ai.agent",
            name=f"{level} support agent",
            config={
                "role": f"{level} support specialist",
                "instructions": f"Draft a bounded {level} support response from approved sources.",
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        )
        for level in ("N1", "N2", "N3", "N3+")
    ]
    nodes.extend(routed_agents)
    connections = [
        edge
        for edge in definition.connections
        if edge.source != agent.id and edge.target != agent.id
    ]
    for level, routed_agent in zip(("N1", "N2", "N3", "N3+"), routed_agents, strict=True):
        connections.extend(
            [
                WorkflowConnection(
                    id=f"route-{level}",
                    source="node-2",
                    target=routed_agent.id,
                    condition=f"support_level:{level}",
                ),
                WorkflowConnection(
                    id=f"join-{level}",
                    source=routed_agent.id,
                    target="node-4",
                ),
            ]
        )
    return definition.model_copy(update={"nodes": nodes, "connections": connections})


def test_workflow_draft_survives_registry_reopen(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    registry = WorkflowRegistry(path)
    definition = draft()

    assert registry.save_draft(definition, expected_revision=None) == 1
    reopened = WorkflowRegistry(path)
    bundle = reopened.get_bundle(definition.id)

    assert bundle is not None
    assert bundle["draft"]["revision"] == 1
    assert bundle["draft"]["definition"] == definition
    assert bundle["published"] == []


def test_workflow_registry_allows_multiple_workspace_bindings(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    registry = WorkflowRegistry(path)
    workspace_id = "6" * 32
    runner_id = "7" * 32

    registry.bind_runner_identity(workspace_id, runner_id)
    same_workspace = WorkflowRegistry(path)
    same_workspace.bind_runner_identity(workspace_id, "9" * 32)
    registry.bind_runner_identity("8" * 32, "9" * 32)
    with pytest.raises(ValueError, match="control-plane resource IDs"):
        registry.bind_runner_identity(workspace_id, "runner")


def test_late_local_draft_is_not_adopted_by_a_later_binding(
    tmp_path: Path,
) -> None:
    path = tmp_path / "adoption-conflict.sqlite3"
    workspace = WorkflowRegistry(path)
    workspace.bind_runner_identity("1" * 32, "a" * 32)
    local = WorkflowRegistry(path)
    local_draft = draft().model_copy(update={"name": "Local draft"})
    local.save_draft(local_draft, expected_revision=None)
    second_workspace = WorkflowRegistry(path)
    second_workspace.bind_runner_identity("2" * 32, "b" * 32)

    assert local.get_bundle(local_draft.id)["draft"]["definition"].name == "Local draft"
    assert workspace.get_bundle(local_draft.id) is None
    assert second_workspace.get_bundle(local_draft.id) is None


def test_two_workspace_registries_isolate_same_workflow_ids_and_versions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "shared.sqlite3"
    first = WorkflowRegistry(path)
    second = WorkflowRegistry(path)
    first.bind_runner_identity("1" * 32, "a" * 32)
    second.bind_runner_identity("2" * 32, "b" * 32)

    first_draft = draft()
    second_draft = draft().model_copy(update={"name": "Second workspace intake"})
    first.save_draft(first_draft, expected_revision=None)
    first_published = first.publish_draft(first_draft, expected_revision=1)
    second.save_draft(second_draft, expected_revision=None)
    second_published = second.publish_draft(second_draft, expected_revision=1)

    first_bundle = first.get_bundle(first_draft.id)
    second_bundle = second.get_bundle(second_draft.id)
    assert first_bundle is not None and second_bundle is not None
    assert first_bundle["published"][0]["definition"].name == "Support intake"
    assert second_bundle["published"][0]["definition"].name == "Second workspace intake"
    assert first_published.version == second_published.version == 1
    assert first_published.content_hash != second_published.content_hash
    assert first.get_published(first_draft.id, 1).content_hash == first_published.content_hash
    assert second.get_published(second_draft.id, 1).content_hash == second_published.content_hash
    assert [item["name"] for item in first.list_workflows()] == ["Support intake"]
    assert [item["name"] for item in second.list_workflows()] == ["Second workspace intake"]
    assert [event["event_type"] for event in first.list_audit_events(first_draft.id)] == [
        "draft.created", "version.published"
    ]
    assert [event["event_type"] for event in second.list_audit_events(second_draft.id)] == [
        "draft.created", "version.published"
    ]


def test_unbound_legacy_workflow_data_is_adopted_once(tmp_path: Path) -> None:
    path = tmp_path / "legacy-unbound.sqlite3"
    local = WorkflowRegistry(path)
    definition = draft()
    local.save_draft(definition, expected_revision=None)

    first_workspace = WorkflowRegistry(path)
    first_workspace.bind_runner_identity("3" * 32, "c" * 32)
    late_local = WorkflowRegistry(path)
    late_definition = draft().model_copy(update={"id": "late-local-flow"})
    late_local.save_draft(late_definition, expected_revision=None)
    second_workspace = WorkflowRegistry(path)
    second_workspace.bind_runner_identity("4" * 32, "d" * 32)

    assert first_workspace.get_bundle(definition.id) is not None
    assert second_workspace.get_bundle(definition.id) is None
    assert second_workspace.get_bundle(late_definition.id) is None
    assert late_local.get_bundle(late_definition.id) is not None
    assert local.get_bundle(definition.id) is None


def test_legacy_runner_binding_keeps_existing_workflows_in_original_workspace(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy-bound.sqlite3"
    definition = draft()
    legacy_workspace_id = "5" * 32
    legacy_runner_id = "e" * 32
    with sqlite3.connect(path) as connection:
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
            """CREATE TABLE workflow_runner_identity (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                workspace_id TEXT NOT NULL, runner_id TEXT NOT NULL
            )"""
        )
        connection.execute(
            "INSERT INTO workflow_drafts VALUES (?, ?, ?, ?, ?)",
            (definition.id, definition.version, 1, definition.model_dump_json(), "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO workflow_audit_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("legacy-event", definition.id, "draft.created", 1, 1, "2026-01-01T00:00:00+00:00", None),
        )
        connection.execute(
            "INSERT INTO workflow_runner_identity VALUES (1, ?, ?)",
            (legacy_workspace_id, legacy_runner_id),
        )

    original_workspace = WorkflowRegistry(path)
    other_workspace = WorkflowRegistry(path)
    original_workspace.bind_runner_identity(legacy_workspace_id, legacy_runner_id)
    late_local = WorkflowRegistry(path)
    late_definition = draft().model_copy(update={"id": "late-local-flow"})
    late_local.save_draft(late_definition, expected_revision=None)
    other_workspace.bind_runner_identity("6" * 32, "f" * 32)

    assert original_workspace.get_bundle(definition.id) is not None
    assert original_workspace.list_audit_events(definition.id)[0]["event_id"] == "legacy-event"
    assert other_workspace.get_bundle(definition.id) is None
    assert other_workspace.get_bundle(late_definition.id) is None
    assert late_local.get_bundle(late_definition.id) is not None
    assert other_workspace.list_workflows() == []


def test_configured_workflow_registry_uses_the_opt_in_postgres_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import workflow_api

    database_path = tmp_path / "state.sqlite3"
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(database_path))
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "postgresql://runner/db")
    monkeypatch.delenv("PRIVATE_LOCAL_MODE", raising=False)
    monkeypatch.setattr(
        workflow_api,
        "_postgres_workflow_registry_for_dsn",
        lambda dsn, legacy_path: (dsn, legacy_path),
    )

    assert workflow_api.configured_workflow_registry() == (
        "postgresql://runner/db",
        str(database_path),
    )


def test_private_local_mode_refuses_postgres_workflow_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import workflow_api

    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "postgresql://runner/db")
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "true")
    with pytest.raises(RuntimeError, match="PRIVATE_LOCAL_MODE refuses Postgres"):
        workflow_api.configured_workflow_registry()


def test_registry_rejects_stale_draft_revision(tmp_path: Path) -> None:
    registry = WorkflowRegistry(tmp_path / "state.sqlite3")
    definition = draft()
    registry.save_draft(definition, expected_revision=None)

    with pytest.raises(ValueError, match="revision changed"):
        registry.save_draft(definition, expected_revision=8)


def test_publish_is_immutable_and_fork_creates_next_draft(tmp_path: Path) -> None:
    registry = WorkflowRegistry(tmp_path / "state.sqlite3")
    definition = draft()
    registry.save_draft(definition, expected_revision=None)

    published = registry.publish_draft(definition, expected_revision=1)
    bundle = registry.get_bundle(definition.id)

    assert published.version == 1
    restored = registry.get_published(definition.id, 1)
    assert restored is not None
    assert restored.content_hash == published.content_hash
    assert restored.definition().status == "published"
    assert bundle is not None
    assert bundle["draft"] is None
    assert len(bundle["published"]) == 1
    assert bundle["published"][0]["definition"].status == "published"

    forked, revision, created = registry.fork_latest(definition.id)
    assert forked.version == 2
    assert forked.status == "draft"
    assert revision == 1
    assert created is True
    assert registry.get_bundle(definition.id)["published"][0]["definition"].version == 1

    existing, existing_revision, created = registry.fork_latest(definition.id)
    assert existing == forked
    assert existing_revision == revision
    assert created is False


def test_publish_requires_exact_saved_snapshot(tmp_path: Path) -> None:
    registry = WorkflowRegistry(tmp_path / "state.sqlite3")
    definition = draft()
    registry.save_draft(definition, expected_revision=None)
    changed = definition.model_copy(update={"name": "Changed after save"})

    with pytest.raises(ValueError, match="match the saved draft"):
        registry.publish_draft(changed, expected_revision=1)


def test_unconfigured_connection_reference_is_not_publishable() -> None:
    definition = draft().model_copy(
        update={
            "nodes": [
                WorkflowNode(
                    id="ticket",
                    type="ticket.trigger",
                    name="Ticket received",
                    config={"connection_ref": "unconfigured-jsm-connection"},
                )
            ]
        }
    )

    assert "unresolved_reference" in {
        issue.code for issue in validate_workflow(definition)
    }


def test_local_workflow_http_api_saves_validates_and_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "api.sqlite3"))
    from app.main import app

    definition = executable_draft().model_dump(mode="json")
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/workflows", json={"definition": definition}
        )
        assert created.status_code == 201
        assert created.json()["revision"] == 1

        validation = client.post(
            "/api/v1/workflows/flow-support-intake/validate", json=definition
        )
        assert validation.status_code == 200
        assert validation.json()["valid"] is True
        assert validation.json()["topology_supported"] is True
        assert validation.json()["issues"] == []

        published = client.post(
            "/api/v1/workflows/flow-support-intake/publish",
            json={"definition": definition, "expected_revision": 1},
        )
        assert published.status_code == 200
        assert published.json()["definition"]["status"] == "published"
        assert published.json()["execution"] == "requires_runtime_compile"

        bundle = client.get("/api/v1/workflows/flow-support-intake")
        assert bundle.status_code == 200
        assert bundle.json()["draft"] is None
        assert bundle.json()["published"][0]["definition"]["version"] == 1

        audit = client.get("/api/v1/workflows/flow-support-intake/audit")
        assert audit.status_code == 200
        assert [event["event_type"] for event in audit.json()] == [
            "draft.created",
            "version.published",
        ]
        assert all("payload" not in event for event in audit.json())

        forked = client.post("/api/v1/workflows/flow-support-intake/fork")
        assert forked.status_code == 200
        assert forked.json()["definition"]["version"] == 2
        assert forked.json()["created"] is True
        second_fork = client.post("/api/v1/workflows/flow-support-intake/fork")
        assert second_fork.status_code == 409
        assert second_fork.json()["detail"]["code"] == "draft_already_exists"
        assert second_fork.json()["detail"]["revision"] == 1
        audit = client.get("/api/v1/workflows/flow-support-intake/audit")
        assert audit.json()[-1]["event_type"] == "draft.forked"


def test_publish_rejects_workflow_the_runner_cannot_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "unsupported-api.sqlite3"))
    from app.main import app

    definition = draft().model_dump(mode="json")
    with TestClient(app) as client:
        created = client.post("/api/v1/workflows", json={"definition": definition})
        assert created.status_code == 201
        validation = client.post(
            "/api/v1/workflows/flow-support-intake/validate", json=definition
        )
        assert validation.status_code == 200
        assert validation.json()["valid"] is False
        assert validation.json()["schema_valid"] is True
        assert validation.json()["topology_supported"] is False
        assert validation.json()["issues"][0]["code"] == "runtime_topology_unsupported"

        published = client.post(
            "/api/v1/workflows/flow-support-intake/publish",
            json={"definition": definition, "expected_revision": 1},
        )
        assert published.status_code == 409
        assert "one complete N1/N2/N3/N3+ agent route" in published.json()["detail"]
        bundle = client.get("/api/v1/workflows/flow-support-intake")
        assert bundle.status_code == 200
        assert bundle.json()["published"] == []


def test_workflow_draft_update_cors_preflight_allows_put() -> None:
    from app.main import app

    response = TestClient(app).options(
        "/api/v1/workflows/flow-support-intake/draft",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "content-type",
        },
    )

    assert response.status_code == 200
    assert "PUT" in response.headers["access-control-allow-methods"]


def test_published_synthetic_workflow_runs_through_approval_and_simulated_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main, workflow_api

    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "runtime.sqlite3"))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "false")
    for name in (
        "JSM_BASE_URL", "JSM_USER_EMAIL", "JSM_API_TOKEN", "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID", "SERVICENOW_BASE_URL", "SERVICENOW_CLIENT_ID",
        "SERVICENOW_CLIENT_SECRET", "CONFLUENCE_BASE_URL", "CONFLUENCE_USER_EMAIL",
        "CONFLUENCE_API_TOKEN", "KNOWLEDGE_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    registry = WorkflowRegistry(tmp_path / "workflows.sqlite3")
    monkeypatch.setattr(workflow_api, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)

    def no_external_itsm(*_args, **_kwargs):
        raise AssertionError("Synthetic workflow must not contact an ITSM adapter")

    monkeypatch.setattr(main, "create_itsm_adapter", no_external_itsm)

    definition = executable_draft()
    nodes = list(definition.nodes)
    nodes[0] = nodes[0].model_copy(
        update={"config": {"connection_ref": "synthetic-ticket-source"}}
    )
    nodes[2] = nodes[2].model_copy(
        update={"config": {"source_ref": "synthetic-approved-knowledge"}}
    )
    nodes[6] = nodes[6].model_copy(
        update={
            "config": {
                "connection_ref": "synthetic-ticket-source",
                "operation": "simulate_only",
            }
        }
    )
    definition = definition.model_copy(update={"nodes": nodes})

    with TestClient(main.app) as client:
        created = client.post(
            "/api/v1/workflows", json={"definition": definition.model_dump(mode="json")}
        )
        assert created.status_code == 201
        saved_definition = created.json()["definition"]

        validated = client.post(
            f"/api/v1/workflows/{definition.id}/validate", json=saved_definition
        )
        assert validated.status_code == 200
        assert validated.json()["valid"] is True

        published = client.post(
            f"/api/v1/workflows/{definition.id}/publish",
            json={"definition": saved_definition, "expected_revision": 1},
        )
        assert published.status_code == 200
        content_hash = published.json()["content_hash"]

        executed = client.post(
            f"/api/v1/workflows/{definition.id}/runs",
            json={
                "case_id": "SUP-4825",
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": "synthetic-e2e-run-1",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert executed.status_code == 201, executed.text
        run = executed.json()
        assert run["execution_mode"] == "synthetic_test"
        assert run["workflow_content_hash"] == content_hash
        assert run["status"] == "awaiting_human"

        premature_publication = client.post(
            f"/api/workflows/{run['id']}/simulate-publication"
        )
        assert premature_publication.status_code == 409

        approved = client.post(
            f"/api/workflows/{run['id']}/decision",
            json={"decision": "approve", "expected_version": run["approval_version"]},
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"
        assert approved.json()["ticket_comment_published"] is False

        simulated = client.post(
            f"/api/workflows/{run['id']}/simulate-publication"
        )
        assert simulated.status_code == 200
        assert simulated.json()["simulated"] is True
        assert simulated.json()["external_write"] is False


def test_routed_synthetic_workflow_selects_one_agent_and_keeps_human_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main, workflow_api

    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "routed-runtime.sqlite3"))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "false")
    for name in (
        "JSM_BASE_URL", "JSM_USER_EMAIL", "JSM_API_TOKEN", "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID", "SERVICENOW_BASE_URL", "SERVICENOW_CLIENT_ID",
        "SERVICENOW_CLIENT_SECRET", "CONFLUENCE_BASE_URL", "CONFLUENCE_USER_EMAIL",
        "CONFLUENCE_API_TOKEN", "KNOWLEDGE_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    registry = WorkflowRegistry(tmp_path / "routed-workflows.sqlite3")
    monkeypatch.setattr(workflow_api, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)

    def no_external_itsm(*_args, **_kwargs):
        raise AssertionError("Routed synthetic workflow must not contact an ITSM adapter")

    monkeypatch.setattr(main, "create_itsm_adapter", no_external_itsm)
    definition = routed_executable_draft()
    nodes = list(definition.nodes)
    nodes[0] = nodes[0].model_copy(
        update={"config": {"connection_ref": "synthetic-ticket-source"}}
    )
    nodes[2] = nodes[2].model_copy(
        update={"config": {"source_ref": "synthetic-approved-knowledge"}}
    )
    nodes = [
        node.model_copy(
            update={
                "config": {
                    "connection_ref": "synthetic-ticket-source",
                    "operation": "simulate_only",
                }
            }
        )
        if node.id == "node-6"
        else node
        for node in nodes
    ]
    definition = definition.model_copy(update={"nodes": nodes})

    with TestClient(main.app) as client:
        created = client.post(
            "/api/v1/workflows", json={"definition": definition.model_dump(mode="json")}
        )
        assert created.status_code == 201
        saved = created.json()["definition"]
        validation = client.post(
            f"/api/v1/workflows/{definition.id}/validate", json=saved
        )
        assert validation.status_code == 200
        assert validation.json()["valid"] is True
        published = client.post(
            f"/api/v1/workflows/{definition.id}/publish",
            json={"definition": saved, "expected_revision": 1},
        )
        assert published.status_code == 200
        content_hash = published.json()["content_hash"]

        selected_agent_by_case = {
            "SUP-4825": ("N1", "agent-n1"),
            "SUP-4828": ("N3", "agent-n3"),
            "SUP-4826": ("N3+", "agent-n3plus"),
        }
        for index, (case_id, (support_level, selected_agent)) in enumerate(selected_agent_by_case.items()):
            run_response = client.post(
                f"/api/v1/workflows/{definition.id}/runs",
                json={
                    "case_id": case_id,
                    "workflow_version": 1,
                    "workflow_content_hash": content_hash,
                    "idempotency_key": f"routed-synthetic-run-{index}",
                    "execution_mode": "synthetic_test",
                    "candidate_count": 1,
                },
            )
            assert run_response.status_code == 201, run_response.text
            run = run_response.json()
            assert run["status"] == "awaiting_human"
            assert run["workflow_node_ids"].count(selected_agent) == 1
            assert len(
                set(run["workflow_node_ids"]) & {
                    "agent-n1", "agent-n2", "agent-n3", "agent-n3plus",
                }
            ) == 1
            assert run["support_level"] == support_level

            premature = client.post(f"/api/workflows/{run['id']}/simulate-publication")
            assert premature.status_code == 409
