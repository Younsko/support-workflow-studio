import assert from 'node:assert/strict'
import test from 'node:test'
import {
  addableStarterNodeTypes,
  buildStarterConnections,
  routingModeForAgentCount,
  supportedStarterNodeOrder,
} from '../src/linearTopology.ts'

const types = [
  'ticket.trigger',
  'support.triage',
  'knowledge.search',
  'ai.agent',
  'review.verify',
  'review.human_approval',
  'itsm.publish',
]

function makeGraph({ normalize = false } = {}) {
  const orderedTypes = [types[0], ...(normalize ? ['ticket.normalize'] : []), ...types.slice(1)]
  const nodes = orderedTypes.map((type, index) => ({ id: `node-${index}`, type }))
  return {
    trigger_node_id: nodes[0].id,
    nodes,
    connections: nodes.slice(1).map((node, index) => ({
      id: `edge-${index}`,
      source: nodes[index].id,
      target: node.id,
    })),
  }
}

function makeRoutedGraph() {
  const base = makeGraph()
  const agents = ['N1', 'N2', 'N3', 'N3+'].map((level) => ({ id: `agent-${level}`, type: 'ai.agent' }))
  const nodes = [...base.nodes.slice(0, 3), ...agents, ...base.nodes.slice(4)]
  const prefix = nodes.slice(0, 3)
  const verifier = nodes.find((node) => node.type === 'review.verify')
  return {
    trigger_node_id: nodes[0].id,
    nodes,
    connections: [
      ...prefix.slice(1).map((node, index) => ({ id: `prefix-${index}`, source: prefix[index].id, target: node.id })),
      ...agents.map((agent) => ({ id: `route-${agent.id}`, source: prefix.at(-1).id, target: agent.id, condition: `support_level:${agent.id.replace('agent-', '')}` })),
      ...agents.map((agent) => ({ id: `join-${agent.id}`, source: agent.id, target: verifier.id })),
      ...nodes.slice(nodes.indexOf(verifier) + 1).map((node, index) => ({ id: `suffix-${index}`, source: nodes[nodes.indexOf(verifier) + index].id, target: node.id })),
    ],
  }
}

function makeGroupedRoutedGraph() {
  const base = makeGraph()
  const general = { id: 'agent-general', type: 'ai.agent' }
  const specialist = { id: 'agent-specialist', type: 'ai.agent' }
  const nodes = [...base.nodes.slice(0, 3), general, specialist, ...base.nodes.slice(4)]
  const knowledge = nodes.find((node) => node.type === 'knowledge.search')
  const verifier = nodes.find((node) => node.type === 'review.verify')
  const routeByLevel = new Map([
    ['N1', general], ['N2', general], ['N3', specialist], ['N3+', specialist],
  ])
  return {
    trigger_node_id: nodes[0].id,
    nodes,
    connections: [
      ...nodes.slice(1, 3).map((node, index) => ({
        id: `prefix-${index}`, source: nodes[index].id, target: node.id,
      })),
      ...[...routeByLevel].map(([level, agent]) => ({
        id: `route-${level}`, source: knowledge.id, target: agent.id, condition: `support_level:${level}`,
      })),
      ...[general, specialist].map((agent) => ({
        id: `join-${agent.id}`, source: agent.id, target: verifier.id,
      })),
      ...nodes.slice(nodes.indexOf(verifier) + 1).map((node, index) => ({
        id: `suffix-${index}`, source: nodes[nodes.indexOf(verifier) + index].id, target: node.id,
      })),
    ],
  }
}

test('accepts the exact supported starter topology', () => {
  const graph = makeGraph()
  assert.deepEqual(supportedStarterNodeOrder(graph), graph.nodes.map((node) => node.id))
})

test('derives execution order from edges when node and connection arrays are shuffled', () => {
  const graph = makeGraph()
  const orderedIds = graph.nodes.map((node) => node.id)
  const shuffled = {
    ...graph,
    nodes: [...graph.nodes].reverse(),
    connections: [...graph.connections].reverse(),
  }
  assert.deepEqual(supportedStarterNodeOrder(shuffled), orderedIds)
})

test('accepts the single optional normalization node only after the trigger', () => {
  const graph = makeGraph({ normalize: true })
  const ids = supportedStarterNodeOrder(graph)
  assert.ok(ids)
  assert.deepEqual(ids.map((id) => graph.nodes.find((node) => node.id === id)?.type), [
    types[0], 'ticket.normalize', ...types.slice(1),
  ])
})

test('builds a normalization fan-out that rejoins before deterministic triage', () => {
  const graph = makeGraph({ normalize: true })
  const connections = buildStarterConnections(graph.nodes)
  assert.ok(connections)
  assert.deepEqual(connections.slice(0, 4).map(({ source, target }) => [source, target]), [
    ['node-0', 'node-1'],
    ['node-0', 'node-2'],
    ['node-1', 'node-2'],
    ['node-2', 'node-3'],
  ])
  assert.deepEqual(supportedStarterNodeOrder({ ...graph, connections }), graph.nodes.map((node) => node.id))
})

test('accepts the complete N1/N2/N3/N3+ route and returns agents in route order', () => {
  const graph = makeRoutedGraph()
  const expected = ['node-0', 'node-1', 'node-2', 'agent-N1', 'agent-N2', 'agent-N3', 'agent-N3+', 'node-4', 'node-5', 'node-6']
  assert.deepEqual(supportedStarterNodeOrder(graph), expected)
  const shuffled = { ...graph, nodes: [...graph.nodes].reverse(), connections: [...graph.connections].reverse() }
  assert.deepEqual(supportedStarterNodeOrder(shuffled), expected)
})

