const DATABASE = 'support-workflow-review-devices'
const STORE = 'keys'

function openDatabase() {
  if (!globalThis.indexedDB) throw new Error('Secure browser key storage is unavailable.')
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1)
    request.onupgradeneeded = () => request.result.createObjectStore(STORE, { keyPath: 'id' })
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error ?? new Error('Could not open secure browser key storage.'))
  })
}

async function transaction(mode, run) {
  const database = await openDatabase()
  return new Promise((resolve, reject) => {
    const tx = database.transaction(STORE, mode)
    const request = run(tx.objectStore(STORE))
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error ?? new Error('Browser key storage failed.'))
    tx.oncomplete = () => database.close()
    tx.onerror = () => { database.close(); reject(tx.error ?? new Error('Browser key storage failed.')) }
    tx.onabort = () => { database.close(); reject(tx.error ?? new Error('Browser key storage was interrupted.')) }
  })
}

function recordId(workspaceId, memberId, deviceId) {
  return `${workspaceId}:${memberId}:${deviceId}`
}

export async function saveReviewDeviceKeys(workspaceId, memberId, keys) {
  if (!workspaceId || !memberId || !keys?.deviceId || keys.encryptionPrivateKey?.extractable || keys.signingPrivateKey?.extractable) {
    throw new Error('Only non-exportable review keys can be stored.')
  }
  await transaction('readwrite', (store) => store.put({
    id: recordId(workspaceId, memberId, keys.deviceId), workspaceId, memberId, ...keys,
  }))
}

export async function listReviewDeviceKeys(workspaceId, memberId) {
  const all = await transaction('readonly', (store) => store.getAll())
  return all.filter((item) => item.workspaceId === workspaceId && item.memberId === memberId)
}

export async function deleteReviewDeviceKeys(workspaceId, memberId, deviceId) {
  await transaction('readwrite', (store) => store.delete(recordId(workspaceId, memberId, deviceId)))
}
