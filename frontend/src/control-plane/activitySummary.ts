export type RunnerActivityEvent = {
  source?: string
  event_type?: string
  outcome?: string | null
}

export type RunnerActivitySummary = {
  decisions: number
  approved: number
  rejected: number
  edited: number
  published: number
  unknown: number
  failed: number
  simulated: number
}

export function summarizeRunnerActivity(
  events: readonly RunnerActivityEvent[],
): RunnerActivitySummary {
  const summary: RunnerActivitySummary = {
    decisions: 0,
    approved: 0,
    rejected: 0,
    edited: 0,
    published: 0,
    unknown: 0,
    failed: 0,
    simulated: 0,
  }

  for (const event of events) {
    if (event.source !== 'runner') continue

    switch (event.event_type) {
      case 'decision.approved':
        summary.approved += 1
        summary.decisions += 1
        break
      case 'decision.rejected':
        summary.rejected += 1
        summary.decisions += 1
        break
      case 'draft.edited':
        summary.edited += 1
        summary.decisions += 1
        break
      case 'publish.succeeded':
        if (event.outcome === 'published') summary.published += 1
        if (event.outcome === 'simulated') summary.simulated += 1
        break
      case 'publish.simulated':
        summary.simulated += 1
        break
      case 'publish.unknown':
        summary.unknown += 1
        break
      case 'publish.failed':
        summary.failed += 1
        break
    }
  }

  return summary
}
