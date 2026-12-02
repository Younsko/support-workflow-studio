from __future__ import annotations

import asyncio
import hashlib
import json
from itertools import pairwise

import pytest
from app import execution_plan
from app.execution_plan import ExecutionPlanError, compile_published_workflow
from app.providers import ProviderConfig
from app.schemas import PublishedWorkflowRunRequest
from app.workflow_api import WorkflowRegistry
from app.workflow_definitions import (
    PublishedWorkflow,
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
    publish_workflow,
)
from fastapi import HTTPException

NODE_TYPES = (
    "ticket.trigger",
    "support.triage",
    "knowledge.search",
    "ai.agent",
    "review.verify",
    "review.human_approval",
    "itsm.publish",
)


def starter(
    *, extra_edge: bool = False, normalize_ticket: bool = False,
    fanout_normalize: bool = False,
    model_ref: str = "demo:Synthetic workflow model",
) -> WorkflowDefinition:
    configs = [
        {"connection_ref": "jira-service-management"},
        {},
        {"source_ref": "local-approved-knowledge"},
        {
            "role": "Support analyst",
            "instructions": "Draft a response grounded in approved sources.",
            "provider": "demo",
            "model_ref": model_ref,
            "allowed_tools": ["knowledge.search"],
        },
        {},
        {"required_role": "Approver"},
        {"connection_ref": "jira-service-management", "operation": "public_reply"},
    ]
    nodes = [
        WorkflowNode(id=f"node-{index}", type=node_type, name=node_type, config=configs[index])
        for index, node_type in enumerate(NODE_TYPES)
    ]
    if normalize_ticket:
        nodes.insert(
            1,
            WorkflowNode(
                id="node-normalize",
                type="ticket.normalize",
                name="Normalize ticket",
            ),
        )
    edges = [
        WorkflowConnection(id=f"edge-{index}", source=nodes[index].id, target=nodes[index + 1].id)
        for index in range(len(nodes) - 1)
    ]
    if fanout_normalize:
        assert normalize_ticket
        edges.append(
            WorkflowConnection(
                id="edge-trigger-triage", source=nodes[0].id, target=nodes[2].id
            )
        )
    if extra_edge:
        edges.append(WorkflowConnection(id="edge-branch", source=nodes[1].id, target=nodes[3].id))
    return WorkflowDefinition(
        id="flow-support-intake",
        name="Support intake",
        version=1,
        status="draft",
        trigger_node_id=nodes[0].id,
        nodes=nodes,
        connections=edges,
    )


def synthetic_starter() -> WorkflowDefinition:
    definition = starter()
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
    return definition.model_copy(update={"nodes": nodes})


