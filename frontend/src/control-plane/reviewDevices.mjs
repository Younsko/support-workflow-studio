const DEVICE_PROTOCOL = 'sws-review-device-v1'
const DEVICE_FIELDS = [
  'protocol_version', 'operation', 'workspace_id', 'runner_id', 'member_id',
  'device_id', 'request_id', 'expires_at', 'ecdh_key_fingerprint', 'signing_key_fingerprint',
  'target_device_id', 'target_ecdh_key_fingerprint', 'target_signing_key_fingerprint',
]

function encodeBase64Url(value) {
  return btoa(String.fromCharCode(...new Uint8Array(value)))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/g, '')
}

function decodeBase64Url(value) {
  if (typeof value !== 'string' || value.length > 128 || !/^[A-Za-z0-9_-]+$/.test(value)) {
    throw new Error('The review device key is malformed.')
  }
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - value.length % 4) % 4)), (c) => c.charCodeAt(0))
}

export async function generateReviewDeviceKeyPair() {
  if (!globalThis.crypto?.subtle || typeof crypto.randomUUID !== 'function') {
    throw new Error('Secure review devices are unavailable in this browser.')
  }
  const [ecdh, signing] = await Promise.all([
    crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits']),
    crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign', 'verify']),
  ])
  const [ecdhPublicKey, signingPublicKey] = await Promise.all([
    crypto.subtle.exportKey('raw', ecdh.publicKey),
    crypto.subtle.exportKey('raw', signing.publicKey),
  ])
  return {
    deviceId: crypto.randomUUID(),
    encryptionPrivateKey: ecdh.privateKey,
    signingPrivateKey: signing.privateKey,
    ecdhPublicKey: encodeBase64Url(ecdhPublicKey),
    signingPublicKey: encodeBase64Url(signingPublicKey),
  }
}

export async function reviewDeviceKeyFingerprint(publicKey) {
  const raw = decodeBase64Url(publicKey)
  if (raw.length !== 65 || raw[0] !== 4) throw new Error('The review device key is malformed.')
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', raw))
  return [...digest].map((byte) => byte.toString(16).padStart(2, '0')).join('')
}

function canonicalStatement(statement) {
  if (!statement || typeof statement !== 'object' || Object.keys(statement).sort().join('|') !== [...DEVICE_FIELDS].sort().join('|')) {
    throw new Error('The signed review device statement has invalid fields.')
  }
  if (statement.protocol_version !== DEVICE_PROTOCOL || !['enroll', 'approve'].includes(statement.operation)) {
    throw new Error('The signed review device statement version or operation is invalid.')
  }
  for (const field of ['workspace_id', 'runner_id', 'member_id', 'device_id']) {
    if (typeof statement[field] !== 'string' || !statement[field] || statement[field].length > 256 || /[\u0000-\u001f]/.test(statement[field])) {
      throw new Error('The signed review device statement is invalid.')
    }
  }
  if (typeof statement.request_id !== 'string' || !/^[0-9a-f]{32}$/.test(statement.request_id)) {
    throw new Error('The signed review device request ID is invalid.')
  }
  const expires = Date.parse(statement.expires_at)
  if (typeof statement.expires_at !== 'string' || !statement.expires_at.endsWith('Z') || !Number.isFinite(expires) || new Date(expires).toISOString().replace(/\.\d{3}Z$/, 'Z') !== statement.expires_at) {
    throw new Error('The signed review device expiry is invalid.')
  }
  for (const field of ['ecdh_key_fingerprint', 'signing_key_fingerprint']) {
    if (typeof statement[field] !== 'string' || !/^[0-9a-f]{64}$/.test(statement[field])) {
      throw new Error('The signed review device fingerprints are invalid.')
    }
  }
  if (statement.operation === 'enroll') {
    if (statement.target_device_id || statement.target_ecdh_key_fingerprint || statement.target_signing_key_fingerprint) {
      throw new Error('Enrollment statements cannot contain an approval target.')
    }
  } else if (
    typeof statement.target_device_id !== 'string'
    || !/^[a-f0-9-]{36}$/.test(statement.target_device_id)
    || !/^[a-f0-9]{64}$/.test(statement.target_ecdh_key_fingerprint)
    || !/^[a-f0-9]{64}$/.test(statement.target_signing_key_fingerprint)
  ) {
    throw new Error('The signed review approval target is invalid.')
  }
  return new TextEncoder().encode(JSON.stringify(DEVICE_FIELDS.map((field) => statement[field])))
}

export async function createReviewDeviceStatement({ operation, workspaceId, runnerId, memberId, deviceId, requestId, expiresAt, ecdhPublicKey, signingPublicKey, targetDeviceId, targetEcdhPublicKey, targetSigningPublicKey }) {
  const isApproval = operation === 'approve'
  if (isApproval && (!targetDeviceId || !targetEcdhPublicKey || !targetSigningPublicKey)) {
    throw new Error('Approval statements require the exact target device keys.')
  }
  if (!isApproval && (targetDeviceId || targetEcdhPublicKey || targetSigningPublicKey)) {
    throw new Error('Enrollment statements cannot contain an approval target.')
  }
  return {
    protocol_version: DEVICE_PROTOCOL,
    operation,
    workspace_id: workspaceId,
    runner_id: runnerId,
    member_id: memberId,
    device_id: deviceId,
    request_id: requestId,
    expires_at: expiresAt,
    ecdh_key_fingerprint: await reviewDeviceKeyFingerprint(ecdhPublicKey),
    signing_key_fingerprint: await reviewDeviceKeyFingerprint(signingPublicKey),
    target_device_id: targetDeviceId ?? '',
    target_ecdh_key_fingerprint: targetEcdhPublicKey ? await reviewDeviceKeyFingerprint(targetEcdhPublicKey) : '',
    target_signing_key_fingerprint: targetSigningPublicKey ? await reviewDeviceKeyFingerprint(targetSigningPublicKey) : '',
  }
}

export async function signReviewDeviceStatement(signingPrivateKey, statement) {
  const signature = await crypto.subtle.sign(
    { name: 'ECDSA', hash: 'SHA-256' }, signingPrivateKey, canonicalStatement(statement),
  )
  return encodeBase64Url(signature)
}

export async function verifyReviewDeviceStatement(signingPublicKey, signature, statement) {
  const keyBytes = decodeBase64Url(signingPublicKey)
  const signatureBytes = decodeBase64Url(signature)
  if (keyBytes.length !== 65 || keyBytes[0] !== 4 || signatureBytes.length !== 64) return false
  try {
    const key = await crypto.subtle.importKey(
      'raw', keyBytes, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify'],
    )
    return crypto.subtle.verify(
      { name: 'ECDSA', hash: 'SHA-256' }, key, signatureBytes, canonicalStatement(statement),
    )
  } catch {
    return false
  }
}
