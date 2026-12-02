from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from app.workflow_api import WorkflowRegistry
from app.workflow_definitions import (
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
    validate_workflow,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient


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


def routed_executable_draft(*, grouped: bool = False) -> WorkflowDefinition:
    definition = executable_draft()
    nodes = list(definition.nodes)
    agent = nodes.pop(3)
    levels = ("N1", "N2", "N3", "N3+")
    agent_by_level = (
        {"N1": "agent-general", "N2": "agent-general", "N3": "agent-specialist", "N3+": "agent-specialist"}
        if grouped
        else {level: f"agent-{level.lower().replace('+', 'plus')}" for level in levels}
    )
    levels_by_agent: dict[str, list[str]] = {}
    for level, agent_id in agent_by_level.items():
        levels_by_agent.setdefault(agent_id, []).append(level)
    routed_agents = [
        WorkflowNode(
            id=agent_id,
            type="ai.agent",
            name=f"{'/'.join(agent_levels)} support agent",
            config={
                "role": "Support generalist" if grouped and agent_id == "agent-general" else "Senior support specialist",
                "instructions": f"Draft a bounded {'/'.join(agent_levels)} support response from approved sources.",
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        )
        for agent_id, agent_levels in levels_by_agent.items()
    ]
    nodes.extend(routed_agents)
    connections = [
        edge
        for edge in definition.connections
        if edge.source != agent.id and edge.target != agent.id
    ]
    for level in levels:
        connections.append(
            WorkflowConnection(
                id=f"route-{level}",
                source="node-2",
                target=agent_by_level[level],
                condition=f"support_level:{level}",
            )
        )
    for routed_agent in routed_agents:
        connections.append(
            WorkflowConnection(
                id=f"join-{routed_agent.id}",
                source=routed_agent.id,
                target="node-4",
            )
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


def test_local_workflow_http_api_creates_and_lists_multiple_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "multi-workflow.sqlite3"))
    from app.main import app

    first = executable_draft().model_copy(update={"id": "flow-first", "name": "First workflow"})
    second = executable_draft().model_copy(update={"id": "flow-second", "name": "Second workflow"})
    with TestClient(app) as client:
        for definition in (first, second):
            response = client.post(
                "/api/v1/workflows", json={"definition": definition.model_dump(mode="json")}
            )
            assert response.status_code == 201
            assert response.json()["revision"] == 1

        listed = client.get("/api/v1/workflows")
        assert listed.status_code == 200
        assert [(item["id"], item["name"], item["draft_version"]) for item in listed.json()] == [
            ("flow-first", "First workflow", 1),
            ("flow-second", "Second workflow", 1),
        ]
        assert client.get("/api/v1/workflows/flow-first").json()["draft"]["definition"]["name"] == "First workflow"
        assert client.get("/api/v1/workflows/flow-second").json()["draft"]["definition"]["name"] == "Second workflow"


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
        assert "routes that may share agent nodes" in published.json()["detail"]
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


def test_legacy_run_route_fails_closed_for_postgres_before_workflow_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app import main
    from app.schemas import RunRequest
    from fastapi import HTTPException

    monkeypatch.delenv("SUPPORT_RUNNER_AUTH_ENABLED", raising=False)
    monkeypatch.setenv(
        "SUPPORT_WORKFLOW_DATABASE_URL", "postgresql://runner.invalid/support"
    )
    execution_started = False

    async def should_not_execute(_request: RunRequest):
        nonlocal execution_started
        execution_started = True
        raise AssertionError("Legacy workflow execution must be rejected before work starts")

    monkeypatch.setattr(main, "_start_workflow_locked", should_not_execute)

    with pytest.raises(HTTPException) as rejected:
        asyncio.run(main.start_workflow(RunRequest(case_id="SUP-4825")))

    assert rejected.value.status_code == 410
    assert "published workflow" in rejected.value.detail
    assert execution_started is False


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

    definition = executable_draft().model_copy(update={"id": "flow-custom-support"})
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
    nodes[5] = nodes[5].model_copy(
        update={"config": {"required_role": "Admin"}}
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

        run_payload = {
            "case_id": "SUP-4825",
            "workflow_version": 1,
            "workflow_content_hash": content_hash,
            "idempotency_key": "synthetic-e2e-run-1",
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        }
        run_path = f"/api/v1/workflows/{definition.id}/runs"
        excessive_sample = client.post(
            run_path,
            json={**run_payload, "candidate_count": 2},
        )
        assert excessive_sample.status_code == 422
        executed = client.post(run_path, json=run_payload)
        assert executed.status_code == 201, executed.text
        run = executed.json()
        assert run["execution_mode"] == "synthetic_test"
        assert run["workflow_content_hash"] == content_hash
        assert run["status"] == "awaiting_human"
        assert run["approval_required_role"] == "Admin"

        # Model a stale cache while the persisted result remains authoritative.
        main.RUNS[run["id"]] = main.RUNS[run["id"]].model_copy(
            update={"status": "failed", "draft": "stale process-local result"}
        )
        replayed = client.post(run_path, json=run_payload)
        assert replayed.status_code == 201, replayed.text
        assert replayed.json()["id"] == run["id"]
        assert replayed.json()["status"] == "awaiting_human"
        assert replayed.json()["draft"] == run["draft"]
        assert replayed.json()["approval_required_role"] == "Admin"

        from app.main import _decide_locked
        from app.schemas import DecisionRequest

        with pytest.raises(HTTPException) as rejected_actor:
            asyncio.run(
                _decide_locked(
                    run["id"],
                    DecisionRequest(
                        decision="approve", expected_version=run["approval_version"]
                    ),
                    actor_metadata={"actor_id": "approver-1", "actor_role": "Approver"},
                )
            )
        assert rejected_actor.value.status_code == 403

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
        events = client.get(f"/api/v1/runs/{run['id']}/events")
        assert events.status_code == 200
        assert [event["event_type"] for event in events.json()] == [
            "workflow.started",
            "decision.approved",
            "publish.simulated",
        ]


def test_grouped_routed_synthetic_workflow_selects_agent_and_keeps_human_gates(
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
    definition = routed_executable_draft(grouped=True)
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
            "SUP-4825": ("N1", "agent-general"),
            "SUP-4821": ("N2", "agent-general"),
            "SUP-4828": ("N3", "agent-specialist"),
            "SUP-4826": ("N3+", "agent-specialist"),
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
                    "agent-general", "agent-specialist",
                }
            ) == 1
            assert run["support_level"] == support_level

            premature = client.post(f"/api/workflows/{run['id']}/simulate-publication")
            assert premature.status_code == 409


def test_jira_auto_intake_runs_the_selected_published_workflow(monkeypatch, tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from app import main, workflow_api
    from app.schemas import CaseRecord
    from app.store import LocalStore
    from fastapi.testclient import TestClient

    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "")
    monkeypatch.setenv("SUPPORT_WORKFLOW_DB_PATH", str(tmp_path / "runtime.sqlite3"))
    monkeypatch.setenv("SUPPORT_RUNNER_AUTH_ENABLED", "false")
    monkeypatch.setenv("PRIVATE_LOCAL_MODE", "false")
    monkeypatch.setenv("JSM_BASE_URL", "https://demo.atlassian.net")
    monkeypatch.setenv("JSM_USER_EMAIL", "agent@example.com")
    monkeypatch.setenv("JSM_API_TOKEN", "synthetic-jira-token")
    monkeypatch.setenv("JSM_SERVICE_DESK_ID", "1")
    monkeypatch.setenv("JSM_QUEUE_ID", "2")
    monkeypatch.setenv("JSM_AUTO_TRIAGE_NEW_TICKETS", "true")
    monkeypatch.setenv("JSM_AUTO_TRIAGE_WORKFLOW_ID", "flow-auto-selected")
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "local")
    monkeypatch.setenv("KNOWLEDGE_DIR", str(Path(__file__).with_name("fixtures") / "knowledge"))
    monkeypatch.setattr(main, "knowledge_status", lambda: {
        "mode": "local", "configured": True, "available": True,
        "source_count": 1, "message": "Synthetic approved source.",
    })

    registry = WorkflowRegistry(tmp_path / "workflow-registry.sqlite3")
    monkeypatch.setattr(workflow_api, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    store = LocalStore(tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})
    monkeypatch.setattr(main, "SETUP_VALIDATION_STATE", {})
    monkeypatch.setattr(main, "_setup_readiness", lambda *_args: {"can_activate_auto_intake": True})

    async def idle_monitor(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "_jira_monitor_loop", idle_monitor)

    definition = executable_draft().model_copy(update={"id": "flow-auto-selected"})
    with TestClient(main.app) as test_client:
        created = test_client.post("/api/v1/workflows", json={"definition": definition.model_dump(mode="json")})
        assert created.status_code == 201, created.text
        saved = created.json()["definition"]
        published_response = test_client.post(
            f"/api/v1/workflows/{definition.id}/publish",
            json={"definition": saved, "expected_revision": 1},
        )
        assert published_response.status_code == 200, published_response.text
        content_hash = published_response.json()["content_hash"]

        sample = test_client.post("/api/cases", json={
            "title": "Synthetic VPN access question",
            "requester": "Synthetic Requester",
            "body": "A synthetic user cannot connect to the company VPN.",
            "impact": "One synthetic user",
        })
        assert sample.status_code == 201, sample.text
        synthetic = test_client.post(
            f"/api/v1/workflows/{definition.id}/runs",
            json={
                "case_id": sample.json()["id"],
                "workflow_version": 1,
                "workflow_content_hash": content_hash,
                "idempotency_key": "auto-intake-readiness-sample",
                "execution_mode": "synthetic_test",
                "candidate_count": 1,
            },
        )
        assert synthetic.status_code == 201, synthetic.text
        assert synthetic.json()["status"] == "awaiting_human"

    # TestClient shutdown clears process globals; restore the same durable store
    # before driving the monitor directly below.
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {})
    monkeypatch.setattr(main, "RUNS", {})

    created_at = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    ticket = CaseRecord(
        id="AUTO-JSM-1", external_key="AUTO-JSM-1", source="jira-service-management",
        title="Synthetic VPN access question", requester="Synthetic Requester",
        channel="Jira Service Management", created_at=created_at, priority="Normal",
        category="Connectivity", status="Open",
        body="A synthetic user cannot connect to the company VPN.", impact="One synthetic user",
    )
    queue: list[CaseRecord] = []

    class FakeJira:
        async def list_queue_cases(self, limit=50, start=0):
            return list(queue) if start == 0 else []

        async def get_request_details(self, issue_key):
            assert issue_key == "AUTO-JSM-1"
            return {
                "summary": ticket.title, "description": ticket.body,
                "status": "Open", "status_category": "NEW",
            }

    monkeypatch.setattr(main, "create_itsm_adapter", lambda *_args, **_kwargs: FakeJira())
    monkeypatch.setattr(main, "JIRA_SEEN_KEYS", set())
    monkeypatch.setattr(main, "JIRA_PENDING_TRIAGE_ATTEMPTS", {})
    monkeypatch.setattr(main, "JIRA_LOCAL_TAGS", {})
    monkeypatch.setattr(main, "JIRA_MONITOR_BASELINED", False)
    monkeypatch.setattr(main, "JIRA_MONITOR_BASELINE_AT", None)
    monkeypatch.setattr(main, "JIRA_AUTO_TRIAGE_BASELINE_AT", None)
    monkeypatch.setattr(main, "JIRA_AUTO_TRIAGE_WAS_ENABLED", False)
    monkeypatch.setattr(main, "JIRA_MONITOR_LOCK", asyncio.Lock())
    main.JIRA_MONITOR_STATE.update(
        enabled=False, last_poll_at=None, last_error=None, new_cases_seen=0,
        auto_triaged_count=0, auto_triage_deferred=0, retry_pending_count=0,
        page_cap_reached=False, auto_triage_enabled=False,
    )

    asyncio.run(main._poll_jira_once())
    queue.append(ticket)
    asyncio.run(main._poll_jira_once())

    stored_runs = store.load_runs()
    matching_runs = [run for run in stored_runs.values() if run.case_id == ticket.id]
    assert matching_runs, {"monitor": main.JIRA_MONITOR_STATE, "run_cases": [run.case_id for run in stored_runs.values()]}
    run = matching_runs[0]
    assert run.workflow_id == definition.id
    assert run.workflow_version == 1
    assert run.workflow_content_hash == content_hash
    assert run.status == "awaiting_human"
    assert run.ticket_comment_published is False
    assert "node-5" in run.workflow_node_ids
    assert run.workflow_node_statuses["node-5"] == "pending"
    assert run.workflow_node_statuses["node-6"] == "pending"
    with store._connect() as connection:
        claim = connection.execute(
            "SELECT state FROM auto_triage_claims WHERE workspace_id=? AND case_id=?",
            (store.workspace_id, ticket.id),
        ).fetchone()
        published_claim = connection.execute(
            "SELECT state, workflow_id, workflow_version FROM published_run_claims "
            "WHERE workspace_id=? AND case_id=?",
            (store.workspace_id, ticket.id),
        ).fetchone()
    assert claim is not None and claim["state"] == "completed"
    assert published_claim is not None
    assert published_claim["state"] == "completed"
    assert published_claim["workflow_id"] == definition.id
    assert published_claim["workflow_version"] == 1
