import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api, errorMessage, post, setCsrfToken } from '../../src/api'

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

const fetchMock = vi.fn()

beforeEach(() => {
  fetchMock.mockReset()
  global.fetch = fetchMock as any
  setCsrfToken('')
  document.cookie = 'h3_csrf=;'
})

afterEach(() => {
  vi.useRealTimers()
})

describe('errorMessage', () => {
  it('handles every shape a failure can arrive as', () => {
    expect(errorMessage(null)).toBe('')
    expect(errorMessage(undefined)).toBe('')
    expect(errorMessage('plain string')).toBe('plain string')
    expect(errorMessage(new Error('boom'))).toBe('boom')
    expect(errorMessage({ summary: '请先登录' })).toBe('请先登录')
    expect(errorMessage({ detail: 'detail text' })).toBe('detail text')
    // Regression: the views used to read `e.message` off whatever was thrown and
    // rendered the literal string "undefined" in the error banner.
    expect(errorMessage({})).toBe('[object Object]')
  })
})

describe('ApiError', () => {
  it('prefers the problem+json summary', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { code: 'http_error', summary: '项目不存在', detail: '项目不存在' }, 404))
    const error = await api('/api/v2/projects/x').then(() => null, (e: any) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(404)
    expect(error.message).toBe('项目不存在')
  })

  it('wraps a non-JSON error body', async () => {
    fetchMock.mockResolvedValue(new Response('gateway blew up', { status: 502 }))
    const error = await api('/api/v2/health').then(() => null, (e: any) => e)
    expect(error.message).toBe('gateway blew up')
    expect(error.status).toBe(502)
  })

  it('treats an empty 204 body as null rather than throwing', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }))
    await expect(api('/api/v2/nothing', { method: 'DELETE' })).resolves.toBeNull()
  })
})

describe('CSRF recovery', () => {
  it('renews the token and retries a write exactly once', async () => {
    let writes = 0
    fetchMock.mockImplementation(async (path: string, init: any) => {
      if (path === '/api/v2/auth/csrf') return jsonResponse({ csrf_token: 'fresh-token' })
      writes += 1
      if (init?.headers?.get?.('X-CSRF-Token') !== 'fresh-token') {
        return jsonResponse({ summary: '安全令牌需要更新，系统将自动恢复' }, 403)
      }
      return jsonResponse({ ok: true })
    })
    setCsrfToken('stale-token')
    await expect(post('/api/v2/tasks/1/cancel')).resolves.toEqual({ ok: true })
    expect(writes).toBe(2)
  })

  it('recognises the failure even if the wording changes', async () => {
    let attempted = 0
    fetchMock.mockImplementation(async (path: string) => {
      if (path === '/api/v2/auth/csrf') return jsonResponse({ csrf_token: 'fresh' })
      attempted += 1
      return jsonResponse({ summary: 'CSRF token mismatch' }, 403)
    })
    // Retrying once and still failing must surface the error, not loop.
    await expect(post('/api/v2/x')).rejects.toThrow(/CSRF/)
    expect(attempted).toBe(2)
  })

  it('does not retry an unrelated permission error', async () => {
    let calls = 0
    fetchMock.mockImplementation(async () => {
      calls += 1
      return jsonResponse({ summary: '只有管理员可以修改系统配置' }, 403)
    })
    await expect(post('/api/v2/x')).rejects.toThrow(/管理员/)
    expect(calls).toBe(1)
  })
})

describe('request timeout', () => {
  it('aborts a wedged request instead of leaving a button disabled forever', async () => {
    vi.useFakeTimers()
    fetchMock.mockImplementation((_path: string, init: any) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => {
        const error = new Error('aborted')
        error.name = 'AbortError'
        reject(error)
      })
    }))
    const pending = api('/api/v2/projects/p1', { timeoutMs: 5000 }).catch((e: any) => e)
    await vi.advanceTimersByTimeAsync(5001)
    const error = await pending
    expect(error).toBeInstanceOf(ApiError)
    expect(error.timedOut).toBe(true)
    expect(error.message).toContain('超时')
  })

  it('lets an upload opt out of the watchdog', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: 'asset_1' }))
    const data = new FormData()
    data.append('file', new Blob(['x']), 'a.png')
    await api('/api/v2/projects/p1/assets', { method: 'POST', body: data, timeoutMs: 0 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [, init] = fetchMock.mock.calls[0] as any[]
    expect(init.signal).toBeTruthy()
  })
})
