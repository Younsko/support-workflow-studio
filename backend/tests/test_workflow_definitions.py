from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.workflow_definitions import (
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
    publish_workflow,
    validate_workflow,
)


def valid_workflow() -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "id": "support-default",
            "name": "Support intake",
            "version": 1,
            "trigger_node_id": "trigger",
            "nodes": [
                {
                    "id": "trigger",
                    "type": "ticket.trigger",
                    "name": "New ticket",
                    "config": {"connection_ref": "jsm-main"},
                },
                {
                    "id": "normalize",
                    "type": "ticket.normalize",
                    "name": "Normalize",
                },
                {
                    "id": "knowledge",
                    "type": "knowledge.search",
                    "name": "Search knowledge",
                    "config": {"source_ref": "kb-main"},
                },
                {
                    "id": "agent",
                    "type": "ai.agent",
                    "name": "Draft response",
                    "config": {
                        "role": "Support analyst",
                        "instructions": "Draft a sourced support response.",
                        "model_ref": "local-model",
                        "allowed_tools": ["knowledge.search"],
                    },
                },
                {
                    "id": "verify",
                    "type": "review.verify",
                    "name": "Verify evidence",
                },
                {
                    "id": "approve",
                    "type": "review.human_approval",
                    "name": "Human approval",
                },
                {
                    "id": "publish",
                    "type": "itsm.publish",
                    "name": "Publish reply",
                    "config": {
                        "connection_ref": "jsm-main",
                        "operation": "public_reply",
                    },
                },
            ],
            "connections": [
                {"id": "e1", "source": "trigger", "target": "normalize"},
                {"id": "e2", "source": "normalize", "target": "knowledge"},
                {"id": "e3", "source": "knowledge", "target": "agent"},
                {"id": "e4", "source": "agent", "target": "verify"},
                {"id": "e5", "source": "verify", "target": "approve"},
                {"id": "e6", "source": "approve", "target": "publish"},
            ],
        }
    )


def test_valid_reference_workflow_has_no_issues() -> None:
    assert validate_workflow(valid_workflow()) == []


def test_duplicate_node_id_is_reported() -> None:
    workflow = valid_workflow()
    duplicate = workflow.nodes[1].model_copy(update={"id": "trigger"})
    workflow = workflow.model_copy(update={"nodes": [*workflow.nodes, duplicate]})

    assert "duplicate_node_id" in {issue.code for issue in validate_workflow(workflow)}


def test_complete_support_level_agent_routing_is_valid_and_requires_every_route() -> None:
    workflow = valid_workflow()
    nodes = [node for node in workflow.nodes if node.type != "ai.agent"]
    agents = [
        {
            "id": f"agent-{level.lower().replace('+', 'plus')}",
            "type": "ai.agent",
            "name": f"{level} support agent",
            "config": {
                "role": f"{level} support specialist",
                "instructions": f"Draft a bounded {level} response from approved guidance.",
                "model_ref": "local-model",
                "allowed_tools": ["knowledge.search"],
            },
        }
        for level in ("N1", "N2", "N3", "N3+")
    ]
    connections = [
        WorkflowConnection(id="e1", source="trigger", target="normalize"),
        WorkflowConnection(id="e2", source="normalize", target="knowledge"),
    ]
    for level, agent in zip(("N1", "N2", "N3", "N3+"), agents, strict=True):
        connections.extend(
            [
                WorkflowConnection(
                    id=f"route-{level}",
                    source="knowledge",
                    target=agent["id"],
                    condition=f"support_level:{level}",
                ),
                WorkflowConnection(
                    id=f"join-{level}",
                    source=agent["id"],
                    target="verify",
                ),
            ]
        )
    connections.extend(
        [
            WorkflowConnection(id="e3", source="verify", target="approve"),
            WorkflowConnection(id="e4", source="approve", target="publish"),
        ]
    )
    routed = workflow.model_copy(
        update={
            "nodes": [*nodes, *[WorkflowNode.model_validate(agent) for agent in agents]],
            "connections": connections,
        }
    )

    assert validate_workflow(routed) == []
    incomplete = routed.model_copy(
        update={
            "connections": [
                edge for edge in routed.connections if edge.condition != "support_level:N3+"
            ]
        }
    )
    assert "incomplete_support_routing" in {
        issue.code for issue in validate_workflow(incomplete)
    }