def routed_starter() -> WorkflowDefinition:
    base = synthetic_starter()
    base_nodes = [node for node in base.nodes if node.type != "ai.agent"]
    agent_nodes = [
        WorkflowNode(
            id=f"agent-{level.lower().replace('+', 'plus')}",
            type="ai.agent",
            name=f"{level} support agent",
            config={
                "role": f"{level} support specialist",
                "instructions": f"Prepare a bounded {level} support response from approved evidence.",
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        )
        for level in ("N1", "N2", "N3", "N3+")
    ]
    nodes = [*base_nodes, *agent_nodes]
    node_by_type = {node.type: node for node in base_nodes}
    prefix_types = ("ticket.trigger", "support.triage", "knowledge.search")
    suffix_types = ("review.verify", "review.human_approval", "itsm.publish")
    prefix = [node_by_type[node_type] for node_type in prefix_types]
    suffix = [node_by_type[node_type] for node_type in suffix_types]
    connections = [
        WorkflowConnection(id=f"prefix-{index}", source=source.id, target=target.id)
        for index, (source, target) in enumerate(pairwise(prefix))
    ]
    for level, agent in zip(("N1", "N2", "N3", "N3+"), agent_nodes, strict=True):
        connections.append(
            WorkflowConnection(
                id=f"route-{level}",
                source=prefix[-1].id,
                target=agent.id,
                condition=f"support_level:{level}",
            )
        )
        connections.append(
            WorkflowConnection(
                id=f"join-{level}",
                source=agent.id,
                target=suffix[0].id,
            )
        )
    connections.extend(
        WorkflowConnection(id=f"suffix-{index}", source=source.id, target=target.id)
        for index, (source, target) in enumerate(pairwise(suffix))
    )
    return base.model_copy(update={"nodes": nodes, "connections": connections})


def grouped_routed_starter() -> WorkflowDefinition:
    base = synthetic_starter()
    base_nodes = [node for node in base.nodes if node.type != "ai.agent"]
    agent_nodes = [
        WorkflowNode(
            id=node_id,
            type="ai.agent",
            name=name,
            config={
                "role": role,
                "instructions": instructions,
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        )
        for node_id, name, role, instructions in (
            ("agent-general", "General support agent", "Support generalist", "Prepare a bounded N1 and N2 support response from approved evidence."),
            ("agent-specialist", "Specialist support agent", "Senior support specialist", "Prepare a bounded N3 or N3+ support response from approved evidence."),
        )
    ]
    nodes = [*base_nodes, *agent_nodes]
    node_by_type = {node.type: node for node in base_nodes}
    prefix_types = ("ticket.trigger", "support.triage", "knowledge.search")
    suffix_types = ("review.verify", "review.human_approval", "itsm.publish")
    prefix = [node_by_type[node_type] for node_type in prefix_types]
    suffix = [node_by_type[node_type] for node_type in suffix_types]
    routes = {
        "N1": agent_nodes[0],
        "N2": agent_nodes[0],
        "N3": agent_nodes[1],
        "N3+": agent_nodes[1],
    }
    connections = [
        WorkflowConnection(id=f"prefix-{index}", source=source.id, target=target.id)
        for index, (source, target) in enumerate(pairwise(prefix))
    ]
    connections.extend(
        WorkflowConnection(
            id=f"route-{level}", source=prefix[-1].id, target=agent.id,
            condition=f"support_level:{level}",
        )
        for level, agent in routes.items()
    )
    connections.extend(
        WorkflowConnection(id=f"join-{agent.id}", source=agent.id, target=suffix[0].id)
        for agent in agent_nodes
    )
    connections.extend(
        WorkflowConnection(id=f"suffix-{index}", source=source.id, target=target.id)
        for index, (source, target) in enumerate(pairwise(suffix))
    )
    return base.model_copy(update={"nodes": nodes, "connections": connections})


@pytest.fixture
def execution_bindings(monkeypatch: pytest.MonkeyPatch) -> ProviderConfig:
    monkeypatch.setenv("JSM_BASE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JSM_USER_EMAIL", "synthetic@example.test")
    monkeypatch.setenv("JSM_API_TOKEN", "synthetic-token")
    monkeypatch.setenv("JSM_SERVICE_DESK_ID", "1")
    monkeypatch.setenv("JSM_QUEUE_ID", "2")
    monkeypatch.setattr(
        execution_plan,
        "knowledge_status",
        lambda: {"mode": "local", "available": True},
    )
    return ProviderConfig(
        provider="demo",
        model="Synthetic workflow model",
        api_key="",
        base_url="",
        timeout=1,
        max_calls=24,
    )


def test_compiles_exact_published_starter_flow(execution_bindings: ProviderConfig) -> None:
    published = publish_workflow(starter())

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert plan.workflow_id == "flow-support-intake"
    assert plan.version == 1
    assert plan.node_ids == tuple(f"node-{index}" for index in range(7))
    assert plan.agent_role == "Support analyst"


@pytest.mark.parametrize("required_role", ["Approver", "Admin", "Owner"])
def test_compiles_configured_human_approval_role(
    execution_bindings: ProviderConfig, required_role: str
) -> None:
    definition = starter()
    approval = definition.nodes[5].model_copy(
        update={"config": {"required_role": required_role}}
    )
    definition = definition.model_copy(
        update={"nodes": [*definition.nodes[:5], approval, *definition.nodes[6:]]}
    )
    published = publish_workflow(definition)

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert plan.approval_role == required_role


def test_compiles_optional_ticket_normalization_as_an_executable_step(
    execution_bindings: ProviderConfig,
) -> None:
    published = publish_workflow(starter(normalize_ticket=True))

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert plan.normalize_ticket is True
    assert plan.node_ids == (
        "node-0", "node-normalize", "node-1", "node-2", "node-3",
        "node-4", "node-5", "node-6",
    )


def test_compiles_normalization_fanout_that_joins_before_triage(
    execution_bindings: ProviderConfig,
) -> None:
    published = publish_workflow(
        starter(normalize_ticket=True, fanout_normalize=True)
    )

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert plan.normalize_ticket is True
    assert plan.node_ids[:4] == (
        "node-0", "node-normalize", "node-1", "node-2"
    )


def test_compiler_derives_run_order_from_connections_not_json_array_order(
    execution_bindings: ProviderConfig,
) -> None:
    definition = starter()
    shuffled = definition.model_copy(
        update={
            "nodes": list(reversed(definition.nodes)),
            "connections": list(reversed(definition.connections)),
            "status": "published",
        }
    )
    payload = shuffled.model_dump_json(exclude_none=False)
    published = PublishedWorkflow(
        workflow_id=shuffled.id,
        version=shuffled.version,
        content_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        published_at="2026-11-26T00:00:00+00:00",
        _payload=payload,
    )

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert plan.node_ids == tuple(f"node-{index}" for index in range(7))


def test_compiles_complete_support_level_agent_routes(execution_bindings: ProviderConfig) -> None:
    published = publish_workflow(routed_starter())

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
        synthetic_test=True,
    )

    assert [route.support_level for route in plan.agent_routes] == ["N1", "N2", "N3", "N3+"]
    assert [route.node_id for route in plan.agent_routes] == [
        "agent-n1", "agent-n2", "agent-n3", "agent-n3plus",
    ]
    assert plan.node_ids == (
        "node-0", "node-1", "node-2", "agent-n1", "agent-n2", "agent-n3",
        "agent-n3plus", "node-4", "node-5", "node-6",
    )


def test_compiles_normalization_fanout_before_routed_support_agents(
    execution_bindings: ProviderConfig,
) -> None:
    definition = routed_starter()
    normalize = WorkflowNode(
        id="node-normalize", type="ticket.normalize", name="Normalize ticket"
    )
    nodes = [*definition.nodes[:1], normalize, *definition.nodes[1:]]
    connections = [
        *definition.connections,
        WorkflowConnection(
            id="trigger-normalize", source="node-0", target="node-normalize"
        ),
        WorkflowConnection(
            id="normalize-triage", source="node-normalize", target="node-1"
        ),
    ]
    published = publish_workflow(
        definition.model_copy(update={"nodes": nodes, "connections": connections})
    )

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
        synthetic_test=True,
    )

    assert plan.normalize_ticket is True
    assert plan.agent_routes[0].support_level == "N1"
    assert plan.node_ids[:5] == (
        "node-0", "node-normalize", "node-1", "node-2", "agent-n1"
    )


