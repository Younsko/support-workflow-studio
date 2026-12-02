import test from 'node:test'
import assert from 'node:assert/strict'
import { addOidcAudienceParameter } from '../src/control-plane/oidcAudienceParameter.mjs'

const base = { client_id: 'browser-client', response_type: 'code' }

test('adds only the configured audience authorization parameter', () => {
  assert.deepEqual(
    addOidcAudienceParameter(base, 'support-api', 'audience'),
    { ...base, audience: 'support-api' },
  )
  assert.deepEqual(
    addOidcAudienceParameter(base, 'support-api', 'resource'),
    { ...base, resource: 'support-api' },
  )
  assert.deepEqual(addOidcAudienceParameter(base, 'support-api', 'none'), base)
  assert.deepEqual(addOidcAudienceParameter(base, null, 'audience'), base)
  assert.deepEqual(base, { client_id: 'browser-client', response_type: 'code' })
})

test('fails closed when the configured provider parameter is missing', () => {
  assert.throws(
    () => addOidcAudienceParameter(base, 'support-api', null),
    /audience parameter is not configured/,
  )
})
