import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/control-plane/activitySummary.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { summarizeRunnerActivity } = module.exports

test('summarizes only runner decisions and explicit publication outcomes', () => {
  const summary = summarizeRunnerActivity([
    { source: 'runner', event_type: 'decision.approved' },
    { source: 'runner', event_type: 'decision.rejected' },
    { source: 'runner', event_type: 'draft.edited' },
    { source: 'runner', event_type: 'publish.succeeded', outcome: 'published' },
    { source: 'runner', event_type: 'publish.unknown', outcome: 'unknown' },
    { source: 'runner', event_type: 'publish.failed', outcome: 'failed' },
    { source: 'runner', event_type: 'publish.succeeded', outcome: 'simulated' },
    { source: 'runner', event_type: 'publish.simulated', outcome: 'simulated' },
    { source: 'runner', event_type: 'workflow.started' },
    { source: 'control_plane', event_type: 'decision.approved' },
    { source: 'runner', event_type: 'publish.succeeded', outcome: 'not_started' },
  ])

  assert.deepEqual(summary, {
    decisions: 3,
    approved: 1,
    rejected: 1,
    edited: 1,
    published: 1,
    unknown: 1,
    failed: 1,
    simulated: 2,
  })
})

test('returns zero counts for an empty or unrelated event history', () => {
  assert.deepEqual(summarizeRunnerActivity([]), {
    decisions: 0,
    approved: 0,
    rejected: 0,
    edited: 0,
    published: 0,
    unknown: 0,
    failed: 0,
    simulated: 0,
  })
  assert.equal(
    summarizeRunnerActivity([{ source: 'runner', event_type: 'workflow.started' }]).decisions,
    0,
  )
})
