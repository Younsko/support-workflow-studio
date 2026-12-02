import assert from 'node:assert/strict'
import test from 'node:test'
import { addWorkflowConnection, availableWorkflowNodeTypes, topologicalWorkflowOrder } from '../src/workflowGraphModel.ts'

const nodes = [
  { id: 'ticket', type: 'ticket.trigger' },
  { id: 'triage', type: 'support.triage' },
  { id: 'agent-a', type: 'ai.agent' },
  { id: 'agent-b', type: 'ai.agent' },
  { id: 'verify', type: 'review.verify' },
  { id: 'approval', type: 'review.human_approval' },
  { id: 'publish', type: 'itsm.publish' },
]

test('orders a routed workflow with fan-out and a rejoin deterministically', () => {
  const graph = {
    trigger_node_id: 'ticket', nodes,
    connections: [
      { id: 'e1', source: 'ticket', target: 'triage' },
      { id: 'e2', source: 'triage', target: 'agent-a', condition: 'support_level:N1' },
      { id: 'e3', source: 'triage', target: 'agent-b', condition: 'support_level:N2' },
      { id: 'e4', source: 'agent-a', target: 'verify' },
      { id: 'e5', source: 'agent-b', target: 'verify' },
      { id: 'e6', source: 'verify', target: 'approval' },
      { id: 'e7', source: 'approval', target: 'publish' },
    ],
  }
  assert.deepEqual(topologicalWorkflowOrder(graph), [
    'ticket', 'triage', 'agent-a', 'agent-b', 'verify', 'approval', 'publish',
  ])
})

test('rejects cycles, dangling edges, duplicate identifiers, and unknown nodes', () => {
  const graph = {
    trigger_node_id: 'ticket',
    nodes: [nodes[0], nodes[1]],
    connections: [{ id: 'e1', source: 'ticket', target: 'triage' }],
  }
  assert.deepEqual(topologicalWorkflowOrder(graph), ['ticket', 'triage'])
  assert.equal(topologicalWorkflowOrder({
    ...graph, connections: [
      ...graph.connections,
      { id: 'e2', source: 'triage', target: 'ticket' },
    ],
  }), null)
  assert.equal(topologicalWorkflowOrder({
    ...graph, connections: [{ id: 'e1', source: 'ticket', target: 'missing' }],
  }), null)
  assert.equal(topologicalWorkflowOrder({
    ...graph, connections: [...graph.connections, { id: 'e1', source: 'ticket', target: 'triage' }],
  }), null)
  assert.equal(topologicalWorkflowOrder({
    ...graph, nodes: [...graph.nodes, { id: 'custom', type: 'custom.python' }],
  }), null)
})

test('adding a connection rejects cycles, invalid routes, and duplicate edges', () => {
  const graph = {
    trigger_node_id: 'ticket',
    nodes: [nodes[0], nodes[1], nodes[2], nodes[4], nodes[5]],
    connections: [
      { id: 'e1', source: 'ticket', target: 'triage' },
      { id: 'e2', source: 'triage', target: 'agent-a' },
      { id: 'e3', source: 'agent-a', target: 'verify' },
    ],
  }
  assert.equal(addWorkflowConnection(graph, { id: 'cycle', source: 'verify', target: 'ticket' }), null)
  assert.equal(addWorkflowConnection(graph, { id: 'bad-route', source: 'triage', target: 'agent-a', condition: 'support_level:N1' }), null)
  assert.equal(addWorkflowConnection(graph, { id: 'duplicate', source: 'ticket', target: 'triage' }), null)
  assert.deepEqual(
    addWorkflowConnection(graph, { id: 'e4', source: 'verify', target: 'approval' }),
    [...graph.connections, { id: 'e4', source: 'verify', target: 'approval' }],
  )
})

test('adding support routes requires the route vocabulary and a consistent branch', () => {
  const graph = {
    trigger_node_id: 'ticket',
    nodes: [nodes[0], { id: 'knowledge', type: 'knowledge.search' }, nodes[2]],
    connections: [],
  }
  assert.deepEqual(
    addWorkflowConnection(graph, {
      id: 'n1', source: 'knowledge', target: 'agent-a', condition: 'support_level:N1',
    }),
    [{ id: 'n1', source: 'knowledge', target: 'agent-a', condition: 'support_level:N1' }],
  )
  assert.equal(addWorkflowConnection({
    ...graph,
    connections: [{ id: 'always', source: 'knowledge', target: 'agent-a' }],
  }, { id: 'n1', source: 'knowledge', target: 'agent-a', condition: 'support_level:N1' }), null)
  assert.equal(addWorkflowConnection({
    ...graph,
    connections: [{ id: 'existing-n1', source: 'knowledge', target: 'agent-a', condition: 'support_level:N1' }],
  }, { id: 'duplicate-n1', source: 'knowledge', target: 'agent-a', condition: 'support_level:N1' }), null)
  assert.equal(addWorkflowConnection(graph, {
    id: 'unknown-condition', source: 'knowledge', target: 'agent-a', condition: 'priority:high',
  }), null)
})

test('step library hides duplicates the current runner cannot execute', () => {
  assert.deepEqual(availableWorkflowNodeTypes([
    'ticket.trigger',
    'ticket.normalize',
    'support.triage',
    'knowledge.search',
    'ai.agent',
    'review.verify',
    'review.human_approval',
    'itsm.publish',
  ]), [])
})

test('step library offers missing supported stages and a single agent slot', () => {
  assert.deepEqual(availableWorkflowNodeTypes([
    'ticket.trigger',
    'support.triage',
    'knowledge.search',
    'review.human_approval',
    'itsm.publish',
  ]), ['ticket.normalize', 'ai.agent', 'review.verify'])
})

test('support-level routes use route settings instead of a duplicate agent step', () => {
  assert.deepEqual(availableWorkflowNodeTypes([
    'ticket.trigger',
    'ai.agent',
    'review.human_approval',
    'itsm.publish',
  ], true), ['ticket.normalize', 'support.triage', 'knowledge.search', 'review.verify'])
})