def test_support_level_condition_is_rejected_on_non_routing_edges() -> None:
    workflow = valid_workflow()
    edges = list(workflow.connections)
    edges[0] = edges[0].model_copy(update={"condition": "support_level:N1"})

    assert "invalid_support_routing" in {
        issue.code for issue in validate_workflow(workflow.model_copy(update={"connections": edges}))
    }


def test_synthetic_ticket_binding_is_limited_to_simulated_publication() -> None:
    definition = valid_workflow()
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

    assert validate_workflow(definition) == []

    nodes[6] = nodes[6].model_copy(
        update={
            "config": {
                "connection_ref": "synthetic-ticket-source",
                "operation": "public_reply",
            }
        }
    )
    issues = validate_workflow(definition.model_copy(update={"nodes": nodes}))
    assert "unsafe_publish_operation" in {issue.code for issue in issues}


def test_dangling_connection_is_reported() -> None:
    workflow = valid_workflow()
    connection = workflow.connections[0].model_copy(
        update={"target": "missing-node"}
    )
    workflow = workflow.model_copy(update={"connections": [connection]})

    assert "dangling_connection" in {issue.code for issue in validate_workflow(workflow)}


def test_cycle_is_reported() -> None:
    workflow = valid_workflow()
    connections = [
        *workflow.connections,
        WorkflowConnection(id="cycle", source="publish", target="trigger"),
    ]
    workflow = workflow.model_copy(update={"connections": connections})

    assert "cycle" in {issue.code for issue in validate_workflow(workflow)}


def test_unknown_node_type_is_reported() -> None:
    workflow = valid_workflow()
    node = workflow.nodes[1].model_copy(update={"type": "arbitrary.python"})
    workflow = workflow.model_copy(
        update={"nodes": [workflow.nodes[0], node, *workflow.nodes[2:]]}
    )

    assert "unknown_node_type" in {issue.code for issue in validate_workflow(workflow)}


def test_sensitive_and_unknown_configuration_fields_are_rejected() -> None:
    workflow = valid_workflow()
    agent = workflow.nodes[3].model_copy(
        update={
            "config": {
                **workflow.nodes[3].config,
                "client_secret": "synthetic-never-a-real-secret",
            }
        }
    )
    workflow = workflow.model_copy(
        update={"nodes": [*workflow.nodes[:3], agent, *workflow.nodes[4:]]}
    )

    codes = {issue.code for issue in validate_workflow(workflow)}
    assert "inline_secret" in codes
    assert "unsupported_node_config" in codes


@pytest.mark.parametrize(
    "instruction",
    [
        "Use gsk_" + "x" * 28,
        "password=synthetic-test-password",
        "-----BEGIN " + "PRIVATE KEY-----",
    ],
)
def test_inline_credentials_in_workflow_text_block_publication(
    instruction: str,
) -> None:
    workflow = valid_workflow()
    agent = workflow.nodes[3].model_copy(
        update={
            "config": {
                **workflow.nodes[3].config,
                "instructions": instruction,
            }
        }
    )
    nodes = list(workflow.nodes)
    nodes[3] = agent
    workflow = workflow.model_copy(update={"nodes": nodes})

    issues = validate_workflow(workflow)
    assert "inline_secret" in {issue.code for issue in issues}
    assert all(instruction not in issue.message for issue in issues)
    with pytest.raises(ValueError, match="inline_secret"):
        publish_workflow(workflow)


@pytest.mark.parametrize("tool", ["shell.run", "ticket.read"])
def test_agent_tool_permissions_reject_unsupported_tools(tool: str) -> None:
    workflow = valid_workflow()
    agent = workflow.nodes[3].model_copy(
        update={"config": {**workflow.nodes[3].config, "allowed_tools": [tool]}}
    )
    workflow = workflow.model_copy(
        update={"nodes": [*workflow.nodes[:3], agent, *workflow.nodes[4:]]}
    )

    assert "unsupported_agent_tool" in {issue.code for issue in validate_workflow(workflow)}
    with pytest.raises(ValueError, match="unsupported_agent_tool"):
        publish_workflow(workflow)


