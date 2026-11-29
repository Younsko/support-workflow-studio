import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/workspaceRequestGate.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { WorkspaceRequestGate } = module.exports

test('session invalidation aborts pending requests and makes their results stale', () => {
  const gate = new WorkspaceRequestGate()
  const caseRequest = gate.begin()
  const auditRequest = gate.begin()

  assert.equal(gate.isCurrent(caseRequest), true)
  assert.equal(gate.isCurrent(auditRequest), true)
  gate.invalidate()

  assert.equal(caseRequest.controller.signal.aborted, true)
  assert.equal(auditRequest.controller.signal.aborted, true)
  assert.equal(gate.isCurrent(caseRequest), false)
  assert.equal(gate.isCurrent(auditRequest), false)
})

test('finishing one request does not invalidate sibling or subsequent requests', () => {
  const gate = new WorkspaceRequestGate()
  const first = gate.begin()
  const second = gate.begin()
  gate.finish(first)

  assert.equal(gate.isCurrent(first), true)
  assert.equal(gate.isCurrent(second), true)
  const later = gate.begin()
  assert.equal(gate.isCurrent(later), true)
})
