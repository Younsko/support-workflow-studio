export type WorkflowGraph = {
  trigger_node_id: string
  nodes: readonly { id: string; type: string }[]
  connections: readonly { id: string; source: string; target: string; condition?: string | null }[]
}

const SUPPORT_LEVELS = ['N1', 'N2', 'N3', 'N3+'] as const
export type SupportLevel = typeof SUPPORT_LEVELS[number]
export type AgentRoutingMode = 'shared' | 'routed-shared' | 'grouped' | 'dedicated'

export function routingModeForAgentCount(routeAgentCount: number): AgentRoutingMode {
  if (routeAgentCount <= 0) return 'shared'
  if (routeAgentCount === 1) return 'routed-shared'
  if (routeAgentCount === 2) return 'grouped'
  return 'dedicated'
}

const STARTER_NODE_TYPES = [
  'ticket.trigger',
  'ticket.normalize',
  'support.triage',
  'knowledge.search',
  'ai.agent',
  'review.verify',
  'review.human_approval',
  'itsm.publish',
] as const

/** Return only missing node types the constrained starter executor can preserve. */
export function addableStarterNodeTypes(
  nodes: readonly { type: string; routeLevels?: readonly SupportLevel[] }[],
): string[] {
  const present = new Set(nodes.map((node) => node.type))
  const routed = nodes.some((node) => node.type === 'ai.agent' && node.routeLevels?.length)
  return STARTER_NODE_TYPES.filter((type) => !present.has(type) && !(type === 'ai.agent' && routed))
}

function starterPrefixConnections(prefix: readonly { id: string; type: string }[]) {
  const trigger = prefix.find((node) => node.type === 'ticket.trigger')
  const normalize = prefix.find((node) => node.type === 'ticket.normalize')
  const triage = prefix.find((node) => node.type === 'support.triage')
  const knowledge = prefix.find((node) => node.type === 'knowledge.search')
  if (!trigger || !triage || !knowledge) return null
  if (normalize) {
    return [
      { id: 'edge-prefix-trigger-normalize', source: trigger.id, target: normalize.id },
      { id: 'edge-prefix-trigger-triage', source: trigger.id, target: triage.id },
      { id: 'edge-prefix-normalize-triage', source: normalize.id, target: triage.id },
      { id: 'edge-prefix-triage-knowledge', source: triage.id, target: knowledge.id },
    ]
  }
  return [
    { id: 'edge-prefix-trigger-triage', source: trigger.id, target: triage.id },
    { id: 'edge-prefix-triage-knowledge', source: triage.id, target: knowledge.id },
  ]
}

