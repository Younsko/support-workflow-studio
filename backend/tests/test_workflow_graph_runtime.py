from __future__ import annotations

from collections.abc import Mapping

import pytest
from app.workflow_definitions import (
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
)
from app.workflow_graph_runtime import (
    NodeLifecycleEvent,
    NodeStatus,
    WorkflowGraphError,
    WorkflowNodeExecutionError,
    WorkflowNodeHandlerRegistry,
    WorkflowNodeOutputTooLarge,
    execute_workflow_graph,
)


def _node(node_id: str, node_type: str) -> WorkflowNode:
    config: dict[str, object] = {}
    if node_type == "ticket.trigger":
        config = {"connection_ref": "synthetic-ticket-source"}
    elif node_type == "knowledge.search":
        config = {"source_ref": "synthetic-approved-knowledge"}
    elif node_type == "ai.agent":
        config = {
            "role": "Support analyst",
            "instructions": "Draft from approved evidence only.",
            "provider": "demo",
            "model_ref": "demo:Synthetic workflow model",
            "allowed_tools": ["knowledge.search"],
        }
    elif node_type == "itsm.publish":
        config = {
            "connection_ref": "synthetic-ticket-source",
            "operation": "simulate_only",
        }
    return WorkflowNode(id=node_id, type=node_type, name=node_id, config=config)


def _linear_definition() -> WorkflowDefinition:
    types = [
        "ticket.trigger",
        "support.triage",
        "knowledge.search",
        "ai.agent",
        "review.verify",
        "review.human_approval",
        "itsm.publish",
    ]
    nodes = [_node(f"node-{index}", node_type) for index, node_type in enumerate(types)]
    return WorkflowDefinition(
        id="linear-support",
        name="Linear support",
        version=1,
        status="published",
        trigger_node_id=nodes[0].id,
        nodes=nodes,
        connections=[
            WorkflowConnection(
                id=f"edge-{index}", source=nodes[index].id, target=nodes[index + 1].id
            )
            for index in range(len(nodes) - 1)
        ],
    )


def _routed_definition() -> WorkflowDefinition:
    prefix = [
        _node("trigger", "ticket.trigger"),
        _node("triage", "support.triage"),
        _node("knowledge", "knowledge.search"),
    ]
    agent_nodes = [_node(f"agent-{level.lower().replace('+', 'plus')}", "ai.agent") for level in ("N1", "N2", "N3", "N3+")]
    suffix = [
        _node("verify", "review.verify"),
        _node("approval", "review.human_approval"),
        _node("publish", "itsm.publish"),
    ]
    nodes = [*prefix, *agent_nodes, *suffix]
    connections = [
        WorkflowConnection(id="prefix-1", source="trigger", target="triage"),
        WorkflowConnection(id="prefix-2", source="triage", target="knowledge"),
    ]
    for level, agent in zip(("N1", "N2", "N3", "N3+"), agent_nodes, strict=True):
        connections.append(
            WorkflowConnection(
                id=f"route-{level}",
                source="knowledge",
                target=agent.id,
                condition=f"support_level:{level}",
            )
        )
        connections.append(
            WorkflowConnection(id=f"join-{level}", source=agent.id, target="verify")
        )
    connections.extend(
        [
            WorkflowConnection(id="suffix-1", source="verify", target="approval"),
            WorkflowConnection(id="suffix-2", source="approval", target="publish"),
        ]
    )
    return WorkflowDefinition(
        id="routed-support",
        name="Routed support",
        version=1,
        status="published",
        trigger_node_id="trigger",
        nodes=nodes,
        connections=connections,
    )
    connections = [
        WorkflowConnection(id="prefix-1", source="trigger", target="triage"),
        WorkflowConnection(id="prefix-2", source="triage", target="knowledge"),
    ]
    for level, agent in zip(("N1", "N2", "N3", "N3+"), agent_nodes, strict=True):
        connections.append(
            WorkflowConnection(
                id=f"route-{level}",
                source="knowledge",
                target=agent.id,
                condition=f"support_level:{level}",
            )
        )
        connections.append(
            WorkflowConnection(id=f"join-{level}", source=agent.id, target="verify")
        )
    connections.extend(
        [
            WorkflowConnection(id="suffix-1", source="verify", target="approval"),
            WorkflowConnection(id="suffix-2", source="approval", target="publish"),
        ]
    )


