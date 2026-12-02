import assert from 'node:assert/strict'
import test from 'node:test'
import {
  bindPrivateReviewAutoLock,
  canActOnPrivateReview,
  clearPrivateCaseContent,
  clearPrivateReviewContent,
  preservePrivateTicketContent,
} from '../src/privateReviewState.mjs'

function fakeTimers() {
  let nextId = 0
  const pending = new Map()
  const cleared = []
  return {
    pending,
    cleared,
    setTimeoutFn(callback, delayMs) {
      const id = ++nextId
      pending.set(id, { callback, delayMs })
      return id
    },
    clearTimeoutFn(id) {
      cleared.push(id)
      pending.delete(id)
    },
    run(id) {
      const timer = pending.get(id)
      assert.ok(timer, `timer ${id} should be pending`)
      pending.delete(id)
      timer.callback()
    },
  }
}

test('review readiness must match both the active run and selected ticket', () => {
  const review = { status: 'ready', runId: 'run-1', approvalVersion: 4, sourceSnapshotHash: 'snapshot-a' }
  const run = { id: 'run-1', case_id: 'case-1', approval_version: 4, source_snapshot_hash: 'snapshot-a' }
  assert.equal(canActOnPrivateReview({ remoteSession: true, review, run, selectedCaseId: 'case-1' }), true)
  assert.equal(canActOnPrivateReview({ remoteSession: true, review, run: { ...run, id: 'run-2' }, selectedCaseId: 'case-1' }), false)
  assert.equal(canActOnPrivateReview({ remoteSession: true, review, run, selectedCaseId: 'case-2' }), false)
  assert.equal(canActOnPrivateReview({ remoteSession: true, review, run: { ...run, approval_version: 5 }, selectedCaseId: 'case-1' }), false)
  assert.equal(canActOnPrivateReview({ remoteSession: true, review, run: { ...run, source_snapshot_hash: 'snapshot-b' }, selectedCaseId: 'case-1' }), false)
  assert.equal(canActOnPrivateReview({ remoteSession: false, review, run: null, selectedCaseId: '' }), true)
})