export function buildStarterConnections(nodes: readonly { id: string; type: string; routeLevels?: readonly SupportLevel[] }[]) {
  const routeAgents = nodes.filter((node) => node.type === 'ai.agent' && node.routeLevels?.length)
  if (routeAgents.length === 0) {
    if (nodes.some((node) => node.type === 'ticket.normalize')) {
      const knowledgeIndex = nodes.findIndex((node) => node.type === 'knowledge.search')
      const prefix = nodes.slice(0, knowledgeIndex + 1)
      const prefixConnections = starterPrefixConnections(prefix)
      if (!prefixConnections || knowledgeIndex < 0) return null
      return [
        ...prefixConnections,
        ...nodes.slice(knowledgeIndex + 1).map((node, index) => ({
          id: `edge-suffix-${index + 1}`,
          source: nodes[knowledgeIndex + index].id,
          target: node.id,
        })),
      ]
    }
    return nodes.slice(1).map((node, index) => ({
      id: `edge-${index + 1}`,
      source: nodes[index].id,
      target: node.id,
    }))
  }
  const routeByLevel = new Map<SupportLevel, (typeof routeAgents)[number]>()
  for (const agent of routeAgents) {
    for (const level of agent.routeLevels ?? []) {
      if (routeByLevel.has(level)) return null
      routeByLevel.set(level, agent)
    }
  }
  if (
    routeByLevel.size !== SUPPORT_LEVELS.length
    || SUPPORT_LEVELS.some((level) => !routeByLevel.has(level))
    || new Set(routeAgents.map((agent) => agent.id)).size !== routeAgents.length
    || nodes.filter((node) => node.type === 'ai.agent').length !== routeAgents.length
  ) return null
  const firstAgentIndex = nodes.findIndex((node) => node.type === 'ai.agent' && node.routeLevels?.length)
  const lastAgentIndex = nodes.reduce((last, node, index) => node.type === 'ai.agent' && node.routeLevels?.length ? index : last, -1)
  const knowledge = nodes.find((node) => node.type === 'knowledge.search')
  const verifier = nodes.find((node) => node.type === 'review.verify')
  if (firstAgentIndex < 1 || lastAgentIndex < firstAgentIndex || !knowledge || !verifier) return null
  const prefix = nodes.slice(0, firstAgentIndex)
  const suffix = nodes.slice(lastAgentIndex + 1)
  const prefixConnections = starterPrefixConnections(prefix)
  if (!prefixConnections) return null
  return [
    ...prefixConnections,
    ...SUPPORT_LEVELS.map((level) => ({
      id: `edge-route-${level}`, source: knowledge.id, target: routeByLevel.get(level)!.id, condition: `support_level:${level}`,
    })),
    ...routeAgents.map((agent) => ({
      id: `edge-join-${agent.id}`, source: agent.id, target: verifier.id,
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
  const hasConditionalRoutes = graph.connections.some((edge) => edge.condition != null)
  if (agentCount < 1 || agentCount > SUPPORT_LEVELS.length || (!hasConditionalRoutes && agentCount !== 1)) return null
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
  if (hasConditionalRoutes) {
    if (!knowledgeId) return null
    for (const edge of graph.connections) {
      const match = edge.condition?.match(/^support_level:(N1|N2|N3|N3\+)$/)
      if (edge.source === knowledgeId && match && agentIds.includes(edge.target)) {
        if (routeByLevel.has(match[1])) return null
        routeByLevel.set(match[1], edge.target)
      }
    }
    if (
      routeByLevel.size !== SUPPORT_LEVELS.length
      || SUPPORT_LEVELS.some((level) => !routeByLevel.has(level))
      || new Set(routeByLevel.values()).size !== agentIds.length
    ) return null
  }
  const orderedAgentIds = hasConditionalRoutes
    ? [...new Set(SUPPORT_LEVELS.map((level) => routeByLevel.get(level) ?? ''))]
    : agentIds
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
    expectedEdges.set(`${source}\u0000${target}\u0000${condition ?? ''}`, condition)
  }
  if (!hasConditionalRoutes) {
    orderedIds.slice(1).forEach((targetId, index) => addEdge(orderedIds[index], targetId))
  } else {
    const verifierId = nodeIdsByType.get('review.verify')?.[0]
    if (!knowledgeId || !verifierId) return null
    const prefixIds = orderedIds.slice(0, orderedIds.indexOf(knowledgeId) + 1)
    prefixIds.slice(1).forEach((targetId, index) => addEdge(prefixIds[index], targetId))
    const routedAgentIds = new Set<string>()
    for (const level of SUPPORT_LEVELS) {
      const agentId = routeByLevel.get(level)
      if (!agentId) return null
      addEdge(knowledgeId, agentId, `support_level:${level}`)
      routedAgentIds.add(agentId)
    }
    for (const agentId of routedAgentIds) addEdge(agentId, verifierId)
    const suffixIds = orderedIds.slice(orderedIds.indexOf(verifierId))
    suffixIds.slice(1).forEach((targetId, index) => addEdge(suffixIds[index], targetId))
  }
  const connectionIds = new Set<string>()
  const actualEdges = new Map<string, string | null>()
  for (const edge of graph.connections) {
    if (!edge.id || connectionIds.has(edge.id) || !nodeIds.has(edge.source) || !nodeIds.has(edge.target)) return null
    connectionIds.add(edge.id)
    actualEdges.set(`${edge.source}\u0000${edge.target}\u0000${edge.condition ?? ''}`, edge.condition ?? null)
  }
  const expectedEdgeOptions = [expectedEdges]
  const normalizeId = nodeIdsByType.get('ticket.normalize')?.[0]
  if (normalizeId) {
    const fanoutEdges = new Map(expectedEdges)
    const triggerId = nodeIdsByType.get('ticket.trigger')?.[0]
    const triageId = nodeIdsByType.get('support.triage')?.[0]
    if (!triggerId || !triageId) return null
    fanoutEdges.set(`${triggerId}\u0000${triageId}\u0000`, null)
    expectedEdgeOptions.push(fanoutEdges)
  }
  const matchesExpected = expectedEdgeOptions.some((edges) => (
    graph.connections.length === edges.size
    && actualEdges.size === edges.size
    && [...edges].every(([edge, condition]) => actualEdges.get(edge) === condition)
  ))
  return matchesExpected ? orderedIds : null
}