def test_compiles_shared_agent_groups_for_four_support_levels(
    execution_bindings: ProviderConfig,
) -> None:
    published = publish_workflow(grouped_routed_starter())

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
        synthetic_test=True,
    )

    assert {route.support_level: route.node_id for route in plan.agent_routes} == {
        "N1": "agent-general",
        "N2": "agent-general",
        "N3": "agent-specialist",
        "N3+": "agent-specialist",
    }
    assert plan.node_ids == (
        "node-0", "node-1", "node-2", "agent-general", "agent-specialist",
        "node-4", "node-5", "node-6",
    )


def test_routed_agents_must_share_the_active_model_and_allowlisted_tool(
    execution_bindings: ProviderConfig,
) -> None:
    definition = routed_starter()
    nodes = [
        node.model_copy(
            update={"config": {**node.config, "provider": "ollama-local"}}
        )
        if node.id == "agent-n3"
        else node
        for node in definition.nodes
    ]
    published = publish_workflow(definition.model_copy(update={"nodes": nodes}))

    with pytest.raises(ExecutionPlanError, match="model binding"):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
            synthetic_test=True,
        )


def test_synthetic_compile_needs_no_live_connector_or_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JSM_BASE_URL", raising=False)
    monkeypatch.delenv("JSM_USER_EMAIL", raising=False)
    monkeypatch.delenv("JSM_API_TOKEN", raising=False)
    monkeypatch.delenv("JSM_SERVICE_DESK_ID", raising=False)
    monkeypatch.delenv("JSM_QUEUE_ID", raising=False)
    monkeypatch.setattr(
        execution_plan,
        "knowledge_status",
        lambda: (_ for _ in ()).throw(AssertionError("live knowledge was checked")),
    )
    provider = ProviderConfig(
        provider="demo", model="Synthetic workflow model", api_key="",
        base_url="", timeout=1, max_calls=24,
    )
    published = publish_workflow(starter())

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=provider,
        synthetic_test=True,
    )

    assert plan.synthetic_test is True