def _fanout_definition() -> WorkflowDefinition:
    nodes = [
        _node("trigger", "ticket.trigger"),
        _node("normalize", "ticket.normalize"),
        _node("triage", "support.triage"),
        _node("knowledge", "knowledge.search"),
        _node("agent", "ai.agent"),
        _node("verify", "review.verify"),
        _node("approval", "review.human_approval"),
        _node("publish", "itsm.publish"),
    ]
    edges = [
        ("trigger-normalize", "trigger", "normalize"),
        ("trigger-triage", "trigger", "triage"),
        ("normalize-triage", "normalize", "triage"),
        ("triage-knowledge", "triage", "knowledge"),
        ("knowledge-agent", "knowledge", "agent"),
        ("agent-verify", "agent", "verify"),
        ("verify-approval", "verify", "approval"),
        ("approval-publish", "approval", "publish"),
    ]
    return WorkflowDefinition(
        id="fanout-support",
        name="Fan-out support",
        version=1,
        status="published",
        trigger_node_id="trigger",
        nodes=nodes,
        connections=[
            WorkflowConnection(id=edge_id, source=source, target=target)
            for edge_id, source, target in edges
        ],
    )
def _handlers(called: list[str] | None = None, *, route_level: str = "N1"):
    def handle(node: WorkflowNode, context: Mapping[str, object]) -> dict[str, object]:
        if called is not None:
            called.append(node.id)
        output: dict[str, object] = {
            "node": node.id,
            "parents": context["active_parent_ids"],
        }
        if node.type == "support.triage":
            # This closure models an application-owned deterministic classifier.
            output["support_level"] = route_level
        return output

    return WorkflowNodeHandlerRegistry(
        {
            node_type: handle
            for node_type in (
                "ticket.trigger",
                "ticket.normalize",
                "support.triage",
                "knowledge.search",
                "ai.agent",
                "review.verify",
                "review.human_approval",
                "itsm.publish",
            )
        }
    )


@pytest.mark.asyncio
async def test_executes_linear_graph_in_stable_topological_order() -> None:
    calls: list[str] = []
    result = await execute_workflow_graph(
        _linear_definition(), handlers=_handlers(calls), inputs={"case_id": "SUP-1"}
    )

    assert result.executed_node_ids == tuple(f"node-{index}" for index in range(5))
    assert result.skipped_node_ids == ()
    assert result.pending_node_ids == ("node-5", "node-6")
    assert result.awaiting_human_action is True
    assert calls == list(result.executed_node_ids)
    assert "node-5" not in calls and "node-6" not in calls
    assert result.outputs["node-3"]["parents"] == ("node-2",)


