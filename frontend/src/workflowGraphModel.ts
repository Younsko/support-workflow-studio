export type WorkflowGraphNode = { id: string; type: string }
export type WorkflowGraphEdge = { id: string; source: string; target: string; condition?: string | null }
export type WorkflowGraphShape = {
  trigger_node_id: string
  nodes: readonly WorkflowGraphNode[]
  connections: readonly WorkflowGraphEdge[]
}

export const SUPPORTED_WORKFLOW_NODE_TYPES = new Set([
  'ticket.trigger',
  'ticket.normalize',
  'support.triage',
  'knowledge.search',
  'ai.agent',
  'review.verify',
  'review.human_approval',
  'itsm.publish',
])

const INSERTABLE_WORKFLOW_NODE_TYPES = [
  'ticket.normalize',
  'support.triage',
  'knowledge.search',
  'ai.agent',
  'review.verify',
  'review.human_approval',
  'itsm.publish',
] as const

/**
 * Return only node types that the current runner can still represent.
 * The executable support template permits one of each registered stage;
 * multiple agents are created through the dedicated support-level routing
 * control, which binds each route to its own agent configuration.
 */
export function availableWorkflowNodeTypes(
  existingTypes: readonly string[],
  hasSupportLevelRoutes = false,
): string[] {
  const present = new Set(existingTypes)
  return INSERTABLE_WORKFLOW_NODE_TYPES.filter((type) => (
    !present.has(type) && !(type === 'ai.agent' && hasSupportLevelRoutes)
  ))
}

const SUPPORTED_ROUTE_CONDITIONS = new Set([
  'support_level:N1',
  'support_level:N2',
  'support_level:N3',
  'support_level:N3+',
])

/** Add a connection only when it preserves a supported acyclic graph shape. */
export function addWorkflowConnection(
  graph: WorkflowGraphShape,
  edge: WorkflowGraphEdge,
): WorkflowGraphEdge[] | null {
  const nodesById = new Map(graph.nodes.map((node) => [node.id, node]))
  const source = nodesById.get(edge.source)
  const target = nodesById.get(edge.target)
  if (
    !edge.id
    || graph.connections.some((connection) => connection.id === edge.id)
    || !source
    || !target
    || edge.source === edge.target
  ) return null

  const condition = edge.condition ?? null
  if (condition !== null && (
    !SUPPORTED_ROUTE_CONDITIONS.has(condition)
    || source.type !== 'knowledge.search'
    || target.type !== 'ai.agent'
  )) return null

  const outgoing = graph.connections.filter((connection) => connection.source === edge.source)
  if (outgoing.some((connection) => Boolean(connection.condition) !== Boolean(condition))) {
    return null
  }
  if (outgoing.some((connection) => (
    connection.target === edge.target
    && (connection.condition ?? null) === condition
  ))) return null
  if (condition && outgoing.some((connection) => connection.condition === condition)) return null

  // Adding source → target creates a cycle exactly when source is already
  // reachable from target through the current outgoing connections.
  const reachable = new Set<string>()
  const pending = [edge.target]
  while (pending.length > 0) {
    const current = pending.pop()!
    if (current === edge.source) return null
    if (reachable.has(current)) continue
    reachable.add(current)
    for (const connection of graph.connections) {
      if (connection.source === current && !reachable.has(connection.target)) {
        pending.push(connection.target)
      }
    }
  }
  return [...graph.connections, edge]
}

/** Return a stable topological order for a supported acyclic workflow graph. */
export function topologicalWorkflowOrder(graph: WorkflowGraphShape): string[] | null {
  const byId = new Map<string, WorkflowGraphNode>()
  const originalIndex = new Map<string, number>()
  for (const [index, node] of graph.nodes.entries()) {
    if (!node.id || byId.has(node.id) || !SUPPORTED_WORKFLOW_NODE_TYPES.has(node.type)) return null
    byId.set(node.id, node)
    originalIndex.set(node.id, index)
  }
  if (
    byId.get(graph.trigger_node_id)?.type !== 'ticket.trigger'
    || graph.nodes.filter((node) => node.type === 'ticket.trigger').length !== 1
  ) return null

  const indegree = new Map([...byId.keys()].map((id) => [id, 0]))
  const outgoing = new Map([...byId.keys()].map((id) => [id, [] as string[]]))
  const edgeIds = new Set<string>()
  for (const edge of graph.connections) {
    if (
      !edge.id
      || edgeIds.has(edge.id)
      || edge.source === edge.target
      || !byId.has(edge.source)
      || !byId.has(edge.target)
    ) return null
    edgeIds.add(edge.id)
    outgoing.get(edge.source)!.push(edge.target)
    indegree.set(edge.target, indegree.get(edge.target)! + 1)
  }

  const ready = [...byId.keys()].filter((id) => indegree.get(id) === 0)
  const order: string[] = []
  while (ready.length > 0) {
    ready.sort((left, right) => originalIndex.get(left)! - originalIndex.get(right)!)
    const nodeId = ready.shift()!
    order.push(nodeId)
    for (const target of outgoing.get(nodeId)!) {
      const next = indegree.get(target)! - 1
      indegree.set(target, next)
      if (next === 0) ready.push(target)
    }
  }
  return order.length === graph.nodes.length ? order : null
}

export function supportedNodeKind(type: string):
  | 'trigger' | 'normalize' | 'triage' | 'knowledge' | 'agent' | 'verify' | 'approval' | 'publish'
  | null {
  switch (type) {
    case 'ticket.trigger': return 'trigger'
    case 'ticket.normalize': return 'normalize'
    case 'support.triage': return 'triage'
    case 'knowledge.search': return 'knowledge'
    case 'ai.agent': return 'agent'
    case 'review.verify': return 'verify'
    case 'review.human_approval': return 'approval'
    case 'itsm.publish': return 'publish'
    default: return null
  }
}
