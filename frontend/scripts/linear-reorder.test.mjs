import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/linearReorder.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { reorderLinearNodes } = module.exports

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