@pytest.mark.parametrize(
    ("config_key", "value", "expected_issue"),
    [
        ("role", "x" * 81, "invalid_agent_role"),
        ("role", "   ", "invalid_agent_role"),
        ("instructions", "x" * 241, "invalid_agent_instructions"),
        ("instructions", "   ", "invalid_agent_instructions"),
        ("model_ref", "m" * 201, "invalid_agent_model_ref"),
        ("provider", "arbitrary-code", "unsupported_agent_provider"),
    ],
)
def test_agent_configuration_bounds_are_enforced_before_publication(
    config_key: str, value: str, expected_issue: str
) -> None:
    workflow = valid_workflow()
    agent = workflow.nodes[3].model_copy(
        update={
            "config": {
                **workflow.nodes[3].config,
                config_key: value,
            }
        }
    )
    nodes = list(workflow.nodes)
    nodes[3] = agent
    workflow = workflow.model_copy(update={"nodes": nodes})

    issues = validate_workflow(workflow)
    assert expected_issue in {issue.code for issue in issues}
    assert all(value not in issue.message for issue in issues)
    with pytest.raises(ValueError, match=expected_issue):
        publish_workflow(workflow)


@pytest.mark.parametrize(
    ("node_index", "config_key", "value", "expected_issue"),
    [
        (5, "required_role", ["Approver"], "invalid_approval_role"),
        (5, "required_role", {"role": "Approver"}, "invalid_approval_role"),
        (6, "operation", ["public_reply"], "unsafe_publish_operation"),
        (6, "operation", {"operation": "public_reply"}, "unsafe_publish_operation"),
    ],
)
def test_unhashable_allowlist_values_return_validation_issues(
    node_index: int,
    config_key: str,
    value: object,
    expected_issue: str,
) -> None:
    workflow = valid_workflow()
    node = workflow.nodes[node_index].model_copy(
        update={"config": {**workflow.nodes[node_index].config, config_key: value}}
    )
    nodes = list(workflow.nodes)
    nodes[node_index] = node
    workflow = workflow.model_copy(update={"nodes": nodes})

    assert expected_issue in {issue.code for issue in validate_workflow(workflow)}


def test_publish_freezes_a_snapshot_and_fork_advances_version() -> None:
    draft = valid_workflow()
    published = publish_workflow(
        draft, published_at=datetime(2026, 11, 22, tzinfo=UTC)
    )
    expected_hash = published.content_hash

    draft.name = "Renamed draft"
    fresh_snapshot = published.definition()
    fresh_snapshot.name = "Mutated copy"
    fork = published.fork_as_draft()

    assert published.content_hash == expected_hash
    assert published.definition().name == "Support intake"
    assert published.definition().status == "published"
    assert fork.name == "Support intake"
    assert fork.version == 2
    assert fork.status == "draft"


def test_publish_rejects_a_route_that_bypasses_human_approval() -> None:
    workflow = valid_workflow()
    connections = [
        *workflow.connections,
        WorkflowConnection(id="bypass", source="verify", target="publish"),
    ]
    workflow = workflow.model_copy(update={"connections": connections})

    with pytest.raises(ValueError, match="approval_bypass"):
        publish_workflow(workflow)


def test_workflow_rejects_a_route_that_bypasses_independent_verification() -> None:
    workflow = valid_workflow()
    connections = [
        *workflow.connections,
        WorkflowConnection(id="skip-verifier", source="agent", target="approve"),
    ]
    workflow = workflow.model_copy(update={"connections": connections})

    assert "verifier_bypass" in {issue.code for issue in validate_workflow(workflow)}


def test_workflow_rejects_multiple_human_approval_checkpoints() -> None:
    workflow = valid_workflow()
    extra_approval = WorkflowNode(
        id="approve-extra",
        type="review.human_approval",
        name="Second approval",
    )
    workflow = workflow.model_copy(update={
        "nodes": [*workflow.nodes, extra_approval],
        "connections": [
            *workflow.connections,
            WorkflowConnection(id="e7", source="verify", target="approve-extra"),
        ],
    })

    assert "multiple_human_approval_nodes" in {
        issue.code for issue in validate_workflow(workflow)
    }


def test_workflow_rejects_multiple_external_publication_checkpoints() -> None:
    workflow = valid_workflow()
    extra_publish = WorkflowNode(
        id="publish-extra",
        type="itsm.publish",
        name="Second publication",
        config={"connection_ref": "jsm-main", "operation": "public_reply"},
    )
    workflow = workflow.model_copy(update={
        "nodes": [*workflow.nodes, extra_publish],
        "connections": [
            *workflow.connections,
            WorkflowConnection(id="e7", source="approve", target="publish-extra"),
        ],
    })

    assert "multiple_publish_nodes" in {
        issue.code for issue in validate_workflow(workflow)
    }
