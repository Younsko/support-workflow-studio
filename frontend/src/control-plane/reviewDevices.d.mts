export interface ReviewDeviceKeyPair {
  deviceId: string
  encryptionPrivateKey: CryptoKey
  signingPrivateKey: CryptoKey
  ecdhPublicKey: string
  signingPublicKey: string
}

export interface ReviewDeviceStatement {
  protocol_version: 'sws-review-device-v1'
  operation: 'enroll' | 'approve'
  workspace_id: string
  runner_id: string
  member_id: string
  device_id: string
  request_id: string
  expires_at: string
  ecdh_key_fingerprint: string
  signing_key_fingerprint: string
  target_device_id: string
  target_ecdh_key_fingerprint: string
  target_signing_key_fingerprint: string
}

export function generateReviewDeviceKeyPair(): Promise<ReviewDeviceKeyPair>
export function reviewDeviceKeyFingerprint(publicKey: string): Promise<string>
interface ReviewDeviceStatementInput {
  workspaceId: string
  runnerId: string
  memberId: string
  deviceId: string
  requestId: string
  expiresAt: string
  ecdhPublicKey: string
  signingPublicKey: string
}

export function createReviewDeviceStatement(args: ReviewDeviceStatementInput & {
  operation: 'enroll'
  targetDeviceId?: never
  targetEcdhPublicKey?: never
  targetSigningPublicKey?: never
}): Promise<ReviewDeviceStatement>
export function createReviewDeviceStatement(args: ReviewDeviceStatementInput & {
  operation: 'approve'
  targetDeviceId: string
  targetEcdhPublicKey: string
  targetSigningPublicKey: string
}): Promise<ReviewDeviceStatement>
export function signReviewDeviceStatement(signingPrivateKey: CryptoKey, statement: ReviewDeviceStatement): Promise<string>
export function verifyReviewDeviceStatement(signingPublicKey: string, signature: string, statement: ReviewDeviceStatement): Promise<boolean>
