import { expect, type APIRequestContext, type Page } from '@playwright/test'
import * as fs from 'fs'
import { fileURLToPath } from 'url'
import * as path from 'path'

const here = path.dirname(fileURLToPath(import.meta.url))

export const STORY_PROJECT = 'project_e2estory0001'
export const CLIP_PROJECT = 'project_e2eclip0001'

interface FixtureInfo {
  story_id?: string
  single_clip_id?: string
  /** Legacy drama workspace of the seeded story project, inside `.e2e-tmp`. */
  story_legacy_id?: string
}

/** Read the ids the seeder actually produced, so specs never hard-code them. */
export function fixtures(): FixtureInfo {
  const file = path.resolve(here, '..', '..', '.e2e-tmp', 'fixtures.json')
  if (!fs.existsSync(file)) return { story_id: STORY_PROJECT, single_clip_id: CLIP_PROJECT }
  return JSON.parse(fs.readFileSync(file, 'utf8'))
}

/**
 * The throwaway workspace `scripts/e2e_backend.py` owns. A spec may only touch
 * files under here — never a real project — so every path is resolved from this
 * root and re-checked before it is used.
 */
export const E2E_ROOT = path.resolve(here, '..', '..', '.e2e-tmp')

export function e2eFile(...segments: string[]): string {
  const target = path.resolve(E2E_ROOT, ...segments)
  if (target !== E2E_ROOT && !target.startsWith(E2E_ROOT + path.sep)) {
    throw new Error(`refusing to touch anything outside the throwaway root: ${target}`)
  }
  return target
}

export function snapshotFile(file: string): Buffer | null {
  return fs.existsSync(file) ? fs.readFileSync(file) : null
}

export function restoreFile(file: string, snapshot: Buffer | null) {
  if (snapshot === null) fs.rmSync(file, { force: true })
  else fs.writeFileSync(file, snapshot)
}

/** 1x1 transparent PNG, for tests that attach a real image. */
export const TINY_PNG = Buffer.from(
  '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4' +
  '890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082',
  'hex')

export async function login(page: Page) {
  // `networkidle` is unusable here: the shell keeps /api/v2/events (SSE) open, so a
  // second navigation in the same page would wait forever. Wait for the form itself.
  await page.goto('/login', { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.topbar, input[autocomplete="username"]')).toBeVisible({ timeout: 20_000 })
  await page.fill('input[autocomplete="username"]', 'e2e')
  await page.fill('input[autocomplete="current-password"]', 'e2e-secret')
  await Promise.all([
    page.waitForURL('**/', { timeout: 20_000 }).catch(() => {}),
    page.click('button.primary.wide'),
  ])
  await expect(page.locator('.topbar')).toBeVisible({ timeout: 20_000 })
}

/** Authenticated API call from inside the page, reusing the session cookies. */
export async function api<T = any>(page: Page, path_: string, init?: {
  method?: string; body?: unknown
}): Promise<{ status: number; body: T }> {
  return page.evaluate(async ([p, i]) => {
    const csrf = decodeURIComponent(
      (document.cookie.match(/(?:^|;\s*)h3_csrf=([^;]*)/) || [])[1] || '')
    const res = await fetch(p, {
      credentials: 'include',
      ...i,
      // fetch cannot send a raw object; without this every write 422s.
      body: typeof i?.body === 'string' || i?.body == null ? i?.body : JSON.stringify(i?.body),
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf, ...(i?.headers || {}) },
    })
    return { status: res.status, body: await res.json().catch(() => null) as any }
  }, [path_, init as any])
}

/** Cancel whatever a spec queued, so the next one starts without an active task. */
export async function cancelPendingTasks(target: Page | APIRequestContext) {
  // A Page issues the request from inside the app (cookies + CSRF); the raw
  // APIRequestContext is used by hooks that must not touch a live page.
  if ('evaluate' in target) {
    const page = target as Page
    const list = await api<{ tasks: any[] }>(page, '/api/v2/tasks?limit=500')
    for (const task of list.body?.tasks || []) {
      if (['succeeded', 'failed', 'cancelled'].includes(task.status)) continue
      await api(page, `/api/v2/tasks/${task.id}/cancel`, { method: 'POST', body: {} })
    }
    return
  }
  const request = target as APIRequestContext
  const login = await request.post('/api/v2/auth/login',
    { data: { username: 'e2e', password: 'e2e-secret' } })
  const csrf = (await login.json()).csrf_token
  const list = await (await request.get('/api/v2/tasks?limit=500')).json()
  for (const task of list.tasks || []) {
    if (['succeeded', 'failed', 'cancelled'].includes(task.status)) continue
    await request.post(`/api/v2/tasks/${task.id}/cancel`,
      { headers: { 'X-CSRF-Token': csrf }, data: {} })
  }
}

/** Fail the test on unexpected console errors, ignoring known-benign noise. */
export function watchConsole(page: Page, ignored: RegExp[] = []) {
  const errors: string[] = []
  const defaults = [/401 \(Unauthorized\)/, /Failed to load resource.*auth\/me/]
  page.on('console', m => {
    if (m.type() !== 'error') return
    const text = m.text()
    if ([...defaults, ...ignored].some(re => re.test(text))) return
    errors.push(text.slice(0, 300))
  })
  page.on('pageerror', e => errors.push('PAGEERROR ' + String(e).slice(0, 300)))
  return errors
}
