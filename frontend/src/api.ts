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
  timedOut: boolean
  constructor(status: number, detail: any, timedOut = false) {
    super(errorMessage(detail) || (timedOut ? '请求超时，请稍后重试' : `请求失败 (${status})`))
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
    this.timedOut = timedOut
  }
}

/** Always yields a human-readable string, even for non-Error throws. */
export function errorMessage(error: unknown): string {
  if (!error) return ''
  if (typeof error === 'string') return error
  const anyError = error as any
  const message = anyError.message || anyError.summary || anyError.detail
  if (typeof message === 'string' && message.trim()) return message.trim()
  return String(anyError)
}

export interface RequestOptions extends Omit<RequestInit, 'body'> {
  body?: BodyInit | null
  /** Milliseconds before the request is aborted. 0 disables the timeout. */
  timeoutMs?: number
}

const DEFAULT_TIMEOUT_MS = 120_000

function isCsrfFailure(status: number, body: any): boolean {
  if (status !== 403) return false
  // The backend phrases this as “安全令牌需要更新…”. Match the noun rather than
  // the whole sentence so a copy edit cannot silently disable auto-recovery.
  const message = `${body?.summary || ''} ${body?.detail || ''}`
  return /令牌|token|csrf/i.test(message)
}

async function renewCsrf(): Promise<boolean> {
  try {
    const response = await fetch('/api/v2/auth/csrf', { credentials: 'include' })
    if (!response.ok) return false
    const data = await response.json()
    setCsrfToken(data.csrf_token)
    return Boolean(currentCsrfToken)
  } catch {
    return false
  }
}

async function request<T>(path: string, init: RequestOptions, mayRenewCsrf: boolean): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, ...fetchInit } = init
  const headers = new Headers(fetchInit.headers || {})
  if (fetchInit.body && !(fetchInit.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  if (fetchInit.method && !['GET', 'HEAD'].includes(fetchInit.method.toUpperCase())) {
    const csrf = currentCsrfToken || cookie('h3_csrf')
    if (csrf) headers.set('X-CSRF-Token', csrf)
  }

  // Honour a caller-provided signal, and add a watchdog so a wedged backend can
  // never leave a submit button spinning forever.
  const controller = new AbortController()
  const callerSignal = fetchInit.signal
  if (callerSignal) {
    if (callerSignal.aborted) controller.abort()
    else callerSignal.addEventListener('abort', () => controller.abort(), { once: true })
  }
  const watchdog = timeoutMs > 0
    ? window.setTimeout(() => controller.abort(), timeoutMs)
    : 0

  let response: Response
  let raw: any
  try {
    response = await fetch(path, { ...fetchInit, headers, credentials: 'include', signal: controller.signal })
    const type = response.headers.get('content-type') || ''
    raw = type.includes('json') ? await response.json() : await response.text()
  } catch (error: any) {
    if (error?.name === 'AbortError') {
      // An abort that the caller did not request can only be our watchdog.
      if (callerSignal?.aborted) throw new ApiError(0, { detail: '请求已取消' })
      throw new ApiError(0, { detail: '请求超时，服务可能仍在处理，请查看任务中心' }, true)
    }
    throw error
  } finally {
    if (watchdog) window.clearTimeout(watchdog)
  }

  const body = (typeof raw === 'string' && !raw.trim()) ? null : raw
  if (mayRenewCsrf && isCsrfFailure(response.status, body) && await renewCsrf()) {
    return request<T>(path, init, false)
  }
  if (!response.ok) throw new ApiError(response.status, typeof body === 'string' ? { detail: body } : body)
  return body as T
}

export async function api<T>(path: string, init: RequestOptions = {}): Promise<T> {
  return request<T>(path, init, true)
}

export const post = <T>(path: string, body?: unknown, init: RequestOptions = {}) => api<T>(path, {
  method: 'POST', body: body === undefined ? undefined : JSON.stringify(body), ...init,
})

export const patch = <T>(path: string, body: unknown, init: RequestOptions = {}) => api<T>(path, {
  method: 'PATCH', body: JSON.stringify(body), ...init,
})

export const put = <T>(path: string, body: unknown, init: RequestOptions = {}) => api<T>(path, {
  method: 'PUT', body: JSON.stringify(body), ...init,
})

export const del = <T>(path: string, init: RequestOptions = {}) => api<T>(path, { method: 'DELETE', ...init })

/** Long-form: uploads and media streaming must not be cut off at 2 minutes. */
export const upload = <T>(path: string, data: FormData) => api<T>(path, {
  method: 'POST', body: data, timeoutMs: 0,
})
