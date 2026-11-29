export type RunnerContinuation = {
  workspaceId: string
  runnerId: string
}

const RESOURCE_ID = /^[A-Za-z0-9_-]{1,64}$/
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]'])

export function parseRunnerContinuation(search: string): RunnerContinuation | null {
  const params = new URLSearchParams(search)
  const workspaceId = params.get('continue_workspace')
  const runnerId = params.get('continue_runner')
  if (!workspaceId && !runnerId) return null
  if (!workspaceId || !runnerId || !RESOURCE_ID.test(workspaceId) || !RESOURCE_ID.test(runnerId)) return null
  return { workspaceId, runnerId }
}

export function buildRunnerPortalUrl(
  controlPlaneApiUrl: string,
  workspaceId: string,
  runnerId: string,
): string {
  if (!RESOURCE_ID.test(workspaceId) || !RESOURCE_ID.test(runnerId)) {
    throw new Error('The workspace runner identity is invalid.')
  }
  const url = new URL('/', controlPlaneApiUrl)
  if (url.username || url.password || url.hash || url.search
    || (url.protocol !== 'https:' && !(url.protocol === 'http:' && LOOPBACK_HOSTS.has(url.hostname)))) {
    throw new Error('The workspace control plane URL is invalid.')
  }
  url.searchParams.set('continue_workspace', workspaceId)
  url.searchParams.set('continue_runner', runnerId)
  return url.toString()
}
