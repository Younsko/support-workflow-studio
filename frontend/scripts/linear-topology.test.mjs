import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/linearTopology.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { buildStarterConnections, supportedStarterNodeOrder } = module.exports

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
    routeLevel: node.type === 'ai.agent' ? node.id.replace('agent-', '') : undefined,
  })))
  assert.ok(connections)
  assert.deepEqual(connections.filter((edge) => edge.condition).map((edge) => edge.condition), [
    'support_level:N1', 'support_level:N2', 'support_level:N3', 'support_level:N3+',
  ])
  assert.equal(connections.filter((edge) => edge.target === 'node-4' && !edge.condition).length, 4)
  assert.equal(connections.some((edge) => edge.target === 'node-4' && edge.condition), false)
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
