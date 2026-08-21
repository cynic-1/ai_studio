function cookie(name: string): string {
  const prefix = `${name}=`
  const found = document.cookie.split(';').map(x => x.trim()).find(x => x.startsWith(prefix))
  return found ? decodeURIComponent(found.slice(prefix.length)) : ''
}

let currentCsrfToken = ''

export function setCsrfToken(token?: string) {
  currentCsrfToken = token || ''
}

export class ApiError extends Error {
  status: number
  detail: any
  constructor(status: number, detail: any) {
    super(detail?.summary || detail?.detail || `请求失败 (${status})`)
    this.status = status
    this.detail = detail
  }
}

function isCsrfFailure(status: number, body: any): boolean {
  const message = `${body?.summary || ''} ${body?.detail || ''}`
  return status === 403 && message.includes('安全令牌')
}

async function renewCsrf(): Promise<boolean> {
  const response = await fetch('/api/v2/auth/csrf', { credentials: 'include' })
  if (!response.ok) return false
  const data = await response.json()
  setCsrfToken(data.csrf_token)
  return Boolean(currentCsrfToken)
}

async function request<T>(path: string, init: RequestInit, mayRenewCsrf: boolean): Promise<T> {
  const headers = new Headers(init.headers || {})
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  if (init.method && !['GET', 'HEAD'].includes(init.method.toUpperCase())) {
    const csrf = currentCsrfToken || cookie('h3_csrf')
    if (csrf) headers.set('X-CSRF-Token', csrf)
  }
  const response = await fetch(path, { ...init, headers, credentials: 'include' })
  const type = response.headers.get('content-type') || ''
  const raw = type.includes('json') ? await response.json() : await response.text()
  const body = (typeof raw === 'string' && !raw.trim()) ? null : raw
  if (mayRenewCsrf && isCsrfFailure(response.status, body) && await renewCsrf()) {
    return request<T>(path, init, false)
  }
  if (!response.ok) throw new ApiError(response.status, typeof body === 'string' ? { detail: body } : body)
  return body as T
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  return request<T>(path, init, true)
}

export const post = <T>(path: string, body?: unknown) => api<T>(path, {
  method: 'POST', body: body === undefined ? undefined : JSON.stringify(body),
})

export const patch = <T>(path: string, body: unknown) => api<T>(path, {
  method: 'PATCH', body: JSON.stringify(body),
})

export const put = <T>(path: string, body: unknown) => api<T>(path, {
  method: 'PUT', body: JSON.stringify(body),
})
