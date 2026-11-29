export type RunnerHandoffBinding = {
  nonce: string
  workspaceId: string
  runnerId: string
  origin: string
}

export type RunnerHandoffCredential = {
  nonce: string
  workspace_id: string
  runner_id: string
  handoff_code: string
  expires_at: number
}

export const RUNNER_HANDOFF_READY = 'sws-runner-handoff-ready'
export const RUNNER_HANDOFF_CREDENTIAL = 'sws-runner-handoff-credential'
const NONCE_PATTERN = /^[A-Za-z0-9_-]{32,64}$/
const RESOURCE_ID_PATTERN = /^[a-f0-9]{32}$/
const MAX_HANDOFF_CODE_LENGTH = 128
const MAX_HANDOFF_LIFETIME_MS = 2 * 60 * 1000

export function validRunnerHandoffBinding(value: unknown, binding: RunnerHandoffBinding): boolean {
  if (!value || typeof value !== 'object') return false
  const message = value as Record<string, unknown>
  return NONCE_PATTERN.test(binding.nonce)
    && RESOURCE_ID_PATTERN.test(binding.workspaceId)
    && RESOURCE_ID_PATTERN.test(binding.runnerId)
    && message.nonce === binding.nonce
    && message.workspace_id === binding.workspaceId
    && message.runner_id === binding.runnerId
}

export function validRunnerHandoffReadyMessage(
  value: unknown,
  eventSource: unknown,
  expectedSource: unknown,
  eventOrigin: string,
  binding: RunnerHandoffBinding,
): boolean {
  if (!value || typeof value !== 'object') return false
  const message = value as Record<string, unknown>
  return message.type === RUNNER_HANDOFF_READY
    && eventSource === expectedSource
    && eventOrigin === binding.origin
    && validRunnerHandoffBinding(message, binding)
}

export function validRunnerHandoffCredential(
  value: unknown,
  binding: RunnerHandoffBinding,
  sourceOrigin = binding.origin,
  now = Date.now(),
): value is RunnerHandoffCredential {
  if (!validRunnerHandoffBinding(value, binding) || !value || typeof value !== 'object') return false
  const message = value as Record<string, unknown>
  const expiry = message.expires_at
  return typeof message.handoff_code === 'string'
    && message.handoff_code.length >= 32
    && message.handoff_code.length <= MAX_HANDOFF_CODE_LENGTH
    && /^[A-Za-z0-9_-]+$/.test(message.handoff_code)
    && typeof expiry === 'number'
    && Number.isSafeInteger(expiry)
    && expiry > now + 30_000
    && expiry <= now + MAX_HANDOFF_LIFETIME_MS
    && NONCE_PATTERN.test(binding.nonce)
    && RESOURCE_ID_PATTERN.test(binding.workspaceId)
    && RESOURCE_ID_PATTERN.test(binding.runnerId)
    && sourceOrigin === binding.origin
}

export function getRunnerHandoffCredentialMessage(
  value: unknown,
  eventSource: unknown,
  expectedSource: unknown,
  eventOrigin: string,
  binding: RunnerHandoffBinding,
  now = Date.now(),
): RunnerHandoffCredential | null {
  if (eventSource !== expectedSource || !validRunnerHandoffCredential(value, binding, eventOrigin, now)) {
    return null
  }
  const message = value as Record<string, unknown>
  if (message.type !== RUNNER_HANDOFF_CREDENTIAL) return null
  return message as unknown as RunnerHandoffCredential
}

export function runnerHandoffNonce(hash: string): string | null {
  const match = /^#sws-runner-handoff=([A-Za-z0-9_-]{32,64})$/.exec(hash)
  return match?.[1] ?? null
}
