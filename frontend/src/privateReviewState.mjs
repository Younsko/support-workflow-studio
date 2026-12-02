export function canActOnPrivateReview({ remoteSession, review, run, selectedCaseId }) {
  if (!remoteSession) return true
  return Boolean(run && run.case_id === selectedCaseId
    && review?.status === 'ready' && review.runId === run.id
    && review.approvalVersion === run.approval_version
    && review.sourceSnapshotHash === run.source_snapshot_hash)
}

export function clearPrivateCaseContent(items) {
  return items.map((item) => ({
    ...item,
    title: '',
    requester: '',
    category: '',
    tags: [],
    external_key: null,
    body: '',
    impact: '',
  }))
}

export function clearPrivateReviewContent(run) {
  if (!run) return run
  return {
    ...run,
    score: 0,
    category: '',
    urgency: '',
    support_level: null,
    support_route_reason: '',
    confidence: 0,
    draft: '',
    evidence: [],
    plan: [],
    plan_reviews: [],
    verifier_findings: [],
    reviewer_findings: [],
    work_lanes: [],
    council_options: [],
    stages: [],
    human_decision: null,
  }
}

export function bindPrivateReviewAutoLock({
  lock,
  documentTarget,
  windowTarget,
  setTimeoutFn,
  clearTimeoutFn,
  idleTimeoutMs = 5 * 60 * 1000,
}) {
  let timeout
  const clearIdleTimeout = () => {
    if (timeout !== undefined) clearTimeoutFn(timeout)
    timeout = undefined
  }
  const scheduleIdleLock = () => {
    clearIdleTimeout()
    if (documentTarget.visibilityState !== 'visible') return
    timeout = setTimeoutFn(() => {
      timeout = undefined
      lock()
    }, idleTimeoutMs)
  }
  const onVisibilityChange = () => {
    if (documentTarget.visibilityState === 'hidden') {
      clearIdleTimeout()
      lock()
    } else {
      scheduleIdleLock()
    }
  }
  const onPageHide = () => {
    clearIdleTimeout()
    lock()
  }
  const activityEvents = ['pointerdown', 'pointermove', 'keydown', 'touchstart']

  documentTarget.addEventListener('visibilitychange', onVisibilityChange)
  windowTarget.addEventListener('pagehide', onPageHide)
  for (const eventName of activityEvents) {
    documentTarget.addEventListener(eventName, scheduleIdleLock)
  }
  scheduleIdleLock()

  return () => {
    clearIdleTimeout()
    documentTarget.removeEventListener('visibilitychange', onVisibilityChange)
    windowTarget.removeEventListener('pagehide', onPageHide)
    for (const eventName of activityEvents) {
      documentTarget.removeEventListener(eventName, scheduleIdleLock)
    }
  }
}

export function preservePrivateTicketContent(items, {
  remoteSession, activeSection, selectedCaseId, ticket, privateReviewLocked = false,
}) {
  if (!remoteSession) return items
  if (privateReviewLocked) return clearPrivateCaseContent(items)
  if (activeSection !== 'inbox' || !ticket
    || ticket.id !== selectedCaseId) return items
  return items.map((item) => item.id === ticket.id
    ? {
        ...item,
        title: ticket.title,
        requester: ticket.requester,
        category: ticket.category,
        tags: ticket.tags,
        external_key: ticket.external_key,
        body: ticket.body,
        impact: ticket.impact,
      }
    : item)
}