test('clearing remote content removes drafts and ticket detail even after a final decision', () => {
  const cases = [
    { id: 'case-1', title: 'Private title', requester: 'Private requester', category: 'Private category', tags: ['Private tag'], external_key: 'SEC-1', body: 'Private ticket', impact: 'Private impact' },
    { id: 'case-2', title: 'Private other title', requester: 'Other requester', category: 'Other category', tags: ['Other tag'], external_key: 'SEC-2', body: 'Other body', impact: 'Other impact' },
  ]
  assert.deepEqual(clearPrivateCaseContent(cases), [
    { id: 'case-1', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
    { id: 'case-2', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
  ])
})

test('locking a private review clears decrypted content and retains safe run metadata', () => {
  const run = {
    id: 'run-1', case_id: 'case-1', status: 'awaiting_human', score: 9.5,
    category: 'Access', urgency: 'High', support_level: 'N3+',
    support_route_reason: 'Potential account compromise', confidence: 0.95,
    draft: 'Private draft', evidence: [{ excerpt: 'Private evidence' }],
    plan: ['Private plan'], plan_reviews: [{ findings: ['Private plan review'] }],
    verifier_findings: ['Private verifier finding'],
    reviewer_findings: [{ findings: ['Private reviewer finding'] }],
    work_lanes: [{ finding: 'Private lane finding' }],
    council_options: [{ proposal: 'Private proposal' }],
    stages: [{ detail: 'Private stage detail' }], human_decision: 'approved',
  }
  assert.deepEqual(clearPrivateReviewContent(run), {
    id: 'run-1', case_id: 'case-1', status: 'awaiting_human', score: 0,
    category: '', urgency: '', support_level: null, support_route_reason: '', confidence: 0,
    draft: '', evidence: [], plan: [], plan_reviews: [], verifier_findings: [],
    reviewer_findings: [], work_lanes: [], council_options: [], stages: [],
    human_decision: null,
  })
})

test('auto-lock clears an open review when the tab is hidden and again after visible inactivity', () => {
  const documentTarget = new EventTarget()
  documentTarget.visibilityState = 'visible'
  const windowTarget = new EventTarget()
  const timers = fakeTimers()
  let locks = 0
  bindPrivateReviewAutoLock({
    lock: () => { locks += 1 },
    documentTarget,
    windowTarget,
    idleTimeoutMs: 300_000,
    setTimeoutFn: timers.setTimeoutFn,
    clearTimeoutFn: timers.clearTimeoutFn,
  })

  const initialTimer = [...timers.pending.keys()][0]
  assert.equal(timers.pending.get(initialTimer).delayMs, 300_000)
  documentTarget.visibilityState = 'hidden'
  documentTarget.dispatchEvent(new Event('visibilitychange'))
  assert.equal(locks, 1)
  assert.equal(timers.pending.size, 0)

  documentTarget.visibilityState = 'visible'
  documentTarget.dispatchEvent(new Event('visibilitychange'))
  const idleTimer = [...timers.pending.keys()][0]
  timers.run(idleTimer)
  assert.equal(locks, 2)
})

test('auto-lock resets after activity, locks on pagehide, and removes listeners when disposed', () => {
  const documentTarget = new EventTarget()
  documentTarget.visibilityState = 'visible'
  const windowTarget = new EventTarget()
  const timers = fakeTimers()
  let locks = 0
  const dispose = bindPrivateReviewAutoLock({
    lock: () => { locks += 1 },
    documentTarget,
    windowTarget,
    setTimeoutFn: timers.setTimeoutFn,
    clearTimeoutFn: timers.clearTimeoutFn,
  })
  const initialTimer = [...timers.pending.keys()][0]
  documentTarget.dispatchEvent(new Event('pointermove'))
  assert.equal(timers.pending.size, 1)
  const resetTimer = [...timers.pending.keys()][0]
  assert.notEqual(resetTimer, initialTimer)
  assert.ok(timers.cleared.includes(initialTimer))

  windowTarget.dispatchEvent(new Event('pagehide'))
  assert.equal(locks, 1)
  assert.equal(timers.pending.size, 0)
  dispose()
  documentTarget.visibilityState = 'hidden'
  documentTarget.dispatchEvent(new Event('visibilitychange'))
  assert.equal(locks, 1)
})

test('monitor refresh preserves only the active decrypted ticket while reviewing in the inbox', () => {
  const refreshed = [
    { id: 'case-1', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
    { id: 'case-2', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
  ]
  const ticket = { id: 'case-1', title: 'Private title', requester: 'Private requester', category: 'Private category', tags: ['Private tag'], external_key: 'SEC-1', body: 'Decrypted body', impact: 'Decrypted impact' }
  assert.deepEqual(preservePrivateTicketContent(refreshed, {
    remoteSession: true, activeSection: 'inbox', selectedCaseId: 'case-1', ticket,
  }), [
    { id: 'case-1', title: 'Private title', requester: 'Private requester', category: 'Private category', tags: ['Private tag'], external_key: 'SEC-1', body: 'Decrypted body', impact: 'Decrypted impact' },
    { id: 'case-2', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
  ])
  assert.equal(preservePrivateTicketContent(refreshed, {
    remoteSession: true, activeSection: 'signals', selectedCaseId: 'case-1', ticket,
  }), refreshed)
})

test('a locked review stays free of private ticket fields after queue refresh', () => {
  const refreshed = [
    { id: 'case-1', title: 'Server title', requester: 'Server requester', category: 'Server category', tags: ['Server tag'], external_key: 'SEC-1', body: 'Server body', impact: 'Server impact' },
    { id: 'case-2', title: 'Another title', requester: 'Another requester', category: 'Another category', tags: ['Another tag'], external_key: 'SEC-2', body: 'Another body', impact: 'Another impact' },
  ]
  const result = preservePrivateTicketContent(refreshed, {
    remoteSession: true,
    activeSection: 'inbox',
    selectedCaseId: 'case-1',
    ticket: { id: 'case-1', title: 'Decrypted title', requester: 'Decrypted requester', category: 'Decrypted category', tags: ['Decrypted tag'], external_key: 'SEC-1', body: 'Decrypted body', impact: 'Decrypted impact' },
    privateReviewLocked: true,
  })
  assert.deepEqual(result, [
    { id: 'case-1', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
    { id: 'case-2', title: '', requester: '', category: '', tags: [], external_key: null, body: '', impact: '' },
  ])
})
