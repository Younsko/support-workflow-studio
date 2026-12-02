import assert from 'node:assert/strict'
import test from 'node:test'
import { reorderLinearNodes } from '../src/linearReorder.ts'

const nodes = [
  { id: 'trigger', kind: 'trigger' },
  { id: 'normalize', kind: 'normalize' },
  { id: 'agent', kind: 'agent' },
  { id: 'approval', kind: 'approval' },
]

test('moves a step before or after a target without mutating the source', () => {
  assert.deepEqual(reorderLinearNodes(nodes, 'approval', 'agent', 'before').map((node) => node.id), [
    'trigger', 'normalize', 'approval', 'agent',
  ])
  assert.deepEqual(reorderLinearNodes(nodes, 'normalize', 'approval', 'after').map((node) => node.id), [
    'trigger', 'agent', 'approval', 'normalize',
  ])
  assert.deepEqual(nodes.map((node) => node.id), ['trigger', 'normalize', 'agent', 'approval'])
})

test('keeps the trigger pinned and ignores missing, identical, or no-op drops', () => {
  assert.equal(reorderLinearNodes(nodes, 'trigger', 'agent', 'after'), nodes)
  assert.equal(reorderLinearNodes(nodes, 'agent', 'trigger', 'before'), nodes)
  assert.equal(reorderLinearNodes(nodes, 'missing', 'agent', 'before'), nodes)
  assert.equal(reorderLinearNodes(nodes, 'agent', 'agent', 'after'), nodes)
  assert.equal(reorderLinearNodes(nodes, 'normalize', 'agent', 'before'), nodes)
})
