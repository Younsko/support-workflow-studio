import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/control-plane/runnerSelection.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { activeSetupRunners, availableSupportRunners, hasRecentHeartbeat, selectSetupRunner, runnerSupportUrl, runnerAppAccess, selectableRunnersForRole } = module.exports

const now = Date.parse('2026-11-26T12:00:00.000Z')
const runners = [
  { id: 'revoked', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: '2026-11-20T00:00:00.000Z' },
  { id: 'expired', expires_at: '2026-11-26T11:59:59.000Z', revoked_at: null },
  { id: 'valid-first', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: null },
  { id: 'valid-second', expires_at: '2026-12-02T00:00:00.000Z', revoked_at: null },
]

test('only unrevoked, unexpired runners can be selected for setup', () => {
  assert.deepEqual(activeSetupRunners(runners, now).map((runner) => runner.id), ['valid-first', 'valid-second'])
})

test('keeps a selected active runner and falls back to another active runner', () => {
  assert.equal(selectSetupRunner(runners, 'valid-second', now)?.id, 'valid-second')
  assert.equal(selectSetupRunner(runners, 'revoked', now)?.id, 'valid-first')
})

test('returns no setup runner when every registration is unusable', () => {
  assert.equal(selectSetupRunner(runners.slice(0, 2), 'expired', now), null)
  assert.equal(selectSetupRunner([], '', now), null)
})

test('fails closed for an invalid expiry timestamp', () => {
  const malformed = [{ id: 'invalid', expires_at: 'not-a-date', revoked_at: null }]
  assert.deepEqual(activeSetupRunners(malformed, now), [])
})

test('reports recent heartbeats but rejects stale, malformed, and far-future timestamps', () => {
  assert.equal(hasRecentHeartbeat(new Date(now - 60_000).toISOString(), now), true)
  assert.equal(hasRecentHeartbeat(new Date(now - 5 * 60_000).toISOString(), now), false)
  assert.equal(hasRecentHeartbeat('not-a-date', now), false)
  assert.equal(hasRecentHeartbeat(null, now), false)
  assert.equal(hasRecentHeartbeat(new Date(now + 6 * 60_000).toISOString(), now), false)
  assert.equal(hasRecentHeartbeat(new Date(now + 2 * 60_000).toISOString(), now), true)
})

test('members only get unrevoked, unexpired runners with a recent heartbeat and safe app URL', () => {
  const configured = [
    { id: 'ready', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: null, last_heartbeat_at: new Date(now - 30_000).toISOString(), app_url: 'https://support.example.com' },
    { id: 'stale', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: null, last_heartbeat_at: new Date(now - 6 * 60_000).toISOString(), app_url: 'https://stale.example.com' },
    { id: 'no-url', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: null, last_heartbeat_at: new Date(now - 30_000).toISOString(), app_url: null },
    { id: 'unsafe-url', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: null, last_heartbeat_at: new Date(now - 30_000).toISOString(), app_url: 'http://support.example.com' },
    { id: 'revoked-ready', expires_at: '2026-12-01T00:00:00.000Z', revoked_at: '2026-11-20T00:00:00.000Z', last_heartbeat_at: new Date(now - 30_000).toISOString(), app_url: 'https://revoked.example.com' },
    { id: 'expired-ready', expires_at: '2026-11-26T11:59:59.000Z', revoked_at: null, last_heartbeat_at: new Date(now - 30_000).toISOString(), app_url: 'https://expired.example.com' },
  ]
  assert.deepEqual(availableSupportRunners(configured, now).map((runner) => runner.id), ['ready'])
  assert.deepEqual(selectableRunnersForRole('Operator', configured, now).map((runner) => runner.id), ['ready'])
  assert.deepEqual(selectableRunnersForRole('Viewer', configured, now).map((runner) => runner.id), ['ready'])
  assert.deepEqual(selectableRunnersForRole('Builder', configured, now).map((runner) => runner.id), ['ready'])
  assert.deepEqual(selectableRunnersForRole('Approver', configured, now).map((runner) => runner.id), ['ready'])
  assert.deepEqual(selectableRunnersForRole('Owner', configured, now).map((runner) => runner.id), ['ready', 'stale', 'no-url', 'unsafe-url'])
  assert.deepEqual(selectableRunnersForRole('Admin', configured, now).map((runner) => runner.id), ['ready', 'stale', 'no-url', 'unsafe-url'])
})

test('opens members at the support app and administrators at its setup view', () => {
  assert.deepEqual(runnerAppAccess('Viewer', 'https://support.example.com/'), {
    canConfigure: false,
    href: 'https://support.example.com',
  })
  assert.deepEqual(runnerAppAccess('Approver', 'https://support.example.com/'), {
    canConfigure: false,
    href: 'https://support.example.com',
  })
  for (const role of ['Owner', 'Admin']) {
    assert.deepEqual(runnerAppAccess(role, 'https://support.example.com/'), {
      canConfigure: true,
      href: 'https://support.example.com/?view=setup',
    })
  }
  assert.equal(runnerSupportUrl('https://support.example.com/runner/', true), 'https://support.example.com/runner?view=setup')
})

test('rejects unsafe runner app URLs before creating a link', () => {
  for (const value of [null, 'javascript:alert(1)', 'http://support.example.com', 'https://user:password@support.example.com', 'https://support.example.com/?token=secret', 'https://support.example.com/#private']) {
    assert.equal(runnerSupportUrl(value), null)
  }
  assert.equal(runnerSupportUrl('http://localhost:8000'), 'http://localhost:8000')
  assert.equal(runnerSupportUrl('http://127.0.0.1:8000', true), 'http://127.0.0.1:8000/?view=setup')
})