def test_synthetic_sample_can_compile_with_configured_primary_live_model() -> None:
    provider = ProviderConfig(
        provider="openai-compatible",
        model="sample-model",
        api_key="synthetic-test-api-key",
        base_url="https://models.example.test/v1",
        timeout=1,
        max_calls=24,
        external_ticket_consent=True,
        max_calls_per_day=500,
    )
    definition = synthetic_starter()
    nodes = [
        node.model_copy(
            update={
                "config": {
                    **node.config,
                    "provider": provider.provider,
                    "model_ref": f"{provider.provider}:{provider.model}",
                }
            }
        )
        if node.type == "ai.agent"
        else node
        for node in definition.nodes
    ]
    published = publish_workflow(definition.model_copy(update={"nodes": nodes}))

    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=provider,
        synthetic_test=True,
    )

    assert provider.live is True
    assert plan.synthetic_test is True
    assert plan.itsm_provider == "synthetic"
    assert plan.model_ref == f"{provider.provider}:{provider.model}"


def test_synthetic_published_run_exercises_live_model_without_connectors(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import main
    from app import workflow as workflow_runtime
    from app.fixtures import demo_cases
    from app.providers import model_destination_scope
    from app.store import LocalStore

    provider_name = "openai-compatible"
    model_name = "sample-model"
    endpoint = "https://models.example.test/v1"
    scope = model_destination_scope(provider_name, endpoint)
    monkeypatch.setenv("MODEL_PROVIDER", provider_name)
    monkeypatch.setenv("MODEL_NAME", model_name)
    monkeypatch.setenv("MODEL_BASE_URL", endpoint)
    monkeypatch.setenv("MODEL_API_KEY", "synthetic-test-api-key")
    monkeypatch.setenv("MODEL_API_KEY_SCOPE", scope)
    monkeypatch.setenv("ALLOW_EXTERNAL_TICKET_INFERENCE", "true")
    monkeypatch.setenv("MODEL_CONSENT_SCOPE", scope)
    monkeypatch.setenv("MAX_MODEL_CALLS_PER_RUN", "24")
    monkeypatch.setenv("MAX_MODEL_CALLS_PER_DAY", "500")
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "confluence")

    definition = synthetic_starter()
    nodes = [
        node.model_copy(
            update={
                "config": {
                    **node.config,
                    "provider": provider_name,
                    "model_ref": f"{provider_name}:{model_name}",
                }
            }
        )
        if node.type == "ai.agent"
        else node
        for node in definition.nodes
    ]
    definition = definition.model_copy(update={"nodes": nodes})
    registry = WorkflowRegistry(tmp_path / "live-sample-workflow.sqlite3")
    registry.save_draft(definition, expected_revision=None)
    published = registry.publish_draft(definition, expected_revision=1)
    case = demo_cases()[0]
    store = LocalStore(tmp_path / "live-sample-runs.sqlite3")
    store.save_case(case)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {case.id: case})

    def external_access_is_forbidden(*_args, **_kwargs):
        raise AssertionError("Synthetic live-model test attempted connector access")

    monkeypatch.setattr(main, "create_itsm_adapter", external_access_is_forbidden)
    monkeypatch.setattr(workflow_runtime, "retrieve_configured", external_access_is_forbidden)
    model_requests: list[str] = []

    async def fake_generate(
        config, _system, prompt, *, response_format=None,
        reserve_retry=None, on_usage=None,
    ) -> str:
        assert config.provider == provider_name
        assert config.model == model_name
        model_requests.append(prompt)
        if on_usage is not None:
            on_usage(10, 20)
        if response_format is None:
            if prompt.startswith("REQUEST\n"):
                return "1. Confirm the reported symptom and affected scope.\n2. Compare the symptom with the approved support evidence.\n3. Record what remains unknown and the next safe check.\n4. Escalate unresolved access or privacy concerns for human review."
            return "I can help investigate this request. Please confirm whether the issue still occurs and which affected service is involved."
        schema = response_format["json_schema"]
        responses = {
            "support_classification": {
                "category": "Access", "urgency": "normal", "confidence": 0.9, "unknowns": [],
            },
            "support_investigation": {
                "finding": "The report needs a bounded follow-up.", "evidence_ids": [], "unknowns": [],
            },
            "plan_critic_review": {"score": 9, "findings": [], "missing_checks": []},
            "support_verification": {"findings": []},
            "support_specialist_review": {"score": 9, "verdict": "Pass", "findings": []},
        }
        return json.dumps(responses[schema["name"]])

    monkeypatch.setattr(workflow_runtime, "generate", fake_generate)
    request = PublishedWorkflowRunRequest(
        case_id=case.id,
        workflow_version=published.version,
        workflow_content_hash=published.content_hash,
        idempotency_key="synthetic-live-model-run-1",
        execution_mode="synthetic_test",
        candidate_count=1,
    )

    result = asyncio.run(main.start_published_workflow(definition.id, request))

    assert result.execution_mode == "synthetic_test"
    assert result.provider_mode == "live"
    assert result.model_name == model_name
    assert result.model_calls == len(model_requests)
    assert result.model_calls <= 24
    assert result.candidate_count == 1
    assert any(case.title in prompt for prompt in model_requests)
    assert result.status == "awaiting_human"
    assert result.ticket_comment_published is False


