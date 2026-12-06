import { decryptReviewEnvelope } from './reviewEnvelope.mjs'
import { signReviewEnvelopeRequest } from './reviewEnvelope.mjs'
import { listReviewDeviceKeys } from './reviewDeviceKeyStore.mjs'

async function responseJson(response, fallback) {
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(typeof body.detail === 'string' ? body.detail : fallback)
  }
  return response.json()
}

export async function openPrivateReviewPacket({ identity, run, fetcher, now = Date.now() }) {
  if (!identity?.workspaceId || !identity?.runnerId || !identity?.memberId) {
    throw new Error('The signed-in identity is incomplete for private review.')
  }
  if (!run?.id || !run.case_id || !Number.isInteger(run.approval_version)
    || run.approval_version < 0
    || !/^[0-9a-f]{64}$/.test(run.source_snapshot_hash ?? '')) {
    throw new Error('The review summary is missing its binding details. Reload the run.')
  }
  const [deviceResponse, localKeys] = await Promise.all([
    fetcher('/api/review/devices', { cache: 'no-store' }),
    listReviewDeviceKeys(identity.workspaceId, identity.memberId),
  ])
  const { devices } = await responseJson(deviceResponse, 'Trusted devices could not be loaded.')
  const trustedIds = new Set(devices
    .filter((device) => device.member_id === identity.memberId && device.status === 'approved')
    .map((device) => device.device_id))
  const device = localKeys.find((key) => trustedIds.has(key.deviceId))
  if (!device) {
    throw new Error('No approved review key is available in this browser. Open Trusted devices to add this browser or approve it from another trusted device.')
  }

  const expiresAt = new Date(now + 60_000).toISOString()
  const binding = {
    protocol_version: 'sws-review-v1',
    workspace_id: identity.workspaceId,
    runner_id: identity.runnerId,
    member_id: identity.memberId,
    device_id: device.deviceId,
    run_id: run.id,
    approval_version: run.approval_version,
    source_snapshot_hash: run.source_snapshot_hash,
    request_id: crypto.randomUUID().replace(/-/g, ''),
    expires_at: expiresAt,
  }
  const signature = await signReviewEnvelopeRequest({
    signingPrivateKey: device.signingPrivateKey, binding,
  })
  const response = await fetcher('/api/review/envelopes', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      device_id: binding.device_id,
      run_id: binding.run_id,
      approval_version: binding.approval_version,
      source_snapshot_hash: binding.source_snapshot_hash,
      request_id: binding.request_id,
      expires_at: binding.expires_at,
      signature,
    }),
  })
  const { envelope } = await responseJson(response, 'The private review packet could not be loaded.')
  const packet = await decryptReviewEnvelope({
    privateKey: device.encryptionPrivateKey,
    envelope,
    expectedBinding: binding,
  })
  return { packet, deviceId: device.deviceId }
}

export async function openRelayedPrivateReviewPacket({
  identity,
  run,
  device,
  fetcher,
  controlPlaneBaseUrl = '',
  accessToken = '',
  now = Date.now,
  pollIntervalMs = 250,
  timeoutMs = 10_000,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  if (!identity?.workspaceId || !identity?.runnerId || !identity?.memberId) {
    throw new Error('The signed-in identity is incomplete for private review.')
  }
  if (!run?.id || !run.case_id || !Number.isInteger(run.approval_version)
    || run.approval_version < 0
    || !/^[0-9a-f]{64}$/.test(run.source_snapshot_hash ?? '')) {
    throw new Error('The review summary is missing its binding details. Reload the run.')
  }
  let selectedDevice = device
  if (!selectedDevice) {
    const localKeys = await listReviewDeviceKeys(identity.workspaceId, identity.memberId)
    selectedDevice = localKeys[0]
  }
  if (!selectedDevice?.deviceId || !selectedDevice?.signingPrivateKey || !selectedDevice?.encryptionPrivateKey) {
    throw new Error('No approved review key is available in this browser. Open Trusted devices to add this browser or approve it from another trusted device.')
  }

  const currentNow = typeof now === 'function' ? now : () => now
  const expiresAt = new Date(currentNow() + 60_000).toISOString()
  const binding = {
    protocol_version: 'sws-review-v1',
    workspace_id: identity.workspaceId,
    runner_id: identity.runnerId,
    member_id: identity.memberId,
    device_id: selectedDevice.deviceId,
    run_id: run.id,
    approval_version: run.approval_version,
    source_snapshot_hash: run.source_snapshot_hash,
    request_id: crypto.randomUUID().replace(/-/g, ''),
    expires_at: expiresAt,
  }
  const signature = await signReviewEnvelopeRequest({
    signingPrivateKey: selectedDevice.signingPrivateKey,
    binding,
  })

  const base = controlPlaneBaseUrl.replace(/\/+$/, '')
  const authHeaders = accessToken ? { Authorization: `Bearer ${accessToken}` } : {}
  const submitUrl = `${base}/api/v1/workspaces/${identity.workspaceId}/runners/${identity.runnerId}/review-relay/requests`
  const submitResponse = await fetcher(submitUrl, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', ...authHeaders },
    body: JSON.stringify({
      device_id: binding.device_id,
      run_id: binding.run_id,
      approval_version: binding.approval_version,
      source_snapshot_hash: binding.source_snapshot_hash,
      request_id: binding.request_id,
      expires_at: binding.expires_at,
      signature,
    }),
  })
  const submitBody = await responseJson(submitResponse, 'The private review relay request was rejected.')
  let envelope = submitBody?.envelope
  if (!envelope) {
    const pollUrl = `${base}/api/v1/workspaces/${identity.workspaceId}/review-relay/requests/${binding.request_id}`
    const deadline = Date.now() + timeoutMs
    while (!envelope) {
      if (Date.now() >= deadline) {
        throw new Error('Timed out waiting for the private review relay response.')
      }
      await sleep(pollIntervalMs)
      const pollResponse = await fetcher(pollUrl, {
        method: 'GET',
        cache: 'no-store',
        headers: authHeaders,
      })
      if (pollResponse.status === 202) {
        continue
      }
      const pollBody = await responseJson(pollResponse, 'The private review packet could not be loaded.')
      envelope = pollBody?.envelope
      if (!envelope) {
        throw new Error('The private review relay response did not contain an encrypted envelope.')
      }
    }
  }
  const packet = await decryptReviewEnvelope({
    privateKey: selectedDevice.encryptionPrivateKey,
    envelope,
    expectedBinding: binding,
    now: currentNow(),
  })
  return { packet, deviceId: selectedDevice.deviceId }
}
