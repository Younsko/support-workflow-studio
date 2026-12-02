export interface ReviewEnvelopeBinding {
  protocol_version: 'sws-review-v1'
  workspace_id: string
  runner_id: string
  member_id: string
  device_id: string
  run_id: string
  approval_version: number
  source_snapshot_hash: string
  request_id: string
  expires_at: string
}

export interface ReviewEnvelope {
  protocol_version: 'sws-review-v1'
  binding: ReviewEnvelopeBinding
  ephemeral_public_key: string
  salt: string
  iv: string
  ciphertext: string
}

export function reviewAssociatedData(binding: ReviewEnvelopeBinding): Uint8Array
export function signReviewEnvelopeRequest(args: {
  signingPrivateKey: CryptoKey
  binding: ReviewEnvelopeBinding
}): Promise<string>
export function decryptReviewEnvelope(args: {
  privateKey: CryptoKey
  envelope: ReviewEnvelope
  expectedBinding: ReviewEnvelopeBinding
  now?: number
}): Promise<Record<string, unknown>>