def test_explicit_synthetic_bindings_compile_only_in_simulation_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "JSM_BASE_URL",
        "JSM_USER_EMAIL",
        "JSM_API_TOKEN",
        "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    provider = ProviderConfig(
        provider="demo", model="Synthetic workflow model", api_key="",
        base_url="", timeout=1, max_calls=24,
    )
    published = publish_workflow(synthetic_starter())
    plan = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=provider,
        synthetic_test=True,
    )

    assert plan.itsm_provider == "synthetic"
    assert plan.synthetic_test is True

    with pytest.raises(ExecutionPlanError, match="only available for synthetic tests"):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=provider,
        )


def test_rejects_branch_before_execution(execution_bindings: ProviderConfig) -> None:
    published = publish_workflow(starter(extra_edge=True))

    with pytest.raises(ExecutionPlanError, match="linear path"):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
        )


def test_rejects_model_binding_mismatch(execution_bindings: ProviderConfig) -> None:
    published = publish_workflow(starter(model_ref="demo:other-model"))

    with pytest.raises(ExecutionPlanError, match="model binding"):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
        )


def test_binding_fingerprint_changes_with_jira_destination(
    execution_bindings: ProviderConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    published = publish_workflow(starter())
    initial = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )
    monkeypatch.setenv("JSM_BASE_URL", "https://different.atlassian.net")
    changed = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )

    assert initial.bindings_fingerprint != changed.bindings_fingerprint


def test_binding_fingerprint_changes_with_per_run_model_call_limit(
    execution_bindings: ProviderConfig,
) -> None:
    published = publish_workflow(starter())
    initial = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=execution_bindings,
    )
    changed_provider = ProviderConfig(
        provider=execution_bindings.provider,
        model=execution_bindings.model,
        api_key=execution_bindings.api_key,
        base_url=execution_bindings.base_url,
        timeout=execution_bindings.timeout,
        max_calls=execution_bindings.max_calls - 1,
        external_ticket_consent=execution_bindings.external_ticket_consent,
    )
    changed = compile_published_workflow(
        published,
        expected_version=published.version,
        expected_content_hash=published.content_hash,
        provider=changed_provider,
    )

    assert initial.bindings_fingerprint != changed.bindings_fingerprint