test('serializes four conditional agent paths that rejoin before verification', () => {
  const graph = makeRoutedGraph()
  const connections = buildStarterConnections(graph.nodes.map((node) => ({
    ...node,
    routeLevels: node.type === 'ai.agent' ? [node.id.replace('agent-', '')] : undefined,
  })))
  assert.ok(connections)
  assert.deepEqual(connections.filter((edge) => edge.condition).map((edge) => edge.condition), [
    'support_level:N1', 'support_level:N2', 'support_level:N3', 'support_level:N3+',
  ])
  assert.equal(connections.filter((edge) => edge.target === 'node-4' && !edge.condition).length, 4)
  assert.equal(connections.some((edge) => edge.target === 'node-4' && edge.condition), false)
})

test('accepts shared agent nodes across distinct support-level branches', () => {
  const graph = makeGroupedRoutedGraph()
  assert.deepEqual(supportedStarterNodeOrder(graph), [
    'node-0', 'node-1', 'node-2', 'agent-general', 'agent-specialist', 'node-4', 'node-5', 'node-6',
  ])
  const connections = buildStarterConnections(graph.nodes.map((node) => ({
    ...node,
    routeLevels: node.id === 'agent-general' ? ['N1', 'N2']
      : node.id === 'agent-specialist' ? ['N3', 'N3+'] : undefined,
  })))
  assert.ok(connections)
  assert.equal(connections.filter((edge) => edge.condition).length, 4)
  assert.equal(connections.filter((edge) => edge.target === 'node-4' && !edge.condition).length, 2)
})

test('distinguishes a linear shared agent from one agent behind all four routes', () => {
  assert.equal(routingModeForAgentCount(0), 'shared')
  assert.equal(routingModeForAgentCount(1), 'routed-shared')
  assert.equal(routingModeForAgentCount(2), 'grouped')
  assert.equal(routingModeForAgentCount(4), 'dedicated')

  const graph = makeGroupedRoutedGraph()
  graph.nodes = graph.nodes.filter((node) => node.id !== 'agent-specialist')
  graph.connections = graph.connections
    .filter((edge) => edge.source !== 'agent-specialist')
    .map((edge) => edge.target === 'agent-specialist' ? { ...edge, target: 'agent-general' } : edge)
  assert.deepEqual(supportedStarterNodeOrder(graph), [
    'node-0', 'node-1', 'node-2', 'agent-general', 'node-4', 'node-5', 'node-6',
  ])
})

test('rejects incomplete or malformed support-level routes', () => {
  const missing = makeRoutedGraph()
  missing.connections = missing.connections.filter((edge) => edge.condition !== 'support_level:N3+')
  assert.equal(supportedStarterNodeOrder(missing), null)

  const wrongTarget = makeRoutedGraph()
  wrongTarget.connections.find((edge) => edge.condition === 'support_level:N2').target = 'node-4'
  assert.equal(supportedStarterNodeOrder(wrongTarget), null)

  const unexpectedCondition = makeRoutedGraph()
  unexpectedCondition.connections.find((edge) => edge.condition === 'support_level:N1').condition = 'support_level:unknown'
  assert.equal(supportedStarterNodeOrder(unexpectedCondition), null)
})

test('rejects missing, duplicate, and unknown node types', () => {
  const missing = makeGraph()
  missing.nodes = missing.nodes.filter((node) => node.type !== 'review.verify')
  missing.connections = missing.connections.filter((edge) => edge.source !== 'node-4' && edge.target !== 'node-4')
  assert.equal(supportedStarterNodeOrder(missing), null)

  const duplicate = makeGraph()
  duplicate.nodes.push({ id: 'second-agent', type: 'ai.agent' })
  duplicate.connections.push({ id: 'edge-extra', source: 'node-3', target: 'second-agent' })
  assert.equal(supportedStarterNodeOrder(duplicate), null)

  const unknown = makeGraph()
  unknown.nodes[2] = { ...unknown.nodes[2], type: 'tool.execute' }
  assert.equal(supportedStarterNodeOrder(unknown), null)
})

test('rejects branches, reversed edges, dangling nodes, and duplicate edge IDs', () => {
  const branch = makeGraph()
  branch.connections.push({ id: 'branch', source: 'node-2', target: 'node-4' })
  assert.equal(supportedStarterNodeOrder(branch), null)

  const reversed = makeGraph()
  reversed.connections[0] = { ...reversed.connections[0], source: 'node-1', target: 'node-0' }
  assert.equal(supportedStarterNodeOrder(reversed), null)

  const dangling = makeGraph()
  dangling.connections[0] = { ...dangling.connections[0], target: 'missing-node' }
  assert.equal(supportedStarterNodeOrder(dangling), null)

  const duplicateEdgeId = makeGraph()
  duplicateEdgeId.connections[1] = { ...duplicateEdgeId.connections[1], id: duplicateEdgeId.connections[0].id }
  assert.equal(supportedStarterNodeOrder(duplicateEdgeId), null)
})

test('palette only offers missing starter nodes and keeps tier agents on the route control', () => {
  const graph = makeGraph()
  assert.deepEqual(addableStarterNodeTypes(graph.nodes), ['ticket.normalize'])

  const withoutVerifier = graph.nodes.filter((node) => node.type !== 'review.verify')
  assert.deepEqual(addableStarterNodeTypes(withoutVerifier), ['ticket.normalize', 'review.verify'])

  const routed = makeRoutedGraph()
  assert.deepEqual(addableStarterNodeTypes(routed.nodes.map((node) => ({
    ...node,
    routeLevels: node.type === 'ai.agent' ? ['N1'] : undefined,
  }))), ['ticket.normalize'])

  const withoutAgent = graph.nodes.filter((node) => node.type !== 'ai.agent')
  assert.deepEqual(addableStarterNodeTypes(withoutAgent), ['ticket.normalize', 'ai.agent'])
})
