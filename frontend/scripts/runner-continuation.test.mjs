import assert from 'node:assert/strict'
import test from 'node:test'
import { buildRunnerPortalUrl, parseRunnerContinuation } from '../src/control-plane/runnerContinuation.ts'

test('the runner sign-in link carries only a validated workspace and runner selection', () => {
  const url = new URL(buildRunnerPortalUrl('https://control.example', 'workspace_1', 'runner-1'))
  assert.equal(url.origin, 'https://control.example')
  assert.equal(url.pathname, '/')
  assert.deepEqual(parseRunnerContinuation(url.search), {
    workspaceId: 'workspace_1', runnerId: 'runner-1',
  })
})

test('runner continuation rejects partial, malformed, and external control-plane URLs', () => {
  assert.equal(parseRunnerContinuation('?continue_workspace=workspace_1'), null)
  assert.equal(parseRunnerContinuation('?continue_workspace=%3Cscript%3E&continue_runner=runner-1'), null)
  assert.throws(() => buildRunnerPortalUrl('https://user:pass@control.example', 'w', 'r'))
  assert.throws(() => buildRunnerPortalUrl('http://control.example', 'w', 'r'))
})
