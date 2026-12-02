export function fetchWithBrowserSessionRefresh(
  path: string,
  init?: RequestInit,
  fetcher?: typeof fetch,
): Promise<Response>
