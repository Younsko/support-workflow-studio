import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createReviewDeviceStatement,
  generateReviewDeviceKeyPair,
  reviewDeviceKeyFingerprint,
  signReviewDeviceStatement,
  verifyReviewDeviceStatement,
} from '../src/control-plane/reviewDevices.mjs'
import {
  reviewAssociatedData,
  signReviewEnvelopeRequest,
} from '../src/control-plane/reviewEnvelope.mjs'
import {
  deleteReviewDeviceKeys,
  listReviewDeviceKeys,
  saveReviewDeviceKeys,
} from '../src/control-plane/reviewDeviceKeyStore.mjs'

function fakeIndexedDb() {
  const records = new Map()
  const database = {
    createObjectStore() {},
    close() {},
    transaction() {
      const tx = { oncomplete: null, onerror: null, onabort: null }
      tx.objectStore = () => ({
        put: (value) => request(() => records.set(value.id, value), tx),
        getAll: () => request(() => [...records.values()], tx),
        delete: (id) => request(() => records.delete(id), tx),
      })
      return tx
    },
  }
  return {
    open() {
      const result = { result: database, onupgradeneeded: null, onsuccess: null, onerror: null }
      queueMicrotask(() => {
        result.onupgradeneeded?.()
        result.onsuccess?.()
      })
      return result
    },
  }
}

function request(run, tx) {
  const result = { onsuccess: null, onerror: null, result: undefined, error: null }
  queueMicrotask(() => {
    try {
      result.result = run()
      result.onsuccess?.()
      queueMicrotask(() => tx.oncomplete?.())
    } catch (error) {
      result.error = error
      result.onerror?.()
      tx.onerror?.()
    }
  })
  return result
}

test('creates non-exportable device keys and signs the exact approval statement', async () => {
  const device = await generateReviewDeviceKeyPair()
  const statement = await createReviewDeviceStatement({
    operation: 'enroll',
    workspaceId: 'workspace-1',
    runnerId: 'runner-1',
    memberId: 'member-hmac',
    deviceId: device.deviceId,
    requestId: 'c'.repeat(32),
    expiresAt: new Date(Date.now() + 300_000).toISOString().replace(/\.\d{3}Z$/, 'Z'),
    ecdhPublicKey: device.ecdhPublicKey,
    signingPublicKey: device.signingPublicKey,
  })
  const signature = await signReviewDeviceStatement(device.signingPrivateKey, statement)

  assert.equal(device.encryptionPrivateKey.extractable, false)
  assert.equal(device.signingPrivateKey.extractable, false)
  assert.equal(await reviewDeviceKeyFingerprint(device.ecdhPublicKey), statement.ecdh_key_fingerprint)
  assert.equal(await verifyReviewDeviceStatement(device.signingPublicKey, signature, statement), true)
})

test('rejects changed identity bindings and statements with additional fields', async () => {
  const device = await generateReviewDeviceKeyPair()
  const target = await generateReviewDeviceKeyPair()
  const statement = await createReviewDeviceStatement({
    operation: 'approve',
    workspaceId: 'workspace-1',
    runnerId: 'runner-1',
    memberId: 'member-hmac',
    deviceId: device.deviceId,
    requestId: 'd'.repeat(32),
    expiresAt: new Date(Date.now() + 300_000).toISOString().replace(/\.\d{3}Z$/, 'Z'),
    ecdhPublicKey: device.ecdhPublicKey,
    signingPublicKey: device.signingPublicKey,
    targetDeviceId: target.deviceId,
    targetEcdhPublicKey: target.ecdhPublicKey,
    targetSigningPublicKey: target.signingPublicKey,
  })
  const signature = await signReviewDeviceStatement(device.signingPrivateKey, statement)

  assert.equal(await verifyReviewDeviceStatement(device.signingPublicKey, signature, {
    ...statement,
    member_id: 'another-member',
  }), false)
  assert.equal(await verifyReviewDeviceStatement(device.signingPublicKey, signature, {
    ...statement,
    target_signing_key_fingerprint: 'f'.repeat(64),
  }), false)
  await assert.rejects(signReviewDeviceStatement(device.signingPrivateKey, {
    ...statement,
    unexpected: 'data',
  }), /invalid fields/)
})

test('keeps browser keys scoped to their workspace member and removes them on request', async () => {
  const previous = globalThis.indexedDB
  Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: fakeIndexedDb() })
  try {
    const device = await generateReviewDeviceKeyPair()
    await saveReviewDeviceKeys('workspace-a', 'member-a', device)

    const stored = await listReviewDeviceKeys('workspace-a', 'member-a')
    assert.equal(stored.length, 1)
    assert.equal(stored[0].deviceId, device.deviceId)
    assert.equal(stored[0].encryptionPrivateKey.extractable, false)
    assert.deepEqual(await listReviewDeviceKeys('workspace-b', 'member-a'), [])
    assert.equal(stored[0].signingPrivateKey.extractable, false)

    await deleteReviewDeviceKeys('workspace-a', 'member-a', device.deviceId)
    assert.deepEqual(await listReviewDeviceKeys('workspace-a', 'member-a'), [])
    await assert.rejects(saveReviewDeviceKeys('workspace-a', 'member-a', {
      ...device, signingPrivateKey: { extractable: true },
    }), /non-exportable/)
  } finally {
    if (previous === undefined) delete globalThis.indexedDB
    else Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: previous })
  }
})

test('signs the complete review envelope binding and rejects a changed request id', async () => {
  const device = await generateReviewDeviceKeyPair()
  const binding = {
    protocol_version: 'sws-review-v1',
    workspace_id: 'workspace-1',
    runner_id: 'runner-1',
    member_id: 'member-1',
    device_id: device.deviceId,
    run_id: 'run-1',
    approval_version: 2,
    source_snapshot_hash: 'a'.repeat(64),
    request_id: 'b'.repeat(32),
    expires_at: new Date(Date.now() + 60_000).toISOString(),
  }
  const signature = await signReviewEnvelopeRequest({
    signingPrivateKey: device.signingPrivateKey, binding,
  })
  const publicBytes = Uint8Array.from(atob(
    device.signingPublicKey.replace(/-/g, '+').replace(/_/g, '/')
      + '='.repeat((4 - device.signingPublicKey.length % 4) % 4),
  ), (character) => character.charCodeAt(0))
  const publicKey = await crypto.subtle.importKey(
    'raw', publicBytes, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify'],
  )
  const signatureBytes = Uint8Array.from(atob(
    signature.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - signature.length % 4) % 4),
  ), (character) => character.charCodeAt(0))

  assert.equal(await crypto.subtle.verify(
    { name: 'ECDSA', hash: 'SHA-256' }, publicKey, signatureBytes, reviewAssociatedData(binding),
  ), true)
  assert.equal(await crypto.subtle.verify(
    { name: 'ECDSA', hash: 'SHA-256' }, publicKey, signatureBytes,
    reviewAssociatedData({ ...binding, request_id: 'c'.repeat(32) }),
  ), false)
})
