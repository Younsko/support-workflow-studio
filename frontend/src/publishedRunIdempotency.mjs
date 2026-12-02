export function ensurePublishedRunIdempotency(current, binding, createKey) {
  const fingerprint = JSON.stringify([
    binding.caseId,
    binding.workflowId,
    binding.workflowVersion,
    binding.workflowContentHash,
    binding.executionMode,
    binding.candidateCount,
    binding.includeModelCouncil,
  ])

  if (current?.binding === fingerprint && current.key) return current
  return { binding: fingerprint, key: createKey() }
}

const storageKey = 'support-workflow-studio-published-run-idempotency'

export function readPublishedRunIdempotency(storage) {
  try {
    const raw = storage.getItem(storageKey)
    if (!raw || raw.length > 4096) return null
    const value = JSON.parse(raw)
    if (
      !value ||
      typeof value !== 'object' ||
      typeof value.binding !== 'string' ||
      value.binding.length > 2048 ||
      typeof value.key !== 'string' ||
      !/^[A-Za-z0-9._:-]{1,128}$/.test(value.key)
    ) return null
    return { binding: value.binding, key: value.key }
  } catch {
    return null
  }
}

export function savePublishedRunIdempotency(storage, value) {
  try {
    storage.setItem(storageKey, JSON.stringify(value))
  } catch {
    // The request remains safe within this page even when browser storage is unavailable.
  }
}

export function clearPublishedRunIdempotency(storage) {
  try {
    storage.removeItem(storageKey)
  } catch {
    // Clearing the in-memory ref remains effective for the current page.
  }
}
