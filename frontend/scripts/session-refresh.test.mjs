import test from 'node:test'
import assert from 'node:assert/strict'
import { fetchWithBrowserSessionRefresh } from '../src/control-plane/sessionRefresh.mjs'

test('refreshes an expired browser session and retries the original request once', async () => {
  const calls = []
  const responses = [
    new Response(null, { status: 401 }),
    new Response(null, { status: 200 }),
    new Response(JSON.stringify({ workspaces: [] }), { status: 200 }),
  ]
  const fetcher = async (path, init) => {
    calls.push([path, init])
    return responses.shift()
  }

  const result = await fetchWithBrowserSessionRefresh(
    '/api/v1/me', { method: 'GET' }, fetcher,
  )

  assert.equal(result.status, 200)
  assert.deepEqual(calls.map(([path]) => path), [
    '/api/v1/me', '/api/v1/auth/refresh', '/api/v1/me',
  ])
  assert.equal(calls[1][1].method, 'POST')
  assert.equal(calls[1][1].credentials, 'same-origin')
  assert.equal(calls[2][1].method, 'GET')
})

test('does not refresh authentication endpoints or retry a failed refresh', async () => {
  const authCalls = []
  const authResponse = new Response(null, { status: 401 })
  assert.equal(
    await fetchWithBrowserSessionRefresh('/api/v1/auth/session', {}, async (...args) => {
      authCalls.push(args[0])
      return authResponse
    }),
    authResponse,
  )
  assert.deepEqual(authCalls, ['/api/v1/auth/session'])

  const calls = []
  const expired = new Response(null, { status: 401 })
  const rejected = new Response(null, { status: 401 })
  const result = await fetchWithBrowserSessionRefresh('/api/v1/me', {}, async (path) => {
    calls.push(path)
    return calls.length === 1 ? expired : rejected
  })
  assert.equal(result, rejected)
  assert.deepEqual(calls, ['/api/v1/me', '/api/v1/auth/refresh'])
})

test('does not refresh or replay non-authentication failures', async () => {
  const calls = []
  const forbidden = new Response(null, { status: 403 })
  const result = await fetchWithBrowserSessionRefresh('/api/v1/me', {}, async (path) => {
    calls.push(path)
    return forbidden
  })
  assert.equal(result, forbidden)
  assert.deepEqual(calls, ['/api/v1/me'])
})

test('shares one refresh across concurrent requests to avoid refresh-token rotation races', async () => {
  const calls = []
  let releaseRefresh
  const refreshGate = new Promise((resolve) => { releaseRefresh = resolve })
  const fetcher = async (path) => {
    calls.push(path)
    if (path === '/api/v1/auth/refresh') {
      await refreshGate
      return new Response(null, { status: 200 })
    }
    if (calls.filter((entry) => entry === path).length === 1) {
      return new Response(null, { status: 401 })
    }
    return new Response(null, { status: 200 })
  }

  const first = fetchWithBrowserSessionRefresh('/api/v1/me', {}, fetcher)
  const second = fetchWithBrowserSessionRefresh('/api/v1/workspaces', {}, fetcher)
  await new Promise((resolve) => setImmediate(resolve))
  releaseRefresh()

  const results = await Promise.all([first, second])
  assert.deepEqual(results.map((response) => response.status), [200, 200])
  assert.equal(calls.filter((entry) => entry === '/api/v1/auth/refresh').length, 1)
})
