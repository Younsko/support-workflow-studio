export type SetupRunner = {
  id: string
  expires_at: string
  revoked_at: string | null
}

export type WorkspaceRunner = SetupRunner & {
  last_heartbeat_at: string | null
  app_url: string | null
}

export function hasRecentHeartbeat(
  value: string | null,
  now = Date.now(),
  maxAgeMs = 5 * 60 * 1000,
  maxClockSkewMs = 5 * 60 * 1000,
): boolean {
  if (value === null) return false
  const timestamp = Date.parse(value)
  if (!Number.isFinite(timestamp)) return false
  const age = now - timestamp
  return age < maxAgeMs && age >= -maxClockSkewMs
}

export function activeSetupRunners<T extends SetupRunner>(
  runners: readonly T[],
  now = Date.now(),
): T[] {
  return runners.filter((runner) => {
    const expiresAt = Date.parse(runner.expires_at)
    return !runner.revoked_at && Number.isFinite(expiresAt) && expiresAt > now
  })
}

export function selectSetupRunner<T extends SetupRunner>(
  runners: readonly T[],
  selectedId: string,
  now = Date.now(),
): T | null {
  const active = activeSetupRunners(runners, now)
  return active.find((runner) => runner.id === selectedId) ?? active[0] ?? null
}

export function runnerSupportUrl(value: string | null, openSetup = false): string | null {
  if (!value) return null
  try {
    const url = new URL(value)
    const loopback = new Set(['localhost', '127.0.0.1', '[::1]']).has(url.hostname)
    if (
      url.username || url.password || url.search || url.hash ||
      (url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))
    ) return null
    const safeUrl = url.toString().replace(/\/$/, '')
    if (!openSetup) return safeUrl
    const setupUrl = new URL(safeUrl)
    setupUrl.searchParams.set('view', 'setup')
    return setupUrl.toString()
  } catch {
    return null
  }
}

export function availableSupportRunners<T extends WorkspaceRunner>(
  runners: readonly T[],
  now = Date.now(),
): T[] {
  return activeSetupRunners(runners, now).filter((runner) =>
    hasRecentHeartbeat(runner.last_heartbeat_at, now) && runnerSupportUrl(runner.app_url) !== null,
  )
}

export function canManageRunner(role: string | undefined): boolean {
  return role === 'Owner' || role === 'Admin'
}

export function selectableRunnersForRole<T extends WorkspaceRunner>(
  role: string | undefined,
  runners: readonly T[],
  now = Date.now(),
): T[] {
  return canManageRunner(role)
    ? activeSetupRunners(runners, now)
    : availableSupportRunners(runners, now)
}

export function runnerAppAccess(role: string | undefined, value: string | null): {
  canConfigure: boolean
  href: string | null
} {
  const canConfigure = canManageRunner(role)
  return { canConfigure, href: runnerSupportUrl(value, canConfigure) }
}