@pytest.mark.asyncio
async def test_fanout_join_waits_for_every_selected_parent_then_runs_once() -> None:
    result = await execute_workflow_graph(
        _fanout_definition(), handlers=_handlers(), inputs={"case_id": "SUP-1"}
    )

    assert result.executed_node_ids == (
        "trigger",
        "normalize",
        "triage",
        "knowledge",
        "agent",
        "verify",
    )
    assert set(result.outputs["triage"]["parents"]) == {"trigger", "normalize"}
    assert result.executed_node_ids.count("triage") == 1
    assert result.pending_node_ids == ("approval", "publish")
    assert result.awaiting_human_action is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("support_level", "expected_agent"),
    [
        ("N1", "agent-n1"),
        ("N2", "agent-n2"),
        ("N3", "agent-n3"),
        ("N3+", "agent-n3plus"),
    ],
)
async def test_routes_only_the_trusted_support_level_and_joins_once(
    support_level: str, expected_agent: str
) -> None:
    events: list[NodeLifecycleEvent] = []
    calls: list[str] = []
    result = await execute_workflow_graph(
        _routed_definition(),
        handlers=_handlers(calls, route_level=support_level),
        # A caller-supplied support_level cannot override the trusted triage handler.
        inputs={"case_id": "SUP-1", "support_level": "N3+" if support_level == "N1" else "N1"},
        on_lifecycle=events.append,
    )

    assert result.executed_node_ids == (
        "trigger",
        "triage",
        "knowledge",
        expected_agent,
        "verify",
    )
    assert result.pending_node_ids == ("approval", "publish")
    assert result.awaiting_human_action is True
    assert "approval" not in calls and "publish" not in calls
    assert result.skipped_node_ids == tuple(
        agent_id
        for agent_id in ("agent-n1", "agent-n2", "agent-n3", "agent-n3plus")
        if agent_id != expected_agent
    )
    assert result.outputs["verify"]["parents"] == (expected_agent,)
    for node_id in result.skipped_node_ids:
        assert any(
            event.node_id == node_id and event.status is NodeStatus.SKIPPED
            for event in events
        )


@pytest.mark.asyncio
async def test_emits_content_free_bounded_output_metadata_and_all_lifecycle_states() -> None:
    events: list[NodeLifecycleEvent] = []
    result = await execute_workflow_graph(
        _linear_definition(),
        handlers=_handlers(),
        inputs={"private_case_text": "private"},
        on_lifecycle=events.append,
    )

    trigger_events = [event for event in events if event.node_id == "node-0"]
    assert [event.status for event in trigger_events] == [
        NodeStatus.PENDING,
        NodeStatus.RUNNING,
        NodeStatus.COMPLETED,
    ]
    completed = trigger_events[-1]
    assert completed.output is not None
    assert completed.output.size_bytes < 16 * 1024
    assert completed.output.sha256
    assert completed.output.field_names == ("node", "parents")
    assert "private" not in repr(events)
    assert "private" not in repr(result.outputs)


@pytest.mark.asyncio
async def test_rejects_graph_cycles_and_dangling_connections_before_handlers_run() -> None:
    definition = _linear_definition()
    cycle = definition.model_copy(
        update={
            "connections": [
                *definition.connections,
                WorkflowConnection(id="cycle", source="node-6", target="node-0"),
            ]
        }
    )
    calls: list[str] = []
    with pytest.raises(WorkflowGraphError, match="invalid"):
        await execute_workflow_graph(cycle, handlers=_handlers(calls), inputs={})
    assert calls == []


@pytest.mark.asyncio
async def test_rejects_duplicate_ids_and_unknown_types_before_handlers_run() -> None:
    definition = _linear_definition()
    calls: list[str] = []
    duplicate_node = definition.model_copy(
        update={"nodes": [*definition.nodes, definition.nodes[0]]}
    )
    with pytest.raises(WorkflowGraphError, match="duplicate_node_id"):
        await execute_workflow_graph(duplicate_node, handlers=_handlers(calls), inputs={})

    duplicate_edge = definition.model_copy(
        update={"connections": [*definition.connections, definition.connections[0]]}
    )
    with pytest.raises(WorkflowGraphError, match="duplicate_connection_id"):
        await execute_workflow_graph(duplicate_edge, handlers=_handlers(calls), inputs={})

    unknown_type = definition.model_copy(
        update={
            "nodes": [
                node.model_copy(update={"type": "support.untrusted"})
                if node.id == "node-1"
                else node
                for node in definition.nodes
            ]
        }
    )
    with pytest.raises(WorkflowGraphError, match="unknown_node_type"):
        await execute_workflow_graph(unknown_type, handlers=_handlers(calls), inputs={})
    assert calls == []

    dangling = definition.model_copy(
        update={
            "connections": [
                *definition.connections,
                WorkflowConnection(id="dangling", source="missing", target="node-1"),
            ]
        }
    )
    with pytest.raises(WorkflowGraphError, match="invalid"):
        await execute_workflow_graph(dangling, handlers=_handlers(calls), inputs={})
    assert calls == []


