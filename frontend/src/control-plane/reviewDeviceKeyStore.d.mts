import type { ReviewDeviceKeyPair } from './reviewDevices.mjs'

export function saveReviewDeviceKeys(workspaceId: string, memberId: string, keys: ReviewDeviceKeyPair): Promise<void>
export function listReviewDeviceKeys(workspaceId: string, memberId: string): Promise<ReviewDeviceKeyPair[]>
export function deleteReviewDeviceKeys(workspaceId: string, memberId: string, deviceId: string): Promise<void>