def test_rejects_stale_version_hash_or_corrupt_payload(execution_bindings: ProviderConfig) -> None:
    published = publish_workflow(starter())
    with pytest.raises(ExecutionPlanError, match="version changed"):
        compile_published_workflow(
            published,
            expected_version=2,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
        )
    with pytest.raises(ExecutionPlanError, match="hash does not match"):
        compile_published_workflow(
            published,
            expected_version=1,
            expected_content_hash="0" * 64,
            provider=execution_bindings,
        )
    corrupted = PublishedWorkflow(
        workflow_id=published.workflow_id,
        version=published.version,
        content_hash=published.content_hash,
        published_at=published.published_at,
        _payload=published._payload + " ",
    )
    with pytest.raises(ExecutionPlanError, match="integrity check"):
        compile_published_workflow(
            corrupted,
            expected_version=1,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
        )


@pytest.mark.parametrize(
    ("node_index", "config_key", "value", "expected_issue"),
    [
        (5, "required_role", ["Approver"], "Human approval must be assigned"),
        (6, "operation", {"operation": "public_reply"}, "only supported ITSM publish operation"),
    ],
)
def test_compiler_fails_closed_for_malformed_allowlist_values(
    execution_bindings: ProviderConfig,
    node_index: int,
    config_key: str,
    value: object,
    expected_issue: str,
) -> None:
    definition = starter()
    nodes = list(definition.nodes)
    nodes[node_index] = nodes[node_index].model_copy(
        update={"config": {**nodes[node_index].config, config_key: value}}
    )
    definition = definition.model_copy(update={"nodes": nodes, "status": "published"})
    payload = definition.model_dump_json(exclude_none=False)
    published = PublishedWorkflow(
        workflow_id=definition.id,
        version=definition.version,
        content_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        published_at="2026-11-26T00:00:00+00:00",
        _payload=payload,
    )

    with pytest.raises(ExecutionPlanError, match=expected_issue):
        compile_published_workflow(
            published,
            expected_version=published.version,
            expected_content_hash=published.content_hash,
            provider=execution_bindings,
        )


def test_run_endpoint_compiles_snapshot_before_case_lookup(
    tmp_path, monkeypatch: pytest.MonkeyPatch, execution_bindings: ProviderConfig
) -> None:
    from app import main
    from app.store import LocalStore

    registry = WorkflowRegistry(tmp_path / "workflow.sqlite3")
    definition = starter()
    registry.save_draft(definition, expected_revision=None)
    published = registry.publish_draft(definition, expected_revision=1)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", LocalStore(tmp_path / "run-state.sqlite3"))
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", execution_bindings.model)
    request = PublishedWorkflowRunRequest(
        case_id="missing-synthetic-case",
        workflow_version=published.version,
        workflow_content_hash=published.content_hash,
        idempotency_key="synthetic-run-request-1",
    )

    with pytest.raises(HTTPException) as error:
        asyncio.run(main.start_published_workflow(definition.id, request))

    # A successful compile reaches the local case lookup and stops there;
    # the test performs no Jira, knowledge, or model request.
    assert error.value.status_code == 404


