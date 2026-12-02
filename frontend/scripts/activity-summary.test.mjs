import assert from 'node:assert/strict'
import test from 'node:test'
import { summarizeRunnerActivity } from '../src/control-plane/activitySummary.mjs'

test('summarizes runner decisions, publication outcomes, and model request attempts', () => {
  const summary = summarizeRunnerActivity([
    { source: 'runner', event_type: 'decision.approved', model_calls_delta: 2 },
    { source: 'runner', event_type: 'decision.rejected' },
    { source: 'runner', event_type: 'draft.edited' },
    { source: 'runner', event_type: 'publish.succeeded', outcome: 'published', model_calls_delta: 1 },
    { source: 'runner', event_type: 'publish.unknown', outcome: 'unknown' },
    { source: 'runner', event_type: 'publish.failed', outcome: 'failed' },
    { source: 'runner', event_type: 'publish.succeeded', outcome: 'simulated' },
    { source: 'runner', event_type: 'publish.simulated', outcome: 'simulated' },
    { source: 'runner', event_type: 'workflow.started', model_calls_delta: 4 },
    { source: 'control_plane', event_type: 'decision.approved', model_calls_delta: 40 },
    { source: 'runner', event_type: 'workflow.started', model_calls_delta: -1 },
    { source: 'runner', event_type: 'workflow.started', model_calls_delta: 41 },
    { source: 'runner', event_type: 'workflow.started', model_calls_delta: 2.5 },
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
    modelCalls: 7,
  })
})

test('returns zero counts for an empty or unrelated event history', () => {
  assert.deepEqual(summarizeRunnerActivity([]), {
    decisions: 0, approved: 0, rejected: 0, edited: 0,
    published: 0, unknown: 0, failed: 0, simulated: 0, modelCalls: 0,
  })
  assert.equal(summarizeRunnerActivity([{ source: 'runner', event_type: 'workflow.started' }]).decisions, 0)
})
