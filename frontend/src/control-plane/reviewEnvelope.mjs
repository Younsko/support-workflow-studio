const PROTOCOL_VERSION = 'sws-review-v1'
const HKDF_INFO = new TextEncoder().encode('support-workflow-studio/private-review/sws-review-v1')
const BINDING_FIELDS = [
  'protocol_version', 'workspace_id', 'runner_id', 'member_id', 'device_id',
  'run_id', 'approval_version', 'source_snapshot_hash', 'request_id', 'expires_at',
]

function decodeBase64Url(value, expectedBytes, maximumBytes = 4096) {
  const maximumCharacters = Math.ceil(maximumBytes * 4 / 3) + 4
  if (typeof value !== 'string' || value.length > maximumCharacters || !/^[A-Za-z0-9_-]+$/.test(value)) {
    throw new Error('The review envelope contains malformed binary data.')
  }
  const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - value.length % 4) % 4))
  if (binary.length > maximumBytes || (expectedBytes !== undefined && binary.length !== expectedBytes)) {
    throw new Error('The review envelope binary field has an invalid size.')
  }
  return Uint8Array.from(binary, (character) => character.charCodeAt(0))
}

function bindingValues(binding) {
  if (!binding || typeof binding !== 'object' || binding.protocol_version !== PROTOCOL_VERSION) {
    throw new Error('The review envelope version is unsupported.')
  }
  const keys = Object.keys(binding).sort()
  const expectedKeys = [...BINDING_FIELDS].sort()
  if (keys.length !== expectedKeys.length || keys.some((key, index) => key !== expectedKeys[index])) {
    throw new Error('The review envelope binding is invalid.')
  }
  if (!Number.isInteger(binding.approval_version) || binding.approval_version < 0) {
    throw new Error('The review envelope approval version is invalid.')
  }
  for (const key of ['workspace_id', 'runner_id', 'member_id', 'device_id', 'run_id', 'request_id', 'source_snapshot_hash', 'expires_at']) {
    if (typeof binding[key] !== 'string' || binding[key].length === 0 || binding[key].length > 256) {
      throw new Error('The review envelope binding is invalid.')
    }
  }
  if (!/^[0-9a-f]{64}$/.test(binding.source_snapshot_hash) || !/^[0-9a-f]{32}$/.test(binding.request_id)) {
    throw new Error('The review envelope binding is invalid.')
  }
  return BINDING_FIELDS.map((key) => binding[key])
}

function sameBinding(actual, expected) {
  return JSON.stringify(bindingValues(actual)) === JSON.stringify(bindingValues(expected))
}

export function reviewAssociatedData(binding) {
  return new TextEncoder().encode(JSON.stringify(bindingValues(binding)))
}

export async function signReviewEnvelopeRequest({ signingPrivateKey, binding }) {
  if (!globalThis.crypto?.subtle || !signingPrivateKey || signingPrivateKey.type !== 'private'
    || signingPrivateKey.algorithm?.name !== 'ECDSA' || signingPrivateKey.algorithm?.namedCurve !== 'P-256') {
    throw new Error('Secure review signing is unavailable in this browser.')
  }
  const signature = await crypto.subtle.sign(
    { name: 'ECDSA', hash: 'SHA-256' }, signingPrivateKey, reviewAssociatedData(binding),
  )
  return btoa(String.fromCharCode(...new Uint8Array(signature)))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/g, '')
}

export async function decryptReviewEnvelope({ privateKey, envelope, expectedBinding, now = Date.now() }) {
  if (!globalThis.crypto?.subtle || !privateKey || privateKey.type !== 'private' || privateKey.algorithm?.name !== 'ECDH' || privateKey.algorithm?.namedCurve !== 'P-256') {
    throw new Error('Secure review is unavailable in this browser.')
  }
  if (!envelope || envelope.protocol_version !== PROTOCOL_VERSION || !sameBinding(envelope.binding, expectedBinding)) {
    throw new Error('The review envelope binding does not match this request.')
  }
  const expiry = Date.parse(expectedBinding.expires_at)
  if (!Number.isFinite(expiry) || expiry <= now || expiry - now > 120_000) {
    throw new Error('The review envelope is expired or has an invalid lifetime.')
  }

  try {
    const ephemeralPublicKey = await crypto.subtle.importKey(
      'raw', decodeBase64Url(envelope.ephemeral_public_key, 65),
      { name: 'ECDH', namedCurve: 'P-256' }, false, [],
    )
    const sharedSecret = await crypto.subtle.deriveBits(
      { name: 'ECDH', public: ephemeralPublicKey }, privateKey, 256,
    )
    const hkdfKey = await crypto.subtle.importKey('raw', sharedSecret, 'HKDF', false, ['deriveKey'])
    const aesKey = await crypto.subtle.deriveKey(
      {
        name: 'HKDF', hash: 'SHA-256',
        salt: decodeBase64Url(envelope.salt, 32), info: HKDF_INFO,
      },
      hkdfKey,
      { name: 'AES-GCM', length: 256 },
      false,
      ['decrypt'],
    )
    const plaintext = await crypto.subtle.decrypt(
      {
        name: 'AES-GCM',
        iv: decodeBase64Url(envelope.iv, 12),
        additionalData: reviewAssociatedData(expectedBinding),
        tagLength: 128,
      },
      aesKey,
      decodeBase64Url(envelope.ciphertext, undefined, 1_000_016),
    )
    const value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(plaintext))
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('The review payload is invalid.')
    }
    return value
  } catch {
    throw new Error('The review envelope authentication failed.')
  }
}