def test_synthetic_published_run_uses_only_local_fixture_sources(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import main
    from app import workflow as workflow_runtime
    from app.fixtures import demo_cases
    from app.store import LocalStore

    monkeypatch.delenv("JSM_BASE_URL", raising=False)
    monkeypatch.delenv("JSM_USER_EMAIL", raising=False)
    monkeypatch.delenv("JSM_API_TOKEN", raising=False)
    monkeypatch.delenv("JSM_SERVICE_DESK_ID", raising=False)
    monkeypatch.delenv("JSM_QUEUE_ID", raising=False)
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "confluence")
    registry = WorkflowRegistry(tmp_path / "workflow.sqlite3")
    definition = grouped_routed_starter()
    registry.save_draft(definition, expected_revision=None)
    published = registry.publish_draft(definition, expected_revision=1)
    case = demo_cases()[0]
    store = LocalStore(tmp_path / "run-state.sqlite3")
    store.save_case(case)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {case.id: case})
    def external_access_is_forbidden(*_args, **_kwargs):
        raise AssertionError("Synthetic test attempted external connector access")

    monkeypatch.setattr(main, "create_itsm_adapter", external_access_is_forbidden)
    monkeypatch.setattr(workflow_runtime, "retrieve_configured", external_access_is_forbidden)

    request = PublishedWorkflowRunRequest(
        case_id=case.id,
        workflow_version=published.version,
        workflow_content_hash=published.content_hash,
        idempotency_key="synthetic-published-run-1",
        execution_mode="synthetic_test",
        candidate_count=1,
    )
    result = asyncio.run(main.start_published_workflow(definition.id, request))

    assert result.execution_mode == "synthetic_test"
    assert result.provider_mode == "demo"
    assert result.model_calls == 0
    assert result.evidence
    assert all(item["id"].startswith("KB-") for item in result.evidence)
    assert result.status == "awaiting_human"
    assert result.ticket_comment_published is False
    assert result.support_level == "N2"
    assert result.workflow_node_statuses == {
        "node-0": "completed",
        "node-1": "completed",
        "node-2": "completed",
        "agent-general": "completed",
        "agent-specialist": "skipped",
        "node-4": "completed",
        "node-5": "pending",
        "node-6": "pending",
    }
    node_events = asyncio.run(main.workflow_node_events(result.id))
    latest_by_node = {
        str(event["node_id"]): event
        for event in node_events
        if event["status"] != "pending" or event["reason_code"] is not None
    }
    assert latest_by_node["agent-general"]["status"] == "completed"
    assert latest_by_node["agent-specialist"]["status"] == "skipped"
    assert latest_by_node["node-5"]["reason_code"] == "human_decision_required"
    assert all(
        "draft" not in event and "payload" not in event and "detail" not in event
        for event in node_events
    )
    assert not any(
        event["status"] == "pending" and event["reason_code"] is None
        for event in node_events
    )
    trigger_events = [event for event in node_events if event["node_id"] == "node-0"]
    assert [event["status"] for event in trigger_events] == ["running", "completed"]
    assert trigger_events[0]["sequence"] < trigger_events[1]["sequence"]

    # Exercise the user-facing endpoints as one flow: the graph stops at the
    # human gate, approval does not publish, and the explicit demo action records
    # a simulation without making an external write.
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    event_response = client.get(f"/api/v1/runs/{result.id}/node-events")
    assert event_response.status_code == 200
    decision_response = client.post(
        f"/api/v1/runs/{result.id}/decision",
        json={"decision": "approve", "expected_version": result.approval_version},
    )
    assert decision_response.status_code == 200, decision_response.text
    assert decision_response.json()["status"] == "approved"
    assert decision_response.json()["ticket_comment_published"] is False

    simulation_response = client.post(
        f"/api/workflows/{result.id}/simulate-publication"
    )
    assert simulation_response.status_code == 200
    simulation = simulation_response.json()
    assert simulation["simulated"] is True
    assert simulation["external_write"] is False
    assert isinstance(simulation["event_id"], str) and simulation["event_id"]


