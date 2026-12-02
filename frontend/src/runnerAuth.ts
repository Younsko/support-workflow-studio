import {
  RUNNER_HANDOFF_READY,
  getRunnerHandoffCredentialMessage,
  runnerHandoffNonce,
  type RunnerHandoffBinding,
  type RunnerHandoffCredential,
} from './runnerHandoff.ts'
import { buildRunnerPortalUrl } from './control-plane/runnerContinuation.ts'

type LocalAuthConfig = {
  enabled: boolean
  workspace_id?: string
  runner_id?: string
  control_plane_api_url?: string
}

type OidcConfig = {
  configured: boolean
  issuer: string | null
  client_id: string | null
  audience: string | null
}

type RunnerIdentity = { email: string; role: string; expires_at: number; workspace_id?: string; runner_id?: string; member_id?: string }

export type RunnerAuthSnapshot = {
  enabled: boolean
  authenticated: boolean
  email?: string
  role?: string
  workspaceId?: string
  runnerId?: string
  memberId?: string
  workspaceName?: string
  error?: string
  canSwitchAccount?: boolean
}

const LEGACY_BROWSER_CREDENTIALS = [
  'sws-support-oidc-access-token',
  'sws-support-oidc-access-expires-at',
  'sws-support-oidc-state',
  'sws-support-oidc-verifier',
  'sws-support-oidc-nonce',
  'sws-support-handoff-identity',
]
export const RUNNER_AUTH_REQUIRED_EVENT = 'support-runner-auth-required'
const SESSION_EXPIRED_MESSAGE = 'Your organization sign-in expired. Sign in again to reconnect the support runner.'

let localConfig: LocalAuthConfig | null = null
let oidcConfig: OidcConfig | null = null
let initialization: Promise<RunnerAuthSnapshot> | null = null
let cookieRunnerSession = false
let authenticationRequiredNotified = false

class RunnerAuthenticationRequired extends Error {}

function notifyRunnerAuthenticationRequired(message: string): void {
  if (authenticationRequiredNotified) return
  authenticationRequiredNotified = true
  window.dispatchEvent(new CustomEvent(RUNNER_AUTH_REQUIRED_EVENT, { detail: { message } }))
}

export function handleRunnerSessionResponse(status: number): boolean {
  if (status !== 401) return false
  signOutRunnerAuth()
  notifyRunnerAuthenticationRequired(SESSION_EXPIRED_MESSAGE)
  return true
}

function clearRunnerAuthState(): boolean {
  const hadCookieSession = cookieRunnerSession
  for (const key of LEGACY_BROWSER_CREDENTIALS) sessionStorage.removeItem(key)
  cookieRunnerSession = false
  return hadCookieSession
}

function controlPlaneUrl(path: string): string {
  if (!localConfig?.control_plane_api_url) throw new Error('The workspace control plane is not configured.')
  return `${localConfig.control_plane_api_url}${path}`
}

async function receiveControlPlaneHandoff(): Promise<RunnerHandoffCredential | null> {
  const nonce = runnerHandoffNonce(window.location.hash)
  if (!nonce || !localConfig?.control_plane_api_url || !localConfig.workspace_id || !localConfig.runner_id) return null
  history.replaceState({}, document.title, `${window.location.pathname}${window.location.search}`)
  const opener = window.opener
  if (!opener) return null
  const binding: RunnerHandoffBinding = {
    nonce,
    workspaceId: localConfig.workspace_id,
    runnerId: localConfig.runner_id,
    origin: new URL(localConfig.control_plane_api_url).origin,
  }
  return await new Promise<RunnerHandoffCredential | null>((resolve) => {
    let finished = false
    const finish = (credential: RunnerHandoffCredential | null = null) => {
      if (finished) return
      finished = true
      window.clearTimeout(timeout)
      window.removeEventListener('message', onMessage)
      window.opener = null
      resolve(credential)
    }
    const onMessage = (event: MessageEvent<unknown>) => {
      const data = getRunnerHandoffCredentialMessage(
        event.data, event.source, opener, event.origin, binding,
      )
      if (!data) return
      clearRunnerAuthState()
      void fetch('/api/auth/logout', { method: 'POST', cache: 'no-store' })
        .then((response) => finish(response.ok ? data : null))
        .catch(() => finish())
    }
    const timeout = window.setTimeout(() => finish(), 20_000)
    window.addEventListener('message', onMessage)
    opener.postMessage({
      type: RUNNER_HANDOFF_READY,
      nonce: binding.nonce,
      workspace_id: binding.workspaceId,
      runner_id: binding.runnerId,
    }, binding.origin)
  })
}

function clearLegacyAuthorizationResponse(): void {
  const params = new URLSearchParams(window.location.search)
  if (!params.has('code') && !params.has('error')) return
  history.replaceState({}, document.title, `${window.location.pathname}${window.location.hash}`)
  clearRunnerAuthState()
}

