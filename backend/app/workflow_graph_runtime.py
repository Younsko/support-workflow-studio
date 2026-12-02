"""Trusted, bounded execution of typed workflow graphs.

This module is deliberately small at the integration boundary: it executes a
validated definition only through handlers explicitly registered by the host
application. Published workflow text is never evaluated as Python or loaded as
code. Branch conditions are a closed vocabulary supplied by trusted runtime
context.
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import inspect
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .workflow_definitions import (
    SUPPORTED_NODE_TYPES,
    WorkflowConnection,
    WorkflowDefinition,
    WorkflowNode,
    validate_workflow,
)

SUPPORT_LEVELS = frozenset({"N1", "N2", "N3", "N3+"})
DEFAULT_MAX_NODE_OUTPUT_BYTES = 16 * 1024
DEFAULT_MAX_RUN_OUTPUT_BYTES = 512 * 1024


class WorkflowGraphError(ValueError):
    """The workflow graph cannot be safely compiled or executed."""


class WorkflowNodeExecutionError(RuntimeError):
    """A registered node handler failed; the public message omits its details."""

    def __init__(self, node_id: str, node_type: str) -> None:
        super().__init__(f"Workflow node '{node_id}' ({node_type}) failed.")
        self.node_id = node_id
        self.node_type = node_type


class WorkflowNodeOutputTooLarge(WorkflowNodeExecutionError):
    """A handler exceeded an output-size limit."""

    def __init__(self, node_id: str, node_type: str, limit_bytes: int) -> None:
        WorkflowNodeExecutionError.__init__(self, node_id, node_type)
        self.args = (f"Workflow node '{node_id}' output exceeded {limit_bytes} bytes.",)
        self.limit_bytes = limit_bytes


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class NodeOutputMetadata:
    """Content-free output evidence suitable for lifecycle/audit callbacks."""

    size_bytes: int
    field_names: tuple[str, ...]
    sha256: str


@dataclass(frozen=True, slots=True)
class NodeLifecycleEvent:
    node_id: str
    node_type: str
    status: NodeStatus
    output: NodeOutputMetadata | None = None
    reason_code: str | None = None


NodeInput = Mapping[str, Any]
NodeHandler = Callable[
    [WorkflowNode, NodeInput], Mapping[str, Any] | Awaitable[Mapping[str, Any]]
]
LifecycleCallback = Callable[[NodeLifecycleEvent], None]


@dataclass(frozen=True, slots=True)
class GraphExecutionResult:
    """Node outputs remain in memory for the caller; callbacks receive metadata only."""

    outputs: Mapping[str, Mapping[str, Any]]
    executed_node_ids: tuple[str, ...]
    skipped_node_ids: tuple[str, ...]
    pending_node_ids: tuple[str, ...] = ()
    awaiting_human_action: bool = False


class WorkflowNodeHandlerRegistry:
    """Explicit host-owned handler map; there is no dynamic plugin loading."""

    def __init__(self, handlers: Mapping[str, NodeHandler]) -> None:
        copied = dict(handlers)
        unknown = set(copied) - SUPPORTED_NODE_TYPES
        if unknown:
            raise WorkflowGraphError("Handler registry contains an unsupported node type.")
        if any(not callable(handler) for handler in copied.values()):
            raise WorkflowGraphError("Every registered node handler must be callable.")
        self._handlers = MappingProxyType(copied)

    def require_all(self, node_types: set[str]) -> None:
        missing = node_types - self._handlers.keys()
        if missing:
            raise WorkflowGraphError(
                "No trusted handler is registered for every workflow node type."
            )

    def get(self, node_type: str) -> NodeHandler:
        handler = self._handlers.get(node_type)
        if handler is None:
            raise WorkflowGraphError("Workflow node type has no trusted handler.")
        return handler


@dataclass(frozen=True, slots=True)
class _CompiledGraph:
    nodes_by_id: Mapping[str, WorkflowNode]
    topological_ids: tuple[str, ...]
    incoming: Mapping[str, tuple[WorkflowConnection, ...]]
    outgoing: Mapping[str, tuple[WorkflowConnection, ...]]
    conditional_source_ids: frozenset[str]


def _compile_graph(
    definition: WorkflowDefinition,
    registry: WorkflowNodeHandlerRegistry,
) -> _CompiledGraph:
    issues = validate_workflow(definition)
    if issues:
        codes = ", ".join(sorted({issue.code for issue in issues}))
        raise WorkflowGraphError(f"Workflow definition is invalid ({codes}).")

    nodes_by_id: dict[str, WorkflowNode] = {}
    for node in definition.nodes:
        if node.id in nodes_by_id:
            raise WorkflowGraphError("Workflow node IDs must be unique.")
        if node.type not in SUPPORTED_NODE_TYPES:
            raise WorkflowGraphError("Workflow contains an unsupported node type.")
        nodes_by_id[node.id] = node
    if definition.trigger_node_id not in nodes_by_id:
        raise WorkflowGraphError("Workflow trigger node does not exist.")
    registry.require_all(
        {
            node.type
            for node in definition.nodes
            if node.type not in {"review.human_approval", "itsm.publish"}
        }
    )

    incoming_lists: dict[str, list[WorkflowConnection]] = defaultdict(list)
    outgoing_lists: dict[str, list[WorkflowConnection]] = defaultdict(list)
    connection_ids: set[str] = set()
    for connection in definition.connections:
        if connection.id in connection_ids:
            raise WorkflowGraphError("Workflow connection IDs must be unique.")
        connection_ids.add(connection.id)
        if connection.source not in nodes_by_id or connection.target not in nodes_by_id:
            raise WorkflowGraphError("Workflow connection endpoint does not exist.")
        outgoing_lists[connection.source].append(connection)
        incoming_lists[connection.target].append(connection)

    # Stable Kahn ordering makes execution reproducible for identical definitions.
    indegree = {node_id: len(incoming_lists[node_id]) for node_id in nodes_by_id}
    ready = [node_id for node_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    topological_ids: list[str] = []
    while ready:
        node_id = heapq.heappop(ready)
        topological_ids.append(node_id)
        for connection in sorted(outgoing_lists[node_id], key=lambda edge: edge.id):
            indegree[connection.target] -= 1
            if indegree[connection.target] == 0:
                heapq.heappush(ready, connection.target)
    if len(topological_ids) != len(nodes_by_id):
        raise WorkflowGraphError("Workflow graph contains a cycle.")

    conditional_source_ids: set[str] = set()
    for source_id, edges in outgoing_lists.items():
        conditional = [edge for edge in edges if edge.condition is not None]
        if conditional:
            if len(conditional) != len(edges):
                raise WorkflowGraphError(
                    "Conditional and unconditional edges cannot share a branch source."
                )
            conditions = [edge.condition for edge in conditional]
            if (
                nodes_by_id[source_id].type != "knowledge.search"
                or set(conditions) != {f"support_level:{level}" for level in SUPPORT_LEVELS}
                or len(conditions) != len(SUPPORT_LEVELS)
            ):
                raise WorkflowGraphError(
                    "Support-level routing must define exactly one edge per level."
                )
            conditional_source_ids.add(source_id)
    if conditional_source_ids and sum(
        node.type == "support.triage" for node in nodes_by_id.values()
    ) != 1:
        raise WorkflowGraphError(
            "Support-level routing requires exactly one trusted triage node."
        )

    return _CompiledGraph(
        nodes_by_id=MappingProxyType(nodes_by_id),
        topological_ids=tuple(topological_ids),
        incoming=MappingProxyType(
            {node_id: tuple(edges) for node_id, edges in incoming_lists.items()}
        ),
        outgoing=MappingProxyType(
            {node_id: tuple(edges) for node_id, edges in outgoing_lists.items()}
        ),
        conditional_source_ids=frozenset(conditional_source_ids),
    )


def _edge_is_selected(
    connection: WorkflowConnection,
    *,
    trusted_support_level: str | None,
) -> bool:
    if connection.condition is None:
        return True
    if trusted_support_level not in SUPPORT_LEVELS:
        return False
    return connection.condition == f"support_level:{trusted_support_level}"


def _bounded_output(
    value: Mapping[str, Any],
    *,
    node_id: str,
    node_type: str,
    max_bytes: int,
) -> tuple[dict[str, Any], NodeOutputMetadata]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise WorkflowNodeExecutionError(node_id, node_type)
    output = copy.deepcopy(dict(value))
    try:
        encoded = json.dumps(
            output,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkflowNodeExecutionError(node_id, node_type) from exc
    if len(encoded) > max_bytes:
        raise WorkflowNodeOutputTooLarge(node_id, node_type, max_bytes)
    metadata = NodeOutputMetadata(
        size_bytes=len(encoded),
        field_names=tuple(sorted(output.keys())[:32]),
        sha256=hashlib.sha256(encoded).hexdigest(),
    )
    return output, metadata


def _emit(callback: LifecycleCallback | None, event: NodeLifecycleEvent) -> None:
    if callback is not None:
        callback(event)


async def execute_workflow_graph(
    definition: WorkflowDefinition,
    *,
    handlers: WorkflowNodeHandlerRegistry,
    inputs: Mapping[str, Any],
    on_lifecycle: LifecycleCallback | None = None,
    max_node_output_bytes: int = DEFAULT_MAX_NODE_OUTPUT_BYTES,
    max_run_output_bytes: int = DEFAULT_MAX_RUN_OUTPUT_BYTES,
) -> GraphExecutionResult:
    """Execute a validated graph with deterministic branch selection.

    Fan-in waits for every incoming edge to resolve, then runs once if at least
    one incoming edge was selected. This provides a safe join for branch graphs:
    unselected paths are skipped and cannot execute their descendants.
    """
    if not 1 <= max_node_output_bytes <= DEFAULT_MAX_NODE_OUTPUT_BYTES:
        raise ValueError("Per-node output limit must be from 1 to 16 KiB.")
    if not max_node_output_bytes <= max_run_output_bytes <= DEFAULT_MAX_RUN_OUTPUT_BYTES:
        raise ValueError("Run output limit must be from the node limit to 512 KiB.")
    if not isinstance(inputs, Mapping):
        raise TypeError("Workflow inputs must be a mapping.")
    graph = _compile_graph(definition, handlers)
    statuses: dict[str, NodeStatus] = {}
    outputs: dict[str, dict[str, Any]] = {}
    executed: list[str] = []
    skipped: list[str] = []
    pending: list[str] = []
    total_output_bytes = 0
    trusted_support_level: str | None = None
    for node_id in graph.topological_ids:
        node = graph.nodes_by_id[node_id]
        _emit(on_lifecycle, NodeLifecycleEvent(node.id, node.type, NodeStatus.PENDING))

    try:
        for node_id in graph.topological_ids:
            node = graph.nodes_by_id[node_id]
            incoming = graph.incoming.get(node_id, ())
            if node_id == definition.trigger_node_id:
                active = True
            else:
                # Topological order guarantees all predecessor decisions are known.
                active_edges = [
                    edge
                    for edge in incoming
                    if statuses.get(edge.source) == NodeStatus.COMPLETED
                    and _edge_is_selected(
                        edge, trusted_support_level=trusted_support_level
                    )
                ]
                active = bool(active_edges)
            if not active:
                statuses[node_id] = NodeStatus.SKIPPED
                skipped.append(node_id)
                _emit(
                    on_lifecycle,
                    NodeLifecycleEvent(
                        node.id,
                        node.type,
                        NodeStatus.SKIPPED,
                        reason_code="no_selected_incoming_path",
                    ),
                )
                continue

            if node.type == "review.human_approval":
                # The workflow runner may prepare a review packet, but only the
                # separate authorized human-decision endpoint can approve it.
                # Publication is deliberately outside this graph executor.
                statuses[node_id] = NodeStatus.PENDING
                suffix = graph.topological_ids[graph.topological_ids.index(node_id) :]
                pending.append(node_id)
                pending.extend(suffix_id for suffix_id in suffix[1:] if suffix_id not in statuses)
                _emit(
                    on_lifecycle,
                    NodeLifecycleEvent(
                        node.id,
                        node.type,
                        NodeStatus.PENDING,
                        reason_code="human_decision_required",
                    ),
                )
                return GraphExecutionResult(
                    outputs=MappingProxyType(
                        {key: MappingProxyType(value) for key, value in outputs.items()}
                    ),
                    executed_node_ids=tuple(executed),
                    skipped_node_ids=tuple(skipped),
                    pending_node_ids=tuple(pending),
                    awaiting_human_action=True,
                )
            if node.type == "itsm.publish":
                raise WorkflowGraphError(
                    "External publication is available only through the separate authorized publish action."
                )

            _emit(on_lifecycle, NodeLifecycleEvent(node.id, node.type, NodeStatus.RUNNING))
            visible_outputs = MappingProxyType(copy.deepcopy(outputs))
            handler_input = MappingProxyType(
                {
                    "inputs": MappingProxyType(copy.deepcopy(dict(inputs))),
                    "outputs": visible_outputs,
                    "support_level": trusted_support_level,
                    "active_parent_ids": tuple(
                        edge.source
                        for edge in incoming
                        if statuses.get(edge.source) == NodeStatus.COMPLETED
                        and _edge_is_selected(
                            edge, trusted_support_level=trusted_support_level
                        )
                    ),
                }
            )
            handler = handlers.get(node.type)
            result = handler(node, handler_input)
            if inspect.isawaitable(result):
                result = await result
            output, metadata = _bounded_output(
                result,
                node_id=node.id,
                node_type=node.type,
                max_bytes=max_node_output_bytes,
            )
            if node.type == "support.triage" and graph.conditional_source_ids:
                candidate_level = output.get("support_level")
                if candidate_level not in SUPPORT_LEVELS:
                    raise WorkflowNodeExecutionError(node.id, node.type)
                trusted_support_level = str(candidate_level)
            total_output_bytes += metadata.size_bytes
            if total_output_bytes > max_run_output_bytes:
                raise WorkflowNodeOutputTooLarge(
                    node.id,
                    node.type,
                    max_run_output_bytes,
                )
            outputs[node_id] = output
            statuses[node_id] = NodeStatus.COMPLETED
            executed.append(node_id)
            _emit(
                on_lifecycle,
                NodeLifecycleEvent(
                    node.id,
                    node.type,
                    NodeStatus.COMPLETED,
                    output=metadata,
                ),
            )
    except Exception as exc:
        failed_node_id = node_id
        failed_node = graph.nodes_by_id[failed_node_id]
        statuses[failed_node_id] = NodeStatus.FAILED
        _emit(
            on_lifecycle,
            NodeLifecycleEvent(
                failed_node.id,
                failed_node.type,
                NodeStatus.FAILED,
                reason_code=(
                    "output_limit_exceeded"
                    if isinstance(exc, WorkflowNodeOutputTooLarge)
                    else "handler_failed"
                ),
            ),
        )
        for downstream_id in graph.topological_ids[
            graph.topological_ids.index(failed_node_id) + 1 :
        ]:
            if downstream_id in statuses:
                continue
            downstream = graph.nodes_by_id[downstream_id]
            statuses[downstream_id] = NodeStatus.SKIPPED
            skipped.append(downstream_id)
            _emit(
                on_lifecycle,
                NodeLifecycleEvent(
                    downstream.id,
                    downstream.type,
                    NodeStatus.SKIPPED,
                    reason_code="upstream_execution_failed",
                ),
            )
        if isinstance(exc, WorkflowNodeOutputTooLarge):
            raise
        if isinstance(exc, WorkflowNodeExecutionError):
            raise
        raise WorkflowNodeExecutionError(failed_node.id, failed_node.type) from exc

    return GraphExecutionResult(
        outputs=MappingProxyType(
            {node_id: MappingProxyType(output) for node_id, output in outputs.items()}
        ),
        executed_node_ids=tuple(executed),
        skipped_node_ids=tuple(skipped),
        pending_node_ids=(),
        awaiting_human_action=False,
    )
