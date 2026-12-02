export type RunnerActivityEvent = { source?: string; event_type?: string; outcome?: string | null; model_calls_delta?: number | null }
export type RunnerActivitySummary = { decisions: number; approved: number; rejected: number; edited: number; published: number; unknown: number; failed: number; simulated: number; modelCalls: number }
export function summarizeRunnerActivity(events: readonly RunnerActivityEvent[]): RunnerActivitySummary