function identitySnapshot(identity: RunnerIdentity): RunnerAuthSnapshot {
  if (!identity.email || !identity.role || !Number.isSafeInteger(identity.expires_at)
    || identity.expires_at * 1000 <= Date.now() + 30_000) {
    throw new RunnerAuthenticationRequired('The workspace runner session is invalid or expired.')
  }
  cookieRunnerSession = true
  authenticationRequiredNotified = false
  return {
    enabled: true, authenticated: true, email: identity.email, role: identity.role,
    workspaceId: identity.workspace_id, runnerId: identity.runner_id, memberId: identity.member_id,
  }
}

export function bootstrapRunnerAuth(): Promise<RunnerAuthSnapshot> {
  if (initialization) return initialization
  initialization = (async () => {
    try {
      const response = await fetch('/api/auth/config', { cache: 'no-store' })
      if (!response.ok) throw new Error('Support runner authentication configuration could not be loaded.')
      localConfig = await response.json() as LocalAuthConfig
      if (!localConfig.enabled) return { enabled: false, authenticated: true }
      if (!localConfig.control_plane_api_url || !localConfig.workspace_id || !localConfig.runner_id) {
        throw new Error('The support runner workspace configuration is incomplete.')
      }
      const authResponse = await fetch(controlPlaneUrl('/api/v1/auth/config'), { cache: 'no-store' })
      if (!authResponse.ok) throw new Error('The workspace identity configuration could not be loaded.')
      oidcConfig = await authResponse.json() as OidcConfig
      if (!oidcConfig.configured) throw new Error('The organization identity provider is not configured.')

      const runnerHandoff = await receiveControlPlaneHandoff()
      if (runnerHandoff) {
        const redemption = await fetch('/api/auth/runner-handoff/redeem', {
          method: 'POST',
          cache: 'no-store',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({ handoff_code: runnerHandoff.handoff_code }),
        })
        if (redemption.status === 401 || redemption.status === 403) {
          throw new RunnerAuthenticationRequired('The workspace runner handoff expired. Open the runner again from your workspace.')
        }
        if (!redemption.ok) throw new Error(`The runner could not redeem the workspace handoff (${redemption.status}).`)
        const identity = await redemption.json() as RunnerIdentity & {
          authenticated?: boolean
          workspace_id?: string
          runner_id?: string
        }
        if (identity.authenticated !== true
          || identity.workspace_id !== localConfig.workspace_id
          || identity.runner_id !== localConfig.runner_id) {
          throw new RunnerAuthenticationRequired('The workspace runner session is invalid.')
        }
        return identitySnapshot(identity)
      }

      const cookieResponse = await fetch('/api/auth/session', {
        cache: 'no-store',
        credentials: 'same-origin',
      })
      if (cookieResponse.ok) return identitySnapshot(await cookieResponse.json() as RunnerIdentity)
      if (cookieResponse.status !== 401) {
        throw new Error(`The workspace runner session could not be checked (${cookieResponse.status}).`)
      }
      clearLegacyAuthorizationResponse()
      clearRunnerAuthState()
      return { enabled: true, authenticated: false }
    } catch (error) {
      if (error instanceof RunnerAuthenticationRequired) {
        signOutRunnerAuth()
        return {
          enabled: true,
          authenticated: false,
          error: error.message,
          canSwitchAccount: true,
        }
      }
      return {
        enabled: Boolean(localConfig?.enabled),
        authenticated: false,
        error: error instanceof Error ? error.message : 'Support runner sign-in could not be completed.',
      }
    }
  })()
  return initialization
}

export async function signInToRunner(): Promise<void> {
  if (!localConfig?.enabled) return
  if (!oidcConfig?.configured || !localConfig.control_plane_api_url
    || !localConfig.workspace_id || !localConfig.runner_id) {
    throw new Error('The organization identity provider is not configured.')
  }
  const portalUrl = buildRunnerPortalUrl(
    localConfig.control_plane_api_url,
    localConfig.workspace_id,
    localConfig.runner_id,
  )
  window.location.assign(portalUrl)
}

export function signOutRunnerAuth(): void {
  if (clearRunnerAuthState()) {
    void fetch('/api/auth/logout', {
      method: 'POST',
      cache: 'no-store',
      credentials: 'same-origin',
    })
  }
}

export async function apiFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const inputUrl = input instanceof Request ? input.url : input.toString()
  const target = new URL(inputUrl, window.location.href)
  let runnerSessionUsed = false
  if (target.origin === window.location.origin && target.pathname.startsWith('/api/')) {
    try {
      if (localConfig?.enabled && !cookieRunnerSession) {
        throw new RunnerAuthenticationRequired('Sign in with your organization to connect this workspace runner.')
      }
    } catch (error) {
      if (error instanceof RunnerAuthenticationRequired) notifyRunnerAuthenticationRequired(error.message)
      throw error
    }
    runnerSessionUsed = Boolean(localConfig?.enabled && cookieRunnerSession)
  }
  const response = await fetch(input, {
    ...init,
    credentials: init.credentials ?? 'same-origin',
  })
  if (runnerSessionUsed) handleRunnerSessionResponse(response.status)
  return response
}
