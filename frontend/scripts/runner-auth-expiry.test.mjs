import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/runnerAuth.ts', import.meta.url), 'utf8')
const handoffSource = readFileSync(new URL('../src/runnerHandoff.ts', import.meta.url), 'utf8')
const handoffCompiled = ts.transpileModule(handoffSource, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const handoffModule = { exports: {} }
new Function('module', 'exports', handoffCompiled)(handoffModule, handoffModule.exports)
const continuationSource = readFileSync(new URL('../src/control-plane/runnerContinuation.ts', import.meta.url), 'utf8')
const continuationCompiled = ts.transpileModule(continuationSource, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const continuationModule = { exports: {} }
new Function('module', 'exports', continuationCompiled)(continuationModule, continuationModule.exports)
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', 'require', compiled)(
  module,
  module.exports,
  (specifier) => {
    if (specifier === './runnerHandoff') return handoffModule.exports
    if (specifier === './control-plane/runnerContinuation') return continuationModule.exports
    throw new Error(`Unexpected test dependency: ${specifier}`)
  },
)
const { handleRunnerSessionResponse, RUNNER_AUTH_REQUIRED_EVENT } = module.exports

function installBrowserStubs() {
  const originals = new Map()
  const capture = (key, value) => {
    originals.set(key, Object.getOwnPropertyDescriptor(globalThis, key))
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value })
  }
  const values = new Map([
    ['sws-support-oidc-access-token', 'access-token'],
    ['sws-support-oidc-access-expires-at', '123'],
    ['sws-support-oidc-state', 'state'],
    ['sws-support-oidc-verifier', 'verifier'],
    ['sws-support-oidc-nonce', 'nonce'],
  ])
  const events = []
  capture('sessionStorage', {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  })
  capture('window', { dispatchEvent: (event) => { events.push(event); return true } })
  capture('CustomEvent', class CustomEvent {
    constructor(type, init = {}) { this.type = type; this.detail = init.detail }
  })
  return {
    events,
    values,
    restore() {
      for (const [key, descriptor] of originals) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor)
        else delete globalThis[key]
      }
    },
  }
}

test('an expired runner response clears browser credentials and requests sign-in', () => {
  const browser = installBrowserStubs()
  try {
    assert.equal(handleRunnerSessionResponse(401), true)
    assert.equal(handleRunnerSessionResponse(401), true)
    assert.equal(browser.values.size, 0)
    assert.equal(browser.events.length, 1)
    assert.equal(browser.events[0].type, RUNNER_AUTH_REQUIRED_EVENT)
    assert.equal(browser.events[0].detail.message, 'Your organization sign-in expired. Sign in again to reconnect the support runner.')
  } finally {
    browser.restore()
  }
})

test('a permission denial does not clear the session or force another sign-in', () => {
  const browser = installBrowserStubs()
  try {
    assert.equal(handleRunnerSessionResponse(403), false)
    assert.equal(browser.values.get('sws-support-oidc-access-token'), 'access-token')
    assert.equal(browser.events.length, 0)
  } finally {
    browser.restore()
  }
})

test('portal handoff never exposes its runner bearer token to frontend storage', () => {
  assert.match(source, /fetch\('\/api\/auth\/session'/)
  assert.match(source, /cookieRunnerSession = true/)
  assert.doesNotMatch(source, /runnerSession\.access_token/)
  assert.doesNotMatch(source, /sessionStorage\.(?:getItem|setItem)\(['"]sws-support-runner-session/)
})

test('runner reauthentication returns to the control plane instead of exchanging OIDC tokens in-browser', () => {
  assert.match(source, /buildRunnerPortalUrl\(/)
  assert.doesNotMatch(source, /sessionStorage\.setItem\(['"]sws-support-oidc-access-token/)
  assert.doesNotMatch(source, /token_endpoint/)
  assert.doesNotMatch(source, /Authorization: `Bearer \$\{accessToken\}`/)
})
