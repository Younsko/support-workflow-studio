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

export function openPrivateReviewPacket(args: {
  identity: PrivateReviewIdentity
  run: PrivateReviewRunBinding
  fetcher: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>
  now?: number
}): Promise<{ packet: Record<string, unknown>; deviceId: string }>