def test_concurrent_synthetic_published_runs_stay_local_and_require_review(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main
    from app import workflow as workflow_runtime
    from app.fixtures import demo_cases
    from app.store import LocalStore

    for variable in (
        "JSM_BASE_URL", "JSM_USER_EMAIL", "JSM_API_TOKEN", "JSM_SERVICE_DESK_ID",
        "JSM_QUEUE_ID", "SERVICENOW_INSTANCE_URL", "SERVICENOW_CLIENT_ID",
        "SERVICENOW_CLIENT_SECRET", "SERVICENOW_ASSIGNMENT_GROUP_SYS_ID",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "confluence")

    registry = WorkflowRegistry(tmp_path / "concurrent-workflows.sqlite3")
    definition = starter()
    registry.save_draft(definition, expected_revision=None)
    published = registry.publish_draft(definition, expected_revision=1)
    store = LocalStore(tmp_path / "concurrent-runs.sqlite3")
    cases = [
        demo_cases()[0].model_copy(update={"id": f"LOAD-SYNTH-{index:02d}"})
        for index in range(12)
    ]
    for case in cases:
        store.save_case(case)

    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {case.id: case for case in cases})
    monkeypatch.setattr(main, "RUNS", {})

    def external_access_is_forbidden(*_args, **_kwargs):
        raise AssertionError("Synthetic concurrent run attempted external access")

    monkeypatch.setattr(main, "create_itsm_adapter", external_access_is_forbidden)
    monkeypatch.setattr(
        workflow_runtime, "retrieve_configured", external_access_is_forbidden
    )
    requests = [
        PublishedWorkflowRunRequest(
            case_id=case.id,
            workflow_version=published.version,
            workflow_content_hash=published.content_hash,
            idempotency_key=f"synthetic-load-{index:02d}",
            execution_mode="synthetic_test",
            candidate_count=1,
        )
        for index, case in enumerate(cases)
    ]

    async def run_all():
        return await asyncio.gather(*(
            main.start_published_workflow(definition.id, request)
            for request in requests
        ))

    results = asyncio.run(run_all())

    assert len(results) == 12
    assert {result.case_id for result in results} == {case.id for case in cases}
    assert all(result.status == "awaiting_human" for result in results)
    assert all(result.provider_mode == "demo" for result in results)
    assert all(result.model_calls == 0 for result in results)
    assert all(result.execution_mode == "synthetic_test" for result in results)
    assert all(result.ticket_comment_published is False for result in results)
    assert len(store.load_runs()) == 12


def test_duplicate_synthetic_run_requests_return_one_idempotent_run(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main
    from app import workflow as workflow_runtime
    from app.fixtures import demo_cases
    from app.store import LocalStore

    monkeypatch.delenv("JSM_BASE_URL", raising=False)
    monkeypatch.delenv("JSM_USER_EMAIL", raising=False)
    monkeypatch.delenv("JSM_API_TOKEN", raising=False)
    monkeypatch.delenv("JSM_SERVICE_DESK_ID", raising=False)
    monkeypatch.delenv("JSM_QUEUE_ID", raising=False)
    monkeypatch.setenv("MODEL_PROVIDER", "demo")
    monkeypatch.setenv("MODEL_NAME", "Synthetic workflow model")
    monkeypatch.setenv("KNOWLEDGE_PROVIDER", "confluence")

    registry = WorkflowRegistry(tmp_path / "idempotent-workflows.sqlite3")
    definition = starter()
    registry.save_draft(definition, expected_revision=None)
    published = registry.publish_draft(definition, expected_revision=1)
    store = LocalStore(tmp_path / "idempotent-runs.sqlite3")
    case = demo_cases()[0].model_copy(update={"id": "IDEMPOTENT-SYNTHETIC"})
    store.save_case(case)
    monkeypatch.setattr(main, "configured_workflow_registry", lambda: registry)
    monkeypatch.setattr(main, "STATE_STORE", store)
    monkeypatch.setattr(main, "CASES", {case.id: case})
    monkeypatch.setattr(main, "RUNS", {})

    def external_access_is_forbidden(*_args, **_kwargs):
        raise AssertionError("Synthetic duplicate run attempted external access")

    monkeypatch.setattr(main, "create_itsm_adapter", external_access_is_forbidden)
    monkeypatch.setattr(
        workflow_runtime, "retrieve_configured", external_access_is_forbidden
    )
    original_run = main.run_workflow
    executions = {"count": 0}

    async def count_run(*args, **kwargs):
        executions["count"] += 1
        return await original_run(*args, **kwargs)

    monkeypatch.setattr(main, "run_workflow", count_run)
    request = PublishedWorkflowRunRequest(
        case_id=case.id,
        workflow_version=published.version,
        workflow_content_hash=published.content_hash,
        idempotency_key="synthetic-duplicate-request",
        execution_mode="synthetic_test",
        candidate_count=1,
    )

    async def retry_together():
        return await asyncio.gather(
            main.start_published_workflow(definition.id, request),
            main.start_published_workflow(definition.id, request),
        )

    first, retry = asyncio.run(retry_together())

    assert first.id == retry.id
    assert executions["count"] == 1
    assert len(store.load_runs()) == 1
    events = store.list_run_events(first.id)
    assert sum(event["event_type"] == "workflow.started" for event in events) == 1
    assert first.status == "awaiting_human"
    assert first.ticket_comment_published is False
