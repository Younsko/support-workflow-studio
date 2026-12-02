export interface PrivateReviewRun { id: string; case_id: string }
export interface PrivateReviewTicket {
  id: string
  title: string
  requester: string
  category: string
  tags: string[]
  external_key?: string | null
  body: string
  impact: string
}
export interface PrivateCaseContent {
  id: string
  title: string
  requester: string
  category: string
  tags: string[]
  external_key?: string | null
  body: string
  impact: string
}

export function canActOnPrivateReview(args: {
  remoteSession: boolean
  review?: { status: string; runId?: string }
  run: PrivateReviewRun | null
  selectedCaseId: string
}): boolean

export function clearPrivateCaseContent<T extends PrivateCaseContent>(items: T[]): T[]

export function clearPrivateReviewContent<T extends {
  category: string
  urgency: string
  support_level: string | null
  support_route_reason: string
  confidence: number
  draft: string
  evidence: unknown[]
  plan: string[]
  plan_reviews: unknown[]
  verifier_findings: string[]
  reviewer_findings: unknown[]
  work_lanes: unknown[]
  council_options: unknown[]
  stages: unknown[]
  human_decision?: string | null
}>(run: T | null): T | null

export function bindPrivateReviewAutoLock(options: {
  lock: () => void
  documentTarget: EventTarget & { visibilityState: string }
  windowTarget: EventTarget
  setTimeoutFn: (callback: () => void, delayMs: number) => number
  clearTimeoutFn: (handle: number) => void
  idleTimeoutMs?: number
}): () => void

export function preservePrivateTicketContent<T extends PrivateCaseContent>(
  items: T[], args: {
    remoteSession: boolean
    activeSection: string
    selectedCaseId: string
    ticket: PrivateReviewTicket | null
    privateReviewLocked?: boolean
  },
): T[]
