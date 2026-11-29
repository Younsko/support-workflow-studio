import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/runnerHandoff.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const {
  RUNNER_HANDOFF_CREDENTIAL,
  RUNNER_HANDOFF_READY,
  getRunnerHandoffCredentialMessage,
  runnerHandoffNonce,
  validRunnerHandoffBinding,
  validRunnerHandoffCredential,
  validRunnerHandoffReadyMessage,
} = module.exports

const binding = {
  nonce: 'a'.repeat(43),
  workspaceId: 'b'.repeat(32),
  runnerId: 'c'.repeat(32),
  origin: 'https://runner.example.test',
}
const credential = {
  type: RUNNER_HANDOFF_CREDENTIAL,
  nonce: binding.nonce,
  workspace_id: binding.workspaceId,
  runner_id: binding.runnerId,
  handoff_code: 'single-use-handoff-code-abcdefghijklmnopqrstuvwxyz123456',
  expires_at: 1_800_000_050_000,
}

test('the runner handoff requires the expected binding and an unguessable nonce', () => {
  assert.equal(runnerHandoffNonce(`#sws-runner-handoff=${binding.nonce}`), binding.nonce)
  assert.equal(runnerHandoffNonce(`#sws-runner-handoff=${binding.nonce}&extra=1`), null)
  assert.equal(validRunnerHandoffBinding({ ...credential, type: RUNNER_HANDOFF_READY }, binding), true)
  assert.equal(validRunnerHandoffBinding({ ...credential, runner_id: 'd'.repeat(32) }, binding), false)
  assert.equal(validRunnerHandoffBinding({ ...credential, nonce: 'short' }, binding), false)
})

test('runner handoff codes are origin-bound, workspace-bound, and short lived', () => {
  assert.equal(validRunnerHandoffCredential(credential, binding, binding.origin, 1_800_000_000_000), true)
  assert.equal(validRunnerHandoffCredential(credential, binding, 'https://attacker.example', 1_800_000_000_000), false)
  assert.equal(validRunnerHandoffCredential({ ...credential, workspace_id: 'd'.repeat(32) }, binding, binding.origin, 1_800_000_000_000), false)
  assert.equal(validRunnerHandoffCredential({ ...credential, expires_at: 1_800_000_000_000 }, binding, binding.origin, 1_800_000_000_000), false)
  assert.equal(validRunnerHandoffCredential({ ...credential, expires_at: 1_800_120_001_000 }, binding, binding.origin, 1_800_000_000_000), false)
  assert.equal(validRunnerHandoffCredential({ ...credential, handoff_code: 'x'.repeat(129) }, binding, binding.origin, 1_800_000_000_000), false)
})

test('handoff listeners require the expected popup source and exact origin', () => {
  const popup = {}
  const ready = { type: RUNNER_HANDOFF_READY, nonce: binding.nonce, workspace_id: binding.workspaceId, runner_id: binding.runnerId }
  const runnerBinding = { ...binding, origin: 'https://control.example.test' }
  assert.equal(validRunnerHandoffReadyMessage(ready, popup, popup, binding.origin, binding), true)
  assert.equal(validRunnerHandoffReadyMessage(ready, {}, popup, binding.origin, binding), false)
  assert.equal(validRunnerHandoffReadyMessage(ready, popup, popup, 'https://attacker.example', binding), false)

  const delivered = { ...credential }
  assert.equal(getRunnerHandoffCredentialMessage(delivered, popup, popup, runnerBinding.origin, runnerBinding, 1_800_000_000_000)?.handoff_code, credential.handoff_code)
  assert.equal(getRunnerHandoffCredentialMessage(delivered, {}, popup, runnerBinding.origin, runnerBinding, 1_800_000_000_000), null)
  assert.equal(getRunnerHandoffCredentialMessage(delivered, popup, popup, binding.origin, runnerBinding, 1_800_000_000_000), null)
})