@pytest.mark.asyncio
async def test_fails_closed_when_a_supported_node_has_no_registered_handler() -> None:
    registry = WorkflowNodeHandlerRegistry(
        {
            "ticket.trigger": lambda _node, _context: {},
        }
    )
    events: list[NodeLifecycleEvent] = []

    with pytest.raises(WorkflowGraphError, match="No trusted handler"):
        await execute_workflow_graph(
            _linear_definition(),
            handlers=registry,
            inputs={},
            on_lifecycle=events.append,
        )
    assert events == []


@pytest.mark.asyncio
async def test_handler_failure_skips_downstream_nodes_without_exposing_error_details() -> None:
    called: list[str] = []

    def fail_knowledge(node: WorkflowNode, _context: Mapping[str, object]):
        called.append(node.id)
        raise RuntimeError("provider credential should never appear")

    base = _handlers(called)
    registry = WorkflowNodeHandlerRegistry(
        {
            node_type: fail_knowledge if node_type == "knowledge.search" else base.get(node_type)
            for node_type in (
                "ticket.trigger",
                "support.triage",
                "knowledge.search",
                "ai.agent",
                "review.verify",
                "review.human_approval",
                "itsm.publish",
            )
        }
    )
    events: list[NodeLifecycleEvent] = []

    with pytest.raises(WorkflowNodeExecutionError) as caught:
        await execute_workflow_graph(
            _linear_definition(),
            handlers=registry,
            inputs={},
            on_lifecycle=events.append,
        )

    assert "credential" not in str(caught.value)
    assert called == ["node-0", "node-1", "node-2"]
    assert any(event.node_id == "node-2" and event.status is NodeStatus.FAILED for event in events)
    assert all(
        any(event.node_id == node_id and event.status is NodeStatus.SKIPPED for event in events)
        for node_id in ("node-3", "node-4", "node-5", "node-6")
    )


@pytest.mark.asyncio
async def test_enforces_per_node_output_limit_and_skips_every_downstream_node() -> None:
    events: list[NodeLifecycleEvent] = []
    registry = _handlers()
    registry = WorkflowNodeHandlerRegistry(
        {
            "ticket.trigger": lambda _node, _context: {"ticket": "x" * 200},
            **{
                node_type: registry.get(node_type)
                for node_type in (
                    "support.triage",
                    "knowledge.search",
                    "ai.agent",
                    "review.verify",
                    "review.human_approval",
                    "itsm.publish",
                )
            },
        }
    )
    with pytest.raises(WorkflowNodeOutputTooLarge):
        await execute_workflow_graph(
            _linear_definition(),
            handlers=registry,
            inputs={},
            on_lifecycle=events.append,
            max_node_output_bytes=64,
            max_run_output_bytes=256,
        )
    assert any(
        event.node_id == "node-0" and event.status is NodeStatus.RUNNING
        for event in events
    )
    assert any(event.node_id == "node-0" and event.status is NodeStatus.FAILED for event in events)
    assert any(event.node_id == "node-1" and event.status is NodeStatus.SKIPPED for event in events)


@pytest.mark.asyncio
async def test_requires_trusted_support_level_before_running_conditional_graph() -> None:
    calls: list[str] = []
    base = _handlers(calls)
    registry_handlers = {
        node_type: base.get(node_type)
        for node_type in (
            "ticket.trigger",
            "support.triage",
            "knowledge.search",
            "ai.agent",
            "review.verify",
        )
    }
    registry_handlers["support.triage"] = lambda _node, _context: {"missing": "route"}
    registry = WorkflowNodeHandlerRegistry(registry_handlers)
    with pytest.raises(WorkflowNodeExecutionError):
        await execute_workflow_graph(
            _routed_definition(), handlers=registry, inputs={}
        )
    assert calls == ["trigger"]
