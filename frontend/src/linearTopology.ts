export type WorkflowGraph = {
  trigger_node_id: string
  nodes: readonly { id: string; type: string }[]
  connections: readonly { id: string; source: string; target: string; condition?: string | null }[]
}

const SUPPORT_LEVELS = ['N1', 'N2', 'N3', 'N3+'] as const
export type SupportLevel = typeof SUPPORT_LEVELS[number]

export function buildStarterConnections(nodes: readonly { id: string; type: string; routeLevel?: SupportLevel }[]) {
  const routeAgents = nodes.filter((node) => node.type === 'ai.agent' && node.routeLevel)
  if (routeAgents.length === 0) {
    return nodes.slice(1).map((node, index) => ({
      id: `edge-${index + 1}`,
      source: nodes[index].id,
      target: node.id,
    }))
  }
  const routeByLevel = new Map(routeAgents.map((agent) => [agent.routeLevel, agent]))
  if (routeAgents.length !== SUPPORT_LEVELS.length || SUPPORT_LEVELS.some((level) => !routeByLevel.has(level))) return null
  const firstAgentIndex = nodes.findIndex((node) => node.type === 'ai.agent' && node.routeLevel)
  const lastAgentIndex = nodes.reduce((last, node, index) => node.type === 'ai.agent' && node.routeLevel ? index : last, -1)
  const knowledge = nodes.find((node) => node.type === 'knowledge.search')
  const verifier = nodes.find((node) => node.type === 'review.verify')
  if (firstAgentIndex < 1 || lastAgentIndex < firstAgentIndex || !knowledge || !verifier) return null
  const prefix = nodes.slice(0, firstAgentIndex)
  const suffix = nodes.slice(lastAgentIndex + 1)
  return [
    ...prefix.slice(1).map((node, index) => ({
      id: `edge-prefix-${index + 1}`, source: prefix[index].id, target: node.id,
    })),
    ...SUPPORT_LEVELS.map((level) => ({
      id: `edge-route-${level}`, source: knowledge.id, target: routeByLevel.get(level)!.id, condition: `support_level:${level}`,
    })),
    ...SUPPORT_LEVELS.map((level) => ({
      id: `edge-join-${level}`, source: routeByLevel.get(level)!.id, target: verifier.id,
    })),
    ...suffix.slice(1).map((node, index) => ({
      id: `edge-suffix-${index + 1}`, source: suffix[index].id, target: node.id,
    })),
  ]
}

const REQUIRED_NODE_TYPES = [
  'ticket.trigger',
  'support.triage',
  'knowledge.search',
  'ai.agent',
  'review.verify',
  'review.human_approval',
  'itsm.publish',
] as const

/** Return the executable starter order, or null for graphs the runner rejects. */
export function supportedStarterNodeOrder(graph: WorkflowGraph): string[] | null {
  const nodeIdsByType = new Map<string, string[]>()
  const nodeIds = new Set<string>()
  for (const node of graph.nodes) {
    if (!node.id || nodeIds.has(node.id)) return null
    nodeIds.add(node.id)
    const ids = nodeIdsByType.get(node.type) ?? []
    ids.push(node.id)
    nodeIdsByType.set(node.type, ids)
  }

  const allowedTypes = new Set<string>([...REQUIRED_NODE_TYPES, 'ticket.normalize'])
  const agentCount = nodeIdsByType.get('ai.agent')?.length ?? 0
  if (agentCount !== 1 && agentCount !== SUPPORT_LEVELS.length) return null
  const optionalAgentCount = agentCount - 1
  if (graph.nodes.length < REQUIRED_NODE_TYPES.length || graph.nodes.length > REQUIRED_NODE_TYPES.length + 1 + optionalAgentCount) return null
  if ([...nodeIdsByType.keys()].some((type) => !allowedTypes.has(type))) return null
  if (REQUIRED_NODE_TYPES.some((type) => type !== 'ai.agent' && nodeIdsByType.get(type)?.length !== 1)) return null
  if (agentCount === 1 && nodeIdsByType.get('ai.agent')?.length !== 1) return null
  if (agentCount === SUPPORT_LEVELS.length && nodeIdsByType.get('ai.agent')?.length !== SUPPORT_LEVELS.length) return null
  if ((nodeIdsByType.get('ticket.normalize')?.length ?? 0) > 1) return null

  const agentIds = nodeIdsByType.get('ai.agent') ?? []
  const knowledgeId = nodeIdsByType.get('knowledge.search')?.[0]
  const routeByLevel = new Map<string, string>()
  if (agentCount === SUPPORT_LEVELS.length) {
    if (!knowledgeId) return null
    for (const edge of graph.connections) {
      const match = edge.condition?.match(/^support_level:(N1|N2|N3|N3\+)$/)
      if (edge.source === knowledgeId && match && agentIds.includes(edge.target)) {
        if (routeByLevel.has(match[1])) return null
        routeByLevel.set(match[1], edge.target)
      }
    }
    if (routeByLevel.size !== SUPPORT_LEVELS.length || SUPPORT_LEVELS.some((level) => !routeByLevel.has(level))) return null
  }
  const orderedAgentIds = agentCount === 1 ? agentIds : SUPPORT_LEVELS.map((level) => routeByLevel.get(level) ?? '')
  const orderedIds = [
    nodeIdsByType.get('ticket.trigger')?.[0] ?? '',
    ...(nodeIdsByType.get('ticket.normalize') ?? []),
    nodeIdsByType.get('support.triage')?.[0] ?? '',
    nodeIdsByType.get('knowledge.search')?.[0] ?? '',
    ...orderedAgentIds,
    nodeIdsByType.get('review.verify')?.[0] ?? '',
    nodeIdsByType.get('review.human_approval')?.[0] ?? '',
    nodeIdsByType.get('itsm.publish')?.[0] ?? '',
  ]
  if (graph.trigger_node_id !== orderedIds[0]) return null

  const expectedEdges = new Map<string, string | null>()
  const addEdge = (source: string, target: string, condition: string | null = null) => {
    expectedEdges.set(`${source}\u0000${target}`, condition)
  }
  if (agentCount === 1) {
    orderedIds.slice(1).forEach((targetId, index) => addEdge(orderedIds[index], targetId))
  } else {
    const verifierId = nodeIdsByType.get('review.verify')?.[0]
    if (!knowledgeId || !verifierId) return null
    const prefixIds = orderedIds.slice(0, orderedIds.indexOf(knowledgeId) + 1)
    prefixIds.slice(1).forEach((targetId, index) => addEdge(prefixIds[index], targetId))
    for (const level of SUPPORT_LEVELS) {
      const agentId = routeByLevel.get(level)
      if (!agentId) return null
      addEdge(knowledgeId, agentId, `support_level:${level}`)
      addEdge(agentId, verifierId)
    }
    const suffixIds = orderedIds.slice(orderedIds.indexOf(verifierId))
    suffixIds.slice(1).forEach((targetId, index) => addEdge(suffixIds[index], targetId))
  }
  const connectionIds = new Set<string>()
  const actualEdges = new Map<string, string | null>()
  for (const edge of graph.connections) {
    if (!edge.id || connectionIds.has(edge.id) || !nodeIds.has(edge.source) || !nodeIds.has(edge.target)) return null
    connectionIds.add(edge.id)
    actualEdges.set(`${edge.source}\u0000${edge.target}`, edge.condition ?? null)
  }
  if (graph.connections.length !== expectedEdges.size || actualEdges.size !== expectedEdges.size) return null
  if ([...expectedEdges].some(([edge, condition]) => actualEdges.get(edge) !== condition)) return null
  return orderedIds
}
