import assert from 'node:assert/strict'
import test from 'node:test'
import { webcrypto } from 'node:crypto'
import { decryptReviewEnvelope, reviewAssociatedData } from '../src/control-plane/reviewEnvelope.mjs'

const encoder = new TextEncoder()
const b64url = (bytes) => Buffer.from(bytes).toString('base64url')
const binding = () => ({
  protocol_version: 'sws-review-v1',
  workspace_id: 'workspace-1',
  runner_id: 'runner-1',
  member_id: 'member-1',
  device_id: 'device-1',
  run_id: 'run-1',
  approval_version: 3,
  source_snapshot_hash: 'a'.repeat(64),
  request_id: 'b'.repeat(32),
  expires_at: new Date(Date.now() + 60_000).toISOString().replace(/\.\d{3}Z$/, 'Z'),
})

async function makeEnvelope(expectedBinding, payload) {
  const browserKeys = await crypto.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits'],
  )
  const runnerKeys = await crypto.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits'],
  )
  const shared = await crypto.subtle.deriveBits(
    { name: 'ECDH', public: browserKeys.publicKey }, runnerKeys.privateKey, 256,
  )
  const salt = webcrypto.getRandomValues(new Uint8Array(32))
  const iv = webcrypto.getRandomValues(new Uint8Array(12))
  const hkdf = await crypto.subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey'])
  const aes = await crypto.subtle.deriveKey(
    {
      name: 'HKDF', hash: 'SHA-256', salt,
      info: encoder.encode('support-workflow-studio/private-review/sws-review-v1'),
    },
    hkdf,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt'],
  )
  const publicKey = new Uint8Array(await crypto.subtle.exportKey('raw', runnerKeys.publicKey))
  const plaintext = encoder.encode(JSON.stringify(payload))
  const ciphertext = new Uint8Array(await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv, additionalData: reviewAssociatedData(expectedBinding), tagLength: 128 },
    aes,
    plaintext,
  ))
  return {
    privateKey: browserKeys.privateKey,
    envelope: {
      protocol_version: expectedBinding.protocol_version,
      binding: expectedBinding,
      ephemeral_public_key: b64url(publicKey),
      salt: b64url(salt),
      iv: b64url(iv),
      ciphertext: b64url(ciphertext),
    },
  }
}

test('decrypts a bound encrypted review envelope with the device private key', async () => {
  const expected = binding()
  const payload = { ticket: 'synthetic-only', draft: 'Private reply.' }
  const { privateKey, envelope } = await makeEnvelope(expected, payload)

  assert.deepEqual(await decryptReviewEnvelope({ privateKey, envelope, expectedBinding: expected }), payload)
})

test('rejects a packet bound to a different approval request', async () => {
  const expected = binding()
  const { privateKey, envelope } = await makeEnvelope(expected, { draft: 'Private reply.' })
  const altered = { ...expected, approval_version: expected.approval_version + 1 }

  await assert.rejects(
    decryptReviewEnvelope({ privateKey, envelope, expectedBinding: altered }),
    /binding does not match/,
  )
})

test('rejects ciphertext modification and expired envelopes', async () => {
  const expected = binding()
  const { privateKey, envelope } = await makeEnvelope(expected, { draft: 'Private reply.' })
  const cipher = Buffer.from(envelope.ciphertext, 'base64url')
  cipher[0] ^= 1
  const altered = { ...envelope, ciphertext: cipher.toString('base64url') }

  await assert.rejects(
    decryptReviewEnvelope({ privateKey, envelope: altered, expectedBinding: expected }),
    /authentication failed/,
  )
  await assert.rejects(
    decryptReviewEnvelope({
      privateKey,
      envelope,
      expectedBinding: { ...expected, expires_at: new Date(Date.now() - 1000).toISOString() },
    }),
    /binding does not match/,
  )
})

test('allows approval_version 0 for initial awaiting_human runs and rejects negative or boolean versions', async () => {
  const initialBinding = { ...binding(), approval_version: 0 }
  const payload = { ticket: 'initial', draft: 'Initial unedited draft.' }
  const { privateKey, envelope } = await makeEnvelope(initialBinding, payload)

  assert.deepEqual(
    await decryptReviewEnvelope({ privateKey, envelope, expectedBinding: initialBinding }),
    payload,
  )

  for (const invalidVersion of [-1, false, true, 1.5]) {
    assert.throws(
      () => reviewAssociatedData({ ...initialBinding, approval_version: invalidVersion }),
      /approval version is invalid/,
    )
  }
})
