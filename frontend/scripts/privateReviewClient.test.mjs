import assert from 'node:assert/strict'
import test from 'node:test'
import { webcrypto } from 'node:crypto'
import { openPrivateReviewPacket } from '../src/control-plane/privateReviewClient.mjs'
import { reviewAssociatedData } from '../src/control-plane/reviewEnvelope.mjs'
import { generateReviewDeviceKeyPair } from '../src/control-plane/reviewDevices.mjs'
import { saveReviewDeviceKeys } from '../src/control-plane/reviewDeviceKeyStore.mjs'

globalThis.crypto ??= webcrypto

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

const b64url = (value) => Buffer.from(value).toString('base64url')

async function makeEnvelope(device, binding, packet) {
  const browserPublicKey = await crypto.subtle.importKey(
    'raw', Buffer.from(device.ecdhPublicKey, 'base64url'),
    { name: 'ECDH', namedCurve: 'P-256' }, false, [],
  )
  const runnerKeys = await crypto.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits'],
  )
  const sharedSecret = await crypto.subtle.deriveBits(
    { name: 'ECDH', public: browserPublicKey }, runnerKeys.privateKey, 256,
  )
  const salt = webcrypto.getRandomValues(new Uint8Array(32))
  const iv = webcrypto.getRandomValues(new Uint8Array(12))
  const hkdf = await crypto.subtle.importKey('raw', sharedSecret, 'HKDF', false, ['deriveKey'])
  const aesKey = await crypto.subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt, info: new TextEncoder().encode('support-workflow-studio/private-review/sws-review-v1') },
    hkdf, { name: 'AES-GCM', length: 256 }, false, ['encrypt'],
  )
  const ciphertext = await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv, additionalData: reviewAssociatedData(binding), tagLength: 128 },
    aesKey, new TextEncoder().encode(JSON.stringify(packet)),
  )
  return {
    protocol_version: binding.protocol_version,
    binding,
    ephemeral_public_key: b64url(await crypto.subtle.exportKey('raw', runnerKeys.publicKey)),
    salt: b64url(salt), iv: b64url(iv), ciphertext: b64url(ciphertext),
  }
}

test('selects the approved local device, signs the request, and decrypts the bound packet', async () => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = fakeIndexedDb()
  try {
    const identity = { workspaceId: 'workspace-1', runnerId: 'runner-1', memberId: 'member-1' }
    const run = {
      id: 'run-1', case_id: 'case-1', approval_version: 4,
      source_snapshot_hash: 'a'.repeat(64), status: 'awaiting_human', draft: '',
    }
    const device = await generateReviewDeviceKeyPair()
    await saveReviewDeviceKeys(identity.workspaceId, identity.memberId, device)
    const packet = {
      ticket: { id: run.case_id, title: 'Synthetic title', body: 'Synthetic body' },
      review: { id: run.id, approval_version: run.approval_version, draft: 'Synthetic reply' },
    }
    const calls = []
    const fetcher = async (input, init = {}) => {
      calls.push({ input, init })
      if (input === '/api/review/devices') {
        return { ok: true, json: async () => ({ devices: [{
          device_id: device.deviceId, member_id: identity.memberId, status: 'approved',
        }] }) }
      }
      const requestBody = JSON.parse(init.body)
      const binding = {
        protocol_version: 'sws-review-v1',
        workspace_id: identity.workspaceId,
        runner_id: identity.runnerId,
        member_id: identity.memberId,
        device_id: device.deviceId,
        run_id: run.id,
        approval_version: run.approval_version,
        source_snapshot_hash: run.source_snapshot_hash,
        request_id: requestBody.request_id,
        expires_at: requestBody.expires_at,
      }
      const envelope = await makeEnvelope(device, binding, packet)
      return { ok: true, json: async () => ({ envelope }) }
    }

    const opened = await openPrivateReviewPacket({ identity, run, fetcher })
    assert.equal(opened.deviceId, device.deviceId)
    assert.deepEqual(opened.packet, packet)
    assert.equal(calls.length, 2)
    const signedRequest = JSON.parse(calls[1].init.body)
    assert.equal(signedRequest.run_id, run.id)
    assert.equal(signedRequest.approval_version, run.approval_version)
    assert.equal(signedRequest.source_snapshot_hash, run.source_snapshot_hash)
    assert.equal(signedRequest.signature.length > 80, true)
  } finally {
    if (previousIndexedDb === undefined) delete globalThis.indexedDB
    else globalThis.indexedDB = previousIndexedDb
  }
})
