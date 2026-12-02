import assert from 'node:assert/strict'
import test from 'node:test'
import {
  clearPublishedRunIdempotency,
  ensurePublishedRunIdempotency,
  readPublishedRunIdempotency,
  savePublishedRunIdempotency,
} from '../src/publishedRunIdempotency.mjs'

const binding = {
  caseId: 'JSM-1042',
  workflowId: 'support-triage',
  workflowVersion: 3,
  workflowContentHash: 'a'.repeat(64),
  executionMode: 'live',
  candidateCount: 2,
  includeModelCouncil: false,
}

test('creates a new key for a published run binding', () => {
  const record = ensurePublishedRunIdempotency(null, binding, () => 'key-one')

  assert.equal(record.key, 'key-one')
  assert.equal(typeof record.binding, 'string')
})

test('reuses the key when retrying the same request after an uncertain response', () => {
  const prior = ensurePublishedRunIdempotency(null, binding, () => 'key-one')
  const retried = ensurePublishedRunIdempotency(prior, binding, () => 'unexpected-new-key')

  assert.equal(retried, prior)
  assert.equal(retried.key, 'key-one')
})

test('creates a new key when the selected ticket changes', () => {
  const prior = ensurePublishedRunIdempotency(null, binding, () => 'key-one')
  const next = ensurePublishedRunIdempotency(
    prior,
    { ...binding, caseId: 'JSM-2048' },
    () => 'key-two',
  )

  assert.equal(next.key, 'key-two')
})

test('creates a new key when workflow version, mode, or execution options change', () => {
  const prior = ensurePublishedRunIdempotency(null, binding, () => 'key-one')
  const variants = [
    { workflowVersion: 4 },
    { workflowContentHash: 'b'.repeat(64) },
    { executionMode: 'synthetic_test' },
    { candidateCount: 3 },
    { includeModelCouncil: true },
    { workflowId: 'another-workflow' },
  ]

  for (const [index, variant] of variants.entries()) {
    const next = ensurePublishedRunIdempotency(
      prior,
      { ...binding, ...variant },
      () => `key-${index + 2}`,
    )
    assert.notEqual(next.key, prior.key)
  }
})

test('restores an uncertain request key after a page reload and clears it after success', () => {
  const values = new Map()
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  }
  const submitted = ensurePublishedRunIdempotency(null, binding, () => 'key-reload')
  savePublishedRunIdempotency(storage, submitted)
  const restored = readPublishedRunIdempotency(storage)

  assert.deepEqual(restored, submitted)
  assert.equal(
    ensurePublishedRunIdempotency(restored, binding, () => 'unexpected-new-key').key,
    'key-reload',
  )

  clearPublishedRunIdempotency(storage)
  assert.equal(readPublishedRunIdempotency(storage), null)
})

test('ignores corrupted or unsafe session storage entries', () => {
  const values = new Map()
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  }
  const key = 'support-workflow-studio-published-run-idempotency'

  values.set(key, '{broken-json')
  assert.equal(readPublishedRunIdempotency(storage), null)
  values.set(key, JSON.stringify({ binding: 'old-binding', key: 'unsafe key' }))
  assert.equal(readPublishedRunIdempotency(storage), null)
})
