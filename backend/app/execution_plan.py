"""Fail-closed compiler for the one workflow topology currently executable.

Published graph definitions are not interpreted as arbitrary programs. This
compiler binds an immutable snapshot to the local connector/model setup and
rejects every topology or capability the runtime does not implement.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from itertools import pairwise

from .itsm import JiraConfig
from .knowledge import knowledge_status
from .providers import ProviderConfig
from .servicenow import ServiceNowConfig, ServiceNowConfigurationError
from .workflow_definitions import (
    SYNTHETIC_KNOWLEDGE_SOURCE_REF,
    SYNTHETIC_TICKET_CONNECTION_REF,
    PublishedWorkflow,
    WorkflowDefinition,
    validate_workflow,
)


class ExecutionPlanError(ValueError):
    """The published graph cannot be represented by the current runtime."""


def validate_execution_topology(definition: WorkflowDefinition) -> str | None:
    """Return a user-facing reason when the current runner cannot execute a graph.

    Keep this structural check independent of connector credentials and model
    configuration so draft validation can report the runtime boundary early.
    """
    topology, issue = _supported_starter_topology(definition)
    del topology
    return issue


SUPPORT_LEVEL_ORDER = ("N1", "N2", "N3", "N3+")


@dataclass(frozen=True, slots=True)
class CompiledTopology:
    node_ids: tuple[str, ...]
    agent_routes: tuple[tuple[str, str], ...] = ()


def _supported_starter_topology(
    definition: WorkflowDefinition,
) -> tuple[CompiledTopology | None, str | None]:
    """Compile a supported support flow from graph edges, never list order.

    V1 supports the linear starter graph and explicit support-level routes
    after knowledge retrieval. Multiple support levels may share an agent
    node. Every distinct route rejoins at verification, then passes the same
    approval and publication gates.
    """
    nodes_by_type: dict[str, list[str]] = {}
    for node in definition.nodes:
        nodes_by_type.setdefault(node.type, []).append(node.id)
    base_types = tuple(node_type for node_type in SUPPORTED_TYPES if node_type != "ai.agent")
    allowed_types = set(base_types) | {"ticket.normalize", "ai.agent"}
    if (
        not set(base_types).issubset(nodes_by_type)
        or not set(nodes_by_type).issubset(allowed_types)
        or any(
            len(node_ids) != 1
            for node_type, node_ids in nodes_by_type.items()
            if node_type != "ai.agent"
        )
        or not 1 <= len(nodes_by_type.get("ai.agent", [])) <= len(SUPPORT_LEVEL_ORDER)
    ):
        return None, (
            "The current runner supports the starter flow with one shared agent or N1/N2/N3/N3+ routes that may share agent nodes."
        )

    node_id_by_type = {
        node_type: node_ids[0]
        for node_type, node_ids in nodes_by_type.items()
        if node_type != "ai.agent"
    }
    if definition.trigger_node_id != node_id_by_type["ticket.trigger"]:
        return None, "The current runner requires the ticket trigger as the workflow entry."

    agent_ids = nodes_by_type["ai.agent"]
    prefix_types = (
        "ticket.trigger",
        *(("ticket.normalize",) if "ticket.normalize" in node_id_by_type else ()),
        "support.triage",
        "knowledge.search",
    )
    suffix_types = ("review.verify", "review.human_approval", "itsm.publish")
    prefix_ids = tuple(node_id_by_type[node_type] for node_type in prefix_types)
    suffix_ids = tuple(node_id_by_type[node_type] for node_type in suffix_types)

    if len(agent_ids) == 1 and not any(
        edge.condition is not None for edge in definition.connections
    ):
        expected_ids = (*prefix_ids, agent_ids[0], *suffix_ids)
        sequential_edges = {
            (source, target, None) for source, target in pairwise(expected_ids)
        }
        expected_edge_options = [sequential_edges]
        if "ticket.normalize" in node_id_by_type:
            trigger_id = node_id_by_type["ticket.trigger"]
            triage_id = node_id_by_type["support.triage"]
            expected_edge_options.append(
                {*sequential_edges, (trigger_id, triage_id, None)}
            )
        actual_edges = {
            (edge.source, edge.target, edge.condition) for edge in definition.connections
        }
        if (
            len(actual_edges) != len(definition.connections)
            or actual_edges not in expected_edge_options
        ):
            return None, "The current runner executes one linear path or a complete support-level agent route."
        return CompiledTopology(tuple(expected_ids)), None

    condition_by_level = {f"support_level:{level}": level for level in SUPPORT_LEVEL_ORDER}
    route_connections = [
        edge for edge in definition.connections if edge.condition is not None
    ]
    routes_by_level: dict[str, str] = {}
    for edge in route_connections:
        level = condition_by_level.get(edge.condition or "")
        if (
            level is None
            or edge.source != node_id_by_type["knowledge.search"]
            or edge.target not in agent_ids
            or level in routes_by_level
        ):
            return None, (
                "The current runner requires one N1/N2/N3/N3+ route from knowledge search to an agent."
            )
        routes_by_level[level] = edge.target
    if (
        set(routes_by_level) != set(SUPPORT_LEVEL_ORDER)
        or set(routes_by_level.values()) != set(agent_ids)
    ):
        return None, "The current runner requires one route for each N1, N2, N3, and N3+ level; routes may share agent nodes."

    verifier_id = node_id_by_type["review.verify"]
    expected_edges = {
        (source, target, None) for source, target in pairwise(prefix_ids)
    }
    expected_edges.update(
        (node_id, verifier_id, None) for node_id in set(routes_by_level.values())
    )
    expected_edges.update(
        (source, target, None) for source, target in pairwise(suffix_ids)
    )
    expected_edges.update(
        (
            node_id_by_type["knowledge.search"],
            routes_by_level[level],
            f"support_level:{level}",
        )
        for level in SUPPORT_LEVEL_ORDER
    )
    actual_edges = {
        (edge.source, edge.target, edge.condition) for edge in definition.connections
    }
    expected_edge_options = [expected_edges]
    if "ticket.normalize" in node_id_by_type:
        expected_edge_options.append(
            {
                *expected_edges,
                (node_id_by_type["ticket.trigger"], node_id_by_type["support.triage"], None),
            }
        )
    if (
        len(actual_edges) != len(definition.connections)
        or actual_edges not in expected_edge_options
    ):
        return None, (
            "The support-level route must branch after knowledge search and rejoin at the shared verifier."
        )
    ordered_agents = tuple(dict.fromkeys(routes_by_level[level] for level in SUPPORT_LEVEL_ORDER))
    route_nodes = tuple((level, routes_by_level[level]) for level in SUPPORT_LEVEL_ORDER)
    return CompiledTopology((*prefix_ids, *ordered_agents, *suffix_ids), route_nodes), None


SUPPORTED_TYPES = (
    "ticket.trigger",
    "support.triage",
    "knowledge.search",
    "ai.agent",
    "review.verify",
    "review.human_approval",
    "itsm.publish",
)


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    workflow_id: str
    version: int
    content_hash: str
    node_ids: tuple[str, ...]
    itsm_provider: str
    agent_role: str
    agent_instructions: str
    model_ref: str
    agent_profile_ref: str
    approval_role: str
    normalize_ticket: bool
    bindings_fingerprint: str
    synthetic_test: bool = False
    agent_routes: tuple[AgentRoute, ...] = ()
    agent_model_profiles: tuple[tuple[str, ProviderConfig], ...] = ()


@dataclass(frozen=True, slots=True)
class AgentRoute:
    support_level: str
    node_id: str
    role: str
    instructions: str
    model_profile_ref: str


def compile_published_workflow(
    published: PublishedWorkflow,
    *,
    expected_version: int,
    expected_content_hash: str,
    provider: ProviderConfig,
    synthetic_test: bool = False,
) -> ExecutionPlan:
    """Compile only the exact supported support-response topologies.

    This function is pure with respect to external services: callers can and
    should run it before acquiring data from Jira, knowledge, or a model.
    """
    if published.version != expected_version:
        raise ExecutionPlanError("Published workflow version changed; reload before running.")
    if published.content_hash != expected_content_hash:
        raise ExecutionPlanError("Published workflow hash does not match the selected version.")
    actual_hash = hashlib.sha256(published._payload.encode("utf-8")).hexdigest()
    if actual_hash != published.content_hash:
        raise ExecutionPlanError("Published workflow snapshot failed its integrity check.")

    definition = published.definition()
    if (
        definition.id != published.workflow_id
        or definition.version != published.version
        or definition.status != "published"
    ):
        raise ExecutionPlanError("Published workflow identity is inconsistent.")
    issues = validate_workflow(definition)
    if issues:
        raise ExecutionPlanError("Published workflow is invalid: " + "; ".join(i.message for i in issues))

    topology, topology_issue = _supported_starter_topology(definition)
    if topology_issue:
        raise ExecutionPlanError(topology_issue)
    assert topology is not None

    nodes = {
        node.type: node
        for node in definition.nodes
        if node.type != "ai.agent"
    }
    agents_by_id = {
        node.id: node for node in definition.nodes if node.type == "ai.agent"
    }
    if synthetic_test and not provider.live and provider.provider != "demo":
        raise ExecutionPlanError(
            "Synthetic workflow tests require the Demo provider or a configured live model provider."
        )
    trigger_connection = nodes["ticket.trigger"].config.get("connection_ref")
    publish_connection = nodes["itsm.publish"].config.get("connection_ref")
    operation = nodes["itsm.publish"].config.get("operation")
    if trigger_connection != publish_connection:
        raise ExecutionPlanError("Workflow trigger and final action must use the same ITSM connection.")
    if trigger_connection == SYNTHETIC_TICKET_CONNECTION_REF:
        if not synthetic_test:
            raise ExecutionPlanError(
                "Synthetic ticket connections are only available for synthetic tests."
            )
        if operation != "simulate_only":
            raise ExecutionPlanError(
                "Synthetic ticket connections only support simulated publication."
            )
        itsm_provider = "synthetic"
        itsm_binding = {"mode": "synthetic-fixture-v1"}
    elif trigger_connection == "jira-service-management":
        jira = JiraConfig.from_env()
        if not synthetic_test and not jira.configured:
            raise ExecutionPlanError("Configure Jira Service Management before publishing workflow runs.")
        if operation != "public_reply":
            raise ExecutionPlanError("The Jira final action must be an explicit public reply after human approval.")
        itsm_provider = "jira-service-management"
        itsm_binding = {"provider": itsm_provider, "base_url": jira.base_url, "service_desk_id": jira.service_desk_id, "queue_id": jira.queue_id}
    elif trigger_connection == "servicenow":
        if synthetic_test:
            raise ExecutionPlanError("Synthetic workflow tests are not bound to a live ServiceNow connection.")
        service_now = ServiceNowConfig.from_env()
        try:
            service_now.validate()
        except ServiceNowConfigurationError as exc:
            raise ExecutionPlanError("Configure and validate the ServiceNow connection before publishing workflow runs.") from exc
        if os.getenv("SERVICENOW_CLIENT_SECRET_SCOPE", "") != service_now.credential_scope:
            raise ExecutionPlanError("The saved ServiceNow credential is not bound to this instance and OAuth client.")
        if operation != "approval_only":
            raise ExecutionPlanError("ServiceNow workflows are draft-only; external updates are not enabled.")
        itsm_provider = "servicenow"
        itsm_binding = {
            "provider": itsm_provider,
            "base_url": service_now.base_url,
            "client_id": service_now.client_id,
            "assignment_group_sys_id": service_now.assignment_group_sys_id,
            "incident_table": service_now.incident_table,
            "oauth_scope": service_now.oauth_scope,
        }
    else:
        raise ExecutionPlanError("Choose a configured, supported ITSM connection for this workflow.")
    if synthetic_test and trigger_connection not in {
        "jira-service-management",
        SYNTHETIC_TICKET_CONNECTION_REF,
    }:
        raise ExecutionPlanError("Synthetic workflow tests must use the local synthetic ticket connection.")

    knowledge = knowledge_status() if not synthetic_test else {"mode": "synthetic", "available": True}
    expected_source = {
        "local": "local-approved-knowledge",
        "confluence": "confluence-approved-knowledge",
    }.get(str(knowledge.get("mode")))
    if synthetic_test:
        if nodes["knowledge.search"].config.get("source_ref") not in {
            "local-approved-knowledge",
            "confluence-approved-knowledge",
            SYNTHETIC_KNOWLEDGE_SOURCE_REF,
        }:
            raise ExecutionPlanError("Workflow knowledge reference is unsupported for a synthetic test.")
    elif not knowledge.get("available") or not expected_source:
        raise ExecutionPlanError("Configure an available approved knowledge source before running.")
    elif nodes["knowledge.search"].config.get("source_ref") != expected_source:
        raise ExecutionPlanError("Workflow knowledge source does not match the configured source.")

    expected_model_ref = f"{provider.provider}:{provider.model}"
    if not provider.live and provider.provider != "demo":
        raise ExecutionPlanError("The selected model provider is not ready for workflow execution.")
    configured_profiles: dict[str, ProviderConfig] = {"primary": provider}
    for profile_ref, profile in (
        ("council", ProviderConfig.council_profile()),
        ("judge", ProviderConfig.judge_profile()),
    ):
        if profile is not None:
            configured_profiles[profile_ref] = profile

    def resolve_agent(agent: dict[str, object]) -> tuple[str, str]:
        model_ref = agent.get("model_ref")
        # Preserve published drafts created before profile references existed.
        profile_ref = "primary" if model_ref == expected_model_ref else model_ref
        if not isinstance(profile_ref, str) or profile_ref not in configured_profiles:
            raise ExecutionPlanError("Workflow model binding references a profile that is not configured on this runner.")
        if synthetic_test and profile_ref != "primary":
            raise ExecutionPlanError(
                "Synthetic workflow tests may use only the configured primary model profile."
            )
        selected_profile = configured_profiles[profile_ref]
        if agent.get("provider") != selected_profile.provider:
            raise ExecutionPlanError("Workflow model binding does not match its configured profile.")
        if profile_ref != "primary" and not selected_profile.live:
            raise ExecutionPlanError("The workflow agent model profile is not ready for execution.")
        role = _validate_agent_binding(agent, selected_profile.provider, model_ref)
        return role, profile_ref

    agent_routes: list[AgentRoute] = []
    selected_profile_refs: set[str] = set()
    if topology.agent_routes:
        for support_level, node_id in topology.agent_routes:
            agent = agents_by_id[node_id].config
            role, profile_ref = resolve_agent(agent)
            selected_profile_refs.add(profile_ref)
            instructions = str(agent["instructions"]).strip()
            agent_routes.append(
                AgentRoute(
                    support_level=support_level,
                    node_id=node_id,
                    role=role,
                    instructions=instructions,
                    model_profile_ref=profile_ref,
                )
            )
        default_agent_role = agent_routes[0].role
        default_agent_instructions = agent_routes[0].instructions
    else:
        agent = agents_by_id[topology.node_ids[4 if "ticket.normalize" in nodes else 3]].config
        default_agent_role, default_profile_ref = resolve_agent(agent)
        selected_profile_refs.add(default_profile_ref)
        default_agent_instructions = str(agent["instructions"]).strip()
    if topology.agent_routes:
        default_profile_ref = agent_routes[0].model_profile_ref
    approval_role = str(
        nodes["review.human_approval"].config.get("required_role", "Approver")
    )

    # Bind the compiled graph to non-secret connector destinations. Credential
    # rotation remains possible, while a tenant, queue, corpus or model target
    # change requires a fresh compile before any external read.
    knowledge_binding = {
        "mode": "synthetic-fixture-v1",
    } if synthetic_test else {
        "mode": str(knowledge.get("mode")),
        "local_root": os.getenv("KNOWLEDGE_DIR", "").strip() if knowledge.get("mode") == "local" else "",
        "confluence_base_url": os.getenv("CONFLUENCE_BASE_URL", "").strip().rstrip("/") if knowledge.get("mode") == "confluence" else "",
        "confluence_space_keys": os.getenv("CONFLUENCE_SPACE_KEYS", "").strip() if knowledge.get("mode") == "confluence" else "",
    }
    binding_data = {
        "itsm": ({"mode": "synthetic-fixture-v1"} if synthetic_test else itsm_binding),
        "knowledge": knowledge_binding,
        "model": {
            "provider": provider.provider,
            "model": provider.model,
            "base_url": provider.base_url.rstrip("/"),
            # The run budget is part of its execution contract. Binding it here
            # makes a retry with a changed workspace cap require a fresh compile.
            "max_calls": provider.max_calls,
        },
        "agent_models": {
            profile_ref: {
                "provider": configured_profiles[profile_ref].provider,
                "model": configured_profiles[profile_ref].model,
                "base_url": configured_profiles[profile_ref].base_url.rstrip("/"),
            }
            for profile_ref in sorted(selected_profile_refs)
        },
    }
    bindings_fingerprint = hashlib.sha256(
        json.dumps(binding_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return ExecutionPlan(
        workflow_id=published.workflow_id,
        version=published.version,
        content_hash=published.content_hash,
        node_ids=topology.node_ids,
        itsm_provider=itsm_provider,
        agent_role=default_agent_role,
        agent_instructions=default_agent_instructions,
        model_ref=expected_model_ref,
        agent_profile_ref=default_profile_ref,
        approval_role=approval_role,
        normalize_ticket="ticket.normalize" in nodes,
        bindings_fingerprint=bindings_fingerprint,
        synthetic_test=synthetic_test,
        agent_routes=tuple(agent_routes),
        agent_model_profiles=tuple(
            (profile_ref, configured_profiles[profile_ref])
            for profile_ref in sorted(selected_profile_refs)
        ),
    )


def _validate_agent_binding(
    agent: dict[str, object], provider_id: str, expected_model_ref: str
) -> str:
    if (
        agent.get("provider") != provider_id
        or agent.get("model_ref") != expected_model_ref
    ):
        raise ExecutionPlanError(
            "Workflow model binding does not match the active provider and model."
        )
    if agent.get("allowed_tools") != ["knowledge.search"]:
        raise ExecutionPlanError(
            "The executable agent must have only the approved knowledge search tool."
        )
    role = agent.get("role")
    instructions = agent.get("instructions")
    if not isinstance(role, str) or not role.strip() or len(role) > 80:
        raise ExecutionPlanError("Agent role must contain 1–80 characters.")
    if (
        not isinstance(instructions, str)
        or not instructions.strip()
        or len(instructions) > 240
    ):
        raise ExecutionPlanError("Agent instructions must contain 1–240 characters.")
    return role.strip()
