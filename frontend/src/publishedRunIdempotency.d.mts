export type PublishedRunBinding = {
  caseId: string
  workflowId: string
  workflowVersion: number
  workflowContentHash: string
  executionMode: 'live' | 'synthetic_test'
  candidateCount: number
  includeModelCouncil: boolean
}

export type PublishedRunIdempotency = { binding: string; key: string }

export type PublishedRunIdempotencyStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>

export function ensurePublishedRunIdempotency(
  current: PublishedRunIdempotency | null,
  binding: PublishedRunBinding,
  createKey: () => string,
): PublishedRunIdempotency

export function readPublishedRunIdempotency(
  storage: PublishedRunIdempotencyStorage | null,
): PublishedRunIdempotency | null

export function savePublishedRunIdempotency(
  storage: PublishedRunIdempotencyStorage | null,
  value: PublishedRunIdempotency,
): void

export function clearPublishedRunIdempotency(
  storage: PublishedRunIdempotencyStorage | null,
): void
