export interface PrivateReviewIdentity {
  workspaceId: string
  runnerId: string
  memberId: string
}

export interface PrivateReviewRunBinding {
  id: string
  case_id: string
  approval_version: number
  source_snapshot_hash: string
}

export interface PrivateReviewDeviceKeys {
  deviceId: string
  signingPrivateKey: CryptoKey
  encryptionPrivateKey: CryptoKey
}

export function openPrivateReviewPacket(args: {
  identity: PrivateReviewIdentity
  run: PrivateReviewRunBinding
  fetcher: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>
  now?: number
}): Promise<{ packet: Record<string, unknown>; deviceId: string }>

export function openRelayedPrivateReviewPacket(args: {
  identity: PrivateReviewIdentity
  run: PrivateReviewRunBinding
  device?: PrivateReviewDeviceKeys
  fetcher: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>
  controlPlaneBaseUrl?: string
  accessToken?: string
  now?: number | (() => number)
  pollIntervalMs?: number
  timeoutMs?: number
  sleep?: (ms: number) => Promise<void>
}): Promise<{ packet: Record<string, unknown>; deviceId: string }>
