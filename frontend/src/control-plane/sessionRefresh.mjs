let refreshInFlight = null

function refreshBrowserSession(fetcher) {
  if (!refreshInFlight) {
    refreshInFlight = fetcher('/api/v1/auth/refresh', {
      method: 'POST',
      cache: 'no-store',
      credentials: 'same-origin',
    }).finally(() => {
      refreshInFlight = null
    })
  }
  return refreshInFlight
}

export async function fetchWithBrowserSessionRefresh(path, init = {}, fetcher = fetch) {
  const request = () => fetcher(path, {
    ...init,
    cache: 'no-store',
    credentials: 'same-origin',
  })
  const response = await request()
  if (response.status !== 401 || path.startsWith('/api/v1/auth/')) return response

  const refreshed = await refreshBrowserSession(fetcher)
  if (!refreshed.ok) return refreshed
  return request()
}
